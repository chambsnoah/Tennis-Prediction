"""The reviewed news file in the pool dashboard: invented records only."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from tennis_api.models.canonical import EventId, Tour
from tennis_api.models.information import (
    AdjustmentUnit, AnalystOpinion, InjuryRisk, MarketAdjustment, Observation, VerifiedWithdrawal,
)
from test_dashboard import (  # noqa: F401 - fixtures are used by name
    DEADLINE, NOW, at, client, clock, decision_payload, evidence, legacy_root, pid, pool_root,
    season_root, services,
)
from web_interface.config import LocalAppConfig
from web_interface.news import parse_news

EVENT = EventId("test:m6")


def record(number, key, payload, *, known=1.0, start=1.0, end=48.0, version=1, event=EVENT):
    """One news.json row, without the registry lineage that the app fills in."""
    row = Observation(
        player_id=pid(number), event_id=event, tour=Tour.ATP, record_version=version,
        provenance=evidence(known, key), citation="synthetic://" + key, certainty=0.9,
        effective_at=at(start), expires_at=at(end), payload=payload,
        registry_revision="unused", registry_digest="0" * 64).to_dict()
    del row["registry_revision"], row["registry_digest"]
    return row


def out(number, key="out", withdrawn=True, **timing):
    return record(number, key, VerifiedWithdrawal(withdrawn=withdrawn), **timing)


def risk(number, probability, key="risk", **timing):
    return record(number, key, InjuryRisk(probability=probability), **timing)


@pytest.fixture
def write(season_root):  # noqa: F811
    def save(*rows, **overrides):
        (season_root / "news.json").write_text(json.dumps(
            {"schema_version": 1, "revision": "news-1", "observations": list(rows), **overrides}))
    return save


def statuses(body):
    return {(r["player_id"], r["citation"]): r["status"] for r in body["news"]["records"]}


def shares(body):
    return {p["player_id"]: p["withdrawn_share"] for p in body["players"] if p["withdrawn_share"]}


def without_news_fields(body):
    left = {k: v for k, v in body.items() if k not in {"news", "coverage_warnings", "history"}}
    left["snapshot"] = {**body["snapshot"], "warnings": None, "inputs": {
        **body["snapshot"]["inputs"], "information_digest": None}}
    return left


def test_without_a_news_file_nothing_is_read_or_claimed(services):  # noqa: F811
    body = services.decision(decision_payload())
    assert body["news"] is None and shares(body) == {}
    assert body["snapshot"]["inputs"]["information_digest"] is None
    assert body["snapshot"]["inputs"]["observations"] == []
    assert any(w.startswith("No news or injury observations") for w in body["coverage_warnings"])


def test_news_that_is_only_shown_changes_no_number(services, write):  # noqa: F811
    before = services.decision(decision_payload())
    adjustment = MarketAdjustment(value=-50, unit=AdjustmentUnit.ELO_POINTS,
                                  provenance=evidence(1, "market-method"))
    write(record(1, "opinion", AnalystOpinion(text="<b>Looks tired</b>")),
          record(2, "market", adjustment),
          out(3, withdrawn=False))
    after = services.decision(decision_payload())
    assert without_news_fields(after) == without_news_fields(before)
    assert set(statuses(after).values()) == {"shown_only"}
    assert after["news"]["records"][0]["text"] == "<b>Looks tired</b>"  # data, never markup
    assert after["snapshot"]["inputs"]["observations"] == []


def test_news_sets_withdrawal_chances_and_leaves_match_chances_alone(services, write):  # noqa: F811
    base = services.decision(decision_payload())
    write(out(1), risk(1, 0.2, "risk-1"), risk(2, 0.5, "risk-2"))
    body = services.decision(decision_payload())
    assert body["news"]["withdrawals"] == [{"player_id": pid(1), "probability": 1.0},
                                           {"player_id": pid(2), "probability": 0.5}]
    assert set(shares(body)) == {pid(1), pid(2)}
    assert shares(body)[pid(1)] == 1.0 and 0.3 < shares(body)[pid(2)] < 0.7
    assert statuses(body) == {(pid(1), "synthetic://out"): "used",
                              (pid(1), "synthetic://risk-1"): "replaced",
                              (pid(2), "synthetic://risk-2"): "used"}
    picked = {p["primary"]["player_id"] for p in body["recommendation"]["best"]["pairs"]}
    assert pid(1) not in picked
    assert body["provider"]["model_versions"][0]["value"] == \
        base["provider"]["model_versions"][0]["value"]  # the provider is not wrapped
    inputs = body["snapshot"]["inputs"]
    assert [o["source_record_id"] for o in inputs["observations"]] == ["out", "risk-2"]
    assert inputs["withdrawal_probabilities"] == [[pid(1), 1.0], [pid(2), 0.5]]
    assert not any(w.startswith("No news") for w in body["coverage_warnings"])
    assert any(w.startswith("News records set withdrawal chances only")
               for w in body["coverage_warnings"])


def test_the_same_chance_from_news_or_the_request_gives_the_same_advice(services, write):  # noqa: F811
    typed = services.decision(decision_payload(withdrawal_probabilities={pid(2): 0.5}))
    write(risk(2, 0.5))
    # The news replaces a chance in the request for the same player.
    news = services.decision(decision_payload(withdrawal_probabilities={pid(2): 0.1}))
    assert news["recommendation"] == typed["recommendation"]
    assert news["players"] == typed["players"]


def test_old_conflicting_pending_and_late_news_is_visible_and_never_used(services, write):  # noqa: F811
    hours = (NOW - at(0)) / timedelta(hours=1)
    write(out(1, "old", end=5), out(2, "says-out"), out(2, "says-in", withdrawn=False),
          risk(3, 0.2, "low"), risk(3, 0.6, "high"), out(4, "pending", start=hours + 1),
          out(5, "late", known=hours + 1), out(6, "at-cutoff", known=hours))
    body = services.decision(decision_payload())
    assert shares(body) == {} and body["news"]["withdrawals"] == []
    assert statuses(body) == {
        (pid(1), "synthetic://old"): "old",
        (pid(2), "synthetic://says-out"): "conflicting",
        (pid(2), "synthetic://says-in"): "conflicting",
        (pid(3), "synthetic://low"): "conflicting",
        (pid(3), "synthetic://high"): "conflicting",
        (pid(4), "synthetic://pending"): "not_yet"}
    news = body["news"]
    assert news["too_late"] == 2 and news["cutoff"] == body["cutoff"] == NOW.isoformat()
    assert news["newest"] == at(1).isoformat()
    assert (news["players"], news["players_with_current_news"]) == (56, 2)
    assert any("1 out of date, 4 conflicting, 1 not in effect yet, 2 from after" in w
               for w in body["coverage_warnings"])


def test_an_earlier_cutoff_never_sees_later_news(services, write):  # noqa: F811
    write(risk(1, 0.3, known=1), risk(1, 0.9, known=5, version=2))
    late = services.decision(decision_payload())
    early = services.decision(decision_payload(cutoff=at(4).isoformat()))
    assert late["news"]["withdrawals"][0]["probability"] == 0.9
    assert early["news"]["withdrawals"][0]["probability"] == 0.3
    assert early["news"]["too_late"] == 1


def test_players_outside_the_draw_and_a_file_without_current_news_are_reported(
        services, write):  # noqa: F811
    registry = services.pool.registry
    extra = replace(registry.players[0], player_id=pid(57), display_name="Synthetic 57")
    services.pool = replace(services.pool, registry=replace(
        registry, players=(*registry.players, extra)))
    write(out(57))
    body = services.decision(decision_payload())
    assert shares(body) == {} and body["news"]["records"] == []
    assert body["news"]["outside_draw"] == [{"player_id": pid(57)}]
    assert body["names"][pid(57)] == "Synthetic 57"
    assert any("no current news" in w for w in body["coverage_warnings"])


def test_history_reports_news_only_when_the_news_changed(
        services, season_root, write, clock):  # noqa: F811
    (season_root / "history").mkdir(mode=0o700)
    write(risk(2, 0.5))
    services.decision(decision_payload())
    clock.now = NOW + timedelta(hours=1)
    same = services.decision(decision_payload())["history"]["change"]
    assert "news" not in {c["kind"] for c in same["causes"]}
    clock.now = NOW + timedelta(hours=2)
    write(risk(2, 0.5), out(1))
    changed = services.decision(decision_payload())["history"]["change"]
    assert {"news", "withdrawals"} <= {c["kind"] for c in changed["causes"]}


@pytest.mark.parametrize(("document", "code"), [
    ("{", "invalid_news_input"),
    ([], "invalid_news_input"),
    ({"schema_version": 2}, "invalid_news_input"),
    ({"schema_version": True}, "invalid_news_input"),
    ({"revision": ""}, "invalid_news_input"),
    ({"path": "/tmp/x"}, "invalid_news_input"),
    ({"observations": {}}, "invalid_news_input"),
    ({"observations": [{}] * 1001}, "invalid_news_input"),
    ({"observations": ["x"]}, "invalid_news_input"),
    ({"observations": [{**out(1), "registry_digest": "0" * 64}]}, "invalid_news_input"),
    ({"observations": [{**risk(1, 0.5), "payload": {"schema_version": 1, "probability": 2}}]},
     "invalid_news_input"),
    ({"observations": [risk(1, 0.5), risk(1, 0.6)]}, "invalid_news_input"),
    ({"observations": [out(57)]}, "news_unknown_player"),
    ({"observations": [out(1, event=EventId("test:typo"))]}, "news_unknown_event"),
])
def test_a_wrong_news_file_stops_the_advice(client, season_root, document, code):  # noqa: F811
    base = {"schema_version": 1, "revision": "news-1", "observations": []}
    text = (document if isinstance(document, str) else json.dumps(
        {**base, **document} if isinstance(document, dict) else document))
    (season_root / "news.json").write_text(text)
    response = client.post("/api/pool/decision", json=decision_payload())
    assert response.get_json() == {"error": code}


def test_the_news_file_must_be_private_and_is_never_named_by_a_request(
        client, season_root, write):  # noqa: F811
    write()
    (season_root / "news.json").chmod(0o666)
    refused = client.post("/api/pool/decision", json=decision_payload())
    assert refused.get_json() == {"error": "untrusted_file_permissions"}
    named = client.post("/api/pool/decision", json=decision_payload(news="other.json"))
    assert named.get_json() == {"error": "unknown_field"}


def test_too_many_players_at_risk_has_its_own_message(client, write):  # noqa: F811
    assert LocalAppConfig.max_withdrawal_patterns == 64
    write(*(risk(i, 0.5, f"risk-{i}") for i in range(1, 11)))
    response = client.post("/api/pool/decision", json=decision_payload())
    assert response.get_json() == {"error": "too_many_withdrawal_risks"}
    script = client.get("/dashboard.js").get_data(as_text=True)
    for code in ("too_many_withdrawal_risks", "invalid_news_input", "news_input_too_large",
                 "news_unknown_player", "news_unknown_event"):
        assert f"        {code}: '" in script


def test_a_draw_without_known_players_is_refused_the_same_way_with_news(client, write):  # noqa: F811
    draw = decision_payload()["draw"]
    for slot in draw["slots"]:
        if slot["player_id"] is not None:
            slot.update(kind="qualifier", player_id=None, seed=None)
    payload = decision_payload(draw=draw)
    before = client.post("/api/pool/decision", json=payload)
    write()
    after = client.post("/api/pool/decision", json=payload)
    assert before.get_json() == after.get_json() == {"error": "invalid_pool_request"}


def test_the_deadline_still_wins_over_the_news(client, clock, write):  # noqa: F811
    write(out(1))
    clock.now = DEADLINE
    response = client.post("/api/pool/decision", json=decision_payload())
    assert response.get_json() == {"error": "deadline_passed"}


def test_the_example_in_the_operator_guide_is_a_valid_news_file(services):  # noqa: F811
    guide = Path(__file__).parents[1] / "docs" / "pool" / "operations.md"
    found = re.search(r"### News.*?```json\n(.*?)```", guide.read_text(encoding="utf-8"), re.DOTALL)
    assert found is not None
    registry = services.pool.registry
    player = replace(registry.players[0], player_id="example:player-b")
    news = parse_news(json.loads(found[1]), registry=replace(registry, players=(player,)),
                      event_ids=frozenset({EventId("example:madrid-2026")}))
    assert news.observations[0].payload == InjuryRisk(probability=0.3)
