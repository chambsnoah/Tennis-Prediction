"""Offline tests for picking draw articles from season schedules (#10).

The wikitext below is invented in the shape the season articles use.
"""

from __future__ import annotations

from datetime import date

from tennis_api.ingestion.season_calendar import draw_titles, schedule_entries, schedule_section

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


SCHEDULE = """
==Schedule==
===January===
{|class=wikitable
! Week !! Tournament !! Champion
|-
|rowspan=3|29 Dec||[[2031 Harbour Classic|Harbour Classic]]<br />[[Portville]], Nowhere<br />ATP Tour 250<br />Hard – $500,000 – 28S/16D<br />[[2031 Harbour Classic – Singles|Singles]] – [[2031 Harbour Classic – Doubles|Doubles]]|| [[Invented Winner]]
|-
| style="background:#fff;" |[[2031 Lake Open|Lake Open]]<br />[[Lakeside]], Nowhere<br />International Series<br />$380,000 – hard <br> [[2031 Lake Open – Men's singles|Singles]]|| [[Invented Winner]]
|-
|[[2031 Hall Cup]]<br />[[Hallton]], Nowhere<br />ATP 500<br />€597,900 − Clay (red) − 32S/16Q/16D <br> [[2031 Hall Cup – Singles|Singles]]|| [[Invented Winner]]
|-
|Jan 12<br />Jan 19||[[2031 Invented Slam|Invented Slam]]<br />[[Bigcity]], Nowhere<br />Grand Slam<br />Hard – {{A$|1,000,000}}<br />128S/64D/32X<br />[[2031 Invented Slam – Men's singles|Singles]]|| [[Invented Winner]]
|-
|{{nowrap|3 Nov}}||[[2031 Indoor Trophy|Indoor Trophy]]<br />[[Roofton]], Nowhere<br />ATP Tour 250<br />$791,750 – carpet (i) 32S/16D <br> [[2031 Indoor Trophy – Singles|Singles]]|| [[Invented Winner]]
|-
|[[2031 Bare Event|Bare Event]]<br />[[Bareville]], Nowhere<br />{{dl2|2031 Bare Event|S=1}}|| [[Invented Winner]]
|}
"""


def test_schedule_entries_read_week_surface_category_and_draw_size():
    entries = {entry.draw_title: entry for entry in schedule_entries(SCHEDULE, 2031)}
    harbour = entries["2031 Harbour Classic – Singles"]
    assert harbour.week_starts == (date(2030, 12, 29),)
    assert (harbour.category, harbour.surface, harbour.indoor, harbour.draw_size) == (
        "ATP Tour 250", "hard", False, 28
    )
    lake = entries["2031 Lake Open – Men's singles"]
    assert lake.week_starts == (date(2030, 12, 29),)
    assert (lake.category, lake.surface, lake.draw_size) == ("International Series", "hard", None)
    hall = entries["2031 Hall Cup – Singles"]
    assert (hall.category, hall.surface, hall.draw_size) == ("ATP 500", "clay", 32)
    slam = entries["2031 Invented Slam – Men's singles"]
    assert slam.week_starts == (date(2031, 1, 12), date(2031, 1, 19))
    assert (slam.category, slam.surface, slam.draw_size) == ("Grand Slam", "hard", 128)
    indoor = entries["2031 Indoor Trophy – Singles"]
    assert indoor.week_starts == (date(2031, 11, 3),)
    assert (indoor.surface, indoor.indoor, indoor.draw_size) == ("carpet", True, 32)


def test_a_row_without_surface_line_leaves_the_metadata_empty():
    entries = {entry.draw_title: entry for entry in schedule_entries(SCHEDULE, 2031)}
    bare = entries["2031 Bare Event – Singles"]
    assert bare.week_starts == (date(2031, 11, 3),)
    assert (bare.category, bare.surface, bare.draw_size) == (None, None, None)


def test_entries_follow_draw_titles_order():
    assert [entry.draw_title for entry in schedule_entries(SCHEDULE, 2031)] == list(
        draw_titles(SCHEDULE, 2031)
    )


def test_an_unreadable_week_cell_does_not_inherit_the_previous_date():
    text = SCHEDULE.replace(
        "|-\n|[[2031 Bare Event|Bare Event]]",
        "|-\n|TBD||[[2031 Bare Event|Bare Event]]",
    )
    entries = {entry.draw_title: entry for entry in schedule_entries(text, 2031)}
    assert entries["2031 Bare Event – Singles"].week_starts == ()
    assert entries["2031 Hall Cup – Singles"].week_starts == (date(2030, 12, 29),)


def test_a_rowspan_continuation_linking_its_draw_only_by_dl2_keeps_the_date():
    text = SCHEDULE.replace(
        "|[[2031 Hall Cup]]<br />[[Hallton]], Nowhere<br />ATP 500<br />€597,900 − Clay (red) − 32S/16Q/16D <br> [[2031 Hall Cup – Singles|Singles]]",
        "|ATP 250<br />Hard – $1 – 4S/2D<br />{{dl2|2031 Hall Cup|S=1}}",
    )
    entries = {entry.draw_title: entry for entry in schedule_entries(text, 2031)}
    assert entries["2031 Hall Cup – Singles"].week_starts == (date(2030, 12, 29),)


# The layout of the 2027 season article: links by ``dlt`` and no prize money yet.
SCHEDULE_2027 = """
== Schedule ==
; Key
{| class="wikitable"
|-
|[[ATP 250 tournaments|ATP 250]]
|}
=== January ===
{| class="wikitable"
! scope="col" |Week
! scope="col" |Tournament
|- style="vertical-align:top;"
| rowspan="3" |4 Jan
| style="background:#ECF2FF;" |[[2031 Team Cup|Team Cup]]<br/>[[Portville]]<br/>Team Cup<br/>Hard –  – 18 teams
|
|- style="vertical-align:top;"
| rowspan="2" |[[2031 Harbour Classic|Harbour Classic]]<br/>[[Portville]], Nowhere<br/>ATP 250<br/>Hard (i) –  – 28S<br/>
{{dlt|2031 Harbour Classic}}
|
|- style="vertical-align:top;"
|
|- style="vertical-align:top;"
| rowspan="2" |18 Jan
25 Jan
| rowspan="2" |[[2031 Invented Slam|Invented Slam]]<br/>
[[Bigcity]], Nowhere<br/>
Grand Slam<br/>
Hard –  – 128S<br/>
{{Draw links tour|2031 Invented Slam|xd=1}}
|
|- style="vertical-align:top;"
|
|}
== Results ==
{{dlt|2031 Elsewhere Open}}
"""


def test_a_dlt_template_may_link_either_singles_title():
    assert draw_titles(SCHEDULE_2027, 2031) == (
        "2031 Harbour Classic – Singles", "2031 Harbour Classic – Men's singles",
        "2031 Invented Slam – Singles", "2031 Invented Slam – Men's singles",
    )
    assert draw_titles("==Schedule==\n{{dlt|}} {{dlt|xd=1}}", 2031) == ()


def test_the_2027_layout_gives_every_fact_of_the_row():
    entries = {entry.draw_title: entry for entry in schedule_entries(SCHEDULE_2027, 2031)}
    assert len(entries) == 4
    harbour = entries["2031 Harbour Classic – Singles"]
    assert harbour.week_starts == (date(2031, 1, 4),)
    assert (harbour.category, harbour.surface, harbour.indoor, harbour.draw_size) == (
        "ATP 250", "hard", True, 28
    )
    slam = entries["2031 Invented Slam – Men's singles"]
    assert slam.week_starts == (date(2031, 1, 18), date(2031, 1, 25))
    assert (slam.category, slam.surface, slam.draw_size) == ("Grand Slam", "hard", 128)


def test_a_rowspan_continuation_linking_its_draw_only_by_dlt_keeps_the_date():
    text = SCHEDULE_2027.replace(
        "[[2031 Harbour Classic|Harbour Classic]]<br/>[[Portville]], Nowhere<br/>ATP 250<br/>"
        "Hard (i) –  – 28S<br/>\n", "")
    (entry, *_) = schedule_entries(text, 2031)
    assert entry.week_starts == (date(2031, 1, 4),)


def test_one_week_on_two_lines_is_still_one_week_and_a_half_read_cell_is_none():
    for cell, weeks in (("18\nJan", (date(2031, 1, 18),)), ("18 Jan\nTBD", ())):
        entries = schedule_entries(SCHEDULE_2027.replace("18 Jan\n25 Jan", cell), 2031)
        assert entries[-1].week_starts == weeks
