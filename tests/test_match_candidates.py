"""Trained match-probability candidates on invented data only.

Every player, event, result and statistics record comes from the seeded
synthetic generator or is built here; no historical dataset is read.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import random

import joblib
import pytest

from tennis_api.evaluation import (
    ArtifactCorrupt,
    ArtifactMismatch,
    ArtifactMissing,
    ArtifactUntrained,
    BlendConfig,
    BlendFactory,
    CandidateUnavailable,
    EloConfig,
    EvaluationConfig,
    FeatureConfig,
    LogisticCandidateFactory,
    LogisticConfig,
    LogisticLearner,
    PredictionUnavailable,
    TuningConfig,
    baseline_comparison,
    blend_gate,
    evaluate_candidates,
    forward_gate,
    evaluate_development,
    load_artifact,
    save_artifact,
)
from tennis_api.evaluation import boosted, candidates
from tennis_api.evaluation.boosted import BoostedConfig, BoostedLearner, BoostedTreeFactory
from tennis_api.evaluation.candidates import (
    BlendDecision,
    BlendRow,
    CandidateProvider,
    design,
    margin_log_loss,
    sigmoid,
)
from tennis_api.evaluation.features import FeaturePreprocessor, fit_features
from tennis_api.evaluation.data import digest_json
from tennis_api.evaluation.synthetic import synthetic_dataset
from tennis_api.ml.ensemble import PredictionEnsemble
from tennis_api.ml.prediction_models import ModelArtifactError, ModelNotTrained, OutcomePredictor
from tennis_api.models.canonical import MatchScore, MatchStatus
from tennis_api.source_policy import load_policy

POLICY_PATH = Path(__file__).resolve().parents[1] / "docs" / "data" / "historical_source_policy.json"
RUN_AT = datetime(2026, 11, 28, tzinfo=timezone.utc)
FAST = EvaluationConfig(bootstrap_replicates=0)
BASELINES = ("ranking_baseline", "elo", "surface_elo")
# Small grids keep the suite quick; the defaults are exercised by config tests.
QUICK_BOOSTED = BoostedConfig(depth_grid=(2,), rounds_grid=(20, 60), default_rounds=20)
# One Elo setting, so every fold rates players identically (identity test).
FIXED_ELO = FeatureConfig(
    elo=EloConfig(k_grid=(32.0,), half_life_grid=(None,), shrinkage_grid=(16.0,))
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


def flipped(match):
    if match.status is not MatchStatus.COMPLETED:
        return match
    winner = match.player2_id if match.winner_id == match.player1_id else match.player1_id
    return replace(
        match,
        winner_id=winner,
        score=MatchScore(sets=tuple((b, a) for a, b in match.score.sets)),
    )


class Recording:
    """Wraps a factory; keeps each fold's fitted provider and, per target,
    the context and the features the provider read."""

    def __init__(self, inner):
        self.inner = inner
        self.name = inner.name
        self.providers = {}
        self.seen = {}

    @property
    def config_digest(self):
        return self.inner.config_digest

    def fit(self, window):
        provider = self.inner.fit(window)
        self.providers[window.fold.name] = provider
        seen = self.seen.setdefault(window.fold.name, {})

        class Wrapped:
            def observe(self, matches, cutoff):
                provider.observe(matches, cutoff)

            def observe_statistics(self, statistics, cutoff):
                provider.observe_statistics(statistics, cutoff)

            def predict(self, context):
                response = provider.predict(context)
                if context.player1_id < context.player2_id:
                    seen[context.target_match_id] = (
                        context,
                        provider.features.features(context),
                        response,
                        provider.predict(context.swapped()),
                    )
                return response

        return Wrapped()


@pytest.fixture(scope="module")
def recorded(dataset, policy):
    factories = (
        Recording(LogisticCandidateFactory()),
        Recording(BoostedTreeFactory(config=QUICK_BOOSTED)),
        Recording(BlendFactory((LogisticLearner(), BoostedLearner(QUICK_BOOSTED)))),
    )
    report = evaluate_candidates(
        dataset,
        factories,
        policy=policy,
        as_of=RUN_AT.date(),
        code_version="test",
        run_at=RUN_AT,
        config=FAST,
    )
    return {factory.name: factory for factory in factories}, report


def _contexts(recorded, name="logistic", fresh=False):
    """Recorded contexts; after the run a provider's feature state sits at the
    season's last event, so unless ``fresh`` only that event's contexts remain
    predictable (earlier ones are refused as preceding the state)."""
    factories, _ = recorded
    result = {}
    for fold, seen in factories[name].seen.items():
        as_of = factories[name].providers[fold].features.as_of
        result[fold] = [
            entry[0] for entry in seen.values() if fresh or entry[0].cutoff >= as_of
        ]
    return result


# --- comparison with the named baselines -----------------------------------------


def test_candidates_run_next_to_the_named_baselines_on_identical_folds(recorded):
    factories, report = recorded
    assert report.lineage["candidates"] == sorted(
        (*BASELINES, "logistic", "boosted_tree", "blend")
    )
    for name, factory in factories.items():
        assert report.lineage["candidate_configs"][name] == factory.config_digest
    for fold in report.folds:
        by_name = {item.provider: item for item in fold.providers}
        eligible = {item.eligible for item in fold.providers}
        assert len(eligible) == 1  # every provider faced the same targets
        for name in ("logistic", "boosted_tree"):
            item = by_name[name]
            assert item.coverage == 1.0 and item.predicted > 0
            (version,) = item.model_versions
            assert version.startswith(
                f"{factories[name].providers[fold.fold.name].kind}:{fold.fold.name}:"
                "as_of_features/1:rows="
            )
            assert ":tuned:" in version
            assert item.calibration_versions == (None,)
        # The gate dropped the blend on this data: it declined, never substituted.
        blend = by_name["blend"]
        assert blend.predicted == 0 and blend.model_versions == ()
        assert set(blend.gaps) == {
            f"provider_unavailable:blend_{factories['blend'].providers[fold.fold.name].gate.status}"
        }


def test_baseline_comparison_scores_log_loss_and_brier_on_shared_matches(recorded):
    from tennis_api.evaluation.metrics import brier_score, log_loss

    _, report = recorded
    comparison = baseline_comparison(report, ("logistic", "boosted_tree", "blend"))
    for fold in report.folds:
        by_name = {item.provider: item for item in fold.providers}
        for candidate in ("logistic", "boosted_tree"):
            mine = {m: (p, y) for m, p, y in by_name[candidate].predictions}
            for baseline in BASELINES:
                entry = comparison[fold.fold.name][candidate][baseline]
                theirs = {m: p for m, p, _ in by_name[baseline].predictions}
                shared = sorted(set(mine) & set(theirs))
                assert entry["shared"] == len(shared) == by_name[candidate].predicted
                outcomes = [mine[m][1] for m in shared]
                assert entry["log_loss"] == log_loss([mine[m][0] for m in shared], outcomes)
                assert entry["baseline_brier"] == brier_score([theirs[m] for m in shared], outcomes)
                assert entry["log_loss_difference"] == entry["log_loss"] - entry["baseline_log_loss"]
                assert entry["brier_difference"] == entry["brier"] - entry["baseline_brier"]
                assert set(entry) == {
                    "shared", "log_loss", "baseline_log_loss", "brier", "baseline_brier",
                    "log_loss_difference", "brier_difference",
                }
        assert all(
            comparison[fold.fold.name]["blend"][baseline] == {"shared": 0} for baseline in BASELINES
        )


def test_evaluate_candidates_requires_a_candidate(dataset, policy):
    with pytest.raises(ValueError, match="candidate"):
        evaluate_candidates(
            dataset, (), policy=policy, as_of=RUN_AT.date(), code_version="t", run_at=RUN_AT
        )


# --- orientation -----------------------------------------------------------------


@pytest.mark.parametrize("name", ["logistic", "boosted_tree"])
def test_swapped_contexts_get_the_exact_complement(recorded, name):
    factories, _ = recorded
    checked = 0
    for seen in factories[name].seen.values():
        for _, _, response, mirrored in seen.values():
            assert abs(
                response.player1_win_probability + mirrored.player1_win_probability - 1
            ) < 1e-12
            assert (response.model_version, response.coverage, response.warnings) == (
                mirrored.model_version,
                mirrored.coverage,
                mirrored.warnings,
            )
            checked += 1
    assert checked > 50


def test_boosted_margin_is_exactly_antisymmetric(recorded):
    factories, _ = recorded
    for provider in factories["boosted_tree"].providers.values():
        for row in provider.training_design[:50]:
            negated = tuple(-value for value in row.x)
            forward = provider.model.margin(row.x, row.context)
            assert provider.model.margin(negated, row.context) == -forward


def test_logistic_has_no_intercept_so_a_zero_vector_is_even(recorded):
    factories, _ = recorded
    provider = next(iter(factories["logistic"].providers.values()))
    width = len(provider.training_design[0].x)
    context = provider.training_design[0].context
    assert provider.model.margin((0.0,) * width, context) == 0.0


# --- training only on the window ---------------------------------------------------


def _fits(dataset, policy, eval_seasons=(2023,)):
    factories = (
        Recording(LogisticCandidateFactory()),
        Recording(BoostedTreeFactory(config=QUICK_BOOSTED)),
    )
    _run(dataset, policy, factories, eval_seasons=list(eval_seasons))
    return {factory.name: factory.providers for factory in factories}


def _fingerprint(provider):
    (tuned,) = provider.tuned
    return (
        provider.model_version,
        provider.preprocessor,
        provider.training_design,
        tuned.label,
        tuned.tuning_log_loss,
        tuned.out_of_fold,
        json.dumps(provider.model.to_dict(), sort_keys=True),
    )


@pytest.fixture(scope="module")
def reference_fits(dataset, policy):
    return _fits(dataset, policy)


def test_evaluation_and_later_outcomes_never_reach_a_fit(dataset, policy, reference_fits):
    later = replace(
        dataset,
        matches=tuple(
            flipped(match) if match.event_id >= "synthetic:e2023" else match
            for match in dataset.matches
        ),
        statistics=tuple(
            stats for stats in dataset.statistics if stats.match_id < "synthetic:m2023"
        ),
    )
    changed = _fits(later, policy)
    for name in ("logistic", "boosted_tree"):
        assert _fingerprint(reference_fits[name]["validation-2023"]) == _fingerprint(
            changed[name]["validation-2023"]
        )


def test_tuning_reads_only_training_seasons(reference_fits):
    for providers in reference_fits.values():
        provider = providers["validation-2023"]
        (tuned,) = provider.tuned
        assert tuned.tuned and tuned.tuning_rows >= 100
        seasons = {row.season for row in tuned.out_of_fold}
        assert seasons == {2020, 2021, 2022}
        assert {row.season for row in provider.training_design} <= set(range(2014, 2023))


def test_tuning_splits_refit_the_preprocessor_on_earlier_seasons(window):
    from tennis_api.evaluation.features import fit_features

    features = fit_features(window)
    for split in candidates.chronological_splits(features, window, TuningConfig()):
        earlier = [row for row in features.training_rows if row.season < split.season]
        assert {row.season for row in split.train} == {row.season for row in earlier}
        assert {row.season for row in split.test} == {split.season}
        assert split.train != design(features.preprocessor, earlier)  # own preprocessor


# --- order independence ----------------------------------------------------------


def test_shuffled_records_give_identical_reports(dataset, policy):
    rng = random.Random(11)
    shuffled = replace(
        dataset,
        events=tuple(rng.sample(dataset.events, len(dataset.events))),
        matches=tuple(rng.sample(dataset.matches, len(dataset.matches))),
        rankings=tuple(rng.sample(dataset.rankings, len(dataset.rankings))),
        statistics=tuple(rng.sample(dataset.statistics, len(dataset.statistics))),
    )
    factories = lambda: (  # noqa: E731
        LogisticCandidateFactory(),
        BoostedTreeFactory(config=QUICK_BOOSTED),
    )
    first = _run(dataset, policy, factories(), eval_seasons=[2023])
    second = _run(shuffled, policy, factories(), eval_seasons=[2023])
    assert first.digest == second.digest


# --- transform identity ------------------------------------------------------------


def test_training_rows_and_predictions_share_one_encoding(recorded):
    factories, _ = recorded
    for name in ("logistic", "boosted_tree"):
        for provider in factories[name].providers.values():
            assert provider.training_design == design(
                provider.preprocessor, provider.features.training_rows
            )
            for row, encoded in zip(provider.features.training_rows, provider.training_design):
                assert provider.encode(row.features) == (encoded.x, encoded.context)


def test_prediction_time_features_reproduce_training_rows(dataset, policy):
    """A training-season event predicted at its start (fold 2021) yields the
    exact features, encoding and margin of its training row in fold 2023."""
    factory = Recording(LogisticCandidateFactory(config=LogisticConfig(features=FIXED_ELO)))
    _run(dataset, policy, (factory,), eval_seasons=[2021, 2023])
    predicted = factory.seen["train-2021"]
    provider = factory.providers["validation-2023"]
    rows = [row for row in provider.features.training_rows if row.match_id in predicted]
    assert len(rows) >= 0.9 * len(predicted) > 30
    designs = {row.match_id: row for row in provider.training_design}
    for row in rows:
        features = predicted[row.match_id][1]
        assert features == row.features
        x, context = provider.encode(features)
        encoded = designs[row.match_id]
        assert (x, context) == (encoded.x, encoded.context)
        assert provider.model.margin(x, context) == provider.model.margin(
            encoded.x, encoded.context
        )


# --- untuned, untrained and unavailable --------------------------------------------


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


@pytest.fixture(scope="module")
def empty_window(window):
    return replace(window, matches=(), statistics=())


def test_too_few_tuning_rows_use_documented_defaults(window):
    config = LogisticConfig(tuning=TuningConfig(min_rows=10**6))
    provider = LogisticCandidateFactory(config=config).fit(window)
    (tuned,) = provider.tuned
    assert not tuned.tuned and tuned.label == "ridge=1.0" and tuned.out_of_fold == ()
    assert ":ridge=1.0:untuned_defaults:" in provider.model_version
    assert "untuned_defaults" in provider.warnings


@pytest.mark.parametrize(
    "factory",
    [
        LogisticCandidateFactory(),
        BoostedTreeFactory(config=QUICK_BOOSTED),
        BlendFactory((LogisticLearner(), BoostedLearner(QUICK_BOOSTED))),
    ],
    ids=["logistic", "boosted_tree", "blend"],
)
def test_a_candidate_without_training_rows_declines_instead_of_answering(
    factory, empty_window, recorded
):
    provider = factory.fit(empty_window)
    assert not provider.trained and provider.training_rows == 0
    context = _contexts(recorded, fresh=True)["validation-2023"][0]
    with pytest.raises(PredictionUnavailable, match="untrained_candidate"):
        provider.predict(context)


def test_untrained_candidates_are_gaps_in_the_report(dataset, policy):
    class Untrained:
        name = "logistic"

        def fit(self, window):
            return LogisticCandidateFactory().fit(replace(window, matches=(), statistics=()))

    report = _run(dataset, policy, (Untrained(),), eval_seasons=[2023])
    (fold,) = report.folds
    (item,) = fold.providers
    assert item.predicted == 0
    assert item.gaps == {"provider_unavailable:untrained_candidate": item.eligible}


def test_missing_ml_extra_fails_explicitly(monkeypatch, window, tmp_path, recorded):
    factories, _ = recorded
    path = tmp_path / "boosted.json"
    save_artifact(factories["boosted_tree"].providers["validation-2023"], path, code_version="test")
    monkeypatch.setattr(boosted, "_MISSING", ImportError("simulated missing xgboost"))
    with pytest.raises(CandidateUnavailable, match="ml extra"):
        BoostedTreeFactory(config=QUICK_BOOSTED).fit(window)
    with pytest.raises(CandidateUnavailable, match="ml extra"):
        load_artifact(path, factories["boosted_tree"].providers["validation-2023"].features)


# --- artifacts ---------------------------------------------------------------------


@pytest.mark.parametrize("name", ["logistic", "boosted_tree"])
def test_artifacts_round_trip_to_identical_predictions(recorded, tmp_path, name):
    factories, _ = recorded
    provider = factories[name].providers["validation-2023"]
    path = tmp_path / f"{name}.json"
    digest = save_artifact(provider, path, code_version="test")
    loaded = load_artifact(path, provider.features)
    assert json.loads(path.read_text())["sha256"] == digest
    assert loaded.model_version == provider.model_version
    contexts = _contexts(recorded, name)["validation-2023"]
    assert contexts
    for context in contexts:
        assert loaded.predict(context) == provider.predict(context)


def test_absent_artifact_is_an_explicit_error(recorded, tmp_path):
    factories, _ = recorded
    features = factories["logistic"].providers["validation-2023"].features
    with pytest.raises(ArtifactMissing):
        load_artifact(tmp_path / "absent.json", features)


def _saved(recorded, tmp_path, name="logistic"):
    factories, _ = recorded
    provider = factories[name].providers["validation-2023"]
    path = tmp_path / f"{name}.json"
    save_artifact(provider, path, code_version="test")
    return provider, path, json.loads(path.read_text())


def _rewrite(path, document, resign=True):
    if resign:
        document["sha256"] = digest_json(document["payload"])
    path.write_text(json.dumps(document))


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda path, doc: path.write_text(path.read_text()[:-40]),
        lambda path, doc: path.write_bytes(b"\xff\xfe\x00garbage"),
        lambda path, doc: _rewrite(path, {**doc, "schema": "something_else/1"}, resign=False),
        lambda path, doc: _rewrite(
            path,
            {**doc, "payload": {**doc["payload"], "model_version": "edited"}},
            resign=False,
        ),
        lambda path, doc: _rewrite(
            path,
            {
                **doc,
                "payload": {
                    **doc["payload"],
                    "model": {**doc["payload"]["model"], "weights": [0.0, 1.0]},
                },
            },
        ),
        lambda path, doc: _rewrite(
            path,
            {
                **doc,
                "payload": {
                    **doc["payload"],
                    "model": {
                        **doc["payload"]["model"],
                        "weights": [math.nan] * len(doc["payload"]["model"]["weights"]),
                    },
                },
            },
        ),
        lambda path, doc: _rewrite(
            path, {**doc, "payload": {**doc["payload"], "model": {"kind": "unknown/1"}}}
        ),
        lambda path, doc: _rewrite(
            path,
            {
                **doc,
                "payload": {
                    **doc["payload"],
                    "model": {
                        **doc["payload"]["model"],
                        "weights": [10**400] * len(doc["payload"]["model"]["weights"]),
                    },
                },
            },
        ),
        lambda path, doc: _rewrite(
            path,
            {
                **doc,
                "payload": {
                    **doc["payload"],
                    "preprocessor": {
                        **doc["payload"]["preprocessor"],
                        "fills": {
                            **doc["payload"]["preprocessor"]["fills"],
                            "elo": 10**400,
                        },
                    },
                },
            },
        ),
        lambda path, doc: _rewrite(
            path, {**doc, "payload": {**doc["payload"], "training_cutoff": "2023-01-08"}}
        ),
        lambda path, doc: _rewrite(
            path,
            {
                **doc,
                "payload": {
                    **doc["payload"],
                    "training_matches": doc["payload"]["training_matches"][1:],
                },
            },
        ),
        lambda path, doc: _rewrite(
            path,
            {**doc, "payload": {**doc["payload"], "preprocessor": {"levels": "x"}}},
        ),
    ],
    ids=[
        "truncated",
        "not_text",
        "unknown_schema",
        "checksum_mismatch",
        "wrong_width",
        "non_finite_weights",
        "unknown_kind",
        "overflowing_weights",
        "overflowing_fill",
        "naive_training_cutoff",
        "training_matches_short",
        "malformed_preprocessor",
    ],
)
def test_corrupt_artifacts_are_explicit_errors(recorded, tmp_path, corrupt):
    provider, path, document = _saved(recorded, tmp_path)
    corrupt(path, document)
    with pytest.raises(ArtifactCorrupt):
        load_artifact(path, provider.features)


def test_corrupt_booster_is_an_explicit_error(recorded, tmp_path):
    provider, path, document = _saved(recorded, tmp_path, "boosted_tree")
    model = document["payload"]["model"]
    _rewrite(
        path,
        {**document, "payload": {**document["payload"], "model": {**model, "booster": "{oops"}}},
    )
    with pytest.raises(ArtifactCorrupt):
        load_artifact(path, provider.features)


@pytest.mark.parametrize(
    "changes", [{"trained": False}, {"training_rows": 0}, {"training_rows": True}]
)
def test_untrained_artifacts_are_explicit_errors(recorded, tmp_path, changes):
    provider, path, document = _saved(recorded, tmp_path)
    _rewrite(path, {**document, "payload": {**document["payload"], **changes}})
    with pytest.raises(ArtifactUntrained):
        load_artifact(path, provider.features)


def test_untrained_or_declining_candidates_cannot_be_saved(recorded, empty_window, tmp_path):
    factories, _ = recorded
    for provider in (
        LogisticCandidateFactory().fit(empty_window),
        factories["blend"].providers["validation-2023"],
    ):
        with pytest.raises(ArtifactUntrained):
            save_artifact(provider, tmp_path / "never.json", code_version="test")
        assert not (tmp_path / "never.json").exists()


def test_artifacts_refuse_other_feature_states(recorded, tmp_path):
    factories, _ = recorded
    provider, path, _ = _saved(recorded, tmp_path)
    other = factories["logistic"].providers["validation-2024"].features
    with pytest.raises(ArtifactMismatch):
        load_artifact(path, other)


# --- the blend gate ------------------------------------------------------------------


def _rows(first_noise, second_noise, seasons=(2020, 2021, 2022), per_season=500, seed=3):
    rng = random.Random(seed)
    rows = []
    for season in seasons:
        for _ in range(per_season):
            truth = rng.gauss(0, 1.5)
            outcome = int(rng.random() < sigmoid(truth))
            rows.append(
                BlendRow(
                    season,
                    outcome,
                    truth + rng.gauss(0, first_noise),
                    truth + rng.gauss(0, second_noise),
                )
            )
    return rows


def test_gate_keeps_a_blend_of_independent_errors():
    decision = blend_gate(_rows(1.0, 1.0))
    assert decision.kept
    assert 0.2 <= decision.weight <= 0.8
    assert decision.gain > decision.standard_error > 0


def test_gate_drops_identical_components():
    rows = [replace(row, second=row.first) for row in _rows(1.0, 1.0)]
    decision = blend_gate(rows)
    assert decision.status == "dropped_not_validated" and decision.weight is None
    assert decision.gain == 0.0


def test_gate_drops_a_blend_that_only_repeats_the_better_component():
    decision = blend_gate(_rows(0.0, 3.0))
    assert decision.status == "dropped_not_validated"


def test_gate_needs_rows_and_two_seasons():
    assert blend_gate(_rows(1.0, 1.0, per_season=10)).status == "dropped_insufficient_rows"
    assert blend_gate(_rows(1.0, 1.0, seasons=(2022,))).status == "dropped_unvalidated"


def test_gate_scores_each_season_with_choices_from_earlier_seasons_only():
    rows = _rows(1.0, 1.0)
    decision = blend_gate(rows, BlendConfig(weights=(0.0, 0.5, 1.0)))
    gains = []
    for season in (2021, 2022):  # the first tuning season is never scored
        earlier = [row for row in rows if row.season < season]
        held = [row for row in rows if row.season == season]

        def loss(w, earlier=earlier):
            return sum(margin_log_loss(w * r.first + (1 - w) * r.second, r.outcome) for r in earlier)

        weight = min((0.0, 0.5, 1.0), key=loss)
        single = min((0.0, 1.0), key=loss)
        gains.extend(
            margin_log_loss(single * r.first + (1 - single) * r.second, r.outcome)
            - margin_log_loss(weight * r.first + (1 - weight) * r.second, r.outcome)
            for r in held
        )
    assert decision.rows == len(gains) == 1000
    assert decision.gain == pytest.approx(sum(gains) / len(gains), abs=1e-12)
    assert [season for season, _ in decision.season_gains] == [2021, 2022]


def test_a_season_score_never_depends_on_its_own_or_later_outcomes():
    """Rewriting the last season (outcomes and margins) leaves every earlier
    season's score unchanged, and the settings scoring a season are chosen on
    earlier seasons even when later ones favour another setting."""
    rows = _rows(1.0, 1.0, seasons=(2019, 2020, 2021, 2022), per_season=300)
    seasons = [row.season for row in rows]
    outcomes = [row.outcome for row in rows]
    first = {"a": [row.first for row in rows], "b": [-row.first for row in rows]}
    second = {"c": [row.second for row in rows]}
    reference = forward_gate(seasons, outcomes, first, second, ("a", "c"), BlendConfig(min_rows=1))
    rewritten = [1 - y if s == 2022 else y for s, y in zip(seasons, outcomes)]
    flipped_first = {
        label: [-m if s == 2022 else m for s, m in zip(seasons, margins)]
        for label, margins in first.items()
    }
    changed = forward_gate(
        seasons, rewritten, flipped_first, second, ("a", "c"), BlendConfig(min_rows=1)
    )
    assert reference.season_gains[:2] == changed.season_gains[:2]
    assert reference.season_gains[2] != changed.season_gains[2]


def test_blend_season_choices_ignore_results_released_after_it_started():
    """A third of 2021's results are released only after 2022 starts: rewriting
    them leaves 2022's choices and score unchanged, while 2021 itself is still
    scored on them. Without ``known`` the rewrite reaches 2022."""
    rows = _rows(1.0, 1.0, seasons=(2020, 2021, 2022), per_season=300)
    seasons = [row.season for row in rows]
    late = {i for i, season in enumerate(seasons) if season == 2021 and i % 3 == 0}
    known = {
        2021: [i for i, season in enumerate(seasons) if season < 2021],
        2022: [i for i, season in enumerate(seasons) if season < 2022 and i not in late],
    }

    def gate(rows, known):
        return forward_gate(
            [row.season for row in rows],
            [row.outcome for row in rows],
            {"a": [row.first for row in rows], "b": [-row.first for row in rows]},
            {"c": [row.second for row in rows]},
            ("a", "c"),
            BlendConfig(min_rows=1),
            known=known,
        )

    rewritten = [
        replace(row, outcome=1 - row.outcome) if i in late else row
        for i, row in enumerate(rows)
    ]
    reference, changed = gate(rows, known), gate(rewritten, known)
    assert reference.season_gains[1] == changed.season_gains[1]
    assert reference.season_gains[0] != changed.season_gains[0]
    assert gate(rows, None).season_gains[1] != gate(rewritten, None).season_gains[1]


def test_a_season_without_released_earlier_rows_drops_the_blend():
    rows = _rows(1.0, 1.0)
    decision = forward_gate(
        [row.season for row in rows],
        [row.outcome for row in rows],
        {"": [row.first for row in rows]},
        {"": [row.second for row in rows]},
        ("", ""),
        known={2021: range(500), 2022: []},
    )
    assert decision.status == "dropped_insufficient_rows" and decision.weight is None


def test_blend_season_scores_ignore_later_tuning_results(window):
    factory = BlendFactory(
        (LogisticLearner(), BoostedLearner(QUICK_BOOSTED)), blend=BlendConfig(min_rows=1)
    )
    reference = factory.fit(window).gate
    later = replace(
        window,
        matches=tuple(
            flipped(match) if match.event_id >= "synthetic:e2022" else match
            for match in window.matches
        ),
    )
    changed = factory.fit(later).gate
    assert [season for season, _ in reference.season_gains] == [2021, 2022]
    assert reference.season_gains[0] == changed.season_gains[0]
    assert reference.season_gains[1] != changed.season_gains[1]


def test_a_kept_blend_predicts_the_convex_logit_blend(monkeypatch, window, recorded):
    monkeypatch.setattr(
        candidates,
        "forward_gate",
        lambda seasons, outcomes, first, second, final, config, *, known: BlendDecision(
            "kept", 0.25, len(seasons)
        ),
    )
    provider = BlendFactory(
        (LogisticLearner(), BoostedLearner(QUICK_BOOSTED)), blend=BlendConfig(min_rows=1)
    ).fit(window)
    assert provider.trained and ":weight=0.25:kept:" in provider.model_version
    first, second = provider.tuned
    for context in _contexts(recorded, fresh=True)["validation-2023"][:20]:
        x, block = provider.encode(provider.features.features(context))
        expected = 0.25 * first.model.margin(x, block) + 0.75 * second.model.margin(x, block)
        response = provider.predict(context)
        assert response.player1_win_probability == pytest.approx(sigmoid(expected), abs=1e-15)
        mirrored = provider.predict(context.swapped())
        assert abs(response.player1_win_probability + mirrored.player1_win_probability - 1) < 1e-12


def test_a_dropped_blend_never_substitutes_a_component(recorded):
    factories, _ = recorded
    for provider in factories["blend"].providers.values():
        assert provider.model is None and not provider.gate.kept
        assert provider.refusal == f"blend_{provider.gate.status}"
        assert f":weight=none:{provider.gate.status}:" in provider.model_version


def test_blend_with_an_untuned_component_is_dropped(window, recorded):
    provider = BlendFactory(
        (LogisticLearner(), BoostedLearner(QUICK_BOOSTED)),
        tuning=TuningConfig(min_rows=10**6),
    ).fit(window)
    assert provider.gate.status == "dropped_untuned_component"
    with pytest.raises(PredictionUnavailable, match="blend_dropped_untuned_component"):
        provider.predict(_contexts(recorded, fresh=True)["validation-2023"][0])


# --- configuration -------------------------------------------------------------------


def test_config_digests_bind_every_setting():
    base = LogisticCandidateFactory().config_digest
    for config in (
        LogisticConfig(ridge_grid=(1.0, 2.0)),
        LogisticConfig(default_ridge=3.0),
        LogisticConfig(iterations=7),
        LogisticConfig(tuning=TuningConfig(seasons=2)),
        LogisticConfig(features=FeatureConfig(form_matches=9)),
    ):
        assert LogisticCandidateFactory(config=config).config_digest != base
    boosted_base = BoostedTreeFactory().config_digest
    for config in (
        BoostedConfig(depth_grid=(4,)),
        BoostedConfig(rounds_grid=(10,)),
        BoostedConfig(learning_rate=0.2),
        BoostedConfig(seed=1),
        BoostedConfig(features=FeatureConfig(form_matches=9)),
    ):
        assert BoostedTreeFactory(config=config).config_digest != boosted_base
    learners = (LogisticLearner(), BoostedLearner())
    blend_base = BlendFactory(learners).config_digest
    assert BlendFactory(learners, blend=BlendConfig(min_z=2.0)).config_digest != blend_base
    assert BlendFactory((LogisticLearner(iterations=3), BoostedLearner())).config_digest != (
        blend_base
    )


@pytest.mark.parametrize(
    "build",
    [
        lambda: LogisticConfig(ridge_grid=()),
        lambda: LogisticConfig(ridge_grid=(1.0, 1.0)),
        lambda: LogisticConfig(ridge_grid=(-1.0,)),
        lambda: LogisticConfig(default_ridge=math.inf),
        lambda: LogisticConfig(iterations=0),
        lambda: TuningConfig(seasons=0),
        lambda: TuningConfig(min_rows=0),
        lambda: BlendConfig(weights=(1.5,)),
        lambda: BlendConfig(min_z=-1.0),
        lambda: BlendConfig(min_rows=0),
        lambda: BoostedConfig(depth_grid=()),
        lambda: BoostedConfig(rounds_grid=(0,)),
        lambda: BoostedConfig(learning_rate=0.0),
    ],
)
def test_invalid_configurations_are_refused(build):
    with pytest.raises(ValueError):
        build()


def test_providers_refuse_a_foreign_preprocessor(recorded):
    factories, _ = recorded
    provider = factories["logistic"].providers["validation-2023"]
    other = factories["logistic"].providers["validation-2024"]
    with pytest.raises(ArtifactMismatch):
        CandidateProvider(
            features=provider.features,
            preprocessor=other.preprocessor,
            model=provider.model,
            kind=provider.kind,
            model_version=provider.model_version,
            training_rows=provider.training_rows,
        )


# --- the legacy predictors -----------------------------------------------------------


def _trained_outcome():
    rng = random.Random(5)
    features = [[rng.gauss(0, 1) for _ in range(4)] for _ in range(80)]
    outcomes = [int(row[0] + rng.gauss(0, 0.5) > 0) for row in features]
    predictor = OutcomePredictor()
    predictor.train(features, outcomes, ["a", "b", "c", "d"])
    return predictor


def test_legacy_outcome_artifacts_round_trip(tmp_path):
    predictor = _trained_outcome()
    path = tmp_path / "outcome.joblib"
    predictor.save_model(str(path))
    restored = OutcomePredictor()
    restored.load_model(str(path))
    features = [0.3, -0.1, 0.2, 0.0]
    assert restored.predict(features).confidence == predictor.predict(features).confidence


def test_legacy_outcome_artifacts_fail_explicitly(tmp_path):
    with pytest.raises(FileNotFoundError):
        OutcomePredictor().load_model(str(tmp_path / "absent.joblib"))
    corrupt = tmp_path / "corrupt.joblib"
    corrupt.write_bytes(b"not a model")
    with pytest.raises(ModelArtifactError):
        OutcomePredictor().load_model(str(corrupt))
    from sklearn.linear_model import LogisticRegression

    unfitted = tmp_path / "unfitted.joblib"
    metadata = {"is_trained": True, "feature_names": [], "training_scores": {}, "feature_importance": {}}
    joblib.dump({"models": {"primary": LogisticRegression()}, "metadata": metadata}, unfitted)
    with pytest.raises(ModelArtifactError, match="unfitted"):
        OutcomePredictor().load_model(str(unfitted))
    untrained = tmp_path / "untrained.joblib"
    joblib.dump({"models": {}, "metadata": {**metadata, "is_trained": False}}, untrained)
    with pytest.raises(ModelArtifactError, match="no trained model"):
        OutcomePredictor().load_model(str(untrained))
    with pytest.raises(ModelNotTrained):
        OutcomePredictor().save_model(str(tmp_path / "never.joblib"))
    assert not (tmp_path / "never.joblib").exists()


def test_legacy_ranking_fallback_is_never_labelled_a_trained_model():
    result = PredictionEnsemble().predict_match(
        {"current_ranking": 10}, {"current_ranking": 40}, {}
    )
    assert result.models_used == []
    assert result.explanation["fallbacks"] == {
        "outcome": "ranking_fallback",
        "upset": "ranking_fallback",
    }
    assert result.explanation["trained_ml"] is False


def test_legacy_ensemble_with_a_missing_outcome_model_fails(tmp_path):
    ensemble = PredictionEnsemble()
    ensemble.feature_extractor.fit_transformers([{"observed": 2.0}, {"observed": 6.0}])
    ensemble.is_trained = True
    base = str(tmp_path / "saved")
    ensemble.save_ensemble(base)
    assert not Path(f"{base}_outcome.joblib").exists()
    PredictionEnsemble().load_ensemble(base)  # an untrained outcome model is not required
    metadata = json.loads(Path(f"{base}_ensemble.json").read_text())
    metadata["outcome_trained"] = True
    Path(f"{base}_ensemble.json").write_text(json.dumps(metadata))
    with pytest.raises(FileNotFoundError):
        PredictionEnsemble().load_ensemble(base)


# --- review regressions ----------------------------------------------------------------


def test_ridge_labels_never_merge_distinct_values():
    learner = LogisticLearner(ridge_grid=(1.0,), default_ridge=1.0000001)
    assert learner.labels == ("ridge=1.0",)
    assert learner.default_label == "ridge=1.0000001"
    assert learner._ridge("ridge=1.0") == 1.0
    assert learner._ridge("ridge=1.0000001") == 1.0000001
    assert LogisticLearner(ridge_grid=(1.0,), default_ridge=1.0).default_label == "ridge=1.0"


def _split(splits, season):
    (split,) = [split for split in splits if split.season == season]
    return split


def test_split_elo_and_preprocessing_ignore_the_scored_season_and_later(window):
    reference = candidates.chronological_splits(fit_features(window), window, TuningConfig())
    split = _split(reference, 2021)
    later = replace(
        window,
        matches=tuple(
            flipped(match) if match.event_id >= "synthetic:e2021" else match
            for match in window.matches
        ),
        statistics=tuple(
            stats for stats in window.statistics if stats.provenance.available_at < split.cutoff
        ),
    )
    changed = _split(
        candidates.chronological_splits(fit_features(later), later, TuningConfig()), 2021
    )
    assert changed.elo_parameters == split.elo_parameters
    assert changed.preprocessor == split.preprocessor
    assert changed.train == split.train
    assert [row.match_id for row in changed.test] == [row.match_id for row in split.test]
    assert [row.outcome for row in changed.test] != [row.outcome for row in split.test]


def test_split_priors_wait_for_statistics_publication(window):
    split_cutoff = _split(
        candidates.chronological_splits(fit_features(window), window, TuningConfig()), 2021
    ).cutoff
    moved_ids = {
        stats.match_id for stats in window.statistics if stats.match_id.startswith("synthetic:m2020")
    }
    late = split_cutoff + timedelta(days=60)

    def published_late(stats):
        provenance = replace(
            stats.provenance, available_at=late, ingested_at=late + timedelta(hours=1)
        )
        return replace(stats, provenance=provenance)

    moved = replace(
        window,
        statistics=tuple(
            published_late(stats) if stats.match_id in moved_ids else stats
            for stats in window.statistics
        ),
    )
    removed = replace(
        window,
        statistics=tuple(
            stats for stats in window.statistics if stats.match_id not in moved_ids
        ),
    )

    def preprocessor(variant):
        splits = candidates.chronological_splits(fit_features(variant), variant, TuningConfig())
        return _split(splits, 2021).preprocessor

    assert moved_ids
    assert preprocessor(moved) == preprocessor(removed)
    assert preprocessor(moved) != preprocessor(window)


def test_gate_comparator_breaks_ties_like_the_weight_search():
    rows = [BlendRow(2021, 1, 0.0, 0.0)] * 100 + [BlendRow(2022, 1, -2.0, 2.0)] * 100
    decision = blend_gate(rows, BlendConfig(min_rows=1))
    assert decision.status == "dropped_not_validated"
    assert decision.gain == 0.0


def test_artifacts_refuse_a_feature_state_before_their_training_cutoff(
    recorded, tmp_path, dataset, policy
):
    provider, path, _ = _saved(recorded, tmp_path)
    earlier = fit_features(_window(dataset, policy, 2021))
    assert earlier.as_of < provider.training_cutoff
    with pytest.raises(ArtifactMismatch, match="trained through"):
        load_artifact(path, earlier)
    with pytest.raises(ArtifactMismatch, match="training cutoff"):
        CandidateProvider(
            features=earlier,
            preprocessor=earlier.preprocessor,
            model=provider.model,
            kind=provider.kind,
            model_version=provider.model_version,
            training_rows=provider.training_rows,
            training_cutoff=provider.training_cutoff,
        )


def test_preprocessor_decoding_refuses_values_fit_cannot_produce(recorded):
    factories, _ = recorded
    stored = factories["logistic"].providers["validation-2023"].preprocessor.to_dict()
    for changes in ({"serve_prior": 1.1}, {"return_prior": -0.1}, {"serve_prior_points": -1}):
        with pytest.raises(ValueError):
            FeaturePreprocessor.from_dict({**stored, **changes})
    restored = FeaturePreprocessor.from_dict(
        {**stored, "serve_prior": None, "return_prior": None, "serve_prior_points": 0}
    )
    assert restored.serve_prior is None and restored.serve_prior_points == 0


def test_legacy_ensemble_load_clears_a_previous_outcome_model(tmp_path):
    saved = PredictionEnsemble()
    saved.feature_extractor.fit_transformers([{"observed": 2.0}, {"observed": 6.0}])
    saved.is_trained = True
    base = str(tmp_path / "untrained_outcome")
    saved.save_ensemble(base)
    receiving = PredictionEnsemble()
    receiving.outcome_predictor = _trained_outcome()
    receiving.load_ensemble(base)
    assert not receiving.outcome_predictor.is_trained
    result = receiving.predict_match({"current_ranking": 3}, {"current_ranking": 30}, {})
    assert result.explanation["trained_ml"] is False
    assert "outcome" not in result.models_used


def test_splits_train_only_on_results_released_by_their_cutoff(window):
    splits = candidates.chronological_splits(fit_features(window), window, TuningConfig())
    cutoff = _split(splits, 2021).cutoff
    last_2020 = max(
        (event for event in window.events if event.start_date.year == 2020),
        key=lambda event: event.start_date,
    )
    late = cutoff + timedelta(days=30)
    moved = {match.match_id for match in window.matches if match.event_id == last_2020.event_id}

    def published_late(match):
        provenance = replace(
            match.provenance, available_at=late, ingested_at=late + timedelta(hours=1)
        )
        return replace(match, provenance=provenance)

    delayed = replace(
        window,
        matches=tuple(
            published_late(match) if match.match_id in moved else match
            for match in window.matches
        ),
    )
    delayed_splits = candidates.chronological_splits(
        fit_features(delayed), delayed, TuningConfig()
    )
    trained = {row.match_id for row in _split(splits, 2021).train}
    assert moved & trained  # released by the cutoff: eligible
    assert not moved & {row.match_id for row in _split(delayed_splits, 2021).train}
    # Known by the next split's cutoff, so that split trains on them again.
    assert moved & {row.match_id for row in _split(delayed_splits, 2022).train}


def test_candidates_refuse_matches_they_were_trained_on(recorded, tmp_path):
    factories, _ = recorded
    provider = factories["logistic"].providers["validation-2023"]
    context = _contexts(recorded)["validation-2023"][0]
    trained_on = sorted(provider.training_matches)[-1]
    assert len(provider.training_matches) == provider.training_rows
    with pytest.raises(PredictionUnavailable, match="target_in_training_data"):
        provider.predict(replace(context, target_match_id=trained_on))
    path = tmp_path / "logistic.json"
    save_artifact(provider, path, code_version="test")
    loaded = load_artifact(path, provider.features)
    assert loaded.training_matches == provider.training_matches
    with pytest.raises(PredictionUnavailable, match="target_in_training_data"):
        loaded.predict(replace(context, target_match_id=trained_on))


def test_artifacts_compare_exact_elo_settings(recorded, tmp_path):
    provider, path, document = _saved(recorded, tmp_path)
    parameters = provider.features.elo_parameters
    nudged = replace(parameters, slope_bo3=parameters.slope_bo3 + 1e-12)
    assert nudged.label() == parameters.label()  # the rounded label cannot tell them apart
    _rewrite(
        path,
        {
            **document,
            "payload": {**document["payload"], "elo_parameters": candidates.elo_record(nudged)},
        },
    )
    with pytest.raises(ArtifactMismatch):
        load_artifact(path, provider.features)
    record = candidates.elo_record(replace(parameters, shrinkage=math.inf))
    assert json.loads(json.dumps(record, allow_nan=False)) == record


def test_legacy_ensemble_failed_load_changes_nothing(tmp_path):
    saved = PredictionEnsemble()
    saved.feature_extractor.fit_transformers([{"observed": 2.0}, {"observed": 6.0}])
    saved.is_trained = True
    base = str(tmp_path / "missing_outcome")
    saved.save_ensemble(base)
    metadata = json.loads(Path(f"{base}_ensemble.json").read_text())
    metadata["outcome_trained"] = True
    Path(f"{base}_ensemble.json").write_text(json.dumps(metadata))
    receiving = PredictionEnsemble()
    extractor, outcome = receiving.feature_extractor, _trained_outcome()
    receiving.outcome_predictor = outcome
    with pytest.raises(FileNotFoundError):
        receiving.load_ensemble(base)
    assert receiving.feature_extractor is extractor
    assert receiving.outcome_predictor is outcome
