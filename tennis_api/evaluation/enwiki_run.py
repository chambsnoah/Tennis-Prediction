"""Run the model track privately on the pinned enwiki dataset (#77).

``python -m tennis_api.evaluation.enwiki_run --raw-root R --manifest M --out O``
builds the canonical dataset from a verified raw manifest
(``tennis_api.ingestion.enwiki_dataset``), checks ``require_data_permission``
and runs one development report: the ranking, overall-Elo and surface-Elo
baselines, Elo newcomer-offset variants, and the logistic, boosted-tree and
blend candidates with and without calibration, all on the same folds. The
dataset is built whole, holdout and shadow included, because the harness
partitions it and a holdout registration (#95) binds the whole dataset's
digest; ``evaluate_development`` never fits, predicts or scores a holdout or
shadow result, and the reports count those seasons' records only by
partition and season.

Publication is withheld by the source policy, so every metric goes to JSON
files under ``O`` and nothing else: ``O`` must lie outside the repository or
under its ignored ``cache/`` folder, and standard output carries only digests,
counts and file names. ``O`` must not exist yet, or be empty: each run is
written into a fresh folder beside it that is renamed to ``O`` once every file
is in, so ``run.json`` always describes the files next to it and an
interrupted run leaves ``O`` as it was and removes its staging folder. Only a
run killed outright (``SIGKILL``, power loss) can leave a hidden
``.O.*.run`` folder beside ``O``; it is private like ``O`` and is deleted by
hand. So ``O``'s parent must be private
too: ``cache/reports``, not ``cache`` itself. A ``--ledger`` may not lie in ``O`` or
contain it. The files are:

``dataset_summary.json``
    record counts by partition and season, development results by status,
    event counts by surface, level and format, the
    adapter's and ``prepare``'s quarantine by reason, and the players.
``development.json``
    the full ``EvaluationReport``.
``baselines.json``
    each Elo-type provider's tuned values per fold (its model versions), the
    best-of-5 decision, and the newcomer-offset variants' log loss on the
    matches all of them predicted.
``features.json``
    per candidate and fold, how often each coverage group was missing and
    which warnings were raised; ``age`` and ``rankings`` stay missing.
``comparison.json``
    ``baseline_comparison``, ``calibration_comparison`` and a
    ``release_decision`` for every candidate.
``thresholds.json``
    the default thresholds, each provider's result against them, and the
    observed coverage, fold size, ECE and calibration-in-the-large they are
    set from.
``monitoring.json``
    the validation cohort sizes against ``min_cohort_matches`` and the
    monitoring window.
``run.json``
    what was run and the SHA-256 of each file above (also printed).

The release decision, threshold registration, the holdout run and any
promotion stay with the project owner; this module only prepares evidence.
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
import hashlib
import importlib
import json
import math
import os
from pathlib import Path
import shutil
import sys
import tempfile
from typing import Any, Mapping, Sequence

from tennis_api.evaluation.calibration import CalibrationConfig
from tennis_api.evaluation.candidates import (
    BlendFactory,
    Learner,
    LogisticCandidateFactory,
    LogisticConfig,
    LogisticLearner,
)
from tennis_api.evaluation.data import (
    EvaluationDataset,
    Partition,
    PreparedData,
    SeasonSplits,
    prepare,
    require_data_permission,
)
from tennis_api.evaluation.elo import EloConfig, EloFactory
from tennis_api.evaluation.harness import (
    EvaluationConfig,
    EvaluationReport,
    ProviderFactory,
    TrainingWindow,
    evaluate_development,
)
from tennis_api.evaluation.registry import EvaluationLedger, EvaluationThresholds
from tennis_api.evaluation.reports import (
    BASELINE_NAMES,
    baseline_comparison,
    baseline_slots,
    calibration_comparison,
    release_decision,
)
from tennis_api.models.canonical import MatchProbabilityProvider
from tennis_api.monitoring import MonitoringPolicy
from tennis_api.source_policy import load_policy

REPOSITORY = Path(__file__).resolve().parents[2]
POLICY = REPOSITORY / "docs" / "data" / "historical_source_policy.json"
NEWCOMER_OFFSETS = (-50.0, -100.0, -200.0, -300.0)
"""Debut offsets compared with none (the ``elo`` baseline). A uniform prior
cannot be fitted: it shifts every rating alike and changes no prediction."""


class PrivateOutputRefused(ValueError):
    """The output directory could be committed (it is in the repository but
    outside its ignored ``cache/`` folder), already holds files, or overlaps
    the ledger."""


def require_private_output(path: Path, repository: Path = REPOSITORY) -> Path:
    """``path`` resolved, if it is outside ``repository`` or under its ``cache/``."""
    resolved = path.resolve()
    root = repository.resolve()
    if resolved.is_relative_to(root) and not resolved.is_relative_to(root / "cache"):
        raise PrivateOutputRefused(
            f"{path} is inside the repository; write real-data reports under cache/"
        )
    return resolved


def require_fresh_output(path: Path) -> None:
    """Refuse an ``out`` that is a file or a folder that already holds files:
    a new run never mixes its reports with an older run's."""
    if path.exists() and (not path.is_dir() or any(path.iterdir())):
        raise PrivateOutputRefused(
            f"{path} already exists and is not an empty folder; choose a new --out"
        )


def require_private_staging(out: Path, repository: Path = REPOSITORY) -> None:
    """Refuse an ``out`` whose run would be staged where it could be committed.

    A run is written into a fresh folder beside ``out`` first, so ``out``'s
    parent must itself be private: ``cache/reports`` is fine, ``cache`` is not.
    """
    try:
        require_private_output(out.resolve().parent, repository)
    except PrivateOutputRefused:
        raise PrivateOutputRefused(
            f"{out} would be staged in the repository; use a folder below cache/"
        ) from None


def require_separate_ledger(out: Path, ledger: Path) -> None:
    """Refuse a ledger, or the ``.lock`` file beside it, in ``out`` or holding
    it: the reports would replace one, or publication would fail after the
    ledger entry was written. The lock path is named from ``ledger`` as given,
    as ``EvaluationLedger`` names it, and each path is resolved on its own, so
    a symlinked ledger or lock is checked where it really writes."""
    lock = ledger.with_name(ledger.name + ".lock")
    out, ledger, lock = out.resolve(), ledger.resolve(), lock.resolve()
    for path in (ledger, lock):
        if path.is_relative_to(out) or out.is_relative_to(path):
            raise PrivateOutputRefused(f"--ledger {ledger} overlaps the report folder {out}")


@dataclass(frozen=True)
class Renamed:
    """A factory run under another provider name (for Elo newcomer variants)."""

    factory: ProviderFactory
    name: str

    @property
    def config_digest(self) -> str:
        digest = getattr(self.factory, "config_digest", None)
        if not isinstance(digest, str):
            raise TypeError("a renamed factory must declare a config_digest")
        return digest

    def fit(self, window: TrainingWindow) -> MatchProbabilityProvider:
        return self.factory.fit(window)


def newcomer_variants(
    offsets: Sequence[float] = NEWCOMER_OFFSETS, config: EloConfig = EloConfig()
) -> tuple[Renamed, ...]:
    """Overall Elo with a debut offset, named ``elo_newcomer_<offset>``."""
    return tuple(
        Renamed(EloFactory(config=_with_offset(config, offset)), f"elo_newcomer_{offset:g}")
        for offset in offsets
    )


def _with_offset(config: EloConfig, offset: float) -> EloConfig:
    values = {**config.__dict__, "newcomer_offset": offset}
    return EloConfig(**values)


@dataclass(frozen=True)
class RunPlan:
    """The providers and settings of one private development run."""

    candidates: tuple[ProviderFactory, ...]
    calibrated: Mapping[str, str] = field(default_factory=dict)
    """Calibrated candidate name to its uncalibrated twin."""
    elo: EloConfig = EloConfig()
    offsets: tuple[float, ...] = NEWCOMER_OFFSETS
    config: EvaluationConfig = EvaluationConfig()
    thresholds: EvaluationThresholds = EvaluationThresholds()
    eval_seasons: tuple[int, ...] | None = None

    def factories(self) -> tuple[ProviderFactory, ...]:
        return (
            *baseline_slots(self.elo).resolve(BASELINE_NAMES),
            *newcomer_variants(self.offsets, self.elo),
            *self.candidates,
        )


def default_plan(*, boosted: bool = True) -> RunPlan:
    """Every candidate, uncalibrated and calibrated, with default settings.

    ``boosted=False`` leaves out the XGBoost candidate and the blend that needs
    it (for an interpreter without the ``ml`` extra).
    """
    calibration = CalibrationConfig()
    candidates: list[ProviderFactory] = [
        LogisticCandidateFactory(),
        LogisticCandidateFactory(
            name="logistic_calibrated", config=LogisticConfig(calibration=calibration)
        ),
    ]
    pairs = {"logistic_calibrated": "logistic"}
    if boosted:
        # Loaded by name: ``boosted`` needs NumPy and the ml extra, which the
        # strict pure-Python type check does not install (see "Typing").
        module: Any = importlib.import_module("tennis_api.evaluation.boosted")
        learners: tuple[Learner, Learner] = (LogisticLearner(), module.BoostedLearner())
        candidates += [
            module.BoostedTreeFactory(),
            module.BoostedTreeFactory(
                name="boosted_calibrated",
                config=module.BoostedConfig(calibration=calibration),
            ),
            BlendFactory(learners),
            BlendFactory(learners, name="blend_calibrated", calibration=calibration),
        ]
        pairs |= {"boosted_calibrated": "boosted_tree", "blend_calibrated": "blend"}
    return RunPlan(tuple(candidates), pairs)


def _count(values: Sequence[Any]) -> dict[str, int]:
    return dict(sorted(Counter(str(value) for value in values).items()))


def dataset_summary(
    dataset: EvaluationDataset,
    data: PreparedData,
    adapter_quarantine: Mapping[str, int],
) -> dict[str, Any]:
    """Coverage and quarantine counts; no outcome enters it."""
    partition = {event_id: part.value for event_id, part in data.event_partitions.items()}
    players = {
        player for match in dataset.matches for player in (match.player1_id, match.player2_id)
    }
    return {
        "dataset_digest": dataset.digest,
        "source": dataset.source_id,
        "source_version": dataset.source_version,
        "events": len(dataset.events),
        "matches": len(dataset.matches),
        "players": len(players),
        "rankings": len(dataset.rankings),
        "statistics": len(dataset.statistics),
        "adapter_quarantine": dict(sorted(adapter_quarantine.items())),
        "prepare_quarantine": dict(sorted(data.quarantined.items())),
        "events_by_partition": _count(list(partition.values())),
        "matches_by_partition": _count([item.partition.value for item in data.matches]),
        "matches_by_season": _count([item.season for item in data.matches]),
        # Results are summarised for the development seasons only.
        "development_matches_by_status": _count(
            [
                item.match.status.value
                for item in data.matches
                if item.partition in (Partition.TRAIN, Partition.VALIDATION)
            ]
        ),
        "events_by_surface": _count([event.surface.value for event in data.events.values()]),
        "events_by_level": _count([event.level for event in data.events.values()]),
        "events_by_best_of": _count([event.best_of for event in data.events.values()]),
        "undated_matches": sum(1 for item in data.matches if item.match.occurred_at is None),
    }


def _shared_log_loss(
    report: EvaluationReport, providers: Sequence[str]
) -> dict[str, dict[str, Any]]:
    """Per fold, each provider's mean log loss on the matches all predicted."""
    result: dict[str, dict[str, Any]] = {}
    for fold in report.folds:
        by_name = {
            item.provider: {match_id: (p, outcome) for match_id, p, outcome in item.predictions}
            for item in fold.providers
            if item.provider in providers
        }
        if len(by_name) != len(providers):
            continue
        shared = sorted(set.intersection(*(set(rows) for rows in by_name.values())))
        losses: dict[str, float | None] = {}
        for name, rows in by_name.items():
            if not shared:
                losses[name] = None
                continue
            total = math.fsum(
                -math.log(max(p if outcome else 1 - p, 1e-15))
                for p, outcome in (rows[match_id] for match_id in shared)
            )
            losses[name] = total / len(shared)
        result[fold.fold.name] = {"shared": len(shared), "log_loss": losses}
    return result


def baselines_summary(report: EvaluationReport, plan: RunPlan) -> dict[str, Any]:
    """Tuned Elo values, the best-of-5 decision and the newcomer-offset fit."""
    variants = [variant.name for variant in newcomer_variants(plan.offsets, plan.elo)]
    elo_like = ("elo", "surface_elo", *variants)
    tuned: dict[str, dict[str, list[str]]] = {}
    formats: dict[str, dict[str, list[str]]] = {}
    for fold in report.folds:
        for item in fold.providers:
            if item.provider not in elo_like:
                continue
            tuned.setdefault(item.provider, {})[fold.fold.name] = list(item.model_versions)
            formats.setdefault(item.provider, {})[fold.fold.name] = sorted(
                {
                    part.split("=", 1)[1]
                    for version in item.model_versions
                    for part in version.split(":")
                    if part.startswith("format=")
                }
            )
    offsets = {"elo": plan.elo.newcomer_offset} | dict(zip(variants, plan.offsets))
    by_fold = _shared_log_loss(report, ("elo", *variants))
    best = {
        fold: min(
            (name for name, value in entry["log_loss"].items() if value is not None),
            key=lambda name: (entry["log_loss"][name], name),
            default=None,
        )
        for fold, entry in by_fold.items()
    }
    return {
        "model_versions": tuned,
        "best_of_5": formats,
        "newcomer_offset": {
            "prior_rating": plan.elo.prior_rating,
            "after_days": plan.elo.newcomer_after_days,
            "offsets": offsets,
            "by_fold": by_fold,
            "lowest_log_loss": {
                fold: None if name is None else offsets[name] for fold, name in best.items()
            },
        },
    }


def features_summary(report: EvaluationReport, candidates: Sequence[str]) -> dict[str, Any]:
    """How often each coverage group was missing, per candidate and fold."""
    result: dict[str, dict[str, Any]] = {}
    for fold in report.folds:
        for item in fold.providers:
            if item.provider not in candidates:
                continue
            missing = {
                key.split(":", 1)[1]: count
                for key, count in item.warnings.items()
                if key.startswith("missing:")
            }
            result.setdefault(item.provider, {})[fold.fold.name] = {
                "predicted": item.predicted,
                "missing": dict(sorted(missing.items())),
                "missing_share": {
                    key: (count / item.predicted if item.predicted else None)
                    for key, count in sorted(missing.items())
                },
                "warnings": {
                    key: count
                    for key, count in sorted(item.warnings.items())
                    if not key.startswith("missing:")
                },
                "gaps": dict(sorted(item.gaps.items())),
            }
    return result


def comparison_summary(
    report: EvaluationReport, dataset: EvaluationDataset, plan: RunPlan
) -> dict[str, Any]:
    names = [getattr(factory, "name") for factory in plan.candidates]
    return {
        "baseline_comparison": baseline_comparison(report, names),
        "calibration_comparison": calibration_comparison(
            report, plan.calibrated, dataset=dataset, bins=plan.config.reliability_bins
        ),
        "release_decisions": {
            name: release_decision(report, dataset, name).to_dict() for name in names
        },
    }


def thresholds_summary(report: EvaluationReport, thresholds: EvaluationThresholds) -> dict[str, Any]:
    """Each provider and fold against the thresholds, with the observed values."""
    observed: dict[str, dict[str, Any]] = {}
    for fold in report.folds:
        for item in fold.providers:
            overall = item.overall
            observed.setdefault(item.provider, {})[fold.fold.name] = {
                "eligible": item.eligible,
                "predicted": item.predicted,
                "coverage": item.coverage,
                "ece": overall.ece,
                "ece_interval": _interval(overall, "ece"),
                "calibration_in_the_large": overall.calibration_in_the_large,
                "log_loss": overall.log_loss,
                "brier": overall.brier,
            }
    return {
        "applied": thresholds.to_dict(),
        "results": [item.to_dict() for item in report.thresholds],
        "observed": observed,
    }


def _interval(summary: Any, metric: str) -> list[float] | None:
    interval = summary.intervals.get(metric)
    return None if interval is None else [interval.low, interval.high]


def monitoring_summary(
    report: EvaluationReport,
    thresholds: EvaluationThresholds,
    policy: MonitoringPolicy = MonitoringPolicy(),
    provider: str = "elo",
) -> dict[str, Any]:
    """Validation cohort sizes and the share a monitoring window would hold.

    A cohort whose share of a fold times ``policy.window`` stays below
    ``min_cohort_matches`` would only ever get a ``small_sample`` caution.
    """
    result: dict[str, Any] = {
        "provider": provider,
        "window": policy.window,
        "min_cohort_matches": thresholds.min_cohort_matches,
        "folds": {},
    }
    for fold in report.folds:
        for item in fold.providers:
            if item.provider != provider:
                continue
            total = item.overall.matches
            cohorts: dict[str, dict[str, Any]] = {}
            for dimension, values in item.cohorts.items():
                cohorts[dimension] = {
                    value: {
                        "matches": summary.matches,
                        "events": summary.events,
                        "expected_in_window": (
                            summary.matches / total * policy.window if total else 0.0
                        ),
                        "alarm_possible_in_window": bool(
                            total
                            and summary.matches / total * policy.window
                            >= thresholds.min_cohort_matches
                        ),
                    }
                    for value, summary in sorted(values.items())
                }
            result["folds"][fold.fold.name] = {"matches": total, "cohorts": cohorts}
    return result


def _write(out: Path, name: str, payload: Any) -> str:
    """Write ``out/name`` through a temporary file and an atomic replace.

    ``os.replace`` swaps the directory entry itself, so a symlink planted at
    ``out/name`` is replaced, never followed out of the private folder.
    """
    text = json.dumps(payload, indent=1, sort_keys=True, default=str) + "\n"
    handle, temporary = tempfile.mkstemp(dir=out, prefix=f".{name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        os.replace(temporary, out / name)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def run(
    dataset: EvaluationDataset,
    out: Path,
    *,
    policy: Mapping[str, Any],
    as_of: date,
    run_at: datetime,
    code_version: str,
    plan: RunPlan,
    adapter_quarantine: Mapping[str, int] | None = None,
    ledger: EvaluationLedger | None = None,
    repository: Path = REPOSITORY,
) -> dict[str, Any]:
    """Write the private development reports into ``out``; return what to print.

    The returned summary holds digests, counts and file names only, never a
    metric, so it can be quoted where the reports themselves cannot.
    """
    out = require_private_output(out, repository)
    require_private_staging(out, repository)
    require_fresh_output(out)
    if ledger is not None:
        require_separate_ledger(out, ledger.path)
    require_data_permission(dataset, policy, as_of)
    splits = SeasonSplits.from_policy(policy)
    data = prepare(dataset, splits)
    report = evaluate_development(
        dataset,
        plan.factories(),
        policy=policy,
        as_of=as_of,
        code_version=code_version,
        run_at=run_at,
        config=plan.config,
        thresholds=plan.thresholds,
        eval_seasons=plan.eval_seasons,
        ledger=ledger,
    )
    candidates = [getattr(factory, "name") for factory in plan.candidates]
    files = {
        "dataset_summary.json": dataset_summary(dataset, data, adapter_quarantine or {}),
        "development.json": report.to_dict(),
        "baselines.json": baselines_summary(report, plan),
        "features.json": features_summary(report, candidates),
        "comparison.json": comparison_summary(report, dataset, plan),
        "thresholds.json": thresholds_summary(report, plan.thresholds),
        "monitoring.json": monitoring_summary(report, plan.thresholds),
    }
    # The run goes into a fresh folder beside ``out``, renamed into place once
    # every report and ``run.json`` is in: never a mix of two runs' files.
    out.parent.mkdir(parents=True, exist_ok=True)
    generation = Path(tempfile.mkdtemp(dir=out.parent, prefix=f".{out.name}.", suffix=".run"))
    try:
        digests = {name: _write(generation, name, payload) for name, payload in files.items()}
        summary = {
            "dataset_digest": dataset.digest,
            "report_digest": report.digest,
            "policy_version": splits.policy_version,
            "code_version": code_version,
            "run_at": run_at.isoformat(),
            "folds": [fold.fold.name for fold in report.folds],
            "providers": sorted(getattr(factory, "name") for factory in plan.factories()),
            "events": len(dataset.events),
            "matches": len(dataset.matches),
            "prepare_quarantined": sum(data.quarantined.values()),
            "events_by_partition": files["dataset_summary.json"]["events_by_partition"],
            "files": digests,
        }
        _write(generation, "run.json", summary)
        require_fresh_output(out)
        # One step: on POSIX ``rename`` replaces an empty ``out`` and fails,
        # rather than merge, if another process filled it meanwhile.
        os.rename(generation, out)
    except BaseException:
        shutil.rmtree(generation, ignore_errors=True)
        raise
    return summary


def main(argv: list[str] | None = None) -> int:
    from tennis_api.ingestion.enwiki_dataset import DatasetRefused, build
    from tennis_api.ingestion.manifest import read_manifest

    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--raw-root", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True, help="private report folder")
    parser.add_argument("--code-version", default="unversioned")
    parser.add_argument("--ledger", type=Path, help="development ledger (kept privately)")
    parser.add_argument("--no-boosted", action="store_true", help="skip XGBoost and the blend")
    parser.add_argument(
        "--eval-seasons", type=int, nargs="+", help="development seasons (default: validation)"
    )
    args = parser.parse_args(argv)
    try:
        out = require_private_output(args.out)
        require_private_staging(out)
        require_fresh_output(out)
        ledger_path = None if args.ledger is None else require_private_output(args.ledger)
        if ledger_path is not None:
            require_separate_ledger(out, ledger_path)
        built = build(read_manifest(args.manifest), args.raw_root)
    except (PrivateOutputRefused, DatasetRefused) as error:
        print(error, file=sys.stderr)
        return 1
    run_at = datetime.now(timezone.utc).replace(microsecond=0)
    plan = default_plan(boosted=not args.no_boosted)
    if args.eval_seasons:
        plan = RunPlan(**{**plan.__dict__, "eval_seasons": tuple(args.eval_seasons)})
    summary = run(
        built.dataset,
        out,
        policy=load_policy(POLICY),
        as_of=run_at.date(),
        run_at=run_at,
        code_version=args.code_version,
        plan=plan,
        adapter_quarantine=built.summary()["reasons"],
        ledger=None if ledger_path is None else EvaluationLedger(ledger_path),
    )
    print(json.dumps(summary, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
