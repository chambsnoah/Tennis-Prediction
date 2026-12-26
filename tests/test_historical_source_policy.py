"""Offline regressions for the source decision, not tests of downloaded data."""

import json
from datetime import date
from pathlib import Path

import pytest


DATA_DIR = Path(__file__).resolve().parents[1] / "docs/data"
POLICY_PATH = DATA_DIR / "historical_source_policy.json"
MARKDOWN_PATH = DATA_DIR / "HISTORICAL_SOURCE_POLICY.md"


@pytest.fixture
def policy():
    return json.loads(POLICY_PATH.read_text(encoding="utf-8"))


@pytest.fixture
def deferred(policy):
    return next(
        item for item in policy["deferred_sources"] if item["id"] == "jeff_sackmann_tennis_atp"
    )


def test_owner_decision_selects_wikipedia_and_defers_sackmann(policy):
    assert policy["schema_version"] == 3
    assert policy["policy_version"] == "2026-12-25.2"
    assert policy["reviewed_on"] == "2026-12-10"
    decision = policy["decision"]
    assert decision["decided_by"] == "project_owner"
    assert decision["decided_on"] == "2026-12-10"
    assert decision["selected_source"] == policy["source"]["id"] == "enwiki_atp_singles_draws"
    assert decision["deferred_source"] == "jeff_sackmann_tennis_atp"
    assert decision["split_revision"] == "none_splits_unchanged"
    assert (DATA_DIR / Path(decision["basis"]).name).is_file()


def test_selected_source_is_the_pinned_wikipedia_dump(policy):
    source = policy["source"]
    assert source["kind"] == "wikimedia_dump"
    assert source["wiki"] == "enwiki"
    assert source["selection"] == "selected_interim_dump_pinned"
    assert source["selected_by"] == "project_owner"
    assert source["access_status"] == "verified_at_pinned_revision"
    assert source["revision"] == "enwiki-20261201"
    evidence = source["dump_evidence"]
    assert evidence["url"] == "https://dumps.wikimedia.org/enwiki/20261201/"
    assert evidence["retrieved_on"] == "2026-12-14"
    assert evidence["pinned_by"] == "project_owner"
    assert source["terms_url"] == "https://foundation.wikimedia.org/wiki/Policy:Terms_of_Use"
    assert source["terms_verified"] is True
    assert source["terms_reviewed_on"] == policy["reviewed_on"]
    assert source["license"] == "CC-BY-SA-4.0"
    assert source["license_evidence"] == {
        "url": source["license_url"], "retrieved_on": "2026-12-10",
    }
    attribution = source["attribution"]
    assert attribution["creator"] == "Wikipedia contributors"
    assert attribution["changes_must_be_indicated"] is True
    assert attribution["share_alike_on_shared_adaptations"] is True


def test_owner_license_grant_is_recorded_and_publication_is_withheld(policy):
    permissions = policy["permissions"]
    assert permissions["approvals"] == []
    assert "planned_license_grant" not in permissions
    [grant] = permissions["license_grants"]
    assert grant["decided_by"] == "project_owner"
    assert grant["decided_on"] == "2026-12-14"
    assert grant["source_id"] == policy["source"]["id"]
    assert grant["source_revision"] == policy["source"]["revision"] == "enwiki-20261201"
    assert grant["license"] == policy["source"]["license"]
    assert grant["actions"] == ["automated_ingestion", "paid_prize_pool_use"]
    assert grant["withheld_actions"] == ["publication"]
    assert permissions["allowed_actions"] == {
        "automated_ingestion": True, "publication": False, "paid_prize_pool_use": True,
    }


def test_deferred_sackmann_record_keeps_its_gates_and_invents_nothing(deferred):
    assert deferred["repository"] == "https://github.com/JeffSackmann/tennis_atp"
    assert deferred["kind"] == "github_repository"
    assert deferred["selection"] == "deferred_later_candidate"
    assert deferred["access_status"] == "unavailable_http_404"
    assert deferred["last_access_check_on"] == "2026-11-27"
    for field in ("revision", "readme_evidence", "license_evidence", "terms_url",
                  "license", "license_url"):
        assert deferred[field] is None, field
    assert deferred["terms_verified"] is False
    assert deferred["approvals"] == []
    assert deferred["attribution"]["creator"] == "Jeff Sackmann"
    assert deferred["rights_holder_request"] == {
        "status": "not_evidenced", "owner_action_required": True, "sent_by_tooling": False,
    }
    assert deferred["gates"] == {
        "source_access_and_pinned_revision": {
            "status": "blocked_external", "last_checked_on": "2026-11-27",
        },
        "current_terms_and_license_scope": {
            "status": "blocked", "blocked_by": ["source_access_and_pinned_revision"],
        },
        "rights_holder_permission": {
            "status": "blocked_external", "blocked_by": ["current_terms_and_license_scope"],
        },
    }
    assert deferred["excluded_match_files"] == ["qual_chall", "futures", "doubles"]


def test_historical_free_announcement_is_not_current_license_evidence(deferred):
    cost = deferred["cost"]
    assert cost["status"] == "historically_announced_free_current_terms_unverified"
    assert cost["evidence_url"] == (
        "https://www.tennisabstract.com/blog/2015/03/24/"
        "free-atp-and-wta-results-and-stats-databases/"
    )
    assert date.fromisoformat(cost["announced_on"]) == date(2015, 3, 24)


def test_unresolved_publication_use_case_stays_withheld(policy):
    permissions = policy["permissions"]
    assert permissions["status"] == "license_grant_recorded_publication_withheld"
    assert permissions["approvals"] == []
    assert permissions["allowed_actions"]["publication"] is False
    assert permissions["required_review"] == ["model_and_report_publication"]
    assert permissions["private_cache_is_not_permission"] is True
    assert permissions["confidential_evidence_location"] == "external_private_storage"


def test_coverage_is_a_plan_not_an_invented_measurement(policy):
    coverage = policy["coverage"]
    assert coverage["cohort"] == "ATP men's tour-level singles"
    assert coverage["planned_seasons"] == [2000, 2025]
    assert coverage["verified_match_count"] is None
    assert coverage["verified_statistics_coverage"] is None
    assert coverage["per_tournament_completeness"] is None
    assert coverage["missing_statistics"] == "preserve_null_never_fabricate"
    assert coverage["historical_availability"] == "not_proven_by_current_snapshot"
    assert coverage["included_draws"] == "main_draw_singles"
    assert coverage["excluded_draws"] == [
        "qualifying", "challenger", "futures", "doubles", "team_events",
    ]


def test_feature_scope_is_results_only_and_predeclared(policy):
    scope = policy["feature_scope"]
    assert scope["basis"] == "results_only"
    assert scope["declared_before_model_development"] is True
    assert scope["declared_on"] == policy["decision"]["decided_on"]
    assert set(scope["excluded"]) == {"serve_return_statistics", "rankings"}
    assert not set(scope["included"]) & set(scope["excluded"])
    assert scope["adding_a_field_needs_new_policy_version"] is True


def test_match_timing_orders_by_event_and_round_without_inventing_times(policy):
    timing = policy["match_timing"]
    assert timing["ordering"] == "event_start_date_then_round"
    assert timing["invented_timestamps"] is False
    assert timing["feature_cutoff"] == policy["coverage"]["feature_cutoff_policy"]
    path = timing["evaluation_path"]
    assert path["status"] == "implemented"
    assert path["tracked_in_issue"] == 10
    assert path["current_behaviour"] == "prepare_attaches_event_start_date_instead_of_quarantining"
    assert path["played_order"] == "played_position_event_start_date_then_round"
    semantics = policy["result_semantics"]
    assert semantics["walkover"] == "walkover_status_not_rated_not_scored"
    assert semantics["bye"] == "no_match_record"
    assert semantics["unparseable_score"] == "quarantine"


def test_unknown_source_timing_is_separate_from_conservative_cutoff_policy(policy):
    assert policy["coverage"]["date_precision"] is None
    assert policy["coverage"]["feature_cutoff_policy"] == "prior_event_until_timing_verified"
    assert policy["match_timing"]["feature_cutoff"] == "prior_event_until_timing_verified"


def test_frozen_season_partitions_are_exhaustive_ordered_and_disjoint(policy):
    splits = policy["evaluation"]
    assert splits["train_seasons"] == [2000, 2022]
    assert splits["validation_seasons"] == [2023, 2024]
    assert splits["holdout_seasons"] == [2025, 2025]
    assert splits["shadow_seasons"] == [2026, 2026]
    assert splits["shadow_predictions"] == "post_approval_pre_outcome_only"
    partitions = [
        set(range(start, end + 1))
        for start, end in (
            splits["train_seasons"], splits["validation_seasons"], splits["holdout_seasons"]
        )
    ]
    assert set.union(*partitions) == set(range(2000, 2026))
    assert all(left.isdisjoint(right) for i, left in enumerate(partitions) for right in partitions[i + 1:])
    assert splits["holdout_used_for_selection"] is False
    assert splits["split_key"] == "event_start_season"
    assert splits["ambiguous_boundary_records"] == "quarantine"
    assert date.fromisoformat(splits["frozen_on"]) == date(2026, 10, 7)


def test_retrieval_plan_requires_permission_and_reproducible_manifests(policy):
    retrieval = policy["retrieval"]
    assert retrieval["implemented"] is False
    assert retrieval["requires_permission_preflight"] is True
    assert retrieval["revision_strategy"] == "explicit_reviewed_dump_only"
    assert retrieval["dump_identifier_format"] == "enwiki-YYYYMMDD"
    assert retrieval["page_record"] == "page_id_and_oldid_per_article"
    assert set(retrieval["manifest_required_fields"]) == {
        "source_revision", "policy_version", "relative_path", "retrieved_at_utc",
        "sha256", "byte_count", "terms_reference", "permission_reference",
        "page_id", "oldid",
    }


def test_private_workbooks_are_not_approved_public_fixtures(policy):
    privacy = policy["workbook_privacy"]
    assert privacy["review_status"] == "not_reviewed"
    assert privacy["publication_allowed"] is False
    assert privacy["fixture_strategy"] == "generated_synthetic_only"
    assert set(privacy["excluded_from_public_artifacts"]) == {
        "participant_names", "contact_details", "selections", "quotas", "usage",
        "payments", "payouts", "hidden_sheets", "comments", "external_links",
        "document_metadata", "macros", "confidential_permission_evidence",
    }


@pytest.mark.parametrize("source_id", [
    "tennis_abstract_website", "official_atp", "commercial_api", "wikidata",
    "rapidapi_hosts", "tennis_data_co_uk", "sportradar_tennis_api",
])
def test_alternative_sources_are_not_silent_fallbacks(policy, source_id):
    alternative = next(item for item in policy["alternatives"] if item["id"] == source_id)
    assert alternative["status"] == "not_approved"
    assert alternative["automated_ingestion_allowed"] is False


def test_policy_versions_are_recorded_in_order(policy):
    history = policy["history"]
    versions = [entry["policy_version"] for entry in history]
    assert versions == [
        "2026-10-07.1", "2026-10-20.1", "2026-11-27.1", "2026-12-10.1", "2026-12-10.2",
        "2026-12-11.1", "2026-12-14.1", "2026-12-15.1", "2026-12-25.1",
        "2026-12-25.2",
    ]
    assert versions == sorted(versions) and len(set(versions)) == len(versions)
    assert versions[-1] == policy["policy_version"]
    assert history[-1]["issue"] == 115
    assert history[-1]["change"] == (
        "live_draw_pages_admitted_for_listing_matches_before_play_only")
    assert policy["issues"] == sorted({entry["issue"] for entry in history}) == [
        9, 10, 49, 62, 77, 97, 115]


def test_newer_dumps_are_for_monitoring_only_and_unpublished(policy):
    record = policy["monitoring_results"]
    assert record["decided_by"] == "project_owner"
    assert record["source_id"] == policy["source"]["id"]
    assert record["license"] == policy["source"]["license"]
    assert record["newer_than"] == policy["source"]["revision"] == "enwiki-20261201"
    assert record["actions"] == ["automated_ingestion", "paid_prize_pool_use"]
    assert record["withheld_actions"] == ["publication"]
    assert set(record["excluded_uses"]) == {
        "model_training", "model_tuning", "model_selection", "holdout_evaluation"}
    anchor = record["review_reference"].rpartition("#")[2]
    assert anchor == "monitoring-results-2026-12-25"
    assert "## Monitoring Results 2026-12-25" in MARKDOWN_PATH.read_text(encoding="utf-8")


def test_live_draw_pages_only_list_matches_and_stay_unpublished(policy):
    record = policy["monitoring_draws"]
    assert record["decided_by"] == "project_owner"
    assert record["source_id"] == policy["source"]["id"]
    assert record["license"] == policy["source"]["license"]
    assert record["page_text_read"] == "mens_singles_main_draw_articles_only"
    assert record["actions"] == ["automated_ingestion", "paid_prize_pool_use"]
    assert record["withheld_actions"] == ["publication"]
    assert set(record["excluded_uses"]) == {
        "match_results", "model_training", "model_tuning", "model_selection",
        "holdout_evaluation"}
    assert record["client_rules"]["email_address_sent"] is False
    anchor = record["review_reference"].rpartition("#")[2]
    assert anchor == "live-draw-pages-2026-12-25"
    assert "## Live Draw Pages 2026-12-25" in MARKDOWN_PATH.read_text(encoding="utf-8")


def test_event_records_are_available_the_day_before_and_results_after(policy):
    timing = policy["match_timing"]
    assert timing["ordering"] == "event_start_date_then_round"
    assert timing["invented_timestamps"] is False
    assert timing["feature_cutoff"] == "prior_event_until_timing_verified"
    availability = timing["event_availability"]
    assert availability["decided_by"] == "project_owner"
    assert availability["decided_on"] == "2026-12-15"
    assert availability["event_record_available"] == "start_date_minus_one_day_0000_utc"
    assert availability["result_available"] == "end_date_plus_one_day_0000_utc"
    assert availability["proven_by_dump"] is False
    assert availability["tracked_in_issue"] == 77


def test_every_access_check_failed_and_none_invents_a_revision(deferred):
    checks = deferred["access_checks"]
    assert [check["checked_on"] for check in checks] == ["2026-10-20", "2026-11-27"]
    assert all(check["result"] == "http_404" for check in checks)
    latest = checks[-1]
    assert {"repository_metadata", "latest_commit_list", "readme_endpoint",
            "license_endpoint"} <= set(latest["requests"])
    assert latest["owner_account"] == "public_listing_excludes_tennis_atp"
    assert all("revision" not in check and "sha" not in check for check in checks)


def test_pin_and_grant_gates_are_complete_and_publication_stays_withheld(policy):
    gates = policy["gates"]
    assert gates["source_access_and_pinned_revision"] == {
        "status": "complete", "completed_on": "2026-12-14", "revision": "enwiki-20261201",
    }
    assert gates["current_terms_and_license_scope"]["status"] == "complete_private_use"
    assert gates["license_grant"] == {
        "status": "complete", "completed_on": "2026-12-14", "withheld_actions": ["publication"],
    }
    assert gates["coverage_quality_audit"]["status"] == "not_started"
    assert gates["workbook_privacy_audit"]["status"] == "not_started"
    assert gates["evaluation_splits"]["status"] == "preserved"
    assert gates["feature_scope_and_timing_revision"]["status"] == "predeclared"
    assert gates["policy_consistency"]["status"] == "complete"
    assert gates["real_data_ingestion_notice"] == {
        "status": "open_for_pinned_dump", "real_data_retrieval_allowed": True,
    }
    for name, gate in gates.items():
        assert set(gate.get("blocked_by", [])) <= set(gates) | {"private_audit_authorization"}, name
    permissions = policy["permissions"]
    assert permissions["permitted_without_source_permission"] == [
        "synthetic_fixture_development", "read_only_public_access_recheck",
    ]


def test_markdown_matches_the_machine_readable_decisions(policy):
    markdown = MARKDOWN_PATH.read_text(encoding="utf-8")
    assert f"policy **{policy['policy_version']}**" in markdown
    assert "Qualifying, Challenger, Futures, doubles and team-event draws are **excluded**" in markdown
    assert policy["source"]["id"] in markdown
    assert policy["source"]["license"] in markdown
    assert "require separate scope decisions" not in markdown
    privacy_line = next(
        line for line in markdown.splitlines()
        if line.startswith("- Commissioner workbook privacy is **not audited**")
    )
    for term in (
        "participants", "contact details", "picks", "quotas", "usage", "payments",
        "payouts", "hidden sheets", "comments", "metadata", "external links",
        "VBA", "confidential permission evidence",
    ):
        assert term in privacy_line, term
    for gate in policy["gates"]:
        assert f"`{gate}`" in markdown, gate


def test_reevaluation_is_noted_and_approves_nothing(policy):
    plan = policy["reevaluation"]
    assert plan["status"] == "planned_not_scheduled"
    assert plan["decided_by"] == "project_owner"
    assert plan["owner_action_required"] is True
    assert plan["sent_by_tooling"] is False
    assert plan["training_start_2007_option"] == "owner_accepted_if_needed_not_adopted"
    assert "jeff_sackmann_tennis_atp" in plan["candidates"]
    assert [d["id"] for d in policy["deferred_sources"]] == ["jeff_sackmann_tennis_atp"]
    alternatives = {item["id"]: item for item in policy["alternatives"]}
    for candidate in set(plan["candidates"]) - {"jeff_sackmann_tennis_atp"}:
        assert alternatives[candidate]["status"] == "not_approved", candidate
        assert alternatives[candidate]["automated_ingestion_allowed"] is False
        assert alternatives[candidate]["reevaluation"].startswith("pending_"), candidate
    noted = next(entry for entry in policy["history"] if entry["policy_version"] == "2026-12-10.2")
    assert noted["change"] == "owner_reevaluation_noted_with_candidates"
