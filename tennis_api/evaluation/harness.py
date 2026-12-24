"""Expanding-window evaluation of match-probability providers.

Each fold fits every candidate on training-season records known strictly before
the fold's first evaluation cutoff, then predicts the evaluation season's
events in chronological order through ``MatchProbabilityProvider.predict``.
Under the policy's prior-event rule an event is predicted at its UTC start:
history, rankings and statistics must be known before that instant, and a
result is known only after its whole event has ended. Incremental providers
receive later results through ``observe`` under the same rule, and their
statistics through ``observe_statistics`` once both the result and the
statistics record are known.

Cited information (news, injuries, withdrawals, analyst and market notes)
reaches candidates only as ``InformationSnapshot``s the harness cuts itself, in
historical-reconstruction mode at each event's start: an observation counts
only if it was available before then and an archived snapshot available before
then evidences it. Present-day imports without such evidence never qualify, so
backtests cannot see today's news. Fitting, tuning and calibration read
snapshots of training events only (``TrainingWindow.information``); evaluation
events reach ``observe_information`` just before they are predicted.

``evaluate_development`` covers training and validation seasons only.
``evaluate_holdout`` needs a ledger registration made beforehand and refuses a
repeated run unless a reason is recorded. The shadow season is never evaluated
retrospectively. Both refuse real datasets while the source gates are blocked.
"""

from __future__ import annotations

from collections import Counter
from bisect import insort
import copy
from dataclasses import dataclass, field
from datetime import date, datetime
import heapq
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

from tennis_api.evaluation.data import (
    DECIDED,
    EvaluationDataset,
    Partition,
    PreparedData,
    PreparedMatch,
    RankingIndex,
    SeasonSplits,
    digest_json,
    event_cutoff,
    holdout_key,
    prepare,
    require_data_permission,
)
from tennis_api.evaluation.metrics import MetricSummary, brier_score, log_loss, summarize
from tennis_api.evaluation.registry import (
    EvaluationLedger,
    EvaluationThresholds,
    HoldoutAccess,
    HoldoutRefused,
    Registration,
)
from tennis_api.models.canonical import (
    Event,
    EventId,
    Match,
    MatchId,
    MatchProbability,
    MatchProbabilityProvider,
    MatchStatus,
    PlayerId,
    PlayerMatchStats,
    PredictionContext,
    RankingSnapshot,
)
from tennis_api.models.information import (
    InformationCollection,
    InformationSnapshot,
    SnapshotMode,
)

HARNESS_VERSION = "evaluation-harness/1"
COHORT_DIMENSIONS = (
    "surface",
    "format",
    "level",
    "round",
    "favorite_rank_tier",
    "underdog_rank_tier",
)
RESERVED_SLOTS = ("elo", "surface_elo")


class PredictionUnavailable(Exception):
    """A provider's explicit refusal for one context; counted as a coverage gap."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ProviderContractError(RuntimeError):
    """A response violated the provider contract; the run stops."""


@dataclass(frozen=True)
class Fold:
    name: str
    partition: Partition
    train_seasons: tuple[int, int]
    eval_season: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "partition": self.partition.value,
            "train_seasons": list(self.train_seasons),
            "eval_season": self.eval_season,
        }


def development_folds(
    splits: SeasonSplits, eval_seasons: Sequence[int] | None = None
) -> tuple[Fold, ...]:
    """Expanding folds from the first training season; validation by default.

    Earlier training seasons may be evaluated for development diagnostics, but
    never the first one (nothing to train on), the holdout or the shadow season.
    """
    seasons = (
        tuple(range(splits.validation[0], splits.validation[1] + 1))
        if eval_seasons is None
        else tuple(eval_seasons)
    )
    if not seasons or len(set(seasons)) != len(seasons):
        raise ValueError("evaluation seasons must be unique and non-empty")
    folds = []
    for season in sorted(seasons):
        partition = splits.partition(season)
        if partition not in (Partition.TRAIN, Partition.VALIDATION) or season <= splits.train[0]:
            raise HoldoutRefused(
                f"season {season} is not a development evaluation season"
            )
        folds.append(
            Fold(f"{partition.value}-{season}", partition, (splits.train[0], season - 1), season)
        )
    return tuple(folds)


def holdout_fold(splits: SeasonSplits) -> Fold:
    season = splits.holdout[0]
    return Fold(f"holdout-{season}", Partition.HOLDOUT, (splits.train[0], season - 1), season)


@dataclass(frozen=True)
class EvaluationConfig:
    """Everything besides data and code that changes a result; digested into lineage."""

    seed: int = 2026
    bootstrap_replicates: int = 200
    reliability_bins: int = 10
    max_history_matches: int = 32
    include_retirements: bool = False
    check_symmetry: bool = True
    symmetry_tolerance: float = 1e-9

    def __post_init__(self) -> None:
        if (
            self.bootstrap_replicates < 0
            or self.reliability_bins < 1
            or self.max_history_matches < 0
            or not 0 <= self.symmetry_tolerance < 0.5
        ):
            raise ValueError("invalid evaluation configuration")

    def to_dict(self) -> dict[str, Any]:
        return {
            "harness_version": HARNESS_VERSION,
            "seed": self.seed,
            "bootstrap_replicates": self.bootstrap_replicates,
            "reliability_bins": self.reliability_bins,
            "max_history_matches": self.max_history_matches,
            "include_retirements": self.include_retirements,
            "check_symmetry": self.check_symmetry,
            "symmetry_tolerance": self.symmetry_tolerance,
        }

    @property
    def digest(self) -> str:
        return digest_json(self.to_dict())


@dataclass(frozen=True)
class TrainingWindow:
    """The only data a factory may fit on: training seasons known at ``cutoff``.

    Preprocessing (imputation values, scaling, coefficients) must be derived
    from this window alone. ``ranking_as_of`` applies the same availability
    rule to training examples.

    ``information`` holds at most one historical-reconstruction snapshot per
    training event, cut at that event's start and never after ``cutoff``;
    anything else is refused at construction, so a narrower window (for
    tuning or calibration) cannot carry later information either.
    """

    fold: Fold
    cutoff: datetime
    seed: int
    events: tuple[Event, ...]
    matches: tuple[Match, ...]
    rankings: tuple[RankingSnapshot, ...]
    statistics: tuple[PlayerMatchStats, ...]
    information: tuple[InformationSnapshot, ...] = ()
    _index: RankingIndex = field(init=False, repr=False, compare=False)
    _events: dict[str, Event] = field(init=False, repr=False, compare=False)
    _information: dict[EventId, InformationSnapshot] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "_index", RankingIndex(self.rankings))
        object.__setattr__(self, "_events", {event.event_id: event for event in self.events})
        snapshots: dict[EventId, InformationSnapshot] = {}
        for snapshot in self.information:
            event = (
                self._events.get(snapshot.event_id)
                if isinstance(snapshot, InformationSnapshot)
                else None
            )
            if (
                event is None
                or snapshot.mode is not SnapshotMode.HISTORICAL_RECONSTRUCTION
                or snapshot.cutoff != event_cutoff(event)
                or snapshot.cutoff > self.cutoff
                or snapshot.event_id in snapshots
            ):
                raise ValueError(
                    "training information must be one historical as-of snapshot per "
                    "training event, cut at its start and no later than the window cutoff"
                )
            snapshots[snapshot.event_id] = snapshot
        object.__setattr__(self, "_information", snapshots)

    def event(self, match: Match) -> Event:
        return self._events[match.event_id]

    def ranking_as_of(self, match: Match, player_id: PlayerId) -> RankingSnapshot | None:
        """The player's ranking known before that match's event started."""
        event = self.event(match)
        return self._index.as_of(player_id, event.tour, event_cutoff(event))

    def information_for(self, match: Match) -> InformationSnapshot | None:
        """The information known before that match's event started, or
        ``None`` when the run has no information collection."""
        return self._information.get(match.event_id)


class ProviderFactory(Protocol):
    """Fits one candidate per fold; the result is queried only via ``predict``.

    A fitted provider may also define ``observe(matches, cutoff)``; it then
    receives results that became known after the training cutoff, in order,
    before each later event is predicted. It never sees evaluation outcomes
    earlier than the prior-event rule allows. A provider that also defines
    ``observe_statistics(statistics, cutoff)`` receives, after ``observe``, the
    statistics of results delivered to it (or fitted on), each record once, at
    the first evaluated event start at which the result is known under the
    prior-event rule and the record itself was published strictly before.
    A provider that defines ``observe_information(snapshot)`` receives, when the
    dataset carries information, each evaluation event's historical snapshot
    (cut at its start) just before that event's matches are predicted.

    A factory whose own settings change its predictions should also expose a
    ``config_digest`` string; it is recorded in the lineage
    (``candidate_configs``) and must match a holdout registration.
    """

    @property
    def name(self) -> str: ...

    def fit(self, window: TrainingWindow) -> MatchProbabilityProvider: ...


class ProviderSlots:
    """Named candidate factories, with reserved slots for future rating models.

    ``elo`` and ``surface_elo`` stay reserved and unfilled until their models
    exist; resolving an unfilled slot fails instead of substituting another model.
    """

    def __init__(self, factories: Iterable[ProviderFactory] = ()) -> None:
        self._factories: dict[str, ProviderFactory | None] = {name: None for name in RESERVED_SLOTS}
        for factory in factories:
            self.register(factory)

    def register(self, factory: ProviderFactory) -> None:
        if self._factories.get(factory.name) is not None:
            raise ValueError(f"provider slot {factory.name!r} is already filled")
        self._factories[factory.name] = factory

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._factories))

    def resolve(self, names: Sequence[str]) -> tuple[ProviderFactory, ...]:
        resolved = []
        for name in names:
            if name not in self._factories:
                raise KeyError(f"unknown provider slot {name!r}")
            factory = self._factories[name]
            if factory is None:
                raise LookupError(f"provider slot {name!r} is reserved but not implemented")
            resolved.append(factory)
        return tuple(resolved)


def _rank_tier(ranking: RankingSnapshot | None) -> str:
    rank = None if ranking is None else ranking.rank
    if rank is None:
        return "unranked"
    if rank <= 10:
        return "top_10"
    if rank <= 50:
        return "11_50"
    if rank <= 100:
        return "51_100"
    return "101_plus"


def _round_label(round_number: int, round_count: int) -> str:
    remaining = round_count - round_number
    return {0: "final", 1: "semifinal", 2: "quarterfinal"}.get(
        remaining, f"round_of_{2 ** (remaining + 1)}"
    )


@dataclass(frozen=True)
class _Target:
    match: Match
    event: Event
    context: PredictionContext | None
    rejection: str | None
    outcome: int
    cohorts: Mapping[str, str]


@dataclass(frozen=True)
class _EventStep:
    event: Event
    cutoff: datetime
    newly_known: tuple[Match, ...]
    newly_known_statistics: tuple[PlayerMatchStats, ...]
    targets: tuple[_Target, ...]
    information: InformationSnapshot | None = None


@dataclass(frozen=True)
class ProviderFoldResult:
    provider: str
    model_versions: tuple[str, ...]
    calibration_versions: tuple[str | None, ...]
    eligible: int
    predicted: int
    coverage: float
    gaps: Mapping[str, int]
    overall: MetricSummary
    cohorts: Mapping[str, Mapping[str, MetricSummary]]
    low_sample_cohorts: tuple[str, ...]
    warnings: Mapping[str, int]
    predictions: tuple[tuple[str, float, int], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model_versions": list(self.model_versions),
            "calibration_versions": list(self.calibration_versions),
            "eligible": self.eligible,
            "predicted": self.predicted,
            "coverage": self.coverage,
            "gaps": dict(self.gaps),
            "overall": self.overall.to_dict(),
            "cohorts": {
                dimension: {value: summary.to_dict() for value, summary in values.items()}
                for dimension, values in self.cohorts.items()
            },
            "low_sample_cohorts": list(self.low_sample_cohorts),
            "warnings": dict(self.warnings),
        }


@dataclass(frozen=True)
class FoldResult:
    """``excluded`` counts evaluation-season results that are not targets
    (walkovers, withdrawals, unplayed and, by default, retirements)."""

    fold: Fold
    training_cutoff: datetime | None
    training_counts: Mapping[str, int]
    excluded: Mapping[str, int]
    providers: tuple[ProviderFoldResult, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "fold": self.fold.to_dict(),
            "training_cutoff": None
            if self.training_cutoff is None
            else self.training_cutoff.isoformat(),
            "training_counts": dict(self.training_counts),
            "excluded": dict(self.excluded),
            "providers": [item.to_dict() for item in self.providers],
        }


@dataclass(frozen=True)
class ThresholdResult:
    provider: str
    fold: str
    passed: bool
    failures: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "fold": self.fold,
            "passed": self.passed,
            "failures": list(self.failures),
        }


@dataclass(frozen=True)
class EvaluationReport:
    kind: str
    lineage: Mapping[str, Any]
    quarantined: Mapping[str, int]
    folds: tuple[FoldResult, ...]
    thresholds: tuple[ThresholdResult, ...]
    holdout_contaminated: bool = False
    ledger_tip_after_claim: str | None = None
    """Publish this outside the ledger (issue or PR) and reopen the ledger
    with it as ``anchor``; a ledger truncated before it then fails."""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "lineage": dict(self.lineage),
            "quarantined": dict(self.quarantined),
            "folds": [fold.to_dict() for fold in self.folds],
            "thresholds": [item.to_dict() for item in self.thresholds],
            "holdout_contaminated": self.holdout_contaminated,
            "ledger_tip_after_claim": self.ledger_tip_after_claim,
        }

    @property
    def digest(self) -> str:
        return digest_json(self.to_dict())


def _eligible(match: Match, config: EvaluationConfig) -> bool:
    if match.status is MatchStatus.COMPLETED:
        return True
    return config.include_retirements and match.status is MatchStatus.RETIRED


def _played_order(item: PreparedMatch) -> tuple[datetime, int, str]:
    return *item.position, item.match.match_id


class _StatisticsRelease:
    """Statistics of delivered results, released once their own record is
    published strictly before a cutoff; each record is delivered once."""

    def __init__(self, statistics: Mapping[MatchId, tuple[PlayerMatchStats, ...]]) -> None:
        self._statistics = statistics
        self._waiting: list[tuple[datetime, MatchId, PlayerId, PlayerMatchStats]] = []

    def add(self, match_ids: Iterable[MatchId], known_before: datetime | None = None) -> None:
        """Queue the statistics of newly delivered results, skipping records
        published before ``known_before`` (already in the training window)."""
        for match_id in match_ids:
            for stats in self._statistics.get(match_id, ()):
                if known_before is not None and stats.provenance.available_at < known_before:
                    continue
                heapq.heappush(
                    self._waiting,
                    (stats.provenance.available_at, stats.match_id, stats.player_id, stats),
                )

    def advance(self, cutoff: datetime) -> tuple[PlayerMatchStats, ...]:
        released = []
        while self._waiting and self._waiting[0][0] < cutoff:
            released.append(heapq.heappop(self._waiting)[3])
        return tuple(released)


class _HistoryIndex:
    """Known decided results per player.

    Results become visible in release order, but each player's list is kept in
    match-time order so the history cap keeps the most recently played results.
    """

    def __init__(self, data: PreparedData, allowed: Callable[[PreparedMatch], bool]) -> None:
        self._pending = [
            item for item in data.matches if item.match.status in DECIDED and allowed(item)
        ]  # already sorted by release time
        self._next = 0
        self._by_player: dict[PlayerId, list[PreparedMatch]] = {}
        self._statistics = data.statistics

    def advance(self, cutoff: datetime) -> tuple[PreparedMatch, ...]:
        released = []
        while self._next < len(self._pending) and self._pending[self._next].release <= cutoff:
            item = self._pending[self._next]
            self._next += 1
            released.append(item)
            for player in (item.match.player1_id, item.match.player2_id):
                insort(self._by_player.setdefault(player, []), item, key=_played_order)
        return tuple(released)

    def context_inputs(
        self, players: tuple[PlayerId, PlayerId], cutoff: datetime, limit: int
    ) -> tuple[tuple[Match, ...], tuple[PlayerMatchStats, ...]]:
        candidates: dict[str, PreparedMatch] = {}
        for player in players:
            for item in self._by_player.get(player, [])[-limit:] if limit else []:
                candidates[item.match.match_id] = item
        chosen = heapq.nlargest(limit, candidates.values(), key=_played_order)
        chosen.sort(key=_played_order)
        history = tuple(item.match for item in chosen)
        statistics = tuple(
            stats
            for match in history
            if match.status is not MatchStatus.WALKOVER
            for stats in self._statistics.get(match.match_id, ())
            if stats.provenance.available_at < cutoff
        )
        return history, statistics


def _historical_snapshot(
    collection: InformationCollection, event: Event, players: Iterable[PlayerId]
) -> InformationSnapshot:
    """The only way the harness reads information: archived evidence available
    strictly before the event starts, for that event and roster only."""
    return collection.as_of(
        cutoff=event_cutoff(event),
        event_id=event.event_id,
        tour=event.tour,
        player_ids=tuple(sorted(set(players))),
        mode=SnapshotMode.HISTORICAL_RECONSTRUCTION,
    )


def _build_steps(
    data: PreparedData, fold: Fold, config: EvaluationConfig
) -> tuple[datetime | None, TrainingWindow | None, tuple[_EventStep, ...], Counter[str]]:
    allowed_seasons = (fold.train_seasons[0], fold.eval_season)

    def allowed(item: PreparedMatch) -> bool:
        # Defence in depth: chronology already keeps later seasons out.
        return allowed_seasons[0] <= item.season <= allowed_seasons[1]

    eval_events = sorted(
        (
            event
            for event_id, event in data.events.items()
            if event.start_date.year == fold.eval_season
            and data.event_partitions[event_id] is fold.partition
        ),
        key=lambda event: (event_cutoff(event), event.event_id),
    )
    targets_by_event: dict[str, list[PreparedMatch]] = {}
    exclusions: Counter[str] = Counter()
    for item in data.matches:
        if item.season == fold.eval_season:
            if _eligible(item.match, config):
                targets_by_event.setdefault(item.event.event_id, []).append(item)
            else:
                exclusions[f"not_evaluated_status:{item.match.status.value}"] += 1
    eval_events = [event for event in eval_events if event.event_id in targets_by_event]
    if not eval_events:
        return None, None, (), exclusions
    fold_cutoff = event_cutoff(eval_events[0])
    # The event record itself must also be known by the cutoff; a later
    # correction would otherwise hand future metadata to the fit.
    train_matches = tuple(
        item.match
        for item in data.matches
        if fold.train_seasons[0] <= item.season <= fold.train_seasons[1]
        and item.release <= fold_cutoff
        and item.event.provenance.available_at < fold_cutoff
    )
    train_ids = {match.match_id for match in train_matches}
    train_event_ids = {match.event_id for match in train_matches}
    collection = data.information
    roster: dict[EventId, set[PlayerId]] = {}
    for item in data.matches:
        roster.setdefault(item.event.event_id, set()).update(
            (item.match.player1_id, item.match.player2_id)
        )
    train_roster: dict[EventId, set[PlayerId]] = {}
    for match in train_matches:
        train_roster.setdefault(match.event_id, set()).update(
            (match.player1_id, match.player2_id)
        )
    window = TrainingWindow(
        fold=fold,
        cutoff=fold_cutoff,
        seed=config.seed,
        events=tuple(
            event for event_id, event in sorted(data.events.items()) if event_id in train_event_ids
        ),
        matches=train_matches,
        rankings=tuple(
            ranking for ranking in data.rankings if ranking.provenance.available_at < fold_cutoff
        ),
        statistics=tuple(
            stats
            for match_id in sorted(train_ids)
            for stats in data.statistics.get(match_id, ())
            if stats.provenance.available_at < fold_cutoff
        ),
        information=()
        if collection is None
        else tuple(
            _historical_snapshot(collection, data.events[event_id], players)
            for event_id, players in sorted(train_roster.items())
        ),
    )
    history = _HistoryIndex(data, allowed)
    history.advance(fold_cutoff)
    # Statistics fitted on are in the window; later-published ones of fitted
    # results wait, like those of results delivered through ``observe``.
    statistics_release = _StatisticsRelease(data.statistics)
    statistics_release.add(sorted(train_ids), known_before=fold_cutoff)
    steps = []
    for event in eval_events:
        cutoff = event_cutoff(event)
        released = history.advance(cutoff)
        statistics_release.add(item.match.match_id for item in released)
        newly_known_statistics = statistics_release.advance(cutoff)
        targets = []
        for item in sorted(
            targets_by_event[event.event_id],
            key=lambda item: (item.match.round_number, item.match.match_id),
        ):
            match = item.match
            # Orientation never depends on the result: player1 is the smaller ID.
            player1, player2 = sorted((match.player1_id, match.player2_id))
            rankings = tuple(
                ranking
                for ranking in (
                    data.ranking_index.as_of(player, event.tour, cutoff)
                    for player in (player1, player2)
                )
                if ranking is not None
            )
            ranked = {ranking.player_id: ranking for ranking in rankings}
            tiers = sorted(
                (_rank_tier(ranked.get(player)) for player in (player1, player2)),
                key=("top_10", "11_50", "51_100", "101_plus", "unranked").index,
            )
            history_matches, statistics = history.context_inputs(
                (player1, player2), cutoff, config.max_history_matches
            )
            context: PredictionContext | None = None
            rejection = None
            try:
                context = PredictionContext(
                    event=event,
                    player1_id=player1,
                    player2_id=player2,
                    round_number=match.round_number,
                    cutoff=cutoff,
                    target_match_id=match.match_id,
                    rankings=rankings,
                    history=history_matches,
                    statistics=statistics,
                )
            except ValueError:
                rejection = "context_rejected"
            targets.append(
                _Target(
                    match=match,
                    event=event,
                    context=context,
                    rejection=rejection,
                    outcome=int(match.winner_id == player1),
                    cohorts={
                        "surface": match.surface.value,
                        "format": f"best_of_{match.best_of}",
                        "level": event.level,
                        "round": _round_label(match.round_number, event.round_count),
                        "favorite_rank_tier": tiers[0],
                        "underdog_rank_tier": tiers[1],
                    },
                )
            )
        steps.append(
            _EventStep(
                event=event,
                cutoff=cutoff,
                newly_known=tuple(item.match for item in released),
                newly_known_statistics=newly_known_statistics,
                targets=tuple(targets),
                information=None
                if collection is None
                else _historical_snapshot(collection, event, roster[event.event_id]),
            )
        )
    return fold_cutoff, window, tuple(steps), exclusions


def _checked(
    provider: MatchProbabilityProvider, context: PredictionContext
) -> MatchProbability:
    response = provider.predict(context)
    if not isinstance(response, MatchProbability):
        raise ProviderContractError("provider returned something other than MatchProbability")
    try:
        response.require_context(context)
    except ValueError as exc:
        raise ProviderContractError(str(exc)) from exc
    return response


def _lineage_of(response: MatchProbability) -> tuple[object, ...]:
    """Response metadata that must not depend on player orientation."""
    return (
        response.model_version,
        response.calibration_version,
        response.coverage,
        response.warnings,
        response.includes_availability_risk,
    )


def _run_provider(
    factory: ProviderFactory,
    window: TrainingWindow,
    steps: tuple[_EventStep, ...],
    config: EvaluationConfig,
    thresholds: EvaluationThresholds,
    provider: MatchProbabilityProvider | None = None,
) -> ProviderFoldResult:
    """``provider`` is ``factory``'s own fit on ``window``, when the caller keeps it."""
    if provider is None:
        provider = factory.fit(window)
    observe = getattr(provider, "observe", None)
    observe_statistics = getattr(provider, "observe_statistics", None)
    observe_information = getattr(provider, "observe_information", None)
    gaps: Counter[str] = Counter()
    warnings: Counter[str] = Counter()
    models: set[str] = set()
    calibrations: set[str | None] = set()
    rows: list[tuple[_Target, float]] = []
    eligible = 0
    for step in steps:
        if callable(observe):
            observe(step.newly_known, step.cutoff)
        if callable(observe_statistics):
            observe_statistics(step.newly_known_statistics, step.cutoff)
        if callable(observe_information) and step.information is not None:
            observe_information(step.information)
        for target in step.targets:
            eligible += 1
            if target.context is None:
                gaps[target.rejection or "context_rejected"] += 1
                continue
            try:
                response = _checked(provider, target.context)
                if config.check_symmetry:
                    mirrored = _checked(provider, target.context.swapped())
                    if (
                        abs(mirrored.player1_win_probability - (1 - response.player1_win_probability))
                        > config.symmetry_tolerance
                        or _lineage_of(mirrored) != _lineage_of(response)
                    ):
                        raise ProviderContractError(
                            "predict(context.swapped()) must complement predict(context) "
                            "with the same model, calibration, coverage and warnings"
                        )
            except PredictionUnavailable as exc:
                gaps[f"provider_unavailable:{exc.reason}"] += 1
                continue
            models.add(response.model_version)
            calibrations.add(response.calibration_version)
            warnings.update(response.warnings)
            warnings.update(f"missing:{name}" for name in response.coverage.missing)
            rows.append((target, response.player1_win_probability))

    def score(selected: list[tuple[_Target, float]], salt: str) -> MetricSummary:
        return summarize(
            [probability for _, probability in selected],
            [target.outcome for target, _ in selected],
            [target.event.event_id for target, _ in selected],
            bins=config.reliability_bins,
            replicates=config.bootstrap_replicates,
            seed=int(digest_json([config.seed, factory.name, window.fold.name, salt])[:12], 16),
            min_matches=thresholds.min_cohort_matches,
        )

    cohorts: dict[str, dict[str, MetricSummary]] = {}
    low_sample: list[str] = []
    for dimension in COHORT_DIMENSIONS:
        groups: dict[str, list[tuple[_Target, float]]] = {}
        for row in rows:
            groups.setdefault(row[0].cohorts[dimension], []).append(row)
        cohorts[dimension] = {
            value: score(groups[value], f"{dimension}={value}") for value in sorted(groups)
        }
        low_sample.extend(
            f"{dimension}={value}"
            for value, summary in cohorts[dimension].items()
            if summary.low_sample
        )
    return ProviderFoldResult(
        provider=factory.name,
        model_versions=tuple(sorted(models)),
        calibration_versions=tuple(
            sorted(calibrations, key=lambda version: (version is not None, version or ""))
        ),
        eligible=eligible,
        predicted=len(rows),
        coverage=len(rows) / eligible if eligible else 0.0,
        gaps=dict(sorted(gaps.items())),
        overall=score(rows, "overall"),
        cohorts=cohorts,
        low_sample_cohorts=tuple(low_sample),
        warnings=dict(sorted(warnings.items())),
        predictions=tuple(
            (target.match.match_id, probability, target.outcome) for target, probability in rows
        ),
    )


def _non_regression(
    item: ProviderFoldResult,
    baseline: ProviderFoldResult | None,
    thresholds: EvaluationThresholds,
) -> list[str]:
    """Compare losses on the matches both providers predicted, not each one's own set."""
    if baseline is None or not baseline.predictions:
        return ["baseline_missing"]
    reference = {match_id: probability for match_id, probability, _ in baseline.predictions}
    shared = [
        (probability, reference[match_id], outcome)
        for match_id, probability, outcome in item.predictions
        if match_id in reference
    ]
    if len(shared) < thresholds.min_fold_matches:
        return ["non_regression_not_established"]
    outcomes = [outcome for _, _, outcome in shared]
    candidate = [probability for probability, _, _ in shared]
    base = [probability for _, probability, _ in shared]
    failures = []
    if log_loss(candidate, outcomes) - log_loss(base, outcomes) > thresholds.max_log_loss_regression:
        failures.append("log_loss_regression")
    if brier_score(candidate, outcomes) - brier_score(base, outcomes) > thresholds.max_brier_regression:
        failures.append("brier_regression")
    return failures


def check_thresholds(
    folds: Sequence[FoldResult],
    thresholds: EvaluationThresholds,
    candidates: Sequence[str] = (),
) -> tuple[ThresholdResult, ...]:
    """Apply registered gates to every provider in every fold.

    A candidate in ``candidates`` with no result in a fold (for example a fold
    whose season holds only walkovers) fails rather than passing silently.
    """
    results = []
    for fold in folds:
        by_name = {item.provider: item for item in fold.providers}
        baseline = by_name.get(thresholds.baseline)
        for name in sorted(set(candidates) - set(by_name)):
            results.append(
                ThresholdResult(name, fold.fold.name, False, ("no_eligible_matches",))
            )
        for item in fold.providers:
            failures = []
            overall = item.overall
            if item.coverage < thresholds.min_coverage:
                failures.append("coverage_below_minimum")
            if item.predicted < thresholds.min_fold_matches:
                failures.append("fold_sample_below_minimum")
            if overall.ece is None or overall.ece > thresholds.max_ece:
                failures.append("ece_above_maximum")
            if (
                overall.calibration_in_the_large is None
                or abs(overall.calibration_in_the_large)
                > thresholds.max_calibration_in_the_large
            ):
                failures.append("calibration_in_the_large_above_maximum")
            if item.provider != thresholds.baseline:
                failures.extend(_non_regression(item, baseline, thresholds))
            results.append(
                ThresholdResult(item.provider, fold.fold.name, not failures, tuple(failures))
            )
    return tuple(results)


def _lineage(
    kind: str,
    dataset: EvaluationDataset,
    dataset_digest: str,
    splits: SeasonSplits,
    config: EvaluationConfig,
    code_version: str,
    run_at: datetime,
    folds: Sequence[FoldResult],
    candidates: Sequence[str],
    configs: Mapping[str, str],
    thresholds: EvaluationThresholds,
    registration: Registration | None,
) -> dict[str, Any]:
    lineage: dict[str, Any] = {
        "kind": kind,
        "run_at": run_at.isoformat(),
        "dataset_digest": dataset_digest,
        "dataset_origin": dataset.origin.value,
        "source_id": dataset.source_id,
        "source_version": dataset.source_version,
        "code_version": code_version,
        "config": config.to_dict(),
        "config_digest": config.digest,
        "seed": config.seed,
        "splits": splits.to_dict(),
        "candidates": sorted(candidates),
        "candidate_configs": dict(configs),
        "model_versions": {
            name: sorted(
                {
                    version
                    for fold in folds
                    for item in fold.providers
                    if item.provider == name
                    for version in item.model_versions
                }
            )
            for name in sorted(candidates)
        },
        "thresholds": thresholds.to_dict(),
        "registration_digest": None if registration is None else registration.digest,
        "candidate_configs_bound": None
        if registration is None
        else bool(registration.candidate_configs),
    }
    if dataset.information is not None:
        # Only when present, so runs without information keep their digest.
        lineage["information"] = {
            "revision": dataset.information.revision,
            "digest": dataset.information.digest,
            "snapshot_mode": SnapshotMode.HISTORICAL_RECONSTRUCTION.value,
        }
    return lineage


def _run(
    kind: str,
    dataset: EvaluationDataset,
    factories: Sequence[ProviderFactory],
    folds: Sequence[Fold],
    data: PreparedData,
    config: EvaluationConfig,
    thresholds: EvaluationThresholds,
) -> tuple[FoldResult, ...]:
    _provider_names(factories)
    results = []
    for fold in folds:
        cutoff, window, steps, exclusions = _build_steps(data, fold, config)
        if window is None:
            results.append(FoldResult(fold, None, {}, dict(sorted(exclusions.items())), ()))
            continue
        results.append(
            FoldResult(
                fold=fold,
                training_cutoff=cutoff,
                training_counts={
                    "events": len(window.events),
                    "matches": len(window.matches),
                    "rankings": len(window.rankings),
                    "statistics": len(window.statistics),
                },
                excluded=dict(sorted(exclusions.items())),
                providers=tuple(
                    _run_provider(factory, window, steps, config, thresholds)
                    for factory in factories
                ),
            )
        )
    return tuple(results)


def candidate_configs(factories: Sequence[ProviderFactory]) -> dict[str, str]:
    """``config_digest`` of each factory that declares one, by provider name."""
    configs = {}
    for factory in factories:
        digest = getattr(factory, "config_digest", None)
        if digest is not None:
            if not isinstance(digest, str) or not digest.strip():
                raise ValueError(f"provider {factory.name!r} has an invalid config_digest")
            configs[factory.name] = digest
    return dict(sorted(configs.items()))


def _provider_names(factories: Sequence[ProviderFactory]) -> list[str]:
    names = [factory.name for factory in factories]
    if not names or len(set(names)) != len(names) or any(not name.strip() for name in names):
        raise ValueError("provider names must be unique, non-blank and non-empty")
    return names


def _require_utc(run_at: datetime) -> None:
    if run_at.tzinfo is None or run_at.utcoffset() is None:
        raise ValueError("run_at must be timezone-aware")


def evaluate_development(
    dataset: EvaluationDataset,
    factories: Sequence[ProviderFactory],
    *,
    policy: Mapping[str, Any],
    as_of: date,
    code_version: str,
    run_at: datetime,
    config: EvaluationConfig = EvaluationConfig(),
    thresholds: EvaluationThresholds = EvaluationThresholds(),
    eval_seasons: Sequence[int] | None = None,
    ledger: EvaluationLedger | None = None,
) -> EvaluationReport:
    """Evaluate candidates on expanding development folds; the holdout is untouched."""
    _require_utc(run_at)
    names = _provider_names(factories)
    require_data_permission(dataset, policy, as_of)
    splits = SeasonSplits.from_policy(policy)
    folds = development_folds(splits, eval_seasons)
    data = prepare(dataset, splits)
    dataset_digest = dataset.digest
    results = _run("development", dataset, factories, folds, data, config, thresholds)
    lineage = _lineage(
        "development", dataset, dataset_digest, splits, config, code_version, run_at,
        results, names, candidate_configs(factories), thresholds, None,
    )
    report = EvaluationReport(
        kind="development",
        lineage=lineage,
        quarantined=data.quarantined,
        folds=results,
        thresholds=check_thresholds(results, thresholds, names),
    )
    if ledger is not None:
        ledger.record_run("development_run", lineage, {"report_digest": report.digest})
    return report


def evaluate_holdout(
    dataset: EvaluationDataset,
    factories: Sequence[ProviderFactory],
    *,
    policy: Mapping[str, Any],
    as_of: date,
    code_version: str,
    run_at: datetime,
    config: EvaluationConfig,
    ledger: EvaluationLedger,
    registration: Registration,
    override_reason: str | None = None,
    checkpoint: Callable[[EvaluationReport], None] | None = None,
) -> EvaluationReport:
    """Evaluate the registered candidates once on the frozen holdout season.

    The registration must already be in the ledger and must match this
    dataset, holdout identity, policy version, candidate set and configuration
    exactly, including each candidate's ``config_digest`` when the registration
    binds them; an unbound (older) registration runs but is marked
    ``candidate_configs_bound: false``. A repeated run on the same holdout (even with a changed dataset
    digest) is refused unless ``override_reason`` is given; it is then recorded
    and the report is marked contaminated, unfit for selection.

    ``checkpoint`` receives its own copy of the finished report before the run is
    recorded in the ledger, so a caller can save the only result before anything
    else can fail, and nothing it changes reaches the ledger or the returned report.
    """
    _require_utc(run_at)
    names = sorted(_provider_names(factories))
    require_data_permission(dataset, policy, as_of)
    splits = SeasonSplits.from_policy(policy)
    dataset_digest = dataset.digest
    if registration.holdout_key != holdout_key(dataset, splits):
        raise HoldoutRefused("registration names a different holdout")
    if registration.dataset_digest != dataset_digest:
        raise HoldoutRefused("registration names a different dataset")
    if registration.policy_version != splits.policy_version:
        raise HoldoutRefused("registration names a different policy version")
    if sorted(registration.candidates) != names:
        raise HoldoutRefused("candidates differ from the registration")
    if registration.config_digest != config.digest:
        raise HoldoutRefused("configuration differs from the registration")
    if registration.candidate_configs and dict(
        registration.candidate_configs
    ) != candidate_configs(factories):
        raise HoldoutRefused("candidate configurations differ from the registration")
    access = ledger.claim_holdout(registration, run_at, override_reason)
    try:
        return _finish_holdout(
            dataset, factories, splits, config, code_version, run_at, ledger,
            registration, names, dataset_digest, access, checkpoint,
        )
    except Exception as exc:
        # The claim stands whatever failed after it; surface its anchor.
        exc.add_note(f"holdout claim recorded; ledger tip after claim: {access.ledger_tip}")
        raise


def _finish_holdout(
    dataset: EvaluationDataset,
    factories: Sequence[ProviderFactory],
    splits: SeasonSplits,
    config: EvaluationConfig,
    code_version: str,
    run_at: datetime,
    ledger: EvaluationLedger,
    registration: Registration,
    names: Sequence[str],
    dataset_digest: str,
    access: HoldoutAccess,
    checkpoint: Callable[[EvaluationReport], None] | None,
) -> EvaluationReport:
    data = prepare(dataset, splits)
    folds = (holdout_fold(splits),)
    results = _run("holdout", dataset, factories, folds, data, config, registration.thresholds)
    lineage = _lineage(
        "holdout", dataset, dataset_digest, splits, config, code_version, run_at,
        results, names, candidate_configs(factories), registration.thresholds, registration,
    )
    report = EvaluationReport(
        kind="holdout",
        lineage=lineage,
        quarantined=data.quarantined,
        folds=results,
        thresholds=check_thresholds(results, registration.thresholds, names),
        holdout_contaminated=access.contaminated,
        ledger_tip_after_claim=access.ledger_tip,
    )
    if checkpoint is not None:
        checkpoint(copy.deepcopy(report))
    ledger.record_run(
        "holdout_run",
        lineage,
        {
            "report_digest": report.digest,
            "contaminated": access.contaminated,
            "prior_accesses": access.prior_accesses,
            "override_reason": access.override_reason,
            "candidate_configs_bound": bool(registration.candidate_configs),
        },
    )
    return report
