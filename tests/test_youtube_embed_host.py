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


def test_youtube_player_is_a_webview_on_the_embed_session() -> None:
    """Sign-in-required videos: the player must be a <webview> on the app's dedicated
    persistent embed session so the player's own Sign in button works (top-level
    navigation to accounts.google.com) and the sign-in persists. An <iframe> can never
    host a Google sign-in, and its session dies with the page."""
    source = PANE.read_text(encoding="utf-8")
    # the webview branch with the app's reserved embed partition + popup support
    assert "jsx('webview'" in source
    assert "partition: 'persist:hermes-embed'" in source
    assert "allowpopups: true" in source
    # the UA is Electron's honest one (app token stripped) — NOT a forged Chrome UA: Google
    # rejects a UA that claims Chrome while client hints say Chromium (sign-in "insecure browser")
    assert "WEBVIEW_UA" in source
    assert "useragent: WEBVIEW_UA" in source
    assert "navigator.userAgent" in source
    # an explicit embedder Referer so the app's session injector never stamps youtube.com
    # onto the top-level embed load (that yields YouTube Error 152 - "video is unavailable")
    assert "httpreferrer: WEBVIEW_REFERRER" in source
    assert "WEBVIEW_REFERRER" in source
    # only YouTube player URLs take the webview path; everything else keeps the iframe
    assert "isYouTubePlayer" in source
    # sandboxed iframe stays for non-YouTube embeds
    assert "sandbox: 'allow-same-origin allow-scripts allow-presentation'" in source
    # explicit sign-in affordances beside the player
    assert "openYouTubeSignIn" in source and "reloadLinkPlayer" in source
    assert "children: 'Sign in to YouTube'" in source
    # legacy embed-host wrapper links (http://127.0.0.1:<port>/youtube/<id>) unwrap to the
    # direct embed so an already-stored watch also gets the top-level webview player
    assert "directYouTubeEmbed" in source
    assert "https://www.youtube.com/embed/" in source
