"""Register thresholds and run the frozen holdout once, privately (#95, #103).

``python -m tennis_api.evaluation.holdout_run STAGE --registration F
--raw-root R --manifest M --ledger L [--anchor TIP] [--out O]`` builds the
enwiki dataset as the development runner does, checks it and the code against
an owner-supplied registration file ``F``, and then, by ``STAGE``:

``plan``
    shows what would be registered and claimed: the registration's digests,
    the holdout key, the candidates and the ledger's state. It writes nothing,
    not even the ledger's lock file.
``register``
    records the ``Registration`` in the private ledger ``L``, bound to the
    dataset digest, the holdout key, the policy version, the evaluation
    configuration and each candidate's ``config_digest``, and dated now.
    Registrations are immutable: a ``registration_id`` already in the ledger
    is refused.
``run``
    reads that registration back from ``L``, refuses unless it still matches
    the file, the dataset and the code exactly, refuses if the holdout was
    ever claimed, and then runs ``evaluate_holdout`` once with no override
    reason, so the claim it writes is the clean first one or none at all. The
    report goes to ``O`` (see below), and the claim's ledger tip is printed.
``receipt``
    needs only ``F`` and ``L``: it lists the claims and holdout runs recorded
    for the registration's holdout, each claim's entry hash being its
    ``ledger_tip_after_claim``. It reads no outcome and writes nothing, so a
    tip whose printout was lost is recovered from the ledger itself.

``L`` is resolved once, so every name for it, symlinks included, shares one
``.lock`` beside the real file (hard links still do not).

The registration file is JSON, kept privately like the ledger::

    {
     "schema_version": 1,
     "registration_id": "enwiki-holdout-2025",
     "dataset_digest": "<run.json dataset_digest of the development run>",
     "candidates": {"<provider>": "<its config_digest>", ...},
     "thresholds": {<every EvaluationThresholds field>},
     "evaluation_config": {<EvaluationConfig fields to change; optional>}
    }

Every threshold must be given, so no default is registered by omission, and
every candidate is pinned to the ``config_digest`` the development run
recorded (``development.json``, ``lineage.candidate_configs``). Candidate
names are the development runner's providers with their default settings.

No stage accepts an override reason: once a claim for the holdout exists,
``plan``, ``register`` and ``run`` all refuse, so this command never writes a
second, contaminated claim.

``O`` is held to the development runner's rules: outside the repository or
under its ignored ``cache/`` folder, with a private parent, new or empty, and
apart from the ledger and its ``.lock``. All of them, and the registration
file's and ledger's privacy, are checked before the dataset is built, so a
refusal never reaches the claim. ``O``'s parent must be a folder or not
exist yet, and the run's staging folder beside ``O`` is made before the claim;
it is renamed to ``O`` once complete. After the claim the evaluated report and
its predictions are written there first, then the reports derived from them.
Because the holdout cannot be run again, a run that fails after its claim
keeps that folder and names it, with the ledger tip, in the error. Space for
the checkpoint is reserved there before the claim, and space for the ledger's
two entries beside the ledger, so a full disk refuses the run instead of
losing its result. Each reserve is released just before its space is used, so
another program filling the disk at that moment, or the disk itself failing,
can still lose what was not written; the two checkpoint files are written
independently. Every file and folder is synced before success is reported.
The checkpoint is saved as soon as the evaluation is finished, before the run
is recorded in the ledger; a failure between the claim and that moment loses
the evaluation, which exists only in memory. A failure inside
``evaluate_holdout`` after its claim keeps the folder with ``claim.json``, the
claim's receipt, beside whatever was saved. The files are:

``holdout.json``
    the full holdout ``EvaluationReport`` (no match-level prediction).
``predictions.json``
    each provider's ``[match_id, probability, outcome]`` rows, the private
    checkpoint the comparison can be recomputed from, together with the
    pinned dataset (rebuilt from ``R`` and ``M``) for the events it clusters by.
``metrics.json``
    per provider: coverage, log loss, Brier score, accuracy, ECE,
    calibration-in-the-large and the reliability curve, with 95% bootstrap
    intervals that resample whole events.
``comparison.json``
    each provider against each registered baseline on the matches both
    predicted: log loss and Brier score of both, and their mean per-match
    difference with an event-clustered standard error and 95% interval.
``thresholds.json``
    the registered thresholds and each provider's result against them.
``run.json``
    digests and counts only, ``ledger_tip_after_claim``, and the SHA-256 of
    each file above (also printed).

Standard output carries digests, counts, names and the ledger tip, never a
metric. Publishing the tip or anything else stays with the owner.
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field, fields
from datetime import date, datetime, timezone
import importlib
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import uuid
from typing import Any, Mapping, Sequence

from tennis_api.evaluation.candidates import CandidateUnavailable
from tennis_api.evaluation.data import (
    DataGateBlocked,
    EvaluationDataset,
    SeasonSplits,
    digest_json,
    holdout_key,
    prepare,
    require_data_permission,
)
from tennis_api.evaluation.enwiki_run import (
    POLICY,
    REPOSITORY,
    PrivateOutputRefused,
    _write,
    default_plan,
    require_fresh_output,
    require_private_output,
    require_private_staging,
    require_separate_ledger,
)
from tennis_api.evaluation.harness import (
    EvaluationConfig,
    EvaluationReport,
    ProviderFactory,
    candidate_configs,
    evaluate_holdout,
)
from tennis_api.evaluation.metrics import brier_score, log_loss
from tennis_api.evaluation.registry import (
    EvaluationLedger,
    EvaluationThresholds,
    HoldoutRefused,
    LedgerCorrupted,
    Registration,
)
from tennis_api.evaluation.reports import BASELINE_NAMES
from tennis_api.source_policy import load_policy

REGISTRATION_SCHEMA_VERSION = 1
BOOSTED_NAMES = frozenset({"boosted_tree", "boosted_calibrated", "blend", "blend_calibrated"})
"""Candidates that need the ``ml`` extra (XGBoost)."""
_Z95 = 1.959963984540054
_REPORT_BYTES = 16 << 20
"""Space reserved for the report besides its reliability bins."""
_PREDICTIONS_BYTES = 1 << 20
"""Space reserved for the predictions file besides its rows."""
_BIN_BYTES = 512
"""Space reserved for one reliability bin of one metric summary."""
_SUMMARIES = 64
"""More metric summaries than a provider has, its event levels not counted."""
_LEDGER_BYTES = 1 << 20
"""Space reserved beside the ledger for each of the claim and run entries."""


class HoldoutStageRefused(ValueError):
    """The registration file, dataset, code or ledger do not allow this stage."""


def _require_number(name: str, value: Any, kind: type) -> Any:
    # ``bool`` is an ``int`` in Python; a threshold or count is never a flag.
    if isinstance(value, bool) or not isinstance(value, (int, float) if kind is float else kind):
        raise HoldoutStageRefused(f"{name} must be {kind.__name__}")
    return float(value) if kind is float else value


def _typed(name: str, value: Any, default: Any) -> Any:
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise HoldoutStageRefused(f"{name} must be true or false")
        return value
    if isinstance(default, str):
        if not isinstance(value, str):
            raise HoldoutStageRefused(f"{name} must be a string")
        return value
    return _require_number(name, value, type(default))


def _exact_keys(
    name: str, payload: Any, required: set[str], optional: frozenset[str] | set[str] = frozenset()
) -> None:
    if not isinstance(payload, dict):
        raise HoldoutStageRefused(f"{name} must be a JSON object")
    missing, unknown = required - set(payload), set(payload) - required - optional
    if missing or unknown:
        raise HoldoutStageRefused(
            f"{name}: missing {sorted(missing)}, unknown {sorted(unknown)}"
        )


@dataclass(frozen=True)
class RegistrationFile:
    """The owner's decisions: thresholds, candidates and what they bind to."""

    registration_id: str
    dataset_digest: str
    candidate_configs: Mapping[str, str]
    """Each candidate's pinned ``config_digest``; its keys are the candidates."""
    thresholds: EvaluationThresholds
    config: EvaluationConfig

    @property
    def candidates(self) -> tuple[str, ...]:
        return tuple(sorted(self.candidate_configs))

    @classmethod
    def from_dict(cls, payload: Any) -> RegistrationFile:
        top = {"schema_version", "registration_id", "dataset_digest", "candidates", "thresholds"}
        _exact_keys("registration file", payload, top, {"evaluation_config"})
        if payload["schema_version"] != REGISTRATION_SCHEMA_VERSION:
            raise HoldoutStageRefused(
                f"registration file schema_version must be {REGISTRATION_SCHEMA_VERSION}"
            )
        for key in ("registration_id", "dataset_digest"):
            if not isinstance(payload[key], str) or not payload[key].strip():
                raise HoldoutStageRefused(f"{key} must be a non-blank string")
        candidates = payload["candidates"]
        if (
            not isinstance(candidates, dict)
            or not candidates
            or not all(
                isinstance(name, str) and name.strip() and isinstance(digest, str) and digest.strip()
                for name, digest in candidates.items()
            )
        ):
            raise HoldoutStageRefused(
                "candidates must map each provider name to its config_digest"
            )
        defaults = EvaluationThresholds().to_dict()
        _exact_keys("thresholds", payload["thresholds"], set(defaults))
        threshold_values = {
            key: _typed(f"thresholds.{key}", payload["thresholds"][key], default)
            for key, default in defaults.items()
        }
        default_config = EvaluationConfig()
        config_defaults = {
            item.name: getattr(default_config, item.name) for item in fields(EvaluationConfig)
        }
        overrides = payload.get("evaluation_config", {})
        _exact_keys("evaluation_config", overrides, set(), set(config_defaults))
        config_values = {
            key: _typed(f"evaluation_config.{key}", value, config_defaults[key])
            for key, value in overrides.items()
        }
        try:
            thresholds = EvaluationThresholds(**threshold_values)
            config = EvaluationConfig(**config_values)
        except ValueError as error:
            raise HoldoutStageRefused(str(error)) from None
        return cls(
            registration_id=payload["registration_id"],
            dataset_digest=payload["dataset_digest"],
            candidate_configs=dict(sorted(candidates.items())),
            thresholds=thresholds,
            config=config,
        )

    @classmethod
    def load(cls, path: Path) -> RegistrationFile:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise HoldoutStageRefused(f"cannot read the registration file {path}: {error}") from None
        return cls.from_dict(payload)


def default_catalog(names: Sequence[str] = ()) -> dict[str, ProviderFactory]:
    """The development runner's providers by name, with default settings.

    The boosted-tree candidates are included only when ``names`` asks for one,
    so a registration without them runs without the ``ml`` extra. One that
    asks for them without the extra is refused here: they would otherwise fail
    only when fitted, after the claim.
    """
    boosted = bool(BOOSTED_NAMES & set(names))
    if boosted:
        module: Any = importlib.import_module("tennis_api.evaluation.boosted")
        try:
            module.require_ml()
        except CandidateUnavailable as error:
            raise HoldoutStageRefused(str(error)) from error
    plan = default_plan(boosted=boosted)
    return {getattr(factory, "name"): factory for factory in plan.factories()}




@dataclass(frozen=True)
class HoldoutStage:
    """A registration file checked against one dataset, policy and code."""

    file: RegistrationFile
    dataset: EvaluationDataset
    factories: tuple[ProviderFactory, ...]
    splits: SeasonSplits

    @property
    def holdout_key(self) -> str:
        return holdout_key(self.dataset, self.splits)

    def registration(self, registered_at: datetime) -> Registration:
        return Registration(
            registration_id=self.file.registration_id,
            dataset_digest=self.dataset.digest,
            holdout_key=self.holdout_key,
            policy_version=self.splits.policy_version,
            candidates=self.file.candidates,
            config_digest=self.file.config.digest,
            thresholds=self.file.thresholds,
            registered_at=registered_at,
            candidate_configs=candidate_configs(self.factories),
        )

    def describe(self) -> dict[str, Any]:
        """Digests, names and counts only; no threshold value or metric."""
        return {
            "registration_id": self.file.registration_id,
            "dataset_digest": self.dataset.digest,
            "holdout_key": self.holdout_key,
            "policy_version": self.splits.policy_version,
            "config_digest": self.file.config.digest,
            "thresholds_digest": digest_json(self.file.thresholds.to_dict()),
            "candidate_configs": dict(self.file.candidate_configs),
            "baselines": baselines(self.file),
            "events": len(self.dataset.events),
            "matches": len(self.dataset.matches),
        }


def baselines(file: RegistrationFile) -> list[str]:
    """Registered providers the others are compared with: the reserved
    baselines and the thresholds' non-regression baseline."""
    names = {*BASELINE_NAMES, file.thresholds.baseline}
    return [name for name in file.candidates if name in names]


def prepare_stage(
    file: RegistrationFile,
    dataset: EvaluationDataset,
    catalog: Mapping[str, ProviderFactory],
    *,
    policy: Mapping[str, Any],
    as_of: date,
) -> HoldoutStage:
    """Check the file against the dataset and the code; nothing is written."""
    require_data_permission(dataset, policy, as_of)
    splits = SeasonSplits.from_policy(policy)
    if file.dataset_digest != dataset.digest:
        raise HoldoutStageRefused(
            f"the dataset digest {dataset.digest} differs from the registration file's "
            f"{file.dataset_digest}"
        )
    unknown = sorted(set(file.candidates) - set(catalog))
    if unknown:
        raise HoldoutStageRefused(f"unknown candidates {unknown}; known: {sorted(catalog)}")
    factories = tuple(catalog[name] for name in file.candidates)
    actual = candidate_configs(factories)
    differing = sorted(
        name for name in file.candidates if actual.get(name) != file.candidate_configs[name]
    )
    if differing:
        raise HoldoutStageRefused(
            "the code's config_digest differs from the registration file for "
            + ", ".join(f"{name} ({actual.get(name)})" for name in differing)
        )
    stage = HoldoutStage(file, dataset, factories, splits)
    try:
        stage.registration(datetime.now(timezone.utc))  # Registration's own checks, early
    except ValueError as error:
        raise HoldoutStageRefused(str(error)) from None
    return stage


def recorded_registration(ledger: EvaluationLedger, registration_id: str) -> Registration | None:
    """The ledger's registration with this id, rebuilt and digest-checked."""
    for entry in ledger.entries():
        if entry["kind"] != "registration":
            continue
        payload = entry["registration"]
        if payload["registration_id"] != registration_id:
            continue
        registration = Registration(
            registration_id=payload["registration_id"],
            dataset_digest=payload["dataset_digest"],
            holdout_key=payload["holdout_key"],
            policy_version=payload["policy_version"],
            candidates=tuple(payload["candidates"]),
            config_digest=payload["config_digest"],
            thresholds=EvaluationThresholds(**payload["thresholds"]),
            registered_at=datetime.fromisoformat(payload["registered_at"]),
            candidate_configs=payload.get("candidate_configs", {}),
        )
        if registration.digest != entry["registration_digest"]:
            raise LedgerCorrupted(f"registration {registration_id} does not rebuild to its digest")
        return registration
    return None


def _require_match(stage: HoldoutStage, recorded: Registration) -> None:
    expected = stage.registration(recorded.registered_at).to_dict()
    actual = recorded.to_dict()
    differing = sorted(key for key in expected if expected[key] != actual.get(key))
    if differing:
        raise HoldoutStageRefused(
            f"registration {recorded.registration_id} in the ledger differs from this "
            f"dataset, code and registration file in {differing}"
        )


def _require_unclaimed(ledger: EvaluationLedger, key: str) -> None:
    claims = ledger.holdout_claims(key)
    if claims:
        raise HoldoutStageRefused(
            f"the holdout {key} was already claimed ({len(claims)} claim(s)); "
            "this command never claims it again"
        )


def plan(stage: HoldoutStage, ledger: EvaluationLedger) -> dict[str, Any]:
    """What ``register`` and ``run`` would do; reads the ledger, writes nothing."""
    _require_unclaimed(ledger, stage.holdout_key)
    recorded = recorded_registration(ledger, stage.file.registration_id)
    if recorded is not None:
        _require_match(stage, recorded)
    data = prepare(stage.dataset, stage.splits)
    partitions = Counter(part.value for part in data.event_partitions.values())
    return {
        "stage": "plan",
        **stage.describe(),
        "events_by_partition": dict(sorted(partitions.items())),
        "ledger_entries": len(ledger.entries()),
        "ledger_tip": ledger.tip(),
        "prior_claims": 0,
        "registered": recorded is not None,
        "registration_digest": None if recorded is None else recorded.digest,
        "registered_at": None if recorded is None else recorded.registered_at.isoformat(),
        "next": "run" if recorded is not None else "register",
    }


def register(stage: HoldoutStage, ledger: EvaluationLedger, at: datetime) -> dict[str, Any]:
    """Record the registration, dated ``at``; refused once the holdout was claimed."""
    _require_unclaimed(ledger, stage.holdout_key)
    recorded = recorded_registration(ledger, stage.file.registration_id)
    if recorded is not None:
        raise HoldoutStageRefused(
            f"registration {recorded.registration_id} is already in the ledger "
            f"({recorded.digest}); registrations are immutable"
        )
    registration = stage.registration(at)
    # A new ledger's name, and its folders', must survive a crash too.
    ledger.path.parent.mkdir(parents=True, exist_ok=True)
    _sync_path(ledger.path.parent)
    ledger.register(registration)
    _sync(ledger.path.parent)
    return {
        "stage": "register",
        **stage.describe(),
        "registration_digest": registration.digest,
        "registered_at": registration.registered_at.isoformat(),
        "ledger_tip": ledger.tip(),
    }


def _clustered(differences: Sequence[float], clusters: Sequence[str]) -> dict[str, Any]:
    """Mean difference, its event-clustered standard error and 95% interval."""
    mean = math.fsum(differences) / len(differences)
    totals: dict[str, float] = {}
    for cluster, value in zip(clusters, differences):
        totals[cluster] = totals.get(cluster, 0.0) + value - mean
    count = len(totals)
    # None with a single event: no clustered estimate exists.
    error = (
        math.sqrt(math.fsum(total**2 for total in totals.values()) * count / (count - 1))
        / len(differences)
        if count > 1
        else None
    )
    return {
        "mean": mean,
        "standard_error": error,
        "interval": None if error is None else [mean - _Z95 * error, mean + _Z95 * error],
    }


def _loss(probability: float, outcome: int) -> float:
    return log_loss([probability], [outcome])


def holdout_comparison(
    report: EvaluationReport, dataset: EvaluationDataset, reference: Sequence[str]
) -> dict[str, dict[str, dict[str, dict[str, Any]]]]:
    """Per fold, provider and baseline, on the matches both predicted: both
    providers' log loss and Brier score and the provider's mean per-match
    difference (negative is better) with an event-clustered standard error."""
    if report.lineage.get("dataset_digest") != dataset.digest:
        raise ValueError("the dataset is not the one the report was run on")
    events = {str(match.match_id): str(match.event_id) for match in dataset.matches}
    result: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    for fold in report.folds:
        by_name = {
            item.provider: {match_id: (p, outcome) for match_id, p, outcome in item.predictions}
            for item in fold.providers
        }
        entries = result.setdefault(fold.fold.name, {})
        for provider in sorted(by_name):
            for baseline in reference:
                if baseline == provider:
                    continue
                own, theirs = by_name[provider], by_name.get(baseline, {})
                shared = sorted(set(own) & set(theirs))
                entry: dict[str, Any] = {"shared": len(shared)}
                if shared:
                    outcomes = [own[match_id][1] for match_id in shared]
                    mine = [own[match_id][0] for match_id in shared]
                    base = [theirs[match_id][0] for match_id in shared]
                    clusters = [events[match_id] for match_id in shared]
                    entry |= {
                        "events": len(set(clusters)),
                        "log_loss": log_loss(mine, outcomes),
                        "baseline_log_loss": log_loss(base, outcomes),
                        "brier": brier_score(mine, outcomes),
                        "baseline_brier": brier_score(base, outcomes),
                        "log_loss_difference": _clustered(
                            [_loss(p, y) - _loss(q, y) for p, q, y in zip(mine, base, outcomes)],
                            clusters,
                        ),
                        "brier_difference": _clustered(
                            [(p - y) ** 2 - (q - y) ** 2 for p, q, y in zip(mine, base, outcomes)],
                            clusters,
                        ),
                    }
                entries.setdefault(provider, {})[baseline] = entry
    return result


def holdout_metrics(report: EvaluationReport) -> dict[str, dict[str, dict[str, Any]]]:
    """Per fold and provider: coverage and the overall metric summary."""
    return {
        fold.fold.name: {
            item.provider: {
                "eligible": item.eligible,
                "predicted": item.predicted,
                "coverage": item.coverage,
                "overall": item.overall.to_dict(),
                "low_sample_cohorts": list(item.low_sample_cohorts),
            }
            for item in fold.providers
        }
        for fold in report.folds
    }


def require_creatable(out: Path) -> None:
    """Refuse an ``out`` below an existing file: its staging folder could not
    be made, and the run must fail before its claim, not after."""
    for ancestor in out.parents:
        if ancestor.exists():
            if not ancestor.is_dir():
                raise PrivateOutputRefused(f"{ancestor} is not a folder; --out cannot be made in it")
            return


def require_private_inputs(
    registration_file: Path, ledger: Path, out: Path | None, repository: Path = REPOSITORY
) -> None:
    """Every check on the paths, before anything is read, built or written."""
    require_private_output(registration_file, repository)
    require_private_output(ledger, repository)
    if out is not None:
        _require_output(out, ledger, repository)


def _require_output(out: Path, ledger: Path, repository: Path) -> Path:
    out = require_private_output(out, repository)
    require_private_staging(out, repository)
    require_fresh_output(out)
    require_creatable(out)
    require_separate_ledger(out, ledger)
    return out


def holdout_predictions(report: EvaluationReport) -> dict[str, dict[str, list[list[Any]]]]:
    """Per fold and provider: ``[match_id, probability, outcome]`` rows, the
    checkpoint ``comparison.json`` can be recomputed from, together with the
    pinned dataset, which supplies each match's event for the clustering."""
    return {
        fold.fold.name: {
            item.provider: [list(row) for row in item.predictions] for item in fold.providers
        }
        for fold in report.folds
    }


def run(
    stage: HoldoutStage,
    ledger: EvaluationLedger,
    out: Path,
    *,
    policy: Mapping[str, Any],
    as_of: date,
    run_at: datetime,
    code_version: str,
    repository: Path = REPOSITORY,
) -> dict[str, Any]:
    """Claim the holdout once, evaluate it and write the private reports.

    Every refusal happens before the claim, and the staging folder exists
    before it too. The evaluated report and its predictions are written to
    that folder first, before the run is recorded in the ledger or anything is
    derived from them; a failure after the claim keeps the folder. Returns what to print: digests, counts, names
    and ``ledger_tip_after_claim``, never a metric.
    """
    out = _require_output(out, ledger.path, repository)
    require_private_output(ledger.path, repository)
    recorded = recorded_registration(ledger, stage.file.registration_id)
    if recorded is None:
        raise HoldoutStageRefused(
            f"registration {stage.file.registration_id} is not in the ledger; "
            "run the register stage first"
        )
    _require_match(stage, recorded)
    _require_unclaimed(ledger, stage.holdout_key)
    out.parent.mkdir(parents=True, exist_ok=True)
    generation = Path(tempfile.mkdtemp(dir=out.parent, prefix=f".{out.name}.", suffix=".run"))
    reserves = {name: generation / f".{name}.reserve" for name in _checkpoint_sizes(stage)}
    ledger_reserves = {
        kind: ledger.path.with_name(f".{uuid.uuid4().hex}.reserve")
        for kind in ("holdout_claim", "holdout_run")
    }
    claims = _ClaimRecorder(ledger.path, ledger.anchor, reserves=ledger_reserves)
    digests: dict[str, str] = {}

    def save(report: EvaluationReport) -> None:
        # The only result, into the space reserved for it, before the ledger
        # records the run: everything else is derived from these two files.
        digests.update(_checkpoint(generation, report, reserves))

    try:
        # Also proves, before the claim, that these folders can be synced.
        _sync_path(ledger.path.parent)
        _sync_path(out.parent)
        for path in ledger_reserves.values():
            _reserve(path, _LEDGER_BYTES)
        for name, size in _checkpoint_sizes(stage).items():
            _reserve(reserves[name], size)
        report = evaluate_holdout(
            stage.dataset,
            stage.factories,
            policy=policy,
            as_of=as_of,
            code_version=code_version,
            run_at=run_at,
            config=stage.file.config,
            ledger=claims,
            registration=recorded,
            override_reason=None,  # never: a second claim would be contaminated
            checkpoint=save,
        )
    except BaseException as error:
        for path in (*ledger_reserves.values(), *reserves.values()):
            _release(path)
        _after_failed_evaluation(error, generation, claims, recorded, run_at)
        raise
    tip = report.ledger_tip_after_claim
    kept = generation
    try:
        derived = {
            "metrics.json": holdout_metrics(report),
            "comparison.json": holdout_comparison(report, stage.dataset, baselines(stage.file)),
            "thresholds.json": {
                "registered": stage.file.thresholds.to_dict(),
                "results": [item.to_dict() for item in report.thresholds],
            },
        }
        digests |= {name: _save(generation, name, payload) for name, payload in derived.items()}
        summary = {
            "stage": "run",
            "registration_id": recorded.registration_id,
            "registration_digest": recorded.digest,
            "dataset_digest": stage.dataset.digest,
            "holdout_key": stage.holdout_key,
            "policy_version": stage.splits.policy_version,
            "report_digest": report.digest,
            "code_version": code_version,
            "run_at": run_at.isoformat(),
            "folds": [fold.fold.name for fold in report.folds],
            "providers": list(stage.file.candidates),
            "events": len(stage.dataset.events),
            "matches": len(stage.dataset.matches),
            "holdout_contaminated": report.holdout_contaminated,
            "ledger_tip_after_claim": tip,
            "files": dict(sorted(digests.items())),
        }
        _save(generation, "run.json", summary)
        require_fresh_output(out)
        os.rename(generation, out)
        kept = out
        _sync(out.parent)
    except BaseException as error:
        # The holdout is consumed: keep whatever was written, never delete it.
        error.add_note(f"holdout claim recorded; ledger tip after claim: {tip}")
        error.add_note(f"the holdout reports were kept in {kept}")
        raise
    return summary


@dataclass
class _ClaimRecorder(EvaluationLedger):
    """The ledger as ``evaluate_holdout`` sees it, noting this run's own claim.

    ``claim_tip`` is set just before the claim is appended, under the ledger's lock
    and after every refusal, so a refused run never has one. ``confirmed`` is
    set once the append returned; an error in between (a failed ``fsync``, an
    interrupt) leaves a claim that may be in the ledger.

    ``reserves`` holds space for this run's ledger entries, by kind. Each is
    removed just before its entry is appended; if the claim's cannot be,
    nothing is claimed."""

    reserves: Mapping[str, Path] = field(default_factory=dict)
    claim_tip: str | None = None
    confirmed: bool = False

    def _append(
        self, entries: list[dict[str, Any]], kind: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        if kind != "holdout_claim":
            if kind in self.reserves:
                _release(self.reserves[kind])
            return super()._append(entries, kind, payload)
        if kind in self.reserves:
            self.reserves[kind].unlink()
        self.claim_tip = self._entry(entries, kind, payload)["entry_hash"]
        entry = super()._append(entries, kind, payload)
        self.confirmed = True
        return entry


def _after_failed_evaluation(
    error: BaseException,
    generation: Path,
    claim: _ClaimRecorder,
    registration: Registration,
    run_at: datetime,
) -> None:
    """Remove the empty staging folder if this run attempted no claim;
    otherwise keep it with ``claim.json`` (the claim's receipt and the error's
    type) and name it, with the tip, in the error."""
    if claim.claim_tip is None:
        try:
            os.rmdir(generation)  # empty before any claim; never recursive
        except OSError:
            pass
        return
    if not claim.confirmed:
        error.add_note(
            "the holdout claim may have been recorded; check it with the receipt stage"
        )
    receipt = {
        "ledger_tip_after_claim": claim.claim_tip,
        "claim_confirmed": claim.confirmed,
        "claimed_at": run_at.isoformat(),
        "registration_digest": registration.digest,
        "dataset_digest": registration.dataset_digest,
        "failure": type(error).__name__,
    }
    try:
        _save(generation, "claim.json", receipt)
    except Exception as failure:  # never replace the evaluation's own error
        error.add_note(
            f"the holdout claim's receipt could not be written ({type(failure).__name__}); "
            f"ledger tip after claim: {claim.claim_tip}; staging folder {generation}"
        )
    else:
        error.add_note(
            f"the holdout claim's receipt (ledger tip after claim: {claim.claim_tip}) was kept in "
            f"{generation}"
        )


def _checkpoint_sizes(stage: HoldoutStage) -> dict[str, int]:
    """A generous bound on each checkpoint file's bytes, from the holdout's matches
    and the registered number of reliability bins."""
    first, last = stage.splits.holdout
    events = {
        event.event_id: event.level
        for event in stage.dataset.events
        if first <= event.start_date.year <= last
    }
    rows = sum(
        len(str(match.match_id)) + 128
        for match in stage.dataset.matches
        if match.event_id in events
    )
    summaries = _SUMMARIES + len(set(events.values()))
    bins = summaries * stage.file.config.reliability_bins * _BIN_BYTES
    return {
        "holdout.json": bins * len(stage.factories) + _REPORT_BYTES,
        "predictions.json": rows * len(stage.factories) + _PREDICTIONS_BYTES,
    }


def _reserve(path: Path, size: int) -> None:
    """Write and sync ``size`` bytes, so a full disk fails before the claim.
    They are random: storage may give zeros less space than they stand for."""
    with path.open("wb") as stream:
        for start in range(0, size, 1 << 20):
            stream.write(os.urandom(min(1 << 20, size - start)))
        stream.flush()
        os.fsync(stream.fileno())


def _sync(path: Path) -> None:
    """Flush a file, or a folder's entries, to disk."""
    handle = os.open(path, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def _sync_path(folder: Path) -> None:
    """Sync ``folder`` and its ancestors up to the filesystem's root, whoever
    made them: another process may have created one without syncing it yet.
    One that cannot be synced is refused, before anything is recorded."""
    folder = folder.resolve()
    device = folder.stat().st_dev
    for path in (folder, *folder.parents):
        if path.stat().st_dev != device:
            return
        try:
            _sync(path)
        except PermissionError:
            raise HoldoutStageRefused(
                f"{path} cannot be opened to sync it to disk; use folders you can read"
            ) from None


def _save(folder: Path, name: str, payload: Any) -> str:
    """``_write``, then sync the file and its folder."""
    digest = _write(folder, name, payload)
    _sync(folder / name)
    _sync(folder)
    return digest


def _release(reserve: Path) -> None:
    try:
        reserve.unlink(missing_ok=True)
    except OSError:
        pass


def _checkpoint(
    generation: Path, report: EvaluationReport, reserves: Mapping[str, Path]
) -> dict[str, str]:
    """Write the report and its predictions, each into its own reserved space
    and file entry, and each even if the other fails."""
    digests: dict[str, str] = {}
    failure: Exception | None = None
    for name, build_payload in (
        ("holdout.json", report.to_dict),
        ("predictions.json", lambda: holdout_predictions(report)),
    ):
        _release(reserves[name])
        try:
            digests[name] = _save(generation, name, build_payload())
        except Exception as error:
            failure = failure or error
    if failure is not None:
        raise failure
    return digests


def receipt(ledger: EvaluationLedger, registration_id: str) -> dict[str, Any]:
    """The claims and runs recorded for a registration's holdout; read only.

    Recovers ``ledger_tip_after_claim`` when the run's output was lost: each
    claim's entry hash is that tip. No outcome is read and nothing is written.
    """
    recorded = recorded_registration(ledger, registration_id)
    if recorded is None:
        raise HoldoutStageRefused(f"registration {registration_id} is not in the ledger")
    entries = ledger.entries()
    claims = [
        {
            "ledger_tip_after_claim": entry["entry_hash"],
            "claimed_at": entry["claimed_at"],
            "registration_digest": entry["registration_digest"],
            "dataset_digest": entry["dataset_digest"],
            "contaminated": entry["contaminated"],
        }
        for entry in entries
        if entry["kind"] == "holdout_claim" and entry["holdout_key"] == recorded.holdout_key
    ]
    claimed = {claim["registration_digest"] for claim in claims}
    runs = [
        {
            "entry_hash": entry["entry_hash"],
            "registration_digest": entry["lineage"]["registration_digest"],
            "report_digest": entry["details"]["report_digest"],
            "contaminated": entry["details"]["contaminated"],
        }
        for entry in entries
        if entry["kind"] == "holdout_run"
        and entry["lineage"].get("registration_digest") in claimed
    ]
    return {
        "stage": "receipt",
        "registration_id": registration_id,
        "registration_digest": recorded.digest,
        "holdout_key": recorded.holdout_key,
        "claims": claims,
        "runs": runs,
        "ledger_tip": ledger.tip(),
    }


REFUSALS = (
    PrivateOutputRefused,
    HoldoutStageRefused,
    HoldoutRefused,
    LedgerCorrupted,
    DataGateBlocked,
)


def main(argv: list[str] | None = None) -> int:
    from tennis_api.ingestion.enwiki_dataset import DatasetRefused, build
    from tennis_api.ingestion.manifest import read_manifest

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("stage", choices=("plan", "register", "run", "receipt"))
    parser.add_argument("--registration", type=Path, required=True, help="owner's registration file")
    parser.add_argument("--raw-root", type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--ledger", type=Path, required=True, help="private evaluation ledger")
    parser.add_argument("--anchor", help="a ledger tip recorded earlier, to detect truncation")
    parser.add_argument("--out", type=Path, help="private report folder (run only)")
    parser.add_argument("--code-version", default="unversioned")
    args = parser.parse_args(argv)
    if (args.stage == "run") != (args.out is not None):
        parser.error("--out is required by the run stage and refused by the others")
    if args.stage != "receipt" and (args.raw_root is None or args.manifest is None):
        parser.error(f"--raw-root and --manifest are required by the {args.stage} stage")
    # Resolved once and used everywhere: every name for this ledger, symlinks
    # included, then shares one lock file beside the real ledger.
    ledger_path = args.ledger.resolve()
    try:
        require_private_inputs(args.registration, ledger_path, args.out)
        file = RegistrationFile.load(args.registration)
        ledger = EvaluationLedger(ledger_path, anchor=args.anchor)
        if args.stage == "receipt":
            summary = receipt(ledger, file.registration_id)
        else:
            built = build(read_manifest(args.manifest), args.raw_root)
            now = datetime.now(timezone.utc).replace(microsecond=0)
            policy = load_policy(POLICY)
            stage = prepare_stage(
                file, built.dataset, default_catalog(file.candidates),
                policy=policy, as_of=now.date(),
            )
            if args.stage == "plan":
                summary = plan(stage, ledger)
            elif args.stage == "register":
                summary = register(stage, ledger, now)
            else:
                summary = run(
                    stage, ledger, args.out,
                    policy=policy, as_of=now.date(), run_at=now, code_version=args.code_version,
                )
    except (*REFUSALS, DatasetRefused) as error:
        print(error, *getattr(error, "__notes__", ()), sep="\n", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
