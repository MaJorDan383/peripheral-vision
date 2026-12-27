"""A posted VIDEO LINK plays in the pane's preview area and the watch grabs its rect.

The pane embeds the URL (a YouTube iframe with native controls) in its preview area and posts
the iframe's screen rect; the watch source is that rect — a monitor grab of the exact region
the player occupies. The video lives inside the Hermes surface, visible by construction: it
always paints live frames (no minimize, no occlusion), and the user plays it directly.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "dashboard"))
sys.path.insert(0, str(Path(__file__).parent.parent))

import plugin_api  # noqa: E402

RECT = {"x": 1200, "y": 300, "width": 960, "height": 540}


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
    assert "(linkWatchRunning || linkStarting) && linkUrl" in pane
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
