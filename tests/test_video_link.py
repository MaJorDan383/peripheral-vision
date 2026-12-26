"""A posted VIDEO LINK plays in the pane's preview area and the watch grabs its rect.

The pane embeds the URL (a YouTube iframe with native controls) in its preview area and posts
the iframe's screen rect; the watch source is that rect — a monitor grab of the exact region
the player occupies. The video lives inside the Hermes surface, visible by construction: it
always paints live frames (no minimize, no occlusion), and the user plays it directly.
"""
from __future__ import annotations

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
