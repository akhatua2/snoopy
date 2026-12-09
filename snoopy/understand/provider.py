"""The model interface.

One call shape for everything: a text prompt, optional images, a JSON schema;
back comes a dict. OpenAI's Responses API over the standard library, with
structured output and the Flex tier (half price, may queue), falling back to
the default tier when Flex is unavailable.

No key, no provider: `get_provider()` returns None and nothing is sent.
"""

from __future__ import annotations

import base64
import json
import logging
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

import snoopy.config as config
from snoopy.understand import sft

log = logging.getLogger(__name__)

_URL = "https://api.openai.com/v1/responses"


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
    usd = (input_tokens * prices[0] + output_tokens * prices[1]) / 1e6
    return usd / 2 if tier in ("flex", "batch") else usd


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
        if self.on_call is None:
            return
        try:
            self.on_call(purpose, usage, ok)
        except Exception as e:  # noqa: BLE001 - accounting must never break a call
            log.warning("[understand] could not record call: %s", e)

    def _post(self, body: dict) -> dict:
        req = urllib.request.Request(
            _URL, data=json.dumps(body).encode(),
            headers={"Authorization": f"Bearer {self.api_key}",
                     "Content-Type": "application/json"})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                    return json.load(resp)
            except urllib.error.HTTPError as e:
                detail = e.read()[:500].decode(errors="replace")
                if e.code >= 500 and attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                raise ModelError(f"HTTP {e.code}: {detail}") from None
            except (urllib.error.URLError, TimeoutError) as e:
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
            OpenAIProvider._record(self, schema_name,  # type: ignore[arg-type]
                                   Usage(tier="local", seconds=time.monotonic() - t0), ok=False)
            raise
        self.last_usage = Usage(data.get("prompt_eval_count", 0), data.get("eval_count", 0),
                                "local", 0.0, time.monotonic() - t0)
        OpenAIProvider._record(self, schema_name, self.last_usage, ok=True)  # type: ignore[arg-type]
        sft.record(schema_name, f"ollama:{self.model}", prompt, images, schema, out,
                   self.last_usage)
        return out


def get_provider() -> OpenAIProvider | OllamaProvider | None:
    if config.LOCAL_MODEL:
        return OllamaProvider(model=config.LOCAL_MODEL)
    key = config.OPENAI_API_KEY
    if not key:
        return None
    return OpenAIProvider(api_key=key, model=config.UNDERSTAND_MODEL,
                          tier=config.UNDERSTAND_TIER)
