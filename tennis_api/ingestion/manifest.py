"""Immutable raw manifests for the pinned Wikipedia dump source (#10).

The historical source policy lists the fields every raw manifest must carry
(``retrieval.manifest_required_fields``): the dump id, the policy version, the
file's relative path, its UTC retrieval time, the SHA-256 and byte count of the
raw bytes, the terms and permission references, and the article's page id and
``oldid``. This module builds, verifies and stores such manifests for files
already on disk. It never fetches anything and does not read file contents
beyond hashing them, so it makes no assumption about the dump's format.

A manifest is built only when ``evaluate_gates`` allows ``automated_ingestion``
for a ``wikimedia_dump`` source. The dump id, policy version, terms URL and the
owner's licence-grant reference are taken from the policy record, never from the
caller, so a manifest cannot claim a revision or permission the policy lacks.

Repeat builds over the same bytes and page records give the same manifest and
the same ``digest``. A stored manifest is never overwritten with different
content: refreshing raw files needs a new, separately reviewed manifest.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import tempfile
from typing import Any, Mapping

from tennis_api.source_policy import evaluate_gates, license_grant_reference

MANIFEST_SCHEMA = 1
INGESTION_ACTION = "automated_ingestion"
_WIKIMEDIA_DUMP = "wikimedia_dump"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_CHUNK = 1 << 20
_SHARED_FIELDS = (
    "source_revision", "policy_version", "terms_reference", "permission_reference",
)
_FILE_FIELDS = (
    "relative_path", "retrieved_at_utc", "sha256", "byte_count", "page_id", "oldid",
)
REQUIRED_FIELDS = frozenset(_SHARED_FIELDS + _FILE_FIELDS)
"""Every field the policy's ``manifest_required_fields`` names."""


class ManifestError(ValueError):
    """A manifest or one of its inputs is malformed."""


class ManifestBlocked(RuntimeError):
    """The policy does not allow ingestion, so no manifest is built."""

    def __init__(self, unmet: tuple[str, ...]) -> None:
        super().__init__("raw manifest blocked: " + ", ".join(unmet))
        self.unmet = unmet


class ManifestConflict(RuntimeError):
    """A different manifest is already stored at the target path."""


def _utc_text(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ManifestError("retrieval time must be timezone-aware")
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(value: object) -> datetime:
    if not isinstance(value, str):
        raise ManifestError("retrieved_at_utc must be a string")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as error:
        raise ManifestError(f"retrieved_at_utc is not UTC seconds: {value!r}") from error
    return parsed.replace(tzinfo=timezone.utc)


def _relative(path: str) -> str:
    """A normalised POSIX path inside the raw root, or ``ManifestError``."""
    if not path or "\\" in path:
        raise ManifestError(f"relative path must be a POSIX path: {path!r}")
    pure = PurePosixPath(path)
    if pure.is_absolute() or any(part in ("", ".", "..") for part in path.split("/")):
        raise ManifestError(f"relative path must stay inside the raw root: {path!r}")
    return pure.as_posix()


def _policy_text(value: object, name: str) -> str:
    """A field the manifest copies from the policy: a present, non-blank string."""
    if not isinstance(value, str) or not value.strip():
        raise ManifestError(f"policy record lacks {name}")
    return value


def _positive(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ManifestError(f"{name} must be a positive integer")
    return value


@dataclass(frozen=True)
class PageRecord:
    """Which article revision a raw file holds and when it was retrieved."""

    page_id: int
    oldid: int
    retrieved_at: datetime

    def __post_init__(self) -> None:
        _positive(self.page_id, "page_id")
        _positive(self.oldid, "oldid")
        _utc_text(self.retrieved_at)


@dataclass(frozen=True)
class ManifestEntry:
    """One raw file: where it is, what it holds and its exact bytes."""

    relative_path: str
    page_id: int
    oldid: int
    retrieved_at: datetime
    sha256: str
    byte_count: int

    def __post_init__(self) -> None:
        if _relative(self.relative_path) != self.relative_path:
            raise ManifestError(f"relative path is not normalised: {self.relative_path!r}")
        PageRecord(self.page_id, self.oldid, self.retrieved_at)
        stamp = self.retrieved_at
        if stamp.microsecond or stamp.utcoffset() != timedelta(0):
            raise ManifestError("retrieval time must be UTC, to the second")
        if not isinstance(self.sha256, str) or _SHA256.fullmatch(self.sha256) is None:
            raise ManifestError("sha256 must be 64 lowercase hex digits")
        if isinstance(self.byte_count, bool) or not isinstance(self.byte_count, int):
            raise ManifestError("byte_count must be an integer")
        if self.byte_count < 0:
            raise ManifestError("byte_count must not be negative")


@dataclass(frozen=True)
class RawManifest:
    """The raw files of one ingestion run under one policy version and dump."""

    source_id: str
    source_revision: str
    policy_version: str
    terms_reference: str
    permission_reference: str
    entries: tuple[ManifestEntry, ...]

    def __post_init__(self) -> None:
        for name in ("source_id", *_SHARED_FIELDS):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ManifestError(f"{name} is required")
        if not self.entries:
            raise ManifestError("a manifest needs at least one file")
        if list(self.entries) != sorted(self.entries, key=lambda item: item.relative_path):
            raise ManifestError("entries must be sorted by relative path")
        paths = [item.relative_path for item in self.entries]
        if len(set(paths)) != len(paths):
            raise ManifestError("duplicate relative_path in manifest")
        # A pinned dump holds one revision per page.
        revisions = {(item.page_id, item.oldid) for item in self.entries}
        if len({page for page, _ in revisions}) != len(revisions):
            raise ManifestError("a page appears at more than one oldid")
        if len({oldid for _, oldid in revisions}) != len(revisions):
            raise ManifestError("an oldid appears under more than one page")

    def rows(self) -> list[dict[str, Any]]:
        """One flat record per file holding every policy-required field."""
        return [
            {
                "source_revision": self.source_revision,
                "policy_version": self.policy_version,
                "terms_reference": self.terms_reference,
                "permission_reference": self.permission_reference,
                "relative_path": item.relative_path,
                "retrieved_at_utc": _utc_text(item.retrieved_at),
                "sha256": item.sha256,
                "byte_count": item.byte_count,
                "page_id": item.page_id,
                "oldid": item.oldid,
            }
            for item in self.entries
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": MANIFEST_SCHEMA,
            "source_id": self.source_id,
            "files": self.rows(),
        }

    def to_json(self) -> str:
        """Canonical text: sorted keys, fixed separators, trailing newline."""
        return json.dumps(self.to_dict(), sort_keys=True, indent=2) + "\n"

    @property
    def digest(self) -> str:
        """SHA-256 of ``to_json()``, so it equals the hash of the stored file."""
        return hashlib.sha256(self.to_json().encode("utf-8")).hexdigest()

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> RawManifest:
        if payload.get("schema") != MANIFEST_SCHEMA:
            raise ManifestError(f"unsupported manifest schema: {payload.get('schema')!r}")
        files = payload.get("files")
        if not isinstance(files, list) or not files:
            raise ManifestError("a manifest needs at least one file")
        shared: dict[str, Any] = {}
        entries = []
        for row in files:
            if not isinstance(row, Mapping) or set(row) != REQUIRED_FIELDS:
                raise ManifestError("each file row must hold exactly the required fields")
            for name in _SHARED_FIELDS:
                if shared.setdefault(name, row[name]) != row[name]:
                    raise ManifestError(f"files disagree on {name}")
            entries.append(
                ManifestEntry(
                    relative_path=row["relative_path"],
                    page_id=row["page_id"],
                    oldid=row["oldid"],
                    retrieved_at=_parse_utc(row["retrieved_at_utc"]),
                    sha256=row["sha256"],
                    byte_count=row["byte_count"],
                )
            )
        source_id = payload.get("source_id")
        if not isinstance(source_id, str):
            raise ManifestError("source_id is required")
        return cls(
            source_id=source_id,
            source_revision=shared["source_revision"],
            policy_version=shared["policy_version"],
            terms_reference=shared["terms_reference"],
            permission_reference=shared["permission_reference"],
            entries=tuple(entries),
        )


def hash_file(path: Path) -> tuple[str, int]:
    """SHA-256 and byte count of a file's raw bytes, read in chunks."""
    digest = hashlib.sha256()
    count = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
            count += len(chunk)
    return digest.hexdigest(), count


def _inside(root: Path, relative_path: str) -> Path:
    """The file for ``relative_path``, refusing anything that resolves outside."""
    resolved_root = root.resolve()
    target = (root / relative_path).resolve()
    if not target.is_relative_to(resolved_root):
        raise ManifestError(f"{relative_path!r} resolves outside the raw root")
    return target


def build_manifest(
    root: Path,
    pages: Mapping[str, PageRecord],
    policy: Mapping[str, Any],
    as_of: date,
) -> RawManifest:
    """Hash the named raw files under ``root`` into a manifest.

    ``pages`` maps each file's path relative to ``root`` to the article revision
    it holds. The policy must select a Wikimedia dump source and allow
    ``automated_ingestion`` on ``as_of``; otherwise ``ManifestBlocked`` is
    raised before any file is read.
    """
    source = policy.get("source")
    source = source if isinstance(source, Mapping) else {}
    unmet: list[str] = []
    if source.get("kind") != _WIKIMEDIA_DUMP:
        unmet.append("source_is_not_a_wikimedia_dump")
    unmet.extend(evaluate_gates(policy, as_of)[INGESTION_ACTION].unmet)
    permission = license_grant_reference(policy, INGESTION_ACTION, as_of)
    if not unmet and permission is None:
        unmet.append("no_license_grant_reference")
    if unmet:
        raise ManifestBlocked(tuple(unmet))
    assert permission is not None
    source_id = _policy_text(source.get("id"), "source.id")
    source_revision = _policy_text(source.get("revision"), "source.revision")
    policy_version = _policy_text(policy.get("policy_version"), "policy_version")
    terms_reference = _policy_text(source.get("terms_url"), "source.terms_url")
    entries = []
    for relative_path in sorted(pages):
        normalised = _relative(relative_path)
        if normalised != relative_path:
            raise ManifestError(f"relative path is not normalised: {relative_path!r}")
        target = _inside(root, relative_path)
        if not target.is_file():
            raise ManifestError(f"raw file is missing: {relative_path!r}")
        record = pages[relative_path]
        sha256, byte_count = hash_file(target)
        entries.append(
            ManifestEntry(
                relative_path=relative_path,
                page_id=record.page_id,
                oldid=record.oldid,
                retrieved_at=record.retrieved_at.astimezone(timezone.utc).replace(microsecond=0),
                sha256=sha256,
                byte_count=byte_count,
            )
        )
    return RawManifest(
        source_id=source_id,
        source_revision=source_revision,
        policy_version=policy_version,
        terms_reference=terms_reference,
        permission_reference=permission,
        entries=tuple(entries),
    )


def verify_manifest(manifest: RawManifest, root: Path) -> tuple[str, ...]:
    """Problems between the manifest and the bytes now under ``root``.

    An empty tuple means every listed file exists with its recorded byte count
    and SHA-256. Files under ``root`` that the manifest does not list are not
    reported: a manifest covers only the files it selects.
    """
    problems: list[str] = []
    for item in manifest.entries:
        try:
            target = _inside(root, item.relative_path)
        except ManifestError:
            problems.append(f"outside_root:{item.relative_path}")
            continue
        if not target.is_file():
            problems.append(f"missing:{item.relative_path}")
            continue
        sha256, byte_count = hash_file(target)
        if byte_count != item.byte_count:
            problems.append(f"byte_count_changed:{item.relative_path}")
        elif sha256 != item.sha256:
            problems.append(f"sha256_changed:{item.relative_path}")
    return tuple(problems)


def _require_same(path: Path, data: bytes) -> None:
    """An existing manifest must hold exactly these bytes, newlines included."""
    if path.read_bytes() != data:
        raise ManifestConflict(f"a different manifest is already stored at {path}")


def _sync_directory(directory: Path) -> None:
    """Persist a directory's entries; Windows cannot open directories this way."""
    if os.name == "nt":
        return
    handle = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def write_manifest(manifest: RawManifest, path: Path) -> str:
    """Store the manifest once; return its digest.

    The UTF-8 bytes of ``to_json()`` are written without newline translation, so
    the stored file's SHA-256 is ``digest`` on every platform. They go to a
    temporary file beside ``path`` first and are published with a hard link,
    which never replaces an existing file, so ``path`` only ever holds a
    complete manifest. The file and then its directory are synced before
    returning. The directory must already exist: creating it, and persisting
    its own entry, is the caller's step, so a retry never skips that sync. Writing the same bytes again, also when a concurrent
    writer published them first, is a no-op; different bytes already at
    ``path`` raise ``ManifestConflict``: a stored manifest is immutable.
    """
    data = manifest.to_json().encode("utf-8")
    if path.exists():
        _require_same(path, data)
        # A retry after a failed directory sync must still persist the entry.
        _sync_directory(path.parent)
        return manifest.digest
    if not path.parent.is_dir():
        raise ManifestError(f"manifest directory does not exist: {path.parent}")
    handle, temporary = tempfile.mkstemp(prefix=".manifest-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            _require_same(path, data)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    _sync_directory(path.parent)
    return manifest.digest


def read_manifest(path: Path) -> RawManifest:
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ManifestError("a manifest must be a JSON object")
    return RawManifest.from_dict(loaded)
