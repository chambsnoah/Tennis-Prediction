"""Calibration of the gated blend, on invented data only.

Every player, event, result and statistics record comes from the seeded
synthetic generator or is drawn here; no historical dataset is read. These
tests show the blend's calibration behaving on synthetic folds; they promise
nothing about real matches.

The blends here combine pure-Python learners (logistic regressions on
disjoint halves of the feature vector) so the gate's decision does not hinge
on a boosted tree's platform-dependent arithmetic. The gate runs with
``min_z=0`` and ``min_rows=1`` because the small fixture has about 57 matches
a season; the gate itself is covered in ``test_match_candidates``.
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
    ArtifactMismatch,
    ArtifactUntrained,
    BlendConfig,
    BlendFactory,
    CalibrationConfig,
    CalibrationDecision,
    EvaluationConfig,
    LogisticLearner,
    PredictionUnavailable,
    TuningConfig,
    calibrate_blend,
    calibration_comparison,
    evaluate_development,
    load_artifact,
    save_artifact,
)
from tennis_api.evaluation import calibration as cal
from tennis_api.evaluation import candidates
from tennis_api.evaluation.data import digest_json
from tennis_api.evaluation.synthetic import synthetic_dataset
from tennis_api.models.canonical import MatchScore, MatchStatus
from tennis_api.source_policy import load_policy

POLICY_PATH = Path(__file__).resolve().parents[1] / "docs" / "data" / "historical_source_policy.json"
RUN_AT = datetime(2026, 11, 28, tzinfo=timezone.utc)
FAST = EvaluationConfig(bootstrap_replicates=0)
TEST_CALIBRATION = CalibrationConfig(min_rows=60, isotonic_min_rows=40)
GATE = BlendConfig(min_rows=1, min_z=0.0)
SCALE = 8.0
SCALED_KIND = "test_scaled_margin/1"


# --- test learners ---------------------------------------------------------------------


@dataclass(frozen=True)
class MaskedLearner:
    """A ridge logistic regression that sees only the features of one parity.

    Masked features are zero in every training row, so their fitted weights
    are exactly zero and the model is an ordinary (savable) ``LogisticModel``.
    """

    parity: int
    inner: LogisticLearner = LogisticLearner()

    @property
    def kind(self) -> str:
        return self.inner.kind

    @property
    def labels(self):
        return self.inner.labels

    @property
    def default_label(self):
        return self.inner.default_label

    def to_dict(self):
        return {**self.inner.to_dict(), "parity": self.parity}

    def _mask(self, rows):
        return [
            replace(row, x=tuple(v if i % 2 == self.parity else 0.0 for i, v in enumerate(row.x)))
            for row in rows
        ]

    def path_margins(self, train, test):
        return self.inner.path_margins(self._mask(train), self._mask(test))

    def fit(self, train, label):
        return self.inner.fit(self._mask(train), label)


@dataclass(frozen=True)
class ScaledModel:
    """An overconfident model: the inner margin times ``scale`` (still odd)."""

    inner: Any
    scale: float

    @property
    def kind(self) -> str:
        return SCALED_KIND

    def margin(self, x, context):
        return self.scale * self.inner.margin(x, context)

    def to_dict(self):
        return {"kind": SCALED_KIND, "scale": self.scale, "inner": self.inner.to_dict()}

    @classmethod
    def from_dict(cls, data, widths):
        return cls(candidates.load_model(data["inner"], widths), float(data["scale"]))


candidates.register_model_loader(SCALED_KIND, ScaledModel.from_dict)


@dataclass(frozen=True)
class ScaledLearner:
    inner: Any
    scale: float = SCALE

    @property
    def kind(self):
        return SCALED_KIND

    @property
    def labels(self):
        return self.inner.labels

    @property
    def default_label(self):
        return self.inner.default_label

    def to_dict(self):
        return {"kind": SCALED_KIND, "scale": self.scale, "inner": self.inner.to_dict()}

    def path_margins(self, train, test):
        return {
            label: [self.scale * margin for margin in margins]
            for label, margins in self.inner.path_margins(train, test).items()
        }

    def fit(self, train, label):
        return ScaledModel(self.inner.fit(train, label), self.scale)


BLEND = (LogisticLearner(), MaskedLearner(1))
OVERCONFIDENT = (ScaledLearner(MaskedLearner(0)), ScaledLearner(MaskedLearner(1)))


def _factory(name, learners, calibration=TEST_CALIBRATION, **kwargs):
    kwargs.setdefault("blend", GATE)
    return BlendFactory(learners, name=name, calibration=calibration, **kwargs)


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
        Recording(_factory("blend", BLEND, None)),
        Recording(_factory("blend_calibrated", BLEND)),
        Recording(_factory("overconfident_blend", OVERCONFIDENT, None)),
        Recording(_factory("overconfident_blend_calibrated", OVERCONFIDENT)),
    )


CALIBRATED = ("blend_calibrated", "overconfident_blend_calibrated")


# --- fixtures --------------------------------------------------------------------------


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


def _contexts(run, name, fold):
    provider = run[0][name].providers[fold]
    return [item for item in run[0][name].contexts[fold] if item.cutoff >= provider.features.as_of]


# --- out-of-fold margins drawn here ----------------------------------------------------------


def _rows(rng, count, scale, seasons=(2020, 2021, 2022)):
    """Rows ``(season, outcome, first, second)``: two noisy views of a true
    margin, both multiplied by ``scale`` (overconfident even at one, since
    the noise spreads the margins)."""
    rows = []
    for season in seasons:
        for _ in range(count):
            truth = rng.gauss(0, 1.2)
            outcome = int(rng.random() < cal.sigmoid(truth))
            rows.append(
                (
                    season,
                    outcome,
                    scale * (truth + rng.gauss(0, 0.8)),
                    scale * (truth + rng.gauss(0, 0.8)),
                )
            )
    return rows


def _calibrated_rows(rng, count, seasons=(2020, 2021, 2022)):
    """Rows whose even blend is calibrated: the outcome is drawn from it."""
    rows = []
    for season in seasons:
        for _ in range(count):
            first, second = rng.gauss(0, 1.2), rng.gauss(0, 1.2)
            outcome = int(rng.random() < cal.sigmoid((first + second) / 2))
            rows.append((season, outcome, first, second))
    return rows


def _grids(rows):
    first = [row[2] for row in rows]
    return (
        {"a": first, "flipped": [-m for m in first]},
        {"c": [row[3] for row in rows]},
    )


def _calibrate(rows, config=CalibrationConfig(), *, known=None, weight=0.5, first=None):
    grid_first, grid_second = _grids(rows)
    if first is not None:
        grid_first = {**grid_first, **first}
    return calibrate_blend(
        [row[0] for row in rows],
        [row[1] for row in rows],
        grid_first,
        grid_second,
        ("a", "c"),
        weight,
        config,
        BlendConfig(min_rows=1),
        known=known,
    )


@pytest.fixture
def labels(monkeypatch):
    """The per-season grid labels each ``select_calibration`` call received."""
    seen = []
    real = candidates.select_calibration

    def spy(*args, **kwargs):
        seen.append(dict(kwargs["season_labels"]))
        return real(*args, **kwargs)

    monkeypatch.setattr(candidates, "select_calibration", spy)
    return seen


def _decode(label):
    first, second, weight = json.loads(label)
    return (first, second), float.fromhex(weight)


# --- forward selection on drawn margins ------------------------------------------------------


def test_an_overconfident_blend_is_calibrated_and_ece_improves():
    result = _calibrate(_rows(random.Random(1), 500, 3.0))
    decision = result.decision
    assert decision.status == "fitted"
    assert decision.gain > decision.standard_error > 0
    assert decision.post.ece < decision.pre.ece
    assert decision.post.log_loss < decision.pre.log_loss
    assert result.version.startswith(f"margin_calibration/1:{decision.method}:fitted:rows=1000:")


def test_a_calibrated_blend_keeps_the_identity_without_harming_ece():
    result = _calibrate(_calibrated_rows(random.Random(2), 500))
    decision = result.decision
    assert decision.status == "identity_retained"
    assert isinstance(result.calibrator, cal.IdentityCalibrator)
    assert decision.post.ece <= decision.pre.ece + 0.01


def test_the_final_calibrator_maps_the_final_blend_margin(monkeypatch):
    rows = _rows(random.Random(3), 400, 3.0)
    first, second = _grids(rows)
    seen = {}
    real = candidates.select_calibration

    def spy(seasons, outcomes, grid, final_label, config, **kwargs):
        seen["final"] = grid[final_label]
        return real(seasons, outcomes, grid, final_label, config, **kwargs)

    monkeypatch.setattr(candidates, "select_calibration", spy)
    result = _calibrate(rows, weight=0.3)
    assert seen["final"] == [
        candidates.blended_margin(0.3, a, b) for a, b in zip(first["a"], second["c"])
    ]
    refit = cal.fit_calibrator(result.decision.method, seen["final"], [r[1] for r in rows], result.config)
    assert refit == result.calibrator


def test_each_season_is_calibrated_with_the_gates_forward_choices(labels):
    rows = _rows(random.Random(4), 300, 3.0, seasons=(2019, 2020, 2021, 2022))
    seasons, outcomes = [row[0] for row in rows], [row[1] for row in rows]
    first, second = _grids(rows)
    _calibrate(rows)
    choices = candidates.forward_choices(seasons, outcomes, first, second, BlendConfig(min_rows=1))
    assert {
        season: _decode(label) for season, label in labels[0].items()
    } == {season: (choice.labels, choice.weight) for season, choice in choices.items()}
    # The weight scoring a season is the best on its earlier rows alone.
    for season, choice in choices.items():
        earlier = [i for i, item in enumerate(seasons) if item < season]
        history = [
            candidates.BlendRow(seasons[i], outcomes[i], first[choice.labels[0]][i], second["c"][i])
            for i in earlier
        ]
        assert choice.weight == candidates._best_weight(history, BlendConfig().weights)


def _final_weight(rows):
    """The final blend weight, chosen like the gate's on every row."""
    return candidates._best_weight(
        [candidates.BlendRow(*row) for row in rows], BlendConfig().weights
    )


def test_later_outcomes_never_reach_an_earlier_seasons_calibration(labels):
    rows = _rows(random.Random(5), 300, 3.0, seasons=(2019, 2020, 2021, 2022))
    reference = _calibrate(rows, weight=_final_weight(rows)).decision
    for season in (2020, 2021, 2022):
        # This season and every later one: the outcome follows the second
        # learner's margin alone, so the weight chosen on all rows moves.
        changed_rows = [
            (s, int(b > 0), a, b) if s >= season else (s, y, a, b) for s, y, a, b in rows
        ]
        assert _final_weight(changed_rows) != _final_weight(rows)
        changed = _calibrate(changed_rows, weight=_final_weight(changed_rows)).decision
        assert [item for item in changed.season_losses if item[0] < season] == [
            item for item in reference.season_losses if item[0] < season
        ]
        assert dict(changed.season_methods)[season] == dict(reference.season_methods)[season]
        assert {s: v for s, v in labels[-1].items() if s <= season} == {
            s: v for s, v in labels[0].items() if s <= season
        }


def test_a_setting_that_only_fits_its_own_season_is_never_chosen_for_it():
    rows = _rows(random.Random(6), 300, 3.0)
    # Equal to the main setting before 2022 (so it loses every earlier tie)
    # and perfect on 2022 alone.
    leak = [(10.0 if y else -10.0) if s == 2022 else a for s, y, a, _ in rows]
    with_leak = _calibrate(rows, first={"leak": leak}).decision
    assert with_leak.season_losses == _calibrate(rows).decision.season_losses


def test_results_released_after_a_season_started_never_reach_its_calibration(labels):
    rows = _rows(random.Random(7), 300, 3.0)
    seasons = [row[0] for row in rows]
    late = {i for i, season in enumerate(seasons) if season == 2021 and i % 3 == 0}
    known = {
        2021: [i for i, season in enumerate(seasons) if season < 2021],
        2022: [i for i, season in enumerate(seasons) if season < 2022 and i not in late],
    }
    # The late rows' outcomes follow the second learner alone, which would move
    # the 2022 weight if they were read.
    rewritten = [
        (s, int(b > 0), a, b) if i in late else (s, y, a, b) for i, (s, y, a, b) in enumerate(rows)
    ]

    def choice(rows, known):
        first, second = _grids(rows)
        outcomes = [row[1] for row in rows]
        return candidates.forward_choices(
            seasons, outcomes, first, second, BlendConfig(min_rows=1), known=known
        )[2022]

    assert choice(rows, None) != choice(rewritten, None)
    assert choice(rows, known) == choice(rewritten, known)
    reference = _calibrate(rows, known=known).decision
    changed = _calibrate(rewritten, known=known).decision
    assert labels[0][2022] == labels[1][2022]
    assert dict(changed.season_methods)[2022] == dict(reference.season_methods)[2022]
    assert [item for item in changed.season_losses if item[0] == 2022] == [
        item for item in reference.season_losses if item[0] == 2022
    ]
    assert changed.season_losses != reference.season_losses  # 2021 itself is scored on them
    # Without ``known`` the late results do reach 2022.
    assert [item for item in _calibrate(rewritten).decision.season_losses if item[0] == 2022] != [
        item for item in _calibrate(rows).decision.season_losses if item[0] == 2022
    ]


def test_row_order_never_changes_the_blend_calibration():
    rows = _rows(random.Random(8), 300, 3.0)
    seasons = [row[0] for row in rows]
    late = {i for i, season in enumerate(seasons) if season == 2021 and i % 4 == 0}
    known = {
        2021: [i for i, season in enumerate(seasons) if season < 2021],
        2022: [i for i, season in enumerate(seasons) if season < 2022 and i not in late],
    }
    order = random.Random(9).sample(range(len(rows)), len(rows))
    position = {old: new for new, old in enumerate(order)}
    shuffled = [rows[i] for i in order]
    moved = {season: [position[i] for i in indices] for season, indices in known.items()}
    first, second = _calibrate(rows, known=known), _calibrate(shuffled, known=moved)
    assert first.version == second.version
    assert first.calibrator == second.calibrator
    assert first.decision.season_methods == second.decision.season_methods
    assert first.decision.season_losses == second.decision.season_losses


def test_the_calibrated_blend_gives_exact_complements():
    rows = _rows(random.Random(10), 400, 3.0)
    result = _calibrate(rows)
    assert result.decision.status == "fitted"
    for _, _, a, b in rows:
        margin = candidates.blended_margin(0.5, a, b)
        assert candidates.blended_margin(0.5, -a, -b) == -margin
        assert result.calibrator.probability(-margin) == 1 - result.calibrator.probability(margin)


def test_blend_calibration_without_evidence_fails_explicitly():
    rows = _rows(random.Random(11), 300, 3.0)
    seasons = [row[0] for row in rows]
    nothing_known = {2021: [i for i, s in enumerate(seasons) if s == 2020], 2022: []}
    for decision, status in (
        (_calibrate(rows, known=nothing_known), "insufficient_rows"),
        (_calibrate(_rows(random.Random(12), 300, 3.0, seasons=(2022,))), "insufficient_seasons"),
        (_calibrate(_rows(random.Random(13), 40, 3.0)), "insufficient_rows"),
        (
            _calibrate(
                [(s, y, 0.0, 0.0) for s, y, _, _ in rows], CalibrationConfig(methods=("platt",))
            ),
            "no_valid_method",
        ),
    ):
        assert isinstance(decision, CalibrationDecision)
        assert decision.failed and decision.status == status


def test_season_labels_must_cover_every_scored_season():
    rows = _rows(random.Random(14), 100, 1.0)
    grid = {"main": [row[2] for row in rows]}
    args = ([row[0] for row in rows], [row[1] for row in rows], grid, "main")
    for labels in ({2021: "main"}, {2021: "main", 2022: "other"}, {2020: "main", 2021: "main", 2022: "main"}):
        with pytest.raises(cal.CalibrationError, match="season labels"):
            cal.select_calibration(*args, season_labels=labels)


# --- the blend on the harness ------------------------------------------------------------------


def test_calibrated_blends_carry_a_real_calibration_version(run):
    factories, report = run
    for fold in report.folds:
        by_name = {item.provider: item for item in fold.providers}
        for name in ("blend", "overconfident_blend"):
            assert factories[name].providers[fold.fold.name].gate.kept
            assert by_name[name].calibration_versions == (None,)
        for name in CALIBRATED:
            provider = factories[name].providers[fold.fold.name]
            item = by_name[name]
            assert provider.gate.kept and provider.refusal is None
            assert item.predicted == item.eligible > 0
            assert item.calibration_versions == (provider.calibration.version,)
            assert provider.calibration_version.startswith("margin_calibration/1:")


def test_calibrated_blend_swaps_get_the_exact_complement(run):
    factories, _ = run
    for name in CALIBRATED:
        for fold, provider in factories[name].providers.items():
            contexts = _contexts(run, name, fold)
            assert contexts
            for context in contexts:
                forward = provider.predict(context)
                backward = provider.predict(context.swapped())
                total = forward.player1_win_probability + backward.player1_win_probability
                assert abs(total - 1) <= 1e-15
                assert forward.calibration_version == backward.calibration_version


def test_calibrated_blends_map_the_final_blend_margin(run):
    factories, _ = run
    for name in CALIBRATED:
        for fold, provider in factories[name].providers.items():
            first, second = provider.tuned
            weight = provider.gate.weight
            for context in _contexts(run, name, fold)[:20]:
                x, block = provider.encode(provider.features.features(context))
                margin = candidates.blended_margin(
                    weight, first.model.margin(x, block), second.model.margin(x, block)
                )
                expected = provider.calibration.calibrator.probability(margin)
                assert provider.predict(context).player1_win_probability == expected


def test_blend_calibration_reads_only_tuning_seasons_of_the_window(run):
    factories, _ = run
    for name in CALIBRATED:
        for fold, provider in factories[name].providers.items():
            eval_season = int(fold.rsplit("-", 1)[1])
            first, _ = provider.tuned
            seasons = {row.season for row in first.out_of_fold}
            assert seasons == set(range(eval_season - 3, eval_season))
            scored = {season for season, _ in provider.calibration.decision.season_methods}
            assert scored == seasons - {min(seasons)}


def test_blend_calibration_improves_or_does_not_harm_ece_on_synthetic_folds(run):
    factories, report = run
    comparison = calibration_comparison(
        report, {"overconfident_blend_calibrated": "overconfident_blend", "blend_calibrated": "blend"}
    )
    for fold, entries in comparison.items():
        overconfident = entries["overconfident_blend_calibrated"]
        assert overconfident["shared"] > 0
        assert overconfident["after"]["ece"] < overconfident["before"]["ece"]
        assert overconfident["after"]["log_loss"] < overconfident["before"]["log_loss"]
        blend = entries["blend_calibrated"]
        assert blend["after"]["ece"] <= blend["before"]["ece"] + 0.02
        if blend["calibration_versions"][0].split(":")[1] == "identity":
            assert blend["after"] == blend["before"]
        # The kept map also lowered the forward ECE on the tuning seasons.
        decision = factories["overconfident_blend_calibrated"].providers[fold].calibration.decision
        assert decision.status == "fitted" and decision.post.ece < decision.pre.ece


def _flipped(match):
    if match.status is not MatchStatus.COMPLETED:
        return match
    winner = match.player2_id if match.winner_id == match.player1_id else match.player1_id
    return replace(
        match, winner_id=winner, score=MatchScore(sets=tuple((b, a) for a, b in match.score.sets))
    )


def test_evaluation_season_and_later_outcomes_never_reach_blend_calibration(
    dataset, policy, run
):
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
    factories = tuple(factory for factory in _factories() if factory.name in CALIBRATED)
    _run(later, policy, factories, eval_seasons=[2023])
    for factory in factories:
        original = run[0][factory.name].providers["validation-2023"]
        changed = factory.providers["validation-2023"]
        assert changed.gate == original.gate
        assert changed.calibration.version == original.calibration.version
        assert changed.calibration.decision.to_dict() == original.calibration.decision.to_dict()


def test_shuffled_records_give_identical_calibrated_blend_reports(dataset, policy):
    rng = random.Random(15)
    shuffled = replace(
        dataset,
        events=tuple(rng.sample(dataset.events, len(dataset.events))),
        matches=tuple(rng.sample(dataset.matches, len(dataset.matches))),
        rankings=tuple(rng.sample(dataset.rankings, len(dataset.rankings))),
        statistics=tuple(rng.sample(dataset.statistics, len(dataset.statistics))),
    )

    def factories():
        return (_factory("overconfident_blend_calibrated", OVERCONFIDENT),)

    first = _run(dataset, policy, factories(), eval_seasons=[2023])
    second = _run(shuffled, policy, factories(), eval_seasons=[2023])
    assert first.digest == second.digest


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


def test_late_published_results_are_not_known_to_the_blend_calibration(window, monkeypatch):
    captured = {}
    real_gate, real_select = candidates.forward_gate, candidates.select_calibration

    def gate(*args, **kwargs):
        captured["gate"] = kwargs["known"]
        return real_gate(*args, **kwargs)

    def select(*args, **kwargs):
        captured["calibration"] = kwargs["known"]
        return real_select(*args, **kwargs)

    monkeypatch.setattr(candidates, "forward_gate", gate)
    monkeypatch.setattr(candidates, "select_calibration", select)
    moved, delayed = _delayed(window, 2021, 2022)
    factory = _factory("blend_calibrated", BLEND)
    for current, expect_known in ((window, True), (delayed, False)):
        provider = factory.fit(current)
        assert provider.calibration is not None
        first, _ = provider.tuned
        rows = {i for i, row in enumerate(first.out_of_fold) if row.match_id in moved}
        assert rows  # 2021 is a scored tuning season
        assert captured["calibration"] == captured["gate"]
        assert bool(rows & set(captured["calibration"][2022])) is expect_known
        assert not rows & set(captured["calibration"][2021])  # never its own season


def test_an_unvalidated_blend_calibration_declines_instead_of_answering(
    dataset, policy, window, run, tmp_path
):
    factory = _factory("blend_calibrated", BLEND, CalibrationConfig(min_rows=10**6))
    provider = factory.fit(window)
    assert provider.gate.kept and provider.model is not None
    assert provider.refusal == "calibration_insufficient_rows"
    assert provider.calibration is None and provider.calibration_version is None
    context = _contexts(run, "blend_calibrated", "validation-2023")[0]
    with pytest.raises(PredictionUnavailable, match="calibration_insufficient_rows"):
        provider.predict(context)
    with pytest.raises(ArtifactUntrained):
        save_artifact(provider, tmp_path / "never.json", code_version="test")
    report = _run(dataset, policy, (factory,), eval_seasons=[2023])
    (item,) = report.folds[0].providers
    assert item.predicted == 0
    assert item.gaps == {"provider_unavailable:calibration_insufficient_rows": item.eligible}


def test_a_dropped_or_untuned_blend_is_never_calibrated(window):
    dropped = _factory("blend_calibrated", BLEND, blend=BlendConfig(min_rows=10**6)).fit(window)
    assert dropped.refusal == "blend_dropped_insufficient_rows"
    assert dropped.model is None and dropped.calibration is None
    untuned = _factory("blend_calibrated", BLEND, tuning=TuningConfig(min_rows=10**6)).fit(window)
    assert untuned.refusal == "blend_dropped_untuned_component"
    assert untuned.calibration is None


def test_blend_config_digests_bind_calibration_only_when_set():
    learners = BLEND
    plain = BlendFactory(learners)
    assert plain.config_digest == digest_json(
        {
            "model": candidates.BLEND_MODEL,
            "features": plain.features.to_dict(),
            "tuning": plain.tuning.to_dict(),
            "blend": plain.blend.to_dict(),
            "learners": [learner.to_dict() for learner in learners],
        }
    )
    calibrated = BlendFactory(learners, calibration=TEST_CALIBRATION).config_digest
    assert calibrated != plain.config_digest
    assert BlendFactory(learners, calibration=replace(TEST_CALIBRATION, min_z=2.0)).config_digest not in (
        calibrated,
        plain.config_digest,
    )


# --- artifacts ---------------------------------------------------------------------------------


def _saved(run, tmp_path, name="blend_calibrated", fold="validation-2023"):
    provider = run[0][name].providers[fold]
    path = tmp_path / f"{name}.json"
    digest = save_artifact(provider, path, code_version="test")
    return provider, path, digest, json.loads(path.read_text())


def _rewrite(path, document, **payload):
    document = {**document, "payload": {**document["payload"], **payload}}
    document["sha256"] = digest_json(document["payload"])
    path.write_text(json.dumps(document))


@pytest.mark.parametrize("name", CALIBRATED)
def test_calibrated_blend_artifacts_round_trip(run, tmp_path, name):
    provider, path, digest, document = _saved(run, tmp_path, name)
    loaded = load_artifact(
        path,
        provider.features,
        expected_digest=digest,
        calibration=TEST_CALIBRATION,
        code_version="test",
    )
    assert loaded.kind == candidates.BLEND_MODEL
    assert loaded.calibration_version == provider.calibration_version is not None
    assert loaded.calibration.calibrator == provider.calibration.calibrator
    contexts = _contexts(run, name, "validation-2023")
    assert contexts
    for context in contexts:
        assert loaded.predict(context) == provider.predict(context)
    lineage = document["payload"]["lineage"]
    assert lineage["config_digest"] == run[0][name].config_digest
    assert lineage["schemas"]["calibration"] == "margin_calibration/1"
    assert document["payload"]["calibration"]["version"] == provider.calibration_version
    # Loading and saving again keeps the digest and the bytes.
    again = save_artifact(loaded, tmp_path / f"{name}-again.json", code_version="test")
    assert again == digest
    assert (tmp_path / f"{name}-again.json").read_bytes() == path.read_bytes()


def test_the_overconfident_blend_artifact_stores_a_fitted_map(run, tmp_path):
    provider, _, _, document = _saved(run, tmp_path, "overconfident_blend_calibrated")
    assert provider.calibration.decision.status == "fitted"
    assert document["payload"]["calibration"]["status"] == "fitted"
    assert document["payload"]["model"]["kind"] == candidates.BLEND_MODEL


def test_mismatched_blend_calibration_is_explicit(run, tmp_path):
    provider, path, _, _ = _saved(run, tmp_path)
    with pytest.raises(ArtifactMismatch, match="calibrated otherwise"):
        load_artifact(path, provider.features, calibration=None)
    with pytest.raises(ArtifactMismatch, match="calibrated otherwise"):
        load_artifact(path, provider.features, calibration=replace(TEST_CALIBRATION, min_z=2.0))
    raw, raw_path, _, _ = _saved(run, tmp_path, "blend")
    assert load_artifact(raw_path, raw.features, calibration=None).calibration is None
    with pytest.raises(ArtifactMismatch, match="uncalibrated"):
        load_artifact(raw_path, raw.features, calibration=TEST_CALIBRATION)


@pytest.mark.parametrize(
    "edit",
    [
        lambda record: {**record, "calibrator": {"method": "platt", "slope": "zz"}},
        lambda record: {**record, "calibrator": {"method": "beta"}},
        lambda record: {**record, "version": "margin_calibration/1:platt:fitted:rows=1:0"},
        lambda record: {**record, "status": "insufficient_rows"},
        lambda record: {**record, "rows": 1},
        lambda record: {**record, "decision": {**record["decision"], "rows": 0}},
        lambda record: {**record, "config": "x"},
        lambda record: "x",
        lambda record: {k: v for k, v in record.items() if k != "decision"},
    ],
    ids=[
        "bad_slope",
        "unknown_method",
        "edited_version",
        "failed_status",
        "rows_below_minimum",
        "decision_mismatch",
        "malformed_config",
        "not_an_object",
        "no_decision",
    ],
)
def test_corrupt_blend_calibration_is_an_explicit_error(run, tmp_path, edit):
    provider, path, _, document = _saved(run, tmp_path, "overconfident_blend_calibrated")
    _rewrite(path, document, calibration=edit(document["payload"]["calibration"]))
    with pytest.raises(ArtifactCorrupt):
        load_artifact(path, provider.features)
