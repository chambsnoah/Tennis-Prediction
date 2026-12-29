# Historical ATP Source Policy

Current version: policy **2026-12-25.2**, recorded on **2026-12-25** under [issue #115](https://github.com/chambsnoah/Tennis-Prediction/issues/115). Earlier versions: 2026-12-25.1 ([#97](https://github.com/chambsnoah/Tennis-Prediction/issues/97)), 2026-12-15.1 ([#77](https://github.com/chambsnoah/Tennis-Prediction/issues/77)), 2026-12-14.1 and 2026-12-11.1 ([#10](https://github.com/chambsnoah/Tennis-Prediction/issues/10)), 2026-12-10.2 and 2026-12-10.1 ([#62](https://github.com/chambsnoah/Tennis-Prediction/issues/62)), 2026-10-07.1 and 2026-10-20.1 ([#9](https://github.com/chambsnoah/Tennis-Prediction/issues/9)), 2026-11-27.1 ([#49](https://github.com/chambsnoah/Tennis-Prediction/issues/49)). Future ingestion: [#10](https://github.com/chambsnoah/Tennis-Prediction/issues/10).
This is source research and project policy, **not legal advice or permission approval**.
Machine-readable companion: [`historical_source_policy.json`](historical_source_policy.json). Both files carry the same policy version, and its `history` lists every version. `tennis_api.source_policy.evaluate_gates` derives restricted-action permission from that record's evidence alone; offline tests check that both files agree and that no selection or free-access claim unlocks a gate.

## Decision 2026-12-10: English Wikipedia Now, Sackmann Later

The owner's instruction was "lets just use wikipedia for now". The project now selects **English Wikipedia ATP tour-level men's singles draw articles** (source id `enwiki_atp_singles_draws`) as the interim historical source. JeffSackmann/tennis_atp moves to `deferred_sources` as a later candidate. Its record and gates are kept exactly as 2026-11-27.1 left them. The evidence behind the choice is in [`HISTORICAL_SOURCE_COMPARISON.md`](HISTORICAL_SOURCE_COMPARISON.md), read on 2026-12-10 (E1 to E8 there).

- **Licence and terms.** Wikipedia text is licensed under CC BY-SA 4.0 (`CC-BY-SA-4.0`, [legal code](https://creativecommons.org/licenses/by-sa/4.0/legalcode.en)), and the [Wikimedia Terms of Use](https://foundation.wikimedia.org/wiki/Policy:Terms_of_Use) apply. The licence has no NonCommercial condition and states no wagering or prize restriction, so it covers caching, private model training and use in a pool with entry fees. Both were read on 2026-12-10.
- **Pinning.** The source is pinned to one dated dump, written `enwiki-YYYYMMDD`. Since policy 2026-12-14.1 the pinned dump is `enwiki-20261201` (see [Licence Grant 2026-12-14](#licence-grant-2026-12-14)). Each article used must also be recorded by page id and `oldid`. An earlier version of this line said this kind of dump was being retired. It is not: see [Dump retirement, checked 2026-12-29](#dump-retirement-checked-2026-12-29).
- **Licence grant.** A Wikimedia dump needs no rights-holder approval. Instead the owner records a licence grant for the pinned dump. The grant recorded on 2026-12-14 covers `automated_ingestion` and `paid_prize_pool_use`. `publication` is withheld because it is unresolved whether a shared model or report counts as Adapted Material under ShareAlike. Models, reports and derived datasets stay private until that is reviewed.
- **Attribution.** Anything shared later must credit Wikipedia contributors, link each article revision and the licence, and say what was changed. Shared adaptations carry CC BY-SA.
- **Splits.** Unchanged: training 2000-2022, validation 2023-2024, holdout 2025, shadow 2026.
- **Feature scope (predeclared).** Results only. Models may use winners and losers, set scores, match status, rounds, event dates and surfaces, and seeds as published. Serve and return statistics and rankings are excluded because the draws do not carry them. Adding a field needs a new policy version before model development.
- **Match timing (predeclared).** Draws carry no per-match date. Matches are ordered by event start date, then round, and no timestamp is invented. The feature cutoff stays `prior_event_until_timing_verified`, so features for an event use earlier events only. Since policy 2026-12-11.1 the evaluation path implements this: `prepare()` attaches the event's start date to an undated match instead of quarantining it, and a record that states a different start date is quarantined as `event_start_date_differs_from_event`. Since policy 2026-12-15.1 an event's schedule facts are available the day before it starts and its results the day after it ends (see [Event Availability 2026-12-15](#event-availability-2026-12-15)).
- **Results.** A retirement keeps the `retired` status, which Elo rates and the harness scores according to its configuration. A walkover keeps the `walkover` status and is neither rated nor scored. A bye is not a match. A score that cannot be parsed is quarantined.
- **Draw inclusion.** Main-draw singles of the Grand Slams, the Tour Finals, Masters 1000 and ATP 500 and 250 events (with their pre-2009 equivalents), and the Olympics. Qualifying, Challenger, Futures, doubles and team-event draws are **excluded**.

| Gate | Status on 2026-12-14 | Unblocks when |
| --- | --- | --- |
| `source_access_and_pinned_revision` | Complete on 2026-12-14: `enwiki-20261201` pinned, access verified. | An `enwiki-YYYYMMDD` dump is chosen, its directory on dumps.wikimedia.org is recorded as `dump_evidence`, and access is verified. |
| `current_terms_and_license_scope` | Complete for private use: licence and Terms of Use read 2026-12-10. | Reviewed again before any publication; the ShareAlike question stays open. |
| `license_grant` | Complete on 2026-12-14: owner grant for `automated_ingestion` and `paid_prize_pool_use`; `publication` withheld. | The owner records a grant naming the source id, the dump and each action. |
| `coverage_quality_audit` | Not started; unblocked by the licence grant. | Measure seasons, events, draws per event, score parsing and quarantine counts. Per-tournament completeness is unknown. |
| `evaluation_splits` | Preserved: 2000-2022 / 2023-2024 / 2025 / 2026 shadow. | Unchanged; any revision is predeclared before modelling. |
| `feature_scope_and_timing_revision` | Predeclared on 2026-12-10: results only, event and round ordering. | Kept as declared; changes need a new policy version before model development. |
| `workbook_privacy_audit` | Not started; needs an authorized private audit. | Separately authorized; synthetic-only fixtures meanwhile. |
| `policy_consistency` | Complete: this Markdown and the JSON agree, enforced by tests. | Kept current on each policy version. |
| `real_data_ingestion_notice` | Open since 2026-12-14 for the pinned dump only. | The dump is pinned and the licence grant is recorded, so `evaluate_gates` allows both ingestion and prize-pool use. |

`evaluate_gates` now understands this source kind. For a `wikimedia_dump` source it needs verified access to one `enwiki-YYYYMMDD` dump, verified terms, a licence listed in its own table whose legal code was read, evidence naming that dump's directory, and a licence grant recorded by the owner for the source id, the dump and the action. The table lists only CC BY-SA 4.0, so a NonCommercial licence can never back a grant. A rights-holder approval does not stand in for a licence grant, and a licence grant does not unlock a GitHub source. With the committed record (since policy 2026-12-14.1), `automated_ingestion` and `paid_prize_pool_use` are allowed for `enwiki-20261201` and `publication` stays blocked.

## Live Draw Pages 2026-12-25

Policy **2026-12-25.2** ([#115](https://github.com/chambsnoah/Tennis-Prediction/issues/115)) lets one command read live draw pages, to list matches before they are played. It changes no source, pinned dump, split, feature scope, match timing or earlier grant.

- **Decision.** The owner approved reading English Wikipedia's live men's singles main-draw pages before each round, and the policy change this needs. They chose to identify the tool by the project's public GitHub page, not an email address, and to type one start time per round. The record is `monitoring_draws` in the JSON.
- **What it admits.** The text of a men's singles main-draw article, read through `https://en.wikipedia.org/w/api.php`. For the players that article links, only the page number, title, redirect, latest revision number and whether the page has the tennis biography infobox. No other article's text is read.
- **What it does not admit.** Taking results from live pages, training, tuning, model selection and the holdout. Results still come from the monthly dumps. `publication` stays withheld, so the lists stay private.
- **How it is enforced.** `source_policy.require_live_draws` checks the record, the licence and the terms before the first request. Only `web_interface.draw_list` uses it, and the dataset gates do not read this record, so no other command can use live pages.
- **Terms, read on 2026-12-25.** The [Terms of Use](https://foundation.wikimedia.org/wiki/Policy:Terms_of_Use) and [API guidelines](https://foundation.wikimedia.org/wiki/Policy:Wikimedia_Foundation_API_Usage_Guidelines) allow automated reads that do not burden the service. The text has the same CC BY-SA 4.0 licence as the dumps. The [API etiquette](https://www.mediawiki.org/wiki/API:Etiquette) asks for one request at a time and `maxlag`. The [User-Agent policy](https://foundation.wikimedia.org/wiki/Policy:Wikimedia_Foundation_User-Agent_Policy) accepts a website as contact. The [rate limit](https://www.mediawiki.org/wiki/Wikimedia_APIs/Rate_limits) for such a tool is 200 requests a minute; one list needs about two to five.

## Monitoring Results 2026-12-25

Policy **2026-12-25.1** ([#97](https://github.com/chambsnoah/Tennis-Prediction/issues/97)) lets newer dumps supply the results that measure the released model. It changes no source, pinned dump, split, feature scope, match timing or earlier grant.

- **Decision.** Asked where new results should come from, the owner chose newer monthly English Wikipedia dumps, told that this choice approves the policy update it needs. They also chose to monitor every men's singles main-draw match the source covers, not only the pool's events. The record is `monitoring_results` in the JSON.
- **What it admits.** Any `enwiki-YYYYMM01` dump newer than the pinned `enwiki-20261201`, for `automated_ingestion` and `paid_prize_pool_use`, once that dump exists. The licence, terms, attribution and draw-inclusion rules are the same. `publication` stays withheld, so results, metrics and reports stay private.
- **What it does not admit.** Training, tuning, model selection and the holdout keep reading `enwiki-20261201` only. The dataset gate refuses a newer dump there. Another wiki, a mid-month dump, live Wikipedia pages and any other source stay refused as a source of results. ([Live draw pages](#live-draw-pages-2026-12-25) may only list matches before they are played.)
- **How it is enforced.** `source_policy.monitoring_policy` swaps the one newer dump into a copy of this policy and runs the same `evaluate_gates` on it. Only `fetch_enwiki --monitoring-dump` and `web_interface.monitoring_run` use it. The dump's directory follows from its date, and the downloader checks its published checksum; no one records each dump by hand.
- **Terms and schedule, re-read on 2026-12-25.** The [Terms of Use](https://foundation.wikimedia.org/wiki/Policy:Terms_of_Use) and [dump licence page](https://dumps.wikimedia.org/legal.html) still allow this use under CC BY-SA 4.0. [Dumps are monthly](https://meta.wikimedia.org/wiki/Data_dumps); the December one was complete on the 13th.
- **Dump format.** An earlier version of this line said Wikimedia retires this dump format in January 2027. It does not: see [Dump retirement, checked 2026-12-29](#dump-retirement-checked-2026-12-29).
- **Policy version and the holdout.** A holdout registration names the policy version it was made under. Checking or releasing from the recorded 2025 holdout therefore needs the code version it ran on, as the release steps already say. The model already released, and `rollback`, are not affected.

## Dump Retirement, Checked 2026-12-29

This corrects earlier notes ([#118](https://github.com/chambsnoah/Tennis-Prediction/issues/118)). It changes no rule, so the policy version stays the same.

- **Our dump is not being retired.** Wikimedia's [retirement page](https://wikitech.wikimedia.org/wiki/Legacy_content_dumps_sunset) lists six dumps that stop after January 2027: two forms each of `pages-meta-current`, `pages-meta-history` and `stub-meta-history`. We read `pages-articles-multistream`, which is not on the list. The page says there are no plans to change the dumps it does not list. The [dump page for 2026-12-01](https://dumps.wikimedia.org/enwiki/20261201/) marks only those six as retiring.
- **Still unknown.** `enwiki-20270101` did not exist on 2026-12-29. In January, check that `https://dumps.wikimedia.org/enwiki/20270101/` appears and shows the multistream file as done.
- **If our dump is ever retired.** The [replacement](https://wikitech.wikimedia.org/wiki/MediaWiki_Content_File_Exports) has the same licence and XML format, but another address. Its listing shows no index for reading single articles, so whole files may be needed: 20 files, about 47 GB, for December 2026. Using it needs the owner's decision, a new policy version and a code change.
- **JSON note.** `retrieval.dump_format_notice` still has the old wording. No code reads it. It can be corrected with the next policy version.

## Event Availability 2026-12-15

Policy **2026-12-15.1** ([#77](https://github.com/chambsnoah/Tennis-Prediction/issues/77)) records when an event record becomes available. It changes no source, gate, split, feature scope, licence grant or match ordering.

- **The problem.** The #10 adapter gave an event record the same availability as its results: 00:00 UTC the day after the event ends. The harness predicts an event at its UTC start and needs the event record (surface, level, format, round count) available before then. So every evaluation target was rejected, and no training row could be built either.
- **Decision.** Asked when an event's schedule facts become known, the owner chose "Day before start (Recommended)". An event record (week, surface, level, draw size and so its rounds, best-of) is available at 00:00 UTC on its start date minus one day. Match results stay available at 00:00 UTC on the day after the event ends, so no result reaches a prediction for its own event. This is recorded as `match_timing.event_availability`.
- **Evidence.** None from the dump: a 2026 snapshot cannot show when a past schedule was announced (`proven_by_dump: false`). The basis is the owner's decision that tour schedules and draws are published before play.
- **Effect.** Only event provenance changes, so manifest `raw-a1d99df2c77e3745` still gives 1,717 events, 71,004 matches, 1,667 players and 218 quarantined results, but its dataset digest is now `1b901fba0b7fe77e097cf8a6b02a7830a7d885d0a6363f58df17b1ec959654fa` (it was `671a467966dd69bf657d264b31cabcf9a3a66aa3154ea08dd3de0a8aadab8684`). Every validation match can now be predicted.
- **Draw sizes counted from results ([#99](https://github.com/chambsnoah/Tennis-Prediction/issues/99)).** The decision covers schedule facts announced before play. When a schedule row gives no draw size, the adapter counts the players in the completed draw, so the size, round count and end date come from the results. Such an event record now becomes available with its results, at 00:00 UTC the day after the event ends: it is never a prediction target or a training row, and its results still count as history once released. This makes those records later, never earlier, than the decision allows, so the JSON is unchanged. Manifest `raw-a1d99df2c77e3745` has 343 such events, all starting before 2023 (training seasons). It still gives 1,717 events, 71,004 matches, 1,667 players and 218 quarantined results, and its dataset digest is now `1cea470aba062ae0b80937e7527abb90721ff0c3c6173c2871ed63e2acb282ea`.

## Licence Grant 2026-12-14

Policy **2026-12-14.1** ([#10](https://github.com/chambsnoah/Tennis-Prediction/issues/10)) pins the dump and records the owner's licence grant. It changes no source, split, feature scope or match timing.

- **Dump pinned.** The owner chose `enwiki-20261201`, the newest complete English Wikipedia dump. Its directory, `https://dumps.wikimedia.org/enwiki/20261201/`, is recorded as `dump_evidence`. On 2026-12-14 the directory, the multistream article file, its page index and the `sha1sums` file all answered HTTP 200 with byte ranges supported, and `dumpstatus.json` reported the multistream article job as done. An earlier version of this line said this kind of dump was being retired. It is not: see [Dump retirement, checked 2026-12-29](#dump-retirement-checked-2026-12-29).
- **Licence grant.** Asked whether they grant use of the pinned dump under CC BY-SA 4.0 for `automated_ingestion` and `paid_prize_pool_use`, with `publication` withheld, the owner answered "Yes, I grant it". The grant names the source id, the dump, the licence and both actions. `publication` stays withheld until the ShareAlike scope for shared models and reports is reviewed, so models, reports and derived datasets stay private. Attribution rules above still apply to anything shared later.
- **Fetch strategy.** The owner chose to read the multistream page index and then only the compressed streams that hold included draw articles, instead of the whole 27 GB article file. Each article is still stored as its own raw file with its page id and `oldid`.
- **What this allows.** `evaluate_gates` now allows `automated_ingestion` and `paid_prize_pool_use` for this dump and no other. A later dump needs a new policy version and a new grant. (Policy 2026-12-25.1 gives one for [monitoring results](#monitoring-results-2026-12-25) only.)

## Re-evaluation Noted: 2026-12-10 (policy 2026-12-10.2)

The owner's instruction was "ill just go with wikipedia for now and reevaluate later". This version records that plan in `reevaluation`; it changes no gate, source or split.

- **Candidates.** The Matchstat Tennis API and OnCourt both claim tour-level history with match statistics, but publish no data licence; they wait on written vendor terms. BALLDONTLIE ATP publishes terms that allow commercial and gambling use, keeping data and model training, but its history depth is unconfirmed. tennis-data.co.uk waits on written permission, because its terms limit use to private individuals. Sackmann stays the deferred source. Evidence: the second review in [`HISTORICAL_SOURCE_COMPARISON.md`](HISTORICAL_SOURCE_COMPARISON.md) (E35 to E45). All of them stay `not_approved`.
- **Triggers.** Re-evaluate when written vendor terms arrive, when the Wikipedia coverage audit finds gaps, or when Sackmann's access and permission clear.
- **Owner steps.** Asking vendors for terms is a step for the owner. Ask about paid-entry prize-pool use, keeping a local copy after cancelling, model training and where the data comes from. Repository tooling sent nothing.
- **Training start.** The owner said a 2007 start would be acceptable if a source needs it. It is not adopted; the splits stay as above.

Any switch or addition still needs its own policy version with evidence and gates.

## Evaluation Path Implemented: 2026-12-11 (policy 2026-12-11.1)

This version records that the predeclared match timing is now implemented ([PR #85](https://github.com/chambsnoah/Tennis-Prediction/pull/85), #10). It changes no decision, gate, source, split or feature scope, and every restricted action stays blocked.

- **Undated matches.** `prepare()` no longer quarantines a match without a play time as `unknown_match_time`. It attaches the event's start date, which is never treated as a play time. A record stating a different start date is quarantined as `event_start_date_differs_from_event`.
- **Order.** `prepare()` still sorts accepted results by release time, which governs when a result may be known. Played order is separate: `played_position()` orders results by event start date, then round. Elo rates each (start date, round) as one simultaneous group. The feature store and the harness history use the same order, and no timestamp is invented. The `PredictionContext` history check is a cutoff test, not an ordering: it admits an undated result only when its event start is before the cutoff, without comparing rounds. Same-event results stay out of features because the harness keeps the prior-event cutoff.
- **Owner check.** Rest days and the form and workload windows count an undated result from its event start date. That is a modelling default the owner can change.

## Deferred Source: JeffSackmann/tennis_atp

Everything below records the Sackmann review as of policy 2026-11-27.1. It still applies to that source if it becomes available again.

### Decision And Evidence Status

- The project owner selected **JeffSackmann/tennis_atp** for multi-year ATP singles on **2026-10-20**. This replaces the provisional candidate decision, not the access, verified version/license, quality review, or required use-case permission gates. Selecting a source is not rights-holder approval.
- **Exact latest commit SHA: unavailable; record `null`, not a fabricated pin.** GitHub repository metadata and commit endpoints returned HTTP 404 on 2026-10-20 and again on 2026-11-27 [S1].
- **Pinned upstream README and repository license: not verified; record `null`.** The README and license API endpoints and the raw `master`/`main` README and LICENSE URLs all returned HTTP 404 on 2026-11-27 [S1]. No immutable README or license URL can honestly be supplied yet.
- A 404 establishes only failed public access during review, not whether the repository was deleted, renamed, made private, or temporarily inaccessible [S1].
- Automated ingestion, paid-prize-pool decision support, and publication/redistribution **remain blocked**. Public accessibility, attribution, private operation, and this recommendation do not constitute approval.
- Issue #9 is not fully resolved: source access, exact revision, applicable license, and required permission remain external blockers. Do not unblock #10's real-data retrieval on this document alone.

### Selection And Access Update: 2026-10-20

The owner's instruction was "lets go with the jeff sackmann source, is it free?"
The same-day checks returned HTTP 404 for the repository metadata, latest-commit
list, and both `master` and `main` README URLs in S1. These failures do not
establish why access failed or verify a source revision or license. No dataset,
live provider API, or commissioner workbook was accessed.

S2 was accessible again and explicitly announces that the databases are "free
for anyone who wants to use them." That establishes a **2015 free-access
announcement**, not a verified current price, unrestricted license, or permission
for paid-prize-pool use. The machine-readable cost status records that limitation;
all three action gates remain false and the permission approval list stays empty.
S3-S5 were not re-reviewed in this update; their findings below retain the initial
review date. Historical partitions and the synthetic-only workbook policy are
unchanged.

### Access Re-check And Gate Status: 2026-11-27

Issue #49 repeated the read-only access check on **2026-11-27** (18:06 UTC). Only
metadata, commit-list, README and LICENSE endpoints were requested; no data file,
archive or clone was fetched. Every request returned **HTTP 404**:

- authenticated GitHub REST `repos/JeffSackmann/tennis_atp`, `.../commits?per_page=1`, `.../readme` and `.../license`;
- the same repository metadata request without authentication, and the repository web page;
- raw `README.md` and `LICENSE` on both `master` and `main` (HEAD requests).

The owner account `JeffSackmann` still resolves (HTTP 200). Its public repository
listing contains one repository, `tennis_MatchChartingProject`, a different
dataset. A GitHub rename would normally redirect the old API path; none did. The
cause remains unknown: the repository may have been deleted, made private or
moved elsewhere. Match Charting Project data, forks and mirrors are **not**
substitutes for the selected source and were not inspected.

Because no repository, README or license was reachable, the current terms, the
permitted-use scope, attribution wording, caching/retention and redistribution
rules remain **unverified**. The conditional CC BY-NC-SA 4.0 analysis below still
describes risks only; it does not establish the applicable license.

**Step for the project owner.** Permission for the paid-prize-pool use has to come
from the rights holder(s), and only the owner can ask for it. The request should
cover where the maintained dataset now lives and its current terms, plus whether
private decision support for a pool with entry fees and prizes is permitted. It
should also cover local caching/retention, model training, derived outputs and any
redistribution. Keep the correspondence in restricted storage outside this
repository. Record only an opaque `restricted:` evidence reference with grant
date, scope, source revision and expiry. Repository tooling has sent no request.
The policy records `rights_holder_request.status = "not_evidenced"`.

| Sackmann gate | Status on 2026-11-27 | Unblocks when |
| --- | --- | --- |
| `source_access_and_pinned_revision` | Blocked, external: HTTP 404 on both checks. | Upstream is reachable and a full 40-character commit SHA plus README/LICENSE URLs at that SHA are recorded. |
| `current_terms_and_license_scope` | Blocked by source access. | Terms are read at the pinned revision and recorded with their URL. |
| `rights_holder_permission` | Blocked, external: no request or approval evidenced. | A dated rights-holder approval names each action and the revision, with restricted evidence. |
| `coverage_quality_audit` | Not started; needs permission. | Ingestion is permitted; then measure seasons, events, fields, missing statistics and date semantics. |
| `evaluation_splits` | Preserved: 2000-2022 / 2023-2024 / 2025 / 2026 shadow. | Unchanged; any revision is predeclared before modeling. |
| `workbook_privacy_audit` | Not started; needs an authorized private audit. | Separately authorized; synthetic-only fixtures meanwhile. |
| `policy_consistency` | Complete: this Markdown and the JSON agree, enforced by tests. | Kept current on each policy version. |
| `real_data_ingestion_notice` | Blocked: #10 real-data retrieval may **not** proceed. | Every source and permission gate above is satisfied. |

Actions that need no source permission are permitted: synthetic-only fixture
development and read-only public access re-checks of metadata, README and LICENSE
endpoints. `automated_ingestion`, `publication` and `paid_prize_pool_use` stay
false; `evaluate_gates` reports the same.

### Five Primary Sources

All sources below were initially checked on **2026-10-07**; the updates above identify the S1/S2 rechecks on **2026-10-20** and the S1 recheck on **2026-11-27**. Only GitHub public metadata/README and first-party informational/terms pages were requested. No historical dataset, repository archive, live provider API, or workbook was downloaded.

| ID | Primary source and exact URL | Review result |
| --- | --- | --- |
| S1 | [GitHub repository](https://github.com/JeffSackmann/tennis_atp); [repository metadata](https://api.github.com/repos/JeffSackmann/tennis_atp); [latest commits, no branch assumed](https://api.github.com/repos/JeffSackmann/tennis_atp/commits?per_page=1); [master commit](https://api.github.com/repos/JeffSackmann/tennis_atp/commits/master) | All returned HTTP 404; latest SHA/default branch unavailable. |
| S1 | [Upstream master README](https://raw.githubusercontent.com/JeffSackmann/tennis_atp/master/README.md); [main README](https://raw.githubusercontent.com/JeffSackmann/tennis_atp/main/README.md) | Both HTTP 404; these are attempted mutable URLs, **not pins**. |
| S1 | [README endpoint](https://api.github.com/repos/JeffSackmann/tennis_atp/readme); [license endpoint](https://api.github.com/repos/JeffSackmann/tennis_atp/license); raw `LICENSE` on `master`/`main` | All HTTP 404 on 2026-11-27; no license file or terms reachable. |
| S2 | [Jeff Sackmann's release announcement, 2015-03-24](https://www.tennisabstract.com/blog/2015/03/24/free-atp-and-wta-results-and-stats-databases/) | Available; historical publisher description, not a current coverage audit or verified license notice. |
| S3 | [Creative Commons BY-NC-SA 4.0 International legal code](https://creativecommons.org/licenses/by-nc-sa/4.0/legalcode.en) | Available; exact **4.0 International** terms examined, conditionally, not established as the candidate's current license. |
| S4 | [Tennis Abstract homepage](https://www.tennisabstract.com/) | Available; player analysis, stats/ratings/report links and a separate "Tennis data at GitHub" link; no bulk-reuse authorization established. |
| S5 | [ATP Tour Terms and Conditions](https://www.atptour.com/en/terms-and-conditions) | Available; sections 3.A, 7, 12 and 14 are relevant to copying, retrieval, use, accuracy and availability. |

### Availability And Statistics Caveats

- S2 advertised tour-level results back to 1968, player age/handedness/country/rank, match statistics from 1991 onward, linked biography/rankings, and separate qualifying, Challenger, Futures/Satellite coverage. "Present" means the announcement's **2015** context, not verified 2026 coverage.
- Those claims motivate the candidate, but do not establish complete 2000-2025 files, row counts, singles-only contents, current schema, exact match timestamps, or serve/return field completeness. None was measured here; current README caveats could not be examined [S1, S2].
- Future #10 must measure dates, outcomes, scores, surfaces, rankings and available serve/return components per season/event/field. Do not promise advanced statistics for every match or infer zero from missing statistics.
- Derive return metrics only from validated opponent-service components when available; document denominators, missingness and transformations. Treat winners/unforced errors, shot-level charts and website ratings as separate, unapproved additions, not assumed candidate columns.
- Verify whether dates represent tournament starts or individual matches before constructing features. Preserve date precision and unknown timing; never invent match-start/end timestamps. Prefer prior-tournament cutoffs when same-event chronology or publication time is unproven.
- The JSON's observed `date_precision` is `null` until verified; its separate `feature_cutoff_policy` is a conservative project rule, not a claim about upstream date semantics.
- Revised historical snapshots do not prove what information was available before a past match. Record availability provenance; quarantine unclear cases rather than leak later rankings/statistics backward. S3 section 5 and S5 section 12 disclaim accuracy warranties, not substitute for validation.

### Conditional License And Use-Case Gate

The following is an examination of **CC BY-NC-SA 4.0 International**, not confirmation that it applies to the unavailable repository [S1, S3]. Do not silently substitute another version.

- Sections 1(k) and 2(a)(1): NonCommercial means "not primarily intended for or directed towards commercial advantage or monetary compensation"; reproduction, sharing and adaptation grants are NonCommercial only. The condition applies to private reproduction too, not just selling or redistributing files [S3].
- Section 3(a): when sharing, retain supplied creator/copyright/license/disclaimer notices and source link; identify modifications and retain prior modification indications; link the license. Do not imply endorsement (section 2(a)(6)) [S3].
- Section 3(b): shared Adapted Material requires a CC license with the same elements at 4.0 or later, or a BY-NC-SA-compatible license. Sections 2(a)(5)(C) and 3(b)(3) prohibit additional downstream restrictions/effective technological measures that restrict licensed rights [S3].
- Section 4 covers extraction/reuse of all or substantial database contents for NonCommercial purposes and applicable adapted-database/share obligations. This is not a blanket finding that every model or aggregate is Adapted Material [S3].
- Sections 1(i), 2(b), 5 and 8: the grant extends only to rights the licensor can license; privacy/publicity and other rights are not generally cleared, warranties are disclaimed, and lawful exceptions are not removed [S3]. Do not infer underlying third-party permissions.
- **Paid-prize-pool optimization is commercially uncertain**: an unpaid/local tool intended to improve monetary winnings may still be directed toward monetary compensation. The definition does not decide this specific case; neither "private", "research" nor lack of a subscription establishes NonCommercial use [S3; project risk assessment].
- Obtain documented clarification/permission from the appropriate rights holder(s) for this concrete decision-support use, including entry fees/prizes, users, monetization, caching, training and outputs; obtain qualified legal review where needed. No permission request or approval is evidenced by this research.
- Before enabling ingestion or publication, verify immutable source/license evidence and the applicable permission record. Store agreements/correspondence in restricted storage; public policy may carry an opaque evidence reference and approval scope/date/expiry, never confidential terms.

### Attribution, Caching And Alternatives

- Proposed attribution after verification: "ATP tennis data compiled by Jeff Sackmann, JeffSackmann/tennis_atp, commit <verified SHA>, <verified license URL>; accessed <UTC date>; modifications: <cleaning/derived fields>." Preserve supplied notices/disclaimer and transformation history [S3 section 3(a)]. Placeholders are not usable attribution evidence.
- After permission, prefer an access-controlled, immutable private raw cache outside git/public artifacts, with license/provenance retained. This is project risk control, **not a private-use exemption** from NonCommercial or contractual conditions [S3 section 2(a)(1)].
- Do not commit, mirror, package or publish raw/cleaned data, database extracts, model artifacts or data-derived reports until their rights treatment and intended distribution are reviewed. ShareAlike is conditional on sharing qualifying adapted material; private caching is not automatically redistribution [S3 sections 1(l), 3, 4].
- **Tennis Abstract website:** useful human-readable analysis and reference links, but distinct from a versioned GitHub release. S4 does not establish website scraping, bulk caching or redistribution permission. Do not transfer a repository license to its pages, ratings or Match Charting Project; no historical pages were scraped.
- **Official ATP sources:** S5 section 3.A allows one personal NonCommercial printed copy and restricts other copying/modification/distribution. Section 7 prohibits systematic retrieval without express prior written permission, and restricts commercial/gambling/wagering uses likewise. Section 14 permits content/service discontinuation. These are not an approved bulk-history fallback; seek a separately scoped data agreement rather than scraping.

## Planned Coverage And Frozen Evaluation

These are **proposed project boundaries**, not measured upstream coverage or existing datasets.

| Partition | Seasons | Policy |
| --- | --- | --- |
| Training | 2000-2022 | Time-respecting development/training only. |
| Validation | 2023-2024 | Model selection and calibration with pre-match information cutoffs. |
| Frozen holdout | 2025 | Freeze eligible cohort and snapshot/digest before model selection; never tune on its outcomes. |
| Shadow only | 2026 | Separate monitoring cohort; only post-approval predictions recorded before outcomes, not retrospective predictions of already played matches. |

Target scope is ATP tour-level singles, 2000-2025, with the draw inclusion rules above (`included_events`, `excluded_draws`). Adding an excluded draw type needs a new versioned policy decision. Measured coverage is **unknown**, including 2025 completeness. If approval/measurement reveals gaps, report them and predeclare any revised cohort before modeling; never replace the holdout opportunistically. Existing 2023/2024 prediction outputs are regression fixtures, not historical training truth (#10).
Assign whole events by event-start season to keep year-crossing tournaments in one partition; quarantine ambiguous boundary records. Exclude shadow predictions from development and frozen evaluation.

## Future #10 Retrieval And Privacy

- Retrieval is allowed only from the pinned `enwiki-20261201` dump, never `latest`. Read only the singles draw articles of the included events from it. Record each article's page id and `oldid`. Identify the client with a descriptive User-Agent as the Wikimedia policy requires (E6), without personal details. For the deferred GitHub source the rule stays a **full 40-character commit SHA** with README and licence pinned at that SHA; a fork is not an approved replacement.
- Required manifest fields: source revision (the dump id), policy version, relative path, retrieved UTC time, SHA-256 of the raw bytes, byte count, terms reference, permission reference (the licence grant), page id and `oldid`. Keep observed file/header/schema/row counts, season/field missingness and temporal-precision audit separate from advertised/planned coverage.
- Cache verified bytes immutably; record deterministic transform/schema versions, selected files and resulting dataset digest. Quarantine duplicates, bad dates/scores/results, missing fields and drift with reasons. Preserve event-time precision and information-availability time; refresh only by an explicitly reviewed new manifest, never mutate a frozen holdout silently (#10).
- Commissioner workbook privacy is **not audited**: no workbook was opened. Do not commit original `.xlsm`, extracts, screenshots or "anonymized" copies containing real participants, contact details, picks, quotas, usage, payments, payouts, hidden sheets, comments, metadata, external links, VBA/macros or confidential permission evidence. Use wholly synthetic commissioner/participant IDs, picks and payments in independently constructed fixtures; inspect fixture metadata/macros/links before publication.
- Completion limits: actual coverage remains unknown until the coverage/quality audit runs on the pinned dump. No legal conclusion was reached beyond the owner's licence grant, and `publication` stays blocked. The private workbook audit stays blocked until authorization clears. Fail closed for anything the gates do not allow.
