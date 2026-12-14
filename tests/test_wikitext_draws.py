"""Bracket wikitext parsing on invented draws only (#10).

Every article, player, link and score here was made up in the test. No real
Wikipedia article or dump was read; the markup follows the bracket-template
convention described in ``tennis_api.ingestion.wikitext_draws``.
"""

from __future__ import annotations

import sys

import pytest

from tennis_api.ingestion.wikitext_draws import (
    DrawEntrant,
    DrawStatus,
    SetScore,
    parse_draws,
)


def _bracket(params: str, name: str = "4TeamBracket-Tennis3") -> str:
    return "{{" + name + "\n" + params + "\n}}"


FOUR = _bracket("""
| RD1=Semifinals
| RD2=Final
<!-- invented players only -->
| RD1-seed01=1
| RD1-team01={{flagicon|AAA}} '''[[Alpha Invented|A Invented]]'''
| RD1-score01-1='''6'''
| RD1-score01-2=6<sup>4</sup>
| RD1-score01-3='''6'''
| RD1-seed02=WC
| RD1-team02={{flagicon|BBB}} [[Beta Invented|B Invented]]
| RD1-score02-1=3
| RD1-score02-2='''7'''
| RD1-score02-3=2
| RD1-seed03=Q
| RD1-team03={{flagicon|CCC}} [[Gamma Invented|G Invented]]
| RD1-score03-1=w/o
| RD1-seed04=2
| RD1-team04={{flagicon|DDD}} '''[[Delta Invented|D Invented]]'''
| RD1-score04-1=
| RD2-seed01=1
| RD2-team01={{flagicon|AAA}} [[Alpha Invented|A Invented]]
| RD2-score01-1=6
| RD2-score01-2=1
| RD2-score01-3=r
| RD2-seed02=2
| RD2-team02={{flagicon|DDD}} '''[[Delta Invented|D Invented]]'''
| RD2-score02-1='''7'''
| RD2-score02-2='''3'''
""")


def test_rounds_winners_seeds_and_tiebreaks():
    parsed = parse_draws("Intro text.\n== Draw ==\n" + FOUR + "\n== See also ==")
    assert (parsed.byes, parsed.unfilled, parsed.quarantined) == (0, 0, ())
    first, second, final = parsed.matches
    assert (first.round_number, first.round_name, first.match_number) == (1, "Semifinals", 1)
    assert first.winner == DrawEntrant("A Invented", "Alpha Invented", "1")
    assert first.loser == DrawEntrant("B Invented", "Beta Invented", "WC")
    assert first.status is DrawStatus.COMPLETED
    assert first.sets == (SetScore(6, 3), SetScore(6, 7, 4), SetScore(6, 2))
    assert final.round_name == "Final"


def test_walkover_has_no_sets_and_counts_as_a_result():
    second = parse_draws(FOUR).matches[1]
    assert second.status is DrawStatus.WALKOVER and second.sets == ()
    assert second.winner.link == "Delta Invented" and second.loser.seed == "Q"


def test_retirement_keeps_the_played_games():
    final = parse_draws(FOUR).matches[2]
    assert final.status is DrawStatus.RETIRED
    assert final.winner.name == "D Invented"
    assert final.sets == (SetScore(7, 6), SetScore(3, 1))


@pytest.mark.parametrize("marker", ["4<sup>r</sup>", "4 ret.", "4 Ret", "4<sup>ret</sup>"])
def test_retirement_marker_forms(marker):
    text = _bracket(f"""
| RD1-team01='''[[Winner Invented]]'''
| RD1-score01-1='''6'''
| RD1-score01-2='''5'''
| RD1-team02=[[Loser Invented]]
| RD1-score02-1=2
| RD1-score02-2={marker}
""", name="2TeamBracket-Tennis3")
    (match,) = parse_draws(text).matches
    assert match.status is DrawStatus.RETIRED
    assert match.sets == (SetScore(6, 2), SetScore(5, 4))


def test_byes_and_empty_pairs_give_no_result():
    text = _bracket("""
| RD1-seed01=1
| RD1-team01='''[[Alpha Invented]]'''
| RD1-team02=Bye
| RD1-team03=
| RD1-team04=
| RD2-team01=[[Alpha Invented]]
""")
    parsed = parse_draws(text)
    assert parsed.matches == () and parsed.quarantined == ()
    assert parsed.byes == 1  # the explicit bye in round 1
    assert parsed.unfilled == 1  # Alpha's final has no opponent yet


def test_unlinked_entrants_keep_their_display_names():
    text = _bracket("""
| RD1-team01='''Plain&nbsp;Winner'''
| RD1-score01-1='''6'''
| RD1-score01-2='''6'''
| RD1-team02=Plain Loser
| RD1-score02-1=1
| RD1-score02-2=0
""", name="2TeamBracket-Tennis3")
    (match,) = parse_draws(text).matches
    assert match.winner == DrawEntrant("Plain Winner", None, None)
    assert match.loser.name == "Plain Loser"


@pytest.mark.parametrize(
    ("winner_team", "loser_team", "scores", "reason"),
    [
        ("[[A Invented]]", "[[B Invented]]", ("6", "1"), "no_winner_marked"),
        ("'''[[A Invented]]'''", "'''[[B Invented]]'''", ("6", "1"), "both_entrants_marked_winner"),
        ("'''[[A Invented]]'''", "[[B Invented]]", ("6", "abc"), "unparseable_score"),
        ("'''[[A Invented]]'''", "[[B Invented]]", ("", ""), "unparseable_score"),
        ("'''[[A Invented]]'''", "[[B Invented]]", ("6", ""), "unparseable_score"),
        ("'''[[A Invented]]'''", "[[B Invented]]", ("1", "6"), "winner_did_not_win_more_sets"),
        ("'''[[A Invented]]'''", "[[B Invented]]", ("6", "6"), "winner_did_not_win_more_sets"),
        ("'''[[A Invented]]'''", "[[B Invented]]", ("w/o", "6"), "unparseable_score"),
    ],
)
def test_unreadable_pairs_are_quarantined_with_a_reason(winner_team, loser_team, scores, reason):
    text = _bracket(f"""
| RD1-team01={winner_team}
| RD1-score01-1={scores[0]}
| RD1-team02={loser_team}
| RD1-score02-1={scores[1]}
""", name="2TeamBracket-Tennis3")
    parsed = parse_draws(text)
    assert parsed.matches == ()
    assert [(p.round_number, p.match_number, p.reason) for p in parsed.quarantined] == [
        (1, 1, reason)
    ]


def test_tiebreak_points_that_cannot_end_a_tiebreak_are_quarantined():
    text = _bracket("""
| RD1-team01='''[[A Invented]]'''
| RD1-score01-1='''7'''<sup>5</sup>
| RD1-team02=[[B Invented]]
| RD1-score02-1=6<sup>3</sup>
""", name="2TeamBracket-Tennis3")
    assert parse_draws(text).quarantined[0].reason == "tiebreak_points_inconsistent"


def test_a_winner_who_does_not_advance_is_quarantined():
    text = _bracket("""
| RD1-team01='''[[Alpha Invented]]'''
| RD1-score01-1='''6'''
| RD1-score01-2='''6'''
| RD1-team02=[[Beta Invented]]
| RD1-score02-1=1
| RD1-score02-2=1
| RD2-team01=[[Beta Invented]]
""")
    parsed = parse_draws(text)
    assert parsed.matches == ()
    assert [p.reason for p in parsed.quarantined] == ["winner_does_not_advance"]


def test_advancement_matches_unlinked_later_rounds_by_display_name():
    text = _bracket("""
| RD1-team01='''[[Alpha Invented|A Invented]]'''
| RD1-score01-1='''6'''
| RD1-score01-2='''6'''
| RD1-team02=[[Beta Invented|B Invented]]
| RD1-score02-1=1
| RD1-score02-2=1
| RD2-team01=A Invented
""")
    parsed = parse_draws(text)
    assert len(parsed.matches) == 1 and parsed.quarantined == ()


def test_only_bracket_templates_are_read_in_article_order():
    # Some draw articles use the generic NTeamBracket templates for the draw.
    other = "{{Infobox tennis event|edition=Invented}}"
    generic = _bracket("| RD1-team01='''[[X]]'''\n| RD1-team02=[[Y]]", name="4TeamBracket")
    finals = _bracket("""
| RD1-team01='''[[Alpha Invented]]'''
| RD1-score01-1='''6'''
| RD1-team02=[[Beta Invented]]
| RD1-score02-1=0
""", name="2TeamBracket-Tennis3")
    section = _bracket("""
| RD1-team01=[[Gamma Invented]]
| RD1-score01-1=0
| RD1-team02='''[[Delta Invented]]'''
| RD1-score02-1='''6'''
""", name="16TeamBracket-Compact-Tennis3")
    parsed = parse_draws("\n".join((other, generic, finals, section)))
    assert [(m.bracket, m.winner.link) for m in parsed.matches] == [
        (1, "Alpha Invented"), (2, "Delta Invented"),
    ]
    assert [(p.bracket, p.reason) for p in parsed.quarantined] == [(0, "unparseable_score")]


def test_nested_templates_and_file_links_do_not_split_parameters():
    text = _bracket("""
| RD1-team01={{nowrap|{{flagicon|AAA}} [[File:Invented.svg|20px]] '''[[Alpha_Invented|A Invented]]'''}}
| RD1-score01-1='''6'''
| RD1-team02={{flagicon|BBB}} [[Beta Invented]]
| RD1-score02-1=4
""", name="2TeamBracket-Tennis3")
    (match,) = parse_draws(text).matches
    assert match.winner.link == "Alpha Invented"
    assert match.winner.name == "A Invented"


def test_parsing_is_deterministic():
    assert parse_draws(FOUR) == parse_draws(FOUR)


def _pair(winner_team: str, winner_scores: tuple[str, ...], loser_team: str,
          loser_scores: tuple[str, ...]) -> str:
    lines = [f"| RD1-team01={winner_team}"]
    lines += [f"| RD1-score01-{n}={value}" for n, value in enumerate(winner_scores, 1)]
    lines.append(f"| RD1-team02={loser_team}")
    lines += [f"| RD1-score02-{n}={value}" for n, value in enumerate(loser_scores, 1)]
    return _bracket("\n".join(lines), name="2TeamBracket-Tennis3")


def test_brackets_inside_wrapper_templates_are_found_once():
    inner = _pair("'''[[Alpha Invented]]'''", ("6",), "[[Beta Invented]]", ("1",))
    text = "{{Invented wrapper|title=Draw|content=\n" + inner + "\n}}"
    parsed = parse_draws(text)
    assert [(m.bracket, m.winner.link) for m in parsed.matches] == [(0, "Alpha Invented")]


def test_unlinked_names_inside_formatting_wrappers_are_kept():
    text = _pair("{{nowrap|'''Plain Winner'''}}", ("6",), "{{flagicon|BBB}} Plain Loser", ("2",))
    (match,) = parse_draws(text).matches
    assert (match.winner.name, match.loser.name) == ("Plain Winner", "Plain Loser")


def test_a_cell_with_no_readable_name_is_quarantined_not_unfilled():
    text = _pair("'''{{flagicon|AAA}}'''", ("6",), "[[Beta Invented]]", ("1",))
    parsed = parse_draws(text)
    assert parsed.matches == () and parsed.unfilled == 0
    assert [p.reason for p in parsed.quarantined] == ["unreadable_entrant"]


def test_a_retirement_marked_on_the_winner_is_quarantined():
    text = _pair("'''[[Alpha Invented]]'''", ("6", "2 ret."), "[[Beta Invented]]", ("3", "4"))
    assert [p.reason for p in parse_draws(text).quarantined] == ["retirement_marked_on_winner"]


def test_an_empty_set_between_played_sets_is_quarantined():
    text = _pair("'''[[Alpha Invented]]'''", ("6", "", "6"), "[[Beta Invented]]", ("3", "", "2"))
    assert [p.reason for p in parse_draws(text).quarantined] == ["unparseable_score"]


@pytest.mark.parametrize(
    ("set_number", "reason"),
    [(0, "unparseable_score"), (6, "unparseable_score"), (1_000_000_000, "unreadable_parameter")],
)
def test_set_numbers_outside_one_to_five_are_quarantined(set_number, reason):
    text = _bracket(f"""
| RD1-team01='''[[Alpha Invented]]'''
| RD1-score01-{set_number}=6
| RD1-team02=[[Beta Invented]]
| RD1-score02-1=1
""", name="2TeamBracket-Tennis3")
    assert [p.reason for p in parse_draws(text).quarantined] == [reason]


def test_a_tiebreak_superscript_on_the_set_winner_is_quarantined():
    text = _pair("'''[[Alpha Invented]]'''", ("7<sup>5</sup>",), "[[Beta Invented]]", ("6",))
    assert [p.reason for p in parse_draws(text).quarantined] == ["unparseable_score"]


def test_sets_played_after_a_retirement_are_quarantined():
    text = _pair("'''[[Alpha Invented]]'''", ("6", "6", "6"), "[[Beta Invented]]", ("1 ret.", "1", "1"))
    assert [p.reason for p in parse_draws(text).quarantined] == ["unparseable_score"]
    ok = _pair("'''[[Alpha Invented]]'''", ("6", "3"), "[[Beta Invented]]", ("1", "1 ret."))
    assert parse_draws(ok).matches[0].status is DrawStatus.RETIRED


def test_an_overlong_parameter_number_quarantines_the_bracket():
    digits = "9" * 5000
    text = _bracket(f"""
| RD1-team01='''[[Alpha Invented]]'''
| RD1-score01-{digits}=6
| RD1-team02=[[Beta Invented]]
| RD{digits}=Invented round
""", name="2TeamBracket-Tennis3")
    parsed = parse_draws(text)
    assert parsed.matches == ()
    assert [(p.round_number, p.match_number, p.reason) for p in parsed.quarantined] == [
        (0, 0, "unreadable_parameter")
    ]


def test_deeply_nested_wrappers_do_not_exhaust_the_call_stack():
    depth = sys.getrecursionlimit() + 100
    inner = _pair("{{nowrap|" * depth + "'''Plain Winner'''" + "}}" * depth, ("6",),
                  "[[Beta Invented]]", ("1",))
    text = "{{Invented wrapper|" * depth + inner + "}}" * depth
    (match,) = parse_draws(text).matches
    assert match.winner.name == "Plain Winner"


def test_a_link_inside_a_flag_template_is_not_taken_for_the_entrant():
    text = _pair("'''{{flagicon|[[Flag Invented]]}} [[Alpha Invented]]'''", ("6",),
                 "{{nowrap|[[Beta Invented]]}}", ("1",))
    (match,) = parse_draws(text).matches
    assert (match.winner.link, match.loser.link) == ("Alpha Invented", "Beta Invented")


def test_a_cell_holding_only_a_file_link_is_quarantined():
    text = _pair("'''[[File:Invented.svg|20px]]'''", ("6",), "[[Beta Invented]]", ("1",))
    parsed = parse_draws(text)
    assert parsed.matches == ()
    assert [p.reason for p in parsed.quarantined] == ["unreadable_entrant"]


def test_a_walkover_with_a_retirement_marker_is_quarantined():
    text = _pair("'''[[Alpha Invented]]'''", ("w/o",), "[[Beta Invented]]", ("r",))
    assert [p.reason for p in parse_draws(text).quarantined] == ["unparseable_score"]


def test_the_earliest_retirement_marker_must_be_in_the_last_played_set():
    text = _pair("'''[[Alpha Invented]]'''", ("6", "6"), "[[Beta Invented]]", ("1 ret.", "1 ret."))
    assert [p.reason for p in parse_draws(text).quarantined] == ["unparseable_score"]


def test_an_explicit_bye_in_the_winners_next_slot_is_quarantined():
    text = _bracket("""
| RD1-team01='''[[Alpha Invented]]'''
| RD1-score01-1='''6'''
| RD1-score01-2='''6'''
| RD1-team02=[[Beta Invented]]
| RD1-score02-1=1
| RD1-score02-2=1
| RD2-team01=Bye
""")
    parsed = parse_draws(text)
    assert parsed.matches == ()
    assert [p.reason for p in parsed.quarantined] == ["winner_does_not_advance"]


def test_bold_inside_a_dropped_template_does_not_mark_the_winner():
    text = _pair("{{flagicon|'''[[Flag Invented]]'''}} [[Alpha Invented]]", ("6",),
                 "[[Beta Invented]]", ("1",))
    parsed = parse_draws(text)
    assert parsed.matches == ()
    assert [p.reason for p in parsed.quarantined] == ["no_winner_marked"]


def test_bold_around_only_a_dropped_flag_does_not_mark_the_winner():
    text = _pair("'''{{flagicon|AAA}}''' [[Alpha Invented]]", ("6",), "[[Beta Invented]]", ("1",))
    parsed = parse_draws(text)
    assert parsed.matches == ()
    assert [p.reason for p in parsed.quarantined] == ["no_winner_marked"]


def test_unclosed_bold_still_marks_the_winner():
    text = _pair("'''[[Alpha Invented]]", ("6",), "[[Beta Invented]]", ("1",))
    (match,) = parse_draws(text).matches
    assert match.winner.link == "Alpha Invented"
