"""Recommendation history, refresh policy and drift monitoring for the local app.

Snapshots are stored only when the operator has created a ``history`` folder in
the trusted pool directory. The app then appends each refresh to
``history/snapshots.jsonl``, one hash-chained line per snapshot. It never
rewrites or deletes a line, and a file whose chain does not verify is refused
(``history_tampered``) instead of being repaired.

``monitoring.json`` (optional, operator-maintained like ``season.json``) holds
the pre-match prediction log with imported outcomes, the model registry, the
named baseline, source statuses, ownership observations, refresh schedules,
monitoring settings and how many results the imports could not read. The app
reads it and never writes to it; only the operator's ``release`` and
``monitoring_run`` commands do, under one lock. This module has no NumPy
dependency.
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
from collections import Counter
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, fields
from datetime import datetime
from pathlib import Path
from typing import Any

from tennis_api.evaluation.registry import EvaluationThresholds
from tennis_api.model_registry import ModelRegistry
from tennis_api.monitoring import (
    MonitoringPolicy, NamedBaseline, OwnershipObservation, PredictionLog, SourceStatus, monitor,
)
from tennis_pool.history import (
    GENESIS, RecommendationHistory, RecommendationSnapshot, RefreshSchedule, RefreshTrigger,
    authorize_refresh, chain_digest, retroactive_changes,
)
from web_interface.dashboard import SeasonInputs, build_ledger, season_errors
from web_interface.errors import ServiceError
from web_interface.files import read_bounded

HISTORY_DIR = "history"
SNAPSHOT_FILE = "snapshots.jsonl"
LOCK_FILE = ".snapshots.lock"
MONITORING_FILE = "monitoring.json"
HISTORY_BYTES = 32 * 1024 * 1024
MONITORING_BYTES = 16 * 1024 * 1024
MAX_LIST = 50_000
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
_APPEND = (os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
           | getattr(os, "O_CLOEXEC", 0))
_LOCK = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def _trusted(info: os.stat_result) -> None:
    getuid = getattr(os, "getuid", None)
    if (getuid is not None and info.st_uid != getuid()) or info.st_mode & 0o022:
        raise ServiceError("untrusted_file_permissions", 403)


class HistoryStore:
    """Append-only, hash-chained snapshot file below ``<pool root>/history``.

    Reads take a shared ``flock`` and appends an exclusive one on
    ``history/.snapshots.lock``, so app instances sharing a pool directory keep
    one chain and a reader never sees a half-written line.
    """

    def __init__(self, root: Path) -> None:
        self.root = root

    def configured(self) -> bool:
        path = self.root / HISTORY_DIR
        return not path.is_symlink() and path.is_dir()

    @contextmanager
    def _locked(self, operation: int) -> Iterator[None]:
        fds: list[int] = []
        try:
            try:
                fds.append(os.open(self.root, _DIRECTORY))
                _trusted(os.fstat(fds[-1]))
                fds.append(os.open(HISTORY_DIR, _DIRECTORY | os.O_NOFOLLOW, dir_fd=fds[-1]))
                _trusted(os.fstat(fds[-1]))
                fds.append(os.open(LOCK_FILE, _LOCK, 0o600, dir_fd=fds[-1]))
            except OSError:
                raise ServiceError("history_unwritable", 503) from None
            info = os.fstat(fds[-1])
            if not stat.S_ISREG(info.st_mode):
                raise ServiceError("unsafe_path", 400)
            _trusted(info)
            fcntl.flock(fds[-1], operation)
            yield
        finally:
            for fd in reversed(fds):
                os.close(fd)  # closing the lock file releases the lock

    def load(self) -> RecommendationHistory:
        if not self.configured():
            return RecommendationHistory()
        with self._locked(fcntl.LOCK_SH):
            return self._load()[0]

    def _load(self) -> tuple[RecommendationHistory, int]:
        """The verified history and the byte length of its complete lines.

        Every accepted line ends in a newline. An unterminated tail cannot be
        told apart from a stored record that lost its end, so the file is
        refused (``history_unterminated_record``) and never trimmed here.
        """
        try:
            raw = read_bounded(self.root, [HISTORY_DIR, SNAPSHOT_FILE], HISTORY_BYTES,
                               trusted=True, missing="history_missing", too_large="history_full")
        except ServiceError as error:
            if error.code == "history_missing":
                return RecommendationHistory(), 0
            raise
        complete = raw.rfind(b"\n") + 1
        if complete < len(raw):
            raise ServiceError("history_unterminated_record", 503)
        snapshots = []
        previous = GENESIS
        try:
            for line in raw[:complete].decode("utf-8").splitlines():
                entry = json.loads(line)
                if not isinstance(entry, dict) or set(entry) != {"snapshot_id", "chain",
                                                                 "snapshot"}:
                    raise ValueError
                snapshot = RecommendationSnapshot.from_dict(entry["snapshot"])
                previous = chain_digest(previous, snapshot.snapshot_id)
                if entry["snapshot_id"] != snapshot.snapshot_id or entry["chain"] != previous:
                    raise ValueError
                snapshots.append(snapshot)
            return RecommendationHistory(snapshots=tuple(snapshots)), complete
        except (ValueError, TypeError, KeyError, AttributeError, UnicodeDecodeError):
            raise ServiceError("history_tampered", 503) from None

    def append(self, snapshot: RecommendationSnapshot) -> tuple[RecommendationHistory, bool]:
        """Add one snapshot line; returns the new history and whether a line was written."""
        if not self.configured():
            return RecommendationHistory().append(snapshot), False
        with self._locked(fcntl.LOCK_EX):
            history, complete = self._load()
            try:
                updated = history.append(snapshot)
            except ValueError:
                raise ServiceError("history_conflict", 409) from None
            if updated is history:
                # An identical retry: confirm the stored line is on disk, since an
                # earlier attempt may have failed after writing it.
                self._write(b"", complete)
                return history, False
            line = (json.dumps({"snapshot_id": snapshot.snapshot_id, "chain": updated.head,
                                "snapshot": snapshot.to_dict()}, sort_keys=True,
                               separators=(",", ":")) + "\n").encode("utf-8")
            self._write(line, complete)
            return updated, True

    def _write(self, line: bytes, complete: int) -> None:
        fds: list[int] = []
        try:
            try:
                fds.append(os.open(self.root, _DIRECTORY))
                _trusted(os.fstat(fds[-1]))
                fds.append(os.open(HISTORY_DIR, _DIRECTORY | os.O_NOFOLLOW, dir_fd=fds[-1]))
                _trusted(os.fstat(fds[-1]))
                fds.append(os.open(SNAPSHOT_FILE, _APPEND, 0o600, dir_fd=fds[-1]))
            except OSError:
                raise ServiceError("history_unwritable", 503) from None
            info = os.fstat(fds[-1])
            if not stat.S_ISREG(info.st_mode):
                raise ServiceError("unsafe_path", 400)
            _trusted(info)
            if info.st_size != complete:
                raise ServiceError("history_tampered", 503)
            if complete + len(line) > HISTORY_BYTES:
                raise ServiceError("history_full", 507)
            written = 0
            try:
                while written < len(line):
                    written += os.write(fds[-1], line[written:])
                os.fsync(fds[-1])
            except OSError:
                if not line:
                    raise ServiceError("history_durability_unconfirmed", 503) from None
                # Undo the append so the request's failure matches the file.
                try:
                    os.ftruncate(fds[-1], complete)
                except OSError:
                    if written < len(line):
                        # Loads refuse the unterminated line until it is removed by hand.
                        raise ServiceError("history_partial_write", 503) from None
                    # The whole line is in place and loads will show it, but fsync
                    # failed, so it may not survive a crash.
                    raise ServiceError("history_durability_unconfirmed", 503) from None
                raise ServiceError("history_unwritable", 503) from None
        finally:
            for fd in reversed(fds):
                os.close(fd)


# --- monitoring inputs -----------------------------------------------------------------


@dataclass(frozen=True)
class LeftOut:
    """How many results of each draw the imports could not read, by the draw's title."""

    omitted_by_ingestion: Mapping[str, int]
    omitted_without_dates: Mapping[str, int]

    @classmethod
    def from_dict(cls, data: Any) -> LeftOut:
        if not isinstance(data, dict) or set(data) != {f.name for f in fields(cls)}:
            raise ValueError
        for counts in data.values():
            if not isinstance(counts, dict) or any(
                    type(count) is not int or count < 1 for count in counts.values()):
                raise ValueError
        return cls(**data)


@dataclass(frozen=True)
class MonitoringInputs:
    log: PredictionLog = field(default_factory=PredictionLog, repr=False)
    registry: ModelRegistry = field(default_factory=ModelRegistry, repr=False)
    baseline: NamedBaseline | None = None
    sources: tuple[SourceStatus, ...] = ()
    ownership: tuple[OwnershipObservation, ...] = field(default=(), repr=False)
    schedules: tuple[RefreshSchedule, ...] = ()
    policy: MonitoringPolicy = field(default_factory=MonitoringPolicy)
    thresholds: EvaluationThresholds = field(default_factory=EvaluationThresholds)
    left_out: LeftOut | None = field(default=None, repr=False)
    """None until an import has saved it."""
    configured: bool = False

    def schedule(self, event_id: str) -> RefreshSchedule | None:
        return next((s for s in self.schedules if s.event_id == event_id), None)


_THRESHOLD_FIELDS = frozenset(EvaluationThresholds().to_dict())


def _items(data: Mapping[str, Any], key: str) -> list[Any]:
    value = data.get(key, [])
    if not isinstance(value, list) or len(value) > MAX_LIST:
        raise ValueError
    return value


def parse_monitoring(data: object) -> MonitoringInputs:
    """Validate a ``monitoring.json`` document; every part is optional."""
    allowed = {"schema_version", "predictions", "registry", "baseline", "sources", "ownership",
               "schedules", "policy", "thresholds", "left_out"}
    if not isinstance(data, dict) or set(data) - allowed or data.get("schema_version") != 1:
        raise ServiceError("invalid_monitoring_input", 503)
    try:
        thresholds = data.get("thresholds", {})
        if not isinstance(thresholds, dict) or set(thresholds) - _THRESHOLD_FIELDS:
            raise ValueError
        schedules = tuple(RefreshSchedule.from_dict(s) for s in _items(data, "schedules"))
        if len({s.event_id for s in schedules}) != len(schedules):
            raise ValueError
        baseline = data.get("baseline")
        left_out = data.get("left_out")
        return MonitoringInputs(
            log=PredictionLog.from_dict(data.get("predictions", {"schema_version": 1})),
            registry=ModelRegistry.from_dict(data.get("registry", {"schema_version": 1})),
            baseline=None if baseline is None else NamedBaseline.from_dict(baseline),
            sources=tuple(SourceStatus.from_dict(s) for s in _items(data, "sources")),
            ownership=tuple(OwnershipObservation.from_dict(o)
                            for o in _items(data, "ownership")),
            schedules=schedules,
            policy=MonitoringPolicy.from_dict(data.get("policy", {"schema_version": 1})),
            thresholds=EvaluationThresholds(**thresholds),
            left_out=None if left_out is None else LeftOut.from_dict(left_out),
            configured=True)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ServiceError("invalid_monitoring_input", 503) from None


def load_monitoring(root: Path) -> MonitoringInputs:
    """Read ``monitoring.json`` from the trusted pool directory; absent means empty."""
    try:
        raw = read_bounded(root, [MONITORING_FILE], MONITORING_BYTES, trusted=True,
                           missing="monitoring_input_missing",
                           too_large="monitoring_input_too_large")
    except ServiceError as error:
        if error.code == "monitoring_input_missing":
            return MonitoringInputs()
        raise
    try:
        data = json.loads(raw)
    except ValueError:
        raise ServiceError("invalid_monitoring_input", 503) from None
    return parse_monitoring(data)


# --- the history job ---------------------------------------------------------------------


@dataclass(frozen=True)
class HistoryJob:
    history: RecommendationHistory = field(repr=False)
    monitoring: MonitoringInputs = field(repr=False)
    season: SeasonInputs | None = field(repr=False)
    event_id: str
    now: datetime
    allow_provisional: bool
    store_configured: bool


def _snapshot_row(snapshot: RecommendationSnapshot) -> dict[str, object]:
    output = snapshot.output
    return {
        "snapshot_id": snapshot.snapshot_id,
        "created_at": snapshot.created_at.isoformat(),
        "cutoff": snapshot.cutoff.isoformat(),
        "trigger": snapshot.trigger.value,
        "scheduled_for": snapshot.scheduled_for.isoformat() if snapshot.scheduled_for else None,
        "pairs": [p.to_dict() for p in output.pairs],
        "expected_points": output.expected_points,
        "points_se": output.points_se,
        "p_top3": output.p_top3,
        "expected_payout_cents": output.expected_payout_cents,
        "near_ties": output.near_ties,
        "versions": snapshot.versions.to_dict(),
        "objective": snapshot.inputs.objective,
        "season_plan": snapshot.inputs.season_plan,
        "observations": len(snapshot.inputs.observations),
        "warnings": list(snapshot.warnings),
    }


def _monitored_version(job: HistoryJob) -> tuple[str | None, float | None, list[str]]:
    notes: list[str] = []
    active = job.monitoring.registry.active(job.now)
    if active is not None:
        reference = job.monitoring.registry.reference(active, job.now)
        return active, reference.log_loss if reference else None, notes
    recorded = [p for p in job.monitoring.log.predictions if p.recorded_at < job.now]
    if not recorded:
        return None, None, notes
    latest = max(recorded, key=lambda p: p.recorded_at).prediction.model_version
    notes.append(f"No promoted model in the registry: monitoring the most recently recorded "
                 f"version {latest} without a promotion reference.")
    return latest, None, notes


def history_job(job: HistoryJob) -> dict[str, object]:
    snapshots = job.history.for_event(job.event_id)
    event_history = RecommendationHistory(snapshots=snapshots)
    retroactive: list[dict[str, Any]] = []
    refresh = None
    if job.season is not None:
        ledger = build_ledger(job.season, job.allow_provisional)
        with season_errors():
            retroactive = [c.to_dict() for c in retroactive_changes(event_history, ledger)]
        terms = next((t for t in job.season.events if t.event_id == job.event_id), None)
        if terms is not None:
            schedule = job.monitoring.schedule(job.event_id)
            decision = authorize_refresh(
                RefreshTrigger.SCHEDULE, event_id=job.event_id, now=job.now,
                deadline=terms.deadline, history=event_history, schedule=schedule)
            outcome = decision.to_dict()
            if decision.allowed and not job.store_configured:
                outcome.update(allowed=False, reason="history_not_configured")
            refresh = {**outcome,
                       "schedule": [t.isoformat() for t in schedule.times] if schedule else []}
    model, reference, notes = _monitored_version(job)
    report = monitor(job.monitoring.log, now=job.now, model_version=model,
                     thresholds=job.monitoring.thresholds, policy=job.monitoring.policy,
                     reference_log_loss=reference, baseline=job.monitoring.baseline,
                     sources=job.monitoring.sources, ownership=job.monitoring.ownership,
                     active_since=job.monitoring.registry.active_since(job.now))
    tally = Counter(s.event_id for s in job.history.snapshots)
    return {
        "event_id": job.event_id,
        "now": job.now.isoformat(),
        "store": {"configured": job.store_configured, "head": job.history.head,
                  "snapshots": len(job.history.snapshots), "this_event": tally[job.event_id]},
        "monitoring_configured": job.monitoring.configured,
        "snapshots": [_snapshot_row(s) for s in snapshots],
        "changes": [c.to_dict() for c in event_history.changes(job.event_id)],
        "retroactive": retroactive,
        "refresh": refresh,
        "monitoring": report.to_dict(),
        "monitoring_notes": notes,
        "models": job.monitoring.registry.summary(job.now),
    }
