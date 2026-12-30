# Changelog

All notable changes to this plugin. Nothing before the first public release was published, so
`1.0.0` covers the whole plugin as shipped.

## [2.10.0] - 2026-12-29

### Added
- **YouTube ads are blocked in the pane's video player.** A posted YouTube link plays in a
  `<webview>` — a real top-level guest page — and Electron's webview tag lets the host inject
  into it (`insertCSS` / `executeJavaScript`, re-fired on every `dom-ready`). The pane now
  injects a small ad-blocker into the player page on every document load (first load, the
  sign-in round trip, every recovery remount):

  - **CSS** hides the overlay/banner ad containers (`.ytp-ad-overlay-container`,
    `.ytp-ad-player-overlay-flyout-cta`) — deliberately not the Skip button, which the poller
    still clicks.
  - **A 400 ms poller** clicks "Skip" (`.ytp-ad-skip-button-modern` / `.ytp-ad-skip-button` /
    the container's button) the moment it appears, and for unskippable ads — gated on the
    player's definitive `.ad-showing` class, so the main video is never seeked by mistake —
    jumps the ad to its end after a 2 s grace period (`video.currentTime = video.duration`).
  - No filter lists, no proxy, no extension, nothing to keep updated; the poller is idempotent
    per document (`window.__pvAdBlock`) and every injection is best-effort — a guest that
    refuses it plays the video unblocked rather than breaking the player. The watch now sees
    the video, not the ad.

  4 new tests in `tests/test_youtube_ad_block.py`: the injected script driven for real through
  node against a mocked DOM and clock (skip clicked, unskippable ad fast-forwarded, never
  seeks with no ad showing, no stacked pollers on double-inject) plus wiring assertions
  (514 passed, 1 skipped).

## [2.9.10] - 2026-12-25

### Added
- **A watched window playing video stays in the background instead of minimized.** A MINIMIZED
  window renders nothing — the watch only ever gets its frozen DWM thumbnail, so a video playing
  in a minimized window read as a still or a blur for as long as the watch ran. The loop now knows
  when its watched window is showing moving picture and keeps it out of the minimized state:

  - **Live frames that move mark the window as video** (percent similarity of two consecutive
    live frames below 90; independent of the user's describe threshold, and a frozen DWM
    thumbnail never counts as motion). Status reports it (`"video": true`).
  - **A minimized watched window is probed once per watch**: restored into the background for a
    moment without activation (SW_SHOWNOACTIVATE, placed directly behind the foreground window),
    then compared across up to three frame pairs over ~2.3 s (a just-restored window needs a
    beat before its first live frames composite, and a video's still opening must not read as a
    static page) — moving frames mean video and the window STAYS restored in the background; a
    still page (a document, an inbox) is minimized again right away, before the next tick.
    A restore that stays fully covered by the foreground window measures as still — correct:
    Chromium stops painting a fully covered window (the 2.9.9 finding), so without a partly
    visible region there are no live frames to see.
  - **It is minimized again only when the watch leaves video**: switching to a non-video source,
    or stopping the watch (SW_SHOWMINNOACTIVE — never an activation, the foreground window never
    changes). Switching directly to another window whose video was already seen leaves the old
    one restored, since its video is still going. If the user minimizes the video window
    themselves, the next tick restores it into the background again — the policy keeps video
    windows out of the minimized state, the user's own minimize included.

  Every step is no-activate: the foreground window, focus and z-order above the video window
  never change. New helpers `capture_windows.window_to_background` / `window_to_minimized`
  (Windows backend only; other platforms return False), facades `capture.keep_window_in_background`
  / `capture.minimize_window_in_background`, engine hooks `_probe_minimized_source` /
  `_keep_video_in_background` / `_note_video`, and the log events `video_window_detected`,
  `video_window_kept_background`, `video_window_minimized_again`, `minimized_window_not_video`.
  16 new tests in `tests/test_video_window_policy.py` (470 passed, 1 skipped). Verified end to
  end on a real Edge window playing a test video: minimized → probe restore → video detected →
  kept restored; a user minimize → restored again on the next tick; watch stop → minimized
  again — the foreground window (the user's own YouTube) stayed foreground throughout.

## [2.9.9] - 2026-12-25

### Fixed
- **A captured YouTube/video no longer comes back as a blur.** Chromium-based browsers (Chrome,
  Edge, Vivaldi, Electron apps) stop drawing frames once other windows cover them completely
  (native window occlusion), and Windows stops compositing a fully covered window too. A covered
  browser playing a video therefore serves its frozen last frame — YouTube's blurred ambient
  backdrop, or the page as it was — through every capture API (PrintWindow, DWM thumbnail,
  Windows Graphics Capture all returned the identical static frame, `mean abs diff 0.0` over 3 s).
  On an ON-DEMAND still (the snapshot session's opening still and retake, and the model's
  `peripheral_vision_snapshot` through `capture.grab_highres`) a covered, non-minimized window is
  now revealed for a moment **without activation**: raised to the top of the non-topmost z-order
  with SWP_NOACTIVATE, polled until its frame repaints (measured ~0.1–0.2 s for a 4K Vivaldi on
  YouTube and for Edge playing a local test video), captured, and restored directly beneath the
  window that covered it. The foreground window, input focus and WS_EX_TOPMOST never change, the
  restore runs in a `finally`, and any failure falls back to the plain grab.
- **The watch loop deliberately keeps the plain grab.** Revealing on the watch cadence would
  flash a background window over the user's work every tick; a covered window in the ambient
  watch still shows its last painted frame.

## [2.9.8] - 2026-12-25

### Changed
- **An `auxiliary.vision` backend leads the describe route when Hermes has one set up.** The
  precedence was inverted: an explicit `auxiliary.vision` pick is Hermes' own image route
  (`agent.image_routing._explicit_aux_vision_override`) and Hermes sends image work there even
  when the main model has native vision, so frames now follow that backend first. The session
  model sits underneath it as the fallback rung, so a pick that stops working (refused key,
  dead endpoint, missing model) still costs one call rather than the feature. With no aux pick
  the session model is the route, and a text-only session still walks Hermes' fallback list.
  An aux block without a model, or naming provider `auto`, is not a pick and leaves the session
  model in place (the route and the ladder now share one predicate for that).

- **Pane text reworded for the new order.** The 'Describing with' note reads `auxiliary vision —
  Hermes routes image work here`; the 'session model … cannot see' line only appears when
  Hermes actually reports the session model as text-only, and the paused-pane hint says
  descriptions follow the auxiliary vision model when one is set, otherwise this chat's model.

## [2.9.7] - 2026-12-25

### Changed
- **Capture control now switches the status-bar chip to Model mode.** When `/status` reports
  `model_snapshots.enabled`, the chip labels itself `Vision · Model`, applies the Model accent
  state, and its tooltip says the snapshot tool is handed to the model (plus the watched source
  when a watch is active). Returning capture control to User restores the regular watch/off
  label. The capture permission stays visible even if the watch is stopped.

## [2.9.6] - 2026-12-25

### Changed
- **Session-store reads are cached for 2s.** The store-backed session-model read opens
  SQLite (measured ~90ms cold) and runs on the pane/chip status poll (2.5s) and every
  describe tick. The cache mirrors `_hermes_cfg`'s pattern: a `/model` switch still lands
  within one poll, and an explicit no-session answer is never cached.

## [2.9.5] - 2026-12-25

### Fixed
- **Frames followed the config default instead of the live session model.** The dashboard API
  runs in the plugin host child (`plugins.isolation: host`), a process where the gateway's
  session registry does not exist, so every `from tui_gateway import server` lookup read an
  empty `_sessions` and routing silently fell back to `config.yaml`'s default
  (`model_source: config` on every watch_start). The resolver now answers from the profile
  session store — the same cross-process store `DashboardServices.recent_sessions` reads —
  whose `model` cell is the provider-qualified model of the on-screen conversation, with the
  routed provider from `model_config._context_route` (else the billing provider). The
  in-process registry lookup stays first for `isolation: in_process` installs.
- **Hermes' fallback chain is now a rung of the vision fallback list.** With no
  `auxiliary.vision` pick and a session model that cannot see, the walk order is proven ->
  declared -> `fallback_providers` (legacy `fallback_model` honored) -> name-suggested, so
  the rungs the session itself walks when its provider dies are tried before name guesses.
- Verified live: the mounted API now reports `active_source: session` with the session's
  real model, and the ladder skips the chain entry when it equals the (dead) session pair.

## [2.9.4] - 2026-12-25

### Changed
- **Capture control pill spacing.** Measured the live composer lane (renderer geometry probe:
  buttons at 2px box gaps, ~10px icon insets each side, so icon-to-icon whitespace is 22px
  while screen-icon-to-pill-border was 12px). The capsule now carries margin-inline-start
  10px so its border sits 22px from the screen icon — visually matching the gap between the
  two manual capture buttons.
- **Unloaded chip affordance.** The status-bar chip's crossed-out-eye (not running) state now
  shows a hollow right-pointing triangle after the label, echoing the pane-opening click.

## [2.9.3] - 2026-12-25

### Changed
- **Full-span, density-matched lash fans.** Both closed-eye fringes now span the bottom lid
  from point to point: the corner anchors are the almond points themselves ((1,26)/(159,26)
  on Choose-source, (1,16)/(97,16) on Stop), clipped at the oval border like the 2.7.5 lids.
  The Choose-source fan grows from 10 to 33 lashes so its density matches the Stop eye's 20
  across its 1.666x longer lid arc. The open (hover/live) eye gains a matching 33-lash fringe
  on the UPPER lid, mirroring the closed fringe about the almond's horizontal axis.

## [2.9.2] - 2026-12-25

### Changed
- **Flat capture control pill.** Removed the background highlights from the capture control
  capsule: the 4% capsule wash and the active option's 14%/18% accent fills are gone (the
  active option stays accent-colored with its inset ring and shadow, hover keeps its color).
  Borders, outlines, icons, and both option buttons are untouched, and the divider after the
  stacked Capture Control label is removed.

## [2.9.1] - 2026-12-25

### Changed
- **Denser lash fans.** The Choose-source eye's fringe doubles from 5 to 10 lashes and the
  Stop eye's quadruples from 5 to 20. Fans regenerate along the same lower-lid bezier arc
  with the same span, strokeWidth 0.9 / opacity 0.58, and the per-lash sweep interpolated
  from the old samples, so every tip still lands on the inside edge (ellipse metric
  1.023-1.050, matching the original fans) and the outermost lashes are the old endpoints.

## [2.9.0] - 2026-12-25

### Changed
- **Capture control pill scaled to ~90%.** The whole capsule shrinks uniformly: height
  1.75 -> 1.575rem, option text 11 -> 10px, stacked label 9 -> 8px, icons 13 -> 12px, with
  paddings, gaps, and the divider trimmed proportionally. Affects geometry only - colors,
  states, tooltips, and behavior are untouched.

## [2.8.9] - 2026-12-25

### Changed
- **Subtle iris texture.** The open eye's iris gains faint radial fibers (16 spokes from the
  pupil edge to just inside the rim, #8f8f8f at 55% opacity, 0.6-wide round caps) and a soft
  limbal ring (r 17.3, 1 wide) so the disc reads as an iris rather than a flat fill. Both sit
  under the solid black pupil and inside the lid-touching rim; geometry unchanged.

## [2.8.8] - 2026-12-25

### Changed
- **Vision fallback list when no auxiliary vision model is selected.** A text-only session model
  with no `auxiliary.vision` pick no longer keeps the describe route: `_route()` now walks
  Hermes' own vision fallback list — models proven to describe frames, then models declaring
  `supports_vision: true`, then name-suggested ones — and uses the first entry that is not the
  dead session route (`source: fallback_list`). Only an empty list keeps the session model, so
  the pane can still name what blocks the user. The desktop badge explains the fallback route,
  and the dead session model is still reported.

## [2.8.7] - 2026-12-25

### Changed
- **Buttons show only the drawn eye.** Removed the CSS oval chrome (border, radius, gradient fill, drop
  shadows) from both the Choose-source and Stop buttons; the pointed almond SVG is now the entire eye,
  so no leftover oval pokes out past the corner points.
- **Pupil spans the eye vertically.** The open eye's iris/pupil disc now reaches the inner edges of the
  upper and lower lids at top and bottom center (radius 17.975 = lid min-distance 18.975 minus half the
  2-unit lid stroke), staying inside the almond everywhere else. The iris is a mid
  silver-grey (#a8a8a8) so it reads against the pupil, which is a smaller black disc
  at eye center.
- **Stop button has five lashes.** The two new lashes sit between the center lash and
  each outer one, rooted on the lower lid with tips reaching the inside edge of the
  oval (max ellipse metric 1.044, matching the neighboring lashes) exactly like the
  Choose-source eye.

## [2.8.6] - 2026-12-25

### Fixed
- **Eyelashes touch the inside edge of the oval.** On both closed-eye buttons the three
  inner lashes floated above the oval border while only the outer lashes reached it.
  Each inner lash now extends along its own end tangent until its tip lands just past
  the inside edge (Choose-source lashes 2–4 extended ~4.3 / 7.0 / 4.3 viewBox units;
  Stop lashes 1–3 extended ~2.1 / 3.8 / 2.1), so every lash meets the border and is
  clipped by it exactly like the outer lashes.

### Tests
- Tests: full suite green; ruff clean; `hermes plugins validate` passed; JS OK.

## [2.8.5] - 2026-12-23

### Fixed
- **Serialized engine `start()` / `stop()`.** Added a reentrant lifecycle lock around the
  full start/stop bodies and moved the new stop-event creation inside the state lock, so
  concurrent API start/stop calls can no longer overwrite each other's stop event or leave
  a stale thread reference between lock sections. (The 2.8.4 generation/stop-event guard
  prevents stale loops; this closes the remaining start/stop interleaving.)

### Tests
- Tests: engine lifecycle + status heartbeat + unload stop suites (16) pass; full suite
  green; ruff clean; `hermes plugins validate` passed; JS OK.

## [2.8.4] - 2026-12-23

### Fixed
- **Watch-engine lifecycle race.** `stop()` only joins the capture thread for 2 s; a loop
  stuck in a native camera read or a slow describe outlived the join, and a restart then
  swapped in a fresh unset `_stop` event so the old loop resumed alongside the new watch —
  able to grab the new source, publish over its status, and on exit release the new watch's
  camera / write a terminal status. Each run now owns a per-thread stop event, generation
  number and source; `start()` increments the generation, `stop()` invalidates the current
  generation, stale loops exit at the next checkpoint without publishing, writing terminal
  status, or releasing the camera, and `_publish` ignores stale runs.
- **`POST /start` input validation before source resolution.** Invalid or out-of-range
  `interval_ms` (`500–600000`) and non-numeric/non-finite `threshold` now return
  `{"ok": false, "error": ...}` before resolving/probing a source (previously `ValueError`
  / 500, and a camera probe could be aborted for a rejected request). `_Engine.start()` and
  `set_interval()` also cap the interval at 600 000 ms.
- **`GET /preview` docstring/dead locals.** Moved the docstring back to the first statement
  (it was previously unreachable as `__doc__`) and removed unused outer `method`/`waiting`
  locals in the picker path.

### Tests
- New `tests/test_engine_lifecycle.py` (6 tests): stale generations never publish/write/
  release, restarts get fresh generation + stop event, a loop superseded mid-grab exits
  before mutating state and keeps its original source, `/start` rejects bad interval/
  threshold before resolving a source, the engine caps huge intervals, and concurrent
  start/stop calls are serialized. Full suite **429 passed / 1 skipped**; ruff clean;
  `hermes plugins validate` passed; JS OK; harnesses green.

## [2.8.3] - 2026-12-23

### Changed
- **Sidebar header uses title design B: hairline wordmark.** The title is now a tracked
  uppercase `PERIPHERAL VISION` wordmark (`0.65625rem` / 700 / `.18em` tracking / uppercase),
  with “Vision” in accent, flanked by two 18 px fade hairlines (`hermes-pv-head-rule`,
  `.is-right` reversed) that grade to 55 % accent at the title and fade outward. The 6 px
  live status dot remains beside it; no badge, no gradient text fill.

### Tests
- Pane test + harness `pane.mjs` (51/51) assert the hairline markup/CSS, uppercase tracked
  title rule, accent word, and live dot. Full suite green; ruff clean;
  `hermes plugins validate` passed; JS OK.

## [2.8.2] - 2026-12-23

### Changed
- **Composer Model pill icon is now a custom eye + sparkle mark.** Replaced the stock
  `copilot` codicon with an inline 16×16 SVG (eye arc + pupil + four-point sparkle),
  rendered at `0.8125rem` / 13 px via `.hermes-pv-model-glyph`, `currentColor` so it takes the
  active accent; the User side keeps its `account` icon.
- **Sidebar header eye icon removed.** The pane title now starts directly with the solid
  two-tone **Peripheral Vision** wordmark (live status dot still appears while running);
  `.hermes-pv-head-badge` markup/CSS removed, header `aria-label` unchanged.

### Tests
- Pane test + harness `pane.mjs` (51/51) assert the custom glyph paths/classes, absence of
  the `copilot` codicon, no header badge or Codicon in the title row, and the kept title/dot.
  `snap.mjs` 27/27 updated for the SVG child. Full suite green; ruff clean;
  `hermes plugins validate` passed; JS OK.

## [2.8.1] - 2026-12-23

### Changed
- **Choose-source oval resized to human-eye proportions.** `min-width` 11.25rem → `10rem`
  (180 → 160 px), `height` 2.25rem → `3.2rem` (36 → 51.2 px): aspect **3.1:1** instead of
  5:1; padding `0 1.75rem` → `0 1.25rem` (label still fits). Stop stays 6.1rem × 2.05rem
  (3:1).
- **Open-eye art scaled with the oval:** ring `2rem` → `3rem` (48 px = 30 % width / 94 %
  height), inner circle `0.8125rem` → `1.125rem` (18 px = 38 % of ring). Stop unchanged
  (32 px / 13 px).
- **Closed-eye SVG regenerated for the new aspect:** `viewBox 180×38` → `160×52` with
  edge-to-edge lids (`M0 20C40 35 120 35 160 20` / `M0 23C40 40 120 40 160 23`) and five
  swept-fan lashes re-laid to reach y≈45 (same `strokeWidth 0.9`, `opacity 0.58`) so they
  aren't vertically stretched.
- README notes the new proportions.

### Tests
- Pane test + harness `pane.mjs` (51/51) assert the 10rem × 3.2rem oval, `0 1.25rem` padding,
  48 px ring, 18 px inner circle, 160×52 closed-eye viewBox and re-laid lid/lash paths.
  Full suite green; ruff clean; `hermes plugins validate` passed; JS OK.

## [2.8.0] - 2026-12-23

### Added
- **`pre_tool_call` hook keeps screenshot duty on Peripheral Vision while Capture control =
  Model.** When `model_snapshots` is on, `computer_use` calls with `action='capture'` are
  blocked with a message pointing the model to `peripheral_vision_snapshot` (which adds
  cameras, per-monitor targets, `rect` crops, and minimized windows); other `computer_use`
  single actions have `capture_after` forced to `false` so no post-action screenshots ride
  along. `program` and `run_steps` are left untouched (their captures are intrinsic to the
  control loop), as are clicks/typing; with Capture control = User, `computer_use` works
  normally. Any internal hook error fails open so the dedup nudge can never lock the tool
  out. Registered in `register()` and declared in `provides_hooks` (`pre_tool_call`).
- README documents the hook beside Capture control.

### Tests
- `tests/test_model_snapshot_tool.py`: three hook tests cover User vs Model gating, both
  scopes, non-`computer_use` tools, `capture_after` suppression on single actions,
  `program`/`run_steps` untouched, and fail-open on malformed args/errors; registration test
  expects `["pre_llm_call", "pre_tool_call"]`. Full suite green; ruff clean;
  `hermes plugins validate` passed.

## [2.7.9] - 2026-12-23

### Changed
- **Closed-eye eyelashes now use the swept-fan style (idea A).** Choose-source has five
  curved Bezier lashes instead of seven straight ticks — outer lashes sweep outward and are
  longer, the center lash is shorter, each at `strokeWidth 0.9` and `opacity 0.58` so it sits
  quieter than the 2 px lids. Stop gets three curved lashes in the same style (outer + short
  center + outer, `strokeWidth 0.9`, `opacity 0.58`). The edge-to-edge lids are unchanged.
- **Positioning updated with the advantages over computer use** in README (new “How it goes
  beyond computer use” section), `plugin.yaml`, `dashboard/manifest.json`, and the GitHub
  repository description: webcam capture, per-monitor grabs, native-detail crops, background
  minimized-window capture, watched-source context, and the user-chosen Any/Chosen Source
  privacy scope (plus ambient watching).

### Tests
- Pane test + harness `pane.mjs` (51/51) assert the five/three curved lash paths, `0.9`
  strokeWidth, `0.58` opacity, and absence of the old straight ticks/extra lashes. Full suite
  green; ruff clean; `hermes plugins validate` passed; JS OK.

## [2.7.8] - 2026-12-23

### Changed
- **Source button labels no longer carry a trailing ellipsis.** “Choose source…” and
  “Change source…” are now `Choose source` / `Change source`; tooltips and aria-labels are
  unchanged.

### Tests
- Pane test + harness `pane.mjs` assert the new labels and the absence of the ellipsis text.
  Full suite green; ruff clean; `hermes plugins validate` passed; JS OK.

## [2.7.7] - 2026-12-23

### Changed
- **Sidebar header refined (design option A).** Header row gap tightened to `8px`. The eye
  badge is now a `24px` / `8px`-radius neutral chip at rest (`--ui-text-primary` 5 % fill,
  `--ui-stroke-secondary` inset ring, `14px` glyph) and only gains the accent `18 %` fill,
  `42 %` accent ring and `14px` glow while `is-live`. The title is a solid **two-tone
  wordmark** — `Peripheral` in `--ui-text-primary` + `Vision` accent at 700 weight,
  `0.9375rem` / 600 tracking `.012em` — matching the tab label and replacing the fragile
  gradient `-webkit-text-fill-color` fill. While running, a `6px` accent status dot with a
  `3px` 16 % halo appears beside the title; the header's `aria-label` reads
  “Peripheral Vision — live” in that state.

### Tests
- `tests/test_pane_helpers.py`: new header test + assertions cover the neutral 24px badge,
  live-only accent badge, solid two-tone markup/CSS (no `background-clip` or
  `-webkit-text-fill-color`), live dot, aria-label, and 8 px header gap. Harness `pane.mjs`
  51/51 checks the two-tone title tree and header CSS. Full suite green; ruff clean;
  `hermes plugins validate` passed; JS OK.

## [2.7.6] - 2026-12-23

### Changed
- **Rides-your-turns dropdown order is now default first: `on mention`, then `on change`,
  then `every turn`.** Reordered the desktop `INJECT_MODES` array (and its comment) from
  everyday-first to default-first, and aligned both backend `INJECT_MODES` tuples to
  `("on_mention", "on_change", "always")` so the built-in default stays first. Default
  behaviour is unchanged (`DEFAULT_INJECT_MODE = "on_mention"`, pane fallback
  `|| 'on_mention'`). README modes table reordered to match.

### Tests
- Pane test asserts the dropdown order (`on_mention` < `on_change` < `always`); inject-mode
  API test pins `INJECT_MODES == ("on_mention", "on_change", "always")` with the default
  first; harness `pane.mjs` 49/49 checks the reordered option sequence. Full suite green;
  ruff clean; `hermes plugins validate` passed; JS OK.

## [2.7.5] - 2026-12-23

### Fixed
- **Closed-eye eyelids now touch the outer edges of the oval on both buttons.** The SVG
  eyelid curves start/end at the full viewBox width (`x=0` → `180` on Choose-source,
  `x=0` → `98` on Stop) instead of being inset, so both lines run edge-to-edge and meet the
  oval sides (the art overlay's `border-radius` clips them exactly at the border).
- **Eyelashes are thinner than the lids.** Each lash path now sets its own `strokeWidth`
  (`1.1` on Choose-source, `1` on Stop) while the eyelids keep `2` / `1.8` px.

### Tests
- `tests/test_pane_helpers.py` + harness `pane.mjs` (49/49): assert the edge-to-edge lid
  paths (`M0 16…180 16`, `M0 18.5…180 18.5`, `M0 11…98 11`, `M0 14.5…98 14.5`) and the thinner
  per-lash `strokeWidth` (1.1 / 1). Full suite green; ruff clean; `hermes plugins validate`
  passed; JS OK; rendered dark/light state mockup visually confirmed.

## [2.7.4] - 2026-12-23

### Changed
- **Closed eyelids and lashes now span the entire oval, and the open iris is centered
  again.** The Choose-source button is back to its single-row oval (`2.25rem`, gap `7px`,
  art overlay `inset:0` behind the label); the open ring + iris returned to its original
  centered size/placement (`2rem` ring, `0.8125rem` iris) and crossfades in on hover / live.
  The closed state is a full-oval SVG (`viewBox 0 0 180 38`, `preserveAspectRatio: none`,
  width/height 100 %) with two nearly touching eyelid curves (~5.5-unit center gap),
  seven lashes distributed across the full width, stroke 2 px and accent 64 % so the lids
  remain visible behind the label.
- **Stop's closed eye now spans its whole oval too**: full-size inset SVG
  (`viewBox 0 0 98 32`, `preserveAspectRatio: none`), two sealed eyelid curves, five lashes
  across the width, stroke 1.8 px, accent 64 %.
- README pane notes updated for the full-oval closed eye and centered open iris.

### Tests
- Pane test + harness (`pane.mjs` 49/49): source button asserts the single-row `2.25rem`
  layout, full-oval closed SVG (180 × 38 paths, 7 lashes, preserveAspectRatio none), restored
  `2rem`/`0.8125rem` centered ring+iris CSS, default-closed / hover+live crossfade; Stop
  asserts the 98 × 32 full-oval two-lid/5-lash SVG and inset art CSS. Full suite green;
  ruff clean; `hermes plugins validate` passed; JS OK; dark/light state mockup visually
  reviewed.

## [2.7.3] - 2026-12-23

### Changed
- **The main Choose-source button now rests as a closed eye and opens on hover / while a
  source is selected.** Its art is a 22 px stack above a label row (`hermes-pv-eye-btn-row`,
  button `2.9rem` tall, column layout): a closed-eye SVG (two nearly touching eyelids +
  five lashes, accent 58 %) is visible by default; the open ring + iris icon (28 px ring,
  0.75rem iris) crossfades in (`opacity` + slight scale, `.22s` ease) on
  `:hover:not(:disabled)` and whenever `.is-live` is set — so it stays open while watching
  and smoothly closes again when stopped / on mouse-leave.
- **Both closed-eye buttons now draw two nearly-touching eyelid curves sealed at the center**
  (upper `M3 8.2C10 14.6 36 14.6 43 8.2`, lower `M3 11C10 17.4 36 17.4 43 11`, ~2.5 px gap
  mid-eye) plus five downward lashes, in the shared 46 × 22 viewBox (Stop art 46 × 22 px;
  Choose closed layer 46 × 22 px). Reads as an actual closed eye rather than a single arc.
- README pane notes updated for the closed/open eye source button and the closed-eye Stop.

### Tests
- Pane test + harness (`pane.mjs` 49/49): source button asserts the stacked open/closed art,
  ring+iris group, closed SVG lid/lash paths, default-closed CSS and hover/live open
  crossfade selectors, label row, `2.9rem` height; Stop test asserts the two-lid SVG and
  46 × 22 art. Full suite green; ruff clean; `hermes plugins validate` passed; JS OK;
  dark/light four-state mockup visually checked.

## [2.7.2] - 2026-12-23

### Changed
- **The Stop button is now a smaller closed-eye twin of the Choose-source button.** Same
  oval style: `border-radius:50%`, accent border (44%), accent gradient fill (22% → 7%),
  inset ring and drop glow, hover lift/glow, focus ring — scaled down to 6.1rem × 2.05rem
  (vs 11.25rem × 2.25rem). Behind the centered `Stop` label sits a drawn **closed-eye** motif:
  an inline SVG closed-lid arc with five lashes (46 × 20 px, accent 58 %, `z-index:0` under the
  `z-index:1` label), wide enough to extend past the word so it reads clearly; the label gets
  a subtle text shadow for contrast. The old square stop glyph is gone.

### Tests
- `tests/test_pane_helpers.py` + harness `pane.mjs`: the Stop test asserts the SVG lid/lash
  paths, the closed-eye oval CSS matching the Choose-source gradient/glow, no old glyph, and
  the existing running-gated preview/history collapse. `pane.mjs` 47/47; full suite green;
  ruff clean; `hermes plugins validate` passed; JS OK; dark/light mockup visually checked.

## [2.7.1] - 2026-12-23

### Changed
- **Stop is now a real button in the sidebar while a watch runs.** Replaced the SDK ghost
  Button (which read as plain text) with a plugin-styled pill: plain `<button>` with
  `.hermes-pv-stop-btn` — 1 px stroke, 7 % text fill, `999px` radius, `min-width:5.25rem`,
  hover accent tint, active press, focus ring — plus a 7 px stop-square glyph before `Stop`,
  centered in `.hermes-pv-subrow` directly under the eye-shaped source button; tooltip/aria
  "Stop watching…".
- **A stopped watch closes the preview and the historical descriptions box.** The big preview
  image is now gated on `running` (`running && gateOpen && preview.data.ok`) so the cached
  `/preview` frame no longer lingers under a stopped watch; the readings-history box renders
  only while running — the last run's `recent` entries are hidden and the empty "no
  descriptions yet" panel is gone.

### Tests
- `tests/test_pane_helpers.py` + harness `pane.mjs`: new
  `test_stop_is_a_real_button_and_stopping_closes_preview_and_history` asserts the Stop button
  markup/CSS, absence of the old ghost `Button`, the running-gated `shot`, the running-gated
  descriptions box, and no "no descriptions yet" fallback. `pane.mjs` 47/47; full suite green;
  ruff clean; `hermes plugins validate` passed; JS OK; rendered dark/light pane mockup checked.

## [2.7.0] - 2026-12-23

### Changed — a sleek scope popup replaces the Capture Control mode gate
- **Capture Control is gone from Rides your turns.** The select is back to its three ambient
  modes (`on change`, `every turn`, `on mention` — the default); the `tool_only` value was
  removed from both halves' `INJECT_MODES` (legacy env/file picks fall back to the default).
  A model tool call remains strictly non-ambient: it never licenses `on_mention` text.
- **Clicking Model in the composer opens a scope popup** instead of a one-click hand-over.
  The dialog (`hermes-pv-scope-dialog`, `ScopeOption` radio cards with `globe` / `eye` icons
  and a `check` badge) offers **Any Source** (default — list & snapshot any display, window
  or camera, not just the watched one, no watch needed for an explicit `source_id`) or
  **Chosen Source** (only the source currently chosen in the sidebar, listing returns just
  it, a running watch is required). Cancel aborts; the primary button says
  `Hand over to model` when enabling and `Save scope` when Model is already active (clicking
  Model while lit reopens the popup to change the scope). Clicking User revokes immediately.
- **Scope is persisted and enforced:** new state file `model_scope` (`any` default / `chosen`)
  written by `POST /model_snapshots {enabled, scope}` (validated; unknown scope refused) and
  published by `/status` as `model_snapshots: {enabled, scope}`. The agent-half tool reads
  `model_scope()`: Any Source keeps `action='list'` + any `source_id`; Chosen Source's
  `action='list'` returns only the watched/chosen source (no enumeration), snapshots only
  that source (running watch required), and refuses other ids with `not_in_scope` /
  `chosen_source_id`. Refusals: `needs_handover`, `needs_watch`, `needs_source`,
  `not_in_scope`.
- **Tooltip + sidebar cleanup:** the Model button's tooltip now states the hand-over opens
  the Any Source / Chosen Source popup and that **Rides your turns defaults to on mention**
  (so the model only sees a frame when it asks); the active tooltip names the current scope
  and click-to-change. The sidebar's Capture control info block (and its `captureModeOn` /
  `modelCaptureOn` / `injectModeLabel` wiring) is removed. The tool schema/description and
  README now describe Capture control + scope instead of the double gate.

### Tests
- **418 passed / 1 skipped** (+4 net): scope-gate tests replace the double-gate tests
  (Any default works with `on_mention`, Chosen lists only the chosen source and refuses
  `window-42` with `not_in_scope`, Chosen with no chosen source / no running watch, scope
  normalization, backend scope validation + `/status` publication, `model_scope`/file
  agreement). Injection tests cover the removed `tool_only` fallback/refusal. Pane + harness
  (pane 45/45, snap 27/27, run 21/21) assert the popup markup/CSS, the Model tooltip wording,
  and the removed dropdown option/sidebar block. `ruff` clean, `hermes plugins validate`
  passed, JS OK; rendered dark/light popup mockup checked.

## [2.6.2] - 2026-12-23

### Fixed (CI green)
- **`_ffmpeg_candidates` keeps a `shutil.which` hit even when it is not an absolute file path.**
  The previous `os.path.isfile` filter dropped a bare `"ffmpeg"` returned by a monkeypatched
  `shutil.which` (and any resolver that returns a PATH command name), so the camera-moniker
  test failed on CI runners with no ffmpeg. A `which` result is already proven executable on
  PATH; `C:\tools\ffmpeg\bin\ffmpeg.exe` remains a fallback candidate as before.
- **The `_is_blank` test no longer needs numpy.** CI installs `pytest fastapi Pillow` only, so
  the test's `import numpy` got the conftest stub (no `zeros`). It now uses a tiny numpy
  stand-in and asserts the `arr[::4, ::4]` sample slice plus the 2.0 threshold — same check on
  the runner and on a developer box.

### Tests
- Full suite **414 passed / 1 skipped**, ruff clean, `hermes plugins validate` passed; GitHub
  Actions matrix (3.10 / 3.11 / 3.13) green after this push.

## [2.6.1] - 2026-12-23

### Performance
- **Picker thumbnails load lazily.** The pane picker rows (`PreviewRow`) and the composer
  `SnapMenuItem` rows shared two copies of the preview query and mounted every row eager: a
  150-window picker fired 150 `/preview` captures at once. Both now use one shared
  `useSourcePreview` hook plus a per-row `useNearViewport` IntersectionObserver (280 px
  margin, disconnected after first entry; active immediately when the observer is absent). The
  pane row passes a row ref to its button root; the composer row appends a 1×1 visibility
  anchor (SDK `DropdownMenuItem` does not guarantee a forwarded ref). Quiet cameras still
  return no preview.
- **Backend preview captures are bounded.** `_PICKER_PREVIEW_GATE` (a process-wide
  `threading.BoundedSemaphore(4)`) wraps the grab + resize + JPEG encode in `/preview`, so a
  burst of picker requests queues instead of stacking hundreds of capture threads.
- **`window-<hwnd>` resolves without an EnumWindows sweep.** New `capture.window_source(hwnd)`
  → `capture_windows._window_info` (shared with `list_windows`, same schema/label/badge)
  powers `plugin_api._source_from_id` and the model tool's `_tool_source_from_id` (both keep
  the listing fallback). Every `/preview`, `/snap/start`, pick and model snapshot for a window
  id used to re-enumerate and exe-look-up the entire desktop. Live probe: direct lookup
  returned the identical id/label/keys for a real window.
- **Exe lookups cached 20 s** (`_WINDOW_EXE_CACHE`, bounded 256): `/sources` is polled every
  5 s while a picker is open and previously OpenProcess-ed every window each time. Measured
  live: `/sources` 72 ms cold → 43 ms warm.
- **`_is_blank` samples every 4th pixel** (`np.asarray` + `arr[::4, ::4]`, same 2.0 threshold)
  instead of full-frame `np.std` — a 4K PrintWindow frame (~25 MB) no longer pays a full-array
  std on every window watch tick and every picker thumbnail.

### Fixed
- **Linux backend:** the pending work is completed and tested — `cv2` import is optional
  (displays/windows keep working without OpenCV; camera list returns `[]` and a camera grab
  raises a clear error), and on KDE Plasma Wayland `spectacle -b -n -f -o <tmp>` captures
  silently (no portal dialog) before the portal path; the temp PNG is cropped to the monitor
  rect and always removed.

### Tests
- +8: lazy preview hook/harness (pane 46/46, snap 26/26, run 21/21), the bounded preview gate
  (blocks on a held semaphore, completes after release, camera still released), direct
  `window_source`/`_source_from_id` lookup + listing fallback, `_window_exe` TTL cache,
  strided `_is_blank`, Spectacle Wayland capture + cleanup, and cv2-absent camera behavior.
  **414 passed / 1 skipped**, ruff clean, `hermes plugins validate` passed, JS OK.

## [2.6.0] - 2026-12-23

### Changed — double-gated model capture: "Capture Control" in Rides your turns
- **"Rides your turns" has a "Capture Control" option** (value `tool_only`; it replaces the
  old "never" label — same non-ambient sharing, now the explicit model gate). In Capture
  Control mode no ambient descriptions ride turns; the model's `peripheral_vision_snapshot`
  works ONLY while this option is picked in the pane **AND** Capture control beside + is set
  to Model. Both gates are deliberate: a stray Model click in the composer in any other mode
  (on change / every turn / on mention) is refused with `{"needs_mode": true, "mode": …}` —
  the extra gate against accidents. The old model-sourced-mention path is removed: a tool
  call no longer licenses `on_mention` ambient text (`on_mention` takes user-message mentions
  only; `on_mention` tooltip updated accordingly).
- **Model mode reaches any source, and the UI now says so.** With both gates on, the tool's
  `action='list'` + `source_id` covers **ANY** listed display/window/camera (not just the
  watched source; no watch is needed for an explicit id). Communication added:
  * the "Rides your turns" **Capture Control** tooltip: no ambient sharing, ANY source, two
    deliberate gates, stray composer Model refused elsewhere;
  * the composer Capture control **User / Model tooltips**: the extra gate + "ANY listed
    source, not just the watched one";
  * the sidebar info block gains a **Capture control** group whenever either half is on:
    `Model — any source` + "the model may list and snapshot ANY display, window or camera —
    not only the watched one", `Model — gated (Rides your turns is <label>)` + "extra gate:
    pick Capture Control…", or `User — waiting for Model beside +` + "the model stays
    refused until Capture control beside + is set to Model";
  * the tool schema description now says DOUBLE-GATED, names Capture Control mode and the
    two gates, and states ANY listed source (not just the watched one).
- Refusal flags: `needs_handover` (composer Capture control is User) and **`needs_mode`** (mode
  is not Capture Control; carries `mode`). Sidebar/tooltips/README updated.

### Tests
- `tests/test_model_snapshot_tool.py`: double-gate refusals across `always`/`on_change`/
  `on_mention`, hand-over + Capture Control success, strictly non-ambient after a tool call,
  any-source schema text; obsolete model-sourced-mention tests removed. `test_pane_helpers.py`
  + harness `pane.mjs` assert the Capture Control option/hints, updated tooltips and the new
  sidebar Capture control group. Full suite green, ruff clean, `hermes plugins validate`
  passed.

## [2.5.2] - 2026-12-23

### Changed
- **The Blink-rate box is ~25 % narrower — sized to what it actually needs.** The input rule
  goes from `width:10.75rem` to `width:8rem` (height stays `1.5rem`, padding `8px`), and the
  placeholder hint is shortened from `"e.g. 5s, 1.5s, 500ms"` to `"5s, 1.5s, 500ms"` so it fits
  the smaller box without clipping (measured 79 px inside the 110 px content area at 12 px
  Segoe UI; the full "seconds like 5s or 1.5s, or milliseconds like 500ms … empty = 5s" hint
  stays in the title, aria-label and tooltip). Checked visually in dark and light renders.

- **Renamed "Blink rate" → "Capture Rate."** The pane label, aria-label, title, tooltip and
  the parser's validation messages now all say **Capture Rate** (the input behavior is unchanged).
- **The model-in-use text block is tidier and uses new lines.** It was one run-on span with
  parentheticals ("describing with provider · model (auxiliary vision — …)"); now each group is
  a little flex column on the plugin's own stylesheet (`.hermes-pv-info-*`): a muted
  **Describing with** label, the model on its own indented line, its source note on its own
  indented line ("this session" / "auxiliary vision — the session model cannot see" / "config
  default — no live session reported yet"), then a **Watching** label with the eye glyph +
  source on its own line (or "nothing watched yet"), with the auxiliary/candidates notes below.

### Tests
- `tests/test_pane_helpers.py`: placeholder assertion updated to the compact hint; new
  assertions for the Capture Rate labels/errors and a new
  `test_the_model_info_block_is_organized_into_separate_lines` (labels, indented value/note
  lines, no old inline parentheticals, `.hermes-pv-info-*` CSS). Harness `pane.mjs` asserts
  the input rule's `width:8rem;height:1.5rem`, the Capture Rate label, and the tidied info
  block; `406+1` tests pass, ruff clean, `hermes plugins validate` passed.

## [2.5.1] - 2026-12-23

### Changed
- **The Choose-source button's eye glyph is gone; the eye is now drawn behind the label.**
  Inside the wide elliptical button a decorative layer (`aria-hidden`, `pointer-events:none`,
  centered, clipped by the ellipse) draws an outer circle outline (ring: 2rem, 1.5px accent
  border) and a smaller filled iris circle (0.8125rem, accent fill + hairline ring) concentric
  at the button's center, behind the `z-index:1` label. Ring/iris brighten on hover and in the
  live (`is-live`) state; off-state intensities stay subtle (ring 36%, iris 24%) so the label
  text reads cleanly over the drawing — checked in dark and light. The old `Codicon eye` icon
  span is removed; the busy spinner moved to its own `.hermes-pv-eye-busy` layer.

### Tests
- `tests/test_pane_helpers.py` + harness `pane.mjs`: the button block carries no Codicon and no
  `hermes-pv-eye-btn-icon`; art layer comes first, label second; ring + iris markup order and
  their concentric CSS (circle outline, filled iris, `left/top:50%`, `translate(-50%,-50%)`,
  label `position:relative;z-index:1`) are asserted. `pane.mjs` 32/32; 406 passed / 1 skipped.

## [2.5.0] - 2026-12-22

### Changed
- **Blink rate is a typed value now, not a dropdown.** The pane's Blink rate row renders a text
  input with a format hint (`placeholder: "e.g. 5s, 1.5s, 500ms"`; the title, aria-label and
  tooltip spell it out: seconds like `5s` or `1.5s`, or milliseconds like `500ms`; range
  0.5s–600s; **an empty box means the 5-second default**). A bare number counts as seconds
  (`5` == `5s`). The box commits on Enter or blur (Escape cancels), parses locally before
  POSTing `{interval_ms}` to `/interval` (bad formats never cost a round-trip), shows the error
  line for bad/out-of-range input, skips the POST when the value didn't change, and displays
  the current value in a compact human format (`5s`, `1.5s`, `500ms`). The fixed `INTERVALS`
  list and its Select are gone; README + Snapshots note updated accordingly.
- **The Choose-source button is a centered, eye-shaped oval under the title.** The pane header
  row is centered (eye badge + gradient "Peripheral Vision" title) and the source button sits
  centered directly beneath it: a plain `<button>` on the plugin's own stylesheet with an
  elliptical (50% border-radius) outline on an 11.25rem × 2.25rem box, accent gradient fill,
  an eye icon (swapped for the spinner while busy) and the `Choose source…` / `Change source…`
  label; the outline/glow lights up (`is-live`) while the watch runs. `Stop` moved to its own
  centered row below so the eye button stays dead-center.

### Tests
- `tests/test_pane_helpers.py`: the old pill/dropdown assertions are replaced with the manual
  blink-input checks (default 5000, parser/format helpers, placeholder/title hints, blur/Enter
  commit, no `INTERVALS`) and the centered eye-button checks (centered header/row/subrow CSS,
  elliptical outline rule, eye icon + label markup, old pill gone). Harness `pane.mjs` is now
  27/27 and exercises `parseBlinkInput` / `formatBlink` directly from the shipped source
  (`""`→5000, `5`/`5s`→5000, `1.5s`→1500, `500ms`→500, bounds, bad text, round-trip).
  **405 passed / 1 skipped** (Python), ruff clean, `hermes plugins validate` passed.

## [2.4.3] - 2026-12-22

### Changed — faster picker camera previews (no always-on webcam)
- **Camera thumbnails skip the watch-mode negotiation.** `/preview` now passes
  `camera_preview: True` to the grab: a cold-open camera keeps the driver's default opening mode
  (640x480 YUY2 on the C920 — reads are 0–86 ms) instead of negotiating the watch's 2304x1536
  still mode (~2–3 s of `cap.set` calls). The full mode is still negotiated when the camera is
  actually picked/watched, and a preview-opened handle that a real capture reuses is upgraded in
  place (the `preview` flag is cleared under `_CAM_LOCK`), so the watch never reads thumbnail
  resolution. The ffmpeg fallback no longer remembers a thumbnail's default-mode frame size as
  the watch's capture mode (`remember=not preview_fast`).
- **Preview camera lingers briefly, then closes itself.** On Windows the camera a thumbnail
  opened stays warm for `PV_CAMERA_PREVIEW_LINGER_S` (default 10 s, clamped 0–120, `0` = release
  immediately) so a follow-up preview — composer row + pane row, reopening the menu,
  hover-then-click — is near-instant; a timer then releases it (LED off). The timer calls
  `release_camera_if_preview()`, which only closes a handle still flagged `preview`; a
  watch/snapshot capture clears that flag, so the linger can never close a camera in use.
  Non-Windows backends (no preview flag) keep the old release-immediately rule.
- **Measured live** (C920 in the plugin backend): cold preview **3.3–4.4 s** → repeat within the
  linger **65–250 ms** → after 11.5 s idle cold again (**3.0 s**) = the timer had released the
  camera. The ~2–3 s mode negotiation is gone from every preview; the remaining cold cost is the
  DSHOW device open itself (~1.5–2.5 s), which cannot be removed without keeping the camera on.

### Fixed
- **Mount-time reload ordering in `plugin_api.py`:** the plugin's own capture modules (the
  `capture` facade + `capture_windows` / `capture_linux` / `capture_macos`) are now reloaded
  **before** `from capture import …`, so a freshly remounted API neither fails on newly added
  facade functions nor keeps calling the previous `capture` facade. (Found live: the new API
  wasn't taking effect because a stale `capture` module predated the new functions.)

### Tests
- +5: preview grab skips mode negotiation and upgrades a preview handle in place; `/preview` on a
  camera carries the `camera_preview` hint while displays don't; the linger timer releases via
  the preview-only release and a newer request cancels the older timer; `PV_CAMERA_PREVIEW_LINGER_S=0`
  / unsupported backend release at once; `release_camera_if_preview()` only closes preview handles.
  **405 passed / 1 skipped.**

## [2.4.2] - 2026-12-22

### Fixed
- **The model tool no longer opens virtual/quiet cameras through a guessed `camera-N`
  `source_id`.** The picker hides quiet cameras (opening Phone Link's virtual camera pops its
  stream window; waking a headset/phone is a side effect nobody asked for), but
  `source_id: "camera-1"…"N"` resolved by index arithmetic without the quiet check and would
  have opened one. An explicit camera target that is not the watched source now gets a
  `virtual_camera: true` refusal ("ask the user to snapshot it from the picker with 'Show
  virtual cameras' ticked"); a virtual camera the user deliberately picked to watch stays
  snapshottable as the watched source; `action='list'` continues to hide quiet cameras.

### Hardened (build audit)
- `capture_windows._restored_window_ready`: the settle loop now respects the timeout deadline
  instead of a fixed 12 iterations — the whole restore wait is bounded (~2.5 s).
- `capture_windows._camera_devices`: an enumeration exception is caught defensively (returns an
  empty enumeration instead of escaping while holding the lock).
- `dashboard/plugin_api.py`: the capture-backend reload at mount only reloads modules whose
  `__file__` lives in this plugin's `dashboard/` directory (never a same-named module elsewhere
  on `sys.path`).
- `__init__._snapshot_list_result`: `cameras_hidden` counts only dict camera rows (no miscount
  if a malformed row appears).
- Tests: +2 in `tests/test_model_snapshot_tool.py` (virtual camera refused for an explicit
  source_id and never opened; a watched virtual camera can still be snapshotted).

## [2.4.1] - 2026-12-22

### Fixed
- **Virtual / unknown cameras no longer leak into the composer camera menu or the pane picker.**
  Root cause: the free camera-name enumeration (`ffmpeg -list_devices` via dshow → names +
  monikers, which drive the `quiet`/virtual classification) came back EMPTY inside the plugin
  backend, and `_camera_devices()` cached that empty list **for the life of the process**. Every
  camera then fell back to an unnamed "Camera N" row with no `quiet` flag, so
  `visibleCameras` / `/sources` hid nothing and the two unknown/virtual entries showed in the
  picker — unlike the sidebar when the cache still had names. Fixes:
  - `_ffmpeg_candidates()`: `PV_FFMPEG` / `FFMPEG_BINARY` / `FFMPEG_PATH` → `shutil.which` →
    `C:\tools\ffmpeg\bin\ffmpeg.exe` → Hermes app-payload bundled ffmpeg — so the backend no
    longer depends on its own PATH containing ffmpeg.
  - `_enumerate_camera_devices()`: tries every candidate inside a 20 s budget (a cold first
    launch of the 145 MB bundled ffmpeg can exceed a short timeout), parsed line-by-line by
    `_parse_camera_devices()`.
  - `_camera_devices()`: non-empty result cached for the process; an EMPTY result only for
    `_CAMERA_ENUM_EMPTY_TTL_S` (10 s), then retried — a transient failure can no longer poison
    all labels/quiet flags until restart.
  - `_probe_cameras()`: when names cannot be enumerated and a cache exists, keep the cached
    rows instead of re-probing and relabelling them "Camera N" / dropping their virtual flags.
  - `plugin_api.py`: on (re)mount the already-loaded capture backend modules
    (`capture_windows`/`capture_linux`/`capture_macos`) are reloaded in place, so a
    capture-backend fix goes live on the same `agent-plugins/activate` that remounts the API
    (shared `shared_state` handles untouched).
  Verified live: `/sources` → **1 camera** (HD Pro Webcam C920) with **`cameras_hidden: 6`**
  (`?show_virtual=1` lists all 7); composer and pane pickers both hide the virtual ones.
  Tests: 4 new in `tests/test_camera_probe.py` (listing parser video-only; empty enumeration
  retried after its short TTL; `PV_FFMPEG` candidate precedence; failed enumeration keeps the
  cached rows) and the old no-enumeration fallback test updated for the empty TTL.
- **Model-mode `on_mention` strictness is now covered by tests** (no behavior change): the
  ambient injected context is text only (descriptions — no image ever pushed); an image exists
  only in a snapshot tool result; `action='list'` is JSON metadata with no pixels and records
  no mention; the model-sourced mention (a snapshot call) only opens the `on_mention` gate —
  `tool_only` stays strictly non-ambient and `always`/`on_change` keep their own rules.
  `hermes tools list` confirms the `peripheral_vision` toolset is enabled, so a new session's
  model sees the tool + its description and is aware of the plugin/request path.

## [2.4.0] - 2026-12-21

### Added
- **Model mode can list sources and snapshot ANY of them, not just the watched one.**
  `peripheral_vision_snapshot` now takes `action` (`"snapshot"` default / `"list"`) and an
  optional `source_id`:
  - `action='list'` returns slim JSON `{ok, count, sources:[{id, kind, label, width, height,
    …}], watch_running, watched_source_id, note, cameras_hidden?}` from the same enumeration
    the pane's picker uses — windows also carry `exe`/`minimized`/`foreground`, monitors
    `primary`, cameras `default`; quiet (virtual) cameras stay hidden like in the picker.
    No pixels are captured and **no model mention is recorded** by a list call.
  - `action='snapshot'` with `source_id` resolves through the picker's rule (`camera-N` /
    `camera-default` by index, `monitor-N`/`display-N` by index, `window-<hwnd>` via
    `list_windows`, else exact id over the listing) and captures THAT display/window/camera —
    **no running watch needed**; the Capture control = Model hand-over is the grant. Omitting
    `source_id` captures the watched source exactly as before (still needs a live watch). A
    `source_id` equal to the watched source keeps the "Latest description"; any other source
    is annotated "directly requested source … no stored description applies". A different
    camera than the one a running watch holds is refused (`camera_busy`) rather than swapping
    the shared device — same rule as the pane overlay. Result `meta` adds `source_id`, `kind`,
    `watched`. Both actions are refused with `needs_handover` while Capture control is User.
  - Tool schema/description, registration text, module docstring and README updated.

### Added — minimized windows captured at full size on demand
- **High-res stills of minimized windows (on-demand model snapshots).** New
  `capture.grab_highres(source)` facade → `capture_windows.grab_highres` /
  `_grab_window_restored`: a minimized window is restored with `ShowWindow(SW_SHOWNOACTIVATE)`
  (4 — no activation), pushed to the bottom of the z-order
  (`SetWindowPos(HWND_BOTTOM, SWP_NOSIZE|SWP_NOMOVE|SWP_NOACTIVATE|SWP_NOOWNERZORDER)`), waited
  on until non-iconic and its DWM frame bounds settle (`_restored_window_ready`, ≤2.5 s), then
  captured at full size with `PrintWindow(PW_RENDERFULLCONTENT)`, and re-minimized with
  `ShowWindow(SW_SHOWMINNOACTIVE)` (7) in a `finally` — even when the grab fails. Never calls an
  activating ShowWindow variant; the foreground is untouched by these calls.
  Measured on Windows 11: `PrintWindow` on a *minimized* window returns a 276×45 garbage strip
  and DWM thumbnails are capped at 1280 (THUMB_MAX_EDGE); after the no-activate restore the
  same PrintWindow returns the full window (536×359 in the probe's virtualized coords) and does
  so identically after the HWND_BOTTOM push (z-index deep in the stack); the window ends
  minimized with `GetForegroundWindow()` unchanged. If the restored grab fails or prints blank,
  `grab_highres` falls back to the normal grab (DWM thumbnail). Monitors, cameras and
  non-minimized windows take the normal path unchanged (a covered window already prints its own
  full-size pixels). The watch loop is NOT touched — no restore flicker per tick. The tool's
  text adds a note when a minimized window was restored for the grab. End-to-end on a real
  minimized window through `snapshot_tool({"source_id": "window-…"})`: 2.3 s, full-window image
  (914×616), `minimized` again afterwards, foreground stayed on Hermes.

## [2.3.0] - 2026-12-21

### Changed
- **Capture control is one obround capsule now.** The stacked **Capture / Control** label moved
  inside the same 999 px capsule as the User / Model selector (hairline divider between label
  and options); the label no longer has a rounded box of its own. Label padding starts 11 px in
  so the stacked text clears the capsule's left cap. README wording updated.

### Fixed
- **The selector's rounding, colour and margins now actually apply in the live composer.**
  Root cause read from the packaged app DOM (temporary `console.error` probe): the portal
  composer lane paints **every** `<button>` inside it with high-specificity rules —
  `:root[data-shell=portal] [data-redesigned-composer] [data-slot=composer-leading-actions] button{color:var(--ui-text-secondary);margin-inline-start:-.125rem}`
  plus `margin-block:calc(...)` — and the app `Button` variant carried `rounded-[2.5px]` /
  `text-(--ui-text-secondary)` utilities, so on the previous options the computed style was a
  ~3 px radius, grey text and a −9 px block margin instead of the accent half-capsule (rules
  were present and `:first-child.is-on` did match — they just lost the cascade). The options
  are now bare `<button>` elements styled only by the plugin, with the colliding properties
  marked `!important` (height, margin, padding, border, border-radius, background, colour,
  box-shadow, font-size, line-height). The lit side is the half-capsule: `is-user` →
  `999px 0 0 999px`, `is-model` → `0 999px 999px 0` — outer end concentric with the capsule
  outline, inner edge straight at the middle. Verified live: computed radius is the capsule end
  radii, colour is the accent, margins are 0.

## [2.2.0] - 2026-12-21

### Changed
- **Capture / Control is a stacked badge, and the lit side follows the obround's ends.** The
  label is now its own rounded box (8 px radius, stroke + faint fill, 28 px tall) with
  **Capture** stacked over **Control** (uppercase micro text) instead of one inline line with a
  colon. The User / Model switch keeps the 999 px obround outline with no gap between the
  options; the active side no longer draws a second detached pill: `:first-child.is-on` gets
  `border-radius: 999px 0 0 999px` and `:last-child.is-on` `0 999px 999px 0`, so its outer end is
  concentric with the outline (outer radius 14 px − border 1 − padding 2 = 11 px = half the
  22 px option height) and its inner edge is a straight line at the middle. Active hover keeps
  the accent fill; keyboard focus gets its own accent outline. README wording updated; version
  bumped to 2.2.0.

## [2.1.0] - 2026-12-21

### Changed
- **The snapshot hand-over is now Capture control — a User / Model capsule.** The composer's
  lone padlock pill is replaced by a two-segment capsule labelled **Capture control:** (small
  uppercase micro-label) with **User** (account glyph) and **Model** (copilot glyph): the lit
  segment is who may take snapshots. **User** is the default (only the user's buttons can
  capture); picking **Model** posts `POST /model_snapshots {enabled: true}` (API and
  `/status.model_snapshots` state unchanged) and hands the snapshot tool to the model. The
  active side is an accent-lit, ringed, fully rounded segment inside a 999 px capsule; the idle
  side stays quiet; clicking the active side is a no-op (plus an in-flight `handoffPick` guard);
  each side has its own tooltip. The padlock glyphs are gone.
- **Wording everywhere says Capture control**: the tool schema/description, the refusal JSON
  (`Capture control is set to User…`), the `tool_only` warning, the `/model_snapshots` route and
  `/status` docstrings, README (feature list, injection-mode table, Snapshots section, security
  notes) and tests. Internal names stay (`model_snapshots` file/route/status key — the hand-over
  is still a model-only grant).

## [2.0.0] - 2026-12-21

### Removed
- **The "manual" Blink rate is gone.** Snapshots have been on-demand buttons in the composer
  since 1.7.0, so manual had nothing left to do: the pane's dropdown now lists every 1s / 2s /
  5s / 10s only, `POST /interval` refuses 0 (and anything below 500) as invalid instead of
  treating it as manual, the engine always runs on a rhythm (the manual idle branch is gone),
  and an old saved `0` or a pre-change running watch reporting `interval_ms = 0` reads as the
  default rhythm in `/status`. Breaking for callers that posted `interval_ms: 0`.

### Added
- **The composer snapshot menus show the pane picker's live previews.** Camera and screen menu
  rows are now `SnapMenuItem` components with the same `/preview?source_id=…&width=320`
  thumbnail on the shared `[ID,'preview',id]` query cache the pane's `PreviewRow` uses (the 96×54
  `THUMB`, window exe + minimized details, camera default/not-readable badges, quiet camera
  never opened); a row's thumbnail is its live frame, or the labelled last frame for a
  minimized window.

### Changed
- **The webcam snapshot window opens at once and streams lighter frames.** `openSnap` sets the
  overlay session before `POST /snap/start` (title/description plus an "opening the camera…" /
  "capturing the frame…" placeholder while the device wakes), then seeds the start route's first
  frame into the feed query cache (`queryClient.setQueryData`) instead of paying a second
  `/snap/frame` roundtrip; cancelling during the opening closes the session the late answer made
  (per-open sequence). The overlay feed query is enabled only for a session and holds the seeded
  frame for 800 ms before the 500 ms polling starts.
- **Camera feed previews are lighter.** `_snap_payload_for` takes a width; camera live frames
  are JPEG-encoded at 1280 px (`SNAP_CAMERA_PREVIEW_WIDTH`) instead of 1920 (display/window
  stills keep 1920) — roughly half the pixels and bytes per 500 ms poll — while the `/snap` crop
  still cuts from a fresh full-resolution frame. `capture_windows._frame_is_black` checks an
  every-4th-pixel sample of the frame instead of calling `std()` on the whole 1080p+ array on
  every grab (non-array test fakes fall back to their own `std()`).
- **A webcam the snapshot opens itself gets its fast preview mode.** On a cold open the snapshot
  session owns the device, so it asks for full-HD MJPG (1920×1080, size-first-then-FOURCC —
  measured on the C920: the old order left 1920×1080 reading ~200 ms a frame, the new order
  ~30-50 ms) instead of the watch's 2304×1536 still-capture mode (~0.6–1.0 s reads, ~1.7 fps).
  Measured on this host: cold open+first frame 4.5 s → 3.7 s, per-poll frame 0.6 s → 0.06–0.09 s
  (2 fps → ~7 fps poll cadence at the same 500 ms timer), wire frame 133 KB → 70 KB. A camera the
  watch already holds keeps its own mode (the shared handle is never renegotiated under it),
  and the mode is not remembered as the camera's mode — the watch re-negotiates its own ladder
  on its next start. The camera `/snap` crop is a fresh frame at the session's live mode.

## [1.9.0] - 2026-12-21

### Added
- **The model can invoke the snapshot tools itself — behind a hand-over toggle.** New tool
  `peripheral_vision_snapshot` (agent half `__init__.py`, toolset `peripheral_vision`): a fresh
  frame of the watched source returned as a native image part (optional `rect` crop in frame
  fractions; longest edge capped by `PV_MODEL_SNAP_MAX_EDGE`, default 1400) with the latest
  description in the text part (a text-only model receives the text summary instead). It runs
  only while a watch is live and the user has switched on the new **Model snapshots** pill in
  the composer beside the two snapshot buttons (`composer.leading`) — off by default. The pill
  reads its state from `/status` (`model_snapshots`) and posts `POST /model_snapshots
  {enabled}`; the `model_snapshots` state file is what the tool reads. Its label says the
  ability is handed over — "Model snapshots: handed over" when on (unlock glyph, accent), "Model
  snapshots: off" with a lock when off. Refusals are `{error}` JSON naming what is missing
  (`needs_handover` / `needs_watch`), so the model tells the user instead of retrying.
- **`on_mention` accepts a model-sourced mention.** Invoking the snapshot tool records
  `model_mention.json` (session + time); for `MODEL_MENTION_TTL_S` (10 minutes) the `on_mention`
  gate treats it as a mention whose source is the model, so the latest description keeps riding
  turns without the user's message saying "screen". A mention belongs to its session, and
  taking the hand-over back revokes it immediately. `tool_only` still injects nothing — its
  hint and the README now say the model sees the screen only through its snapshot tool.

### Changed
- The `INJECT_HINT` texts for `on_mention` (the mention may come from the model's own
  snapshot-tool call) and `tool_only` (registered tool, hand-over required), plus the README's
  injection-mode table, snapshots section, environment table and security notes.

## [1.8.0] - 2026-12-21

### Changed
- **The snapshot tools moved to the composer and are always visible.** The camera-snapshot and
  screen-crop buttons used to sit in the pane beside the "Blink rate" picker and only appeared
  when that pick was "manual". They are now contributed to the composer's leading lane
  (`composer.leading`) — the row that starts with the app's "+" button — so every composer shows
  them in every mode. One contribution holds both, wrapped in a span whose CSS gap inherits the
  lane's own gap, on buttons wearing the same ghost-icon chrome as "+" (the leading row's
  -0.125rem nudge neutralised), so the pair is evenly spaced right of "+". The host gives the
  composer its two-row card while a plugin control is in that lane.
- **The overlay and its session moved with them.** The crop overlay, frame poll and capture
  handlers now live in a `SnapshotTools` component; the source list (same React Query key the
  pane's picker reads) is fetched when a menu first opens instead of enumerating cameras at app
  boot, and a not-yet-loaded list reads "asking the backend…" rather than "nothing was found".
  The pane's Blink-rate "manual" pick now only stops the watch checking on its own; its tooltip
  names the composer buttons instead of a pane-local Snapshot pair.
- **The content gate follows the overlay wherever it opens.** A shared `SNAP_SESSION` atom names
  the SnapshotTools instance that owns the open overlay (so a workspace with several mounted
  composers renders one dialog, not one per composer), and the pane's gate still holds the
  overlay's source while it is up. With no pane mounted, the tools publish the source on open,
  keep the 10-second heartbeat alive while the overlay is open, and close the gate when it ends.

## [1.7.0] - 2026-12-21

### Changed
- **The sidebar pane is hide-only chrome, and the status-bar chip is a real sidebar toggle.** The
  pane was a plain tab whose ✕ closed the only pane this plugin contributes — and closing a
  single-pane plugin's only pane calls `setPluginEnabled(false)`, which disables the whole plugin
  (the status-bar chip included) and sends the user to Settings → Plugins to get it back. It now
  registers `hideOnly: true`, the standing-chrome mode the app's own Sessions and Bots tabs use:
  no ✕, a Hide/Show row in the zone menu, and an auto-registered ⌘K "Toggle strip tab Peripheral
  Vision" command, with the hidden state persisted across launches. The chip toggles the pane
  from the status bar: opening re-registers the pane contribution when it was unmounted and asks
  the host to reveal it (one `revealPane` call un-dismisses, re-adopts, un-hides, un-collapses
  and fronts the tab); hiding uses `host.dismissPane` where the desktop exposes it and otherwise
  unmounts the plugin's own pane contribution through the disposer `ctx.register()` returns —
  this desktop's SDK offers `paneVisibility` / `undismissPane` / `revealPane` only — with the
  choice remembered in `ctx.storage`, so a chip-hidden pane stays closed across reloads. The
  pane also declares `minWidth: 260px`, `collapsible: true` for narrow windows, and a 300px
  width.
- **A fancier identity at the top of the pane and in the sidebar tab.** The tab carries the eye
  glyph (`tabLead`) and a two-tone label (`tabTitle`), with its plain `tabTitleText` kept for the
  accessible name and the zone-menu hide row; the pane body opens on an accent-tinted eye badge
  that lights up while the watch runs, beside a gradient "Peripheral Vision" title. Both are
  plain CSS on the theme variables in the plugin's own stylesheet (Tailwind never compiles this
  file).
- **The source button is a pill.** `Choose source…` / `Change source…` is `rounded-full` instead
  of the app button's 2.5px radius.

## [1.6.1] - 2026-11-28

### Fixed
- **A watch could report itself off seconds after Start, with no user action.** `on_unload` asks
  the capture loop to stop by writing `stop_request` in the shared state directory, and only a
  RUNNING loop consumes it. When the plugin was unloaded while nothing was watching (a reload, a
  toggle in Capabilities, a profile restart) the file simply stayed there, so the next `POST
  /start` spawned a loop whose first tick honored a request raised before it existed and died with
  `stopped: the plugin was unloaded` — the chip and pane then read off while the user had just
  started a watch. A start is the user's newest intent, so it now discards any request already on
  disk; a request raised *after* the start still stops the watch, which is the case the file
  exists for.
- **Restoring a minimized pane lost the gate, so a running watch came back looking off.** Parking
  a pane body in a minimized zone unmounts it, and its source pick lived only in React state —
  after a restore the pane published no selection, `/preview` and `/status` stayed gated, and the
  pane showed no frame and no descriptions while the watch was up. The gate now falls back to the
  source `/status` reports whenever the watch is running, so a remounted pane re-opens it; a
  stopped watch still holds nothing, and closing the pane still clears the gate immediately.

## [1.6.0] - 2026-11-09

### Removed
- **The pane's vision-model pin, and the `POST /vision` route behind it.** The plugin no longer
  keeps a vision model of its own: descriptions follow the model the live session is running, or
  the `auxiliary.vision` pick when Hermes reports that model cannot see. One place configures
  vision, so the pane can no longer disagree with the chat on screen. `_pin`/`_save_pin`/
  `_pin_route`, `OVERRIDE_PATH`, the `fallback_provider`/`fallback_model` payload fields and the
  pane's picker ("Use this model" / "Follow current model") are gone with it.
- **A leftover `vision_model.json` is ignored, then swept.** An upgrading user keeps the file;
  routing never reads it, and `_drop_legacy_pin()` deletes it when a watch starts so no ghost
  setting survives in the state directory.

### Changed
- **A session model that can see now describes its own frames, even when an `auxiliary.vision`
  pick is configured.** The pick is the fallback for a text-only session model (or for a config
  with no model at all), not a silent redirect for every frame. An *unknown* verdict keeps the
  session model too: a relay alias the catalog has never heard of is settled by the first frame,
  which is recorded as observed capability, rather than being routed around on a guess.
- **The describe ladder is two rungs at most** — the aux pick, then the session model under it —
  and the pane says `(auxiliary vision — the session model cannot see)` when the fallback is in
  play. The blind-session message now points at Settings → Models → auxiliary vision instead of
  offering a pin, and the `/vision` `candidates` list is read-only diagnostics.

## [1.5.3] - 2026-11-09

### Changed
- **Pillow upper bound is now `<14`** (`Pillow>=10.0,<14`), so the plugin installs on a host whose
  core pins `Pillow==13.0.0` (Hermes does exactly that on Python 3.14). The old `<13` cap
  overlapped nothing: Hermes' resolver reported the declaration as unmet on every plugin
  discovery, and `hermes pm repair` could not satisfy both ranges at once. Verified against
  13.0.0 before widening — `Image.Resampling` is reached through the existing
  `getattr(getattr(Image, "Resampling", Image), ...)` fallback, and resize, `ImageChops` +
  `ImageStat` similarity, `reduce()`, PNG round-trip and `ImageGrab.grab()` all pass on 13.0.0.
  `uv.lock` regenerated.

## [1.5.2] - 2026-11-08

### Changed
- **Python floor is now 3.10** (`requires-python`). GitHub's `ubuntu-latest` runner image moved to
  Ubuntu 26 in October 2026, which carries no Python 3.9 runtime: the 3.9 CI leg could not even
  install an interpreter, so it has been failing before the suite started. 3.10 is the oldest
  version that image still provides, and the suite passes on 3.10, 3.11 and 3.13. `uv.lock` was
  regenerated: its 3.9 markers collapse, it drops a `pipewire-capture` entry nothing imports
  (`capture_pipewire.py` shells out to `gst-launch-1.0`), and it picks up the declared
  `pyobjc-framework-Quartz` and `ruff` that the stale lock never recorded.

### Fixed
- **A route problem is no longer reported as "this model cannot see".** `_rejects_images` treated
  any error body containing "image", "vision" or "media" as a capability verdict. An unavailable
  model id that happens to contain "vision", an image-GENERATION model rejected on the chat path,
  and an embedding endpoint all made the pane announce that the user's working model was blind and
  offer to replace it. A refusal now has to name the payload's modality, and the bodies that
  explain a route failure (missing model, wrong catalogue, no key, out of context, wrong endpoint)
  are classified as exactly that.
- **The session model is found by the id the desktop actually sends.** `_live_session_model` and
  `_live_session_endpoint` did `_sessions.get(session_id)`, but the desktop pane sends the STORED
  `local-…` id while `_sessions` is keyed by a short per-process runtime id and keeps the stored id
  in `session_key`. Every lookup missed and resolution fell back to the `config.yaml` default: the
  pane named a model the user was not talking to, and a chat on a seeing model reported none. All
  three identities (runtime id, stored key, the agent's own `session_id`) now resolve, and a
  session whose agent is not built yet answers from its `model_override`.
- **A pinned model is no longer inert for relay models.** The pin only applied when the active
  model was positively `False`, and a relay alias the catalogue has never heard of resolves to
  `None` — so the pin was ignored in exactly the case it exists for. Unknown no longer outranks an
  explicit pick; a model Hermes says CAN see still does. The session model also stays on the ladder
  under a pin, so a retired alias no longer takes a working session model down with it.
- **A reasoning model that spends its budget thinking is no longer "returned no text".** The
  description call asked for 400 tokens; behind a relay a vision slug can be a reasoning model
  whose think block costs that much on its own, so the reply arrived as `finish_reason: "length"`
  with empty `content`. The first attempt keeps the modest cap and a starved one is retried at
  `PV_VISION_MAX_TOKENS` (default 1200).
- **A polite refusal in a 200 OK is no longer recorded as proof of vision.** A text-only model
  behind a relay receives the image, cannot see it, and answers "I'm sorry, but I can't see the
  contents of your screen". Status and `finish_reason` are clean, so only the wording distinguishes
  it — and recording that as evidence ranked a blind model first in the pane's list.

### Added
- **Observed capability, which the catalog cannot supply for a relay.** A described frame and an
  explicit image refusal are first-hand evidence about a model whose aliases models.dev does not
  list. They are remembered (`cache/peripheral-vision/observed_caps.json`), outrank an unknown
  catalogue verdict, lead the candidate list ("described a frame") and keep a model already
  watched failing out of it.

### Changed
- **`PV_VISION_MAX_TOKENS`** sets the completion budget for a description (default `1200`).

### Fixed (tests)
- **The suite is hermetic.** It read the live `$HERMES_HOME/cache/peripheral-vision/` state, so a
  developer with a pinned vision model saw two pipeline tests fail for a reason that had nothing to
  do with the code. `pytest_configure` points `HERMES_HOME` at a throwaway directory before
  collection.

## [1.5.1] - 2026-10-13

### Added
- **`PV_CAMERA_MAX_WIDTH` caps the mode a watch negotiates** (`1280`, say). Every frame is
  downscaled again for the model's intake, so the largest mode a driver honours can cost camera
  time for nothing — the C920 here negotiates 2304x1536 and pays roughly half a second a frame for
  it. Unset or `0` keeps the previous behaviour, a mode above the cap is neither reused from the
  remembered mode nor asked for, and no row advertises a size the capped watch will not use.
- **The pane's pure helpers have tests.** `tests/test_pane_helpers.py` drives `visibleCameras` and
  `previewRefetchMs` through node in an empty vm context and pins the two call-site contracts that
  regressed in the field: the watched image follows the Blink rate, and its query key names the
  source it watches.

### Changed
- **One camera row, one contract.** Four builders — probed, held, unreadable, virtual — each
  emitted the same ten keys with their own copy of every rule, so a change to the contract had to
  be made in several of them (the size a row states needed three edits). They are now a single
  `_camera_row(...)`, with each caller stating its own policy at the call site.
- **The CLSID tiebreaker's device query is memoised.** It is a PowerShell shell-out (3.68 s cold,
  measured over 241 names) and `/preview` consults it per camera row; a repeat no longer pays for
  it, and a refreshed name set clears the verdicts derived from it.

### Fixed
- **A lost DWM thumbnail host is rebuilt.** The host handle was cached for the life of the process
  with no validity check, so one lost window — a crashed thread, a session change — would have
  failed every later minimized-window thumbnail until the process restarted.
- **A typo'd integer knob no longer takes the backend down.** `PV_CAMERA_MAX_INDEX`,
  `PV_CAMERA_CACHE_S` and `PV_CAMERA_MAX_WIDTH` are parsed by a helper that falls back to the
  default instead of raising at import.

### Notes
- The Windows capture paths (GDI/PrintWindow, the DWM thumbnail host, DirectShow probing and
  capture) were exercised live on the maintainer's host; macOS and Linux/PipeWire remain
  unit-tested only.

## [1.5.0] - 2026-10-13

### Added
- **macOS capture.** `dashboard/capture_macos.py` is a third backend behind the same seams:
  displays and per-window pixels through CoreGraphics (`CGWindowListCopyWindowInfo`,
  `CGDisplayCreateImage`, `CGWindowListCreateImage` — the window's *own* surface, so an
  occluded window still comes back whole), cameras through AVFoundation, and a
  `screencapture`/`system_profiler` tier for a host without pyobjc. `platforms` in
  `plugin.yaml` now lists `macos`; `capture.py` routes `darwin` there instead of falling
  back to the X11 paths.
- **The Screen Recording grant is reported, not guessed.** Until the host process holds it,
  macOS hands back black frames *with no error* and hides window titles. `GET /sources`
  gains the same `capture` block Linux has — platform, tier, live grab state, and
  `permission.screen_recording: granted|denied|unknown` with the System Settings route — the
  pane's status line names the reason, and the system prompt is requested once, from a
  capture attempt only, so enumerating sources can never pop a dialog.
- **`pyobjc-framework-Quartz` is declared for macOS only** (`sys_platform == 'darwin'`), so
  the dependency reaches a Mac and no other platform. A host that ends up without it still
  captures displays and cameras, and `/sources` says why the window list is empty.
- **65 tests** (`tests/test_macos_schema.py`) drive the backend from fakes shaped like real
  Quartz returns, on every OS: the source schema, geometry, tier selection, the permission
  states, the one-shot prompt, camera probing and abandonment, and the failure paths that
  must degrade instead of raising.

### Changed
- `docs/macos-feasibility.md` keeps its assessment and gains its outcome; the README platform
  table moves macOS from ❌ to 🧪 preview, and `docs/cross-platform-capture.md` carries the
  macOS tier map.
- **The out-of-the-box defaults are `on_mention` and a 5-second blink rate** (were `on_change`
  and 2 s). Nothing anyone has already picked moves: a pane pick and `PV_VISION_INJECT_MODE`
  still outrank these, so the new values only decide what a fresh install — or a cleared state
  directory — starts from. `on_mention` keeps a watching plugin off turns that never asked for
  eyes, and a 5 s blink rate checks a screen 12 times a minute instead of 30.
- **Virtual cameras are hidden by default.** The camera list shows real hardware; software devices
  (a phone's virtual camera, headset feeds, broadcast filters) wait behind a **Show virtual
  cameras** tick, because listing them buried the one real webcam. The toggle costs no device —
  those rows come from the free enumeration — and a picked virtual camera opens as before.

### Fixed
- **Window previews and window watches captured the wrong pixels.** PrintWindow rendered black
  because its target bitmap came from a memory DC, which inherits that DC's 1×1 monochrome
  default. The blank frame then fell through to a *screen grab* of the window's rect — which
  returns whatever covers it, so on a desktop of maximized windows every row showed the same
  focused app. Captures render into a screen-compatible surface now, and the ladder is
  PrintWindow → DWM thumbnail (the window's own content, occlusion-independent) → a screen grab
  only when the window really owns its own centre point.
- **A camera's first frame after a mode switch is black, and it was handed to the watch.**
  Negotiating a mode costs seconds and the next read comes back `mean=0.00` (measured: 2304×1536
  on the C920 here). That made the opening capture black, and because two identical frames compare
  as "unchanged", every later tick counted as skipped and the preview stayed black. The grab now
  reads past a black frame, bounded, so a camera in a dark room still returns its frame.
- **A software filter could pass itself off as a camera.** "HD Webcam T750" — no such device in
  Windows at all — returns synthetic frames and was listed as a pickable camera. A software-shaped
  device that will not open is answered from the enumeration and lives behind the virtual toggle;
  where the moniker is the bare video-category CLSID (which real webcams report too), Windows' own
  device list decides.
- **Remembered camera state was keyed by list position.** A DirectShow index shifts whenever any
  camera appears or disappears — a phone's virtual camera comes and goes — so one camera's size
  and "readable" claim were handed to whichever device landed on that index. State follows the
  device now.
- **A camera row stated the driver's default rather than what a watch delivers.** The picker read
  640×480 while a watch on the same camera was capturing 2304×1536.
- **The watched image ignored the Blink rate and the source switch.** The pane refreshed on a
  hard-coded 6 s clock, so a 5 s pick still stepped at 6 s, and its query key was source-agnostic,
  so switching source showed the previous frame until the next tick.
- **Polling cameras no longer pops Phone Link's window.** Listing devices is free — ffmpeg
  prints every camera name without touching a stream — but *opening* one is not: opening
  `J's S23 Ultra (Windows Virtual Camera)` starts `CrossDeviceStreamingHost.exe` and puts the
  phone's stream window on screen, so every probe wave popped it and closed it again moments
  later. A probe now opens hardware cameras only. A virtual camera keeps its row (name from the
  free listing, size from the remembered mode) and is opened only when it is actually picked.
  A device that cannot be classified from its name is still probed — a camera is never hidden
  just because it was not recognised. `PV_CAMERA_PROBE_ALL=1` restores probing everything.
- **Descriptions survive an auxiliary vision model that cannot serve.** A pick whose key,
  permission or endpoint refuses images (`400/401/403/404/405/422`, or a refused connection) is
  set aside for five minutes and the frame is described by the active session model instead: the
  pick is a preference, not a hard requirement, and a user who fixes it recovers without a
  restart. `429`, `5xx` and timeouts stay transient and keep their retry-then-report path. The
  pane's status now names the model that actually read the screen, not the one that was asked
  first.
- **The "nothing can see" error says what to do.** It names the model that blocks the user, the
  auxiliary pick that forced the question (with its HTTP status — never an upstream body), and
  the way to resume: switch this chat to a vision-capable model, or pin one for descriptions only.

### Notes
- **macOS is unit-tested only** — no CI runner and no host here can grant Screen Recording in
  a GUI session, so "does a live window grab return pixels on a Mac" is unverified, the same
  caveat the PipeWire tier carries. There is also no macOS peer for `DwmRegisterThumbnail`:
  a minimized window has no live frame, and the plugin's last-frame cache serves it with the
  reason attached.
- **Where this release was exercised.** The Windows capture paths — GDI/PrintWindow, the DWM
  thumbnail host, DirectShow camera probing and capture — were run live against real windows and
  the C920 on the maintainer's host. The macOS and Linux/PipeWire backends and the pane's live
  interactions are unit-tested only, exactly as their own notes say.

## [1.4.0] - 2026-10-07

### Security
- **Screen content is gated on the pane's selection.** `/preview`, `/start`, `/snap/start`,
  `/snap/frame` and `/snap` — plus the descriptions inside `/status` — now refuse until the
  plugin pane has published a selected source over the new `POST /select`, re-verified by a
  10-second heartbeat with a 45-second TTL (a closed or crashed pane closes the gate itself,
  and publishing requires the dashboard's own session). A dashboard caller with a valid
  session but no open pane — a token console, another tab, a local script — can no longer
  pull live frames, open a watch, or read the description ring buffer while the pane isn't
  showing anything. Stop, sources, interval, inject-mode and vision stay open: metadata and
  teardown must never be gateable.

### Added
- **An auxiliary vision model is honored.** When one is picked in Hermes' own settings
  (`auxiliary.vision` in `config.yaml`), the watch's live descriptions route to it — the same
  rule Hermes applies to images attached to a turn, and it holds even when the session model
  could see. With no pick, routing is unchanged: the session model while it can see, then a
  pane-pinned model for text-only sessions. The pane's route line says `(auxiliary vision)` so
  what describes frames is never a guess.
- **The vision box names the watched source.** A small title line under the model line shows
  what the watch is looking at right now — display, window, or camera.
- **A pre-commit hook runs the same lint gate as CI.** `.pre-commit-config.yaml` pins the ruff
  version CI pins; `uvx pre-commit install` once per clone, then a commit that clears the hook
  clears the lint job. The rule families and their rationale stay in `pyproject.toml`.
- **Wayland capture got a fast path: the portal's PipeWire ScreenCast.** `capture_pipewire.py`
  drives CreateSession → SelectSources → Start → OpenPipeWireRemote and hands the portal-issued
  fd to a `gst-launch-1.0 pipewiresrc fd= path=` pipeline, so a frame is one file read instead of
  a full-screen screenshot round trip — and a *window* watch finally gets the window's own pixels
  rather than a crop of the region it covers. Consent is one-time (`persist_mode`), a stream that
  is already running is reused without a dialog, and every probe failure leaves the screenshot
  tier untouched, so this is additive on Linux and inert everywhere else. Needs
  `gstreamer1.0-pipewire`, `gstreamer1.0-tools` and `python3-gi`; see
  [Faster Wayland capture](README.md#faster-wayland-capture-optional). *Unit-tested only — the
  portal handshake, the pipeline it builds and every fallback are pinned by tests, but no live
  Wayland session was available to run it against hardware.*

### Changed
- **The pane's controls regrouped.** "check for changes" is now **Blink rate**; the
  **"Rides your turns"** picker sits above it; and while Blink rate is manual, the snapshot
  buttons sit beside the picker on that same line, labelled **Snapshot** (camera
  `device-camera`, crop `screen-cut` — glyphs the desktop icon font ships).
- **Manual snapshots crop the full-resolution still.** A display or window snapshot session
  captures once, at the source's native resolution; every frame the overlay shows is that same
  capture replayed, so the saved crop is exactly the region you dragged, at full detail — and a
  new **Retake** button re-captures in place. Display sessions open in a wide dialog: the still
  is the whole screen. Camera snapshots stay live, unchanged.
- **Snapshot captures hold their resolution and their fallback.** The crop view's feed renders
  at up to 1920 px wide (the dialog never upscales it on a 4K screen); a live capture that fails
  — a minimized window whose DWM surface came back blank, a camera that hands out no frame —
  serves the **last frame captured** for that source — the picker rows, the crop
  feed, and the saved snap alike — labelled with its age; a grab that stalls
  behind a window that stopped pumping its queue times out with an answer instead of holding the
  pane, and minimized-window thumbnail captures run on the one thread that owns their helper
  window, so one stalled capture can never hold back the next. A crop view opened on a window
  that is minimized upgrades itself once that window is restored and settled — the upgrade
  waits out the restore animation and matches the capture to the window's live frame bounds,
  so a poll that lands mid-restore can never adopt a clipped band — and the frozen DWM frame
  sharpens into a live full-resolution capture, no Retake.
- **Lint gate added.** `ruff` (`F`, `E9`, `I` only) now runs in CI and is documented in
  [CONTRIBUTING.md](CONTRIBUTING.md); the test matrix also runs on Windows, not just Linux.
- **Five unreferenced private helpers removed** from the capture backends (a PipeWire probe
  along with four Windows window-geometry helpers). Verified unreferenced across the plugin,
  the tests and the pane before removal; the suite's pass count was the same before and after
  (132 passed, 1 skipped).
- **Documentation set.** `CONTRIBUTING.md`, `SECURITY.md`, `CODE_OF_CONDUCT.md`, issue forms, a
  pull-request template and a README badge row, alongside corrections where the docs had drifted
  from the code (the Windows capture primitives table, the install path, and the Linux
  dependency list).

### Fixed
- **Two undefined names in the snapshot seams.** `plugin_api._thumb_capture` called
  `capture_grab_window_thumbnail`, and `plugin_api._window_exe` called `capture_window_exe`;
  neither name was bound in that module, so a minimized-window thumbnail grab on the live path
  would have raised `NameError`. Both are now imported under their `capture_*` names, so the
  seams resolve at runtime while the tests keep monkeypatching them.
- **Stale capture-backend leftovers.** A no-op `SetWindowPos` and a dead DC binding in the
  PrintWindow grab, unused imports and locals across both backends, and a session/stream pair the
  Linux backend declared but never used — the ScreenCast tier above owns that job now, with a
  lifecycle `cleanup()` really does shut down.

### Removed
- The declared `linux` extra (`pipewire-capture`), which no code imports. The capture path it
  named ships in this plugin now (see **Added**), driving the portal and `gst-launch-1.0`
  directly rather than through a Python dependency.

## [1.3.0] - 2026-09-23

### Added
- **Manual snapshots.** "check for changes" gains a **manual** option: the watch then checks
  nothing on its own, and a **snapshot** row appears with two buttons — a camera, and a
  cropping rectangle. Each button opens the matching source list (cameras; displays and
  application windows), then a live view where you drag out the area you want. The capture is
  cropped at the source's full resolution, saved as a PNG under the plugin's state directory
  (`snaps/`), and staged straight into the chat **message input**, ready to send — without a
  drag, the whole frame is taken. Switching back to a checking rhythm hides the row again, and
  either way the pick is applied to a running watch without a restart.

## [1.2.1] - 2026-09-23

### Fixed
- The statusbar chip label is title-cased — `Vision`, `Vision · N`, `Vision · waiting`,
  `Vision · source gone` (it read `vision …`). The source/model toasts read
  `Peripheral Vision → …`, matching the name everywhere else.

## [1.2.0] - 2026-09-23

### Added
- **The inject mode is pickable in the pane.** A "rides your turns" select below the interval
  picker chooses when fresh readings are shared — on change (default), every turn, on mention,
  or never — and applies to the next turn in every session, no restart. The pick is persisted
  in the state directory as `inject_mode` (plain one-line text, written atomically) and read
  by the injection hook on every turn. Precedence: the pane's pick, then
  `PV_VISION_INJECT_MODE`, then the built-in default — and the select's tooltip names which of
  the three is in effect, so what the pane shows is what the hook will read. On a backend too
  old to serve the route the row stays hidden rather than rendering a control that cannot work.
- `POST /inject_mode` — validates the pick (case/hyphen-insensitive; an unknown value is
  refused rather than stored, an empty one clears the pick back to the environment/default);
  `GET /status` now carries `inject_mode` (the mode plus its source).
- Tests: the pane-pick precedence in `test_injection_modes.py` (the file beats the
  environment, hyphenated values, a broken file falling back, clearing, and the hook honoring
  the pick end to end), and `test_inject_mode_api.py` (the route's validation and round-trip,
  the cross-half handoff — the route writes exactly what the hook reads — and a guard that the
  constants the two halves share by duplication cannot drift apart).

### Changed
- `_write_json`'s atomic swap is now `_write_text_atomic`, shared with the new pick file (same
  pid + random temp name, same brief retry when Windows readers hold the target).

## [1.1.0] - 2026-09-23

### Added
- **A vision-mode picker in the pane, beside the source button.** The source picker now
  shows one kind at a time — Displays, Windows or Cameras — and the new select next to
  "Choose source…" decides which kind it lists. While a watch is up the select mirrors the
  kind being watched (read from the backend, with a fallback for older backends); picking a
  source re-syncs it to the watch that starts.

## [1.0.2] - 2026-09-23

### Changed
- **Renamed to Peripheral Vision** - the name now says how it watches: at the edge, in the
  background, continuously. The plugin key is `peripheral-vision` (was `continuous-vision`),
  the repository moved to https://github.com/MaJorDan383/peripheral-vision (old links
  redirect), and the environment variables use the `PV_` prefix - `PV_VISION_INJECT_MODE`,
  `PV_CAMERA_MAX_INDEX`, and so on (previously `CV_`).
- The state directory is now `$HERMES_HOME/cache/peripheral-vision/`. Existing installs:
  enable the plugin under its new key (`hermes plugins enable peripheral-vision`) and copy
  anything to keep - a pinned `vision_model.json`, `log.jsonl` - from the old
  `cache/continuous-vision/` directory.

## [1.0.1] - 2026-09-23

### Changed
- The manifest now asks for **Hermes >=0.20.1** — the oldest host that has everything the plugin
  calls (`ctx.on_unload` and the `pre_llm_call` hook both land in it; 0.20.0 has no `on_unload`,
  so its unload path would leak the capture loop). The loader only understands this key from
  0.21.2 on; older hosts warn and ignore it rather than refusing. OpenCode Zen/Go as the vision
  model still needs 0.21.4+, where `agent.opencode_affinity` (the session-affinity headers those
  endpoints require) appears.
- The pip dependencies are declared with upper bounds — `opencv-python-headless>=4.5,<6`,
  `Pillow>=10.0,<13`, `openai>=1.0.0,<3` in `pyproject.toml`. Hermes resolves a plugin's
  declarations together with its own ranges when installing or enabling it, so a major release
  of either library can no longer make that resolution fail at install time.

## [1.0.0] - 2026-09-23

### Added
- Monitor, Window and Camera frame capture for Windows (DWM / Win32 window / DirectShow).
- Live desktop pane: preview plus monitor, window and camera pickers, vision-model candidates,
  and pin support.
- Intelligent vision model routing; pinning a model writes `vision_model.json` into the state
  directory, and an empty pin restores automatic routing.
- Pre-LLM context injection: fresh descriptions ride the turn through the `pre_llm_call` hook.
- **`CV_VISION_INJECT_MODE`** — `on_change` (default), `always`, `on_mention`, `tool_only`.
  Injection was previously hardcoded to "inject whenever the loop is running and the reading is
  fresh", so an unchanged screen was re-sent on every turn for the life of a session and every
  copy was persisted with its turn. `on_change` compares the *descriptions* against what that
  session was last sent (not the rendered block — its header carries the frame age, which differs
  every turn), and re-sends unchanged content after 10 minutes so a static screen is still
  re-anchored. `on_mention` waits for the user's own turn to point at the screen. Invalid values
  log a warning once and fall back to the default. `tool_only` is reserved for builds that expose
  a live-view tool: this plugin registers none, so it injects nothing and logs a warning rather
  than looking like a silent failure.
- Tests for the unload path, the injection gates, the injection modes, the vision pipeline and
  the status heartbeat (`test_unload_stop.py`, `test_context_injection.py`,
  `test_injection_modes.py`, `test_vision_pipeline.py`, `test_heartbeat_gate.py`,
  `test_status_heartbeat.py`), and a GitHub Actions workflow that runs them on every push.

### Changed
- **The default injection cadence is `on_change`, not "every turn."** Users who want the old
  behaviour set `CV_VISION_INJECT_MODE=always`.
- **The plugin is opt-in.** It captures screen content, so nothing happens until its key is in
  `plugins.enabled`.
- Frame diffing runs on a 64x64 fingerprint of a box-reduced copy instead of a PNG round trip,
  and the intake resize + PNG encode happen only when a frame actually changes (or the preview
  copy goes stale). Per-tick cost on a 4K display: ~290 ms -> ~115 ms of CPU.
- `/preview` serves JPEG (~3x smaller, much faster to encode) and reuses the encoded preview for
  an unchanged frame, so the pane's 6 s poll costs ~2 ms instead of ~30 ms.
- `/preview?hwnd=` resizes inside the capture thread at the requested width instead of encoding a
  full-size PNG and shrinking it on the way out (~4x faster per picker row).
- `desktop/plugin.js`: hardcoded `#e5484d` fallbacks replaced by the app's `--ui-danger` token.
- The "English verification" claim is gone. The pipeline asks for English in the prompt and
  passes through whatever the model returns — including non-English — so the README states that
  contract instead of claiming a gate that does not exist.
- The privacy section discloses what it never said: frames go to the session's model (a
  third-party API on a cloud provider), every described frame is a billable call, an injected
  block becomes part of the session transcript (`api_content` sidecar), and a watching turn can
  carry up to ~1200 characters.

### Fixed
- **Unloading the plugin never stopped the watch.** The agent half registered `plugin_unload` as
  a hook, but that name is not in the host's hook registry, so the callback was never dispatched —
  `hermes plugins validate` failed and a disabled plugin left its capture loop (and an open
  camera) running. It now uses `ctx.on_unload()` and asks for a stop through the state directory
  the two halves already share, because the agent half runs in a different process and cannot
  stop the backend's engine directly. The loop consumes `stop_request` on its next tick, releases
  the source, and publishes a terminal `running: false` status.
- **A capture loop that crashed or was killed left `running: true` in `status.json` for good.**
  Seen live in practice: a loop died after a vision-model failure and its status file still
  claimed to be running twenty hours later, because only a *clean* stop reached the terminal
  write. Two halves, one rule: the loop now heartbeats the file on every tick (`heartbeat_at`,
  refreshed in `_publish`), the thread wrapper `_run_guarded` publishes the terminal state on
  every exit path including a crash (logging `loop_crashed` with the traceback), and the reader
  in the agent half refuses a `running` claim whose heartbeat — or, for writers predating the
  field, whose file mtime — is older than 120 s. The backend also heals such a file itself the
  next time a `/status` request wakes it, rewriting it as stopped and logging
  `stale_status_corrected`.
- `_write_json` used a fixed `<name>.tmp` path, so two writers (the engine thread plus a probe, a
  CLI call or a second start) collided and a tick died with `PermissionError`. The temp name now
  carries pid + a random suffix, and the final swap retries briefly for readers holding the
  target — 8 threads x 25 writes: 100 collisions before, 0 after.
- **The config table was incomplete.** `CV_PREVIEW_MAX_AGE_S` (the preview-refresh cadence) and
  `CV_VISION_MAX_WIDTH` had no row, and the intake precedence is now spelled out as
  `_vision_intake()` applies it — `CV_VISION_MAX_EDGE` (older alias `CV_VISION_MAX_WIDTH`), with
  `CV_VISION_MAX_PIXELS` taking precedence over the edge caps. Every variable the code reads is in
  the table, and the `CV_*` variables are described as read from the backend process environment
  (not `config.yaml`).
- `pyproject.toml` shipped an invented author email and three dead repository URLs.
- `plugin.yaml` declared a `repository` key that is not in the manifest schema. Unknown fields are
  warned about and ignored, so every load logged an unknown-field warning and the real repository
  link was never surfaced — the key is `homepage`.
- **The README never said how to enable the plugin, and it misstated the install path.** Standalone
  plugins load only when their key is in `plugins.enabled`; the install steps now cover that, and
  the claim that `hermes plugins install ...` "enables it for you" was wrong — the command asks
  "Enable now? [y/N]" and defaults to no, so the docs now pass `--enable` explicitly.
