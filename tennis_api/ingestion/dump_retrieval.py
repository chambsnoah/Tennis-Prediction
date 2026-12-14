"""Read selected articles from the pinned multistream dump (#10).

The pinned dump is published as one large ``pages-articles-multistream`` file:
a sequence of independently bzip2-compressed streams of about 100 pages each,
plus an index whose lines read ``<stream byte offset>:<page id>:<title>``. To
read a few thousand articles without downloading the whole file, the index is
searched for the wanted titles and only the streams holding them are fetched
with HTTP byte ranges (policy ``retrieval.fetch_strategy``).

The dump id and its URL come from the policy record, never from the caller, and
nothing is requested unless ``evaluate_gates`` allows ``automated_ingestion``
on the day of retrieval. Each wanted article is kept as its own raw file, the
exact ``<page>`` bytes from the dump, named by page id and ``oldid``; other
pages in the same stream are discarded. Raw files are written once: a file
that already exists with different bytes is an error, not an overwrite.
"""

from __future__ import annotations

import bz2
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
import fcntl
import hashlib
import html
import json
import os
from pathlib import Path
import re
from typing import Any, Callable, Iterable, Iterator, Mapping
import urllib.request
import xml.etree.ElementTree as ET

from tennis_api.ingestion.manifest import ManifestBlocked, PageRecord
from tennis_api.source_policy import evaluate_gates

INGESTION_ACTION = "automated_ingestion"
USER_AGENT = "TennisPredictionIngest/0.1 (private research; python-urllib)"
"""Descriptive and free of personal details (policy ``retrieval.client_identification``)."""
_DUMP_ID = re.compile(r"enwiki-(\d{8})")
_INDEX_LINE = re.compile(r"(\d+):(\d+):(.*)")
_PAGE = re.compile(rb"<page>.*?</page>", re.DOTALL)
RECORDS_FILE = "pages.json"
LOCK_FILE = ".lock"
"""Held (POSIX ``flock``) while a store reads, writes and commits ``pages.json``."""
"""Per-file retrieval records kept beside the raw pages, for the manifest."""

RangeReader = Callable[[int, int], bytes]
"""Return the bytes ``[start, end)`` of the dump's multistream file."""


class RetrievalError(RuntimeError):
    """The dump did not hold what the index promised, or bytes disagree."""


@dataclass(frozen=True)
class IndexEntry:
    offset: int
    page_id: int
    title: str


@dataclass(frozen=True)
class DumpPage:
    page_id: int
    oldid: int
    title: str
    namespace: int
    redirect: str | None
    text: str
    raw: bytes
    """The page's exact ``<page>...</page>`` bytes from the dump."""


def dump_urls(policy: Mapping[str, Any], as_of: date) -> tuple[str, str]:
    """The pinned dump's multistream file and index URLs, if the gates allow.

    Raises ``ManifestBlocked`` with the unmet requirements otherwise.
    """
    source = policy.get("source")
    source = source if isinstance(source, Mapping) else {}
    unmet = list(evaluate_gates(policy, as_of)[INGESTION_ACTION].unmet)
    if source.get("kind") != "wikimedia_dump":
        unmet.insert(0, "source_is_not_a_wikimedia_dump")
    revision = source.get("revision")
    match = _DUMP_ID.fullmatch(revision) if isinstance(revision, str) else None
    if match is None and not unmet:
        unmet.append("no_pinned_dump")
    if unmet:
        raise ManifestBlocked(tuple(unmet))
    assert match is not None and isinstance(revision, str)
    base = f"https://dumps.wikimedia.org/enwiki/{match.group(1)}/{revision}"
    return (
        f"{base}-pages-articles-multistream.xml.bz2",
        f"{base}-pages-articles-multistream-index.txt.bz2",
    )


def verify_index(path: Path, sha1sums: str, index_url: str) -> str:
    """Check a local index file against the pinned dump's published SHA-1.

    ``sha1sums`` is the dump's ``sha1sums.txt``; the line checked is the one for
    the pinned index's file name (taken from ``index_url``, which ``dump_urls``
    derives from the policy). Returns the SHA-1; raises ``RetrievalError`` if
    the file is not listed or its bytes differ, so an index from another dump
    can never supply offsets for this one.
    """
    name = index_url.rsplit("/", 1)[-1]
    published = {
        parts[1]: parts[0]
        for parts in (line.split() for line in sha1sums.splitlines())
        if len(parts) == 2
    }
    expected = published.get(name)
    if expected is None:
        raise RetrievalError(f"{name} is not listed in the dump's sha1sums")
    digest = hashlib.sha1(usedforsecurity=False)
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    actual = digest.hexdigest()
    if actual != expected.lower():
        raise RetrievalError(f"{path.name} does not match the published SHA-1 of {name}")
    return actual


def read_index(lines: Iterable[str]) -> Iterator[IndexEntry]:
    """Parse index lines; a malformed line is an error, not skipped.

    The index writes titles XML-escaped (``Western &amp; Southern Open``), so
    they are unescaped to match the titles that wiki links use.
    """
    for number, line in enumerate(lines, start=1):
        text = line.rstrip("\n")
        if not text:
            continue
        match = _INDEX_LINE.fullmatch(text)
        if match is None:
            raise RetrievalError(f"index line {number} is malformed")
        yield IndexEntry(int(match.group(1)), int(match.group(2)), html.unescape(match.group(3)))


def stream_ranges(offsets: Iterable[int], wanted: Iterable[int], file_size: int) -> dict[int, int]:
    """Byte range ``[start, end)`` of each wanted stream.

    A stream ends where the next stream in the index starts; the last one ends
    at ``file_size``. Every wanted offset must be a stream start.
    """
    starts = sorted(set(offsets))
    following = {start: end for start, end in zip(starts, starts[1:] + [file_size])}
    ranges: dict[int, int] = {}
    for offset in sorted(set(wanted)):
        if offset not in following:
            raise RetrievalError(f"offset {offset} is not a stream start")
        end = following[offset]
        if end <= offset:
            raise RetrievalError(f"stream at {offset} has no bytes")
        ranges[offset] = end
    return ranges


def _child_text(element: ET.Element, path: str) -> str | None:
    found = element.find(path)
    return None if found is None else (found.text or "")


def split_pages(stream: bytes) -> list[DumpPage]:
    """The pages in one decompressed stream, each with its exact bytes."""
    pages = []
    for match in _PAGE.finditer(stream):
        raw = match.group(0)
        try:
            element = ET.fromstring(raw)
        except ET.ParseError as error:
            raise RetrievalError(f"page XML does not parse: {error}") from error
        page_id = _child_text(element, "id")
        oldid = _child_text(element, "revision/id")
        title = _child_text(element, "title")
        namespace = _child_text(element, "ns")
        if page_id is None or oldid is None or title is None or namespace is None:
            raise RetrievalError("page lacks an id, revision id, title or namespace")
        redirect = element.find("redirect")
        pages.append(
            DumpPage(
                page_id=int(page_id),
                oldid=int(oldid),
                title=title,
                namespace=int(namespace),
                redirect=None if redirect is None else redirect.get("title"),
                text=_child_text(element, "revision/text") or "",
                raw=raw,
            )
        )
    return pages


def fetch_pages(
    read_range: RangeReader,
    index: Iterable[IndexEntry],
    titles: Iterable[str],
    file_size: int,
) -> tuple[dict[str, DumpPage], tuple[str, ...]]:
    """Fetch the named articles; return them by title, and titles not in the index.

    Only the streams holding wanted titles are read. A title the index lists
    whose page is absent from its stream, or whose page id differs, raises
    ``RetrievalError``.
    """
    entries = list(index)
    wanted = set(titles)
    by_title = {entry.title: entry for entry in entries if entry.title in wanted}
    missing = tuple(sorted(wanted - set(by_title)))
    ranges = stream_ranges(
        (entry.offset for entry in entries),
        (entry.offset for entry in by_title.values()),
        file_size,
    )
    want_ids: dict[int, set[int]] = {}
    for entry in by_title.values():
        want_ids.setdefault(entry.offset, set()).add(entry.page_id)
    found: dict[str, DumpPage] = {}
    for start, end in ranges.items():
        data = read_range(start, end)
        if len(data) != end - start:
            raise RetrievalError(f"stream at {start}: got {len(data)} of {end - start} bytes")
        try:
            stream = bz2.decompress(data)
        except (OSError, ValueError) as error:
            raise RetrievalError(f"stream at {start} does not decompress") from error
        pages = {page.page_id: page for page in split_pages(stream)}
        for page_id in want_ids[start]:
            page = pages.get(page_id)
            if page is None:
                raise RetrievalError(f"page {page_id} is not in the stream at {start}")
            found[page.title] = page
    for title, entry in by_title.items():
        if title not in found or found[title].page_id != entry.page_id:
            raise RetrievalError(f"index and stream disagree on {title!r}")
    return found, missing


def page_path(page: DumpPage) -> str:
    return f"pages/{page.page_id}-{page.oldid}.xml"


def _write_once(target: Path, data: bytes) -> None:
    if target.exists():
        if target.read_bytes() != data:
            raise RetrievalError(f"{target.name} exists with different bytes")
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".part")
    temporary.write_bytes(data)
    os.replace(temporary, target)


@contextmanager
def _locked(root: Path) -> Iterator[None]:
    """One exclusive lock per raw root, so concurrent stores cannot drop each
    other's records or collide on a ``.part`` file."""
    root.mkdir(parents=True, exist_ok=True)
    with (root / LOCK_FILE).open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def store_pages(
    pages: Iterable[DumpPage], root: Path, retrieved_at: datetime
) -> dict[str, PageRecord]:
    """Write each page's raw bytes under ``root`` and record it in ``pages.json``.

    An earlier record for the same file keeps its retrieval time. The whole
    read-write-commit sequence holds the raw root's lock.
    """
    with _locked(root):
        _store_locked(list(pages), root, retrieved_at)
    return load_records(root)


def _store_locked(pages: list[DumpPage], root: Path, retrieved_at: datetime) -> None:
    stamp = retrieved_at.astimezone(timezone.utc).replace(microsecond=0)
    records_path = root / RECORDS_FILE
    records: dict[str, dict[str, Any]] = (
        json.loads(records_path.read_text(encoding="utf-8")) if records_path.exists() else {}
    )
    for page in pages:
        relative = page_path(page)
        _write_once(root / relative, page.raw)
        records.setdefault(
            relative,
            {
                "page_id": page.page_id,
                "oldid": page.oldid,
                "title": page.title,
                "namespace": page.namespace,
                "redirect": page.redirect,
                "retrieved_at_utc": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        )
    temporary = records_path.with_name(RECORDS_FILE + ".part")
    temporary.write_text(json.dumps(records, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, records_path)


def load_records(root: Path) -> dict[str, PageRecord]:
    """The ``PageRecord`` of every stored page, for ``build_manifest``."""
    records_path = root / RECORDS_FILE
    if not records_path.exists():
        return {}
    loaded = json.loads(records_path.read_text(encoding="utf-8"))
    return {
        relative: PageRecord(
            page_id=item["page_id"],
            oldid=item["oldid"],
            retrieved_at=datetime.strptime(
                item["retrieved_at_utc"], "%Y-%m-%dT%H:%M:%SZ"
            ).replace(tzinfo=timezone.utc),
        )
        for relative, item in loaded.items()
    }


def http_range_reader(url: str, timeout: float = 120.0) -> RangeReader:
    """A ``RangeReader`` over HTTP that insists on a partial-content answer."""

    def read(start: int, end: int) -> bytes:
        request = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT, "Range": f"bytes={start}-{end - 1}"}
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            if response.status != 206:
                raise RetrievalError(f"expected 206 for a byte range, got {response.status}")
            data: bytes = response.read()
            return data

    return read
