"""Deterministic as-of player and match features for probability candidates.

``fit_features(window, config)`` builds, for one fold, everything a candidate
needs: a feature store at the training cutoff, training rows scored as of each
training event's start, and a ``FeaturePreprocessor`` fitted on that window
alone. The returned ``AsOfFeatures`` accepts later results through
``observe``/``observe_statistics`` (the harness's delivery hooks) and turns a
``PredictionContext`` into ``MatchFeatures``. ``FeatureProbeFactory`` is a
reference consumer: a ridge logistic model without intercept that runs the
features through the harness; it is not tuned or selected.

**Release rule.** A training result counts at an event's start only if its own
event had ended and its record was published strictly before
(``result_release``, the rule of ``PreparedMatch.release``); a statistics record
also needs its own publication strictly before. Later results arrive only
through the harness, and ``observe`` refuses anything not published and played
strictly before its cutoff. The store refuses to compute features at a time
that is not strictly after every record it holds, and a context whose target
result is already stored is refused, so the target result and later results
never contribute. A training event whose record was published after it started
yields no rows (its metadata was not yet known); its results remain history.

**Player features** (keyed by canonical ``PlayerId``; ``None`` when missing):

- ``elo``: overall Elo at the cutoff, with K and half-life tuned on the fold's
  training seasons by ``EloFactory(surface_aware=True)``; missing for a player
  without a rated match (the prior is not an observation).
- ``surface_elo_delta``: shrunk surface rating minus overall rating on the
  event's surface; missing for an unknown surface or no match on it.
- ``log_rank``: natural log of the as-of ranking; missing when unranked.
- ``serve_points_won`` / ``return_points_won``: share of service (return)
  points won over the player's recent measured matches, shrunk towards the
  fold's pooled share (played training matches) with ``serve_prior_points``
  pseudo-points. Each share uses its own last ``statistics_matches`` records
  that measured it; only records whose numerator and denominator were both
  measured (and whose serve wins fit within the service points) count, and a
  ``None`` count is never read as zero.
- ``form``: opponent-adjusted form, the mean of result minus pre-match Elo
  expectation over recent played matches, shrunk towards zero.
- ``surface_form``: the same on the event's surface over a longer window.
- ``log_rest_days``: ``ln(1 + days)`` since the last played match, capped.
- ``recent_matches``: played matches in the workload window.

Walkovers and withdrawals are not played matches and never count. ``age`` is
declared but always missing: the canonical contracts carry no birth date.

**Match features.** ``FeaturePreprocessor.transform`` returns, per player
feature, the scaled difference ``(v1 - v2) / scale`` (missing values imputed
with the training mean) and the missingness difference ``m1 - m2``, plus the
Elo difference times a best-of-5 indicator. Swapping players negates the
vector exactly. ``FeaturePreprocessor.context`` returns the symmetric event
block: one-hot surface (never an ordinal code), best-of-5, one-hot level from
the training vocabulary (``unseen_level`` otherwise) and rounds before the
final; a model must use it only
symmetrically (for example in interactions with the antisymmetric block).
Imputation means, scales, serve priors and the level vocabulary are fitted per
fold on the training window only.

**Order independence.** The store keeps every accepted record and computes
features in canonical (time, match ID) order; Elo comes from ``EloState``, which
always equals a chronological replay. Delivery order, batching and the order
of matches within a round never change a feature.
"""

from __future__ import annotations

from bisect import insort
from dataclasses import dataclass
from datetime import datetime, timedelta
import math
from typing import Any, Iterable, Mapping, Sequence

from tennis_api.evaluation.data import digest_json, event_cutoff
from tennis_api.evaluation.elo import (
    RATED_STATUSES,
    EloConfig,
    EloFactory,
    EloParameters,
    EloState,
    result_release,
)
from tennis_api.evaluation.harness import PredictionUnavailable, TrainingWindow
from tennis_api.models.canonical import (
    Coverage,
    Event,
    EventId,
    Match,
    MatchId,
    MatchProbability,
    MatchStatus,
    PlayerId,
    PlayerMatchStats,
    PredictionContext,
    RankingSnapshot,
    Surface,
    played_position,
)

FEATURE_VERSION = "as_of_features/1"
PROBE_MODEL = "feature_probe/1"
PLAYER_FEATURES = (
    "elo",
    "surface_elo_delta",
    "log_rank",
    "serve_points_won",
    "return_points_won",
    "form",
    "surface_form",
    "log_rest_days",
    "recent_matches",
)
UNAVAILABLE_FEATURES = ("age",)
COVERAGE_GROUPS = {
    "elo": "elo_history",
    "surface_elo_delta": "surface_history",
    "log_rank": "rankings",
    "serve_points_won": "serve_return",
    "return_points_won": "serve_return",
    "form": "form",
    "surface_form": "surface_form",
    "log_rest_days": "rest_workload",
    "recent_matches": "rest_workload",
}
SURFACES = tuple(surface for surface in Surface)
_RIDGE_FLOOR = 1e-9


def _sigmoid(value: float) -> float:
    if value >= 0:
        return 1 / (1 + math.exp(-value))
    exp = math.exp(value)
    return exp / (1 + exp)


@dataclass(frozen=True)
class FeatureConfig:
    """Windows and priors of the as-of features; bound into ``config_digest``."""

    elo: EloConfig = EloConfig()
    form_matches: int = 10
    form_days: int = 365
    form_prior: float = 3.0
    surface_form_matches: int = 20
    surface_form_days: int = 730
    surface_form_prior: float = 5.0
    statistics_matches: int = 20
    statistics_days: int = 365
    serve_prior_points: float = 300.0
    rest_cap_days: int = 90
    workload_days: int = 14
    probe_ridge: float = 1.0
    probe_iterations: int = 50

    def __post_init__(self) -> None:
        counts = (
            self.form_matches,
            self.form_days,
            self.surface_form_matches,
            self.surface_form_days,
            self.statistics_matches,
            self.statistics_days,
            self.rest_cap_days,
            self.workload_days,
            self.probe_iterations,
        )
        priors = (
            self.form_prior,
            self.surface_form_prior,
            self.serve_prior_points,
            self.probe_ridge,
        )
        if any(value < 1 for value in counts) or any(
            not math.isfinite(value) or value < 0 for value in priors
        ):
            raise ValueError("invalid feature configuration")

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature_version": FEATURE_VERSION,
            "elo": self.elo.to_dict(),
            "form_matches": self.form_matches,
            "form_days": self.form_days,
            "form_prior": self.form_prior,
            "surface_form_matches": self.surface_form_matches,
            "surface_form_days": self.surface_form_days,
            "surface_form_prior": self.surface_form_prior,
            "statistics_matches": self.statistics_matches,
            "statistics_days": self.statistics_days,
            "serve_prior_points": self.serve_prior_points,
            "rest_cap_days": self.rest_cap_days,
            "workload_days": self.workload_days,
            "probe_ridge": self.probe_ridge,
            "probe_iterations": self.probe_iterations,
        }


@dataclass(frozen=True)
class FeatureSource:
    """Lineage of one player feature: the record kind, how many records were
    read and the latest publication time among them (always before the cutoff)."""

    kind: str
    records: int
    latest_available: datetime | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "records": self.records,
            "latest_available": None
            if self.latest_available is None
            else self.latest_available.isoformat(),
        }


@dataclass(frozen=True)
class PlayerFeatures:
    """One player's raw as-of measurements; ``None`` means not observed.

    Serve and return shares stay as (won, points) counts until a fitted
    ``FeaturePreprocessor`` shrinks them towards the fold's prior.
    """

    player_id: PlayerId
    values: Mapping[str, float | None]
    serve: tuple[int, int]
    returns: tuple[int, int]
    sources: Mapping[str, FeatureSource]

    def to_dict(self) -> dict[str, Any]:
        return {
            "player_id": self.player_id,
            "values": dict(self.values),
            "serve": list(self.serve),
            "returns": list(self.returns),
            "sources": {name: source.to_dict() for name, source in self.sources.items()},
        }


@dataclass(frozen=True)
class MatchFeatures:
    """Both players' features at one cutoff, oriented as the context is."""

    player1: PlayerFeatures
    player2: PlayerFeatures
    surface: Surface
    best_of: int
    level: str
    rounds_before_final: int
    cutoff: datetime

    def swapped(self) -> MatchFeatures:
        return MatchFeatures(
            player1=self.player2,
            player2=self.player1,
            surface=self.surface,
            best_of=self.best_of,
            level=self.level,
            rounds_before_final=self.rounds_before_final,
            cutoff=self.cutoff,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature_version": FEATURE_VERSION,
            "player1": self.player1.to_dict(),
            "player2": self.player2.to_dict(),
            "surface": self.surface.value,
            "best_of": self.best_of,
            "level": self.level,
            "rounds_before_final": self.rounds_before_final,
            "cutoff": self.cutoff.isoformat(),
        }

    @property
    def lineage_digest(self) -> str:
        return digest_json(self.to_dict())


@dataclass(frozen=True)
class TrainingRow:
    season: int
    match_id: MatchId
    features: MatchFeatures
    outcome: int


def _latest(times: Iterable[datetime]) -> datetime | None:
    return max(times, default=None)


def serve_counts(stats: PlayerMatchStats) -> tuple[int, int] | None:
    """(won, points) on serve, or None unless both win counts and the
    service points were measured and the wins fit within the points."""
    first, second, points = (
        stats.first_serve_points_won,
        stats.second_serve_points_won,
        stats.service_points,
    )
    if not points or first is None or second is None or first + second > points:
        return None
    return first + second, points


def return_counts(stats: PlayerMatchStats) -> tuple[int, int] | None:
    """(won, points) on return, or None unless both were measured."""
    if not stats.return_points or stats.return_points_won is None:
        return None
    return stats.return_points_won, stats.return_points


def _is_played(match: Match) -> bool:
    return match.status in RATED_STATUSES and match.winner_id is not None


def _position(match: Match) -> tuple[datetime, int]:
    position = played_position(match)
    if position is None:
        raise ValueError(f"match {match.match_id} has no time")
    return position


def _instant(match: Match) -> datetime:
    """Play instant for windows and rest days; an undated result counts from
    the start of its event."""
    return _position(match)[0]


class FeatureStore:
    """Every accepted result and statistics record, plus the Elo state.

    Features are computed from the records in canonical order, so the store
    never depends on the order or batching of deliveries.
    """

    def __init__(self, config: FeatureConfig, parameters: EloParameters) -> None:
        self.config = config
        self.parameters = parameters
        self.elo = EloState(
            config.elo, parameters.k, parameters.half_life_days, surface_aware=True
        )
        self._matches: dict[MatchId, Match] = {}
        self._by_player: dict[PlayerId, list[tuple[datetime, int, MatchId]]] = {}
        self._statistics: dict[tuple[MatchId, PlayerId], PlayerMatchStats] = {}
        self._horizon: datetime | None = None

    @property
    def horizon(self) -> datetime | None:
        """Latest play or publication time of any record held."""
        return self._horizon

    @property
    def matches(self) -> tuple[Match, ...]:
        return tuple(self._matches.values())

    @property
    def statistics(self) -> tuple[PlayerMatchStats, ...]:
        return tuple(self._statistics.values())

    def _extend(self, instant: datetime) -> None:
        self._horizon = instant if self._horizon is None else max(self._horizon, instant)

    def __contains__(self, match_id: object) -> bool:
        return match_id in self._matches

    def add_matches(self, matches: Iterable[Match]) -> None:
        fresh: dict[MatchId, Match] = {}
        for match in matches:
            known = self._matches.get(match.match_id) or fresh.get(match.match_id)
            if known is not None:
                if known != match:
                    raise ValueError(f"conflicting copies of match {match.match_id}")
                continue
            if played_position(match) is None:
                raise ValueError(f"match {match.match_id} has no time")
            fresh[match.match_id] = match
        self.elo.apply(fresh.values())
        for match in fresh.values():
            key = (*_position(match), match.match_id)
            self._matches[match.match_id] = match
            self._extend(max(key[0], match.provenance.available_at))
            for player in (match.player1_id, match.player2_id):
                insort(self._by_player.setdefault(player, []), key)

    def add_statistics(self, statistics: Iterable[PlayerMatchStats]) -> None:
        """Validate the whole batch first, so a refused batch changes nothing."""
        staged: dict[tuple[MatchId, PlayerId], PlayerMatchStats] = {}
        for stats in statistics:
            key = (stats.match_id, stats.player_id)
            known = self._statistics.get(key) or staged.get(key)
            if known is not None and known != stats:
                raise ValueError(f"conflicting statistics for {stats.match_id}")
            staged[key] = stats
        for key, stats in staged.items():
            self._statistics[key] = stats
            self._extend(stats.provenance.available_at)

    def _played(self, player: PlayerId, at: datetime) -> list[Match]:
        """Played matches known before ``at``, most recent first."""
        played = []
        for instant, _, match_id in reversed(self._by_player.get(player, [])):
            match = self._matches[match_id]
            if instant < at and match.provenance.available_at < at and _is_played(match):
                played.append(match)
        return played

    def _residual(self, match: Match, player: PlayerId) -> float | None:
        expected = self.elo.pre_match_expectation(match.match_id)
        if expected is None:
            return None
        if player != match.player1_id:
            expected = 1 - expected
        return int(match.winner_id == player) - expected

    def _form(
        self,
        played: Sequence[Match],
        player: PlayerId,
        at: datetime,
        limit: int,
        days: int,
        prior: float,
    ) -> tuple[float | None, FeatureSource]:
        horizon = at - timedelta(days=days)
        residuals: list[float] = []
        used: list[Match] = []
        for match in played:
            if len(used) == limit or _instant(match) < horizon:
                break
            residual = self._residual(match, player)
            if residual is not None:
                residuals.append(residual)
                used.append(match)
        value = sum(residuals) / (len(residuals) + prior) if residuals else None
        return value, FeatureSource(
            "match_results", len(used), _latest(m.provenance.available_at for m in used)
        )

    def _counts(
        self, played: Sequence[Match], player: PlayerId, at: datetime
    ) -> tuple[tuple[tuple[int, int], FeatureSource], tuple[tuple[int, int], FeatureSource]]:
        """Serve and return counts, each over its own last
        ``statistics_matches`` measured matches; a record measuring both
        counts towards both."""
        horizon = at - timedelta(days=self.config.statistics_days)
        limit = self.config.statistics_matches
        totals = ([0, 0], [0, 0])
        used: tuple[list[PlayerMatchStats], list[PlayerMatchStats]] = ([], [])
        for match in played:
            if min(len(items) for items in used) == limit or _instant(match) < horizon:
                break
            stats = self._statistics.get((match.match_id, player))
            if stats is None or not stats.provenance.available_at < at:
                continue
            for index, counts in enumerate((serve_counts(stats), return_counts(stats))):
                if counts is not None and len(used[index]) < limit:
                    totals[index][0] += counts[0]
                    totals[index][1] += counts[1]
                    used[index].append(stats)
        serve, returns = (
            (
                (total[0], total[1]),
                FeatureSource(
                    "match_statistics",
                    len(items),
                    _latest(item.provenance.available_at for item in items),
                ),
            )
            for total, items in zip(totals, used)
        )
        return serve, returns

    def player_features(
        self,
        player: PlayerId,
        at: datetime,
        surface: Surface,
        ranking: RankingSnapshot | None,
    ) -> PlayerFeatures:
        """Refuses to run unless every record held was played and published
        strictly before ``at``: the Elo state cannot be filtered after the fact."""
        if self._horizon is not None and not self._horizon < at:
            raise ValueError("the feature store holds information from at or after the cutoff")
        config = self.config
        played = self._played(player, at)
        results = FeatureSource(
            "match_results", len(played), _latest(m.provenance.available_at for m in played)
        )
        values: dict[str, float | None] = {}
        sources: dict[str, FeatureSource] = {}
        known_surface = None if surface is Surface.UNKNOWN else surface
        rating = self.elo.rating(player, known_surface, at)
        values["elo"] = rating.overall if rating.matches else None
        sources["elo"] = results
        delta: float | None = None
        if rating.surface is not None and rating.surface_matches:
            shrinkage = self.parameters.shrinkage
            weight = 0.0 if math.isinf(shrinkage) else rating.surface_matches / (
                rating.surface_matches + shrinkage
            )
            delta = weight * (rating.surface - rating.overall)
        values["surface_elo_delta"] = delta
        sources["surface_elo_delta"] = results
        rank = None if ranking is None else ranking.rank
        values["log_rank"] = None if rank is None else math.log(rank)
        sources["log_rank"] = FeatureSource(
            "ranking_snapshot",
            0 if rank is None else 1,
            None if ranking is None or rank is None else ranking.provenance.available_at,
        )
        (serve, sources["serve_points_won"]), (returns, sources["return_points_won"]) = (
            self._counts(played, player, at)
        )
        values["serve_points_won"] = None  # shrunk by the fitted preprocessor
        values["return_points_won"] = None
        values["form"], sources["form"] = self._form(
            played, player, at, config.form_matches, config.form_days, config.form_prior
        )
        on_surface = [match for match in played if known_surface and match.surface is known_surface]
        values["surface_form"], sources["surface_form"] = self._form(
            on_surface,
            player,
            at,
            config.surface_form_matches,
            config.surface_form_days,
            config.surface_form_prior,
        )
        if played:
            days = (at - _instant(played[0])).total_seconds() / 86400
            values["log_rest_days"] = math.log1p(min(max(days, 0.0), config.rest_cap_days))
            horizon = at - timedelta(days=config.workload_days)
            values["recent_matches"] = float(
                sum(1 for match in played if _instant(match) >= horizon)
            )
        else:
            values["log_rest_days"] = values["recent_matches"] = None
        sources["log_rest_days"] = sources["recent_matches"] = results
        return PlayerFeatures(
            player_id=player,
            values=values,
            serve=serve,
            returns=returns,
            sources=sources,
        )

    def match_features(
        self,
        player1: PlayerId,
        player2: PlayerId,
        event: Event,
        round_number: int,
        at: datetime,
        rankings: Mapping[PlayerId, RankingSnapshot],
    ) -> MatchFeatures:
        return MatchFeatures(
            player1=self.player_features(player1, at, event.surface, rankings.get(player1)),
            player2=self.player_features(player2, at, event.surface, rankings.get(player2)),
            surface=event.surface,
            best_of=event.best_of,
            level=event.level,
            rounds_before_final=event.round_count - round_number,
            cutoff=at,
        )


def _share(counts: tuple[int, int], prior: float | None, pseudo: float) -> float | None:
    won, points = counts
    if not points:
        return None
    if prior is None:
        return won / points
    return (won + pseudo * prior) / (points + pseudo)


@dataclass(frozen=True)
class FeaturePreprocessor:
    """Imputation, scaling, serve priors and level vocabulary of one fold."""

    serve_prior: float | None
    return_prior: float | None
    serve_prior_points: float
    fills: Mapping[str, float]
    scales: Mapping[str, float]
    levels: tuple[str, ...]

    @classmethod
    def fit(
        cls,
        rows: Sequence[TrainingRow],
        statistics: Sequence[PlayerMatchStats],
        config: FeatureConfig,
    ) -> FeaturePreprocessor:
        """Fit on training rows and the statistics of played training-window
        matches only."""
        serve = [0, 0]
        returns = [0, 0]
        for stats in statistics:
            for total, counts in ((serve, serve_counts(stats)), (returns, return_counts(stats))):
                if counts is not None:
                    total[0] += counts[0]
                    total[1] += counts[1]
        partial = cls(
            serve_prior=serve[0] / serve[1] if serve[1] else None,
            return_prior=returns[0] / returns[1] if returns[1] else None,
            serve_prior_points=config.serve_prior_points,
            fills={},
            scales={},
            levels=(),
        )
        observed: dict[str, list[float]] = {name: [] for name in PLAYER_FEATURES}
        for row in rows:
            for player in (row.features.player1, row.features.player2):
                for name, value in partial.player_values(player).items():
                    if value is not None:
                        observed[name].append(value)
        fills = {
            name: math.fsum(values) / len(values) if values else 0.0
            for name, values in observed.items()
        }
        with_fills = cls(
            serve_prior=partial.serve_prior,
            return_prior=partial.return_prior,
            serve_prior_points=partial.serve_prior_points,
            fills=fills,
            scales={name: 1.0 for name in PLAYER_FEATURES},
            levels=(),
        )
        squares = {name: 0.0 for name in PLAYER_FEATURES}
        for row in rows:
            first = with_fills.imputed(row.features.player1)
            second = with_fills.imputed(row.features.player2)
            for name in PLAYER_FEATURES:
                squares[name] += (first[name][0] - second[name][0]) ** 2
        scales = {
            name: math.sqrt(total / len(rows)) if rows and total > 0 else 1.0
            for name, total in squares.items()
        }
        return cls(
            serve_prior=partial.serve_prior,
            return_prior=partial.return_prior,
            serve_prior_points=partial.serve_prior_points,
            fills=fills,
            scales=scales,
            levels=tuple(sorted({row.features.level for row in rows})),
        )

    def player_values(self, player: PlayerFeatures) -> dict[str, float | None]:
        values = dict(player.values)
        values["serve_points_won"] = _share(player.serve, self.serve_prior, self.serve_prior_points)
        values["return_points_won"] = _share(
            player.returns, self.return_prior, self.serve_prior_points
        )
        return values

    def imputed(self, player: PlayerFeatures) -> dict[str, tuple[float, int]]:
        """(value, missing) per feature; a missing value takes the training mean."""
        result = {}
        for name, value in self.player_values(player).items():
            result[name] = (self.fills.get(name, 0.0), 1) if value is None else (value, 0)
        return result

    @property
    def names(self) -> tuple[str, ...]:
        return (
            *(f"diff:{name}" for name in PLAYER_FEATURES),
            *(f"missing_diff:{name}" for name in PLAYER_FEATURES),
            "diff:elo:best_of_5",
        )

    def transform(self, features: MatchFeatures) -> tuple[float, ...]:
        """Antisymmetric vector: swapping players negates every entry exactly."""
        first = self.imputed(features.player1)
        second = self.imputed(features.player2)
        diffs = [
            (first[name][0] - second[name][0]) / self.scales[name] for name in PLAYER_FEATURES
        ]
        missing = [float(first[name][1] - second[name][1]) for name in PLAYER_FEATURES]
        best_of_5 = 1.0 if features.best_of == 5 else 0.0
        return (*diffs, *missing, diffs[0] * best_of_5)

    @property
    def context_names(self) -> tuple[str, ...]:
        return (
            *(f"surface:{surface.value}" for surface in SURFACES),
            "best_of_5",
            *(f"level:{level}" for level in self.levels),
            "unseen_level",
            "rounds_before_final",
        )

    def context(self, features: MatchFeatures) -> tuple[float, ...]:
        """Symmetric event block: one-hot surface and level, never ordinal codes."""
        level = features.level if features.level in self.levels else None
        return (
            *(1.0 if features.surface is surface else 0.0 for surface in SURFACES),
            1.0 if features.best_of == 5 else 0.0,
            *(1.0 if features.level == item else 0.0 for item in self.levels),
            1.0 if level is None else 0.0,
            float(features.rounds_before_final),
        )

    def coverage(self, features: MatchFeatures) -> Coverage:
        """Coverage groups, missing when either player lacks the feature."""
        first = self.player_values(features.player1)
        second = self.player_values(features.player2)
        groups: dict[str, bool] = {}
        for name in PLAYER_FEATURES:
            group = COVERAGE_GROUPS[name]
            present = first[name] is not None and second[name] is not None
            groups[group] = groups.get(group, True) and present
        observed = tuple(group for group, present in groups.items() if present)
        missing = tuple(group for group, present in groups.items() if not present)
        return Coverage(observed=observed, missing=(*missing, *UNAVAILABLE_FEATURES))

    def to_dict(self) -> dict[str, Any]:
        return {
            "serve_prior": self.serve_prior,
            "return_prior": self.return_prior,
            "serve_prior_points": self.serve_prior_points,
            "fills": dict(self.fills),
            "scales": dict(self.scales),
            "levels": list(self.levels),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FeaturePreprocessor:
        """Inverse of ``to_dict``; refuses anything ``fit`` could not produce."""

        def number(value: object) -> float:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError("preprocessor values must be numbers")
            if not math.isfinite(value):
                raise ValueError("preprocessor values must be finite")
            return float(value)

        def prior(value: object) -> float | None:
            if value is None:
                return None
            share = number(value)
            if not 0 <= share <= 1:
                raise ValueError("preprocessor priors must be shares within [0, 1]")
            return share

        def table(value: object, positive: bool) -> dict[str, float]:
            if not isinstance(value, Mapping) or set(value) != set(PLAYER_FEATURES):
                raise ValueError("preprocessor tables must name every player feature")
            result = {name: number(value[name]) for name in PLAYER_FEATURES}
            if positive and any(item <= 0 for item in result.values()):
                raise ValueError("preprocessor scales must be positive")
            return result

        levels = data["levels"]
        if (
            not isinstance(levels, list)
            or not all(isinstance(level, str) for level in levels)
            or levels != sorted(set(levels))
        ):
            raise ValueError("preprocessor levels must be sorted unique strings")
        pseudo = number(data["serve_prior_points"])
        if pseudo < 0:
            raise ValueError("preprocessor pseudo-counts must be non-negative")
        return cls(
            serve_prior=prior(data["serve_prior"]),
            return_prior=prior(data["return_prior"]),
            serve_prior_points=pseudo,
            fills=table(data["fills"], positive=False),
            scales=table(data["scales"], positive=True),
            levels=tuple(levels),
        )


@dataclass
class AsOfFeatures:
    """A fold's fitted features; extended only through the harness hooks."""

    config: FeatureConfig
    fold: str
    store: FeatureStore
    preprocessor: FeaturePreprocessor
    training_rows: tuple[TrainingRow, ...]
    as_of: datetime

    @property
    def elo_parameters(self) -> EloParameters:
        return self.store.parameters

    def observe(self, matches: Sequence[Match], cutoff: datetime) -> None:
        if cutoff < self.as_of:
            raise ValueError("observe() cannot move the feature clock backwards")
        for match in matches:
            if not match.provenance.available_at < cutoff:
                raise ValueError(f"result {match.match_id} was not published before {cutoff}")
            position = played_position(match)
            if position is None or not position[0] < cutoff:
                raise ValueError(f"result {match.match_id} was not played before {cutoff}")
        self.store.add_matches(matches)
        self.as_of = cutoff

    def observe_statistics(self, statistics: Sequence[PlayerMatchStats], cutoff: datetime) -> None:
        if cutoff < self.as_of:
            raise ValueError("observe_statistics() cannot move the feature clock backwards")
        for stats in statistics:
            if not stats.provenance.available_at < cutoff:
                raise ValueError(f"statistics of {stats.match_id} were not published before {cutoff}")
        self.store.add_statistics(statistics)
        self.as_of = cutoff

    def features(self, context: PredictionContext) -> MatchFeatures:
        """Features at the context's cutoff; its rankings are the as-of ones."""
        if context.cutoff < self.as_of:
            raise PredictionUnavailable("context_precedes_feature_state")
        if context.target_match_id is not None and context.target_match_id in self.store:
            raise PredictionUnavailable("target_result_already_known")
        rankings = {ranking.player_id: ranking for ranking in context.rankings}
        return self.store.match_features(
            context.player1_id,
            context.player2_id,
            context.event,
            context.round_number,
            context.cutoff,
            rankings,
        )

    def vector(self, context: PredictionContext) -> tuple[float, ...]:
        return self.preprocessor.transform(self.features(context))


def fit_features(
    window: TrainingWindow,
    config: FeatureConfig = FeatureConfig(),
    elo_parameters: EloParameters | None = None,
) -> AsOfFeatures:
    """Tune Elo, replay the window and fit the preprocessor; window data only.

    ``elo_parameters`` skips the tuning and replays with the given values; a
    caller passes values tuned on data no later than the window (candidate
    tuning splits use Elo tuned on records known before each split season).
    """
    if elo_parameters is None:
        elo_parameters = EloFactory(surface_aware=True, config=config.elo).fit(window).parameters
    store = FeatureStore(config, elo_parameters)
    events = {event.event_id: event for event in window.events}
    matches = sorted(
        (match for match in window.matches if match.event_id in events),
        key=lambda match: (result_release(match, events[match.event_id]), match.match_id),
    )
    released = {match.match_id: result_release(match, events[match.event_id]) for match in matches}
    played_ids = {match.match_id for match in matches if _is_played(match)}
    statistics = sorted(
        (stats for stats in window.statistics if stats.match_id in released),
        key=lambda stats: (
            max(released[stats.match_id], stats.provenance.available_at + timedelta(microseconds=1)),
            stats.match_id,
            stats.player_id,
        ),
    )
    # An event whose record was published after it started is never a target:
    # its rows would read metadata not known at their as-of point. Its
    # results still count as history once released.
    targets: dict[EventId, list[Match]] = {}
    for match in matches:
        event = events[match.event_id]
        if (
            match.status is MatchStatus.COMPLETED
            and event.provenance.available_at < event_cutoff(event)
        ):
            targets.setdefault(match.event_id, []).append(match)
    rows: list[TrainingRow] = []
    next_match = next_stats = 0
    for event in sorted(
        (events[event_id] for event_id in targets),
        key=lambda event: (event.start_date, event.event_id),
    ):
        start = event_cutoff(event)
        first = next_match
        while next_match < len(matches) and released[matches[next_match].match_id] <= start:
            next_match += 1
        store.add_matches(matches[first:next_match])
        first = next_stats
        while next_stats < len(statistics) and (
            statistics[next_stats].match_id in store
            and statistics[next_stats].provenance.available_at < start
        ):
            next_stats += 1
        store.add_statistics(statistics[first:next_stats])
        for match in sorted(targets[event.event_id], key=lambda item: (item.round_number, item.match_id)):
            player1, player2 = sorted((match.player1_id, match.player2_id))
            rankings = {
                player: ranking
                for player in (player1, player2)
                if (ranking := window.ranking_as_of(match, player)) is not None
            }
            rows.append(
                TrainingRow(
                    season=event.start_date.year,
                    match_id=match.match_id,
                    features=store.match_features(
                        player1, player2, event, match.round_number, start, rankings
                    ),
                    outcome=int(match.winner_id == player1),
                )
            )
    store.add_matches(matches[next_match:])
    store.add_statistics(statistics[next_stats:])
    return AsOfFeatures(
        config=config,
        fold=window.fold.name,
        store=store,
        preprocessor=FeaturePreprocessor.fit(
            rows,
            [
                stats
                for stats in window.statistics
                if stats.match_id in played_ids
            ],
            config,
        ),
        training_rows=tuple(rows),
        as_of=window.cutoff,
    )


def _solve(matrix: list[list[float]], vector: list[float]) -> list[float]:
    """Cholesky solve of a symmetric positive-definite system."""
    size = len(vector)
    lower = [[0.0] * size for _ in range(size)]
    for i in range(size):
        for j in range(i + 1):
            total = matrix[i][j] - math.fsum(lower[i][k] * lower[j][k] for k in range(j))
            if i == j:
                lower[i][i] = math.sqrt(max(total, _RIDGE_FLOOR))
            else:
                lower[i][j] = total / lower[j][j]
    forward = [0.0] * size
    for i in range(size):
        forward[i] = (vector[i] - math.fsum(lower[i][k] * forward[k] for k in range(i))) / lower[i][i]
    solution = [0.0] * size
    for i in reversed(range(size)):
        solution[i] = (
            forward[i] - math.fsum(lower[k][i] * solution[k] for k in range(i + 1, size))
        ) / lower[i][i]
    return solution


def _penalised_loss(rows: Sequence[tuple[tuple[float, ...], int]], weights: Sequence[float], ridge: float) -> float:
    total = ridge * math.fsum(weight * weight for weight in weights) / 2
    for x, outcome in rows:
        margin = math.fsum(w * v for w, v in zip(weights, x))
        margin = margin if outcome else -margin
        total += math.log1p(math.exp(-margin)) if margin > 0 else -margin + math.log1p(math.exp(margin))
    return total


def fit_ridge_logistic(
    rows: Sequence[tuple[tuple[float, ...], int]], size: int, ridge: float, iterations: int
) -> tuple[float, ...]:
    """Ridge logistic regression without intercept (Newton with step halving)."""
    weights = [0.0] * size
    if not rows:
        return tuple(weights)
    ridge = max(ridge, _RIDGE_FLOOR)
    current = _penalised_loss(rows, weights, ridge)
    for _ in range(iterations):
        gradient = [ridge * weight for weight in weights]
        hessian = [[ridge if i == j else 0.0 for j in range(size)] for i in range(size)]
        for x, outcome in rows:
            probability = _sigmoid(math.fsum(w * v for w, v in zip(weights, x)))
            residual = probability - outcome
            curvature = probability * (1 - probability)
            for i in range(size):
                if x[i]:
                    gradient[i] += residual * x[i]
                    scaled = curvature * x[i]
                    row = hessian[i]
                    for j in range(i + 1):
                        if x[j]:
                            row[j] += scaled * x[j]
        for i in range(size):
            for j in range(i):
                hessian[j][i] = hessian[i][j]
        step = _solve(hessian, gradient)
        scale = 1.0
        for _ in range(40):
            candidate = [w - scale * s for w, s in zip(weights, step)]
            loss = _penalised_loss(rows, candidate, ridge)
            if loss <= current:
                break
            scale /= 2
        else:
            break
        improvement = current - loss
        weights, current = candidate, loss
        if improvement < 1e-12:
            break
    return tuple(weights)


class FeatureProbe:
    """Reference consumer of the features: ``sigmoid(w . transform(features))``.

    The vector is antisymmetric and there is no intercept, so a swapped context
    gets the exact complement. Uncalibrated; candidate training and selection
    belong to the model candidates, not here.
    """

    def __init__(self, features: AsOfFeatures, weights: tuple[float, ...]) -> None:
        self.features = features
        self.weights = weights
        parameters = features.elo_parameters
        self.model_version = (
            f"{PROBE_MODEL}:{features.fold}:{FEATURE_VERSION}"
            f":rows={len(features.training_rows)}:elo[{parameters.label()}]"
        )

    def observe(self, matches: Sequence[Match], cutoff: datetime) -> None:
        self.features.observe(matches, cutoff)

    def observe_statistics(self, statistics: Sequence[PlayerMatchStats], cutoff: datetime) -> None:
        self.features.observe_statistics(statistics, cutoff)

    def predict(self, context: PredictionContext) -> MatchProbability:
        features = self.features.features(context)
        preprocessor = self.features.preprocessor
        x = preprocessor.transform(features)
        probability = _sigmoid(math.fsum(w * v for w, v in zip(self.weights, x)))
        warnings = ["uncalibrated_feature_probe"]
        if not self.features.training_rows:
            warnings.append("no_training_rows")
        if not self.features.elo_parameters.tuned:
            warnings.append("untuned_elo_defaults")
        return MatchProbability(
            player1_id=context.player1_id,
            player2_id=context.player2_id,
            player1_win_probability=probability,
            model_version=self.model_version,
            calibration_version=None,
            cutoff=context.cutoff,
            context_digest=context.digest,
            coverage=preprocessor.coverage(features),
            warnings=tuple(warnings),
            includes_availability_risk=False,
        )


@dataclass(frozen=True)
class FeatureProbeFactory:
    """Fits the as-of features and the reference ridge logistic per fold."""

    name: str = "feature_probe"
    config: FeatureConfig = FeatureConfig()

    @property
    def config_digest(self) -> str:
        return digest_json({"model": PROBE_MODEL, "config": self.config.to_dict()})

    def fit(self, window: TrainingWindow) -> FeatureProbe:
        features = fit_features(window, self.config)
        preprocessor = features.preprocessor
        rows = [
            (preprocessor.transform(row.features), row.outcome) for row in features.training_rows
        ]
        weights = fit_ridge_logistic(
            rows, len(preprocessor.names), self.config.probe_ridge, self.config.probe_iterations
        )
        return FeatureProbe(features, weights)
