"""The menu-bar app has all its code in memory from the start, so an update
to the files while it runs can't mix old code with new."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from snoopy import menubar

_ROOT = Path(__file__).resolve().parent.parent

# Run in its own process: here, other tests have already loaded everything.
# Follows every import written in the app's code, inside functions too, and
# prints the ones that would still be read from disk later.
_LATER = """
import ast, importlib.util, json, pathlib, sys
from snoopy import menubar

menubar.load_code()
loaded = {m for m in sys.modules if m.split(".")[0] in ("snoopy", "linus")}

def ours(name):
    return name.split(".")[0] in ("snoopy", "linus") and importlib.util.find_spec(name)

seen, todo, later = set(), ["snoopy.menubar"], set()
while todo:
    name = todo.pop()
    if name in seen:
        continue
    seen.add(name)
    if name not in loaded:
        later.add(name)
    spec = importlib.util.find_spec(name)
    if not (spec and spec.origin and spec.origin.endswith(".py")):
        continue
    for node in ast.walk(ast.parse(pathlib.Path(spec.origin).read_text())):
        if isinstance(node, ast.Import):
            todo += [a.name for a in node.names if ours(a.name)]
        elif isinstance(node, ast.ImportFrom) and node.module and ours(node.module):
            todo.append(node.module)
            if importlib.util.find_spec(node.module).submodule_search_locations:
                todo += [n for a in node.names if ours(n := f"{node.module}.{a.name}")]
print(json.dumps({"later": sorted(later), "seen": len(seen)}))
"""


def test_nothing_is_left_to_load_after_the_app_starts():
    out = subprocess.run([sys.executable, "-c", _LATER], cwd=_ROOT,
                         capture_output=True, text=True, check=True).stdout
    got = json.loads(out)
    assert got["seen"] > 30  # it did follow the imports
    assert got["later"] == []


def test_the_app_loads_its_code_before_it_shows_anything(monkeypatch, tmp_path):
    class Shown(Exception):
        pass

    def show():
        raise Shown

    steps = []
    monkeypatch.setattr(menubar, "_PIDFILE", tmp_path / "menubar.pid")
    monkeypatch.setattr(sys, "setswitchinterval", lambda _s: None)
    monkeypatch.setattr(menubar, "load_code", lambda: steps.append("code"))
    monkeypatch.setattr(menubar, "AppKit", SimpleNamespace(
        NSApplication=SimpleNamespace(sharedApplication=show)))
    with pytest.raises(Shown):
        menubar.main()
    assert steps == ["code"]
