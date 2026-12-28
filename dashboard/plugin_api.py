"""Peripheral Vision — Hermes plugin backend.

Captures ONE explicitly-chosen monitor on an interval, filters out frames that
barely changed, and describes genuinely new frames with a configured
OpenAI-compatible multimodal vision endpoint.

Mounted by Hermes at ``/api/plugins/peripheral-vision/*`` (manifest.json →
``"api": "plugin_api.py"``).

Route map
---------
- ``GET  /monitors``  → enumerate displays (index, name, bounds, primary)
- ``GET  /sources``   → enumerate displays, app windows, and attached cameras
- ``POST /select``    → the pane publishes its live selection here; this is the
                         gate every content route below reads (45s TTL, the pane
                         re-publishes every 10s while it is open)
- ``POST /start``     → begin the loop on one explicitly selected source
                         (never defaults; the UI must prompt for a choice)
- ``POST /stop``      → stop the loop
- ``GET  /status``    → running state + ring buffer of recent descriptions
                         (the description text itself is gated with the content)
- ``POST /inject_mode`` → when fresh readings ride turns (pane pick beats the env var)
- ``POST /model_snapshots`` → hand the snapshot tool over to the model (or take it back);
                         the agent-half tool refuses while the toggle says off
- ``GET  /preview``   → last captured frame (downscaled data URL) for the pane,
                         gated: refused while the pane holds no selected source

State is persisted to ``$HERMES_HOME/cache/peripheral-vision/`` so the
``pre_llm_call`` hook (which runs in the agent/gateway process, not this web
process) can inject the freshest descriptions as conversation context.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import os
import re

# Cross-platform capture abstraction.
# Use an absolute import for test compatibility (tests load via importlib without a package).
import sys
import threading
import time
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Optional

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import HTMLResponse

sys.path.insert(0, str(Path(__file__).parent))


def _reload_local_capture_modules() -> None:
    """The dashboard remounts THIS API module on a plugin activate, but the platform modules
    it imports (the ``capture`` facade and ``capture_windows`` / ``capture_linux`` /
    ``capture_macos``) stay cached in sys.modules from the previous version — a stale
    ``capture`` would even lack newly added facade functions and break the mount, and a fresh
    plugin_api would keep calling old backend code. Reload this plugin's own loaded modules in
    place BEFORE the imports below (capture facade last). Only modules whose ``__file__`` lives
    in this plugin's dashboard/ dir qualify — never a same-named module elsewhere on sys.path.
    State shared with the backends through shared_state (CAM_HANDLE / GRAB_STATE / THUMB_HOST)
    is untouched.
    """
    import importlib

    here = Path(__file__).resolve().parent
    for _name in ("capture_windows", "capture_linux", "capture_macos", "capture"):
        _mod = sys.modules.get(_name)
        if _mod is None:
            continue
        _mod_file = getattr(_mod, "__file__", "") or ""
        if not _mod_file or Path(_mod_file).resolve().parent != here:
            continue
        try:
            importlib.reload(_mod)
        except Exception:
            pass


try:  # pragma: no cover - a reload nicety at mount; never fail a mount over it
    _reload_local_capture_modules()
except Exception:
    pass

from capture import (
    abort_camera_probe as capture_abort_camera_probe,
    camera_cache as capture_camera_cache,
    camera_is_quiet as capture_camera_is_quiet,
    camera_open as capture_camera_open,
    camera_source as capture_camera_source,
    cameras_probing as capture_cameras_probing,
    get_window_rect as capture_get_window_rect,
    grab as capture_grab,
    grab_covered as capture_grab_covered,
    grab_window_roi as capture_grab_window_roi,
    grab_window_thumbnail as capture_grab_window_thumbnail,
    keep_window_in_background as capture_keep_window_in_background,
    list_cameras as capture_list_cameras,
    list_monitors as capture_list_monitors,
    list_sources as capture_list_sources,
    list_windows as capture_list_windows,
    minimize_window_in_background as capture_minimize_window_in_background,
    preview_linger_supported as capture_preview_linger_supported,
    probe_cameras_now as capture_probe_cameras_now,
    release_camera as capture_release_camera,
    release_camera_if_preview as capture_release_if_preview,
    resolve_link_host as capture_resolve_link_host,
    window_exe as capture_window_exe,
    window_iconic as capture_window_iconic,
    window_source as capture_window_source,
)

router = APIRouter()

# ── Paths / constants ─────────────────────────────────────────────────────
HERMES_HOME = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
STATE_DIR = HERMES_HOME / "cache" / "peripheral-vision"
STATUS_PATH = STATE_DIR / "status.json"
LOG_PATH = STATE_DIR / "log.jsonl"
# Written by the plugin's agent half when it is unloaded (__init__.py::on_unload). That half
# runs in a different process and cannot reach this engine, so the request arrives as a file;
# the loop consumes it on its next tick and stops the watch itself.
STOP_REQUEST_PATH = STATE_DIR / "stop_request"
DEFAULT_INTERVAL_MS = 5000
DEFAULT_THRESHOLD = 85.0  # percent similarity above which a frame is "unchanged"
# Percent similarity BELOW which two consecutive LIVE frames of a watched window count as
# moving picture (video). Independent of the user's describe threshold: a user who sets 0
# describes every tick, and a blinking cursor is not a video.
_MOTION_SIMILARITY = 90.0
# How stale the frame behind /preview may get while nothing moves. Unchanged ticks no longer pay the
# intake resize + PNG encode, so the preview copy is refreshed on this cadence instead of every tick;
# it matches the pane's own 6s preview poll.
PREVIEW_MAX_AGE_S = float(os.environ.get("PV_PREVIEW_MAX_AGE_S") or 6.0)
# A status file is a claim, not proof. The loop heartbeats it on every tick, so a claim whose
# heartbeat has gone cold belongs to a process that died without stopping — a killed backend
# never reaches the terminal write at the end of _run. The plugin's agent half runs in ANOTHER
# process and gates context injection on this file, so liveness is judged by the heartbeat here
# and never by `running` alone. Kept equal to the reader's HEARTBEAT_MAX_AGE_S in __init__.py.
STATUS_HEARTBEAT_MAX_AGE_S = 120.0

# ── Inject mode ───────────────────────────────────────────────────────────
# WHEN a fresh reading is allowed to ride a turn. The desktop pane writes this file
# (POST /inject_mode below); the plugin's agent half reads it on every turn
# (__init__.py::inject_mode), so a pick in the pane applies to the next turn without
# restarting anything. Precedence — pane pick, then PV_VISION_INJECT_MODE (read from the
# process that runs the backend), then the default — is exactly the order the agent half
# applies, so what the pane shows is what the hook will read. Kept equal to the agent
# half's constants; the two processes must not import each other (see __init__.py::on_unload),
# so the copies move together and a test guards they cannot drift apart.
INJECT_MODE_PATH = STATE_DIR / "inject_mode"
TRIGGER_PATH = STATE_DIR / "trigger"
INJECT_MODE_ENV = "PV_VISION_INJECT_MODE"
INJECT_MODES = ("on_mention", "on_change", "always")
DEFAULT_INJECT_MODE = "on_mention"

# ── Capture control: who may capture (User | Model), and the model's source scope ──
# The composer's Capture control capsule (User / Model) writes these files through
# POST /model_snapshots; the agent-half snapshot tool (__init__.py::snapshot_tool) reads them
# and refuses while Capture control says off (User). Default: User — the snapshot ability is
# handed to the model only when the user picks Model in the composer, and picking Model opens
# the scope popup whose toggle (Any Source / Chosen Source) writes the scope file.
# Kept equal to __init__.MODEL_SNAPSHOTS_FILE / MODEL_SCOPE_FILE; the two halves must not
# import each other.
MODEL_SNAPSHOTS_FILE = "model_snapshots"
MODEL_SNAPSHOTS_PATH = STATE_DIR / MODEL_SNAPSHOTS_FILE
MODEL_SCOPE_FILE = "model_scope"
MODEL_SCOPE_PATH = STATE_DIR / MODEL_SCOPE_FILE
MODEL_SCOPES = ("any", "chosen")
DEFAULT_MODEL_SCOPE = "any"

LOG_KEEP = 400  # ring buffer size for descriptions

# ── Vision: frames follow Hermes' vision route ──────────────────────────────
# There is no fixed vision endpoint and no plugin-level pin here. When Hermes has an
# explicit ``auxiliary.vision`` backend configured (Settings → Models), that backend
# is the describe route — the same rule Hermes applies to image input in auto mode
# (``agent.image_routing._explicit_aux_vision_override``), even when the session
# model can see. With no aux pick, frames go to the model Hermes is CURRENTLY set to
# (the live session's pick, else config.yaml model.provider/model.default); only when
# Hermes says that model cannot see does the route walk to the first vision-capable
# model of Hermes' own fallback list. One place configures vision, so the pane cannot
# disagree with it.
# What this plugin has itself observed about a model's eyes: a route that described a frame can
# see, one that refused image input cannot. Relays rename models per key and the catalog cannot
# know those aliases, so a verdict learned from a real call is the only honest answer available
# for them. Absent = unknown, which the pane never renders as "cannot see".
OBSERVED_CAPS_PATH = STATE_DIR / "observed_caps.json"
VISION_TIMEOUT_S = int(os.environ.get("PV_VISION_TIMEOUT_S") or 60)
VISION_ATTEMPTS = int(os.environ.get("PV_VISION_ATTEMPTS") or 2)
# Output budget for a description. It has to cover the REASONING a model writes before its
# answer: behind a relay a "vision" slug can be a reasoning model whose 1600-character think
# block costs ~400 tokens on its own, so the old 400 cap returned finish_reason "length" with
# empty content and the pane reported a perfectly good model as having returned no text.
VISION_MAX_TOKENS = int(os.environ.get("PV_VISION_MAX_TOKENS") or 1200)
SOURCE_FAILURE_LIMIT = int(os.environ.get("PV_SOURCE_FAILURE_LIMIT") or 3)
VISION_MAX_WIDTH = int(os.environ.get("PV_VISION_MAX_WIDTH") or 1024)
# ── Model intake ──────────────────────────────────────────────────────────────
# The camera captures at its native mode; what TRAVELS is sized for the model that will read it,
# always keeping the original aspect ratio. Black bars appear only when the model's encoder needs a
# square — CLIP-class models squash a non-square frame, which silently wrecks the geometry they
# then describe.
_INTAKE_BY_PROVIDER: dict[str, tuple[int, int]] = {
    # provider -> (longest edge, total-pixel budget); 0 = no known budget
    "anthropic": (1568, 0),
    "openai": (2048, 0),
    "openai-codex": (2048, 0),
    "google": (1568, 0),
    "gemini": (1568, 0),
    "xai": (2048, 0),
}
_LOCAL_PROVIDER_HINTS = (
    "ollama", "llama", "llamacpp", "lmstudio", "lm-studio", "local", "vllm", "mlx", "text-generation",
    "unsloth", "voxta",
)
_CLIP_SQUARE_HINTS = ("llava", "bakllava", "moondream", "nanollava", "clip", "siglip", "blip")
DEFAULT_INTAKE_EDGE = 1568   # Claude's recommended long edge: the conservative common intake
LOCAL_INTAKE_EDGE = 1024     # local VLMs are built around ~1MP
CLIP_SQUARE_EDGE = 336       # CLIP ViT-L/14-336: hand it a square or it gets squashed
VISION_PROMPT = os.environ.get("PV_VISION_PROMPT") or (
    "Describe what is on this computer screen in 2-4 sentences: which apps or windows are "
    "visible, what the user appears to be doing, and any notable on-screen text."
)
# A posted video link plays inside an embedded player and the watch grabs that player's own
# rect, so the frame is the video area only. The generic screen prompt ("which apps or
# windows are visible") makes the model narrate player chrome and everything else — this one
# keeps it on the video content itself.
VIDEO_LINK_VISION_PROMPT = os.environ.get("PV_VIDEO_LINK_VISION_PROMPT") or (
    "This frame is the picture area of a video playing in an embedded player. Describe only "
    "what is happening in the video itself in 2-4 sentences: the scene, people, actions, and "
    "any text or captions that are part of the video. Ignore the player interface (controls, "
    "progress bar, play/pause, volume, settings, fullscreen, titles, channel names, logos, "
    "watermarks, recommendations) and never mention other windows, apps, or anything outside "
    "the video frame."
)
# Name hints only SUGGEST candidates in the picker; the capability verdict always
# comes from Hermes' own registry so there is no second model list to rot. Keep the
# hints narrow: broad family words ("claude", "gemini", "gpt-5") drag text-only
# bridges into the list, and a wrong suggestion is worse than no suggestion.
VISION_NAME_HINTS = (
    "vision", "multimodal", "-vl", "/vl", "vl/", "llava", "pixtral",
)
_LAST_DESCRIBER = ""  # "provider/model" that produced the most recent description
_LAST_ROUTE: Optional[dict[str, Any]] = None  # the route that actually served the last frame

# A route that answers 400/401/403/404/405/422 — or refuses the connection outright — will not
# work on the next tick either: the key, the permission or the model is wrong, or its endpoint is
# down. Those move the ladder on AND park for the cooldown. 429, 5xx and timeouts are transient:
# they move the ladder on for this frame too (the rung underneath describes), but stay unparked
# because the route may serve the very next frame.
_ROUTE_DEAD_STATUSES = frozenset({400, 401, 403, 404, 405, 422})
_ROUTE_DEAD_ERRORS = frozenset(
    {
        "APIConnectionError",
        "ConnectError",
        "ConnectTimeout",
        "URLError",
        "ConnectionError",
        "ConnectionRefusedError",
        "NewConnectionError",
        "RemoteProtocolError",
    }
)
# Long enough to stop paying for a dead route on every described frame, short enough that a fixed
# pick recovers by itself without a restart.
_ROUTE_COOLDOWN_S = 300.0
_ROUTE_DEAD: dict[str, tuple[float, BaseException]] = {}  # route key -> (when parked, failure)
_ROUTE_WARNED: set[str] = set()  # one log line per parked route, not one per tick
_WATCH_SESSION: dict[str, str] = {"id": ""}  # live chat whose model describes frames


# ── Monitor enumeration ───────────────────────────────────────────────────

# ── Cross-platform capture (delegates to the OS backend via capture.py) ──
# The thin wrappers below keep this module's call-sites unchanged; all
# Win32/GDI/DWM/OpenCV machinery lives in dashboard/capture_windows.py.

def list_monitors() -> list[dict[str, Any]]:
    """Enumerate connected displays (index, name, bounds, primary)."""
    return capture_list_monitors()


def list_windows(limit: int = 150) -> list[dict[str, Any]]:
    """Enumerate top-level windows with titles and geometry."""
    return capture_list_windows(limit)


def list_cameras(force: bool = False) -> list[dict[str, Any]]:
    """Enumerate attached cameras (cached; the probe runs in the background)."""
    return capture_list_cameras(force)


def probe_cameras_now() -> list[dict[str, Any]]:
    """Force a camera re-probe and return the device list."""
    return capture_probe_cameras_now()


def cameras_probing() -> bool:
    """Whether a camera probe is in flight."""
    return capture_cameras_probing()


def abort_camera_probe() -> None:
    """Signal an in-flight camera probe to stop."""
    capture_abort_camera_probe()
def _source_from_id(source_id: str) -> Optional[dict[str, Any]]:
    """The source a pick names, resolved without enumerating devices.

    Cameras and displays resolve by index arithmetic; windows fall back to the full listing.
    Enumerating on a pick is what made it slow enough for the desktop app's 30s RPC timeout to fire.
    """
    match = re.fullmatch(r"camera-(\d+)", source_id)
    if match:
        return capture_camera_source(int(match.group(1)))
    if source_id in ("camera-default", "default-camera"):
        cached = capture_camera_cache().get("devices") or []
        best = next((c for c in cached if c.get("default")), cached[0] if cached else None)
        return capture_camera_source(int(best.get("index") or 0) if best else 0)
    match = re.fullmatch(r"(?:monitor|display)-(\d+)", source_id)
    if match:
        index = int(match.group(1))
        return next((m for m in capture_list_monitors() if int(m.get("index", -1)) == index), None)
    match = re.fullmatch(r"window-(\d+)", source_id)
    if match:
        hwnd = int(match.group(1))
        # Direct lookup when the backend offers it (Win32: one window, no EnumWindows sweep);
        # otherwise fall back to the listing.
        try:
            direct = capture_window_source(hwnd)
        except Exception:
            direct = None
        if direct is not None:
            return direct
        return next((w for w in list_windows() if int(w.get("hwnd") or 0) == hwnd), None)
    return None


def _link_rect_from_payload(payload: dict[str, Any]) -> tuple[Optional[dict[str, int]], Optional[str]]:
    """Validate a posted video-link rect: a dict with numeric x/y/width/height in sane bounds.

    A non-dict ``rect`` (a string, list, number) used to raise AttributeError on ``rect.get``
    and surface as a 500; it is a bad request, answered with an error like any other.
    """
    rect = payload.get("rect")
    if not isinstance(rect, dict):
        return None, "rect with numeric x, y, width, height is required for a video link"
    try:
        x = int(rect.get("x"))
        y = int(rect.get("y"))
        width = int(rect.get("width"))
        height = int(rect.get("height"))
    except (TypeError, ValueError):
        return None, "rect with numeric x, y, width, height is required for a video link"
    if width < 16 or height < 16 or width > 20000 or height > 20000:
        return None, "rect width/height must be 16–20000"
    if abs(x) > 100000 or abs(y) > 100000:
        return None, "rect x/y must be within ±100000"
    return {"x": x, "y": y, "width": width, "height": height}, None


def _video_link_source(source_id: str, payload: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The source a posted VIDEO LINK names: a live rect inside the Hermes pane.

    The pane embeds the video (YouTube iframe with native controls) in its preview area and
    posts the iframe's screen rect here; the watch grabs that exact region every tick. The ROI
    is cropped out of the HOST window's OWN pixels (``host_hwnd`` — the Hermes window that
    contains the rect, resolved here; see capture_windows.grab_window_roi), so a window lying
    over the player never enters the frame and the video-only prompt can never describe another
    app. A host window that is minimized is restored into the background without activation by
    the engine's keep-in-background policy — the watch keeps running. When no host window can
    be found (non-Windows backends) the source stays a plain screen-rect grab.

    ``link`` (the embed URL the iframe loads) rides along so /status can hand it back: a pane
    that remounts (or the renderer reloading) re-mounts the SAME player where the running
    watch's rect points, instead of leaving the watch grabbing whatever is at the old rect.
    """
    if not source_id.startswith("video-link"):
        return None
    rect, error = _link_rect_from_payload(payload)
    if error:
        return {
            "id": source_id,
            "kind": "monitor",
            "label": str(payload.get("label") or "Video link"),
            "error": error,
        }
    source = {
        "id": source_id,
        "kind": "monitor",  # a screen-region grab
        **rect,
        "label": str(payload.get("label") or "Video link"),
        "video_link": True,
    }
    link = payload.get("link")
    if isinstance(link, str):
        link = link.strip()
        # blob: URLs exist only in the document that minted them — after a renderer reload they
        # are dead, so only real URLs ride along (an attached local file is not restored; the
        # pane falls back to its preview until the user attaches/plays again).
        if link.startswith(("http://", "https://")) and len(link) <= 2048:
            source["link"] = link
    try:
        host = int(capture_resolve_link_host(source) or 0)
    except Exception:
        host = 0
    if host:
        source["host_hwnd"] = host
    return source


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



# ── Grab dispatcher (cross-platform; pixels come from the backend) ───────
# Thumbnail + grab state live in shared_state so the capture backends can report
# how a frame was obtained (``method``) and why it is not live (``waiting``)
# through the same per-thread object this module reads.
from shared_state import CAM_HANDLE, GRAB_STATE, THUMB_HOST, THUMB_PROC

_GRAB_STATE = GRAB_STATE  # per-thread: the watcher loop and the pane's previews must not mix

# Backwards-compatible alias for tests/older code.
# Tests monkeypatch api._CAM_HANDLE["cap"].
_CAM_HANDLE = CAM_HANDLE


_THUMB_HOST = THUMB_HOST
_THUMB_PROC = THUMB_PROC


def _get_capture_backend():
    import capture
    return capture._backend()


def _grab_method() -> str:
    """How this thread's last frame was obtained (printwindow / screen / thumbnail / camera)."""
    return getattr(_GRAB_STATE, "method", "") or ""


def _grab_waiting() -> str:
    """Why this thread's last frame is not live, or an empty string when it is live."""
    return getattr(_GRAB_STATE, "waiting", "") or ""


def _video_link_focus() -> bool:
    """True while this thread is describing a posted video link's own frame."""
    return bool(getattr(_GRAB_STATE, "video_link", False))

_LOG_LOCK = threading.Lock()    # serialises log ring-buffer reads + writes so concurrent engine ticks can't corrupt log.jsonl
_PREVIEW_LOCK = threading.Lock()
# Picker thumbnail captures can arrive in bursts: an old client mounts every row at once, so
# a 150-window list fires 150 /preview requests. The frontend now loads rows near the viewport
# only, and this gate caps how many threads actually grab/encode at the same time (waiters
# queue in their own request thread; nothing is dropped). A threading gate is process-wide and
# safe across the test suite's separate event loops.
_PICKER_PREVIEW_GATE = threading.BoundedSemaphore(4)

_PREVIEW_CACHE: dict[tuple[int, int], dict[str, Any]] = {}  # (frame_seq, width) -> /preview payload
_PREVIEW_CACHE_MAX = 32  # the pane asks for a handful of widths; the rest is the picker's rows

# ── Last-frame cache ──────────────────────────────────────────────────────
# Every successful capture is remembered per source, so a later capture that fails — a minimized
# window whose DWM surface came back blank, a camera that hands out no frame — can answer with the
# last real frame instead of an error. A handful of full-resolution images: newest wins.
_LAST_FRAME_LOCK = threading.Lock()
_LAST_FRAMES: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
_LAST_FRAMES_MAX = 6


def _frame_key(source: dict[str, Any]) -> str:
    kind = source.get("kind") or ("window" if source.get("hwnd") else "monitor")
    ident = source.get("id") or source.get("hwnd") or source.get("index")
    return f"{kind}:{ident}"


def _remember_frame(source: dict[str, Any], img: Any) -> None:
    """Keep ``img`` as that source's last good frame. Best-effort: never fail a capture over it."""
    try:
        if img is None:
            return
        key = _frame_key(source)
        with _LAST_FRAME_LOCK:
            _LAST_FRAMES[key] = {"img": img, "at": time.time(), "label": source.get("label") or key}
            _LAST_FRAMES.move_to_end(key)
            while len(_LAST_FRAMES) > _LAST_FRAMES_MAX:
                _LAST_FRAMES.popitem(last=False)
    except Exception:
        pass


def _recall_frame(source: dict[str, Any]) -> Optional[dict[str, Any]]:
    """That source's last good frame — ``{"img", "at", "label"}`` — or None."""
    try:
        key = _frame_key(source)
    except Exception:
        return None
    with _LAST_FRAME_LOCK:
        entry = _LAST_FRAMES.get(key)
        if entry is None:
            return None
        _LAST_FRAMES.move_to_end(key)
        return dict(entry)


def _fallback_note(source: dict[str, Any], entry: dict[str, Any], reason: str) -> str:
    """The waiting-style note a served fallback frame carries (the pane shows it verbatim)."""
    age = max(0.0, time.time() - float(entry.get("at") or 0.0))
    ago = f"{int(age)}s ago" if age < 120 else f"{int(age // 60)}m ago"
    label = source.get("label") or entry.get("label") or "that source"
    return f"live capture failed ({reason[:120]}); showing the last frame captured for {label} — {ago}"


def _grab(source: dict[str, Any]):
    """PIL image of the chosen source: an application window, a display, or a camera.

    A successful grab is remembered as that source's last frame, which is exactly what a later
    failed grab falls back to (see _recall_frame) instead of erroring.

    A source carrying ``"still": True`` is an ON-DEMAND capture (the snapshot session's opening
    still, a retake): a window that other windows cover is then revealed for a moment without
    activation so its live frame is captured (capture_windows.grab_covered). Chromium-based
    browsers stop painting while occluded, so the plain grab of a covered browser playing a
    video is the frozen last frame — a blur. The watch loop keeps the plain grab: revealing on
    its cadence would flash a background window over the user's work every tick.
    """
    _GRAB_STATE.waiting = ""  # only the backend's window path can report a non-live frame
    host = int(source.get("host_hwnd") or 0) if source.get("video_link") else 0
    if host:
        # Video link: crop the player's rect from its HOST window's own pixels — a window
        # covering the player never enters the frame (see capture_windows.grab_window_roi).
        img = capture_grab_window_roi(host, source)
    else:
        img = capture_grab_covered(source) if source.get("still") else capture_grab(source)
    _remember_frame(source, img)
    return img


def release_camera() -> None:
    """Close the camera device so its LED turns off when watching stops."""
    capture_release_camera()


_PREVIEW_LINGER_LOCK = threading.Lock()
_PREVIEW_LINGER_TIMER: Optional[threading.Timer] = None
_PREVIEW_LINGER_GEN = 0


def _camera_preview_linger_s() -> float:
    """Seconds a preview-opened camera stays warm after the last thumbnail.

    PV_CAMERA_PREVIEW_LINGER_S (default 10, 0 = release right away, clamped 0..120).
    """
    raw = (os.environ.get("PV_CAMERA_PREVIEW_LINGER_S") or "").strip()
    if not raw:
        return 10.0
    try:
        return max(0.0, min(120.0, float(raw)))
    except ValueError:
        return 10.0


def _release_after_preview() -> None:
    """Close — or briefly keep warm — the camera a picker thumbnail opened.

    A cold DSHOW open costs ~2 s (the device init; reads are 0-90 ms), so a thumbnail that
    reopens the camera for every menu look feels slow. Keeping the preview handle for a short
    linger makes repeat previews instant (composer row + pane row, re-opening the menu) without
    leaving the webcam on: the timer closes it after PV_CAMERA_PREVIEW_LINGER_S idle seconds.
    The timer uses release_camera_if_preview(), which only closes a handle still flagged as a
    preview handle — a real capture that reuses the handle clears that flag under _CAM_LOCK,
    so this can never close a camera the watch or a snapshot is using. Backends without the
    preview flag (non-Windows) keep the old always-release-immediately rule.
    """
    linger = _camera_preview_linger_s()
    if linger <= 0 or not capture_preview_linger_supported():
        release_camera()
        return
    global _PREVIEW_LINGER_TIMER, _PREVIEW_LINGER_GEN
    with _PREVIEW_LINGER_LOCK:
        _PREVIEW_LINGER_GEN += 1
        gen = _PREVIEW_LINGER_GEN
        if _PREVIEW_LINGER_TIMER is not None:
            _PREVIEW_LINGER_TIMER.cancel()

        def _fire() -> None:
            with _PREVIEW_LINGER_LOCK:
                if gen != _PREVIEW_LINGER_GEN:
                    return
            capture_release_if_preview()

        timer = threading.Timer(linger, _fire)
        timer.daemon = True
        _PREVIEW_LINGER_TIMER = timer
        timer.start()


def _env_int(name: str) -> int:
    """Positive int from the environment, else 0 — a typo must not break the watch loop."""
    try:
        value = int((os.environ.get(name) or "").strip())
    except ValueError:
        return 0
    return value if value > 0 else 0


def _vision_intake(provider: str = "", model: str = "", base_url: str = "") -> dict[str, Any]:
    """The frame size the recipient model will actually take: ``max_edge``, ``max_pixels``, ``square``.

    Order of authority: ``PV_VISION_MAX_EDGE`` (or the older ``PV_VISION_MAX_WIDTH``) plus
    ``PV_VISION_MAX_PIXELS``/``PV_VISION_SQUARE`` win outright; then a square-only encoder, because
    that is correctness rather than budget; then the provider's own budget; then a local-endpoint
    guess; then the default. Never raises — an unresolvable model still gets a sane frame.
    """
    provider_key = (provider or "").strip().lower()
    name = f"{provider_key}/{model or ''}".lower()
    env_edge = _env_int("PV_VISION_MAX_EDGE") or _env_int("PV_VISION_MAX_WIDTH") or 1024
    env_pixels = _env_int("PV_VISION_MAX_PIXELS")
    env_square = (os.environ.get("PV_VISION_SQUARE") or "").strip().lower()

    for alias, canonical in (("claude", "anthropic"), ("codex", "openai-codex"), ("gpt", "openai")):
        # A local bridge (claude-web, codex-bridge, ...) proxies a cloud model: it takes that
        # model's intake, not the local ~1MP guess, even though its base_url is loopback.
        if alias in provider_key and provider_key not in _INTAKE_BY_PROVIDER:
            provider_key = canonical
            break
    edge, pixels = _INTAKE_BY_PROVIDER.get(provider_key, (0, 0))
    source = "provider" if edge else ""
    if not edge:
        local = provider_key in _LOCAL_PROVIDER_HINTS or any(
            hint in (base_url or "").lower()
            for hint in ("127.0.0.1", "localhost", "::1", "0.0.0.0")
        )
        edge, pixels = (LOCAL_INTAKE_EDGE, LOCAL_INTAKE_EDGE ** 2) if local else (DEFAULT_INTAKE_EDGE, 0)
        source = "local" if local else "default"
    square = any(hint in name for hint in _CLIP_SQUARE_HINTS)
    if square:
        edge, pixels, source = CLIP_SQUARE_EDGE, CLIP_SQUARE_EDGE ** 2, "clip"
    if env_square in ("0", "false", "no", "off"):
        square = False
    elif env_square in ("1", "true", "yes", "on"):
        square, source = True, "env"
    if env_edge:
        edge, source = env_edge, "env"
    if env_pixels:
        pixels = env_pixels
    return {"max_edge": edge, "max_pixels": pixels, "square": square, "source": source}


def _intake_frame(img, intake: dict[str, Any]):
    """Fit ``img`` to a model's intake: shrink only, aspect preserved, black bars when square."""
    from PIL import Image

    width, height = getattr(img, "size", (0, 0))[:2]
    if not width or not height or not intake:
        return img
    edge = int(intake.get("max_edge") or 0)
    pixels = int(intake.get("max_pixels") or 0)
    scale = 1.0
    if edge and max(width, height) > edge:
        scale = edge / float(max(width, height))
    if pixels and (width * height) * scale * scale > pixels:
        scale = min(scale, (pixels / float(width * height)) ** 0.5)
    if scale < 1.0:
        resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS", None)
        size = (max(1, round(width * scale)), max(1, round(height * scale)))
        img = img.resize(size, resampling) if resampling is not None else img.resize(size)
    if not intake.get("square") or img.width == img.height:
        return img
    side = max(img.size)
    canvas = Image.new("RGB", (side, side), (0, 0, 0))
    canvas.paste(img.convert("RGB"), ((side - img.width) // 2, (side - img.height) // 2))
    return canvas


_WATCH_INTAKE: dict[str, Any] = {"at": 0.0, "value": {}}


def _watch_intake() -> dict[str, Any]:
    """Intake for the model that will read the frames the loop is publishing (memoized ~10s)."""
    now = time.time()
    if _WATCH_INTAKE["value"] and now - _WATCH_INTAKE["at"] < 10:
        return _WATCH_INTAKE["value"]
    try:
        route = _route()
        value = _vision_intake(
            str(route.get("provider") or ""),
            str(route.get("model") or ""),
            str(route.get("base_url") or ""),
        )
    except Exception:  # noqa: BLE001 — sizing must never stop the watch loop
        value = _vision_intake()
    _WATCH_INTAKE.update(at=now, value=value)
    return value


_THUMB_MAX_EDGE = 1920  # a published copy never travels larger than this (full-res stills are local)


def _publish_copy(img, intake: dict[str, Any] = None):
    """The copy that travels: fitted to the model's intake, and never larger than a window grab.

    Capture runs at the device's native mode (1080p up to 4K), so this is where a frame becomes what
    the model can take — original aspect ratio kept, black bars only for a square-only encoder.
    Publishing or diffing the raw 4K frame as PNG cost tens of megabytes plus two full-size decodes
    per similarity check; the full-resolution frame is still what a still grab hands out.
    """
    from PIL import Image

    if intake:
        img = _intake_frame(img, intake)
    width, height = getattr(img, "size", (0, 0))[:2]
    if not width or not height or max(width, height) <= _THUMB_MAX_EDGE:
        return img
    scale = _THUMB_MAX_EDGE / float(max(width, height))
    resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS", None)
    size = (max(1, round(width * scale)), max(1, round(height * scale)))
    return img.resize(size, resampling) if resampling is not None else img.resize(size)


def _png_bytes(img) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG")
    return buf.getvalue()


def _similarity(a: bytes, b: bytes) -> float:
    """Percent similarity of two PNGs via a 64x64 grayscale mean-abs-diff."""
    from PIL import Image, ImageChops, ImageStat

    with Image.open(io.BytesIO(a)) as ia, Image.open(io.BytesIO(b)) as ib:
        ga = ia.convert("L").resize((64, 64))
        gb = ib.convert("L").resize((64, 64))
        diff = ImageChops.difference(ga, gb)
        mean = ImageStat.Stat(diff).mean[0]
    return max(0.0, 100.0 - (mean / 255.0 * 100.0))


def _fast_small(img):
    """Cheap box-reduced copy of a frame, for diffing only.

    ``reduce()`` drops whole pixel blocks with no resampling math: 4K -> 480x270 costs a few ms
    where the intake-grade LANCZOS resize of the same frame costs ~80 ms, and a similarity check
    cannot tell the two apart (it compares 64x64 grayscale either way).
    """
    width, height = getattr(img, "size", (0, 0))[:2]
    if not width or not height:
        return img
    factor = max(1, min(width, height) // 270)
    return img.reduce(factor) if factor > 1 else img


def _thumb_bytes(img) -> bytes:
    """64x64 grayscale fingerprint of a frame: everything a similarity check needs."""
    from PIL import Image

    grey = img.convert("L")
    resampling = getattr(getattr(Image, "Resampling", Image), "BILINEAR", None)
    thumb = grey.resize((64, 64), resampling) if resampling is not None else grey.resize((64, 64))
    return thumb.tobytes()


def _similarity_bytes(a: bytes, b: bytes) -> float:
    """Percent similarity of two 64x64 fingerprints.

    Same formula, and therefore the same threshold meaning, as :func:`_similarity` — without
    decoding two full PNGs to get there.
    """
    if not a or len(a) != len(b):
        return 0.0
    total = 0
    for x, y in zip(a, b):
        total += x - y if x > y else y - x
    return max(0.0, 100.0 - (total / len(a) / 255.0 * 100.0))


def _wire_jpeg(image, width: int) -> tuple[bytes, int, int]:
    """Resize a frame for the pane and JPEG-encode it.

    The pane hands this straight to an ``<img>``, so the wire format is ours to pick: JPEG encodes
    ~15x faster than PNG at preview size and carries ~4x fewer bytes through the JSON-RPC hop.
    """
    from PIL import Image

    if image.mode != "RGB":
        image = image.convert("RGB")
    ratio = min(1.0, float(width) / max(1, image.width))
    if ratio < 1.0:
        resampling = getattr(getattr(Image, "Resampling", Image), "BILINEAR", None)
        size = (max(1, int(image.width * ratio)), max(1, int(image.height * ratio)))
        image = image.resize(size, resampling) if resampling is not None else image.resize(size)
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=80)
    return buf.getvalue(), image.width, image.height


def _preview_get(seq: int, width: int) -> Optional[dict[str, Any]]:
    """The encoded preview for this exact frame and width, if the pane already asked for it.

    The pane polls /preview every few seconds and the picker asks row by row; on a static screen the
    frame does not change between polls, so the encode is reused instead of repeated.
    """
    with _PREVIEW_LOCK:
        return _PREVIEW_CACHE.get((int(seq), int(width)))


def _preview_put(seq: int, width: int, payload: dict[str, Any]) -> None:
    with _PREVIEW_LOCK:
        for key in [k for k in _PREVIEW_CACHE if k[0] != int(seq)]:  # only the current frame is live
            _PREVIEW_CACHE.pop(key, None)
        _PREVIEW_CACHE[(int(seq), int(width))] = payload


class _NeedsVisionModel(RuntimeError):
    """The active model cannot accept images: the pane must prompt for one that can."""

    def __init__(self, provider: str, model: str, detail: str = "") -> None:
        """Build the user-facing text: what is paused, what it means, and how to resume.

        ``detail`` is the *reason* only — provider error bodies belong in ``self.raw``, not in a
        sentence the user has to read, so it is trimmed to one clause.
        """
        self.provider = provider
        self.model = model
        self.raw = detail
        target = "/".join(part for part in (provider, model) if part) or "the current model"
        reason = " ".join((detail or "").split())
        if len(reason) > 160:
            reason = reason[:157].rstrip() + "..."
        super().__init__(
            f"Live descriptions are paused: {target} cannot process images, so no frame can be "
            f"described. Capture keeps running — switch this chat to a vision-capable model, or "
            f"set a vision model under Settings → Models → auxiliary vision." + (f" Reason: {reason}" if reason else "")
        )


_CFG_CACHE: dict[str, Any] = {"at": 0.0, "cfg": None}
_CAP_CACHE: dict[tuple[str, str], tuple[float, Optional[bool]]] = {}
_OBSERVED_CAPS: dict[tuple[str, str], bool] = {}  # (provider, model) -> verdict seen at runtime


def _hermes_cfg(ttl: float = 5.0) -> dict[str, Any]:
    """Hermes' own config, read-only (short TTL: the user can switch models any time)."""
    now = time.time()
    cached = _CFG_CACHE.get("cfg")
    if isinstance(cached, dict) and now - float(_CFG_CACHE.get("at") or 0.0) < ttl:
        return cached
    try:
        from hermes_cli.config import load_config_readonly

        cfg = load_config_readonly() or {}
    except Exception:
        cfg = {}
    if isinstance(cfg, dict):
        _CFG_CACHE.update({"at": now, "cfg": cfg})
        return cfg
    return {}


def _live_session_record(session_id: str) -> Optional[dict[str, Any]]:
    """The live session record for ``session_id``, however the caller names it.

    The desktop pane sends the STORED session id (the ``local-…`` id from its session list and
    the ``?resume=`` URL), but ``_sessions`` is keyed by a short per-process RUNTIME id and keeps
    the stored id in ``session_key``. A plain ``_sessions.get(stored_id)`` therefore missed the
    very session on screen and every lookup fell back to the profile default in ``config.yaml``:
    frames went to a model the user is not talking to, and the pane credited that model. Match
    the runtime id first, then the stored key, then the agent's own ``session_id`` — all three
    identities name one conversation.
    """
    if not session_id:
        return None
    try:
        from tui_gateway import server as gw

        with gw._sessions_lock:
            sessions = dict(gw._sessions)
    except Exception:
        return None
    record = sessions.get(session_id)
    if isinstance(record, dict):
        return record
    for record in sessions.values():
        if not isinstance(record, dict) or record.get("_finalized"):
            continue
        agent = record.get("agent")
        if (
            str(record.get("session_key") or "") == session_id
            or str(getattr(agent, "session_id", "") or "") == session_id
        ):
            return record
    return None


_STORED_ROUTE_CACHE: dict[str, tuple[float, tuple[str, str]]] = {}


def _stored_session_route(session_id: str) -> tuple[str, str]:
    """(provider, model) from the profile session store — the cross-process truth.

    The desktop API runs inside the plugin host child (``plugins.isolation: host``), a process
    where the gateway's ``_sessions`` registry does not exist: sessions live in the Hermes
    process, so the in-process lookup reads an empty dict here and every frame silently fell
    back to ``config.yaml``'s default. The session store is the one place this process can
    still see the conversation (the same store ``DashboardServices.recent_sessions`` reads):
    its ``model`` cell is kept current on every turn — provider-qualified for relays
    (``auto/best-coding``) — and its ``model_config`` cell carries the provider the session is
    actually routed through (``_context_route.provider``, else the billing provider).
    """
    if not session_id:
        return ("", "")
    # The store read opens SQLite (tens of ms) and this runs per status poll (2.5s) and per
    # describe tick: cache briefly, the same pattern _hermes_cfg uses. A /model switch still
    # lands within one poll, and an explicit no-session answer is not cached (callers pass
    # different ids).
    now = time.time()
    hit = _STORED_ROUTE_CACHE.get(session_id)
    if hit and now - hit[0] < 2.0:
        return hit[1]
    try:
        from persistence.conversation.sessions import SessionId
        from persistence_assembly import open_persistence_reader, profile_scope

        scope = profile_scope()
        with open_persistence_reader(scope.profile_dir) as reader:
            target = SessionId(session_id)
            if not reader.sessions.owns_session(target):
                return ("", "")
            record = reader.sessions.get(target)
    except Exception:
        return ("", "")
    if record is None:
        return ("", "")
    model = str(record.model or "").strip()
    if not model:
        return ("", "")
    provider = ""
    route = record.model_config.get("_context_route") if isinstance(record.model_config, dict) else None
    if isinstance(route, dict):
        provider = str(route.get("provider") or "").strip()
    provider = provider or str(record.billing_provider or "").strip()
    if provider and model:
        _STORED_ROUTE_CACHE[session_id] = (now, (provider, model))
    return (provider, model)


def _live_session_model(session_id: str) -> tuple[str, str]:
    """(provider, model) the given LIVE chat session is running right now.

    The user picks a model per conversation, which outranks ``config.yaml``'s
    default: frames must go to the model on screen, not to whatever the config
    happens to name. The gateway's live registry answers when it is reachable
    (``plugins.isolation: in_process``); under the default host isolation this
    process has no registry, so the profile session store answers instead — the
    same store the Hermes process writes on every turn, so both surfaces agree.

    A session whose agent has not been built yet (a resumed chat, a lazily created
    one) carries its route in ``model_override`` and, failing that, the store's
    ``model`` cell — so answer from those instead of reporting "no live session"
    and silently describing with a different model than the one on screen.
    """
    session = _live_session_record(session_id)
    if session is None:
        # Not in this process' registry (the usual case under ``plugins.isolation: host``):
        # the session store still knows the model the on-screen conversation is running.
        return _stored_session_route(session_id)
    agent = session.get("agent")
    if agent is not None:
        try:
            from tui_gateway import server as gw

            info = gw._session_info(agent, session)
            provider = str(info.get("provider") or "").strip()
            model = str(info.get("model") or "").strip()
            if model:
                return (provider, model)
        except Exception:
            pass
    override = session.get("model_override")
    if isinstance(override, dict) and str(override.get("model") or "").strip():
        return (
            str(override.get("provider") or "").strip(),
            str(override.get("model") or "").strip(),
        )
    stored = _stored_session_route(session_id)
    if stored[1]:
        return stored
    try:
        from tui_gateway.model_switch import _session_default_route

        model, provider = _session_default_route(session)
        return (str(provider or "").strip(), str(model or "").strip())
    except Exception:
        return ("", "")


def _active_model(cfg: dict[str, Any], session_id: str = "") -> tuple[str, str, str]:
    """(provider, model, source) Hermes is currently set to.

    ``source`` is ``"session"`` when it came from the live chat session (the model
    the user actually selected) and ``"config"`` when it fell back to the profile
    default in ``config.yaml``.
    """
    provider, model = _live_session_model(session_id)
    if provider and model:
        return (provider, model, "session")
    block = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    return (
        str(block.get("provider") or "").strip(),
        str(block.get("default") or "").strip(),
        "config",
    )


def _specified_vision(cfg: dict[str, Any], provider: str, model: str) -> Optional[bool]:
    """True/False when Hermes knows this model's image support, None when unknown.

    Uses Hermes' own resolver (config overrides → managed local runtime →
    models.dev catalog → Ollama probe → provider profile) so this plugin never
    keeps a competing list of what can see.

    A model the catalog has never heard of — every relay alias, which is most of what
    OpenAI-compatible gateways front — resolves to ``None``, not ``False``: "unknown" is the
    honest answer, and the pane treats only ``False`` as "cannot see". What this plugin CAN
    add is its own evidence: a frame described successfully, or the endpoint explicitly
    refusing image input. That observation outranks a catalog that does not list the model.
    """
    key = (provider, model)
    if not _OBSERVED_CAPS:
        _observed_capability()
    observed = _OBSERVED_CAPS.get(key)
    if observed is not None:
        return observed
    now = time.time()
    hit = _CAP_CACHE.get(key)
    if hit and now - hit[0] < 30.0:
        return hit[1]
    try:
        from agent.image_routing import _lookup_supports_vision

        verdict: Optional[bool] = _lookup_supports_vision(provider, model, cfg)
        verdict = None if verdict is None else bool(verdict)
    except Exception:
        verdict = None
    _CAP_CACHE[key] = (now, verdict)
    return verdict


def _observed_capability() -> dict[tuple[str, str], bool]:
    """Capability verdicts this process has actually seen, persisted across restarts.

    The catalog cannot know a relay's aliases, so the plugin keeps the two facts it can
    establish itself: a route that described a frame can see, and a route that refused image
    input cannot. Anything else stays absent (unknown).
    """
    if _OBSERVED_CAPS:
        return _OBSERVED_CAPS
    try:
        data = json.loads(OBSERVED_CAPS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _OBSERVED_CAPS
    if isinstance(data, dict):
        for name, value in data.items():
            provider, _, model = str(name).partition("\x1f")
            if provider and model and isinstance(value, bool):
                _OBSERVED_CAPS[(provider, model)] = value
    return _OBSERVED_CAPS


def _remember_capability(provider: str, model: str, sees: bool) -> None:
    """Record one observed verdict so the next status poll reports it."""
    if not provider or not model:
        return
    key = (provider, model)
    if _OBSERVED_CAPS.get(key) is sees:
        return
    _OBSERVED_CAPS[key] = sees
    _CAP_CACHE.pop(key, None)  # the observation outranks a cached catalog miss
    try:
        payload = {f"{p}\x1f{m}": v for (p, m), v in _OBSERVED_CAPS.items()}
        _write_json(OBSERVED_CAPS_PATH, payload)
    except Exception:  # best-effort: a read-only state dir must not break describing
        pass


def _env_value(name: str) -> str:
    """Secret by env-var name: live environment first, then HERMES_HOME/.env."""
    if not name:
        return ""
    value = (os.environ.get(name) or "").strip()
    if value:
        return value
    try:
        for line in (HERMES_HOME / ".env").read_text(encoding="utf-8", errors="replace").splitlines():
            match = re.match(rf"\s*(?:export\s+)?{re.escape(name)}\s*=\s*(.*)$", line)
            if match:
                return match.group(1).strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def _live_session_endpoint(session_id: str, provider: str) -> tuple[str, str]:
    """(base_url, api_key) of the LIVE session's own client — the endpoint actually in play.

    A session-level provider (``commandcode``, ``opencode``, a ``custom_providers`` entry, an
    OAuth/web route) usually has no ``providers.<name>`` block in ``config.yaml``, so a
    config-only lookup finds no endpoint and reports "no endpoint known". The session's agent
    already carries the endpoint AND key Hermes resolved for it, so ask the agent.
    """
    if not session_id or not provider:
        return ("", "")
    session = _live_session_record(session_id)
    if session is None:
        return ("", "")
    agent = session.get("agent")
    if agent is None:
        return ("", "")
    try:
        from tui_gateway import server as gw

        info = gw._session_info(agent, session)
        if str(info.get("provider") or "").strip() != provider:
            return ("", "")  # aux model on another provider — resolve it independently
        return (
            str(getattr(agent, "base_url", "") or "").strip(),
            str(getattr(agent, "api_key", "") or "").strip(),
        )
    except Exception:
        return ("", "")


def _registry_endpoint(provider: str) -> tuple[str, str]:
    """(base_url, api_key) from Hermes' own provider registry (built-ins, aliases, customs)."""
    if not provider:
        return ("", "")
    try:
        from hermes_cli.providers import resolve_provider_full

        pdef = resolve_provider_full(provider)
        if pdef is None:
            return ("", "")
        base_url = str(getattr(pdef, "base_url", "") or "").strip()
        key = ""
        for env_var in getattr(pdef, "api_key_env_vars", ()) or ():
            key = _env_value(str(env_var))
            if key:
                break
        return (base_url, key)
    except Exception:
        return ("", "")


def _endpoint(cfg: dict[str, Any], provider: str, session_id: str = "") -> tuple[str, str]:
    """(base_url, api_key) for ``provider``; ("", "") when genuinely unknown.

    Layered so ANY provider Hermes can run resolves: the live session's own client, then Hermes'
    provider registry (built-ins, aliases, ``custom_providers``), then ``config.yaml``. The key is
    resolved here and never stored in status payloads.
    """
    base_url, key = _live_session_endpoint(session_id, provider)
    if base_url:
        return (base_url, key)

    base_url, key = _registry_endpoint(provider)
    if base_url:
        return (base_url, key or _env_value(f"{provider.upper().replace('-', '_')}_API_KEY"))

    providers = cfg.get("providers") if isinstance(cfg.get("providers"), dict) else {}
    entry = providers.get(provider) if isinstance(providers.get(provider), dict) else {}
    block = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    is_active = provider and provider == str(block.get("provider") or "").strip()

    base_url = str(entry.get("base_url") or "").strip()
    if not base_url and is_active:
        base_url = str(block.get("base_url") or "").strip()

    key = str(entry.get("api_key") or "").strip() or _env_value(str(entry.get("key_env") or "").strip())
    if not key and is_active:
        key = _env_value(str(block.get("key_env") or "").strip())
    if not key:
        key = _env_value(f"{provider.upper().replace('-', '_')}_API_KEY")
    return base_url, key


def _drop_legacy_pin() -> None:
    """Delete a ``vision_model.json`` left behind by a version that still pinned a model.

    Routing ignores the file now, so leaving it would only mislead: a stale pin on disk plus a
    pane that no longer offers one is exactly the sort of ghost setting users keep believing in.
    Best-effort — a read-only state dir must not break resolution.
    """
    try:
        (STATE_DIR / "vision_model.json").unlink()
    except OSError:
        pass


def _normalize_inject_mode(raw: str) -> str:
    """A mode name, case/space-insensitively (hyphens read as underscores); '' when unknown."""
    value = str(raw or "").strip().lower().replace("-", "_")
    return value if value in INJECT_MODES else ""


def _inject_mode_state() -> dict[str, str]:
    """Which mode rides turns, and where that choice comes from.

    The file the pane writes outranks ``PV_VISION_INJECT_MODE``, which outranks the default
    — the same order the agent half applies per turn. ``source`` names the winner so the
    pane can say why instead of guessing.
    """
    try:
        pinned = _normalize_inject_mode(INJECT_MODE_PATH.read_text(encoding="utf-8"))
    except OSError:
        pinned = ""
    if pinned:
        return {"mode": pinned, "source": "pane"}
    from_env = _normalize_inject_mode(os.environ.get(INJECT_MODE_ENV) or "")
    if from_env:
        return {"mode": from_env, "source": "environment"}
    return {"mode": DEFAULT_INJECT_MODE, "source": "default"}


def _save_inject_mode(mode: str) -> None:
    """Persist the pane's pick (a bare mode name); '' clears it back to env/default.

    Plain text, not JSON: the agent half reads this file on every turn and one line IS the
    payload — but it still gets the atomic swap, because a torn read would flip the mode
    for a turn.
    """
    if mode:
        _write_text_atomic(INJECT_MODE_PATH, mode + "\n")
        return
    try:
        INJECT_MODE_PATH.unlink()
    except OSError:
        pass


# ── Watch trigger ──────────────────────────────────────────────────────────
# A plain-language condition the pane stores; the engine tests it against each fresh
# description and fires (once, edge-triggered) when it goes false -> true. Persisted as
# JSON so the agent half can read it and the pane can show fired state.
def _trigger_state() -> dict[str, Any]:
    try:
        raw = TRIGGER_PATH.read_text(encoding="utf-8")
        data = json.loads(raw)
        if isinstance(data, dict):
            return {
                "condition": str(data.get("condition") or ""),
                "armed": bool(data.get("armed")),
                "fired": bool(data.get("fired")),
                "last_verdict": bool(data.get("last_verdict")),
            }
    except (OSError, ValueError, TypeError):
        pass
    return {"condition": "", "armed": False, "fired": False, "last_verdict": False}


def _save_trigger(condition: str, armed: bool, fired: bool, last_verdict: bool) -> None:
    _write_json(TRIGGER_PATH, {
        "condition": condition,
        "armed": armed,
        "fired": fired,
        "last_verdict": last_verdict,
    })


def _reset_trigger_edge() -> None:
    """A new watch starts a fresh edge test: a stale ``fired`` from the previous watch would
    mute the next firing (the notification and the pane's fired tag key off that edge) while
    the condition still holds."""
    state = _trigger_state()
    if not state.get("condition") and not state.get("armed"):
        return  # never configured: do not create a trigger record
    _save_trigger(state.get("condition", ""), bool(state.get("armed")), False, False)


def _trigger_matches(description: str, condition: str) -> bool:
    if not condition.strip():
        return False
    # Case-insensitive substring match: the condition is a phrase the user expects to
    # see in the description. A real LLM judge would be more accurate but this keeps
    # the backend dependency-free and deterministic.
    return condition.strip().lower() in (description or "").lower()


# Endpoints
@router.post("/trigger")
async def post_trigger(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    state = _trigger_state()
    condition = str(payload.get("condition") or "").strip()
    # Empty condition clears the trigger entirely (and disarms).
    if not condition:
        _save_trigger("", False, False, False)
        return {"ok": True, "trigger": _trigger_state()}
    _save_trigger(condition, state.get("armed", False), False, False)
    return {"ok": True, "trigger": _trigger_state()}


@router.post("/trigger/arm")
async def post_trigger_arm(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    state = _trigger_state()
    armed = bool(payload.get("armed"))
    # Arming starts a fresh edge test. A stale last_verdict would keep a re-armed trigger
    # (the pane's Armed/Disarmed toggle, used to re-arm after a firing) from ever firing
    # again while its condition is still true.
    _save_trigger(state.get("condition", ""), armed, False, False)
    return {"ok": True, "trigger": _trigger_state()}


def _model_snapshots_enabled() -> bool:
    """True while Capture control is set to Model (the composer's User/Model capsule)."""
    try:
        raw = MODEL_SNAPSHOTS_PATH.read_text(encoding="utf-8")
    except OSError:
        return False
    return raw.strip().lower() in ("on", "1", "true", "yes")


def _model_scope() -> str:
    """Which sources the model may reach while Capture control is Model.

    ``any`` (the default, also when the file is absent or unreadable) — any listed source;
    ``chosen`` — only the source currently chosen in the pane, with a running watch."""
    try:
        raw = MODEL_SCOPE_PATH.read_text(encoding="utf-8").strip().lower()
    except OSError:
        return DEFAULT_MODEL_SCOPE
    return "chosen" if raw == "chosen" else DEFAULT_MODEL_SCOPE


def _model_snapshots_state() -> dict[str, Any]:
    """What /status publishes for Capture control: enabled (Model holds it) + source scope."""
    return {"enabled": _model_snapshots_enabled(), "scope": _model_scope()}


def _save_model_snapshots(enabled: bool) -> None:
    """Persist Capture control (one-line text, atomic swap: the agent half reads this file on
    every tool call). Both states are written — an explicit User is a decision the user can
    see, not the absence of one."""
    _write_text_atomic(MODEL_SNAPSHOTS_PATH, "on\n" if enabled else "off\n")


def _save_model_scope(scope: str) -> None:
    """Persist the scope chosen in the popup (one-line text, atomic swap)."""
    _write_text_atomic(MODEL_SCOPE_PATH, ("chosen" if scope == "chosen" else "any") + "\n")


# How often the watch checks for changes. The pane's pick persists in this file (plain
# one-line text, atomic swap, same reason as the inject-mode pick). There is no manual
# mode any more — snapshots are the composer's on-demand buttons, so a watch always keeps
# a rhythm.
INTERVAL_PATH = STATE_DIR / "interval"


def _normalize_interval(raw: Any) -> int:
    """A rhythm in ms the engine can run — 500..600000; -1 when invalid."""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return -1
    return value if 500 <= value <= 600_000 else -1


def _save_interval(ms: int) -> None:
    """Persist the pane's rhythm pick (a bare integer, ms)."""
    _write_text_atomic(INTERVAL_PATH, f"{int(ms)}\n")


def _interval_state(running: bool) -> dict[str, Any]:
    """The rhythm the watch checks at, and where that choice comes from."""
    if running:
        ms = int(getattr(ENGINE, "interval_ms", DEFAULT_INTERVAL_MS) or 0)
        if not 500 <= ms <= 600_000:
            # A watch started before manual was retired can still hold 0 — report the
            # rhythm a restart would take, not a mode that no longer exists.
            ms = DEFAULT_INTERVAL_MS
        return {"ms": ms, "source": "engine"}
    try:
        from_file = _normalize_interval(INTERVAL_PATH.read_text(encoding="utf-8").strip())
    except OSError:
        from_file = -1
    if from_file >= 0:
        return {"ms": from_file, "source": "pane"}
    return {"ms": DEFAULT_INTERVAL_MS, "source": "default"}


def _aux_vision_target(cfg: dict[str, Any]) -> dict[str, str]:
    """The user's explicit ``auxiliary.vision`` pick (provider/model/base_url), or {}.

    Mirrors Hermes' own predicate (``agent.image_routing._explicit_aux_vision_override``):
    an ``auto``/empty provider with no model and no base_url is a placeholder, not a pick.
    A real pick IS the vision route — Hermes sends image work there even when the main
    model can see, and so does this plugin.
    """
    aux = cfg.get("auxiliary") if isinstance(cfg.get("auxiliary"), dict) else {}
    vision = aux.get("vision") if isinstance(aux.get("vision"), dict) else {}
    provider = str(vision.get("provider") or "").strip()
    model = str(vision.get("model") or "").strip()
    base_url = str(vision.get("base_url") or "").strip()
    if not vision or (provider.lower() in {"", "auto"} and not model and not base_url):
        return {}
    return {"provider": provider, "model": model, "base_url": base_url}


def _route(session_id: str = "") -> dict[str, Any]:
    """Resolve the model that describes frames — Hermes' own rule, not a plugin pin.

    Precedence:
    1. the explicit ``auxiliary.vision`` backend configured in Hermes' settings, whenever
       there is one. Hermes itself routes image input to that backend in ``auto`` mode even
       when the main model has native vision (``agent.image_routing.
       _explicit_aux_vision_override``), so the describe route follows it rather than
       second-guessing it;
    2. the model the CURRENT SESSION is running — the fallback under that pick, and the
       route itself when no aux backend is configured. Unknown is not evidence: a relay
       alias the catalog has never heard of is tried, and a refusal is recorded as a verdict,
       so the ladder settles the question on the first frame instead of guessing;
    3. the first vision-capable model from Hermes' own fallback list (proven -> verified ->
       fallback_providers -> suggested), only when no aux pick is set and the session model
       positively cannot see (or no session/config model is known at all). This is the same
       list the pane shows as vision candidates — including Hermes' own
       ``fallback_providers`` chain, the rungs the session itself walks when its provider
       dies — used as the last-resort describe route instead of the text-only model.
    """
    sid = session_id or str(_WATCH_SESSION.get("id") or "")
    cfg = _hermes_cfg()
    active_provider, active_model, active_source = _active_model(cfg, sid)
    active_caps = (
        _specified_vision(cfg, active_provider, active_model)
        if active_provider and active_model
        else None
    )
    aux = _aux_vision_target(cfg)
    # An aux block without a model names nothing this plugin can call, and a provider of
    # ``auto`` names no endpoint this plugin can address, so neither is a pick.
    aux_provider = str(aux.get("provider") or "").strip() or active_provider
    aux_model = str(aux.get("model") or "").strip()
    use_aux = bool(aux_model) and aux_provider.lower() not in {"", "auto"}
    if use_aux:
        # Hermes has an auxiliary.vision backend: it is the image route, session model or not.
        provider = aux_provider
        model = aux_model
        source = "auxiliary"
        base_url = aux.get("base_url") or _endpoint(cfg, provider, sid)[0]
    elif active_caps is False or not active_model:
        # No aux pick and the session model is text-only (or absent): walk Hermes' own
        # vision fallback list — proven, then declared, then name-suggested — and use the
        # first entry that is not the dead session route itself.
        fallback = next(
            (
                c for c in _vision_candidates(cfg, {
                    "active_provider": active_provider,
                    "active_model": active_model,
                    "active_source": active_source,
                    "supports_vision": active_caps,
                })
                if (c.get("provider"), c.get("model")) != (active_provider, active_model)
            ),
            None,
        )
        if fallback:
            provider = fallback["provider"]
            model = fallback["model"]
            source = "fallback_list"
            base_url = _endpoint(cfg, provider, sid)[0]
        else:
            provider = active_provider
            model = active_model
            source = active_source
            base_url = _endpoint(cfg, provider, sid)[0]
    else:
        provider = active_provider
        model = active_model
        source = active_source
        base_url = _endpoint(cfg, provider, sid)[0]
    return {
        "provider": provider,
        "model": model,
        "source": source,
        "active_provider": active_provider,
        "active_model": active_model,
        "active_source": active_source,
        "session_id": sid,
        "active_supports_vision": active_caps,
        "supports_vision": (
            _specified_vision(cfg, provider, model) if provider and model else None
        ),
        "base_url": base_url,
    }


def _looks_multimodal(name: str) -> bool:
    lowered = (name or "").lower()
    return any(hint in lowered for hint in VISION_NAME_HINTS)


def _vision_candidates(cfg: dict[str, Any], route: dict[str, Any]) -> list[dict[str, str]]:
    """Vision-capable models in the user's config, the currently active one first.

    Read-only diagnostics for the pane: it names models Hermes already knows can see, so a
    session stuck on a text-only model has somewhere concrete to point. Nothing here is
    selectable — the describe route follows Hermes' own model and its ``auxiliary.vision`` pick.

    Candidates come from configured providers: models this plugin has PROVEN can see (their
    frames were described), then models declaring ``supports_vision: true``, then models whose
    name suggests image input and that Hermes does not report as text-only.

    The proven list leads because it is the only evidence available for a relay: an
    OpenAI-compatible gateway renames models per key, so neither ``config.yaml`` nor models.dev
    can say whether ``cmd/…-vision-exp`` sees, while a described frame settles it.
    """
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(provider: str, model: str, label: str = "") -> None:
        if not provider or not model or (provider, model) in seen or len(out) >= 40:
            return
        seen.add((provider, model))
        out.append({"provider": provider, "model": model, "label": label or f"{provider} · {model}"})

    active_provider = str(route.get("active_provider") or "")
    active_model = str(route.get("active_model") or "")
    where = "this session" if route.get("active_source") == "session" else "config default"
    if route.get("supports_vision") is not False:
        add(active_provider, active_model, f"{active_provider} · {active_model} ({where})")

    _observed_capability()
    proven = [pair for pair, sees in _OBSERVED_CAPS.items() if sees]

    verified: list[tuple[str, str]] = []
    suggested: list[tuple[str, str]] = []
    providers = cfg.get("providers") if isinstance(cfg.get("providers"), dict) else {}
    for provider, entry in providers.items():
        if not isinstance(entry, dict):
            continue
        models = entry.get("models")
        undecided: list[str] = []
        if isinstance(models, dict):
            for name, meta in models.items():
                declared = meta.get("supports_vision") if isinstance(meta, dict) else None
                if declared is True:
                    verified.append((str(provider), str(name)))
                elif declared is None:
                    undecided.append(str(name))
        elif isinstance(models, list):
            undecided = [str(name) for name in models]
        for name in undecided:
            if _looks_multimodal(name) and _specified_vision(cfg, str(provider), name) is not False:
                suggested.append((str(provider), name))
    for provider, model in proven:
        add(provider, model, f"{provider} · {model} (described a frame)")
    for provider, model in verified:
        add(provider, model)
    # Hermes' own fallback chain (``fallback_providers`` / legacy ``fallback_model``): the
    # ordered rungs the session itself walks when its provider dies. They sit between declared
    # and name-guessed candidates — an entry the user listed as a usable backup outranks a
    # name guess but is not evidence it can see, the way a described frame or a declared flag is.
    fallbacks = cfg.get("fallback_providers")
    if not isinstance(fallbacks, list) and isinstance(cfg.get("fallback_model"), dict):
        fallbacks = [cfg.get("fallback_model")]
    for entry in fallbacks if isinstance(fallbacks, list) else []:
        if not isinstance(entry, dict):
            continue
        add(str(entry.get("provider") or "").strip(), str(entry.get("model") or "").strip())
    for provider, model in suggested:
        # A name hint is a guess; an observation is evidence. A model this plugin has already
        # watched fail is not offered again just because its name contains "vision".
        if _OBSERVED_CAPS.get((provider, model)) is not False:
            add(provider, model)
    return out


def _jpeg_b64(png: bytes, max_width: int = None, intake: dict[str, Any] = None) -> str:
    """Re-encode a grab for the wire: fit the model's intake, JPEG, base64 (no data: prefix)."""
    from PIL import Image

    with Image.open(io.BytesIO(png)) as image:
        image = image.convert("RGB")
        if intake:
            image = _intake_frame(image, intake)
        else:
            limit = max_width or VISION_MAX_WIDTH
            if limit and image.width > limit:
                image = image.resize((limit, max(1, round(image.height * limit / image.width))))
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=80)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _message_text(payload: dict[str, Any]) -> str:
    """Plain text out of an OpenAI-style completion (handles part lists)."""
    choices = payload.get("choices") or []
    if not choices:
        return ""
    content = (choices[0].get("message") or {}).get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):  # some gateways return content parts
        return " ".join(
            part.get("text", "") for part in content if isinstance(part, dict) and part.get("text")
        ).strip()
    return ""


def _budget_exhausted(payload: dict[str, Any]) -> bool:
    """True when the completion stopped on the token cap with nothing in ``content``.

    Vision endpoints in front of a REASONING model spend the budget on ``reasoning_content``
    before writing a single visible token, so a 400-token cap returns
    ``finish_reason: "length"`` with empty text. Reading that as "returned no text" told the
    user a model that sees perfectly well was broken; the frame is described on the retry with
    a budget that leaves room for the answer.
    """
    choices = payload.get("choices") or []
    if not choices:
        return False
    if _message_text(payload):
        return False
    return str(choices[0].get("finish_reason") or "").lower() == "length"


class _TokenStarved(RuntimeError):
    """The completion hit the token cap before writing any text — retried with more room."""

    def __init__(self, max_tokens: int) -> None:
        self.max_tokens = max_tokens
        super().__init__(f"the model used all {max_tokens} tokens before answering")


# A text-only model behind a relay does not always refuse the request: it receives the whole
# payload, cannot see the picture, and ANSWERS anyway — "I'm sorry, but I can't see the contents
# of your screen…". That is a description in form and a non-answer in fact, and recording it as
# proof of vision is how a blind model ended up first in the pane's candidate list.
_BLIND_ANSWER_PATTERNS = (
    r"can(?:no|')?t see (?:the |any )?(?:contents? of (?:your|the) )?"
    r"(?:(?:computer|device|actual|whole|entire) )?(?:screen|image|picture|screenshot|attachment)",
    r"(?:do not|don't|cannot|can't) (?:actually )?see (?:any |the )?"
    r"(?:(?:computer|device) )?(?:image|picture|screenshot|screen)",
    r"i (?:can(?:no|')t|am unable to) (?:view|process|access|read) (?:the |any )?"
    r"(?:(?:computer|device) )?(?:image|picture|screenshot|screen)",
    r"as an? (?:ai|language model)[^.]{0,40}?(?:cannot|can't|don't|do not) (?:see|view|process) (?:images?|pictures?|screenshots?)",
    r"(?:image|picture|screenshot|attachment) (?:is|was) (?:not|never) (?:provided|attached|received|included)",
    r"there is no image (?:here|provided|attached|in this)",
    r"i (?:don't|do not) have (?:access to )?(?:the |an? )?(?:image|picture|screenshot)",
    r"(?:no|without) (?:image|picture|screenshot|visual) (?:was |were |is |has been )?(?:provided|attached|received|included)",
)


def _answer_without_seeing(text: str) -> bool:
    """True when the reply is the model admitting it could not see the frame.

    A relay in front of a text-only model returns HTTP 200 and a polite apology rather than an
    error, so status and ``finish_reason`` are both clean and only the wording tells the two
    apart. A reply that opens by disclaiming the image is not evidence of vision.

    Curly apostrophes are folded to ASCII first: models emit ``can’t`` as often as ``can't``,
    and a pattern that only knows the straight form misses the most common answer of all.
    """
    lowered = (text or "").replace("\u2019", "'").replace("\u2018", "'").replace("\u02bc", "'")
    lowered = " ".join(lowered.lower().split())
    if not lowered:
        return False
    return any(re.search(pattern, lowered) for pattern in _BLIND_ANSWER_PATTERNS)


_IMAGE_REFUSAL_PATTERNS = (
    # The endpoint names IMAGE INPUT as the thing it will not take. Every pattern has to be about
    # the payload's modality, because the giveaway words ("image", "vision", "media") show up in
    # error bodies that mean something else entirely — a model id containing "vision", an
    # image-GENERATION model rejected on the chat path, an embedding model. Reading those as
    # "cannot process images" tells the user their vision model is blind when it is not (#196).
    r"supports? text input only",
    r"(?:does|do) not (?:support|accept|handle|allow) (?:any )?(?:image|vision|multimodal)",
    r"(?:can(?:no|')t|cannot|unable to) (?:process|accept|handle|read) (?:any )?(?:image|vision|media)",
    r"(?:image|vision|multimodal)\w*[^.]{0,60}?(?:inputs?|contents?|attachments?|parts?|messages?)?"
    r"[^.]{0,20}?(?:is|are) not (?:supported|accepted|allowed)",
    r"(?:unsupported|invalid|unknown) (?:content|media)[ _]?type",
    r"unsupported content part",
    r"image_url[^.]{0,60}?(?:not supported|unsupported|invalid|not allowed)",
    r"(?:no|without) (?:vision|image|multimodal) (?:support|capabilit\w*|input)",
    r"not a (?:vision|multimodal) model",
    r"(?:modality|modalit\w+)[^.]{0,40}?(?:not supported|unsupported)",
)

# Bodies that explain WHY a route failed without saying anything about its eyes. A model that is
# missing, misnamed, out of catalogue, out of credit or out of context is a ROUTE problem, and
# reporting it as a capability verdict is the bug this list exists to prevent.
_NOT_A_CAPABILITY_VERDICT = (
    r"not found",
    r"not available",
    r"is not a chat model",
    r"image[- ]generation model",
    r"unsupported_model",
    r"not supported on this endpoint",
    r"(?:no|invalid|missing) (?:active )?(?:credentials|api[ _]?key)",
    r"authentication",
    r"unauthori[sz]ed",
    r"forbidden",
    r"insufficient (?:quota|credit\w*|balance|funds)",
    r"(?:rate|usage) limit",
    r"too (?:large|long|many tokens)",
    r"max_tokens",
    r"context (?:length|window)",
    r"does not (?:exist|match)",
)


def _rejects_images(status: int, detail: str) -> bool:
    """True when the endpoint is refusing IMAGE INPUT (a capability verdict), not failing otherwise.

    Both halves matter. The refusal must name the payload's modality, and the body must not be one
    of the route-level explanations that merely happen to contain the word "image" — an unavailable
    model, an image-generation model on the chat path, an embedding endpoint. Only an explicit
    modality refusal, at a status that can carry one, earns the "this model cannot see" verdict that
    pauses the user's watch.
    """
    text = " ".join((detail or "").lower().split())
    if not text:
        return False
    if any(re.search(pattern, text) for pattern in _NOT_A_CAPABILITY_VERDICT):
        return False
    if not any(re.search(pattern, text) for pattern in _IMAGE_REFUSAL_PATTERNS):
        return False
    return status in (400, 403, 404, 415, 422) or 500 > status >= 400



class _UpstreamError(RuntimeError):
    """An HTTP error from the model endpoint, with status code and body preserved.

    ``label`` names the route it came from (``provider/model``) and leads the message, so the
    text reads the way it always has while ``status`` stays a fact callers can act on — which is
    how the describe ladder tells "this route cannot serve" from "this route blipped".
    """

    def __init__(self, status: int, detail: str, label: str = ""):
        self.status = status
        self.detail = detail
        self.label = label
        super().__init__(f"{f'{label} ' if label else ''}HTTP {status}: {detail}")


def _affinity_headers(provider: str, base_url: str, session_id: str) -> dict[str, str]:
    """Hermes' own session-affinity headers (``x-opencode-session``, custom affinity headers).

    OpenCode Zen/Go rejects requests without it (HTTP 400 MissingSessionID), so a plugin that
    talks to the model directly must send exactly what the turn sends — reuse the core helper.
    """
    try:
        from agent.opencode_affinity import merge_session_affinity_headers

        kwargs: dict[str, Any] = {}
        merge_session_affinity_headers(kwargs, provider, base_url, session_id or None)
        return kwargs.get("extra_headers") or {}
    except Exception:
        return {}


def _client_user_agent() -> str:
    """The UA the live transport sends — some relays ban the default Python UA (Cloudflare 1010)."""
    try:
        import openai

        return f"OpenAI/Python {openai.__version__}"
    except Exception:
        return "HermesAgent/1.0"


def _post_chat(
    base_url: str,
    key: str,
    model: str,
    messages: list[Any],
    headers: dict[str, str],
    max_tokens: Optional[int] = None,
) -> str:
    """One chat completion, sent the way Hermes itself sends it.

    Uses the OpenAI SDK (same transport, TLS fingerprint, UA and affinity headers as a real turn)
    when available; a plain request with matching headers otherwise.
    """
    budget = int(max_tokens or VISION_MAX_TOKENS)
    try:
        from openai import OpenAI
    except Exception:
        OpenAI = None  # type: ignore[assignment]

    if OpenAI is not None:
        client = OpenAI(base_url=base_url, api_key=key or "unused", timeout=VISION_TIMEOUT_S, max_retries=0)
        try:
            resp = client.chat.completions.create(
                model=model, messages=messages, max_tokens=budget, extra_headers=headers or None
            )
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            if isinstance(status, int):
                body = ""
                try:
                    body = (exc.response.text or "")[:300]
                except Exception:
                    body = str(exc)[:300]
                raise _UpstreamError(status, body) from exc
            raise
        payload = resp.model_dump()
        if _budget_exhausted(payload) and budget < VISION_MAX_TOKENS:
            raise _TokenStarved(budget)
        return _message_text(payload)

    import urllib.error
    import urllib.request

    payload = {"model": model, "max_tokens": budget, "messages": messages}
    request_headers = {"Content-Type": "application/json", "User-Agent": _client_user_agent()}
    request_headers.update(headers or {})
    if key:
        request_headers["Authorization"] = f"Bearer {key}"
    request = urllib.request.Request(
        f"{base_url}/chat/completions", data=json.dumps(payload).encode("utf-8"), method="POST", headers=request_headers
    )
    try:
        with urllib.request.urlopen(request, timeout=VISION_TIMEOUT_S) as response:
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            detail = (exc.read().decode("utf-8", "replace") or "")[:300].strip()
        except Exception:
            detail = ""
        raise _UpstreamError(exc.code, detail or str(exc.reason)) from exc
    if _budget_exhausted(body) and budget < VISION_MAX_TOKENS:
        raise _TokenStarved(budget)
    return _message_text(body)


def _describe_with_model(png: bytes, route: dict[str, Any]) -> str:
    """One image-in/text-out call to the resolved model's own endpoint."""
    base_url = (route.get("base_url") or "").rstrip("/")
    if not base_url:
        raise RuntimeError(
            f"no endpoint known for provider {route.get('provider')!r} — tried the live session, "
            "Hermes' provider registry and providers.<name>.base_url in config"
        )
    _, key = _endpoint(_hermes_cfg(), route["provider"], str(route.get("session_id") or ""))
    label = f"{route.get('provider')}/{route.get('model')}"
    headers = _affinity_headers(
        str(route.get("provider") or ""), base_url, str(route.get("session_id") or "")
    )
    prompt = VISION_PROMPT
    if _video_link_focus():
        # A posted video link: the frame is the player's own rect — describe the video, not
        # the player chrome or anything else that happens to be on screen.
        prompt = VIDEO_LINK_VISION_PROMPT
    if _grab_waiting():
        # The watched window is minimized: this is its frozen last frame, and the description
        # should say so rather than implying the user is looking at a live screen.
        prompt = (
            f"{prompt}\n\nThe watched window is currently minimized, so this image is its last "
            "rendered frame, not a live view — say that it is minimized."
        )
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {
                    "type": "image_url",
                    "image_url": {
                        "url": "data:image/jpeg;base64,"
                        + _jpeg_b64(
                            png,
                            intake=_vision_intake(
                                str(route.get("provider") or ""),
                                str(route.get("model") or ""),
                                base_url,
                            ),
                        )
                    },
                },
            ],
        }
    ]

    last_exc: Optional[Exception] = None
    for attempt in range(max(1, VISION_ATTEMPTS)):
        try:
            text = _post_chat(
                base_url,
                key,
                str(route.get("model") or ""),
                messages,
                headers,
                # A first attempt with a modest cap still fits an ordinary model's answer; a
                # reasoning model that spends it all on its think block gets the full budget.
                max_tokens=None if attempt else min(400, VISION_MAX_TOKENS),
            )
            if text and _answer_without_seeing(text):
                # 200 OK, clean finish_reason, and the reply is an apology for not seeing the
                # frame: the model is text-only. This is the honest capability verdict, and it
                # must not be recorded as proof of vision.
                _remember_capability(
                    str(route.get("provider") or ""), str(route.get("model") or ""), False
                )
                raise _NeedsVisionModel(
                    route.get("provider", ""),
                    route.get("model", ""),
                    "the model answered without seeing the frame",
                )
            if text:
                _remember_capability(
                    str(route.get("provider") or ""), str(route.get("model") or ""), True
                )
                return text
            last_exc = RuntimeError(f"{label} returned no text")
        except _TokenStarved:
            last_exc = RuntimeError(
                f"{label} used its whole output budget on reasoning before answering"
            )
            continue  # next attempt uses the full VISION_MAX_TOKENS budget
        except _UpstreamError as exc:
            if _rejects_images(exc.status, exc.detail):
                _remember_capability(
                    str(route.get("provider") or ""), str(route.get("model") or ""), False
                )
                raise _NeedsVisionModel(
                    route.get("provider", ""),
                    route.get("model", ""),
                    f"the endpoint refused image input (HTTP {exc.status})",
                ) from exc
            last_exc = _UpstreamError(exc.status, exc.detail, label)  # status stays classifiable
        except Exception as exc:  # 504/429/5xx and network blips are worth one more try
            last_exc = exc
        if attempt + 1 < max(1, VISION_ATTEMPTS):
            time.sleep(1.5)
    raise last_exc if last_exc else RuntimeError(f"{label}: no response")


def _brief_error(exc: BaseException) -> str:
    """One clause naming a failure, trimmed — never an upstream body verbatim.

    A status is the actionable fact, so an HTTP failure is reported as just that rather than as a
    developer's error string; a route that could not be reached says so in words, because the
    exception class name means nothing to the person reading the pane.
    """
    if isinstance(exc, _UpstreamError):
        return f"HTTP {exc.status}"
    if type(exc).__name__ in _ROUTE_DEAD_ERRORS:
        return "it could not be reached"
    text = " ".join(str(exc).split())[:120]
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _route_key(route: dict[str, Any]) -> str:
    return f"{route.get('provider')}/{route.get('model')}@{route.get('base_url') or ''}"


def _route_is_dead(exc: BaseException) -> bool:
    """True when the failure says the ROUTE cannot serve images, not that it blipped."""
    if isinstance(exc, _NeedsVisionModel):
        return True
    if isinstance(exc, _UpstreamError):
        return exc.status in _ROUTE_DEAD_STATUSES
    return type(exc).__name__ in _ROUTE_DEAD_ERRORS


def _route_died(route: dict[str, Any], exc: BaseException) -> None:
    """Park a route that cannot serve, and say so once in the log."""
    key = _route_key(route)
    _ROUTE_DEAD[key] = (time.time(), exc)
    if key not in _ROUTE_WARNED:
        _ROUTE_WARNED.add(key)
        _append_log(
            {
                "ts": time.time(),
                "event": "describe_route_unavailable",
                "route": key,
                "source": route.get("source"),
                "reason": _brief_error(exc)[:300],
            }
        )


def _session_route(primary: dict[str, Any]) -> dict[str, Any]:
    """The active session model as a describe route — the rung under an unusable aux pick."""
    provider = str(primary.get("active_provider") or "")
    model = str(primary.get("active_model") or "")
    sid = str(primary.get("session_id") or "")
    return {
        "provider": provider,
        "model": model,
        "source": str(primary.get("active_source") or "session"),
        "active_provider": provider,
        "active_model": model,
        "active_source": str(primary.get("active_source") or "session"),
        "session_id": sid,
        "active_supports_vision": primary.get("active_supports_vision"),
        "supports_vision": primary.get("active_supports_vision"),
        "base_url": _endpoint(_hermes_cfg(), provider, sid)[0],
    }


def _describe_ladder() -> list[dict[str, Any]]:
    """The routes to try, best first: Hermes' vision pick, then the model it is running.

    1. the resolved route — the ``auxiliary.vision`` backend when Hermes has one configured
       (Hermes' own image route, even when the session model can see), otherwise the session
       model, otherwise the first vision-capable model of Hermes' fallback list;
    2. the session model underneath an aux pick: a pick whose key, endpoint or model id stops
       working must cost one call rather than the feature. With no pick configured there is no
       second rung — the session model IS the fallback, so there is nothing left to fall to.

    There is no third rung: the pane used to pin a model of its own, which only ever existed to
    outrank the session model. Vision is configured in Hermes' settings, and the fallback is the
    model Hermes itself is running.
    """
    primary = _route()
    routes = [primary]
    if primary.get("source") == "auxiliary" and primary.get("active_model"):
        routes.append(_session_route(primary))
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for route in routes:
        key = _route_key(route)
        if route.get("model") and key not in seen:
            seen.add(key)
            out.append(route)
    return out


def _vision_give_up(dead: list[tuple[dict[str, Any], BaseException]]) -> Exception:
    """The error when no rung could see: name the model that blocks the user, and the failed pick.

    A text-only model is the thing the user has to change, so it leads; the unavailable pick that
    forced the question goes in the reason clause, where it tells them which setting to fix.
    """
    blind = [(route, exc) for route, exc in dead if isinstance(exc, _NeedsVisionModel)]
    gone = [(route, exc) for route, exc in dead if route.get("source") == "auxiliary"]
    if not blind:
        return dead[-1][1] if dead else RuntimeError("no route could describe a frame")
    route, exc = blind[0]
    note = exc.raw
    if gone:
        pick, pick_exc = gone[0]
        note = (
            f"the configured auxiliary vision model {pick.get('provider')}/{pick.get('model')} "
            f"is unavailable ({_brief_error(pick_exc)})"
        )
    return _NeedsVisionModel(str(route.get("provider") or ""), str(route.get("model") or ""), note)


def _describe(png: bytes) -> str:
    """Describe a frame, walking the ladder until a route can see.

    A failing route never costs the frame while a rung exists under it: refused keys,
    permissions, models — an endpoint that is not answering — fall through **silently** and are
    parked for ``_ROUTE_COOLDOWN_S`` so later frames do not pay for them again; transient
    failures (429, 5xx, timeout) fall through without parking, because the pick may serve the
    very next frame. Parked routes are retried once the cooldown lapses, which is how a fixed
    pick recovers on its own. Only when nothing on the ladder can accept images does this raise,
    via :class:`_NeedsVisionModel`, naming what blocks the user and what to do about it.
    """
    global _LAST_DESCRIBER, _LAST_ROUTE
    routes = _describe_ladder()
    if not routes:
        raise RuntimeError("no model configured — set one in Hermes (model.default)")

    dead: list[tuple[dict[str, Any], BaseException]] = []
    for index, route in enumerate(routes):
        last = index == len(routes) - 1
        if route.get("supports_vision") is False:
            exc: Exception = _NeedsVisionModel(
                str(route.get("provider") or ""),
                str(route.get("model") or ""),
                "the model is listed as text-only for image input",
            )
            dead.append((route, exc))
            if last:
                break
            continue
        parked = _ROUTE_DEAD.get(_route_key(route))
        if not last and parked and (time.time() - parked[0]) < _ROUTE_COOLDOWN_S:
            dead.append((route, parked[1]))  # parked moments ago: skip the wire call
            continue
        try:
            text = _describe_with_model(png, route)
        except Exception as exc:  # noqa: BLE001 - classified here, re-raised otherwise
            if last:
                raise  # nothing underneath: keep the retry-then-report surface the user knows
            # A rung with a rung under it never costs the frame. A dead route is parked for the
            # cooldown so later frames skip it; a transient one (429/5xx/timeout) stays unparked
            # because it may serve the very next frame. Either way the session model describes.
            if _route_is_dead(exc):
                _route_died(route, exc)
            dead.append((route, exc))
            continue
        if not text:
            raise RuntimeError(f"{route.get('provider')}/{route.get('model')} returned no text")
        _LAST_DESCRIBER = f"{route.get('provider')}/{route.get('model')}"
        _LAST_ROUTE = route
        # First-hand evidence, which a catalog can never supply for a relay's alias.
        _remember_capability(str(route.get("provider") or ""), str(route.get("model") or ""), True)
        return text

    raise _vision_give_up(dead)

def _consume_stop_request() -> bool:
    """True once per outstanding stop request, consuming it.

    The request is a file because the half that raises it (``__init__.py``) lives in another
    process; see ``STOP_REQUEST_PATH``."""
    try:
        STOP_REQUEST_PATH.unlink()
    except FileNotFoundError:
        return False
    except OSError:  # pragma: no cover - a locked file just defers the stop to the next tick
        return False
    return True


def _write_text_atomic(path: Path, text: str) -> None:
    """Write a state file atomically, with a per-writer temp name.

    A fixed ``<name>.tmp`` is a collision: two writers (the engine thread plus a probe, a CLI call or
    a second start) both target it, one gets PermissionError and its tick dies. The temp name carries
    pid + a random suffix, so writers only ever contend on the final atomic swap.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        for attempt in range(6):  # Windows: a reader holding the target can briefly refuse the swap
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.005 * (attempt + 1))  # ~75ms of slack, then surface the failure
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _write_json(path: Path, data: dict[str, Any]) -> None:
    """Write JSON atomically — see ``_write_text_atomic`` for the collision story."""
    _write_text_atomic(path, json.dumps(data, indent=1))


def _append_log(entry: dict[str, Any]) -> None:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _LOG_LOCK:
        lines: list[str] = []
        if LOG_PATH.exists():
            try:
                lines = LOG_PATH.read_text(encoding="utf-8").splitlines()
            except OSError:
                lines = []
        lines.append(json.dumps(entry, ensure_ascii=False))
        LOG_PATH.write_text("\n".join(lines[-LOG_KEEP:]) + "\n", encoding="utf-8")


# ── Video windows kept out of the minimized state ───────────────────────────
# A MINIMIZED window serves only its frozen DWM thumbnail, so a video playing in it reads as
# a still/blur however long the watch runs. A window restored into the BACKGROUND (never
# activated, never in front) keeps painting live frames while any part of it is on screen.
# So a watched window that shows moving picture is restored into the background and LEFT
# restored; it is minimized again only when the watch leaves video — switching to a
# non-video source, or stopping. Every call is no-activate: foreground/focus never change.
_VIDEO_WINDOWS: dict[int, float] = {}  # window hwnd -> when its live frames last moved
_KEPT_BACKGROUND: set[int] = set()  # windows restored to the background to keep video alive
# Host windows (the Hermes window) restored into the background for a VIDEO LINK watch. They
# are never re-minimized on release: that would minimize the app out from under the user when
# the watch ends; they are simply left restored.
_LINK_HOSTS_KEPT: set[int] = set()


def _watch_window_hwnd(source: Optional[dict[str, Any]]) -> int:
    """The real window a window-control policy acts on for this source.

    A window source's own ``hwnd``, or the HOST window (the Hermes window) a video-link
    source's ROI lives inside (``host_hwnd``). Other kinds — and a link that resolved no
    host — have none.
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


def _release_kept_background(next_source: Optional[dict[str, Any]] = None) -> None:
    """Minimize again the windows restored into the background to keep a video playing.

    Called when the watch stops or starts on another source. A switch to another window whose
    video was seen before leaves the restored window alone; a switch to a non-video source (or
    a stop) minimizes it again with SW_SHOWMINNOACTIVE — never an activation.
    """
    if not _KEPT_BACKGROUND:
        return
    next_hwnd = _watch_window_hwnd(next_source)
    next_video = bool(next_hwnd and next_hwnd in _VIDEO_WINDOWS)
    for hwnd in list(_KEPT_BACKGROUND):
        if hwnd in _LINK_HOSTS_KEPT:
            # Restored for a video link: leave the host app restored (never minimize Hermes
            # under the user when the watch moves on or ends). The bookkeeping stays only while
            # the next watch is still on that host.
            if hwnd != next_hwnd:
                _KEPT_BACKGROUND.discard(hwnd)
                _LINK_HOSTS_KEPT.discard(hwnd)
                _append_log(
                    {"ts": time.time(), "event": "video_link_host_left_restored", "hwnd": hwnd}
                )
            continue
        if hwnd == next_hwnd or next_video:
            continue
        try:
            ok = bool(capture_minimize_window_in_background({"kind": "window", "hwnd": hwnd}))
        except Exception:
            ok = False
        _KEPT_BACKGROUND.discard(hwnd)
        _append_log(
            {"ts": time.time(), "event": "video_window_minimized_again", "hwnd": hwnd, "ok": ok}
        )


# ── Engine ────────────────────────────────────────────────────────────────
class _Engine:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._lifecycle = threading.RLock()  # serializes start()/stop(); reentrant for start→stop
        self._thread: Optional[threading.Thread] = None
        self._gen = 0  # increments on every start/stop: stale loops become no-ops
        self._stop = threading.Event()
        self._rt = threading.local()  # per-thread run context (stop event, gen, source)
        self.monitor: Optional[dict[str, Any]] = None
        self.interval_ms = DEFAULT_INTERVAL_MS
        self.threshold = DEFAULT_THRESHOLD
        self.count = 0
        self.skipped = 0
        self.last_description = ""
        self.last_at: Optional[float] = None
        self.last_seconds: Optional[float] = None
        self.last_error = ""
        self.needs_vision = False  # the active model cannot see images: the pane must prompt
        self.vision_error = ""
        self.source_failures = 0  # consecutive capture failures on the chosen source
        self.source_missing = False  # the chosen window is closed/gone
        self.waiting = ""  # chosen window is minimized/covered: frames resume by themselves
        self.grab_method = ""  # "screen" (on top) or "printwindow" (background)
        self.started_at: Optional[float] = None
        self.last_png: Optional[bytes] = None
        self.frame_seq = 0  # bumps whenever last_png is replaced: the /preview cache identity
        self._last_thumb: Optional[bytes] = None  # 64x64 fingerprint of the previous frame
        self.video = False  # the watched window is showing moving picture (video)
        self._video_probed = False  # a minimized source is probed once per watch for video
        self._published_at = 0.0  # when last_png was last refreshed
        self.heartbeat_at: Optional[float] = None  # refreshed every tick: see _publish

    # -- status -----------------------------------------------------------
    def status(self) -> dict[str, Any]:
        running = self._thread is not None and self._thread.is_alive()
        route = _route()
        # The pane names the model that describes frames, so it has to name the one that really
        # did: when the configured pick was unavailable the ladder served from another rung, and
        # crediting the pick would tell the user a model is reading their screen when it is not.
        vision_route = _LAST_ROUTE or route
        return {
            "running": running,
            "heartbeat_at": self.heartbeat_at,
            "monitor": self.monitor,
            "source": self.monitor,
            "source_kind": (self.monitor or {}).get("kind") or "monitor",
            "source_label": (self.monitor or {}).get("label"),
            "source_missing": bool(self.source_missing),
            "waiting": self.waiting or None,
            "grab_method": self.grab_method or None,
            "video": bool(self.video),
            "kept_background": sorted(_KEPT_BACKGROUND),
            "interval_ms": self.interval_ms,
            "threshold": self.threshold,
            "count": self.count,
            "skipped": self.skipped,
            "last_description": self.last_description,
            "last_at": self.last_at,
            "last_seconds": self.last_seconds,
            "describer": _LAST_DESCRIBER or None,
            "vision": {
                "provider": vision_route.get("provider"),
                "model": vision_route.get("model"),
                "source": vision_route.get("source"),
                "active_provider": route.get("active_provider"),
                "active_model": route.get("active_model"),
                "active_source": route.get("active_source"),
                "session_id": route.get("session_id"),
                "active_supports_vision": route.get("active_supports_vision"),
                "supports_vision": vision_route.get("supports_vision"),
                "needs_vision_model": bool(self.needs_vision),
                "detail": self.vision_error,
            },
            "started_at": self.started_at,
            "error": self.last_error,
            "recent": _recent(12),
            "log_path": str(LOG_PATH),
        }

    # -- lifecycle --------------------------------------------------------
    def start(
        self, source: dict[str, Any], interval_ms: int, threshold: float, session_id: str = ""
    ) -> dict[str, Any]:
        """Serialize against stop() — both mutate _stop, _gen and _thread."""
        with self._lifecycle:
            return self._start_impl(source, interval_ms, threshold, session_id)

    def _start_impl(
        self, source: dict[str, Any], interval_ms: int, threshold: float, session_id: str = ""
    ) -> dict[str, Any]:
        """Begin watching ``source`` — a display, an application window, or a camera.

        ``session_id`` is the live chat the pane is looking at: frames are described
        by THAT session's model, not by the profile default in ``config.yaml``.
        """
        # A snapshot session holding another camera would fight this watch over the
        # module's single _CAM_HANDLE; end it first (an open overlay reports the
        # session expired on its next frame). Backends without the feature: no-op.
        _snap_reset()
        self._stop_impl(release_kept=False)
        _release_kept_background(source)
        # A start is the user's newest intent, so it outranks a stop request left over from an
        # earlier unload. on_unload writes that file, and nothing clears it while no loop is
        # running to consume it — so an unload followed by a start (the plugin was reloaded, or
        # unloaded with no watch up) left a request that the FRESH loop honored on its first tick
        # and died with "stopped: the plugin was unloaded" seconds after the user pressed Start.
        # Discard it here: a request that arrives AFTER this line still stops the watch, which is
        # the case it exists for.
        if _consume_stop_request():
            _append_log({"ts": time.time(), "event": "stale_stop_request_dropped"})
        _drop_legacy_pin()  # a pin file from an older version is dead weight: routing has no pin
        _WATCH_SESSION["id"] = str(session_id or "")
        route = _route()
        _append_log(
            {
                "ts": time.time(),
                "event": "watch_start",
                "source": source.get("id"),
                "source_kind": source.get("kind"),
                "session_id": route.get("session_id"),
                "provider": route.get("provider"),
                "model": route.get("model"),
                "model_source": route.get("source"),
                "active_source": route.get("active_source"),
            }
        )
        self._stop = threading.Event()
        with self._lock:
            self._gen += 1
            gen = self._gen
            stop_event = threading.Event()
            self._stop = stop_event
            self.monitor = source
            requested = int(interval_ms)
            # A watch always checks on a rhythm: manual was retired with the always-present
            # composer snapshot tools, so anything under the floor becomes the floor.
            self.interval_ms = max(500, min(600_000, requested))
            self.threshold = min(100.0, max(0.0, float(threshold)))
            self.count = 0
            self.skipped = 0
            self.last_error = ""
            self.last_description = ""
            self.last_at = None
            self.last_seconds = None
            self.last_png = None
            self.frame_seq = 0
            self._last_thumb = None
            self.video = False
            self._video_probed = False
            self._published_at = 0.0
            self.needs_vision = False
            self.vision_error = ""
            self.source_failures = 0
            self.source_missing = False
            self.grab_method = ""
            self.started_at = time.time()
        _reset_trigger_edge()
        self._thread = threading.Thread(
            target=self._run_guarded,
            args=(stop_event, gen, source),
            name="peripheral-vision",
            daemon=True,
        )
        self._thread.start()
        _write_json(STATUS_PATH, {**self.status(), "v": 1})
        return self.status()

    def stop(self) -> dict[str, Any]:
        with self._lifecycle:
            return self._stop_impl()

    def _stop_impl(self, release_kept: bool = True) -> dict[str, Any]:
        with self._lock:
            self._gen += 1  # invalidate any in-flight loop, even if the join below times out
            self._stop.set()
        # Let the device go before joining: the running read fails fast, the LED goes off promptly,
        # and the join is not left waiting on a native call that can take seconds.
        release_camera()  # a watched camera must not keep its LED on
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2)
        self._thread = None
        self.started_at = None
        release_camera()  # in case the loop re-opened it between the release and the join
        if release_kept:
            _release_kept_background(None)
        _write_json(STATUS_PATH, {**self.status(), "v": 1})
        return self.status()

    def set_interval(self, interval_ms: int) -> int:
        """Apply a rhythm to a running loop; the route persists it.

        The loop re-reads ``interval_ms`` every iteration, so a pick lands within one tick —
        no restart of anything, and harmless when this is called while stopped. The floor is
        500 ms: there is no manual mode to switch into.
        """
        requested = int(interval_ms)
        with self._lock:
            self.interval_ms = max(500, min(600_000, requested))
        self._publish()
        return self.interval_ms

    # -- run context ------------------------------------------------------
    def _run_stop(self) -> threading.Event:
        stop = getattr(self._rt, "stop", None)
        return stop if isinstance(stop, threading.Event) else self._stop

    def _run_gen(self) -> int:
        gen = getattr(self._rt, "gen", None)
        return self._gen if gen is None else int(gen)

    def _run_source(self) -> dict[str, Any]:
        source = getattr(self._rt, "source", None)
        return source if isinstance(source, dict) else (self.monitor or {})

    # -- video windows ----------------------------------------------------
    def _note_video(self, source: dict[str, Any], similarity: Optional[float]) -> None:
        """Live frames that move between ticks mean video: remember this window as video."""
        hwnd = _watch_window_hwnd(source)
        is_link = str(source.get("id") or "").startswith("video-link")
        if (not hwnd or source.get("kind") != "window") and not is_link:
            return
        if similarity is None:
            return
        if similarity >= _MOTION_SIMILARITY:
            return
        first = not self.video
        self.video = True
        if hwnd:
            _VIDEO_WINDOWS[hwnd] = time.time()
        if first:
            _append_log(
                {
                    "ts": time.time(),
                    "event": "video_window_detected",
                    "hwnd": hwnd,
                    "source": source.get("label"),
                    "similarity": round(float(similarity), 1),
                }
            )

    def _probe_minimized_source(self, source: dict[str, Any]) -> None:
        """First tick: is a MINIMIZED watched window playing video?

        A minimized window serves only its frozen last frame, so the loop cannot tell a playing
        video from a static page. Restore it into the background for a moment (no activation)
        and compare two live frames ~0.5 s apart: moving frames = video, and it then STAYS
        restored in the background for as long as it is the watched source; a still page is
        minimized again right away.
        """
        if self._video_probed or self.video:
            return
        hwnd = _watch_window_hwnd(source)
        if not hwnd or (source.get("kind") != "window" and not source.get("video_link")):
            return
        self._video_probed = True
        restored = False
        try:
            if not capture_window_iconic(hwnd):
                return
            restored = bool(capture_keep_window_in_background(source))
            if not restored:
                return
            # A just-restored window needs a beat before its first live frames composite; grab
            # one settle frame, then compare across a longer window (a video's low-motion
            # stretches and the restore animation both read as "still" too early).
            time.sleep(0.6)
            settle = _grab(source)
            best = 100.0
            for _ in range(3):
                time.sleep(0.55)
                current = _grab(source)
                best = min(
                    best,
                    _similarity_bytes(
                        _thumb_bytes(_fast_small(settle)), _thumb_bytes(_fast_small(current))
                    ),
                )
                settle = current
                if best < _MOTION_SIMILARITY:
                    break
            similarity = best
            if similarity < _MOTION_SIMILARITY:
                self.video = True
                _VIDEO_WINDOWS[hwnd] = time.time()
                _KEPT_BACKGROUND.add(hwnd)
                if source.get("video_link"):
                    _LINK_HOSTS_KEPT.add(hwnd)
                _append_log(
                    {
                        "ts": time.time(),
                        "event": "video_window_detected",
                        "hwnd": hwnd,
                        "source": source.get("label"),
                        "similarity": round(float(similarity), 1),
                        "minimized_at_start": True,
                    }
                )
                return
            capture_minimize_window_in_background(source)
            restored = False
            _append_log(
                {
                    "ts": time.time(),
                    "event": "minimized_window_not_video",
                    "hwnd": hwnd,
                    "similarity": round(float(similarity), 1),
                }
            )
        except Exception:
            if restored:
                try:
                    capture_minimize_window_in_background(source)
                except Exception:
                    pass

    def _keep_video_in_background(self, source: dict[str, Any]) -> None:
        """A watched VIDEO window got minimized: restore it into the BACKGROUND, and leave it.

        Restored without activation and placed directly behind the foreground window, so it
        keeps painting live frames while it is at least partly on screen. It is minimized again
        only when the watch leaves it for a non-video source or stops (_release_kept_background).
        """
        hwnd = _watch_window_hwnd(source)
        if not self.video or not hwnd or (source.get("kind") != "window" and not source.get("video_link")):
            return
        if not capture_window_iconic(hwnd):
            _KEPT_BACKGROUND.add(hwnd)  # already restored; keep the bookkeeping current
            return
        try:
            restored = bool(capture_keep_window_in_background(source))
        except Exception:
            restored = False
        if not restored:
            return
        again = hwnd in _KEPT_BACKGROUND
        _KEPT_BACKGROUND.add(hwnd)
        if source.get("video_link"):
            _LINK_HOSTS_KEPT.add(hwnd)
        _VIDEO_WINDOWS[hwnd] = time.time()
        _append_log(
            {
                "ts": time.time(),
                "event": "video_window_kept_background",
                "hwnd": hwnd,
                "source": source.get("label"),
                "again": again,  # True: the user minimized it and the policy restored it again
            }
        )

    # -- loop -------------------------------------------------------------
    def _run(self) -> None:
        stop_event = self._run_stop()
        gen = self._run_gen()
        source = self._run_source()

        def stale() -> bool:
            return stop_event.is_set() or gen != self._gen

        while not stale():
            if _consume_stop_request():
                # The plugin can be unloaded in the OTHER process (its agent half), which
                # cannot reach this engine and cannot stop it directly. Honoring the request
                # here is what actually ends the watch and releases the camera.
                self.last_error = "stopped: the plugin was unloaded"
                _append_log({"ts": time.time(), "event": "stop_requested"})
                stop_event.set()
                break
            started = time.time()
            try:
                try:
                    if str(source.get("id") or "").startswith("video-link"):
                        # The pane re-posts the iframe's rect when the Hermes window moves or
                        # resizes; the loop picks the newest rect up on the very next tick.
                        fresh = self.monitor or {}
                        if str(fresh.get("id") or "") == str(source.get("id") or ""):
                            source = fresh
                    self._probe_minimized_source(source)
                    self._keep_video_in_background(source)
                    img = _grab(source)
                except _SourceMinimized as exc:  # waiting on you, not failing: keep the watch alive
                    if stale():
                        break
                    self.waiting = str(exc)[:300]
                    self.last_error = self.waiting
                    self.source_failures = 0
                    self._publish()
                    self._sleep(started, stop_event)
                    continue
                except Exception as exc:  # the source itself: report, retry, never substitute
                    if stale():
                        break
                    self._on_source_failure(exc, stop_event)
                    if stop_event.is_set() or stale():
                        break
                    self._publish()
                    self._sleep(started, stop_event)
                    continue
                if stale():
                    break
                self.source_failures = 0
                self.source_missing = False
                self.waiting = _grab_waiting()  # e.g. "minimized — showing its last frame"
                self.grab_method = _grab_method() or self.grab_method
                # Diff on a 64x64 fingerprint of a cheap box-reduced copy. The intake-grade resize
                # plus PNG encode below costs ~100 ms and most ticks change nothing, so they are paid
                # only when a frame actually moves — or when the preview copy has gone stale.
                thumb = _thumb_bytes(_fast_small(img))
                if stale():
                    break
                previous_thumb = self._last_thumb
                self._last_thumb = thumb
                similarity = (
                    _similarity_bytes(previous_thumb, thumb) if previous_thumb is not None else None
                )
                unchanged = similarity is not None and similarity >= self.threshold
                if _grab_method() != "thumbnail":  # a frozen DWM frame says nothing about motion
                    self._note_video(source, similarity)
                stale_preview = (
                    self.last_png is None
                    or (time.time() - self._published_at) >= PREVIEW_MAX_AGE_S
                )
                if unchanged and not stale_preview:
                    self.skipped += 1
                    self._publish()
                    self._sleep(started, stop_event)
                    continue
                png = _png_bytes(_publish_copy(img, _watch_intake()))
                if stale():
                    break
                self.last_png = png
                self.frame_seq += 1
                self._published_at = time.time()
                if unchanged:  # preview refresh only: nothing new to describe
                    self._publish()
                    self._sleep(started, stop_event)
                    continue
                _GRAB_STATE.video_link = bool(
                    source.get("video_link")
                    or str(source.get("id") or "").startswith("video-link")
                )
                try:
                    description = _describe(png)
                finally:
                    _GRAB_STATE.video_link = False
                if stale():
                    break
                self.count += 1
                self.last_description = description
                self.last_at = time.time()
                # Watch trigger: evaluate the armed condition against this fresh description.
                # Edge-triggered — fires once on false->true, rearms when it goes false.
                try:
                    tstate = _trigger_state()
                    if tstate.get("armed") and tstate.get("condition"):
                        verdict = _trigger_matches(description, tstate["condition"])
                        fired = bool(tstate.get("fired"))
                        last = bool(tstate.get("last_verdict"))
                        if verdict and not last:
                            # false->true: fire once.
                            fired, last = True, True
                        elif not verdict:
                            # went false: re-arm so the next true edge fires again.
                            fired, last = False, False
                        elif verdict and last:
                            # stayed true: already fired, nothing changed.
                            pass
                        if fired != bool(tstate.get("fired")) or last != bool(tstate.get("last_verdict")):
                            _save_trigger(tstate["condition"], True, fired, last)
                except Exception:
                    pass
                self.last_seconds = round(self.last_at - started, 1)
                self.last_error = ""
                self.needs_vision = False
                self.vision_error = ""
                _append_log(
                    {
                        "ts": self.last_at,
                        "iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(self.last_at)),
                        "source": source.get("label"),
                        "seconds": self.last_seconds,
                        "describer": _LAST_DESCRIBER or None,
                        "description": description,
                    }
                )
            except _NeedsVisionModel as exc:  # capability, not a transient failure: prompt
                if stale():
                    break
                self.needs_vision = True
                self.vision_error = str(exc)[:400]
                self.last_error = str(exc)[:400]
            except Exception as exc:  # keep the loop alive, surface the reason
                if stale():
                    break
                self.needs_vision = False
                self.vision_error = ""
                self.last_error = f"{type(exc).__name__}: {exc}"[:400]
            self._publish()
            self._sleep(started, stop_event)

        # The loop is over — stop event, unload request, or repeated capture failure. Releasing the
        # source and publishing the TERMINAL state belongs to _run_guarded, which does it on every
        # exit path, including one this loop cannot catch.

    def _run_guarded(
        self,
        stop_event: Optional[threading.Event] = None,
        gen: Optional[int] = None,
        source: Optional[dict[str, Any]] = None,
    ) -> None:
        """Run the loop, and publish the terminal state however it ends — including a crash.

        Each run carries its own stop event and generation, so a slow loop from a previous
        start/stop pair can never see a fresh unset event after the engine restarted, keep
        running, or close the camera / overwrite status owned by the new run. That race was
        real: `stop()` joins for only 2 s, so a thread stuck in a native camera read or a slow
        describe outlived the join and resumed under the new event. The stale generation exits
        at the next checkpoint and cleanly bows out (no release, no terminal write, no publish).
        """
        stop_event = self._stop if stop_event is None else stop_event
        gen = self._gen if gen is None else gen
        source = self.monitor if source is None else source
        self._rt.stop = stop_event
        self._rt.gen = gen
        self._rt.source = source
        try:
            self._run()
        except BaseException as exc:  # incl. SystemExit: the file must not outlive the loop
            if gen != self._gen:
                return
            self.last_error = f"{type(exc).__name__}: {exc}"[:400]
            import traceback  # noqa: PLC0415 - only needed on the crash path

            _append_log(
                {
                    "ts": time.time(),
                    "event": "loop_crashed",
                    "error": self.last_error,
                    "trace": traceback.format_exc()[:800],
                }
            )
        finally:
            if gen == self._gen:
                try:
                    release_camera()
                except Exception:  # best-effort: releasing must never eat the terminal write
                    pass
                self.heartbeat_at = time.time()
                _write_json(STATUS_PATH, {**self.status(), "running": False, "v": 1})

    def _on_source_failure(
        self, exc: Exception, stop_event: Optional[threading.Event] = None
    ) -> None:
        """A capture failed. Retry a few times, then stop with the reason (no substitution)."""
        self.source_failures += 1
        self.source_missing = isinstance(exc, _SourceGone)
        detail = f"{type(exc).__name__}: {exc}"[:380]
        if self.source_failures >= SOURCE_FAILURE_LIMIT:
            self.last_error = (
                f"stopped after {self.source_failures} failed captures — {detail}"
            )[:400]
            (stop_event if stop_event is not None else self._stop).set()
        else:
            self.last_error = detail

    def _sleep(self, started: float, stop_event: Optional[threading.Event] = None) -> None:
        elapsed = (time.time() - started) * 1000
        stop = stop_event if stop_event is not None else self._run_stop()
        stop.wait(max(0.1, (self.interval_ms - elapsed) / 1000.0))

    def _publish(self) -> None:
        # Every tick refreshes the heartbeat, including ticks that describe nothing (unchanged
        # frame, failing source, minimized window). Liveness is the one thing this file must never
        # lie about — see reconcile_stale_status() and STATUS_HEARTBEAT_MAX_AGE_S. A loop that has
        # been superseded (old generation) publishes nothing.
        if self._run_gen() != self._gen:
            return
        self.heartbeat_at = time.time()
        _write_json(STATUS_PATH, {**self.status(), "v": 1})


def _recent(limit: int = 12) -> list[dict[str, Any]]:
    with _LOG_LOCK:
        try:
            raw = LOG_PATH.read_text(encoding="utf-8").splitlines()[-limit:]
        except OSError:
            return []
    out: list[dict[str, Any]] = []
    for line in raw:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return list(reversed(out))


ENGINE = _Engine()


# ── Manual snapshots ─────────────────────────────────────────────────────
# The composer's two snapshot buttons: one hands a camera feed to a drag-crop overlay,
# the other any display/window. A camera session keeps live frames coming; a
# display/window session captures once at full resolution and crops THAT still
# (WYSIWYG). /snap saves the crop as a PNG AND returns it base64, and the buttons stage
# it into the chat input through the app's own paste route — the whole feature is
# plugin-side (no desktop change, no clipboard takeover).
SNAP_TTL_S = 120.0  # an idle session this long is gone (its camera must not stay held)
# The overlay's feed: the crop dialog renders up to ~1500 CSS px wide, so a 4K screen's feed is
# sized to it and never upscaled on the user's display; the SNAP itself stays full resolution.
SNAP_PREVIEW_WIDTH = 1920
# A camera's live feed is a preview, not the capture: /snap crops a fresh full-resolution frame
# (or the still), so the overlay feed can be lighter than a display's 1920 still. 1280 keeps
# the dialog sharp at its max width while cutting each poll's JPEG + base64 JSON roughly in
# half — fewer bytes and fewer pixels to encode per 500 ms beat is what makes the webcam view
# feel steady rather than stuttery.
SNAP_CAMERA_PREVIEW_WIDTH = 1280
# A grab that overruns this is stuck (a window that stopped pumping its queue); answer the pane
# instead of holding its request open. The still-crop path never grabs, so it is unaffected.
SNAP_GRAB_TIMEOUT_S = 25.0
SNAP_DIR = STATE_DIR / "snaps"
# Snapshots are the only thing this plugin writes that a user can pile up: one PNG per
# crop, megabytes each at 4K, and a session of retakes writes one per retake. Retention
# is deliberately blunt — the crop just written and the one before it, so the previous
# crop is still on disk to drag back in, but no run can grow the folder without limit.
# The pane stages a crop from the response's own bytes, never from this folder, so
# pruning can never take away the image the user is looking at.
SNAP_KEEP = 2

_SNAP: dict[str, Any] = {
    "id": "",
    "source": None,
    "at": 0.0,
    "opened_camera": False,
    "frames": 0,
    "still": None,  # a display/window session's full-resolution capture — the crop base
    "still_payload": None,  # its encoded wire form, replayed on every overlay poll
    "non_live_still": False,  # the still came from a minimized/failed grab — upgrade when live
}


def _snap_reset(release: bool = True) -> None:
    """End any live snapshot session; release the camera only when IT opened the device.

    The shared _CAM_HANDLE may belong to the watch (same camera — reads serialize
    under _CAM_LOCK); releasing that would blind the watch mid-frame, so the release
    is conditional on this session having opened the device itself.
    """
    held = bool(_SNAP.get("opened_camera"))
    _SNAP.update(
        {
            "id": "",
            "source": None,
            "at": 0.0,
            "opened_camera": False,
            "frames": 0,
            "still": None,
            "still_payload": None,
            "non_live_still": False,
        }
    )
    if release and held:
        release_camera()


def _reap_snap_if_stale() -> None:
    """Stop holding a camera for a pane that went away (its /snap/stop never came).

    Woken by the pane/chip poll: a killed overlay leaves no other trace, and an
    unreleased camera means the LED stays on. Runs on a thread.
    """
    if _SNAP.get("id") and (time.time() - float(_SNAP.get("at") or 0)) > SNAP_TTL_S + 15:
        _snap_reset()


def _snap_camera_busy_reason(source: dict[str, Any], action: str = "snapshot from") -> str:
    """Why this camera may not be opened right now ('' = allowed).

    There is ONE _CAM_HANDLE: while the watch holds a DIFFERENT camera, opening this
    one would swap the handle back and forth every frame (each swap is a device reset).
    Sharing the SAME camera is safe — every read is inside _CAM_LOCK.
    """
    thread = getattr(ENGINE, "_thread", None)
    if thread is None or not thread.is_alive():
        return ""
    watched = ENGINE.monitor or {}
    if watched.get("kind") != "camera":
        return ""
    if int(watched.get("index") or 0) == int(source.get("index") or 0):
        return ""
    return (
        f"camera {source.get('index')} cannot be opened while camera {watched.get('index')} "
        f"is being watched — {action} the watched camera, or stop the watch"
    )


def _snap_source_summary(source: dict[str, Any]) -> dict[str, Any]:
    """The bits of a source the pane's overlay needs (label for the dialog title)."""
    return {
        "id": source.get("id"),
        "label": source.get("label"),
        "kind": source.get("kind"),
        "width": source.get("width"),
        "height": source.get("height"),
    }


def _snap_kind(source: dict[str, Any]) -> str:
    """A source's kind, with the same fallbacks _grab uses for sources that predate ``kind``."""
    return source.get("kind") or ("window" if source.get("hwnd") else "monitor")


def _snap_payload_for(img: Any, still: bool = False, width: int = SNAP_PREVIEW_WIDTH) -> dict[str, Any]:
    """The wire form of one overlay frame: a JPEG preview of ``img`` (``width`` = long-edge cap)."""
    shot, out_w, out_h = _wire_jpeg(img, width)
    payload = {
        "ok": True,
        "width": out_w,
        "height": out_h,
        "method": _grab_method() or None,
        "waiting": _grab_waiting() or None,
        "data_url": "data:image/jpeg;base64," + base64.b64encode(shot).decode("ascii"),
    }
    if still:
        payload["still"] = True
        payload["captured_at"] = time.time()
    return payload


def _snap_still_payload() -> dict[str, Any]:
    """The stored still's wire form, encoded once and replayed on every poll."""
    payload = _SNAP.get("still_payload")
    if not isinstance(payload, dict):
        payload = _snap_payload_for(_SNAP.get("still"), still=True)
        _SNAP["still_payload"] = payload
    return payload


def _is_cloaked(hwnd: int) -> bool:
    """UWP/ghost windows that exist but render nothing."""
    try:
        import ctypes
        value = ctypes.c_int(0)
        ok = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            ctypes.c_void_p(hwnd), ctypes.c_uint(14), ctypes.byref(value), ctypes.sizeof(value)
        )  # DWMWA_CLOAKED
        return bool(ok == 0 and value.value)
    except Exception:
        return False


def _thumb_capture(source: dict[str, Any]):
    """Facade seam for tests: capture a thumbnail frame (worker thread only)."""
    # Tests monkeypatch api._thumb_capture(source)-> PIL image.
    # Production uses the backend's thumbnail capture for minimized windows.
    return capture_grab_window_thumbnail(int(source.get("hwnd") or 0))


def _grab_window_thumbnail(source: dict[str, Any]):
    """Capture a window thumbnail on its dedicated worker thread.

    Tests assert the worker owns the capture (thread name prefix "pv-thumb").
    """
    # Grab state for the caller's thread-local (tests assert this).
    _GRAB_STATE.method = "thumbnail"

    result: list[Any] = [None]
    exc: list[BaseException] = []

    def _worker() -> None:
        try:
            # Make the TLS visible to the capture implementation.
            _GRAB_STATE.method = "thumbnail"
            result[0] = _thumb_capture(source)
        except BaseException as e:  # pragma: no cover
            exc.append(e)

    t = threading.Thread(target=_worker, name="pv-thumb-worker", daemon=True)
    t.start()
    t.join()

    if exc:
        raise exc[0]
    return result[0]


def _window_rect(hwnd: int):
    """DWM frame bounds when available, else the window rect.

    Backend seam expects a source dict for get_window_rect.
    (Tests stub api._window_rect directly.)
    """
    return capture_get_window_rect({"kind": "window", "hwnd": int(hwnd)})


def _window_exe(pid: int) -> str:
    """Executable name of a window's process."""
    return capture_window_exe(int(pid))


def _restored_rect(hwnd: int):
    """The rectangle a minimized window restores to."""
    be = _get_capture_backend()
    fn = getattr(be, "_restored_rect", None)
    if fn is not None:
        return fn(int(hwnd))
    return None


def _window_iconic(hwnd: int) -> bool:
    """Is this window minimized right now? (its own seam — tests stub it, no Win32 in CI)"""
    return capture_window_iconic(int(hwnd))


def _window_rested(hwnd: int) -> bool:
    """True once a window's DWM frame bounds stop changing (a restore animation has settled).

    Restoring a window runs a system animation, and a maximized one grows top-down in full-width
    bands: a capture taken then is sized from the partial bounds, so it comes back as a clipped
    top band of the window. Two reads a beat apart tell a settling window from a settled one.
    """
    first = _window_rect(int(hwnd))
    if not first:
        return True  # unknown geometry: let the post-grab size check decide
    if len(first) == 2:
        # Some tests/backends stub _window_rect with a legacy (x1, y1) tuple.
        return True
    time.sleep(0.12)
    second = _window_rect(int(hwnd))
    return second == first


def _snap_maybe_upgrade_still() -> None:
    """Re-capture a still that came from a minimized (or failing) window once it is live again.

    The overlay can sit open on a minimized window showing its DWM last frame; restoring the
    window would otherwise leave that frozen frame on screen until a manual Retake. The first
    poll after a restore can land mid-animation, so the window must be rested and the capture
    must match its live frame bounds — otherwise the DWM frame keeps replaying and this retries
    on the next poll. Best-effort: any failure keeps the still this session already has.
    """
    src = _SNAP.get("source") or {}
    if not _SNAP.get("non_live_still") or _snap_kind(src) != "window":
        return
    hwnd = int(src.get("hwnd") or 0)
    if hwnd and _window_iconic(hwnd):
        return  # still minimized — the DWM frame is the honest frame
    if hwnd and not _window_rested(hwnd):
        return  # mid restore animation; a capture now would freeze a clipped band
    fresh = _window_rect(int(hwnd)) if hwnd else None
    if fresh:
        # the source dict still carries the placement rect from snap time; a window restored to
        # a different geometry (maximized, resized, moved) must be grabbed where it IS now
        src = {
            **src,
            "x": fresh[0],
            "y": fresh[1],
            "width": max(1, fresh[2] - fresh[0]),
            "height": max(1, fresh[3] - fresh[1]),
        }
    try:
        img = _grab({**src, "still": True})
    except Exception:
        return  # keep replaying what we have; Retake is still there
    if fresh:
        want_w, want_h = fresh[2] - fresh[0], fresh[3] - fresh[1]
        got_w, got_h = img.size
        if want_w > 0 and want_h > 0 and (
            abs(got_w - want_w) > 0.08 * want_w or abs(got_h - want_h) > 0.08 * want_h
        ):
            return  # the window moved during the grab; keep the DWM frame, retry next poll
    _SNAP["still"] = img
    _SNAP["still_payload"] = None  # next _snap_still_payload re-encodes from the sharper still
    _SNAP["non_live_still"] = False


def _snap_frame_payload() -> dict[str, Any]:
    """One frame of the active session for the crop overlay (thread caller).

    A camera keeps a LIVE feed — every poll is a fresh frame, because timing the shot is
    the point. A display or window captures ONCE at full resolution and hands the SAME
    still back on every poll: the crop base is exactly the image the selection was drawn
    on, never a fresh grab that drifted from it. A still that started non-live (a minimized
    window's DWM frame) upgrades itself once that window is restored — see
    _snap_maybe_upgrade_still.
    """
    if not _SNAP.get("id"):
        return {"ok": False, "error": "no snapshot session — reopen the snapshot"}
    source = _SNAP.get("source") or {}
    _SNAP["at"] = time.time()  # the idle TTL counts from the last frame the pane asked for
    kind = _snap_kind(source)
    if kind != "camera" and _SNAP.get("still") is not None:
        _snap_maybe_upgrade_still()  # a restored window sharpens the feed without a Retake
        return _snap_still_payload()  # already captured: same bytes, no device work
    had_camera = capture_camera_open()
    note = ""
    try:
        # When the snapshot session itself opens the camera, ask the backend for its fast
        # live-preview mode (capture_windows._configure_camera_preview): full-HD MJPG at
        # ~30 fps instead of the watch's 2304x1536 still mode at ~1.7 fps, so the overlay's
        # 500 ms polls get fresh frames. A camera another holder already opened (the watch)
        # keeps its own mode — its feed is not renegotiated under a running watch.
        preview = kind == "camera" and not had_camera
        shot = dict(source)
        if preview:
            shot["snap_preview"] = True  # camera only: the fast live-preview mode
        if kind != "camera":
            shot["still"] = True  # on-demand still: reveal a covered window for its live frame
        img = _grab(shot)
    except (_SourceGone, _SourceMinimized) as exc:  # waiting states, not failures
        entry = _recall_frame(source)
        if entry is None:
            return {"ok": False, "error": str(exc)[:300], "waiting": True}
        img, note = entry["img"], _fallback_note(source, entry, str(exc))
    except Exception as exc:  # the pane shows the reason verbatim
        entry = _recall_frame(source)
        if entry is None:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
        img, note = entry["img"], _fallback_note(source, entry, f"{type(exc).__name__}: {exc}")
    if source.get("kind") == "camera" and not had_camera and capture_camera_open():
        _SNAP["opened_camera"] = True  # this session opened the device: it must release it
    _SNAP["frames"] = int(_SNAP.get("frames") or 0) + 1
    if kind != "camera":
        # The display/window still IS the session's frame: full resolution, kept for the crop.
        _SNAP["still"] = img
        _SNAP["non_live_still"] = bool(note) or _grab_method() == "thumbnail"
        payload = _snap_payload_for(img, still=True)
        if note:
            payload["waiting"] = note
            payload["last_frame"] = True
        _SNAP["still_payload"] = payload
        return payload
    payload = _snap_payload_for(img, still=False, width=SNAP_CAMERA_PREVIEW_WIDTH)
    if note:
        payload["waiting"] = note
        payload["last_frame"] = True
    return payload


def _crop_normalized(img: Any, rect: Any) -> Any:
    """Crop ``img`` by the pane's selection — {x,y,w,h} as fractions of the frame.

    Anything unusable (missing rect, degenerate size) crops nothing: the whole frame
    is the sane default, never a crash.
    """
    if not isinstance(rect, dict):
        return img
    width, height = img.size[:2]
    if not width or not height:
        return img
    try:
        x = min(max(0.0, float(rect.get("x"))), 1.0)
        y = min(max(0.0, float(rect.get("y"))), 1.0)
        w = min(max(0.0, float(rect.get("w"))), 1.0)
        h = min(max(0.0, float(rect.get("h"))), 1.0)
    except (TypeError, ValueError):
        return img
    if w < 0.005 or h < 0.005:
        return img
    left = min(int(round(x * width)), width - 1)
    top = min(int(round(y * height)), height - 1)
    right = max(left + 1, min(int(round((x + w) * width)), width))
    bottom = max(top + 1, min(int(round((y + h) * height)), height))
    return img.crop((left, top, right, bottom))


def _prune_snaps(keep: int = SNAP_KEEP) -> None:
    """Leave only the newest ``keep`` snapshots in SNAP_DIR, and no half-written temp.

    Runs on the snapshot thread right after a save. The name carries the timestamp (the
    four hex chars only break a same-second tie), so a name sort is newest-last and
    ``[:-keep]`` is exactly the superseded crops. A ``.tmp`` is a write that died between
    its bytes and the replace — never a snapshot, always swept. Deleting is best-effort:
    a stale file another process still holds open must not fail the save just asked for.
    """
    try:
        saved = sorted(p for p in SNAP_DIR.glob("snap-*") if not p.name.endswith(".tmp"))
        stale = list(SNAP_DIR.glob("snap-*.tmp"))
    except OSError:
        return
    stale += saved[:-keep] if keep > 0 else saved
    for path in stale:
        try:
            path.unlink()
        except OSError:
            pass


def _snap_save(rect: Any) -> dict[str, Any]:
    """The session's capture, cropped by ``rect``, saved as PNG (thread caller).

    A camera hands out a fresh live frame (a camera this snapshot session opened is in its
    full-HD preview mode — see capture_windows._configure_camera_preview; a camera a watch
    already holds keeps the watch's own mode). A display or
    window crops the session's stored still — the exact full-resolution image the overlay
    showed — so the saved crop can never point at pixels the user never saw. The base64
    twin rides back to the pane so it can stage the image into the chat input; the file on
    disk is the same pixels, there for dragging in or keeping. SNAP_DIR keeps only this
    crop and the previous one (see ``_prune_snaps``), so the response's bytes — not a
    returning visit to the folder — are what the pane hands to the chat.
    """
    source = _SNAP.get("source") or {}
    img = _SNAP.get("still") if _snap_kind(source) != "camera" else None
    stale = False
    if img is None:
        try:
            img = _grab({**source, "still": True})
        except Exception:  # a live frame that fails falls back to the source's last capture
            entry = _recall_frame(source)
            if entry is None:
                raise
            img = entry["img"]
            stale = True
    img = _crop_normalized(img, rect)
    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    name = f"snap-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}.png"
    path = SNAP_DIR / name
    data = _png_bytes(img)
    tmp = path.with_name(f"{name}.{os.getpid()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)
    _prune_snaps()  # keep this crop and the one before it; nothing accumulates here
    result = {
        "ok": True,
        "name": name,
        "path": str(path),
        "width": img.size[0],
        "height": img.size[1],
        "bytes": len(data),
        "png_b64": base64.b64encode(data).decode("ascii"),
    }
    if stale:
        result["stale"] = True  # the live grab failed; this PNG is the source's last frame
    return result


# ── Routes ────────────────────────────────────────────────────────────────
# ── the pane's selection gate ────────────────────────────────────────────────────────
# Screen content may flow only while the PLUGIN PANE holds a selected source. The router is
# mounted at /api/plugins/peripheral-vision/* for EVERY caller the dashboard's auth admits —
# a token-holding console, a web session on the tailnet, or a local process — and without
# this gate any of them could silently pull live frames via /preview or open a watch via
# /start without the pane ever being asked. The pane publishes its selection over POST /select
# and re-publishes it every 10s while it is open; a closed pane stops publishing, and the
# gate fades after _SELECT_TTL_S even if the pane crashed mid-flight. Gated: /preview,
# /start, /snap/start, /snap/frame, /snap, and the description text inside /status.
# /stop, /sources, /monitors, /interval, /inject_mode, /vision stay open: metadata and
# teardown only (an attacker must never be able to hold the watch OFF).
_SELECT_TTL_S = 45.0
_SELECTION: dict[str, Any] = {"source_id": "", "at": 0.0}


def _selection_fresh() -> bool:
    """True while the pane's published selection has not gone stale."""
    if not _SELECTION.get("source_id"):
        return False
    return (time.time() - float(_SELECTION.get("at") or 0.0)) <= _SELECT_TTL_S


def _selection_refusal() -> Optional[dict[str, Any]]:
    """None when the gate is open; the standard ``ok: False`` payload when it is not."""
    if _selection_fresh():
        return None
    return {
        "ok": False,
        "error": "the plugin pane has no selected source — pick one there first (screen content stays gated until it is)",
        "selection_required": True,
    }


def _selection_write_allowed(request: Optional[Request]) -> bool:
    """Who may publish a selection: only a caller the dashboard's own auth let through.

    On the mounted router that is the session token (loopback mode) or the gated cookie
    session — the same bar every other /api/ route clears. The router also gets mounted
    with NO auth layer at all (tests, the standalone dev server): there
    ``app.state.auth_required`` never exists, the server binds loopback only, and
    publishing stays open so the dev flow keeps working.
    """
    app = getattr(request, "app", None) if request is not None else None
    if app is None or not hasattr(app.state, "auth_required"):
        return True
    try:
        from hermes_cli.web_server import _require_token

        _require_token(request)  # raises 401 when the caller carries no session
        return True
    except HTTPException:
        return False
    except Exception:
        # Fail closed: an auth layer that exists but can't be verified from here
        # is treated as "not a dashboard session", so publishing stays gated.
        return False


@router.post("/select")
async def post_select(payload: dict[str, Any] = Body(default={}), request: Request = None) -> dict[str, Any]:
    """Publish the pane's current selection: an id opens the gate, ``""`` closes it.

    The pane fires this on every pick, every 10s while open, and once on close — so a
    closed (or dead) pane can never leave content routes unlocked.
    """
    source_id = str(payload.get("source_id") or "").strip()
    if not _selection_write_allowed(request):
        return {"ok": False, "error": "publishing a selection requires the dashboard session"}
    _SELECTION["source_id"] = source_id
    _SELECTION["at"] = time.time() if source_id else 0.0
    return {"ok": True, "source_id": source_id, "ttl_s": _SELECT_TTL_S}


@router.get("/monitors")
async def get_monitors() -> dict[str, Any]:
    """Compatibility route: displays plus application windows."""
    return await get_sources()


@router.get("/sources")
async def get_sources(refresh: bool = False, show_virtual: bool = False) -> dict[str, Any]:
    """Every selectable source: displays, application windows and cameras.

    Enumeration touches Win32 and camera drivers, so it runs off the event loop and
    a cold camera probe continues in the background instead of holding the request.

    Virtual cameras (a phone's Windows Virtual Camera, headset and broadcast filters) are
    listed from the free enumeration and never opened, but they stay out of the default list:
    a picker that shows them buries the real webcam. ``show_virtual=1`` returns them too.
    """
    if refresh:
        await asyncio.to_thread(capture_list_cameras, True)
    sources = await asyncio.to_thread(capture_list_sources)
    cameras = sources.get("cameras") or []
    shown = cameras if show_virtual else [camera for camera in cameras if not camera.get("quiet")]
    return {
        **sources,
        "cameras": shown,
        "count": len(sources.get("monitors") or []) + len(sources.get("windows") or []) + len(shown),
        "cameras_hidden": len(cameras) - len(shown),
        "requires_selection": True,
        "cameras_probing": cameras_probing(),
        "refreshed_at": time.time(),
    }


def reconcile_stale_status() -> Optional[dict[str, Any]]:
    """Correct a status file left behind by an engine that is gone.

    A killed backend never reaches the terminal write at the end of ``_run``, so its last reading
    keeps claiming ``running: true`` — and the plugin's agent half runs in ANOTHER process and has
    only this file to go on. This is the backend's half of the rule: when it is woken (the pane's
    /status poll), a claim whose heartbeat has gone cold is rewritten as stopped. A live watch
    refreshes its heartbeat every tick, so this can never clobber a running one.
    """
    try:
        data = json.loads(STATUS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("running"):
        return None
    beat = data.get("heartbeat_at")
    if beat is None:  # a writer too old to heartbeat: the file's own mtime is the next evidence
        try:
            beat = STATUS_PATH.stat().st_mtime
        except OSError:
            beat = None
    if beat is not None:
        try:
            if (time.time() - float(beat)) <= STATUS_HEARTBEAT_MAX_AGE_S:
                return None
        except (TypeError, ValueError):
            pass  # an unreadable heartbeat is not evidence of life: fall through and correct it
    data.update(
        {
            "running": False,
            "stale": True,
            "heartbeat_at": beat,
            "error": data.get("error") or "the capture loop is gone (its heartbeat went cold)",
        }
    )
    _write_json(STATUS_PATH, {**data, "v": 1})
    _append_log({"ts": time.time(), "event": "stale_status_corrected"})
    return data


@router.get("/status")
async def get_status() -> dict[str, Any]:
    """Engine state, the intake, the inject-mode pick, and the checking rhythm."""
    engine_status = ENGINE.status()
    # A snapshot request is also the moment to heal a file left by a backend that died: in-process
    # `running` is authoritative here, but whatever reads the file from outside is not.
    if not engine_status.get("running"):
        reconcile_stale_status()
    # The snapshot session's janitor: a killed overlay leaves no /snap/stop, and an
    # unreleased camera means the LED stays on — this poll is the waking call.
    await asyncio.to_thread(_reap_snap_if_stale)
    payload = {
        **engine_status,
        "intake": _watch_intake(),
        "inject_mode": _inject_mode_state(),
        "trigger": _trigger_state(),
        "interval": _interval_state(engine_status.get("running")),
        "model_snapshots": _model_snapshots_state(),
        "snap": True,
    }
    # The descriptions ARE screen content in text form: a dashboard caller must not learn
    # what is on the screen from a status poll the pane never opened. Everything else here
    # is metadata (state, cadence, model) and stays readable.
    if not _selection_fresh():
        if "recent" in payload:
            payload["recent"] = []
        if "last_description" in payload:
            payload["last_description"] = None
    return payload


@router.get("/vision")
async def get_vision() -> dict[str, Any]:
    """Which model describes frames, whether it can see, and what else could."""
    cfg = _hermes_cfg()
    route = _route()
    return {
        "route": route,
        "needs_vision_model": bool(ENGINE.needs_vision) or route.get("supports_vision") is False,
        "detail": ENGINE.vision_error,
        "candidates": _vision_candidates(cfg, route),
    }


@router.post("/start")
async def post_start(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Start the loop. ``source_id`` is mandatory: this never picks a default."""
    refused = _selection_refusal()
    if refused:
        return refused
    source_id = str(payload.get("source_id") or payload.get("monitor_id") or "").strip()
    if not source_id:
        return {
            "ok": False,
            "error": "source_id is required — pick a display or app explicitly (the picker must prompt).",
        }
    interval = _normalize_interval(payload.get("interval_ms") or DEFAULT_INTERVAL_MS)
    if interval < 0:
        return {"ok": False, "error": "interval_ms must be 500–600000"}
    threshold_raw = payload.get("threshold")
    if threshold_raw is None or threshold_raw == "":
        threshold = DEFAULT_THRESHOLD
    else:
        try:
            threshold = float(threshold_raw)
        except (TypeError, ValueError):
            return {"ok": False, "error": "threshold must be a number"}
        if not math.isfinite(threshold):
            return {"ok": False, "error": "threshold must be a finite number"}
    # A pick resolves without enumerating: a camera id carries its own index (and displays are cheap
    # ctypes). Probing here opened the very devices the engine was about to need — seconds per pick —
    # and a flaky probe answered "unknown source_id" for a webcam that was plainly there, so the pane
    # retried until the desktop app's 30s RPC timeout fired: the reported "massive lag switching to
    # the camera". Windows still need the full listing (Win32 enumeration), so that stays on a thread.
    chosen = _video_link_source(source_id, payload)
    sources = None
    if chosen is None:
        chosen = _source_from_id(source_id)
    if chosen is None and not source_id.startswith(("camera-", "default-camera")):
        sources = await asyncio.to_thread(capture_list_sources)
        available = sources["monitors"] + sources["windows"] + sources["cameras"]
        chosen = next((s for s in available if s["id"] == source_id), None)
        if chosen is None and source_id.isdigit():
            idx = int(source_id)
            chosen = next((s for s in available if s.get("index") == idx), None)
    if chosen is None:
        if sources is None:
            sources = await asyncio.to_thread(capture_list_sources)
        return {"ok": False, "error": f"unknown source_id {source_id!r}", "sources": sources}
    if chosen.get("error"):
        # A source builder can hand back an error record instead of geometry (a video link with
        # no usable rect). Starting anyway would give the engine a monitor source with no x/y —
        # it would fall back to the 0,0 1920x1080 corner of the screen. Refuse here.
        return {"ok": False, "error": str(chosen["error"])}
    if (chosen.get("kind") or "") == "camera":
        abort_camera_probe()  # free the device before the watch takes it
    session_id = str(payload.get("session_id") or payload.get("session") or "").strip()
    # Starting a watch can join the previous watch thread, which may be in the middle of a native
    # camera read — that join must never happen on the event loop, or the pane freezes and the app
    # restarts the backend.
    status = await asyncio.to_thread(ENGINE.start, chosen, interval, threshold, session_id)
    return {"ok": True, "status": status}


@router.post("/video_rect")
async def post_video_rect(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Update the screen rect a running video-link watch grabs (pane moved/resized)."""
    source = ENGINE.monitor or {}
    if not str(source.get("id") or "").startswith("video-link"):
        return {"ok": False, "error": "no video-link watch is running"}
    rect, error = _link_rect_from_payload(payload)
    if error:
        return {"ok": False, "error": error}
    x, y, width, height = rect["x"], rect["y"], rect["width"], rect["height"]
    with ENGINE._lock:
        if str((ENGINE.monitor or {}).get("id") or "") != str(source.get("id") or ""):
            return {"ok": False, "error": "the watch changed mid-update"}
        ENGINE.monitor = {**source, "x": x, "y": y, "width": width, "height": height}
    _append_log(
        {
            "ts": time.time(),
            "event": "video_link_rect_moved",
            "source": source.get("id"),
            "x": x,
            "y": y,
            "width": width,
            "height": height,
        }
    )
    return {"ok": True}


# The packaged Hermes renderer is a file:// page, which sends NO Referer — and YouTube's
# embedded player refuses to run without one ("Video player configuration error", code
# 153/154). No iframe attribute fixes that. The fix every Electron app ships: serve a tiny
# wrapper page from an http origin (the plugin's own loopback routes) that frames the real
# player, so YouTube sees Referer http://127.0.0.1:9119/ and plays.
_VIDEO_EMBED_HOSTS = frozenset(
    {"www.youtube-nocookie.com", "www.youtube.com", "player.vimeo.com", "www.dailymotion.com", "geo.dailymotion.com"}
)


def _video_embed_page(src: str) -> str:
    """The wrapper HTML: black page, zero chrome, the player filling it, correct policy."""
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='referrer' content='strict-origin-when-cross-origin'>"
        "<style>html,body{margin:0;height:100%;background:#000;overflow:hidden}"
        "iframe{width:100%;height:100%;border:0;display:block}</style></head><body>"
        f"<iframe src='{src}' allow='autoplay; encrypted-media; picture-in-picture; fullscreen' "
        "allowfullscreen referrerpolicy='strict-origin-when-cross-origin'></iframe>"
        "</body></html>"
    )


@router.get("/video_embed", response_class=HTMLResponse)
async def get_video_embed(url: str = "") -> HTMLResponse:
    """A same-origin wrapper page for a posted video player (fixes YouTube error 153/154).

    The pane's iframe loads THIS page instead of the player directly: the renderer's file://
    origin cannot send the Referer YouTube's embed requires, but this loopback page can. Only
    known player hosts are accepted, so the route cannot be used to frame arbitrary content.
    """
    try:
        u = re.match(r"^https://([^/?#]+)(/[^\x27\"<>]*)?$", (url or "").strip())
        host = (u.group(1) or "").lower() if u else ""
        path = u.group(2) or "" if u else ""
    except Exception:
        host, path = "", ""
    if host not in _VIDEO_EMBED_HOSTS:
        return HTMLResponse(
            "<!doctype html><html><body style='background:#000;color:#888;"
            "font:12px sans-serif;display:grid;place-items:center;height:100%;margin:0'>"
            "unsupported player host</body></html>",
            status_code=400,
        )
    full = f"https://{host}{path}"
    return HTMLResponse(
        _video_embed_page(full),
        headers={
            "Cache-Control": "no-store",
            "Referrer-Policy": "strict-origin-when-cross-origin",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/stop")
async def post_stop() -> dict[str, Any]:
    # Same reason as /start: stopping joins the watch thread and releases the camera device.
    return {"ok": True, "status": await asyncio.to_thread(ENGINE.stop)}


@router.post("/inject_mode")
async def post_inject_mode(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Pick when fresh readings ride turns; an empty ``mode`` clears the pane's pick.

    The pick is written where the agent half reads it on its next turn, so it applies
    without restarting anything. A value that is not one of the modes is refused rather
    than stored — a typo must not silently configure nothing.
    """
    requested = str(payload.get("mode") or "")
    mode = _normalize_inject_mode(requested)
    if requested.strip() and not mode:
        return {"ok": False, "error": f"mode must be one of {', '.join(INJECT_MODES)}"}
    try:
        _save_inject_mode(mode)
    except OSError as exc:
        return {"ok": False, "error": f"could not persist the inject mode: {exc}"}
    return {"ok": True, "inject_mode": _inject_mode_state()}


@router.post("/model_snapshots")
async def post_model_snapshots(payload: dict[str, Any] = Body(default={}), request: Request = None) -> dict[str, Any]:
    """Capture control: switch the snapshot ability between User and Model, and set scope.

    The composer's Capture control capsule (User / Model) posts here — Model is
    ``{"enabled": true}`` and the popup that opens on selecting Model sends the scope toggle
    too: ``{"enabled": true, "scope": "any" | "chosen"}``. The agent-half tool reads the files
    and refuses while they say User; the scope limits what it may list/snapshot. ``enabled``
    must be a real boolean and ``scope`` must be one of MODEL_SCOPES: anything else is a
    refusal, not a truthy guess (a typo must never hand the ability over).
    """
    if not _selection_write_allowed(request):
        return {"ok": False, "error": "changing Capture control requires the dashboard session"}
    enabled = payload.get("enabled")
    if not isinstance(enabled, bool):
        return {"ok": False, "error": "enabled (true or false) is required"}
    scope_raw = payload.get("scope")
    scope = None
    if scope_raw is not None:
        scope = str(scope_raw).strip().lower()
        if scope not in MODEL_SCOPES:
            return {"ok": False, "error": f"scope must be one of {', '.join(MODEL_SCOPES)}"}
    try:
        _save_model_snapshots(enabled)
        if scope is not None:
            _save_model_scope(scope)
    except OSError as exc:
        return {"ok": False, "error": f"could not persist Capture control: {exc}"}
    return {"ok": True, "model_snapshots": _model_snapshots_state()}


@router.post("/interval")
async def post_interval(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Pick how often the watch checks for changes (milliseconds, 500..600000).

    Persisted for the next watch and applied to a running one within a tick — the
    loop re-reads ``interval_ms`` every iteration. There is no manual mode: snapshots
    are on demand from the composer's snapshot buttons.
    """
    ms = _normalize_interval(payload.get("interval_ms"))
    if ms < 0:
        return {"ok": False, "error": "interval_ms must be 500–600000"}
    try:
        _save_interval(ms)
    except OSError as exc:
        return {"ok": False, "error": f"could not persist the interval: {exc}"}
    await asyncio.to_thread(ENGINE.set_interval, ms)
    return {"ok": True, "interval": _interval_state(ENGINE.status().get("running"))}


@router.post("/snap/start")
async def post_snap_start(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Open a snapshot session for ONE source: the pane's drag-crop overlay base.

    A camera gets a live feed; a display or window is captured once, at full resolution,
    and that still is both what the overlay shows and what /snap crops. Resolution mirrors
    /start (no enumeration for a camera id); a camera already watched by the engine may be
    shared, but a DIFFERENT one is refused rather than thrashing the single device handle.
    ``source_id`` is mandatory.
    """
    refused = _selection_refusal()
    if refused:
        return refused
    source_id = str(payload.get("source_id") or "").strip()
    if not source_id:
        return {"ok": False, "error": "source_id is required — pick a source to snapshot."}
    chosen = _source_from_id(source_id)
    if chosen is None and not source_id.startswith(("camera-", "default-camera")):
        sources = await asyncio.to_thread(list_sources)
        available = sources["monitors"] + sources["windows"] + sources["cameras"]
        chosen = next((s for s in available if s["id"] == source_id), None)
        if chosen is None and source_id.isdigit():
            idx = int(source_id)
            chosen = next((s for s in available if s.get("index") == idx), None)
    if chosen is None:
        return {"ok": False, "error": f"unknown source_id {source_id!r} — refresh the list."}
    if (chosen.get("kind") or "") == "camera":
        busy = _snap_camera_busy_reason(chosen)
        if busy:
            return {"ok": False, "error": busy}
        abort_camera_probe()  # the pick outranks a probe, same as /start
    _snap_reset()  # one session at a time; ends any previous one cleanly
    _SNAP.update(
        {"id": uuid.uuid4().hex[:12], "source": chosen, "at": time.time(), "opened_camera": False, "frames": 0}
    )
    try:
        frame = await asyncio.wait_for(asyncio.to_thread(_snap_frame_payload), timeout=SNAP_GRAB_TIMEOUT_S)
    except asyncio.TimeoutError:
        _snap_reset()
        return {"ok": False, "error": "the capture timed out — the source did not return a frame"}
    if not frame.get("ok"):
        _snap_reset()
        return {"ok": False, "error": frame.get("error") or "could not grab a frame"}
    return {"ok": True, "session_id": _SNAP["id"], "frame": frame, "source": _snap_source_summary(chosen)}


@router.get("/snap/frame")
async def get_snap_frame(session_id: str = "") -> dict[str, Any]:
    """One frame of an open snapshot session (the overlay polls this).

    A camera re-grabs per poll; a display/window session replays its stored still.
    """
    refused = _selection_refusal()
    if refused:
        return refused
    if not session_id or session_id != _SNAP.get("id"):
        return {"ok": False, "error": "snapshot session not found — reopen the snapshot"}
    if time.time() - float(_SNAP.get("at") or 0) > SNAP_TTL_S:
        await asyncio.to_thread(_snap_reset)
        return {"ok": False, "error": "snapshot session expired"}
    try:
        return await asyncio.wait_for(asyncio.to_thread(_snap_frame_payload), timeout=SNAP_GRAB_TIMEOUT_S)
    except asyncio.TimeoutError:
        return {"ok": False, "error": "the capture timed out — the source did not return a frame"}


@router.post("/snap")
async def post_snap(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """Save the session's capture — cropped when ``rect`` is given — as a PNG.

    The crop runs at FULL resolution (the overlay's feed is only a preview). A still
    session crops the very capture the overlay showed; a camera crops a fresh frame.
    The base64 twin in the response is what the pane stages into the chat input, and
    the session stays open so one view can yield several crops.
    """
    refused = _selection_refusal()
    if refused:
        return refused
    session_id = str(payload.get("session_id") or "")
    if not session_id or session_id != _SNAP.get("id"):
        return {"ok": False, "error": "snapshot session not found — reopen the snapshot"}
    if time.time() - float(_SNAP.get("at") or 0) > SNAP_TTL_S:
        await asyncio.to_thread(_snap_reset)
        return {"ok": False, "error": "snapshot session expired"}
    try:
        return await asyncio.wait_for(asyncio.to_thread(_snap_save, payload.get("rect")), timeout=SNAP_GRAB_TIMEOUT_S)
    except asyncio.TimeoutError:
        return {"ok": False, "error": "the capture timed out — the source did not return a frame"}
    except (_SourceGone, _SourceMinimized) as exc:
        return {"ok": False, "error": str(exc)[:300], "waiting": True}
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}


@router.post("/snap/stop")
async def post_snap_stop(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
    """End a snapshot session and let its camera go (lights off) if it opened one.

    A stale id is a no-op — a dying overlay must not close a session that replaced it.
    """
    session_id = str(payload.get("session_id") or "")
    if session_id and _SNAP.get("id") and session_id != _SNAP.get("id"):
        return {"ok": True, "ended": False}
    await asyncio.to_thread(_snap_reset)
    return {"ok": True, "ended": True}


@router.get("/preview")
async def get_preview(
    width: int = 640, hwnd: int = 0, source_id: str = "", request: Request = None
) -> dict[str, Any]:
    """The pane's thumbnail: the frame being watched, or one source on request.

    With ``source_id`` (or the older ``hwnd``) it previews a listed source instead of the watch —
    that is how the picker shows what each row would actually contribute, including a minimized
    window's last frame (the very DWM surface its taskbar preview shows). When that surface is gone,
    the source's last captured frame answers instead, flagged ``last_frame``. The watch loop's
    status is untouched: grab state is per thread.

    Picker previews (``source_id`` / ``hwnd``) are still gated by the dashboard session that
    owns the pane selection: a caller without the dashboard auth token cannot use them to
    capture arbitrary sources.
    """
    width = max(1, width)  # guard: 0 or negative → resize((0,0)) crash
    picker_preview = bool(source_id) or bool(hwnd)
    if picker_preview:
        if not _selection_write_allowed(request):
            return {"ok": False, "error": "publishing a selection requires the dashboard session"}
    else:
        refused = _selection_refusal()
        if refused:
            return refused
    if picker_preview:
        # Resolve the source: source_id covers every kind; hwnd is the older window-only form.
        source = None
        if source_id:
            source = _source_from_id(source_id)
        if source is None and hwnd:
            source = next(
                (w for w in list_windows() if int(w.get("hwnd") or 0) == int(hwnd)), None
            )
        if not source:
            return {"ok": False, "error": "that source is no longer available"}
        # Camera previews get two guards before anything is opened: a virtual camera is never
        # opened unprompted (Phone Link's pops its stream window — the rule the probe obeys),
        # and a camera other than the watched one must not swap the single shared handle
        # under a running watch (each swap resets both devices).
        release_after = False
        if source.get("kind") == "camera":
            # An explicit None check, never ``index or -1``: 0 is falsy, so that idiom sends
            # camera 0 the sentinel and the real webcam gets refused as a virtual one.
            index = source.get("index")
            if index is None or capture_camera_is_quiet(int(index)):
                return {
                    "ok": False,
                    "error": "that camera is never previewed — pick it and start the watch to open it",
                }
            busy = _snap_camera_busy_reason(source, action="preview")
            if busy:
                return {"ok": False, "error": busy}
            # Release only what THIS preview opened: a handle the watch (or a snapshot
            # overlay) already held is theirs — mirroring _snap_reset's rule.
            held = _CAM_HANDLE.get("cap")
            held_index = _CAM_HANDLE.get("index")
            release_after = (
                held is None
                or held_index is None
                or source.get("index") is None
                or int(held_index) != int(source.get("index"))
            )

        def _capture() -> tuple[Optional[bytes], int, int, str, str, str, bool]:
            # A minimized window previews as its DWM last frame (the surface taskbar previews show);
            # when even that is gone, the source's last captured frame answers instead.
            # Bounded concurrency: only N picker captures run at once (a cold camera or a DWM
            # thumbnail grab must not stack 150 deep across threads).
            last = False
            with _PICKER_PREVIEW_GATE:
                try:
                    # Camera thumbnails ask for the fast low-res open (driver's default mode: the
                    # row is 320 px wide, and skipping the full watch-mode negotiation cuts a
                    # ~4 s preview to about a second; the route releases the camera right after).
                    grab_source = (
                        {**source, "camera_preview": True} if source.get("kind") == "camera" else source
                    )
                    img = _grab(grab_source)
                    note = _grab_waiting()
                except Exception as exc:
                    entry = _recall_frame(source)
                    if entry is None:
                        raise
                    img, last = entry["img"], True
                    note = _fallback_note(source, entry, f"{type(exc).__name__}: {exc}")
                # Resize inside the capture thread, at the width the pane asked for: encoding a full-size
                # window PNG only to shrink it on the way out is the bulk of a picker row's cost.
                shot, out_w, out_h = _wire_jpeg(img, width)
            return shot, out_w, out_h, (_grab_method() if not last else "last-frame"), note, "", last

        try:
            try:
                shot, out_w, out_h, method, waiting, failure, last = await asyncio.to_thread(_capture)
            except (_SourceGone, _SourceMinimized) as exc:
                return {"ok": False, "error": str(exc)}
            except Exception as exc:
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            if failure:
                return {"ok": False, "error": failure}
            result = {
                "ok": True,
                "width": out_w,
                "height": out_h,
                "method": method or None,
                "waiting": waiting or None,
                "data_url": "data:image/jpeg;base64," + base64.b64encode(shot).decode("ascii"),
            }
            if last:
                result["last_frame"] = True
            return result
        finally:
            # A thumbnail must not leave the camera open forever — nothing else would ever
            # close it (the LED would stay on after the picker is gone). Every failure path
            # lands here. Windows keeps a preview-opened handle warm for a short linger so the
            # next preview is instant, then auto-closes it; other backends close right away.
            # Off the event loop: the release waits on _CAM_LOCK, which a cold camera open
            # holds for a second or two, and the loop must not stall with it.
            if release_after:
                await asyncio.to_thread(_release_after_preview)
    cached = _preview_get(ENGINE.frame_seq, width)
    if cached is not None:
        return cached
    png = ENGINE.last_png
    if not png:
        return {"ok": False, "error": "no frame captured yet"}
    try:
        from PIL import Image

        with Image.open(io.BytesIO(png)) as img:
            data, out_w, out_h = _wire_jpeg(img, width)
    except Exception as exc:
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    payload = {
        "ok": True,
        "width": out_w,
        "height": out_h,
        "method": ENGINE.grab_method or None,
        "waiting": ENGINE.waiting or None,
        "data_url": "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii"),
    }
    _preview_put(ENGINE.frame_seq, width, payload)
    return payload
