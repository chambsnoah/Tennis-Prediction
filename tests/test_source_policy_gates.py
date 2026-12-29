"""Offline proofs that only verified evidence can unlock restricted source actions.

Every policy here is synthetic. Nothing is fetched, and the fixture revision and
evidence reference are placeholders, not real upstream or approval records.
"""

from __future__ import annotations

import copy
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from tennis_api.source_policy import (
    RESTRICTED_ACTIONS,
    LiveDrawsRefused,
    MonitoringDumpRefused,
    declared_actions_exceed_evidence,
    evaluate_gates,
    license_grant_reference,
    load_policy,
    monitoring_policy,
    require_live_draws,
)

POLICY_PATH = (
    Path(__file__).resolve().parents[1] / "docs/data/historical_source_policy.json"
)
AS_OF = date(2026, 11, 27)
SYNTHETIC_SHA = "ab" * 20
REPO = "https://github.com/JeffSackmann/tennis_atp"


@pytest.fixture
def committed() -> dict[str, Any]:
    return load_policy(POLICY_PATH)


@pytest.fixture
def sackmann(committed: dict[str, Any]) -> dict[str, Any]:
    """The committed policy with its deferred GitHub source put back in front.

    GitHub-path proofs run against the real deferred record, so they keep
    checking the evidence form that source would need.
    """
    policy = copy.deepcopy(committed)
    deferred = next(
        item for item in policy["deferred_sources"] if item["id"] == "jeff_sackmann_tennis_atp"
    )
    policy["source"] = copy.deepcopy(deferred)
    permissions = policy["permissions"]
    permissions["license_grants"] = []
    permissions["allowed_actions"] = dict.fromkeys(RESTRICTED_ACTIONS, False)
    return policy


def _verified(policy: dict[str, Any], actions: list[str]) -> dict[str, Any]:
    """A synthetic policy that satisfies every evidence requirement for actions."""
    verified = copy.deepcopy(policy)
    source = verified["source"]
    source.update(
        access_status="verified_at_pinned_revision",
        revision=SYNTHETIC_SHA,
        terms_verified=True,
        license="SYNTHETIC-LICENSE",
        license_url="https://example.invalid/license",
        readme_evidence={
            "url": f"{REPO}/blob/{SYNTHETIC_SHA}/README.md",
            "retrieved_on": "2026-11-20",
        },
        license_evidence={
            "url": f"{REPO}/blob/{SYNTHETIC_SHA}/LICENSE",
            "retrieved_on": "2026-11-20",
        },
    )
    verified["permissions"]["approvals"] = [
        {
            "grantor": "rights_holder",
            "source_id": verified["source"]["id"],
            "actions": actions,
            "source_revision": SYNTHETIC_SHA,
            "evidence_reference": "restricted:synthetic-approval-001",
            "granted_on": "2026-11-21",
            "expires_on": "2027-11-21",
        }
    ]
    return verified


def _allowed(policy: dict[str, Any], as_of: date = AS_OF) -> set[str]:
    return {a for a, d in evaluate_gates(policy, as_of).items() if d.allowed}


GRANTED_ON = date(2026, 12, 14)


def test_committed_policy_unlocks_only_the_owner_grant_and_declares_nothing_extra(committed):
    decisions = evaluate_gates(committed, GRANTED_ON)
    assert set(decisions) == set(RESTRICTED_ACTIONS)
    assert {a for a, d in decisions.items() if d.allowed} == {
        "automated_ingestion", "paid_prize_pool_use",
    }
    assert decisions["publication"].unmet == ("no_valid_license_grant",)
    assert declared_actions_exceed_evidence(committed, GRANTED_ON) == ()


def test_committed_grant_does_not_apply_before_it_was_decided(committed):
    for decision in evaluate_gates(committed, GRANTED_ON - timedelta(days=1)).values():
        assert decision.unmet == ("no_valid_license_grant",)


def test_deferred_sackmann_record_still_unlocks_nothing(sackmann):
    for decision in evaluate_gates(sackmann, AS_OF).values():
        assert not decision.allowed
        assert "source_access_not_verified" in decision.unmet
        assert "no_full_immutable_revision" in decision.unmet
        assert "no_valid_rights_holder_approval" in decision.unmet
    assert declared_actions_exceed_evidence(sackmann, AS_OF) == ()


def test_owner_selection_and_free_access_claims_cannot_unlock(sackmann):
    claimed = copy.deepcopy(sackmann)
    claimed["source"]["selection"] = "approved"
    claimed["source"]["selected_by"] = "rights_holder"
    claimed["source"]["cost"]["status"] = "free_for_anyone"
    claimed["permissions"]["status"] = "approved"
    claimed["permissions"]["allowed_actions"] = dict.fromkeys(RESTRICTED_ACTIONS, True)
    assert _allowed(claimed) == set()
    assert set(declared_actions_exceed_evidence(claimed, AS_OF)) == set(RESTRICTED_ACTIONS)


@pytest.mark.parametrize(
    "grantor", ["project_owner", "free_access_announcement", "commissioner", None]
)
def test_only_a_rights_holder_approval_counts(sackmann, grantor):
    policy = _verified(sackmann, list(RESTRICTED_ACTIONS))
    policy["permissions"]["approvals"][0]["grantor"] = grantor
    assert _allowed(policy) == set()


def test_full_evidence_unlocks_only_the_approved_action(sackmann):
    policy = _verified(sackmann, ["automated_ingestion"])
    assert _allowed(policy) == {"automated_ingestion"}
    policy["permissions"]["allowed_actions"]["publication"] = True
    assert declared_actions_exceed_evidence(policy, AS_OF) == ("publication",)


@pytest.mark.parametrize(
    ("path", "value", "reason"),
    [
        (("source", "access_status"), "unavailable_http_404", "source_access_not_verified"),
        (("source", "revision"), None, "no_full_immutable_revision"),
        (("source", "revision"), "master", "no_full_immutable_revision"),
        (("source", "revision"), SYNTHETIC_SHA[:12], "no_full_immutable_revision"),
        (("source", "revision"), SYNTHETIC_SHA.upper(), "no_full_immutable_revision"),
        (("source", "terms_verified"), "yes", "terms_not_verified"),
        (("source", "license"), None, "license_not_recorded"),
        (("source", "license_url"), "", "license_not_recorded"),
        (("source", "readme_evidence"), None, "readme_not_pinned"),
        (("source", "license_evidence"), {"url": f"{REPO}/blob/master/LICENSE",
                                          "retrieved_on": "2026-11-20"}, "license_not_pinned"),
    ],
)
def test_each_missing_source_proof_blocks_every_action(sackmann, path, value, reason):
    policy = _verified(sackmann, list(RESTRICTED_ACTIONS))
    policy[path[0]][path[1]] = value
    for decision in evaluate_gates(policy, AS_OF).values():
        assert not decision.allowed
        assert reason in decision.unmet


PINNED_README = f"{REPO}/blob/{SYNTHETIC_SHA}/README.md"


@pytest.mark.parametrize(
    "url",
    [
        f"{REPO}/blob/master/README.md?pin=/{SYNTHETIC_SHA}/",
        f"{REPO}/blob/master/README.md#/{SYNTHETIC_SHA}/",
        f"{PINNED_README}?ref=master",
        f"https://github.com/someone/fork/blob/{SYNTHETIC_SHA}/README.md",
        f"{REPO}/blob/{SYNTHETIC_SHA}/LICENSE",
        f"{REPO}/blob/{SYNTHETIC_SHA}/docs/README.md",
        f"{REPO}/blob/{SYNTHETIC_SHA}/README-old.txt",
        f"{REPO}/blob/{SYNTHETIC_SHA}/README.md.bak",
        f"{REPO}/tree/{SYNTHETIC_SHA}/README.md",
        f"http://github.com/JeffSackmann/tennis_atp/blob/{SYNTHETIC_SHA}/README.md",
        f"https://example.invalid/JeffSackmann/tennis_atp/{SYNTHETIC_SHA}/README.md",
        "https://[",
    ],
)
def test_readme_pin_must_be_the_revision_path_of_the_selected_repo(sackmann, url):
    policy = _verified(sackmann, ["automated_ingestion"])
    policy["source"]["readme_evidence"]["url"] = url
    decision = evaluate_gates(policy, AS_OF)["automated_ingestion"]
    assert not decision.allowed
    assert "readme_not_pinned" in decision.unmet
    assert "license_not_pinned" not in decision.unmet


def test_malformed_urls_fail_closed_without_raising(sackmann):
    policy = _verified(sackmann, ["automated_ingestion"])
    policy["source"]["license_evidence"]["url"] = "https://["
    policy["permissions"]["allowed_actions"]["automated_ingestion"] = True
    assert "license_not_pinned" in evaluate_gates(policy, AS_OF)["automated_ingestion"].unmet
    assert declared_actions_exceed_evidence(policy, AS_OF) == ("automated_ingestion",)


def test_raw_urls_at_the_revision_also_pin_evidence(sackmann):
    raw = f"https://raw.githubusercontent.com/JeffSackmann/tennis_atp/{SYNTHETIC_SHA}"
    policy = _verified(sackmann, ["automated_ingestion"])
    policy["source"]["readme_evidence"]["url"] = f"{raw}/README.md"
    policy["source"]["license_evidence"]["url"] = f"{raw}/LICENSE"
    assert _allowed(policy) == {"automated_ingestion"}


@pytest.mark.parametrize("name", ["LICENSE-old.txt", "LICENSE.html", "COPYING.LESSER"])
def test_license_pin_needs_an_exact_license_file_name(sackmann, name):
    policy = _verified(sackmann, ["automated_ingestion"])
    policy["source"]["license_evidence"]["url"] = f"{REPO}/blob/{SYNTHETIC_SHA}/{name}"
    unmet = evaluate_gates(policy, AS_OF)["automated_ingestion"].unmet
    assert "license_not_pinned" in unmet


@pytest.mark.parametrize("name", ["readme.md", "README", "README.rst"])
def test_common_readme_names_still_pin(sackmann, name):
    policy = _verified(sackmann, ["automated_ingestion"])
    policy["source"]["readme_evidence"]["url"] = f"{REPO}/blob/{SYNTHETIC_SHA}/{name}"
    assert _allowed(policy) == {"automated_ingestion"}


@pytest.mark.parametrize(
    "repository", ["https://github.com/JeffSackmann/tennis_atp?x=1", "https://["]
)
def test_unparseable_repository_blocks_both_pins(sackmann, repository):
    policy = _verified(sackmann, ["automated_ingestion"])
    policy["source"]["repository"] = repository
    unmet = evaluate_gates(policy, AS_OF)["automated_ingestion"].unmet
    assert {"readme_not_pinned", "license_not_pinned"} <= set(unmet)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("source_revision", "cd" * 20),
        ("evidence_reference", "https://example.invalid/public-email"),
        ("evidence_reference", ""),
        ("evidence_reference", "restricted:"),
        ("evidence_reference", "restricted:   "),
        ("granted_on", "2026-12-01"),
        ("granted_on", None),
        ("expires_on", "2026-11-26"),
        ("expires_on", "not-a-date"),
        ("actions", "automated_ingestion"),
        ("source_id", None),
        ("source_id", "some_other_source"),
    ],
)
def test_approval_must_be_current_scoped_and_restricted(sackmann, field, value):
    policy = _verified(sackmann, ["automated_ingestion"])
    policy["permissions"]["approvals"][0][field] = value
    decision = evaluate_gates(policy, AS_OF)["automated_ingestion"]
    assert not decision.allowed
    assert decision.unmet == ("no_valid_rights_holder_approval",)


def test_open_ended_approval_is_allowed_only_from_its_grant_date(sackmann):
    policy = _verified(sackmann, ["publication"])
    policy["permissions"]["approvals"][0]["expires_on"] = None
    assert _allowed(policy, date(2026, 11, 21)) == {"publication"}
    assert _allowed(policy, date(2026, 11, 20)) == set()


NEW_SOURCE_IDS = [
    "wikipedia_atp_draws",
    "rapidapi_tennis_live_data",
    "prospective_self_log",
    "unknown_source",
]


@pytest.mark.parametrize("source_id", NEW_SOURCE_IDS)
def test_a_newly_chosen_source_is_blocked_until_its_own_evidence_is_recorded(
    sackmann, source_id
):
    """Issue #62: choosing another source, even by the owner, unlocks nothing."""
    policy = copy.deepcopy(sackmann)
    policy["source"] = {
        "id": source_id,
        "selection": "selected_by_owner",
        "selected_by": "project_owner",
        "cost": {"status": "free_for_anyone"},
        "terms_url": "https://example.invalid/terms",
    }
    policy["permissions"]["allowed_actions"] = dict.fromkeys(RESTRICTED_ACTIONS, True)
    for decision in evaluate_gates(policy, AS_OF).values():
        assert not decision.allowed
        assert set(decision.unmet) == {
            "source_access_not_verified",
            "no_full_immutable_revision",
            "terms_not_verified",
            "license_not_recorded",
            "readme_not_pinned",
            "license_not_pinned",
            "no_valid_rights_holder_approval",
        }
    assert set(declared_actions_exceed_evidence(policy, AS_OF)) == set(RESTRICTED_ACTIONS)


@pytest.mark.parametrize("source_id", NEW_SOURCE_IDS)
def test_another_sources_approval_never_carries_over(sackmann, source_id):
    """A new source with its own pinned evidence still needs its own approval.

    The synthetic replacement is a repository at the same revision, as a fork
    would be, so only the approval's source id tells the two apart.
    """
    policy = _verified(sackmann, list(RESTRICTED_ACTIONS))
    other = "https://github.com/someone/fork"
    policy["source"].update(
        id=source_id,
        repository=other,
        readme_evidence={
            "url": f"{other}/blob/{SYNTHETIC_SHA}/README.md",
            "retrieved_on": "2026-11-20",
        },
        license_evidence={
            "url": f"{other}/blob/{SYNTHETIC_SHA}/LICENSE",
            "retrieved_on": "2026-11-20",
        },
    )
    for decision in evaluate_gates(policy, AS_OF).values():
        assert not decision.allowed
        assert decision.unmet == ("no_valid_rights_holder_approval",)
    policy["permissions"]["approvals"][0]["source_id"] = source_id
    assert _allowed(policy) == set(RESTRICTED_ACTIONS)


@pytest.mark.parametrize("source_id", [None, "", "   ", 7])
def test_a_source_without_an_id_matches_no_approval(sackmann, source_id):
    policy = _verified(sackmann, ["automated_ingestion"])
    policy["source"]["id"] = source_id
    policy["permissions"]["approvals"][0]["source_id"] = source_id
    unmet = evaluate_gates(policy, AS_OF)["automated_ingestion"].unmet
    assert unmet == ("no_valid_rights_holder_approval",)


@pytest.mark.parametrize("broken", [{}, {"source": []}, {"permissions": {"approvals": "all"}}])
def test_malformed_records_fail_closed(broken):
    assert _allowed(broken) == set()


def test_load_policy_rejects_non_object(tmp_path):
    path = tmp_path / "policy.json"
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError):
        load_policy(path)


# Wikimedia dump sources (policy 2026-12-10.1). Every date and grant below is a
# synthetic placeholder; the dump id matches the one pinned in policy 2026-12-14.1.

DUMP = "enwiki-20261201"
DUMP_URL = "https://dumps.wikimedia.org/enwiki/20261201/"
WIKI_AS_OF = date(2026, 12, 10)


def _dump_verified(policy: dict[str, Any], actions: list[str]) -> dict[str, Any]:
    """A synthetic Wikimedia policy that satisfies every evidence requirement."""
    verified = copy.deepcopy(policy)
    verified["source"].update(
        access_status="verified_at_pinned_revision",
        revision=DUMP,
        dump_evidence={"url": DUMP_URL, "retrieved_on": "2026-12-05"},
    )
    verified["permissions"]["license_grants"] = [
        {
            "decided_by": "project_owner",
            "source_id": verified["source"]["id"],
            "source_revision": DUMP,
            "license": verified["source"]["license"],
            "actions": actions,
            "review_reference": "docs/data/HISTORICAL_SOURCE_COMPARISON.md",
            "decided_on": "2026-12-06",
        }
    ]
    return verified


def _wiki_allowed(policy: dict[str, Any], as_of: date = WIKI_AS_OF) -> set[str]:
    return {a for a, d in evaluate_gates(policy, as_of).items() if d.allowed}


def test_committed_source_is_the_licensed_wikipedia_dump_kind(committed):
    source = committed["source"]
    assert source["kind"] == "wikimedia_dump"
    assert source["license"] == "CC-BY-SA-4.0"
    assert source["revision"] == "enwiki-20261201"
    assert source["dump_evidence"]["url"] == "https://dumps.wikimedia.org/enwiki/20261201/"


def test_a_pinned_dump_with_a_license_grant_unlocks_only_the_granted_actions(committed):
    granted = committed["permissions"]["license_grants"][0]["actions"]
    policy = _dump_verified(committed, granted)
    assert _wiki_allowed(policy) == {"automated_ingestion", "paid_prize_pool_use"}
    assert evaluate_gates(policy, WIKI_AS_OF)["publication"].unmet == (
        "no_valid_license_grant",
    )
    policy["permissions"]["allowed_actions"]["publication"] = True
    assert declared_actions_exceed_evidence(policy, WIKI_AS_OF) == ("publication",)


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("access_status", "dump_not_pinned", "source_access_not_verified"),
        ("revision", None, "no_pinned_dump"),
        ("revision", "enwiki-latest", "no_pinned_dump"),
        ("revision", "enwiki-20261301", "no_pinned_dump"),
        ("revision", "enwiki-2026120", "no_pinned_dump"),
        ("revision", "frwiki-20261201", "no_pinned_dump"),
        ("revision", " enwiki-20261201", "no_pinned_dump"),
        ("terms_verified", "yes", "terms_not_verified"),
        ("terms_url", None, "terms_not_verified"),
        ("license", None, "license_not_recorded"),
        ("license_url", "", "license_not_recorded"),
        ("dump_evidence", None, "dump_not_pinned"),
        ("license_evidence", None, "license_not_evidenced"),
    ],
)
def test_each_missing_dump_proof_blocks_every_action(committed, field, value, reason):
    policy = _dump_verified(committed, list(RESTRICTED_ACTIONS))
    policy["source"][field] = value
    for decision in evaluate_gates(policy, WIKI_AS_OF).values():
        assert not decision.allowed
        assert reason in decision.unmet


@pytest.mark.parametrize(
    ("url", "retrieved_on"),
    [
        ("https://dumps.wikimedia.org/enwiki/latest/", "2026-12-05"),
        ("https://dumps.wikimedia.org/enwiki/20261101/", "2026-12-05"),
        ("https://dumps.wikimedia.org/frwiki/20261201/", "2026-12-05"),
        ("http://dumps.wikimedia.org/enwiki/20261201/", "2026-12-05"),
        (f"{DUMP_URL}?date=20261201", "2026-12-05"),
        (f"{DUMP_URL}#20261201", "2026-12-05"),
        ("https://example.invalid/enwiki/20261201/", "2026-12-05"),
        (f"{DUMP_URL}enwiki-20261201-pages-articles.xml.bz2", "2026-12-05"),
        (DUMP_URL, "2026-11-30"),
        (DUMP_URL, None),
        ("https://[", "2026-12-05"),
    ],
)
def test_dump_evidence_must_be_that_dumps_directory_seen_after_it_existed(
    committed, url, retrieved_on
):
    policy = _dump_verified(committed, ["automated_ingestion"])
    policy["source"]["dump_evidence"] = {"url": url, "retrieved_on": retrieved_on}
    decision = evaluate_gates(policy, WIKI_AS_OF)["automated_ingestion"]
    assert not decision.allowed
    assert "dump_not_pinned" in decision.unmet


def test_dump_directory_without_a_trailing_slash_still_pins(committed):
    policy = _dump_verified(committed, ["automated_ingestion"])
    policy["source"]["dump_evidence"]["url"] = DUMP_URL.rstrip("/")
    assert _wiki_allowed(policy) == {"automated_ingestion"}


@pytest.mark.parametrize(
    ("license_id", "license_url"),
    [
        ("CC-BY-NC-SA-4.0", "https://creativecommons.org/licenses/by-nc-sa/4.0/legalcode.en"),
        ("CC-BY-SA-4.0", "https://creativecommons.org/licenses/by-nc-sa/4.0/legalcode.en"),
        ("CC-BY-SA-4.0", "https://example.invalid/by-sa"),
        ("GFDL-1.3", "https://www.gnu.org/licenses/fdl-1.3.html"),
    ],
)
def test_only_a_listed_licence_with_its_own_legal_code_can_back_a_grant(
    committed, license_id, license_url
):
    """A NonCommercial or unlisted licence never grants anything by itself."""
    policy = _dump_verified(committed, list(RESTRICTED_ACTIONS))
    policy["source"].update(
        license=license_id,
        license_url=license_url,
        license_evidence={"url": license_url, "retrieved_on": "2026-12-10"},
    )
    policy["permissions"]["license_grants"][0]["license"] = license_id
    for decision in evaluate_gates(policy, WIKI_AS_OF).values():
        assert not decision.allowed
        assert "license_not_evidenced" in decision.unmet


def test_license_evidence_must_be_the_recorded_legal_code(committed):
    policy = _dump_verified(committed, ["automated_ingestion"])
    policy["source"]["license_evidence"]["url"] = (
        "https://creativecommons.org/licenses/by-sa/4.0/legalcode"
    )
    unmet = evaluate_gates(policy, WIKI_AS_OF)["automated_ingestion"].unmet
    assert "license_not_evidenced" in unmet


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("decided_by", "rights_holder"),
        ("decided_by", None),
        ("source_id", "jeff_sackmann_tennis_atp"),
        ("source_id", None),
        ("source_revision", "enwiki-20261101"),
        ("license", "CC-BY-NC-SA-4.0"),
        ("actions", "automated_ingestion"),
        ("actions", ["publication"]),
        ("review_reference", ""),
        ("review_reference", "   "),
        ("decided_on", "2026-12-11"),
        ("decided_on", None),
    ],
)
def test_license_grant_must_be_scoped_to_this_dump_and_current(committed, field, value):
    policy = _dump_verified(committed, ["automated_ingestion"])
    policy["permissions"]["license_grants"][0][field] = value
    decision = evaluate_gates(policy, WIKI_AS_OF)["automated_ingestion"]
    assert not decision.allowed
    assert decision.unmet == ("no_valid_license_grant",)


def test_a_rights_holder_approval_is_not_a_license_grant(committed, sackmann):
    """Each source kind accepts only its own permission record."""
    policy = _dump_verified(committed, ["automated_ingestion"])
    policy["permissions"]["approvals"] = _verified(
        sackmann, ["automated_ingestion"]
    )["permissions"]["approvals"]
    policy["permissions"]["approvals"][0].update(
        source_id=policy["source"]["id"], source_revision=DUMP
    )
    policy["permissions"]["license_grants"] = []
    assert _wiki_allowed(policy) == set()

    github = _verified(sackmann, [])
    github["permissions"]["approvals"] = []
    github["permissions"]["license_grants"] = [
        {
            **_dump_verified(committed, ["automated_ingestion"])["permissions"][
                "license_grants"
            ][0],
            "source_id": github["source"]["id"],
            "source_revision": SYNTHETIC_SHA,
        }
    ]
    assert _allowed(github) == set()


@pytest.mark.parametrize("kind", ["zenodo_record", "", None, 3])
def test_an_unknown_source_kind_is_blocked(committed, kind):
    policy = _dump_verified(committed, list(RESTRICTED_ACTIONS))
    policy["source"]["kind"] = kind
    for decision in evaluate_gates(policy, WIKI_AS_OF).values():
        assert decision.unmet == ("unsupported_source_kind",)


# --- newer dumps, for monitoring only ----------------------------------------------------------

SEEN = date(2027, 1, 10)


def test_a_newer_monthly_dump_is_admitted_for_monitoring_without_moving_the_pin(committed):
    before = copy.deepcopy(committed)
    derived = monitoring_policy(committed, "enwiki-20270101", SEEN)
    assert _allowed(derived, SEEN) == {"automated_ingestion", "paid_prize_pool_use"}
    assert derived["source"]["revision"] == "enwiki-20270101"
    assert license_grant_reference(derived, "automated_ingestion", SEEN).endswith(
        "#monitoring-results-2026-12-25")
    assert committed == before and committed["source"]["revision"] == "enwiki-20261201"


@pytest.mark.parametrize("revision", [
    "enwiki-20261201", "enwiki-20261101", "enwiki-20270115", "enwiki-20270201", "enwiki-latest",
    "dewiki-20270101", "enwiki-20271301", ""])
def test_other_dumps_are_not_admitted_for_monitoring(committed, revision):
    with pytest.raises(MonitoringDumpRefused):  # pinned, older, not monthly, not made yet, not one
        monitoring_policy(committed, revision, SEEN)


@pytest.mark.parametrize("field, value", [
    ("purpose", "training"), ("decided_by", "maintainer"), ("decided_on", "2027-02-01"),
    ("source_id", "another"), ("license", "CC-BY-NC-SA-4.0"), ("actions", []), ("actions", None),
    ("review_reference", ""),
])
def test_the_monitoring_decision_must_be_complete(committed, field, value):
    committed = copy.deepcopy(committed)
    committed["monitoring_results"][field] = value
    with pytest.raises(MonitoringDumpRefused):
        monitoring_policy(committed, "enwiki-20270101", SEEN)


def test_monitoring_never_unlocks_publication_or_an_unverified_source(committed):
    wider = copy.deepcopy(committed)
    wider["monitoring_results"]["actions"].append("publication")
    assert "publication" not in _allowed(
        monitoring_policy(wider, "enwiki-20270101", SEEN), SEEN)
    wider["source"]["terms_verified"] = False
    with pytest.raises(MonitoringDumpRefused, match="terms_not_verified"):
        monitoring_policy(wider, "enwiki-20270101", SEEN)
    del wider["monitoring_results"]
    with pytest.raises(MonitoringDumpRefused, match="admits no dumps"):
        monitoring_policy(wider, "enwiki-20270101", SEEN)


# --- live draw pages, for listing matches only ---------------------------------------------------


def test_live_draw_pages_are_admitted_without_changing_any_gate(committed):
    assert require_live_draws(committed, SEEN).endswith("#live-draw-pages-2026-12-25")
    without = {key: value for key, value in committed.items() if key != "monitoring_draws"}
    assert evaluate_gates(without, SEEN) == evaluate_gates(committed, SEEN)
    with pytest.raises(LiveDrawsRefused):
        require_live_draws(without, SEEN)


@pytest.mark.parametrize("field, value", [
    ("purpose", "results"), ("endpoint", "https://en.wikipedia.org/wiki/"),
    ("decided_by", "maintainer"), ("decided_on", "2027-02-01"), ("source_id", "another"),
    ("license", "CC-BY-NC-SA-4.0"), ("actions", []), ("actions", None), ("review_reference", ""),
])
def test_the_live_draws_decision_must_be_complete(committed, field, value):
    committed = copy.deepcopy(committed)
    committed["monitoring_draws"][field] = value
    with pytest.raises(LiveDrawsRefused):
        require_live_draws(committed, SEEN)


def test_live_draws_need_verified_terms(committed):
    committed = copy.deepcopy(committed)
    committed["source"]["terms_verified"] = False
    with pytest.raises(LiveDrawsRefused, match="terms_not_verified"):
        require_live_draws(committed, SEEN)
