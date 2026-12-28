"""List one round's matches from a live Wikipedia draw page, before they are played (#115).

``python -m web_interface.draw_list --draw TITLE --start-date D --surface S
--level L --places N --round R --starts-at T --out FILE`` reads one men's
singles main-draw article of English Wikipedia through the official API and
writes the file that ``monitoring_run log`` takes as ``--matches``. It logs
nothing itself. The policy allows live pages for this purpose only
(``source_policy.require_live_draws``).

**What the operator types.** The event's schedule facts and one start time for
the round: the start of its first match, with a time zone. A draw shows neither,
so nothing here fills them in. They are checked before the first request.

**What is read.** The draw's text, and for the players it links only their page
number, redirect, latest revision and whether the page has the tennis biography
infobox. A player is ``enwiki:<page id>`` and the event ``enwiki-draw:<page id>``,
as in the monthly dumps (``draw_adapter``), so predictions match later results.

**What is listed.** Pairs of the round whose two players both resolve and that
have no result, score or later-round place yet. Every other place is left out
with a reason, never guessed. A bracket goes in the draw by its round names; one
that cannot be placed is left out, and a draw whose size is not the typed
``--places`` is refused.

**Requests** go one at a time with ``maxlag`` and the project's public page as
contact. A busy answer is retried a few times after the wait it asks for;
anything else stops the command, and nothing is written.

Beside FILE, ``<name>.source.json`` records the revisions and read times, the
players' articles and what was left out, also when no match could be listed.
Neither file ever replaces another. Both are private: publication is withheld.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from email.message import Message
from email.utils import parsedate_to_datetime
import gzip
import http.client
import io
import json
import math
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import zlib

from tennis_api.evaluation.enwiki_run import POLICY, PrivateOutputRefused, require_private_output
from tennis_api.evaluation.release import ReleaseRefused
from tennis_api.ingestion.draw_adapter import MAX_REDIRECTS, page_title, round_label
from tennis_api.ingestion.enwiki_dataset import _DRAW
from tennis_api.ingestion.wikitext_draws import (
    _COMMENT,
    _TAG,
    DrawEntrant,
    _bold,
    _bracket_params,
    _brackets,
    _clean,
    _entrant,
    _is_bye,
    _present,
    _qualifying_ranges,
)
from tennis_api.source_policy import (
    LIVE_DRAWS_ENDPOINT,
    LiveDrawsRefused,
    load_policy,
    require_live_draws,
)
from web_interface.artifacts import sha256
from web_interface.monitoring_run import MonitoringRefused, _publish, read_matches
from web_interface.release import _pretty

PROJECT_PAGE = "https://github.com/chambsnoah/Tennis-Prediction"
USER_AGENT = (f"TennisPredictionDrawList/0.1 ({PROJECT_PAGE}) "
              f"Python-urllib/{sys.version_info.major}.{sys.version_info.minor}")
MAXLAG_SECONDS = 5
PAUSE_SECONDS = 1.0
MIN_WAIT_SECONDS = 5.0
MAX_WAIT_SECONDS = 120.0
MAX_ATTEMPTS = 3
TIMEOUT_SECONDS = 60.0
ANSWER_BYTES = 8 * 1024 * 1024
TITLES_PER_REQUEST = 50
_BIOGRAPHY_TEMPLATE = "Template:Infobox tennis biography"
_BUSY_CODES = frozenset({"maxlag", "ratelimited"})
_NOT_A_TITLE = re.compile(r"[<>\[\]{}|\x00-\x1f\x7f]")
_THIRD_PLACE = re.compile(r"bronze|third.place", re.IGNORECASE)
_FLAG = re.compile(r"\{\{\s*flag[^{}]*\}\}", re.IGNORECASE)  # an empty place often keeps one
_PLACEHOLDER = re.compile(
    r"(?:qualifiers?|lucky losers?|alternates?|special exempts?|winner of|loser of|to be)\b.*"
    r"|(?:tb[acd]|q|ll|\?+)(?:\s*\d+)?", re.IGNORECASE)


class DrawListRefused(ValueError):
    """The round cannot be listed; nothing was written."""


# --- the API ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Answer:
    status: int
    headers: Mapping[str, str]
    """By lower-case name."""
    body: bytes


Send = Callable[[str], Answer]
Sleep = Callable[[float], None]
Clock = Callable[[], datetime]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """The API answers at its own address; another one is not followed."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _headers(message: Message) -> dict[str, str]:
    return {name.lower(): value for name, value in message.items()}


def send(url: str) -> Answer:
    """One GET request; an HTTP error is an answer, a broken connection a refusal."""
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"})
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            data = response.read(ANSWER_BYTES + 1)
            if len(data) <= ANSWER_BYTES and response.headers.get("Content-Encoding") == "gzip":
                with gzip.GzipFile(fileobj=io.BytesIO(data)) as stream:
                    data = stream.read(ANSWER_BYTES + 1)
            if len(data) > ANSWER_BYTES:
                raise DrawListRefused("Wikipedia's answer is too large")
            return Answer(response.status, _headers(response.headers), data)
    except urllib.error.HTTPError as error:
        with error:
            return Answer(error.code, _headers(error.headers), b"")
    except (OSError, EOFError, zlib.error, http.client.HTTPException) as error:
        raise DrawListRefused(
            f"Wikipedia could not be read ({type(error).__name__}); try again later") from None


def _asked_wait(headers: Mapping[str, str], now: datetime) -> float | None:
    """The ``Retry-After`` header in seconds: a number or an HTTP date."""
    text = (headers.get("retry-after") or "").strip()
    if text.isascii() and text.isdecimal():
        return float(text)
    try:
        until = parsedate_to_datetime(text)
    except ValueError:
        return None
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return max((until - now).total_seconds(), 0.0)


class Api:
    """Read-only queries, one at a time, that wait when Wikipedia asks for it."""

    def __init__(self, send: Send, sleep: Sleep, clock: Clock) -> None:
        self._send, self._sleep, self._clock = send, sleep, clock
        self.requests = 0

    def query(self, **params: str) -> tuple[dict[str, Any], datetime]:
        """The ``query`` part of the answer, and when it was read."""
        url = LIVE_DRAWS_ENDPOINT + "?" + urllib.parse.urlencode({
            "action": "query", "format": "json", "formatversion": "2",
            "maxlag": str(MAXLAG_SECONDS), **params})
        for attempt in range(MAX_ATTEMPTS):
            if self.requests:
                self._sleep(PAUSE_SECONDS)
            self.requests += 1
            answer = self._send(url)
            asked = _asked_wait(answer.headers, self._clock())
            if answer.status == 200:
                document = self._document(answer.body)
                error = document.get("error")
                if error is None:
                    found = document.get("query")
                    if not isinstance(found, dict) or "continue" in document:
                        raise DrawListRefused("Wikipedia's answer is incomplete")
                    return found, self._clock()
                code = error.get("code") if isinstance(error, dict) else None
                if code not in _BUSY_CODES:
                    raise DrawListRefused(f"Wikipedia refused the request ({code})")
            # A 503 without Retry-After is not a request to wait: repeating it adds load.
            elif answer.status != 429 and (answer.status != 503 or asked is None):
                raise DrawListRefused(
                    f"Wikipedia answered with HTTP status {answer.status}; try again later")
            wait = max(MIN_WAIT_SECONDS * 2 ** attempt if asked is None else asked,
                       MIN_WAIT_SECONDS)
            if wait > MAX_WAIT_SECONDS:
                raise DrawListRefused(
                    f"Wikipedia is busy and asks to wait {math.ceil(wait)} seconds; try again later")
            if attempt + 1 < MAX_ATTEMPTS:
                self._sleep(wait)
        raise DrawListRefused("Wikipedia is still busy; try again later")

    @staticmethod
    def _document(body: bytes) -> dict[str, Any]:
        try:
            document = json.loads(body)
        except ValueError:
            document = None
        if not isinstance(document, dict):
            raise DrawListRefused("Wikipedia's answer cannot be read")
        return document


@dataclass(frozen=True)
class DrawPage:
    page_id: int
    title: str
    revision_id: int
    revised_at: str
    read_at: datetime
    text: str


@dataclass(frozen=True)
class PlayerPage:
    page_id: int
    title: str
    revision_id: int
    read_at: datetime
    tennis_biography: bool


def read_draw_page(api: Api, title: str) -> DrawPage:
    """The current revision of one men's singles main-draw article."""
    def only(found: dict[str, Any]) -> dict[str, Any]:
        (page,) = found["pages"]
        if page.get("missing") or page.get("invalid"):
            raise DrawListRefused(f"Wikipedia has no article named {title!r}")
        if page["ns"] != 0:
            raise DrawListRefused(f"{title!r} is not an article")
        _require_draw_title(str(page["title"]))
        if _event_name(str(page["title"])) != _event_name(title):
            raise DrawListRefused(f"{title!r} now leads to {page['title']!r}; if that is the "
                                  "same event, run again with that name")
        return dict(page)

    try:
        # A redirect may end at another kind of article, whose text may not be read.
        target = only(api.query(titles=title, prop="info", redirects="1")[0])
        found, read_at = api.query(pageids=str(int(target["pageid"])), prop="revisions",
                                   rvslots="main", rvprop="ids|timestamp|content")
        page = only(found)
        (revision,) = page["revisions"]
        content = revision["slots"]["main"]
        if content["contentmodel"] != "wikitext":
            raise DrawListRefused(f"{title!r} is not an article")
        draw = DrawPage(int(page["pageid"]), str(page["title"]), int(revision["revid"]),
                        str(revision["timestamp"]), read_at, str(content["content"]))
    except (KeyError, TypeError, AttributeError) as error:
        raise DrawListRefused(f"Wikipedia's answer lacks {error}") from None
    except ValueError as error:
        if isinstance(error, DrawListRefused):
            raise
        raise DrawListRefused("Wikipedia's answer does not hold exactly one page") from None
    return draw


def read_players(api: Api, links: Iterable[str]) -> dict[str, PlayerPage]:
    """The article each link target ends at, by ``page_title`` of the target."""
    titles = sorted({title for title in map(page_title, links)
                     if title and len(title.encode()) <= 255 and not _NOT_A_TITLE.search(title)})
    players: dict[str, PlayerPage] = {}
    for first in range(0, len(titles), TITLES_PER_REQUEST):
        batch = titles[first:first + TITLES_PER_REQUEST]
        found, read_at = api.query(titles="|".join(batch), prop="info|templates", redirects="1",
                                   tltemplates=_BIOGRAPHY_TEMPLATE, tllimit="max")
        try:
            normalized = {item["from"]: item["to"] for item in found.get("normalized", ())}
            redirects = {item["from"]: item["to"] for item in found.get("redirects", ())}
            pages = {page["title"]: page for page in found.get("pages", ())}
            for title in batch:
                target = normalized.get(title, title)
                for _ in range(MAX_REDIRECTS):
                    target = redirects.get(target, target)
                page = pages.get(target)
                if (page is None or target in redirects or page.get("missing")
                        or page.get("invalid") or page["ns"] != 0):
                    continue
                players[title] = PlayerPage(
                    int(page["pageid"]), page["title"], int(page["lastrevid"]), read_at,
                    any(item["title"] == _BIOGRAPHY_TEMPLATE
                        for item in page.get("templates", ())))
        except (KeyError, TypeError, ValueError, AttributeError):
            raise DrawListRefused("Wikipedia's answer about the players cannot be read") from None
    return players


# --- the draw -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Place:
    """Two facing places of one bracket, as the page shows them now."""

    bracket: int
    round_number: int
    """In the draw, not in the bracket."""
    match_number: int
    sides: tuple[DrawEntrant | None, DrawEntrant | None]
    bye: bool
    unreadable: bool
    marked: bool
    """A winner is bold, a score is filled in or the next place in the bracket is taken."""
    opens: bool
    """In its bracket's first round: who comes here is decided in another bracket."""
    closes: bool
    """In its bracket's last round: the winner goes to another bracket."""
    third_place: bool


@dataclass(frozen=True)
class LeftOut:
    bracket: int
    match_number: int | None
    players: tuple[str | None, ...]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"bracket": self.bracket, "match_number": self.match_number,
                "players": list(self.players), "reason": self.reason}


def _placeholder(entrant: DrawEntrant) -> bool:
    return bool(_PLACEHOLDER.fullmatch(_clean(_TAG.sub(" ", entrant.name))))


def _bracket_size(body: str) -> tuple[int, bool]:
    """The players a ``16TeamBracket...`` template has room for, a power of two, and
    whether it is a ``-Byes`` form, which leaves out the places of first-round byes."""
    name = body.split("|", 1)[0].strip().lower()
    found = re.match(r"\d{1,3}(?!\d)", name)
    size = 2 ** math.ceil(math.log2(max(int(found.group()), 2))) if found else 2
    return size, "-byes" in name


def read_places(text: str, rounds: int, opens_in: int = 1
                ) -> tuple[list[Place], list[LeftOut]]:
    """Every pair of places of the main draw, and the brackets left out whole.

    ``opens_in`` is the round the brackets start in: later than 1 after a group stage."""
    text = _COMMENT.sub("", text)
    qualifying = _qualifying_ranges(text)
    brackets = []
    for number, (offset, body) in enumerate(_brackets(text)):
        if not any(start <= offset < end for start, end in qualifying):
            brackets.append((number, *_bracket_size(body), _bracket_params(body)))
    places: list[Place] = []
    left_out: list[LeftOut] = []
    opening: dict[int, int] = {}
    room: Counter[int] = Counter()
    """Players the brackets that start in each round have room for, by rounds before it."""
    for number, size, byes_left_out, (names, slots, unreadable, third) in brackets:
        if unreadable:
            left_out.append(LeftOut(number, None, (), "bracket_unreadable"))
            continue
        depth = max((round_number for round_number, _ in slots), default=1)
        levels = max(depth, int(math.log2(size)))
        implied = set()
        for own in range(1, levels + 1):
            label = round_label(names.get(own))
            if label is not None:
                implied.add((label[1] if label[0] == "start" else rounds - label[1]) - own)
        if not implied and len(brackets) == 1:
            implied = {0}  # as the ingestion places it; the size check below still applies
        shift = next(iter(implied)) if len(implied) == 1 else -1
        if shift < 0 or depth + shift > rounds:
            left_out.append(LeftOut(number, None, (), "bracket_round_names_unclear"))
            continue
        # The parser puts a third-place match beside the final, in places 3 and 4.
        beside = {(depth, 3), (depth, 4)} if third and depth + shift == rounds else set()
        if any(slot > size // 2 ** (own - 1) for own, slot in slots.keys() - beside):
            raise DrawListRefused("a bracket of the page shows players outside its own places")
        alone = size == 2 and shift == rounds - 1 and bool(_THIRD_PLACE.search(names.get(1, "")))
        if not alone:
            room[shift] += size
        if shift == 0:
            opening[number] = size
        # Also the pairs the page has no parameters for: they are empty, not absent.
        pairs = {(own, match) for own in range(1, min(levels, rounds - shift) + 1)
                 for match in range(1, size // 2 ** own + 1)}
        for own, match in sorted(pairs | {(own, (slot + 1) // 2) for own, slot in slots}):
            cells = [slots.get((own, 2 * match - back), {}) for back in (1, 0)]
            teams = [cell.get("team", "") for cell in cells]
            sides = (_entrant(teams[0], None), _entrant(teams[1], None))
            byes = [_is_bye(team) for team in teams]
            if byes_left_out and own == 1 and not any(cells):
                byes = [True, True]
            following = _entrant(slots.get((own + 1, match), {}).get("team", ""), None)
            places.append(Place(
                number, own + shift, match, sides, any(byes),
                any(side is None and not bye and _present(_FLAG.sub(" ", team))
                    for side, bye, team in zip(sides, byes, teams)),
                any(_bold(team) for team in teams) or any(
                    _present(value) for cell in cells for name, value in cell.items()
                    if name.startswith("score"))
                or (following is not None and not _placeholder(following)),
                own == 1, own == levels, alone or (own, 2 * match) in beside))
    if not places:
        raise DrawListRefused("the page has no draw that can be read yet")
    full = 2 ** rounds
    # An empty overview of the whole draw beside its sections says nothing: ignore it.
    # A filled one is refused below, since the two could disagree.
    if room[0] == 2 * full:
        used = {place.bracket for place in places
                if any(place.sides) or place.marked or place.unreadable}
        empty = next((number for number, size in opening.items()
                      if size == full and number not in used), None)
        if empty is not None:
            room[0] -= full
            places = [place for place in places if place.bracket != empty]
    if sum(place.third_place for place in places) > 1:
        raise DrawListRefused("the page shows more than one third-place match")
    # Brackets that start in a round cannot hold more players than are left in it.
    for shift, players in sorted(room.items()):
        if players > full // 2 ** shift:
            raise DrawListRefused(f"the page's draw has room for {players} players in round "
                                  f"{shift + 1}, which does not fit --places")
    # Unless a bracket was left out, those that open the draw hold exactly the typed size.
    opening_room = room[opens_in - 1]
    if not left_out and opening_room != full // 2 ** (opens_in - 1):
        raise DrawListRefused(f"the page's draw has room for {opening_room} players in round "
                              f"{opens_in}, which does not fit --places")
    return places, left_out


def linked(places: Iterable[Place], round_number: int) -> set[str]:
    """Link targets of the players shown from this round on."""
    return {side.link for place in places if place.round_number >= round_number
            for side in place.sides
            if side is not None and side.link and not _placeholder(side)}


@dataclass(frozen=True)
class Listed:
    names: tuple[str, str]
    """As the draw shows them; the link decides who it is."""
    pages: tuple[PlayerPage, PlayerPage]

    @property
    def page_ids(self) -> tuple[int, int]:
        return self.pages[0].page_id, self.pages[1].page_id


def list_round(places: list[Place], round_number: int, players: Mapping[str, PlayerPage],
               most: int) -> tuple[list[Listed], list[LeftOut], int]:
    """The round's matches still to be played, what was left out, and its byes.

    A page that shows more than ``most`` matches in the round is refused. A third-place
    match does not count: ``read_places`` allows one."""

    def page(entrant: DrawEntrant) -> PlayerPage | None:
        return players.get(page_title(entrant.link)) if entrant.link else None

    def key(entrant: DrawEntrant) -> str:
        found = page(entrant)
        return f"id:{found.page_id}" if found else f"name:{entrant.name.casefold()}"

    def problem(entrant: DrawEntrant) -> str | None:
        found = page(entrant)
        if _placeholder(entrant):
            return "qualifier_not_filled_in"
        if not entrant.link:
            return "player_not_linked"
        if found is None:
            return "player_without_article"
        return None if found.tennis_biography else "link_is_not_a_tennis_player"

    def known(place: Place) -> list[str]:
        return [key(side) for side in place.sides if side is not None and not _placeholder(side)]

    later = {name for place in places if place.round_number > round_number
             for name in known(place)}

    def shown_as(place: Place) -> set[str]:
        """The pair's players by ID, by article and as shown."""
        shown = set(known(place))
        for side in place.sides:
            if side is not None and not _placeholder(side):
                found = page(side)
                shown |= {f"name:{name.casefold()}"
                          for name in (side.name, found.title if found else side.name)}
        return shown

    def advanced(place: Place) -> bool:
        """Whether a player of this pair is shown in a later round, also by plain name."""
        return bool(later & shown_as(place))

    current = [place for place in places if place.round_number == round_number]
    # Every pair counts, also one already played or with a qualifier. Not one with an empty
    # place: that can be a bye. Pairs that share a player are one match shown again, or are
    # left out below. A name tells who a player is only where a copy has no article.
    shown: list[tuple[set[str], set[str]]] = []
    for place in current:
        if place.third_place or place.bye or None in place.sides:
            continue
        keys, names_too = set(known(place)), shown_as(place)
        apart = []
        for other in shown:
            if other[0] & names_too or keys & other[1]:
                keys, names_too = keys | other[0], names_too | other[1]
            else:
                apart.append(other)
        shown = [*apart, (keys, names_too)]
    if len(shown) > most:
        raise DrawListRefused("the page shows more matches in this round than the draw has")
    everyone = {name for place in current for name in shown_as(place)}
    # A next-round name that fits nobody: any bracket's last match may have been decided.
    unclear = {place.bracket for place in places
               if place.opens and place.round_number == round_number + 1
               and any(name.startswith("name:") and name not in everyone for name in known(place))}
    uncertain = {frozenset(known(place)) for place in current
                 if place.closes and unclear - {place.bracket}}
    opponents: dict[str, set[str]] = defaultdict(set)
    played: set[frozenset[str]] = set()
    for place in current:
        names = known(place)
        if len(names) == 2:
            opponents[names[0]].add(names[1])
            opponents[names[1]].add(names[0])
            if place.marked or advanced(place):
                played.add(frozenset(names))
    listed: dict[frozenset[str], Listed] = {}
    left_out = []
    byes = 0
    for place in current:
        first, second = place.sides
        names = known(place)
        reason: str | None
        if place.unreadable:
            reason = "row_unreadable"
        elif place.bye:
            byes += 1
            continue
        elif first is None or second is None:
            reason = "place_empty"
        elif frozenset(names) in played or place.marked or advanced(place):
            reason = "already_has_result_or_score"
        else:
            reason = problem(first) or problem(second)
            if reason is None and names[0] == names[1]:
                reason = "same_player_twice"
            if reason is None and any(len(opponents[name]) > 1 for name in names):
                reason = "player_in_two_matches"
            if reason is None and frozenset(names) in uncertain:
                reason = "next_round_name_unclear"
        if reason is not None:
            left_out.append(LeftOut(place.bracket, place.match_number, tuple(
                None if side is None else side.name for side in place.sides), reason))
            continue
        assert first is not None and second is not None
        one, two = page(first), page(second)
        assert one is not None and two is not None
        # A "Finals" bracket may show a section's last round again.
        listed.setdefault(frozenset(names), Listed((first.name, second.name),
                                                   (one, two)))
    return list(listed.values()), left_out, byes


# --- the command ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Request:
    """What the operator typed."""

    draw: str
    start_date: str
    surface: str
    level: str
    places: int
    round_number: int
    starts_at: str

    def document(self, page_id: int, name: str, pairs: Iterable[tuple[int, int]]) -> dict[str, Any]:
        """The ``--matches`` file of ``monitoring_run log``."""
        return {"schema_version": 1, "events": [{
            "page_id": page_id, "name": name, "start_date": self.start_date,
            "surface": self.surface, "level": self.level, "places": self.places,
            "matches": [{"players": list(pair), "round_number": self.round_number,
                         "starts_at": self.starts_at} for pair in pairs]}]}


def _event_name(title: str) -> str:
    """The title without its last part, such as "Singles"."""
    return re.split(r"\s*[\u2013-]\s*(?=[^\u2013-]*$)", page_title(title))[0].casefold()


def _require_draw_title(title: str) -> None:
    if not _DRAW.fullmatch(title):
        raise DrawListRefused(f"{title!r} is not a men's singles main draw: the article's name "
                              "ends in \u201c\u2013 Singles\u201d or \u201c\u2013 Men's singles\u201d")


def _require_loggable(data: bytes, now: datetime) -> None:
    """Refuse what ``log`` would refuse, by reading it the way ``log`` does."""
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "matches.json"
        path.write_bytes(data)
        try:
            ((_, fixtures),) = read_matches(path, now)
        except MonitoringRefused as error:
            raise DrawListRefused(str(error).replace(str(path), "the typed event or round")) from None
    if any(fixture.starts_at <= now for fixture in fixtures):
        raise DrawListRefused("--starts-at has passed: a round is listed before its first match")


def _new_file(path: Path) -> Path:
    resolved = require_private_output(path)
    if resolved.exists() or not resolved.parent.is_dir():
        raise DrawListRefused(f"{path} must be a new file in an existing folder")
    return resolved


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def write_round(request: Request, out: Path, policy: Mapping[str, Any], *, send: Send = send,
                sleep: Sleep = time.sleep, clock: Clock = _utc_now) -> dict[str, Any]:
    """Read the draw and write the round's matches; the summary names what was left out."""
    title = page_title(request.draw)
    _require_draw_title(title)
    if _NOT_A_TITLE.search(title):
        raise DrawListRefused("--draw must be the name of one article")
    out = _new_file(out)
    source_out = _new_file(out.with_name(out.stem + ".source.json"))
    now = clock()
    _require_loggable(_pretty(request.document(1, title, [(1, 2)])), now)
    reference = require_live_draws(policy, now.date())

    api = Api(send, sleep, clock)
    draw = read_draw_page(api, title)
    rounds = math.ceil(math.log2(request.places))
    # The season finals have groups before their semifinals, as `monitoring_run` also knows.
    opens_in = max(rounds - 1, 1) if "finals" in request.level.lower() else 1
    places, unplaced = read_places(draw.text, rounds, opens_in)
    players = read_players(api, linked(places, request.round_number))
    # In the first round, the players without a match have a bye.
    most = (request.places - 2 ** (rounds - 1) if request.round_number == 1
            else 2 ** (rounds - request.round_number))
    listed, left_out, byes = list_round(places, request.round_number, players, most)
    left_out = unplaced + left_out
    summary: dict[str, Any] = {
        "draw": draw.title, "page_id": draw.page_id, "revision_id": draw.revision_id,
        "revised_at": draw.revised_at, "read_at": draw.read_at.isoformat(),
        "round_number": request.round_number, "requests": api.requests, "listed": len(listed),
        "byes": byes, "left_out_by_reason": dict(sorted(Counter(
            item.reason for item in left_out).items())),
        "left_out": [item.to_dict() for item in left_out],
    }
    data = None
    if listed:
        data = _pretty(request.document(
            draw.page_id, draw.title, [item.page_ids for item in listed]))
        _require_loggable(data, clock())
    record = _pretty({
        "schema_version": 1, **summary, "matches_sha256": None if data is None else sha256(data),
        "policy_version": policy["policy_version"], "permission_reference": reference,
        "article": f"https://en.wikipedia.org/w/index.php?curid={draw.page_id}"
                   f"&oldid={draw.revision_id}",
        "creator": "Wikipedia contributors", "license": policy["source"]["license"],
        "license_url": policy["source"]["license_url"],
        "matches": [{"players": [{"shown_as": name, "article": page.title, "page_id": page.page_id}
                                 for name, page in zip(item.names, item.pages)]}
                    for item in listed],
        "player_pages": [{"link": link, "title": page.title, "page_id": page.page_id,
                          "revision_id": page.revision_id, "read_at": page.read_at.isoformat()}
                         for link, page in sorted(players.items())],
    })
    _publish(source_out, record)
    if data is not None:
        try:
            _publish(out, data)
        except BaseException:
            # Interrupted after the list was in place, the record still describes it.
            if not (out.exists() and out.read_bytes() == data):
                source_out.unlink()
            raise
    return {**summary, "file": out.name if listed else None, "source_file": source_out.name}


REFUSALS = (DrawListRefused, LiveDrawsRefused, MonitoringRefused, PrivateOutputRefused,
            ReleaseRefused)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m web_interface.draw_list", description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--draw", required=True, help="name of the singles draw article")
    parser.add_argument("--start-date", required=True, help="the event's week, YYYY-MM-DD")
    parser.add_argument("--surface", required=True, help="hard, clay, grass or carpet")
    parser.add_argument("--level", required=True, help="as the ATP season article writes it")
    parser.add_argument("--places", type=int, required=True, help="size of the singles draw")
    parser.add_argument("--round", type=int, required=True, help="1 is the first main-draw round")
    parser.add_argument("--starts-at", required=True,
                        help="start of the round's first match, with a time zone")
    parser.add_argument("--out", type=Path, required=True, help="new private file")
    args = parser.parse_args(argv)
    request = Request(args.draw, args.start_date, args.surface, args.level, args.places,
                      args.round, args.starts_at)
    try:
        summary = write_round(request, args.out, load_policy(POLICY))
    except REFUSALS as error:
        print(error, file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=1, sort_keys=True, ensure_ascii=False))
    if summary["file"] is None:
        print("no match of this round can be listed; only the source record was written", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
