"""Synthetic issue #27 stress, convergence and optimum-claim cases; invented players only."""

from dataclasses import replace
import json
import math
import warnings

import numpy as np
import pytest

from tennis_api.models.canonical import PredictionContext
from tennis_pool.ledger import Band, EntryState, Pair, Selection
from tennis_pool.optimizer import (
    Objective, SearchLimits, build_scenarios, evaluate, optimize, sample_rival_field,
)
from tennis_pool.payouts import payout_config
from tennis_pool.rules import ProvisionalRulesWarning
from tennis_pool.stress import (
    ConvergenceReport, OutcomeRange, StressCase, StressedProvider, StressReport, _verdict,
    convergence, optimum_claim, outcome_range, stress_test,
)
from tennis_pool.tests.test_optimizer import (
    CUTOFF, EVENT, Provider, capped_entry, m6_draw, pid, random_scenarios, rankings,
    scenario_set, small_draw,
)


LIMITS = SearchLimits(seeded_pool=3, unseeded_pool=4, substitute_pool=3, beam=40,
                      exhaustive_limit=0)
MASTERS = "paris"


@pytest.fixture(autouse=True)
def quiet_provisional_rules():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ProvisionalRulesWarning)
        yield


def logit(p):
    return math.log(p / (1 - p))


def sigmoid(x):
    return 1 / (1 + math.exp(-x))


def context(a, b):
    return PredictionContext(event=m6_draw().event, player1_id=pid(a), player2_id=pid(b),
                             round_number=1, cutoff=CUTOFF)


# --- Declared cases and the stressed provider -------------------------------------


def test_stressed_provider_applies_the_declared_shift_and_keeps_the_complement():
    case = StressCase(name="injury", description="p1 carries an injury; stale form data",
                      strength_shifts=((pid(1), -2.0),), confidence=0.5)
    provider = StressedProvider(Provider(), case)
    forward = provider.predict(context(1, 2))
    backward = provider.predict(context(2, 1))
    assert forward.player1_win_probability == pytest.approx(sigmoid(0.5 * logit(0.65) - 2.0))
    assert backward.player1_win_probability == pytest.approx(1 - forward.player1_win_probability)
    assert forward.model_version == "synthetic-1+stress:injury"
    assert any("declared assumption, not by an observation" in w for w in forward.warnings)
    # Players without a shift are only rescaled.
    other = provider.predict(context(3, 4)).player1_win_probability
    assert other == pytest.approx(sigmoid(0.5 * logit(0.65)))


def test_a_case_that_changes_no_probability_passes_the_provider_through():
    base = Provider()
    case = StressCase(name="ownership", description="rivals crowd p1",
                      ownership_overrides=((pid(1), 0.9),))
    assert not case.changes_probabilities
    assert StressedProvider(base, case).predict(context(1, 2)) == base.predict(context(1, 2))


@pytest.mark.parametrize("change, message", [
    ({"confidence": 0.0}, "confidence"),
    ({"strength_shifts": ((pid(1), 1.0), (pid(1), 2.0))}, "at most once"),
    ({"strength_shifts": ((pid(1), 50.0),)}, "log-odds"),
    ({"withdrawal_overrides": ((pid(1), 1.5),)}, r"\[0, 1\]"),
    ({"ownership_overrides": ((pid(1), -0.1),)}, r"\[0, 1\]"),
])
def test_stress_cases_fail_closed(change, message):
    with pytest.raises(ValueError, match=message):
        StressCase(name="bad", description="invalid case", **change)


def test_stress_cases_round_trip():
    case = StressCase(name="stale", description="older data", confidence=0.6,
                      withdrawal_overrides=((pid(3), 0.2),))
    assert StressCase.from_dict(json.loads(json.dumps(case.to_dict()))) == case


# --- Outcome ranges ----------------------------------------------------------------


def sheet(*players, sub=None):
    pairs = [Pair(primary=Selection(player_id=pid(n), band=band))
             for n, band in players]
    if sub is not None:
        primary, substitute, band = sub
        pairs = [Pair(primary=p.primary, substitute=Selection(player_id=pid(substitute),
                                                              band=band))
                 if p.primary.player_id == pid(primary) else p for p in pairs]
    return tuple(pairs)


def test_outcome_range_reports_quantiles_downside_and_prize_chance():
    scenarios = random_scenarios(3, runs=500)
    pairs = sheet((1, Band.TOP4), (5, Band.TOP8), (9, Band.UNSEEDED), (10, Band.UNSEEDED),
                  (11, Band.UNSEEDED), sub=(9, 12, Band.UNSEEDED))
    index = {p: i for i, p in enumerate(scenarios.player_ids)}
    totals = np.zeros(scenarios.simulations)
    for pair in pairs:
        own = index[pair.primary.player_id]
        played = np.where(scenarios.withdrawn[own], 0, scenarios.points[own])
        if pair.substitute is not None:
            cover = scenarios.points[index[pair.substitute.player_id]]
            played = np.where(scenarios.withdrawn[own], cover, played)
        totals += played
    ownership = {pid(n): 0.5 for n in range(1, 17)}
    field = sample_rival_field(scenarios, ownership, rivals=39, seed=4)
    config = payout_config(40, allow_provisional=True)
    result = outcome_range(scenarios, pairs, rivals=field, payout=config,
                           allow_provisional=True)
    metrics = evaluate(scenarios, pairs, rivals=field, payout=config, allow_provisional=True)
    assert result.expected_points == pytest.approx(totals.mean())
    assert result.robust_points == pytest.approx(metrics.robust_points)
    assert dict(result.points_quantiles) == pytest.approx(
        dict(zip((0.05, 0.25, 0.5, 0.75, 0.95), np.quantile(totals, [0.05, 0.25, 0.5, 0.75, 0.95]))))
    assert result.robust_points <= dict(result.points_quantiles)[0.25]
    # A prize is paid exactly when fewer rivals than paid places are strictly ahead.
    paid_places = sum(1 for cents in config.event_prizes_cents if cents > 0)
    ahead = (field.scores > totals[None, :]).sum(axis=0)
    assert result.p_paid == pytest.approx((ahead < paid_places).mean())
    assert result.expected_payout_cents == pytest.approx(metrics.expected_payout_cents)
    values = [v for _, v in result.payout_quantiles]
    assert values == sorted(values)
    assert OutcomeRange.from_dict(json.loads(json.dumps(result.to_dict()))) == result
    plain = outcome_range(scenarios, pairs, allow_provisional=True)
    assert plain.p_paid is None and plain.payout_quantiles is None and plain.p_top3 is None


# --- Stress tests on simulated scenarios ---------------------------------------------


def run_stress(objective=Objective.EXPECTED_POINTS, cases=(), **extra):
    draw = m6_draw()
    return stress_test(draw, Provider(), MASTERS, kind="m6", cutoff=CUTOFF, simulations=250,
                       seed=5, objective=objective, cases=cases, rankings=rankings(draw),
                       limits=LIMITS, allow_provisional=True, **extra)


def primaries(pairs):
    return {p.primary.player_id for p in pairs}


def test_stress_test_shows_how_the_top_rosters_move_under_each_case():
    neutral = StressCase(name="neutral", description="no change from the base inputs")
    injury = StressCase(name="injury", description="p1 is badly hurt and may withdraw",
                        strength_shifts=((pid(1), -4.0),), withdrawal_overrides=((pid(1), 0.5),))
    stale = StressCase(name="stale", description="stale data: probabilities pulled to 50%",
                       confidence=0.3)
    report = run_stress(cases=(neutral, injury, stale))
    base = report.base.best.pairs
    assert pid(1) in primaries(base)

    same = report.cases[0]
    assert same.best == base and same.base_holds
    assert same.base_shortfall == pytest.approx(0.0) and same.base_primaries_kept == 5
    assert same.outcome == report.base_outcome

    hurt = report.cases[1]
    assert pid(1) not in primaries(hurt.best)
    assert hurt.base_primaries_kept < 5   # p1 out; his section's beneficiaries may move in
    assert hurt.base_shortfall > 2 * hurt.base_shortfall_se > 0
    assert not hurt.base_holds
    assert hurt.base_pick_outcome.expected_points < hurt.outcome.expected_points
    assert hurt.top_rosters[0].verdict == "best"
    assert {r.verdict for r in hurt.top_rosters} <= {
        "best", "indistinguishable", "near-tie", "worse"}

    flat = report.cases[2]
    # Pulling every match toward a coin flip compresses the favourites' edge.
    assert flat.outcome.expected_points < report.base_outcome.expected_points
    assert report.cases_held == sum(c.base_holds for c in report.cases)
    assert report.distinct_best_rosters >= 2
    assert "paired estimate" in report.method
    assert StressReport.from_dict(json.loads(json.dumps(report.to_dict()))) == report


def test_ownership_cases_move_rank_objectives_on_the_same_scenarios():
    chalk = {pid(n): 0.6 for n in range(1, 9)} | {pid(n): 0.05 for n in range(9, 57)}
    crowd = StressCase(name="crowd", description="every rival owns p2",
                       ownership_overrides=((pid(2), 1.0),))
    report = run_stress(Objective.P_TOP3, cases=(crowd,), ownership=chalk, rivals=39,
                        payout=payout_config(40, allow_provisional=True))
    case = report.cases[0]
    assert report.base_outcome.p_top3 is not None and report.base_outcome.p_paid is not None
    assert case.outcome.payout_quantiles is not None
    assert case.base_pick_outcome.expected_points == pytest.approx(
        report.base_outcome.expected_points)   # same scenarios, only the rivals moved
    assert case.base_pick_outcome.p_top3 != report.base_outcome.p_top3


def test_stress_inputs_fail_closed():
    case = StressCase(name="twice", description="duplicate name")
    with pytest.raises(ValueError, match="distinct names"):
        run_stress(cases=(case, case))
    with pytest.raises(ValueError, match="together"):
        run_stress(ownership={pid(1): 0.5})
    outside = StressCase(name="outside", description="unknown player",
                         strength_shifts=((pid(99), -1.0),))
    with pytest.raises(ValueError, match="outside the draw"):
        run_stress(cases=(outside,))
    crowd = StressCase(name="crowd", description="no field to move",
                       ownership_overrides=((pid(2), 1.0),))
    with pytest.raises(ValueError, match="no ownership input"):
        run_stress(cases=(crowd,))
    with pytest.raises(ValueError, match="explicit boolean"):
        stress_test(m6_draw(), Provider(), MASTERS, kind="m6", cutoff=CUTOFF, simulations=10,
                    seed=0, objective=Objective.EXPECTED_POINTS, cases=(),
                    allow_provisional="yes")


# --- Convergence ---------------------------------------------------------------------


def run_convergence(**extra):
    draw = m6_draw()
    options = dict(simulations=(40, 400), seeds=(1, 2, 3), holdout_simulations=1500,
                   holdout_seed=99, objective=Objective.EXPECTED_POINTS)
    options.update(extra)
    return convergence(draw, Provider(), MASTERS, kind="m6", cutoff=CUTOFF,
                       rankings=rankings(draw), limits=LIMITS, allow_provisional=True,
                       **options)


def test_convergence_measures_seed_agreement_optimism_and_indistinguishable_picks():
    report = run_convergence()
    assert [(r.simulations, r.seed) for r in report.runs] == [
        (40, 1), (40, 2), (40, 3), (400, 1), (400, 2), (400, 3)]
    small, large = report.levels
    assert (small.simulations, large.simulations) == (40, 400)
    assert small.seeds == large.seeds == 3
    for level in report.levels:
        assert 1 <= level.distinct_best_rosters <= 3
        assert level.modal_share == pytest.approx(
            max(sum(1 for r in report.runs if r.simulations == level.simulations
                    and primaries(r.best) == primaries(other.best))
                for other in report.runs if other.simulations == level.simulations) / 3)
    # More scenarios give a smaller standard error.
    assert large.mean_se < small.mean_se
    # The in-sample value is the optimizer's own estimate on that seed.
    draw = m6_draw()
    sample = build_scenarios(draw, Provider(), kind="m6", cutoff=CUTOFF, simulations=400,
                             seed=2, rankings=rankings(draw), allow_provisional=True)
    direct = optimize(sample, draw, MASTERS, objective=Objective.EXPECTED_POINTS,
                      limits=LIMITS, allow_provisional=True)
    run = report.runs[4]
    assert run.best == direct.best.pairs
    assert run.in_sample_value == pytest.approx(direct.best.objective_value)
    assert run.in_sample_se == pytest.approx(direct.best.metrics.points_se)
    assert large.mean_optimism == pytest.approx(
        np.mean([r.in_sample_value - r.holdout_value for r in report.runs[3:]]))

    verdicts = [c.verdict for c in report.contenders]
    assert verdicts.count("leader") == 1 and verdicts[0] == "leader"
    assert sum(c.picked_by for c in report.contenders) == 6
    for contender in report.contenders[1:]:
        tied = contender.gap_to_leader <= 2 * contender.gap_se
        assert contender.verdict == ("indistinguishable" if tied else "worse")
    assert ConvergenceReport.from_dict(json.loads(json.dumps(report.to_dict()))) == report


def test_robust_convergence_reports_its_own_in_sample_error():
    report = run_convergence(simulations=(60,), seeds=(4, 5), objective=Objective.ROBUST,
                             holdout_simulations=300)
    assert all(r.in_sample_se > 0 for r in report.runs)


@pytest.mark.parametrize("change, message", [
    ({"holdout_seed": 2}, "holdout seed"),
    ({"seeds": (1, 1)}, "distinct"),
    ({"simulations": (1,)}, "at least 2"),
    ({"seeds": ()}, "distinct"),
])
def test_convergence_inputs_fail_closed(change, message):
    with pytest.raises(ValueError, match=message):
        run_convergence(**change)


# --- What may be claimed ---------------------------------------------------------------


def test_a_single_best_is_claimed_only_with_exhaustive_search_and_no_tie():
    points = np.tile(np.arange(160, 0, -10, dtype=np.int64)[:, None], (1, 50))
    points[:, ::2] += 3                     # scenario noise that keeps every ranking
    scenarios = scenario_set(points)
    # Every legal roster is returned, so none escapes the tie check.
    result = optimize(scenarios, small_draw(), EVENT, objective=Objective.EXPECTED_POINTS,
                      entry=capped_entry(), limits=SearchLimits(alternatives=1000),
                      allow_provisional=True)
    assert result.search.exhaustive and not result.near_ties
    assert len(result.alternatives) < 1000
    claim = optimum_claim(result)
    assert claim.single_best_supported and claim.reasons == ()
    assert claim.statement.startswith("Single best roster on these scenarios")
    assert "not a guarantee" in claim.statement and claim.checks == ("search", "ties")
    # With the default display limit, rosters beyond the top five were never tie-checked.
    shown = optimize(scenarios, small_draw(), EVENT, objective=Objective.EXPECTED_POINTS,
                     entry=capped_entry(), allow_provisional=True)
    truncated = optimum_claim(shown)
    assert not truncated.single_best_supported
    assert any("tie-checked" in r for r in truncated.reasons)


@pytest.mark.parametrize("objective, gap, se, verdict", [
    (Objective.P_TOP3, 0.010, 0.001, "near-tie"),          # ten SEs out, within 1.5 points
    (Objective.P_TOP3, 0.001, 0.001, "indistinguishable"),
    (Objective.P_TOP3, 0.020, 0.001, "worse"),
    (Objective.EXPECTED_POINTS, 0.010, 0.001, "worse"),     # no materiality margin
])
def test_materiality_ties_are_not_called_statistically_indistinguishable(
        objective, gap, se, verdict):
    assert _verdict(objective, gap, se) == verdict


def test_ties_and_unmeasured_heuristic_gaps_block_an_optimum_claim():
    runs = 300
    rng = np.random.default_rng(11)
    points = rng.integers(0, 5, size=(16, runs))
    points[10:14] += 40
    points[8] += 20
    points[9] = points[8]                   # two interchangeable fifth picks
    scenarios = scenario_set(points)
    entry = EntryState(entry_id="entry:one", slam=(0, 0, 0, 0), masters=(9, 9, 9, 7), usage=())
    ties = optimize(scenarios, small_draw(), EVENT, objective=Objective.EXPECTED_POINTS,
                    entry=entry, limits=SearchLimits(exhaustive_limit=0), allow_provisional=True)
    claim = optimum_claim(ties)
    assert not claim.single_best_supported
    assert claim.statement.startswith("No single optimum is claimed.")
    assert any("under the stated tie rule" in r for r in claim.reasons)

    robust = optimize(scenarios, small_draw(), EVENT, objective=Objective.ROBUST,
                      entry=entry, limits=SearchLimits(exhaustive_limit=0), allow_provisional=True)
    assert robust.search.optimality_gap is None
    assert any("not measured" in r for r in optimum_claim(robust).reasons)


def test_stress_and_convergence_failures_block_an_optimum_claim():
    injury = StressCase(name="injury", description="p1 is badly hurt",
                        strength_shifts=((pid(1), -4.0),))
    stress = run_stress(cases=(injury,))
    claim = optimum_claim(stress.base, stress=stress)
    assert "stress" in claim.checks
    assert any("injury" in r and "beaten beyond the tie rule" in r for r in claim.reasons)

    report = run_convergence()
    claim = optimum_claim(stress.base, convergence=report)
    close = [c for c in report.contenders if c.verdict != "worse"]
    assert (len(close) > 1) == any("on the holdout" in r for r in claim.reasons)
    assert "convergence" in claim.checks

    with pytest.raises(ValueError, match="same event"):
        optimum_claim(stress.base, convergence=replace(report, event_id="miami"))

    # A stress report vouches only for the pick it was built around.
    other = run_stress(cases=(injury,), withdrawal_probabilities={pid(1): 1.0})
    assert other.base.best.pairs != stress.base.best.pairs
    with pytest.raises(ValueError, match="different pick"):
        optimum_claim(stress.base, stress=other)

    # The convergence report must cover the pick and not rank it below another.
    pick = stress.base.best.pairs
    missing = replace(report, contenders=tuple(c for c in report.contenders if c.pairs != pick))
    assert any("No convergence run picked" in r
               for r in optimum_claim(stress.base, convergence=missing).reasons)
    leader = replace(report.contenders[0], pairs=pick, verdict="worse")
    beaten = replace(report, contenders=(report.contenders[0], leader))
    assert any("below another run's pick" in r
               for r in optimum_claim(stress.base, convergence=beaten).reasons)
