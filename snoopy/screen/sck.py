"""ScreenCaptureKit and ImageIO, kept thin.

Every pixel operation (capture, scaling, encoding) runs inside Apple's
frameworks, on the GPU or the hardware encoder. Python only passes handles
between calls, so a shot costs ~15 ms of CPU and a change check ~1 ms.

PyObjC: completion handlers must return None. One that returns a value raises
on a dispatch queue and aborts the whole process.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Sequence
from typing import Any

import Quartz
import ScreenCaptureKit as SCK
from Foundation import NSURL

_TIMEOUT_S = 5.0

# Size of the grayscale thumbnail used to tell whether the screen changed.
SIG_W, SIG_H = 64, 40

_GRAY = Quartz.CGColorSpaceCreateDeviceGray()


def _await(start: Callable[[Callable[..., None]], Any]) -> tuple | None:
    """Run an async ScreenCaptureKit call and wait for its completion handler."""
    done = threading.Event()
    box: list[tuple] = []

    def handler(*args) -> None:
        box.append(args)
        done.set()

    start(handler)
    if not done.wait(_TIMEOUT_S):
        return None
    return box[0]


# Why the last shareable_content() call came back empty, for the log.
last_error = ""


def shareable_content():
    """On-screen displays and windows, or None if screen recording is denied
    (or the system didn't answer); `last_error` then says which."""
    global last_error
    res = _await(
        lambda h: SCK.SCShareableContent
        .getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
            True, True, h)
    )
    if not res:
        last_error = f"no answer from ScreenCaptureKit in {_TIMEOUT_S:.0f}s"
        return None
    if res[1] is not None:
        err = res[1]
        last_error = f"{err.domain()} {err.code()}: {err.localizedDescription()}"
        return None
    last_error = ""
    return res[0]


def capture(display, exclude: Sequence = (), width: int = 0, height: int = 0):
    """Screenshot one display at point size (1x), leaving out `exclude` windows
    entirely: their pixels are never rendered into the image."""
    filt = SCK.SCContentFilter.alloc().initWithDisplay_excludingWindows_(display, list(exclude))
    cfg = SCK.SCStreamConfiguration.alloc().init()
    cfg.setWidth_(width or int(display.width()))
    cfg.setHeight_(height or int(display.height()))
    cfg.setShowsCursor_(False)
    res = _await(
        lambda h: SCK.SCScreenshotManager
        .captureImageWithFilter_configuration_completionHandler_(filt, cfg, h)
    )
    if not res or res[1] is not None:
        return None
    return res[0]


def signature(img) -> bytes:
    """A SIG_W x SIG_H grayscale thumbnail, for cheap change detection."""
    ctx = Quartz.CGBitmapContextCreate(None, SIG_W, SIG_H, 8, SIG_W, _GRAY,
                                       Quartz.kCGImageAlphaNone)
    Quartz.CGContextSetInterpolationQuality(ctx, Quartz.kCGInterpolationMedium)
    Quartz.CGContextDrawImage(ctx, ((0, 0), (SIG_W, SIG_H)), img)
    small = Quartz.CGBitmapContextCreateImage(ctx)
    return bytes(Quartz.CGDataProviderCopyData(Quartz.CGImageGetDataProvider(small)))


def write_heic(img, path: str, quality: float) -> int:
    """Encode to HEIC (hardware encoder) and return the file size in bytes."""
    url = NSURL.fileURLWithPath_(path)
    dest = Quartz.CGImageDestinationCreateWithURL(url, "public.heic", 1, None)
    if dest is None:
        raise OSError(f"cannot create {path}")
    Quartz.CGImageDestinationAddImage(
        dest, img, {Quartz.kCGImageDestinationLossyCompressionQuality: quality})
    if not Quartz.CGImageDestinationFinalize(dest):
        raise OSError(f"cannot encode {path}")
    return os.path.getsize(path)


def size(img) -> tuple[int, int]:
    return Quartz.CGImageGetWidth(img), Quartz.CGImageGetHeight(img)


def jpeg_bytes(path: str, quality: float, max_px: int | None = None) -> bytes:
    """Re-encode a stored frame as JPEG in memory (models don't take HEIC).
    ``max_px`` shrinks it so its longer side is at most that many pixels."""
    from Foundation import NSMutableData

    src = Quartz.CGImageSourceCreateWithURL(NSURL.fileURLWithPath_(path), None)
    if src is None:
        raise OSError(f"cannot read {path}")
    if max_px:
        img = Quartz.CGImageSourceCreateThumbnailAtIndex(src, 0, {
            Quartz.kCGImageSourceCreateThumbnailFromImageAlways: True,
            Quartz.kCGImageSourceThumbnailMaxPixelSize: max_px,
            Quartz.kCGImageSourceCreateThumbnailWithTransform: True})
    else:
        img = Quartz.CGImageSourceCreateImageAtIndex(src, 0, None)
    if img is None:
        raise OSError(f"cannot decode {path}")
    data = NSMutableData.data()
    dest = Quartz.CGImageDestinationCreateWithData(data, "public.jpeg", 1, None)
    Quartz.CGImageDestinationAddImage(
        dest, img, {Quartz.kCGImageDestinationLossyCompressionQuality: quality})
    if not Quartz.CGImageDestinationFinalize(dest):
        raise OSError(f"cannot encode {path}")
    return bytes(data)
