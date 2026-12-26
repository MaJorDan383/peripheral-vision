"""The model's own snapshot tool: Capture control = Model + a source scope, no ambient push.

The tool is the snapshot ability handed to the model: it works while Capture control
(POST /model_snapshots in the backend) is Model. Selecting Model opens the composer's scope
popup — Any Source (default: list & snapshot any listed source) or Chosen Source (only the
source chosen in the pane, with a running watch) — and the chosen scope is enforced. Nothing
ambient is ever pushed: a frame reaches the model only as the result of its own call.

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
    monkeypatch.setattr(api, "MODEL_SCOPE_PATH", tmp_path / "model_scope")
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


def _write_scope(state: Path, scope: str) -> None:
    """The scope popup's pick (state file): any | chosen."""
    (state / "model_scope").write_text(scope + "\n", encoding="utf-8")


def _hand_over(state: Path, on: bool = True, scope: str | None = None) -> None:
    """Capture control = Model; optionally write the popup's scope (missing = default any)."""
    (state / "model_snapshots").write_text("on\n" if on else "off\n", encoding="utf-8")
    if scope:
        _write_scope(state, scope)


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
    assert api.MODEL_SCOPE_FILE == cv.MODEL_SCOPE_FILE == "model_scope"
    assert api.MODEL_SCOPES == ("any", "chosen")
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
    assert result["model_snapshots"] == {"enabled": True, "scope": "any"}
    assert (state / "model_snapshots").read_text(encoding="utf-8").strip() == "on"
    assert cv.model_snapshots_enabled() is True
    assert cv.model_scope() == "any"

    # The popup's toggle persists alongside enabled; the agent half reads the same scope.
    scoped = asyncio.run(api.post_model_snapshots({"enabled": True, "scope": "chosen"}))
    assert scoped["ok"] is True
    assert scoped["model_snapshots"] == {"enabled": True, "scope": "chosen"}
    assert (state / "model_scope").read_text(encoding="utf-8").strip() == "chosen"
    assert cv.model_scope() == "chosen"
    _write_scope(state, "any")
    assert cv.model_scope() == "any"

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


def test_the_toggle_refuses_an_unknown_scope(state: Path) -> None:
    result = asyncio.run(api.post_model_snapshots({"enabled": True, "scope": "everything"}))
    assert result["ok"] is False and "scope must be one of" in result["error"]
    assert not (state / "model_snapshots").exists(), "a bad scope must not hand the ability over"


def test_status_publishes_the_toggle(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _Engine:
        @staticmethod
        def status() -> dict:
            return {"running": True}

    monkeypatch.setattr(api, "ENGINE", _Engine())
    monkeypatch.setattr(api, "_watch_intake", lambda: {})
    asyncio.run(api.post_model_snapshots({"enabled": True}))
    payload = asyncio.run(api.get_status())
    assert payload["model_snapshots"] == {"enabled": True, "scope": "any"}
    asyncio.run(api.post_model_snapshots({"enabled": True, "scope": "chosen"}))
    payload = asyncio.run(api.get_status())
    assert payload["model_snapshots"] == {"enabled": True, "scope": "chosen"}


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


# --- the capture gate: composer Model + a source scope (Any Source / Chosen Source) --------


def test_model_capture_works_without_any_mode_gate(state: Path, fake_capture) -> None:
    """The old Rides-your-turns mode gate is gone: composer Capture control = Model is
    enough, the default on_mention mode does not block, and the default scope is Any Source."""
    _hand_over(state)  # no inject_mode file (default on_mention), no scope file (default any)
    _write_status(state, _status())
    assert cv.inject_mode() == cv.DEFAULT_INJECT_MODE == "on_mention"
    assert cv.model_scope() == cv.MODEL_SCOPE_ANY
    shot = cv.snapshot_tool({}, session_id="s1")
    assert isinstance(shot, dict) and shot["meta"]["scope"] == "any"
    assert len(fake_capture) == 1


def test_chosen_scope_lists_only_the_chosen_source(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _hand_over(state, scope="chosen")
    _write_status(state, _status())  # chosen: monitor-1

    def boom():
        raise AssertionError("Chosen Source must not enumerate every source")

    monkeypatch.setattr(cv, "_tool_list_sources", boom)
    data = json.loads(cv.snapshot_tool({"action": "list"}, session_id="s1"))
    assert data["ok"] is True and data["scope"] == "chosen"
    assert data["count"] == 1 and [row["id"] for row in data["sources"]] == ["monitor-1"]
    assert data["sources"][0]["watched"] is True
    assert "Chosen Source" in data["note"] and "Any Source" in data["note"]
    assert "cameras_hidden" not in data


def test_chosen_scope_with_no_chosen_source_lists_nothing_and_says_why(state: Path) -> None:
    _hand_over(state, scope="chosen")
    _write_status(state, _status(monitor=None, source_label=""))
    data = json.loads(cv.snapshot_tool({"action": "list"}, session_id="s1"))
    assert data["ok"] is True and data["scope"] == "chosen"
    assert data["count"] == 0 and data["sources"] == []
    assert "no source is chosen" in data["note"]
    payload = _error_of(cv.snapshot_tool({}, session_id="s1"))
    assert payload.get("needs_source") is True and payload.get("scope") == "chosen"


def test_chosen_scope_snapshots_only_the_chosen_source(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _hand_over(state, scope="chosen")
    _write_status(state, _status())
    fake = _sources_fixture()
    monkeypatch.setattr(cv, "_capture_module", lambda: fake)
    seen: list[dict] = []
    monkeypatch.setattr(cv, "_model_snapshot_capture", lambda source: seen.append(source) or (_image(), ""))

    payload = _error_of(cv.snapshot_tool({"source_id": "window-42"}, session_id="s1"))
    assert payload.get("not_in_scope") is True
    assert payload.get("scope") == "chosen" and payload.get("chosen_source_id") == "monitor-1"
    assert "Chosen Source" in payload["error"] and "Any Source" in payload["error"]
    assert seen == [], "a source outside Chosen Source scope must never be captured"

    shot = cv.snapshot_tool({}, session_id="s1")
    assert isinstance(shot, dict) and shot["meta"]["scope"] == "chosen" and shot["meta"]["watched"] is True
    assert seen and seen[-1]["id"] == "monitor-1"
    shot2 = cv.snapshot_tool({"source_id": "monitor-1"}, session_id="s1")
    assert isinstance(shot2, dict) and shot2["meta"]["source_id"] == "monitor-1"


def test_chosen_scope_requires_a_running_watch(state: Path, fake_capture) -> None:
    _hand_over(state, scope="chosen")
    _write_status(state, _status(running=False))
    payload = _error_of(cv.snapshot_tool({}, session_id="s1"))
    assert payload.get("needs_watch") is True and payload.get("scope") == "chosen"
    assert fake_capture == []


def test_any_scope_keeps_any_source_accessible_and_is_the_default(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _hand_over(state)  # no scope file -> Any Source
    _write_status(state, _status())
    fake = _sources_fixture()
    monkeypatch.setattr(cv, "_tool_list_sources", fake.list_sources)
    data = json.loads(cv.snapshot_tool({"action": "list"}, session_id="s1"))
    assert data["scope"] == "any" and len(data["sources"]) == 4
    monkeypatch.setattr(cv, "_capture_module", lambda: fake)
    seen: list[dict] = []
    monkeypatch.setattr(cv, "_model_snapshot_capture", lambda source: seen.append(source) or (_image(), ""))
    shot = cv.snapshot_tool({"source_id": "window-42"}, session_id="s1")
    assert isinstance(shot, dict) and shot["meta"]["scope"] == "any"
    assert seen and seen[0]["id"] == "window-42"


def test_scope_file_normalizes_unknown_values_to_any(state: Path) -> None:
    assert cv.model_scope() == "any"
    _write_scope(state, "chosen")
    assert cv.model_scope() == "chosen"
    _write_scope(state, "weird")
    assert cv.model_scope() == "any"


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
    assert seen["hooks"] == ["pre_llm_call", "pre_tool_call"]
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
    assert "Capture control beside the + button" in desc
    assert "Any Source" in desc and "Chosen Source" in desc
    assert "not just the watched one" in desc and "Rides your turns" in desc
    assert "on mention by default" in desc
    assert "DOUBLE-GATED" not in desc and "Capture Control" not in desc
    assert "counts as your own mention" not in desc
    assert "action='list'" in desc and "source_id" in desc
    assert "no watch needed" in desc and "minimized window is restored in the background" in desc


# --- "on mention" strictness: awareness via the tool, images only on request ---------------


def test_capture_never_pushes_an_image_only_the_request_returns_one(
    state: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default on_mention mode's context is text only; no image reaches the model unless
    it calls action='snapshot', and action='list' is metadata JSON with no pixels. A snapshot
    call never licenses ambient text afterwards."""
    _hand_over(state)
    _write_status(state, _status())
    assert cv.build_context(mode="on_mention", session_id="s1", user_message="carry on") is None
    mentioned = cv.build_context(mode="on_mention", session_id="s1", user_message="look at my screen")
    assert mentioned and DESC in mentioned

    fake = _sources_fixture()
    monkeypatch.setattr(cv, "_tool_list_sources", fake.list_sources)
    listing = cv.snapshot_tool({"action": "list"}, session_id="s1")
    assert isinstance(listing, str) and "data:image" not in listing

    monkeypatch.setattr(cv, "_capture_module", lambda: fake)
    monkeypatch.setattr(cv, "_model_snapshot_capture", lambda source: (_image(), ""))
    shot = cv.snapshot_tool({"source_id": "window-42"}, session_id="s1")
    assert isinstance(shot, dict) and shot["content"][1]["type"] == "image_url"
    cv.reset_injection_state()
    assert cv.build_context(mode="on_mention", session_id="s1", user_message="carry on") is None


def test_other_modes_keep_their_own_ambient_rules(state: Path) -> None:
    """Ambient modes keep their own rules (always, on_change, on_mention — the latter with
    user mentions only); Capture control=Model does not change ambient sharing."""
    _hand_over(state)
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

# --- pre_tool_call: keep screenshot duty on Peripheral Vision while Capture control = Model ---

def test_pre_tool_call_blocks_computer_use_capture_while_capture_control_is_model(state: Path) -> None:
    # Plugin active at User default: computer_use behaves exactly as before.
    assert cv.on_pre_tool_call("computer_use", {"action": "capture", "mode": "som"}) is None
    _hand_over(state, on=False)
    assert cv.on_pre_tool_call("computer_use", {"action": "capture"}) is None

    _hand_over(state)  # Capture control = Model, default Any Source scope
    # A running watch lets the model hold the gate: block computer_use capture.
    _write_status(state, _status())
    blocked = cv.on_pre_tool_call("computer_use", {"action": "capture"})
    assert isinstance(blocked, dict) and blocked["action"] == "block"
    assert "peripheral_vision_snapshot" in blocked["message"]
    assert "Capture control" in blocked["message"] and "User" in blocked["message"]

    # Both scopes keep computer_use capture blocked while the model holds the gate.
    _hand_over(state, scope="chosen")
    _write_status(state, _status())
    blocked_chosen = cv.on_pre_tool_call("computer_use", {"action": "capture"})
    assert blocked_chosen and blocked_chosen["action"] == "block"

    # No watch running → the gate does not apply: computer_use proceeds.
    _write_status(state, _status(running=False))
    assert cv.on_pre_tool_call("computer_use", {"action": "capture"}) is None


def test_pre_tool_call_only_touches_computer_use_and_suppresses_capture_after(state: Path) -> None:
    _hand_over(state)
    _write_status(state, _status())  # running watch → the gate applies
    assert cv.on_pre_tool_call("terminal", {"action": "capture"}) is None
    assert cv.on_pre_tool_call("peripheral_vision_snapshot", {"action": "snapshot"}) is None
    for action in ("click", "type", "key", "scroll", "drag", "focus_app"):
        suppressed = cv.on_pre_tool_call("computer_use", {"action": action, "capture_after": True})
        assert suppressed == {"action": "modify", "args": {"capture_after": False}}
        assert cv.on_pre_tool_call("computer_use", {"action": action}) is None
        assert cv.on_pre_tool_call("computer_use", {"action": action, "capture_after": False}) is None
    # program and run_steps are left alone — their captures are part of the control loop.
    for action in ("program", "run_steps"):
        assert cv.on_pre_tool_call("computer_use", {"action": action}) is None
        assert cv.on_pre_tool_call("computer_use", {"action": action, "capture_after": True}) is None


def test_pre_tool_call_fails_open_on_bad_args_or_internal_error(state: Path, monkeypatch) -> None:
    _hand_over(state)
    assert cv.on_pre_tool_call("computer_use", None) is None
    assert cv.on_pre_tool_call("computer_use", "not-a-dict") is None

    def boom() -> bool:
        raise RuntimeError("state read failed")

    monkeypatch.setattr(cv, "model_snapshots_enabled", boom)
    assert cv.on_pre_tool_call("computer_use", {"action": "capture"}) is None
