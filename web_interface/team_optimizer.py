"""Legacy budget-format team search for the web interface (not 2026 decision support).

The 2023/2024 scripts used simulated annealing, which often stopped well short of
the best team. This search is exact. The web app calls ``optimize_team`` directly
as a bounded job with already-validated records; this module reads no files.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from fractions import Fraction
from math import floor, lcm

from web_interface.errors import ServiceError
from web_interface.legacy_data import PlayerRecord

# One partial team: cost, score and the chosen names as a linked list.
_Chosen = tuple[str, "_Chosen"] | None
_Team = tuple[int, float, _Chosen]


def _undominated(teams: list[_Team]) -> list[_Team]:
    """Drop every team that another one matches or beats for no more money."""
    kept: list[_Team] = []
    for team in sorted(teams, key=lambda t: (t[0], -t[1])):
        if not kept or team[1] > kept[-1][1]:
            kept.append(team)
    return kept


def _exact(amount: float) -> Fraction:
    """An amount as written: thirty prices of 0.1 make exactly 3."""
    return Fraction(str(amount))


def best_team(points: Mapping[str, float], costs: Mapping[str, float], budget: float,
              team_size: int) -> list[str]:
    """The highest-scoring ``team_size`` players that fit ``budget``."""
    # Whole-number prices, so that adding them never rounds.
    exact = {name: _exact(costs[name]) for name in points}
    scale = lcm(*(price.denominator for price in exact.values()))
    prices = {name: int(price * scale) for name, price in exact.items()}
    available = floor(_exact(budget) * scale)
    by_cost: defaultdict[int, list[str]] = defaultdict(list)
    for name in sorted(points, key=lambda name: (-points[name], name)):
        # Of equally priced players only the best team_size can ever be needed.
        if len(by_cost[prices[name]]) < team_size:
            by_cost[prices[name]].append(name)
    # The cheapest way to add n more players, to drop teams that cannot be completed.
    cheapest = sorted(prices[name] for names in by_cost.values() for name in names)
    rest = [sum(cheapest[:n]) for n in range(team_size + 1)]
    teams: list[list[_Team]] = [[] for _ in range(team_size + 1)]
    teams[0].append((0, 0, None))
    for cost, names in sorted(by_cost.items()):
        for name in names:
            # Largest size first, so each player joins a team at most once.
            for size in range(team_size, 0, -1):
                limit = available - rest[team_size - size]
                added: list[_Team] = [
                    (spent + cost, score + points[name], (name, chosen))
                    for spent, score, chosen in teams[size - 1] if spent + cost <= limit]
                if added:
                    teams[size] = _undominated(teams[size] + added)
    if not teams[team_size]:
        raise ServiceError("budget_too_small", 422)
    best: list[str] = []
    chosen = teams[team_size][-1][2]
    while chosen is not None:
        name, chosen = chosen
        best.append(name)
    return best


def optimize_team(
    players: Sequence[PlayerRecord], points: Mapping[str, float] | None, *,
    budget: int, team_size: int, seed: int,
) -> dict[str, object]:
    """Choose ``team_size`` players under ``budget``; rank-derived points without a points file.

    The search is exact, so ``seed`` no longer affects the team. It is still accepted
    and returned because the request format is unchanged.
    """
    records = {p.name: p for p in players}
    if points:
        scores = {name: points[name] for name in records if name in points}
    else:
        # Higher ranks (lower numbers) get higher scores; unranked counts as 128.
        scores = {name: float(max(1, 129 - (p.seed or 128)) * 10) for name, p in records.items()}
    if len(scores) < team_size:
        # A stale points file can leave too few players to fill the team.
        raise ServiceError("insufficient_scored_players", 422)
    costs = {name: records[name].cost for name in scores}
    best = best_team(scores, costs, budget, team_size)
    best.sort(key=lambda name: (-scores[name], name))
    total_cost = float(sum(_exact(costs[name]) for name in best))
    return {
        "team_roster": [{
            "name": name, "seed": records[name].seed, "cost": records[name].cost,
            "points": scores[name], "p_factor": records[name].p_factor,
            "n_factor": records[name].n_factor,
        } for name in best],
        "total_score": round(sum(scores[name] for name in best), 2),
        "total_cost": total_cost,
        "budget_used": round(total_cost / budget * 100, 1),
        "seed": seed,
    }
