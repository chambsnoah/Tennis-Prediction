"""Immutable recommendation snapshots, their history and what changed between them.

A ``RecommendationSnapshot`` freezes one refresh of an event decision: the inputs
as of its information cutoff (draw, rankings, withdrawal probabilities, ledger
history, information observations and scenario settings), the model, calibration
and rule versions, and the output sheet with its key metrics. Its ID is the
SHA-256 of that content, so a stored snapshot cannot be edited without changing
its identity.

``RecommendationHistory`` is append-only and ordered by creation time per event.
New draws, news or results create a new snapshot; they never rewrite an old one.
``explain_change`` names the input changes between two snapshots and the effect
on the sheet. ``authorize_refresh`` allows a refresh only at the user's request
or at a configured schedule slot, and only before the deadline.
``retroactive_changes`` replays the season ledger at every snapshot's cutoff and
reports any snapshot whose pre-cutoff ledger inputs would now differ, and
``import_results`` refuses result imports that would do that.

Nothing here fetches data, runs a model or submits a sheet.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from tennis_api.models.canonical import Contract, PlayerId
from tennis_api.models.information import InformationSnapshot
from tennis_api.monitoring import MatchOutcome, OutcomeImport, PredictionLog
from tennis_pool.ledger import LedgerRecord, Pair, SeasonLedger

GENESIS = "0" * 64
# Differences in P(top-3) under 1.5 points are treated as simulation noise.
P_TOP3_NOISE = 0.015


def _sha256(data: object) -> str:
    text = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def json_digest(data: object) -> str:
    """SHA-256 of canonical JSON, for raw inputs a decision consumed."""
    return _sha256(data)


def rankings_digest(rankings: tuple[Contract, ...]) -> str:
    """Order-independent digest of the ranking snapshots a decision used."""
    return _sha256(sorted(_sha256(r.to_dict()) for r in rankings))


class RefreshTrigger(str, Enum):
    USER_REQUEST = "user_request"
    SCHEDULE = "schedule"


@dataclass(frozen=True, kw_only=True)
class UsedObservation(Contract):
    """One cited information observation a snapshot's scenarios used."""

    source: str
    source_record_id: str
    record_version: int
    player_id: PlayerId
    kind: str
    available_at: datetime

    @property
    def key(self) -> tuple[str, str, int]:
        return (self.source, self.source_record_id, self.record_version)


def used_observations(snapshot: InformationSnapshot) -> tuple[UsedObservation, ...]:
    """The observations of an information snapshot, as recorded in a recommendation."""
    used = []
    for item in snapshot.observations:
        record_id = item.provenance.source_record_id
        if record_id is None:
            raise ValueError("Observation without a source record ID")
        used.append(UsedObservation(
            source=item.provenance.source, source_record_id=record_id,
            record_version=item.record_version, player_id=item.player_id,
            kind=item.kind.value, available_at=item.provenance.available_at))
    return tuple(sorted(used, key=lambda u: u.key))


@dataclass(frozen=True, kw_only=True)
class SnapshotInputs(Contract):
    """Everything the decision read, as of the snapshot's information cutoff."""

    draw_digest: str
    draw_source_version: str
    rankings_digest: str
    withdrawal_probabilities: tuple[tuple[PlayerId, float], ...]
    ledger_history_digest: str
    # Entries, known rival picks, appeal snapshot and later-event prospects the
    # rival model and season planner read (the ledger digest does not cover them).
    planning_digest: str
    information_digest: str | None
    observations: tuple[UsedObservation, ...]
    scenario_digest: str
    simulations: int
    seed: int
    objective: str
    season_objective: str | None
    season_plan: bool

    def __post_init__(self) -> None:
        super().__post_init__()
        keys = [o.key for o in self.observations]
        if len(set(keys)) != len(keys):
            raise ValueError("Each observation revision is recorded once")
        if self.observations and self.information_digest is None:
            raise ValueError("Observations require the information snapshot digest")
        players = [p for p, _ in self.withdrawal_probabilities]
        if len(set(players)) != len(players) or any(
                not 0 <= q <= 1 for _, q in self.withdrawal_probabilities):
            raise ValueError("Withdrawal probabilities must be unique and in [0, 1]")
        if self.simulations < 1 or self.seed < 0:
            raise ValueError("Invalid scenario settings")


@dataclass(frozen=True, kw_only=True)
class SnapshotVersions(Contract):
    artifact: str
    artifact_sha256: str
    model_versions: tuple[str, ...]
    calibration_versions: tuple[str, ...]
    rule_register_version: str


@dataclass(frozen=True, kw_only=True)
class SheetOutput(Contract):
    """The recommended sheet and its estimates (model-conditional, not guarantees)."""

    pairs: tuple[Pair, ...]
    expected_points: float
    points_se: float
    p_top3: float | None
    p_top3_se: float | None
    expected_payout_cents: float | None
    alternatives: int
    near_ties: int


@dataclass(frozen=True, kw_only=True)
class RecommendationSnapshot(Contract):
    event_id: str
    created_at: datetime
    cutoff: datetime
    trigger: RefreshTrigger
    scheduled_for: datetime | None
    inputs: SnapshotInputs
    versions: SnapshotVersions
    output: SheetOutput
    warnings: tuple[str, ...]

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.cutoff > self.created_at:
            raise ValueError("A snapshot cannot use information after its creation")
        if (self.trigger is RefreshTrigger.SCHEDULE) != (self.scheduled_for is not None):
            raise ValueError("Scheduled refreshes, and only they, name their schedule slot")
        if self.scheduled_for is not None and self.scheduled_for > self.created_at:
            raise ValueError("A scheduled refresh cannot precede its slot")
        if any(o.available_at >= self.cutoff for o in self.inputs.observations):
            raise ValueError("Observations must be available strictly before the cutoff")

    @property
    def snapshot_id(self) -> str:
        """SHA-256 of the whole snapshot: editing any input or output changes it."""
        return _sha256(self.to_dict())

    def primaries(self) -> tuple[PlayerId, ...]:
        return tuple(p.primary.player_id for p in self.output.pairs)


def chain_digest(previous: str, snapshot_id: str) -> str:
    """Hash chain over stored snapshot IDs; any edit, removal or reorder breaks it."""
    return hashlib.sha256(f"{previous}:{snapshot_id}".encode("ascii")).hexdigest()


@dataclass(frozen=True, kw_only=True)
class RecommendationHistory(Contract):
    """Append-only snapshots, in creation order per event."""

    snapshots: tuple[RecommendationSnapshot, ...] = ()

    def __post_init__(self) -> None:
        super().__post_init__()
        ids = [s.snapshot_id for s in self.snapshots]
        if len(set(ids)) != len(ids):
            raise ValueError("Duplicate snapshot")
        latest: dict[str, datetime] = {}
        slots: set[tuple[str, datetime]] = set()
        for snapshot in self.snapshots:
            last = latest.get(snapshot.event_id)
            if last is not None and snapshot.created_at < last:
                raise ValueError("Snapshots must be appended in creation order")
            latest[snapshot.event_id] = snapshot.created_at
            if snapshot.scheduled_for is not None:
                slot = (snapshot.event_id, snapshot.scheduled_for)
                if slot in slots:
                    raise ValueError("One scheduled refresh per schedule slot")
                slots.add(slot)

    @property
    def head(self) -> str:
        digest = GENESIS
        for snapshot in self.snapshots:
            digest = chain_digest(digest, snapshot.snapshot_id)
        return digest

    def append(self, snapshot: RecommendationSnapshot) -> RecommendationHistory:
        """A new history with ``snapshot`` added; an identical retry is a no-op."""
        if any(s.snapshot_id == snapshot.snapshot_id for s in self.snapshots):
            return self
        return RecommendationHistory(snapshots=self.snapshots + (snapshot,))

    def for_event(self, event_id: str) -> tuple[RecommendationSnapshot, ...]:
        return tuple(s for s in self.snapshots if s.event_id == event_id)

    def latest(self, event_id: str) -> RecommendationSnapshot | None:
        found = self.for_event(event_id)
        return found[-1] if found else None

    def changes(self, event_id: str) -> tuple[SnapshotChange, ...]:
        found = self.for_event(event_id)
        return tuple(explain_change(a, b) for a, b in zip(found, found[1:]))


# --- explaining changes ------------------------------------------------------------


class CauseKind(str, Enum):
    CUTOFF = "cutoff"
    DRAW = "draw"
    RANKINGS = "rankings"
    NEWS = "news"
    WITHDRAWALS = "withdrawals"
    LEDGER = "ledger"
    PLANNING = "planning"
    MODEL = "model"
    CALIBRATION = "calibration"
    RULES = "rules"
    SETTINGS = "settings"


@dataclass(frozen=True, kw_only=True)
class ChangeCause(Contract):
    kind: CauseKind
    detail: str


@dataclass(frozen=True, kw_only=True)
class SnapshotChange(Contract):
    event_id: str
    before_id: str
    after_id: str
    causes: tuple[ChangeCause, ...]
    news_added: tuple[UsedObservation, ...]
    news_removed: tuple[UsedObservation, ...]
    primaries_in: tuple[PlayerId, ...]
    primaries_out: tuple[PlayerId, ...]
    substitutes_changed: tuple[PlayerId, ...]
    expected_points_delta: float
    points_delta_se: float
    p_top3_delta: float | None
    within_noise: bool
    summary: tuple[str, ...]


def _versions(values: tuple[str, ...]) -> str:
    return ", ".join(values) if values else "none"


def explain_change(before: RecommendationSnapshot,
                   after: RecommendationSnapshot) -> SnapshotChange:
    """Which inputs changed between two snapshots of one event, and what that did."""
    if before.event_id != after.event_id:
        raise ValueError("Changes are explained within one event")
    if after.created_at < before.created_at:
        raise ValueError("Explain changes from the earlier snapshot to the later one")
    a, b = before.inputs, after.inputs
    causes: list[ChangeCause] = []

    def cause(kind: CauseKind, detail: str) -> None:
        causes.append(ChangeCause(kind=kind, detail=detail))

    if before.cutoff != after.cutoff:
        cause(CauseKind.CUTOFF, f"Information cutoff moved from {before.cutoff.isoformat()} "
                                f"to {after.cutoff.isoformat()}.")
    if a.draw_digest != b.draw_digest:
        cause(CauseKind.DRAW, "The draw changed (new or revised draw: "
                              f"{a.draw_source_version} -> {b.draw_source_version}).")
    if a.rankings_digest != b.rankings_digest:
        cause(CauseKind.RANKINGS, "The first-day ranking evidence changed.")
    old_news = {o.key: o for o in a.observations}
    new_news = {o.key: o for o in b.observations}
    added = tuple(new_news[k] for k in sorted(set(new_news) - set(old_news)))
    removed = tuple(old_news[k] for k in sorted(set(old_news) - set(new_news)))
    if added or removed or a.information_digest != b.information_digest:
        cause(CauseKind.NEWS, f"Information observations: {len(added)} new, "
                              f"{len(removed)} no longer used (superseded or expired).")
    if a.withdrawal_probabilities != b.withdrawal_probabilities:
        cause(CauseKind.WITHDRAWALS, "Explicit withdrawal probabilities changed.")
    if a.ledger_history_digest != b.ledger_history_digest:
        cause(CauseKind.LEDGER, "The season ledger changed (results, acceptances or "
                                "corrections became available).")
    if a.planning_digest != b.planning_digest:
        cause(CauseKind.PLANNING, "Rival or planning inputs changed (entries, known picks, "
                                  "appeal snapshot or later-event prospects).")
    va, vb = before.versions, after.versions
    if (va.artifact_sha256, va.model_versions) != (vb.artifact_sha256, vb.model_versions):
        cause(CauseKind.MODEL, f"Model {va.artifact} [{_versions(va.model_versions)}] -> "
                               f"{vb.artifact} [{_versions(vb.model_versions)}].")
    if va.calibration_versions != vb.calibration_versions:
        cause(CauseKind.CALIBRATION, f"Calibration {_versions(va.calibration_versions)} -> "
                                     f"{_versions(vb.calibration_versions)}.")
    if va.rule_register_version != vb.rule_register_version:
        cause(CauseKind.RULES, f"Rule register {va.rule_register_version} -> "
                               f"{vb.rule_register_version}.")
    settings = ("simulations", "seed", "objective", "season_objective", "season_plan")
    changed = [name for name in settings if getattr(a, name) != getattr(b, name)]
    if changed:
        cause(CauseKind.SETTINGS, "Settings changed: " + ", ".join(changed) + ".")

    old_primary = {p.primary.player_id: p for p in before.output.pairs}
    new_primary = {p.primary.player_id: p for p in after.output.pairs}
    primaries_in = tuple(p for p in new_primary if p not in old_primary)
    primaries_out = tuple(p for p in old_primary if p not in new_primary)
    substitutes = tuple(p for p in new_primary if p in old_primary
                        and new_primary[p].substitute != old_primary[p].substitute)
    delta = after.output.expected_points - before.output.expected_points
    # Each refresh draws its own scenarios, so the two estimates are independent.
    se = math.sqrt(before.output.points_se ** 2 + after.output.points_se ** 2)
    top3 = (None if before.output.p_top3 is None or after.output.p_top3 is None
            else after.output.p_top3 - before.output.p_top3)
    noise = abs(delta) <= 2 * se and (top3 is None or abs(top3) < P_TOP3_NOISE)

    summary = [c.detail for c in causes] or ["No input changed; only a new refresh."]
    if primaries_in or primaries_out:
        summary.append(f"Sheet: {len(primaries_in)} primary(ies) in, "
                       f"{len(primaries_out)} out.")
    elif substitutes:
        summary.append(f"Same primaries; {len(substitutes)} substitute(s) changed.")
    else:
        summary.append("Same sheet.")
    summary.append(f"Expected points {delta:+.1f} (± {2 * se:.1f} at two standard errors)"
                   + ("; within simulation noise." if noise else "."))
    return SnapshotChange(
        event_id=after.event_id, before_id=before.snapshot_id, after_id=after.snapshot_id,
        causes=tuple(causes), news_added=added, news_removed=removed,
        primaries_in=primaries_in, primaries_out=primaries_out,
        substitutes_changed=substitutes, expected_points_delta=delta, points_delta_se=se,
        p_top3_delta=top3, within_noise=noise, summary=tuple(summary))


# --- refresh policy ------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class RefreshSchedule(Contract):
    """Operator-configured refresh slots for one event (explicit times, no cron syntax)."""

    event_id: str
    times: tuple[datetime, ...]

    def __post_init__(self) -> None:
        super().__post_init__()
        if not self.times or list(self.times) != sorted(set(self.times)):
            raise ValueError("Schedule times must be unique and ascending")

    def due(self, now: datetime) -> datetime | None:
        """The latest slot at or before ``now``; earlier missed slots are not replayed."""
        past = [t for t in self.times if t <= now]
        return past[-1] if past else None

    def next(self, now: datetime) -> datetime | None:
        return next((t for t in self.times if t > now), None)


@dataclass(frozen=True, kw_only=True)
class RefreshDecision(Contract):
    allowed: bool
    trigger: RefreshTrigger
    reason: str
    scheduled_for: datetime | None
    next_scheduled: datetime | None


def authorize_refresh(trigger: RefreshTrigger, *, event_id: str, now: datetime,
                      deadline: datetime, history: RecommendationHistory,
                      schedule: RefreshSchedule | None) -> RefreshDecision:
    """Refresh only at the user's request or at a due, not yet used schedule slot."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Refresh time requires a timezone")
    if schedule is not None and schedule.event_id != event_id:
        schedule = None
    upcoming = schedule.next(now) if schedule else None
    if upcoming is not None and upcoming >= deadline:
        upcoming = None

    def decide(allowed: bool, reason: str, slot: datetime | None = None) -> RefreshDecision:
        return RefreshDecision(allowed=allowed, trigger=trigger, reason=reason,
                               scheduled_for=slot, next_scheduled=upcoming)

    if now >= deadline:
        return decide(False, "deadline_passed")
    if trigger is RefreshTrigger.USER_REQUEST:
        return decide(True, "user_request")
    if schedule is None:
        return decide(False, "no_schedule")
    slot = schedule.due(now)
    if slot is None:
        return decide(False, "not_due")
    if any(s.scheduled_for == slot for s in history.for_event(event_id)):
        return decide(False, "slot_already_refreshed")
    return decide(True, "schedule_due", slot)


# --- results and retroactivity -------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class RetroactiveChange(Contract):
    """A snapshot whose ledger inputs, replayed at its cutoff, no longer match."""

    snapshot_id: str
    event_id: str
    cutoff: datetime
    reason: str


def retroactive_changes(history: RecommendationHistory,
                        ledger: SeasonLedger) -> tuple[RetroactiveChange, ...]:
    """Snapshots whose pre-cutoff season ledger would now replay differently."""
    found = []
    for snapshot in history.snapshots:
        try:
            digest = ledger.replay(snapshot.cutoff).history_digest
        except ValueError:
            found.append(RetroactiveChange(
                snapshot_id=snapshot.snapshot_id, event_id=snapshot.event_id,
                cutoff=snapshot.cutoff, reason="ledger_no_longer_replays"))
            continue
        if digest != snapshot.inputs.ledger_history_digest:
            found.append(RetroactiveChange(
                snapshot_id=snapshot.snapshot_id, event_id=snapshot.event_id,
                cutoff=snapshot.cutoff, reason="ledger_history_changed_before_cutoff"))
    return tuple(found)


def _cutoff_view(ledger: SeasonLedger, cutoff: datetime) -> str | None:
    """The ledger history digest a snapshot at ``cutoff`` sees (None if it no longer replays)."""
    try:
        return ledger.replay(cutoff).history_digest
    except ValueError:
        return None


class RetroactiveImportError(ValueError):
    """A result import would change what a past snapshot saw before its cutoff."""

    def __init__(self, changes: tuple[RetroactiveChange, ...]) -> None:
        super().__init__(f"Import would rewrite the inputs of {len(changes)} snapshot(s)")
        self.changes = changes


@dataclass(frozen=True)
class ResultImport:
    """New season state and prediction diagnostics; past snapshots are untouched."""

    ledger: SeasonLedger
    log: PredictionLog
    outcomes: OutcomeImport


def import_results(*, ledger: SeasonLedger, log: PredictionLog,
                   history: RecommendationHistory, at: datetime,
                   records: tuple[LedgerRecord, ...] = (),
                   outcomes: tuple[MatchOutcome, ...] = ()) -> ResultImport:
    """Append audited season records and match outcomes, never rewriting the past.

    Ledger records (accepted sheets, audited points, corrections) update season
    state. Outcomes are attached to the prediction log, whose pre-match records
    stay byte-identical. Evidence must already be available at ``at``. The
    import is refused if any stored snapshot would replay different ledger
    inputs at its own cutoff than before the import (a backdated record), even
    one already flagged as retroactively changed, so past recommendations keep
    exactly the inputs they were made from.
    """
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("Import time requires a timezone")
    if any(r.evidence.available_at > at for r in records):
        raise ValueError("Ledger evidence is not yet available at the import time")
    updated = ledger.append(*records)
    new = []
    for snapshot in history.snapshots:
        after = _cutoff_view(updated, snapshot.cutoff)
        if after != _cutoff_view(ledger, snapshot.cutoff):
            new.append(RetroactiveChange(
                snapshot_id=snapshot.snapshot_id, event_id=snapshot.event_id,
                cutoff=snapshot.cutoff,
                reason=("ledger_no_longer_replays" if after is None
                        else "ledger_history_changed_before_cutoff")))
    if new:
        raise RetroactiveImportError(tuple(new))
    result = log.import_outcomes(outcomes, at=at)
    return ResultImport(ledger=updated, log=result.log, outcomes=result)
