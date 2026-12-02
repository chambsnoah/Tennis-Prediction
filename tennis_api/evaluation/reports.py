"""Baseline and candidate reports through the shared harness.

``evaluate_baselines`` runs the ranking, overall-Elo and surface-Elo baselines
side by side on the development folds with ``evaluate_development``;
``evaluate_candidates`` adds trained candidates to the same run, so every
candidate sees the same folds. Neither adds evaluation logic of its own, so
every harness rule (data gate, as-of inputs, holdout guard, symmetry check,
thresholds and ledger) applies. ``baseline_comparison`` reads a report and
compares each candidate with each baseline by log loss and Brier score on the
matches both predicted; pool results never enter it. ``calibration_comparison``
reports each calibrated candidate before and after calibration (log loss,
Brier, ECE, calibration-in-the-large and the reliability curve) on the matches
both versions predicted. ``release_decision`` releases a candidate only when
it beats the stronger baseline by more than ``min_z`` event-clustered standard
errors on development folds; otherwise the stronger baseline stays selected.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
import math
from typing import Any, Mapping, Sequence

from tennis_api.evaluation.baselines import RankingBaselineFactory
from tennis_api.evaluation.data import EvaluationDataset
from tennis_api.evaluation.elo import EloConfig, EloFactory
from tennis_api.evaluation.harness import (
    EvaluationConfig,
    EvaluationReport,
    ProviderFactory,
    ProviderSlots,
    evaluate_development,
)
from tennis_api.evaluation.metrics import EPSILON, brier_score, log_loss, summarize
from tennis_api.evaluation.registry import EvaluationLedger, EvaluationThresholds

BASELINE_NAMES = ("ranking_baseline", "elo", "surface_elo")


def baseline_slots(elo_config: EloConfig = EloConfig()) -> ProviderSlots:
    """Slots with the ranking baseline and both reserved Elo slots filled."""
    return ProviderSlots(
        (
            RankingBaselineFactory(),
            EloFactory(config=elo_config),
            EloFactory(surface_aware=True, config=elo_config),
        )
    )


def evaluate_baselines(
    dataset: EvaluationDataset,
    *,
    policy: Mapping[str, Any],
    as_of: date,
    code_version: str,
    run_at: datetime,
    config: EvaluationConfig = EvaluationConfig(),
    thresholds: EvaluationThresholds = EvaluationThresholds(),
    eval_seasons: Sequence[int] | None = None,
    ledger: EvaluationLedger | None = None,
    elo_config: EloConfig = EloConfig(),
) -> EvaluationReport:
    """Ranking, overall-Elo and surface-Elo development report in one run."""
    return evaluate_development(
        dataset,
        baseline_slots(elo_config).resolve(BASELINE_NAMES),
        policy=policy,
        as_of=as_of,
        code_version=code_version,
        run_at=run_at,
        config=config,
        thresholds=thresholds,
        eval_seasons=eval_seasons,
        ledger=ledger,
    )


def evaluate_candidates(
    dataset: EvaluationDataset,
    candidates: Sequence[ProviderFactory],
    *,
    policy: Mapping[str, Any],
    as_of: date,
    code_version: str,
    run_at: datetime,
    config: EvaluationConfig = EvaluationConfig(),
    thresholds: EvaluationThresholds = EvaluationThresholds(),
    eval_seasons: Sequence[int] | None = None,
    ledger: EvaluationLedger | None = None,
    elo_config: EloConfig = EloConfig(),
) -> EvaluationReport:
    """The three baselines and ``candidates`` in one run on identical folds."""
    if not candidates:
        raise ValueError("at least one candidate is required")
    return evaluate_development(
        dataset,
        (*baseline_slots(elo_config).resolve(BASELINE_NAMES), *candidates),
        policy=policy,
        as_of=as_of,
        code_version=code_version,
        run_at=run_at,
        config=config,
        thresholds=thresholds,
        eval_seasons=eval_seasons,
        ledger=ledger,
    )


def baseline_comparison(
    report: EvaluationReport,
    candidates: Sequence[str],
    baselines: Sequence[str] = BASELINE_NAMES,
) -> dict[str, dict[str, dict[str, dict[str, Any]]]]:
    """Per fold, candidate and baseline: log loss and Brier score of both on
    the matches both predicted, and the candidate's difference (negative is
    better). A pair with no shared match reports ``shared: 0`` and no scores."""
    result: dict[str, dict[str, dict[str, dict[str, Any]]]] = {}
    for fold in report.folds:
        by_name = {
            item.provider: {match_id: (p, outcome) for match_id, p, outcome in item.predictions}
            for item in fold.providers
        }
        folds = result.setdefault(fold.fold.name, {})
        for candidate in candidates:
            own = by_name.get(candidate, {})
            entry = folds.setdefault(candidate, {})
            for baseline in baselines:
                reference = by_name.get(baseline, {})
                shared = sorted(set(own) & set(reference))
                if not shared:
                    entry[baseline] = {"shared": 0}
                    continue
                outcomes = [own[match_id][1] for match_id in shared]
                mine = [own[match_id][0] for match_id in shared]
                theirs = [reference[match_id][0] for match_id in shared]
                scores = {
                    "log_loss": log_loss(mine, outcomes),
                    "baseline_log_loss": log_loss(theirs, outcomes),
                    "brier": brier_score(mine, outcomes),
                    "baseline_brier": brier_score(theirs, outcomes),
                }
                entry[baseline] = {
                    "shared": len(shared),
                    **scores,
                    "log_loss_difference": scores["log_loss"] - scores["baseline_log_loss"],
                    "brier_difference": scores["brier"] - scores["baseline_brier"],
                }
    return result


def _by_provider(report: EvaluationReport) -> dict[str, dict[str, dict[str, tuple[float, int]]]]:
    """Per fold and provider: match ID to (probability, outcome)."""
    return {
        fold.fold.name: {
            item.provider: {match_id: (p, outcome) for match_id, p, outcome in item.predictions}
            for item in fold.providers
        }
        for fold in report.folds
    }


def _require_dataset(report: EvaluationReport, dataset: EvaluationDataset) -> dict[str, str]:
    """Match ID to event ID, from the dataset the report was run on."""
    if report.lineage.get("dataset_digest") != dataset.digest:
        raise ValueError("the dataset is not the one the report was run on")
    return {str(match.match_id): str(match.event_id) for match in dataset.matches}


def calibration_comparison(
    report: EvaluationReport,
    pairs: Mapping[str, str],
    *,
    dataset: EvaluationDataset | None = None,
    bins: int = 10,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Pre/post calibration metrics per fold.

    ``pairs`` maps each calibrated provider to its uncalibrated twin (same
    factory settings without calibration) in the same report. On the matches
    both predicted, ``before`` and ``after`` give log loss, Brier score,
    accuracy, ECE, calibration-in-the-large and the reliability curve, and
    ``calibration_versions`` lists the calibrated provider's versions.
    ``events`` counts events only when the report's ``dataset`` is given;
    otherwise it is ``None`` (the report holds match IDs, not events).
    """
    events = None if dataset is None else _require_dataset(report, dataset)
    versions = {
        (fold.fold.name, item.provider): list(item.calibration_versions)
        for fold in report.folds
        for item in fold.providers
    }
    result: dict[str, dict[str, dict[str, Any]]] = {}
    for fold, providers in _by_provider(report).items():
        entries = result.setdefault(fold, {})
        for calibrated, raw in pairs.items():
            after, before = providers.get(calibrated, {}), providers.get(raw, {})
            shared = sorted(set(after) & set(before))
            outcomes = [after[match_id][1] for match_id in shared]

            clusters = shared if events is None else [events[match_id] for match_id in shared]

            def scored(predictions: Mapping[str, tuple[float, int]]) -> dict[str, Any]:
                summary = summarize(
                    [predictions[match_id][0] for match_id in shared],
                    outcomes,
                    clusters,
                    bins=bins,
                    replicates=0,
                    seed=0,
                    min_matches=0,
                ).to_dict()
                if events is None:
                    summary["events"] = None
                return summary

            entries[calibrated] = {
                "uncalibrated": raw,
                "shared": len(shared),
                "calibration_versions": versions.get((fold, calibrated), []),
                "before": scored(before),
                "after": scored(after),
            }
    return result


@dataclass(frozen=True)
class ReleaseDecision:
    """``selected`` is the candidate when ``released``, else the stronger
    baseline. ``improvement`` is the mean per-match log-loss gain of the
    candidate over that baseline (positive favours the candidate) on matches
    the candidate and every baseline predicted, with an event-clustered
    standard error."""

    candidate: str
    selected: str
    released: bool
    reason: str
    stronger_baseline: str | None
    matches: int
    events: int
    improvement: float | None
    standard_error: float | None
    log_losses: Mapping[str, float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate": self.candidate,
            "selected": self.selected,
            "released": self.released,
            "reason": self.reason,
            "stronger_baseline": self.stronger_baseline,
            "matches": self.matches,
            "events": self.events,
            "improvement": self.improvement,
            "standard_error": self.standard_error,
            "log_losses": dict(sorted(self.log_losses.items())),
        }


def _loss(probability: float, outcome: int) -> float:
    observed = probability if outcome else 1 - probability
    return -math.log(max(observed, EPSILON))


def release_decision(
    report: EvaluationReport,
    dataset: EvaluationDataset,
    candidate: str,
    baselines: Sequence[str] = BASELINE_NAMES,
    *,
    min_z: float = 1.0,
    min_matches: int = 200,
) -> ReleaseDecision:
    """Release ``candidate`` only on development evidence of improvement.

    Every fold of a development ``report`` (never a holdout run) contributes
    the matches the candidate and every baseline predicted. The stronger
    baseline is the one with the lowest pooled log loss there. The candidate
    is released only with at least ``min_matches`` such matches and a mean
    per-match gain over that baseline more than ``min_z`` standard errors
    above zero, the standard error clustered by event (matches of one event
    share a draw and conditions). Otherwise the stronger baseline stays
    selected; ML is never promoted by default. ``dataset`` must be the one
    the report was run on; it supplies each match's event.
    """
    if report.kind != "development":
        raise ValueError("release decisions use development reports only, never the holdout")
    events = _require_dataset(report, dataset)
    if not baselines or candidate in baselines or not math.isfinite(min_z) or min_z < 0:
        raise ValueError("invalid release decision request")
    rows: list[tuple[str, int, float, dict[str, float]]] = []
    for fold, providers in sorted(_by_provider(report).items()):
        own = providers.get(candidate, {})
        references = [providers.get(name, {}) for name in baselines]
        for match_id in sorted(set(own).intersection(*references)):
            probability, outcome = own[match_id]
            rows.append(
                (
                    f"{fold}:{events[match_id]}",
                    outcome,
                    _loss(probability, outcome),
                    {
                        name: _loss(reference[match_id][0], outcome)
                        for name, reference in zip(baselines, references)
                    },
                )
            )
    if not rows:
        return ReleaseDecision(
            candidate, baselines[0], False, "no_shared_matches", None, 0, 0, None, None, {}
        )
    losses = {
        name: math.fsum(row[3][name] for row in rows) / len(rows) for name in baselines
    }
    losses[candidate] = math.fsum(row[2] for row in rows) / len(rows)
    stronger = min(baselines, key=lambda name: (losses[name], baselines.index(name)))
    gains = [row[3][stronger] - row[2] for row in rows]
    mean = math.fsum(gains) / len(gains)
    clusters: dict[str, float] = {}
    for row, gain in zip(rows, gains):
        clusters[row[0]] = clusters.get(row[0], 0.0) + gain - mean
    count = len(clusters)
    # Unavailable (None) with a single event: no clustered estimate exists.
    error = (
        math.sqrt(math.fsum(total**2 for total in clusters.values()) * count / (count - 1))
        / len(gains)
        if count > 1
        else None
    )
    if len(rows) < min_matches:
        released, reason = False, "insufficient_matches"
    elif error is None or not math.isfinite(error):
        released, reason = False, "uncertainty_unavailable"
    elif mean > min_z * error:
        released, reason = True, "improvement_established"
    else:
        released, reason = False, "improvement_not_established"
    return ReleaseDecision(
        candidate,
        candidate if released else stronger,
        released,
        reason,
        stronger,
        len(rows),
        count,
        mean,
        error,
        losses,
    )
