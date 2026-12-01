"""Trained match-probability candidates on the as-of features.

Every candidate here is a ``ProviderFactory``: the harness fits it on one
fold's ``TrainingWindow`` and queries it only through ``predict``.

- ``LogisticCandidateFactory`` (slot ``logistic``): ridge logistic regression
  without intercept on the antisymmetric feature vector. It grows out of the
  reference ``FeatureProbeFactory`` (same solver) and tunes the ridge strength
  inside the training window.
- ``BlendFactory`` (slot ``blend``): a logit blend of two learners, kept only
  when forward-validated out-of-fold evidence inside the training window
  supports it (``forward_gate``): each scored tuning season uses component
  settings, a blend weight and a single-component comparator chosen on
  earlier tuning seasons only. Otherwise it declines every prediction.
- The boosted tree lives in ``tennis_api.evaluation.boosted`` because it needs
  NumPy and XGBoost (the ``ml`` extra); this module stays pure Python.

**Tuning.** Hyperparameters are chosen on chronological splits of the
training rows only: for each of the last ``TuningConfig.seasons`` training
seasons, Elo is retuned on the records known before the season's first event,
the rows are rebuilt with those ratings, and the preprocessor (on statistics
published before that cutoff) and the model are refitted on the rows of
earlier seasons to score that season's rows. The lowest pooled log loss wins, ties
going to the earlier grid entry. With fewer than ``min_rows`` tuning rows the
documented default is used and every prediction warns ``untuned_defaults``.
The holdout and the evaluation season are never read.

**Transform identity and orientation.** Training rows and predictions are
encoded by the same ``encode`` with the fold's fitted ``FeaturePreprocessor``.
Every model's margin is antisymmetric in the feature vector (no intercept for
the logistic, explicit antisymmetrisation for the tree, convex logit blends),
so a swapped context gets the exact complement.

**Artifacts.** ``save_artifact`` writes a checksummed JSON file holding the
model, the fitted preprocessor, the feature configuration, the exact Elo
settings, the training cutoff and the training match IDs it was trained with;
a candidate refuses to predict a match it was trained on. ``load_artifact`` raises ``ArtifactMissing``, ``ArtifactCorrupt``,
``ArtifactUntrained`` or ``ArtifactMismatch`` (also for a feature state
before the artifact's training cutoff); it never falls back to a ranking
or Elo default. A candidate without training rows declines every prediction
(``untrained_candidate``) instead of answering 0.5.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import importlib
import json
import math
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence

from tennis_api.evaluation.data import digest_json, event_cutoff
from tennis_api.evaluation.elo import RATED_STATUSES, EloFactory, EloParameters, result_release
from tennis_api.evaluation.features import (
    FEATURE_VERSION,
    AsOfFeatures,
    FeatureConfig,
    FeaturePreprocessor,
    MatchFeatures,
    TrainingRow,
    fit_features,
    fit_ridge_logistic,
)
from tennis_api.evaluation.harness import PredictionUnavailable, TrainingWindow
from tennis_api.models.canonical import (
    Match,
    MatchId,
    MatchProbability,
    PlayerMatchStats,
    PredictionContext,
)

LOGISTIC_MODEL = "logistic_candidate/1"
BOOSTED_MODEL = "boosted_tree_candidate/1"
BLEND_MODEL = "blend_candidate/1"
ARTIFACT_SCHEMA = "match_candidate_artifact/1"
_BOOSTED_MODULE = "tennis_api.evaluation.boosted"
Vector = tuple[float, ...]


class CandidateUnavailable(RuntimeError):
    """A candidate cannot be fitted or loaded, for example because an optional
    dependency is missing. Raised instead of substituting another model."""


class ArtifactError(ValueError):
    """A stored candidate cannot be used; never answered with a default."""


class ArtifactMissing(ArtifactError):
    """No artifact exists at the given path."""


class ArtifactCorrupt(ArtifactError):
    """The artifact is unreadable, fails its checksum or is malformed."""


class ArtifactUntrained(ArtifactError):
    """The artifact (or the candidate being saved) holds no trained model."""


class ArtifactMismatch(ArtifactError):
    """The artifact was trained with other features than the ones supplied."""


def sigmoid(value: float) -> float:
    if value >= 0:
        return 1 / (1 + math.exp(-value))
    exp = math.exp(value)
    return exp / (1 + exp)


def margin_log_loss(margin: float, outcome: int) -> float:
    """Log loss of ``sigmoid(margin)`` for ``outcome``, computed stably."""
    signed = margin if outcome else -margin
    return math.log1p(math.exp(-signed)) if signed > 0 else -signed + math.log1p(math.exp(signed))


def _positive(values: Sequence[float]) -> bool:
    return all(math.isfinite(value) and value > 0 for value in values)


@dataclass(frozen=True)
class TuningConfig:
    """Chronological in-window tuning: the last ``seasons`` training seasons
    are scored by models fitted on earlier seasons; ``min_rows`` tuning rows
    are needed to tune at all."""

    seasons: int = 3
    min_rows: int = 100

    def __post_init__(self) -> None:
        if self.seasons < 1 or self.min_rows < 1:
            raise ValueError("invalid tuning configuration")

    def to_dict(self) -> dict[str, Any]:
        return {"seasons": self.seasons, "min_rows": self.min_rows}


@dataclass(frozen=True)
class DesignRow:
    """One encoded training row: the antisymmetric vector, the symmetric
    context block and whether player1 (the smaller canonical ID) won."""

    season: int
    match_id: MatchId
    x: Vector
    context: Vector
    outcome: int


def encode(preprocessor: FeaturePreprocessor, features: MatchFeatures) -> tuple[Vector, Vector]:
    """The single encoding used for training rows and for predictions."""
    return preprocessor.transform(features), preprocessor.context(features)


def design(preprocessor: FeaturePreprocessor, rows: Sequence[TrainingRow]) -> tuple[DesignRow, ...]:
    result = []
    for row in rows:
        x, context = encode(preprocessor, row.features)
        result.append(DesignRow(row.season, row.match_id, x, context, row.outcome))
    return tuple(result)


class MarginModel(Protocol):
    """A fitted model; ``margin`` must be antisymmetric in ``x``."""

    @property
    def kind(self) -> str: ...

    def margin(self, x: Sequence[float], context: Sequence[float]) -> float: ...

    def to_dict(self) -> dict[str, Any]: ...


class Learner(Protocol):
    """Fits one model family for a grid label and scores a whole grid at once."""

    @property
    def kind(self) -> str: ...

    @property
    def labels(self) -> tuple[str, ...]: ...

    @property
    def default_label(self) -> str: ...

    def to_dict(self) -> dict[str, Any]: ...

    def path_margins(
        self, train: Sequence[DesignRow], test: Sequence[DesignRow]
    ) -> dict[str, list[float]]: ...

    def fit(self, train: Sequence[DesignRow], label: str) -> MarginModel: ...


# Model loaders by kind, given the stored model and the (x, context) widths.
ModelLoader = Callable[[Mapping[str, Any], tuple[int, int]], MarginModel]
_LOADERS: dict[str, ModelLoader] = {}


def register_model_loader(kind: str, loader: ModelLoader) -> None:
    _LOADERS[kind] = loader


def load_model(data: Mapping[str, Any], widths: tuple[int, int]) -> MarginModel:
    """Rebuild a stored model; raises ``ValueError`` on anything malformed."""
    if not isinstance(data, Mapping) or not isinstance(data.get("kind"), str):
        raise ValueError("a stored model needs a kind")
    kind = data["kind"]
    if kind == BOOSTED_MODEL and kind not in _LOADERS:
        importlib.import_module(_BOOSTED_MODULE)  # registers its loader
    loader = _LOADERS.get(kind)
    if loader is None:
        raise ValueError(f"unknown model kind {kind!r}")
    return loader(data, widths)


def _finite_numbers(value: object, size: int) -> Vector:
    if not isinstance(value, list) or len(value) != size:
        raise ValueError(f"expected {size} numbers")
    result = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(item):
            raise ValueError("stored numbers must be finite")
        result.append(float(item))
    return tuple(result)


@dataclass(frozen=True)
class LogisticModel:
    """``margin = w . x``; no intercept, so the margin is antisymmetric."""

    weights: Vector

    @property
    def kind(self) -> str:
        return LOGISTIC_MODEL

    def margin(self, x: Sequence[float], context: Sequence[float]) -> float:
        if len(x) != len(self.weights):
            raise ValueError("feature vector width does not match the model")
        return math.fsum(weight * value for weight, value in zip(self.weights, x))

    def to_dict(self) -> dict[str, Any]:
        return {"kind": LOGISTIC_MODEL, "weights": list(self.weights)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], widths: tuple[int, int]) -> LogisticModel:
        return cls(_finite_numbers(data.get("weights"), widths[0]))


register_model_loader(LOGISTIC_MODEL, LogisticModel.from_dict)


@dataclass(frozen=True)
class BlendModel:
    """``weight * first + (1 - weight) * second`` on the logit scale; a convex
    combination of antisymmetric margins is antisymmetric."""

    first: MarginModel
    second: MarginModel
    weight: float

    def __post_init__(self) -> None:
        if not 0 <= self.weight <= 1:
            raise ValueError("blend weight must be within [0, 1]")

    @property
    def kind(self) -> str:
        return BLEND_MODEL

    def margin(self, x: Sequence[float], context: Sequence[float]) -> float:
        return self.weight * self.first.margin(x, context) + (1 - self.weight) * self.second.margin(
            x, context
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": BLEND_MODEL,
            "weight": self.weight,
            "components": [self.first.to_dict(), self.second.to_dict()],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], widths: tuple[int, int]) -> BlendModel:
        components = data.get("components")
        if not isinstance(components, list) or len(components) != 2:
            raise ValueError("a blend has exactly two components")
        (weight,) = _finite_numbers([data.get("weight")], 1)
        return cls(load_model(components[0], widths), load_model(components[1], widths), weight)


register_model_loader(BLEND_MODEL, BlendModel.from_dict)


@dataclass(frozen=True)
class LogisticConfig:
    """Features, tuning and the ridge grid of the logistic candidate."""

    features: FeatureConfig = FeatureConfig()
    tuning: TuningConfig = TuningConfig()
    ridge_grid: tuple[float, ...] = (0.03, 0.1, 0.3, 1.0, 3.0, 10.0, 30.0, 100.0)
    default_ridge: float = 1.0
    iterations: int = 50

    def __post_init__(self) -> None:
        if (
            not self.ridge_grid
            or len(set(self.ridge_grid)) != len(self.ridge_grid)
            or not _positive((*self.ridge_grid, self.default_ridge))
            or self.iterations < 1
        ):
            raise ValueError("invalid logistic configuration")

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": LOGISTIC_MODEL,
            "features": self.features.to_dict(),
            "tuning": self.tuning.to_dict(),
            "ridge_grid": list(self.ridge_grid),
            "default_ridge": self.default_ridge,
            "iterations": self.iterations,
        }


def _ridge_label(ridge: float) -> str:
    """Exact round-trip label: distinct ridge values never share one."""
    return f"ridge={float(ridge)!r}"


@dataclass(frozen=True)
class LogisticLearner:
    ridge_grid: tuple[float, ...] = LogisticConfig.ridge_grid
    default_ridge: float = LogisticConfig.default_ridge
    iterations: int = LogisticConfig.iterations

    @property
    def kind(self) -> str:
        return LOGISTIC_MODEL

    @property
    def labels(self) -> tuple[str, ...]:
        return tuple(_ridge_label(ridge) for ridge in self.ridge_grid)

    @property
    def default_label(self) -> str:
        return _ridge_label(self.default_ridge)

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": LOGISTIC_MODEL,
            "ridge_grid": list(self.ridge_grid),
            "default_ridge": self.default_ridge,
            "iterations": self.iterations,
        }

    def _ridge(self, label: str) -> float:
        ridges = {_ridge_label(ridge): ridge for ridge in (*self.ridge_grid, self.default_ridge)}
        return ridges[label]

    def fit(self, train: Sequence[DesignRow], label: str) -> LogisticModel:
        if not train:
            raise ValueError("cannot fit a model without training rows")
        rows = [(row.x, row.outcome) for row in train]
        return LogisticModel(
            fit_ridge_logistic(rows, len(train[0].x), self._ridge(label), self.iterations)
        )

    def path_margins(
        self, train: Sequence[DesignRow], test: Sequence[DesignRow]
    ) -> dict[str, list[float]]:
        result = {}
        for label in self.labels:
            model = self.fit(train, label)
            result[label] = [model.margin(row.x, row.context) for row in test]
        return result


@dataclass(frozen=True)
class Split:
    """One chronological tuning split: rows of earlier seasons against one
    season, with Elo and the preprocessor fitted on records known before that
    season started."""

    season: int
    cutoff: datetime
    elo_parameters: EloParameters
    preprocessor: FeaturePreprocessor
    train: tuple[DesignRow, ...]
    test: tuple[DesignRow, ...]


def _played(match: Match) -> bool:
    return match.status in RATED_STATUSES and match.winner_id is not None


def window_before(window: TrainingWindow, cutoff: datetime) -> TrainingWindow:
    """The part of ``window`` the harness would hand a fold cut at ``cutoff``:
    results released by then whose event record was published before it, and
    rankings and statistics published before it."""
    events = {event.event_id: event for event in window.events}
    matches = tuple(
        match
        for match in window.matches
        if match.event_id in events
        and result_release(match, events[match.event_id]) <= cutoff
        and events[match.event_id].provenance.available_at < cutoff
    )
    kept = {match.match_id for match in matches}
    kept_events = {match.event_id for match in matches}
    return TrainingWindow(
        fold=window.fold,
        cutoff=cutoff,
        seed=window.seed,
        events=tuple(event for event in window.events if event.event_id in kept_events),
        matches=matches,
        rankings=tuple(
            ranking for ranking in window.rankings if ranking.provenance.available_at < cutoff
        ),
        statistics=tuple(
            stats
            for stats in window.statistics
            if stats.match_id in kept and stats.provenance.available_at < cutoff
        ),
    )


def _rating_key(parameters: EloParameters) -> tuple[float, float | None, float]:
    """The Elo settings that change a feature (slopes do not)."""
    return parameters.k, parameters.half_life_days, parameters.shrinkage


def chronological_splits(
    features: AsOfFeatures, window: TrainingWindow, tuning: TuningConfig
) -> tuple[Split, ...]:
    """Each of the last ``tuning.seasons`` training seasons (never the first,
    which has nothing before it) against all earlier rows.

    For each split, Elo is tuned on the records known before the season's
    first event (``window_before``), the rows are rebuilt with those ratings,
    the split trains only on earlier-season rows whose results were released
    by that cutoff, and the preprocessor is fitted on those rows and on
    statistics of played matches published before it. No outcome or statistic of
    the scored season, or published after it started, reaches the split's
    features, Elo settings or preprocessing.
    """
    config = features.config
    seasons = sorted({row.season for row in features.training_rows})
    played = {match.match_id for match in window.matches if _played(match)}
    replays = {_rating_key(features.elo_parameters): features.training_rows}
    splits = []
    for season in seasons[1:][-tuning.seasons :]:
        cutoff = min(
            event_cutoff(event) for event in window.events if event.start_date.year == season
        )
        earlier = window_before(window, cutoff)
        parameters = EloFactory(surface_aware=True, config=config.elo).fit(earlier).parameters
        key = _rating_key(parameters)
        if key not in replays:
            replays[key] = fit_features(window, config, parameters).training_rows
        rows = replays[key]
        # Fit only on results released by the cutoff (a late-December final
        # published after it is not known yet); score the season in full.
        released = {match.match_id for match in earlier.matches}
        train = [row for row in rows if row.season < season and row.match_id in released]
        test = [row for row in rows if row.season == season]
        statistics = [stats for stats in earlier.statistics if stats.match_id in played]
        preprocessor = FeaturePreprocessor.fit(train, statistics, config)
        splits.append(
            Split(
                season,
                cutoff,
                parameters,
                preprocessor,
                design(preprocessor, train),
                design(preprocessor, test),
            )
        )
    return tuple(splits)


@dataclass(frozen=True)
class OutOfFold:
    """A tuning row's margin from a model fitted on earlier seasons only."""

    season: int
    match_id: MatchId
    outcome: int
    margin: float


@dataclass(frozen=True)
class TunedModel:
    model: MarginModel
    label: str
    tuned: bool
    tuning_rows: int
    tuning_log_loss: float | None
    out_of_fold: tuple[OutOfFold, ...]
    grid: Mapping[str, tuple[float, ...]] = field(default_factory=dict)
    """Every grid label's out-of-fold margins, aligned with ``out_of_fold``."""


def tune(
    learner: Learner,
    splits: Sequence[Split],
    train: Sequence[DesignRow],
    tuning: TuningConfig,
) -> TunedModel:
    """Choose a grid label on the chronological splits, then refit on ``train``."""
    tests = [row for split in splits for row in split.test]
    label = learner.default_label
    loss: float | None = None
    out_of_fold: tuple[OutOfFold, ...] = ()
    grid: dict[str, tuple[float, ...]] = {}
    tuned = len(tests) >= tuning.min_rows
    if tuned:
        paths = [learner.path_margins(split.train, split.test) for split in splits]
        best: float | None = None
        for candidate in learner.labels:
            total = math.fsum(
                margin_log_loss(margin, row.outcome)
                for split, path in zip(splits, paths)
                for row, margin in zip(split.test, path[candidate])
            ) / len(tests)
            if best is None or total < best:
                best, label = total, candidate
        loss = best
        grid = {
            candidate: tuple(margin for path in paths for margin in path[candidate])
            for candidate in learner.labels
        }
        out_of_fold = tuple(
            OutOfFold(row.season, row.match_id, row.outcome, margin)
            for split, path in zip(splits, paths)
            for row, margin in zip(split.test, path[label])
        )
    return TunedModel(
        model=learner.fit(train, label),
        label=label,
        tuned=tuned,
        tuning_rows=len(tests),
        tuning_log_loss=loss,
        out_of_fold=out_of_fold,
        grid=grid,
    )


class CandidateProvider:
    """A fitted candidate: ``sigmoid(model.margin(encode(features)))``.

    It declines (``PredictionUnavailable``) rather than answering with a
    default: ``untrained_candidate`` without training rows, or the gate's
    reason when a blend was not supported.
    """

    def __init__(
        self,
        *,
        features: AsOfFeatures,
        preprocessor: FeaturePreprocessor,
        model: MarginModel | None,
        kind: str,
        model_version: str,
        training_rows: int,
        warnings: tuple[str, ...] = (),
        refusal: str | None = None,
        tuned: Sequence[TunedModel] = (),
        training_design: tuple[DesignRow, ...] = (),
        gate: BlendDecision | None = None,
        training_cutoff: datetime | None = None,
        training_matches: Iterable[MatchId] | None = None,
    ) -> None:
        if training_cutoff is None:
            training_cutoff = features.as_of
        if features.as_of < training_cutoff:
            raise ArtifactMismatch(
                "the feature state precedes the candidate's training cutoff "
                f"({training_cutoff.isoformat()})"
            )
        if preprocessor != features.preprocessor:
            raise ArtifactMismatch("the model's preprocessor differs from the feature state's")
        if training_rows < 1 and refusal is None:
            refusal = "untrained_candidate"
        if model is None and refusal is None:
            raise ValueError("a candidate without a model must decline")
        self.features = features
        self.preprocessor = preprocessor
        self.model = model
        self.kind = kind
        self.model_version = model_version
        self.training_rows = training_rows
        self.warnings = warnings
        self.refusal = refusal
        self.tuned = tuple(tuned)
        self.training_design = training_design
        self.gate = gate
        self.training_cutoff = training_cutoff
        self.training_matches = frozenset(
            (row.match_id for row in training_design)
            if training_matches is None
            else training_matches
        )

    @property
    def trained(self) -> bool:
        return self.refusal is None and self.model is not None

    def observe(self, matches: Sequence[Match], cutoff: datetime) -> None:
        self.features.observe(matches, cutoff)

    def observe_statistics(self, statistics: Sequence[PlayerMatchStats], cutoff: datetime) -> None:
        self.features.observe_statistics(statistics, cutoff)

    def encode(self, features: MatchFeatures) -> tuple[Vector, Vector]:
        return encode(self.preprocessor, features)

    def predict(self, context: PredictionContext) -> MatchProbability:
        if self.refusal is not None or self.model is None:
            raise PredictionUnavailable(self.refusal or "untrained_candidate")
        if context.cutoff < self.training_cutoff:
            raise PredictionUnavailable("context_precedes_training_cutoff")
        if context.target_match_id is not None and context.target_match_id in self.training_matches:
            raise PredictionUnavailable("target_in_training_data")
        features = self.features.features(context)
        x, block = self.encode(features)
        margin = self.model.margin(x, block)
        if not math.isfinite(margin):
            raise PredictionUnavailable("non_finite_margin")
        return MatchProbability(
            player1_id=context.player1_id,
            player2_id=context.player2_id,
            player1_win_probability=sigmoid(margin),
            model_version=self.model_version,
            calibration_version=None,
            cutoff=context.cutoff,
            context_digest=context.digest,
            coverage=self.preprocessor.coverage(features),
            warnings=self.warnings,
            includes_availability_risk=False,
        )


def _warnings(features: AsOfFeatures, tuned: Sequence[TunedModel]) -> tuple[str, ...]:
    warnings = []
    if not all(item.tuned for item in tuned):
        warnings.append("untuned_defaults")
    if not features.elo_parameters.tuned:
        warnings.append("untuned_elo_defaults")
    return tuple(warnings)


def _version(kind: str, features: AsOfFeatures, detail: str) -> str:
    return (
        f"{kind}:{features.fold}:{FEATURE_VERSION}:rows={len(features.training_rows)}"
        f":{detail}:elo[{features.elo_parameters.label()}]"
    )


def fit_candidate(
    learner: Learner,
    window: TrainingWindow,
    feature_config: FeatureConfig,
    tuning: TuningConfig,
) -> CandidateProvider:
    """Fit features, tune ``learner`` inside the window and refit on all rows."""
    features = fit_features(window, feature_config)
    train = design(features.preprocessor, features.training_rows)
    if not train:
        return CandidateProvider(
            features=features,
            preprocessor=features.preprocessor,
            model=None,
            kind=learner.kind,
            model_version=_version(learner.kind, features, "untrained"),
            training_rows=0,
            refusal="untrained_candidate",
        )
    tuned = tune(learner, chronological_splits(features, window, tuning), train, tuning)
    status = "tuned" if tuned.tuned else "untuned_defaults"
    return CandidateProvider(
        features=features,
        preprocessor=features.preprocessor,
        model=tuned.model,
        kind=learner.kind,
        model_version=_version(learner.kind, features, f"{tuned.label}:{status}"),
        training_rows=len(train),
        warnings=_warnings(features, (tuned,)),
        tuned=(tuned,),
        training_design=train,
    )


@dataclass(frozen=True)
class LogisticCandidateFactory:
    """Tuned ridge logistic regression on the as-of feature vector."""

    name: str = "logistic"
    config: LogisticConfig = LogisticConfig()

    @property
    def learner(self) -> LogisticLearner:
        config = self.config
        return LogisticLearner(config.ridge_grid, config.default_ridge, config.iterations)

    @property
    def config_digest(self) -> str:
        return digest_json(self.config.to_dict())

    def fit(self, window: TrainingWindow) -> CandidateProvider:
        return fit_candidate(self.learner, window, self.config.features, self.config.tuning)


# --- blend ----------------------------------------------------------------------


@dataclass(frozen=True)
class BlendConfig:
    """The blend weight grid and its gate: two or more tuning seasons, at
    least ``min_rows`` scored out-of-fold rows (every tuning season but the
    first), and a forward-validated log-loss gain over the better single
    component of more than ``min_z`` standard errors."""

    weights: tuple[float, ...] = tuple(step / 10 for step in range(11))
    min_rows: int = 200
    min_z: float = 1.0

    def __post_init__(self) -> None:
        if (
            not self.weights
            or len(set(self.weights)) != len(self.weights)
            or not all(0 <= weight <= 1 for weight in self.weights)
            or self.min_rows < 1
            or not math.isfinite(self.min_z)
            or self.min_z < 0
        ):
            raise ValueError("invalid blend configuration")

    def to_dict(self) -> dict[str, Any]:
        return {"weights": list(self.weights), "min_rows": self.min_rows, "min_z": self.min_z}


@dataclass(frozen=True)
class BlendRow:
    """One tuning row's out-of-fold margins from both components."""

    season: int
    outcome: int
    first: float
    second: float


@dataclass(frozen=True)
class BlendDecision:
    """``status`` is ``kept`` or why the blend was dropped:
    ``dropped_untuned_component``, ``dropped_unvalidated`` (one season),
    ``dropped_insufficient_rows`` or ``dropped_not_validated``. ``rows`` counts
    the scored rows; ``season_gains`` gives each scored season's mean gain."""

    status: str
    weight: float | None
    rows: int
    gain: float | None = None
    standard_error: float | None = None
    season_gains: tuple[tuple[int, float], ...] = ()

    @property
    def kept(self) -> bool:
        return self.status == "kept"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "weight": self.weight,
            "rows": self.rows,
            "gain": self.gain,
            "standard_error": self.standard_error,
            "season_gains": [list(item) for item in self.season_gains],
        }


def _blend_loss(rows: Sequence[BlendRow], weight: float) -> float:
    return math.fsum(
        margin_log_loss(weight * row.first + (1 - weight) * row.second, row.outcome) for row in rows
    )


def _best_weight(rows: Sequence[BlendRow], weights: Sequence[float]) -> float:
    best_weight, best = weights[0], _blend_loss(rows, weights[0])
    for weight in weights[1:]:
        loss = _blend_loss(rows, weight)
        if loss < best:
            best_weight, best = weight, loss
    return best_weight


def _select(grid: Mapping[str, Sequence[float]], outcomes: Sequence[int], rows: Sequence[int]) -> str:
    """The grid label with the lowest log loss on ``rows`` (earlier entry on ties)."""
    label, best = "", math.inf
    for candidate, margins in grid.items():
        loss = math.fsum(margin_log_loss(margins[i], outcomes[i]) for i in rows)
        if loss < best:
            label, best = candidate, loss
    return label


def forward_gate(
    seasons: Sequence[int],
    outcomes: Sequence[int],
    first: Mapping[str, Sequence[float]],
    second: Mapping[str, Sequence[float]],
    final: tuple[str, str],
    config: BlendConfig = BlendConfig(),
) -> BlendDecision:
    """Decide from out-of-fold margins whether a blend helps, forward only.

    ``first`` and ``second`` map each component's grid labels to their
    out-of-fold margins, aligned with ``seasons`` and ``outcomes``. Every tuning
    season after the first is scored with each component's grid label, the
    blend weight and the better single component, all chosen on the rows of
    earlier tuning seasons only. Those rows' margins come from models fitted
    before them, so no outcome of the scored season or a later one reaches a
    choice it is scored with. The blend is kept only if the mean per-row gain
    is more than ``min_z`` standard errors above zero; the final weight is
    then chosen on all rows with the ``final`` labels the components use.
    """
    ordered = sorted(set(seasons))
    if len(ordered) < 2:
        return BlendDecision("dropped_unvalidated", None, 0)
    scored = [i for i, season in enumerate(seasons) if season > ordered[0]]
    if len(scored) < config.min_rows:
        return BlendDecision("dropped_insufficient_rows", None, len(scored))
    # The two single components, in grid order, so ties break as the weights do.
    singles = tuple(dict.fromkeys((*(w for w in config.weights if w in (0.0, 1.0)), 0.0, 1.0)))

    def rows(indices: Sequence[int], labels: tuple[str, str]) -> list[BlendRow]:
        return [
            BlendRow(seasons[i], outcomes[i], first[labels[0]][i], second[labels[1]][i])
            for i in indices
        ]

    gains: list[float] = []
    season_gains: list[tuple[int, float]] = []
    for season in ordered[1:]:
        earlier = [i for i, item in enumerate(seasons) if item < season]
        labels = (_select(first, outcomes, earlier), _select(second, outcomes, earlier))
        known = rows(earlier, labels)
        weight = _best_weight(known, config.weights)
        single = _best_weight(known, singles)
        held = [
            margin_log_loss(single * row.first + (1 - single) * row.second, row.outcome)
            - margin_log_loss(weight * row.first + (1 - weight) * row.second, row.outcome)
            for row in rows([i for i, item in enumerate(seasons) if item == season], labels)
        ]
        gains.extend(held)
        season_gains.append((season, math.fsum(held) / len(held)))
    mean = math.fsum(gains) / len(gains)
    variance = math.fsum((gain - mean) ** 2 for gain in gains) / max(1, len(gains) - 1)
    error = math.sqrt(variance / len(gains))
    if mean <= config.min_z * error:
        return BlendDecision(
            "dropped_not_validated", None, len(gains), mean, error, tuple(season_gains)
        )
    weight = _best_weight(rows(range(len(seasons)), final), config.weights)
    return BlendDecision("kept", weight, len(gains), mean, error, tuple(season_gains))


def blend_gate(rows: Sequence[BlendRow], config: BlendConfig = BlendConfig()) -> BlendDecision:
    """``forward_gate`` for components with one fixed setting each."""
    return forward_gate(
        [row.season for row in rows],
        [row.outcome for row in rows],
        {"": [row.first for row in rows]},
        {"": [row.second for row in rows]},
        ("", ""),
        config,
    )


@dataclass(frozen=True)
class BlendFactory:
    """A gated logit blend of two learners tuned on the same features.

    Both learners are tuned on the same chronological splits; their
    out-of-fold margins for every grid setting feed ``forward_gate``. When the gate drops the blend,
    the fitted provider declines every prediction with ``blend_<status>``
    rather than substituting either component.
    """

    learners: tuple[Learner, Learner]
    name: str = "blend"
    features: FeatureConfig = FeatureConfig()
    tuning: TuningConfig = TuningConfig()
    blend: BlendConfig = BlendConfig()

    @property
    def config_digest(self) -> str:
        return digest_json(
            {
                "model": BLEND_MODEL,
                "features": self.features.to_dict(),
                "tuning": self.tuning.to_dict(),
                "blend": self.blend.to_dict(),
                "learners": [learner.to_dict() for learner in self.learners],
            }
        )

    def fit(self, window: TrainingWindow) -> CandidateProvider:
        features = fit_features(window, self.features)
        train = design(features.preprocessor, features.training_rows)
        if not train:
            return CandidateProvider(
                features=features,
                preprocessor=features.preprocessor,
                model=None,
                kind=BLEND_MODEL,
                model_version=_version(BLEND_MODEL, features, "untrained"),
                training_rows=0,
                refusal="untrained_candidate",
            )
        splits = chronological_splits(features, window, self.tuning)
        first, second = (tune(learner, splits, train, self.tuning) for learner in self.learners)
        if not (first.tuned and second.tuned):
            decision = BlendDecision("dropped_untuned_component", None, 0)
        else:
            # Same splits, same row order: the out-of-fold rows line up.
            assert [row.match_id for row in first.out_of_fold] == [
                row.match_id for row in second.out_of_fold
            ]
            decision = forward_gate(
                [row.season for row in first.out_of_fold],
                [row.outcome for row in first.out_of_fold],
                first.grid,
                second.grid,
                (first.label, second.label),
                self.blend,
            )
        model = None
        weight = "none"
        if decision.kept and decision.weight is not None:
            model = BlendModel(first.model, second.model, decision.weight)
            weight = f"{decision.weight:g}"
        detail = (
            f"[{self.learners[0].kind}:{first.label}]+[{self.learners[1].kind}:{second.label}]"
            f":weight={weight}:{decision.status}"
        )
        return CandidateProvider(
            features=features,
            preprocessor=features.preprocessor,
            model=model,
            kind=BLEND_MODEL,
            model_version=_version(BLEND_MODEL, features, detail),
            training_rows=len(train),
            warnings=_warnings(features, (first, second)),
            refusal=None if model is not None else f"blend_{decision.status}",
            tuned=(first, second),
            training_design=train,
            gate=decision,
        )


# --- artifacts ------------------------------------------------------------------


def _exact(value: float | None) -> str | None:
    return None if value is None else float(value).hex()


def elo_record(parameters: EloParameters) -> dict[str, Any]:
    """Lossless, JSON-safe Elo settings (floats as hex, infinity included);
    ``EloParameters.label()`` rounds and stays for display only."""
    return {
        "k": _exact(parameters.k),
        "half_life_days": _exact(parameters.half_life_days),
        "shrinkage": _exact(parameters.shrinkage),
        "slope_bo3": _exact(parameters.slope_bo3),
        "slope_bo5": _exact(parameters.slope_bo5),
        "format_effect": parameters.format_effect,
        "format_decision": parameters.format_decision,
        "tuned": parameters.tuned,
        "tuning_rows": parameters.tuning_rows,
        "tuning_log_loss": _exact(parameters.tuning_log_loss),
    }


def _payload_digest(payload: Mapping[str, Any]) -> str:
    return digest_json(payload)


def save_artifact(provider: CandidateProvider, path: Path) -> str:
    """Write a checksummed artifact; returns the payload digest.

    Refuses (``ArtifactUntrained``) a candidate that declines predictions, so
    no stored file can stand for a model that was never trained.
    """
    if not provider.trained or provider.model is None:
        raise ArtifactUntrained(
            f"candidate has no trained model ({provider.refusal or 'untrained_candidate'})"
        )
    features = provider.features
    payload = {
        "kind": provider.kind,
        "model_version": provider.model_version,
        "trained": True,
        "training_rows": provider.training_rows,
        "warnings": list(provider.warnings),
        "feature_version": FEATURE_VERSION,
        "feature_config_digest": digest_json(features.config.to_dict()),
        "elo_parameters": elo_record(features.elo_parameters),
        "training_cutoff": provider.training_cutoff.isoformat(),
        "training_matches": sorted(provider.training_matches),
        "preprocessor": provider.preprocessor.to_dict(),
        "model": provider.model.to_dict(),
    }
    digest = _payload_digest(payload)
    document = {"schema": ARTIFACT_SCHEMA, "sha256": digest, "payload": payload}
    path.write_text(json.dumps(document, sort_keys=True, allow_nan=False), encoding="utf-8")
    return digest


def _read_payload(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ArtifactMissing(f"no candidate artifact at {path}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise ArtifactCorrupt(f"unreadable candidate artifact at {path}: {exc}") from exc
    try:
        document = json.loads(text)
    except ValueError as exc:
        raise ArtifactCorrupt(f"candidate artifact at {path} is not JSON") from exc
    if not isinstance(document, dict) or document.get("schema") != ARTIFACT_SCHEMA:
        raise ArtifactCorrupt(f"candidate artifact at {path} has an unknown schema")
    payload = document.get("payload")
    if not isinstance(payload, dict) or document.get("sha256") != _payload_digest(payload):
        raise ArtifactCorrupt(f"candidate artifact at {path} fails its checksum")
    return payload


def load_artifact(path: Path, features: AsOfFeatures) -> CandidateProvider:
    """Load a stored candidate onto ``features`` (the fold's feature state).

    The stored preprocessor, feature configuration and Elo parameters must
    equal the supplied ones, so predictions are encoded exactly as training
    rows were.
    """
    payload = _read_payload(path)
    if payload.get("trained") is not True:
        raise ArtifactUntrained(f"candidate artifact at {path} holds no trained model")
    rows = payload.get("training_rows")
    if isinstance(rows, bool) or not isinstance(rows, int) or rows < 1:
        raise ArtifactUntrained(f"candidate artifact at {path} has no training rows")
    try:
        kind, version, warnings = payload["kind"], payload["model_version"], payload["warnings"]
        if not all(isinstance(item, str) for item in (kind, version)) or not (
            isinstance(warnings, list) and all(isinstance(item, str) for item in warnings)
        ):
            raise ValueError("malformed artifact metadata")
        preprocessor = FeaturePreprocessor.from_dict(payload["preprocessor"])
        widths = (len(preprocessor.names), len(preprocessor.context_names))
        model = load_model(payload["model"], widths)
        if model.kind != kind:
            raise ValueError("artifact kind does not match its model")
        cutoff = datetime.fromisoformat(payload["training_cutoff"])
        if cutoff.utcoffset() is None:
            raise ValueError("training cutoff must be timezone-aware")
        matches = payload["training_matches"]
        if not isinstance(matches, list) or not all(isinstance(item, str) for item in matches):
            raise ValueError("training matches must be a list of match IDs")
        if len(matches) != rows or len(set(matches)) != rows:
            raise ValueError("training matches must name each training row once")
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ArtifactCorrupt(f"candidate artifact at {path} is malformed: {exc}") from exc
    if features.as_of < cutoff:
        raise ArtifactMismatch(
            f"candidate artifact at {path} was trained through {cutoff.isoformat()}, "
            "after the supplied feature state"
        )
    if (
        payload.get("feature_version") != FEATURE_VERSION
        or payload.get("feature_config_digest") != digest_json(features.config.to_dict())
        or payload.get("elo_parameters") != elo_record(features.elo_parameters)
        or preprocessor != features.preprocessor
    ):
        raise ArtifactMismatch(
            f"candidate artifact at {path} was trained with other features than supplied"
        )
    return CandidateProvider(
        features=features,
        preprocessor=preprocessor,
        model=model,
        kind=kind,
        model_version=version,
        training_rows=rows,
        warnings=tuple(warnings),
        training_cutoff=cutoff,
        training_matches=(MatchId(item) for item in matches),
    )
