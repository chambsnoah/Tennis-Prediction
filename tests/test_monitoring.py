"""Prediction log, drift monitoring and model promotion on synthetic data only.

Probabilities, outcomes, events and versions are generated at runtime from a
fixed seed; no real match data is read.
"""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from tennis_api.evaluation.registry import EvaluationThresholds
from tennis_api.model_registry import (
    ChronologicalEvidence, ModelCandidate, ModelRegistry, PromotionRefused,
)
from tennis_api.models.canonical import (
    Coverage, EventId, MatchId, MatchProbability, MatchStatus, PlayerId, Provenance,
)
from tennis_api.monitoring import (
    FindingKind, Level, MatchOutcome, MonitoringPolicy, NamedBaseline, OwnershipObservation,
    PredictionLog, PredictionRecord, SourceStatus, monitor,
)

START = datetime(2026, 1, 5, tzinfo=timezone.utc)
MODEL = "fixture-model-v1"
BASE = "fixture-baseline-v1"
THRESHOLDS = EvaluationThresholds(min_cohort_matches=30, baseline="fixture-baseline")
POLICY = MonitoringPolicy(replicates=100)


def at(hours: float) -> datetime:
    return START + timedelta(hours=hours)


def evidence(hours: float, key: str) -> Provenance:
    return Provenance(source="synthetic", source_version="fixture-v1", source_record_id=key,
                      observed_at=at(hours), available_at=at(hours), ingested_at=at(hours))


def record(match: int, p: float, *, model: str = MODEL, event: int = 0, hours: float = 0,
           surface: str = "hard", missing: tuple[str, ...] = ()) -> PredictionRecord:
    return PredictionRecord(
        match_id=MatchId(f"m:{match}"), event_id=EventId(f"e:{event}"), recorded_at=at(hours),
        cohorts=(("surface", surface),),
        prediction=MatchProbability(
            player1_id=PlayerId(f"atp:a{match}"), player2_id=PlayerId(f"atp:b{match}"),
            player1_win_probability=p, model_version=model, calibration_version=None,
            cutoff=at(hours), context_digest="c" * 64,
            coverage=Coverage(observed=("ranking",), missing=missing), warnings=(),
            includes_availability_risk=False))


def outcome(match: int, player1_won: bool, *, event: int = 0, hours: float = 10,
            verified: bool = True, status: MatchStatus = MatchStatus.COMPLETED) -> MatchOutcome:
    winner = PlayerId(f"atp:a{match}" if player1_won else f"atp:b{match}")
    return MatchOutcome(match_id=MatchId(f"m:{match}"), event_id=EventId(f"e:{event}"),
                        winner_id=winner, status=status, evidence=evidence(hours, f"r{match}"),
                        verified_by="fixture-reviewer" if verified else None)


def season(matches: int, *, events: int = 8, truth=lambda p: p, model_p=lambda p: p,
           baseline: bool = False, seed: int = 7) -> PredictionLog:
    """Synthetic matches: outcomes drawn from ``truth``, the model states ``model_p``."""
    rng = random.Random(seed)
    predictions, outcomes = [], []
    for match in range(matches):
        event = match % events
        hours = 24.0 * event + match / matches
        true_p = rng.uniform(0.2, 0.8)
        surface = "clay" if match % 3 == 0 else "hard"
        predictions.append(record(match, model_p(true_p), event=event, hours=hours,
                                  surface=surface))
        if baseline:
            predictions.append(record(match, true_p, model=BASE, event=event, hours=hours,
                                      surface=surface))
        outcomes.append(outcome(match, rng.random() < truth(true_p), event=event,
                                hours=hours + 5))
    log = PredictionLog().record(*predictions)
    return log.import_outcomes(tuple(outcomes), at=at(24 * events + 10)).log


NOW = at(24 * 9)


# --- the log ----------------------------------------------------------------------------


def test_outcome_import_never_changes_predictions_and_quarantines_leaks():
    log = PredictionLog().record(record(1, 0.6, hours=5), record(2, 0.4, hours=5),
                                 record(3, 0.5, hours=5))
    before = log.predictions_digest
    result = log.import_outcomes((
        outcome(1, True, hours=10),
        outcome(2, True, hours=4),                       # known before the prediction
        outcome(3, False, hours=10, verified=False),     # not verified: never scored
        outcome(9, True, hours=10),                      # no prediction recorded
    ), at=at(20))
    assert result.log.predictions_digest == before
    assert (result.accepted, result.unverified, result.unpredicted) == (4, 1, 1)
    assert [q.reason for q in result.quarantined] == ["known_before_prediction"]
    assert [s.record.match_id for s in result.log.scored(MODEL)] == ["m:1"]
    again = result.log.import_outcomes((outcome(1, True, hours=10),), at=at(20))
    assert again.unchanged == 1 and again.log == result.log
    with pytest.raises(ValueError, match="different outcome"):
        result.log.import_outcomes((outcome(1, False, hours=10),), at=at(20))
    with pytest.raises(ValueError, match="not yet available"):
        log.import_outcomes((outcome(1, True, hours=30),), at=at(20))


def test_predictions_cannot_be_replaced_or_made_after_the_result():
    log = PredictionLog().record(record(1, 0.6, hours=5))
    assert log.record(record(1, 0.6, hours=5)) is log
    with pytest.raises(ValueError, match="cannot be replaced"):
        log.record(record(1, 0.7, hours=5))
    done = log.import_outcomes((outcome(2, True, hours=10),), at=at(11)).log
    with pytest.raises(ValueError, match="result was known"):
        done.record(record(2, 0.5, hours=12))
    assert PredictionLog.from_dict(done.to_dict()) == done


def test_walkovers_and_unverified_results_are_not_scored():
    log = PredictionLog().record(record(1, 0.6), record(2, 0.6))
    log = log.import_outcomes((outcome(1, True, status=MatchStatus.WALKOVER),
                               outcome(2, True, verified=False)), at=at(20)).log
    assert log.scored(MODEL) == ()


# --- monitoring --------------------------------------------------------------------------


def test_small_samples_raise_cautions_not_alarms():
    log = season(12, model_p=lambda p: 0.95)  # wildly overconfident, but only 12 matches
    report = monitor(log, now=NOW, model_version=MODEL, thresholds=THRESHOLDS, policy=POLICY,
                     reference_log_loss=0.60)
    assert report.warnings == ()
    assert {f.kind for f in report.cautions} == {FindingKind.SMALL_SAMPLE}
    assert report.baseline_option is None
    assert all(c.status == "caution" for c in report.cohorts)


def test_well_calibrated_model_raises_nothing():
    log = season(600)
    report = monitor(log, now=NOW, model_version=MODEL, thresholds=THRESHOLDS, policy=POLICY,
                     reference_log_loss=0.70)
    assert report.warnings == ()
    cohorts = {c.cohort for c in report.cohorts}
    assert cohorts == {("all", "all"), ("surface", "clay"), ("surface", "hard")}
    assert report.coverage["rate"] == 1.0
    data = report.to_dict()
    assert data["cohorts"][0]["summary"]["matches"] == 500  # rolling window
    assert data["baseline_option"] is None


def test_a_baseline_listing_players_the_other_way_round_is_reoriented():
    log = season(400, model_p=lambda p: 1 - p, baseline=True)
    flipped = tuple(
        replace(r, prediction=replace(
            r.prediction, player1_id=r.prediction.player2_id,
            player2_id=r.prediction.player1_id,
            player1_win_probability=1 - r.prediction.player1_win_probability))
        if r.prediction.model_version == BASE else r for r in log.predictions)
    reversed_log = PredictionLog().record(*flipped).import_outcomes(log.outcomes, at=at(300)).log
    baseline = NamedBaseline(name="fixture ranking baseline", model_version=BASE,
                             description="Synthetic fixed baseline.")
    same, other = (monitor(item, now=NOW, model_version=MODEL, thresholds=THRESHOLDS,
                           policy=POLICY, baseline=baseline).cohorts[0].baseline
                   for item in (log, reversed_log))
    assert same is not None and other is not None
    assert other.log_loss == pytest.approx(same.log_loss)


def test_degraded_model_warns_and_offers_the_named_baseline():
    log = season(600, model_p=lambda p: 1 - p, baseline=True)  # inverted model
    baseline = NamedBaseline(name="fixture ranking baseline", model_version=BASE,
                             description="Synthetic fixed baseline.")
    report = monitor(log, now=NOW, model_version=MODEL, thresholds=THRESHOLDS, policy=POLICY,
                     reference_log_loss=0.66, baseline=baseline)
    kinds = {f.kind for f in report.warnings}
    assert FindingKind.DEGRADED_PERFORMANCE in kinds
    overall = report.cohorts[0]
    assert overall.baseline is not None
    assert overall.baseline.log_loss < overall.summary.log_loss
    option = report.baseline_option
    assert option["available"] and option["name"] == "fixture ranking baseline"
    assert option["requires_explicit_choice"]
    assert "degraded_performance" in option["reasons"]


def test_miscalibration_warns_without_a_reference():
    log = season(600, model_p=lambda p: min(0.99, p + 0.2))
    report = monitor(log, now=NOW, model_version=MODEL, thresholds=THRESHOLDS, policy=POLICY)
    assert FindingKind.MISCALIBRATION in {f.kind for f in report.warnings}
    assert report.baseline_option == {
        "available": False, "name": None, "model_version": None, "description": None,
        "requires_explicit_choice": True, "reasons": ["miscalibration"],
        "note": "No named baseline is configured."}


def test_stale_sources_and_schema_changes_warn():
    sources = (
        SourceStatus(source="fixture-draws", expected_schema="draw/1", observed_schema="draw/1",
                     last_success_at=NOW - timedelta(hours=2), max_age_hours=24),
        SourceStatus(source="fixture-odds", expected_schema="odds/1", observed_schema="odds/2",
                     last_success_at=NOW - timedelta(hours=72), max_age_hours=24),
        SourceStatus(source="fixture-news", expected_schema="news/1", observed_schema=None,
                     last_success_at=None, max_age_hours=24),
    )
    report = monitor(PredictionLog(), now=NOW, model_version=MODEL, thresholds=THRESHOLDS,
                     sources=sources)
    found = {(f.kind, f.subject) for f in report.warnings}
    assert found == {(FindingKind.STALE_SOURCE, "fixture-odds"),
                     (FindingKind.SCHEMA_CHANGE, "fixture-odds"),
                     (FindingKind.STALE_SOURCE, "fixture-news")}
    assert [row["stale"] for row in report.sources] == [False, True, True]


def test_low_coverage_warns_only_with_enough_matches():
    full = season(100)
    sparse = PredictionLog(predictions=full.predictions[:50], outcomes=full.outcomes)
    report = monitor(sparse, now=NOW, model_version=MODEL, thresholds=THRESHOLDS, policy=POLICY)
    assert FindingKind.LOW_COVERAGE in {f.kind for f in report.warnings}
    tiny = PredictionLog(predictions=full.predictions[:5], outcomes=full.outcomes[:10])
    report = monitor(tiny, now=NOW, model_version=MODEL, thresholds=THRESHOLDS, policy=POLICY)
    assert FindingKind.LOW_COVERAGE not in {f.kind for f in report.warnings}


def test_ownership_error_needs_several_events_to_alarm():
    def observations(events):
        return tuple(OwnershipObservation(event_id=f"ev{e}", player_id=PlayerId(f"atp:p{i}"),
                                          projected=0.5, realized=0.2)
                     for e in range(events) for i in range(5))
    few = monitor(PredictionLog(), now=NOW, model_version=MODEL, thresholds=THRESHOLDS,
                  ownership=observations(2))
    assert [f.kind for f in few.cautions if f.subject == "ownership"] == [FindingKind.SMALL_SAMPLE]
    many = monitor(PredictionLog(), now=NOW, model_version=MODEL, thresholds=THRESHOLDS,
                   ownership=observations(4))
    assert FindingKind.OWNERSHIP_ERROR in {f.kind for f in many.warnings}
    assert many.ownership["mae"] == pytest.approx(0.3)


def test_monitoring_only_sees_the_past():
    log = season(600, model_p=lambda p: 1 - p)
    early = monitor(log, now=at(30), model_version=MODEL, thresholds=THRESHOLDS,
                    policy=POLICY, reference_log_loss=0.66)
    assert early.cohorts[0].summary.matches == 150  # two of eight events resolved
    assert monitor(log, now=NOW, model_version=None, thresholds=THRESHOLDS).cautions[0].kind \
        is FindingKind.NO_MODEL


# --- model registry ----------------------------------------------------------------------


def candidate(version: str, trained: float, verified: bool = True) -> ModelCandidate:
    return ModelCandidate(model_version=version, artifact_sha256="f" * 64,
                          trained_through=at(trained), training_data_digest="d" * 64,
                          training_inputs_verified=verified, code_version="fixture-code")


def proof(start: float, end: float, *, kind: str = "holdout_run", passed: bool = True,
          contaminated: bool = False) -> ChronologicalEvidence:
    return ChronologicalEvidence(
        evaluation_digest="e" * 64, registration_digest="g" * 64, kind=kind,
        test_start=at(start), test_end=at(end), matches=400, log_loss=0.62, brier=0.21,
        baseline="fixture-baseline", baseline_log_loss=0.64, thresholds_passed=passed,
        holdout_contaminated=contaminated)


def promoted_registry() -> ModelRegistry:
    registry = ModelRegistry().register(candidate("v1", 10), at=at(11), actor="fixture-trainer")
    registry = registry.record_evaluation("v1", proof(20, 30), at=at(31), actor="harness")
    return registry.promote("v1", at=at(32), approved_by="fixture-operator",
                            reason="Passed the registered holdout.")


def test_promotion_and_rollback_are_versioned():
    registry = promoted_registry()
    registry = registry.register(candidate("v2", 40), at=at(41), actor="fixture-trainer")
    registry = registry.record_evaluation("v2", proof(50, 60), at=at(61), actor="harness")
    registry = registry.promote("v2", at=at(62), approved_by="fixture-operator",
                                reason="Better holdout log loss.")
    assert registry.active() == "v2"
    registry = registry.rollback("v1", at=at(70), approved_by="fixture-operator",
                                 reason="Drift warning on clay.")
    assert registry.active() == "v1"
    assert registry.active(at(32)) is None and registry.active(at(33)) == "v1"
    assert registry.active(at(65)) == "v2"
    assert registry.reference("v1").log_loss == 0.62
    restored = ModelRegistry.from_dict(registry.to_dict())
    assert restored.digest == registry.digest
    summary = registry.summary()
    assert summary["active"] == "v1" and [e["action"] for e in summary["entries"]][-1] == "rollback"


def test_the_promotion_reference_is_read_as_of_the_monitoring_time():
    registry = promoted_registry()
    registry = registry.register(candidate("v2", 40), at=at(41), actor="fixture-trainer")
    registry = registry.record_evaluation("v2", proof(50, 60), at=at(61), actor="harness")
    registry = registry.promote("v2", at=at(62), approved_by="fixture-operator",
                                reason="Better holdout log loss.")
    later = replace(proof(70, 80), log_loss=0.7)
    registry = registry.record_evaluation("v1", later, at=at(81), actor="harness")
    registry = registry.promote("v1", at=at(82), approved_by="fixture-operator",
                                reason="Re-promoted on a newer holdout.")
    assert registry.reference("v1").log_loss == 0.7
    assert registry.reference("v1", at(70)).log_loss == 0.62
    assert registry.reference("v1", at(20)) is None


@pytest.mark.parametrize("evidence, message", [
    (proof(5, 30), "after the training cutoff"),                # window overlaps training
    (proof(20, 30, kind="development_run"), "holdout"),          # not the holdout
    (proof(20, 30, passed=False), "holdout"),                    # failed thresholds
    (proof(20, 30, contaminated=True), "holdout"),               # repeated holdout use
])
def test_promotion_requires_clean_chronological_holdout(evidence, message):
    registry = ModelRegistry().register(candidate("v1", 10), at=at(11), actor="fixture-trainer")
    registry = registry.record_evaluation("v1", evidence, at=at(31), actor="harness")
    with pytest.raises(PromotionRefused, match=message):
        registry.promote("v1", at=at(32), approved_by="fixture-operator", reason="Try.")


def test_nothing_is_promoted_from_unverified_inputs_or_without_approval():
    registry = ModelRegistry().register(candidate("v1", 10, verified=False), at=at(11),
                                        actor="fixture-trainer")
    registry = registry.record_evaluation("v1", proof(20, 30), at=at(31), actor="harness")
    with pytest.raises(PromotionRefused, match="not verified"):
        registry.promote("v1", at=at(32), approved_by="fixture-operator", reason="Try.")
    with pytest.raises(PromotionRefused, match="Unregistered"):
        ModelRegistry().promote("v9", at=at(1), approved_by="fixture-operator", reason="Try.")


def test_registry_rules_hold_on_replay():
    registry = promoted_registry()
    with pytest.raises(PromotionRefused, match="earlier promoted"):
        registry.rollback("v1", at=at(40), approved_by="fixture-operator", reason="Again.")
    with pytest.raises(PromotionRefused, match="time order"):
        registry.register(candidate("v2", 1), at=at(2), actor="fixture-trainer")
    with pytest.raises(PromotionRefused, match="ends after"):
        registry.record_evaluation("v1", proof(20, 50), at=at(40), actor="harness")
    tampered = registry.to_dict()
    tampered["entries"] = [tampered["entries"][0], tampered["entries"][2]]  # drop the evidence
    with pytest.raises(PromotionRefused):
        ModelRegistry.from_dict(tampered)
