"""Deterministic synthetic smoke evaluation (``python -m tennis_api.evaluation``).

Runs the ranking, overall-Elo and surface-Elo baselines through the
development folds on invented data twice, checks that both reports are identical and prints a short JSON summary.
It reads only the committed source policy and touches no real data, network
or holdout.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import sys

from tennis_api.evaluation.harness import EvaluationConfig
from tennis_api.evaluation.reports import evaluate_baselines
from tennis_api.evaluation.synthetic import synthetic_dataset
from tennis_api.source_policy import load_policy

POLICY = Path(__file__).resolve().parents[2] / "docs" / "data" / "historical_source_policy.json"
RUN_AT = datetime(2026, 11, 28, tzinfo=timezone.utc)


def main() -> int:
    policy = load_policy(POLICY)
    dataset = synthetic_dataset()
    config = EvaluationConfig(bootstrap_replicates=100)
    reports = [
        evaluate_baselines(
            dataset,
            policy=policy,
            as_of=RUN_AT.date(),
            code_version="smoke",
            run_at=RUN_AT,
            config=config,
        )
        for _ in range(2)
    ]
    if reports[0].digest != reports[1].digest:
        print("synthetic smoke evaluation is not deterministic", file=sys.stderr)
        return 1
    summary = {
        "report_digest": reports[0].digest,
        "dataset_digest": reports[0].lineage["dataset_digest"],
        "folds": {
            fold.fold.name: {
                item.provider: {
                    "predicted": item.predicted,
                    "coverage": round(item.coverage, 4),
                    "log_loss": item.overall.log_loss,
                    "brier": item.overall.brier,
                    "accuracy": item.overall.accuracy,
                    "model_versions": list(item.model_versions),
                }
                for item in fold.providers
            }
            for fold in reports[0].folds
        },
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
