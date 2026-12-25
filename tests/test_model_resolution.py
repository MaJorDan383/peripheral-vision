"""The session model resolves across the process boundary, and Hermes' chain is a rung.

Two rules these pin:

1. The dashboard API runs in the plugin host child (``plugins.isolation: host``), where the
   gateway's ``_sessions`` registry does not exist. The resolver must then answer from the
   profile session store — the same store ``DashboardServices.recent_sessions`` reads — whose
   ``model`` cell is the provider-qualified model of the on-screen conversation, with the
   routed provider from ``model_config._context_route`` (else the billing provider). Without
   this, every frame silently went to ``config.yaml``'s default.
2. When the session model cannot see and no ``auxiliary.vision`` pick is set, the describe
   route walks Hermes' own fallback list — proven, then declared, then the user's
   ``fallback_providers`` chain, then name-suggested — before giving up. The chain entries
   outrank name guesses (the user listed them as usable) but not declared/proven vision.

All live edges are stubbed: no config, no keys, no network, no real store.
"""
from __future__ import annotations

import sys
import types
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).parent.parent / "dashboard"))

import plugin_api as cv  # noqa: E402

# ── _stored_session_route: the store is the cross-process truth ──────────────


@dataclass
class _Record:
    """Just the cells the resolver reads off a SessionRecord."""
    model: str | None
    billing_provider: str | None = ""
    model_config: dict = field(default_factory=dict)


class _FakeSessions:
    def __init__(self, records: dict[str, _Record], owned: set[str] | None = None):
        self.records = records
        self.owned = owned if owned is not None else set(records)

    def owns_session(self, sid):
        return str(sid) in self.owned

    def get(self, sid):
        return self.records.get(str(sid))


class _FakeReader:
    def __init__(self, sessions):
        self.sessions = sessions


def _store_with(monkeypatch, records, owned=None, scope_dir=Path("C:/probe/home")):
    """Point the resolver's store read at an in-memory fake."""
    import contextlib

    sessions = _FakeSessions(records, owned)

    class fake_assembly:
        @staticmethod
        def profile_scope():
            return SimpleNamespace(profile_dir=scope_dir, name="default")

        @staticmethod
        @contextlib.contextmanager
        def open_persistence_reader(profile_dir):
            yield _FakeReader(sessions)

    monkeypatch.setitem(sys.modules, "persistence_assembly", fake_assembly)
    monkeypatch.setitem(sys.modules, "persistence.conversation.sessions", types.ModuleType("persistence.conversation.sessions"))
    sessions_mod = sys.modules["persistence.conversation.sessions"]
    sessions_mod.SessionId = str
    monkeypatch.setattr(cv, "_STORED_ROUTE_CACHE", {})
    yield sessions


def test_the_store_model_and_routed_provider_answer_for_a_known_session(monkeypatch):
    """`auto/best-coding` on the store with `_context_route.provider=om-combos` resolves to om-combos."""
    rec = _Record(model="auto/best-coding",
                  model_config={"_context_route": {"provider": "om-combos", "model": "auto/best-coding"}})
    list(_store_with(monkeypatch, {"local-abc": rec}))
    assert cv._stored_session_route("local-abc") == ("om-combos", "auto/best-coding")


def test_billing_provider_backfills_when_no_context_route(monkeypatch):
    rec = _Record(model="deepseek/deepseek-v4-flash", billing_provider="commandcode")
    list(_store_with(monkeypatch, {"local-abc": rec}))
    assert cv._stored_session_route("local-abc") == ("commandcode", "deepseek/deepseek-v4-flash")


def test_an_unowned_session_reads_empty(monkeypatch):
    """A session the store does not own must NOT be answered with a guess."""
    rec = _Record(model="auto/best-coding", model_config={"_context_route": {"provider": "om-combos"}})
    list(_store_with(monkeypatch, {"local-abc": rec}, owned=set()))
    assert cv._stored_session_route("local-abc") == ("", "")


def test_a_model_less_row_reads_empty(monkeypatch):
    list(_store_with(monkeypatch, {"local-abc": _Record(model=None)}))
    assert cv._stored_session_route("local-abc") == ("", "")


def test_a_store_failure_reads_empty_not_raises(monkeypatch):
    """A broken store must not break resolution — it falls through to the config default."""
    import contextlib

    class boom:
        @staticmethod
        def profile_scope():
            raise RuntimeError("store unavailable")

        @staticmethod
        @contextlib.contextmanager
        def open_persistence_reader(profile_dir):
            raise RuntimeError("store unavailable")
            yield  # pragma: no cover

    monkeypatch.setitem(sys.modules, "persistence_assembly", boom)
    monkeypatch.setattr(cv, "_STORED_ROUTE_CACHE", {})
    assert cv._stored_session_route("local-abc") == ("", "")


def test_repeated_reads_within_the_ttl_hit_the_store_once(monkeypatch):
    """The store read opens SQLite (tens of ms); a 2s TTL keeps the poll path cheap."""
    calls = {"n": 0}
    rec = _Record(model="auto/best-coding", model_config={"_context_route": {"provider": "om-combos"}})

    def counting_store(monkeypatch):
        import contextlib

        sessions = _FakeSessions({"local-abc": rec})

        class fake_assembly:
            @staticmethod
            def profile_scope():
                return SimpleNamespace(profile_dir=Path("C:/probe/home"), name="default")

            @staticmethod
            @contextlib.contextmanager
            def open_persistence_reader(profile_dir):
                calls["n"] += 1
                yield _FakeReader(sessions)

        monkeypatch.setitem(sys.modules, "persistence_assembly", fake_assembly)
        monkeypatch.setitem(sys.modules, "persistence.conversation.sessions", types.ModuleType("persistence.conversation.sessions"))
        sys.modules["persistence.conversation.sessions"].SessionId = str

    counting_store(monkeypatch)
    monkeypatch.setattr(cv, "_STORED_ROUTE_CACHE", {})
    a = cv._stored_session_route("local-abc")
    b = cv._stored_session_route("local-abc")
    assert (a, b) == (("om-combos", "auto/best-coding"),) * 2
    assert calls["n"] == 1, "the second read inside the TTL must be served from the cache"


def test_the_live_lookup_falls_through_to_the_store(monkeypatch):
    """No record in this process' registry (host isolation): the store answers."""
    rec = _Record(model="auto/best-coding",
                  model_config={"_context_route": {"provider": "om-combos"}})
    monkeypatch.setattr(cv, "_live_session_record", lambda sid: None)
    list(_store_with(monkeypatch, {"local-abc": rec}))
    assert cv._live_session_model("local-abc") == ("om-combos", "auto/best-coding")


# ── the fallback chain is a rung of the vision fallback list ─────────────────


def _fallback_cfg() -> dict:
    cfg = {
        "model": {"provider": "commandcode", "default": "deepseek-v4.1-flash"},
        "fallback_providers": [
            {"provider": "om-combos", "model": "auto/best-coding"},
            {"provider": "strata", "model": "glimmer-gsq-rco-iq3_s"},
        ],
    }
    return cfg


def _chain_route(monkeypatch, cfg, tmp_path, *, specified=None, looks_multimodal=False):
    """Run `_route()` with a text-only session model and every live edge stubbed."""
    monkeypatch.setattr(cv, "_hermes_cfg", lambda ttl=5.0: cfg)
    monkeypatch.setattr(cv, "_active_model", lambda cfg, sid="": ("commandcode", "deepseek-v4.1-flash", "session"))
    monkeypatch.setattr(cv, "_specified_vision", (specified if specified is not None else (lambda cfg, p, m: False)))
    monkeypatch.setattr(cv, "_endpoint", lambda cfg, p, sid="": (f"http://resolved/{p}/v1", "key"))
    monkeypatch.setattr(cv, "_OBSERVED_CAPS", {})
    monkeypatch.setattr(cv, "OBSERVED_CAPS_PATH", tmp_path / "observed_caps.json")
    monkeypatch.setattr(cv, "_looks_multimodal", lambda name: looks_multimodal)
    return cv._route("sess-1")


def test_a_text_only_session_walks_the_fallback_chain(monkeypatch, tmp_path):
    """No aux pick: the chain's first entry becomes the describe route."""
    route = _chain_route(monkeypatch, _fallback_cfg(), tmp_path)
    assert route["source"] == "fallback_list"
    assert (route["provider"], route["model"]) == ("om-combos", "auto/best-coding")


def test_declared_vision_outranks_the_chain(monkeypatch, tmp_path):
    """A model declared `supports_vision: true` beats an undeclared chain entry."""
    cfg = _fallback_cfg()
    cfg["providers"] = {"omni": {"models": {"declared-vision": {"supports_vision": True}}}}
    route = _chain_route(monkeypatch, cfg, tmp_path)
    assert (route["provider"], route["model"]) == ("omni", "declared-vision")


def test_a_proven_describer_leads_the_chain(monkeypatch, tmp_path):
    cfg = _fallback_cfg()
    cfg["providers"] = {"relay": {"models": ["alias-vision"]}}
    route = _chain_route(monkeypatch, cfg, tmp_path, specified=lambda cfg, p, m: False)
    monkeypatch.setattr(cv, "_OBSERVED_CAPS", {("relay", "alias-vision"): True})
    route = cv._route("sess-1")
    assert (route["provider"], route["model"]) == ("relay", "alias-vision")


def test_the_chain_outranks_a_name_guess(monkeypatch, tmp_path):
    """A name-suggested model loses to a chain entry: the user listed the chain as usable."""
    cfg = _fallback_cfg()
    cfg["providers"] = {"relay": {"models": ["gpt-4o-vision-ish"]}}
    route = _chain_route(monkeypatch, cfg, tmp_path, looks_multimodal=True)
    assert (route["provider"], route["model"]) == ("om-combos", "auto/best-coding")


def test_the_chain_never_reproposes_the_dead_session_model(monkeypatch, tmp_path):
    cfg = _fallback_cfg()
    cfg["fallback_providers"] = [{"provider": "commandcode", "model": "deepseek-v4.1-flash"}]
    route = _chain_route(monkeypatch, cfg, tmp_path)
    assert route["source"] == "session", "the chain's only entry IS the dead model"


def test_legacy_fallback_model_dict_is_honored(monkeypatch, tmp_path):
    cfg = _fallback_cfg()
    del cfg["fallback_providers"]
    cfg["fallback_model"] = {"provider": "om-combos", "model": "auto/best-coding"}
    route = _chain_route(monkeypatch, cfg, tmp_path)
    assert route["source"] == "fallback_list"
    assert (route["provider"], route["model"]) == ("om-combos", "auto/best-coding")


def test_malformed_chain_entries_are_skipped(monkeypatch, tmp_path):
    cfg = _fallback_cfg()
    cfg["fallback_providers"] = ["nope", {"provider": "", "model": "x"}, {"provider": "om-combos", "model": ""}, 42]
    route = _chain_route(monkeypatch, cfg, tmp_path)
    assert route["source"] == "session", "no valid chain entry survived the garbage"


def test_chain_order_is_preserved(monkeypatch, tmp_path):
    """The chain's order is the walk order: the first entry wins even with a second one."""
    cfg = _fallback_cfg()
    cfg["fallback_providers"] = [
        {"provider": "strata", "model": "glimmer-gsq-rco-iq3_s"},
        {"provider": "om-combos", "model": "auto/best-coding"},
    ]
    route = _chain_route(monkeypatch, cfg, tmp_path)
    assert (route["provider"], route["model"]) == ("strata", "glimmer-gsq-rco-iq3_s")
