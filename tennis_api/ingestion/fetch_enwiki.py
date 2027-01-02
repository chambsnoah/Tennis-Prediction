"""Fetch articles from the pinned dump into a raw page store (#10).

Usage::

    python -m tennis_api.ingestion.fetch_enwiki --raw-root RAW --index INDEX.bz2 \\
        (--titles FILE | --title-regex REGEX | --season-draws FIRST-LAST | --draw-players) \\
        [--file-size BYTES] [--manifest-dir DIR] [--monitoring-dump enwiki-YYYYMM01]

``INDEX.bz2`` is the dump's multistream index, downloaded beforehand. Before it
is used, its SHA-1 is checked against the pinned dump's published
``sha1sums.txt``, fetched from the pinned dump's directory. ``--season-draws`` reads the
season articles already in ``RAW`` (fetch them first with
``--title-regex '20(0\\d|1\\d|2[0-6]) ATP (World )?Tour'``) and fetches the
singles draws their schedules link. ``--draw-players`` then reads the draws in
``RAW`` and fetches the articles of the players in their results. Redirect pages are kept and their targets
fetched too. ``--manifest-dir`` then writes a raw manifest of every stored page.
The policy record decides the dump and whether retrieval is allowed today; see
``dump_retrieval``. ``--monitoring-dump`` reads a newer monthly dump instead, if
the policy admits it, for the results that monitor a released model
(``source_policy.monitoring_policy``). Each dump needs its own ``RAW``.
"""

from __future__ import annotations

import argparse
import bz2
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET

from tennis_api.ingestion.dump_retrieval import (
    RECORDS_FILE,
    USER_AGENT,
    IndexEntry,
    RangeReader,
    _locked,
    _write_once,
    dump_urls,
    fetch_pages,
    http_range_reader,
    load_records,
    read_index,
    store_pages,
    verify_index,
)
from tennis_api.ingestion.draw_adapter import page_title
from tennis_api.ingestion.enwiki_dataset import _DRAW
from tennis_api.ingestion.manifest import build_manifest, write_manifest
from tennis_api.ingestion.season_calendar import draw_titles
from tennis_api.ingestion.wikitext_draws import parse_draws
from tennis_api.source_policy import MonitoringDumpRefused, load_policy, monitoring_policy

POLICY = Path(__file__).resolve().parents[2] / "docs" / "data" / "historical_source_policy.json"
DUMP_FILE = "dump.txt"
_SEASON_TITLE = re.compile(r"(\d{4}) ATP (?:World )?Tour")
_MAX_REDIRECT_ROUNDS = 3


def _remote_size(url: str) -> int:
    request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
        return int(response.headers["Content-Length"])


def _remote_text(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
        text: str = response.read().decode("utf-8")
        return text


def _stored(root: Path) -> dict[str, dict[str, object]]:
    path = root / RECORDS_FILE
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _season_draws(root: Path, first: int, last: int) -> dict[int, tuple[str, ...]]:
    """Draw titles per season, read from the stored, non-redirect season pages."""
    seasons: dict[int, tuple[str, ...]] = {}
    for relative, record in _stored(root).items():
        match = _SEASON_TITLE.fullmatch(str(record["title"]))
        if match is None or record["redirect"] is not None:
            continue
        season = int(match.group(1))
        if first <= season <= last:
            page = ET.parse(root / relative).getroot()
            text = page.findtext("revision/text") or ""
            seasons[season] = seasons.get(season, ()) + draw_titles(text, season)
    return seasons


def _draw_players(root: Path) -> set[str]:
    """Titles of the players linked from the results of the stored draws."""
    titles: set[str] = set()
    for relative, record in _stored(root).items():
        if record["redirect"] is None and _DRAW.fullmatch(str(record["title"])):
            text = ET.parse(root / relative).getroot().findtext("revision/text") or ""
            titles |= {page_title(entrant.link) for match in parse_draws(text).matches
                       for entrant in (match.winner, match.loser) if entrant.link}
    return titles


def fetch_with_redirects(
    read_range: RangeReader,
    index: list[IndexEntry],
    titles: set[str],
    file_size: int,
    root: Path,
    retrieved_at: datetime,
) -> tuple[str, ...]:
    """Fetch titles and then redirect targets; return the titles not obtained.

    That is titles absent from the index, and redirect targets still unfetched
    when the round limit is reached, so a deep chain is reported, not dropped.
    Every title in a chain is fetched again, also when an earlier run stored
    it, so a retry follows a stored redirect to its target; stored bytes are
    write-once, so a refetch only confirms them.
    """
    unresolved: list[str] = []
    visited: set[str] = set()
    wanted = set(titles)
    for _ in range(_MAX_REDIRECT_ROUNDS + 1):
        if not wanted:
            break
        visited |= wanted
        pages, absent = fetch_pages(read_range, index, wanted, file_size)
        store_pages(pages.values(), root, retrieved_at)
        unresolved.extend(absent)
        wanted = {
            page.redirect for page in pages.values()
            if page.redirect is not None and page.redirect not in visited
        }
    unresolved.extend(wanted)
    return tuple(sorted(set(unresolved)))


def one_dump(raw_root: Path, dump: str, monitoring: bool) -> bool:
    """Whether ``raw_root`` may hold pages of ``dump``, which it then names in ``DUMP_FILE``.

    A manifest calls every stored page the chosen dump's, so a folder keeps to
    one. A folder from before this file existed holds the pinned dump's pages.
    The folder's lock is held, so of two first fetches only one names its dump.
    """
    marker = raw_root / DUMP_FILE
    with _locked(raw_root):
        if marker.exists():
            return marker.read_text(encoding="utf-8").strip() == dump
        if monitoring and (raw_root / RECORDS_FILE).exists():
            return False
        _write_once(marker, (dump + "\n").encode())
        return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--raw-root", type=Path, required=True)
    parser.add_argument("--index", type=Path, required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--titles", type=Path, help="file with one exact title per line")
    group.add_argument("--title-regex", help="full-match regex over index titles")
    group.add_argument("--season-draws", help="season range FIRST-LAST, e.g. 2000-2026")
    group.add_argument("--draw-players", action="store_true",
                       help="the players in the results of the draws in RAW")
    parser.add_argument("--file-size", type=int, help="multistream file size in bytes")
    parser.add_argument("--manifest-dir", type=Path, help="write a raw manifest here")
    parser.add_argument("--monitoring-dump", help="newer monthly dump, for monitoring only")
    args = parser.parse_args(argv)

    now = datetime.now(timezone.utc)
    policy = load_policy(POLICY)
    if args.monitoring_dump is not None:
        try:
            policy = monitoring_policy(policy, args.monitoring_dump, now.date())
        except MonitoringDumpRefused as error:
            print(error, file=sys.stderr)
            return 1
    data_url, index_url = dump_urls(policy, now.date())
    if not one_dump(args.raw_root, policy["source"]["revision"], args.monitoring_dump is not None):
        print(f"{args.raw_root} holds pages of another dump; use a new folder", file=sys.stderr)
        return 1
    directory, index_name = index_url.rsplit("/", 1)
    dump_id = index_name.split("-pages-")[0]
    verify_index(args.index, _remote_text(f"{directory}/{dump_id}-sha1sums.txt"), index_url)
    with bz2.open(args.index, "rt", encoding="utf-8") as handle:
        index = list(read_index(handle))
    if args.titles is not None:
        lines = args.titles.read_text(encoding="utf-8").splitlines()
        titles = {line.strip() for line in lines if line.strip()}
    elif args.title_regex is not None:
        pattern = re.compile(args.title_regex)
        titles = {entry.title for entry in index if pattern.fullmatch(entry.title)}
    elif args.draw_players:
        titles = _draw_players(args.raw_root)
    else:
        first, _, last = args.season_draws.partition("-")
        seasons = _season_draws(args.raw_root, int(first), int(last or first))
        for season in sorted(seasons):
            print(f"season {season}: {len(seasons[season])} draw titles")
        titles = {title for found in seasons.values() for title in found}
    size = args.file_size if args.file_size is not None else _remote_size(data_url)
    missing = fetch_with_redirects(
        http_range_reader(data_url), index, titles, size, args.raw_root, now
    )
    print(f"requested {len(titles)} titles; {len(missing)} unresolved "
          "(not in the index, or redirects past the round limit); "
          f"{len(_stored(args.raw_root))} pages stored")
    for title in missing:
        print(f"unresolved: {title}", file=sys.stderr)
    if args.manifest_dir is not None:
        manifest = build_manifest(args.raw_root, load_records(args.raw_root), policy, now.date())
        args.manifest_dir.mkdir(parents=True, exist_ok=True)
        digest = manifest.digest
        path = args.manifest_dir / f"raw-{digest[:16]}.json"
        write_manifest(manifest, path)
        print(f"manifest {path} ({len(manifest.entries)} files, digest {digest})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
