/**
 * Peripheral Vision — desktop half.
 *
 * A pane that watches ONE explicitly chosen source: a whole display, an
 * individual application window, or a camera. The mode picker beside the source
 * button chooses which kind the picker lists, and mirrors the kind being watched;
 * the picker always prompts and nothing is captured until the user picks a source
 * and confirms (no default, no auto-pick).
 *
 * The pane is hide-only sidebar chrome (`hideOnly: true`): its tab has no ✕ (closing the only
 * pane of a single-pane plugin disables the whole plugin), so the app's own Hide row / "Toggle
 * strip tab" palette command hide it instead, and the status-bar chip toggles it — opening
 * re-registers the pane contribution when it was unmounted and asks the host to reveal it;
 * hiding uses host.dismissPane where the desktop has one and otherwise unmounts the
 * contribution, persisted in ctx.storage.
 *
 * A second picker ("Rides your turns") chooses WHEN fresh readings are shared: picking
 * one POSTs to the backend, which persists it where the agent half reads it on the next
 * turn — no restart. That pick outranks PV_VISION_INJECT_MODE, which outranks the
 * built-in default.
 *
 * Two snapshot buttons sit in the composer's leading lane, directly right of the app's "+"
 * button, always visible. One lists cameras, the other displays and application windows;
 * each pops its source list (with the live previews the pane's picker shows), opens a live
 * view, and the drag selection is saved to disk and staged into the chat INPUT through the
 * app's own paste route — a synthetic paste the composer cannot tell from ⌘V, so no desktop
 * change and no clipboard takeover is involved.
 *
 * Backend: /api/plugins/peripheral-vision/* (dashboard/plugin_api.py).
 *
 * Plain ESM, loaded uncompiled — UI is jsx() calls, not JSX syntax.
 * Only @hermes/plugin-sdk, react and react/jsx-runtime resolve.
 */

import {
  atom,
  Button,
  cn,
  Codicon,
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
  GHOST_ICON_BTN,
  GlyphSpinner,
  haptic,
  host,
  icons,
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
  Tip,
  useQuery,
  useQueryClient,
  useValue
} from '@hermes/plugin-sdk'
import { useCallback, useEffect, useRef, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'peripheral-vision'
// The webview's User-Agent: Electron's OWN honest UA (navigator.userAgent, with only the
// app-name token stripped). NOT a Chrome impersonation — Google's sign-in refuses a browser
// whose UA claims Chrome while its other signals (Sec-CH-UA brands, window.chrome) still say
// Chromium/Electron: "This browser or app may not be secure". Stock Electron's honest UA
// passes that check, so the player and the sign-in pages present the real thing.
const WEBVIEW_UA = (() => {
  const ua = String((typeof navigator !== 'undefined' && navigator.userAgent) || '')
  // "…(KHTML, like Gecko) Hermes Agent/1.2.3 Chrome/136.0.0.0 Electron/37.x Safari/537.36"
  // → "…(KHTML, like Gecko) Chrome/136.0.0.0 Electron/37.x Safari/537.36"
  return ua.replace(/\)\s+[^()]+\s+(?=Chrome\/)/, ') ')
})()
// The Referer the player webview presents. The desktop app's embed session injects
// `Referer: https://www.youtube.com/` into any YouTube request that has none — fine for the
// embed-host wrapper (its page is on 127.0.0.1), but for a TOP-LEVEL embed URL that reads as
// "embedded on youtube.com" and the player fails with Error 152 ("This video is unavailable").
// Setting httpreferrer on the webview gives every request a real embedder origin instead, so
// the injection never fires and YouTube accepts the embed (error 153 without one).
const WEBVIEW_REFERRER = 'http://127.0.0.1:9119/'
// Ad-blocking for the YouTube player webview. The guest is a real YouTube
// embed, so the pane injects into it the same way a userscript would: CSS
// hides the overlay/banner ad containers, and a tiny poller clicks "Skip" the
// moment it appears and jumps unskippable video ads to their end. It is
// injected on every dom-ready (first load and each sign-in round trip) through
// the webview's own insertCSS / executeJavaScript host APIs — no filter lists,
// no proxy, no extension, and nothing to keep updated. Both calls are
// best-effort: a guest that refuses them simply plays the video unblocked
// rather than breaking the player.
const YT_AD_BLOCK_CSS = `
.ytp-ad-overlay-container,
.ytp-ad-player-overlay-flyout-cta {
  display: none !important;
}
`
const YT_AD_BLOCK_JS = `
(() => {
  if (window.__pvAdBlock) return
  window.__pvAdBlock = true
  let adStart = 0
  const q = (sel) => document.querySelector(sel)
  const tick = () => {
    try {
      // Click "Skip" the moment it appears — the clean way out of a skippable ad.
      const btn =
        q('.ytp-ad-skip-button-modern') ||
        q('.ytp-ad-skip-button') ||
        q('.ytp-ad-skip-button-container button')
      if (btn) { btn.click(); adStart = 0; return }
      // No skip button: an unskippable ad. Gated on the player's definitive
      // ad-showing class so the main video is never seeked by mistake, then —
      // after a short grace period — jump the ad to its end so the video resumes.
      if (!q('.html5-video-player.ad-showing') && !q('.ad-showing')) { adStart = 0; return }
      if (!adStart) adStart = Date.now()
      if (Date.now() - adStart > 2000) {
        const v = q('video.html5-main-video')
        if (v && isFinite(v.duration) && v.duration > 0) v.currentTime = v.duration
        adStart = 0
      }
    } catch (e) {}
  }
  setInterval(tick, 400)
  tick()
})()
`
// The registry namespaces a contribution id as `<pluginId>:<localId>`, so the pane
// registered below is reachable as `peripheral-vision:pane`.
const PANE_ID = `${ID}:pane`
// On-screen visibility of that pane (`host.paneVisibility` is memoized per id, so this
// is resolved once and subscribed to normally — atom(false) for desktops without it).
const PANE_VISIBLE = typeof host.paneVisibility === 'function' ? host.paneVisibility(PANE_ID) : atom(false)
// Whether the pane contribution is mounted right now. The chip hides the pane by taking the
// contribution out of the host's pane area — ctx.register() returns that disposer, and on this
// desktop build it is the only "hide" a plugin is given (the host exposes paneVisibility,
// undismissPane and revealPane; there is no dismissPane). Visibility alone cannot answer "is
// the pane closed?" then: an unregistered pane is still in the persisted layout tree, so the
// host's own visibility atom can stay true for it. Both must hold for the pane to be on screen.
const PANE_MOUNTED = atom(false)
// Where a chip-hidden pane is remembered across reloads (ctx.storage is the plugin-scoped
// localStorage — the same persistence the app's own hidden strip tabs have).
const PANE_HIDDEN_KEY = 'paneHidden'
// The open snapshot overlay, shared by every composer that mounts the snapshot tools (and read
// by the pane, whose content gate holds the overlay's source while it is up). `host` is the
// SnapshotTools instance that opened it — that one alone renders the dialog, so a workspace with
// several mounted composers can never stack duplicate overlays.
const SNAP_SESSION = atom(null)
// True while the pane component is mounted and holding the content gate itself. The snapshot
// overlay's own heartbeat / gate clear is only needed when the pane is not mounted (hidden or
// unmounted): with a live pane its gate effect already follows SNAP_SESSION.
const PANE_LIVE = atom(false)

// The watch's rhythm. There is no "manual" entry: the snapshot buttons live in the composer
// now, so a watched source always keeps its own blink rate. The rate itself is a free-text
// input instead of a fixed list: seconds ("5", "5s", "1.5s") or milliseconds ("500ms"), and an
// empty box means the 5-second default. The backend accepts 500..600000 ms.
const BLINK_DEFAULT_MS = 5000
const BLINK_MIN_MS = 500
const BLINK_MAX_MS = 600000
const BLINK_HINT =
  'seconds like 5s or 1.5s, or milliseconds like 500ms (0.5s–600s). An empty box means 5s.'

function parseBlinkInput(raw) {
  const text = String(raw == null ? '' : raw)
    .trim()
    .toLowerCase()
    .replace(/\s+/g, ' ')
  if (!text) return { ms: BLINK_DEFAULT_MS, empty: true }
  const match = /^([0-9]+(?:\.[0-9]+)?)\s*(ms|msec|milliseconds?|s|sec|secs|seconds?)?$/.exec(text)
  if (!match) {
    return {
      error: 'Capture Rate format: seconds like “5s” or “1.5s”, or milliseconds like “500ms”. Empty = 5s.'
    }
  }
  const amount = Number(match[1])
  const unit = match[2] || 's' // a bare number is seconds: "5" and "5s" both mean every 5 seconds
  const ms = Math.round(unit.startsWith('m') ? amount : amount * 1000)
  if (!Number.isFinite(ms) || ms < BLINK_MIN_MS || ms > BLINK_MAX_MS) {
    return { error: 'Capture Rate must be between 0.5s and 600s (500–600000 ms).' }
  }
  return { ms }
}

function formatBlink(ms) {
  const value = Number(ms)
  if (!Number.isFinite(value) || value <= 0) return `${BLINK_DEFAULT_MS / 1000}s`
  if (value % 1000 === 0) return `${value / 1000}s`
  if (value >= 1000) return `${Number((value / 1000).toFixed(3))}s`
  return `${Math.round(value)}ms`
}

// Every selectable source, listed together: displays, application windows and
// cameras under one flat picker. The backend sends all three kinds at once, so
// there is nothing to filter — the eye scrolls past nothing, and the pick is
// one decision instead of two.
const KIND_LABEL = { monitor: 'Display', window: 'Window', camera: 'Camera' }

// When a fresh reading rides a turn — the same three modes the agent half knows, ordered
// with the default first: on mention, then on change, then every turn. The labels are the
// user's words; the tooltip carries the full sentence.
// The model's capture gate is NOT here: it lives in the composer's Capture control popup
// (Any Source / Chosen Source scope), so this select only governs ambient sharing.
const INJECT_MODES = [
  { value: 'on_mention', label: 'on mention' },
  { value: 'on_change', label: 'on change' },
  { value: 'always', label: 'every turn' }
]
const INJECT_HINT = {
  on_change:
    'a fresh reading rides a turn only when the screen changed since the last one sent (re-anchored every 10 minutes)',
  always: 'every turn while the reading is fresh',
  on_mention: 'only when your message points at the screen, e.g. “look at my screen”'
}
// Where the current value comes from, named so the tooltip can say it.
const INJECT_SOURCE = {
  pane: 'picked here',
  environment: 'from PV_VISION_INJECT_MODE',
  default: 'built-in default'
}

// The desktop's Tailwind CSS is compiled at app build time from the app's own source, never
// from plugin files — so a utility class that only this file uses (``w-[128px]``, ``h-[72px]``)
// never reaches the shipped stylesheet and the box silently loses its size. Size the thumbnail
// with inline style; keep class names to ones the app itself uses. The 320px source in a 96px
// box is 3.3x density: sharp on a HiDPI display and small in the row.
const THUMB = { width: 96, height: 54 }

// Virtual cameras arrive flagged (``quiet``) from both the enumeration and the route. Filter and
// count them here as well, so the toggle is honest even while the running backend predates the
// show-virtual flag — the desktop backend mounts plugin code at BOOT, so a Python edit needs that
// process to respawn — and so the label is right either way. Once the backend filters too, this
// is a no-op on an already-filtered list.
function visibleCameras(data, showVirtual) {
  const cameras = (data && data.cameras) || []
  const shown = showVirtual ? cameras : cameras.filter(camera => !camera.quiet)
  const hidden =
    data && typeof data.cameras_hidden === 'number' ? data.cameras_hidden : cameras.length - shown.length
  return { cameras: shown, hidden }
}

// A picker can list up to 150 application windows. Mounting every row used to fire one
// /preview capture per row at once — 150 real window grabs (and camera opens) for rows the
// user never saw. Each thumbnail now waits until its own row is near the viewport: an
// IntersectionObserver per row disconnects the moment the row comes near, and where the
// observer is unavailable (tests / a bare host) every row is active immediately. The backend
// also bounds concurrent picker captures (plugin_api._PICKER_PREVIEW_GATE).
function useNearViewport(margin = '280px') {
  const ref = useRef(null)
  const [near, setNear] = useState(typeof IntersectionObserver === 'undefined')
  useEffect(() => {
    if (near) return undefined
    const node = ref.current
    if (!node || typeof IntersectionObserver === 'undefined') {
      setNear(true)
      return undefined
    }
    const observer = new IntersectionObserver(
      entries => {
        if (entries.some(entry => entry.isIntersecting)) {
          setNear(true)
          observer.disconnect()
        }
      },
      { root: null, rootMargin: margin }
    )
    observer.observe(node)
    return () => observer.disconnect()
  }, [margin, near])
  return [ref, near]
}

// One preview query shared by the pane picker rows and the composer menu rows: the same
// query key / dedupe / staleTime as before, enabled only once the row is near the viewport
// (`live`) and never for a quiet virtual camera (opening one pops stream windows / wakes
// devices). A quiet camera returns undefined so its row renders no thumbnail at all.
function useSourcePreview(source, ctx, live) {
  const isQuietCamera = source.kind === 'camera' && source.quiet
  const preview = useQuery({
    queryKey: [ID, 'preview', source.id],
    queryFn: () => ctx.rest(`/preview?source_id=${encodeURIComponent(source.id)}&width=320`),
    staleTime: 20000,
    refetchInterval: false,
    enabled: Boolean(live) && Boolean(source.id) && !isQuietCamera
  })
  return isQuietCamera ? undefined : preview
}

function SourceRow({ source, selected, onSelect, preview, rowRef }) {
  // A camera the probe deliberately did not open has no measured size — say so, don't print undefined.
  const size = source.width && source.height ? `${source.width}×${source.height}` : 'size unknown'
  const kind = source.kind || 'monitor'
  const isWindow = kind === 'window'
  const isCamera = kind === 'camera'
  const detail = isWindow
    ? `${size} · ${source.exe || source.class || 'application'}${source.minimized ? ' · minimized' : ''}`
    : isCamera
      ? `${size}${source.default ? ' · OS default' : ''}${source.readable === false ? ' · not readable' : ''}`
      : `${size} · ${source.device}`
  const shot = preview && preview.data && preview.data.ok ? preview.data.data_url : null
  // A minimized program's preview IS its last frame; say so on hover instead of implying it is live.
  const shotNote = shot && preview.data.waiting ? preview.data.waiting : 'live preview'
  const failed =
    preview && !shot && (preview.isError || (preview.data && preview.data.ok === false))
      ? String(
          (preview.error && preview.error.message) || (preview.data && preview.data.error) || 'no preview'
        )
      : null
  return jsxs('button', {
    type: 'button',
    ref: rowRef || null,
    onClick: () => onSelect(source),
    className: cn(
      'flex w-full items-center justify-between gap-2 rounded-md border px-2 py-1.5 text-left text-xs transition-colors',
      selected
        ? 'border-(--ui-accent) bg-(--ui-surface-active) text-foreground'
        : 'border-(--ui-stroke-secondary) hover:bg-(--chrome-action-hover)'
    ),
    children: [
      jsxs('span', {
        className: 'flex min-w-0 flex-col',
        children: [
          jsxs('span', {
            className: 'flex items-center gap-1 font-medium',
            children: [
              jsx('span', { children: source.label }),
              source.primary
                ? jsx('span', { className: 'text-(--ui-text-tertiary)', children: '· primary' })
                : null,
              (isWindow || isCamera) && source.badge
                ? jsx('span', { className: 'text-(--ui-text-tertiary)', children: `· ${source.badge}` })
                : null
            ]
          }),
          jsx('span', {
            className: 'text-(--ui-text-quaternary)',
            children: detail
          })
        ]
      }),
      shot
        ? jsx('img', {
            src: shot,
            alt: preview.data.waiting ? 'last frame (minimized)' : 'live preview',
            title: shotNote,
            className: 'shrink-0 rounded border border-(--ui-stroke-secondary) object-cover',
            style: { ...THUMB, backgroundColor: 'rgba(0, 0, 0, 0.2)' }
          })
        : preview
          ? jsx('span', {
              title: failed || 'capturing…',
              className: cn(
                'flex shrink-0 items-center justify-center rounded border border-(--ui-stroke-secondary) text-[10px] text-(--ui-text-quaternary)',
                failed ? '' : 'animate-pulse'
              ),
              style: THUMB,
              children: failed ? 'no frame' : ''
            })
          : null
    ]
  })
}

// A picker row with a live thumbnail: the backend serves /preview?source_id=… for any listed
// source, so every row shows what the watch would actually see — a window's live frame (a
// minimized one's last frame), a display's current contents, a camera's feed. A quiet camera is
// never opened for a thumbnail: opening a virtual camera has side effects nobody asked for
// (see capture_windows._camera_is_quiet).
function PreviewRow({ source, selected, onSelect, ctx }) {
  const [rowRef, near] = useNearViewport()
  const preview = useSourcePreview(source, ctx, near)
  return jsx(SourceRow, { source, selected, onSelect, preview, rowRef })
}

// One composer-menu row with the live thumbnail the pane's picker shows: /preview?source_id=…
// serves any listed source the same way the picker's rows use it (a window's live frame — a
// minimized one's last frame — a display's contents, a camera's feed) on the shared
// [ID,'preview',id] query cache, so a source previewed in one surface is already cached for
// the other. A quiet camera is never opened for a thumbnail.
function SnapMenuItem({ source, ctx, onPick }) {
  const [rowRef, near] = useNearViewport()
  const preview = useSourcePreview(source, ctx, near)
  const kind = source.kind || 'monitor'
  const size = source.width && source.height ? `${source.width}×${source.height}` : 'size unknown'
  const detail =
    kind === 'window'
      ? `${size} · ${source.exe || source.class || 'application'}${source.minimized ? ' · minimized' : ''}`
      : kind === 'camera'
        ? `${size}${source.default ? ' · OS default' : ''}${source.readable === false ? ' · not readable' : ''}`
        : `${size} · ${source.device}`
  const shot = preview && preview.data && preview.data.ok ? preview.data.data_url : null
  const shotNote = shot && preview.data.waiting ? preview.data.waiting : 'live preview'
  const failed =
    preview && !shot && (preview.isError || (preview.data && preview.data.ok === false))
      ? String(
          (preview.error && preview.error.message) || (preview.data && preview.data.error) || 'no preview'
        )
      : null
  return jsxs(DropdownMenuItem, {
    onSelect: () => onPick(source),
    children: [
      jsxs('span', {
        className: 'flex min-w-0 flex-1 flex-col',
        children: [
          jsxs('span', {
            className: 'flex min-w-0 items-center gap-1 font-medium',
            children: [
              // Inline truncation: the app's compiled ``truncate`` class also carries a
              // ``flex: 1`` rule, which a row's label/detail column must not inherit.
              jsx('span', {
                style: { overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' },
                children: source.label
              }),
              source.primary
                ? jsx('span', { className: 'text-(--ui-text-tertiary)', children: '· primary' })
                : null,
              (kind === 'window' || kind === 'camera') && source.badge
                ? jsx('span', { className: 'text-(--ui-text-tertiary)', children: `· ${source.badge}` })
                : null
            ]
          }),
          jsx('span', {
            className: 'text-(--ui-text-quaternary)',
            style: { overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' },
            children: detail
          })
        ]
      }),
      shot
        ? jsx('img', {
            src: shot,
            alt: preview.data.waiting ? 'last frame (minimized)' : 'live preview',
            title: shotNote,
            className: 'shrink-0 rounded border border-(--ui-stroke-secondary) object-cover',
            style: { ...THUMB, backgroundColor: 'rgba(0, 0, 0, 0.2)' }
          })
        : preview
          ? jsx('span', {
              title: failed || 'capturing…',
              className: cn(
                'flex shrink-0 items-center justify-center rounded border border-(--ui-stroke-secondary) text-[10px] text-(--ui-text-quaternary)',
                failed ? '' : 'animate-pulse'
              ),
              style: THUMB,
              children: failed ? 'no frame' : ''
            })
          : null,
      // Visibility anchor for useNearViewport: a 1×1 invisible span (the host's SDK
      // DropdownMenuItem does not guarantee a forwarded ref). Appended last so the label
      // column stays the first child.
      jsx('span', {
        ref: rowRef,
        'aria-hidden': true,
        style: { width: 1, height: 1, flex: '0 0 1px', pointerEvents: 'none' }
      })
    ]
  })
}

// One kind of source inside the flat picker list: a small header, its rows, and an
// optional empty-state / footnote.
function SourceSection({ title, sources, chosen, onSelect, ctx, empty, foot }) {
  const list = sources || []
  return jsxs('div', {
    className: 'flex flex-col gap-1.5',
    children: [
      jsx('div', {
        className: 'text-[11px] font-semibold uppercase tracking-wide text-(--ui-text-tertiary)',
        children: title
      }),
      list.map(source =>
        jsx(
          PreviewRow,
          { source, selected: chosen && chosen.id === source.id, onSelect, ctx },
          source.id
        )
      ),
      empty
        ? jsx('div', { className: 'flex items-center gap-2 text-xs text-(--ui-text-quaternary)', children: empty })
        : null,
      foot || null
    ]
  })
}

// The sidebar tab's visible label (the host calls tabTitle() for it; tabTitleText() is the
// accessible name and the zone-menu hide row). Two-tone: the second word carries the accent,
// so the tab reads as the plugin at a glance without shouting.
function PaneTabTitle() {
  return jsxs('span', {
    className: 'hermes-pv-tab-title',
    children: [
      jsx('span', { children: 'Peripheral' }),
      jsx('span', { className: 'hermes-pv-tab-accent', children: 'Vision' })
    ]
  })
}

// ---------------------------------------------------------------------------
// Snapshots — two always-visible tools in the composer's leading lane (directly right of
// its "+" button), no longer hidden behind a Blink-rate pick. One lists cameras, the other
// displays + application windows; picking a source opens a live-view overlay whose drag
// selection becomes the still, staged into the message input.
// ---------------------------------------------------------------------------

const clamp01 = value => Math.max(0, Math.min(1, value))
const pctOf = value => `${(value * 100).toFixed(3)}%`

// Hand the cropped PNG to the chat input. The app routes an unfocused paste landing
// on non-editable chrome into the active composer (attaching image blobs and focusing
// it) — the "paste-to-focus" twin of type-to-focus — so a synthetic paste event
// carrying the file rides exactly the user's ⌘V path. That is the whole attach:
// no desktop API, no clipboard takeover. `defaultPrevented` on the event is the
// app's own receipt that it routed; false means a surface blocked it (a dialog still
// animating out, the terminal pane, a full-page view) and the caller says so instead
// of pretending.
function dispatchPasteToComposer(pngBase64, name) {
  const bin = atob(pngBase64)
  const bytes = new Uint8Array(bin.length)
  for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i)
  const dataTransfer = new DataTransfer()
  dataTransfer.items.add(new File([bytes], name, { type: 'image/png' }))
  let event
  try {
    event = new ClipboardEvent('paste', { bubbles: true, cancelable: true, clipboardData: dataTransfer })
  } catch (err) {
    event = new ClipboardEvent('paste', { bubbles: true, cancelable: true })
  }
  if (!event.clipboardData) {
    try {
      Object.defineProperty(event, 'clipboardData', { value: dataTransfer })
    } catch (err) {
      /* the app's clipboardData guard will refuse it; the caller tells the truth */
    }
  }
  window.dispatchEvent(event)
  return event.defaultPrevented === true
}

function SnapMenu({ ctx, sources, kind, disabled, onPick }) {
  const data = (sources && sources.data) || {}
  const camera = kind === 'cameras'
  const cameras = camera ? data.cameras || [] : []
  const monitors = camera ? [] : data.monitors || []
  const windows = camera ? [] : data.windows || []
  // The list is fetched when a menu opens (the tools are always mounted), so a just-opened
  // menu has no payload yet — say it is asking rather than "nothing was found".
  const loading = !sources || !sources.data
  const empty = loading
    ? 'asking the backend…'
    : camera
      ? data.cameras_probing
        ? 'scanning for cameras…'
        : 'No camera was detected.'
      : 'No display or window was found.'
  const rows = []
  const header = text =>
    rows.push(
      jsx(
        'div',
        {
          className:
            'px-2 pt-1.5 pb-0.5 text-[10px] font-semibold uppercase tracking-wide text-(--ui-text-tertiary)',
          children: text
        },
        `pv-snap-${text}`
      )
    )
  const item = source => rows.push(jsx(SnapMenuItem, { source, ctx, onPick }, source.id))
  if (camera) {
    header('Cameras')
    cameras.forEach(item)
  } else {
    if (monitors.length) {
      header('Displays')
      monitors.forEach(item)
    }
    if (windows.length) {
      header('Application windows')
      windows.forEach(item)
    }
  }
  if (!cameras.length && !monitors.length && !windows.length) {
    rows.push(jsx(DropdownMenuItem, { disabled: true, children: empty }, 'pv-snap-empty'))
  }
  return jsx(DropdownMenu, {
    onOpenChange: open => {
      if (open && sources?.refetch) sources.refetch()
    },
    children: [
      jsx(Tip, {
        label: camera
          ? 'Snapshot from a camera — pick one, then drag a crop'
          : 'Drag-and-crop a screenshot — pick a display or window first',
        children: jsx(DropdownMenuTrigger, {
          asChild: true,
          children: jsx(Button, {
            size: 'icon',
            variant: 'ghost',
            disabled,
            className: cn(GHOST_ICON_BTN, 'hermes-pv-snap-button'),
            // The app's leading-action row nudges its buttons left (-0.125rem); neutralise it
            // so both snapshot buttons take the row's own gap — evenly spaced after "+".
            style: { marginInlineStart: 0 },
            'aria-label': camera ? 'snapshot from a camera' : 'crop a screen area',
            children: jsx(Codicon, { name: camera ? 'device-camera' : 'screen-cut', size: '1rem' })
          })
        })
      }),
      jsx(DropdownMenuContent, {
        align: 'start',
        className: 'max-h-80 w-72 overflow-y-auto',
        children: [
          ...rows,
          jsx(DropdownMenuSeparator, {}, 'pv-snap-separator'),
          jsx(
            DropdownMenuItem,
            {
              onSelect: () => ctx.rest('/sources?refresh=1').then(() => sources.refetch()),
              children: 'Refresh the list'
            },
            'pv-snap-refresh'
          )
        ]
      })
    ]
  })
}

// One option card in the Model capture-scope popup (Any Source / Chosen Source). Plain
// <button> with role=radio plus plugin-stylesheet classes so the look is ours.
function ScopeOption({ value, label, detail, icon, selected, onPick }) {
  return jsxs('button', {
    type: 'button',
    role: 'radio',
    'aria-checked': selected,
    className: `hermes-pv-scope-opt${selected ? ' is-on' : ''}`,
    onClick: () => onPick(value),
    children: [
      jsx('span', {
        className: 'hermes-pv-scope-opt-icon',
        'aria-hidden': true,
        children: jsx(Codicon, { name: icon, size: '1rem' })
      }),
      jsxs('span', {
        className: 'hermes-pv-scope-opt-text',
        children: [
          jsx('span', { className: 'hermes-pv-scope-opt-label', children: label }),
          jsx('span', { className: 'hermes-pv-scope-opt-detail', children: detail })
        ]
      }),
      selected
        ? jsx('span', {
            className: 'hermes-pv-scope-opt-check',
            'aria-hidden': true,
            children: jsx(Codicon, { name: 'check', size: '0.75rem' })
          })
        : null
    ]
  })
}

// The composer's snapshot tools: two ghost icon buttons styled exactly like the app's "+"
// button they sit beside, plus the crop overlay they open. Registered once in
// `composer.leading`, so every composer shows them whatever its Blink-rate setting. Each
// composer gets its own SnapshotTools instance; the SNAP_SESSION atom names the instance
// that opened the overlay (`host`) and only that one renders the dialog.
let SNAP_HOST_SEQ = 0

function SnapshotTools({ ctx }) {
  // Stable per-mount identity for overlay ownership (lazy state initialiser).
  const [hostId] = useState(() => {
    SNAP_HOST_SEQ += 1
    return SNAP_HOST_SEQ
  })
  const snap = useValue(SNAP_SESSION)
  const ownsSnap = Boolean(snap && snap.host === hostId)
  // When the sidebar pane is hidden, the capture control pill is useless: with no pane
  // open the model has no PV source scope to gate, so hide it to keep the lane clean.
  const paneLive = useValue(PANE_LIVE)
  const showCapturePill = paneLive
  const [snapSel, setSnapSel] = useState(null)
  const [snapBusy, setSnapBusy] = useState(false)
  const [snapError, setSnapError] = useState('')
  const snapBoxRef = useRef(null)
  const snapDragRef = useRef(null)
  // Monotonic id per /snap/start open: only the newest open may clear snapBusy, and a cancel
  // during the opening moment is visible to the late answer (see openSnap / stopSnap).
  const openSeqRef = useRef(0)

  // The source list the two menus pick from: the same query key the pane's picker reads, so
  // React Query serves both from one cache. enabled: false keeps camera enumeration out of
  // app boot — SnapMenu refetches through this query when a menu opens.
  const sourceQuery = useQuery({
    queryKey: [ID, 'sources', false],
    queryFn: () => ctx.rest('/sources'),
    enabled: false,
    refetchInterval: false
  })
  const cameraView = visibleCameras(sourceQuery.data, false)
  const sources = {
    ...sourceQuery,
    data: sourceQuery.data
      ? { ...sourceQuery.data, cameras: cameraView.cameras, cameras_hidden: cameraView.hidden }
      : sourceQuery.data
  }
  // Only a backend that advertises `snap` can serve the snapshot routes. Same query key as
  // the pane/chip status poll — a second observer on one poll, not another call.
  const status = useQuery({
    queryKey: [ID, 'status'],
    queryFn: () => ctx.rest('/status'),
    refetchInterval: 2500
  })
  const snapSupported = Boolean((status.data || {}).snap)
  // Capture control: who holds the snapshot ability — the user or the model. The backend
  // persists the choice (POST /model_snapshots) and /status is the authority; the pick below
  // is only optimistic while the POST is in flight, then the status refetch shows the saved
  // value. Default: User (the model gets nothing until the user picks Model).
  const queryClient = useQueryClient()
  const [handoffPick, setHandoffPick] = useState(null)
  // The scope popup that opens when the user clicks Model: a two-option toggle (Any Source /
  // Chosen Source) written alongside enabled=true. This is the capture gate's dialog — it is
  // the deliberate confirmation step instead of an accidental one-click hand-over, and the
  // saved scope is enforced by the agent half's tool.
  const [scopeOpen, setScopeOpen] = useState(false)
  const [scopePick, setScopePick] = useState(null)
  const snapshotsState = (status.data || {}).model_snapshots
  const modelSnapshotsOn =
    handoffPick !== null ? handoffPick : Boolean(snapshotsState && snapshotsState.enabled)
  const modelScope = snapshotsState && snapshotsState.scope === 'chosen' ? 'chosen' : 'any'
  const scopeChoice = scopePick || modelScope
  const changeHandoff = useCallback(
    async (next, nextScope) => {
      if (handoffPick !== null) {
        return
      }
      if (next === modelSnapshotsOn && (next === false || nextScope === modelScope)) {
        return
      }
      haptic('tap')
      setHandoffPick(next)
      try {
        const body = next ? { enabled: true, scope: nextScope || modelScope } : { enabled: false }
        const result = await ctx.rest('/model_snapshots', { method: 'POST', body })
        if (result && result.ok === false) {
          host.notify({
            kind: 'warning',
            message: `Peripheral Vision — ${result.error || 'could not change capture control'}`
          })
          return
        }
        await queryClient.invalidateQueries({ queryKey: [ID, 'status'] })
      } catch (err) {
        host.notify({ kind: 'warning', message: `Peripheral Vision — ${String((err && err.message) || err)}` })
      } finally {
        setHandoffPick(null)
      }
    },
    [ctx, queryClient, handoffPick, modelSnapshotsOn, modelScope]
  )
  // User revokes immediately (and does nothing if already User). Model opens the scope
  // popup — also when Model is already active, so its scope can be changed.
  const pickUser = useCallback(() => {
    if (handoffPick !== null || !modelSnapshotsOn) return
    changeHandoff(false)
  }, [changeHandoff, handoffPick, modelSnapshotsOn])
  const pickModel = useCallback(() => {
    if (handoffPick !== null) return
    haptic('tap')
    setScopePick(modelScope)
    setScopeOpen(true)
  }, [handoffPick, modelScope])
  const cancelScope = useCallback(() => {
    setScopeOpen(false)
    setScopePick(null)
  }, [])
  const confirmScope = useCallback(() => {
    if (handoffPick !== null) return
    const nextScope = scopePick || modelScope
    setScopeOpen(false)
    setScopePick(null)
    changeHandoff(true, nextScope)
  }, [changeHandoff, handoffPick, modelScope, scopePick])

  // The content gate for an overlay opened here: the overlay's source is published before
  // /snap/start, and while the overlay is up the 10s heartbeat keeps it fresh IF the pane is
  // not mounted (a live pane tracks SNAP_SESSION in its own selectionId and beats for it).
  // Closing the overlay restores the pane's selection through that same effect, or closes the
  // gate here when there is no pane holding it.
  const pushSelection = useCallback(
    async id => {
      try {
        await ctx.rest('/select', { method: 'POST', body: { source_id: id } })
      } catch (err) {
        // Missed publish → the next 10s beat retries; a dead UI expires via the TTL.
      }
    },
    [ctx]
  )
  useEffect(() => {
    const beat = setInterval(() => {
      const cur = SNAP_SESSION.get()
      if (cur && cur.host === hostId && !PANE_LIVE.get()) {
        pushSelection((cur.source && cur.source.id) || '')
      }
    }, 10000)
    return () => {
      clearInterval(beat)
      const cur = SNAP_SESSION.get()
      if (cur && cur.host === hostId && !PANE_LIVE.get()) pushSelection('')
    }
  }, [hostId, pushSelection])

  // The crop overlay's live feed. Only a session can be polled; while the overlay is still
  // opening (the atom is up, /snap/start has not answered) there is nothing to ask for yet.
  // The start route's first frame is seeded into this query's cache by openSnap, so the
  // first image is on screen immediately and no duplicate first /snap/frame fetch fires.
  const feedSession = snap && snap.session_id ? snap.session_id : ''
  const snapFrame = useQuery({
    queryKey: [ID, 'snapframe', feedSession || 'opening'],
    queryFn: () => ctx.rest(`/snap/frame?session_id=${encodeURIComponent(feedSession)}`),
    enabled: Boolean(feedSession),
    staleTime: 800,
    refetchInterval: feedSession ? 500 : false
  })
  const frameData = snapFrame.data || {}
  const frameUrl = frameData.ok && frameData.data_url ? frameData.data_url : null
  const frameNote = frameData.ok ? frameData.waiting || null : frameData.error || null
  // A display/window session is a still — one full-resolution capture, cropped exactly as
  // shown; only a camera is a live feed.
  const snapStill = Boolean(snap) && snap.kind !== 'camera'

  // Open the overlay FIRST, then let /snap/start do the slow part (waking a webcam takes a
  // second or so) while the dialog is already on screen with its opening placeholder. The
  // first frame the start route returns becomes the feed's first image through the seed.
  // `mine` is the overlay instance this open owns: a cancel or a newer pick replaces the
  // atom, and a late answer then closes the session it made instead of resurrecting the UI.
  const openSnap = useCallback(
    async source => {
      haptic('tap')
      const seq = openSeqRef.current + 1
      openSeqRef.current = seq
      const mine = {
        session_id: '',
        label: source.label,
        kind: source.kind || '',
        source,
        host: hostId
      }
      SNAP_SESSION.set(mine)
      setSnapError('')
      setSnapSel(null)
      setSnapBusy(true)
      // The overlay's source becomes the gate's selection before /snap/start checks it
      // (the pane's selectionId effect only runs after the atom set above, i.e. too late for
      // this call).
      await pushSelection(source.id)
      try {
        const result = await ctx.rest('/snap/start', { method: 'POST', body: { source_id: source.id } })
        const stillMine = SNAP_SESSION.get() === mine
        if (result && result.ok !== false) {
          if (!stillMine) {
            // Closed (or replaced) while the device opened: close the session just made.
            ctx.rest('/snap/stop', { method: 'POST', body: { session_id: result.session_id } }).catch(() => {})
            return
          }
          if (result.frame && result.frame.ok) {
            queryClient.setQueryData([ID, 'snapframe', result.session_id], result.frame)
          }
          SNAP_SESSION.set({
            session_id: result.session_id,
            label: (result.source && result.source.label) || source.label,
            kind: (result.source && result.source.kind) || source.kind || '',
            source,
            host: hostId
          })
          return
        }
        const why = (result && result.error) || 'could not open the snapshot'
        if (!stillMine) return
        SNAP_SESSION.set(null)
        if (!PANE_LIVE.get()) pushSelection('')
        setSnapError(why)
        host.notify({ kind: 'warning', message: `Peripheral Vision — ${why}` })
      } catch (err) {
        const why = String((err && err.message) || err)
        if (SNAP_SESSION.get() === mine) {
          SNAP_SESSION.set(null)
          if (!PANE_LIVE.get()) pushSelection('')
        }
        setSnapError(why)
        host.notify({ kind: 'warning', message: `Peripheral Vision — ${why}` })
      } finally {
        if (openSeqRef.current === seq) setSnapBusy(false)
      }
    },
    [ctx, hostId, pushSelection, queryClient]
  )

  const stopSnap = useCallback(() => {
    // A close during the opening moment: bump the sequence so the late start answer knows it
    // was cancelled (and closes the session it made).
    openSeqRef.current += 1
    const held = snap
    SNAP_SESSION.set(null)
    setSnapSel(null)
    setSnapError('')
    setSnapBusy(false)
    if (!PANE_LIVE.get()) pushSelection('')
    if (held && held.session_id) {
      // Let the backend close the session (and its camera) — nothing waits for it.
      ctx.rest('/snap/stop', { method: 'POST', body: { session_id: held.session_id } }).catch(() => {})
    }
  }, [ctx, pushSelection, snap])

  const doSnap = useCallback(async () => {
    if (!snap || snapBusy) {
      return
    }
    setSnapBusy(true)
    setSnapError('')
    try {
      const rect = snapSel && snapSel.w >= 0.005 && snapSel.h >= 0.005 ? snapSel : null
      const result = await ctx.rest('/snap', { method: 'POST', body: { session_id: snap.session_id, rect } })
      if (!result || result.ok === false) {
        setSnapError((result && result.error) || 'the snapshot failed')
        return
      }
      const held = snap
      // Close the overlay FIRST: open dialogs block the app's paste router, so the
      // hand-off waits for it to be gone (Radix exit animations included — hence a
      // few attempts). `defaultPrevented` is the app's own receipt that it routed.
      SNAP_SESSION.set(null)
      setSnapSel(null)
      if (!PANE_LIVE.get()) pushSelection('')
      ctx.rest('/snap/stop', { method: 'POST', body: { session_id: held.session_id } }).catch(() => {})
      let routed = false
      for (let attempt = 0; attempt < 6 && !routed; attempt += 1) {
        await new Promise(resolve => setTimeout(resolve, attempt === 0 ? 60 : 140))
        routed = dispatchPasteToComposer(result.png_b64, result.name || 'snapshot.png')
      }
      haptic('tap')
      if (routed) {
        host.notify({ kind: 'info', message: 'Peripheral Vision → snapshot added to the message input' })
      } else {
        host.notify({
          kind: 'warning',
          message: `Peripheral Vision — the input did not take it; the snapshot is saved at ${result.path}`
        })
      }
    } catch (err) {
      setSnapError(String((err && err.message) || err))
    } finally {
      setSnapBusy(false)
    }
  }, [ctx, pushSelection, snap, snapBusy, snapSel])

  const onSnapPointerDown = useCallback(event => {
    if (event.button !== 0) {
      return
    }
    const box = snapBoxRef.current
    if (!box) {
      return
    }
    const rect = box.getBoundingClientRect()
    if (!rect.width || !rect.height) {
      return
    }
    snapDragRef.current = {
      x: clamp01((event.clientX - rect.left) / rect.width),
      y: clamp01((event.clientY - rect.top) / rect.height)
    }
    setSnapSel(null)
    try {
      event.currentTarget.setPointerCapture(event.pointerId)
    } catch (err) {
      /* pointer capture is a nicety: dragging still works without it */
    }
  }, [])

  const onSnapPointerMove = useCallback(event => {
    const start = snapDragRef.current
    const box = snapBoxRef.current
    if (!start || !box) {
      return
    }
    const rect = box.getBoundingClientRect()
    if (!rect.width || !rect.height) {
      return
    }
    const x = clamp01((event.clientX - rect.left) / rect.width)
    const y = clamp01((event.clientY - rect.top) / rect.height)
    setSnapSel({
      x: Math.min(start.x, x),
      y: Math.min(start.y, y),
      w: Math.abs(x - start.x),
      h: Math.abs(y - start.y)
    })
  }, [])

  const onSnapPointerUp = useCallback(() => {
    snapDragRef.current = null
  }, [])

  return jsxs('span', {
    className: 'hermes-pv-snap-tools',
    children: [
      jsx(SnapMenu, {
        ctx,
        sources,
        kind: 'cameras',
        disabled: !snapSupported || snapBusy,
        onPick: openSnap
      }),
      jsx(SnapMenu, {
        ctx,
        sources,
        kind: 'screens',
        disabled: !snapSupported || snapBusy,
        onPick: openSnap
      }),
      // Capture control — who may capture: User (the default — only your buttons) or Model
      // (the snapshot tool is handed to the model). ONE obround capsule holds the stacked
      // "Capture / Control" label and, to its right, the User / Model selector with the
      // icons that say who (account / copilot). The options are plain <button> elements, not
      // the app's Button: the composer lane paints EVERY <button> inside it with
      // high-specificity color/margin/radius rules, so a bare button plus our own important
      // rules is what keeps the capsule's geometry ours.
      showCapturePill
        ? jsxs('span', {
            className: 'hermes-pv-capture-switch',
            role: 'group',
            'aria-label': 'capture control — who may capture: user or model',
            children: [
          // Stacked "Capture" over "Control", inside the same capsule as the selector.
          jsxs('span', {
            className: 'hermes-pv-capture-label',
            children: [
              jsx('span', { children: 'Capture' }),
              jsx('span', { children: 'Control' })
            ]
          }),
          jsx(
            Tip,
            {
              label: modelSnapshotsOn
                ? 'Capture control: User — only your buttons can take snapshots (click to take the ability back from the model).'
                : 'Capture control: User — only your buttons can take snapshots; the model is refused until you pick Model and choose its source scope.',
              children: jsx('button', {
                type: 'button',
                'aria-pressed': !modelSnapshotsOn,
                'aria-label': 'capture control: user',
                className: `hermes-pv-capture-opt is-user${modelSnapshotsOn ? '' : ' is-on'}`,
                onClick: pickUser,
                children: [
                  jsx(Codicon, { name: 'account', size: '0.75rem' }),
                  jsx('span', { children: 'User' })
                ]
              })
            },
            'pv-capture-user'
          ),
          jsx(
            Tip,
            {
              label: modelSnapshotsOn
                ? `Capture control: Model (${modelScope === 'chosen' ? 'Chosen Source' : 'Any Source'}) — the snapshot tool is handed to the model, and Rides your turns defaults to on mention, so it only sees a frame when it asks. Click to change the source scope.`
                : 'Capture control: Model — hand the snapshot tool to the model. Rides your turns defaults to on mention, so the model only sees a frame when it asks; clicking Model opens the source-scope popup (Any Source or Chosen Source).',
              children: jsx('button', {
                type: 'button',
                'aria-pressed': modelSnapshotsOn,
                'aria-label': 'capture control: model',
                className: `hermes-pv-capture-opt is-model${modelSnapshotsOn ? ' is-on' : ''}`,
                onClick: pickModel,
                children: [
                  jsx('svg', {
                    viewBox: '0 0 16 16',
                    fill: 'none',
                    stroke: 'currentColor',
                    strokeWidth: 1.35,
                    strokeLinecap: 'round',
                    strokeLinejoin: 'round',
                    'aria-hidden': true,
                    className: 'hermes-pv-model-glyph',
                    children: [
                      jsx('path', { d: 'M1.5 8.7c1.4-2.4 3.7-3.7 6.5-3.7 1.1 0 2.1.2 3 .5' }),
                      jsx('path', { d: 'M14.5 8.7c-.7 1.2-1.7 2.2-2.9 2.9-1.1.6-2.3.9-3.6.9-2.8 0-5.1-1.3-6.5-3.8z' }),
                      jsx('circle', { cx: 8, cy: 8.7, r: 1.9 }),
                      jsx('path', {
                        d: 'M12.2 1.9l.55 1.5 1.5.55-1.5.55-.55 1.5-.55-1.5-1.5-.55 1.5-.55z',
                        fill: 'currentColor',
                        stroke: 'none'
                      })
                    ]
                  }),
                  jsx('span', { children: 'Model' })
                ]
              })
            },
            'pv-capture-model'
          )
        ]
      })
        : null,
      // The Model capture-scope popup: a sleek confirmation dialog with the Any Source /
      // Chosen Source toggle; confirming is the only way the composer hands capture to the
      // model (and clicking Model while it is already active reopens this to change scope).
      scopeOpen
        ? jsx(Dialog, {
            open: true,
            onOpenChange: open => {
              if (!open) cancelScope()
            },
            children: jsx(DialogContent, {
              className: 'hermes-pv-scope-dialog',
              children: jsxs('div', {
                className: 'hermes-pv-scope-body',
                children: [
                  jsxs(DialogHeader, {
                    children: [
                      jsx(DialogTitle, {
                        children: modelSnapshotsOn ? 'Model capture scope' : 'Hand capture to the model?'
                      }),
                      jsx(DialogDescription, {
                        children:
                          'Rides your turns stays on mention by default — the model only gets a frame when it asks for one, never an automatic stream. Choose what the model may reach:'
                      })
                    ]
                  }),
                  jsxs('div', {
                    className: 'hermes-pv-scope-options',
                    role: 'radiogroup',
                    'aria-label': 'model source scope',
                    children: [
                      jsx(ScopeOption, {
                        value: 'any',
                        label: 'Any Source',
                        detail: 'The model may list and snapshot any display, window or camera — not just the watched one.',
                        icon: 'globe',
                        selected: scopeChoice === 'any',
                        onPick: setScopePick
                      }),
                      jsx(ScopeOption, {
                        value: 'chosen',
                        label: 'Chosen Source',
                        detail: 'The model may only snapshot the source currently chosen in the sidebar (a running watch is required).',
                        icon: 'eye',
                        selected: scopeChoice === 'chosen',
                        onPick: setScopePick
                      })
                    ]
                  }),
                  jsx(DialogFooter, {
                    children: jsxs('div', {
                      className: 'hermes-pv-scope-actions',
                      children: [
                        jsx(Button, {
                          variant: 'ghost',
                          disabled: handoffPick !== null,
                          onClick: cancelScope,
                          children: 'Cancel'
                        }),
                        jsx(Button, {
                          disabled: handoffPick !== null,
                          onClick: confirmScope,
                          children: modelSnapshotsOn ? 'Save scope' : 'Hand over to model'
                        })
                      ]
                    })
                  })
                ]
              })
            })
          })
        : null,
      // The live snapshot overlay: a feed of the chosen source with a drag-to-crop
      // selection. Snap closes it first, then hands the PNG to the chat input.
      ownsSnap
        ? jsx(Dialog, {
            open: true,
            onOpenChange: open => {
              if (!open) {
                stopSnap()
              }
            },
            children: jsx(DialogContent, {
              className: 'max-w-3xl',
              style: snap.kind === 'monitor' ? { maxWidth: 'min(96vw, 1500px)' } : undefined,
              children: jsxs('div', {
                className: 'flex flex-col gap-3',
                children: [
                  jsxs(DialogHeader, {
                    children: [
                      jsx(DialogTitle, { children: `Snapshot — ${snap.label}` }),
                      jsx(DialogDescription, {
                        children: snapStill
                          ? snap.kind === 'monitor'
                            ? 'Full screen, at full resolution — the whole display. Drag over the image to choose an area; the crop goes to the message input when you snap, and without a selection the whole frame does.'
                            : 'Full-resolution capture of the window. Drag over the image to choose an area; the crop goes to the message input when you snap, and without a selection the whole frame does.'
                          : 'Live view. Drag over the image to choose an area — the crop goes to the message input when you snap; without a selection the whole frame does.'
                      })
                    ]
                  }),
                  jsxs('div', {
                    ref: snapBoxRef,
                    className:
                      'relative select-none overflow-hidden rounded-md border border-(--ui-stroke-secondary)',
                    style: snapStill
                      ? {
                          touchAction: 'none',
                          cursor: 'crosshair',
                          width: 'fit-content',
                          margin: '0 auto',
                          backgroundColor: 'rgba(0, 0, 0, 0.2)'
                        }
                      : { touchAction: 'none', cursor: 'crosshair', backgroundColor: 'rgba(0, 0, 0, 0.2)' },
                    onPointerDown: onSnapPointerDown,
                    onPointerMove: onSnapPointerMove,
                    onPointerUp: onSnapPointerUp,
                    children: [
                      frameUrl
                        ? jsx('img', {
                            src: frameUrl,
                            alt: snapStill ? 'snapshot view' : 'live snapshot view',
                            draggable: false,
                            className: snapStill ? 'block select-none' : 'block w-full select-none',
                            style: snapStill ? { maxWidth: '100%', maxHeight: '72vh' } : undefined
                          })
                        : jsx('div', {
                            className:
                              'flex h-44 items-center justify-center px-4 text-center text-xs text-(--ui-text-quaternary)',
                            children:
                              frameNote ||
                              (!snap.session_id
                                ? snap.kind === 'camera'
                                  ? 'opening the camera…'
                                  : 'capturing the frame…'
                                : 'waiting for a frame…')
                          }),
                      snapSel
                        ? jsx('div', {
                            className: 'pointer-events-none absolute border-2 border-(--ui-accent)',
                            style: {
                              left: pctOf(snapSel.x),
                              top: pctOf(snapSel.y),
                              width: pctOf(snapSel.w),
                              height: pctOf(snapSel.h)
                            }
                          })
                        : null
                    ]
                  }),
                  frameUrl && frameNote
                    ? jsx('div', { className: 'text-xs text-(--ui-text-quaternary)', children: frameNote })
                    : null,
                  snapError
                    ? jsx('div', { className: 'text-xs text-(--ui-danger)', children: snapError })
                    : null,
                  jsx(DialogFooter, {
                    children: jsxs('div', {
                      className: 'flex items-center gap-2',
                      children: [
                        jsx(Button, { variant: 'ghost', onClick: stopSnap, children: 'Cancel' }),
                        snapStill
                          ? jsx(Button, {
                              variant: 'ghost',
                              disabled: snapBusy,
                              onClick: () => snap.source && openSnap(snap.source),
                              children: 'Retake'
                            })
                          : null,
                        jsx(Button, {
                          disabled: snapBusy,
                          onClick: doSnap,
                          children:
                            snapSel && snapSel.w >= 0.005 && snapSel.h >= 0.005
                              ? 'Snap selection'
                              : 'Snap whole frame'
                        })
                      ]
                    })
                  })
                ]
              })
            })
          })
        : null
    ]
  })
}

// Which source the pane's content gate holds, and therefore whether it reads as on.
//
// The overlay's own source wins while a snapshot is open, then the pane's pick. A pane that was
// REMOUNTED (a layout swap, a reload, a zone that parks its panes) has no pick left in React
// state — and a running watch must not then look switched off, so its own source keeps the gate
// open. Only a running watch qualifies: a stopped one keeps `source` in /status as its last
// target, and holding the gate open on that stale pick would unlock screen content for a watch
// that is over.
function gateSelectionId(snapSourceId, chosenId, running, watchSourceId) {
  if (snapSourceId) return snapSourceId
  if (chosenId) return chosenId
  return running && watchSourceId ? watchSourceId : ''
}

// How often the pane re-reads the watched image. It mirrors the Blink-rate setting rather than a
// fixed clock: a hard-coded interval meant a 5s pick still refreshed on its own 6s rhythm. A
// non-positive value never polls (guards an old saved 0 from the manual era).
function previewRefetchMs(running, intervalMs) {
  if (!running) return false
  const ms = Number(intervalMs)
  if (!Number.isFinite(ms) || ms <= 0) return false
  return Math.max(1000, ms)
}

function PeripheralVisionPane({ ctx }) {
  const queryClient = useQueryClient()
  const [pickerOpen, setPickerOpen] = useState(false)
  const [showVirtual, setShowVirtual] = useState(false)
  const [chosen, setChosen] = useState(null)
  // The Blink-rate pick: optimistic while its POST is in flight; '' until then. intervalDraft
  // holds what the user is typing (null = show the formatted value the backend/optimistic
  // state says); committed on Enter or blur.
  const [intervalPick, setIntervalPick] = useState('')
  const [intervalDraft, setIntervalDraft] = useState(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  // The inject-mode pick: optimistic while the POST is in flight, then /status is the
  // authority (the same value the agent half's hook reads on the next turn).
  const [injectPick, setInjectPick] = useState('')
  // A posted video link: the pane embeds it (YouTube iframe with native controls) in the
  // preview area and the watch grabs the iframe's screen rect — the video plays INSIDE Hermes,
  // visible by construction, so it always paints live frames (no minimize, no occlusion).
  const [linkDraft, setLinkDraft] = useState('')
  const [linkUrl, setLinkUrl] = useState('')
  // True from the moment a link is posted until the watch is actually running: the iframe
  // mounts at once so its rect can be measured BEFORE /start — the watch must only ever get
  // the player's own rect, never a guessed one (the page body = the rest of the Hermes window).
  const [linkStarting, setLinkStarting] = useState(false)
  // Bumped to force a remount of the YouTube player webview ("Back to video", recovery from
  // a crashed guest) — a webview reads `src` at attach time, so navigation is done by
  // remounting, not by changing the attribute.
  const [linkPlayerNonce, setLinkPlayerNonce] = useState(0)
  // True while the YouTube webview is showing Google's sign-in page instead of the player.
  const [linkSignIn, setLinkSignIn] = useState(false)
  const linkFrameRef = useRef(null)
  // The player URL to bring back when a window hidden by minimize becomes visible again.
  const linkResumeRef = useRef('')
  // The hidden native file picker behind the "Attach" button; its selection becomes a blob:
  // object URL that plays in the pane's own <video> (the isDirectMedia path), so no URL parse.
  const fileInputRef = useRef(null)
  // The last blob: URL created by attachFile — revoked on the next pick or unmount.
  const blobUrlRef = useRef('')
  // The watch trigger: plain-language condition plus state. Edge-triggered — fires once when
  // the condition goes false→true, stays silent while true, rearms when it goes false.
  const [triggerDraft, setTriggerDraft] = useState(null)
  const [triggerArm, setTriggerArm] = useState('')
  // The snapshot overlay's session, opened from the composer's snapshot tools — its source is
  // what the content gate holds while the overlay is up (see gateSelectionId).
  const snap = useValue(SNAP_SESSION)

  // ── the content gate ───────────────────────────────────────────────────────
  // Screen content may only flow while THIS pane holds a selected source. Every pick
  // publishes over POST /select; while the pane stays open we re-publish every 10s, and
  // closing the pane publishes "" so the backend's 45s TTL is never what waits. The
  // backend refuses /preview, /start and /snap/* (and blanks the descriptions in /status)
  // until this lands — a dashboard caller with a valid token would otherwise be a silent
  // second viewer of the screen, watching frames the pane never asked for.
  // The overlay's own source wins while a snapshot is open; otherwise the watch's pick. Computed
  // BELOW, where the status query's `running` and the watched source are in scope — see
  // gateSelectionId() for why a running watch keeps the gate open without a pane-local pick.
  const selectionRef = useRef('')
  const pushSelection = useCallback(
    async id => {
      selectionRef.current = id
      try {
        await ctx.rest('/select', { method: 'POST', body: { source_id: id } })
      } catch (err) {
        // Missed publish → the next 10s beat retries; a dead pane expires via the TTL.
      }
    },
    [ctx]
  )
  const choose = useCallback(
    source => {
      // Publish FIRST so the row previews' very first fetch can't beat the gate open.
      pushSelection(source.id)
      setChosen(source)
    },
    [pushSelection]
  )

  const status = useQuery({
    queryKey: [ID, 'status'],
    queryFn: () => ctx.rest('/status'),
    refetchInterval: 2500
  })
  const sourceQuery = useQuery({
    queryKey: [ID, 'sources', showVirtual],
    queryFn: () => ctx.rest(`/sources${showVirtual ? '?show_virtual=1' : ''}`),
    enabled: true,
    refetchInterval: pickerOpen ? 5000 : false
  })
  // What the pane renders: the same query with the camera rows filtered and the hidden count
  // pinned, so every consumer (picker, snap menu, empty state) sees one honest list.
  const cameraView = visibleCameras(sourceQuery.data, showVirtual)
  const sources = {
    ...sourceQuery,
    data: sourceQuery.data
      ? { ...sourceQuery.data, cameras: cameraView.cameras, cameras_hidden: cameraView.hidden }
      : sourceQuery.data
  }
  const data = status.data || {}
  const running = Boolean(data.running)
  // When fresh readings ride turns. Absent on a backend that predates POST /inject_mode —
  // the row below then does not render (nothing to pick against, no dead control).
  const injectState = data.inject_mode || null
  const injectMode = injectPick || (injectState && injectState.mode) || 'on_mention'
  const injectOrigin = injectPick ? 'pane' : (injectState && injectState.source) || 'default'
  // The blink rate — input draft > pane pick > backend state > the 5-second default.
  const intervalState = data.interval || null
  const intervalMs = intervalPick || (intervalState ? String(intervalState.ms) : '5000')
  const intervalShownMs = intervalPick || (intervalState ? intervalState.ms : BLINK_DEFAULT_MS)
  const intervalText = intervalDraft !== null ? intervalDraft : formatBlink(intervalShownMs)
  // The chat on screen — peripheral vision describes frames with ITS model.
  const focusedSessionId = useValue(host.state.focusedSessionId)
  const activeSessionId = useValue(host.state.activeSessionId)
  const liveSessionId = focusedSessionId || activeSessionId
  // What the watch is pointed at right now — part of the preview's query key, so a source switch
  // fetches the new source's frame instead of showing the previous one from cache.
  const watchedId = (data.source && data.source.id) || ''
  // ── the content gate, published ─────────────────────────────────────────────
  // A running watch keeps the gate open on its OWN source even when this pane instance holds no
  // pick (see gateSelectionId). Closing the pane still publishes "" — and a watch that is over
  // publishes "" too, since a running watch is the only thing that can hold it open.
  const selectionId = gateSelectionId(
    snap && snap.source && snap.source.id,
    chosen && chosen.id,
    running,
    watchedId
  )
  useEffect(() => {
    pushSelection(selectionId)
  }, [selectionId, pushSelection])
  useEffect(() => {
    PANE_LIVE.set(true)
    const beat = setInterval(() => pushSelection(selectionRef.current), 10000)
    return () => {
      PANE_LIVE.set(false)
      clearInterval(beat)
      pushSelection('') // pane unmounted → close the gate now, not in 45s
    }
  }, [pushSelection])
  const gateOpen = selectionId !== ''
  const preview = useQuery({
    // Keyed on WHAT is watched: switching source must fetch immediately, not reuse the frame
    // cached under a source-agnostic key.
    queryKey: [ID, 'preview', 'watch', watchedId],
    queryFn: () => ctx.rest('/preview'),
    refetchInterval: previewRefetchMs(running, intervalMs),
    // Gate closed → no fetch; the pane's held selection is what may show the screen.
    enabled: running && gateOpen
  })
  // Which model describes frames, and whether that model can even see them.
  const vision = useQuery({
    queryKey: [ID, 'vision'],
    queryFn: () => ctx.rest('/vision'),
    refetchInterval: 5000
  })
  const visionData = vision.data || {}
  const visionRoute = visionData.route || {}
  const needsVisionModel =
    Boolean(visionData.needs_vision_model) || visionRoute.supports_vision === false
  const visionCandidates = visionData.candidates || []

  const refresh = useCallback(async () => {
    await queryClient.invalidateQueries({ queryKey: [ID, 'status'] })
  }, [queryClient])

  const triggerState = data.trigger || null
  const triggerCondition = (triggerState && triggerState.condition) || ''
  const triggerArmed = triggerState ? Boolean(triggerState.armed) : triggerArm
  const triggerFired = triggerState ? Boolean(triggerState.fired) : false
  const changeTrigger = useCallback(
    async value => {
      try {
        const result = await ctx.rest('/trigger', { method: 'POST', body: { condition: value } })
        if (result && result.ok === false) {
          setError(result.error || 'could not set the trigger')
          return
        }
        setTriggerDraft('')
        await queryClient.invalidateQueries({ queryKey: [ID, 'status'] })
      } catch (err) {
        setError(String((err && err.message) || err))
      }
    },
    [ctx, queryClient]
  )
  const armTrigger = useCallback(
    async on => {
      haptic('tap')
      setTriggerArm(on) // optimistic; /status is the authority
      setError('')
      try {
        const result = await ctx.rest('/trigger/arm', { method: 'POST', body: { armed: on } })
        if (result && result.ok === false) {
          setError(result.error || 'could not arm the trigger')
          return
        }
        await queryClient.invalidateQueries({ queryKey: [ID, 'status'] })
      } catch (err) {
        setError(String((err && err.message) || err))
      } finally {
        setTriggerArm('')
      }
    },
    [ctx, queryClient]
  )
  // The pane-local toggle state settles on: pane pick > backend state > off.
  // triggerArm stays an optimistic mirror while its POST is in flight ('' until then).
  const armPick = triggerArm === '' ? triggerArmed : triggerArm
  // The condition input's shown value: null = not edited (show the backend value);
  // '' = user deliberately cleared it (show empty, do NOT fall back to the old text).
  // A non-empty string is the in-progress edit.
  const triggerShown = triggerDraft === null ? triggerCondition : triggerDraft
  const commitTrigger = () => {
    const text = (triggerDraft ?? triggerCondition).trim()
    if (text === triggerCondition) {
      setTriggerDraft(null) // reverted to the backend value
      return
    }
    if (!text) {
      changeTrigger('')
      return
    }
    changeTrigger(text)
  }
  const openPicker = useCallback(() => {
    haptic('tap')
    setChosen(null) // ALWAYS a fresh decision — never reuse the last source
    setError('')
    setPickerOpen(true)
    queryClient.invalidateQueries({ queryKey: [ID, 'sources'] })
  }, [queryClient])

  const start = useCallback(async () => {
    if (!chosen) {
      return
    }
    setBusy(true)
    setError('')
    // Make sure the gate is published before the engine starts capturing for it.
    await pushSelection(chosen.id)
    try {
      // The chat the user is looking at: frames are described by ITS model, not by
      // the profile default in config.yaml.
      const sessionId = liveSessionId || ''
      const result = await ctx.rest('/start', {
        method: 'POST',
        body: { source_id: chosen.id, interval_ms: Number(intervalMs), session_id: sessionId }
      })
      if (result && result.ok === false) {
        setError(result.error || 'could not start')
      } else {
        setPickerOpen(false)
        host.notify({ kind: 'info', message: `Peripheral Vision → ${chosen.label}` })
      }
    } catch (err) {
      setError(String((err && err.message) || err))
    } finally {
      setBusy(false)
      refresh()
    }
  }, [chosen, ctx, intervalMs, liveSessionId, refresh])

  const stop = useCallback(async () => {
    haptic('tap')
    setBusy(true)
    try {
      await ctx.rest('/stop', { method: 'POST', body: {} })
    } catch (err) {
      setError(String((err && err.message) || err))
    } finally {
      setBusy(false)
      refresh()
    }
  }, [ctx, refresh])

  // Converts a pasted video URL into an embeddable player URL. Supports YouTube, Vimeo,
  // Dailymotion, direct media files (.mp4/.webm/.ogg/.mov), and any other http(s) page —
  // those embed as-is. Returns '' only for text that is not a URL at all.
  // YouTube URLs return the direct www.youtube.com/embed URL; wrapping through Hermes's
  // dedicated embed host happens in postLink (async, needs the host origin).
  const toEmbedUrl = useCallback(raw => {
    const text = String(raw || '').trim()
    if (!text) return ''
    let u = null
    try {
      u = new URL(text.startsWith('http') ? text : `https://${text}`)
    } catch {
      return ''
    }
    const host = u.hostname.replace(/^www\./, '')
    // Other hosts keep the authenticated plugin relay behavior.
    const relay = p =>
      `http://127.0.0.1:9119/api/plugins/peripheral-vision/video_embed?url=${encodeURIComponent(p)}`
    // YouTube: watch / youtu.be / shorts / live / existing embed → www.youtube.com/embed
    if (host === 'youtu.be') {
      const id = u.pathname.slice(1).split('/')[0]
      return id ? `https://www.youtube.com/embed/${id}?autoplay=1&playsinline=1&rel=0` : ''
    }
    if (host.endsWith('youtube.com') || host.endsWith('youtube-nocookie.com')) {
      if (u.pathname.startsWith('/embed/')) {
        return `https://www.youtube.com${u.pathname}?autoplay=1&playsinline=1&rel=0`
      }
      const id = u.searchParams.get('v') || u.pathname.split('/').filter(Boolean).pop()
      const isShorts = u.pathname.startsWith('/shorts/') || u.pathname.startsWith('/live/')
      return id && (isShorts || u.searchParams.get('v'))
        ? `https://www.youtube.com/embed/${id}?autoplay=1&playsinline=1&rel=0`
        : ''
    }
    // Vimeo: vimeo.com/123456 → player.vimeo.com/video/123456 → relay
    if (host === 'vimeo.com' || host.endsWith('.vimeo.com')) {
      const id = u.pathname.split('/').filter(Boolean).pop()
      return id && /^\d+$/.test(id) ? relay(`https://player.vimeo.com/video/${id}?autoplay=1`) : u.href
    }
    // Dailymotion: dailymotion.com/video/x123 → embed → relay
    if (host === 'dailymotion.com' || host.endsWith('.dailymotion.com')) {
      const m = u.pathname.match(/\/video\/([a-zA-Z0-9]+)/)
      return m ? relay(`https://www.dailymotion.com/embed/video/${m[1]}?autoplay=1`) : u.href
    }
    // Direct media files play in a <video> element; any other page loads raw in an iframe.
    return u.href
    }, [])

    // Direct media files play best in a <video> element rather than an <iframe>.
    // blob: URLs (from a local file picker) and media-extension URLs both take this path.
    const isDirectMedia = useCallback(url => {
    if (typeof url === 'string' && url.startsWith('blob:')) return true
    try {
      const u = new URL(url)
      return /\.(mp4|webm|ogg|ogv|mov|m4v)(\?|#|$)/i.test(u.pathname)
    } catch {
      return false
    }
    }, [])

  // The iframe's rect in SCREEN pixels: the renderer's window origin plus the element's CSS
  // box, scaled by the device pixel ratio (Electron maps CSS px to screen px that way).
  // Clamped to the part that is actually inside the Hermes viewport: the watch must only ever
  // grab video pixels, never the area outside the window (other windows behind/over it).
  const linkScreenRect = useCallback(() => {
    const el = linkFrameRef.current
    if (!el || !el.isConnected) return null
    const r = el.getBoundingClientRect()
    if (!r.width || !r.height) return null
    const vw = window.innerWidth || document.documentElement.clientWidth || 0
    const vh = window.innerHeight || document.documentElement.clientHeight || 0
    const left = Math.max(0, r.left)
    const top = Math.max(0, r.top)
    const width = (vw ? Math.min(vw, r.right) : r.right) - left
    const height = (vh ? Math.min(vh, r.bottom) : r.bottom) - top
    if (width < 32 || height < 32) return null
    const dpr = window.devicePixelRatio || 1
    const x = Math.round((window.screenX + left) * dpr)
    const y = Math.round((window.screenY + top) * dpr)
    return { x, y, width: Math.round(width * dpr), height: Math.round(height * dpr) }
  }, [])

  // Wait for the embedded player to be in the DOM and laid out, then return its rect.
  // There is deliberately NO fallback rect: a body-sized guess is the rest of the Hermes
  // window (chat, panes, whatever overlaps it), and the vision must watch only the video.
  const waitForLinkRect = useCallback(async (timeoutMs = 2000) => {
    const deadline = Date.now() + timeoutMs
    while (Date.now() < deadline) {
      await new Promise(resolve => setTimeout(resolve, 40))
      const rect = linkScreenRect()
      if (rect) return rect
    }
    return null
  }, [linkScreenRect])

  // A YouTube player URL renders as a <webview> (not an <iframe>): the webview is a real
  // top-level browsing context on its own persistent session ("persist:hermes-embed", the
  // session Hermes's main process already provisions for embedded players — Referer fixed,
  // storage persisted). That gives the player's own "Sign in" button a working flow: top-level
  // navigations (accounts.google.com) are allowed for webviews, and player popups open in the
  // SAME session, so YouTube reads the sign-in on the next load. An <iframe> can never do
  // this — Google refuses account sign-in framed inside another page.
  const isYouTubePlayer = useCallback(url => /^https:\/\/www\.youtube\.com\/embed\//.test(String(url || '')), [])
  // A watch recorded BEFORE the webview switch has its link as the desktop app's embed-host
  // wrapper (http://127.0.0.1:<port>/youtube/<id>?…). The wrapper page iframes the player,
  // which would put sign-in right back inside a frame — so the webview loads the direct
  // embed URL instead. Both forms collapse to the same player.
  const directYouTubeEmbed = useCallback(url => {
    const s = String(url || '')
    const m = /^https?:\/\/(?:127\.0\.0\.1|localhost|::1):\d+\/youtube\/([^/?#]+)(\?[^#]*)?$/.exec(s)
    if (!m) return s
    return `https://www.youtube.com/embed/${encodeURIComponent(decodeURIComponent(m[1]))}${m[2] || ''}`
  }, [])

  // Post a video link (or a local-file blob URL) into the running watch.
  // `resolvedUrl` is a pre-resolved embed URL (used by the file-attach path, which skips
  // toEmbedUrl entirely); when omitted, toEmbedUrl(linkDraft) is called instead.
  // YouTube URLs need Hermes's dedicated embed host (window.hermesDesktop.getEmbedHostOrigin)
  // so they render inside the pane instead of showing a white cross-origin iframe.
  const postLink = useCallback(async resolvedUrl => {
    // Only a real URL string is a pre-resolved embed; anything else (e.g. a React click
    // event passed by onClick) falls back to the link input's text.
    let embed =
      typeof resolvedUrl === 'string' && resolvedUrl ? resolvedUrl : toEmbedUrl(linkDraft)
    if (!embed) {
      setError('paste a video link — YouTube, Vimeo, Dailymotion, a direct .mp4/.webm file, or any embeddable page')
      return
    }
    // Resolve YouTube embeds through Hermes's embed host so the iframe gets a proper origin
    // and referer (YouTube otherwise shows white inside a raw cross-origin iframe).
    // EXCEPTION: the desktop build renders YouTube players as a <webview> (see isYouTubePlayer)
    // — a real top-level context needs no Referer wrapper, and the wrapper pins the player to
    // youtube-nocookie.com, whose cookies never see a youtube.com sign-in. Keeping the DIRECT
    // embed URL here is what lets the player's own Sign in button unlock the video.
    const isYouTubeEmbed = /^https:\/\/www\.youtube\.com\/embed\//.test(embed)
    // The webview path runs on the desktop build only, where window.hermesDesktop exists
    // (the web/browser build has no desktop bridge and keeps the iframe + wrapper).
    const webviewPlayer = isYouTubeEmbed && typeof window.hermesDesktop !== 'undefined'
    if (isYouTubeEmbed && !webviewPlayer && typeof window.hermesDesktop?.getEmbedHostOrigin === 'function') {
      try {
        const origin = await window.hermesDesktop.getEmbedHostOrigin()
        if (origin) {
          const u = new URL(embed)
          const id = u.pathname.split('/').pop()
          embed = `${origin}/youtube/${encodeURIComponent(id)}${u.search}`
        }
      } catch {
        // fall back to the direct embed URL; YouTube may still play depending on CSP
      }
    }
    const sourceId = `video-link-${Date.now()}`
    const previousUrl = linkUrl
    haptic('tap')
    setBusy(true)
    setError('')
    setLinkStarting(true)
    setLinkUrl(embed)
    setLinkSignIn(false)
    try {
      await pushSelection(sourceId)
      // Measure the mounted player before starting: the watch grabs exactly this rect, so
      // starting without it would hand the vision the rest of the window instead of the video.
      const rect = await waitForLinkRect()
      if (!rect) {
        setError('the video player did not appear in the pane — the watch was not started')
        setLinkStarting(false)
        setLinkUrl(previousUrl)
        return
      }
      const sessionId = liveSessionId || ''
      const result = await ctx.rest('/start', {
        method: 'POST',
        body: {
          source_id: sourceId,
          rect,
          label: 'Video link',
          link: embed,
          interval_ms: Number(intervalMs),
          session_id: sessionId
        }
      })
      if (result && result.ok === false) {
        setError(result.error || 'could not start')
        setLinkStarting(false)
        setLinkUrl(previousUrl)
      } else if (
        document.visibilityState === 'hidden' &&
        !(result && result.status && result.status.monitor && result.status.monitor.host_hwnd)
      ) {
        // Hidden and the backend did not resolve the watch's host window (non-Windows backend
        // or resolution failed): the grab stays a screen grab of the rect, which now shows
        // whatever the desktop put there. Stop at once and resume when the window returns.
        // With a host window the backend keeps watching: the engine restores the minimized
        // host into the background without activation and grabs its own pixels.
        linkResumeRef.current = embed
        ctx.rest('/stop', { method: 'POST', body: {} }).catch(() => {})
      } else {
        host.notify({ kind: 'info', message: 'Peripheral Vision → video link (playing in the pane)' })
      }
    } catch (err) {
      setError(String((err && err.message) || err))
      setLinkStarting(false)
      setLinkUrl(previousUrl)
    } finally {
      setBusy(false)
      refresh()
    }
  }, [ctx, intervalMs, linkDraft, linkScreenRect, linkUrl, liveSessionId, pushSelection, refresh, toEmbedUrl, waitForLinkRect])

  // "Attach" button: opens the native file picker, creates a blob: object URL for the chosen
  // file, and posts it through postLink with a pre-resolved URL (so toEmbedUrl is skipped —
  // a blob: URL has no hostname to parse). The old blob URL is revoked before a new one.
  const attachFile = useCallback(
    e => {
      const file = e.target.files && e.target.files[0]
      if (!file) return
      // Revoke the previous object URL (if any) to avoid leaks.
      if (blobUrlRef.current) URL.revokeObjectURL(blobUrlRef.current)
      const objUrl = URL.createObjectURL(file)
      blobUrlRef.current = objUrl
      setLinkDraft(file.name) // show the filename in the input box
      postLink(objUrl)
    },
    [postLink]
  )

  // Keep the watch's rect in step with the pane: window move/resize and a 1s beat while a
  // video-link watch runs. A missed update costs one stale-tick grab at the old rect.
  const linkWatchRunning = running && String((data.source && data.source.id) || '').startsWith('video-link')
  // The player URL the player slot renders: the pane's own post, or — for a pane that
  // remounts, or a renderer that reloads while the backend watch keeps running — the link
  // /status reports for the running watch, so the same player comes back at the rect.
  const linkPlayerUrl =
    linkUrl || (linkWatchRunning ? String((data.source && data.source.link) || '') : '')
  // The URL the webview actually loads: a legacy embed-host wrapper link is unwrapped to the
  // direct YouTube embed so the player always runs top-level (never nested in a frame — the
  // frame is what blocks sign-in).
  const linkPlayerSrc = directYouTubeEmbed(linkPlayerUrl)
  // The player mounts the moment a link is posted (linkStarting) so its rect can be measured
  // before /start; once /status reports the link watch running, running keeps it mounted.
  useEffect(() => {
    if (linkWatchRunning && linkStarting) setLinkStarting(false)
  }, [linkStarting, linkWatchRunning])
  // A video-link watch only sees video while the pane showing its player is mounted: when the
  // pane unmounts (panel hidden, plugin reloaded) the player leaves the screen, and leaving
  // the engine on the old rect would describe whatever now occupies it under the video-only
  // prompt. Stop it here rather than let the vision watch something that is not the video.
  const linkWatchRunningRef = useRef(false)
  useEffect(() => {
    linkWatchRunningRef.current = linkWatchRunning
  }, [linkWatchRunning])
  useEffect(() => {
    return () => {
      if (linkWatchRunningRef.current) {
        ctx.rest('/stop', { method: 'POST', body: {} }).catch(() => {})
      }
    }
  }, [ctx])
  // A hidden window (minimized) stops painting, and an un-hosted screen grab of the rect would
  // now show whatever the desktop put there. A video link whose host window the backend resolved
  // is the exception: the engine restores the minimized host into the background (no activation)
  // and grabs the host's own pixels, so the watch keeps running through a minimize. Only an
  // un-hosted link watch is paused here and put back when the window returns.
  const linkPlayerMounted = Boolean((linkWatchRunning || linkStarting) && linkPlayerUrl)
  const linkPlayerMountedRef = useRef(false)
  useEffect(() => {
    linkPlayerMountedRef.current = linkPlayerMounted
  }, [linkPlayerMounted])
  const linkHasHostRef = useRef(false)
  useEffect(() => {
    linkHasHostRef.current = Boolean(linkWatchRunning && data.source && data.source.host_hwnd)
  }, [data.source, linkWatchRunning])
  const linkPlayerRef = useRef('')
  useEffect(() => {
    linkPlayerRef.current = linkPlayerSrc
  }, [linkPlayerSrc])
  // Sign-in helpers for the YouTube player webview. `openYouTubeSignIn` switches the webview
  // src to Google's YouTube sign-in with `continue` pointed back at the player, so returning
  // lands on the video; `reloadLinkPlayer` switches back to the player (and remounts via the
  // nonce — also the recovery when the guest is stuck on a consent/bot-check interstitial).
  // The watch's rect is untouched by both: the element keeps its box and the backend keeps
  // grabbing it.
  const openYouTubeSignIn = useCallback(() => {
    setLinkSignIn(true)
  }, [])
  const reloadLinkPlayer = useCallback(() => {
    setLinkSignIn(false)
    setLinkPlayerNonce(n => n + 1)
  }, [])
  // The sign-in URL the webview shows while linkSignIn is up (null when showing the player).
  const linkSignInUrl =
    linkSignIn && isYouTubePlayer(linkPlayerSrc)
      ? `https://accounts.google.com/ServiceLogin?service=youtube&continue=${encodeURIComponent(linkPlayerSrc)}`
      : ''
  // Ad-block the YouTube player webview. The webview is a fresh guest on every
  // remount (its key changes with the source, the sign-in round trip and the
  // recovery nonce), so this effect re-runs and re-attaches to the new element;
  // each dom-ready gets the ad-hiding CSS and the skip/fast-forward poller
  // injected through the webview's own insertCSS / executeJavaScript host APIs.
  // Both are best-effort — a guest that refuses them plays the video unblocked
  // rather than breaking — and the poller guards itself with window.__pvAdBlock,
  // so a double-inject (dom-ready plus the catch-up call below) is a no-op.
  useEffect(() => {
    if (!linkPlayerMounted || !isYouTubePlayer(linkPlayerSrc)) return undefined
    const el = linkFrameRef.current
    if (!el || typeof el.insertCSS !== 'function' || typeof el.executeJavaScript !== 'function') {
      return undefined
    }
    const inject = () => {
      try {
        const css = el.insertCSS(YT_AD_BLOCK_CSS)
        if (css && typeof css.catch === 'function') css.catch(() => {})
      } catch (err) {
        // guest not ready / refused — the dom-ready handler retries
      }
      try {
        const js = el.executeJavaScript(YT_AD_BLOCK_JS)
        if (js && typeof js.catch === 'function') js.catch(() => {})
      } catch (err) {
        // guest not ready / refused — the dom-ready handler retries
      }
    }
    const onReady = () => inject()
    el.addEventListener('dom-ready', onReady)
    // Catch-up for a remount over an already-loaded guest, where dom-ready may
    // have fired before this effect attached.
    inject()
    return () => el.removeEventListener('dom-ready', onReady)
  }, [isYouTubePlayer, linkPlayerMounted, linkPlayerNonce, linkPlayerSrc, linkSignInUrl])
  const postLinkRef = useRef(postLink)
  useEffect(() => {
    postLinkRef.current = postLink
  }, [postLink])
  useEffect(() => {
    const onVisibility = () => {
      if (document.visibilityState === 'hidden') {
        if (linkPlayerMountedRef.current && !linkHasHostRef.current) {
          linkResumeRef.current = linkPlayerRef.current
          ctx.rest('/stop', { method: 'POST', body: {} }).catch(() => {})
        }
        return
      }
      const resume = linkResumeRef.current
      linkResumeRef.current = ''
      if (resume) postLinkRef.current(resume)
    }
    document.addEventListener('visibilitychange', onVisibility)
    return () => document.removeEventListener('visibilitychange', onVisibility)
  }, [ctx])
  useEffect(() => {
    if (!linkWatchRunning) return undefined
    let last = ''
    let inflight = false
    const push = async () => {
      if (inflight) return
      const rect = linkScreenRect()
      if (!rect) return
      const key = `${rect.x},${rect.y},${rect.width},${rect.height}`
      if (key === last) return
      inflight = true
      try {
        const result = await ctx.rest('/video_rect', { method: 'POST', body: { rect } })
        // Only a confirmed update counts as sent: an ok:false reply (the watch changed
        // mid-update, no link watch running) or a throw leaves last untouched for a retry,
        // and overlap is dropped rather than letting an older reply land after a newer one.
        last = result && result.ok === false ? '' : key
      } catch {
        last = ''
      } finally {
        inflight = false
      }
    }
    push()
    const beat = setInterval(push, 1000)
    window.addEventListener('resize', push)
    window.addEventListener('scroll', push, true)
    return () => {
      clearInterval(beat)
      window.removeEventListener('resize', push)
      window.removeEventListener('scroll', push, true)
    }
  }, [ctx, linkScreenRect, linkWatchRunning])

  const changeInjectMode = useCallback(
    async value => {
      haptic('tap')
      setInjectPick(value)
      setError('')
      try {
        const result = await ctx.rest('/inject_mode', { method: 'POST', body: { mode: value } })
        if (result && result.ok === false) {
          setError(result.error || 'could not set the inject mode')
          return
        }
        // Refetch first: dropping the optimistic value before the new one is on its way
        // back would flash the old mode.
        await queryClient.invalidateQueries({ queryKey: [ID, 'status'] })
      } catch (err) {
        setError(String((err && err.message) || err))
      } finally {
        setInjectPick('')
      }
    },
    [ctx, queryClient]
  )

  // The interval edit: applied to a running watch within a tick and
  // persisted for the next one — no restart anywhere.
  const changeInterval = useCallback(
    async msValue => {
      const ms = Number(msValue)
      haptic('tap')
      setIntervalPick(String(ms))
      setError('')
      try {
        const result = await ctx.rest('/interval', { method: 'POST', body: { interval_ms: ms } })
        if (result && result.ok === false) {
          setError(result.error || 'could not set the rhythm')
          return
        }
        // Refetch first (same reason as the inject pick): no flash of the old value.
        await queryClient.invalidateQueries({ queryKey: [ID, 'status'] })
      } catch (err) {
        setError(String((err && err.message) || err))
      } finally {
        setIntervalPick('')
      }
    },
    [ctx, queryClient]
  )

  // Commit the blink-rate box (Enter / blur). Empty = the 5-second default; a bad format keeps
  // the draft so it can be corrected, and the error line explains the accepted shapes.
  const commitInterval = useCallback(() => {
    if (intervalDraft === null) return
    const parsed = parseBlinkInput(intervalDraft)
    if (parsed.error) {
      setError(parsed.error)
      return
    }
    setError('')
    setIntervalDraft(null)
    if (parsed.ms === Number(intervalShownMs)) return
    changeInterval(parsed.ms)
  }, [intervalDraft, intervalShownMs, changeInterval])

  const recent = data.recent || []
  // A stopped watch closes the live preview: the query is disabled when !running, but its
  // cached /preview data would otherwise linger on screen as a stale frame.
  const shot =
    running && gateOpen && preview.data && preview.data.ok ? preview.data.data_url : null

  return jsxs('div', {
    className: 'flex h-full flex-col gap-2 p-3 text-sm',
    children: [
      // The plugin's identity at the top of the pane: a solid two-tone wordmark with a live
      // dot when the watch runs (no glyph — the eye artwork lives on the button below).
      jsxs('div', {
        className: `hermes-pv-head${running ? ' is-live' : ''}`,
        'aria-label': running ? 'Peripheral Vision — live' : 'Peripheral Vision',
        children: [
          jsx('span', { className: 'hermes-pv-head-rule', 'aria-hidden': true }),
          jsxs('span', {
            className: 'hermes-pv-head-title',
            children: [
              jsx('span', { children: 'Peripheral' }),
              jsx('span', { className: 'hermes-pv-head-accent', children: 'Vision' })
            ]
          }),
          jsx('span', { className: 'hermes-pv-head-rule is-right', 'aria-hidden': true }),
          running
            ? jsx('span', { className: 'hermes-pv-head-live-dot', 'aria-hidden': true })
            : null
        ]
      }),

      jsx('div', {
        className: 'hermes-pv-choose-row',
        children: jsxs('button', {
          type: 'button',
          className: `hermes-pv-eye-btn${running ? ' is-live' : ''}`,
          disabled: busy,
          onClick: openPicker,
          'aria-label': running ? 'Change the watched source' : 'Choose a source',
          title: running ? 'Change the watched source' : 'Choose a source',
          children: [
            jsx('span', {
              className: 'hermes-pv-eye-art',
              'aria-hidden': true,
              children: [
                jsx('span', {
                  className: 'hermes-pv-eye-open',
                  children: jsx('svg', {
                    className: 'hermes-pv-eye-open-svg',
                    viewBox: '0 0 160 52',
                    preserveAspectRatio: 'none',
                    fill: 'none',
                    stroke: 'currentColor',
                    strokeWidth: 2,
                    strokeLinecap: 'butt',
                    strokeLinejoin: 'miter',
                    children: [
                      jsx('path', { d: 'M1 26C40 0.7 120 0.7 159 26C120 51.3 40 51.3 1 26Z' }, 'open-eye-outline'),
                      jsx('path', { d: 'M1 26C1 26 1 26 1 26', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-1'),
                      jsx('path', { d: 'M4.77 23.7C2.17 22.3 0.57 20.4 -0.53 17.9', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-2'),
                      jsx('path', { d: 'M8.77 21.55C6.17 20.15 4.57 18.25 3.47 15.75', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-3'),
                      jsx('path', { d: 'M12.98 19.55C10.38 18.15 8.78 16.25 7.68 13.75', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-4'),
                      jsx('path', { d: 'M17.39 17.7C14.79 16.3 13.19 14.4 12.09 11.9', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-5'),
                      jsx('path', { d: 'M21.97 15.99C19.37 14.59 17.77 12.69 16.67 10.19', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-6'),
                      jsx('path', { d: 'M26.72 14.44C24.12 13.04 22.52 11.14 21.42 8.64', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-7'),
                      jsx('path', { d: 'M31.62 13.03C29.02 11.63 27.42 9.73 26.32 7.23', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-8'),
                      jsx('path', { d: 'M36.66 11.77C34.31 10.41 32.91 8.45 31.99 5.9', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-9'),
                      jsx('path', { d: 'M41.81 10.66C39.73 9.35 38.53 7.31 37.8 4.71', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-10'),
                      jsx('path', { d: 'M47.07 9.69C45.25 8.43 44.27 6.33 43.72 3.68', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-11'),
                      jsx('path', { d: 'M52.42 8.88C50.86 7.67 50.09 5.49 49.73 2.79', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-12'),
                      jsx('path', { d: 'M57.85 8.21C56.55 7.05 55.98 4.8 55.81 2.05', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-13'),
                      jsx('path', { d: 'M63.33 7.69C62.3 6.58 61.94 4.26 61.95 1.46', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-14'),
                      jsx('path', { d: 'M68.86 7.32C68.09 6.25 67.94 3.86 68.14 1.01', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-15'),
                      jsx('path', { d: 'M74.42 7.1C73.91 6.08 73.97 3.62 74.36 0.72', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-16'),
                      jsx('path', { d: 'M80 7.03C79.75 6 80 3.55 80.5 0.64', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-17'),
                      jsx('path', { d: 'M85.58 7.1C85.59 6.08 86.03 3.62 86.63 0.72', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-18'),
                      jsx('path', { d: 'M91.14 7.32C91.47 6.25 92.06 3.86 92.72 1.01', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-19'),
                      jsx('path', { d: 'M96.67 7.69C97.33 6.58 98.06 4.26 98.79 1.46', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-20'),
                      jsx('path', { d: 'M102.15 8.21C103.14 7.05 104.02 4.8 104.81 2.05', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-21'),
                      jsx('path', { d: 'M107.58 8.88C108.89 7.67 109.91 5.49 110.76 2.79', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-22'),
                      jsx('path', { d: 'M112.93 9.69C114.57 8.43 115.73 6.33 116.65 3.68', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-23'),
                      jsx('path', { d: 'M118.19 10.66C120.15 9.35 121.47 7.31 122.44 4.71', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-24'),
                      jsx('path', { d: 'M123.34 11.77C125.63 10.41 127.09 8.45 128.13 5.9', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-25'),
                      jsx('path', { d: 'M128.38 13.03C130.98 11.63 132.58 9.73 133.68 7.23', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-26'),
                      jsx('path', { d: 'M133.28 14.44C135.88 13.04 137.48 11.14 138.58 8.64', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-27'),
                      jsx('path', { d: 'M138.03 15.99C140.63 14.59 142.23 12.69 143.33 10.19', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-28'),
                      jsx('path', { d: 'M142.61 17.7C145.21 16.3 146.81 14.4 147.91 11.9', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-29'),
                      jsx('path', { d: 'M147.02 19.55C149.62 18.15 151.22 16.25 152.32 13.75', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-30'),
                      jsx('path', { d: 'M151.23 21.55C153.83 20.15 155.43 18.25 156.53 15.75', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-31'),
                      jsx('path', { d: 'M155.23 23.7C157.83 22.3 159.43 20.4 160.53 17.9', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-32'),
                      jsx('path', { d: 'M159 26C159 26 159 26 159 26', strokeWidth: 0.9, opacity: 0.58, strokeLinecap: 'round' }, 'open-lash-33'),
                      jsx('circle', { cx: 80, cy: 26, r: 17.975, fill: '#a8a8a8', stroke: 'none' }, 'open-iris'),
                      jsx('circle', { cx: 80, cy: 26, r: 17.3, fill: 'none', stroke: '#8f8f8f', strokeWidth: 1 }, 'open-iris-rim'),
                      jsx('path', {
                        d: 'M88.9 26L96.6 26M88.22 29.41L95.34 32.35M86.29 32.29L91.74 37.74M83.41 34.22L86.35 41.34M80 34.9L80 42.6M76.59 34.22L73.65 41.34M73.71 32.29L68.26 37.74M71.78 29.41L64.66 32.35M71.1 26L63.4 26M71.78 22.59L64.66 19.65M73.71 19.71L68.26 14.26M76.59 17.78L73.65 10.66M80 17.1L80 9.4M83.41 17.78L86.35 10.66M86.29 19.71L91.74 14.26M88.22 22.59L95.34 19.65',
                        fill: 'none',
                        stroke: '#8f8f8f',
                        strokeWidth: 0.6,
                        strokeLinecap: 'round',
                        opacity: 0.55
                      }, 'open-iris-fibers'),
                      jsx('circle', { cx: 80, cy: 26, r: 8, fill: '#000', stroke: 'none' }, 'open-pupil')
                    ]
                  })
                }),
                jsx('span', {
                  className: 'hermes-pv-eye-closed',
                  children: jsx('svg', {
                    viewBox: '0 0 160 52',
                    preserveAspectRatio: 'none',
                    fill: 'none',
                    stroke: 'currentColor',
                    strokeWidth: 2,
                    strokeLinecap: 'round',
                    children: [
                      jsx('path', { d: 'M1 26C40 0.7 120 0.7 159 26' }, 'lid-upper'),
                      jsx('path', { d: 'M1 26C40 51.3 120 51.3 159 26' }, 'lid-lower'),
                      jsx('path', { d: 'M1 26C1 26 1 26 1 26', strokeWidth: 0.9, opacity: 0.58 }, 'lash-1'),
                      jsx('path', { d: 'M4.77 28.3C2.17 29.7 0.57 31.6 -0.53 34.1', strokeWidth: 0.9, opacity: 0.58 }, 'lash-2'),
                      jsx('path', { d: 'M8.77 30.45C6.17 31.85 4.57 33.75 3.47 36.25', strokeWidth: 0.9, opacity: 0.58 }, 'lash-3'),
                      jsx('path', { d: 'M12.98 32.45C10.38 33.85 8.78 35.75 7.68 38.25', strokeWidth: 0.9, opacity: 0.58 }, 'lash-4'),
                      jsx('path', { d: 'M17.39 34.3C14.79 35.7 13.19 37.6 12.09 40.1', strokeWidth: 0.9, opacity: 0.58 }, 'lash-5'),
                      jsx('path', { d: 'M21.97 36.01C19.37 37.41 17.77 39.31 16.67 41.81', strokeWidth: 0.9, opacity: 0.58 }, 'lash-6'),
                      jsx('path', { d: 'M26.72 37.56C24.12 38.96 22.52 40.86 21.42 43.36', strokeWidth: 0.9, opacity: 0.58 }, 'lash-7'),
                      jsx('path', { d: 'M31.62 38.97C29.02 40.37 27.42 42.27 26.32 44.77', strokeWidth: 0.9, opacity: 0.58 }, 'lash-8'),
                      jsx('path', { d: 'M36.66 40.23C34.31 41.59 32.91 43.55 31.99 46.1', strokeWidth: 0.9, opacity: 0.58 }, 'lash-9'),
                      jsx('path', { d: 'M41.81 41.34C39.73 42.65 38.53 44.69 37.8 47.29', strokeWidth: 0.9, opacity: 0.58 }, 'lash-10'),
                      jsx('path', { d: 'M47.07 42.31C45.25 43.57 44.27 45.67 43.72 48.32', strokeWidth: 0.9, opacity: 0.58 }, 'lash-11'),
                      jsx('path', { d: 'M52.42 43.12C50.86 44.33 50.09 46.51 49.73 49.21', strokeWidth: 0.9, opacity: 0.58 }, 'lash-12'),
                      jsx('path', { d: 'M57.85 43.79C56.55 44.95 55.98 47.2 55.81 49.95', strokeWidth: 0.9, opacity: 0.58 }, 'lash-13'),
                      jsx('path', { d: 'M63.33 44.31C62.3 45.42 61.94 47.74 61.95 50.54', strokeWidth: 0.9, opacity: 0.58 }, 'lash-14'),
                      jsx('path', { d: 'M68.86 44.68C68.09 45.75 67.94 48.14 68.14 50.99', strokeWidth: 0.9, opacity: 0.58 }, 'lash-15'),
                      jsx('path', { d: 'M74.42 44.9C73.91 45.92 73.97 48.38 74.36 51.28', strokeWidth: 0.9, opacity: 0.58 }, 'lash-16'),
                      jsx('path', { d: 'M80 44.97C79.75 46 80 48.45 80.5 51.36', strokeWidth: 0.9, opacity: 0.58 }, 'lash-17'),
                      jsx('path', { d: 'M85.58 44.9C85.59 45.92 86.03 48.38 86.63 51.28', strokeWidth: 0.9, opacity: 0.58 }, 'lash-18'),
                      jsx('path', { d: 'M91.14 44.68C91.47 45.75 92.06 48.14 92.72 50.99', strokeWidth: 0.9, opacity: 0.58 }, 'lash-19'),
                      jsx('path', { d: 'M96.67 44.31C97.33 45.42 98.06 47.74 98.79 50.54', strokeWidth: 0.9, opacity: 0.58 }, 'lash-20'),
                      jsx('path', { d: 'M102.15 43.79C103.14 44.95 104.02 47.2 104.81 49.95', strokeWidth: 0.9, opacity: 0.58 }, 'lash-21'),
                      jsx('path', { d: 'M107.58 43.12C108.89 44.33 109.91 46.51 110.76 49.21', strokeWidth: 0.9, opacity: 0.58 }, 'lash-22'),
                      jsx('path', { d: 'M112.93 42.31C114.57 43.57 115.73 45.67 116.65 48.32', strokeWidth: 0.9, opacity: 0.58 }, 'lash-23'),
                      jsx('path', { d: 'M118.19 41.34C120.15 42.65 121.47 44.69 122.44 47.29', strokeWidth: 0.9, opacity: 0.58 }, 'lash-24'),
                      jsx('path', { d: 'M123.34 40.23C125.63 41.59 127.09 43.55 128.13 46.1', strokeWidth: 0.9, opacity: 0.58 }, 'lash-25'),
                      jsx('path', { d: 'M128.38 38.97C130.98 40.37 132.58 42.27 133.68 44.77', strokeWidth: 0.9, opacity: 0.58 }, 'lash-26'),
                      jsx('path', { d: 'M133.28 37.56C135.88 38.96 137.48 40.86 138.58 43.36', strokeWidth: 0.9, opacity: 0.58 }, 'lash-27'),
                      jsx('path', { d: 'M138.03 36.01C140.63 37.41 142.23 39.31 143.33 41.81', strokeWidth: 0.9, opacity: 0.58 }, 'lash-28'),
                      jsx('path', { d: 'M142.61 34.3C145.21 35.7 146.81 37.6 147.91 40.1', strokeWidth: 0.9, opacity: 0.58 }, 'lash-29'),
                      jsx('path', { d: 'M147.02 32.45C149.62 33.85 151.22 35.75 152.32 38.25', strokeWidth: 0.9, opacity: 0.58 }, 'lash-30'),
                      jsx('path', { d: 'M151.23 30.45C153.83 31.85 155.43 33.75 156.53 36.25', strokeWidth: 0.9, opacity: 0.58 }, 'lash-31'),
                      jsx('path', { d: 'M155.23 28.3C157.83 29.7 159.43 31.6 160.53 34.1', strokeWidth: 0.9, opacity: 0.58 }, 'lash-32'),
                      jsx('path', { d: 'M159 26C159 26 159 26 159 26', strokeWidth: 0.9, opacity: 0.58 }, 'lash-33'),
                    ]
                  })
                })
              ]
            }),
            jsx('span', {
              className: 'hermes-pv-eye-btn-label',
              children: running ? 'Change source' : 'Choose source'
            }),
            busy
              ? jsx('span', {
                  className: 'hermes-pv-eye-busy',
                  'aria-hidden': true,
                  children: jsx(GlyphSpinner, {})
                })
              : null
          ]
        })
      }),

      running
        ? jsx('div', {
            className: 'hermes-pv-subrow',
            children: jsxs('button', {
              type: 'button',
              className: 'hermes-pv-stop-btn',
              disabled: busy,
              onClick: stop,
              title: 'Stop watching this source',
              'aria-label': 'Stop watching',
              children: [
                jsx('span', {
                  className: 'hermes-pv-stop-art',
                  'aria-hidden': true,
                  children: jsx('svg', {
                    viewBox: '0 0 98 32',
                    preserveAspectRatio: 'none',
                    fill: 'none',
                    stroke: 'currentColor',
                    strokeWidth: 1.8,
                    strokeLinecap: 'round',
                    children: [
                      jsx('path', { d: 'M1 16C24 3.3 74 3.3 97 16' }, 'lid-upper'),
                      jsx('path', { d: 'M1 16C24 28.7 74 28.7 97 16' }, 'lid-lower'),
                      jsx('path', { d: 'M1 16C1 16 1 16 1 16', strokeWidth: 0.9, opacity: 0.58 }, 'lash-1'),
                      jsx('path', { d: 'M4.85 17.9C2.75 18.8 1.25 20.7 0.35 22.9', strokeWidth: 0.9, opacity: 0.58 }, 'lash-2'),
                      jsx('path', { d: 'M9.1 19.59C7 20.49 5.5 22.39 4.6 24.59', strokeWidth: 0.9, opacity: 0.58 }, 'lash-3'),
                      jsx('path', { d: 'M13.7 21.07C11.6 21.97 10.1 23.87 9.2 26.07', strokeWidth: 0.9, opacity: 0.58 }, 'lash-4'),
                      jsx('path', { d: 'M18.61 22.33C16.51 23.23 15.01 25.13 14.11 27.33', strokeWidth: 0.9, opacity: 0.58 }, 'lash-5'),
                      jsx('path', { d: 'M23.78 23.39C21.68 24.29 20.18 26.19 19.28 28.39', strokeWidth: 0.9, opacity: 0.58 }, 'lash-6'),
                      jsx('path', { d: 'M29.17 24.23C27.18 25.15 25.77 27.07 24.92 29.28', strokeWidth: 0.9, opacity: 0.58 }, 'lash-7'),
                      jsx('path', { d: 'M34.72 24.87C33.31 25.9 32.31 27.89 31.71 30.17', strokeWidth: 0.9, opacity: 0.58 }, 'lash-8'),
                      jsx('path', { d: 'M40.38 25.29C39.55 26.43 38.96 28.5 38.62 30.84', strokeWidth: 0.9, opacity: 0.58 }, 'lash-9'),
                      jsx('path', { d: 'M46.12 25.5C45.86 26.75 45.69 28.9 45.59 31.3', strokeWidth: 0.9, opacity: 0.58 }, 'lash-10'),
                      jsx('path', { d: 'M51.88 25.5C52.14 26.75 52.31 28.9 52.41 31.3', strokeWidth: 0.9, opacity: 0.58 }, 'lash-11'),
                      jsx('path', { d: 'M57.62 25.29C58.45 26.43 59.04 28.5 59.38 30.84', strokeWidth: 0.9, opacity: 0.58 }, 'lash-12'),
                      jsx('path', { d: 'M63.28 24.87C64.69 25.9 65.69 27.89 66.29 30.17', strokeWidth: 0.9, opacity: 0.58 }, 'lash-13'),
                      jsx('path', { d: 'M68.83 24.23C70.82 25.15 72.23 27.07 73.08 29.28', strokeWidth: 0.9, opacity: 0.58 }, 'lash-14'),
                      jsx('path', { d: 'M74.22 23.39C76.32 24.29 77.82 26.19 78.72 28.39', strokeWidth: 0.9, opacity: 0.58 }, 'lash-15'),
                      jsx('path', { d: 'M79.39 22.33C81.49 23.23 82.99 25.13 83.89 27.33', strokeWidth: 0.9, opacity: 0.58 }, 'lash-16'),
                      jsx('path', { d: 'M84.3 21.07C86.4 21.97 87.9 23.87 88.8 26.07', strokeWidth: 0.9, opacity: 0.58 }, 'lash-17'),
                      jsx('path', { d: 'M88.9 19.59C91 20.49 92.5 22.39 93.4 24.59', strokeWidth: 0.9, opacity: 0.58 }, 'lash-18'),
                      jsx('path', { d: 'M93.15 17.9C95.25 18.8 96.75 20.7 97.65 22.9', strokeWidth: 0.9, opacity: 0.58 }, 'lash-19'),
                      jsx('path', { d: 'M97 16C97 16 97 16 97 16', strokeWidth: 0.9, opacity: 0.58 }, 'lash-20'),
                    ]
                  })
                }),
                jsx('span', { className: 'hermes-pv-stop-label', children: 'Stop' })
              ]
            })
          })
        : null,

      jsx('div', {
        className: 'text-xs text-(--ui-text-quaternary)',
        children: 'Nothing is captured until you pick a source in the picker — every display, window and camera is listed together.'
      }),

      injectState
        ? jsxs('div', {
            className: 'flex items-center gap-2 text-xs text-(--ui-text-tertiary)',
            children: [
              jsx('span', { children: 'Rides your turns:' }),
              jsx(Tip, {
                label: `Sharing into turns — ${INJECT_HINT[injectMode] || INJECT_HINT.on_change} (${
                  INJECT_SOURCE[injectOrigin] || INJECT_SOURCE.default
                })`,
                children: jsx(Select, {
                  value: injectMode,
                  onValueChange: changeInjectMode,
                  children: jsxs(SelectTrigger, {
                    className: 'h-6 w-28 text-xs',
                    'aria-label': 'inject mode',
                    children: [
                      jsx(SelectValue, {}),
                      jsx(SelectContent, {
                        children: INJECT_MODES.map(option =>
                          jsx(SelectItem, { value: option.value, children: option.label }, option.value)
                        )
                      })
                    ]
                  })
                })
              })
            ]
          })
        : null,

      jsxs('div', {
        className: 'flex items-center gap-2 text-xs text-(--ui-text-tertiary)',
        children: [
          jsx('span', { children: 'Capture Rate:' }),
          jsx(Tip, {
            label: `How often the watch looks for changes — ${BLINK_HINT} Snapshots stay on demand — the buttons beside + in the composer capture whenever you click them.`,
            children: jsx('input', {
              type: 'text',
              className: 'hermes-pv-blink-input',
              inputMode: 'decimal',
              spellCheck: false,
              autoComplete: 'off',
              'aria-label': `capture rate — ${BLINK_HINT}`,
              placeholder: '5s, 1.5s, 500ms',
              title: `Capture Rate: ${BLINK_HINT}`,
              value: intervalText,
              onChange: event => setIntervalDraft(event.target.value),
              onBlur: commitInterval,
              onKeyDown: event => {
                if (event.key === 'Enter') {
                  event.preventDefault()
                  event.currentTarget.blur()
                } else if (event.key === 'Escape') {
                  setIntervalDraft(null)
                }
              }
            })
          })
        ]
      }),

      // Watch trigger: plain-language condition the engine tests against each fresh
      // description. Edge-triggered — fires once on false→true, rearms on false.
      jsxs('div', {
        // flex-wrap lets the row spill onto a second line when the sidebar is narrow, so
        // nothing slides past the edge. Each child must be allowed to shrink or grow:
        // the text label no flex; the field min-w-0 + flex-1 (shrinkable, flexible);
        // the button flex-shrink-0 (never crushed); 'fired' no flex.
        className: 'flex flex-wrap items-center gap-2 text-xs text-(--ui-text-tertiary)',
        children: [
          jsx('span', { children: 'Watch trigger:' }),
          jsx('input', {
            type: 'text',
            // min-w-0 is REQUIRED on a flex-1 element: without it the flex item's default
            // min-width (auto) prevents shrinking, so the row overflows past the sidebar.
            className: 'min-w-0 flex-1 rounded border border-(--ui-stroke-secondary) bg-(--ui-bg-secondary) px-2 py-1.5 text-xs text-(--ui-text-primary)',
            spellCheck: false,
            autoComplete: 'off',
            'aria-label': 'watch trigger condition',
            placeholder: 'e.g. the build finished',
            value: triggerShown,
            onChange: e => setTriggerDraft(e.target.value),
            onBlur: commitTrigger,
            onKeyDown: e => {
              if (e.key === 'Enter') { e.preventDefault(); e.currentTarget.blur() }
              else if (e.key === 'Escape') setTriggerDraft(null)
            }
          }),
          jsx('button', {
            type: 'button',
            onClick: () => armTrigger(!armPick),
            className:
              'flex-shrink-0 whitespace-nowrap rounded border border-(--ui-stroke-secondary) px-2.5 py-1.5 text-xs text-(--ui-text-primary)',
            // The label is the STATE, per user preference: "Armed" when armed, "Disarmed"
            // when not; the dot mirrors it (filled = armed, hollow = disarmed).
            children: (armPick ? '● Armed' : '○ Disarmed')
          }),
          triggerFired
            ? jsx('span', { className: 'text-(--ui-accent)', children: 'fired' })
            : null
        ]
      }),

      // Post a video link: pasted URL → embedded player in the preview area with its own
      // native controls (play/pause/seek/volume/fullscreen), and the watch reads the exact
      // screen region the player occupies — the video is watchable by the agent AND playable.
      jsx('div', {
        className: 'flex items-center gap-2',
        children: [
          jsx('input', {
            type: 'url',
            value: linkDraft,
            placeholder: 'Paste any video link — YouTube, Vimeo, .mp4…',
            onChange: e => setLinkDraft(e.target.value),
            onKeyDown: e => {
              if (e.key === 'Enter' && linkDraft.trim()) postLink()
            },
            className:
              'min-w-0 flex-1 rounded border border-(--ui-stroke-secondary) bg-transparent px-2 py-1.5 text-xs text-(--ui-text-primary) outline-none placeholder:text-(--ui-text-quaternary) focus:border-(--ui-accent)',
            'aria-label': 'Video link URL'
          }),
          jsx('button', {
            type: 'button',
            disabled: busy || !linkDraft.trim(),
            onClick: () => postLink(),
            className:
              'rounded border border-(--ui-stroke-secondary) px-2.5 py-1.5 text-xs text-(--ui-text-primary) disabled:opacity-50',
            children: 'Watch'
          }),
          // Hidden native file picker: the "Attach" button opens it; its selection becomes a
          // blob: object URL that plays in the pane's own <video> element (same as .mp4 links).
          jsx('input', {
            type: 'file',
            accept: 'video/*',
            ref: fileInputRef,
            onChange: attachFile,
            style: { display: 'none' }
          }),
          jsx('button', {
            type: 'button',
            disabled: busy,
            onClick: () => fileInputRef.current && fileInputRef.current.click(),
            className:
              'rounded border border-(--ui-stroke-secondary) px-2.5 py-1.5 text-xs text-(--ui-text-primary) disabled:opacity-50',
            'aria-label': 'Attach a local video file',
            children: 'Video File'
          })
        ]
      }),

      jsxs('div', {
        className:
          'hermes-pv-info rounded border border-(--ui-stroke-secondary) px-2 py-1.5 text-xs',
        children: [
          // Model in use — a header line, then the model on its own line, then where it came
          // from on its own line (indented under "Describing with"), instead of one long run-on
          // span with parentheticals.
          jsxs('div', {
            className: 'hermes-pv-info-group',
            children: [
              jsx('span', { className: 'hermes-pv-info-label', children: 'Describing with' }),
              jsx('span', {
                className: 'hermes-pv-info-value',
                children: visionRoute.model
                  ? `${visionRoute.provider ? visionRoute.provider + ' · ' : ''}${visionRoute.model}`
                  : 'no model'
              }),
              jsx('span', {
                className: 'hermes-pv-info-note',
                children:
                  visionRoute.source === 'auxiliary'
                    ? 'auxiliary vision — Hermes routes image work here'
                    : visionRoute.source === 'fallback_list'
                      ? 'vision fallback list — no auxiliary pick, session model cannot see'
                    : visionRoute.active_source === 'session'
                      ? 'this session'
                      : 'config default — no live session reported yet'
              })
            ]
          }),
          data.source_label
            ? jsxs('div', {
                className: 'hermes-pv-info-group',
                children: [
                  jsx('span', { className: 'hermes-pv-info-label', children: 'Watching' }),
                  jsxs('span', {
                    className: 'hermes-pv-info-watch',
                    children: [
                      jsx(Codicon, { name: 'eye' }),
                      jsx('span', { children: data.source_label })
                    ]
                  })
                ]
              })
            : jsxs('div', {
                className: 'hermes-pv-info-group',
                children: [
                  jsx('span', { className: 'hermes-pv-info-label', children: 'Watching' }),
                  jsx('span', { className: 'hermes-pv-info-note', children: 'nothing watched yet' })
                ]
              }),
      // The video-link player and the normal preview share one slot — directly under the
      // "Watching" text, where the source preview normally sits.
      (linkWatchRunning || linkStarting) && linkPlayerUrl
        ? isDirectMedia(linkPlayerUrl)
          ? jsx('video', {
              ref: linkFrameRef,
              src: linkPlayerUrl,
              controls: true,
              autoPlay: true,
              title: 'Posted video link',
              className: 'w-full rounded border border-(--ui-stroke-secondary) bg-black',
              style: { aspectRatio: '16 / 9', border: 0 }
            })
          : isYouTubePlayer(linkPlayerSrc)
            ? jsx('webview', {
                ref: linkFrameRef,
                // keyed on the source too: a NEW link must remount the guest (a webview
                // reads `src` at attach time; changing the attribute alone may not navigate)
                key: `${linkSignInUrl || linkPlayerSrc}#${linkPlayerNonce}`,
                // The webview is a real top-level browsing context on Hermes's dedicated
                // persistent embed session ("persist:hermes-embed" — the session the desktop
                // app itself provisions for embedded players: YouTube Referer fixed,
                // storage persisted, permissions limited to fullscreen). Top-level context =
                // the player's own "Sign in" button can navigate to accounts.google.com and
                // back, and the sign-in persists across reloads and restarts.
                partition: 'persist:hermes-embed',
                useragent: WEBVIEW_UA,
                // A real embedder origin so YouTube's embed accepts the top-level player
                // (without it the app's session injects Referer: youtube.com → Error 152).
                httpreferrer: WEBVIEW_REFERRER,
                webpreferences:
                  'contextIsolation=yes,nodeIntegration=no,sandbox=yes',
                // Player popups (Google account chooser etc.) open in the SAME session, so
                // they see the sign-in too.
                allowpopups: true,
                src: linkSignInUrl || linkPlayerSrc,
                title: 'Posted video link',
                className: 'w-full rounded border border-(--ui-stroke-secondary) bg-black',
                style: { aspectRatio: '16 / 9', border: 0 }
              })
            : jsx('iframe', {
                ref: linkFrameRef,
                src: linkPlayerUrl,
                title: 'Posted video link',
                // The page is arbitrary third-party content: sandbox it (the players need
                // scripts, their own storage/origin and Presentation/fullscreen) and grant
                // only the permissions a video player uses.
                sandbox: 'allow-same-origin allow-scripts allow-presentation',
                allow: 'autoplay; encrypted-media; picture-in-picture; fullscreen',
                allowFullScreen: true,
                loading: 'lazy',
                referrerPolicy: 'strict-origin-when-cross-origin',
                scrolling: 'no',
                className: 'w-full rounded border border-(--ui-stroke-secondary) bg-black',
                style: { aspectRatio: '16 / 9', border: 0 }
              })
        : shot
          ? jsx('img', {
              src: shot,
              alt: 'watched display (sensitive)',
              className: 'w-full rounded border border-(--ui-stroke-secondary)'
            })
          : null,
      // Fallback sign-in affordances for the YouTube webview player: the player's own Sign in
      // button works (top-level navigation in the webview), but age-gated videos and bot
      // checks sometimes make it easier to go through YouTube's front door directly. Sign-in
      // navigates the SAME webview to Google's YouTube login with continue back to the video;
      // the watch keeps grabbing the same rect throughout and the video resumes on return.
      isYouTubePlayer(linkPlayerSrc) && (linkWatchRunning || linkStarting)
        ? jsxs('div', {
            className: 'flex items-center gap-2 text-xs',
            children: [
              !linkSignIn
                ? jsx('button', {
                    type: 'button',
                    onClick: openYouTubeSignIn,
                    className:
                      'rounded-md border border-(--ui-stroke-secondary) px-2 py-1 text-xs hover:bg-(--chrome-action-hover)',
                    children: 'Sign in to YouTube'
                  })
                : null,
              linkSignIn
                ? jsx('button', {
                    type: 'button',
                    onClick: reloadLinkPlayer,
                    className:
                      'rounded-md border border-(--ui-stroke-secondary) px-2 py-1 text-xs hover:bg-(--chrome-action-hover)',
                    children: 'Back to video'
                  })
                : null
            ]
          })
        : null,
      visionRoute.source === 'auxiliary' &&
          visionRoute.active_model &&
          visionRoute.active_supports_vision === false
            ? jsx('span', {
                className: 'hermes-pv-info-note',
                children: `session model ${visionRoute.active_model} cannot see — using the auxiliary vision model`
              })
            : null,
          needsVisionModel
            ? jsxs('div', {
                className: 'flex flex-col gap-1 pt-1',
                children: [
                  jsx('span', {
                    className: 'text-(--ui-danger)',
                    children: `Live descriptions paused — ${
                      [visionRoute.provider, visionRoute.model].filter(Boolean).join(' / ') ||
                      'the current model'
                    } can't see images.`
                  }),
                  visionData.detail
                    ? jsx('span', {
                        className: 'text-(--ui-text-quaternary)',
                        children: String(visionData.detail).slice(0, 160)
                      })
                    : null,
                  visionCandidates.length > 0
                    ? jsx('span', {
                        className: 'text-(--ui-text-quaternary)',
                        children: `Vision models available: ${visionCandidates
                          .slice(0, 3)
                          .map(option => option.label)
                          .join(', ')}`
                      })
                    : null
                ]
              })
            : null
        ]
      }),

      // One consolidated status note: pane-local error > backend error > waiting.
      // The old three-line stack (error / data.error / data.waiting) is collapsed so only
      // the highest-priority message is shown at a time.
      error
        ? jsx('div', { className: 'text-xs text-(--ui-danger)', children: error })
        : data.error
          ? jsx('div', { className: 'text-xs text-(--ui-text-tertiary)', children: data.error })
          : data.waiting
            ? jsx('div', { className: 'text-xs text-(--ui-text-tertiary)', children: data.waiting })
            : null,

      running
        ? jsxs('div', {
            className: 'flex items-center gap-2 text-xs text-(--ui-text-tertiary)',
            children: [
              jsx('span', { children: `${data.count || 0} descriptions` }),
              data.last_seconds
                ? jsx('span', { children: `· ${data.last_seconds}s per frame` })
                : null
            ]
          })
        : null,

      // A stopped watch closes the readings history too — /status keeps the last run's recent
      // entries, and showing them (or an "no descriptions yet" box) under a stopped watch read
      // as a live panel with nothing in it. The box exists only while the watch runs.
      running
        ? jsx('div', {
            className:
              'min-h-0 flex-1 overflow-y-auto rounded border border-(--ui-stroke-secondary) p-2 text-xs',
            children:
              recent.length > 0
                ? jsx('div', {
                    className: 'flex flex-col gap-2',
                    children: recent.map((entry, index) =>
                      jsxs(
                        'div',
                        {
                          className: 'flex flex-col gap-0.5',
                          children: [
                            jsx('span', {
                              className: 'text-(--ui-text-quaternary)',
                              children: entry.iso || ''
                            }),
                            jsx('span', { children: entry.description })
                          ]
                        },
                        `${entry.ts}-${index}`
                      )
                    )
                  })
                : jsx('span', {
                    className: 'text-(--ui-text-quaternary)',
                    children: 'waiting for the first change…'
                  })
          })
        : null,

      jsx(Dialog, {
        open: pickerOpen,
        onOpenChange: setPickerOpen,
        children: jsx(DialogContent, {
          className: 'max-w-md',
          children: jsxs('div', {
            className: 'flex flex-col gap-3',
            children: [
              jsxs(DialogHeader, {
                children: [
                  jsx(DialogTitle, { children: 'What should I watch?' }),
                  jsxs('div', {
                    className: 'flex items-start justify-between gap-3',
                    children: [
                      jsx(DialogDescription, {
                        children: 'Choose a whole display, one application window, or a camera. A window can be watched while it is behind another app; nothing is captured until you confirm.'
                      }),
                      jsx('button', {
                        type: 'button',
                        onClick: () => ctx.rest('/sources?refresh=1').then(() => sources.refetch()),
                        className: 'shrink-0 rounded-md border border-(--ui-stroke-secondary) px-2 py-1 text-xs hover:bg-(--chrome-action-hover)',
                        children: 'Refresh'
                      })
                    ]
                  })
                ]
              }),
              jsxs('div', {
                className: 'flex max-h-80 flex-col gap-2 overflow-y-auto',
                children: [
                  sources.isError
                    ? jsxs('div', {
                        className: 'flex flex-col gap-1',
                        children: [
                          jsx('span', {
                            className: 'text-(--ui-danger)',
                            children: 'The backend did not list any source.'
                          }),
                          jsx('span', {
                            className: 'text-(--ui-text-quaternary)',
                            children: String(
                              (sources.error && sources.error.message) || sources.error || 'no detail'
                            )
                          }),
                          jsx('span', {
                            className: 'text-(--ui-text-quaternary)',
                            children:
                              'If the plugin was just edited, the running backend still holds the old code — restart Hermes so the new routes load.'
                          })
                        ]
                      })
                    : null,
                  sources.isLoading && !sources.data
                    ? jsxs('div', {
                        className: 'flex items-center gap-2 text-xs text-(--ui-text-quaternary)',
                        children: [jsx(GlyphSpinner, {}), jsx('span', { children: 'asking the backend…' })]
                      })
                    : null,
                  // One flat list: every kind the backend listed, each with its own
                  // rows and live thumbnail. No kind picker — the eye sees every
                  // choice at once and the pick is one decision.
                  jsx(SourceSection, {
                    title: 'Displays',
                    sources: sources.data && sources.data.monitors,
                    chosen,
                    onSelect: choose,
                    ctx
                  }),
                  jsx(SourceSection, {
                    title: 'Application windows',
                    sources: sources.data && sources.data.windows,
                    chosen,
                    onSelect: choose,
                    ctx,
                    empty:
                      sources.data && sources.data.windows && sources.data.windows.length === 0
                        ? 'No application windows were found.'
                        : null
                  }),
                  jsx(SourceSection, {
                    title: 'Cameras',
                    sources: sources.data && sources.data.cameras,
                    chosen,
                    onSelect: choose,
                    ctx,
                    empty: sources.data
                      ? [
                          sources.data.cameras_probing ? jsx(GlyphSpinner, {}) : null,
                          jsx('span', {
                            children: sources.data.cameras_probing
                              ? 'scanning for cameras…'
                              : sources.data.cameras_hidden
                                ? `No real camera was detected — ${sources.data.cameras_hidden} virtual one${sources.data.cameras_hidden === 1 ? '' : 's'} hidden.`
                                : 'No camera was detected.'
                          })
                        ]
                      : null,
                    foot: jsxs('div', {
                      className: 'flex flex-col gap-1',
                      children: [
                        jsxs('label', {
                          className: 'flex cursor-pointer items-center gap-1.5 text-xs text-(--ui-text-quaternary)',
                          children: [
                            jsx('input', {
                              type: 'checkbox',
                              checked: showVirtual,
                              onChange: event => setShowVirtual(Boolean(event.target.checked))
                            }),
                            jsx('span', {
                              children: sources.data && sources.data.cameras_hidden
                                ? `Show virtual cameras (${sources.data.cameras_hidden} hidden)`
                                : 'Show virtual cameras'
                            })
                          ]
                        }),
                        jsx('span', {
                          className: 'text-xs text-(--ui-text-quaternary)',
                          children:
                            'A camera frame is described and sent like any other capture — the camera LED stays on while it is watched, and turns off when watching stops.'
                        })
                      ]
                    })
                  })
                    ]
                  }),
              jsx(DialogFooter, {
                children: jsxs('div', {
                  className: 'flex items-center gap-2',
                  children: [
                    jsx(Button, {
                      variant: 'ghost',
                      onClick: () => setPickerOpen(false),
                      children: 'Cancel'
                    }),
                    Tip
                      ? jsx(Tip, {
                          label: chosen ? `${chosen.label} · ${chosen.width}×${chosen.height}` : 'Pick a display first',
                          children: jsx('span', {
                            children: jsx(Button, {
                              disabled: !chosen || busy,
                              onClick: start,
                              children: 'Start watching'
                            })
                          })
                        })
                      : jsx(Button, { disabled: !chosen || busy, onClick: start, children: 'Start watching' })
                  ]
                })
              })
            ]
          })
        })
      }),

    ]
  })
}

// ---------------------------------------------------------------------------
// Statusbar chip — the watch at a glance, and one click to its pane.
//
// Own stylesheet rather than Tailwind utilities: this file loads at RUNTIME, so a
// utility the app's build never saw would simply not exist (Radio does the same).
// ---------------------------------------------------------------------------

const CHIP_CSS = `
.hermes-pv-chip{gap:4px;padding:0 4px;font-size:0.6875rem;line-height:1;color:var(--ui-text-tertiary)}
.hermes-pv-chip:hover{color:var(--ui-text-primary)}
.hermes-pv-chip.is-live{color:var(--ui-accent)}
.hermes-pv-chip.is-model{color:var(--ui-accent)}
.hermes-pv-chip.is-open{color:var(--ui-text-primary)}
.hermes-pv-chip-icon{display:flex;align-items:center;justify-content:center;width:12px;height:12px;flex-shrink:0;overflow:hidden}
.hermes-pv-chip-icon svg{width:12px;height:12px}
.hermes-pv-chip-label{white-space:nowrap;font-variant-numeric:tabular-nums}
.hermes-pv-chip-caret{width:8px;height:10px;flex-shrink:0}
.hermes-pv-head{display:flex;align-items:center;justify-content:center;gap:8px;min-width:0}
.hermes-pv-choose-row{display:flex;justify-content:center}
.hermes-pv-eye-btn{position:relative;display:inline-flex;align-items:center;justify-content:center;gap:7px;min-width:10rem;height:3.2rem;margin:0 auto;padding:0 1.25rem;border:0!important;background:none!important;color:var(--ui-text-primary)!important;font-family:inherit;font-size:0.8125rem!important;font-weight:600!important;line-height:1!important;letter-spacing:.015em!important;white-space:nowrap;cursor:pointer;box-shadow:none;transition:transform .16s ease,box-shadow .18s ease;appearance:none;-webkit-appearance:none}
.hermes-pv-eye-btn:hover:not(:disabled){transform:translateY(-1px);background:none!important;box-shadow:none}
.hermes-pv-eye-btn:active:not(:disabled){transform:translateY(0)}
.hermes-pv-eye-btn:disabled{opacity:.62;cursor:default}
.hermes-pv-eye-btn:focus-visible{outline:2px solid var(--ui-accent);outline-offset:2px}
.hermes-pv-eye-btn.is-live{background:none!important;box-shadow:none}
.hermes-pv-eye-art{position:absolute;inset:0;pointer-events:none;overflow:hidden;border-radius:inherit}
.hermes-pv-eye-open,.hermes-pv-eye-closed{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;pointer-events:none;transition:opacity .22s ease,transform .22s ease}
.hermes-pv-eye-open{opacity:0;transform:scale(.9);color:color-mix(in srgb,var(--ui-accent) 64%,transparent)}
.hermes-pv-eye-closed{opacity:1;color:color-mix(in srgb,var(--ui-accent) 64%,transparent);transform:scale(1)}
.hermes-pv-eye-closed svg{display:block;width:100%;height:100%}
.hermes-pv-eye-btn:hover:not(:disabled) .hermes-pv-eye-open,.hermes-pv-eye-btn.is-live .hermes-pv-eye-open{opacity:1;transform:scale(1)}
.hermes-pv-eye-btn:hover:not(:disabled) .hermes-pv-eye-closed,.hermes-pv-eye-btn.is-live .hermes-pv-eye-closed{opacity:0;transform:scale(.94)}
.hermes-pv-eye-open-svg{display:block;width:100%;height:100%}
.hermes-pv-eye-btn-label{position:relative;z-index:1;display:inline-block}
.hermes-pv-eye-busy{position:relative;z-index:1;display:inline-flex;align-items:center;justify-content:center}
.hermes-pv-subrow{display:flex;justify-content:center}
.hermes-pv-stop-btn{position:relative;display:inline-flex;align-items:center;justify-content:center;min-width:6.1rem;height:2.05rem;margin:0 auto;padding:0 1.35rem;border:0!important;background:none!important;color:var(--ui-text-primary)!important;font-family:inherit;font-size:0.75rem!important;font-weight:600!important;letter-spacing:.02em;line-height:1!important;white-space:nowrap;-webkit-appearance:none;box-shadow:none;transition:transform .16s ease,box-shadow .18s ease;appearance:none;cursor:pointer}
.hermes-pv-stop-btn:hover:not(:disabled){transform:translateY(-1px);background:none!important;box-shadow:none}
.hermes-pv-stop-btn:active:not(:disabled){transform:translateY(0)}
.hermes-pv-stop-btn:disabled{opacity:.6;cursor:default}
.hermes-pv-stop-btn:focus-visible{outline:2px solid var(--ui-accent);outline-offset:2px}
.hermes-pv-stop-art{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;pointer-events:none;overflow:hidden;border-radius:inherit;color:color-mix(in srgb,var(--ui-accent) 64%,transparent)}
.hermes-pv-stop-art svg{display:block;width:100%;height:100%}
.hermes-pv-stop-label{position:relative;z-index:1;display:inline-block;text-shadow:0 1px 2px color-mix(in srgb,#000 22%,transparent)}
.hermes-pv-blink-input{width:8rem;height:1.5rem;margin:0;padding:0 8px;border:1px solid var(--ui-stroke-secondary);border-radius:8px!important;background:color-mix(in srgb,var(--ui-text-primary) 4%,transparent)!important;color:var(--ui-text-primary)!important;font-family:inherit;font-size:0.75rem;line-height:1;outline:none;box-shadow:none;appearance:none;-webkit-appearance:none}
.hermes-pv-blink-input::placeholder{color:var(--ui-text-quaternary)}
.hermes-pv-blink-input:focus{border-color:color-mix(in srgb,var(--ui-accent) 55%,transparent);box-shadow:0 0 0 2px color-mix(in srgb,var(--ui-accent) 22%,transparent)}
.hermes-pv-info{display:flex;flex-direction:column;gap:7px}
.hermes-pv-info-group{display:flex;flex-direction:column;gap:2px;line-height:1.4}
.hermes-pv-info-label{color:var(--ui-text-quaternary);letter-spacing:.02em}
.hermes-pv-info-value{padding-left:9px;font-weight:500;color:var(--ui-text-tertiary);overflow-wrap:anywhere}
.hermes-pv-info-note{padding-left:9px;color:var(--ui-text-quaternary);overflow-wrap:anywhere}
.hermes-pv-info-watch{display:inline-flex;align-items:center;gap:6px;padding-left:9px;font-weight:500;color:var(--ui-text-tertiary)}
.hermes-pv-info-watch .codicon{font-size:0.875rem;line-height:1;color:var(--ui-accent)}
.hermes-pv-head-title{display:inline-flex;align-items:baseline;gap:.32em;min-width:0;font-size:0.65625rem;font-weight:700;letter-spacing:.18em;line-height:1;text-transform:uppercase;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:var(--ui-text-primary)}
.hermes-pv-head-accent{font-weight:700;color:var(--ui-accent)}
.hermes-pv-head-rule{display:inline-block;flex:0 0 18px;width:18px;height:1px;background:linear-gradient(90deg,transparent,color-mix(in srgb,var(--ui-accent) 55%,transparent))}
.hermes-pv-head-rule.is-right{background:linear-gradient(90deg,color-mix(in srgb,var(--ui-accent) 55%,transparent),transparent)}
.hermes-pv-head-live-dot{display:inline-block;width:6px;height:6px;flex:0 0 auto;border-radius:50%;background:var(--ui-accent);box-shadow:0 0 0 3px color-mix(in srgb,var(--ui-accent) 16%,transparent)}
.hermes-pv-tab-title{display:inline-flex;align-items:baseline;gap:.28em;font-weight:600;letter-spacing:.012em;white-space:nowrap}
.hermes-pv-tab-accent{font-weight:700;color:var(--ui-accent)}
.hermes-pv-snap-tools{display:inline-flex;align-items:center;gap:inherit}
.hermes-pv-capture-switch{display:inline-flex;align-items:center;gap:0;height:1.575rem;padding:1.8px;margin-inline-start:10px;border-radius:999px;border:1px solid var(--ui-stroke-secondary);white-space:nowrap}
.hermes-pv-capture-label{display:inline-flex;flex-direction:column;align-items:center;justify-content:center;align-self:stretch;padding:0 7.2px 0 9.9px;font-size:0.5rem;font-weight:600;line-height:1.05;letter-spacing:.09em;text-transform:uppercase;color:var(--ui-text-tertiary)}
.hermes-pv-capture-label>span{display:block}
.hermes-pv-capture-opt{display:inline-flex;align-items:center;justify-content:center;gap:3.6px;height:100%!important;margin:0!important;padding:0 8.1px!important;border:0!important;border-radius:0!important;background:transparent!important;appearance:none;font-family:inherit;font-size:0.625rem!important;font-weight:600;line-height:1!important;letter-spacing:.01em;white-space:nowrap;color:var(--ui-text-tertiary)!important;cursor:pointer;transition:color .16s ease,background-color .16s ease,box-shadow .16s ease}
.hermes-pv-capture-opt .codicon{font-size:0.75rem;line-height:1;color:currentColor}
.hermes-pv-capture-opt .hermes-pv-model-glyph{display:block;flex:0 0 auto;width:0.75rem;height:0.75rem;color:currentColor}
.hermes-pv-capture-opt:hover{color:var(--ui-text-primary)!important}
.hermes-pv-capture-opt.is-user{border-radius:999px 0 0 999px!important}
.hermes-pv-capture-opt.is-model{border-radius:0 999px 999px 0!important}
.hermes-pv-capture-opt.is-on{color:var(--ui-accent)!important;box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--ui-accent) 38%,transparent),0 1px 2px rgb(0 0 0/.22)!important}
.hermes-pv-capture-opt.is-on:hover{color:var(--ui-accent)!important}
.hermes-pv-capture-opt:focus-visible{outline:2px solid var(--ui-accent);outline-offset:-2px}
.hermes-pv-scope-dialog{width:27rem;max-width:min(92vw,27rem)!important}
.hermes-pv-scope-body{display:flex;flex-direction:column;gap:12px}
.hermes-pv-scope-options{display:flex;flex-direction:column;gap:8px}
.hermes-pv-scope-opt{display:flex;align-items:flex-start;gap:10px;width:100%;padding:10px 12px;border:1px solid var(--ui-stroke-secondary);border-radius:12px;background:color-mix(in srgb,var(--ui-text-primary) 3%,transparent);color:var(--ui-text-primary);text-align:left;cursor:pointer;appearance:none;-webkit-appearance:none;font-family:inherit;transition:border-color .16s ease,background .16s ease,box-shadow .16s ease}
.hermes-pv-scope-opt:hover{border-color:color-mix(in srgb,var(--ui-accent) 42%,transparent);background:color-mix(in srgb,var(--ui-accent) 7%,transparent)}
.hermes-pv-scope-opt.is-on{border-color:color-mix(in srgb,var(--ui-accent) 65%,transparent);background:color-mix(in srgb,var(--ui-accent) 13%,transparent);box-shadow:inset 0 0 0 1px color-mix(in srgb,var(--ui-accent) 30%,transparent)}
.hermes-pv-scope-opt:focus-visible{outline:2px solid var(--ui-accent);outline-offset:2px}
.hermes-pv-scope-opt-icon{display:inline-flex;align-items:center;justify-content:center;width:30px;height:30px;flex:0 0 auto;border-radius:9px;color:var(--ui-accent);background:color-mix(in srgb,var(--ui-accent) 12%,transparent)}
.hermes-pv-scope-opt-icon .codicon{font-size:0.9375rem;line-height:1}
.hermes-pv-scope-opt-text{display:flex;flex-direction:column;gap:2px;min-width:0;flex:1 1 auto}
.hermes-pv-scope-opt-label{font-size:0.8125rem;font-weight:600;line-height:1.25;color:var(--ui-text-primary)}
.hermes-pv-scope-opt-detail{font-size:0.75rem;line-height:1.35;color:var(--ui-text-tertiary)}
.hermes-pv-scope-opt-check{display:inline-flex;align-items:center;justify-content:center;width:18px;height:18px;flex:0 0 auto;margin-left:2px;margin-top:2px;border-radius:999px;color:var(--ui-accent);background:color-mix(in srgb,var(--ui-accent) 16%,transparent)}
.hermes-pv-scope-opt-check .codicon{font-size:0.75rem;line-height:1}
.hermes-pv-scope-actions{display:flex;justify-content:flex-end;gap:8px}
`

function VisionChip({ ctx, showPane, hidePane }) {
  // The SAME query key the pane uses, so React Query serves both from one poll.
  const status = useQuery({
    queryKey: [ID, 'status'],
    queryFn: () => ctx.rest('/status'),
    refetchInterval: 2500
  })
  const data = status.data || {}
  const running = Boolean(data.running)
  const modelCapture = Boolean(data.model_snapshots && data.model_snapshots.enabled)
  // On screen = mounted AND visible. host.paneVisibility answers "in the tree, not hidden,
  // not dismissed, zone un-minimised and this tab is active"; it can stay true for a pane
  // the chip unregistered (the layout tree keeps the pane id), so the plugin's own mounted
  // flag is the other half. Both must hold for the pane to be on screen.
  const visible = useValue(PANE_VISIBLE)
  const mounted = useValue(PANE_MOUNTED)
  const open = Boolean(visible && mounted)
  const source = data.source_label || 'a source'
  // "waiting" and "source gone" have to be distinguishable from "off" at a glance:
  // a watch that is up but describing nothing must not look like a healthy one.
  // Capture control is separate from the watch. Reflect Model hand-over directly on the chip,
  // including while stopped; when off, retain the familiar watch count/source states.
  const label = modelCapture
    ? 'Vision · Model'
    : !running
      ? 'Vision'
      : data.source_missing
        ? 'Vision · source gone'
        : data.waiting
          ? 'Vision · waiting'
          : `Vision · ${data.count || 0}`
  const detail = modelCapture
    ? `capture tool handed to the model${running ? ` · watching ${source}` : ''}`
    : data.source_missing
      ? `the watched source is gone (${source})`
      : data.waiting
        ? data.waiting
        : `watching ${source}`
  // Click toggles the sidebar pane. Hiding is feature-detected: a desktop that exposes
  // host.dismissPane uses it; this one (paneVisibility / undismissPane / revealPane only)
  // hides by unmounting the plugin's own pane contribution (hidePane). Opening re-registers
  // the pane if it was unmounted and asks the host to reveal it — revealPane un-dismisses,
  // re-adopts after a layout swap, clears a hide-only hide, un-collapses the column and
  // fronts the tab, so one call covers every way the pane can be away.
  const canHide = typeof hidePane === 'function' || typeof host.dismissPane === 'function'
  const verb = open ? (canHide ? 'hide the pane' : 'bring the pane forward') : 'open the pane'
  const title = modelCapture
    ? `Peripheral Vision — capture tool handed to the model${running ? `, ${detail}, ${data.count || 0} described, ${data.skipped || 0} unchanged` : ''}. Click to ${verb}.`
    : running
      ? `Peripheral Vision — ${detail}, ${data.count || 0} described, ${data.skipped || 0} unchanged. Click to ${verb}.`
      : `Peripheral Vision is off — click to ${verb}.`

  return jsx(Tip, {
    label: title,
    children: jsxs(Button, {
      variant: 'ghost',
      size: 'micro',
      className: `hermes-pv-chip${running ? ' is-live' : ''}${modelCapture ? ' is-model' : ''}${open ? ' is-open' : ''}`,
      'aria-label': title,
      'data-pv-state': running ? (data.source_missing || data.waiting ? 'waiting' : 'live') : 'off',
      'data-pv-capture': modelCapture ? 'model' : 'user',
      onClick: () => {
        haptic('tap')
        if (!open) {
          if (typeof showPane === 'function') showPane()
          return
        }
        if (typeof hidePane === 'function') {
          hidePane()
          return
        }
        if (typeof host.dismissPane === 'function') {
          host.dismissPane(PANE_ID)
          return
        }
        // Older hosts with neither verb: reveal can at best front the open pane.
        if (typeof host.revealPane === 'function') host.revealPane(PANE_ID)
      },
      children: [
        jsx('span', { className: 'hermes-pv-chip-icon', children: jsx(running || modelCapture ? icons.Eye : icons.EyeOff, {}) }),
        jsx('span', { className: 'hermes-pv-chip-label', children: label }),
        // Unloaded affordance: a hollow right-pointing triangle after the label on the
        // crossed-out-eye state — the chip opens the pane, so it reads as a go arrow.
        !running
          ? jsx('svg', {
              className: 'hermes-pv-chip-caret',
              viewBox: '0 0 8 10',
              'aria-hidden': true,
              children: jsx('path', { d: 'M1 1L7 5L1 9Z', fill: 'none', stroke: 'currentColor', strokeWidth: 1.2, strokeLinejoin: 'round' })
            })
          : null
      ]
    })
  })
}

// The pane contribution. Hide-only chrome (`hideOnly: true`): the tab has no ✕ — closing a
// single-pane plugin's only pane calls setPluginEnabled(false) and takes the whole plugin
// (chip included) down with it. Hide-only is the host's own answer to that (the Sessions and
// Bots tabs use it): a Hide/Show row in the zone menu and an auto-registered ⌘K "Toggle strip
// tab" command replace Close, and the hidden state persists across launches. The tab also
// carries the eye glyph and the two-tone title; `tabTitle` is the visible label and
// `tabTitleText` the accessible name / menu-row title.
function paneContribution(ctx) {
  return {
    id: 'pane',
    area: 'panes',
    title: 'Peripheral Vision',
    data: {
      placement: 'right',
      width: '300px',
      minWidth: '260px',
      collapsible: true,
      hideOnly: true,
      tabLead: () => jsx(Codicon, { name: 'eye' }),
      tabTitle: () => jsx(PaneTabTitle, {}),
      tabTitleText: () => 'Peripheral Vision'
    },
    render: () => jsx(PeripheralVisionPane, { ctx })
  }
}

export default {
  id: ID,
  name: 'Peripheral Vision',
  // Opt-in on purpose: this plugin captures screen content and camera frames, so it ships
  // off and the user turns it on in Settings → Plugins. An explicit user choice always wins
  // over this default (contrib/plugins-store.ts), so enabling it once stays enabled.
  defaultEnabled: false,
  register(ctx) {
    const style = document.createElement('style')
    style.textContent = CHIP_CSS
    document.head.append(style)
    ctx.onDispose(() => style.remove())

    // ── watch-trigger notification ─────────────────────────────────────────────────────
    // The watch trigger is edge-triggered in the engine and reported through /status. Poll
    // it on the plugin's own lifetime: the pane is unmounted when hidden and the status-bar
    // chip is not drawn in every shell, so a component-scoped watcher would miss firings.
    // One notification per false→true edge, through both doors the SDK documents: the
    // in-app toast for the foreground case, and the native OS notification that the desktop
    // shell fires only while the user is away from Hermes. The first answer only seeds the
    // baseline — a fired flag left from before this plugin (re)loaded is not a new event.
    let triggerFiredWas = null
    let triggerPollBusy = false
    const pollTrigger = async () => {
      if (triggerPollBusy) return
      triggerPollBusy = true
      try {
        const data = await ctx.rest('/status')
        const trigger = data && data.trigger
        if (!trigger) return
        const fired = Boolean(trigger.fired)
        const was = triggerFiredWas
        triggerFiredWas = fired
        if (was !== false || !fired) return
        const condition = String(trigger.condition || '').trim()
        const detail =
          typeof data.last_description === 'string' ? data.last_description.trim() : ''
        const title = 'Peripheral Vision — watch trigger fired'
        const message = condition
          ? `Found “${condition}” in the watch`
          : 'The watch trigger condition was found'
        host.notify({ kind: 'info', title, message, ...(detail ? { detail } : {}) })
        try {
          if (ctx.os && typeof ctx.os.notify === 'function') {
            ctx.os.notify({ title, ...(detail ? { body: `${message}\n${detail}` } : { body: message }) })
          }
        } catch {
          /* the in-app toast above still stands */
        }
      } catch {
        /* a transient read failure is fine: the next poll asks again */
      } finally {
        triggerPollBusy = false
      }
    }
    ctx.setInterval(pollTrigger, 2500)

    // ── the sidebar pane: mounted through a disposer the chip can call ──────────────────
    // ctx.register() hands back a disposer that takes the contribution out of the host's
    // pane area. On a desktop without host.dismissPane that is the one hide a plugin has,
    // so the chip's hide is an unmount and its open re-registers before revealing. A pane
    // hidden with the chip is remembered in ctx.storage, the way the app's own hidden strip
    // tabs survive a reload. The host's own Hide row / "Toggle strip tab" command do the
    // same for a hide the user makes in the tab menu — revealPane clears both records.
    let paneOff = null
    const mountPane = () => {
      if (paneOff) return
      const off = ctx.register(paneContribution(ctx))
      paneOff = typeof off === 'function' ? off : null
      PANE_MOUNTED.set(true)
    }
    const unmountPane = () => {
      const off = paneOff
      paneOff = null
      PANE_MOUNTED.set(false)
      if (!off) return
      try {
        off()
      } catch {
        /* the host already took the contribution down */
      }
    }
    const showPane = () => {
      ctx.storage.set(PANE_HIDDEN_KEY, false)
      mountPane()
      if (typeof host.revealPane === 'function') {
        host.revealPane(PANE_ID)
      } else {
        host.notify({ kind: 'info', message: 'Peripheral Vision — open the pane from the layout menu' })
      }
    }
    const hidePane = () => {
      // A host with a real dismiss verb remembers the close itself; one without gets the
      // plugin's own mount seam, persisted in its plugin storage.
      if (typeof host.dismissPane === 'function') {
        host.dismissPane(PANE_ID)
        return
      }
      unmountPane()
      ctx.storage.set(PANE_HIDDEN_KEY, true)
    }

    if (ctx.storage.get(PANE_HIDDEN_KEY, false) === true) {
      // Hidden with the chip last time — stay closed until the chip opens it again. The
      // pane id is still in the persisted layout tree, so re-registering restores its slot.
      PANE_MOUNTED.set(false)
    } else {
      mountPane()
    }

    ctx.register({
      id: 'chip',
      area: 'statusBar.right',
      order: 20,
      render: () => jsx(VisionChip, { ctx, showPane, hidePane })
    })

    // The snapshot tools live in the composer's leading lane — the row that starts with the
    // app's "+" button — so they are always visible. (The host gives the composer its two-row
    // card while any plugin control is in this lane.) One contribution holds both buttons and
    // their overlay; the wrapper's CSS gap inherits the lane's own gap, so the pair is evenly
    // spaced after "+".
    ctx.register({
      id: 'snap',
      area: 'composer.leading',
      order: 10,
      render: () => jsx(SnapshotTools, { ctx })
    })
  }
}
