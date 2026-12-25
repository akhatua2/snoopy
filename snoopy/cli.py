"""snoopy CLI — install, start, stop, and manage the snoopy daemon."""

import argparse
import plistlib
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from snoopy.config import DATA_DIR, DB_PATH, LOG_PATH, PID_PATH

_PLIST_LABEL = "com.snoopy.daemon"
_PLIST_DST = Path.home() / "Library/LaunchAgents" / f"{_PLIST_LABEL}.plist"


def _python() -> str:
    return sys.executable


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _is_running() -> bool:
    try:
        out = subprocess.run(
            ["launchctl", "list"], capture_output=True, text=True
        ).stdout
        return _PLIST_LABEL in out
    except OSError:
        return False


def _pid() -> int | None:
    if PID_PATH.exists():
        try:
            return int(PID_PATH.read_text().strip())
        except ValueError:
            pass
    return None


_AGENT_PATH = "/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
_AGENTS = {
    # label: (module, ProcessType, log file prefix)
    "com.snoopy.daemon": ("snoopy.daemon", "Background", "snoopy"),
    "com.snoopy.menubar": ("snoopy.menubar", "Interactive", "menubar"),
}


def _agent_plist_path(label: str) -> Path:
    return Path.home() / "Library/LaunchAgents" / f"{label}.plist"


def _generate_plist(label: str = _PLIST_LABEL) -> str:
    """LaunchAgent for one of Snoopy's processes. Runs through Snoopy.app when
    it is installed, so macOS shows privacy grants as "Snoopy"."""
    from snoopy import app_bundle

    module, process_type, log = _AGENTS[label]
    if app_bundle.EXECUTABLE.exists():
        program = app_bundle.program_arguments(module)
    else:
        program = [_python(), "-m", module]
    agent = {
        "Label": label,
        "ProgramArguments": program,
        "EnvironmentVariables": {
            "PATH": _AGENT_PATH,
            "SNOOPY_DATA_DIR": str(DATA_DIR),
        },
        "WorkingDirectory": str(_project_root()),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ProcessType": process_type,
        "StandardOutPath": f"{DATA_DIR}/{log}.stdout.log",
        "StandardErrorPath": f"{DATA_DIR}/{log}.stderr.log",
    }
    if process_type == "Background":
        agent["LowPriorityBackgroundIO"] = True
    return plistlib.dumps(agent).decode()


# ── Subcommands ──────────────────────────────────────────────────────────


def cmd_install(args: argparse.Namespace) -> None:
    """Build Snoopy.app, start recording and put the cat in the menu bar. The
    permissions are asked for in the cat's setup checklist, not here, so
    macOS shows them as Snoopy's rather than the terminal's."""
    from snoopy import app_bundle

    print()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    print(f"  Data folder        {DATA_DIR}")
    app_bundle.build()
    print(f"  Built Snoopy.app   {app_bundle.APP_PATH}")

    snoopy_hook = Path(_python()).parent / "snoopy-hook"
    if snoopy_hook.exists():
        if _register_claude_hooks(snoopy_hook, Path.home() / ".claude" / "settings.json"):
            print("  Claude Code hooks added")

    for label in _AGENTS:
        plist = _agent_plist_path(label)
        plist.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["launchctl", "unload", str(plist)], capture_output=True)
        plist.write_text(_generate_plist(label))
        subprocess.run(["launchctl", "load", "-w", str(plist)], capture_output=True)

    time.sleep(1)
    if _is_running():
        print("  Recording started")
        print("  The cat is in your menu bar")
        zshrc = Path.home() / ".zshrc"
        if not (zshrc.exists() and "EXTENDED_HISTORY" in zshrc.read_text(errors="replace")):
            # zsh only keeps when each command ran with this on, and Snoopy needs it.
            print("\n  To record terminal commands too, add these two lines to ~/.zshrc"
                  "\n    setopt EXTENDED_HISTORY\n    setopt INC_APPEND_HISTORY")
        print("\n  Click the cat in the menu bar to finish setting up.\n")
    else:
        print(f"\n  Snoopy didn't start. What went wrong is in {DATA_DIR}/snoopy.stderr.log\n")


def _register_claude_hooks(hook_path: Path, settings_path: Path) -> bool:
    import json
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings = {}
    if settings_path.exists():
        try:
            settings = json.loads(settings_path.read_text())
        except json.JSONDecodeError:
            # Overwriting would wipe the person's own settings; skip instead.
            print(f"  Skipped Claude Code hooks, {settings_path} isn't plain JSON")
            return False

    hooks = settings.setdefault("hooks", {})
    hook_cmd = str(hook_path)
    stop_entry = {"matcher": "", "hooks": [{"type": "command", "command": hook_cmd}]}
    start_entry = {
        "matcher": "",
        "hooks": [{"type": "command", "command": f"{hook_cmd} session-start"}],
    }

    events = [
        ("Stop", stop_entry), ("SessionStart", start_entry),
        ("SessionEnd", stop_entry),
    ]
    for event, entry in events:
        entries = hooks.setdefault(event, [])
        entries[:] = [e for e in entries if "snoopy-hook" not in json.dumps(e)]
        entries.append(entry)

    settings_path.write_text(json.dumps(settings, indent=2))
    return True


def _remove_claude_hooks(settings_path: Path) -> None:
    import json

    try:
        settings = json.loads(settings_path.read_text())
    except (OSError, json.JSONDecodeError):
        return
    hooks = settings.get("hooks", {})
    for event in list(hooks):
        hooks[event] = [e for e in hooks[event] if "snoopy-hook" not in json.dumps(e)]
        if not hooks[event]:
            del hooks[event]
    settings_path.write_text(json.dumps(settings, indent=2))


def cmd_uninstall(args: argparse.Namespace) -> None:
    print("\n  snoopy uninstall")
    print("  ──────────────────\n")

    for label in _AGENTS:
        plist = _agent_plist_path(label)
        if plist.exists():
            subprocess.run(["launchctl", "unload", str(plist)], capture_output=True)
            plist.unlink()
            print(f"  [+] Removed {label}")
    subprocess.run(["pkill", "-f", "snoopy.daemon"], capture_output=True)
    subprocess.run(["pkill", "-f", "snoopy.menubar"], capture_output=True)
    from snoopy import app_bundle

    if app_bundle.APP_PATH.exists():
        shutil.rmtree(app_bundle.APP_PATH)
        print(f"  [+] Removed {app_bundle.APP_PATH}")
    _remove_claude_hooks(Path.home() / ".claude" / "settings.json")

    if args.remove_data:
        if DATA_DIR.exists():
            shutil.rmtree(DATA_DIR)
            print(f"  [+] Data directory removed: {DATA_DIR}")
    else:
        print(f"  [ ] Data directory kept at: {DATA_DIR}")
        print("      To remove: snoopy uninstall --remove-data")

    print("\n  snoopy uninstalled\n")


def cmd_start(args: argparse.Namespace) -> None:
    if _is_running():
        print("snoopy daemon is already running")
        return

    if not _PLIST_DST.exists():
        print("LaunchAgent not found. Run: snoopy install")
        return

    subprocess.run(["launchctl", "load", "-w", str(_PLIST_DST)], capture_output=True)
    time.sleep(1)
    if _is_running():
        print("snoopy daemon started")
    else:
        print("failed to start — check: snoopy logs")


def cmd_stop(args: argparse.Namespace) -> None:
    if not _is_running():
        print("snoopy daemon is not running")
        return

    subprocess.run(["launchctl", "unload", str(_PLIST_DST)], capture_output=True)
    print("snoopy daemon stopped")


def cmd_restart(args: argparse.Namespace) -> None:
    if _is_running():
        subprocess.run(["launchctl", "unload", str(_PLIST_DST)], capture_output=True)
        print("snoopy daemon stopped")

    time.sleep(1)

    if not _PLIST_DST.exists():
        print("LaunchAgent not found. Run: snoopy install")
        return

    subprocess.run(["launchctl", "load", "-w", str(_PLIST_DST)], capture_output=True)
    time.sleep(1)
    if _is_running():
        print("snoopy daemon started")
    else:
        print("failed to start — check: snoopy logs")


def cmd_status(args: argparse.Namespace) -> None:
    running = _is_running()
    pid = _pid()

    print("\n  snoopy status")
    print("  ──────────────────\n")
    print(f"  Daemon       {'running' if running else 'stopped'}" +
          (f" (pid {pid})" if running and pid else ""))
    print(f"  Data dir     {DATA_DIR}")
    print(f"  LaunchAgent  {'installed' if _PLIST_DST.exists() else 'not installed'}")

    if DB_PATH.exists():
        size_mb = DB_PATH.stat().st_size / (1024 * 1024)
        print(f"  Database     {size_mb:.1f} MB")

        try:
            conn = sqlite3.connect(str(DB_PATH))
            cur = conn.cursor()
            cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = [r[0] for r in cur.fetchall() if not r[0].startswith("sqlite_")]
            total = 0
            for t in tables:
                cur.execute(f"SELECT COUNT(*) FROM [{t}]")
                count = cur.fetchone()[0]
                total += count
            conn.close()
            print(f"  Events       {total:,} across {len(tables)} tables")
        except sqlite3.Error:
            pass
    else:
        print("  Database     not created yet")

    print()


def cmd_logs(args: argparse.Namespace) -> None:
    log_file = LOG_PATH
    if not log_file.exists():
        stderr_log = DATA_DIR / "snoopy.stderr.log"
        if stderr_log.exists():
            log_file = stderr_log
        else:
            print(f"No log files found at {DATA_DIR}")
            return

    lines = log_file.read_text().splitlines()
    n = args.lines
    for line in lines[-n:]:
        print(line)


def cmd_menubar(args: argparse.Namespace) -> None:
    from snoopy.menubar import main as menubar_main
    menubar_main()


def cmd_health(args: argparse.Namespace) -> None:
    import datetime as dt

    from snoopy.health import run_checks

    if not DB_PATH.exists():
        print("No database yet.")
        return

    from snoopy.health import data_quality, missing_helpers, run_statuses, step_troubles
    from snoopy.understand import slices

    conn = sqlite3.connect(str(DB_PATH))
    results = run_checks(conn)
    statuses = run_statuses(conn)
    troubles = step_troubles(conn)
    unreachable = slices.world(conn)
    issues = data_quality(conn)
    conn.close()
    helpers = missing_helpers()

    icons = {"ok": "✓", "stale": "✗", "no_data": "✗", "unknown": "?"}
    print("\n  snoopy health\n  ──────────────────\n")
    any_stale = False
    for r in results:
        age = ""
        if r.last_row is not None:
            hrs = (dt.datetime.now().timestamp() - r.last_row) / 3600
            age = f"last row {hrs:.1f}h ago"
        elif r.status != "unknown":
            age = "no rows ever"
        line = f"  {icons[r.status]}  {r.name:<20} {r.status:<8} {age}"
        print(line)
        if r.note and r.status != "ok":
            print(f"       {r.note}")
        any_stale = any_stale or r.stale

    bad_runs = [s for s in statuses if s.status != "ok"]
    print("\n  collectors running")
    if not statuses:
        print("  ?  no run status yet (written by the daemon after restart)")
    elif not bad_runs:
        print(f"  ✓  all {len(statuses)} collectors completing cycles without errors")
    for s in bad_runs:
        detail = f"{s.errors_since_ok} failed cycles: {s.error}" if s.status == "erroring" \
            else "no successful cycle recently"
        print(f"  ✗  {s.name:<20} {s.status:<12} {detail[:110]}")

    print("\n  reading your day")
    if unreachable:
        since = dt.datetime.fromtimestamp(unreachable["since"])
        print(f"  ✗  can't reach the model since {since:%a %H:%M}, will catch up: "
              f"{unreachable.get('error', '')[:80]}")
    for t in troubles:
        last = dt.datetime.fromtimestamp(t.last)
        print(f"  ✗  {t.name:<20} {t.failed} of the last {t.tries} tries failed, "
              f"last {last:%a %H:%M}: {t.error[:110]}")
    if not unreachable and not troubles:
        print("  ✓  no step keeps failing")

    measured = sorted((s for s in statuses if s.cpu_share is not None),
                      key=lambda s: -(s.cpu_share or 0))
    if measured:
        print("\n  collector CPU since the recorder started (share of one core,"
              " saved every 5 minutes)")
        for s in measured:
            print(f"     {s.name:<20} {100 * (s.cpu_share or 0):5.2f}%   {s.runs} runs, "
                  f"{1000 * s.cpu_s / max(s.runs, 1):.1f} ms each")

    print("\n  helpers")
    if helpers:
        for h in helpers:
            print(f"  ✗  {h} missing or not executable")
    else:
        print("  ✓  all helper binaries present")

    print("\n  data quality")
    if not issues:
        print("  ✓  no duplicates, empty key columns, or future-dated rows")
    for i in issues:
        print(f"  ✗  {i.table:<20} {i.problem}")
    print()
    if any_stale or bad_runs or unreachable or troubles or helpers or issues:
        raise SystemExit(1)


def cmd_journal(args: argparse.Namespace) -> None:
    import datetime as dt

    from snoopy.journal import write_journal

    today = dt.date.today()
    if args.since:
        start = dt.date.fromisoformat(args.since)
    else:
        start = today - dt.timedelta(days=args.days - 1)
    end = dt.date.fromisoformat(args.until) if args.until else today

    def progress(i, n, s):
        print(f"  [{i}/{n}] {dt.datetime.fromtimestamp(s.start):%a %H:%M}  {s.title}")

    for path in write_journal(start, end, progress):
        print(f"wrote {path}")


def cmd_cost(args: argparse.Namespace) -> None:
    import datetime as dt
    import sqlite3

    from snoopy.config import DB_PATH
    from snoopy.understand.worker import spend

    since = (dt.datetime.combine(dt.date.today(), dt.time())
             - dt.timedelta(days=args.days - 1))
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = spend(conn, since.timestamp())
    except sqlite3.OperationalError:
        rows = []
    print(f"Model spend since {since:%a %b %d}:")
    if not rows:
        print("  no calls")
    total = 0.0
    for purpose, n, failed, inp, out, usd in rows:
        total += usd or 0
        print(f"  {purpose:14} {n:5} calls ({failed or 0} failed)  "
              f"{(inp or 0) / 1e3:8.0f}k in {(out or 0) / 1e3:6.1f}k out  ${usd or 0:.4f}")
    print(f"  {'total':14} {'':>34}  ${total:.4f}")


def cmd_app(args: argparse.Namespace) -> None:
    """Build Snoopy.app and point the launch agents at it."""
    from snoopy import app_bundle

    path = app_bundle.build()
    signed = app_bundle.signing_identity() != "-"
    print(f"  [+] Built {path} ({'signed' if signed else 'ad-hoc signed'})")
    for label in _AGENTS:
        plist = _agent_plist_path(label)
        if not plist.exists():
            continue
        subprocess.run(["launchctl", "unload", str(plist)], capture_output=True)
        plist.write_text(_generate_plist(label))
        subprocess.run(["launchctl", "load", "-w", str(plist)], capture_output=True)
        print(f"  [+] {label} now runs through Snoopy.app")
    print("\n  Grant Snoopy in System Settings > Privacy & Security:"
          "\n  Full Disk Access, Accessibility, Screen & System Audio Recording.")


# ── Main ─────────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="snoopy",
        description="macOS activity collection daemon",
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("install", help="install and start the snoopy daemon")

    p_uninstall = sub.add_parser("uninstall", help="stop and remove snoopy")
    p_uninstall.add_argument("--remove-data", action="store_true",
                             help="also delete collected data")

    sub.add_parser("start", help="start the daemon")
    sub.add_parser("stop", help="stop the daemon")
    sub.add_parser("restart", help="restart the daemon")
    sub.add_parser("status", help="show daemon status and stats")
    sub.add_parser("menubar", help="launch the macOS menu bar app")
    sub.add_parser("app", help="build Snoopy.app and run the agents through it")

    p_logs = sub.add_parser("logs", help="show recent log output")
    p_logs.add_argument("-n", "--lines", type=int, default=30,
                        help="number of lines to show (default: 30)")

    sub.add_parser("health", help="check whether every collector is still recording")

    p_journal = sub.add_parser(
        "journal", help="summarize activity into daily Markdown with a local model")
    p_journal.add_argument("--days", type=int, default=1,
                           help="number of days ending today (default: 1)")
    p_journal.add_argument("--since", help="first day, YYYY-MM-DD (overrides --days)")
    p_journal.add_argument("--until", help="last day, YYYY-MM-DD (default: today)")

    p_cost = sub.add_parser("cost", help="show what screen understanding has cost")
    p_cost.add_argument("--days", type=int, default=1,
                        help="number of days ending today (default: 1)")

    args = parser.parse_args()

    commands = {
        "install": cmd_install,
        "uninstall": cmd_uninstall,
        "start": cmd_start,
        "stop": cmd_stop,
        "restart": cmd_restart,
        "status": cmd_status,
        "logs": cmd_logs,
        "menubar": cmd_menubar,
        "app": cmd_app,
        "journal": cmd_journal,
        "health": cmd_health,
        "cost": cmd_cost,
    }

    if args.command in commands:
        commands[args.command](args)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
