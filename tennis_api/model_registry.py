"""Versioned model promotion and rollback, gated on chronological evaluation.

The registry is an append-only list of entries: a candidate is registered with
its training cutoff and training-data digest, chronological evaluation
evidence from the harness is recorded against it, and a named person promotes
it or rolls back to an earlier promoted version. Every entry is replayed and
checked when the registry is built, so a registry that breaks a rule cannot
exist.

Promotion requires:

* training inputs marked verified (nothing learns from unverified inputs);
* a holdout evaluation whose test window starts strictly after the training
  cutoff, that passed the registered thresholds and was not contaminated;
* evidence recorded before the promotion, and an explicit approver and reason.

Nothing here trains, retrains or promotes on its own: each step is a call with
an approver. Rolling back re-activates an earlier promoted version and keeps the
whole history.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from tennis_api.models.canonical import Contract

HOLDOUT_RUN = "holdout_run"


@dataclass(frozen=True, kw_only=True)
class ModelCandidate(Contract):
    model_version: str
    artifact_sha256: str
    trained_through: datetime
    training_data_digest: str
    training_inputs_verified: bool
    code_version: str


@dataclass(frozen=True, kw_only=True)
class ChronologicalEvidence(Contract):
    """Summary of one harness evaluation of a candidate (the report is kept elsewhere)."""

    evaluation_digest: str
    registration_digest: str
    kind: str
    test_start: datetime
    test_end: datetime
    matches: int
    log_loss: float
    brier: float
    baseline: str
    baseline_log_loss: float
    thresholds_passed: bool
    holdout_contaminated: bool

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.test_end < self.test_start or self.matches < 0:
            raise ValueError("Invalid evaluation window")


class RegistryAction(str, Enum):
    REGISTER = "register"
    EVALUATE = "evaluate"
    PROMOTE = "promote"
    ROLLBACK = "rollback"


@dataclass(frozen=True, kw_only=True)
class RegistryEntry(Contract):
    action: RegistryAction
    at: datetime
    model_version: str
    actor: str
    reason: str | None = None
    candidate: ModelCandidate | None = None
    evidence: ChronologicalEvidence | None = None


class PromotionRefused(ValueError):
    """The registry rules forbid this step."""


@dataclass(frozen=True)
class _State:
    candidates: dict[str, ModelCandidate]
    evidence: dict[str, list[tuple[datetime, ChronologicalEvidence]]]
    promoted: dict[str, ChronologicalEvidence]
    active: str | None


def _promotion_evidence(state: _State, version: str, at: datetime,
                        ) -> ChronologicalEvidence:
    candidate = state.candidates.get(version)
    if candidate is None:
        raise PromotionRefused("Unregistered model version")
    if not candidate.training_inputs_verified:
        raise PromotionRefused("Training inputs are not verified")
    for recorded, item in reversed(state.evidence.get(version, [])):
        if (item.kind == HOLDOUT_RUN and item.thresholds_passed
                and not item.holdout_contaminated
                and item.test_start > candidate.trained_through
                and item.test_end <= recorded <= at):
            return item
    raise PromotionRefused("No passing, uncontaminated holdout evaluation after the "
                           "training cutoff")


def _apply(state: _State, entry: RegistryEntry) -> _State:
    version = entry.model_version
    candidates = dict(state.candidates)
    evidence = {k: list(v) for k, v in state.evidence.items()}
    promoted = dict(state.promoted)
    active = state.active
    if entry.action is RegistryAction.REGISTER:
        if entry.candidate is None or entry.evidence is not None:
            raise PromotionRefused("Registration carries exactly the candidate")
        if entry.candidate.model_version != version or version in candidates:
            raise PromotionRefused("Model versions are registered once")
        if entry.candidate.trained_through > entry.at:
            raise PromotionRefused("Training cutoff after registration")
        candidates[version] = entry.candidate
    elif entry.action is RegistryAction.EVALUATE:
        if entry.evidence is None or entry.candidate is not None:
            raise PromotionRefused("Evaluation carries exactly the evidence")
        if version not in candidates:
            raise PromotionRefused("Unregistered model version")
        if entry.evidence.test_end > entry.at:
            raise PromotionRefused("Evaluation window ends after it was recorded")
        evidence.setdefault(version, []).append((entry.at, entry.evidence))
    elif entry.action is RegistryAction.PROMOTE:
        if entry.candidate is not None or entry.evidence is not None or not entry.reason:
            raise PromotionRefused("Promotion needs an approver and a reason only")
        if version == active:
            raise PromotionRefused("Already active")
        promoted[version] = _promotion_evidence(state, version, entry.at)
        active = version
    else:
        if entry.candidate is not None or entry.evidence is not None or not entry.reason:
            raise PromotionRefused("Rollback needs an approver and a reason only")
        if version not in promoted or version == active:
            raise PromotionRefused("Roll back only to an earlier promoted version")
        active = version
    return _State(candidates, evidence, promoted, active)


@dataclass(frozen=True, kw_only=True)
class ModelRegistry(Contract):
    entries: tuple[RegistryEntry, ...] = ()

    def __post_init__(self) -> None:
        super().__post_init__()
        self._replay(None)

    def _replay(self, at: datetime | None) -> _State:
        state = _State({}, {}, {}, None)
        previous: datetime | None = None
        for entry in self.entries:
            if previous is not None and entry.at < previous:
                raise PromotionRefused("Registry entries must be in time order")
            previous = entry.at
            if at is not None and entry.at >= at:
                break
            state = _apply(state, entry)
        return state

    def _add(self, entry: RegistryEntry) -> ModelRegistry:
        return ModelRegistry(entries=self.entries + (entry,))

    @property
    def digest(self) -> str:
        text = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def register(self, candidate: ModelCandidate, *, at: datetime, actor: str) -> ModelRegistry:
        return self._add(RegistryEntry(action=RegistryAction.REGISTER, at=at,
                                       model_version=candidate.model_version, actor=actor,
                                       candidate=candidate))

    def record_evaluation(self, model_version: str, evidence: ChronologicalEvidence, *,
                          at: datetime, actor: str) -> ModelRegistry:
        return self._add(RegistryEntry(action=RegistryAction.EVALUATE, at=at,
                                       model_version=model_version, actor=actor,
                                       evidence=evidence))

    def promote(self, model_version: str, *, at: datetime, approved_by: str,
                reason: str) -> ModelRegistry:
        return self._add(RegistryEntry(action=RegistryAction.PROMOTE, at=at,
                                       model_version=model_version, actor=approved_by,
                                       reason=reason))

    def rollback(self, model_version: str, *, at: datetime, approved_by: str,
                 reason: str) -> ModelRegistry:
        return self._add(RegistryEntry(action=RegistryAction.ROLLBACK, at=at,
                                       model_version=model_version, actor=approved_by,
                                       reason=reason))

    def active(self, at: datetime | None = None) -> str | None:
        """The active version strictly before ``at`` (all entries when omitted)."""
        return self._replay(at).active

    def active_candidate(self, at: datetime | None = None) -> ModelCandidate | None:
        """The active version's registration, or ``None`` before any promotion."""
        state = self._replay(at)
        return state.candidates[state.active] if state.active is not None else None

    def active_since(self, at: datetime | None = None) -> datetime | None:
        """When the active version was last promoted or rolled back to, strictly before ``at``."""
        return next((entry.at for entry in reversed(self.entries)
                     if entry.action in (RegistryAction.PROMOTE, RegistryAction.ROLLBACK)
                     and (at is None or entry.at < at)), None)

    def reference(self, model_version: str,
                  at: datetime | None = None) -> ChronologicalEvidence | None:
        """The evaluation a version was promoted on, strictly before ``at`` (all
        entries when omitted): the drift monitor's reference."""
        return self._replay(at).promoted.get(model_version)

    def summary(self, at: datetime | None = None) -> dict[str, object]:
        state = self._replay(at)
        reference = state.promoted.get(state.active) if state.active else None
        return {
            "active": state.active,
            "reference": reference.to_dict() if reference else None,
            "versions": sorted(state.candidates),
            "promoted": sorted(state.promoted),
            "entries": [{"action": e.action.value, "at": e.at.isoformat(),
                         "model_version": e.model_version, "actor": e.actor,
                         "reason": e.reason}
                        for e in self.entries if at is None or e.at < at],
            "digest": self.digest,
        }
