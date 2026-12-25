"""Release the model the holdout confirmed to the local app, privately (#96, #107).

``python -m web_interface.release STAGE --pool-root P ...`` has three stages:

``plan``
    checks the recorded holdout run (see ``tennis_api.evaluation.release``)
    and lists which registered models may be released, with a reason code for
    each other one. It writes nothing.
``release``
    repeats every check for ``--provider``, refits it on the holdout's own
    training window, refuses unless that reproduces the recorded run, and
    then writes the model to ``P/artifacts/``, pins it in
    ``P/artifacts/manifest.json`` and registers, evaluates and promotes it in
    the ``registry`` of ``P/monitoring.json``, with ``--approved-by`` and
    ``--reason``. The registry is written last, and the app serves a released
    model only while it is the registry's active version, so an interrupted
    release is never served; running it again finishes it.
``rollback``
    re-activates an earlier promoted artifact (``--to NAME``) in the same
    registry, with an approver and a reason. It needs only ``P``.

``P`` is the app's pool directory: outside the repository or under its ignored
``cache/``, owned by the user and not writable by others. The model file holds
match records, so it must stay there; nothing is published. Standard output
carries digests, counts and names, never a metric.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

from tennis_api.evaluation.candidates import CandidateUnavailable
from tennis_api.evaluation.data import DataGateBlocked
from tennis_api.evaluation.enwiki_run import (
    POLICY,
    REPOSITORY,
    PrivateOutputRefused,
    require_private_output,
)
from tennis_api.evaluation.harness import PredictionUnavailable
from tennis_api.evaluation.holdout_run import (
    HoldoutStage,
    HoldoutStageRefused,
    RegistrationFile,
    default_catalog,
    prepare_stage,
)
from tennis_api.evaluation.registry import EvaluationLedger, LedgerCorrupted
from tennis_api.evaluation.release import (
    ReleaseRefused,
    StoredModel,
    build_document,
    encode_document,
    load_document,
    refit,
    release_refusal,
    require_same_predictions,
    verify_development,
    verify_holdout,
)
from tennis_api.model_registry import ModelRegistry, PromotionRefused
from tennis_api.models.canonical import MatchProbability, PredictionContext
from tennis_api.source_policy import load_policy
from web_interface.artifacts import (
    ARTIFACT_NAME,
    DIRECTORY,
    MANIFEST,
    MANIFEST_BYTES,
    RELEASED_KIND,
    ArtifactStore,
    VerifiedArtifact,
    sha256,
)
from web_interface.config import LocalAppConfig
from web_interface.errors import ServiceError
from web_interface.files import read_bounded
from web_interface.history import (
    MONITORING_BYTES,
    MONITORING_FILE,
    MonitoringInputs,
    parse_monitoring,
)

LOCK = ".release.lock"


# --- the app's loader ---------------------------------------------------------------


class ReleasedProvider:
    """A stored model whose refusals reach the app as safe reason codes."""

    def __init__(self, model: StoredModel) -> None:
        self._model = model

    def predict(self, context: PredictionContext) -> MatchProbability:
        try:
            return self._model.predict(context)
        except PredictionUnavailable as error:
            code = error.reason if error.reason == "unknown_player_namespace" else "prediction_refused"
            raise ServiceError(code, 422) from None


def load_released_model(artifact: VerifiedArtifact) -> ReleasedProvider:
    """The ``provider_loaders`` entry for ``RELEASED_KIND``."""
    try:
        return ReleasedProvider(load_document(artifact.data))
    except (CandidateUnavailable, ImportError):  # a boosted model without the ml extra
        raise ServiceError("artifact_dependency_missing", 503) from None
    except ValueError:  # ReleaseRefused and ArtifactError among them
        raise ServiceError("invalid_artifact", 503) from None


# --- the pool directory --------------------------------------------------------------


def require_pool_root(root: Path, repository: Path = REPOSITORY) -> Path:
    resolved = require_private_output(root, repository)
    if not resolved.is_dir():
        raise ReleaseRefused(f"{root} is not a folder; create the pool directory first")
    return resolved


def _read(root: Path, parts: list[str], limit: int) -> bytes | None:
    try:
        return read_bounded(root, parts, limit, trusted=True, missing="absent",
                            too_large="file_too_large")
    except ServiceError as error:
        if error.code == "absent":
            return None
        raise ReleaseRefused(f"{'/'.join(parts)} in the pool directory: {error.code}") from None


def _document(root: Path, parts: list[str], limit: int) -> dict[str, Any]:
    data = _read(root, parts, limit)
    if data is None:
        return {"schema_version": 1}
    try:
        value = json.loads(data)
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise ReleaseRefused(f"{'/'.join(parts)} in the pool directory is not a JSON object")
    return value


def read_monitoring(root: Path) -> tuple[dict[str, Any], MonitoringInputs]:
    """``monitoring.json`` as stored, and as the app validates it."""
    document = _document(root, [MONITORING_FILE], MONITORING_BYTES)
    try:
        return document, parse_monitoring(document)
    except ServiceError as error:
        raise ReleaseRefused(f"{MONITORING_FILE} in the pool directory: {error.code}") from None


def read_registry(root: Path) -> tuple[dict[str, Any], ModelRegistry]:
    """``monitoring.json`` and its model registry."""
    document, inputs = read_monitoring(root)
    return document, inputs.registry


def read_artifacts(root: Path) -> list[dict[str, Any]]:
    """The manifest's entries as the app validates them; none without a manifest."""
    if _read(root, [DIRECTORY, MANIFEST], MANIFEST_BYTES) is None:
        return []
    try:
        ArtifactStore.from_pool_root(root, loaders={}, manifest_sha256=None,
                                     max_bytes=LocalAppConfig().max_artifact_bytes)
    except ServiceError as error:
        raise ReleaseRefused(f"the artifact manifest: {error.code}") from None
    return list(_document(root, [DIRECTORY, MANIFEST], MANIFEST_BYTES)["artifacts"])


@contextmanager
def _locked(root: Path) -> Iterator[None]:
    """One writer of the pool directory at a time, from reading ``monitoring.json``
    to writing it; ``web_interface.monitoring_run`` holds the same lock."""
    handle = os.open(root / LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    finally:
        os.close(handle)


def _require_size(name: str, data: bytes, limit: int) -> None:
    if len(data) > limit:
        raise ReleaseRefused(f"{name} would exceed the app's limit of {limit} bytes")


def _replace(path: Path, data: bytes, limit: int) -> None:
    """Write through an owner-only temporary file, an fsync and an atomic replace."""
    _require_size(path.name, data, limit)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    folder = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


def _pretty(document: dict[str, Any]) -> bytes:
    return (json.dumps(document, indent=1, sort_keys=True) + "\n").encode()


def monitoring_file(document: dict[str, Any], **changes: Any) -> bytes:
    """``monitoring.json`` with ``changes`` in it, checked as the app will read it."""
    document = {**document, **changes}
    parse_monitoring(document)
    data = _pretty(document)
    _require_size(MONITORING_FILE, data, MONITORING_BYTES)
    return data


def _write_registry(root: Path, data: bytes) -> None:
    _replace(root / MONITORING_FILE, data, MONITORING_BYTES)


def _approval(approved_by: str | None, reason: str | None) -> tuple[str, str]:
    if not (approved_by or "").strip() or not (reason or "").strip():
        raise ReleaseRefused("an approver (--approved-by) and a reason (--reason) are required")
    assert approved_by is not None and reason is not None
    return approved_by.strip(), reason.strip()


# --- the stages ---------------------------------------------------------------------


def plan(stage: HoldoutStage, ledger: EvaluationLedger, holdout: Path, development: Path,
         root: Path) -> dict[str, Any]:
    """Which registered models may be released; writes nothing."""
    evidence = verify_holdout(stage, ledger, holdout)
    decisions = verify_development(stage, development)
    refusals = {name: release_refusal(name, evidence, decisions) for name in stage.file.candidates}
    _, registry = read_registry(root)
    return {
        "stage": "plan",
        "registration_id": stage.file.registration_id,
        "registration_digest": evidence.registration.digest,
        "dataset_digest": stage.dataset.digest,
        "report_digest": evidence.report_digest,
        "ledger_tip_after_claim": evidence.ledger_tip_after_claim,
        "releasable": [name for name, refusal in refusals.items() if refusal is None],
        "refused": {name: refusal for name, refusal in refusals.items() if refusal is not None},
        "artifacts": [entry["name"] for entry in read_artifacts(root)],
        "active_model": registry.active(),
    }


def release(stage: HoldoutStage, ledger: EvaluationLedger, holdout: Path, development: Path,
            root: Path, provider: str, *, approved_by: str | None, reason: str | None,
            code_version: str, now: datetime,
            clock: Callable[[], datetime] | None = None) -> dict[str, Any]:
    """Write, register and promote ``provider``; every refusal comes before any write.

    ``clock`` is read again under the lock, for the time of the promotion: a
    prediction logged during the refit was made by the model active until then.
    """
    approver, why = _approval(approved_by, reason)
    if ledger.lock_path.resolve() == (root / LOCK).resolve():
        raise ReleaseRefused("the ledger and the pool directory would share one lock file; "
                             "move the ledger")
    evidence = verify_holdout(stage, ledger, holdout)
    decisions = verify_development(stage, development)
    read_registry(root)
    read_artifacts(root)
    model = refit(stage, provider, evidence, decisions, now)
    data = encode_document(build_document(model, code_version))
    require_same_predictions(model, data)
    digest = sha256(data)
    name = f"{provider}-{digest[:12]}"
    if not ARTIFACT_NAME.fullmatch(name):
        raise ReleaseRefused(f"the app does not accept {name} as an artifact name")
    limit = LocalAppConfig().max_artifact_bytes
    _require_size("the model file", data, limit)
    version = model.provider.model_version
    # The ledger stays locked until the registry is written, so no second claim
    # can be recorded between this check and the promotion it allows.
    with _locked(root), ledger.locked():
        # Read again under the locks: the refit took minutes.
        if verify_holdout(stage, ledger, holdout) != evidence:
            raise ReleaseRefused("the holdout evidence changed during the release")
        at = now if clock is None else clock()
        document, registry = read_registry(root)
        entries = read_artifacts(root)
        if any(item.model_version == version for item in registry.entries):
            raise ReleaseRefused(
                f"{version} was released before; a model is released once, and newer results "
                "do not refresh it (use rollback to make it active again)")
        registry = registry.register(
            model.candidate(digest, stage.dataset.digest, code_version), at=at, actor=approver
        ).record_evaluation(version, model.evidence, at=at, actor=approver).promote(
            version, at=at, approved_by=approver, reason=why)
        entry = {"name": name, "file": f"{name}.json", "kind": RELEASED_KIND, "sha256": digest,
                 "bytes": len(data)}
        manifest = _pretty({"schema_version": 1, "artifacts": [
            *(item for item in entries if item["name"] != name), entry]})
        _require_size(MANIFEST, manifest, MANIFEST_BYTES)
        monitoring = monitoring_file(document, registry=registry.to_dict())
        folder = root / DIRECTORY
        folder.mkdir(mode=0o700, exist_ok=True)
        _replace(folder / f"{name}.json", data, limit)
        _replace(folder / MANIFEST, manifest, MANIFEST_BYTES)
        _write_registry(root, monitoring)
    return {
        "stage": "release",
        "provider": provider,
        "artifact": name,
        "artifact_sha256": digest,
        "artifact_bytes": len(data),
        "manifest_sha256": sha256(manifest),
        "model_version": version,
        "report_digest": evidence.report_digest,
        "registration_digest": evidence.registration.digest,
        "dataset_digest": stage.dataset.digest,
        "state_as_of": model.state_as_of.isoformat(),
        "registry_digest": registry.digest,
        "registry_entries": len(registry.entries),
    }


def rollback(root: Path, to: str, *, approved_by: str | None, reason: str | None,
             now: datetime, clock: Callable[[], datetime] | None = None) -> dict[str, Any]:
    """Re-activate the earlier promoted artifact named ``to``; ``clock`` as in ``release``."""
    approver, why = _approval(approved_by, reason)
    with _locked(root):
        at = now if clock is None else clock()
        document, registry = read_registry(root)
        entry = next((item for item in read_artifacts(root) if item["name"] == to), None)
        if entry is None:
            raise ReleaseRefused(f"no artifact named {to} in the manifest")
        version = next((item.candidate.model_version for item in registry.entries
                        if item.candidate is not None
                        and item.candidate.artifact_sha256 == entry["sha256"]), None)
        if version is None:
            raise ReleaseRefused(f"artifact {to} is not in the model registry")
        data = _read(root, [DIRECTORY, entry["file"]], entry["bytes"])
        if data is None or sha256(data) != entry["sha256"]:
            raise ReleaseRefused(f"the file of artifact {to} is missing or changed")
        registry = registry.rollback(version, at=at, approved_by=approver, reason=why)
        _write_registry(root, monitoring_file(document, registry=registry.to_dict()))
    return {
        "stage": "rollback",
        "artifact": to,
        "artifact_sha256": entry["sha256"],
        "model_version": version,
        "registry_digest": registry.digest,
        "registry_entries": len(registry.entries),
    }


def _now() -> datetime:
    return datetime.now(timezone.utc)


REFUSALS = (
    ReleaseRefused,
    PromotionRefused,
    PrivateOutputRefused,
    HoldoutStageRefused,
    LedgerCorrupted,
    DataGateBlocked,
)


def main(argv: list[str] | None = None) -> int:
    from tennis_api.ingestion.enwiki_dataset import DatasetRefused, build
    from tennis_api.ingestion.manifest import read_manifest

    parser = argparse.ArgumentParser(
        prog="python -m web_interface.release", description=(__doc__ or "").splitlines()[0])
    parser.add_argument("stage", choices=("plan", "release", "rollback"))
    parser.add_argument("--pool-root", type=Path, required=True, help="the app's pool directory")
    evidence = ("registration", "raw_root", "manifest", "ledger", "holdout", "development")
    parser.add_argument("--registration", type=Path, help="the holdout's registration file")
    parser.add_argument("--raw-root", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--ledger", type=Path, help="private evaluation ledger")
    parser.add_argument("--anchor", help="the holdout's ledger_tip_after_claim")
    parser.add_argument("--holdout", type=Path, help="report folder of the holdout run")
    parser.add_argument("--development", type=Path, help="report folder of the development run")
    parser.add_argument("--provider", help="the registered model to release (release only)")
    parser.add_argument("--to", help="the earlier artifact to re-activate (rollback only)")
    parser.add_argument("--approved-by")
    parser.add_argument("--reason")
    parser.add_argument("--code-version", default="unversioned")
    args = parser.parse_args(argv)
    if args.stage != "rollback" and any(getattr(args, name) is None for name in evidence):
        parser.error("plan and release need " + ", ".join(
            "--" + name.replace("_", "-") for name in evidence))
    if (args.stage == "release") != (args.provider is not None):
        parser.error("--provider is required by the release stage and refused by the others")
    if (args.stage == "rollback") != (args.to is not None):
        parser.error("--to is required by the rollback stage and refused by the others")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    try:
        root = require_pool_root(args.pool_root)
        if args.stage != "plan":
            _approval(args.approved_by, args.reason)  # before the dataset is built
        if args.stage == "rollback":
            summary = rollback(root, args.to, approved_by=args.approved_by, reason=args.reason,
                               now=now, clock=_now)
        else:
            ledger_path = args.ledger.resolve()
            for path in (args.registration, ledger_path, args.holdout, args.development):
                require_private_output(path)
            file = RegistrationFile.load(args.registration)
            stage = prepare_stage(
                file, build(read_manifest(args.manifest), args.raw_root).dataset,
                default_catalog(file.candidates), policy=load_policy(POLICY), as_of=now.date())
            ledger = EvaluationLedger(ledger_path, anchor=args.anchor)
            if args.stage == "plan":
                summary = plan(stage, ledger, args.holdout, args.development, root)
            else:
                summary = release(
                    stage, ledger, args.holdout, args.development, root, args.provider,
                    approved_by=args.approved_by, reason=args.reason,
                    code_version=args.code_version, now=now, clock=_now)
    except (*REFUSALS, DatasetRefused) as error:
        print(error, file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
