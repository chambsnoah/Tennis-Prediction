"""Logging, importing and monitoring the promoted model's predictions (#111), on invented data only."""

from __future__ import annotations

import dataclasses
from datetime import date, datetime, timedelta, timezone
import fcntl
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tennis_api.evaluation.data import DataGateBlocked, require_data_permission
from tennis_api.evaluation.elo import (
    OVERALL_MODEL, EloConfig, EloParameters, EloProvider, EloState,
)
from tennis_api.evaluation.enwiki_run import PrivateOutputRefused
from tennis_api.evaluation.release import ReleaseRefused, build_document, encode_document
from tennis_api.ingestion.draw_adapter import AdapterProblem
from tennis_api.ingestion.enwiki_dataset import build
from tennis_api.ingestion.manifest import write_manifest
from tennis_api.model_registry import ChronologicalEvidence, ModelCandidate, ModelRegistry
from tennis_api.models.canonical import (
    EventId, Match, MatchId, MatchStatus, PlayerId, Provenance, Surface, Tour,
)
from tennis_api.source_policy import MonitoringDumpRefused
from web_interface import monitoring_run as command
from web_interface.artifacts import RELEASED_KIND, sha256
from web_interface.history import load_monitoring
from web_interface.monitoring_run import (
    MonitoringRefused, check_results, import_results, log_predictions, main, write_report,
)
from web_interface.release import LOCK, _locked, rollback

from test_enwiki_dataset import PAGES, POLICY, _raw

UTC = timezone.utc
REPOSITORY = Path(__file__).resolve().parents[1]
STATE = datetime(2025, 12, 31, tzinfo=UTC)
PROMOTED = datetime(2026, 1, 2, tzinfo=UTC)
BEFORE = datetime(2026, 1, 4, 12, tzinfo=UTC)  # the invented event starts on 2026-01-05
IMPORTED = datetime(2026, 12, 15, tzinfo=UTC)
METRICS = {"log_loss", "brier", "ece", "accuracy", "winner", "warnings"}


def provenance(day: datetime, key: str) -> Provenance:
    return Provenance(source="synthetic", source_version="v1", source_record_id=key,
                      observed_at=day, available_at=day, ingested_at=day)


def model_file(k: float = 32.0) -> tuple[str, bytes]:
    """A small Elo model that has seen three invented 2025 results."""
    day = datetime(2025, 6, 1, tzinfo=UTC)
    state = EloState(EloConfig(), k, None, False)
    state.apply([
        Match(match_id=MatchId(f"synthetic:m{number}"), event_id=EventId("synthetic:e1"),
              tour=Tour.ATP, player1_id=PlayerId(f"enwiki:{winner}"),
              player2_id=PlayerId(f"enwiki:{loser}"), surface=Surface.HARD, best_of=3,
              round_number=1, occurred_at=day, status=MatchStatus.COMPLETED,
              winner_id=PlayerId(f"enwiki:{winner}"), score=None,
              provenance=provenance(day + timedelta(days=1), f"m{number}"))
        for number, (winner, loser) in enumerate([(10, 11), (13, 12), (10, 13)])])
    parameters = EloParameters(
        k=k, half_life_days=None, shrinkage=16.0, slope_bo3=1.0, slope_bo5=1.0,
        format_effect=False, format_decision="invented", tuned=True, tuning_rows=3,
        tuning_log_loss=0.6)
    provider = EloProvider(state, parameters, model=OVERALL_MODEL, fold="invented", as_of=STATE,
                           training_rows=3)
    released = SimpleNamespace(name="elo", provider=provider, state_as_of=STATE)
    return provider.model_version, encode_document(build_document(released, "test"))


def promote(root: Path, k: float = 32.0, at: datetime = PROMOTED) -> str:
    version, data = model_file(k)
    digest = sha256(data)
    folder = root / "artifacts"
    folder.mkdir(mode=0o700, exist_ok=True)
    name = f"elo-{digest[:12]}"
    (folder / f"{name}.json").write_bytes(data)
    manifest = folder / "manifest.json"
    entries = json.loads(manifest.read_text())["artifacts"] if manifest.exists() else []
    manifest.write_text(json.dumps({"schema_version": 1, "artifacts": [*entries, {
        "name": name, "file": f"{name}.json", "kind": RELEASED_KIND, "sha256": digest,
        "bytes": len(data)}]}))
    path = root / "monitoring.json"
    document = json.loads(path.read_text())
    registry = ModelRegistry.from_dict(document.get("registry", {"schema_version": 1}))
    registry = registry.register(ModelCandidate(
        model_version=version, artifact_sha256=digest, trained_through=datetime(2024, 12, 31, tzinfo=UTC),
        training_data_digest="d" * 64, training_inputs_verified=True, code_version="test",
    ), at=at, actor="fixture-owner").record_evaluation(version, ChronologicalEvidence(
        evaluation_digest="e" * 64, registration_digest="f" * 64, kind="holdout_run",
        test_start=datetime(2025, 1, 1, tzinfo=UTC), test_end=datetime(2025, 12, 1, tzinfo=UTC),
        matches=100, log_loss=0.6, brier=0.2, baseline="elo", baseline_log_loss=0.6,
        thresholds_passed=True, holdout_contaminated=False,
    ), at=at, actor="fixture-owner").promote(version, at=at, approved_by="fixture-owner",
                                             reason="Invented.")
    path.write_text(json.dumps({**document, "registry": registry.to_dict()}))
    return version


@pytest.fixture
def pool(tmp_path):
    root = tmp_path / "pool"
    root.mkdir(mode=0o700)
    (root / "monitoring.json").write_text(json.dumps(
        {"schema_version": 1, "policy": {"schema_version": 1, "window": 77},
         "thresholds": {"min_cohort_matches": 2}}))
    return root


def item(first=10, second=11, round_number=1, starts_at="2026-01-05T10:00:00+00:00", **changes):
    return {"players": [first, second], "round_number": round_number, "starts_at": starts_at, **changes}


EVENT = {"page_id": 2, "name": "Invented Open", "start_date": "2026-01-05", "surface": "hard",
         "level": "ATP 250", "places": 4}
FIRST_ROUND = (item(), item(13, 12))
FINAL = item(10, 13, 2, "2026-01-11T13:00:00+00:00")


@pytest.fixture
def matches(tmp_path):
    def write(*items, **changes) -> Path:
        path = tmp_path / "matches.json"
        path.write_text(json.dumps({"schema_version": 1, "events": [{**EVENT, **changes,
                                                                     "matches": list(items)}]}))
        return path
    return write


@pytest.fixture
def raw(tmp_path):
    folder = tmp_path / "raw"
    folder.mkdir()
    return _raw(folder, PAGES)


@pytest.fixture
def dataset(raw):
    root, manifest = raw
    return build(manifest, root).dataset


def at(moment: datetime):
    return lambda: moment


def files(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes() for path in sorted(root.rglob("*"))
            if path.is_file() and path.name != LOCK}


def keys(value) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {key for inner in value.values() for key in keys(inner)}
    return {key for inner in value for key in keys(inner)} if isinstance(value, list) else set()


def imported(pool, dataset, out: Path, **overrides):
    digest = check_results(pool, dataset, POLICY, out, at(IMPORTED))["results_digest"]
    return import_results(pool, dataset, POLICY, clock=at(IMPORTED), **{
        "results_digest": digest, "verified_by": "fixture-reviewer", **overrides})


# --- log -------------------------------------------------------------------------------


def test_the_whole_procedure_keeps_the_rest_of_monitoring_json(pool, matches, dataset, tmp_path):
    version = promote(pool)
    before = json.loads((pool / "monitoring.json").read_text())
    summary = log_predictions(pool, matches(*FIRST_ROUND), at(BEFORE))
    assert (summary["logged"], summary["model_version"]) == (2, version)
    final = log_predictions(pool, matches(*FIRST_ROUND, FINAL),
                            at(datetime(2026, 1, 10, 20, tzinfo=UTC)))
    assert (final["logged"], final["already_logged"], final["predictions"]) == (1, 2, 3)

    checked = check_results(pool, dataset, POLICY, tmp_path / "check.json", at(IMPORTED))
    assert (checked["new_results"], checked["differences"], checked["conflicts"]) == (3, 0, 0)
    rows = json.loads((tmp_path / "check.json").read_text())["results"]
    assert {row["article"] for row in rows} == {
        "https://en.wikipedia.org/w/index.php?curid=2&oldid=20"}
    assert (tmp_path / "check.json").stat().st_mode & 0o077 == 0
    assert not load_monitoring(pool).log.outcomes  # check imports nothing
    done = import_results(pool, dataset, POLICY, results_digest=checked["results_digest"],
                          verified_by=" fixture-reviewer ", clock=at(IMPORTED))
    assert (done["imported"], done["quarantined"], done["predicted_without_result"]) == (3, {}, 0)
    log = load_monitoring(pool).log
    assert {outcome.verified_by for outcome in log.outcomes} == {"fixture-reviewer"}
    assert len(log.scored(version)) == 3

    reported = write_report(pool, tmp_path / "report.json", at(IMPORTED))
    document = json.loads((tmp_path / "report.json").read_text())
    report = document["report"]
    assert report["reference_log_loss"] == 0.6 and report["coverage"]["rate"] == 1.0
    assert report["cohorts"][0]["summary"]["matches"] == 3
    assert {(c["cohort"]["key"], c["cohort"]["value"]) for c in report["cohorts"]} >= {
        ("surface", "hard"), ("format", "best_of_3"), ("level", "ATP 250"), ("round", "final")}
    for printed in (summary, final, checked, done, reported):
        assert not keys(printed) & METRICS
    after = json.loads((pool / "monitoring.json").read_text())
    assert after.pop("left_out") == {"omitted_by_ingestion": {}, "omitted_without_dates": {}}
    assert {k: v for k, v in after.items() if k != "predictions"} == before


def test_an_event_is_predicted_at_its_start_as_in_the_evaluation(pool, matches):
    promote(pool)
    log_predictions(pool, matches(item()), at(BEFORE))
    log_predictions(pool, matches(FINAL), at(datetime(2026, 1, 10, tzinfo=UTC)))
    first, final = load_monitoring(pool).log.predictions
    assert first.prediction.cutoff == first.recorded_at == BEFORE
    assert final.prediction.cutoff == datetime(2026, 1, 5, tzinfo=UTC) < final.recorded_at


@pytest.mark.parametrize("items, reason", [
    ([item(starts_at="2026-01-04T12:00:00+00:00")], "already started"),
    ([item(), item(13, 12, starts_at="2026-01-04T11:00:00+00:00")], "already started"),
    ([item(starts_at="2026-02-20T11:00:00+00:00")], "outside its event's dates"),
    ([item(starts_at="2026-01-05T11:00:00")], "time zone"),
    ([item(round_number=3)], "round_number from 1 to 2"),
    ([item(second=10)], "two different"),
    ([item(players=[10, 11, 12])], "two different"),
    ([item(first="10")], "page ID"),
    ([item(), item(11, 10)], "each pair once"),
    ([item(extra=1)], "needs exactly players"),
    ([], "at least one match"),
])
def test_unusable_matches_are_refused_and_nothing_is_written(pool, matches, items, reason):
    promote(pool)
    before = files(pool)
    with pytest.raises(MonitoringRefused, match=reason):
        log_predictions(pool, matches(*items), at(BEFORE))
    assert files(pool) == before


def test_a_match_that_starts_while_the_model_loads_is_refused(pool, matches):
    promote(pool)
    before = files(pool)
    times = iter([BEFORE, datetime(2026, 1, 5, 10, tzinfo=UTC)])
    with pytest.raises(MonitoringRefused, match="already started"):
        log_predictions(pool, matches(item()), lambda: next(times))
    assert files(pool) == before


@pytest.mark.parametrize("changes, reason", [
    ({"page_id": "2"}, "page ID"), ({"places": 0}, "places"), ({"surface": "ice"}, "ice"),
    ({"start_date": "soon"}, "soon"), ({"level": None}, "AttributeError"), ({"more": 1}, "exactly"),
])
def test_unusable_event_facts_are_refused(pool, matches, changes, reason):
    promote(pool)
    with pytest.raises(MonitoringRefused, match=reason):
        log_predictions(pool, matches(item(), **changes), at(BEFORE))


def test_several_events_are_logged_together_or_not_at_all(pool, tmp_path):
    promote(pool)
    path = tmp_path / "matches.json"

    def write(second_start: str) -> None:
        path.write_text(json.dumps({"schema_version": 1, "events": [
            {**EVENT, "matches": [item()]},
            {**EVENT, "page_id": 3, "name": "Invented Slam", "level": "Grand Slam", "places": 128,
             "surface": "clay", "matches": [item(starts_at=second_start)]}]}))

    write("2026-01-04T10:00:00+00:00")
    before = files(pool)
    with pytest.raises(MonitoringRefused, match="1 listed match"):
        log_predictions(pool, path, at(BEFORE))
    assert files(pool) == before
    write("2026-01-17T10:00:00+00:00")
    assert log_predictions(pool, path, at(BEFORE))["logged"] == 2
    slam = command.read_journal(pool).events["enwiki-draw:3"]
    assert (slam.end_date, slam.best_of, slam.round_count) == (date(2026, 1, 18), 5, 7)
    log = load_monitoring(pool).log
    assert dict(log.predictions[1].cohorts) == {
        "surface": "clay", "format": "best_of_5", "level": "Grand Slam", "round": "round_of_128"}


def test_group_matches_of_the_season_finals_are_refused(pool, matches):
    promote(pool)
    finals = {"level": "ATP Finals", "places": 8}
    with pytest.raises(MonitoringRefused, match="group match"):
        log_predictions(pool, matches(item(round_number=1), **finals), at(BEFORE))
    assert log_predictions(pool, matches(item(round_number=2), **finals), at(BEFORE))["logged"] == 1


def test_a_full_log_leaves_room_for_a_rollback(pool, matches, monkeypatch):
    promote(pool)
    before = files(pool)
    monkeypatch.setattr(command, "STATE_BYTES", len(before["monitoring.json"]))
    with pytest.raises(ReleaseRefused, match="exceed"):
        log_predictions(pool, matches(item()), at(BEFORE))
    assert files(pool) == before  # the journal did not get ahead either
    assert command.STATE_BYTES < command.MONITORING_BYTES


def test_only_the_promoted_model_may_predict(pool, matches):
    with pytest.raises(MonitoringRefused, match="no model is promoted"):
        log_predictions(pool, matches(item()), at(BEFORE))
    promote(pool)
    (path,) = (pool / "artifacts").glob("elo-*.json")
    original = path.read_bytes()
    path.write_bytes(original.replace(b'"test"', b'"tesT"'))
    with pytest.raises(MonitoringRefused, match="missing or changed"):
        log_predictions(pool, matches(item()), at(BEFORE))
    path.write_bytes(original)
    # A newer promotion: the new model predicts, and the old one's record stays valid.
    log_predictions(pool, matches(item()), at(BEFORE))
    newer = promote(pool, k=24.0, at=BEFORE + timedelta(hours=1))
    summary = log_predictions(pool, matches(item()), at(BEFORE + timedelta(hours=2)))
    assert (summary["model_version"], summary["logged"], summary["predictions"]) == (newer, 1, 2)


def test_after_a_model_change_a_started_match_already_predicted_is_skipped(pool, matches):
    promote(pool)
    later = item(13, 12, starts_at="2026-01-05T15:00:00+00:00")
    log_predictions(pool, matches(item()), at(BEFORE))
    newer = promote(pool, k=24.0, at=BEFORE + timedelta(hours=1))
    started = datetime(2026, 1, 5, 10, tzinfo=UTC)  # exactly when the first match starts
    before = files(pool)
    # Nobody predicted this other started match, so the whole file is still refused.
    unpredicted = item(13, 12, starts_at="2026-01-05T09:00:00+00:00")
    with pytest.raises(MonitoringRefused, match="1 listed match.*remove them"):
        log_predictions(pool, matches(item(), unpredicted), at(started))
    assert files(pool) == before
    only = log_predictions(pool, matches(item()), at(started))
    assert (only["logged"], only["already_logged"], only["started_with_earlier_model"]) == (0, 0, 1)
    assert files(pool) == before
    summary = log_predictions(pool, matches(item(), later), at(started))
    assert (summary["logged"], summary["started_with_earlier_model"]) == (1, 1)
    old, new = load_monitoring(pool).log.predictions
    assert old.match_id != new.match_id and new.prediction.model_version == newer
    again = log_predictions(pool, matches(item(), later), at(started))
    assert (again["already_logged"], again["started_with_earlier_model"]) == (1, 1)


def test_a_match_an_earlier_model_predicted_that_starts_meanwhile_is_not_recorded(pool, matches):
    promote(pool)
    log_predictions(pool, matches(item()), at(BEFORE))
    promote(pool, k=24.0, at=BEFORE + timedelta(hours=1))
    before = files(pool)
    started = datetime(2026, 1, 5, 10, tzinfo=UTC)
    times = iter([started - timedelta(seconds=1), started])
    with pytest.raises(MonitoringRefused, match="already started; run the command again"):
        log_predictions(pool, matches(item()), lambda: next(times))
    assert files(pool) == before
    assert log_predictions(pool, matches(item()), at(started))["started_with_earlier_model"] == 1


def test_a_prediction_logged_while_a_rollback_waits_stays_valid(pool, matches, tmp_path):
    first = promote(pool)
    (name,) = (path.stem for path in (pool / "artifacts").glob("elo-*.json"))
    promote(pool, k=24.0, at=PROMOTED + timedelta(hours=1))
    log_predictions(pool, matches(item()), at(BEFORE))
    # The command started before that prediction and got the lock after it.
    rollback(pool, name, approved_by="fixture-owner", reason="Invented.",
             now=BEFORE - timedelta(minutes=1), clock=at(BEFORE + timedelta(minutes=1)))
    summary = log_predictions(pool, matches(item()), at(BEFORE + timedelta(hours=1)))
    assert (summary["model_version"], summary["predictions"]) == (first, 2)


# --- the journal -----------------------------------------------------------------------------


def test_a_changed_or_foreign_prediction_is_refused_by_every_stage(pool, matches, dataset, tmp_path):
    promote(pool)
    log_predictions(pool, matches(item()), at(BEFORE))
    path = pool / "monitoring.json"
    document = json.loads(path.read_text())
    record = document["predictions"]["predictions"][0]
    record["prediction"]["player1_win_probability"] = 0.99
    path.write_text(json.dumps(document))
    stages = (
        lambda: log_predictions(pool, matches(item(13, 12)), at(BEFORE)),
        lambda: check_results(pool, dataset, POLICY, tmp_path / "check.json", at(IMPORTED)),
        lambda: import_results(pool, dataset, POLICY, results_digest="x", verified_by="x",
                               clock=at(IMPORTED)),
        lambda: write_report(pool, tmp_path / "report.json", at(IMPORTED)),
    )
    for stage in stages:
        with pytest.raises(MonitoringRefused, match="changed after it was recorded"):
            stage()
    record["match_id"] = "enwiki-draw:2.10.99"
    path.write_text(json.dumps(document))
    with pytest.raises(MonitoringRefused, match="did not record"):
        write_report(pool, tmp_path / "report.json", at(IMPORTED))
    assert not (tmp_path / "check.json").exists() and not (tmp_path / "report.json").exists()


def test_a_changed_journal_is_refused(pool, matches, tmp_path):
    promote(pool)
    log_predictions(pool, matches(item()), at(BEFORE))
    log_predictions(pool, matches(item(13, 12)), at(BEFORE))
    path = pool / command.JOURNAL
    original = path.read_bytes()
    lines = original.splitlines(keepends=True)
    for changed in (original.replace(b"2026-01-05T10", b"2026-01-05T11"), original[:-1],
                    lines[1], lines[1] + lines[0], b"{}\n"):
        path.write_bytes(changed)
        with pytest.raises(MonitoringRefused, match="changed or damaged"):
            write_report(pool, tmp_path / "report.json", at(IMPORTED))


def test_a_lost_prediction_is_restored_as_it_was(pool, matches, monkeypatch):
    promote(pool)
    path = pool / "monitoring.json"
    older = path.read_bytes()
    real = command._replace

    def stop(target, data, limit):
        if target == path:
            raise KeyboardInterrupt
        real(target, data, limit)

    with monkeypatch.context() as patch:
        patch.setattr(command, "_replace", stop)
        with pytest.raises(KeyboardInterrupt):
            log_predictions(pool, matches(item()), at(BEFORE))
    assert path.read_bytes() == older
    # Long after the match: the prediction made in time is restored, not made again.
    summary = log_predictions(pool, matches(item()), at(IMPORTED))
    assert (summary["logged"], summary["restored"]) == (0, 1)
    (record,) = load_monitoring(pool).log.predictions
    assert record.recorded_at == BEFORE


def test_a_model_not_active_at_the_time_is_refused(pool, matches, tmp_path):
    path = pool / "monitoring.json"
    empty = path.read_bytes()
    promote(pool)
    log_predictions(pool, matches(item()), at(BEFORE))
    path.write_bytes(empty)
    promote(pool, k=24.0)
    with pytest.raises(MonitoringRefused, match="does not show as active"):
        write_report(pool, tmp_path / "report.json", at(IMPORTED))


def test_every_write_holds_the_release_lock(pool, matches, dataset, tmp_path, monkeypatch):
    promote(pool)
    real, written = command._replace, []

    def checked(target, data, limit):
        if target.parent == pool:
            with (pool / LOCK).open() as handle, pytest.raises(BlockingIOError):
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            written.append(target.name)
        real(target, data, limit)

    monkeypatch.setattr(command, "_replace", checked)
    log_predictions(pool, matches(item()), at(BEFORE))
    imported(pool, dataset, tmp_path / "check.json")
    assert written == [command.JOURNAL, "monitoring.json", "monitoring.json"]
    with _locked(pool):  # released again
        pass


# --- check and import -------------------------------------------------------------------------


def test_only_the_checked_results_are_imported_and_by_a_named_person(
    pool, matches, dataset, tmp_path
):
    promote(pool)
    log_predictions(pool, matches(item()), at(BEFORE))
    before = files(pool)
    with pytest.raises(MonitoringRefused, match="not the results that were checked"):
        imported(pool, dataset, tmp_path / "a.json", results_digest="0" * 64)
    with pytest.raises(MonitoringRefused, match="--verified-by"):
        imported(pool, dataset, tmp_path / "b.json", verified_by=" ")
    assert files(pool) == before
    done = imported(pool, dataset, tmp_path / "c.json")
    # The whole event is imported, so matches nobody predicted lower the coverage.
    assert (done["imported"], done["results_without_prediction"]) == (3, 2)
    write_report(pool, tmp_path / "report.json", at(IMPORTED))
    report = json.loads((tmp_path / "report.json").read_text())["report"]
    assert report["coverage"]["rate"] == pytest.approx(1 / 3)
    stored = files(pool)
    assert imported(pool, dataset, tmp_path / "d.json")["imported"] == 0
    assert json.loads((tmp_path / "d.json").read_text())["results"] == []  # only new ones
    assert files(pool) == stored


def test_an_import_cannot_add_a_result_the_check_file_did_not_list(
    pool, matches, dataset, tmp_path
):
    promote(pool)
    log_predictions(pool, matches(item()), at(BEFORE))
    path = pool / "monitoring.json"
    older = path.read_bytes()
    imported(pool, dataset, tmp_path / "a.json")
    digest = check_results(pool, dataset, POLICY, tmp_path / "b.json", at(IMPORTED))["results_digest"]
    assert json.loads((tmp_path / "b.json").read_text())["results"] == []
    path.write_bytes(older)  # a backup from before the import
    with pytest.raises(MonitoringRefused, match="not the results that were checked"):
        import_results(pool, dataset, POLICY, results_digest=digest, verified_by="x",
                       clock=at(IMPORTED))
    assert path.read_bytes() == older


def test_results_the_ingestion_left_out_are_shown_and_approved(pool, matches, tmp_path):
    promote(pool)
    log_predictions(pool, matches(FINAL), at(BEFORE))
    folder = tmp_path / "partial"
    folder.mkdir()
    root, manifest = _raw(folder, [page for page in PAGES if page[0] not in (11, 12)])
    built = build(manifest, root)
    old = AdapterProblem("2025 Invented Open – Singles", None, None, None, "no_schedule_row")
    # Without dates, a draw of the dump's year may still be running.
    running = AdapterProblem("2026 Other Open – Singles", None, None, None, "no_schedule_row")
    problems = (*built.problems, old, running)
    checked = check_results(pool, built.dataset, POLICY, tmp_path / "check.json", at(IMPORTED),
                            problems)
    assert (checked["results"], checked["omitted_by_ingestion"]) == (1, 2)
    file = json.loads((tmp_path / "check.json").read_text())
    assert {row["draw_title"] for row in file["omitted_by_ingestion"]} == {
        "2026 Invented Open – Singles"}
    assert [row["draw_title"] for row in file["omitted_without_dates"]] == [running.draw_title]
    # A dump of a later year has the finished draw, so what is still missing is left out.
    newer = dataclasses.replace(built.dataset, source_version="enwiki-20270101")
    later = check_results(pool, newer, POLICY, tmp_path / "later.json",
                          at(datetime(2027, 1, 15, tzinfo=UTC)), problems)
    assert (later["omitted_by_ingestion"], later["omitted_without_dates"]) == (3, 0)
    with pytest.raises(MonitoringRefused, match="not the results that were checked"):
        import_results(pool, built.dataset, POLICY, results_digest=checked["results_digest"],
                       verified_by="x", clock=at(IMPORTED))
    done = import_results(pool, built.dataset, POLICY, results_digest=checked["results_digest"],
                          verified_by="x", clock=at(IMPORTED), problems=problems)
    assert (done["imported"], done["omitted_by_ingestion"]) == (1, 2)


def test_the_report_shows_what_the_imports_could_not_read(pool, matches, dataset, tmp_path):
    promote(pool)
    log_predictions(pool, matches(FINAL), at(BEFORE))
    path = pool / "monitoring.json"
    january = datetime(2027, 1, 15, tzinfo=UTC)
    number = iter(range(100))

    def run(found, problems, when=IMPORTED):
        out = tmp_path / f"check{next(number)}.json"
        digest = check_results(pool, found, POLICY, out, at(when), problems)["results_digest"]
        return import_results(pool, found, POLICY, results_digest=digest, verified_by="x",
                              clock=at(when), problems=problems)

    def shown(when=january):
        out = tmp_path / f"report{next(number)}.json"
        printed = write_report(pool, out, at(when))
        coverage = json.loads(out.read_text())["report"]["coverage"]
        assert "rate" in coverage
        counts = coverage["omitted_by_ingestion"], coverage["omitted_without_dates"]
        assert counts == (printed["omitted_by_ingestion"], printed["omitted_without_dates"])
        return counts

    assert shown() == (None, None)  # a file from before this was saved
    folder = tmp_path / "partial"
    folder.mkdir()
    root, manifest = _raw(folder, [page for page in PAGES if page[0] not in (11, 12)])
    partial = build(manifest, root)
    unread = AdapterProblem("2026 Other Open – Singles", None, None, None, "no_schedule_row")
    problems = (*partial.problems, unread)
    assert run(partial.dataset, problems)["imported"] == 1
    assert shown() == (2, 1)
    stored, written = path.read_bytes(), path.stat()
    assert run(partial.dataset, problems)["imported"] == 0
    assert path.read_bytes() == stored  # the same import again adds nothing
    again = path.stat()  # and does not write the file
    assert (again.st_ino, again.st_mtime_ns) == (written.st_ino, written.st_mtime_ns)
    # The other commands keep the numbers.
    (name,) = (file.stem for file in (pool / "artifacts").glob("elo-*.json"))
    promote(pool, k=24.0, at=IMPORTED)
    log_predictions(pool, matches(item(starts_at="2026-12-21T10:00:00+00:00"), page_id=8,
                                  start_date="2026-12-21"), at(IMPORTED + timedelta(hours=1)))
    rollback(pool, name, approved_by="fixture-owner", reason="Invented.",
             now=IMPORTED + timedelta(hours=2), clock=at(IMPORTED + timedelta(hours=2)))
    assert shown() == (2, 1)
    # A later folder without these draws keeps their counts; with no new result, one
    # that dates the unread draw moves its count instead of adding it twice.
    empty = dataclasses.replace(dataset, events=(), matches=(), source_version="enwiki-20270101")
    assert run(empty, (), january)["imported"] == 0
    assert shown() == (2, 1)
    assert run(empty, (unread,), january)["imported"] == 0
    assert shown() == (3, 0)
    # A later dump that reads the first draw whole clears its count.
    full = dataclasses.replace(dataset, source_version="enwiki-20270101")
    assert run(full, (), january)["imported"] == 2
    assert shown() == (1, 0)


@pytest.mark.parametrize("left_out", [
    None, [], {}, {"omitted_by_ingestion": {}},
    {"omitted_by_ingestion": {"a": 0}, "omitted_without_dates": {}},
    {"omitted_by_ingestion": {}, "omitted_without_dates": {"a": True}},
    {"omitted_by_ingestion": {}, "omitted_without_dates": [], "more": {}},
])
def test_damaged_left_out_counts_are_refused(pool, tmp_path, left_out):
    promote(pool)
    path = pool / "monitoring.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "left_out": left_out}))
    with pytest.raises(ReleaseRefused, match="invalid_monitoring_input"):
        write_report(pool, tmp_path / "report.json", at(IMPORTED))


def test_coverage_leaves_out_results_from_before_the_active_model(pool, matches, dataset, tmp_path):
    first = promote(pool)
    log_predictions(pool, matches(*FIRST_ROUND), at(BEFORE))
    imported(pool, dataset, tmp_path / "check.json")
    second = promote(pool, k=24.0, at=datetime(2026, 2, 1, tzinfo=UTC))
    for name, now, version, counted, before in (
            ("a", datetime(2026, 1, 20, tzinfo=UTC), first, 3, 0), ("b", IMPORTED, second, 0, 3)):
        assert write_report(pool, tmp_path / name, at(now))["model_version"] == version
        coverage = json.loads((tmp_path / name).read_text())["report"]["coverage"]
        assert (coverage["eligible"], coverage["before_model_active"]) == (counted, before)


def test_a_later_dump_repeats_a_result_but_may_not_change_it(pool, matches, dataset, tmp_path):
    promote(pool)
    log_predictions(pool, matches(item()), at(BEFORE))
    imported(pool, dataset, tmp_path / "a.json")
    stored = files(pool)

    def later(**changes):
        found = dataset.matches[0]
        moved = dataclasses.replace(found, provenance=dataclasses.replace(
            found.provenance, source_record_id="2-21"), **changes)
        return dataclasses.replace(dataset, matches=(moved, *dataset.matches[1:]))

    repeated = imported(pool, later(), tmp_path / "b.json")
    assert (repeated["imported"], repeated["conflicts"]) == (0, 0)
    found = dataset.matches[0]
    other = found.player2_id if found.winner_id == found.player1_id else found.player1_id
    with pytest.raises(MonitoringRefused, match="differ from those already recorded"):
        imported(pool, later(winner_id=other, score=None, status=MatchStatus.RETIRED),
                 tmp_path / "c.json")
    assert len(json.loads((tmp_path / "c.json").read_text())["conflicts"]) == 1
    assert files(pool) == stored


def test_an_unverified_result_written_by_hand_is_a_conflict(pool, matches, dataset, tmp_path):
    promote(pool)
    log_predictions(pool, matches(item()), at(BEFORE))
    imported(pool, dataset, tmp_path / "a.json")
    path = pool / "monitoring.json"
    document = json.loads(path.read_text())
    document["predictions"]["outcomes"][0]["verified_by"] = None
    path.write_text(json.dumps(document))
    with pytest.raises(MonitoringRefused, match="without verification"):
        imported(pool, dataset, tmp_path / "b.json")


def dump(dataset, version: str, **changes):
    def moved(record):
        return dataclasses.replace(record, provenance=dataclasses.replace(
            record.provenance, source_version=version))
    return dataclasses.replace(dataset, source_version=version,
                               events=tuple(map(moved, dataset.events)),
                               matches=tuple(map(moved, dataset.matches)), **changes)


def test_the_pinned_and_newer_monthly_dumps_are_admitted_and_no_other(
    pool, matches, dataset, tmp_path
):
    promote(pool)
    with pytest.raises(MonitoringRefused, match="no prediction has been logged"):
        check_results(pool, dataset, POLICY, tmp_path / "a.json", at(IMPORTED))
    log_predictions(pool, matches(item()), at(BEFORE))
    february = at(datetime(2027, 2, 10, tzinfo=UTC))
    newer = dump(dataset, "enwiki-20270201")
    assert check_results(pool, newer, POLICY, tmp_path / "a.json", february)["results"] == 3
    for version in ("enwiki-20261101", "enwiki-20270115", "enwiki-20270301"):
        with pytest.raises(MonitoringDumpRefused):  # older, not monthly, not made yet
            check_results(pool, dump(dataset, version), POLICY, tmp_path / "b.json", february)
    for version in ("latest", "20270201", "enwiki-20270230"):
        with pytest.raises(MonitoringRefused, match="dated enwiki dump"):
            check_results(pool, dump(dataset, version), POLICY, tmp_path / "b.json", february)
    without = {key: value for key, value in POLICY.items() if key != "monitoring_results"}
    with pytest.raises(MonitoringDumpRefused, match="admits no dumps"):
        check_results(pool, newer, without, tmp_path / "b.json", february)
    # Training, evaluation and release judge by the committed policy, which keeps its pin.
    with pytest.raises(DataGateBlocked, match="dataset_revision_not_pinned_in_policy"):
        require_data_permission(newer, POLICY, date(2027, 2, 10))


def test_every_covered_event_counts_from_the_first_logged_one(pool, matches, dataset, tmp_path):
    promote(pool)
    log_predictions(pool, matches(*FIRST_ROUND, FINAL), at(BEFORE))

    def another(page: int, start: date):
        event = dataclasses.replace(
            dataset.events[0], event_id=EventId(f"enwiki-draw:{page}"), start_date=start,
            end_date=start + timedelta(days=6))
        match = dataclasses.replace(dataset.matches[0], event_id=event.event_id,
                                    match_id=MatchId(f"enwiki-draw:{page}.1.1.1"),
                                    event_start_date=start)
        return event, match

    extra = [another(5, date(2025, 12, 29)), another(6, date(2026, 1, 5)),
             another(7, date(2026, 11, 28))]
    wider = dataclasses.replace(
        dataset, events=(*dataset.events, *(event for event, _ in extra)),
        matches=(*dataset.matches, *(match for _, match in extra)))
    done = imported(pool, wider, tmp_path / "check.json")
    # The event before monitoring began is left out; the one still running waits.
    assert (done["events"], done["events_without_prediction"], done["events_not_finished"],
            done["imported"], done["results_without_prediction"]) == (2, 1, 1, 4, 1)
    write_report(pool, tmp_path / "report.json", at(IMPORTED))
    report = json.loads((tmp_path / "report.json").read_text())["report"]
    assert report["coverage"]["rate"] == pytest.approx(3 / 4)
    absent = dataclasses.replace(dataset, events=(), matches=())
    summary = check_results(pool, absent, POLICY, tmp_path / "absent.json", at(IMPORTED))
    assert (summary["events_not_in_dataset"], summary["results"]) == (1, 0)
    # Without a draw because it was still to be played: a later dump may have it.
    log_predictions(pool, matches(item(starts_at="2026-12-01T10:00:00+00:00"), page_id=8,
                                  start_date="2026-11-30"), at(datetime(2026, 11, 29, tzinfo=UTC)))
    summary = check_results(pool, absent, POLICY, tmp_path / "running.json", at(IMPORTED))
    assert (summary["events_not_in_dataset"], summary["events_not_finished"]) == (1, 1)


def test_wrong_event_facts_and_rounds_are_listed(pool, matches, dataset, tmp_path):
    promote(pool)
    log_predictions(pool, matches(item(round_number=2), surface="clay"), at(BEFORE))
    check_results(pool, dataset, POLICY, tmp_path / "check.json", at(IMPORTED))
    assert json.loads((tmp_path / "check.json").read_text())["differences"] == [
        "enwiki-draw:2.10.11.round", "enwiki-draw:2.surface"]
    # Entering it right for the next round does not hide what the first was predicted from.
    log_predictions(pool, matches(item(13, 12)), at(BEFORE))
    assert check_results(pool, dataset, POLICY, tmp_path / "again.json",
                         at(IMPORTED))["differences"] == 2
    # Nor does the right round entered later for another model.
    promote(pool, k=24.0, at=BEFORE + timedelta(minutes=1))
    log_predictions(pool, matches(item()), at(BEFORE + timedelta(minutes=2)))
    assert check_results(pool, dataset, POLICY, tmp_path / "model.json",
                         at(IMPORTED))["differences"] == 2


def test_the_first_start_date_entered_decides_where_monitoring_begins(
        pool, matches, dataset, tmp_path):
    promote(pool)
    log_predictions(pool, matches(item()), at(BEFORE))
    log_predictions(pool, matches(item(13, 12, starts_at="2026-01-06T10:00:00+00:00"),
                                  start_date="2026-01-06"), at(BEFORE))
    event = dataclasses.replace(dataset.events[0], event_id=EventId("enwiki-draw:6"))
    wider = dataclasses.replace(dataset, events=(*dataset.events, event))
    summary = check_results(pool, wider, POLICY, tmp_path / "check.json", at(IMPORTED))
    assert summary["events_without_prediction"] == 1


# --- private files and the command ---------------------------------------------------------------


def test_private_files_are_new_and_outside_the_repository(pool, matches, dataset, tmp_path):
    promote(pool)
    log_predictions(pool, matches(item()), at(BEFORE))
    (tmp_path / "old.json").write_text("{}")
    for path, error in ((REPOSITORY / "docs/report.json", PrivateOutputRefused),
                        (tmp_path / "old.json", MonitoringRefused),
                        (pool / command.JOURNAL, MonitoringRefused),
                        (pool / "report.json", MonitoringRefused),
                        (tmp_path / "missing/report.json", MonitoringRefused)):
        with pytest.raises(error):
            write_report(pool, path, at(IMPORTED))
        with pytest.raises(error):
            check_results(pool, dataset, POLICY, path, at(IMPORTED))


def test_a_file_that_appears_meanwhile_is_not_replaced(tmp_path):
    out = tmp_path / "report.json"
    out.write_text("first")
    with pytest.raises(MonitoringRefused, match="new file"):
        command._publish(out, b"second")
    assert [path.name for path in tmp_path.iterdir()] == ["report.json"]
    assert out.read_text() == "first"


def test_the_command(pool, matches, raw, tmp_path, monkeypatch, capsys):
    promote(pool)
    log_predictions(pool, matches(item()), at(BEFORE))
    root, manifest = raw
    write_manifest(manifest, tmp_path / "manifest.json")
    source = ["--raw-root", str(root), "--manifest", str(tmp_path / "manifest.json")]

    def run(stage: str, *argv: str):
        code = main([stage, "--pool-root", str(pool), *argv])
        captured = capsys.readouterr()
        return code, json.loads(captured.out) if code == 0 else captured.err

    code, error = run("log", "--matches", str(matches(item(13, 12))))
    assert code == 1 and "already started" in error  # by today's clock
    code, checked = run("check", *source, "--out", str(tmp_path / "check.json"))
    assert code == 0 and checked["results"] == 3
    code, done = run("import", *source, "--results-digest", checked["results_digest"],
                     "--verified-by", "fixture-reviewer")
    assert code == 0 and done["imported"] == 3
    code, reported = run("report", "--out", str(tmp_path / "report.json"))
    assert code == 0 and reported["outcomes"] == 3
    for argv in (["log"], ["import", *source], ["report", "--out", "x", "--verified-by", "y"]):
        with pytest.raises(SystemExit):
            main([argv[0], "--pool-root", str(pool), *argv[1:]])
    capsys.readouterr()
