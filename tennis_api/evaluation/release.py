"""Check one recorded holdout run and build the released model from it (#96, #107).

Nothing here evaluates, selects or tunes a model, and nothing is written.
``web_interface.release`` is the command that uses it.

**Evidence.** ``verify_holdout`` accepts a holdout report only if the private
ledger holds exactly one claim for the holdout, clean and made under the
registration, and exactly one run whose ``report_digest`` is the report's.
``predictions.json`` must score to the report's own coverage, log loss and
Brier score; which match each probability belongs to is settled by ``refit``,
which replays the model and its baseline. ``verify_development`` reads the
development run's release decisions, bound to the same dataset and to the same
configurations of the candidate and of its stronger baseline.

**What may be released** (``release_refusal``). Selection happened on
development data; the holdout only confirms it. Every model must have passed
its registered thresholds on the holdout. An ML candidate must also have a
development decision that released it, and a lower holdout log loss than the
stronger baseline of that decision, on the matches both predicted. An Elo
baseline must be the stronger baseline of a development decision. The ranking
baseline cannot be stored.

**The model.** ``refit`` fits the registered factory on the holdout fold's own
training window (never on the holdout), replays the fold as the harness did and
refuses unless every number and every match's prediction equals the recorded
one. An ML candidate's stronger baseline is replayed too. It is a check
of the recorded run, not another evaluation: no claim is needed, no metric is
returned, and a difference is refused without saying what it is. The fitted
model then receives the remaining known results through ``observe``, exactly as
the harness delivers them: ratings and form move on, but no fitted parameter
changes.

**The file.** ``build_document`` stores what a prediction needs: the
``save_artifact`` document (or the Elo parameters of a baseline), the feature
and Elo settings, and every result the model has seen, from which
``load_document`` rebuilds the ratings and features. It therefore contains real
match records whenever the dataset does, and must stay private.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields
from datetime import datetime, time, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import tempfile
from typing import Any

from tennis_api.evaluation.candidates import (
    ArtifactError,
    CandidateProvider,
    elo_record,
    load_artifact_document,
    save_artifact,
)
from tennis_api.evaluation.data import DECIDED, PreparedData, digest_json, prepare
from tennis_api.evaluation.elo import EloConfig, EloFactory, EloParameters, EloProvider, EloState
from tennis_api.evaluation.features import (
    AsOfFeatures,
    FeatureConfig,
    FeaturePreprocessor,
    FeatureStore,
)
from tennis_api.evaluation.harness import (
    PredictionUnavailable,
    _build_steps,
    _run_provider,
    holdout_fold,
)
from tennis_api.evaluation.holdout_run import HoldoutStage, _require_match, recorded_registration
from tennis_api.evaluation.metrics import brier_score, log_loss
from tennis_api.evaluation.registry import EvaluationLedger, Registration
from tennis_api.evaluation.reports import BASELINE_NAMES
from tennis_api.model_registry import HOLDOUT_RUN, ChronologicalEvidence, ModelCandidate
from tennis_api.models.canonical import (
    Match,
    MatchProbability,
    PlayerMatchStats,
    PredictionContext,
)

RELEASED_SCHEMA = "released_model/1"
ELO_BASELINES = ("elo", "surface_elo")
Released = CandidateProvider | EloProvider


class ReleaseRefused(ValueError):
    """The evidence, the model or the stored file does not allow this step."""


def _load_json(path: Path) -> tuple[Any, str]:
    """The parsed file and the SHA-256 of its bytes."""
    try:
        data = path.read_bytes()
        return json.loads(data), hashlib.sha256(data).hexdigest()
    except (OSError, ValueError) as error:
        raise ReleaseRefused(f"cannot read {path} ({type(error).__name__})") from None


# --- the recorded evidence --------------------------------------------------------


@dataclass(frozen=True)
class HoldoutEvidence:
    """The one recorded holdout run, checked against the ledger."""

    registration: Registration
    report_digest: str
    ledger_tip_after_claim: str
    fold: str
    providers: Mapping[str, Mapping[str, Any]]
    """Each provider's entry of the report's holdout fold."""
    predictions: Mapping[str, Mapping[str, tuple[float, int]]]
    """Per provider: match ID to (probability, outcome)."""
    passed: frozenset[str]
    """Providers that passed their registered thresholds."""


def verify_holdout(
    stage: HoldoutStage, ledger: EvaluationLedger, folder: Path
) -> HoldoutEvidence:
    """The report in ``folder``, if it is the ledger's one clean holdout run."""
    recorded = recorded_registration(ledger, stage.file.registration_id)
    if recorded is None:
        raise ReleaseRefused(f"registration {stage.file.registration_id} is not in the ledger")
    _require_match(stage, recorded)
    if dict(recorded.candidate_configs) != dict(stage.file.candidate_configs):
        raise ReleaseRefused("the registration does not bind every candidate's configuration")
    claims = ledger.holdout_claims(recorded.holdout_key)
    if len(claims) != 1 or claims[0]["contaminated"]:
        raise ReleaseRefused(
            f"the holdout needs exactly one clean claim; the ledger has {len(claims)}, "
            f"{sum(bool(claim['contaminated']) for claim in claims)} contaminated"
        )
    (claim,) = claims
    if claim["registration_digest"] != recorded.digest:
        raise ReleaseRefused("the holdout was claimed under another registration")
    runs = [
        entry
        for entry in ledger.entries()
        if entry["kind"] == "holdout_run"
        and entry["lineage"].get("registration_digest") == recorded.digest
    ]
    if len(runs) != 1 or runs[0]["details"]["contaminated"]:
        raise ReleaseRefused(
            f"the ledger needs exactly one clean holdout run for this registration; "
            f"it has {len(runs)}"
        )
    report, _ = _load_json(folder / "holdout.json")
    digest = digest_json(report)
    if digest != runs[0]["details"]["report_digest"]:
        raise ReleaseRefused(
            f"{folder / 'holdout.json'} is not the run recorded in the ledger "
            f"({runs[0]['details']['report_digest']})"
        )
    # Bound by the digest from here on: the ledger vouches for the content.
    if (
        report["kind"] != "holdout"
        or report["holdout_contaminated"]
        or report["ledger_tip_after_claim"] != claim["entry_hash"]
        or len(report["folds"]) != 1
    ):
        raise ReleaseRefused("the recorded report is not a clean run of this claim")
    (fold,) = report["folds"]
    name = fold["fold"]["name"]
    providers = {item["provider"]: item for item in fold["providers"]}
    if set(providers) != set(recorded.candidates):
        raise ReleaseRefused("the recorded report does not cover every registered candidate")
    return HoldoutEvidence(
        registration=recorded,
        report_digest=digest,
        ledger_tip_after_claim=claim["entry_hash"],
        fold=name,
        providers=providers,
        predictions=_predictions(folder, name, providers),
        passed=frozenset(
            item["provider"] for item in report["thresholds"] if item["passed"] is True
        ),
    )


def _predictions(
    folder: Path, fold: str, providers: Mapping[str, Mapping[str, Any]]
) -> dict[str, dict[str, tuple[float, int]]]:
    """The checkpoint's predictions, which the ledger does not bind itself: each
    provider's must score to the bound report's own numbers, and all must agree
    on every outcome. A swap of match IDs passes here and is caught by ``refit``."""
    path = folder / "predictions.json"
    payload, _ = _load_json(path)
    result: dict[str, dict[str, tuple[float, int]]] = {}
    known: dict[str, int] = {}
    try:
        for name, item in providers.items():
            rows = {str(match): (float(p), int(y)) for match, p, y in payload[fold][name]}
            overall = item["overall"]
            same = len(rows) == len(payload[fold][name]) == item["predicted"]
            if same and rows:
                probabilities = [p for p, _ in rows.values()]
                outcomes = [y for _, y in rows.values()]
                same = math.isclose(
                    log_loss(probabilities, outcomes), overall["log_loss"], abs_tol=1e-12
                ) and math.isclose(
                    brier_score(probabilities, outcomes), overall["brier"], abs_tol=1e-12
                )
            if not same:
                raise ReleaseRefused(f"{path} does not match the recorded report for {name}")
            if any(known.setdefault(match, y) != y for match, (_, y) in rows.items()):
                raise ReleaseRefused(f"{path} gives one match two outcomes")
            result[name] = rows
    except (KeyError, TypeError, ValueError, OverflowError) as error:
        if isinstance(error, ReleaseRefused):
            raise
        raise ReleaseRefused(f"{path} is malformed") from None
    return result


def verify_development(stage: HoldoutStage, folder: Path) -> dict[str, dict[str, Any]]:
    """Each ML candidate's development release decision, from the private
    development run on the same dataset with the same configurations."""
    run, _ = _load_json(folder / "run.json")
    report, report_sha = _load_json(folder / "development.json")
    comparison, comparison_sha = _load_json(folder / "comparison.json")
    try:
        files = run["files"]
        if (
            files["development.json"] != report_sha
            or files["comparison.json"] != comparison_sha
            or run["report_digest"] != digest_json(report)
        ):
            raise ReleaseRefused(f"the reports in {folder} are not the ones its run.json lists")
        lineage = report["lineage"]
        if report["kind"] != "development" or lineage["dataset_digest"] != stage.dataset.digest:
            raise ReleaseRefused(f"{folder} is not a development run on this dataset")
        configs = lineage["candidate_configs"]
        registered = stage.file.candidate_configs
        decisions = {}
        for name, decision in comparison["release_decisions"].items():
            released, baseline = decision["released"], decision["stronger_baseline"]
            # Without shared matches there is no stronger baseline, and no release.
            if type(released) is not bool or not (
                isinstance(baseline, str) or (baseline is None and not released)
            ):
                raise ReleaseRefused(f"the release decisions in {folder} are malformed")
            # A decision about another configuration, of the candidate or of the
            # baseline it was compared with, says nothing about the registered one.
            # (``release_refusal`` names a baseline that was not registered.)
            if configs.get(name) == registered.get(name) and (
                baseline is None
                or baseline not in registered
                or configs.get(baseline) == registered[baseline]
            ):
                decisions[str(name)] = dict(decision)
        return decisions
    except (KeyError, TypeError, AttributeError):
        raise ReleaseRefused(f"the development reports in {folder} are malformed") from None


def _shared_losses(evidence: HoldoutEvidence, name: str, baseline: str) -> tuple[float, float] | None:
    own, theirs = evidence.predictions[name], evidence.predictions[baseline]
    shared = sorted(set(own) & set(theirs))
    if not shared:
        return None
    outcomes = [own[match][1] for match in shared]
    return (
        log_loss([own[match][0] for match in shared], outcomes),
        log_loss([theirs[match][0] for match in shared], outcomes),
    )


def release_refusal(
    name: str, evidence: HoldoutEvidence, decisions: Mapping[str, Mapping[str, Any]]
) -> str | None:
    """Why ``name`` may not be released, or ``None`` when it may."""
    if name not in evidence.providers:
        return "not_a_registered_candidate"
    if name not in evidence.passed:
        return "failed_registered_thresholds"
    if name in BASELINE_NAMES:
        if name not in ELO_BASELINES:
            return "baseline_cannot_be_stored"
        stronger = {decision["stronger_baseline"] for decision in decisions.values()}
        return None if name in stronger else "not_the_stronger_development_baseline"
    if name not in decisions:
        return "no_development_decision"
    if not decisions[name]["released"]:
        return "not_released_on_development"
    baseline = decisions[name]["stronger_baseline"]
    if baseline not in evidence.providers:
        return "stronger_baseline_not_in_holdout"
    losses = _shared_losses(evidence, name, baseline)
    if losses is None or not losses[0] < losses[1]:
        return "stronger_baseline_not_beaten_on_holdout"
    return None


# --- the model ----------------------------------------------------------------------


@dataclass(frozen=True)
class ReleasedModel:
    """The refitted, reproduced model and what the registry records of it."""

    name: str
    provider: Released
    state_as_of: datetime
    trained_through: datetime
    evidence: ChronologicalEvidence
    probes: tuple[PredictionContext, ...]
    """Contexts the stored file must answer exactly as ``provider`` does."""

    def candidate(self, artifact_sha256: str, dataset_digest: str, code_version: str) -> ModelCandidate:
        return ModelCandidate(
            model_version=self.provider.model_version,
            artifact_sha256=artifact_sha256,
            trained_through=self.trained_through,
            training_data_digest=dataset_digest,
            # ``prepare_stage`` passed the source policy's gates for this dataset.
            training_inputs_verified=True,
            code_version=code_version,
        )


def refit(
    stage: HoldoutStage,
    name: str,
    evidence: HoldoutEvidence,
    decisions: Mapping[str, Mapping[str, Any]],
    now: datetime,
) -> ReleasedModel:
    """``name`` fitted as the holdout run fitted it, checked against that run,
    then given every later result known at ``now``."""
    refusal = release_refusal(name, evidence, decisions)
    if refusal is not None:
        raise ReleaseRefused(f"{name} may not be released: {refusal}")
    data = prepare(stage.dataset, stage.splits)
    config = stage.file.config
    cutoff, window, steps, _ = _build_steps(data, holdout_fold(stage.splits), config)
    if cutoff is None or window is None:
        raise ReleaseRefused("the dataset has no holdout event")
    factories = {item.name: item for item in stage.factories}
    provider = factories[name].fit(window)
    replayed = {name: provider}
    if name not in BASELINE_NAMES:
        # Its recorded predictions decided that the candidate beat it.
        stronger = decisions[name]["stronger_baseline"]
        replayed[stronger] = factories[stronger].fit(window)
    for item, fitted in replayed.items():
        result = _run_provider(
            factories[item], window, steps, config, stage.file.thresholds, fitted
        )
        if (
            json.loads(json.dumps(result.to_dict())) != evidence.providers[item]
            or {match: (p, y) for match, p, y in result.predictions} != evidence.predictions[item]
        ):
            raise ReleaseRefused(
                f"refitting {item} does not reproduce the recorded holdout run; use the code, "
                "packages and machine the holdout ran on"
            )
    if not isinstance(provider, (CandidateProvider, EloProvider)):
        raise ReleaseRefused(f"{name} cannot be stored")
    if isinstance(provider, CandidateProvider) and not provider.trained:
        raise ReleaseRefused(f"{name} declines every prediction ({provider.refusal})")
    as_of = _observe_known(provider, data, steps[-1].cutoff, now)
    predicted = evidence.providers[name]["overall"]
    if name in BASELINE_NAMES:
        baseline, baseline_loss = name, predicted["log_loss"]
    else:
        baseline = decisions[name]["stronger_baseline"]
        losses = _shared_losses(evidence, name, baseline)
        assert losses is not None  # release_refusal
        baseline_loss = losses[1]
    return ReleasedModel(
        name=name,
        provider=provider,
        state_as_of=as_of,
        # Fitted only on records known strictly before the first holdout event.
        trained_through=cutoff - timedelta(microseconds=1),
        evidence=ChronologicalEvidence(
            evaluation_digest=evidence.report_digest,
            registration_digest=evidence.registration.digest,
            kind=HOLDOUT_RUN,
            test_start=cutoff,
            test_end=max(
                datetime.combine(
                    step.event.end_date + timedelta(days=1), time.min, tzinfo=timezone.utc
                )
                for step in steps
            ),
            matches=evidence.providers[name]["predicted"],
            log_loss=predicted["log_loss"],
            brier=predicted["brier"],
            baseline=baseline,
            baseline_log_loss=baseline_loss,
            thresholds_passed=name in evidence.passed,
            holdout_contaminated=False,
        ),
        probes=tuple(
            _at(target.context, as_of)
            for step in steps
            for target in step.targets
            if target.context is not None
        ),
    )


def _at(context: PredictionContext, cutoff: datetime) -> PredictionContext:
    """The same players and event asked at ``cutoff``, as a new match."""
    return PredictionContext(
        event=context.event,
        player1_id=context.player1_id,
        player2_id=context.player2_id,
        round_number=context.round_number,
        cutoff=cutoff,
        rankings=context.rankings,
    )


def _observe_known(
    provider: Released, data: PreparedData, last: datetime, now: datetime
) -> datetime:
    """Deliver the results released after the last holdout event started, and
    every statistics record known of a stored result, by the harness's own rule;
    returns the state's time, the earliest at which all of them are known."""
    later = [
        item for item in data.matches if item.match.status in DECIDED and last < item.release <= now
    ]
    matches = [item.match for item in later]
    statistics: list[PlayerMatchStats] = []
    if isinstance(provider, CandidateProvider):
        statistics = [
            stats
            for match in (*provider.features.store.matches, *matches)
            for stats in data.statistics.get(match.match_id, ())
            if stats.provenance.available_at < now
        ]
    # A record is known strictly after its publication, as in ``prepare``.
    instant = timedelta(microseconds=1)
    as_of = max(
        [
            last,
            *(item.release for item in later),
            *(stats.provenance.available_at + instant for stats in statistics),
        ]
    )
    provider.observe(matches, as_of)
    if isinstance(provider, CandidateProvider):
        provider.observe_statistics(statistics, as_of)
    return as_of


# --- the stored file ----------------------------------------------------------------


def build_document(model: ReleasedModel, code_version: str) -> dict[str, Any]:
    """The released file's content (see the module docstring)."""
    provider = model.provider
    document: dict[str, Any] = {
        "schema": RELEASED_SCHEMA,
        "provider": model.name,
        "model_version": provider.model_version,
        "fold": provider.features.fold
        if isinstance(provider, CandidateProvider)
        else provider.fold,
        "state_as_of": model.state_as_of.isoformat(),
    }
    if isinstance(provider, CandidateProvider):
        store = provider.features.store
        with tempfile.TemporaryDirectory(prefix="release-") as folder:
            path = Path(folder) / "model.json"
            save_artifact(provider, path, code_version=code_version)
            artifact = json.loads(path.read_text(encoding="utf-8"))
        matches: Sequence[Match] = store.matches
        statistics: Sequence[PlayerMatchStats] = store.statistics
        document |= {
            "kind": "candidate",
            "artifact": artifact,
            "features": provider.features.config.to_dict(),
        }
    else:
        matches, statistics = provider.state.accepted, ()
        document |= {
            "kind": "elo",
            "artifact": {
                "parameters": elo_record(provider.parameters),
                "config": provider.state.config.to_dict(),
                "surface_aware": provider.state.surface_aware,
                "training_rows": provider.training_rows,
                "code_version": code_version,
            },
        }
    document["matches"] = [
        match.to_dict() for match in sorted(matches, key=lambda item: item.match_id)
    ]
    document["statistics"] = [
        item.to_dict()
        for item in sorted(statistics, key=lambda item: (item.match_id, item.player_id))
    ]
    return document


def encode_document(document: Mapping[str, Any]) -> bytes:
    return json.dumps(document, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def _elo_config(stored: Mapping[str, Any]) -> EloConfig:
    values: dict[str, Any] = {
        key: tuple(_infinite(item) for item in value) if isinstance(value, list) else _infinite(value)
        for key, value in stored.items()
    }
    config = EloConfig(**values)
    if config.to_dict() != stored:
        raise ValueError("malformed Elo configuration")
    return config


def _infinite(value: Any) -> Any:
    return math.inf if value == "inf" else value


def _feature_config(stored: Mapping[str, Any]) -> FeatureConfig:
    values = {
        item.name: stored[item.name] for item in fields(FeatureConfig) if item.name != "elo"
    }
    config = FeatureConfig(elo=_elo_config(stored["elo"]), **values)
    if config.to_dict() != stored:
        raise ValueError("malformed feature configuration")
    return config


def _elo_parameters(stored: Mapping[str, Any]) -> EloParameters:
    values: dict[str, Any] = {
        key: float.fromhex(value) if isinstance(value, str) and key != "format_decision" else value
        for key, value in stored.items()
    }
    parameters = EloParameters(**values)
    half_life = parameters.half_life_days
    # Only the shrinkage may be infinite (no decay is ``None``), nothing may be NaN.
    if (
        any(
            not math.isfinite(value) and (math.isnan(value) or key != "shrinkage")
            for key, value in values.items()
            if isinstance(value, float)
        )
        or (half_life is not None and half_life <= 0)
        or elo_record(parameters) != stored
    ):
        raise ValueError("malformed Elo parameters")
    return parameters


@dataclass(frozen=True)
class StoredModel:
    """A released model loaded from its file, for the local app.

    A player whose ID namespace never occurs in the stored results is refused:
    every such player would silently get a newcomer's rating.
    """

    provider: Released
    namespaces: frozenset[str]

    def predict(self, context: PredictionContext) -> MatchProbability:
        for player in (context.player1_id, context.player2_id):
            if player.partition(":")[0] not in self.namespaces:
                raise PredictionUnavailable("unknown_player_namespace")
        return self.provider.predict(context)


def load_document(data: bytes) -> StoredModel:
    """Rebuild the model from verified bytes; ``ReleaseRefused`` or an
    ``ArtifactError`` when they do not hold one this code can run."""
    try:
        document = json.loads(data)
        if not isinstance(document, dict) or document.get("schema") != RELEASED_SCHEMA:
            raise ReleaseRefused("not a released model file")
        artifact, as_of = document["artifact"], datetime.fromisoformat(document["state_as_of"])
        matches = [Match.from_dict(item) for item in document["matches"]]
        statistics = [PlayerMatchStats.from_dict(item) for item in document["statistics"]]
        published = [item.provenance.available_at for item in matches]
        published += [item.provenance.available_at for item in statistics]
        if any(not available < as_of for available in published):
            raise ReleaseRefused("a stored record was published after the state's time")
        provider: Released
        if document["kind"] == "candidate":
            payload = artifact["payload"]
            store = FeatureStore(
                _feature_config(document["features"]), _elo_parameters(payload["elo_parameters"])
            )
            store.add_matches(matches)
            store.add_statistics(statistics)
            provider = load_artifact_document(
                artifact,
                AsOfFeatures(
                    config=store.config,
                    fold=document["fold"],
                    store=store,
                    preprocessor=FeaturePreprocessor.from_dict(payload["preprocessor"]),
                    training_rows=(),
                    as_of=as_of,
                ),
                path="the released model",
            )
        elif document["kind"] == "elo":
            parameters = _elo_parameters(artifact["parameters"])
            state = EloState(
                _elo_config(artifact["config"]),
                parameters.k,
                parameters.half_life_days,
                artifact["surface_aware"],
            )
            state.apply(matches)
            provider = EloProvider(
                state,
                parameters,
                model=EloFactory(surface_aware=artifact["surface_aware"]).model,
                fold=document["fold"],
                as_of=as_of,
                training_rows=artifact["training_rows"],
            )
        else:
            raise ReleaseRefused("unknown released model kind")
        if provider.model_version != document["model_version"]:
            raise ReleaseRefused("the stored model is not the version the file names")
    except (ReleaseRefused, ArtifactError):
        raise
    except (KeyError, TypeError, AttributeError, ValueError, ArithmeticError) as error:
        raise ReleaseRefused(f"malformed released model ({type(error).__name__})") from None
    return StoredModel(
        provider,
        frozenset(
            player.partition(":")[0]
            for match in matches
            for player in (match.player1_id, match.player2_id)
        ),
    )


def _answer(model: Released | StoredModel, context: PredictionContext) -> MatchProbability | str:
    """The probability, or the reason the model declines to give one."""
    try:
        return model.predict(context)
    except PredictionUnavailable as error:
        return error.reason


def require_same_predictions(model: ReleasedModel, data: bytes) -> None:
    """The stored bytes must answer every probe exactly as the fitted model does,
    declined ones included, and at least one with a probability."""
    stored = load_document(data)
    answers = [_answer(model.provider, context) for context in model.probes]
    if [_answer(stored, context) for context in model.probes] != answers:
        raise ReleaseRefused("the stored model does not predict what the fitted one does")
    if all(isinstance(answer, str) for answer in answers):
        raise ReleaseRefused("the released model declines every prediction it was checked with")
