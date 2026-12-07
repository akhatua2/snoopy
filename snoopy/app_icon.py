"""Snoopy.app icon: the peeking cat on an aurora gradient tile.

Drawn with AppKit from the same geometry as the menu-bar cat (cat_icon),
laid out on Apple's macOS icon grid (824 pt tile in a 1024 pt canvas).
"""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from snoopy import cat_icon

_CAT_SCALE = 1.3  # cat art (512 units) relative to the tile


def _rgb(hex_: str, alpha: float = 1.0):
    import AppKit

    h = hex_.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    return AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(r, g, b, alpha)


def _glyph(size: float, color):
    """The cat silhouette (eyes cut out) filled with one colour."""
    import AppKit

    shape = AppKit.NSImage.alloc().initWithSize_((size, size))
    shape.lockFocusFlipped_(True)
    xf = AppKit.NSAffineTransform.transform()
    xf.scaleBy_(size / 512)
    xf.concat()
    cat_icon._draw(cat_icon.pose(cat_icon.IDLE, 10.0), mono=True)
    shape.unlockFocus()

    out = AppKit.NSImage.alloc().initWithSize_((size, size))
    out.lockFocus()
    shape.drawInRect_(((0, 0), (size, size)))
    color.set()
    AppKit.NSRectFillUsingOperation(((0, 0), (size, size)),
                                    AppKit.NSCompositingOperationSourceAtop)
    out.unlockFocus()
    return out


def _orb(path, tile, cx, cy, r, color):
    """Soft radial colour glow centred at (cx, cy), fractions of the tile."""
    import AppKit

    (x, y), (w, h) = tile
    oval = AppKit.NSBezierPath.bezierPathWithOvalInRect_(
        ((x + (cx - r) * w, y + (cy - r) * h), (2 * r * w, 2 * r * h)))
    AppKit.NSGraphicsContext.saveGraphicsState()
    path.addClip()
    AppKit.NSGradient.alloc().initWithStartingColor_endingColor_(
        _rgb(color, 0.95), _rgb(color, 0.0)
    ).drawInBezierPath_relativeCenterPosition_(oval, (0, 0))
    AppKit.NSGraphicsContext.restoreGraphicsState()


def _background(path, tile) -> None:
    """Aurora: a mint-to-sky wash with soft glows of mint, lilac, pink, blue."""
    import AppKit

    AppKit.NSGradient.alloc().initWithColors_([_rgb("#BDF7E4"), _rgb("#8FD3FF")]) \
        .drawInBezierPath_angle_(path, -60)
    for cx, cy, r, c in ((.05, .95, .55, "#9FF5D0"), (.95, .9, .5, "#C4A8FF"),
                         (.85, .25, .5, "#FFB3DA"), (.1, .2, .5, "#7CCBFF"),
                         (.55, .6, .35, "#E9D5FF")):
        _orb(path, tile, cx, cy, r, c)


def render(size: int):
    """NSImage of the app icon at ``size`` px square."""
    import AppKit

    s = size / 1024
    tile = ((100 * s, 100 * s), (824 * s, 824 * s))
    t = 824 * s

    img = AppKit.NSImage.alloc().initWithSize_((size, size))
    img.lockFocus()
    path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(tile, 185 * s, 185 * s)

    shadow = AppKit.NSShadow.alloc().init()
    shadow.setShadowColor_(_rgb("#000000", .3))
    shadow.setShadowBlurRadius_(28 * s)
    shadow.setShadowOffset_((0, -10 * s))
    AppKit.NSGraphicsContext.saveGraphicsState()
    shadow.set()
    _rgb("#9FD8FF").set()
    path.fill()
    AppKit.NSGraphicsContext.restoreGraphicsState()

    AppKit.NSGraphicsContext.saveGraphicsState()
    path.addClip()
    _background(path, tile)
    AppKit.NSGradient.alloc().initWithStartingColor_endingColor_(
        _rgb("#FFFFFF", .2), _rgb("#FFFFFF", 0)).drawInBezierPath_angle_(path, -90)
    # Peeking: the cat's flat chin sits on the bottom edge of the tile.
    g = t * _CAT_SCALE
    gy = 100 * s - g * (1 - cat_icon._CLIP_BOTTOM / 512) + 2 * s
    _glyph(g, _rgb("#FFFFFF")).drawInRect_(((512 * s - g / 2, gy), (g, g)))
    AppKit.NSGraphicsContext.restoreGraphicsState()
    img.unlockFocus()
    return img


def _write_png(img, size: int, path: Path) -> None:
    import AppKit

    rep = AppKit.NSBitmapImageRep.alloc() \
        .initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(  # noqa: E501
            None, size, size, 8, 4, True, False, AppKit.NSDeviceRGBColorSpace, 0, 0)
    rep.setSize_((size, size))
    AppKit.NSGraphicsContext.saveGraphicsState()
    AppKit.NSGraphicsContext.setCurrentContext_(
        AppKit.NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep))
    img.drawInRect_(((0, 0), (size, size)))
    AppKit.NSGraphicsContext.restoreGraphicsState()
    data = rep.representationUsingType_properties_(AppKit.NSBitmapImageFileTypePNG, {})
    data.writeToFile_atomically_(str(path), True)


def write_icns(dest: Path) -> None:
    """Write a macOS .icns with every standard size."""
    with tempfile.TemporaryDirectory() as tmp:
        iconset = Path(tmp) / "Snoopy.iconset"
        iconset.mkdir()
        for pt in (16, 32, 128, 256, 512):
            for scale in (1, 2):
                px = pt * scale
                name = f"icon_{pt}x{pt}{'@2x' if scale == 2 else ''}.png"
                _write_png(render(px), px, iconset / name)
        subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(dest)], check=True)
