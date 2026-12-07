"""Stress tests, Monte Carlo convergence and the limits of an "optimum" claim.

A recommendation is the best policy the search found on one set of simulated
scenarios, under one provider, one set of withdrawal probabilities and one
ownership model. This module measures how much that result depends on those
choices:

- ``outcome_range``: the spread of a policy's event result (quantiles, the
  lower-tail mean, the chance of any prize), not only its mean.
- ``stress_test``: re-runs the search under declared what-if cases (form or
  injury shifts in match strength, less confident probabilities for stale or
  missing data, changed withdrawal probabilities, changed rival ownership) and
  reports how the top rosters change and what the base pick loses in each case.
- ``convergence``: re-runs the search across scenario seeds and counts, scores
  every pick on independent holdout scenarios, and labels the picks that the
  holdout cannot tell apart.
- ``optimum_claim``: says whether a single best roster can be claimed, and if
  not, why not.

Every case is a declared assumption, not an observation: nothing here reads
news or injury reports or decides how such information should move a
probability. All outputs stay conditional on the provider and the stated
assumptions.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
import math
from pathlib import Path

import numpy as np
from numpy.typing import NDArray

from tennis_api.models.canonical import (
    Contract, Draw, MatchProbability, MatchProbabilityProvider, PlayerId, PredictionContext,
    RankingSnapshot,
)
from tennis_pool.ledger import EntryState, Pair
from tennis_pool.optimizer import (
    _TIE_Z, _TOP3_MATERIALITY, Objective, Recommendation, RivalField, ScenarioSet, SearchLimits,
    _check_inputs, _gate, _policy_totals, _Scorer, build_scenarios, evaluate, optimize,
    sample_rival_field,
)
from tennis_pool.payouts import PayoutConfig


QUANTILES = (0.05, 0.25, 0.5, 0.75, 0.95)
_STRESS_METHOD = (
    "Each case rebuilds the scenarios with the base seed and re-runs the same search. "
    "The base pick is then scored on the case's own scenarios, so its loss against the "
    "case's best pick is a paired estimate on shared draws. A case that changes "
    "withdrawal probabilities also changes the withdrawal patterns, so its scenarios "
    "are not a draw-for-draw copy of the base."
)
_CONVERGENCE_METHOD = (
    "Each scenario count and seed builds fresh scenarios and re-runs the search. Every "
    "pick is then scored on one independent holdout scenario set (its own seed), so "
    "in-sample optimism and cross-seed disagreement are measured rather than assumed. "
    "Picks within the tie rule of the holdout leader are statistically indistinguishable."
)


def _finite(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _distinct(rows: tuple[tuple[PlayerId, float], ...]) -> bool:
    return len({player for player, _ in rows}) == len(rows)


@dataclass(frozen=True, kw_only=True)
class StressCase(Contract):
    """One declared what-if case; every change from the base inputs is listed.

    ``strength_shifts`` adds a log-odds shift to a player's chance in each of his
    matches (negative for an injury or poor form). ``confidence`` scales every
    match's log-odds; below 1 it pulls probabilities toward a coin flip, a
    stand-in for stale or missing data. ``withdrawal_overrides`` and
    ``ownership_overrides`` replace the base value for the players they list.
    """

    name: str
    description: str
    strength_shifts: tuple[tuple[PlayerId, float], ...] = ()
    confidence: float = 1.0
    withdrawal_overrides: tuple[tuple[PlayerId, float], ...] = ()
    ownership_overrides: tuple[tuple[PlayerId, float], ...] = ()

    def __post_init__(self) -> None:
        super().__post_init__()
        if not (0 < self.confidence <= 10):
            raise ValueError("Stress confidence must be in (0, 10]")
        if not all(_distinct(rows) for rows in (
                self.strength_shifts, self.withdrawal_overrides, self.ownership_overrides)):
            raise ValueError("A stress case lists each player at most once per change")
        if any(abs(shift) > 20 for _, shift in self.strength_shifts):
            raise ValueError("Strength shifts are log-odds and must be within [-20, 20]")
        if any(not 0 <= share <= 1 for _, share in
               self.withdrawal_overrides + self.ownership_overrides):
            raise ValueError("Withdrawal and ownership overrides must be in [0, 1]")

    @property
    def changes_probabilities(self) -> bool:
        return self.confidence != 1 or any(shift != 0 for _, shift in self.strength_shifts)


def _sigmoid(logit: float) -> float:
    if logit >= 0:
        return 1 / (1 + math.exp(-logit))
    scale = math.exp(logit)
    return scale / (1 + scale)


class StressedProvider:
    """Applies one stress case to a provider's match probabilities.

    ``logit(p') = confidence * logit(p) + shift(player1) - shift(player2)``, which
    keeps ``predict(context.swapped())`` the complement. A probability of exactly
    0 or 1 is left alone. The model version and warnings name the case, so no
    adjusted probability passes as the provider's own.
    """

    def __init__(self, provider: MatchProbabilityProvider, case: StressCase) -> None:
        self._provider = provider
        self._case = case
        self._shifts = dict(case.strength_shifts)
        self._warning = ("Stress case {!r}: probability adjusted by a declared assumption, "
                         "not by an observation".format(case.name))

    def predict(self, context: PredictionContext) -> MatchProbability:
        base = self._provider.predict(context)
        if not self._case.changes_probabilities:
            return base
        probability = base.player1_win_probability
        if 0 < probability < 1:
            logit = (self._case.confidence * math.log(probability / (1 - probability))
                     + self._shifts.get(base.player1_id, 0.0)
                     - self._shifts.get(base.player2_id, 0.0))
            probability = _sigmoid(logit)
        return replace(
            base, player1_win_probability=probability,
            model_version="{}+stress:{}".format(base.model_version, self._case.name),
            warnings=base.warnings + (self._warning,),
        )


# --- Outcome ranges -----------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class OutcomeRange(Contract):
    """The spread of one policy's event result over shared scenarios.

    Quantiles are ``(probability, value)`` rows. Payout rows need a rival field
    and a payout configuration; ``p_paid`` is the share of scenarios with any
    prize.
    """

    simulations: int
    expected_points: float
    points_se: float
    points_quantiles: tuple[tuple[float, float], ...]
    robust_alpha: float
    robust_points: float
    p_top3: float | None
    expected_payout_cents: float | None
    payout_se_cents: float | None
    p_paid: float | None
    payout_quantiles: tuple[tuple[float, float], ...] | None


def _quantiles(values: NDArray[np.float64]) -> tuple[tuple[float, float], ...]:
    found = np.quantile(values, QUANTILES)
    return tuple((q, float(v)) for q, v in zip(QUANTILES, found))


def outcome_range(
    scenarios: ScenarioSet,
    pairs: tuple[Pair, ...],
    *,
    rivals: RivalField | None = None,
    payout: PayoutConfig | None = None,
    robust_alpha: float = 0.2,
    allow_provisional: bool = False,
    register_path: str | Path | None = None,
) -> OutcomeRange:
    """Expected result, quantiles and downside of a policy on these scenarios."""
    metrics = evaluate(scenarios, pairs, rivals=rivals, payout=payout,
                       robust_alpha=robust_alpha, allow_provisional=allow_provisional,
                       register_path=register_path)
    totals = _policy_totals(scenarios, pairs)
    paid: float | None = None
    payout_rows: tuple[tuple[float, float], ...] | None = None
    if metrics.expected_payout_cents is not None:
        prizes = _check_inputs(Objective.EXPECTED_PAYOUT, scenarios, rivals, payout,
                               allow_provisional, register_path)
        scorer = _Scorer(rivals, prizes, robust_alpha, int(totals.max()))
        cents = scorer.contributions(Objective.EXPECTED_PAYOUT, totals)
        paid = float((cents > 0).mean())
        payout_rows = _quantiles(cents)
    return OutcomeRange(
        simulations=scenarios.simulations, expected_points=metrics.expected_points,
        points_se=metrics.points_se, points_quantiles=_quantiles(totals.astype(np.float64)),
        robust_alpha=float(robust_alpha), robust_points=metrics.robust_points,
        p_top3=metrics.p_top3, expected_payout_cents=metrics.expected_payout_cents,
        payout_se_cents=metrics.payout_se_cents, p_paid=paid, payout_quantiles=payout_rows,
    )


# --- Paired comparisons -------------------------------------------------------


def _contributions(objective: Objective, scenarios: ScenarioSet, rivals: RivalField | None,
                   prizes: tuple[int, ...] | None, alpha: float,
                   policies: Sequence[tuple[Pair, ...]]) -> list[NDArray[np.float64]]:
    totals = [_policy_totals(scenarios, pairs) for pairs in policies]
    scorer = _Scorer(rivals, prizes, alpha, max(int(t.max()) for t in totals))
    return [scorer.contributions(objective, t) for t in totals]


def _paired(better: NDArray[np.float64], other: NDArray[np.float64]) -> tuple[float, float]:
    diff = better - other
    runs = len(diff)
    se = float(diff.std(ddof=1) / math.sqrt(runs)) if runs > 1 else 0.0
    return float(diff.mean()), se


def _se(values: NDArray[np.float64]) -> float:
    return float(values.std(ddof=1) / math.sqrt(len(values))) if len(values) > 1 else 0.0


def _verdict(objective: Objective, gap: float, se: float) -> str:
    """The optimizer's tie rule, split by why a shortfall counts as a tie.

    ``indistinguishable``: within two paired standard errors. ``near-tie``: only
    within the 1.5-point P(top-3) materiality margin. ``worse``: neither.
    """
    if gap <= _TIE_Z * se:
        return "indistinguishable"
    if objective is Objective.P_TOP3 and gap <= _TOP3_MATERIALITY:
        return "near-tie"
    return "worse"


def _tied(objective: Objective, gap: float, se: float) -> bool:
    return _verdict(objective, gap, se) != "worse"


def _primaries(pairs: tuple[Pair, ...]) -> tuple[PlayerId, ...]:
    return tuple(sorted(p.primary.player_id for p in pairs))


# --- Stress tests -------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class RosterRank(Contract):
    """A top roster in one case; ``verdict`` is best, indistinguishable, near-tie or worse."""

    primaries: tuple[PlayerId, ...]
    objective_value: float
    verdict: str


@dataclass(frozen=True, kw_only=True)
class CaseResult(Contract):
    case: StressCase
    scenario_digest: str
    best: tuple[Pair, ...]
    top_rosters: tuple[RosterRank, ...]
    outcome: OutcomeRange
    base_pick_outcome: OutcomeRange
    base_primaries_kept: int
    base_shortfall: float
    base_shortfall_se: float
    base_holds: bool


@dataclass(frozen=True, kw_only=True)
class StressReport(Contract):
    """How the recommendation moves under declared cases, with the same search."""

    event_id: str
    objective: Objective
    simulations: int
    seed: int
    base: Recommendation
    base_outcome: OutcomeRange
    cases: tuple[CaseResult, ...]
    cases_held: int
    distinct_best_rosters: int
    method: str


def _ranks(recommendation: Recommendation) -> tuple[RosterRank, ...]:
    best = recommendation.best
    rows = [RosterRank(primaries=_primaries(best.pairs), objective_value=best.objective_value,
                       verdict="best")]
    rows.extend(RosterRank(primaries=_primaries(c.pairs), objective_value=c.objective_value,
                           verdict=_verdict(recommendation.objective, c.gap_to_best, c.gap_se))
                for c in recommendation.alternatives)
    return tuple(rows)


@dataclass(frozen=True)
class _Inputs:
    draw: Draw
    provider: MatchProbabilityProvider
    event_id: str
    kind: str
    cutoff: datetime
    objective: Objective
    withdrawal_probabilities: Mapping[PlayerId, float]
    ownership: Mapping[PlayerId, float] | None
    rivals: int | None
    payout: PayoutConfig | None
    entry: EntryState | None
    limits: SearchLimits
    rankings: tuple[RankingSnapshot, ...]
    allow_provisional: bool
    register_path: str | Path | None

    def run(self, simulations: int, seed: int, case: StressCase | None = None,
            ) -> tuple[ScenarioSet, RivalField | None, Recommendation]:
        risks = dict(self.withdrawal_probabilities)
        provider = self.provider
        shares = None if self.ownership is None else dict(self.ownership)
        if case is not None:
            risks.update(case.withdrawal_overrides)
            provider = StressedProvider(provider, case)
            if shares is not None:
                shares.update(case.ownership_overrides)
        scenarios = build_scenarios(
            self.draw, provider, kind=self.kind, cutoff=self.cutoff, simulations=simulations,
            seed=seed, withdrawal_probabilities=risks or None, rankings=self.rankings,
            allow_provisional=self.allow_provisional, register_path=self.register_path)
        field = None
        if shares is not None and self.rivals is not None:
            field = sample_rival_field(scenarios, shares, rivals=self.rivals, seed=seed)
        recommendation = optimize(
            scenarios, self.draw, self.event_id, objective=self.objective, entry=self.entry,
            rivals=field, payout=self.payout if field is not None else None,
            limits=self.limits, allow_provisional=self.allow_provisional,
            register_path=self.register_path)
        return scenarios, field, recommendation

    def prizes(self, scenarios: ScenarioSet, field: RivalField | None) -> tuple[int, ...] | None:
        payout = self.payout if field is not None else None
        return _check_inputs(self.objective, scenarios, field, payout,
                             self.allow_provisional, self.register_path)

    def outcome(self, scenarios: ScenarioSet, field: RivalField | None,
                pairs: tuple[Pair, ...]) -> OutcomeRange:
        return outcome_range(scenarios, pairs, rivals=field,
                             payout=self.payout if field is not None else None,
                             robust_alpha=self.limits.robust_alpha,
                             allow_provisional=self.allow_provisional,
                             register_path=self.register_path)


def _inputs(draw: Draw, provider: MatchProbabilityProvider, event_id: str, *, kind: str,
            cutoff: datetime, objective: Objective,
            withdrawal_probabilities: Mapping[PlayerId, float] | None,
            ownership: Mapping[PlayerId, float] | None, rivals: int | None,
            payout: PayoutConfig | None, entry: EntryState | None,
            limits: SearchLimits | None, rankings: tuple[RankingSnapshot, ...],
            allow_provisional: bool, register_path: str | Path | None) -> _Inputs:
    _gate(allow_provisional, register_path)
    if not isinstance(objective, Objective):
        raise ValueError("Unknown optimization objective")
    if (ownership is None) != (rivals is None):
        raise ValueError("Ownership and a rival count must be given together")
    if rivals is not None and (type(rivals) is not int or rivals < 1):
        raise ValueError("Rival count must be a positive integer")
    return _Inputs(
        draw=draw, provider=provider, event_id=event_id, kind=kind, cutoff=cutoff,
        objective=objective, withdrawal_probabilities=dict(withdrawal_probabilities or {}),
        ownership=None if ownership is None else dict(ownership), rivals=rivals,
        payout=payout, entry=entry, limits=limits or SearchLimits(), rankings=rankings,
        allow_provisional=allow_provisional, register_path=register_path)


def stress_test(
    draw: Draw,
    provider: MatchProbabilityProvider,
    event_id: str,
    *,
    kind: str,
    cutoff: datetime,
    simulations: int,
    seed: int,
    objective: Objective,
    cases: Sequence[StressCase],
    withdrawal_probabilities: Mapping[PlayerId, float] | None = None,
    ownership: Mapping[PlayerId, float] | None = None,
    rivals: int | None = None,
    payout: PayoutConfig | None = None,
    entry: EntryState | None = None,
    limits: SearchLimits | None = None,
    rankings: tuple[RankingSnapshot, ...] = (),
    allow_provisional: bool = False,
    register_path: str | Path | None = None,
) -> StressReport:
    """Re-run one event's search under each declared case and compare with the base.

    Rival fields come from ``sample_rival_field`` on each case's scenarios, with
    the base seed. ``base_holds`` is true when the base pick is the case's best
    or within the optimizer's tie rule of it on the case's scenarios.
    """
    inputs = _inputs(draw, provider, event_id, kind=kind, cutoff=cutoff, objective=objective,
                     withdrawal_probabilities=withdrawal_probabilities, ownership=ownership,
                     rivals=rivals, payout=payout, entry=entry, limits=limits,
                     rankings=rankings, allow_provisional=allow_provisional,
                     register_path=register_path)
    names = [case.name for case in cases]
    if any(not isinstance(case, StressCase) for case in cases) or len(set(names)) != len(names):
        raise ValueError("Stress cases must be StressCase records with distinct names")
    entrants = {slot.player_id for slot in draw.slots if slot.player_id is not None}
    for case in cases:
        listed = case.strength_shifts + case.withdrawal_overrides + case.ownership_overrides
        if any(player not in entrants for player, _ in listed):
            raise ValueError("Stress case {!r} names a player outside the draw".format(case.name))
        if case.ownership_overrides and inputs.ownership is None:
            raise ValueError("Stress case {!r} changes ownership but no ownership input was "
                             "given".format(case.name))
    scenarios, field, base = inputs.run(simulations, seed)
    base_pairs = base.best.pairs
    base_set = set(_primaries(base_pairs))
    results = []
    for case in cases:
        case_scenarios, case_field, found = inputs.run(simulations, seed, case)
        prizes = inputs.prizes(case_scenarios, case_field)
        best, kept = _contributions(objective, case_scenarios, case_field, prizes,
                                    inputs.limits.robust_alpha, (found.best.pairs, base_pairs))
        shortfall, shortfall_se = _paired(best, kept)
        results.append(CaseResult(
            case=case, scenario_digest=case_scenarios.digest, best=found.best.pairs,
            top_rosters=_ranks(found),
            outcome=inputs.outcome(case_scenarios, case_field, found.best.pairs),
            base_pick_outcome=inputs.outcome(case_scenarios, case_field, base_pairs),
            base_primaries_kept=len(base_set & set(_primaries(found.best.pairs))),
            base_shortfall=shortfall, base_shortfall_se=shortfall_se,
            base_holds=_tied(objective, shortfall, shortfall_se),
        ))
    rosters = {_primaries(base_pairs)} | {_primaries(r.best) for r in results}
    return StressReport(
        event_id=event_id, objective=objective, simulations=simulations, seed=seed,
        base=base, base_outcome=inputs.outcome(scenarios, field, base_pairs),
        cases=tuple(results), cases_held=sum(r.base_holds for r in results),
        distinct_best_rosters=len(rosters), method=_STRESS_METHOD,
    )


# --- Convergence --------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class ConvergenceRun(Contract):
    simulations: int
    seed: int
    best: tuple[Pair, ...]
    in_sample_value: float
    in_sample_se: float
    holdout_value: float
    holdout_se: float


@dataclass(frozen=True, kw_only=True)
class ConvergenceLevel(Contract):
    """Agreement across seeds at one scenario count.

    ``modal_share`` is the share of seeds that picked the most common primary
    roster; ``value_spread`` is the standard deviation of the in-sample best
    values across seeds; ``mean_optimism`` is the in-sample value minus the
    holdout value of the same pick, averaged over seeds.
    """

    simulations: int
    seeds: int
    distinct_best_rosters: int
    modal_share: float
    value_spread: float
    mean_se: float
    mean_optimism: float


@dataclass(frozen=True, kw_only=True)
class Contender(Contract):
    """A pick from any run, scored on the holdout.

    ``verdict`` is leader, indistinguishable, near-tie (P(top-3) materiality
    only) or worse.
    """

    pairs: tuple[Pair, ...]
    picked_by: int
    holdout_value: float
    gap_to_leader: float
    gap_se: float
    verdict: str


@dataclass(frozen=True, kw_only=True)
class ConvergenceReport(Contract):
    event_id: str
    objective: Objective
    holdout_seed: int
    holdout_simulations: int
    runs: tuple[ConvergenceRun, ...]
    levels: tuple[ConvergenceLevel, ...]
    contenders: tuple[Contender, ...]
    method: str


def convergence(
    draw: Draw,
    provider: MatchProbabilityProvider,
    event_id: str,
    *,
    kind: str,
    cutoff: datetime,
    simulations: Sequence[int],
    seeds: Sequence[int],
    holdout_simulations: int,
    holdout_seed: int,
    objective: Objective,
    withdrawal_probabilities: Mapping[PlayerId, float] | None = None,
    ownership: Mapping[PlayerId, float] | None = None,
    rivals: int | None = None,
    payout: PayoutConfig | None = None,
    entry: EntryState | None = None,
    limits: SearchLimits | None = None,
    rankings: tuple[RankingSnapshot, ...] = (),
    allow_provisional: bool = False,
    register_path: str | Path | None = None,
) -> ConvergenceReport:
    """Measure how the pick and its value move with the scenario seed and count."""
    inputs = _inputs(draw, provider, event_id, kind=kind, cutoff=cutoff, objective=objective,
                     withdrawal_probabilities=withdrawal_probabilities, ownership=ownership,
                     rivals=rivals, payout=payout, entry=entry, limits=limits,
                     rankings=rankings, allow_provisional=allow_provisional,
                     register_path=register_path)
    sizes, seed_list = list(simulations), list(seeds)
    if (not sizes or not seed_list or len(set(sizes)) != len(sizes)
            or len(set(seed_list)) != len(seed_list)
            or any(type(n) is not int or n < 2 for n in sizes + [holdout_simulations])
            or any(type(s) is not int or s < 0 for s in seed_list + [holdout_seed])):
        raise ValueError("Convergence needs distinct scenario counts of at least 2 and "
                         "distinct non-negative integer seeds")
    if holdout_seed in seed_list:
        raise ValueError("The holdout seed must differ from every search seed")
    holdout = build_scenarios(
        draw, provider, kind=kind, cutoff=cutoff, simulations=holdout_simulations,
        seed=holdout_seed, withdrawal_probabilities=inputs.withdrawal_probabilities or None,
        rankings=rankings, allow_provisional=allow_provisional, register_path=register_path)
    holdout_field = None
    if inputs.ownership is not None and rivals is not None:
        holdout_field = sample_rival_field(holdout, inputs.ownership, rivals=rivals,
                                           seed=holdout_seed)
    prizes = inputs.prizes(holdout, holdout_field)

    picks: list[tuple[int, int, Recommendation]] = []
    in_sample: dict[tuple[int, int], NDArray[np.float64]] = {}
    for size in sizes:
        for seed in seed_list:
            sample, field, found = inputs.run(size, seed)
            picks.append((size, seed, found))
            in_sample[size, seed], = _contributions(
                objective, sample, field, inputs.prizes(sample, field),
                inputs.limits.robust_alpha, (found.best.pairs,))
    policies = list(dict.fromkeys(found.best.pairs for _, _, found in picks))
    scored = dict(zip(policies, _contributions(objective, holdout, holdout_field, prizes,
                                               inputs.limits.robust_alpha, policies)))
    runs = []
    for size, seed, found in picks:
        held, own = scored[found.best.pairs], in_sample[size, seed]
        runs.append(ConvergenceRun(
            simulations=size, seed=seed, best=found.best.pairs,
            in_sample_value=float(own.mean()), in_sample_se=_se(own),
            holdout_value=float(held.mean()), holdout_se=_se(held)))
    levels = []
    for size in sizes:
        level = [r for r in runs if r.simulations == size]
        counts = Counter(_primaries(r.best) for r in level)
        values = np.array([r.in_sample_value for r in level], dtype=np.float64)
        levels.append(ConvergenceLevel(
            simulations=size, seeds=len(level), distinct_best_rosters=len(counts),
            modal_share=max(counts.values()) / len(level),
            value_spread=float(values.std(ddof=1)) if len(level) > 1 else 0.0,
            mean_se=float(np.mean([r.in_sample_se for r in level])),
            mean_optimism=float(np.mean([r.in_sample_value - r.holdout_value for r in level])),
        ))
    picked = Counter(found.best.pairs for _, _, found in picks)
    leader = max(policies, key=lambda p: (float(scored[p].mean()), picked[p]))
    contenders = []
    for pairs in sorted(policies, key=lambda p: -float(scored[p].mean())):
        gap, gap_se = _paired(scored[leader], scored[pairs])
        verdict = "leader" if pairs == leader else _verdict(objective, gap, gap_se)
        contenders.append(Contender(
            pairs=pairs, picked_by=picked[pairs], holdout_value=float(scored[pairs].mean()),
            gap_to_leader=gap, gap_se=gap_se, verdict=verdict))
    return ConvergenceReport(
        event_id=event_id, objective=objective, holdout_seed=holdout_seed,
        holdout_simulations=holdout_simulations, runs=tuple(runs), levels=tuple(levels),
        contenders=tuple(contenders), method=_CONVERGENCE_METHOD)


# --- What may be claimed ------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class OptimumClaim(Contract):
    """Whether a single best roster can be claimed, with the reasons it cannot."""

    single_best_supported: bool
    statement: str
    reasons: tuple[str, ...]
    checks: tuple[str, ...]


def optimum_claim(
    recommendation: Recommendation,
    *,
    stress: StressReport | None = None,
    convergence: ConvergenceReport | None = None,
) -> OptimumClaim:
    """State what the search and the optional stress and convergence checks support.

    A single best roster is claimed only when the search is exhaustive or its
    measured gap is zero, every returned alternative was tie-checked and none
    ties it, and every check that was run keeps it. A stress report must be
    built around this exact pick. Even a supported claim is limited to these
    scenarios and assumptions.
    """
    for report in (stress, convergence):
        if report is not None and (report.event_id != recommendation.event_id
                                   or report.objective is not recommendation.objective):
            raise ValueError("Stress and convergence reports must cover the same event "
                             "and objective")
    pick = recommendation.best.pairs
    if stress is not None and stress.base.best.pairs != pick:
        raise ValueError("The stress report tested a different pick than this recommendation")
    reasons: list[str] = []
    checks = ["search", "ties"]
    search = recommendation.search
    if not search.exhaustive:
        if search.optimality_gap is None:
            reasons.append("The search is heuristic and its gap to the best policy on these "
                           "scenarios is not measured.")
        elif search.optimality_gap > 0:
            reasons.append("The search is heuristic; a better policy on these scenarios could "
                           "score up to {:.4g} more ({}).".format(
                               search.optimality_gap, search.gap_basis.rstrip(".")))
    ties = len(recommendation.near_ties)
    if ties:
        reasons.append("{} alternative roster{} the best under the stated tie rule on these "
                       "scenarios.".format(ties, " ties" if ties == 1 else "s tie"))
    if len(recommendation.alternatives) >= search.limits.alternatives:
        reasons.append("Only the top {} alternative rosters were tie-checked, so a tie "
                       "beyond them is not ruled out; raise the alternatives limit to "
                       "cover them all.".format(search.limits.alternatives))
    if stress is not None:
        checks.append("stress")
        broken = [r.case.name for r in stress.cases if not r.base_holds]
        if broken:
            reasons.append("The pick is beaten beyond the tie rule under stress "
                           "case{}: {}.".format("" if len(broken) == 1 else "s",
                                                ", ".join(broken)))
    if convergence is not None:
        checks.append("convergence")
        own = next((c for c in convergence.contenders if c.pairs == pick), None)
        if own is None:
            reasons.append("No convergence run picked this roster.")
        elif own.verdict == "worse":
            reasons.append("The holdout scenarios rank this pick below another run's pick "
                           "beyond the tie rule.")
        close = [c for c in convergence.contenders if c.verdict != "worse"]
        if len(close) > 1:
            reasons.append("{} picks from different seeds or scenario counts tie on the "
                           "holdout scenarios under the stated tie rule.".format(len(close)))
        final = max(convergence.levels, key=lambda level: level.simulations)
        if final.distinct_best_rosters > 1:
            reasons.append("At {} scenarios, {} seeds pick {} different "
                           "rosters.".format(final.simulations, final.seeds,
                                             final.distinct_best_rosters))
    if reasons:
        statement = "No single optimum is claimed. " + " ".join(reasons)
    else:
        statement = ("Single best roster on these scenarios ({} checked), conditional on the "
                     "provider, withdrawal and ownership assumptions; an estimate, not a "
                     "guarantee.".format(", ".join(checks)))
    return OptimumClaim(single_best_supported=not reasons, statement=statement,
                        reasons=tuple(reasons), checks=tuple(checks))
