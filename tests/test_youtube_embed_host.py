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


def test_the_watch_button_never_passes_the_click_event_as_the_url() -> None:
    """onClick: postLink handed the React synthetic event in as resolvedUrl, so the iframe
    src became an event object ('[object Object]') — a blank white box for every link."""
    source = PANE.read_text(encoding="utf-8")
    assert "onClick: postLink," not in source
    assert "onClick: () => postLink()," in source
    # postLink also ignores a non-string argument and falls back to the input text.
    assert "typeof resolvedUrl === 'string'" in source


def test_iframe_attributes_match_hermes_own_embed() -> None:
    """Hermes's own YouTube component uses no sandbox and strict-origin-when-cross-origin;
    the plugin iframe must match it so the embed host wrapper can play the video."""
    source = PANE.read_text(encoding="utf-8")
    assert "sandbox: 'allow-same-origin allow-scripts'" not in source
    assert "referrerPolicy: 'no-referrer'" not in source
    assert "referrerPolicy: 'strict-origin-when-cross-origin'" in source
