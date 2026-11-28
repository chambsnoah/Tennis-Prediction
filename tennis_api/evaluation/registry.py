"""Pre-registered thresholds and the append-only evaluation ledger.

Thresholds, candidates and evaluation configuration are registered for one
dataset digest before the frozen holdout is touched. The ledger is a
hash-chained JSON Lines file; editing or removing an earlier entry breaks the
chain and every later read fails. The first holdout run consumes that holdout;
another run is refused unless the caller records a reason, and its report is
then marked contaminated.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import json
import math
from pathlib import Path
from typing import Any, Mapping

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
    policy_version: str
    candidates: tuple[str, ...]
    config_digest: str
    thresholds: EvaluationThresholds
    registered_at: datetime

    def __post_init__(self) -> None:
        if not self.registration_id.strip():
            raise ValueError("registration_id is required")
        if self.registered_at.tzinfo is None or self.registered_at.utcoffset() is None:
            raise ValueError("registered_at must be timezone-aware")
        if len(set(self.candidates)) != len(self.candidates) or not self.candidates:
            raise ValueError("candidates must be unique and non-empty")
        if self.thresholds.baseline not in self.candidates:
            raise ValueError("the threshold baseline must be a registered candidate")

    def to_dict(self) -> dict[str, Any]:
        return {
            "registration_id": self.registration_id,
            "dataset_digest": self.dataset_digest,
            "policy_version": self.policy_version,
            "candidates": sorted(self.candidates),
            "config_digest": self.config_digest,
            "thresholds": self.thresholds.to_dict(),
            "registered_at": self.registered_at.isoformat(),
        }

    @property
    def digest(self) -> str:
        return digest_json(self.to_dict())


@dataclass(frozen=True)
class HoldoutAccess:
    contaminated: bool
    prior_accesses: int
    override_reason: str | None


@dataclass
class EvaluationLedger:
    """Append-only, hash-chained record of registrations and runs.

    The caller chooses the path; keep it outside the repository with the
    other private run artifacts. Entries hold digests and lineage, never data.
    """

    path: Path

    def entries(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        entries: list[dict[str, Any]] = []
        previous = _GENESIS
        for number, line in enumerate(
            self.path.read_text(encoding="utf-8").splitlines(), 1
        ):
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
        return entries

    def _append(self, kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        entries = self.entries()
        body = {
            "schema_version": LEDGER_SCHEMA_VERSION,
            "kind": kind,
            "previous_hash": entries[-1]["entry_hash"] if entries else _GENESIS,
            **payload,
        }
        entry = {**body, "entry_hash": digest_json(body)}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True) + "\n")
        return entry

    def holdout_claims(self, dataset_digest: str) -> list[dict[str, Any]]:
        """Every recorded attempt to evaluate this dataset's holdout."""
        return [
            entry
            for entry in self.entries()
            if entry["kind"] == "holdout_claim" and entry["dataset_digest"] == dataset_digest
        ]

    def register(self, registration: Registration) -> None:
        """Record thresholds; refused once that dataset's holdout was evaluated."""
        if self.holdout_claims(registration.dataset_digest):
            raise HoldoutRefused(
                "thresholds cannot be registered after the holdout was evaluated"
            )
        if any(
            entry["kind"] == "registration"
            and entry["registration"]["registration_id"] == registration.registration_id
            for entry in self.entries()
        ):
            raise ValueError("registration_id already used; registrations are immutable")
        self._append(
            "registration",
            {"registration": registration.to_dict(), "registration_digest": registration.digest},
        )

    def require_registration(self, registration: Registration, at: datetime) -> None:
        for entry in self.entries():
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

        The first claim for a dataset is clean. Later claims are refused unless
        a reason is given; they are recorded as contaminated. A claim is
        written even if the run then fails, so a crash cannot reset the count.
        """
        self.require_registration(registration, at)
        prior = len(self.holdout_claims(registration.dataset_digest))
        reason = override_reason.strip() if override_reason else None
        if prior and reason is None:
            raise HoldoutRefused(
                "the holdout was already evaluated; repeated selection or tuning on it "
                "is forbidden (pass an override reason to record a contaminated rerun)"
            )
        access = HoldoutAccess(contaminated=bool(prior), prior_accesses=prior, override_reason=reason)
        self._append(
            "holdout_claim",
            {
                "dataset_digest": registration.dataset_digest,
                "registration_digest": registration.digest,
                "claimed_at": at.isoformat(),
                "contaminated": access.contaminated,
                "prior_accesses": prior,
                "override_reason": reason,
            },
        )
        return access

    def record_run(self, kind: str, lineage: Mapping[str, Any], extra: Mapping[str, Any]) -> None:
        if kind not in ("development_run", "holdout_run"):
            raise ValueError("unknown run kind")
        self._append(kind, {"lineage": dict(lineage), **extra})
