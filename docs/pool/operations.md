# Local Operation and Migration

How to install and run the 2026 pool tools on one machine, how data gets in
and out, and how to move from the legacy `pool_optimizer` tool to the new
`tennis_pool` package and local app without losing the ability to go back.

The [module reference](modules.md) and the
[local app section](../architecture.md#local-app-and-services) document each
piece in detail. This page covers the order of operations.

## Two Tools During Migration

| | Legacy tool | New tool |
| --- | --- | --- |
| Code | `pool_optimizer/` (`run_analysis.py`, `fill_entry_form.py`, `pool.*`) | `tennis_pool` package and `web_interface` local app |
| Data | `pool_optimizer/data/` plus the commissioner workbooks kept there | An operator-owned pool directory named by `TENNIS_POOL_ROOT` |
| Status | Tool for live picks. Its data must first be migrated to the cited format (#78): `pool/information.py` refuses a run while `form_overrides.json` holds retired keys. See [its README](../../pool_optimizer/README.md) | Scoring and season parity are checked (#76) and a model is released (#96). The commissioner has not confirmed the rules (#75), so it is not time to cut over yet |

The new tool reads legacy data only as input and never writes to
`pool_optimizer/data/` or to a workbook. Keep both tools installed until every
cutover condition below holds.

## Install

Use the locked environment from the repository root, as described in the
[README](../../README.md#requirements) and
[dependency management](../DEPENDENCIES.md):

```bash
uv sync --locked --python 3.13 --all-extras --group dev
```

The local app needs the `web`, `excel` and `simulation` extras. Workbook
preview and submission export need `excel`. On macOS, the `ml` extra also
needs `brew install libomp`.

Check the install with the test suite, which uses synthetic data only and
blocks network access:

```bash
uv run --locked --all-extras --group dev python -m pytest -q
```

The legacy tool keeps its own virtual environment; its `Setup:` line is in
`pool_optimizer/README.md`.

## Set Up the Pool Directory

Create the pool directory outside the repository, so private files can never
be committed. It must be owned by you and not group or world writable, or the
app refuses it:

```bash
mkdir -m 700 ~/tennis-pool
mkdir -m 700 ~/tennis-pool/history
```

Files the app reads from it. The first two are required: without them the app
stops at start with `pool_input_missing`.

- `registry.json` holds the reviewed `IdentityRegistry` (`to_dict()` output).
  Every workbook player label needs an exact reviewed alias here.
- `events.json` maps each pool event ID to its canonical `Event`.
- `season.json` (optional) holds the event terms, ledger records, your entry
  ID and the other entries. The dashboard's season view and decisions read it.
- `news.json` (optional) holds the injury and withdrawal news you have reviewed.
  See [News](#news).
- `monitoring.json` (optional) holds the prediction log, model registry and
  refresh schedules for the history view.
- `history/` turns on snapshot storage. The app appends one hash-chained line
  per refresh to `history/snapshots.jsonl` and never rewrites or deletes one.
- `predictions.jsonl` is the monitoring command's own record of every logged
  prediction. The app does not read it. Never edit it, and back it up.
- `artifacts/manifest.json` (optional) pins provider artifacts by size and
  SHA-256.

The app reads `season.json`, `news.json` and `monitoring.json` and never writes them. Edit
them by hand or from Python, then reload the page. The
[release](#release-the-model) and [monitoring](#monitor-the-model) commands also
write `monitoring.json`: never edit it while one of them runs. The formats are in the
[local app section](../architecture.md#local-app-and-services).

## Use

Start the app. It listens on `127.0.0.1` only:

```bash
TENNIS_POOL_ROOT=~/tennis-pool uv run --locked --extra web --extra excel --extra simulation python -m web_interface
```

Open `http://127.0.0.1:5000` (or pass `--port`). The Pool page works on
one event at a time:

1. Under Settings, choose the event. Add its Excel file and the rankings file.
2. Choose "Get recommendation". The Team section then shows your five players
   and their backups, with the limits of the estimate above them.
3. The other sections show the rivals, your season, past recommendations, and
   the data dates and limits. "Load season" and "Load history" also work
   without a recommendation.

The season goal, the model, the number of simulations and the random seed are
under "More settings". On a phone, Settings is below the team.

No provider loader is on by default, so the scenario, recommend and decision
routes answer `no_provider_loader`. Until a model is released (see
[Release the Model](#release-the-model)), the dashboard can preview workbooks
and show the season and history, and the recommendation steps cannot run on
real data. Pool routes also run in strict rule mode by default and answer
`rules_unresolved` while commissioner decisions are provisional. In the
app, "Use our best reading of the unclear rules" under "More settings" sets
`allow_provisional`. It is on when the page opens, because the pool owner chose
to use best assumptions instead of waiting for the commissioner. The advice says
that these rules are not confirmed.

## Release the Model

Do this once, after the real 2025 holdout has run (#95) and you have read its
private report. It puts one model file on this computer and marks it as the
one the app may use. The model file contains match records: never commit or
share it. At most its fingerprint (`artifact_sha256`) may be made public.

Before the holdout, check that the registration's `candidates` include `elo`,
`surface_elo` and the ML model you may want. A model that was not in the
holdout cannot be released afterwards.

Use the same computer, code version and installed packages as the holdout run,
because the command repeats its training and refuses any difference.

Before `release` or `rollback`, save and close `monitoring.json` everywhere it
is open, and open it again only afterwards. The same goes for a Python session
that has read it. An older copy saved later would put the previous model back
without a new approval.

1. **See what may be released.** This changes nothing. Give the same files as
   for the holdout, plus the two report folders and the pool directory:

   ```bash
   uv run --locked --all-extras python -m web_interface.release plan \
     --pool-root ~/tennis-pool --registration <registration.json> \
     --raw-root <raw folder> --manifest <raw manifest> --ledger <ledger.jsonl> \
     --anchor <ledger_tip_after_claim> \
     --holdout <holdout report folder> --development <development report folder>
   ```

   `releasable` lists the models you may choose. `refused` gives a reason for
   each other one. If the ML model is refused, choose the Elo baseline in
   `releasable`. If the list is empty, release nothing.
2. **Release one.** Run the same command with `release` instead of `plan`, and
   add your choice, your name and your reason:

   ```text
   --provider <name> --approved-by "<your name>" --reason "<why>" --code-version <commit>
   ```

   Training takes a while. Note the printed `artifact` and `artifact_sha256`.
3. **Start the app with the model turned on**, and choose the model
   under "More settings" on the Pool page:

   ```bash
   TENNIS_POOL_ROOT=~/tennis-pool uv run --locked --all-extras python -m web_interface --released-model
   ```

   Restart the app if it was already running. If you pin the manifest with
   `TENNIS_ARTIFACT_MANIFEST_SHA256`, first check that
   `artifacts/manifest.json` lists only models you know, because the new pin
   approves all of them. Then use the printed `manifest_sha256`.

If the release stops partway, run `plan` again. `active_model` shows whether
the model was promoted. If it was not, run `release` again. If it was, the
release is complete, and only the summary is missing. If `plan` refuses the
evidence, look at the end of `registry` in `monitoring.json` instead: a last
entry with the action `promote` names the active model. Either way the manifest
may have changed, so a pinned app may refuse to start with the old pin. Check
the manifest as in step 3, then print the new pin:

```bash
shasum -a 256 ~/tennis-pool/artifacts/manifest.json
```

With a released model, an error anywhere in `monitoring.json` also stops
predictions and recommendations, because the app cannot tell which model is
promoted. Correct the file to restore them.

The player IDs in `registry.json` must be the dataset's (`enwiki:<page id>`),
because the model knows players by those IDs only. The app refuses other
namespaces. An ID in that namespace that the model has no result for is rated
as a newcomer and reported as missing history. An information cutoff earlier
than the model's latest results is refused too. The model does not learn new
results by itself; [monitoring](#monitor-the-model) only measures
it. Releasing the same model again to pick up new results is refused.

**Go back to an earlier model.** Once a second model has been released, this
makes an earlier one active again:

```bash
uv run --locked --all-extras python -m web_interface.release rollback \
  --pool-root ~/tennis-pool --to <earlier artifact name> \
  --approved-by "<your name>" --reason "<why>"
```

Then choose the earlier model under "More settings" on the Pool page. A running app refuses new
requests for the other model at once, but a recommendation it had already
started still finishes and is saved. Restart the app if it was started before
the earlier model was released, because it reads the list of artifacts only
at start.

The first release has nothing earlier to go back to. To stop using it, start
the app without `--released-model`. The app then makes no recommendations, as
before. Keep the files: the registry is the record of what was approved.

## Monitor the Model

This checks whether the released model still predicts well on new matches. You
save its predictions before the matches, add the results later, and read a
private report. It never changes the model.

Before each command, save and close `monitoring.json` everywhere it is open.

Every men's singles main-draw match on the tour counts, not only the pool's
events. Missing matches are not an error, but they lower `coverage` in the report.

### Before the matches

1. Write a private file, for example `matches.json`, outside the repository. It
   can hold several events:

   ```json
   {"schema_version": 1, "events": [
     {"page_id": 123, "name": "<event>", "start_date": "2027-01-18",
      "surface": "hard", "level": "Grand Slam", "places": 128,
      "matches": [{"players": [456, 789], "round_number": 1,
                   "starts_at": "2027-01-18T11:00:00+11:00"}]}]}
   ```

   - `page_id` is the number of the event's singles draw article, and `players`
     are the numbers of the two players' own articles. On English Wikipedia,
     open the article, choose "Page information" and copy the "Page ID". If the
     draw has no article yet, wait: results can only be matched through it.
   - `start_date`, `surface`, `level` and `places` (the size of the singles draw)
     come from the event's row in the ATP season article. Copy the level as
     written there, for example `ATP 250`.
   - Round 1 is the first round of the main draw. For the season finals, `places`
     is 8, the semifinals are round 2 and the final is round 3. Their group
     matches are refused, because no result can be matched to them.
   - `starts_at` is the scheduled start with its time zone. The command trusts
     it, so copy it carefully.

   You can write this file by hand, or let a command
   [fill it from Wikipedia](#fill-the-file-from-wikipedia).
2. Save the predictions:

   ```bash
   uv run --locked --all-extras python -m web_interface.monitoring_run log --pool-root ~/tennis-pool --matches <matches.json>
   ```

   If a match has already started and no model predicted it, nothing is saved:
   remove it and run again. After a model change, a started match that the earlier
   model predicted is skipped, so you can leave it in the file.
   `started_with_earlier_model` counts these. If a new match starts while the
   command is running, nothing is saved either: run it again, without that match
   if no model predicted it. Do this again for each round, once
   its pairs are known. You may keep adding to the same file, because a match
   already saved is left as it was.
   Check that `with_missing_inputs` is what you expect. A wrong player number
   looks like a player with no history.

### Fill the file from Wikipedia

This command reads one event's live draw page on English Wikipedia and writes
the matches of one round to a new file. It saves no predictions. You still run
`log` yourself. Run it for each round, before that round's first match:

```bash
uv run --locked --all-extras python -m web_interface.draw_list --draw "<name of the singles draw article>" --start-date 2027-01-18 --surface hard --level "Grand Slam" --places 128 --round 1 --starts-at 2027-01-18T11:00:00+11:00 --out <new matches file>
```

- Copy the article's name exactly, for example `2027 <event> – Men's singles`.
  Use only events of the ATP season article. The command cannot tell a
  Challenger or a women's draw named only "Singles" from an ATP draw.
- You type the event's facts, as described above. `--starts-at` is when the
  **first match of that round** starts, with its time zone. It is used for every
  match of the round. The page does not show start times, and the command never
  makes one up.
- `left_out` in the answer names every place it did not list, and why. Byes are
  not matches, so they are only counted, in `byes`. Common
  reasons are a player not known yet, a qualifier not filled in, a player without
  an article, or a match that already has a score. If a place is filled in later,
  but before the round starts, run it again with another file name. Change more
  than the ending: `round1b.json` after `round1.json`, not `round1.txt`.
  You can log both files: a match already saved is left alone.
- A first round can take two or three days, and the last qualifiers may be filled
  in after it has begun. Add those matches by hand, as in
  [Before the matches](#before-the-matches), each with its own scheduled start.
  The page IDs are on the players' articles.
- A second file, `<name>.source.json`, keeps the version of the page that was
  read, when, and what was left out. It is written even if no match could be
  listed. Before you run `log`, compare the pairs in its `matches` with the
  published draw. Look at `article`, the player the prediction will be for, not
  only `shown_as`: anyone can edit Wikipedia, and a link can lead to someone else.
- If it says Wikipedia is busy, wait and try again later. Do not run several
  copies at once. Keep both files private and outside the pool folder.

The [source policy](../data/HISTORICAL_SOURCE_POLICY.md#live-draw-pages-2026-12-25)
allows live pages for this list only. Results still come from the monthly dump.

### After the event

The results come from the monthly English Wikipedia dump, the same kind of
source as the training data. The dump of the 1st is ready about one to two weeks
later, so an event waits roughly one to six weeks. That is fine for a monthly
check, but it is no early warning.

1. Get the new dump's pages and make their manifest, with the commands
   [below](#get-the-dumps-pages). The [source policy](../data/HISTORICAL_SOURCE_POLICY.md#monitoring-results-2026-12-25)
   allows newer dumps for this only. First check that
   `https://dumps.wikimedia.org/enwiki/<YYYYMM>01/` exists and shows the multistream
   articles file as done. If not, wait and look again later. If that month's dump
   never comes, use the next month's: it holds the earlier results too. Stop only if
   Wikimedia has [changed the address or the format](../data/HISTORICAL_SOURCE_POLICY.md#dump-retirement-checked-2026-12-29):
   then the downloader must be changed first.
2. Write the results to a private file for you to check. This imports nothing:

   ```bash
   uv run --locked --all-extras python -m web_interface.monitoring_run check --pool-root ~/tennis-pool --raw-root <raw folder> --manifest <raw manifest> --out <new check file>
   ```

3. Open the check file. It lists the results not imported yet. Each one links the
   exact article version and both players. Compare them with the article. Look at
   `differences` too: it names event facts or rounds that you entered differently
   from the article. A saved prediction cannot be redone, so correct your file for
   next time. `omitted_by_ingestion` lists results of these events that could not
   be read, often because a player's article is missing from the folder.
   `events_not_in_dataset` lists predicted events that could not be built. Fetch
   the missing articles, make a new manifest and check again. If an event is still
   listed, its row in the ATP season article could not be read, and fetching again
   does not help: leave that event for a later dump. `omitted_without_dates` lists
   draws of the dump's year that could not be read at all, so nobody can tell
   whether they were finished. Look again with the next dump. What stays omitted
   is not in the report's `coverage`, so a long list makes coverage look too good.
   The import saves how many there are, and the report shows it.
4. If the results are right, import them with the printed `results_digest`:

   ```bash
   uv run --locked --all-extras python -m web_interface.monitoring_run import --pool-root ~/tennis-pool --raw-root <raw folder> --manifest <raw manifest> --results-digest <results_digest> --verified-by "<your name>"
   ```

   Run `check` again first if anything was imported or restored in between. Events
   that were still being played when the dump was made are left for the next
   dump. If Wikipedia changed a result you had already imported, the import
   stops. The check file marks it as `conflict`. Find out which one is right.
   If yours was wrong, remove it from `predictions.outcomes` in `monitoring.json`
   and run `check` and `import` again.

### Get the dump's pages

Use a new, empty private folder for each dump, outside the repository and the
pool folder. First download the dump's index, about 300 MB:
`https://dumps.wikimedia.org/enwiki/<YYYYMM>01/enwiki-<YYYYMM>01-pages-articles-multistream-index.txt.bz2`.
Do not download the articles file itself: the commands read only the parts they
need. Then run these three in order, for the season article, its draws and the
players in their results:

```bash
uv run --locked --all-extras python -m tennis_api.ingestion.fetch_enwiki --monitoring-dump enwiki-<YYYYMM>01 --raw-root <raw folder> --index <index file> --title-regex "<year> ATP Tour"
```

```bash
uv run --locked --all-extras python -m tennis_api.ingestion.fetch_enwiki --monitoring-dump enwiki-<YYYYMM>01 --raw-root <raw folder> --index <index file> --season-draws <year>
```

```bash
uv run --locked --all-extras python -m tennis_api.ingestion.fetch_enwiki --monitoring-dump enwiki-<YYYYMM>01 --raw-root <raw folder> --index <index file> --draw-players --manifest-dir <manifest folder>
```

If some results of last season are not imported yet, for example early in the year
or after a month you skipped, get both seasons: use
`--title-regex "(<last year>|<year>) ATP Tour"` in the first command and
`--season-draws <last year>-<year>` in the second. The third then covers both.
Otherwise last season's matches are missing without a warning, and `coverage`
can look too good.

The last one prints the manifest's file name, which `check` and `import` take as
`--manifest`.

Each command prints the titles it could not get as `unresolved`. After
`--season-draws`, many are normal. The season article does not say if a draw is
named `Singles` or `Men's singles`, so both names are tried, and events still to
come may have no draw yet. Only an event that is over and has **neither** name is
a problem: its results cannot be read from this dump, so leave it for a later one.
After `--draw-players`, every `unresolved` name is a player whose matches will be
missing.

### Read the report

```bash
uv run --locked --all-extras python -m web_interface.monitoring_run report --pool-root ~/tennis-pool --out <new report file>
```

`report.warnings` are problems worth acting on. `report.cautions` mostly mean
"too few matches to judge": a group needs 30 results from at least two events by
default. `report.coverage` leaves out results known before the active model was
promoted, unless that model predicted the match. After a rollback, it counts from
the rollback, not from the model's first promotion.

Next to it, `omitted_by_ingestion` and `omitted_without_dates` count what the
imports could not read, since the first logged event. `coverage` does not include
these results, so if the numbers are high, do not trust a good `coverage`. If a
later import can read a draw, its old count goes away. A draw that the later dump
folder does not have keeps its count. A draw that could not be read at all can
count as one, even if it hides many results. `null` means that no import has saved
these numbers yet. They are kept in `left_out` in `monitoring.json`. If Wikipedia
renames a draw, it may be there under both names: remove the old one.

`matches_without_result` counts predicted matches that still wait for a result,
also those of `events_not_in_dataset`. `report.cohorts` gives the number of
matches in each group, which is what to compare with the limits. To change the limits, edit `thresholds` or
`policy` in `monitoring.json` and write down why. Start with the thresholds
registered for the holdout. Without a `thresholds` entry the report uses the
code's defaults.

Keep the matches, check and report files private, like the model, and outside the
pool folder.

If a command says a prediction was changed or is not known, an edit or an older
copy of a file is the likely cause. Restore `monitoring.json` or
`predictions.jsonl` from a backup. Choose a `monitoring.json` copy made after the
last `release` or `rollback`. An older copy does not know which model was active,
and every command keeps refusing it. If predictions are only missing from
`monitoring.json`, the next `log` or `import` puts them back by itself. Imported
results are not put back: after restoring an older `monitoring.json`, run `check`
and `import` again for each dump imported since that copy was made.

If `monitoring.json` already holds predictions that these commands did not make,
every command refuses. Keep a copy of the file, then empty only the inner list,
`predictions.predictions`, before the first `log`. Keep `predictions.outcomes`:
a later import does not bring back results from before the first logged event.
The app no longer shows the removed predictions.

## Import

| What | How | Writes |
| --- | --- | --- |
| Event workbook (draw, rankings) | Dashboard upload, or `tennis_pool.workbooks.preview_workbook` | Nothing; the preview is read-only |
| Season workbook (picks, banks, standings) | `preview_workbook(..., season_path=...)` from Python | Nothing; the dashboard cannot import it yet |
| Ledger evidence (submitted and accepted sheets, activations, points) | Add `LedgerRecord`s to `season.json` | `season.json`, edited by you |
| Results of matches the model predicted | The [monitoring command](#monitor-the-model) | `monitoring.json` |
| Season records and other outcomes | `tennis_pool.history.import_results`, which refuses evidence that would change what a stored snapshot saw | Nothing; it returns the updated ledger and prediction log for you to save in `season.json` and `monitoring.json` |
| News, withdrawals, injuries | Add records to `news.json` (see [News](#news)) | `news.json`, edited by you |
| The same, for the legacy tool | Legacy writers (`pool.merge_research`, `pool.calibrate`) | `pool_optimizer/data/information.json`, which the dashboard does not read |

### News

The dashboard reads news only from `news.json` in the pool folder. It fetches
nothing, and it reads the file again for every recommendation. Without the file
the advice is the same as before, and the page says that it knows no news.

News changes one thing: the chance that a player withdraws before their first
match.

- A confirmed withdrawal (`withdrawn: true`) sets it to 100%.
- An injury risk sets it to the `probability` you typed. This is your own
  assumption. No tested evidence says how big it should be.
- News never changes the chance of winning a match, so a hurt player who still
  plays counts as fully fit.
- Opinions and market changes are shown but never used. `certainty` is stored
  but never used either: record a withdrawal only when it is confirmed.

Example with an invented player:

```json
{"schema_version": 1, "revision": "2026-05-03-evening", "observations": [
  {"schema_version": 1, "player_id": "example:player-b", "event_id": "example:madrid-2026",
   "tour": "atp", "record_version": 1,
   "provenance": {"schema_version": 1, "source": "example-news", "source_version": "1",
                  "source_record_id": "player-b-wrist",
                  "observed_at": "2026-05-03T14:00:00+00:00",
                  "available_at": "2026-05-03T14:00:00+00:00",
                  "ingested_at": "2026-05-03T18:00:00+00:00"},
   "citation": "https://example.com/report", "certainty": 0.8,
   "effective_at": "2026-05-03T14:00:00+00:00",
   "expires_at": "2026-05-06T00:00:00+00:00",
   "payload": {"schema_version": 1, "probability": 0.3}}]}
```

- `player_id` comes from `registry.json`. `event_id` is the one inside the event
  in `events.json`, not the pool's short name. The app refuses unknown ones.
- `available_at` is when the news came out and `ingested_at` is when you added
  it. Both must be before the information cutoff, or the record is not used.
- `expires_at` is when you stop trusting the news. After it, the page shows the
  record as out of date and does not use it.
- For a confirmed withdrawal, use the payload
  `{"schema_version": 1, "withdrawn": true}`.
- To correct a record, add it again with the same `source` and
  `source_record_id` and the next `record_version`. Keep the old one.
- Records that contradict each other are shown, and none of them is used.
- About six players with an uncertain chance is the most the app can play out.
  With more, it may stop and ask you to keep the most important ones.

The Team page shows the news cutoff, the newest news, how many players have no
current news, and every record with the reason it was or was not used. An error
in the file stops the advice, so that news is never dropped without a word.

To compare a season workbook with the ledger, use
`tennis_pool.ledger.reconcile_workbook`. It lists each difference and counts
missing cells as unavailable. It makes no parity claim.

## Export

- **Commissioner sheet.** `tennis_pool.submission.review_submission` checks
  the five pairs against the ledger, the draw and the template's own formulas.
  `export_submission` then writes a new owner-only file. It refuses to
  overwrite, changes only the pick indices, and never sends anything. You send
  the file yourself, then record it with `submitted_record`. Only the
  commissioner's `Accepted` record debits banks and uses. See
  [Submission Export](modules.md#submission-export).
- **Recommendation history.** `history/snapshots.jsonl` is the record of every
  refresh. Copy it as is; editing a line breaks the hash chain and the app
  then refuses the file (`history_tampered`).
- The dashboard itself never exports or submits anything.

## Migration

### 1. Freeze the legacy data

Before using the new tool on real inputs, archive the legacy data read-only,
with checksums. Keep the archive outside the repository; it holds private
workbooks.

Run the freeze only while no legacy command is running, and start none until
it prints `Archived to`. `pool.merge_research` replaces `information.json` and
`form_overrides.json` one after the other, so a freeze running at the same
time could archive one file from before a merge and one from after it, and the
checks below would accept that mix.

```bash
ARCHIVE=~/tennis-pool-legacy/$(date +%Y-%m-%dT%H%M%S)
mkdir -p ~/tennis-pool-legacy &&
  mkdir -m 700 "$ARCHIVE" &&
  cp -RLp pool_optimizer/data "$ARCHIVE/data" &&
  diff -rq pool_optimizer/data "$ARCHIVE/data" &&
  (cd "$ARCHIVE" && set -o pipefail && find data -type f -print0 | sort -z | xargs -0 shasum -a 256 > SHA256SUMS) &&
  (cd "$ARCHIVE" && shasum -a 256 -c --quiet SHA256SUMS) &&
  chmod -R go-rwx "$ARCHIVE" &&
  chmod -R a-w "$ARCHIVE" &&
  echo "Archived to $ARCHIVE"
```

Each run gets its own timestamped folder, and the second `mkdir` refuses one
that already exists. The chain stops at the first failure, before the archive
is sealed. `cp -L` copies the file a symlink points to, so a linked workbook
is archived and checksummed, and a broken link makes `cp` fail. An unreadable
file also makes `cp` fail, a missing or changed copy makes
`diff` fail, and `pipefail` makes a `find` or `sort` error fail the manifest
step. If it does not print `Archived to`:

- If it stopped at either `mkdir` (for example `File exists` or
  `Permission denied`), this run created nothing. A folder that already exists
  is an earlier archive: leave it alone. Fix the cause and run the command
  again.
- If both `mkdir` steps succeeded and a later step failed, this run created
  the folder and did not finish. A failure during sealing can leave part of it
  read-only, so restore owner write permission before deleting it, then run
  the command again:

  ```bash
  chmod -R u+w "$ARCHIVE" && rm -rf "$ARCHIVE"
  ```

Check an archive at any time:

```bash
(cd ~/tennis-pool-legacy/<timestamp> && shasum -a 256 -c SHA256SUMS)
```

Take the first archive before the owner migration in #78 rewrites
`pool_optimizer/data/`, so the original files stay available.

Parity checks read from this archive. Nothing in the new tool writes to it or
to `pool_optimizer/data/`. The legacy writers keep updating
`pool_optimizer/data/information.json` for live picks; take a new
archive before each parity run so the comparison has a fixed input.

### 2. Run in shadow

Build `registry.json`, `events.json` and `season.json` from reviewed records,
then run the new tool beside the legacy one for the same events. Decide picks
with the legacy tool. Record differences in scores, banks, uses and standings.

### 3. Check the private workbooks

One command compares the finished workbooks with this code (#76). Run it only
with the owner's permission, on workbooks kept outside Git:

```bash
uv run --locked --extra excel python -m tennis_pool.parity --events <workbook folder> --season <season workbook> --out ~/parity-check --allow-provisional
```

- The event workbooks must be named `NN - <Event>.xlsm`, where `NN` is the
  event's place in the season (01 to 13). The command never changes a workbook.
- It counts every player listed on each event's results sheet and compares each
  one with `score_tournament`. The first eleven events should give 564.
- It rebuilds each entry's season from the season workbook's event sheets (five
  picks, their substitutes and the spreadsheet flag), scores it here, and
  compares it with the workbook's banks, uses, bonus and totals.
- `missing_values` counts required rows or values the workbook does not give.
  The season cannot pass while there are any.
- `notes` counts where the sheets go against a pool rule we assumed, such as a
  substitute from another seed band. These are evidence for #75, not failures.
- The printed result is safe to share: counts, digests, fixed codes and
  pass/fail. `details.json` in the `--out` folder has real names. Keep it
  private and never commit it. The folder must be new and outside any repository.
- It exits with 0 when everything matches, 1 when something differs, and 2 when
  it refuses to run. Without `--allow-provisional` it refuses, because the
  commissioner has not confirmed the rules.

A difference can be a bug here, a mistake in the workbook, or a pool rule we
read wrong. Explain each one before changing code. The draw sheet does not mark
walkovers, so a walkover can show up as a points difference. Picks drawn at
random look like submitted ones, so the check cannot test the random-pick rules.

Result on the full 2026 season (2027-01-01, provisional rules): all 564
documented comparisons match, and so do the 98 from the last two events. All 77
entries and 974 entry-events went through the ledger. Of 28,212 season
comparisons, one differs: a misspelled name in a list typed by hand in the
workbook, where the count beside it is right. Seven required values are missing:
the workbook's use summary has no line for seven unseeded players, each picked
once. Both are gaps in the workbook, so the command exits with 1. The workbook
set's digest starts with `54e4c6de953b`.

### 4. Cut over only when parity is confirmed

Keep the legacy data read-only and the legacy tool usable until all of these
hold:

- **Met.** Scoring parity: every player-event score in the authorized workbooks
  matches `tennis_pool.scoring` (#76).
- **Met.** Summary parity: `reconcile_workbook` reports no unexplained difference
  on the real season (#76). The differences left are gaps in the workbook,
  explained in step 3.
- **Not met.** The commissioner has confirmed the provisional rule decisions, so
  strict mode passes (#75). Until then the new tool can only advise on assumed
  rules. That is the pool owner's choice, not a confirmation.
- **Met on the owner's computer.** The confirmed model is
  [released](#release-the-model) and the app runs with `--released-model` (#96).
  Without one, the new tool cannot recommend.

So do not cut over yet: keep running in shadow as in step 2.

Record each confirmation on its issue before relying on the new tool for a
real sheet.

## Rollback

The new tool keeps its state in the pool directory and leaves legacy files
alone, so rollback does not need a data restore:

1. Stop the local app (Ctrl+C in its terminal).
2. Go back to the legacy commands in `pool_optimizer/README.md`. They read
   `pool_optimizer/data/` as before, once that data is migrated (#78).
3. To return to earlier code, check out the last known-good commit and
   reinstall from its lock:

   ```bash
   git switch --detach <known-good commit>
   uv sync --locked --python 3.13 --all-extras --group dev
   ```

4. If a legacy file was damaged, verify the archive with `shasum -c`, copy
   the file back into `pool_optimizer/data/`, and give the copy write
   permission again (`chmod u+w`), since archive files are read-only.

Keep the pool directory, including `history/snapshots.jsonl`, when rolling
back. It is append-only evidence of what each refresh saw, and a later
cutover can resume from it.
