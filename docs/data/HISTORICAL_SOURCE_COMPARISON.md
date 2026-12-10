# Historical ATP Source Comparison (issue #62)

Reviewed: **2026-12-10**. Scope: [issue #62](https://github.com/chambsnoah/Tennis-Prediction/issues/62), a follow-up to [#49](https://github.com/chambsnoah/Tennis-Prediction/issues/49).
This is project research, **not legal advice and not a policy decision**. When it was written the selected source was JeffSackmann/tennis_atp (policy `2026-11-27.1`). **Decision:** on 2026-12-10 the owner chose English Wikipedia for now and deferred Sackmann, recorded as policy `2026-12-10.1` in [`historical_source_policy.json`](historical_source_policy.json) and [`HISTORICAL_SOURCE_POLICY.md`](HISTORICAL_SOURCE_POLICY.md). The comparison below is unchanged from its 2026-12-10 review.

## Method

- Only public terms, licence, policy, documentation, pricing, catalogue (category, search, listing) and template-documentation pages were read. Every page was read on 2026-12-10. The evidence register at the end lists each URL and whether it loaded.
- No match data, dataset file, dump or archive was downloaded, sampled or cached. No API endpoint was called. No season or tournament article with results was opened. No account was created and no provider was contacted.
- **Unknown** means the reviewed pages did not establish the point. Items marked *(secondary)* come from search-engine snippets or third-party pages because the primary page refused automated reading. They are unverified leads, not evidence.
- Forks and mirrors of Sackmann's data, Tennis Abstract and the official ATP site are out of scope, as #62 requires. The ATP terms (section 7) bar systematic retrieval; see S5 in the policy.

Criteria come from #62. The frozen splits are train 2000-2022, validation 2023-2024, holdout 2025 and shadow 2026 (`evaluation` in the policy JSON).

## Comparison: historical sources for 2000-2025

| Criterion | A. English Wikipedia draw articles | B. Wikidata | C. RapidAPI hosts in `api_config.py` | D. tennis-data.co.uk | E. Sportradar Tennis API |
| --- | --- | --- | --- | --- | --- |
| Access | Public. Bulk channels are the monthly dumps, the MediaWiki API and Wikimedia Enterprise (free account: 50,000 on-demand requests and monthly snapshots) [E4-E9]. | Public; CC0 structured data [E15]. | **No current listing found** for `tennis-live-data`, `tennis-rankings` or `tennis-stats`. The `tennis-live-data` listing URL now shows "API not found"; an archive index records a snapshot of it dated 2026-05-19 [E16-E19]. | Every page returned HTTP 403 to automated reading [E24]. | Commercial contract; trials are for internal evaluation only [E28]. |
| Terms URL / licence | CC BY-SA 4.0 (most text also GFDL) [E1-E3]; Wikimedia Terms of Use, effective 2023-06-07 [E4]. | CC0 for main, Property, Lexeme and EntitySchema namespaces [E15]. | RapidAPI terms (updated 2026-05-13) leave data rights to each provider's listing terms [E20]. Provider terms: unknown. | Unknown (403). *(secondary)* Snippets say the data is free for private individuals, that the site keeps copyright in the files, and that commercial or AI/data-training use is excluded [E25]. | Master terms updated 2026-11-13 [E28]; non-betting master terms updated 2024-03-18 [E29]. |
| Commercial use | Allowed with attribution [E2, E4 §7]. | Allowed (CC0) [E15]. | Unknown. | Unknown; *(secondary)* excluded [E25]. | Licensed by order form; display only on the customer's authorised properties [E28]. |
| Wagering, betting or prize restriction | None stated in the licence or Terms of Use [E3, E4]. | None stated [E15]. | RapidAPI terms do not mention it [E20]; provider terms unknown. | Unknown. *(secondary)* Disclaimer says content is not betting advice [E25]. | Betting or gambling use needs express written approval; prediction markets need prior consent [E28]. Non-betting terms bar betting use [E29]. Prize-pool use: unknown, likely needs approval. |
| Caching and retention | Allowed; the licence has no retention limit. API etiquette asks clients to cache [E5]. | Allowed (CC0). | Not addressed by RapidAPI terms [E20]; provider terms unknown. | Unknown. | Data must be destroyed within 30 days of termination [E28]. Caching during a subscription: unknown. |
| Model training and derived outputs | Use that is not Shared carries no ShareAlike duty. Shared Adapted Material, including a shared database built from a substantial portion, must carry attribution and BY-SA [E3 §§1(a), 3(b), 4]. Whether a model or aggregate counts as Adapted Material: **unknown** (needs legal judgement). | No conditions (CC0). | Unknown. | Unknown; *(secondary)* data-training use excluded [E25]. | Customers may not train their own AI on Sportradar AI outputs [E28]. Training on match data: unknown. |
| Redistribution | Allowed with attribution, licence notice, change notice and BY-SA on adapted material [E2, E3]. | Allowed. | RapidAPI bars resale or mirroring of its Service [E20]; data: unknown. | Unknown. | Barred to third parties [E28]. |
| Coverage of 2000-2022 / 2023-2024 / 2025 | Category pages list a season article and season category for every year 2000-2025 [E10]. Stated page counts: 164 (2000), 158 (2012), 191 (2025); each has dozens of "– Singles" or "– Men's singles" draw articles [E11-E13]. **Per-tournament completeness: unknown.** | Models tournaments, editions and events with winners; the tennis project documents **no match item** [E14]. Match-level coverage: unknown, probably absent. | Unknown for every host. | Unknown. *(secondary)* ATP from 2000 onward [E25]. | Rolling window of about three seasons per competition; player history from 2007 [E26]. **Does not cover 2000-2022 through the API.** |
| Shadow 2026 | The 2026 category was not checked: unknown. The project guidelines say a draw is updated after each match finishes [E23]. | Unknown. | Unknown. | Unknown. | Current season covered [E26]. |
| Fields | Draw templates carry rounds, seeds, players and per-set scores. Tiebreaks, retirements and walkovers are formatting conventions, not fields. **No per-match date, rankings or serve/return statistics** in the draw. Surface and dates sit at tournament level and were not verified [E22, E23]. | Edition dates, surface, winner, prize money; event winner, seeds and participants [E14]. No scores. | Unknown (config endpoint paths may be invented). | Unknown. *(secondary)* Winner/loser names in "Last F." format, 57 variables [E25]. | Match start time, scores, point-by-point, serve statistics (aces, double faults, serve points won, break points), return winners and errors; surface per season [E26, E27]. Per-match rankings: unknown. |
| Date semantics | Per-match dates unknown. The evaluation harness quarantines every match without a match time (`unknown_match_time` in `tennis_api/evaluation/data.py`), so tournament-level dates alone leave the matches unusable. | Edition dates only. | Unknown. | Unknown. | Match start timestamps [E27]. |
| Version pinning and reproducibility | Each page revision has an `oldid` permalink, but templates render as they are now, so store wikitext per `oldid` or record the dump date [E6, E8]. Legacy dumps are being retired by January 2027; the replacement format is delayed [E7]. Retention of old dumps: unknown. | Revision IDs exist; a match-level dataset does not. | No data snapshots. API versions describe the interface. Rapid may delist an API at any time [E20, E21]. | Unknown. | No snapshot product found; docs advise customers to archive data before it leaves the window [E26]. |
| Cost | Free; Enterprise has paid tiers [E9]. | Free. | Unknown. | Unknown; *(secondary)* free [E25]. | Not public; order forms, annual increase of the greater of CPI or 5%, overage up to $100 per 1,000 calls [E28]. |
| Rate limits and access stability | No fixed read cap. Serial requests, a descriptive User-Agent with contact details and `maxlag` are required; crawling many articles is discouraged in favour of dumps [E5, E6, E8]. | Same infrastructure. | Listings appear to have disappeared during 2026 [E17]. | Automated reading refused (403) [E24]. | Contractual. |
| Update cadence | Draws are edited as matches finish [E23]; dumps are monthly in 2026 [E7]. | Unknown. | Unknown. | Unknown. | Real time during events [E27]. |

A DataHub dataset labelled CC-BY-4.0 cites the ATP site as its source and ends in 2017, so it was not considered further [E34]. No other openly licensed, non-Sackmann ATP results source for 2000-2025 was found.

## Comparison: prospective self-logging from 2026

Self-logging builds history only from 2026, which is the shadow season. It cannot supply 2000-2025.

| Publisher | Personal manual reading | Automated retrieval | Commercial, gambling or prize use | Storing | Fields shown |
| --- | --- | --- | --- | --- | --- |
| Wikipedia current-season articles | Allowed | Allowed within API etiquette and the User-Agent policy [E5, E6] | Allowed with attribution and BY-SA on shared adaptations [E2, E3] | Allowed | Rounds, seeds, scores [E22] |
| ESPN (Disney terms, updated 2024-05-24) | Personal, noncommercial use only [E30 §2(A)] | Prohibited, including building datasets [E30 §2(B)(x)] | Commercial use prohibited; gambling not mentioned [E30 §§2(B)(viii), 3(H)] | No reproduction right granted [E30 §2(B)(i)-(ii)] | Unknown |
| Flashscore (dated 2023-04-01) | Personal use only [E31 §2.2] | Prohibited, including scraping and database extraction [E31 §§2.9, 2.10] | Any commercial use prohibited [E31 §2.2] | Needs consent [E31 §§2.8, 2.9] | Unknown |
| Sofascore | Unknown: main terms text did not render [E32] | Unknown for the main site; the same company's Torneo terms bar scraping [E32] | Unknown | Unknown | Unknown |
| BBC Sport | Unknown: primary terms refused automated reading [E33] | *(secondary)* needs permission [E33] | *(secondary)* needs permission [E33] | Unknown | Unknown |

Results are facts, and a person who watches or reads a result and writes it down by hand may not be bound by a site's terms at all. Whether that holds for this use is a legal question this review does not answer.

## Recommendation (the owner chose Wikipedia on 2026-12-10)

This is a recommendation only. The owner decides under #62 criterion 3, and the decision must be recorded as a new policy version, including a decision to keep waiting on Sackmann.

1. **No single reviewed source covers 2000-2025 with the fields the model track uses.** Wikipedia (A) is the only candidate whose reviewed terms allow commercial use, caching and redistribution without a wagering restriction and which shows season pages for every year 2000-2025. Its draws lack per-match dates, rankings and serve/return statistics. Without match dates the current evaluation path quarantines every match. Sportradar (E) has the statistics but only a rolling three-season window and needs written approval for betting-type use. Wikidata (B) documents no match-level results, and its match-level coverage is unknown. The RapidAPI hosts (C) could not be found, and tennis-data.co.uk (D) could not be read.
2. **Adopting Wikipedia would require a predeclared revision.** The season splits can stay as frozen. The feature scope would change: serve/return statistics would be dropped, and rankings would be dropped or taken from a separately approved source. Taking them from a second source needs more than a Wikipedia extension of `evaluate_gates`. `EvaluationDataset` requires every record's provenance to name the single dataset source, and `require_data_permission` checks only the policy's one selected source. Both would have to accept and gate each approved source before a two-source dataset could be evaluated. That change, the inclusion rules for draw articles and the treatment of retirements and walkovers would have to be declared in the new policy version before any model development or holdout evaluation. Per-tournament completeness is unknown until an approved coverage audit measures it. The revision would also have to settle match timing: either find a permitted source of match dates, or declare a change to the evaluation path that orders undated matches safely without inventing timestamps. Until then `prepare()` keeps quarantining them as `unknown_match_time`.
3. **Recommended path.** Keep the Sackmann gates exactly as recorded. If the owner wants a path that does not depend on Sackmann's rights holder, the strongest candidate is English Wikipedia singles draw articles from a dated dump or Enterprise snapshot, with stored wikitext per `oldid`. Pair it with manual prospective logging of 2026 results from Wikipedia current-season pages for the shadow season. Do not use the RapidAPI hosts: their listings are gone and their terms are unknown. Do not use ESPN or Flashscore for automated logging: their terms bar it. Keep Sofascore and BBC Sport out of automated logging too until their terms are verified: Sofascore's main terms could not be read, and the BBC position comes only from secondary sources. Treat tennis-data.co.uk as unresolved until the owner reads its terms directly; the snippets suggest private, non-commercial use only.
4. **Reasons.** Wikipedia's CC BY-SA 4.0 grant has no NonCommercial condition, which removes the paid-prize-pool question that blocks Sackmann's probable CC BY-NC-SA licence. The remaining open question is whether a shared model or report would be Adapted Material under ShareAlike. Keeping models and reports private avoids that question, because ShareAlike applies only when adapted material is Shared [E3 §3(b)].

### Owner steps before a Wikipedia switch

- Decide whether to switch, combine or keep waiting, and record it as a new policy version in both policy files.
- If switching, extend `evaluate_gates` for a non-GitHub source before any retrieval. Today it accepts README and licence evidence only from a GitHub repository at a 40-character commit, so a Wikipedia source stays blocked whatever is recorded. The extension needs a pinned-evidence form for a dump date or `oldid` set and a licence-based grant in place of a rights-holder approval. It belongs in the same change as the new policy version.
- Get legal advice on ShareAlike for models, aggregates and published reports if any of them will be shared.
- Read the Wikimedia Enterprise terms before choosing it over the public dumps. Only its pricing page was reviewed here [E9].

## Gate check for a newly chosen source (#62 criterion 4)

`tennis_api.source_policy.evaluate_gates` stays fail-closed for any source whose own evidence is not recorded:

- A policy whose `source` block names a new id with no access, revision, terms, pinned README/LICENSE or approval is blocked for every restricted action, even when the owner selected it, a free-access claim is recorded and `allowed_actions` are declared true. `tests/test_source_policy_gates.py::test_a_newly_chosen_source_is_blocked_until_its_own_evidence_is_recorded` proves this for Wikipedia, RapidAPI, self-logging and unknown ids.
- An approval now has to name the source's `source_id`. Before this change an approval was bound only to a revision, so a fork at the same commit could have reused another source's approval. `test_another_sources_approval_never_carries_over` and `test_a_source_without_an_id_matches_no_approval` cover this.
- A non-GitHub source cannot pass the pinned-evidence checks at all, so it stays blocked until the evaluator is extended under a new policy version.

This review recorded no policy version and approved no source. Policy `2026-12-10.1` later selected Wikipedia, extended `evaluate_gates` for a pinned Wikimedia dump with a licence grant, and still allows nothing until a dump is pinned and the grant is recorded.

## Evidence register (all read 2026-12-10)

| ID | URL | Status |
| --- | --- | --- |
| E1 | https://en.wikipedia.org/wiki/Wikipedia:Copyrights | Loaded |
| E2 | https://en.wikipedia.org/wiki/Wikipedia:Reusing_Wikipedia_content | Loaded |
| E3 | https://creativecommons.org/licenses/by-sa/4.0/legalcode.en | Loaded |
| E4 | https://foundation.wikimedia.org/wiki/Policy:Terms_of_Use | Loaded (page last edited 2026-10-25) |
| E5 | https://www.mediawiki.org/wiki/API:Etiquette | Loaded |
| E6 | https://foundation.wikimedia.org/wiki/Policy:Wikimedia_Foundation_User-Agent_Policy | Loaded |
| E7 | https://meta.wikimedia.org/wiki/Data_dumps | Loaded |
| E8 | https://en.wikipedia.org/wiki/Wikipedia:Database_download ; https://en.wikipedia.org/wiki/Help:Permanent_link ; https://dumps.wikimedia.org/legal.html | Loaded |
| E9 | https://enterprise.wikimedia.com/pricing/ | Loaded (terms not read) |
| E10 | https://en.wikipedia.org/wiki/Category:ATP_Tour_seasons | Loaded |
| E11 | https://en.wikipedia.org/wiki/Category:2000_ATP_Tour | Loaded (counts approximate) |
| E12 | https://en.wikipedia.org/wiki/Category:2012_ATP_World_Tour | Loaded (counts approximate) |
| E13 | https://en.wikipedia.org/wiki/Category:2025_ATP_Tour | Loaded (counts approximate) |
| E14 | https://www.wikidata.org/wiki/Wikidata:WikiProject_Tennis ; https://www.wikidata.org/wiki/Wikidata:WikiProject_Tennis/Properties | Loaded |
| E15 | https://www.wikidata.org/wiki/Wikidata:Copyright | Loaded (last edited 2021-11-07) |
| E16 | https://rapidapi.com/search?term=tennis%20live%20data ; `?term=tennis` ; `?term=tennis%20rankings` ; `?term=tennis%20stats` | Rendered; no matching slug |
| E17 | https://rapidapi.com/sportcontentapi/api/tennis-live-data | Redirects to "API not found" (owner name in this URL was not confirmed by any page) |
| E18 | https://archive.org/wayback/available?url=rapidapi.com/sportcontentapi/api/tennis-live-data | Loaded; snapshot 2026-05-19 exists, not read |
| E19 | https://rapidapi.com/collection/tennis | Rendered; four APIs, none of the three hosts |
| E20 | https://rapidapi.com/page/terms (from https://rapidapi.com/terms/) | Rendered; last updated 2026-05-13 |
| E21 | https://docs.rapidapi.com/docs/versioning-your-api | Loaded (legacy, updated 2025-06-22) |
| E22 | https://en.wikipedia.org/wiki/Template:16TeamBracket-Tennis3 ; https://en.wikipedia.org/wiki/Template:16TeamBracket-Compact-Tennis5 | Loaded (documentation only) |
| E23 | https://en.wikipedia.org/wiki/Wikipedia:WikiProject_Tennis/Article_guidelines | Loaded |
| E24 | http://www.tennis-data.co.uk/ ; `/notes.txt` ; `/alldata.php` ; `/data.php` ; `/disclaimer.php` | HTTP 403 |
| E25 | Search-engine snippets of tennis-data.co.uk pages and a third-party R-package description | *(secondary)* unverified |
| E26 | https://developer.sportradar.com/tennis/docs/tennis-ig-historical-data ; https://developer.sportradar.com/tennis/docs/tennis-ig-data-coverage-tiers | Loaded |
| E27 | https://developer.sportradar.com/tennis/v2/reference/faq | Loaded |
| E28 | https://developer.sportradar.com/terms-and-conditions | Loaded; updated 2026-11-13 |
| E29 | https://developer.sportradar.com/sportradar-updates/page/master-terms-and-conditions-for-non-betting-services | Loaded; updated 2024-03-18 |
| E30 | https://disneytermsofuse.com/english/ | Loaded; updated 2024-05-24 |
| E31 | https://www.flashscore.com/terms-of-use/ | Loaded; dated 2023-04-01 |
| E32 | https://www.sofascore.com/terms-and-conditions (clause text absent) ; https://torneo.com/terms-of-service | Partly loaded |
| E33 | https://www.bbc.co.uk/usingthebbc/terms (refused) ; https://zuva.ai/blog/llm-breach-of-terms-of-use/ | *(secondary)* |
| E34 | https://datahub.io/core/atp-world-tour-tennis-data | Loaded (metadata only) |
