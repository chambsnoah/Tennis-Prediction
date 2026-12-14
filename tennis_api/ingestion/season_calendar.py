"""Pick the tour-level singles draw articles from ATP season articles (#10).

Each English Wikipedia season article (``2015 ATP World Tour``, ``2024 ATP
Tour``) has a schedule section, a table with one cell per tournament that
names its category (Grand Slam, Tour Finals, Masters 1000, 500, 250 or team
event) and links that edition's draw articles. Read from ``enwiki-20261201``,
the cells link draws in two forms:

* a plain link, ``[[2015 Qatar ExxonMobil Open – Singles|Singles]]`` or
  ``[[2015 Brisbane International – Men's singles|Singles]]``;
* the ``{{dl2|<edition>|S=1|D=1|...}}`` template (2026), where ``S=1`` links
  ``<edition> – Singles`` and ``MS=1`` links ``<edition> – Men's singles``.

Only the schedule section is read, because records and history sections link
draws of other seasons. Team events link no singles draw article, so they drop
out; Olympic men's singles (``Tennis at the 2020 Summer Olympics – Men's
singles``) is kept, also when the Games fall in the next calendar year.
Qualifying, doubles and women's draws never match. Every title still has to be
found in the dump's index before it is fetched.
"""

from __future__ import annotations

import re

_HEADING = re.compile(r"^==([^=].*?)==\s*$", re.MULTILINE)
_LINK = re.compile(r"\[\[([^\[\]|]+?)(?:\|[^\[\]]*)?\]\]")
_DL2 = re.compile(r"\{\{\s*dl2\s*\|([^{}]*)\}\}", re.IGNORECASE)
_SINGLES = re.compile(r".+ – (?:Singles|Men's singles)", re.IGNORECASE)
_OLYMPIC = re.compile(r"Tennis at the \d{4} Summer Olympics – Men's singles", re.IGNORECASE)
_SPACE = re.compile(r"[\s_]+")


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


def draw_titles(wikitext: str, season: int) -> tuple[str, ...]:
    """Singles draw article titles linked from a season's schedule, in order."""
    section = schedule_section(wikitext)
    found: dict[str, None] = {}
    candidates = [(match.start(), [_title(match.group(1))]) for match in _LINK.finditer(section)]
    candidates += [(match.start(), _dl2_titles(match.group(1))) for match in _DL2.finditer(section)]
    for _, titles in sorted(candidates, key=lambda item: item[0]):
        for title in titles:
            season_draw = title.startswith(f"{season} ") and _SINGLES.fullmatch(title)
            if season_draw or _OLYMPIC.fullmatch(title):
                found.setdefault(title, None)
    return tuple(found)
