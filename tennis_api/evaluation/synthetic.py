"""Deterministic synthetic ATP-like seasons for tests and the CI smoke run.

Every player, event and result is invented from a seeded generator. Players
have a slowly drifting latent strength; rankings are noisy reads of it and are
published the day before each event; results are published the day after the
event ends. Optional per-player match statistics are drawn from a separate
stream, so turning them on leaves every other record unchanged. Nothing here
resembles or is derived from real match data.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
import hashlib
import math
import random

from tennis_api.evaluation.data import DatasetOrigin, EvaluationDataset
from tennis_api.models.information import (
    AnalystOpinion,
    InjuryRisk,
    MarketAdjustment,
    Observation,
    VerifiedWithdrawal,
)
from tennis_api.models.canonical import (
    Event,
    EventId,
    Match,
    MatchId,
    MatchScore,
    MatchStatus,
    PlayerId,
    PlayerMatchStats,
    Provenance,
    RankingSnapshot,
    Surface,
    Tour,
)

SOURCE = "synthetic-fixture"
INFORMATION_SOURCE = "synthetic-information"
ARCHIVE_SOURCE = "synthetic-archive"
_REGISTRY_REVISION = "synthetic-registry"
_LEVELS = (
    ("grand_slam", 5, Surface.HARD),
    ("masters", 3, Surface.CLAY),
    ("atp_500", 3, Surface.GRASS),
    ("atp_250", 3, Surface.HARD),
)


def _provenance(available: datetime, observed: date | None = None) -> Provenance:
    return Provenance(
        source=SOURCE,
        source_version="1",
        source_record_id=None,
        observed_at=observed,
        available_at=available,
        ingested_at=available + timedelta(hours=1),
    )


def _at(day: date, hour: int = 0) -> datetime:
    return datetime.combine(day, time(hour), tzinfo=timezone.utc)


def _score(rng: random.Random, best_of: int, player1_wins: bool) -> MatchScore:
    needed = best_of // 2 + 1
    loser_sets = rng.randrange(needed)
    sets = [(6, rng.choice((1, 2, 3, 4)))] * needed + [(rng.choice((2, 3, 4)), 6)] * loser_sets
    rng.shuffle(sets)
    # The winner must take the last set.
    winner_last = next(i for i in range(len(sets) - 1, -1, -1) if sets[i][0] == 6)
    sets.append(sets.pop(winner_last))
    if not player1_wins:
        sets = [(b, a) for a, b in sets]
    return MatchScore(sets=tuple(sets))


def synthetic_dataset(
    *,
    seed: int = 7,
    first_season: int = 2000,
    last_season: int = 2026,
    players: int = 48,
    events_per_season: int = 6,
    draw_rounds: int = 4,
    walkover_rate: float = 0.02,
    surface_spread: float = 0.0,
    best_of_5_sharpness: float = 1.0,
    statistics: bool = False,
    late_statistics_rate: float = 0.0,
    missing_statistics_rate: float = 0.0,
) -> EvaluationDataset:
    """Build a reproducible dataset; same arguments give the same digest.

    ``surface_spread`` gives each player a fixed per-surface strength offset
    (standard deviation in latent units) and ``best_of_5_sharpness``
    multiplies the win logit in best-of-5 events. Their defaults add neither
    effect and leave the generated records unchanged.

    ``statistics`` adds serve and return counts for both players of every
    played match, published with the result; ``late_statistics_rate`` of them
    are published 30 days later instead, and ``missing_statistics_rate`` of
    them leave the return or second-serve counts unmeasured (``None``).
    """
    rng = random.Random(seed)
    ids = [PlayerId(f"synthetic:p{index:03d}") for index in range(players)]
    strength = {player: rng.gauss(0, 1) for player in ids}
    # A separate stream, so the default records do not depend on these knobs.
    effects = random.Random(seed * 7919 + 1)
    offsets = {
        (player, surface): effects.gauss(0, surface_spread) if surface_spread else 0.0
        for player in ids
        for surface in (Surface.HARD, Surface.CLAY, Surface.GRASS)
    }
    stats_rng = random.Random(seed * 104729 + 3)
    events: list[Event] = []
    matches: list[Match] = []
    rankings: list[RankingSnapshot] = []
    match_statistics: list[PlayerMatchStats] = []
    for season in range(first_season, last_season + 1):
        for number in range(events_per_season):
            level, best_of, surface = _LEVELS[number % len(_LEVELS)]
            start = date(season, 1, 8) + timedelta(days=number * (350 // events_per_season))
            end = start + timedelta(days=draw_rounds + 1)
            event = Event(
                event_id=EventId(f"synthetic:e{season}-{number}"),
                name=f"Synthetic {season} {number}",
                tour=Tour.ATP,
                start_date=start,
                end_date=end,
                surface=surface,
                best_of=best_of,
                round_count=draw_rounds,
                level=level,
                provenance=_provenance(_at(start - timedelta(days=7))),
            )
            events.append(event)
            for player in ids:
                strength[player] += rng.gauss(0, 0.05)
            order = sorted(ids, key=lambda player: -(strength[player] + rng.gauss(0, 0.3)))
            published = _at(start - timedelta(days=1), 12)
            for rank, player in enumerate(order, 1):
                rankings.append(
                    RankingSnapshot(
                        player_id=player,
                        tour=Tour.ATP,
                        ranking_date=start - timedelta(days=1),
                        rank=rank if rank <= players - 3 else None,
                        points=None,
                        provenance=_provenance(published),
                    )
                )
            field = rng.sample(ids, 2**draw_rounds)
            result_available = _at(end + timedelta(days=1), 6)
            for round_number in range(1, draw_rounds + 1):
                winners = []
                for slot in range(0, len(field), 2):
                    first, second = field[slot], field[slot + 1]
                    gap = (
                        strength[first]
                        + offsets[first, surface]
                        - strength[second]
                        - offsets[second, surface]
                    )
                    sharpness = best_of_5_sharpness if best_of == 5 else 1.0
                    p_first = 1 / (1 + math.exp(-1.2 * sharpness * gap))
                    first_wins = rng.random() < p_first
                    winner, loser = (first, second) if first_wins else (second, first)
                    walkover = rng.random() < walkover_rate
                    match = _match(
                        rng, event, season, number, round_number, slot // 2,
                        winner, loser, walkover, result_available,
                    )
                    matches.append(match)
                    if statistics and not walkover:
                        match_statistics.extend(
                            _statistics(
                                stats_rng, match, strength, result_available,
                                late_statistics_rate, missing_statistics_rate,
                            )
                        )
                    winners.append(winner)
                field = winners
    return EvaluationDataset(
        origin=DatasetOrigin.SYNTHETIC,
        source_id=SOURCE,
        source_version="1",
        events=tuple(events),
        matches=tuple(matches),
        rankings=tuple(rankings),
        statistics=tuple(match_statistics),
    )


def _statistics(
    rng: random.Random,
    match: Match,
    strength: dict[PlayerId, float],
    available: datetime,
    late_rate: float,
    missing_rate: float,
) -> tuple[PlayerMatchStats, PlayerMatchStats]:
    """Internally consistent serve counts; each player's return points are
    the opponent's service points."""
    serve = {}
    for player in (match.player1_id, match.player2_id):
        points = rng.randint(45, 85) * match.best_of // 3
        first_in = round(points * rng.uniform(0.55, 0.68))
        quality = min(0.85, max(0.45, 0.63 + 0.04 * strength[player]))
        first_won = sum(rng.random() < quality + 0.08 for _ in range(first_in))
        double_faults = sum(rng.random() < 0.08 for _ in range(points - first_in))
        second_won = sum(
            rng.random() < quality - 0.12 for _ in range(points - first_in - double_faults)
        )
        aces = sum(rng.random() < 0.15 for _ in range(first_won))
        serve[player] = (points, first_in, first_won, second_won, double_faults, aces)
    published = available + timedelta(days=30) if rng.random() < late_rate else available
    records = []
    for player, opponent in (
        (match.player1_id, match.player2_id),
        (match.player2_id, match.player1_id),
    ):
        points, first_in, first_won, second_won, double_faults, aces = serve[player]
        opponent_points, _, opponent_first, opponent_second, _, _ = serve[opponent]
        unmeasured = rng.random() < missing_rate
        records.append(
            PlayerMatchStats(
                match_id=match.match_id,
                player_id=player,
                provenance=_provenance(published),
                aces=aces,
                double_faults=double_faults,
                service_points=points,
                first_serves_in=first_in,
                first_serve_points_won=first_won,
                second_serve_points_won=None if unmeasured else second_won,
                return_points=None if unmeasured else opponent_points,
                return_points_won=None
                if unmeasured
                else opponent_points - opponent_first - opponent_second,
            )
        )
    return records[0], records[1]


def _match(
    rng: random.Random,
    event: Event,
    season: int,
    number: int,
    round_number: int,
    index: int,
    winner: PlayerId,
    loser: PlayerId,
    walkover: bool,
    available: datetime,
) -> Match:
    # Source order is random so nothing downstream can read the winner from it.
    player1, player2 = (winner, loser) if rng.random() < 0.5 else (loser, winner)
    return Match(
        match_id=MatchId(f"synthetic:m{season}-{number}-{round_number}-{index}"),
        event_id=event.event_id,
        tour=Tour.ATP,
        player1_id=player1,
        player2_id=player2,
        surface=event.surface,
        best_of=event.best_of,
        round_number=round_number,
        occurred_at=event.start_date + timedelta(days=round_number),
        status=MatchStatus.WALKOVER if walkover else MatchStatus.COMPLETED,
        winner_id=winner,
        score=None if walkover else _score(rng, event.best_of, player1 == winner),
        provenance=_provenance(available, event.start_date + timedelta(days=round_number)),
        withdrawn_player_id=loser if walkover else None,
    )


def synthetic_observation(
    event: Event,
    player_id: PlayerId,
    *,
    record_id: str,
    available_at: datetime,
    archived_at: datetime | None = None,
    ingested_at: datetime | None = None,
    payload: MarketAdjustment | AnalystOpinion | VerifiedWithdrawal | InjuryRisk | None = None,
    version: int = 1,
    effective_at: datetime | None = None,
    expires_at: datetime | None = None,
) -> Observation:
    """An invented, cited observation about ``player_id`` at ``event``.

    It was observed an hour before ``available_at``. ``archived_at`` adds an
    archived snapshot record available at that instant, the evidence a
    historical reconstruction needs; without it the record is present-day
    news as far as a backtest is concerned. Ingestion defaults to a day after
    the archive (or the availability), and validity runs from availability
    until 30 days later unless given.
    """
    ingested = ingested_at or (archived_at or available_at) + timedelta(days=1)
    return Observation(
        player_id=player_id,
        event_id=event.event_id,
        tour=event.tour,
        record_version=version,
        provenance=Provenance(
            source=INFORMATION_SOURCE,
            source_version="1",
            source_record_id=record_id,
            observed_at=available_at - timedelta(hours=1),
            available_at=available_at,
            ingested_at=ingested,
        ),
        citation=f"synthetic://information/{record_id}",
        certainty=0.5,
        effective_at=effective_at or available_at,
        expires_at=expires_at or available_at + timedelta(days=30),
        payload=payload or AnalystOpinion(text="Invented note, not a measurement"),
        registry_revision=_REGISTRY_REVISION,
        registry_digest=hashlib.sha256(_REGISTRY_REVISION.encode()).hexdigest(),
        historical_snapshot=None
        if archived_at is None
        else Provenance(
            source=ARCHIVE_SOURCE,
            source_version="1",
            source_record_id=f"archive-{record_id}",
            observed_at=archived_at,
            available_at=archived_at,
            ingested_at=ingested,
        ),
    )
