"""Who writes the summaries: OpenAI or Claude with your key, a model on this
Mac, or no one.

Picked in the setup checklist's "Summaries" row (Online, Local, Just log) and
kept in .env as SNOOPY_SUMMARIES ("openai" | "claude" | "local" | "log"). Picking "local" changes
nothing until Done: then `get()` runs in its own process, installs MLX,
downloads the model, tries it once, and restarts the daemon so it starts
reading. Its progress is a small JSON file the panel draws as a strip:

    {"stage": "install" | "download" | "try" | "ready" | "failed",
     "done": bytes, "total": bytes, "error": "..."}

    python -m snoopy.summaries get
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import urllib.error
from pathlib import Path

import snoopy.config as config

log = logging.getLogger(__name__)

CHOICES = ("openai", "claude", "local", "log")
_KEYS = {"openai": "OPENAI_API_KEY", "claude": "ANTHROPIC_API_KEY"}


def choice() -> str:
    """What was picked; before anyone picks, a key picks its service."""
    if config.SUMMARIES in CHOICES:
        return config.SUMMARIES
    if config.OPENAI_API_KEY:
        return "openai"
    return "claude" if config.ANTHROPIC_API_KEY else "log"


def picked() -> bool:
    return choice() != "log" or config.SUMMARIES == "log"


def service(key: str) -> str:
    """Whose key this is, from how it starts."""
    return "claude" if key.startswith("sk-ant-") else "openai"


def save(pick: str, key: str | None = None) -> None:
    """Keep the choice (and a checked key) in .env and in this process."""
    updates = {"SNOOPY_SUMMARIES": pick}
    if key:
        updates[_KEYS[pick]] = key
    _set_env(updates)
    config.SUMMARIES = pick
    if key:
        setattr(config, _KEYS[pick], key)


def _set_env(updates: dict[str, str]) -> None:
    lines = config.ENV_PATH.read_text().splitlines() if config.ENV_PATH.exists() else []
    out, left = [], dict(updates)
    for line in lines:
        k = line.partition("=")[0].strip()
        if k in left:
            out.append(f"{k}={left.pop(k)}")
        else:
            out.append(line)
    out += [f"{k}={v}" for k, v in left.items()]
    config.ENV_PATH.write_text("\n".join(out) + "\n")
    config.ENV_PATH.chmod(0o600)
    os.environ.update(updates)


# ── Online ─────────────────────────────────────────────────────────────


def check_key(key: str) -> str | None:
    """One tiny call with ``key`` to its service: None if it works, else what
    to tell the person. Catches typos, revoked keys and accounts with no credit."""
    from snoopy.understand.provider import ClaudeProvider, ModelError, OpenAIProvider

    who = service(key)
    name = "Anthropic" if who == "claude" else "OpenAI"
    p = (ClaudeProvider(api_key=key, model=config.CLAUDE_MODEL, timeout_s=30)
         if who == "claude" else
         OpenAIProvider(api_key=key, model=config.UNDERSTAND_MODEL, timeout_s=30))
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}},
              "required": ["ok"], "additionalProperties": False}
    try:
        p.json("Reply with ok true.", schema, "key_check", effort="low")
    except ModelError as e:
        msg = str(e)
        if msg.startswith("HTTP 401"):
            return "That key didn't work. Try copying it again."
        if "insufficient_quota" in msg or "credit balance" in msg:
            return f"That key has no credit left. Add some with {name}."
        if msg.startswith("HTTP"):
            return f"{name} is busy. Try again in a minute."
        return f"Couldn't reach {name}. Check your connection."
    except (urllib.error.URLError, OSError):
        return f"Couldn't reach {name}. Check your connection."
    return None


# ── Local ────────────────────────────────────────────────────────────────


def _mlx_requirement() -> str:
    """mlx-vlm as pinned in pyproject's "local" extra."""
    import tomllib

    pyproject = Path(config.__file__).resolve().parent.parent / "pyproject.toml"
    extras = tomllib.loads(pyproject.read_text())["project"]["optional-dependencies"]
    return next(r for r in extras["local"] if r.startswith("mlx-vlm"))


def _venv_python() -> str:
    """The project's own Python. The menu bar runs on a copy inside Snoopy.app
    that only sees the project's packages through its launcher, so anything
    started from it has to use this one."""
    return str(Path(config.__file__).resolve().parent.parent / ".venv" / "bin" / "python3")


def local_installed() -> bool:
    return importlib.util.find_spec("mlx_vlm") is not None


def local_ready() -> bool:
    """MLX is installed and this model has answered once. A later `uv sync`
    removes MLX (it's an extra), which makes this False again."""
    try:
        worked = config.MODEL_READY.read_text().strip() == config.MLX_MODEL
    except OSError:
        return False
    return worked and local_installed()


def progress() -> dict | None:
    try:
        return json.loads(config.MODEL_PROGRESS.read_text())
    except (OSError, ValueError):
        return None


def _report(stage: str, done: int = 0, total: int = 0, error: str = "") -> None:
    tmp = config.MODEL_PROGRESS.with_suffix(".part")
    tmp.write_text(json.dumps({"stage": stage, "done": done, "total": total, "error": error}))
    tmp.replace(config.MODEL_PROGRESS)


def start_getting() -> None:
    """Get the local model in the background; the panel follows `progress()`."""
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    _report("install")
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONHOME", "PYTHONPATH")}
    with open(config.DATA_DIR / "model.log", "a") as out:
        subprocess.Popen([_venv_python(), "-m", "snoopy.summaries", "get"], stdout=out,
                         stderr=subprocess.STDOUT, start_new_session=True, env=env,
                         cwd=str(Path(config.__file__).resolve().parent.parent))


def _uv() -> str | None:
    """uv, which installed Snoopy; launch agents don't have ~/.local/bin on PATH."""
    home = Path.home()
    for c in (shutil.which("uv"), home / ".local/bin/uv", home / ".cargo/bin/uv",
              "/opt/homebrew/bin/uv", "/usr/local/bin/uv"):
        if c and Path(c).exists():
            return str(c)
    return None


def _install() -> None:
    if local_installed():
        return
    uv = _uv()
    if uv is None:
        raise RuntimeError("uv isn't installed")
    subprocess.run([uv, "pip", "install", "--python", _venv_python(), _mlx_requirement()],
                   check=True)
    importlib.invalidate_caches()


def _download() -> None:
    from huggingface_hub import HfApi, snapshot_download
    from huggingface_hub.constants import HF_HUB_CACHE

    info = HfApi().model_info(config.MLX_MODEL, files_metadata=True)
    total = sum(s.size or 0 for s in info.siblings or [])
    blobs = Path(HF_HUB_CACHE) / f"models--{config.MLX_MODEL.replace('/', '--')}" / "blobs"
    failed: list[BaseException] = []

    def fetch():
        try:
            snapshot_download(config.MLX_MODEL)
        except BaseException as e:  # noqa: BLE001 - reported below
            failed.append(e)

    t = threading.Thread(target=fetch)
    t.start()
    while t.is_alive():
        done = sum(f.stat().st_size for f in blobs.glob("*") if f.is_file()) \
            if blobs.exists() else 0
        _report("download", min(done, total), total)
        t.join(0.5)
    if failed:
        raise failed[0]
    _report("download", total, total)


def _try() -> None:
    """Read your newest screenshot once, so a broken model shows up now."""
    import sqlite3

    from snoopy.screen.sck import jpeg_bytes
    from snoopy.understand.provider import MlxProvider

    images = []
    try:  # no screenshots yet (or no database yet) is fine: it says hello instead
        with sqlite3.connect(f"file:{config.DB_PATH}?mode=ro", uri=True) as conn:
            row = conn.execute("SELECT path FROM screen_frames WHERE path IS NOT NULL"
                               " ORDER BY timestamp DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        row = None
    if row and Path(row[0]).exists():
        images = [jpeg_bytes(row[0], config.NOTE_IMAGE_QUALITY, max_px=896)]
    schema = {"type": "object", "properties": {"app": {"type": "string"}},
              "required": ["app"], "additionalProperties": False}
    p = MlxProvider(model=config.MLX_MODEL)
    p.json("Which app is in front on this screen?" if images else "Say hello.",
           schema, "local_check", images)
    p.unload()


def get() -> None:
    try:
        _report("install")
        _install()
        _download()
        _report("try")
        _try()
        config.MODEL_READY.write_text(config.MLX_MODEL)
    except Exception as e:  # noqa: BLE001 - the panel shows it
        log.exception("getting the local model failed")
        _report("failed", error=str(e)[:300])
        return
    _report("ready")
    # The daemon picks its reader when it starts.
    subprocess.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/com.snoopy.daemon"],
                   capture_output=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    if sys.argv[1:] == ["get"]:
        get()
    else:
        raise SystemExit("usage: python -m snoopy.summaries get")
