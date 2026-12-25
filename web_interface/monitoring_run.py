"""Log the released model's predictions, import results and monitor it, privately (#97, #111).

``python -m web_interface.monitoring_run STAGE --pool-root P ...`` has four stages:

``log``
    predicts the matches listed in ``--matches`` with the registry's active
    model and records each one before its match starts. A match that has
    started, an event or player the results source could never name, and a model
    file other than the promoted one are refused, and nothing is written.
``check``
    reads the results of every logged event from an enwiki dataset and writes
    them to the private file ``--out`` for a person to compare with the
    articles. It imports nothing and prints their ``results_digest``.
``import``
    reads the same results again and refuses unless they have that
    ``--results-digest``; then stores them as verified by ``--verified-by``.
``report``
    runs ``monitor`` for the active model and writes the private file ``--out``.

**The journal.** ``P/predictions.jsonl`` holds every logged prediction, with
the match's stated start and the event as predicted, in one hash-chained line
per ``log``. It is written before ``monitoring.json``, and every stage compares
the two. A prediction that was changed, was not logged here, or names a model
that was not active when it was recorded is refused. One missing from
``monitoring.json`` (an interrupted ``log``, or an older copy saved over it) is
restored from the journal exactly as recorded.

**Matches.** A dataset numbers matches by their place in the finished draw,
which is unknown beforehand. Two players meet at most once in a knockout draw,
so a match is named by its event and its two players instead. Results of the
whole event are imported, so a match nobody predicted counts against coverage.

**Cutoff.** As in the evaluation, an event is predicted at its UTC start, or now
when that is earlier. The stated start time only decides whether it is too late.

Every stage holds the release command's lock, and files are replaced
atomically. Standard output carries digests, counts and names, never a metric
or a match record.
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys
from typing import Any

from tennis_api.evaluation.candidates import CandidateUnavailable
from tennis_api.evaluation.data import (
    DataGateBlocked,
    EvaluationDataset,
    digest_json,
    event_cutoff,
    require_data_permission,
)
from tennis_api.evaluation.enwiki_run import POLICY, PrivateOutputRefused, require_private_output
from tennis_api.evaluation.harness import PredictionUnavailable, _round_label
from tennis_api.evaluation.release import ReleaseRefused, StoredModel, load_document
from tennis_api.model_registry import ModelRegistry
from tennis_api.models.canonical import Event, Match, MatchId, PlayerId, PredictionContext
from tennis_api.monitoring import MatchOutcome, PredictionLog, PredictionRecord, monitor
from tennis_api.source_policy import load_policy
from web_interface.artifacts import DIRECTORY, sha256
from web_interface.errors import ServiceError
from web_interface.history import MONITORING_BYTES, MONITORING_FILE, MonitoringInputs
from web_interface.release import (
    _locked,
    _pretty,
    _read,
    _replace,
    _require_size,
    monitoring_file,
    read_artifacts,
    read_monitoring,
    require_pool_root,
)
from web_interface.services import load_pool_inputs

JOURNAL = "predictions.jsonl"
JOURNAL_BYTES = MONITORING_BYTES
MATCHES_BYTES = 1024 * 1024
_GENESIS = "0" * 64
_EVENT = re.compile(r"enwiki-draw:[1-9]\d*")
_PLAYER = re.compile(r"enwiki:[1-9]\d*")
_DUMP = re.compile(r"enwiki-(\d{4})(\d{2})(\d{2})")
_DAY = timedelta(days=1)
_EVENT_FACTS = ("start_date", "end_date", "surface", "best_of", "round_count", "level")
Clock = Callable[[], datetime]


class MonitoringRefused(ValueError):
    """A stage's inputs cannot be used; nothing was written."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def match_id(event_id: str, players: tuple[str, str]) -> MatchId:
    """The match's name before and after it is played: its event and its players."""
    first, second = sorted(player.partition(":")[2] for player in players)
    return MatchId(f"{event_id}.{first}.{second}")


# --- the journal ----------------------------------------------------------------------


@dataclass(frozen=True)
class Journal:
    data: bytes
    tip: str
    events: Mapping[str, Event]
    """Each logged event as it was last predicted, by event ID."""
    records: tuple[PredictionRecord, ...]


def _line(event: Event, items: list[tuple[datetime, PredictionRecord]], previous: str) -> bytes:
    entry = {
        "schema_version": 1,
        "event": event.to_dict(),
        "predictions": [{"starts_at": start.isoformat(), "record": record.to_dict()}
                        for start, record in items],
        "previous": previous,
    }
    entry["chain"] = digest_json(entry)
    return (json.dumps(entry, sort_keys=True, separators=(",", ":")) + "\n").encode()


def read_journal(root: Path) -> Journal:
    """Every logged prediction, with the chain verified."""
    data = _read(root, [JOURNAL], JOURNAL_BYTES) or b""
    tip = _GENESIS
    events: dict[str, Event] = {}
    records: list[PredictionRecord] = []
    try:
        if data and not data.endswith(b"\n"):
            raise ValueError
        for line in data.splitlines():
            entry = json.loads(line)
            chain = entry.pop("chain")
            if entry["schema_version"] != 1 or entry["previous"] != tip or digest_json(entry) != chain:
                raise ValueError
            tip = chain
            event = Event.from_dict(entry["event"])
            events[event.event_id] = event
            for item in entry["predictions"]:
                record = PredictionRecord.from_dict(item["record"])
                if (record.event_id != event.event_id
                        or not record.recorded_at < datetime.fromisoformat(item["starts_at"])):
                    raise ValueError
                records.append(record)
        PredictionLog(predictions=tuple(records))  # one prediction per match and model
    except (KeyError, TypeError, ValueError, AttributeError):
        raise MonitoringRefused(
            f"{JOURNAL} in the pool directory was changed or damaged; restore it from a backup"
        ) from None
    return Journal(data, tip, events, tuple(records))


def reconcile(inputs: MonitoringInputs, journal: Journal) -> tuple[PredictionLog, int]:
    """The log with exactly the journal's predictions, and how many were restored."""
    logged = {record.key: record for record in journal.records}
    for record in inputs.log.predictions:
        if record.key not in logged:
            raise MonitoringRefused(
                f"{MONITORING_FILE} holds a prediction the log stage did not record")
        if logged[record.key] != record:
            raise MonitoringRefused(f"a prediction in {MONITORING_FILE} was changed after it "
                                    "was recorded")
    versions = {(record.recorded_at, record.prediction.model_version) for record in journal.records}
    if any(inputs.registry.active(at) != version for at, version in versions):
        raise MonitoringRefused(
            f"a prediction was made by a model that {MONITORING_FILE} does not show as active "
            "at that time; an older copy of the file may have been saved over it")
    log = PredictionLog(predictions=journal.records, outcomes=inputs.log.outcomes)
    return log, len(logged) - len(inputs.log.predictions)


# --- log --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Fixture:
    players: tuple[PlayerId, PlayerId]
    round_number: int
    starts_at: datetime


def read_matches(path: Path) -> tuple[str, list[Fixture]]:
    """The pool event ID and the listed matches, players in ID order."""
    try:
        with path.open("rb") as stream:
            data = stream.read(MATCHES_BYTES + 1)
        if len(data) > MATCHES_BYTES:
            raise ValueError("the file is too large")
        document = json.loads(data)
        if set(document) != {"schema_version", "event", "matches"} or document["schema_version"] != 1:
            raise ValueError("expected schema_version 1, event and matches")
        fixtures = []
        for number, item in enumerate(document["matches"], start=1):
            where = f"match {number}"
            if set(item) != {"player1_id", "player2_id", "round_number", "starts_at"}:
                raise ValueError(f"{where} needs player1_id, player2_id, round_number and starts_at")
            players = sorted((item["player1_id"], item["player2_id"]))
            if not all(_PLAYER.fullmatch(player) for player in players) or players[0] == players[1]:
                raise ValueError(f"{where} needs two different enwiki:<page id> players")
            if type(item["round_number"]) is not int:
                raise ValueError(f"{where} needs a whole round_number")
            starts_at = datetime.fromisoformat(item["starts_at"])
            if starts_at.utcoffset() is None:
                raise ValueError(f"{where} needs a time zone in starts_at")
            fixtures.append(Fixture((PlayerId(players[0]), PlayerId(players[1])),
                                    item["round_number"], starts_at))
        if not fixtures or len({fixture.players for fixture in fixtures}) != len(fixtures):
            raise ValueError("list at least one match, and each pair of players once")
        return str(document["event"]), fixtures
    except (OSError, KeyError, TypeError, AttributeError) as error:
        raise MonitoringRefused(f"{path} cannot be used ({type(error).__name__})") from None
    except ValueError as error:
        raise MonitoringRefused(f"{path} cannot be used: {error}") from None


def active_model(root: Path, registry: ModelRegistry, now: datetime) -> StoredModel:
    """The promoted model, read from the file whose SHA-256 the registry approved."""
    candidate = registry.active_candidate(now)
    if candidate is None:
        raise MonitoringRefused("no model is promoted; run the release command first")
    entry = next((item for item in read_artifacts(root)
                  if item["sha256"] == candidate.artifact_sha256), None)
    data = None if entry is None else _read(root, [DIRECTORY, entry["file"]], entry["bytes"])
    if data is None or sha256(data) != candidate.artifact_sha256:
        raise MonitoringRefused("the promoted model's file is missing or changed")
    try:
        model = load_document(data)
    except (CandidateUnavailable, ImportError):
        raise MonitoringRefused("the promoted model needs a package that is not installed") from None
    except ValueError as error:  # ReleaseRefused and ArtifactError among them
        raise MonitoringRefused(f"the promoted model's file cannot be read: {error}") from None
    if model.provider.model_version != candidate.model_version:
        raise MonitoringRefused("the promoted file holds another model version")
    return model


def _event(root: Path, name: str) -> Event:
    try:
        event = load_pool_inputs(root).events.get(name)
    except ServiceError as error:
        raise MonitoringRefused(f"events.json or registry.json: {error.code}") from None
    if event is None:
        raise MonitoringRefused(f"events.json has no event named {name}")
    if not _EVENT.fullmatch(event.event_id):
        raise MonitoringRefused(
            f"the event_id of {name} must be enwiki-draw:<page id of its singles draw article>, "
            "or its results can never be matched")
    return event


def _late(fixtures: list[Fixture], now: datetime) -> None:
    late = sum(fixture.starts_at <= now for fixture in fixtures)
    if late:
        raise MonitoringRefused(f"{late} listed match(es) have already started; remove them from "
                                "the file. Nothing was recorded")


def _predict(model: StoredModel, event: Event, fixture: Fixture, now: datetime) -> PredictionRecord:
    start = fixture.starts_at.astimezone(timezone.utc).date()
    # A day of slack at each end: local play can fall on the next or previous UTC date.
    if not event.start_date - _DAY <= start <= event.end_date + _DAY:
        raise MonitoringRefused("a listed match starts outside its event's dates")
    context = PredictionContext(
        event=event, player1_id=fixture.players[0], player2_id=fixture.players[1],
        round_number=fixture.round_number, cutoff=min(now, event_cutoff(event)))
    prediction = model.predict(context)
    prediction.require_context(context)
    return PredictionRecord(
        match_id=match_id(event.event_id, fixture.players), event_id=event.event_id,
        prediction=prediction, recorded_at=now,
        # The evaluation's cohorts, without the ranking tiers: no ranking is known.
        cohorts=(("surface", event.surface.value), ("format", f"best_of_{event.best_of}"),
                 ("level", event.level),
                 ("round", _round_label(fixture.round_number, event.round_count))))


def log_predictions(root: Path, matches: Path, clock: Clock = _now) -> dict[str, Any]:
    """Record the active model's predictions; a match already logged is left alone."""
    name, fixtures = read_matches(matches)
    event = _event(root, name)
    with _locked(root):
        document, inputs = read_monitoring(root)
        journal = read_journal(root)
        log, restored = reconcile(inputs, journal)
        now = clock()
        model = active_model(root, inputs.registry, now)
        version = model.provider.model_version
        logged = {record.key for record in log.predictions}
        new = [item for item in fixtures
               if (match_id(event.event_id, item.players), version) not in logged]
        _late(new, now)
        try:
            records = [_predict(model, event, item, now) for item in new]
            log = log.record(*records)
        except PredictionUnavailable as error:
            raise MonitoringRefused(f"the model declined a listed match: {error.reason}") from None
        except MonitoringRefused:
            raise
        except ValueError as error:
            raise MonitoringRefused(f"a listed match cannot be predicted: {error}") from None
        tip = journal.tip
        monitoring = monitoring_file(document, predictions=log.to_dict())
        if records:
            line = _line(event, [(item.starts_at, record) for item, record in zip(new, records)], tip)
            tip = json.loads(line)["chain"]
            _require_size(JOURNAL, journal.data + line, JOURNAL_BYTES)
            _late(new, clock())  # loading the model and predicting took time
            _replace(root / JOURNAL, journal.data + line, JOURNAL_BYTES)
        if records or restored:
            _replace(root / MONITORING_FILE, monitoring, MONITORING_BYTES)
    return {
        "stage": "log",
        "event": name,
        "model_version": version,
        "logged": len(records),
        "already_logged": len(fixtures) - len(records),
        "restored": restored,
        "with_missing_inputs": sum(bool(r.prediction.coverage.missing) for r in records),
        "predictions": len(log.predictions),
        "journal_tip": tip,
    }


# --- check and import ---------------------------------------------------------------------


@dataclass(frozen=True)
class Results:
    """The dataset's results of the logged events, and how they fit the log."""

    outcomes: tuple[MatchOutcome, ...]
    matches: Mapping[str, Match]
    new: frozenset[str]
    conflicts: tuple[str, ...]
    differences: tuple[str, ...]
    counts: Mapping[str, int]

    @property
    def digest(self) -> str:
        return digest_json([outcome.to_dict() for outcome in self.outcomes])


def _dump_date(dataset: EvaluationDataset) -> date:
    found = _DUMP.fullmatch(dataset.source_version)
    if found is None:
        raise MonitoringRefused("results are read only from a dated enwiki dump")
    return date(*(int(part) for part in found.groups()))


def find_results(dataset: EvaluationDataset, policy: Mapping[str, Any], log: PredictionLog,
                 journal: Journal, today: date) -> Results:
    """Every result of each logged event that was over before the dump was made."""
    dumped = _dump_date(dataset)
    require_data_permission(dataset, policy, today)
    if not journal.records:
        raise MonitoringRefused("no prediction has been logged")
    events: dict[str, Event] = {event.event_id: event for event in dataset.events}
    # An event still running at the dump has a half-filled draw; a later dump has it all.
    finished = {key for key in journal.events if key in events and events[key].end_date < dumped}
    matches: dict[str, Match] = {}
    for match in dataset.matches:
        if match.event_id in finished:
            name: str = match_id(match.event_id, (match.player1_id, match.player2_id))
            if name in matches:
                raise MonitoringRefused("the dataset holds two results for one pair of players")
            matches[name] = match
    recorded = {outcome.match_id: outcome for outcome in log.outcomes}
    outcomes = []
    new: set[str] = set()
    conflicts = []
    for name, match in sorted(matches.items()):
        outcome = MatchOutcome(match_id=MatchId(name), event_id=match.event_id,
                               winner_id=match.winner_id, status=match.status,
                               evidence=match.provenance)
        outcomes.append(outcome)
        previous = recorded.get(outcome.match_id)
        if previous is None:
            new.add(name)
        # A later dump repeats a result under another revision: only the result counts.
        elif previous.verified_by is None or (
                previous.event_id, previous.winner_id, previous.status) != (
                outcome.event_id, outcome.winner_id, outcome.status):
            conflicts.append(name)
    differences = [f"{key}.{fact}" for key in sorted(finished) for fact in _EVENT_FACTS
                   if getattr(journal.events[key], fact) != getattr(events[key], fact)]
    predicted: dict[str, str] = {}
    for record in log.predictions:
        if record.event_id in finished:
            predicted[record.match_id] = dict(record.cohorts)["round"]
    for name, label in sorted(predicted.items()):
        found = matches.get(name)
        if found is not None and label != _round_label(
                found.round_number, events[found.event_id].round_count):
            differences.append(f"{name}.round")
    return Results(
        outcomes=tuple(outcomes), matches=matches, new=frozenset(new),
        conflicts=tuple(conflicts), differences=tuple(differences),
        counts={
            "events": len(finished),
            "events_not_in_dataset": sum(key not in events for key in journal.events),
            "events_not_finished": sum(key in events for key in journal.events) - len(finished),
            "results": len(outcomes),
            "new_results": len(new),
            "conflicts": len(conflicts),
            "differences": len(differences),
            "predicted_without_result": sum(name not in matches for name in predicted),
            "results_without_prediction": sum(name not in predicted for name in matches),
        })


def _new_private_file(path: Path) -> Path:
    resolved = require_private_output(path)
    if resolved.exists() or not resolved.parent.is_dir():
        raise MonitoringRefused(f"{path} must be a new file in an existing folder")
    return resolved


def _state(root: Path) -> tuple[dict[str, Any], MonitoringInputs, Journal, PredictionLog, int]:
    document, inputs = read_monitoring(root)
    journal = read_journal(root)
    log, restored = reconcile(inputs, journal)
    return document, inputs, journal, log, restored


def check_results(root: Path, dataset: EvaluationDataset, policy: Mapping[str, Any], out: Path,
                  clock: Clock = _now) -> dict[str, Any]:
    """Write the results a person must verify; the pool directory is not changed."""
    out = _new_private_file(out)
    with _locked(root):
        _, _, journal, log, _ = _state(root)
    results = find_results(dataset, policy, log, journal, clock().date())
    predicted = {record.match_id for record in log.predictions}
    rows = []
    for name, match in sorted(results.matches.items()):
        page, _, revision = (match.provenance.source_record_id or "").partition("-")
        rows.append({
            "match_id": name,
            "round_number": match.round_number,
            "winner": f"https://en.wikipedia.org/?curid={(match.winner_id or '').partition(':')[2]}",
            "players": [f"https://en.wikipedia.org/?curid={player.partition(':')[2]}"
                        for player in (match.player1_id, match.player2_id)],
            "status": match.status.value,
            "sets": None if match.score is None else [list(pair) for pair in match.score.sets],
            "article": f"https://en.wikipedia.org/w/index.php?curid={page}&oldid={revision}",
            "new": name in results.new,
            "predicted": name in predicted,
        })
    data = _pretty({"schema_version": 1, "results_digest": results.digest,
                    "dataset_digest": dataset.digest, "source_version": dataset.source_version,
                    "conflicts": list(results.conflicts),
                    "differences": list(results.differences), "results": rows})
    _replace(out, data, MONITORING_BYTES)
    return {"stage": "check", "results_digest": results.digest, "dataset_digest": dataset.digest,
            "source_version": dataset.source_version, "file": out.name, **results.counts}


def import_results(root: Path, dataset: EvaluationDataset, policy: Mapping[str, Any], *,
                   results_digest: str, verified_by: str, clock: Clock = _now) -> dict[str, Any]:
    """Store the results a named person verified; recorded predictions stay as they are."""
    verifier = verified_by.strip()
    if not verifier:
        raise MonitoringRefused("the person who checked the results (--verified-by) is required")
    with _locked(root):
        document, _, journal, log, restored = _state(root)
        now = clock()
        results = find_results(dataset, policy, log, journal, now.date())
        if results.digest != results_digest:
            raise MonitoringRefused("these are not the results that were checked; run check again")
        if results.conflicts:
            raise MonitoringRefused(
                f"{len(results.conflicts)} result(s) differ from those already recorded, or were "
                f"recorded without verification; the check file lists them. Remove the wrong ones "
                f"from predictions.outcomes in {MONITORING_FILE} and import again")
        new = tuple(replace(outcome, verified_by=verifier) for outcome in results.outcomes
                    if outcome.match_id in results.new)
        try:
            done = log.import_outcomes(new, at=now)
        except ValueError as error:
            raise MonitoringRefused(str(error)) from None
        if done.accepted or restored:
            _replace(root / MONITORING_FILE,
                     monitoring_file(document, predictions=done.log.to_dict()), MONITORING_BYTES)
    return {
        "stage": "import",
        "results_digest": results.digest,
        "dataset_digest": dataset.digest,
        "source_version": dataset.source_version,
        "imported": done.accepted,
        "restored": restored,
        "quarantined": dict(Counter(item.reason for item in done.quarantined)),
        "outcomes": len(done.log.outcomes),
        **results.counts,
    }


# --- report ---------------------------------------------------------------------------------


def write_report(root: Path, out: Path, clock: Clock = _now) -> dict[str, Any]:
    """Run ``monitor`` for the active model and write its report privately."""
    out = _new_private_file(out)
    with _locked(root):
        _, inputs, journal, log, restored = _state(root)
    now = clock()
    version = inputs.registry.active(now)
    if version is None:
        raise MonitoringRefused("no model is promoted; there is nothing to monitor")
    reference = inputs.registry.reference(version, now)
    report = monitor(
        log, now=now, model_version=version, thresholds=inputs.thresholds, policy=inputs.policy,
        reference_log_loss=None if reference is None else reference.log_loss,
        baseline=inputs.baseline, sources=inputs.sources, ownership=inputs.ownership)
    lineage = {
        "model_version": version,
        "registry_digest": inputs.registry.digest,
        "journal_tip": journal.tip,
        "log_digest": log.digest,
        "predictions": len(log.predictions),
        "outcomes": len(log.outcomes),
        "missing_from_monitoring_file": restored,
    }
    data = _pretty({"schema_version": 1, "lineage": lineage, "policy": inputs.policy.to_dict(),
                    "report": report.to_dict()})
    _replace(out, data, MONITORING_BYTES)
    return {"stage": "report", "file": out.name, "report_sha256": sha256(data), **lineage}


REFUSALS = (MonitoringRefused, ReleaseRefused, PrivateOutputRefused, DataGateBlocked)
_OPTIONS = {
    "log": ("matches",),
    "check": ("raw_root", "manifest", "out"),
    "import": ("raw_root", "manifest", "results_digest", "verified_by"),
    "report": ("out",),
}


def main(argv: list[str] | None = None) -> int:
    from tennis_api.ingestion.enwiki_dataset import DatasetRefused, build
    from tennis_api.ingestion.manifest import read_manifest

    parser = argparse.ArgumentParser(
        prog="python -m web_interface.monitoring_run",
        description=(__doc__ or "").splitlines()[0])
    parser.add_argument("stage", choices=tuple(_OPTIONS))
    parser.add_argument("--pool-root", type=Path, required=True, help="the app's pool directory")
    parser.add_argument("--matches", type=Path, help="the matches to predict (log)")
    parser.add_argument("--raw-root", type=Path, help="raw pages of the dump (check, import)")
    parser.add_argument("--manifest", type=Path, help="raw manifest (check, import)")
    parser.add_argument("--out", type=Path, help="new private file (check, report)")
    parser.add_argument("--results-digest", help="printed by check (import)")
    parser.add_argument("--verified-by", help="who compared the results (import)")
    args = parser.parse_args(argv)
    for name in sorted({item for names in _OPTIONS.values() for item in names}):
        if (getattr(args, name) is not None) != (name in _OPTIONS[args.stage]):
            parser.error(f"{args.stage} takes exactly --pool-root and " + ", ".join(
                "--" + item.replace("_", "-") for item in _OPTIONS[args.stage]))
    try:
        root = require_pool_root(args.pool_root)
        if args.stage == "log":
            summary = log_predictions(root, args.matches)
        elif args.stage == "report":
            summary = write_report(root, args.out)
        else:
            policy = load_policy(POLICY)
            dataset = build(read_manifest(args.manifest), args.raw_root).dataset
            if args.stage == "check":
                summary = check_results(root, dataset, policy, args.out)
            else:
                summary = import_results(root, dataset, policy, verified_by=args.verified_by,
                                         results_digest=args.results_digest)
    except (*REFUSALS, DatasetRefused) as error:
        print(error, file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
