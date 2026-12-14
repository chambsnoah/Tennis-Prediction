"""Offline tests for picking draw articles from season schedules (#10).

The wikitext below is invented in the shape the season articles use.
"""

from __future__ import annotations

from tennis_api.ingestion.season_calendar import draw_titles, schedule_section

SEASON = """Intro links [[1999 Old Open – Singles|old]].
==Schedule==
===January===
|[[2015 Synthetic Open|Open]]<br />ATP World Tour 250<br />
[[2015 Synthetic Open – Singles|Singles]] – [[2015 Synthetic Open – Doubles|Doubles]]
|[[2015 Combined International – Men's singles|Singles]]
|[[2015 Combined International – Women's singles|W]]
|[[2015 Slam Championships – Men's singles qualifying|Q]]
|[[2015 Synthetic Open – Singles|again]]
|[[Tennis at the 2014 Summer Olympics – Men's singles|Olympics]]
|{{dl2|2015 Template Open|S=1|D=1|tour=1}}
|{{dl2 | 2015 Template International|MS=1|MD=1|tour=1}}
|{{dl2|2015 Doubles Only|D=1}}
|[[2015 Team Cup|Team Cup]]
==Statistics==
[[2014 Synthetic Open – Singles|previous]] [[2015 Synthetic Final – Singles|stat]]
"""


def test_only_the_schedule_section_is_read():
    section = schedule_section(SEASON)
    assert section.startswith("==Schedule==")
    assert "Statistics" not in section
    assert schedule_section("no headings") == ""
    assert schedule_section("==Calendar==\nx\n==Next==").startswith("==Calendar==")


def test_singles_draws_of_the_season_are_picked_once_in_order():
    assert draw_titles(SEASON, 2015) == (
        "2015 Synthetic Open – Singles",
        "2015 Combined International – Men's singles",
        "Tennis at the 2014 Summer Olympics – Men's singles",
        "2015 Template Open – Singles",
        "2015 Template International – Men's singles",
    )


def test_another_season_picks_no_draws_but_olympics():
    assert draw_titles(SEASON, 2016) == ("Tennis at the 2014 Summer Olympics – Men's singles",)
