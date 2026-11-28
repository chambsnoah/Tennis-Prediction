"""Recommendation snapshots, change explanations, refresh policy and result imports.

Everything is synthetic and built at runtime: placeholder players, events,
providers and versions. No real draws, entries or results are used.
"""

from __future__ import annotations

import warnings
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from tennis_api.models.canonical import (
    Coverage, EventId, MatchId, MatchProbability, MatchStatus, PlayerId, Provenance,
)
from tennis_api.monitoring import MatchOutcome, PredictionLog, PredictionRecord
from tennis_pool.history import (
    CauseKind, RecommendationHistory, RecommendationSnapshot, RefreshSchedule,
    RefreshTrigger, RetroactiveImportError, SheetOutput, SnapshotInputs, SnapshotVersions,
    UsedObservation, authorize_refresh, explain_change, import_results, retroactive_changes,
)
from tennis_pool.ledger import (
    Accepted, Band, EventPoints, EventTerms, LedgerRecord, Pair, SeasonLedger, Selection,
    Submitted,
)
from tennis_pool.rules import ProvisionalRulesWarning

START = datetime(2026, 3, 1, tzinfo=timezone.utc)
DEADLINE = START + timedelta(days=3)
EVENT = "indian_wells"
DIGEST = "a" * 64


def at(hours: float) -> datetime:
    return START + timedelta(hours=hours)


def evidence(hours: float, key: str) -> Provenance:
    return Provenance(source="synthetic", source_version="fixture-v1", source_record_id=key,
                      observed_at=at(hours), available_at=at(hours), ingested_at=at(hours))


def pid(number: int) -> PlayerId:
    return PlayerId(f"atp:p{number}")


def pair(primary: int, substitute: int | None = None) -> Pair:
    band = Band.TOP4 if primary <= 4 else Band.UNSEEDED
    sub = None if substitute is None else Selection(player_id=pid(substitute), band=band)
    return Pair(primary=Selection(player_id=pid(primary), band=band), substitute=sub)


SHEET = (pair(1, 2), pair(20), pair(21), pair(22), pair(23))


def observation(key: str, hours: float, player: int = 1) -> UsedObservation:
    return UsedObservation(source="synthetic-news", source_record_id=key, record_version=1,
                           player_id=pid(player), kind="injury_risk", available_at=at(hours))


def inputs(**changes: object) -> SnapshotInputs:
    base = SnapshotInputs(
        draw_digest="d" * 64, draw_source_version="draw-r1", rankings_digest="r" * 64,
        withdrawal_probabilities=((pid(1), 0.05),), ledger_history_digest="l" * 64,
        planning_digest="p" * 64,
        information_digest=None, observations=(), scenario_digest="s" * 64,
        simulations=2000, seed=2026, objective="expected_points",
        season_objective="expected_season_points", season_plan=False)
    return replace(base, **changes)


def snapshot(hours: float = 10, *, cutoff: float | None = None, pairs=SHEET, points=100.0,
             se=1.0, trigger=RefreshTrigger.USER_REQUEST, slot: float | None = None,
             **input_changes: object) -> RecommendationSnapshot:
    return RecommendationSnapshot(
        event_id=EVENT, created_at=at(hours), cutoff=at(hours if cutoff is None else cutoff),
        trigger=trigger, scheduled_for=None if slot is None else at(slot),
        inputs=inputs(**input_changes),
        versions=SnapshotVersions(artifact="fixture-model", artifact_sha256=DIGEST,
                                  model_versions=("fixture-v1",),
                                  calibration_versions=("uncalibrated",),
                                  rule_register_version="fixture-register"),
        output=SheetOutput(pairs=pairs, expected_points=points, points_se=se, p_top3=0.30,
                           p_top3_se=0.01, expected_payout_cents=None, alternatives=5,
                           near_ties=1),
        warnings=("Uncalibrated fixture provider.",))


# --- snapshots -----------------------------------------------------------------------


def test_snapshot_round_trips_and_its_id_binds_every_field():
    first = snapshot()
    again = RecommendationSnapshot.from_dict(first.to_dict())
    assert again == first and again.snapshot_id == first.snapshot_id
    assert snapshot(points=100.5).snapshot_id != first.snapshot_id
    assert snapshot(rankings_digest="x" * 64).snapshot_id != first.snapshot_id


def test_snapshot_rejects_future_information_and_inconsistent_schedule():
    with pytest.raises(ValueError, match="after its creation"):
        snapshot(10, cutoff=11)
    with pytest.raises(ValueError, match="schedule slot"):
        snapshot(trigger=RefreshTrigger.SCHEDULE)
    with pytest.raises(ValueError, match="schedule slot"):
        snapshot(slot=9)
    with pytest.raises(ValueError, match="strictly before the cutoff"):
        snapshot(10, cutoff=8, information_digest=DIGEST, observations=(observation("n1", 8),))
    with pytest.raises(ValueError, match="information snapshot digest"):
        snapshot(observations=(observation("n1", 1),))


def test_history_is_append_only_and_chained():
    history = RecommendationHistory()
    first, second = snapshot(10), snapshot(12, points=101.0)
    history = history.append(first).append(second)
    assert history.append(second) is history  # identical retry
    assert history.latest(EVENT) == second
    with pytest.raises(ValueError, match="creation order"):
        history.append(snapshot(11, points=99.0))
    assert RecommendationHistory(snapshots=(first,)).head != history.head
    restored = RecommendationHistory.from_dict(history.to_dict())
    assert restored.head == history.head


# --- explaining changes ---------------------------------------------------------------


def test_explain_change_names_inputs_and_sheet_effects():
    before = snapshot(10, cutoff=9)
    after = snapshot(20, cutoff=19, draw_digest="e" * 64, draw_source_version="draw-r2",
                     information_digest=DIGEST, observations=(observation("n1", 15),),
                     ledger_history_digest="m" * 64,
                     pairs=(pair(1, 3), pair(20), pair(21), pair(22), pair(24)), points=110.0)
    change = explain_change(before, after)
    kinds = {c.kind for c in change.causes}
    assert kinds == {CauseKind.CUTOFF, CauseKind.DRAW, CauseKind.NEWS, CauseKind.LEDGER}
    assert change.news_added == (observation("n1", 15),)
    assert change.primaries_in == (pid(24),) and change.primaries_out == (pid(23),)
    assert change.substitutes_changed == (pid(1),)
    assert change.expected_points_delta == pytest.approx(10.0)
    assert not change.within_noise
    assert any("draw" in line.lower() for line in change.summary)
    with pytest.raises(ValueError, match="earlier snapshot"):
        explain_change(after, before)


def test_rival_and_planning_inputs_are_a_named_cause():
    change = explain_change(snapshot(10, cutoff=9),
                            snapshot(11, cutoff=9, planning_digest="q" * 64))
    assert [c.kind for c in change.causes] == [CauseKind.PLANNING]


def test_small_metric_moves_are_called_noise():
    change = explain_change(snapshot(10, cutoff=9), snapshot(11, cutoff=9, points=101.0, se=1.0))
    assert change.within_noise and change.causes == ()
    assert "Same sheet." in change.summary


def test_history_changes_cover_consecutive_snapshots():
    history = (RecommendationHistory().append(snapshot(10, cutoff=9))
               .append(snapshot(11, cutoff=9, seed=7)).append(snapshot(12, cutoff=9, seed=8)))
    changes = history.changes(EVENT)
    assert len(changes) == 2
    assert all(c.causes[0].kind is CauseKind.SETTINGS for c in changes)


# --- refresh policy -------------------------------------------------------------------


def test_user_refresh_allowed_until_deadline():
    history = RecommendationHistory()
    ok = authorize_refresh(RefreshTrigger.USER_REQUEST, event_id=EVENT, now=at(1),
                           deadline=DEADLINE, history=history, schedule=None)
    assert ok.allowed and ok.reason == "user_request"
    late = authorize_refresh(RefreshTrigger.USER_REQUEST, event_id=EVENT, now=DEADLINE,
                             deadline=DEADLINE, history=history, schedule=None)
    assert not late.allowed and late.reason == "deadline_passed"


def test_scheduled_refresh_only_at_a_due_unused_slot():
    schedule = RefreshSchedule(event_id=EVENT, times=(at(6), at(30), at(100)))

    def ask(now: datetime, history: RecommendationHistory):
        return authorize_refresh(RefreshTrigger.SCHEDULE, event_id=EVENT, now=now,
                                 deadline=DEADLINE, history=history, schedule=schedule)

    empty = RecommendationHistory()
    assert ask(at(5), empty).reason == "not_due"
    due = ask(at(7), empty)
    assert due.allowed and due.scheduled_for == at(6) and due.next_scheduled == at(30)
    history = empty.append(snapshot(7, trigger=RefreshTrigger.SCHEDULE, slot=6))
    assert ask(at(8), history).reason == "slot_already_refreshed"
    # Missed slots are not replayed: only the latest due slot counts.
    assert ask(at(31), history).scheduled_for == at(30)
    # Slots at or after the deadline are never announced or used.
    assert ask(at(31), history).next_scheduled is None
    none = authorize_refresh(RefreshTrigger.SCHEDULE, event_id=EVENT, now=at(7),
                             deadline=DEADLINE, history=empty, schedule=None)
    assert none.reason == "no_schedule"
    other = RefreshSchedule(event_id="miami", times=(at(1),))
    assert authorize_refresh(RefreshTrigger.SCHEDULE, event_id=EVENT, now=at(7),
                             deadline=DEADLINE, history=empty,
                             schedule=other).reason == "no_schedule"


def test_schedule_times_must_be_sorted_and_unique():
    with pytest.raises(ValueError):
        RefreshSchedule(event_id=EVENT, times=(at(2), at(1)))
    with pytest.raises(ValueError):
        RefreshSchedule(event_id=EVENT, times=())


# --- results never rewrite past snapshots ---------------------------------------------

CALENDAR = (EventTerms(event_id=EVENT, deadline=at(20), provenance=evidence(0, "iw")),)


def season_ledger() -> SeasonLedger:
    records = (
        LedgerRecord(record_id="sub", entry_id="entry:own", event_id=EVENT,
                     effective_at=at(19), evidence=evidence(19, "sub"),
                     payload=Submitted(picks=SHEET, submitted_at=at(19), excel=True)),
        LedgerRecord(record_id="acc", entry_id="entry:own", event_id=EVENT,
                     effective_at=at(19.5), evidence=evidence(19.5, "acc"),
                     payload=Accepted(submission_id="sub", approved_by="fixture-commissioner")),
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ProvisionalRulesWarning)
        return SeasonLedger.create(CALENDAR, allow_provisional=True).append(*records)


def points(ledger: SeasonLedger, hours: float, key: str = "pts") -> LedgerRecord:
    digest = ledger.replay(at(100)).events[0].accounting_digest
    return LedgerRecord(record_id=key, entry_id="entry:own", event_id=EVENT,
                        effective_at=at(hours), evidence=evidence(hours, key),
                        payload=EventPoints(points=250, accounting_digest=digest))


def prediction(match: int, cutoff: float, p: float = 0.6) -> PredictionRecord:
    return PredictionRecord(
        match_id=MatchId(f"m:{match}"), event_id=EventId("e:iw"), recorded_at=at(cutoff),
        prediction=MatchProbability(
            player1_id=pid(1), player2_id=pid(30 + match), player1_win_probability=p,
            model_version="fixture-v1", calibration_version=None, cutoff=at(cutoff),
            context_digest="c" * 64, coverage=Coverage(observed=("ranking",), missing=()),
            warnings=(), includes_availability_risk=False))


def outcome(match: int, hours: float, verified: bool = True) -> MatchOutcome:
    return MatchOutcome(match_id=MatchId(f"m:{match}"), event_id=EventId("e:iw"),
                        winner_id=pid(1), status=MatchStatus.COMPLETED,
                        evidence=evidence(hours, f"res-{match}"),
                        verified_by="fixture-reviewer" if verified else None)


def test_import_updates_season_and_diagnostics_without_rewriting_snapshots():
    ledger = season_ledger()
    made = snapshot(10, cutoff=9, ledger_history_digest=ledger.replay(at(9)).history_digest)
    late = snapshot(19.75, cutoff=19.75,
                    ledger_history_digest=ledger.replay(at(19.75)).history_digest)
    history = RecommendationHistory().append(made).append(late)
    log = PredictionLog().record(prediction(1, 18))
    stored = history.to_dict()

    result = import_results(ledger=ledger, log=log, history=history, at=at(40),
                            records=(points(ledger, 30),), outcomes=(outcome(1, 30),))
    assert result.ledger.replay(at(41)).entries[0].season_points == 250
    assert result.log.predictions_digest == log.predictions_digest
    assert result.outcomes.accepted == 1 and not result.outcomes.quarantined
    assert len(result.log.scored("fixture-v1")) == 1
    assert history.to_dict() == stored
    assert retroactive_changes(history, result.ledger) == ()


def test_backdated_result_is_refused():
    ledger = season_ledger()
    made = snapshot(25, cutoff=25, ledger_history_digest=ledger.replay(at(25)).history_digest)
    history = RecommendationHistory().append(made)
    with pytest.raises(RetroactiveImportError) as refused:
        import_results(ledger=ledger, log=PredictionLog(), history=history, at=at(40),
                       records=(points(ledger, 21),))
    assert refused.value.changes[0].snapshot_id == made.snapshot_id
    assert refused.value.changes[0].reason == "ledger_history_changed_before_cutoff"


def test_backdated_result_is_refused_even_for_an_already_flagged_snapshot():
    ledger = season_ledger()
    flagged = snapshot(25, cutoff=25, ledger_history_digest="0" * 64)
    history = RecommendationHistory().append(flagged)
    assert retroactive_changes(history, ledger)  # already differs from the ledger
    with pytest.raises(RetroactiveImportError) as refused:
        import_results(ledger=ledger, log=PredictionLog(), history=history, at=at(40),
                       records=(points(ledger, 21),))
    assert refused.value.changes[0].snapshot_id == flagged.snapshot_id
    # A result after the cutoff leaves its view unchanged and is still accepted.
    import_results(ledger=ledger, log=PredictionLog(), history=history, at=at(40),
                   records=(points(ledger, 30),))


def test_import_refuses_evidence_from_the_future():
    ledger = season_ledger()
    with pytest.raises(ValueError, match="not yet available"):
        import_results(ledger=ledger, log=PredictionLog(), history=RecommendationHistory(),
                       at=at(29), records=(points(ledger, 30),))
    with pytest.raises(ValueError, match="not yet available"):
        import_results(ledger=ledger, log=PredictionLog(), history=RecommendationHistory(),
                       at=at(29), outcomes=(outcome(1, 30),))


def test_retroactive_check_reports_snapshots_that_no_longer_match():
    ledger = season_ledger()
    wrong = snapshot(25, cutoff=25, ledger_history_digest="0" * 64)
    found = retroactive_changes(RecommendationHistory().append(wrong), ledger)
    assert [c.reason for c in found] == ["ledger_history_changed_before_cutoff"]
