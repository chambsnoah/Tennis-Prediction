"""Overall and surface-aware Elo baselines on invented data only.

Every player, event and result is built here or by the seeded synthetic
generator; no historical dataset is read.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
import math
from pathlib import Path
import random

import pytest

from tennis_api.evaluation import (
    BASELINE_NAMES,
    EloConfig,
    EloFactory,
    EvaluationConfig,
    Fold,
    Partition,
    PredictionUnavailable,
    TrainingWindow,
    baseline_slots,
    evaluate_baselines,
    evaluate_development,
)
from tennis_api.evaluation.elo import (
    EloProvider,
    EloState,
    _fit_slope,
    rating_groups,
    result_release,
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
    PredictionContext,
    Provenance,
    Surface,
    Tour,
)
from tennis_api.source_policy import load_policy

POLICY_PATH = Path(__file__).resolve().parents[1] / "docs" / "data" / "historical_source_policy.json"
RUN_AT = datetime(2026, 11, 28, tzinfo=timezone.utc)
FAST = EvaluationConfig(bootstrap_replicates=0)
CONFIG = EloConfig()
A, B, C, D = (PlayerId(f"synthetic:{name}") for name in "abcd")
FOLD = Fold("validation-2023", Partition.VALIDATION, (2000, 2022), 2023)


@pytest.fixture(scope="module")
def policy():
    return load_policy(POLICY_PATH)


@pytest.fixture(scope="module")
def dataset():
    return synthetic_dataset(first_season=2014, events_per_season=4)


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


def make_event(name, start, surface=Surface.HARD, best_of=3):
    return Event(
        event_id=EventId(f"synthetic:{name}"),
        name=name,
        tour=Tour.ATP,
        start_date=start,
        end_date=start + timedelta(days=6),
        surface=surface,
        best_of=best_of,
        round_count=3,
        level="fixture",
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


def context(event, p1, p2, cutoff=None):
    return PredictionContext(
        event=event,
        player1_id=p1,
        player2_id=p2,
        round_number=1,
        cutoff=cutoff or utc(event.start_date),
    )


def window(events, matches, cutoff):
    return TrainingWindow(
        fold=FOLD,
        cutoff=cutoff,
        seed=1,
        events=tuple(events),
        matches=tuple(matches),
        rankings=(),
        statistics=(),
    )


def flipped(match):
    """The same match with the other player winning (score mirrored)."""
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


def ratings(state, players, at, surface=None):
    return {player: state.rating(player, surface, at) for player in players}


# --- rating engine -----------------------------------------------------------


def test_same_date_group_updates_from_pre_group_ratings():
    event = make_event("e", date(2020, 3, 1))
    day = date(2020, 3, 2)
    first = make_match("m1", event, A, B, A, played=day)
    second = make_match("m2", event, C, A, A, played=day)
    grouped = EloState(CONFIG, 32.0, None, False)
    grouped.apply([first, second])
    at = utc(date(2020, 3, 10))
    # Newcomers have K_eff = 2K and expectation 0.5, so each result moves K.
    assert grouped.rating(A, None, at).overall == pytest.approx(1500 + 64)
    assert grouped.rating(B, None, at).overall == pytest.approx(1500 - 32)
    assert grouped.rating(C, None, at).overall == pytest.approx(1500 - 32)
    assert grouped.rating(A, None, at).matches == 2
    # Played on different days, the second result sees the first one.
    sequential = EloState(CONFIG, 32.0, None, False)
    sequential.apply([first, replace(second, occurred_at=day + timedelta(days=1))])
    assert sequential.rating(A, None, at).overall < grouped.rating(A, None, at).overall


def test_grouping_rules_for_timestamps_and_dates():
    event = make_event("e", date(2020, 3, 1))
    day = date(2020, 3, 2)
    noon = datetime.combine(day, time(12), tzinfo=timezone.utc)
    evening = noon + timedelta(hours=6)
    same = [
        make_match("t1", event, A, B, A, played=noon),
        make_match("t2", event, C, D, C, played=noon),
    ]
    later = make_match("t3", event, A, C, A, played=evening)
    assert [len(group) for _, group in rating_groups([*same, later])] == [2, 1]
    # A date-only match on the same date makes the whole date one group.
    dated = make_match("t4", event, B, D, B, played=day)
    assert [len(group) for _, group in rating_groups([*same, later, dated])] == [4]
    # Unrated statuses never enter a group.
    walkover = make_match("t5", event, A, D, A, played=day, status=MatchStatus.WALKOVER)
    assert rating_groups([walkover]) == []


def test_ratings_do_not_depend_on_match_order(dataset):
    matches = [match for match in dataset.matches if match.occurred_at is not None]
    players = {player for match in matches for player in (match.player1_id, match.player2_id)}
    at = utc(date(2027, 1, 1))
    reference = EloState(CONFIG, 32.0, 365.0, True)
    reference.apply(matches)
    shuffled = list(matches)
    random.Random(5).shuffle(shuffled)
    other = EloState(CONFIG, 32.0, 365.0, True)
    other.apply(shuffled)
    for surface in (None, Surface.CLAY, Surface.GRASS):
        assert ratings(reference, players, at, surface) == ratings(other, players, at, surface)


def test_whole_events_on_one_date_are_order_independent():
    """Sackmann-style rows carry only the event date: every round is one group."""
    event = make_event("e", date(2020, 3, 1))
    day = event.start_date
    rows = [
        make_match("r1a", event, A, B, A, played=day),
        make_match("r1b", event, C, D, C, played=day),
        make_match("r2", event, A, C, A, played=day),
    ]
    states = []
    for order in (rows, rows[::-1], [rows[2], rows[0], rows[1]]):
        state = EloState(CONFIG, 24.0, None, True)
        state.apply(order)
        states.append(ratings(state, (A, B, C, D), utc(date(2020, 4, 1)), Surface.HARD))
    assert states[0] == states[1] == states[2]


def test_ratings_are_keyed_by_canonical_ids_not_names():
    smith_a, smith_b = PlayerId("synthetic:smith-0001"), PlayerId("synthetic:smith-0002")
    event = make_event("e", date(2020, 3, 1))
    state = EloState(CONFIG, 32.0, None, False)
    state.apply([make_match("m", event, smith_a, A, smith_a)])
    at = utc(date(2020, 4, 1))
    assert state.rating(smith_a, None, at).overall > 1500
    assert state.rating(smith_b, None, at).overall == 1500
    assert state.rating(smith_b, None, at).matches == 0


def test_surface_tracks_use_the_played_surface():
    clay = make_event("clay", date(2020, 4, 1), Surface.CLAY)
    unknown = make_event("unknown", date(2020, 5, 1), Surface.UNKNOWN)
    state = EloState(CONFIG, 32.0, None, True)
    state.apply([make_match("c", clay, A, B, A), make_match("u", unknown, A, C, A)])
    at = utc(date(2020, 6, 1))
    on_clay = state.rating(A, Surface.CLAY, at)
    on_grass = state.rating(A, Surface.GRASS, at)
    assert on_clay.surface_matches == 1 and on_clay.matches == 2
    assert on_grass.surface_matches == 0 and on_grass.surface == on_grass.overall
    assert state.rating(A, Surface.UNKNOWN, at).surface is None


def test_walkovers_never_move_ratings():
    event = make_event("e", date(2020, 3, 1))
    state = EloState(CONFIG, 32.0, None, False)
    assert state.apply([make_match("w", event, A, B, A, status=MatchStatus.WALKOVER)]) == 0
    assert state.rating(A, None, utc(date(2020, 4, 1))).matches == 0


def test_inactivity_decays_towards_the_prior():
    event = make_event("e", date(2020, 3, 1))
    state = EloState(CONFIG, 32.0, 365.0, False)
    played = date(2020, 3, 2)
    state.apply([make_match("m", event, A, B, A, played=played)])
    instant = datetime.combine(played, time.max, tzinfo=timezone.utc)
    fresh = state.rating(A, None, instant).overall
    later = state.rating(A, None, instant + timedelta(days=365)).overall
    assert later - 1500 == pytest.approx((fresh - 1500) / 2)


def test_a_uniform_prior_changes_no_prediction_but_a_debut_offset_does(dataset):
    matches = [match for match in dataset.matches if match.occurred_at is not None][:600]
    players = sorted({p for match in matches for p in (match.player1_id, match.player2_id)})
    at = utc(date(2027, 1, 1))

    def gaps(config):
        state = EloState(config, 32.0, 365.0, False)
        state.apply(matches)
        values = [state.rating(player, None, at).overall for player in players]
        return [value - values[0] for value in values]

    default = gaps(CONFIG)
    assert gaps(replace(CONFIG, prior_rating=1300.0)) == pytest.approx(default, abs=1e-9)
    assert gaps(replace(CONFIG, newcomer_offset=-200.0)) != pytest.approx(default, abs=1e-9)


def test_only_players_debuting_after_the_first_year_take_the_offset():
    first = make_event("first", date(2020, 3, 1))
    soon = make_event("soon", date(2020, 9, 1))
    later = make_event("later", date(2021, 6, 1))
    config = replace(CONFIG, newcomer_offset=-200.0)
    state = EloState(config, 32.0, None, False)
    state.apply([make_match("m1", first, A, B, A)])
    # A newcomer inside the first year starts at the prior; one after it, offset.
    assert state.rating(C, None, utc(soon.start_date)).overall == 1500.0
    assert state.rating(C, None, utc(later.start_date)).overall == 1300.0
    state.apply([make_match("m2", soon, C, A, A), make_match("m3", later, D, A, A)])
    probe = EloState(CONFIG, 32.0, None, False)
    probe.apply([make_match("m1", first, A, B, A), make_match("m2", soon, C, A, A)])
    at = utc(date(2022, 1, 1))
    assert state.rating(C, None, at).overall == probe.rating(C, None, at).overall
    assert state.rating(D, None, at).overall < 1300.0
    # A late, earlier result moves the first rated day and replays from it.
    early = make_event("early", date(2019, 1, 1))
    state.apply([make_match("m0", early, B, A, B)])
    replay = EloState(config, 32.0, None, False)
    replay.apply([make_match(f"m{n}", e, *pair) for n, e, pair in (
        (0, early, (B, A, B)), (1, first, (A, B, A)), (2, soon, (C, A, A)),
        (3, later, (D, A, A)),
    )])
    assert ratings(state, (A, B, C, D), at) == ratings(replay, (A, B, C, D), at)
    assert state.rating(C, None, at).overall != probe.rating(C, None, at).overall


def test_an_extreme_newcomer_offset_cannot_overflow():
    first = make_event("first", date(2020, 3, 1))
    later = make_event("later", date(2021, 6, 1))
    for offset in (-200000.0, 200000.0):
        state = EloState(replace(CONFIG, newcomer_offset=offset), 32.0, None, False)
        state.apply([make_match("m1", first, A, B, A)])
        state.apply([make_match("m2", later, C, A, C), make_match("m3", later, D, B, B)])
        at = utc(date(2022, 1, 1))
        for player in (A, B, C, D):
            assert math.isfinite(state.rating(player, None, at).overall)
        for match_id in ("synthetic:m2", "synthetic:m3"):
            expected = state.pre_match_expectation(MatchId(match_id))
            assert expected is not None and 0.0 <= expected <= 1.0


def test_the_default_offset_keeps_every_earlier_digest():
    assert "newcomer_offset" not in CONFIG.to_dict()
    assert "newcomer_after_days" not in CONFIG.to_dict()
    digests = {
        EloFactory(config=config).config_digest
        for config in (
            CONFIG,
            replace(CONFIG, newcomer_after_days=30.0),
            replace(CONFIG, newcomer_offset=-100.0),
            replace(CONFIG, newcomer_offset=-100.0, newcomer_after_days=30.0),
        )
    }
    # Every non-default setting is bound, even one without effect at offset 0.
    assert len(digests) == 4
    assert replace(CONFIG, newcomer_offset=-100.0).to_dict()["newcomer_offset"] == -100.0


def test_repeated_delivery_counts_once():
    event = make_event("e", date(2020, 3, 1))
    match = make_match("m", event, A, B, A)
    state = EloState(CONFIG, 32.0, None, False)
    assert state.apply([match]) == 1
    assert state.apply([match]) == 0
    assert state.rating(A, None, utc(date(2020, 4, 1))).matches == 1


def test_duplicates_in_one_batch_count_once_and_conflicts_are_refused():
    event = make_event("e", date(2020, 3, 1))
    match = make_match("m", event, A, B, A)
    state = EloState(CONFIG, 32.0, None, False)
    assert state.apply([match, match]) == 1
    assert state.rating(A, None, utc(date(2020, 4, 1))).matches == 1
    with pytest.raises(ValueError, match="conflicting copies"):
        state.apply([flipped(match)])
    with pytest.raises(ValueError, match="conflicting copies"):
        EloState(CONFIG, 32.0, None, False).apply([match, flipped(match)])


def test_ratings_do_not_depend_on_delivery_order_or_batches(dataset):
    matches = [match for match in dataset.matches if match.occurred_at is not None][:400]
    players = {player for match in matches for player in (match.player1_id, match.player2_id)}
    at = utc(date(2027, 1, 1))
    reference = EloState(CONFIG, 32.0, 365.0, True)
    reference.apply(matches)
    expected = [ratings(reference, players, at, surface) for surface in (None, Surface.CLAY)]
    shuffled = list(matches)
    random.Random(2).shuffle(shuffled)
    for size in (1, 7, 60):
        state = EloState(CONFIG, 32.0, 365.0, True)
        for start in range(0, len(shuffled), size):
            state.apply(shuffled[start:start + size])
        assert [ratings(state, players, at, surface) for surface in (None, Surface.CLAY)] == expected


def test_same_instant_results_in_separate_calls_form_one_group():
    event = make_event("e", date(2020, 3, 1))
    noon = datetime.combine(date(2020, 3, 2), time(12), tzinfo=timezone.utc)
    first = make_match("m1", event, A, B, A, played=noon)
    second = make_match("m2", event, C, A, A, played=noon)
    together = EloState(CONFIG, 32.0, None, False)
    together.apply([first, second])
    apart = EloState(CONFIG, 32.0, None, False)
    apart.apply([first])
    apart.apply([second])
    at = utc(date(2020, 4, 1))
    assert ratings(apart, (A, B, C), at) == ratings(together, (A, B, C), at)


def test_slope_fit_converges_on_balanced_outcomes():
    rows = [(math.log(10), outcome) for outcome in (0, 1) * 50]
    assert _fit_slope(rows, 50) == pytest.approx(0, abs=1e-6)
    separable = [(0.5, 1), (-0.5, 0), (1.0, 1), (0.2, 0)]
    slope = _fit_slope(separable, 50)
    assert math.isfinite(slope) and slope > 0


def test_tuning_rows_ignore_results_published_after_the_event_start():
    early = make_event("early", date(2020, 1, 6))
    target = make_event("target", date(2020, 2, 1))
    on_time = make_match("on-time", early, A, C, A)
    late = replace(make_match("late", early, A, B, A), provenance=provenance(utc(date(2020, 2, 20))))
    assert result_release(late, early) > utc(target.start_date) >= result_release(on_time, early)
    scored = make_match("scored", target, A, B, A)
    factory = EloFactory()

    def tuning_row(late_result):
        rated = [on_time, late_result, scored]
        events = {early.event_id: early, target.event_id: target}
        release = {match.match_id: result_release(match, events[match.event_id]) for match in rated}
        order = sorted(rated, key=lambda match: (release[match.match_id], match.match_id))
        _, rows = factory._replay(order, release, [target], {target.event_id: [scored]}, 32.0, None)
        return rows

    assert tuning_row(late) == tuning_row(flipped(late))


def test_an_event_published_after_its_start_is_history_not_a_tuning_target():
    events = [make_event(f"e{n}", date(2020, 1, 6) + timedelta(days=30 * n)) for n in range(4)]
    # The last event's record (a draw size counted from its results, #99) is
    # available only with its results, the day after it ends.
    late = replace(events[-1], provenance=provenance(utc(events[-1].end_date + timedelta(days=1))))
    matches = [make_match(f"m{n}", event, A, B, A) for n, event in enumerate(events)]
    config = EloConfig(min_tuning_rows=1)
    cutoff = utc(date(2020, 9, 1))
    on_time = EloFactory(config=config).fit(window(events, matches, cutoff)).parameters
    published_late = EloFactory(config=config).fit(
        window([*events[:-1], late], matches, cutoff)
    ).parameters
    assert on_time.tuning_rows == 4
    assert published_late.tuning_rows == 3


@pytest.mark.parametrize(
    "changes",
    [
        {"k_grid": ()},
        {"k_grid": (16.0, 16.0)},
        {"k_grid": (0.0,)},
        {"half_life_grid": (-1.0,)},
        {"shrinkage_grid": (-1.0,)},
        {"sparse_matches": 0},
        {"update_scale": 0.0},
        {"format_min_z": -1.0},
        {"format_min_z": math.nan},
        {"newcomer_offset": math.inf},
        {"newcomer_after_days": 0.0},
    ],
)
def test_invalid_configuration_is_refused(changes):
    with pytest.raises(ValueError):
        EloConfig(**changes)


# --- fitted provider ---------------------------------------------------------


def _fitted(surface_aware=False, config=CONFIG):
    events = [make_event(f"e{n}", date(2020, 1, 6) + timedelta(days=30 * n), surface)
              for n, surface in enumerate((Surface.HARD, Surface.CLAY, Surface.GRASS) * 2)]
    matches = []
    for number, event in enumerate(events):
        matches.append(make_match(f"m{number}a", event, A, B, A))
        matches.append(make_match(f"m{number}b", event, C, A, C))
    cutoff = utc(date(2020, 9, 1))
    return EloFactory(surface_aware, config).fit(window(events, matches, cutoff)), cutoff


@pytest.mark.parametrize("surface_aware", [False, True])
@pytest.mark.parametrize("surface", [Surface.CLAY, Surface.UNKNOWN])
def test_predictions_are_swap_symmetric(surface_aware, surface):
    provider, cutoff = _fitted(surface_aware)
    event = make_event("target", cutoff.date(), surface)
    for pair in ((A, B), (A, C), (B, D)):
        forward = provider.predict(context(event, *pair))
        mirrored = provider.predict(context(event, *pair).swapped())
        assert forward.player1_win_probability + mirrored.player1_win_probability == pytest.approx(
            1, abs=1e-12
        )
        assert (forward.model_version, forward.coverage, forward.warnings) == (
            mirrored.model_version,
            mirrored.coverage,
            mirrored.warnings,
        )


def test_untuned_fallback_and_priors_are_reported():
    provider, cutoff = _fitted(True)
    assert "untuned_defaults" in provider.model_version
    event = make_event("target", cutoff.date(), Surface.CLAY)
    known = provider.predict(context(event, A, C))
    assert "untuned_defaults" in known.warnings
    assert "sparse_player_prior" in known.warnings
    assert known.coverage.observed == ("elo_history", "surface_history")
    newcomer = provider.predict(context(event, B, D))
    assert "new_player_prior" in newcomer.warnings
    assert newcomer.coverage.missing == ("elo_history", "surface_history")
    strangers = provider.predict(context(event, D, PlayerId("synthetic:e")))
    assert strangers.player1_win_probability == pytest.approx(0.5)


def test_observe_refuses_unpublished_or_unplayed_results():
    provider, cutoff = _fitted()
    event = make_event("late", cutoff.date() - timedelta(days=3))
    unpublished = make_match("late", event, A, B, B)
    with pytest.raises(ValueError, match="not published"):
        provider.observe([unpublished], cutoff)
    with pytest.raises(ValueError, match="backwards"):
        provider.observe([], cutoff - timedelta(days=1))
    later = cutoff + timedelta(days=30)
    provider.observe([unpublished], later)
    assert provider.as_of == later


def test_predict_refuses_contexts_before_the_rating_state():
    provider, cutoff = _fitted()
    provider.observe([], cutoff + timedelta(days=30))
    early = make_event("early", cutoff.date())
    with pytest.raises(PredictionUnavailable) as caught:
        provider.predict(context(early, A, B))
    assert caught.value.reason == "context_precedes_rating_state"


def test_predict_ignores_context_history():
    provider, cutoff = _fitted()
    event = make_event("target", cutoff.date())
    old = make_event("old", date(2020, 1, 6))
    history = (flipped(make_match("m0a", old, A, B, A)),)
    plain = provider.predict(context(event, A, B))
    loaded = provider.predict(replace(context(event, A, B), history=history))
    assert plain.player1_win_probability == loaded.player1_win_probability


# --- through the shared harness ---------------------------------------------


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


def _versions(report):
    return {
        (fold.fold.name, item.provider): item.model_versions
        for fold in report.folds
        for item in fold.providers
    }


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


def test_baseline_report_runs_all_three_through_the_harness(dataset, policy):
    report = evaluate_baselines(
        dataset, policy=policy, as_of=RUN_AT.date(), code_version="test", run_at=RUN_AT,
        config=FAST,
    )
    assert report.lineage["candidates"] == sorted(BASELINE_NAMES)
    for fold in report.folds:
        assert [item.provider for item in fold.providers] == list(BASELINE_NAMES)
        for item in fold.providers:
            assert item.coverage == 1.0 and item.predicted > 0
            assert item.overall.log_loss is not None and item.overall.log_loss < math.log(2)
        versions = {item.provider: item.model_versions for item in fold.providers}
        assert versions["elo"][0].startswith(f"elo_baseline/1:{fold.fold.name}:")
        assert versions["surface_elo"][0].startswith(f"surface_elo_baseline/1:{fold.fold.name}:")
        assert all(":tuned" in versions[name][0] for name in ("elo", "surface_elo"))
    assert baseline_slots().names() == ("elo", "ranking_baseline", "surface_elo")


def test_no_target_or_later_result_changes_a_prediction(dataset, policy):
    factories = (EloFactory(), EloFactory(surface_aware=True))
    reference = _run(dataset, policy, factories, eval_seasons=[2023])
    events = {event.event_id: event for event in dataset.events}
    targets = sorted(
        {event for event in dataset.events if event.start_date.year == 2023},
        key=lambda event: event.start_date,
    )
    pivot = targets[len(targets) // 2]
    perturbed = replace(
        dataset,
        matches=tuple(
            flipped(match) if events[match.event_id].start_date >= pivot.start_date else match
            for match in dataset.matches
        ),
    )
    changed = _run(perturbed, policy, factories, eval_seasons=[2023])
    assert _versions(changed) == _versions(reference)
    known_before = {
        match.match_id
        for match in dataset.matches
        if events[match.event_id].start_date <= pivot.start_date
    }
    for name in ("elo", "surface_elo"):
        before = _predictions(reference, name)["validation-2023"]
        after = _predictions(changed, name)["validation-2023"]
        unaffected = known_before & before.keys()
        assert unaffected and all(before[key] == after[key] for key in unaffected)
        # Later events do see the flipped earlier results.
        assert any(before[key] != after[key] for key in before.keys() - known_before)


def test_tuning_never_reads_the_holdout_or_shadow_seasons(dataset, policy):
    factories = (EloFactory(), EloFactory(surface_aware=True))
    reference = _run(dataset, policy, factories)
    later = replace(
        dataset,
        matches=tuple(
            flipped(match) if match.event_id.startswith(("synthetic:e2025", "synthetic:e2026"))
            else match
            for match in dataset.matches
        ),
    )
    changed = _run(later, policy, factories)
    assert [fold.to_dict() for fold in changed.folds] == [fold.to_dict() for fold in reference.folds]


def test_shuffled_records_give_identical_reports(dataset, policy):
    factories = (EloFactory(), EloFactory(surface_aware=True))
    shuffled = list(dataset.matches)
    random.Random(11).shuffle(shuffled)
    reference = _run(dataset, policy, factories, eval_seasons=[2024])
    other = _run(replace(dataset, matches=tuple(shuffled)), policy, factories, eval_seasons=[2024])
    assert [fold.to_dict() for fold in other.folds] == [fold.to_dict() for fold in reference.folds]


def test_date_only_results_run_conservatively(dataset, policy):
    """Every result dated at its event's start, as in date-only sources."""
    events = {event.event_id: event for event in dataset.events}
    dated = replace(
        dataset,
        matches=tuple(
            replace(match, occurred_at=events[match.event_id].start_date)
            for match in dataset.matches
        ),
    )
    shuffled = list(dated.matches)
    random.Random(3).shuffle(shuffled)
    factories = (EloFactory(surface_aware=True),)
    first = _run(dated, policy, factories, eval_seasons=[2023])
    second = _run(replace(dated, matches=tuple(shuffled)), policy, factories, eval_seasons=[2023])
    assert [fold.to_dict() for fold in first.folds] == [fold.to_dict() for fold in second.folds]
    assert first.folds[0].providers[0].coverage == 1.0


def test_surface_model_picks_up_surface_effects(policy):
    skewed = synthetic_dataset(first_season=2012, surface_spread=0.8)
    report = _run(skewed, policy, (EloFactory(), EloFactory(surface_aware=True)))
    losses = {"elo": 0.0, "surface_elo": 0.0}
    for fold in report.folds:
        for item in fold.providers:
            losses[item.provider] += item.overall.log_loss
            if item.provider == "surface_elo":
                assert ":shrinkage=inf:" not in item.model_versions[0]
    assert losses["surface_elo"] < losses["elo"]


def test_surface_model_shrinks_fully_without_surface_effects(dataset, policy):
    report = _run(dataset, policy, (EloFactory(surface_aware=True),), eval_seasons=[2023])
    assert ":shrinkage=inf:" in report.folds[0].providers[0].model_versions[0]


def test_format_effect_is_kept_only_when_validated(policy):
    sharp = synthetic_dataset(
        first_season=2014, players=64, draw_rounds=5, events_per_season=8,
        best_of_5_sharpness=2.5,
    )
    kept = _run(sharp, policy, (EloFactory(),), eval_seasons=[2023])
    version = kept.folds[0].providers[0].model_versions[0]
    assert ":format=kept:" in version
    slopes = dict(part.split("=") for part in version.split(":") if part.startswith("slope_"))
    assert float(slopes["slope_bo5"]) > float(slopes["slope_bo3"])
    plain = _run(synthetic_dataset(first_season=2014), policy, (EloFactory(),), eval_seasons=[2023])
    assert ":format=dropped_not_validated:" in plain.folds[0].providers[0].model_versions[0]
    few = _run(
        synthetic_dataset(first_season=2014),
        policy,
        (EloFactory(config=EloConfig(min_format_rows=10_000)),),
        eval_seasons=[2023],
    )
    assert ":format=dropped_insufficient_rows:" in few.folds[0].providers[0].model_versions[0]


def test_every_elo_setting_is_bound_into_lineage(dataset, policy):
    def lineage(elo_config):
        return evaluate_baselines(
            dataset, policy=policy, as_of=RUN_AT.date(), code_version="test", run_at=RUN_AT,
            config=FAST, eval_seasons=[2023], elo_config=elo_config,
        ).lineage

    default = lineage(EloConfig())
    assert set(default["candidate_configs"]) == set(BASELINE_NAMES)
    sparse = lineage(EloConfig(sparse_matches=1))
    assert sparse["config_digest"] == default["config_digest"]
    for name in ("elo", "surface_elo"):
        assert sparse["candidate_configs"][name] != default["candidate_configs"][name]
    assert sparse["candidate_configs"]["ranking_baseline"] == default["candidate_configs"][
        "ranking_baseline"
    ]


def test_provider_is_an_elo_provider_with_documented_state(dataset, policy):
    report = _run(dataset, policy, (EloFactory(),), eval_seasons=[2023])
    warnings = report.folds[0].providers[0].warnings
    assert warnings.get("uncalibrated_elo_baseline") == report.folds[0].providers[0].predicted
    assert isinstance(EloFactory().fit(window((), (), utc(date(2023, 1, 1)))), EloProvider)
