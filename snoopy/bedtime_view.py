"""Draws the bedtime nudge (see snoopy/bedtime.py) out of the notch.

One borderless window sits over the notch at its exact size and springs
open into the step: a line, a card over a blurred screen, or the whole
screen. The cat peeks up from its bottom edge. The menu bar app owns this
and calls show / update / hide.
"""

from __future__ import annotations

import subprocess

import AppKit
import objc
import Quartz
from Foundation import NSObject

from snoopy import bedtime, cat_icon

_CREAM = (0xF2 / 255, 0xEF / 255, 0xE6 / 255)
_TEXT = (0xF4 / 255, 0xF2 / 255, 0xEE / 255)
_DIM = (0x8E / 255, 0x8A / 255, 0x82 / 255)
_LAMP = (0xFF / 255, 0xB7 / 255, 0x5E / 255)
_MORE = (0x1F / 255, 0x1E / 255, 0x22 / 255)

_NOTCH = (186.0, 37.0)  # fallback when the screen has no notch
_LINE = (430.0, 70.0)
_CARD = (560.0, 262.0)
_SPRING = (0.22, 1.2, 0.32, 1.0)


def _c(rgb, a=1.0):
    return AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(*rgb, a)


def _font(size, weight=0.0):
    f = AppKit.NSFont.systemFontOfSize_weight_(size, weight)
    d = f.fontDescriptor().fontDescriptorWithDesign_(AppKit.NSFontDescriptorSystemDesignRounded)
    return AppKit.NSFont.fontWithDescriptor_size_(d, size) if d else f


def _tabular(font):
    d = font.fontDescriptor().fontDescriptorByAddingAttributes_(
        {
            AppKit.NSFontFeatureSettingsAttribute: [
                {
                    AppKit.NSFontFeatureTypeIdentifierKey: 6,  # number spacing
                    AppKit.NSFontFeatureSelectorIdentifierKey: 0,
                }
            ]
        }
    )  # monospaced
    return AppKit.NSFont.fontWithDescriptor_size_(d, font.pointSize())


class _Flipped(AppKit.NSView):
    def isFlipped(self):
        return True


def _label(frame, text, font, rgb, align=AppKit.NSTextAlignmentLeft):
    t = AppKit.NSTextField.labelWithString_("")
    t.setFrame_(frame)
    t.setFont_(font)
    t.setTextColor_(_c(rgb))
    t.setAlignment_(align)
    t.setLineBreakMode_(AppKit.NSLineBreakByWordWrapping)
    t.setMaximumNumberOfLines_(0)
    t.setStringValue_(text)
    return t


def _attr(parts, align=AppKit.NSTextAlignmentLeft):
    """[(text, font, rgb)] as one attributed string."""
    out = AppKit.NSMutableAttributedString.alloc().init()
    para = AppKit.NSMutableParagraphStyle.alloc().init()
    para.setAlignment_(align)
    for text, font, rgb in parts:
        out.appendAttributedString_(
            AppKit.NSAttributedString.alloc().initWithString_attributes_(
                text,
                {
                    AppKit.NSFontAttributeName: font,
                    AppKit.NSForegroundColorAttributeName: _c(rgb),
                    AppKit.NSParagraphStyleAttributeName: para,
                },
            )
        )
    return out


def _button(frame, title, bg, fg, target, action):
    b = AppKit.NSButton.alloc().initWithFrame_(frame)
    b.setBordered_(False)
    b.setWantsLayer_(True)
    b.layer().setBackgroundColor_(_c(bg).CGColor())
    b.layer().setCornerRadius_(14)
    b.setAttributedTitle_(_attr([(title, _font(15, 0.35), fg)], AppKit.NSTextAlignmentCenter))
    b.setTarget_(target)
    b.setAction_(action)
    return b


def _cat(height, asleep):
    p = cat_icon.pose(cat_icon.SLEEP if asleep else cat_icon.IDLE, 2.0 if asleep else 0.0)
    img = cat_icon.render(p, mono=False, height=height, tile=False)
    v = AppKit.NSImageView.alloc().initWithFrame_(((0, 0), img.size()))
    v.setImage_(img)
    v.setImageScaling_(AppKit.NSImageScaleNone)
    return v


def _text_width(text, font):
    return (
        AppKit.NSAttributedString.alloc()
        .initWithString_attributes_(text, {AppKit.NSFontAttributeName: font})
        .size()
        .width
    )


class BedtimeView(NSObject):
    """Created once by the menu bar app; `on_snooze` and `on_sleep` are
    called with no arguments when you pick a button."""

    def initWithSnooze_sleep_(self, on_snooze, on_sleep):
        self = objc.super(BedtimeView, self).init()
        if self is None:
            return None
        self._on_snooze, self._on_sleep = on_snooze, on_sleep
        self._level = 0
        self._win = None
        self._veil = None
        self._left_labels = []
        self._big = None
        return self

    # ── geometry ────────────────────────────────────────────────────────

    @objc.python_method
    def _screen(self):
        return AppKit.NSScreen.mainScreen() or AppKit.NSScreen.screens()[0]

    @objc.python_method
    def _notch(self, screen):
        f = screen.frame()
        try:
            top = screen.safeAreaInsets().top
            left = screen.auxiliaryTopLeftArea().size.width
            right = screen.auxiliaryTopRightArea().size.width
            if top > 0 and left and right:
                return f.size.width - left - right, top
        except AttributeError:
            pass
        return _NOTCH

    @objc.python_method
    def _rect(self, screen, w, h):
        f = screen.frame()
        return ((f.origin.x + (f.size.width - w) / 2, f.origin.y + f.size.height - h), (w, h))

    # ── windows ─────────────────────────────────────────────────────────

    @objc.python_method
    def _make_window(self, screen):
        w = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            self._rect(screen, *self._notch(screen)),
            AppKit.NSWindowStyleMaskBorderless | AppKit.NSWindowStyleMaskNonactivatingPanel,
            AppKit.NSBackingStoreBuffered,
            False,
        )
        w.setLevel_(AppKit.NSStatusWindowLevel + 2)
        w.setOpaque_(False)
        w.setBackgroundColor_(AppKit.NSColor.clearColor())
        w.setHasShadow_(False)
        w.setCollectionBehavior_(
            AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
            | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
            | AppKit.NSWindowCollectionBehaviorStationary
        )
        w.setHidesOnDeactivate_(False)
        root = _Flipped.alloc().initWithFrame_(((0, 0), (10, 10)))
        root.setWantsLayer_(True)
        root.layer().setBackgroundColor_(AppKit.NSColor.blackColor().CGColor())
        root.layer().setMasksToBounds_(True)
        root.layer().setCornerRadius_(12)
        # flipped view: the layer's max-y corners are the bottom ones
        root.layer().setMaskedCorners_(
            Quartz.kCALayerMinXMaxYCorner | Quartz.kCALayerMaxXMaxYCorner
        )
        root.setAutoresizingMask_(AppKit.NSViewWidthSizable | AppKit.NSViewHeightSizable)
        w.setContentView_(root)
        return w

    @objc.python_method
    def _make_veil(self, screen):
        v = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            screen.frame(), AppKit.NSWindowStyleMaskBorderless, AppKit.NSBackingStoreBuffered, False
        )
        v.setLevel_(AppKit.NSStatusWindowLevel + 1)
        v.setOpaque_(False)
        v.setBackgroundColor_(AppKit.NSColor.clearColor())
        v.setCollectionBehavior_(
            AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
            | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
            | AppKit.NSWindowCollectionBehaviorStationary
        )
        blur = AppKit.NSVisualEffectView.alloc().initWithFrame_(((0, 0), screen.frame().size))
        blur.setMaterial_(AppKit.NSVisualEffectMaterialFullScreenUI)
        blur.setBlendingMode_(AppKit.NSVisualEffectBlendingModeBehindWindow)
        blur.setState_(AppKit.NSVisualEffectStateActive)
        blur.setAppearance_(AppKit.NSAppearance.appearanceNamed_(AppKit.NSAppearanceNameDarkAqua))
        shade = AppKit.NSView.alloc().initWithFrame_(((0, 0), screen.frame().size))
        shade.setWantsLayer_(True)
        shade.layer().setBackgroundColor_(_c((0.02, 0.02, 0.03), 0.35).CGColor())
        blur.addSubview_(shade)
        v.setContentView_(blur)
        v.setAlphaValue_(0.0)
        return v

    # ── content per step ────────────────────────────────────────────────

    @objc.python_method
    def _fill(self, level, size, left, last_night, clock):
        root = self._win.contentView()
        for s in list(root.subviews()):
            s.removeFromSuperview()
        self._left_labels, self._big = [], None
        box = _Flipped.alloc().initWithFrame_(((0, 0), size))
        w, h = size
        cat = None
        if level == bedtime.LINE:
            cat = _cat(34, asleep=False)
            cat.setFrameOrigin_((22, h - cat.frame().size.height))
            box.addSubview_(
                _label(
                    ((74, h - 13 - 17 - 21), (w - 98, 21)), "Getting late", _font(16, 0.4), _TEXT
                )
            )
            sub = _label(((74, h - 13 - 17), (w - 98, 18)), "", _font(13, 0.23), _DIM)
            self._left_labels.append((sub, _font(13, 0.23), " if you go now"))
            box.addSubview_(sub)
        elif level == bedtime.CARD:
            box.addSubview_(
                _label(((34, 58), (w - 68, 38)), "Time to wrap up", _font(30, 0.4), _TEXT)
            )
            sub = _label(((34, 102), (400, 46)), "", _font(15, 0.23), _DIM)
            tail = " if you go now."
            if last_night:
                tail += f" Last night you got {bedtime.hours_text(last_night)}."
            self._left_labels.append((sub, _font(15, 0.23), tail))
            box.addSubview_(sub)
            self._buttons(box, 34, h - 30 - 46)
            cat = _cat(72, asleep=True)
            cf = cat.frame().size
            cat.setFrameOrigin_((w - 34 - cf.width, h - cf.height))
        else:
            glow = Quartz.CAGradientLayer.layer()
            glow.setType_(Quartz.kCAGradientLayerRadial)
            glow.setColors_([_c(_LAMP, 0.16).CGColor(), _c(_LAMP, 0.0).CGColor()])
            glow.setStartPoint_((0.5, 1.05))
            glow.setEndPoint_((0.5 + 0.35, 1.05 - 0.45 * w / h * 0.5))
            glow.setFrame_(((0, 0), size))
            box.setWantsLayer_(True)
            box.layer().addSublayer_(glow)
            mid = AppKit.NSTextAlignmentCenter
            box.addSubview_(_label(((0, 66), (w, 20)), clock, _font(15, 0.23), _DIM, mid))
            top = h * 0.26
            box.addSubview_(
                _label(((0, top), (w, 50)), "Time for bed", _font(40, 0.45), _TEXT, mid)
            )
            big = AppKit.NSTextField.labelWithString_("")
            big.setFrame_(((0, top + 70), (w, 170)))
            self._big = big
            box.addSubview_(big)
            box.addSubview_(
                _label(
                    ((0, top + 250), (w, 24)),
                    "of sleep left if you go now",
                    _font(17, 0.23),
                    _DIM,
                    mid,
                )
            )
            bw = 170 + 10 + 175
            self._buttons(box, (w - bw) / 2, top + 310)
            cat = _cat(220, asleep=True)
            cf = cat.frame().size
            cat.setFrameOrigin_(((w - cf.width) / 2, h - cf.height))
        self._cat = cat
        if cat is not None:
            final = cat.frame().origin
            cat.setFrameOrigin_((final.x, final.y + cat.frame().size.height + 4))
            self._cat_at = final
            box.addSubview_(cat)
        box.setAlphaValue_(0.0)
        root.addSubview_(box)
        self._box = box
        self.update(left)

    @objc.python_method
    def _buttons(self, box, x, y):
        box.addSubview_(
            _button(
                ((x, y), (170, 46)), "Sleep the screen", _CREAM, (0, 0, 0), self, "sleepScreen:"
            )
        )
        box.addSubview_(
            _button(((x + 180, y), (175, 46)), "20 more minutes", _MORE, _TEXT, self, "snooze:")
        )

    # ── public ──────────────────────────────────────────────────────────

    @objc.python_method
    def update(self, left: int) -> None:
        """Refresh the sleep-left numbers."""
        for label, font, tail in self._left_labels:
            label.setAttributedStringValue_(
                _attr([(bedtime.hours_text(left), font, _LAMP), (tail, font, _DIM)])
            )
        if self._big is not None:
            h, m = divmod(max(0, left), 60)
            big, small = _tabular(_font(150, 0.3)), _font(63, 0.23)
            self._big.setAttributedStringValue_(
                _attr(
                    [
                        (str(h), big, _LAMP),
                        ("h ", small, _LAMP),
                        (f"{m:02d}", big, _LAMP),
                        ("m", small, _LAMP),
                    ],
                    AppKit.NSTextAlignmentCenter,
                )
            )

    @objc.python_method
    def show(self, level: int, left: int, last_night: int | None, clock: str) -> None:
        if level == self._level:
            self.update(left)
            return
        screen = self._screen()
        if self._win is None:
            self._win = self._make_window(screen)
        if level >= bedtime.CARD and self._veil is None:
            self._veil = self._make_veil(screen)
        f = screen.frame()
        size = {bedtime.LINE: _LINE, bedtime.CARD: _CARD}.get(level, (f.size.width, f.size.height))
        if not self._level:
            self._win.setFrame_display_(self._rect(screen, *self._notch(screen)), True)
        self._win.orderFrontRegardless()
        self._fill(level, size, left, last_night, clock)
        radius = {bedtime.LINE: 30, bedtime.CARD: 40}.get(level, 0)
        if level >= bedtime.CARD:
            self._veil.setFrame_display_(f, True)
            self._veil.orderFrontRegardless()
            self._win.orderFrontRegardless()

        def grow(ctx):
            ctx.setDuration_(0.6 if level < bedtime.SCREEN else 0.7)
            ctx.setTimingFunction_(
                Quartz.CAMediaTimingFunction.functionWithControlPoints____(*_SPRING)
                if level < bedtime.SCREEN
                else Quartz.CAMediaTimingFunction.functionWithName_(
                    Quartz.kCAMediaTimingFunctionEaseInEaseOut
                )
            )
            self._win.animator().setFrame_display_(self._rect(screen, *size), True)
            if self._veil is not None:
                self._veil.animator().setAlphaValue_(1.0 if level >= bedtime.CARD else 0.0)

        self._win.contentView().layer().setCornerRadius_(radius)
        AppKit.NSAnimationContext.runAnimationGroup_completionHandler_(grow, self._reveal)
        self._level = level

    @objc.python_method
    def _reveal(self):
        def fade(ctx):
            ctx.setDuration_(0.3)
            self._box.animator().setAlphaValue_(1.0)
            if self._cat is not None:
                self._cat.animator().setFrameOrigin_(self._cat_at)

        AppKit.NSAnimationContext.runAnimationGroup_completionHandler_(fade, None)

    @objc.python_method
    def hide(self) -> None:
        if not self._level or self._win is None:
            return
        self._level = 0
        screen = self._screen()

        def shrink(ctx):
            ctx.setDuration_(0.45)
            self._box.animator().setAlphaValue_(0.0)
            self._win.animator().setFrame_display_(self._rect(screen, *self._notch(screen)), True)
            if self._veil is not None:
                self._veil.animator().setAlphaValue_(0.0)

        def done():
            if not self._level:
                self._win.orderOut_(None)
                if self._veil is not None:
                    self._veil.orderOut_(None)

        self._win.contentView().layer().setCornerRadius_(12)
        AppKit.NSAnimationContext.runAnimationGroup_completionHandler_(shrink, done)

    def snooze_(self, _sender):
        self.hide()
        self._on_snooze()

    def sleepScreen_(self, _sender):
        self.hide()
        self._on_sleep()
        subprocess.Popen(["pmset", "displaysleepnow"])
