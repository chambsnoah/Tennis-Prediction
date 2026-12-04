"""Synthetic end-to-end pool workflow for issue #32; invented players and entries only.

One season runs three events in order: the US Open (Slam), Shanghai (seven-round
Masters) and Paris (six-round Masters). Each event goes through the same steps:

  released draw and first-day rankings
    -> seeded scenarios (with withdrawal risk) and a legal five-pair search
    -> submission and acceptance in the season ledger
    -> a primary withdraws before playing, adjudication activates its substitute
    -> canonical scoring of the finished bracket
    -> audited event points and tie-shared event payouts

Earlier events are preloaded so that the remaining-season limits bind. The Slam
top-four bank is empty and one player has used all five of his uses. Three
identical entries tie across the paid boundary at every event. Each decision is
reproduced from the finished ledger replayed at its own cutoff. Nothing here
reads a workbook, real draws or real results.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import itertools
import warnings

import numpy as np
import pytest

from tennis_api.models.canonical import (
    Coverage, Draw, DrawSlot, EntryKind, Event, EventId, Match, MatchId, MatchProbability,
    MatchStatus, PlayerId, Provenance, RankingSnapshot, Surface, Tour,
)
from tennis_pool.ledger import (
    Accepted, Band, EntryState, EventPoints, EventTerms, LedgerRecord, Missed, Pair,
    SeasonLedger, Selection, Submitted,
)
from tennis_pool.optimizer import (
    Objective, Recommendation, ScenarioSet, SearchLimits, build_scenarios, optimize,
)
from tennis_pool.payouts import ScheduleOverride, event_payouts, payout_config
from tennis_pool.results import TournamentScore, score_tournament
from tennis_pool.rules import ProvisionalRulesWarning
from tennis_pool.season import FutureEvent, PlanningParameters, Prospect, plan_event
from tennis_pool.substitutions import (
    Participation, SlotOutcome, Withdrawal, activation_payload, adjudicate, seed_band,
    validate_roster,
)


START = datetime(2026, 1, 1, tzinfo=timezone.utc)
OWN = "entry:own"
CLONES = (OWN, "entry:twin1", "entry:twin2")      # identical sheets: a three-way tie
WEAK = ("entry:weak1", "entry:weak2")
LATE = "entry:late"                               # misses the US Open deadline
ENTRIES = CLONES + WEAK + (LATE,)
AUTHORITY = "synthetic commissioner"
LIMITS = SearchLimits()

# kind -> (slots, seeds, seeds with byes, best of, rounds)
FORMATS = {"gs": (128, 32, 0, 5, 7), "m7": (128, 32, 32, 3, 7), "m6": (64, 16, 8, 3, 6)}

# (event, kind, deadline): played in this order.
WORKFLOW = (
    ("us_open", "gs", date(2026, 8, 30)),
    ("shanghai", "m7", date(2026, 10, 1)),
    ("paris", "m6", date(2026, 10, 26)),
)

# Earlier sheets of the three identical entries. Player 2 reaches five uses, and the
# Slam top-four bank (four tokens) is spent at the Australian Open and Roland-Garros.
PRELOAD = (
    ("australian_open", "gs", date(2026, 1, 17), (1, 2, 5, 9, 40)),
    ("indian_wells", "m7", date(2026, 3, 4), (2, 6, 10, 17, 41)),
    ("miami", "m7", date(2026, 3, 18), (2, 6, 10, 18, 42)),
    ("monte_carlo", "m6", date(2026, 4, 4), (2, 7, 11, 19, 43)),
    ("madrid", "m7", date(2026, 4, 22), (2, 7, 11, 19, 44)),
    ("roland_garros", "gs", date(2026, 5, 23), (3, 4, 6, 12, 45)),
)
EXHAUSTED = PlayerId("atp:p2")


@pytest.fixture(autouse=True)
def quiet_provisional_rules():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ProvisionalRulesWarning)
        yield


def pid(number):
    return PlayerId(f"atp:p{number}")


def number(player):
    return int(player.split("p")[-1])


def evidence(at, key="synthetic"):
    return Provenance(source="synthetic", source_version="e2e-v1", source_record_id=key,
                      observed_at=at, available_at=at, ingested_at=at)


def deadline_of(day):
    return datetime.combine(day, time(12), tzinfo=timezone.utc)


def band_for(player, kind):
    seeds = FORMATS[kind][1]
    return seed_band(number(player) if number(player) <= seeds else None)


def selection(player, kind):
    return Selection(player_id=player, band=band_for(player, kind))


# --- synthetic draws, provider and finished brackets ---------------------------------


def seeding_order(count):
    """Bracket order of the seeds: 1 and 2 can meet only in the final."""
    order = [1]
    while len(order) < count:
        mirror = 2 * len(order) + 1
        order = [seed for top in order for seed in (top, mirror - top)]
    return order


def make_draw(event_id, kind, released):
    """Player N is ranked N and seeded N within the format's seed count.

    Each seed heads a four-slot section: [seed, bye or unseeded, unseeded, unseeded].
    """
    size, seeds, byes, best_of, rounds = FORMATS[kind]
    unseeded = itertools.count(seeds + 1)
    players = []
    for seed in seeding_order(seeds):
        second = None if seed <= byes else pid(next(unseeded))
        players += [pid(seed), second, pid(next(unseeded)), pid(next(unseeded))]
    assert len(players) == size
    start = released.date() + timedelta(days=3)       # the day after the deadline
    event = Event(event_id=EventId(f"test:{event_id}"), name=f"Synthetic {event_id}",
                  tour=Tour.ATP, start_date=start, end_date=start + timedelta(days=13),
                  surface=Surface.HARD, best_of=best_of, round_count=rounds,
                  level="grand_slam" if kind == "gs" else "masters",
                  provenance=evidence(released, f"{event_id}:draw"))
    slots = tuple(
        DrawSlot(position=i, kind=EntryKind.BYE, player_id=None) if player is None else
        DrawSlot(position=i, kind=EntryKind.PLAYER, player_id=player,
                 seed=number(player) if number(player) <= seeds else None)
        for i, player in enumerate(players, start=1))
    return Draw(event=event, slots=slots, provenance=evidence(released, f"{event_id}:draw"))


def first_day_rankings(draw, released):
    return tuple(
        RankingSnapshot(player_id=s.player_id, tour=Tour.ATP,
                        ranking_date=released.date(),
                        rank=number(s.player_id), points=None,
                        provenance=evidence(released, f"rank:{s.player_id}"))
        for s in draw.slots if s.player_id is not None)


class Provider:
    """Uncalibrated synthetic probabilities: the better-ranked player wins 65%."""

    def predict(self, context):
        stronger = number(context.player1_id) < number(context.player2_id)
        return MatchProbability(
            player1_id=context.player1_id, player2_id=context.player2_id,
            player1_win_probability=0.65 if stronger else 0.35, model_version="synthetic-e2e",
            calibration_version=None, cutoff=context.cutoff, context_digest=context.digest,
            coverage=Coverage(observed=(), missing=("form",)),
            warnings=("synthetic uncalibrated probability",),
            includes_availability_risk=False,
        )


def finished_matches(draw, *, withdrawn, upset):
    """The better-ranked player wins every played match, with two exceptions.

    ``withdrawn`` loses his first match by walkover before playing. ``upset``
    loses his first played match to a worse-ranked opponent.
    """
    event = draw.event
    active = [slot.player_id for slot in draw.slots]
    matches = []
    for round_number in range(1, event.round_count + 1):
        played_on = datetime.combine(event.start_date + timedelta(days=round_number),
                                     time(12), tzinfo=timezone.utc)
        winners = []
        for first, second in zip(active[::2], active[1::2]):
            if first is None or second is None:
                winners.append(first or second)
                continue
            status, withdrew = MatchStatus.COMPLETED, None
            if withdrawn in (first, second):
                status, withdrew = MatchStatus.WALKOVER, withdrawn
                winner = second if first == withdrawn else first
            elif upset in (first, second):
                winner = second if first == upset else first
            else:
                winner = min(first, second, key=number)
            matches.append(Match(
                match_id=MatchId(f"{event.event_id}_r{round_number}_{len(matches)}"),
                event_id=event.event_id, tour=Tour.ATP, player1_id=first, player2_id=second,
                surface=event.surface, best_of=event.best_of, round_number=round_number,
                occurred_at=played_on, status=status, winner_id=winner, score=None,
                provenance=evidence(played_on, f"{event.event_id}:result:{len(matches)}"),
                withdrawn_player_id=withdrew,
            ))
            winners.append(winner)
        active = winners
    return tuple(matches)


# --- ledger helpers ---------------------------------------------------------------------


def record(entry, event_id, key, payload, at):
    return LedgerRecord(record_id=f"{entry}:{event_id}:{key}", entry_id=entry,
                        event_id=event_id, effective_at=at,
                        evidence=evidence(at, f"{entry}:{event_id}:{key}"), payload=payload)


def submit(entry, event_id, pairs, deadline):
    submission = record(entry, event_id, "s", Submitted(
        picks=pairs, submitted_at=deadline - timedelta(hours=3), excel=True),
        deadline - timedelta(hours=3))
    acceptance = record(entry, event_id, "a", Accepted(
        submission_id=submission.record_id, approved_by=AUTHORITY),
        deadline - timedelta(hours=2))
    return submission, acceptance


def season_ledger():
    calendar = tuple(
        EventTerms(event_id=event_id, deadline=deadline_of(day),
                   provenance=evidence(START, f"terms:{event_id}"))
        for event_id, _, day, *_ in PRELOAD + WORKFLOW)
    ledger = SeasonLedger.create(calendar, allow_provisional=True)
    for event_id, kind, day, picks in PRELOAD:
        pairs = tuple(Pair(primary=selection(pid(n), kind)) for n in picks)
        for entry in CLONES:
            ledger = ledger.append(*submit(entry, event_id, pairs, deadline_of(day)))
    return ledger


def state_of(snapshot, entry):
    return next((e for e in snapshot.entries if e.entry_id == entry),
                EntryState(entry_id=entry, slam=(4, 4, 4, 4), masters=(9, 9, 9, 7), usage=()))


def every_selection(recommendation):
    for candidate in (recommendation.best,) + recommendation.alternatives:
        for pair in candidate.pairs:
            yield pair.primary
            if pair.substitute is not None:
                yield pair.substitute


def bottom_unseeded(draw, count, skip=0):
    """A deliberately weak sheet: the worst-ranked unseeded entrants."""
    unseeded = sorted((s.player_id for s in draw.slots
                       if s.player_id is not None and s.seed is None), key=number)
    return tuple(unseeded[::-1][skip:skip + count])


# --- the season --------------------------------------------------------------------------


@dataclass
class Decision:
    event_id: str
    kind: str
    cutoff: datetime
    draw: Draw
    scenarios: ScenarioSet
    entry: EntryState
    recommendation: Recommendation
    score: TournamentScore
    withdrawn: PlayerId
    activated: PlayerId
    upset: PlayerId
    payouts: dict[str, int]
    excluded: tuple[str, ...]
    points: dict[str, int]


def payout_schedule():
    override = ScheduleOverride(
        version="e2e-1", participants=len(ENTRIES), event_prizes_cents=(200, 100),
        sixth_prize_cents=0, approved_by=AUTHORITY, source="synthetic announcement",
        announced_at=START)
    return payout_config(len(ENTRIES), override=override, allow_provisional=True)


def run_event(ledger, event_id, kind, day, index):
    deadline = deadline_of(day)
    released = deadline - timedelta(days=2)
    cutoff = deadline - timedelta(hours=4)
    draw = make_draw(event_id, kind, released)
    rankings = first_day_rankings(draw, released)
    scenarios = build_scenarios(
        draw, Provider(), kind=kind, cutoff=cutoff, simulations=300, seed=index,
        withdrawal_probabilities={pid(5): 0.3, pid(9): 0.2}, rankings=rankings,
        allow_provisional=True)

    entry = state_of(ledger.replay(cutoff), OWN)
    recommendation = optimize(scenarios, draw, event_id, objective=Objective.EXPECTED_POINTS,
                              entry=entry, limits=LIMITS, allow_provisional=True)
    pairs = recommendation.best.pairs
    check = validate_roster(pairs, draw, event_id, entry, allow_provisional=True)
    assert check.legal, check.problems

    # Every entry's sheet reaches the ledger before the deadline; LATE misses the first.
    records = [r for entry_id in CLONES for r in submit(entry_id, event_id, pairs, deadline)]
    for offset, entry_id in enumerate(WEAK):
        weak = tuple(Pair(primary=selection(p, kind))
                     for p in bottom_unseeded(draw, 5, skip=5 * offset))
        records += submit(entry_id, event_id, weak, deadline)
    if index == 0:
        assigned = tuple(selection(pid(n), kind) for n in (1, 5, 9, 17, 33))
        records.append(record(LATE, event_id, "m", Missed(
            assignments=assigned, approved_by=AUTHORITY), deadline + timedelta(hours=1)))
    else:
        late = tuple(Pair(primary=selection(p, kind)) for p in bottom_unseeded(draw, 5, 10))
        records += submit(LATE, event_id, late, deadline)
    ledger = ledger.append(*records)

    # The first protected primary withdraws after the deadline, before his first match.
    protected = next(pair for pair in pairs if pair.substitute is not None)
    withdrawn, substitute = protected.primary.player_id, protected.substitute.player_id
    upset = next(p for p in (pid(9), pid(10), pid(11))
                 if p not in {withdrawn, substitute})
    matches = finished_matches(draw, withdrawn=withdrawn, upset=upset)
    play = datetime.combine(draw.event.start_date, time(0), tzinfo=timezone.utc)
    decided = adjudicate(
        pairs,
        (Withdrawal(player_id=withdrawn, withdrawn_at=deadline + timedelta(hours=6),
                    provenance=evidence(deadline + timedelta(hours=6), f"{event_id}:wd")),),
        (Participation(player_id=withdrawn, first_at=None, checked_through=play,
                       provenance=evidence(play, f"{event_id}:idle")),),
        as_of=play + timedelta(hours=1), allow_provisional=True)
    outcomes = {slot.primary_id: slot.outcome for slot in decided.slots}
    assert outcomes[withdrawn] is SlotOutcome.ACTIVATED
    assert all(outcome is SlotOutcome.PRIMARY
               for player, outcome in outcomes.items() if player != withdrawn)
    activations = []
    for entry_id in CLONES:
        payload = activation_payload(
            decided, acceptance_id=f"{entry_id}:{event_id}:a",
            submission_id=f"{entry_id}:{event_id}:s", approved_by=AUTHORITY)
        activations.append(record(entry_id, event_id, "act", payload, play + timedelta(hours=2)))
    ledger = ledger.append(*activations)

    # Canonical scoring of the finished bracket, then audited points per accounted roster.
    score = score_tournament(draw, matches, rankings, kind, allow_provisional=True)
    totals = {p.player_id: p.total for p in score.players}
    finished = deadline + timedelta(days=16)
    snapshot = ledger.replay(finished)
    states = {s.entry_id: s for s in snapshot.events if s.event_id == event_id}
    points = {entry_id: sum(totals[s.player_id] for s in state.selections)
              for entry_id, state in states.items()}
    ledger = ledger.append(*(
        record(entry_id, event_id, "pts", EventPoints(
            points=points[entry_id], accounting_digest=states[entry_id].accounting_digest),
            finished)
        for entry_id in ENTRIES))

    table = event_payouts(ledger.replay(finished + timedelta(hours=1)), event_id,
                          payout_schedule(), allow_provisional=True)
    decision = Decision(
        event_id=event_id, kind=kind, cutoff=cutoff, draw=draw, scenarios=scenarios,
        entry=entry, recommendation=recommendation, score=score, withdrawn=withdrawn,
        activated=substitute, upset=upset,
        payouts={a.entry_id: a.payout_cents for a in table.awards}, excluded=table.excluded,
        points=points)
    return ledger, decision


@pytest.fixture(scope="module")
def season():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", ProvisionalRulesWarning)
        ledger = season_ledger()
        decisions = []
        for index, (event_id, kind, day) in enumerate(WORKFLOW):
            ledger, decision = run_event(ledger, event_id, kind, day, index)
            decisions.append(decision)
    return ledger, tuple(decisions)


# --- the checks ----------------------------------------------------------------------


def test_each_format_runs_through_its_own_scoring_table(season):
    _, decisions = season
    assert [(d.event_id, d.kind) for d in decisions] == [
        ("us_open", "gs"), ("shanghai", "m7"), ("paris", "m6")]
    champion = {"gs": 200, "m7": 100, "m6": 100}
    for decision in decisions:
        assert decision.scenarios.assumptions.kind == decision.kind
        assert decision.score.kind == decision.kind
        scores = {p.player_id: p for p in decision.score.players}
        # The best-ranked player who neither withdrew nor was upset wins the title.
        winner = min((p for p in scores if p not in (decision.withdrawn, decision.upset)),
                     key=number)
        assert scores[winner].lost_in_round is None
        assert scores[winner].atp == champion[decision.kind]
        assert {p.lost_in_round for p in scores.values()} >= set(
            range(1, decision.draw.event.round_count + 1))
        # The upset loser's conqueror earned a played-win bonus over a better seed.
        conqueror = scores[decision.upset].beaten_by
        assert conqueror is not None and scores[conqueror].bonus > 0


def test_every_sheet_is_legal_and_its_search_is_disclosed(season):
    _, decisions = season
    for decision in decisions:
        recommendation = decision.recommendation
        for candidate in (recommendation.best,) + recommendation.alternatives:
            check = validate_roster(candidate.pairs, decision.draw, decision.event_id,
                                    decision.entry, allow_provisional=True)
            assert check.legal, (decision.event_id, check.problems)
        search = recommendation.search
        assert search.limits == LIMITS and search.method and search.gap_basis
        assert search.eligible_players == len(decision.scenarios.player_ids) - 1  # p2 is spent
        if search.exhaustive:
            assert search.exhaustive_policies and search.optimality_gap is not None
        if search.upper_bound is not None:
            assert search.upper_bound >= recommendation.best.metrics.expected_points - 1e-9
        assert recommendation.assumptions.scenarios == decision.scenarios.assumptions
        assert recommendation.best.metrics.points_se > 0


def test_remaining_season_limits_bind_every_later_decision(season):
    ledger, decisions = season
    us_open = decisions[0]
    assert us_open.entry.slam[0] == 0
    # The top-four seeds dominate a Slam's expected points, yet none can be picked.
    assert all(s.band is not Band.TOP4 for s in every_selection(us_open.recommendation))
    for decision in decisions:
        assert dict(decision.entry.usage)[EXHAUSTED] == 5
        assert EXHAUSTED not in {s.player_id for s in every_selection(decision.recommendation)}
    final = state_of(ledger.replay(deadline_of(date(2026, 12, 1))), OWN)
    assert dict(final.usage)[EXHAUSTED] == 5
    assert max(dict(final.usage).values()) <= 5 and min(final.slam + final.masters) >= 0


def test_a_pre_participation_withdrawal_activates_its_substitute_once(season):
    ledger, decisions = season
    snapshot = ledger.replay(deadline_of(date(2026, 12, 1)))
    for decision in decisions:
        scores = {p.player_id: p for p in decision.score.players}
        assert scores[decision.withdrawn].withdrew_before_participation
        assert scores[decision.withdrawn].total == 0
        state = next(s for s in snapshot.events
                     if (s.entry_id, s.event_id) == (OWN, decision.event_id))
        chosen = {s.player_id for s in state.selections}
        assert decision.activated in chosen and decision.withdrawn not in chosen
        # Points follow the accounted roster: the substitute's score replaces the primary's.
        expected = sum(
            scores[pair.substitute.player_id if pair.primary.player_id == decision.withdrawn
                   else pair.primary.player_id].total
            for pair in decision.recommendation.best.pairs)
        assert decision.points[OWN] == expected == state.season_points
        # The activation refunds the primary's use and charges the substitute's, once.
        before = dict(decision.entry.usage)
        after = dict(state_of(ledger.replay(decision.cutoff + timedelta(days=1)), OWN).usage)
        assert after.get(decision.withdrawn, 0) == before.get(decision.withdrawn, 0)
        assert after[decision.activated] == before.get(decision.activated, 0) + 1
        assert sum(after.values()) == sum(before.values()) + 5


def test_ties_share_prizes_across_the_paid_boundary(season):
    _, decisions = season
    for decision in decisions:
        top = decision.points[OWN]
        assert {decision.points[e] for e in CLONES} == {top}
        rivals = [e for e in WEAK + (LATE,) if e not in decision.excluded]
        assert all(decision.points[e] < top for e in rivals)       # fixture sanity
        # Three entries share places one to three: (200 + 100 + 0) / 3 each.
        assert {decision.payouts[e] for e in CLONES} == {100}
        assert all(decision.payouts[e] == 0 for e in rivals)
        assert sum(decision.payouts.values()) == 300


def test_a_random_assignment_scores_for_the_season_but_not_the_event(season):
    ledger, decisions = season
    us_open = decisions[0]
    assert us_open.excluded == (LATE,) and LATE not in us_open.payouts
    assert us_open.points[LATE] > 0
    snapshot = ledger.replay(deadline_of(date(2026, 12, 1)))
    entries = {e.entry_id: e for e in snapshot.entries}
    for entry_id in ENTRIES:
        entry = entries[entry_id]
        assert entry.season_points == sum(d.points[entry_id] for d in decisions) + (
            entry.submission_bonus)
    # Nine accepted Excel sheets earn the once-only bonus; three, or a missed event, do not.
    assert {entries[e].submission_bonus for e in CLONES} == {250}
    assert {entries[e].submission_bonus for e in WEAK + (LATE,)} == {0}


def test_each_decision_replays_from_its_own_cutoff_without_later_information(season):
    ledger, decisions = season
    for index, decision in enumerate(decisions):
        snapshot = ledger.replay(decision.cutoff)
        assert state_of(snapshot, OWN) == decision.entry
        later = {event_id for event_id, _, _ in WORKFLOW[index:]}
        assert not any(s.event_id in later for s in snapshot.events)
        again = optimize(decision.scenarios, decision.draw, decision.event_id,
                         objective=Objective.EXPECTED_POINTS, entry=state_of(snapshot, OWN),
                         limits=LIMITS, allow_provisional=True)
        assert again.best.pairs == decision.recommendation.best.pairs


def test_season_planning_prices_the_remaining_bank_at_the_middle_event(season):
    ledger, decisions = season
    shanghai = decisions[1]
    terms = next(t for t in ledger.events if t.event_id == "shanghai")
    prospects = tuple(
        Prospect(player_id=pid(n), entry_probability=0.9, rank=float(n),
                 mean_points=float(max(1, 120 // n)))
        for n in range(1, 57))
    paris = FutureEvent(event_id="paris", available_at=shanghai.cutoff - timedelta(days=1),
                        prospects=prospects)
    plan = plan_event(
        shanghai.scenarios, shanghai.draw, terms, cutoff=shanghai.cutoff,
        entry=shanghai.entry, calendar=ledger.events, future=(paris,), seed=3,
        parameters=PlanningParameters(planning_worlds=20, evaluation_worlds=40),
        allow_provisional=True)
    check = validate_roster(plan.recommendation.best.pairs, shanghai.draw, "shanghai",
                            shanghai.entry, allow_provisional=True)
    assert check.legal, check.problems
    remaining = dict(zip((Band.TOP4, Band.TOP8, Band.TOP16, Band.TOP32), shanghai.entry.masters))
    assert plan.token_costs
    for cost in plan.token_costs:
        assert cost.bank == "masters" and cost.remaining == remaining[cost.band]
    assert EXHAUSTED not in {c.player_id for c in plan.use_costs if c.uses_left > 0}
    assert all(c.uses_left == 5 - dict(shanghai.entry.usage).get(c.player_id, 0)
               for c in plan.use_costs)
    assert np.isfinite([c.value_later for c in plan.use_costs]).all()
