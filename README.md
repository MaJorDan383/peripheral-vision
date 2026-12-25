# Peripheral Vision

[![tests](https://github.com/MaJorDan383/peripheral-vision/actions/workflows/tests.yml/badge.svg)](https://github.com/MaJorDan383/peripheral-vision/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Platforms: Windows stable, Linux preview, macOS preview](https://img.shields.io/badge/platforms-Windows%20stable%20%C2%B7%20Linux%20%2B%20macOS%20preview-9cf.svg)](#platform-support)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
[![Hermes 0.20.1+](https://img.shields.io/badge/Hermes-%E2%89%A50.20.1-8a63d2.svg)](plugin.yaml)

Peripheral Vision is a plugin for [Hermes](https://hermes-agent.nousresearch.com/docs) that keeps a live view of your screen, windows, and cameras, and feeds fresh descriptions to Hermes before each response. It turns your desktop into a persistent context source so Hermes can see what's on your screen, which window is focused, and what your cameras see — without you having to screenshot every time.

## How it goes beyond computer use

Hermes's `computer_use` tool can screenshot an on-screen window and act on it.
Peripheral Vision is built for a different job, and its **read-only** Model snapshots go
further where computer use cannot:

- **Webcam capture** — cameras are first-class sources alongside displays and windows
  (virtual cameras stay hidden); `computer_use` has no camera capture.
- **Per-monitor targets** — capture one chosen display; `computer_use` exposes windows or a
  whole screen, not per-monitor capture.
- **Native-detail cropping** — `rect` fractions crop before the 1400 px cap so small UI stays
  sharp; `computer_use` has no crop (it offers SOM overlays and AX structure instead).
- **Background minimized-window capture** — restores a minimized window without activation
  for the frame and minimizes it again; `computer_use`'s capture lane targets on-screen
  windows, and its background-first input does not promise minimized pixel capture.
- **Watched-source context** — a watched-source snapshot carries the latest watch description
  and watched flag; `computer_use` returns pixels/AX only.
- **User-scoped privacy hand-over** — Capture control is a deliberate choice: Model plus
  **Any Source** or **Chosen Source** (only the sidebar-chosen source, running watch
  required); `computer_use` uses per-action approval and has no persistent source scope.
- **Ambient awareness** — continuous watch descriptions ride turns under Rides-your-turns
  (`on mention` default); `computer_use` is on-demand only.

## Features

- **Display capture** — grabs whole displays: a GDI screen grab on Windows, `import`/`grim` or the desktop portal on Linux
- **Window capture** — captures a single application window's *own* pixels: PrintWindow, falling back to a DWM thumbnail (the same path that serves a minimized window's last frame); on an on-demand snapshot a window other windows cover is revealed for a moment without activation, because Chromium-based browsers stop painting an occluded window — a playing YouTube/video would otherwise be captured as a frozen blur, and only screen-grabbing a window that is actually on top of its own area
- **Camera capture** — enumerates cameras and grabs frames (DirectShow on Windows, V4L2 on Linux); a camera's row states the mode a watch negotiates — the largest its driver offers — which is the size its frames come back at
- **Video windows stay in the background** — the watch knows when its window is showing moving picture (live frames that move between ticks; a minimized window is probed once the same way) and keeps it out of the minimized state, restored without activation directly behind the foreground window so the video keeps playing in view of the watch; it is minimized again only when the watch leaves video — switching to a non-video source or stopping
- **Vision routing** — sends frames to your `auxiliary.vision` model when Hermes has one set up
  (the same backend Hermes sends image input to, even when the main model can see), otherwise
  to the model the live session is running; if that model cannot see and no auxiliary vision
  pick is configured, it falls back through a list of vision-capable models
- **Pre-LLM context injection** — adds live descriptions to a turn through the `pre_llm_call` hook, gated by the inject mode (picked in the pane, or `PV_VISION_INJECT_MODE`) so a screen that has not moved does not pay for itself on every turn
- **Desktop pane** — shows a live preview with monitor/window/camera picker and vision model candidates. Picker thumbnails load lazily as rows come near the viewport (only a handful of `/preview` captures run at once, bounded to 4), `window-<hwnd>` lookups are direct (no full enumeration) and window exe lookups are cached briefly, so a 150-window list opens quickly instead of grabbing every row at once
- **Snapshots** — two always-visible buttons in the composer, right of its **+** button: a camera frame, or a drag-cropped screenshot of a display or window, lands in the message input ready to send; their source menus show the same live preview thumbnails as the pane's picker
- **Capture control (User / Model + source scope)** — the capsule beside the + button in the composer says who may take snapshots: **User** (the default — only your buttons) or **Model**. Clicking **Model opens a sleek popup** with an **Any Source / Chosen Source** toggle: **Any Source** (the default) lets the model list and snapshot **any listed display, window or camera** — not just the watched one, with no watch needed for an explicit `source_id`; **Chosen Source** restricts it to the source currently chosen in the sidebar (a running watch is required, listing returns only that source). Confirming the popup hands the snapshot tool (`peripheral_vision_snapshot`) to the model for that scope. While Model holds capture, a `pre_tool_call` hook blocks `computer_use`'s pure screenshot action (`action='capture'`) and forces `capture_after: false` on single `computer_use` actions, pointing the model at `peripheral_vision_snapshot`; `computer_use` control loops (`program` / `run_steps`) and click/typing actions are left untouched, and switching Capture control back to User restores normal `computer_use` screenshots. "Rides your turns" stays on mention by default, so the model only sees a frame when it asks for one — never an automatic image stream; the Model button's tooltip says so, and there is no Capture control dialogue in the sidebar

## Platform support

| Platform | Status | Notes |
|---|---|---|
| **Windows 10/11** | ✅ **Stable** | DWM monitor + window capture, DirectShow cameras — the original, battle-tested path. |
| **Linux — GNOME/Wayland** | 🧪 **Preview** | Live-verified on Ubuntu 24.04 GNOME (Wayland). Monitors, window list and per-window crops work via `xdg-desktop-portal`. Caveats below. |
| **Linux — X11 / KDE / wlroots** | 🧪 **Preview (unverified)** | Code-complete and unit-tested (EWMH/`wmctrl`, XComposite, grim), but not yet run on a real session of those types. |
| **macOS** | 🧪 **Preview (unit-tested only)** | Displays and per-window capture through CoreGraphics, cameras through AVFoundation, `screencapture` fallback tier. Needs the **Screen Recording** grant; not yet run on a real Mac — see caveats below. |

**Linux preview caveats:**
- **Grab speed depends on the tier in use.** With a PipeWire ScreenCast stream a frame costs one
  file read and a watch runs at its own cadence; without one, every frame goes through a one-shot
  portal screenshot (~1.5–3.2 s), so a watch loop runs much slower than on Windows (~50 ms).

  [Faster Wayland capture](#faster-wayland-capture-optional) is one `apt install` away.
- **Window crops are region-crops on Wayland when no window stream is running** — an overlapping
  window can bleed in, because the portal's Screenshot API cannot expose window geometry. A
  ScreenCast stream returns the window's own pixels and has no such limit.
- **First grab shows a one-time portal consent dialog** (persisted afterwards via the portal).
- **Camera capture is untested on real Linux hardware** — reports welcome.

**macOS preview caveats:**
- **Screen Recording permission is required, and until it is granted a grab is black —
  silently.** macOS returns black frames with no error and hides window titles unless the
  *host* process holds the grant (System Settings → Privacy & Security → Screen Recording, then
  restart the app). The plugin never passes that black frame off as a picture: the pane's status
  line names the reason whenever a grab comes back without pixels, and `GET /sources` reports
  `capture.permission.screen_recording` as `granted`, `denied` or `unknown`. The prompt is asked
  for once, from the first capture attempt — never by listing sources.
- **Window capture needs `pyobjc-framework-Quartz`**, declared with a `sys_platform == "darwin"`
  marker so it installs on a Mac and nowhere else. A host without it still captures displays and
  cameras through `screencapture`, and reports why the window list is empty.
- **A minimized window has no live frame.** macOS has no equivalent of DWM's thumbnails, so the
  plugin serves the last frame it captured for that window, with the reason attached; restoring
  the window upgrades back to a live grab on its own.
- **Frames are native pixels** — 2× on a Retina display. Each monitor row carries its `scale`.
- **Not yet run on a real Mac.** Geometry, parsing, tier selection, permission states and every
  fallback are pinned by tests that run on all three OSes, but no CI runner can grant Screen
  Recording inside a GUI session. Reports welcome — the design record is
  [docs/macos-feasibility.md](docs/macos-feasibility.md).

## Installation

Source, issues and releases: **https://github.com/MaJorDan383/peripheral-vision**

### Requirements
- **Windows 10/11** (Win32/DWM/DirectShow), **Linux** or **macOS** (see
  [Platform support](#platform-support)). See [docs/cross-platform-capture.md](docs/cross-platform-capture.md) for the exact per-session
  feature matrix.
- Python 3.10+
- Hermes **0.20.1 or newer** (declared as `requires_hermes` in `plugin.yaml`). 0.20.1 is the
  oldest host that has everything the plugin calls — `ctx.on_unload` and the `pre_llm_call`
  hook both landed in it. Hosts before 0.21.2 ignore the declaration entirely (they warn, they
  never refuse); from 0.21.2 on, the loader enforces it. Use **0.21.4+** if the vision model
  lives on OpenCode Zen/Go: those endpoints reject requests without session-affinity headers,
  and the host helper that builds them only exists from 0.21.4.
- **Optional, Linux only:** `gstreamer1.0-pipewire`, `gstreamer1.0-tools` and a `python3` with
  PyGObject (`python3-gi`) turn on the PipeWire ScreenCast tier — see
  [Faster Wayland capture](#faster-wayland-capture-optional). Without them, Wayland capture
  falls back to the one-shot portal screenshot and nothing else changes.
- Python packages `opencv-python-headless` (`>=4.5,<6`), `Pillow` (`>=10.0,<14`) and `openai`
  (`>=1.0.0,<3`) — declared in `pyproject.toml` (`[project].dependencies`), the file Hermes reads
  for plugins. Hermes installs them when you install or enable the plugin, resolved together with
  Hermes's own dependency ranges (a combination that cannot resolve is refused up front), and
  re-applies them after `hermes update`. To install them yourself instead:
  `pip install "opencv-python-headless>=4.5,<6" "Pillow>=10.0,<14" "openai>=1.0.0,<3"`

### Faster Wayland capture (optional)

On Wayland a frame normally costs a one-shot portal screenshot and a full-screen PNG decode
(~1.5–3.2 s). When the pieces below are present the plugin instead asks the portal for a
**ScreenCast** stream and reads the compositor's own frames directly — a few milliseconds each,
with no dialog after the first — and, unlike screenshots, it can return a *window's own* pixels
rather than a crop of the region it happens to occupy:

```bash
# Debian/Ubuntu — the decode pipeline, and the interpreter the portal helper runs on
sudo apt install gstreamer1.0-pipewire gstreamer1.0-tools python3-gi
# Fedora: sudo dnf install pipewire-gstreamer gstreamer1-plugins-base python3-gobject
# Arch:   sudo pacman -S gst-plugin-pipewire gstreamer python-gobject
```

Nothing else is needed and nothing has to be enabled: the tier is probed on first use, and every
failure — an X11 session, a portal built without ScreenCast, a missing `pipewiresrc` element, no
`python3` with PyGObject, a refused consent — leaves the screenshot tier exactly as it was.

Nothing is silent, either: on Linux and macOS `GET /sources` gains a `capture` block naming the
platform and saying whether a stream is available, the watch status carries the `grab_method` that
produced the current frame, and the pane's status line names the reason whenever a frame is not live
— for example a window being shown as a screen region because no window stream is running, or a
macOS grab with no pixels because the Screen Recording grant is missing.

If a stream never turns on, the `capture` block in `GET /sources` carries the reason — and the same
answer comes from the probe, run on the machine that has the Wayland session. It needs nothing but
`python3`:

```bash
cd "<hermes home>/plugins/peripheral-vision"   # the folder Hermes installed the plugin into
python3 -c "import sys; sys.path.insert(0, 'dashboard'); import capture_pipewire as p; \
  print(p.probe(refresh=True)['reason'] or 'screencast: ready')"
```

| It prints | What is missing |
| --- | --- |
| `not a Wayland session` | an X11 session — expected, X11 has its own tier |
| `gst-launch-1.0 not found (install gstreamer1.0-tools)` | the `gstreamer1.0-tools` package |
| `gstreamer pipewiresrc missing (install gstreamer1.0-pipewire + gst-plugins-good)` | `gstreamer1.0-pipewire` |
| `no python3 with PyGObject (gi) for the portal helper` | `python3-gi` |
| `screen sharing was declined` | the picker was dismissed — nothing is captured until it is answered |

All of these are fallbacks rather than failures: capture carries on through the screenshot tier.

### Install from the Hermes CLI (recommended)

```bash
hermes plugins install MaJorDan383/peripheral-vision --enable
```

Hermes fetches the repository, installs the declared dependencies, and — because of `--enable` —
turns the plugin on in the same step, skipping the "Enable now?" prompt. Add `--yes-deps` when
nothing can answer that prompt (CI, SSH automation, a container entrypoint).

### Manual install

Clone or download the repo, then copy the plugin directory into your plugins folder:

**PowerShell (Windows):**
```powershell
Copy-Item -Recurse peripheral-vision "$env:LOCALAPPDATA\hermes\plugins\peripheral-vision"
```

**Git Bash / MSYS:**
```bash
cp -r peripheral-vision/ "$LOCALAPPDATA/hermes/plugins/peripheral-vision/"
```

If you run Hermes with a custom `HERMES_HOME`, use `$HERMES_HOME/plugins/peripheral-vision` instead.

### Enable it

Hermes loads a **standalone** plugin only when its key is listed under `plugins.enabled`, so a
directory you copied in stays inert — no capture, no context injection — until you say so:

```bash
hermes plugins enable peripheral-vision     # turn it on
hermes plugins disable peripheral-vision    # turn it off without deleting anything
hermes plugins list                         # state of everything installed
hermes plugins show peripheral-vision       # version, hooks and details for this plugin
```

## Configuration

The plugin reads environment variables for tuning. They are read from the process that runs
the Hermes backend (the desktop app inherits your user environment):

| Variable | Default | Description |
|----------|---------|-------------|
| `PV_VISION_TIMEOUT_S` | `60` | Timeout (seconds) for a single vision API call |
| `PV_VISION_ATTEMPTS` | `2` | Attempts per frame before reporting failure |
| `PV_VISION_MAX_TOKENS` | `1200` | Completion budget for a description. It has to fit a reasoning model's think block: a vision slug behind a relay can spend ~400 tokens before writing any text, and a starved reply comes back as `finish_reason: "length"` with empty content |
| `PV_VISION_MAX_EDGE` | `1024` | Longest edge of the frame sent to the model (wins over `PV_VISION_MAX_WIDTH`) |
| `PV_VISION_MAX_PIXELS` | _(unset)_ | Total-pixel budget for that frame; takes precedence over the edge caps |
| `PV_VISION_MAX_WIDTH` | `1024` | Older alias for the edge cap, and the width cap on the watch's own frames |
| `PV_VISION_SQUARE` | _(unset)_ | Force a square intake (auto-enabled for CLIP-style encoders) |
| `PV_VISION_PROMPT` | _(built-in)_ | Prompt sent with each frame for description |
| `PV_VISION_INJECT_MODE` | `on_mention` | When a fresh reading rides a turn; a pick in the desktop pane overrides it — see [Injection modes](#injection-modes) |
| `PV_PREVIEW_MAX_AGE_S` | `6.0` | How stale the frame behind the pane preview may get while nothing moves (matches the pane's own 6s poll) |
| `PV_SOURCE_FAILURE_LIMIT` | `3` | Consecutive capture failures before the watch stops |
| `PV_CAMERA_MAX_INDEX` | `4` | Probe floor — the probe covers every enumerated camera, never fewer than this |
| `PV_CAMERA_CACHE_S` | `600` | Seconds the enumerated camera list stays cached |
| `PV_CAMERA_PROBE_TIMEOUT_S` | `5.0` | Timeout (seconds) for detecting one camera |
| `PV_CAMERA_MAX_WIDTH` | `0` | Cap the mode a watch negotiates, e.g. `1280`. Frames are downscaled for the model's intake anyway, so the biggest mode can cost camera time for nothing — unset or `0` keeps the largest mode the driver honours |
| `PV_CAMERA_PROBE_ALL` | _(unset)_ | Set to `1` to probe every camera again. Probes skip virtual cameras — opening Phone Link's virtual camera pops its stream window — so those rows carry their remembered size until picked, and the picker lists them only when **Show virtual cameras** is ticked |
| `PV_FFMPEG` | _(unset)_ | Path to the `ffmpeg` used for the free DirectShow camera-name listing (names + monikers drive virtual-camera hiding). Falls back to `FFMPEG_BINARY`/`FFMPEG_PATH`, `shutil.which("ffmpeg")`, `C:\tools\ffmpeg\bin\ffmpeg.exe`, and the ffmpeg bundled with the Hermes app |
| `PV_CAMERA_PREVIEW_LINGER_S` | `10` | Seconds a camera opened for a picker thumbnail stays warm so the next thumbnail is near-instant (cold opens are ~2–3 s; warm reads are ~50–90 ms). `0` releases immediately; clamped 0–120. Only ever closes a handle still flagged as a preview handle — a watch/snapshot camera is never closed by this timer |
| `PV_MODEL_SNAP_MAX_EDGE` | `1400` | Longest edge of the frame the model's snapshot tool hands back (the watch's own description frames follow `PV_VISION_MAX_EDGE`) |

Choosing the vision model is **not** an environment variable, and the plugin does not keep a
vision model of its own. Frames go to the model Hermes itself would use for an image, in this
order: the `auxiliary.vision` model picked in Hermes' own settings (Settings → Models) whenever
one is set up — the same backend Hermes routes image input to in `auto` mode, even when the main
model can see; otherwise the model the live session is running. An *unknown* verdict is not "cannot
see": a relay alias the catalog has never heard of is tried, and the refusal (or the successful
description) is recorded as this plugin's own evidence. The session model also stays on the ladder
under an aux pick, so a pick that stops working costs one frame rather than the feature. With no
aux pick and a session model Hermes positively reports as text-only, the route walks the first
vision-capable model of Hermes' own fallback list (proven, then declared, then
`fallback_providers`). A route that answers
`400/401/403/404/405/422` — or cannot be reached — is set aside for five minutes and tried no
more, so a setting you fix recovers by itself. When nothing on the ladder can see, the pane names
the model that blocks you, the setting at fault and how to resume. Versions before 1.6.0 could
pin a model from the pane (`vision_model.json`); that file is ignored and swept on the next watch.

**What counts as "cannot see".** Only a refusal that names image input, or a reply that admits it
could not see the frame ("I can't see the contents of your screen") is a capability verdict. A
missing model, a model that is not served on that endpoint, an image-*generation* model, an
embedding endpoint, a spent context window or a rejected key are route problems: the ladder moves
on and reports them as what they are. Conflating the two is what told users their working model was
blind.

**Observed capability.** An OpenAI-compatible relay renames models per key, so neither
`config.yaml` nor models.dev can say whether `cmd/…-vision-exp` can see — both resolve to *unknown*,
which the pane never renders as "cannot see". A frame this plugin described, or an explicit refusal,
is first-hand evidence and outranks the catalog: it is remembered in `observed_caps.json`, leads the
pane's candidate list, and keeps a model already watched failing out of it.

## Usage

The plugin loads with Hermes but **never picks a source for you**: watching starts only when you
choose a display, window, or camera in the desktop pane. The pane shows:

1. **Monitor picker** — click a monitor to preview its frame
2. **Window picker** — select an application window to capture
3. **Camera picker** — switch between connected cameras; software cameras (a phone's virtual camera, headset feeds, broadcast filters) stay hidden behind a **Show virtual cameras** tick in that list
4. **Vision candidates** — read-only list of models in your config that can see, shown when the session model cannot
5. **Inject picker** ("Rides your turns") — when fresh readings are shared; see [Injection modes](#injection-modes)
6. **Capture Rate** — a typed value (not a list): seconds like `5s` or `1.5s`, or milliseconds like `500ms` (0.5s–600s); an empty box means the 5-second default. Every watched source always keeps a rhythm; snapshots from the composer buttons are on demand at any rate; see [Snapshots](#snapshots). The **Choose source** / **Change source** button sits centered under the title with an eye-shaped oval outline — resized to human-eye proportions (~3.1:1, 160 × 51 px) with an open ring of 48 px and an inner circle of 18 px; the smaller **Stop** oval stays ~3:1 with a 32 px ring and 13 px inner circle. Its drawn eye spans the oval: two nearly-touching eyelids with lashes stretch across the full oval while idle, smoothly crossfading to the original centered ring-and-iris eye on hover or while a source is selected (live). A source selected also shows the smaller **Stop** button below it — the same oval style with a full-oval closed-eye motif — and stopping closes both the preview and the descriptions history box
7. **Status** — live status of the capture engine, frame count, source info

Once a source is selected, descriptions are injected into Hermes context before a response,
giving the assistant a live view of your screen. How often is yours to decide:

### Injection modes

Pick it live in the desktop pane — the **"Rides your turns"** select, just above the
Capture-Rate picker. The pick is stored in the plugin's state directory (`inject_mode`) and read on every
turn, so it applies to the next turn in every session without a restart. Without a pane pick,
`PV_VISION_INJECT_MODE` — set in the environment that runs the Hermes backend — supplies the
value; without either, the default applies. A pane pick outranks the environment variable;
deleting the `inject_mode` file (or posting an empty mode to `POST /inject_mode`) restores the
environment/default value. The select's tooltip names where the current value comes from.

| Mode | What rides a turn |
|------|-------------------|
| `on_mention` *(default)* | Only when your own message points at the screen — `screen`, `monitor`, `display`, `desktop`, `what do you see`, `can you see`, `look at`, `see this`, `this window`, `visible` (the full list is `MENTION_PATTERNS` in `__init__.py`, kept narrow on purpose: firing on the word "window" in "open a new window" costs tokens on a turn that never needed eyes). User mentions only — a model tool call never licenses ambient text |
| `on_change` | Only when the reading differs from the last one sent in that session — plus a re-send of unchanged content every 10 minutes, so a screen that never moves is still re-anchored instead of going silent for the rest of a long session |
| `always` | Every turn while the reading is fresh (what the plugin did before modes existed) |

Rides your turns only governs ambient sharing: the model's capture gate lives in the
composer's Capture control popup (Any Source / Chosen Source scope), and selecting Model
leaves this select on `on_mention` by default.

Every mode keeps the same hard gates: the capture loop must be **alive** — its heartbeat in
`status.json` newer than 120 seconds, so a backend that crashed or was killed stops injecting
instead of riding its last reading — and the newest frame must have arrived within the last 90
seconds (a stale description is misleading, so it is never injected). The block is capped at 1200
characters and 3 descriptions. An unrecognised value logs a warning once and falls back to
`on_mention`.

`on_change` compares the descriptions themselves, not the whole block: the header states the
frame's age, which changes every turn, so a whole-text comparison would never match and the mode
would save nothing.

### Snapshots

Two **snapshot buttons** sit in the composer directly right of its **+** button, always visible:
one button with a camera icon (a camera frame) and one with
a screen-crop icon (a screenshot). Each button first pops the matching source list — cameras for
the camera button; displays and application windows for the screen button — with the same live
preview thumbnail on every row that the pane's picker shows (a window's live frame, or its last
frame while minimized; a quiet virtual camera is never opened for one) — and picking a source
opens a live view where you drag out the area to keep. The crop view opens at once: the dialog
is already on screen while a webcam is still waking ("opening the camera…"), and the first
frame the start route returns becomes the feed's first image instead of a second roundtrip.
Snapping crops at the source's full
resolution, saves a PNG under the plugin's state directory (`snaps/`), and stages it into the
chat **message input**, ready to send like any other image. No drag? The whole frame is taken.
The folder holds the crop you just took and the one before it — nothing older, so a session of
retakes can't fill the disk, and the image in the input rides the response's own bytes rather
than the file. A Capture Rate edit (typed into the pane's box — e.g. `5s`, `1.5s`, `500ms`; empty = `5s`) is applied to a running watch without a restart; there
is no manual rhythm — a watch always keeps blinking, and snapshots are on demand. The crop view
is fed at up to 1920 px wide for a display/window still, while a camera's live feed is a lighter
1280 px preview re-encoded each poll (the poll itself is 500 ms), and the crop itself is cut
from the full-resolution capture — a display/window still at its resolution, a webcam from a
fresh frame at its live mode (a camera the snapshot opened is given its fast full-HD MJPG
preview mode instead of the watch's slow still-capture mode, so opening is faster and the feed
keeps up; a camera a watch already holds keeps the watch's mode) — so the image
that reaches the input stays sharp from a 4K display; and if a live capture fails — a minimized
window whose surface has gone blank, a camera that hands out no frame — the snapshot answers
with the **last frame captured** for that source, labelled with its age. Restoring a minimized window while its crop
view is open upgrades the feed to a fresh full-resolution capture on the next poll — waiting
out the restore animation and matching the capture to the window's live frame bounds, so a
poll that lands mid-restore keeps the frozen frame instead of adopting a clipped one — no
Retake needed.

Beside the two buttons is **Capture control** — one obround capsule holding the stacked
**Capture** over **Control** label, a hairline divider, and the **User** (person icon) /
**Model** (assistant icon) selector. The lit segment is who may capture: its outer end is
rounded to match the capsule outline while its inner edge stays straight at the middle.
**User** is the default and means only your buttons can take snapshots. Clicking **Model opens
a sleek scope popup** — a confirmation step (never a one-click hand-over) with an **Any Source /
Chosen Source** toggle, two option cards with icons and descriptions — and confirming hands the
snapshot tool to the model for that scope. Clicking Model while it is already active reopens the
popup to change the scope. The Model button's tooltip explains that "Rides your turns" defaults
to **on mention**, so the model only sees a frame when it asks; nothing is pushed ambiently.
**Any Source** (the default) lets the model call `peripheral_vision_snapshot` itself, **list**
the capturable sources (`action='list'`), and snapshot either the watched source (no `source_id`;
needs a running watch) or **any listed display, window or camera** by `source_id` — not just the
watched one, and no watch is needed for that path. **Chosen Source** limits it to the source
currently chosen in the sidebar: `action='list'` returns only that source, other `source_id`s are
refused (`not_in_scope`), and a running watch is required. A snapshot is a fresh grab at the
source's own size, not the preview, capped at 1400 px on the long edge
(`PV_MODEL_SNAP_MAX_EDGE`) unless cropped smaller with `rect` (fractions, taken before the cap so
a small region stays at native detail). A minimized window is restored in the background
**without activation**, captured at full size and minimized again in the same call
(`capture.grab_highres`). A window other windows **cover** is revealed for a moment **without
activation** (SWP_NOACTIVATE — the foreground never changes), captured as soon as it repaints,
and put straight back beneath the window that covered it: Chromium-based browsers (Chrome, Edge,
Vivaldi, Electron apps) stop drawing frames for an occluded window, so a covered browser playing
a video serves its frozen last frame — YouTube's blurred ambient backdrop — through PrintWindow,
the DWM thumbnail and WGC alike. The watch loop keeps the plain grab: revealing on its cadence
would flash a background window over whatever you are doing every tick. The
watched source's snapshot still carries the latest description; a directly requested other
source says so instead. A frame reaches the model only as the result of its own snapshot call,
and clicking **User** takes the ability back immediately. The sidebar no longer carries a
Capture control dialogue — the tooltip and the popup explain the gate.

## Security & Privacy

This plugin captures screen content and enumerates window titles. Key facts:

- **The plugin's routes are served by the Hermes dashboard** at
  `/api/plugins/peripheral-vision/*`, so they are reachable wherever that dashboard is
  reachable. Access control is inherited from the dashboard's own auth and binding: if the
  dashboard is reachable at an address, these routes are reachable there too.
- **Content is gated on the pane's selection.** `/preview`, `/start`, `/snap/start`,
  `/snap/frame` and `/snap` — and the description text inside `/status` — refuse unless the
  plugin pane holds a selected source, re-published every 10 seconds with a 45-second TTL, so
  a closed or crashed pane closes the gate by itself. The composer's snapshot overlay publishes
  its own source while it is open and keeps the same 10-second beat when the pane is not
  mounted, closing the gate when it ends. A dashboard session that never opened the pane gets a
  `selection_required` refusal and an empty ring buffer, never your screen.
  Window titles stay in the source lists (source metadata, the same class of thing a task
  manager shows); stop, interval, inject-mode and vision settings stay reachable so a watch
  can always be torn down — only pixel-derived content is gated.
- **The model's snapshot tool is gated by Capture control = Model plus the popup's source
  scope.** `peripheral_vision_snapshot` refuses both actions while **Capture control** beside
  the + button is User (the default; `needs_handover`). Picking Model opens the scope popup —
  **Any Source** (default) or **Chosen Source** — and the persisted scope is enforced:
  - *Any Source*: `action='list'` returns the same source enumeration the pane picker shows
    (displays, windows, cameras; quiet virtual cameras stay hidden), including window
    titles/executables — metadata, no pixels. `action='snapshot'` with a `source_id` captures
    that source without needing a watch; omitting `source_id` captures the watched source
    (needs a running watch).
  - *Chosen Source*: `action='list'` returns only the source currently chosen in the sidebar
    (no enumeration of other windows), `action='snapshot'` captures only that source with a
    running watch, and any other `source_id` is refused (`not_in_scope`).
  A different camera than the one a running watch holds is refused rather than swapping the
  device; virtual/quiet cameras are never opened by a guessed id (`virtual_camera`). A
  minimized window is restored in the background **without activation** for the grab and
  minimized again straight after (the app's own restore events do fire during that moment; our
  calls do not change the foreground); a covered window is revealed for a moment **without
  activation** for an on-demand snapshot and put straight back (the watch never does this — a
  covered window's own pixels are frozen for Chromium browsers). No image or
  description is ever pushed ambiently: a snapshot call does not license `on_mention` text, and
  the frame travels as a native image part of the tool result (with a text summary for
  text-only models). Clicking User revokes the ability immediately; the Model button tooltip
  and the popup explain the gate ("Rides your turns" defaults to on mention).
- **Treat a running watch as screen-sharing** — while a source is selected in the pane,
  whatever is in the watched region is readable through the preview and status routes by
  anything that can reach the dashboard, so do not expose the dashboard to an untrusted
  network while watching.
- **Camera access is opt-in** — a camera is opened only when explicitly selected, and the
  device is released on stop so its LED does not stay lit.
- **Descriptions persist on disk** — `log.jsonl` keeps recent descriptions in the plugin's state
  directory, `$HERMES_HOME/cache/peripheral-vision/` (default `~/.hermes/cache/peripheral-vision/`,
  where `status.json`, `inject_mode` and `stop_request` also live). Delete `log.jsonl` to
  clear that history.
- **An injected description also becomes part of the session transcript.** The block rides the
  turn's user message, and the host stores the exact bytes sent to the model in the session
  database (the `api_content` sidecar, kept so a replay matches what the model saw). Deleting
  `log.jsonl` clears the plugin's own log; it does not remove the copies already recorded in your
  sessions.
- **Frames leave this machine.** Each changed frame is encoded and sent to whichever
  vision-capable model Hermes routes images to (the `auxiliary.vision` model when one is set up,
  otherwise the model the live session is running), with the built-in prompt. On a cloud
  provider that is a third-party API. Nothing is captured or sent while no source is selected,
  and stopping the watch ends it immediately.
- **Every described frame is a model call** — billed and rate-limited like any other call on
  that model. A busy screen at a short interval can mean hundreds of calls an hour; raise the
  interval, or set a cheaper `auxiliary.vision` model in Settings → Models, if that matters to you.
- **A watching turn can cost more tokens.** While the watch is running and the newest
  description is under 90 seconds old, up to ~1200 characters are eligible for injection — and
  with the default `on_mention` mode that happens only on turns that point at the screen.

## Language of descriptions

Frames are sent to the session's vision-capable model with a prompt asking for a concise
**English** description. That is a prompt instruction, not a filter: the pipeline stores and
injects whatever the model returns, including non-English text
(`tests/test_vision_pipeline.py::test_vision_description_passes_through_model_output` asserts
exactly that pass-through). If descriptions arrive in another language, the model or the prompt
(`PV_VISION_PROMPT`) is the thing to change — the plugin will not silently drop or translate a
response.

## Development

A Hermes install is not needed to work on the plugin — the suite is hermetic (no desktop session,
no camera, no model, no network).

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"       # Windows: .venv/Scripts/pip install -e ".[dev]"

.venv/bin/python -m pytest tests/ -q    # Windows: .venv/Scripts/python.exe -m pytest tests/ -q
ruff check .                            # the lint gate CI runs
```

CI (`.github/workflows/tests.yml`) runs those same two commands: the test suite on Linux with
Python 3.10/3.11/3.13 and on Windows with 3.11, plus the ruff lint job. See
[CONTRIBUTING.md](CONTRIBUTING.md) for the file layout, the test seams, and the two scope rules
(plugin-only, dependency-light).

## Security

A running watch is screen sharing. Read [SECURITY.md](SECURITY.md) before exposing the Hermes
dashboard to any network you do not trust, and report anything that could expose captured content
through a [private security advisory](https://github.com/MaJorDan383/peripheral-vision/security/advisories/new)
rather than a public issue.

## License

MIT — see [LICENSE](LICENSE).

## Changelog

See [CHANGELOG.md](CHANGELOG.md). Each version is published as a
[GitHub release](https://github.com/MaJorDan383/peripheral-vision/releases).
