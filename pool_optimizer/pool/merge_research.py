"""Merge research-agent JSON deliverables into typed, cited observations.

Usage: .venv/bin/python -m pool.merge_research data/research_shanghai.json \\
    --tournament Shanghai [--registry REGISTRY.json]

The research file maps agent scope -> that agent's contract block. Verified
withdrawals and injury hazards become ``VerifiedWithdrawal`` and
``InjuryRisk`` observations in data/information.json (issue #17); each item is
a cited record::

    "withdrawals": [{"player": "Name", "citation": "https://...",
                     "published_at": "2026-10-28T09:00:00+00:00",
                     "certainty": 0.9, "expires_at": "2026-11-03T00:00:00+00:00",
                     "effective_at": "..."}],          # optional, default published_at
    "injury_risk": [{... the same fields ..., "probability": 0.08}]

Names resolve through the file's reviewed registry; unknown names refuse.
Each (scope, kind, player) is one source record, so re-merging an edited
research file supersedes that scope's earlier record. Scopes that agree are
separate citations applied once; scopes that disagree refuse the merge, as do
the retired bare forms (a list of names, a name -> hazard map) and research
``elo_delta``: only ``pool.calibrate`` market fits move Elo. A block holds
only ``withdrawals``, ``injury_risk``, ``h2h`` and ``notes``; any other field
refuses. ``h2h`` tilts still merge into data/form_overrides.json ``_h2h``; a
file with only ``h2h`` needs no information.json, registry or event binding.
Nothing is written unless everything merges, and the two files are replaced
together: both are staged first, and a failed replacement puts back what was
already replaced (or keeps a named backup if even that fails).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any

from tennis_api.models.canonical import EventId, Provenance
from tennis_api.models.identity import IdentityRegistry
from tennis_api.models.information import InjuryRisk, Observation, VerifiedWithdrawal

from .information import (
    INFORMATION_FILE,
    OVERRIDES_FILE,
    POOL_TOUR,
    StrengthInformation,
    bound_event,
    information_registry,
    load_legacy_overrides,
    prepare_information,
    replace_together,
    resolve_player,
    writers_lock,
)
from .parsers import norm

DATA = Path(__file__).resolve().parents[1] / "data"
SOURCE = "pool.merge_research"
RECORD_FIELDS = {"player", "citation", "published_at", "certainty", "expires_at"}
OPTIONAL_FIELDS = {"effective_at"}
KINDS = {"withdrawals": "verified_withdrawal", "injury_risk": "injury_risk"}
BLOCK_FIELDS = {*KINDS, "h2h", "notes"}


class ResearchRefused(ValueError):
    """A research file that does not follow the cited-record contract."""


def _time(value: Any, where: str) -> datetime:
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ResearchRefused(f"{where}: not an ISO-8601 time") from None
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ResearchRefused(f"{where}: the time needs a UTC offset")
    return moment


def _records(scope: str, block: dict[str, Any], field: str) -> list[dict[str, Any]]:
    items = block.get(field, [])
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ResearchRefused(
            f"{scope}.{field}: give a list of cited records "
            f"({', '.join(sorted(RECORD_FIELDS))}); bare names and name maps are retired"
        )
    required = RECORD_FIELDS | ({"probability"} if field == "injury_risk" else set())
    for item in items:
        keys = set(item)
        if not required <= keys <= required | OPTIONAL_FIELDS:
            raise ResearchRefused(
                f"{scope}.{field} record for {item.get('player')!r}: missing "
                f"{sorted(required - keys)}, unexpected {sorted(keys - required - OPTIONAL_FIELDS)}"
            )
        if not isinstance(item["citation"], str) or not item["citation"].strip():
            raise ResearchRefused(f"{scope}.{field} record for {item['player']!r}: no citation")
    return items


def research_blocks(research: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The contract blocks, checked: no research ``elo_delta``, no unknown fields."""
    blocks = {}
    for scope, block in research.items():
        if scope.startswith("_"):
            continue
        if not isinstance(block, dict):
            raise ResearchRefused(f"{scope}: a scope must be a contract block")
        if "elo_delta" in block:
            raise ResearchRefused(
                f"{scope}: research elo_delta is no longer applied (issue #17); only "
                "pool.calibrate market fits move Elo. Remove it."
            )
        unknown = sorted(set(block) - BLOCK_FIELDS)
        if unknown:
            raise ResearchRefused(
                f"{scope}: unknown fields {unknown}; a block holds only "
                f"{', '.join(sorted(BLOCK_FIELDS))}"
            )
        blocks[scope] = block
    return blocks


def research_observations(
    research: dict[str, Any],
    *,
    registry: IdentityRegistry,
    tournament: str,
    event_id: EventId,
    research_version: str,
    now: datetime,
) -> tuple[Observation, ...]:
    """Typed observations from a research file's withdrawals and hazards."""
    result = []
    for scope, block in research_blocks(research).items():
        for field, kind in KINDS.items():
            for item in _records(scope, block, field):
                where = f"{scope}.{field} record for {item['player']!r}"
                player = resolve_player(registry, item["player"], norm)
                published = _time(item["published_at"], where)
                try:
                    payload: VerifiedWithdrawal | InjuryRisk = (
                        VerifiedWithdrawal(withdrawn=True) if field == "withdrawals"
                        else InjuryRisk(probability=item["probability"]))
                    result.append(Observation(
                        player_id=player,
                        event_id=event_id,
                        tour=POOL_TOUR,
                        record_version=1,
                        provenance=Provenance(
                            source=SOURCE,
                            source_version=research_version,
                            source_record_id=f"{tournament}/{scope}/{kind}/{player}",
                            observed_at=published,
                            available_at=published,
                            ingested_at=now,
                        ),
                        citation=item["citation"],
                        certainty=item["certainty"],
                        effective_at=_time(item.get("effective_at", item["published_at"]), where),
                        expires_at=_time(item["expires_at"], where),
                        payload=payload,
                        registry_revision=registry.revision,
                        registry_digest=registry.digest,
                    ))
                except (TypeError, ValueError) as error:
                    raise ResearchRefused(f"{where}: {error}") from None
    return tuple(result)


def merge_h2h(research: dict[str, Any], payload: dict[str, Any]) -> list[list[Any]]:
    """``_h2h`` with the research tilts merged in, unchanged from before #17."""
    h2h = {(norm(a), norm(b)): (a, b, t) for a, b, t in payload.get("_h2h", [])}
    for block in research_blocks(research).values():
        for a, b, t in block.get("h2h", []):
            pair, rev = (norm(a), norm(b)), (norm(b), norm(a))
            if rev in h2h:
                raise ResearchRefused(f"h2h {a}/{b} given in both directions")
            h2h[pair] = (a, b, float(t))
    return [list(v) for v in h2h.values()]


def merge(
    research_path: Path,
    tournament: str,
    data_dir: Path = DATA,
    *,
    registry: IdentityRegistry | None = None,
    now: datetime | None = None,
) -> StrengthInformation:
    """Merge ``research_path`` for ``tournament``; returns what a run at
    ``now`` would apply. Nothing is written if anything is refused."""
    now = now or datetime.now(timezone.utc)
    raw = research_path.read_bytes()
    research = json.loads(raw)
    if not isinstance(research, dict):
        raise ResearchRefused(f"{research_path.name} must map scopes to contract blocks")
    path = data_dir / INFORMATION_FILE
    with writers_lock(data_dir):  # from reading both files to replacing them
        typed = any(_records(scope, block, field) for scope, block in research_blocks(research).items()
                    for field in KINDS)
        exists = path.exists()
        observations: tuple[Observation, ...] = ()
        if typed or exists:  # an h2h-only merge needs no typed file
            registry = information_registry(path, tournament, registry)
            event_id = bound_event(data_dir, tournament)
            observations = research_observations(
                research, registry=registry, tournament=tournament, event_id=event_id,
                research_version=f"{research_path.name} sha256:{hashlib.sha256(raw).hexdigest()[:16]}",
                now=now)
        overrides_path = data_dir / OVERRIDES_FILE
        payload = load_legacy_overrides(overrides_path, norm)
        h2h = merge_h2h(research, payload)
        information = StrengthInformation()
        writes: list[tuple[Path, str]] = []
        if typed or exists:
            text, information = prepare_information(
                path, norm, tournament=tournament, event_id=event_id, registry=registry,
                observations=observations, now=now, revision=f"{SOURCE}@{now.isoformat()}")
            writes.append((path, text))
        if h2h or "_h2h" in payload:
            payload["_h2h"] = h2h
            writes.append((overrides_path, json.dumps(payload, indent=2, ensure_ascii=False)))
        replace_together(writes)  # both files change, or neither
    print(f"merged {len(observations)} cited records -> {path}; "
          f"{len(h2h)} h2h -> {overrides_path}")
    print("\n".join(information.describe()))
    return information


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("research", type=Path)
    parser.add_argument("--tournament", required=True,
                        help="pool tournament name, bound in data/events.json")
    parser.add_argument("--registry", type=Path,
                        help="reviewed IdentityRegistry JSON, to create information.json")
    args = parser.parse_args(argv)
    given = (IdentityRegistry.from_dict(json.loads(args.registry.read_text(encoding="utf-8")))
             if args.registry else None)
    merge(args.research, args.tournament, registry=given)


if __name__ == "__main__":
    main()
