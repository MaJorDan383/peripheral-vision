"""Regression test for the desktop's first-party YouTube embed host."""
from pathlib import Path

PLUGIN_DIR = Path(__file__).parent.parent
PANE = PLUGIN_DIR / "desktop" / "plugin.js"


def test_youtube_uses_the_desktop_embed_host_not_the_authenticated_relay() -> None:
    source = PANE.read_text(encoding="utf-8")
    assert "getEmbedHostOrigin" in source
    assert "youtubeEmbedHostUrl" in source
    assert "embed = await youtubeEmbedHostUrl(embed)" in source
