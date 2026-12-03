"""The pool tool's writers emit typed, cited observations (issue #17).

Players, names, events, odds and research are invented; no pool workbook,
draw or data file is read, and no simulation runs.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import sys
import types

import numpy as np
import pytest

from pool_optimizer.pool import calibrate, information, merge_research, simulate, strength
from pool_optimizer.pool.information import InformationRefused, write_information
from pool_optimizer.pool.merge_research import ResearchRefused
from pool_optimizer.pool.parsers import DrawEntry, norm
from tennis_api.models.canonical import EventId, Player, PlayerId, Provenance, Tour
from tennis_api.models.identity import IdentityRegistry
from tennis_api.models.information import (
    AdjustmentUnit,
    InformationSnapshot,
    MarketAdjustment,
    Observation,
)

NOW = datetime(2026, 3, 1, 12, tzinfo=timezone.utc)
EVENT = EventId("synthetic:open-2026")
TOURNAMENT = "Synthetic Open"
P1, P2, P3 = (PlayerId(f"synthetic:p{index:03d}") for index in range(3))
NAMES = {P1: "Synthétic Alpha", P2: "Synthetic Beta", P3: "Synthetic Gamma"}


def registry(revision="synthetic-r1"):
    provenance = Provenance(source="synthetic-registry", source_version="1",
                            source_record_id="players", observed_at=NOW - timedelta(days=30),
                            available_at=NOW - timedelta(days=30),
                            ingested_at=NOW - timedelta(days=30))
    return IdentityRegistry(
        revision=revision,
        players=tuple(
            Player(player_id=player, display_name=name, tour=Tour.ATP, provenance=provenance)
            for player, name in NAMES.items()
        ),
    )


@pytest.fixture
def data(tmp_path):
    (tmp_path / "events.json").write_text(json.dumps({TOURNAMENT: EVENT}))
    return tmp_path


def stored(data):
    document = json.loads((data / "information.json").read_text())
    return InformationSnapshot.from_dict(document["snapshot"])


def fit(data, deltas, now=NOW, reg=None, market=None):
    reg = reg or registry()
    market = market or {name: 0.2 for name in deltas}
    return write_information(
        data / "information.json", norm, tournament=TOURNAMENT, event_id=EVENT, registry=reg,
        observations=calibrate.fit_observations(
            deltas, {name: 0.1 for name in deltas}, market, registry=reg,
            tournament=TOURNAMENT, event_id=EVENT, fitted_at=now, fit="synthetic fit",
            citation="synthetic://odds", market_observed_at=now - timedelta(days=1)),
        now=now, revision=f"fit@{now.isoformat()}")


def test_market_fits_round_trip_and_a_refit_supersedes_them(data):
    written = fit(data, {"synthetic alpha": 40.0, "synthetic beta": -12.34})
    assert written.elo_deltas == {"synthetic alpha": 40.0, "synthetic beta": -12.3}
    info = strength.current_information(data, TOURNAMENT, NOW + timedelta(hours=1))
    assert info.elo_deltas == written.elo_deltas
    item = next(item for item in stored(data).observations if item.player_id == P1)
    assert isinstance(item.payload, MarketAdjustment)
    assert item.payload.unit is AdjustmentUnit.ELO_POINTS
    assert item.provenance.source == "pool.calibrate"
    assert item.provenance.source_version == "synthetic fit"
    assert item.provenance.source_record_id == f"{TOURNAMENT}/market-fit/{P1}"
    assert item.citation == "synthetic://odds"
    assert item.certainty == 0.5  # simulated 0.1 against a market 0.2
    assert item.expires_at == NOW + calibrate.FIT_VALID_FOR

    # A re-fit is the next version of each record, applied once, not added.
    later = NOW + timedelta(days=1)
    fit(data, {"synthetic alpha": 55.0}, now=later)
    info = strength.current_information(data, TOURNAMENT, later + timedelta(hours=1))
    assert info.elo_deltas == {"synthetic alpha": 55.0, "synthetic beta": -12.3}
    assert {(item.player_id, item.record_version) for item in stored(data).observations} == {
        (P1, 2), (P2, 1)}
    # Once a fit expires it is stale and no longer moves Elo.
    info = strength.current_information(data, TOURNAMENT, NOW + timedelta(days=7, hours=1))
    assert info.elo_deltas == {"synthetic alpha": 55.0}
    assert ("Synthetic Beta", "market_adjustment", "stale") in info.not_applied


def test_calibrate_refuses_unknown_names_other_registries_and_conflicts(data):
    with pytest.raises(InformationRefused, match="has no reviewed registry player"):
        fit(data, {"synthetic omega": 10.0})
    assert not (data / "information.json").exists()
    fit(data, {"synthetic alpha": 40.0})
    with pytest.raises(InformationRefused, match="another registry"):
        fit(data, {"synthetic alpha": 40.0}, reg=registry("synthetic-r2"))
    # A cited Elo value from another source that disagrees refuses the write.
    reg = registry()
    (other,) = calibrate.fit_observations(
        {"synthetic alpha": 10.0}, {"synthetic alpha": 0.2}, {"synthetic alpha": 0.2},
        registry=reg, tournament=TOURNAMENT, event_id=EVENT, fitted_at=NOW,
        fit="hand fit", citation="synthetic://other",
        market_observed_at=NOW - timedelta(days=1))
    other = replace(other, provenance=replace(other.provenance, source="synthetic-hand"))
    before = (data / "information.json").read_text()
    with pytest.raises(InformationRefused, match="conflicting market_adjustment"):
        write_information(data / "information.json", norm, tournament=TOURNAMENT,
                          event_id=EVENT, registry=reg, observations=(other,), now=NOW,
                          revision="hand")
    assert (data / "information.json").read_text() == before


def test_calibrate_main_fits_and_writes_typed_observations(data, monkeypatch, capsys):
    market = {"synthetic alpha": 0.3, "synthetic beta": 0.2}
    goal = {"synthetic alpha": 30.0, "synthetic beta": -20.0}

    def simulated(information, deltas, n_draws, sims):
        assert information.elo_deltas == {}
        # Each delta's distance from its goal moves the title odds smoothly.
        return {name: market[name] * math.exp((deltas[name] - goal[name]) / 120)
                for name in market}

    monkeypatch.setattr(calibrate, "DATA", data)
    monkeypatch.setattr(calibrate, "TOURNAMENT", TOURNAMENT)
    monkeypatch.setattr(calibrate, "MARKET", market)
    monkeypatch.setattr(calibrate, "simulate_title_probs", simulated)
    (data / "registry.json").write_text(json.dumps(registry().to_dict()))
    calibrate.main(["--registry", str(data / "registry.json")])
    assert "Elo deltas" in capsys.readouterr().out
    info = strength.current_information(data, TOURNAMENT)
    assert info.elo_deltas == goal
    assert {item.certainty for item in stored(data).observations} == {1.0}


def test_calibration_simulates_the_draw_after_withdrawals(data, monkeypatch):
    drawn = [DrawEntry(1, "Synthetic Alpha", 1, 1), DrawEntry(2, "Synthetic Beta", 2, 2)]
    seen = {}

    def apply_withdrawals(entries, withdrawn):
        seen["withdrawn"] = withdrawn
        return [entries[0], DrawEntry(2, "Lucky Loser 1", 110, None)]

    def simulated(entries, model, kind, **options):
        seen["entries"] = entries
        seen["hazards"] = options["injury_risk"]
        return [entry.name for entry in entries], None, np.array([0, 0, 1])

    fake = types.ModuleType("run_analysis")
    fake.load_draw_json = lambda path: drawn
    fake.apply_withdrawals = apply_withdrawals
    monkeypatch.setitem(sys.modules, "run_analysis", fake)
    monkeypatch.setattr(calibrate, "DATA", data)
    monkeypatch.setattr(strength, "build_model", lambda *args, **options: options["information"])
    monkeypatch.setattr(simulate, "simulate", simulated)
    info = strength.StrengthInformation(withdrawals=frozenset({"synthetic beta"}),
                                        injury_risk={"synthetic alpha": 0.05})
    probs = calibrate.simulate_title_probs(info, {"synthetic alpha": 10.0}, n_draws=1, sims=3)
    assert seen["withdrawn"] == {"synthetic beta"}
    assert [entry.name for entry in seen["entries"]] == ["Synthetic Alpha", "Lucky Loser 1"]
    assert seen["hazards"] == {"synthetic alpha": 0.05}
    assert probs == {"synthetic alpha": 2 / 3, "lucky loser 1": 1 / 3}


def record(player, citation="synthetic://news", **fields):
    item = {"player": player, "citation": citation,
            "published_at": (NOW - timedelta(days=2)).isoformat(), "certainty": 0.9,
            "expires_at": (NOW + timedelta(days=5)).isoformat()}
    item.update(fields)
    return item


def research(path, **scopes):
    path.write_text(json.dumps({"_meta": "synthetic", **scopes}))
    return path


def test_research_round_trips_and_applies_once(data):
    (data / "form_overrides.json").write_text(json.dumps({
        "_ownership_floor": {"Synthetic Gamma": 0.2},
        "_h2h": [["Synthetic Gamma", "Synthetic Beta", 10]],
    }))
    path = research(
        data / "research.json",
        draw={"withdrawals": [record("synthetic beta")],
              "injury_risk": [record("Synthetic Alpha", probability=0.05)],
              "h2h": [["Synthetic Alpha", "Synthetic Beta", 15]],
              "notes": "invented"},
        # A second scope agreeing is a second citation, applied once.
        news={"withdrawals": [record("Synthetic Beta", citation="synthetic://other")]},
    )
    info = merge_research.merge(path, TOURNAMENT, data, registry=registry(), now=NOW)
    assert info.withdrawals == frozenset({"synthetic beta"})
    assert info.injury_risk == {"synthetic alpha": 0.05}
    read = strength.current_information(data, TOURNAMENT, NOW + timedelta(hours=1))
    assert (read.withdrawals, read.injury_risk) == (info.withdrawals, info.injury_risk)
    items = stored(data).observations
    assert len(items) == 3
    risk = next(item for item in items if item.player_id == P1)
    assert risk.provenance.source_record_id == f"{TOURNAMENT}/draw/injury_risk/{P1}"
    assert (risk.citation, risk.certainty, risk.effective_at) == (
        "synthetic://news", 0.9, NOW - timedelta(days=2))
    assert risk.provenance.ingested_at == NOW
    overrides = json.loads((data / "form_overrides.json").read_text())
    assert overrides["_ownership_floor"] == {"Synthetic Gamma": 0.2}
    assert overrides["_h2h"] == [["Synthetic Gamma", "Synthetic Beta", 10],
                                 ["Synthetic Alpha", "Synthetic Beta", 15.0]]

    # Re-merging the same research keeps each record; an edit supersedes it.
    later = NOW + timedelta(hours=3)
    merge_research.merge(path, TOURNAMENT, data, now=later)
    assert {item.record_version for item in stored(data).observations} == {1}
    path = research(data / "research.json",
                    draw={"injury_risk": [record("Synthetic Alpha", probability=0.08)]})
    info = merge_research.merge(path, TOURNAMENT, data, now=later)
    assert info.injury_risk == {"synthetic alpha": 0.08}
    assert info.withdrawals == frozenset({"synthetic beta"})
    assert next(item for item in stored(data).observations
                if item.player_id == P1).record_version == 2

    # Market fits and research records share the file.
    fit(data, {"synthetic gamma": 25.0}, now=later + timedelta(hours=1))
    info = strength.current_information(data, TOURNAMENT, later + timedelta(hours=2))
    assert (info.elo_deltas, info.injury_risk, info.withdrawals) == (
        {"synthetic gamma": 25.0}, {"synthetic alpha": 0.08}, frozenset({"synthetic beta"}))


@pytest.mark.parametrize(
    "scopes, error, reason",
    [
        ({"a": {"withdrawals": ["Synthetic Beta"]}}, ResearchRefused, "bare names"),
        ({"a": {"injury_risk": {"Synthetic Beta": 0.1}}}, ResearchRefused, "bare names"),
        ({"a": {"elo_delta": {"Synthetic Beta": 20}}}, ResearchRefused, "only pool.calibrate"),
        # Even an empty legacy map refuses, without a typed file to write.
        ({"a": {"injury_risk": {}, "h2h": [["Synthetic Alpha", "Synthetic Beta", 5]]}},
         ResearchRefused, "bare names"),
        ({"a": {"injury_risks": [record("Synthetic Beta", probability=0.1)]}},
         ResearchRefused, r"unknown fields \['injury_risks'\]"),
        ({"a": {"h2h": [], "sources": []}}, ResearchRefused, r"unknown fields \['sources'\]"),
        ({"a": {"withdrawals": [record("Synthetic Omega")]}}, InformationRefused,
         "has no reviewed registry player"),
        ({"a": {"withdrawals": [record("Synthetic Beta", citation=" ")]}}, ResearchRefused,
         "no citation"),
        ({"a": {"injury_risk": [record("Synthetic Beta")]}}, ResearchRefused,
         r"missing \['probability'\]"),
        ({"a": {"withdrawals": [record("Synthetic Beta", source="x")]}}, ResearchRefused,
         r"unexpected \['source'\]"),
        ({"a": {"withdrawals": [record("Synthetic Beta", published_at="2026-02-27")]}},
         ResearchRefused, "UTC offset"),
        ({"a": {"injury_risk": [record("Synthetic Beta", probability=1.5)]}},
         ResearchRefused, r"\[0, 1\]"),
        ({"a": {"withdrawals": [record(
            "Synthetic Beta", published_at=(NOW + timedelta(hours=1)).isoformat())]}},
         ResearchRefused, "Availability cannot follow ingestion"),
        ({"a": {"withdrawals": [record("Synthetic Beta"), record("synthetic beta")]}},
         InformationRefused, "given twice"),
        ({"a": {"injury_risk": [record("Synthetic Beta", probability=0.05)]},
          "b": {"injury_risk": [record("Synthetic Beta", probability=0.2)]}},
         InformationRefused, "conflicting injury_risk"),
        ({"a": {"h2h": [["Synthetic Alpha", "Synthetic Beta", 5]]},
          "b": {"h2h": [["Synthetic Beta", "Synthetic Alpha", 5]]}},
         ResearchRefused, "both directions"),
    ],
)
def test_research_refusals_write_nothing(data, scopes, error, reason):
    (data / "form_overrides.json").write_text('{"_h2h": []}')
    path = research(data / "research.json", **scopes)
    with pytest.raises(error, match=reason):
        merge_research.merge(path, TOURNAMENT, data, registry=registry(), now=NOW)
    assert not (data / "information.json").exists()
    assert (data / "form_overrides.json").read_text() == '{"_h2h": []}'


def test_h2h_only_research_needs_no_typed_file(data):
    path = research(data / "research.json",
                    a={"h2h": [["Synthetic Alpha", "Cerúndolo", 5]], "notes": "invented"})
    info = merge_research.merge(path, "Unbound Open", data, now=NOW)
    assert info == strength.StrengthInformation()
    assert not (data / "information.json").exists()
    overrides = json.loads((data / "form_overrides.json").read_text(encoding="utf-8"))
    assert overrides == {"_h2h": [["Synthetic Alpha", "Cerúndolo", 5.0]]}


def test_a_failed_replacement_leaves_both_files_or_names_the_backup(data, monkeypatch):
    path = research(data / "research.json",
                    a={"withdrawals": [record("Synthetic Beta")],
                       "h2h": [["Synthetic Alpha", "Synthetic Beta", 5]]})
    real = os.replace
    fail = {"form_overrides.json"}

    def replace_file(source, target):
        if Path(target).name in fail:
            raise OSError("read-only")
        real(source, target)

    monkeypatch.setattr(information.os, "replace", replace_file)
    with pytest.raises(OSError, match="read-only"):
        merge_research.merge(path, TOURNAMENT, data, registry=registry(), now=NOW)
    assert sorted(item.name for item in data.iterdir()
                  if item.name != information.WRITERS_LOCK) == ["events.json", "research.json"]

    fit(data, {"synthetic alpha": 40.0})
    (data / "form_overrides.json").write_text('{"_h2h": []}')
    before = (data / "information.json").read_text()
    with pytest.raises(OSError, match="read-only"):
        merge_research.merge(path, TOURNAMENT, data, now=NOW + timedelta(hours=1))
    assert (data / "information.json").read_text() == before
    assert (data / "form_overrides.json").read_text() == '{"_h2h": []}'
    assert not [item for item in data.iterdir()
                if item.name.startswith(".") and item.name != information.WRITERS_LOCK]

    # Putting information.json back fails too, and so does every cleanup:
    # the error still says how to finish by hand.
    fail.add("information.json")
    calls = []

    def replace_once(source, target):
        calls.append(Path(target).name)
        if Path(target).name == "information.json" and calls.count("information.json") == 1:
            return real(source, target)
        return replace_file(source, target)

    def no_unlink(self, missing_ok=False):
        raise OSError("read-only")

    monkeypatch.setattr(information.os, "replace", replace_once)
    with monkeypatch.context() as frozen:
        frozen.setattr(Path, "unlink", no_unlink)
        with pytest.raises(RuntimeError, match=r"by hand: copy .*\.bak over .*information\.json") \
                as error:
            merge_research.merge(path, TOURNAMENT, data, now=NOW + timedelta(hours=2))
    backup = Path(str(error.value).split("by hand: copy ")[1].split(" over ")[0])
    assert backup.read_text() == before
    assert isinstance(error.value.__cause__, OSError)

    # A file that did not exist before and cannot be removed is named too.
    (data / "information.json").unlink()
    with monkeypatch.context() as frozen:
        frozen.setattr(Path, "unlink", no_unlink)
        calls.clear()
        with pytest.raises(RuntimeError, match=r"remove .*information\.json \(it did not exist"):
            merge_research.merge(path, TOURNAMENT, data, registry=registry(),
                                 now=NOW + timedelta(hours=3))


@pytest.mark.parametrize("writer", ["merge", "fit"])
def test_writers_hold_the_lock_from_read_to_replace(data, monkeypatch, writer):
    import fcntl

    held = []
    real = information.replace_together

    def replace_while_checking(writes):
        with open(data / information.WRITERS_LOCK, "a") as other:
            with pytest.raises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held.append(True)
        real(writes)

    monkeypatch.setattr(information, "replace_together", replace_while_checking)
    monkeypatch.setattr(merge_research, "replace_together", replace_while_checking)
    if writer == "merge":
        path = research(data / "research.json", a={"withdrawals": [record("Synthetic Beta")]})
        merge_research.merge(path, TOURNAMENT, data, registry=registry(), now=NOW)
    else:
        fit(data, {"synthetic alpha": 40.0})
    assert held == [True]
    # Released afterwards.
    with open(data / information.WRITERS_LOCK, "a") as other:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_a_failed_staging_write_keeps_its_own_error(tmp_path, monkeypatch):
    target = tmp_path / "information.json"
    target.write_text("old")

    class Full:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def write(self, data):
            raise OSError("disk full")

    def no_unlink(self, missing_ok=False):
        raise PermissionError("read-only")

    monkeypatch.setattr(information.os, "fdopen", lambda handle, mode: (os.close(handle), Full())[1])
    monkeypatch.setattr(Path, "unlink", no_unlink)
    with pytest.raises(OSError, match="disk full"):
        information.replace_together(((target, "new"),))
    assert target.read_text() == "old"


def test_research_needs_a_registry_binding_and_clean_overrides(data):
    path = research(data / "research.json", a={"withdrawals": [record("Synthetic Beta")]})
    with pytest.raises(InformationRefused, match="give a reviewed IdentityRegistry"):
        merge_research.merge(path, TOURNAMENT, data, now=NOW)
    with pytest.raises(InformationRefused, match="no reviewed canonical event"):
        merge_research.merge(path, "Synthetic Masters", data, registry=registry(), now=NOW)
    (data / "form_overrides.json").write_text('{"_withdrawals": ["Synthetic Beta"]}')
    with pytest.raises(ValueError, match="retired information keys"):
        merge_research.merge(path, TOURNAMENT, data, registry=registry(), now=NOW)
    assert not (data / "information.json").exists()


def test_writes_are_checked_against_the_file(data):
    reg = registry()
    fit(data, {"synthetic alpha": 40.0})
    with pytest.raises(InformationRefused, match="after this write"):
        fit(data, {"synthetic alpha": 41.0}, now=NOW - timedelta(seconds=1))
    with pytest.raises(InformationRefused, match="not 'Synthetic Masters'"):
        write_information(data / "information.json", norm, tournament="Synthetic Masters",
                          event_id=EVENT, registry=reg, observations=(), now=NOW,
                          revision="x")
    with pytest.raises(InformationRefused, match="not 'synthetic:other'"):
        write_information(data / "information.json", norm, tournament=TOURNAMENT,
                          event_id=EventId("synthetic:other"), registry=reg,
                          observations=(), now=NOW, revision="x")
    unlinked: Observation = replace(stored(data).observations[0], registry_revision="r0")
    with pytest.raises(ValueError, match="another registry"):
        write_information(data / "information.json", norm, tournament=TOURNAMENT,
                          event_id=EVENT, registry=reg, observations=(unlinked,), now=NOW,
                          revision="x")
    # A record already in the file that names another registry refuses too.
    document = json.loads((data / "information.json").read_text())
    snapshot = stored(data)
    document["snapshot"] = replace(
        snapshot, observations=(replace(snapshot.observations[0], registry_revision="r0"),)
    ).to_dict()
    (data / "information.json").write_text(json.dumps(document))
    with pytest.raises(ValueError, match="another registry"):
        fit(data, {"synthetic beta": 5.0}, now=NOW + timedelta(hours=1))
