"""Undated results ordered by event start date then round, on invented data only.

The historical source policy declares that draw-only sources give no per-match
time: results are ordered by their event's start date, then round, and no
timestamp is invented. Every record here is built in the test or by the seeded
synthetic generator; no historical dataset is read.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
import random

import pytest

from tennis_api.evaluation import (
    EloFactory,
    EvaluationConfig,
    FeatureProbeFactory,
    evaluate_development,
)
from tennis_api.evaluation.data import SeasonSplits, prepare
from tennis_api.evaluation.elo import EloParameters, rating_groups
from tennis_api.evaluation.features import FeatureConfig, FeatureStore
from tennis_api.evaluation.synthetic import SOURCE, synthetic_dataset
from tennis_api.models.canonical import (
    Event,
    EventId,
    Match,
    MatchId,
    MatchScore,
    MatchStatus,
    PlayerId,
    PredictionContext,
    Provenance,
    Surface,
    Tour,
    played_position,
)
from tennis_api.source_policy import load_policy

POLICY_PATH = Path(__file__).resolve().parents[1] / "docs" / "data" / "historical_source_policy.json"
RUN_AT = datetime(2026, 11, 28, tzinfo=timezone.utc)
FAST = EvaluationConfig(bootstrap_replicates=0)
A, B, C, D = (PlayerId(f"synthetic:{name}") for name in "abcd")
START = date(2023, 3, 6)


@pytest.fixture(scope="module")
def policy():
    return load_policy(POLICY_PATH)


@pytest.fixture(scope="module")
def dataset():
    return synthetic_dataset(first_season=2014, events_per_season=4)


@pytest.fixture(scope="module")
def undated(dataset):
    return replace(
        dataset, matches=tuple(replace(match, occurred_at=None) for match in dataset.matches)
    )


def utc(day, hour=0):
    return datetime.combine(day, time(hour), tzinfo=timezone.utc)


def provenance(available):
    return Provenance(
        source=SOURCE,
        source_version="1",
        source_record_id=None,
        observed_at=None,
        available_at=available,
        ingested_at=available + timedelta(hours=1),
    )


def make_event(name, start=START):
    return Event(
        event_id=EventId(f"synthetic:{name}"),
        name=name,
        tour=Tour.ATP,
        start_date=start,
        end_date=start + timedelta(days=6),
        surface=Surface.HARD,
        best_of=3,
        round_count=3,
        level="fixture",
        provenance=provenance(utc(start - timedelta(days=10))),
    )


def make_match(name, event, p1, p2, winner, round_number=1, start=True):
    return Match(
        match_id=MatchId(f"synthetic:{name}"),
        event_id=event.event_id,
        tour=Tour.ATP,
        player1_id=p1,
        player2_id=p2,
        surface=event.surface,
        best_of=3,
        round_number=round_number,
        occurred_at=None,
        status=MatchStatus.COMPLETED,
        winner_id=winner,
        score=MatchScore(sets=((6, 2), (6, 3)) if winner == p1 else ((2, 6), (3, 6))),
        provenance=provenance(utc(event.end_date + timedelta(days=1), 6)),
        event_start_date=event.start_date if start else None,
    )


def _run(dataset, policy, factories, **kwargs):
    kwargs.setdefault("config", FAST)
    return evaluate_development(
        dataset,
        factories,
        policy=policy,
        as_of=RUN_AT.date(),
        code_version="test",
        run_at=RUN_AT,
        **kwargs,
    )


def _predictions(report, name):
    return {
        fold.fold.name: {
            match_id: probability
            for item in fold.providers
            if item.provider == name
            for match_id, probability, _ in item.predictions
        }
        for fold in report.folds
    }


# --- contract ------------------------------------------------------------------


def test_only_an_undated_match_carries_its_event_start_date():
    event = make_event("contract")
    match = make_match("contract", event, A, B, A)
    with pytest.raises(ValueError, match="undated"):
        replace(match, occurred_at=START)
    assert Match.from_dict(match.to_dict()) == match


def test_unset_event_start_date_leaves_existing_digests_alone(dataset):
    """Records without the field serialise exactly as before it existed."""
    assert all("event_start_date" not in match.to_dict() for match in dataset.matches)
    undated = make_match("plain", make_event("plain"), A, B, A, start=False)
    assert "event_start_date" not in undated.to_dict()
    assert Match.from_dict(undated.to_dict()) == undated


def test_played_position_orders_by_event_start_then_round():
    event = make_event("order")
    later = make_event("later", START + timedelta(days=7))
    first = make_match("r1", event, A, B, A, round_number=1)
    second = make_match("r2", event, A, C, A, round_number=2)
    next_week = make_match("next", later, A, D, A, round_number=1)
    assert played_position(first) == (utc(START), 1)
    assert sorted((next_week, second, first), key=played_position) == [first, second, next_week]
    assert played_position(make_match("bare", event, A, B, A, start=False)) is None
    dated = replace(first, event_start_date=None, occurred_at=START)
    assert played_position(dated) == (datetime.combine(START, time.max, tzinfo=timezone.utc), 0)


def test_context_history_admits_only_earlier_events():
    previous = make_event("previous", START - timedelta(days=14))
    target = make_event("target")
    earlier = make_match("earlier", previous, A, B, A)

    def context(match):
        return PredictionContext(
            event=target, player1_id=A, player2_id=B, round_number=1,
            cutoff=utc(START), history=(match,),
        )

    assert context(earlier).history == (earlier,)
    # Published early, so only its place in play order can exclude it.
    same_day = replace(
        make_match("same-day", make_event("same-day"), A, C, A),
        provenance=provenance(utc(START - timedelta(days=1))),
    )
    for match in (same_day, replace(earlier, event_start_date=None)):
        with pytest.raises(ValueError, match="unknown-time or future"):
            context(match)


# --- preparation ---------------------------------------------------------------


def test_prepare_attaches_the_event_start_instead_of_quarantining(undated, policy):
    data = prepare(undated, SeasonSplits.from_policy(policy))
    assert "unknown_match_time" not in data.quarantined
    assert len(data.matches) == len(undated.matches)
    assert all(
        item.match.occurred_at is None and item.match.event_start_date == item.event.start_date
        for item in data.matches
    )
    # The dataset itself is not rewritten, so its digest is unchanged.
    assert all(match.event_start_date is None for match in undated.matches)


def test_policy_records_the_evaluation_path_prepare_implements(undated, policy):
    path = policy["match_timing"]["evaluation_path"]
    assert path["status"] == "implemented"
    assert policy["match_timing"]["ordering"] == "event_start_date_then_round"
    data = prepare(undated, SeasonSplits.from_policy(policy))
    assert "unknown_match_time" not in data.quarantined
    assert path["conflicting_event_start"] == "quarantine_event_start_date_differs_from_event"


def test_prepare_quarantines_a_conflicting_event_start(undated, policy):
    wrong = replace(
        undated.matches[0],
        event_start_date=date(1999, 1, 4),
    )
    data = prepare(replace(undated, matches=(wrong, *undated.matches[1:])), SeasonSplits.from_policy(policy))
    assert data.quarantined["event_start_date_differs_from_event"] == 1
    assert wrong.match_id not in {item.match.match_id for item in data.matches}


# --- ratings and features ------------------------------------------------------


def test_rating_groups_follow_event_start_then_round():
    event = make_event("groups")
    other = make_event("other")
    later = make_event("later", START + timedelta(days=7))
    matches = [
        make_match("late", later, A, B, B),
        make_match("final", event, A, C, A, round_number=3),
        make_match("other-r1", other, C, D, C),
        make_match("r1", event, A, B, A),
    ]
    random.Random(5).shuffle(matches)
    groups = rating_groups(matches)
    assert [[match.match_id for match in group] for _, group in groups] == [
        ["synthetic:other-r1", "synthetic:r1"],
        ["synthetic:final"],
        ["synthetic:late"],
    ]
    assert [instant for instant, _ in groups] == [utc(START), utc(START), utc(later.start_date)]
    with pytest.raises(ValueError, match="cannot be rated"):
        rating_groups([make_match("bare", event, A, B, A, start=False)])


def test_rounds_of_one_event_count_in_round_order_for_form():
    parameters = EloParameters(
        k=32.0, half_life_days=None, shrinkage=10.0, slope_bo3=1.0, slope_bo5=1.0,
        format_effect=False, format_decision="fixture", tuned=False, tuning_rows=0,
        tuning_log_loss=None,
    )
    store = FeatureStore(FeatureConfig(), parameters)
    event = make_event("form")
    # Match IDs sort against round order, so only the round can order them.
    store.add_matches(
        [make_match("z-r1", event, A, B, A, round_number=1), make_match("a-r2", event, A, C, C, round_number=2)]
    )
    played = store._played(A, utc(START + timedelta(days=14)))
    assert [match.match_id for match in played] == ["synthetic:a-r2", "synthetic:z-r1"]


# --- harness -------------------------------------------------------------------


def test_undated_dataset_runs_through_the_harness(undated, policy):
    factories = (EloFactory(surface_aware=True), FeatureProbeFactory())
    report = _run(undated, policy, factories, eval_seasons=[2023])
    for provider in report.folds[0].providers:
        assert provider.coverage == 1.0 and provider.predicted > 0
    shuffled = list(undated.matches)
    random.Random(7).shuffle(shuffled)
    again = _run(replace(undated, matches=tuple(shuffled)), policy, factories, eval_seasons=[2023])
    assert [fold.to_dict() for fold in again.folds] == [fold.to_dict() for fold in report.folds]


def test_no_target_or_later_undated_result_changes_a_prediction(undated, policy):
    def flipped(match):
        winner = match.player2_id if match.winner_id == match.player1_id else match.player1_id
        score = None if match.score is None else MatchScore(
            sets=tuple((b, a) for a, b in match.score.sets)
        )
        return replace(match, winner_id=winner, score=score)

    factories = (EloFactory(surface_aware=True), FeatureProbeFactory())
    reference = _run(undated, policy, factories, eval_seasons=[2023])
    events = {event.event_id: event for event in undated.events}
    targets = sorted(
        (event for event in undated.events if event.start_date.year == 2023),
        key=lambda event: event.start_date,
    )
    pivot = targets[len(targets) // 2]
    perturbed = replace(
        undated,
        matches=tuple(
            flipped(match)
            if match.status is MatchStatus.COMPLETED
            and events[match.event_id].start_date >= pivot.start_date
            else match
            for match in undated.matches
        ),
    )
    changed = _run(perturbed, policy, factories, eval_seasons=[2023])
    known_before = {
        match.match_id
        for match in undated.matches
        if events[match.event_id].start_date <= pivot.start_date
    }
    for name in ("surface_elo", "feature_probe"):
        before = _predictions(reference, name)["validation-2023"]
        after = _predictions(changed, name)["validation-2023"]
        unaffected = known_before & before.keys()
        assert unaffected and all(before[key] == after[key] for key in unaffected)
        assert any(before[key] != after[key] for key in before.keys() - known_before)
