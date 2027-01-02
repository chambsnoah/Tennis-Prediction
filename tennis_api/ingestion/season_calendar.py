"""Pick the tour-level singles draw articles from ATP season articles (#10).

Each English Wikipedia season article (``2015 ATP World Tour``, ``2024 ATP
Tour``) has a schedule section, a table with one cell per tournament that
names its category (Grand Slam, Tour Finals, Masters 1000, 500, 250 or team
event) and links that edition's draw articles. Read from ``enwiki-20261201``,
the cells link draws in these forms:

* a plain link, ``[[2015 Qatar ExxonMobil Open – Singles|Singles]]`` or
  ``[[2015 Brisbane International – Men's singles|Singles]]``;
* the ``{{dl2|<edition>|S=1|D=1|...}}`` template (2026), where ``S=1`` links
  ``<edition> – Singles`` and ``MS=1`` links ``<edition> – Men's singles``;
* the ``{{dlt|<edition>}}`` template (2027, read on 2027-01-02), which links
  whichever of those two titles exists. The text does not say which, so both
  are returned, and the one without an article is not found in the index.

Only the schedule section is read, because records and history sections link
draws of other seasons. Team events link no singles draw article, so they drop
out; Olympic men's singles (``Tennis at the 2020 Summer Olympics – Men's
singles``) is kept, also when the Games fall in the next calendar year.
Qualifying, doubles and women's draws never match. Every title still has to be
found in the dump's index before it is fetched.

``schedule_entries`` reads the same cells for event metadata, under the rule
the project owner set on 2026-12-14: the event starts on the Monday of the
week the row lists (the week cell spans the rows below it; ``5 Jan``, ``Jan 3``,
``31 Dec 2001`` or two weeks split by ``<br />`` or a new line), and its category and
surface lines and ``32S/16D`` draw size come from the tournament cell. A
December week listed before any other week belongs to the previous year.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import re

_HEADING = re.compile(r"^==([^=].*?)==\s*$", re.MULTILINE)
_LINK = re.compile(r"\[\[([^\[\]|]+?)(?:\|[^\[\]]*)?\]\]")
_DL2 = re.compile(r"\{\{\s*dl2\s*\|([^{}]*)\}\}", re.IGNORECASE)
_DLT = re.compile(r"\{\{\s*(?:dlt|draw[ _]links[ _]tour)\s*\|([^{}]*)\}\}", re.IGNORECASE)
_SINGLES = re.compile(r".+ – (?:Singles|Men's singles)", re.IGNORECASE)
_OLYMPIC = re.compile(r"Tennis at the \d{4} Summer Olympics – Men's singles", re.IGNORECASE)
_SPACE = re.compile(r"[\s_]+")
_BREAK = re.compile(r"<br\s*/?>", re.IGNORECASE)
_MONTHS = {
    name: number
    for number, names in enumerate(
        (("jan", "january"), ("feb", "february"), ("mar", "march"), ("apr", "april"),
         ("may",), ("jun", "june"), ("jul", "july"), ("aug", "august"),
         ("sep", "sept", "september"), ("oct", "october"), ("nov", "november"),
         ("dec", "december")),
        start=1,
    )
    for name in names
}
_DAY_MONTH = re.compile(r"(\d{1,2})\s+([A-Za-z]+)\.?(?:\s+(\d{4}))?")
_MONTH_DAY = re.compile(r"([A-Za-z]+)\.?\s+(\d{1,2})(?:,?\s+(\d{4}))?")
_SURFACE = re.compile(r"(hard|clay|grass|carpet)\b(.*)", re.IGNORECASE)
_DRAW_SIZE = re.compile(r"\b(\d+)S\b")
_TEMPLATE = re.compile(r"\{\{[^{}]*\}\}")
_NOWRAP = re.compile(r"\{\{\s*nowrap\s*\|([^{}|]*)\}\}", re.IGNORECASE)
_LABELLED = re.compile(r"\[\[(?:[^\[\]|]*\|)?([^\[\]]*)\]\]")
_TAG = re.compile(r"<[^>]*>")


@dataclass(frozen=True)
class ScheduleEntry:
    """One singles draw's row in a season schedule, as written."""

    draw_title: str
    week_starts: tuple[date, ...]
    category: str | None
    surface: str | None
    indoor: bool
    draw_size: int | None


def schedule_section(wikitext: str) -> str:
    """The first level-2 section titled Schedule or Calendar, or ``""``."""
    headings = list(_HEADING.finditer(wikitext))
    for number, heading in enumerate(headings):
        name = heading.group(1).strip().lower()
        if "schedule" in name or "calendar" in name:
            end = headings[number + 1].start() if number + 1 < len(headings) else len(wikitext)
            return wikitext[heading.start():end]
    return ""


def _title(target: str) -> str:
    text = _SPACE.sub(" ", target).strip()
    return text[:1].upper() + text[1:]


def _dl2_titles(params: str) -> list[str]:
    parts = [part.strip() for part in params.split("|")]
    if not parts or not parts[0] or "=" in parts[0]:
        return []
    named = dict(part.split("=", 1) for part in parts[1:] if "=" in part)
    named = {key.strip(): value.strip() for key, value in named.items()}
    edition = _title(parts[0])
    titles = []
    if named.get("S") == "1":
        titles.append(f"{edition} – Singles")
    if named.get("MS") == "1":
        titles.append(f"{edition} – Men's singles")
    return titles


def _dlt_titles(params: str) -> list[str]:
    edition = params.split("|")[0]
    if not edition.strip() or "=" in edition:
        return []
    return [f"{_title(edition)} – {name}" for name in ("Singles", "Men's singles")]


def _template_titles(text: str) -> list[tuple[int, list[str]]]:
    """Each draw link template's place in ``text`` and the titles it may link."""
    found = [(match.start(), _dl2_titles(match.group(1))) for match in _DL2.finditer(text)]
    return found + [(match.start(), _dlt_titles(match.group(1))) for match in _DLT.finditer(text)]


def draw_titles(wikitext: str, season: int) -> tuple[str, ...]:
    """Singles draw article titles linked from a season's schedule, in order."""
    section = schedule_section(wikitext)
    found: dict[str, None] = {}
    candidates = [(match.start(), [_title(match.group(1))]) for match in _LINK.finditer(section)]
    candidates += _template_titles(section)
    for _, titles in sorted(candidates, key=lambda item: item[0]):
        for title in titles:
            season_draw = title.startswith(f"{season} ") and _SINGLES.fullmatch(title)
            if season_draw or _OLYMPIC.fullmatch(title):
                found.setdefault(title, None)
    return tuple(found)


def _top_split(text: str, separator: str) -> list[str]:
    """Split outside ``[[...]]`` and ``{{...}}``."""
    parts: list[str] = []
    depth = start = position = 0
    while position < len(text):
        pair = text[position:position + 2]
        if pair in ("[[", "{{"):
            depth += 1
            position += 2
        elif pair in ("]]", "}}"):
            depth = max(depth - 1, 0)
            position += 2
        elif depth == 0 and text.startswith(separator, position):
            parts.append(text[start:position])
            position += len(separator)
            start = position
        else:
            position += 1
    parts.append(text[start:])
    return parts


def _cell_content(cell: str) -> str:
    """Drop a cell's ``style=...|`` attribute prefix."""
    pieces = _top_split(cell, "|")
    if len(pieces) > 1 and "=" in pieces[0] or len(pieces) > 1 and "rowspan" in pieces[0]:
        return "|".join(pieces[1:])
    return cell


def _plain(text: str) -> str:
    text = _NOWRAP.sub(r"\1", text)
    text = _LABELLED.sub(r"\1", text)
    text = _TEMPLATE.sub(" ", text)
    return _SPACE.sub(" ", _TAG.sub(" ", text)).strip()


def _week(text: str) -> tuple[int, int, int | None] | None:
    for pattern, day_group, month_group in ((_DAY_MONTH, 1, 2), (_MONTH_DAY, 2, 1)):
        found = pattern.fullmatch(text)
        if found and found.group(month_group).lower() in _MONTHS:
            year = int(found.group(3)) if found.group(3) else None
            return _MONTHS[found.group(month_group).lower()], int(found.group(day_group)), year
    return None


def _weeks(cell: str) -> list[tuple[int, int, int | None]] | None:
    weeks: list[tuple[int, int, int | None]] = []
    for part in _BREAK.split(_NOWRAP.sub(r"\1", cell)):
        whole = _week(_plain(part))
        # Two weeks may also stand on two lines (2027).
        for week in [whole] if whole else [_week(line) for line in map(_plain, part.split("\n"))
                                           if line]:
            if week is None:
                return None
            weeks.append(week)
    return weeks or None


def _rows(section: str) -> list[list[str]]:
    rows: list[list[str]] = []
    for block in re.split(r"\n\|-[^\n]*", section):
        cells: list[str] = []
        for line in block.split("\n"):
            if line.startswith("!"):
                cells = []
                break
            if line.startswith("|") and not line.startswith(("|}", "|-", "|+")):
                cells += [_cell_content(cell) for cell in _top_split(line[1:], "||")]
            elif cells and line.strip():
                cells[-1] += "\n" + line
        if cells:
            rows.append(cells)
    return rows


def _surface(line: str) -> tuple[str, bool] | None:
    """``Hard (i) – $1,000,000 – 32S/16D`` or ``$380,000 – hard``."""
    for part in re.split(r"\s+[–−-]\s+|\s+[–−-]$", line):
        found = _SURFACE.fullmatch(part.strip())
        rest = found.group(2) if found is not None else ""
        if found is not None and re.fullmatch(r"(\s*\([a-z ]+\))*(\s+\d+S\S*)?\s*", rest, re.I):
            return found.group(1).lower(), "(i)" in rest.lower()
    return None


def _entry(title: str, cell: str, starts: tuple[date, ...]) -> ScheduleEntry:
    lines = [_plain(line) for line in _BREAK.split(cell)]
    category = surface = None
    indoor = False
    size = None
    for number, line in enumerate(lines):
        found = _surface(line)
        if found is None:
            continue
        surface, indoor = found
        sized = _DRAW_SIZE.search(line)
        following = lines[number + 1] if number + 1 < len(lines) else ""
        if sized is None and re.fullmatch(r"[\dSQDX/ ]+", following):
            sized = _DRAW_SIZE.search(following)
        size = int(sized.group(1)) if sized else None
        if number >= 1 and lines[number - 1] and _surface(lines[number - 1]) is None:
            category = lines[number - 1]
        break
    return ScheduleEntry(title, starts, category, surface, indoor, size)


def _unreadable_week(cell: str) -> bool:
    """A first cell that is a week the parser cannot read (``TBD``), not a
    tournament or results cell carried down by an earlier ``rowspan``: those
    always link something (``[[...]]``, ``{{dl2|...}}`` or ``{{dlt|...}}``), while
    a week cell is short plain text."""
    text = _plain(cell)
    return bool(text) and "[[" not in cell and not _template_titles(cell) and len(text) <= 30


def schedule_entries(wikitext: str, season: int) -> tuple[ScheduleEntry, ...]:
    """Each singles draw in ``draw_titles`` with the row's week, category,
    surface and draw size; a draw whose week cannot be read has no weeks."""
    wanted = set(draw_titles(wikitext, season))
    entries: dict[str, ScheduleEntry] = {}
    current: tuple[date, ...] = ()
    other_month_seen = False
    for row in _rows(schedule_section(wikitext)):
        weeks = _weeks(row[0])
        if weeks is None and _unreadable_week(row[0]):
            current = ()
        if weeks is not None:
            starts = []
            for month, day, year in weeks:
                if year is None:
                    year = season - 1 if month == 12 and not other_month_seen else season
                other_month_seen = other_month_seen or month != 12
                try:
                    starts.append(date(year, month, day))
                except ValueError:
                    starts = []
                    break
            current = tuple(starts)
        for cell in row:
            titles = [_title(found.group(1)) for found in _LINK.finditer(cell)]
            titles += [t for _, linked in _template_titles(cell) for t in linked]
            for title in titles:
                if title in wanted and title not in entries:
                    entries[title] = _entry(title, cell, current)
    return tuple(entries[title] for title in draw_titles(wikitext, season) if title in entries)
