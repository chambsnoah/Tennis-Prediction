"""Log the released model's predictions, import results and monitor it, privately (#97, #111).

``python -m web_interface.monitoring_run STAGE --pool-root P ...`` has four stages:

``log``
    predicts the matches listed in ``--matches`` with the registry's active
    model and records each one before its match starts. The operator writes that
    file; nothing here fetches a draw. A match that has started and a model file
    other than the promoted one are refused, and nothing is written. Only a
    started match that an earlier model predicted is skipped instead.
``check``
    reads results from an enwiki dataset and writes the new ones to the private
    file ``--out`` for a person to compare with the articles, with the results
    the ingestion had to leave out. It imports nothing and prints a
    ``results_digest`` that binds the results, which ones are new and what was
    left out.
``import``
    reads the same results again and refuses unless they have that
    ``--results-digest``; then stores them as verified by ``--verified-by``,
    with how many results of each draw could not be read.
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
so a match is named by its event and its two players instead.

**Scope.** Every main-draw match the dataset covers counts, not only the pool's
events (owner, #97): all results are imported from the first logged event's
start date on, so a match nobody predicted lowers coverage. The dataset is the
policy's pinned dump or a newer monthly one, which the policy admits for this
use only (``source_policy.monitoring_policy``).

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
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
import json
import math
import os
import re
from pathlib import Path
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
from tennis_api.ingestion.draw_adapter import TWO_WEEK_PLACES, AdapterProblem
from tennis_api.model_registry import ModelRegistry
from tennis_api.models.canonical import (
    Event,
    EventId,
    Match,
    MatchId,
    PlayerId,
    PredictionContext,
    Provenance,
    Surface,
    Tour,
)
from tennis_api.monitoring import MatchOutcome, PredictionLog, PredictionRecord, monitor
from tennis_api.source_policy import MonitoringDumpRefused, load_policy, monitoring_policy
from web_interface.artifacts import DIRECTORY, sha256
from web_interface.history import MONITORING_BYTES, MONITORING_FILE, LeftOut, MonitoringInputs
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

JOURNAL = "predictions.jsonl"
JOURNAL_BYTES = MONITORING_BYTES
MATCHES_BYTES = 1024 * 1024
# Kept free in monitoring.json, so a full log never blocks a release or rollback.
STATE_BYTES = MONITORING_BYTES - 1024 * 1024
_GENESIS = "0" * 64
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
    versions: tuple[Event, ...]
    """Every logged event as it was predicted each time, in order."""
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
    versions: list[Event] = []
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
            versions.append(event)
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
    return Journal(data, tip, {event.event_id: event for event in versions}, tuple(versions),
                   tuple(records))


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


def _fields(item: Any, names: set[str], where: str) -> dict[str, Any]:
    if not isinstance(item, dict) or set(item) != names:
        raise ValueError(f"{where} needs exactly {', '.join(sorted(names))}")
    return item


def _page(value: object, where: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"{where} needs the page ID of a Wikipedia article, a whole number")
    return value


def _event(item: Mapping[str, Any], where: str, now: datetime) -> Event:
    """The event as the ingestion will build it from the same schedule facts."""
    places = item["places"]
    if type(places) is not int or not 2 <= places <= 128:
        raise ValueError(f"{where} needs places, the size of its draw")
    start = date.fromisoformat(item["start_date"])
    # Schedule facts count as known the day before the start (source policy).
    known = min(now - timedelta(microseconds=1),
                datetime.combine(start - _DAY, time.min, tzinfo=timezone.utc))
    return Event(
        event_id=EventId(f"enwiki-draw:{_page(item['page_id'], where)}"), name=item["name"],
        tour=Tour.ATP, start_date=start,
        end_date=start + timedelta(days=13 if places >= TWO_WEEK_PLACES else 6),
        surface=Surface(item["surface"]),
        best_of=5 if "grand slam" in item["level"].lower() else 3,
        round_count=math.ceil(math.log2(places)), level=item["level"],
        provenance=Provenance(source="operator", source_version="1", source_record_id=None,
                              observed_at=None, available_at=known, ingested_at=now))


def _fixture(item: Any, event: Event, where: str) -> Fixture:
    found = _fields(item, {"players", "round_number", "starts_at"}, where)
    pages = sorted(f"enwiki:{_page(page, where)}" for page in found["players"])
    if len(set(pages)) != 2 or len(pages) != 2:
        raise ValueError(f"{where} needs two different players")
    number = found["round_number"]
    if type(number) is not int or not 1 <= number <= event.round_count:
        raise ValueError(f"{where} needs a round_number from 1 to {event.round_count}")
    # The source has no bracket for group matches, and the final may pair the same two again.
    if "finals" in event.level.lower() and number < event.round_count - 1:
        raise ValueError(f"{where} is a group match, whose result cannot be matched; list only "
                         "the semifinals and the final")
    starts_at = datetime.fromisoformat(found["starts_at"])
    if starts_at.utcoffset() is None:
        raise ValueError(f"{where} needs a time zone in starts_at")
    # A day of slack at each end: local play can fall on the next or previous UTC date.
    if not (event.start_date - _DAY <= starts_at.astimezone(timezone.utc).date()
            <= event.end_date + _DAY):
        raise ValueError(f"{where} starts outside its event's dates")
    return Fixture((PlayerId(pages[0]), PlayerId(pages[1])), number, starts_at)


def read_matches(path: Path, now: datetime) -> list[tuple[Event, list[Fixture]]]:
    """The listed events and matches, each match's players in ID order."""
    try:
        with path.open("rb") as stream:
            data = stream.read(MATCHES_BYTES + 1)
        if len(data) > MATCHES_BYTES:
            raise ValueError("the file is too large")
        document = _fields(json.loads(data), {"schema_version", "events"}, "the file")
        if document["schema_version"] != 1:
            raise ValueError("schema_version must be 1")
        listed = []
        for number, item in enumerate(document["events"], start=1):
            where = f"event {number}"
            _fields(item, {"page_id", "name", "start_date", "surface", "level", "places",
                           "matches"}, where)
            event = _event(item, where, now)
            fixtures = [_fixture(match, event, f"{where} match {place}")
                        for place, match in enumerate(item["matches"], start=1)]
            if not fixtures or len({fixture.players for fixture in fixtures}) != len(fixtures):
                raise ValueError(f"{where} needs at least one match, and each pair once")
            listed.append((event, fixtures))
        if not listed or len({event.event_id for event, _ in listed}) != len(listed):
            raise ValueError("list at least one event, and each event once")
        return listed
    except (OSError, KeyError, TypeError, AttributeError, OverflowError) as error:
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


def _late(new: list[tuple[Event, list[Fixture]]], now: datetime, advice: str) -> None:
    late = sum(fixture.starts_at <= now for _, fixtures in new for fixture in fixtures)
    if late:
        raise MonitoringRefused(f"{late} listed match(es) have already started; {advice}. "
                                "Nothing was recorded")


def _predict(model: StoredModel, event: Event, fixture: Fixture, now: datetime) -> PredictionRecord:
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
    """Record the active model's predictions; a match already logged is left alone,
    and so is one that an earlier model predicted and that has started since."""
    with _locked(root):
        now = clock()
        listed = read_matches(matches, now)
        document, inputs = read_monitoring(root)
        journal = read_journal(root)
        log, restored = reconcile(inputs, journal)
        model = active_model(root, inputs.registry, now)
        version = model.provider.model_version
        logged = {record.key for record in log.predictions}
        predicted = {record.match_id for record in log.predictions}
        new = [(event, [item for item in fixtures
                        if (match_id(event.event_id, item.players), version) not in logged])
               for event, fixtures in listed]
        unlogged = sum(len(fixtures) for _, fixtures in new)
        # After a model change, a match the earlier model predicted may have started.
        new = [(event, [item for item in fixtures if item.starts_at > now
                        or match_id(event.event_id, item.players) not in predicted])
               for event, fixtures in new]
        new = [(event, fixtures) for event, fixtures in new if fixtures]
        _late(new, now, "remove them from the file")
        tip, data, records = journal.tip, journal.data, []
        try:
            for event, fixtures in new:
                made = [_predict(model, event, item, now) for item in fixtures]
                line = _line(event, [(item.starts_at, record)
                                     for item, record in zip(fixtures, made)], tip)
                tip = json.loads(line)["chain"]
                data += line
                records += made
            log = log.record(*records)
        except PredictionUnavailable as error:
            raise MonitoringRefused(f"the model declined a listed match: {error.reason}") from None
        except ValueError as error:
            raise MonitoringRefused(f"a listed match cannot be predicted: {error}") from None
        monitoring = monitoring_file(document, predictions=log.to_dict())
        if records:
            _require_size(JOURNAL, data, JOURNAL_BYTES)
            _require_size(MONITORING_FILE, monitoring, STATE_BYTES)
            # Predicting took time.
            _late(new, clock(), "run the command again, without those that no model predicted")
            _replace(root / JOURNAL, data, JOURNAL_BYTES)
        if records or restored:
            _replace(root / MONITORING_FILE, monitoring, STATE_BYTES)
    return {
        "stage": "log",
        "model_version": version,
        "events": len(listed),
        "logged": len(records),
        "already_logged": sum(len(fixtures) for _, fixtures in listed) - unlogged,
        "started_with_earlier_model": unlogged - len(records),
        "restored": restored,
        "with_missing_inputs": sum(bool(r.prediction.coverage.missing) for r in records),
        "predictions": len(log.predictions),
        "journal_tip": tip,
    }


# --- check and import ---------------------------------------------------------------------


@dataclass(frozen=True)
class Results:
    """The dataset's results since monitoring began, and how they fit the log."""

    outcomes: tuple[MatchOutcome, ...]
    matches: Mapping[str, Match]
    new: frozenset[str]
    conflicts: tuple[str, ...]
    differences: tuple[str, ...]
    absent: tuple[str, ...]
    """Logged events that were over before the dump but are not in the dataset."""
    omitted: tuple[AdapterProblem, ...]
    """What the ingestion left out of the finished draws in scope, and why."""
    undated: tuple[AdapterProblem, ...]
    """Draws of the dump's own year left out whole: without dates, they may be unfinished."""
    read: frozenset[str]
    """Titles of the draws in the dataset that were over before the dump."""
    counts: Mapping[str, int]

    @property
    def digest(self) -> str:
        """Of what the check file shows, so an import cannot add a result it did not list."""
        return digest_json({
            "outcomes": [outcome.to_dict() for outcome in self.outcomes],
            "new": sorted(self.new), "conflicts": list(self.conflicts),
            "differences": list(self.differences), "absent": list(self.absent),
            "omitted": [asdict(problem) for problem in self.omitted],
            "undated": [asdict(problem) for problem in self.undated]})


def _require_admitted(dataset: EvaluationDataset, policy: Mapping[str, Any], today: date) -> date:
    """The dump's date, if the policy admits it: the pinned one or, for this use
    only, a newer monthly one."""
    stamp = dataset.source_version.removeprefix("enwiki-")
    try:
        if not stamp.isdecimal() or len(stamp) != 8 or stamp == dataset.source_version:
            raise ValueError
        dumped = datetime.strptime(stamp, "%Y%m%d").date()
    except ValueError:
        raise MonitoringRefused("results are read only from a dated enwiki dump") from None
    source = policy.get("source")
    pinned = source.get("revision") if isinstance(source, Mapping) else None
    if dataset.source_version != pinned:
        policy = monitoring_policy(policy, dataset.source_version, today)
    require_data_permission(dataset, policy, today)
    return dumped


def _left_out(problems: tuple[AdapterProblem, ...], events: Mapping[str, Event],
              finished: set[str], since: date, dumped: date,
              ) -> tuple[tuple[AdapterProblem, ...], tuple[AdapterProblem, ...]]:
    """The problems of finished draws in scope, and those of draws that cannot be dated."""
    omitted, undated = [], []
    for problem in problems:
        known = [key for key, event in events.items() if event.name == problem.draw_title]
        if known:
            if any(key in finished for key in known):
                omitted.append(problem)
            continue
        # A draw left out whole has no event or dates; its title names the year.
        found = re.search(r"\d{4}", problem.draw_title)
        year = None if found is None else int(found.group())
        if year is None or year >= max(since.year, dumped.year):
            undated.append(problem)
        elif year >= since.year:
            omitted.append(problem)
    return tuple(omitted), tuple(undated)


def find_results(dataset: EvaluationDataset, policy: Mapping[str, Any], log: PredictionLog,
                 journal: Journal, today: date,
                 problems: tuple[AdapterProblem, ...] = ()) -> Results:
    """Every result since the first logged event, of events over before the dump."""
    dumped = _require_admitted(dataset, policy, today)
    if not journal.records:
        raise MonitoringRefused("no prediction has been logged")
    events: dict[str, Event] = {event.event_id: event for event in dataset.events}
    since = min(event.start_date for event in journal.versions)
    in_scope = {key for key, event in events.items()
                if key in journal.events or event.start_date >= since}
    # An event still running at the dump has a half-filled draw; a later dump has it all.
    finished = {key for key in in_scope if events[key].end_date < dumped}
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
    # Every version that was predicted from, not only the last one entered.
    differences = sorted({
        f"{event.event_id}.{fact}" for event in journal.versions if event.event_id in finished
        for fact in _EVENT_FACTS if getattr(event, fact) != getattr(events[event.event_id], fact)})
    absent = tuple(sorted(key for key, event in journal.events.items()
                          if key not in events and event.end_date < dumped))
    omitted, undated = _left_out(problems, events, finished, since, dumped)
    # Two models may have predicted one match, each with the round entered then.
    labels = {(str(record.match_id), dict(record.cohorts)["round"])
              for record in log.predictions if record.event_id in finished}
    predicted = {name for name, _ in labels}
    differences = sorted({*differences, *(
        f"{name}.round" for name, label in labels if name in matches and label != _round_label(
            matches[name].round_number, events[matches[name].event_id].round_count))})
    return Results(
        outcomes=tuple(outcomes), matches=matches, new=frozenset(new),
        conflicts=tuple(conflicts), differences=tuple(differences), absent=absent, omitted=omitted,
        undated=undated,
        read=frozenset(event.name for event in events.values() if event.end_date < dumped),
        counts={
            "events": len(finished),
            "events_not_in_dataset": len(absent),
            "events_not_finished": len(in_scope) - len(finished) + sum(
                key not in events and key not in absent for key in journal.events),
            "events_without_prediction": len(finished - set(journal.events)),
            "omitted_by_ingestion": len(omitted),
            "omitted_without_dates": len(undated),
            "results": len(outcomes),
            "new_results": len(new),
            "conflicts": len(conflicts),
            "differences": len(differences),
            "predicted_without_result": sum(name not in matches for name in predicted),
            "results_without_prediction": sum(name not in predicted for name in matches),
        })


def _merge_left_out(saved: LeftOut | None, results: Results) -> LeftOut:
    """What is left out after this import. A draw it covers replaces what was saved for
    that draw, so nothing counts twice; a draw it does not have keeps its count."""
    settled = results.read | {problem.draw_title
                              for problem in (*results.omitted, *results.undated)}

    def merged(before: Mapping[str, int], problems: tuple[AdapterProblem, ...]) -> dict[str, int]:
        kept = {title: count for title, count in before.items() if title not in settled}
        return {**kept, **Counter(problem.draw_title for problem in problems)}

    return LeftOut(
        merged({} if saved is None else saved.omitted_by_ingestion, results.omitted),
        merged({} if saved is None else saved.omitted_without_dates, results.undated))


def _new_private_file(path: Path, root: Path) -> Path:
    resolved = require_private_output(path)
    if resolved.is_relative_to(root.resolve()):
        raise MonitoringRefused(f"{path} is inside the pool directory; choose another folder")
    if resolved.exists() or not resolved.parent.is_dir():
        raise MonitoringRefused(f"{path} must be a new file in an existing folder")
    return resolved


def _publish(out: Path, data: bytes) -> None:
    """Write a new file whole; one that appeared meanwhile is kept, not replaced."""
    staged = out.with_name(f".{out.name}.{os.getpid()}.part")
    _replace(staged, data, MONITORING_BYTES)
    try:
        os.link(staged, out)
    except FileExistsError:
        raise MonitoringRefused(f"{out.name} must be a new file") from None
    finally:
        staged.unlink()


def _state(root: Path) -> tuple[dict[str, Any], MonitoringInputs, Journal, PredictionLog, int]:
    document, inputs = read_monitoring(root)
    journal = read_journal(root)
    log, restored = reconcile(inputs, journal)
    return document, inputs, journal, log, restored


def check_results(root: Path, dataset: EvaluationDataset, policy: Mapping[str, Any], out: Path,
                  clock: Clock = _now, problems: tuple[AdapterProblem, ...] = (),
                  ) -> dict[str, Any]:
    """Write the results a person must verify; the pool directory is not changed."""
    out = _new_private_file(out, root)
    with _locked(root):
        _, _, journal, log, _ = _state(root)
    results = find_results(dataset, policy, log, journal, clock().date(), problems)
    predicted = {record.match_id for record in log.predictions}
    rows = []
    for name, match in sorted(results.matches.items()):
        if name not in results.new and name not in results.conflicts:
            continue  # verified when it was imported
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
            "conflict": name in results.conflicts,
            "predicted": name in predicted,
        })
    data = _pretty({"schema_version": 1, "results_digest": results.digest,
                    "dataset_digest": dataset.digest, "source_version": dataset.source_version,
                    "conflicts": list(results.conflicts),
                    "differences": list(results.differences),
                    "events_not_in_dataset": list(results.absent),
                    "omitted_by_ingestion": [asdict(problem) for problem in results.omitted],
                    "omitted_without_dates": [asdict(problem) for problem in results.undated],
                    "results": rows})
    _publish(out, data)
    return {"stage": "check", "results_digest": results.digest, "dataset_digest": dataset.digest,
            "source_version": dataset.source_version, "file": out.name, **results.counts}


def import_results(root: Path, dataset: EvaluationDataset, policy: Mapping[str, Any], *,
                   results_digest: str, verified_by: str, clock: Clock = _now,
                   problems: tuple[AdapterProblem, ...] = ()) -> dict[str, Any]:
    """Store the results a named person verified; recorded predictions stay as they are."""
    verifier = verified_by.strip()
    if not verifier:
        raise MonitoringRefused("the person who checked the results (--verified-by) is required")
    with _locked(root):
        document, inputs, journal, log, restored = _state(root)
        now = clock()
        results = find_results(dataset, policy, log, journal, now.date(), problems)
        if results.digest != results_digest:
            raise MonitoringRefused("these are not the results that were checked; run check again")
        if results.conflicts:
            raise MonitoringRefused(
                f"{len(results.conflicts)} result(s) differ from those already recorded, or were "
                f"recorded without verification; the check file lists them. Remove the wrong ones "
                f"from predictions.outcomes in {MONITORING_FILE}, then check and import again")
        new = tuple(replace(outcome, verified_by=verifier) for outcome in results.outcomes
                    if outcome.match_id in results.new)
        try:
            done = log.import_outcomes(new, at=now)
        except ValueError as error:
            raise MonitoringRefused(str(error)) from None
        left_out = _merge_left_out(inputs.left_out, results)
        if done.accepted or restored or left_out != inputs.left_out:
            _replace(root / MONITORING_FILE,
                     monitoring_file(document, predictions=done.log.to_dict(),
                                     left_out=asdict(left_out)), STATE_BYTES)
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
    out = _new_private_file(out, root)
    with _locked(root):
        now = clock()
        _, inputs, journal, log, restored = _state(root)
    version = inputs.registry.active(now)
    if version is None:
        raise MonitoringRefused("no model is promoted; there is nothing to monitor")
    reference = inputs.registry.reference(version, now)
    report = monitor(
        log, now=now, model_version=version, thresholds=inputs.thresholds, policy=inputs.policy,
        reference_log_loss=None if reference is None else reference.log_loss,
        baseline=inputs.baseline, sources=inputs.sources, ownership=inputs.ownership,
        active_since=inputs.registry.active_since(now))
    lineage = {
        "model_version": version,
        "registry_digest": inputs.registry.digest,
        "journal_tip": journal.tip,
        "log_digest": log.digest,
        "predictions": len(log.predictions),
        "outcomes": len(log.outcomes),
        "matches_without_result": len({record.match_id for record in log.predictions}
                                      - {outcome.match_id for outcome in log.outcomes}),
        "missing_from_monitoring_file": restored,
    }
    # Coverage cannot count these results; None means that no import has saved them yet.
    saved = inputs.left_out
    left_out = {
        "omitted_by_ingestion":
            None if saved is None else sum(saved.omitted_by_ingestion.values()),
        "omitted_without_dates":
            None if saved is None else sum(saved.omitted_without_dates.values())}
    content = report.to_dict()
    content["coverage"] = {**content["coverage"], **left_out}
    data = _pretty({"schema_version": 1, "lineage": lineage, "policy": inputs.policy.to_dict(),
                    "report": content})
    _publish(out, data)
    return {"stage": "report", "file": out.name, "report_sha256": sha256(data), **lineage,
            **left_out}


REFUSALS = (MonitoringRefused, MonitoringDumpRefused, ReleaseRefused, PrivateOutputRefused,
            DataGateBlocked)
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
            built = build(read_manifest(args.manifest), args.raw_root)
            dataset = built.dataset
            if args.stage == "check":
                summary = check_results(root, dataset, policy, args.out, problems=built.problems)
            else:
                summary = import_results(root, dataset, policy, verified_by=args.verified_by,
                                         results_digest=args.results_digest,
                                         problems=built.problems)
    except (*REFUSALS, DatasetRefused) as error:
        print(error, file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
