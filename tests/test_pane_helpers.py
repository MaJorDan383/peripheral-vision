"""The pane's pure helpers, driven for real through node.

The UI half is one uncompiled file the app loads (`desktop/plugin.js`); it imports
`@hermes/plugin-sdk`, which node cannot resolve, so the helpers under test are lifted out by brace
matching and run in an empty vm context. That is coverage where there was none: the pane's cadence
and its virtual-camera filter both regressed in the field (a 5 s Blink rate stepped on a hard-coded
6 s clock; virtual rows stayed in the list) and neither had a test.

Skipped cleanly when node is unavailable, so the suite still runs on a bare interpreter.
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

function lift(name) {
  const start = src.indexOf(`function ${name}(`)
  if (start < 0) return null
  let depth = 0
  for (let i = src.indexOf('{', start); i < src.length; i++) {
    if (src[i] === '{') depth++
    else if (src[i] === '}' && --depth === 0) {
      return vm.runInNewContext(`(${src.slice(start, i + 1)})`, Object.create(null), { timeout: 1000 })
    }
  }
  return null
}

const out = []
const check = (label, ok, detail = '') => out.push([label, !!ok, detail])

const visibleCameras = lift('visibleCameras')
check('visibleCameras exists', typeof visibleCameras === 'function')
if (typeof visibleCameras === 'function') {
  const oldBackend = { cameras: [{ id: 'camera-0' }, { id: 'camera-1', quiet: true }, { id: 'camera-2', quiet: true }] }
  const fixedBackend = { cameras: [{ id: 'camera-0', quiet: false }], cameras_hidden: 7 }
  let v = visibleCameras(oldBackend, false)
  check('virtual rows are hidden by default', v.cameras.map(c => c.id).join(',') === 'camera-0', v.cameras.map(c => c.id).join(','))
  check('the hidden count is derived when the backend sends none', v.hidden === 2, String(v.hidden))
  v = visibleCameras(oldBackend, true)
  check('the toggle lists every camera', v.cameras.length === 3 && v.hidden === 0)
  v = visibleCameras(fixedBackend, false)
  check('an already-filtered list passes through', v.cameras.length === 1 && v.hidden === 7)
  v = visibleCameras(undefined, false)
  check('no payload is not an error', v.cameras.length === 0 && v.hidden === 0)
}

const previewRefetchMs = lift('previewRefetchMs')
check('previewRefetchMs exists', typeof previewRefetchMs === 'function')
if (typeof previewRefetchMs === 'function') {
  check('a 5s Blink rate polls at 5s', previewRefetchMs(true, '5000') === 5000, String(previewRefetchMs(true, '5000')))
  check('a 30s Blink rate polls at 30s', previewRefetchMs(true, '30000') === 30000)
  check('manual never polls', previewRefetchMs(true, '0') === false)
  check('a stopped watch never polls', previewRefetchMs(false, '5000') === false)
  check('a nonsense interval never polls', previewRefetchMs(true, 'abc') === false)
  check('a sub-second pick is clamped to 1s', previewRefetchMs(true, '250') === 1000)
}

// The gate a MINIMIZED pane holds. Parking a pane's body in a minimized zone unmounts it, so the
// pick it kept in React state is gone on restore: a running watch has to keep the gate open on the
// source /status reports, or the pane comes back empty (and reads as off) while the watch runs.
const gateSelectionId = lift('gateSelectionId')
check('gateSelectionId exists', typeof gateSelectionId === 'function')
if (typeof gateSelectionId === 'function') {
  check(
    'an open snapshot overlay owns the gate',
    gateSelectionId('camera-0', 'monitor-1', true, 'window-9') === 'camera-0'
  )
  check('a pane pick beats the watch source', gateSelectionId('', 'monitor-1', true, 'window-9') === 'monitor-1')
  check(
    'a running watch holds the gate after its pane was remounted',
    gateSelectionId('', '', true, 'monitor-0') === 'monitor-0'
  )
  check('a stopped watch holds nothing', gateSelectionId('', '', false, 'monitor-0') === '')
  check('nothing running, nothing picked, nothing watched', gateSelectionId('', '', false, '') === '')
  check(
    'a running watch with no reported source holds nothing',
    gateSelectionId('', '', true, '') === ''
  )
}

// A posted video link: the URL rewrite that turns a pasted YouTube URL into a www.youtube.com embed.
function liftConst(name) {
  const marker = `const ${name} = `
  const start = src.indexOf(marker)
  if (start < 0) return null
  let depth = 0
  let opened = false
  for (let i = start + marker.length; i < src.length; i++) {
    const c = src[i]
    if (c === '{' || c === '(') { depth++; opened = true }
    else if (c === '}' || c === ')') { depth--; if (opened && depth === 0) {
      // swallow the trailing `, [])` dependencies after the arrow body
      let end = i + 1
      while (end < src.length && src[end] !== '\n') end++
      const expr = src.slice(start + marker.length, end).trim()
      // `useCallback(fn, deps)` -> fn: a shim identity makes the call return the inner
      // function without slicing — the body itself may end in `}, [])` (deps on one line).
      const fn = vm.runInNewContext(
        `(useCallback => (${expr}))(_ => _)`,
        { URL, URLSearchParams },
        { timeout: 1000 }
      )
      return typeof fn === 'function' ? fn : null
    } }
  }
  return null
}

const toEmbedUrl = liftConst('toEmbedUrl')
check('toEmbedUrl exists', typeof toEmbedUrl === 'function')
if (typeof toEmbedUrl === 'function') {
  check(
    'a watch URL becomes a www.youtube.com embed that autoplays',
    toEmbedUrl('https://www.youtube.com/watch?v=dQw4w9WgXcQ') ===
      'https://www.youtube.com/embed/dQw4w9WgXcQ?autoplay=1&playsinline=1&rel=0',
    String(toEmbedUrl('https://www.youtube.com/watch?v=dQw4w9WgXcQ'))
  )
  check(
    'a short youtu.be link works too',
    toEmbedUrl('https://youtu.be/dQw4w9WgXcQ?t=42') ===
          'https://www.youtube.com/embed/dQw4w9WgXcQ?autoplay=1&playsinline=1&rel=0'
  )
  check(
    'a shorts link maps to its id',
    toEmbedUrl('https://www.youtube.com/shorts/abc123') ===
          'https://www.youtube.com/embed/abc123?autoplay=1&playsinline=1&rel=0'
  )
  check(
    'an existing embed passes through as a www.youtube.com embed',
    toEmbedUrl('https://www.youtube.com/embed/xyz789') ===
          'https://www.youtube.com/embed/xyz789?autoplay=1&playsinline=1&rel=0'
  )
  check('a non-YouTube URL embeds as-is', toEmbedUrl('https://example.com/video') === 'https://example.com/video')
  check(
    'a Vimeo link becomes a player embed',
    toEmbedUrl('https://vimeo.com/123456789') ===
      'http://127.0.0.1:9119/api/plugins/peripheral-vision/video_embed?url=' +
      encodeURIComponent('https://player.vimeo.com/video/123456789?autoplay=1')
  )
  check(
    'a Dailymotion link becomes an embed',
    toEmbedUrl('https://www.dailymotion.com/video/x123abc') ===
      'http://127.0.0.1:9119/api/plugins/peripheral-vision/video_embed?url=' +
      encodeURIComponent('https://www.dailymotion.com/embed/video/x123abc?autoplay=1')
  )
  check('a direct .mp4 embeds as-is', toEmbedUrl('https://cdn.example.com/clip.mp4') === 'https://cdn.example.com/clip.mp4')
  check('a direct .webm embeds as-is', toEmbedUrl('https://cdn.example.com/clip.webm') === 'https://cdn.example.com/clip.webm')
  check('a youtu.be link without an id is refused', toEmbedUrl('https://youtu.be/') === '')
  check('a Vimeo link without an id falls back to itself', toEmbedUrl('https://vimeo.com/') === 'https://vimeo.com/')
  check('not a URL at all', toEmbedUrl('hello world') === '')
  check('empty input', toEmbedUrl('') === '' && toEmbedUrl(null) === '')
}

for (const [label, ok, detail] of out) console.log((ok ? 'PASS  ' : 'FAIL  ') + label + (detail ? `   [${detail}]` : ''))
const passed = out.filter(([, ok]) => ok).length
console.log(`\n${passed}/${out.length} checks passed`)
console.log('RESULT ' + (passed === out.length ? 'PASS' : 'FAIL'))
process.exit(passed === out.length ? 0 : 1)
"""


@pytest.fixture()
def harness(tmp_path):
    path = tmp_path / "pane-helpers.cjs"
    path.write_text(HARNESS, encoding="utf-8")
    return path


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_panes_pure_helpers_behave(harness) -> None:
    result = subprocess.run(
        ["node", str(harness), str(PANE)], capture_output=True, text=True, timeout=120
    )
    print(result.stdout)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "RESULT PASS" in result.stdout


def test_the_watched_image_is_keyed_on_its_source_and_follows_the_blink_rate() -> None:
    """Wiring, not behaviour: the helper only helps if the query actually uses it.

    Both regressions this pins were call-site bugs — a literal 6000 ms instead of the Blink rate,
    and a source-agnostic query key that served the previous source's frame.
    """
    pane = PANE.read_text(encoding="utf-8")

    assert "refetchInterval: previewRefetchMs(running, intervalMs)" in pane
    assert "refetchInterval: running ? 6000 : false" not in pane
    assert "queryKey: [ID, 'preview', 'watch', watchedId]" in pane
    assert "const watchedId = (data.source && data.source.id)" in pane


def test_the_gate_is_published_from_the_running_watch_not_only_from_pane_state() -> None:
    """A minimized zone parks the pane body, so its pick is gone on restore.

    The gate must then be published from the watch /status reports, or a running watch came back
    with an empty pane and a chip reading "off" — the pane looked switched off while it was up.
    """
    pane = PANE.read_text(encoding="utf-8")

    # Wired to the helper rather than the old pane-state-only expression.
    assert "const selectionId = gateSelectionId(" in pane
    assert "(snap && snap.source && snap.source.id) || (chosen && chosen.id) || ''" not in pane
    # The call site still passes the watch's own source and its running flag.
    assert "    running,\n    watchedId\n  )" in pane
    # Closing the pane must still close the gate, TTL aside.
    assert "pushSelection('') // pane unmounted" in pane


def test_the_sidebar_pane_is_hide_only_chrome_with_a_fancy_title() -> None:
    """The sidebar tab's management and its look.

    Hide-only is what replaces a ✕ for standing sidebar tabs: closing the only pane of a
    single-pane plugin disables the whole plugin, so the app's own Hide row / auto ⌘K
    "Toggle strip tab" command take that role (and persist it). The tab carries the eye glyph
    and a two-tone title; the pane body leads with a small neutral eye badge and a solid
    two-tone title (accent + status dot only while live — no gradient text fill).
    """
    pane = PANE.read_text(encoding="utf-8")

    assert "hideOnly: true" in pane
    assert "tabLead: () => jsx(Codicon, { name: 'eye' })" in pane
    assert "tabTitle: () => jsx(PaneTabTitle, {})" in pane
    assert "tabTitleText: () => 'Peripheral Vision'" in pane
    # The header's own classes live on the plugin stylesheet (Tailwind never compiles this file).
    assert ".hermes-pv-head{" in pane and ".hermes-pv-head-title{" in pane
    assert "hermes-pv-head-badge" not in pane, "the eye icon before the title is removed"
    header_block = pane[pane.index('className: `hermes-pv-head'):pane.index("className: 'hermes-pv-choose-row',")]
    assert "Codicon" not in header_block, "no icon glyph in the title row"
    # The source button is a centered, eye-shaped oval on the plugin's own stylesheet.
    assert "className: 'hermes-pv-choose-row'," in pane
    assert "className: `hermes-pv-eye-btn${running ? ' is-live' : ''}`," in pane
    assert ".hermes-pv-eye-btn{" in pane
    # Option A: neutral 24px badge at rest, solid two-tone wordmark, live dot when running.
    assert "background-clip:text" not in pane and "-webkit-text-fill-color" not in pane
    assert "children: 'Peripheral'" in pane
    assert "className: 'hermes-pv-head-accent', children: 'Vision'" in pane
    assert "className: 'hermes-pv-head-live-dot', 'aria-hidden': true" in pane
    assert "'aria-label': running ? 'Peripheral Vision — live' : 'Peripheral Vision'," in pane
    assert "className: 'hermes-pv-head-rule', 'aria-hidden': true" in pane
    assert "className: 'hermes-pv-head-rule is-right', 'aria-hidden': true" in pane


def test_sidebar_header_is_solid_two_tone_title_with_live_dot_and_no_badge() -> None:
    """Header design B: tracked uppercase hairline wordmark around solid two-tone
    Peripheral + accent Vision (no badge and no gradient text fill); fade hairlines flank
    the title and a 6 px accent live dot sits beside it while the watch runs."""
    pane = PANE.read_text(encoding="utf-8")
    assert "hermes-pv-head-badge" not in pane
    assert ".hermes-pv-head-badge" not in pane
    assert ".hermes-pv-head{display:flex;align-items:center;justify-content:center;gap:8px;min-width:0}" in pane
    title = next(line for line in pane.splitlines() if line.startswith(".hermes-pv-head-title{"))
    assert "display:inline-flex;align-items:baseline;gap:.32em" in title
    assert "font-size:0.65625rem;font-weight:700;letter-spacing:.18em;line-height:1" in title
    assert "text-transform:uppercase" in title
    assert "color:var(--ui-text-primary)" in title
    assert "background" not in title and "text-fill" not in title
    assert ".hermes-pv-head-accent{font-weight:700;color:var(--ui-accent)}" in pane
    assert ".hermes-pv-head-rule{display:inline-block;flex:0 0 18px;width:18px;height:1px;background:linear-gradient(90deg,transparent,color-mix(in srgb,var(--ui-accent) 55%,transparent))}" in pane
    assert ".hermes-pv-head-rule.is-right{background:linear-gradient(90deg,color-mix(in srgb,var(--ui-accent) 55%,transparent),transparent)}" in pane
    assert ".hermes-pv-head-live-dot{display:inline-block;width:6px;height:6px;flex:0 0 auto;border-radius:50%;background:var(--ui-accent);box-shadow:0 0 0 3px color-mix(in srgb,var(--ui-accent) 16%,transparent)}" in pane


def test_the_chip_owns_the_sidebar_toggle_on_a_host_without_dismiss_pane() -> None:
    """This desktop's host exposes paneVisibility/revealPane/undismissPane — no dismissPane.

    The chip therefore hides by unmounting the plugin's own pane contribution (ctx.register
    returns that disposer) and remembers the choice in plugin storage; opening re-registers
    before asking the host to reveal. A host that DOES have dismissPane keeps using it.
    """
    pane = PANE.read_text(encoding="utf-8")

    assert "const PANE_MOUNTED = atom(false)" in pane
    assert "const PANE_HIDDEN_KEY = 'paneHidden'" in pane
    assert "const open = Boolean(visible && mounted)" in pane
    assert "if (typeof host.dismissPane === 'function')" in pane
    assert "ctx.storage.set(PANE_HIDDEN_KEY, true)" in pane
    assert "ctx.storage.get(PANE_HIDDEN_KEY, false) === true" in pane
    assert "const off = ctx.register(paneContribution(ctx))" in pane
    assert "render: () => jsx(VisionChip, { ctx, showPane, hidePane })" in pane

    # Unloaded affordance: a hollow right-pointing triangle after the label, only on the
    # crossed-out-eye (not running) state — the chip opens the pane, so it reads as a go arrow.
    assert ".hermes-pv-chip-caret{width:8px;height:10px;flex-shrink:0}" in pane
    assert "className: 'hermes-pv-chip-caret'," in pane
    assert "d: 'M1 1L7 5L1 9Z', fill: 'none', stroke: 'currentColor', strokeWidth: 1.2" in pane
    caret_block = pane[pane.index("Unloaded affordance") : pane.index("hermes-pv-chip-label', children: label })") + 600]
    assert "!running" in caret_block and "? jsx('svg', {" in caret_block, "caret renders only on the unloaded chip"


def test_the_chip_reflects_model_capture_control_mode() -> None:
    """Capture control is independent of the watch; Model mode must switch the chip immediately."""
    pane = PANE.read_text(encoding="utf-8")
    chip = pane[pane.index("function VisionChip(") : pane.index("// The pane contribution.")]

    assert "const modelCapture = Boolean(data.model_snapshots && data.model_snapshots.enabled)" in chip
    assert "const label = modelCapture" in chip and "'Vision · Model'" in chip
    assert "${modelCapture ? ' is-model' : ''}" in chip
    assert "'data-pv-capture': modelCapture ? 'model' : 'user'" in chip
    assert "capture tool handed to the model" in chip
    assert "running || modelCapture ? icons.Eye : icons.EyeOff" in chip
    assert "const title = modelCapture" in chip
    assert ".hermes-pv-chip.is-model{color:var(--ui-accent)}" in pane

def test_the_snapshot_tools_live_in_the_composer_beside_the_plus_button() -> None:
    """The manual snapshot pair moved out of the pane's Blink-rate row — where it only appeared
    when that pick was "manual" — into composer.leading, the lane that starts with the app's "+"
    button. It is always mounted, styled like "+", and its overlay is owned by the instance that
    opened it so a workspace with several composers cannot stack duplicate dialogs.
    """
    pane = PANE.read_text(encoding="utf-8")

    assert "area: 'composer.leading'" in pane
    assert "id: 'snap'," in pane
    assert "render: () => jsx(SnapshotTools, { ctx })" in pane
    # No trace of the old manual-only gate left in the pane.
    assert "manualMode" not in pane
    # Buttons wear the composer's ghost-icon chrome, and the leading-row -0.125rem nudge is
    # neutralised so the lane's own flex gap spaces them evenly after "+" (the wrapper
    # inherits that gap).
    assert "cn(GHOST_ICON_BTN, 'hermes-pv-snap-button')" in pane
    assert "style: { marginInlineStart: 0 }" in pane
    assert ".hermes-pv-snap-tools{display:inline-flex;align-items:center;gap:inherit}" in pane
    # One overlay session, owned by the SnapshotTools instance that opened it; the pane reads
    # it for the gate and the tools beat/clear the gate only when the pane is not live.
    assert "const SNAP_SESSION = atom(null)" in pane
    assert "const ownsSnap = Boolean(snap && snap.host === hostId)" in pane
    assert "host: hostId" in pane
    assert "const snap = useValue(SNAP_SESSION)" in pane
    assert "PANE_LIVE.set(true)" in pane
    assert "if (!PANE_LIVE.get()) pushSelection('')" in pane


def test_snapshot_sources_are_fetched_on_demand() -> None:
    """The tools are mounted on every composer, so camera enumeration must not run at app boot:
    the source query is disabled until a menu open refetches it (the same query key the pane's
    picker reads), and a menu with no payload yet says it is asking, not 'nothing was found'."""
    pane = PANE.read_text(encoding="utf-8")

    assert "queryKey: [ID, 'sources', false]," in pane
    assert "enabled: false,\n    refetchInterval: false" in pane
    assert "'asking the backend…'" in pane


def test_the_snapshot_tools_carry_capture_control() -> None:
    """Capture control — ONE obround capsule holding the stacked Capture / Control label and
    the User / Model selector to its right: who may capture. Plain <button> options (the app's
    composer lane paints every <button> with its own high-specificity color/margin/radius
    rules) with important plugin rules so the capsule geometry wins: the lit side rounded at
    its outer end to match the obround outline, straight at the middle."""
    pane = PANE.read_text(encoding="utf-8")

    assert "const snapshotsState = (status.data || {}).model_snapshots" in pane
    assert "ctx.rest('/model_snapshots', { method: 'POST', body })" in pane
    assert "const body = next ? { enabled: true, scope: nextScope || modelScope } : { enabled: false }" in pane
    # The gate is a scope popup opened by Model: Any Source / Chosen Source toggle + confirm.
    assert "const [scopeOpen, setScopeOpen] = useState(false)" in pane
    assert "const [scopePick, setScopePick] = useState(null)" in pane
    assert "const modelScope = snapshotsState && snapshotsState.scope === 'chosen' ? 'chosen' : 'any'" in pane
    assert "const scopeChoice = scopePick || modelScope" in pane
    assert "function ScopeOption({ value, label, detail, icon, selected, onPick }) {" in pane
    assert "const pickModel = useCallback(() => {" in pane
    assert "setScopePick(modelScope)\n    setScopeOpen(true)" in pane
    assert "const pickUser = useCallback(() => {" in pane
    assert "const confirmScope = useCallback(() => {" in pane
    assert "const cancelScope = useCallback(() => {" in pane
    assert "className: 'hermes-pv-scope-dialog'," in pane
    assert "children: modelSnapshotsOn ? 'Model capture scope' : 'Hand capture to the model?'" in pane
    assert "Rides your turns stays on mention by default — the model only gets a frame when it asks for one, never an automatic stream. Choose what the model may reach:" in pane
    assert "label: 'Any Source'" in pane and "label: 'Chosen Source'" in pane
    assert "detail: 'The model may list and snapshot any display, window or camera — not just the watched one.'" in pane
    assert "detail: 'The model may only snapshot the source currently chosen in the sidebar (a running watch is required).'" in pane
    assert "icon: 'globe'" in pane and "icon: 'eye'" in pane
    assert "children: modelSnapshotsOn ? 'Save scope' : 'Hand over to model'" in pane
    assert "onClick: pickModel," in pane and "onClick: pickUser," in pane
    assert "if (handoffPick !== null || !modelSnapshotsOn) return" in pane
    assert ".hermes-pv-scope-opt.is-on{" in pane
    assert ".hermes-pv-scope-opt-icon{display:inline-flex;align-items:center;justify-content:center;width:30px;height:30px" in pane
    # one capsule: label first, then divider, then the two buttons
    assert "className: 'hermes-pv-capture-switch',\n            role: 'group'," in pane
    assert "'aria-label': 'capture control — who may capture: user or model'" in pane
    assert pane.index("className: 'hermes-pv-capture-label'") > pane.index("className: 'hermes-pv-capture-switch'")
    assert "hermes-pv-capture-divider" not in pane, "no divider after the label"
    assert "jsx('span', { children: 'Capture' })" in pane
    assert "jsx('span', { children: 'Control' })" in pane
    assert "children: 'Capture control:'" not in pane, 'the label is stacked, no inline colon line'
    # The label has no box of its own any more: it lives inside the capsule.
    assert ".hermes-pv-capture-label{display:inline-flex;flex-direction:column;align-items:center;justify-content:center;align-self:stretch;padding:0 7.2px 0 9.9px;" in pane
    capture_label_line = next(
        line for line in pane.splitlines() if line.startswith(".hermes-pv-capture-label{")
    )
    assert "border-radius:8px" not in capture_label_line, "no separate rounded label box"
    # Plain <button> options (not the app's Button) with side classes for the capsule ends.
    assert "children: jsx('button', {" in pane
    capture_block = pane[
        pane.index("// Capture control") : pane.index("// The Model capture-scope popup")
    ]
    assert "jsx(Button, {" not in capture_block, "the capture options are bare buttons now"
    assert "className: `hermes-pv-capture-opt is-user${modelSnapshotsOn ? '' : ' is-on'}`," in pane
    assert "className: `hermes-pv-capture-opt is-model${modelSnapshotsOn ? ' is-on' : ''}`," in pane
    assert "jsx('span', { children: 'User' })" in pane
    assert "jsx('span', { children: 'Model' })" in pane
    assert "jsx(Codicon, { name: 'account', size: '0.75rem' })" in pane
    assert "jsx(Codicon, { name: 'copilot', size: '0.8125rem' })" not in pane
    # Custom eye + sparkle SVG for the Model side of the pill (idea A).
    assert "className: 'hermes-pv-model-glyph'," in pane
    assert "viewBox: '0 0 16 16'," in pane
    assert "strokeWidth: 1.35," in pane
    assert "jsx('path', { d: 'M1.5 8.7c1.4-2.4 3.7-3.7 6.5-3.7 1.1 0 2.1.2 3 .5' })" in pane
    assert "jsx('circle', { cx: 8, cy: 8.7, r: 1.9 })" in pane
    assert "d: 'M12.2 1.9l.55 1.5 1.5.55-1.5.55-.55 1.5-.55-1.5-1.5-.55 1.5-.55z'," in pane
    assert "fill: 'currentColor'," in pane and "stroke: 'none'" in pane
    assert ".hermes-pv-capture-opt .hermes-pv-model-glyph{display:block;flex:0 0 auto;width:0.75rem;height:0.75rem;color:currentColor}" in pane
    assert "name: modelSnapshotsOn ? 'unlock' : 'lock'" not in pane, "padlock glyphs are gone"
    # Capsule outline + important overrides (the lane's button rules outrank plain rules).
    assert ".hermes-pv-capture-switch{display:inline-flex;align-items:center;gap:0;height:1.575rem;padding:1.8px;margin-inline-start:10px;border-radius:999px;border:1px solid var(--ui-stroke-secondary)" in pane
    assert "margin-inline-start:10px" in pane, "pill offset matches the buttons' icon-to-icon spacing"
    assert "height:100%!important;margin:0!important;padding:0 8.1px!important;border:0!important;border-radius:0!important;background:transparent!important;" in pane
    assert "color:var(--ui-text-tertiary)!important" in pane
    assert ".hermes-pv-capture-opt.is-user{border-radius:999px 0 0 999px!important}" in pane
    assert ".hermes-pv-capture-opt.is-model{border-radius:0 999px 999px 0!important}" in pane
    assert "color:var(--ui-accent)!important;box-shadow:" in pane
    assert "color-mix(in srgb,var(--ui-accent) 14%" not in pane, "no highlight wash on the active option"
    assert ".hermes-pv-capture-opt:focus-visible{outline:2px solid var(--ui-accent);outline-offset:-2px}" in pane
    # Clicking User revokes immediately (and does nothing when already User); clicking Model
    # opens the scope popup — it never POSTs until the popup is confirmed.
    assert "if (handoffPick !== null) {" in pane
    assert "if (next === modelSnapshotsOn && (next === false || nextScope === modelScope)) {" in pane
    assert "'Capture control: User — only your buttons can take snapshots" in pane
    assert "'Capture control: Model — hand the snapshot tool to the model" in pane
    # The Model button tooltip says it defaults to on mention and opens the scope popup.
    assert "Rides your turns defaults to on mention, so the model only sees a frame when it asks; clicking Model opens the source-scope popup (Any Source or Chosen Source)." in pane
    assert "the snapshot tool is handed to the model, and Rides your turns defaults to on mention, so it only sees a frame when it asks." in pane
    assert "(${modelScope === 'chosen' ? 'Chosen Source' : 'Any Source'})" in pane
    # Capture Control is gone from Rides your turns: only the three ambient modes remain.
    assert "{ value: 'tool_only', label: 'Capture Control' }" not in pane
    assert "tool_only" not in pane
    assert "label: 'Capture Control'" not in pane
    assert "INJECT_LABEL" not in pane
    # Dropdown order: default first, then on change, then every turn.
    modes_block = pane[
        pane.index("const INJECT_MODES = [") : pane.index(
            "]", pane.index("const INJECT_MODES = [")
        )
    ]
    assert modes_block.index("on_mention") < modes_block.index("on_change") < modes_block.index("always")
    assert "or the model’s own snapshot-tool call" not in pane, "no model-sourced mention language left"
    assert "the model sees the screen only through its snapshot tool" not in pane
    assert "only while this option is picked here AND Capture control beside + is set to Model" not in pane
    assert "Two deliberate gates: a stray Model pick in the composer stays refused in every other mode" not in pane


def test_the_blink_rate_is_a_typed_value_not_a_dropdown() -> None:
    """The blink rate is manual config now: a text box with a format hint, seconds or ms, and
    an empty box means the 5-second default. No fixed dropdown list and no 'manual' rhythm
    option (snapshots live in the composer buttons)."""
    pane = PANE.read_text(encoding="utf-8")
    assert "{ value: '0', label: 'manual' }" not in pane
    assert "snapshotsSupported" not in pane
    assert "INTERVALS" not in pane, "the fixed dropdown list is gone"
    assert "const BLINK_DEFAULT_MS = 5000" in pane
    assert "function parseBlinkInput(raw) {" in pane
    assert "function formatBlink(ms) {" in pane
    assert "if (!text) return { ms: BLINK_DEFAULT_MS, empty: true }" in pane
    assert "const unit = match[2] || 's'" in pane
    assert "unit.startsWith('m') ? amount : amount * 1000" in pane
    assert "ms < BLINK_MIN_MS || ms > BLINK_MAX_MS" in pane
    assert "const unit = match" in pane and "a bare number is seconds" in pane
    # The box: text input, format hint placeholder/title/aria, commits on blur or Enter, Esc cancels.
    assert "className: 'hermes-pv-blink-input'" in pane
    assert "placeholder: '5s, 1.5s, 500ms'" in pane
    assert "jsx('span', { children: 'Capture Rate:' })" in pane
    assert "children: 'Blink rate:'" not in pane, "renamed to Capture Rate"
    assert "'aria-label': `capture rate — ${BLINK_HINT}`" in pane
    assert "title: `Capture Rate: ${BLINK_HINT}`" in pane
    assert "Blink rate format" not in pane and "Blink rate must" not in pane
    assert "error: 'Capture Rate format: seconds like" in pane
    assert "error: 'Capture Rate must be between 0.5s and 600s" in pane
    assert "onBlur: commitInterval" in pane
    assert "onChange: event => setIntervalDraft(event.target.value)" in pane
    assert "if (event.key === 'Enter') {" in pane and "event.currentTarget.blur()" in pane
    assert "const commitInterval = useCallback(() => {" in pane
    assert "if (parsed.ms === Number(intervalShownMs)) return" in pane
    assert "setIntervalDraft(null)" in pane
    assert "const intervalText = intervalDraft !== null ? intervalDraft : formatBlink(intervalShownMs)" in pane
    assert "body: { interval_ms: ms }" in pane
    assert ".hermes-pv-blink-input{" in pane
    assert "Manual checks nothing on its own" not in pane
    assert (
        "Snapshots stay on demand — the buttons beside + in the composer capture whenever you click them."
        in pane
    )


def test_the_source_button_is_a_centered_eye_shaped_oval() -> None:
    """The Choose-source button sits centered under the title, with an eye icon and an
    elliptical (eye/lens) outline — rounder than the old pill; Stop moves to its own centered
    row so the eye stays dead-center."""
    pane = PANE.read_text(encoding="utf-8")
    # Centering: header row centered, button row centered, stop row centered.
    assert ".hermes-pv-head{display:flex;align-items:center;justify-content:center;gap:8px;min-width:0}" in pane
    assert ".hermes-pv-choose-row{display:flex;justify-content:center}" in pane
    assert ".hermes-pv-subrow{display:flex;justify-content:center}" in pane
    # Eye shape: the almond SVG is the whole eye; the button box itself has no oval
    # chrome (no border/radius/gradient) that would draw an oval outside the points.
    eye_rule = next(
        (line for line in pane.splitlines() if line.startswith(".hermes-pv-eye-btn{")), ""
    )
    assert "border-radius" not in eye_rule and "border:1px" not in eye_rule
    assert "border:0!important" in eye_rule and "background:none!important" in eye_rule
    assert "box-shadow:none" in eye_rule
    assert "min-width:10rem" in eye_rule and "height:3.2rem" in eye_rule
    assert "padding:0 1.25rem" in eye_rule
    assert "gap:7px" in eye_rule
    assert "align-items:center;justify-content:center" in eye_rule
    # Markup: plain button with a full-size art overlay (closed eye by default, centered ring+
    # iris open layer) behind the label (no icon glyph), centered wrapper, Stop below.
    assert "className: 'hermes-pv-choose-row'," in pane
    assert "className: `hermes-pv-eye-btn${running ? ' is-live' : ''}`," in pane
    button_block = pane[pane.index("className: 'hermes-pv-choose-row',"):pane.index("className: 'hermes-pv-subrow',")]
    assert "Codicon" not in button_block, "no eye icon glyph in the source button"
    assert "hermes-pv-eye-btn-icon" not in pane, "the old icon span is gone"
    assert "className: 'hermes-pv-eye-art'," in button_block
    assert "className: 'hermes-pv-eye-open'," in button_block
    assert "className: 'hermes-pv-eye-closed'," in button_block
    # Open eye is a pointed almond matching the closed-eye lid geometry (viewBox 160 x 52),
    # with a bright silver iris (full-height, touching the lid inner edges at
    # top/bottom center: lid min-dist 18.975 minus half the 2-unit stroke = 17.975)
    # around a black pupil, plus a matching 33-lash fringe on the UPPER lid ('open-lash-*')
    # that mirrors the closed eye's bottom fringe and shows on hover/live.
    assert "jsx('svg', {" in button_block and "className: 'hermes-pv-eye-open-svg'," in button_block
    assert "viewBox: '0 0 160 52'," in button_block
    assert "preserveAspectRatio: 'none'," in button_block
    assert "jsx('path', { d: 'M1 26C40 0.7 120 0.7 159 26C120 51.3 40 51.3 1 26Z' }, 'open-eye-outline')" in button_block
    assert "jsx('path', { d: 'M80 7.03C79.75 6 80 3.55 80.5 0.64', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-17')" in button_block
    assert "'open-lash-1'" in button_block and "'open-lash-33'" in button_block
    assert "'open-lash-34'" not in button_block, "exactly thirty-three top lashes"
    assert "jsx('circle', { cx: 80, cy: 26, r: 17.975, fill: '#a8a8a8', stroke: 'none' }, 'open-iris')" in button_block
    assert "jsx('circle', { cx: 80, cy: 26, r: 17.3, fill: 'none', stroke: '#8f8f8f', strokeWidth: 1 }, 'open-iris-rim')" in button_block
    assert "'open-iris-fibers'" in button_block, "subtle radial fiber texture present"
    assert "strokeWidth: 0.6" in button_block and "opacity: 0.55" in button_block
    # Fibers and rim sit under the pupil (drawn before it) so the pupil stays solid black.
    assert button_block.index("'open-iris-fibers'") < button_block.index("'open-pupil'")
    assert "jsx('circle', { cx: 80, cy: 26, r: 8, fill: '#000', stroke: 'none' }, 'open-pupil')" in button_block
    assert "hermes-pv-eye-ring" not in pane and "hermes-pv-eye-iris" not in pane
    assert "viewBox: '0 0 160 52'," in button_block
    assert "preserveAspectRatio: 'none'," in button_block
    # Oval is ~3.1:1 (160 x 51 px) with almond lids meeting in points exactly on the
    # inside-edge ellipse at (1,26)/(159,26) (inner ellipse c(80,26) a=79 b=24.984), and
    # 33 swept-fan lashes spanning the bottom lid from point to point (corner anchors are the
    # almond points themselves); every lash tip reaches the inside
    # edge of the oval and is clipped by the border. Same strokeWidth 0.9 / opacity 0.58.
    assert "jsx('path', { d: 'M1 26C40 0.7 120 0.7 159 26' }, 'lid-upper')" in button_block
    assert "jsx('path', { d: 'M1 26C40 51.3 120 51.3 159 26' }, 'lid-lower')" in button_block
    assert "jsx('path', { d: 'M1 26C1 26 1 26 1 26', strokeWidth: 0.9, opacity: 0.58 }, 'lash-1')" in button_block, "fan starts at the left point"
    assert "jsx('path', { d: 'M80 44.97C79.75 46 80 48.45 80.5 51.36', strokeWidth: 0.9, opacity: 0.58 }, 'lash-17')" in button_block
    assert "jsx('path', { d: 'M159 26C159 26 159 26 159 26', strokeWidth: 0.9, opacity: 0.58 }, 'lash-33')" in button_block, "fan ends at the right point"
    assert "'lash-34'" not in button_block, "exactly thirty-three lashes on the closed eye"
    assert "viewBox: '0 0 180 38'" not in button_block
    assert "hermes-pv-eye-btn-row" not in pane
    assert "className: 'hermes-pv-eye-btn-label'," in button_block
    assert "className: 'hermes-pv-eye-busy'," in button_block
    assert "children: running ? 'Change source' : 'Choose source'" in button_block
    assert "Choose source…" not in pane and "Change source…" not in pane
    assert "children: 'Stop'" in pane
    # Drawn eye: the art overlay spans the whole oval behind the label. Closed-eye (almond
    # lids + 33 lashes) is visible by default; the open almond (accent lids, iris, pupil and the
    # 3rem x 2rem, centered like before) crossfades in on hover and when live.
    assert ".hermes-pv-eye-art{position:absolute;inset:0;pointer-events:none;overflow:hidden;border-radius:inherit}" in pane
    assert ".hermes-pv-eye-open,.hermes-pv-eye-closed{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;pointer-events:none;transition:opacity .22s ease,transform .22s ease}" in pane
    assert ".hermes-pv-eye-open{opacity:0;transform:scale(.9);color:color-mix(in srgb,var(--ui-accent) 64%,transparent)}" in pane
    assert ".hermes-pv-eye-closed{opacity:1;color:color-mix(in srgb,var(--ui-accent) 64%,transparent);transform:scale(1)}" in pane
    assert ".hermes-pv-eye-closed svg{display:block;width:100%;height:100%}" in pane
    assert ".hermes-pv-eye-btn:hover:not(:disabled) .hermes-pv-eye-open,.hermes-pv-eye-btn.is-live .hermes-pv-eye-open{opacity:1;transform:scale(1)}" in pane
    assert ".hermes-pv-eye-btn:hover:not(:disabled) .hermes-pv-eye-closed,.hermes-pv-eye-btn.is-live .hermes-pv-eye-closed{opacity:0;transform:scale(.94)}" in pane
    iris_line = next(line for line in pane.splitlines() if line.startswith(".hermes-pv-eye-open-svg{"))
    assert "width:100%;height:100%" in iris_line
    assert "hermes-pv-eye-ring{" not in pane and "hermes-pv-eye-iris{" not in pane
    assert ".hermes-pv-eye-btn-label{position:relative;z-index:1;display:inline-block}" in pane
    assert ".hermes-pv-eye-btn .codicon" not in pane, "no icon styling left on the button"


def test_stop_is_a_real_button_and_stopping_closes_preview_and_history() -> None:
    """Stop is a pill button with border/fill and a stop glyph (not text), and a stopped watch
    closes both the live preview (the cached /preview frame used to linger) and the readings
    history box (/status keeps the last run's recent entries)."""
    pane = PANE.read_text(encoding="utf-8")
    assert "className: 'hermes-pv-stop-btn'," in pane
    # The button is a smaller oval in the Choose-source style with a drawn closed eye behind
    # the label (lid arc + lashes); no old square stop glyph remains.
    assert "className: 'hermes-pv-stop-art'," in pane
    assert "viewBox: '0 0 98 32'," in pane
    assert "preserveAspectRatio: 'none'," in pane
    # Almond lids meeting in points exactly on the inside-edge ellipse at (1,16)/(97,16)
    # (inner ellipse c(49,16) a=47.8 b=15.03) and 20 lashes spanning the bottom lid from point
    # tips reach the inside edge of the oval and are clipped by it, like the lids.
    assert "jsx('path', { d: 'M1 16C24 3.3 74 3.3 97 16' }, 'lid-upper')" in pane
    assert "jsx('path', { d: 'M1 16C24 28.7 74 28.7 97 16' }, 'lid-lower')" in pane
    stop_block = pane[pane.index("viewBox: '0 0 98 32'"):pane.index("children: 'Stop'")]
    assert "jsx('path', { d: 'M1 16C1 16 1 16 1 16', strokeWidth: 0.9, opacity: 0.58 }, 'lash-1')" in stop_block, "fan starts at the left point"
    assert "jsx('path', { d: 'M46.12 25.5C45.86 26.75 45.69 28.9 45.59 31.3', strokeWidth: 0.9, opacity: 0.58 }, 'lash-10')" in stop_block
    assert "jsx('path', { d: 'M51.88 25.5C52.14 26.75 52.31 28.9 52.41 31.3', strokeWidth: 0.9, opacity: 0.58 }, 'lash-11')" in stop_block
    assert "jsx('path', { d: 'M97 16C97 16 97 16 97 16', strokeWidth: 0.9, opacity: 0.58 }, 'lash-20')" in stop_block, "fan ends at the right point"
    assert "'open-lash-'" not in pane[pane.index("viewBox: '0 0 98 32'"):], "stop eye has no top fringe"
    assert "'lash-21'" not in stop_block, "exactly twenty lashes on the stop eye"
    assert "jsx('span', { className: 'hermes-pv-stop-label', children: 'Stop' })" in pane
    assert "hermes-pv-stop-glyph" not in pane
    stop_rule = next(
        line for line in pane.splitlines() if line.startswith(".hermes-pv-stop-btn{")
    )
    assert "min-width:6.1rem" in stop_rule and "height:2.05rem" in stop_rule
    assert "border-radius" not in stop_rule and "border:1px" not in stop_rule
    assert "border:0!important" in stop_rule and "background:none!important" in stop_rule
    assert "box-shadow:none" in stop_rule
    assert ".hermes-pv-stop-btn:hover:not(:disabled){" in pane
    assert ".hermes-pv-stop-btn:focus-visible{" in pane
    assert ".hermes-pv-stop-art{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;pointer-events:none;overflow:hidden;border-radius:inherit;color:color-mix(in srgb,var(--ui-accent) 64%,transparent)}" in pane
    assert ".hermes-pv-stop-art svg{display:block;width:100%;height:100%}" in pane
    assert ".hermes-pv-stop-label{position:relative;z-index:1;display:inline-block;text-shadow:0 1px 2px color-mix(in srgb,#000 22%,transparent)}" in pane
    assert "jsx(Button, {" not in pane[pane.index("className: 'hermes-pv-subrow'") : pane.index("className: 'hermes-pv-subrow'") + 400]
    # Preview + history are running-only now.
    assert "const shot =\n    running && gateOpen && preview.data && preview.data.ok ? preview.data.data_url : null" in pane
    assert "running\n        ? jsx('div', {\n            className:\n              'min-h-0 flex-1 overflow-y-auto" in pane
    assert "children: running ? 'waiting for the first change…' : 'no descriptions yet'" not in pane
    assert "children: 'waiting for the first change…'" in pane
    assert "children: 'no descriptions yet'" not in pane


def test_the_model_info_block_is_organized_into_separate_lines() -> None:
    """The "lists the model in use" text is no longer one run-on span with parentheticals:
    a 'Describing with' label, the model on its own indented line, the source note on its own
    indented line, then a 'Watching' label + its value — each group is a flex column on the
    plugin's own stylesheet (no reliance on Tailwind utilities the app may not compile)."""
    pane = PANE.read_text(encoding="utf-8")
    assert "hermes-pv-info rounded border border-(--ui-stroke-secondary)" in pane
    assert "'describing with '" not in pane, "the run-on inline span is gone"
    assert "children: 'Describing with'" in pane
    info_block = pane[pane.index("hermes-pv-info rounded border"):pane.index("error\n        ? jsx('div'")]
    assert "className: 'hermes-pv-info-group'," in info_block
    assert "jsx('span', { className: 'hermes-pv-info-label', children: 'Describing with' })" in info_block
    assert "className: 'hermes-pv-info-value'," in info_block
    assert "className: 'hermes-pv-info-note'," in info_block
    assert "jsx('span', { className: 'hermes-pv-info-label', children: 'Watching' })" in info_block
    assert "className: 'hermes-pv-info-watch'," in info_block
    assert "children: 'nothing watched yet'" in info_block
    # Old inline parenthetical formats are replaced by a separate note line.
    assert " (auxiliary vision — the session model cannot see)" not in info_block
    assert " (this session)" not in info_block
    assert " (config default — no live session reported yet)" not in info_block
    assert "'auxiliary vision — Hermes routes image work here'" in info_block
    assert "'this session'" in info_block
    assert "'config default — no live session reported yet'" in info_block
    # Own stylesheet classes for the info block (flex column groups, indented values/notes).
    assert ".hermes-pv-info{display:flex;flex-direction:column;gap:7px}" in pane
    assert ".hermes-pv-info-group{display:flex;flex-direction:column;gap:2px;line-height:1.4}" in pane
    assert ".hermes-pv-info-label{color:var(--ui-text-quaternary);letter-spacing:.02em}" in pane
    assert ".hermes-pv-info-value{padding-left:9px;font-weight:500;color:var(--ui-text-tertiary);overflow-wrap:anywhere}" in pane
    assert ".hermes-pv-info-note{padding-left:9px;color:var(--ui-text-quaternary);overflow-wrap:anywhere}" in pane
    assert ".hermes-pv-info-watch{display:inline-flex;align-items:center;gap:6px;padding-left:9px;font-weight:500;color:var(--ui-text-tertiary)}" in pane
    # The Capture control dialogue was removed from the sidebar (the scope popup explains it).
    assert "const captureModeOn" not in pane
    assert "const modelCaptureOn" not in pane
    assert "const injectModeLabel" not in pane
    assert "jsx('span', { className: 'hermes-pv-info-label', children: 'Capture control' })" not in pane
    assert "Model — gated (Rides your turns is" not in pane
    assert "User — waiting for Model beside +" not in pane
    assert "extra gate: pick Capture Control under Rides your turns" not in pane
    assert "Capture Control mode is on; the model stays refused" not in pane


def test_preview_rows_load_lazily_near_the_viewport() -> None:
    """A picker can list up to 150 windows; every row used to fetch its thumbnail on mount,
    firing hundreds of /preview captures at once. Each row now waits for an IntersectionObserver
    (one per row, disconnected once near) and shares one preview-query hook; a quiet virtual
    camera still returns undefined so its row renders no thumbnail."""
    pane = PANE.read_text(encoding="utf-8")
    assert "function useNearViewport(margin = '280px') {" in pane
    assert "const [near, setNear] = useState(typeof IntersectionObserver === 'undefined')" in pane
    assert "entries.some(entry => entry.isIntersecting)" in pane
    assert "rootMargin: margin" in pane
    assert "observer.disconnect()" in pane
    assert "function useSourcePreview(source, ctx, live) {" in pane
    assert "queryKey: [ID, 'preview', source.id]," in pane
    assert "ctx.rest(`/preview?source_id=${encodeURIComponent(source.id)}&width=320`)" in pane
    assert "enabled: Boolean(live) && Boolean(source.id) && !isQuietCamera" in pane
    assert "return isQuietCamera ? undefined : preview" in pane
    # Both picker rows use the shared hooks; the pane row passes a row ref to its button root,
    # the composer menu row appends a 1x1 visibility anchor (no ref forwarding guarantee).
    assert "const [rowRef, near] = useNearViewport()" in pane
    assert pane.count("const preview = useSourcePreview(source, ctx, near)") == 2
    assert "return jsx(SourceRow, { source, selected, onSelect, preview, rowRef })" in pane
    assert "ref: rowRef || null," in pane
    assert "Visibility anchor for useNearViewport" in pane
    assert "style: { width: 1, height: 1, flex: '0 0 1px', pointerEvents: 'none' }" in pane
    # Only the shared hook still builds the preview query (no duplicate per-row queries).
    assert pane.count("queryKey: [ID, 'preview', source.id],") == 1


def test_composer_snapshot_menus_show_the_pane_picker_previews() -> None:
    """Every row in the composer's camera/screen menus carries the same live thumbnail the
    pane's picker shows (/preview?source_id=…&width=320 on the shared preview query cache,
    THUMB sized), so a window pick reads as a window and not just a label."""
    pane = PANE.read_text(encoding="utf-8")
    assert "function SnapMenuItem({ source, ctx, onPick }) {" in pane
    assert "queryKey: [ID, 'preview', source.id]," in pane
    assert "ctx.rest(`/preview?source_id=${encodeURIComponent(source.id)}&width=320`)" in pane
    assert "const item = source => rows.push(jsx(SnapMenuItem, { source, ctx, onPick }, source.id))" in pane
    # The pane's SourceRow wording/badges (window exe + minimized, camera badges).
    assert "${size} · ${source.exe || source.class || 'application'}" in pane
    assert "style: { ...THUMB, backgroundColor: 'rgba(0, 0, 0, 0.2)' }" in pane


def test_the_snapshot_overlay_opens_at_once_and_seeds_its_first_frame() -> None:
    """A webcam takes a second or so to wake, so the overlay is put up BEFORE /snap/start —
    the dialog lands with 'opening the camera…' — and the start route's first frame is seeded
    into the feed query cache instead of paying another /snap/frame roundtrip. A cancel during
    the opening still closes the session the late answer made."""
    pane = PANE.read_text(encoding="utf-8")
    assert "SNAP_SESSION.set(mine)" in pane
    assert pane.index("SNAP_SESSION.set(mine)") < pane.index("const result = await ctx.rest('/snap/start'")
    assert "queryClient.setQueryData([ID, 'snapframe', result.session_id], result.frame)" in pane
    assert "staleTime: 800," in pane
    assert "const feedSession = snap && snap.session_id ? snap.session_id : ''" in pane
    assert "? 'opening the camera…'" in pane
    assert ": 'capturing the frame…'" in pane
    assert "if (openSeqRef.current === seq) setSnapBusy(false)" in pane
    assert "openSeqRef.current += 1" in pane


def test_the_video_link_pane_wiring() -> None:
    """The link feature is only real if the pane embeds, places under Capture Rate, and supports any link."""
    pane = PANE.read_text(encoding="utf-8")

    # the row sits under Capture Rate (before the info box)
    cap = pane.index("jsx('span', { children: 'Capture Rate:' })")
    info = pane.index("hermes-pv-info rounded border")
    row = pane[cap:info]
    assert "placeholder: 'Paste any video link — YouTube, Vimeo, .mp4…'" in row
    assert "children: 'Watch'" in row
    assert "toEmbedUrl(linkDraft)" in pane
    # direct media play in a <video> with native controls; everything else uses an iframe
    # (YouTube embeds use a <webview> — see test_youtube_embed_host.py)
    assert "isDirectMedia(linkPlayerUrl)" in pane
    assert "jsx('video'" in pane and "controls: true" in pane
    assert "ref: linkFrameRef" in pane
    # the embed replaces the live img while a video-link watch runs (and while it is starting:
    # the player mounts first so its rect can be measured before /start)
    assert "(linkWatchRunning || linkStarting) && linkPlayerUrl" in pane
    assert "allowFullScreen: true" in pane
    # the start call posts the rect and a video-link id
    assert "source_id: sourceId" in pane and "video-link-${Date.now()}" in pane
    assert "rect," in pane
    # the rect stays fresh: a beat + resize/scroll listeners posting /video_rect
    assert "'/video_rect'" in pane
    assert "setInterval(push, 1000)" in pane
    assert "window.addEventListener('resize', push)" in pane
    # the selection gate is published for the link source like any other pick
    assert "await pushSelection(sourceId)" in pane


def test_the_video_link_pane_file_attach_and_status_lines() -> None:
    """A picked video file plays in the same player, and the status notes read as one line.

    Two things: an "Attach" button opens a native file picker whose selection becomes the
    pane's own <video> (via URL.createObjectURL, so no URL parsing is involved); and the
    pane's status area no longer stacks three separate lines (error / data.error / data.waiting)
    — it renders a single consolidated note.
    """
    pane = PANE.read_text(encoding="utf-8")

    # ── file attach ──────────────────────────────────────────────────────────
    # a hidden <input type="file"> the "Attach" button clicks
    assert "type: 'file'" in pane
    assert "accept: 'video/*'" in pane
    # the button label
    assert "children: 'Video File'" in pane
    # blob URLs play in the <video> path, not an iframe
    assert "createObjectURL" in pane
    # blob: urls are recognised by isDirectMedia (which now returns true for blob: URLs)
    assert "isDirectMedia" in pane and "blob:" in pane
    # the hidden file input is wired to attachFile
    assert "attachFile" in pane and "fileInputRef" in pane

    # ── consolidated status line ─────────────────────────────────────────────
    # the old three-line stack is gone: only ONE of error / data.error / data.waiting
    # can render at a time (nested ternary, not three independent `? jsx : null` rows)
    # the new pattern has 12 spaces before the `?` for data.waiting, vs 8 in the old layout
    assert "data.waiting\n        ? jsx" not in pane
    # the nested ternary chain replaces the stack
    assert "data.waiting\n            ? jsx" in pane
    assert "consolidated status note" in pane or "collapsed" in pane


def test_the_video_link_pane_paused_block_trimmed() -> None:
    """The paused-vision block is a single compact line, not four lines of text."""
    pane = PANE.read_text(encoding="utf-8")
    # the long "Watching keeps running, but nothing is sent..." sentence is gone
    assert "Watching keeps running, but nothing is sent" not in pane
    # the paused headline is kept (shorter)
    assert "Live descriptions paused" in pane or "descriptions are paused" in pane.lower()
