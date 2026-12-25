"""Releasing a holdout-confirmed model to the local app (#107), on invented data only."""

from __future__ import annotations

import dataclasses
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
from types import SimpleNamespace
from typing import Any

import pytest

from tennis_api.evaluation import enwiki_run, holdout_run, release as evaluation_release
from tennis_api.evaluation.candidates import CandidateUnavailable, LogisticCandidateFactory
from tennis_api.evaluation.data import digest_json
from tennis_api.evaluation.elo import EloConfig
from tennis_api.evaluation.enwiki_run import PrivateOutputRefused, RunPlan
from tennis_api.evaluation.harness import EvaluationConfig, PredictionUnavailable, candidate_configs
from tennis_api.evaluation.holdout_run import RegistrationFile, prepare_stage
from tennis_api.evaluation.registry import EvaluationLedger, EvaluationThresholds
from tennis_api.evaluation.release import (
    ReleaseRefused,
    encode_document,
    load_document,
    refit,
    release_refusal,
    verify_development,
    verify_holdout,
)
from tennis_api.evaluation.synthetic import synthetic_dataset
from tennis_api.model_registry import PromotionRefused, RegistryAction
from tennis_api.models.canonical import PlayerId, PredictionContext
from tennis_api.source_policy import load_policy
from web_interface import release as release_command, server
from web_interface.artifacts import RELEASED_KIND, RELEASED_LOADERS
from web_interface.config import LocalAppConfig
from web_interface.errors import ServiceError
from web_interface.release import main, plan, read_registry, release, rollback
from web_interface.services import LocalServices

REPOSITORY = Path(__file__).resolve().parents[1]
POLICY = load_policy(REPOSITORY / "docs/data/historical_source_policy.json")
REGISTERED_AT = datetime(2026, 12, 20, tzinfo=timezone.utc)
RUN_AT = REGISTERED_AT + timedelta(hours=1)
NOW = RUN_AT + timedelta(days=1)
QUICK_ELO = EloConfig(k_grid=(24.0, 32.0), half_life_grid=(None, 730.0), shrinkage_grid=(16.0,))
CANDIDATES = ("elo", "logistic", "surface_elo")
LENIENT = {"min_coverage": 0.0, "min_fold_matches": 10, "max_ece": 1.0, "baseline": "elo",
           "max_calibration_in_the_large": 1.0, "max_log_loss_regression": 1.0,
           "max_brier_regression": 1.0}
APPROVAL = {"approved_by": "fixture-owner", "reason": "Invented release."}
METRIC_KEYS = {"log_loss", "brier", "accuracy", "ece", "baseline_log_loss", "overall"}


def catalog() -> dict[str, Any]:
    run_plan = RunPlan(candidates=(LogisticCandidateFactory(),), elo=QUICK_ELO, offsets=())
    return {factory.name: factory for factory in run_plan.factories()}


def payload(dataset) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "registration_id": "invented-holdout",
        "dataset_digest": dataset.digest,
        "candidates": candidate_configs([catalog()[name] for name in CANDIDATES]),
        "thresholds": EvaluationThresholds(**LENIENT).to_dict(),
        "evaluation_config": {"bootstrap_replicates": 5},
    }


def _keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in _keys(item)}
    if isinstance(value, list):
        return {key for item in value for key in _keys(item)}
    return set()


def _tree(folder: Path) -> dict[str, bytes]:
    return {str(path.relative_to(folder)): path.read_bytes()
            for path in sorted(folder.rglob("*")) if path.is_file()}


def write_decisions(folder: Path, change) -> None:
    """Edit the invented development decisions and re-list the file's digest."""
    comparison = json.loads((folder / "comparison.json").read_text())
    change(comparison["release_decisions"])
    data = json.dumps(comparison).encode()
    (folder / "comparison.json").write_bytes(data)
    run = json.loads((folder / "run.json").read_text())
    run["files"]["comparison.json"] = hashlib.sha256(data).hexdigest()
    (folder / "run.json").write_text(json.dumps(run))


@pytest.fixture(scope="module")
def dataset():
    return synthetic_dataset(players=32, events_per_season=4, statistics=True)


@pytest.fixture(scope="module")
def stage(dataset):
    return prepare_stage(RegistrationFile.from_dict(payload(dataset)), dataset, catalog(),
                         policy=POLICY, as_of=RUN_AT.date())


@pytest.fixture(scope="module")
def recorded(tmp_path_factory, dataset, stage):
    """One invented holdout run and development run, shared read-only."""
    root = tmp_path_factory.mktemp("evidence")
    ledger = EvaluationLedger(root / "ledger.jsonl")
    holdout_run.register(stage, ledger, REGISTERED_AT)
    holdout_run.run(stage, ledger, root / "reports" / "holdout", policy=POLICY,
                    as_of=RUN_AT.date(), run_at=RUN_AT, code_version="test")
    enwiki_run.run(
        dataset, root / "reports" / "development", policy=POLICY, as_of=RUN_AT.date(),
        run_at=RUN_AT, code_version="test",
        plan=RunPlan(candidates=(LogisticCandidateFactory(),), elo=QUICK_ELO, offsets=(),
                     config=EvaluationConfig(bootstrap_replicates=0), eval_seasons=(2024,)))
    return root


@pytest.fixture
def evidence(tmp_path, recorded):
    """A private copy each test may change, with every model releasable but one Elo."""
    root = tmp_path / "evidence"
    shutil.copytree(recorded, root)
    metrics = json.loads((root / "reports/holdout/metrics.json").read_text())["holdout-2025"]
    weaker = max(("elo", "surface_elo"), key=lambda name: metrics[name]["overall"]["log_loss"])
    write_decisions(root / "reports/development", lambda decisions: decisions["logistic"].update(
        released=True, stronger_baseline=weaker))
    return SimpleNamespace(root=root, ledger=EvaluationLedger(root / "ledger.jsonl"),
                           holdout=root / "reports/holdout", metrics=metrics, baseline=weaker,
                           development=root / "reports/development")


@pytest.fixture
def pool(tmp_path):
    root = tmp_path / "pool"
    root.mkdir(mode=0o700)
    (root / "registry.json").write_text(json.dumps(
        {"schema_version": 1, "revision": "synthetic-review-1", "players": [], "aliases": []}))
    (root / "events.json").write_text(json.dumps({"schema_version": 1, "events": {}}))
    return root


def run_plan(stage, evidence, pool):
    return plan(stage, evidence.ledger, evidence.holdout, evidence.development, pool)


def run_release(stage, evidence, pool, provider, **overrides):
    return release(stage, evidence.ledger, evidence.holdout, evidence.development, pool, provider,
                   **{"code_version": "test", "now": NOW, **APPROVAL, **overrides})


def context_for(dataset, cutoff=NOW, **changes) -> PredictionContext:
    event = max(dataset.events, key=lambda item: item.start_date)
    match = next(item for item in dataset.matches if item.event_id == event.event_id)
    values = {"event": event, "player1_id": match.player1_id, "player2_id": match.player2_id,
              "round_number": 1, "cutoff": cutoff, **changes}
    return PredictionContext(**values)


def app(tmp_path, pool, loaders=RELEASED_LOADERS) -> LocalServices:
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    return LocalServices(LocalAppConfig(data_root=data, pool_root=pool, provider_loaders=loaders))


# --- plan ------------------------------------------------------------------------------


def test_plan_lists_what_may_be_released_and_writes_nothing(stage, evidence, pool, tmp_path):
    before = _tree(tmp_path)
    summary = run_plan(stage, evidence, pool)
    assert _tree(tmp_path) == before
    assert summary["active_model"] is None and summary["artifacts"] == []
    assert evidence.baseline in summary["releasable"]
    other = ({"elo", "surface_elo"} - {evidence.baseline}).pop()
    assert summary["refused"][other] == "not_the_stronger_development_baseline"
    (claim,) = evidence.ledger.holdout_claims(stage.holdout_key)
    assert summary["ledger_tip_after_claim"] == claim["entry_hash"]
    assert not _keys(summary) & METRIC_KEYS


# --- the evidence ----------------------------------------------------------------------


def test_a_registration_or_run_missing_from_the_ledger_is_refused(stage, evidence, tmp_path):
    with pytest.raises(ReleaseRefused, match="is not in the ledger"):
        verify_holdout(stage, EvaluationLedger(tmp_path / "none.jsonl"), evidence.holdout)
    lines = evidence.ledger.path.read_text().splitlines(keepends=True)
    evidence.ledger.path.write_text("".join(lines[:1]))
    with pytest.raises(ReleaseRefused, match="exactly one clean claim; the ledger has 0"):
        verify_holdout(stage, evidence.ledger, evidence.holdout)
    evidence.ledger.path.write_text("".join(lines[:2]))
    with pytest.raises(ReleaseRefused, match="exactly one clean holdout run .* has 0"):
        verify_holdout(stage, evidence.ledger, evidence.holdout)


def test_a_contaminated_holdout_is_refused(stage, evidence):
    registration = holdout_run.recorded_registration(evidence.ledger, "invented-holdout")
    evidence.ledger.claim_holdout(registration, NOW, "invented second look")
    with pytest.raises(ReleaseRefused, match="has 2, 1 contaminated"):
        verify_holdout(stage, evidence.ledger, evidence.holdout)


def test_a_report_other_than_the_recorded_one_is_refused(stage, evidence):
    path = evidence.holdout / "holdout.json"
    report = json.loads(path.read_text())
    report["thresholds"][0]["passed"] = not report["thresholds"][0]["passed"]
    path.write_text(json.dumps(report))
    with pytest.raises(ReleaseRefused, match="is not the run recorded in the ledger"):
        verify_holdout(stage, evidence.ledger, evidence.holdout)
    path.unlink()
    with pytest.raises(ReleaseRefused, match="cannot read"):
        verify_holdout(stage, evidence.ledger, evidence.holdout)


@pytest.mark.parametrize("change", [
    lambda rows: rows.pop(),
    lambda rows: rows[0].__setitem__(1, 1 - rows[0][1] / 2),
    lambda rows: rows.append(rows[0]),
    lambda rows: rows[0].pop(),
    lambda rows: rows[0].__setitem__(2, float("inf")),
    lambda rows: rows[0].__setitem__(1, 10 ** 400),
])
def test_predictions_that_do_not_score_to_the_report_are_refused(stage, evidence, change):
    path = evidence.holdout / "predictions.json"
    predictions = json.loads(path.read_text())
    change(predictions["holdout-2025"]["logistic"])
    path.write_text(json.dumps(predictions))
    with pytest.raises(ReleaseRefused, match="predictions.json (does not match|is malformed)"):
        verify_holdout(stage, evidence.ledger, evidence.holdout)


def test_providers_that_disagree_on_an_outcome_are_refused(stage, evidence):
    path = evidence.holdout / "predictions.json"
    predictions = json.loads(path.read_text())
    rows = predictions["holdout-2025"]["logistic"]
    won, lost = (next(row for row in rows if row[2] == outcome) for outcome in (1, 0))
    won[0], lost[0] = lost[0], won[0]
    path.write_text(json.dumps(predictions))
    with pytest.raises(ReleaseRefused, match="gives one match two outcomes"):
        verify_holdout(stage, evidence.ledger, evidence.holdout)


@pytest.mark.parametrize("swapped", ["logistic", "baseline"])
def test_predictions_moved_to_another_match_are_refused(stage, evidence, monkeypatch, swapped):
    # Same outcome, so the scores and outcomes still agree with the report.
    path = evidence.holdout / "predictions.json"
    predictions = json.loads(path.read_text())
    name = evidence.baseline if swapped == "baseline" else swapped
    first, second = [row for row in predictions["holdout-2025"][name] if row[2] == 1][:2]
    assert first[1] != second[1]
    first[0], second[0] = second[0], first[0]
    path.write_text(json.dumps(predictions))
    holdout = verify_holdout(stage, evidence.ledger, evidence.holdout)
    decisions = verify_development(stage, evidence.development)
    monkeypatch.setattr(evaluation_release, "release_refusal", lambda *args: None)
    with pytest.raises(ReleaseRefused, match=f"refitting {name} does not reproduce"):
        refit(stage, "logistic", holdout, decisions, NOW)


def test_a_registration_file_other_than_the_recorded_one_is_refused(dataset, evidence):
    changed = payload(dataset)
    changed["thresholds"]["max_ece"] = 0.5
    other = prepare_stage(RegistrationFile.from_dict(changed), dataset, catalog(),
                          policy=POLICY, as_of=RUN_AT.date())
    with pytest.raises(holdout_run.HoldoutStageRefused, match="\\['thresholds'\\]"):
        verify_holdout(other, evidence.ledger, evidence.holdout)


def test_development_reports_must_be_intact_and_on_this_dataset(stage, evidence):
    folder = evidence.development
    original = (folder / "comparison.json").read_text()
    (folder / "comparison.json").write_text(original + " ")
    with pytest.raises(ReleaseRefused, match="not the ones its run.json lists"):
        verify_development(stage, folder)
    (folder / "comparison.json").write_text(original)
    assert set(verify_development(stage, folder)) == {"logistic"}
    other = dataclasses.replace(stage, dataset=synthetic_dataset(players=16, events_per_season=2))
    with pytest.raises(ReleaseRefused, match="not a development run on this dataset"):
        verify_development(other, folder)
    for change in ({"stronger_baseline": ["elo"]}, {"stronger_baseline": None}, {"released": 1}):
        write_decisions(folder, lambda decisions: decisions["logistic"].update(
            {"released": True, "stronger_baseline": "elo", **change}))
        with pytest.raises(ReleaseRefused, match="malformed"):
            verify_development(stage, folder)
    write_decisions(folder, lambda decisions: decisions["logistic"].pop("released"))
    with pytest.raises(ReleaseRefused, match="malformed"):
        verify_development(stage, folder)


def test_a_decision_about_another_configuration_is_ignored(stage, evidence):
    # Of the candidate, or of the baseline it was compared with.
    for name in ("logistic", evidence.baseline):
        configs = {**stage.file.candidate_configs, name: "0" * 64}
        other = dataclasses.replace(
            stage, file=dataclasses.replace(stage.file, candidate_configs=configs))
        assert verify_development(other, evidence.development) == {}


# --- which model may be released ----------------------------------------------------------


def test_the_release_rules(stage, evidence):
    holdout = verify_holdout(stage, evidence.ledger, evidence.holdout)
    decisions = {"logistic": {"released": True, "stronger_baseline": "elo"}}

    def scored(own: float, baseline: float):
        rows = {name: {"m1": (p, 1)} for name, p in (("logistic", own), ("elo", baseline))}
        return dataclasses.replace(holdout, predictions=rows)

    assert release_refusal("logistic", scored(0.7, 0.6), decisions) is None
    beaten = "stronger_baseline_not_beaten_on_holdout"
    assert release_refusal("logistic", scored(0.6, 0.7), decisions) == beaten
    assert release_refusal("logistic", scored(0.6, 0.6), decisions) == beaten  # a tie
    # The stronger labelled baseline can be released whether or not ML beat it.
    assert release_refusal("elo", scored(0.6, 0.7), decisions) is None
    assert release_refusal("surface_elo", holdout, decisions) == (
        "not_the_stronger_development_baseline")
    held = {"logistic": {"released": False, "stronger_baseline": "elo"}}
    assert release_refusal("logistic", scored(0.7, 0.6), held) == "not_released_on_development"
    assert release_refusal("elo", holdout, held) is None
    assert release_refusal("logistic", holdout, {}) == "no_development_decision"
    unregistered = {"logistic": {"released": True, "stronger_baseline": "ranking_baseline"}}
    assert release_refusal("logistic", holdout, unregistered) == "stronger_baseline_not_in_holdout"
    failed = dataclasses.replace(holdout, passed=frozenset())
    for name in CANDIDATES:
        assert release_refusal(name, failed, decisions) == "failed_registered_thresholds"
    assert release_refusal("nope", holdout, decisions) == "not_a_registered_candidate"
    ranked = dataclasses.replace(
        holdout, providers={"ranking_baseline": {}}, passed=frozenset({"ranking_baseline"}))
    assert release_refusal("ranking_baseline", ranked, decisions) == "baseline_cannot_be_stored"


# --- release, app and rollback --------------------------------------------------------------


def test_a_refused_release_writes_nothing(stage, evidence, pool, monkeypatch):
    before = _tree(pool)
    other = ({"elo", "surface_elo"} - {evidence.baseline}).pop()
    with pytest.raises(ReleaseRefused, match="not_the_stronger_development_baseline"):
        run_release(stage, evidence, pool, other)
    for missing in ({"approved_by": None}, {"approved_by": " "}, {"reason": None}, {"reason": ""}):
        with pytest.raises(ReleaseRefused, match="approver"):
            run_release(stage, evidence, pool, evidence.baseline, **missing)
    with monkeypatch.context() as patch:
        patch.setattr(release_command, "sha256", lambda data: "NOT-A-NAME" * 2)
        with pytest.raises(ReleaseRefused, match="does not accept"):
            run_release(stage, evidence, pool, evidence.baseline)
    for limit, name in (("MANIFEST_BYTES", "manifest"), ("MONITORING_BYTES", "monitoring")):
        with monkeypatch.context() as patch:
            patch.setattr(release_command, limit, 10)
            with pytest.raises(ReleaseRefused, match=f"{name}.json would exceed"):
                run_release(stage, evidence, pool, evidence.baseline)
        assert not (pool / "artifacts").exists()
    shared = SimpleNamespace(**{**vars(evidence), "ledger": EvaluationLedger(pool / ".release")})
    with pytest.raises(ReleaseRefused, match="share one lock file"):
        run_release(stage, shared, pool, evidence.baseline)
    before = _tree(pool)
    real_refit = release_command.refit

    def claimed_again(*args):
        model = real_refit(*args)
        registration = holdout_run.recorded_registration(evidence.ledger, "invented-holdout")
        evidence.ledger.claim_holdout(registration, NOW, "invented second look")
        return model

    real = evaluation_release._run_provider

    def drifted(*args):
        return dataclasses.replace(real(*args), predicted=1)

    monkeypatch.setattr(evaluation_release, "_run_provider", drifted)
    with pytest.raises(ReleaseRefused, match="does not reproduce the recorded holdout run"):
        run_release(stage, evidence, pool, evidence.baseline)
    assert _tree(pool) == before
    # A second claim recorded while the model was being refitted.
    monkeypatch.setattr(evaluation_release, "_run_provider", real)
    monkeypatch.setattr(release_command, "refit", claimed_again)
    with pytest.raises(ReleaseRefused, match="has 2, 1 contaminated"):
        run_release(stage, evidence, pool, evidence.baseline)
    assert {**_tree(pool), ".release.lock": b""} == {**before, ".release.lock": b""}


def test_a_baseline_is_released_promoted_and_served(stage, dataset, evidence, pool, tmp_path):
    (pool / "monitoring.json").write_text(json.dumps(
        {"schema_version": 1, "policy": {"schema_version": 1, "window": 77}}))
    summary = run_release(stage, evidence, pool, evidence.baseline)
    assert not _keys(summary) & METRIC_KEYS
    path = pool / "artifacts" / f"{summary['artifact']}.json"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == summary["artifact_sha256"]
    assert path.stat().st_mode & 0o077 == 0
    document, registry = read_registry(pool)
    assert document["policy"]["window"] == 77  # the rest of monitoring.json is kept
    assert [entry.action for entry in registry.entries] == [
        RegistryAction.REGISTER, RegistryAction.EVALUATE, RegistryAction.PROMOTE]
    assert registry.entries[-1].actor == "fixture-owner"
    assert registry.entries[-1].reason == "Invented release."
    active = registry.active_candidate()
    assert active.artifact_sha256 == summary["artifact_sha256"]
    recorded_evidence = registry.reference(registry.active())
    assert recorded_evidence.evaluation_digest == summary["report_digest"]
    assert recorded_evidence.registration_digest == summary["registration_digest"]
    assert recorded_evidence.log_loss == evidence.metrics[evidence.baseline]["overall"]["log_loss"]
    assert recorded_evidence.test_start > active.trained_through
    assert recorded_evidence.test_start.year == recorded_evidence.test_end.year == 2025

    services = app(tmp_path, pool)
    request = {"artifact": summary["artifact"], "context": context_for(dataset).to_dict()}
    answer = services.predict(request)
    assert answer["artifact_sha256"] == summary["artifact_sha256"]
    assert answer["prediction"]["model_version"] == summary["model_version"] == registry.active()
    # A file changed without changing its length is refused.
    original = path.read_bytes()
    path.write_bytes(original[:-1] + b" ")
    with pytest.raises(ServiceError, match="artifact_digest_mismatch"):
        services.predict(request)
    path.write_bytes(original)
    # Not promoted (any more): the same pinned file is refused.
    (pool / "monitoring.json").unlink()
    with pytest.raises(ServiceError, match="artifact_not_promoted"):
        services.predict(request)
    # No loader is on by default.
    with pytest.raises(ServiceError, match="no_provider_loader"):
        app(tmp_path, pool, loaders=()).predict(request)


def test_an_interrupted_release_is_not_served_and_can_be_finished(
    stage, dataset, evidence, pool, tmp_path, monkeypatch
):
    def stop(*args):
        raise OSError("invented failure")

    with monkeypatch.context() as patch:
        patch.setattr(release_command, "_write_registry", stop)
        with pytest.raises(OSError, match="invented failure"):
            run_release(stage, evidence, pool, evidence.baseline)
    (name,) = run_plan(stage, evidence, pool)["artifacts"]
    request = {"artifact": name, "context": context_for(dataset).to_dict()}
    with pytest.raises(ServiceError, match="artifact_not_promoted"):
        app(tmp_path, pool).predict(request)
    assert run_release(stage, evidence, pool, evidence.baseline)["artifact"] == name
    assert run_plan(stage, evidence, pool)["artifacts"] == [name]
    app(tmp_path, pool).predict(request)
    before = _tree(pool)
    with pytest.raises(ReleaseRefused, match="was released before"):
        run_release(stage, evidence, pool, evidence.baseline)
    assert _tree(pool) == before


def test_no_claim_can_be_recorded_while_a_release_is_committed(
    stage, evidence, pool, monkeypatch
):
    write, held = release_command._write_registry, []

    def checked(*args):
        with evidence.ledger.lock_path.open("a") as lock:
            with pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held.append(True)
        write(*args)

    # The lock is the same one for a ledger opened through a symlink.
    link = evidence.root / "link.jsonl"
    link.symlink_to(evidence.ledger.path)
    assert EvaluationLedger(link).lock_path == evidence.ledger.lock_path
    monkeypatch.setattr(release_command, "_write_registry", checked)
    run_release(stage, evidence, pool, evidence.baseline)
    assert held == [True]
    registration = holdout_run.recorded_registration(evidence.ledger, "invented-holdout")
    evidence.ledger.claim_holdout(registration, NOW, "invented second look")  # released again


def test_a_later_release_can_be_rolled_back(stage, dataset, evidence, pool, tmp_path):
    first = run_release(stage, evidence, pool, evidence.baseline)
    other = ({"elo", "surface_elo"} - {evidence.baseline}).pop()
    write_decisions(evidence.development,
                    lambda decisions: decisions["logistic"].update(stronger_baseline=other))
    later = NOW + timedelta(hours=1)
    promoted = later + timedelta(minutes=5)  # the refit took a while
    second = run_release(stage, evidence, pool, other, now=later, clock=lambda: promoted)
    assert read_registry(pool)[1].active_since() == promoted
    services = app(tmp_path, pool)

    def served(name):
        return services.predict({"artifact": name, "context": context_for(dataset).to_dict()})

    served(second["artifact"])
    with pytest.raises(ServiceError, match="artifact_not_promoted"):
        served(first["artifact"])
    after = {"approved_by": "fixture-owner", "reason": "Worse.", "now": later + timedelta(hours=1)}
    with pytest.raises(ReleaseRefused, match="no artifact named nope"):
        rollback(pool, "nope", **after)
    with pytest.raises(ReleaseRefused, match="approver"):
        rollback(pool, first["artifact"], approved_by="x", reason=None, now=after["now"])
    with pytest.raises(PromotionRefused, match="earlier promoted"):
        rollback(pool, second["artifact"], **after)
    summary = rollback(pool, first["artifact"], **after)
    assert summary["model_version"] == first["model_version"] == read_registry(pool)[1].active()
    # The running app follows the registry without a restart.
    assert served(first["artifact"])["artifact_sha256"] == first["artifact_sha256"]
    with pytest.raises(ServiceError, match="artifact_not_promoted"):
        served(second["artifact"])
    path = pool / "artifacts" / f"{second['artifact']}.json"
    path.write_bytes(path.read_bytes()[:-1] + b" ")
    with pytest.raises(ReleaseRefused, match="missing or changed"):
        rollback(pool, second["artifact"], **after)


def test_an_ml_candidate_keeps_its_fit_and_only_its_state_moves_on(
    stage, dataset, evidence, monkeypatch
):
    holdout = verify_holdout(stage, evidence.ledger, evidence.holdout)
    decisions = verify_development(stage, evidence.development)
    # Whether the candidate beat its baseline on the invented data is not the point.
    monkeypatch.setattr(evaluation_release, "release_refusal", lambda *args: None)
    # The last result's statistics are published two days after the result itself.
    data = evaluation_release.prepare(stage.dataset, stage.splits)
    last = next(item for item in reversed(data.matches)
                if item.match.match_id in data.statistics)
    published = max(item.release for item in data.matches) + timedelta(days=2)
    late = tuple(dataclasses.replace(stats, provenance=dataclasses.replace(
        stats.provenance, available_at=published, ingested_at=published))
        for stats in data.statistics[last.match.match_id])
    monkeypatch.setattr(evaluation_release, "prepare", lambda *args: dataclasses.replace(
        data, statistics={**data.statistics, last.match.match_id: late}))
    model = refit(stage, "logistic", holdout, decisions, NOW)
    fitted = model.provider
    assert model.state_as_of == published + timedelta(microseconds=1)
    assert set(late) <= set(fitted.features.store.statistics)
    assert model.trained_through < model.evidence.test_start <= fitted.features.as_of
    assert fitted.training_cutoff == model.evidence.test_start
    events = {event.event_id: event for event in dataset.events}
    trained = {match.event_id for match in dataset.matches
               if match.match_id in fitted.training_matches}
    assert max(events[event_id].start_date.year for event_id in trained) == 2024
    stored = {match.event_id for match in fitted.features.store.matches}
    assert max(events[event_id].start_date.year for event_id in stored) == 2026
    assert fitted.features.store.statistics
    data = encode_document(evaluation_release.build_document(model, "test"))
    assert data == encode_document(evaluation_release.build_document(model, "test"))
    loaded = load_document(data)
    context = context_for(dataset)
    assert loaded.predict(context) == fitted.predict(context)
    assert model.probes
    evaluation_release.require_same_predictions(model, data)
    # A match the model declines is compared by its reason, and is not enough alone.
    declined = context_for(dataset, cutoff=model.state_as_of - timedelta(seconds=1))
    evaluation_release.require_same_predictions(
        dataclasses.replace(model, probes=(*model.probes, declined)), data)
    for probes in ((), (declined,)):
        with pytest.raises(ReleaseRefused, match="declines every"):
            evaluation_release.require_same_predictions(
                dataclasses.replace(model, probes=probes), data)
    # An information cutoff before the stored results is refused, not answered.
    early = context_for(dataset, cutoff=model.state_as_of - timedelta(seconds=1))
    with pytest.raises(PredictionUnavailable, match="precedes"):
        loaded.predict(early)
    with pytest.raises(PredictionUnavailable, match="unknown_player_namespace"):
        loaded.predict(context_for(dataset, player1_id=PlayerId("atp:p1")))


@pytest.mark.parametrize("change", [
    lambda document: document.update(schema="other/1"),
    lambda document: document.update(kind="pickle"),
    lambda document: document.update(model_version="elo_baseline/1:other"),
    lambda document: document.update(state_as_of="2001-01-01T00:00:00+00:00"),
    lambda document: document["artifact"]["parameters"].update(k=32.0),
    lambda document: document["artifact"]["parameters"].update(k="0x1p99999"),
    lambda document: document["artifact"]["parameters"].update(k="nan"),
    lambda document: document["artifact"]["parameters"].update(slope_bo3="inf"),
    lambda document: document["artifact"]["parameters"].update(shrinkage="nan"),
    lambda document: document["artifact"]["parameters"].update(k="1e9999"),
    lambda document: document["artifact"]["config"].update(prior_rating="x"),
    lambda document: document["artifact"].pop("surface_aware"),
    lambda document: document["matches"][0].pop("surface"),
])
def test_a_malformed_released_file_is_refused(released_elo, change):
    document = json.loads(released_elo)
    change(document)
    with pytest.raises(ReleaseRefused):
        load_document(json.dumps(document).encode())
    artifact = SimpleNamespace(data=json.dumps(document).encode())
    with pytest.raises(ServiceError, match="invalid_artifact"):
        release_command.load_released_model(artifact)


@pytest.mark.parametrize("change", [
    {"k": "nan"}, {"k": "inf"}, {"slope_bo3": "inf"}, {"slope_bo5": "nan"},
    {"tuning_log_loss": "nan"}, {"shrinkage": "nan"}, {"half_life_days": "inf"},
    {"half_life_days": "0x0.0p+0"}, {"half_life_days": "-0x1.0p+3"},
])
def test_impossible_elo_parameters_are_refused(released_elo, change):
    stored = json.loads(released_elo)["artifact"]["parameters"]
    for allowed in ({}, {"shrinkage": "inf"}, {"half_life_days": None}):
        evaluation_release._elo_parameters({**stored, **allowed})
    with pytest.raises(ValueError, match="malformed Elo parameters"):
        evaluation_release._elo_parameters({**stored, **change})


@pytest.fixture(scope="module")
def released_elo(stage, recorded):
    holdout = verify_holdout(stage, EvaluationLedger(recorded / "ledger.jsonl"),
                             recorded / "reports/holdout")
    decisions = {"logistic": {"released": False, "stronger_baseline": "elo"}}
    model = refit(stage, "elo", holdout, decisions, NOW)
    return encode_document(evaluation_release.build_document(model, "test"))


def test_a_model_without_its_packages_is_refused_with_a_safe_code(monkeypatch):
    def missing(data):
        raise CandidateUnavailable("invented: install the ml extra")

    monkeypatch.setattr(release_command, "load_document", missing)
    with pytest.raises(ServiceError, match="artifact_dependency_missing"):
        release_command.load_released_model(SimpleNamespace(data=b""))


def test_the_apps_loader_answers_with_safe_codes(dataset, released_elo):
    provider = release_command.load_released_model(SimpleNamespace(data=released_elo))
    with pytest.raises(ServiceError, match="unknown_player_namespace"):
        provider.predict(context_for(dataset, player1_id=PlayerId("atp:p1")))
    as_of = datetime.fromisoformat(json.loads(released_elo)["state_as_of"])
    with pytest.raises(ServiceError, match="prediction_refused"):
        provider.predict(context_for(dataset, cutoff=as_of - timedelta(seconds=1)))


# --- the pool directory and the command -----------------------------------------------------


def test_a_pool_directory_in_the_repository_or_open_to_others_is_refused(
    stage, evidence, pool, tmp_path
):
    with pytest.raises(PrivateOutputRefused):
        release_command.require_pool_root(REPOSITORY / "docs")
    with pytest.raises(ReleaseRefused, match="not a folder"):
        release_command.require_pool_root(tmp_path / "missing")
    os.chmod(pool, 0o777)
    with pytest.raises(ReleaseRefused, match="untrusted_file_permissions"):
        run_release(stage, evidence, pool, evidence.baseline)
    os.chmod(pool, 0o700)
    (pool / "monitoring.json").write_text("{not json")
    with pytest.raises(ReleaseRefused, match="monitoring.json"):
        run_release(stage, evidence, pool, evidence.baseline)
    (pool / "monitoring.json").unlink()
    (pool / "artifacts").mkdir(mode=0o700)
    (pool / "artifacts" / "manifest.json").write_text('{"schema_version": 1}')
    with pytest.raises(ReleaseRefused, match="invalid_artifact_manifest"):
        run_release(stage, evidence, pool, evidence.baseline)


def test_the_command_plans_releases_and_rolls_back(
    dataset, evidence, pool, tmp_path, monkeypatch, capsys
):
    from tennis_api.ingestion import enwiki_dataset, manifest

    built = []
    monkeypatch.setattr(manifest, "read_manifest", lambda path: path)
    monkeypatch.setattr(enwiki_dataset, "build", lambda manifest, raw_root: (
        built.append(raw_root) or SimpleNamespace(dataset=dataset)))
    monkeypatch.setattr(release_command, "default_catalog", lambda names: catalog())
    registration = tmp_path / "registration.json"
    registration.write_text(json.dumps(payload(dataset)))
    claim = next(entry for entry in evidence.ledger.entries() if entry["kind"] == "holdout_claim")
    inputs = ["--pool-root", str(pool), "--registration", str(registration), "--raw-root", "raw",
              "--manifest", "manifest.json", "--ledger", str(evidence.ledger.path),
              "--anchor", claim["entry_hash"],
              "--holdout", str(evidence.holdout), "--development", str(evidence.development)]

    def command(*argv: str) -> tuple[int, Any]:
        code = main(list(argv))
        captured = capsys.readouterr()
        return code, json.loads(captured.out) if code == 0 else captured.err

    code, planned = command("plan", *inputs)
    assert code == 0 and evidence.baseline in planned["releasable"]
    builds = len(built)
    code, error = command("release", *inputs, "--provider", evidence.baseline, "--reason", "x")
    assert code == 1 and "--approved-by" in error and len(built) == builds  # refused early
    approval = ("--approved-by", "fixture-owner", "--reason", "Invented.")
    code, released = command("release", *inputs, "--provider", evidence.baseline, *approval)
    assert code == 0 and not _keys(released) & METRIC_KEYS
    code, error = command("rollback", "--pool-root", str(pool), "--to", released["artifact"],
                          *approval)
    assert code == 1 and "earlier promoted version" in error
    code, error = command("plan", *inputs[:1], str(REPOSITORY / "docs"), *inputs[2:])
    assert code == 1 and "inside the repository" in error
    for argv in (["plan", "--pool-root", str(pool)], ["release", *inputs],
                 ["plan", *inputs, "--provider", "elo"], ["rollback", "--pool-root", str(pool)]):
        with pytest.raises(SystemExit):
            main(argv)
    capsys.readouterr()


def test_the_app_enables_the_loader_only_with_its_flag(tmp_path, monkeypatch, capsys):
    configs = []

    def stop(config):
        configs.append(config)
        raise ServiceError("stopped")

    monkeypatch.setattr(server, "create_app", stop)
    monkeypatch.delenv("TENNIS_POOL_ROOT", raising=False)
    assert server.main([]) == 2 and server.main(["--released-model"]) == 2
    assert [dict(config.provider_loaders) for config in configs] == [
        {}, {RELEASED_KIND: "web_interface.release:load_released_model"}]
    assert LocalAppConfig().provider_loaders == ()


def test_the_recorded_report_digest_survives_its_json_file(recorded):
    ledger = EvaluationLedger(recorded / "ledger.jsonl")
    report = json.loads((recorded / "reports/holdout/holdout.json").read_text())
    assert ledger.entries()[-1]["details"]["report_digest"] == digest_json(report)
