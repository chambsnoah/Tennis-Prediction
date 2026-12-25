"""Pre-match prediction log, result import and drift monitoring through a season.

``PredictionLog`` keeps immutable pre-match ``MatchProbability`` records and the
match outcomes imported later. Importing outcomes never touches a recorded
prediction: the predictions' digest is checked unchanged. Outcomes known at or
before a prediction's cutoff are quarantined (the prediction could have seen
them), and unverified outcomes are kept but never scored, so nothing is learned
or alarmed on from unverified inputs.

``monitor`` scores the most recent window of verified outcomes for one model
version, overall and by cohort, with the chronological harness's
``summarize`` (log loss, Brier, reliability and event-cluster intervals). It
reuses the harness's registered ``EvaluationThresholds``. Cohorts under the
minimum sample, or with a single event, produce cautions rather than alarms.
Degraded log loss (against the promotion reference or the named baseline on
the same matches), miscalibration, low coverage, ownership error, stale sources
and schema changes produce warnings, and every warning offers the configured
named baseline as an explicit option. Nothing switches models automatically.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Any

from tennis_api.evaluation.metrics import MetricSummary, summarize
from tennis_api.evaluation.registry import EvaluationThresholds
from tennis_api.models.canonical import (
    Contract, EventId, MatchId, MatchProbability, MatchStatus, PlayerId, Provenance,
)

SCORED_STATUSES = (MatchStatus.COMPLETED, MatchStatus.RETIRED)
ALL = ("all", "all")


def _sha256(data: object) -> str:
    text = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _aware(value: datetime, name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} requires a timezone")


# --- the prediction log --------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class PredictionRecord(Contract):
    """One pre-match probability, frozen when it was recorded."""

    match_id: MatchId
    event_id: EventId
    prediction: MatchProbability
    recorded_at: datetime
    cohorts: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.recorded_at < self.prediction.cutoff:
            raise ValueError("A prediction cannot be recorded before its cutoff")
        keys = [key for key, _ in self.cohorts]
        if len(set(keys)) != len(keys) or "all" in keys:
            raise ValueError("Cohort keys must be unique and not 'all'")

    @property
    def key(self) -> tuple[str, str]:
        return (self.match_id, self.prediction.model_version)


@dataclass(frozen=True, kw_only=True)
class MatchOutcome(Contract):
    """A match result. ``verified_by`` is None until someone verified the evidence."""

    match_id: MatchId
    event_id: EventId
    winner_id: PlayerId | None
    status: MatchStatus
    evidence: Provenance
    verified_by: str | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.status in SCORED_STATUSES and self.winner_id is None:
            raise ValueError("A decided match names its winner")


@dataclass(frozen=True, kw_only=True)
class Quarantined(Contract):
    match_id: MatchId
    model_version: str | None
    reason: str


@dataclass(frozen=True)
class ScoredPrediction:
    record: PredictionRecord
    outcome: MatchOutcome
    player1_won: int


@dataclass(frozen=True, kw_only=True)
class PredictionLog(Contract):
    predictions: tuple[PredictionRecord, ...] = ()
    outcomes: tuple[MatchOutcome, ...] = ()

    def __post_init__(self) -> None:
        super().__post_init__()
        keys = [p.key for p in self.predictions]
        if len(set(keys)) != len(keys):
            raise ValueError("One prediction per match and model version")
        matches = [o.match_id for o in self.outcomes]
        if len(set(matches)) != len(matches):
            raise ValueError("One outcome per match")

    @property
    def predictions_digest(self) -> str:
        return _sha256([p.to_dict() for p in self.predictions])

    @property
    def digest(self) -> str:
        return _sha256(self.to_dict())

    def outcome(self, match_id: str) -> MatchOutcome | None:
        return next((o for o in self.outcomes if o.match_id == match_id), None)

    def record(self, *records: PredictionRecord) -> PredictionLog:
        """Append pre-match predictions; a result already imported refuses them."""
        existing = {p.key: p for p in self.predictions}
        added = []
        for record in records:
            previous = existing.get(record.key)
            if previous is not None:
                if previous != record:
                    raise ValueError("A recorded prediction cannot be replaced")
                continue
            outcome = self.outcome(record.match_id)
            if outcome is not None and outcome.evidence.available_at <= record.recorded_at:
                raise ValueError("The result was known when this prediction was recorded")
            existing[record.key] = record
            added.append(record)
        if not added:
            return self
        return PredictionLog(predictions=self.predictions + tuple(added), outcomes=self.outcomes)

    def import_outcomes(self, outcomes: tuple[MatchOutcome, ...], *,
                        at: datetime) -> OutcomeImport:
        """Attach outcomes; recorded predictions stay exactly as they were."""
        _aware(at, "Import time")
        known = {o.match_id: o for o in self.outcomes}
        added: list[MatchOutcome] = []
        unchanged = 0
        for outcome in outcomes:
            if outcome.evidence.available_at > at:
                raise ValueError("Outcome evidence is not yet available at the import time")
            previous = known.get(outcome.match_id)
            if previous is not None:
                if previous != outcome:
                    raise ValueError("A different outcome is already recorded for this match")
                unchanged += 1
                continue
            known[outcome.match_id] = outcome
            added.append(outcome)
        log = PredictionLog(predictions=self.predictions, outcomes=self.outcomes + tuple(added))
        if log.predictions_digest != self.predictions_digest:
            raise AssertionError("Outcome import changed pre-match predictions")
        predicted = {p.match_id for p in self.predictions}
        quarantined = tuple(q for o in added for q in log._problems(o))
        return OutcomeImport(
            log=log, accepted=len(added), unchanged=unchanged,
            unverified=sum(o.verified_by is None for o in added),
            unpredicted=sum(o.match_id not in predicted for o in added),
            quarantined=quarantined)

    def _problems(self, outcome: MatchOutcome) -> tuple[Quarantined, ...]:
        found = []
        for record in self.predictions:
            if record.match_id != outcome.match_id:
                continue
            reason = _exclusion(record, outcome)
            if reason is not None:
                found.append(Quarantined(match_id=outcome.match_id,
                                         model_version=record.prediction.model_version,
                                         reason=reason))
        return tuple(found)

    def scored(self, model_version: str) -> tuple[ScoredPrediction, ...]:
        """Verified, decided outcomes for predictions made strictly before they were known."""
        by_match = {o.match_id: o for o in self.outcomes}
        found = []
        for record in self.predictions:
            outcome = by_match.get(record.match_id)
            if (record.prediction.model_version != model_version or outcome is None
                    or outcome.verified_by is None or outcome.status not in SCORED_STATUSES
                    or _exclusion(record, outcome) is not None):
                continue
            won = int(outcome.winner_id == record.prediction.player1_id)
            found.append(ScoredPrediction(record=record, outcome=outcome, player1_won=won))
        found.sort(key=lambda s: (s.outcome.evidence.available_at, s.record.match_id))
        return tuple(found)


def _exclusion(record: PredictionRecord, outcome: MatchOutcome) -> str | None:
    if outcome.event_id != record.event_id:
        return "event_mismatch"
    available = outcome.evidence.available_at
    if available <= record.prediction.cutoff or available <= record.recorded_at:
        return "known_before_prediction"
    if (outcome.winner_id is not None and outcome.winner_id not in
            (record.prediction.player1_id, record.prediction.player2_id)):
        return "winner_not_in_match"
    return None


@dataclass(frozen=True)
class OutcomeImport:
    log: PredictionLog
    accepted: int
    unchanged: int
    unverified: int
    unpredicted: int
    quarantined: tuple[Quarantined, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"accepted": self.accepted, "unchanged": self.unchanged,
                "unverified": self.unverified, "unpredicted": self.unpredicted,
                "quarantined": [q.to_dict() for q in self.quarantined]}


# --- monitored inputs ------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class SourceStatus(Contract):
    """The last successful read of one input source and the schema it returned."""

    source: str
    expected_schema: str
    observed_schema: str | None
    last_success_at: datetime | None
    max_age_hours: int

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.max_age_hours < 1:
            raise ValueError("Maximum source age must be positive")


@dataclass(frozen=True, kw_only=True)
class OwnershipObservation(Contract):
    """Projected versus realized share of rivals picking a player at one event."""

    event_id: str
    player_id: PlayerId
    projected: float
    realized: float

    def __post_init__(self) -> None:
        super().__post_init__()
        if not (0 <= self.projected <= 1 and 0 <= self.realized <= 1):
            raise ValueError("Ownership shares must be in [0, 1]")


@dataclass(frozen=True, kw_only=True)
class NamedBaseline(Contract):
    """A fixed, named fallback the user may explicitly choose instead of the model."""

    name: str
    model_version: str
    description: str


@dataclass(frozen=True, kw_only=True)
class MonitoringPolicy(Contract):
    """Window and reporting settings; gates come from the registered thresholds."""

    window: int = 500
    bins: int = 10
    replicates: int = 200
    seed: int = 2026
    min_ownership_events: int = 3
    max_ownership_mae: float = 0.10

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.window < 1 or self.bins < 1 or self.replicates < 0 or self.seed < 0:
            raise ValueError("Invalid monitoring window or sampling settings")
        if self.min_ownership_events < 1 or not 0 < self.max_ownership_mae <= 1:
            raise ValueError("Invalid ownership settings")


# --- findings ---------------------------------------------------------------------------


class Level(str, Enum):
    CAUTION = "caution"
    WARNING = "warning"


class FindingKind(str, Enum):
    SMALL_SAMPLE = "small_sample"
    STALE_SOURCE = "stale_source"
    SCHEMA_CHANGE = "schema_change"
    DEGRADED_PERFORMANCE = "degraded_performance"
    MISCALIBRATION = "miscalibration"
    LOW_COVERAGE = "low_coverage"
    OWNERSHIP_ERROR = "ownership_error"
    NO_MODEL = "no_model"


@dataclass(frozen=True, kw_only=True)
class Finding(Contract):
    level: Level
    kind: FindingKind
    subject: str
    detail: str


@dataclass(frozen=True)
class CohortDiagnostics:
    cohort: tuple[str, str]
    summary: MetricSummary
    baseline: MetricSummary | None
    status: str

    def to_dict(self) -> dict[str, Any]:
        return {"cohort": {"key": self.cohort[0], "value": self.cohort[1]},
                "summary": self.summary.to_dict(),
                "baseline": self.baseline.to_dict() if self.baseline else None,
                "status": self.status}


@dataclass(frozen=True)
class MonitoringReport:
    generated_at: datetime
    model_version: str | None
    reference_log_loss: float | None
    cohorts: tuple[CohortDiagnostics, ...]
    coverage: dict[str, Any]
    ownership: dict[str, Any]
    sources: tuple[dict[str, Any], ...]
    findings: tuple[Finding, ...]
    baseline_option: dict[str, Any] | None
    thresholds: dict[str, Any] = field(default_factory=dict)

    @property
    def warnings(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.level is Level.WARNING)

    @property
    def cautions(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.level is Level.CAUTION)

    def to_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at.isoformat(),
            "model_version": self.model_version,
            "reference_log_loss": self.reference_log_loss,
            "cohorts": [c.to_dict() for c in self.cohorts],
            "coverage": self.coverage,
            "ownership": self.ownership,
            "sources": list(self.sources),
            "warnings": [f.to_dict() for f in self.warnings],
            "cautions": [f.to_dict() for f in self.cautions],
            "baseline_option": self.baseline_option,
            "thresholds": self.thresholds,
        }


def _summarize(scored: list[ScoredPrediction], policy: MonitoringPolicy,
               thresholds: EvaluationThresholds,
               probability: dict[str, float] | None = None) -> MetricSummary:
    probabilities = [probability[s.record.match_id] if probability is not None
                     else s.record.prediction.player1_win_probability for s in scored]
    return summarize(probabilities, [s.player1_won for s in scored],
                     [s.record.event_id for s in scored], bins=policy.bins,
                     replicates=policy.replicates, seed=policy.seed,
                     min_matches=thresholds.min_cohort_matches)


def _baseline_probabilities(log: PredictionLog, baseline: NamedBaseline | None,
                            monitored: Sequence[ScoredPrediction]) -> dict[str, float]:
    """The baseline's P(player1) per match, oriented like the monitored prediction.

    A baseline that lists the players the other way round is complemented; one
    naming different players is left out, so that cohort gets no comparison.
    """
    if baseline is None:
        return {}
    predictions = {s.record.match_id: s.record.prediction
                   for s in log.scored(baseline.model_version)}
    oriented: dict[str, float] = {}
    for item in monitored:
        other = predictions.get(item.record.match_id)
        if other is None:
            continue
        own = item.record.prediction
        if (other.player1_id, other.player2_id) == (own.player1_id, own.player2_id):
            oriented[item.record.match_id] = other.player1_win_probability
        elif (other.player1_id, other.player2_id) == (own.player2_id, own.player1_id):
            oriented[item.record.match_id] = 1.0 - other.player1_win_probability
    return oriented


def _cohort_findings(cohort: tuple[str, str], scored: list[ScoredPrediction],
                     summary: MetricSummary, baseline: MetricSummary | None,
                     reference: float | None, thresholds: EvaluationThresholds,
                     ) -> tuple[str, list[Finding]]:
    subject = "all matches" if cohort == ALL else f"{cohort[0]}={cohort[1]}"
    if summary.low_sample or summary.events < 2 or "log_loss" not in summary.intervals:
        why = (f"{summary.matches} scored matches (minimum {thresholds.min_cohort_matches})"
               if summary.low_sample else f"{summary.events} event(s), no interval")
        return "caution", [Finding(level=Level.CAUTION, kind=FindingKind.SMALL_SAMPLE,
                                   subject=subject,
                                   detail=f"{why}: descriptive only, no alarm raised.")]
    found = []
    low = summary.intervals["log_loss"].low
    tolerance = thresholds.max_log_loss_regression
    if reference is not None and low > reference + tolerance:
        found.append(Finding(
            level=Level.WARNING, kind=FindingKind.DEGRADED_PERFORMANCE, subject=subject,
            detail=f"Rolling log loss {summary.log_loss:.4f} (95% interval from {low:.4f}) "
                   f"is above the promotion reference {reference:.4f}."))
    if baseline is not None and baseline.log_loss is not None and low > baseline.log_loss + tolerance:
        found.append(Finding(
            level=Level.WARNING, kind=FindingKind.DEGRADED_PERFORMANCE, subject=subject,
            detail=f"Rolling log loss {summary.log_loss:.4f} (95% interval from {low:.4f}) "
                   f"is worse than the named baseline's {baseline.log_loss:.4f} on the same "
                   "matches."))
    ece = summary.intervals.get("ece")
    if ece is not None and ece.low > thresholds.max_ece:
        found.append(Finding(
            level=Level.WARNING, kind=FindingKind.MISCALIBRATION, subject=subject,
            detail=f"Expected calibration error {summary.ece:.3f} (95% interval from "
                   f"{ece.low:.3f}) exceeds {thresholds.max_ece:.3f}."))
    citl = summary.calibration_in_the_large
    if citl is not None:
        # Binomial standard error of the mean outcome under the stated probabilities.
        variance = sum(p * (1 - p) for p in (
            s.record.prediction.player1_win_probability for s in scored))
        se = math.sqrt(variance) / len(scored)
        if abs(citl) > thresholds.max_calibration_in_the_large and abs(citl) > 2 * se:
            found.append(Finding(
                level=Level.WARNING, kind=FindingKind.MISCALIBRATION, subject=subject,
                detail=f"Mean predicted minus observed is {citl:+.3f} (limit "
                       f"{thresholds.max_calibration_in_the_large:.3f}, two standard errors "
                       f"{2 * se:.3f})."))
    return ("warning" if found else "ok"), found


def _coverage(log: PredictionLog, model_version: str, scored: tuple[ScoredPrediction, ...],
              thresholds: EvaluationThresholds, window: int, active_since: datetime | None,
              ) -> tuple[dict[str, Any], list[Finding]]:
    covered = {s.record.match_id for s in scored}
    decided = [o for o in log.outcomes
               if o.verified_by is not None and o.status in SCORED_STATUSES]
    # A model cannot have predicted what was known before it became active.
    counted = [o for o in decided if active_since is None or o.match_id in covered
               or o.evidence.available_at > active_since]
    eligible = sorted(counted, key=lambda o: (o.evidence.available_at, o.match_id))[-window:]
    hits = sum(o.match_id in covered for o in eligible)
    missing: Counter[str] = Counter()
    for record in log.predictions:
        if record.prediction.model_version == model_version:
            missing.update(record.prediction.coverage.missing)
    rate = hits / len(eligible) if eligible else None
    data = {"eligible": len(eligible), "scored": hits, "rate": rate,
            "before_model_active": len(decided) - len(counted),
            "unverified_outcomes": sum(o.verified_by is None for o in log.outcomes),
            "missing_features": [{"value": k, "count": n} for k, n in sorted(missing.items())]}
    findings = []
    if rate is not None and rate < thresholds.min_coverage:
        if len(eligible) < thresholds.min_cohort_matches:
            findings.append(Finding(
                level=Level.CAUTION, kind=FindingKind.SMALL_SAMPLE, subject="coverage",
                detail=f"Coverage {rate:.0%} of {len(eligible)} verified matches: too few "
                       "to alarm."))
        else:
            findings.append(Finding(
                level=Level.WARNING, kind=FindingKind.LOW_COVERAGE, subject="coverage",
                detail=f"Only {hits} of {len(eligible)} verified matches had a pre-match "
                       f"prediction ({rate:.0%}, minimum {thresholds.min_coverage:.0%})."))
    return data, findings


def _ownership(items: tuple[OwnershipObservation, ...], policy: MonitoringPolicy,
               ) -> tuple[dict[str, Any], list[Finding]]:
    events: dict[str, list[float]] = {}
    for item in items:
        events.setdefault(item.event_id, []).append(abs(item.projected - item.realized))
    per_event = [{"event_id": e, "players": len(v), "mae": sum(v) / len(v)}
                 for e, v in sorted(events.items())]
    errors = [x for v in events.values() for x in v]
    mae = sum(errors) / len(errors) if errors else None
    data = {"events": len(events), "players": len(errors), "mae": mae, "per_event": per_event}
    findings = []
    if mae is not None and mae > policy.max_ownership_mae:
        if len(events) < policy.min_ownership_events:
            findings.append(Finding(
                level=Level.CAUTION, kind=FindingKind.SMALL_SAMPLE, subject="ownership",
                detail=f"Ownership error {mae:.3f} over {len(events)} event(s): too few "
                       "events to alarm."))
        else:
            findings.append(Finding(
                level=Level.WARNING, kind=FindingKind.OWNERSHIP_ERROR, subject="ownership",
                detail=f"Mean absolute ownership error {mae:.3f} over {len(events)} events "
                       f"exceeds {policy.max_ownership_mae:.3f}."))
    return data, findings


def _sources(sources: tuple[SourceStatus, ...], now: datetime,
             ) -> tuple[tuple[dict[str, Any], ...], list[Finding]]:
    rows = []
    findings = []
    for source in sources:
        age = None if source.last_success_at is None else now - source.last_success_at
        stale = age is None or age > timedelta(hours=source.max_age_hours)
        changed = source.observed_schema is not None and source.observed_schema != source.expected_schema
        rows.append({**source.to_dict(), "stale": stale, "schema_changed": changed,
                     "age_hours": None if age is None else age.total_seconds() / 3600})
        if stale:
            findings.append(Finding(
                level=Level.WARNING, kind=FindingKind.STALE_SOURCE, subject=source.source,
                detail=("No successful read recorded." if age is None else
                        f"Last successful read {age.total_seconds() / 3600:.1f} hours ago "
                        f"(limit {source.max_age_hours}).")))
        if changed:
            findings.append(Finding(
                level=Level.WARNING, kind=FindingKind.SCHEMA_CHANGE, subject=source.source,
                detail=f"Schema {source.observed_schema} differs from the expected "
                       f"{source.expected_schema}; its records must not be used until reviewed."))
    return tuple(rows), findings


def monitor(log: PredictionLog, *, now: datetime, model_version: str | None,
            thresholds: EvaluationThresholds, policy: MonitoringPolicy = MonitoringPolicy(),
            reference_log_loss: float | None = None, baseline: NamedBaseline | None = None,
            sources: tuple[SourceStatus, ...] = (),
            ownership: tuple[OwnershipObservation, ...] = (),
            active_since: datetime | None = None) -> MonitoringReport:
    """Rolling diagnostics and warnings for ``model_version`` at ``now``.

    ``reference_log_loss`` is the active model's chronological evaluation result
    recorded at promotion. Only verified outcomes available before ``now`` count.
    With ``active_since``, the time the model became active, results known by then
    that it did not predict are left out of its coverage.
    """
    _aware(now, "Monitoring time")
    visible = PredictionLog(
        predictions=tuple(p for p in log.predictions if p.recorded_at < now),
        outcomes=tuple(o for o in log.outcomes if o.evidence.available_at < now))
    findings: list[Finding] = []
    source_rows, source_findings = _sources(sources, now)
    ownership_data, ownership_findings = _ownership(ownership, policy)
    cohorts: list[CohortDiagnostics] = []
    coverage: dict[str, Any] = {}
    if model_version is None:
        findings.append(Finding(level=Level.CAUTION, kind=FindingKind.NO_MODEL,
                                subject="model", detail="No active model version: nothing "
                                "to monitor."))
    else:
        scored = visible.scored(model_version)
        baseline_p = _baseline_probabilities(visible, baseline, scored)
        groups: dict[tuple[str, str], list[ScoredPrediction]] = {ALL: list(scored)}
        for item in scored:
            for cohort in item.record.cohorts:
                groups.setdefault(cohort, []).append(item)
        for cohort in sorted(groups, key=lambda c: (c != ALL, c)):
            window = groups[cohort][-policy.window:]
            summary = _summarize(window, policy, thresholds)
            paired = [s for s in window if s.record.match_id in baseline_p]
            base = None
            if baseline is not None and len(paired) == len(window) and window:
                base = _summarize(window, policy, thresholds, baseline_p)
            status, found = _cohort_findings(cohort, window, summary, base,
                                             reference_log_loss, thresholds)
            cohorts.append(CohortDiagnostics(cohort=cohort, summary=summary, baseline=base,
                                             status=status))
            findings.extend(found)
        coverage, coverage_findings = _coverage(visible, model_version, scored, thresholds,
                                                policy.window, active_since)
        findings.extend(coverage_findings)
    findings.extend(ownership_findings)
    findings.extend(source_findings)
    warnings = [f for f in findings if f.level is Level.WARNING]
    option = None
    if warnings:
        option = {
            "available": baseline is not None,
            "name": baseline.name if baseline else None,
            "model_version": baseline.model_version if baseline else None,
            "description": baseline.description if baseline else None,
            "requires_explicit_choice": True,
            "reasons": sorted({f.kind.value for f in warnings}),
            "note": ("Switching is never automatic: choose the named baseline explicitly, "
                     "or keep the current model and accept the warnings."
                     if baseline else "No named baseline is configured."),
        }
    return MonitoringReport(
        generated_at=now, model_version=model_version, reference_log_loss=reference_log_loss,
        cohorts=tuple(cohorts), coverage=coverage, ownership=ownership_data,
        sources=source_rows, findings=tuple(findings), baseline_option=option,
        thresholds=thresholds.to_dict())
