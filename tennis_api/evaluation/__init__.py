"""Chronological backtesting and probability evaluation.

The harness evaluates ``MatchProbabilityProvider`` candidates on expanding
season folds with as-of inputs, scores them with proper scoring rules and
guards the frozen holdout. Real datasets are refused while the historical
source policy's gates are blocked; tests and the smoke run use synthetic data.
"""

from tennis_api.evaluation.baselines import RankingBaselineFactory
from tennis_api.evaluation.data import (
    DataGateBlocked,
    DatasetOrigin,
    EvaluationDataset,
    Partition,
    SeasonSplits,
    holdout_key,
    require_data_permission,
)
from tennis_api.evaluation.harness import (
    EvaluationConfig,
    EvaluationReport,
    Fold,
    PredictionUnavailable,
    ProviderContractError,
    ProviderFactory,
    ProviderSlots,
    TrainingWindow,
    development_folds,
    evaluate_development,
    evaluate_holdout,
    holdout_fold,
)
from tennis_api.evaluation.registry import (
    EvaluationLedger,
    EvaluationThresholds,
    HoldoutRefused,
    Registration,
)

__all__ = [
    "DataGateBlocked",
    "DatasetOrigin",
    "EvaluationConfig",
    "EvaluationDataset",
    "EvaluationLedger",
    "EvaluationReport",
    "EvaluationThresholds",
    "Fold",
    "HoldoutRefused",
    "Partition",
    "PredictionUnavailable",
    "ProviderContractError",
    "ProviderFactory",
    "ProviderSlots",
    "RankingBaselineFactory",
    "Registration",
    "SeasonSplits",
    "TrainingWindow",
    "development_folds",
    "evaluate_development",
    "evaluate_holdout",
    "holdout_fold",
    "holdout_key",
    "require_data_permission",
]
