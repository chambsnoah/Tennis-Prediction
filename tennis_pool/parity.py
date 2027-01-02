"""Local check of scoring and season accounting against the private workbooks (#76).

``python -m tennis_pool.parity --events DIR --season FILE --out DIR --allow-provisional``
reads the finished event workbooks (``NN - <Event>.xlsm``, NN being the pool
order) and the season summary workbook. It never writes to them. It

1. reads each event's results sheet on its own and counts every distinct
   player-event row, then compares it with ``results.score_tournament``;
2. rebuilds each entry's season from the season workbook's event sheets (five
   picks, their substitutes, the spreadsheet flag) and the points scored here,
   never the workbook's points;
3. reconciles that season with the workbook's banks, uses and standings.

The commissioner's file replaces withdrawn players in place, so a ledger built
from the sheets as listed is compared with the banks and uses, and a second one
with the players who finally scored is compared with the standings. Notes count
where the sheets go against an assumed pool rule; they are evidence, not errors.

What is printed is safe to share: counts, digests, fixed codes and pass/fail.
``details.json`` in the new ``--out`` folder names people and players. Keep it
private. Workbook evidence is not commissioner confirmation of any rule.

Limits that the output repeats as counts or notes: the draw sheet does not mark
walkovers, so every decided match is scored as played; a blank draw rank means
unranked; event dates are placeholders that only keep the events in order; picks
the commissioner drew at random look like submitted ones.
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Iterable
import warnings

from tennis_api.models.canonical import (
    Draw, Event, EventId, Match, MatchId, MatchStatus, Player, PlayerId, Provenance,
    RankingSnapshot, Surface, Tour,
)
from tennis_api.models.identity import IdentityRegistry, ReviewedAlias, _normalized
from tennis_pool.ledger import (
    Accepted, ApprovedActivation, Band, EventPoints, EventTerms, LedgerRecord, Pair,
    ReconciliationDifference, SeasonLedger, Selection, Submitted, reconcile_workbook,
)
from tennis_pool.results import TournamentScore, score_tournament
from tennis_pool.rules import UnresolvedRulesError
from tennis_pool.substitutions import seed_band
from tennis_pool.workbooks import (
    TOURNAMENTS, WorkbookImportError, WorkbookLimits, WorkbookPick, WorkbookPreview,
    WorkbookBank, WorkbookSeason, WorkbookStanding, WorkbookUsage, _bounded_bytes, _sheet_rows, preview_workbook,
)

DOCUMENTED_COMPARISONS = 564
DOCUMENTED_EVENTS = TOURNAMENTS[:11]    # Australia to the US Open
EVENT_IDS = dict(zip(TOURNAMENTS, (
    "australian_open", "indian_wells", "miami", "monte_carlo", "madrid", "rome",
    "roland_garros", "wimbledon", "canada", "cincinnati", "us_open", "shanghai", "paris",
)))
_SLAMS = {"Australie", "Roland-Garros", "Wimbledon", "US Open"}
_SIX_ROUNDS = {"Monte Carlo", "Paris"}
_SOURCE = "private-workbook"
_START = datetime(2026, 1, 1, tzinfo=timezone.utc)
_CUTOFF = datetime(2027, 1, 1, tzinfo=timezone.utc)
_APPROVER = "workbook record, not a commissioner confirmation"
Rows = list[tuple[Any, ...]]


class ParityError(ValueError):
    """Fixed reason codes only: no file name, label or cell value."""


def _evidence(key: str, at: datetime = _START) -> Provenance:
    return Provenance(source=_SOURCE, source_version="2026", source_record_id=key,
                      observed_at=None, available_at=at, ingested_at=at)


def _deadline(name: str) -> datetime:
    """A placeholder that only keeps the thirteen events in pool order."""
    return _START + timedelta(days=10 + 14 * TOURNAMENTS.index(name), hours=12)


def _kind(name: str) -> tuple[str, str, int, int]:
    if name in _SLAMS:
        return "gs", "GS128", 7, 5
    return ("m6", "M6", 6, 3) if name in _SIX_ROUNDS else ("m7", "M7", 7, 3)


def _event(name: str) -> Event:
    _, _, rounds, best_of = _kind(name)
    start: date = _deadline(name).date() + timedelta(days=1)
    return Event(
        event_id=EventId("parity:" + EVENT_IDS[name]), name=name, tour=Tour.ATP,
        start_date=start, end_date=start + timedelta(days=12), surface=Surface.HARD,
        best_of=best_of, round_count=rounds,
        level="grand_slam" if name in _SLAMS else "masters", provenance=_evidence("calendar"),
    )


# --- reading ------------------------------------------------------------------


@dataclass(frozen=True)
class _Book:
    path: Path
    sha256: str
    sheets: dict[str, Rows] = field(repr=False)


def _read(path: Path) -> _Book:
    from openpyxl import load_workbook

    data = _bounded_bytes(path, WorkbookLimits())
    with closing(load_workbook(BytesIO(data), read_only=True, data_only=True,
                               keep_links=False, keep_vba=False)) as book:
        sheets = {sheet.title: _sheet_rows(sheet)[0] for sheet in book.worksheets}
    return _Book(path, hashlib.sha256(data).hexdigest(), sheets)


def _text(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _labels(book: _Book, results: str | None) -> Iterable[str]:
    """Every cell that holds a player label, by the documented sheet positions."""
    def column(rows: Rows, j: int) -> list[Any]:
        return [row[j] for row in rows if j < len(row)]

    cells: list[Any] = []
    sheets = book.sheets
    cells += column(sheets.get("Draw", []), 1)
    cells += column(sheets.get("Rankings", []), 1)
    for j in range(2, 28, 2):
        cells += column(sheets.get("Choix", []), j)
    cells += column(sheets.get("ChoixSommaire", []), 0)
    for j in (2, 3):
        cells += column(sheets.get("Substitutions", []), j)
    if results is not None:
        cells += column(sheets[results], 2)
    for name in TOURNAMENTS if results is None else ():
        for j in (*range(2, 12, 2), *range(13, 23, 2)):
            cells += column(sheets.get(name, []), j)
    for j in (8, 12):
        for value in column(sheets.get("Banques (Solde restant)", []), j):
            cells += re.split(r",|\.\s", value) if isinstance(value, str) else []
    return (label for label in map(_text, cells) if label is not None)


def _registry(labels: Iterable[str]) -> IdentityRegistry:
    """One throwaway ID per label, ignoring only accents, case and punctuation."""
    names: dict[str, set[str]] = {}
    for label in labels:
        names.setdefault(_normalized(label), set()).add(label)
    names.pop("", None)
    players, aliases = [], []
    for i, key in enumerate(sorted(names)):
        player = PlayerId(f"parity:{i}")
        players.append(Player(player_id=player, display_name=key, tour=Tour.ATP,
                              provenance=_evidence("labels")))
        aliases += [ReviewedAlias(
            source=_SOURCE, player_id=player, tour=Tour.ATP, name=label,
            reviewed_by="parity check", reviewed_at=_START, provenance=_evidence("labels"),
        ) for label in sorted(names[key])]
    return IdentityRegistry(revision="parity", players=tuple(players), aliases=tuple(aliases))


def _results_sheet(book: _Book, name: str) -> str:
    wanted = _normalized(name).replace(" ", "")
    found = [s for s in book.sheets if _normalized(s).replace(" ", "") == wanted]
    if len(found) != 1:
        raise ParityError("results_sheet_missing_or_ambiguous")
    return found[0]


def _matches(rows: Rows, draw: Draw, ids: dict[str, PlayerId]) -> tuple[Match, ...]:
    """Decided matches from the bracket lines of the draw sheet.

    Each entrant's line holds (opponent, match number, winner) per round, then
    (opponent, winner) for the final, and goes on with whoever won that line.
    """
    start = next(i for i, row in enumerate(rows) if row[0] == "Draw") + 1
    lines = [row for row in rows[start:] if row[0] is not None][:len(draw.slots)]
    winners: dict[tuple[int, frozenset[PlayerId]], PlayerId] = {}

    def player(value: Any) -> PlayerId:
        label = _text(value)
        found = None if label is None else ids.get(_normalized(label))
        if found is None:
            raise ParityError("unknown_bracket_player")
        return found

    for slot, row in zip(draw.slots, lines):
        current = slot.player_id
        for number in range(1, draw.event.round_count + 1):
            cells = (*row[4 + 3 * (number - 1):7 + 3 * (number - 1)], None, None, None)
            opponent, middle, last = cells[:3]
            winner = last if isinstance(middle, (int, float)) else middle
            if _text(opponent) is None or _text(winner) is None or str(winner).startswith("#"):
                break
            winner_id = player(winner)
            if current is None or _normalized(str(opponent)) == "bye":
                current = winner_id
                continue
            pair = frozenset((current, player(opponent)))
            if winner_id not in pair or winners.setdefault((number, pair), winner_id) != winner_id:
                raise ParityError("conflicting_bracket_results")
            current = winner_id
    result = []
    for i, ((number, pair), winner_id) in enumerate(winners.items()):
        if len(pair) != 2:
            raise ParityError("conflicting_bracket_results")
        first, second = sorted(pair)
        result.append(Match(
            match_id=MatchId(f"{draw.event.event_id}_{i}"), event_id=draw.event.event_id,
            tour=Tour.ATP, player1_id=first, player2_id=second, surface=draw.event.surface,
            best_of=draw.event.best_of, round_number=number, occurred_at=None,
            status=MatchStatus.COMPLETED, winner_id=winner_id, score=None,
            provenance=_evidence("bracket"),
        ))
    return tuple(result)


@dataclass(frozen=True)
class _Row:
    """One published line: an entry, its player and the recorded points."""

    participant: str = field(repr=False)
    label: str = field(repr=False)
    points: tuple[int, int, int] | None


def _published(rows: Rows) -> tuple[_Row, ...]:
    """Results sheet: entry in A, player in C, finish, bonus and total in E, F, G."""
    found = []
    for row in rows[4:]:
        row = (*row, *(None,) * (7 - len(row)))
        who, label = _text(row[0]), _text(row[2])
        if who is None or label is None or label.replace(".", "").isdigit():
            continue
        # A blank part is zero only beside a recorded total, which must still add up.
        values = [0 if v is None and row[6] is not None else v for v in row[4:7]]
        points = (int(values[0]), int(values[1]), int(values[2])) if all(
            type(v) in (int, float) and v == int(v) for v in values) else None
        found.append(_Row(re.sub(r"_\d+$", "", who).strip(), label, points))
    if not found:
        raise ParityError("results_sheet_has_no_rows")
    return tuple(found)


# --- scoring ------------------------------------------------------------------


@dataclass(frozen=True)
class EventCheck:
    """Counts for one event; ``details`` is private."""

    event: str
    listed: int = 0
    compared: int = 0
    matched: int = 0
    counts: dict[str, int] = field(default_factory=dict)
    refused: str | None = None
    score_digest: str | None = None
    details: tuple[dict[str, Any], ...] = field(default=(), repr=False)

    @property
    def passed(self) -> bool:
        return (self.refused is None and self.listed == self.matched > 0
                and not any(self.counts.get(k) for k in _FAILURES))


_FAILURES = ("finish_points", "bonus_points", "total_points", "not_in_draw",
             "unreadable", "contradictory_rows")


def compare_event(name: str, rows: tuple[_Row, ...], score: TournamentScore,
                  ids: dict[str, PlayerId], unranked: int) -> EventCheck:
    """Count the distinct players listed, then compare each one's points."""
    recorded: dict[str, set[tuple[int, int, int] | None]] = {}
    for row in rows:
        recorded.setdefault(_normalized(row.label), set()).add(row.points)
    scores = {p.player_id: p for p in score.players}
    counts: Counter[str] = Counter(unranked_in_draw=unranked)
    details = []
    compared = matched = 0
    for key, values in sorted(recorded.items()):
        found = scores.get(ids[key])
        problems = []
        observed = next(iter(values))
        if len(values) > 1:
            problems = ["contradictory_rows"]
        elif found is None:
            problems = ["not_in_draw"]
        elif observed is None:
            problems = ["unreadable"]
        else:
            compared += 1
            calculated = (found.atp, found.bonus, found.total)
            problems = [field_name for field_name, a, b in zip(
                ("finish_points", "bonus_points", "total_points"), observed, calculated)
                if a != b]
            matched += not problems
        counts.update(problems)
        if problems:
            details.append({
                "event": name, "player": key, "problems": problems,
                "workbook": sorted(map(str, values)),
                "calculated": None if found is None else [found.atp, found.bonus, found.total],
                "lost_in_round": None if found is None else found.lost_in_round,
                "played_wins": None if found is None else len(found.played_wins),
            })
    return EventCheck(name, len(recorded), compared, matched, dict(counts),
                      score_digest=score.input_digest, details=tuple(details))


# --- season -------------------------------------------------------------------


@dataclass(frozen=True)
class _Played:
    """A scored event: seeds and points by player, and who each entry scored with."""

    seeds: dict[PlayerId, int | None] = field(repr=False)
    points: dict[PlayerId, int] = field(repr=False)
    rosters: dict[str, set[PlayerId]] = field(repr=False)


def _record(entry: str, event_id: str, key: str, payload: Any, at: datetime) -> LedgerRecord:
    name = f"{entry}:{event_id}:{key}"
    return LedgerRecord(record_id=name, entry_id=entry, event_id=event_id, effective_at=at,
                        evidence=_evidence(name, at), payload=payload)


@dataclass(frozen=True)
class _Sheet:
    """One entry's line on a season event sheet: (player, band) per slot."""

    primaries: tuple[tuple[str | None, str | None], ...] = field(repr=False)
    substitutes: tuple[tuple[str | None, str | None], ...] = field(repr=False)
    excel: bool


def _sheets(rows: Rows) -> dict[str, _Sheet]:
    """A season event sheet: five picks from C, five substitutes from N, Excel flag in AF."""
    slots = tuple(f"Joueur #{i}" for i in range(1, 6))
    if (len(rows) < 3 or len(rows[2]) < 32 or rows[2][2:12:2] != slots
            or rows[2][13:23:2] != slots or rows[2][31] != "Excel"):
        raise ParityError("unsupported_season_event_sheet")

    def read(row: tuple[Any, ...], first: int) -> tuple[tuple[str | None, str | None], ...]:
        found = []
        for j in range(first, first + 10, 2):
            band = str(row[j + 1]).lstrip("#")
            found.append((_text(row[j]), band if band in set(Band) else None))
        return tuple(found)

    found: dict[str, _Sheet] = {}
    for row in rows[3:]:
        who = _text(row[1])
        if who is None or type(row[0]) is not int:
            continue
        if who in found or row[31] not in (None, 0, 1):
            raise ParityError("unsupported_season_event_sheet")
        found[who] = _Sheet(read(row, 2), read(row, 13), row[31] == 1)
    return found


def _emptied(name: str) -> PlayerId:
    """A stand-in for an emptied slot; one per event, so it never adds up to five uses."""
    return PlayerId("parity:emptied_" + EVENT_IDS[name])


def _pairs(name: str, sheet: _Sheet, event: _Played, ids: dict[str, PlayerId], used: Counter[PlayerId],
           scored: set[PlayerId] | None, notes: Counter[str],
           ) -> tuple[tuple[Pair, ...], tuple[PlayerId, ...]]:
    """Five pairs, and the primaries whose substitute came in.

    With ``scored`` None the sheet is taken as listed. Substitutes that our rules
    refuse are left out and counted, so the ledger itself is never loosened.
    """
    def select(cell: tuple[str | None, str | None]) -> Selection | None:
        if cell[0] is None:
            return None
        player = ids[_normalized(cell[0])]
        # The draw's seeds set the band; the workbook's is for players no longer in it.
        if player in event.seeds:
            return Selection(player_id=player, band=seed_band(event.seeds[player]))
        return None if cell[1] is None else Selection(player_id=player, band=Band(cell[1]))

    primaries = [select(cell) for cell in sheet.primaries]
    if any(cell[0] is not None and pick is None
           for cell, pick in zip(sheet.primaries, primaries)):
        raise ParityError("pick_band_unknown")
    blank = [i for i, pick in enumerate(primaries) if pick is None]
    if len(blank) > 1:
        raise ParityError("not_five_picks")
    notes["slots_emptied_without_a_debit"] += len(blank)
    filled = [pick or Selection(player_id=_emptied(name), band=Band.UNSEEDED) for pick in primaries]
    chosen = {pick.player_id for pick in filled}
    substitutes: list[Selection | None] = []
    for i, cell in enumerate(sheet.substitutes):
        pick = select(cell)
        reason = None
        if cell[0] is None or i in blank:
            pick = None
        elif pick is None:
            reason = "no_longer_in_the_draw"
        elif pick.player_id in chosen:
            reason = "also_a_pick"
        elif any(other is not None and other.player_id == pick.player_id
                 for other in substitutes):
            reason = "listed_twice"
        elif pick.band is not filled[i].band:
            reason = "of_another_band"
        elif used[pick.player_id] >= 5:
            reason = "already_used_five_times"
        if reason is not None:
            notes["substitutes_" + reason] += 1
            pick = None
        substitutes.append(pick)
    activated = []
    if scored is not None:
        arrived = scored - chosen
        for i, pick in enumerate(filled):
            paired = substitutes[i]
            if pick.player_id not in scored and paired is not None and paired.player_id in arrived:
                arrived.remove(paired.player_id)
                activated.append(pick.player_id)
        # Anyone else who came in was not a legal paired substitute under our rules.
        for i, pick in enumerate(filled):
            if pick.player_id in scored or pick.player_id in activated or not arrived:
                continue
            named = sheet.substitutes[i][0]
            listed = None if named is None else ids[_normalized(named)]
            player = listed if listed in arrived else min(arrived)
            arrived.remove(player)
            notes["replacements_our_rules_refuse" if player == listed
                  else "replacements_not_on_the_sheet"] += 1
            filled[i] = Selection(player_id=player, band=seed_band(event.seeds.get(player)))
            substitutes[i] = None
        now = {pick.player_id for pick in filled}
        substitutes = [None if other is not None and other.player_id in now else other
                       for other in substitutes]
    return tuple(Pair(primary=pick, substitute=other)
                 for pick, other in zip(filled, substitutes)), tuple(activated)


@dataclass(frozen=True)
class EntryCheck:
    """One entry's reconciliation; everything but the counts is private."""

    label: str = field(repr=False)
    compared: int = 0
    unavailable: int = 0
    missing: int = 0
    events: int = 0
    notes: dict[str, int] = field(default_factory=dict)
    refused: str | None = None
    differences: tuple[ReconciliationDifference, ...] = field(default=(), repr=False)
    season_digest: str | None = None


def _season(entry: str, sheets: dict[str, _Sheet], played: dict[str, _Played],
            rosters: dict[str, set[PlayerId]] | None, ids: dict[str, PlayerId],
            notes: Counter[str], *, allow_provisional: bool, register_path: Path | None,
            ) -> tuple[SeasonLedger, dict[str, str], tuple[LedgerRecord, ...]]:
    """One entry's ledger, its submission links and its points records."""
    records: list[LedgerRecord] = []
    links = {}
    used: Counter[PlayerId] = Counter()
    ledger = SeasonLedger.create(tuple(
        EventTerms(event_id=EVENT_IDS[name], deadline=_deadline(name),
                   provenance=_evidence("terms")) for name in TOURNAMENTS
    ), allow_provisional=allow_provisional, register_path=register_path)
    for name, sheet in sheets.items():
        if all(cell[0] is None for cell in sheet.primaries):
            notes["events_without_picks"] += 1
            continue
        event_id, due = EVENT_IDS[name], _deadline(name)
        scored = None if rosters is None else rosters.get(name, set())
        pairs, activated = _pairs(name, sheet, played[name], ids, used, scored, notes)
        sent = due - timedelta(hours=2)
        submitted = _record(entry, event_id, "submitted", Submitted(
            picks=pairs, submitted_at=sent, excel=sheet.excel), sent)
        accepted = _record(entry, event_id, "accepted", Accepted(
            submission_id=submitted.record_id, approved_by=_APPROVER), due - timedelta(hours=1))
        records += (submitted, accepted)
        links[name] = submitted.record_id
        if activated:
            notes["activated_substitutes"] += len(activated)
            records.append(_record(entry, event_id, "activated", ApprovedActivation(
                acceptance_id=accepted.record_id, submission_id=submitted.record_id,
                primary_ids=activated, approved_by=_APPROVER), due + timedelta(days=1)))
        final = {pair.substitute.player_id if pair.substitute is not None
                 and pair.primary.player_id in activated else pair.primary.player_id
                 for pair in pairs} - {_emptied(name)}
        used.update(final)
        if scored is not None:
            gone = {player for player in final - scored if player not in played[name].points}
            notes["withdrawn_without_a_substitute"] += len(gone)
            notes["rosters_unlike_results_sheet"] += final - gone != scored
    ledger = ledger.append(*records)
    names = {event_id: name for name, event_id in EVENT_IDS.items()}
    points = tuple(_record(entry, state.event_id, "points", EventPoints(
        points=sum(played[names[state.event_id]].points.get(s.player_id, 0)
                   for s in state.selections),
        accounting_digest=state.accounting_digest,
    ), _deadline(names[state.event_id]) + timedelta(days=13))
        for state in ledger.replay(_CUTOFF).events)
    return ledger, links, points


def _missing(banks: tuple[WorkbookBank, ...], standings: tuple[WorkbookStanding, ...],
             usage: tuple[WorkbookUsage, ...], used: Iterable[PlayerId],
             events: Iterable[str]) -> int:
    """Required rows and values the workbook does not give. Reconciling only skips them."""
    absent = (len(banks) != 1) + (len(standings) != 1)
    for bank in banks:
        absent += sum(v is None for v in (
            *(bank.slam or (None,) * 4), *bank.masters, bank.maxed_count))
    for standing in standings:
        points = dict(zip(TOURNAMENTS, standing.event_points))
        absent += sum(v is None for v in (
            standing.bonus, standing.total, *(points[name] for name in events)))
    counted = {x.player_id for x in usage if x.count is not None}
    return absent + sum(player not in counted for player in used)


def check_entry(label: str, number: int, sheets: dict[str, _Sheet], season: WorkbookSeason,
                played: dict[str, _Played], ids: dict[str, PlayerId], *,
                allow_provisional: bool, register_path: Path | None = None) -> EntryCheck:
    """Rebuild one entry's season in the ledger, then reconcile the workbook with it."""
    entry = f"entry:{number}"
    notes: Counter[str] = Counter()
    rosters = {name: event.rosters.get(label, set()) for name, event in played.items()}
    for name, roster in rosters.items():
        # A substitute who never came in is rightly absent from the results sheet.
        copied = {x.player_id for x in season.picks
                  if x.participant == label and x.event == name
                  and not (x.is_substitute and x.player_id not in roster)}
        notes["pick_history_unlike_results_sheet"] += copied != roster
    idle = {name for name, sheet in sheets.items()
            if all(cell[0] is None for cell in sheet.primaries)}
    options: dict[str, Any] = {"allow_provisional": allow_provisional,
                               "register_path": register_path}
    try:
        listed, links, _ = _season(entry, sheets, played, None, ids, notes, **options)
        kept = {(state.event_id, pick.player_id, pick is pair.substitute)
                for state in listed.replay(_CUTOFF).events for pair in state.accepted_picks
                for pick in (pair.primary, pair.substitute) if pick is not None}
        # Keyed by player, since a substitute the sheet lists twice is kept once.
        picks = {(name, player, substitute): WorkbookPick(
            label, name, str(i), player, cell[1], substitute, _evidence("sheet"))
            for name, sheet in sheets.items()
            for substitute, cells in ((False, sheet.primaries), (True, sheet.substitutes))
            for i, cell in enumerate(cells) if cell[0] is not None
            for player in (ids[_normalized(cell[0])],)
            if (EVENT_IDS[name], player, substitute) in kept}
        # An emptied slot is matched by its stand-in, whose band is left unknown.
        emptied = {name for name, sheet in sheets.items()
                   if name not in idle and any(cell[0] is None for cell in sheet.primaries)}
        for name in emptied:
            picks[name, _emptied(name), False] = WorkbookPick(
                label, name, "emptied", _emptied(name), None, False, _evidence("sheet"))
        banks = tuple(x for x in season.banks if x.participant == label)
        usage = tuple(x for x in season.usage if x.participant == label)
        standings = tuple(x for x in season.standings if x.participant == label)
        stand_ins = {_emptied(name) for name in emptied}
        missing = _missing(banks, standings, usage, [
            player for state in listed.replay(_CUTOFF).entries for player, _ in state.usage
            if player not in stand_ins], links)
        before = reconcile_workbook(
            listed, WorkbookSeason(
                picks=tuple(picks.values()),
                banks=banks, usage=usage,
            ), participants={label: entry}, events=EVENT_IDS, cutoff=_CUTOFF,
            submission_links={(label, name): link for name, link in links.items()})
        # Count the notes that only the final players can show.
        counted: Counter[str] = Counter()
        final, _, points = _season(entry, sheets, played, rosters, ids, counted, **options)
        notes.update({k: v for k, v in counted.items() if k not in notes})
        after = reconcile_workbook(
            final, WorkbookSeason(standings=tuple(
                # No picks and no points: there is no event record to compare.
                replace(x, event_points=tuple(
                    None if name in idle and value == 0 else value
                    for name, value in zip(TOURNAMENTS, x.event_points)))
                for x in standings)),
            participants={label: entry}, events=EVENT_IDS, cutoff=_CUTOFF, records=points)
    except ParityError as error:
        return EntryCheck(label, notes=dict(notes), refused=str(error))
    except ValueError as error:
        # The ledger's messages are fixed texts, but only the private file keeps them.
        return EntryCheck(label, notes={**notes, str(error): 1}, refused="ledger_refused")
    return EntryCheck(label, before.compared + after.compared,
                      before.unavailable + after.unavailable, missing, len(links),
                      dict(notes), None, before.differences + after.differences, after.snapshot.history_digest)


def _follows(differences: tuple[ReconciliationDifference, ...]) -> bool:
    """Whether the season total is off by exactly what its parts are off by."""
    gaps: dict[str, list[int]] = {}
    for item in differences:
        if item.field in ("event_points", "submission_bonus", "season_points"):
            calculated = 0 if item.calculated == "None" else int(item.calculated)
            gaps.setdefault(item.field, []).append(int(item.observed) - calculated)
    return "season_points" in gaps and sum(gaps["season_points"]) == sum(
        gaps.get("event_points", [])) + sum(gaps.get("submission_bonus", []))


# --- the whole check ----------------------------------------------------------


@dataclass(frozen=True)
class ParityReport:
    summary: dict[str, Any]
    details: dict[str, Any] = field(repr=False)

    @property
    def passed(self) -> bool:
        return bool(self.summary["passed"])


def _event_files(folder: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for path in sorted(folder.iterdir()):
        number = re.match(r"(\d{2}) - ", path.name)
        if number is None or path.suffix.lower() not in (".xlsx", ".xlsm"):
            continue
        index = int(number[1]) - 1
        if not 0 <= index < len(TOURNAMENTS) or TOURNAMENTS[index] in found:
            raise ParityError("unexpected_or_duplicate_event_file")
        found[TOURNAMENTS[index]] = path
    if not found:
        raise ParityError("no_event_workbooks")
    return found


def _digest(parts: Iterable[str | None]) -> str:
    return hashlib.sha256("\n".join(p or "-" for p in parts).encode()).hexdigest()


def check_parity(events: Path, season_path: Path, *, allow_provisional: bool = False,
                 register_path: Path | None = None) -> ParityReport:
    """Run the three comparisons. Nothing is written and no workbook is changed."""
    files = _event_files(events)
    books = {name: _read(path) for name, path in files.items()}
    season_book = _read(season_path)
    sheets = {name: _results_sheet(book, name) for name, book in books.items()}
    registry = _registry([
        *_labels(season_book, None),
        *(label for name, book in books.items() for label in _labels(book, sheets[name])),
    ])
    ids = {_normalized(alias.name): alias.player_id for alias in registry.aliases}

    def preview(name: str, **extra: Any) -> WorkbookPreview:
        return preview_workbook(files[name], event=_event(name), year=2026,
                                format=_kind(name)[1], registry=registry,
                                provenance=_evidence("workbook"), **extra)

    checks: list[EventCheck] = []
    played: dict[str, _Played] = {}
    for name, book in books.items():
        try:
            rows = _published(book.sheets[sheets[name]])
            found = preview(name)
            ranks = [r for r in found.rankings if r.sheet == "Draw"]
            score = score_tournament(
                found.draw, _matches(book.sheets["Draw"], found.draw, ids),
                tuple(RankingSnapshot(
                    player_id=r.player_id, tour=Tour.ATP, ranking_date=_START.date(),
                    rank=r.rank, points=None, provenance=_evidence("rank")) for r in ranks),
                _kind(name)[0], allow_provisional=allow_provisional,
                register_path=register_path)
        except (ParityError, WorkbookImportError) as error:
            checks.append(EventCheck(name, refused=str(error)))
            continue
        except UnresolvedRulesError:
            raise
        except ValueError as error:
            checks.append(EventCheck(name, refused="scoring_refused",
                                     details=({"event": name, "error": str(error)},)))
            continue
        checks.append(compare_event(name, rows, score, ids, sum(r.rank is None for r in ranks)))
        rosters: dict[str, set[PlayerId]] = {}
        for row in rows:
            rosters.setdefault(row.participant, set()).add(ids[_normalized(row.label)])
        played[name] = _Played({s.player_id: s.seed for s in found.draw.slots if s.player_id},
                               {p.player_id: p.total for p in score.players}, rosters)

    latest = list(files)[-1]
    imported = preview(latest, season_path=season_path,
                       season_provenance=_evidence("season"))
    season = imported.season
    missing = {*imported.missing_sheets, *imported.unsupported_sheets} - {"Rankings"}
    listed_sheets: dict[str, dict[str, _Sheet]] = {}
    for name in played:
        if name not in season_book.sheets:
            missing.add("season_event_sheets")
            continue
        for label, sheet in _sheets(season_book.sheets[name]).items():
            listed_sheets.setdefault(label, {})[name] = sheet
    labels = sorted({*listed_sheets, *(who for event in played.values() for who in event.rosters),
                     *(item.participant for items in (
        season.picks, season.standings, season.banks, season.usage) for item in items)})
    entries = [check_entry(label, i, listed_sheets.get(label, {}), season, played, ids,
                           allow_provisional=allow_provisional, register_path=register_path)
               for i, label in enumerate(labels, 1)]

    documented = [c for c in checks if c.event in DOCUMENTED_EVENTS]
    listed = sum(c.listed for c in documented)
    fields: Counter[str] = Counter()
    notes: Counter[str] = Counter()
    for entry in entries:
        fields.update(d.field for d in entry.differences)
        if entry.refused is None:
            notes.update(entry.notes)
    refused = Counter(e.refused for e in entries if e.refused is not None)
    scoring_passed = (len(documented) == len(DOCUMENTED_EVENTS)
                      and listed == DOCUMENTED_COMPARISONS and all(c.passed for c in checks))
    missing_values = sum(e.missing for e in entries)
    season_passed = (bool(entries) and not fields and not refused and not missing
                     and not missing_values)
    full_path = bool(entries) and not refused and not missing and all(c.passed for c in checks) \
        and not notes["rosters_unlike_results_sheet"] and not fields["event_points"] \
        and not notes["pick_history_unlike_results_sheet"]
    summary = {
        "check": "workbook-parity", "schema_version": 1,
        "rules": "provisional" if allow_provisional else "confirmed",
        "workbooks_sha256": _digest([*(b.sha256 for b in books.values()), season_book.sha256]),
        "scoring_sha256": _digest(c.score_digest for c in checks),
        "season_sha256": _digest(e.season_digest for e in entries),
        "scoring": {
            "passed": scoring_passed, "documented": DOCUMENTED_COMPARISONS,
            "counted": listed, "compared": sum(c.compared for c in documented),
            "matched": sum(c.matched for c in documented),
            "events": {EVENT_IDS[c.event]: {
                "passed": c.passed, "refused": c.refused, "counted": c.listed,
                "compared": c.compared, "matched": c.matched,
                "counts": {k: v for k, v in sorted(c.counts.items()) if v},
            } for c in checks},
        },
        "season": {
            "passed": season_passed, "entries": len(entries),
            "compared": sum(e.compared for e in entries),
            "unavailable": sum(e.unavailable for e in entries),
            "missing_values": missing_values,
            "differences": dict(sorted(fields.items())),
            "entries_with_differences": sum(bool(e.differences) for e in entries),
            "season_totals_that_follow_from_their_parts": sum(
                _follows(e.differences) for e in entries),
            "refused": dict(sorted(refused.items())), "missing_sheets": sorted(missing),
        },
        "full_path": {
            "passed": full_path, "entry_events": sum(e.events for e in entries),
            "notes": {k: v for k, v in sorted(notes.items()) if v},
        },
        "passed": scoring_passed and season_passed and full_path,
    }
    details = {
        "scoring": [d for c in checks for d in c.details],
        "season": [{
            "participant": e.label, "refused": e.refused, "missing_values": e.missing,
            "notes": e.notes,
            "differences": [d.to_dict() for d in e.differences],
        } for e in entries if e.differences or e.refused or e.notes or e.missing],
        "players": {p.player_id: p.display_name for p in registry.players},
    }
    return ParityReport(summary, details)


def _private_folder(path: Path) -> Path:
    """A new folder that no Git checkout can commit; refused before anything is read."""
    resolved = path.resolve()
    if any((parent / ".git").exists() for parent in (resolved, *resolved.parents)):
        raise ParityError("out_is_inside_a_repository")
    if resolved.exists():
        raise ParityError("out_already_exists")
    return resolved


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tennis_pool.parity",
                                     description="Compare the private workbooks with this code.")
    parser.add_argument("--events", type=Path, required=True,
                        help="folder of finished event workbooks named 'NN - <Event>.xlsm'")
    parser.add_argument("--season", type=Path, required=True, help="season summary workbook")
    parser.add_argument("--out", type=Path, required=True,
                        help="new private folder, outside any repository, for details.json")
    parser.add_argument("--allow-provisional", action="store_true",
                        help="use the pool rules the commissioner has not confirmed")
    args = parser.parse_args(argv)
    code = "unexpected_error"
    try:
        out = _private_folder(args.out)
        # Parser warnings may quote private metadata, so none is shown.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            report = check_parity(args.events, args.season,
                                  allow_provisional=args.allow_provisional)
        out.mkdir(mode=0o700)
        with open(os.open(out / "details.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                  "w", encoding="utf-8") as target:
            json.dump(report.details, target, ensure_ascii=False, indent=1)
    except (ParityError, WorkbookImportError) as error:
        code = str(error)
    except UnresolvedRulesError:
        code = "rules_unresolved"
    except OSError:
        code = "file_unavailable"
    except Exception:  # its text could quote a private cell
        pass
    else:
        print(json.dumps(report.summary, indent=1))
        return 0 if report.passed else 1
    print(json.dumps({"check": "workbook-parity", "passed": False, "refused": code}))
    return 2


if __name__ == "__main__":
    sys.exit(main())
