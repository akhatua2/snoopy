"""Git collector: commits, pushes and branch switches in repos on this Mac.

Saved files are recorded, but .git is left out, so the work that got
committed never showed. Git keeps a reflog for every branch: each line is
"<old> <new> <who> <epoch> <tz>\\t<what happened>". Reading those files
gives each commit with its branch and message, each push ("update by
push" on a remote-tracking branch) and each checkout, with no git command
and nothing to set up.

Repos are found from where files were saved and where Claude Code ran.
The files a commit changed come from ``git diff-tree``, run only when the
developer tools are installed (otherwise /usr/bin/git asks to install
them).
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Literal

from snoopy.buffer import Event
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

COLUMNS = ["timestamp", "repo", "branch", "kind", "sha", "message", "remote", "files", "key"]
_REPOS_KEY = "git_repos"
_FIND_S = 600            # look for new repos this often
_MAX_FILES = 30
KINDS = ("commit", "merge", "pull", "rebase", "cherry-pick", "revert")


def _git_at(d: Path) -> tuple[Path, Path, Path] | None | Literal[False]:
    """The repo whose work tree is ``d``; None if ``d`` has no .git; False
    if it has one that isn't a repo."""
    dot = d / ".git"
    try:
        if dot.is_dir():
            return d, dot, dot
        if not dot.is_file():
            return None
        line = dot.read_text(errors="replace").strip()
        if not line.startswith("gitdir:"):
            return False
        gd = Path(line[7:].strip())
        gd = gd if gd.is_absolute() else (d / gd).resolve()
        common = gd
        cf = gd / "commondir"
        if cf.is_file():
            c = Path(cf.read_text().strip())
            common = c if c.is_absolute() else (gd / c).resolve()
        return d, gd, common
    except OSError:
        return False


def git_dir(start: str | Path, cache: dict | None = None) -> tuple[Path, Path, Path] | None:
    """(work tree, its git dir, the common git dir) of the repo holding
    ``start``. A worktree's .git is a file naming its own git dir. ``cache``
    keeps the answer for each folder looked at, so folders that share
    parents are checked once."""
    cache = {} if cache is None else cache
    p = Path(start)
    walked = []
    found = None
    for d in [p, *p.parents]:
        if d in cache:
            found = cache[d]
            break
        walked.append(d)
        got = _git_at(d)
        if got is False:
            break
        if got:
            found = got
            break
        if d == Path.home() or d == d.parent:
            break
    for d in walked:
        cache[d] = found
    return found


def parse_line(line: str) -> tuple[str, str, float, str] | None:
    """(old sha, new sha, epoch, what happened) of one reflog line."""
    head, _, what = line.rstrip("\n").partition("\t")
    parts = head.split(" ")
    if len(parts) < 4:
        return None
    try:
        ts = float(parts[-2])
    except ValueError:
        return None
    return parts[0], parts[1], ts, what


def branch_entry(what: str) -> tuple[str, str] | None:
    """(kind, message) of a line in a local branch's reflog worth keeping."""
    verb, _, msg = what.partition(": ")
    kind = verb.split(" ")[0]
    if kind == "commit" and "(amend)" in verb:
        kind = "amend"
    elif kind == "rebase" and "finish" not in verb:
        return None
    if kind not in KINDS + ("amend",):
        return None
    return kind, msg.strip()


def events_in(root: Path, gd: Path, common: Path, since: float,
              files_of=None, known: frozenset[str] = frozenset()) -> list[Event]:
    """Every commit, push and checkout in the repo's reflogs since ``since``
    whose key isn't in ``known``. ``files_of(common, sha)`` lists what a
    commit changed."""
    out = []
    repo = str(root)

    def add(ts, branch, kind, sha, msg, remote=None):
        key = f"{repo}|{kind}|{sha}|{round(ts)}"
        if key in known:
            return
        files = files_of(common, sha) if files_of and kind not in ("push", "checkout") else None
        out.append(Event(table="git_events", columns=COLUMNS, values=(
            ts, repo, branch, kind, sha, msg, remote,
            json.dumps(files) if files else None, key)))

    heads = common / "logs" / "refs" / "heads"
    for f in sorted(heads.rglob("*")) if heads.is_dir() else []:
        if not f.is_file():
            continue
        branch = str(f.relative_to(heads))
        for line in _lines(f):
            got = parse_line(line)
            if not got or got[2] < since:
                continue
            old, new, ts, what = got
            entry = branch_entry(what)
            if entry:
                add(ts, branch, entry[0], new, entry[1])
    remotes = common / "logs" / "refs" / "remotes"
    for f in sorted(remotes.rglob("*")) if remotes.is_dir() else []:
        if not f.is_file() or f.name == "HEAD":
            continue
        remote, _, branch = str(f.relative_to(remotes)).partition("/")
        for line in _lines(f):
            got = parse_line(line)
            if got and got[2] >= since and got[3].startswith("update by push"):
                add(got[2], branch, "push", got[1], "", remote=remote)
    for line in _lines(gd / "logs" / "HEAD"):
        got = parse_line(line)
        if got and got[2] >= since and got[3].startswith("checkout: moving from "):
            frm, _, to = got[3][len("checkout: moving from "):].partition(" to ")
            if frm != to:
                add(got[2], to, "checkout", got[1], f"from {frm}")
    return out


def _lines(f: Path) -> list[str]:
    try:
        with open(f, errors="replace") as fh:
            return fh.readlines()
    except OSError:
        return []


def _has_git() -> bool:
    """Whether running git won't pop up the developer tools installer."""
    try:
        return subprocess.run(["xcode-select", "-p"], capture_output=True,
                              timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def changed_files(common: Path, sha: str) -> list[str] | None:
    try:
        r = subprocess.run(["git", f"--git-dir={common}", "diff-tree", "--no-commit-id",
                            "--name-only", "-r", "--root", "-m", sha],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    names = list(dict.fromkeys(n for n in r.stdout.splitlines() if n))
    return names[:_MAX_FILES] + ([f"and {len(names) - _MAX_FILES} more"]
                                 if len(names) > _MAX_FILES else [])


class GitCollector(BaseCollector):
    name = "git"
    interval = 30

    def setup(self) -> None:
        self._files_of = changed_files if _has_git() else None
        row = self.db.query("SELECT value FROM schema_meta WHERE key = ?", (_REPOS_KEY,))
        self._repos: dict[str, list[str]] = json.loads(row[0][0]) if row else {}
        self._mtimes: dict[str, float] = {}
        self._next_find = 0.0
        # First run: folders used in the last 90 days.
        self._found_to = time.time() - (_FIND_S * 2 if row else 90 * 86400)
        # Back to when Snoopy started recording files.
        first = self.db.query("SELECT MIN(timestamp) FROM file_events")[0][0]
        self._since = first or time.time() - 86400

    def _find_repos(self, now: float) -> None:
        """Repos holding files saved, or Claude Code sessions run, since the
        last look."""
        self._next_find = now + _FIND_S
        dirs = {d for (d,) in self.db.query(
            "SELECT DISTINCT directory FROM file_events WHERE timestamp >= ?", (self._found_to,))}
        dirs |= {d for (d,) in self.db.query(
            "SELECT DISTINCT cwd FROM claude_events WHERE timestamp >= ?", (self._found_to,))}
        self._found_to = now
        cache: dict = {}
        library = str(Path.home() / "Library") + os.sep
        new = 0
        for d in sorted(x for x in dirs if x and not x.startswith(library)):
            got = git_dir(d, cache)
            if not got:
                continue
            root, gd, common = got
            if str(root) not in self._repos:
                self._repos[str(root)] = [str(gd), str(common)]
                new += 1
        if new:
            self.db.executemany("INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
                                [(_REPOS_KEY, json.dumps(self._repos))])
            log.info("[git] watching %d repos (%d new)", len(self._repos), new)

    def _changed(self, gd: Path, common: Path) -> bool:
        """Whether any reflog of the repo changed since the last read."""
        latest = 0.0
        for base in {gd / "logs", common / "logs"}:
            try:
                latest = max(latest, max((p.stat().st_mtime for p in base.rglob("*")),
                                         default=0.0))
            except OSError:
                continue
        key = str(gd)
        if self._mtimes.get(key) == latest:
            return False
        self._mtimes[key] = latest
        return True

    def collect(self) -> None:
        now = time.time()
        if now >= self._next_find:
            self._find_repos(now)
        for root, (gd, common) in list(self._repos.items()):
            gd, common = Path(gd), Path(common)
            if not gd.exists():
                continue
            if not self._changed(gd, common):
                continue
            known = frozenset(k for (k,) in self.db.query(
                "SELECT key FROM git_events WHERE repo = ?", (root,)))
            self.buffer.push_many(events_in(Path(root), gd, common, self._since,
                                            self._files_of, known))
