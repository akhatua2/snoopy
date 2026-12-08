"""Build and install Snoopy.app, the wrapper the launch agents run through.

Running the agents as ``Snoopy.app/Contents/MacOS/Snoopy -m <module>``
(instead of bare ``.venv/bin/python3``) makes macOS list their privacy grants
as "Snoopy" with its icon. Signed with an Apple Development certificate when
one exists, grants survive rebuilds (and an icon change); an ad-hoc signature
works too but needs re-granting after each rebuild.
"""

from __future__ import annotations

import plistlib
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from snoopy import app_icon

BUNDLE_ID = "com.snoopy.app"
APP_PATH = Path.home() / "Applications" / "Snoopy.app"
EXECUTABLE = APP_PATH / "Contents" / "MacOS" / "Snoopy"

_ROOT = Path(__file__).resolve().parent.parent
_LAUNCHER_SRC = _ROOT / "helpers" / "snoopy_launcher.swift"
_WHY = "Snoopy keeps a private, local log of what you do on this Mac."


def _info_plist() -> dict:
    return {
        "CFBundleIdentifier": BUNDLE_ID,
        "CFBundleName": "Snoopy",
        "CFBundleDisplayName": "Snoopy",
        "CFBundleExecutable": "Snoopy",
        "CFBundleIconFile": "Snoopy",
        "CFBundlePackageType": "APPL",
        "CFBundleShortVersionString": "0.1",
        "CFBundleVersion": "1",
        "LSMinimumSystemVersion": "14.0",
        "LSUIElement": True,  # no Dock icon; the menu bar cat is the UI
        "SnoopyRoot": str(_ROOT),
        "NSAppleEventsUsageDescription":
            f"{_WHY} It reads the current browser tab title and similar app state.",
        "NSRemindersUsageDescription": f"{_WHY} It logs reminders you add or complete.",
        "NSRemindersFullAccessUsageDescription":
            f"{_WHY} It logs reminders you add or complete.",
    }


def signing_identity() -> str:
    """SHA-1 of an Apple Development identity, or "-" for ad-hoc signing."""
    out = subprocess.run(
        ["security", "find-identity", "-v", "-p", "codesigning"],
        capture_output=True, text=True,
    ).stdout
    m = re.search(r"\) ([0-9A-F]{40}) \"Apple Development:", out)
    return m.group(1) if m else "-"


def build(dest: Path = APP_PATH) -> Path:
    """Build, sign and install Snoopy.app at ``dest`` (replacing any old copy)."""
    with tempfile.TemporaryDirectory() as tmp:
        app = Path(tmp) / "Snoopy.app"
        macos = app / "Contents" / "MacOS"
        resources = app / "Contents" / "Resources"
        macos.mkdir(parents=True)
        resources.mkdir()

        subprocess.run(
            ["swiftc", "-O", "-o", str(macos / "Snoopy"), str(_LAUNCHER_SRC)], check=True,
        )
        app_icon.write_icns(resources / "Snoopy.icns")
        info = _info_plist()
        info.update(_bundle_python(macos / "SnoopyPython"))
        with open(app / "Contents" / "Info.plist", "wb") as f:
            plistlib.dump(info, f)

        subprocess.run(
            ["codesign", "--force", "--sign", signing_identity(),
             "--identifier", f"{BUNDLE_ID}.python", str(macos / "SnoopyPython"),
             *map(str, (app / "Contents" / "lib").glob("*.dylib"))],
            check=True, capture_output=True,
        )
        subprocess.run(
            ["codesign", "--force", "--sign", signing_identity(),
             "--identifier", BUNDLE_ID, str(app)],
            check=True, capture_output=True,
        )
        subprocess.run(["codesign", "--verify", "--strict", str(app)], check=True)

        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            shutil.rmtree(dest)
        shutil.move(str(app), dest)

    # Refresh Finder / System Settings' cached icon for the bundle.
    subprocess.run(["touch", str(dest)])
    return dest


def _bundle_python(dest: Path) -> dict:
    """Copy the project's Python into the bundle, for the menu bar.

    A process whose executable sits in Snoopy.app/Contents/MacOS is Snoopy to
    macOS, so the journal window shares the Dock icon the user pinned instead
    of showing a second one for python. The copy loads the real interpreter's
    library and standard library; the launcher adds the venv's packages.
    """
    real = (_ROOT / ".venv" / "bin" / "python3").resolve()
    shutil.copy2(real, dest)
    # It loads libpython from @executable_path/../lib, i.e. Contents/lib.
    lib = dest.parent.parent / "lib"
    lib.mkdir(exist_ok=True)
    for dylib in (real.parent.parent / "lib").glob("libpython*.dylib"):
        shutil.copy2(dylib, lib / dylib.name)
    site = next((_ROOT / ".venv" / "lib").glob("python3*/site-packages"))
    return {"SnoopyPythonHome": str(real.parent.parent), "SnoopySite": str(site)}


def program_arguments(module: str) -> list[str]:
    """launchd ProgramArguments that run ``python -m module`` via Snoopy.app."""
    return [str(EXECUTABLE), "-m", module]
