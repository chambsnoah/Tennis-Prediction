"""Backtests read cited information only through historical as-of snapshots.

Every player, event and observation is invented (``tennis_api.evaluation.synthetic``).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

import pytest

from tennis_api.evaluation import (
    DataGateBlocked,
    DatasetOrigin,
    EvaluationConfig,
    EvaluationDataset,
    PredictionUnavailable,
    evaluate_development,
)
from tennis_api.evaluation.candidates import window_digest, window_before
from tennis_api.evaluation.data import event_cutoff, require_data_permission
from tennis_api.evaluation.harness import TrainingWindow, development_folds
from tennis_api.evaluation.synthetic import synthetic_dataset, synthetic_observation
from tennis_api.evaluation.data import SeasonSplits
from tennis_api.models.canonical import PlayerId
from tennis_api.models.information import (
    InformationCollection,
    InformationKind,
    InformationStatus,
    InjuryRisk,
    SnapshotMode,
)
from tennis_api.source_policy import load_policy

POLICY_PATH = Path(__file__).resolve().parents[1] / "docs" / "data" / "historical_source_policy.json"
RUN_AT = datetime(2026, 11, 28, tzinfo=timezone.utc)
# Imported today: only archive evidence can place these records in the past.
PRESENT = datetime(2026, 11, 1, tzinfo=timezone.utc)
FAST = EvaluationConfig(bootstrap_replicates=0)


def utc(day: date, hour: int = 0) -> datetime:
    return datetime.combine(day, time(hour), tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def policy():
    return load_policy(POLICY_PATH)


@pytest.fixture(scope="module")
def base():
    # Seasons 2021-2022 train; 2023 is the one evaluated season (fold cutoff 2023-01-08).
    return synthetic_dataset(
        first_season=2021, last_season=2023, events_per_season=3, players=8,
        draw_rounds=2, walkover_rate=0.0,
    )


def events_of(dataset, season):
    return sorted(
        (event for event in dataset.events if event.start_date.year == season),
        key=lambda event: event.start_date,
    )


def roster(dataset, event):
    return sorted(
        {
            player
            for match in dataset.matches
            if match.event_id == event.event_id
            for player in (match.player1_id, match.player2_id)
        }
    )


class Reader:
    """Fits nothing; records every information snapshot it is handed."""

    name = "reader"

    def __init__(self):
        self.windows = []
        self.snapshots = []

    def fit(self, window):
        self.windows.append(window)
        return self

    def observe_information(self, snapshot):
        self.snapshots.append(snapshot)

    def predict(self, context):
        raise PredictionUnavailable("information_reader")


def run(dataset, policy, factory):
    return evaluate_development(
        dataset, (factory,), policy=policy, as_of=RUN_AT.date(),
        code_version="test", run_at=RUN_AT, config=FAST, eval_seasons=(2023,),
    )


def ids(snapshot):
    return sorted(item.provenance.source_record_id for item in snapshot.observations)


def test_backtests_see_only_archived_information_known_before_each_event(policy, base):
    train = events_of(base, 2022)[-1]  # starts 2022-08-28
    first, second = events_of(base, 2023)[:2]  # 2023-01-08 (fold cutoff), 2023-05-04
    a, b, c = roster(base, train)[:3]
    p1, p2 = roster(base, first)[:2]
    q1, q2 = roster(base, second)[:2]
    before_train = utc(train.start_date - timedelta(days=10))
    observations = (
        # Archived before the training event: the only training record fitted on.
        synthetic_observation(train, a, record_id="train-archived", available_at=before_train,
                              archived_at=before_train + timedelta(days=2), ingested_at=PRESENT),
        # Claims early availability but only reached us today: present-day news.
        synthetic_observation(train, b, record_id="train-present-day", available_at=before_train,
                              ingested_at=PRESENT),
        # Ingested before the event but never archived: still not evidence.
        synthetic_observation(train, c, record_id="train-unarchived", available_at=before_train,
                              ingested_at=before_train + timedelta(days=1)),
        # Archived only once the training event had started.
        synthetic_observation(train, a, record_id="train-late-archive", available_at=before_train,
                              archived_at=utc(train.start_date) + timedelta(hours=1),
                              ingested_at=PRESENT),
        synthetic_observation(first, p1, record_id="first-archived",
                              available_at=utc(date(2022, 12, 20)),
                              archived_at=utc(date(2022, 12, 22)), ingested_at=PRESENT),
        # Known after the fold cutoff, before the second event: evaluation only.
        synthetic_observation(second, q1, record_id="second-after-fold-cutoff",
                              available_at=utc(date(2023, 2, 1)),
                              archived_at=utc(date(2023, 2, 2)), ingested_at=PRESENT),
        # Available exactly at the second event's cutoff: not strictly before it.
        synthetic_observation(second, q2, record_id="second-at-cutoff",
                              available_at=utc(second.start_date),
                              archived_at=utc(second.start_date), ingested_at=PRESENT),
        # Present-day news about an evaluated event.
        synthetic_observation(first, p2, record_id="first-present-day",
                              available_at=utc(date(2022, 12, 20)), ingested_at=PRESENT),
    )
    dataset = replace(base, information=InformationCollection(revision="r1", observations=observations))
    reader = Reader()
    report = run(dataset, policy, reader)

    (window,) = reader.windows
    assert window.cutoff == utc(first.start_date)
    assert {snapshot.event_id for snapshot in window.information} == {
        event.event_id for event in window.events
    }
    by_event = {snapshot.event_id: snapshot for snapshot in window.information}
    assert ids(by_event[train.event_id]) == ["train-archived"]
    assert all(not snapshot.observations for key, snapshot in by_event.items() if key != train.event_id)
    train_match = next(match for match in window.matches if match.event_id == train.event_id)
    assert window.information_for(train_match) is by_event[train.event_id]

    assert [(snapshot.event_id, ids(snapshot)) for snapshot in reader.snapshots] == [
        (first.event_id, ["first-archived"]),
        (second.event_id, ["second-after-fold-cutoff"]),
        (events_of(base, 2023)[2].event_id, []),
    ]
    for snapshot in (*window.information, *reader.snapshots):
        assert snapshot.mode is SnapshotMode.HISTORICAL_RECONSTRUCTION
        for item in snapshot.observations:
            assert item.provenance.available_at < snapshot.cutoff
            assert item.historical_snapshot.available_at < snapshot.cutoff
    for snapshot in window.information:
        assert snapshot.cutoff <= window.cutoff
    assert report.lineage["information"] == {
        "revision": "r1",
        "digest": dataset.information.digest,
        "snapshot_mode": "historical_reconstruction",
    }


def test_conflicting_stale_and_missing_information_stays_visible(policy, base):
    first = events_of(base, 2023)[0]
    p1, p2, p3 = roster(base, first)[:3]
    known = utc(date(2022, 12, 20))

    def risk(player, record_id, probability, **timing):
        return synthetic_observation(
            first, player, record_id=record_id, available_at=known,
            archived_at=known + timedelta(days=1), ingested_at=PRESENT,
            payload=InjuryRisk(probability=probability), **timing,
        )

    observations = (
        risk(p1, "risk-low", 0.1),
        risk(p1, "risk-high", 0.3),
        risk(p2, "risk-expired", 0.2, expires_at=known + timedelta(days=10)),
    )
    dataset = replace(base, information=InformationCollection(revision="r1", observations=observations))
    reader = Reader()
    run(dataset, policy, reader)
    snapshot = reader.snapshots[0]
    assert snapshot.event_id == first.event_id
    conflict = snapshot.state(p1, InformationKind.INJURY_RISK)
    assert conflict.status is InformationStatus.CONFLICTING
    assert sorted(item.payload.probability for item in conflict.active) == [0.1, 0.3]
    stale = snapshot.state(p2, InformationKind.INJURY_RISK)
    assert (stale.status, stale.missing) == (InformationStatus.STALE, True)
    missing = snapshot.state(p3, InformationKind.INJURY_RISK)
    assert (missing.status, missing.missing) == (InformationStatus.MISSING, True)


def window_fixture(base, information):
    splits = SeasonSplits.from_policy(load_policy(POLICY_PATH))
    (fold,) = development_folds(splits, (2023,))
    events = tuple(events_of(base, 2021) + events_of(base, 2022))
    return TrainingWindow(
        fold=fold,
        cutoff=utc(events_of(base, 2023)[0].start_date),
        seed=1,
        events=events,
        matches=tuple(m for m in base.matches if m.event_id in {e.event_id for e in events}),
        rankings=(),
        statistics=(),
        information=information,
    )


def test_training_windows_refuse_information_they_could_not_have_known(base):
    train = events_of(base, 2022)[-1]
    first = events_of(base, 2023)[0]
    players = tuple(roster(base, train))
    known = utc(train.start_date - timedelta(days=5))
    collection = InformationCollection(
        revision="r1",
        observations=(
            synthetic_observation(train, players[0], record_id="known", available_at=known,
                                  archived_at=known, ingested_at=known + timedelta(hours=1)),
        ),
    )

    def snapshot(event, cutoff, mode=SnapshotMode.HISTORICAL_RECONSTRUCTION):
        return collection.as_of(cutoff=cutoff, event_id=event.event_id, tour=event.tour,
                                player_ids=players, mode=mode)

    valid = snapshot(train, event_cutoff(train))
    assert window_fixture(base, (valid,)).information == (valid,)
    refused = {
        "locally known": snapshot(train, event_cutoff(train), SnapshotMode.LOCALLY_KNOWN),
        "cut after the event start": snapshot(train, event_cutoff(train) + timedelta(days=1)),
        "event outside the window": snapshot(first, event_cutoff(first)),
    }
    for label, item in refused.items():
        with pytest.raises(ValueError, match="historical as-of snapshot"):
            window_fixture(base, (item,))
    with pytest.raises(ValueError, match="historical as-of snapshot"):
        window_fixture(base, (valid, valid))


def test_tuning_windows_keep_only_information_of_their_own_events(base):
    seasons = {event.event_id: event.start_date.year for event in base.events}
    collection = InformationCollection(revision="r1")
    snapshots = tuple(
        collection.as_of(cutoff=event_cutoff(event), event_id=event.event_id, tour=event.tour,
                         player_ids=tuple(roster(base, event)),
                         mode=SnapshotMode.HISTORICAL_RECONSTRUCTION)
        for event in events_of(base, 2021) + events_of(base, 2022)
    )
    window = window_fixture(base, snapshots)
    earlier = window_before(window, utc(events_of(base, 2022)[0].start_date))
    assert {seasons[s.event_id] for s in earlier.information} == {2021}
    assert {s.event_id for s in earlier.information} == {e.event_id for e in earlier.events}
    # The fitted data digest binds the information only when there is some.
    assert window_digest(window) != window_digest(replace(window, information=()))
    assert window_digest(window_fixture(base, ())) == window_digest(replace(window, information=()))


def test_information_is_digested_and_gated_with_the_dataset(base):
    event = events_of(base, 2022)[0]
    player = PlayerId(roster(base, event)[0])
    item = synthetic_observation(event, player, record_id="n1",
                                 available_at=utc(date(2022, 1, 1)), ingested_at=PRESENT)
    with_info = replace(base, information=InformationCollection(revision="r1", observations=(item,)))
    assert "information" not in base.to_dict()
    assert with_info.digest != base.digest
    assert replace(with_info, information=InformationCollection(revision="r2", observations=(item,))).digest != with_info.digest

    real_news = replace(item, provenance=replace(item.provenance, source="news-desk"))
    with pytest.raises(ValueError, match="synthetic information"):
        replace(base, information=InformationCollection(revision="r1", observations=(real_news,)))
    real = EvaluationDataset(
        origin=DatasetOrigin.SOURCE, source_id="example-source", source_version="1",
        events=(), matches=(),
        information=InformationCollection(revision="r1", observations=(real_news,)),
    )
    with pytest.raises(DataGateBlocked) as blocked:
        require_data_permission(real, load_policy(POLICY_PATH), RUN_AT.date())
    assert "information_sources_not_gated" in blocked.value.unmet
