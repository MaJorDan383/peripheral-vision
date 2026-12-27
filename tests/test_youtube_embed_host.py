"""Regression test: YouTube links go through Hermes's dedicated embed host
(window.hermesDesktop.getEmbedHostOrigin) so the iframe gets a proper origin
and referer instead of a white cross-origin iframe."""
from pathlib import Path

PLUGIN_DIR = Path(__file__).parent.parent
PANE = PLUGIN_DIR / "desktop" / "plugin.js"


def test_youtube_uses_embedding_host_not_a_raw_iframe() -> None:
    source = PANE.read_text(encoding="utf-8")
    # YouTube produces a direct www.youtube.com/embed URL...
    assert "https://www.youtube.com/embed/" in source
    assert "window.hermesDesktop?.getEmbedHostOrigin" in source
    assert "/youtube/${encodeURIComponent(id)" in source
    # The nocookie fallback is gone; it triggers stricter autoplay/CSP rules (white screen).
    assert "youtube-nocookie.com/embed" not in source
    assert "youtubeEmbedHostUrl" not in source
