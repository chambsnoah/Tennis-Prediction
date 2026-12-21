"""Turn parsed singles draws into canonical events and matches (#10).

The project owner set the two rules on 2026-12-14:

* **Player identity.** An entrant is the article its link resolves to in the
  pinned dump, after redirects, and its id is ``enwiki:<page_id>``. So
  ``[[Stanislas Wawrinka]]`` and ``[[Stan Wawrinka]]`` are one player. An
  entrant with no link, a link the dump does not hold, or a link that does not
  end at a tennis biography is not guessed: the match is quarantined.
* **Event metadata.** The season article's schedule row supplies the start
  date (the week it lists), surface and level (``ScheduleEntry``). The event
  ends 13 days after it starts when the draw has 96 or more places, otherwise
  6. Grand Slams are best of five, other events best of three, and a match
  whose winner took three sets is best of five (Masters finals before 2008,
  Olympic gold-medal matches). A draw without a readable row is quarantined.

Results carry no play time: ``occurred_at`` is None and ``event_start_date``
is set, so the harness orders them by event start then round. An event
record (week, surface, level, draw size and so rounds, best-of) becomes
available at 00:00 UTC the day before the event starts, under the owner's
decision of 2026-12-15 (policy 2026-12-15.1): the schedule is announced
before play, though the dump cannot prove when. That decision covers
schedule facts only. When the row gives no draw size, the size (and so the
round count and end date) is counted from the results, so the event record
becomes available with them, the day after the event ends: no prediction or
training row reads it as a pre-start fact, and its results still count as
history once released (#99). Match records become
available the day after the event ends, which is also when the harness
releases undated results. Tiebreak points are not carried:
the draws give only the set loser's points, and the winner's depend on
whether the tiebreak ran to 7 or to 10.

Rounds: the parser numbers rounds within each bracket template. The draw has
``ceil(log2(places))`` rounds, places being the row's draw size or, when the
row gives none, the number of distinct players. A bracket that starts the draw keeps its
numbers; a Finals bracket (labelled with quarterfinals, semifinals or final,
or, unlabelled, one whose first-round players all won another bracket's last
round) ends at the last round. Every round label must agree with that
mapping. A result shown twice in one round, which the parser misses when the
two copies link the player under different titles, is kept once (all copies
are quarantined if they disagree). No round may then hold more matches than
it has places, or a player twice; otherwise the whole draw is quarantined.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
import math
import re
from typing import Callable, Mapping

from tennis_api.ingestion.season_calendar import ScheduleEntry
from tennis_api.ingestion.wikitext_draws import (
    DrawEntrant,
    DrawMatch,
    DrawStatus,
    ParsedDraw,
)
from tennis_api.models.canonical import (
    Event,
    EventId,
    Match,
    MatchId,
    MatchScore,
    MatchStatus,
    PlayerId,
    Provenance,
    Surface,
    Tour,
)

TWO_WEEK_PLACES = 96
MAX_REDIRECTS = 5
_SPACE = re.compile(r"[\s_]+")
_REF = re.compile(r"<ref[^>]*/>|<ref[^>]*>.*?</ref>", re.IGNORECASE | re.DOTALL)
_TEMPLATE = re.compile(r"\{\{[^{}]*\}\}")
_LINK = re.compile(r"\[\[(?:[^\[\]|]*\|)?([^\[\]]*)\]\]")
_ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6}
_STATUS = {
    DrawStatus.COMPLETED: MatchStatus.COMPLETED,
    DrawStatus.RETIRED: MatchStatus.RETIRED,
    DrawStatus.WALKOVER: MatchStatus.WALKOVER,
}


@dataclass(frozen=True)
class DumpPage:
    """What the adapter needs to know about a stored page."""

    page_id: int
    oldid: int
    title: str
    namespace: int
    redirect: str | None
    retrieved_at: datetime
    tennis_biography: bool = False


@dataclass(frozen=True)
class AdapterProblem:
    """A result left out of the canonical records, and why."""

    draw_title: str
    bracket: int | None
    round_number: int | None
    match_number: int | None
    reason: str


@dataclass(frozen=True)
class AdaptedDraw:
    event: Event | None
    matches: tuple[Match, ...]
    problems: tuple[AdapterProblem, ...]
    repeats: int = 0
    """Results shown again under another link (after the parser's own check)."""


def page_title(link: str) -> str:
    """A link target as MediaWiki titles it: no fragment, first letter upper."""
    text = _SPACE.sub(" ", link.split("#", 1)[0]).strip()
    return text[:1].upper() + text[1:]


def resolve(title: str, pages: Mapping[str, DumpPage]) -> DumpPage | None:
    """The page ``title`` ends at after redirects, or None."""
    page = pages.get(page_title(title))
    for _ in range(MAX_REDIRECTS):
        if page is None or page.redirect is None:
            return page
        page = pages.get(page_title(page.redirect))
    return None


def player_id(entrant: DrawEntrant, pages: Mapping[str, DumpPage]) -> PlayerId | str:
    """``enwiki:<page_id>`` for a resolvable entrant, else the problem."""
    if not entrant.link:
        return "entrant_unlinked"
    page = resolve(entrant.link, pages)
    if page is None:
        return "entrant_not_in_dump"
    if page.namespace != 0 or not page.tennis_biography:
        return "entrant_not_a_tennis_biography"
    return PlayerId(f"enwiki:{page.page_id}")


def round_label(name: str | None) -> tuple[str, int] | None:
    """``("start", k)`` for round k, ``("end", j)`` for j rounds before the last."""
    if not name:
        return None
    text = _LINK.sub(r"\1", _TEMPLATE.sub(" ", _REF.sub(" ", name)))
    text = re.sub(r"[^a-z0-9 ]+", " ", text.lower())
    text = _SPACE.sub(" ", text).strip()
    if re.fullmatch(r"(final|finals|final gold medal match|gold medal match|"
                    r"bronze medal match|third place( match| play ?off)?)", text):
        return ("end", 0)
    if re.fullmatch(r"semi ?finals?", text):
        return ("end", 1)
    if re.fullmatch(r"quarter ?finals?", text):
        return ("end", 2)
    found = re.fullmatch(r"round of (\d+)", text)
    if found:
        players = int(found.group(1))
        if players >= 2 and (players & (players - 1)) == 0:  # a power of two
            return ("end", int(math.log2(players)) - 1)
    found = re.fullmatch(r"(first|second|third|fourth|fifth|sixth) round", text)
    if found:
        return ("start", _ORDINALS[found.group(1)])
    found = re.fullmatch(r"round (\d)", text)
    if found:
        return ("start", int(found.group(1)))
    return None


def _key(entrant: DrawEntrant) -> str:
    """A key for an entrant whose link did not resolve: linked and plain
    appearances stay apart, and link targets keep their case."""
    return f"link:{entrant.link}" if entrant.link else f"name:{entrant.name}"


def round_offsets(
    draw: ParsedDraw, rounds: int, key: Callable[[DrawEntrant], str] = _key
) -> dict[int, int] | str:
    """Per bracket, what to add to its round numbers to get the draw's round."""
    depth: dict[int, int] = defaultdict(int)
    by_bracket: dict[int, list[DrawMatch]] = defaultdict(list)
    for match in draw.matches:
        by_bracket[match.bracket].append(match)
        depth[match.bracket] = max(depth[match.bracket], match.round_number)
    for problem in draw.quarantined:
        depth[problem.bracket] = max(depth[problem.bracket], problem.round_number)
    last_winners: dict[int, set[str]] = {
        bracket: {key(m.winner) for m in found if m.round_number == depth[bracket]}
        for bracket, found in by_bracket.items()
    }
    offsets: dict[int, int] = {}
    unplaced: list[int] = []
    for bracket in sorted(depth):
        found = by_bracket.get(bracket, [])
        implied = set()
        for match in found:
            label = round_label(match.round_name)
            if label is not None:
                place = label[1] if label[0] == "start" else rounds - label[1]
                implied.add(place - match.round_number)
        if len(implied) > 1:
            return "round_labels_disagree"
        if implied:
            offsets[bracket] = implied.pop()
        elif len(depth) == 1:
            offsets[bracket] = 0
        else:
            first = {key(e) for m in found if m.round_number == 1 for e in (m.winner, m.loser)}
            others = set().union(*(w for b, w in last_winners.items() if b != bracket))
            if first and first <= others:
                offsets[bracket] = rounds - depth[bracket]
            else:
                offsets[bracket] = 0
                unplaced.append(bracket)
        if offsets[bracket] < 0 or depth[bracket] + offsets[bracket] > rounds:
            return "round_labels_disagree"
    # An unlabelled bracket that repeats another bracket's results (a Finals
    # bracket showing the final again under another link) goes where they are.
    for bracket in unplaced:
        own = {_pair(m, key): m.round_number for m in by_bracket.get(bracket, [])}
        implied = {
            other.round_number + offsets[other.bracket] - own[_pair(other, key)]
            for other in draw.matches
            if other.bracket != bracket and _pair(other, key) in own
        }
        if len(implied) == 1:
            offset = implied.pop()
            if offset >= 0 and depth[bracket] + offset <= rounds:
                offsets[bracket] = offset
    return offsets


def _pair(match: DrawMatch, key: Callable[[DrawEntrant], str]) -> frozenset[str]:
    return frozenset((key(match.winner), key(match.loser)))


def _result(match: DrawMatch, key: Callable[[DrawEntrant], str]) -> tuple[object, ...]:
    return (key(match.winner), match.status, match.sets)


def drop_repeats(
    placed: list[tuple[int, DrawMatch]], key: Callable[[DrawEntrant], str]
) -> tuple[list[tuple[int, DrawMatch]], list[tuple[int, DrawMatch]], int]:
    """Keep one copy of a result shown twice in the same round (a Finals
    bracket repeating a section's last round under another link); quarantine
    every copy of a repeat that disagrees. Returns kept, disagreeing, repeats."""
    groups: dict[tuple[int, frozenset[str]], list[tuple[int, DrawMatch]]] = defaultdict(list)
    for number, match in placed:
        groups[(number, frozenset((key(match.winner), key(match.loser))))].append((number, match))
    kept: list[tuple[int, DrawMatch]] = []
    disagreeing: list[tuple[int, DrawMatch]] = []
    repeats = 0
    for copies in groups.values():
        if len({_result(match, key) for _, match in copies}) > 1:
            disagreeing.extend(copies)
        else:
            kept.append(copies[0])
            repeats += len(copies) - 1
    return kept, disagreeing, repeats


def structure_ok(
    placed: list[tuple[int, DrawMatch]], rounds: int, key: Callable[[DrawEntrant], str]
) -> bool:
    """No round holds more matches than it has places, or a player twice."""
    counts: Counter[int] = Counter()
    seen: set[tuple[int, str]] = set()
    for number, match in placed:
        counts[number] += 1
        for entrant in (match.winner, match.loser):
            if (number, key(entrant)) in seen:
                return False
            seen.add((number, key(entrant)))
    return all(
        count <= (2 if number == rounds else 2 ** (rounds - number))
        for number, count in counts.items()
    )


def _event(
    title: str,
    page: DumpPage,
    entry: ScheduleEntry,
    places: int,
    rounds: int,
    source: tuple[str, str],
) -> Event:
    start = entry.week_starts[0]
    end = start + timedelta(days=13 if places >= TWO_WEEK_PLACES else 6)
    category = entry.category or ""
    # The schedule is announced before play (owner, policy 2026-12-15.1); a
    # size counted from the results is known only once the event is over.
    known = start - timedelta(days=1) if entry.draw_size else end + timedelta(days=1)
    return Event(
        event_id=EventId(f"enwiki-draw:{page.page_id}"),
        name=title,
        tour=Tour.ATP,
        start_date=start,
        end_date=end,
        surface=Surface(entry.surface),
        best_of=5 if "grand slam" in category.lower() else 3,
        round_count=rounds,
        level=category,
        provenance=_provenance(page, known, source),
    )


def _provenance(page: DumpPage, day: date, source: tuple[str, str]) -> Provenance:
    """The page's provenance, observed on ``day`` and available from its 00:00 UTC."""
    return Provenance(
        source=source[0],
        source_version=source[1],
        source_record_id=f"{page.page_id}-{page.oldid}",
        observed_at=day,
        available_at=datetime.combine(day, time.min, tzinfo=timezone.utc),
        ingested_at=page.retrieved_at,
    )


def _result_provenance(event: Event) -> Provenance:
    """The event's page, available the day after the event ends."""
    day = event.end_date + timedelta(days=1)
    return replace(
        event.provenance,
        observed_at=event.end_date,
        available_at=datetime.combine(day, time.min, tzinfo=timezone.utc),
    )


def _match(
    match: DrawMatch,
    event: Event,
    provenance: Provenance,
    number: int,
    winner: PlayerId,
    loser: PlayerId,
) -> Match:
    won = sum(s.winner_games > s.loser_games for s in match.sets)
    first_is_winner = winner < loser
    sets = tuple(
        (s.winner_games, s.loser_games) if first_is_winner else (s.loser_games, s.winner_games)
        for s in match.sets
    )
    status = _STATUS[match.status]
    walkover = status is MatchStatus.WALKOVER
    return Match(
        match_id=MatchId(
            f"{event.event_id}.{match.bracket}.{match.round_number}.{match.match_number}"
        ),
        event_id=event.event_id,
        tour=Tour.ATP,
        player1_id=winner if first_is_winner else loser,
        player2_id=loser if first_is_winner else winner,
        surface=event.surface,
        best_of=5 if event.best_of == 5 or won >= 3 else 3,
        round_number=number,
        occurred_at=None,
        status=status,
        winner_id=winner,
        score=None if walkover or not sets else MatchScore(sets=sets),
        provenance=provenance,
        withdrawn_player_id=loser if walkover else None,
        event_start_date=event.start_date,
    )


def adapt_draw(
    title: str,
    page: DumpPage,
    draw: ParsedDraw,
    entry: ScheduleEntry | None,
    pages: Mapping[str, DumpPage],
    source: tuple[str, str],
) -> AdaptedDraw:
    """The draw's event and matches; every result left out is a problem.

    ``source`` is the policy's ``(source_id, source_revision)``.
    """
    problems = [
        AdapterProblem(title, p.bracket, p.round_number, p.match_number, f"parser_{p.reason}")
        for p in draw.quarantined
    ]

    reported: set[int] = set()

    def out(found: DrawMatch, reason: str) -> None:
        reported.add(id(found))
        problems.append(
            AdapterProblem(title, found.bracket, found.round_number, found.match_number, reason)
        )

    def all_out(reason: str) -> AdaptedDraw:
        # A result already reported (a disagreeing repeat) is not reported twice.
        for found in draw.matches:
            if id(found) not in reported:
                out(found, reason)
        return AdaptedDraw(None, (), tuple(problems))

    if entry is None:
        return all_out("no_schedule_row")
    if not entry.week_starts or entry.surface is None or entry.category is None:
        return all_out("schedule_row_unreadable")
    if not draw.matches:
        return AdaptedDraw(None, (), tuple(problems))
    ids = {e: player_id(e, pages) for m in draw.matches for e in (m.winner, m.loser)}

    def key(entrant: DrawEntrant) -> str:
        found = ids[entrant]
        return found if found.startswith("enwiki:") else _key(entrant)

    places = entry.draw_size or len({key(e) for m in draw.matches for e in (m.winner, m.loser)})
    rounds = max(math.ceil(math.log2(max(places, 2))), 1)
    offsets = round_offsets(draw, rounds, key)
    if isinstance(offsets, str):
        return all_out(offsets)
    # Two players meet at most once in a knockout draw: one pair placed in two
    # rounds (copies whose links resolve to one page) is a contradiction. Every
    # placement counts, before any copy is merged or set aside.
    every = [(m.round_number + offsets[m.bracket], m) for m in draw.matches]
    rounds_of: dict[frozenset[str], set[int]] = defaultdict(set)
    for number, found in every:
        rounds_of[_pair(found, key)].add(number)
    for _, found in every:
        if len(rounds_of[_pair(found, key)]) > 1:
            out(found, "pair_placed_in_two_rounds")
    placed, disagreeing, repeats = drop_repeats(
        [(n, m) for n, m in every if len(rounds_of[_pair(m, key)]) == 1], key
    )
    for _, found in disagreeing:
        out(found, "repeated_result_disagrees")
    if not structure_ok(placed, rounds, key):
        return all_out("round_structure_inconsistent")
    try:
        event = _event(title, page, entry, max(places, 2), rounds, source)
        # Raises for an event still running when the page was retrieved: its
        # results would be available after their own ingestion, so the whole
        # draw is quarantined as event_contract rather than match by match.
        results = _result_provenance(event)
    except ValueError as error:
        return all_out(f"event_contract: {error}")
    matches: list[Match] = []
    for number, found in placed:
        winner, loser = ids[found.winner], ids[found.loser]
        reason = next((r for r in (winner, loser) if not r.startswith("enwiki:")), None)
        if reason is None and winner == loser:
            reason = "same_player_on_both_sides"
        if reason is None:
            try:
                matches.append(
                    _match(found, event, results, number, PlayerId(winner), PlayerId(loser))
                )
                continue
            except ValueError as error:
                reason = f"match_contract: {error}"
        out(found, reason)
    return AdaptedDraw(event, tuple(matches), tuple(problems), repeats)
