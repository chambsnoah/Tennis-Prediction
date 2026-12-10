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
def sackmann(policy):
    deferred = policy["deferred_sources"]
    assert [item["id"] for item in deferred] == ["jeff_sackmann_tennis_atp"]
    return deferred[0]


def test_owner_selected_wikipedia_without_approving_it(policy):
    source = policy["source"]
    assert source["id"] == "wikipedia_en_atp_singles_draws"
    assert source["selection"] == "selected_pending_access_and_permission"
    assert source["selected_by"] == "project_owner"
    assert source["selected_on"] == policy["reviewed_on"] == "2026-12-10"
    assert source["selection_review"] == "reevaluate_later"
    assert source["repository"] is None
    assert source["revision"] is None
    assert source["access_status"] == "not_pinned"
    assert source["readme_evidence"] is None
    assert source["license_evidence"] is None
    assert source["terms_verified"] is False
    assert source["license"] == "CC-BY-SA-4.0"
    assert set(source["known_field_gaps"]) == {
        "per_match_dates", "rankings", "serve_return_statistics",
    }
    assert policy["permissions"]["approvals"] == []
    assert not any(policy["permissions"]["allowed_actions"].values())


def test_reevaluation_is_noted_and_sends_nothing(policy):
    plan = policy["reevaluation"]
    assert plan["status"] == "planned_not_scheduled"
    assert plan["decided_by"] == "project_owner"
    assert plan["owner_action_required"] is True
    assert plan["sent_by_tooling"] is False
    assert "jeff_sackmann_tennis_atp" in plan["candidates"]
    assert plan["training_start_2007_option"] == "owner_accepted_if_needed_not_adopted"
    candidates = {item["id"]: item for item in policy["alternatives"]}
    for candidate in set(plan["candidates"]) - {"jeff_sackmann_tennis_atp"}:
        assert candidates[candidate]["status"].startswith("candidate_pending_"), candidate
        assert candidates[candidate]["automated_ingestion_allowed"] is False


def test_open_revision_is_predeclared_before_model_development(policy):
    revision = policy["predeclared_revision"]
    assert revision["status"] == "open_before_model_development"
    assert policy["gates"]["predeclared_revision"]["status"] == revision["status"]
    assert revision["match_timing"] == "undecided_undated_matches_quarantined"
    assert revision["multi_source_provenance"] == "required_before_adding_a_second_source"


def test_unavailable_source_has_no_invented_version_or_license(policy, sackmann):
    assert policy["schema_version"] == 3
    assert policy["policy_version"] == "2026-12-10.1"
    source = sackmann
    assert source["status"] == "deferred_later_addition"
    assert source["repository"] == "https://github.com/JeffSackmann/tennis_atp"
    assert source["access_status"] == "unavailable_http_404"
    assert source["last_access_check_on"] == "2026-11-27"
    assert source["revision"] is None
    assert source["readme_evidence"] is None
    assert source["license_evidence"] is None
    assert source["terms_url"] is None
    assert source["license"] is None
    assert source["license_url"] is None
    assert source["terms_verified"] is False
    assert source["attribution"]["creator"] == "Jeff Sackmann"
    assert source["attribution"]["changes_must_be_indicated"] is True


def test_owner_source_selection_is_not_permission_approval(policy, sackmann):
    source = sackmann
    assert source["selection"] == "selected_pending_access_and_permission"
    assert source["selected_by"] == "project_owner"
    assert date.fromisoformat(source["selected_on"]) == date(2026, 10, 20)
    assert date.fromisoformat(policy["reviewed_on"]) > date.fromisoformat(source["selected_on"])
    assert policy["permissions"]["approvals"] == []
    assert not any(policy["permissions"]["allowed_actions"].values())


def test_historical_free_announcement_is_not_current_license_evidence(policy, sackmann):
    cost = sackmann["cost"]
    assert cost["status"] == "historically_announced_free_current_terms_unverified"
    assert cost["evidence_url"] == (
        "https://www.tennisabstract.com/blog/2015/03/24/"
        "free-atp-and-wta-results-and-stats-databases/"
    )
    assert date.fromisoformat(cost["announced_on"]) == date(2015, 3, 24)
    assert sackmann["terms_verified"] is False
    assert sackmann["license"] is None
    assert policy["permissions"]["allowed_actions"]["paid_prize_pool_use"] is False


@pytest.mark.parametrize("action", ["automated_ingestion", "publication", "paid_prize_pool_use"])
def test_unresolved_use_case_never_grants_permission(policy, action):
    permissions = policy["permissions"]
    assert permissions["status"] == "blocked_source_and_permission_review"
    assert permissions["approvals"] == []
    assert permissions["allowed_actions"][action] is False
    assert permissions["private_cache_is_not_permission"] is True
    assert permissions["confidential_evidence_location"] == "external_private_storage"


def test_coverage_is_a_plan_not_an_invented_measurement(policy, sackmann):
    coverage = policy["coverage"]
    assert coverage["cohort"] == "ATP men's tour-level singles"
    assert coverage["planned_seasons"] == [2000, 2025]
    assert coverage["verified_match_count"] is None
    assert coverage["verified_statistics_coverage"] is None
    assert coverage["missing_statistics"] == "preserve_null_never_fabricate"
    assert coverage["historical_availability"] == "not_proven_by_current_snapshot"
    assert coverage["excluded_scopes"] == ["qualifying", "challenger", "futures", "doubles"]
    assert "excluded_match_files" not in coverage
    assert sackmann["excluded_match_files"] == ["qual_chall", "futures", "doubles"]


def test_unknown_source_timing_is_separate_from_conservative_cutoff_policy(policy):
    assert policy["coverage"]["date_precision"] is None
    assert policy["coverage"]["feature_cutoff_policy"] == "prior_event_until_timing_verified"
    assert policy["permissions"]["allowed_actions"]["automated_ingestion"] is False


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


def test_retrieval_plan_requires_permission_and_reproducible_manifests(policy, sackmann):
    retrieval = policy["retrieval"]
    assert retrieval["implemented"] is False
    assert retrieval["requires_permission_preflight"] is True
    assert retrieval["revision_strategy"] == "dated_dump_or_snapshot_with_oldid_set"
    deferred = sackmann["retrieval"]
    assert deferred["revision_strategy"] == "explicit_reviewed_commit_only"
    assert deferred["match_file_template"] == "atp_matches_{season}.csv"
    assert deferred["ranking_file_templates"] == ["atp_rankings_{decade}s.csv", "atp_rankings_current.csv"]
    assert set(retrieval["manifest_required_fields"]) == {
        "source_revision", "policy_version", "relative_path", "retrieved_at_utc",
        "sha256", "byte_count", "terms_reference", "permission_reference",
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


@pytest.mark.parametrize(
    ("source_id", "status"),
    [
        ("tennis_abstract_website", "not_approved"),
        ("official_atp", "not_approved"),
        ("commercial_api", "not_approved"),
        ("matchstat_tennis_api", "candidate_pending_written_terms"),
        ("oncourt", "candidate_pending_written_terms"),
        ("balldontlie_atp", "candidate_pending_coverage_confirmation"),
        ("tennis_data_co_uk", "candidate_pending_written_permission"),
    ],
)
def test_alternative_sources_are_not_silent_fallbacks(policy, source_id, status):
    alternative = next(item for item in policy["alternatives"] if item["id"] == source_id)
    assert alternative["status"] == status
    assert alternative["automated_ingestion_allowed"] is False


def test_policy_versions_are_recorded_in_order(policy):
    history = policy["history"]
    versions = [entry["policy_version"] for entry in history]
    assert versions == ["2026-10-07.1", "2026-10-20.1", "2026-11-27.1", "2026-12-10.1"]
    assert versions == sorted(versions) and len(set(versions)) == len(versions)
    assert versions[-1] == policy["policy_version"]
    assert history[-1]["issue"] == 62
    assert policy["issues"] == [9, 49, 62]


def test_every_access_check_failed_and_none_invents_a_revision(sackmann):
    checks = sackmann["access_checks"]
    assert [check["checked_on"] for check in checks] == ["2026-10-20", "2026-11-27"]
    assert all(check["result"] == "http_404" for check in checks)
    latest = checks[-1]
    assert {"repository_metadata", "latest_commit_list", "readme_endpoint",
            "license_endpoint"} <= set(latest["requests"])
    assert latest["owner_account"] == "public_listing_excludes_tennis_atp"
    assert all("revision" not in check and "sha" not in check for check in checks)


def test_gates_stay_blocked_except_work_needing_no_source_permission(policy, sackmann):
    gates = policy["gates"]
    assert gates["source_access_and_pinned_revision"]["status"] == "not_started"
    assert gates["current_terms_and_license_scope"]["status"] == "reviewed_pending_snapshot"
    assert gates["use_permission"]["status"] == "blocked_evaluator_extension_required"
    assert gates["predeclared_revision"]["status"] == "open_before_model_development"
    assert gates["coverage_quality_audit"]["status"] == "not_started"
    deferred = sackmann["gates"]
    assert deferred["source_access_and_pinned_revision"]["status"] == "blocked_external"
    assert deferred["current_terms_and_license_scope"]["status"] == "blocked"
    assert deferred["rights_holder_permission"]["status"] == "blocked_external"
    assert gates["workbook_privacy_audit"]["status"] == "not_started"
    assert gates["evaluation_splits"]["status"] == "preserved"
    assert gates["policy_consistency"]["status"] == "complete"
    assert gates["real_data_ingestion_notice"] == {
        "status": "blocked", "real_data_retrieval_allowed": False,
    }
    for name, gate in gates.items():
        assert set(gate.get("blocked_by", [])) <= set(gates) | {"private_audit_authorization"}, name
    permissions = policy["permissions"]
    assert permissions["permitted_without_source_permission"] == [
        "synthetic_fixture_development", "read_only_public_access_recheck",
    ]
    assert sackmann["rights_holder_request"] == {
        "status": "not_evidenced", "owner_action_required": True, "sent_by_tooling": False,
    }


def test_markdown_matches_the_machine_readable_decisions(policy):
    markdown = MARKDOWN_PATH.read_text(encoding="utf-8")
    assert f"policy **{policy['policy_version']}**" in markdown
    assert "qualifying/Challenger/Futures/doubles files are **excluded**" in markdown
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
