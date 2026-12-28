"""Window capture: the method ladder, its honesty rule, and the GDI surface beneath it.

Three defects lived here, none of them visible without a real desktop:
  * ``CreateCompatibleBitmap`` on a memory DC returns a 1bpp MONOCHROME bitmap, so every
    PrintWindow came back pure black;
  * the black frame tripped the blank check and every window then fell through to a SCREEN grab,
    which returns whatever is on top — how every picker row showed the focused app;
  * the DWM path could never work at all (window handle where a thumbnail handle belongs, a
    non-existent ``DwmUpdateThumbnail``, an invented ``dwSize``/``fMask`` struct, and a host
    window created with a wndproc in the class-name slot).

None of that needs a window to pin: Win32 is faked and the frames are synthetic. No numpy either —
the suite's CI installs pytest, fastapi and Pillow only.
"""
from __future__ import annotations

import ctypes
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageGrab, ImageStat

PLUGIN_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(PLUGIN_DIR / "dashboard"))


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cw = _load("peripheral_vision_backend_half_window_capture", PLUGIN_DIR / "dashboard" / "capture_windows.py")


def _content() -> Image.Image:
    """A frame with real detail in it — the blank rule looks at the spread of pixel values."""
    img = Image.new("RGB", (8, 6), (0, 0, 0))
    for x in range(8):
        for y in range(6):
            img.putpixel((x, y), (255 if (x + y) % 2 else 30, x * 30 % 256, y * 40 % 256))
    return img


def _black() -> Image.Image:
    return Image.new("RGB", (8, 6), (0, 0, 0))


def _brightness(img: Image.Image) -> float:
    return sum(ImageStat.Stat(img).mean) / 3


def _is_blank(img: Image.Image) -> bool:
    """The blank rule, stated here so these tests never depend on numpy being installed."""
    low, high = img.convert("L").getextrema()
    return high - low <= 1


@pytest.fixture()
def windows_env(monkeypatch):
    """A fake Win32 layer plus a deterministic blank rule, so the ladder runs anywhere."""
    state = SimpleNamespace(is_window=True, is_iconic=False)
    user32 = SimpleNamespace(
        IsWindow=lambda handle: state.is_window,
        IsIconic=lambda handle: state.is_iconic,
    )
    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(user32=user32, gdi32=SimpleNamespace(), kernel32=SimpleNamespace()),
        raising=False,
    )
    monkeypatch.setattr(cw, "_is_blank", _is_blank)
    return state


@pytest.fixture()
def screen_grab(monkeypatch):
    """Record whether the screen fallback was reached at all."""
    calls: list[tuple] = []

    def _grab(bbox=None, **kwargs):
        calls.append((bbox, kwargs))
        return _content()

    monkeypatch.setattr(ImageGrab, "grab", _grab)
    return calls


def test_the_ladder_prefers_a_working_printwindow(windows_env, screen_grab, monkeypatch):
    monkeypatch.setattr(cw, "_grab_window_printwindow", lambda source: _content())
    monkeypatch.setattr(cw, "_grab_window_thumbnail", lambda source: pytest.fail("thumbnail must not run"))

    img = cw._grab_window({"hwnd": 11})

    assert _brightness(img) > 50
    assert screen_grab == [], "a working capture never reaches the screen"


def test_a_blank_printwindow_falls_through_to_the_thumbnail(windows_env, screen_grab, monkeypatch):
    """PrintWindow prints pure black for plenty of real apps here — that must not end the attempt."""
    monkeypatch.setattr(cw, "_grab_window_printwindow", lambda source: _black())
    monkeypatch.setattr(cw, "_grab_window_thumbnail", lambda source: _content())

    img = cw._grab_window({"hwnd": 12})

    assert _brightness(img) > 50
    assert screen_grab == [], "the DWM thumbnail answered it — no screen grab needed"


def test_a_covered_window_is_never_answered_with_a_screen_grab(windows_env, screen_grab, monkeypatch):
    """The reported bug: every row showed the focused app, because the grab returns what covers it."""
    monkeypatch.setattr(cw, "_grab_window_printwindow", lambda source: _black())
    monkeypatch.setattr(cw, "_grab_window_thumbnail", lambda source: _black())
    monkeypatch.setattr(cw, "_window_is_on_top", lambda hwnd: False)
    monkeypatch.setattr(cw, "_window_rect", lambda hwnd: (0, 0, 300, 200))

    with pytest.raises(RuntimeError):
        cw._grab_window({"hwnd": 13})

    assert screen_grab == [], "a covered window must fail honestly, not show whatever is on top"


def test_the_screen_grab_is_used_when_the_window_is_on_top(windows_env, screen_grab, monkeypatch):
    monkeypatch.setattr(cw, "_grab_window_printwindow", lambda source: _black())
    monkeypatch.setattr(cw, "_grab_window_thumbnail", lambda source: _black())
    monkeypatch.setattr(cw, "_window_is_on_top", lambda hwnd: True)
    monkeypatch.setattr(cw, "_window_rect", lambda hwnd: (5, 6, 105, 106))

    img = cw._grab_window({"hwnd": 14})

    assert screen_grab == [((5, 6, 105, 106), {"all_screens": True})], "an unobstructed window may be grabbed from the screen"
    assert _brightness(img) > 50
    assert cw._GRAB_STATE.method == "screen"


def test_a_monitor_grab_covers_the_whole_virtual_screen(screen_grab):
    """Pillow's default bbox grab only captures the PRIMARY display: a bbox on a second
    monitor (negative-origin coordinates) comes back solid black. The monitor grab — the
    video-link watch's grab — must ask for all screens."""
    img = cw._grab_monitor({"x": -1920, "y": 0, "width": 640, "height": 360})

    assert img is not None
    assert screen_grab == [((-1920, 0, -1280, 360), {"all_screens": True})]
    assert cw._GRAB_STATE.method == "monitor"


def test_a_minimized_window_goes_straight_to_the_thumbnail(windows_env, monkeypatch):
    """A minimized window has no pixels of its own — DWM keeps its last frame."""
    windows_env.is_iconic = True
    monkeypatch.setattr(cw, "_grab_window_printwindow", lambda source: pytest.fail("no PrintWindow for minimized"))
    monkeypatch.setattr(cw, "_grab_window_thumbnail", lambda source: _content())

    img = cw._grab_window({"hwnd": 15})

    assert _brightness(img) > 50


def test_the_dwm_properties_match_the_win32_layout():
    """dwFlags first, and NO dwSize/fMask member — inventing them misaligns every later field."""
    assert [name for name, _ in cw._DWM_THUMBNAIL_PROPERTIES._fields_] == [
        "dwFlags",
        "rctDestination",
        "rctSource",
        "opacity",
        "fVisible",
        "fSourceClientAreaOnly",
    ]
    assert cw.TNP_RECTDESTINATION == 0x1 and cw.TNP_VISIBLE == 0x8


def test_a_lost_thumbnail_host_is_rebuilt(monkeypatch):
    """A cached host handle outlives its window (a crashed thread, a session change).

    Keeping the stale handle would make every later minimized-window thumbnail fail for the life
    of the process, so the host is validated and replaced.
    """
    from types import SimpleNamespace

    created: list[tuple] = []
    user32 = SimpleNamespace(
        IsWindow=lambda hwnd: False,  # the cached window is gone
        CreateWindowExW=lambda *args: (created.append(args), 4242)[1],
        ShowWindow=lambda hwnd, cmd: 1,
    )
    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(user32=user32, gdi32=SimpleNamespace(), kernel32=SimpleNamespace(GetLastError=lambda: 0)),
        raising=False,
    )
    monkeypatch.setattr(cw, "_THUMB_HOST", {"hwnd": 999, "size": (0, 0)})

    hwnd = cw._thumb_host(320, 180)

    assert hwnd == 4242, "the stale host handle was reused"
    assert created, "no replacement window was created"
    assert cw._THUMB_HOST["hwnd"] == 4242


def test_a_live_thumbnail_host_is_reused(monkeypatch):
    """The normal path must not rebuild the host on every capture."""
    from types import SimpleNamespace

    created: list[tuple] = []
    user32 = SimpleNamespace(
        IsWindow=lambda hwnd: True,
        CreateWindowExW=lambda *args: (created.append(args), 4242)[1],
        ShowWindow=lambda hwnd, cmd: 1,
    )
    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(user32=user32, gdi32=SimpleNamespace(), kernel32=SimpleNamespace(GetLastError=lambda: 0)),
        raising=False,
    )
    monkeypatch.setattr(cw, "_THUMB_HOST", {"hwnd": 999, "size": (0, 0)})

    assert cw._thumb_host(320, 180) == 999
    assert created == [], "a live host must be reused"


def test_the_capture_surface_is_compatible_with_the_screen(monkeypatch):
    """The root cause of every black window frame: a memory DC's bitmap is 1bpp monochrome."""
    screen, memory_dc = object(), object()
    calls: dict[str, object] = {}

    class _GDI:
        def CreateCompatibleDC(self, source):
            calls["dc_source"] = source
            return memory_dc

        def CreateCompatibleBitmap(self, source, width, height):
            calls["bmp_source"] = source
            calls["size"] = (width, height)
            return object()

        def SelectObject(self, hdc, hbmp):
            return None

        def DeleteObject(self, obj):
            return None

        def DeleteDC(self, dc):
            return None

    user32 = SimpleNamespace(GetDC=lambda hwnd: screen, ReleaseDC=lambda hwnd, dc: None)
    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(user32=user32, gdi32=_GDI(), kernel32=SimpleNamespace()),
        raising=False,
    )

    with cw._CaptureBitmap(320, 180) as surface:
        assert (surface.width, surface.height) == (320, 180)

    assert calls["bmp_source"] is screen, (
        "the bitmap must be created from the SCREEN dc — a memory DC's compatible bitmap is "
        "monochrome and every capture reads back black"
    )
    assert calls["size"] == (320, 180)


# ── A covered window playing a video (on-demand still peek) ───────────────────────────────────
# Chromium (Chrome, Edge, Vivaldi, Electron apps) stops painting an occluded window, so a
# covered browser playing YouTube prints its frozen last frame — the blurred ambient backdrop —
# through every capture API (PrintWindow, DWM thumbnail, WGC). An on-demand still therefore
# reveals the window for a moment WITHOUT activation, grabs once it repaints, and puts it back
# beneath the window that covered it. These tests pin that dance, the restore, and the fallback.


def _frozen_frame() -> Image.Image:
    """A still, dark page-like frame — what a covered browser keeps serving."""
    img = Image.new("RGB", (16, 12), (18, 18, 22))
    img.putpixel((3, 4), (70, 70, 80))
    return img


def _peek_win32(monkeypatch, calls: list, *, above: int = 77):
    def SetWindowPos(*args):
        calls.append(args)

    def GetWindow(hwnd, cmd):
        return above

    user32 = SimpleNamespace(
        IsWindow=lambda handle: True,
        IsIconic=lambda handle: False,
        SetWindowPos=SetWindowPos,
        GetWindow=GetWindow,
        SetForegroundWindow=lambda handle: pytest.fail("a peek must never activate the window"),
    )
    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(user32=user32, gdi32=SimpleNamespace(), kernel32=SimpleNamespace()),
        raising=False,
    )
    monkeypatch.setattr(cw, "_is_blank", _is_blank)
    return user32


def test_an_on_demand_still_peeks_a_covered_window(monkeypatch):
    """The covered browser serves its frozen frame, then repaints once it is revealed: the still
    must return the LIVE frame and restore the window under the one that covered it."""
    calls: list = []
    _peek_win32(monkeypatch, calls)
    monkeypatch.setattr(cw, "_window_is_on_top", lambda hwnd: False)
    state = {"n": 0}

    def printwindow(source):
        state["n"] += 1
        return _frozen_frame() if state["n"] < 3 else _content()

    monkeypatch.setattr(cw, "_grab_window_printwindow", printwindow)
    monkeypatch.setattr(cw, "_grab", lambda source: pytest.fail("the peek answered it — no plain grab"))

    img = cw.grab_highres({"hwnd": 21, "kind": "window"})

    assert _brightness(img) > 50, "the frozen/blurred frame was returned instead of the live one"
    assert cw._GRAB_STATE.method == "revealed"
    assert len(calls) == 2, "raise, then restore — nothing else"
    assert calls[0][0].value == 21 and calls[0][1].value is None, "raise to the TOP of the z-order"
    assert calls[0][6] & 0x0010, "SWP_NOACTIVATE: the peek must never steal focus"
    assert calls[0][6] & 0x0001 and calls[0][6] & 0x0002, "no move, no resize"
    assert calls[1][1].value == 77, "restored directly beneath the window that covered it"
    assert calls[1][6] & 0x0010, "the restore must not activate either"


def test_a_visible_window_is_not_peeked(monkeypatch):
    """A visible window already paints live frames — no reveal, no z-order churn."""
    calls: list = []
    _peek_win32(monkeypatch, calls)
    monkeypatch.setattr(cw, "_window_is_on_top", lambda hwnd: True)
    monkeypatch.setattr(cw, "_grab_window_printwindow", lambda source: pytest.fail("no peek expected"))
    monkeypatch.setattr(cw, "_grab", lambda source: _content())

    img = cw.grab_covered({"hwnd": 22, "kind": "window"})

    assert _brightness(img) > 50 and calls == []


def test_a_covered_window_that_never_repaints_returns_its_own_frame(monkeypatch):
    """Static content behind other windows has nothing fresher to show: the peek times out,
    returns the window's own frame, and still puts the window back."""
    calls: list = []
    _peek_win32(monkeypatch, calls)
    monkeypatch.setattr(cw, "_window_is_on_top", lambda hwnd: False)
    monkeypatch.setattr(cw, "_grab_window_printwindow", lambda source: _frozen_frame())

    img = cw._grab_window_peeked({"hwnd": 23, "kind": "window"}, timeout=0.08)

    assert img.size == (16, 12), "the frozen frame itself is the honest answer"
    assert len(calls) == 2 and calls[1][1].value == 77


def test_a_failed_peek_restores_the_window_and_falls_back(monkeypatch):
    """A peek that cannot print at all must raise out of the peek, restore the z-order in a
    finally, and leave grab_covered on the plain grab."""
    calls: list = []
    _peek_win32(monkeypatch, calls)
    monkeypatch.setattr(cw, "_window_is_on_top", lambda hwnd: False)

    def broken(source):
        raise RuntimeError("PrintWindow failed")

    monkeypatch.setattr(cw, "_grab_window_printwindow", broken)
    with pytest.raises(RuntimeError):
        cw._grab_window_peeked({"hwnd": 24, "kind": "window"}, timeout=0.05)
    assert len(calls) == 2 and calls[1][1].value == 77, "a failed peek still put the window back"

    monkeypatch.setattr(cw, "_grab_window_peeked", broken)
    monkeypatch.setattr(cw, "_grab", lambda source: _content())
    img = cw.grab_covered({"hwnd": 24, "kind": "window"})
    assert _brightness(img) > 50, "the plain grab is the fallback"


# ── video-link ROI: the host window's OWN pixels, cropped to the player ─────────────────────


def _roi_frame(width: int = 400, height: int = 300, size=None) -> Image.Image:
    """A synthetic host-window frame: dark everywhere, a bright 'player' block at (100..300, 100..200)."""
    img = Image.new("RGB", size or (width, height), (10, 20, 30))
    sx = img.width / width
    sy = img.height / height
    for x in range(int(100 * sx), int(300 * sx)):
        for y in range(int(100 * sy), int(200 * sy)):
            img.putpixel((x, y), (200, 50, 90))
    return img


def test_a_window_roi_is_cropped_from_the_host_windows_own_pixels(windows_env, screen_grab, monkeypatch):
    """The player's ROI is cut out of the HOST window's frame, never grabbed off the screen:
    a window lying over the player can then never appear under the video-only prompt."""
    asked: list[dict] = []
    monkeypatch.setattr(
        cw, "_grab_window", lambda source: asked.append(source) or _roi_frame()
    )
    monkeypatch.setattr(cw, "_window_rect", lambda hwnd: (1000, 500, 1400, 800))
    cw._GRAB_STATE.method = ""  # frame-mapped path (thumbnail / screen fallback)

    roi = cw.grab_window_roi(77, {"x": 1050, "y": 600, "width": 200, "height": 100})

    assert asked == [{"kind": "window", "hwnd": 77}]
    assert screen_grab == [], "the screen is never consulted for a hosted link"
    assert roi.size == (200, 100)
    # the ROI spans pixels 50..250 horizontally: its left edge lies on the dark surround and
    # its right edge inside the bright block — proving the crop is offset into the window image
    assert roi.getpixel((0, 0)) == (10, 20, 30)
    assert roi.getpixel((199, 99)) == (200, 50, 90)


def test_a_printwindow_roi_is_mapped_from_the_raw_window_rect_not_the_dwm_frame(
    windows_env, monkeypatch
):
    """PrintWindow paints from the RAW window rect (invisible resize borders included) at 1:1,
    while the DWM frame is inset from it. On a maximized window (measured: GetWindowRect starts
    at -12,-12, frame at 0,0) mapping from the frame shifts the ROI by 12 px. The bitmap is
    sized to the frame, so the crop is clamped to the pixels the bitmap holds."""
    block = Image.new("RGB", (400, 300), (10, 20, 30))
    for x in range(100, 300):
        for y in range(100, 200):
            block.putpixel((x, y), (200, 50, 90))  # bright block in BITMAP coordinates
    monkeypatch.setattr(cw, "_grab_window", lambda source: block)
    cw._GRAB_STATE.method = "printwindow"
    monkeypatch.setattr(cw, "_window_rect", lambda hwnd: (0, 0, 400, 300))
    monkeypatch.setattr(cw, "_window_rect_raw", lambda hwnd: (-12, -12, 412, 308))

    # screen rect (100,100)-(300,200) is bitmap (112,112)-(312,212) with the raw origin -12
    roi = cw.grab_window_roi(77, {"x": 100, "y": 100, "width": 200, "height": 100})

    assert roi.size == (200, 100)
    assert roi.getpixel((0, 0)) == (200, 50, 90), "bitmap row 112 is inside the block (100..200)"
    assert roi.getpixel((0, 99)) == (10, 20, 30), (
        "bitmap row 211 is past the block: the ROI is shifted by the raw origin; "
        "a frame-origin mapping would end at bitmap row 200"
    )


def test_a_window_roi_maps_a_downscaled_thumbnail_back_to_screen_coords(windows_env, monkeypatch):
    """The thumbnail capture is capped in size; the ROI must be mapped through the same scale."""
    monkeypatch.setattr(
        cw, "_grab_window", lambda source: _roi_frame(400, 300, size=(200, 150))
    )
    monkeypatch.setattr(cw, "_window_rect", lambda hwnd: (1000, 500, 1400, 800))
    cw._GRAB_STATE.method = "thumbnail"

    roi = cw.grab_window_roi(77, {"x": 1100, "y": 600, "width": 200, "height": 100})

    assert roi.size == (100, 50), "half-scale window image → half-scale ROI"
    assert roi.getpixel((0, 0)) == (200, 50, 90)


def test_a_window_roi_uses_the_restored_geometry_of_a_minimized_host(windows_env, monkeypatch):
    """A minimized host serves its frozen last frame; its geometry is the restored rect."""
    windows_env.is_iconic = True
    monkeypatch.setattr(cw, "_grab_window", lambda source: _roi_frame())
    monkeypatch.setattr(cw, "_window_rect", lambda hwnd: None)
    monkeypatch.setattr(cw, "_restored_rect", lambda hwnd: (1000, 500, 1400, 800))

    roi = cw.grab_window_roi(77, {"x": 1100, "y": 600, "width": 200, "height": 100})

    assert roi.size == (200, 100) and roi.getpixel((50, 50)) == (200, 50, 90)


def test_a_window_roi_off_its_host_window_is_refused(windows_env, monkeypatch):
    """The player moved out of the host window: refuse rather than crop a wrong region."""
    monkeypatch.setattr(cw, "_grab_window", lambda source: _roi_frame())
    monkeypatch.setattr(cw, "_window_rect", lambda hwnd: (1000, 500, 1400, 800))

    with pytest.raises(cw._SourceGone):
        cw.grab_window_roi(77, {"x": 2000, "y": 900, "width": 200, "height": 100})


def _fake_windows(monkeypatch, entries, *, top=0, top_rect=None):
    monkeypatch.setattr(cw, "list_windows", lambda limit=150: entries)
    monkeypatch.setattr(cw, "_window_rect", lambda hwnd: top_rect)
    user32 = SimpleNamespace(
        WindowFromPoint=lambda pt: top or 0,
        GetAncestor=lambda handle, flag: top or 0,
    )
    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(user32=user32, gdi32=SimpleNamespace(), kernel32=SimpleNamespace()),
        raising=False,
    )


def test_resolve_link_host_finds_the_hermes_window_holding_the_player(monkeypatch):
    entries = [
        {"hwnd": 11, "x": 0, "y": 0, "width": 3840, "height": 2160, "exe": "chrome.exe"},
        {"hwnd": 22, "x": 0, "y": 0, "width": 3840, "height": 2069, "exe": "Hermes Agent.exe"},
    ]
    _fake_windows(monkeypatch, entries)

    assert cw.resolve_link_host({"x": 1200, "y": 300, "width": 960, "height": 540}) == 22


def test_resolve_link_host_prefers_the_smallest_hermes_window_containing_the_rect(monkeypatch):
    entries = [
        {"hwnd": 22, "x": 0, "y": 0, "width": 3840, "height": 2069, "exe": "Hermes Agent.exe"},
        {"hwnd": 33, "x": 1000, "y": 200, "width": 1800, "height": 900, "exe": "Hermes Agent.exe"},
    ]
    _fake_windows(monkeypatch, entries)

    assert cw.resolve_link_host({"x": 1200, "y": 300, "width": 960, "height": 540}) == 33


def test_resolve_link_host_ignores_a_mere_overlap_and_falls_back_to_the_top_window(monkeypatch):
    """A window that only partly overlaps the rect is not the host (90% cover required); the
    fallback is the top-most root window at the rect's centre, only when it contains the rect."""
    entries = [
        {"hwnd": 44, "x": 0, "y": 0, "width": 1300, "height": 400, "exe": "Hermes Agent.exe"},
    ]
    _fake_windows(monkeypatch, entries, top=55, top_rect=(0, 0, 3840, 2160))

    assert cw.resolve_link_host({"x": 1200, "y": 300, "width": 960, "height": 540}) == 55

    _fake_windows(monkeypatch, entries, top=55, top_rect=(0, 0, 1500, 700))
    assert cw.resolve_link_host({"x": 1200, "y": 300, "width": 960, "height": 540}) == 0
