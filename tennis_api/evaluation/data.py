"""Evaluation datasets, frozen season splits, quarantine and the data gate.

Events are assigned whole to a partition by their start season. Records that
cannot be placed unambiguously are quarantined with a reason, never guessed.
A dataset that is not synthetic is refused unless the historical source policy's
evidence-derived gates allow both ingestion and paid-prize-pool use. Cited
information observations may travel with a dataset; the harness hands them to
candidates only through historical as-of snapshots (see ``harness``).
"""

from __future__ import annotations

from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
import hashlib
import json
from typing import Any, Callable, Hashable, Mapping, TypeVar

from tennis_api.models.canonical import (
    Event,
    EventId,
    Match,
    MatchId,
    MatchStatus,
    PlayerId,
    PlayerMatchStats,
    RankingSnapshot,
    Tour,
    played_position,
)
from tennis_api.models.information import (
    InformationCollection,
    MarketAdjustment,
    Observation,
)
from tennis_api.source_policy import evaluate_gates

FROZEN_SPLITS = {
    "train_seasons": (2000, 2022),
    "validation_seasons": (2023, 2024),
    "holdout_seasons": (2025, 2025),
    "shadow_seasons": (2026, 2026),
}
SPLIT_KEY = "event_start_season"
CUTOFF_POLICY = "prior_event_until_timing_verified"
REQUIRED_ACTIONS = ("automated_ingestion", "paid_prize_pool_use")
DECIDED = (MatchStatus.COMPLETED, MatchStatus.RETIRED, MatchStatus.WALKOVER)
_SYNTHETIC_PREFIX = "synthetic"
# The 2023/2024 legacy prediction outputs are regression fixtures, never
# training truth (see ``legacy_outputs``); no dataset may name them as source.
_LEGACY_PREFIX = "legacy"
_Record = TypeVar("_Record", PlayerMatchStats, RankingSnapshot)


class Partition(str, Enum):
    TRAIN = "train"
    VALIDATION = "validation"
    HOLDOUT = "holdout"
    SHADOW = "shadow"


class DatasetOrigin(str, Enum):
    SYNTHETIC = "synthetic"
    SOURCE = "source"


class DataGateBlocked(PermissionError):
    """A real dataset was offered while the source policy gates are blocked."""

    def __init__(self, unmet: tuple[str, ...]) -> None:
        super().__init__("real-data evaluation is blocked: " + ", ".join(unmet))
        self.unmet = unmet


def _season_range(value: object, name: str) -> tuple[int, int]:
    if (
        not isinstance(value, list)
        or len(value) != 2
        or not all(type(item) is int for item in value)
        or value[0] > value[1]
    ):
        raise ValueError(f"policy evaluation.{name} must be [first, last] seasons")
    return value[0], value[1]


@dataclass(frozen=True)
class SeasonSplits:
    """The policy's frozen partitions; any revision needs a new policy version."""

    train: tuple[int, int]
    validation: tuple[int, int]
    holdout: tuple[int, int]
    shadow: tuple[int, int]
    policy_version: str

    @classmethod
    def from_policy(cls, policy: Mapping[str, Any]) -> SeasonSplits:
        evaluation = policy.get("evaluation")
        coverage = policy.get("coverage")
        version = policy.get("policy_version")
        if not isinstance(evaluation, Mapping) or not isinstance(coverage, Mapping):
            raise ValueError("policy has no evaluation/coverage record")
        if not isinstance(version, str) or not version.strip():
            raise ValueError("policy has no policy_version")
        ranges = {
            name: _season_range(evaluation.get(name), name) for name in FROZEN_SPLITS
        }
        if ranges != FROZEN_SPLITS:
            raise ValueError(
                "policy splits differ from the frozen 2000-2022/2023-2024/2025/2026 "
                "partitions; predeclare a revision before modeling"
            )
        if (
            evaluation.get("split_key") != SPLIT_KEY
            or evaluation.get("ambiguous_boundary_records") != "quarantine"
            or evaluation.get("holdout_used_for_selection") is not False
            or coverage.get("feature_cutoff_policy") != CUTOFF_POLICY
        ):
            raise ValueError("policy split key, quarantine or cutoff rule changed")
        return cls(
            train=ranges["train_seasons"],
            validation=ranges["validation_seasons"],
            holdout=ranges["holdout_seasons"],
            shadow=ranges["shadow_seasons"],
            policy_version=version,
        )

    def partition(self, season: int) -> Partition | None:
        for partition, (first, last) in (
            (Partition.TRAIN, self.train),
            (Partition.VALIDATION, self.validation),
            (Partition.HOLDOUT, self.holdout),
            (Partition.SHADOW, self.shadow),
        ):
            if first <= season <= last:
                return partition
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "train_seasons": list(self.train),
            "validation_seasons": list(self.validation),
            "holdout_seasons": list(self.holdout),
            "shadow_seasons": list(self.shadow),
            "split_key": SPLIT_KEY,
            "feature_cutoff_policy": CUTOFF_POLICY,
            "policy_version": self.policy_version,
        }


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def digest_json(value: object) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class EvaluationDataset:
    """Canonical records plus a declared origin; nothing here is fetched.

    Every record's provenance source must equal ``source_id``. A synthetic
    dataset's ``source_id`` must start with ``synthetic`` so a real extract
    cannot be relabelled past the data gate.

    ``information`` is an optional collection of cited observations (news,
    injuries, withdrawals, analyst and market adjustments). It is part of the
    digest, so a holdout registration binds it. In a synthetic dataset every
    source it cites (observation, adjustment method and archive) must be
    synthetic too; a non-synthetic dataset carrying information is refused by
    ``require_data_permission`` until information sources have their own gate.
    """

    origin: DatasetOrigin
    source_id: str
    source_version: str
    events: tuple[Event, ...]
    matches: tuple[Match, ...]
    rankings: tuple[RankingSnapshot, ...] = ()
    statistics: tuple[PlayerMatchStats, ...] = ()
    information: InformationCollection | None = None

    def __post_init__(self) -> None:
        if not self.source_id.strip() or not self.source_version.strip():
            raise ValueError("dataset source id and version are required")
        if self.source_id.strip().lower().startswith(_LEGACY_PREFIX):
            raise ValueError(
                "legacy prediction outputs are regression fixtures, not training truth"
            )
        synthetic_id = self.source_id.startswith(_SYNTHETIC_PREFIX)
        if (self.origin is DatasetOrigin.SYNTHETIC) != synthetic_id:
            raise ValueError("only synthetic datasets may use a synthetic source id")
        records: tuple[Event | Match | RankingSnapshot | PlayerMatchStats, ...] = (
            *self.events,
            *self.matches,
            *self.rankings,
            *self.statistics,
        )
        if any(record.provenance.source != self.source_id for record in records):
            raise ValueError("every record's provenance must name the dataset source")
        if self.origin is DatasetOrigin.SYNTHETIC and self.information is not None:
            if not all(
                source.startswith(_SYNTHETIC_PREFIX)
                for item in self.information.observations
                for source in _information_sources(item)
            ):
                raise ValueError("synthetic datasets may only cite synthetic information")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "origin": self.origin.value,
            "source_id": self.source_id,
            "source_version": self.source_version,
            "events": sorted(
                (item.to_dict() for item in self.events), key=_canonical_json
            ),
            "matches": sorted(
                (item.to_dict() for item in self.matches), key=_canonical_json
            ),
            "rankings": sorted(
                (item.to_dict() for item in self.rankings), key=_canonical_json
            ),
            "statistics": sorted(
                (item.to_dict() for item in self.statistics), key=_canonical_json
            ),
        }
        if self.information is not None:
            # Only when present, so datasets without information keep their digest.
            payload["information"] = self.information.to_dict()
        return payload

    @property
    def digest(self) -> str:
        """Order-independent SHA-256 of every record and the declared origin."""
        return digest_json(self.to_dict())


def _information_sources(item: Observation) -> tuple[str, ...]:
    sources = [item.provenance.source]
    if item.historical_snapshot is not None:
        sources.append(item.historical_snapshot.source)
    if isinstance(item.payload, MarketAdjustment):
        sources.append(item.payload.provenance.source)
    return tuple(sources)


def require_data_permission(
    dataset: EvaluationDataset, policy: Mapping[str, Any], as_of: date
) -> None:
    """Refuse a non-synthetic dataset unless the policy evidence allows it.

    Synthetic fixtures need no source permission. Anything else must name the
    policy's selected source at its recorded revision, and ``evaluate_gates``
    must allow both automated ingestion and paid-prize-pool use. Information
    observations in a non-synthetic dataset are refused outright: no gate
    covers their sources yet.
    """
    if dataset.origin is DatasetOrigin.SYNTHETIC:
        return
    unmet: list[str] = []
    if dataset.information is not None:
        unmet.append("information_sources_not_gated")
    source = policy.get("source")
    source = source if isinstance(source, Mapping) else {}
    if dataset.source_id != source.get("id"):
        unmet.append("dataset_source_not_selected_in_policy")
    if dataset.source_version != source.get("revision"):
        unmet.append("dataset_revision_not_pinned_in_policy")
    decisions = evaluate_gates(policy, as_of)
    for action in REQUIRED_ACTIONS:
        unmet.extend(f"{action}:{reason}" for reason in decisions[action].unmet)
    if unmet:
        raise DataGateBlocked(tuple(unmet))


def event_cutoff(event: Event) -> datetime:
    """Prior-event rule: predictions for an event are made at its UTC start."""
    return datetime.combine(event.start_date, time.min, tzinfo=timezone.utc)


def _utc_date(value: datetime | date) -> date:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).date()
    return value


@dataclass(frozen=True)
class PreparedMatch:
    match: Match
    event: Event
    season: int
    partition: Partition
    release: datetime
    """Earliest cutoff at which the result may be known: after its event has
    ended and strictly after the record's availability."""

    @property
    def position(self) -> tuple[datetime, int]:
        """Play order: the result's time, or for an undated result its event
        start date then round (see ``played_position``)."""
        position = played_position(self.match)
        assert position is not None  # prepare() accepts only placeable results
        return position


class RankingIndex:
    """As-of rankings: latest ranking date among snapshots available pre-cutoff."""

    def __init__(self, rankings: tuple[RankingSnapshot, ...]) -> None:
        by_player: dict[tuple[PlayerId, Tour], list[RankingSnapshot]] = {}
        for ranking in rankings:
            by_player.setdefault((ranking.player_id, ranking.tour), []).append(ranking)
        self._times: dict[tuple[PlayerId, Tour], list[datetime]] = {}
        self._best: dict[tuple[PlayerId, Tour], list[RankingSnapshot]] = {}
        for key, items in by_player.items():
            items.sort(key=lambda item: (item.provenance.available_at, item.ranking_date))
            best: list[RankingSnapshot] = []
            for item in items:
                if not best or (item.ranking_date, item.provenance.available_at) >= (
                    best[-1].ranking_date,
                    best[-1].provenance.available_at,
                ):
                    best.append(item)
                else:
                    best.append(best[-1])
            self._times[key] = [item.provenance.available_at for item in items]
            self._best[key] = best

    def as_of(
        self, player_id: PlayerId, tour: Tour, cutoff: datetime
    ) -> RankingSnapshot | None:
        key = (player_id, tour)
        times = self._times.get(key)
        if not times:
            return None
        index = bisect_left(times, cutoff)  # strictly before the cutoff
        return self._best[key][index - 1] if index else None


@dataclass(frozen=True)
class PreparedData:
    """Accepted, partitioned records and the quarantine ledger."""

    splits: SeasonSplits
    events: Mapping[EventId, Event]
    event_partitions: Mapping[EventId, Partition]
    matches: tuple[PreparedMatch, ...]
    rankings: tuple[RankingSnapshot, ...]
    statistics: Mapping[MatchId, tuple[PlayerMatchStats, ...]]
    quarantined: Mapping[str, int] = field(default_factory=dict)
    information: InformationCollection | None = None
    ranking_index: RankingIndex = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "ranking_index", RankingIndex(self.rankings))


def _without_conflicts(
    records: list[_Record],
    key: Callable[[_Record], Hashable],
    reason: str,
    quarantine: Counter[str],
) -> list[_Record]:
    """Order-independent de-duplication: identical copies collapse to one,
    and every copy of a key with differing contents is quarantined."""
    groups: dict[Hashable, list[_Record]] = {}
    for record in records:
        groups.setdefault(key(record), []).append(record)
    kept: list[_Record] = []
    for group in groups.values():
        if len({_canonical_json(item.to_dict()) for item in group}) == 1:
            kept.append(group[0])
        else:
            quarantine[reason] += len(group)
    # Input order must never reach provider inputs or context digests.
    return sorted(kept, key=lambda item: _canonical_json(item.to_dict()))


def holdout_key(dataset: EvaluationDataset, splits: SeasonSplits) -> str:
    """Identity of the frozen holdout a claim consumes: source and seasons.

    It deliberately ignores the dataset digest, so editing training, validation
    or shadow records (or the holdout itself) never makes a fresh holdout.
    """
    first, last = splits.holdout
    return f"{dataset.source_id}:holdout:{first}-{last}"


def prepare(dataset: EvaluationDataset, splits: SeasonSplits) -> PreparedData:
    """Partition whole events by start season and quarantine ambiguous records."""
    quarantine: Counter[str] = Counter()
    events: dict[EventId, Event] = {}
    partitions: dict[EventId, Partition] = {}
    counts = Counter(event.event_id for event in dataset.events)
    for event in dataset.events:
        partition = splits.partition(event.start_date.year)
        if counts[event.event_id] > 1:
            quarantine["duplicate_event_id"] += 1  # every copy: none is authoritative
        elif event.tour is not Tour.ATP:
            quarantine["event_tour_out_of_scope"] += 1
        elif partition is None:
            quarantine["event_outside_planned_seasons"] += 1
        else:
            events[event.event_id] = event
            partitions[event.event_id] = partition
    matches: list[PreparedMatch] = []
    match_counts = Counter(match.match_id for match in dataset.matches)
    for match in dataset.matches:
        known = events.get(match.event_id)
        reason = None
        if match_counts[match.match_id] > 1:
            reason = "duplicate_match_id"
        elif known is None:
            reason = "unknown_or_quarantined_event"
        elif match.tour is not known.tour:
            reason = "match_tour_differs_from_event"
        elif match.round_number > known.round_count:
            reason = "round_outside_event"
        elif match.occurred_at is None:
            # The policy orders undated results by event start date then
            # round; the event supplies the date, nothing invents a time.
            if match.event_start_date is None:
                match = replace(match, event_start_date=known.start_date)
            elif match.event_start_date != known.start_date:
                reason = "event_start_date_differs_from_event"
        elif not known.start_date <= _utc_date(match.occurred_at) <= known.end_date:
            reason = "occurred_outside_event_dates"
        if reason is not None or known is None:
            quarantine[reason or "unknown_or_quarantined_event"] += 1
            continue
        event = known
        ended = datetime.combine(
            event.end_date + timedelta(days=1), time.min, tzinfo=timezone.utc
        )
        available = match.provenance.available_at + timedelta(microseconds=1)
        matches.append(
            PreparedMatch(
                match=match,
                event=event,
                season=event.start_date.year,
                partition=partitions[event.event_id],
                release=max(ended, available),
            )
        )
    accepted = {item.match.match_id: item.match for item in matches}
    statistics: dict[MatchId, list[PlayerMatchStats]] = {}
    kept_stats: list[PlayerMatchStats] = []
    for stats in dataset.statistics:
        target = accepted.get(stats.match_id)
        if target is None or stats.player_id not in (target.player1_id, target.player2_id):
            quarantine["statistics_without_accepted_match"] += 1
        elif target.status is MatchStatus.WALKOVER:
            quarantine["statistics_for_walkover"] += 1
        else:
            kept_stats.append(stats)
    for stats in _without_conflicts(
        kept_stats,
        lambda item: (item.match_id, item.player_id),
        "conflicting_statistics",
        quarantine,
    ):
        statistics.setdefault(stats.match_id, []).append(stats)
    in_scope = [item for item in dataset.rankings if item.tour is Tour.ATP]
    if len(in_scope) != len(dataset.rankings):
        quarantine["ranking_tour_out_of_scope"] += len(dataset.rankings) - len(in_scope)
    # Later-available corrections differ in availability and stay valid; two
    # different snapshots published at the same instant cannot be ordered.
    rankings = tuple(
        _without_conflicts(
            in_scope,
            lambda item: (item.player_id, item.tour, item.ranking_date, item.provenance.available_at),
            "conflicting_rankings",
            quarantine,
        )
    )
    matches.sort(key=lambda item: (item.release, item.match.match_id))
    return PreparedData(
        splits=splits,
        events=events,
        event_partitions=partitions,
        matches=tuple(matches),
        rankings=rankings,
        statistics={key: tuple(value) for key, value in statistics.items()},
        quarantined=dict(sorted(quarantine.items())),
        information=dataset.information,
    )
