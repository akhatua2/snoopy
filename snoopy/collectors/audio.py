"""Audio collector — tracks microphone and speaker usage via CoreAudio.

Uses the CoreAudio C API (via ctypes) to check whether the default
input/output audio devices are running. When a device becomes active,
asks CoreAudio which processes are doing input/output.
Logs transitions only (active → inactive, inactive → active).
"""

import ctypes
import ctypes.util
import logging
import time
from ctypes import Structure, byref, c_uint32, sizeof

from snoopy.buffer import Event
from snoopy.collectors.base import BaseCollector

log = logging.getLogger(__name__)

# ── CoreAudio constants ────────────────────────────────────────────────
# Four-char codes packed as uint32 (big-endian)
def _fourcc(s: str) -> int:
    return (ord(s[0]) << 24) | (ord(s[1]) << 16) | (ord(s[2]) << 8) | ord(s[3])

kAudioObjectSystemObject = 1
kAudioHardwarePropertyDefaultInputDevice = _fourcc("dIn ")
kAudioHardwarePropertyDefaultOutputDevice = _fourcc("dOut")
kAudioDevicePropertyDeviceIsRunningSomewhere = _fourcc("gone")
kAudioObjectPropertyScopeGlobal = _fourcc("glob")
kAudioObjectPropertyElementMain = 0


class AudioObjectPropertyAddress(Structure):
    _fields_ = [
        ("mSelector", c_uint32),
        ("mScope", c_uint32),
        ("mElement", c_uint32),
    ]


# Load CoreAudio framework
_lib_path = ctypes.util.find_library("CoreAudio")
_ca = ctypes.cdll.LoadLibrary(_lib_path) if _lib_path else None


def _get_default_device(is_input: bool) -> int | None:
    """Get the AudioObjectID of the default input or output device."""
    if not _ca:
        return None
    if is_input:
        selector = kAudioHardwarePropertyDefaultInputDevice
    else:
        selector = kAudioHardwarePropertyDefaultOutputDevice
    addr = AudioObjectPropertyAddress(
        selector, kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain,
    )
    device_id = c_uint32(0)
    size = c_uint32(sizeof(c_uint32))
    status = _ca.AudioObjectGetPropertyData(
        c_uint32(kAudioObjectSystemObject), byref(addr),
        c_uint32(0), None, byref(size), byref(device_id),
    )
    return device_id.value if status == 0 else None


def _is_device_running(device_id: int) -> bool:
    """Check if an audio device has any active audio streams."""
    if not _ca:
        return False
    addr = AudioObjectPropertyAddress(
        kAudioDevicePropertyDeviceIsRunningSomewhere,
        kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain,
    )
    running = c_uint32(0)
    size = c_uint32(sizeof(c_uint32))
    status = _ca.AudioObjectGetPropertyData(
        c_uint32(device_id), byref(addr), c_uint32(0), None, byref(size), byref(running)
    )
    return running.value != 0 if status == 0 else False


kAudioHardwarePropertyDevices = _fourcc("dev#")
kAudioDevicePropertyStreams = _fourcc("stm#")
kAudioObjectPropertyScopeInput = _fourcc("inpt")


def any_input_running() -> bool:
    """Whether any microphone (built in, headset, virtual) is in use by
    anyone. Two Core Audio reads per device, against two per process for
    input_apps(), so ask this first and which apps only when it's true."""
    if not _ca:
        return False
    addr = AudioObjectPropertyAddress(
        kAudioHardwarePropertyDevices, kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain,
    )
    size = c_uint32(0)
    if _ca.AudioObjectGetPropertyDataSize(
        c_uint32(kAudioObjectSystemObject), byref(addr), c_uint32(0), None, byref(size)
    ) != 0 or size.value == 0:
        return False
    ids = (c_uint32 * (size.value // sizeof(c_uint32)))()
    if _ca.AudioObjectGetPropertyData(
        c_uint32(kAudioObjectSystemObject), byref(addr), c_uint32(0), None, byref(size), ids,
    ) != 0:
        return False
    streams = AudioObjectPropertyAddress(
        kAudioDevicePropertyStreams, kAudioObjectPropertyScopeInput,
        kAudioObjectPropertyElementMain,
    )
    for dev in ids:
        n = c_uint32(0)
        if _ca.AudioObjectGetPropertyDataSize(
            c_uint32(dev), byref(streams), c_uint32(0), None, byref(n)
        ) == 0 and n.value and _is_device_running(dev):
            return True
    return False


kAudioHardwarePropertyProcessObjectList = _fourcc("prs#")
kAudioProcessPropertyPID = _fourcc("ppid")
kAudioProcessPropertyIsRunningInput = _fourcc("piri")
kAudioProcessPropertyIsRunningOutput = _fourcc("piro")


def _get_u32(obj_id: int, selector: int) -> int | None:
    if not _ca:
        return None
    addr = AudioObjectPropertyAddress(
        selector, kAudioObjectPropertyScopeGlobal, kAudioObjectPropertyElementMain,
    )
    val = c_uint32(0)
    size = c_uint32(sizeof(c_uint32))
    status = _ca.AudioObjectGetPropertyData(
        c_uint32(obj_id), byref(addr), c_uint32(0), None, byref(size), byref(val)
    )
    return val.value if status == 0 else None


def _process_name(pid: int) -> str:
    try:
        from AppKit import NSRunningApplication
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if app is not None and app.localizedName():
            return str(app.localizedName())
    except Exception:
        pass
    buf = ctypes.create_string_buffer(256)
    libproc = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib")
    if libproc.proc_name(pid, buf, 256) > 0:
        return buf.value.decode("utf-8", "replace")
    return ""


def _find_audio_process(is_input: bool) -> str:
    """Name(s) of the processes currently doing input/output audio.

    Uses CoreAudio process objects (macOS 14.4+). The old lsof grep for
    "audio" in /dev never matched, so process_name was empty in every row.
    """
    if not _ca:
        return ""
    addr = AudioObjectPropertyAddress(
        kAudioHardwarePropertyProcessObjectList, kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain,
    )
    size = c_uint32(0)
    if _ca.AudioObjectGetPropertyDataSize(
        c_uint32(kAudioObjectSystemObject), byref(addr), c_uint32(0), None, byref(size)
    ) != 0 or size.value == 0:
        return ""
    count = size.value // sizeof(c_uint32)
    ids = (c_uint32 * count)()
    if _ca.AudioObjectGetPropertyData(
        c_uint32(kAudioObjectSystemObject), byref(addr), c_uint32(0), None,
        byref(size), ids,
    ) != 0:
        return ""
    selector = (kAudioProcessPropertyIsRunningInput if is_input
                else kAudioProcessPropertyIsRunningOutput)
    names = []
    for obj in ids:
        if _get_u32(obj, selector):
            pid = _get_u32(obj, kAudioProcessPropertyPID)
            name = _process_name(pid) if pid else ""
            if name and name not in names:
                names.append(name)
    return ", ".join(names)


def input_apps() -> list[tuple[str, str]]:
    """(name, bundle id) of every process using a microphone right now.
    Helpers without a bundle id (Chrome's audio helper, FaceTime's
    avconferenced) come with an empty one."""
    if not _ca:
        return []
    addr = AudioObjectPropertyAddress(
        kAudioHardwarePropertyProcessObjectList, kAudioObjectPropertyScopeGlobal,
        kAudioObjectPropertyElementMain,
    )
    size = c_uint32(0)
    if _ca.AudioObjectGetPropertyDataSize(
        c_uint32(kAudioObjectSystemObject), byref(addr), c_uint32(0), None, byref(size)
    ) != 0 or size.value == 0:
        return []
    ids = (c_uint32 * (size.value // sizeof(c_uint32)))()
    if _ca.AudioObjectGetPropertyData(
        c_uint32(kAudioObjectSystemObject), byref(addr), c_uint32(0), None, byref(size), ids,
    ) != 0:
        return []
    from AppKit import NSRunningApplication
    out = []
    for obj in ids:
        if not _get_u32(obj, kAudioProcessPropertyIsRunningInput):
            continue
        pid = _get_u32(obj, kAudioProcessPropertyPID)
        if not pid:
            continue
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        bundle = str(app.bundleIdentifier() or "") if app is not None else ""
        out.append((_process_name(pid), bundle))
    return out


AUDIO_INTERVAL = 3  # seconds


class AudioCollector(BaseCollector):
    name = "audio"
    interval = AUDIO_INTERVAL

    def setup(self) -> None:
        self._input_device = _get_default_device(is_input=True)
        self._output_device = _get_default_device(is_input=False)
        self._last_mic_active = False
        self._last_speaker_active = False
        self._last_mic_process = ""
        self._last_speaker_process = ""
        log.info(
            "audio devices: input=%s output=%s",
            self._input_device, self._output_device,
        )

    def collect(self) -> None:
        now = time.time()
        # Re-read the default devices every poll: switching to headphones or
        # AirPods changes them, and the IDs cached at startup went stale.
        self._input_device = _get_default_device(is_input=True)
        self._output_device = _get_default_device(is_input=False)

        # Check mic
        if self._input_device:
            mic_active = _is_device_running(self._input_device)
            if mic_active != self._last_mic_active:
                process = _find_audio_process(True) if mic_active else self._last_mic_process
                self.buffer.push(Event(
                    table="audio_events",
                    columns=["timestamp", "device_type", "is_active", "process_name"],
                    values=(now, "microphone", int(mic_active), process),
                ))
                self._last_mic_active = mic_active
                self._last_mic_process = process

        # Check speaker
        if self._output_device:
            speaker_active = _is_device_running(self._output_device)
            if speaker_active != self._last_speaker_active:
                process = (_find_audio_process(False) if speaker_active
                           else self._last_speaker_process)
                self.buffer.push(Event(
                    table="audio_events",
                    columns=["timestamp", "device_type", "is_active", "process_name"],
                    values=(now, "speaker", int(speaker_active), process),
                ))
                self._last_speaker_active = speaker_active
                self._last_speaker_process = process
