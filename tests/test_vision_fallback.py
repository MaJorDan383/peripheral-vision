"""The describe ladder: an unusable route falls through, and only a blind ladder raises.

The rule these pin: when the configured ``auxiliary.vision`` pick is **not working** — a refused
key or permission, a missing model, an endpoint that is not answering, a 429/5xx blip or a
timeout — descriptions continue on the model the active session is already using, **silently**,
whenever that model can see. Dead routes are parked for a cooldown so later frames skip them;
transient ones stay unparked because the pick may serve the very next frame. The error exists
only for the case the user has to act on: nothing on the ladder can process an image, and then it
names both the model that blocks them and the pick that forced the question.

Live edges are stubbed (route resolution, endpoint lookup, config, the model call, the log), so
this runs with no config, no keys and no network.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import NoReturn

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "dashboard"))

import plugin_api as cv  # noqa: E402

AUX_PICK = ("om", "auto/best-vision")
SESSION = ("commandcode", "deepseek-v4.1-flash-fast")
FRAME = b"\x89PNG\r\n\x1a\n"  # the bytes are never parsed: _describe_with_model is stubbed


class APIConnectionError(Exception):
    """Stands in for openai's: the ladder classifies an unusable route by exception name."""


class APITimeoutError(Exception):
    """Also stands in for openai's — a timeout is transient and must keep its old path."""


def _refused(body: str = 'Combo "auto/best-vision" is not allowed for this API key') -> Exception:
    return cv._UpstreamError(403, body)


def _raise(exc: BaseException) -> NoReturn:
    """A stub that refuses, as a one-liner for ``monkeypatch.setattr``."""
    raise exc


def _aux_route(*, session_sees: bool = True) -> dict:
    return {
        "provider": AUX_PICK[0],
        "model": AUX_PICK[1],
        "source": "auxiliary",
        "base_url": "http://127.0.0.1:20128/v1",
        "active_provider": SESSION[0],
        "active_model": SESSION[1],
        "active_source": "session",
        "active_supports_vision": session_sees,
        "session_id": "sess-1",
        "supports_vision": None,
    }


@pytest.fixture(autouse=True)
def _no_live_edges(monkeypatch: pytest.MonkeyPatch) -> None:
    """No config, no endpoint lookup, no pin, no log writes, no parked-route carry-over."""
    monkeypatch.setattr(cv, "_hermes_cfg", lambda ttl=5.0: {})
    monkeypatch.setattr(cv, "_endpoint", lambda cfg, provider, sid="": (f"http://{provider}/v1", "key"))
    monkeypatch.setattr(cv, "_append_log", lambda entry: None)
    monkeypatch.setattr(cv, "_recent", lambda n=12: [])
    monkeypatch.setattr(cv, "_ROUTE_DEAD", {})
    monkeypatch.setattr(cv, "_ROUTE_WARNED", set())
    monkeypatch.setattr(cv, "_LAST_ROUTE", None)
    monkeypatch.setattr(cv, "_LAST_DESCRIBER", "")


def test_a_pick_that_works_describes_and_the_session_is_never_called(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The control: nothing about the ladder changes the happy path."""
    monkeypatch.setattr(cv, "_route", lambda session_id="": _aux_route())
    called: list[str] = []

    def fake(png: bytes, route: dict) -> str:
        del png
        called.append(f"{route['provider']}/{route['model']}")
        return "A terminal running pytest."

    monkeypatch.setattr(cv, "_describe_with_model", fake)
    assert cv._describe(FRAME) == "A terminal running pytest."
    assert called == ["om/auto/best-vision"]
    assert cv._LAST_DESCRIBER == "om/auto/best-vision"


def test_a_refused_pick_falls_through_to_the_session_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reported bug: a 403 on the pick must not cost the user their descriptions."""
    monkeypatch.setattr(cv, "_route", lambda session_id="": _aux_route())
    called: list[str] = []

    def fake(png: bytes, route: dict) -> str:
        del png
        called.append(f"{route['provider']}/{route['model']}")
        if route["provider"] == AUX_PICK[0]:
            raise _refused()
        return "A code editor with a diff open."

    monkeypatch.setattr(cv, "_describe_with_model", fake)
    # no exception: the refusal is not surfaced while another route can see
    assert cv._describe(FRAME) == "A code editor with a diff open."
    assert called == ["om/auto/best-vision", "commandcode/deepseek-v4.1-flash-fast"]
    assert cv._LAST_DESCRIBER == "commandcode/deepseek-v4.1-flash-fast"


def test_the_status_names_the_model_that_really_described(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pane must not credit the pick for frames another model described."""
    monkeypatch.setattr(cv, "_route", lambda session_id="": _aux_route())
    monkeypatch.setattr(
        cv,
        "_describe_with_model",
        lambda png, route: _raise(_refused()) if route["provider"] == AUX_PICK[0] else "A browser window.",
    )
    cv._describe(FRAME)
    vision = cv._Engine().status()["vision"]
    assert (vision["provider"], vision["model"], vision["source"]) == (*SESSION, "session")
    assert vision["needs_vision_model"] is False, "a working fallback is not a paused pane"
    assert not vision["detail"], "a working fallback shows no error"


def test_a_dead_endpoint_falls_through_like_a_refused_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The other reported symptom: the local endpoint is not answering at all."""
    monkeypatch.setattr(cv, "_route", lambda session_id="": _aux_route())

    def fake(png: bytes, route: dict) -> str:
        del png
        if route["provider"] == AUX_PICK[0]:
            raise APIConnectionError("Connection error.")
        return "A spreadsheet."

    monkeypatch.setattr(cv, "_describe_with_model", fake)
    assert cv._describe(FRAME) == "A spreadsheet."


def test_a_parked_pick_is_not_retried_on_every_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    """A route that cannot serve is paid for once, then skipped until the cooldown lapses."""
    monkeypatch.setattr(cv, "_route", lambda session_id="": _aux_route())
    attempts: list[str] = []

    def fake(png: bytes, route: dict) -> str:
        del png
        attempts.append(route["provider"])
        if route["provider"] == AUX_PICK[0]:
            raise _refused()
        return "A chat window."

    monkeypatch.setattr(cv, "_describe_with_model", fake)
    cv._describe(FRAME)
    cv._describe(FRAME)
    assert attempts.count(AUX_PICK[0]) == 1, "the refused pick was called again"
    assert attempts == [AUX_PICK[0], SESSION[0], SESSION[0]]


def test_the_ladder_ends_at_the_session_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """No third rung: a dead pick and a blind session leave nothing else to try."""
    monkeypatch.setattr(cv, "_route", lambda session_id="": _aux_route(session_sees=False))
    monkeypatch.setattr(cv, "_describe_with_model", lambda png, route: _raise(_refused()))

    ladder = cv._describe_ladder()
    assert [(r["provider"], r["model"]) for r in ladder] == [AUX_PICK, SESSION]
    with pytest.raises(cv._NeedsVisionModel):
        cv._describe(FRAME)


def test_a_blind_session_with_an_unavailable_pick_explains_both(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nothing can see: the error names the blocking model *and* the pick that forced the question."""
    monkeypatch.setattr(cv, "_route", lambda session_id="": _aux_route(session_sees=False))
    monkeypatch.setattr(cv, "_describe_with_model", lambda png, route: _raise(_refused()))
    with pytest.raises(cv._NeedsVisionModel) as excinfo:
        cv._describe(FRAME)
    text = str(excinfo.value)
    assert "commandcode/deepseek-v4.1-flash-fast" in text, "does not say what blocks the user"
    assert "om/auto/best-vision" in text and "unavailable" in text, "does not say which setting to fix"
    assert "switch this chat to a vision-capable model" in text, "does not say how to resume"
    assert "(HTTP 403)" in text and "{" not in text, "the reason should be a status, not an error body"


def test_a_refusal_keeps_the_status_the_ladder_classifies_on() -> None:
    """The live regression: an HTTP status flattened into a string made a 403 look transient."""
    exc = cv._UpstreamError(403, "Combo is not allowed", "om/auto/best-vision")
    assert str(exc) == "om/auto/best-vision HTTP 403: Combo is not allowed", "error text changed shape"
    assert cv._route_is_dead(exc), "a 403 was not read as an unusable route"
    assert not cv._route_is_dead(cv._UpstreamError(503, "busy", "om/auto/best-vision"))


def test_a_transient_failure_falls_through_to_the_session_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 5xx or a timeout on the pick must not cost the frame while the session model can see.

    Unlike a dead route, the pick is NOT parked: it may serve the very next frame, so every
    frame pays one attempt on the pick before the session model takes over.
    """
    monkeypatch.setattr(cv, "_route", lambda session_id="": _aux_route())
    tried: list[str] = []

    def fake(png: bytes, route: dict) -> str:
        del png
        tried.append(route["provider"])
        if route["provider"] == AUX_PICK[0]:
            raise cv._UpstreamError(503, "upstream is busy")
        return "A chat window."

    monkeypatch.setattr(cv, "_describe_with_model", fake)
    assert cv._describe(FRAME) == "A chat window."
    assert tried == [AUX_PICK[0], SESSION[0]], "the frame was lost to a transient pick failure"
    assert not cv._ROUTE_DEAD, "a blip must not park the pick for the cooldown"

    tried.clear()

    def fake_timeout(png: bytes, route: dict) -> str:
        del png
        tried.append(route["provider"])
        if route["provider"] == AUX_PICK[0]:
            raise APITimeoutError("timed out")
        return "A browser window."

    monkeypatch.setattr(cv, "_describe_with_model", fake_timeout)
    assert cv._describe(FRAME) == "A browser window."
    assert tried == [AUX_PICK[0], SESSION[0]], "a timeout was classified as the end of the ladder"


def test_a_transient_failure_on_the_last_rung_is_still_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No rung underneath: the retry-then-report surface is unchanged, frame or no frame."""
    monkeypatch.setattr(
        cv,
        "_route",
        lambda session_id="": {
            "provider": SESSION[0],
            "model": SESSION[1],
            "source": "session",
            "base_url": f"http://{SESSION[0]}/v1",
            "supports_vision": None,
        },
    )
    tried: list[str] = []

    def fake(png: bytes, route: dict) -> str:
        del png
        tried.append(route["provider"])
        raise cv._UpstreamError(503, "upstream is busy")

    monkeypatch.setattr(cv, "_describe_with_model", fake)
    with pytest.raises(cv._UpstreamError):
        cv._describe(FRAME)
    assert tried == [SESSION[0]], "the only rung was skipped"
