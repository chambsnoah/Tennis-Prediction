"""Offline tests for building the canonical dataset from a raw manifest (#10).

The season article, draw, players and scores are invented; only the page
layout follows the dump.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

import pytest

from tennis_api.ingestion.enwiki_dataset import DatasetRefused, build
from tennis_api.ingestion.manifest import PageRecord, build_manifest
from tennis_api.source_policy import load_policy

POLICY = load_policy(Path(__file__).resolve().parents[1] / "docs/data/historical_source_policy.json")
RETRIEVED = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
BIO = "{{Infobox tennis biography|name=x}} An invented player."

SEASON = """==Schedule==
{|class=wikitable
|-
|5 Jan||[[2026 Invented Open|Invented Open]]<br />[[Nowhere]]<br />ATP 250<br />Hard (i) – $1 – 4S/2D<br />[[2026 Invented Open – Men's singles|Singles]]
|}
==Results==
"""

DRAW = """==Draw==
{{4TeamBracket-Tennis3
| RD1=Semifinals
| RD2=Final
| RD1-team01='''[[Alpha Invented|A Invented]]'''
| RD1-score01-1='''6'''
| RD1-score01-2='''6'''
| RD1-team02=[[Beta Invented|B Invented]]
| RD1-score02-1=3
| RD1-score02-2=4
| RD1-team03=[[Gamma Invented|G Invented]]
| RD1-score03-1=2
| RD1-score03-2=2
| RD1-team04='''[[Delta Alias|D Invented]]'''
| RD1-score04-1='''6'''
| RD1-score04-2='''6'''
| RD2-team01='''[[Alpha Invented|A Invented]]'''
| RD2-score01-1='''7'''
| RD2-score01-2='''6'''
| RD2-team02=[[Delta Alias|D Invented]]
| RD2-score02-1=5
| RD2-score02-2=4
}}
"""

PAGES = [
    (1, "2026 ATP Tour", SEASON, None),
    (2, "2026 Invented Open – Singles", DRAW, None),
    (3, "2026 Invented Open – Men's singles", "", "2026 Invented Open – Singles"),
    (10, "Alpha Invented", BIO, None),
    (11, "Beta Invented", BIO, None),
    (12, "Gamma Invented", BIO, None),
    (13, "Delta Invented", BIO, None),
    (14, "Delta Alias", "", "Delta Invented"),
]


def _xml(page_id: int, title: str, text: str, redirect: str | None) -> str:
    tag = f"<redirect title={quoteattr(redirect)} />" if redirect else ""
    return (
        f"<page><title>{escape(title)}</title><ns>0</ns><id>{page_id}</id>{tag}"
        f"<revision><id>{page_id * 10}</id><text>{escape(text)}</text></revision></page>\n"
    )


def _raw(tmp_path, pages):
    records = {}
    for page_id, title, text, redirect in pages:
        relative = f"pages/{page_id}-{page_id * 10}.xml"
        path = tmp_path / relative
        path.parent.mkdir(exist_ok=True)
        path.write_text(_xml(page_id, title, text, redirect), encoding="utf-8")
        records[relative] = PageRecord(page_id, page_id * 10, RETRIEVED)
    return tmp_path, build_manifest(tmp_path, records, POLICY, date(2026, 12, 14))


@pytest.fixture
def raw(tmp_path):
    return _raw(tmp_path, PAGES)


def test_a_manifest_builds_one_event_and_its_matches(raw):
    root, manifest = raw
    result = build(manifest, root)
    (event,) = result.dataset.events
    assert (event.event_id, event.start_date, event.surface.value, event.round_count) == (
        "enwiki-draw:2", date(2026, 1, 5), "hard", 2
    )
    assert result.problems == ()
    final = next(m for m in result.dataset.matches if m.round_number == 2)
    assert (final.winner_id, {final.player1_id, final.player2_id}) == (
        "enwiki:10", {"enwiki:10", "enwiki:13"}
    )
    assert result.summary()["matches"] == 3


def test_repeat_builds_give_the_same_dataset_digest(raw):
    root, manifest = raw
    assert build(manifest, root).dataset.digest == build(manifest, root).dataset.digest


def test_changed_bytes_are_refused(raw):
    root, manifest = raw
    path = root / "pages/2-20.xml"
    path.write_text(path.read_text(encoding="utf-8").replace("'''7'''", "'''6'''"))
    with pytest.raises(DatasetRefused):
        build(manifest, root)


FINALS = """{{2TeamBracket-Tennis3
| RD1=Final
| RD1-team01='''[[Alpha Invented|A Invented]]'''
| RD1-score01-1='''7'''
| RD1-score01-2='''6'''
| RD1-team02=[[Delta Alias|D Invented]]
| RD1-score02-1=5
| RD1-score02-2=4
}}
"""


def test_repeats_the_parser_drops_count_in_the_build_total(tmp_path):
    pages = [
        (page_id, title, text + FINALS if page_id == 2 else text, redirect)
        for page_id, title, text, redirect in PAGES
    ]
    root, manifest = _raw(tmp_path, pages)
    result = build(manifest, root)
    assert result.summary()["matches"] == 3
    assert result.summary()["repeats_dropped"] == 1
