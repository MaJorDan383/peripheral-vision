"""The model's own snapshot tool: double gate, capture result, no ambient push.

The tool is the snapshot ability handed to the model: it works only while the pane's
"Rides your turns" is Capture Control (mode tool_only) AND the user's Capture control
(POST /model_snapshots in the backend) is Model. A stray composer Model pick in any other
mode is refused — the extra gate against accidents. With both set it can list sources and
snapshot any of them; Capture Control mode never pushes ambient content.

No camera, no real capture: _model_snapshot_capture is replaced with a PIL fixture.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import time
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).parent.parent

_spec = importlib.util.spec_from_file_location(
    "peripheral_vision_agent_half_tool", PLUGIN_DIR / "__init__.py"
)
cv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cv)

_api_spec = importlib.util.spec_from_file_location(
    "peripheral_vision_backend_half_tool", PLUGIN_DIR / "dashboard" / "plugin_api.py"
)
api = importlib.util.module_from_spec(_api_spec)
_api_spec.loader.exec_module(api)

DESC = "A browser window with several tabs is open."


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point both halves at a throwaway state dir and clear injection memory."""
    monkeypatch.setattr(cv, "_STATE_DIR", tmp_path)
    monkeypatch.setattr(cv, "_STATUS", tmp_path / "status.json")
    monkeypatch.setattr(cv, "_STOP_REQUEST", tmp_path / "stop_request")
    monkeypatch.setattr(api, "MODEL_SNAPSHOTS_PATH", tmp_path / "model_snapshots")
    monkeypatch.delenv(cv.INJECT_MODE_ENV, raising=False)
    cv.reset_injection_state()
    return tmp_path


def _status(**over: object) -> dict:
    payload = {
        "running": True,
        "heartbeat_at": time.time(),
        "last_at": time.time(),
        "source_label": "Monitor 1",
        "monitor": {"id": "monitor-1", "kind": "monitor", "label": "Monitor 1", "width": 1920, "height": 1080},
        "recent": [{"description": DESC}],
    }
    payload.update(over)
    return payload


def _write_status(state: Path, payload: object) -> None:
    (state / "status.json").write_text(json.dumps(payload), encoding="utf-8")


def _set_mode(state: Path, mode: str) -> None:
    """The pane's "Rides your turns" pick (state file) — tool_only is Capture Control."""
    (state / "inject_mode").write_text(mode + "\n", encoding="utf-8")


def _hand_over(state: Path, on: bool = True, mode: str = "tool_only") -> None:
    """Capture control = Model plus the matching mode (Capture Control by default — the two
    gates). Pass another mode to exercise the extra gate."""
    (state / "model_snapshots").write_text("on\n" if on else "off\n", encoding="utf-8")
    if on:
        _set_mode(state, mode)


def _error_of(result: object) -> dict:
    """Refusals are the standard JSON string shape: {"error": ...}."""
    assert isinstance(result, str), f"expected a refusal string, got {type(result).__name__}"
    payload = json.loads(result)
    assert "error" in payload
    return payload


def _image(width: int = 400, height: int = 200):
    from PIL import Image

    return Image.new("RGB", (width, height), (12, 34, 56))


@pytest.fixture
def fake_capture(monkeypatch: pytest.MonkeyPatch):
    calls: list[dict] = []

    def _capture(source):
        calls.append(source)
        return _image(), ""

    monkeypatch.setattr(cv, "_model_snapshot_capture", _capture)
    return calls


def test_the_two_halves_agree_on_the_handover_file() -> None:
    assert api.MODEL_SNAPSHOTS_FILE == cv.MODEL_SNAPSHOTS_FILE == "model_snapshots"
    assert cv.SNAPSHOT_TOOL_NAME == "peripheral_vision_snapshot"


def test_no_toggle_means_no_ability(state: Path, fake_capture) -> None:
    """Off by default: nothing handed over, no capture, refusal says why."""
    assert cv.model_snapshots_enabled() is False
    _write_status(state, _status())
    result = cv.snapshot_tool({})
    payload = _error_of(result)
    assert payload.get("needs_handover") is True
    assert "Capture control" in payload["error"]
    assert fake_capture == [], "a refused call must never touch the capture backend"


def test_the_backend_toggle_hands_the_ability_over(state: Path, fake_capture) -> None:
    """POST /model_snapshots is what the composer toggles; the agent half reads the same file."""
    result = asyncio.run(api.post_model_snapshots({"enabled": True}))
    assert result["ok"] is True
    assert result["model_snapshots"] == {"enabled": True}
    assert (state / "model_snapshots").read_text(encoding="utf-8").strip() == "on"
    assert cv.model_snapshots_enabled() is True
    _set_mode(state, "tool_only")  # the second half of the double gate: Capture Control

    _write_status(state, _status())
    shot = cv.snapshot_tool({}, session_id="s1")
    assert isinstance(shot, dict) and shot["_multimodal"] is True
    assert len(fake_capture) == 1

    result = asyncio.run(api.post_model_snapshots({"enabled": False}))
    assert result["ok"] is True
    assert (state / "model_snapshots").read_text(encoding="utf-8").strip() == "off"
    assert cv.model_snapshots_enabled() is False


def test_the_toggle_refuses_a_non_boolean_and_does_not_hand_over(state: Path) -> None:
    result = asyncio.run(api.post_model_snapshots({"enabled": "yes please"}))
    assert result["ok"] is False
    assert "true or false" in result["error"]
    assert not (state / "model_snapshots").exists(), "a typo must never hand the ability over"


def test_status_publishes_the_toggle(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Engine:
        @staticmethod
        def status() -> dict:
            return {"running": True}

    monkeypatch.setattr(api, "ENGINE", _Engine())
    monkeypatch.setattr(api, "_watch_intake", lambda: {})
    asyncio.run(api.post_model_snapshots({"enabled": True}))
    payload = asyncio.run(api.get_status())
    assert payload["model_snapshots"] == {"enabled": True}


def test_a_handed_over_call_needs_a_running_watch(state: Path, fake_capture) -> None:
    _hand_over(state)
    result = cv.snapshot_tool({})
    payload = _error_of(result)
    assert payload.get("needs_watch") is True
    assert "watch is running" in payload["error"]
    _write_status(state, _status(running=False))
    assert _error_of(cv.snapshot_tool({})).get("needs_watch") is True
    assert fake_capture == []


def test_the_tool_returns_the_frame_as_a_native_image(state: Path, fake_capture) -> None:
    _hand_over(state)
    _write_status(state, _status())
    shot = cv.snapshot_tool({}, session_id="s1")
    assert isinstance(shot, dict) and shot["_multimodal"] is True
    parts = shot["content"]
    assert parts[0]["type"] == "text" and "Monitor 1" in parts[0]["text"]
    assert DESC in parts[0]["text"], "the latest description is part of the reading"
    image = parts[1]
    assert image["type"] == "image_url"
    assert image["image_url"]["url"].startswith("data:image/png;base64,")
    assert shot["meta"]["source"] == "Monitor 1"
    assert shot["meta"]["width"] == 400 and shot["meta"]["height"] == 200
    assert fake_capture[0]["id"] == "monitor-1"


def test_a_rect_crops_the_frame_and_is_reported(state: Path, fake_capture) -> None:
    _hand_over(state)
    _write_status(state, _status())
    shot = cv.snapshot_tool({"rect": {"x": 0.25, "y": 0.5, "w": 0.5, "h": 0.5}}, session_id="s1")
    assert isinstance(shot, dict)
    # 400x200 frame, right-bottom quarter → 200x100
    assert shot["meta"]["rect"] == {"x": 0.25, "y": 0.5, "w": 0.5, "h": 0.5}
    assert shot["meta"]["width"] == 200 and shot["meta"]["height"] == 100
    assert "cropped" in shot["content"][0]["text"]


def test_a_bad_rect_is_refused_not_ignored(state: Path, fake_capture) -> None:
    _hand_over(state)
    _write_status(state, _status())
    for bad in (
        {"x": 0.5, "y": 0.5, "w": 0, "h": 0.5},
        {"x": "left", "y": 0, "w": 1, "h": 1},
        [0.1, 0.1, 0.1],
        "everything",
    ):
        payload = _error_of(cv.snapshot_tool({"rect": bad}))
        assert "rect" in payload["error"]
    assert cv._parse_rect([0.1, 0.2, 0.3, 0.4])[0] == {"x": 0.1, "y": 0.2, "w": 0.3, "h": 0.4}
    # Clamped inside the frame rather than spilling out of it.
    assert cv._parse_rect({"x": 0.9, "y": 0.9, "w": 0.5, "h": 0.5})[0] == pytest.approx(
        {"x": 0.9, "y": 0.9, "w": 0.1, "h": 0.1}
    )
    assert fake_capture == []


def test_capture_failure_is_reported(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hand_over(state)
    _write_status(state, _status())

    def _boom(_source):
        raise RuntimeError("window is minimized")

    monkeypatch.setattr(cv, "_model_snapshot_capture", _boom)
    payload = _error_of(cv.snapshot_tool({}, session_id="s1"))
    assert payload.get("capture_failed") is True
    assert "minimized" in payload["error"]


# --- the extra gate: Capture Control mode is required as well as the composer hand-over ----


def test_a_handover_alone_is_not_enough_without_capture_control_mode(
    state: Path, fake_capture
) -> None:
    """An accidental Capture control=Model pick in the composer is harmless while "Rides your
    turns" is on any other mode: the tool refuses and names the missing gate."""
    _hand_over(state, mode="on_mention")  # the default mode
    _write_status(state, _status())
    payload = _error_of(cv.snapshot_tool({"action": "list"}, session_id="s1"))
    assert payload.get("needs_mode") is True
    assert payload.get("mode") == "on_mention"
    assert payload.get("needs_handover") is None
    assert "Capture Control" in payload["error"] and "Rides your turns" in payload["error"]
    assert fake_capture == []


def test_every_other_mode_refuses_even_with_model_selected(state: Path, fake_capture) -> None:
    _write_status(state, _status())
    for mode in ("always", "on_change", "on_mention"):
        _hand_over(state, mode=mode)
        payload = _error_of(cv.snapshot_tool({}, session_id="s1"))
        assert payload.get("needs_mode") is True, mode
        assert payload.get("mode") == mode
    assert fake_capture == [], "a refused gate must never touch the capture backend"


def test_capture_control_mode_plus_model_hands_the_tool_over(state: Path, fake_capture) -> None:
    _hand_over(state)  # tool_only = Capture Control mode + Capture control = Model
    _write_status(state, _status())
    shot = cv.snapshot_tool({}, session_id="s1")
    assert isinstance(shot, dict) and shot["_multimodal"] is True
    assert len(fake_capture) == 1


def test_capture_control_mode_stays_strictly_non_ambient_after_a_tool_call(
    state: Path, fake_capture
) -> None:
    """The model gets an image only from its own snapshot call — in Capture Control mode no
    ambient text rides turns, before or after the call, and a tool call never licenses the
    on_mention mode either."""
    _hand_over(state)
    _write_status(state, _status())
    assert cv.build_context(mode="tool_only", session_id="s9", user_message="look at my screen") is None
    cv.snapshot_tool({}, session_id="s9")
    assert cv.build_context(mode="tool_only", session_id="s9", user_message="look at my screen") is None
    assert cv.build_context(mode="on_mention", session_id="s9", user_message="carry on") is None
    text = cv.build_context(mode="on_mention", session_id="s9", user_message="look at my screen")
    assert text and DESC in text


# --- registration ---------------------------------------------------------------------------


def test_register_announces_the_snapshot_tool() -> None:
    seen: dict = {"hooks": [], "tools": [], "unload": []}

    class _Ctx:
        def register_hook(self, name, cb):
            seen["hooks"].append(name)

        def on_unload(self, cb):
            seen["unload"].append(cb)

        def register_tool(self, **kwargs):
            seen["tools"].append(kwargs)

    cv.register(_Ctx())
    assert seen["hooks"] == ["pre_llm_call"]
    assert len(seen["tools"]) == 1
    tool = seen["tools"][0]
    assert tool["name"] == "peripheral_vision_snapshot"
    assert tool["toolset"] == "peripheral_vision"
    assert tool["schema"]["name"] == "peripheral_vision_snapshot"
    assert tool["handler"] is cv.snapshot_tool
    # The schema advertises the hand-over so the model knows what a refusal means.
    assert "Capture control" in tool["schema"]["description"]


# --- action='list' and explicit source_id (any listed source, Model mode only) -------------


class _FakeCapture:
    """Stand-in for the dashboard capture facade (list/monitors/windows/cameras resolution)."""

    def __init__(self, monitors=None, windows=None, cameras=None) -> None:
        self.monitors = monitors or []
        self.windows = windows or []
        self.cameras = cameras or []
        self.calls = []

    def list_sources(self):
        return {
            "monitors": list(self.monitors),
            "windows": list(self.windows),
            "cameras": list(self.cameras),
        }

    def list_monitors(self):
        return list(self.monitors)

    def list_windows(self, limit: int = 150):
        return list(self.windows)

    def camera_source(self, index: int):
        self.calls.append(("camera_source", index))
        return next((c for c in self.cameras if int(c.get("index", -1)) == int(index)), None)

    def camera_cache(self):
        return {"devices": list(self.cameras)}

    def camera_is_quiet(self, index: int) -> bool:
        return bool(
            next((c for c in self.cameras if int(c.get("index", -1)) == int(index)), {}).get("quiet")
        )


def _sources_fixture() -> _FakeCapture:
    return _FakeCapture(
        monitors=[
            {"id": "monitor-0", "kind": "monitor", "index": 0, "label": "Display 1", "primary": True,
             "width": 1920, "height": 1080},
            {"id": "monitor-1", "kind": "monitor", "index": 1, "label": "Display 2", "width": 3840,
             "height": 2160},
        ],
        windows=[
            {"id": "window-42", "kind": "window", "hwnd": 42, "title": "Notes",
             "label": "notepad — Notes", "exe": "notepad.exe", "width": 800, "height": 600,
             "minimized": True, "foreground": False},
        ],
        cameras=[
            {"id": "camera-0", "kind": "camera", "index": 0, "label": "HD Pro Webcam C920",
             "width": 1280, "height": 720, "default": True},
            {"id": "camera-1", "kind": "camera", "index": 1, "label": "Virtual Cam",
             "width": 1280, "height": 720, "quiet": True},
        ],
    )


def test_list_requires_capture_control_model(state: Path) -> None:
    """action='list' is part of the same hand-over: User mode refuses it like a snapshot."""
    _write_status(state, _status())
    payload = _error_of(cv.snapshot_tool({"action": "list"}, session_id="s1"))
    assert payload.get("needs_handover") is True
    assert "Capture control" in payload["error"]


def test_list_returns_the_sources_with_the_watched_one_marked(state: Path, monkeypatch) -> None:
    _hand_over(state)
    _write_status(state, _status())  # watched: monitor-1, live
    fake = _sources_fixture()
    monkeypatch.setattr(cv, "_tool_list_sources", fake.list_sources)
    result = cv.snapshot_tool({"action": "list"}, session_id="s1")
    assert isinstance(result, str), "list is JSON text, not an image"
    data = json.loads(result)
    assert data["ok"] is True
    ids = [row["id"] for row in data["sources"]]
    assert ids == ["monitor-0", "monitor-1", "window-42", "camera-0"], ids
    assert data["count"] == 4
    assert data["cameras_hidden"] == 1, "the quiet virtual camera stays hidden like in the picker"
    assert data["watch_running"] is True and data["watched_source_id"] == "monitor-1"
    by_id = {row["id"]: row for row in data["sources"]}
    assert by_id["monitor-1"].get("watched") is True and "watched" not in by_id["monitor-0"]
    assert by_id["monitor-0"].get("primary") is True
    assert by_id["window-42"]["minimized"] is True and by_id["window-42"]["exe"] == "notepad.exe"
    assert by_id["camera-0"]["default"] is True


def test_a_list_failure_is_reported_as_json(state: Path, monkeypatch) -> None:
    _hand_over(state)

    def boom():
        raise RuntimeError("enumeration exploded")

    monkeypatch.setattr(cv, "_tool_list_sources", boom)
    payload = _error_of(cv.snapshot_tool({"action": "list"}))
    assert payload.get("list_failed") is True and "enumeration exploded" in payload["error"]


def test_snapshot_with_a_source_id_works_without_any_watch(state: Path, monkeypatch) -> None:
    """Model mode is the grant: a listed source_id captures any display/window/camera with no
    watch running — and says so. A minimized window is noted as restored in the background."""
    _hand_over(state)
    fake = _sources_fixture()
    monkeypatch.setattr(cv, "_capture_module", lambda: fake)
    seen: list[dict] = []

    def capture(source):
        seen.append(source)
        return _image(400, 200), ""

    monkeypatch.setattr(cv, "_model_snapshot_capture", capture)
    shot = cv.snapshot_tool({"source_id": "window-42"}, session_id="s1")
    assert isinstance(shot, dict) and shot["_multimodal"] is True
    assert seen and seen[0]["id"] == "window-42", "the window was resolved through the listing"
    text = shot["content"][0]["text"]
    assert "fresh snapshot of notepad — Notes" in text
    assert "directly requested source" in text and "no watch is running" in text
    assert "was minimized — it was restored in the background without activation" in text
    assert "Latest description" not in text, "no stored description applies to a non-watched source"
    assert shot["meta"]["source_id"] == "window-42" and shot["meta"]["kind"] == "window"
    assert shot["meta"]["watched"] is False


def test_an_unknown_source_id_is_refused_with_a_pointer_to_list(state: Path, monkeypatch) -> None:
    _hand_over(state)
    fake = _FakeCapture()
    monkeypatch.setattr(cv, "_capture_module", lambda: fake)
    payload = _error_of(cv.snapshot_tool({"source_id": "window-999"}))
    assert payload.get("needs_source") is True
    assert "unknown source_id" in payload["error"] and "action='list'" in payload["error"]


def test_a_source_id_matching_the_watched_source_carries_the_description(state: Path, monkeypatch) -> None:
    _hand_over(state)
    _write_status(state, _status())  # live, watched = monitor-1 with DESC
    monkeypatch.setattr(cv, "_capture_module", lambda: _sources_fixture())
    monkeypatch.setattr(cv, "_model_snapshot_capture", lambda source: (_image(), ""))
    shot = cv.snapshot_tool({"source_id": "monitor-1"}, session_id="s1")
    assert isinstance(shot, dict)
    text = shot["content"][0]["text"]
    assert f"Latest description: {DESC}" in text
    assert "directly requested source" not in text
    assert shot["meta"]["watched"] is True and shot["meta"]["kind"] == "monitor"


def test_a_different_camera_is_refused_while_the_watch_holds_one(state: Path, monkeypatch) -> None:
    _hand_over(state)
    _write_status(state, _status(monitor={"id": "camera-1", "kind": "camera", "index": 1,
                                          "label": "Cam 1", "width": 1280, "height": 720}))
    fake = _sources_fixture()
    monkeypatch.setattr(cv, "_capture_module", lambda: fake)
    recorder = []
    monkeypatch.setattr(cv, "_model_snapshot_capture", lambda source: recorder.append(source) or (_image(), ""))
    payload = _error_of(cv.snapshot_tool({"source_id": "camera-0"}))
    assert payload.get("camera_busy") is True
    assert "camera 0 cannot be opened while camera 1 is being watched" in payload["error"]
    assert recorder == [], "a refused camera must not be opened"
    # The watched camera itself is allowed.
    ok = cv.snapshot_tool({"source_id": "camera-1"}, session_id="s1")
    assert isinstance(ok, dict) and recorder and recorder[0]["id"] == "camera-1"


def test_an_invalid_action_is_refused(state: Path) -> None:
    _hand_over(state)
    payload = _error_of(cv.snapshot_tool({"action": "explode"}))
    assert "snapshot" in payload["error"] and "list" in payload["error"]


def test_model_capture_prefers_the_highres_grab_when_the_backend_offers_it(monkeypatch) -> None:
    calls: list = []

    class _Be:
        def grab(self, source):
            calls.append(("grab", source))
            return _image()

        def grab_highres(self, source):
            calls.append(("grab_highres", source))
            return _image()

    monkeypatch.setattr(cv, "_capture_module", lambda: _Be())
    src = {"id": "window-42", "kind": "window", "hwnd": 42}
    cv._model_snapshot_capture(src)
    assert calls and calls[0][0] == "grab_highres" and calls[0][1] == src

    calls.clear()

    class _Plain:
        def grab(self, source):
            calls.append(("grab", source))
            return _image()

    monkeypatch.setattr(cv, "_capture_module", lambda: _Plain())
    cv._model_snapshot_capture(src)
    assert calls and calls[0][0] == "grab", "older backends without grab_highres keep working"


def test_the_tool_schema_advertises_list_and_source_id() -> None:
    """The model only learns the new abilities from the schema: list/snapshot action, the
    optional source_id (any listed source), and the watch-vs-source_id distinction."""
    schema = cv.SNAPSHOT_TOOL_SCHEMA
    props = schema["parameters"]["properties"]
    assert props["action"]["enum"] == ["snapshot", "list"]
    assert "source_id" in props and "rect" in props
    desc = schema["description"]
    assert "Capture control to Model" in desc
    assert "Capture Control" in desc and "Rides your turns" in desc
    assert "DOUBLE-GATED" in desc and "not just the watched one" in desc
    assert "counts as your own mention" not in desc
    assert "action='list'" in desc and "source_id" in desc
    assert "no watch is needed" in desc and "minimized window is restored in the background" in desc


# --- "on mention" strictness: awareness via the tool, images only on request ---------------


def test_capture_control_mode_never_pushes_an_image_only_the_request_returns_one(
    state: Path, monkeypatch
) -> None:
    """Capture Control context is text only; no image reaches the model unless it calls
    action='snapshot', and action='list' is metadata JSON with no pixels."""
    _hand_over(state)
    _write_status(state, _status())
    assert cv.build_context(mode="tool_only", session_id="s1", user_message="carry on") is None

    fake = _sources_fixture()
    monkeypatch.setattr(cv, "_tool_list_sources", fake.list_sources)
    listing = cv.snapshot_tool({"action": "list"}, session_id="s1")
    assert isinstance(listing, str) and "data:image" not in listing

    monkeypatch.setattr(cv, "_capture_module", lambda: fake)
    monkeypatch.setattr(cv, "_model_snapshot_capture", lambda source: (_image(), ""))
    shot = cv.snapshot_tool({"source_id": "window-42"}, session_id="s1")
    assert isinstance(shot, dict) and shot["content"][1]["type"] == "image_url"
    assert cv.build_context(mode="on_mention", session_id="s1", user_message="carry on") is None


def test_other_modes_keep_their_own_ambient_rules(state: Path) -> None:
    """Capture Control mode's extra gate only gates the tool; ambient modes keep their own
    rules (always, on_change, on_mention — the latter with user mentions only)."""
    _hand_over(state, mode="always")
    _write_status(state, _status())
    always = cv.build_context(mode="always", session_id="s1", user_message="carry on")
    assert always and DESC in always
    cv.reset_injection_state()
    first = cv.build_context(mode="on_change", session_id="s1", user_message="carry on")
    assert first and DESC in first
    again = cv.build_context(mode="on_change", session_id="s1", user_message="carry on")
    assert again is None
    assert cv.build_context(mode="on_mention", session_id="s1", user_message="carry on") is None
    mentioned = cv.build_context(mode="on_mention", session_id="s1", user_message="look at my screen")
    assert mentioned and DESC in mentioned


def test_a_virtual_camera_source_id_is_refused_for_the_model(state: Path, monkeypatch) -> None:
    """The picker hides virtual/quiet cameras because opening one pops stream windows / wakes
    devices; a guessed camera-N id must not open one through the model tool."""
    _hand_over(state)
    fake = _sources_fixture()  # camera-1 is quiet/virtual, camera-0 is the real webcam
    monkeypatch.setattr(cv, "_capture_module", lambda: fake)
    recorder: list[dict] = []
    monkeypatch.setattr(cv, "_model_snapshot_capture", lambda source: recorder.append(source) or (_image(), ""))

    payload = _error_of(cv.snapshot_tool({"source_id": "camera-1"}))
    assert payload.get("virtual_camera") is True
    assert "virtual camera" in payload["error"]
    assert recorder == [], "a virtual camera must never be opened for the model"

    ok = cv.snapshot_tool({"source_id": "camera-0"}, session_id="s1")
    assert isinstance(ok, dict) and recorder and recorder[0]["id"] == "camera-0"


def test_a_watched_virtual_camera_can_still_be_snapshotted_by_the_model(state: Path, monkeypatch) -> None:
    """The refusal is only for sourcing a virtual camera the user is NOT watching — when the
    user picked it in the pane, the model may snapshot the watched source as before."""
    _hand_over(state)
    _write_status(
        state,
        _status(
            monitor={
                "id": "camera-1", "kind": "camera", "index": 1,
                "label": "Virtual Cam", "width": 1280, "height": 720,
            }
        ),
    )
    fake = _sources_fixture()
    monkeypatch.setattr(cv, "_capture_module", lambda: fake)
    recorder: list[dict] = []
    monkeypatch.setattr(cv, "_model_snapshot_capture", lambda source: recorder.append(source) or (_image(), ""))
    shot = cv.snapshot_tool({"source_id": "camera-1"}, session_id="s1")
    assert isinstance(shot, dict)
    assert shot["meta"]["watched"] is True and recorder and recorder[0]["id"] == "camera-1"
