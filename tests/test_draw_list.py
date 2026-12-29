"""Listing a round from a live draw page (#115), on invented pages and without a network."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from email.message import Message
import gzip
import io
import json
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request

import pytest

from tennis_api.evaluation.enwiki_run import PrivateOutputRefused
from tennis_api.ingestion.enwiki_dataset import build
from tennis_api.source_policy import LiveDrawsRefused, load_policy
from web_interface import draw_list as command
from web_interface.draw_list import (
    Answer, Api, DrawListRefused, Request, main, read_draw_page, read_places, write_round,
)
from web_interface.monitoring_run import match_id, read_matches

from test_enwiki_dataset import DRAW, PAGES, _raw

UTC = timezone.utc
NOW = datetime(2026, 1, 4, 12, tzinfo=UTC)
COMMITTED = load_policy(
    Path(__file__).resolve().parents[1] / "docs/data/historical_source_policy.json")
# The invented event is older than the owner's decision.
POLICY = {**COMMITTED, "monitoring_draws": {
    **COMMITTED["monitoring_draws"], "decided_on": "2026-01-01"}}
TITLE = "2026 Invented Open – Men's singles"
REQUEST = Request(TITLE, "2026-01-05", "hard", "ATP 250", 4, 1, "2026-01-05T11:00:00+11:00")
BIOGRAPHY = "Template:Infobox tennis biography"
PLAYERS = {"Alpha Invented": 10, "Beta Invented": 11, "Gamma Invented": 12, "Delta Invented": 13}
REDIRECTS = {TITLE: "2026 Invented Open – Singles", "Delta Alias": "Delta Invented"}


def bracket(*teams, size=4, names=("Semifinals", "Final"), extra=""):
    rows = [f"| RD{number}={name}" for number, name in enumerate(names, start=1)]
    rows += [f"| RD1-team{slot:02}={team}\n| RD1-score{slot:02}-1="
             for slot, team in enumerate(teams, start=1)]
    return f"{{{{{size}TeamBracket-Tennis3\n" + "\n".join(rows) + f"\n{extra}\n}}}}\n"


A, B, G, D = ("{{flagicon|AAA}} [[Alpha Invented|A Invented]]", "[[Beta Invented|B Invented]]",
              "[[Gamma Invented|G Invented]]", "[[Delta Alias|D Invented]]")
UPCOMING = "==Draw==\n" + bracket(A, B, G, D)


class Wikipedia:
    """The parts of the API the command uses, for invented pages."""

    def __init__(self, text, players=PLAYERS, not_players=(), before=()):
        self.text, self.players, self.not_players = text, players, not_players
        self.before = list(before)
        self.queries, self.waits = [], []

    def __call__(self, url):
        address, _, query = url.partition("?")
        assert address == "https://en.wikipedia.org/w/api.php"
        params = dict(urllib.parse.parse_qsl(query))
        self.queries.append(params)
        if self.before:
            return self.before.pop(0)
        asked = params["titles"].split("|") if "titles" in params else [REDIRECTS[TITLE]]
        ends = [REDIRECTS.get(title, title) for title in asked]
        found = {"redirects": [{"from": title, "to": REDIRECTS[title]}
                               for title in asked if title in REDIRECTS]}
        if params["prop"] == "info":
            found["pages"] = [{"pageid": 2, "ns": 0, "title": ends[0], "lastrevid": 77}]
        elif params["prop"] == "revisions":
            assert params["pageids"] == "2" and "titles" not in params
            found["pages"] = [{"pageid": 2, "ns": 0, "title": ends[0], "revisions": [{
                "revid": 77, "timestamp": "2026-01-04T10:00:00Z",
                "slots": {"main": {"contentmodel": "wikitext", "content": self.text}}}]}]
        else:
            found["pages"] = [
                {"ns": 0, "title": title, "missing": True} if title not in self.players else
                {"ns": 0, "title": title, "pageid": self.players[title], "lastrevid": 900,
                 **({} if title in self.not_players else
                    {"templates": [{"ns": 10, "title": BIOGRAPHY}]})}
                for title in dict.fromkeys(ends)]
        return answer({"batchcomplete": True, "query": found})


def answer(document, status=200, **headers):
    return Answer(status, headers, json.dumps(document).encode())


def busy(code="maxlag", **headers):
    return answer({"error": {"code": code}}, **headers)


@pytest.fixture
def out(tmp_path):
    return tmp_path / "round.json"


def run(wiki, out, request=REQUEST, now=NOW):
    return write_round(request, out, POLICY, send=wiki, sleep=wiki.waits.append, clock=lambda: now)


def reasons(summary):
    return [(item["reason"], item["players"]) for item in summary["left_out"]]


def changed(**changes):
    return Request(**{**REQUEST.__dict__, **changes})


# --- the file ---------------------------------------------------------------------------


def test_a_round_is_written_as_the_log_stage_reads_it(out):
    wiki = Wikipedia(UPCOMING)
    summary = run(wiki, out)
    ((event, fixtures),) = read_matches(out, NOW)
    assert (event.event_id, event.name) == ("enwiki-draw:2", "2026 Invented Open – Singles")
    assert [fixture.players for fixture in fixtures] == [
        ("enwiki:10", "enwiki:11"), ("enwiki:12", "enwiki:13")]
    assert {fixture.starts_at.isoformat() for fixture in fixtures} == {REQUEST.starts_at}
    assert (summary["listed"], summary["left_out"], summary["requests"]) == (2, [], 3)
    source = json.loads((out.parent / "round.source.json").read_text())
    assert (source["revision_id"], source["read_at"]) == (77, NOW.isoformat())
    assert source["article"].endswith("curid=2&oldid=77")
    assert source["policy_version"] == POLICY["policy_version"]
    assert source["matches"][1]["players"][1] == {
        "shown_as": "D Invented", "article": "Delta Invented", "page_id": 13}
    assert {page["revision_id"] for page in source["player_pages"]} == {900}
    assert [page["page_id"] for page in source["player_pages"]] == [10, 11, 13, 12]
    for path in (out, out.parent / "round.source.json"):
        assert path.stat().st_mode & 0o077 == 0


def test_the_ids_are_those_of_the_later_dump(out, tmp_path):
    run(Wikipedia(UPCOMING), out)
    ((event, fixtures),) = read_matches(out, NOW)
    folder = tmp_path / "raw"
    folder.mkdir()
    root, manifest = _raw(folder, PAGES)
    dataset = build(manifest, root).dataset
    later = {match_id(match.event_id, (match.player1_id, match.player2_id))
             for match in dataset.matches if match.round_number == 1}
    assert {match_id(event.event_id, fixture.players) for fixture in fixtures} == later
    (played,) = dataset.events
    for fact in ("event_id", "name", "start_date", "end_date", "surface", "best_of",
                 "round_count", "level"):
        assert getattr(event, fact) == getattr(played, fact)


def test_nothing_is_replaced(out):
    out.write_text("mine")
    with pytest.raises(DrawListRefused, match="new file"):
        run(Wikipedia(UPCOMING), out)
    out.unlink()
    beside = out.parent / "round.source.json"
    beside.write_text("mine")
    with pytest.raises(DrawListRefused, match="new file"):
        run(Wikipedia(UPCOMING), out)
    assert beside.read_text() == "mine" and not out.exists()


def test_a_file_that_appears_meanwhile_is_kept(out, monkeypatch):
    publish = command._publish

    def racing(path, data):
        if path.name == out.name:
            out.write_text("mine")
        publish(path, data)

    monkeypatch.setattr(command, "_publish", racing)
    with pytest.raises(command.MonitoringRefused, match="new file"):
        run(Wikipedia(UPCOMING), out)
    assert out.read_text() == "mine" and [path.name for path in out.parent.iterdir()] == [out.name]


def test_an_interruption_after_the_list_keeps_its_record(out, monkeypatch):
    publish = command._publish

    def interrupted(path, data):
        publish(path, data)
        if path.name == out.name:
            raise KeyboardInterrupt

    monkeypatch.setattr(command, "_publish", interrupted)
    with pytest.raises(KeyboardInterrupt):
        run(Wikipedia(UPCOMING), out)
    assert out.exists() and out.with_name("round.source.json").exists()


def test_the_list_cannot_be_written_where_it_could_be_committed():
    wiki = Wikipedia(UPCOMING)
    with pytest.raises(PrivateOutputRefused):
        run(wiki, Path(command.__file__).with_name("round.json"))
    assert not wiki.queries


# --- what is left out -----------------------------------------------------------------------


@pytest.mark.parametrize("team, reason, name", [
    ("", "place_empty", None),
    ("{{flagicon|}} &nbsp;", "place_empty", None),
    ("{{flagicon|}} Qualifier", "qualifier_not_filled_in", "Qualifier"),
    ("[[2026 Invented Open – Qualifying|Qualifier 3]]", "qualifier_not_filled_in", "Qualifier 3"),
    ("TBD", "qualifier_not_filled_in", "TBD"),
    ("G Invented", "player_not_linked", "G Invented"),
    ("[[Nobody Invented|N Invented]]", "player_without_article", "N Invented"),
    ("[[Beta Invented (city)|B Invented]]", "link_is_not_a_tennis_player", "B Invented"),
    ("[[Delta Invented|D Invented]]", "same_player_twice", "D Invented"),
    ("{{unknown|G Invented}}", "row_unreadable", None),
])
def test_an_unknown_player_is_named_not_guessed(out, team, reason, name):
    wiki = Wikipedia(bracket(A, B, team, D), {**PLAYERS, "Beta Invented (city)": 14},
                     not_players={"Beta Invented (city)"})
    summary = run(wiki, out)
    ((_, fixtures),) = read_matches(out, NOW)
    assert [fixture.players for fixture in fixtures] == [("enwiki:10", "enwiki:11")]
    assert reasons(summary) == [(reason, [name, "D Invented"])]


def test_a_bye_is_not_a_match(out):
    summary = run(Wikipedia(bracket(A, "Bye", G, D)), out)
    assert (summary["listed"], summary["byes"], summary["left_out"]) == (1, 1, [])


@pytest.mark.parametrize("text", [
    bracket("'''" + A + "'''", B, G, D),
    bracket(A, B, G, D, extra="| RD1-score01-2=3"),
    bracket(A, B, G, D, extra="| RD1-score02-1=w/o"),
    bracket(A, B, G, D, extra="| RD2-team01=[[Alpha Invented]]"),
    # The next round names the player by another link that ends at the same article.
    bracket(D, B, G, A, extra="| RD2-team01=[[Delta Invented]]"),
    # It may also name them without a link, or in a way that matches nobody.
    bracket(A, B, G, D, extra="| RD2-team01=Alpha Invented"),
    bracket(A, B, G, D, extra="| RD2-team01=A. I."),
])
def test_a_match_with_a_result_or_score_is_reported(out, text):
    summary = run(Wikipedia(text), out)
    assert summary["listed"] == 1
    assert summary["left_out_by_reason"] == {"already_has_result_or_score": 1}


def test_a_finished_round_leaves_only_the_source_record(out):
    summary = run(Wikipedia(DRAW), out)
    assert (summary["listed"], summary["file"]) == (0, None)
    assert summary["left_out_by_reason"] == {"already_has_result_or_score": 2}
    (path,) = out.parent.iterdir()
    record = json.loads(path.read_text())
    assert (path.name, record["revision_id"], record["matches"], record["matches_sha256"]) == (
        summary["source_file"], 77, [], None)


def test_places_the_page_does_not_mention_are_reported(out):
    summary = run(Wikipedia(bracket(A, B)), out)
    assert summary["listed"] == 1 and reasons(summary) == [("place_empty", [None, None])]
    places, _ = read_places(bracket(A, B).replace("-Tennis3", "-Tennis3-Byes"), 2)
    assert [place.bye for place in places if place.round_number == 1] == [False, True]


def test_a_plain_name_in_the_finals_bracket_counts_as_advanced(out):
    text = ("==Finals==\n" + bracket("Alpha Invented", "", names=("Final",), size=2)
            + "==Section 1==\n" + bracket(A, B, names=("Semifinals",), size=2)
            + "==Section 2==\n" + bracket(G, D, names=("Semifinals",), size=2))
    summary = run(Wikipedia(text), out)
    assert summary["listed"] == 1
    assert reasons(summary) == [("already_has_result_or_score", ["A Invented", "B Invented"])]


@pytest.mark.parametrize("name, listed", [
    ("A. I.", 0), ("[[Nobody Invented|N Invented]]", 0), ("Qualifier", 2), ("", 2)])
def test_a_finals_name_that_fits_nobody_holds_back_every_possible_match(out, name, listed):
    text = ("==Finals==\n" + bracket(name, "", names=("Final",), size=2)
            + "==Section 1==\n" + bracket(A, B, names=("Semifinals",), size=2)
            + "==Section 2==\n" + bracket(G, D, names=("Semifinals",), size=2))
    summary = run(Wikipedia(text), out)
    assert summary["listed"] == listed
    assert summary["left_out_by_reason"] == (
        {} if listed else {"next_round_name_unclear": 2})


def test_an_empty_overview_beside_the_sections_is_ignored_and_a_filled_one_refused(out):
    sections = ("==Section 1==\n" + bracket(A, B, names=("Semifinals",), size=2)
                + "==Section 2==\n" + bracket(G, D, names=("Semifinals",), size=2))
    with pytest.raises(DrawListRefused, match="room for 8 players"):
        run(Wikipedia(bracket(A, B, G, D) + sections), out)
    summary = run(Wikipedia(bracket("", "", "", "") + sections), out)
    assert (summary["listed"], summary["left_out"]) == (2, [])


def test_players_outside_the_places_of_their_bracket_are_refused(out):
    # One readable pair, in places 5 and 6 of a bracket for four.
    text = bracket("", "", "", "", A, B)
    with pytest.raises(DrawListRefused, match="outside its own places"):
        run(Wikipedia(text), out)
    assert not list(out.parent.iterdir())


@pytest.mark.parametrize("finals", [
    bracket(A, B, G, D, names=("Final",)),
    bracket(A, B, names=("Final",), size=2) + bracket(G, D, names=("Final",), size=2),
])
def test_more_players_than_a_later_round_has_are_refused(out, finals):
    with pytest.raises(DrawListRefused, match="room for 4 players in round 2"):
        run(Wikipedia(finals), out, changed(round_number=2))
    assert not list(out.parent.iterdir())


BRONZE = bracket(B, D, names=("Bronze medal match",), size=2)


@pytest.mark.parametrize("text", [
    bracket(A, B, G, D, extra=f"| RD2-team01={A}\n| RD2-team02={G}\n"
                              f"| 3rd=Bronze medal match\n| 3rd-team1={B}\n| 3rd-team2={D}"),
    bracket(A, B, G, D, names=("Semifinals",))
    + bracket(A, G, names=("Final",), size=2) + BRONZE,
])
def test_a_third_place_match_is_listed_beside_the_final(out, text):
    summary = run(Wikipedia(text), out, changed(round_number=2))
    ((_, fixtures),) = read_matches(out, NOW)
    assert {f.players for f in fixtures} == {("enwiki:10", "enwiki:12"), ("enwiki:11", "enwiki:13")}
    assert summary["listed"] == 2


def test_two_finals_are_refused_even_beside_a_third_place_match(out):
    text = (bracket(A, B, G, D, names=("Semifinals",)) + BRONZE
            + 2 * bracket(A, G, names=("Final",), size=2))
    with pytest.raises(DrawListRefused, match="room for 4 players in round 2"):
        run(Wikipedia(text), out, changed(round_number=2))


INSIDE = f"| 3rd-team1={A}\n| 3rd-team2={G}\n"


@pytest.mark.parametrize("text, message", [
    (bracket("", "", "", "") + BRONZE + bracket(A, G, names=("Third place",), size=2),
     "more than one third-place"),
    (bracket("", "", "", "", extra="| RD2-team01=\n| RD2-team02=\n" + INSIDE) + BRONZE,
     "more than one third-place"),
    # A whole draw and a separate final that name different finalists.
    (bracket("", "", "", "", extra=f"| RD2-team01={A}\n| RD2-team02={G}\n")
     + bracket(B, D, names=("Final",), size=2), "more matches"),
    # The same beside a third-place match that is empty or already played.
    (bracket("", "", "", "", extra=f"| RD2-team01={A}\n| RD2-team02={G}\n")
     + bracket(B, D, names=("Final",), size=2) + bracket("", "", names=("Third place",), size=2),
     "more matches"),
    (bracket("", "", "", "", extra=f"| RD2-team01={A}\n| RD2-team02={G}\n")
     + bracket(B, D, names=("Final",), size=2)
     + bracket(f"'''{A}'''", B, names=("Third place",), size=2), "more matches"),
    # A third-place match belongs beside the final only.
    (bracket(A, B, names=("Semifinals",), size=2, extra=INSIDE)
     + bracket(G, D, names=("Semifinals",), size=2), "outside its own places"),
])
def test_a_final_stage_with_an_extra_match_is_refused(out, text, message):
    with pytest.raises(DrawListRefused, match=message):
        run(Wikipedia(text), out, changed(round_number=2))
    assert not list(out.parent.iterdir())


def test_the_first_round_leaves_room_for_the_byes_of_the_typed_size(out):
    for first in (B, "Qualifier", f"{B}\n| RD1-score01-1=6"):  # also unknown or already played
        with pytest.raises(DrawListRefused, match="more matches"):
            run(Wikipedia(bracket(A, first, G, D)), out, changed(places=3))
    assert not list(out.parent.iterdir())
    summary = run(Wikipedia(bracket(A, "Bye", G, D)), out, changed(places=3))
    assert (summary["listed"], summary["byes"]) == (1, 1)


@pytest.mark.parametrize("again, left_out", [
    (D, {}), ("[[Delta Invented|D Invented]]", {}),
    ("D Invented", {"player_in_two_matches": 1, "player_not_linked": 1})])
def test_a_first_round_match_shown_again_counts_once(out, again, left_out):
    # Two halves show the same match, also under the player's other title or without a link.
    text = (bracket(G, D, names=("Semifinals",), size=2)
            + bracket(again, G, names=("Semifinals",), size=2))
    assert run(Wikipedia(text), out, changed(places=3))["left_out_by_reason"] == left_out


def test_different_players_shown_under_one_name_are_two_matches(out):
    text = bracket(A, B, "[[Gamma Invented|A Invented]]", D)
    with pytest.raises(DrawListRefused, match="more matches"):
        run(Wikipedia(text), out, changed(places=3))
    assert run(Wikipedia(text), out)["listed"] == 2


def test_an_empty_place_that_may_be_a_bye_does_not_refuse_the_round(out):
    summary = run(Wikipedia(bracket(A, "", G, D)), out, changed(places=3))
    assert (summary["listed"], summary["left_out_by_reason"]) == (1, {"place_empty": 1})


def test_a_player_shown_in_two_matches_is_left_out(out):
    summary = run(Wikipedia(bracket(A, B, A, D)), out)
    assert summary["left_out_by_reason"] == {"player_in_two_matches": 2} and not out.exists()


# --- where a bracket goes ----------------------------------------------------------------------


SECTIONS = ("==Finals==\n" + bracket(A, G, names=("Final",), size=2)
            + "==Section 1==\n" + bracket(A, B, names=("Semifinals",), size=2)
            + "==Section 2==\n" + bracket(G, D, names=("[[Semi-finals]]",), size=2)
            + "==Qualifying==\n" + bracket(A, D, G, B))


def test_sections_and_finals_are_placed_by_their_round_names():
    places, left_out = read_places(SECTIONS, 2)
    assert [(place.bracket, place.round_number) for place in places] == [(0, 2), (1, 1), (2, 1)]
    assert left_out == []


def test_the_final_of_a_sectioned_draw(out):
    summary = run(Wikipedia(SECTIONS), out,
                  changed(round_number=2, starts_at="2026-01-11T14:00:00+11:00"))
    ((_, fixtures),) = read_matches(out, NOW)
    assert [(f.players, f.round_number) for f in fixtures] == [(("enwiki:10", "enwiki:12"), 2)]
    assert summary["left_out"] == []


def test_a_repeated_pair_is_listed_once(out):
    # The finals bracket shows a semifinal again, under the player's other title.
    text = (bracket(G, "[[Delta Invented|D Invented]]", names=("Semifinals", "Final"))
            + "==Section 1==\n" + bracket(A, B, names=("Final",), size=2)
            + "==Section 2==\n" + bracket(D, G, names=("Semifinals",), size=2))
    places, _ = read_places(text.replace("4TeamBracket", "2TeamBracket"), 2)
    players = command.read_players(
        Api(Wikipedia(text), lambda _: None, lambda: NOW), command.linked(places, 1))
    listed, left_out, _ = command.list_round(places, 1, players, 2)
    assert [item.page_ids for item in listed] == [(12, 13)] and left_out == []


def test_a_bracket_without_clear_round_names_is_left_out():
    unnamed = SECTIONS.replace("[[Semi-finals]]", "Group B")
    places, left_out = read_places(unnamed, 2)
    assert {place.bracket for place in places} == {0, 1}
    assert [(item.bracket, item.reason) for item in left_out] == [(2, "bracket_round_names_unclear")]


@pytest.mark.parametrize("places", [2, 8, 32])
def test_a_wrong_draw_size_is_refused(out, places):
    first = "First round" if places != 2 else "Final"
    text = bracket(A, B, G, D, names=(first,), extra="| RD2-team01=\n| RD2-team02=")
    with pytest.raises(DrawListRefused):
        run(Wikipedia(text), out, changed(places=places))
    assert not out.exists()


def test_a_draw_named_from_its_end_does_not_fit_a_larger_size(out):
    # "Semifinals" and "Final" can be placed in a draw of any size.
    with pytest.raises(DrawListRefused, match="room for 0 players in round 1"):
        run(Wikipedia(UPCOMING), out, changed(places=8, round_number=2))
    assert not out.exists()


def test_the_season_finals_open_with_their_semifinals(out):
    finals = changed(level="ATP Finals", places=8, round_number=2)
    assert run(Wikipedia(UPCOMING), out, finals)["listed"] == 2
    with pytest.raises(DrawListRefused, match="room for 0 players in round 2"):
        run(Wikipedia(bracket(A, B, names=("Final",), size=2)), out.with_name("other.json"), finals)


def test_a_page_without_a_draw_is_refused(out):
    with pytest.raises(DrawListRefused, match="no draw"):
        run(Wikipedia("The draw is made on Friday."), out)


# --- what the operator types ---------------------------------------------------------------------


@pytest.mark.parametrize("changes, message", [
    ({"starts_at": "2026-01-05T11:00:00"}, "time zone"),
    ({"starts_at": "tomorrow"}, "typed event"),
    ({"starts_at": "2026-03-05T11:00:00+00:00"}, "outside its event"),
    ({"starts_at": "2026-01-04T12:00:00+00:00"}, "has passed"),
    ({"round_number": 3}, "round_number"),
    ({"places": 1}, "places"),
    ({"surface": "ice"}, "ice"),
    ({"start_date": "5 January"}, "typed event"),
    ({"level": "ATP Finals", "places": 8}, "group match"),
    ({"draw": "2026 Invented Open – Women's singles"}, "not a men's singles"),
    ({"draw": "2026 Invented Open – Men's singles qualifying"}, "not a men's singles"),
    ({"draw": "One|2026 Invented Open – Singles"}, "one article"),
])
def test_a_wrong_entry_is_refused_before_any_request(out, changes, message):
    wiki = Wikipedia(UPCOMING)
    with pytest.raises(DrawListRefused, match=message):
        run(wiki, out, changed(**changes))
    assert not wiki.queries and not list(out.parent.iterdir())


def test_a_round_that_starts_while_reading_is_refused(out):
    moments = iter([NOW] * 3)
    start = datetime.fromisoformat(REQUEST.starts_at)
    with pytest.raises(DrawListRefused, match="has passed"):
        write_round(REQUEST, out, POLICY, send=Wikipedia(UPCOMING), sleep=lambda _: None,
                    clock=lambda: next(moments, start))
    assert not list(out.parent.iterdir())


def test_the_policy_is_asked_first(out):
    wiki = Wikipedia(UPCOMING)
    policy = {key: value for key, value in POLICY.items() if key != "monitoring_draws"}
    with pytest.raises(LiveDrawsRefused):
        write_round(REQUEST, out, policy, send=wiki, sleep=wiki.waits.append, clock=lambda: NOW)
    assert not wiki.queries


# --- the API --------------------------------------------------------------------------------------


def test_requests_are_few_polite_and_spaced(out):
    wiki = Wikipedia(UPCOMING)
    run(wiki, out)
    where, text, players = wiki.queries
    assert {query["maxlag"] for query in wiki.queries} == {"5"}
    assert where["titles"] == TITLE and "rvprop" not in where
    assert "content" in text["rvprop"]
    assert players["titles"].split("|") == [
        "Alpha Invented", "Beta Invented", "Delta Alias", "Gamma Invented"]
    assert "rvprop" not in players  # no player article's text is read
    assert wiki.waits == [command.PAUSE_SECONDS] * 2


@pytest.mark.parametrize("answers, waits", [
    ([busy(**{"retry-after": "7"})], [7.0]),
    ([busy(**{"retry-after": "0"})], [5.0]),
    ([busy("ratelimited"), Answer(429, {}, b"")], [5.0, 10.0]),
    ([Answer(503, {"retry-after": "Sun, 04 Jan 2026 12:00:30 GMT"}, b"")], [30.0]),
])
def test_a_busy_answer_is_retried_after_the_wait_it_asks_for(out, answers, waits):
    wiki = Wikipedia(UPCOMING, before=answers)
    assert run(wiki, out)["listed"] == 2
    assert [wait for wait in wiki.waits if wait != command.PAUSE_SECONDS] == waits


@pytest.mark.parametrize("answers, message, requests", [
    ([busy()] * 9, "still busy", 3),
    ([Answer(429, {"retry-after": "3600"}, b"")], "3600 seconds", 1),
    ([Answer(503, {}, b"")], "503", 1),
    ([Answer(403, {"retry-after": "5"}, b"")], "403", 1),
    ([Answer(302, {}, b"")], "302", 1),
    ([busy("badvalue")], "badvalue", 1),
    ([Answer(200, {}, b"<html>")], "cannot be read", 1),
    ([answer({"query": {"pages": []}, "continue": {}})], "incomplete", 1),
    ([answer({"query": {"pages": []}})], "exactly one", 1),
    ([answer({"query": {"pages": [{"ns": 0, "title": TITLE, "missing": True}]}})], "no article", 1),
    ([answer({"query": {"pages": [{"ns": 0, "title": TITLE}]}})], "lacks", 1),
])
def test_any_other_answer_stops_cleanly(out, answers, message, requests):
    wiki = Wikipedia(UPCOMING, before=answers)
    with pytest.raises(DrawListRefused, match=message):
        run(wiki, out)
    assert len(wiki.queries) == requests and not list(out.parent.iterdir())


def test_a_redirect_to_another_kind_of_page_is_refused_before_its_text_is_read(monkeypatch):
    monkeypatch.setitem(REDIRECTS, TITLE, "2026 Invented Open")
    wiki = Wikipedia(UPCOMING)
    with pytest.raises(DrawListRefused, match="not a men's singles"):
        read_draw_page(Api(wiki, lambda _: None, lambda: NOW), TITLE)
    assert [query["prop"] for query in wiki.queries] == ["info"]


@pytest.mark.parametrize("target", [
    "2025 Invented Open – Men's singles", "2026 Other Open – Singles"])
def test_a_redirect_to_another_event_is_refused_before_its_text_is_read(out, monkeypatch, target):
    monkeypatch.setitem(REDIRECTS, TITLE, target)
    wiki = Wikipedia(UPCOMING)
    with pytest.raises(DrawListRefused, match="now leads to"):
        run(wiki, out)
    assert [query["prop"] for query in wiki.queries] == ["info"]
    assert not list(out.parent.iterdir())


class Opened(io.BytesIO):
    status = 200

    def __init__(self, data, **headers):
        super().__init__(data)
        self.headers = Message()
        for name, value in headers.items():
            self.headers[name.replace("_", "-")] = value


def test_the_request_names_the_project_page_and_no_email(monkeypatch):
    seen = []

    def fake_open(self, request, timeout):
        seen.append(request)
        return Opened(gzip.compress(b"{}"), content_encoding="gzip", retry_after="4")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", fake_open)
    found = command.send("https://en.wikipedia.org/w/api.php?action=query")
    assert (found.status, found.body, found.headers["retry-after"]) == (200, b"{}", "4")
    agent = seen[0].get_header("User-agent")
    assert "https://github.com/chambsnoah/Tennis-Prediction" in agent and "@" not in agent
    assert seen[0].get_method() == "GET"


@pytest.mark.parametrize("failure, status", [
    (urllib.error.HTTPError("u", 429, "busy", Message(), None), 429),
    (urllib.error.URLError("down"), None), (TimeoutError(), None),
])
def test_a_failed_connection_is_a_refusal_and_an_http_error_an_answer(monkeypatch, failure, status):
    def fake_open(self, request, timeout):
        raise failure

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", fake_open)
    if status is None:
        with pytest.raises(DrawListRefused, match="could not be read"):
            command.send("https://en.wikipedia.org/w/api.php")
    else:
        assert command.send("https://en.wikipedia.org/w/api.php").status == status


def test_an_oversized_answer_is_refused(monkeypatch):
    monkeypatch.setattr(command, "ANSWER_BYTES", 1000)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", lambda self, request, timeout: Opened(
        gzip.compress(b"0" * 100_000), content_encoding="gzip"))
    with pytest.raises(DrawListRefused, match="too large"):
        command.send("https://en.wikipedia.org/w/api.php")


# --- the command line ------------------------------------------------------------------------------


def arguments(out, starts_at):
    start = datetime.fromisoformat(starts_at).date()
    monday = start - timedelta(days=start.weekday())
    return ["--draw", TITLE, "--start-date", monday.isoformat(), "--surface", "hard",
            "--level", "ATP 250", "--places", "4", "--round", "1", "--starts-at", starts_at,
            "--out", str(out)]


def test_the_command_prints_what_it_did(out, monkeypatch, capsys):
    soon = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    monkeypatch.setattr(command.time, "sleep", lambda _: None)
    for text, code in ((UPCOMING, 0), (DRAW, 1)):
        wiki = Wikipedia(text)
        monkeypatch.setattr(command.write_round, "__kwdefaults__",
                            {**command.write_round.__kwdefaults__, "send": wiki})
        target = out if code == 0 else out.with_name("other.json")
        assert main(arguments(target, soon)) == code
        printed = capsys.readouterr()
        assert json.loads(printed.out)["listed"] == (2 if code == 0 else 0)
        assert target.exists() == (code == 0)
    assert "only the source record" in printed.err
    assert main(arguments(out, soon)) == 1
    assert "new file" in capsys.readouterr().err


def test_the_live_draws_decision_is_in_force_today():
    assert command.require_live_draws(COMMITTED, date(2026, 12, 25))
