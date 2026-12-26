"""Regression test: YouTube links go to www.youtube.com/embed directly,
never through the unauthenticated relay that returns 401 to iframes."""
from pathlib import Path

PLUGIN_DIR = Path(__file__).parent.parent
PANE = PLUGIN_DIR / "desktop" / "plugin.js"


def test_youtube_uses_direct_embed_not_the_authenticated_relay() -> None:
    source = PANE.read_text(encoding="utf-8")
    # YouTube is routed straight to www.youtube.com/embed (no auth required in an iframe).
    assert "https://www.youtube.com/embed/" in source
    # The nocookie fallback is gone; it triggers stricter autoplay/CSP rules (white screen).
    assert "youtube-nocookie.com/embed" not in source
    # There is no desktop embed-host IPC — it doesn't exist in this Hermes build,
    # so the fall-through would silently emit a raw nocookie URL that won't play.
    assert "getEmbedHostOrigin" not in source
    assert "youtubeEmbedHostUrl" not in source
