"""Baseline reports through the shared harness.

``evaluate_baselines`` runs the ranking, overall-Elo and surface-Elo baselines
side by side on the development folds with ``evaluate_development``; it adds
no evaluation logic of its own, so every harness rule (data gate, as-of
inputs, holdout guard, symmetry check, thresholds and ledger) applies.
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
    ProviderSlots,
    evaluate_development,
)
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
