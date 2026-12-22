"""The model's own snapshot tool: hand-over gate, capture result, and the model-sourced mention.

The tool is the snapshot ability handed to the model: it works only while the user's
Capture control set to Model (POST /model_snapshots in the backend) is on, snapshots the source
the watch is watching, and returns the frame as a native image part. Invoking it records a
model-sourced mention, which is what lets on_mention mode work when the model — not the
user's message — points at the screen.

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


def _hand_over(state: Path, on: bool = True) -> None:
    (state / "model_snapshots").write_text("on\n" if on else "off\n", encoding="utf-8")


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


def test_capture_failure_is_reported_and_still_counts_as_a_mention(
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
    assert cv._model_mention_fresh("s1"), "the model still reached for the screen"


# --- the model as the source of the mention -------------------------------------------------


def test_on_mention_accepts_a_model_sourced_mention(state: Path) -> None:
    _hand_over(state)
    _write_status(state, _status())
    assert cv.build_context(mode="on_mention", session_id="s1", user_message="carry on") is None

    cv._record_model_mention("s1")
    text = cv.build_context(mode="on_mention", session_id="s1", user_message="carry on")
    assert text and DESC in text
    # Someone else's session does not inherit the mention.
    assert cv.build_context(mode="on_mention", session_id="s2", user_message="carry on") is None


def test_a_model_mention_expires(state: Path) -> None:
    _hand_over(state)
    _write_status(state, _status())
    cv._record_model_mention("s1")
    stale = time.time() + cv.MODEL_MENTION_TTL_S + 1
    assert cv.build_context(stale, mode="on_mention", session_id="s1", user_message="carry on") is None


def test_taking_the_handover_back_revokes_a_fresh_model_mention(state: Path) -> None:
    """The mention is the model's only while it holds the tool; revoke the hand-over and a
    still-fresh mention stops licensing on_mention injection."""
    _hand_over(state)
    _write_status(state, _status())
    cv._record_model_mention("s1")
    assert cv._model_mention_fresh("s1")
    _hand_over(state, on=False)
    assert not cv._model_mention_fresh("s1")
    assert cv.build_context(mode="on_mention", session_id="s1", user_message="carry on") is None


def test_the_snapshot_tool_is_what_records_the_mention(state: Path, fake_capture) -> None:
    """End to end: the model calls the tool, then a later on_mention turn may carry the reading."""
    _hand_over(state)
    _write_status(state, _status())
    cv.snapshot_tool({}, session_id="s9")
    assert cv._model_mention_fresh("s9")
    text = cv.build_context(mode="on_mention", session_id="s9", user_message="and now?")
    assert text and DESC in text


def test_a_refused_call_does_not_create_a_mention(state: Path, fake_capture) -> None:
    _write_status(state, _status())
    _error_of(cv.snapshot_tool({}, session_id="s1"))  # hand-over off
    assert not cv._model_mention_fresh("s1")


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
