"""Calibrate Elo deltas so simulated title probabilities match the betting
market, and record each fitted delta as a cited ``elo_points``
``MarketAdjustment`` observation in data/information.json (issue #17).

Usage: .venv/bin/python -m pool.calibrate [--registry REGISTRY.json]

The fit runs under the same withdrawals (a withdrawn player's slot goes to a
lucky loser), hazards, h2h and upset factor as a live run, starting from each market player's current Elo delta. Each player's
fit is one source record (``<tournament>/market-fit/<player ID>``), so a re-fit
supersedes the previous one instead of adding to it. Market names resolve
through the file's reviewed registry; ``--registry`` is needed only to create
the file. data/events.json must bind the tournament to its canonical event.
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
from typing import Mapping

import numpy as np

from tennis_api.models.canonical import EventId, PlayerId, Provenance
from tennis_api.models.identity import IdentityRegistry
from tennis_api.models.information import AdjustmentUnit, MarketAdjustment, Observation

from .information import (
    INFORMATION_FILE,
    POOL_TOUR,
    StrengthInformation,
    bound_event,
    information_registry,
    resolve_player,
    write_information,
)
from .parsers import norm

DATA = Path(__file__).resolve().parents[1] / "data"
SOURCE = "pool.calibrate"

# vig-normalized title probabilities — Paris 2026, post-draw (filled from the
# 2026-10-31 odds sweep; see data/research_paris.json for sources). Calibrated
# on the real bracket, so post-draw prices are matched directly.
TOURNAMENT = "Paris"
KIND = "m6"
DRAW_JSON = DATA / "paris_draw_2026.json"
MARKET: dict[str, float] = {
    "alcaraz": 0.27,
    "zverev": 0.192,
    "djokovic": 0.064,
    "medvedev": 0.052,
    "shelton": 0.052,
    "fils": 0.04,
    "jodar": 0.032,
    "fritz": 0.032,
    "de minaur": 0.022,
    "paul": 0.022,
    "tiafoe": 0.017,
    "cobolli": 0.014,
    "rune": 0.012,
    "ruud": 0.011,
    "davidovich fokina": 0.011,
}
# Where MARKET's prices come from and when they were observed. Update both
# with MARKET after every odds sweep.
MARKET_CITATION = "data/research_paris.json: 2026-10-31 title-odds sweep, vig-normalized"
MARKET_OBSERVED_AT = datetime(2026, 10, 31, tzinfo=timezone.utc)
# Odds move: a fit is valid for this long, then it is stale until re-fitted.
FIT_VALID_FOR = timedelta(days=7)
SEED = 5


def fit_observations(
    deltas: Mapping[str, float],
    simulated: Mapping[str, float],
    market: Mapping[str, float],
    *,
    registry: IdentityRegistry,
    tournament: str,
    event_id: EventId,
    fitted_at: datetime,
    fit: str,
    citation: str = MARKET_CITATION,
    market_observed_at: datetime = MARKET_OBSERVED_AT,
    valid_for: timedelta = FIT_VALID_FOR,
) -> tuple[Observation, ...]:
    """One cited ``elo_points`` observation per market player.

    ``deltas`` and ``simulated`` (the fit's last simulated title probability)
    are keyed like ``market``, by ``norm()``'d name. Certainty is how closely
    the fit matched the market: the smaller of the simulated and market title
    probabilities divided by the larger. ``fit`` describes the fit and becomes
    the record's source version.
    """
    players: dict[PlayerId, str] = {}
    for name in market:
        player = resolve_player(registry, name, norm)
        if players.setdefault(player, name) != name:
            raise ValueError(f"{players[player]!r} and {name!r} are the same player")
    result = []
    for player, name in players.items():
        target, sim = market[name], max(simulated.get(name, 0.0), 1e-4)
        adjustment = MarketAdjustment(
            value=round(deltas[name], 1),
            unit=AdjustmentUnit.ELO_POINTS,
            provenance=Provenance(
                source="betting-market",
                source_version=citation,
                source_record_id=f"{tournament}/title-odds/{name}",
                observed_at=market_observed_at,
                available_at=market_observed_at,
                ingested_at=market_observed_at,
            ),
        )
        result.append(Observation(
            player_id=player,
            event_id=event_id,
            tour=POOL_TOUR,
            record_version=1,
            provenance=Provenance(
                source=SOURCE,
                source_version=fit,
                source_record_id=f"{tournament}/market-fit/{player}",
                observed_at=fitted_at,
                available_at=fitted_at,
                ingested_at=fitted_at,
            ),
            citation=citation,
            certainty=round(min(sim, target) / max(sim, target), 3),
            effective_at=fitted_at,
            expires_at=fitted_at + valid_for,
            payload=adjustment,
            registry_revision=registry.revision,
            registry_digest=registry.digest,
        ))
    return tuple(result)


def simulate_title_probs(information: StrengthInformation, deltas: dict[str, float],
                         n_draws: int, sims: int) -> dict[str, float]:
    """Title probabilities with ``deltas`` replacing the market players'
    current Elo deltas; everything else is today's information."""
    from .strength import EVENT_CLASS, UPSET_FACTOR, build_model, load_h2h
    from .simulate import simulate
    from run_analysis import apply_withdrawals, load_draw_json  # imports pool: import late

    # a withdrawn player's slot goes to a lucky loser, as in live analysis
    entries = apply_withdrawals(load_draw_json(DRAW_JSON), set(information.withdrawals))
    model = build_model(
        DATA, target_surface="hard",
        information=replace(information, elo_deltas={**information.elo_deltas, **deltas}),
        anchor_ranks={e.name: e.atp_rank for e in entries if not e.is_bye})
    # calibrate under the SAME hazards, h2h and upset factor as live runs,
    # else market-priced injured players get double-penalized
    h2h = load_h2h(DATA)
    uf = UPSET_FACTOR[EVENT_CLASS.get(TOURNAMENT, "chalk")]

    rng = np.random.default_rng(SEED)
    champs: Counter[str] = Counter()
    total = 0
    for _ in range(n_draws):
        names, points, sim_champs = simulate(
            entries, model, KIND, n_sims=sims,
            seed=int(rng.integers(1e9)), return_champs=True,
            injury_risk=dict(information.injury_risk), h2h=h2h, upset_factor=uf)
        counts = np.bincount(sim_champs, minlength=len(names))
        for i, name in enumerate(names):
            champs[norm(name)] += int(counts[i])
        total += sims
    return {k: v / total for k, v in champs.items()}


def main(argv: list[str] | None = None) -> None:
    from .strength import current_information

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--registry", type=Path,
                        help="reviewed IdentityRegistry JSON, to create information.json")
    args = parser.parse_args(argv)
    if not MARKET:
        raise SystemExit("MARKET is empty — fill it from the odds sweep first")
    bad = [k for k in MARKET if k != norm(k)]
    if bad:  # probs are norm()-keyed; a raw key silently reads sim 0.000
        raise SystemExit(f"MARKET keys must be norm()'d (lowercase, no accents): {bad}")
    path = DATA / INFORMATION_FILE
    given = (IdentityRegistry.from_dict(json.loads(args.registry.read_text(encoding="utf-8")))
             if args.registry else None)
    registry = information_registry(path, TOURNAMENT, given)
    event_id = bound_event(DATA, TOURNAMENT)
    for name in MARKET:  # refuse unknown names before the slow fit
        resolve_player(registry, name, norm)
    now = datetime.now(timezone.utc)
    information = current_information(DATA, TOURNAMENT, now)
    deltas = {k: float(information.elo_deltas.get(k, 0.0)) for k in MARKET}
    iterations = 0
    for it in range(6):
        iterations = it + 1
        probs = simulate_title_probs(information, deltas, n_draws=6, sims=3000)
        print(f"--- iteration {it} ---")
        worst = 0.0
        for player, target in MARKET.items():
            sim_p = max(probs.get(player, 0.0), 1e-4)
            adj = 120.0 * math.log(target / sim_p)
            adj = max(-80.0, min(80.0, adj))
            deltas[player] += adj
            worst = max(worst, abs(math.log(target / sim_p)))
            print(f"{player:20} sim {sim_p:6.3f} target {target:6.3f} "
                  f"delta {deltas[player]:+7.1f}")
        if worst < 0.12:
            break
    # certainty is judged on the deltas actually written
    probs = simulate_title_probs(information, deltas, n_draws=6, sims=3000)
    fit = (f"title-odds fit of {KIND} on {DRAW_JSON.name}: {iterations} iterations, "
           f"seed {SEED}, 6x3000 simulations")
    written = write_information(
        path, norm, tournament=TOURNAMENT, event_id=event_id, registry=registry,
        observations=fit_observations(
            deltas, probs, MARKET, registry=registry, tournament=TOURNAMENT,
            event_id=event_id, fitted_at=now, fit=fit),
        now=now, revision=f"{SOURCE}@{now.isoformat()}")
    print("\nwrote", path)
    print("\n".join(written.describe()))


if __name__ == "__main__":
    main()
