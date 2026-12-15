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
bold entrant; a superscript is a player's tiebreak points in that set, written
for the set loser only or for both players; ``w/o`` marks a walkover; ``r`` or
``ret`` after a set marks a retirement; ``Bye`` is a bye, which is not a match
(policy ``result_semantics.bye``).

The module was first written from that general convention, then checked
against the draw articles of the pinned ``enwiki-20261201`` dump, which use a
few more forms: tiebreak points on both players, markers wrapped in
``<small>`` or ``{{small|...}}``, ``1/r`` and ``6<sup>4r</sup>`` for
retirements, and ``d`` for a disqualification (quarantined as
``disqualification``: the policy defines no result for it). Brackets under a
qualifying heading are skipped, because qualifying draws are excluded (policy
``included_events``), and the "Finals" bracket that repeats a section's last
rounds is counted once. The tests still use invented wikitext only. Anything
the parser does not recognise is quarantined with a reason
(``unparseable_score`` and others) rather than guessed, so an unexpected layout
lowers coverage instead of inventing results.

The output is draw-level: display names, link targets and raw seed text, not
canonical player ids or ``Match`` records. Mapping entrants to reviewed player
identities and draws to events is separate work.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum
import re
from typing import Iterator

_BRACKET_NAME = re.compile(r"\s*\d+TeamBracket(?:-[-\w]*)?\s*", re.IGNORECASE)
_PARAM = re.compile(r"RD(\d+)-(seed|team|score)(\d+)(?:-(\d+))?", re.IGNORECASE)
_ROUND_NAME = re.compile(r"RD(\d+)", re.IGNORECASE)
_THIRD = re.compile(r"3rd-(seed|team|score)(\d+)(?:-(\d+))?", re.IGNORECASE)
_THIRD_NAME = re.compile(r"3rd", re.IGNORECASE)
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
_DISQUALIFIED = re.compile(
    r"(?:(\d{1,2})(?:<sup>\s*\d{1,2}\s*</sup>)?)?\s*(?:<sup>)?\s*(?:d|def|dq)\.?\s*(?:</sup>)?",
    re.IGNORECASE,
)
_SUP = re.compile(r"<\s*(/?)\s*sup\s*>", re.IGNORECASE)
_SIZE_TAG = re.compile(r"</?\s*(?:small|big|span)\b[^>]*>", re.IGNORECASE)
_SUP_RETIRED = re.compile(r"<sup>\s*(\d{1,2})\s*((?:r|ret)\.?)\s*</sup>", re.IGNORECASE)
_SLASH_RETIRED = re.compile(r"(\d)\s*/\s*(?=(?:r|ret)\b)", re.IGNORECASE)
_HEADING = re.compile(r"^(=+)\s*(.*?)\s*\1\s*$", re.MULTILINE)
_QUALIFYING = re.compile(r"qualif", re.IGNORECASE)
_TIEBREAK_TARGETS = (7, 10)
"""Points a tiebreak is played to: 7, or 10 for a deciding-set tiebreak."""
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
    repeats: int = 0
    """Results shown again in a later bracket, such as a "Finals" bracket."""
    qualifying_brackets: int = 0
    """Brackets under a qualifying heading, skipped as excluded draws. They
    keep their place in the bracket numbering, so ``bracket`` stays the
    template's position in the article."""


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


def _kept(parts: list[str]) -> str:
    """What a template leaves in a cell: a formatting wrapper its text, a flag
    template its linked athlete (``{{flagIOCathlete|[[Name]]|ARG|...}}``),
    anything else nothing."""
    name = parts[0].strip().casefold()
    if name in _WRAPPERS and len(parts) > 1:
        return parts[1]
    if name.startswith("flag") and name.endswith(("athlete", "medalist")):
        for part in parts[1:]:
            if "[[" in part and "=" not in part.split("[[", 1)[0]:
                return part
    return " "


def _unwrap(value: str) -> str:
    """Keep the text of formatting wrappers such as ``{{nowrap|...}}`` and the
    linked athlete of a flag template; drop every other template (flag icons
    and the like). One nesting level per pass, so depth is bounded by the
    input, not the call stack."""
    while True:
        bodies = list(_templates(value))
        if not bodies:
            return value
        for body in bodies:
            value = value.replace("{{" + body + "}}", _kept(_split_params(body)), 1)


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


def _foreign_templates(value: str) -> list[str]:
    """Templates in a score cell other than formatting wrappers, at any depth.

    A score inside one (``{{Unknown score|6}}``) cannot be read, and dropping
    it would shorten the score instead of quarantining it."""
    found: list[str] = []
    pending = list(_templates(value))
    while pending:
        parts = _split_params(pending.pop())
        if parts[0].strip().casefold() not in _WRAPPERS:
            found.append("{{" + "|".join(parts) + "}}")
        else:
            pending.extend(body for part in parts[1:] for body in _templates(part))
    return found


def _present(value: str) -> bool:
    """Whether a cell holds anything beyond whitespace, ``&nbsp;``, markup and
    formatting wrappers around those. Any other template counts as content, so
    an unreadable entrant inside one still reaches quarantine."""
    return bool(_foreign_templates(value) or _clean(_TAG.sub(" ", _unwrap(value))))


def _score_text(value: str) -> str:
    """A score cell reduced to digits, ``<sup>`` and markers.

    Size wrappers (``<small>``, ``{{small|...}}``) keep their text, a link keeps
    its label, other templates go, ``<SUP>`` is lower-cased, and the
    retirement forms ``1/r`` and ``6<sup>4r</sup>`` become ``1 r`` and
    ``6<sup>4</sup> r``.
    """
    unsupported = _foreign_templates(value)
    if unsupported:
        raise _Unparseable(unsupported[0])
    text = _LINK.sub(
        lambda link: link.group(2) if link.group(2) is not None else link.group(1),
        _unwrap(value),
    )
    text = _SUP.sub(lambda tag: f"<{tag.group(1)}sup>", _SIZE_TAG.sub(" ", text))
    text = _SUP_RETIRED.sub(r"<sup>\1</sup> \2", text)
    return _clean(_SLASH_RETIRED.sub(r"\1 ", text))


def _cell(value: str) -> _Cell:
    text = _score_text(value)
    if not text:
        return _Cell(None, None, False, False)
    if _WALKOVER.fullmatch(_clean(_TAG.sub(" ", text))):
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
    if _DISQUALIFIED.fullmatch(text):
        raise _Unparseable(text, "disqualification")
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
        won, lost = winner_cell.games, loser_cell.games
        tiebreak: int | None
        if winner_cell.tiebreak is not None and loser_cell.tiebreak is not None:
            tiebreak = _both_tiebreaks(won, lost, winner_cell.tiebreak, loser_cell.tiebreak)
        else:
            # A single superscript belongs to the side that lost the set.
            if (winner_cell.tiebreak is not None and won >= lost) or (
                loser_cell.tiebreak is not None and lost >= won
            ):
                raise _Unparseable("tiebreak_on_set_winner")
            tiebreak = (
                winner_cell.tiebreak if winner_cell.tiebreak is not None else loser_cell.tiebreak
            )
        sets.append(SetScore(won, lost, tiebreak))
    if not sets and not retired:
        raise _Unparseable("no_score")
    return (DrawStatus.RETIRED if retired else DrawStatus.COMPLETED), tuple(sets)


def _both_tiebreaks(won: int, lost: int, winner_points: int, loser_points: int) -> int:
    """The set loser's points when both players' tiebreak points are shown.

    The set must be one game apart, and the set winner's points must be what a
    tiebreak to 7 or to 10 ends on: the target, or two clear past it.
    Otherwise the score contradicts itself and is quarantined.
    """
    set_winner, set_loser = (
        (winner_points, loser_points) if won > lost else (loser_points, winner_points)
    )
    if abs(won - lost) != 1 or not any(
        set_winner == max(target, set_loser + 2) for target in _TIEBREAK_TARGETS
    ):
        raise _Unparseable("tiebreak_points", "tiebreak_points_inconsistent")
    return set_loser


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
) -> tuple[dict[int, str], dict[tuple[int, int], dict[str, str]], bool, str | None]:
    """Round names, per (round, slot) the seed, team and score cells, whether
    any round, slot or set number is too long to read, and the name of a
    third-place match.

    A third-place match (``3rd-team1``, ``3rd-score2-1``, named by ``3rd``) is
    placed in the final round as match 2, slots 3 and 4: it is played at the
    final's stage and nobody advances from it.
    """
    rounds: dict[int, str] = {}
    slots: dict[tuple[int, int], dict[str, str]] = {}
    third: dict[int, dict[str, str]] = {}
    third_name: str | None = None
    unreadable = False
    for part in _split_params(body)[1:]:
        key, separator, value = part.partition("=")
        if not separator:
            continue
        key = key.strip()
        param = _PARAM.fullmatch(key) or _ROUND_NAME.fullmatch(key) or _THIRD.fullmatch(key)
        if param and any(len(group) > _MAX_DIGITS for group in param.groups() if group and group.isdigit()):
            unreadable = True
            continue
        param = _PARAM.fullmatch(key)
        third_param = _THIRD.fullmatch(key)
        if param or third_param:
            if param:
                round_number, kind, slot, set_number = param.groups()
                cell = slots.setdefault((int(round_number), int(slot)), {})
            else:
                assert third_param is not None
                kind, slot, set_number = third_param.groups()
                cell = third.setdefault(int(slot), {})
            name = kind.lower() if set_number is None else f"score-{int(set_number)}"
            cell[name] = value.strip()
            continue
        round_name = _ROUND_NAME.fullmatch(key)
        if round_name:
            rounds[int(round_name.group(1))] = _clean(_TAG.sub(" ", value))
        elif _THIRD_NAME.fullmatch(key):
            third_name = _clean(_TAG.sub(" ", value)) or None
    if set(third) - {1, 2}:
        return rounds, slots, True, None
    third = {
        slot: cell
        for slot, cell in third.items()
        if any(_present(value) for value in cell.values())
    }
    if third:
        if not slots:
            return rounds, slots, True, None
        final_round = max(round_number for round_number, _ in slots)
        if any(slot > 2 for round_number, slot in slots if round_number == final_round):
            return rounds, slots, True, None
        for slot, cell in third.items():
            slots[(final_round, slot + 2)] = cell
        third_name = third_name or "Third place"
    return rounds, slots, unreadable, third_name if third else None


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
    rounds, slots, unreadable_parameter, third_name = _bracket_params(body)
    final_round = max((round_number for round_number, _ in slots), default=0)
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
                round_name=(
                    third_name
                    if third_name is not None and (round_number, match_number) == (final_round, 2)
                    else rounds.get(round_number)
                ),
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


def _template_spans(text: str, base: int = 0) -> Iterator[tuple[int, str]]:
    """Each outermost ``{{...}}`` body with the offset where it starts."""
    depth = 0
    start = 0
    index = 0
    while index < len(text) - 1:
        pair = text[index:index + 2]
        if pair == "{{":
            if depth == 0:
                start = index
            depth += 1
            index += 2
        elif pair == "}}" and depth:
            depth -= 1
            if depth == 0:
                yield base + start, text[start + 2:index]
            index += 2
        else:
            index += 1


def _brackets(text: str) -> Iterator[tuple[int, str]]:
    """Bracket bodies and their offsets in article order, also inside wrapper
    templates. A bracket's own parameters are not searched, so each is parsed
    once."""
    pending = list(reversed(list(_template_spans(text))))
    while pending:
        offset, body = pending.pop()
        if _BRACKET_NAME.fullmatch(body.split("|", 1)[0]):
            yield offset, body
        else:
            pending.extend(reversed(list(_template_spans(body, offset + 2))))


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
    qualifying = 0
    index = 0
    qualifying_from = _qualifying_ranges(text)
    for offset, body in _brackets(text):
        position = index
        index += 1
        if any(start <= offset < end for start, end in qualifying_from):
            qualifying += 1
            continue
        found, bye_count, unfilled_count, trouble = _parse_bracket(position, body)
        matches.extend(found)
        byes += bye_count
        unfilled += unfilled_count
        problems.extend(trouble)
    kept, repeats = _drop_repeats(matches, problems)
    return ParsedDraw(tuple(kept), byes, unfilled, tuple(problems), repeats, qualifying)


def _qualifying_ranges(text: str) -> list[tuple[int, int]]:
    """Spans of text that sit under a qualifying heading at any level.

    Brackets are found in the whole text first and only then placed by
    offset, so a wrapper template that spans a heading is not cut in two."""
    ranges: list[tuple[int, int]] = []
    path: list[tuple[int, str]] = []
    start = 0
    for heading in _HEADING.finditer(text):
        if any(_QUALIFYING.search(name) for _, name in path):
            ranges.append((start, heading.start()))
        level = len(heading.group(1))
        path = [entry for entry in path if entry[0] < level] + [(level, heading.group(2))]
        start = heading.start()
    if any(_QUALIFYING.search(name) for _, name in path):
        ranges.append((start, len(text)))
    return ranges


def _tokens(entrant: DrawEntrant) -> set[str]:
    """Strings two showings of this entrant must share at least one of."""
    found = {"name:" + entrant.name.strip().casefold()}
    if entrant.link is not None:
        found.add("link:" + entrant.link.strip().casefold())
    return found


def _same_pair(first: DrawMatch, second: DrawMatch) -> bool:
    return (
        _same_showing(first.winner, second.winner) and _same_showing(first.loser, second.loser)
    ) or (
        _same_showing(first.winner, second.loser) and _same_showing(first.loser, second.winner)
    )


def _target(link: str) -> str:
    """A link target as MediaWiki titles it: case-sensitive past the first
    letter, with underscores as spaces and no fragment."""
    text = re.sub(r"[\s_]+", " ", link.split("#", 1)[0]).strip()
    return text[:1].upper() + text[1:]


def _same_showing(first: DrawEntrant, second: DrawEntrant) -> bool:
    """Like ``_same_entrant``, but links must name one exact article.

    Titles are case-sensitive past the first letter, so ``[[Alpha invented]]``
    may be another player than ``[[Alpha Invented]]`` or a redirect to them.
    Only the adapter, which resolves links to page ids, can tell, so repeat
    grouping keeps such showings apart."""
    if first.link is not None and second.link is not None:
        return _target(first.link) == _target(second.link)
    return _same_entrant(first, second)


def _linked(entrant: DrawEntrant, showings: list[DrawEntrant]) -> DrawEntrant:
    """``entrant``, or the linked showing if ``entrant`` is plain text."""
    if entrant.link:
        return entrant
    return next((showing for showing in showings if showing.link), entrant)


def _drop_repeats(
    matches: list[DrawMatch], problems: list[DrawProblem]
) -> tuple[list[DrawMatch], int]:
    """Keep the first showing of each result, with any link another showing
    adds, so the kept entrants do not depend on which bracket comes first.

    In a knockout draw two players meet at most once, so the same pair in two
    brackets is one match shown twice (a "Finals" bracket repeats the
    sections' last rounds). Identical showings count as repeats; showings that
    disagree on the winner, status or score are all quarantined.
    """
    by_token: dict[str, list[int]] = {}
    for number, match in enumerate(matches):
        for token in _tokens(match.winner):
            by_token.setdefault(token, []).append(number)
    claimed: set[int] = set()
    kept: list[DrawMatch] = []
    repeats = 0
    for number, match in enumerate(matches):
        if number in claimed:
            continue
        candidates = sorted({
            other
            for entrant in (match.winner, match.loser)
            for token in _tokens(entrant)
            for other in by_token.get(token, ())
            if other > number and other not in claimed
        })
        # A showing joins only if it is the same pair as every showing already
        # grouped: name matching is not transitive, so a plain-text showing must
        # not join two different linked players into one result.
        group = [match]
        for other in candidates:
            if all(_same_pair(member, matches[other]) for member in group):
                group.append(matches[other])
                claimed.add(other)
        if len(group) == 1:
            kept.append(match)
            continue
        # Pairwise, like the grouping: a plain-name showing matches two
        # different linked winners by name, but they still disagree.
        same = all(
            _same_showing(first.winner, second.winner)
            and first.status is second.status
            and first.sets == second.sets
            for first in group
            for second in group
        )
        if same:
            # A plain-name showing takes the one link its repeats carry.
            kept.append(replace(
                match,
                winner=_linked(match.winner, [m.winner for m in group]),
                loser=_linked(match.loser, [m.loser for m in group]),
            ))
            repeats += len(group) - 1
        else:
            problems.extend(
                DrawProblem(other.bracket, other.round_number, other.match_number,
                            "repeated_result_disagrees")
                for other in group
            )
    return kept, repeats
