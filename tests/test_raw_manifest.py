"""Raw manifests for the pinned dump source, on invented files only (#10).

Every byte, page id, oldid, dump id and licence grant here is a synthetic
placeholder made in the test. No dump or article was retrieved or read.
"""

from __future__ import annotations

import copy
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
from typing import Any

import pytest

from tennis_api.ingestion.manifest import (
    REQUIRED_FIELDS,
    ManifestBlocked,
    ManifestConflict,
    ManifestEntry,
    ManifestError,
    PageRecord,
    RawManifest,
    build_manifest,
    hash_file,
    read_manifest,
    verify_manifest,
    write_manifest,
)
from tennis_api.source_policy import license_grant_reference, load_policy

POLICY_PATH = Path(__file__).resolve().parents[1] / "docs/data/historical_source_policy.json"
DUMP = "enwiki-20261201"
DUMP_URL = "https://dumps.wikimedia.org/enwiki/20261201/"
AS_OF = date(2026, 12, 10)
GRANT_REFERENCE = "synthetic:owner-licence-grant-record"
RETRIEVED = datetime(2026, 12, 8, 9, 30, tzinfo=timezone.utc)


@pytest.fixture
def committed() -> dict[str, Any]:
    return load_policy(POLICY_PATH)


def _granted(policy: dict[str, Any], actions: list[str]) -> dict[str, Any]:
    """The committed policy with a synthetic pinned dump and licence grant."""
    granted = copy.deepcopy(policy)
    granted["source"].update(
        access_status="verified_at_pinned_revision",
        revision=DUMP,
        dump_evidence={"url": DUMP_URL, "retrieved_on": "2026-12-05"},
    )
    granted["permissions"]["license_grants"] = [
        {
            "decided_by": "project_owner",
            "source_id": granted["source"]["id"],
            "source_revision": DUMP,
            "license": granted["source"]["license"],
            "actions": actions,
            "review_reference": GRANT_REFERENCE,
            "decided_on": "2026-12-06",
        }
    ]
    return granted


@pytest.fixture
def allowed(committed) -> dict[str, Any]:
    return _granted(committed, ["automated_ingestion", "paid_prize_pool_use"])


@pytest.fixture
def raw(tmp_path) -> tuple[Path, dict[str, PageRecord]]:
    root = tmp_path / "raw"
    (root / "draws").mkdir(parents=True)
    (root / "draws" / "event-a.txt").write_bytes(b"invented draw text A\n")
    (root / "draws" / "event-b.txt").write_bytes(b"invented draw text B\n")
    pages = {
        "draws/event-b.txt": PageRecord(page_id=202, oldid=9002, retrieved_at=RETRIEVED),
        "draws/event-a.txt": PageRecord(page_id=101, oldid=9001, retrieved_at=RETRIEVED),
    }
    return root, pages


def test_fields_match_the_policy_manifest_requirements(committed):
    assert set(committed["retrieval"]["manifest_required_fields"]) == REQUIRED_FIELDS


def test_committed_policy_blocks_before_its_grant_date(committed, tmp_path):
    missing_root = tmp_path / "never-created"
    pages = {"x.txt": PageRecord(page_id=1, oldid=2, retrieved_at=RETRIEVED)}
    with pytest.raises(ManifestBlocked) as blocked:
        build_manifest(missing_root, pages, committed, AS_OF)
    assert blocked.value.unmet == ("no_valid_license_grant",)
    assert license_grant_reference(committed, "automated_ingestion", AS_OF) is None


def test_committed_policy_names_the_owner_grant_once_it_is_recorded(committed):
    granted_on = date(2026, 12, 14)
    assert license_grant_reference(committed, "automated_ingestion", granted_on) == (
        "docs/data/HISTORICAL_SOURCE_POLICY.md#licence-grant-2026-12-14"
    )
    assert license_grant_reference(committed, "publication", granted_on) is None


def test_a_grant_without_ingestion_blocks(committed, raw):
    root, pages = raw
    policy = _granted(committed, ["paid_prize_pool_use"])
    with pytest.raises(ManifestBlocked) as blocked:
        build_manifest(root, pages, policy, AS_OF)
    assert blocked.value.unmet == ("no_valid_license_grant",)


def test_a_github_source_is_not_a_dump_source(committed, raw):
    root, pages = raw
    policy = copy.deepcopy(committed)
    policy["source"] = copy.deepcopy(policy["deferred_sources"][0])
    with pytest.raises(ManifestBlocked) as blocked:
        build_manifest(root, pages, policy, AS_OF)
    assert blocked.value.unmet[0] == "source_is_not_a_wikimedia_dump"


def test_rows_carry_every_required_field_from_the_policy(allowed, raw):
    root, pages = raw
    manifest = build_manifest(root, pages, allowed, AS_OF)
    rows = manifest.rows()
    assert [row["relative_path"] for row in rows] == ["draws/event-a.txt", "draws/event-b.txt"]
    first = rows[0]
    assert set(first) == REQUIRED_FIELDS
    assert first["source_revision"] == DUMP
    assert first["policy_version"] == allowed["policy_version"]
    assert first["terms_reference"] == allowed["source"]["terms_url"]
    assert first["permission_reference"] == GRANT_REFERENCE
    assert first["retrieved_at_utc"] == "2026-12-08T09:30:00Z"
    content = b"invented draw text A\n"
    assert first["sha256"] == hashlib.sha256(content).hexdigest()
    assert first["byte_count"] == len(content)
    assert (first["page_id"], first["oldid"]) == (101, 9001)
    assert manifest.source_id == allowed["source"]["id"]


def test_repeat_builds_give_the_same_digest(allowed, raw):
    root, pages = raw
    first = build_manifest(root, pages, allowed, AS_OF)
    reordered = dict(reversed(list(pages.items())))
    second = build_manifest(root, reordered, allowed, AS_OF)
    assert first == second and first.digest == second.digest
    assert first.to_json() == second.to_json()


def test_retrieval_time_is_stored_in_utc_to_the_second(allowed, raw):
    root, pages = raw
    offset = timezone(timedelta(hours=-5))
    local = RETRIEVED.astimezone(offset).replace(microsecond=123456)
    shifted = {**pages, "draws/event-a.txt": PageRecord(101, 9001, local)}
    assert build_manifest(root, shifted, allowed, AS_OF) == build_manifest(
        root, pages, allowed, AS_OF
    )
    with pytest.raises(ManifestError, match="timezone-aware"):
        PageRecord(101, 9001, datetime(2026, 12, 8, 9, 30))


def test_changed_bytes_change_the_digest_and_fail_verification(allowed, raw):
    root, pages = raw
    manifest = build_manifest(root, pages, allowed, AS_OF)
    assert verify_manifest(manifest, root) == ()
    (root / "draws" / "event-a.txt").write_bytes(b"invented draw text X\n")
    assert verify_manifest(manifest, root) == ("sha256_changed:draws/event-a.txt",)
    assert build_manifest(root, pages, allowed, AS_OF).digest != manifest.digest
    (root / "draws" / "event-b.txt").write_bytes(b"short\n")
    (root / "draws" / "event-a.txt").unlink()
    assert verify_manifest(manifest, root) == (
        "missing:draws/event-a.txt",
        "byte_count_changed:draws/event-b.txt",
    )


def test_unlisted_files_are_outside_the_manifest(allowed, raw):
    root, pages = raw
    manifest = build_manifest(root, pages, allowed, AS_OF)
    (root / "draws" / "unrelated.txt").write_bytes(b"not selected\n")
    assert verify_manifest(manifest, root) == ()


def test_a_missing_raw_file_is_refused(allowed, raw):
    root, pages = raw
    pages = {**pages, "draws/absent.txt": PageRecord(303, 9003, RETRIEVED)}
    with pytest.raises(ManifestError, match="missing"):
        build_manifest(root, pages, allowed, AS_OF)


@pytest.mark.parametrize(
    "path", ["../outside.txt", "/abs/path.txt", "draws/./event-a.txt", "draws//event-a.txt",
             "draws\\event-a.txt", "", "draws/event-a.txt/"],
)
def test_paths_must_be_normalised_and_inside_the_root(allowed, raw, path):
    root, _ = raw
    pages = {path: PageRecord(101, 9001, RETRIEVED)}
    with pytest.raises(ManifestError):
        build_manifest(root, pages, allowed, AS_OF)


def test_a_symlink_out_of_the_root_is_refused(allowed, raw, tmp_path):
    root, _ = raw
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside\n")
    (root / "link.txt").symlink_to(outside)
    pages = {"link.txt": PageRecord(101, 9001, RETRIEVED)}
    with pytest.raises(ManifestError, match="outside the raw root"):
        build_manifest(root, pages, allowed, AS_OF)


def test_a_page_has_one_revision_and_an_oldid_one_page(allowed, raw):
    root, pages = raw
    two_revisions = {**pages, "draws/event-b.txt": PageRecord(101, 9002, RETRIEVED)}
    with pytest.raises(ManifestError, match="more than one oldid"):
        build_manifest(root, two_revisions, allowed, AS_OF)
    shared_oldid = {**pages, "draws/event-b.txt": PageRecord(202, 9001, RETRIEVED)}
    with pytest.raises(ManifestError, match="more than one page"):
        build_manifest(root, shared_oldid, allowed, AS_OF)


@pytest.mark.parametrize("value", [0, -1, True, "7"])
def test_page_ids_and_oldids_are_positive_integers(value):
    with pytest.raises(ManifestError):
        PageRecord(value, 1, RETRIEVED)
    with pytest.raises(ManifestError):
        PageRecord(1, value, RETRIEVED)


@pytest.mark.parametrize("missing", [None, "", "   ", 7])
def test_a_policy_without_a_version_cannot_stamp_a_manifest(allowed, raw, missing):
    root, pages = raw
    allowed["policy_version"] = missing
    with pytest.raises(ManifestError, match="policy_version"):
        build_manifest(root, pages, allowed, AS_OF)


def test_digest_is_the_hash_of_the_stored_file(allowed, raw, tmp_path):
    root, pages = raw
    manifest = build_manifest(root, pages, allowed, AS_OF)
    target = tmp_path / "manifest.json"
    write_manifest(manifest, target)
    assert hash_file(target)[0] == manifest.digest


def test_stored_manifest_is_immutable_and_reads_back(allowed, raw, tmp_path):
    root, pages = raw
    manifest = build_manifest(root, pages, allowed, AS_OF)
    (tmp_path / "manifests").mkdir()
    target = tmp_path / "manifests" / f"{DUMP}.json"
    digest = write_manifest(manifest, target)
    assert digest == manifest.digest
    assert write_manifest(manifest, target) == digest
    assert read_manifest(target) == manifest
    (root / "draws" / "event-a.txt").write_bytes(b"refreshed bytes\n")
    refreshed = build_manifest(root, pages, allowed, AS_OF)
    with pytest.raises(ManifestConflict):
        write_manifest(refreshed, target)
    assert read_manifest(target) == manifest


def test_a_stored_file_differing_only_in_newlines_is_a_conflict(allowed, raw, tmp_path):
    root, pages = raw
    manifest = build_manifest(root, pages, allowed, AS_OF)
    target = tmp_path / "manifest.json"
    target.write_bytes(manifest.to_json().replace("\n", "\r\n").encode("utf-8"))
    with pytest.raises(ManifestConflict):
        write_manifest(manifest, target)


def test_a_failed_publish_leaves_no_partial_or_temporary_file(allowed, raw, tmp_path, monkeypatch):
    root, pages = raw
    manifest = build_manifest(root, pages, allowed, AS_OF)
    folder = tmp_path / "manifests"
    folder.mkdir()

    def refuse(source, target):
        raise OSError("simulated publish failure")

    monkeypatch.setattr(os, "link", refuse)
    with pytest.raises(OSError, match="simulated"):
        write_manifest(manifest, folder / "manifest.json")
    assert list(folder.iterdir()) == []


def test_a_long_target_name_still_publishes(allowed, raw, tmp_path):
    root, pages = raw
    manifest = build_manifest(root, pages, allowed, AS_OF)
    target = tmp_path / ("m" * 245 + ".json")
    assert write_manifest(manifest, target) == manifest.digest
    assert [path.name for path in tmp_path.iterdir() if path.name != "raw"] == [target.name]


def test_publication_syncs_the_file_then_its_directory(allowed, raw, tmp_path, monkeypatch):
    root, pages = raw
    manifest = build_manifest(root, pages, allowed, AS_OF)
    folder = tmp_path / "manifests"
    folder.mkdir()
    synced: list[str] = []
    opened: dict[int, str] = {}
    real_open, real_fsync = os.open, os.fsync

    def tracking_open(path, flags, *args):
        handle = real_open(path, flags, *args)
        opened[handle] = str(path)
        return handle

    def tracking_fsync(handle):
        name = opened.get(handle, "file")
        synced.append("file" if name.endswith(".tmp") else name)
        real_fsync(handle)

    monkeypatch.setattr(os, "open", tracking_open)
    monkeypatch.setattr(os, "fsync", tracking_fsync)
    write_manifest(manifest, folder / "manifest.json")
    assert synced == (["file"] if os.name == "nt" else ["file", str(folder)])


@pytest.mark.skipif(os.name == "nt", reason="directories are not synced on Windows")
def test_a_retry_after_a_failed_directory_sync_syncs_again(allowed, raw, tmp_path, monkeypatch):
    root, pages = raw
    manifest = build_manifest(root, pages, allowed, AS_OF)
    folder = tmp_path / "manifests"
    folder.mkdir()
    target = folder / "manifest.json"
    real_fsync = os.fsync
    directory_syncs: list[bool] = []

    def failing_directory_sync(handle):
        if stat.S_ISDIR(os.fstat(handle).st_mode):
            directory_syncs.append(True)
            if len(directory_syncs) == 1:
                raise OSError("simulated directory sync failure")
        real_fsync(handle)

    monkeypatch.setattr(os, "fsync", failing_directory_sync)
    with pytest.raises(OSError, match="simulated"):
        write_manifest(manifest, target)
    assert target.read_bytes() == manifest.to_json().encode("utf-8")
    assert write_manifest(manifest, target) == manifest.digest
    assert len(directory_syncs) == 2


def test_the_manifest_directory_must_already_exist(allowed, raw, tmp_path):
    root, pages = raw
    manifest = build_manifest(root, pages, allowed, AS_OF)
    with pytest.raises(ManifestError, match="does not exist"):
        write_manifest(manifest, tmp_path / "missing" / "manifest.json")
    assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize("same", [True, False])
def test_a_concurrent_writer_that_published_first(allowed, raw, tmp_path, monkeypatch, same):
    root, pages = raw
    manifest = build_manifest(root, pages, allowed, AS_OF)
    folder = tmp_path / "manifests"
    folder.mkdir()
    target = folder / "manifest.json"
    publish = os.link

    def race(source, destination):
        other = manifest.to_json() if same else manifest.to_json() + " "
        Path(destination).write_bytes(other.encode("utf-8"))
        publish(source, destination)

    monkeypatch.setattr(os, "link", race)
    if same:
        assert write_manifest(manifest, target) == manifest.digest
    else:
        with pytest.raises(ManifestConflict):
            write_manifest(manifest, target)
    assert [path.name for path in folder.iterdir()] == ["manifest.json"]


def test_reading_refuses_malformed_rows(allowed, raw, tmp_path):
    root, pages = raw
    payload = build_manifest(root, pages, allowed, AS_OF).to_dict()

    def _read(document: dict[str, Any]) -> RawManifest:
        path = tmp_path / "bad.json"
        path.write_text(json.dumps(document), encoding="utf-8")
        return read_manifest(path)

    extra = copy.deepcopy(payload)
    extra["files"][0]["note"] = "x"
    missing = copy.deepcopy(payload)
    del missing["files"][0]["oldid"]
    disagree = copy.deepcopy(payload)
    disagree["files"][1]["policy_version"] = "0000-00-00.0"
    bad_time = copy.deepcopy(payload)
    bad_time["files"][0]["retrieved_at_utc"] = "2026-12-08T09:30:00+00:00"
    bad_hash = copy.deepcopy(payload)
    bad_hash["files"][0]["sha256"] = "ABC"
    unsorted = copy.deepcopy(payload)
    unsorted["files"].reverse()
    schema = copy.deepcopy(payload)
    schema["schema"] = 2
    empty = copy.deepcopy(payload)
    empty["files"] = []
    for document in (extra, missing, disagree, bad_time, bad_hash, unsorted, schema, empty):
        with pytest.raises(ManifestError):
            _read(document)


def test_entries_validate_their_own_fields():
    good = dict(
        relative_path="a.txt", page_id=1, oldid=2, retrieved_at=RETRIEVED,
        sha256="0" * 64, byte_count=0,
    )
    assert ManifestEntry(**good).byte_count == 0
    for change in (
        {"byte_count": -1}, {"byte_count": True}, {"sha256": "0" * 63},
        {"retrieved_at": RETRIEVED.replace(microsecond=5)},
        {"retrieved_at": RETRIEVED.astimezone(timezone(timedelta(hours=1)))},
    ):
        with pytest.raises(ManifestError):
            ManifestEntry(**{**good, **change})


def test_hash_file_streams_large_files(tmp_path):
    path = tmp_path / "big.bin"
    data = bytes(range(256)) * 9000
    path.write_bytes(data)
    assert hash_file(path) == (hashlib.sha256(data).hexdigest(), len(data))
