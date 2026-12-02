"""Swap-exact probability calibration of candidate margins.

A calibrator maps a candidate's antisymmetric margin ``m`` to player1's win
probability. Every map here is *odd* in the margin: ``p(-m) == 1 - p(m)``
exactly, so a swapped context still gets the exact complement.

- ``identity``: ``sigmoid(m)``, the uncalibrated candidate.
- ``platt``: ``sigmoid(a * m)`` with ``a >= 0`` and no intercept. Beta
  calibration constrained to swap symmetry (equal exponents, no offset) is
  this same map, so it is not a separate method.
- ``isotonic``: a monotone map fitted on the folded margins. For an odd map,
  the squared error over both orientations of every row equals the error of
  ``h(|m|)`` against "the side the margin favoured won", so ``h`` is the
  isotonic regression of that target on ``|m|``, clamped to ``[0.5, 1 -
  floor]``; ``p(m) = h(m)`` for ``m >= 0`` and ``1 - h(-m)`` otherwise, with
  ``h(0) = 0.5``.

**Fitting and selection.** ``select_calibration`` reads out-of-fold margins
of the tuning seasons inside one training window (each from a model fitted on
earlier seasons only) and validates forward, like the blend gate: every
tuning season after the first is scored with a grid label, a calibrator and a
method all chosen or fitted on earlier tuning seasons only, and only on their
results released before it started (the first scored season uses
``default_method``). The fitted map is kept only when its mean
per-row log-loss gain over the identity is more than ``min_z`` standard
errors above zero; the final method is the one with the lowest forward log
loss, refitted on every out-of-fold row with the final grid label. Otherwise
the identity is retained and says so in its version. Whether a method can be
fitted at a season is decided on that season's known rows alone (isotonic
needs ``isotonic_min_rows``), so later fits never change how an earlier season
is scored. Too few seasons or rows, or no method fitted at every scored
season, is an explicit failure
(``CalibrationDecision.failed``): the candidate then
declines rather than answering uncalibrated under a calibrated label. The
evaluation season, holdout and shadow are never read.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field
import math
from typing import Any, Collection, Mapping, Protocol, Sequence

from tennis_api.evaluation.data import digest_json
from tennis_api.evaluation.metrics import EPSILON, MetricSummary, summarize

CALIBRATION_VERSION = "margin_calibration/1"
IDENTITY = "identity"
PLATT = "platt"
ISOTONIC = "isotonic"
METHODS = (PLATT, ISOTONIC)
FAILURES = ("untuned_model", "insufficient_seasons", "insufficient_rows", "no_valid_method")


class CalibrationError(ValueError):
    """A calibrator cannot be fitted or rebuilt; never replaced by the identity."""


def sigmoid(value: float) -> float:
    """Logistic function with exact complements: the negative side is
    ``1 - sigmoid(-value)``, so ``sigmoid(-m) == 1 - sigmoid(m)`` holds
    bit for bit (and ``sigmoid(0) == 0.5``)."""
    if value >= 0:
        return 1 / (1 + math.exp(-value))
    return 1 - 1 / (1 + math.exp(value))


def probability_log_loss(probability: float, outcome: int) -> float:
    """Log loss clipped like the harness metrics (``EPSILON``)."""
    chosen = probability if outcome else 1 - probability
    return -math.log(max(chosen, EPSILON))


def _margin_log_loss(margin: float, outcome: int) -> float:
    signed = margin if outcome else -margin
    return math.log1p(math.exp(-signed)) if signed > 0 else -signed + math.log1p(math.exp(signed))


def _finite(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise CalibrationError("stored calibration numbers must be finite")
    return float(value)


class Calibrator(Protocol):
    """An odd map from margin to probability."""

    @property
    def method(self) -> str: ...

    def probability(self, margin: float) -> float: ...

    def to_dict(self) -> dict[str, Any]: ...


@dataclass(frozen=True)
class IdentityCalibrator:
    @property
    def method(self) -> str:
        return IDENTITY

    def probability(self, margin: float) -> float:
        return sigmoid(margin)

    def to_dict(self) -> dict[str, Any]:
        return {"method": IDENTITY}


@dataclass(frozen=True)
class PlattCalibrator:
    """``sigmoid(slope * m)``; no intercept, so the map is odd."""

    slope: float

    def __post_init__(self) -> None:
        if not math.isfinite(self.slope) or self.slope < 0:
            raise CalibrationError("a Platt slope must be finite and non-negative")

    @property
    def method(self) -> str:
        return PLATT

    def probability(self, margin: float) -> float:
        return sigmoid(self.slope * margin)

    def to_dict(self) -> dict[str, Any]:
        return {"method": PLATT, "slope": float(self.slope).hex()}


@dataclass(frozen=True)
class IsotonicCalibrator:
    """Monotone ``h`` on ``|m|`` given by knots ``(|m|, p)``; ``h(0) = 0.5``.

    Linear between knots and flat beyond the last one; ``p(m) = h(m)`` for
    ``m >= 0`` and ``1 - h(-m)`` for ``m < 0``.
    """

    knots: tuple[tuple[float, float], ...]

    def __post_init__(self) -> None:
        if not self.knots or self.knots[0] != (0.0, 0.5):
            raise CalibrationError("isotonic knots must start at (0, 0.5)")
        for (a, p), (b, q) in zip(self.knots, self.knots[1:]):
            if not b > a or not q >= p:
                raise CalibrationError("isotonic knots must increase")
        for a, p in self.knots:
            if not (math.isfinite(a) and math.isfinite(p) and 0.5 <= p < 1):
                raise CalibrationError("isotonic values must lie in [0.5, 1)")

    @property
    def method(self) -> str:
        return ISOTONIC

    def _half(self, magnitude: float) -> float:
        positions = [a for a, _ in self.knots]
        index = bisect_right(positions, magnitude) - 1
        if index >= len(self.knots) - 1:
            return self.knots[-1][1]
        (a, p), (b, q) = self.knots[index], self.knots[index + 1]
        return p + (q - p) * (magnitude - a) / (b - a)

    def probability(self, margin: float) -> float:
        if margin >= 0:
            return self._half(margin)
        return 1 - self._half(-margin)

    def to_dict(self) -> dict[str, Any]:
        return {
            "method": ISOTONIC,
            "knots": [[float(a).hex(), float(p).hex()] for a, p in self.knots],
        }


def calibrator_from_dict(data: Mapping[str, Any]) -> Calibrator:
    """Rebuild a stored calibrator; ``CalibrationError`` on anything malformed."""
    if not isinstance(data, Mapping):
        raise CalibrationError("a stored calibrator must be an object")
    method = data.get("method")
    try:
        if method == IDENTITY and set(data) == {"method"}:
            return IdentityCalibrator()
        if method == PLATT and set(data) == {"method", "slope"}:
            return PlattCalibrator(_finite(float.fromhex(data["slope"])))
        if method == ISOTONIC and set(data) == {"method", "knots"}:
            knots = data["knots"]
            if not isinstance(knots, list):
                raise CalibrationError("isotonic knots must be a list")
            pairs = []
            for item in knots:
                if not isinstance(item, list) or len(item) != 2:
                    raise CalibrationError("an isotonic knot is a pair")
                pairs.append((_finite(float.fromhex(item[0])), _finite(float.fromhex(item[1]))))
            return IsotonicCalibrator(tuple(pairs))
    except (TypeError, ValueError, OverflowError) as exc:
        if isinstance(exc, CalibrationError):
            raise
        raise CalibrationError(f"malformed calibrator: {exc}") from exc
    raise CalibrationError(f"unknown or malformed calibrator {method!r}")


def calibrator_digest(calibrator: Calibrator) -> str:
    return digest_json(calibrator.to_dict())


# --- fitting ---------------------------------------------------------------------


@dataclass(frozen=True)
class CalibrationConfig:
    """Methods compared against the identity and their evidence requirements.

    ``min_rows`` scored out-of-fold rows (every tuning season but the first)
    are needed to calibrate at all; isotonic is compared only when every
    forward fit has ``isotonic_min_rows`` known earlier rows. ``floor``
    bounds isotonic probabilities away from 0 and 1 (``1 - floor`` must stay
    below one). ``iterations`` caps the bisection steps of the Platt slope.
    """

    methods: tuple[str, ...] = METHODS
    default_method: str = PLATT
    min_rows: int = 200
    isotonic_min_rows: int = 500
    min_z: float = 1.0
    floor: float = 1e-3
    iterations: int = 100

    def __post_init__(self) -> None:
        if (
            not self.methods
            or len(set(self.methods)) != len(self.methods)
            or not set(self.methods) <= set(METHODS)
            or self.default_method not in self.methods
            or self.min_rows < 1
            or self.isotonic_min_rows < 1
            or not math.isfinite(self.min_z)
            or self.min_z < 0
            or not 0 < self.floor < 0.5
            or not 1 - self.floor < 1  # the isotonic upper bound must stay below one
            or self.iterations < 1
        ):
            raise ValueError("invalid calibration configuration")

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": CALIBRATION_VERSION,
            "methods": list(self.methods),
            "default_method": self.default_method,
            "min_rows": self.min_rows,
            "isotonic_min_rows": self.isotonic_min_rows,
            "min_z": self.min_z,
            "floor": self.floor,
            "iterations": self.iterations,
        }

    @property
    def digest(self) -> str:
        return digest_json(self.to_dict())


def _platt_derivative(slope: float, margins: Sequence[float], outcomes: Sequence[int]) -> float:
    """Derivative of the summed log loss of ``sigmoid(slope * m)`` in ``slope``."""
    return math.fsum((sigmoid(slope * m) - y) * m for m, y in zip(margins, outcomes))


def fit_platt(
    margins: Sequence[float], outcomes: Sequence[int], iterations: int = 100
) -> PlattCalibrator:
    """Maximum-likelihood slope ``a >= 0`` of ``sigmoid(a * m)``.

    The log loss is convex in ``a``, so its derivative is non-decreasing. A
    non-negative derivative at ``a = 0`` gives ``a = 0`` (constant 0.5), the
    constrained maximum for a monotone map. Otherwise the root is bracketed
    by doubling and found by bisection on the derivative's sign, which keeps
    working where probabilities saturate. Margins every row of which the
    favoured side won (separable) have no finite slope and raise
    ``CalibrationError``. Sums are exact (``fsum``), so row order never
    changes the slope.
    """
    if not margins or len(margins) != len(outcomes):
        raise CalibrationError("Platt scaling needs aligned, non-empty rows")
    if not any(m != 0 for m in margins):
        raise CalibrationError("Platt scaling needs a non-zero margin")
    if _platt_derivative(0.0, margins, outcomes) >= 0:
        return PlattCalibrator(0.0)
    if all((m > 0) == bool(y) for m, y in zip(margins, outcomes) if m != 0):
        raise CalibrationError("separable margins have no finite Platt slope")
    low, high = 0.0, 1.0
    while _platt_derivative(high, margins, outcomes) < 0:
        low, high = high, high * 2
        if high > 1e12:
            raise CalibrationError("separable margins have no finite Platt slope")
    for _ in range(iterations):
        middle = (low + high) / 2
        if middle in (low, high):
            break
        if _platt_derivative(middle, margins, outcomes) < 0:
            low = middle
        else:
            high = middle
    return PlattCalibrator(high)


def fit_isotonic(
    margins: Sequence[float], outcomes: Sequence[int], floor: float = 1e-3
) -> IsotonicCalibrator:
    """Odd isotonic calibration: pool-adjacent-violators on the folded rows.

    Each row becomes ``(|m|, z)`` with ``z`` = 1 when the side its margin
    favoured won (0.5 for a zero margin). Ties in ``|m|`` are pooled first and
    rows are sorted, so the fit does not depend on row order.
    """
    if not margins or len(margins) != len(outcomes):
        raise CalibrationError("isotonic calibration needs aligned, non-empty rows")
    folded = sorted(
        (abs(m), 0.5 if m == 0 else float(y if m > 0 else 1 - y))
        for m, y in zip(margins, outcomes)
    )
    # Pool every row of one magnitude first: [total z, count, |m|].
    levels: list[list[float]] = []
    for magnitude, target in folded:
        if levels and levels[-1][2] == magnitude:
            levels[-1][0] += target
            levels[-1][1] += 1
        else:
            levels.append([target, 1.0, magnitude])
    # Then merge adjacent violators, weighted by their counts:
    # [total z, count, smallest |m|, largest |m|].
    blocks: list[list[float]] = []
    for total, count, magnitude in levels:
        blocks.append([total, count, magnitude, magnitude])
        while len(blocks) > 1 and blocks[-2][0] / blocks[-2][1] >= blocks[-1][0] / blocks[-1][1]:
            total, count, _, high = blocks.pop()
            blocks[-1][0] += total
            blocks[-1][1] += count
            blocks[-1][3] = high
    knots: list[tuple[float, float]] = [(0.0, 0.5)]
    for total, count, low, high in blocks:
        value = min(max(total / count, 0.5), 1 - floor)
        for position in (low, high):
            if position > knots[-1][0]:
                knots.append((position, max(value, knots[-1][1])))
    return IsotonicCalibrator(tuple(knots))


def fit_calibrator(
    method: str, margins: Sequence[float], outcomes: Sequence[int], config: CalibrationConfig
) -> Calibrator:
    if method == PLATT:
        return fit_platt(margins, outcomes, config.iterations)
    if method == ISOTONIC:
        return fit_isotonic(margins, outcomes, config.floor)
    raise CalibrationError(f"unknown calibration method {method!r}")


# --- forward selection -----------------------------------------------------------


@dataclass(frozen=True)
class CalibrationDecision:
    """``status`` is ``fitted`` (``method`` kept), ``identity_retained``
    (forward evidence did not support a map) or a failure in ``FAILURES``.

    ``pre`` and ``post`` score the forward-validated rows uncalibrated and
    with the calibration chosen and fitted on earlier tuning seasons;
    ``season_methods`` names the method used for each scored season and
    ``season_losses`` its mean log loss before and after.
    """

    status: str
    method: str | None
    rows: int
    gain: float | None = None
    standard_error: float | None = None
    season_methods: tuple[tuple[int, str], ...] = ()
    season_losses: tuple[tuple[int, float, float], ...] = ()
    method_losses: tuple[tuple[str, float], ...] = ()
    pre: MetricSummary | None = None
    post: MetricSummary | None = None

    @property
    def failed(self) -> bool:
        return self.status in FAILURES

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "method": self.method,
            "rows": self.rows,
            "gain": self.gain,
            "standard_error": self.standard_error,
            "season_methods": [list(item) for item in self.season_methods],
            "season_losses": [list(item) for item in self.season_losses],
            "method_losses": [list(item) for item in self.method_losses],
            "pre": None if self.pre is None else self.pre.to_dict(),
            "post": None if self.post is None else self.post.to_dict(),
        }


@dataclass(frozen=True)
class Calibration:
    """A fitted calibrator with the decision that produced it."""

    calibrator: Calibrator
    decision: CalibrationDecision
    config: CalibrationConfig
    record: Mapping[str, Any] | None = field(default=None, compare=False)
    """The validated decision record a calibration was loaded with; saved
    again unchanged, so a load and re-save keeps the artifact digest."""

    def decision_record(self) -> dict[str, Any]:
        return dict(self.record) if self.record is not None else self.decision.to_dict()

    @property
    def version(self) -> str:
        """``margin_calibration/1:<method>:<status>:rows=<n>:<digest>``; the
        digest covers the calibrator's exact parameters."""
        return calibration_version(self.calibrator, self.decision.status, self.decision.rows)


def calibration_version(calibrator: Calibrator, status: str, rows: int) -> str:
    return (
        f"{CALIBRATION_VERSION}:{calibrator.method}:{status}:rows={rows}"
        f":{calibrator_digest(calibrator)[:16]}"
    )


def _select_label(
    grid: Mapping[str, Sequence[float]], outcomes: Sequence[int], rows: Sequence[int]
) -> str:
    """The grid label with the lowest log loss on ``rows`` (earlier entry on ties)."""
    label, best = "", math.inf
    for candidate, margins in grid.items():
        loss = math.fsum(_margin_log_loss(margins[i], outcomes[i]) for i in rows)
        if loss < best:
            label, best = candidate, loss
    return label


def _best(methods: Sequence[str], losses: Mapping[str, Sequence[float]]) -> str:
    """The method with the lowest total forward loss (earlier entry on ties)."""
    totals = [math.fsum(losses[method]) for method in methods]
    return methods[totals.index(min(totals))]


def _summary(
    probabilities: Sequence[float], outcomes: Sequence[int], seasons: Sequence[int]
) -> MetricSummary:
    return summarize(
        probabilities,
        outcomes,
        [str(season) for season in seasons],
        bins=10,
        replicates=0,
        seed=0,
        min_matches=0,
    )


def select_calibration(
    seasons: Sequence[int],
    outcomes: Sequence[int],
    grid: Mapping[str, Sequence[float]],
    final_label: str,
    config: CalibrationConfig = CalibrationConfig(),
    *,
    known: Mapping[int, Collection[int]] | None = None,
    season_labels: Mapping[int, str] | None = None,
) -> Calibration | CalibrationDecision:
    """Choose and fit a calibration forward only; see the module docstring.

    ``grid`` maps each grid label to its out-of-fold margins, aligned with
    ``seasons`` and ``outcomes``; ``final_label`` is the label the refitted
    model uses. ``known`` maps a scored season to the row indices whose
    results were released before it started; only those earlier rows choose
    its grid label, method and calibrator (a late final published after the
    cutoff is not yet known). Without it every earlier-season row counts.
    ``season_labels`` replaces the lowest-loss label choice: it names the
    grid label each scored season uses, which the caller must have chosen on
    that season's known earlier rows only (the blend chooses its component
    settings and weight that way). Returns a ``Calibration`` or, when
    calibration cannot be validated at all, a failed ``CalibrationDecision``.
    """
    if not grid or final_label not in grid:
        return CalibrationDecision("untuned_model", None, 0)
    if any(len(margins) != len(seasons) for margins in grid.values()) or len(outcomes) != len(
        seasons
    ):
        raise CalibrationError("out-of-fold margins, seasons and outcomes must align")
    ordered = sorted(set(seasons))
    if season_labels is not None and (
        set(season_labels) != set(ordered[1:]) or not set(season_labels.values()) <= set(grid)
    ):
        raise CalibrationError("season labels must name a grid label for every scored season")
    if len(ordered) < 2:
        return CalibrationDecision("insufficient_seasons", None, 0)
    scored = [i for i, season in enumerate(seasons) if season > ordered[0]]
    if len(scored) < config.min_rows:
        return CalibrationDecision("insufficient_rows", None, len(scored))
    # Pass 1: every season's forward fits. Whether a method can be fitted at
    # a season is decided on that season's known earlier rows only (isotonic
    # needs ``isotonic_min_rows`` of them), never on later fits.
    valid_at: dict[int, set[str]] = {}
    losses: dict[str, dict[int, float]] = {method: {} for method in config.methods}
    probabilities: dict[str, dict[int, float]] = {method: {} for method in config.methods}
    identity_losses: list[float] = []
    identity_probabilities: list[float] = []
    held_outcomes: list[int] = []
    held_seasons: list[int] = []
    held_rows: list[int] = []
    allowed_by_season: dict[int, set[int] | None] = {}
    for season in ordered[1:]:
        allowed = None if known is None else set(known.get(season, ()))
        allowed_by_season[season] = allowed
        earlier = [
            i
            for i, item in enumerate(seasons)
            if item < season and (allowed is None or i in allowed)
        ]
        held = [i for i, item in enumerate(seasons) if item == season]
        if not earlier:
            return CalibrationDecision("insufficient_rows", None, len(scored))
        label = (
            _select_label(grid, outcomes, earlier)
            if season_labels is None
            else season_labels[season]
        )
        margins = grid[label]
        start = len(identity_losses)
        valid_at[season] = set()
        for method in config.methods:
            if method == ISOTONIC and len(earlier) < config.isotonic_min_rows:
                continue
            try:
                fitted = fit_calibrator(
                    method, [margins[i] for i in earlier], [outcomes[i] for i in earlier], config
                )
            except CalibrationError:
                continue
            valid_at[season].add(method)
            for k, i in enumerate(held, start):
                p = fitted.probability(margins[i])
                probabilities[method][k] = p
                losses[method][k] = probability_log_loss(p, outcomes[i])
        for i in held:
            p = sigmoid(margins[i])
            identity_probabilities.append(p)
            identity_losses.append(probability_log_loss(p, outcomes[i]))
            held_outcomes.append(outcomes[i])
            held_seasons.append(season)
            held_rows.append(i)
    # Pass 2: each season is scored with a method that could be fitted at it
    # and at every earlier scored season, the one with the lowest forward loss
    # on earlier scored rows whose results were known by then (the default
    # without such rows). With none, the season is scored uncalibrated.
    procedure_losses: list[float] = []
    procedure_probabilities: list[float] = []
    season_methods: list[tuple[int, str]] = []
    season_losses: list[tuple[int, float, float]] = []
    for season in ordered[1:]:
        candidates = tuple(
            method
            for method in config.methods
            if all(method in valid_at[item] for item in ordered[1:] if item <= season)
        )
        allowed = allowed_by_season[season]
        evidence = [
            k
            for k, row in enumerate(held_rows)
            if held_seasons[k] < season and (allowed is None or row in allowed)
        ]
        if not candidates:
            chosen = IDENTITY
        elif evidence:
            chosen = _best(
                candidates, {method: [losses[method][k] for k in evidence] for method in candidates}
            )
        else:
            chosen = config.default_method if config.default_method in candidates else candidates[0]
        rows = [k for k, item in enumerate(held_seasons) if item == season]
        for k in rows:
            if chosen == IDENTITY:
                procedure_losses.append(identity_losses[k])
                procedure_probabilities.append(identity_probabilities[k])
            else:
                procedure_losses.append(losses[chosen][k])
                procedure_probabilities.append(probabilities[chosen][k])
        season_methods.append((season, chosen))
        season_losses.append(
            (
                season,
                math.fsum(identity_losses[k] for k in rows) / len(rows),
                math.fsum(procedure_losses[-len(rows) :]) / len(rows),
            )
        )
    gains = [base - own for base, own in zip(identity_losses, procedure_losses)]
    mean = math.fsum(gains) / len(gains)
    variance = math.fsum((gain - mean) ** 2 for gain in gains) / max(1, len(gains) - 1)
    error = math.sqrt(variance / len(gains))
    # Methods fitted at every scored season have a forward loss on every row.
    complete = tuple(
        method for method in config.methods if all(method in item for item in valid_at.values())
    )
    method_losses = tuple(
        (method, math.fsum(losses[method][k] for k in range(len(gains))) / len(gains))
        for method in complete
    )
    pre = _summary(identity_probabilities, held_outcomes, held_seasons)
    post = _summary(procedure_probabilities, held_outcomes, held_seasons)
    if not complete:
        # No method could be fitted at every scored season: nothing was
        # validated, so fail explicitly (with the forward record kept).
        return CalibrationDecision(
            "no_valid_method",
            None,
            len(gains),
            mean,
            error,
            tuple(season_methods),
            tuple(season_losses),
            (),
            pre,
            post,
        )
    calibrator: Calibrator = IdentityCalibrator()
    final = IDENTITY
    status = "identity_retained"
    if mean > config.min_z * error:
        # The best forward-validated method whose final fit succeeds.
        for method, _ in sorted(method_losses, key=lambda item: (item[1], complete.index(item[0]))):
            try:
                calibrator = fit_calibrator(method, grid[final_label], outcomes, config)
            except CalibrationError:
                continue
            final, status = method, "fitted"
            break
        else:
            return CalibrationDecision("no_valid_method", None, len(scored))
    decision = CalibrationDecision(
        status,
        final,
        len(gains),
        mean,
        error,
        tuple(season_methods),
        tuple(season_losses),
        method_losses,
        pre,
        post,
    )
    return Calibration(calibrator, decision, config)
