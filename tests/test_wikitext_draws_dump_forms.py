"""Bracket markup forms found in the pinned dump's draw articles (#10).

Every player, link and score here is invented. The markup copies the forms
seen in ``enwiki-20261201`` draw articles, but no article text is reproduced:
the dump's text is not published from this repository.
"""

from __future__ import annotations

import pytest

from tennis_api.ingestion.wikitext_draws import DrawStatus, SetScore, parse_draws


def _bracket(rows: list[str], name: str = "2TeamBracket-Tennis3") -> str:
    return "{{" + name + "\n" + "\n".join(rows) + "\n}}"


def _one_match(winner_scores: list[str], loser_scores: list[str], tag: str = "Invented") -> str:
    rows = [f"| RD1-team01='''[[A {tag}]]'''", f"| RD1-team02=[[B {tag}]]"]
    rows += [f"| RD1-score01-{n}={s}" for n, s in enumerate(winner_scores, start=1)]
    rows += [f"| RD1-score02-{n}={s}" for n, s in enumerate(loser_scores, start=1)]
    return _bracket(rows)


def test_tiebreak_points_on_both_players_keep_the_set_losers_points():
    parsed = parse_draws(_one_match(
        ["'''7<sup>7</sup>'''", "6<sup>12</sup>", "'''7<SUP>10</SUP>'''"],
        ["6<sup>2</sup>", "'''7<sup>14</sup>'''", "6<sup>8</sup>"],
    ))
    assert parsed.quarantined == ()
    assert parsed.matches[0].sets == (SetScore(7, 6, 2), SetScore(6, 7, 12), SetScore(7, 6, 8))


def test_a_deciding_tiebreak_to_ten_is_accepted():
    parsed = parse_draws(_one_match(["'''7<sup>10</sup>'''"], ["6<sup>4</sup>"]))
    assert parsed.matches[0].sets == (SetScore(7, 6, 4),)


@pytest.mark.parametrize(("winner", "loser"), [
    ("'''7<sup>5</sup>'''", "6<sup>3</sup>"),  # set winner short of 7
    ("'''7<sup>9</sup>'''", "6<sup>3</sup>"),  # past 7 without a close finish
    ("'''7<sup>3</sup>'''", "6<sup>7</sup>"),  # points favour the set loser
    ("'''6<sup>7</sup>'''", "4<sup>2</sup>"),  # not a tiebreak set
])
def test_inconsistent_tiebreak_points_are_quarantined(winner, loser):
    parsed = parse_draws(_one_match([winner, "'''6'''"], [loser, "1"]))
    assert parsed.matches == ()
    assert parsed.quarantined[0].reason == "tiebreak_points_inconsistent"


@pytest.mark.parametrize("marker", [
    "<small>w/o</small>", "{{small|w/o}}", "<sup>w/o</sup>", "<small> w/o </small>",
])
def test_wrapped_walkover_markers(marker):
    parsed = parse_draws(_one_match(["&nbsp;"], [marker]))
    assert parsed.matches[0].status is DrawStatus.WALKOVER


@pytest.mark.parametrize(("cell", "tiebreak"), [
    ("1/r", None), ("0/R", None), ("1<small>r</small>", None), ("6<sup>4r</sup>", 4),
])
def test_retirement_forms(cell, tiebreak):
    parsed = parse_draws(_one_match(["'''6'''", "'''7'''"], ["3", cell]))
    match = parsed.matches[0]
    assert match.status is DrawStatus.RETIRED
    assert match.sets[-1].tiebreak == tiebreak


@pytest.mark.parametrize("cell", [
    "3<sup>d</sup>", "d", "6<sup>[[Disqualification (tennis)|d]]</sup>",
])
def test_a_disqualification_is_quarantined_with_its_own_reason(cell):
    parsed = parse_draws(_one_match(["'''6'''", "'''4'''"], ["2", cell]))
    assert parsed.matches == ()
    assert parsed.quarantined[0].reason == "disqualification"


def test_qualifying_brackets_are_skipped_but_keep_their_position():
    text = (
        "==Draw==\n" + _one_match(["'''6'''"], ["1"])
        + "\n==Qualifying==\n===Qualifying draw===\n====First qualifier====\n"
        + _one_match(["'''6'''"], ["2"], tag="Qualifier")
        + "\n==References==\n" + _one_match(["'''6'''"], ["3"], tag="After")
    )
    parsed = parse_draws(text)
    assert parsed.qualifying_brackets == 1
    assert [(m.bracket, m.winner.name) for m in parsed.matches] == [
        (0, "A Invented"), (2, "A After"),
    ]


def test_a_repeated_result_counts_once():
    final = _one_match(["'''6'''", "'''6'''"], ["1", "2"])
    parsed = parse_draws("===Finals===\n" + final + "\n===Top half===\n" + final)
    assert (len(parsed.matches), parsed.repeats, parsed.quarantined) == (1, 1, ())
    assert parsed.matches[0].bracket == 0


def test_repeats_that_disagree_are_all_quarantined():
    parsed = parse_draws(
        _one_match(["'''6'''", "'''6'''"], ["1", "2"]) + _one_match(["'''6'''", "'''7'''"], ["1", "5"])
    )
    assert parsed.matches == ()
    assert [(p.bracket, p.reason) for p in parsed.quarantined] == [
        (0, "repeated_result_disagrees"), (1, "repeated_result_disagrees"),
    ]


def test_generic_brackets_and_athlete_flag_links_are_read():
    text = _bracket([
        "| RD1-team1='''{{nowrap|{{flagIOCathlete|[[Alpha Invented]]|AAA|2096 Summer}}}}'''",
        "| RD1-score1-1='''6'''",
        "| RD1-team2={{flagIOCathlete|[[Beta Invented|B Invented]]|BBB|2096 Summer}}",
        "| RD1-score2-1=4",
    ], name="2TeamBracket")
    match = parse_draws(text).matches[0]
    assert (match.winner.link, match.loser.name) == ("Alpha Invented", "B Invented")


def test_a_third_place_match_sits_beside_the_final():
    text = _bracket([
        "| RD1=Semifinals", "| RD2=Gold medal match", "| 3rd=Bronze medal match",
        "| RD1-team1='''[[A Invented]]'''", "| RD1-score1-1='''6'''",
        "| RD1-team2=[[B Invented]]", "| RD1-score2-1=1",
        "| RD1-team3='''[[C Invented]]'''", "| RD1-score3-1='''6'''",
        "| RD1-team4=[[D Invented]]", "| RD1-score4-1=2",
        "| RD2-team1='''[[A Invented]]'''", "| RD2-score1-1='''6'''",
        "| RD2-team2=[[C Invented]]", "| RD2-score2-1=3",
        "| 3rd-team1=[[B Invented]]", "| 3rd-score1-1=4",
        "| 3rd-team2='''[[D Invented]]'''", "| 3rd-score2-1='''6'''",
    ], name="4TeamBracket")
    parsed = parse_draws(text)
    assert parsed.quarantined == ()
    assert [
        (m.round_number, m.match_number, m.round_name, m.winner.link) for m in parsed.matches
    ] == [
        (1, 1, "Semifinals", "A Invented"),
        (1, 2, "Semifinals", "C Invented"),
        (2, 1, "Gold medal match", "A Invented"),
        (2, 2, "Bronze medal match", "D Invented"),
    ]


def test_a_third_place_slot_beyond_two_is_unreadable():
    text = _bracket([
        "| RD1-team1='''[[A Invented]]'''", "| RD1-score1-1='''6'''",
        "| RD1-team2=[[B Invented]]", "| RD1-score2-1=1",
        "| 3rd-team3=[[C Invented]]",
    ])
    parsed = parse_draws(text)
    assert parsed.matches == ()
    assert [p.reason for p in parsed.quarantined] == ["unreadable_parameter"]


@pytest.mark.parametrize(("winner", "loser"), [
    ("{{Unknown score|6}}", "3"),
    ("{{small|{{Unknown score|6}}}}", "3"),
    ("{{Unknown score|6}}", "{{Unknown score|3}}"),
])
def test_a_score_in_an_unsupported_template_is_quarantined_not_dropped(winner, loser):
    parsed = parse_draws(_one_match(["'''6'''", winner], ["4", loser]))
    assert parsed.matches == ()
    assert [p.reason for p in parsed.quarantined] == ["unparseable_score"]


@pytest.mark.parametrize("placeholder", ["&nbsp;", "{{small|&nbsp;}}", "{{nowrap| }}"])
def test_empty_third_place_parameters_leave_the_semifinals_alone(placeholder):
    rows = [
        "| RD1=Semifinals", "| RD2=Final",
        "| RD1-team01='''[[A Invented]]'''", "| RD1-score01-1='''6'''",
        "| RD1-team02=[[B Invented]]", "| RD1-score02-1=1",
        "| RD1-team03='''[[C Invented]]'''", "| RD1-score03-1='''6'''",
        "| RD1-team04=[[D Invented]]", "| RD1-score04-1=2",
        "| 3rd-team1=", f"| 3rd-team2={placeholder}", "| 3rd-seed1=", f"| 3rd-score1-1={placeholder}",
    ]
    parsed = parse_draws(_bracket(rows, "4TeamBracket-Tennis3"))
    assert parsed.quarantined == ()
    assert len(parsed.matches) == 2


def test_a_wrapper_spanning_a_heading_keeps_both_brackets():
    first = _one_match(["'''6'''", "'''6'''"], ["1", "1"], "First")
    second = _one_match(["'''6'''", "'''6'''"], ["2", "2"], "Second")
    parsed = parse_draws("{{Wrapper|\n" + first + "\n== Draw ==\n" + second + "\n}}")
    assert [(m.bracket, m.winner.name) for m in parsed.matches] == [
        (0, "A First"), (1, "A Second")
    ]


@pytest.mark.parametrize("linked_first", [True, False])
def test_a_repeat_linked_once_and_shown_as_text_once_counts_once(linked_first):
    linked = _bracket([
        "| RD1-team01='''[[Alpha Invented|A Invented]]'''", "| RD1-score01-1='''6'''",
        "| RD1-team02=[[Beta Invented|B Invented]]", "| RD1-score02-1=3",
    ])
    plain = _bracket([
        "| RD1-team01='''A Invented'''", "| RD1-score01-1='''6'''",
        "| RD1-team02=B Invented", "| RD1-score02-1=3",
    ])
    parsed = parse_draws(linked + "\n" + plain if linked_first else plain + "\n" + linked)
    assert (len(parsed.matches), parsed.repeats, parsed.quarantined) == (1, 1, ())
    # The kept result carries the links in either order.
    (match,) = parsed.matches
    assert (match.winner.link, match.loser.link) == ("Alpha Invented", "Beta Invented")


def test_different_links_with_one_display_name_stay_two_results():
    first = _bracket([
        "| RD1-team01='''[[Alpha Invented|A Invented]]'''", "| RD1-score01-1='''6'''",
        "| RD1-team02=[[Beta Invented|B Invented]]", "| RD1-score02-1=3",
    ])
    second = _bracket([
        "| RD1-team01='''[[Alan Invented|A Invented]]'''", "| RD1-score01-1='''6'''",
        "| RD1-team02=[[Beta Invented|B Invented]]", "| RD1-score02-1=3",
    ])
    parsed = parse_draws(first + "\n" + second)
    assert (len(parsed.matches), parsed.repeats) == (2, 0)


def test_a_plain_showing_does_not_merge_two_different_linked_players():
    def showing(team: str, loser_games: int) -> str:
        return _bracket([
            f"| RD1-team01='''{team}'''", "| RD1-score01-1='''6'''",
            "| RD1-team02=[[Beta Invented|B Invented]]", f"| RD1-score02-1={loser_games}",
        ])
    parsed = parse_draws("\n".join([
        showing("A Invented", 3),
        showing("[[Alpha Invented|A Invented]]", 3),
        showing("[[Alan Invented|A Invented]]", 3),
    ]))
    assert sorted(m.winner.link or "" for m in parsed.matches) == ["Alan Invented", "Alpha Invented"]
    assert parsed.repeats == 1


def test_linked_winners_that_differ_quarantine_a_group_joined_by_a_plain_showing():
    def showing(first: str, second: str) -> str:
        return _bracket([
            f"| RD1-team01='''{first}'''", "| RD1-score01-1='''6'''",
            f"| RD1-team02={second}", "| RD1-score02-1=3",
        ])
    parsed = parse_draws("\n".join([
        showing("A Invented", "A Invented"),
        showing("[[Alpha Invented|A Invented]]", "[[Alan Invented|A Invented]]"),
        showing("[[Alan Invented|A Invented]]", "[[Alpha Invented|A Invented]]"),
    ]))
    assert parsed.matches == ()
    assert [p.reason for p in parsed.quarantined] == ["repeated_result_disagrees"] * 3


def test_an_unreadable_third_place_entrant_is_quarantined_not_unfilled():
    rows = [
        "| RD1=Final",
        "| RD1-team01='''[[A Invented]]'''", "| RD1-score01-1='''6'''",
        "| RD1-team02=[[B Invented]]", "| RD1-score02-1=1",
        "| 3rd-team1={{Unknown entrant|[[C Invented]]}}",
        "| 3rd-team2='''[[D Invented]]'''", "| 3rd-score2-1='''6'''",
    ]
    parsed = parse_draws(_bracket(rows))
    assert [m.winner.name for m in parsed.matches] == ["A Invented"]
    assert [p.reason for p in parsed.quarantined] == ["unreadable_entrant"]
    assert parsed.unfilled == 0


@pytest.mark.parametrize("order", [
    ("A Invented", "[[Alpha Invented|A Invented]]", "[[Alpha invented|A Invented]]"),
    ("A Invented", "[[Alpha invented|A Invented]]", "[[Alpha Invented|A Invented]]"),
    ("[[Alpha Invented|A Invented]]", "A Invented", "[[Alpha invented|A Invented]]"),
    ("[[Alpha invented|A Invented]]", "[[Alpha Invented|A Invented]]", "A Invented"),
    ("[[Alpha Invented|A Invented]]", "[[Alpha invented|A Invented]]"),
])
def test_showings_linking_case_distinct_targets_stay_apart_in_any_order(order):
    def showing(team: str) -> str:
        return _bracket([
            f"| RD1-team01='''{team}'''", "| RD1-score01-1='''6'''",
            "| RD1-team02=[[Beta Invented|B Invented]]", "| RD1-score02-1=3",
        ])
    # Whether the two targets are one player (a redirect) or two is for the
    # adapter to decide from page ids; the parser keeps one result per target.
    parsed = parse_draws("\n".join(showing(team) for team in order))
    assert sorted(m.winner.link for m in parsed.matches) == ["Alpha Invented", "Alpha invented"]
    assert parsed.quarantined == ()


def test_links_differing_only_in_first_letter_or_underscores_are_one_target():
    def showing(team: str) -> str:
        return _bracket([
            f"| RD1-team01='''{team}'''", "| RD1-score01-1='''6'''",
            "| RD1-team02=[[Beta Invented|B Invented]]", "| RD1-score02-1=3",
        ])
    parsed = parse_draws("\n".join([
        showing("A Invented"), showing("[[alpha_Invented|A Invented]]"),
        showing("[[Alpha Invented|A Invented]]"),
    ]))
    assert (len(parsed.matches), parsed.repeats, parsed.quarantined) == (1, 2, ())
    assert parsed.matches[0].winner.link == "alpha Invented"
