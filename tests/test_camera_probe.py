"""A camera probe opens hardware only — a software camera waits until it is picked.

Measured on this host: opening Phone Link's virtual camera (index 1, the S23 Ultra) starts the
phone's stream and pops the ``CrossDeviceStreamingHost.exe`` window, and releasing the device
closes it again. The probe wave opens every index it can, so a picker refresh popped the phone's
window. These cases pin the policy with no camera, driver or ffmpeg in the loop: the enumeration
is a literal, cv2 is a fake that records the indices it was asked to open, and every state file
is redirected to a throwaway directory.
"""
from __future__ import annotations

import importlib.util
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(PLUGIN_DIR / "dashboard"))  # capture_windows imports its siblings


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cw = _load("peripheral_vision_backend_half_camera_probe", PLUGIN_DIR / "dashboard" / "capture_windows.py")

# What this host enumerates, in the order ffmpeg prints it: one real camera, then software devices.
HARDWARE = {"name": "HD Pro Webcam C920", "moniker": "@device_pnp_\\\\?\\usb#vid_046d&pid_082d#7&1361c34f&4&0000"}
PHONE = {"name": "J's S23 Ultra (Windows Virtual Camera)", "moniker": "@device_sw_{860BB310-...}\\{fcebba03-...}"}
VIRTUAL = {"name": "Meta Quest 3", "moniker": "@device_sw_{860BB310-...}\\{0FEDCBA9-...}"}


class _Frame:
    shape = (480, 640, 3)


def _fake_cv2(opened: list[int], failing: set[int] = frozenset()) -> types.ModuleType:
    module = types.ModuleType("cv2")

    class _Capture:
        def __init__(self, index=0, backend=0):
            opened.append(int(index))
            self.index = int(index)
            self._failing = int(index) in failing

        def isOpened(self):
            return not self._failing

        def read(self):
            if self._failing:
                return False, None
            return True, _Frame()

        def get(self, prop):
            return 640 if prop == module.CAP_PROP_FRAME_WIDTH else 480

        def release(self):
            return None

    module.VideoCapture = _Capture
    module.CAP_DSHOW = 700
    module.CAP_PROP_FRAME_WIDTH = "w"
    module.CAP_PROP_FRAME_HEIGHT = "h"
    module.CAP_PROP_FOURCC = "f"
    module.VideoWriter_fourcc = lambda *args: 0
    return module


@pytest.fixture()
def probe(tmp_path, monkeypatch) -> list[int]:
    """Run a hermetic probe and hand back the camera indices it opened."""
    opened: list[int] = []
    monkeypatch.setitem(sys.modules, "cv2", _fake_cv2(opened))
    monkeypatch.setattr(cw, "CAMERA_CACHE_PATH", tmp_path / "cameras.json")
    monkeypatch.setattr(cw, "CAMERA_MODES_PATH", tmp_path / "camera_modes.json")
    monkeypatch.setattr(cw, "CAMERA_MAX_INDEX", 4)
    monkeypatch.setattr(cw, "CAMERA_PROBE_ALL", False)
    monkeypatch.setattr(cw, "_CAMERA_MODES_LOADED", False)
    monkeypatch.setattr(cw, "_CAMERA_MODES", {})
    monkeypatch.setattr(cw, "_CAMERA_NAMES", None)
    monkeypatch.setattr(cw, "_CAMERA_DEVICES", None)
    monkeypatch.setattr(cw, "_CAMERA_CACHE", {"devices": [], "at": 0.0, "probing": True, "thread": None})
    monkeypatch.setattr(cw, "_CAM_HANDLE", {"cap": None, "index": -1})
    # Windows' device list is a host fact, and asking for it is a PowerShell shell-out (3.7 s
    # cold). Stub the QUERY, never the classification built on it: the fixture says "no device by
    # that name" — the ambiguous-filter case — and tests that need a known device override this.
    monkeypatch.setattr(cw, "_windows_device_names", lambda: set())
    # Module-level caches: a name set or verdict left over from another test would shadow the stub.
    monkeypatch.setattr(cw, "_PNP_NAMES_CACHE", {"at": 0.0, "names": None})
    monkeypatch.setattr(cw, "_PNP_VERDICT_CACHE", {})
    return opened


@pytest.fixture()
def enumerate_devices(monkeypatch):
    def _enumerate(*devices: dict[str, str]) -> None:
        monkeypatch.setattr(cw, "_CAMERA_DEVICES", list(devices))
        monkeypatch.setattr(cw, "_CAMERA_NAMES", [device["name"] for device in devices])

    return _enumerate


def _entries() -> dict[int, dict]:
    return {int(device["index"]): device for device in cw._CAMERA_CACHE["devices"]}


def test_a_probe_opens_hardware_and_leaves_software_alone(probe, enumerate_devices):
    enumerate_devices(HARDWARE, PHONE, VIRTUAL)
    cw._probe_cameras(5.0)

    # Index 3 was never printed by ffmpeg, so it is unknown and still probed — the policy never
    # hides a camera it cannot classify.
    assert probe == [0, 3], "a probe must open hardware only"
    entries = _entries()
    assert entries[0]["readable"] is True
    assert (entries[0]["width"], entries[0]["height"]) == (640, 480)
    # The phone keeps its row — it is simply never opened to build one.
    assert entries[1]["label"] == PHONE["name"]
    assert entries[1]["badge"] == "virtual"
    assert entries[1]["quiet"] is True
    assert "readable" not in entries[1], "nobody opened it, so nothing may claim it is unreadable"


def test_a_quiet_row_carries_the_remembered_size(probe, enumerate_devices):
    enumerate_devices(HARDWARE, PHONE)
    cw._CAMERA_MODES[1] = (1280, 720)
    cw._CAMERA_CACHE["devices"] = [{"id": "camera-1", "index": 1, "readable": False}]
    cw._probe_cameras(5.0)

    entry = _entries()[1]
    assert (entry["width"], entry["height"]) == (1280, 720), "the mode it settled on last time"


def test_a_busy_camera_row_states_the_negotiated_mode(probe, enumerate_devices, monkeypatch):
    """A row carried forward because the camera was busy must not keep the driver's default size.

    This is the reported case: the watch holds the camera, so the probe cannot open it and the row
    is carried from cache — 640x480 — while the watch is capturing 2304x1536.
    """
    import sys

    enumerate_devices(HARDWARE)
    cw._CAMERA_MODES[0] = (2304, 1536)
    cw._CAMERA_CACHE["devices"] = [
        {
            "id": "camera-0",
            "kind": "camera",
            "index": 0,
            "label": "HD Pro Webcam C920",
            "name": "HD Pro Webcam C920",
            "width": 640,
            "height": 480,
            "readable": True,
        }
    ]
    monkeypatch.setitem(sys.modules, "cv2", _fake_cv2(probe, failing={0}))
    cw._probe_cameras(5.0)

    row = _entries()[0]
    assert (row["width"], row["height"]) == (2304, 1536), f"the carried row said {row['width']}x{row['height']}"


def test_a_probed_camera_reports_the_mode_a_watch_will_use(probe, enumerate_devices):
    """The probe's open sees the driver default; a watch negotiates and remembers a bigger mode.

    The row is what the user reads before picking, so it must describe what watching delivers —
    the C920 reported 640x480 in the picker while its watch captured 2304x1536.
    """
    enumerate_devices(HARDWARE)
    cw._CAMERA_MODES[0] = (2304, 1536)
    cw._probe_cameras(5.0)

    row = _entries()[0]
    assert (row["width"], row["height"]) == (2304, 1536), f"row said {row['width']}x{row['height']}"


def test_without_a_remembered_mode_the_measured_size_stands(probe, enumerate_devices):
    """Nothing negotiated yet → the size the probe actually measured is still the honest answer."""
    enumerate_devices(HARDWARE)
    cw._probe_cameras(5.0)

    row = _entries()[0]
    assert (row["width"], row["height"]) == (640, 480)


def test_a_resolution_cap_bounds_the_mode_ladder(probe, monkeypatch):
    """PV_CAMERA_MAX_WIDTH keeps a watch off the biggest modes.

    Those pixels are downscaled again for the model's intake, so a big mode can buy nothing but
    camera time — the C920 here delivers 2304x1536 at roughly half a second a frame.
    """
    monkeypatch.setattr(cw, "CAMERA_MAX_WIDTH", 0)
    assert cw._camera_modes_to_try() == cw.CAMERA_MODES, "unset keeps the old ladder"
    monkeypatch.setattr(cw, "CAMERA_MAX_WIDTH", 1920)
    assert cw._camera_modes_to_try() == ((1920, 1080), (1280, 720))
    monkeypatch.setattr(cw, "CAMERA_MAX_WIDTH", 1280)
    assert cw._camera_modes_to_try() == ((1280, 720),)
    monkeypatch.setattr(cw, "CAMERA_MAX_WIDTH", 800)
    assert cw._camera_modes_to_try() == (), "no rung fits the cap: the camera keeps its own mode"


def test_a_capped_watch_never_asks_for_a_bigger_mode(probe, monkeypatch):
    """The negotiation honours the cap — including a remembered mode above it."""
    asked: list[int] = []

    class _Cap:
        def set(self, prop, value):
            if prop == "w":
                asked.append(int(value))
            return True

        def read(self):
            return False, None  # no frame, so the delivered size stays unknown

    monkeypatch.setattr(cw, "CAMERA_MAX_WIDTH", 1280)
    monkeypatch.setattr(cw, "_CAMERA_MODES", {0: (2304, 1536)})
    monkeypatch.setattr(cw, "_CAMERA_MODES_LOADED", True)

    cw._configure_camera_capture(_Cap(), 0)

    assert asked == [1280], f"the cap was not honoured: asked for {asked}"


def test_a_remembered_mode_above_the_cap_is_not_advertised(probe, monkeypatch):
    """A row must not promise a size the capped watch will not use."""
    monkeypatch.setattr(cw, "_CAMERA_MODES", {0: (2304, 1536)})
    monkeypatch.setattr(cw, "_CAMERA_MODES_LOADED", True)

    monkeypatch.setattr(cw, "CAMERA_MAX_WIDTH", 1280)
    assert cw._size_with_remembered_mode(0, 640, 480) == (640, 480)

    monkeypatch.setattr(cw, "CAMERA_MAX_WIDTH", 0)
    assert cw._size_with_remembered_mode(0, 640, 480) == (2304, 1536)


def test_a_typo_in_an_int_knob_does_not_break_the_backend(probe, monkeypatch):
    """A bad PV_CAMERA_* value used to raise at import, taking the whole backend down with it."""
    monkeypatch.setenv("PV_CAMERA_MAX_WIDTH", "wide")
    assert cw._env_int("PV_CAMERA_MAX_WIDTH", 0) == 0
    monkeypatch.setenv("PV_CAMERA_MAX_WIDTH", "1280")
    assert cw._env_int("PV_CAMERA_MAX_WIDTH", 0) == 1280
    monkeypatch.delenv("PV_CAMERA_MAX_WIDTH", raising=False)
    assert cw._env_int("PV_CAMERA_MAX_WIDTH", 7) == 7


def test_the_windows_device_query_is_memoised_per_name(probe, monkeypatch):
    """The lookup behind the CLSID tiebreaker is a PowerShell shell-out — 3.7 s cold, measured.

    `/preview` consults it per camera row, so a repeat must not pay for it again while the name
    set stands.
    """
    calls: list[str] = []

    def fake_names():
        calls.append("query")
        return {"hd pro webcam c920"}

    monkeypatch.setattr(cw, "_windows_device_names", fake_names)
    cw._PNP_VERDICT_CACHE.clear()

    assert cw._windows_knows_device("HD Pro Webcam C920") is True
    assert cw._windows_knows_device("HD Pro Webcam C920") is True
    assert calls == ["query"], "the same device asked twice must not re-query Windows"

    assert cw._windows_knows_device("HD Webcam T750") is False
    assert calls == ["query", "query"], "a different device still needs its own answer"

    cw._PNP_VERDICT_CACHE.clear()
    assert cw._windows_knows_device("HD Pro Webcam C920") is True
    assert len(calls) == 3, "a cleared cache must re-query"


def test_an_unknown_answer_never_hides_a_camera(probe, monkeypatch):
    """A failed query resolves toward showing the camera — hiding a real one is the worse mistake."""
    monkeypatch.setattr(cw, "_windows_device_names", lambda: None)
    cw._PNP_VERDICT_CACHE.clear()
    assert cw._windows_knows_device("Some Camera") is True


def test_a_software_filter_that_will_not_open_is_hidden_not_listed(probe, enumerate_devices, monkeypatch):
    """A software-shaped device the probe cannot read is a stale filter, not a pickable camera.

    This host advertises "HD Webcam T750" (a DirectShow filter with no device in Windows) whose
    name carries none of the virtual hints, so it was probed, failed, and still landed in the
    picker as a dead webcam.
    """
    import sys

    enumerate_devices({"name": "HD Webcam T750", "moniker": "@device_sw_{860BB310-5D01-11D0-BD3B-00A0C911CE86}#{A3FCE0F5}"})
    monkeypatch.setitem(sys.modules, "cv2", _fake_cv2(probe, failing={0}))
    cw._probe_cameras(5.0)

    row = _entries()[0]
    assert row.get("quiet") is True, f"a dead software filter must be hidden by default, got {row}"
    assert row.get("readable") is None, "nobody read it, so nothing may claim it is unreadable"


def test_real_hardware_that_will_not_open_stays_listed(probe, enumerate_devices, monkeypatch):
    """Hardware that fails to open is still hardware — it may be held by another app."""
    import sys

    enumerate_devices(HARDWARE)
    monkeypatch.setitem(sys.modules, "cv2", _fake_cv2(probe, failing={0}))
    cw._probe_cameras(5.0)

    row = _entries()[0]
    assert not row.get("quiet"), "a USB camera must not be hidden because one read failed"
    assert row.get("readable") is False


def test_a_device_windows_knows_is_still_a_camera(probe, enumerate_devices, monkeypatch):
    """The bare-CLSID shape is ambiguous, so Windows' own device list decides it.

    A real webcam reports it (this host's C920 did) and so can a filter an application installed;
    a name Windows has a device for is real hardware and must be probed and listed.
    """
    monkeypatch.setattr(cw, "_windows_device_names", lambda: {"hd pro webcam c920"})
    enumerate_devices(
        {"name": "HD Pro Webcam C920", "moniker": "@device_sw_{860BB310-5D01-11D0-BD3B-00A0C911CE86}#{A3FCE0F5}"}
    )
    cw._probe_cameras(5.0)

    row = _entries()[0]
    assert not row.get("quiet"), "a device Windows knows must not be hidden behind the toggle"
    assert row.get("readable") is True


def test_remembered_state_follows_the_device_not_the_position(probe, enumerate_devices):
    """A DirectShow index is a position in a list that shifts — memory must key on the device.

    This host's phone camera comes and goes, so index 0 is sometimes the phone's virtual camera
    and sometimes something else. An index-keyed lookup hands the previous occupant's "readable"
    claim and size to whatever lands there next.
    """
    cw._CAMERA_CACHE["devices"] = [
        {
            "id": "camera-0",
            "index": 0,
            "name": "J's S23 Ultra (Windows Virtual Camera)",
            "label": "J's S23 Ultra (Windows Virtual Camera)",
            "readable": True,
            "width": 2304,
            "height": 1536,
        }
    ]
    enumerate_devices(
        {"name": "Meta Quest 3", "moniker": "@device_sw_{860BB310-5D01-11D0-BD3B-00A0C911CE86}#{0FEDCBA9}"}
    )
    cw._probe_cameras(5.0)

    row = _entries()[0]
    assert row.get("quiet") is True
    assert row.get("readable") is None, "a different device inherited the phone camera's claim"
    assert (row.get("width"), row.get("height")) != (2304, 1536), "it inherited its size too"


def test_a_previous_readable_is_carried_forward(probe, enumerate_devices):
    enumerate_devices(HARDWARE, PHONE)
    cw._CAMERA_CACHE["devices"] = [{"id": "camera-1", "index": 1, "readable": True}]
    cw._probe_cameras(5.0)

    assert _entries()[1]["readable"] is True


def test_the_escape_hatch_probes_software_cameras_again(probe, enumerate_devices, monkeypatch):
    enumerate_devices(HARDWARE, PHONE)
    monkeypatch.setattr(cw, "CAMERA_PROBE_ALL", True)
    cw._probe_cameras(5.0)

    # Everything enumerated, plus the unknown tail: the hatch restores the old probe-everything.
    assert probe == [0, 1, 2, 3]


def test_a_name_alone_can_mark_a_virtual_camera(probe, enumerate_devices):
    """An ffmpeg that prints no alternative name still leaves the name to go on."""
    enumerate_devices(HARDWARE, {"name": "OBS Virtual Camera", "moniker": ""})
    cw._probe_cameras(5.0)

    assert probe == [0, 2, 3], "name-based quietness applies to index 1; the unknown tail probes"
    assert _entries()[1]["badge"] == "virtual"


def test_a_negative_index_is_never_answered_from_the_end_of_the_list(probe, enumerate_devices):
    """-1 is "unknown", never "the last camera".

    A caller computing the index with ``x or -1`` hands over -1 for camera 0; answering that
    from ``devices[-1]`` (a virtual device here) refuses a real webcam as if it were virtual.
    """
    enumerate_devices(HARDWARE, PHONE)
    assert cw._camera_is_quiet(-1) is False, "an out-of-range index must not wrap"


def test_no_enumeration_falls_back_to_probing_everything(probe, monkeypatch):
    """No ffmpeg (CI, a bare install) means no moniker: the old behaviour, never a silent skip.

    A fresh empty cache (the TTL has not expired) stands in for "this process has no
    enumeration"; otherwise a dev host with ffmpeg would simply re-enumerate."""
    monkeypatch.setattr(cw, "_CAMERA_DEVICES", [])
    monkeypatch.setattr(cw, "_CAMERA_NAMES", [])
    monkeypatch.setattr(cw, "_CAMERA_DEVICES_AT", time.time())
    cw._probe_cameras(5.0)

    assert probe == [0, 1, 2, 3]


# ── enumeration pairing, index coverage, probe seriality ────────────────────


# What this host's ffmpeg really prints: multi-pin devices carry several Alternative-name
# lines and the audio section adds more — 8 video names against 21 alt-name lines. Pairing
# by list length blanks every moniker (the bug), so the parse must walk line by line.
FFMPEG_OUT = "\n".join(
    [
        '[dshow @ 0000] "HD Pro Webcam C920" (video)',
        r'[dshow @ 0000]     Alternative name "@device_pnp_\\?\usb#vid_046d&pid_082d&mi_00#7&1361c34f&4&0000#{65e8773d-8f56-11d0-a3b9-00a0c9223196}\global"',
        '[dshow @ 0000] "J\'s S23 Ultra (Windows Virtual Camera)" (video)',
        r'[dshow @ 0000]     Alternative name "@device_pnp_\\?\swd#vcamdevapi#596a16296e6b1f4a9612b95e5c3890372f74bc1e05cd624cc9b2b503cbaed850#{65e8773d-8f56-11d0-a3b9-00a0c9223196}\{fcebba03-9d13-4c13-9940-cc84fcd132d1}"',
        '[dshow @ 0000] "Camera (NVIDIA Broadcast)" (video)',
        r'[dshow @ 0000]     Alternative name "@device_sw_{7BBFF097-B3FB-4B26-B685-7A998DE7CEAC}"',
        r'[dshow @ 0000]     Alternative name "@device_sw_{9C981851-EB4B-44A1-B10B-E1315C91F700}"',
        '[dshow @ 0000] "Microphone (USB)" (audio)',
        r'[dshow @ 0000]     Alternative name "@device_cm_{33D9A762-90C8-11D0-BD43-00A0C911CE86}\wave_{A3623370-9CFD-437F-886D-8A65FFE9E2D4}"',
    ]
)


def test_monikers_pair_to_their_device_despite_multi_pin_output(probe, monkeypatch):
    """Line-paired parse: audio lines and second pins must not blank or shift the monikers."""
    import shutil
    import subprocess

    monkeypatch.setattr(shutil, "which", lambda name: "ffmpeg" if name == "ffmpeg" else None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(stderr=FFMPEG_OUT, stdout=""))

    devices = cw._camera_devices()

    assert [d["name"] for d in devices] == [
        "HD Pro Webcam C920",
        "J's S23 Ultra (Windows Virtual Camera)",
        "Camera (NVIDIA Broadcast)",
    ]
    assert "usb#vid" in devices[0]["moniker"], "hardware keeps its PnP USB moniker"
    assert "swd#vcamdevapi" in devices[1]["moniker"], "Phone Link's software device keeps its own"
    assert devices[2]["moniker"].startswith("@device_sw_"), "first alternative name wins"
    # …and the classification rides on those monikers:
    assert cw._camera_is_quiet(0) is False  # USB hardware → probed
    assert cw._camera_is_quiet(1) is True  # PnP-shaped but software → never opened
    assert cw._camera_is_quiet(2) is True  # DirectShow filter → never opened


def test_probe_covers_every_enumerated_camera(probe, enumerate_devices):
    """Cameras past CAMERA_MAX_INDEX still reach the picker (this host has 8, ceiling was 4)."""
    enumerate_devices(
        *[
            {"name": f"Cam {i}", "moniker": f"@device_pnp_\\\\?\\usb#vid_{i:04x}"}
            for i in range(6)
        ]
    )
    cw._probe_cameras(5.0)

    assert probe == [0, 1, 2, 3, 4, 5], "index 5 is beyond the old ceiling but enumerated"


def test_probes_open_one_camera_at_a_time(probe, enumerate_devices, monkeypatch):
    """Concurrent DSHOW opens fail (measured on this host) — the probe must serialize them."""
    import sys
    import time as _time

    state = {"live": 0, "peak": 0}
    module = types.ModuleType("cv2")

    class _Capture:
        def __init__(self, index=0, backend=0):
            state["live"] += 1
            state["peak"] = max(state["peak"], state["live"])
            self.index = int(index)
            _time.sleep(0.02)  # widen any race window a regression would create

        def read(self):
            return True, _Frame()

        def get(self, prop):
            return 640 if prop == module.CAP_PROP_FRAME_WIDTH else 480

        def release(self):
            state["live"] -= 1

    module.VideoCapture = _Capture
    module.CAP_DSHOW = 700
    module.CAP_PROP_FRAME_WIDTH = "w"
    module.CAP_PROP_FRAME_HEIGHT = "h"
    module.CAP_PROP_FOURCC = "f"
    module.VideoWriter_fourcc = lambda *args: 0
    monkeypatch.setitem(sys.modules, "cv2", module)

    enumerate_devices(
        *[
            {"name": f"Cam {i}", "moniker": f"@device_pnp_\\\\?\\usb#vid_{i:04x}"}
            for i in range(3)
        ]
    )
    cw._probe_cameras(5.0)

    assert state["peak"] == 1, f"two cameras were open at once (peak {state['peak']})"


def test_a_black_warmup_frame_is_not_returned(probe):
    """A DSHOW camera hands over one black frame when the capture mode changes.

    Measured on this host: after the mode negotiation the first read came back mean=0.0 and the
    second was the real image. The watch treats two identical frames as "unchanged", so a black
    opener made every later tick skip and left its preview black.
    """

    class _Frame:
        def __init__(self, spread):
            self._spread = spread

        def std(self):
            return self._spread

    class _Cap:
        def __init__(self, frames):
            self._frames = list(frames)
            self.reads = 0

        def read(self):
            frame = self._frames[min(self.reads, len(self._frames) - 1)]
            self.reads += 1
            return True, frame

    cap = _Cap([_Frame(0.0), _Frame(48.0)])
    ok, frame = cw._read_live_frame(cap, attempts=5, pause=0.0)

    assert ok is True
    assert frame.std() == 48.0, "the black warm-up frame was handed to the engine"
    assert cap.reads == 2, "it did not stop at the first frame with content"


def test_the_snapshot_preview_mode_sets_the_size_before_the_pixel_format(probe) -> None:
    """Measured on the C920: MJPG-first left a 1920x1080 request reading ~200 ms a frame while
    size-first-then-MJPG reads in ~30-50 ms — the snapshot preview path must use that order,
    and the watch's capture ladder keeps MJPG first."""
    order: list[str] = []

    class _Cap:
        def set(self, prop, value):
            order.append(prop)
            return True

        def read(self):
            return True, _Frame()

    got = cw._apply_camera_mode(_Cap(), 1920, 1080, fourcc_last=True)
    assert order == ["w", "h", "f"], order
    assert got == (640, 480)
    order.clear()
    cw._apply_camera_mode(_Cap(), 2304, 1536)
    assert order == ["f", "w", "h"], "the watch's ladder still sets the format first"


def test_a_snapshot_opened_camera_gets_the_fast_preview_mode(probe, monkeypatch) -> None:
    """Cold open with the snapshot hint → preview config (once; a held handle is not
    renegotiated). A cold open without it (the watch) keeps the full capture ladder."""
    calls: list[str] = []
    monkeypatch.setattr(
        cw, "_configure_camera_preview", lambda cap, index: calls.append("preview") or (1920, 1080)
    )
    monkeypatch.setattr(
        cw, "_configure_camera_capture", lambda cap, index: calls.append("capture") or (640, 480)
    )
    monkeypatch.setattr(cw, "_read_live_frame", lambda cap, **kw: (False, None))

    with pytest.raises(RuntimeError):
        cw._grab_camera({"id": "camera-0", "kind": "camera", "index": 0, "snap_preview": True})
    assert calls == ["preview"]

    with pytest.raises(RuntimeError):
        cw._grab_camera({"id": "camera-0", "kind": "camera", "index": 0, "snap_preview": True})
    assert calls == ["preview"], "a held-open handle is not renegotiated"
    cw.release_camera()

    with pytest.raises(RuntimeError):
        cw._grab_camera({"id": "camera-0", "kind": "camera", "index": 0})
    assert calls == ["preview", "capture"], "the watch's cold open keeps the full ladder"
    cw.release_camera()


def test_the_black_frame_check_samples_a_strided_view(probe) -> None:
    """std() over a full 1080p frame costs tens of milliseconds on every grab; the check
    reads an every-4th-pixel sample instead (a fake without slicing keeps its own std())."""

    class _Frame:
        def __init__(self):
            self.keys = []

        def __getitem__(self, key):
            self.keys.append(key)
            return self

        def std(self):
            return 48.0

    frame = _Frame()
    assert cw._frame_is_black(frame) is False
    assert frame.keys == [(slice(None, None, 4), slice(None, None, 4))]


def test_a_genuinely_dark_camera_still_returns_a_frame(probe):
    """Bounded retries: a camera in the dark must not make the grab hang or raise."""

    class _Frame:
        def std(self):
            return 0.0

    class _Cap:
        def __init__(self):
            self.reads = 0

        def read(self):
            self.reads += 1
            return True, _Frame()

    cap = _Cap()
    ok, frame = cw._read_live_frame(cap, attempts=3, pause=0.0)

    assert ok is True and frame is not None
    assert cap.reads == 3, "the attempts budget was not honoured"


def test_a_busy_camera_keeps_the_row_it_had_last_time(probe, enumerate_devices, monkeypatch):
    """A camera held by another app this round must not vanish from the picker."""
    import sys

    enumerate_devices(
        HARDWARE,
        {"name": "Second Cam", "moniker": "@device_pnp_\\\\?\\usb#vid_1111"},
    )
    cw._CAMERA_CACHE["devices"] = [
        {
            "id": "camera-1",
            "kind": "camera",
            "index": 1,
            "label": "Second Cam",
            "width": 1280,
            "height": 720,
            "readable": True,
            "badge": "camera",
            "default": False,
        }
    ]
    monkeypatch.setitem(sys.modules, "cv2", _fake_cv2(probe, failing={1}))
    cw._probe_cameras(5.0)

    entries = _entries()
    assert entries[0]["readable"] is True, "index 0 probed fresh"
    assert (entries[1]["width"], entries[1]["height"]) == (1280, 720), (
        "index 1 failed to open this round — it keeps the row it had instead of disappearing"
    )


def test_a_watched_camera_records_its_row_without_reopening(probe, enumerate_devices, monkeypatch):
    """The watch already reads camera 0 — record it from the held handle, never reopen it."""
    enumerate_devices(HARDWARE)

    class _Held:
        def get(self, prop):
            return 640 if prop == "w" else 480

    monkeypatch.setitem(cw._CAM_HANDLE, "cap", _Held())
    monkeypatch.setitem(cw._CAM_HANDLE, "index", 0)
    cw._probe_cameras(5.0)

    entries = _entries()
    assert 0 not in probe, "the held camera is read, never reopened"
    assert entries[0]["readable"] is True, "a camera the watch is reading works by definition"
    assert (entries[0]["width"], entries[0]["height"]) == (640, 480)


# --- High-resolution on-demand grab: restore a minimized window in the background ----------


def test_grab_highres_restores_a_minimized_window_behind_everything_and_minimizes_it_again(
    probe, monkeypatch
) -> None:
    """SW_SHOWNOACTIVATE (4) → SetWindowPos(HWND_BOTTOM, no-activate flags) → settle →
    PrintWindow at full size → SW_SHOWMINNOACTIVE (7) in the finally. Foreground is never
    touched: every call is the no-activate variant."""
    calls: list = []

    class _User32:
        def __init__(self):
            self.iconic = True

        def IsWindow(self, hwnd):
            return True

        def IsIconic(self, hwnd):
            return self.iconic

        def ShowWindow(self, hwnd, cmd):
            calls.append(("show", cmd))
            if cmd == 4:
                self.iconic = False
            elif cmd == 7:
                self.iconic = True
            return True

        def SetWindowPos(self, hwnd, after, x, y, cx, cy, flags):
            calls.append(("pos", after, flags))
            return True

    user = _User32()
    monkeypatch.setattr(
        cw,
        "ctypes",
        SimpleNamespace(windll=SimpleNamespace(user32=user), c_void_p=lambda value: ("void", value)),
    )
    monkeypatch.setattr(cw, "_restored_window_ready", lambda hwnd, timeout=2.5: calls.append(("settle",)) or True)
    sentinel = {"full": "size"}
    monkeypatch.setattr(
        cw, "_grab_window_printwindow", lambda source: calls.append(("print", source.get("hwnd"))) or sentinel
    )
    monkeypatch.setattr(cw, "_is_blank", lambda img: False)

    img = cw.grab_highres({"id": "window-77", "kind": "window", "hwnd": 77})
    assert img is sentinel
    assert calls == [
        ("show", 4),
        ("pos", ("void", 1), 0x0001 | 0x0002 | 0x0010 | 0x0200),
        ("settle",),
        ("print", 77),
        ("show", 7),
    ], calls
    assert user.iconic is True, "the window was left restored"


def test_grab_highres_falls_back_and_reminimizes_on_a_failed_grab(probe, monkeypatch) -> None:
    calls: list = []

    class _User32:
        def __init__(self):
            self.iconic = True

        def IsWindow(self, hwnd):
            return True

        def IsIconic(self, hwnd):
            return self.iconic

        def ShowWindow(self, hwnd, cmd):
            calls.append(("show", cmd))
            self.iconic = cmd == 7
            return True

        def SetWindowPos(self, *args):
            calls.append(("pos",))
            return True

    user = _User32()
    monkeypatch.setattr(
        cw,
        "ctypes",
        SimpleNamespace(windll=SimpleNamespace(user32=user), c_void_p=lambda value: ("void", value)),
    )
    monkeypatch.setattr(cw, "_restored_window_ready", lambda hwnd, timeout=2.5: True)

    def broken(source):
        raise RuntimeError("PrintWindow returned 0")

    monkeypatch.setattr(cw, "_grab_window_printwindow", broken)
    fallback = {"thumb": True}
    monkeypatch.setattr(cw, "_grab", lambda source: fallback)

    assert cw.grab_highres({"kind": "window", "hwnd": 77}) is fallback
    assert ("show", 7) in calls, "the finally must re-minimize even when the restored grab fails"
    assert ("show", 2) not in calls and ("show", 6) not in calls, "no activating ShowWindow variant"
    assert user.iconic is True


def test_grab_highres_does_not_restore_a_window_that_is_not_minimized(probe, monkeypatch) -> None:
    class _User32:
        def IsWindow(self, hwnd):
            return True

        def IsIconic(self, hwnd):
            return False

        def ShowWindow(self, hwnd, cmd):
            raise AssertionError("a restored window must not be touched")

    monkeypatch.setattr(
        cw,
        "ctypes",
        SimpleNamespace(windll=SimpleNamespace(user32=_User32()), c_void_p=lambda value: ("void", value)),
    )
    normal = {"normal": True}
    monkeypatch.setattr(cw, "_grab", lambda source: normal)
    assert cw.grab_highres({"kind": "window", "hwnd": 5}) is normal


def test_the_restored_grab_refuses_a_blank_frame_and_still_reminimizes(probe, monkeypatch) -> None:
    calls: list = []

    class _User32:
        def __init__(self):
            self.iconic = True

        def IsWindow(self, hwnd):
            return True

        def IsIconic(self, hwnd):
            return self.iconic

        def ShowWindow(self, hwnd, cmd):
            calls.append(("show", cmd))
            if cmd == 4:
                self.iconic = False
            elif cmd == 7:
                self.iconic = True
            return True

        def SetWindowPos(self, *args):
            return True

    user = _User32()
    monkeypatch.setattr(
        cw,
        "ctypes",
        SimpleNamespace(windll=SimpleNamespace(user32=user), c_void_p=lambda value: ("void", value)),
    )
    monkeypatch.setattr(cw, "_restored_window_ready", lambda hwnd, timeout=2.5: True)
    monkeypatch.setattr(cw, "_grab_window_printwindow", lambda source: object())
    monkeypatch.setattr(cw, "_is_blank", lambda img: True)

    with pytest.raises(RuntimeError):
        cw._grab_window_restored({"kind": "window", "hwnd": 9})
    assert calls[0] == ("show", 4) and calls[-1] == ("show", 7)
    assert user.iconic is True


# --- Camera name enumeration resilience (virtual cameras stay hidden) ----------------------

_SAMPLE_FFMPEG_LISTING = (
    '[in#0 @ 0] "HD Pro Webcam C920" (video)\r\n'
    '[in#0 @ 0]   Alternative name "@device_pnp_\\\\?\\usb#vid_046d&pid_082d&mi_00#7&1361c34f&4&0000#{65e8773d}"\r\n'
    '[in#0 @ 0] "VSeeFaceCamera" (none)\r\n'
    '[in#0 @ 0]   Alternative name "@device_sw_{860BB310-5D01-11D0-BD3B-00A0C911CE86}\\{9C981851}"\r\n'
    '[in#0 @ 0] "Mic (Yeti Classic)" (audio)\r\n'
    '[in#0 @ 0]   Alternative name "@device_cm_{33D9A762-90C8-11D0-BD43-00A0C911CE86}\\wave_{9}"\r\n'
    '[in#0 @ 0] "Camera (NVIDIA Broadcast)" (video)\r\n'
    '[in#0 @ 0]   Alternative name "@device_sw_{860BB310-5D01-11D0-BD3B-00A0C911CE86}\\{7BBFF097}"\r\n'
    '[in#0 @ 0] "J\'s S23 Ultra (Windows Virtual Camera)" (video)\r\n'
)


def test_the_ffmpeg_listing_parser_reads_names_and_monikers_only_from_video_entries(probe) -> None:
    devices = cw._parse_camera_devices(_SAMPLE_FFMPEG_LISTING)
    assert [d["name"] for d in devices] == [
        "HD Pro Webcam C920",
        "Camera (NVIDIA Broadcast)",
        "J's S23 Ultra (Windows Virtual Camera)",
    ]
    assert devices[0]["moniker"].startswith("@device_pnp_"), "the first alternative name is the pin"
    assert devices[1]["moniker"].startswith("@device_sw_")
    assert devices[2]["moniker"] == "", "a missing moniker stays empty instead of borrowing"


def test_an_empty_camera_enumeration_is_retried_and_not_cached_for_the_process_life(
    probe, monkeypatch
) -> None:
    """A transient ffmpeg failure (cold-start timeout) used to cache [] forever, leaving every
    camera unnamed "Camera N" with no quiet flag — virtual cameras then showed in the picker."""
    responses = [
        [],
        [{"name": "HD Pro Webcam C920", "moniker": "@device_pnp_\\\\?\\usb#vid_046d"}],
    ]
    calls: list[int] = []

    def fake_enumerate():
        calls.append(1)
        return responses[min(len(calls) - 1, 1)]

    monkeypatch.setattr(cw, "_enumerate_camera_devices", fake_enumerate)
    monkeypatch.setattr(cw, "_CAMERA_DEVICES", None)
    monkeypatch.setattr(cw, "_CAMERA_NAMES", None)
    monkeypatch.setattr(cw, "_CAMERA_DEVICES_AT", 0.0)

    assert cw._camera_devices() == []
    assert cw._camera_devices() == [], "an empty answer is reused only inside its short TTL"
    assert len(calls) == 1

    monkeypatch.setattr(cw, "_CAMERA_DEVICES_AT", 0.0)  # the TTL expiry
    recovered = cw._camera_devices()
    assert recovered and recovered[0]["name"] == "HD Pro Webcam C920"
    assert len(calls) == 2
    assert cw._CAMERA_NAMES == ["HD Pro Webcam C920"]


def test_ffmpeg_candidates_prefer_the_env_override(probe, monkeypatch, tmp_path) -> None:
    fake = tmp_path / "ffmpeg.exe"
    fake.write_bytes(b"")
    monkeypatch.setenv("PV_FFMPEG", str(fake))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "no-program-files"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "no-local-appdata"))
    got = cw._ffmpeg_candidates()
    assert got and got[0] == str(fake)
    assert all(c for c in got if c), "only existing files are offered"


def test_a_failed_name_enumeration_keeps_the_last_good_camera_cache(probe, monkeypatch) -> None:
    """No names this round must not relabel cached cameras "Camera N" / drop their quiet flags."""
    cached = [
        {
            "id": "camera-1",
            "kind": "camera",
            "index": 1,
            "label": "Virtual Cam",
            "name": "Virtual Cam",
            "quiet": True,
            "badge": "virtual",
            "width": 1280,
            "height": 720,
        }
    ]
    monkeypatch.setattr(
        cw,
        "_CAMERA_CACHE",
        {"devices": list(cached), "at": time.time(), "probing": True, "thread": None},
    )
    monkeypatch.setattr(cw, "_camera_device_names", lambda: [])
    opened: list[int] = []
    monkeypatch.setattr(
        cw, "_probe_one_camera", lambda index, names, out, deadline=0.0: opened.append(index)
    )
    cw._probe_cameras(5.0)
    assert opened == [], "no camera is probed without device names"
    assert cw._CAMERA_CACHE["devices"] == cached


def test_a_camera_preview_grab_skips_mode_negotiation(probe, monkeypatch) -> None:
    """Picker thumbnails (camera_preview) must not pay the watch's ~2-3 s mode negotiation:
    the driver's default small mode opens fast and reads ~30 ms; a real capture reusing that
    preview-opened handle upgrades it in place instead of leaving the watch at thumbnail res."""
    calls: list[str] = []

    class _RgbFrame:
        shape = (480, 640, 3)

        def __getitem__(self, key):
            return self

        def std(self):
            return 90.0

    monkeypatch.setattr(
        cw, "_configure_camera_preview", lambda cap, index: calls.append("preview") or (1920, 1080)
    )
    monkeypatch.setattr(
        cw, "_configure_camera_capture", lambda cap, index: calls.append("capture") or (640, 480)
    )
    monkeypatch.setattr(cw, "_read_live_frame", lambda cap, **kw: (True, _RgbFrame()))
    import cv2 as _cv2

    monkeypatch.setattr(_cv2, "cvtColor", lambda frame, code: frame, raising=False)
    monkeypatch.setattr(_cv2, "COLOR_BGR2RGB", 0, raising=False)
    import PIL.Image as _pil_image

    monkeypatch.setattr(_pil_image, "fromarray", lambda frame: frame)

    got = cw._grab_camera({"id": "camera-0", "kind": "camera", "index": 0, "camera_preview": True})
    assert got is not None
    assert calls == [], "a picker thumbnail does not negotiate a capture mode"
    assert cw._CAM_HANDLE.get("preview") is True
    held = cw._CAM_HANDLE.get("cap")
    assert held is not None and held.isOpened()

    cw._grab_camera({"id": "camera-0", "kind": "camera", "index": 0})
    assert calls == ["capture"] and cw._CAM_HANDLE.get("preview") is False
    assert cw._CAM_HANDLE.get("cap") is held, "the preview handle is upgraded in place"

    cw.release_camera()
    assert cw._CAM_HANDLE.get("preview") is False and cw._CAM_HANDLE.get("cap") is None


def test_release_if_preview_only_closes_a_preview_handle(probe) -> None:
    """The linger timer uses this: a watched camera whose handle was upgraded (preview=False)
    must never be closed by the preview timer."""

    class _Cap:
        def __init__(self):
            self.released = False

        def release(self):
            self.released = True

    preview_cap = _Cap()
    cw._CAM_HANDLE.update({"cap": preview_cap, "index": 0, "preview": True})
    assert cw.release_camera_if_preview() is True
    assert preview_cap.released
    assert cw._CAM_HANDLE.get("cap") is None and cw._CAM_HANDLE.get("preview") is False

    watched_cap = _Cap()
    cw._CAM_HANDLE.update({"cap": watched_cap, "index": 0, "preview": False})
    assert cw.release_camera_if_preview() is False
    assert not watched_cap.released and cw._CAM_HANDLE.get("cap") is watched_cap
    cw._CAM_HANDLE.update({"cap": None, "index": -1, "preview": False})


def test_blank_window_check_samples_a_strided_view(probe, monkeypatch) -> None:
    """_is_blank used full-frame np.std on every PrintWindow result; it now checks a strided
    sample (same 2.0 threshold). Proven with a tiny numpy stand-in so CI (no numpy installed)
    runs the same check: the slice must be arr[::4, ::4] and the 2.0 threshold must hold."""
    class _Sample:
        def __init__(self, std):
            self._std = std
            self.size = 1

        def std(self):
            return self._std

    class _Arr:
        def __init__(self, std, size=1):
            self._std = std
            self.size = size
            self.slices = []

        def __getitem__(self, key):
            self.slices.append(key)
            return _Sample(self._std)

    class _NumpyStub:
        def __init__(self):
            self.arr = None

        def asarray(self, _img):
            return self.arr

    stub = _NumpyStub()
    monkeypatch.setattr(cw, "np", stub)

    blank = _Arr(0.0)
    stub.arr = blank
    assert cw._is_blank(object()) is True
    assert blank.slices == [(slice(None, None, 4), slice(None, None, 4))], blank.slices

    content = _Arr(9.0)
    stub.arr = content
    assert cw._is_blank(object()) is False

    empty = _Arr(0.0, size=0)
    stub.arr = empty
    assert cw._is_blank(object()) is True
    assert empty.slices == [], "an empty frame answers before slicing"
