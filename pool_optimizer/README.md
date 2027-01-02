# ATP Pool Pick Optimizer

Pick recommender for the 2026 ATP tennis pool (13 Slam/Masters events, 5 picks
per event, 77 participants). Optimizes **P(finishing top-3 of the week)** —
the thing that pays — not raw expected points.

> **Not in this repo (kept private, see `.gitignore`):** the commissioner's
> workbooks under `data/` (`NN - <Event>.xlsm`, `ChoixTournois_2026.xlsx`,
> `Choix<Event>.xlsx`) hold every pooler's name and picks, and PLAYBOOK.md /
> INTEL.md hold named rival notes. The parsers, scoring tests and backtests
> need those workbooks in `data/` to run.

**→ PLAYBOOK.md (private) is the operating manual**: the strategy and its
evidence, the pre-tournament research ritual, the remaining US Open steps, and
the Shanghai/Paris checklists (what to archive, refresh and re-run per event).
This README covers the code; the playbook covers the process.

This tool and `data/` stay in place, read-only to the new `tennis_pool` tool,
until every cutover condition holds. Parity is checked (#76), but the
commissioner has not confirmed the rules (#75). See
[local operation and migration](../docs/pool/operations.md) for the freeze,
shadow-run, cutover and rollback steps.

## How it works

1. **Parsers** ([pool/parsers.py](pool/parsers.py)) read the commissioner's
   workbooks: draws with results, rankings, everyone's picks, quota banks.
2. **Scoring formulas** ([pool/scoring.py](pool/scoring.py)) now import shared
   arithmetic from `tennis_pool.scoring`. The historical claim of 515 matching
   player-event scores is not reproducible. The documented 564 comparisons were
   checked privately with `tennis_pool.parity` and all match (#76); that checked
   the new tool, not this one. The private-workbook diagnostic
   (`tests/test_scoring.py`) fails on missing fixtures/count mismatches and does
   not establish canonical service parity. Use `tennis_pool.results` for gated,
   ID-based complete-bracket scoring; this optimizer's reconstruction is legacy.
3. **Strength model** ([pool/strength.py](pool/strength.py)): Elo anchored on
   current ATP rank, updated with 2026 season results (recency- and
   hard-court-weighted), then calibrated to betting-market title odds
   (market fits) and cited, typed observations in `data/information.json`
   (withdrawals, injury hazards, Elo deltas; see
   [pool/information.py](pool/information.py)).
4. **Simulator** ([pool/simulate.py](pool/simulate.py)): Monte Carlo over the
   actual bracket, scoring every player per simulation with path-dependent
   bonuses (a dark horse crossing a top seed early is worth 50/win at a Slam).
5. **Opponent model** ([pool/opponents.py](pool/opponents.py)): samples what
   the 76 rivals will pick, using their exact remaining quotas, burned
   players, and revealed preferences. This is what turns "my points" into
   "probability I beat the field".
6. **Optimizer** ([pool/optimize.py](pool/optimize.py)): enumerates valid pick
   sets under my quota bank and ranks them by P(top-3).

## Usage

```bash
# before the draw is out: placeholder draws with proper seed placement
.venv/bin/python run_analysis.py preview --tournament "US Open" --sims 40000

# when the workbook with the real draw arrives (drop it in data/ first)
.venv/bin/python run_analysis.py analyze "data/11 - US Open.xlsm" --tournament "US Open"

# sanity: replay a completed tournament as of its eve
.venv/bin/python run_analysis.py backtest --tournament Cincinnati

# real draw from the commissioner's PDF (transcribed to JSON), capping this
# week's band spend so tokens are kept for a later event
.venv/bin/python run_analysis.py analyze --draw-json data/shanghai_draw_2026.json \
    --tournament Shanghai --quota 1,1,1,2

# fill the commissioner's entry form (keeps its Excel dropdowns intact);
# alternates pair by row with the picks; --verify-excel recalcs it in Excel (macOS)
.venv/bin/python fill_entry_form.py data/ChoixShanghai.xlsx --name "Noah Chamberland" \
    --picks Alcaraz Tiafoe Tien Khachanov Cerúndolo \
    --alts Zverev Fils Nakashima Rublev Lehečka --verify-excel

# merge cited research withdrawals and injury risks into data/information.json
# (and h2h tilts into form_overrides.json); --registry only creates the file
.venv/bin/python -m pool.merge_research data/research_paris.json --tournament Paris \
    --registry registry.json

# fit Elo deltas to the market odds in pool/calibrate.py (MARKET) and record
# them as elo_points market adjustments in data/information.json
.venv/bin/python -m pool.calibrate

# validate the scoring engine against all completed tournaments
.venv/bin/python tests/test_scoring.py
```

`data/information.json` (issue #17): `{"tournament": "Paris", "registry": ...,
"snapshot": ...}`, the tournament it is for, an `IdentityRegistry` and an
`InformationSnapshot` of cited observations, judged at the time of the run.
`data/events.json` binds each pool tournament to its canonical event ID
(`{"Paris": "<event id>"}`); the snapshot must be for that event. Active
verified withdrawals (in `analyze` a withdrawn player's slot becomes a lucky
loser), injury risks and `elo_points` market adjustments apply once per player;
conflicts refuse the run; stale, pending and missing information is printed and
never applied. See "Legacy pool tool" in `docs/architecture.md` for the format.
`data/form_overrides.json` now holds only `_h2h` and `_ownership_floor`
(hand-audited minimum field share); name-keyed Elo deltas, `"name="`
absolutes, `_withdrawals` and `_injury_risk` there refuse the run. None of it
reaches backtests.

Research files for `pool.merge_research` map each agent scope to its contract
block. Withdrawals and injury risks are lists of cited records:

```json
{"draw-agent": {
  "withdrawals": [{"player": "Sinner", "citation": "https://...",
                   "published_at": "2026-10-28T09:00:00+00:00", "certainty": 0.95,
                   "expires_at": "2026-11-03T00:00:00+00:00"}],
  "injury_risk": [{"player": "Fils", "probability": 0.08, "citation": "https://...",
                   "published_at": "2026-10-29T12:00:00+00:00", "certainty": 0.6,
                   "expires_at": "2026-11-03T00:00:00+00:00",
                   "effective_at": "2026-10-30T00:00:00+00:00"}],
  "h2h": [["Alcaraz", "Zverev", 15]],
  "notes": "..."}}
```

A block holds only `withdrawals`, `injury_risk`, `h2h` and `notes`. `player`
must match a registry display name up to `norm()`; times need a UTC offset; `effective_at` is optional and defaults to `published_at`; certainty
and probability lie in `[0, 1]`. Unknown names, unknown fields, missing
citations, the old bare forms (`"withdrawals": ["Name"]`, `"injury_risk":
{"Name": 0.1}`) and any `elo_delta` refuse the merge: only `pool.calibrate`
market fits move Elo. Scopes that agree are separate citations applied once;
scopes that disagree refuse. Re-merging an edited file supersedes each changed
record. `pool.calibrate` writes one record per market player (fitted delta,
cited odds sweep `MARKET_CITATION`, valid seven days); a re-fit supersedes it.
An `h2h`-only file needs no `information.json`. `pool.calibrate` simulates the
draw after active withdrawals, as `analyze` does. Both writers check the result
as a live run would read it, write nothing on a refusal and replace files
atomically under a shared lock; `merge_research` changes both of its files or
neither. `data/events.json` must bind the tournament first. Setup: `python3 -m venv .venv && .venv/bin/pip install numpy openpyxl pypdf`.

## Strategy notes (why this beats template picking)

- Weekly money goes to top-3 of 77. Expected-points-maximizing chalk ties the
  crowd; you need the champion **plus** differentiation.
- Upset bonuses are cumulative and huge at Slams (unseeded beats top-4 seed =
  50/win), so an unseeded player whose path crosses giants early can outscore
  a quarterfinalist seed.
- The optimizer naturally penalizes picks the crowd holds (their runs raise
  the top-3 bar for everyone) and picks that collide early in the draw.
- Season quota: bands are use-it-or-lose-it per Slam group; player cap is
  5 uses. The tool reports the usage cost of each recommendation.
