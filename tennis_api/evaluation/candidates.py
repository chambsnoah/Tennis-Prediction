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
  earlier tuning seasons' results released before it started. Otherwise it
  declines every prediction. With ``calibration``, a kept blend's margin is
  calibrated on out-of-fold blended margins built with those same forward
  choices (``calibrate_blend``).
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

**Calibration.** With ``calibration`` in its configuration, a candidate maps
its margin through a swap-exact calibrator fitted on the tuning seasons'
out-of-fold margins (``tennis_api.evaluation.calibration``) and declines with
``calibration_<status>`` when that cannot be validated. A blend is calibrated
only once its gate keeps it.

**Artifacts.** ``save_artifact`` writes a checksummed JSON file holding the
model, the fitted preprocessor, the feature configuration, the exact Elo
settings, the calibration, the lineage (training-data digest, seed, code,
configuration, schema and package versions), the training cutoff and the
training match IDs it was trained with;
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
from importlib import metadata
import json
import math
from pathlib import Path
import platform
from typing import Any, Callable, Collection, Final, Iterable, Mapping, Protocol, Sequence

from tennis_api.evaluation.calibration import (
    CALIBRATION_VERSION,
    Calibration,
    CalibrationConfig,
    CalibrationDecision,
    calibrator_from_dict,
    select_calibration,
    sigmoid,
)
from tennis_api.evaluation.data import CUTOFF_POLICY, digest_json, event_cutoff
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
from tennis_api.evaluation.harness import HARNESS_VERSION, PredictionUnavailable, TrainingWindow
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
ARTIFACT_SCHEMA = "match_candidate_artifact/2"
# Earlier schemas: recognised, checksummed files that this code cannot load.
OLDER_ARTIFACT_SCHEMAS = ("match_candidate_artifact/1",)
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
        return blended_margin(
            self.weight, self.first.margin(x, context), self.second.margin(x, context)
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
    calibration: CalibrationConfig | None = None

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
            **calibration_dict(self.calibration),
        }


def calibration_dict(config: CalibrationConfig | None) -> dict[str, Any]:
    """The calibration entry of a factory configuration; absent when the
    candidate is uncalibrated, so uncalibrated digests are unchanged."""
    return {} if config is None else {"calibration": config.to_dict()}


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
        information=tuple(
            snapshot for snapshot in window.information if snapshot.event_id in kept_events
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
        calibration: Calibration | None = None,
        lineage: Mapping[str, Any] | None = None,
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
        self.calibration = calibration
        self.lineage = None if lineage is None else dict(lineage)

    @property
    def calibration_version(self) -> str | None:
        """``None`` only for a candidate built without calibration."""
        return None if self.calibration is None else self.calibration.version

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
        probability = (
            sigmoid(margin)
            if self.calibration is None
            else self.calibration.calibrator.probability(margin)
        )
        return MatchProbability(
            player1_id=context.player1_id,
            player2_id=context.player2_id,
            player1_win_probability=probability,
            model_version=self.model_version,
            calibration_version=self.calibration_version,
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


def window_digest(window: TrainingWindow) -> str:
    """Order-independent SHA-256 of every record a fit could read."""

    def records(items: Iterable[Any]) -> list[Any]:
        return sorted((item.to_dict() for item in items), key=digest_json)

    payload = {
        "events": records(window.events),
        "matches": records(window.matches),
        "rankings": records(window.rankings),
        "statistics": records(window.statistics),
    }
    if window.information:
        # Only when present, so windows without information keep their digest.
        payload["information"] = records(window.information)
    return digest_json(payload)


def training_lineage(window: TrainingWindow, config_digest: str) -> dict[str, Any]:
    """What a fit was trained on and with: fold, window cutoff, seed, data
    digest, cutoff policy and the factory's configuration digest."""
    return {
        "fold": window.fold.to_dict(),
        "window_cutoff": window.cutoff.isoformat(),
        "seed": window.seed,
        "training_data_digest": window_digest(window),
        "cutoff_policy": CUTOFF_POLICY,
        "config_digest": config_digest,
    }


def released_rows(tuned: TunedModel, splits: Sequence[Split]) -> dict[int, list[int]]:
    """For each tuning season, the indices of ``tuned``'s out-of-fold rows its
    split trained on: earlier-season results released before it started."""
    known = {}
    for split in splits:
        released = {row.match_id for row in split.train}
        known[split.season] = [
            index for index, row in enumerate(tuned.out_of_fold) if row.match_id in released
        ]
    return known


def calibrate(
    tuned: TunedModel, splits: Sequence[Split], config: CalibrationConfig
) -> Calibration | CalibrationDecision:
    """Calibrate on ``tuned``'s out-of-fold margins only (tuning seasons of the
    training window); a failed decision when there is no such evidence.

    Each scored season sees only the earlier out-of-fold rows its split
    trained on, i.e. results released before that season started.
    """
    if not tuned.tuned:
        return CalibrationDecision("untuned_model", None, 0)
    return select_calibration(
        [row.season for row in tuned.out_of_fold],
        [row.outcome for row in tuned.out_of_fold],
        tuned.grid,
        tuned.label,
        config,
        known=released_rows(tuned, splits),
    )


def fit_candidate(
    learner: Learner,
    window: TrainingWindow,
    feature_config: FeatureConfig,
    tuning: TuningConfig,
    calibration: CalibrationConfig | None = None,
    config_digest: str = "",
) -> CandidateProvider:
    """Fit features, tune ``learner`` inside the window, refit on all rows and,
    with ``calibration``, calibrate on the out-of-fold tuning margins.

    A calibration that cannot be validated makes the candidate decline
    (``calibration_<status>``); it never answers uncalibrated instead.
    """
    features = fit_features(window, feature_config)
    lineage = training_lineage(window, config_digest)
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
            lineage=lineage,
        )
    splits = chronological_splits(features, window, tuning)
    tuned = tune(learner, splits, train, tuning)
    status = "tuned" if tuned.tuned else "untuned_defaults"
    fitted: Calibration | None = None
    refusal: str | None = None
    if calibration is not None:
        result = calibrate(tuned, splits, calibration)
        if isinstance(result, CalibrationDecision):
            refusal = f"calibration_{result.status}"
        else:
            fitted = result
    return CandidateProvider(
        features=features,
        preprocessor=features.preprocessor,
        model=tuned.model,
        kind=learner.kind,
        model_version=_version(learner.kind, features, f"{tuned.label}:{status}"),
        training_rows=len(train),
        warnings=_warnings(features, (tuned,)),
        refusal=refusal,
        tuned=(tuned,),
        training_design=train,
        calibration=fitted,
        lineage=lineage,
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
        config = self.config
        return fit_candidate(
            self.learner,
            window,
            config.features,
            config.tuning,
            config.calibration,
            self.config_digest,
        )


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


@dataclass(frozen=True)
class BlendChoice:
    """The settings one scored tuning season is scored with: each learner's
    grid label, the blend weight and the better single learner (weight 0 or
    1), all chosen on earlier seasons' known rows."""

    labels: tuple[str, str]
    weight: float
    single: float


def _known_earlier(
    seasons: Sequence[int], season: int, known: Mapping[int, Collection[int]] | None
) -> list[int]:
    """Rows of seasons before ``season`` whose results were released before it
    started (every earlier row without ``known``)."""
    allowed = None if known is None else set(known.get(season, ()))
    return [
        i for i, item in enumerate(seasons) if item < season and (allowed is None or i in allowed)
    ]


def forward_choices(
    seasons: Sequence[int],
    outcomes: Sequence[int],
    first: Mapping[str, Sequence[float]],
    second: Mapping[str, Sequence[float]],
    config: BlendConfig = BlendConfig(),
    *,
    known: Mapping[int, Collection[int]] | None = None,
) -> dict[int, BlendChoice | None]:
    """Each tuning season after the first, mapped to the ``BlendChoice`` made on
    its known earlier rows only (``None`` when it has none).

    Both ``forward_gate`` and ``calibrate_blend`` score a season with these
    choices, so the calibration of a scored season sees exactly the settings
    the gate scored it with. Every loss is an exact sum, so row order never
    changes a choice; ties go to the earlier grid entry.
    """
    # The two single components, in grid order, so ties break as the weights do.
    singles = tuple(dict.fromkeys((*(w for w in config.weights if w in (0.0, 1.0)), 0.0, 1.0)))
    choices: dict[int, BlendChoice | None] = {}
    for season in sorted(set(seasons))[1:]:
        earlier = _known_earlier(seasons, season, known)
        if not earlier:
            choices[season] = None
            continue
        labels = (_select(first, outcomes, earlier), _select(second, outcomes, earlier))
        history = [
            BlendRow(seasons[i], outcomes[i], first[labels[0]][i], second[labels[1]][i])
            for i in earlier
        ]
        choices[season] = BlendChoice(
            labels, _best_weight(history, config.weights), _best_weight(history, singles)
        )
    return choices


def blended_margin(weight: float, first: float, second: float) -> float:
    """The blend's logit margin, computed exactly as ``BlendModel.margin``."""
    return weight * first + (1 - weight) * second


def forward_gate(
    seasons: Sequence[int],
    outcomes: Sequence[int],
    first: Mapping[str, Sequence[float]],
    second: Mapping[str, Sequence[float]],
    final: tuple[str, str],
    config: BlendConfig = BlendConfig(),
    *,
    known: Mapping[int, Collection[int]] | None = None,
) -> BlendDecision:
    """Decide from out-of-fold margins whether a blend helps, forward only.

    ``first`` and ``second`` map each component's grid labels to their
    out-of-fold margins, aligned with ``seasons`` and ``outcomes``. Every tuning
    season after the first is scored with each component's grid label, the
    blend weight and the better single component, all chosen on the rows of
    earlier tuning seasons only (``forward_choices``). Those rows' margins come
    from models fitted before them, so no outcome of the scored season or a
    later one reaches a choice it is scored with. ``known`` maps a scored
    season to the row indices whose results were released before it started
    (a late final published after the cutoff is not known yet); without it
    every earlier-season row counts. A scored season with no known earlier
    row drops the blend (``dropped_insufficient_rows``). The blend is kept
    only if the mean per-row gain is more than ``min_z`` standard errors above
    zero; the final weight is then chosen on all rows with the ``final``
    labels the components use.
    """
    ordered = sorted(set(seasons))
    if len(ordered) < 2:
        return BlendDecision("dropped_unvalidated", None, 0)
    scored = [i for i, season in enumerate(seasons) if season > ordered[0]]
    if len(scored) < config.min_rows:
        return BlendDecision("dropped_insufficient_rows", None, len(scored))
    choices = forward_choices(seasons, outcomes, first, second, config, known=known)
    gains: list[float] = []
    season_gains: list[tuple[int, float]] = []
    for season in ordered[1:]:
        choice = choices[season]
        if choice is None:
            return BlendDecision("dropped_insufficient_rows", None, len(scored))
        a, b = first[choice.labels[0]], second[choice.labels[1]]
        held = [
            margin_log_loss(blended_margin(choice.single, a[i], b[i]), outcomes[i])
            - margin_log_loss(blended_margin(choice.weight, a[i], b[i]), outcomes[i])
            for i, item in enumerate(seasons)
            if item == season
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
    final_rows = [
        BlendRow(seasons[i], outcomes[i], first[final[0]][i], second[final[1]][i])
        for i in range(len(seasons))
    ]
    weight = _best_weight(final_rows, config.weights)
    return BlendDecision("kept", weight, len(gains), mean, error, tuple(season_gains))


def _blend_label(labels: tuple[str, str], weight: float) -> str:
    """An exact, unambiguous grid label for one blend setting."""
    return json.dumps([labels[0], labels[1], float(weight).hex()])


def calibrate_blend(
    seasons: Sequence[int],
    outcomes: Sequence[int],
    first: Mapping[str, Sequence[float]],
    second: Mapping[str, Sequence[float]],
    final: tuple[str, str],
    weight: float,
    config: CalibrationConfig,
    blend: BlendConfig = BlendConfig(),
    *,
    known: Mapping[int, Collection[int]] | None = None,
) -> Calibration | CalibrationDecision:
    """Calibrate a kept blend's margin on out-of-fold blended margins, forward only.

    Each scored tuning season's calibrator is fitted on, and applied to, the
    blended margins with the learner labels and blend weight
    ``forward_choices`` chose for that season: on earlier seasons' rows whose
    results were released before it started (``known``), never on its own
    season or a later one. ``select_calibration`` then validates forward on
    those margins with the same ``known`` rows. The final calibrator is fitted
    on every out-of-fold row's blended margin with the ``final`` labels and
    ``weight`` the fitted blend uses, so it maps the final blend margin. A
    season without known earlier rows fails (``insufficient_rows``).
    """
    choices = forward_choices(seasons, outcomes, first, second, blend, known=known)
    settings: dict[str, tuple[tuple[str, str], float]] = {
        _blend_label(final, weight): (final, weight)
    }
    season_labels: dict[int, str] = {}
    for season, choice in choices.items():
        if choice is None:
            scored = sum(1 for item in seasons if item > min(seasons))
            return CalibrationDecision("insufficient_rows", None, scored)
        label = _blend_label(choice.labels, choice.weight)
        settings[label] = (choice.labels, choice.weight)
        season_labels[season] = label
    grid = {
        label: [
            blended_margin(chosen, a, b)
            for a, b in zip(first[labels[0]], second[labels[1]])
        ]
        for label, (labels, chosen) in settings.items()
    }
    return select_calibration(
        seasons,
        outcomes,
        grid,
        _blend_label(final, weight),
        config,
        known=known,
        season_labels=season_labels,
    )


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
    calibration: CalibrationConfig | None = None

    @property
    def config_digest(self) -> str:
        return digest_json(
            {
                "model": BLEND_MODEL,
                "features": self.features.to_dict(),
                "tuning": self.tuning.to_dict(),
                "blend": self.blend.to_dict(),
                "learners": [learner.to_dict() for learner in self.learners],
                **calibration_dict(self.calibration),
            }
        )

    def fit(self, window: TrainingWindow) -> CandidateProvider:
        features = fit_features(window, self.features)
        lineage = training_lineage(window, self.config_digest)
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
                lineage=lineage,
            )
        splits = chronological_splits(features, window, self.tuning)
        first, second = (tune(learner, splits, train, self.tuning) for learner in self.learners)
        seasons = [row.season for row in first.out_of_fold]
        outcomes = [row.outcome for row in first.out_of_fold]
        known = released_rows(first, splits)
        if not (first.tuned and second.tuned):
            decision = BlendDecision("dropped_untuned_component", None, 0)
        else:
            # Same splits, same row order: the out-of-fold rows line up.
            assert [row.match_id for row in first.out_of_fold] == [
                row.match_id for row in second.out_of_fold
            ]
            decision = forward_gate(
                seasons,
                outcomes,
                first.grid,
                second.grid,
                (first.label, second.label),
                self.blend,
                known=known,
            )
        model = None
        weight = "none"
        fitted: Calibration | None = None
        refusal: str | None = f"blend_{decision.status}"
        if decision.kept and decision.weight is not None:
            model = BlendModel(first.model, second.model, decision.weight)
            weight = f"{decision.weight:g}"
            refusal = None
            if self.calibration is not None:
                result = calibrate_blend(
                    seasons,
                    outcomes,
                    first.grid,
                    second.grid,
                    (first.label, second.label),
                    decision.weight,
                    self.calibration,
                    self.blend,
                    known=known,
                )
                if isinstance(result, CalibrationDecision):
                    refusal = f"calibration_{result.status}"
                else:
                    fitted = result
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
            refusal=refusal,
            tuned=(first, second),
            training_design=train,
            gate=decision,
            calibration=fitted,
            lineage=lineage,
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


SCHEMAS: Final[Mapping[str, str]] = {
    "artifact": ARTIFACT_SCHEMA,
    "features": FEATURE_VERSION,
    "calibration": CALIBRATION_VERSION,
    "harness": HARNESS_VERSION,
}
# Packages whose version can change a stored model's predictions, by model kind.
_MODEL_PACKAGES: Final[Mapping[str, tuple[str, ...]]] = {BOOSTED_MODEL: ("numpy", "xgboost")}


class _Unchecked:
    """Sentinel: ``load_artifact`` does not compare the calibration config."""


UNCHECKED: Final = _Unchecked()


def _model_kinds(stored: Mapping[str, Any]) -> set[str]:
    kinds = {str(stored.get("kind"))}
    for component in stored.get("components", ()) or ():
        if isinstance(component, Mapping):
            kinds |= _model_kinds(component)
    return kinds


def model_dependencies(stored: Mapping[str, Any]) -> dict[str, str | None]:
    """Installed versions of the packages the stored model's kinds need
    (``None`` when absent); pure-Python models need none."""
    packages = sorted(
        {package for kind in _model_kinds(stored) for package in _MODEL_PACKAGES.get(kind, ())}
    )
    result: dict[str, str | None] = {}
    for package in packages:
        try:
            result[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            result[package] = None
    return result


def _calibration_record(calibration: Calibration | None) -> dict[str, Any] | None:
    if calibration is None:
        return None
    decision = calibration.decision
    return {
        "config": calibration.config.to_dict(),
        "calibrator": calibration.calibrator.to_dict(),
        "status": decision.status,
        "rows": decision.rows,
        "version": calibration.version,
        "decision": calibration.decision_record(),
    }


def save_artifact(provider: CandidateProvider, path: Path, *, code_version: str) -> str:
    """Write a checksummed artifact; returns the payload digest.

    The payload binds the model, preprocessor, feature configuration, exact
    Elo settings, calibrator (with its configuration and decision), training
    cutoff and match IDs, and the lineage: fold, window cutoff, seed,
    training-data digest, cutoff policy, factory configuration digest,
    ``code_version``, schema versions and the package versions the model
    needs. Nothing time-dependent is stored, so equal inputs give an equal
    digest. Refuses (``ArtifactUntrained``) a candidate that declines
    predictions, so no stored file can stand for a model that was never
    trained or a calibration that failed.
    """
    if not provider.trained or provider.model is None:
        raise ArtifactUntrained(
            f"candidate has no trained model ({provider.refusal or 'untrained_candidate'})"
        )
    if provider.lineage is None:
        raise ArtifactError("candidate has no training lineage")
    if not code_version.strip():
        raise ValueError("a code version is required")
    features = provider.features
    model = provider.model.to_dict()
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
        "model": model,
        "calibration": _calibration_record(provider.calibration),
        "lineage": {
            **provider.lineage,
            "code_version": code_version,
            "schemas": dict(SCHEMAS),
            "python": platform.python_version(),
            "dependencies": model_dependencies(model),
        },
    }
    digest = _payload_digest(payload)
    document = {"schema": ARTIFACT_SCHEMA, "sha256": digest, "payload": payload}
    path.write_text(json.dumps(document, sort_keys=True, allow_nan=False), encoding="utf-8")
    return digest


def _read_document(path: Path) -> object:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ArtifactMissing(f"no candidate artifact at {path}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise ArtifactCorrupt(f"unreadable candidate artifact at {path}: {exc}") from exc
    try:
        document: object = json.loads(text)
    except ValueError as exc:
        raise ArtifactCorrupt(f"candidate artifact at {path} is not JSON") from exc
    return document


def _checked_payload(document: object, path: Path | str) -> tuple[str, dict[str, Any]]:
    schema = document.get("schema") if isinstance(document, dict) else None
    if schema != ARTIFACT_SCHEMA and schema not in OLDER_ARTIFACT_SCHEMAS:
        raise ArtifactCorrupt(f"candidate artifact at {path} has an unknown schema")
    assert isinstance(document, dict)
    payload = document.get("payload")
    if not isinstance(payload, dict) or document.get("sha256") != _payload_digest(payload):
        raise ArtifactCorrupt(f"candidate artifact at {path} fails its checksum")
    if schema != ARTIFACT_SCHEMA:
        raise ArtifactMismatch(
            f"candidate artifact at {path} uses the older schema {schema}; "
            f"retrain and save it as {ARTIFACT_SCHEMA}"
        )
    return str(document["sha256"]), payload


def _number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("expected a finite number")
    return float(value)


def _integer(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("expected an integer")
    return value


def _pairs(value: object, width: int) -> list[list[Any]]:
    if not isinstance(value, list) or not all(
        isinstance(item, list) and len(item) == width for item in value
    ):
        raise ValueError("malformed calibration decision")
    return value


def _stored_decision(
    record: object, status: str, rows: int, method: str, config: CalibrationConfig
) -> CalibrationDecision:
    """Decode and check the stored decision; ``ValueError`` when malformed or
    inconsistent with the calibrator, status, rows or configuration."""
    if not isinstance(record, dict) or set(record) != set(
        CalibrationDecision("fitted", None, 0).to_dict()
    ):
        raise ValueError("malformed calibration decision")
    if record["status"] != status or record["rows"] != rows or record["method"] != method:
        raise ValueError("calibration decision does not match its calibrator")
    season_methods = tuple(
        (_integer(season), str(item)) for season, item in _pairs(record["season_methods"], 2)
    )
    season_losses = tuple(
        (_integer(season), _number(before), _number(after))
        for season, before, after in _pairs(record["season_losses"], 3)
    )
    method_losses = tuple(
        (str(item), _number(loss)) for item, loss in _pairs(record["method_losses"], 2)
    )
    compared = {item for item, _ in method_losses}
    if (
        not season_methods
        or [season for season, _ in season_methods] != [season for season, _, _ in season_losses]
        or not compared <= set(config.methods)
        or not {item for _, item in season_methods} <= {*config.methods, "identity"}
        or (status == "fitted" and method not in compared)
        or not all(isinstance(record[key], dict) for key in ("pre", "post"))
    ):
        raise ValueError("calibration decision is inconsistent")
    return CalibrationDecision(
        status,
        method,
        rows,
        _number(record["gain"]),
        _number(record["standard_error"]),
        season_methods,
        season_losses,
        method_losses,
    )


def _stored_calibration(stored: object) -> Calibration | None:
    """Rebuild a stored calibration; ``ValueError`` when it is malformed or
    its version does not match its calibrator, configuration and decision."""
    if stored is None:
        return None
    if not isinstance(stored, dict):
        raise ValueError("calibration must be an object or null")
    raw = stored["config"]
    if not isinstance(raw, dict) or not isinstance(raw.get("methods"), list):
        raise ValueError("malformed calibration configuration")
    config = CalibrationConfig(
        methods=tuple(raw["methods"]),
        default_method=raw["default_method"],
        min_rows=raw["min_rows"],
        isotonic_min_rows=raw["isotonic_min_rows"],
        min_z=raw["min_z"],
        floor=raw["floor"],
        iterations=raw["iterations"],
    )
    if config.to_dict() != raw:
        raise ValueError("malformed calibration configuration")
    calibrator = calibrator_from_dict(stored["calibrator"])
    status, rows = stored["status"], stored["rows"]
    if status not in ("fitted", "identity_retained") or (status == "fitted") == (
        calibrator.method == "identity"
    ):
        raise ValueError("calibration status does not match its calibrator")
    if status == "fitted" and calibrator.method not in config.methods:
        raise ValueError("the fitted method is not one the configuration allows")
    if isinstance(rows, bool) or not isinstance(rows, int) or rows < config.min_rows:
        raise ValueError("calibration rows are below the configured minimum")
    decision = _stored_decision(stored["decision"], status, rows, calibrator.method, config)
    calibration = Calibration(calibrator, decision, config, record=dict(stored["decision"]))
    if stored["version"] != calibration.version:
        raise ValueError("calibration version does not match its calibrator")
    return calibration


_LINEAGE_STRINGS = (
    "training_data_digest",
    "code_version",
    "config_digest",
    "cutoff_policy",
    "window_cutoff",
    "python",
)


def _stored_lineage(lineage: object, training_cutoff: datetime) -> dict[str, Any]:
    """Check every lineage field's presence and type; ``ValueError`` if not."""
    if not isinstance(lineage, dict) or set(lineage) != {
        *_LINEAGE_STRINGS,
        "fold",
        "seed",
        "schemas",
        "dependencies",
    }:
        raise ValueError("malformed lineage")
    if not all(isinstance(lineage[key], str) for key in _LINEAGE_STRINGS):
        raise ValueError("malformed lineage")
    _integer(lineage["seed"])
    fold = lineage["fold"]
    if (
        not isinstance(fold, dict)
        or set(fold) != {"name", "partition", "train_seasons", "eval_season"}
        or not isinstance(fold["name"], str)
        or not isinstance(fold["partition"], str)
        or not isinstance(fold["train_seasons"], list)
        or len(fold["train_seasons"]) != 2
        or not all(
            isinstance(item, int) and not isinstance(item, bool) for item in fold["train_seasons"]
        )
    ):
        raise ValueError("malformed lineage fold")
    _integer(fold["eval_season"])
    schemas, dependencies = lineage["schemas"], lineage["dependencies"]
    if not isinstance(schemas, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in schemas.items()
    ):
        raise ValueError("malformed lineage schemas")
    if not isinstance(dependencies, dict) or not all(
        isinstance(key, str) and (value is None or isinstance(value, str))
        for key, value in dependencies.items()
    ):
        raise ValueError("malformed lineage dependencies")
    if datetime.fromisoformat(lineage["window_cutoff"]) != training_cutoff:
        raise ValueError("lineage window cutoff differs from the training cutoff")
    return lineage


def load_artifact(
    path: Path,
    features: AsOfFeatures,
    *,
    expected_digest: str | None = None,
    calibration: CalibrationConfig | None | _Unchecked = UNCHECKED,
    code_version: str | None = None,
    window: TrainingWindow | None = None,
) -> CandidateProvider:
    """Load a stored candidate onto ``features`` (the fold's feature state).

    The stored preprocessor, feature configuration and Elo parameters must
    equal the supplied ones, so predictions are encoded exactly as training
    rows were. The trust boundary is the digest: pass ``expected_digest``
    from a trusted record (the model registry's ``artifact_sha256``) and any
    other file, even a re-signed one, raises ``ArtifactMismatch``. Passing
    ``calibration`` (a configuration, or ``None`` for an uncalibrated
    candidate), ``code_version`` or the training ``window`` also raises
    ``ArtifactMismatch`` when the artifact was built otherwise. A model whose
    packages (NumPy, XGBoost) are installed at other versions than recorded
    raises ``ArtifactMismatch`` too, since its predictions could differ.
    """
    return load_artifact_document(
        _read_document(path),
        features,
        path=path,
        expected_digest=expected_digest,
        calibration=calibration,
        code_version=code_version,
        window=window,
    )


def load_artifact_document(
    document: object,
    features: AsOfFeatures,
    *,
    path: Path | str = "<memory>",
    expected_digest: str | None = None,
    calibration: CalibrationConfig | None | _Unchecked = UNCHECKED,
    code_version: str | None = None,
    window: TrainingWindow | None = None,
) -> CandidateProvider:
    """``load_artifact`` for an already parsed document; ``path`` only names it
    in errors. Every check is the same."""
    digest, payload = _checked_payload(document, path)
    if expected_digest is not None and digest != expected_digest:
        raise ArtifactMismatch(f"candidate artifact at {path} is not the expected artifact")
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
        stored_calibration = _stored_calibration(payload["calibration"])
        lineage = _stored_lineage(payload["lineage"], cutoff)
        dependencies = lineage["dependencies"]
        schemas = lineage["schemas"]
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        # CalibrationError is a ValueError: a malformed calibrator is corrupt.
        raise ArtifactCorrupt(f"candidate artifact at {path} is malformed: {exc}") from exc
    if schemas != dict(SCHEMAS) or lineage["cutoff_policy"] != CUTOFF_POLICY:
        raise ArtifactMismatch(
            f"candidate artifact at {path} was built under other schema versions or cutoff policy"
        )
    if dependencies != model_dependencies(payload["model"]):
        raise ArtifactMismatch(
            f"candidate artifact at {path} needs package versions {dependencies}, "
            f"installed {model_dependencies(payload['model'])}"
        )
    if not isinstance(calibration, _Unchecked):
        expected = None if calibration is None else calibration.to_dict()
        found = None if stored_calibration is None else stored_calibration.config.to_dict()
        if expected != found:
            raise ArtifactMismatch(
                f"candidate artifact at {path} is "
                + ("uncalibrated" if found is None else "calibrated otherwise")
                + " than expected"
            )
    if code_version is not None and lineage["code_version"] != code_version:
        raise ArtifactMismatch(f"candidate artifact at {path} was built by other code")
    if window is not None and (
        lineage["training_data_digest"] != window_digest(window)
        or lineage["fold"] != window.fold.to_dict()
        or datetime.fromisoformat(lineage["window_cutoff"]) != window.cutoff
        or lineage["seed"] != window.seed
    ):
        raise ArtifactMismatch(
            f"candidate artifact at {path} was trained on another window or other data"
        )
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
        calibration=stored_calibration,
        lineage={
            key: value
            for key, value in lineage.items()
            if key not in ("code_version", "schemas", "python", "dependencies")
        },
    )
