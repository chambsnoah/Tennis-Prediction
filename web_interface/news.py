"""Injury and withdrawal news for the pool dashboard, from one reviewed local file.

The operator keeps typed observations (``tennis_api.models.information``) in
``news.json`` inside the trusted pool directory. Nothing is fetched, and a request
never names the file. Each decision cuts the records at its information cutoff, so
a record that became available or was added at or after the cutoff is never used.

Owner decision (#27): news changes only the chance that a player withdraws before
their first match. A verified withdrawal sets it to 1 and an injury risk sets it to
the probability the operator typed. No tested evidence supports the size of that
probability, so it is an assumption. Match-winning probabilities never change.
Market adjustments and opinions are shown only. Old, conflicting and
not-yet-effective records are shown and never used.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

from tennis_api.models.canonical import Draw, EventId, PlayerId
from tennis_api.models.identity import IdentityRegistry
from tennis_api.models.information import (
    AnalystOpinion, InformationCollection, InformationKind, InformationSnapshot,
    InformationStatus, InjuryRisk, MarketAdjustment, Observation, VerifiedWithdrawal,
)
from tennis_pool.history import UsedObservation, json_digest, used_observations
from web_interface.errors import ServiceError
from web_interface.files import read_bounded

NEWS_FILE = "news.json"
NEWS_BYTES = 4 * 1024 * 1024
MAX_NEWS_RECORDS = 1_000
_LINEAGE = ("registry_revision", "registry_digest")


def _invalid() -> ServiceError:
    return ServiceError("invalid_news_input", 503)


def parse_news(data: object, *, registry: IdentityRegistry,
               event_ids: frozenset[EventId]) -> InformationCollection:
    """Validate a ``news.json`` document against the reviewed players and events."""
    if (not isinstance(data, dict)
            or set(data) != {"schema_version", "revision", "observations"}
            or type(data["schema_version"]) is not int or data["schema_version"] != 1
            or not isinstance(data["observations"], list)
            or len(data["observations"]) > MAX_NEWS_RECORDS):
        raise _invalid()
    tours = {p.player_id: p.tour for p in registry.players}
    digest = registry.digest  # hashes the whole registry, so only once
    observations = []
    try:
        for row in data["observations"]:
            # The app records which registry it checked the player against.
            if not isinstance(row, dict) or set(row) & set(_LINEAGE):
                raise _invalid()
            item = Observation.from_dict({**row, "registry_revision": registry.revision,
                                          "registry_digest": digest})
            # A mistyped ID would otherwise be ignored without a word.
            if tours.get(item.player_id) != item.tour:
                raise ServiceError("news_unknown_player", 422)
            if item.event_id not in event_ids:
                raise ServiceError("news_unknown_event", 422)
            observations.append(item)
        return InformationCollection(revision=data["revision"], observations=tuple(observations))
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        raise _invalid() from None


def load_news(root: Path, *, registry: IdentityRegistry,
              event_ids: frozenset[EventId]) -> InformationCollection | None:
    """Read ``news.json`` from the trusted pool directory; ``None`` when there is none."""
    try:
        raw = read_bounded(root, [NEWS_FILE], NEWS_BYTES, trusted=True,
                           missing="news_input_missing", too_large="news_input_too_large")
    except ServiceError as error:
        if error.code == "news_input_missing":
            return None
        raise
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise _invalid() from None
    return parse_news(data, registry=registry, event_ids=event_ids)


@dataclass(frozen=True)
class NewsReading:
    """What one decision takes from the news file, and what it leaves out."""

    snapshot: InformationSnapshot = field(repr=False)
    withdrawals: Mapping[PlayerId, float]
    used: tuple[Observation, ...] = field(repr=False)
    too_late: int
    outside_draw: tuple[PlayerId, ...]

    @property
    def digest(self) -> str:
        """Digest of the visible records; it does not move with the cutoff alone."""
        return json_digest([{k: v for k, v in item.to_dict().items() if k not in _LINEAGE}
                            for item in self.snapshot.observations])

    @property
    def used_records(self) -> tuple[UsedObservation, ...]:
        return used_observations(replace(self.snapshot, observations=self.used))

    def merge(self, base: tuple[tuple[PlayerId, float], ...]) -> tuple[tuple[PlayerId, float], ...]:
        """Base withdrawal probabilities, replaced for the players the news covers."""
        return tuple(sorted({**dict(base), **self.withdrawals}.items()))

    def _status(self, item: Observation) -> str:
        if item in self.used:
            return "used"
        state = self.snapshot.state(item.player_id, item.kind)
        if item in state.stale:
            return "old"
        if item in state.pending:
            return "not_yet"
        if state.status is InformationStatus.CONFLICTING:
            return "conflicting"
        if isinstance(item.payload, InjuryRisk):
            return "replaced"  # a verified withdrawal already decides this player
        return "shown_only"

    def coverage(self) -> list[str]:
        notes = ["News records set withdrawal chances only; match-winning probabilities do "
                 "not change, and a player without a listed chance is assumed to play."]
        counts = Counter(self._status(item) for item in self.snapshot.observations)
        left_out = [f"{count} {label}" for count, label in (
            (counts["old"], "out of date"), (counts["conflicting"], "conflicting"),
            (counts["not_yet"], "not in effect yet"),
            (self.too_late, "from after the information cutoff")) if count]
        if left_out:
            notes.append(f"Some news was not used: {', '.join(left_out)}.")
        if not any(state.active for state in self.snapshot.states):
            notes.append("The news file has no current news for any player in this draw.")
        return notes

    def to_dict(self) -> dict[str, object]:
        items = self.snapshot.observations
        current = {state.player_id for state in self.snapshot.states if state.active}
        return {
            "revision": self.snapshot.collection_revision,
            "digest": self.digest,
            "cutoff": self.snapshot.cutoff.isoformat(),
            "newest": max((i.provenance.available_at for i in items)).isoformat()
            if items else None,
            "players": len(self.snapshot.player_ids),
            "players_with_current_news": len(current),
            "too_late": self.too_late,
            "outside_draw": [{"player_id": p} for p in self.outside_draw],
            "withdrawals": [{"player_id": p, "probability": q}
                            for p, q in sorted(self.withdrawals.items())],
            "records": [{
                "player_id": item.player_id, "kind": item.kind.value,
                "status": self._status(item), **_content(item),
                "source": item.provenance.source, "citation": item.citation,
                "certainty": item.certainty,
                "available_at": item.provenance.available_at.isoformat(),
                "effective_at": item.effective_at.isoformat(),
                "expires_at": item.expires_at.isoformat(),
            } for item in sorted(items, key=lambda i: (i.player_id, i.kind.value,
                                                       i.provenance.available_at))],
        }


def _content(item: Observation) -> dict[str, object]:
    payload = item.payload
    if isinstance(payload, VerifiedWithdrawal):
        return {"withdrawn": payload.withdrawn}
    if isinstance(payload, InjuryRisk):
        return {"probability": payload.probability}
    if isinstance(payload, MarketAdjustment):
        return {"value": payload.value, "unit": payload.unit.value}
    assert isinstance(payload, AnalystOpinion)
    return {"text": payload.text}


def read_news(news: InformationCollection, draw: Draw, cutoff: datetime) -> NewsReading:
    """Cut the news at ``cutoff`` for this draw and derive the withdrawal chances."""
    event = draw.event
    players = tuple(s.player_id for s in draw.slots if s.player_id is not None)
    snapshot = news.as_of(cutoff=cutoff, event_id=event.event_id, tour=event.tour,
                          player_ids=players)
    chances: dict[PlayerId, float] = {}
    used: list[Observation] = []
    for player in snapshot.player_ids:
        out = snapshot.state(player, InformationKind.VERIFIED_WITHDRAWAL)
        risk = snapshot.state(player, InformationKind.INJURY_RISK)
        # An ACTIVE status means that every current record agrees.
        if out.status is InformationStatus.ACTIVE:
            verified = out.active[0].payload
            if isinstance(verified, VerifiedWithdrawal) and verified.withdrawn:
                chances[player] = 1.0
                used.extend(out.active)
                continue
        if risk.status is InformationStatus.ACTIVE:
            estimate = risk.active[0].payload
            if isinstance(estimate, InjuryRisk):
                chances[player] = estimate.probability
                used.extend(risk.active)
    here = [i for i in news.observations if i.event_id == event.event_id]
    known = [i for i in here if i.provenance.ingested_at < cutoff]
    return NewsReading(
        snapshot=snapshot, withdrawals=chances, used=tuple(used),
        # Availability never follows ingestion, so this covers both.
        too_late=len(here) - len(known),
        outside_draw=tuple(sorted({i.player_id for i in known} - set(players))))
