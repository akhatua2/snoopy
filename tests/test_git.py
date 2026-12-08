"""Git collector: commits, pushes and checkouts from reflogs."""
import json
import sqlite3

from snoopy.collectors import git
from snoopy.db import Database
from snoopy.understand import slices

A, B, C = "a" * 40, "b" * 40, "c" * 40


def _log(path, *lines):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{o} {n} Dev <d@x> {ts} -0800\t{what}\n" for o, n, ts, what in lines))


def _repo(tmp_path):
    root = tmp_path / "proj"
    gd = root / ".git"
    _log(gd / "logs" / "refs" / "heads" / "main",
         ("0" * 40, A, 100, "commit (initial): first"),
         (A, B, 200, "commit: add reader"),
         (B, C, 300, "commit (amend): add reader, fixed"),
         (C, C, 310, "reset: moving to HEAD"))
    _log(gd / "logs" / "refs" / "heads" / "feat" / "x", (C, A, 400, "rebase (pick): step"),
         (C, B, 410, "rebase (finish): refs/heads/feat/x onto " + C))
    _log(gd / "logs" / "refs" / "remotes" / "origin" / "main",
         (A, C, 350, "update by push"), (C, C, 360, "fetch: fast-forward"))
    _log(gd / "logs" / "HEAD", (C, C, 390, "checkout: moving from main to feat/x"),
         (C, C, 395, "checkout: moving from main to main"))
    (root / "src").mkdir(parents=True)
    return root, gd


def _vals(evs):
    return [dict(zip(git.COLUMNS, e.values)) for e in evs]


def test_reflogs_give_commits_pushes_and_checkouts(tmp_path):
    root, gd = _repo(tmp_path)
    assert git.git_dir(root / "src") == (root, gd, gd)
    got = _vals(git.events_in(root, gd, gd, since=150,
                              files_of=lambda common, sha: ["a.py"]))
    seen = sorted((r["timestamp"], r["kind"], r["branch"], r["message"]) for r in got)
    assert seen == [(200, "commit", "main", "add reader"),
                    (300, "amend", "main", "add reader, fixed"),
                    (350, "push", "main", ""),
                    (390, "checkout", "feat/x", "from main"),
                    (410, "rebase", "feat/x", "refs/heads/feat/x onto " + C)]
    push = next(r for r in got if r["kind"] == "push")
    assert push["remote"] == "origin" and push["files"] is None
    assert json.loads(next(r for r in got if r["kind"] == "commit")["files"]) == ["a.py"]
    keys = frozenset(r["key"] for r in got)
    assert git.events_in(root, gd, gd, since=150, known=keys) == []


def test_worktree_git_file(tmp_path):
    main = tmp_path / "main" / ".git"
    wt_gd = main / "worktrees" / "w1"
    wt_gd.mkdir(parents=True)
    (wt_gd / "commondir").write_text("../..\n")
    wt = tmp_path / "w1"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {wt_gd}\n")
    assert git.git_dir(wt) == (wt, wt_gd, main.resolve())


def test_timeline_lines(tmp_path):
    root, gd = _repo(tmp_path)
    with Database(tmp_path / "t.db") as db:
        db.batch_insert("git_events", git.COLUMNS, [e.values for e in git.events_in(
            root, gd, gd, since=0, files_of=lambda c, s: ["a.py", "b.py"])])
    conn = sqlite3.connect(tmp_path / "t.db")
    lines = [t for _, t in slices._git(conn, 0, 1000)]
    assert "git committed on main in proj: add reader — changed 2 files: a.py, b.py" in lines
    assert "git push of main in proj to origin, 2 commits since the last push" in lines
    assert "git switched proj to branch feat/x (from main)" in lines
