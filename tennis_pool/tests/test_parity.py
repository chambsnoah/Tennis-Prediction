"""The private parity check, run only on invented workbooks.

Player N is ranked and seeded N, and the better rank always wins. So the round a
player loses in follows from N, and the points below are read off the rule tables
by hand. At the Slam, unseeded player 128 beats top seed 1 first (bonus 50).
"""

import json
import os

from openpyxl import Workbook, load_workbook
import pytest

from tennis_pool import parity
from tennis_pool.workbooks import TOURNAMENTS

EVENTS = ("Australie", "Indian Wells", "Monte Carlo")
# size, entrants, seeds, rounds
LAYOUT = {"Australie": (128, 128, 32, 7), "Indian Wells": (128, 96, 32, 7),
          "Monte Carlo": (64, 56, 16, 6)}
ALPHA, BRAVO = "Secret Alpha", "Secret Bravo"
# player: (finish, bonus)
SLAM = {1: (1, 0), 2: (200, 0), 5: (50, 0), 9: (30, 0), 128: (7, 50)}
POINTS = {
    (ALPHA, "Australie"): SLAM,
    # Player 3 came in for player 1.
    (BRAVO, "Australie"): {3: (90, 0), **{n: p for n, p in SLAM.items() if n != 1}},
    **{(who, "Indian Wells"): {1: (100, 0), 3: (45, 0), 6: (25, 0), 10: (15, 0), 40: (4, 0)}
       for who in (ALPHA, BRAVO)},
    **{(who, "Monte Carlo"): {2: (70, 0), 4: (45, 0), 7: (25, 0), 20: (7, 0), 41: (1, 0)}
       for who in (ALPHA, BRAVO)},
}
TOTALS = {ALPHA: (338, 189, 148), BRAVO: (427, 189, 148)}


def name(number):
    return f"Hidden Player {number}"


def band(number, seeds):
    if number > seeds:
        return "NF"
    return "#" + next(b for limit, b in ((4, "1-4"), (8, "5-8"), (16, "9-16"), (32, "17-32"))
                      if number <= limit)


def bracket(size):
    order = [1]
    while len(order) < size:
        order = [n for top in order for n in (top, 2 * len(order) + 1 - top)]
    return order


def event_book(event):
    size, entrants, seeds, rounds = LAYOUT[event]
    order = bracket(size)
    lines = [[] for _ in order]
    active = list(order)
    for number in range(1, rounds + 1):
        block = size // len(active)
        winners = []
        for i in range(0, len(active), 2):
            pair = active[i:i + 2]
            winner = 128 if event == "Australie" and set(pair) == {1, 128} else min(pair)
            winners.append(winner)
            for j, opponent in enumerate(reversed(pair)):
                shown = name(opponent) if opponent <= entrants else "BYE"
                cells = [shown, name(winner)] if number == rounds else [shown, i, name(winner)]
                for line in lines[(i + j) * block:(i + j + 1) * block]:
                    line.extend(cells)
        active = winners
    wb = Workbook()
    ws = wb.active
    ws.title = "Draw"
    ws.append(["Draw", "Player", "Rank", "Seed"])
    for position, (number, line) in enumerate(zip(order, lines), 1):
        real = number <= entrants
        ws.append([position, name(number) if real else "BYE", number if real else 9999,
                   number if number <= seeds else None, *line])
    ws = wb.create_sheet(event.replace(" ", ""))
    for _ in range(4):
        ws.append(["Heading"])
    for who in (ALPHA, BRAVO):
        for i, (number, (finish, bonus)) in enumerate(POINTS[who, event].items(), 1):
            ws.append([f"{who}_{i}", None, name(number), None, finish, bonus or None,
                       finish + bonus])
    return wb


def add_history(wb):
    ws = wb.create_sheet("Choix")
    ws.append(["Participants", None, *(v for t in TOURNAMENTS for v in (t, "Band"))])
    for who in (ALPHA, BRAVO):
        for i in range(5):
            row = [who if i == 0 else None, f"Joueur {i + 1}", *[None] * 26]
            for event in EVENTS:
                number = sorted(POINTS[who, event])[i]
                column = 2 + 2 * TOURNAMENTS.index(event)
                row[column:column + 2] = name(number), band(number, LAYOUT[event][2])
            ws.append(row)
    ws = wb.create_sheet("Classement")
    ws.cell(4, 1, "Position")
    ws.cell(4, 2, "Participants")
    ws.cell(4, 17, "Total")
    for position, who in enumerate((BRAVO, ALPHA), 1):
        row = [position, who, *[None] * 13, 0, sum(TOTALS[who])]
        for event, points in zip(EVENTS, TOTALS[who]):
            row[2 + TOURNAMENTS.index(event)] = points
        ws.append(row)


def season_book():
    wb = Workbook()
    ws = wb.active
    ws.title = "Banques (Solde restant)"
    bands = ("1-4", "5-8", "9-16", "17-32")
    ws.append([None, None, "Tournois Grand Chelem", *[None] * 3, "Tournois Masters"])
    ws.append([None, None, *bands, *bands])
    for who in (ALPHA, BRAVO):
        ws.append([None, who, 2, 3, 3, 4, 5, 7, 8, 7, None, 0, None])
    ws = wb.create_sheet("ChoixSommaire")
    ws.cell(3, 2, ALPHA)
    ws.cell(3, 3, BRAVO)
    # The season file still lists player 1, whom player 3 replaced afterwards.
    uses = {who: [n for event in EVENTS for n in POINTS[ALPHA, event]] for who in (ALPHA, BRAVO)}
    for i, number in enumerate(sorted({*uses[ALPHA], *uses[BRAVO]})):
        ws.cell(5 + i, 1, name(number))
        ws.cell(5 + i, 2, uses[ALPHA].count(number))
        ws.cell(5 + i, 3, uses[BRAVO].count(number))
    slots = [v for i in range(1, 6) for v in (f"Joueur #{i}", "Type")]
    for event in EVENTS:
        ws = wb.create_sheet(event)
        ws.append([None])
        ws.append([None, None, "Choix principaux"])
        ws.append([None, None, *slots, None, *slots, *[None] * 8, "Excel"])
        for i, who in enumerate((ALPHA, BRAVO), 1):
            picks = [v for n in sorted(POINTS[ALPHA, event])
                     for v in (name(n), band(n, LAYOUT[event][2]))]
            came_in = [name(3), "#1-4"] if (who, event) == (BRAVO, "Australie") else [None] * 2
            ws.append([i, who, *picks, None, *came_in, *[None] * 16, 1])
    return wb


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    monkeypatch.setattr(parity, "DOCUMENTED_EVENTS", EVENTS)
    monkeypatch.setattr(parity, "DOCUMENTED_COMPARISONS", 16)
    folder = tmp_path / "private-events"
    folder.mkdir()
    for event in EVENTS:
        wb = event_book(event)
        if event == EVENTS[-1]:
            add_history(wb)
        wb.save(path_of(tmp_path, event))
    season_book().save(tmp_path / "private-season.xlsx")
    return tmp_path


def path_of(root, event):
    return root / "private-events" / f"{TOURNAMENTS.index(event) + 1:02d} - {event}.xlsx"


def run(root, capsys, *extra):
    code = parity.main(["--events", str(root / "private-events"),
                        "--season", str(root / "private-season.xlsx"),
                        "--out", str(root / "out"), *(extra or ("--allow-provisional",))])
    captured = capsys.readouterr()
    for secret in ("Secret", "Hidden", "private", "Alpha", "Heading"):
        assert secret.casefold() not in (captured.out + captured.err).casefold()
    return code, json.loads(captured.out)


def change(path, sheet, cell, value):
    wb = load_workbook(path)
    wb[sheet][cell] = value
    wb.save(path)


def test_matching_workbooks_pass_every_comparison(corpus, capsys):
    before = {p: p.read_bytes() for p in corpus.rglob("*.xlsx")}
    code, found = run(corpus, capsys)
    assert (code, found["passed"], found["rules"]) == (0, True, "provisional")
    scoring = found["scoring"]
    # Six Slam players, then five at each Masters: shared picks count once.
    assert [scoring[k] for k in ("counted", "compared", "matched")] == [16, 16, 16]
    assert found["season"]["differences"] == {} and found["season"]["entries"] == 2
    assert found["season"]["compared"] > 50
    assert found["full_path"] == {"passed": True, "entry_events": 6,
                                  "notes": {"activated_substitutes": 1}}
    assert {p: p.read_bytes() for p in corpus.rglob("*.xlsx")} == before
    assert (corpus / "out").stat().st_mode & 0o077 == 0
    assert (corpus / "out" / "details.json").stat().st_mode & 0o077 == 0


def test_a_scoring_difference_is_counted_and_named_only_in_the_private_file(corpus, capsys):
    change(path_of(corpus, "Australie"), "Australie", "F9", 40)     # player 128's bonus
    code, found = run(corpus, capsys)
    event = found["scoring"]["events"]["australian_open"]
    assert code == 1 and not found["passed"] and not event["passed"]
    # The other entry's row for the same player still says 50.
    assert event["counts"] == {"contradictory_rows": 1}
    change(path_of(corpus, "Australie"), "Australie", "F14", 40)
    (corpus / "out" / "details.json").unlink()
    (corpus / "out").rmdir()
    _, found = run(corpus, capsys)
    assert found["scoring"]["events"]["australian_open"]["counts"] == {"bonus_points": 1}
    detail = json.loads((corpus / "out" / "details.json").read_text())["scoring"]
    assert [(d["player"], d["calculated"]) for d in detail] == [("hidden player 128", [7, 50, 57])]


def test_the_documented_count_is_checked_even_when_every_row_matches(
    corpus, capsys, monkeypatch,
):
    monkeypatch.setattr(parity, "DOCUMENTED_COMPARISONS", 564)
    code, found = run(corpus, capsys)
    assert code == 1 and not found["scoring"]["passed"]
    assert found["scoring"]["matched"] == found["scoring"]["counted"] == 16


def test_season_differences_are_counted_by_kind(corpus, capsys):
    change(corpus / "private-season.xlsx", "Banques (Solde restant)", "C3", 1)
    change(path_of(corpus, EVENTS[-1]), "Classement", "C6", 300)
    change(path_of(corpus, EVENTS[-1]), "Classement", "Q6", 637)
    code, found = run(corpus, capsys)
    assert code == 1 and found["scoring"]["passed"] and not found["full_path"]["passed"]
    assert found["season"]["differences"] == {
        "event_points": 1, "season_points": 1, "slam:1-4": 1}
    assert found["season"]["entries_with_differences"] == 1
    assert found["season"]["season_totals_that_follow_from_their_parts"] == 1


@pytest.mark.parametrize("cell,value,reason", [
    ("G2", name(2), "conflicting_bracket_results"),
    ("E2", "Hidden Stranger", "unknown_bracket_player"),
    ("D2", 40, "draw_seed_count_mismatch"),
])
def test_a_broken_event_is_refused_with_a_fixed_code(corpus, capsys, cell, value, reason):
    change(path_of(corpus, "Australie"), "Draw", cell, value)
    _, found = run(corpus, capsys)
    assert found["scoring"]["events"]["australian_open"]["refused"] == reason


def test_an_incomplete_sheet_is_refused_not_repaired(corpus, capsys):
    for cell in ("C4", "E4"):
        change(corpus / "private-season.xlsx", "Australie", cell, None)
    code, found = run(corpus, capsys)
    assert code == 1 and found["season"]["refused"] == {"not_five_picks": 1}


def test_a_slot_the_commissioner_emptied_scores_nothing_and_is_noted(corpus, capsys):
    # Alpha's player 40 is taken out everywhere: sheet, results, standings.
    season, event = corpus / "private-season.xlsx", path_of(corpus, "Indian Wells")
    change(season, "Indian Wells", "K4", None)
    change(season, "Indian Wells", "L4", "ERREUR")
    row = {name(n): i for i, n in enumerate(sorted({
        n for e in EVENTS for n in POINTS[ALPHA, e]}), 5)}[name(40)]
    change(season, "ChoixSommaire", f"B{row}", 0)
    change(event, "IndianWells", "C9", None)
    last = path_of(corpus, EVENTS[-1])
    for cell, value in (("E6", None), ("F6", None)):
        change(last, "Choix", cell, value)     # Alpha's fifth line
    for cell, value in (("D6", 185), ("Q6", 671)):
        change(last, "Classement", cell, value)
    _, found = run(corpus, capsys)
    assert found["season"]["differences"] == {} and found["full_path"]["passed"]
    assert found["full_path"]["notes"]["slots_emptied_without_a_debit"] == 1
    # The other four picks are still compared.
    change(season, "Indian Wells", "D4", "#5-8")
    (corpus / "out" / "details.json").unlink()
    (corpus / "out").rmdir()
    _, found = run(corpus, capsys)
    assert found["season"]["differences"] == {"submitted_band": 1}


def test_an_entry_found_only_on_a_results_sheet_cannot_pass(corpus, capsys):
    change(path_of(corpus, "Australie"), "Australie", "A15", "Secret Charlie_1")
    change(path_of(corpus, "Australie"), "Australie", "C15", name(2))
    for cell, value in (("E15", 200), ("G15", 200)):
        change(path_of(corpus, "Australie"), "Australie", cell, value)
    code, found = run(corpus, capsys)
    assert code == 1 and found["season"]["entries"] == 3
    assert found["season"]["missing_values"] == 2     # no bank row, no standings row
    assert found["full_path"]["notes"]["pick_history_unlike_results_sheet"] == 1


@pytest.mark.parametrize("number,note", [
    (6, "substitutes_of_another_band"), (2, "substitutes_also_a_pick"),
])
def test_substitutes_our_rules_refuse_are_counted_not_accepted(corpus, capsys, number, note):
    change(corpus / "private-season.xlsx", "Australie", "N4", name(number))
    code, found = run(corpus, capsys)
    assert code == 0 and found["full_path"]["notes"][note] == 1


@pytest.mark.parametrize("listed,note", [
    (None, "replacements_not_on_the_sheet"), (4, "replacements_not_on_the_sheet"),
])
def test_an_unlisted_replacement_is_scored_and_noted(corpus, capsys, listed, note):
    change(corpus / "private-season.xlsx", "Australie", "N5", listed and name(listed))
    code, found = run(corpus, capsys)
    assert code == 0 and found["full_path"]["notes"] == {note: 1}


@pytest.mark.parametrize("book,sheet,cells", [
    ("season", "Banques (Solde restant)", ("C3",)),
    ("season", "Banques (Solde restant)", tuple(f"{c}3" for c in "BCDEFGHIJL")),
    ("season", "ChoixSommaire", ("B5",)),
    ("last", "Classement", ("Q6",)), ("last", "Classement", ("D6",)),
    ("last", "Classement", tuple(f"{c}6" for c in "ABCDFPQ")),
])
def test_a_missing_required_value_or_row_cannot_pass(corpus, capsys, book, sheet, cells):
    path = corpus / "private-season.xlsx" if book == "season" else path_of(corpus, EVENTS[-1])
    for cell in cells:
        change(path, sheet, cell, None)
    code, found = run(corpus, capsys)
    assert code == 1 and not found["season"]["passed"]
    assert found["season"]["missing_values"] == 1 and found["season"]["differences"] == {}


def test_emptied_slots_never_share_one_player():
    assert len({parity._emptied(event) for event in TOURNAMENTS}) == 13


def test_a_changed_pick_history_or_missing_event_sheet_fails(corpus, capsys):
    change(path_of(corpus, EVENTS[-1]), "Choix", "C2", name(4))
    wb = load_workbook(corpus / "private-season.xlsx")
    del wb["Indian Wells"]
    wb.save(corpus / "private-season.xlsx")
    code, found = run(corpus, capsys)
    assert code == 1 and not found["full_path"]["passed"] and not found["season"]["passed"]
    assert found["full_path"]["notes"]["pick_history_unlike_results_sheet"] == 1
    assert found["season"]["missing_sheets"] == ["season_event_sheets"]


@pytest.mark.parametrize("label,unlike", [("Substitut 1", 0), ("Joueur 6", 1)])
def test_only_an_unused_substitute_may_be_extra_in_the_pick_history(
        corpus, capsys, label, unlike):
    path = path_of(corpus, EVENTS[-1])
    for cell, value in (("B12", label), ("C12", name(4)), ("D12", "#1-4")):
        change(path, "Choix", cell, value)     # a sixth line under Bravo
    code, found = run(corpus, capsys)
    assert found["full_path"]["notes"].get("pick_history_unlike_results_sheet", 0) == unlike
    assert found["full_path"]["passed"] is (not unlike) and code == unlike


def test_strict_rules_still_refuse(corpus, capsys):
    code = parity.main(["--events", str(corpus / "private-events"),
                        "--season", str(corpus / "private-season.xlsx"),
                        "--out", str(corpus / "out")])
    assert code == 2
    assert json.loads(capsys.readouterr().out)["refused"] == "rules_unresolved"
    assert not (corpus / "out").exists()


@pytest.mark.parametrize("breakage,reason", [
    (lambda root: (root / "private-season.xlsx").unlink(), "file_unavailable"),
    (lambda root: (root / "private-season.xlsx").write_bytes(b"Secret"), "unexpected_error"),
    (lambda root: (root / "out").mkdir(), "out_already_exists"),
    (lambda root: (root / ".git").mkdir(), "out_is_inside_a_repository"),
    (lambda root: os.rename(path_of(root, "Australie"),
                            root / "private-events" / "14 - Secret.xlsx"),
     "unexpected_or_duplicate_event_file"),
])
def test_refusals_never_echo_private_text(corpus, capsys, breakage, reason):
    breakage(corpus)
    assert run(corpus, capsys) == (
        2, {"check": "workbook-parity", "passed": False, "refused": reason})
