"""The private holdout stage (#103), exercised on invented data only."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import zlib

import pytest

from tennis_api.evaluation import holdout_run
from tennis_api.evaluation.candidates import LogisticCandidateFactory
from tennis_api.evaluation.data import SeasonSplits, holdout_key
from tennis_api.evaluation.elo import EloConfig
from tennis_api.evaluation.enwiki_run import PrivateOutputRefused, RunPlan
from tennis_api.evaluation.harness import candidate_configs
from tennis_api.evaluation.holdout_run import (
    HoldoutStageRefused,
    RegistrationFile,
    holdout_comparison,
    main,
    plan,
    prepare_stage,
    receipt,
    recorded_registration,
    register,
    require_private_inputs,
    run,
)
from tennis_api.evaluation.registry import (
    EvaluationLedger,
    EvaluationThresholds,
    HoldoutRefused,
)
from tennis_api.evaluation.synthetic import synthetic_dataset
from tennis_api.source_policy import load_policy

REPOSITORY = Path(__file__).resolve().parents[1]
POLICY = load_policy(REPOSITORY / "docs/data/historical_source_policy.json")
REGISTERED_AT = datetime(2026, 12, 20, tzinfo=timezone.utc)
RUN_AT = REGISTERED_AT + timedelta(hours=1)
QUICK_ELO = EloConfig(k_grid=(24.0, 32.0), half_life_grid=(None,), shrinkage_grid=(16.0,))
METRIC_KEYS = {"log_loss", "brier", "accuracy", "ece", "calibration_in_the_large", "overall"}
CANDIDATES = ("elo", "logistic", "surface_elo")
FILES = {
    "holdout.json", "predictions.json", "metrics.json", "comparison.json", "thresholds.json",
}


def catalog(elo: EloConfig = QUICK_ELO) -> dict[str, Any]:
    plan = RunPlan(candidates=(LogisticCandidateFactory(),), elo=elo, offsets=())
    return {factory.name: factory for factory in plan.factories()}


def payload(dataset, **overrides) -> dict[str, Any]:
    factories = [catalog()[name] for name in CANDIDATES]
    values: dict[str, Any] = {
        "schema_version": 1,
        "registration_id": "invented-holdout",
        "dataset_digest": dataset.digest,
        "candidates": candidate_configs(factories),
        "thresholds": EvaluationThresholds(min_fold_matches=10, baseline="elo").to_dict(),
        "evaluation_config": {"bootstrap_replicates": 5},
    }
    values.update(overrides)
    return values


def stage_for(dataset, *, elo: EloConfig = QUICK_ELO, **overrides):
    return prepare_stage(
        RegistrationFile.from_dict(payload(dataset, **overrides)),
        dataset,
        catalog(elo),
        policy=POLICY,
        as_of=RUN_AT.date(),
    )


def run_stage(stage, ledger, out, **extra):
    return run(stage, ledger, out, policy=POLICY, as_of=RUN_AT.date(), run_at=RUN_AT,
               code_version="test", **extra)


def _keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in _keys(item)}
    if isinstance(value, list):
        return {key for item in value for key in _keys(item)}
    return set()


def _files(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir()) if folder.exists() else []


@pytest.fixture(scope="module")
def dataset():
    return synthetic_dataset(players=32, events_per_season=4)


@pytest.fixture(scope="module")
def outcome(tmp_path_factory, dataset):
    root = tmp_path_factory.mktemp("private")
    ledger = EvaluationLedger(root / "ledger.jsonl")
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)
    summary = run_stage(stage, ledger, root / "reports" / "holdout")
    return root, ledger, stage, summary


# --- the registration file ------------------------------------------------------------


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda p: p["thresholds"].pop("max_ece"), "missing \\['max_ece'\\]"),
        (lambda p: p["thresholds"].update(extra=1), "unknown \\['extra'\\]"),
        (lambda p: p["thresholds"].update(min_fold_matches=True), "must be int"),
        (lambda p: p["thresholds"].update(min_fold_matches=10.5), "must be int"),
        (lambda p: p["thresholds"].update(max_ece="0.05"), "must be float"),
        (lambda p: p["thresholds"].update(max_ece=-1), "non-negative"),
        (lambda p: p["thresholds"].update(baseline=7), "must be a string"),
        (lambda p: p.update(schema_version=2), "schema_version"),
        (lambda p: p.update(candidates={}), "config_digest"),
        (lambda p: p.update(candidates=["elo"]), "config_digest"),
        (lambda p: p.update(registration_id=" "), "non-blank"),
        (lambda p: p.pop("dataset_digest"), "missing \\['dataset_digest'\\]"),
        (lambda p: p.update(holdout_override="x"), "unknown \\['holdout_override'\\]"),
        (lambda p: p["evaluation_config"].update(check_symmetry=1), "true or false"),
        (lambda p: p["evaluation_config"].update(harness_version="x"), "unknown"),
    ],
)
def test_the_registration_file_is_read_strictly(dataset, change, message):
    value = payload(dataset)
    change(value)
    with pytest.raises(HoldoutStageRefused, match=message):
        RegistrationFile.from_dict(value)


def test_the_registration_file_loads_from_json_and_refuses_unreadable_files(tmp_path, dataset):
    path = tmp_path / "registration.json"
    path.write_text(json.dumps(payload(dataset)))
    file = RegistrationFile.load(path)
    assert file.candidates == CANDIDATES
    assert file.thresholds.baseline == "elo" and file.config.bootstrap_replicates == 5
    path.write_text("{not json")
    with pytest.raises(HoldoutStageRefused, match="cannot read"):
        RegistrationFile.load(path)
    with pytest.raises(HoldoutStageRefused, match="cannot read"):
        RegistrationFile.load(tmp_path / "missing.json")


def test_the_threshold_baseline_must_be_a_registered_candidate(dataset):
    thresholds = EvaluationThresholds(baseline="ranking_baseline").to_dict()
    with pytest.raises(HoldoutStageRefused, match="baseline must be a registered candidate"):
        stage_for(dataset, thresholds=thresholds)


# --- binding to the dataset and the code ----------------------------------------------


def test_a_dataset_digest_other_than_the_pinned_one_is_refused(dataset):
    with pytest.raises(HoldoutStageRefused, match="dataset digest"):
        stage_for(dataset, dataset_digest="0" * 64)


def test_a_config_digest_other_than_the_codes_is_refused(dataset):
    pinned = payload(dataset)["candidates"] | {"logistic": "f" * 64}
    with pytest.raises(HoldoutStageRefused, match="config_digest differs .* logistic"):
        stage_for(dataset, candidates=pinned)
    with pytest.raises(HoldoutStageRefused, match="unknown candidates \\['nope'\\]"):
        stage_for(dataset, candidates=pinned | {"nope": "a" * 64})


def test_registration_binds_dataset_holdout_policy_config_and_each_candidate(tmp_path, dataset):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    stage = stage_for(dataset)
    summary = register(stage, ledger, REGISTERED_AT)
    (entry,) = ledger.entries()
    recorded = entry["registration"]
    assert entry["kind"] == "registration"
    assert recorded["dataset_digest"] == dataset.digest == summary["dataset_digest"]
    assert recorded["holdout_key"] == holdout_key(dataset, SeasonSplits.from_policy(POLICY))
    assert recorded["holdout_key"].endswith(":holdout:2025-2025")
    assert recorded["policy_version"] == POLICY["policy_version"]
    assert recorded["config_digest"] == stage.file.config.digest
    assert recorded["candidates"] == list(CANDIDATES)
    assert recorded["candidate_configs"] == payload(dataset)["candidates"]
    assert recorded["thresholds"] == payload(dataset)["thresholds"]
    assert recorded["registered_at"] == REGISTERED_AT.isoformat()
    assert entry["registration_digest"] == summary["registration_digest"]
    assert recorded_registration(ledger, "invented-holdout").digest == summary["registration_digest"]
    assert summary["ledger_tip"] == ledger.tip()
    assert not _keys(summary) & METRIC_KEYS
    # Registrations are immutable, so the same id is never registered twice.
    with pytest.raises(HoldoutStageRefused, match="already in the ledger"):
        register(stage, ledger, REGISTERED_AT + timedelta(minutes=1))
    assert len(ledger.entries()) == 1


def test_plan_shows_what_would_be_registered_and_claimed_and_writes_nothing(tmp_path, dataset):
    ledger = EvaluationLedger(tmp_path / "private" / "ledger.jsonl")
    stage = stage_for(dataset)
    before = plan(stage, ledger)
    assert _files(tmp_path) == []  # no ledger, lock or folder
    assert before["next"] == "register" and not before["registered"]
    assert before["prior_claims"] == 0 and before["ledger_entries"] == 0
    assert before["holdout_key"] == stage.holdout_key
    assert before["candidate_configs"] == payload(dataset)["candidates"]
    assert before["baselines"] == ["elo", "surface_elo"]
    assert before["events_by_partition"]["holdout"] > 0
    assert not _keys(before) & METRIC_KEYS
    assert "thresholds" not in before  # only their digest is shown
    registered = register(stage, ledger, REGISTERED_AT)
    after_files = _files(ledger.path.parent)
    after = plan(stage, ledger)
    assert after["next"] == "run" and after["registered"]
    assert after["registration_digest"] == registered["registration_digest"]
    assert after["ledger_tip"] == registered["ledger_tip"]
    assert _files(ledger.path.parent) == after_files
    assert ledger.holdout_claims(stage.holdout_key) == []


def test_running_without_a_registration_is_refused_before_any_claim(tmp_path, dataset):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    with pytest.raises(HoldoutStageRefused, match="run the register stage first"):
        run_stage(stage_for(dataset), ledger, tmp_path / "reports" / "out")
    assert not ledger.path.exists()
    assert _files(tmp_path) == []


def test_a_registration_made_on_another_dataset_is_refused_before_any_claim(tmp_path, dataset):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    register(stage_for(dataset), ledger, REGISTERED_AT)
    changed = synthetic_dataset(players=32, events_per_season=4, seed=8)
    stage = stage_for(changed, dataset_digest=changed.digest)
    assert stage.holdout_key == holdout_key(dataset, SeasonSplits.from_policy(POLICY))
    with pytest.raises(HoldoutStageRefused, match="\\['dataset_digest'\\]"):
        run_stage(stage, ledger, tmp_path / "reports" / "out")
    with pytest.raises(HoldoutStageRefused, match="\\['dataset_digest'\\]"):
        plan(stage, ledger)
    assert ledger.holdout_claims(stage.holdout_key) == []
    assert not (tmp_path / "reports").exists()


def test_a_registration_made_with_other_candidate_code_is_refused_before_any_claim(
    tmp_path, dataset
):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    register(stage_for(dataset), ledger, REGISTERED_AT)
    other = EloConfig(**{**QUICK_ELO.__dict__, "k_grid": (16.0,)})
    pinned = candidate_configs([catalog(other)[name] for name in CANDIDATES])
    assert pinned["elo"] != payload(dataset)["candidates"]["elo"]
    stage = stage_for(dataset, elo=other, candidates=pinned)
    with pytest.raises(HoldoutStageRefused, match="\\['candidate_configs'\\]"):
        run_stage(stage, ledger, tmp_path / "reports" / "out")
    changed = stage_for(dataset, evaluation_config={"bootstrap_replicates": 6})
    with pytest.raises(HoldoutStageRefused, match="\\['config_digest'\\]"):
        run_stage(changed, ledger, tmp_path / "reports" / "out")
    assert ledger.holdout_claims(stage.holdout_key) == []


# --- the one run -------------------------------------------------------------------------


def test_the_run_claims_once_and_writes_every_report_privately(outcome, dataset):
    root, ledger, stage, summary = outcome
    out = root / "reports" / "holdout"
    assert set(summary["files"]) == FILES
    assert _files(out) == sorted(FILES | {"run.json"})
    assert _files(root / "reports") == ["holdout"]  # no staging folder left
    for name, digest in summary["files"].items():
        assert hashlib.sha256((out / name).read_bytes()).hexdigest() == digest
    assert json.loads((out / "run.json").read_text()) == summary
    assert not _keys(summary) & METRIC_KEYS
    (claim,) = ledger.holdout_claims(stage.holdout_key)
    assert not claim["contaminated"] and claim["override_reason"] is None
    assert summary["ledger_tip_after_claim"] == claim["entry_hash"]
    assert summary["holdout_contaminated"] is False
    assert summary["folds"] == ["holdout-2025"]
    assert summary["registration_digest"] == claim["registration_digest"]
    assert [entry["kind"] for entry in ledger.entries()] == [
        "registration", "holdout_claim", "holdout_run",
    ]
    report = json.loads((out / "holdout.json").read_text())
    assert report["kind"] == "holdout" and report["lineage"]["candidate_configs_bound"] is True
    assert report["ledger_tip_after_claim"] == claim["entry_hash"]
    assert "predictions" not in _keys(report)
    # The checkpoint holds every scored prediction, so the comparison can be
    # recomputed from the private files alone.
    predictions = json.loads((out / "predictions.json").read_text())["holdout-2025"]
    metrics = json.loads((out / "metrics.json").read_text())["holdout-2025"]
    for provider, rows in predictions.items():
        assert len(rows) == metrics[provider]["predicted"]
        assert all(0 <= p <= 1 and y in (0, 1) for _, p, y in rows)


def test_the_reports_carry_metrics_with_event_clustered_uncertainty(outcome, dataset):
    root, ledger, stage, _ = outcome
    out = root / "reports" / "holdout"
    metrics = json.loads((out / "metrics.json").read_text())["holdout-2025"]
    assert set(metrics) == set(CANDIDATES)
    for entry in metrics.values():
        overall = entry["overall"]
        assert overall["matches"] == entry["predicted"] > 0
        assert set(overall["intervals"]) >= {"log_loss", "brier", "ece"}
        assert overall["reliability"]
    comparison = json.loads((out / "comparison.json").read_text())["holdout-2025"]
    assert set(comparison) == set(CANDIDATES)
    assert set(comparison["logistic"]) == {"elo", "surface_elo"}
    assert set(comparison["elo"]) == {"surface_elo"}
    entry = comparison["logistic"]["elo"]
    assert entry["shared"] > 0 and entry["events"] > 1
    for metric in ("log_loss", "brier"):
        difference = entry[f"{metric}_difference"]
        assert difference["mean"] == pytest.approx(entry[metric] - entry[f"baseline_{metric}"])
        low, high = difference["interval"]
        assert low < difference["mean"] < high and difference["standard_error"] > 0
    thresholds = json.loads((out / "thresholds.json").read_text())
    assert thresholds["registered"] == payload(dataset)["thresholds"]
    assert {item["provider"] for item in thresholds["results"]} == set(CANDIDATES)


def test_after_the_claim_every_stage_refuses_and_no_second_claim_is_written(
    outcome, tmp_path
):
    _, ledger, stage, _ = outcome
    entries = ledger.entries()
    with pytest.raises(HoldoutStageRefused, match="already claimed \\(1 claim"):
        run_stage(stage, ledger, tmp_path / "reports" / "again")
    with pytest.raises(HoldoutStageRefused, match="already claimed"):
        plan(stage, ledger)
    renamed = RegistrationFile(**{**stage.file.__dict__, "registration_id": "second"})
    with pytest.raises(HoldoutStageRefused, match="already claimed"):
        register(holdout_run.HoldoutStage(**{**stage.__dict__, "file": renamed}), ledger,
                 RUN_AT)
    assert ledger.entries() == entries
    assert not (tmp_path / "reports").exists()


def test_a_claim_written_by_a_concurrent_run_still_stops_this_one(
    tmp_path, dataset, monkeypatch
):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)
    recorded = recorded_registration(ledger, "invented-holdout")
    # Another process claims between this run's check and its own claim.
    monkeypatch.setattr(holdout_run, "_require_unclaimed", lambda *_: None)
    ledger.claim_holdout(recorded, RUN_AT, None)
    with pytest.raises(HoldoutRefused, match="already evaluated"):
        run_stage(stage, ledger, tmp_path / "reports" / "out")
    assert len(ledger.holdout_claims(stage.holdout_key)) == 1


def test_a_run_that_fails_after_its_claim_keeps_its_reports_and_names_the_tip(
    tmp_path, dataset, monkeypatch
):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)
    write = holdout_run._write

    def failing(folder, name, payload):
        if name == "thresholds.json":
            raise OSError("disk full")
        return write(folder, name, payload)

    monkeypatch.setattr(holdout_run, "_write", failing)
    with pytest.raises(OSError, match="disk full") as error:
        run_stage(stage, ledger, tmp_path / "reports" / "out")
    (claim,) = ledger.holdout_claims(stage.holdout_key)
    notes = "\n".join(error.value.__notes__)
    assert f"ledger tip after claim: {claim['entry_hash']}" in notes
    (kept,) = (tmp_path / "reports").iterdir()
    assert kept.name.startswith(".out.") and str(kept) in notes
    assert {"holdout.json", "predictions.json", "metrics.json", "comparison.json"} <= set(
        _files(kept)
    )


def test_the_checkpoint_is_written_before_anything_is_derived(tmp_path, dataset, monkeypatch):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)

    def failing(*_args, **_kwargs):
        raise RuntimeError("derivation failed")

    monkeypatch.setattr(holdout_run, "holdout_metrics", failing)
    with pytest.raises(RuntimeError, match="derivation failed") as error:
        run_stage(stage, ledger, tmp_path / "reports" / "out")
    (kept,) = (tmp_path / "reports").iterdir()
    assert _files(kept) == ["holdout.json", "predictions.json"]
    assert any(str(kept) in note for note in error.value.__notes__)


def test_a_failed_evaluation_leaves_no_staging_folder(tmp_path, dataset, monkeypatch):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)

    def failing(*_args, **_kwargs):
        raise RuntimeError("evaluation failed")

    monkeypatch.setattr(holdout_run, "evaluate_holdout", failing)
    with pytest.raises(RuntimeError, match="evaluation failed"):
        run_stage(stage, ledger, tmp_path / "reports" / "out")
    assert _files(tmp_path / "reports") == []
    assert ledger.holdout_claims(stage.holdout_key) == []


def test_an_evaluation_failing_after_its_claim_keeps_the_claims_receipt(
    tmp_path, dataset, monkeypatch
):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)

    def claims_then_fails(*_args, ledger, registration, run_at, override_reason, **_kwargs):
        ledger.claim_holdout(registration, run_at, override_reason)
        raise RuntimeError("evaluation failed after the claim")

    monkeypatch.setattr(holdout_run, "evaluate_holdout", claims_then_fails)
    with pytest.raises(RuntimeError, match="after the claim") as error:
        run_stage(stage, ledger, tmp_path / "reports" / "out")
    (claim,) = ledger.holdout_claims(stage.holdout_key)
    (kept,) = (tmp_path / "reports").iterdir()
    assert _files(kept) == ["claim.json"]
    assert any(str(kept) in note for note in error.value.__notes__)
    assert any(claim["entry_hash"] in note for note in error.value.__notes__)
    saved = json.loads((kept / "claim.json").read_text())
    assert saved["ledger_tip_after_claim"] == claim["entry_hash"]
    assert saved["claimed_at"] == claim["claimed_at"]
    assert saved["failure"] == "RuntimeError" and saved["claim_confirmed"] is True
    assert not _keys(saved) & METRIC_KEYS


def test_a_claim_lost_to_a_concurrent_run_writes_no_receipt_here(
    tmp_path, dataset, monkeypatch
):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)
    real = holdout_run.evaluate_holdout

    def other_run_claims_first(*args, ledger, registration, run_at, **kwargs):
        # Same registration and the same second: only the claim this run
        # itself wrote may be attributed to it.
        EvaluationLedger(ledger.path).claim_holdout(registration, run_at, None)
        return real(*args, ledger=ledger, registration=registration, run_at=run_at, **kwargs)

    monkeypatch.setattr(holdout_run, "evaluate_holdout", other_run_claims_first)
    with pytest.raises(HoldoutRefused, match="already evaluated") as error:
        run_stage(stage, ledger, tmp_path / "reports" / "out")
    assert len(ledger.holdout_claims(stage.holdout_key)) == 1
    assert _files(tmp_path / "reports") == []
    assert not any("receipt" in note for note in getattr(error.value, "__notes__", ()))


def test_only_an_empty_staging_folder_is_removed(tmp_path, dataset, monkeypatch):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)

    def swaps_in_a_full_folder(*_args, **_kwargs):
        (staged,) = (tmp_path / "reports").iterdir()
        (staged / "someone_elses.txt").write_text("kept\n")
        raise RuntimeError("evaluation failed")

    monkeypatch.setattr(holdout_run, "evaluate_holdout", swaps_in_a_full_folder)
    with pytest.raises(RuntimeError, match="evaluation failed"):
        run_stage(stage, ledger, tmp_path / "reports" / "out")
    (staged,) = (tmp_path / "reports").iterdir()
    assert (staged / "someone_elses.txt").read_text() == "kept\n"


def test_a_claim_written_but_not_acknowledged_keeps_its_receipt(tmp_path, dataset, monkeypatch):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)
    append = EvaluationLedger._append

    def fails_after_writing(self, entries, kind, payload):
        append(self, entries, kind, payload)
        raise OSError("fsync failed")

    monkeypatch.setattr(EvaluationLedger, "_append", fails_after_writing)
    with pytest.raises(OSError, match="fsync failed") as error:
        run_stage(stage, ledger, tmp_path / "reports" / "out")
    (claim,) = ledger.holdout_claims(stage.holdout_key)
    (kept,) = (tmp_path / "reports").iterdir()
    assert _files(kept) == ["claim.json"]
    saved = json.loads((kept / "claim.json").read_text())
    assert saved["ledger_tip_after_claim"] == claim["entry_hash"]
    assert saved["claim_confirmed"] is False
    notes = "\n".join(error.value.__notes__)
    assert claim["entry_hash"] in notes and str(kept) in notes and "may have been" in notes


@pytest.mark.parametrize("fits", [0, 1, 2, 3])  # the ledger's two reserves, then the checkpoint's two
def test_a_full_disk_refuses_the_run_before_any_claim(tmp_path, dataset, monkeypatch, fits):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)

    reserved = []

    def full(path, size):
        path.write_bytes(b"partial")
        reserved.append(path)
        if len(reserved) > fits:
            raise OSError("no space left")

    monkeypatch.setattr(holdout_run, "_reserve", full)
    with pytest.raises(OSError, match="no space left"):
        run_stage(stage, ledger, tmp_path / "reports" / "out")
    assert ledger.holdout_claims(stage.holdout_key) == []
    assert _files(tmp_path / "reports") == []
    assert len(reserved) == fits + 1 and not any(path.exists() for path in reserved)


def test_the_ledger_entries_get_their_reserved_space_and_the_checkpoint_keeps_its_own(
    tmp_path, dataset, monkeypatch
):
    ledger = EvaluationLedger(tmp_path / "private" / "ledger.jsonl")
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)
    before = ledger.path.stat().st_size
    reserved = {"ledger": [], "checkpoint": []}
    reserve, append = holdout_run._reserve, EvaluationLedger._append
    seen, sizes = [], []

    def noting(path, size):
        reserve(path, size)
        assert path.stat().st_size == size
        if path.parent == ledger.path.parent:
            reserved["ledger"].append(path)
        else:
            reserved["checkpoint"].append(path)

    def watching(self, entries, kind, payload):
        held = sum(path.exists() for path in reserved["ledger"])
        kept = sum(path.exists() for path in reserved["checkpoint"])
        saved = (reserved["checkpoint"][0].parent / "predictions.json").exists()
        seen.append((kind, held, kept, saved))
        sizes.append(ledger.path.stat().st_size)
        return append(self, entries, kind, payload)

    write = holdout_run._write

    def writing(folder, name, payload):
        # The predictions keep their own space and file entry while the report is written.
        if name == "holdout.json":
            assert [path.name for path in reserved["checkpoint"] if path.exists()] == [
                ".predictions.json.reserve"
            ]
        return write(folder, name, payload)

    monkeypatch.setattr(holdout_run, "_write", writing)
    monkeypatch.setattr(holdout_run, "_reserve", noting)
    monkeypatch.setattr(EvaluationLedger, "_append", watching)
    run_stage(stage, ledger, tmp_path / "reports" / "out")
    # The claim uses one reserve; the run's entry comes after the checkpoint.
    assert seen == [("holdout_claim", 1, 2, False), ("holdout_run", 0, 0, True)]
    assert sizes[0] == before
    assert ledger.path.stat().st_size - before < holdout_run._LEDGER_BYTES
    assert not list(tmp_path.rglob("*.reserve"))


def test_a_ledger_reserve_that_cannot_be_released_claims_nothing(tmp_path, dataset, monkeypatch):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)
    monkeypatch.setattr(holdout_run, "_reserve", lambda path, size: None)
    with pytest.raises(FileNotFoundError):
        run_stage(stage, ledger, tmp_path / "reports" / "out")
    assert ledger.holdout_claims(stage.holdout_key) == []
    assert _files(tmp_path / "reports") == []


def test_a_failed_run_entry_does_not_lose_the_saved_result(tmp_path, dataset, monkeypatch):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)

    def failing(*_args, **_kwargs):
        raise OSError("ledger disk full")

    monkeypatch.setattr(EvaluationLedger, "record_run", failing)
    with pytest.raises(OSError, match="ledger disk full"):
        run_stage(stage, ledger, tmp_path / "reports" / "out")
    (kept,) = (tmp_path / "reports").iterdir()
    assert _files(kept) == ["claim.json", "holdout.json", "predictions.json"]
    assert not list(tmp_path.rglob("*.reserve"))


def test_a_long_output_name_still_fits_the_ledgers_reserve(tmp_path, dataset):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)
    run_stage(stage, ledger, tmp_path / "reports" / ("o" * 230))
    assert len(ledger.holdout_claims(stage.holdout_key)) == 1


def test_registering_syncs_a_new_ledgers_folders(tmp_path, dataset, monkeypatch):
    ledger = EvaluationLedger(tmp_path / "new" / "private" / "ledger.jsonl")
    synced = []
    monkeypatch.setattr(
        holdout_run, "_sync", lambda path: synced.append((path, ledger.path.exists()))
    )
    register(stage_for(dataset), ledger, REGISTERED_AT)
    assert synced[:3] == [
        (tmp_path / "new" / "private", False), (tmp_path / "new", False), (tmp_path, False)
    ]
    assert synced[-1] == (tmp_path / "new" / "private", True)


def test_folders_another_process_made_are_synced_before_the_claim(tmp_path, dataset, monkeypatch):
    ledger = EvaluationLedger(tmp_path / "ledgers" / "private" / "ledger.jsonl")
    out = tmp_path / "shared" / "reports" / "out"
    out.parent.mkdir(parents=True)  # already visible, perhaps not yet durable
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)
    synced = []

    def noting(path):
        synced.append(path)
        if path == tmp_path / "shared":
            assert not ledger.holdout_claims(stage.holdout_key)

    monkeypatch.setattr(holdout_run, "_sync", noting)
    run_stage(stage, ledger, out)
    assert {tmp_path, tmp_path / "shared", tmp_path / "ledgers"} <= set(synced)


def test_a_folder_that_cannot_be_synced_is_refused_before_anything_is_recorded(
    tmp_path, dataset, monkeypatch
):
    ledger = EvaluationLedger(tmp_path / "private" / "ledger.jsonl")
    stage = stage_for(dataset)

    def failing(path):
        if path == blocked:
            raise PermissionError(path)

    monkeypatch.setattr(holdout_run, "_sync", failing)
    blocked = tmp_path
    with pytest.raises(HoldoutStageRefused, match="cannot be opened to sync"):
        register(stage, ledger, REGISTERED_AT)
    assert not ledger.path.exists()
    blocked = None
    register(stage, ledger, REGISTERED_AT)
    blocked = tmp_path / "drop"
    with pytest.raises(HoldoutStageRefused, match="cannot be opened to sync"):
        run_stage(stage, ledger, blocked / "new" / "out")
    assert ledger.holdout_claims(stage.holdout_key) == []


def test_every_report_is_synced_before_success(tmp_path, dataset, monkeypatch):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)
    out = tmp_path / "new" / "reports" / "out"
    sync, synced = holdout_run._sync, []

    def noting(path):
        sync(path)
        synced.append((path, out.exists()))

    monkeypatch.setattr(holdout_run, "_sync", noting)
    run_stage(stage, ledger, out)
    files = {path.name for path, _ in synced if path.parent.name.endswith(".run")}
    assert files == set(_files(out))
    assert {(tmp_path, False), (tmp_path / "new", False)} <= set(synced)
    assert synced[-1] == (out.parent, True)


def test_a_failed_sync_after_publishing_names_the_published_folder(tmp_path, dataset, monkeypatch):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)
    out = tmp_path / "reports" / "out"
    sync = holdout_run._sync

    def failing(path):
        if out.exists():
            raise OSError("sync failed")
        sync(path)

    monkeypatch.setattr(holdout_run, "_sync", failing)
    with pytest.raises(OSError, match="sync failed") as error:
        run_stage(stage, ledger, out)
    assert any(str(out) in note for note in error.value.__notes__)
    assert "holdout.json" in _files(out)


def test_the_reserved_space_covers_the_checkpoint(outcome):
    root, _, stage, _ = outcome
    out = root / "reports" / "holdout"
    sizes = holdout_run._checkpoint_sizes(stage)
    assert set(sizes) == {"holdout.json", "predictions.json"}
    assert all((out / name).stat().st_size < size for name, size in sizes.items())
    # The rows fit their own share, without the fixed allowance.
    assert (out / "predictions.json").stat().st_size < (
        sizes["predictions.json"] - holdout_run._PREDICTIONS_BYTES
    )


def test_the_reserved_space_grows_with_the_registered_reliability_bins(tmp_path, dataset):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    config = {"bootstrap_replicates": 0, "reliability_bins": 500}
    stage = stage_for(dataset, evaluation_config=config)
    register(stage, ledger, REGISTERED_AT)
    run_stage(stage, ledger, tmp_path / "out")
    report = json.loads((tmp_path / "out" / "holdout.json").read_text())
    (fold,) = report["folds"]
    for provider in fold["providers"]:
        summaries = [provider["overall"]]
        summaries += [item for group in provider["cohorts"].values() for item in group.values()]
        assert len(summaries) <= holdout_run._SUMMARIES
    size = (tmp_path / "out" / "holdout.json").stat().st_size
    # The bins fit their own share, without the fixed allowance.
    reserved = holdout_run._checkpoint_sizes(stage)["holdout.json"]
    assert size < reserved - holdout_run._REPORT_BYTES


def test_a_reserve_is_not_compressible(tmp_path):
    holdout_run._reserve(tmp_path / "r", (1 << 20) + 5)
    content = (tmp_path / "r").read_bytes()
    assert len(content) == (1 << 20) + 5
    assert len(zlib.compress(content)) >= len(content)


@pytest.mark.parametrize("name", sorted(holdout_run.BOOSTED_NAMES))
def test_a_boosted_candidate_without_the_ml_extra_is_refused_up_front(monkeypatch, name):
    boosted = pytest.importorskip("tennis_api.evaluation.boosted")
    monkeypatch.setattr(boosted, "_MISSING", ImportError("simulated missing xgboost"))
    with pytest.raises(HoldoutStageRefused, match="ml extra"):
        holdout_run.default_catalog(["elo", name])
    assert "elo" in holdout_run.default_catalog(["elo"])


@pytest.mark.parametrize("lost, saved", [
    ("holdout.json", "predictions.json"), ("predictions.json", "holdout.json"),
])
def test_one_failed_checkpoint_file_does_not_lose_the_other(
    tmp_path, dataset, monkeypatch, lost, saved
):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)
    write = holdout_run._write

    def failing(folder, name, payload):
        if name == lost:
            raise OSError("write failed")
        return write(folder, name, payload)

    monkeypatch.setattr(holdout_run, "_write", failing)
    with pytest.raises(OSError, match="write failed"):
        run_stage(stage, ledger, tmp_path / "reports" / "out")
    (kept,) = (tmp_path / "reports").iterdir()
    assert _files(kept) == sorted(["claim.json", saved])


def test_a_receipt_that_cannot_be_written_never_hides_the_evaluation_error(
    tmp_path, dataset, monkeypatch
):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)

    def claims_then_fails(*_args, ledger, registration, run_at, override_reason, **_kwargs):
        ledger.claim_holdout(registration, run_at, override_reason)
        raise RuntimeError("evaluation failed after the claim")

    def unwritable(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(holdout_run, "evaluate_holdout", claims_then_fails)
    monkeypatch.setattr(holdout_run, "_write", unwritable)
    with pytest.raises(RuntimeError, match="after the claim") as error:
        run_stage(stage, ledger, tmp_path / "reports" / "out")
    (claim,) = ledger.holdout_claims(stage.holdout_key)
    notes = "\n".join(error.value.__notes__)
    assert "could not be written (OSError)" in notes
    assert claim["entry_hash"] in notes
    assert "was kept" not in notes


def test_an_output_below_a_file_is_refused_before_any_claim(tmp_path, dataset):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    stage = stage_for(dataset)
    register(stage, ledger, REGISTERED_AT)
    (tmp_path / "reports").write_text("not a folder\n")
    for out in (tmp_path / "reports" / "out", tmp_path / "reports" / "deeper" / "out"):
        with pytest.raises(PrivateOutputRefused, match="is not a folder"):
            run_stage(stage, ledger, out)
        with pytest.raises(PrivateOutputRefused, match="is not a folder"):
            require_private_inputs(tmp_path / "registration.json", ledger.path, out)
    assert ledger.holdout_claims(stage.holdout_key) == []
    assert (tmp_path / "reports").read_text() == "not a folder\n"


def test_the_receipt_recovers_the_claim_tip_without_writing(outcome, dataset):
    root, ledger, stage, summary = outcome
    before = ledger.path.read_bytes()
    found = receipt(ledger, "invented-holdout")
    (claim,) = found["claims"]
    assert claim["ledger_tip_after_claim"] == summary["ledger_tip_after_claim"]
    assert claim["contaminated"] is False
    assert claim["registration_digest"] == summary["registration_digest"]
    (ran,) = found["runs"]
    assert ran["report_digest"] == summary["report_digest"]
    assert found["holdout_key"] == stage.holdout_key
    assert not _keys(found) & METRIC_KEYS
    assert ledger.path.read_bytes() == before
    with pytest.raises(HoldoutStageRefused, match="not in the ledger"):
        receipt(ledger, "unregistered")


def test_the_receipt_of_an_unclaimed_registration_lists_no_claim(tmp_path, dataset):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    register(stage_for(dataset), ledger, REGISTERED_AT)
    found = receipt(ledger, "invented-holdout")
    assert found["claims"] == [] and found["runs"] == []


# --- privacy and overlap guards ---------------------------------------------------------


@pytest.mark.parametrize(
    "where, message",
    [
        ("tracked", "inside the repository"),
        ("cache_root", "staged in the repository"),
        ("full", "not an empty folder"),
        ("ledger_in_out", "overlaps the report folder"),
        ("lock_is_out", "overlaps the report folder"),
        ("tracked_ledger", "inside the repository"),
    ],
)
def test_private_output_and_ledger_guards_run_before_any_claim(
    tmp_path, dataset, where, message
):
    repository = tmp_path / "repo"
    (repository / "cache").mkdir(parents=True)
    private = tmp_path / "private"
    ledger_path = private / "ledger.jsonl"
    out = private / "reports" / "out"
    if where == "tracked":
        out = repository / "docs" / "holdout"
    elif where == "cache_root":
        out = repository / "cache"
    elif where == "full":
        out.mkdir(parents=True)
        (out / "run.json").write_text("an older run\n")
    elif where == "ledger_in_out":
        ledger_path = out / "ledger.jsonl"
    elif where == "lock_is_out":
        out = private / "ledger.jsonl.lock"
    ledger = EvaluationLedger(ledger_path)
    stage = stage_for(dataset)
    if where not in ("ledger_in_out", "lock_is_out"):  # registering creates both
        register(stage, ledger, REGISTERED_AT)
    entries = ledger.entries()
    if where == "tracked_ledger":
        tracked = EvaluationLedger(repository / "ledger.jsonl")
        with pytest.raises(PrivateOutputRefused, match=message):
            run_stage(stage, tracked, out, repository=repository)
        assert not tracked.path.exists()
    else:
        with pytest.raises(PrivateOutputRefused, match=message):
            run_stage(stage, ledger, out, repository=repository)
    assert ledger.entries() == entries
    assert ledger.holdout_claims(stage.holdout_key) == []
    assert _files(repository) == ["cache"] and _files(repository / "cache") == []
    # The command runs the same checks before it reads or builds anything.
    if where == "tracked_ledger":
        ledger_path, out = repository / "ledger.jsonl", private / "reports" / "out"
    with pytest.raises(PrivateOutputRefused, match=message):
        require_private_inputs(tmp_path / "registration.json", ledger_path, out, repository)


def test_the_registration_file_must_be_private(tmp_path):
    repository = tmp_path / "repo"
    with pytest.raises(PrivateOutputRefused, match="inside the repository"):
        require_private_inputs(
            repository / "docs" / "registration.json", tmp_path / "ledger.jsonl", None, repository
        )
    require_private_inputs(
        repository / "cache" / "registration.json", repository / "cache" / "ledger.jsonl",
        repository / "cache" / "reports" / "holdout", repository,
    )


def test_the_comparison_refuses_a_report_of_another_dataset(outcome, dataset):
    _, _, stage, _ = outcome
    report = SimpleNamespace(lineage={"dataset_digest": "0" * 64}, folds=())
    with pytest.raises(ValueError, match="not the one the report was run on"):
        holdout_comparison(report, dataset, ["elo"])  # type: ignore[arg-type]


# --- the command -------------------------------------------------------------------------


def _args(stage: str, tmp_path: Path, *extra: str) -> list[str]:
    return [
        stage, "--registration", str(tmp_path / "registration.json"),
        "--raw-root", str(tmp_path / "missing"), "--manifest", str(tmp_path / "missing.json"),
        "--ledger", str(tmp_path / "ledger.jsonl"), *extra,
    ]


def test_the_command_refuses_a_tracked_output_before_reading_anything(tmp_path, capsys):
    code = main(_args("run", tmp_path, "--out", str(REPOSITORY / "docs" / "holdout")))
    assert code == 1
    assert "inside the repository" in capsys.readouterr().err
    assert not (REPOSITORY / "docs" / "holdout").exists()
    assert _files(tmp_path) == []


def test_the_command_refuses_a_tracked_ledger_or_registration(tmp_path, capsys):
    for flag in ("--ledger", "--registration"):
        argv = _args("plan", tmp_path)
        argv[argv.index(flag) + 1] = str(REPOSITORY / "docs" / "private.json")
        assert main(argv) == 1
        assert "inside the repository" in capsys.readouterr().err
    assert _files(tmp_path) == []


def test_the_receipt_command_needs_no_dataset(tmp_path, dataset, capsys):
    (tmp_path / "registration.json").write_text(json.dumps(payload(dataset)))
    register(stage_for(dataset), EvaluationLedger(tmp_path / "ledger.jsonl"), REGISTERED_AT)
    code = main([
        "receipt", "--registration", str(tmp_path / "registration.json"),
        "--ledger", str(tmp_path / "ledger.jsonl"),
    ])
    assert code == 0
    assert json.loads(capsys.readouterr().out)["claims"] == []
    with pytest.raises(SystemExit):
        main([
            "plan", "--registration", str(tmp_path / "registration.json"),
            "--ledger", str(tmp_path / "ledger.jsonl"),
        ])


def test_out_belongs_to_the_run_stage_only(tmp_path):
    with pytest.raises(SystemExit):
        main(_args("plan", tmp_path, "--out", str(tmp_path / "out")))
    with pytest.raises(SystemExit):
        main(_args("run", tmp_path))
    with pytest.raises(SystemExit):
        main(_args("claim", tmp_path))


def test_the_command_plans_registers_and_runs_once(tmp_path, dataset, monkeypatch, capsys):
    from tennis_api.ingestion import enwiki_dataset, manifest

    monkeypatch.setattr(manifest, "read_manifest", lambda path: path)
    monkeypatch.setattr(
        enwiki_dataset, "build", lambda manifest, raw_root: SimpleNamespace(dataset=dataset)
    )
    monkeypatch.setattr(holdout_run, "default_catalog", lambda names: catalog())
    (tmp_path / "registration.json").write_text(json.dumps(payload(dataset)))

    def command(*argv: str) -> tuple[int, dict[str, Any] | str]:
        code = main(list(argv))
        captured = capsys.readouterr()
        return code, json.loads(captured.out) if code == 0 else captured.err

    code, planned = command(*_args("plan", tmp_path))
    assert code == 0 and planned["next"] == "register"
    assert not (tmp_path / "ledger.jsonl").exists()
    # Another name for the ledger locks the same file: the path is resolved,
    # so registering (a stage that takes the lock) through a symlink locks
    # beside the real ledger.
    (tmp_path / "alias").mkdir()
    (tmp_path / "ledger.jsonl").touch()
    (tmp_path / "alias" / "ledger.jsonl").symlink_to(tmp_path / "ledger.jsonl")
    argv = _args("register", tmp_path)
    argv[argv.index("--ledger") + 1] = str(tmp_path / "alias" / "ledger.jsonl")
    code, registered = command(*argv)
    assert code == 0 and registered["registration_id"] == "invented-holdout"
    assert (tmp_path / "ledger.jsonl.lock").exists()
    assert not (tmp_path / "alias" / "ledger.jsonl.lock").exists()
    code, planned = command(*_args("plan", tmp_path))
    assert code == 0 and planned["registration_digest"] == registered["registration_digest"]
    code, ran = command(*_args("run", tmp_path, "--out", str(tmp_path / "reports" / "holdout")))
    assert code == 0
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl", anchor=ran["ledger_tip_after_claim"])
    (claim,) = ledger.holdout_claims(ran["holdout_key"])
    assert ran["ledger_tip_after_claim"] == claim["entry_hash"]
    assert not _keys(ran) & METRIC_KEYS
    code, error = command(*_args("run", tmp_path, "--out", str(tmp_path / "reports" / "again")))
    assert code == 1 and "already claimed" in error
    code, error = command(*_args("plan", tmp_path, "--anchor", "f" * 64))
    assert code == 1 and "anchor" in error
    code, found = command(
        "receipt", "--registration", str(tmp_path / "registration.json"),
        "--ledger", str(tmp_path / "ledger.jsonl"), "--anchor", ran["ledger_tip_after_claim"],
    )
    assert code == 0 and found["claims"][0]["ledger_tip_after_claim"] == ran[
        "ledger_tip_after_claim"
    ]
    assert not (tmp_path / "alias" / "ledger.jsonl.lock").exists()
    assert len(ledger.holdout_claims(ran["holdout_key"])) == 1
