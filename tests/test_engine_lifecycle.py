"""Regression tests for the watch engine's lifecycle/generation guards.

A slow old loop (stuck in a native camera read or a long describe call) can outlive
`stop()`'s 2 s join. Before these guards, a restart swapped in a fresh unset stop event and
the old loop resumed alongside the new one, publishing status, grabbing the new source, and
even releasing the new watch's camera on exit. Each run now owns its stop event/generation
and exits at the next checkpoint without touching the new run's state.
"""
from __future__ import annotations

import asyncio
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "dashboard"))

import plugin_api  # noqa: E402


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(plugin_api, "STATUS_PATH", tmp_path / "status.json")
    monkeypatch.setattr(plugin_api, "LOG_PATH", tmp_path / "log.jsonl")
    return tmp_path


def test_a_superseded_run_cannot_release_the_camera_or_touch_status(
    paths: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = plugin_api._Engine()
    engine._gen = 5  # a newer run owns the engine now
    calls: list[str] = []
    monkeypatch.setattr(plugin_api, "release_camera", lambda: calls.append("release"))
    monkeypatch.setattr(plugin_api, "_write_json", lambda path, data: calls.append("write"))

    def old_body() -> None:
        engine._publish()  # stale generation: must be a no-op
        calls.append("ran")

    monkeypatch.setattr(engine, "_run", old_body)
    old_stop = threading.Event()
    old_stop.set()
    engine._run_guarded(old_stop, 4, {"id": "monitor-old", "kind": "monitor"})
    assert calls == ["ran"], "stale run must not publish, write status, or release the camera"


def test_restart_gets_a_fresh_generation_and_stop_event(
    paths: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = plugin_api._Engine()
    monkeypatch.setattr(plugin_api, "release_camera", lambda: None)
    seen: list[tuple[threading.Event, int, dict]] = []

    def fake_guarded(
        self: object,
        stop_event: threading.Event | None = None,
        gen: int | None = None,
        source: dict | None = None,
    ) -> None:
        seen.append((stop_event, gen, source))  # type: ignore[arg-type]

    monkeypatch.setattr(plugin_api._Engine, "_run_guarded", fake_guarded)
    engine.start({"id": "monitor-0", "kind": "monitor"}, 5000, 85.0)
    engine._thread.join(timeout=2)
    first_stop, first_gen, first_source = seen[0]
    assert first_gen == engine._gen
    assert first_stop is engine._stop and first_stop is not None
    assert first_source == {"id": "monitor-0", "kind": "monitor"}
    assert not first_stop.is_set()

    engine.stop()
    assert first_stop.is_set(), "stop() must signal the run's own event"
    engine.start({"id": "monitor-0", "kind": "monitor"}, 5000, 85.0)
    engine._thread.join(timeout=2)
    second_stop, second_gen, _ = seen[1]
    assert second_gen > first_gen
    assert second_stop is not first_stop and second_stop is engine._stop
    engine.stop()
    assert second_stop.is_set()


def test_a_loop_superseded_mid_tick_exits_before_mutating_new_state(
    paths: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine = plugin_api._Engine()
    old_source = {"id": "monitor-old", "kind": "monitor", "label": "Old"}
    engine.monitor = {"id": "monitor-new", "kind": "monitor", "label": "New"}
    engine.last_error = "fresh-run"
    engine._rt.stop = threading.Event()
    engine._rt.gen = 1
    engine._rt.source = old_source
    engine._gen = 1
    grabbed: list[dict] = []

    def grab_then_supersede(source: dict) -> None:
        grabbed.append(source)
        engine._gen = 2  # a restart lands while this grab was in flight
        raise RuntimeError("old source gone")

    monkeypatch.setattr(plugin_api, "_grab", grab_then_supersede)
    engine._run()
    assert grabbed == [old_source], "a run must keep its own source, not the restarted one"
    assert engine.last_error == "fresh-run"
    assert engine.source_failures == 0


def test_start_rejects_bad_interval_and_threshold_before_resolving_the_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(plugin_api, "_selection_refusal", lambda: None)
    resolved: list[str] = []
    monkeypatch.setattr(
        plugin_api,
        "_source_from_id",
        lambda source_id: resolved.append(source_id) or {"id": source_id, "kind": "monitor"},
    )
    out = asyncio.run(plugin_api.post_start({"source_id": "monitor-0", "interval_ms": 100}))
    assert out["ok"] is False and "interval_ms" in out["error"]
    out = asyncio.run(plugin_api.post_start({"source_id": "monitor-0", "threshold": "abc"}))
    assert out["ok"] is False and "threshold must be a number" in out["error"]
    out = asyncio.run(plugin_api.post_start({"source_id": "monitor-0", "threshold": float("nan")}))
    assert out["ok"] is False and "threshold must be a finite number" in out["error"]
    out = asyncio.run(plugin_api.post_start({"source_id": "monitor-0", "interval_ms": 700000}))
    assert out["ok"] is False and "interval_ms" in out["error"]
    assert resolved == [], "invalid start payloads must fail before resolving/probing a source"


def test_engine_interval_is_capped_at_ten_minutes(paths: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = plugin_api._Engine()
    monkeypatch.setattr(plugin_api, "release_camera", lambda: None)
    monkeypatch.setattr(plugin_api._Engine, "_run_guarded", lambda self, *a, **k: None)
    engine.start({"id": "monitor-0", "kind": "monitor"}, 10**9, 85.0)
    engine._thread.join(timeout=2)
    assert engine.interval_ms == 600_000
    engine.stop()


def test_concurrent_start_and_stop_are_serialized(paths: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The public wrappers must not interleave event assignment with stop signaling."""
    engine = plugin_api._Engine()
    monkeypatch.setattr(plugin_api, "release_camera", lambda: None)
    entered = threading.Event()
    release = threading.Event()
    monkeypatch.setattr(
        plugin_api._Engine,
        "_run_guarded",
        lambda self, *args, **kwargs: (entered.set(), release.wait(2)),
    )
    starter = threading.Thread(
        target=engine.start,
        args=({"id": "monitor-0", "kind": "monitor"}, 5000, 85.0),
    )
    stopper = threading.Thread(target=engine.stop)
    starter.start()
    assert entered.wait(2)
    stopper.start()
    time.sleep(0.05)
    assert stopper.is_alive()
    release.set()
    starter.join(timeout=3)
    stopper.join(timeout=3)
    assert not starter.is_alive() and not stopper.is_alive()
    assert engine._thread is None
    assert engine._stop.is_set()
