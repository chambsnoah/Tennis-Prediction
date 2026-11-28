"""Proper scoring rules, reliability curves and event-cluster bootstrap intervals.

Pure Python so the strict type gate and every supported interpreter cover it.
Outcomes are 1 when player1 wins. Intervals resample whole events, because
matches within one event share a draw and conditions and are not independent.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import random
from typing import Any, Sequence

EPSILON = 1e-15
INTERVAL_LEVEL = 0.95
METRIC_NAMES = ("log_loss", "brier", "accuracy", "ece")


@dataclass(frozen=True)
class ReliabilityBin:
    lower: float
    upper: float
    count: int
    mean_probability: float | None
    observed_rate: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "lower": self.lower,
            "upper": self.upper,
            "count": self.count,
            "mean_probability": self.mean_probability,
            "observed_rate": self.observed_rate,
        }


@dataclass(frozen=True)
class Interval:
    low: float
    high: float


@dataclass(frozen=True)
class MetricSummary:
    """Point estimates, 95% event-cluster bootstrap intervals and reliability.

    ``calibration_in_the_large`` is mean predicted minus observed rate. Empty
    samples report ``None`` metrics. ``low_sample`` marks fewer matches than the
    registered minimum; treat those estimates as descriptive only.
    """

    matches: int
    events: int
    log_loss: float | None
    brier: float | None
    accuracy: float | None
    ece: float | None
    calibration_in_the_large: float | None
    intervals: dict[str, Interval]
    reliability: tuple[ReliabilityBin, ...]
    low_sample: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "matches": self.matches,
            "events": self.events,
            "log_loss": self.log_loss,
            "brier": self.brier,
            "accuracy": self.accuracy,
            "ece": self.ece,
            "calibration_in_the_large": self.calibration_in_the_large,
            "intervals": {
                name: [interval.low, interval.high]
                for name, interval in sorted(self.intervals.items())
            },
            "reliability": [item.to_dict() for item in self.reliability],
            "low_sample": self.low_sample,
        }


def _bin(probability: float, bins: int) -> int:
    return min(int(probability * bins), bins - 1)


def _log_loss(probability: float, outcome: int, eps: float = EPSILON) -> float:
    # Clip the probability given to the observed outcome, so an eps too small
    # to move 1 - eps below 1.0 still cannot reach log(0).
    observed = probability if outcome else 1 - probability
    return -math.log(max(observed, eps))


def _validate(
    probabilities: Sequence[float], outcomes: Sequence[int | bool], *, allow_empty: bool
) -> None:
    if len(probabilities) != len(outcomes):
        raise ValueError("probabilities and outcomes must align")
    if not allow_empty and not probabilities:
        raise ValueError("at least one prediction is required")
    if any(not math.isfinite(p) or not 0 <= p <= 1 for p in probabilities):
        raise ValueError("probabilities must be finite and in [0, 1]")
    if any(outcome not in (0, 1) for outcome in outcomes):
        raise ValueError("outcomes must be 0/1 or booleans")


def log_loss(
    probabilities: Sequence[float], outcomes: Sequence[int | bool], *, eps: float = EPSILON
) -> float:
    """Mean negative log-likelihood of P(player1 wins); outcome = player1 won."""
    _validate(probabilities, outcomes, allow_empty=False)
    if not 0 < eps < 0.5:
        raise ValueError("eps must be in (0, 0.5)")
    return sum(_log_loss(p, int(y), eps) for p, y in zip(probabilities, outcomes)) / len(
        probabilities
    )


def brier_score(probabilities: Sequence[float], outcomes: Sequence[int | bool]) -> float:
    """Mean squared error of P(player1 wins) against the 0/1 outcome."""
    _validate(probabilities, outcomes, allow_empty=False)
    return sum((p - int(y)) ** 2 for p, y in zip(probabilities, outcomes)) / len(
        probabilities
    )


def reliability(
    probabilities: Sequence[float], outcomes: Sequence[int | bool], *, bins: int = 10
) -> tuple[ReliabilityBin, ...]:
    """Equal-width bins on [0, 1]; the last bin includes 1. Empty bins report None."""
    _validate(probabilities, outcomes, allow_empty=False)
    if bins < 1:
        raise ValueError("bins must be positive")
    totals = _Totals.empty(bins)
    for p, y in zip(probabilities, outcomes):
        totals.add(p, int(y))
    return totals.reliability()


def _correct(probability: float, outcome: int) -> float:
    if probability == 0.5:
        return 0.5  # a coin-flip forecast earns half credit either way
    return float((probability > 0.5) == bool(outcome))


@dataclass
class _Totals:
    """Additive sufficient statistics, so a bootstrap replicate sums clusters."""

    n: int
    log_loss: float
    brier: float
    correct: float
    probability: float
    outcome: float
    bin_n: list[int]
    bin_p: list[float]
    bin_y: list[float]

    @classmethod
    def empty(cls, bins: int) -> _Totals:
        return cls(0, 0.0, 0.0, 0.0, 0.0, 0.0, [0] * bins, [0.0] * bins, [0.0] * bins)

    def add(self, probability: float, outcome: int) -> None:
        index = _bin(probability, len(self.bin_n))
        self.n += 1
        self.log_loss += _log_loss(probability, outcome)
        self.brier += (probability - outcome) ** 2
        self.correct += _correct(probability, outcome)
        self.probability += probability
        self.outcome += outcome
        self.bin_n[index] += 1
        self.bin_p[index] += probability
        self.bin_y[index] += outcome

    def merge(self, other: _Totals) -> None:
        self.n += other.n
        self.log_loss += other.log_loss
        self.brier += other.brier
        self.correct += other.correct
        self.probability += other.probability
        self.outcome += other.outcome
        for index in range(len(self.bin_n)):
            self.bin_n[index] += other.bin_n[index]
            self.bin_p[index] += other.bin_p[index]
            self.bin_y[index] += other.bin_y[index]

    def reliability(self) -> tuple[ReliabilityBin, ...]:
        bins = len(self.bin_n)
        return tuple(
            ReliabilityBin(
                lower=index / bins,
                upper=(index + 1) / bins,
                count=self.bin_n[index],
                mean_probability=self.bin_p[index] / self.bin_n[index]
                if self.bin_n[index]
                else None,
                observed_rate=self.bin_y[index] / self.bin_n[index]
                if self.bin_n[index]
                else None,
            )
            for index in range(bins)
        )

    def ece(self) -> float:
        return sum(
            abs(p - y) for p, y in zip(self.bin_p, self.bin_y)
        ) / self.n

    def metrics(self) -> dict[str, float]:
        return {
            "log_loss": self.log_loss / self.n,
            "brier": self.brier / self.n,
            "accuracy": self.correct / self.n,
            "ece": self.ece(),
        }


def _percentile(values: list[float], quantile: float) -> float:
    ordered = sorted(values)
    position = quantile * (len(ordered) - 1)
    low = math.floor(position)
    high = math.ceil(position)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def summarize(
    probabilities: Sequence[float],
    outcomes: Sequence[int],
    clusters: Sequence[str],
    *,
    bins: int,
    replicates: int,
    seed: int,
    min_matches: int,
) -> MetricSummary:
    """Score player1 probabilities against 0/1 outcomes, clustered by event."""
    _validate(probabilities, outcomes, allow_empty=True)
    if len(clusters) != len(probabilities):
        raise ValueError("probabilities, outcomes and clusters must align")
    if bins < 1 or replicates < 0:
        raise ValueError("bins must be positive and replicates non-negative")
    total = _Totals.empty(bins)
    by_cluster: dict[str, _Totals] = {}
    for probability, outcome, cluster in zip(probabilities, outcomes, clusters):
        total.add(probability, outcome)
        by_cluster.setdefault(cluster, _Totals.empty(bins)).add(probability, outcome)
    curve = total.reliability()
    if total.n == 0:
        return MetricSummary(0, 0, None, None, None, None, None, {}, curve, low_sample=True)
    point = total.metrics()
    intervals: dict[str, Interval] = {}
    if replicates and len(by_cluster) > 1:
        rng = random.Random(seed)
        names = sorted(by_cluster)
        samples: dict[str, list[float]] = {name: [] for name in METRIC_NAMES}
        for _ in range(replicates):
            replicate = _Totals.empty(bins)
            for _ in names:
                replicate.merge(by_cluster[names[rng.randrange(len(names))]])
            for name, value in replicate.metrics().items():
                samples[name].append(value)
        tail = (1 - INTERVAL_LEVEL) / 2
        intervals = {
            name: Interval(_percentile(values, tail), _percentile(values, 1 - tail))
            for name, values in samples.items()
        }
    return MetricSummary(
        matches=total.n,
        events=len(by_cluster),
        log_loss=point["log_loss"],
        brier=point["brier"],
        accuracy=point["accuracy"],
        ece=point["ece"],
        calibration_in_the_large=(total.probability - total.outcome) / total.n,
        intervals=intervals,
        reliability=curve,
        low_sample=total.n < min_matches,
    )
