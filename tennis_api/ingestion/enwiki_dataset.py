"""Build the canonical enwiki dataset from a verified raw manifest (#10).

``python -m tennis_api.ingestion.enwiki_dataset --raw-root R --manifest M``
verifies the manifest against the bytes under ``R``, reads only the pages it
lists (season articles, draws, player articles and redirects), adapts every
singles draw with ``draw_adapter`` and prints the dataset digest and the
quarantine by reason. ``--out`` writes the dataset and the quarantine as JSON;
keep it beside the raw cache, since publication stays withheld.

The same manifest gives the same digest: nothing here reads the clock, the
network or files outside the manifest.
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import sys
import xml.etree.ElementTree as ET
from typing import Any

from tennis_api.evaluation.data import DatasetOrigin, EvaluationDataset
from tennis_api.ingestion.draw_adapter import (
    AdapterProblem,
    DumpPage,
    adapt_draw,
    page_title,
    resolve,
)
from tennis_api.ingestion.manifest import RawManifest, read_manifest, verify_manifest
from tennis_api.ingestion.season_calendar import ScheduleEntry, schedule_entries
from tennis_api.ingestion.wikitext_draws import parse_draws
from tennis_api.models.canonical import Event, Match

_SEASON = re.compile(r"(\d{4}) ATP (?:World )?Tour")
_DRAW = re.compile(r".+ – (?:Singles|Men's singles)", re.IGNORECASE)
_BIOGRAPHY = re.compile(r"\{\{\s*Infobox[ _]tennis[ _]biography", re.IGNORECASE)


class DatasetRefused(RuntimeError):
    """The raw bytes do not match the manifest, or the manifest is not pinned."""


@dataclass(frozen=True)
class EnwikiBuild:
    dataset: EvaluationDataset
    problems: tuple[AdapterProblem, ...]
    manifest_digest: str
    repeats: int = 0

    def summary(self) -> dict[str, Any]:
        return {
            "manifest_digest": self.manifest_digest,
            "dataset_digest": self.dataset.digest,
            "events": len(self.dataset.events),
            "matches": len(self.dataset.matches),
            "quarantined": len(self.problems),
            "repeats_dropped": self.repeats,
            "reasons": dict(
                Counter(p.reason.split(":")[0] for p in self.problems).most_common()
            ),
        }


def _read_page(path: Path, retrieved_at: Any) -> tuple[DumpPage, str]:
    root = ET.parse(path).getroot()
    redirect = root.find("redirect")
    text = root.findtext("revision/text") or ""
    page = DumpPage(
        page_id=int(root.findtext("id") or 0),
        oldid=int(root.findtext("revision/id") or 0),
        title=root.findtext("title") or "",
        namespace=int(root.findtext("ns") or 0),
        redirect=None if redirect is None else redirect.get("title"),
        retrieved_at=retrieved_at,
        tennis_biography=bool(_BIOGRAPHY.search(text)),
    )
    return page, text


def load_pages(manifest: RawManifest, root: Path) -> tuple[dict[str, DumpPage], dict[str, str]]:
    """Pages by title and the wikitext of season and draw pages."""
    pages: dict[str, DumpPage] = {}
    texts: dict[str, str] = {}
    for entry in manifest.entries:
        page, text = _read_page(root / entry.relative_path, entry.retrieved_at)
        pages[page_title(page.title)] = page
        if page.redirect is None and (_SEASON.fullmatch(page.title) or _DRAW.fullmatch(page.title)):
            texts[page.title] = text
    return pages, texts


def build(manifest: RawManifest, root: Path) -> EnwikiBuild:
    """Adapt every stored singles draw the manifest lists."""
    problems = verify_manifest(manifest, root)
    if problems:
        raise DatasetRefused("raw bytes differ from the manifest: " + "; ".join(problems[:5]))
    pages, texts = load_pages(manifest, root)
    entries: dict[str, ScheduleEntry] = {}
    for title in sorted(texts):
        season = _SEASON.fullmatch(title)
        if season is None:
            continue
        for entry in schedule_entries(texts[title], int(season.group(1))):
            target = resolve(entry.draw_title, pages)
            if target is not None:
                entries.setdefault(target.title, entry)
    source = (manifest.source_id, manifest.source_revision)
    events: list[Event] = []
    matches: list[Match] = []
    quarantined: list[AdapterProblem] = []
    repeats = 0
    for title in sorted(texts):
        if not _DRAW.fullmatch(title):
            continue
        parsed = parse_draws(texts[title])
        adapted = adapt_draw(
            title, pages[page_title(title)], parsed, entries.get(title), pages, source
        )
        if adapted.event is not None:
            events.append(adapted.event)
        matches.extend(adapted.matches)
        quarantined.extend(adapted.problems)
        # Repeats the parser dropped, then those only resolved ids reveal.
        repeats += parsed.repeats + adapted.repeats
    dataset = EvaluationDataset(
        origin=DatasetOrigin.SOURCE,
        source_id=manifest.source_id,
        source_version=manifest.source_revision,
        events=tuple(events),
        matches=tuple(matches),
    )
    return EnwikiBuild(dataset, tuple(quarantined), manifest.digest, repeats)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--raw-root", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path, help="write dataset.json and quarantine.json here")
    args = parser.parse_args(argv)
    try:
        result = build(read_manifest(args.manifest), args.raw_root)
    except DatasetRefused as error:
        print(error, file=sys.stderr)
        return 1
    print(json.dumps(result.summary(), indent=1, sort_keys=True))
    if args.out is not None:
        args.out.mkdir(parents=True, exist_ok=True)
        (args.out / "dataset.json").write_text(
            json.dumps(result.dataset.to_dict(), sort_keys=True) + "\n", encoding="utf-8"
        )
        (args.out / "quarantine.json").write_text(
            json.dumps([asdict(p) for p in result.problems], indent=1, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
