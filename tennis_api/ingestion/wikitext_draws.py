"""Parse tennis bracket templates in draw-article wikitext into draw results (#10).

The selected source is English Wikipedia singles draw articles, whose draws are
written as bracket template calls such as ``{{16TeamBracket-Compact-Tennis3 ...}}``
with numbered parameters::

    | RD1=First round
    | RD1-seed01=1
    | RD1-team01={{flagicon|AAA}} '''[[Player One|P One]]'''
    | RD1-score01-1='''6'''
    | RD1-score01-2=6<sup>4</sup>
    | RD1-team02=[[Player Two|P Two]]
    | RD1-score02-1=3
    | RD1-score02-2='''7'''

Round ``r`` slot ``2m-1`` meets slot ``2m`` in match ``m``; the winner is the
bold entrant; a superscript is the loser's tiebreak points in that set; ``w/o``
marks a walkover; ``r`` or ``ret`` after a set marks a retirement; ``Bye`` is a
bye, which is not a match (policy ``result_semantics.bye``).

This module was written from that general convention, **not** from any real
article or dump: no draw text was read, and the tests use invented wikitext
only. The marker forms above are assumptions for the coverage audit to check
against the pinned dump. Anything the parser does not recognise is quarantined
with a reason (``unparseable_score`` and others) rather than guessed, so an
unexpected layout lowers coverage instead of inventing results.

The output is draw-level: display names, link targets and raw seed text, not
canonical player ids or ``Match`` records. Mapping entrants to reviewed player
identities and draws to events is separate work.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re
from typing import Iterator

_BRACKET_NAME = re.compile(r"\s*\d+TeamBracket[-\w]*Tennis[-\w]*\s*", re.IGNORECASE)
_PARAM = re.compile(r"RD(\d+)-(seed|team|score)(\d+)(?:-(\d+))?", re.IGNORECASE)
_ROUND_NAME = re.compile(r"RD(\d+)", re.IGNORECASE)
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_LINK = re.compile(r"\[\[([^\[\]|]+)(?:\|([^\[\]]*))?\]\]")
_BOLD = re.compile(r"'''(.*?)'''", re.DOTALL)
_FILE_LINK = re.compile(r"(?:file|image):", re.IGNORECASE)
_TAG = re.compile(r"</?[a-z][^>]*>", re.IGNORECASE)
_GAMES = re.compile(r"(\d{1,2})(?:<sup>\s*(\d{1,2})\s*</sup>)?")
_RETIRED = re.compile(
    r"(?:(\d{1,2})(?:<sup>\s*(\d{1,2})\s*</sup>)?)?\s*(?:<sup>)?\s*(?:r|ret)\.?\s*(?:</sup>)?",
    re.IGNORECASE,
)
_WALKOVER = re.compile(r"w/?o\.?", re.IGNORECASE)
_MAX_SETS = 5
_MAX_DIGITS = 4
_WRAPPERS = frozenset({"nowrap", "nobr", "small", "big"})


class DrawStatus(str, Enum):
    COMPLETED = "completed"
    RETIRED = "retired"
    WALKOVER = "walkover"


@dataclass(frozen=True)
class DrawEntrant:
    """An entrant as the draw shows them; ``link`` is the article target."""

    name: str
    link: str | None
    seed: str | None


def _same_entrant(first: DrawEntrant, second: DrawEntrant) -> bool:
    """Links decide when both cells link; otherwise the display names do."""
    if first.link is not None and second.link is not None:
        return first.link.strip().casefold() == second.link.strip().casefold()
    return first.name.casefold() == second.name.casefold()


@dataclass(frozen=True)
class SetScore:
    """One set from the match winner's side; ``tiebreak`` is the set loser's points."""

    winner_games: int
    loser_games: int
    tiebreak: int | None = None


@dataclass(frozen=True)
class DrawMatch:
    bracket: int
    """0-based position of the bracket template in the article."""
    round_number: int
    round_name: str | None
    match_number: int
    winner: DrawEntrant
    loser: DrawEntrant
    status: DrawStatus
    sets: tuple[SetScore, ...]


@dataclass(frozen=True)
class DrawProblem:
    """A slot pair that could not be turned into a result, and why."""

    bracket: int
    round_number: int
    match_number: int
    reason: str


@dataclass(frozen=True)
class ParsedDraw:
    matches: tuple[DrawMatch, ...]
    byes: int
    """Pairs where one side is an explicit ``Bye``."""
    unfilled: int
    """Pairs with one entrant and an empty opponent slot, e.g. not yet played."""
    quarantined: tuple[DrawProblem, ...]


@dataclass(frozen=True)
class _Cell:
    """One side's raw score cell: games, tiebreak points and markers."""

    games: int | None
    tiebreak: int | None
    retired: bool
    walkover: bool


class _Unparseable(ValueError):
    """A score that cannot be read; ``reason`` is the quarantine reason."""

    def __init__(self, detail: str, reason: str = "unparseable_score") -> None:
        super().__init__(detail)
        self.reason = reason


def _templates(text: str) -> Iterator[str]:
    """Bodies of the outermost ``{{...}}`` calls, nesting-aware."""
    depth = 0
    start = 0
    index = 0
    while index < len(text) - 1:
        pair = text[index:index + 2]
        if pair == "{{":
            if depth == 0:
                start = index + 2
            depth += 1
            index += 2
        elif pair == "}}" and depth:
            depth -= 1
            if depth == 0:
                yield text[start:index]
            index += 2
        else:
            index += 1


def _split_params(body: str) -> list[str]:
    """Split a template body on ``|`` outside nested templates and links."""
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    index = 0
    while index < len(body):
        pair = body[index:index + 2]
        if pair in ("{{", "[["):
            depth += 1
            current.append(pair)
            index += 2
        elif pair in ("}}", "]]") and depth:
            depth -= 1
            current.append(pair)
            index += 2
        elif body[index] == "|" and depth == 0:
            parts.append("".join(current))
            current = []
            index += 1
        else:
            current.append(body[index])
            index += 1
    parts.append("".join(current))
    return parts


def _unwrap(value: str) -> str:
    """Keep the text of formatting wrappers such as ``{{nowrap|...}}``; drop
    every other template (flags and the like). One nesting level per pass, so
    depth is bounded by the input, not the call stack."""
    while True:
        bodies = list(_templates(value))
        if not bodies:
            return value
        for body in bodies:
            parts = _split_params(body)
            keep = parts[0].strip().casefold() in _WRAPPERS and len(parts) > 1
            value = value.replace("{{" + body + "}}", parts[1] if keep else " ", 1)


def _clean(value: str) -> str:
    value = value.replace("&nbsp;", " ").replace("'''", "").replace("''", "")
    return " ".join(value.split())


def _is_bye(team: str) -> bool:
    return _clean(_TAG.sub(" ", _unwrap(team))).casefold() == "bye"


def _entrant(team: str, seed: str | None) -> DrawEntrant | None:
    """The entrant in a team cell, or ``None`` for an empty cell or a bye."""
    # Flag and other non-formatting templates go first, so a link inside one
    # is never taken for the entrant; links inside formatting wrappers stay.
    winner_free = _unwrap(team.replace("'''", ""))
    for match in _LINK.finditer(winner_free):
        target = match.group(1).strip()
        if _FILE_LINK.match(target):
            continue
        label = match.group(2)
        name = _clean(label if label is not None and label.strip() else target)
        return DrawEntrant(name=name, link=target.replace("_", " "), seed=seed)
    without_files = _LINK.sub(
        lambda link: " " if _FILE_LINK.match(link.group(1).strip()) else link.group(0),
        winner_free,
    )
    plain = _clean(_TAG.sub(" ", without_files))
    if not plain or plain.casefold() == "bye":
        return None
    return DrawEntrant(name=plain, link=None, seed=seed)


def _bold(team: str) -> bool:
    """Bold marks the winner when it covers a readable name, also inside a
    formatting wrapper such as ``{{nowrap|...}}``. Bold inside or around a
    dropped template (a flag) alone does not count; an unclosed bold runs to
    the end of the cell, as in wikitext."""
    text = _unwrap(team)
    if text.count("'''") % 2:
        text += "'''"
    return any(_entrant(span, None) is not None for span in _BOLD.findall(text))


def _cell(value: str) -> _Cell:
    text = _clean(value)
    if not text:
        return _Cell(None, None, False, False)
    if _WALKOVER.fullmatch(text):
        return _Cell(None, None, False, True)
    games = _GAMES.fullmatch(text)
    if games:
        tiebreak = int(games.group(2)) if games.group(2) else None
        return _Cell(int(games.group(1)), tiebreak, False, False)
    retired = _RETIRED.fullmatch(text)
    if retired:
        played = int(retired.group(1)) if retired.group(1) else None
        tiebreak = int(retired.group(2)) if retired.group(2) else None
        return _Cell(played, tiebreak, True, False)
    raise _Unparseable(text)


def _sets(
    winner_cells: list[_Cell], loser_cells: list[_Cell]
) -> tuple[DrawStatus, tuple[SetScore, ...]]:
    """Pair the two sides' cells into sets and classify the result."""
    cells = winner_cells + loser_cells
    if any(cell.walkover for cell in cells):
        if any(cell.games is not None for cell in cells):
            raise _Unparseable("walkover_with_games")
        if any(cell.retired for cell in cells):
            raise _Unparseable("walkover_and_retirement")
        return DrawStatus.WALKOVER, ()
    if any(cell.retired for cell in winner_cells):
        raise _Unparseable("winner_retired", "retirement_marked_on_winner")
    retired = any(cell.retired for cell in loser_cells)
    if retired:
        played = [
            i for i, (w, lo) in enumerate(zip(winner_cells, loser_cells))
            if w.games is not None or lo.games is not None
        ]
        marked = min(i for i, cell in enumerate(loser_cells) if cell.retired)
        if played and marked < played[-1]:
            raise _Unparseable("play_after_retirement")
    sets: list[SetScore] = []
    gap = False
    for winner_cell, loser_cell in zip(winner_cells, loser_cells):
        if winner_cell.games is None and loser_cell.games is None:
            gap = True
            continue
        if gap:
            raise _Unparseable("gap_between_sets")
        if winner_cell.games is None or loser_cell.games is None:
            raise _Unparseable("one_sided_set")
        tiebreaks = [
            cell.tiebreak for cell in (winner_cell, loser_cell) if cell.tiebreak is not None
        ]
        if len(tiebreaks) > 1:
            raise _Unparseable("two_tiebreak_scores")
        # The superscript belongs to the side that lost the set.
        won, lost = winner_cell.games, loser_cell.games
        if (winner_cell.tiebreak is not None and won >= lost) or (
            loser_cell.tiebreak is not None and lost >= won
        ):
            raise _Unparseable("tiebreak_on_set_winner")
        sets.append(
            SetScore(winner_cell.games, loser_cell.games, tiebreaks[0] if tiebreaks else None)
        )
    if not sets and not retired:
        raise _Unparseable("no_score")
    return (DrawStatus.RETIRED if retired else DrawStatus.COMPLETED), tuple(sets)


def _set_won(score: SetScore) -> bool | None:
    """Whether the match winner took this set; ``None`` if it is undecided."""
    if score.winner_games == score.loser_games:
        return None
    return score.winner_games > score.loser_games


def _consistent(status: DrawStatus, sets: tuple[SetScore, ...]) -> bool:
    """A completed match: every set decided, and the winner took more sets."""
    if status is not DrawStatus.COMPLETED:
        return True
    outcomes = [_set_won(score) for score in sets]
    if any(outcome is None for outcome in outcomes):
        return False
    won = sum(1 for outcome in outcomes if outcome)
    return won > len(outcomes) - won


def _bracket_params(
    body: str,
) -> tuple[dict[int, str], dict[tuple[int, int], dict[str, str]], bool]:
    """Round names, per (round, slot) the seed, team and score cells, and
    whether any round, slot or set number is too long to read."""
    rounds: dict[int, str] = {}
    slots: dict[tuple[int, int], dict[str, str]] = {}
    unreadable = False
    for part in _split_params(body)[1:]:
        key, separator, value = part.partition("=")
        if not separator:
            continue
        key = key.strip()
        param = _PARAM.fullmatch(key) or _ROUND_NAME.fullmatch(key)
        if param and any(len(group) > _MAX_DIGITS for group in param.groups() if group and group.isdigit()):
            unreadable = True
            continue
        param = _PARAM.fullmatch(key)
        if param:
            round_number, kind, slot, set_number = param.groups()
            cell = slots.setdefault((int(round_number), int(slot)), {})
            name = kind.lower() if set_number is None else f"score-{int(set_number)}"
            cell[name] = value.strip()
            continue
        round_name = _ROUND_NAME.fullmatch(key)
        if round_name:
            rounds[int(round_name.group(1))] = _clean(_TAG.sub(" ", value))
    return rounds, slots, unreadable


def _scores(cell: dict[str, str]) -> list[str]:
    numbers = sorted(int(key[6:]) for key in cell if key.startswith("score-"))
    if not numbers:
        return []
    if numbers[0] < 1 or numbers[-1] > _MAX_SETS:
        raise _Unparseable("set_number_out_of_range")
    return [cell.get(f"score-{n}", "") for n in range(1, max(numbers) + 1)]


def _parse_bracket(
    index: int, body: str
) -> tuple[list[DrawMatch], int, int, list[DrawProblem]]:
    rounds, slots, unreadable_parameter = _bracket_params(body)
    if unreadable_parameter:
        return [], 0, 0, [DrawProblem(index, 0, 0, "unreadable_parameter")]
    matches: list[DrawMatch] = []
    problems: list[DrawProblem] = []
    byes = 0
    unfilled = 0
    pairs = sorted({(r, (slot + 1) // 2) for r, slot in slots})
    for round_number, match_number in pairs:
        sides = [slots.get((round_number, 2 * match_number - offset), {}) for offset in (1, 0)]
        entrants = [
            _entrant(side.get("team", ""), _clean(side.get("seed", "")) or None) for side in sides
        ]
        unreadable = any(
            entrant is None and _clean(_TAG.sub(" ", side.get("team", ""))) and not _is_bye(
                side.get("team", "")
            )
            for entrant, side in zip(entrants, sides)
        )
        if unreadable:
            problems.append(DrawProblem(index, round_number, match_number, "unreadable_entrant"))
            continue
        present = [entrant for entrant in entrants if entrant is not None]
        if not present:
            continue
        if len(present) == 1:
            if any(_is_bye(side.get("team", "")) for side in sides):
                byes += 1
            else:
                unfilled += 1
            continue
        a, b = entrants
        assert a is not None and b is not None
        bold = [_bold(side.get("team", "")) for side in sides]
        if bold == [False, False] or bold == [True, True]:
            reason = "no_winner_marked" if not bold[0] else "both_entrants_marked_winner"
            problems.append(DrawProblem(index, round_number, match_number, reason))
            continue
        winner_side = 0 if bold[0] else 1
        try:
            cells = [[_cell(value) for value in _scores(side)] for side in sides]
            width = max(len(cells[0]), len(cells[1]))
            for side_cells in cells:
                side_cells.extend([_Cell(None, None, False, False)] * (width - len(side_cells)))
            status, sets = _sets(cells[winner_side], cells[1 - winner_side])
        except _Unparseable as error:
            problems.append(DrawProblem(index, round_number, match_number, error.reason))
            continue
        if not _consistent(status, sets):
            problems.append(
                DrawProblem(index, round_number, match_number, "winner_did_not_win_more_sets")
            )
            continue
        winner, loser = (a, b) if winner_side == 0 else (b, a)
        matches.append(
            DrawMatch(
                bracket=index,
                round_number=round_number,
                round_name=rounds.get(round_number),
                match_number=match_number,
                winner=winner,
                loser=loser,
                status=status,
                sets=sets,
            )
        )
    return _check_advancement(index, matches, slots, problems), byes, unfilled, problems


def _check_advancement(
    index: int,
    matches: list[DrawMatch],
    slots: dict[tuple[int, int], dict[str, str]],
    problems: list[DrawProblem],
) -> list[DrawMatch]:
    """The winner of round ``r`` match ``m`` must fill round ``r+1`` slot ``m``.

    Checked only when that later slot is present in the same bracket. On a
    mismatch the earlier result is quarantined, since the draw contradicts it.
    """
    kept: list[DrawMatch] = []
    for match in matches:
        later = slots.get((match.round_number + 1, match.match_number))
        if later is not None:
            team = later.get("team", "")
            entrant = _entrant(team, None)
            if _is_bye(team) or (
                entrant is not None and not _same_entrant(entrant, match.winner)
            ):
                problems.append(
                    DrawProblem(index, match.round_number, match.match_number,
                                "winner_does_not_advance")
                )
                continue
        kept.append(match)
    return kept


def _brackets(text: str) -> Iterator[str]:
    """Tennis bracket bodies in article order, also inside wrapper templates.

    A bracket's own parameters are not searched, so each is parsed once.
    """
    pending = list(reversed(list(_templates(text))))
    while pending:
        body = pending.pop()
        if _BRACKET_NAME.fullmatch(body.split("|", 1)[0]):
            yield body
        else:
            pending.extend(reversed(list(_templates(body))))


def parse_draws(wikitext: str) -> ParsedDraw:
    """Every result in the article's tennis bracket templates.

    Brackets are numbered in article order. Byes, unfilled slots and empty slot
    pairs give no result; anything else that cannot be read is quarantined with
    a reason.
    """
    text = _COMMENT.sub("", wikitext)
    matches: list[DrawMatch] = []
    problems: list[DrawProblem] = []
    byes = 0
    unfilled = 0
    for index, body in enumerate(_brackets(text)):
        found, bye_count, unfilled_count, trouble = _parse_bracket(index, body)
        matches.extend(found)
        byes += bye_count
        unfilled += unfilled_count
        problems.extend(trouble)
    return ParsedDraw(tuple(matches), byes, unfilled, tuple(problems))
