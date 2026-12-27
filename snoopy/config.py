"""Central configuration for snoopy daemon."""

import os
import tempfile
from pathlib import Path

# ── Paths ──────────────────────────────────────────────────────────────
_PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Load .env from project root
ENV_PATH = _PROJECT_ROOT / ".env"
if ENV_PATH.exists():
    for _line in ENV_PATH.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _, _v = _line.partition("=")
            os.environ.setdefault(_k.strip(), _v.strip())


def _default_data_dir() -> Path:
    env = os.environ.get("SNOOPY_DATA_DIR")
    if env:
        return Path(env)
    if (_PROJECT_ROOT / "pyproject.toml").exists():
        return _PROJECT_ROOT / "data"
    return Path.home() / ".snoopy"


DATA_DIR = _default_data_dir()
DB_PATH = DATA_DIR / "snoopy.db"
LOG_PATH = DATA_DIR / "snoopy.log"
PID_PATH = DATA_DIR / "snoopy.pid"

# ── Collection intervals (seconds) ────────────────────────────────────
WINDOW_INTERVAL = 2
WINDOW_CHECKPOINT_S = 120  # a window open this long is written out, then continued
WINDOW_ACTIVE_IDLE_S = 60  # input within this window counts as active time
WINDOW_SLEEP_GAP_S = 30   # a longer gap between polls means the Mac slept
PLAYING_INTERVAL = 5      # look for 🔊 on browser windows (cheap; the browser is asked only then)
WINDOW_EXCLUDED_APPS = frozenset({"loginwindow", "ScreenSaverEngine"})
BROWSER_INTERVAL = 30
SHELL_INTERVAL = 10
CLIPBOARD_INTERVAL = 2
CLAUDE_INTERVAL = 15
ANTIGRAVITY_INTERVAL = 15
FOCUS_INTERVAL = 60      # a stat of two files; each Focus carries its own times
PHOTOS_INTERVAL = 60     # a stat of the library's database; each photo carries its time
NETWORK_INTERVAL = 60
FILESYSTEM_INTERVAL = 0  # FSEvents is push-based, 0 = no polling
LOCATION_INTERVAL = 300  # 5 minutes
NOTIFICATION_INTERVAL = 30
MESSAGES_INTERVAL = 15
BATTERY_INTERVAL = 300  # 5 minutes
SYSTEM_INTERVAL = 5     # sleep/wake detection + lock state polling
APPLIFECYCLE_INTERVAL = 10  # poll running apps for launches/quits
CALENDAR_INTERVAL = 1800    # 30 minutes
CALENDAR_HELPER = Path(__file__).resolve().parent.parent / "helpers" / "CalendarHelper.app"
LOCATION_HELPER = Path(__file__).resolve().parent.parent / "helpers" / "LocationHelper.app"
AUDIO_HELPER = Path(__file__).resolve().parent.parent / "helpers" / "AudioHelper.app"
AUDIO_DIR = DATA_DIR / "audio"   # <day>/<HHMMSS>-mic.m4a, -sys.m4a and .json
CAMERA_HELPER = Path(__file__).resolve().parent.parent / "helpers" / "CameraHelper.app"
CAMERA_DIR = DATA_DIR / "camera"  # <day>/<HHMMSS>.jpg
CAMERA_OUT = Path(tempfile.gettempdir()) / "snoopy_camera.json"
CAMERA_INTERVAL = int(os.environ.get("SNOOPY_CAMERA_INTERVAL", "300"))  # 0 = off
CAMERA_ON = DATA_DIR / ".camera-on"  # there while the panel's camera switch is on; off by default
# There once the camera has been on, so muting it keeps its place in the panel.
CAMERA_KNOWN = DATA_DIR / ".camera-known"
# There while screenshots are muted in the panel; on by default.
SCREEN_OFF = DATA_DIR / ".screen-off"
# Where the location helper writes its latest answer (the setup checklist reads it).
LOCATION_OUT = Path(tempfile.gettempdir()) / "snoopy_location.json"
OURA_INTERVAL = 3 * 3600    # the ring syncs whenever the phone app opens
OURA_PAT = os.environ.get("OURA_PAT", "")
USER_NAMES = frozenset(
    n.strip() for n in os.environ.get("SNOOPY_USER_NAMES", "").split(",") if n.strip()
)
MAIL_INTERVAL = 60          # poll every 60s
MAIL_SEED_DAYS = 1          # on first run, seed with last N days
NOTES_INTERVAL = 300        # 5 minutes
NOTES_SEED_DAYS = 7         # on first run, seed with last N days
REMINDERS_INTERVAL = 1800   # 30 minutes
ZOOM_INTERVAL = 15          # cheap window poll; participant scrape throttled to 5 min
SLACK_INTERVAL = 2          # NSWorkspace check (cheap); AX read every 2s while typing, else 10s
SLACK_HELPER = Path(__file__).resolve().parent.parent / "helpers" / "slack_helper"
WHATSAPP_INTERVAL = 2
WHATSAPP_HELPER = Path(__file__).resolve().parent.parent / "helpers" / "whatsapp_helper"
DISCORD_HELPER = Path(__file__).resolve().parent.parent / "helpers" / "discord_helper"
PAGECONTENT_INTERVAL = 2
PAGECONTENT_DEEP_REFETCH_S = 5
PAGECONTENT_DEEP_DOMAINS = frozenset({
    "chatgpt.com", "chat.com",
    "claude.ai",
    "gemini.google.com",
    "aistudio.google.com",
    "mail.google.com",
    "docs.google.com",
    "linkedin.com", "www.linkedin.com",
    "www.instagram.com",
    "x.com", "twitter.com",
    "www.youtube.com",
})
DOCK_INTERVAL = 5

# ── Screen capture (see snoopy/screen/policy.py for the rules) ─────────
SCREEN_ENABLED = os.environ.get("SNOOPY_SCREEN", "1") == "1"
SCREEN_INTERVAL = 2         # cheap window-list poll; captures happen far less often
SCREEN_DWELL_S = 4          # stay this long after a switch before the shot
SCREEN_CHECK_S = 15         # change check while you stay in one window
SCREEN_WINDOW_GAP_S = 60    # at most one kept frame per window per minute
SCREEN_RESTLESS_S = 300     # windows changing without your input (video, calls)
SCREEN_PROGRESS_S = 120     # work that keeps changing: a frame every 2 min
SCREEN_HOURLY_CAP = 120
SCREEN_PRESENT_S = 120      # no input for this long = idle: checks back off
SCREEN_IDLE_MAX_S = 1200    # ...doubling from SCREEN_CHECK_S up to this
SCREEN_QUALITY = 0.5        # HEIC quality; ~75 KB per frame at point size
SCREEN_SCALE = 1.0          # 1.0 = point size (1512x982 on a 14"); 2.0 = native Retina
# 0 = never delete. Screenshots are kept for now: they are the inputs of the
# training examples in SFT_DIR.
SCREEN_KEEP_DAYS = int(os.environ.get("SNOOPY_SCREEN_KEEP_DAYS", "0"))
SCREEN_MAX_BYTES = int(os.environ.get("SNOOPY_SCREEN_MAX_BYTES", "0"))
SCREEN_DIR = DATA_DIR / "screens"
SCREEN_TRACE = os.environ.get("SNOOPY_SCREEN_TRACE", "0") == "1"  # log every decision

# ── Understanding (see docs/UNDERSTANDING_DESIGN.md) ──────────────────
# Who writes the summaries, picked in the setup checklist (snoopy.summaries):
# "openai" or "claude" (Online, with your key), "local" (a model on this Mac,
# through MLX) or "log" (none: the timeline shows the raw logs). Unset, a key
# picks its service.
SUMMARIES = os.environ.get("SNOOPY_SUMMARIES", "")
# Nothing is sent to OpenAI or Anthropic unless their key is set.
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
CLAUDE_MODEL = os.environ.get("SNOOPY_CLAUDE_MODEL", "claude-haiku-5-5")
# The model "local" runs, from Hugging Face; downloaded only once picked.
MLX_MODEL = os.environ.get("SNOOPY_MLX_MODEL", "mlx-community/Qwen3.5-4B-MLX-4bit")
MODEL_PROGRESS = DATA_DIR / "model.json"  # how getting the local model is going
MODEL_READY = DATA_DIR / "model-ready"     # names the local model once it has worked
# The journal window is still being designed: hidden unless this is "1".
JOURNAL = os.environ.get("SNOOPY_JOURNAL", "0") == "1"
# Recordings are transcribed as they finish unless this is "0"; with it off
# they are kept, and transcribed only when you ask.
TRANSCRIBE = os.environ.get("SNOOPY_TRANSCRIBE", "1") != "0"
# Recordings are transcribed by ElevenLabs (its free plan covers 4.5 hours
# a month).
ELEVENLABS_API_KEY = os.environ.get("ELEVENLABS_API_KEY", "")
# Hours of audio a month sent to ElevenLabs; past this Snoopy stops
# transcribing until next month, so it stays inside the free plan.
ELEVENLABS_MONTHLY_HOURS = float(os.environ.get("SNOOPY_ELEVENLABS_MONTHLY_HOURS", "4"))
UNDERSTAND_MODEL = os.environ.get("SNOOPY_UNDERSTAND_MODEL", "gpt-6-luna")
# Every model call's exact input and output, kept as fine-tuning data.
SFT_DIR = DATA_DIR / "sft"
SFT_RECORD = os.environ.get("SNOOPY_SFT", "0") == "1"
# A model served by Ollama on this Mac (e.g. "qwen3-vl:4b"); when set it is
# used instead of OpenAI and nothing leaves the machine.
LOCAL_MODEL = os.environ.get("SNOOPY_LOCAL_MODEL", "")
UNDERSTAND_TIER = os.environ.get("SNOOPY_UNDERSTAND_TIER", "default")  # "flex": cheap, queued
UNDERSTAND_INTERVAL = 90         # seconds between worker runs
NOTE_MAX_FRAMES = 8              # frames per note call
NOTE_OPEN_WAIT_S = 600           # note a still-open run after this long
NOTE_IMAGE_QUALITY = 0.7         # JPEG quality of frames sent
# Dollars per million tokens (input, output) at the default tier; Flex and
# Batch are billed at half. Used only to report spend.
MODEL_PRICES = {"gpt-6-luna": (0.10, 0.50), "claude-haiku-5-5": (0.10, 0.50, 0.50, 2.50)}
LONG_PROMPT_TOKENS = 100_000  # past this, a 4-price model bills at its last two
SESSION_RELABEL_S = 600          # refresh the open session's label at most this often

# ── Linus continual training ─────────────────────────────────────────
# Paused by default: the Modal workspace is disabled, so every 12h cycle failed
# after rebuilding a ~760 MB dataset. Set SNOOPY_LINUS_AUTO_TRAIN=1 to re-enable.
LINUS_AUTO_TRAIN = os.environ.get("SNOOPY_LINUS_AUTO_TRAIN", "0") == "1"

# ── Journal (local LLM summaries) ─────────────────────────────────────
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
JOURNAL_MODEL = os.environ.get("SNOOPY_JOURNAL_MODEL", "qwen3:4b")
JOURNAL_KEEP_ALIVE = "30s"  # how long the model stays in RAM after a request
DOCK_HELPER = Path(__file__).resolve().parent.parent / "helpers" / "dock_helper"
CHROME_HELPER = Path(__file__).resolve().parent.parent / "helpers" / "chrome_helper"

# ── Buffer ─────────────────────────────────────────────────────────────
BUFFER_FLUSH_INTERVAL = 5  # seconds between flushes
BUFFER_MAX_SIZE = 500       # force flush if buffer exceeds this

# ── Browser history paths ──────────────────────────────────────────────
CHROME_HISTORY = Path("~/Library/Application Support/Google/Chrome/Default/History").expanduser()
CHROME_BOOKMARKS = Path(
    "~/Library/Application Support/Google/Chrome/Default/Bookmarks"
).expanduser()
ARC_HISTORY = Path("~/Library/Application Support/Arc/User Data/Default/History").expanduser()
ARC_BOOKMARKS = Path(
    "~/Library/Application Support/Arc/User Data/Default/Bookmarks"
).expanduser()
BRAVE_HISTORY = Path(
    "~/Library/Application Support/BraveSoftware/Brave-Browser/Default/History").expanduser()
EDGE_HISTORY = Path("~/Library/Application Support/Microsoft Edge/Default/History").expanduser()
SAFARI_HISTORY = Path("~/Library/Safari/History.db").expanduser()
FIREFOX_PROFILES = Path("~/Library/Application Support/Firefox/Profiles").expanduser()

# ── Shell history ──────────────────────────────────────────────────────
ZSH_HISTORY = Path(os.environ.get("HISTFILE", os.path.expanduser("~/.zsh_history")))

# ── Clipboard ──────────────────────────────────────────────────────────
CLIPBOARD_MAX_LENGTH = 10240  # 10 KB
CLIPBOARD_EXCLUDED_APPS = frozenset({
    "1Password",
    "1Password 7",
    "Bitwarden",
    "Keychain Access",
    "LastPass",
    "Dashlane",
})

# ── App lifecycle noise ───────────────────────────────────────────────
APP_EXCLUDED = frozenset({
    "Safari", "Music", "TV", "News", "Stocks", "Weather", "Phone", "Clock",
    "CoreServicesUIAgent", "CoreLocationAgent",
    "Cisco/Cisco Secure Client - Socket Filter",
    "Utilities/Nudge",
    "liquiddetectiond", "ManagedClient",
    "XProtect",
    "EscrowSecurityAlert", "TimeMachine/TMHelperAgent",
    "Setup Assistant", "Keychain Circle Notification",
    # Background helpers, not the user opening an app (40% of app_events
    # were screencaptureui alone)
    "screencaptureui", "FolderActionsDispatcher", "UniversalControl",
    "TextInputSwitcher", "System Events", "Photos", "Books", "Podcasts",
    "Python", "python",   # a script's interpreter, which ships as an .app
})

# ── Filesystem noise ─────────────────────────────────────────────────
FS_EXCLUDED_PATTERNS = (
    "/snoopy/data/",
    "/.git/objects/",
    "/.git/refs/remotes/",
    "/.git/FETCH_HEAD",
    "/.git/ORIG_HEAD",
    "/.git/modules/",
    "/__pycache__/",
    "/.pytest_cache/",
    "/.DS_Store",
    # Build artifacts
    "/target/",          # Rust
    "/node_modules/",
    "/.venv/", "/venv/", "/site-packages/",
    # Temp / download files
    ".crdownload", ".com.google.Chrome.", ".tmp", ".temp",
    # Log output
    "/logs/", ".traj.json",
    # More build/cache output (was ~80% of file_events in the last 2 months)
    "/.next/", "/build/", "/dist/", "/out/", ".noindex/", "/DerivedData/",
    "/.cache/", "/wandb/", "/.mypy_cache/", "/.ruff_cache/", "/.turbo/",
    "/.git/index", "/.git/logs/", "/.git/lfs/",
)

# ── Claude logs ────────────────────────────────────────────────────────
CLAUDE_PROJECTS_DIR = Path("~/.claude/projects").expanduser()
ANTIGRAVITY_DIR = Path("~/.gemini/antigravity").expanduser()
FOCUS_DIR = Path("~/Library/DoNotDisturb/DB").expanduser()
PHOTOS_DB = Path("~/Pictures/Photos Library.photoslibrary/database/Photos.sqlite").expanduser()
CLAUDE_CONTENT_PREVIEW_LEN = 100_000

# ── Filesystem watcher ─────────────────────────────────────────────────
FS_WATCH_PATHS = [
    os.path.expanduser("~/Documents"),
    os.path.expanduser("~/Downloads"),
    os.path.expanduser("~/Desktop"),
]
FS_DEBOUNCE_SECONDS = 1.0

# ── Network ────────────────────────────────────────────────────────────
NETWORK_LSOF_TIMEOUT = 5  # seconds

# ── Daemon health ──────────────────────────────────────────────────────
HEALTH_HEARTBEAT_INTERVAL = 60
HEALTH_CHECK_INTERVAL = 3600  # how often to run collector staleness checks
