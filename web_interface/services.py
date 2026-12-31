"""Typed local services behind the web app: direct calls, bounded jobs, safe errors.

``LocalServices`` validates untrusted request data into typed job records and
runs the heavy work (match simulation, legacy team optimization, workbook
preview, prediction, tournament scenarios and pool recommendations) through a
``JobRunner``. Requests name catalog entries (tournament IDs, configured pool
events, manifest artifacts); they never supply filesystem paths, rule-register
paths or provider code. Every refusal is a ``ServiceError`` reason code.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tennis_api.models.canonical import (
    Draw, Event, MatchProbability, PlayerId, PredictionContext, Provenance, RankingSnapshot,
)
from tennis_api.model_registry import ModelRegistry
from tennis_api.models.identity import IdentityRegistry
from tennis_api.models.information import InformationCollection
from tennis_pool.history import (
    RecommendationHistory, RecommendationSnapshot, RefreshTrigger, authorize_refresh,
    explain_change,
)
from tennis_pool.ledger import EntryState, Pair
from tennis_pool.workbooks import WorkbookImportError, WorkbookLimits, WorkbookPreview, preview_workbook
from web_interface.artifacts import RELEASED_KIND, ArtifactRef, ArtifactStore, load_provider
from web_interface.config import LocalAppConfig
from web_interface.dashboard import SeasonInputs, SeasonJob, load_season, mode
from web_interface.errors import ServiceError, safe_code
from web_interface.files import read_bounded
from web_interface.history import HistoryJob, HistoryStore, MonitoringInputs, load_monitoring
from web_interface.jobs import JobRunner
from web_interface.legacy_data import Gender, LegacyCatalog, PlayerRecord, gender
from web_interface.news import load_news
from web_interface.match_simulator import SURFACE_ADJUSTMENTS, simulate_matches
from web_interface.team_optimizer import optimize_team

TARGETS = frozenset({
    "web_interface.services:match_simulation_job",
    "web_interface.services:team_optimization_job",
    "web_interface.services:workbook_preview_job",
    "web_interface.services:prediction_job",
    "web_interface.pool_jobs:scenario_job",
    "web_interface.pool_jobs:recommendation_job",
    "web_interface.dashboard:season_job",
    "web_interface.dashboard_jobs:decision_job",
    "web_interface.history:history_job",
})
POOL_INPUT_BYTES = 8 * 1024 * 1024
WORKBOOK_FORMATS = ("GS128", "M7", "M6")
POOL_KINDS = ("gs", "m7", "m6")
EVENT_OBJECTIVES = ("expected_points", "robust", "p_top3", "expected_payout")
SEASON_OBJECTIVES = ("expected_season_points", "expected_season_payout", "p_season_top3")
TRIGGERS = tuple(t.value for t in RefreshTrigger)
MAX_WITHDRAWALS = 128
MAX_RANKINGS = 256
_POOL_EVENT = re.compile(r"[a-z0-9_]{1,64}")
# Pool event ID -> scoring kind (Slams GS128, six-round Masters M6, other Masters M7).
POOL_EVENT_KINDS = {
    **dict.fromkeys(("australian_open", "roland_garros", "wimbledon", "us_open"), "gs"),
    **dict.fromkeys(("monte_carlo", "paris"), "m6"),
    **dict.fromkeys(("indian_wells", "miami", "madrid", "rome", "canada", "cincinnati",
                     "shanghai"), "m7"),
}


# --- request parsing -----------------------------------------------------------


def _object(data: object, allowed: set[str]) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ServiceError("invalid_json", 400)
    if set(data) - allowed:
        raise ServiceError("unknown_field", 400)
    return data


def _int(data: Mapping[str, Any], key: str, default: int | None, low: int, high: int) -> int:
    value = data.get(key, default)
    if type(value) is not int or not low <= value <= high:
        raise ServiceError(f"invalid_{key}", 422)
    return value


def _choice(data: Mapping[str, Any], key: str, default: str | None, options: tuple[str, ...]) -> str:
    value = data.get(key, default)
    if value not in options:
        raise ServiceError(f"invalid_{key}", 422)
    return str(value)


def _bool(data: Mapping[str, Any], key: str) -> bool:
    value = data.get(key, False)
    if type(value) is not bool:
        raise ServiceError(f"invalid_{key}", 422)
    return value


def _contract(cls: Any, value: object, code: str) -> Any:
    if not isinstance(value, dict):
        raise ServiceError(code, 422)
    try:
        return cls.from_dict(value)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ServiceError(code, 422) from None


def _cutoff(value: object) -> datetime:
    try:
        cutoff = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        cutoff = None
    if cutoff is None or cutoff.tzinfo is None:
        raise ServiceError("invalid_cutoff", 422)
    return cutoff


# --- job records ---------------------------------------------------------------


@dataclass(frozen=True)
class MatchSimulationJob:
    player1: PlayerRecord
    player2: PlayerRecord
    sets_to_win: int
    simulations: int
    surface: str
    seed: int


@dataclass(frozen=True)
class TeamOptimizationJob:
    players: tuple[PlayerRecord, ...]
    points: tuple[tuple[str, float], ...] | None
    budget: int
    team_size: int
    seed: int


@dataclass(frozen=True)
class WorkbookPreviewJob:
    """A workbook staged by the parent; the parent removes it after the job ends."""

    path: str = field(repr=False)
    sha256: str
    event: Event
    format: str
    registry: IdentityRegistry = field(repr=False)
    received_at: datetime
    limits: WorkbookLimits = field(default_factory=WorkbookLimits)


@dataclass(frozen=True)
class PredictionJob:
    artifact: ArtifactRef
    context: PredictionContext


@dataclass(frozen=True)
class ScenarioJob:
    artifact: ArtifactRef
    draw: Draw
    kind: str
    cutoff: datetime
    simulations: int
    seed: int
    allow_provisional: bool
    withdrawal_probabilities: tuple[tuple[PlayerId, float], ...]
    max_withdrawal_patterns: int
    rankings: tuple[RankingSnapshot, ...] = ()


@dataclass(frozen=True)
class RecommendationJob:
    scenarios: ScenarioJob
    event_id: str
    entry: EntryState | None


@dataclass(frozen=True)
class DecisionJob:
    """One dashboard decision; ``now`` is the server clock at the request."""

    scenarios: ScenarioJob
    event_id: str
    season: SeasonInputs = field(repr=False)
    now: datetime
    objective: str
    season_objective: str
    compare: tuple[Pair, ...] | None = field(default=None, repr=False)
    trigger: RefreshTrigger = RefreshTrigger.USER_REQUEST
    scheduled_for: datetime | None = None
    news: InformationCollection | None = field(default=None, repr=False)


# --- job functions (run inside a bounded worker) ---------------------------------


def match_simulation_job(job: MatchSimulationJob) -> dict[str, object]:
    return simulate_matches(
        (job.player1.name, job.player1.p_factor, job.player1.n_factor),
        (job.player2.name, job.player2.p_factor, job.player2.n_factor),
        sets_to_win=job.sets_to_win, simulations=job.simulations, surface=job.surface,
        seed=job.seed)


def team_optimization_job(job: TeamOptimizationJob) -> dict[str, object]:
    return optimize_team(job.players, dict(job.points) if job.points else None,
                         budget=job.budget, team_size=job.team_size, seed=job.seed)


@contextmanager
def staged_upload(data: bytes, suffix: str) -> Iterator[Path]:
    """Write upload bytes to a fresh owner-only file and always remove it afterwards.

    The caller's process owns the folder, so a worker killed at its deadline
    cannot leave the private workbook behind.
    """
    with tempfile.TemporaryDirectory(prefix="tennis-upload-") as directory:
        path = Path(directory) / ("upload" + suffix)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        yield path


def preview_staged(job: WorkbookPreviewJob) -> WorkbookPreview:
    """Full preview (private season records included) of a staged workbook."""
    provenance = Provenance(
        source="local_upload", source_version="sha256:" + job.sha256, source_record_id=None,
        observed_at=None, available_at=job.received_at, ingested_at=job.received_at)
    try:
        return preview_workbook(
            Path(job.path), event=job.event, year=job.event.start_date.year, format=job.format,
            registry=job.registry, provenance=provenance, limits=job.limits)
    except WorkbookImportError as error:
        raise ServiceError(safe_code(str(error), "invalid_workbook_or_metadata"), 422) from None


def preview_upload(data: bytes, *, suffix: str, event: Event, format: str,
                   registry: IdentityRegistry, received_at: datetime,
                   limits: WorkbookLimits = WorkbookLimits()) -> WorkbookPreview:
    """In-process preview of upload bytes for Python callers (no job bounds)."""
    if len(data) > limits.file_bytes:
        raise ServiceError("file_byte_limit", 413)
    with staged_upload(data, suffix) as path:
        return preview_staged(WorkbookPreviewJob(
            path=str(path), sha256=hashlib.sha256(data).hexdigest(), event=event,
            format=format, registry=registry, received_at=received_at, limits=limits))


def summarize_preview(preview: WorkbookPreview, upload_sha256: str) -> dict[str, object]:
    """What the browser may see: no participant labels, picks, banks or standings."""
    season = preview.season
    return {
        "upload_sha256": upload_sha256,
        "draw": preview.draw.to_dict(),
        "rankings": sum(r.rank is not None for r in preview.rankings),
        "sheets": [{"sheet": s.sheet, "records": s.records, "missing_values": s.missing_values,
                    "substitutions": s.substitutions} for s in preview.summaries],
        "missing_sheets": list(preview.missing_sheets),
        "unsupported_sheets": list(preview.unsupported_sheets),
        "warnings": list(preview.warnings),
        "registry_revision": preview.registry_revision,
        "registry_digest": preview.registry_digest,
        "private_season_records": {
            "picks": len(season.picks), "standings": len(season.standings),
            "banks": len(season.banks), "usage": len(season.usage),
            "substitutions": len(season.substitutions),
        },
    }


def require_promoted(ref: ArtifactRef, registry: ModelRegistry) -> None:
    """A released model is served only while it is the registry's active version."""
    active = registry.active_candidate()
    if active is None or active.artifact_sha256 != ref.sha256:
        raise ServiceError("artifact_not_promoted", 409)


def workbook_preview_job(job: WorkbookPreviewJob) -> dict[str, object]:
    return summarize_preview(preview_staged(job), job.sha256)


def prediction_job(job: PredictionJob) -> dict[str, object]:
    provider = load_provider(job.artifact)
    try:
        result = provider.predict(job.context)
    except ServiceError:
        raise
    except (ValueError, TypeError, KeyError):
        raise ServiceError("prediction_refused", 422) from None
    if not isinstance(result, MatchProbability):
        raise ServiceError("invalid_provider_response", 502)
    try:
        result.require_context(job.context)
    except ValueError:
        raise ServiceError("provider_context_mismatch", 502) from None
    return {"prediction": result.to_dict(), "artifact": job.artifact.name,
            "artifact_sha256": job.artifact.sha256}


# --- configured pool inputs -------------------------------------------------------


@dataclass(frozen=True)
class PoolInputs:
    """Operator-reviewed records: the identity registry and canonical pool events."""

    registry: IdentityRegistry = field(repr=False)
    events: Mapping[str, Event] = field(repr=False)


def _trusted_json(root: Path, name: str) -> object:
    data = read_bounded(root, [name], POOL_INPUT_BYTES, trusted=True,
                        missing="pool_input_missing", too_large="pool_input_too_large")
    try:
        return json.loads(data)
    except ValueError:
        raise ServiceError("invalid_pool_input", 503) from None


def load_pool_inputs(root: Path) -> PoolInputs:
    """Read ``registry.json`` and ``events.json`` from the trusted pool directory."""
    registry = _trusted_json(root, "registry.json")
    events = _trusted_json(root, "events.json")
    if (not isinstance(events, dict) or set(events) != {"schema_version", "events"}
            or events["schema_version"] != 1 or not isinstance(events["events"], dict)):
        raise ServiceError("invalid_pool_input", 503)
    try:
        parsed = {key: Event.from_dict(value) for key, value in events["events"].items()
                  if _POOL_EVENT.fullmatch(key) and isinstance(value, dict)}
        if len(parsed) != len(events["events"]) or not isinstance(registry, dict):
            raise ValueError
        return PoolInputs(registry=IdentityRegistry.from_dict(registry), events=parsed)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ServiceError("invalid_pool_input", 503) from None


# --- the service facade --------------------------------------------------------------


class LocalServices:
    """Direct, validated service calls for one local user."""

    def __init__(self, config: LocalAppConfig, runner: JobRunner | None = None,
                 clock: Callable[[], datetime] | None = None) -> None:
        self.config = config
        # The server clock decides decision versus monitoring mode, never a request.
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.catalog = LegacyCatalog(config.data_root)
        self.runner = runner or JobRunner(config.jobs, TARGETS)
        self.pool: PoolInputs | None = None
        self._store = HistoryStore(config.pool_root) if config.pool_root is not None else None
        self.artifacts = ArtifactStore.empty(dict(config.provider_loaders))
        if config.pool_root is not None:
            self.pool = load_pool_inputs(config.pool_root)
            try:
                # Opened without following symlinks: artifacts/ must be a real folder.
                self.artifacts = ArtifactStore.from_pool_root(
                    config.pool_root, loaders=dict(config.provider_loaders),
                    manifest_sha256=config.manifest_sha256,
                    max_bytes=config.max_artifact_bytes)
            except ServiceError as error:
                if error.code != "artifact_manifest_missing" or config.manifest_sha256:
                    raise

    def status(self) -> dict[str, object]:
        return {
            "limits": self.config.limits(),
            "enforced_limits": self.runner.enforced,
            "pool_configured": self.pool is not None,
            "pool_events": sorted(self.pool.events) if self.pool else [],
            "artifacts": list(self.artifacts.names()),
            "provider_kinds": sorted(k for k, _ in self.config.provider_loaders),
            "season_configured": self.config.pool_root is not None
            and (self.config.pool_root / "season.json").is_file(),
            "history_configured": self._store is not None and self._store.configured(),
        }

    # Legacy tournament data -------------------------------------------------

    def tournaments(self) -> list[dict[str, object]]:
        return self.catalog.tournaments()

    def players(self, tournament_id: str, sex: object) -> list[dict[str, object]]:
        return [p.to_dict() for p in self.catalog.players(tournament_id, gender(sex))]

    def bracket(self, tournament_id: str, sex: object) -> dict[str, object]:
        return self.catalog.bracket(tournament_id, gender(sex))

    def _roster(self, data: Mapping[str, Any]) -> tuple[str, Gender, tuple[PlayerRecord, ...]]:
        sex = gender(data.get("gender"))
        tournament = data.get("tournament_path")
        return str(tournament), sex, self.catalog.players(tournament, sex)

    def simulate_match(self, data: object) -> dict[str, object]:
        request = _object(data, {"tournament_path", "gender", "player1_name", "player2_name",
                                 "sets_to_win", "num_simulations", "surface", "seed"})
        _, _, players = self._roster(request)
        by_name = {p.name: p for p in players}
        first, second = request.get("player1_name"), request.get("player2_name")
        if not isinstance(first, str) or not isinstance(second, str) or first == second:
            raise ServiceError("invalid_players", 422)
        if first not in by_name or second not in by_name:
            raise ServiceError("unknown_player", 404)
        job = MatchSimulationJob(
            player1=by_name[first], player2=by_name[second],
            sets_to_win=_int(request, "sets_to_win", 3, 2, 3),
            simulations=_int(request, "num_simulations", 500, 1, self.config.max_match_simulations),
            surface=_choice(request, "surface", "grass", tuple(SURFACE_ADJUSTMENTS)),
            seed=_int(request, "seed", self.config.default_seed, 0, 2 ** 63 - 1))
        result: dict[str, object] = self.runner.run(
            "web_interface.services:match_simulation_job", job)
        return result

    def optimize_team(self, data: object) -> dict[str, object]:
        request = _object(data, {"tournament_path", "gender", "budget", "team_size", "seed"})
        tournament, sex, players = self._roster(request)
        team_size = _int(request, "team_size", 8, 1, 32)
        if team_size > len(players):
            raise ServiceError("invalid_team_size", 422)
        points = self.catalog.points(tournament, sex)
        job = TeamOptimizationJob(
            players=players, points=tuple(sorted(points.items())) if points else None,
            budget=_int(request, "budget", 100_000, 1, 10 ** 9), team_size=team_size,
            seed=_int(request, "seed", self.config.default_seed, 0, 2 ** 63 - 1))
        result: dict[str, object] = self.runner.run(
            "web_interface.services:team_optimization_job", job)
        return result

    # Pool services ----------------------------------------------------------------

    def preview_workbook(self, data: bytes, params: Mapping[str, str],
                         now: datetime | None = None) -> dict[str, object]:
        if set(params) - {"event_id", "format", "suffix"}:
            raise ServiceError("unknown_field", 400)
        if self.pool is None:
            raise ServiceError("pool_inputs_not_configured", 503)
        event = self.pool.events.get(params.get("event_id", ""))
        if event is None:
            raise ServiceError("unknown_event", 404)
        if len(data) > self.config.workbook_limits.file_bytes:
            raise ServiceError("file_byte_limit", 413)
        suffix = _choice(params, "suffix", ".xlsx", (".xlsx", ".xlsm"))
        format = _choice(params, "format", None, WORKBOOK_FORMATS)
        with staged_upload(data, suffix) as path:
            job = WorkbookPreviewJob(
                path=str(path), sha256=hashlib.sha256(data).hexdigest(), event=event,
                format=format, registry=self.pool.registry,
                received_at=now or datetime.now(timezone.utc),
                limits=self.config.workbook_limits)
            # run() reaps the worker before returning, so the file is removed after it.
            result: dict[str, object] = self.runner.run(
                "web_interface.services:workbook_preview_job", job)
        return result

    def _artifact(self, name: object) -> ArtifactRef:
        ref = self.artifacts.resolve(name)
        if ref.spec.kind == RELEASED_KIND:
            assert self.config.pool_root is not None  # resolve() found it there
            require_promoted(ref, load_monitoring(self.config.pool_root).registry)
        return ref

    def predict(self, data: object) -> dict[str, object]:
        request = _object(data, {"artifact", "context"})
        artifact = self._artifact(request.get("artifact"))
        context = _contract(PredictionContext, request.get("context"), "invalid_prediction_context")
        result: dict[str, object] = self.runner.run(
            "web_interface.services:prediction_job",
            PredictionJob(artifact=artifact, context=context))
        return result

    def _scenario_job(self, request: Mapping[str, Any]) -> ScenarioJob:
        artifact = self._artifact(request.get("artifact"))
        draw = _contract(Draw, request.get("draw"), "invalid_draw")
        withdrawals = request.get("withdrawal_probabilities", {})
        if not isinstance(withdrawals, dict) or len(withdrawals) > MAX_WITHDRAWALS:
            raise ServiceError("invalid_withdrawal_probabilities", 422)
        entrants = {slot.player_id for slot in draw.slots if slot.player_id is not None}
        probabilities = []
        for player, probability in sorted(withdrawals.items()):
            # Range first: comparing never overflows, unlike a float conversion of a
            # huge JSON integer, and it also rejects NaN and infinities.
            if (player not in entrants or isinstance(probability, bool)
                    or not isinstance(probability, (int, float)) or not 0 <= probability <= 1):
                raise ServiceError("invalid_withdrawal_probabilities", 422)
            probabilities.append((PlayerId(player), float(probability)))
        rankings = request.get("rankings", [])
        if not isinstance(rankings, list) or len(rankings) > MAX_RANKINGS:
            raise ServiceError("invalid_rankings", 422)
        return ScenarioJob(
            artifact=artifact, draw=draw,
            kind=_choice(request, "kind", None, POOL_KINDS),
            cutoff=_cutoff(request.get("cutoff")),
            simulations=_int(request, "simulations", 2000, 1,
                             self.config.max_tournament_simulations),
            seed=_int(request, "seed", self.config.default_seed, 0, 2 ** 63 - 1),
            allow_provisional=_bool(request, "allow_provisional"),
            withdrawal_probabilities=tuple(probabilities),
            max_withdrawal_patterns=self.config.max_withdrawal_patterns,
            rankings=tuple(_contract(RankingSnapshot, r, "invalid_rankings") for r in rankings))

    _SCENARIO_FIELDS = {"artifact", "draw", "kind", "cutoff", "simulations", "seed",
                        "allow_provisional", "withdrawal_probabilities", "rankings"}

    def simulate_tournament(self, data: object) -> dict[str, object]:
        request = _object(data, self._SCENARIO_FIELDS)
        result: dict[str, object] = self.runner.run(
            "web_interface.pool_jobs:scenario_job", self._scenario_job(request))
        return result

    def recommend(self, data: object) -> dict[str, object]:
        request = _object(data, self._SCENARIO_FIELDS | {"event_id", "entry"})
        if self.pool is None:
            raise ServiceError("pool_inputs_not_configured", 503)
        event_id = request.get("event_id")
        event = self.pool.events.get(event_id) if isinstance(event_id, str) else None
        if event is None or event_id not in POOL_EVENT_KINDS:
            raise ServiceError("unknown_event", 404)
        scenarios = self._scenario_job(request)
        # The draw and scoring kind must belong to the selected pool event, or the
        # roster would be checked against the wrong bank.
        if scenarios.draw.event.event_id != event.event_id:
            raise ServiceError("draw_event_mismatch", 422)
        if scenarios.kind != POOL_EVENT_KINDS[str(event_id)]:
            raise ServiceError("kind_event_mismatch", 422)
        self._refuse_after_lock(str(event_id))
        entry = (None if request.get("entry") is None
                 else _contract(EntryState, request.get("entry"), "invalid_entry"))
        job = RecommendationJob(scenarios=scenarios, event_id=str(event_id), entry=entry)
        result: dict[str, object] = self.runner.run(
            "web_interface.pool_jobs:recommendation_job", job)
        return result

    # Dashboard ----------------------------------------------------------------------

    def _season(self) -> SeasonInputs:
        if self.config.pool_root is None or self.pool is None:
            raise ServiceError("pool_inputs_not_configured", 503)
        return load_season(self.config.pool_root)

    def _news(self) -> InformationCollection | None:
        """The operator's reviewed news file, re-read for every decision like the season."""
        assert self.config.pool_root is not None and self.pool is not None
        return load_news(self.config.pool_root, registry=self.pool.registry,
                         event_ids=frozenset(e.event_id for e in self.pool.events.values()))

    def _now(self) -> datetime:
        now = self.clock()
        if now.tzinfo is None:
            raise ServiceError("invalid_clock", 500)
        return now

    def _refuse_after_lock(self, event_id: str) -> None:
        """With a configured season, no recommendation once the event's deadline passed."""
        if self.config.pool_root is None:
            return
        try:
            season = self._season()
        except ServiceError as error:
            if error.code == "season_input_missing":
                return
            raise
        terms = next((t for t in season.events if t.event_id == event_id), None)
        if terms is not None and mode(terms, self._now()) != "decision":
            raise ServiceError("deadline_passed", 409)

    def _pool_event(self, request: Mapping[str, Any]) -> tuple[str, Event]:
        if self.pool is None:
            raise ServiceError("pool_inputs_not_configured", 503)
        event_id = request.get("event_id")
        event = self.pool.events.get(event_id) if isinstance(event_id, str) else None
        if event is None or event_id not in POOL_EVENT_KINDS:
            raise ServiceError("unknown_event", 404)
        return str(event_id), event

    def season(self, data: object) -> dict[str, object]:
        """Banks, uses, standings, gaps and the decision/monitoring mode for one event."""
        request = _object(data, {"event_id", "allow_provisional"})
        event_id, _ = self._pool_event(request)
        season = self._season()
        season.terms(event_id)
        job = SeasonJob(season=season, event_id=event_id, now=self._now(),
                        allow_provisional=_bool(request, "allow_provisional"))
        result: dict[str, object] = self.runner.run("web_interface.dashboard:season_job", job)
        result["names"] = self._names(_player_ids(result))
        return result

    _DECISION_FIELDS = (_SCENARIO_FIELDS | {"event_id", "objective", "season_objective",
                                            "compare", "trigger"})

    def decision(self, data: object) -> dict[str, object]:
        """One event decision in season context; refused at or after the deadline."""
        request = dict(_object(data, self._DECISION_FIELDS))
        event_id, event = self._pool_event(request)
        season = self._season()
        terms = season.terms(event_id)
        now = self._now()
        # Before any other work: after lock there is nothing to re-select.
        if mode(terms, now) != "decision":
            raise ServiceError("deadline_passed", 409)
        request.setdefault("kind", POOL_EVENT_KINDS[event_id])
        request.setdefault("cutoff", now.isoformat())
        scenarios = self._scenario_job(request)
        if scenarios.cutoff > now or scenarios.cutoff >= terms.deadline:
            raise ServiceError("invalid_cutoff", 422)
        if scenarios.draw.event.event_id != event.event_id:
            raise ServiceError("draw_event_mismatch", 422)
        if scenarios.kind != POOL_EVENT_KINDS[event_id]:
            raise ServiceError("kind_event_mismatch", 422)
        # Upset bonuses order unseeded players by first-day rank, so each needs a
        # record; rank null records a player who has no ranking.
        ranked = {r.player_id for r in scenarios.rankings}
        if any(s.player_id is not None and s.seed is None and s.player_id not in ranked
               for s in scenarios.draw.slots):
            raise ServiceError("rankings_missing", 422)
        compare = request.get("compare")
        pairs = None
        if compare is not None:
            if not isinstance(compare, list) or len(compare) != 5:
                raise ServiceError("invalid_compare", 422)
            pairs = tuple(_contract(Pair, item, "invalid_compare") for item in compare)
        # Refresh only at the user's request or at a due, unused configured slot.
        trigger = RefreshTrigger(_choice(request, "trigger", "user_request", TRIGGERS))
        store = self._history_store()
        history = store.load() if store else RecommendationHistory()
        # The schedule is read only for a scheduled refresh; one the user asked for reads
        # monitoring.json only to admit a released model. A scheduled refresh also needs
        # the history folder: the stored snapshot is what marks its slot as used.
        schedule = None
        if trigger is RefreshTrigger.SCHEDULE:
            if store is None or not store.configured():
                raise ServiceError("refresh_history_not_configured", 409)
            monitoring = self._monitoring()
            if scenarios.artifact.spec.kind == RELEASED_KIND:
                # The slot and the model must be allowed by one and the same file.
                require_promoted(scenarios.artifact, monitoring.registry)
            schedule = monitoring.schedule(event_id)
        refresh = authorize_refresh(trigger, event_id=event_id, now=now,
                                    deadline=terms.deadline, history=history,
                                    schedule=schedule)
        if not refresh.allowed:
            raise ServiceError("refresh_" + refresh.reason, 409)
        job = DecisionJob(
            scenarios=scenarios, event_id=event_id, season=season, now=now,
            objective=_choice(request, "objective", "expected_points", EVENT_OBJECTIVES),
            season_objective=_choice(request, "season_objective", "expected_season_points",
                                     SEASON_OBJECTIVES),
            compare=pairs, trigger=trigger, scheduled_for=refresh.scheduled_for,
            news=self._news())
        result: dict[str, object] = self.runner.run(
            "web_interface.dashboard_jobs:decision_job", job)
        result["history"] = self._record(store, history, event_id, result.get("snapshot"))
        draw_ids = {str(s.player_id) for s in scenarios.draw.slots if s.player_id is not None}
        result["names"] = self._names(draw_ids | _player_ids(result))
        return result

    # History and monitoring -----------------------------------------------------------

    def _history_store(self) -> HistoryStore | None:
        return self._store

    def _monitoring(self) -> MonitoringInputs:
        if self.config.pool_root is None:
            return MonitoringInputs()
        return load_monitoring(self.config.pool_root)

    def _record(self, store: HistoryStore | None, history: RecommendationHistory,
                event_id: str, data: object) -> dict[str, object]:
        """Validate the worker's snapshot and append it; never rewrite a stored one."""
        snapshot = _contract(RecommendationSnapshot, data, "invalid_snapshot")
        if snapshot.event_id != event_id:
            raise ServiceError("invalid_snapshot", 502)
        stored = False
        current = history
        if store is not None and store.configured():
            # The store reloads under its lock, so another refresh stored meanwhile
            # is seen here and becomes the predecessor.
            current, stored = store.append(snapshot)
        found = current.for_event(event_id)
        ids = [s.snapshot_id for s in found]
        if snapshot.snapshot_id in ids:  # stored now, or an identical retry
            index = ids.index(snapshot.snapshot_id)
            previous = found[index - 1] if index else None
        else:
            previous = found[-1] if found else None
        change = (explain_change(previous, snapshot).to_dict()
                  if previous is not None and previous.created_at <= snapshot.created_at
                  else None)
        return {"snapshot_id": snapshot.snapshot_id, "stored": stored,
                "store_configured": store is not None and store.configured(),
                "change": change}

    def history(self, data: object) -> dict[str, object]:
        """Stored snapshots, what changed between them, refresh slots and drift warnings."""
        request = _object(data, {"event_id", "allow_provisional"})
        event_id, _ = self._pool_event(request)
        try:
            season: SeasonInputs | None = self._season()
        except ServiceError as error:
            if error.code != "season_input_missing":
                raise
            season = None
        store = self._history_store()
        job = HistoryJob(
            history=store.load() if store else RecommendationHistory(),
            monitoring=self._monitoring(), season=season, event_id=event_id,
            now=self._now(), allow_provisional=_bool(request, "allow_provisional"),
            store_configured=store is not None and store.configured())
        result: dict[str, object] = self.runner.run("web_interface.history:history_job", job)
        result["names"] = self._names(_player_ids(result))
        return result

    def _names(self, player_ids: set[str]) -> dict[str, str]:
        """Public display names from the reviewed registry for the given player IDs."""
        assert self.pool is not None
        return {p.player_id: p.display_name for p in self.pool.registry.players
                if p.player_id in player_ids}


def _player_ids(value: object) -> set[str]:
    """Every ``player_id`` string inside a job result (bounded by the result cap)."""
    found: set[str] = set()
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            player = item.get("player_id")
            if isinstance(player, str):
                found.add(player)
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return found
