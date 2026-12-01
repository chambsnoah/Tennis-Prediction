"""Baseline and candidate reports through the shared harness.

``evaluate_baselines`` runs the ranking, overall-Elo and surface-Elo baselines
side by side on the development folds with ``evaluate_development``;
``evaluate_candidates`` adds trained candidates to the same run, so every
candidate sees the same folds. Neither adds evaluation logic of its own, so
every harness rule (data gate, as-of inputs, holdout guard, symmetry check,
thresholds and ledger) applies. ``baseline_comparison`` reads a report and
compares each candidate with each baseline by log loss and Brier score on the
matches both predicted; pool results never enter it.
"""

from __future__ import annotations

from datetime import date, datetime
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
from tennis_api.evaluation.metrics import brier_score, log_loss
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
