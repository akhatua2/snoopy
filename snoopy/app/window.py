"""The Snoopy window: your days, opened from the menu bar.

A plain macOS window holding a web view. The page (web/index.html) ships
with Snoopy and is loaded from disk; it asks for data through a message
bridge, never over the network:

    page:   snoopy.call("day", {date: "2026-12-07"})  -> Promise
    Python: runs the request off the main thread, then resolves it.

Requests: days, day, frame (a screenshot as a data URL), icon (an app's icon),
ask (a question, answered with citations; the only one that calls a model).
"""

from __future__ import annotations

import base64
import json
import logging
import threading
import time
from pathlib import Path

import AppKit
import objc
import WebKit
from Foundation import NSURL, NSObject, NSString

from snoopy.app import data

log = logging.getLogger(__name__)

_WEB = Path(__file__).parent / "web"
_SIZE = (1180, 780)
_icons: dict[str, str | None] = {}


def _icon_url(name: str) -> str | None:
    """An app's icon as a PNG data URL (cached)."""
    if name in _icons:
        return _icons[name]
    from snoopy import menubar
    img = menubar._app_icon(name) if name else None
    url = None
    if img is not None:  # drawn at 64 px: the full icon is 1024 px and megabytes
        make = AppKit.NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_  # noqa: E501
        rep = make(None, 64, 64, 8, 4, True, False, AppKit.NSDeviceRGBColorSpace, 0, 0)
        AppKit.NSGraphicsContext.saveGraphicsState()
        AppKit.NSGraphicsContext.setCurrentContext_(
            AppKit.NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep))
        img.drawInRect_fromRect_operation_fraction_(((0, 0), (64, 64)), ((0, 0), (0, 0)),
                                                   AppKit.NSCompositingOperationCopy, 1.0)
        AppKit.NSGraphicsContext.restoreGraphicsState()
        png = rep.representationUsingType_properties_(AppKit.NSBitmapImageFileTypePNG, {})
        if png:
            url = "data:image/png;base64," + base64.b64encode(bytes(png)).decode()
    _icons[name] = url
    return url


def reply_js(payload: dict):
    """The script that hands a reply to the page, as an NSString AppKit owns.
    A Python str passed to AppKit crosses as a proxy that kept the str alive
    after WebKit was done with it, so every reply stayed in memory: a day with
    its screenshots is several MB, and the menu bar grew past 900 MB."""
    return NSString.alloc().initWithString_(f"window.__snoopyReply({json.dumps(payload)})")


class _Bridge(NSObject):
    """Receives page requests and answers them."""

    def initWithWebView_(self, web):
        self = objc.super(_Bridge, self).init()
        if self is None:
            return None
        self.web = web
        self.conn = data.open_conn()
        self.lock = threading.Lock()
        self.thumbs: dict[tuple[int, int], str | None] = {}
        return self

    def userContentController_didReceiveScriptMessage_(self, _controller, message):
        try:
            req = json.loads(message.body())
        except (TypeError, ValueError):
            return
        threading.Thread(target=self._handle, args=(req,), daemon=True).start()

    @objc.python_method
    def _handle(self, req: dict) -> None:
        rid, op, args = req.get("id"), str(req.get("op") or ""), req.get("args") or {}
        try:
            with self.lock:
                result = self._run(op, args)
            payload = {"id": rid, "ok": True, "result": result}
        except Exception as e:  # noqa: BLE001 - report to the page, keep the app alive
            log.warning("[window] %s failed: %s", op, e)
            payload = {"id": rid, "ok": False, "error": str(e)}
        self.performSelectorOnMainThread_withObject_waitUntilDone_(
            "evaluate:", reply_js(payload), False)

    def evaluate_(self, js):
        self.web.evaluateJavaScript_completionHandler_(js, None)

    @objc.python_method
    def _frame_url(self, fid: int, px: int) -> str | None:
        key = (fid, px)
        if key not in self.thumbs:
            f = data.frame(self.conn, fid, px)
            self.thumbs[key] = f["url"] if f else None
            if len(self.thumbs) > 3000:
                self.thumbs.pop(next(iter(self.thumbs)))
        return self.thumbs[key]

    @objc.python_method
    def _run(self, op: str, args: dict):
        now = time.time()
        if op == "days":
            return data.days(self.conn, now)
        if op == "day":
            d = data.day(self.conn, args["date"], now)
            shots, apps = data.media(d)
            d["shots"] = data.frame_urls(self.conn, shots)
            d["icons"] = {a: u for a in apps if (u := _icon_url(a))}
            return d
        if op == "thread":
            t = data.thread(self.conn, now)
            t["shots"] = data.frame_urls(self.conn, t["shots"])
            t["icons"] = {a: u for a in t.pop("apps") if (u := _icon_url(a))}
            t["faces"] = data.faces(self.conn, sorted({p for r in t["rows"] for p in r["people"]}))
            return t
        if op == "people":
            names = data.people_list(self.conn, now)
            return {"names": names, "faces": data.faces(self.conn, names)}
        if op == "person":
            t = data.person(self.conn, str(args.get("name", "")), now)
            apps = {m[3] for x in t["talks"] for m in x["msgs"] if m[3]}
            t["icons"] = {a: u for a in apps if (u := _icon_url(a))}
            t["faces"] = data.faces(self.conn, [t["name"]])
            return t
        if op == "ledger":
            return data.ledger(self.conn, now)
        if op == "leisure":
            t = data.leisure(self.conn, now)
            t["icons"] = {a: u for a in t.pop("apps") if (u := _icon_url(a))}
            return t
        if op == "frame":
            f = data.frame(self.conn, int(args["id"]), int(args.get("px", 480)))
            return f
        if op == "sources":
            from snoopy.understand import ask
            return ask.sources(self.conn, str(args.get("q", "")), now)
        if op == "icon":
            return _icon_url(str(args.get("app", "")))
        if op == "ask":
            from snoopy.understand import ask
            from snoopy.understand.provider import get_provider
            provider = get_provider()
            if provider is None:
                return {"answer": "Asking needs summaries. Pick Online or Local in the menu bar.",
                        "sources": [], "follow_ups": []}
            return ask.answer(self.conn, provider, str(args.get("q", "")), now)
        raise ValueError(f"unknown request {op}")


def resume_script(place: str | None) -> str | None:
    """The script that tells a new page where you were (the page's own
    snoopyPlace() output), or None if there's nothing usable to hand back."""
    try:
        p = json.loads(place) if place else None
    except ValueError:
        return None
    if not isinstance(p, dict):
        return None
    return f"window.snoopyResume = {json.dumps(p)};"


class SnoopyWindow(NSObject):
    """The window, built when opened. Closed, it lets go of its web view,
    whose page process otherwise stayed at 65 MB and grew with each open.
    It keeps only where you were, for the next open."""

    def init(self):
        self = objc.super(SnoopyWindow, self).init()
        if self is None:
            return None
        self.window = None
        self.web = None
        self.bridge = None
        self.place = None   # the page's last snoopyPlace(), JSON
        return self

    def show(self):
        if self.window is None:
            self._build()
        # While the window is open Snoopy is a normal app (Dock icon, ⌘-Tab,
        # an Edit menu for copy and paste); closed, it's menu-bar only again.
        AppKit.NSApp.setActivationPolicy_(AppKit.NSApplicationActivationPolicyRegular)
        _ensure_icon()
        _ensure_menu()
        AppKit.NSApp.activateIgnoringOtherApps_(True)
        self.window.makeKeyAndOrderFront_(None)
        self.web.evaluateJavaScript_completionHandler_(
            "window.snoopyRefresh && window.snoopyRefresh()", None)

    @objc.python_method
    def _build(self):
        style = (AppKit.NSWindowStyleMaskTitled | AppKit.NSWindowStyleMaskClosable
                 | AppKit.NSWindowStyleMaskMiniaturizable | AppKit.NSWindowStyleMaskResizable
                 | AppKit.NSWindowStyleMaskFullSizeContentView)
        screen = AppKit.NSScreen.mainScreen().visibleFrame()
        x = screen.origin.x + (screen.size.width - _SIZE[0]) / 2
        y = screen.origin.y + (screen.size.height - _SIZE[1]) / 2
        w = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            ((x, y), _SIZE), style, AppKit.NSBackingStoreBuffered, False)
        w.setTitle_("Snoopy")
        w.setTitlebarAppearsTransparent_(True)
        w.setTitleVisibility_(AppKit.NSWindowTitleHidden)
        w.setMinSize_((900, 560))
        w.setReleasedWhenClosed_(False)
        w.setAppearance_(AppKit.NSAppearance.appearanceNamed_(AppKit.NSAppearanceNameDarkAqua))
        w.setBackgroundColor_(AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(
            0.118, 0.118, 0.125, 1.0))
        w.setFrameAutosaveName_("SnoopyWindow")
        w.setDelegate_(self)

        cfg = WebKit.WKWebViewConfiguration.alloc().init()
        ucc = WebKit.WKUserContentController.alloc().init()
        if (resume := resume_script(self.place)) is not None:
            ucc.addUserScript_(WebKit.WKUserScript.alloc().initWithSource_injectionTime_forMainFrameOnly_(
                resume, WebKit.WKUserScriptInjectionTimeAtDocumentStart, True))
        cfg.setUserContentController_(ucc)
        web = WebKit.WKWebView.alloc().initWithFrame_configuration_(
            ((0, 0), _SIZE), cfg)
        web.setAutoresizingMask_(AppKit.NSViewWidthSizable | AppKit.NSViewHeightSizable)
        web.setValue_forKey_(False, "drawsBackground")
        self.bridge = _Bridge.alloc().initWithWebView_(web)
        ucc.addScriptMessageHandler_name_(self.bridge, "snoopy")
        w.setContentView_(web)
        index = _WEB / "index.html"
        web.loadFileURL_allowingReadAccessToURL_(NSURL.fileURLWithPath_(str(index)),
                                                 NSURL.fileURLWithPath_(str(_WEB)))
        self.window, self.web = w, web

    def windowWillClose_(self, _note):
        AppKit.NSApp.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)

        def got(place, _error):
            if isinstance(place, str) and place:
                self.place = place
            self._release()

        self.web.evaluateJavaScript_completionHandler_(
            "window.snoopyPlace && window.snoopyPlace()", got)

    @objc.python_method
    def _release(self):
        """Let go of the page once the window is closed. Opened again before
        the page answered, it stays."""
        if self.window is None or self.window.isVisible():
            return
        web = self.web
        web.configuration().userContentController().removeScriptMessageHandlerForName_("snoopy")
        web.stopLoading()
        self.window.setDelegate_(None)
        self.window.setContentView_(None)
        self.window = self.web = self.bridge = None


def _ensure_menu() -> None:
    """A minimal main menu, so ⌘C, ⌘V, ⌘A and ⌘W work in the window."""
    if AppKit.NSApp.mainMenu() is not None and AppKit.NSApp.mainMenu().numberOfItems():
        return
    bar = AppKit.NSMenu.alloc().init()

    def menu(title: str, items: list[tuple[str, str, str]]):
        top = AppKit.NSMenuItem.alloc().init()
        m = AppKit.NSMenu.alloc().initWithTitle_(title)
        for name, action, key in items:
            m.addItemWithTitle_action_keyEquivalent_(name, action, key)
        top.setSubmenu_(m)
        bar.addItem_(top)

    menu("Snoopy", [("Hide Snoopy", "hide:", "h")])
    menu("Edit", [("Undo", "undo:", "z"), ("Redo", "redo:", "Z"), ("Cut", "cut:", "x"),
                  ("Copy", "copy:", "c"), ("Paste", "paste:", "v"),
                  ("Select All", "selectAll:", "a")])
    menu("Window", [("Close", "performClose:", "w"), ("Minimize", "performMiniaturize:", "m")])
    AppKit.NSApp.setMainMenu_(bar)


_shared: SnoopyWindow | None = None


_icon_set = False


def _ensure_icon() -> None:
    """Show the aurora cat in the Dock and ⌘-Tab instead of the Python icon."""
    global _icon_set
    if _icon_set:
        return
    from snoopy import app_icon
    AppKit.NSApp.setApplicationIconImage_(app_icon.render(512))
    _icon_set = True


def open_window() -> None:
    """Show the window (main thread)."""
    global _shared
    if _shared is None:
        _shared = SnoopyWindow.alloc().init()
    _shared.show()
