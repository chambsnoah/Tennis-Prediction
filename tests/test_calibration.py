"""Calibration of candidate probabilities and reproducible artifacts, on
invented data only.

Every player, event, result and statistics record comes from the seeded
synthetic generator or is drawn here; no historical dataset is read. These
tests show calibration behaving on synthetic folds; they promise nothing
about real matches.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import random
from typing import Any

import pytest

from tennis_api.evaluation import (
    ArtifactCorrupt,
    ArtifactError,
    ArtifactMismatch,
    ArtifactUntrained,
    CalibrationConfig,
    CalibrationDecision,
    EvaluationConfig,
    FeatureConfig,
    LogisticCandidateFactory,
    LogisticConfig,
    LogisticLearner,
    PredictionUnavailable,
    TuningConfig,
    calibration_comparison,
    evaluate_development,
    load_artifact,
    release_decision,
    save_artifact,
    select_calibration,
)
from tennis_api.evaluation import calibration as cal
from tennis_api.evaluation import candidates
from tennis_api.evaluation.boosted import BoostedConfig, BoostedTreeFactory
from tennis_api.evaluation.candidates import fit_candidate, window_digest
from tennis_api.evaluation.features import fit_features
from tennis_api.evaluation.data import digest_json
from tennis_api.evaluation.synthetic import synthetic_dataset
from tennis_api.models.canonical import MatchScore, MatchStatus
from tennis_api.source_policy import load_policy

POLICY_PATH = Path(__file__).resolve().parents[1] / "docs" / "data" / "historical_source_policy.json"
RUN_AT = datetime(2026, 11, 28, tzinfo=timezone.utc)
FAST = EvaluationConfig(bootstrap_replicates=0)
# The small fixture has about 57 matches a season, so the test configuration
# asks for fewer rows than the defaults (which stay covered by config tests).
TEST_CALIBRATION = CalibrationConfig(min_rows=60, isotonic_min_rows=40)
QUICK_BOOSTED = BoostedConfig(
    depth_grid=(2,), rounds_grid=(20, 60), default_rounds=20, calibration=TEST_CALIBRATION
)
SCALE = 4.0


# --- an overconfident learner: the logistic margin times four -----------------------


@dataclass(frozen=True)
class ScaledModel:
    inner: Any
    scale: float

    @property
    def kind(self) -> str:
        return candidates.LOGISTIC_MODEL

    def margin(self, x, context):
        return self.scale * self.inner.margin(x, context)

    def to_dict(self):
        return self.inner.to_dict()


@dataclass(frozen=True)
class ScaledLearner:
    inner: LogisticLearner = LogisticLearner()
    scale: float = SCALE

    @property
    def kind(self):
        return self.inner.kind

    @property
    def labels(self):
        return self.inner.labels

    @property
    def default_label(self):
        return self.inner.default_label

    def to_dict(self):
        return {**self.inner.to_dict(), "scale": self.scale}

    def path_margins(self, train, test):
        return {
            label: [self.scale * margin for margin in margins]
            for label, margins in self.inner.path_margins(train, test).items()
        }

    def fit(self, train, label):
        return ScaledModel(self.inner.fit(train, label), self.scale)


@dataclass(frozen=True)
class ScaledFactory:
    name: str
    calibration: CalibrationConfig | None = None

    @property
    def config_digest(self):
        return digest_json({"scaled": SCALE, "calibration": self.calibration and self.calibration.to_dict()})

    def fit(self, window):
        return fit_candidate(
            ScaledLearner(), window, FeatureConfig(), TuningConfig(), self.calibration, self.config_digest
        )


class Recording:
    """Keeps each fold's fitted provider and the contexts it answered."""

    def __init__(self, inner):
        self.inner = inner
        self.name = inner.name
        self.providers = {}
        self.contexts = {}

    @property
    def config_digest(self):
        return self.inner.config_digest

    def fit(self, window):
        provider = self.inner.fit(window)
        self.providers[window.fold.name] = provider
        seen = self.contexts.setdefault(window.fold.name, [])

        class Wrapped:
            def observe(self, matches, cutoff):
                provider.observe(matches, cutoff)

            def observe_statistics(self, statistics, cutoff):
                provider.observe_statistics(statistics, cutoff)

            def predict(self, context):
                if context.player1_id < context.player2_id:
                    seen.append(context)
                return provider.predict(context)

        return Wrapped()


def _factories():
    return (
        Recording(LogisticCandidateFactory()),
        Recording(
            LogisticCandidateFactory(
                name="logistic_calibrated", config=LogisticConfig(calibration=TEST_CALIBRATION)
            )
        ),
        Recording(ScaledFactory("overconfident")),
        Recording(ScaledFactory("overconfident_calibrated", TEST_CALIBRATION)),
        Recording(BoostedTreeFactory(name="boosted_calibrated", config=QUICK_BOOSTED)),
    )


@pytest.fixture(scope="module")
def policy():
    return load_policy(POLICY_PATH)


@pytest.fixture(scope="module")
def dataset():
    return synthetic_dataset(
        first_season=2014,
        events_per_season=4,
        statistics=True,
        late_statistics_rate=0.1,
        missing_statistics_rate=0.1,
    )


def _run(dataset, policy, factories, **kwargs):
    kwargs.setdefault("config", FAST)
    return evaluate_development(
        dataset,
        factories,
        policy=policy,
        as_of=RUN_AT.date(),
        code_version="test",
        run_at=RUN_AT,
        **kwargs,
    )


@pytest.fixture(scope="module")
def run(dataset, policy):
    factories = _factories()
    report = _run(dataset, policy, factories)  # check_symmetry is on by default
    return {factory.name: factory for factory in factories}, report


def _provider(run, name, fold="validation-2023"):
    return run[0][name].providers[fold]


def _window(dataset, policy, season=2023):
    from tennis_api.evaluation.data import SeasonSplits, prepare
    from tennis_api.evaluation.harness import _build_steps, development_folds

    splits = SeasonSplits.from_policy(policy)
    (fold,) = development_folds(splits, [season])
    _, window, _, _ = _build_steps(prepare(dataset, splits), fold, FAST)
    return window


@pytest.fixture(scope="module")
def window(dataset, policy):
    return _window(dataset, policy)


def _margins(rng, count, scale, seasons=(2020, 2021, 2022)):
    """Margins whose true win probability is ``sigmoid(margin / scale)``."""
    rows = []
    for season in seasons:
        for _ in range(count):
            truth = rng.gauss(0, 1.2)
            rows.append((season, int(rng.random() < cal.sigmoid(truth)), scale * truth))
    return rows


def _select(rows, config=CalibrationConfig(), extra=None):
    seasons = [row[0] for row in rows]
    outcomes = [row[1] for row in rows]
    grid = {"main": [row[2] for row in rows], **(extra or {})}
    return select_calibration(seasons, outcomes, grid, "main", config)


# --- the maps -------------------------------------------------------------------------


def _fitted_maps():
    rng = random.Random(5)
    rows = _margins(rng, 800, 3.0, seasons=(2020,))
    margins, outcomes = [row[2] for row in rows], [row[1] for row in rows]
    return (
        cal.IdentityCalibrator(),
        cal.fit_platt(margins, outcomes),
        cal.fit_isotonic(margins, outcomes),
    )


def test_every_calibrator_is_an_odd_monotone_map():
    grid = [step / 8 for step in range(-400, 401)]
    for calibrator in _fitted_maps():
        values = [calibrator.probability(margin) for margin in grid]
        assert values == sorted(values)
        assert calibrator.probability(0.0) == calibrator.probability(-0.0) == 0.5
        for margin in grid:
            # Exact complements, also where probabilities saturate (|m| = 50).
            assert calibrator.probability(-margin) == 1 - calibrator.probability(margin)
            assert calibrator.probability(margin) == 1 - calibrator.probability(-margin)


def test_platt_leaves_saturation_and_refuses_separable_margins():
    fitted = cal.fit_platt([40.0, 40.0, 40.0], [1, 1, 0])
    assert fitted.slope == pytest.approx(math.log(2) / 40, rel=1e-12)
    assert fitted.probability(40.0) == pytest.approx(2 / 3, rel=1e-12)
    with pytest.raises(cal.CalibrationError, match="separable"):
        cal.fit_platt([1.0, -2.0, 3.0], [1, 0, 1])


def test_isotonic_pools_equal_margins_before_merging_blocks():
    fitted = cal.fit_isotonic([1.0, 1.0, 2.0, 2.0, 2.0], [0, 1, 0, 1, 1])
    assert fitted.probability(1.0) == 0.5
    assert fitted.probability(2.0) == pytest.approx(2 / 3)
    assert fitted.probability(-2.0) == 1 - fitted.probability(2.0)


def test_platt_recovers_the_slope_and_never_inverts_the_margin():
    rng = random.Random(1)
    rows = _margins(rng, 4000, 2.0, seasons=(2020,))
    fitted = cal.fit_platt([row[2] for row in rows], [row[1] for row in rows])
    assert fitted.slope == pytest.approx(0.5, abs=0.05)
    inverted = cal.fit_platt([-row[2] for row in rows], [row[1] for row in rows])
    assert inverted.slope == 0.0  # constant 0.5 is the best monotone map
    with pytest.raises(cal.CalibrationError):
        cal.fit_platt([0.0, 0.0], [1, 0])


def test_isotonic_is_bounded_and_anchored():
    rng = random.Random(2)
    rows = _margins(rng, 1000, 1.0, seasons=(2020,))
    fitted = cal.fit_isotonic([row[2] for row in rows], [row[1] for row in rows], floor=0.01)
    assert fitted.knots[0] == (0.0, 0.5)
    assert all(0.5 <= p <= 0.99 for _, p in fitted.knots)
    assert 0.01 <= fitted.probability(-1e9) and fitted.probability(1e9) <= 0.99


def test_fits_do_not_depend_on_row_order():
    rng = random.Random(3)
    rows = _margins(rng, 300, 2.0)
    shuffled = random.Random(4).sample(rows, len(rows))
    for fit in (cal.fit_platt, cal.fit_isotonic):
        first = fit([row[2] for row in rows], [row[1] for row in rows])
        second = fit([row[2] for row in shuffled], [row[1] for row in shuffled])
        assert first.to_dict() == second.to_dict()
    first, second = _select(rows), _select(shuffled)
    assert first.version == second.version
    assert first.calibrator.to_dict() == second.calibrator.to_dict()
    assert first.decision.season_losses == second.decision.season_losses
    assert first.decision.season_methods == second.decision.season_methods


def test_stored_calibrators_round_trip_and_reject_malformed_records():
    for calibrator in _fitted_maps():
        assert cal.calibrator_from_dict(calibrator.to_dict()) == calibrator
    for bad in (
        {"method": "beta"},
        {"method": "platt", "slope": "zz"},
        {"method": "platt", "slope": (-1.0).hex()},
        {"method": "platt", "slope": math.inf.hex()},
        {"method": "platt"},
        {"method": "identity", "slope": "0x1p+0"},
        {"method": "isotonic", "knots": [[(0.0).hex(), (0.6).hex()]]},
        {"method": "isotonic", "knots": [[(0.0).hex(), (0.5).hex()], [(1.0).hex(), (0.4).hex()]]},
        {"method": "isotonic", "knots": "x"},
        [],
    ):
        with pytest.raises(cal.CalibrationError):
            cal.calibrator_from_dict(bad)


@pytest.mark.parametrize(
    "changes",
    [
        {"methods": ()},
        {"methods": ("beta",)},
        {"methods": ("platt", "platt")},
        {"default_method": "isotonic", "methods": ("platt",)},
        {"min_rows": 0},
        {"min_z": -1.0},
        {"min_z": math.nan},
        {"floor": 0.5},
        {"floor": 1e-20},  # 1 - floor rounds to one
        {"iterations": 0},
    ],
)
def test_invalid_calibration_configurations_are_refused(changes):
    with pytest.raises(ValueError):
        CalibrationConfig(**changes)


# --- forward selection ------------------------------------------------------------------


def test_overconfident_margins_are_calibrated_and_ece_improves():
    rows = _margins(random.Random(6), 600, 3.0)
    result = _select(rows)
    assert result.decision.status == "fitted"
    assert result.decision.gain > result.decision.standard_error > 0
    assert result.decision.post.ece < result.decision.pre.ece
    assert result.decision.post.log_loss < result.decision.pre.log_loss
    assert result.version.startswith(f"margin_calibration/1:{result.decision.method}:fitted:rows=1200:")


def test_calibrated_margins_keep_the_identity_without_harming_ece():
    rows = _margins(random.Random(7), 600, 1.0)
    result = _select(rows)
    assert result.decision.status == "identity_retained"
    assert result.decision.gain <= result.decision.standard_error
    assert isinstance(result.calibrator, cal.IdentityCalibrator)
    assert result.version.startswith("margin_calibration/1:identity:identity_retained:")
    assert result.decision.post.ece <= result.decision.pre.ece + 0.01


def test_isotonic_is_compared_only_where_samples_permit():
    rows = _margins(random.Random(8), 300, 3.0)
    assert dict(_select(rows).decision.method_losses).keys() == {"platt"}  # 300 < 500
    allowed = _select(rows, CalibrationConfig(isotonic_min_rows=300))
    assert dict(allowed.decision.method_losses).keys() == {"platt", "isotonic"}
    # Counted on the rows each fit can use: one 2020 result released late
    # leaves 299 known rows for the 2021 fit.
    seasons = [row[0] for row in rows]
    known = {
        2021: [i for i, season in enumerate(seasons) if season == 2020][1:],
        2022: [i for i, season in enumerate(seasons) if season < 2022],
    }
    late = select_calibration(
        seasons,
        [row[1] for row in rows],
        {"main": [row[2] for row in rows]},
        "main",
        CalibrationConfig(isotonic_min_rows=300),
        known=known,
    )
    assert dict(late.decision.method_losses).keys() == {"platt"}


def test_no_method_that_can_be_fitted_is_an_explicit_failure():
    rows = _margins(random.Random(15), 300, 3.0)
    isotonic_only = CalibrationConfig(methods=("isotonic",), default_method="isotonic")
    decision = _select(rows, isotonic_only)  # 300 known rows < 500
    assert isinstance(decision, CalibrationDecision)
    assert decision.failed and decision.status == "no_valid_method"
    zero = [(season, outcome, 0.0) for season, outcome, _ in rows]
    decision = _select(zero, CalibrationConfig(methods=("platt",)))
    assert decision.failed and decision.status == "no_valid_method"


def test_each_scored_season_uses_only_earlier_outcomes():
    rows = _margins(random.Random(9), 400, 3.0, seasons=(2019, 2020, 2021, 2022))
    reference = _select(rows).decision
    for season in (2020, 2021, 2022):
        changed = [
            (s, 1 - y if s >= season else y, m) for s, y, m in rows
        ]  # flip this season and every later one
        decision = _select(changed).decision
        earlier = [item for item in reference.season_losses if item[0] < season]
        assert [item for item in decision.season_losses if item[0] < season] == earlier
        assert dict(decision.season_methods)[season] == dict(reference.season_methods)[season]


def test_a_later_fit_failure_never_changes_how_an_earlier_season_is_scored():
    rows = _margins(random.Random(17), 300, 1.0)
    platt_only = CalibrationConfig(methods=("platt",))
    zero = [0.0] * len(rows)

    def select(rows):
        result = select_calibration(
            [row[0] for row in rows],
            [row[1] for row in rows],
            {"main": [row[2] for row in rows], "zero": zero},
            "main",
            platt_only,
        )
        return result if isinstance(result, CalibrationDecision) else result.decision

    reference = select(rows)
    # Flipping 2021 makes the zero label win on 2020-2021, so Platt cannot be
    # fitted for 2022; 2021 itself must still be scored as before.
    flipped = select([(s, 1 - y if s == 2021 else y, m) for s, y, m in rows])
    assert not reference.failed
    assert dict(reference.season_methods) == {2021: "platt", 2022: "platt"}
    assert dict(flipped.season_methods) == {2021: "platt", 2022: "identity"}
    # No method was fitted at every season, so nothing was validated.
    assert flipped.status == "no_valid_method" and flipped.method_losses == ()


def test_a_failed_final_fit_falls_back_to_the_next_validated_method():
    rows = _margins(random.Random(18), 300, 1.8)
    margins = [row[2] for row in rows]
    result = select_calibration(
        [row[0] for row in rows],
        [row[1] for row in rows],
        {"main": margins, "final": [0.0] * len(rows)},
        "final",  # Platt cannot be fitted on the final label's zero margins
        CalibrationConfig(isotonic_min_rows=100),
        known=None,
    )
    losses = dict(result.decision.method_losses)
    assert losses["platt"] < losses["isotonic"]
    assert result.decision.status == "fitted" and result.decision.method == "isotonic"


def test_scored_seasons_choose_the_grid_label_on_earlier_seasons():
    rows = _margins(random.Random(10), 400, 1.0)
    # A label that is perfect on 2022 only cannot be picked to score 2022.
    leak = [(10.0 if y else -10.0) if s == 2022 else 0.0 for s, y, _ in rows]
    with_leak = _select(rows, extra={"leak": leak}).decision
    without = _select(rows).decision
    assert with_leak.season_losses == without.season_losses


def test_scored_seasons_ignore_results_released_after_they_started():
    rows = _margins(random.Random(14), 400, 3.0)
    seasons = [row[0] for row in rows]
    late = {i for i, season in enumerate(seasons) if season == 2021 and i % 3 == 0}
    known = {
        2021: [i for i, season in enumerate(seasons) if season < 2021],
        2022: [i for i, season in enumerate(seasons) if season < 2022 and i not in late],
    }

    def select(rows):
        return select_calibration(
            [row[0] for row in rows],
            [row[1] for row in rows],
            {"main": [row[2] for row in rows]},
            "main",
            known=known,
        ).decision

    reference = select(rows)
    changed = select([(s, 1 - y if i in late else y, m) for i, (s, y, m) in enumerate(rows)])
    assert dict(changed.season_methods)[2022] == dict(reference.season_methods)[2022]
    assert [item for item in changed.season_losses if item[0] == 2022] == [
        item for item in reference.season_losses if item[0] == 2022
    ]
    assert changed.season_losses != reference.season_losses  # 2021 itself is scored on them


def _delayed(window, season, after):
    """``window`` with the last event of ``season`` published 30 days after
    the first event of ``after`` started."""
    cutoff = min(
        candidates.event_cutoff(event) for event in window.events if event.start_date.year == after
    )
    last = max(
        (event for event in window.events if event.start_date.year == season),
        key=lambda event: event.start_date,
    )
    late = cutoff + timedelta(days=30)
    moved = {match.match_id for match in window.matches if match.event_id == last.event_id}

    def published_late(match):
        provenance = replace(
            match.provenance, available_at=late, ingested_at=late + timedelta(hours=1)
        )
        return replace(match, provenance=provenance)

    return moved, replace(
        window,
        matches=tuple(
            published_late(match) if match.match_id in moved else match
            for match in window.matches
        ),
    )


def test_late_published_results_are_not_known_to_the_next_season(window, monkeypatch):
    captured = {}
    real = candidates.select_calibration

    def spy(*args, **kwargs):
        captured["known"] = kwargs["known"]
        return real(*args, **kwargs)

    monkeypatch.setattr(candidates, "select_calibration", spy)
    moved, delayed = _delayed(window, 2021, 2022)
    for current, expect_known in ((window, True), (delayed, False)):
        provider = LogisticCandidateFactory(
            config=LogisticConfig(calibration=TEST_CALIBRATION)
        ).fit(current)
        (tuned,) = provider.tuned
        rows = {i for i, row in enumerate(tuned.out_of_fold) if row.match_id in moved}
        assert rows  # 2021 is a scored tuning season
        assert bool(rows & set(captured["known"][2022])) is expect_known
        assert not rows & set(captured["known"][2021])  # never its own season
    assert fit_features(delayed).training_rows  # the delayed window still trains


def test_late_published_results_are_not_known_to_the_blend_gate(window, monkeypatch):
    captured = {}
    real = candidates.forward_gate

    def spy(*args, **kwargs):
        captured["known"] = kwargs["known"]
        return real(*args, **kwargs)

    monkeypatch.setattr(candidates, "forward_gate", spy)
    moved, delayed = _delayed(window, 2021, 2022)
    factory = candidates.BlendFactory(
        (LogisticLearner(), LogisticLearner()), blend=candidates.BlendConfig(min_rows=1)
    )
    for current, expect_known in ((window, True), (delayed, False)):
        first, _ = factory.fit(current).tuned
        rows = {i for i, row in enumerate(first.out_of_fold) if row.match_id in moved}
        assert rows  # 2021 is a scored tuning season
        assert bool(rows & set(captured["known"][2022])) is expect_known
        assert not rows & set(captured["known"][2021])  # never its own season


@pytest.mark.parametrize(
    "rows, status",
    [
        (_margins(random.Random(11), 300, 1.0, seasons=(2022,)), "insufficient_seasons"),
        (_margins(random.Random(12), 50, 1.0), "insufficient_rows"),
    ],
)
def test_calibration_without_enough_evidence_fails_explicitly(rows, status):
    decision = _select(rows)
    assert isinstance(decision, CalibrationDecision)
    assert decision.failed and decision.status == status
    assert select_calibration([], [], {}, "x").status == "untuned_model"


# --- candidates on the harness ----------------------------------------------------------


def test_calibrated_candidates_carry_a_real_calibration_version(run):
    factories, report = run
    for fold in report.folds:
        by_name = {item.provider: item for item in fold.providers}
        assert by_name["logistic"].calibration_versions == (None,)
        for name in ("logistic_calibrated", "overconfident_calibrated", "boosted_calibrated"):
            item = by_name[name]
            assert item.predicted == item.eligible > 0
            (version,) = item.calibration_versions
            calibration = factories[name].providers[fold.fold.name].calibration
            assert version == calibration.version
            assert version.startswith("margin_calibration/1:")


def test_calibrated_swaps_get_the_exact_complement(run):
    factories, _ = run
    for name in ("logistic_calibrated", "overconfident_calibrated", "boosted_calibrated"):
        for fold, provider in factories[name].providers.items():
            as_of = provider.features.as_of
            contexts = [item for item in factories[name].contexts[fold] if item.cutoff >= as_of]
            assert contexts
            for context in contexts:
                forward = provider.predict(context)
                backward = provider.predict(context.swapped())
                total = forward.player1_win_probability + backward.player1_win_probability
                assert abs(total - 1) <= 1e-15
                assert forward.calibration_version == backward.calibration_version


def test_calibration_reads_only_tuning_seasons_of_the_window(run):
    factories, _ = run
    for name in ("logistic_calibrated", "overconfident_calibrated"):
        for fold, provider in factories[name].providers.items():
            eval_season = int(fold.rsplit("-", 1)[1])
            (tuned,) = provider.tuned
            seasons = {row.season for row in tuned.out_of_fold}
            assert seasons and max(seasons) < eval_season
            assert seasons == set(range(eval_season - 3, eval_season))
            scored = {season for season, _ in provider.calibration.decision.season_methods}
            assert scored == seasons - {min(seasons)}


def _flipped(match):
    if match.status is not MatchStatus.COMPLETED:
        return match
    winner = match.player2_id if match.winner_id == match.player1_id else match.player1_id
    return replace(
        match, winner_id=winner, score=MatchScore(sets=tuple((b, a) for a, b in match.score.sets))
    )


def test_evaluation_season_and_later_outcomes_never_reach_calibration(dataset, policy, run):
    later = replace(
        dataset,
        matches=tuple(
            _flipped(match) if match.event_id >= "synthetic:e2023" else match
            for match in dataset.matches
        ),
        statistics=tuple(
            stats for stats in dataset.statistics if stats.match_id < "synthetic:m2023"
        ),
    )
    names = ("logistic_calibrated", "overconfident_calibrated")
    factories = tuple(factory for factory in _factories() if factory.name in names)
    _run(later, policy, factories, eval_seasons=[2023])
    for factory in factories:
        original = _provider(run, factory.name)
        changed = factory.providers["validation-2023"]
        assert changed.calibration.version == original.calibration.version
        assert changed.calibration.calibrator == original.calibration.calibrator
        assert changed.calibration.decision.to_dict() == original.calibration.decision.to_dict()


def test_shuffled_records_give_identical_calibrated_reports(dataset, policy):
    rng = random.Random(13)
    shuffled = replace(
        dataset,
        events=tuple(rng.sample(dataset.events, len(dataset.events))),
        matches=tuple(rng.sample(dataset.matches, len(dataset.matches))),
        rankings=tuple(rng.sample(dataset.rankings, len(dataset.rankings))),
        statistics=tuple(rng.sample(dataset.statistics, len(dataset.statistics))),
    )

    def factories():
        return (
            LogisticCandidateFactory(
                name="logistic_calibrated", config=LogisticConfig(calibration=TEST_CALIBRATION)
            ),
            ScaledFactory("overconfident_calibrated", TEST_CALIBRATION),
        )

    first = _run(dataset, policy, factories(), eval_seasons=[2023])
    second = _run(shuffled, policy, factories(), eval_seasons=[2023])
    assert first.digest == second.digest


def test_calibration_improves_or_does_not_harm_ece_on_synthetic_folds(run):
    _, report = run
    comparison = calibration_comparison(
        report,
        {"overconfident_calibrated": "overconfident", "logistic_calibrated": "logistic"},
    )
    for fold, entries in comparison.items():
        overconfident = entries["overconfident_calibrated"]
        assert overconfident["shared"] > 0
        assert overconfident["after"]["ece"] < overconfident["before"]["ece"]
        assert overconfident["after"]["log_loss"] < overconfident["before"]["log_loss"]
        assert len(overconfident["after"]["reliability"]) == 10
        logistic = entries["logistic_calibrated"]
        assert logistic["after"]["ece"] <= logistic["before"]["ece"] + 0.02
        if logistic["calibration_versions"][0].split(":")[1] == "identity":
            assert logistic["after"] == logistic["before"]


def test_unvalidated_calibration_declines_instead_of_answering_uncalibrated(
    dataset, policy, window, run, tmp_path
):
    strict = CalibrationConfig(min_rows=10**6)
    factory = LogisticCandidateFactory(
        name="logistic_calibrated", config=LogisticConfig(calibration=strict)
    )
    provider = factory.fit(window)
    assert provider.refusal == "calibration_insufficient_rows"
    assert provider.calibration is None and provider.model is not None
    with pytest.raises(ArtifactUntrained):
        save_artifact(provider, tmp_path / "never.json", code_version="test")
    report = _run(dataset, policy, (factory,), eval_seasons=[2023])
    (item,) = report.folds[0].providers
    assert item.predicted == 0
    assert item.gaps == {"provider_unavailable:calibration_insufficient_rows": item.eligible}
    untuned = LogisticCandidateFactory(
        config=LogisticConfig(tuning=TuningConfig(min_rows=10**6), calibration=TEST_CALIBRATION)
    ).fit(window)
    with pytest.raises(PredictionUnavailable, match="calibration_untuned_model"):
        untuned.predict(_contexts(run, "logistic_calibrated")[0])


# --- artifacts ---------------------------------------------------------------------------


def _saved(run, tmp_path, name="logistic_calibrated", **kwargs):
    provider = _provider(run, name)
    path = tmp_path / f"{name}.json"
    digest = save_artifact(provider, path, code_version="test", **kwargs)
    return provider, path, digest, json.loads(path.read_text())


def _rewrite(path, document, **payload):
    document = {**document, "payload": {**document["payload"], **payload}}
    document["sha256"] = digest_json(document["payload"])
    path.write_text(json.dumps(document))


def _contexts(run, name):
    provider = _provider(run, name)
    return [
        item
        for item in run[0][name].contexts["validation-2023"]
        if item.cutoff >= provider.features.as_of
    ]


@pytest.mark.parametrize("name", ["logistic_calibrated", "boosted_calibrated"])
def test_calibrated_artifacts_round_trip_to_identical_predictions(run, tmp_path, name):
    provider, path, digest, document = _saved(run, tmp_path, name)
    calibration = provider.calibration.config
    loaded = load_artifact(
        path,
        provider.features,
        expected_digest=digest,
        calibration=calibration,
        code_version="test",
    )
    assert loaded.calibration_version == provider.calibration_version is not None
    assert loaded.calibration.calibrator == provider.calibration.calibrator
    contexts = _contexts(run, name)
    assert contexts
    for context in contexts:
        assert loaded.predict(context) == provider.predict(context)
    lineage = document["payload"]["lineage"]
    assert lineage["code_version"] == "test"
    assert lineage["seed"] == FAST.seed
    assert lineage["cutoff_policy"] == "prior_event_until_timing_verified"
    assert lineage["config_digest"] == run[0][name].config_digest
    assert lineage["schemas"]["calibration"] == "margin_calibration/1"
    if name == "boosted_calibrated":
        assert set(lineage["dependencies"]) == {"numpy", "xgboost"}
    else:
        assert lineage["dependencies"] == {}


def test_equal_inputs_give_equal_artifact_digests(window, tmp_path):
    factory = LogisticCandidateFactory(config=LogisticConfig(calibration=TEST_CALIBRATION))
    first, second = factory.fit(window), factory.fit(window)
    digests = [
        save_artifact(provider, tmp_path / f"{index}.json", code_version="test")
        for index, provider in enumerate((first, second))
    ]
    assert digests[0] == digests[1]
    assert (tmp_path / "0.json").read_bytes() == (tmp_path / "1.json").read_bytes()
    assert first.lineage["training_data_digest"] == window_digest(window)
    other = save_artifact(first, tmp_path / "other.json", code_version="other")
    assert other != digests[0]


def test_artifacts_bind_the_training_window_and_code(run, dataset, policy, tmp_path):
    provider, path, digest, _ = _saved(run, tmp_path)
    window = _window(dataset, policy, 2023)
    assert load_artifact(path, provider.features, window=window).trained
    with pytest.raises(ArtifactMismatch):
        load_artifact(path, provider.features, window=_window(dataset, policy, 2024))
    with pytest.raises(ArtifactMismatch):
        load_artifact(path, provider.features, code_version="other")
    with pytest.raises(ArtifactMismatch):
        load_artifact(path, provider.features, expected_digest="0" * 64)


def test_resigned_artifacts_fail_the_trusted_digest(run, tmp_path):
    provider, path, digest, document = _saved(run, tmp_path)
    _rewrite(path, document, model_version="edited")
    load_artifact(path, provider.features)  # self-consistent after re-signing
    with pytest.raises(ArtifactMismatch):
        load_artifact(path, provider.features, expected_digest=digest)


def test_missing_or_mismatched_calibration_is_explicit(run, tmp_path):
    provider, path, _, document = _saved(run, tmp_path)
    with pytest.raises(ArtifactMismatch, match="calibrated otherwise"):
        load_artifact(path, provider.features, calibration=None)
    with pytest.raises(ArtifactMismatch, match="calibrated otherwise"):
        load_artifact(
            path, provider.features, calibration=replace(TEST_CALIBRATION, min_z=2.0)
        )
    raw, raw_path, _, _ = _saved(run, tmp_path, "logistic")
    assert load_artifact(raw_path, raw.features, calibration=None).calibration is None
    with pytest.raises(ArtifactMismatch, match="uncalibrated"):
        load_artifact(raw_path, raw.features, calibration=TEST_CALIBRATION)
    payload = dict(document["payload"])
    del payload["calibration"]
    document = {**document, "payload": payload, "sha256": digest_json(payload)}
    path.write_text(json.dumps(document))
    with pytest.raises(ArtifactCorrupt, match="calibration"):
        load_artifact(path, provider.features)


def _calibration_edit(**changes):
    def edit(record):
        return {**record, **changes}

    return edit


@pytest.mark.parametrize(
    "edit",
    [
        _calibration_edit(calibrator={"method": "platt", "slope": "zz"}),
        _calibration_edit(calibrator={"method": "platt", "slope": (-1.0).hex()}),
        _calibration_edit(calibrator={"method": "beta"}),
        _calibration_edit(version="margin_calibration/1:platt:fitted:rows=1:0"),
        _calibration_edit(status="insufficient_rows"),
        _calibration_edit(rows=1),
        lambda record: {
            **record,
            "calibrator": {"method": "identity"},
            "decision": {**record["decision"], "method": "identity"},
        },
        lambda record: {**record, "decision": {**record["decision"], "rows": 0}},
        lambda record: {**record, "config": {**record["config"], "floor": 0.7}},
        lambda record: {**record, "config": "x"},
        lambda record: "x",
        lambda record: {
            **record,
            "config": {**record["config"], "methods": ["isotonic"], "default_method": "isotonic"},
        },
        lambda record: {**record, "decision": {**record["decision"], "gain": "x"}},
        lambda record: {**record, "decision": {**record["decision"], "season_losses": [[1]]}},
        lambda record: {**record, "decision": {**record["decision"], "pre": None}},
    ],
    ids=[
        "bad_slope",
        "negative_slope",
        "unknown_method",
        "edited_version",
        "failed_status",
        "rows_below_minimum",
        "identity_labelled_fitted",
        "decision_mismatch",
        "invalid_config",
        "malformed_config",
        "not_an_object",
        "method_excluded_by_config",
        "non_numeric_gain",
        "malformed_season_losses",
        "missing_pre_metrics",
    ],
)
def test_corrupt_calibration_is_an_explicit_error(run, tmp_path, edit):
    provider, path, _, document = _saved(run, tmp_path, "overconfident_calibrated")
    assert provider.calibration.decision.status == "fitted"
    _rewrite(path, document, calibration=edit(document["payload"]["calibration"]))
    with pytest.raises(ArtifactCorrupt):
        load_artifact(path, provider.features)


@pytest.mark.parametrize(
    "lineage",
    [
        lambda lineage: {**lineage, "schemas": {**lineage["schemas"], "calibration": "old/0"}},
        lambda lineage: {**lineage, "cutoff_policy": "same_day"},
        lambda lineage: {**lineage, "dependencies": {"xgboost": "0.1"}},
    ],
    ids=["schema", "cutoff_policy", "dependencies"],
)
def test_artifacts_from_other_schemas_policies_or_packages_mismatch(run, tmp_path, lineage):
    provider, path, _, document = _saved(run, tmp_path)
    _rewrite(path, document, lineage=lineage(document["payload"]["lineage"]))
    with pytest.raises(ArtifactMismatch):
        load_artifact(path, provider.features)


def test_boosted_artifacts_mismatch_other_package_versions(run, tmp_path, monkeypatch):
    provider, path, _, _ = _saved(run, tmp_path, "boosted_calibrated")
    real = candidates.metadata.version
    monkeypatch.setattr(
        candidates.metadata,
        "version",
        lambda package: "0.0.0" if package == "xgboost" else real(package),
    )
    with pytest.raises(ArtifactMismatch, match="package versions"):
        load_artifact(path, provider.features)


@pytest.mark.parametrize(
    "lineage",
    [
        lambda lineage: "x",
        lambda lineage: {k: v for k, v in lineage.items() if k != "code_version"},
        lambda lineage: {k: v for k, v in lineage.items() if k != "seed"},
        lambda lineage: {k: v for k, v in lineage.items() if k != "python"},
        lambda lineage: {**lineage, "seed": "7"},
        lambda lineage: {**lineage, "fold": {**lineage["fold"], "eval_season": None}},
        lambda lineage: {**lineage, "fold": {**lineage["fold"], "train_seasons": [True, False]}},
        lambda lineage: {**lineage, "window_cutoff": "2022-01-01T00:00:00+00:00"},
        lambda lineage: {**lineage, "dependencies": {"xgboost": 3}},
    ],
    ids=[
        "not_an_object",
        "no_code_version",
        "no_seed",
        "no_python",
        "text_seed",
        "malformed_fold",
        "boolean_train_seasons",
        "cutoff_differs_from_training_cutoff",
        "malformed_dependencies",
    ],
)
def test_malformed_lineage_is_corrupt(run, tmp_path, lineage):
    provider, path, _, document = _saved(run, tmp_path)
    _rewrite(path, document, lineage=lineage(document["payload"]["lineage"]))
    with pytest.raises(ArtifactCorrupt):
        load_artifact(path, provider.features)


def test_loading_and_saving_again_keeps_the_digest(run, tmp_path):
    for name in ("logistic_calibrated", "boosted_calibrated"):
        provider, path, digest, _ = _saved(run, tmp_path, name)
        loaded = load_artifact(path, provider.features)
        again = save_artifact(loaded, tmp_path / f"{name}-again.json", code_version="test")
        assert again == digest
        assert (tmp_path / f"{name}-again.json").read_bytes() == path.read_bytes()


def test_older_schema_artifacts_are_incompatible_not_corrupt(run, tmp_path):
    provider, path, _, document = _saved(run, tmp_path)
    path.write_text(json.dumps({**document, "schema": "match_candidate_artifact/1"}))
    with pytest.raises(ArtifactMismatch, match="older schema"):
        load_artifact(path, provider.features)
    path.write_text(
        json.dumps({**document, "schema": "match_candidate_artifact/1", "sha256": "0" * 64})
    )
    with pytest.raises(ArtifactCorrupt, match="checksum"):
        load_artifact(path, provider.features)


def test_the_window_binding_covers_fold_cutoff_and_seed(run, dataset, policy, tmp_path):
    provider, path, _, _ = _saved(run, tmp_path)
    window = _window(dataset, policy, 2023)
    rng = random.Random(16)
    reordered = replace(window, matches=tuple(rng.sample(window.matches, len(window.matches))))
    assert load_artifact(path, provider.features, window=reordered).trained
    for other in (
        replace(window, seed=window.seed + 1),
        replace(window, cutoff=window.cutoff + timedelta(days=1)),
        replace(window, fold=replace(window.fold, name="train-2023")),
    ):
        with pytest.raises(ArtifactMismatch, match="another window"):
            load_artifact(path, provider.features, window=other)


def test_saving_needs_lineage_and_a_code_version(run, tmp_path):
    provider = _provider(run, "logistic_calibrated")
    with pytest.raises(ValueError):
        save_artifact(provider, tmp_path / "x.json", code_version=" ")
    bare = candidates.CandidateProvider(
        features=provider.features,
        preprocessor=provider.preprocessor,
        model=provider.model,
        kind=provider.kind,
        model_version=provider.model_version,
        training_rows=provider.training_rows,
        training_matches=provider.training_matches,
    )
    with pytest.raises(ArtifactError, match="lineage"):
        save_artifact(bare, tmp_path / "y.json", code_version="test")


# --- release against the baselines ----------------------------------------------------------


@pytest.fixture(scope="module")
def with_baselines(dataset, policy):
    from tennis_api.evaluation import evaluate_candidates

    return evaluate_candidates(
        dataset,
        (
            LogisticCandidateFactory(
                name="logistic_calibrated", config=LogisticConfig(calibration=TEST_CALIBRATION)
            ),
            ScaledFactory("overconfident"),
        ),
        policy=policy,
        as_of=RUN_AT.date(),
        code_version="test",
        run_at=RUN_AT,
        config=FAST,
    )


def test_a_candidate_without_established_improvement_leaves_the_stronger_baseline(
    with_baselines, dataset
):
    for candidate in ("logistic_calibrated", "overconfident"):
        decision = release_decision(
            with_baselines, dataset, candidate, min_z=50.0, min_matches=1
        )
        assert not decision.released
        assert decision.reason == "improvement_not_established"
        baselines = ("ranking_baseline", "elo", "surface_elo")
        assert decision.selected == decision.stronger_baseline == min(
            baselines, key=lambda name: decision.log_losses[name]
        )
        assert decision.matches > 0 and decision.events > 1
    worse = release_decision(with_baselines, dataset, "overconfident", min_matches=1)
    assert worse.improvement < 0 and not worse.released
    assert worse.selected == worse.stronger_baseline


def test_release_follows_the_evidence_rule(with_baselines, dataset):
    decision = release_decision(
        with_baselines, dataset, "logistic_calibrated", min_z=0.0, min_matches=1
    )
    assert decision.released == (decision.improvement > 0)
    assert decision.selected == ("logistic_calibrated" if decision.released else decision.stronger_baseline)
    few = release_decision(with_baselines, dataset, "logistic_calibrated", min_matches=10**6)
    assert few.reason == "insufficient_matches" and not few.released
    assert json.loads(json.dumps(decision.to_dict()))["candidate"] == "logistic_calibrated"


def test_comparison_counts_events_only_with_the_dataset(run, dataset):
    _, report = run
    pairs = {"overconfident_calibrated": "overconfident"}
    without = calibration_comparison(report, pairs)
    with_events = calibration_comparison(report, pairs, dataset=dataset)
    for fold, entries in without.items():
        entry, counted = entries["overconfident_calibrated"], with_events[fold]["overconfident_calibrated"]
        assert entry["before"]["events"] is None and entry["after"]["events"] is None
        assert 1 < counted["before"]["events"] == counted["after"]["events"] < counted["shared"]
        assert {**counted["after"], "events": None} == entry["after"]
    other = synthetic_dataset(first_season=2014, events_per_season=4, seed=99)
    with pytest.raises(ValueError, match="dataset"):
        calibration_comparison(report, pairs, dataset=other)


def test_a_single_event_has_no_standard_error_and_keeps_the_baseline(with_baselines, dataset):
    events = {match.match_id: match.event_id for match in dataset.matches}
    fold = with_baselines.folds[0]
    first = events[fold.providers[0].predictions[0][0]]
    single = replace(
        with_baselines,
        folds=(
            replace(
                fold,
                providers=tuple(
                    replace(
                        item,
                        predictions=tuple(
                            row for row in item.predictions if events[row[0]] == first
                        ),
                    )
                    for item in fold.providers
                ),
            ),
        ),
    )
    decision = release_decision(single, dataset, "logistic_calibrated", min_z=0.0, min_matches=1)
    assert decision.events == 1 and decision.standard_error is None
    assert decision.reason == "uncertainty_unavailable" and not decision.released
    assert decision.selected == decision.stronger_baseline
    json.dumps(decision.to_dict(), allow_nan=False)


def test_release_decisions_refuse_holdout_reports_and_other_datasets(with_baselines, dataset):
    with pytest.raises(ValueError, match="holdout"):
        release_decision(replace(with_baselines, kind="holdout"), dataset, "logistic_calibrated")
    other = synthetic_dataset(first_season=2014, events_per_season=4, seed=99)
    with pytest.raises(ValueError, match="dataset"):
        release_decision(with_baselines, other, "logistic_calibrated")
    with pytest.raises(ValueError):
        release_decision(with_baselines, dataset, "elo")
