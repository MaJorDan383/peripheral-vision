"""Manual snapshots: /interval, the snapshot routes, and what /status publishes.

Runs the backend half's real handlers against throwaway state — no engine, no network,
no device: _grab is stubbed with a synthetic PIL frame, so crop math, session lifecycle
and the camera-release bookkeeping are all exercised for real. Nothing here may touch
the live plugin's files: STATUS/LOG/INTERVAL/SNAP paths are all redirected.
"""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import io
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

PLUGIN_DIR = Path(__file__).parent.parent


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


api = _load("peripheral_vision_backend_half_snap", PLUGIN_DIR / "dashboard" / "plugin_api.py")


def _frame(width: int = 200, height: int = 100) -> Image.Image:
    return Image.new("RGB", (width, height), (12, 34, 56))


def _monitor(source_id: str = "monitor-1") -> dict:
    return {"id": source_id, "label": "Display 1", "kind": "monitor", "width": 1920, "height": 1080}


def _camera(index: int) -> dict:
    return {
        "id": f"camera-{index}",
        "label": f"Camera {index}",
        "kind": "camera",
        "index": index,
        "width": 1280,
        "height": 720,
    }


class _Count:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> None:
        self.calls += 1


@pytest.fixture(autouse=True)
def _pane_selection():
    """This file tests the routes' REAL behavior with the pane's selection gate OPEN.

    The gate itself (closed-state refusals, TTL, /status blinding) has its own file:
    tests/test_selection_gate.py. Cleared afterwards so no selection leaks into other files.
    """
    asyncio.run(api.post_select({"source_id": "monitor-1"}))
    yield
    asyncio.run(api.post_select({"source_id": ""}))


@pytest.fixture
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Throwaway state + a synthetic grab; nothing reaches the live plugin's files."""
    monkeypatch.setattr(api, "INTERVAL_PATH", tmp_path / "interval")
    monkeypatch.setattr(api, "SNAP_DIR", tmp_path / "snaps")
    monkeypatch.setattr(api, "STATUS_PATH", tmp_path / "status.json")
    monkeypatch.setattr(api, "LOG_PATH", tmp_path / "log.jsonl")
    monkeypatch.setattr(api, "_grab", lambda source: _frame())
    monkeypatch.setattr(api, "_grab_method", lambda: "screen")
    monkeypatch.setattr(api, "_grab_waiting", lambda: "")
    # The quiet rule is Windows-enumeration state; hermetic tests must not touch it
    # (individual tests stub it back to True to exercise the refusal).
    monkeypatch.setattr(api, "capture_camera_is_quiet", lambda index: False)
    release = _Count()
    monkeypatch.setattr(api, "release_camera", release)
    abort = _Count()
    monkeypatch.setattr(api, "abort_camera_probe", abort)
    monkeypatch.setitem(api._CAM_HANDLE, "cap", None)
    monkeypatch.setitem(api._CAM_HANDLE, "index", None)
    monkeypatch.setitem(api._CAM_HANDLE, "preview", False)
    # Default: release immediately after a thumbnail (the linger behavior has its own test,
    # which overrides this to a short value).
    monkeypatch.setenv("PV_CAMERA_PREVIEW_LINGER_S", "0")
    api._SNAP.update(
        {
            "id": "",
            "source": None,
            "at": 0.0,
            "opened_camera": False,
            "frames": 0,
            "still": None,
            "still_payload": None,
        }
    )
    yield SimpleNamespace(tmp=tmp_path, release=release, abort=abort)
    api._SNAP.update(
        {
            "id": "",
            "source": None,
            "at": 0.0,
            "opened_camera": False,
            "frames": 0,
            "still": None,
            "still_payload": None,
        }
    )


# ── the interval pick ────────────────────────────────────────────────────────


def test_interval_route_persists_a_pane_pick(sandbox) -> None:
    result = asyncio.run(api.post_interval({"interval_ms": 5000}))
    assert result["ok"] is True
    assert (sandbox.tmp / "interval").read_text(encoding="utf-8").strip() == "5000"
    assert api._interval_state(False) == {"ms": 5000, "source": "pane"}


def test_zero_is_refused_now_that_manual_is_retired(sandbox) -> None:
    """Manual (0) is no longer a rhythm: snapshots live in the composer, so a watch always
    keeps a blink rate and the route refuses 0 like any other junk."""
    refused = asyncio.run(api.post_interval({"interval_ms": 0}))
    assert refused["ok"] is False
    assert "500" in refused["error"]
    assert not (sandbox.tmp / "interval").exists(), "a refused pick must not write the file"
    for bad in (123, 0, -5, "abc", None, 700_000):
        assert asyncio.run(api.post_interval({"interval_ms": bad}))["ok"] is False, bad
    # The floor itself is a valid choice.
    ok = asyncio.run(api.post_interval({"interval_ms": 500}))
    assert ok["ok"] is True and ok["interval"]["ms"] == 500
    assert (sandbox.tmp / "interval").read_text(encoding="utf-8").strip() == "500"


def test_interval_falls_back_to_default_without_a_file(sandbox) -> None:
    assert api._interval_state(False) == {"ms": api.DEFAULT_INTERVAL_MS, "source": "default"}
    # A file saved while manual existed is no longer a mode: it reads as the default.
    (sandbox.tmp / "interval").write_text("0\n", encoding="utf-8")
    assert api._interval_state(False) == {"ms": api.DEFAULT_INTERVAL_MS, "source": "default"}


# ── snapshot sessions ────────────────────────────────────────────────────────


def test_snap_start_opens_a_session_with_a_frame(sandbox, monkeypatch) -> None:
    monkeypatch.setattr(api, "_source_from_id", lambda sid: _monitor(sid))
    started = asyncio.run(api.post_snap_start({"source_id": "monitor-1"}))
    assert started["ok"] is True
    assert len(started["session_id"]) == 12
    assert started["source"] == {
        "id": "monitor-1",
        "label": "Display 1",
        "kind": "monitor",
        "width": 1920,
        "height": 1080,
    }
    frame = started["frame"]
    assert frame["ok"] is True
    assert frame["data_url"].startswith("data:image/jpeg;base64,")
    assert (frame["width"], frame["height"]) == (200, 100)
    again = asyncio.run(api.get_snap_frame(started["session_id"]))
    assert again["ok"] is True


def test_snap_crop_saves_the_selection(sandbox, monkeypatch) -> None:
    monkeypatch.setattr(api, "_source_from_id", lambda sid: _monitor(sid))
    started = asyncio.run(api.post_snap_start({"source_id": "monitor-1"}))
    session_id = started["session_id"]
    result = asyncio.run(
        api.post_snap({"session_id": session_id, "rect": {"x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5}})
    )
    assert result["ok"] is True
    assert (result["width"], result["height"]) == (100, 50)
    path = Path(result["path"])
    assert path.parent == sandbox.tmp / "snaps"
    assert path.exists() and path.suffix == ".png"
    raw = base64.b64decode(result["png_b64"])
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    assert raw == path.read_bytes(), "the base64 twin and the saved file are the same pixels"
    full = asyncio.run(api.post_snap({"session_id": session_id}))
    assert (full["width"], full["height"]) == (200, 100), "no rect = the whole frame"
    assert api._SNAP["id"] == session_id, "snapping keeps the session open for another crop"


def _snap_once() -> dict:
    started = asyncio.run(api.post_snap_start({"source_id": "monitor-1"}))
    return asyncio.run(api.post_snap({"session_id": started["session_id"]}))


def test_a_crop_prunes_everything_but_the_two_most_recent(sandbox, monkeypatch) -> None:
    """A folder of retakes must not grow without limit — the last crop plus the previous."""
    monkeypatch.setattr(api, "_source_from_id", lambda sid: _monitor(sid))
    snaps = sandbox.tmp / "snaps"
    first = _snap_once()
    assert api.SNAP_KEEP == 2, "the promise this test pins is 'current and most recent'"
    older = snaps / "snap-20200101-000000-zzzz.png"  # a crop from an earlier session
    older.write_bytes(b"old")
    second = _snap_once()
    names = sorted(p.name for p in snaps.glob("snap-*.png"))
    assert names == sorted([Path(first["path"]).name, Path(second["path"]).name])
    assert not older.exists(), "the crop two saves back is the one that goes"
    assert Path(second["path"]).exists(), "the crop just written is never its own casualty"


def test_a_half_written_temp_is_swept_and_a_foreign_file_is_left_alone(sandbox, monkeypatch) -> None:
    monkeypatch.setattr(api, "_source_from_id", lambda sid: _monitor(sid))
    snaps = sandbox.tmp / "snaps"
    snaps.mkdir(parents=True, exist_ok=True)  # _snap_save makes it; this test seeds it first
    orphan = snaps / "snap-20200101-000000-zzzz.png.999.tmp"  # a write that died pre-replace
    keep = snaps / "notes.txt"  # not ours; retention must not touch it
    for path in (orphan, keep):
        path.write_bytes(b"x")
    result = _snap_once()
    assert result["ok"] is True
    assert not orphan.exists(), "no snapshot is a .tmp — always swept"
    assert keep.read_bytes() == b"x", "pruning is scoped to the snapshots it wrote"


def test_snap_sessions_expire_and_unknown_ids_are_refused(sandbox) -> None:
    assert asyncio.run(api.get_snap_frame("nope"))["ok"] is False
    assert asyncio.run(api.post_snap({"session_id": "nope"}))["ok"] is False
    api._SNAP.update(
        {
            "id": "abc",
            "source": _monitor(),
            "at": time.time() - api.SNAP_TTL_S - 1,
            "opened_camera": False,
            "frames": 0,
            "still": None,
            "still_payload": None,
        }
    )
    expired = asyncio.run(api.get_snap_frame("abc"))
    assert expired["ok"] is False and "expired" in expired["error"]
    assert api._SNAP["id"] == ""


def test_unknown_sources_are_refused(sandbox, monkeypatch) -> None:
    monkeypatch.setattr(api, "_source_from_id", lambda sid: None)
    monkeypatch.setattr(api, "list_sources", lambda: {"monitors": [], "windows": [], "cameras": []})
    refused = asyncio.run(api.post_snap_start({"source_id": "monitor-9"}))
    assert refused["ok"] is False and "unknown source_id" in refused["error"]
    assert asyncio.run(api.post_snap_start({}))["ok"] is False


# ── the camera device hand-off ───────────────────────────────────────────────


def test_camera_release_follows_who_opened_the_device(sandbox, monkeypatch) -> None:
    monkeypatch.setattr(api, "_source_from_id", lambda sid: _camera(1))
    # (a) the engine already holds the device: sharing must NOT release it on stop.
    monkeypatch.setitem(api._CAM_HANDLE, "cap", object())
    started = asyncio.run(api.post_snap_start({"source_id": "camera-1"}))
    assert started["ok"] is True
    assert api._SNAP["opened_camera"] is False
    asyncio.run(api.post_snap_stop({"session_id": started["session_id"]}))
    assert sandbox.release.calls == 0
    # (b) the session opens the device itself: stopping must release it (LED off).
    monkeypatch.setitem(api._CAM_HANDLE, "cap", None)

    def opening_grab(source):
        api._CAM_HANDLE["cap"] = object()
        return _frame()

    monkeypatch.setattr(api, "_grab", opening_grab)
    started = asyncio.run(api.post_snap_start({"source_id": "camera-1"}))
    assert started["ok"] is True
    assert api._SNAP["opened_camera"] is True
    asyncio.run(api.post_snap_stop({"session_id": started["session_id"]}))
    assert sandbox.release.calls == 1
    assert api._SNAP["id"] == ""


def test_a_different_watched_camera_is_refused(sandbox, monkeypatch) -> None:
    class _FakeThread:
        def is_alive(self) -> bool:
            return True

    monkeypatch.setattr(api, "ENGINE", SimpleNamespace(_thread=_FakeThread(), monitor={"kind": "camera", "index": 0}))
    monkeypatch.setattr(api, "_source_from_id", lambda sid: _camera(1))
    refused = asyncio.run(api.post_snap_start({"source_id": "camera-1"}))
    assert refused["ok"] is False and "cannot be opened" in refused["error"]
    # The watched camera itself may be shared — reads serialize under _CAM_LOCK.
    monkeypatch.setattr(api, "_source_from_id", lambda sid: _camera(0))
    allowed = asyncio.run(api.post_snap_start({"source_id": "camera-0"}))
    assert allowed["ok"] is True
    assert sandbox.abort.calls == 1, "a camera pick still aborts an in-flight probe"


def test_a_cold_camera_snap_asks_for_the_fast_preview_mode(sandbox, monkeypatch) -> None:
    """The overlay's camera feed is a preview: when the snapshot session opens the camera
    itself it asks for the fast live-preview mode, while a camera the watch already holds keeps
    its own mode (never renegotiated under a running watch). Displays never carry the hint."""
    seen: list[dict] = []

    def spy(source):
        seen.append(source)
        return _frame(1920, 1080)

    monkeypatch.setattr(api, "_grab", spy)
    monkeypatch.setattr(api, "_source_from_id", lambda sid: _camera(0))
    monkeypatch.setattr(api, "capture_camera_open", lambda: False)
    started = asyncio.run(api.post_snap_start({"source_id": "camera-0"}))
    assert started["ok"] is True
    assert seen[0].get("snap_preview") is True and seen[0]["id"] == "camera-0"

    seen.clear()
    monkeypatch.setattr(api, "capture_camera_open", lambda: True)
    asyncio.run(api.post_snap_start({"source_id": "camera-0"}))
    assert "snap_preview" not in seen[0], "a held-open camera keeps its own mode"

    seen.clear()
    monkeypatch.setattr(api, "_source_from_id", lambda sid: _monitor(sid))
    asyncio.run(api.post_snap_start({"source_id": "monitor-1"}))
    assert "snap_preview" not in seen[0], "a display grab carries no camera hint"


def test_a_non_camera_snap_still_asks_for_the_covered_peek_grab(sandbox, monkeypatch) -> None:
    """An on-demand still marks its grab ``still`` so a COVERED window is revealed for a live
    frame — a covered browser stops painting, so its plain grab is a frozen blur. Cameras never
    carry the hint (there is no window to reveal)."""
    seen: list[dict] = []

    def spy(source):
        seen.append(source)
        return _frame(1920, 1080)

    monkeypatch.setattr(api, "_grab", spy)
    monkeypatch.setattr(api, "_source_from_id", lambda sid: _monitor(sid))
    asyncio.run(api.post_snap_start({"source_id": "monitor-1"}))
    assert seen[0].get("still") is True, "a display still asks for the covered-window peek grab"

    seen.clear()
    monkeypatch.setattr(api, "_source_from_id", lambda sid: _camera(0))
    asyncio.run(api.post_snap_start({"source_id": "camera-0"}))
    assert "still" not in seen[0], "a camera frame has no window to reveal"


# ── /status ──────────────────────────────────────────────────────────────────


def test_status_carries_interval_and_the_snap_marker(sandbox, monkeypatch) -> None:
    class _Running:
        interval_ms = 2000

        @staticmethod
        def status() -> dict:
            return {"running": True}

    monkeypatch.setattr(api, "ENGINE", _Running())
    monkeypatch.setattr(api, "_watch_intake", lambda: {})
    payload = asyncio.run(api.get_status())
    assert payload["snap"] is True
    assert payload["interval"] == {"ms": 2000, "source": "engine"}


def test_status_reports_the_floor_not_a_stale_manual_engine(sandbox, monkeypatch) -> None:
    """A watch that started while manual still existed holds 0; /status reports the rhythm
    a restart would take instead of a mode the pane no longer offers."""
    class _Legacy:
        interval_ms = 0

        @staticmethod
        def status() -> dict:
            return {"running": True}

    monkeypatch.setattr(api, "ENGINE", _Legacy())
    monkeypatch.setattr(api, "_watch_intake", lambda: {})
    payload = asyncio.run(api.get_status())
    assert payload["interval"] == {"ms": api.DEFAULT_INTERVAL_MS, "source": "engine"}


def test_status_reaps_an_idle_session(sandbox, monkeypatch) -> None:
    class _Stopped:
        @staticmethod
        def status() -> dict:
            return {"running": False}

    monkeypatch.setattr(api, "ENGINE", _Stopped())
    monkeypatch.setattr(api, "_watch_intake", lambda: {})
    api._SNAP.update(
        {
            "id": "old",
            "source": _monitor(),
            "at": time.time() - api.SNAP_TTL_S - 20,
            "opened_camera": True,
            "frames": 0,
            "still": None,
            "still_payload": None,
        }
    )
    asyncio.run(api.get_status())
    assert api._SNAP["id"] == "", "a killed overlay's session must not outlive the poll"
    assert sandbox.release.calls == 1, "and its camera must be let go"


# ── stills vs live feeds ─────────────────────────────────────────────────────


def test_a_display_session_is_one_still_replayed_for_every_poll(sandbox, monkeypatch) -> None:
    """The crop base is the exact capture the overlay showed — never a re-grab that drifted."""
    monkeypatch.setattr(api, "_source_from_id", lambda sid: _monitor(sid))
    grabs = _Count()
    colors = [(10, 0, 0), (20, 0, 0), (30, 0, 0)]

    def counted(source):
        grabs()
        return Image.new("RGB", (200, 100), colors[min(grabs.calls - 1, 2)])

    monkeypatch.setattr(api, "_grab", counted)
    started = asyncio.run(api.post_snap_start({"source_id": "monitor-1"}))
    assert started["ok"] is True
    assert started["frame"].get("still") is True, "a display session is a still, not a live feed"
    assert grabs.calls == 1
    for _ in range(3):
        frame = asyncio.run(api.get_snap_frame(started["session_id"]))
        assert frame["ok"] is True and frame.get("still") is True
    assert grabs.calls == 1, "polling a still never re-grabs"
    result = asyncio.run(
        api.post_snap({"session_id": started["session_id"], "rect": {"x": 0, "y": 0, "w": 0.5, "h": 0.5}})
    )
    assert result["ok"] is True and (result["width"], result["height"]) == (100, 50)
    assert grabs.calls == 1, "the crop runs on the stored still — the pixels the user circled"
    with Image.open(io.BytesIO(base64.b64decode(result["png_b64"]))) as crop:
        assert crop.getpixel((5, 5)) == (10, 0, 0)


def test_a_window_session_uses_the_last_capture_and_a_retake_recaptures(sandbox, monkeypatch) -> None:
    window = {"id": "window-3", "label": "Notepad", "kind": "window", "hwnd": 1234, "width": 800, "height": 600}
    monkeypatch.setattr(api, "_source_from_id", lambda sid: window)
    grabs = _Count()

    def counted(source):
        grabs()
        return _frame()

    monkeypatch.setattr(api, "_grab", counted)
    started = asyncio.run(api.post_snap_start({"source_id": "window-3"}))
    assert started["ok"] is True and started["frame"].get("still") is True
    again = asyncio.run(api.get_snap_frame(started["session_id"]))
    assert again.get("still") is True and grabs.calls == 1
    # Retake is a second /snap/start for the same id: exactly one fresh capture, new session.
    retaken = asyncio.run(api.post_snap_start({"source_id": "window-3"}))
    assert retaken["ok"] is True and grabs.calls == 2
    assert retaken["session_id"] != started["session_id"]


def test_a_camera_stays_live_and_its_snap_re_grabs(sandbox, monkeypatch) -> None:
    monkeypatch.setattr(api, "_source_from_id", lambda sid: _camera(1))
    grabs = _Count()

    def counted(source):
        grabs()
        return _frame()

    monkeypatch.setattr(api, "_grab", counted)
    started = asyncio.run(api.post_snap_start({"source_id": "camera-1"}))
    assert started["ok"] is True
    assert "still" not in started["frame"], "a camera session is live, not a still"
    assert grabs.calls == 1
    for _ in range(2):
        asyncio.run(api.get_snap_frame(started["session_id"]))
    assert grabs.calls == 3, "every camera poll is a fresh frame"
    result = asyncio.run(api.post_snap({"session_id": started["session_id"]}))
    assert result["ok"] is True and grabs.calls == 4, "a camera snap grabs its own fresh frame"


def test_a_camera_feed_is_a_lighter_preview_than_a_display_still(sandbox, monkeypatch) -> None:
    """The webcam overlay polls every 500 ms, so its feed is re-encoded per poll while a
    display's still is encoded once and replayed. A camera frame wider than the camera feed
    cap is downscaled for the wire; the display still keeps the full 1920 preview width."""
    big = _frame(1920, 1080)
    monkeypatch.setattr(api, "capture_camera_open", lambda: False)
    monkeypatch.setattr(api, "_grab", lambda source: big)

    monkeypatch.setattr(api, "_source_from_id", lambda sid: _camera(0))
    started = asyncio.run(api.post_snap_start({"source_id": "camera-0"}))
    assert started["ok"] is True
    frame = started["frame"]
    assert (frame["width"], frame["height"]) == (1280, 720)
    assert api.SNAP_CAMERA_PREVIEW_WIDTH < api.SNAP_PREVIEW_WIDTH
    polled = api._snap_frame_payload()
    assert (polled["width"], polled["height"]) == (1280, 720)

    monkeypatch.setattr(api, "_source_from_id", lambda sid: _monitor(sid))
    still = asyncio.run(api.post_snap_start({"source_id": "monitor-1"}))
    assert still["ok"] is True
    assert (still["frame"]["width"], still["frame"]["height"]) == (1920, 1080)


# ── the last-frame fallback ──────────────────────────────────────────────────


def _window_source(source_id: str = "window-777") -> dict:
    return {
        "id": source_id,
        "label": "Notepad — notes.txt",
        "kind": "window",
        "hwnd": 777,
        "x": 0,
        "y": 0,
        "width": 800,
        "height": 600,
    }


def _clear_frames() -> None:
    with api._LAST_FRAME_LOCK:
        api._LAST_FRAMES.clear()


@pytest.fixture(autouse=True)
def _fresh_frame_cache():
    _clear_frames()
    yield
    _clear_frames()


def test_failed_live_grab_falls_back_to_the_last_frame(sandbox, monkeypatch) -> None:
    src = _window_source()
    api._remember_frame(src, _frame(320, 120))

    def blank(source):
        raise RuntimeError("window comes back blank in the background (GPU-composited or hidden)")

    monkeypatch.setattr(api, "_grab", blank)
    monkeypatch.setattr(api, "_source_from_id", lambda sid: src)
    started = asyncio.run(api.post_snap_start({"source_id": "window-777"}))
    assert started["ok"] is True, started
    frame = started["frame"]
    assert frame["ok"] is True and frame.get("last_frame") is True
    assert "last frame captured" in (frame.get("waiting") or "")
    assert (frame["width"], frame["height"]) == (320, 120), "the feed shows the remembered frame"
    saved = asyncio.run(
        api.post_snap({"session_id": started["session_id"], "rect": {"x": 0.0, "y": 0.0, "w": 0.5, "h": 0.5}})
    )
    assert saved["ok"] is True and (saved["width"], saved["height"]) == (160, 60)
    assert "stale" not in saved, "the still came from the session, not a fresh fallback grab"


def test_minimized_wait_state_also_uses_the_last_frame(sandbox, monkeypatch) -> None:
    src = _window_source()
    api._remember_frame(src, _frame(64, 48))

    def gone(source):
        raise api._SourceMinimized("DWM returned no frame for Notepad")

    monkeypatch.setattr(api, "_grab", gone)
    monkeypatch.setattr(api, "_source_from_id", lambda sid: src)
    started = asyncio.run(api.post_snap_start({"source_id": "window-777"}))
    assert started["ok"] is True
    assert started["frame"].get("last_frame") is True
    assert "DWM returned no frame" in started["frame"]["waiting"]


def test_without_a_last_frame_the_original_error_stands(sandbox, monkeypatch) -> None:
    src = _window_source()
    monkeypatch.setattr(api, "_source_from_id", lambda sid: src)

    def blank(source):
        raise RuntimeError("window comes back blank")

    monkeypatch.setattr(api, "_grab", blank)
    started = asyncio.run(api.post_snap_start({"source_id": "window-777"}))
    assert started["ok"] is False and "blank" in started["error"]


def test_camera_save_falls_back_and_flags_stale(sandbox, monkeypatch) -> None:
    src = _camera(1)
    api._remember_frame(src, _frame(64, 48))
    monkeypatch.setattr(api, "_source_from_id", lambda sid: src)
    monkeypatch.setattr(api, "_grab", lambda source: _frame())
    started = asyncio.run(api.post_snap_start({"source_id": "camera-1"}))
    assert started["ok"] is True

    def dead(source):
        raise RuntimeError("camera 1 returned no frame")

    monkeypatch.setattr(api, "_grab", dead)
    saved = asyncio.run(api.post_snap({"session_id": started["session_id"]}))
    assert saved["ok"] is True and saved.get("stale") is True
    assert (saved["width"], saved["height"]) == (64, 48), "the PNG is the remembered frame"


def test_frames_remembered_per_source_with_a_cap() -> None:
    a, b = _window_source("window-1"), _window_source("window-2")
    api._remember_frame(a, _frame(10, 10))
    api._remember_frame(a, _frame(20, 20))  # newest wins for the same source
    api._remember_frame(b, _frame(30, 30))
    got = api._recall_frame(a)
    assert got is not None and got["img"].size == (20, 20)
    assert api._recall_frame(_window_source("window-3")) is None
    for i in range(api._LAST_FRAMES_MAX + 3):
        api._remember_frame(_window_source(f"window-{i}"), _frame(5, 5))
    with api._LAST_FRAME_LOCK:
        assert len(api._LAST_FRAMES) == api._LAST_FRAMES_MAX, "the cache is bounded"


def test_thumbnail_captures_run_on_their_own_thread(monkeypatch) -> None:
    seen = {}

    def capture(source):
        seen["thread"] = threading.current_thread().name
        return _frame(12, 12)

    monkeypatch.setattr(api, "_thumb_capture", capture)
    img = api._grab_window_thumbnail(
        {"kind": "window", "hwnd": 5, "label": "x", "x": 0, "y": 0, "width": 10, "height": 10}
    )
    assert img.size == (12, 12)
    assert seen["thread"].startswith("pv-thumb"), "the host window's thread owns every capture"
    assert api._grab_method() == "thumbnail", "the grab state lands on the caller's thread-local"


def test_preview_falls_back_to_the_last_frame(sandbox, monkeypatch) -> None:
    src = _window_source("window-777")
    api._remember_frame(src, _frame(64, 48))
    monkeypatch.setattr(api, "list_windows", lambda: [src])

    def gone(source):
        raise api._SourceMinimized("DWM returned no frame for Notepad")

    monkeypatch.setattr(api, "_grab", gone)
    got = asyncio.run(api.get_preview(width=64, hwnd=777))
    assert got["ok"] is True and got.get("last_frame") is True
    assert got["data_url"].startswith("data:image/jpeg;base64,")
    assert "last frame captured" in (got.get("waiting") or "")
    assert got["method"] == "last-frame"


def test_preview_without_a_last_frame_reports_the_reason(sandbox, monkeypatch) -> None:
    src = _window_source("window-777")
    monkeypatch.setattr(api, "list_windows", lambda: [src])

    def gone(source):
        raise api._SourceMinimized("DWM returned no frame for Notepad")

    monkeypatch.setattr(api, "_grab", gone)
    got = asyncio.run(api.get_preview(width=64, hwnd=777))
    assert got["ok"] is False and "no frame" in got["error"]


# ── picker previews via source_id ───────────────────────────────────────────


def test_preview_by_source_id_bypasses_the_selection_gate(sandbox, monkeypatch) -> None:
    """A picker preview is metadata, not the watched frame: it must work with the gate closed."""
    asyncio.run(api.post_select({"source_id": ""}))  # close the gate
    src = _window_source("window-777")
    monkeypatch.setattr(api, "list_windows", lambda: [src])
    got = asyncio.run(api.get_preview(width=64, source_id="window-777"))
    assert got["ok"] is True and got["data_url"].startswith("data:image/jpeg;base64,")


def test_preview_by_source_id_resolves_a_monitor(sandbox, monkeypatch) -> None:
    mon = _monitor("monitor-0")
    monkeypatch.setattr(api, "list_monitors", lambda: [mon])
    got = asyncio.run(api.get_preview(width=64, source_id="monitor-0"))
    assert got["ok"] is True and got["method"] == "screen"


def test_picker_previews_are_bounded_by_a_shared_capture_gate(sandbox, monkeypatch) -> None:
    """A picker can ask for many /preview captures at once; a process-wide semaphore bounds
    how many actually grab/encode at the same time. A held gate delays the capture, releasing
    it lets the request finish."""
    gate = threading.BoundedSemaphore(1)
    gate.acquire()
    monkeypatch.setattr(api, "_PICKER_PREVIEW_GATE", gate)
    monkeypatch.setattr(api, "capture_camera_source", lambda index: _camera(2))
    outcome: dict = {}

    def run() -> None:
        outcome["got"] = asyncio.run(api.get_preview(width=64, source_id="camera-2"))

    worker = threading.Thread(target=run)
    worker.start()
    time.sleep(0.15)
    try:
        assert "got" not in outcome, "the capture waits for the shared gate"
    finally:
        gate.release()
    worker.join(timeout=3)
    assert worker.is_alive() is False and outcome.get("got", {}).get("ok") is True
    assert sandbox.release.calls == 1, "the camera is still released after the delayed capture"


def test_preview_by_source_id_resolves_a_camera(sandbox, monkeypatch) -> None:
    cam = _camera(2)
    monkeypatch.setattr(api, "capture_camera_source", lambda index: cam)
    got = asyncio.run(api.get_preview(width=64, source_id="camera-2"))
    assert got["ok"] is True and got["data_url"].startswith("data:image/jpeg;base64,")
    # The preview opened the device itself — nothing else would ever close it, so the
    # release must fire on the way out or the LED would stay on after the picker closes.
    assert sandbox.release.calls == 1, "a preview releases the camera it opened"


def test_a_camera_thumbnail_asks_for_the_fast_preview_grab(sandbox, monkeypatch) -> None:
    """The picker row is a 320 px thumbnail: the /preview grab carries camera_preview=True so
    the backend keeps the driver's default small mode (no ~2-3 s watch-mode negotiation), and
    the camera it opened is still released right after so the LED goes off. Displays never
    carry the hint."""
    seen: list[dict] = []

    def spy(source):
        seen.append(source)
        return _frame()

    monkeypatch.setattr(api, "_grab", spy)
    monkeypatch.setattr(api, "capture_camera_source", lambda index: _camera(2))
    got = asyncio.run(api.get_preview(width=64, source_id="camera-2"))
    assert got["ok"] is True
    assert seen[0].get("camera_preview") is True and seen[0]["kind"] == "camera"
    assert sandbox.release.calls == 1, "the preview still releases the camera it opened"

    seen.clear()
    monkeypatch.setattr(api, "_source_from_id", lambda sid: _monitor(sid))
    asyncio.run(api.get_preview(width=64, source_id="monitor-1"))
    assert "camera_preview" not in seen[0], "a display thumbnail carries no camera hint"


def test_a_camera_preview_handle_lingers_then_auto_closes(sandbox, monkeypatch) -> None:
    """A preview-opened camera stays warm for PV_CAMERA_PREVIEW_LINGER_S so repeat previews
    are instant, and the timer closes ONLY the preview handle (release_camera_if_preview) —
    a real capture that reused the handle clears its preview flag, so the timer is a no-op
    for a watched camera. A newer preview resets the countdown (the old timer is cancelled)."""
    monkeypatch.setenv("PV_CAMERA_PREVIEW_LINGER_S", "0.08")
    monkeypatch.setattr(api, "capture_preview_linger_supported", lambda: True)
    fired: list[str] = []
    monkeypatch.setattr(
        api, "capture_release_if_preview", lambda: fired.append("released") or True
    )
    monkeypatch.setattr(api, "capture_camera_source", lambda index: _camera(2))

    for _ in range(2):
        got = asyncio.run(api.get_preview(width=64, source_id="camera-2"))
        assert got["ok"] is True
    assert sandbox.release.calls == 0 and fired == [], "the handle stays warm after the thumbnail"
    time.sleep(0.25)
    assert fired == ["released"], "one linger timer fires (the first was cancelled), via the preview-only release"
    assert sandbox.release.calls == 0, "the linger timer must not use plain release_camera"


def test_the_linger_is_skipped_when_the_env_asks_for_it_or_the_backend_cannot_tell(
    sandbox, monkeypatch
) -> None:
    monkeypatch.setenv("PV_CAMERA_PREVIEW_LINGER_S", "0")
    monkeypatch.setattr(api, "capture_preview_linger_supported", lambda: True)
    fired: list[str] = []
    monkeypatch.setattr(api, "capture_release_if_preview", lambda: fired.append("x") or True)
    monkeypatch.setattr(api, "capture_camera_source", lambda index: _camera(2))
    asyncio.run(api.get_preview(width=64, source_id="camera-2"))
    assert sandbox.release.calls == 1 and fired == [], "0 means close right away"

    sandbox.release.calls = 0
    monkeypatch.setenv("PV_CAMERA_PREVIEW_LINGER_S", "10")
    monkeypatch.setattr(api, "capture_preview_linger_supported", lambda: False)
    asyncio.run(api.get_preview(width=64, source_id="camera-2"))
    assert sandbox.release.calls == 1 and fired == [], "a backend without the preview flag closes at once"


def test_a_camera_preview_refuses_a_quiet_camera(sandbox, monkeypatch) -> None:
    """A virtual camera is opened only by a pick — never by a thumbnail fetch.

    Phone Link's camera pops its stream window the moment it is opened; the frontend
    skips quiet rows, and this guard holds the line for anything that reaches the
    route directly.
    """
    monkeypatch.setattr(api, "capture_camera_is_quiet", lambda index: True)
    monkeypatch.setattr(api, "capture_camera_source", lambda index: _camera(1))
    got = asyncio.run(api.get_preview(width=64, source_id="camera-1"))
    assert got["ok"] is False and "never previewed" in got["error"]
    assert sandbox.release.calls == 0, "a refused preview never opened anything"


def test_camera_zero_preview_asks_about_camera_zero(sandbox, monkeypatch) -> None:
    """Camera 0 is index 0 — a falsy index must never become the ``-1`` sentinel.

    ``int(source.get("index") or -1)`` reads camera 0 as -1, and the classifier then answers
    for devices[-1] (a virtual device on this host): the real webcam's thumbnail was refused
    as "never previewed" while the row itself listed fine.
    """
    asked: list[int] = []

    def _quiet(index: int) -> bool:
        asked.append(index)
        return index == -1  # only the sentinel itself would be refused

    monkeypatch.setattr(api, "capture_camera_is_quiet", _quiet)
    monkeypatch.setattr(api, "capture_camera_source", lambda index: _camera(0))
    got = asyncio.run(api.get_preview(width=64, source_id="camera-0"))

    assert asked == [0], "the guard asked about a different device than the row named"
    assert got["ok"] is True, got.get("error")


def test_sources_hide_virtual_cameras_unless_asked(sandbox, monkeypatch) -> None:
    """The picker lists real cameras; a virtual one waits behind the show-virtual toggle.

    Software devices (a phone's Windows Virtual Camera, headset feeds, broadcast filters)
    enumerate for free, but listing them by default buries the one real webcam and invites a
    mis-pick. The probe still records them — never opened — so the toggle costs no device:
    it filters the same cached rows.
    """
    real = {**_camera(0), "quiet": False}
    virtual = {**_camera(1), "quiet": True}
    monkeypatch.setattr(
        api,
        "capture_list_sources",
        lambda: {"monitors": [{"id": "monitor-0", "kind": "monitor"}], "windows": [], "cameras": [real, virtual]},
    )

    default = asyncio.run(api.get_sources())
    assert [camera["id"] for camera in default["cameras"]] == ["camera-0"]
    assert default["cameras_hidden"] == 1, "the toggle needs the count to label itself"
    assert default["count"] == 2, "a hidden camera is not a listed source"

    shown = asyncio.run(api.get_sources(show_virtual=True))
    assert [camera["id"] for camera in shown["cameras"]] == ["camera-0", "camera-1"]
    assert shown["cameras_hidden"] == 0
    assert shown["count"] == 3


def test_a_camera_preview_leaves_the_watched_camera_open(sandbox, monkeypatch) -> None:
    """A preview of the watched camera shares the watch's handle — releasing would blind it."""
    monkeypatch.setattr(api, "capture_camera_source", lambda index: _camera(0))
    monkeypatch.setitem(api._CAM_HANDLE, "cap", object())
    monkeypatch.setitem(api._CAM_HANDLE, "index", 0)
    got = asyncio.run(api.get_preview(width=64, source_id="camera-0"))
    assert got["ok"] is True
    assert sandbox.release.calls == 0, "the watch's handle stays open"


def test_a_camera_preview_refuses_a_different_watched_camera(sandbox, monkeypatch) -> None:
    """One shared handle: previewing another camera mid-watch would reset it every fetch."""
    class _FakeThread:
        def is_alive(self) -> bool:
            return True

    monkeypatch.setattr(
        api,
        "ENGINE",
        SimpleNamespace(
            _thread=_FakeThread(),
            monitor={"kind": "camera", "index": 0},
            grab_method="camera",
            waiting="",
        ),
    )
    monkeypatch.setattr(api, "capture_camera_source", lambda index: _camera(2))
    got = asyncio.run(api.get_preview(width=64, source_id="camera-2"))
    assert got["ok"] is False and "cannot be opened" in got["error"]
    assert sandbox.release.calls == 0


def test_preview_by_source_id_reports_a_missing_source(sandbox, monkeypatch) -> None:
    monkeypatch.setattr(api, "list_windows", lambda: [])
    monkeypatch.setattr(api, "list_monitors", lambda: [])
    monkeypatch.setattr(api, "capture_camera_source", lambda index: None)
    got = asyncio.run(api.get_preview(width=64, source_id="window-999"))
    assert got["ok"] is False and "no longer available" in got["error"]


def test_preview_without_source_id_still_requires_the_gate(sandbox, monkeypatch) -> None:
    """The watched-frame preview (no source_id) stays gated: no selection, no frame."""
    asyncio.run(api.post_select({"source_id": ""}))
    got = asyncio.run(api.get_preview(width=64))
    assert got["ok"] is False and got.get("selection_required") is True


# ── the minimized → restored upgrade ────────────────────────────────────────


def _prime_still(session: str = "s1") -> dict:
    """A window session parked on a small non-live still, as if captured while minimized."""
    src = _window_source("window-777")
    thumb = _frame(320, 240)
    api._SNAP.update({
        "id": session, "source": src, "at": time.time(), "opened_camera": False,
        "frames": 1, "still": thumb, "still_payload": None, "non_live_still": True,
    })
    return api._snap_still_payload()


def test_still_upgrades_once_the_window_is_restored(sandbox, monkeypatch) -> None:
    _prime_still()
    monkeypatch.setattr(api, "_window_iconic", lambda hwnd: False)
    big = _frame(640, 480)
    monkeypatch.setattr(api, "_grab", lambda src: big)

    payload = api._snap_frame_payload()
    assert api._SNAP["still"] is big, "the session still is the fresh full grab"
    assert api._SNAP["non_live_still"] is False
    assert (payload["width"], payload["height"]) == (640, 480), "the wire form is re-encoded"
    assert payload.get("waiting") is None
    assert payload.get("still") is True
    assert api._snap_frame_payload()["width"] == 640, "and it replays from then on"


def test_no_upgrade_while_the_window_is_still_minimized(sandbox, monkeypatch) -> None:
    _prime_still()
    monkeypatch.setattr(api, "_window_iconic", lambda hwnd: True)

    def boom(src):
        raise AssertionError("must not grab while minimized")

    monkeypatch.setattr(api, "_grab", boom)
    payload = api._snap_frame_payload()
    assert (payload["width"], payload["height"]) == (320, 240), "the DWM still replays untouched"
    assert api._SNAP["non_live_still"] is True


def test_failed_upgrade_keeps_the_old_still(sandbox, monkeypatch) -> None:
    _prime_still()
    monkeypatch.setattr(api, "_window_iconic", lambda hwnd: False)

    def gone(src):
        raise api._SourceMinimized("DWM returned no frame")

    monkeypatch.setattr(api, "_grab", gone)
    payload = api._snap_frame_payload()
    assert payload["ok"] is True and (payload["width"], payload["height"]) == (320, 240)
    assert api._SNAP["non_live_still"] is True, "a failed upgrade retries on the next poll"


def test_upgrade_waits_for_the_restore_animation_to_settle(sandbox, monkeypatch) -> None:
    _prime_still()
    monkeypatch.setattr(api, "_window_iconic", lambda hwnd: False)
    reads = iter([(0, 0, 1000, 500), (0, 0, 1000, 120)])  # still growing mid-restore
    monkeypatch.setattr(api, "_window_rect", lambda hwnd: next(reads))

    def boom(src):
        raise AssertionError("must not grab while the window is still animating")

    monkeypatch.setattr(api, "_grab", boom)
    payload = api._snap_frame_payload()
    assert (payload["width"], payload["height"]) == (320, 240), "the DWM frame replays while the window settles"
    assert api._SNAP["non_live_still"] is True, "the upgrade retries on the next poll"


def test_upgrade_rejects_a_capture_that_raced_the_animation(sandbox, monkeypatch) -> None:
    _prime_still()
    monkeypatch.setattr(api, "_window_iconic", lambda hwnd: False)
    monkeypatch.setattr(api, "_window_rect", lambda hwnd: (0, 0, 1000, 500))
    monkeypatch.setattr(api, "_grab", lambda src: _frame(1000, 160))  # a clipped top band

    payload = api._snap_frame_payload()
    assert (payload["width"], payload["height"]) == (320, 240), "a mismatched grab never becomes the still"
    assert api._SNAP["non_live_still"] is True


def test_upgrade_grabs_where_the_window_is_now(sandbox, monkeypatch) -> None:
    _prime_still()
    monkeypatch.setattr(api, "_window_iconic", lambda hwnd: False)
    monkeypatch.setattr(api, "_window_rect", lambda hwnd: (100, 50, 1100, 550))
    seen = {}

    def grab(src):
        seen.update(src)
        return _frame(1000, 500)

    monkeypatch.setattr(api, "_grab", grab)
    payload = api._snap_frame_payload()
    assert (seen["x"], seen["y"], seen["width"], seen["height"]) == (100, 50, 1000, 500), \
        "the placement rect from snap time is replaced by the window's live frame bounds"
    assert api._SNAP["non_live_still"] is False and payload["width"] == 1000


def test_window_rested_needs_two_steady_reads(sandbox, monkeypatch) -> None:
    reads = iter([(0, 0, 1000, 500), (0, 0, 1000, 500)])
    monkeypatch.setattr(api, "_window_rect", lambda hwnd: next(reads))
    assert api._window_rested(777) is True

    reads = iter([(0, 0, 1000, 500), (0, 0, 1000, 499)])
    monkeypatch.setattr(api, "_window_rect", lambda hwnd: next(reads))
    assert api._window_rested(777) is False
