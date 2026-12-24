"""Chronological overall and surface-aware Elo baselines.

Two ``ProviderFactory`` candidates fill the harness's reserved slots:
``EloFactory()`` (``elo``) rates players on every surface together, and
``EloFactory(surface_aware=True)`` (``surface_elo``) adds a per-surface rating
shrunk towards the overall one.

**Ratings.** Players are keyed by canonical ``PlayerId``, never by name.
Completed and retired matches update ratings; walkovers, withdrawals and
unplayed matches do not. The update uses the conventional 400-point logistic
expectation, ``K_eff = K * (1 + boost * offset / (n + offset))`` for a player
with ``n`` earlier rated matches, and the surface the match was played on
(``Match.surface``, the event's actual surface). Between matches an overall
rating decays towards the prior with half-life ``half_life_days`` (no decay
when ``None``), and a surface rating decays towards the player's current
overall rating with the same half-life.

**Same-time results.** Matches are grouped by UTC date; on a date where any
match carries only a date, the whole date is one group, otherwise matches
group by identical timestamp. Every update in a group is computed from the
ratings before the group and the deltas are summed in match-ID order, so no
result in a group moves a rating used for another match of the same group,
and the input order of matches (within a round or anywhere else) never
changes a rating.

**Surface shrinkage.** A player's surface rating ``S`` starts at their overall
rating ``R`` the first time they play on that surface and is then updated
from surface-only expectations. The effective rating is
``R + n_s / (n_s + m) * (S - R)`` with ``n_s`` earlier matches on the surface
and shrinkage ``m`` (``inf`` gives the overall model). An unknown surface
uses the overall rating alone and is reported as missing ``surface_history``.

**Prediction.** ``P(player1) = sigmoid(slope * ln(10) * (E1 - E2) / 400)``
with no intercept, so swapping players complements it exactly. The slope is
fitted on training rows; a separate best-of-5 slope (the format effect) is
kept only when each format has ``min_format_rows`` tuning rows and
season-blocked cross-validation on the tuning seasons shows a held-out log-loss
gain over the pooled slope at least ``format_min_z`` standard errors above
zero (one by default: the one-standard-error rule). Otherwise it is dropped
and the model version says why. The format is the event's ``best_of`` because that is
what a prediction context carries. Probabilities are not calibrated beyond
these slopes.

**Tuning.** ``fit`` sees only the fold's ``TrainingWindow``. It replays the
window chronologically for every ``K`` and half-life in the grid and scores
each tuning-season match with the ratings known at its event's start: only
results whose event had ended and whose record was published before then,
the harness's own release rule. The configuration with
the lowest tuning log loss (shrinkage chosen the same way for the surface
model) wins, ties going to the earlier grid entry. Fewer than
``min_tuning_rows`` tuning rows fall back to documented defaults and warn
``untuned_defaults``. Nothing is read from validation, holdout or shadow
seasons beyond what the harness hands the fit.

**Priors for new and sparse players.** A player with no rated match is rated
at ``prior_rating`` (1500, the conventional Elo start; with per-player K the
updates are not zero-sum, so this is a fixed prior, not the pool mean) and
reported as missing ``elo_history`` with warning ``new_player_prior``. A
player with fewer than ``sparse_matches`` rated matches gets warning
``sparse_player_prior``; their boosted K moves them quickly away from the
prior. Both flags are orientation-independent. Every prediction depends only
on rating gaps, so moving ``prior_rating`` shifts every rating by one
constant and changes nothing. What places later debutants is
``newcomer_offset``: a player first rated ``newcomer_after_days`` (365) or
more after the state's first rated result starts at the prior plus that
offset. Both settings are left out of the configuration digest while they
keep their defaults (offset 0, 365 days), so earlier digests hold.

**Delivery order.** Accepted results are retained. A result dated on or
before the latest applied day rewinds to a checkpoint and replays, so ratings
never depend on the order or batching of deliveries. A repeated copy counts
once; a differing copy under a known match ID is refused.

**Leakage guards.** ``observe(matches, cutoff)`` refuses a result that was not
published, or not played, strictly before ``cutoff`` and refuses to move the
clock backwards; ``predict`` refuses a context whose cutoff precedes the
latest information in the ratings. The context's own history is never read.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import math
from typing import Any, Iterable, Mapping, Sequence

from tennis_api.evaluation.data import digest_json, event_cutoff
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
    PredictionContext,
    Surface,
    played_position,
)

OVERALL_MODEL = "elo_baseline/1"
SURFACE_MODEL = "surface_elo_baseline/1"
RATED_STATUSES = frozenset({MatchStatus.COMPLETED, MatchStatus.RETIRED})
_LN10 = math.log(10)
_RIDGE = 1e-6
_EPSILON = 1e-15


def _sigmoid(value: float) -> float:
    if value >= 0:
        return 1 / (1 + math.exp(-value))
    exp = math.exp(value)
    return exp / (1 + exp)


_NEWCOMER_OFFSET = 0.0
_NEWCOMER_AFTER_DAYS = 365.0


@dataclass(frozen=True)
class EloConfig:
    """Search grids, priors and fallbacks; the grids are searched per fold."""

    prior_rating: float = 1500.0
    update_scale: float = 400.0
    k_grid: tuple[float, ...] = (16.0, 24.0, 32.0, 48.0, 64.0)
    half_life_grid: tuple[float | None, ...] = (None, 365.0, 730.0)
    shrinkage_grid: tuple[float, ...] = (0.0, 4.0, 16.0, 64.0, math.inf)
    new_player_boost: float = 1.0
    new_player_offset: float = 5.0
    sparse_matches: int = 10
    tuning_seasons: int = 3
    min_tuning_rows: int = 100
    min_format_rows: int = 50
    format_min_z: float = 1.0
    default_k: float = 32.0
    default_half_life: float | None = None
    default_shrinkage: float = 16.0
    newton_iterations: int = 50
    newcomer_offset: float = _NEWCOMER_OFFSET
    """Added to ``prior_rating`` for a player first rated at least
    ``newcomer_after_days`` after the state's first rated result. A uniform
    prior only shifts every rating by one constant, so it never changes a
    prediction; this offset is what places later debutants (qualifiers,
    young players) relative to the established pool."""
    newcomer_after_days: float = _NEWCOMER_AFTER_DAYS

    def __post_init__(self) -> None:
        grids: tuple[tuple[Any, ...], ...] = (
            self.k_grid,
            self.half_life_grid,
            self.shrinkage_grid,
        )
        if any(not grid or len(set(grid)) != len(grid) for grid in grids):
            raise ValueError("Elo grids must be non-empty and unique")
        if any(k <= 0 or not math.isfinite(k) for k in (*self.k_grid, self.default_k)):
            raise ValueError("K values must be positive and finite")
        if any(
            half_life is not None and (half_life <= 0 or not math.isfinite(half_life))
            for half_life in (*self.half_life_grid, self.default_half_life)
        ):
            raise ValueError("half-lives must be positive and finite, or None")
        if any(m < 0 or math.isnan(m) for m in (*self.shrinkage_grid, self.default_shrinkage)):
            raise ValueError("surface shrinkage must be non-negative")
        if (
            not math.isfinite(self.prior_rating)
            or self.update_scale <= 0
            or self.new_player_boost < 0
            or self.new_player_offset <= 0
            or self.sparse_matches < 1
            or self.tuning_seasons < 1
            or self.min_tuning_rows < 1
            or self.min_format_rows < 1
            or math.isnan(self.format_min_z)
            or self.format_min_z < 0
            or self.newton_iterations < 1
            or not math.isfinite(self.newcomer_offset)
            or not math.isfinite(self.newcomer_after_days)
            or self.newcomer_after_days <= 0
        ):
            raise ValueError("invalid Elo configuration")

    def to_dict(self) -> dict[str, Any]:
        def number(value: float | None) -> float | str | None:
            return "inf" if value is not None and math.isinf(value) else value

        return {
            "prior_rating": self.prior_rating,
            "update_scale": self.update_scale,
            "k_grid": list(self.k_grid),
            "half_life_grid": list(self.half_life_grid),
            "shrinkage_grid": [number(m) for m in self.shrinkage_grid],
            "new_player_boost": self.new_player_boost,
            "new_player_offset": self.new_player_offset,
            "sparse_matches": self.sparse_matches,
            "tuning_seasons": self.tuning_seasons,
            "min_tuning_rows": self.min_tuning_rows,
            "min_format_rows": self.min_format_rows,
            "format_min_z": self.format_min_z,
            "default_k": self.default_k,
            "default_half_life": self.default_half_life,
            "default_shrinkage": number(self.default_shrinkage),
            "newton_iterations": self.newton_iterations,
            # Omitted when both are at their defaults, so earlier
            # configuration digests hold; any other value is bound.
            **(
                {
                    "newcomer_offset": self.newcomer_offset,
                    "newcomer_after_days": self.newcomer_after_days,
                }
                if (self.newcomer_offset, self.newcomer_after_days)
                != (_NEWCOMER_OFFSET, _NEWCOMER_AFTER_DAYS)
                else {}
            ),
        }


@dataclass(frozen=True)
class EloParameters:
    """What one fold's tuning chose; ``slope_bo5 == slope_bo3`` when the format
    effect was dropped."""

    k: float
    half_life_days: float | None
    shrinkage: float
    slope_bo3: float
    slope_bo5: float
    format_effect: bool
    format_decision: str
    tuned: bool
    tuning_rows: int
    tuning_log_loss: float | None

    def slope(self, best_of: int) -> float:
        return self.slope_bo5 if best_of == 5 else self.slope_bo3

    def label(self) -> str:
        half_life = "none" if self.half_life_days is None else f"{self.half_life_days:g}"
        shrinkage = "inf" if math.isinf(self.shrinkage) else f"{self.shrinkage:g}"
        return (
            f"k={self.k:g}:half_life={half_life}:shrinkage={shrinkage}"
            f":slope_bo3={self.slope_bo3:.6f}:slope_bo5={self.slope_bo5:.6f}"
            f":format={self.format_decision}:{'tuned' if self.tuned else 'untuned_defaults'}"
        )


def match_instant(value: datetime | date) -> datetime:
    """A date-only value counts as the end of its UTC day (known only after it)."""
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("match timestamps must be timezone-aware")
        return value.astimezone(timezone.utc)
    return datetime.combine(value, time.max, tzinfo=timezone.utc)


def _utc_day(value: datetime | date) -> date:
    return match_instant(value).date() if isinstance(value, datetime) else value


def rating_groups(matches: Iterable[Match]) -> list[tuple[datetime, tuple[Match, ...]]]:
    """Rated matches split into simultaneous groups, in chronological order.

    Matches on one UTC date form a single group when any of them carries only a
    date; otherwise they group by identical timestamp. Undated matches carrying
    their event start date group by event start date and round, at the start
    of that UTC day, ordered by round. Each group is sorted by match ID, so the
    input order never matters.
    """
    by_day: dict[date, list[Match]] = {}
    undated: dict[tuple[datetime, int], list[Match]] = {}
    for match in matches:
        if match.status not in RATED_STATUSES or match.winner_id is None:
            continue
        if match.occurred_at is None:
            position = played_position(match)
            if position is None:
                raise ValueError(f"match {match.match_id} has no time and cannot be rated")
            undated.setdefault(position, []).append(match)
            continue
        by_day.setdefault(_utc_day(match.occurred_at), []).append(match)
    ranked: list[tuple[datetime, int, tuple[Match, ...]]] = [
        (instant, round_number, tuple(sorted(items, key=lambda match: match.match_id)))
        for (instant, round_number), items in undated.items()
    ]
    for day, items in by_day.items():
        if any(type(match.occurred_at) is date for match in items):
            ranked.append(
                (
                    datetime.combine(day, time.max, tzinfo=timezone.utc),
                    0,
                    tuple(sorted(items, key=lambda match: match.match_id)),
                )
            )
            continue
        by_instant: dict[datetime, list[Match]] = {}
        for match in items:
            assert match.occurred_at is not None
            by_instant.setdefault(match_instant(match.occurred_at), []).append(match)
        ranked.extend(
            (instant, 0, tuple(sorted(group, key=lambda match: match.match_id)))
            for instant, group in by_instant.items()
        )
    ranked.sort(key=lambda item: (item[0], item[1]))
    return [(instant, group) for instant, _, group in ranked]


@dataclass
class _Rating:
    value: float
    matches: int
    last: datetime


@dataclass(frozen=True)
class _Checkpoint:
    instant: datetime
    overall: dict[PlayerId, _Rating]
    surface: dict[tuple[PlayerId, Surface], _Rating]


@dataclass(frozen=True)
class PlayerRating:
    overall: float
    matches: int
    surface: float | None
    surface_matches: int


class EloState:
    """Rating tables for one fold, always equal to a chronological replay.

    Every accepted result is retained. A batch whose results all fall on later
    UTC days than anything applied extends the ratings directly; any other
    batch rewinds to the latest checkpoint before its first day and replays
    the accepted results from there. The ratings therefore never depend on
    the order or the batches in which results are delivered.
    """

    MAX_CHECKPOINTS = 32

    def __init__(
        self,
        config: EloConfig,
        k: float,
        half_life_days: float | None,
        surface_aware: bool,
    ) -> None:
        self.config = config
        self.k = k
        self.half_life_days = half_life_days
        self.surface_aware = surface_aware
        self._overall: dict[PlayerId, _Rating] = {}
        self._surface: dict[tuple[PlayerId, Surface], _Rating] = {}
        self._accepted: dict[MatchId, Match] = {}
        self._expected_player1: dict[MatchId, float] = {}
        self._latest: datetime | None = None
        self._first: datetime | None = None
        self._checkpoints: list[_Checkpoint] = []

    @property
    def accepted(self) -> tuple[Match, ...]:
        """Every result delivered so far; a new state fed them has equal ratings."""
        return tuple(self._accepted.values())

    def _decay(self, last: datetime, at: datetime) -> float:
        if self.half_life_days is None:
            return 1.0
        days = max(0.0, (at - last).total_seconds() / 86400)
        return float(0.5 ** (days / self.half_life_days))

    def overall_at(self, player: PlayerId, at: datetime) -> tuple[float, int]:
        rating = self._overall.get(player)
        if rating is None:
            return self._debut(at), 0
        prior = self.config.prior_rating
        return prior + (rating.value - prior) * self._decay(rating.last, at), rating.matches

    def _debut(self, at: datetime) -> float:
        """The rating of a player without a rated result at ``at``."""
        config = self.config
        if (
            config.newcomer_offset
            and self._first is not None
            and (at - self._first).total_seconds() >= config.newcomer_after_days * 86400
        ):
            return config.prior_rating + config.newcomer_offset
        return config.prior_rating

    def surface_at(
        self, player: PlayerId, surface: Surface, overall: float, at: datetime
    ) -> tuple[float, int]:
        """A surface rating decays towards the player's current overall rating."""
        rating = self._surface.get((player, surface))
        if rating is None:
            return overall, 0
        return overall + (rating.value - overall) * self._decay(rating.last, at), rating.matches

    def rating(self, player: PlayerId, surface: Surface | None, at: datetime) -> PlayerRating:
        overall, matches = self.overall_at(player, at)
        if surface is None or surface is Surface.UNKNOWN or not self.surface_aware:
            return PlayerRating(overall, matches, None, 0)
        value, surface_matches = self.surface_at(player, surface, overall, at)
        return PlayerRating(overall, matches, value, surface_matches)

    def pre_match_expectation(self, match_id: MatchId) -> float | None:
        """P(the record's player1 wins) from the overall ratings before the
        match's group, or None for a match that is not rated.

        A replay after a late delivery recomputes it, so it never depends on
        the order or batching of deliveries either.
        """
        return self._expected_player1.get(match_id)

    def _k(self, matches: int) -> float:
        offset = self.config.new_player_offset
        return self.k * (1 + self.config.new_player_boost * offset / (matches + offset))

    def _expected(self, winner: float, loser: float) -> float:
        # Clamped so an extreme gap (a large newcomer offset) cannot overflow;
        # ordinary gaps are computed exactly as before.
        exponent = min(max((loser - winner) / self.config.update_scale, -300.0), 300.0)
        return 1 / (1 + 10**exponent)

    def apply(self, matches: Iterable[Match], *, checkpoint: bool = True) -> int:
        """Accept results and update the ratings; returns how many rated ones
        were new.

        A match ID seen before (in this batch or an earlier one) counts once;
        a differing copy under the same ID is refused.
        """
        fresh: dict[MatchId, Match] = {}
        for match in matches:
            known = self._accepted.get(match.match_id) or fresh.get(match.match_id)
            if known is not None:
                if known != match:
                    raise ValueError(f"conflicting copies of match {match.match_id}")
                continue
            fresh[match.match_id] = match
        groups = rating_groups(fresh.values())
        self._accepted.update(fresh)
        if not groups:
            return 0
        first_day = datetime.combine(groups[0][0].date(), time.min, tzinfo=timezone.utc)
        if self._latest is None or first_day > self._latest:
            for instant, group in groups:
                self._apply_group(instant, group)
        else:
            self._rewind(first_day)
        if checkpoint:
            self.checkpoint()
        return sum(len(group) for _, group in groups)

    def checkpoint(self) -> None:
        """Remember the current ratings so a late result replays from here."""
        if self._latest is None:
            return
        if self._checkpoints and self._checkpoints[-1].instant == self._latest:
            self._checkpoints.pop()
        self._checkpoints.append(
            _Checkpoint(self._latest, dict(self._overall), dict(self._surface))
        )
        del self._checkpoints[: -self.MAX_CHECKPOINTS]

    def _rewind(self, first_day: datetime) -> None:
        # A checkpoint covers whole days before first_day, so regrouping the
        # affected days (a date-only arrival merges its whole date) is exact.
        self._checkpoints = [item for item in self._checkpoints if item.instant < first_day]
        restored = self._checkpoints[-1] if self._checkpoints else None
        self._overall = {} if restored is None else dict(restored.overall)
        self._surface = {} if restored is None else dict(restored.surface)
        self._latest = None if restored is None else restored.instant
        if restored is None:
            self._first = None
        for instant, group in rating_groups(self._accepted.values()):
            if restored is None or instant > restored.instant:
                self._apply_group(instant, group)

    def _apply_group(self, instant: datetime, group: Sequence[Match]) -> None:
        players = {player for match in group for player in (match.player1_id, match.player2_id)}
        pre = {player: self.overall_at(player, instant) for player in players}
        deltas = {player: 0.0 for player in players}
        counts = {player: 0 for player in players}
        surface_pre: dict[tuple[PlayerId, Surface], tuple[float, int]] = {}
        surface_deltas: dict[tuple[PlayerId, Surface], float] = {}
        surface_counts: dict[tuple[PlayerId, Surface], int] = {}
        for match in sorted(group, key=lambda item: item.match_id):
            winner = match.winner_id
            assert winner is not None
            if winner not in (match.player1_id, match.player2_id):
                raise ValueError(f"match {match.match_id} names a winner who did not play")
            loser = match.player2_id if winner == match.player1_id else match.player1_id
            expected = self._expected(pre[winner][0], pre[loser][0])
            self._expected_player1[match.match_id] = (
                expected if winner == match.player1_id else 1 - expected
            )
            deltas[winner] += self._k(pre[winner][1]) * (1 - expected)
            deltas[loser] -= self._k(pre[loser][1]) * (1 - expected)
            counts[winner] += 1
            counts[loser] += 1
            if not self.surface_aware or match.surface is Surface.UNKNOWN:
                continue
            keys: tuple[tuple[PlayerId, Surface], tuple[PlayerId, Surface]] = (
                (winner, match.surface),
                (loser, match.surface),
            )
            for key in keys:
                if key not in surface_pre:
                    surface_pre[key] = self.surface_at(key[0], key[1], pre[key[0]][0], instant)
                    surface_deltas[key] = 0.0
                    surface_counts[key] = 0
            win_key, lose_key = keys
            expected = self._expected(surface_pre[win_key][0], surface_pre[lose_key][0])
            surface_deltas[win_key] += self._k(surface_pre[win_key][1]) * (1 - expected)
            surface_deltas[lose_key] -= self._k(surface_pre[lose_key][1]) * (1 - expected)
            surface_counts[win_key] += 1
            surface_counts[lose_key] += 1
        for player in players:
            value, matches = pre[player]
            self._overall[player] = _Rating(value + deltas[player], matches + counts[player], instant)
        for key, (value, matches) in surface_pre.items():
            self._surface[key] = _Rating(
                value + surface_deltas[key], matches + surface_counts[key], instant
            )
        self._latest = instant if self._latest is None else max(self._latest, instant)
        self._first = instant if self._first is None else min(self._first, instant)


def result_release(match: Match, event: Event) -> datetime:
    """When a training result counts as known: its event has ended and its
    record was published strictly before (the harness's release rule)."""
    ended = datetime.combine(event.end_date + timedelta(days=1), time.min, tzinfo=timezone.utc)
    return max(ended, match.provenance.available_at + timedelta(microseconds=1))


def _effective(rating: PlayerRating, shrinkage: float) -> float:
    if rating.surface is None or rating.surface_matches == 0 or math.isinf(shrinkage):
        return rating.overall
    weight = rating.surface_matches / (rating.surface_matches + shrinkage)
    return rating.overall + weight * (rating.surface - rating.overall)


@dataclass(frozen=True)
class _Row:
    season: int
    best_of: int
    outcome: int
    overall_gap: float
    deviation1: float
    surface_matches1: int
    deviation2: float
    surface_matches2: int

    def gap(self, shrinkage: float) -> float:
        if math.isinf(shrinkage):
            return self.overall_gap
        gap = self.overall_gap
        if self.surface_matches1:
            gap += self.surface_matches1 / (self.surface_matches1 + shrinkage) * self.deviation1
        if self.surface_matches2:
            gap -= self.surface_matches2 / (self.surface_matches2 + shrinkage) * self.deviation2
        return gap


def _row(state: EloState, match: Match, event: Event, at: datetime, season: int) -> _Row:
    player1, player2 = sorted((match.player1_id, match.player2_id))
    surface = None if event.surface is Surface.UNKNOWN else event.surface
    first = state.rating(player1, surface, at)
    second = state.rating(player2, surface, at)
    return _Row(
        season=season,
        best_of=event.best_of,
        outcome=int(match.winner_id == player1),
        overall_gap=first.overall - second.overall,
        deviation1=0.0 if first.surface is None else first.surface - first.overall,
        surface_matches1=first.surface_matches,
        deviation2=0.0 if second.surface is None else second.surface - second.overall,
        surface_matches2=second.surface_matches,
    )


def _objective(rows: Sequence[tuple[float, int]], slope: float) -> float:
    total = _RIDGE * slope * slope / 2
    for x, outcome in rows:
        margin = slope * x if outcome else -slope * x
        # -log(sigmoid(margin)), computed without overflow.
        total += math.log1p(math.exp(-margin)) if margin > 0 else -margin + math.log1p(
            math.exp(margin)
        )
    return total


def _fit_slope(rows: Sequence[tuple[float, int]], iterations: int) -> float:
    """One-parameter logistic fit with no intercept.

    Newton steps with step halving: a step is taken only if it lowers the
    ridge-penalised log loss, so the fit cannot oscillate or diverge.
    """
    if not rows:
        return 0.0
    slope = 1.0
    current = _objective(rows, slope)
    for _ in range(iterations):
        gradient = _RIDGE * slope
        curvature = _RIDGE
        for x, outcome in rows:
            probability = _sigmoid(slope * x)
            gradient += (probability - outcome) * x
            curvature += probability * (1 - probability) * x * x
        step = gradient / curvature
        for _ in range(60):
            candidate = _objective(rows, slope - step)
            if candidate <= current:
                break
            step /= 2
        else:
            break
        slope -= step
        improvement = current - candidate
        current = candidate
        if abs(step) < 1e-10 or improvement <= 0:
            break
    return slope


def _loss(rows: Sequence[tuple[float, int]], slope: float) -> float:
    total = 0.0
    for x, outcome in rows:
        probability = min(max(_sigmoid(slope * x), _EPSILON), 1 - _EPSILON)
        total -= math.log(probability if outcome else 1 - probability)
    return total


@dataclass(frozen=True)
class _Candidate:
    loss: float
    k: float
    half_life_days: float | None
    shrinkage: float
    slope: float


class EloProvider:
    """A fitted Elo candidate; ``observe`` extends it with later known results."""

    def __init__(
        self,
        state: EloState,
        parameters: EloParameters,
        *,
        model: str,
        fold: str,
        as_of: datetime,
        training_rows: int,
    ) -> None:
        self.state = state
        self.parameters = parameters
        self.fold = fold
        self.model_version = f"{model}:{fold}:{parameters.label()}"
        self._as_of = as_of
        self._training_rows = training_rows

    @property
    def training_rows(self) -> int:
        return self._training_rows

    @property
    def as_of(self) -> datetime:
        return self._as_of

    def observe(self, matches: Sequence[Match], cutoff: datetime) -> None:
        if cutoff < self._as_of:
            raise ValueError("observe() cannot move the rating clock backwards")
        for match in matches:
            if not match.provenance.available_at < cutoff:
                raise ValueError(f"result {match.match_id} was not published before {cutoff}")
            position = played_position(match)
            if position is not None and not position[0] < cutoff:
                raise ValueError(f"result {match.match_id} was not played before {cutoff}")
        self.state.apply(matches)
        self._as_of = cutoff

    def predict(self, context: PredictionContext) -> MatchProbability:
        if context.cutoff < self._as_of:
            raise PredictionUnavailable("context_precedes_rating_state")
        config = self.state.config
        event = context.event
        surface = None if event.surface is Surface.UNKNOWN else event.surface
        first = self.state.rating(context.player1_id, surface, context.cutoff)
        second = self.state.rating(context.player2_id, surface, context.cutoff)
        gap = _effective(first, self.parameters.shrinkage) - _effective(
            second, self.parameters.shrinkage
        )
        probability = _sigmoid(
            self.parameters.slope(event.best_of) * _LN10 * gap / config.update_scale
        )
        observed: list[str] = []
        missing: list[str] = []
        (observed if first.matches and second.matches else missing).append("elo_history")
        if self.state.surface_aware:
            known = surface is not None and first.surface_matches and second.surface_matches
            (observed if known else missing).append("surface_history")
        warnings = ["uncalibrated_elo_baseline"]
        counts = (first.matches, second.matches)
        if 0 in counts:
            warnings.append("new_player_prior")
        if any(0 < count < config.sparse_matches for count in counts):
            warnings.append("sparse_player_prior")
        if not self.parameters.tuned:
            warnings.append("untuned_defaults")
        if not self._training_rows:
            warnings.append("no_training_rows")
        return MatchProbability(
            player1_id=context.player1_id,
            player2_id=context.player2_id,
            player1_win_probability=probability,
            model_version=self.model_version,
            calibration_version=None,
            cutoff=context.cutoff,
            context_digest=context.digest,
            coverage=Coverage(observed=tuple(observed), missing=tuple(missing)),
            warnings=tuple(warnings),
            includes_availability_risk=False,
        )


@dataclass(frozen=True)
class EloFactory:
    """``elo`` (overall) or, with ``surface_aware``, ``surface_elo``."""

    surface_aware: bool = False
    config: EloConfig = EloConfig()

    @property
    def name(self) -> str:
        return "surface_elo" if self.surface_aware else "elo"

    @property
    def model(self) -> str:
        return SURFACE_MODEL if self.surface_aware else OVERALL_MODEL

    @property
    def config_digest(self) -> str:
        """Binds every ``EloConfig`` setting into lineage and registrations."""
        return digest_json({"model": self.model, "config": self.config.to_dict()})

    def fit(self, window: TrainingWindow) -> EloProvider:
        config = self.config
        events = {event.event_id: event for event in window.events}
        rated = [
            match
            for match in window.matches
            if match.status in RATED_STATUSES and match.event_id in events
        ]
        release = {match.match_id: result_release(match, events[match.event_id]) for match in rated}
        by_release = sorted(rated, key=lambda match: (release[match.match_id], match.match_id))
        seasons = sorted({events[match.event_id].start_date.year for match in rated})
        tuning_count = min(config.tuning_seasons, max(1, len(seasons) - 1))
        tuning_seasons = set(seasons[-tuning_count:])
        # As for feature rows: an event whose record was published after it
        # started (a draw size counted from its results, #99) is never a
        # tuning target; its results still count as history once released.
        targets: dict[EventId, list[Match]] = {}
        for match in rated:
            event = events[match.event_id]
            if (
                match.status is MatchStatus.COMPLETED
                and event.start_date.year in tuning_seasons
                and event.provenance.available_at < event_cutoff(event)
            ):
                targets.setdefault(event.event_id, []).append(match)
        target_events = sorted(
            (events[event_id] for event_id in targets),
            key=lambda event: (event.start_date, event.event_id),
        )
        tuning_rows = sum(len(items) for items in targets.values())
        shrinkages = config.shrinkage_grid if self.surface_aware else (math.inf,)
        if tuning_rows < config.min_tuning_rows:
            state = EloState(config, config.default_k, config.default_half_life, self.surface_aware)
            state.apply(rated)
            parameters = EloParameters(
                k=config.default_k,
                half_life_days=config.default_half_life,
                shrinkage=config.default_shrinkage if self.surface_aware else math.inf,
                slope_bo3=1.0,
                slope_bo5=1.0,
                format_effect=False,
                format_decision="dropped_untuned",
                tuned=False,
                tuning_rows=tuning_rows,
                tuning_log_loss=None,
            )
            return EloProvider(
                state, parameters, model=self.model, fold=window.fold.name,
                as_of=window.cutoff, training_rows=len(rated),
            )
        best: tuple[_Candidate, EloState, list[_Row]] | None = None
        for k in config.k_grid:
            for half_life in config.half_life_grid:
                state, rows = self._replay(by_release, release, target_events, targets, k, half_life)
                for shrinkage in shrinkages:
                    xs = [
                        (row.gap(shrinkage) * _LN10 / config.update_scale, row.outcome)
                        for row in rows
                    ]
                    slope = _fit_slope(xs, config.newton_iterations)
                    candidate = _Candidate(_loss(xs, slope), k, half_life, shrinkage, slope)
                    if best is None or candidate.loss < best[0].loss:
                        best = (candidate, state, rows)
        assert best is not None
        chosen, state, rows = best
        slope_bo3, slope_bo5, decision = self._format_effect(rows, chosen)
        parameters = EloParameters(
            k=chosen.k,
            half_life_days=chosen.half_life_days,
            shrinkage=chosen.shrinkage,
            slope_bo3=slope_bo3,
            slope_bo5=slope_bo5,
            format_effect=decision == "kept",
            format_decision=decision,
            tuned=True,
            tuning_rows=len(rows),
            tuning_log_loss=chosen.loss / len(rows),
        )
        return EloProvider(
            state, parameters, model=self.model, fold=window.fold.name,
            as_of=window.cutoff, training_rows=len(rated),
        )

    def _replay(
        self,
        by_release: Sequence[Match],
        release: Mapping[MatchId, datetime],
        target_events: Sequence[Event],
        targets: Mapping[EventId, list[Match]],
        k: float,
        half_life: float | None,
    ) -> tuple[EloState, list[_Row]]:
        """Rate the window as the harness would, scoring each tuning event at
        its start with only the results released by then (the same rule as
        ``PreparedMatch.release``: event ended and record published)."""
        state = EloState(self.config, k, half_life, self.surface_aware)
        rows: list[_Row] = []
        position = 0
        for event in target_events:
            start = datetime.combine(event.start_date, time.min, tzinfo=timezone.utc)
            batch_start = position
            while position < len(by_release) and release[by_release[position].match_id] <= start:
                position += 1
            state.apply(by_release[batch_start:position])
            for match in sorted(targets[event.event_id], key=lambda item: item.match_id):
                rows.append(_row(state, match, event, start, event.start_date.year))
        state.apply(by_release[position:])
        return state, rows

    def _format_effect(self, rows: Sequence[_Row], chosen: _Candidate) -> tuple[float, float, str]:
        """Keep a separate best-of-5 slope only if season-blocked CV supports it."""
        config = self.config
        scale = _LN10 / config.update_scale
        xs = [(row.gap(chosen.shrinkage) * scale, row.outcome, row) for row in rows]
        pooled = chosen.slope
        formats = {fmt: sum(1 for row in rows if row.best_of == fmt) for fmt in (3, 5)}
        if min(formats.values()) < config.min_format_rows:
            return pooled, pooled, "dropped_insufficient_rows"
        seasons = sorted({row.season for row in rows})
        if len(seasons) < 2:
            return pooled, pooled, "dropped_unvalidated"
        # Per-row held-out gain of the split slopes over the pooled slope.
        gains: list[float] = []
        for season in seasons:
            train = [(x, y, row) for x, y, row in xs if row.season != season]
            pooled_slope = _fit_slope([(x, y) for x, y, _ in train], config.newton_iterations)
            split = {}
            for fmt in (3, 5):
                part = [(x, y) for x, y, row in train if row.best_of == fmt]
                split[fmt] = _fit_slope(part, config.newton_iterations) if part else pooled_slope
            gains.extend(
                _loss([(x, y)], pooled_slope) - _loss([(x, y)], split[row.best_of])
                for x, y, row in xs
                if row.season == season
            )
        mean = sum(gains) / len(gains)
        variance = sum((gain - mean) ** 2 for gain in gains) / max(1, len(gains) - 1)
        if mean <= config.format_min_z * math.sqrt(variance / len(gains)):
            return pooled, pooled, "dropped_not_validated"
        slopes = [
            _fit_slope([(x, y) for x, y, row in xs if row.best_of == fmt], config.newton_iterations)
            for fmt in (3, 5)
        ]
        return slopes[0], slopes[1], "kept"
