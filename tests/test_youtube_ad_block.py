"""Ad-blocking for the YouTube player webview.

The pane renders a YouTube link as a <webview> (a real top-level guest on the
app's embed session). Because the webview tag exposes host-side insertCSS /
executeJavaScript and fires dom-ready per guest document, the pane injects a
tiny ad-blocker into the player page: CSS hides the overlay/banner ad
containers and a small poller clicks "Skip" when it appears and fast-forwards
unskippable video ads. No filter lists, no proxy, no extension.

Two layers of coverage, matching the suite's conventions:
  * source assertions pin the wiring (the constants exist, the effect injects
    through the webview APIs on dom-ready, and the fast-forward is gated on the
    definitive ad-showing class so the main video is never seeked by mistake);
  * a node harness drives the *real* injected script against a mocked DOM and a
    controllable clock, proving the skip / fast-forward / no-seek behaviour.

Skipped cleanly when node is unavailable, so the suite still runs on a bare
interpreter.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).parent.parent
PANE = PLUGIN_DIR / "desktop" / "plugin.js"

HARNESS = r"""
const fs = require('fs'), vm = require('vm')
const src = fs.readFileSync(process.argv[2], 'utf8')
const m = src.match(/const YT_AD_BLOCK_JS = `\r?\n([\s\S]*?)\r?\n`/)
if (!m) { console.log('FAIL  could not lift YT_AD_BLOCK_JS out of the pane'); process.exit(1) }
const adjs = m[1]

let now = 1000
let intervals = []

function makeEnv(state) {
  const elements = {
    '.ytp-ad-skip-button-modern': state.skipButton || null,
    '.ytp-ad-skip-button': null,
    '.ytp-ad-skip-button-container button': null,
    '.html5-video-player.ad-showing': state.adShowing || null,
    '.ad-showing': state.adShowing || null,
    'video.html5-main-video': state.video || null,
  }
  const document = {
    querySelector(sel) { return Object.prototype.hasOwnProperty.call(elements, sel) ? elements[sel] : null }
  }
  const window = {}
  let seeks = 0
  const video = state.video
  if (video) {
    Object.defineProperty(video, 'currentTime', {
      get() { return this._ct || 0 },
      set(v) { this._ct = v; seeks++ },
      configurable: true
    })
  }
  const ctx = {
    window, document,
    Date: { now: () => now },
    isFinite,
    setInterval(fn, ms) { intervals.push({ fn, ms }); return intervals.length },
    console
  }
  vm.createContext(ctx)
  return { ctx, seeks: () => seeks }
}

const out = []
const check = (label, ok, detail = '') => out.push([label, !!ok, detail])

// S1: skippable ad — a Skip button is present; click it, never seek.
{
  intervals = []; now = 1000
  let clicked = 0
  const skip = { click() { clicked++ } }
  const video = { duration: 120 }
  const { ctx, seeks } = makeEnv({ skipButton: skip, adShowing: true, video })
  vm.runInContext(adjs, ctx)
  check('S1 clicks the Skip button immediately', clicked === 1, 'clicked=' + clicked)
  check('S1 does not seek when a Skip button exists', seeks() === 0, 'seeks=' + seeks())
  check('S1 registers one 400ms poller', intervals.length === 1 && intervals[0].ms === 400,
        'n=' + intervals.length + ' ms=' + (intervals[0] || {}).ms)
}

// S2: unskippable ad — no Skip button, ad showing; seek to the end after grace.
{
  intervals = []; now = 1000
  const video = { duration: 90 }
  const { ctx, seeks } = makeEnv({ skipButton: null, adShowing: true, video })
  vm.runInContext(adjs, ctx)
  check('S2 does not seek before the 2s grace elapses', seeks() === 0, 'seeks=' + seeks())
  now = 1000 + 2500
  intervals[0].fn()
  check('S2 fast-forwards the unskippable ad to its end after grace',
        video.currentTime === 90, 'currentTime=' + video.currentTime)
}

// S3: no ad at all — must NEVER seek the main video (the safety case).
{
  intervals = []; now = 1000
  const video = { duration: 200 }
  const { ctx, seeks } = makeEnv({ skipButton: null, adShowing: null, video })
  vm.runInContext(adjs, ctx)
  now = 1000 + 10000
  intervals[0].fn()
  check('S3 never seeks the main video when no ad is showing',
        seeks() === 0 && video.currentTime === 0, 'seeks=' + seeks() + ' ct=' + video.currentTime)
}

// S4: idempotency — a second injection (dom-ready catch-up) must not stack pollers.
{
  intervals = []; now = 1000
  const video = { duration: 50 }
  const { ctx } = makeEnv({ skipButton: null, adShowing: null, video })
  vm.runInContext(adjs, ctx)
  vm.runInContext(adjs, ctx)
  check('S4 double-injection does not stack pollers', intervals.length === 1, 'n=' + intervals.length)
}

for (const [label, ok, detail] of out)
  console.log((ok ? 'PASS  ' : 'FAIL  ') + label + (detail ? '   [' + detail + ']' : ''))
const passed = out.filter(([, ok]) => ok).length
console.log('\n' + passed + '/' + out.length + ' checks passed')
console.log('RESULT ' + (passed === out.length ? 'PASS' : 'FAIL'))
process.exit(passed === out.length ? 0 : 1)
"""


@pytest.fixture()
def harness(tmp_path):
    path = tmp_path / "pv-adblock.cjs"
    path.write_text(HARNESS, encoding="utf-8")
    return path


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_injected_ad_block_script_behaves(harness) -> None:
    """The real YT_AD_BLOCK_JS, driven against a mocked DOM and clock."""
    result = subprocess.run(
        ["node", str(harness), str(PANE)], capture_output=True, text=True, timeout=120
    )
    print(result.stdout)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RESULT PASS" in result.stdout


def test_ad_block_constants_exist() -> None:
    """The CSS and JS the pane injects into the player guest are defined."""
    source = PANE.read_text(encoding="utf-8")
    assert "const YT_AD_BLOCK_CSS = `" in source
    assert "const YT_AD_BLOCK_JS = `" in source
    # The CSS hides the overlay/banner ad containers — and deliberately NOT the
    # Skip button, so the poller can still click it.
    assert ".ytp-ad-overlay-container" in source
    assert "display: none !important" in source
    # The JS is idempotent per guest document.
    assert "window.__pvAdBlock" in source


def test_ad_block_is_injected_through_the_webview_apis_on_dom_ready() -> None:
    """Wiring: the pane injects via insertCSS / executeJavaScript on dom-ready."""
    source = PANE.read_text(encoding="utf-8")
    assert "el.insertCSS(YT_AD_BLOCK_CSS)" in source
    assert "el.executeJavaScript(YT_AD_BLOCK_JS)" in source
    assert "el.addEventListener('dom-ready', onReady)" in source
    # Best-effort: a guest that refuses injection plays unblocked, never breaks.
    assert "css.catch(() => {})" in source
    assert "js.catch(() => {})" in source
    # The effect only runs for a mounted YouTube webview.
    assert "if (!linkPlayerMounted || !isYouTubePlayer(linkPlayerSrc)) return undefined" in source
    assert "typeof el.insertCSS !== 'function'" in source


def test_fast_forward_is_gated_on_the_definitive_ad_showing_class() -> None:
    """The destructive seek only fires while an ad is actually showing.

    Seeking the main video to its end is the one irreversible action the
    poller takes, so it must be gated on YouTube's definitive ad-showing class
    — never on the mere presence of an ad container or a skip button.
    """
    source = PANE.read_text(encoding="utf-8")
    assert ".html5-video-player.ad-showing" in source
    # The seek is guarded by isFinite(duration) and duration > 0.
    assert "isFinite(v.duration) && v.duration > 0" in source
    # A skip button click returns before any seek can happen.
    skip_idx = source.index("if (btn) { btn.click(); adStart = 0; return }")
    seek_idx = source.index("v.currentTime = v.duration")
    assert skip_idx < seek_idx