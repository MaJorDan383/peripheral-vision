"""The watch's video-window policy: keep a playing video's window in the BACKGROUND.

A MINIMIZED window serves only its frozen DWM thumbnail, so a video playing in it reads as a
still/blur for as long as the watch runs. A window restored into the background (never
activated, never in front) keeps painting live frames while any part of it is on screen. So:

* a watched window whose live frames MOVE is remembered as a video window;
* a minimized watched video window is restored into the background (SW_SHOWNOACTIVATE, placed
  directly behind the foreground window) and LEFT restored;
* a minimized watched window seen for the first time is probed once — restored briefly, two
  frames compared — and kept restored only when it is playing video;
* it is minimized again (SW_SHOWMINNOACTIVE) only when the watch leaves video: switching to a
  non-video source, or stopping.

No call here may activate a window.
"""
from __future__ import annotations

import ctypes
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "dashboard"))
sys.path.insert(0, str(Path(__file__).parent.parent))

import plugin_api  # noqa: E402

dashboard = Path(__file__).parent.parent / "dashboard"
sys.path.insert(0, str(dashboard))
import capture_windows as cw  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_video_state(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        plugin_api, "STATUS_PATH", Path(__file__).parent / "status_unused.json"
    ) if False else None
    plugin_api._KEPT_BACKGROUND.clear()
    plugin_api._VIDEO_WINDOWS.clear()
    plugin_api._LINK_HOSTS_KEPT.clear()
    yield
    plugin_api._KEPT_BACKGROUND.clear()
    plugin_api._VIDEO_WINDOWS.clear()
    plugin_api._LINK_HOSTS_KEPT.clear()


class _FakeUser32:
    """Minimal window-state machine: IsIconic / ShowWindow / SetWindowPos / GetForegroundWindow."""

    def __init__(self, iconic: bool, fg: int = 55) -> None:
        self.iconic = iconic
        self.fg = fg
        self.shows: list[tuple[int, int]] = []
        self.positions: list[tuple] = []

    def IsWindow(self, handle):
        return True

    def IsIconic(self, handle):
        return self.iconic

    def ShowWindow(self, handle, cmd):
        self.shows.append((int(handle.value), int(cmd)))
        if int(cmd) == 4:  # SW_SHOWNOACTIVATE
            self.iconic = False
        elif int(cmd) == 7:  # SW_SHOWMINNOACTIVE
            self.iconic = True
        return True

    def GetForegroundWindow(self):
        return self.fg

    def SetWindowPos(self, hwnd, after, x, y, cx, cy, flags):
        self.positions.append(
            (int(hwnd.value), int(after.value) if after is not None else None, int(flags))
        )
        return True

    def SetForegroundWindow(self, handle):  # a policy must NEVER do this
        pytest.fail("keeping a video window in the background must never activate it")


def _install(monkeypatch, user32) -> None:
    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(user32=user32, gdi32=SimpleNamespace(), kernel32=SimpleNamespace()),
        raising=False,
    )


# ── capture_windows: restore into the background / minimize again ─────────────────────────────


def test_a_minimized_window_is_restored_into_the_background_and_left_restored(monkeypatch):
    fake = _FakeUser32(iconic=True)
    _install(monkeypatch, fake)
    monkeypatch.setattr(cw, "_restored_window_ready", lambda hwnd, timeout=2.5: True)

    assert cw.window_to_background(21) is True

    assert fake.shows == [(21, 4)], "SW_SHOWNOACTIVATE restore, and NOT re-minimized"
    hwnd, after, flags = fake.positions[0]
    assert hwnd == 21 and after == 55, "placed directly behind the foreground window"
    assert flags & 0x0010, "SWP_NOACTIVATE: no focus change"
    assert flags & 0x0001 and flags & 0x0002, "no move, no resize"
    assert not fake.iconic, "the window stays restored so it can keep painting"


def test_a_window_already_in_the_background_is_left_alone(monkeypatch):
    fake = _FakeUser32(iconic=False)
    _install(monkeypatch, fake)

    assert cw.window_to_background(21) is False
    assert fake.shows == [] and fake.positions == [], "no churn on a restored window"


def test_a_restored_window_is_minimized_again_without_activation(monkeypatch):
    fake = _FakeUser32(iconic=False)
    _install(monkeypatch, fake)

    assert cw.window_to_minimized(21) is True
    assert fake.shows == [(21, 7)], "SW_SHOWMINNOACTIVE — background minimize"
    assert fake.iconic

    assert cw.window_to_minimized(21) is False, "already minimized: nothing to do"
    assert fake.shows == [(21, 7)]


def test_the_backend_exposes_the_pair_for_windows_but_not_other_kinds(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(cw, "window_to_background", lambda hwnd: calls.append(("bg", hwnd)) or True)
    monkeypatch.setattr(cw, "window_to_minimized", lambda hwnd: calls.append(("min", hwnd)) or True)
    be = cw.WindowsCapture()

    assert be.keep_window_in_background({"kind": "window", "hwnd": 9}) is True
    assert be.minimize_window_in_background({"kind": "window", "hwnd": 9}) is True
    assert be.keep_window_in_background({"kind": "monitor", "id": "monitor-0"}) is False
    assert calls == [("bg", 9), ("min", 9)]


# ── engine: video detection ───────────────────────────────────────────────────────────────────

WINDOW = {"id": "window-31", "kind": "window", "hwnd": 31, "label": "YouTube"}


def _logs(monkeypatch) -> list[dict]:
    entries: list[dict] = []
    monkeypatch.setattr(plugin_api, "_append_log", entries.append)
    return entries


def test_live_frames_that_move_mark_the_window_as_video(monkeypatch):
    logs = _logs(monkeypatch)
    engine = plugin_api._Engine()

    engine._note_video(WINDOW, 97.0)  # a still page: nothing moving
    assert engine.video is False and 31 not in plugin_api._VIDEO_WINDOWS

    engine._note_video(WINDOW, 42.0)  # video frames move
    assert engine.video is True and 31 in plugin_api._VIDEO_WINDOWS
    assert [e["event"] for e in logs] == ["video_window_detected"]

    engine._note_video(WINDOW, 35.0)  # still the same video: no second log line
    assert [e["event"] for e in logs] == ["video_window_detected"]


def test_a_frozen_thumbnail_or_non_window_says_nothing_about_video(monkeypatch):
    _logs(monkeypatch)
    engine = plugin_api._Engine()

    engine._note_video(WINDOW, None)
    engine._note_video({"kind": "monitor", "id": "monitor-0"}, 10.0)
    assert engine.video is False


# ── engine: keep the minimized video window restored in the background ────────────────────────


def test_a_minimized_video_window_is_restored_into_the_background_once(monkeypatch):
    logs = _logs(monkeypatch)
    engine = plugin_api._Engine()
    engine.video = True
    iconic = {"v": True}
    monkeypatch.setattr(plugin_api, "capture_window_iconic", lambda hwnd: iconic["v"])
    kept: list[dict] = []
    monkeypatch.setattr(
        plugin_api, "capture_keep_window_in_background", lambda source: kept.append(source) or True
    )
    minimized: list[dict] = []
    monkeypatch.setattr(
        plugin_api,
        "capture_minimize_window_in_background",
        lambda source: minimized.append(source) or True,
    )

    engine._keep_video_in_background(WINDOW)
    assert kept == [WINDOW] and minimized == [], "restored into the background, NOT re-minimized"
    assert plugin_api._KEPT_BACKGROUND == {31}
    assert [e["event"] for e in logs] == ["video_window_kept_background"]

    iconic["v"] = False  # next tick: the window is still restored — no repeat call
    engine._keep_video_in_background(WINDOW)
    assert kept == [WINDOW]

    # the USER minimizes it anyway: the policy restores it again on the next tick
    iconic["v"] = True
    engine._keep_video_in_background(WINDOW)
    assert len(kept) == 2, "a kept window the user minimized is restored again"
    assert logs[-1]["again"] is True


def test_a_minimized_non_video_window_is_left_minimized(monkeypatch):
    _logs(monkeypatch)
    engine = plugin_api._Engine()
    monkeypatch.setattr(plugin_api, "capture_window_iconic", lambda hwnd: True)
    monkeypatch.setattr(
        plugin_api, "capture_keep_window_in_background", lambda source: pytest.fail("no video")
    )

    engine._keep_video_in_background(WINDOW)
    assert plugin_api._KEPT_BACKGROUND == set()


# ── engine: minimize again ONLY when leaving video ────────────────────────────────────────────


def _release_calls(monkeypatch):
    minimized: list[dict] = []
    monkeypatch.setattr(
        plugin_api,
        "capture_minimize_window_in_background",
        lambda source: minimized.append(source) or True,
    )
    return minimized


def test_switching_to_a_non_video_source_minimizes_the_kept_video_window_again(monkeypatch):
    _logs(monkeypatch)
    minimized = _release_calls(monkeypatch)
    plugin_api._KEPT_BACKGROUND.add(31)

    plugin_api._release_kept_background({"kind": "window", "hwnd": 44, "id": "window-44"})

    assert minimized == [{"kind": "window", "hwnd": 31}]
    assert plugin_api._KEPT_BACKGROUND == set()


def test_switching_to_another_video_window_leaves_the_first_one_in_the_background(monkeypatch):
    _logs(monkeypatch)
    minimized = _release_calls(monkeypatch)
    plugin_api._KEPT_BACKGROUND.add(31)
    plugin_api._VIDEO_WINDOWS[44] = 1.0

    plugin_api._release_kept_background({"kind": "window", "hwnd": 44, "id": "window-44"})

    assert minimized == [], "another video source: the old video window stays restored"
    assert plugin_api._KEPT_BACKGROUND == {31}


def test_stopping_the_watch_minimizes_the_kept_video_window_again(monkeypatch):
    _logs(monkeypatch)
    minimized = _release_calls(monkeypatch)
    plugin_api._KEPT_BACKGROUND.add(31)

    plugin_api._release_kept_background(None)

    assert minimized == [{"kind": "window", "hwnd": 31}]
    assert plugin_api._KEPT_BACKGROUND == set()


def test_start_releases_for_the_new_source_and_stop_releases_for_none(monkeypatch, tmp_path):
    _logs(monkeypatch)
    monkeypatch.setattr(plugin_api, "STATUS_PATH", tmp_path / "status.json")
    monkeypatch.setattr(plugin_api, "release_camera", lambda: None)
    monkeypatch.setattr(plugin_api._Engine, "_run_guarded", lambda self, *a, **k: None)
    released: list = []
    monkeypatch.setattr(plugin_api, "_release_kept_background", released.append)

    engine = plugin_api._Engine()
    engine.start(WINDOW, 5000, 85.0)
    engine._thread.join(timeout=2)
    engine.stop()

    assert released == [WINDOW, None], "start decides for the new source; stop releases for good"


# ── engine: probing a minimized window on the first tick ─────────────────────────────────────


def _engine_for_probe(monkeypatch, frames_in, *, restore=True):
    """A probe engine whose grabs replay ``frames_in`` (None entries keep the last frame)."""
    _logs(monkeypatch)
    engine = plugin_api._Engine()
    monkeypatch.setattr(plugin_api, "capture_window_iconic", lambda hwnd: True)
    monkeypatch.setattr(
        plugin_api, "capture_keep_window_in_background", lambda source: restore
    )
    minimized: list[dict] = []
    monkeypatch.setattr(
        plugin_api,
        "capture_minimize_window_in_background",
        lambda source: minimized.append(source) or True,
    )
    frames = iter(frames_in)
    last: list = [None]

    def grab(_source):
        nxt = next(frames, None)
        if nxt is not None:
            last[0] = nxt
        return last[0]

    monkeypatch.setattr(plugin_api, "_grab", grab)
    return engine, minimized


class _Still:
    """A frame whose pixels never change."""

    size = (8, 8)

    def __init__(self, value: int) -> None:
        self.value = value

    def convert(self, mode):
        return self


class _Moving(_Still):
    pass


def _frame(value: int):
    from PIL import Image

    return Image.new("RGB", (8, 8), (value, value, value))


def test_a_minimized_window_showing_video_is_detected_and_kept_restored(monkeypatch):
    # one settle frame, then the first compared pair already moves: early exit
    engine, minimized = _engine_for_probe(
        monkeypatch, [_frame(90), _frame(10), _frame(240)]
    )
    monkeypatch.setattr(plugin_api.time, "sleep", lambda s: None)

    engine._probe_minimized_source(WINDOW)

    assert engine.video is True, "live frames that move within the probe: this is video"
    assert plugin_api._KEPT_BACKGROUND == {31}
    assert minimized == [], "detected as video: the window STAYS restored in the background"


def test_a_minimized_window_detects_video_only_on_a_later_pair(monkeypatch):
    # the first pair is a low-motion stretch (90 vs 92 reads as still at 64x64); the second
    # compared pair is a real scene change
    engine, minimized = _engine_for_probe(
        monkeypatch, [_frame(90), _frame(90), _frame(92), _frame(240)]
    )
    monkeypatch.setattr(plugin_api.time, "sleep", lambda s: None)

    engine._probe_minimized_source(WINDOW)

    assert engine.video is True, "a video is not missed for having a still opening"
    assert plugin_api._KEPT_BACKGROUND == {31} and minimized == []


def test_a_minimized_static_page_is_probed_and_minimized_again(monkeypatch):
    engine, minimized = _engine_for_probe(
        monkeypatch, [_frame(90), _frame(90), _frame(90), _frame(90)]
    )
    monkeypatch.setattr(plugin_api.time, "sleep", lambda s: None)

    engine._probe_minimized_source(WINDOW)

    assert engine.video is False
    assert plugin_api._KEPT_BACKGROUND == set()
    assert minimized == [WINDOW], "a still page goes straight back to minimized"


def test_the_probe_runs_once_per_watch_and_not_on_a_restored_window(monkeypatch):
    engine, _ = _engine_for_probe(monkeypatch, [_frame(10), _frame(240)])
    monkeypatch.setattr(plugin_api.time, "sleep", lambda s: None)
    grabs: list[dict] = []
    monkeypatch.setattr(plugin_api, "_grab", lambda source: grabs.append(source) or _frame(10))
    monkeypatch.setattr(plugin_api, "capture_window_iconic", lambda hwnd: False)

    engine._probe_minimized_source(WINDOW)
    engine._probe_minimized_source(WINDOW)
    assert grabs == [] and engine._video_probed is True, "a restored window is not probed"
    assert plugin_api._KEPT_BACKGROUND == set()
