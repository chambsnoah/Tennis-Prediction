"""Offline tests for turning parsed draws into canonical records (#10).

Every player, page id and score here is invented.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from tennis_api.ingestion.draw_adapter import (
    DumpPage,
    adapt_draw,
    player_id,
    resolve,
    round_label,
)
from tennis_api.ingestion.season_calendar import ScheduleEntry
from tennis_api.ingestion.wikitext_draws import (
    DrawEntrant,
    DrawMatch,
    DrawProblem,
    DrawStatus,
    ParsedDraw,
    SetScore,
)
from tennis_api.models.canonical import MatchStatus, Surface

RETRIEVED = datetime(2031, 12, 14, 12, 0, tzinfo=timezone.utc)
SOURCE = ("enwiki_atp_singles_draws", "enwiki-20311201")
DRAW_PAGE = DumpPage(900, 9000, "2031 Invented Open – Singles", 0, None, RETRIEVED)
NAMES = ["Ann", "Ben", "Cal", "Dov", "Eli", "Fay", "Gus", "Hal"]


def _pages(*extra: DumpPage) -> dict[str, DumpPage]:
    pages = {
        f"Player {name}": DumpPage(100 + n, 1000 + n, f"Player {name}", 0, None, RETRIEVED, True)
        for n, name in enumerate(NAMES)
    }
    pages.update({page.title: page for page in extra})
    return pages


def _who(name: str, link: str | None = "") -> DrawEntrant:
    return DrawEntrant(name, f"Player {name}" if link == "" else link, None)


def _won(*games: tuple[int, int]) -> tuple[SetScore, ...]:
    return tuple(SetScore(w, l) for w, l in games)


def _match(bracket, rnd, number, winner, loser, sets=((6, 3), (6, 4)), name=None,
           status=DrawStatus.COMPLETED):
    w = winner if isinstance(winner, DrawEntrant) else _who(winner)
    l = loser if isinstance(loser, DrawEntrant) else _who(loser)
    return DrawMatch(bracket, rnd, name, number, w, l, status, _won(*sets))


def _eight() -> list[DrawMatch]:
    """One bracket of eight: Ann beats everyone."""
    return [
        _match(0, 1, 1, "Ann", "Ben"), _match(0, 1, 2, "Cal", "Dov"),
        _match(0, 1, 3, "Eli", "Fay"), _match(0, 1, 4, "Gus", "Hal"),
        _match(0, 2, 1, "Ann", "Cal"), _match(0, 2, 2, "Eli", "Gus"),
        _match(0, 3, 1, "Ann", "Eli", ((6, 4), (3, 6), (7, 5))),
    ]


def _entry(category="ATP Tour 250", size=8, weeks=(date(2031, 3, 3),), surface="clay"):
    return ScheduleEntry(DRAW_PAGE.title, weeks, category, surface, False, size)


def _adapt(matches, entry=None, pages=None, quarantined=()):
    draw = ParsedDraw(tuple(matches), 0, 0, tuple(quarantined))
    return adapt_draw(DRAW_PAGE.title, DRAW_PAGE, draw, entry or _entry(), pages or _pages(), SOURCE)


def test_aliases_resolve_to_one_page_id_and_loops_to_none():
    pages = _pages(
        DumpPage(200, 2000, "Ann Alias", 0, "Ann Older Alias", RETRIEVED),
        DumpPage(201, 2001, "Ann Older Alias", 0, "Player Ann", RETRIEVED),
        DumpPage(202, 2002, "Loop A", 0, "Loop B", RETRIEVED),
        DumpPage(203, 2003, "Loop B", 0, "Loop A", RETRIEVED),
    )
    assert resolve("ann_Alias#Career", pages) is pages["Player Ann"]
    assert player_id(_who("A", "Ann Alias"), pages) == player_id(_who("Ann"), pages) == "enwiki:100"
    assert resolve("Loop A", pages) is None


def test_entrants_that_cannot_be_resolved_say_why():
    pages = _pages(DumpPage(300, 3000, "A City", 0, None, RETRIEVED, False))
    assert player_id(_who("X", None), pages) == "entrant_unlinked"
    assert player_id(_who("X", "Nobody Here"), pages) == "entrant_not_in_dump"
    assert player_id(_who("X", "A City"), pages) == "entrant_not_a_tennis_biography"


@pytest.mark.parametrize(
    ("name", "label"),
    [
        ("First round", ("start", 1)), ("Round 3", ("start", 3)),
        ("Quarter-finals", ("end", 2)), ("Semifinal", ("end", 1)),
        ("[[2031 Invented Open – Singles final|Final]]", ("end", 0)),
        ("Final <ref>{{cite web|title=x}}</ref>", ("end", 0)),
        ("Bronze-medal match", ("end", 0)), ("Round of 16", ("end", 3)), ("Round of 128", ("end", 6)),
        ("Round of 12", None), ("Round of 1", None),
        ("Group stage", None), (None, None),
    ],
)
def test_round_labels(name, label):
    assert round_label(name) == label


def test_an_eight_draw_becomes_an_event_and_seven_matches():
    adapted = _adapt(_eight())
    event = adapted.event
    assert event is not None and adapted.problems == ()
    assert (event.event_id, event.start_date, event.end_date) == (
        "enwiki-draw:900", date(2031, 3, 3), date(2031, 3, 9)
    )
    assert (event.surface, event.best_of, event.round_count, event.level) == (
        Surface.CLAY, 3, 3, "ATP Tour 250"
    )
    assert event.provenance.source_record_id == "900-9000"
    final = next(m for m in adapted.matches if m.round_number == 3)
    assert final.match_id == "enwiki-draw:900.0.3.1"
    assert (final.player1_id, final.player2_id, final.winner_id) == (
        "enwiki:100", "enwiki:104", "enwiki:100"
    )
    assert final.score is not None and final.score.sets == ((6, 4), (3, 6), (7, 5))
    assert final.occurred_at is None and final.event_start_date == date(2031, 3, 3)


def test_the_schedule_is_known_the_day_before_and_results_the_day_after():
    adapted = _adapt(_eight())
    event = adapted.event
    assert event is not None
    # Policy 2026-12-15.1: the event's schedule facts at 00:00 UTC the day
    # before it starts, so they are known when the harness predicts it.
    assert event.provenance.available_at == datetime(2031, 3, 2, tzinfo=timezone.utc)
    assert event.provenance.observed_at == date(2031, 3, 2)
    assert event.provenance.available_at < datetime(2031, 3, 3, tzinfo=timezone.utc)
    # Results stay unknown until the day after the event ends.
    for match in adapted.matches:
        assert match.provenance.available_at == datetime(2031, 3, 10, tzinfo=timezone.utc)
        assert match.provenance.observed_at == date(2031, 3, 9)
        assert match.provenance.source_record_id == "900-9000"
        assert match.provenance.ingested_at == RETRIEVED


def test_a_draw_size_counted_from_the_results_is_known_only_after_the_event():
    # No size in the schedule row: the eight players in the completed draw
    # give the size, so the round count is a result-derived fact (#99).
    adapted = _adapt(_eight(), entry=_entry(size=None))
    event = adapted.event
    assert event is not None and event.round_count == 3
    assert event.end_date == date(2031, 3, 9)
    assert event.provenance.available_at == datetime(2031, 3, 10, tzinfo=timezone.utc)
    assert event.provenance.observed_at == date(2031, 3, 10)
    # Not readable at the event's prediction cutoff, so never a target.
    with pytest.raises(ValueError):
        event.provenance.require_available(datetime(2031, 3, 3, tzinfo=timezone.utc))
    for match in adapted.matches:
        assert match.provenance.available_at == event.provenance.available_at


def test_scores_follow_player_order_not_the_winner():
    adapted = _adapt([_match(0, 1, 1, "Hal", "Ann", ((6, 1), (7, 6)))], _entry(size=2))
    (match,) = adapted.matches
    assert (match.player1_id, match.winner_id) == ("enwiki:100", "enwiki:107")
    assert match.score is not None and match.score.sets == ((1, 6), (6, 7))


def test_walkovers_and_retirements():
    matches = _eight()
    matches[0] = _match(0, 1, 1, "Ann", "Ben", (), status=DrawStatus.WALKOVER)
    matches[1] = _match(0, 1, 2, "Cal", "Dov", ((6, 2), (2, 1)), status=DrawStatus.RETIRED)
    adapted = _adapt(matches)
    walkover = next(m for m in adapted.matches if m.match_id.endswith(".0.1.1"))
    retired = next(m for m in adapted.matches if m.match_id.endswith(".0.1.2"))
    assert (walkover.status, walkover.score, walkover.withdrawn_player_id) == (
        MatchStatus.WALKOVER, None, "enwiki:101"
    )
    assert retired.status is MatchStatus.RETIRED
    assert retired.score is not None and retired.score.sets == ((6, 2), (2, 1))


def test_grand_slams_are_best_of_five_and_last_two_weeks():
    matches = [_match(0, 1, 1, "Ann", "Ben", ((6, 3), (6, 4), (6, 2)))]
    adapted = _adapt(matches, _entry(category="Grand Slam", size=128))
    assert adapted.event is not None
    assert (adapted.event.best_of, adapted.event.round_count) == (5, 7)
    assert adapted.event.end_date == date(2031, 3, 16)
    assert adapted.matches[0].best_of == 5


def test_a_three_set_win_outside_a_slam_is_best_of_five():
    matches = _eight()
    matches[-1] = _match(0, 3, 1, "Ann", "Eli", ((6, 4), (3, 6), (6, 7), (6, 2), (6, 1)))
    adapted = _adapt(matches)
    final = next(m for m in adapted.matches if m.round_number == 3)
    assert adapted.event is not None and adapted.event.best_of == 3
    assert final.best_of == 5


def _sections_and_finals(labels: bool) -> list[DrawMatch]:
    """Two four-player sections, then a Finals bracket placed first."""
    finals = [_match(0, 1, 1, "Ann", "Eli", name="Final" if labels else None)]
    top = [
        _match(1, 1, 1, "Ann", "Ben", name="First round" if labels else None),
        _match(1, 1, 2, "Cal", "Dov", name="First round" if labels else None),
        _match(1, 2, 1, "Ann", "Cal", name="Semifinals" if labels else None),
    ]
    bottom = [
        _match(2, 1, 1, "Eli", "Fay"), _match(2, 1, 2, "Gus", "Hal"),
        _match(2, 2, 1, "Eli", "Gus"),
    ]
    return finals + top + bottom


@pytest.mark.parametrize("labels", [True, False])
def test_a_finals_bracket_ends_at_the_last_round(labels):
    adapted = _adapt(_sections_and_finals(labels))
    assert adapted.problems == ()
    rounds = sorted((m.round_number, m.match_id) for m in adapted.matches)
    assert rounds[-1] == (3, "enwiki-draw:900.0.1.1")
    assert [r for r, _ in rounds] == [1, 1, 1, 1, 2, 2, 3]


def test_a_repeat_under_another_link_is_kept_once():
    pages = _pages(DumpPage(210, 2100, "Ann Alias", 0, "Player Ann", RETRIEVED))
    matches = _eight() + [_match(1, 1, 1, _who("A", "Ann Alias"), "Eli",
                                 ((6, 4), (3, 6), (7, 5)), name="Final")]
    adapted = _adapt(matches, pages=pages)
    assert (len(adapted.matches), adapted.repeats, adapted.problems) == (7, 1, ())


def test_repeats_that_disagree_are_all_quarantined():
    matches = _eight() + [_match(1, 1, 1, "Ann", "Eli", ((6, 1), (6, 1)), name="Final")]
    adapted = _adapt(matches)
    assert len(adapted.matches) == 6
    assert [p.reason for p in adapted.problems] == ["repeated_result_disagrees"] * 2


def test_labels_that_contradict_the_draw_size_quarantine_the_draw():
    matches = _eight()
    matches[-1] = _match(0, 3, 1, "Ann", "Eli", name="Semifinals")
    adapted = _adapt(matches)
    assert adapted.event is None and adapted.matches == ()
    assert {p.reason for p in adapted.problems} == {"round_labels_disagree"}
    assert len(adapted.problems) == 7


def test_a_player_twice_in_one_round_quarantines_the_draw():
    matches = _eight()
    matches[1] = _match(0, 1, 2, "Ann", "Dov")
    adapted = _adapt(matches)
    assert {p.reason for p in adapted.problems} == {"round_structure_inconsistent"}


@pytest.mark.parametrize(
    ("entry", "reason"),
    [
        (None, "no_schedule_row"),
        (_entry(weeks=()), "schedule_row_unreadable"),
        (_entry(surface=None), "schedule_row_unreadable"),
    ],
)
def test_a_draw_without_a_readable_schedule_row_is_quarantined(entry, reason):
    draw = ParsedDraw(tuple(_eight()), 0, 0, ())
    adapted = adapt_draw(DRAW_PAGE.title, DRAW_PAGE, draw, entry, _pages(), SOURCE)
    assert adapted.event is None
    assert {p.reason for p in adapted.problems} == {reason}


def test_unresolved_entrants_and_contract_failures_quarantine_one_match():
    matches = _eight()
    matches[0] = _match(0, 1, 1, "Ann", _who("Ben", "Nobody Here"))
    matches[1] = _match(0, 1, 2, "Cal", "Dov", ((6, 5), (6, 4)))
    adapted = _adapt(matches, quarantined=[DrawProblem(0, 1, 9, "unparseable_score")])
    assert len(adapted.matches) == 5
    assert [p.reason for p in adapted.problems] == [
        "parser_unparseable_score",
        "entrant_not_in_dump",
        "match_contract: Completed match has an incomplete set",
    ]


def test_an_event_still_running_at_retrieval_is_quarantined():
    late = DumpPage(900, 9000, DRAW_PAGE.title, 0, None, datetime(2031, 3, 5, tzinfo=timezone.utc))
    draw = ParsedDraw(tuple(_eight()), 0, 0, ())
    adapted = adapt_draw(DRAW_PAGE.title, late, draw, _entry(), _pages(), SOURCE)
    # Its schedule was known (the day before 3 March), but its results are not:
    # they would be available on 10 March, after the 5 March retrieval.
    assert adapted.event is None and adapted.matches == ()
    assert len(adapted.problems) == 7
    assert {p.reason for p in adapted.problems} == {
        "event_contract: Availability cannot follow ingestion"
    }


def test_an_unlabelled_bracket_repeating_the_final_keeps_one_copy():
    final_again = _match(1, 1, 1, _who("A", "Ann Alias"), "Eli", ((6, 4), (3, 6), (7, 5)))
    pages = _pages(DumpPage(200, 2000, "Ann Alias", 0, "Player Ann", RETRIEVED))
    adapted = _adapt([*_eight(), final_again], pages=pages)
    assert adapted.problems == ()
    assert len(adapted.matches) == 7
    assert adapted.repeats == 1


def test_a_disagreeing_repeat_is_reported_once_when_the_draw_is_rejected():
    pages = _pages(DumpPage(200, 2000, "Ann Alias", 0, "Player Ann", RETRIEVED))
    matches = [
        _match(0, 1, 1, "Ann", "Ben"), _match(0, 1, 2, "Ann", "Cal"),  # Ann twice
        _match(0, 2, 1, "Ann", "Eli"),
        _match(1, 1, 1, "Eli", _who("A", "Ann Alias")),  # the final, other winner
    ]
    adapted = _adapt(matches, entry=_entry(size=4), pages=pages)
    assert adapted.event is None
    assert len(adapted.problems) == len(matches)
    assert sorted(p.reason for p in adapted.problems) == [
        "repeated_result_disagrees", "repeated_result_disagrees",
        "round_structure_inconsistent", "round_structure_inconsistent",
    ]


def test_an_unlinked_showing_is_quarantined_even_when_the_name_is_linked_elsewhere():
    matches = _eight()
    matches[0] = _match(0, 1, 1, _who("Player Ann", None), "Ben")
    adapted = _adapt(matches)
    assert [(p.round_number, p.match_number, p.reason) for p in adapted.problems] == [
        (1, 1, "entrant_unlinked")
    ]
    assert len(adapted.matches) == 6


def test_case_distinct_links_to_one_page_count_as_one_result():
    pages = _pages(DumpPage(200, 2000, "Player ann", 0, "Player Ann", RETRIEVED))
    final_again = _match(1, 1, 1, _who("A", "Player ann"), "Eli", ((6, 4), (3, 6), (7, 5)))
    adapted = _adapt([*_eight(), final_again], pages=pages)
    assert adapted.problems == ()
    assert (len(adapted.matches), adapted.repeats) == (7, 1)


def test_case_distinct_links_to_two_players_are_quarantined():
    pages = _pages(DumpPage(200, 2000, "Player ann", 0, None, RETRIEVED, True))
    final_again = _match(1, 1, 1, _who("A", "Player ann"), "Eli", ((6, 4), (3, 6), (7, 5)))
    adapted = _adapt([*_eight(), final_again], pages=pages)
    assert adapted.event is None
    assert {p.reason for p in adapted.problems} == {"round_structure_inconsistent"}


def test_one_resolved_pair_placed_in_two_rounds_is_quarantined():
    pages = _pages(DumpPage(200, 2000, "Player ann", 0, "Player Ann", RETRIEVED))
    first = _match(0, 1, 1, "Ann", "Ben", name="First round")
    again = _match(1, 1, 1, _who("A", "Player ann"), "Ben", name="Final")
    adapted = _adapt([first, again], entry=_entry(size=4), pages=pages)
    assert adapted.matches == ()
    assert [(p.bracket, p.reason) for p in adapted.problems] == [
        (0, "pair_placed_in_two_rounds"), (1, "pair_placed_in_two_rounds")
    ]


def test_a_pair_in_two_rounds_is_caught_even_when_one_round_disagrees():
    pages = _pages(
        DumpPage(200, 2000, "Player ann", 0, "Player Ann", RETRIEVED),
        DumpPage(201, 2001, "Player aNN", 0, "Player Ann", RETRIEVED),
    )
    matches = [
        _match(0, 1, 1, "Ann", "Ben", name="First round"),
        _match(1, 1, 1, "Ben", _who("A", "Player ann"), name="First round"),  # disagrees
        _match(2, 1, 1, _who("A", "Player aNN"), "Ben", name="Final"),
    ]
    adapted = _adapt(matches, entry=_entry(size=4), pages=pages)
    assert adapted.matches == ()
    assert sorted(p.bracket for p in adapted.problems) == [0, 1, 2]
    assert {p.reason for p in adapted.problems} == {"pair_placed_in_two_rounds"}
