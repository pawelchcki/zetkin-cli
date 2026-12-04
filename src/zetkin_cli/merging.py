"""Journaled native merges with organization and account preservation checks.

Defaults to identical non-user pairs with the same nonempty external ID.
Explicit modes permit compatible fields or preservation of one linked account.
Conflicting data and contacts with activity require separate review.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any, cast

from .accounts import (
    account_details_preserved,
    capture_account_details,
    capture_account_profiles,
    expected_account_profiles,
    identify_account,
)
from .backup import verify_backup
from .client import ZetkinClient
from .errors import ZetkinError
from .event_links import capture_event_links, expected_event_counts, verify_event_links
from .models import JsonValue
from .quality import clean_value, combine_compatible_people, matches_expected

RESOURCES = ("connections", "fields", "tags", "notes", "timeline", "journey_instances")
ACTIVITY = ("tags", "notes", "timeline", "journey_instances")


@dataclass
class MergeBaseline:
    """Actual lists from the immediately preceding verified merge."""

    state: dict[str, Any] = field(default_factory=dict)
    verified_at: float = 0


def _fingerprint(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _save(directory: Path, name: str, value: object) -> None:
    fd = os.open(directory / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as file:
        json.dump(value, file, ensure_ascii=False, indent=2)
        file.write("\n")


def _get(client: ZetkinClient, path: str, **kwargs: Any) -> Any:
    result = client.request("GET", path, **kwargs)
    if result.status_code != 200:
        raise ZetkinError(f"Expected HTTP 200 for {path}")
    return result.data


def organization_ids(client: ZetkinClient, root: int) -> list[int]:
    ids = [root]

    def walk(rows: Any) -> None:
        if not isinstance(rows, list):
            raise ZetkinError("Invalid organization tree")
        for row in rows:
            org = row["id"]
            if org in ids:
                raise ZetkinError("Repeated organization in tree")
            ids.append(org)
            walk(row.get("sub_orgs", []))

    walk(_get(client, f"/orgs/{root}/sub_organizations", params={"recursive": ""}))
    return ids


def capture(
    client: ZetkinClient, org_ids: list[int], person_ids: list[int]
) -> dict[str, Any]:
    """Read every scope independently; never infer child visibility from the root."""
    state: dict[str, Any] = {}

    def read_people(org: int) -> Any:
        return _get(client, f"/orgs/{org}/people")

    with ThreadPoolExecutor(max_workers=6) as pool:
        collections = list(pool.map(read_people, org_ids))
    for org, people in zip(org_ids, collections, strict=True):
        # The v1 collection defaults to the full list. Explicit p/pp currently
        # times out or returns HTTP 500 on production, while the complete list
        # works. Use the same full-list request before and after the merge.
        if not isinstance(people, list):
            raise ZetkinError("Invalid people collection")
        seen = {row["id"] for row in people}
        if len(seen) != len(people):
            raise ZetkinError("People collection repeated an ID")
        state[str(org)] = {"people": people, "selected": {}}
    capture_details(client, state, person_ids)
    return state


def capture_details(
    client: ZetkinClient, state: dict[str, Any], person_ids: list[int]
) -> None:
    jobs = []
    for org, scope in state.items():
        visible = {row["id"] for row in scope["people"]}
        for person in person_ids:
            if person in visible:
                scope["selected"][str(person)] = {}
                for resource in ("person", *RESOURCES):
                    base = f"/orgs/{org}/people/{person}"
                    path = base if resource == "person" else f"{base}/{resource}"
                    jobs.append((org, str(person), resource, path))

    def read(job: tuple[str, str, str, str]) -> Any:
        resource, path = job[2:]
        data = _get(client, path)
        if resource != "person" and not isinstance(data, list):
            raise ZetkinError(f"Invalid {resource} response")
        return data

    # Only independent reads run concurrently. POST and its verification remain
    # sequential: a later merge cannot start until this one is verified.
    with ThreadPoolExecutor(max_workers=6) as pool:
        for job, data in zip(jobs, pool.map(read, jobs), strict=True):
            org, person, resource, _ = job
            state[org]["selected"][person][resource] = data


def _connections(details: list[dict[str, Any]]) -> set[str]:
    return {
        _fingerprint({k: v for k, v in row.items() if k != "profile"})
        for detail in details
        for row in detail["connections"]
    }


def _activity_values(
    details: list[dict[str, Any]], resource: str, plan: dict[str, Any], survivor: int
) -> list[str]:
    values = []
    for detail in details:
        for source in detail[resource]:
            row = json.loads(_fingerprint(source))
            if resource == "timeline":
                if plan.get("shared_timeline"):
                    row["data"]["action"].pop("num_participants_available", None)
                contact = row["data"]["action"].get("contact")
                if contact and contact["id"] in plan["person_ids"]:
                    contact["id"] = survivor
                    expected = plan["expected_person"]
                    contact["name"] = (
                        f"{expected['first_name']} {expected['last_name']}"
                    )
            values.append(_fingerprint(row))
    return (
        sorted(set(values))
        if resource == "tags" or plan.get("shared_timeline")
        else sorted(values)
    )


def _resolved_connections(
    details: list[dict[str, Any]], account_person_id: int | None
) -> set[str]:
    grouped: dict[int, set[str]] = {}
    account_settings: dict[int, str] = {}
    for detail in details:
        for row in detail["connections"]:
            org = row["organization"]["id"]
            value = _fingerprint(
                {key: val for key, val in row.items() if key != "profile"}
            )
            grouped.setdefault(org, set()).add(value)
            if detail["person"]["id"] == account_person_id:
                account_settings[org] = value
    result = set()
    for org, values in grouped.items():
        if len(values) == 1:
            result.update(values)
            continue
        without_follow = {
            _fingerprint(
                {
                    key: value
                    for key, value in json.loads(row).items()
                    if key != "follow"
                }
            )
            for row in values
        }
        if org not in account_settings or len(without_follow) != 1:
            raise ZetkinError("Conflicting organization connection settings")
        result.add(account_settings[org])
    return result


def _combined_custom_fields(
    before: dict[str, Any], expected_person: dict[str, Any]
) -> list[dict[str, Any]]:
    fields: dict[int, dict[str, Any]] = {}
    for scope in before.values():
        for detail in scope["selected"].values():
            for row in detail["fields"]:
                config = row["field"]
                value = expected_person.get(config["slug"])
                if row["value"] not in (None, "") and row["value"] != value:
                    raise ZetkinError("Conflicting nonempty custom field values")
                fid = config["id"]
                if fid in fields and fields[fid]["field"] != config:
                    raise ZetkinError("Conflicting custom field definitions")
                if value not in (None, ""):
                    fields[fid] = {"field": config, "value": value}
    return [fields[fid] for fid in sorted(fields)]


def _field_values(rows: list[dict[str, Any]]) -> str:
    return _fingerprint(sorted(rows, key=lambda row: row["field"]["id"]))


def contact_identity(
    person: dict[str, Any], field: str = "email"
) -> tuple[str, str, str]:
    if field == "email-phone":
        email = contact_identity(person, "email")[2]
        phone = contact_identity(person, "phone")[2]
        return "email-phone", email, phone
    if field not in {"email", "phone"}:
        raise ZetkinError("Contact identity field must be email, phone, or email-phone")
    values = tuple(
        " ".join(
            unicodedata.normalize("NFC", str(person.get(field) or ""))
            .casefold()
            .split()
        )
        for field in ("first_name", "last_name", field)
    )
    if field == "phone":
        digits = re.sub(r"\D", "", values[2])
        if (
            not all(values)
            or not 7 <= len(digits) <= 15
            or not re.fullmatch(r"[+\d\s()./-]+", values[2])
        ):
            raise ZetkinError("Phone matching requires a full name and a valid phone")
        return values[0], values[1], digits
    if not all(values) or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", values[2]):
        raise ZetkinError(
            "Contact matching requires full names and a valid nonempty email"
        )
    return values[0], values[1], values[2]


def _compatible_contact_names(primary: dict[str, Any], other: dict[str, Any]) -> bool:
    def fold(value: str) -> str:
        return " ".join(
            "".join(
                char
                for char in unicodedata.normalize("NFKD", value.casefold())
                if not unicodedata.combining(char)
            )
            .replace("ł", "l")
            .replace("-", " ")
            .split()
        )

    first = fold(primary["first_name"])
    last = set(fold(primary["last_name"]).split())
    other_last = set(fold(other["last_name"]).split())
    return bool(
        first
        and first == fold(other["first_name"])
        and last
        and other_last
        and (last <= other_last or other_last <= last)
    )


def make_plan(
    root: int,
    person_ids: list[int],
    primary_id: int,
    before: dict[str, Any],
    *,
    compatible_fields: bool = False,
    preserve_account: bool = False,
    preserve_activity: bool = False,
    prefer_primary_fields: tuple[str, ...] = (),
    shared_timeline: bool = False,
    match_by_contact: bool = False,
    contact_match_field: str = "email",
    same_account_profiles: bool = False,
    reviewed_import_source: bool = False,
) -> dict[str, Any]:
    if (
        not (
            len(person_ids) == 2
            or ((preserve_account or match_by_contact) and len(person_ids) == 3)
        )
        or len(set(person_ids)) != len(person_ids)
        or primary_id not in person_ids
    ):
        raise ZetkinError("Use two distinct IDs, or three with one retained account")
    root_selected = before[str(root)]["selected"]
    if set(root_selected) != {str(pid) for pid in person_ids}:
        raise ZetkinError("Both contacts must be visible in the root organization")
    primary = root_selected[str(primary_id)]["person"]
    ext_id = primary.get("ext_id")
    if not ext_id and not match_by_contact:
        raise ZetkinError("Primary contact must have a party/external ID (ext_id)")
    identity = None
    if reviewed_import_source and (
        not match_by_contact
        or contact_match_field != "phone"
        or ext_id
        or primary.get("is_user")
        or set(prefer_primary_fields) != {"email"}
    ):
        raise ZetkinError(
            "Reviewed import source requires a non-account import, phone identity, "
            "no party ID, and an explicit primary email preference"
        )
    if match_by_contact:
        if contact_match_field in {"phone", "email-phone"} and not (
            ext_id or reviewed_import_source
        ):
            raise ZetkinError("Phone matching also requires an authoritative party ID")
        identity = contact_identity(primary, contact_match_field)
        selected_people = [
            detail["person"]
            for scope in before.values()
            for detail in scope["selected"].values()
        ]
        if any(
            contact_identity(person, contact_match_field) != identity
            for person in selected_people
        ):
            raise ZetkinError("Full name and email must match on every selected record")
        if contact_match_field == "email-phone" and any(
            not _compatible_contact_names(primary, person) for person in selected_people
        ):
            raise ZetkinError(
                "Matching channels require compatible given and family names"
            )
        party_ids = {
            person.get("ext_id") for person in selected_people if person.get("ext_id")
        }
        if len(party_ids) > 1 or (party_ids and ext_id not in party_ids):
            raise ZetkinError(
                "Different party IDs cannot be resolved by contact matching"
            )
        global_matches = set()
        for row in before[str(root)]["people"]:
            try:
                if contact_identity(row, contact_match_field) == identity:
                    global_matches.add(row["id"])
            except ZetkinError:
                continue
        if global_matches != set(person_ids):
            raise ZetkinError(
                "Review every record sharing this full name and email together"
            )
    expected_person = {k: v for k, v in primary.items() if k != "id"}
    linked_ids = {
        int(pid)
        for scope in before.values()
        for pid, detail in scope["selected"].items()
        if detail["person"].get("is_user")
    }
    if same_account_profiles and (not preserve_account or len(linked_ids) != 2):
        raise ZetkinError("Same-account reconciliation requires two linked profiles")
    if preserve_account and len(linked_ids) != (2 if same_account_profiles else 1):
        raise ZetkinError(
            "Account-preserving merge requires exactly one linked contact"
        )
    if linked_ids and not preserve_account:
        raise ZetkinError("Linked user accounts require separate review")
    account_person_id = min(linked_ids) if preserve_account else None
    activity_ids = {
        int(pid)
        for scope in before.values()
        for pid, detail in scope["selected"].items()
        if any(detail[resource] for resource in ACTIVITY)
    }
    timeline_ids = {
        int(pid)
        for scope in before.values()
        for pid, detail in scope["selected"].items()
        if detail["timeline"]
    }
    if shared_timeline and (
        not preserve_account or not preserve_activity or len(person_ids) not in (2, 3)
    ):
        raise ZetkinError(
            "Shared event history requires reviewed contacts with one account"
        )
    if preserve_activity and (
        not activity_ids or (len(timeline_ids) > 1 and not shared_timeline)
    ):
        raise ZetkinError("Activity preservation requires exactly one timeline owner")
    activity_person_id = None
    if preserve_activity:
        activity_person_id = (
            account_person_id if preserve_account else min(timeline_ids or activity_ids)
        )
    if (
        preserve_activity
        and timeline_ids
        and timeline_ids != {activity_person_id}
        and not shared_timeline
    ):
        raise ZetkinError(
            "Account and activity must belong to the same retained contact"
        )
    if preserve_account and any(
        bool(detail["person"].get("is_user")) != (int(pid) in linked_ids)
        for scope in before.values()
        for pid, detail in scope["selected"].items()
    ):
        raise ZetkinError("Inconsistent account marker across organizations")
    allowed_primary_fields = {
        "first_name",
        "last_name",
        "email",
        "phone",
        "alt_phone",
        "zip_code",
        "city",
        "street_address",
        "co_address",
        "country",
    }
    if set(prefer_primary_fields) - allowed_primary_fields or (
        prefer_primary_fields and primary.get("is_user")
    ):
        raise ZetkinError("Reviewed field preferences require an unlinked party source")
    if any(
        clean_value(field, primary.get(field)) is None
        for field in prefer_primary_fields
    ):
        raise ZetkinError("Cannot prefer a blank party-source value")
    if (
        compatible_fields
        or preserve_account
        or preserve_activity
        or prefer_primary_fields
        or match_by_contact
    ):
        expected_person = combine_compatible_people(
            [
                {
                    **detail["person"],
                    **({"is_user": False} if preserve_account else {}),
                    **{field: primary[field] for field in prefer_primary_fields},
                }
                for scope in before.values()
                for detail in scope["selected"].values()
            ],
            primary,
            allow_missing_party_id=match_by_contact and not ext_id,
        )
        expected_person["is_user"] = preserve_account
    if shared_timeline:
        assert account_person_id is not None
        comparison_plan = {
            "person_ids": person_ids,
            "expected_person": expected_person,
            "shared_timeline": True,
        }
        for scope in before.values():
            events: dict[tuple[int, int], str] = {}
            for detail in scope["selected"].values():
                for entry in detail["timeline"]:
                    action = entry["data"]["action"]
                    key = (action["organization"]["id"], action["id"])
                    value = _activity_values(
                        [{"timeline": [entry]}],
                        "timeline",
                        comparison_plan,
                        account_person_id,
                    )[0]
                    if key in events and events[key] != value:
                        raise ZetkinError("Conflicting event timeline entries")
                    events[key] = value
    matching_ids = {
        row["id"] for row in before[str(root)]["people"] if row.get("ext_id") == ext_id
    }
    if (not match_by_contact and matching_ids != set(person_ids)) or (
        match_by_contact and ext_id and not matching_ids <= set(person_ids)
    ):
        raise ZetkinError("External ID is also used by contacts outside this pair")
    allowed_orgs = {int(org) for org in before}
    root_fields = root_selected[str(primary_id)]["fields"]
    combine_fields = bool(
        compatible_fields
        or preserve_account
        or preserve_activity
        or prefer_primary_fields
        or match_by_contact
    )
    expected_fields = (
        _combined_custom_fields(before, expected_person)
        if combine_fields
        else root_fields
    )
    for scope in before.values():
        details = list(scope["selected"].values())
        for detail in details:
            person = detail["person"]
            if (
                not (
                    compatible_fields
                    or preserve_account
                    or preserve_activity
                    or prefer_primary_fields
                    or match_by_contact
                )
                and {k: v for k, v in person.items() if k != "id"} != expected_person
            ):
                raise ZetkinError("Conflicting person data requires separate review")
            if not combine_fields and _fingerprint(detail["fields"]) != _fingerprint(
                root_fields
            ):
                raise ZetkinError("Conflicting custom fields require separate review")
            if not preserve_activity and any(detail[resource] for resource in ACTIVITY):
                raise ZetkinError("Contacts with activity require separate review")
            if preserve_activity:
                if detail["notes"] or detail["journey_instances"]:
                    raise ZetkinError(
                        "Notes and journey history require separate review"
                    )
                if any(
                    row.get("event") != "action"
                    or not isinstance(
                        row.get("data", {}).get("action", {}).get("id"), int
                    )
                    or row.get("data", {})
                    .get("action", {})
                    .get("organization", {})
                    .get("id")
                    not in allowed_orgs
                    for row in detail["timeline"]
                ):
                    raise ZetkinError(
                        "Only action timelines are supported for preservation"
                    )
            for row in detail["connections"]:
                if row["organization"]["id"] not in allowed_orgs:
                    raise ZetkinError(
                        "A connection belongs outside the organization tree"
                    )
        _resolved_connections(details, account_person_id)
        tags: dict[int, str] = {}
        for detail in details:
            for row in detail["tags"]:
                tag_id, value = row["id"], _fingerprint(row)
                if tag_id in tags and tags[tag_id] != value:
                    raise ZetkinError("Conflicting values for the same scoped tag")
                tags[tag_id] = value
    override = {k: v for k, v in expected_person.items() if k != "is_user"}
    retained_id = account_person_id if preserve_account else activity_person_id
    ordered_ids = (
        [retained_id, *[pid for pid in person_ids if pid != retained_id]]
        if retained_id
        else person_ids
    )
    event_counts_before = {}
    if shared_timeline:
        for scope in before.values():
            for detail in scope["selected"].values():
                for entry in detail["timeline"]:
                    action = entry["data"]["action"]
                    key = f"{action['organization']['id']}/{action['id']}"
                    count = action.get("num_participants_available")
                    if type(count) is not int or (
                        key in event_counts_before and event_counts_before[key] != count
                    ):
                        raise ZetkinError("Inconsistent event availability baseline")
                    event_counts_before[key] = count
    return {
        "root_organization_id": root,
        "organization_ids": [int(org) for org in before],
        "primary_id": primary_id,
        "party_id": ext_id,
        "match_by_contact": match_by_contact,
        "contact_identity": list(identity) if identity else None,
        "contact_match_field": contact_match_field,
        "same_account_profiles": same_account_profiles,
        "linked_person_ids": sorted(linked_ids),
        "person_ids": person_ids,
        "name": f"{primary.get('first_name', '')} {primary.get('last_name', '')}",
        "payload": {"objects": ordered_ids, "override": override, "type": "person"},
        "compatible_fields": compatible_fields,
        "preserve_account": preserve_account,
        "account_person_id": account_person_id,
        "preserve_activity": preserve_activity,
        "activity_person_id": activity_person_id,
        "prefer_primary_fields": list(prefer_primary_fields),
        "shared_timeline": shared_timeline,
        "reviewed_import_source": reviewed_import_source,
        "event_counts_before": event_counts_before,
        "expected_person": expected_person,
        "expected_fields": expected_fields,
        "visibility_before": {
            org: [int(pid) for pid in scope["selected"]]
            for org, scope in before.items()
        },
        "warning": (
            "Zetkin may assign a new person ID; ext_id and all scopes must survive"
        ),
    }


def verify_merge(
    plan: dict[str, Any], before: dict[str, Any], after: dict[str, Any], survivor: int
) -> None:
    if plan.get("preserve_account") and survivor != plan["account_person_id"]:
        raise ZetkinError("Merge did not preserve the account-linked contact ID")
    if plan.get("preserve_activity") and survivor != plan["activity_person_id"]:
        raise ZetkinError("Merge did not preserve the activity owner's contact ID")
    old_ids = set(plan["person_ids"])
    primary = before[str(plan["root_organization_id"])]["selected"][
        str(plan["primary_id"])
    ]
    for org, previous in before.items():
        current = after[org]
        old_visible = len(previous["selected"])
        expected_count = len(previous["people"]) - max(0, old_visible - 1)
        if len(current["people"]) != expected_count:
            raise ZetkinError(f"Unexpected people count in organization {org}")
        current_ids = {row["id"] for row in current["people"]}
        previous_ids = {row["id"] for row in previous["people"]}
        expected_ids = (previous_ids - old_ids) | ({survivor} if old_visible else set())
        if current_ids != expected_ids:
            raise ZetkinError(f"Changed visibility or unrelated contacts in org {org}")
        selected = list(current["selected"].values())
        if len(selected) != int(bool(old_visible)):
            raise ZetkinError(f"Merged contact has wrong visibility in org {org}")
        if not selected:
            continue
        detail = selected[0]
        expected = plan.get(
            "expected_person", {k: v for k, v in primary["person"].items() if k != "id"}
        )
        fields_match = (
            matches_expected(detail["person"], expected)
            if plan.get("compatible_fields")
            or plan.get("preserve_account")
            or plan.get("preserve_activity")
            or plan.get("prefer_primary_fields")
            or plan.get("match_by_contact")
            else {k: v for k, v in detail["person"].items() if k != "id"} == expected
        )
        if not fields_match:
            raise ZetkinError(f"Person fields changed in org {org}")
        if _field_values(detail["fields"]) != _field_values(
            plan.get("expected_fields", primary["fields"])
        ):
            raise ZetkinError(f"Custom fields changed in org {org}")
        if _connections(selected) != _resolved_connections(
            list(previous["selected"].values()), plan.get("account_person_id")
        ):
            raise ZetkinError(f"Organization connections changed in org {org}")
        if plan.get("preserve_activity"):
            for resource in ACTIVITY:
                expected_values = _activity_values(
                    list(previous["selected"].values()), resource, plan, survivor
                )
                actual_values = _activity_values(selected, resource, plan, survivor)
                if expected_values != actual_values:
                    raise ZetkinError(f"Contact {resource} changed in org {org}")
            if plan.get("shared_timeline"):
                for row in detail["timeline"]:
                    action = row["data"]["action"]
                    key = f"{action['organization']['id']}/{action['id']}"
                    if (
                        action.get("num_participants_available")
                        != plan["event_counts_after"][key]
                    ):
                        raise ZetkinError(
                            "Event participant count did not match preserved links"
                        )
        elif any(detail[resource] for resource in ACTIVITY):
            raise ZetkinError(f"Unexpected activity in org {org}")


def _load_backup(
    backup: Path | None, root: int, person_ids: list[int]
) -> dict[str, Any]:
    if backup is None:
        raise ZetkinError("Execution requires --backup pointing to a verified snapshot")
    verify_backup(backup)
    manifest = json.loads((backup / "manifest.json").read_text())
    if manifest["root_organization_id"] != root or not manifest["status"].startswith(
        "complete"
    ):
        raise ZetkinError("Backup must be complete and belong to this root")
    backed_up = json.loads(
        (backup / f"datasets/v1/orgs/{root}/people.json").read_text()
    )
    if not set(person_ids) <= {row["id"] for row in backed_up}:
        raise ZetkinError("Selected contacts are missing from the backup")
    return manifest


def run_merge(
    client: ZetkinClient,
    root: int,
    person_ids: list[int],
    primary_id: int,
    destination: Path,
    *,
    execute: bool = False,
    backup: Path | None = None,
    compatible_fields: bool = False,
    preserve_account: bool = False,
    preserve_activity: bool = False,
    prefer_primary_fields: tuple[str, ...] = (),
    shared_timeline: bool = False,
    match_by_contact: bool = False,
    contact_match_field: str = "email",
    same_account_profiles: bool = False,
    reviewed_import_source: bool = False,
) -> dict[str, Any]:
    manifest = _load_backup(backup, root, person_ids) if execute else {}
    return _run_merge(
        client,
        root,
        person_ids,
        primary_id,
        destination,
        execute,
        manifest,
        compatible_fields=compatible_fields,
        preserve_account=preserve_account,
        preserve_activity=preserve_activity,
        prefer_primary_fields=prefer_primary_fields,
        shared_timeline=shared_timeline,
        match_by_contact=match_by_contact,
        contact_match_field=contact_match_field,
        same_account_profiles=same_account_profiles,
        reviewed_import_source=reviewed_import_source,
    )


def _run_merge(
    client: ZetkinClient,
    root: int,
    person_ids: list[int],
    primary_id: int,
    destination: Path,
    execute: bool,
    manifest: dict[str, Any],
    baseline: MergeBaseline | None = None,
    compatible_fields: bool = False,
    preserve_account: bool = False,
    preserve_activity: bool = False,
    prefer_primary_fields: tuple[str, ...] = (),
    shared_timeline: bool = False,
    match_by_contact: bool = False,
    contact_match_field: str = "email",
    same_account_profiles: bool = False,
    reviewed_import_source: bool = False,
) -> dict[str, Any]:
    org_ids = organization_ids(client, root)
    if execute and set(org_ids) != set(manifest["organization_ids"]):
        raise ZetkinError("Organization tree differs from the backup")
    reused = bool(
        baseline is not None
        and set(baseline.state) == {str(org) for org in org_ids}
        and monotonic() - baseline.verified_at < 30
    )
    if reused and baseline is not None:
        # Last merge's actual AFTER lists are the next merge's BEFORE lists.
        # Re-read every selected contact's full details and scoped metadata.
        # The next actual AFTER lists still check every unrelated ID as well.
        before = {
            org: {"people": scope["people"], "selected": {}}
            for org, scope in baseline.state.items()
        }
        capture_details(client, before, person_ids)
    else:
        before = capture(client, org_ids, person_ids)
    plan = make_plan(
        root,
        person_ids,
        primary_id,
        before,
        compatible_fields=compatible_fields,
        preserve_account=preserve_account,
        preserve_activity=preserve_activity,
        prefer_primary_fields=prefer_primary_fields,
        shared_timeline=shared_timeline,
        match_by_contact=match_by_contact,
        contact_match_field=contact_match_field,
        same_account_profiles=same_account_profiles,
        reviewed_import_source=reviewed_import_source,
    )
    plan["lists_from_preceding_verified_merge"] = reused
    event_links_before = None
    if shared_timeline:
        event_links_before = capture_event_links(client, before)
        plan["event_counts_after"] = expected_event_counts(event_links_before, plan)
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    journal = destination / datetime.now(UTC).strftime("merge-%Y%m%dT%H%M%S%fZ")
    journal.mkdir(mode=0o700)
    _save(journal, "before.json", before)
    _save(journal, "plan.json", plan)
    if event_links_before is not None:
        _save(journal, "event-links-before.json", event_links_before)
    accounts_before = account_details_before = accounts_expected = None
    account_user_row: dict[str, Any] = {}
    account_orgs: list[int] = []
    user_id = None
    if preserve_account:
        accounts_before = capture_account_profiles(client, org_ids)
        linked = before[str(root)]["selected"][str(plan["account_person_id"])]["person"]
        user_id = identify_account(linked, accounts_before[str(root)])
        for pid in plan["linked_person_ids"]:
            other = before[str(root)]["selected"][str(pid)]["person"]
            if identify_account(other, accounts_before[str(root)]) != user_id:
                raise ZetkinError("Linked profiles belong to different login accounts")
        account_user_row = next(
            json.loads(row)
            for row in accounts_before[str(root)]
            if json.loads(row)["id"] == user_id
        )
        accounts_expected = expected_account_profiles(
            accounts_before,
            before,
            set(plan["linked_person_ids"]),
            user_id,
            account_user_row,
            collapse_duplicates=same_account_profiles,
        )
        account_orgs = [
            int(org)
            for org, scope in before.items()
            if set(plan["linked_person_ids"]) & {int(pid) for pid in scope["selected"]}
        ]
        if same_account_profiles:
            duplicate_orgs = frozenset(
                int(org)
                for org, scope in before.items()
                if len(
                    set(plan["linked_person_ids"])
                    & {int(pid) for pid in scope["selected"]}
                )
                > 1
            )
            account_details_before = capture_account_details(
                client, account_orgs, user_id, duplicate_orgs
            )
        else:
            account_details_before = capture_account_details(
                client, account_orgs, user_id
            )
        _save(journal, "accounts-before.json", accounts_before)
        _save(journal, "linked-account-before.json", account_details_before)
        _save(
            journal,
            "linked-account-id.json",
            {"user_id": user_id, "person_id": plan["account_person_id"]},
        )
    result = {"status": "planned", "journal": str(journal), "plan": plan}
    if not execute:
        return result
    # A POST is attempted once. Errors/timeouts can mean the merge committed;
    # leave the journal intact and never retry automatically.
    _save(journal, "attempt.json", {"started_at": datetime.now(UTC).isoformat()})
    try:
        response = client.request(
            "POST", f"/orgs/{root}/merges", json=cast(JsonValue, plan["payload"])
        )
        _save(
            journal,
            "response.json",
            {"status": response.status_code, "data": response.data},
        )
        if not 200 <= response.status_code < 300:
            raise ZetkinError("Merge did not return a successful HTTP status")
        # Discover the survivor from actual root data, not the undocumented
        # response ID (which could be a merge-job ID).
        after = capture(client, org_ids, [])
        candidates = []
        for row in after[str(root)]["people"]:
            if plan.get("match_by_contact"):
                try:
                    matches = contact_identity(
                        row, plan.get("contact_match_field", "email")
                    ) == tuple(plan["contact_identity"])
                except ZetkinError:
                    matches = False
            else:
                matches = row.get("ext_id") == plan["party_id"]
            if matches:
                candidates.append(row)
        _save(journal, "after-lists.json", after)
        if len(candidates) != 1:
            raise ZetkinError(
                "Merge did not produce exactly one contact with the reviewed identity"
            )
        survivor = candidates[0]["id"]
        capture_details(client, after, [survivor])
        _save(journal, "after.json", after)
        verify_merge(plan, before, after, survivor)
        if event_links_before is not None:
            event_links_after = capture_event_links(client, after)
            _save(journal, "event-links-after.json", event_links_after)
            verify_event_links(event_links_before, event_links_after, plan)
        if preserve_account and user_id is not None:
            accounts_after = capture_account_profiles(client, org_ids)
            after_account_orgs = [
                int(org) for org, scope in after.items() if scope["selected"]
            ]
            details_after = capture_account_details(client, after_account_orgs, user_id)
            expected_details = dict(account_details_before or {})
            for org in details_after:
                if org not in expected_details:
                    expected_details[org] = expected_details[str(root)]
            _save(journal, "accounts-after.json", accounts_after)
            _save(journal, "linked-account-after.json", details_after)
            if accounts_after != accounts_expected or not account_details_preserved(
                expected_details, details_after, user_id, account_user_row
            ):
                raise ZetkinError(
                    "Account data or verification settings changed during merge"
                )
        if baseline is not None:
            baseline.state = after
            baseline.verified_at = monotonic()
        result.update(status="verified", survivor_id=survivor)
        _save(journal, "verified.json", result)
        return result
    except Exception as exc:
        _save(journal, "unverified.json", {"error": str(exc), "automatic_retry": False})
        raise


def run_batch_merge(
    client: ZetkinClient,
    root: int,
    candidates: list[dict[str, Any]],
    destination: Path,
    *,
    execute: bool = False,
    backup: Path | None = None,
    progress: Callable[[str], None] = print,
) -> dict[str, Any]:
    ids = [pid for candidate in candidates for pid in candidate["ids"]]
    if len(set(ids)) != len(ids):
        raise ZetkinError("Batch candidates overlap; each contact may occur only once")
    for candidate in candidates:
        pair = candidate["ids"]
        if not (
            len(pair) == 2
            or (
                (
                    candidate.get("preserve_account") is True
                    or candidate.get("match_by_contact") is True
                )
                and len(pair) == 3
            )
        ) or any(type(pid) is not int or pid <= 0 for pid in pair):
            raise ZetkinError(
                "Each batch candidate must contain two positive contact IDs"
            )
    manifest = _load_backup(backup, root, ids) if execute else {}
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    batch_dir = destination / datetime.now(UTC).strftime("batch-%Y%m%dT%H%M%S%fZ")
    batch_dir.mkdir(mode=0o700)
    _save(batch_dir, "candidates.json", candidates)
    report: dict[str, Any] = {
        "status": "running",
        "execute": execute,
        "journal": str(batch_dir),
        "candidate_count": len(candidates),
        "completed": [],
    }
    baseline = MergeBaseline()
    try:
        for index, candidate in enumerate(candidates, 1):
            progress(f"{index}/{len(candidates)}: {candidate.get('name', '')}")
            pair = candidate["ids"]
            # No catch-and-continue around a merge. Any preflight, network, POST,
            # or verification failure stops the entire batch for inspection.
            result = _run_merge(
                client,
                root,
                pair,
                candidate.get("primary_id", pair[0]),
                batch_dir,
                execute,
                manifest,
                baseline if execute else None,
                compatible_fields=candidate.get("compatible_fields", False),
                preserve_account=candidate.get("preserve_account", False),
                preserve_activity=candidate.get("preserve_activity", False),
                prefer_primary_fields=tuple(candidate.get("prefer_primary_fields", [])),
                shared_timeline=candidate.get("shared_timeline", False),
                match_by_contact=candidate.get("match_by_contact", False),
                contact_match_field=candidate.get("contact_match_field", "email"),
                same_account_profiles=candidate.get("same_account_profiles", False),
                reviewed_import_source=candidate.get("reviewed_import_source", False),
            )
            report["completed"].append(
                {
                    "person_ids": pair,
                    "party_id": result["plan"]["party_id"],
                    "status": result["status"],
                    "survivor_id": result.get("survivor_id"),
                    "journal": result["journal"],
                }
            )
            _save(batch_dir, f"completed-{index:04d}.json", report["completed"][-1])
            progress(f"{index}/{len(candidates)}: {result['status']}")
        report["status"] = "verified" if execute else "planned"
    except Exception as exc:
        report.update(status="halted", error=str(exc), automatic_retry=False)
        _save(batch_dir, "report.json", report)
        raise
    _save(batch_dir, "report.json", report)
    return report
