from __future__ import annotations

import hashlib
import os
from types import SimpleNamespace

import pytest


def test_shadow_execution_passes_frozen_binding_to_loader(monkeypatch):
    from fx.shadow import runner
    from fx.strategies import loader

    binding = {"cot_data_manifest_sha256": "a" * 64, "cot_live_feed_id": "d" * 64}
    seen = {}

    class Strategy:
        def on_bar(self, _ctx):
            return None

    class Journal:
        def strategy_bytes(self):
            return b"strategy"

    monkeypatch.setattr(runner, "deps_sha256", lambda: {"combined": "deps"})
    monkeypatch.setattr(runner, "ForwardExecution", lambda _settings, strategy:
                        SimpleNamespace(strategy=strategy))
    cot_store = SimpleNamespace(base_manifest_sha256="a" * 64, live_manifest_sha256="e" * 64,
                                composite_manifest_sha256="f" * 64, feed_id="d" * 64)
    opened = {}
    def open_pinned_store(got_binding, *, index_sha256=None):
        opened.update(binding=got_binding, index_sha256=index_sha256)
        return cot_store
    monkeypatch.setattr(loader, "open_live_cot_store", open_pinned_store)
    monkeypatch.setattr(loader, "load_class", lambda path, *, cot_binding=None, cot_store=None:
                        seen.update(path=path, cot_binding=cot_binding, cot_store=cot_store) or Strategy)
    settings = {"deps_sha256": "deps", "code_sha256": __import__("hashlib").sha256(b"strategy").hexdigest(),
                "strategy": "fixture", "cot_binding": binding,
                "cot_live_manifest_sha256": "1" * 64}
    execution = runner._new_execution(Journal(), settings)
    assert seen["cot_binding"] == binding
    assert seen["cot_store"] is cot_store
    assert opened == {"binding": binding, "index_sha256": "1" * 64}
    assert isinstance(execution.strategy, Strategy)


def test_shadow_cot_evidence_is_required_after_first_decision(monkeypatch):
    from fx.shadow import runner
    from fx.data import cot_context

    binding = {"requirements_sha256": "b" * 64}
    strategy = SimpleNamespace(cot_evidence=lambda: {"evidence_sha256": "c" * 64})
    execution = SimpleNamespace(strategy=strategy, n_decisions=1)
    monkeypatch.setattr(cot_context, "validate_cot_evidence", lambda evidence, got, **kwargs: got == binding)
    assert runner._cot_evidence(execution, binding) == {"evidence_sha256": "c" * 64}
    monkeypatch.setattr(cot_context, "validate_cot_evidence", lambda *_, **__: False)
    with pytest.raises(ValueError, match="逐決策證據"):
        runner._cot_evidence(execution, binding)


def test_shadow_replay_accepts_new_head_when_selected_cot_observation_is_identical():
    import pandas as pd
    from fx.data.cot_context import adapt_strategy, validate_cot_evidence
    from fx.shadow.runner import _check_cot_replay

    requirement = [{"id": "eur", "contract_code": "099741", "report_type": "legacy",
                    "category": "noncommercial", "series": "futures_only", "fields": ["net"]}]
    binding = {"cot_data_manifest_sha256": "d" * 64, "cot_live_feed_id": "f" * 64,
               "requirements_sha256": None, "requirements": requirement}

    class Strategy:
        COT_REQUIREMENTS = requirement
        def on_bar(self, ctx):
            return ctx.cot.as_of("eur").values["net"]

    class Context:
        now = pd.Timestamp("2023-11-10T20:31:01Z")

    class Store:
        base_manifest_sha256 = "d" * 64
        source_file_sha256s = ("e" * 64,)
        feed_id = "f" * 64
        def __init__(self, head):
            self.live_manifest_sha256 = head
            self.composite_manifest_sha256 = hashlib.sha256(head.encode()).hexdigest()
        def as_of(self, *_args, **_kwargs):
            return SimpleNamespace(market_code="099741", report_type="legacy", category="noncommercial",
                series="futures_only", report_date="2023-11-03", available_at_utc=Context.now - pd.Timedelta(seconds=1),
                available_after_utc=None, release_precision="verified_receipt", version_sha256="a" * 64,
                raw_row_sha256="b" * 64, source_sha256="c" * 64, source_sha256s=("e" * 64,),
                source_url="https://www.cftc.gov/report", source_row=42, values={"net": 20},
                base_manifest_sha256="d" * 64, live_manifest_sha256=self.live_manifest_sha256,
                composite_manifest_sha256=self.composite_manifest_sha256,
                live_release_receipt_sha256="9" * 64)

    evidence = []
    for head in ("1" * 64, "2" * 64):
        strategy = adapt_strategy(Strategy(), Store(head))
        strategy.on_bar(Context())
        evidence.append(strategy.evidence())
    old, current = evidence
    binding["requirements_sha256"] = old["requirements_sha256"]
    assert old["composite_manifest_sha256"] != current["composite_manifest_sha256"]
    assert old["decision_chain_sha256"] == current["decision_chain_sha256"]
    assert old["evidence_sha256"] != current["evidence_sha256"]
    assert validate_cot_evidence(old, binding, require_live=True,
                                 expected_live_manifest_sha256="1" * 64)
    assert validate_cot_evidence(current, binding, require_live=True,
                                 expected_live_manifest_sha256="2" * 64)
    execution = SimpleNamespace(strategy=SimpleNamespace(cot_evidence=lambda: current), n_decisions=1)
    _check_cot_replay(execution,
                      {"cot_binding": binding, "cot_live_manifest_sha256": "2" * 64,
                       "cot_composite_manifest_sha256": current["composite_manifest_sha256"]},
                      {"cot_evidence": old})


def test_shadow_worker_resolves_private_cot_cache_only_for_bound_request(tmp_path, monkeypatch):
    from fx.shadow import worker

    monkeypatch.setenv("FX_COT_DATA_DIR", "before-test")
    assert worker._set_worker_cot_cache(None) is None
    assert os.environ["FX_COT_DATA_DIR"] == "before-test"
    worker_root = tmp_path / ".fx-shadow-worker"
    worker_root.mkdir()
    monkeypatch.chdir(worker_root)
    assert worker._set_worker_cot_cache({"cot_live_feed_id": "a" * 64}) == worker_root / "cache" / "cot"

    (worker_root / "cache").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    with pytest.raises(ValueError, match="must not be a symlink"):
        worker._set_worker_cot_cache({"cot_live_feed_id": "a" * 64})


def test_non_cot_strategy_loading_never_opens_cot_cache(tmp_path, monkeypatch):
    from fx.data import config
    from fx.strategies.loader import load_class

    code_dir = tmp_path / "plain"
    code_dir.mkdir()
    (code_dir / "strategy.py").write_text(
        "DEFAULTS = {}\nclass Strategy:\n    def on_bar(self, ctx):\n        return None\n", encoding="utf-8")
    monkeypatch.setattr(config, "cot_data_dir", lambda: (_ for _ in ()).throw(AssertionError("unexpected COT access")))
    assert load_class(code_dir).__name__ == "Strategy"


def test_shadow_refresh_pins_new_live_index_and_rebuilds_local_state(monkeypatch):
    import pandas as pd
    from fx.shadow import runner

    binding = {"cot_live_feed_id": "f" * 64}
    current_store = SimpleNamespace(live_manifest_sha256="1" * 64,
                                    composite_manifest_sha256="2" * 64)
    replay = SimpleNamespace(advanced=None)
    replay.advance = lambda market: setattr(replay, "advanced", market)
    replay.snapshot = lambda: {"state": "same"}
    replay.ledgers = lambda: {"trades": [], "orders": [], "rejects": []}
    monkeypatch.setattr("fx.strategies.loader.open_live_cot_store", lambda _binding: current_store)
    monkeypatch.setattr("fx.strategies.loader.peek_live_cot_head_sha256", lambda _binding: "1" * 64)
    monkeypatch.setattr(runner, "_new_execution", lambda _journal, settings: replay)
    monkeypatch.setattr(runner, "_check_cot_replay", lambda *_args: None)
    existing = pd.DataFrame({"time": [pd.Timestamp("2023-01-01T00:00:00Z")]})
    pipeline = SimpleNamespace(
        config={"cot_binding": binding, "cot_live_manifest_sha256": "old-head"},
        run_settings={"cot_binding": binding, "cot_live_manifest_sha256": "old-head"},
        host=None, journal=object(), market=existing,
        status={"execution": {"state": "same"}},
        ledgers={"trades": [], "orders": [], "rejects": []},
        execution=SimpleNamespace())
    runner.Pipeline._refresh_cot_index(pipeline)
    assert pipeline.execution is replay
    assert replay.advanced is existing
    assert pipeline.run_settings["cot_live_manifest_sha256"] == "1" * 64
    assert pipeline.run_settings["cot_composite_manifest_sha256"] == "2" * 64


def test_shadow_refresh_same_small_head_pin_skips_timeline_rebuild(monkeypatch):
    from fx.shadow import runner

    binding = {"cot_data_manifest_sha256": "a" * 64, "cot_live_feed_id": "f" * 64}
    settings = {"cot_binding": binding, "cot_live_manifest_sha256": "1" * 64,
                "cot_extension_manifest_sha256": "d548d4780693bfd608a800196d55e337c883e47293159fb4a873bd233a13b7c2"}
    monkeypatch.setattr("fx.strategies.loader.peek_live_cot_head_sha256", lambda _binding: "1" * 64)
    monkeypatch.setattr("fx.strategies.loader.open_live_cot_store",
                        lambda *_args, **_kwargs: pytest.fail("same HEAD must skip timeline reconstruction"))
    pipeline = SimpleNamespace(config=settings, run_settings=dict(settings))
    runner.Pipeline._refresh_cot_index(pipeline)


def test_non_cot_shadow_refresh_does_not_resolve_any_cot_path(monkeypatch):
    from fx.shadow import runner

    monkeypatch.setattr("fx.strategies.loader.open_live_cot_store",
                        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("unexpected COT access")))
    pipeline = SimpleNamespace(config={}, run_settings={}, host=None)
    runner.Pipeline._refresh_cot_index(pipeline)
    assert pipeline.run_settings is pipeline.config
