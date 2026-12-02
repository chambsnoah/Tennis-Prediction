"""Gradient-boosted tree candidate (XGBoost) on the as-of features.

Needs the ``ml`` extra (NumPy and XGBoost). Without it, fitting or loading
raises ``CandidateUnavailable``; nothing falls back to a ranking or Elo model.
Kept apart from ``candidates`` so the pure-Python modules stay importable and
type-checked without NumPy.

**Orientation.** Trees are not antisymmetric, so the model is trained on every
row in both orientations (vector negated, context block unchanged, outcome
flipped) and predicts the antisymmetrised raw margin
``m(x, c) = (f(x, c) - f(-x, c)) / 2``. A swapped context negates ``x`` and so
negates the margin exactly: the probabilities complement. The symmetric
context block (surface, format, level, round) may enter any split.

**Tuning.** Depth and the number of boosting rounds are chosen on the same
chronological in-window splits as the logistic candidate
(``candidates.tune``); one fit per depth scores every round count in the grid.
Training is single-threaded with no row or column subsampling, so a fit is
deterministic for a given XGBoost build.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from tennis_api.evaluation.candidates import (
    BOOSTED_MODEL,
    CandidateProvider,
    CandidateUnavailable,
    DesignRow,
    TuningConfig,
    calibration_dict,
    fit_candidate,
    register_model_loader,
)
from tennis_api.evaluation.calibration import CalibrationConfig
from tennis_api.evaluation.data import digest_json
from tennis_api.evaluation.features import FeatureConfig
from tennis_api.evaluation.harness import TrainingWindow

try:
    import numpy as np
    import numpy.typing as npt
    import xgboost as xgb
except ImportError as exc:  # the ml extra is optional
    _MISSING: ImportError | None = exc
else:
    _MISSING = None


def _require_ml() -> None:
    """Raise an explicit error naming the missing extra; never substitute."""
    if _MISSING is not None:
        raise CandidateUnavailable(
            "the boosted_tree candidate needs numpy and xgboost (install the ml extra)"
        ) from _MISSING


@dataclass(frozen=True)
class BoostedConfig:
    """Features, tuning grid and fixed booster settings of the tree candidate."""

    features: FeatureConfig = FeatureConfig()
    tuning: TuningConfig = TuningConfig()
    depth_grid: tuple[int, ...] = (2, 3)
    rounds_grid: tuple[int, ...] = (25, 50, 100, 200)
    default_depth: int = 2
    default_rounds: int = 50
    learning_rate: float = 0.1
    min_child_weight: float = 5.0
    reg_lambda: float = 1.0
    seed: int = 0
    calibration: CalibrationConfig | None = None

    def __post_init__(self) -> None:
        integers = (*self.depth_grid, *self.rounds_grid, self.default_depth, self.default_rounds)
        if (
            not self.depth_grid
            or not self.rounds_grid
            or len(set(self.depth_grid)) != len(self.depth_grid)
            or len(set(self.rounds_grid)) != len(self.rounds_grid)
            or any(value < 1 for value in integers)
            or not 0 < self.learning_rate <= 1
            or self.min_child_weight < 0
            or self.reg_lambda < 0
        ):
            raise ValueError("invalid boosted tree configuration")

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": BOOSTED_MODEL,
            "features": self.features.to_dict(),
            "tuning": self.tuning.to_dict(),
            **self.booster_dict(),
            **calibration_dict(self.calibration),
        }

    def booster_dict(self) -> dict[str, Any]:
        return {
            "depth_grid": list(self.depth_grid),
            "rounds_grid": list(self.rounds_grid),
            "default_depth": self.default_depth,
            "default_rounds": self.default_rounds,
            "learning_rate": self.learning_rate,
            "min_child_weight": self.min_child_weight,
            "reg_lambda": self.reg_lambda,
            "seed": self.seed,
        }


def _label(depth: int, rounds: int) -> str:
    return f"depth={depth}:rounds={rounds}"


def _matrix(xs: Sequence[Sequence[float]], contexts: Sequence[Sequence[float]]) -> npt.NDArray[np.float32]:
    """Rows ``x + context`` followed by ``-x + context``."""
    _require_ml()
    rows = [(*x, *c) for x, c in zip(xs, contexts)]
    rows += [(*(-value for value in x), *c) for x, c in zip(xs, contexts)]
    width = len(xs[0]) + len(contexts[0]) if xs else 0
    array: npt.NDArray[np.float32] = np.asarray(rows, dtype=np.float32).reshape(len(rows), width)
    return array


def _antisymmetric(
    booster: xgb.Booster,
    xs: Sequence[Sequence[float]],
    contexts: Sequence[Sequence[float]],
    rounds: int,
) -> list[float]:
    _require_ml()
    data = xgb.DMatrix(_matrix(xs, contexts), nthread=1)
    raw = booster.predict(data, output_margin=True, iteration_range=(0, rounds))
    count = len(xs)
    return [(float(raw[i]) - float(raw[count + i])) / 2 for i in range(count)]


@dataclass(frozen=True, eq=False)
class BoostedModel:
    booster: xgb.Booster = field(repr=False)
    depth: int
    rounds: int
    widths: tuple[int, int]

    @property
    def kind(self) -> str:
        return BOOSTED_MODEL

    def margin(self, x: Sequence[float], context: Sequence[float]) -> float:
        if (len(x), len(context)) != self.widths:
            raise ValueError("feature widths do not match the model")
        (value,) = _antisymmetric(self.booster, [x], [context], self.rounds)
        return value

    def to_dict(self) -> dict[str, Any]:
        raw = self.booster.save_raw(raw_format="json")
        return {
            "kind": BOOSTED_MODEL,
            "depth": self.depth,
            "rounds": self.rounds,
            "widths": list(self.widths),
            "booster": bytes(raw).decode("utf-8"),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], widths: tuple[int, int]) -> BoostedModel:
        _require_ml()
        depth, rounds, raw = data.get("depth"), data.get("rounds"), data.get("booster")
        if (
            not isinstance(depth, int)
            or not isinstance(rounds, int)
            or isinstance(depth, bool)
            or isinstance(rounds, bool)
            or depth < 1
            or rounds < 1
            or not isinstance(raw, str)
            or data.get("widths") != list(widths)
        ):
            raise ValueError("malformed boosted tree model")
        booster = xgb.Booster()
        try:
            booster.load_model(bytearray(raw.encode("utf-8")))
        except xgb.core.XGBoostError as exc:
            raise ValueError(f"unreadable booster: {exc}") from exc
        if booster.num_boosted_rounds() != rounds or booster.num_features() != sum(widths):
            raise ValueError("booster does not match its stored shape")
        return cls(booster, depth, rounds, widths)


register_model_loader(BOOSTED_MODEL, BoostedModel.from_dict)


@dataclass(frozen=True)
class BoostedLearner:
    config: BoostedConfig = BoostedConfig()

    @property
    def kind(self) -> str:
        return BOOSTED_MODEL

    @property
    def labels(self) -> tuple[str, ...]:
        return tuple(
            _label(depth, rounds)
            for depth in self.config.depth_grid
            for rounds in self.config.rounds_grid
        )

    @property
    def default_label(self) -> str:
        return _label(self.config.default_depth, self.config.default_rounds)

    def to_dict(self) -> dict[str, Any]:
        return {"kind": BOOSTED_MODEL, **self.config.booster_dict()}

    def _train(self, train: Sequence[DesignRow], depth: int, rounds: int) -> xgb.Booster:
        _require_ml()
        if not train:
            raise ValueError("cannot fit a model without training rows")
        config = self.config
        outcomes = [row.outcome for row in train]
        data = xgb.DMatrix(
            _matrix([row.x for row in train], [row.context for row in train]),
            label=[*outcomes, *(1 - outcome for outcome in outcomes)],
            nthread=1,
        )
        params = {
            "objective": "binary:logistic",
            "eval_metric": "logloss",
            "tree_method": "hist",
            "max_depth": depth,
            "eta": config.learning_rate,
            "min_child_weight": config.min_child_weight,
            "lambda": config.reg_lambda,
            "base_score": 0.5,
            "subsample": 1.0,
            "colsample_bytree": 1.0,
            "nthread": 1,
            "seed": config.seed,
            "verbosity": 0,
        }
        booster: xgb.Booster = xgb.train(params, data, num_boost_round=rounds)
        return booster

    def fit(self, train: Sequence[DesignRow], label: str) -> BoostedModel:
        settings = {
            _label(depth, rounds): (depth, rounds)
            for depth in (*self.config.depth_grid, self.config.default_depth)
            for rounds in (*self.config.rounds_grid, self.config.default_rounds)
        }
        depth, rounds = settings[label]
        booster = self._train(train, depth, rounds)
        return BoostedModel(booster, depth, rounds, (len(train[0].x), len(train[0].context)))

    def path_margins(
        self, train: Sequence[DesignRow], test: Sequence[DesignRow]
    ) -> dict[str, list[float]]:
        result: dict[str, list[float]] = {}
        xs = [row.x for row in test]
        contexts = [row.context for row in test]
        for depth in self.config.depth_grid:
            booster = self._train(train, depth, max(self.config.rounds_grid))
            for rounds in self.config.rounds_grid:
                result[_label(depth, rounds)] = (
                    _antisymmetric(booster, xs, contexts, rounds) if test else []
                )
        return result


@dataclass(frozen=True)
class BoostedTreeFactory:
    """One XGBoost candidate per fold; ``fit`` fails without the ml extra."""

    name: str = "boosted_tree"
    config: BoostedConfig = BoostedConfig()

    @property
    def learner(self) -> BoostedLearner:
        return BoostedLearner(self.config)

    @property
    def config_digest(self) -> str:
        return digest_json(self.config.to_dict())

    def fit(self, window: TrainingWindow) -> CandidateProvider:
        _require_ml()
        config = self.config
        return fit_candidate(
            self.learner,
            window,
            config.features,
            config.tuning,
            config.calibration,
            self.config_digest,
        )
