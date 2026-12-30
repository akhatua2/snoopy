"""The model interface.

One call shape for everything: a text prompt, optional images, a JSON schema;
back comes a dict. OpenAI's Responses API over the standard library, with
structured output and the Flex tier (half price, may queue), falling back to
the default tier when Flex is unavailable.

No key, no provider: `get_provider()` returns None and nothing is sent.
"""

from __future__ import annotations

import base64
import http.client
import json
import logging
import socket
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

import snoopy.config as config
from snoopy.understand import sft

log = logging.getLogger(__name__)

_URL = "https://api.openai.com/v1/responses"


# A connection that dies while the Mac sleeps says nothing: the reply was sent
# to a sleeping Mac, and reading waits for it until the full timeout. So the
# system asks the other end if it's still there. A live server's own system
# answers these within a second however long the model thinks, so this never
# cuts a slow reply short; 30 seconds leaves Wi-Fi time to come back after a wake.
_PROBE_AFTER_S = 10  # quiet for this long: start asking
_PROBE_EVERY_S = 5
_PROBES = 4          # unanswered in a row: the connection is dead
_DEAD_AFTER_S = _PROBE_AFTER_S + _PROBE_EVERY_S * _PROBES
# The same limit for a request that was still being sent. From netinet/tcp.h;
# Python has no name for it.
_TCP_RXT_CONNDROPTIME = 0x80


class _Connection(http.client.HTTPSConnection):
    """HTTPS that notices when the other end is gone."""

    def connect(self) -> None:
        super().connect()
        tcp = socket.IPPROTO_TCP
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        self.sock.setsockopt(tcp, socket.TCP_KEEPALIVE, _PROBE_AFTER_S)
        self.sock.setsockopt(tcp, socket.TCP_KEEPINTVL, _PROBE_EVERY_S)
        self.sock.setsockopt(tcp, socket.TCP_KEEPCNT, _PROBES)
        self.sock.setsockopt(tcp, _TCP_RXT_CONNDROPTIME, _DEAD_AFTER_S)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_Connection, req)


class ModelError(RuntimeError):
    pass


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    tier: str = ""
    cost_usd: float = 0.0
    seconds: float = 0.0


def cost(model: str, tier: str, input_tokens: int, output_tokens: int) -> float:
    """Dollars for one call, from `config.MODEL_PRICES` (0 if unknown)."""
    prices = config.MODEL_PRICES.get(model)
    if prices is None:
        return 0.0
    if len(prices) == 4 and input_tokens > config.LONG_PROMPT_TOKENS:
        prices = prices[2:]
    usd = (input_tokens * prices[0] + output_tokens * prices[1]) / 1e6
    return usd / 2 if tier in ("flex", "batch") else usd


def _report_call(on_call: Callable[[str, Usage, bool], None] | None, purpose: str,
                 usage: Usage, ok: bool) -> None:
    """Tell ``on_call`` about one call; accounting must never break a call."""
    if on_call is None:
        return
    try:
        on_call(purpose, usage, ok)
    except Exception as e:  # noqa: BLE001
        log.warning("[understand] could not record call: %s", e)


@dataclass
class OpenAIProvider:
    api_key: str = field(repr=False)
    model: str
    tier: str = "default"
    timeout_s: float = 300.0
    last_usage: Usage = field(default_factory=Usage)
    # Called after every call, successful or not: (purpose, usage, ok).
    on_call: Callable[[str, Usage, bool], None] | None = None

    @property
    def name(self) -> str:
        return self.model

    def json(self, prompt: str, schema: dict, schema_name: str,
             images: Sequence[bytes] = (), effort: str | None = None) -> dict:
        """Ask for a JSON object matching `schema`. Images are JPEG bytes;
        `effort` sets how hard the model reasons (low/medium/high)."""
        content: list[dict] = [{"type": "input_text", "text": prompt}]
        for img in images:
            content.append({
                "type": "input_image",
                "image_url": "data:image/jpeg;base64," + base64.b64encode(img).decode(),
            })
        body = {
            "model": self.model,
            "input": [{"role": "user", "content": content}],
            "text": {"format": {"type": "json_schema", "name": schema_name,
                                "schema": schema, "strict": True}},
            "service_tier": self.tier,
        }
        if effort:
            body["reasoning"] = {"effort": effort}
        t0 = time.monotonic()
        try:
            try:
                data = self._post(body)
            except ModelError as e:
                if self.tier == "default" or not _tier_unavailable(e):
                    raise
                log.info("[understand] %s tier unavailable, using default", self.tier)
                body["service_tier"] = "default"
                data = self._post(body)
        except ModelError:
            self._record(schema_name, Usage(tier=body["service_tier"],
                                            seconds=time.monotonic() - t0), ok=False)
            raise
        u = data.get("usage") or {}
        tier = data.get("service_tier") or body["service_tier"]
        inp, out = u.get("input_tokens", 0), u.get("output_tokens", 0)
        self.last_usage = Usage(inp, out, tier, cost(self.model, tier, inp, out),
                                time.monotonic() - t0)
        self._record(schema_name, self.last_usage, ok=True)
        out = json.loads(output_text(data))
        sft.record(schema_name, self.model, prompt, images, schema, out, self.last_usage)
        return out

    def _record(self, purpose: str, usage: Usage, ok: bool) -> None:
        _report_call(self.on_call, purpose, usage, ok)

    def _post(self, body: dict) -> dict:
        req = urllib.request.Request(
            _URL, data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.api_key}",
                     "Content-Type": "application/json"})
        opener = urllib.request.build_opener(_HTTPSHandler)
        for attempt in range(3):
            try:
                with opener.open(req, timeout=self.timeout_s) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError as e:
                detail = e.read()[:500].decode(errors="replace")
                if e.code >= 500 and attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                raise ModelError(f"HTTP {e.code}: {detail}") from None
            except (OSError, http.client.IncompleteRead) as e:  # the connection failed or dropped
                if attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                raise ModelError(str(e)) from None
        raise ModelError("unreachable")


def _tier_unavailable(e: ModelError) -> bool:
    msg = str(e)
    return msg.startswith("HTTP 429") or ("service_tier" in msg and msg.startswith("HTTP 400"))


def output_text(data: dict) -> str:
    """The text of a Responses API reply (the SDK's `output_text`)."""
    parts = [c.get("text", "")
             for item in data.get("output", []) if item.get("type") == "message"
             for c in item.get("content", []) if c.get("type") == "output_text"]
    if not parts:
        raise ModelError(f"no text in response (status {data.get('status')})")
    return "".join(parts)


@dataclass
class OllamaProvider:
    """A model running on this Mac through Ollama: nothing leaves it. Same
    call shape as OpenAIProvider; the JSON schema goes in Ollama's
    ``format`` so the reply is held to it."""
    model: str
    url: str = "http://localhost:11434/api/chat"
    num_ctx: int = 16384
    timeout_s: float = 600.0
    # small models read smaller screenshots about as well, much faster
    image_px: int = 896
    local: bool = True
    last_usage: Usage = field(default_factory=Usage)
    on_call: Callable[[str, Usage, bool], None] | None = None

    @property
    def name(self) -> str:
        return f"ollama:{self.model}"

    def json(self, prompt: str, schema: dict, schema_name: str,
             images: Sequence[bytes] = (), effort: str | None = None) -> dict:
        msg: dict = {"role": "user", "content": prompt}
        if images:
            msg["images"] = [base64.b64encode(img).decode() for img in images]
        body = {"model": self.model, "messages": [msg], "format": schema, "stream": False,
                "think": False,
                # a cap and a repeat penalty stop small models looping until the
                # JSON breaks
                "options": {"num_ctx": self.num_ctx, "temperature": 0,
                            "num_predict": 1500, "repeat_penalty": 1.1}}
        req = urllib.request.Request(self.url, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        t0 = time.monotonic()
        try:
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                    data = json.load(resp)
            except urllib.error.HTTPError as e:
                raise ModelError(f"HTTP {e.code}: {e.read()[:300].decode(errors='replace')}") \
                    from None
            except (urllib.error.URLError, TimeoutError) as e:
                raise ModelError(f"Ollama not reachable: {e}") from None
            text = (data.get("message") or {}).get("content", "")
            try:
                out = json.loads(text)
            except json.JSONDecodeError:
                raise ModelError(f"not JSON: {text[:200]}") from None
        except ModelError:
            _report_call(self.on_call, schema_name,
                                   Usage(tier="local", seconds=time.monotonic() - t0), ok=False)
            raise
        self.last_usage = Usage(data.get("prompt_eval_count", 0), data.get("eval_count", 0),
                                "local", 0.0, time.monotonic() - t0)
        _report_call(self.on_call, schema_name, self.last_usage, ok=True)
        sft.record(schema_name, f"ollama:{self.model}", prompt, images, schema, out,
                   self.last_usage)
        return out


@dataclass
class MlxProvider:
    """A model running inside Snoopy through Apple's MLX: nothing leaves the
    Mac and there's nothing else to install. Same call shape as the others;
    the JSON schema steers every token, so the reply always parses. The model
    stays loaded between calls of one pass; ``unload`` gives the memory back."""
    model: str
    local: bool = True
    last_usage: Usage = field(default_factory=Usage)
    on_call: Callable[[str, Usage, bool], None] | None = None
    _loaded: tuple | None = field(default=None, repr=False)

    @property
    def name(self) -> str:
        return f"mlx:{self.model}"

    def _load(self) -> tuple:
        if self._loaded is None:
            import os

            os.environ["HF_HUB_OFFLINE"] = "1"  # downloaded already; never phone home
            from mlx_vlm import load

            self._loaded = load(self.model)
        return self._loaded

    def unload(self) -> None:
        if self._loaded is None:
            return
        import gc

        import mlx.core as mx

        self._loaded = None
        gc.collect()
        mx.clear_cache()

    def json(self, prompt: str, schema: dict, schema_name: str,
             images: Sequence[bytes] = (), effort: str | None = None) -> dict:
        import io

        from mlx_vlm import generate
        from mlx_vlm.prompt_utils import apply_chat_template
        from mlx_vlm.structured import build_json_schema_logits_processor
        from PIL import Image

        t0 = time.monotonic()
        try:
            model, processor = self._load()
            pics = [Image.open(io.BytesIO(b)).convert("RGB") for b in images]
            text = apply_chat_template(processor, model.config, prompt, num_images=len(pics),
                                       enable_thinking=False)
            guard = build_json_schema_logits_processor(
                getattr(processor, "tokenizer", processor), schema)
            res = generate(model, processor, text, image=pics or None,
                           max_tokens=_context(model), temperature=0.0,
                           repetition_penalty=1.1, logits_processors=[guard],
                           enable_thinking=False)
            out = json.loads(res.text)
        except Exception as e:  # noqa: BLE001 - any MLX failure is a failed call
            _report_call(self.on_call, schema_name,
                                   Usage(tier="local", seconds=time.monotonic() - t0), ok=False)
            raise ModelError(f"mlx: {e}") from None
        self.last_usage = Usage(res.prompt_tokens, res.generation_tokens, "local", 0.0,
                                time.monotonic() - t0)
        _report_call(self.on_call, schema_name, self.last_usage, ok=True)
        sft.record(schema_name, self.name, prompt, images, schema, out, self.last_usage)
        return out


def _context(model) -> int:
    """The model's own context length: the reply ends when its JSON does."""
    cfg = getattr(model.config, "text_config", None) or model.config
    return cfg["max_position_embeddings"] if isinstance(cfg, dict) else cfg.max_position_embeddings


@dataclass
class ClaudeProvider:
    """Anthropic's Claude, with the same json() as OpenAIProvider. The SDK is
    imported only when someone picked Claude."""

    api_key: str = field(repr=False)
    model: str
    timeout_s: float = 300.0
    last_usage: Usage = field(default_factory=Usage)
    on_call: Callable[[str, Usage, bool], None] | None = None
    tier: str = "default"  # OpenAI's idea; kept so callers can set it alike

    @property
    def name(self) -> str:
        return self.model

    def json(self, prompt: str, schema: dict, schema_name: str,
             images: Sequence[bytes] = (), effort: str | None = None) -> dict:
        import anthropic
        from anthropic.types import MessageParam, OutputConfigParam

        content: list = [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                         "data": base64.standard_b64encode(img).decode()}}
            for img in images]
        content.append({"type": "text", "text": prompt})
        client = anthropic.Anthropic(api_key=self.api_key, timeout=self.timeout_s)
        output: OutputConfigParam = {"format": {"type": "json_schema", "schema": schema}}
        if effort:
            output["effort"] = effort  # ty: ignore[invalid-assignment] - callers pass low/medium/high
        messages: list[MessageParam] = [{"role": "user", "content": content}]
        t0 = time.monotonic()
        try:
            # Streamed: a long day's answer can outlast a plain request's timeout.
            with client.messages.stream(
                    model=self.model, max_tokens=64000, output_config=output,
                    messages=messages) as s:
                msg = s.get_final_message()
        except anthropic.APIStatusError as e:
            _report_call(self.on_call, schema_name, Usage(seconds=time.monotonic() - t0),
                         ok=False)
            raise ModelError(f"HTTP {e.status_code}: {str(e)[:300]}") from None
        except anthropic.APIConnectionError as e:
            _report_call(self.on_call, schema_name, Usage(seconds=time.monotonic() - t0),
                         ok=False)
            raise ModelError(f"network: {e}") from None
        if msg.stop_reason == "refusal":
            _report_call(self.on_call, schema_name, Usage(seconds=time.monotonic() - t0),
                         ok=False)
            raise ModelError("refused")
        inp, out = msg.usage.input_tokens, msg.usage.output_tokens
        self.last_usage = Usage(inp, out, "default", cost(self.model, "default", inp, out),
                                time.monotonic() - t0)
        _report_call(self.on_call, schema_name, self.last_usage, ok=True)
        result = json.loads(next(b.text for b in msg.content if b.type == "text"))
        sft.record(schema_name, self.model, prompt, images, schema, result, self.last_usage)
        return result


def get_provider():
    """Whoever was picked to write the summaries; None for just logging."""
    from snoopy import summaries

    if config.LOCAL_MODEL and not config.SUMMARIES:  # a developer's Ollama model
        return OllamaProvider(model=config.LOCAL_MODEL)
    pick = summaries.choice()
    if pick == "local":
        return MlxProvider(model=config.MLX_MODEL) if summaries.local_ready() else None
    if pick == "openai" and config.OPENAI_API_KEY:
        return OpenAIProvider(api_key=config.OPENAI_API_KEY, model=config.UNDERSTAND_MODEL,
                              tier=config.UNDERSTAND_TIER)
    if pick == "claude" and config.ANTHROPIC_API_KEY:
        return ClaudeProvider(api_key=config.ANTHROPIC_API_KEY, model=config.CLAUDE_MODEL)
    return None
