"""The legacy pool tool reads typed observations, never name-keyed deltas.

Players, names, events and observations are invented
(``tennis_api.evaluation.synthetic``); no pool workbook or data file is read.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json

import pytest

from pool_optimizer.pool import strength
from pool_optimizer.pool.information import (
    InformationRefused,
    StrengthInformation,
    load_information,
    load_legacy_overrides,
    read_information,
)
from pool_optimizer.pool.parsers import norm
from tennis_api.evaluation.synthetic import synthetic_dataset, synthetic_observation
from tennis_api.models.canonical import EventId, Player, PlayerId, Provenance, Tour
from tennis_api.models.identity import IdentityRegistry
from tennis_api.models.information import (
    AdjustmentUnit,
    InformationCollection,
    InformationKind,
    InformationStatus,
    InjuryRisk,
    MarketAdjustment,
    SnapshotMode,
    VerifiedWithdrawal,
)

CUTOFF = datetime(2026, 3, 1, tzinfo=timezone.utc)
KNOWN = CUTOFF - timedelta(days=3)
EVENT = synthetic_dataset(first_season=2026, last_season=2026, events_per_season=1,
                          players=4, draw_rounds=1).events[0]
P1, P2, P3, P4 = (PlayerId(f"synthetic:p{index:03d}") for index in range(4))
NAMES = {P1: "Synthétic Alpha", P2: "Synthetic Beta", P3: "Synthetic Gamma", P4: "Synthetic Delta"}


def note(player, record_id, payload, **timing):
    timing.setdefault("available_at", KNOWN)
    timing.setdefault("ingested_at", KNOWN + timedelta(hours=1))
    return synthetic_observation(EVENT, player, record_id=record_id, payload=payload, **timing)


def elo(value, unit=AdjustmentUnit.ELO_POINTS, record_id="fit"):
    return MarketAdjustment(
        value=value, unit=unit,
        provenance=Provenance(
            source="synthetic-market", source_version="1", source_record_id=record_id,
            observed_at=KNOWN - timedelta(hours=2), available_at=KNOWN - timedelta(hours=1),
            ingested_at=KNOWN,
        ),
    )


def snapshot(*observations, players=(P1, P2, P3, P4)):
    collection = InformationCollection(revision="r1", observations=observations)
    return collection.as_of(cutoff=CUTOFF, event_id=EVENT.event_id, tour=EVENT.tour,
                            player_ids=players, mode=SnapshotMode.LOCALLY_KNOWN)


def test_each_player_value_is_applied_once_and_the_rest_is_reported():
    info = read_information(
        snapshot(
            # Two agreeing citations: one delta, never +80.
            note(P1, "fit-a", elo(40)),
            note(P1, "fit-b", elo(40.0)),
            note(P1, "risk", InjuryRisk(probability=0.05)),
            note(P2, "out", VerifiedWithdrawal(withdrawn=True)),
            note(P3, "in", VerifiedWithdrawal(withdrawn=False)),
            # Expired before the cutoff, and effective only after it.
            note(P3, "old-risk", InjuryRisk(probability=0.2),
                 expires_at=CUTOFF - timedelta(days=1)),
            note(P4, "later-fit", elo(-25), effective_at=CUTOFF + timedelta(days=1)),
        ),
        NAMES, norm,
    )
    assert info.elo_deltas == {"synthetic alpha": 40.0}
    assert info.injury_risk == {"synthetic alpha": 0.05}
    assert info.withdrawals == frozenset({"synthetic beta"})
    statuses = {(name, kind): status for name, kind, status in info.not_applied}
    assert statuses[("Synthetic Gamma", "injury_risk")] == "stale"
    assert statuses[("Synthetic Delta", "market_adjustment")] == "pending"
    assert statuses[("Synthetic Delta", "verified_withdrawal")] == "missing"
    assert ("Synthétic Alpha", "market_adjustment", "active") not in info.not_applied
    lines = info.describe()
    assert "not applied: Synthetic Gamma injury_risk is stale" in lines
    assert "not applied: Synthetic Delta market_adjustment is pending" in lines
    assert any("have no information" in line for line in lines)


@pytest.mark.parametrize(
    "observations, reason",
    [
        ((note(P1, "low", InjuryRisk(probability=0.1)),
          note(P1, "high", InjuryRisk(probability=0.3))), "conflicting injury_risk"),
        ((note(P1, "fit-a", elo(40)), note(P1, "fit-b", elo(55))), "conflicting market_adjustment"),
        # An Elo fit never agrees with a probability adjustment.
        ((note(P1, "fit", elo(2)),
          note(P1, "pp", elo(2, AdjustmentUnit.PERCENTAGE_POINTS, "pp-method"))),
         "conflicting market_adjustment"),
        ((note(P1, "pp", elo(0.02, AdjustmentUnit.PROBABILITY_POINTS)),),
         "the strength model needs elo_points"),
        ((note(P2, "out", VerifiedWithdrawal(withdrawn=True)),
          note(P2, "in", VerifiedWithdrawal(withdrawn=False))), "conflicting verified_withdrawal"),
    ],
)
def test_conflicts_and_unusable_units_refuse_the_run(observations, reason):
    with pytest.raises(InformationRefused, match=reason):
        read_information(snapshot(*observations), NAMES, norm)


def test_two_players_cannot_share_a_name_key():
    names = dict(NAMES, **{P2: "synthetic   ALPHA"})
    with pytest.raises(InformationRefused, match="share the name key"):
        read_information(snapshot(), names, norm)
    with pytest.raises(InformationRefused, match="no display name"):
        read_information(snapshot(), {P1: "Synthetic Alpha"}, norm)


def registry():
    provenance = Provenance(source="synthetic-registry", source_version="1",
                            source_record_id="players", observed_at=KNOWN,
                            available_at=KNOWN, ingested_at=KNOWN)
    return IdentityRegistry(
        revision="synthetic-r1",
        players=tuple(
            Player(player_id=player, display_name=name, tour=Tour.ATP, provenance=provenance)
            for player, name in NAMES.items()
        ),
    )


def write_information(path, items, reg, tournament="Synthetic Open"):
    lineage = {"registry_revision": reg.revision, "registry_digest": reg.digest}
    document = {
        "tournament": tournament,
        "registry": reg.to_dict(),
        "snapshot": snapshot(*(replace(item, **lineage) for item in items)).to_dict(),
    }
    path.write_text(json.dumps(document))
    (path.parent / "events.json").write_text(json.dumps({tournament: EVENT.event_id}))


def test_information_file_round_trips_through_the_strength_readers(tmp_path):
    reg = registry()
    write_information(tmp_path / "information.json", (
        note(P1, "risk", InjuryRisk(probability=0.05)),
        note(P2, "out", VerifiedWithdrawal(withdrawn=True)),
    ), reg)
    info = strength.current_information(tmp_path, "Synthetic Open", CUTOFF)
    assert info.withdrawals == frozenset({"synthetic beta"})
    assert info.injury_risk == {"synthetic alpha": 0.05}
    assert info.source.startswith("snapshot ")
    # The default run time is now, after the synthetic cut.
    assert strength.load_withdrawals(tmp_path, "Synthetic Open") == set()

    other = replace(reg, revision="synthetic-r2")
    document = json.loads((tmp_path / "information.json").read_text())
    document["registry"] = other.to_dict()
    (tmp_path / "information.json").write_text(json.dumps(document))
    with pytest.raises(ValueError, match="another registry"):
        load_information(tmp_path / "information.json", norm,
                         tournament="Synthetic Open", event_id=EVENT.event_id, now=CUTOFF)


def test_information_is_judged_for_this_tournament_at_run_time(tmp_path):
    path = tmp_path / "information.json"
    write_information(path, (
        note(P1, "risk", InjuryRisk(probability=0.05), expires_at=CUTOFF + timedelta(days=1)),
        note(P2, "out", VerifiedWithdrawal(withdrawn=True), effective_at=CUTOFF + timedelta(hours=6)),
    ), registry())

    def read(now, tournament="Synthetic Open", event_id=EVENT.event_id):
        return load_information(path, norm, tournament=tournament, event_id=event_id, now=now)

    at_cut = read(CUTOFF)
    assert (at_cut.injury_risk, at_cut.withdrawals) == ({"synthetic alpha": 0.05}, frozenset())
    # Two days later the hazard has expired and the withdrawal has taken effect.
    later = read(CUTOFF + timedelta(days=2))
    assert (later.injury_risk, later.withdrawals) == ({}, frozenset({"synthetic beta"}))
    assert ("Synthétic Alpha", "injury_risk", "stale") in later.not_applied
    with pytest.raises(InformationRefused, match="after this run"):
        read(CUTOFF - timedelta(seconds=1))
    with pytest.raises(InformationRefused, match="not 'Synthetic Masters'"):
        read(CUTOFF, "Synthetic Masters")
    # The right label on another event's snapshot is still refused.
    with pytest.raises(InformationRefused, match="is bound to"):
        read(CUTOFF, event_id=EventId("synthetic:another-event"))


def test_a_tournament_needs_a_reviewed_event_binding(tmp_path):
    write_information(tmp_path / "information.json", (), registry())
    (tmp_path / "events.json").write_text(json.dumps({"Synthetic Masters": EVENT.event_id}))
    with pytest.raises(InformationRefused, match="no reviewed canonical event"):
        strength.current_information(tmp_path, "Synthetic Open", CUTOFF)
    (tmp_path / "events.json").write_text(json.dumps(
        {"Synthetic Open": EVENT.event_id, "Synthetic Masters": EVENT.event_id}))
    with pytest.raises(ValueError, match="one event to two tournaments"):
        strength.current_information(tmp_path, "Synthetic Open", CUTOFF)
    # Bound to another event: the file's snapshot is refused.
    (tmp_path / "events.json").write_text(json.dumps({"Synthetic Open": "synthetic:another-event"}))
    with pytest.raises(InformationRefused, match="is bound to"):
        strength.current_information(tmp_path, "Synthetic Open", CUTOFF)


def test_without_a_typed_file_nothing_is_applied(tmp_path):
    info = strength.current_information(tmp_path, "Synthetic Open")
    assert info == StrengthInformation()
    assert strength.load_withdrawals(tmp_path, "Synthetic Open") == set()
    assert info.describe()[0].startswith("information: no typed information file")


@pytest.mark.parametrize(
    "payload, retired",
    [
        # Two spellings of one player used to add both deltas.
        ('{"Synthetic Alpha": 20, "synthetic alpha": 20}', ["Synthetic Alpha", "synthetic alpha"]),
        ('{"synthetic alpha=": 1700}', ["synthetic alpha="]),
        ('{"_withdrawals": ["Synthetic Beta"]}', ["_withdrawals"]),
        ('{"_injury_risk": {"Synthetic Beta": 0.1}}', ["_injury_risk"]),
    ],
)
def test_retired_name_keyed_entries_are_refused(tmp_path, payload, retired):
    (tmp_path / "form_overrides.json").write_text(payload)
    with pytest.raises(ValueError, match="retired information keys") as refused:
        strength.load_h2h(tmp_path)
    assert str(retired) in str(refused.value)
    # Reading today's information refuses too, even without a typed file.
    with pytest.raises(ValueError, match="retired information keys"):
        strength.current_information(tmp_path, "Synthetic Open")


def test_remaining_legacy_entries_load_strictly(tmp_path):
    path = tmp_path / "form_overrides.json"
    path.write_text(json.dumps({
        "_event": "synthetic note",
        "_h2h": [["Synthetic Alpha", "Synthetic Beta", 15]],
        "_ownership_floor": {"Synthetic Gamma": 0.2},
    }))
    assert strength.load_h2h(tmp_path) == [("Synthetic Alpha", "Synthetic Beta", 15.0)]
    assert strength.load_ownership_floor(tmp_path) == {"Synthetic Gamma": 0.2}
    path.write_text('{"_ownership_floor": {"Synthetic Gamma": 0.2, "synthetic gamma": 0.3}}')
    with pytest.raises(ValueError, match="ownership floor given twice"):
        load_legacy_overrides(path, norm)
    path.write_text('{"_h2h": [], "_h2h": []}')
    with pytest.raises(ValueError, match="duplicate JSON key"):
        load_legacy_overrides(path, norm)


def test_elo_deltas_apply_once_and_never_to_pool_backtests(tmp_path, monkeypatch):
    monkeypatch.setattr(strength, "load_rankings", lambda path: {"synthetic alpha": 1})
    monkeypatch.setattr(strength, "load_draw", lambda path: None)  # no results to fold in
    monkeypatch.setattr(strength, "match_log", lambda draw: [])
    monkeypatch.setattr(strength, "SEASON", [("Synthetic", "synthetic.xlsm", "hard")])
    (tmp_path / "synthetic.xlsm").write_text("")
    info = StrengthInformation(elo_deltas={"synthetic alpha": 40.0, "synthetic beta": -10.0})
    model = strength.build_model(tmp_path, information=info)
    assert model.ratings["synthetic alpha"] == strength.rank_elo(1) + 40.0
    assert model.ratings["synthetic beta"] == strength.rank_elo(200) - 10.0
    with pytest.raises(ValueError, match="never applies to backtests"):
        strength.build_model(tmp_path, upto="Synthetic", information=info)
    assert strength.build_model(tmp_path, upto="Synthetic").ratings == {
        "synthetic alpha": strength.rank_elo(1)
    }


def test_elo_points_are_bounded_and_never_equal_probability_units():
    assert elo(400).value == 400
    with pytest.raises(ValueError, match="declared unit"):
        elo(400.5)
    state = snapshot(note(P1, "a", elo(1)),
                     note(P1, "b", elo(1, AdjustmentUnit.PROBABILITY_POINTS, "b-m"))).state(
        P1, InformationKind.MARKET_ADJUSTMENT)
    assert state.status is InformationStatus.CONFLICTING
