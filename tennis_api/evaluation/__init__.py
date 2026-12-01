"""Chronological backtesting and probability evaluation.

The harness evaluates ``MatchProbabilityProvider`` candidates on expanding
season folds with as-of inputs, scores them with proper scoring rules and
guards the frozen holdout. ``features`` builds deterministic as-of player and
match features for candidates. Real datasets are refused while the historical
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
from tennis_api.evaluation.elo import EloConfig, EloFactory, EloParameters, EloProvider
from tennis_api.evaluation.features import (
    AsOfFeatures,
    FeatureConfig,
    FeaturePreprocessor,
    FeatureProbeFactory,
    MatchFeatures,
    fit_features,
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
    candidate_configs,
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
from tennis_api.evaluation.reports import BASELINE_NAMES, baseline_slots, evaluate_baselines

__all__ = [
    "AsOfFeatures",
    "BASELINE_NAMES",
    "DataGateBlocked",
    "DatasetOrigin",
    "EloConfig",
    "EloFactory",
    "EloParameters",
    "EloProvider",
    "EvaluationConfig",
    "EvaluationDataset",
    "EvaluationLedger",
    "EvaluationReport",
    "EvaluationThresholds",
    "FeatureConfig",
    "FeaturePreprocessor",
    "FeatureProbeFactory",
    "Fold",
    "HoldoutRefused",
    "MatchFeatures",
    "Partition",
    "PredictionUnavailable",
    "ProviderContractError",
    "ProviderFactory",
    "ProviderSlots",
    "RankingBaselineFactory",
    "Registration",
    "SeasonSplits",
    "TrainingWindow",
    "baseline_slots",
    "candidate_configs",
    "development_folds",
    "evaluate_baselines",
    "evaluate_development",
    "evaluate_holdout",
    "fit_features",
    "holdout_fold",
    "holdout_key",
    "require_data_permission",
]
