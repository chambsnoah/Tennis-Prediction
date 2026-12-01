"""Chronological backtesting and probability evaluation.

The harness evaluates ``MatchProbabilityProvider`` candidates on expanding
season folds with as-of inputs, scores them with proper scoring rules and
guards the frozen holdout. ``features`` builds deterministic as-of player and
match features; ``candidates`` trains the logistic candidate and the gated
blend on them, and ``boosted`` (needs the ``ml`` extra, imported separately)
the XGBoost candidate. Real datasets are refused while the historical
source policy's gates are blocked; tests and the smoke run use synthetic data.
"""

from tennis_api.evaluation.baselines import RankingBaselineFactory
from tennis_api.evaluation.candidates import (
    ArtifactCorrupt,
    ArtifactError,
    ArtifactMismatch,
    ArtifactMissing,
    ArtifactUntrained,
    BlendConfig,
    BlendFactory,
    CandidateUnavailable,
    LogisticCandidateFactory,
    LogisticConfig,
    LogisticLearner,
    TuningConfig,
    blend_gate,
    forward_gate,
    load_artifact,
    save_artifact,
)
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
from tennis_api.evaluation.reports import (
    BASELINE_NAMES,
    baseline_comparison,
    baseline_slots,
    evaluate_baselines,
    evaluate_candidates,
)

__all__ = [
    "ArtifactCorrupt",
    "ArtifactError",
    "ArtifactMismatch",
    "ArtifactMissing",
    "ArtifactUntrained",
    "AsOfFeatures",
    "BASELINE_NAMES",
    "BlendConfig",
    "BlendFactory",
    "CandidateUnavailable",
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
    "LogisticCandidateFactory",
    "LogisticConfig",
    "LogisticLearner",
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
    "TuningConfig",
    "baseline_comparison",
    "baseline_slots",
    "blend_gate",
    "candidate_configs",
    "development_folds",
    "evaluate_baselines",
    "evaluate_candidates",
    "evaluate_development",
    "evaluate_holdout",
    "fit_features",
    "forward_gate",
    "holdout_fold",
    "holdout_key",
    "load_artifact",
    "require_data_permission",
    "save_artifact",
]
