"""Typed information for the strength model (issue #17).

Withdrawals, injury hazards and market-fitted Elo deltas reach the live tool
only from an ``InformationSnapshot`` of cited observations, never from
name-keyed entries in ``form_overrides.json``:

- an active ``VerifiedWithdrawal`` withdraws the player;
- an active ``InjuryRisk`` sets the player's extra per-match hazard;
- an active ``MarketAdjustment`` in ``elo_points`` sets the player's Elo delta.

Each value is applied once per canonical player: equal values from several
records are separate citations, not deltas to add up. Conflicting values, and
market adjustments in probability units, refuse the run until resolved.
Stale, pending and missing information is reported and never applied.

``information.json`` holds ``{"tournament": <pool tournament name>,
"registry": IdentityRegistry, "snapshot": InformationSnapshot}``, the last two
as their version-1 JSON. ``events.json`` is a separately reviewed binding
``{"<pool tournament name>": "<canonical event ID>"}``; the file must name the
requested tournament and its snapshot must be for that tournament's bound
event, otherwise it is refused. Display names
come from the registry and must match the pool's draw spellings up to ``norm()``.

Freshness: the stored snapshot is re-cut at the time of the run, so validity
is judged then. A record that has expired by the run is stale and not
applied, and one that has become effective since the cut applies. A snapshot cut
after the run time is refused. Re-cutting never adds records: only those in
the file, all available and (for ``locally_known``) ingested before its cut,
can apply.
``form_overrides.json`` keeps only head-to-head tilts, ownership floors and
``_``-prefixed notes; any retired key there refuses the run.

Writers (``pool.calibrate``, ``pool.merge_research``) add observations with
``write_information``: names resolve through the file's reviewed registry,
re-written records supersede their earlier version, and the result is checked
with the same reader before anything is saved.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Callable, Iterator, Mapping, Sequence

from tennis_api.models.canonical import EventId, PlayerId, Tour
from tennis_api.models.identity import IdentityRegistry
from tennis_api.models.information import (
    AdjustmentUnit,
    InformationCollection,
    InformationKind,
    InformationSnapshot,
    InformationStatus,
    InjuryRisk,
    MarketAdjustment,
    Observation,
    SnapshotMode,
    VerifiedWithdrawal,
)

INFORMATION_FILE = "information.json"
# Held by a writer from reading its files to replacing them.
WRITERS_LOCK = ".pool-writers.lock"
EVENTS_FILE = "events.json"
OVERRIDES_FILE = "form_overrides.json"
APPLIED_KINDS = (
    InformationKind.VERIFIED_WITHDRAWAL,
    InformationKind.INJURY_RISK,
    InformationKind.MARKET_ADJUSTMENT,
)
# Legacy keys whose information now lives in typed observations.
RETIRED_KEYS = ("_withdrawals", "_injury_risk")
# The pool is an ATP pool; every snapshot it reads or writes is for this tour.
POOL_TOUR = Tour.ATP
# Writers cut just after their own ingestion time, which must precede the cut.
_CUT_AFTER_INGESTION = timedelta(microseconds=1)


class InformationRefused(ValueError):
    """Information the strength model must not guess about."""

    def __init__(self, reasons: tuple[str, ...]) -> None:
        super().__init__("information refused, resolve before running: " + "; ".join(reasons))
        self.reasons = reasons


@dataclass(frozen=True)
class StrengthInformation:
    """What the strength model applies, keyed by ``norm()``-style name keys.

    ``not_applied`` lists ``(name, kind, status)`` for every stale, pending or
    missing player and kind; none of it changes a rating, hazard or the draw.
    """

    elo_deltas: Mapping[str, float] = field(default_factory=dict)
    withdrawals: frozenset[str] = frozenset()
    injury_risk: Mapping[str, float] = field(default_factory=dict)
    not_applied: tuple[tuple[str, str, str], ...] = ()
    source: str = "no typed information file: nothing applied"

    def applied_names(self) -> frozenset[str]:
        return frozenset(self.elo_deltas) | self.withdrawals | frozenset(self.injury_risk)

    def describe(self) -> list[str]:
        lines = [
            f"information: {self.source}; {len(self.elo_deltas)} Elo deltas, "
            f"{len(self.withdrawals)} withdrawals, {len(self.injury_risk)} hazards applied"
        ]
        missing = sum(1 for _, _, status in self.not_applied if status == "missing")
        lines.extend(
            f"not applied: {name} {kind} is {status}"
            for name, kind, status in self.not_applied
            if status != "missing"
        )
        if missing:
            lines.append(f"not applied: {missing} player/kind pairs have no information")
        return lines


def read_information(
    snapshot: InformationSnapshot,
    names: Mapping[PlayerId, str],
    key: Callable[[str], str],
) -> StrengthInformation:
    """Apply-once view of a snapshot; ``key`` is the pool's name normalizer."""
    unnamed = [player for player in snapshot.player_ids if player not in names]
    if unnamed:
        raise InformationRefused(tuple(f"{player}: no display name" for player in unnamed))
    owners: dict[str, PlayerId] = {}
    for player in snapshot.player_ids:
        name_key = key(names[player])
        if not name_key or owners.setdefault(name_key, player) != player:
            raise InformationRefused(
                (f"{owners.get(name_key)} and {player} share the name key {name_key!r}",)
            )
    deltas: dict[str, float] = {}
    hazards: dict[str, float] = {}
    withdrawn: set[str] = set()
    not_applied: list[tuple[str, str, str]] = []
    refused: list[str] = []
    for player in snapshot.player_ids:
        name = names[player]
        name_key = key(name)
        for kind in APPLIED_KINDS:
            state = snapshot.state(player, kind)
            status = state.status
            if status is InformationStatus.CONFLICTING:
                refused.append(f"{name}: conflicting {kind.value}")
                continue
            if status is not InformationStatus.ACTIVE:
                not_applied.append((name, kind.value, status.value))
                continue
            # Every active record agrees: apply the value once.
            payload = state.active[0].payload
            if isinstance(payload, VerifiedWithdrawal):
                if payload.withdrawn:
                    withdrawn.add(name_key)
            elif isinstance(payload, InjuryRisk):
                hazards[name_key] = payload.probability
            elif isinstance(payload, MarketAdjustment):
                if payload.unit is not AdjustmentUnit.ELO_POINTS:
                    refused.append(
                        f"{name}: market adjustment in {payload.unit.value}; "
                        "the strength model needs elo_points"
                    )
                    continue
                deltas[name_key] = payload.value
    if refused:
        raise InformationRefused(tuple(refused))
    return StrengthInformation(
        elo_deltas=dict(sorted(deltas.items())),
        withdrawals=frozenset(withdrawn),
        injury_risk=dict(sorted(hazards.items())),
        not_applied=tuple(not_applied),
        source=(
            f"snapshot {snapshot.digest[:12]} of {snapshot.collection_revision} "
            f"at {snapshot.cutoff.isoformat()} ({snapshot.mode.value})"
        ),
    )


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for name, value in pairs:
        if name in result:
            raise ValueError(f"duplicate JSON key {name!r}")
        result[name] = value
    return result


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)


def load_event_binding(path: Path) -> dict[str, EventId]:
    """The reviewed pool-tournament -> canonical-event binding: one event per
    tournament and one tournament per event."""
    data = _read_json(path) if path.exists() else {}
    if not isinstance(data, dict) or not all(
        isinstance(name, str) and isinstance(event, str) and name and event
        for name, event in data.items()
    ):
        raise ValueError(f"{path.name} must map tournament names to event IDs")
    if len(set(data.values())) != len(data):
        raise ValueError(f"{path.name} binds one event to two tournaments")
    return {name: EventId(event) for name, event in data.items()}


def bound_event(data_dir: Path, tournament: str) -> EventId:
    """``tournament``'s reviewed canonical event from ``events.json``."""
    binding = load_event_binding(data_dir / EVENTS_FILE)
    if tournament not in binding:
        raise InformationRefused(
            (f"{tournament!r} has no reviewed canonical event in {EVENTS_FILE}",)
        )
    return binding[tournament]


def _read_document(
    path: Path, tournament: str
) -> tuple[IdentityRegistry, InformationSnapshot]:
    document = _read_json(path)
    if not isinstance(document, dict) or set(document) != {"tournament", "registry", "snapshot"}:
        raise ValueError(f"{path.name} must hold exactly 'tournament', 'registry' and 'snapshot'")
    if document["tournament"] != tournament:
        raise InformationRefused(
            (f"{path.name} is for {document['tournament']!r}, not {tournament!r}",)
        )
    registry = IdentityRegistry.from_dict(document["registry"])
    return registry, InformationSnapshot.from_dict(document["snapshot"])


def load_information(
    path: Path,
    key: Callable[[str], str],
    *,
    tournament: str,
    event_id: EventId,
    now: datetime,
) -> StrengthInformation:
    """Read ``information.json`` for ``tournament`` and judge it at ``now``.

    The file must name that tournament and its snapshot must be for
    ``event_id``, the tournament's reviewed canonical event. Its observations must have been
    resolved with the registry it carries, and its snapshot must not be cut
    after ``now``; the snapshot is then re-cut at ``now`` (see the module notes).
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("the run time must be timezone-aware")
    registry, stored = _read_document(path, tournament)
    if stored.event_id != event_id:
        raise InformationRefused(
            (f"{path.name} holds event {stored.event_id!r}, but {tournament!r} is bound "
             f"to {event_id!r}",)
        )
    if stored.cutoff > now:
        raise InformationRefused(
            (f"{path.name} was cut at {stored.cutoff.isoformat()}, after this run",)
        )
    snapshot = replace(stored, cutoff=now)
    for item in snapshot.observations:
        if (item.registry_revision, item.registry_digest) != (registry.revision, registry.digest):
            raise ValueError(f"{path.name}: an observation was resolved with another registry")
    names = {player.player_id: player.display_name for player in registry.players}
    return read_information(snapshot, names, key)


def information_registry(
    path: Path, tournament: str, registry: IdentityRegistry | None = None
) -> IdentityRegistry:
    """The reviewed registry a writer resolves names with: the one already in
    ``path``, or ``registry`` for a new file. A different registry for an
    existing file is refused, because its observations name the old one."""
    if not path.exists():
        if registry is None:
            raise InformationRefused(
                (f"{path.name} does not exist yet: give a reviewed IdentityRegistry",)
            )
        return registry
    stored, _ = _read_document(path, tournament)
    if registry is not None and registry.digest != stored.digest:
        raise InformationRefused(
            (f"{path.name} was written with registry {stored.revision!r}, "
             f"not {registry.revision!r}",)
        )
    return stored


def resolve_player(
    registry: IdentityRegistry, name: str, key: Callable[[str], str]
) -> PlayerId:
    """The one registry player whose display name matches ``name`` up to
    ``key()``, the rule the reader uses to find them in the draw. Unknown and
    ambiguous names are refused, never guessed."""
    wanted = key(name) if isinstance(name, str) else ""
    matches = sorted(
        player.player_id
        for player in registry.players
        if player.tour is POOL_TOUR and wanted and key(player.display_name) == wanted
    )
    if len(matches) != 1:
        problem = "matches several registry players" if matches else "has no reviewed registry player"
        raise InformationRefused((f"{name!r} {problem}",))
    return matches[0]


@contextlib.contextmanager
def writers_lock(directory: Path) -> Iterator[None]:
    """Serialize the pool writers in ``directory``: hold this around every
    read-prepare-replace sequence so concurrent runs never drop each other's
    records. It is not re-entrant."""
    import fcntl  # POSIX only, like the rest of the local pool tool

    with open(directory / WRITERS_LOCK, "a", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _discard(*paths: Path | None) -> None:
    """Best-effort removal of temporary files; a leftover never hides an error."""
    for path in paths:
        if path is not None:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)


def _stage(path: Path, data: bytes, kind: str) -> Path:
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=kind)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
    except BaseException:
        _discard(Path(name))
        raise
    return Path(name)


def write_text_atomic(path: Path, text: str) -> None:
    """Replace ``path`` with ``text`` (UTF-8) without ever leaving it half
    written: write a sibling temporary file, then rename it over ``path``."""
    replace_together(((path, text),))


def replace_together(writes: Sequence[tuple[Path, str]]) -> None:
    """Replace several files (UTF-8) so that either all change or none do.

    Every new file is staged beside its destination before any is replaced,
    and each existing file is first copied to a backup. If a replacement
    fails, the files already replaced are put back. Whatever cannot be put
    back is named in the error with the step to finish by hand (copy a kept
    backup over the file, or remove a file that did not exist before).
    """
    staged: list[tuple[Path, Path]] = []
    try:
        for path, text in writes:
            staged.append((path, _stage(path, text.encode("utf-8"), ".new")))
    except BaseException:
        _discard(*(temporary for _, temporary in staged))
        raise
    replaced: list[tuple[Path, Path | None]] = []
    try:
        for path, temporary in staged:
            backup = _stage(path, path.read_bytes(), ".bak") if path.exists() else None
            try:
                os.replace(temporary, path)
            except BaseException:
                _discard(backup)  # this file is unchanged
                raise
            replaced.append((path, backup))
    except BaseException as error:
        _discard(*(temporary for _, temporary in staged))
        steps: list[str] = []
        first: BaseException | None = None
        for path, backup in reversed(replaced):
            try:
                if backup is None:
                    path.unlink(missing_ok=True)
                else:
                    os.replace(backup, path)
            except BaseException as restore_error:
                first = first or restore_error
                steps.append(f"remove {path} (it did not exist before)" if backup is None
                             else f"copy {backup} over {path}")
        if first is not None:
            raise RuntimeError(
                f"could not undo a partial write after {error!r}; by hand: " + "; ".join(steps)
            ) from first
        raise
    _discard(*(backup for _, backup in replaced))


def _same_record(new: Observation, old: Observation) -> bool:
    """Equal apart from the version and when it was ingested."""

    def content(item: Observation) -> dict[str, Any]:
        data = item.to_dict()
        data.pop("record_version")
        data["provenance"] = dict(data["provenance"], ingested_at=None)
        return data

    return content(new) == content(old)


def write_information(
    path: Path,
    key: Callable[[str], str],
    *,
    tournament: str,
    event_id: EventId,
    registry: IdentityRegistry,
    observations: tuple[Observation, ...],
    now: datetime,
    revision: str,
) -> StrengthInformation:
    """Add ``observations`` to ``path`` under the writers' lock; see
    ``prepare_information``."""
    with writers_lock(path.parent):
        text, information = prepare_information(
            path, key, tournament=tournament, event_id=event_id, registry=registry,
            observations=observations, now=now, revision=revision)
        write_text_atomic(path, text)
    return information


def prepare_information(
    path: Path,
    key: Callable[[str], str],
    *,
    tournament: str,
    event_id: EventId,
    registry: IdentityRegistry,
    observations: tuple[Observation, ...],
    now: datetime,
    revision: str,
) -> tuple[str, StrengthInformation]:
    """The text of ``path`` with ``observations`` added and a new snapshot cut
    at ``now``, and what a run at ``now`` would apply. Nothing is written.

    Each new observation names a source record. A record already in the file
    with the same content is kept as it is; otherwise the new one is its next
    version and supersedes it. Every new observation must be ingested at
    ``now`` and visible in the new cut. The result is read back as the strength
    model reads it, so conflicts and unusable units refuse the write.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("the write time must be timezone-aware")
    if path.exists():
        stored_registry, stored = _read_document(path, tournament)
        if stored_registry.digest != registry.digest:
            raise InformationRefused((f"{path.name} was written with another registry",))
        if stored.event_id != event_id:
            raise InformationRefused(
                (f"{path.name} holds event {stored.event_id!r}, not {event_id!r}",)
            )
        if stored.cutoff > now + _CUT_AFTER_INGESTION:
            raise InformationRefused(
                (f"{path.name} was cut at {stored.cutoff.isoformat()}, after this write",)
            )
        if any(
            (item.registry_revision, item.registry_digest)
            != (registry.revision, registry.digest)
            for item in stored.observations
        ):
            raise ValueError(f"{path.name}: an observation was resolved with another registry")
        existing, roster = stored.observations, stored.player_ids
    else:
        existing, roster = (), ()
    latest = {
        (item.provenance.source, item.provenance.source_record_id): item for item in existing
    }
    added: list[Observation] = []
    seen: set[tuple[str, str | None]] = set()
    for item in observations:
        record = (item.provenance.source, item.provenance.source_record_id)
        if record in seen:
            raise InformationRefused((f"record {record[1]!r} is given twice",))
        seen.add(record)
        if (item.registry_revision, item.registry_digest) != (registry.revision, registry.digest):
            raise ValueError("an observation was resolved with another registry")
        if item.provenance.ingested_at != now:
            raise ValueError("new observations are ingested at the write time")
        previous = latest.get(record)
        if previous is not None:
            if _same_record(item, previous):
                continue
            item = replace(item, record_version=previous.record_version + 1)
        added.append(item)
    collection = InformationCollection(revision=revision, observations=existing + tuple(added))
    players = tuple(sorted(set(roster) | {item.player_id for item in added}))
    if not players:
        raise InformationRefused(("nothing to write",))
    snapshot = collection.as_of(
        cutoff=now + _CUT_AFTER_INGESTION,
        event_id=event_id,
        tour=POOL_TOUR,
        player_ids=players,
        mode=SnapshotMode.LOCALLY_KNOWN,
    )
    missing = set(added) - set(snapshot.observations)
    if missing:
        raise InformationRefused(
            tuple(
                f"record {item.provenance.source_record_id!r} is outside the event "
                "or not yet available"
                for item in sorted(missing, key=lambda item: str(item.provenance.source_record_id))
            )
        )
    names = {player.player_id: player.display_name for player in registry.players}
    information = read_information(snapshot, names, key)
    document = {
        "tournament": tournament,
        "registry": registry.to_dict(),
        "snapshot": snapshot.to_dict(),
    }
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n", information


def load_legacy_overrides(path: Path, key: Callable[[str], str]) -> dict[str, Any]:
    """The remaining legacy entries: ``_h2h``, ``_ownership_floor`` and notes.

    Name-keyed Elo deltas (``"name"`` or ``"name="``), ``_withdrawals`` and
    ``_injury_risk`` refuse the run rather than being silently ignored, as do
    duplicate JSON keys and floors for two spellings of one name.
    """
    if not path.exists():
        return {}
    data = _read_json(path)
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} must be a JSON object")
    retired = sorted(name for name in data if not name.startswith("_") or name in RETIRED_KEYS)
    if retired:
        raise ValueError(
            f"{path.name} still holds retired information keys {retired}: Elo deltas, "
            f"withdrawals and injury risk are now typed observations in {INFORMATION_FILE} "
            "(issue #17). Remove these keys."
        )
    floors = data.get("_ownership_floor", {})
    seen: dict[str, str] = {}
    for name in floors:
        if seen.setdefault(key(name), name) != name:
            raise ValueError(f"ownership floor given twice for {seen[key(name)]!r} and {name!r}")
    return data
