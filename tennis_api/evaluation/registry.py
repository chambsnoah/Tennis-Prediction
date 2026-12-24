"""Pre-registered thresholds and the append-only evaluation ledger.

Thresholds, candidates and evaluation configuration are registered for one
dataset digest before the frozen holdout is touched. The ledger is a
hash-chained JSON Lines file: editing an entry, or removing one that later
entries follow, breaks the chain and every later read fails. Removing trailing
entries leaves a valid prefix, so callers that need truncation detection record
``tip()`` outside the ledger and pass it back as ``anchor``.

Holdout access is counted per holdout identity (source and holdout seasons),
not per dataset digest, so changing unrelated records cannot reset it. The
first claim consumes the holdout; another is refused unless the caller records
a reason, and its report is then marked contaminated. Every read-decide-append
sequence holds an exclusive lock on a sibling ``.lock`` file (POSIX ``flock``).
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
import fcntl
import json
import math
import os
from pathlib import Path
from types import MappingProxyType
from typing import Any, Iterator, Mapping

from tennis_api.evaluation.data import digest_json

LEDGER_SCHEMA_VERSION = 1
_GENESIS = "0" * 64


class HoldoutRefused(PermissionError):
    """The frozen holdout may not be evaluated under these conditions."""


class LedgerCorrupted(ValueError):
    """The ledger's hash chain or schema does not verify."""


@dataclass(frozen=True)
class EvaluationThresholds:
    """Minimum coverage, calibration and non-regression gates.

    Coverage is predicted matches over eligible matches in a fold. Calibration
    uses the expected calibration error and calibration-in-the-large. Every
    candidate other than ``baseline`` must not regress log loss or Brier score
    against the baseline by more than the stated tolerances. Cohorts with fewer
    than ``min_cohort_matches`` are flagged as low-sample, not gated.
    """

    min_coverage: float = 0.95
    min_fold_matches: int = 200
    min_cohort_matches: int = 30
    max_ece: float = 0.05
    max_calibration_in_the_large: float = 0.03
    max_log_loss_regression: float = 0.0
    max_brier_regression: float = 0.0
    baseline: str = "ranking_baseline"

    def __post_init__(self) -> None:
        values = (
            self.min_coverage,
            self.max_ece,
            self.max_calibration_in_the_large,
            self.max_log_loss_regression,
            self.max_brier_regression,
        )
        if not all(math.isfinite(value) and value >= 0 for value in values):
            raise ValueError("thresholds must be finite and non-negative")
        if self.min_coverage > 1 or self.min_fold_matches < 1 or self.min_cohort_matches < 1:
            raise ValueError("coverage must be at most 1 and sample minimums positive")
        if not self.baseline.strip():
            raise ValueError("a baseline provider name is required")

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_coverage": self.min_coverage,
            "min_fold_matches": self.min_fold_matches,
            "min_cohort_matches": self.min_cohort_matches,
            "max_ece": self.max_ece,
            "max_calibration_in_the_large": self.max_calibration_in_the_large,
            "max_log_loss_regression": self.max_log_loss_regression,
            "max_brier_regression": self.max_brier_regression,
            "baseline": self.baseline,
        }


@dataclass(frozen=True)
class Registration:
    """What a holdout run is allowed to evaluate, fixed before it runs."""

    registration_id: str
    dataset_digest: str
    holdout_key: str
    policy_version: str
    candidates: tuple[str, ...]
    config_digest: str
    thresholds: EvaluationThresholds
    registered_at: datetime
    candidate_configs: Mapping[str, str] = field(default_factory=dict)
    """``config_digest`` of each candidate factory that declares one.

    Empty means unbound, as for registrations made before this field existed:
    the digest then omits the key (so older ledger entries still match), and a
    holdout run against it is allowed but marked ``candidate_configs_bound:
    false`` in its lineage and ledger record."""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "candidate_configs", MappingProxyType(dict(sorted(self.candidate_configs.items())))
        )
        if not self.registration_id.strip() or not self.holdout_key.strip():
            raise ValueError("registration_id and holdout_key are required")
        if any(not name.strip() for name in self.candidates):
            raise ValueError("candidate names must not be blank")
        if self.registered_at.tzinfo is None or self.registered_at.utcoffset() is None:
            raise ValueError("registered_at must be timezone-aware")
        if len(set(self.candidates)) != len(self.candidates) or not self.candidates:
            raise ValueError("candidates must be unique and non-empty")
        if self.thresholds.baseline not in self.candidates:
            raise ValueError("the threshold baseline must be a registered candidate")
        if not set(self.candidate_configs) <= set(self.candidates):
            raise ValueError("candidate configurations must name registered candidates")

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "registration_id": self.registration_id,
            "dataset_digest": self.dataset_digest,
            "holdout_key": self.holdout_key,
            "policy_version": self.policy_version,
            "candidates": sorted(self.candidates),
            "config_digest": self.config_digest,
            "thresholds": self.thresholds.to_dict(),
            "registered_at": self.registered_at.isoformat(),
        }
        if self.candidate_configs:
            # Omitted when empty so pre-existing registrations keep their digest.
            payload["candidate_configs"] = dict(self.candidate_configs)
        return payload

    @property
    def digest(self) -> str:
        return digest_json(self.to_dict())


@dataclass(frozen=True)
class HoldoutAccess:
    """``ledger_tip`` is the claim's entry hash: keep it outside the ledger and
    pass it as ``anchor`` later, so truncating the claim away is detected."""

    contaminated: bool
    prior_accesses: int
    override_reason: str | None
    ledger_tip: str


@dataclass
class EvaluationLedger:
    """Append-only, hash-chained record of registrations and runs.

    The caller chooses the path; keep it outside the repository with the
    other private run artifacts. Entries hold digests and lineage, never data.
    ``anchor``, when given, is an entry hash recorded elsewhere (``tip()`` after
    a holdout claim); a ledger that no longer contains it fails verification.
    """

    path: Path
    anchor: str | None = None

    def entries(self) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        previous = _GENESIS
        lines = self.path.read_text(encoding="utf-8").splitlines() if self.path.exists() else []
        for number, line in enumerate(lines, 1):
            try:
                entry = json.loads(line)
            except json.JSONDecodeError as exc:
                raise LedgerCorrupted(f"ledger line {number} is not JSON") from exc
            if not isinstance(entry, dict):
                raise LedgerCorrupted(f"ledger line {number} is not an object")
            body = {key: value for key, value in entry.items() if key != "entry_hash"}
            if (
                entry.get("schema_version") != LEDGER_SCHEMA_VERSION
                or entry.get("previous_hash") != previous
                or entry.get("entry_hash") != digest_json(body)
            ):
                raise LedgerCorrupted(f"ledger line {number} breaks the hash chain")
            previous = entry["entry_hash"]
            entries.append(entry)
        if self.anchor is not None and self.anchor not in {
            _GENESIS,  # the tip of an empty ledger anchors the empty prefix
            *(entry["entry_hash"] for entry in entries),
        }:
            raise LedgerCorrupted("ledger no longer contains its anchor; it was truncated or replaced")
        return entries

    def tip(self) -> str:
        """Hash of the last entry; record it outside the ledger to detect truncation."""
        entries = self.entries()
        return entries[-1]["entry_hash"] if entries else _GENESIS

    @property
    def lock_path(self) -> Path:
        """Beside the real file, so a ledger opened through a symlink shares it."""
        path = self.path.resolve()
        return path.with_name(path.name + ".lock")

    @contextmanager
    def _transaction(self) -> Iterator[list[dict[str, Any]]]:
        """Hold an exclusive lock from reading the chain until the append completes."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield self.entries()
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Keep every other writer out while the caller acts on what it reads
        here. Reading is allowed inside; registering or claiming would deadlock."""
        with self._transaction():
            yield

    @staticmethod
    def _entry(
        entries: list[dict[str, Any]], kind: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        """The entry ``_append`` writes after ``entries``, with its hash."""
        body = {
            **payload,
            "schema_version": LEDGER_SCHEMA_VERSION,
            "kind": kind,
            "previous_hash": entries[-1]["entry_hash"] if entries else _GENESIS,
        }
        return {**body, "entry_hash": digest_json(body)}

    def _append(
        self, entries: list[dict[str, Any]], kind: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Append under the caller's lock; a line cut short is removed again, so
        a full disk cannot leave a torn line that breaks the whole chain. A valid
        last entry missing only its newline is kept, and ended before this one."""
        entry = self._entry(entries, kind, payload)
        line = (json.dumps(entry, sort_keys=True) + "\n").encode("utf-8")
        if entries and not self.path.read_bytes().endswith(b"\n"):
            line = b"\n" + line
        with self.path.open("ab", buffering=0) as handle:
            start = os.fstat(handle.fileno()).st_size
            try:
                written = 0
                while written < len(line):
                    written += handle.write(line[written:])
            except BaseException as error:
                try:
                    if os.fstat(handle.fileno()).st_size < start + len(line):
                        os.ftruncate(handle.fileno(), start)
                        os.fsync(handle.fileno())  # the removal must survive a crash too
                except OSError as failure:  # never replace the append's own error
                    error.add_note(
                        f"removing the partial line from {self.path} failed too ({failure}); if the "
                        f"ledger is now reported corrupted, cut it back to {start} bytes"
                    )
                raise
            os.fsync(handle.fileno())
        return entry

    @staticmethod
    def _claims(entries: list[dict[str, Any]], holdout_key: str) -> list[dict[str, Any]]:
        return [
            entry
            for entry in entries
            if entry["kind"] == "holdout_claim" and entry["holdout_key"] == holdout_key
        ]

    def holdout_claims(self, holdout_key: str) -> list[dict[str, Any]]:
        """Every recorded attempt to evaluate this holdout, whatever the dataset digest."""
        return self._claims(self.entries(), holdout_key)

    def register(self, registration: Registration) -> None:
        """Record thresholds; refused once that holdout was evaluated."""
        with self._transaction() as entries:
            if self._claims(entries, registration.holdout_key):
                raise HoldoutRefused(
                    "thresholds cannot be registered after the holdout was evaluated"
                )
            if any(
                entry["kind"] == "registration"
                and entry["registration"]["registration_id"] == registration.registration_id
                for entry in entries
            ):
                raise ValueError("registration_id already used; registrations are immutable")
            self._append(
                entries,
                "registration",
                {"registration": registration.to_dict(), "registration_digest": registration.digest},
            )

    @staticmethod
    def _require_registration(
        entries: list[dict[str, Any]], registration: Registration, at: datetime
    ) -> None:
        for entry in entries:
            if (
                entry["kind"] == "registration"
                and entry["registration_digest"] == registration.digest
            ):
                if registration.registered_at > at:
                    raise HoldoutRefused("registration is dated after this run")
                return
        raise HoldoutRefused("register thresholds in the ledger before the holdout")

    def claim_holdout(
        self, registration: Registration, at: datetime, override_reason: str | None
    ) -> HoldoutAccess:
        """Record this holdout access before any holdout outcome is read.

        The first claim for a holdout is clean. Later claims are refused unless
        a reason is given; they are recorded as contaminated. A claim is
        written even if the run then fails, so a crash cannot reset the count.
        Counting, deciding and appending happen under one lock.
        """
        reason = (override_reason or "").strip() or None
        with self._transaction() as entries:
            self._require_registration(entries, registration, at)
            prior = len(self._claims(entries, registration.holdout_key))
            if prior and reason is None:
                raise HoldoutRefused(
                    "the holdout was already evaluated; repeated selection or tuning on it "
                    "is forbidden (pass an override reason to record a contaminated rerun)"
                )
            entry = self._append(
                entries,
                "holdout_claim",
                {
                    "holdout_key": registration.holdout_key,
                    "dataset_digest": registration.dataset_digest,
                    "registration_digest": registration.digest,
                    "claimed_at": at.isoformat(),
                    "contaminated": bool(prior),
                    "prior_accesses": prior,
                    "override_reason": reason,
                },
            )
        return HoldoutAccess(
            contaminated=bool(prior),
            prior_accesses=prior,
            override_reason=reason,
            ledger_tip=entry["entry_hash"],
        )

    def record_run(self, kind: str, lineage: Mapping[str, Any], details: Mapping[str, Any]) -> None:
        """Append a run's lineage; ``details`` is stored under its own key."""
        if kind not in ("development_run", "holdout_run"):
            raise ValueError("unknown run kind")
        with self._transaction() as entries:
            self._append(entries, kind, {"lineage": dict(lineage), "details": dict(details)})
