"""Secrets never reach the database.

Text from every collector (prompts typed to Claude Code, the clipboard,
messages, shell commands) passes through here before it's stored: anything
shaped like an API key, access token or private key is replaced. Only
well-known shapes are matched, so ordinary long strings (hashes, ids, URLs)
are kept.
"""
import re

MARK = "[secret removed]"

_PATTERNS = [
    # OpenAI, Anthropic (a key has digits; "ask-the-skeptic-questions" doesn't)
    r"(?<![A-Za-z0-9])sk-(?:proj-|ant-[a-z0-9]+-|svcacct-|admin-)?(?=[A-Za-z_\-]*\d)"
    r"[A-Za-z0-9_\-]{20,}",
    r"gh[pousr]_[A-Za-z0-9]{30,}", r"github_pat_[A-Za-z0-9_]{40,}",     # GitHub
    r"xox[abposr]-[A-Za-z0-9\-]{10,}",                                  # Slack
    r"AKIA[0-9A-Z]{16}",                                                # AWS key id
    r"AIza[0-9A-Za-z_\-]{35}",                                          # Google
    r"hf_[A-Za-z0-9]{30,}",                                             # Hugging Face
    r"(?:sk|rk)_live_[A-Za-z0-9]{20,}",                                 # Stripe
    r"glpat-[A-Za-z0-9_\-]{20,}",                                       # GitLab
    r"eyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}",  # JWT
    r"(?<=[Bb]earer )[A-Za-z0-9._\-]{20,}",                           # Authorization headers
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)",
]
_RE = re.compile("|".join(f"(?:{p})" for p in _PATTERNS))


def redact(text: str) -> str:
    return _RE.sub(MARK, text) if text else text


def redact_values(values: tuple) -> tuple:
    if not any(isinstance(v, str) for v in values):
        return values
    return tuple(redact(v) if isinstance(v, str) else v for v in values)
