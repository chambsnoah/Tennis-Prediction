"""The 2023/2024 legacy prediction outputs, kept as regression fixtures.

The folders ``2023/`` and ``2024/`` hold what the original seed-and-annealing
tool read and produced for eight Grand Slams: scraped draws and player lists,
filled brackets, points and the picks in ``preds.txt``. They are frozen
regression fixtures, never training truth: their seasons are the validation
partition, and the picks they hold are old model output, not results.

``snapshot`` records every non-code file under those folders with its SHA-256
and size; ``verify`` compares a tree against a recorded snapshot. The test
suite pins the repository's tree to ``tests/fixtures/legacy_outputs.json`` so
an edit, deletion or addition fails loudly. ``EvaluationDataset`` refuses a
``legacy`` source id, so these files cannot become canonical training records.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
from typing import Any, Mapping

LEGACY_SEASONS = ("2023", "2024")
CODE_SUFFIXES = frozenset({".py"})
SNAPSHOT_VERSION = 1


@dataclass(frozen=True)
class LegacyOutput:
    relative_path: str
    sha256: str
    byte_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "relative_path": self.relative_path,
            "sha256": self.sha256,
            "byte_count": self.byte_count,
        }


def _files(root: Path) -> list[Path]:
    found: list[Path] = []
    for season in LEGACY_SEASONS:
        folder = root / season
        if folder.is_symlink():
            raise ValueError(f"legacy season folder is a symlink: {season}")
        if not folder.is_dir():
            continue
        for path in folder.rglob("*"):
            if path.is_symlink():
                raise ValueError(f"legacy output is a symlink: {path.relative_to(root)}")
            if path.is_file() and path.suffix not in CODE_SUFFIXES:
                found.append(path)
    return sorted(found, key=lambda path: path.relative_to(root).as_posix())


def snapshot(root: Path) -> tuple[LegacyOutput, ...]:
    """Every legacy output under ``root`` with its checksum, in path order."""
    outputs = []
    for path in _files(root):
        data = path.read_bytes()
        outputs.append(
            LegacyOutput(
                relative_path=path.relative_to(root).as_posix(),
                sha256=hashlib.sha256(data).hexdigest(),
                byte_count=len(data),
            )
        )
    return tuple(outputs)


def snapshot_document(root: Path) -> dict[str, Any]:
    return {
        "version": SNAPSHOT_VERSION,
        "role": "regression_fixture",
        "training_truth": False,
        "seasons": list(LEGACY_SEASONS),
        "outputs": [item.to_dict() for item in snapshot(root)],
    }


def verify(root: Path, recorded: Mapping[str, Any]) -> list[str]:
    """Problems between the tree under ``root`` and a recorded snapshot.

    An empty list means every recorded output is present and unchanged and no
    unrecorded output has appeared.
    """
    if recorded.get("version") != SNAPSHOT_VERSION:
        return ["unsupported_snapshot_version"]
    if recorded.get("training_truth") is not False:
        return ["snapshot_must_declare_not_training_truth"]
    expected = {
        str(item["relative_path"]): (str(item["sha256"]), int(item["byte_count"]))
        for item in recorded.get("outputs", [])
    }
    actual = {
        item.relative_path: (item.sha256, item.byte_count) for item in snapshot(root)
    }
    problems = [f"missing:{path}" for path in sorted(expected.keys() - actual.keys())]
    problems += [f"unrecorded:{path}" for path in sorted(actual.keys() - expected.keys())]
    problems += [
        f"changed:{path}"
        for path in sorted(expected.keys() & actual.keys())
        if expected[path] != actual[path]
    ]
    return problems
