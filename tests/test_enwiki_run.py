"""The private real-data runner (#77), exercised on invented data only."""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from tennis_api.evaluation.calibration import CalibrationConfig
from tennis_api.evaluation.candidates import LogisticCandidateFactory, LogisticConfig
from tennis_api.evaluation.data import DataGateBlocked, DatasetOrigin, EvaluationDataset
from tennis_api.evaluation.elo import EloConfig, EloFactory
from tennis_api.evaluation.enwiki_run import (
    PrivateOutputRefused,
    Renamed,
    require_fresh_output,
    require_private_staging,
    require_separate_ledger,
    RunPlan,
    default_plan,
    main,
    newcomer_variants,
    require_private_output,
    run,
)
from tennis_api.evaluation import enwiki_run
from tennis_api.evaluation.harness import EvaluationConfig
from tennis_api.evaluation.registry import EvaluationLedger
from tennis_api.evaluation.synthetic import synthetic_dataset
from tennis_api.models.canonical import Provenance
from tennis_api.source_policy import load_policy

REPOSITORY = Path(__file__).resolve().parents[1]
POLICY = load_policy(REPOSITORY / "docs/data/historical_source_policy.json")
RUN_AT = datetime(2026, 12, 15, tzinfo=timezone.utc)
QUICK_ELO = EloConfig(k_grid=(24.0, 32.0), half_life_grid=(None,), shrinkage_grid=(16.0,))
CALIBRATION = CalibrationConfig(min_rows=60, isotonic_min_rows=40)
METRIC_KEYS = {"log_loss", "brier", "accuracy", "ece", "calibration_in_the_large"}


def _plan() -> RunPlan:
    return RunPlan(
        candidates=(
            LogisticCandidateFactory(),
            LogisticCandidateFactory(
                name="logistic_calibrated", config=LogisticConfig(calibration=CALIBRATION)
            ),
        ),
        calibrated={"logistic_calibrated": "logistic"},
        elo=QUICK_ELO,
        offsets=(-100.0,),
        config=EvaluationConfig(bootstrap_replicates=5),
        eval_seasons=(2024,),
    )


def _keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in _keys(item)}
    if isinstance(value, list):
        return {key for item in value for key in _keys(item)}
    return set()


@pytest.fixture(scope="module")
def dataset() -> EvaluationDataset:
    return synthetic_dataset(players=32, events_per_season=4)


@pytest.fixture(scope="module")
def outcome(tmp_path_factory, dataset):
    out = tmp_path_factory.mktemp("private") / "reports"
    summary = run(
        dataset, out, policy=POLICY, as_of=RUN_AT.date(), run_at=RUN_AT,
        code_version="test", plan=_plan(), adapter_quarantine={"invented_reason": 2},
    )
    return out, summary


def test_reports_stay_inside_the_ignored_cache_or_outside_the_repository(tmp_path):
    assert require_private_output(tmp_path / "x", REPOSITORY) == (tmp_path / "x").resolve()
    inside = REPOSITORY / "cache" / "enwiki-20261201" / "reports"
    assert require_private_output(inside, REPOSITORY) == inside.resolve()
    for path in (REPOSITORY / "docs" / "reports", REPOSITORY, REPOSITORY / "cache-copy"):
        with pytest.raises(PrivateOutputRefused):
            require_private_output(path, REPOSITORY)
    # ``..`` cannot climb out of cache/ into tracked folders.
    with pytest.raises(PrivateOutputRefused):
        require_private_output(REPOSITORY / "cache" / ".." / "docs", REPOSITORY)


def test_every_report_is_written_and_the_summary_carries_no_metric(outcome):
    out, summary = outcome
    expected = {
        "dataset_summary.json", "development.json", "baselines.json", "features.json",
        "comparison.json", "thresholds.json", "monitoring.json",
    }
    assert set(summary["files"]) == expected
    assert {path.name for path in out.iterdir()} == expected | {"run.json"}
    for name, digest in summary["files"].items():
        assert hashlib.sha256((out / name).read_bytes()).hexdigest() == digest
    assert json.loads((out / "run.json").read_text()) == summary
    assert not _keys(summary) & METRIC_KEYS
    assert summary["folds"] == ["validation-2024"]
    assert summary["policy_version"] == POLICY["policy_version"]
    assert summary["providers"] == sorted(
        ["ranking_baseline", "elo", "surface_elo", "elo_newcomer_-100", "logistic",
         "logistic_calibrated"]
    )


def test_the_dataset_report_counts_records_and_both_quarantines(outcome, dataset):
    out, summary = outcome
    report = json.loads((out / "dataset_summary.json").read_text())
    assert report["dataset_digest"] == summary["dataset_digest"] == dataset.digest
    assert report["events"] == len(dataset.events) == summary["events"]
    assert report["matches"] == len(dataset.matches)
    assert sum(report["matches_by_partition"].values()) == len(dataset.matches)
    assert set(report["events_by_partition"]) == {"train", "validation", "holdout", "shadow"}
    assert report["adapter_quarantine"] == {"invented_reason": 2}
    # Result statuses are summarised for the development seasons only.
    assert "matches_by_status" not in report
    development = report["matches_by_partition"]["train"] + report["matches_by_partition"][
        "validation"
    ]
    assert sum(report["development_matches_by_status"].values()) == development
    assert report["prepare_quarantine"] == {}
    assert report["rankings"] > 0 and report["statistics"] == 0


def test_baselines_record_tuned_elo_the_format_decision_and_the_newcomer_fit(outcome):
    out, _ = outcome
    report = json.loads((out / "baselines.json").read_text())
    fold = "validation-2024"
    for name in ("elo", "surface_elo", "elo_newcomer_-100"):
        (version,) = report["model_versions"][name][fold]
        assert ":k=" in version and ":format=" in version
        assert report["best_of_5"][name][fold] and all(report["best_of_5"][name][fold])
    newcomer = report["newcomer_offset"]
    assert newcomer["offsets"] == {"elo": 0.0, "elo_newcomer_-100": -100.0}
    assert (newcomer["prior_rating"], newcomer["after_days"]) == (1500.0, 365.0)
    entry = newcomer["by_fold"][fold]
    assert entry["shared"] > 0 and set(entry["log_loss"]) == {"elo", "elo_newcomer_-100"}
    assert newcomer["lowest_log_loss"][fold] in (0.0, -100.0)


def test_feature_comparison_threshold_and_monitoring_reports(outcome):
    out, _ = outcome
    features = json.loads((out / "features.json").read_text())
    entry = features["logistic"]["validation-2024"]
    # The canonical contracts carry no birth date, so ``age`` is always missing.
    assert entry["missing"]["age"] == entry["predicted"] > 0
    assert entry["missing_share"]["age"] == 1.0
    comparison = json.loads((out / "comparison.json").read_text())
    assert set(comparison["release_decisions"]) == {"logistic", "logistic_calibrated"}
    for decision in comparison["release_decisions"].values():
        assert decision["selected"] in ("logistic", "logistic_calibrated",
                                        "ranking_baseline", "elo", "surface_elo")
    assert set(comparison["calibration_comparison"]["validation-2024"]) == {
        "logistic_calibrated"
    }
    assert "elo" in comparison["baseline_comparison"]["validation-2024"]["logistic"]
    thresholds = json.loads((out / "thresholds.json").read_text())
    assert thresholds["applied"]["baseline"] == "ranking_baseline"
    assert {item["provider"] for item in thresholds["results"]} >= {"logistic", "elo"}
    monitoring = json.loads((out / "monitoring.json").read_text())
    assert monitoring["window"] == 500 and monitoring["min_cohort_matches"] == 30
    surfaces = monitoring["folds"]["validation-2024"]["cohorts"]["surface"]
    total = monitoring["folds"]["validation-2024"]["matches"]
    assert sum(item["matches"] for item in surfaces.values()) == total
    for item in surfaces.values():
        share = item["matches"] / total * 500
        assert item["expected_in_window"] == pytest.approx(share)
        assert item["alarm_possible_in_window"] is (share >= 30)


def test_a_real_dataset_is_refused_before_anything_is_written(tmp_path, dataset):
    def relabel(provenance: Provenance) -> Provenance:
        return Provenance(
            source="enwiki_atp_singles_draws", source_version="enwiki-20261201",
            source_record_id=provenance.source_record_id, observed_at=provenance.observed_at,
            available_at=provenance.available_at, ingested_at=provenance.ingested_at,
        )

    from dataclasses import replace

    real = EvaluationDataset(
        origin=DatasetOrigin.SOURCE,
        source_id="enwiki_atp_singles_draws",
        source_version="enwiki-20261201",
        events=tuple(replace(e, provenance=relabel(e.provenance)) for e in dataset.events),
        matches=tuple(replace(m, provenance=relabel(m.provenance)) for m in dataset.matches),
    )
    blocked = deepcopy(POLICY)
    blocked["permissions"]["license_grants"] = []
    with pytest.raises(DataGateBlocked) as error:
        run(real, tmp_path / "out", policy=blocked, as_of=RUN_AT.date(), run_at=RUN_AT,
            code_version="test", plan=_plan())
    assert "automated_ingestion:no_valid_license_grant" in error.value.args[0]
    assert not (tmp_path / "out").exists()


def _run(dataset, out, **extra):
    return run(dataset, out, policy=POLICY, as_of=RUN_AT.date(), run_at=RUN_AT,
               code_version="test", plan=_plan(), **extra)


def test_a_folder_holding_files_is_refused_before_anything_is_written(tmp_path, dataset):
    out = tmp_path / "out"
    out.mkdir()
    (out / "run.json").write_text("an older run\n")
    ledger = tmp_path / "ledger.jsonl"
    with pytest.raises(PrivateOutputRefused, match="not an empty folder"):
        _run(dataset, out, ledger=EvaluationLedger(ledger))
    assert [path.name for path in out.iterdir()] == ["run.json"]
    assert not ledger.exists()
    with pytest.raises(PrivateOutputRefused):
        require_fresh_output(out / "run.json")
    require_fresh_output(tmp_path / "new")
    (tmp_path / "empty").mkdir()
    require_fresh_output(tmp_path / "empty")


def test_an_empty_folder_is_filled_from_a_fresh_generation(tmp_path, dataset):
    out = tmp_path / "out"
    out.mkdir()
    summary = _run(dataset, out)
    assert json.loads((out / "run.json").read_text()) == summary
    assert [path.name for path in tmp_path.iterdir()] == ["out"]
    assert not [path for path in out.iterdir() if path.name.startswith(".")]


def test_an_interrupted_run_leaves_no_folder_behind(tmp_path, dataset, monkeypatch):
    write = enwiki_run._write

    def failing(folder, name, payload):
        if name == "monitoring.json":
            raise OSError("disk full")
        return write(folder, name, payload)

    monkeypatch.setattr(enwiki_run, "_write", failing)
    with pytest.raises(OSError, match="disk full"):
        _run(dataset, tmp_path / "out")
    assert list(tmp_path.iterdir()) == []


def test_the_cache_root_is_refused_since_its_run_would_be_staged_in_the_repository(
    tmp_path, dataset
):
    repository = tmp_path / "repo"
    (repository / "cache").mkdir(parents=True)
    with pytest.raises(PrivateOutputRefused, match="staged in the repository"):
        run(dataset, repository / "cache", policy=POLICY, as_of=RUN_AT.date(),
            run_at=RUN_AT, code_version="test", plan=_plan(), repository=repository)
    assert list((repository / "cache").iterdir()) == []
    assert [path.name for path in repository.iterdir()] == ["cache"]
    require_private_staging(repository / "cache" / "reports", repository)
    require_private_staging(tmp_path / "elsewhere" / "reports", repository)


@pytest.mark.parametrize("where", ["in", "is", "holds", "lock"])
def test_a_ledger_overlapping_the_reports_is_refused_before_any_write(tmp_path, dataset, where):
    # For "lock", the ledger's lock file (ledger path + ".lock") is the folder.
    out = tmp_path / ("ledger.jsonl.lock" if where == "lock" else "out")
    ledger = {
        "in": out / "development.json",
        "is": out,
        "holds": tmp_path,
        "lock": tmp_path / "ledger.jsonl",
    }[where]
    with pytest.raises(PrivateOutputRefused, match="overlaps the report folder"):
        _run(dataset, out, ledger=EvaluationLedger(ledger))
    assert not out.exists() and not (tmp_path / "ledger.jsonl").exists()
    require_separate_ledger(tmp_path / "out", tmp_path / "ledger.jsonl")
    require_separate_ledger(tmp_path / "out", tmp_path / "out-ledger.jsonl")


def test_the_lock_beside_a_symlinked_ledger_is_named_from_the_given_path(tmp_path):
    # EvaluationLedger(alias) locks alias.jsonl.lock, not the target's lock.
    (tmp_path / "ledger.jsonl").touch()
    (tmp_path / "alias.jsonl").symlink_to(tmp_path / "ledger.jsonl")
    require_separate_ledger(tmp_path / "ledger.jsonl.lock", tmp_path / "alias.jsonl")
    with pytest.raises(PrivateOutputRefused, match="overlaps the report folder"):
        require_separate_ledger(tmp_path / "alias.jsonl.lock", tmp_path / "alias.jsonl")


def test_a_lock_symlinked_into_the_reports_is_refused(tmp_path):
    out = tmp_path / "out"
    (tmp_path / "ledger.jsonl.lock").symlink_to(out / "lock")
    with pytest.raises(PrivateOutputRefused, match="overlaps the report folder"):
        require_separate_ledger(out, tmp_path / "ledger.jsonl")


def test_the_command_refuses_an_overlapping_ledger_before_reading_the_manifest(
    tmp_path, capsys
):
    out = tmp_path / "out"
    code = main([
        "--raw-root", str(tmp_path / "missing"), "--manifest", str(tmp_path / "missing.json"),
        "--out", str(out), "--ledger", str(out / "ledger.jsonl"),
    ])
    assert code == 1
    assert "overlaps the report folder" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == []


def test_the_command_refuses_a_folder_holding_files_before_reading_the_manifest(
    tmp_path, capsys
):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "dataset.json").write_text("{}\n")
    code = main([
        "--raw-root", str(tmp_path / "missing"), "--manifest", str(tmp_path / "missing.json"),
        "--out", str(tmp_path / "out"),
    ])
    assert code == 1
    assert "not an empty folder" in capsys.readouterr().err
    assert (tmp_path / "out" / "dataset.json").read_text() == "{}\n"


def test_the_calibration_comparison_uses_the_configured_bins(tmp_path, dataset):
    plan = _plan()
    plan = RunPlan(**{**plan.__dict__, "config": EvaluationConfig(
        bootstrap_replicates=0, reliability_bins=4)})
    run(dataset, tmp_path / "out", policy=POLICY, as_of=RUN_AT.date(), run_at=RUN_AT,
        code_version="test", plan=plan)
    comparison = json.loads((tmp_path / "out" / "comparison.json").read_text())
    entry = comparison["calibration_comparison"]["validation-2024"]["logistic_calibrated"]
    for side in ("before", "after"):
        assert 0 < len(entry[side]["reliability"]) <= 4


def test_the_command_refuses_a_tracked_output_before_reading_the_manifest(tmp_path, capsys):
    code = main([
        "--raw-root", str(tmp_path / "missing"), "--manifest", str(tmp_path / "missing.json"),
        "--out", str(REPOSITORY / "docs" / "private"),
    ])
    assert code == 1
    assert "write real-data reports under cache/" in capsys.readouterr().err
    assert not (REPOSITORY / "docs" / "private").exists()


def test_variants_rename_elo_and_keep_its_digest():
    (variant,) = newcomer_variants((-150.0,), QUICK_ELO)
    assert variant.name == "elo_newcomer_-150"
    assert variant.factory == EloFactory(config=EloConfig(**{**QUICK_ELO.__dict__,
                                                              "newcomer_offset": -150.0}))
    assert variant.config_digest == variant.factory.config_digest
    with pytest.raises(TypeError):
        _ = Renamed(object(), "x").config_digest  # type: ignore[arg-type]


def test_the_default_plan_pairs_each_calibrated_candidate_with_its_twin():
    pytest.importorskip("xgboost")
    plan = default_plan()
    names = [factory.name for factory in plan.candidates]  # type: ignore[attr-defined]
    assert names == ["logistic", "logistic_calibrated", "boosted_tree", "boosted_calibrated",
                     "blend", "blend_calibrated"]
    assert dict(plan.calibrated) == {
        "logistic_calibrated": "logistic", "boosted_calibrated": "boosted_tree",
        "blend_calibrated": "blend",
    }
    assert [f.name for f in default_plan(boosted=False).candidates] == names[:2]  # type: ignore[attr-defined]
