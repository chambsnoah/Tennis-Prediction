"""Chronological evaluation harness on invented data only.

No historical dataset is read: every player, event, ranking and result is
built here or by the seeded synthetic generator.
"""

from __future__ import annotations

import copy
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
import json
import math
import os
from pathlib import Path

import pytest

from tennis_api.evaluation import (
    DataGateBlocked,
    DatasetOrigin,
    EvaluationConfig,
    EvaluationDataset,
    EvaluationLedger,
    EvaluationThresholds,
    HoldoutRefused,
    Partition,
    PredictionUnavailable,
    ProviderContractError,
    ProviderSlots,
    RankingBaselineFactory,
    Registration,
    SeasonSplits,
    candidate_configs,
    development_folds,
    evaluate_development,
    evaluate_holdout,
    holdout_fold,
    holdout_key,
)
from tennis_api.evaluation.__main__ import main as smoke_main
from tennis_api.evaluation.data import prepare
from tennis_api.evaluation.harness import check_thresholds
from tennis_api.evaluation.metrics import brier_score, log_loss, reliability, summarize
from tennis_api.evaluation.registry import LedgerCorrupted
from tennis_api.evaluation.synthetic import SOURCE, synthetic_dataset
from tennis_api.models.canonical import (
    Coverage,
    Event,
    EventId,
    Match,
    MatchId,
    MatchProbability,
    MatchScore,
    MatchStatus,
    PlayerId,
    PlayerMatchStats,
    Provenance,
    RankingSnapshot,
    Surface,
    Tour,
)
from tennis_api.source_policy import load_policy

POLICY_PATH = Path(__file__).resolve().parents[1] / "docs" / "data" / "historical_source_policy.json"
RUN_AT = datetime(2026, 11, 28, tzinfo=timezone.utc)
FAST = EvaluationConfig(bootstrap_replicates=20)
A, B, C, D = (PlayerId(f"synthetic:{name}") for name in "abcd")


@pytest.fixture(scope="module")
def policy():
    return load_policy(POLICY_PATH)


@pytest.fixture(scope="module")
def dataset():
    return synthetic_dataset(events_per_season=4, first_season=2016, last_season=2026)


def utc(day, hour=0):
    return datetime.combine(day, time(hour), tzinfo=timezone.utc)


def provenance(available, source=SOURCE):
    return Provenance(
        source=source,
        source_version="1",
        source_record_id=None,
        observed_at=None,
        available_at=available,
        ingested_at=available + timedelta(hours=1),
    )


def make_event(name, start, days=6, rounds=2, source=SOURCE, surface=Surface.HARD):
    return Event(
        event_id=EventId(f"synthetic:{name}"),
        name=name,
        tour=Tour.ATP,
        start_date=start,
        end_date=start + timedelta(days=days),
        surface=surface,
        best_of=3,
        round_count=rounds,
        level="fixture",
        provenance=provenance(utc(start - timedelta(days=10)), source),
    )


def make_match(name, event, p1, p2, winner, day_offset=1, available=None, status=None):
    played = event.start_date + timedelta(days=day_offset)
    status = status or MatchStatus.COMPLETED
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
        best_of=3,
        round_number=1,
        occurred_at=played,
        status=status,
        winner_id=winner,
        score=score,
        provenance=provenance(available or utc(event.end_date + timedelta(days=1), 6)),
        withdrawn_player_id=(p1 if winner == p2 else p2)
        if status is MatchStatus.WALKOVER
        else None,
    )


def make_ranking(player, day, rank, available=None):
    return RankingSnapshot(
        player_id=player,
        tour=Tour.ATP,
        ranking_date=day,
        rank=rank,
        points=None,
        provenance=provenance(available or utc(day, 12)),
    )


def tiny(events, matches, rankings=(), statistics=()):
    return EvaluationDataset(
        origin=DatasetOrigin.SYNTHETIC,
        source_id=SOURCE,
        source_version="1",
        events=tuple(events),
        matches=tuple(matches),
        rankings=tuple(rankings),
        statistics=tuple(statistics),
    )


class Spy:
    """Records everything a candidate could see; predicts a fixed coin flip."""

    def __init__(self, name="spy", probability=0.5, refuse=None, asymmetric=False):
        self.name = name
        self.probability = probability
        self.refuse = refuse
        self.asymmetric = asymmetric
        self.windows = []
        self.contexts = []
        self.observed = []

    def fit(self, window):
        self.windows.append(window)
        return self

    def observe(self, matches, cutoff):
        self.observed.append((cutoff, matches))

    def predict(self, context):
        self.contexts.append(context)
        if self.refuse and self.refuse(context):
            raise PredictionUnavailable("fixture_refusal")
        probability = self.probability
        if not self.asymmetric and context.player1_id > context.player2_id:
            probability = 1 - probability
        return MatchProbability(
            player1_id=context.player1_id,
            player2_id=context.player2_id,
            player1_win_probability=probability,
            model_version=f"{self.name}/1",
            calibration_version=None,
            cutoff=context.cutoff,
            context_digest=context.digest,
            coverage=Coverage(observed=(), missing=()),
            warnings=(),
            includes_availability_risk=False,
        )


def run(dataset, policy, factories, **kwargs):
    kwargs.setdefault("config", FAST)
    return evaluate_development(
        dataset, factories, policy=policy, as_of=RUN_AT.date(),
        code_version="test", run_at=RUN_AT, **kwargs,
    )


# --- splits, folds and the data gate -------------------------------------------------


def test_policy_splits_are_the_frozen_partitions(policy):
    splits = SeasonSplits.from_policy(policy)
    assert (splits.train, splits.validation, splits.holdout, splits.shadow) == (
        (2000, 2022), (2023, 2024), (2025, 2025), (2026, 2026),
    )
    assert splits.partition(1999) is None
    assert splits.partition(2025) is Partition.HOLDOUT


@pytest.mark.parametrize(
    "path, value",
    [
        (("evaluation", "holdout_seasons"), [2024, 2025]),
        (("evaluation", "split_key"), "match_date"),
        (("evaluation", "holdout_used_for_selection"), True),
        (("coverage", "feature_cutoff_policy"), "match_time"),
    ],
)
def test_changed_policy_splits_are_refused(policy, path, value):
    changed = copy.deepcopy(policy)
    changed[path[0]][path[1]] = value
    with pytest.raises(ValueError):
        SeasonSplits.from_policy(changed)


def test_development_folds_expand_and_never_reach_holdout_or_shadow(policy):
    splits = SeasonSplits.from_policy(policy)
    folds = development_folds(splits)
    assert [(f.train_seasons, f.eval_season) for f in folds] == [
        ((2000, 2022), 2023), ((2000, 2023), 2024),
    ]
    assert development_folds(splits, [2010])[0].partition is Partition.TRAIN
    for season in (2000, 2025, 2026, 1999):
        with pytest.raises(HoldoutRefused):
            development_folds(splits, [season])
    assert holdout_fold(splits).train_seasons == (2000, 2024)


def test_real_dataset_is_refused_while_source_gates_are_blocked(policy, dataset):
    # Even a dataset relabelled to the selected source must be refused.
    real = EvaluationDataset(
        origin=DatasetOrigin.SOURCE,
        source_id=policy["source"]["id"],
        source_version="0" * 40,
        events=tuple(
            replace(e, provenance=replace(e.provenance, source=policy["source"]["id"]))
            for e in dataset.events[:2]
        ),
        matches=(),
    )
    with pytest.raises(DataGateBlocked) as refused:
        run(real, policy, (RankingBaselineFactory(),))
    assert "dataset_revision_not_pinned_in_policy" in refused.value.unmet
    assert any(reason.startswith("paid_prize_pool_use:") for reason in refused.value.unmet)


def test_synthetic_label_cannot_hide_real_records():
    event = make_event("e", date(2023, 3, 1), source="other-source")
    with pytest.raises(ValueError):
        tiny([event], [])
    with pytest.raises(ValueError):
        EvaluationDataset(
            origin=DatasetOrigin.SOURCE, source_id=SOURCE, source_version="1",
            events=(), matches=(),
        )


# --- leakage and as-of inputs ---------------------------------------------------------


def test_contexts_hold_only_information_known_before_the_event_starts(policy):
    train = make_event("train", date(2022, 6, 1))
    early = make_event("early", date(2023, 2, 1))
    overlap = make_event("overlap", date(2023, 2, 20), days=14)
    target = make_event("target", date(2023, 3, 1))
    late_pub = make_event("late-pub", date(2023, 2, 10))
    matches = [
        make_match("m-train", train, A, B, A),
        make_match("m-early", early, A, C, C),
        # Its event is still running when the target event starts.
        make_match("m-overlap", overlap, A, D, D),
        # Played earlier but published only after the target's cutoff.
        make_match("m-late", late_pub, B, C, B, available=utc(date(2023, 3, 2))),
        make_match("m-target", target, A, B, B),
    ]
    stats = [
        PlayerMatchStats(
            match_id=MatchId("synthetic:m-early"), player_id=A,
            provenance=provenance(utc(date(2023, 2, 8))), aces=3,
        ),
        PlayerMatchStats(
            match_id=MatchId("synthetic:m-early"), player_id=C,
            provenance=provenance(utc(date(2023, 3, 5))), aces=4,  # published later
        ),
    ]
    rankings = [
        make_ranking(A, date(2023, 2, 27), 5),
        make_ranking(A, date(2023, 2, 28), 1, available=utc(date(2023, 3, 1))),  # at cutoff
        make_ranking(B, date(2023, 1, 1), 9),
        make_ranking(B, date(2022, 12, 1), 30, available=utc(date(2023, 2, 1))),
    ]
    spy = Spy()
    run(tiny([train, early, overlap, target, late_pub], matches, rankings, stats), policy, (spy,))
    contexts = [c for c in spy.contexts if c.target_match_id == MatchId("synthetic:m-target")]
    assert contexts
    for context in contexts:
        assert context.cutoff == utc(date(2023, 3, 1))
        assert {m.match_id for m in context.history} == {
            MatchId("synthetic:m-train"), MatchId("synthetic:m-early"),
        }
        assert {(r.player_id, r.rank) for r in context.rankings} == {(A, 5), (B, 9)}
        assert [(s.player_id, s.aces) for s in context.statistics] == [(A, 3)]


def test_training_window_stops_at_the_first_evaluation_cutoff(policy):
    # A training-season event that crosses into the evaluation season.
    crossing = make_event("crossing", date(2022, 12, 28), days=10)
    first = make_event("first", date(2023, 1, 2))
    second = make_event("second", date(2023, 2, 1))
    matches = [
        make_match("m-cross-early", crossing, A, B, A, day_offset=1),
        make_match("m-cross-late", crossing, C, D, C, day_offset=9),
        make_match("m-first", first, A, C, A),
        make_match("m-second", second, B, D, B),
    ]
    spy = Spy()
    run(tiny([crossing, first, second], matches), policy, (spy,))
    window = spy.windows[0]
    assert window.cutoff == utc(date(2023, 1, 2))
    # The crossing event ends 2023-01-07, after the cutoff: none of it is fitted.
    assert window.matches == ()
    # It reaches the provider through observe() once it is known, never earlier.
    observed = {m.match_id: cutoff for cutoff, batch in spy.observed for m in batch}
    assert observed[MatchId("synthetic:m-cross-late")] == utc(date(2023, 2, 1))
    assert MatchId("synthetic:m-second") not in observed


def test_development_runs_never_touch_holdout_or_shadow_records(policy, dataset):
    spy = Spy()
    report = run(dataset, policy, (spy,))
    seasons = set()
    for window in spy.windows:
        seasons |= {m.event_id for m in window.matches}
        assert all(r.provenance.available_at < window.cutoff for r in window.rankings)
    for context in spy.contexts:
        seasons |= {context.event.event_id} | {m.event_id for m in context.history}
    for _, batch in spy.observed:
        seasons |= {m.event_id for m in batch}
    years = {int(event_id.split(":e")[1][:4]) for event_id in seasons}
    assert max(years) == 2024
    assert [fold.fold.eval_season for fold in report.folds] == [2023, 2024]


def test_orientation_does_not_reveal_the_winner(policy, dataset):
    spy = Spy()
    run(dataset, policy, (spy,))
    for context in spy.contexts[::2]:  # skip the symmetry-check mirrors
        assert context.player1_id < context.player2_id
    report = run(dataset, policy, (RankingBaselineFactory(),))
    outcomes = [o for _, _, o in report.folds[0].providers[0].predictions]
    assert 0 < sum(outcomes) < len(outcomes)


def test_ranking_baseline_preprocessing_uses_training_data_only(policy):
    train = make_event("train", date(2022, 5, 1))
    target = make_event("target", date(2023, 5, 1))
    rankings = [make_ranking(A, date(2022, 4, 1), 3), make_ranking(B, date(2022, 4, 1), 40)]
    matches = [make_match("m-train", train, A, B, A), make_match("m-target", target, A, C, A)]
    base = run(tiny([train, target], matches, rankings), policy, (RankingBaselineFactory(),))
    # A huge rank published after the fold cutoff must not move the fit.
    later = rankings + [make_ranking(D, date(2023, 5, 3), 9000)]
    moved = run(tiny([train, target], matches, later), policy, (RankingBaselineFactory(),))
    versions = {
        r.folds[0].providers[0].model_versions for r in (base, moved)
    }
    assert len(versions) == 1
    assert "unranked=41" in next(iter(versions))[0]


def test_ranking_baseline_learns_a_positive_slope_and_reports_missing_ranks(policy, dataset):
    report = run(dataset, policy, (RankingBaselineFactory(),))
    result = report.folds[0].providers[0]
    assert result.coverage == 1.0
    assert all(":slope=" in v and "slope=-" not in v for v in result.model_versions)
    assert result.overall.log_loss < math.log(2)
    assert result.warnings.get("missing:rankings", 0) > 0
    assert result.calibration_versions == (None,)


# --- provider contract ----------------------------------------------------------------


def test_explicit_refusals_are_coverage_gaps(policy, dataset):
    spy = Spy(refuse=lambda context: context.round_number == 1)
    report = run(dataset, policy, (spy,))
    result = report.folds[0].providers[0]
    assert result.gaps["provider_unavailable:fixture_refusal"] > 0
    assert result.predicted + sum(result.gaps.values()) == result.eligible
    assert result.coverage < 1
    failures = {t.provider: t.failures for t in report.thresholds}
    assert "coverage_below_minimum" in failures["spy"]


def test_asymmetric_providers_are_rejected(policy, dataset):
    with pytest.raises(ProviderContractError):
        run(dataset, policy, (Spy(probability=0.7, asymmetric=True),))


def test_responses_must_bind_to_their_context(policy, dataset):
    class Stale(Spy):
        def predict(self, context):
            response = super().predict(context)
            return replace(response, context_digest="0" * 64)

    with pytest.raises(ProviderContractError):
        run(dataset, policy, (Stale(),))


def test_walkovers_are_excluded_not_scored(policy, dataset):
    report = run(dataset, policy, (Spy(),))
    excluded = sum(fold.excluded.get("not_evaluated_status:walkover", 0) for fold in report.folds)
    walkovers = sum(
        1 for m in dataset.matches
        if m.status is MatchStatus.WALKOVER and m.event_id.split(":e")[1][:4] in ("2023", "2024")
    )
    assert excluded == walkovers


def test_provider_slots_reserve_elo_without_substituting(dataset):
    slots = ProviderSlots((RankingBaselineFactory(),))
    assert {"elo", "surface_elo", "ranking_baseline"} <= set(slots.names())
    with pytest.raises(LookupError):
        slots.resolve(["elo"])
    with pytest.raises(KeyError):
        slots.resolve(["glicko"])
    slots.register(Spy(name="elo"))
    assert slots.resolve(["elo"])[0].name == "elo"
    with pytest.raises(ValueError):
        slots.register(Spy(name="elo"))


# --- metrics --------------------------------------------------------------------------


def test_scoring_rules_on_known_values():
    coin = summarize([0.5] * 4, [1, 0, 1, 0], list("abcd"), bins=10, replicates=0, seed=1, min_matches=1)
    assert coin.log_loss == pytest.approx(math.log(2))
    assert coin.brier == pytest.approx(0.25)
    assert coin.accuracy == pytest.approx(0.5)
    sharp = summarize([0.9, 0.2], [1, 0], ["a", "b"], bins=10, replicates=0, seed=1, min_matches=5)
    assert sharp.brier == pytest.approx((0.01 + 0.04) / 2)
    assert sharp.accuracy == 1
    assert sharp.low_sample
    assert sharp.calibration_in_the_large == pytest.approx((1.1 - 1) / 2)
    filled = [b for b in sharp.reliability if b.count]
    assert [(b.lower, b.mean_probability, b.observed_rate) for b in filled] == [
        (0.2, pytest.approx(0.2), 0.0), (0.9, pytest.approx(0.9), 1.0),
    ]
    assert sharp.ece == pytest.approx((0.2 + 0.1) / 2)
    empty = summarize([], [], [], bins=10, replicates=10, seed=1, min_matches=1)
    assert empty.log_loss is None and empty.low_sample
    with pytest.raises(ValueError):
        summarize([1.2], [1], ["a"], bins=10, replicates=0, seed=1, min_matches=1)


def test_public_metric_helpers_match_the_summary():
    probabilities, outcomes = [0.9, 0.2, 0.6, 0.5], [True, False, False, True]
    summary = summarize(
        probabilities, outcomes, list("abcd"), bins=4, replicates=0, seed=1, min_matches=1
    )
    assert log_loss(probabilities, outcomes) == pytest.approx(summary.log_loss)
    assert brier_score(probabilities, outcomes) == pytest.approx(summary.brier)
    assert reliability(probabilities, outcomes, bins=4) == summary.reliability
    assert reliability([1.0], [1], bins=4)[-1].count == 1  # 1.0 lands in the last bin
    assert log_loss([0.0], [1], eps=1e-6) == pytest.approx(-math.log(1e-6))
    for call in (
        lambda: log_loss([], []),
        lambda: brier_score([0.5], [1, 0]),
        lambda: reliability([0.5], [2]),
        lambda: reliability([0.5], [1], bins=0),
        lambda: log_loss([0.5], [1], eps=0.0),
    ):
        with pytest.raises(ValueError):
            call()


def test_bootstrap_intervals_are_seeded_and_bracket_the_estimate():
    probabilities = [0.1 * (i % 9 + 1) for i in range(90)]
    outcomes = [int(i % 3 != 0) for i in range(90)]
    clusters = [f"e{i // 6}" for i in range(90)]
    first = summarize(probabilities, outcomes, clusters, bins=5, replicates=200, seed=3, min_matches=1)
    again = summarize(probabilities, outcomes, clusters, bins=5, replicates=200, seed=3, min_matches=1)
    assert first == again
    for name in ("log_loss", "brier", "accuracy"):
        interval = first.intervals[name]
        assert interval.low <= getattr(first, name) <= interval.high
        assert interval.low < interval.high


def test_cohorts_cover_every_dimension_and_flag_low_samples(policy, dataset):
    report = run(dataset, policy, (RankingBaselineFactory(),))
    result = report.folds[0].providers[0]
    assert set(result.cohorts) == {
        "surface", "format", "level", "round", "favorite_rank_tier", "underdog_rank_tier",
    }
    for dimension, values in result.cohorts.items():
        assert sum(summary.matches for summary in values.values()) == result.predicted
    assert "round=final" in result.low_sample_cohorts
    assert set(result.cohorts["format"]) == {"best_of_3", "best_of_5"}


# --- thresholds, ledger and the holdout guard -----------------------------------------


def registration(dataset, policy, **overrides):
    values = dict(
        registration_id="reg-1",
        dataset_digest=dataset.digest,
        holdout_key=holdout_key(dataset, SeasonSplits.from_policy(policy)),
        policy_version=policy["policy_version"],
        candidates=("ranking_baseline", "spy"),
        config_digest=FAST.digest,
        thresholds=EvaluationThresholds(min_fold_matches=10),
        registered_at=RUN_AT - timedelta(days=1),
        candidate_configs=candidate_configs((RankingBaselineFactory(), Spy())),
    )
    values.update(overrides)
    return Registration(**values)


def holdout(dataset, policy, ledger, reg, **kwargs):
    return evaluate_holdout(
        dataset, (RankingBaselineFactory(), Spy()), policy=policy, as_of=RUN_AT.date(),
        code_version="test", run_at=RUN_AT, config=FAST, ledger=ledger,
        registration=reg, **kwargs,
    )


def test_holdout_requires_a_prior_registration(tmp_path, policy, dataset):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    with pytest.raises(HoldoutRefused):
        holdout(dataset, policy, ledger, registration(dataset, policy))
    future = registration(dataset, policy, registered_at=RUN_AT + timedelta(days=1))
    ledger.register(future)
    with pytest.raises(HoldoutRefused):
        holdout(dataset, policy, ledger, future)


@pytest.mark.parametrize(
    "overrides",
    [
        {"candidates": ("ranking_baseline",), "thresholds": EvaluationThresholds()},
        {"config_digest": EvaluationConfig(seed=1).digest},
        {"dataset_digest": "f" * 64},
        {"policy_version": "2099-01-01.1"},
        {"candidate_configs": {"ranking_baseline": "0" * 64}},
    ],
)
def test_holdout_must_match_the_registration(tmp_path, policy, dataset, overrides):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    reg = registration(dataset, policy, **overrides)
    ledger.register(reg)
    with pytest.raises(HoldoutRefused):
        holdout(dataset, policy, ledger, reg)


def test_holdout_runs_once_and_reruns_are_recorded_as_contaminated(tmp_path, policy, dataset):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    reg = registration(dataset, policy)
    ledger.register(reg)
    report = holdout(dataset, policy, ledger, reg)
    assert not report.holdout_contaminated
    assert [fold.fold.eval_season for fold in report.folds] == [2025]
    assert report.lineage["registration_digest"] == reg.digest
    for blank in (None, "", "   "):
        with pytest.raises(HoldoutRefused):
            holdout(dataset, policy, ledger, reg, override_reason=blank)
    with pytest.raises(HoldoutRefused):
        ledger.register(registration(dataset, policy, registration_id="reg-2"))
    rerun = holdout(dataset, policy, ledger, reg, override_reason="audit replay")
    assert rerun.holdout_contaminated
    kinds = [entry["kind"] for entry in ledger.entries()]
    assert kinds == ["registration", "holdout_claim", "holdout_run", "holdout_claim", "holdout_run"]
    claims = ledger.holdout_claims(holdout_key(dataset, SeasonSplits.from_policy(policy)))
    assert [c["contaminated"] for c in claims] == [False, True]
    assert claims[1]["override_reason"] == "audit replay"


def test_unbound_registrations_keep_their_digest_and_are_marked(tmp_path, policy, dataset):
    """A registration made before candidate configurations keeps its digest."""
    legacy = registration(dataset, policy, candidate_configs={})
    assert "candidate_configs" not in legacy.to_dict()
    bound = registration(dataset, policy)
    assert bound.to_dict()["candidate_configs"] == candidate_configs(
        (RankingBaselineFactory(), Spy())
    )
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    ledger.register(legacy)
    report = holdout(dataset, policy, ledger, legacy)
    assert report.lineage["candidate_configs_bound"] is False
    rerun = holdout(dataset, policy, ledger, legacy, override_reason="audit replay")
    assert rerun.holdout_contaminated
    assert ledger.entries()[-1]["details"]["candidate_configs_bound"] is False


def test_an_entry_missing_only_its_newline_survives_the_next_append(tmp_path, policy, dataset):
    path = tmp_path / "ledger.jsonl"
    ledger = EvaluationLedger(path)
    reg = registration(dataset, policy)
    ledger.register(reg)
    ledger.claim_holdout(reg, RUN_AT, None)
    whole, before = path.read_bytes(), ledger.entries()
    path.write_bytes(whole.removesuffix(b"\n"))
    assert ledger.entries() == before

    ledger.record_run("holdout_run", {}, {})

    assert path.read_bytes().startswith(whole)
    assert ledger.entries()[:-1] == before
    assert path.read_bytes().count(b"\n") == len(before) + 1
    with pytest.raises(HoldoutRefused):  # the claim still counts
        ledger.claim_holdout(reg, RUN_AT, None)


def test_a_checkpoint_cannot_change_what_the_ledger_records(tmp_path, policy, dataset):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    reg = registration(dataset, policy)
    ledger.register(reg)
    received = []

    def tamper(report):
        received.append(copy.deepcopy(report))
        report.lineage.pop("registration_digest")
        report.lineage["thresholds"].clear()
        report.quarantined["invented"] = 1
        report.folds[0].providers[0].gaps["invented"] = 1

    report = holdout(dataset, policy, ledger, reg, checkpoint=tamper)

    assert received == [report]  # the callback was given the whole, unchanged report
    entry = ledger.entries()[-1]
    assert entry["kind"] == "holdout_run"
    assert entry["lineage"] == received[0].lineage
    assert entry["lineage"]["registration_digest"] == reg.digest
    assert entry["details"]["report_digest"] == received[0].digest == report.digest


def test_failed_holdout_runs_still_consume_the_holdout(tmp_path, policy, dataset):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    reg = registration(dataset, policy, candidates=("ranking_baseline", "spy"))
    ledger.register(reg)
    with pytest.raises(ProviderContractError):
        evaluate_holdout(
            dataset, (RankingBaselineFactory(), Spy(probability=0.7, asymmetric=True)),
            policy=policy, as_of=RUN_AT.date(), code_version="test", run_at=RUN_AT,
            config=FAST, ledger=ledger, registration=reg,
        )
    with pytest.raises(HoldoutRefused):
        holdout(dataset, policy, ledger, reg)


@pytest.mark.parametrize("stage", ["prepare", "run", "record"])
def test_a_failed_holdout_run_reports_its_claim_anchor(tmp_path, policy, dataset, monkeypatch, stage):
    import tennis_api.evaluation.harness as harness

    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    reg = registration(dataset, policy)
    ledger.register(reg)

    def boom(*args, **kwargs):
        raise RuntimeError(stage)

    if stage == "prepare":
        monkeypatch.setattr(harness, "prepare", boom)
    elif stage == "run":
        monkeypatch.setattr(harness, "_run", boom)
    else:
        monkeypatch.setattr(EvaluationLedger, "record_run", boom)
    with pytest.raises(RuntimeError) as failed:
        holdout(dataset, policy, ledger, reg)
    claim = ledger.holdout_claims(reg.holdout_key)[-1]["entry_hash"]
    assert f"ledger tip after claim: {claim}" in failed.value.__notes__[0]


def test_ledger_detects_edits(tmp_path, policy, dataset):
    path = tmp_path / "ledger.jsonl"
    ledger = EvaluationLedger(path)
    ledger.register(registration(dataset, policy))
    run(dataset, policy, (RankingBaselineFactory(),), ledger=ledger)
    lines = path.read_text().splitlines()
    edited = json.loads(lines[0])
    edited["registration"]["thresholds"]["max_ece"] = 0.5
    path.write_text("\n".join([json.dumps(edited)] + lines[1:]) + "\n")
    with pytest.raises(LedgerCorrupted):
        ledger.entries()
    path.write_text("\n".join(lines[1:]) + "\n")  # dropping an entry breaks it too
    with pytest.raises(LedgerCorrupted):
        ledger.entries()


def test_thresholds_gate_calibration_and_non_regression(policy, dataset):
    report = run(dataset, policy, (RankingBaselineFactory(), Spy()))
    strict = EvaluationThresholds(min_fold_matches=10, max_ece=1.0, max_calibration_in_the_large=1.0)
    results = {(t.provider, t.fold): t for t in check_thresholds(report.folds, strict)}
    assert results[("ranking_baseline", "validation-2023")].passed
    coin = results[("spy", "validation-2023")]
    assert "log_loss_regression" in coin.failures and "brier_regression" in coin.failures
    tight = EvaluationThresholds(min_fold_matches=10_000, max_ece=0.0)
    failures = check_thresholds(report.folds, tight)[0].failures
    assert {"fold_sample_below_minimum", "ece_above_maximum"} <= set(failures)
    assert "baseline_missing" in check_thresholds(
        report.folds, EvaluationThresholds(baseline="elo")
    )[0].failures


def test_registration_validates_its_own_inputs(policy, dataset):
    with pytest.raises(ValueError):
        registration(dataset, policy, candidates=("spy",))  # baseline must be registered
    with pytest.raises(ValueError):
        EvaluationThresholds(min_coverage=1.5)
    with pytest.raises(ValueError):
        registration(dataset, policy, registered_at=datetime(2026, 1, 1))


# --- quarantine, lineage and determinism ----------------------------------------------


def test_ambiguous_records_are_quarantined(policy):
    good = make_event("good", date(2023, 4, 1))
    early = make_event("old", date(1998, 4, 1))
    stray = make_match("stray", good, A, B, A, day_offset=30)  # after the event ended
    report = run(
        tiny(
            [good, early, good],
            [stray, make_match("orphan", early, A, B, A)],
        ),
        policy,
        (Spy(),),
    )
    assert report.quarantined == {
        "duplicate_event_id": 2,
        "event_outside_planned_seasons": 1,
        "unknown_or_quarantined_event": 2,
    }
    data = prepare(tiny([good], [stray]), SeasonSplits.from_policy(policy))
    assert data.quarantined == {"occurred_outside_event_dates": 1}


def test_reports_record_lineage_and_are_reproducible(tmp_path, policy, dataset):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    first = run(dataset, policy, (RankingBaselineFactory(),), ledger=ledger)
    second = run(dataset, policy, (RankingBaselineFactory(),))
    assert first.digest == second.digest
    lineage = first.lineage
    assert lineage["dataset_digest"] == dataset.digest
    assert lineage["dataset_origin"] == "synthetic"
    assert lineage["code_version"] == "test"
    assert lineage["config_digest"] == FAST.digest
    assert lineage["seed"] == FAST.seed
    assert lineage["splits"]["policy_version"] == policy["policy_version"]
    assert lineage["model_versions"]["ranking_baseline"]
    assert ledger.entries()[0]["lineage"] == lineage
    reseeded = run(dataset, policy, (RankingBaselineFactory(),), config=replace(FAST, seed=9))
    assert reseeded.digest != first.digest
    json.dumps(first.to_dict())  # the full report is JSON-serializable


def test_synthetic_generator_is_deterministic():
    one = synthetic_dataset(first_season=2023, last_season=2023, events_per_season=2)
    two = synthetic_dataset(first_season=2023, last_season=2023, events_per_season=2)
    assert one.digest == two.digest
    assert one.digest != synthetic_dataset(
        seed=8, first_season=2023, last_season=2023, events_per_season=2
    ).digest


def test_smoke_entry_point(capsys):
    assert smoke_main() == 0
    summary = json.loads(capsys.readouterr().out)
    assert set(summary["folds"]) == {"validation-2023", "validation-2024"}


# --- review regressions ---------------------------------------------------------------


def test_conflicting_rankings_and_statistics_are_quarantined_in_any_order(policy):
    event = make_event("e", date(2023, 3, 1))
    played = make_match("m", event, A, B, A)
    snapshot = make_ranking(A, date(2023, 2, 1), 2)
    rival = replace(snapshot, rank=20)
    correction = make_ranking(A, date(2023, 2, 1), 3, available=utc(date(2023, 2, 5)))
    stats = PlayerMatchStats(
        match_id=played.match_id, player_id=A, provenance=provenance(utc(date(2023, 3, 9))), aces=3
    )
    splits = SeasonSplits.from_policy(policy)
    other = replace(stats, aces=4)
    for order, stats_order in (
        ((snapshot, rival), (stats, other)),
        ((rival, snapshot), (other, stats)),
    ):
        data = prepare(
            tiny([event], [played], [*order, correction, snapshot], list(stats_order)),
            splits,
        )
        assert data.quarantined == {"conflicting_rankings": 3, "conflicting_statistics": 2}
        assert [r.rank for r in data.rankings] == [3]  # the later correction stays valid
        assert data.statistics == {}
    # Identical copies collapse to one instead of being quarantined.
    data = prepare(tiny([event], [played], [snapshot, snapshot], [stats, stats]), splits)
    assert data.quarantined == {}
    assert len(data.rankings) == 1 and len(data.statistics[played.match_id]) == 1


def test_history_cap_keeps_the_most_recently_played_results(policy):
    january = make_event("jan", date(2023, 1, 10))
    february = make_event("feb", date(2023, 2, 10))
    target = make_event("target", date(2023, 4, 1))
    matches = [
        # Played first but published last, still before the target's cutoff.
        make_match("m-jan", january, A, C, A, available=utc(date(2023, 3, 20))),
        make_match("m-feb", february, A, D, A),
        make_match("m-target", target, A, B, A),
    ]
    spy = Spy()
    run(tiny([january, february, target], matches), policy, (spy,),
        config=replace(FAST, max_history_matches=1))
    context = next(c for c in spy.contexts if c.target_match_id == MatchId("synthetic:m-target"))
    assert [m.match_id for m in context.history] == [MatchId("synthetic:m-feb")]


def test_training_window_omits_events_corrected_after_the_cutoff(policy):
    known = make_event("known", date(2022, 5, 1))
    corrected = replace(
        make_event("corrected", date(2022, 6, 1)),
        provenance=provenance(utc(date(2023, 2, 1))),
    )
    target = make_event("target", date(2023, 1, 10))
    matches = [
        make_match("m-known", known, A, B, A),
        make_match("m-corrected", corrected, C, D, C),
        make_match("m-target", target, A, C, A),
    ]
    spy = Spy()
    run(tiny([known, corrected, target], matches), policy, (spy,))
    window = spy.windows[0]
    assert [m.match_id for m in window.matches] == [MatchId("synthetic:m-known")]
    assert [e.event_id for e in window.events] == [known.event_id]


def test_swapped_responses_must_keep_their_metadata(policy, dataset):
    class Drifting(Spy):
        def predict(self, context):
            response = super().predict(context)
            if context.player1_id > context.player2_id:
                return replace(response, calibration_version="other")
            return response

    with pytest.raises(ProviderContractError):
        run(dataset, policy, (Drifting(),))


def test_non_regression_compares_the_same_matches(policy, dataset):
    report = run(dataset, policy, (RankingBaselineFactory(),))
    baseline = report.folds[0].providers[0]
    by_id = {match_id: (p, outcome) for match_id, p, outcome in baseline.predictions}
    # A candidate that answers only the matches the baseline called confidently
    # and correctly, but less sharply, looks better on its own easy subset than
    # the baseline does overall. It must still fail on the shared matches.
    picked = [
        (match_id, 0.5 + (p - 0.5) * 0.8, outcome)
        for match_id, (p, outcome) in by_id.items()
        if (p > 0.5) == bool(outcome) and abs(p - 0.5) > 0.1
    ]
    own_loss = log_loss([p for _, p, _ in picked], [o for _, _, o in picked])
    assert own_loss < baseline.overall.log_loss  # the old aggregate gate would pass it
    candidate = replace(baseline, provider="cherry", predictions=tuple(picked))
    fold = replace(report.folds[0], providers=(baseline, candidate))
    loose = EvaluationThresholds(min_fold_matches=5, max_ece=1.0, max_calibration_in_the_large=1.0)
    (_, verdict) = check_thresholds([fold], loose)
    assert "log_loss_regression" in verdict.failures
    small = EvaluationThresholds(min_fold_matches=10_000)
    assert "non_regression_not_established" in check_thresholds([fold], small)[1].failures


def test_blank_provider_names_are_refused(policy, dataset, tmp_path):
    with pytest.raises(ValueError):
        run(dataset, policy, (RankingBaselineFactory(), Spy(name="   ")))
    with pytest.raises(ValueError):
        registration(dataset, policy, candidates=("ranking_baseline", "  "))


def test_an_empty_holdout_fold_fails_every_candidate(tmp_path, policy):
    train = make_event("train", date(2024, 3, 1))
    walkover = make_event("walkover", date(2025, 3, 1))
    data = tiny(
        [train, walkover],
        [make_match("m-train", train, A, B, A),
         make_match("m-wo", walkover, A, B, A, status=MatchStatus.WALKOVER)],
    )
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    reg = registration(data, policy)
    ledger.register(reg)
    report = holdout(data, policy, ledger, reg)
    assert report.folds[0].providers == ()
    assert {(t.provider, t.passed, t.failures) for t in report.thresholds} == {
        ("ranking_baseline", False, ("no_eligible_matches",)),
        ("spy", False, ("no_eligible_matches",)),
    }
    with pytest.raises(HoldoutRefused):  # the empty run still consumed the holdout
        holdout(data, policy, ledger, reg)


def test_development_lineage_records_the_applied_thresholds(policy, dataset):
    loose = EvaluationThresholds(max_ece=0.10)
    looser = EvaluationThresholds(max_ece=0.12)
    first = run(dataset, policy, (RankingBaselineFactory(),), thresholds=loose)
    second = run(dataset, policy, (RankingBaselineFactory(),), thresholds=looser)
    assert first.lineage["thresholds"]["max_ece"] == 0.10
    assert first.digest != second.digest


def test_changing_other_records_cannot_reset_a_claimed_holdout(tmp_path, policy, dataset):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    reg = registration(dataset, policy)
    ledger.register(reg)
    holdout(dataset, policy, ledger, reg)
    # Drop one shadow-season match: a new digest, the same frozen holdout.
    shadow = next(m for m in dataset.matches if m.match_id.startswith("synthetic:m2026"))
    edited = replace(dataset, matches=tuple(m for m in dataset.matches if m is not shadow))
    assert edited.digest != dataset.digest
    with pytest.raises(HoldoutRefused):
        ledger.register(registration(edited, policy, registration_id="reg-2"))
    with pytest.raises(HoldoutRefused):
        holdout(edited, policy, ledger, registration(edited, policy))


def test_log_loss_handles_epsilons_below_float_resolution():
    assert log_loss([1.0], [0], eps=1e-20) == pytest.approx(-math.log(1e-20))
    assert log_loss([0.0], [1], eps=1e-300) == pytest.approx(-math.log(1e-300))


def test_ledger_anchor_detects_trailing_truncation(tmp_path, policy, dataset):
    path = tmp_path / "ledger.jsonl"
    ledger = EvaluationLedger(path)
    reg = registration(dataset, policy)
    ledger.register(reg)
    report = holdout(dataset, policy, ledger, reg)
    anchor = report.ledger_tip_after_claim
    assert anchor in {e["entry_hash"] for e in ledger.entries() if e["kind"] == "holdout_claim"}
    lines = path.read_text().splitlines()
    path.write_text("\n".join(lines[:1]) + "\n")  # drop the claim and the run
    assert EvaluationLedger(path).entries()  # a bare prefix still verifies...
    with pytest.raises(LedgerCorrupted):
        EvaluationLedger(path, anchor=anchor).entries()  # ...but not against the anchor


def test_concurrent_ledger_writers_keep_one_chain_and_one_clean_claim(tmp_path, policy, dataset):
    from concurrent.futures import ThreadPoolExecutor

    path = tmp_path / "ledger.jsonl"
    reg = registration(dataset, policy)
    EvaluationLedger(path).register(reg)

    def claim(_):
        try:
            return EvaluationLedger(path).claim_holdout(reg, RUN_AT, None).contaminated
        except HoldoutRefused:
            return "refused"

    def write(index):
        EvaluationLedger(path).record_run("development_run", {"run": index}, {"n": index})

    with ThreadPoolExecutor(8) as pool:
        outcomes = list(pool.map(claim, range(8)))
        list(pool.map(write, range(16)))
    assert outcomes.count(False) == 1 and outcomes.count("refused") == 7
    entries = EvaluationLedger(path).entries()
    assert len(entries) == 1 + 1 + 16


def test_run_details_cannot_override_ledger_fields(tmp_path):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    ledger.record_run("development_run", {"run": 1}, {"schema_version": 2, "lineage": "x"})
    (entry,) = ledger.entries()
    assert entry["schema_version"] == 1 and entry["lineage"] == {"run": 1}
    assert entry["details"] == {"schema_version": 2, "lineage": "x"}


def test_statistics_order_never_changes_contexts(policy):
    early = make_event("early", date(2023, 2, 1))
    target = make_event("target", date(2023, 3, 1))
    earlier = make_match("m-early", early, A, C, A)
    stats = [
        PlayerMatchStats(
            match_id=earlier.match_id, player_id=player,
            provenance=provenance(utc(date(2023, 2, 9))), aces=aces,
        )
        for player, aces in ((A, 3), (C, 5))
    ]
    digests = []
    for order in (stats, stats[::-1]):
        spy = Spy()
        run(tiny([early, target], [earlier, make_match("m-target", target, A, C, A)], (), order),
            policy, (spy,))
        context = next(
            c for c in spy.contexts if c.target_match_id == MatchId("synthetic:m-target")
        )
        assert [s.player_id for s in context.statistics] == [A, C]
        digests.append(context.digest)
    assert digests[0] == digests[1]


def test_empty_ledger_tip_is_a_valid_anchor(tmp_path):
    path = tmp_path / "ledger.jsonl"
    tip = EvaluationLedger(path).tip()
    assert EvaluationLedger(path, anchor=tip).entries() == []
    EvaluationLedger(path).record_run("development_run", {"run": 1}, {})
    assert len(EvaluationLedger(path, anchor=tip).entries()) == 1
    with pytest.raises(LedgerCorrupted):
        EvaluationLedger(path, anchor="f" * 64).entries()


@pytest.mark.parametrize("whole", [False, True])
def test_a_ledger_line_cut_short_is_removed_but_a_whole_one_stays(
    tmp_path, dataset, policy, monkeypatch, whole
):
    ledger = EvaluationLedger(tmp_path / "ledger.jsonl")
    ledger.register(registration(dataset, policy))
    before = ledger.path.read_bytes()
    opened = Path.open

    class FullDisk:
        def __init__(self, handle):
            self.handle, self.calls = handle, 0

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.handle.close()

        def fileno(self):
            return self.handle.fileno()

        def write(self, data):
            self.calls += 1
            if whole or self.calls > 1:
                if whole:
                    self.handle.write(data)
                raise OSError("no space left")
            return self.handle.write(data[:10])

    def opening(self, mode="r", *args, **kwargs):
        handle = opened(self, mode, *args, **kwargs)
        return FullDisk(handle) if mode == "ab" else handle

    calls = []
    for name in ("ftruncate", "fsync"):
        real = getattr(os, name)

        def noting(*args, name=name, real=real):
            calls.append(name)
            return real(*args)

        monkeypatch.setattr(os, name, noting)
    monkeypatch.setattr(Path, "open", opening)
    with pytest.raises(OSError, match="no space left"):
        ledger.register(registration(dataset, policy, registration_id="reg-2"))
    monkeypatch.undo()
    assert calls == ([] if whole else ["ftruncate", "fsync"])
    if not whole:  # a failing rollback never hides the append's own error

        def failing(*_args):
            raise OSError("rollback failed")

        monkeypatch.setattr(os, "fsync", failing)
        monkeypatch.setattr(Path, "open", opening)
        with pytest.raises(OSError, match="no space left") as error:
            ledger.register(registration(dataset, policy, registration_id="reg-2"))
        monkeypatch.undo()
        assert "rollback failed" in error.value.__notes__[0]
    assert len(ledger.entries()) == (2 if whole else 1)
    assert ledger.path.read_bytes().startswith(before)
