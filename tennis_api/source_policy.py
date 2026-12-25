"""Fail-closed evaluation of the historical source policy's permission gates.

The decision record lives in ``docs/data/historical_source_policy.json``. This
module derives which restricted actions that record's *evidence* supports; it
never reads the declared ``allowed_actions`` flags, an owner's source selection or
a free-access announcement as permission. It validates declarations only: it does
not contact the source, authenticate correspondence or retrieve any data.

Two kinds of source are understood. A GitHub repository (the default kind) needs
a rights-holder approval. A Wikimedia dump (``kind: "wikimedia_dump"``) is pinned
to one dated English Wikipedia dump and may instead rely on its open licence,
through a licence grant the owner records for that dump. Only licences listed in
``_LICENSE_ACTIONS`` can back a grant, so a NonCommercial licence never can. Any
other kind is blocked.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path
import re
from typing import Any, Mapping
from urllib.parse import SplitResult, urlsplit

MONITORING_PURPOSE = "results_for_monitoring_released_model_only"
LIVE_DRAWS_PURPOSE = "list_matches_before_play_for_monitoring_only"
LIVE_DRAWS_ENDPOINT = "https://en.wikipedia.org/w/api.php"
RESTRICTED_ACTIONS = ("automated_ingestion", "publication", "paid_prize_pool_use")
_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_RIGHTS_HOLDER = "rights_holder"
_VERIFIED_ACCESS = "verified_at_pinned_revision"
_RESTRICTED_EVIDENCE_PREFIX = "restricted:"
_GITHUB_REPOSITORY = "github_repository"
_WIKIMEDIA_DUMP = "wikimedia_dump"
_DUMP_REVISION = re.compile(r"enwiki-(\d{8})")
_DUMP_HOST = "dumps.wikimedia.org"
# Licences whose own text grants an action without a rights-holder approval, and
# the legal-code URLs that identify each. A licence grant can name only these.
_LICENSE_ACTIONS: Mapping[str, frozenset[str]] = {
    "CC-BY-SA-4.0": frozenset(RESTRICTED_ACTIONS),
}
_LICENSE_URLS: Mapping[str, frozenset[str]] = {
    "CC-BY-SA-4.0": frozenset(
        {
            "https://creativecommons.org/licenses/by-sa/4.0/legalcode",
            "https://creativecommons.org/licenses/by-sa/4.0/legalcode.en",
        }
    ),
}
_TEXT_SUFFIXES = ("", ".MD", ".MARKDOWN", ".RST", ".TXT")  # compared upper-cased
_README_NAMES = frozenset(f"README{suffix}" for suffix in _TEXT_SUFFIXES)
_LICENSE_NAMES = frozenset(
    f"{stem}{suffix}" for stem in ("LICENSE", "LICENCE", "COPYING") for suffix in _TEXT_SUFFIXES
)


@dataclass(frozen=True)
class GateDecision:
    """Whether one restricted action is supported, with every unmet requirement."""

    action: str
    allowed: bool
    unmet: tuple[str, ...]


def load_policy(path: Path) -> dict[str, Any]:
    """Read a policy record; the caller chooses the path, nothing is fetched."""
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError("source policy must be a JSON object")
    return loaded


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value.strip() else None


def _date(value: object) -> date | None:
    text = _text(value)
    if text is None:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _split(url: str) -> SplitResult | None:
    """Parse a URL; a malformed one (for example an unmatched bracket) is unmet."""
    try:
        return urlsplit(url)
    except ValueError:
        return None


def _repository_path(repository: object) -> tuple[str, str] | None:
    """Owner and name of a ``https://github.com/<owner>/<name>`` repository."""
    text = _text(repository)
    if text is None:
        return None
    parts = _split(text)
    if parts is None:
        return None
    segments = [s for s in parts.path.split("/") if s]
    if (
        parts.scheme != "https"
        or parts.netloc != "github.com"
        or parts.query
        or parts.fragment
        or len(segments) != 2
    ):
        return None
    return segments[0], segments[1]


def _pinned(
    evidence: object,
    repository: tuple[str, str] | None,
    revision: str,
    file_names: frozenset[str],
) -> bool:
    """README/license evidence must name the file at the reviewed revision.

    Only the URL path counts: ``github.com/<owner>/<name>/blob/<sha>/<file>`` or
    ``raw.githubusercontent.com/<owner>/<name>/<sha>/<file>``. A revision in the
    query or fragment, another repository, or a different file does not pin it.
    """
    if not isinstance(evidence, Mapping) or repository is None:
        return False
    url = _text(evidence.get("url"))
    if url is None or _date(evidence.get("retrieved_on")) is None:
        return False
    parts = _split(url)
    if parts is None or parts.scheme != "https" or parts.query or parts.fragment:
        return False
    segments = parts.path.split("/")[1:]
    if parts.netloc == "github.com" and segments[2:3] == ["blob"]:
        segments = segments[:2] + segments[3:]
    elif parts.netloc != "raw.githubusercontent.com":
        return False
    return (
        len(segments) == 4
        and (segments[0], segments[1]) == repository
        and segments[2] == revision
        and segments[3].upper() in file_names
    )


def _github_unmet(source: Mapping[str, Any]) -> list[str]:
    unmet: list[str] = []
    repository = _repository_path(source.get("repository"))
    revision = _text(source.get("revision"))
    if source.get("access_status") != _VERIFIED_ACCESS:
        unmet.append("source_access_not_verified")
    if revision is None or _FULL_SHA.fullmatch(revision) is None:
        unmet.append("no_full_immutable_revision")
        revision = None
    if source.get("terms_verified") is not True:
        unmet.append("terms_not_verified")
    if _text(source.get("license")) is None or _text(source.get("license_url")) is None:
        unmet.append("license_not_recorded")
    if revision is None or not _pinned(
        source.get("readme_evidence"), repository, revision, _README_NAMES
    ):
        unmet.append("readme_not_pinned")
    if revision is None or not _pinned(
        source.get("license_evidence"), repository, revision, _LICENSE_NAMES
    ):
        unmet.append("license_not_pinned")
    return unmet


def _dump_date(revision: object) -> date | None:
    """The date of an ``enwiki-YYYYMMDD`` dump identifier, or ``None``."""
    text = _text(revision)
    match = _DUMP_REVISION.fullmatch(text) if text is not None else None
    if match is None:
        return None
    stamp = match.group(1)
    try:
        return date(int(stamp[:4]), int(stamp[4:6]), int(stamp[6:]))
    except ValueError:
        return None


def _dump_pinned(evidence: object, revision: str, dumped_on: date) -> bool:
    """Dump evidence must be that dump's own directory, seen once it existed.

    Only ``https://dumps.wikimedia.org/enwiki/<YYYYMMDD>/`` counts. Another wiki,
    another date, a ``latest`` alias, a query or fragment, or a retrieval date
    before the dump date does not pin it.
    """
    if not isinstance(evidence, Mapping):
        return False
    url = _text(evidence.get("url"))
    seen = _date(evidence.get("retrieved_on"))
    if url is None or seen is None or seen < dumped_on:
        return False
    parts = _split(url)
    if parts is None or parts.scheme != "https" or parts.query or parts.fragment:
        return False
    wiki, _, stamp = revision.partition("-")
    return parts.netloc == _DUMP_HOST and parts.path.rstrip("/") == f"/{wiki}/{stamp}"


def _license_evidenced(source: Mapping[str, Any]) -> bool:
    """The licence is a grantable one and its legal code was read on a date."""
    license_id = _text(source.get("license"))
    license_url = _text(source.get("license_url"))
    evidence = source.get("license_evidence")
    if license_id is None or license_url is None or not isinstance(evidence, Mapping):
        return False
    return (
        license_url in _LICENSE_URLS.get(license_id, frozenset())
        and evidence.get("url") == license_url
        and _date(evidence.get("retrieved_on")) is not None
    )


def _wikimedia_unmet(source: Mapping[str, Any]) -> list[str]:
    unmet: list[str] = []
    dumped_on = _dump_date(source.get("revision"))
    if source.get("access_status") != _VERIFIED_ACCESS:
        unmet.append("source_access_not_verified")
    if dumped_on is None:
        unmet.append("no_pinned_dump")
    if source.get("terms_verified") is not True or _text(source.get("terms_url")) is None:
        unmet.append("terms_not_verified")
    if _text(source.get("license")) is None or _text(source.get("license_url")) is None:
        unmet.append("license_not_recorded")
    if dumped_on is None or not _dump_pinned(
        source.get("dump_evidence"), str(source.get("revision")), dumped_on
    ):
        unmet.append("dump_not_pinned")
    if not _license_evidenced(source):
        unmet.append("license_not_evidenced")
    return unmet


def _valid_license_grant(
    grant: object,
    action: str,
    source: Mapping[str, Any],
    source_id: str | None,
    revision: str | None,
    as_of: date,
) -> bool:
    """An owner-recorded grant that the pinned dump's licence covers the action."""
    if not isinstance(grant, Mapping):
        return False
    actions = grant.get("actions")
    license_id = _text(source.get("license"))
    decided = _date(grant.get("decided_on"))
    return (
        grant.get("decided_by") == "project_owner"
        and source_id is not None
        and grant.get("source_id") == source_id
        and revision is not None
        and grant.get("source_revision") == revision
        and license_id is not None
        and grant.get("license") == license_id
        and action in _LICENSE_ACTIONS.get(license_id, frozenset())
        and isinstance(actions, list)
        and action in actions
        and _text(grant.get("review_reference")) is not None
        and decided is not None
        and decided <= as_of
    )


def _valid_approval(
    approval: object,
    action: str,
    source_id: str | None,
    revision: str | None,
    as_of: date,
) -> bool:
    if not isinstance(approval, Mapping):
        return False
    actions = approval.get("actions")
    granted = _date(approval.get("granted_on"))
    expires_raw = approval.get("expires_on")
    expires = _date(expires_raw)
    evidence = _text(approval.get("evidence_reference"))
    return (
        approval.get("grantor") == _RIGHTS_HOLDER
        and source_id is not None
        and approval.get("source_id") == source_id
        and isinstance(actions, list)
        and action in actions
        and revision is not None
        and approval.get("source_revision") == revision
        and evidence is not None
        and evidence.startswith(_RESTRICTED_EVIDENCE_PREFIX)
        and evidence[len(_RESTRICTED_EVIDENCE_PREFIX):].strip() != ""
        and granted is not None
        and granted <= as_of
        and (expires_raw is None or (expires is not None and as_of <= expires))
    )


def evaluate_gates(policy: Mapping[str, Any], as_of: date) -> dict[str, GateDecision]:
    """Derive restricted-action permissions from verified evidence only.

    A GitHub source needs verified access at a full 40-character revision,
    verified terms with a recorded license, README and license evidence pinned to
    that revision, and an unexpired rights-holder approval naming the source id,
    the action and the revision, with its evidence held in restricted storage.

    A Wikimedia dump source needs verified access to one ``enwiki-YYYYMMDD`` dump,
    verified terms, a grantable licence whose legal code was read, evidence that
    names that dump's own directory, and a licence grant the project owner
    recorded for the source id, the dump and the action. The grant counts only
    if the licence itself covers the action (``_LICENSE_ACTIONS``).

    An approval or grant recorded for another source never carries over, even at
    the same revision (a fork shares its upstream's commits). Anything else,
    including selection, cost, declared flags or an unknown source kind, leaves
    the action blocked.
    """
    source = policy.get("source")
    permissions = policy.get("permissions")
    source = source if isinstance(source, Mapping) else {}
    permissions = permissions if isinstance(permissions, Mapping) else {}
    approvals = permissions.get("approvals")
    approvals = approvals if isinstance(approvals, list) else []
    grants = permissions.get("license_grants")
    grants = grants if isinstance(grants, list) else []
    kind = source.get("kind", _GITHUB_REPOSITORY)
    source_id = _text(source.get("id"))
    decisions: dict[str, GateDecision] = {}
    if kind not in (_GITHUB_REPOSITORY, _WIKIMEDIA_DUMP):
        for action in RESTRICTED_ACTIONS:
            decisions[action] = GateDecision(action, False, ("unsupported_source_kind",))
        return decisions
    wikimedia = kind == _WIKIMEDIA_DUMP
    source_unmet = _wikimedia_unmet(source) if wikimedia else _github_unmet(source)
    revision = _text(source.get("revision")) if not source_unmet else None
    for action in RESTRICTED_ACTIONS:
        unmet = list(source_unmet)
        if wikimedia:
            if not any(
                _valid_license_grant(item, action, source, source_id, revision, as_of)
                for item in grants
            ):
                unmet.append("no_valid_license_grant")
        elif not any(
            _valid_approval(item, action, source_id, revision, as_of) for item in approvals
        ):
            unmet.append("no_valid_rights_holder_approval")
        decisions[action] = GateDecision(action, not unmet, tuple(unmet))
    return decisions


def license_grant_reference(
    policy: Mapping[str, Any], action: str, as_of: date
) -> str | None:
    """The review reference of the owner's licence grant that allows ``action``.

    ``None`` unless ``evaluate_gates`` allows the action for a Wikimedia dump
    source; the reference is taken from the first grant that is valid for the
    pinned dump on ``as_of``. Nothing is fetched.
    """
    source = policy.get("source")
    permissions = policy.get("permissions")
    if not isinstance(source, Mapping) or not isinstance(permissions, Mapping):
        return None
    if source.get("kind") != _WIKIMEDIA_DUMP or action not in RESTRICTED_ACTIONS:
        return None
    if not evaluate_gates(policy, as_of)[action].allowed:
        return None
    grants = permissions.get("license_grants")
    source_id = _text(source.get("id"))
    revision = _text(source.get("revision"))
    for grant in grants if isinstance(grants, list) else []:
        if _valid_license_grant(grant, action, source, source_id, revision, as_of):
            return _text(grant.get("review_reference"))
    return None


class MonitoringDumpRefused(PermissionError):
    """The policy does not admit this dump as a source of results for monitoring."""


def monitoring_policy(
    policy: Mapping[str, Any], revision: str, as_of: date
) -> dict[str, Any]:
    """The policy as it applies to one newer dump used only for monitoring.

    ``policy["monitoring_results"]`` records the owner's decision to take the
    results that monitor a released model from newer monthly dumps of the
    selected source. This copies the policy with that one dump, its directory
    and the grant that decision stands for in place of the pinned ones, so
    every gate still judges it, and never grants ``publication``. The committed
    policy itself keeps its pinned dump: training, evaluation and release read
    that one and refuse any other.
    """
    source = policy.get("source")
    record = policy.get("monitoring_results")
    permissions = policy.get("permissions")
    if not all(isinstance(item, Mapping) for item in (source, record, permissions)):
        raise MonitoringDumpRefused("the source policy admits no dumps for monitoring")
    assert isinstance(source, Mapping) and isinstance(record, Mapping)
    assert isinstance(permissions, Mapping)
    dumped_on, pinned_on = _dump_date(revision), _dump_date(source.get("revision"))
    actions = record.get("actions")
    if (
        source.get("kind") != _WIKIMEDIA_DUMP
        or record.get("purpose") != MONITORING_PURPOSE
        or not isinstance(actions, list)
    ):
        raise MonitoringDumpRefused("the source policy admits no dumps for monitoring")
    if dumped_on is None or dumped_on.day != 1 or pinned_on is None or dumped_on <= pinned_on:
        raise MonitoringDumpRefused(
            f"{revision} is not a monthly dump (enwiki-YYYYMM01) newer than the pinned one"
        )
    stamp = dumped_on.strftime("%Y%m%d")
    grant = {key: record.get(key) for key in (
        "decided_by", "decided_on", "source_id", "license", "review_reference")}
    derived = {
        **policy,
        "source": {
            **source,
            "revision": revision,
            "dump_evidence": {
                "url": f"https://{_DUMP_HOST}/enwiki/{stamp}/",
                "retrieved_on": as_of.isoformat(),
            },
        },
        "permissions": {**permissions, "license_grants": [{
            **grant,
            "source_revision": revision,
            "actions": [action for action in actions if action != "publication"],
        }]},
    }
    unmet = evaluate_gates(derived, as_of)["automated_ingestion"].unmet
    if unmet:
        raise MonitoringDumpRefused(f"{revision} is not admitted: " + ", ".join(unmet))
    return derived


class LiveDrawsRefused(PermissionError):
    """The policy does not admit reading live draw pages."""


def require_live_draws(policy: Mapping[str, Any], as_of: date) -> str:
    """The review reference of the decision to read live draw pages.

    ``policy["monitoring_draws"]`` records the owner's decision to read the
    live draw articles of the selected source for one purpose: listing matches
    before they are played, for monitoring. It is judged like a licence grant
    on the reviewed source and gives no dataset gate anything: results,
    training and evaluation still come from dumps only.
    """
    source = policy.get("source")
    record = policy.get("monitoring_draws")
    if (
        not isinstance(source, Mapping)
        or not isinstance(record, Mapping)
        or source.get("kind") != _WIKIMEDIA_DUMP
        or record.get("purpose") != LIVE_DRAWS_PURPOSE
        or record.get("endpoint") != LIVE_DRAWS_ENDPOINT
    ):
        raise LiveDrawsRefused("the source policy does not admit live draw pages")
    unmet = _wikimedia_unmet(source)
    revision = _text(source.get("revision"))
    grant = {**record, "source_revision": revision}
    if not _valid_license_grant(
        grant, "automated_ingestion", source, _text(source.get("id")), revision, as_of
    ):
        unmet.append("no_valid_license_grant")
    if unmet:
        raise LiveDrawsRefused("live draw pages are not admitted: " + ", ".join(unmet))
    return str(record["review_reference"])


def declared_actions_exceed_evidence(
    policy: Mapping[str, Any], as_of: date
) -> tuple[str, ...]:
    """Name declared ``allowed_actions`` that the evidence does not support."""
    permissions = policy.get("permissions")
    declared = permissions.get("allowed_actions") if isinstance(permissions, Mapping) else None
    declared = declared if isinstance(declared, Mapping) else {}
    decisions = evaluate_gates(policy, as_of)
    return tuple(
        action
        for action, value in declared.items()
        if value is not False
        and not (action in decisions and decisions[action].allowed and value is True)
    )
