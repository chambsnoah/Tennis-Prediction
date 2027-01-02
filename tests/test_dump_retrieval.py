"""Offline tests for reading selected pages from a multistream dump (#10).

Every page, title and byte below is invented; a synthetic multistream file is
built in memory and read through a fake range reader. Nothing is fetched.
"""

from __future__ import annotations

import bz2
import copy
from concurrent.futures import ThreadPoolExecutor
import hashlib
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from tennis_api.ingestion.dump_retrieval import (
    IndexEntry,
    RetrievalError,
    dump_urls,
    fetch_pages,
    load_records,
    read_index,
    split_pages,
    store_pages,
    stream_ranges,
    verify_index,
)
from tennis_api.ingestion import dump_retrieval, fetch_enwiki
from tennis_api.ingestion.fetch_enwiki import fetch_with_redirects
from tennis_api.ingestion.manifest import ManifestBlocked
from tennis_api.source_policy import load_policy, monitoring_policy

POLICY_PATH = Path(__file__).resolve().parents[1] / "docs/data/historical_source_policy.json"
GRANTED_ON = date(2026, 12, 14)
RETRIEVED = datetime(2026, 12, 14, 12, 0, 0, tzinfo=timezone.utc)


def _page(page_id: int, title: str, text: str = "", redirect: str | None = None) -> bytes:
    tag = f'<redirect title="{redirect}" />' if redirect else ""
    return (
        f"  <page>\n    <title>{title}</title>\n    <ns>0</ns>\n    <id>{page_id}</id>\n"
        f"    {tag}<revision>\n      <id>{page_id * 10}</id>\n"
        f'      <text bytes="{len(text)}">{text}</text>\n    </revision>\n  </page>\n'
    ).encode()


def _multistream(streams: list[list[bytes]]) -> tuple[bytes, list[IndexEntry]]:
    """A synthetic multistream file and its index, one bz2 stream per list."""
    data = b""
    index = []
    for pages in streams:
        offset = len(data)
        for raw in pages:
            element = raw.decode()
            page_id = int(element.split("<id>")[1].split("</id>")[0])
            title = element.split("<title>")[1].split("</title>")[0]
            index.append(IndexEntry(offset, page_id, title))
        data += bz2.compress(b"".join(pages))
    return data, index


@pytest.fixture
def dump() -> tuple[bytes, list[IndexEntry]]:
    return _multistream([
        [_page(1, "Synthetic Season"), _page(2, "Unrelated A")],
        [_page(3, "Synthetic Open – Singles", "draw text"), _page(4, "Unrelated B")],
        [_page(5, "Old Name – Singles", redirect="Synthetic Cup – Singles"),
         _page(6, "Synthetic Cup – Singles", "cup draw")],
    ])


class Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.calls: list[tuple[int, int]] = []

    def __call__(self, start: int, end: int) -> bytes:
        self.calls.append((start, end))
        return self.data[start:end]


def test_index_lines_parse_and_titles_may_hold_colons():
    lines = ["10:2:Plain\n", "10:3:Tennis: A – Singles\n", "\n"]
    assert list(read_index(lines)) == [
        IndexEntry(10, 2, "Plain"), IndexEntry(10, 3, "Tennis: A – Singles"),
    ]
    escaped = ["10:4:2015 Western &amp; Southern Open – Men&#039;s &quot;singles&quot;"]
    assert [e.title for e in read_index(escaped)] == [
        "2015 Western & Southern Open – Men's \"singles\"",
    ]
    with pytest.raises(RetrievalError):
        list(read_index(["x:2:Bad"]))


def test_stream_ranges_end_at_the_next_stream_or_the_file_end():
    assert stream_ranges([0, 0, 50, 90], [50, 90], 120) == {50: 90, 90: 120}
    with pytest.raises(RetrievalError):
        stream_ranges([0, 50], [40], 120)


def test_only_streams_with_wanted_titles_are_read(dump):
    data, index = dump
    reader = Reader(data)
    pages, missing = fetch_pages(reader, index, {"Synthetic Open – Singles", "Nope"}, len(data))
    assert missing == ("Nope",)
    page = pages["Synthetic Open – Singles"]
    assert (page.page_id, page.oldid, page.text) == (3, 30, "draw text")
    assert page.raw.startswith(b"<page>") and page.raw.endswith(b"</page>")
    assert len(reader.calls) == 1


def test_a_short_read_or_a_missing_page_is_an_error(dump):
    data, index = dump
    with pytest.raises(RetrievalError, match="bytes"):
        fetch_pages(lambda s, e: data[s:e - 1], index, {"Synthetic Season"}, len(data))
    wrong = [IndexEntry(e.offset, e.page_id + 100, e.title) for e in index]
    with pytest.raises(RetrievalError, match="not in the stream"):
        fetch_pages(Reader(data), wrong, {"Synthetic Season"}, len(data))


def test_redirects_are_split_and_followed(dump, tmp_path):
    data, index = dump
    missing = fetch_with_redirects(
        Reader(data), index, {"Old Name – Singles"}, len(data), tmp_path, RETRIEVED
    )
    assert missing == ()
    records = load_records(tmp_path)
    assert sorted((r.page_id, r.oldid) for r in records.values()) == [(5, 50), (6, 60)]
    assert split_pages(_page(5, "Old Name – Singles", redirect="X"))[0].redirect == "X"


def test_stored_pages_are_write_once_and_keep_their_first_retrieval_time(dump, tmp_path):
    data, index = dump
    pages, _ = fetch_pages(Reader(data), index, {"Synthetic Open – Singles"}, len(data))
    store_pages(pages.values(), tmp_path, RETRIEVED)
    later = datetime(2026, 12, 15, tzinfo=timezone.utc)
    records = store_pages(pages.values(), tmp_path, later)
    assert records["pages/3-30.xml"].retrieved_at == RETRIEVED
    (tmp_path / "pages/3-30.xml").write_bytes(b"changed")
    with pytest.raises(RetrievalError, match="different bytes"):
        store_pages(pages.values(), tmp_path, later)


def test_dump_urls_come_from_the_policy_and_need_the_grant():
    policy = load_policy(POLICY_PATH)
    data_url, index_url = dump_urls(policy, GRANTED_ON)
    assert data_url == (
        "https://dumps.wikimedia.org/enwiki/20261201/"
        "enwiki-20261201-pages-articles-multistream.xml.bz2"
    )
    assert index_url.endswith("enwiki-20261201-pages-articles-multistream-index.txt.bz2")
    with pytest.raises(ManifestBlocked) as blocked:
        dump_urls(policy, date(2026, 12, 13))
    assert blocked.value.unmet == ("no_valid_license_grant",)


def test_a_non_dump_source_is_blocked():
    policy: dict[str, Any] = copy.deepcopy(load_policy(POLICY_PATH))
    policy["source"] = copy.deepcopy(policy["deferred_sources"][0])
    with pytest.raises(ManifestBlocked) as blocked:
        dump_urls(policy, GRANTED_ON)
    assert blocked.value.unmet[0] == "source_is_not_a_wikimedia_dump"


def test_a_newer_dump_is_read_only_with_the_monitoring_option(tmp_path, monkeypatch, capsys):
    policy = load_policy(POLICY_PATH)
    newer = monitoring_policy(policy, "enwiki-20270101", date(2027, 1, 10))
    assert dump_urls(newer, date(2027, 1, 10))[0].startswith(
        "https://dumps.wikimedia.org/enwiki/20270101/enwiki-20270101-")
    asked: list[dict[str, Any]] = []

    def stop(given: dict[str, Any], as_of: date) -> tuple[str, str]:
        asked.append(given)
        raise ManifestBlocked(("synthetic_stop",))

    monkeypatch.setattr(fetch_enwiki, "dump_urls", stop)
    arguments = ["--raw-root", str(tmp_path), "--index", "x", "--titles", "x"]
    with pytest.raises(ManifestBlocked):
        fetch_enwiki.main(arguments)
    assert asked[0]["source"]["revision"] == "enwiki-20261201"
    assert fetch_enwiki.main([*arguments, "--monitoring-dump", "enwiki-20261101"]) == 1
    assert "newer than the pinned one" in capsys.readouterr().err and len(asked) == 1


def test_two_first_fetches_cannot_both_claim_a_folder(tmp_path):
    root = tmp_path / "raw"
    with ThreadPoolExecutor(1) as pool:
        with dump_retrieval._locked(root):
            other = pool.submit(fetch_enwiki.one_dump, root, "enwiki-20270201", True)
            with pytest.raises(TimeoutError):
                other.result(timeout=0.2)
            (root / "dump.txt").write_text("enwiki-20270101\n")
        assert other.result(timeout=10) is False
    assert (root / "dump.txt").read_text() == "enwiki-20270101\n"


def test_a_raw_folder_keeps_to_one_dump(tmp_path, monkeypatch, capsys):
    pinned, newer = "enwiki-20261201", "enwiki-20270101"
    old = tmp_path / "old"
    old.mkdir()
    (old / "pages.json").write_text("{}")  # stored before the folder named its dump
    assert not fetch_enwiki.one_dump(old, newer, True)
    assert fetch_enwiki.one_dump(old, pinned, False)
    fresh = tmp_path / "fresh"
    assert fetch_enwiki.one_dump(fresh, newer, True) and fetch_enwiki.one_dump(fresh, newer, True)
    assert not fetch_enwiki.one_dump(fresh, pinned, False)
    assert not fetch_enwiki.one_dump(fresh, "enwiki-20270201", True)
    monkeypatch.setattr(fetch_enwiki, "dump_urls", lambda policy, day: ("https://x/a", "https://x/b"))
    assert fetch_enwiki.main(["--raw-root", str(fresh), "--index", "x", "--titles", "x"]) == 1
    assert "another dump" in capsys.readouterr().err


INDEX_URL = (
    "https://dumps.wikimedia.org/enwiki/20261201/"
    "enwiki-20261201-pages-articles-multistream-index.txt.bz2"
)


def test_the_index_must_match_the_pinned_dumps_published_sha1(tmp_path):
    index = tmp_path / "index.bz2"
    index.write_bytes(b"synthetic index bytes")
    good = hashlib.sha1(b"synthetic index bytes", usedforsecurity=False).hexdigest()
    name = INDEX_URL.rsplit("/", 1)[1]
    other = "enwiki-20261101-pages-articles-multistream-index.txt.bz2"
    assert verify_index(index, f"{'0' * 40}  x.bz2\n{good}  {name}\n", INDEX_URL) == good
    with pytest.raises(RetrievalError, match="does not match"):
        verify_index(index, f"{'0' * 40}  {name}\n", INDEX_URL)
    with pytest.raises(RetrievalError, match="not listed"):
        verify_index(index, f"{good}  {other}\n", INDEX_URL)


def test_redirect_chains_past_the_round_limit_are_reported(tmp_path):
    chain = [
        _page(10 + n, f"Hop {n}", redirect=f"Hop {n + 1}") for n in range(6)
    ]
    data, index = _multistream([[page] for page in chain])
    missing = fetch_with_redirects(Reader(data), index, {"Hop 0"}, len(data), tmp_path, RETRIEVED)
    assert missing == ("Hop 4",)
    assert len(load_records(tmp_path)) == 4


def test_a_retry_follows_a_stored_redirect_to_its_target(tmp_path):
    chain = [
        _page(20, "Start", redirect="Middle"),
        _page(21, "Middle", redirect="End"),
        _page(22, "End", "draw"),
    ]
    data, index = _multistream([[page] for page in chain])
    partial, _ = fetch_pages(Reader(data), index, {"Start", "Middle"}, len(data))
    store_pages(partial.values(), tmp_path, RETRIEVED)
    missing = fetch_with_redirects(Reader(data), index, {"Start"}, len(data), tmp_path, RETRIEVED)
    assert missing == ()
    assert sorted(r.page_id for r in load_records(tmp_path).values()) == [20, 21, 22]


def test_the_players_of_the_stored_results_are_listed(tmp_path):
    draw = """{{4TeamBracket-Tennis3
| RD1=Semifinals
| RD2=Final
| RD1-team01='''[[alpha Invented#Career|A]]'''
| RD1-score01-1='''6'''
| RD1-team02=[[Beta_Invented|B]]
| RD1-score02-1=3
| RD1-team03=[[Gamma Invented|G]]
| RD1-score03-1=
| RD1-team04=Delta Unlinked
| RD1-score04-1=
}}"""
    data, index = _multistream([[
        _page(1, "2031 Invented Open – Men's singles", draw),
        _page(2, "2031 Invented Open – Singles", redirect="2031 Invented Open – Men's singles"),
        _page(3, "2031 Invented Open", "[[Someone Else]]"),
    ]])
    pages, _ = fetch_pages(Reader(data), index, {entry.title for entry in index}, len(data))
    store_pages(pages.values(), tmp_path, RETRIEVED)
    # Only results need a player: the second pair has not played.
    assert fetch_enwiki._draw_players(tmp_path) == {"Alpha Invented", "Beta Invented"}


def test_a_store_waits_for_the_raw_roots_lock(dump, tmp_path):
    import threading
    import time

    from tennis_api.ingestion.dump_retrieval import _locked

    data, index = dump
    pages, _ = fetch_pages(Reader(data), index, {"Synthetic Open – Singles"}, len(data))
    done = threading.Event()
    with _locked(tmp_path):
        worker = threading.Thread(
            target=lambda: (store_pages(pages.values(), tmp_path, RETRIEVED), done.set())
        )
        worker.start()
        time.sleep(0.2)
        assert not done.is_set()
        assert not (tmp_path / "pages.json").exists()
    worker.join(timeout=5)
    assert done.is_set()
    assert list(load_records(tmp_path)) == ["pages/3-30.xml"]
