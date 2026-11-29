"""Ranking baseline: logistic in the log-rank gap, fitted per training fold.

P(player1 wins) = sigmoid(slope * (ln rank2 - ln rank1)). There is no intercept,
so swapping players complements the probability exactly. The slope and the rank
used for a player without an as-of ranking are both fitted on the training
window only. A missing ranking is reported in coverage, never hidden; the
probability is uncalibrated beyond that one-parameter fit.
"""

from __future__ import annotations

from dataclasses import dataclass
import math

from tennis_api.evaluation.data import digest_json
from tennis_api.evaluation.harness import TrainingWindow
from tennis_api.models.canonical import (
    Coverage,
    MatchProbability,
    MatchStatus,
    PlayerId,
    PredictionContext,
    RankingSnapshot,
)

MODEL = "ranking_baseline/1"
_RIDGE = 1e-6
_DEFAULT_UNRANKED = 2000


def _sigmoid(value: float) -> float:
    if value >= 0:
        return 1 / (1 + math.exp(-value))
    exp = math.exp(value)
    return exp / (1 + exp)


@dataclass(frozen=True)
class RankingBaseline:
    slope: float
    unranked_rank: int
    fold: str
    training_rows: int

    @property
    def model_version(self) -> str:
        return (
            f"{MODEL}:{self.fold}:slope={self.slope:.6f}:unranked={self.unranked_rank}"
        )

    def _rank(
        self, rankings: tuple[RankingSnapshot, ...], player: PlayerId
    ) -> int | None:
        for ranking in rankings:
            if ranking.player_id == player:
                return ranking.rank
        return None

    def predict(self, context: PredictionContext) -> MatchProbability:
        rank1 = self._rank(context.rankings, context.player1_id)
        rank2 = self._rank(context.rankings, context.player2_id)
        # Orientation-independent, so a swapped context reports the same coverage.
        complete = rank1 is not None and rank2 is not None
        observed = ("rankings",) if complete else ()
        missing = () if complete else ("rankings",)
        gap = math.log(rank2 or self.unranked_rank) - math.log(rank1 or self.unranked_rank)
        warnings: tuple[str, ...] = ("uncalibrated_ranking_baseline",)
        if not self.training_rows:
            warnings += ("no_training_rows_coin_flip",)
        return MatchProbability(
            player1_id=context.player1_id,
            player2_id=context.player2_id,
            player1_win_probability=_sigmoid(self.slope * gap),
            model_version=self.model_version,
            calibration_version=None,
            cutoff=context.cutoff,
            context_digest=context.digest,
            coverage=Coverage(observed=observed, missing=missing),
            warnings=warnings,
            includes_availability_risk=False,
        )


@dataclass(frozen=True)
class RankingBaselineFactory:
    name: str = "ranking_baseline"
    iterations: int = 50

    @property
    def config_digest(self) -> str:
        return digest_json({"model": MODEL, "iterations": self.iterations})

    def fit(self, window: TrainingWindow) -> RankingBaseline:
        observed = [
            ranking.rank for ranking in window.rankings if ranking.rank is not None
        ]
        unranked = max(observed) + 1 if observed else _DEFAULT_UNRANKED
        rows: list[tuple[float, int]] = []
        for match in window.matches:
            if match.status is not MatchStatus.COMPLETED or match.winner_id is None:
                continue
            ranks = []
            for player in (match.player1_id, match.player2_id):
                ranking = window.ranking_as_of(match, player)
                ranks.append(
                    ranking.rank if ranking is not None and ranking.rank else unranked
                )
            rows.append(
                (math.log(ranks[1]) - math.log(ranks[0]), int(match.winner_id == match.player1_id))
            )
        slope = 0.0
        for _ in range(self.iterations):
            gradient = _RIDGE * slope
            curvature = _RIDGE
            for gap, outcome in rows:
                probability = _sigmoid(slope * gap)
                gradient += (probability - outcome) * gap
                curvature += probability * (1 - probability) * gap * gap
            step = gradient / curvature
            slope -= step
            if abs(step) < 1e-12:
                break
        return RankingBaseline(
            slope=slope, unranked_rank=unranked, fold=window.fold.name, training_rows=len(rows)
        )
