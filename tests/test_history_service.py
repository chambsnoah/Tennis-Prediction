"""History, refresh policy and monitoring routes over synthetic pool inputs.

Reuses the dashboard's runtime-built season, draw, rankings and fixture provider.
No real entries, picks, results or model artifacts are involved.
"""

from __future__ import annotations

import fcntl
import json
import threading
import time
from dataclasses import replace
from datetime import timedelta

import pytest

from tennis_api.models.canonical import (
    Coverage, EventId, MatchId, MatchProbability, MatchStatus, PlayerId,
)
from tennis_api.monitoring import MatchOutcome, PredictionLog, PredictionRecord
from tennis_pool.history import RecommendationHistory, RecommendationSnapshot, RefreshSchedule
from test_dashboard import (  # noqa: F401 - fixtures are used by name
    NOW, OWN, at, clock, client, decision_payload, evidence, season_document,
    season_root, services,
)
from test_local_services import legacy_root, pool_root  # noqa: F401
from web_interface import history as history_module, services as services_module
from web_interface.errors import ServiceError
from web_interface.history import HISTORY_DIR, LOCK_FILE, SNAPSHOT_FILE, HistoryStore


@pytest.fixture
def history_dir(season_root):
    path = season_root / HISTORY_DIR
    path.mkdir(mode=0o700)
    return path


def decide(client, **overrides):
    response = client.post("/api/pool/decision", json=decision_payload(**overrides))
    assert response.status_code == 200, response.get_json()
    return response.get_json()


def history(client):
    response = client.post("/api/pool/history",
                           json={"event_id": "monte_carlo", "allow_provisional": True})
    assert response.status_code == 200, response.get_json()
    assert response.headers["Cache-Control"] == "no-store"
    return response.get_json()


def write_monitoring(root, **document):
    (root / "monitoring.json").write_text(json.dumps({"schema_version": 1, **document}))


# --- snapshots -------------------------------------------------------------------------


def test_refresh_without_a_history_folder_is_not_stored(client):
    body = decide(client)
    assert body["history"]["stored"] is False
    assert body["history"]["store_configured"] is False
    assert len(body["snapshot"]["output"]["pairs"]) == 5
    view = history(client)
    assert view["store"]["configured"] is False and view["snapshots"] == []


def test_each_refresh_is_stored_and_explained(client, clock, history_dir):
    first = decide(client)
    assert first["history"]["stored"] is True and first["history"]["change"] is None
    snapshot = first["snapshot"]
    assert snapshot["trigger"] == "user_request" and snapshot["cutoff"] == NOW.isoformat()
    assert snapshot["inputs"]["ledger_history_digest"] == first["versions"]["ledger_history_digest"]
    assert snapshot["versions"]["calibration_versions"] == ["uncalibrated"]
    clock.now = NOW + timedelta(hours=1)
    second = decide(client, seed=6)
    change = second["history"]["change"]
    assert change["before_id"] == first["history"]["snapshot_id"]
    assert {c["kind"] for c in change["causes"]} >= {"cutoff", "settings"}
    lines = (history_dir / SNAPSHOT_FILE).read_text().splitlines()
    assert len(lines) == 2
    view = history(client)
    assert [s["snapshot_id"] for s in view["snapshots"]] == [
        first["history"]["snapshot_id"], second["history"]["snapshot_id"]]
    assert len(view["changes"]) == 1 and view["retroactive"] == []
    assert view["store"]["snapshots"] == 2
    assert all(view["names"][p["primary"]["player_id"]].startswith("Synthetic")
               for p in view["snapshots"][0]["pairs"])


def test_a_tampered_history_file_is_refused(client, history_dir):
    decide(client)
    path = history_dir / SNAPSHOT_FILE
    entry = json.loads(path.read_text())
    entry["snapshot"]["output"]["expected_points"] += 1
    path.write_text(json.dumps(entry) + "\n")
    response = client.post("/api/pool/history", json={"event_id": "monte_carlo"})
    assert (response.status_code, response.get_json()) == (503, {"error": "history_tampered"})
    refused = client.post("/api/pool/decision", json=decision_payload())
    assert refused.get_json() == {"error": "history_tampered"}


def test_a_symlinked_history_file_is_never_written(client, history_dir, tmp_path):
    outside = tmp_path / "outside.jsonl"
    outside.write_text("")
    (history_dir / SNAPSHOT_FILE).symlink_to(outside)
    response = client.post("/api/pool/decision", json=decision_payload())
    assert response.status_code in (400, 503)
    assert outside.read_text() == ""


def test_planning_inputs_are_recorded(client, clock, season_root, history_dir):
    first = decide(client)
    document = season_document()
    document["known_picks"] = []
    (season_root / "season.json").write_text(json.dumps(document))
    clock.now = NOW + timedelta(minutes=5)
    second = decide(client, cutoff=NOW.isoformat())
    before, after = first["snapshot"]["inputs"], second["snapshot"]["inputs"]
    assert before["ledger_history_digest"] == after["ledger_history_digest"]
    assert before["planning_digest"] != after["planning_digest"]
    assert "planning" in {c["kind"] for c in second["history"]["change"]["causes"]}


def stored_and_next(client, history_dir):
    """The store, its one stored snapshot, and a later snapshot to append."""
    first = RecommendationSnapshot.from_dict(decide(client)["snapshot"])
    later = replace(first, created_at=first.created_at + timedelta(minutes=1))
    return HistoryStore(history_dir.parent), later


def test_appends_wait_for_another_process_holding_the_lock(client, history_dir):
    store, later = stored_and_next(client, history_dir)
    path = history_dir / SNAPSHOT_FILE
    size = path.stat().st_size
    results = []
    with open(history_dir / LOCK_FILE, "a") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        worker = threading.Thread(target=lambda: results.append(store.append(later)))
        worker.start()
        time.sleep(0.5)
        assert worker.is_alive() and path.stat().st_size == size
        fcntl.flock(held.fileno(), fcntl.LOCK_UN)
    worker.join(timeout=30)
    assert results[0][1] is True
    assert len(store.load().snapshots) == 2


def test_a_change_is_explained_against_the_actual_stored_predecessor(
        client, services, history_dir):
    store, later = stored_and_next(client, history_dir)
    stored = store.load().latest("monte_carlo")
    # Loaded before ``stored`` was appended, as a concurrent refresh would have.
    stale = RecommendationHistory()
    result = services._record(store, stale, "monte_carlo", later.to_dict())
    assert result["stored"] is True
    assert result["change"]["before_id"] == stored.snapshot_id
    retry = services._record(store, stale, "monte_carlo", later.to_dict())
    assert retry["stored"] is False and retry["change"]["before_id"] == stored.snapshot_id


def test_a_failed_append_leaves_a_valid_chain(client, history_dir, monkeypatch):
    store, later = stored_and_next(client, history_dir)
    path = history_dir / SNAPSHOT_FILE
    stored = path.read_bytes()
    real_write = history_module.os.write

    def partial(fd, data):
        real_write(fd, data[:10])
        raise OSError("disk full")

    monkeypatch.setattr(history_module.os, "write", partial)
    with pytest.raises(ServiceError, match="history_unwritable"):
        store.append(later)
    monkeypatch.undo()
    assert path.read_bytes() == stored
    assert len(history(client)["snapshots"]) == 1


def test_a_partial_line_left_by_a_failed_rollback_is_refused_not_trimmed(
        client, history_dir, monkeypatch):
    store, later = stored_and_next(client, history_dir)
    path = history_dir / SNAPSHOT_FILE
    stored = path.read_bytes()
    real_write = history_module.os.write

    def partial(fd, data):
        real_write(fd, data[:10])
        raise OSError("disk full")

    def no_truncate(fd, length):
        raise OSError("read-only")

    monkeypatch.setattr(history_module.os, "write", partial)
    monkeypatch.setattr(history_module.os, "ftruncate", no_truncate)
    with pytest.raises(ServiceError, match="history_partial_write"):
        store.append(later)
    monkeypatch.undo()
    damaged = path.read_bytes()
    assert damaged.startswith(stored) and len(damaged) == len(stored) + 10
    for attempt in (store.load, lambda: store.append(later)):
        with pytest.raises(ServiceError, match="history_unterminated_record"):
            attempt()
    assert path.read_bytes() == damaged  # never trimmed automatically
    path.write_bytes(stored)  # the operator removes the incomplete line
    assert store.append(later)[1] is True and len(store.load().snapshots) == 2


def test_a_failed_fsync_is_rolled_back_or_reported(client, history_dir, monkeypatch):
    store, later = stored_and_next(client, history_dir)
    path = history_dir / SNAPSHOT_FILE
    stored = path.read_bytes()

    def failing(*args):
        raise OSError("io error")

    monkeypatch.setattr(history_module.os, "fsync", failing)
    with pytest.raises(ServiceError, match="history_unwritable"):
        store.append(later)
    assert path.read_bytes() == stored  # rolled back
    monkeypatch.setattr(history_module.os, "ftruncate", failing)
    with pytest.raises(ServiceError, match="history_durability_unconfirmed"):
        store.append(later)
    # The whole line is in place and loads show it; a retry must confirm it on disk.
    assert len(store.load().snapshots) == 2
    with pytest.raises(ServiceError, match="history_durability_unconfirmed"):
        store.append(later)
    monkeypatch.undo()
    assert store.append(later)[1] is False


@pytest.mark.parametrize("cut", [1, 2])  # the newline, or the closing brace too
def test_a_damaged_last_record_is_refused_not_trimmed(client, history_dir, cut):
    store, later = stored_and_next(client, history_dir)
    path = history_dir / SNAPSHOT_FILE
    damaged = path.read_bytes()[:-cut]
    path.write_bytes(damaged)
    for attempt in (store.load, lambda: store.append(later)):
        with pytest.raises(ServiceError, match="history_unterminated_record"):
            attempt()
    assert path.read_bytes() == damaged


# --- refresh policy --------------------------------------------------------------------


def test_scheduled_refresh_needs_a_due_configured_slot(client, clock, season_root, history_dir):
    refused = client.post("/api/pool/decision", json=decision_payload(trigger="schedule"))
    assert (refused.status_code, refused.get_json()) == (409, {"error": "refresh_no_schedule"})
    schedule = RefreshSchedule(event_id="monte_carlo", times=(NOW - timedelta(hours=1),
                                                              NOW + timedelta(hours=4)))
    write_monitoring(season_root, schedules=[schedule.to_dict()])
    body = decide(client, trigger="schedule")
    assert body["snapshot"]["scheduled_for"] == (NOW - timedelta(hours=1)).isoformat()
    again = client.post("/api/pool/decision", json=decision_payload(trigger="schedule"))
    assert again.get_json() == {"error": "refresh_slot_already_refreshed"}
    assert decide(client)["snapshot"]["trigger"] == "user_request"  # the user may always ask
    view = history(client)
    assert view["refresh"]["reason"] == "slot_already_refreshed"
    assert view["refresh"]["next_scheduled"] == (NOW + timedelta(hours=4)).isoformat()
    invalid = client.post("/api/pool/decision", json=decision_payload(trigger="news"))
    assert invalid.get_json() == {"error": "invalid_trigger"}


def test_a_rollback_before_the_schedule_is_read_stops_a_scheduled_refresh(
    client, season_root, history_dir, monkeypatch
):
    schedule = RefreshSchedule(event_id="monte_carlo", times=(NOW - timedelta(hours=1),))
    write_monitoring(season_root, schedules=[schedule.to_dict()])
    kind = json.loads((season_root / "artifacts/manifest.json").read_text())["artifacts"][0]["kind"]
    checks = []

    def promoted_once(ref, registry):
        checks.append(ref.name)
        if len(checks) > 1:
            raise ServiceError("artifact_not_promoted", 409)

    monkeypatch.setattr(services_module, "RELEASED_KIND", kind)
    monkeypatch.setattr(services_module, "require_promoted", promoted_once)
    refused = client.post("/api/pool/decision", json=decision_payload(trigger="schedule"))
    assert (refused.status_code, refused.get_json()) == (409, {"error": "artifact_not_promoted"})
    assert len(checks) == 2 and history(client)["snapshots"] == []


def test_scheduled_refresh_needs_the_history_folder(client, season_root):
    schedule = RefreshSchedule(event_id="monte_carlo", times=(NOW - timedelta(hours=1),))
    write_monitoring(season_root, schedules=[schedule.to_dict()])
    refused = client.post("/api/pool/decision", json=decision_payload(trigger="schedule"))
    assert (refused.status_code, refused.get_json()) == (
        409, {"error": "refresh_history_not_configured"})
    assert history(client)["refresh"]["reason"] == "history_not_configured"
    decide(client)  # the user may still ask for a refresh without stored history


# --- results and monitoring ------------------------------------------------------------


def prediction(match, p, hours):
    return PredictionRecord(
        match_id=MatchId(f"m:{match}"), event_id=EventId("test:m6"), recorded_at=at(hours),
        cohorts=(("round", "r1"),),
        prediction=MatchProbability(
            player1_id=PlayerId(f"atp:p{match}"), player2_id=PlayerId(f"atp:p{match + 30}"),
            player1_win_probability=p, model_version="synthetic-1", calibration_version=None,
            cutoff=at(hours), context_digest="c" * 64,
            coverage=Coverage(observed=("ranking",), missing=("form",)), warnings=(),
            includes_availability_risk=False))


def result(match, hours):
    return MatchOutcome(match_id=MatchId(f"m:{match}"), event_id=EventId("test:m6"),
                        winner_id=PlayerId(f"atp:p{match}"), status=MatchStatus.COMPLETED,
                        evidence=evidence(hours, f"res-{match}"), verified_by="fixture-reviewer")


def test_monitoring_reports_cautions_for_a_small_sample(client, season_root):
    log = PredictionLog().record(*(prediction(i, 0.7, 1) for i in range(1, 6)))
    log = log.import_outcomes(tuple(result(i, 2) for i in range(1, 6)), at=at(3)).log
    write_monitoring(season_root, predictions=log.to_dict(),
                     baseline={"schema_version": 1, "name": "fixture baseline",
                               "model_version": "fixture-baseline",
                               "description": "Synthetic named baseline."},
                     sources=[{"schema_version": 1, "source": "fixture-draws",
                               "expected_schema": "draw/1", "observed_schema": "draw/2",
                               "last_success_at": at(1).isoformat(), "max_age_hours": 48}])
    view = history(client)
    monitoring = view["monitoring"]
    assert view["monitoring_configured"] is True
    assert monitoring["model_version"] == "synthetic-1"
    assert any("most recently recorded" in note for note in view["monitoring_notes"])
    assert {c["kind"] for c in monitoring["cautions"]} == {"small_sample"}
    assert [w["kind"] for w in monitoring["warnings"]] == ["schema_change"]
    assert monitoring["baseline_option"]["available"] is True
    assert monitoring["baseline_option"]["requires_explicit_choice"] is True
    assert monitoring["coverage"]["missing_features"] == [{"value": "form", "count": 5}]
    assert view["models"]["active"] is None


def test_invalid_monitoring_input_is_refused(client, season_root, history_dir):
    write_monitoring(season_root, thresholds={"unknown": 1})
    response = client.post("/api/pool/history", json={"event_id": "monte_carlo"})
    assert response.get_json() == {"error": "invalid_monitoring_input"}
    scheduled = client.post("/api/pool/decision", json=decision_payload(trigger="schedule"))
    assert scheduled.get_json() == {"error": "invalid_monitoring_input"}
    decide(client)  # a refresh the user asked for does not depend on monitoring.json


def correction(hours, key):
    """A superseding audited-points correction whose evidence arrives at ``hours``."""
    document = season_document()
    original = next(r for r in document["records"] if r["record_id"] == "pts-" + OWN)
    record = dict(original, record_id=key, supersedes="pts-" + OWN,
                  correction_reason="Synthetic audited correction.",
                  evidence={**original["evidence"], "source_record_id": key,
                            "available_at": at(hours).isoformat(),
                            "ingested_at": at(hours).isoformat()},
                  payload={**original["payload"], "points": 1})
    return season_document(records=document["records"] + [record])


def test_results_after_the_cutoff_leave_snapshots_intact(client, clock, season_root,
                                                         history_dir):
    decide(client)  # cutoff is NOW, six hours in
    (season_root / "season.json").write_text(json.dumps(correction(8, "pts-late")))
    clock.now = NOW + timedelta(hours=3)
    view = history(client)
    assert view["retroactive"] == [] and len(view["snapshots"]) == 1


def test_backdated_ledger_records_are_reported(client, season_root, history_dir):
    decide(client)
    (season_root / "season.json").write_text(json.dumps(correction(5, "pts-backdated")))
    retro = history(client)["retroactive"]
    assert [r["reason"] for r in retro] == ["ledger_history_changed_before_cutoff"]


def test_status_reports_whether_history_is_kept(client, history_dir):
    assert client.get("/api/status").get_json()["history_configured"] is True
