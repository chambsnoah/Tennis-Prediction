"""The 2023/2024 legacy prediction outputs stay regression fixtures (#10)."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from tennis_api.evaluation.data import DatasetOrigin, EvaluationDataset
from tennis_api.evaluation.legacy_outputs import (
    LEGACY_SEASONS,
    snapshot,
    snapshot_document,
    verify,
)
from web_interface.legacy_data import Gender, LegacyCatalog

REPOSITORY = Path(__file__).resolve().parent.parent
RECORDED = REPOSITORY / "tests" / "fixtures" / "legacy_outputs.json"


def _recorded() -> dict:
    return json.loads(RECORDED.read_text(encoding="utf-8"))


def test_the_legacy_outputs_match_their_recorded_checksums():
    assert verify(REPOSITORY, _recorded()) == []


def test_the_recorded_snapshot_covers_every_legacy_tournament():
    recorded = _recorded()
    assert recorded["role"] == "regression_fixture"
    assert recorded["training_truth"] is False
    folders = {"/".join(item["relative_path"].split("/")[:2]) for item in recorded["outputs"]}
    expected = {
        f"{season}/{slam}{season}"
        for season in LEGACY_SEASONS
        for slam in ("au", "rg", "wimby", "us")
    }
    assert folders == expected
    assert sum(item["relative_path"].endswith("preds.txt") for item in recorded["outputs"]) == 7


def test_the_legacy_catalog_still_reads_every_recorded_player_list():
    catalog = LegacyCatalog(REPOSITORY)
    tournaments = catalog.tournaments()
    assert {item["id"] for item in tournaments} >= {
        f"{season}/{slam}{season}" for season in LEGACY_SEASONS for slam in ("rg", "wimby")
    }
    for item in tournaments:
        for sex in Gender:
            if item[f"has_{sex.value}"]:
                assert catalog.players(item["id"], sex)


def _tree(tmp_path: Path) -> Path:
    for relative, body in {
        "2023/xx2023/preds.txt": "Male\nannealing\n['Invented A']\n1.0\n",
        "2023/xx2023/players_male.json": '{"Invented A": {"seed": 1}}',
        "2023/xx2023/tool.py": "print('code is not an output')\n",
        "2024/yy2024/bracket_filled_male.json": '[["Invented A", "Invented B"]]',
        "2025/zz2025/preds.txt": "outside the legacy seasons\n",
    }.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    return tmp_path


def test_a_snapshot_records_only_legacy_season_outputs_not_code(tmp_path):
    root = _tree(tmp_path)
    assert [item.relative_path for item in snapshot(root)] == [
        "2023/xx2023/players_male.json",
        "2023/xx2023/preds.txt",
        "2024/yy2024/bracket_filled_male.json",
    ]
    assert verify(root, snapshot_document(root)) == []


def test_a_changed_missing_or_added_output_is_reported(tmp_path):
    root = _tree(tmp_path)
    recorded = snapshot_document(root)
    (root / "2023/xx2023/preds.txt").write_text("Male\nannealing\n['Invented B']\n2.0\n")
    (root / "2024/yy2024/bracket_filled_male.json").unlink()
    (root / "2024/yy2024/preds.txt").write_text("new\n")
    (root / "2023/xx2023/tool.py").write_text("print('edited code is ignored')\n")
    assert verify(root, recorded) == [
        "missing:2024/yy2024/bracket_filled_male.json",
        "unrecorded:2024/yy2024/preds.txt",
        "changed:2023/xx2023/preds.txt",
    ]


def test_a_snapshot_claiming_training_truth_is_refused(tmp_path):
    root = _tree(tmp_path)
    recorded = snapshot_document(root) | {"training_truth": True}
    assert verify(root, recorded) == ["snapshot_must_declare_not_training_truth"]


@pytest.mark.parametrize("origin", list(DatasetOrigin))
@pytest.mark.parametrize("source_id", ["legacy", "legacy_prediction_outputs"])
def test_no_evaluation_dataset_may_name_the_legacy_outputs_as_source(origin, source_id):
    with pytest.raises(ValueError, match="not training truth"):
        EvaluationDataset(
            origin=origin, source_id=source_id, source_version="2024",
            events=(), matches=(),
        )


def test_no_model_or_ingestion_code_reads_the_legacy_folders():
    allowed = {REPOSITORY / "tennis_api" / "evaluation" / "legacy_outputs.py"}
    offenders = []
    for path in sorted((REPOSITORY / "tennis_api").rglob("*.py")):
        if path in allowed:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [alias.name for alias in node.names]
                module = getattr(node, "module", None) or ""
                if "legacy_data" in module or any("legacy_data" in n for n in names):
                    offenders.append(f"{path.name}: imports legacy_data")
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if any(node.value.startswith(f"{season}/") for season in LEGACY_SEASONS):
                    offenders.append(f"{path.name}: {node.value!r}")
                if "TENNIS_DATA_ROOT" in node.value:
                    offenders.append(f"{path.name}: TENNIS_DATA_ROOT")
    assert offenders == []
