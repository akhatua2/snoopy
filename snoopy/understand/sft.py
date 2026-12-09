"""Every model call kept as a training example, on this Mac only.

Each call becomes one line in data/sft/<purpose>/<day>.jsonl, in the chat
"messages" shape fine-tuning tools read: the user turn holds the exact prompt
and screenshots sent, the assistant turn the exact JSON that came back.
Screenshots are stored once each under data/sft/images/, named by their hash,
and referenced by path relative to data/sft/. Nothing here is ever deleted.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import uuid
from pathlib import Path
from typing import Sequence

from snoopy import config

log = logging.getLogger(__name__)
_lock = threading.Lock()


def _image(root: Path, img: bytes) -> str:
    h = hashlib.sha256(img).hexdigest()
    rel = f"images/{h[:2]}/{h}.jpg"
    path = root / rel
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(img)
        tmp.replace(path)
    return rel


def record(purpose: str, model: str, prompt: str, images: Sequence[bytes], schema: dict,
           reply: dict, usage=None, now: float | None = None) -> None:
    """Append one call. Never raises: keeping data must not break a call."""
    if not config.SFT_RECORD:
        return
    try:
        root = Path(config.SFT_DIR)
        now = time.time() if now is None else now
        with _lock:
            content: list[dict] = [{"type": "text", "text": prompt}]
            content += [{"type": "image", "image": _image(root, img)} for img in images]
            row = {
                "id": uuid.uuid4().hex,
                "time": now,
                "purpose": purpose,
                "model": model,
                "messages": [
                    {"role": "user", "content": content},
                    {"role": "assistant",
                     "content": [{"type": "text", "text": json.dumps(reply, ensure_ascii=False)}]},
                ],
                "schema": schema,
            }
            if usage is not None:
                row["usage"] = {"input_tokens": usage.input_tokens,
                                "output_tokens": usage.output_tokens,
                                "cost_usd": usage.cost_usd, "tier": usage.tier}
            day = time.strftime("%Y-%m-%d", time.localtime(now))
            path = root / purpose / f"{day}.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception as e:  # noqa: BLE001
        log.warning("[sft] could not keep the %s call: %s", purpose, e)
