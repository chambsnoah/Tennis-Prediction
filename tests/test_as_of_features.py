"""As-of features on invented data only.

Every player, event, result and statistics record is built here or by the
seeded synthetic generator; no historical dataset is read.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
import math
from pathlib import Path
import random

import pytest

from tennis_api.evaluation import (
    EloConfig,
    EloFactory,
    EvaluationConfig,
    Fold,
    Partition,
    PredictionUnavailable,
    RankingBaselineFactory,
    TrainingWindow,
    evaluate_development,
)
from tennis_api.evaluation.data import event_cutoff
from tennis_api.evaluation.elo import EloState, result_release
from tennis_api.evaluation.features import (
    COVERAGE_GROUPS,
    PLAYER_FEATURES,
    UNAVAILABLE_FEATURES,
    FeatureConfig,
    FeaturePreprocessor,
    FeatureProbeFactory,
    FeatureStore,
    MatchFeatures,
    fit_features,
)
from tennis_api.evaluation.synthetic import SOURCE, synthetic_dataset
from tennis_api.models.canonical import (
    Event,
    EventId,
    Match,
    MatchId,
    MatchScore,
    MatchStatus,
    PlayerId,
    PlayerMatchStats,
    PredictionContext,
    Provenance,
    RankingSnapshot,
    Surface,
    Tour,
)
from tennis_api.source_policy import load_policy

POLICY_PATH = Path(__file__).resolve().parents[1] / "docs" / "data" / "historical_source_policy.json"
RUN_AT = datetime(2026, 11, 28, tzinfo=timezone.utc)
FAST = EvaluationConfig(bootstrap_replicates=0)
A, B, C, D = (PlayerId(f"synthetic:{name}") for name in "abcd")
FOLD = Fold("validation-2023", Partition.VALIDATION, (2000, 2022), 2023)


@pytest.fixture(scope="module")
def policy():
    return load_policy(POLICY_PATH)


@pytest.fixture(scope="module")
def dataset():
    return synthetic_dataset(
        first_season=2014,
        events_per_season=4,
        statistics=True,
        late_statistics_rate=0.1,
        missing_statistics_rate=0.1,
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


def make_event(name, start, surface=Surface.HARD, best_of=3, level="fixture"):
    return Event(
        event_id=EventId(f"synthetic:{name}"),
        name=name,
        tour=Tour.ATP,
        start_date=start,
        end_date=start + timedelta(days=6),
        surface=surface,
        best_of=best_of,
        round_count=3,
        level=level,
        provenance=provenance(utc(start - timedelta(days=10))),
    )


def make_match(name, event, p1, p2, winner, played=None, status=MatchStatus.COMPLETED):
    played = event.start_date + timedelta(days=1) if played is None else played
    score = None
    if status is MatchStatus.COMPLETED:
        score = MatchScore(sets=((6, 2), (6, 3)) if winner == p1 else ((2, 6), (3, 6)))
    return Match(
        match_id=MatchId(f"synthetic:{name}"),
        event_id=event.event_id,
        tour=Tour.ATP,
        player1_id=p1,
        player2_id=p2,
        surface=event.surface,
        best_of=event.best_of,
        round_number=1,
        occurred_at=played,
        status=status,
        winner_id=winner,
        score=score,
        provenance=provenance(utc(event.end_date + timedelta(days=1), 6)),
        withdrawn_player_id=(p1 if winner == p2 else p2)
        if status is MatchStatus.WALKOVER
        else None,
    )


def make_stats(match, player, available, **counts):
    values = dict(
        service_points=80,
        first_serves_in=50,
        first_serve_points_won=35,
        second_serve_points_won=15,
        return_points=70,
        return_points_won=28,
    )
    values.update(counts)
    return PlayerMatchStats(
        match_id=match.match_id, player_id=player, provenance=provenance(available), **values
    )


def context(event, p1, p2, cutoff=None, rankings=()):
    return PredictionContext(
        event=event,
        player1_id=p1,
        player2_id=p2,
        round_number=1,
        cutoff=cutoff or utc(event.start_date),
        rankings=tuple(rankings),
    )


def window(events, matches, cutoff, statistics=(), rankings=()):
    return TrainingWindow(
        fold=FOLD,
        cutoff=cutoff,
        seed=1,
        events=tuple(events),
        matches=tuple(matches),
        rankings=tuple(rankings),
        statistics=tuple(statistics),
    )


def flipped(match):
    winner = match.player2_id if match.winner_id == match.player1_id else match.player1_id
    loser = match.player1_id if winner == match.player2_id else match.player2_id
    score = None
    if match.score is not None:
        score = MatchScore(sets=tuple((b, a) for a, b in match.score.sets))
    return replace(
        match,
        winner_id=winner,
        score=score,
        withdrawn_player_id=loser if match.status is MatchStatus.WALKOVER else None,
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


def _predictions(report, provider):
    return {
        fold.fold.name: {
            match_id: probability
            for item in fold.providers
            if item.provider == provider
            for match_id, probability, _ in item.predictions
        }
        for fold in report.folds
    }


class RecordingProbe:
    """Delegates to a fitted probe and records what each prediction read."""

    def __init__(self, probe, log):
        self.probe = probe
        self.log = log

    def observe(self, matches, cutoff):
        for match in matches:
            self.log["delivered"].setdefault(match.match_id, cutoff)
        self.probe.observe(matches, cutoff)

    def observe_statistics(self, statistics, cutoff):
        self.log["cutoffs"].append(cutoff)
        for stats in statistics:
            self.log["statistics"].append((stats, cutoff))
        self.probe.observe_statistics(statistics, cutoff)

    def predict(self, context):
        fitted = self.probe.features
        response = self.probe.predict(context)
        if context.player1_id < context.player2_id:
            mirrored_response = self.probe.predict(context.swapped())
            features = fitted.features(context)
            mirrored = fitted.features(context.swapped())
            vector = fitted.preprocessor.transform(features)
            self.log["targets"][context.target_match_id] = {
                "context": context,
                "features": features,
                "vector": vector,
                "target_known": context.target_match_id in fitted.store,
                "swap_features": mirrored == features.swapped(),
                "swap_vector": fitted.preprocessor.transform(mirrored)
                == tuple(-value for value in vector),
                "swap_context": fitted.preprocessor.context(mirrored)
                == fitted.preprocessor.context(features),
                "swap_coverage": fitted.preprocessor.coverage(mirrored)
                == fitted.preprocessor.coverage(features),
                "complement_error": abs(
                    response.player1_win_probability
                    + mirrored_response.player1_win_probability
                    - 1
                ),
                "same_lineage": (response.coverage, response.warnings, response.model_version)
                == (
                    mirrored_response.coverage,
                    mirrored_response.warnings,
                    mirrored_response.model_version,
                ),
            }
        return response


class RecordingFactory:
    name = "feature_probe"

    def __init__(self, config=FeatureConfig()):
        self.inner = FeatureProbeFactory(config=config)
        self.logs = {}
        self.probes = {}

    @property
    def config_digest(self):
        return self.inner.config_digest

    def fit(self, window):
        probe = self.inner.fit(window)
        self.probes[window.fold.name] = probe
        log = self.logs.setdefault(
            window.fold.name,
            {
                "window": window,
                "delivered": {match.match_id: window.cutoff for match in window.matches},
                "statistics": [],
                "cutoffs": [],
                "targets": {},
            },
        )
        return RecordingProbe(probe, log)


@pytest.fixture(scope="module")
def recorded(dataset, policy):
    factory = RecordingFactory()
    report = _run(dataset, policy, (factory,))
    return factory, report


# --- harness integration -------------------------------------------------------


def test_probe_runs_through_the_harness_with_its_lineage(recorded):
    factory, report = recorded
    assert report.lineage["candidate_configs"]["feature_probe"] == factory.config_digest
    for fold in report.folds:
        (item,) = fold.providers
        assert item.coverage == 1.0 and item.predicted > 0
        assert item.overall.log_loss is not None and item.overall.log_loss < math.log(2)
        (version,) = item.model_versions
        assert version.startswith(f"feature_probe/1:{fold.fold.name}:as_of_features/1:rows=")
        assert ":tuned]" in version
        assert item.warnings["uncalibrated_feature_probe"] == item.predicted
        assert item.warnings["missing:age"] == item.predicted


def test_config_digest_binds_every_feature_setting():
    base = FeatureProbeFactory()
    digests = {
        base.config_digest,
        FeatureProbeFactory(config=FeatureConfig(form_matches=5)).config_digest,
        FeatureProbeFactory(config=FeatureConfig(serve_prior_points=100.0)).config_digest,
        FeatureProbeFactory(config=FeatureConfig(elo=EloConfig(k_grid=(32.0,)))).config_digest,
    }
    assert len(digests) == 4


@pytest.mark.parametrize(
    "changes",
    [{"form_matches": 0}, {"form_prior": -1.0}, {"serve_prior_points": math.inf}, {"workload_days": 0}],
)
def test_invalid_feature_configuration_is_refused(changes):
    with pytest.raises(ValueError):
        FeatureConfig(**changes)


def test_statistics_are_delivered_once_and_only_after_publication(policy):
    # Monthly events, so a record published 30 days late misses the next start.
    dense = synthetic_dataset(
        first_season=2021, events_per_season=12, statistics=True, late_statistics_rate=0.3
    )
    factory = RecordingFactory()
    _run(dense, policy, (factory,), eval_seasons=[2023])
    events = {event.event_id: event for event in dense.events}
    matches = {match.match_id: match for match in dense.matches}
    (log,) = factory.logs.values()
    window = log["window"]
    # Every evaluated event start, derived from the events, not from the hook.
    cutoffs = sorted(
        {event_cutoff(event) for event in dense.events if event.start_date.year == 2023}
    )
    assert cutoffs[0] == window.cutoff
    assert log["cutoffs"] == cutoffs  # observe_statistics ran once per event
    # The schedule derived from the records alone: a result is known at the
    # first cutoff on or after its release (the training cutoff if it was fitted
    # on); its statistics at the first cutoff from then on that follows their
    # own publication.
    expected_window = set()
    expected = set()
    delayed = 0
    for stats in dense.statistics:
        match = matches[stats.match_id]
        release = result_release(match, events[match.event_id])
        available = stats.provenance.available_at
        if release <= window.cutoff:
            if available < window.cutoff:
                expected_window.add((stats.match_id, stats.player_id))
                continue
            known = window.cutoff
        else:
            known = next((cutoff for cutoff in cutoffs if cutoff >= release), None)
        due = None if known is None else next(
            (cutoff for cutoff in cutoffs if cutoff >= known and cutoff > available), None
        )
        if due is not None:
            expected.add((stats.match_id, stats.player_id, due))
            delayed += due > known
    observed = [(stats.match_id, stats.player_id, cutoff) for stats, cutoff in log["statistics"]]
    assert len(observed) == len(set(observed))
    assert set(observed) == expected
    assert {(stats.match_id, stats.player_id) for stats in window.statistics} == expected_window
    assert delayed  # some records were published after their result was known


def test_statistics_delivery_leaves_existing_baselines_unchanged(dataset, policy):
    factories = (RankingBaselineFactory(), EloFactory())
    with_stats = _run(dataset, policy, factories, eval_seasons=[2023])
    without = _run(replace(dataset, statistics=()), policy, factories, eval_seasons=[2023])
    for name in ("ranking_baseline", "elo"):
        assert _predictions(with_stats, name) == _predictions(without, name)


# --- leakage -------------------------------------------------------------------------


def test_features_never_read_the_target_or_unpublished_records(recorded):
    factory, _ = recorded
    for log in factory.logs.values():
        assert log["targets"]
        for entry in log["targets"].values():
            assert not entry["target_known"]
            features = entry["features"]
            for player in (features.player1, features.player2):
                for source in player.sources.values():
                    assert source.latest_available is None or (
                        source.latest_available < features.cutoff
                    )


def test_no_target_or_later_result_or_statistic_changes_a_feature(dataset, policy):
    reference = RecordingFactory()
    _run(dataset, policy, (reference,), eval_seasons=[2023])
    events = {event.event_id: event for event in dataset.events}
    targets = sorted(
        (event for event in dataset.events if event.start_date.year == 2023),
        key=lambda event: event.start_date,
    )
    pivot = targets[len(targets) // 2]
    later = {
        match.match_id
        for match in dataset.matches
        if events[match.event_id].start_date >= pivot.start_date
    }
    perturbed = replace(
        dataset,
        matches=tuple(
            flipped(match) if match.match_id in later else match for match in dataset.matches
        ),
        statistics=tuple(stats for stats in dataset.statistics if stats.match_id not in later),
    )
    changed = RecordingFactory()
    _run(perturbed, policy, (changed,), eval_seasons=[2023])
    before = reference.logs["validation-2023"]["targets"]
    after = changed.logs["validation-2023"]["targets"]
    assert before.keys() == after.keys()
    unaffected = [key for key in before if events[before[key]["context"].event.event_id].start_date <= pivot.start_date]
    affected = [key for key in before if key not in unaffected]
    assert unaffected and affected
    for key in unaffected:
        assert before[key]["features"] == after[key]["features"]
        assert before[key]["vector"] == after[key]["vector"]
    assert any(before[key]["features"] != after[key]["features"] for key in affected)
    # The fold's fit (training rows, preprocessing, weights) is untouched.
    assert (
        reference.probes["validation-2023"].weights == changed.probes["validation-2023"].weights
    )


def test_preprocessing_is_fitted_on_the_training_window_only(dataset, policy):
    reference = RecordingFactory()
    _run(dataset, policy, (reference,), eval_seasons=[2023])
    later = replace(
        dataset,
        matches=tuple(
            flipped(match) if match.event_id >= "synthetic:e2023" else match
            for match in dataset.matches
        ),
        statistics=tuple(
            stats for stats in dataset.statistics if stats.match_id < "synthetic:m2023"
        ),
    )
    changed = RecordingFactory()
    _run(later, policy, (changed,), eval_seasons=[2023])
    first = reference.probes["validation-2023"]
    second = changed.probes["validation-2023"]
    assert first.features.preprocessor == second.features.preprocessor
    assert first.weights == second.weights
    assert [row.features for row in first.features.training_rows] == [
        row.features for row in second.features.training_rows
    ]


def test_training_rows_use_only_results_released_before_each_event(dataset, policy):
    factory = RecordingFactory()
    _run(dataset, policy, (factory,), eval_seasons=[2020])
    fitted = factory.probes["train-2020"].features
    window = factory.logs["train-2020"]["window"]
    events = {event.event_id: event for event in window.events}
    for row in fitted.training_rows:
        for player in (row.features.player1, row.features.player2):
            for source in player.sources.values():
                assert source.latest_available is None or source.latest_available < row.features.cutoff
    # Flipping one training event and everything after it leaves earlier rows alone.
    pivot = sorted(window.events, key=lambda event: event.start_date)[len(window.events) // 2]
    changed_window = replace(
        window,
        matches=tuple(
            flipped(match)
            if events[match.event_id].start_date >= pivot.start_date
            else match
            for match in window.matches
        ),
    )
    rerun = fit_features(changed_window)
    before = {row.match_id: row for row in fitted.training_rows}
    after = {row.match_id: row for row in rerun.training_rows}
    assert before.keys() == after.keys()
    earlier = [
        key for key, row in before.items() if row.features.cutoff <= datetime.combine(
            pivot.start_date, time.min, tzinfo=timezone.utc
        )
    ]
    assert earlier
    # Elo tuning may pick other parameters, so compare what tuning cannot reach.
    for key in earlier:
        for side in ("player1", "player2"):
            first = getattr(before[key].features, side)
            second = getattr(after[key].features, side)
            assert first.serve == second.serve and first.returns == second.returns
            assert first.values["log_rank"] == second.values["log_rank"]
            assert first.values["log_rest_days"] == second.values["log_rest_days"]
            assert first.values["recent_matches"] == second.values["recent_matches"]


def test_training_statistics_wait_for_their_own_publication():
    early = make_event("early", date(2021, 1, 4))
    middle = make_event("middle", date(2021, 2, 1))
    late = make_event("late", date(2021, 4, 5))
    first = make_match("m1", early, A, B, A)
    second = make_match("m2", middle, A, C, A)
    third = make_match("m3", late, A, D, A)
    published = utc(date(2021, 3, 1))
    stats = (make_stats(first, A, published),)
    fitted = fit_features(
        window((early, middle, late), (first, second, third), utc(date(2021, 6, 1)), stats)
    )
    rows = {row.match_id: row for row in fitted.training_rows}
    assert rows[second.match_id].features.player1.serve == (0, 0)
    assert rows[third.match_id].features.player1.serve == (50, 80)
    # Outside the window the record is unknown, so nothing is imputed as observed.
    assert rows[second.match_id].features.player1.sources["serve_points_won"].records == 0


# --- symmetry and order ---------------------------------------------------------------


def test_swapped_contexts_negate_the_vector_exactly(recorded):
    factory, _ = recorded
    for log in factory.logs.values():
        for entry in log["targets"].values():
            assert entry["swap_features"]
            assert entry["swap_vector"]
            assert entry["swap_context"]
            assert entry["swap_coverage"]


def test_probe_complements_swapped_contexts(recorded):
    factory, _ = recorded
    for log in factory.logs.values():
        for entry in log["targets"].values():
            assert entry["complement_error"] < 1e-12
            assert entry["same_lineage"]


def test_shuffled_records_give_identical_reports(dataset, policy):
    reference = _run(dataset, policy, (FeatureProbeFactory(),), eval_seasons=[2024])
    rng = random.Random(5)
    matches, statistics, rankings = (list(dataset.matches), list(dataset.statistics), list(dataset.rankings))
    for items in (matches, statistics, rankings):
        rng.shuffle(items)
    shuffled = replace(
        dataset, matches=tuple(matches), statistics=tuple(statistics), rankings=tuple(rankings)
    )
    other = _run(shuffled, policy, (FeatureProbeFactory(),), eval_seasons=[2024])
    assert [fold.to_dict() for fold in other.folds] == [fold.to_dict() for fold in reference.folds]
    assert _predictions(other, "feature_probe") == _predictions(reference, "feature_probe")


def _store():
    fitted = fit_features(window((), (), utc(date(2021, 1, 1))))
    return FeatureStore(FeatureConfig(), fitted.elo_parameters)


def _season():
    events = [make_event(f"o{index}", date(2021, 1, 4) + timedelta(weeks=index)) for index in range(4)]
    matches = []
    for index, event in enumerate(events):
        # Two matches per event on one date: a single simultaneous group.
        matches.append(make_match(f"o{index}a", event, A, B, A if index % 2 else B))
        matches.append(make_match(f"o{index}b", event, C, A, C if index == 2 else A))
        matches.append(make_match(f"o{index}c", event, B, D, D))
    statistics = [
        make_stats(match, player, utc(event.end_date + timedelta(days=2)))
        for event in events
        for match in matches
        if match.event_id == event.event_id
        for player in (match.player1_id, match.player2_id)
    ]
    return events, matches, statistics


def test_store_does_not_depend_on_delivery_order_or_batches():
    events, matches, statistics = _season()
    at = utc(date(2021, 6, 7))
    one = _store()
    one.add_matches(matches)
    one.add_statistics(statistics)
    other = _store()
    reordered = list(reversed(matches))
    for index in range(0, len(reordered), 2):
        other.add_matches(reordered[index : index + 2])
    other.add_statistics(list(reversed(statistics)))
    other.add_matches(matches[:3])  # a repeated delivery counts once
    for player in (A, B, C, D):
        assert one.player_features(player, at, Surface.HARD, None) == other.player_features(
            player, at, Surface.HARD, None
        )
    for match in matches:
        assert one.elo.pre_match_expectation(match.match_id) == other.elo.pre_match_expectation(
            match.match_id
        )


def test_pre_match_expectations_use_pre_group_ratings():
    event = make_event("group", date(2021, 1, 4))
    first = make_match("g1", event, A, B, A)
    second = make_match("g2", event, A, C, C)
    state = EloState(EloConfig(), 32.0, None, surface_aware=False)
    state.apply([second, first])
    # Both matches are on one date: each expectation comes from the 1500 priors.
    assert state.pre_match_expectation(first.match_id) == 0.5
    assert state.pre_match_expectation(second.match_id) == 0.5
    walkover = make_match("w", event, B, D, B, status=MatchStatus.WALKOVER)
    state.apply([walkover])
    assert state.pre_match_expectation(walkover.match_id) is None


def test_store_refuses_cutoffs_not_after_its_records():
    events, matches, statistics = _season()
    store = _store()
    store.add_matches(matches)
    latest = max(match.provenance.available_at for match in matches)
    assert store.horizon == latest
    with pytest.raises(ValueError):
        store.player_features(A, latest, Surface.HARD, None)
    store.player_features(A, latest + timedelta(microseconds=1), Surface.HARD, None)
    store.add_statistics(statistics)
    with pytest.raises(ValueError):
        store.player_features(A, latest + timedelta(microseconds=1), Surface.HARD, None)


def test_a_refused_statistics_batch_changes_nothing():
    events, matches, statistics = _season()
    store = _store()
    store.add_matches(matches)
    store.add_statistics(statistics[:2])
    horizon = store.horizon
    fresh = replace(statistics[2], provenance=provenance(utc(date(2021, 12, 1))))
    with pytest.raises(ValueError):
        store.add_statistics([fresh, replace(statistics[0], aces=1)])
    assert store.horizon == horizon
    store.player_features(A, horizon + timedelta(microseconds=1), Surface.HARD, None)
    store.add_statistics([fresh])  # the corrected batch can be retried
    assert store.horizon == fresh.provenance.available_at


def test_conflicting_copies_are_refused():
    events, matches, statistics = _season()
    store = _store()
    store.add_matches(matches)
    store.add_statistics(statistics)
    with pytest.raises(ValueError):
        store.add_matches([flipped(matches[0])])
    with pytest.raises(ValueError):
        store.add_statistics([replace(statistics[0], aces=1)])


# --- missingness, ranges and encodings -------------------------------------------------


def _fitted_season():
    events, matches, statistics = _season()
    later = make_event("later", date(2021, 6, 7), level="other_level")
    fitted = fit_features(window(events, matches, utc(later.start_date), statistics))
    return fitted, later


def test_new_players_are_missing_not_invented():
    fitted, later = _fitted_season()
    newcomer = PlayerId("synthetic:new")
    features = fitted.features(context(later, A, newcomer))
    player = features.player2
    assert all(value is None for value in player.values.values())
    assert player.serve == (0, 0) and player.returns == (0, 0)
    preprocessor = fitted.preprocessor
    imputed = preprocessor.imputed(player)
    assert all(imputed[name] == (preprocessor.fills[name], 1) for name in PLAYER_FEATURES)
    vector = preprocessor.transform(features)
    assert all(math.isfinite(value) for value in vector)
    names = preprocessor.names
    known = preprocessor.imputed(features.player1)
    assert all(
        vector[names.index(f"missing_diff:{name}")] == known[name][1] - 1.0
        for name in PLAYER_FEATURES
    )
    coverage = preprocessor.coverage(features)
    assert set(coverage.missing) == set(COVERAGE_GROUPS.values()) | set(UNAVAILABLE_FEATURES)
    assert coverage.observed == ()


def test_unmeasured_counts_are_never_read_as_zero():
    events, matches, _ = _season()
    available = utc(date(2021, 3, 1))
    statistics = [
        make_stats(matches[0], A, available, second_serve_points_won=None),
        make_stats(matches[1], A, available, return_points=None, return_points_won=None),
        make_stats(matches[3], A, available, service_points=0, first_serves_in=0,
                   first_serve_points_won=0, second_serve_points_won=0),
    ]
    store = _store()
    store.add_matches(matches)
    store.add_statistics(statistics)
    features = store.player_features(A, utc(date(2021, 6, 1)), Surface.HARD, None)
    # Serve counts only from the record that measured both serve totals and
    # its denominator; return counts only where both return counts exist.
    assert features.serve == (50, 80)
    assert features.returns == (56, 140)
    # Each share's lineage counts only the records that measured it.
    assert features.sources["serve_points_won"].records == 1
    assert features.sources["return_points_won"].records == 2


def test_serve_wins_beyond_the_service_points_are_ignored():
    events, matches, _ = _season()
    available = utc(date(2021, 3, 1))
    store = _store()
    store.add_matches(matches)
    store.add_statistics(
        [
            make_stats(matches[0], A, available, first_serves_in=None,
                       first_serve_points_won=60, second_serve_points_won=30),
            make_stats(matches[1], A, available, first_serves_in=None,
                       first_serve_points_won=40, second_serve_points_won=10),
        ]
    )
    features = store.player_features(A, utc(date(2021, 6, 1)), Surface.HARD, None)
    assert features.serve == (50, 80)
    window_stats = [
        make_stats(matches[0], A, available, first_serves_in=None,
                   first_serve_points_won=60, second_serve_points_won=30),
    ]
    preprocessor = FeaturePreprocessor.fit([], window_stats, FeatureConfig())
    assert preprocessor.serve_prior is None and preprocessor.return_prior == 28 / 70


def test_serve_and_return_use_separate_match_limits():
    events, matches, _ = _season()
    store = FeatureStore(FeatureConfig(statistics_matches=1), _store().parameters)
    store.add_matches(matches)
    early, late = utc(date(2021, 3, 1)), utc(date(2021, 3, 2))
    # A's newest match measured only the return; an older one only the serve.
    newest = max(
        (match for match in matches if A in (match.player1_id, match.player2_id)),
        key=lambda match: (match.occurred_at, match.match_id),
    )
    older = matches[0]
    store.add_statistics(
        [
            make_stats(newest, A, late, service_points=None, first_serves_in=None,
                       first_serve_points_won=None, second_serve_points_won=None),
            make_stats(older, A, early, return_points=None, return_points_won=None),
        ]
    )
    features = store.player_features(A, utc(date(2021, 6, 1)), Surface.HARD, None)
    assert features.serve == (50, 80) and features.returns == (28, 70)
    assert features.sources["serve_points_won"].latest_available == early
    assert features.sources["return_points_won"].latest_available == late


def test_feature_values_stay_in_range(recorded):
    factory, _ = recorded
    config = FeatureConfig()
    for name, log in factory.logs.items():
        preprocessor = factory.probes[name].features.preprocessor
        assert 0 < preprocessor.serve_prior < 1 and 0 < preprocessor.return_prior < 1
        for entry in log["targets"].values():
            assert all(math.isfinite(value) for value in entry["vector"])
            for player in (entry["features"].player1, entry["features"].player2):
                values = preprocessor.player_values(player)
                for share, counts, prior in (
                    ("serve_points_won", player.serve, preprocessor.serve_prior),
                    ("return_points_won", player.returns, preprocessor.return_prior),
                ):
                    if counts[1]:
                        raw = counts[0] / counts[1]
                        assert min(raw, prior) - 1e-12 <= values[share] <= max(raw, prior) + 1e-12
                    else:
                        assert values[share] is None
                for key in ("form", "surface_form"):
                    assert values[key] is None or -1 < values[key] < 1
                if values["log_rest_days"] is not None:
                    assert 0 <= values["log_rest_days"] <= math.log1p(config.rest_cap_days)
                    assert values["recent_matches"] >= 0
                if values["log_rank"] is not None:
                    assert values["log_rank"] >= 0


def test_sparse_players_shrink_towards_the_prior():
    events, matches, statistics = _season()
    store = _store()
    store.add_matches(matches)
    store.add_statistics(statistics)
    at = utc(date(2021, 6, 1))
    sparse = store.player_features(D, at, Surface.HARD, None)
    busy = store.player_features(A, at, Surface.HARD, None)
    config = FeatureConfig()
    # D played 4 matches, A 8: the same residual counts for less with fewer matches.
    assert abs(sparse.values["form"]) < 4 / (4 + config.form_prior)
    assert sparse.sources["form"].records == 4 and busy.sources["form"].records == 8
    preprocessor = FeaturePreprocessor(
        serve_prior=0.5, return_prior=0.4, serve_prior_points=300.0, fills={}, scales={}, levels=()
    )
    shrunk = preprocessor.player_values(sparse)["serve_points_won"]
    raw = sparse.serve[0] / sparse.serve[1]
    assert 0.5 < shrunk < raw


def test_surfaces_and_levels_are_one_hot():
    fitted, later = _fitted_season()
    preprocessor = fitted.preprocessor
    names = preprocessor.context_names
    assert [name for name in names if name.startswith("surface:")] == [
        f"surface:{surface.value}" for surface in Surface
    ]
    for surface in Surface:
        event = replace(later, surface=surface)
        block = preprocessor.context(fitted.features(context(event, A, B)))
        one_hot = [value for name, value in zip(names, block) if name.startswith("surface:")]
        assert sorted(one_hot) == [0.0] * (len(Surface) - 1) + [1.0]
        assert block[names.index(f"surface:{surface.value}")] == 1.0
    assert preprocessor.levels == ("fixture",)
    unseen = preprocessor.context(fitted.features(context(later, A, B)))
    assert unseen[names.index("unseen_level")] == 1.0 and unseen[names.index("level:fixture")] == 0.0


def test_a_training_level_named_other_keeps_column_names_unique():
    events = [
        make_event(f"l{index}", date(2021, 1, 4) + timedelta(weeks=index), level="other")
        for index in range(2)
    ]
    matches = [make_match(f"l{index}", event, A, B, A) for index, event in enumerate(events)]
    fitted = fit_features(window(events, matches, utc(date(2021, 6, 1))))
    names = fitted.preprocessor.context_names
    assert len(names) == len(set(names)) and "level:other" in names
    later = make_event("unseen", date(2021, 6, 7), level="masters")
    block = fitted.preprocessor.context(fitted.features(context(later, A, B)))
    assert block[names.index("unseen_level")] == 1.0 and block[names.index("level:other")] == 0.0


def test_training_events_published_after_their_start_give_no_rows():
    early = make_event("pub-early", date(2021, 1, 4))
    corrected = replace(
        make_event("pub-late", date(2021, 2, 1)),
        provenance=provenance(utc(date(2021, 2, 3))),
    )
    later = make_event("pub-next", date(2021, 3, 1))
    first = make_match("p1", early, A, B, A)
    second = make_match("p2", corrected, A, C, A)
    third = make_match("p3", later, A, D, A)
    fitted = fit_features(
        window((early, corrected, later), (first, second, third), utc(date(2021, 6, 1)))
    )
    rows = {row.match_id: row for row in fitted.training_rows}
    assert second.match_id not in rows and {first.match_id, third.match_id} <= rows.keys()
    # Its result is still history for later rows.
    assert rows[third.match_id].features.player1.sources["form"].records == 2


def test_statistics_of_unplayed_matches_never_reach_the_priors():
    events, matches, statistics = _season()
    extra = make_event("wd", date(2021, 5, 3))
    withdrawn = replace(
        make_match("wd", extra, A, B, A),
        status=MatchStatus.WITHDRAWN,
        winner_id=None,
        score=None,
        withdrawn_player_id=B,
    )
    odd = make_stats(withdrawn, A, utc(date(2021, 5, 20)), first_serve_points_won=5,
                     second_serve_points_won=1, return_points_won=1)
    cutoff = utc(date(2021, 6, 7))
    plain = fit_features(window(events, matches, cutoff, statistics))
    with_withdrawal = fit_features(
        window([*events, extra], [*matches, withdrawn], cutoff, [*statistics, odd])
    )
    assert plain.preprocessor.serve_prior == with_withdrawal.preprocessor.serve_prior
    assert plain.preprocessor.return_prior == with_withdrawal.preprocessor.return_prior


def test_walkovers_and_unknown_surfaces_never_count_as_play():
    events, matches, _ = _season()
    extra = make_event("wo", date(2021, 5, 3))
    walkover = make_match("wo", extra, A, B, A, status=MatchStatus.WALKOVER)
    store = _store()
    store.add_matches([*matches, walkover])
    at = utc(date(2021, 6, 1))
    with_walkover = store.player_features(A, at, Surface.HARD, None)
    clean = _store()
    clean.add_matches(matches)
    assert with_walkover == clean.player_features(A, at, Surface.HARD, None)
    unknown = store.player_features(A, at, Surface.UNKNOWN, None)
    assert unknown.values["surface_elo_delta"] is None and unknown.values["surface_form"] is None


def test_rankings_come_from_the_context_only():
    fitted, later = _fitted_season()
    ranking = RankingSnapshot(
        player_id=A,
        tour=Tour.ATP,
        ranking_date=later.start_date - timedelta(days=1),
        rank=8,
        points=None,
        provenance=provenance(utc(later.start_date - timedelta(days=1))),
    )
    features = fitted.features(context(later, A, B, rankings=[ranking]))
    assert features.player1.values["log_rank"] == math.log(8)
    assert features.player2.values["log_rank"] is None
    source = features.player1.sources["log_rank"]
    assert source.kind == "ranking_snapshot" and source.latest_available < features.cutoff


# --- guards -------------------------------------------------------------------------------


def test_observe_refuses_unpublished_or_unplayed_records():
    fitted, later = _fitted_season()
    cutoff = utc(later.start_date)
    match = make_match("future", later, A, B, A)
    with pytest.raises(ValueError):
        fitted.observe([match], cutoff)
    published_early = replace(match, provenance=provenance(cutoff - timedelta(days=1)))
    with pytest.raises(ValueError):
        fitted.observe([published_early], cutoff)
    stats = make_stats(match, A, cutoff)
    with pytest.raises(ValueError):
        fitted.observe_statistics([stats], cutoff)
    with pytest.raises(ValueError):
        fitted.observe([], cutoff - timedelta(days=365))
    with pytest.raises(ValueError):
        fitted.observe_statistics([], cutoff - timedelta(days=365))


def test_features_refuse_a_context_whose_target_is_already_known():
    fitted, later = _fitted_season()
    cutoff = utc(later.start_date)
    played = replace(
        make_match("known", later, A, B, A, played=later.start_date - timedelta(days=3)),
        provenance=provenance(cutoff - timedelta(days=1)),
    )
    fitted.observe([played], cutoff)
    request = replace(context(later, A, B), target_match_id=played.match_id)
    with pytest.raises(PredictionUnavailable, match="target_result_already_known"):
        fitted.features(request)
    fitted.features(replace(request, target_match_id=MatchId("synthetic:unknown")))


def test_features_refuse_contexts_before_the_feature_state():
    fitted, later = _fitted_season()
    fitted.observe([], utc(later.start_date))
    with pytest.raises(PredictionUnavailable):
        fitted.features(context(later, A, B, cutoff=utc(later.start_date) - timedelta(days=1)))


def test_match_features_swap_round_trip():
    fitted, later = _fitted_season()
    features = fitted.features(context(later, A, B))
    assert isinstance(features, MatchFeatures)
    assert features.swapped().swapped() == features
    assert features.lineage_digest == fitted.features(context(later, A, B)).lineage_digest


def test_synthetic_statistics_leave_other_records_unchanged():
    plain = synthetic_dataset(first_season=2020, events_per_season=2)
    with_stats = synthetic_dataset(first_season=2020, events_per_season=2, statistics=True)
    assert replace(with_stats, statistics=()).digest == plain.digest
    played = [match for match in with_stats.matches if match.status is MatchStatus.COMPLETED]
    assert len(with_stats.statistics) == 2 * len(played)
