"""
Windows capture backend — self-contained.

Implements the cross-platform capture API using:
- Win32/GDI for monitor/window enumeration and screen capture
- DWM thumbnail API for minimized windows
- OpenCV/DSHOW for camera capture

No imports from plugin_api.py — this module is fully standalone.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Optional

import numpy as np

# ── Paths / constants (independent of plugin_api) ──────────────────────────
HERMES_HOME = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
STATE_DIR = HERMES_HOME / "cache" / "peripheral-vision"
CAMERA_CACHE_PATH = STATE_DIR / "cameras.json"
CAMERA_MODES_PATH = STATE_DIR / "camera_modes.json"

# Timeout constants
THUMB_CAPTURE_TIMEOUT_S = 45
SNAP_GRAB_TIMEOUT_S = 25


def _write_json(path: Path, data: dict) -> None:
    """Atomic JSON write (same semantics as plugin_api's version)."""
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(str(tmp), str(path))
    except Exception:
        pass


# ── Win32 structures ────────────────────────────────────────────────────────

class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", ctypes.c_ulong),
        ("szDevice", ctypes.c_wchar * 32),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _WINDOWPLACEMENT(ctypes.Structure):
    _fields_ = [
        ("length", ctypes.c_uint),
        ("flags", ctypes.c_uint),
        ("showCmd", ctypes.c_uint),
        ("ptMinPosition", _POINT),
        ("ptMaxPosition", _POINT),
        ("rcNormalPosition", _RECT),
    ]


class _DWM_THUMBNAIL_PROPERTIES(ctypes.Structure):
    # The real dwmapi.h layout: dwFlags, rcDestination, rcSource, opacity (BYTE), fVisible,
    # fSourceClientAreaOnly. Note there is NO dwSize and NO fMask member — inventing them (and a
    # double where the BYTE belongs) misaligns every later field, and dwmapi then reads a RECT out
    # of whatever follows and faults with an access violation.
    _fields_ = [
        ("dwFlags", ctypes.c_uint),
        ("rctDestination", _RECT),
        ("rctSource", _RECT),
        ("opacity", ctypes.c_ubyte),
        ("fVisible", ctypes.c_int),
        ("fSourceClientAreaOnly", ctypes.c_int),
    ]


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", ctypes.c_uint),
        ("wParam", ctypes.c_size_t),
        ("lParam", ctypes.c_longlong),
        ("time", ctypes.c_uint),
        ("ptX", ctypes.c_long),
        ("ptY", ctypes.c_long),
    ]


# ── Global state ────────────────────────────────────────────────────────────

from shared_state import (
    CAM_HANDLE,
    CAM_LOCK,
    CAM_PROBE_ABORT,
    CAMERA_CACHE,
    GRAB_STATE,
    LAST_FRAME_LOCK,
    LAST_FRAMES,
    THUMB_EXECUTOR,
    THUMB_HOST,
    THUMB_LOCK,
    THUMB_MAX_EDGE,
)

_THUMB_HOST = THUMB_HOST
_THUMB_LOCK = THUMB_LOCK
_THUMB_EXECUTOR = THUMB_EXECUTOR
_THUMB_MAX_EDGE = THUMB_MAX_EDGE

_CAM_LOCK = CAM_LOCK
_CAM_HANDLE = CAM_HANDLE
_CAM_PROBE_ABORT = CAM_PROBE_ABORT
_CAMERA_CACHE = CAMERA_CACHE

_GRAB_STATE = GRAB_STATE
_LAST_FRAMES = LAST_FRAMES
_LAST_FRAME_LOCK = LAST_FRAME_LOCK


# ── Camera mode negotiation ─────────────────────────────────────────────────

def _env_int(name: str, default: int) -> int:
    """An int knob that survives a typo — a bad value must not break the backend at import."""
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


CAMERA_MAX_INDEX = _env_int("PV_CAMERA_MAX_INDEX", 4)
CAMERA_CACHE_S = _env_int("PV_CAMERA_CACHE_S", 600)
CAMERA_PROBE_TIMEOUT_S = float(os.environ.get("PV_CAMERA_PROBE_TIMEOUT_S") or 5.0)

CAMERA_MODES: tuple[tuple[int, int], ...] = ((3840, 2160), (1920, 1080), (1280, 720))
# A watch captures at the largest mode its driver honours, and those pixels are downscaled again
# for the model's intake — so a big mode can buy nothing but camera time (the C920 here delivers
# 2304x1536 at roughly half a second a frame). ``PV_CAMERA_MAX_WIDTH`` bounds the ladder when that
# trade is not wanted; unset or 0 keeps the old behaviour.
CAMERA_MAX_WIDTH = _env_int("PV_CAMERA_MAX_WIDTH", 0)


def _camera_modes_to_try() -> tuple[tuple[int, int], ...]:
    """The mode ladder, bounded by ``PV_CAMERA_MAX_WIDTH`` — no rung above the cap is ever asked.

    Empty means every rung is above the cap: the camera keeps whatever mode it opens with, which
    is smaller than any rung on the devices seen here.
    """
    if CAMERA_MAX_WIDTH <= 0:
        return CAMERA_MODES
    return tuple(mode for mode in CAMERA_MODES if mode[0] <= CAMERA_MAX_WIDTH)


_CAMERA_MODES: dict[int, tuple[int, int]] = {}
_CAMERA_MODES_LOADED = False
_MODES_LOCK = threading.Lock()
# Serializes the whole DWM-thumbnail capture (register → update → pump → print → unregister).
# Every capture shares ONE host window, so two concurrent captures would each print whichever
# thumbnail was registered last — which is how a row ends up showing another window's content.
_DWM_LOCK = threading.Lock()

_CAMERA_NAMES: Optional[list[str]] = None
_CAMERA_DEVICES: Optional[list[dict[str, str]]] = None
_CAMERA_DEVICES_AT = 0.0
_NAMES_LOCK = threading.Lock()

# A probe must not OPEN a software/virtual camera: doing so has side effects nobody asked for.
# Measured on this host — opening index 1, Phone Link's "J's S23 Ultra (Windows Virtual
# Camera)", starts the phone's stream and pops the `CrossDeviceStreamingHost.exe` window;
# releasing the device closes it again. Every picker refresh therefore popped the phone's
# window. Hardware (a PnP moniker) is probed as before; a "quiet" device keeps its row — name
# from the free ffmpeg enumeration, size from the remembered mode — and is opened only when it
# is actually picked. `PV_CAMERA_PROBE_ALL=1` restores probing everything.
CAMERA_PROBE_ALL = bool(os.environ.get("PV_CAMERA_PROBE_ALL"))
_CAMERA_VIRTUAL_HINTS = (
    "virtual camera", "phone link", "cross device", "nvidia broadcast",
    "meta quest", "vseeface", "obs virtual", "virtual",
)

# The DirectShow *video input device category* CLSID. Every dshow video device ffmpeg
# could not resolve to a PnP path reports this as its ``Alternative name`` — real USB
# webcams included (the webcam on this host shows exactly this, like the headset feeds).
# So ``@device_sw_`` + this CLSID says nothing about the device and must never, on its own,
# mark a camera virtual: doing so hid the real webcam behind the show-virtual toggle.
_DSHOW_VIDEO_CATEGORY = "{860bb310-5d01-11d0-bd3b-00a0c911ce86}"

# Windows' own device names, for the one classification the moniker cannot settle. Cached: the
# probe asks for it once, not once per device.
_PNP_NAMES_TTL_S = 60.0
_PNP_NAMES_CACHE: dict[str, Any] = {"at": 0.0, "names": None}
# Verdicts per device name, inside the same window as the name set. Without this the shell-out
# (measured: 3.68 s cold for 241 names) was paid again on every call — and one caller is the
# /preview guard, i.e. a request path.
_PNP_VERDICT_CACHE: dict[str, bool] = {}
_PNP_LOCK = threading.Lock()


def _windows_device_names() -> Optional[set[str]]:
    """Lowercased Windows device names, or None when the query itself failed.

    None means "unknown", and unknown is treated as real hardware (see `_camera_is_quiet`): hiding
    a real camera is the worse mistake, so the ambiguity resolves toward showing it.
    """
    with _PNP_LOCK:
        if _PNP_NAMES_CACHE["names"] is not None and time.time() - _PNP_NAMES_CACHE["at"] < _PNP_NAMES_TTL_S:
            return _PNP_NAMES_CACHE["names"]
        names: Optional[set[str]] = None
        try:
            import subprocess

            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Get-PnpDevice -ErrorAction SilentlyContinue | "
                    "Select-Object -ExpandProperty FriendlyName",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=20,
            )
            if proc.returncode == 0:
                names = {line.strip().lower() for line in proc.stdout.splitlines() if line.strip()}
        except Exception:
            names = None
        _PNP_NAMES_CACHE["names"] = names
        _PNP_NAMES_CACHE["at"] = time.time()
        # A fresh name set invalidates the verdicts derived from the old one.
        _PNP_VERDICT_CACHE.clear()
        return names


def _windows_knows_device(name: str) -> bool:
    """True when some Windows device answers to this DirectShow name.

    A camera the system never had still keeps its device instance (the C920 here is unplugged and
    still listed by `Get-PnpDevice`, present=False) — whereas a name nothing in Windows knows is a
    filter some application installed. That is the only way to tell them apart: the moniker shape
    is identical for both (this host's real webcam reported the bare video-category CLSID too).

    The answer is memoised for the life of the name set: the query behind it is a PowerShell
    shell-out, and `/preview` consults this per camera row.
    """
    wanted = (name or "").strip().lower()
    if not wanted:
        return True
    with _PNP_LOCK:
        if wanted in _PNP_VERDICT_CACHE:
            return _PNP_VERDICT_CACHE[wanted]
    names = _windows_device_names()
    if names is None:
        return True  # unknown → do not hide a camera over a failed query
    verdict = any(wanted in known or known == wanted for known in names)
    with _PNP_LOCK:
        _PNP_VERDICT_CACHE[wanted] = verdict
    return verdict


def _size_with_remembered_mode(index: int, width: int, height: int) -> tuple[int, int]:
    """The size to publish for a camera: the mode a watch negotiated, when it is bigger.

    A probe opens a camera at whatever mode the driver defaults to — the C920 here reports
    640x480 — while a watch negotiates and remembers a bigger one. The row is what the user reads
    before picking, so what a watch actually delivers wins. Cheap, and it keeps a camera that the
    probe could not open (held by the watch, or by another app) from advertising a stale size.

    A mode above ``PV_CAMERA_MAX_WIDTH`` is not what a watch will use, so it is not advertised.
    """
    mode = _camera_mode(index)
    within_cap = CAMERA_MAX_WIDTH <= 0 or (mode is not None and mode[0] <= CAMERA_MAX_WIDTH)
    if mode and within_cap and (mode[0] > width or mode[1] > height):
        return int(mode[0]), int(mode[1])
    return width, height


def _cap_size(cap: Any) -> Optional[tuple[int, int]]:
    """The size a live capture handle reports, or None when it reports nothing usable."""
    try:
        import cv2

        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or 0
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 0
    except Exception:
        return None
    return (width, height) if width and height else None


def _camera_row(
    index: int,
    name: str,
    *,
    readable: Optional[bool] = None,
    size: Optional[tuple[int, int]] = None,
    quiet: bool = False,
    badge: str = "",
    previous: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """One camera row — the single place the picker's camera schema is written.

    Four builders used to emit these same ten keys with their own copy of every rule, so a change
    to the contract had to be made in several of them: the size a row states needed three edits.
    What genuinely differs between callers is only what is passed here — the badge, whether the
    device is virtual, what was measured — and each caller states its own policy at the call site.

    ``size`` and ``readable`` are set when the caller knows them (0 and False are answers, not
    absences); otherwise they are filled from ``previous``. A claim is carried forward only when it
    was True: a device that answered once is not re-probed, so asserting otherwise would be a lie.
    ``badge`` defaults to the row's position — index 0 is the OS default camera.
    """
    row: dict[str, Any] = {
        "id": f"camera-{index}",
        "kind": "camera",
        "index": index,
        "label": name or f"Camera {index}",
        "name": name,
        "default": index == 0,
        "badge": badge or ("default" if index == 0 else "camera"),
    }
    if quiet:
        row["quiet"] = True
    if size is not None:
        row["width"], row["height"] = int(size[0]), int(size[1])
    elif previous and previous.get("width") and previous.get("height"):
        row["width"], row["height"] = previous["width"], previous["height"]
    if readable is not None:
        row["readable"] = readable
    elif previous and previous.get("readable"):
        row["readable"] = True
    return row


def _camera_mode(index: int) -> Optional[tuple[int, int]]:
    """The mode this camera settled on last time, if it is known."""
    global _CAMERA_MODES_LOADED
    with _MODES_LOCK:
        if not _CAMERA_MODES_LOADED:
            try:
                stored = json.loads(CAMERA_MODES_PATH.read_text(encoding="utf-8")) or {}
                for key, value in (stored.get("modes") or {}).items():
                    width, height = (int(v) for v in value)
                    if width and height:
                        _CAMERA_MODES[int(key)] = (width, height)
            except Exception:
                pass
            _CAMERA_MODES_LOADED = True
        return _CAMERA_MODES.get(index)


def _remember_camera_mode(index: int, size: tuple[int, int]) -> None:
    """Remember what this camera settled on so the next open gets there in one step."""
    with _MODES_LOCK:
        if _CAMERA_MODES.get(index) == size:
            return
        _CAMERA_MODES[index] = size
        _write_json(
            CAMERA_MODES_PATH,
            {"v": 1, "modes": {str(i): [w, h] for i, (w, h) in sorted(_CAMERA_MODES.items())}},
        )
        changed = False
        for device in _CAMERA_CACHE.get("devices") or []:
            if int(device.get("index", -1)) == index and (device.get("width"), device.get("height")) != size:
                device["width"], device["height"] = size
                changed = True
        if changed:
            _write_json(
                CAMERA_CACHE_PATH,
                {"v": 1, "at": _CAMERA_CACHE.get("at", 0.0), "devices": _CAMERA_CACHE["devices"]},
            )


def _apply_camera_mode(cap, width: int, height: int, *, fourcc_last: bool = False) -> tuple[int, int]:
    """Ask a device for one mode and report the size it actually delivered.

    ``fourcc_last`` reorders the asks (width/height first, then MJPG). The snapshot preview
    path needs that order: measured on this host's C920, MJPG-first left a 1920x1080 request
    reading ~200 ms a frame while MJPG-last reads in ~30 ms.
    """
    try:
        import cv2

        if not fourcc_last:
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
    except Exception:
        pass
    try:
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, float(width))
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, float(height))
    except Exception:
        return (0, 0)
    if fourcc_last:
        try:
            import cv2

            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        except Exception:
            pass
    for attempt in range(3):
        try:
            ok, frame = cap.read()
        except Exception:
            ok, frame = False, None
        if ok and frame is not None:
            return (int(frame.shape[1]), int(frame.shape[0]))
        if attempt < 2:
            time.sleep(0.15)
    return (0, 0)


# The snapshot overlay's live-camera mode. A cold snapshot open owns the device, and the
# overlay only needs a preview (the /snap crop grabs its own frame): the watch's 2304x1536
# still-capture mode delivers ~1.7 fps on the C920 (reads block 0.6-1.0 s), which made the
# 500 ms feed stutter. Full HD MJPG, negotiated width/height-first, holds ~30 fps at ~30-50 ms
# reads and opens quicker. Never remembered as the camera's mode: the watch re-negotiates its
# own ladder on its next start.
SNAP_PREVIEW_CAMERA_MODE = (1920, 1080)


def _configure_camera_preview(cap, index: int) -> tuple[int, int]:
    """Give a snapshot-opened camera its fast live-preview mode; fall back to the ladder."""
    got_w, got_h = _apply_camera_mode(cap, *SNAP_PREVIEW_CAMERA_MODE, fourcc_last=True)
    if got_w and got_h:
        return (got_w, got_h)
    return _configure_camera_capture(cap, index)


def _configure_camera_capture(cap, index: int) -> tuple[int, int]:
    """Ask for the biggest mode this camera honours and return the delivered size.

    ``PV_CAMERA_MAX_WIDTH`` bounds what is asked for: a mode the cap excludes is neither reused
    from the remembered mode nor requested from the ladder.
    """
    known = _camera_mode(index)
    if known and (CAMERA_MAX_WIDTH <= 0 or known[0] <= CAMERA_MAX_WIDTH):
        got_w, got_h = _apply_camera_mode(cap, *known)
        if got_w and got_h:
            if (got_w, got_h) != known:
                _remember_camera_mode(index, (got_w, got_h))
            return (got_w, got_h)
    best = (0, 0)
    for width, height in _camera_modes_to_try():
        got_w, got_h = _apply_camera_mode(cap, width, height)
        if not got_w or not got_h:
            continue
        best = (got_w, got_h)
        _remember_camera_mode(index, best)
        if got_w >= width and got_h >= height:
            break
        if max(got_w, got_h) >= 1280:
            break
    return best


# Load last run's cameras from disk
try:
    _cached_cameras = json.loads(CAMERA_CACHE_PATH.read_text(encoding="utf-8"))
    if isinstance(_cached_cameras.get("devices"), list):
        _CAMERA_CACHE["devices"] = _cached_cameras["devices"]
        _CAMERA_CACHE["at"] = float(_cached_cameras.get("at") or 0.0)
except Exception:
    pass


_CAMERA_ENUM_TIMEOUT_S = 20.0
# An EMPTY device enumeration is cached only briefly: a transient failure (ffmpeg cold-start
# timeout, a busy shell) must not stick for the life of the backend process.
_CAMERA_ENUM_EMPTY_TTL_S = 10.0


def _ffmpeg_candidates() -> list[str]:
    """ffmpeg binaries to try for the dshow device listing, best first.

    ``shutil.which`` alone is not enough: the plugin's backend can run under a PATH without
    the user's tools dir or the Hermes app's bundled ffmpeg, and this listing is the only free
    source of camera NAMES and MONIKERS. Without it every camera is an unnamed "Camera N" with
    no virtual classification, so virtual cameras cannot be hidden from the picker.
    """
    import glob
    import shutil

    candidates: list[str] = []
    for env_name in ("PV_FFMPEG", "FFMPEG_BINARY", "FFMPEG_PATH"):
        value = (os.environ.get(env_name) or "").strip().strip('"')
        if value:
            candidates.append(value)
    which = shutil.which("ffmpeg")
    if which:
        candidates.append(which)
    # (Removed the hard-coded machine-wide C:\tools\ffmpeg path: it is writable
    # by any local user and could be planted. Prefer PATH/env/per-user/bundled.)
    try:
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        candidates.append(os.path.join(local, "hermes", "tools", "ffmpeg", "bin", "ffmpeg.exe"))
    except Exception:
        pass
    try:
        program_files = os.environ.get("ProgramFiles") or r"C:\Program Files"
        pattern = os.path.join(
            program_files,
            "WindowsApps",
            "NousResearchInc.HermesAgent_*",
            "app",
            "resources",
            "agent-payload",
            "tools",
            "ffmpeg-*",
            "bin",
            "ffmpeg.exe",
        )
        candidates.extend(glob.glob(pattern))
    except Exception:
        pass
    seen: set[str] = set()
    found: list[str] = []
    for candidate in candidates:
        key = os.path.normcase(candidate)
        if key in seen:
            continue
        seen.add(key)
        # A shutil.which hit is already proven executable on PATH; it can be a bare command
        # name in a monkeypatched/tested environment rather than an absolute file path.
        if candidate == which or os.path.isfile(candidate):
            found.append(candidate)
    return found


def _parse_camera_devices(text: str) -> list[dict[str, str]]:
    """Names + monikers from ``ffmpeg -list_devices`` output (video entries only)."""
    devices: list[dict[str, str]] = []
    current: Optional[dict[str, str]] = None
    for line in text.splitlines():
        video = re.search(r'"([^"]+)"\s*\(video\)', line)
        if video:
            current = {"name": video.group(1), "moniker": ""}
            devices.append(current)
            continue
        if re.search(r'"[^"]+"\s*\(audio\)', line):
            current = None  # audio section: its alternative names attach to nothing here
            continue
        alt = re.search(r'Alternative name\s*"([^"]*)"', line)
        if alt is not None and current is not None and not current["moniker"]:
            current["moniker"] = alt.group(1)  # first alternative name is the video pin
    return devices


def _enumerate_camera_devices() -> list[dict[str, str]]:
    """Run ffmpeg's free dshow listing, trying every ffmpeg binary we can find.

    Parsed line by line, not by zipping two global findalls: one video name can print several
    ``Alternative name`` lines and the audio section prints more still (measured on this host:
    8 video names vs 21 alternative-name lines), so any count-based pairing blanks every
    moniker and the quiet classification silently collapses to name-guessing.

    The timeout is generous (cold first launch of the 145 MB bundled ffmpeg) and a failed or
    empty attempt returns ``[]`` WITHOUT being cached permanently (see :func:`_camera_devices`).
    """
    import subprocess

    deadline = time.time() + _CAMERA_ENUM_TIMEOUT_S
    for ffmpeg in _ffmpeg_candidates():
        remaining = max(1.0, deadline - time.time())
        try:
            proc = subprocess.run(
                [ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=remaining,
            )
            text = (proc.stderr or "") + (proc.stdout or "")
        except Exception:
            continue
        devices = _parse_camera_devices(text)
        if devices:
            return devices
        if time.time() >= deadline:
            break
    return []


def _camera_devices() -> list[dict[str, str]]:
    """DirectShow video devices in enumeration order (matches cv2's index order).

    Each entry is ``{"name": ..., "moniker": ...}``. The moniker is what separates real hardware
    (a PnP ``usb`` moniker) from a software/virtual camera — see :func:`_camera_is_quiet`.
    Listing costs nothing: ffmpeg enumerates device names without opening a stream.

    A non-empty enumeration is cached for the process. An EMPTY one is cached only for
    ``_CAMERA_ENUM_EMPTY_TTL_S`` seconds: caching it forever (as this used to) meant a single
    transient failure left every camera unnamed ("Camera N") with no ``quiet`` flag — so every
    virtual camera, and stale virtual filters, showed up in the picker until the backend
    process restarted.
    """
    global _CAMERA_DEVICES, _CAMERA_NAMES, _CAMERA_DEVICES_AT
    if _CAMERA_DEVICES:
        return _CAMERA_DEVICES
    with _NAMES_LOCK:
        if _CAMERA_DEVICES:
            return _CAMERA_DEVICES
        now = time.time()
        if _CAMERA_DEVICES == [] and (now - _CAMERA_DEVICES_AT) < _CAMERA_ENUM_EMPTY_TTL_S:
            return _CAMERA_DEVICES
        try:
            devices = _enumerate_camera_devices()
        except Exception:
            devices = []
        _CAMERA_DEVICES = devices
        _CAMERA_NAMES = [device["name"] for device in devices]
        _CAMERA_DEVICES_AT = time.time()
        return devices


def _camera_device_names() -> list[str]:
    """DirectShow camera names, in enumeration order (matches cv2's index order)."""
    return [device["name"] for device in _camera_devices()]


def _camera_is_quiet(index: int) -> bool:
    """True when a probe must not open this device.

    Nothing is known about an index past the enumeration, so it is probed (the old behaviour);
    real hardware is probed — it is free of side effects; every software/virtual device is left
    alone until it is picked. With no moniker at all (an ffmpeg that did not print one) the name
    is the only signal.

    The API segment inside the moniker decides, not the prefix: Phone Link's virtual camera
    enumerates as ``@device_pnp_\\?\\swd#vcamdevapi#…`` — a PnP prefix on a software device, so
    trusting the prefix alone would probe it and pop the phone's stream window (the bug fixed by
    the quiet rule in the first place).
    """
    if CAMERA_PROBE_ALL:
        return False
    devices = _camera_devices()
    if index < 0 or index >= len(devices):
        # Unknown indices are probed (the old behaviour). The negative guard matters: a caller
        # that computed the index with ``x or -1`` hands over -1 for camera 0, and devices[-1]
        # would answer for the LAST device instead — refusing a real webcam as if it were virtual.
        return False
    moniker = (devices[index].get("moniker") or "").strip().lower()
    name = (devices[index].get("name") or "").lower()
    if not moniker:
        return any(hint in name for hint in _CAMERA_VIRTUAL_HINTS)
    if "swd#" in moniker or "vcamdevapi" in moniker:
        return True  # software device API — however PnP-shaped the prefix looks
    if moniker.startswith("@device_cm_"):
        return True  # DirectShow software filter (a COM software device)
    if moniker.startswith("@device_sw_"):
        # A software-device moniker. The bare video-category CLSID is what EVERY dshow device
        # without a resolvable PnP path reports — real webcams included — so it is not a virtual
        # signal; decide that case by name, and then by whether Windows knows the device at all.
        if _DSHOW_VIDEO_CATEGORY in moniker:
            if any(hint in name for hint in _CAMERA_VIRTUAL_HINTS):
                return True
            # The ambiguous shape: real webcams report it (this host's C920 did) and so do filters
            # an app installed — "HD Webcam T750" returns synthetic frames and no Windows device
            # answers to that name. Windows' own device list is the tiebreaker.
            return not _windows_knows_device(devices[index].get("name") or "")
        return True
    if "usb#" in moniker:
        return False  # a USB function device: real hardware
    if moniker.startswith("@device_pnp_"):
        return False  # other PnP hardware — probe it, the old behaviour
    return True  # any other moniker: treat as software, leave alone


def _camera_is_software_shaped(index: int) -> bool:
    """True when the moniker says software and never says USB hardware.

    Used for a device the probe could not open: hardware that fails is still hardware and stays
    listed (it may be held by another app), while a software-shaped device that cannot be read is
    a stale or virtual filter — this host advertises "HD Webcam T750" with no such device in
    Windows at all — which belongs behind the picker's virtual toggle, not in the camera list.
    """
    devices = _camera_devices()
    if index < 0 or index >= len(devices):
        return False
    moniker = (devices[index].get("moniker") or "").strip().lower()
    if not moniker or "usb#" in moniker:
        return False
    return (
        "swd#" in moniker
        or "vcamdevapi" in moniker
        or moniker.startswith("@device_sw_")
        or moniker.startswith("@device_cm_")
    )


def _probe_one_camera(index: int, names: list[str], out: dict[int, dict[str, Any]], deadline: float = 0.0) -> None:
    """Open one camera, read a frame, close it. Returns the row via ``out``.

    The whole open→read→release runs under ``_CAM_LOCK`` and probes run one at a time:
    two DSHOW opens racing in one process make each other fail fast (measured on this
    host — camera 0 alone opens 3/3, paired with a second concurrent open it fails every
    time), which silently dropped the real webcam from the cache and with it from the
    picker. The lock also keeps a probe from opening a device the watch or a preview is
    reading mid-frame.
    """
    if deadline and time.time() > deadline:
        return
    if _CAM_PROBE_ABORT.is_set():
        return
    entry: Optional[dict[str, Any]] = None
    with _CAM_LOCK:
        held = _CAM_HANDLE.get("cap")
        if held is not None and _CAM_HANDLE.get("index") == index:
            # The watch is reading this camera right now — that IS a working camera. Record it
            # from the held handle instead of reopening (or the row would vanish from the picker
            # for as long as it is watched).
            entry = _camera_row(
                index,
                names[index] if index < len(names) else "",
                readable=True,
                size=_cap_size(held) or _camera_mode(index),
            )
        else:
            if deadline and time.time() > deadline:
                return  # waited out the lock — out of budget
            if _CAM_PROBE_ABORT.is_set():
                return
            cap = None
            try:
                import cv2
                cap = cv2.VideoCapture(index, cv2.CAP_DSHOW)
                ok, frame = False, None
                for attempt in range(3):
                    if _CAM_PROBE_ABORT.is_set():
                        return
                    try:
                        ok, frame = cap.read()
                    except Exception:
                        ok, frame = False, None
                    if ok and frame is not None:
                        break
                    if attempt < 2:
                        time.sleep(0.12)
                if not ok or frame is None:
                    return
                width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or 0
                height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 0
                if not width and frame is not None:
                    height, width = frame.shape[:2]
                # A probe opens a camera at whatever mode the driver defaults to — the C920 here
                # reports 640x480 — while a watch negotiates and remembers a bigger one. The row
                # is what the user reads before picking, so it describes what a watch delivers.
                width, height = _size_with_remembered_mode(index, width, height)
                entry = _camera_row(
                    index,
                    names[index] if index < len(names) else "",
                    readable=bool(ok),
                    size=(width, height),
                )
            except Exception:
                return
            finally:
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass
    if entry is not None:
        out[index] = entry


def _probe_cameras(deadline_s: float) -> None:
    """Probe camera indices in small waves, each wave bounded by ``deadline_s``."""
    try:
        _CAM_PROBE_ABORT.clear()
        names = _camera_device_names()
        out: dict[int, dict[str, Any]] = {}
        cached_rows = [
            device for device in _CAMERA_CACHE.get("devices") or [] if isinstance(device, dict)
        ]
        if not names and cached_rows:
            # Device names could not be enumerated this round (ffmpeg missing or a transient
            # failure). Keep the cached rows: probing without names would relabel every camera
            # "Camera N" and drop each row's virtual (quiet) flag — exactly how virtual cameras
            # ended up in the picker.
            return
        # Cover every device ffmpeg enumerated, not just the configured ceiling: this host
        # lists 8 cameras while CAMERA_MAX_INDEX defaults to 4, so anything at index ≥ 4
        # (NVIDIA Broadcast, HD Webcam T750…) never reached the picker at all. The ceiling
        # still bounds the unknown tail when there is nothing to enumerate.
        indices = list(range(max(CAMERA_MAX_INDEX, len(names))))
        # Remembered state is looked up by DEVICE, not by position. A DirectShow index is a
        # position in a list that shifts whenever any camera appears or disappears (this host's
        # phone camera comes and goes), so an index-keyed lookup hands one device's size or
        # "readable" claim to whichever device now sits there. The name identifies the device;
        # the index stays only as a fallback for rows that carry no name at all.
        by_name = {
            str(device.get("name") or device.get("label") or ""): device for device in cached_rows
        }
        by_index = {int(device.get("index", -1)): device for device in cached_rows}

        def remembered(index: int) -> dict[str, Any]:
            name = names[index] if 0 <= index < len(names) else ""
            row = by_name.get(name) if name else None
            if row is None:
                # Position is trusted only for a row that identifies no device at all (a legacy
                # cache entry). A row that names a different device must not be inherited by
                # whoever now occupies that index.
                fallback = by_index.get(index) or {}
                if not (fallback.get("name") or fallback.get("label")):
                    row = fallback or None
            return row or {}

        # A quiet device is never opened — its row is answered from the free enumeration instead,
        # so a picker refresh cannot wake a phone or a companion app (see CAMERA_PROBE_ALL).
        probe_indices: list[int] = []
        for index in indices:
            if _camera_is_quiet(index):
                # A quiet device is never opened; its row comes from the free enumeration, sized by
                # the mode it settled on last time, and badged so the row explains itself.
                out[index] = _camera_row(
                    index,
                    names[index] if index < len(names) else "",
                    size=_camera_mode(index),
                    quiet=True,
                    badge="virtual",
                    previous=remembered(index) or None,
                )
            else:
                probe_indices.append(index)
        # One camera at a time, each with its own deadline: concurrent DSHOW opens in one
        # process make each other fail (measured — the real webcam never survived a shared
        # wave), and serial order keeps the cache deterministic.
        for index in probe_indices:
            if _CAM_PROBE_ABORT.is_set():
                break
            _probe_one_camera(index, names, out, deadline=time.time() + deadline_s)
        for index in probe_indices:
            if index in out:
                continue
            prev = remembered(index)
            if prev and not prev.get("quiet"):
                # A camera busy elsewhere this round (held by the watch, by OBS, deadline hit) keeps
                # the row it had last time — a device the picker listed yesterday must not vanish
                # today because one probe lost a race. Its size is refreshed from the remembered
                # mode, so a row written before a watch negotiated one cannot go on advertising the
                # driver's default (the C920's 640x480).
                carried = dict(prev)
                carried["width"], carried["height"] = _size_with_remembered_mode(
                    index, int(carried.get("width") or 0), int(carried.get("height") or 0)
                )
                out[index] = carried
            elif _camera_is_software_shaped(index):
                # A software-shaped device that will not open is a stale or virtual filter, not a
                # camera anybody can pick: this host advertises "HD Webcam T750", which has no
                # device in Windows at all, and it was showing up in the picker as a dead webcam.
                # Answer it from the enumeration instead and let the virtual toggle reveal it.
                out[index] = _camera_row(
                    index,
                    names[index] if index < len(names) else "",
                    size=_camera_mode(index),
                    quiet=True,
                    badge="virtual",
                    previous=prev or None,
                )
            else:
                # The probe could not read it (no working OpenCV camera backend on this host,
                # the device is held, or the deadline hit) and no usable cached row exists:
                # list it from the free enumeration, marked unreadable — never drop real
                # hardware from the picker just because a frame could not be read.
                # A previous row that was readable keeps its claim and its size; otherwise the row
                # carries the remembered mode, marked unread. Absence from a cached list is not
                # absence of hardware.
                prior_ok = bool(prev and prev.get("readable") and prev.get("width") and prev.get("height"))
                out[index] = _camera_row(
                    index,
                    names[index] if index < len(names) else "",
                    readable=True if prior_ok else False,
                    size=(int(prev["width"]), int(prev["height"])) if prior_ok else _camera_mode(index),
                    previous=prev or None,
                )
        devices = [out[i] for i in sorted(out)]
        if devices:
            _CAMERA_CACHE["devices"] = devices
            _CAMERA_CACHE["at"] = time.time()
            _write_json(CAMERA_CACHE_PATH, {"v": 1, "at": _CAMERA_CACHE["at"], "devices": devices})
    finally:
        _CAMERA_CACHE["probing"] = False


def _wait_for_probe(timeout_s: float) -> None:
    """Wait for the in-flight probe to finish, but never longer than ``timeout_s``."""
    thread = _CAMERA_CACHE.get("thread")
    if thread is None or not thread.is_alive() or thread is threading.current_thread():
        return
    thread.join(timeout=max(0.05, timeout_s))


def _start_camera_probe(deadline_s: float) -> None:
    if _CAMERA_CACHE.get("probing"):
        return
    _CAMERA_CACHE["probing"] = True
    thread = threading.Thread(target=_probe_cameras, args=(deadline_s,), daemon=True)
    _CAMERA_CACHE["thread"] = thread
    thread.start()


# ── Public enumeration API ──────────────────────────────────────────────────

def list_monitors() -> list[dict[str, Any]]:
    """Enumerate displays in the same coordinate space screen grabs use."""
    monitors: list[dict[str, Any]] = []
    try:
        user32 = ctypes.windll.user32
        user32.SetProcessDPIAware()
    except Exception:
        pass

    try:
        enum_proc = ctypes.WINFUNCTYPE(
            ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.POINTER(_RECT), ctypes.c_double,
        )

        def _cb(hmon: int, _hdc: int, _rect, _data) -> int:
            info = _MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(_MONITORINFOEXW)
            if ctypes.windll.user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                monitors.append(
                    {
                        "id": f"monitor-{len(monitors)}",
                        "index": len(monitors),
                        "device": info.szDevice,
                        "label": f"Display {len(monitors) + 1}",
                        "x": int(info.rcMonitor.left),
                        "y": int(info.rcMonitor.top),
                        "width": int(info.rcMonitor.right - info.rcMonitor.left),
                        "height": int(info.rcMonitor.bottom - info.rcMonitor.top),
                        "primary": bool(info.dwFlags & 1),
                    }
                )
            return 1

        ctypes.windll.user32.EnumDisplayMonitors(None, None, enum_proc(_cb), 0)
    except Exception:
        monitors = []

    if not monitors:
        try:
            from PIL import ImageGrab
            img = ImageGrab.grab()
            monitors = [
                {
                    "id": "monitor-0", "index": 0, "device": "VIRTUAL", "label": "Display 1",
                    "x": 0, "y": 0, "width": img.width, "height": img.height, "primary": True,
                }
            ]
        except Exception:
            monitors = []

    for m in monitors:
        m["primary_label"] = "primary" if m.get("primary") else ""
        m["kind"] = "monitor"
    return monitors


# pid -> (when looked up, exe basename). /sources is polled every 5 s while a picker is open,
# and each window row used to OpenProcess + QueryFullProcessImageNameW again on every poll.
# A short TTL keeps exe labels fresh (a pid can be reused) while removing the repeated opens.
_WINDOW_EXE_CACHE: dict[int, tuple[float, str]] = {}
_WINDOW_EXE_TTL_S = 20.0
_WINDOW_EXE_CACHE_MAX = 256


def _window_exe(pid: int) -> str:
    """Executable name of a window's process, for a readable label (cached briefly per pid)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return ""
    if pid <= 0:
        return ""
    now = time.time()
    hit = _WINDOW_EXE_CACHE.get(pid)
    if hit is not None and (now - hit[0]) < _WINDOW_EXE_TTL_S:
        return hit[1]
    exe = ""
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if handle:
            try:
                size = ctypes.c_ulong(4096)
                buf = ctypes.create_unicode_buffer(size.value)
                if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    exe = os.path.basename(buf.value)
            finally:
                kernel32.CloseHandle(handle)
    except Exception:
        exe = ""
    if len(_WINDOW_EXE_CACHE) >= _WINDOW_EXE_CACHE_MAX:
        try:
            oldest = min(_WINDOW_EXE_CACHE, key=lambda key: _WINDOW_EXE_CACHE[key][0])
            _WINDOW_EXE_CACHE.pop(oldest, None)
        except Exception:
            _WINDOW_EXE_CACHE.clear()
    _WINDOW_EXE_CACHE[pid] = (now, exe)
    return exe


def _window_info(h: int, own_pid: int, thumb_hwnd: int) -> Optional[dict[str, Any]]:
    """The watchable source dict for one top-level hwnd, or None when it does not qualify.

    Shared by list_windows (the EnumWindows sweep) and window_source (a single pick resolved
    by hwnd without sweeping every window — /preview and /snap/start used to re-enumerate the
    whole desktop just to look up one window-<hwnd> id).
    """
    try:
        user32 = ctypes.windll.user32
        if h == thumb_hwnd or not user32.IsWindowVisible(ctypes.c_void_p(h)):
            return None
        pid = ctypes.c_ulong(0)
        user32.GetWindowThreadProcessId(ctypes.c_void_p(h), ctypes.byref(pid))
        if int(pid.value) == own_pid:
            return None
        length = user32.GetWindowTextLengthW(ctypes.c_void_p(h))
        if length <= 0:
            return None
        buf = ctypes.create_unicode_buffer(length + 2)
        user32.GetWindowTextW(ctypes.c_void_p(h), buf, length + 2)
        title = buf.value.strip()
        if not title:
            return None
        ex_style = 0
        for getter in ("GetWindowLongPtrW", "GetWindowLongW"):
            try:
                fn = getattr(user32, getter)
                ex_style = int(fn(ctypes.c_void_p(h), -20))
                break
            except Exception:
                continue
        if ex_style & 0x00000080:
            return None
        if _is_cloaked(h):
            return None
        minimized = bool(user32.IsIconic(ctypes.c_void_p(h)))
        rect = _window_rect(h)
        if minimized:
            rect = _restored_rect(h) or rect
        if not rect:
            return None
        left, top, right, bottom = rect
        width, height = right - left, bottom - top
        if width < 120 or height < 90:
            return None
        cls = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(ctypes.c_void_p(h), cls, 256)
        entry = {
            "id": f"window-{h}",
            "kind": "window",
            "hwnd": h,
            "title": title[:120],
            "class": cls.value,
            "exe": _window_exe(int(pid.value)),
            "pid": int(pid.value),
            "x": left, "y": top, "width": width, "height": height,
            "minimized": minimized,
            "foreground": h == int(user32.GetForegroundWindow() or 0),
        }
        _decorate_window(entry)
        return entry
    except Exception:
        return None


def _decorate_window(entry: dict[str, Any]) -> dict[str, Any]:
    """Human label + badge from a window entry; returns the same dict for convenience."""
    app = entry.get("exe") or entry.get("class") or "window"
    entry["label"] = f"{app} — {entry.get('title', '')}"
    entry["badge"] = "minimized" if entry.get("minimized") else ("front" if entry.get("foreground") else "background")
    return entry


def window_source(hwnd: int) -> Optional[dict[str, Any]]:
    """One watchable window source by hwnd — no EnumWindows sweep (see _window_info)."""
    try:
        user32 = ctypes.windll.user32
        user32.SetProcessDPIAware()
        if not user32.IsWindow(ctypes.c_void_p(int(hwnd))):
            return None
    except Exception:
        return None
    import shared_state
    thumb_hwnd = int(shared_state.THUMB_HOST.get("hwnd") or 0)
    return _window_info(int(hwnd), os.getpid(), thumb_hwnd)


def list_windows(limit: int = 150) -> list[dict[str, Any]]:
    """Top-level application windows, in z-order, that can be watched in the background."""
    windows: list[dict[str, Any]] = []
    try:
        user32 = ctypes.windll.user32
        user32.SetProcessDPIAware()
    except Exception:
        return windows

    own_pid = os.getpid()
    seen: set[int] = set()

    # Read from shared_state so test monkeypatches on plugin_api._THUMB_HOST
    # (which is shared_state.THUMB_HOST) propagate here at call time.
    import shared_state
    thumb_host = shared_state.THUMB_HOST

    try:
        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _cb(hwnd, _lparam) -> bool:
            try:
                h = int(hwnd)
                if h in seen or len(windows) >= limit:
                    return True
                seen.add(h)
                entry = _window_info(h, own_pid, int(thumb_host.get("hwnd") or 0))
                if entry is not None:
                    windows.append(entry)
            except Exception:
                return True
            return True

        user32.EnumWindows(enum_proc(_cb), 0)
    except Exception:
        return windows

    return windows


def _window_rect(hwnd: int) -> Optional[tuple[int, int, int, int]]:
    """DWM frame bounds when available (the visually real frame), else the window rect."""
    try:
        rect = _RECT()
        ok = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            ctypes.c_void_p(hwnd), ctypes.c_uint(9), ctypes.byref(rect), ctypes.sizeof(rect)
        )
        if ok != 0:
            ctypes.windll.user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rect))
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:
        return None


def _window_rect_raw(hwnd: int) -> Optional[tuple[int, int, int, int]]:
    """The raw Win32 window rect (invisible resize borders included), or None.

    PrintWindow paints a window at 1:1 into the DC from THIS rect's top-left corner, while the
    DWM frame bounds (``_window_rect``) are inset from it by the invisible borders (measured on
    a maximized 3840x2069 Hermes window: GetWindowRect (-12,-12,3852,2081), frame (0,0,3840,
    2069), and the printed bitmap's (12,12) is the frame's (0,0)). Anything that maps a screen
    rect into a PrintWindow bitmap must offset by this rect, not the frame.
    """
    try:
        rect = _RECT()
        if not ctypes.windll.user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rect)):
            return None
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:
        return None


def _restored_rect(hwnd: int) -> Optional[tuple[int, int, int, int]]:
    """The rectangle a minimized window restores to."""
    try:
        placement = _WINDOWPLACEMENT()
        placement.length = ctypes.sizeof(_WINDOWPLACEMENT)
        if not ctypes.windll.user32.GetWindowPlacement(ctypes.c_void_p(hwnd), ctypes.byref(placement)):
            return None
        rect = placement.rcNormalPosition
        left, top = int(rect.left), int(rect.top)
        width, height = int(rect.right - rect.left), int(rect.bottom - rect.top)
        if width < 120 or height < 90:
            return None
        return (left, top, left + width, top + height)
    except Exception:
        return None


def _is_cloaked(hwnd: int) -> bool:
    """UWP/ghost windows that exist but render nothing."""
    try:
        value = ctypes.c_int(0)
        ok = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            ctypes.c_void_p(hwnd), ctypes.c_uint(14), ctypes.byref(value), ctypes.sizeof(value)
        )
        return bool(ok == 0 and value.value)
    except Exception:
        return False


def list_cameras(force: bool = False) -> list[dict[str, Any]]:
    """Attached cameras, never blocking on a slow driver."""
    now = time.time()
    cached = _CAMERA_CACHE["devices"]
    if cached and not force and (now - _CAMERA_CACHE["at"]) < CAMERA_CACHE_S:
        return cached
    if _CAMERA_CACHE.get("probing"):
        if force:
            _wait_for_probe(CAMERA_PROBE_TIMEOUT_S)
        return _CAMERA_CACHE["devices"]
    if force:
        _CAMERA_CACHE["probing"] = True
        _probe_cameras(CAMERA_PROBE_TIMEOUT_S)
        return _CAMERA_CACHE["devices"]
    _start_camera_probe(CAMERA_PROBE_TIMEOUT_S)
    return cached


def probe_cameras_now() -> list[dict[str, Any]]:
    """A camera probe that actually finishes."""
    if _CAMERA_CACHE.get("probing"):
        _wait_for_probe(CAMERA_PROBE_TIMEOUT_S * 2)
    if _CAMERA_CACHE["devices"]:
        return _CAMERA_CACHE["devices"]
    if _CAMERA_CACHE.get("probing"):
        return _CAMERA_CACHE["devices"]
    return list_cameras(force=True)


def cameras_probing() -> bool:
    return bool(_CAMERA_CACHE.get("probing"))


def abort_camera_probe() -> None:
    """Tell an exploratory camera probe to let go of the devices now."""
    _CAM_PROBE_ABORT.set()


def _camera_source(index: int, label: str = "") -> dict[str, Any]:
    """A camera source built from its index alone — no enumeration, no probe."""
    cached = next(
        (c for c in (_CAMERA_CACHE.get("devices") or []) if int(c.get("index", -1)) == index), None
    )
    if not label and cached:
        label = str(cached.get("label") or "")
    if not label and _CAMERA_NAMES and index < len(_CAMERA_NAMES):
        label = _CAMERA_NAMES[index]
    return {
        "id": f"camera-{index}",
        "kind": "camera",
        "index": index,
        "label": label or ("Default camera" if index == 0 else f"Camera {index}"),
    }


def _source_from_id(source_id: str) -> Optional[dict[str, Any]]:
    """Resolve a source id (e.g. 'window-12345', 'monitor-0', 'camera-2') to its dict."""
    if not source_id:
        return None
    parts = source_id.split("-", 1)
    if len(parts) != 2:
        return None
    kind, ident = parts[0], parts[1]
    try:
        idx = int(ident)
    except ValueError:
        return None
    if kind == "camera":
        return _camera_source(idx)
    if kind == "monitor":
        for m in list_monitors():
            if m.get("index") == idx:
                return m
    if kind == "window":
        for w in list_windows():
            if w.get("hwnd") == idx:
                return w
    return None


def list_sources() -> dict[str, Any]:
    """Everything the user can watch: displays, application windows and cameras."""
    monitors = list_monitors()
    windows = list_windows()
    cameras = list_cameras()
    return {
        "monitors": monitors,
        "windows": windows,
        "cameras": cameras,
        "count": len(monitors) + len(windows) + len(cameras),
    }


# ── Capture / diff / describe ─────────────────────────────────────────────

class _SourceMinimized(RuntimeError):
    """The chosen window is minimized: no public API renders its pixels until it is restored."""


class _SourceGone(RuntimeError):
    """The chosen window no longer exists (closed, or its process exited)."""


def _grab_method() -> str:
    """How this thread's last frame was obtained (printwindow / screen / thumbnail / camera)."""
    return getattr(_GRAB_STATE, "method", "") or ""


def _grab_waiting() -> str:
    """Human-readable reason a grab is slow, for the pane's status line."""
    method = _grab_method()
    if method == "thumbnail":
        return "rendering minimized window…"
    if method == "camera":
        return "reading camera…"
    return ""


def _frame_key(source: dict[str, Any]) -> str:
    """A stable per-source key for the last-frame cache."""
    return source.get("id") or source.get("kind", "") + str(source.get("index") or source.get("hwnd") or "")


def _remember_frame(source: dict[str, Any], img: Any) -> None:
    """Store the last captured frame (and its PNG bytes) for diffing."""
    key = _frame_key(source)
    try:
        import io

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        with _LAST_FRAME_LOCK:
            _LAST_FRAMES[key] = (time.time(), buf.getvalue())
    except Exception:
        pass


def _recall_frame(source: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Retrieve the last captured frame for diffing. Returns None if no prior frame."""
    key = _frame_key(source)
    with _LAST_FRAME_LOCK:
        entry = _LAST_FRAMES.get(key)
    if entry is None:
        return None
    ts, png_bytes = entry
    return {"at": ts, "png": png_bytes}


def _fallback_note(source: dict[str, Any], entry: dict[str, Any], reason: str) -> str:
    """A short note explaining why a fallback capture was used."""
    kind = source.get("kind", "?")
    label = source.get("label") or source.get("title") or source.get("id", "")
    return f"[{kind}:{label}] {reason}"


# ── Monitor grab ────────────────────────────────────────────────────────────

def _grab_monitor(source: dict[str, Any]):
    """Capture a monitor region via GDI.

    ``all_screens=True``: with Pillow's default the grab only covers the PRIMARY display and
    any bbox outside it (a second monitor at negative x, a video link on a secondary display)
    comes back solid black. The whole virtual screen is the coordinate space the pane's rects
    and the monitor listing use.
    """
    from PIL import ImageGrab

    x = int(source.get("x", 0))
    y = int(source.get("y", 0))
    w = int(source.get("width", 1920))
    h = int(source.get("height", 1080))
    img = ImageGrab.grab(bbox=(x, y, x + w, y + h), all_screens=True)
    _GRAB_STATE.method = "monitor"
    return img


def _dib_image(hdc: int, hbmp: int, width: int, height: int):
    """Read a GDI bitmap into a PIL image (BGR→RGB)."""
    from PIL import Image

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", ctypes.c_ulong),
            ("biWidth", ctypes.c_long),
            ("biHeight", ctypes.c_long),
            ("biPlanes", ctypes.c_short),
            ("biBitCount", ctypes.c_short),
            ("biCompression", ctypes.c_ulong),
            ("biSizeImage", ctypes.c_ulong),
            ("biXPelsPerMeter", ctypes.c_long),
            ("biYPelsPerMeter", ctypes.c_long),
            ("biClrUsed", ctypes.c_ulong),
            ("biClrImportant", ctypes.c_ulong),
        ]

    bmi = BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.biWidth = width
    bmi.biHeight = -height  # top-down
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bmi.biCompression = 0

    buf_size = width * height * 4
    buf = ctypes.create_string_buffer(buf_size)
    gdi32 = ctypes.windll.gdi32

    # GetDIBits from gdi32
    gdi32.GetDIBits(ctypes.c_void_p(hdc), ctypes.c_void_p(hbmp), 0, height, buf, ctypes.byref(bmi), 0)

    # Convert BGRA to RGB
    arr = np.frombuffer(buf.raw, dtype=np.uint8).reshape(height, width, 4)
    rgb = arr[:, :, :3][:, :, ::-1]  # BGR → RGB
    return Image.fromarray(rgb, "RGB")


class _CaptureBitmap:
    """A GDI surface to render a window into, released on exit.

    The bitmap is created compatible with the SCREEN DC on purpose. ``CreateCompatibleBitmap`` on
    a memory DC inherits that DC's 1x1 MONOCHROME default, so the "32bpp" read-back is all black:
    every window capture came back blank, the blank check sent it to the screen-grab fallback, and
    every picker row then showed whichever window happened to be on top of that screen region.
    """

    def __init__(self, width: int, height: int) -> None:
        self.width = width
        self.height = height
        self.user32 = ctypes.windll.user32
        self.gdi32 = ctypes.windll.gdi32
        self.screen = self.user32.GetDC(0)
        self.hdc = self.gdi32.CreateCompatibleDC(self.screen)
        self.hbmp = self.gdi32.CreateCompatibleBitmap(self.screen, width, height)
        self.gdi32.SelectObject(self.hdc, self.hbmp)

    def image(self):
        """The pixels rendered into this surface so far (BGR→RGB, PIL image)."""
        return _dib_image(self.hdc, self.hbmp, self.width, self.height)

    def __enter__(self) -> "_CaptureBitmap":
        return self

    def __exit__(self, *exc: Any) -> bool:
        self.gdi32.DeleteObject(self.hbmp)
        self.gdi32.DeleteDC(self.hdc)
        self.user32.ReleaseDC(0, self.screen)
        return False


def _grab_window_printwindow(source: dict[str, Any]):
    """Capture a window via PrintWindow (works for most non-minimized windows)."""
    hwnd = source.get("hwnd")
    if not hwnd:
        raise RuntimeError("No hwnd in source")

    rect = _window_rect(hwnd)
    if not rect:
        raise _SourceGone()
    left, top, right, bottom = rect
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0:
        raise _SourceGone()

    user32 = ctypes.windll.user32

    with _CaptureBitmap(width, height) as surface:
        # PrintWindow with PW_RENDERFULLCONTENT (0x2)
        ok = user32.PrintWindow(ctypes.c_void_p(hwnd), surface.hdc, 2)
        if not ok:
            raise RuntimeError("PrintWindow returned 0")
        img = surface.image()

    _GRAB_STATE.method = "printwindow"
    return img


def _is_blank(img) -> bool:
    """Heuristic: is this frame essentially all one color (blank / not yet rendered)?

    Checks a strided sample (every 4th pixel) instead of the whole array: a 4K PrintWindow
    frame is ~25 MB and std over all of it costs tens of milliseconds on every window watch
    tick and every picker thumbnail; a uniform blank frame is still blank when sampled, and
    real content clears the 2.0 threshold on the sample too.
    """
    try:
        arr = np.asarray(img)
        if arr.size == 0:
            return True
        sample = arr[::4, ::4]
        if sample.size == 0:
            sample = arr
        return float(sample.std()) < 2.0
    except Exception:
        return False


# ── DWM thumbnail (for minimized windows) ─────────────────────────────────

def _pump(hwnd: int, seconds: float) -> None:
    """Pump messages for a window's thread for ``seconds`` (keeps it alive)."""
    try:
        user32 = ctypes.windll.user32
        msg = _MSG()
        deadline = time.time() + seconds
        while time.time() < deadline:
            if not user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):  # PM_REMOVE=1
                time.sleep(0.01)
                continue
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
    except Exception:
        pass


def _thumb_host(width: int, height: int) -> int:
    """Get or create the off-screen thumbnail host window. Returns its hwnd.

    The host is a real window for DWM to compose a thumbnail into, and it must never be seen:
    it lives off-screen, carries WS_EX_TOOLWINDOW (no taskbar or Alt-Tab entry) and has an EMPTY
    title, which alone keeps it out of ``list_windows`` (that needs a title).

    It uses the built-in ``Static`` class on purpose: no class registration to get wrong, no
    ``WNDCLASS``/instance-handle mismatch, and no WNDPROC callback of ours that has to be kept
    alive for the process lifetime (a collected one crashes message dispatch). DWM only needs a
    shown top-level window to compose into.
    """
    global _THUMB_HOST
    with _THUMB_LOCK:
        user32 = ctypes.windll.user32
        hwnd = _THUMB_HOST.get("hwnd")
        if hwnd:
            if user32.IsWindow(ctypes.c_void_p(int(hwnd))):
                return hwnd
            # The host went away (a crashed thread, a session change) — keep the stale handle and
            # every later thumbnail fails forever, so drop it and build a fresh one.
            _THUMB_HOST["hwnd"] = 0

        # Declared prototype: keeps the class/title strings wide and the HWND a real 64-bit handle.
        create = user32.CreateWindowExW
        create.argtypes = [
            ctypes.c_uint,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_uint,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
        ]
        create.restype = ctypes.c_void_p
        hwnd = create(
            0x80 | 0x08000000,  # WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
            "Static",  # a built-in class — nothing to register
            "",  # lpWindowName: empty, so this window can never be listed as a source
            0x80000000 | 0x10000000,  # WS_POPUP | WS_VISIBLE: DWM composes only into shown windows
            -32000,
            -32000,
            width,
            height,
            None,
            None,
            None,
            None,
        )
        if not hwnd:
            raise RuntimeError(
                f"CreateWindowEx failed (error {ctypes.windll.kernel32.GetLastError()})"
            )
        user32.ShowWindow(ctypes.c_void_p(hwnd), 8)  # SW_SHOWNA — shown off-screen, never activated
        # Mutate the shared dict: rebinding the module name would leave shared_state (and
        # list_windows' host exclusion) pointing at the old, empty copy.
        _THUMB_HOST["hwnd"] = int(hwnd)
        _THUMB_HOST["size"] = (width, height)
        return int(hwnd)


TNP_RECTDESTINATION = 0x1
TNP_VISIBLE = 0x8


def _grab_window_thumbnail(source: dict[str, Any]):
    """Capture a window through the DWM thumbnail API.

    This is the occlusion-independent path — DWM composes the window's OWN content, so it works
    for a minimized window (its last frame) and for a window that other windows cover, where a
    screen grab would return whatever is on top of it.
    """
    hwnd = source.get("hwnd")
    if not hwnd:
        raise RuntimeError("No hwnd in source")

    # Check if window still exists
    user32 = ctypes.windll.user32
    if not user32.IsWindow(ctypes.c_void_p(hwnd)):
        raise _SourceGone()

    # Minimized windows have an iconic (tiny, off-screen) rect — thumbnail what they restore to.
    rect = _restored_rect(hwnd) if user32.IsIconic(ctypes.c_void_p(hwnd)) else _window_rect(hwnd)
    if not rect:
        rect = _window_rect(hwnd) or _restored_rect(hwnd)
    if not rect:
        raise _SourceGone()
    left, top, right, bottom = rect
    width, height = right - left, bottom - top
    if width <= 0 or height <= 0:
        raise _SourceMinimized()

    # Scale down for thumbnail
    scale = min(1.0, _THUMB_MAX_EDGE / max(width, height))
    thumb_w = max(1, int(width * scale))
    thumb_h = max(1, int(height * scale))

    # One host window is shared by every capture, so the whole register → update → print →
    # unregister sequence is serialized: otherwise two rows capture whichever thumbnail was
    # registered last, and both show the same window.
    with _DWM_LOCK:
        host_hwnd = _thumb_host(thumb_w, thumb_h)
        # The host is created once; every later capture may want a different size.
        user32.MoveWindow(ctypes.c_void_p(host_hwnd), -32000, -32000, thumb_w, thumb_h, 0)

        dwmapi = ctypes.windll.dwmapi
        # Signatures matter here: these calls take the THUMBNAIL handle DWM hands back, never the
        # source window handle. Passing a window handle as the properties pointer makes dwmapi
        # dereference it as memory (access violation reading 0x…<hwnd>), which is what this path
        # used to do.
        dwmapi.DwmRegisterThumbnail.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        dwmapi.DwmRegisterThumbnail.restype = ctypes.c_long
        dwmapi.DwmUpdateThumbnailProperties.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_DWM_THUMBNAIL_PROPERTIES),
        ]
        dwmapi.DwmUpdateThumbnailProperties.restype = ctypes.c_long
        dwmapi.DwmUnregisterThumbnail.argtypes = [ctypes.c_void_p]
        dwmapi.DwmUnregisterThumbnail.restype = ctypes.c_long

        thumb = ctypes.c_void_p(0)
        r = dwmapi.DwmRegisterThumbnail(
            ctypes.c_void_p(host_hwnd), ctypes.c_void_p(hwnd), ctypes.byref(thumb)
        )
        if r != 0:
            raise RuntimeError(f"DwmRegisterThumbnail failed: {r}")

        try:
            props = _DWM_THUMBNAIL_PROPERTIES()
            # DESTINATION | VISIBLE only. Setting RECTSOURCE with a zeroed rect asks DWM to draw
            # an empty area and a zero OPACITY renders the thumbnail invisible — the previous mask
            # set both, so nothing could ever appear. Leaving them out means "whole window, opaque".
            props.dwFlags = TNP_RECTDESTINATION | TNP_VISIBLE
            props.rctDestination.left = 0
            props.rctDestination.top = 0
            props.rctDestination.right = thumb_w
            props.rctDestination.bottom = thumb_h
            props.fVisible = 1
            # DwmUpdateThumbnailProperties(thumbnail, props) — the name matters: there is no
            # "DwmUpdateThumbnail" export, and a missing one means the properties are silently
            # never applied.
            dwmapi.DwmUpdateThumbnailProperties(thumb, ctypes.byref(props))

            # Pump messages briefly to let DWM render
            _pump(host_hwnd, 0.5)

            # Capture the host window via PrintWindow
            with _CaptureBitmap(thumb_w, thumb_h) as surface:
                user32.PrintWindow(ctypes.c_void_p(host_hwnd), surface.hdc, 2)
                img = surface.image()

            _GRAB_STATE.method = "thumbnail"
            return img
        finally:
            dwmapi.DwmUnregisterThumbnail(thumb)


def _thumb_capture(source: dict[str, Any]):
    """Alias for _grab_window_thumbnail (used in some code paths)."""
    return _grab_window_thumbnail(source)


# ── Window grab (dispatches to printwindow or thumbnail) ───────────────────

def _window_is_on_top(hwnd: int) -> bool:
    """True when the window itself owns its centre point — nothing else covers it there.

    A screen grab only tells the truth about a window that is actually on top; otherwise it
    returns whatever covers it.
    """
    rect = _window_rect(hwnd)
    if not rect:
        return False
    left, top, right, bottom = rect
    user32 = ctypes.windll.user32
    user32.WindowFromPoint.argtypes = [_POINT]
    user32.WindowFromPoint.restype = ctypes.c_void_p
    user32.GetAncestor.restype = ctypes.c_void_p
    at_point = user32.WindowFromPoint(_POINT((left + right) // 2, (top + bottom) // 2))
    if not at_point:
        return False
    root = user32.GetAncestor(ctypes.c_void_p(at_point), 2)  # GA_ROOT
    return int(root or 0) == int(hwnd)


def _grab_window(source: dict[str, Any]):
    """Capture a window, choosing the best method available."""
    hwnd = source.get("hwnd")
    if not hwnd:
        raise RuntimeError("No hwnd in source")

    user32 = ctypes.windll.user32
    if not user32.IsWindow(ctypes.c_void_p(hwnd)):
        raise _SourceGone()

    minimized = bool(user32.IsIconic(ctypes.c_void_p(hwnd)))
    if minimized:
        # A minimized window has no pixels of its own on screen; DWM keeps its last frame and
        # composites it into the thumbnail host.
        return _grab_window_thumbnail(source)

    # 1. PrintWindow — the window's own pixels. It prints pure black for plenty of real apps
    #    (Chromium/Electron/Qt here), which is why a blank result moves on rather than failing.
    try:
        img = _grab_window_printwindow(source)
        if not _is_blank(img):
            return img
    except Exception:
        pass

    # 2. DWM thumbnail — occlusion-independent: this returns THIS window's content even while
    #    other windows cover it.
    try:
        img = _grab_window_thumbnail(source)
        if not _is_blank(img):
            return img
    except Exception:
        pass

    # 3. Screen grab, only when the window really is on top of its own centre. Grabbing a rect
    #    that something else covers returns that other window — the bug where every picker row
    #    showed the currently focused app.
    if _window_is_on_top(hwnd):
        rect = _window_rect(hwnd)
        if rect:
            left, top, right, bottom = rect
            from PIL import ImageGrab

            img = ImageGrab.grab(bbox=(left, top, right, bottom), all_screens=True)
            if not _is_blank(img):
                _GRAB_STATE.method = "screen"
                return img

    raise RuntimeError(f"Cannot capture window {hwnd}")


# ── Video-link ROI: the host window's OWN pixels, cropped to the player ────────────────
# A posted video link plays in an iframe inside the Hermes window. Its ROI was grabbed from the
# SCREEN at the player's screen rect — so any window lying over the player showed up in the
# frame under the video-only prompt. The host window paints its whole window (Chromium stops
# only when completely covered), so grabbing the window itself (PrintWindow / DWM thumbnail)
# and cropping the player's rect out of it keeps covering windows out of the frame entirely.

def _rect_overlap_cover(rect: tuple[int, int, int, int], outer: tuple[int, int, int, int]) -> float:
    """Fraction of ``rect`` (x, y, w, h) that lies inside ``outer`` (l, t, r, b)."""
    x, y, w, h = rect
    if w <= 0 or h <= 0:
        return 0.0
    left, top, right, bottom = outer
    ix = max(0, min(x + w, right) - max(x, left))
    iy = max(0, min(y + h, bottom) - max(y, top))
    return (ix * iy) / float(w * h)


def resolve_link_host(rect: dict[str, Any]) -> int:
    """The hwnd of the Hermes window holding a video-link player's screen rect, or 0.

    The pane lives in a Hermes window and the player's rect is inside it by construction —
    z-order is deliberately NOT consulted first: a window restored to the background (or
    covered by the foreground app) must still be found, and the rect identifies its host
    uniquely. Walks the window list for Hermes-app windows containing the rect (smallest such
    window wins), and only falls back to "the window on top at the rect's centre" (for builds
    whose process name is not Hermes) when no Hermes window contains it.
    """
    try:
        x, y = int(rect.get("x")), int(rect.get("y"))
        w, h = int(rect.get("width")), int(rect.get("height"))
    except (TypeError, ValueError, AttributeError):
        return 0
    if w < 16 or h < 16:
        return 0
    target = (x, y, w, h)
    best: Optional[tuple[int, int]] = None  # (window area, hwnd)
    try:
        for entry in list_windows():
            hwnd = int(entry.get("hwnd") or 0)
            ew, eh = int(entry.get("width") or 0), int(entry.get("height") or 0)
            if not hwnd or ew <= 0 or eh <= 0:
                continue
            outer = (int(entry.get("x") or 0), int(entry.get("y") or 0),
                     int(entry.get("x") or 0) + ew, int(entry.get("y") or 0) + eh)
            if _rect_overlap_cover(target, outer) < 0.9:
                continue
            if "hermes" not in str(entry.get("exe") or "").lower():
                continue
            area = ew * eh
            if best is None or area < best[0]:
                best = (area, hwnd)
        if best is not None:
            return best[1]
        # Fallback: the top-most root window at the rect's centre, if it wholly contains it.
        user32 = ctypes.windll.user32
        user32.WindowFromPoint.argtypes = [_POINT]
        user32.WindowFromPoint.restype = ctypes.c_void_p
        user32.GetAncestor.restype = ctypes.c_void_p
        at_point = user32.WindowFromPoint(_POINT(x + w // 2, y + h // 2))
        if at_point:
            root = user32.GetAncestor(ctypes.c_void_p(at_point), 2)  # GA_ROOT
            root_hwnd = int(root or 0)
            root_rect = _window_rect(root_hwnd) if root_hwnd else None
            if root_rect and _rect_overlap_cover(target, root_rect) >= 0.9:
                return root_hwnd
    except Exception:
        return 0
    return 0


def grab_window_roi(hwnd: int, rect: dict[str, Any]):
    """Grab a video-link player's rect out of its HOST WINDOW's own pixels (not the screen).

    ``rect`` is the player's screen rectangle; the host window image (``_grab_window``:
    PrintWindow → DWM thumbnail → screen only if on top) is cropped to that rectangle mapped
    into the window's geometry. A covering window never enters the frame; a minimized host
    serves its frozen last frame (identical tick after tick, so the engine's similarity gate
    skips it) until the keep-in-background policy restores it.
    """
    try:
        rx, ry = int(rect.get("x")), int(rect.get("y"))
        rw, rh = int(rect.get("width")), int(rect.get("height"))
        host = int(hwnd)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("a video-link ROI needs a host hwnd and numeric x, y, width, height") from exc
    if not host or rw < 8 or rh < 8:
        raise RuntimeError("a video-link ROI needs a host window and a real rect")

    img = _grab_window({"kind": "window", "hwnd": host})

    user32 = ctypes.windll.user32
    minimized = bool(user32.IsIconic(ctypes.c_void_p(host)))
    method = str(_GRAB_STATE.method or "")
    geo = (_restored_rect(host) if minimized else _window_rect(host)) or _window_rect(host)
    if not geo:
        raise _SourceGone()
    gl, gt, gr, gb = geo
    gw, gh = gr - gl, gb - gt
    if gw <= 0 or gh <= 0 or img is None or img.width <= 0 or img.height <= 0:
        raise RuntimeError("the host window has no usable geometry")
    left, top = max(gl, rx), max(gt, ry)
    right, bottom = min(gr, rx + rw), min(gb, ry + rh)
    if right - left < 8 or bottom - top < 8:
        raise _SourceGone()  # the player is no longer over its host window

    # Where the bitmap's pixel (0,0) sits on screen, and its pixels per screen pixel:
    #  - DWM thumbnail / screen fallback: the DWM frame origin, scaled (thumbnail is capped).
    #  - PrintWindow: the RAW window rect origin, 1:1 (see _window_rect_raw). The bitmap is
    #    sized to the frame, so it stops short of the raw rect's right/bottom by the border;
    #    clamp to the pixels the bitmap actually holds.
    ox, oy, ex, ey = gl, gt, gr, gb
    sx = img.width / float(gw)
    sy = img.height / float(gh)
    if not minimized and method == "printwindow":
        raw = _window_rect_raw(host)
        if raw:
            ox, oy = raw[0], raw[1]
            ex, ey = min(raw[2], ox + img.width), min(raw[3], oy + img.height)
            sx = sy = 1.0
    left, top = max(left, ox), max(top, oy)
    right, bottom = min(right, ex), min(bottom, ey)
    if right - left < 8 or bottom - top < 8:
        raise _SourceGone()
    box = (
        int(round((left - ox) * sx)),
        int(round((top - oy) * sy)),
        int(round((right - ox) * sx)),
        int(round((bottom - oy) * sy)),
    )
    box = (max(0, box[0]), max(0, box[1]), min(img.width, box[2]), min(img.height, box[3]))
    if box[2] - box[0] < 4 or box[3] - box[1] < 4:
        raise _SourceGone()
    return img.crop(box)


def _control_hwnd(source: dict[str, Any]) -> int:
    """The window a keep/minimize-in-background policy controls for this source.

    A window source's own hwnd, or the host window a video-link source's ROI lives inside
    (its host_hwnd). Other kinds — and a link that resolved no host — have none.
    """
    if not isinstance(source, dict):
        return 0
    try:
        if source.get("kind") == "window":
            return int(source.get("hwnd") or 0)
        if source.get("video_link"):
            return int(source.get("host_hwnd") or 0)
    except (TypeError, ValueError):
        return 0
    return 0


# ── Main grab dispatcher ────────────────────────────────────────────────────

def _grab(source: dict[str, Any]):
    """Capture a frame from the given source (monitor / window / camera)."""
    kind = source.get("kind")
    if kind == "monitor":
        return _grab_monitor(source)
    elif kind == "window":
        return _grab_window(source)
    elif kind == "camera":
        return _grab_camera(source)
    else:
        raise ValueError(f"Unknown source kind: {kind}")


# ── High-resolution on-demand grab (restore a minimized window in the background) ─────────
# Measured on this Windows 11 host: PrintWindow on a MINIMIZED window returns a 276x45 garbage
# strip (no content); a DWM thumbnail is the last frame and is capped at THUMB_MAX_EDGE (1280).
# After ShowWindow(SW_SHOWNOACTIVATE) the window is back at its saved size with
# GetForegroundWindow unchanged, and the same PrintWindow returns the full-size frame
# (measured 536x359, ~95% content pixels) — identically after SetWindowPos(HWND_BOTTOM) drops
# it behind every other window (z-index 394, deep in the stack). ShowWindow(SW_SHOWMINNOACTIVE)
# then re-minimizes it with the foreground still unchanged. That is the only way to a sharp
# still of a minimized window. Used ONLY by on-demand snapshots: restoring fires the app's own
# restore events and animations, so the watch loop keeps the DWM thumbnail path.

_SW_SHOWNOACTIVATE = 4
_SW_SHOWMINNOACTIVE = 7
_HWND_BOTTOM = 1
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010
_SWP_NOOWNERZORDER = 0x0200


def _restored_window_ready(hwnd: int, timeout: float = 2.5) -> bool:
    """Wait for a just-restored window to be non-iconic and its DWM frame bounds to settle.

    Restoring runs the system restore animation; a capture mid-animation comes back as a
    clipped band (the same reason a restored minimized window's still is only upgraded once two
    DWM frame reads agree). Best-effort: False means the timeout expired — capture proceeds.
    """
    try:
        user32 = ctypes.windll.user32
        deadline = time.time() + timeout
        while time.time() < deadline and user32.IsIconic(ctypes.c_void_p(hwnd)):
            time.sleep(0.05)
        if user32.IsIconic(ctypes.c_void_p(hwnd)):
            return False
        time.sleep(0.10)
        previous = None
        while time.time() < deadline:
            current = _window_rect(hwnd)
            if current and current == previous:
                return True
            previous = current
            time.sleep(0.12)
        return False
    except Exception:
        return False


def _grab_window_restored(source: dict[str, Any]):
    """High-res still of a minimized window WITHOUT activating it.

    Restores it with SW_SHOWNOACTIVATE (no activation), drops it to the bottom of the z-order
    (SWP_NOACTIVATE — it stays a background window), waits for the restore animation to settle,
    then captures at full size via PrintWindow — and re-minimizes with SW_SHOWMINNOACTIVE in a
    finally, so a failed grab never leaves the window restored. Never activates the window and
    never touches the foreground (the restore itself is no-activate; if the app's own restore
    handler steals focus that is outside our control, but our calls do not).
    """
    hwnd = int(source.get("hwnd") or 0)
    if not hwnd:
        raise RuntimeError("No hwnd in source")
    user32 = ctypes.windll.user32
    if not user32.IsWindow(ctypes.c_void_p(hwnd)):
        raise _SourceGone()
    if not user32.IsIconic(ctypes.c_void_p(hwnd)):
        return _grab_window(source)
    try:
        user32.ShowWindow(ctypes.c_void_p(hwnd), _SW_SHOWNOACTIVATE)
        try:
            user32.SetWindowPos(
                ctypes.c_void_p(hwnd),
                ctypes.c_void_p(_HWND_BOTTOM),
                0,
                0,
                0,
                0,
                _SWP_NOSIZE | _SWP_NOMOVE | _SWP_NOACTIVATE | _SWP_NOOWNERZORDER,
            )
        except Exception:
            pass
        _restored_window_ready(hwnd)
        img = _grab_window_printwindow(source)
        if _is_blank(img):
            raise RuntimeError("restored window printed a blank frame")
        return img
    finally:
        try:
            user32.ShowWindow(ctypes.c_void_p(hwnd), _SW_SHOWMINNOACTIVE)
        except Exception:
            pass


# ── Peeking a covered window (on-demand stills) ─────────────────────────────────────────────
# Windows stops compositing a window once other windows cover it completely, and Chromium-based
# browsers (Chrome, Edge, Vivaldi, Electron apps) go further: they stop drawing new frames for
# an occluded window at all. A background browser playing a YouTube/video therefore prints its
# LAST painted frame — a still page, or YouTube's blurred ambient backdrop — for as long as it
# stays covered, no matter which capture API asks (PrintWindow, DWM thumbnail or Windows
# Graphics Capture all return the same frozen frame). The only way to a LIVE frame is to show
# the window for a moment: raise it to the top of the z-order WITHOUT activation, wait for its
# content to repaint (a fresh composited frame — measured ~70 ms for a 4K Vivaldi playing
# YouTube and for Edge playing a local test video), capture, and drop it straight back beneath
# the window that covered it. The foreground window and input focus never change (every call is
# SWP_NOACTIVATE). Used ONLY by on-demand stills (snapshots / crop captures): doing this on the
# watch loop's cadence would flash a background window over the user's work every tick.

_HWND_TOP = 0
_GW_HWNDPREV = 3


def _window_above(hwnd: int) -> int:
    """The window immediately above ``hwnd`` in the z-order (0 when it is at the very top)."""
    try:
        user32 = ctypes.windll.user32
        user32.GetWindow.restype = ctypes.c_void_p
        user32.GetWindow.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        prev = user32.GetWindow(ctypes.c_void_p(hwnd), _GW_HWNDPREV)
        return int(prev or 0)
    except Exception:
        return 0


def _frame_signature(img) -> bytes:
    """A tiny grey fingerprint of a frame — bytes only, no numpy (CI has none)."""
    try:
        return img.convert("L").resize((48, 30)).tobytes()
    except Exception:
        return b""


def _signature_delta(a: bytes, b: bytes) -> float:
    """Mean absolute grey difference between two :func:`_frame_signature` values."""
    if not a or not b or len(a) != len(b):
        return 0.0
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def _grab_window_peeked(source: dict[str, Any], timeout: float = 0.5):
    """Live frame of a COVERED window: reveal it without activation, grab, put it back.

    Raises it to the top of the non-topmost z-order with SWP_NOACTIVATE and polls PrintWindow
    until the frame differs from the frozen one the covered window was serving (a live video
    frame / a fresh page) or ``timeout`` expires — then restores it directly beneath the window
    that covered it. Never activates the window, never touches WS_EX_TOPMOST, and the restore
    runs in a finally so a failed grab cannot leave the window raised.
    """
    hwnd = int(source.get("hwnd") or 0)
    if not hwnd:
        raise RuntimeError("No hwnd in source")
    user32 = ctypes.windll.user32
    if not user32.IsWindow(ctypes.c_void_p(hwnd)):
        raise _SourceGone()
    flags = _SWP_NOSIZE | _SWP_NOMOVE | _SWP_NOACTIVATE | _SWP_NOOWNERZORDER
    # The frozen frame the covered window currently serves is the baseline: the window counts
    # as repainted once its frame moves away from it.
    frozen = None
    base = b""
    try:
        frozen = _grab_window_printwindow(source)
        base = _frame_signature(frozen)
    except Exception:
        frozen, base = None, b""
    above = _window_above(hwnd)
    try:
        user32.SetWindowPos(ctypes.c_void_p(hwnd), ctypes.c_void_p(_HWND_TOP), 0, 0, 0, 0, flags)
        img = frozen
        deadline = time.time() + max(0.05, float(timeout))
        while True:
            current = None
            try:
                current = _grab_window_printwindow(source)
            except Exception:
                current = None
            if current is not None and not _is_blank(current):
                img = current
                sig = _frame_signature(current)
                if base and sig and _signature_delta(sig, base) > 1.5:
                    break  # repainted: this is a live frame, not the frozen one
            if time.time() >= deadline:
                break
            time.sleep(0.04)
        if img is None or _is_blank(img):
            raise RuntimeError("peeked window printed a blank frame")
        _GRAB_STATE.method = "revealed"
        return img
    finally:
        target = above if above and above != hwnd else _HWND_BOTTOM
        try:
            user32.SetWindowPos(ctypes.c_void_p(hwnd), ctypes.c_void_p(target), 0, 0, 0, 0, flags)
        except Exception:
            pass


def grab_covered(source: dict[str, Any]):
    """On-demand still that sees a COVERED window's live content (see :func:`_grab_window_peeked`).

    Only a restored window that other windows cover is peeked — a visible window, a minimized
    window (its own restore path), a monitor or a camera takes the normal grab. Any failure in
    the peek falls back to the normal grab, so this never turns a working still into an error.
    """
    kind = source.get("kind") or ("window" if source.get("hwnd") else "monitor")
    if kind == "window" and int(source.get("hwnd") or 0):
        hwnd = int(source.get("hwnd") or 0)
        try:
            user32 = ctypes.windll.user32
            if (
                user32.IsWindow(ctypes.c_void_p(hwnd))
                and not user32.IsIconic(ctypes.c_void_p(hwnd))
                and not _window_is_on_top(hwnd)
            ):
                try:
                    return _grab_window_peeked({**source, "kind": "window"})
                except Exception:
                    pass
        except Exception:
            pass
    return _grab(source)


def grab_highres(source: dict[str, Any]):
    """Best-effort high-resolution frame for an ON-DEMAND snapshot.

    A minimized window is restored in the background without activation, captured at full size
    and put straight back to minimized (see :func:`_grab_window_restored`); any failure there
    falls back to the normal grab (a minimized window's DWM thumbnail). Any other window goes
    through :func:`grab_covered`: a COVERED browser stops painting for an occluded window, so
    its normal grab is the frozen last frame (a video reads as a blur) — the on-demand still
    reveals it for a moment without activation instead. Monitors and cameras take the normal grab.
    """
    kind = source.get("kind") or ("window" if source.get("hwnd") else "monitor")
    if kind == "window" and int(source.get("hwnd") or 0):
        hwnd = int(source.get("hwnd") or 0)
        try:
            if ctypes.windll.user32.IsIconic(ctypes.c_void_p(hwnd)):
                return _grab_window_restored({**source, "kind": "window"})
        except Exception:
            pass
    return grab_covered(source)


# ── Keeping a watched video window in the background ────────────────────────
# A MINIMIZED window renders nothing: the watch only ever gets its frozen DWM thumbnail, so
# video playing in it reads as a still or a blur. A window that is merely BEHIND other windows
# is not minimized — and while any part of it is on screen it keeps painting live frames
# (measured: Edge/Vivaldi playing a test video renders live while visible and freezes only
# once completely covered). So a watched window that plays VIDEO is restored with
# SW_SHOWNOACTIVATE and put directly behind the foreground window: in the background, never
# activated, never in front. It STAYS restored — the watch re-minimizes it only when the source
# changes to a non-video one (or stops). Every call here is no-activate: the foreground window
# and input focus never change.

def window_to_background(hwnd: int) -> bool:
    """Restore a MINIMIZED window into the background without activation.

    Returns True when the window was minimized and is now restored; it is placed directly
    behind the current foreground window in the z-order (SetWindowPos on the foreground hwnd
    puts it right behind it) and stays there — unlike ``_grab_window_restored`` it is NOT
    re-minimized, because the caller wants it to keep painting between ticks.
    """
    try:
        user32 = ctypes.windll.user32
        if not hwnd or not user32.IsWindow(ctypes.c_void_p(hwnd)):
            return False
        if not user32.IsIconic(ctypes.c_void_p(hwnd)):
            return False
        user32.ShowWindow(ctypes.c_void_p(hwnd), _SW_SHOWNOACTIVATE)
        _restored_window_ready(hwnd)
        try:
            try:
                user32.GetForegroundWindow.restype = ctypes.c_void_p
            except Exception:
                pass  # a test double's bound method has no settable restype; the call still works
            fg = user32.GetForegroundWindow()
            if fg and int(fg) != int(hwnd):
                user32.SetWindowPos(
                    ctypes.c_void_p(hwnd),
                    ctypes.c_void_p(int(fg)),
                    0,
                    0,
                    0,
                    0,
                    _SWP_NOSIZE | _SWP_NOMOVE | _SWP_NOACTIVATE | _SWP_NOOWNERZORDER,
                )
        except Exception:
            pass
        return not bool(user32.IsIconic(ctypes.c_void_p(hwnd)))
    except Exception:
        return False


def window_to_minimized(hwnd: int) -> bool:
    """Minimize a restored window again WITHOUT activation (SW_SHOWMINNOACTIVE).

    Returns True when the window is minimized now (it was restored and is iconic again).
    """
    try:
        user32 = ctypes.windll.user32
        if not hwnd or not user32.IsWindow(ctypes.c_void_p(hwnd)):
            return False
        if user32.IsIconic(ctypes.c_void_p(hwnd)):
            return False
        user32.ShowWindow(ctypes.c_void_p(hwnd), _SW_SHOWMINNOACTIVE)
        return bool(user32.IsIconic(ctypes.c_void_p(hwnd)))
    except Exception:
        return False


# ── Camera grab ─────────────────────────────────────────────────────────────

def _camera_open_failure(index: int, detail: str = "") -> str:
    """A camera-open failure that names the real cause instead of a phantom lock."""
    name = ""
    names = _camera_device_names()
    if 0 <= index < len(names):
        name = names[index]
    where = f"Camera {index}" + (f" ({name})" if name else "")
    tail = f" — {detail}" if detail else ""
    return f"Cannot open {where}{tail}"


def _grab_camera_ffmpeg(index: int, remember: bool = True):
    """One frame from a camera via ffmpeg's dshow input.

    Enumeration is already free with ffmpeg; reading a frame is a short-lived process. This
    exists for a build of OpenCV with no usable camera backend (this host: headless 5.0.0,
    neither DSHOW nor MSMF), where ``cv2.VideoCapture(index, CAP_DSHOW)`` can never open a
    real device while ffmpeg opens the very same dshow device without trouble.

    ``remember=False`` is for a picker thumbnail: ffmpeg's default dshow mode (small) must not
    be remembered as the watch's capture mode (a later watch would read at preview quality).
    """
    import io
    import subprocess

    candidates = _ffmpeg_candidates()
    if not candidates:
        raise RuntimeError(
            _camera_open_failure(
                index,
                "OpenCV has no camera backend here and ffmpeg was not found "
                "(PATH, C:\\tools\\ffmpeg, or the Hermes-bundled copy)",
            )
        )
    ffmpeg = candidates[0]
    names = _camera_device_names()
    name = names[index] if 0 <= index < len(names) else ""
    if not name:
        raise RuntimeError(_camera_open_failure(index, "no such device is enumerated"))
    try:
        proc = subprocess.run(
            [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "dshow", "-i", f"video={name}",
             "-frames:v", "1", "-f", "image2", "-vcodec", "mjpeg", "pipe:1"],
            capture_output=True, timeout=25,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(_camera_open_failure(index, "it did not deliver a frame in time"))
    data = proc.stdout or b""
    if not data:
        lines = [ln for ln in (proc.stderr or b"").decode("utf-8", "replace").splitlines() if ln.strip()]
        reason = lines[-1] if lines else "no frame was delivered"
        # A real DSHOW lock (another app holds the device) is the common cause here; naming
        # it is honest, and ffmpeg's own line says which.
        raise RuntimeError(_camera_open_failure(index, reason))
    from PIL import Image
    img = Image.open(io.BytesIO(data)).convert("RGB")
    if remember:
        try:
            _remember_camera_mode(index, (img.width, img.height))
        except Exception:
            pass
    _GRAB_STATE.method = "camera"
    return img


def _frame_is_black(frame) -> bool:
    """True for the all-black frame a DSHOW camera hands over right after a mode switch.

    Checks a strided sample rather than the full frame: ``std()`` over a 1080p+ frame costs
    tens of milliseconds and runs on every grab (both the watch's tick and every snapshot
    poll), while an every-4th-pixel view answers the same question for a fraction of the
    cost — a uniformly black frame is still black when sampled, and the dark noise of a real
    frame still clears the 1.0 threshold. Frames that are not arrays (tests' fakes) fall back
    to their own ``std()``.
    """
    try:
        try:
            sample = frame[::4, ::4]
        except Exception:
            sample = frame
        return float(sample.std()) < 1.0
    except Exception:
        return False


def _read_live_frame(cap, attempts: int = 12, pause: float = 0.12):
    """Read a frame that actually has something in it.

    A DSHOW device delivers one pure-black frame when the capture mode changes. Measured on this
    host: after ``_configure_camera_capture`` negotiated 2304x1536, frame 0 came back mean=0.0 and
    frame 1 was the real image. Handing that first frame to the engine made the opening capture
    black — and since two identical black frames compare as "unchanged", the watch then reported
    nothing at every tick and its preview stayed black. Bounded: a camera that really is in the
    dark still returns its frame rather than hanging.
    """
    ok, frame = False, None
    tries = max(1, attempts)
    for attempt in range(tries):
        ok, frame = cap.read()
        if ok and frame is not None and not _frame_is_black(frame):
            return True, frame
        if attempt < tries - 1:
            time.sleep(pause)
    return ok, frame


def _grab_camera(source: dict[str, Any]):
    """Capture a frame from a camera (held open between frames)."""
    import cv2

    index = int(source.get("index", 0))
    # A picker thumbnail only needs a 320 px row image, fastest possible: keep the driver's
    # default opening mode (640x480 YUY2 on the C920: ~0.6 s open, ~30 ms frame) instead of
    # negotiating the watch's 2304x1536 still mode (~2-3 s of cap.set calls + slow reads).
    # The route still releases this handle after the thumbnail, so the LED goes off.
    preview_fast = bool(source.get("camera_preview") and not source.get("snap_preview"))
    with _CAM_LOCK:
        cap = _CAM_HANDLE.get("cap")
        if cap is None or _CAM_HANDLE.get("index") != index:
            # Release any previous camera
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass
            cap = cv2.VideoCapture(index, cv2.CAP_DSHOW)
            if not cap.isOpened():
                try:
                    cap.release()
                except Exception:
                    pass
                _CAM_HANDLE["cap"] = None
                _CAM_HANDLE["index"] = None
                # Do not blame a phantom lock first: this build of OpenCV may have no usable
                # camera backend at all (this host: headless 5.0.0, neither DSHOW nor MSMF),
                # in which case a DSHOW open always fails while ffmpeg reads the very same
                # dshow device. Try that before reporting an open failure.
                return _grab_camera_ffmpeg(index, remember=not preview_fast)
            if source.get("snap_preview"):
                # A snapshot session opening the camera itself asked for its fast live-preview
                # mode (full-HD MJPG ~30 fps instead of the watch's still-capture mode at
                # ~1.7 fps). Only on a cold open: a camera the watch already holds keeps its
                # own mode — the shared handle is never renegotiated under the watch.
                _configure_camera_preview(cap, index)
            elif preview_fast:
                # Picker thumbnail: no mode negotiation at all (see preview_fast above).
                pass
            else:
                _configure_camera_capture(cap, index)
            _CAM_HANDLE["cap"] = cap
            _CAM_HANDLE["index"] = index
            _CAM_HANDLE["preview"] = preview_fast
        elif _CAM_HANDLE.get("preview") and not preview_fast:
            # The shared handle was opened for a picker thumbnail (small default mode). A real
            # capture (watch tick, snapshot, model snapshot) upgrades it to its own mode rather
            # than keeping the watch at thumbnail resolution; the usual rule stands — a handle
            # the request itself opened is never renegotiated under a running watch.
            if source.get("snap_preview"):
                _configure_camera_preview(cap, index)
            else:
                _configure_camera_capture(cap, index)
            _CAM_HANDLE["preview"] = False
        ok, frame = _read_live_frame(cap)
        if not ok or frame is None:
            raise RuntimeError(f"Camera {index} returned empty frame")

    # Convert BGR to RGB for PIL compatibility
    rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    from PIL import Image
    _GRAB_STATE.method = "camera"
    return Image.fromarray(rgb)


def _release_camera_locked() -> None:
    cap = _CAM_HANDLE.get("cap")
    _CAM_HANDLE["cap"] = None
    _CAM_HANDLE["index"] = None
    _CAM_HANDLE["preview"] = False
    if cap is not None:
        try:
            cap.release()
        except Exception:
            pass


def release_camera() -> None:
    """Close the camera device so its LED turns off when watching stops."""
    with _CAM_LOCK:
        _release_camera_locked()


def release_camera_if_preview() -> bool:
    """Release the shared camera handle only when it is still a preview-opened one.

    The preview-linger timer calls this instead of plain release_camera: a real capture that
    reused the preview handle clears the ``preview`` flag under the same ``_CAM_LOCK`` (see
    ``_grab_camera``), so the timer can never close a camera a watch or snapshot is using.
    Returns True when a handle was released.
    """
    with _CAM_LOCK:
        if not _CAM_HANDLE.get("preview") or _CAM_HANDLE.get("cap") is None:
            return False
        _release_camera_locked()
        return True


# ── Window state helpers ────────────────────────────────────────────────────

def _window_iconic(hwnd: int) -> bool:
    """Check if a window is minimized."""
    try:
        return bool(ctypes.windll.user32.IsIconic(ctypes.c_void_p(hwnd)))
    except Exception:
        return False


def _window_rested(hwnd: int) -> bool:
    """Check if a window exists and is not cloaked (i.e. has been 'rested' / shown)."""
    try:
        user32 = ctypes.windll.user32
        if not user32.IsWindow(ctypes.c_void_p(hwnd)):
            return False
        return not _is_cloaked(hwnd)
    except Exception:
        return False


# ── WindowsCapture class (for the abstraction layer) ───────────────────────

class WindowsCapture:
    """Windows implementation of the capture API."""

    def __init__(self):
        self._initialized = True

    def list_monitors(self) -> list[dict]:
        return list_monitors()

    def list_windows(self) -> list[dict]:
        return list_windows()

    def list_cameras(self, force: bool = False) -> list[dict]:
        return list_cameras(force)

    def list_sources(self) -> dict:
        return list_sources()

    def grab(self, source: dict):
        """Capture a frame from the given source. Returns a PIL Image."""
        return _grab(source)

    def grab_window_thumbnail(self, hwnd: int):
        """Capture a window thumbnail (for minimized windows)."""
        return _grab_window_thumbnail({"hwnd": hwnd})

    def is_minimized(self, source: dict) -> bool:
        """Check if a window (or a video link's host window) source is minimized."""
        hwnd = _control_hwnd(source)
        if not hwnd:
            return False
        return _window_iconic(hwnd)

    def get_window_rect(self, source: dict) -> tuple:
        """Get window rectangle (x, y, w, h)."""
        hwnd = _control_hwnd(source)
        if not hwnd:
            return (0, 0, 0, 0)
        rect = _window_rect(hwnd)
        if rect:
            return (rect[0], rect[1], rect[2] - rect[0], rect[3] - rect[1])
        return (0, 0, 0, 0)

    def supports_snap_full_res(self) -> bool:
        """Whether full-resolution snaps are supported."""
        return True

    def keep_window_in_background(self, source: dict) -> bool:
        """Restore a minimized window source into the background, without activation."""
        hwnd = _control_hwnd(source)
        if not hwnd:
            return False
        return window_to_background(hwnd)

    def minimize_window_in_background(self, source: dict) -> bool:
        """Minimize a restored window source again, without activation."""
        hwnd = _control_hwnd(source)
        if not hwnd:
            return False
        return window_to_minimized(hwnd)

    def cleanup(self) -> None:
        """Release any held resources."""
        release_camera()


# ── Backwards-compatible function exports ───────────────────────────────────

def grab(source: dict):
    return WindowsCapture().grab(source)


def keep_window_in_background(source: dict) -> bool:
    return WindowsCapture().keep_window_in_background(source)


def minimize_window_in_background(source: dict) -> bool:
    return WindowsCapture().minimize_window_in_background(source)


def grab_window_thumbnail(hwnd: int):
    return WindowsCapture().grab_window_thumbnail(hwnd)


def is_minimized(source: dict) -> bool:
    return WindowsCapture().is_minimized(source)


def get_window_rect(source: dict) -> tuple:
    return WindowsCapture().get_window_rect(source)


def supports_snap_full_res() -> bool:
    return True


def cleanup() -> None:
    release_camera()

