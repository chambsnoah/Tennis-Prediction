# Canonical Contracts and Models

Reference for the versioned records and model boundaries in `tennis_api`.

## Canonical Contracts

New pipeline code imports versioned records from
`tennis_api.models.canonical`, not the legacy provider models. The module defines
opaque namespaced player/event/match IDs, provenance, events, matches and scores,
ranking snapshots, measured player-match counts, fixed-order draws, and the
`MatchProbabilityProvider.predict(PredictionContext)` interface. Canonical IDs
must be resolved by adapters; names are display labels, not identity keys.

Records are immutable and support JSON-compatible `to_dict()` / `from_dict()`.
Every nested record requires schema version 1; unknown versions/fields fail
closed. Missing rankings/statistics are `None`, never plausible numeric defaults.
Times must be timezone-aware; date-only match times remain dates and are excluded
from history until the entire UTC day has passed. A match with no play time
(`occurred_at` is `None`) may carry `event_start_date`, its event's start date,
which is never a play time: such results are ordered by event start date, then
round (`played_position`), and count as history only for cutoffs after that
date's start. A match without either is unknown-time and never history. The
field is left out of `to_dict()` when unset, so existing digests do not change.
Availability must strictly
precede the prediction cutoff. When `PredictionContext.target_match_id` is set,
the target result is rejected from history; it defaults to `None`, so callers
that omit it must exclude the target result from `history` themselves.

Winners are player IDs. Scores and probabilities use player1/player2 order;
`swapped()` reverses scores or complements win probability without changing the
winner's or withdrawn player's identity. Unknown withdrawal identity stays
`None`; a known withdrawal identifies an entrant, never the walkover winner.
Probability responses declare model/calibration versions,
cutoff, coverage, warnings and whether availability risk is already included.
Call `require_context(context)` before consuming a response.
The response's `context_digest` must equal `context.digest`, binding all request
inputs (including event, format and historical snapshots) while preserving swaps.
Missing calibration version explicitly means uncalibrated; this interface does
not validate a model or imply detailed score/serve forecasts.

## Neutral Tournament Simulation

`tennis_api.simulation.tournament.simulate_tournament` runs neutral draws.
Install `--extra simulation` for NumPy without the ML stack (`ml` also supplies
NumPy). It accepts a canonical `Draw` and `MatchProbabilityProvider`:

```python
import numpy as np
from tennis_api.simulation.tournament import simulate_tournament

result = simulate_tournament(
    draw, provider, cutoff=cutoff, simulations=20_000,
    rng=np.random.default_rng(7),
)
```

`draw`, `provider` and the timezone-aware `cutoff` are caller-supplied; no live
source, model, or fallback is selected automatically. Optional `rankings`,
`history` and `statistics` are canonical as-of snapshots. Rankings are filtered
to each matchup; shared history/statistics must strictly predate the cutoff.
The provider is queried once per unique modeled pair in each round, not once per
simulation, so repeated samples of the same pair share one entry in
`result.predictions`. Each response's binding is validated, and its
model/calibration versions, coverage and warnings are retained there. Surface and best-of format come from the event unchanged.

Arrays in `result.rounds` contain bracket-ordered player1/player2/winner indices
into `result.player_ids`, plus `OutcomeKind` codes. `-1` means a vacant side or
no champion. `result.round_reach[player, simulation]` is the last round entered,
with `round_count + 1` for a champion and zero for a pre-event withdrawal. A bye
advances a player but is not a played win; use outcome kinds to distinguish
contested decisions, uncontested advancement, forced retirements and vacancies.
Arrays are read-only by default. Pool points, upset bonuses and roster choices
are deliberately absent. Unresolved qualifiers/lucky losers fail closed; resolve
them or supply an explicitly revised draw. Replacements keep their fixed slots.

There are **no implicit injury/withdrawal hazards**. Optional `withdrawn` is a
frozenset of pre-first-match withdrawn player IDs. Optional `retirements` is a
tuple of `ForcedRetirement(player_id, round_number)` scenarios, applied only if
that player reaches a contested match in that round. Simultaneous opponent
retirements require adjudication and raise an error; all-withdrawn brackets have
no champion. Any explicit availability scenario rejects provider responses that
already include availability risk. Provider-only probabilities may marginalize
retirement risk, but `DECIDED` never asserts a completed match or invents a
retirement identity, scoreline or duration. Scenario runs are conditional on
caller assumptions, not estimates of the scenarios' likelihood.

For replay, retain the original draw and as-of inputs, provider artifacts,
locked NumPy version, simulation count, and the returned draw digest, cutoff,
simulator version, scenario configuration and initial RNG state JSON. Restore
the named NumPy bit generator's state before replay; seeds reproduce runs within
the same implementation/dependency versions. This simulator is not wired to the
legacy web optimizer and does not establish prediction quality.

The strict simulation type gate is
`uv run --locked --extra simulation mypy --python-version 3.13 tennis_api/simulation/tournament.py`.
The parser target accommodates NumPy's newer stubs; runtime tests cover 3.11-3.13.

The boundary is source adapters -> canonical records -> as-of tennis features ->
probability provider -> neutral simulation -> pool objectives -> presentation.
Prediction contexts accept no arbitrary feature dictionary or pool ownership,
quotas or scores. Legacy imports stay unchanged. Fabricated statistics defaults
were removed, but older numeric exports cannot be repaired without the
original observations and must not be migrated as measured data. Legacy ensemble
artifacts require retraining. Provider adapters are future work; canonical
contracts do not fetch or approve source data.

## Reviewed Player Identities

`tennis_api.models.identity.IdentityRegistry` is the player-identity adapter boundary.
It stores canonical `Player` records, reviewed `ProviderMapping` records and
`ReviewedAlias` records for workbook names. Each mapping carries source evidence,
reviewer and timezone-aware review time. Provider IDs are opaque strings scoped
by source and tour, preserving leading zeros; duplicate/colliding keys and dangling
or cross-tour player references fail at registry construction.

Call `resolve(source=..., tour=Tour.ATP, external_id=...)` for historical/current
provider records or `resolve(source=..., tour=Tour.ATP, name=...)` for an exact
reviewed workbook alias. Unknown provider IDs never fall back to names. Accent,
case and surname normalization is used only by `candidates()` for review, never
to accept an identity. A supplied provider ID and conflicting reviewed name also
fail closed. Catch `IdentityResolutionError` to quarantine the input with its
`reason` and candidate IDs; do not emit canonical training records for that row.

Registries are immutable revision snapshots with strict version-1 JSON
`to_dict()` / `from_dict()` round trips and an order-independent SHA-256 `digest`.
Record revision and digest with downstream datasets. To approve a candidate or
rename, create a new revision with an evidenced mapping/alias and keep the old
snapshot for replay. Changing a display name never creates a new canonical ID.
The synthetic test mappings are not real source approvals; no live data is
fetched and legacy name-based APIs are unchanged until their adapters migrate.

## Cited Information Observations

`tennis_api.models.information` is a local, reporting-only replacement
contract for name-keyed form overrides. The legacy pool tool now reads it (see
"Legacy pool tool" below), and so do its writer scripts; its data files are not
migrated.
An `Observation` has a canonical player/event/tour scope, citation,
certainty in `[0, 1]`, positive `record_version`, registry revision/digest, and
`Provenance` containing the source, pinned source revision (`source_version`),
source record ID, observed/available/ingested timestamps. `effective_at` and
`expires_at` delimit its validity. All times are timezone-aware and normalized to
UTC. Missing observed times, record IDs, unsupported schemas/fields and invalid
payloads fail closed.

The payload is exactly one of `MarketAdjustment`, `AnalystOpinion`,
`VerifiedWithdrawal` or `InjuryRisk`; `observation.kind` is derived from that typed
payload. A market adjustment is a signed match-win probability change with explicit
`probability_points` (range `[-1, 1]`) or `percentage_points` (`[-100, 100]`) units
and independent, cited adjustment provenance. `0.02` probability points equals
`2` percentage points. An `elo_points` adjustment (`[-400, 400]`) is a rating
change, such as a fit to betting-market odds; it never converts to a
probability, so it never agrees with a probability adjustment. Analyst opinions are text, verified withdrawals require a
strict boolean, and injury estimates require a probability in `[0, 1]`. Certainty
does not turn an opinion into a measurement or replace injury probability.
Nothing in this module adjusts model probabilities, sums deltas or activates a
withdrawal automatically.

```python
from tennis_api.models.information import InformationCollection, InformationKind, Observation

# local_json is a version-1 observation JSON object without player_id,
# registry_revision or registry_digest; registry is a reviewed IdentityRegistry.
item = Observation.import_local(local_json, registry=registry, external_id="001")
# Alternatively name=... requires an exact, source/tour-scoped reviewed alias.
collection = InformationCollection(revision="local-r1", observations=(item,))
snapshot = collection.as_of(
    cutoff=prediction_cutoff, event_id=item.event_id, tour=item.tour,
    player_ids=(item.player_id,),
)
report = snapshot.state(item.player_id, InformationKind.INJURY_RISK)
print(report.status, report.missing)  # Never substitute missing risk with zero.
saved_json = snapshot.to_dict()      # InformationSnapshot.from_dict(...) replays it.
```

`Observation.from_dict()` replays already-canonical records; `import_local()`
resolves local source IDs or reviewed aliases and records the registry lineage.
Unknown provider IDs never fall back to names. `InformationCollection` and
`InformationSnapshot` are immutable version-1 contracts with strict JSON round
trips and deterministic SHA-256 digests. Collections deduplicate identical source
record/version imports, including imports resolved through different aliases;
different contents for that same key are rejected. `extend(revision=...,
observations=(... ,))` requires a new collection revision and retains prior record
versions. Record revisions cannot change player/event/tour/kind or move source
availability backwards. Local ingestion may arrive out of order when backfilling
older revisions; each record still has to meet its own ingestion cutoff. The
highest visible record version supersedes earlier
versions when known, even if its effective time is still pending; earlier cutoffs
retain their earlier versions. Preserve old collections/snapshots for audit.

Availability must be **strictly before** the cutoff. The default `locally_known`
mode also requires ingestion strictly before it. Active validity is
`effective_at <= cutoff < expires_at`; expiry at the cutoff is stale. Reports
retain separate `active`, `stale` and `pending` evidence tuples, with a status of
`active`, `conflicting`, `stale`, `pending` or `missing`. Every requested player
has a report for every kind; no active evidence means `missing=True`, including
stale/pending-only cases. Different active values are conflicts, regardless of
certainty or source preference. Equal values from independent records remain
separate citations, not accumulated adjustments; equivalent market units agree.
No conflicting winner is chosen. Only the requested event, tour and player roster
can enter a snapshot; information is never implicitly shared across events.

For a later local import to support a backtest, explicitly request
`mode=SnapshotMode.HISTORICAL_RECONSTRUCTION` and supply each observation's
`historical_snapshot: Provenance`. This must cite an archived snapshot record and
revision, captured no earlier than the observation's claimed source availability;
the archive itself must have been available strictly before the cutoff. It must
have been ingested no later than the observation that cites it. Reconstruction
mode requires this evidence for every selected record. A current snapshot,
backdated availability alone, or a later archive never establishes historical
knowledge. Mode and archive lineage persist in snapshot JSON/digests. These are
validated caller-supplied evidence declarations, not independent authentication of
the archive or permission to retrieve it; retain and review the cited artifacts.

**Legacy pool tool.** `pool_optimizer/pool/information.py` is the only path
by which withdrawals, injury hazards and market-fitted Elo deltas reach the
legacy strength model (`build_model`, `load_withdrawals`, `load_injury_risk`).
It reads `pool_optimizer/data/information.json`:

```json
{"tournament": "<pool tournament name>",
 "registry": <IdentityRegistry.to_dict()>, "snapshot": <InformationSnapshot.to_dict()>}
```

`pool_optimizer/data/events.json` is a separately reviewed binding
`{"<pool tournament name>": "<canonical event ID>"}`, one event per tournament.
A file for another tournament, a snapshot for an event other than the
tournament's bound one, or a tournament with no binding is refused. Validity is judged at the time of
the run: the stored snapshot is re-cut then, so a record that has expired is
stale and not applied, and one that has become effective since the cut
applies. A snapshot cut after the run time is refused, and re-cutting never
adds records. Every observation must name that registry's revision and digest, and every
snapshot player needs a registry `display_name` that matches the draw spelling
up to `norm()`; two players with the same normalized name are refused. Per
player, an active `VerifiedWithdrawal(withdrawn=True)` withdraws them, an
active `InjuryRisk` sets their extra per-match hazard, and an active
`MarketAdjustment` in `elo_points` sets their Elo delta. Each value is applied
once, however many agreeing records cite it, so duplicate name-key deltas can
no longer add up. Conflicting values, and market adjustments in probability
units, refuse the run (`InformationRefused`). Stale, pending and missing
information is printed by `run_analysis.py` and never applied, as are applied
names that match nobody in the draw. Backtests (`upto=`) read none of it.
Without the file nothing is applied, and the run says so.
`form_overrides.json` keeps only `_h2h`, `_ownership_floor` and `_`-prefixed
notes. Any name-keyed delta (`"name"` or `"name="`), `_withdrawals` or
`_injury_risk`, a duplicate JSON key, or two spellings of one ownership floor
refuses the run.

Two writers produce the file through `write_information`. `pool.calibrate`
records each market player's fitted delta as an `elo_points`
`MarketAdjustment` whose own provenance cites the odds sweep; the observation's
source is `pool.calibrate`, its source version describes the fit, its certainty
is how closely the simulated title probability matched the market's (the
smaller over the larger) and it expires after `FIT_VALID_FOR` (seven days).
`pool.merge_research` turns each cited research record into a
`VerifiedWithdrawal` or `InjuryRisk` observation (format in
`pool_optimizer/README.md`); its source version is the research file's name
and SHA-256 prefix. Research `elo_delta`, bare name lists, name -> hazard
maps and unknown block fields are refused: only market fits move Elo. Names resolve to the one registry
player whose `display_name` matches up to `norm()`, the rule the reader uses
for the draw; unknown or ambiguous names are refused, never guessed. The file's
registry is reused (`--registry` creates the file; another registry is
refused). Each fit or research item is one source record
(`<tournament>/market-fit/<player>` or `<tournament>/<scope>/<kind>/<player>`):
rewriting it with new content supersedes it as the next `record_version`, and
unchanged content keeps the existing record. New records are ingested at the
write time and the snapshot is re-cut just after it, keeping the file's roster
and records. The result is read back as the strength model reads it, so a
conflict with any record already in the file, a duplicate record or a record
not yet available refuses the write and nothing is saved. Files are replaced atomically, and each writer holds a lock
(`.pool-writers.lock` beside the files) from reading its files to replacing
them, so concurrent runs never drop each other's records. `merge_research`
still merges `h2h` tilts into `form_overrides.json` `_h2h` as before (an
`h2h`-only merge needs no typed file); it stages both files before replacing
either, puts back what was replaced if a replacement fails, and names the
kept backup if even that fails. `calibrate` fits on the draw after active withdrawals.
Alternatively, build the file by hand: import each cited note with
`Observation.import_local(..., registry=registry, name=...)`, collect them in an
`InformationCollection`, and cut `collection.as_of(cutoff=..., event_id=...,
tour=Tour.ATP, player_ids=...)` at the decision time.

**No live provider is approved for this workflow.** The
[historical source policy](data/historical_source_policy.json) remains
blocked. Snapshots explicitly report
`refresh_status="blocked_no_approved_provider"`; this module performs no network
refresh and adds no provider adapter. Existing legacy API examples in
the [README](../README.md) do not approve a source for information observations or backtests.

`tennis_api.source_policy.evaluate_gates(policy, as_of)` is the fail-closed check
a future retrieval preflight should call. Policy 2026-12-10.1 selects English
Wikipedia draw articles (a `wikimedia_dump` source) and defers JeffSackmann/tennis_atp.

For a GitHub source (the default kind) it allows `automated_ingestion`,
`publication` or `paid_prize_pool_use` only when the record holds verified access
at a full 40-character revision and verified terms with a recorded license. It also
needs README and license evidence whose URL path names the selected repository,
that revision and the file (a revision in a query or fragment does not count). It
also needs an unexpired rights-holder approval that names the source id, the action
and the revision and cites a `restricted:<id>` evidence reference with a nonblank
identifier.

For a `wikimedia_dump` source it needs verified access to one `enwiki-YYYYMMDD`
dump, verified terms with a recorded terms URL, and dump evidence whose URL is that
dump's own directory on dumps.wikimedia.org, read on or after the dump date. The
licence must be one the evaluator lists (only CC BY-SA 4.0 today) and its evidence
must be that licence's recorded legal-code URL. In place of a rights-holder approval
it needs a licence grant recorded by the project owner for the source id, the dump,
the licence and the action, with a review reference. The grant counts only for
actions the licence itself covers, so a NonCommercial licence can never back one.
No dump is pinned and no grant is recorded yet, so every action stays blocked.

An approval or grant recorded for one source never carries over to another source,
even a fork at the same revision, and each source kind accepts only its own
permission record. An unknown source kind is blocked. Owner selection, free-access
announcements and the declared `allowed_actions` flags are ignored as evidence;
`declared_actions_exceed_evidence` names any declared flag the evidence does not
back. It validates declarations and performs no network access.
Tests use synthetic records only and never read the separate `/tennis` project.

## Historical Ingestion

`tennis_api.ingestion` holds the #10 ingestion pieces. Only `dump_retrieval`
and the `fetch_enwiki` command fetch data, and only from the dump the source
policy pins, on a day `evaluate_gates` allows `automated_ingestion`, or with
`--monitoring-dump` from a newer monthly dump the policy admits for monitoring.

**Dump retrieval.** The pinned dump's `pages-articles-multistream` file is a
sequence of bzip2 streams of about 100 pages, with an index of
`offset:page id:title` lines. `fetch_pages` looks the wanted titles up in the
index and reads only their streams with HTTP byte ranges; `store_pages` keeps
each wanted page's exact `<page>` bytes as `pages/<page id>-<oldid>.xml`,
write-once, with its retrieval time in `pages.json`. `season_calendar.draw_titles`
picks the singles draws a season article's schedule links (plain links, or the
`dl2` and `dlt` templates). `python -m tennis_api.ingestion.fetch_enwiki` fetches the
season articles, then their draws (`--season-draws`) and the players in their
results (`--draw-players`), follows redirects, and writes a raw manifest.
Raw pages and manifests live outside git (the ignored `cache/` folder).

**Raw manifests.** `build_manifest(root, pages, policy, as_of)` hashes raw files
already on disk into a `RawManifest` that carries every field the policy's
`retrieval.manifest_required_fields` lists, one flat row per file: dump id,
policy version, relative path, UTC retrieval time (to the second), SHA-256, byte
count, terms reference, the owner's licence-grant reference, page id and
`oldid`. It refuses to run (`ManifestBlocked`, before reading any file) unless
the policy selects a `wikimedia_dump` source and `evaluate_gates` allows
`automated_ingestion`. The dump id, policy version, terms URL and grant
reference come from the policy record, not the caller. Paths must be normalised
POSIX paths that resolve inside the raw root, and a pinned dump holds one
revision per page, so a page may not appear at two `oldid`s. Repeat builds over
the same bytes give the same canonical JSON, and `digest` is the SHA-256 of
that stored text. A policy field the manifest copies must be a non-blank string. `verify_manifest`
names missing files and changed byte counts or hashes. `write_manifest` stores a
manifest once, into an existing directory, as exact UTF-8 bytes published
atomically from a temporary file and then synced with that directory: rewriting the same one is a no-op and a different one at the same
path raises `ManifestConflict`, so refreshing raw files needs a new manifest.
The builder reads no file format, so it does not depend on the dump's layout.

**Wikitext draws.** `parse_draws(wikitext)` reads the bracket templates
(`{{nTeamBracket...}}`, tennis or generic) of a draw article and returns `DrawMatch`
results: bracket, round number and name, match number, winner and loser (display
name, link target, raw seed text), `completed`, `retired` or `walkover`, and the
sets from the winner's side with the set loser's tiebreak points. Round `r`
slots `2m-1` and `2m` meet in match `m`; the bold entrant wins; `w/o` marks a
walkover; `r` or `ret` after a set marks a retirement; `Bye` is a bye and gives
no result. A winner whose next-round slot in the same bracket holds someone else
or an explicit bye, a walkover that also carries a retirement marker,
an unmarked or doubly marked winner, a non-empty cell with no readable name, an
unreadable score (including a gap between played sets or a set number outside
1-5), a retirement marked on the winner, or a completed match the winner did
not win on sets is quarantined with a reason, never guessed. Brackets inside
wrapper templates are found; text inside formatting wrappers such as
`{{nowrap|...}}` is kept and other templates (flags), with any links inside
them, are dropped, except the linked athlete of `{{flag...athlete|[[Name]]|...}}`;
file links never count as a name.
Checked against the pinned `enwiki-20261201` draws, the parser also reads tiebreak
points written for both players (quarantining points that cannot end a tiebreak
to 7 or 10 as `tiebreak_points_inconsistent`), markers wrapped in `<small>` or
`{{small|...}}`, `1/r` and `6<sup>4r</sup>` retirements, and a `3rd-...`
third-place match, placed beside the final. A disqualification is quarantined
as `disqualification`, since the policy defines no result for it. Brackets
under a qualifying heading are skipped (`qualifying_brackets`), and a result
shown again in a later bracket, such as the "Finals" bracket, is kept once
(`repeats`); repeats that disagree are all quarantined. On the 1,719 singles
draws for 2000-2026 this gives 71,119 results and 133 quarantined pairs. The
tests use invented wikitext only, so no article text is published.

**Canonical records.** `draw_adapter.adapt_draw` turns one parsed draw into an
`Event` and its `Match` records under the two rules the project owner set on
2026-12-14. A player is the article an entrant's link reaches in the pinned
dump after redirects, with the id `enwiki:<page_id>`; an unlinked entrant, a
link the dump lacks, or one that does not end at a tennis biography
quarantines the match. Event metadata comes from the season article's
schedule row (`season_calendar.schedule_entries`): the listed week starts the
event, which ends 13 days later for draws of 96 or more places and 6 days
later otherwise; the row gives surface and level. Grand Slams are best of five,
other events best of three, and a match whose winner took three sets is best of
five. Results are undated (`event_start_date` set) and available at 00:00
UTC the day after their event ends. The event record itself (week, surface,
level, draw size and so rounds, best-of) is available at 00:00 UTC the day
before the event starts: the owner decided on 2026-12-15 (policy
2026-12-15.1, #77) that a schedule is known before play, which the dump
cannot prove. The harness needs the event record before the event's start to
predict it or to build a training row from it. A schedule row with no draw size
leaves the size to be counted from the completed draw; that event record is
available only the day after the event ends, with its results, so it is never
a target or a training row (#99). Tiebreak points are not carried, since the
draws give only the loser's. Rounds are mapped from each bracket template to
the draw (`ceil(log2(places))` rounds; a Finals bracket ends at the last
round), every round label must agree, a result repeated under another link is
kept once, and a draw whose rounds still do not fit is quarantined whole.
`python -m tennis_api.ingestion.enwiki_dataset --raw-root R --manifest M`
verifies a raw manifest, adapts every draw it lists and prints the
`EvaluationDataset` digest and the quarantine by reason; the same manifest
always gives the same digest. On manifest `raw-a1d99df2c77e3745` (3,734 pages,
fetched 2026-12-14, including the 1,824 player articles and redirects the
draws link) it gives 1,717 events and 71,004 matches between 1,667 players
with 218 results quarantined (dataset digest `1cea470aba062ae0b80937e7527abb90721ff0c3c6173c2871ed63e2acb282ea`), and
`evaluation.data.prepare` quarantines none of them. 343 of those events, all
before 2023, take their draw size from the results.

**Legacy 2023/2024 outputs.** The `2023/` and `2024/` folders hold what the
original seed-and-annealing tool read and produced for eight Grand Slams:
draws, player lists, filled brackets, points and the picks in `preds.txt`.
They are regression fixtures, not training truth. Their seasons are the
validation partition, and the picks in them are old model output, not results.
`evaluation.legacy_outputs.snapshot` records every non-code file there with its
SHA-256 and size. The test suite pins the tree to
`tests/fixtures/legacy_outputs.json`, so any edit, deletion or new file fails.
`EvaluationDataset` refuses any `legacy` source id, so these files cannot be
relabelled as canonical records. No `tennis_api` module reads the folders; only
the local app's legacy catalog (`TENNIS_DATA_ROOT`) serves them for display.

## Chronological Evaluation

`tennis_api.evaluation` evaluates `MatchProbabilityProvider` candidates
independently of pool outcomes. It is pure Python and runs on every supported
interpreter. It replaces the retired synthetic accuracy framework
(`scripts/accuracy_validation_framework.py`).

**Data and the gate.** An `EvaluationDataset` holds canonical events, matches,
rankings and statistics plus a declared origin. Every record's provenance must
name the dataset's source, and only a `synthetic*` source may declare the
synthetic origin. `require_data_permission` refuses any other dataset unless it
names the policy's selected source at its recorded revision and
`evaluate_gates` allows both `automated_ingestion` and `paid_prize_pool_use`.
Since policy 2026-12-14.1 the enwiki dataset at `enwiki-20261201` passes;
any other real dataset is refused (`DataGateBlocked`).

**Private real-data run.** `python -m tennis_api.evaluation.enwiki_run
--raw-root R --manifest M --out O` builds the enwiki dataset, checks the gate
and runs one development report on the validation folds: the three
baselines, overall Elo with newcomer offsets of -50, -100, -200 and -300
(`elo_newcomer_*`, next to the default 0), and the logistic, boosted-tree and blend
candidates, each also calibrated (`*_calibrated`). Publication is withheld, so
every metric goes only to JSON files in `O`, which must lie outside the
repository or under its ignored `cache/` folder (`PrivateOutputRefused`).
`O` must not exist yet or be empty, and its parent must be private too
(`cache/reports`, not `cache` itself), since the run is staged beside it. The files are the dataset's counts and
quarantine (`dataset_summary.json`, so the ingestion exporter's canonical
`dataset.json` is never replaced), the full report, tuned Elo
values with the best-of-5 decision and the newcomer-offset comparison, feature
missingness, the baseline and calibration comparisons with a
`release_decision` per candidate, the thresholds with the values observed
against them, and validation cohort sizes against the monitoring window.
Standard output lists only digests, counts and file names. `--ledger` appends
the run to a private development ledger, which may not lie in `O` or contain
it; both checks run before anything is written. The dataset is built whole, since
the harness partitions it and a holdout registration binds the whole
dataset's digest. The runner never fits, predicts or scores a holdout or
shadow result, and summarises results by status for the development seasons
only. A run writes every file, then `run.json` with their SHA-256, into a
fresh folder beside `O` and renames it to `O` at the end, so `run.json` always
describes the files next to it, and an interrupted run removes its staging
folder. Only a run killed outright can leave a hidden `.O.*.run` folder
beside `O`, private like `O`, to delete by hand. The runner registers no thresholds and
promotes nothing; those stay with the project owner. Its tests use invented
data only.

**Private holdout run.** `python -m tennis_api.evaluation.holdout_run STAGE
--registration F --raw-root R --manifest M --ledger L` runs the frozen 2025
holdout once on the same enwiki dataset. `F` is the owner's registration file,
JSON kept privately like the ledger:

```json
{
 "schema_version": 1,
 "registration_id": "enwiki-holdout-2025",
 "dataset_digest": "<dataset_digest from the development run's run.json>",
 "candidates": {"elo": "<config digest>", "logistic_calibrated": "<config digest>"},
 "thresholds": {"min_coverage": 0.95, "min_fold_matches": 200, "min_cohort_matches": 30,
                "max_ece": 0.05, "max_calibration_in_the_large": 0.03,
                "max_log_loss_regression": 0.0, "max_brier_regression": 0.0,
                "baseline": "elo"},
 "evaluation_config": {}
}
```

The values shown are placeholders, not decisions. Every `EvaluationThresholds`
field must be given, so no default is registered by omission, and unknown keys
are refused. `candidates` names the development runner's providers (default
settings) and pins each to the `config_digest` the development run recorded
(`development.json`, `lineage.candidate_configs`). The threshold `baseline`
must be one of them. `evaluation_config` may change `EvaluationConfig` fields;
omitted, the defaults are used. The owner then follows three steps:

1. `plan` builds the dataset and refuses unless its digest and every
   candidate's `config_digest` in the code equal the file's. It prints what
   would be registered and claimed (the holdout key, policy version,
   configuration and thresholds digests, candidates, the ledger's tip and
   whether the registration is already in it) and writes nothing, not even
   the ledger's lock file.
2. `register` records the `Registration` in `L`, dated now and bound to the
   dataset digest, holdout key, policy version, configuration digest and each
   candidate's configuration digest. A `registration_id` already in the
   ledger is refused: registrations are immutable.
3. `run --out O` reads that registration back from `L` and refuses unless it
   still matches the file, the dataset and the code exactly, then runs
   `evaluate_holdout` once with no override reason. Its standard output gives
   `ledger_tip_after_claim`; record it outside the ledger (on #95 if the
   owner agrees a hash counts as no publication, otherwise privately) and
   pass it later as `--anchor`.
4. If that printout is lost, `receipt` (only `--registration` and
   `--ledger` needed) lists the claims and holdout runs recorded for the
   registration's holdout. Each claim's entry hash is its
   `ledger_tip_after_claim`, and each run's `report_digest` identifies its
   report. It reads no outcome and writes nothing.

No stage accepts an override: once any claim for the holdout exists, `plan`,
`register` and `run` all refuse, so the command never writes a second,
contaminated claim. `O` follows the development runner's rules (outside the
repository or under `cache/`, a private parent, new or empty, apart from the
ledger and its lock, below a folder rather than a file), and the
registration file and ledger must also lie outside the repository or under
`cache/`. The ledger path is resolved once, so a symlinked name shares the
real ledger's lock (a hard link would not). Every path check runs before the
dataset is built, every check against the registration runs before the claim,
and the staging folder is made before the claim too. After the claim the
evaluated report (`holdout.json`, without match-level predictions) and its
predictions (`predictions.json`, the private checkpoint the comparison can be
recomputed from, with the pinned dataset rebuilt from `R` and `M` for each
match's event) are written first, before the ledger records the run, then
`metrics.json` (coverage, log loss, Brier score, ECE,
calibration-in-the-large and the reliability curve per provider, with 95%
bootstrap intervals over whole events), `comparison.json` (each provider
against each registered baseline on the matches both predicted, with the mean
per-match log-loss and Brier difference, its event-clustered standard error
and 95% interval), `thresholds.json` and `run.json`. Standard output carries
only digests, counts, names and the ledger tip. A run that fails after its
claim keeps its staging folder and names it, with the tip, in the error,
since the holdout cannot be run again. A failure or a kill between the claim
and the checkpoint loses the evaluation, which exists only in memory until
then. A caught failure inside `evaluate_holdout` after its claim keeps the
folder with `claim.json`, the claim's receipt, beside whatever was saved
(`claim_confirmed: false` if the ledger write itself failed part-way, so the
claim must be checked with `receipt`). Space for each checkpoint file, and
beside the ledger for each of the run's two ledger entries, is reserved before the
claim, so a full disk refuses the run without consuming the holdout. Each
reserve is released just before its space is used, so keep other programs
from filling the disk during the run: if one does at that moment, or the
disk itself fails, whatever could not be written is lost. The two checkpoint
files are written independently, and a ledger line cut short by a full disk
is removed again. If that removal fails too, the append's error carries a note
with the ledger's length in bytes before the append, and a partial last line
may remain, which makes every later read fail with `LedgerCorrupted`. To
recover, stop everything that writes to the ledger and run `receipt` first. If
it can read the ledger, change nothing: a file longer than the noted length is
then not damaged, and cutting it could erase a valid claim. An entry missing
only its final newline is such a case; the next append adds it. Cut it back to that
length only if the ledger is reported corrupted and everything past that length
is a single unfinished entry. Keep a private copy first, then run `receipt`
again with the latest tip saved outside the ledger as `--anchor`. In any other
case leave the ledger as it is and do not run the holdout. Every file and folder is synced to disk
before the run reports success, and `register` and `run` refuse, before
recording anything, a ledger or output below a folder they cannot open to
sync. A process killed outright may leave a
`.reserve` file beside the ledger or in the staging folder; it holds only
random bytes and can be deleted. A registration naming a boosted candidate is
refused by every stage but `receipt` when the `ml` extra is not installed. Its tests use invented data only.

**Releasing the confirmed model.** `python -m web_interface.release STAGE
--pool-root P` turns one recorded holdout run into a promoted model in the
local app's pool directory. The owner's steps are in
[local operation](pool/operations.md#release-the-model). The checks live in
`tennis_api.evaluation.release`:

- *Evidence.* The ledger must hold exactly one claim for the holdout, clean and
  made under the registration, and one run whose `report_digest` is that of
  `holdout.json`. `predictions.json` must score to that report's own numbers.
  The registration file, dataset and code are checked as `holdout_run` checks
  them. The development run's `comparison.json` gives each ML candidate's
  release decision and must come from the same dataset and from the same
  configurations of the candidate and its stronger baseline.
- *Eligibility.* The holdout confirms a choice made on development data; it
  never makes one. Every model must have passed its registered thresholds. An
  ML candidate must also have been released on development, and have a lower
  holdout log loss than that decision's stronger baseline on the matches both
  predicted (a tie is refused). `elo` or `surface_elo` may be released when it
  is the stronger baseline of a development decision. A model or baseline
  missing from the registration can never be released. The ranking baseline
  cannot be stored.
- *Refit.* The registered factory is fitted on the holdout fold's own training
  window, and the fold is replayed, as is an ML candidate's stronger baseline.
  Unless every number in the report and every match's prediction equals the
  recorded one, the release is refused without saying what differs. This checks
  the recorded run and claims nothing. It is not another evaluation. The model
  is then given every later result known now (2025 and the 2026 shadow season)
  through `observe`, the harness's own delivery. Ratings and form move on, but
  no parameter is fitted on them.
- *File.* A released model (`released_model/1`) is one JSON file with the
  `save_artifact` document (or the Elo parameters), the feature and Elo
  settings, and every result the model has seen, from which the app rebuilds
  the ratings and features. It holds real match records, so it stays in the
  pool directory, which must be outside the repository or under `cache/`. At
  most its SHA-256 may be made public (owner decision on #96). The stored
  bytes must predict exactly what the fitted model predicts before anything is
  written.
- *Registry.* The candidate's training cutoff is the instant before the first
  holdout event, and its evidence is the holdout run: digests, window, match
  count, log loss, Brier score and the stronger baseline's log loss on the
  shared matches. `monitoring.json` is written last, so an interrupted release
  leaves at most an unpromoted file. Running it again finishes the release. The
  evidence is checked again just before, and the ledger stays locked until the
  registry is written.

Standard output carries digests, counts and names, never a metric. Its tests
use invented data only.

**Splits and folds.** `SeasonSplits.from_policy` accepts only the frozen
partitions: 2000-2022 train, 2023-2024 validation, 2025 holdout, 2026 shadow,
keyed by event start season. It also requires the prior-event cutoff rule and
`holdout_used_for_selection: false`; any other value is refused until a
revision is predeclared. Development folds expand from 2000 and evaluate each
validation season by default (earlier training seasons on request). They can
never evaluate the holdout or shadow season. The shadow season is never
evaluated retrospectively.

**Leakage rules.** An event is predicted at its UTC start date. A result is
known only once its whole event has ended and its provenance is available
strictly before that instant, so overlapping events and late publications stay
out. Rankings are the latest ranking date among snapshots available before the
cutoff, and statistics only accompany included history. Each fold fits its
candidates on a `TrainingWindow`: training-season records known before the
fold's first evaluation cutoff, whose event records were also available by
then. Imputation values, coefficients and any other preprocessing come from
that window only. A training-season event that runs past the cutoff, or whose
event record was corrected after it, is not fitted. A fitted provider that defines
`observe(matches, cutoff)` receives later results, in order, before each later
event. One that also defines `observe_statistics(statistics, cutoff)` then
receives the statistics of results it was fitted on or given, each record once,
at the first evaluated event start at which the result is known under the
prior-event rule (its event ended and its record was published) and the
statistics record itself was published strictly before. Contexts carry the `max_history_matches` most recently played known
results of the two players (by match time, not publication order). Player1 is the smaller canonical ID, so orientation never
reveals the winner.

**Information.** A dataset may carry an `InformationCollection` of cited
observations (`information=`). It is part of the dataset digest, so a holdout
registration binds it, and the report lineage records its revision and digest.
A synthetic dataset may cite only `synthetic*` sources (observation, adjustment
method and archive); `require_data_permission` refuses any non-synthetic dataset
that carries information (`information_sources_not_gated`) until those sources
have a gate of their own. Candidates never read the collection itself. The
harness cuts one snapshot per event with `InformationCollection.as_of` in
`historical_reconstruction` mode at the event's UTC start, scoped to that
event's players. An observation therefore counts only if it was available
strictly before the start and an archived snapshot record, itself available
strictly before the start, evidences it. Present-day imports, records that only
claim early availability, and records ingested early but never archived are all
left out, so a backtest cannot see today's news. Fitting, tuning and calibration
read `TrainingWindow.information` (one snapshot per training event, through
`information_for(match)`). A window refuses any snapshot that is not in this
mode, not cut at its event's start, cut after the window cutoff, or for an event
outside the window, so the narrower windows built for tuning (`window_before`)
cannot carry later information either. Information about evaluation events
reaches a fitted provider only through `observe_information(snapshot)`, just
before that event's matches are predicted. Each snapshot keeps conflicting,
stale, pending and missing evidence visible through `state(player, kind)`; the
harness applies nothing itself. `synthetic_observation` in
`tennis_api.evaluation.synthetic` builds invented observations for tests.

Ambiguous records are quarantined with a reason and counted in the report:
duplicate event or match IDs (every copy), non-ATP events, seasons outside the
plan, unknown events, matches dated outside their event, and undated matches
whose `event_start_date` differs from their event's. An undated match is not
quarantined: `prepare()` attaches its event's start date, as the historical
source policy declares for draw-only sources (event start date, then round, no
invented timestamp). Elo rates the results of each event start date and round
as one simultaneous group, in round order, and the as-of features count an
undated result's windows and rest days from its event's start date; the
prior-event feature cutoff is unchanged. Identical copies of a ranking or statistics record collapse to one;
differing copies with the same key (player-match statistics, or rankings with
the same player, date and availability) are all quarantined, so record order
never changes the inputs. A later-available ranking correction stays valid. Walkovers, withdrawals and unplayed matches are excluded rather than
scored, and retirements are excluded unless `include_retirements` is set.

**Provider contract.** Every response must be a `MatchProbability` bound to its
context (`require_context`). With `check_symmetry` (the default), the swapped
context must return the complement with the same model and calibration
versions, coverage, warnings and availability flag; otherwise
`ProviderContractError` stops the run. A provider declines one prediction by
raising `PredictionUnavailable(reason)`, which is counted as a coverage gap.
`RankingBaselineFactory` fits a single-slope logistic model on the log-rank gap
and reports missing rankings in coverage (`rankings`, orientation-independent);
it is uncalibrated. Provider names must be unique and non-blank. `ProviderSlots`
reserves the `elo` and `surface_elo` slots: resolving an unfilled slot fails
rather than substituting another model. `baseline_slots()` fills both with the
Elo baselines described under "Elo Baselines".

**Metrics.** Each fold and provider reports log loss, Brier score, accuracy
(half credit at 0.5), expected calibration error, calibration-in-the-large and
a reliability curve. Intervals are 95% bootstrap intervals that resample whole
events. The same summary is computed per surface, format, level, round, and the
favourite's and underdog's as-of ranking tier. Cohorts smaller than
`min_cohort_matches` are listed in `low_sample_cohorts`.

**Thresholds and the holdout.** `EvaluationThresholds` sets minimum coverage,
fold size and cohort size, the maximum ECE and calibration-in-the-large, and
the allowed log-loss and Brier regression against the named baseline.
`check_thresholds` applies them to each provider and fold. Non-regression is
measured on the matches both the candidate and the baseline predicted; fewer
shared matches than `min_fold_matches` report `non_regression_not_established`.
A candidate with no result in a fold (for example a season of walkovers only)
fails with `no_eligible_matches`. A holdout run needs
a `Registration` already in the `EvaluationLedger`, dated no later than the
run. The registration must name this dataset digest, holdout key
(`holdout_key`: source and holdout seasons), policy version, candidate set,
configuration digest, candidate configuration digests and thresholds. A
registration without candidate configuration digests (one made before they
existed) keeps its original digest and can still run, but its lineage and
ledger record say `candidate_configs_bound: false`. The ledger is an append-only,
hash-chained JSON Lines file, kept outside the repository. An edited entry, or a
removed entry that later entries follow, fails verification. Removing trailing
entries leaves a valid prefix, so truncation is detected only against an anchor
kept outside the ledger. Each holdout report carries `ledger_tip_after_claim`
(a failed holdout run adds it to the exception's notes); publish it with the
result, for example on the issue, and open the ledger later with
`EvaluationLedger(path, anchor=tip)`. A ledger that no longer contains the
anchor fails. Without an anchor, a deliberately truncated ledger can hide a
claim; the harness cannot prevent tampering with local files. Every read-check-append runs
under an exclusive `flock` on a sibling `.lock` file, so concurrent writers keep
one chain and at most one clean claim. `evaluate_holdout` writes a claim before
reading any holdout outcome. Claims are counted per holdout key, not per dataset
digest, so editing other records cannot create a fresh holdout. The first claim
is clean. A later claim is refused unless `override_reason` is given; that
rerun is recorded and the report is marked `holdout_contaminated`. No new
thresholds can be registered once that holdout was claimed.

**Lineage.** Every report records the dataset digest, origin and source
version, the caller's code version, the configuration and its digest, the seed,
the splits and policy version, the candidates and their model versions, the
applied thresholds, each candidate's `config_digest` (`candidate_configs`, for
factories that declare one), and the registration digest. The report digest is deterministic for equal inputs.
Development runs are appended to the ledger when one is given. The CI smoke
step `python -m tennis_api.evaluation` runs the ranking, overall-Elo and
surface-Elo baselines twice over the seeded synthetic generator
(`tennis_api.evaluation.synthetic`) and fails if the two reports differ.

### Elo Baselines

`tennis_api.evaluation.elo` provides two `ProviderFactory` candidates:
`EloFactory()` (slot `elo`) and `EloFactory(surface_aware=True)` (slot
`surface_elo`). `evaluate_baselines` (in `tennis_api.evaluation.reports`) runs
them with the ranking baseline through `evaluate_development`, so every harness
rule above applies and the report has one entry per baseline and fold.

**Updates.** Ratings are keyed by canonical `PlayerId`. Completed and retired
matches update them; walkovers, withdrawals and unplayed matches do not. The
update uses the 400-point logistic expectation and
`K_eff = K * (1 + boost * offset / (n + offset))`, where `n` is the player's
earlier rated matches (boost 1 and offset 5 by default). Each match updates the
surface it was played on (`Match.surface`), never an assumed one. An overall
rating decays towards the prior with a tuned half-life, or not at all.

**Same-time results.** Matches are grouped by UTC date. If any match on a date
carries only a date, the whole date is one group; otherwise matches group by
identical timestamp. Every update in a group is computed from the ratings
before the group and the deltas are summed in match-ID order. No result in a
group can move a rating used for another match in it, and record order never
changes a rating. A source that dates every match at its event start therefore
rates a whole event from pre-event ratings. Accepted results are retained: a
result dated on or before the latest applied day rewinds the ratings to a
checkpoint and replays, so delivery order and batching never matter either. A
repeated copy counts once and a differing copy under a known match ID is
refused.

**Surface shrinkage.** A surface rating starts at the player's overall rating
the first time they play on that surface. It is updated from surface-only
expectations and decays towards the current overall rating. The effective
rating is `R + n_s / (n_s + m) * (S - R)`, with `n_s` earlier matches on the
surface and a tuned shrinkage `m`; `m = inf` reduces to the overall model. An
unknown surface uses the overall rating and reports `surface_history` missing.

**Prediction and format.** `P(player1) = sigmoid(slope * ln(10) * gap / 400)`,
with no intercept, so swapped contexts complement exactly. The slope is fitted
on training rows. A separate best-of-5 slope is kept only when both formats
have at least `min_format_rows` tuning rows and season-blocked
cross-validation over the tuning seasons shows a held-out log-loss gain at
least `format_min_z` standard errors above zero (one by default). Otherwise it
is dropped and the model version records why: `dropped_insufficient_rows`,
`dropped_unvalidated` (one tuning season) or `dropped_not_validated`. The format
is the event's `best_of`, which is what a prediction context carries.
Probabilities are uncalibrated beyond these slopes and carry the warning
`uncalibrated_elo_baseline`.

**Tuning.** `fit` reads only its `TrainingWindow`. It replays the window for
each `K` and half-life in `EloConfig`'s grids and scores the last
`tuning_seasons` (3) training seasons. Each tuning match is scored with the
ratings known at its event's start under the harness's own release rule: only
results whose event had ended and whose record was published before then. The
lowest tuning log loss wins (shrinkage is chosen the same way), ties going to
the earlier grid entry. With fewer than `min_tuning_rows` tuning rows the fit
uses the documented defaults (K 32, no decay, shrinkage 16, slope 1) and warns
`untuned_defaults`. The chosen values appear in the model version, for example
`elo_baseline/1:validation-2023:k=32:half_life=none:shrinkage=inf:...:tuned`.
Each factory's `config_digest` covers every `EloConfig` setting (grids, priors,
thresholds); the harness records it under `candidate_configs` in the lineage.

**Priors for new and sparse players.** A player without a rated match is rated
at the prior, 1500, the conventional Elo starting rating. Because K depends on
each player's match count, updates are not zero-sum and the pool mean can
drift from 1500; the prior is a fixed starting point, not a measured mean.
Predictions depend only on rating gaps, and decay pulls towards the same
prior, so moving `prior_rating` shifts every rating by one constant and
changes no prediction: a uniform prior cannot be fitted. What can be fitted is
`newcomer_offset` (0 by default; it and `newcomer_after_days` are left out
of the configuration digest while both keep their defaults): a player first rated `newcomer_after_days` (365) or more after the
first rated result in the state starts at the prior plus the offset, placing
later debutants relative to the established pool. The offset follows the
replay, so a late earlier result moves the first rated day and replays. Such a player is reported as
missing `elo_history` with the warning `new_player_prior`. A player with fewer
than `sparse_matches` (10) rated matches gets `sparse_player_prior`; the
boosted K moves them away from the prior quickly. Both flags depend only on
the pair, not on orientation.

**Leakage guards.** `observe(matches, cutoff)` refuses a result not published,
or not played, strictly before `cutoff`, and refuses to move the clock back.
`predict` refuses (`PredictionUnavailable("context_precedes_rating_state")`) a
context whose cutoff precedes the latest information in the ratings, and never
reads the context's own history. Tests on synthetic data cover these cases:
flipping a target event's results and every later result leaves the earlier
predictions and the tuned parameters unchanged, holdout and shadow results
never change a development fold, and shuffled records give identical reports.
Real-data runs go through the private runner (see "Private real-data run");
their results stay out of the repository.

### As-of Features

`tennis_api.evaluation.features` builds the player and match features that
model candidates fit on. `fit_features(window, config)` works on one fold's
`TrainingWindow` only. It tunes Elo with `EloFactory(surface_aware=True)` and
replays the window, recording one training row per completed match as of its
event's start. It then fits a `FeaturePreprocessor` on those rows and the
window's statistics. The returned `AsOfFeatures` takes later records through
the harness's `observe` and `observe_statistics` hooks and turns a
`PredictionContext` into `MatchFeatures`. The legacy
`tennis_api/ml/feature_engineering.py` pipeline is not used by evaluation.

**Release rule.** A training row sees a result only if its event had ended and
its record was published strictly before the row's event started
(`result_release`, the rule of `PreparedMatch.release`). A statistics record
also needs its own publication strictly before. `observe` and
`observe_statistics` refuse records not published (and, for results, not
played) strictly before their cutoff. The feature store refuses to compute
anything at a time that is not strictly after every record it holds, so a
target result or later result cannot reach a feature, Elo included, and a
context whose target result is already in the store is refused
(`target_result_already_known`). A training event whose record was published
after it started yields no training rows, because its surface, format and
level were not yet known; its results still count as history.

**Player features.** Keyed by canonical `PlayerId`, each is `None` when not
observed:

| Feature | Definition |
| --- | --- |
| `elo` | Overall Elo at the cutoff with the fold's tuned K and half-life; missing without a rated match |
| `surface_elo_delta` | Shrunk surface rating minus overall on the event surface; missing for an unknown surface or no match on it |
| `log_rank` | `ln` of the as-of ranking from the context (training rows use `TrainingWindow.ranking_as_of`) |
| `serve_points_won`, `return_points_won` | Share of points won over the last 20 matches within a year that measured that share (counted separately for serve and return), shrunk towards the fold's pooled share of played training matches with 300 pseudo-points |
| `form` | Mean of result minus pre-match Elo expectation over the last 10 played matches within a year, shrunk towards 0 (prior 3) |
| `surface_form` | The same on the event surface, last 20 within two years (prior 5) |
| `log_rest_days` | `ln(1 + days)` since the last played match, capped at 90 days |
| `recent_matches` | Played matches in the last 14 days |

Walkovers and withdrawals are not play and never count. Only statistics
records with both a numerator and its denominator measured count towards a
share, and serve wins must fit within the service points; an unmeasured
(`None`) count is never read as zero. Each share records its own lineage. `age` is declared
but always reported missing, because the canonical contracts carry no birth
date. Pre-match expectations come from `EloState.pre_match_expectation`, which
a replay recomputes after a late delivery.

**Match vector.** `FeaturePreprocessor.transform` gives, per player feature,
the scaled difference `(v1 - v2) / scale` and the missingness difference
`m1 - m2`, plus the Elo difference times a best-of-5 indicator. A missing value
is imputed with the training mean of observed values and flagged; the scale is
the root mean square of the training differences. Swapping the players negates
every entry exactly. `FeaturePreprocessor.context` gives the symmetric event
block: one-hot surface (never an ordinal code), best-of-5, one-hot level from
the training vocabulary (with an `unseen_level` column) and rounds before the
final. A
model must use that block symmetrically, for example only in interactions
with the antisymmetric vector. Coverage groups (`elo_history`,
`surface_history`, `rankings`, `serve_return`, `form`, `surface_form`,
`rest_workload`, `age`) are missing when either player lacks them, so they do
not depend on orientation. Every player feature records its lineage: the
record kind, the number of records read and their latest publication time.

**Order independence.** The store keeps every accepted record and reads them
in (play time, match ID) order. Elo comes from `EloState`, which always equals
a chronological replay. Delivery order, batching and the order of matches in a
round change nothing, and a differing copy of a known record is refused.

**Reference probe.** `FeatureProbeFactory` (slot `feature_probe`) fits a ridge
logistic regression without intercept on the vector and runs it through the
harness. It exists to exercise the features end to end; it is neither tuned
nor selected, and it warns `uncalibrated_feature_probe`. Its `config_digest`
covers every `FeatureConfig` setting, including the Elo grids. The tuned
logistic candidate under "Match Candidates" grows out of it and uses the same
solver.

Tests on synthetic data with statistics (`synthetic_dataset(statistics=True)`)
cover these rules. Flipping a target event's results and every later result,
and removing their statistics, leaves earlier features, the fold's
preprocessing and its weights unchanged. Statistics arrive only after
publication. Swapped contexts negate the vector exactly and complement the
probe. Shuffled records give identical reports. New and sparse players are
flagged and shrunk, never filled with invented values. Real-data feature
reports come from the private runner and stay out of the repository.

### Match Candidates

`tennis_api.evaluation.candidates` (pure Python) and
`tennis_api.evaluation.boosted` (NumPy and XGBoost, the `ml` extra) train
match-probability candidates on the as-of features. Each is a
`ProviderFactory`, so the harness fits it per fold on the `TrainingWindow`
and every rule above applies. `evaluate_candidates` (in
`tennis_api.evaluation.reports`) runs the candidates in the same
`evaluate_development` call as the ranking, overall-Elo and surface-Elo
baselines, so all of them face identical folds and targets.
`baseline_comparison(report, candidates)` then gives, per fold, each
candidate's and each baseline's log loss and Brier score on the matches both
predicted, and the differences (negative favours the candidate). Pool results
never enter it.

| Slot | Factory | Model |
| --- | --- | --- |
| `logistic` | `LogisticCandidateFactory` | Ridge logistic regression without intercept on the antisymmetric vector, with a tuned ridge strength |
| `boosted_tree` | `BoostedTreeFactory` | XGBoost on the vector and the symmetric context block, with a tuned depth and number of rounds |
| `blend` | `BlendFactory(learners)` | Logit blend of two learners, kept only when the gate below supports it |

**Tuning inside the window.** `fit_features` gives the fold's training rows.
For each of the last `TuningConfig.seasons` (3) training seasons, Elo is
retuned on the records the harness would have known before that season's
first event (`window_before`), and the rows are rebuilt with those ratings
(`fit_features(..., elo_parameters=...)`). The split trains only on
earlier-season rows whose results were released by that cutoff (a late final
published after it is not yet known); the scored season is scored in full.
The preprocessor is refitted on those rows and on statistics of played matches
published before that cutoff, and every grid setting is fitted on those rows and scores that
season's rows. No outcome of the scored season, and no statistic published
after it started, reaches its Elo settings, preprocessing or fit. The lowest pooled log loss wins, ties going to the earlier grid
entry. The model is then refitted on all training rows with the fold's own
preprocessor. With fewer than `min_rows` (100) tuning rows, the documented
default is used (ridge 1.0; depth 2 with 50 rounds) and predictions warn
`untuned_defaults`. The evaluation season, holdout and shadow are never read.
The chosen setting appears in the model version, for example
`logistic_candidate/1:validation-2023:as_of_features/1:rows=522:ridge=0.3:tuned:elo[...]`
(ridge labels are exact, so distinct values never share one).
Each factory's `config_digest` covers its features, tuning grid and model
settings.

**Transform identity and orientation.** Training rows and predictions go
through the same `encode`: `FeaturePreprocessor.transform` and `.context` with
the fold's fitted preprocessor. A provider refuses a preprocessor other than
its feature state's. Every margin is antisymmetric in the vector. The logistic
has no intercept. The tree is trained on each row in both orientations (vector
negated, context unchanged, outcome flipped) and predicts
`m(x, c) = (f(x, c) - f(-x, c)) / 2` from its raw margins `f`. A blend is a
convex combination of margins. A swapped context therefore gets the exact
complement. XGBoost trains single-threaded without subsampling, so a fit is
deterministic for a given XGBoost build.

**Blend gate.** `forward_gate` reads both learners' out-of-fold margins on
the tuning rows for every grid setting. It validates forward only: every
tuning season after the first is scored with each learner's grid setting, the
blend weight (grid 0 to 1 in steps of 0.1) and the better single learner, all
chosen on the earlier tuning seasons' results released before it started (the
rows its split trained on, as for calibration). `forward_choices` makes these
per-season choices, and the blend's calibration reuses them. Ties go to the
earlier grid entry. An earlier season's margins come from models fitted before it, so no
outcome of the scored season, of a later one, or released after it started
reaches any choice it is scored with. A scored season with no such earlier
row drops the blend (`blend_dropped_insufficient_rows`).
The blend is kept only with two or more tuning seasons, at least `min_rows`
(200) scored rows, and a mean per-row log-loss gain more than `min_z` (1)
standard errors above zero. The final weight is then chosen on all tuning
rows with the settings the learners use. Each scored season's mean gain is
reported (`season_gains`). Otherwise the fitted blend declines every
prediction with `blend_dropped_insufficient_rows`, `blend_dropped_unvalidated`,
`blend_dropped_not_validated` or `blend_dropped_untuned_component`. It never
substitutes one of its learners. A kept blend with `calibration` set is then
calibrated as described under "Calibration and Artifacts".

**Explicit failures.** A candidate without training rows declines every
prediction (`untrained_candidate`) instead of answering 0.5.
`BoostedTreeFactory.fit` raises `CandidateUnavailable` when NumPy or XGBoost
is missing. Nothing falls back to a ranking or Elo default.
`save_artifact(provider, path, code_version=...)` writes a checksummed JSON
file with the model, the fitted preprocessor, the feature configuration
digest, the exact Elo settings (floats as hex, so infinite shrinkage survives
and nothing is rounded), the training cutoff, the training match IDs, the
calibration and the lineage described under "Calibration and Artifacts"; it
refuses an untrained or declining candidate (`ArtifactUntrained`).
`load_artifact(path, features)` raises `ArtifactMissing` for an absent file,
`ArtifactCorrupt` for an unreadable, malformed or tampered one (checksum,
unknown schema, widths, non-finite values, unknown model kind, unreadable
booster),
`ArtifactUntrained` when it records no trained model or training rows, and
`ArtifactMismatch` when its preprocessor, feature configuration or Elo
parameters differ from the supplied feature state, or when that state's clock
precedes the artifact's recorded training cutoff, and for the lineage checks
below. A restored model never predicts the matches it was fitted on because
every candidate, fitted or restored, declines a context whose target is one of
its training matches (`target_in_training_data`). Overflowing numbers are `ArtifactCorrupt`. A boosted artifact needs
the `ml` extra to load (`CandidateUnavailable`).

**Legacy predictors.** `tennis_api/ml/prediction_models.py` no longer defines
stand-in models that returned random probabilities. `OutcomePredictor.predict`
raises `ModelNotTrained` instead of a fallback answer, `save_model` refuses an
untrained model, and `load_model` raises `FileNotFoundError` or
`ModelArtifactError` for missing, corrupt, unfitted or untrained artifacts.
`PredictionEnsemble` still answers from rankings when its outcome or upset
model is untrained, but lists those under `explanation["fallbacks"]` with
`trained_ml: false` and leaves them out of `models_used`. Its loader fails
when a trained outcome model's file is missing, and loading a state saved
without a trained outcome model clears any model already loaded. The outcome
model loads before anything is replaced, so a failed load leaves the ensemble
unchanged. The legacy
pipeline is not
used by evaluation.

**Typing.** `candidates` is under the strict mypy run. `boosted` is excluded
from it and checked in its own CI step with the `ml` extra and a 3.13 parser
target, like the other NumPy-backed modules. The evaluation package does not
import `boosted`, so it stays importable without the extra.

Tests on synthetic data with statistics cover: candidates and baselines on
identical folds; the comparison on shared matches; the exact complement under
swapping; flipping evaluation-season and later results, and removing their
statistics, leaving each fold's fit unchanged; tuning only on training
seasons; each split's Elo and preprocessing ignoring its own season, later
results and statistics published after it started; shuffled records giving identical reports; prediction-time features
of a training-season event reproducing its training row, encoding and margin
exactly; the gate keeping a blend of independent errors, dropping duplicated or
dominated learners, and scoring each season without its own or later
outcomes; and every artifact error. On this data the
gate drops the blend. Real-data candidate reports and the blend decision on
real data come from the private runner and stay out of the repository.

### Calibration and Artifacts

`tennis_api.evaluation.calibration` (pure Python, strict mypy) calibrates a
candidate's margin. `LogisticConfig` and `BoostedConfig` take
`calibration=CalibrationConfig()`; without it a candidate stays uncalibrated
and answers `calibration_version=None`. Run a calibrated factory under its
own name (for example `logistic_calibrated`) next to the uncalibrated one, so
one report scores both on identical folds. `BlendFactory` takes
`calibration=` too. Its `config_digest` includes the calibration only when
one is set, so uncalibrated digests are unchanged.

**Swap-exact maps.** Every map is odd in the margin, so a swapped context
still gets the complement:

| Method | Map |
| --- | --- |
| `identity` | `sigmoid(m)` |
| `platt` | `sigmoid(a * m)` with `a >= 0` and no intercept, the slope found by bisection on the log-loss derivative (so saturated probabilities cannot stall it). Beta calibration restricted to swap symmetry (equal exponents, no offset) is this map, so it is not a separate method. |
| `isotonic` | Pool-adjacent-violators of "the side the margin favoured won" on `abs(m)`, clamped to `[0.5, 1 - floor]` and anchored at `h(0) = 0.5`; `p(m) = h(m)` for `m >= 0`, `1 - h(-m)` otherwise. For an odd map this is the least-squares fit over both orientations of every row. |

Rows of one margin magnitude are pooled before adjacent blocks merge. The
negative side of `sigmoid` is computed as `1 - sigmoid(-m)`, so complements
are exact bit for bit. Fits sort or exactly sum their rows, so record order
never changes a calibrator.

**Fitting inside the window.** Calibration reads only the tuning
out-of-fold margins: each tuning season's margins for every grid setting,
from models fitted on earlier seasons with that split's Elo and preprocessor
(see "Tuning inside the window"). The evaluation season, holdout and shadow
are never read. `select_calibration` validates forward, like the blend gate.
Each tuning season after the first is scored with the grid setting, the
fitted calibrator and the method all chosen or fitted on earlier tuning
seasons. Only their rows whose results were released before the scored
season started count (the rows its split trained on), so a late final
published after that cutoff is not yet known. The method for the first scored season is `default_method`
(`platt`); later seasons use the method with the lowest forward log loss so
far. Whether a method can be fitted at a season (isotonic needs
`isotonic_min_rows`, 500, known earlier rows) is decided from that season's
known rows alone, so a later fit never changes how an earlier season is
scored. A season is scored with a method that could be fitted at it and at
every earlier scored season, or uncalibrated when there is none. Only methods
fitted at every scored season are final candidates; if the best one's final
fit fails, the next one is tried. A fitted map is kept only when its mean
per-row log-loss gain over the identity is more than `min_z` (1) standard
errors above zero. The final method is then the one with the lowest forward
log loss, refitted on every out-of-fold row with the final grid setting.
Otherwise the identity is kept and says so:
`margin_calibration/1:identity:identity_retained:rows=<n>:<digest>`. A
fitted map reads `margin_calibration/1:platt:fitted:rows=<n>:<digest>`. The
digest covers its exact parameters. The decision records the forward log
loss and ECE before and after (`pre`, `post`), and each scored season's
method and losses. The out-of-fold models are fitted on fewer seasons than
the final model, so the map is an estimate for it, not a guarantee.

**Calibrating the blend.** Only a blend the gate keeps is calibrated
(`calibrate_blend`), and it reads the same out-of-fold rows and the same
`known` released rows as the gate. Each scored tuning season uses the learner
settings and blend weight that `forward_choices` chose for it on earlier
seasons' known rows, never on its own season or a later one. The weight is
itself a forward choice, not the final weight. The season's calibrator is
fitted on those earlier rows' blended margins with that weight and applied
to the season's own blended margins (`select_calibration` with
`season_labels`). The same forward rule as above then keeps a map or the
identity. The final calibrator is refitted on every out-of-fold row's blended
margin with the final settings and weight, so it maps exactly the margin the
fitted blend predicts with (`blended_margin`, shared with `BlendModel`). A
blended margin is a convex combination of odd margins and every map is odd,
so swapped contexts still get exact complements. A failed calibration
declines every prediction with `calibration_<status>`; the blend never
answers uncalibrated under a calibrated label. A season with no known earlier
row fails with `calibration_insufficient_rows`.

**Explicit failures.** With fewer than two tuning seasons, fewer than
`min_rows` (200) scored rows, an untuned model, or no method fitted at every
scored season (all margins zero, separable margins, or too few rows for
isotonic),
a calibrated candidate declines every prediction
(`calibration_insufficient_seasons`, `calibration_insufficient_rows`,
`calibration_untuned_model`, `calibration_no_valid_method`). It never
answers with the uncalibrated probability, and it cannot be saved.

**Reports.** `calibration_comparison(report, {calibrated: uncalibrated})`
gives each fold's log loss, Brier score, ECE, calibration-in-the-large and
reliability curve before and after calibration on the matches both
predicted. Event counts appear only when the report's `dataset` is passed;
otherwise `events` is `null`. `release_decision(report, dataset, candidate)` reads a
development report only (a holdout report is refused). On the matches the
candidate and every baseline predicted, the stronger baseline is the one with
the lowest pooled log loss. The candidate is released only with at least
`min_matches` (200) such matches and a mean per-match gain over that baseline
more than `min_z` (1) standard errors above zero, clustered by event. With a
single event there is no clustered estimate (`standard_error: null`,
`uncertainty_unavailable`). Otherwise `selected` stays the stronger baseline; nothing promotes a
candidate by default.

**Artifacts.** Schema `match_candidate_artifact/2` adds two records to the
payload. `calibration` holds the calibrator, its configuration, status, rows,
version and forward decision, or `null` for an uncalibrated candidate.
Blend artifacts (a `blend_candidate/1` model holding both learners' models
and the weight) were already supported and now store the blend's calibration
the same way. `lineage` holds:

- the fold and window cutoff;
- the seed;
- the training-data digest (an order-independent SHA-256 of every window
  record);
- the cutoff policy and the factory's configuration digest;
- the caller's `code_version`;
- the schema versions (artifact, features, calibration, harness);
- the Python version;
- the installed versions of the packages the model needs (NumPy and XGBoost
  for a tree).

Nothing time-dependent is stored, so equal inputs give an equal digest. A
loaded calibration keeps its full decision record, so loading and saving
again with the same code version gives the same digest. `load_artifact`
raises:

- `ArtifactCorrupt` for a missing, malformed or inconsistent calibration
  record or lineage. Examples: an unknown method, a negative or non-finite
  slope, decreasing knots, a version that does not match the calibrator, an
  identity labelled `fitted`, a fitted method the configuration excludes, a
  decision that disagrees with the calibrator, a missing lineage field, or a
  lineage window cutoff that differs from the training cutoff;
- `ArtifactMismatch` for a checksummed schema `/1` file, other schema
  versions, another cutoff policy, or package versions that differ from
  those installed.

Callers can also bind more:

- `expected_digest`, the trust boundary: the model registry's
  `artifact_sha256`. Any other file, even a re-signed one, mismatches.
- `calibration`, a configuration or `None` for an uncalibrated candidate.
  An artifact calibrated otherwise, or not at all, mismatches.
- `code_version`, and the training `window`: its record digest, fold, cutoff
  and seed. A reordered copy of the same window still loads.

All of these raise `ArtifactMismatch`.

Tests on synthetic data with statistics cover:

- calibrators that are odd and monotone, and independent of row order;
- each scored season using only earlier outcomes and grid choices;
- evaluation-season and later outcomes leaving every fold's calibration
  unchanged, and shuffled records giving identical reports;
- exact complements after calibration through the harness symmetry check;
- explicit declines without evidence;
- reproducible digests, round trips to identical predictions, and every
  missing, corrupt or mismatched calibration and lineage error;
- release decisions that leave the stronger baseline selected;
- for the blend: each scored season calibrated with the gate's forward
  settings and weight, later and late-released outcomes never reaching an
  earlier season, row order not mattering, explicit declines, exact
  complements, and blend artifacts that round-trip with the same digest
  after loading and saving again.

On those folds the gate keeps the identity for the logistic and boosted
candidates, and fits Platt scaling to a deliberately overconfident learner
(the logistic margin times four). That more than halves its ECE. With the
gate relaxed for the small fixture (`min_rows=1`, `min_z=0`), a blend of
two logistic learners on disjoint halves of the feature vector, both margins
times eight, is calibrated on every fold and its ECE falls. A blend of
unscaled logistic learners keeps the identity, so its ECE is unchanged. This shows
the procedure works on invented data; it promises nothing on real matches.
Calibrated real-data reports and the development release decision on real
data come from the private runner and stay out of the repository; releasing,
registering thresholds and running the holdout are the owner's decisions.

## Local App and Services

`web_interface` is the single-user local app. One command starts it:

```bash
uv run --locked --extra web --extra excel --extra simulation python -m web_interface
```

It binds `127.0.0.1` only (there is no host option), never enables the
Werkzeug debugger or reloader, and accepts only `127.0.0.1`/`localhost` Host
headers, so a DNS-rebinding page cannot reach it. POST requests with a foreign
`Origin` are refused, JSON routes require `application/json` and the upload
route `application/octet-stream`, so a cross-site page cannot send a simple
form post. Public or multi-user hosting is out of scope.

**Typed services.** Routes call `web_interface.services.LocalServices`
directly; nothing shells out or parses a script's output. Each method validates
untrusted JSON into a typed job record (`MatchSimulationJob`,
`TeamOptimizationJob`, `WorkbookPreviewJob`, `PredictionJob`, `ScenarioJob`,
`RecommendationJob`) and runs it through the job runner. Python callers can
build these records and call the job functions or `preview_upload` themselves.

| Route | Service | Notes |
| --- | --- | --- |
| `GET /api/status` | `status` | Effective limits and which OS limits workers get; no paths or environment values |
| `GET /api/tournaments`, `/api/players/<year>/<slug>/<gender>`, `/api/bracket/...` | legacy catalog | 2023/2024 JSON under `TENNIS_DATA_ROOT`; brackets come from `bracket_<division>.json` (first round), or the `.txt` copy without one |
| `POST /api/simulate-match` | `simulate_match` | Unvalidated synthetic heuristic, seeded, at most 20,000 matches |
| `POST /api/optimize-team` | `optimize_team` | Exact search for the best legacy budget-format team; `seed` is accepted but has no effect; not 2026 decision support |
| `POST /api/workbooks/preview?event_id=&format=` | `preview_workbook` | Raw workbook body, at most 8 MiB; returns the canonical draw and counts only |
| `POST /api/predict` | `predict` | `{artifact, context}`: a canonical `PredictionContext`; the response must bind to it |
| `POST /api/pool/scenarios` | `simulate_tournament` | `build_scenarios` over a canonical draw; per-player mean/p90 points and the rule register used |
| `POST /api/pool/recommend` | `recommend` | Scenarios plus `optimizer.recommend` for a configured pool `event_id` (the draw's event and scoring kind must match it) and optional `EntryState`; refused with `deadline_passed` once a configured season says the event is locked |
| `POST /api/pool/season` | `season` | `{event_id, allow_provisional}`: ledger replay at the server clock; banks, uses, standings, gaps, calendar and the decision/monitoring mode |
| `POST /api/pool/decision` | `decision` | Scenario fields plus `event_id`, `objective`, `season_objective`, an optional locked `compare` sheet and `trigger` (`user_request` by default, or `schedule`); refused with `deadline_passed` at or after the deadline; returns and stores the refresh's snapshot |
| `POST /api/pool/history` | `history` | `{event_id, allow_provisional}`: stored snapshots, what changed between them, schedule slots, retroactivity check, drift diagnostics and model versions |

**No request paths.** Legacy tournaments are addressed by catalog ID
(`YYYY/slug`, fixed patterns), pool events by an ID from the configured
`events.json`, and providers by a manifest artifact name. Files are opened below
their root one component at a time with `O_NOFOLLOW`, so `..`, separators,
absolute paths and symlinks never resolve, and every read is size-bounded and
schema-checked. Static routes serve only `index.html`, `app.js`,
`dashboard.js`, `styles.css` and the page icon. Pool calls always use the bundled rule register (no
`register_path`), and `allow_provisional` must be a JSON boolean defaulting to
`false`, so strict mode still blocks with `rules_unresolved`; the page sends
`true` unless the user unticks the setting. Scenario results
report the rule register version and each decision's status.

**Bounded jobs.** `web_interface.jobs.JobRunner` runs each job's registered
`module:function` in a fresh `spawn` worker with a typed payload and a pipe for
the result. At most `max_concurrent` jobs run (2 by default); another request
gets `busy` (429) rather than an unbounded queue. A job past its wall-clock
deadline (120 s), including one still sending its result, is killed
(`job_timeout`, 504), with `RLIMIT_CPU` as a backstop. Uploaded workbooks are
staged in an owner-only folder the server removes after the worker is reaped. `RLIMIT_AS` (4 GiB) caps memory where the OS enforces it: Linux does,
macOS refuses to lower it, and `/api/status` reports which limits took effect.
Payloads (16 MiB) and results (8 MiB) are bounded, numeric libraries run
single-threaded, and simulation counts, withdrawal entries (128), withdrawal
patterns (64), rankings (256), team size and budget have fixed caps. The limits
live in `LocalAppConfig` and `JobLimits`; the environment only selects
`TENNIS_DATA_ROOT`, `TENNIS_POOL_ROOT`, `TENNIS_PORT` and an optional
`TENNIS_ARTIFACT_MANIFEST_SHA256`. Requests without a `seed` use 2026, so equal
inputs give equal results.

**Safe errors.** Refusals are `{"error": "<reason_code>"}` with a fitting
status. Workbook failures keep `preview_workbook`'s safe reason codes. Any other
exception, in a route or a worker, returns `internal_error` with a random
request ID and is logged by exception type only: messages and tracebacks can
contain paths or credentials, so they are never returned or logged. No route
returns configuration paths or environment values.

**Pool inputs and trusted artifacts.** `TENNIS_POOL_ROOT` is an operator-owned
directory (owned by the running user, not group or world writable) holding a
reviewed `registry.json` (`IdentityRegistry.to_dict()`), `events.json`
(`{"schema_version": 1, "events": {"<pool event id>": <canonical Event>}}`) and
optionally `artifacts/manifest.json`:

```json
{"schema_version": 1, "artifacts": [
  {"name": "model-a", "file": "model-a.bin", "kind": "<loader kind>",
   "sha256": "<64 hex>", "bytes": 1234}]}
```

The server only resolves an artifact name; the job worker, holding a job slot,
reads it once (bounded by its declared size), hashes it and compares the pinned
digest, and the provider loader deserializes those same bytes. A changed,
resized, symlinked, foreign-owned or group/world-writable artifact, or a
symlinked `artifacts` folder, is refused. A file that exists but cannot be read
is reported as `file_unreadable`, never treated as absent. Pinning the manifest
itself with `TENNIS_ARTIFACT_MANIFEST_SHA256` also refuses an edited manifest.
Loaders map a manifest `kind` to a `module:function` in
`LocalAppConfig.provider_loaders`; they are set in code only, never by a
request or environment variable. None is on by default, so prediction and pool
routes answer `no_provider_loader`. `python -m web_interface --released-model`
turns on the loader for models written by `web_interface.release` (kind
`released-model`). The app serves such a model only while its SHA-256 is that
of the active version in `monitoring.json`'s registry, read on every request
(`artifact_not_promoted` otherwise). It refuses a player whose ID namespace the
model has never seen (`unknown_player_namespace`) and a cutoff earlier than the
model's latest results (`prediction_refused`). Legacy pickle/joblib ensembles are
not loadable through this boundary.

**Pool dashboard.** The default page (`dashboard.js`) works on one event. Its main
button reads the event workbook (draw) through the preview route when needed,
then asks for the decision. Its sections are Team, Rivals, Season, History, and
Data and limits. The pages are plain HTML, CSS and JavaScript with no build
step, load nothing from the internet, and put data on the page as text only.
The app reads the season from an optional
`season.json` in the trusted pool directory, re-read on every request:

```json
{"schema_version": 1, "entry_id": "<own entry>", "entries": ["<every entry>"],
 "events": [<EventTerms>], "records": [<LedgerRecord>],
 "known_picks": [<KnownPick>], "future": [<FutureEvent>], "appeal": [<AppealSnapshot>]}
```

`events` and `records` rebuild the `SeasonLedger`; `entries` lists pool
entries without ledger records yet (they get full banks); the last three are
optional model inputs. The decision job (`web_interface.dashboard_jobs`, a
NumPy module with its own 3.13 mypy step) replays the ledger at the
information cutoff, builds scenarios from the verified provider, models the
rival field with `rivals.model_rival_field` (rivals are every entry but your
own), and then runs `season.plan_event` when `future` covers every later
calendar event, or `optimizer.optimize` for this event alone otherwise. A
locked sheet is checked with `substitutions.validate_roster` and scored with
`optimizer.evaluate` on the same scenarios; a locked sheet naming a player no
longer in the draw is reported as stale (`scorable: false`) and the
recommendation is still returned. Decisions start from each entry's state
before this event: replay already charges an accepted sheet for the event, so
its uses, band tokens, qualifying sheet and points are reversed first and the
chosen sheet is charged once. The page drops late responses for an event that
is no longer selected and clears the previous event's results on a change. Payout objectives use
`payouts.payout_config` only for 40 entries or more. Unseeded draw players
need first-day ranking snapshots (`rankings_missing` otherwise), since upset
bonuses order them by rank; `rank: null` records a player with no ranking.

The response shows exact versus estimated rival picks (known, partial,
estimated, no history) and projected ownership with its interval; the own
banks, player uses, standings and gaps; each pair's mean and 90th-percentile
points, ownership and substitute cover; expected points with standard
errors, the lower-tail (downside) mean, P(top-3) and expected payout;
alternatives with their tie verdicts; the season plan's policies, rival gaps
and token/use preservation advice; and the server clock, information cutoff,
deadline, artifact digest, provider model and calibration versions, missing
coverage and warnings (tallied from every prediction), scenario digest, rule
register and ledger digest. Coverage warnings name what is missing (no
withdrawal probabilities, no appeal snapshot, no payout schedule, no season
plan, no news file, or news that was not used). The page
compares each refresh with the previous one (cutoff, scenarios, artifact,
primaries in and out, metric changes). Every view states that these are
model-conditional estimates, not guarantees.

**News.** `web_interface.news` reads the optional `news.json` in the trusted pool
directory, again for every decision: `{"schema_version": 1, "revision": "...",
"observations": [<Observation without registry_revision and registry_digest>]}`.
The app fills in the registry lineage and refuses players and events that are
not in `registry.json` and `events.json`. It builds an `InformationCollection`
and cuts it with `as_of` at the decision's information cutoff. By the owner's
decision (#27), only withdrawal chances change: an active, agreeing
`VerifiedWithdrawal(withdrawn=True)` gives 1 and an `InjuryRisk` gives its
probability, and these replace the request's value for the same player.
Everything else is shown with a status (old, conflicting, not yet in effect, for
information only) and never used. The size of an injury chance is an untested
assumption. The `scenarios` and `recommend` routes do not read news. See
[the operator guide](pool/operations.md#news).

The mode comes from the server clock, never from a request: before the
deadline the dashboard is in decision mode; at or after it, decision and
recommend requests are refused (`deadline_passed`) and the season view shows
the accepted sheet and standings (monitoring mode). A request cutoff may not
be later than the server clock or the deadline. The dashboard never submits,
sends or exports anything. Season data (entry IDs, picks, banks, standings) is
returned only to the loopback browser with `Cache-Control: no-store` on every
API response, kept in page memory only, rendered as text, and never logged;
ledger failures return `invalid_season_input` without detail.

Not yet in the dashboard: exporting the commissioner sheet
(`tennis_pool.submission`) and importing season workbooks or results through
the page; the operator edits `season.json` and `monitoring.json`, and the
history view checks that no edit changed what a stored snapshot saw.
Stress tests are separate work. Without a configured provider loader the
decision route answers `no_provider_loader`.

Tests build synthetic tournaments, workbooks, registries, draws, seasons and a
fixture provider at runtime; the fixture provider is uncalibrated and exists
only to exercise the boundary.

## Recommendation History and Drift

Three pure-Python modules cover the season after a recommendation: what was
recommended and why it changed (`tennis_pool.history`, described in the
[pool modules](pool/modules.md#recommendation-history)), how the probabilities
are doing (`tennis_api.monitoring`) and which model version is in use
(`tennis_api.model_registry`). None of them fetches data, trains a model or
switches models on its own.

**Prediction log and result import.** `PredictionLog` holds pre-match
`PredictionRecord`s (a `MatchProbability`, the match and event, when it was
recorded and cohort labels such as surface or round) and the `MatchOutcome`s
imported later. A prediction cannot be replaced, or recorded once its result is
known. `import_outcomes` attaches outcomes without touching any prediction (the
predictions' digest is checked) and refuses evidence not yet available at the
import time or a different outcome for a recorded match. Outcomes known at or
before a prediction's cutoff are quarantined (`known_before_prediction`), and
those naming another winner or event are quarantined too. Unverified outcomes
(`verified_by` is null), walkovers and outcomes without a prediction are kept
but never scored.

**Monitoring.** `monitor(log, now=..., model_version=..., thresholds=...)`
scores the latest `MonitoringPolicy.window` verified outcomes (500 by default)
known before `now`, overall and for each cohort. It calls the chronological
harness's `tennis_api.evaluation.metrics.summarize` (log loss, Brier, ECE,
calibration in the large, reliability bins and event-cluster bootstrap
intervals) and uses the harness's registered `EvaluationThresholds`; it has
no metric code of its own. A cohort below `min_cohort_matches`, or with a
single event and so no interval, gets a `small_sample` caution and no alarm.
Otherwise warnings are raised for:

- degraded performance: the lower end of the log-loss interval is above the
  active model's promotion reference, or above the named baseline's log loss
  on the same matches, by more than `max_log_loss_regression`;
- miscalibration: the lower end of the ECE interval exceeds `max_ece`, or
  calibration in the large exceeds `max_calibration_in_the_large` and two
  binomial standard errors;
- low coverage: fewer than `min_coverage` of the recent verified matches had
  a pre-match prediction (a caution below the minimum sample);
- ownership error: the mean absolute gap between projected and realized
  ownership exceeds `max_ownership_mae` (0.10, an unfitted default) over at
  least `min_ownership_events` events (a caution with fewer);
- stale sources (no successful read within `max_age_hours`) and schema
  changes (the observed schema differs from the expected one).

Any warning attaches a `baseline_option`: the configured `NamedBaseline` with
`requires_explicit_choice: true`, or a note that none is configured. Missing
coverage tallies come from the predictions' declared missing features.

**Model versions.** `ModelRegistry` is an append-only list of `register`,
`record_evaluation`, `promote` and `rollback` entries in time order, replayed
and checked whenever it is built or parsed. Promotion needs a registered
candidate whose training inputs are marked verified, a recorded
`ChronologicalEvidence` from a `holdout_run` whose test window starts strictly
after the training cutoff, that passed the registered thresholds and was not
contaminated, and an approver and reason. Rollback re-activates an earlier
promoted version, again with an approver and reason. `active(at)` gives the
version in use at any time and `reference(version, at)` the evaluation it was
promoted on as of that time, which the monitor uses as its reference log loss.

**In the local app.** The decision job builds a `RecommendationSnapshot` for
every refresh and returns it with the result. If the operator has created a
`history` folder in the trusted pool directory (owned by the running user, not
group or world writable), the service appends it to `history/snapshots.jsonl`:
one line per snapshot with its ID and the chain digest, written with
`O_APPEND | O_NOFOLLOW` and mode 0600, at most 32 MiB. Reads hold a shared
and appends an exclusive `flock` on `history/.snapshots.lock`, so app
instances sharing a pool directory keep one chain. A failed write or fsync
is truncated back to the last complete line. If that truncation fails too, a
partly written line is reported as `history_partial_write`, and a fully
written line whose fsync failed as `history_durability_unconfirmed`: it stays
visible, and an identical retry fsyncs the file again before it succeeds. A
file whose last line has no newline (an interrupted write or a damaged
record, which cannot be told apart) is refused with
`history_unterminated_record` and is never trimmed automatically. Lines are never rewritten; a
file whose chain does not verify is refused with `history_tampered` and is
not repaired. Without the folder nothing is stored.
The response's `history.change` explains the refresh against the last stored
snapshot.

A refresh is either the user's request (the default) or
`"trigger": "schedule"`, which is accepted only at a due, unused slot of the
event's configured schedule (`refresh_not_due`, `refresh_no_schedule` or
`refresh_slot_already_refreshed` otherwise). It also needs the `history`
folder, whose stored snapshots record the slots already used
(`refresh_history_not_configured`). The app never starts a refresh
by itself; an operator-run scheduler may post the scheduled request.

The optional, operator-maintained `monitoring.json` in the pool directory is
read for scheduled refreshes and the history view. A refresh the user asked for
reads it only to check that a released model is the promoted one, and is then
refused if any part of the file is invalid. The app never writes it; the
release and monitoring commands do:

```json
{"schema_version": 1, "predictions": <PredictionLog>, "registry": <ModelRegistry>,
 "baseline": <NamedBaseline>, "sources": [<SourceStatus>],
 "ownership": [<OwnershipObservation>], "schedules": [<RefreshSchedule>],
 "policy": <MonitoringPolicy>, "thresholds": {<EvaluationThresholds fields>}}
```

Every key but `schema_version` is optional. `/api/pool/history` runs as a
bounded job. It lists the event's snapshots and the changes between them,
replays `season.json` at every snapshot's cutoff to report any snapshot whose
ledger inputs would now differ, reports the schedule's next slot, and runs the
monitor for the registry's active model at the server clock. Without a
promoted model it monitors the most recently recorded version, without a
reference, and says so. The dashboard's seventh panel shows all of this,
loaded after each refresh or with "History and monitoring"; if that reload
fails, the panel is hidden and the status says why, so an older history is
never shown beside a new recommendation.

**Logging and importing for the released model.** `python -m
web_interface.monitoring_run STAGE --pool-root P` has four stages. The owner's
steps are in [local operation](pool/operations.md#monitor-the-model).

- *`log`* predicts the matches in a private `--matches` file the operator writes
  with the registry's active model, read from the file whose SHA-256 was
  promoted. The cutoff is the event's UTC start, as in the evaluation, or now
  when that is earlier. The clock is read again just before writing, and a match whose stated
  start has passed is refused. The start time is the operator's statement: no
  approved source gives one. The
  event's end date, rounds and format are derived from its schedule facts by the
  ingestion's rules, so the file replaces `events.json` here. Cohorts are the
  evaluation's surface, format, level and round.
- *Filling that file.* `python -m web_interface.draw_list` lists one round from
  the event's live Wikipedia draw page (`source_policy.require_live_draws`, for
  this purpose only). It uses the ingestion's parsing and page IDs. The operator
  types the event's facts and the start of the round's first match. Pairs it
  cannot read, resolve or place, and pairs with a result, are named and left out.
  Requests are serial, with `maxlag` and `Retry-After`; the revision and read
  time go in a `.source.json` file beside the list.
- *Match names.* The dataset numbers matches by their place in the finished
  draw. Two players meet at most once in a knockout draw, so a logged match is
  named `enwiki-draw:<page id>.<player page id>.<player page id>`, and a result
  gets the same name on import. That is why the file names events and players by
  Wikipedia page ID.
- *Journal.* `predictions.jsonl` keeps every logged prediction, the event as
  predicted and the stated start, one hash-chained line per run. It is written
  before `monitoring.json`. Every stage refuses a prediction that differs from
  the journal or is missing from it, and one whose model was not active when it
  was recorded. A prediction missing from `monitoring.json` is restored
  unchanged. Someone who rewrites both files is not detected, unless the printed
  `journal_tip` was kept elsewhere.
- *`check` and `import`* read a dataset built by
  `tennis_api.ingestion.enwiki_dataset` and pass `require_data_permission` for
  the pinned dump or a newer monthly one (`source_policy.monitoring_policy`).
  They take every main-draw result from the first logged event's start date on,
  of events that ended before the dump's date, so a match nobody predicted counts
  against coverage, also in an event nobody logged. `check` writes the new
  results, and what the ingestion left out of the draws in scope, to a private
  file for a person to compare. `import` needs that file's `results_digest` and
  `--verified-by`; the digest also binds which results were new, so an import
  cannot add one the file did not list. A later dump may repeat a recorded
  result, but one that contradicts it stops the import.
- *`report`* runs `monitor` for the active model with the thresholds, window and
  baseline in `monitoring.json`, and writes a private file with the lineage.
  Coverage leaves out results known before the model became active, unless it
  predicted them.

A season of about 2,700 invented matches takes about 3 MB of the 16 MiB that
`monitoring.json` may hold; `log` and `import` leave 1 MiB of it free for the
registry. Every stage holds the release command's lock, writes use its atomic
replacement, and the rest of `monitoring.json` is kept. Standard output carries
digests, counts and names only. Tests use invented data only.
