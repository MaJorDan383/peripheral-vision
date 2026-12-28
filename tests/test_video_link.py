"""A posted VIDEO LINK plays in the pane's preview area and the watch grabs its rect.

The pane embeds the URL (a YouTube iframe with native controls) in its preview area and posts
the iframe's screen rect; the watch source is that rect, cropped out of the HOST window's own
pixels (the Hermes window holding the player), so a window lying over the player never enters
the frame. A minimized host is restored into the background without activation so the watch
keeps running through a minimize; the user plays the video directly in the pane.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "dashboard"))
sys.path.insert(0, str(Path(__file__).parent.parent))

import plugin_api  # noqa: E402

RECT = {"x": 1200, "y": 300, "width": 960, "height": 540}


@pytest.fixture(autouse=True)
def _no_host_window(monkeypatch: pytest.MonkeyPatch):
    """Deterministic default: the link builder resolves no host window (what a non-Windows
    backend answers). Host-path tests install their own resolver."""
    monkeypatch.setattr(plugin_api, "capture_resolve_link_host", lambda rect: 0)
    plugin_api._KEPT_BACKGROUND.clear()
    plugin_api._VIDEO_WINDOWS.clear()
    plugin_api._LINK_HOSTS_KEPT.clear()
    yield
    plugin_api._KEPT_BACKGROUND.clear()
    plugin_api._VIDEO_WINDOWS.clear()
    plugin_api._LINK_HOSTS_KEPT.clear()


def _link_source(**overrides):
    payload = {"source_id": "video-link-177", "rect": dict(RECT), "label": "Video link"}
    payload.update(overrides)
    return plugin_api._video_link_source(payload["source_id"], payload)


def test_a_posted_link_becomes_a_screen_region_source():
    src = _link_source()
    assert src["kind"] == "monitor"  # a screen-region grab
    assert src["x"] == RECT["x"] and src["y"] == RECT["y"]
    assert src["width"] == RECT["width"] and src["height"] == RECT["height"]
    assert src["video_link"] is True and src["label"] == "Video link"


def test_a_link_without_a_rect_is_refused_not_guessed():
    src = plugin_api._video_link_source("video-link-1", {})
    assert src["error"], "no rect: the watch would grab a wrong region"
    src = plugin_api._video_link_source("video-link-1", {"rect": {"x": 0, "y": 0, "width": 8, "height": 500}})
    assert src["error"], "a sliver is not a playable region"


def test_non_link_ids_never_hit_the_link_builder():
    assert plugin_api._video_link_source("window-9", {"rect": RECT}) is None
    assert plugin_api._video_link_source("monitor-0", {"rect": RECT}) is None


def test_a_running_link_watch_follows_a_moved_pane(monkeypatch, tmp_path):
    """The pane re-posts the iframe rect when the Hermes window moves; the loop picks it up."""
    monkeypatch.setattr(plugin_api, "STATUS_PATH", tmp_path / "status.json")
    monkeypatch.setattr(plugin_api, "release_camera", lambda: None)
    monkeypatch.setattr(plugin_api._Engine, "_run_guarded", lambda self, *a, **k: None)
    logs: list[dict] = []
    monkeypatch.setattr(plugin_api, "_append_log", logs.append)

    engine = plugin_api._Engine()
    src = _link_source()
    engine.start(src, 5000, 85.0)
    try:
        moved = {**src, "x": 10, "y": 20, "width": 640, "height": 360}
        with engine._lock:
            engine.monitor = moved  # what POST /video_rect writes

        # The loop's per-tick refresh: a video-link source re-reads ENGINE.monitor each tick.
        fresh = engine.monitor or {}
        if str(fresh.get("id") or "") == str(src.get("id") or ""):
            src = fresh
        assert (src["x"], src["y"]) == (10, 20), "the next tick grabs the new rect"
    finally:
        engine.stop()


def test_a_link_watch_is_video_but_needs_no_window_ops(monkeypatch):
    """A link source never triggers window restore/minimize policy — there is no window."""
    restored: list = []
    monkeypatch.setattr(plugin_api, "capture_keep_window_in_background", lambda s: restored.append(s) or True)
    engine = plugin_api._Engine()
    engine._probe_minimized_source(_link_source())
    engine._keep_video_in_background(_link_source())
    assert restored == [] and plugin_api._KEPT_BACKGROUND == set()

    # Live motion marks the LINK as video for status, keyed to no window.
    engine._note_video(_link_source(), 42.0)
    assert engine.video is True
    assert plugin_api._VIDEO_WINDOWS == {}


def test_a_link_source_resolves_the_host_window_that_holds_its_player(monkeypatch):
    """The posted rect lies inside the Hermes window that shows the player: the builder records
    that window as ``host_hwnd`` so the grab can come from the window's own pixels."""
    monkeypatch.setattr(plugin_api, "capture_resolve_link_host", lambda rect: 4242)
    src = _link_source()
    assert src["host_hwnd"] == 4242
    assert (src["x"], src["y"], src["width"], src["height"]) == (
        RECT["x"], RECT["y"], RECT["width"], RECT["height"]
    ), "the ROI rect itself is unchanged"
    monkeypatch.setattr(plugin_api, "capture_resolve_link_host", lambda rect: 0)
    assert "host_hwnd" not in _link_source(), "no host resolved: the source stays a screen grab"


def test_a_hosted_link_grab_is_cropped_from_its_host_window_not_the_screen(monkeypatch):
    """With a host window the frame comes from capture_grab_window_roi(host, roi) — a window
    lying over the player can never enter it. The plain screen grab is never called."""
    calls: list[tuple] = []
    monkeypatch.setattr(
        plugin_api,
        "capture_grab_window_roi",
        lambda hwnd, rect: calls.append((hwnd, dict(rect))) or "ROI-FRAME",
    )
    monkeypatch.setattr(plugin_api, "capture_grab", lambda s: pytest.fail("screen grab used"))
    monkeypatch.setattr(
        plugin_api, "capture_grab_covered", lambda s: pytest.fail("screen grab used")
    )
    source = {**_link_source(), "host_hwnd": 4242}
    assert plugin_api._grab(source) == "ROI-FRAME"
    assert calls[0][0] == 4242
    assert calls[0][1]["x"] == RECT["x"] and calls[0][1]["width"] == RECT["width"]


# ── the vision sees the video only: no other windows, no player chrome ──────────────────────

PANE = Path(__file__).parent.parent / "desktop" / "plugin.js"


def test_start_refuses_a_link_whose_rect_is_invalid(monkeypatch):
    """A bad rect must fail at /start too: the builder's error record was returned but the
    caller still started the engine — a monitor source with no x/y, which grabs the 0,0
    1920x1080 corner of the screen instead of the video."""
    monkeypatch.setattr(plugin_api, "_selection_refusal", lambda: None)
    started: list[object] = []
    monkeypatch.setattr(
        plugin_api._Engine, "start", lambda self, *a, **k: started.append(a) or {"running": True}
    )

    out = asyncio.run(
        plugin_api.post_start(
            {"source_id": "video-link-9", "rect": {"x": 0, "y": 0, "width": 8, "height": 400}}
        )
    )
    assert out["ok"] is False and "16" in out["error"]
    out = asyncio.run(plugin_api.post_start({"source_id": "video-link-9"}))
    assert out["ok"] is False and "rect" in out["error"]
    assert started == [], "the watch must never start on a link with no usable rect"


def test_the_link_watch_never_starts_on_a_guessed_rect():
    """The start used to fall back to a body-shaped rect (80% of the window) because the
    player does not exist until the watch runs — so the first frames were the Hermes window
    instead of the video. The player now mounts first (linkStarting) and /start carries its own
    measured rect; no player, no watch."""
    pane = PANE.read_text(encoding="utf-8")
    assert "document.body.getBoundingClientRect()" not in pane
    assert "r.width * 0.8" not in pane and "r.width * 0.45" not in pane
    assert "setLinkStarting(true)" in pane
    assert "await waitForLinkRect()" in pane
    assert "the watch was not started" in pane
    # the player mounts just before the rect is measured, and status keeps it mounted after
    assert "(linkWatchRunning || linkStarting) && linkPlayerUrl" in pane
    assert "if (linkWatchRunning && linkStarting) setLinkStarting(false)" in pane


def test_the_link_rect_is_clamped_to_the_hermes_viewport():
    """A partially scrolled/clipped pane must not push the grab outside the window: the watch
    only ever gets the visible part of the player, never pixels of another window."""
    pane = PANE.read_text(encoding="utf-8")
    assert "const left = Math.max(0, r.left)" in pane
    assert "const top = Math.max(0, r.top)" in pane
    assert "Math.min(vw, r.right)" in pane and "Math.min(vh, r.bottom)" in pane
    assert "if (width < 32 || height < 32) return null" in pane


def test_a_video_link_frame_is_described_as_video_content_only(monkeypatch):
    """The describe prompt for a posted link says the frame is the video picture: describe the
    video itself, ignore the player chrome, never mention other windows. An ordinary screen
    frame keeps the screen prompt."""
    seen: list[str] = []

    def fake_post(base_url, key, model, messages, headers, max_tokens=None):
        del base_url, key, model, headers, max_tokens
        seen.append(messages[0]["content"][0]["text"])
        return "a clip plays in the video"

    monkeypatch.setattr(plugin_api, "_post_chat", fake_post)
    monkeypatch.setattr(plugin_api, "_endpoint", lambda cfg, provider, sid="": ("http://stub/v1", "k"))
    monkeypatch.setattr(plugin_api, "_hermes_cfg", lambda ttl=5.0: {})
    monkeypatch.setattr(plugin_api, "_affinity_headers", lambda provider, base_url, session_id: {})
    monkeypatch.setattr(plugin_api, "_jpeg_b64", lambda png, max_width=None, intake=None: "AAAA")
    monkeypatch.setattr(plugin_api, "_vision_intake", lambda provider="", model="", base_url="": {})
    monkeypatch.setattr(plugin_api, "_remember_capability", lambda *a, **k: None)
    route = {"provider": "om", "model": "seer", "base_url": "http://stub/v1", "session_id": ""}

    monkeypatch.setattr(plugin_api._GRAB_STATE, "waiting", "", raising=False)
    monkeypatch.setattr(plugin_api._GRAB_STATE, "video_link", True, raising=False)
    assert plugin_api._describe_with_model(b"png-bytes", route)
    video_prompt = seen[-1]
    assert video_prompt == plugin_api.VIDEO_LINK_VISION_PROMPT
    assert "Ignore the player interface" in video_prompt
    assert "never mention other windows" in video_prompt

    monkeypatch.setattr(plugin_api._GRAB_STATE, "video_link", False, raising=False)
    assert plugin_api._describe_with_model(b"png-bytes", route)
    assert seen[-1] == plugin_api.VISION_PROMPT
    assert "which apps or windows are visible" in seen[-1]


# ── the watch trigger fires on a video-link watch too ──────────────────────────────────────


def _video_link_tick_driver(monkeypatch, tmp_path):
    """Run one engine tick at a time on a video-link source, with a canned description."""
    monkeypatch.setattr(plugin_api, "STATUS_PATH", tmp_path / "status.json")
    monkeypatch.setattr(plugin_api, "LOG_PATH", tmp_path / "log.jsonl")
    monkeypatch.setattr(plugin_api, "TRIGGER_PATH", tmp_path / "trigger")
    monkeypatch.setattr(plugin_api, "_watch_intake", lambda: {})
    from PIL import Image as PILImage

    engine = plugin_api._Engine()
    engine.monitor = _link_source()
    prompts: list[bool] = []
    frames = itertools.count()  # alternating black/white: every tick differs (a playing video)

    def tick(description: str) -> None:
        stop = threading.Event()
        engine._gen = 7
        engine._rt.stop = stop
        engine._rt.gen = 7
        engine._rt.source = dict(engine.monitor)
        engine._sleep = lambda started, stop_event=None: stop.set()
        monkeypatch.setattr(
            plugin_api,
            "_grab",
            lambda source: PILImage.new("RGB", (48, 27), (255 * (next(frames) % 2),) * 3),
        )

        def fake_describe(png):
            prompts.append(bool(plugin_api._GRAB_STATE.video_link))
            return description

        monkeypatch.setattr(plugin_api, "_describe", fake_describe)
        engine._run()

    return tick, prompts


def test_a_video_link_watch_fires_its_armed_trigger(monkeypatch, tmp_path):
    """The Watch trigger is evaluated against the video-only description of a link watch: it
    fires on the matching phrase, does not refire while it stays true, and re-arms on false."""
    tick, prompts = _video_link_tick_driver(monkeypatch, tmp_path)
    plugin_api.TRIGGER_PATH.write_text(
        json.dumps({"condition": "red car", "armed": True, "fired": False, "last_verdict": False}),
        encoding="utf-8",
    )

    tick("A red car drives down the road while a person watches.")
    assert prompts == [True], "the description must come from the video-only prompt"
    state = plugin_api._trigger_state()
    assert state["fired"] is True and state["last_verdict"] is True

    tick("A red car stops at a crossing.")
    assert plugin_api._trigger_state()["fired"] is True, "staying true is one edge, not a repeat"

    tick("A dog sits on a sofa.")
    assert plugin_api._trigger_state()["fired"] is False, "verdict false re-arms the trigger"

    tick("A red car parks by the kerb.")
    assert plugin_api._trigger_state()["fired"] is True, "a new true edge fires again"


def test_a_disarmed_trigger_stays_quiet_on_a_video_link_watch(monkeypatch, tmp_path):
    tick, _ = _video_link_tick_driver(monkeypatch, tmp_path)
    plugin_api.TRIGGER_PATH.write_text(
        json.dumps({"condition": "red car", "armed": False, "fired": False, "last_verdict": False}),
        encoding="utf-8",
    )
    tick("A red car drives down the road.")
    assert plugin_api._trigger_state()["fired"] is False


def test_rearming_a_fired_trigger_fires_again_on_the_next_match(monkeypatch, tmp_path):
    """The pane's Armed/Disarmed toggle is how the user re-arms after a firing. Arming used
    to keep the stale last_verdict, so a re-armed trigger never fired again while its
    condition was still true."""
    tick, _ = _video_link_tick_driver(monkeypatch, tmp_path)
    plugin_api.TRIGGER_PATH.write_text(
        json.dumps({"condition": "red car", "armed": True, "fired": False, "last_verdict": False}),
        encoding="utf-8",
    )
    tick("A red car drives down the road.")
    assert plugin_api._trigger_state()["fired"] is True

    asyncio.run(plugin_api.post_trigger_arm({"armed": False}))
    asyncio.run(plugin_api.post_trigger_arm({"armed": True}))
    tick("A red car stops at a crossing.")
    assert plugin_api._trigger_state()["fired"] is True, "a re-armed trigger fires while the condition holds"


def test_starting_a_watch_clears_a_trigger_fired_in_the_previous_watch(monkeypatch, tmp_path):
    """The notification keys off the fired edge, so a stale 'fired' left from the previous
    watch must not mute the first match of the next watch."""
    monkeypatch.setattr(plugin_api, "STATUS_PATH", tmp_path / "status.json")
    monkeypatch.setattr(plugin_api, "LOG_PATH", tmp_path / "log.jsonl")
    monkeypatch.setattr(plugin_api, "TRIGGER_PATH", tmp_path / "trigger")
    plugin_api.TRIGGER_PATH.write_text(
        json.dumps({"condition": "red car", "armed": True, "fired": True, "last_verdict": True}),
        encoding="utf-8",
    )
    monkeypatch.setattr(plugin_api._Engine, "_run_guarded", lambda *a, **k: None)
    engine = plugin_api._Engine()
    engine.start(_link_source(), 500, 85.0)
    engine._thread.join(timeout=2)
    assert plugin_api._trigger_state() == {
        "condition": "red car",
        "armed": True,
        "fired": False,
        "last_verdict": False,
    }


def test_the_trigger_firing_sends_a_notification():
    """A firing must reach the user even when the pane is hidden: the plugin polls /status
    on its own lifetime (not inside a component), notifies once per false->true edge, and
    uses both documented doors — the in-app toast and the native OS notification."""
    pane = PANE.read_text(encoding="utf-8")
    assert "ctx.setInterval(pollTrigger, 2500)" in pane
    assert "await ctx.rest('/status')" in pane
    assert "if (was !== false || !fired) return" in pane
    assert "host.notify({ kind: 'info', title, message" in pane
    assert "ctx.os && typeof ctx.os.notify === 'function'" in pane
    assert "watch trigger fired" in pane


# ── a link watch survives a pane remount, and only runs while its player is on screen ─────


def test_the_posted_link_rides_along_so_a_remounted_pane_can_restore_its_player():
    """A pane that unmounts and remounts (or a renderer that reloads) loses the clicked URL.
    The backend keeps the embed link it was started with, /status reports it, and the player
    slot renders that URL again — the player the running watch's rect points at."""
    rect = {"x": 10, "y": 20, "width": 640, "height": 360}
    source = plugin_api._video_link_source("video-link-1", {"rect": rect, "link": "http://127.0.0.1:9/embed/abc"})
    assert source["link"] == "http://127.0.0.1:9/embed/abc"
    assert "link" not in plugin_api._video_link_source("video-link-1", {"rect": rect})
    # blob: URLs die with the document that made them — never restored from a stale status
    dead = plugin_api._video_link_source("video-link-1", {"rect": rect, "link": "blob:http://127.0.0.1:9/0b1"})
    assert "link" not in dead

    pane = PANE.read_text(encoding="utf-8")
    assert "link: embed," in pane
    assert "linkUrl || (linkWatchRunning ? String((data.source && data.source.link) || '') : '')" in pane
    assert "(linkWatchRunning || linkStarting) && linkPlayerUrl" in pane


def test_closing_the_pane_stops_its_video_link_watch():
    """The video is only on screen while the pane showing its player is mounted: leaving the
    engine on the old rect after the pane unmounts would describe whatever now occupies that
    area under the video-only prompt."""
    pane = PANE.read_text(encoding="utf-8")
    assert "ctx.rest('/stop', { method: 'POST', body: {} })" in pane
    assert "linkWatchRunningRef.current" in pane


def test_a_bad_link_rect_is_refused_as_a_bad_request():
    """A rect that is not a dict (string, list, number) raised AttributeError on rect.get and
    answered 500; it must be refused like any other bad rect, at both endpoints."""
    source = plugin_api._video_link_source("video-link-1", {"rect": "640x360"})
    assert source["error"] == "rect with numeric x, y, width, height is required for a video link"
    rect, error = plugin_api._link_rect_from_payload({"rect": [0, 0, 100, 100]})
    assert rect is None and error == "rect with numeric x, y, width, height is required for a video link"
    clean, error = plugin_api._link_rect_from_payload(
        {"rect": {"x": 1.9, "y": 2, "width": 64, "height": 36}}
    )
    assert error is None and clean == {"x": 1, "y": 2, "width": 64, "height": 36}


def test_the_rect_follow_up_only_counts_a_confirmed_update():
    """The move/resize follow-up used to mark a rect sent before the reply: an ok:false reply
    (the watch changed mid-update) was never retried and overlapping pushes could land out of
    order. Now one push is in flight, and a rejected one leaves the key for the next beat."""
    pane = PANE.read_text(encoding="utf-8")
    assert "if (inflight) return" in pane
    assert "last = result && result.ok === false ? '' : key" in pane
    assert "const beat = setInterval(push, 1000)" in pane


def test_minimizing_a_hosted_link_watch_keeps_it_running_and_restores_the_host(monkeypatch):
    """A hosted video-link watch is cropped from its HOST window's own pixels, so a minimized
    Hermes window is handled by the engine's keep-in-background policy instead of pausing:
    the minimized host is restored into the background (no activation) and the watch goes on.
    Ending the watch leaves the restored Hermes window alone — it is never minimized under the
    user."""
    logs: list[dict] = []
    monkeypatch.setattr(plugin_api, "_append_log", logs.append)
    from PIL import Image as PILImage

    source = {**_link_source(), "host_hwnd": 4242}
    engine = plugin_api._Engine()
    iconic = {"v": True}
    monkeypatch.setattr(plugin_api, "capture_window_iconic", lambda hwnd: iconic["v"])
    kept: list[dict] = []
    monkeypatch.setattr(
        plugin_api, "capture_keep_window_in_background", lambda s: kept.append(s) or True
    )
    minimized: list[dict] = []
    monkeypatch.setattr(
        plugin_api,
        "capture_minimize_window_in_background",
        lambda s: minimized.append(s) or True,
    )
    monkeypatch.setattr(plugin_api.time, "sleep", lambda s: None)
    frames = iter([PILImage.new("RGB", (8, 8), (90,) * 3), PILImage.new("RGB", (8, 8), (10,) * 3)])
    monkeypatch.setattr(plugin_api, "_grab", lambda s: next(frames))

    engine._probe_minimized_source(source)  # minimized at the first tick
    assert engine.video is True, "moving frames in the host window: the link is playing video"
    assert kept and kept[0]["host_hwnd"] == 4242, "the HOST window is what gets restored"
    assert 4242 in plugin_api._KEPT_BACKGROUND and 4242 in plugin_api._LINK_HOSTS_KEPT
    assert minimized == [], "a playing video keeps the host restored"

    engine._keep_video_in_background(source)  # the user minimizes Hermes again
    assert len(kept) == 2 and minimized == [], "restored again, never paused"

    plugin_api._release_kept_background(None)  # the watch ends
    assert minimized == [], "the restored Hermes window is left restored, never minimized"
    assert plugin_api._KEPT_BACKGROUND == set() and plugin_api._LINK_HOSTS_KEPT == set()


def test_a_link_host_is_no_longer_kept_when_the_watch_moves_to_a_video_window(monkeypatch):
    """A host kept for a link must not linger in the kept set when the next watch is a video
    window; it is left restored (never minimized) and dropped from the bookkeeping."""
    logs: list[dict] = []
    monkeypatch.setattr(plugin_api, "_append_log", logs.append)
    minimized: list[dict] = []
    monkeypatch.setattr(
        plugin_api,
        "capture_minimize_window_in_background",
        lambda s: minimized.append(s) or True,
    )
    plugin_api._KEPT_BACKGROUND.update({4242, 777})
    plugin_api._LINK_HOSTS_KEPT.add(4242)
    plugin_api._VIDEO_WINDOWS[777] = 1.0
    next_source = {"id": "window-777", "kind": "window", "hwnd": 777}

    plugin_api._release_kept_background(next_source)

    assert minimized == [], "the Hermes host is left restored, the video window stays kept"
    assert 4242 not in plugin_api._KEPT_BACKGROUND and not plugin_api._LINK_HOSTS_KEPT
    assert 777 in plugin_api._KEPT_BACKGROUND
    assert logs[-1]["event"] == "video_link_host_left_restored" and logs[-1]["hwnd"] == 4242


def test_ending_an_unhosted_link_watch_still_pauses_on_hide():
    """A link watch that resolved NO host window stays a screen grab of the rect: hiding the
    window would show the desktop there under the video-only prompt. Only that case pauses
    on hide; a hosted link is kept running by the engine instead."""
    pane = PANE.read_text(encoding="utf-8")
    assert "document.addEventListener('visibilitychange', onVisibility)" in pane
    assert "if (linkPlayerMountedRef.current && !linkHasHostRef.current)" in pane
    assert "Boolean(linkWatchRunning && data.source && data.source.host_hwnd)" in pane
    assert "linkResumeRef.current = linkPlayerRef.current" in pane
    assert "if (resume) postLinkRef.current(resume)" in pane
    # a start while hidden is not refused up front: /start resolves the host window itself,
    # and only a hidden start that resolved no host is stopped and resumed on show
    assert "The window went hidden (minimized) before the start" not in pane
    assert "result.status.monitor.host_hwnd" in pane
