"""Offline contact quality checks and lossless combination of compatible fields."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Any

from .errors import ZetkinError

OPAQUE_FIELDS = {"id", "is_user", "ext_id", "membershipstatus", "county", "gender"}


def clean_value(field: str, value: Any) -> Any:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or field in OPAQUE_FIELDS:
        return value
    if field in {"first_name", "last_name"}:
        return " ".join(value.split()) or None
    return value.strip() or None


def combine_compatible_people(
    people: list[dict[str, Any]],
    primary: dict[str, Any],
    *,
    allow_missing_party_id: bool = False,
) -> dict[str, Any]:
    """Fill blanks and normalize whitespace, never choose conflicting values."""
    if any(person.get("is_user") for person in people):
        raise ZetkinError("Linked user accounts require separate review")
    result = {}
    for field in sorted(set().union(*(person.keys() for person in people)) - {"id"}):
        values = []
        for person in people:
            value = clean_value(field, person.get(field))
            if value is not None and value not in values:
                values.append(value)
        if len(values) > 1:
            raise ZetkinError(f"Conflicting nonempty values in {field}")
        result[field] = values[0] if values else None
    if (not primary.get("ext_id") and not allow_missing_party_id) or result.get(
        "ext_id"
    ) != clean_value("ext_id", primary.get("ext_id")):
        raise ZetkinError("Compatible combination must preserve the party ID")
    result["is_user"] = False
    return result


def matches_expected(actual: dict[str, Any], expected: dict[str, Any]) -> bool:
    data = {key: value for key, value in actual.items() if key != "id"}
    if set(data) != set(expected):
        return False
    return all(
        data[field] in (None, "") if value is None else data[field] == value
        for field, value in expected.items()
    )


def audit_quality(state: dict[str, Any], root: int) -> dict[str, Any]:
    people = state[str(root)]["people"]
    visible: dict[int, list[int]] = defaultdict(list)
    by_scope: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for org, scope in state.items():
        ids = [person["id"] for person in scope["people"]]
        if len(ids) != len(set(ids)):
            raise ZetkinError(f"Repeated contact ID in organization {org}")
        for person in scope["people"]:
            visible[person["id"]].append(int(org))
            by_scope[person["id"]].append(person)
    root_ids = {person["id"] for person in people}
    if set(visible) - root_ids:
        raise ZetkinError("A child contact is missing from the root collection")
    issues: list[dict[str, Any]] = []
    formatting = []
    party_groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    completeness = Counter()

    def issue(kind: str, person: dict[str, Any], **extra: Any) -> None:
        issues.append(
            {
                "kind": kind,
                "person_id": person["id"],
                "name": f"{person.get('first_name', '')} {person.get('last_name', '')}",
                "organization_ids": visible[person["id"]],
                **extra,
            }
        )

    for person in people:
        if person.get("ext_id"):
            party_groups[person["ext_id"]].append(person)
        patch = {}
        for field, value in person.items():
            if field in OPAQUE_FIELDS or not isinstance(value, str) or not value:
                continue
            cleaned = clean_value(field, value)
            if cleaned is not None and value != cleaned:
                patch[field] = cleaned
        if patch:
            formatting.append(
                {
                    "person_id": person["id"],
                    "organization_ids": visible[person["id"]],
                    "before": {field: person[field] for field in patch},
                    "patch": patch,
                    "is_user": person.get("is_user", False),
                }
            )
        for field in (
            "email",
            "phone",
            "city",
            "zip_code",
            "county",
            "membershipstatus",
            "ext_id",
        ):
            if clean_value(field, person.get(field)) is None:
                completeness[field] += 1
        email = clean_value("email", person.get("email"))
        phone = clean_value("phone", person.get("phone"))
        alt_phone = clean_value("alt_phone", person.get("alt_phone"))
        if not email and not phone and not alt_phone:
            issue("no_contact_channel", person)
        if email and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            issue("email_syntax_review", person, value=email)
        for field in ("phone", "alt_phone"):
            value = clean_value(field, person.get(field))
            if value:
                digits = re.sub(r"\D", "", value)
                if (
                    len(digits) < 7
                    or len(digits) > 15
                    or not re.fullmatch(r"[+\d\s()./-]+", value)
                ):
                    issue("phone_format_review", person, field=field, value=value)
        postcode = clean_value("zip_code", person.get("zip_code"))
        if postcode and not re.fullmatch(r"\d{2}-\d{3}", postcode):
            issue(
                "postcode_country_review",
                person,
                value=postcode,
                country=person.get("country"),
                city=person.get("city"),
            )
        status = person.get("membershipstatus")
        if status not in (None, "", "czlonek", "okres_wstepny", "sympatyk"):
            issue("unknown_membership_status", person, value=status)
        if status in ("czlonek", "okres_wstepny") and not person.get("ext_id"):
            issue("member_missing_party_id", person)
        for scoped in by_scope[person["id"]]:
            differing = [
                field
                for field in person.keys() | scoped.keys()
                if clean_value(field, person.get(field))
                != clean_value(field, scoped.get(field))
            ]
            if differing:
                issue("scoped_data_difference", person, fields=sorted(differing))

    candidates = []
    deferred = []
    for party_id, rows in sorted(party_groups.items()):
        if len(rows) < 2:
            continue
        ids = sorted(person["id"] for person in rows)
        primary = next(person for person in rows if person["id"] == ids[0])
        group = {
            "ids": ids,
            "party_id": party_id,
            "name": f"{primary['first_name']} {primary['last_name']}",
        }
        if len(rows) != 2:
            deferred.append({**group, "reason": "more_than_two_records"})
            continue
        try:
            expected = combine_compatible_people(
                [scoped for person_id in ids for scoped in by_scope[person_id]], primary
            )
        except ZetkinError as exc:
            deferred.append({**group, "reason": str(exc)})
            continue
        candidates.append(
            {
                **group,
                "compatible_fields": True,
                "expected_person": expected,
                "changed_fields": sorted(
                    field
                    for field, value in expected.items()
                    if primary.get(field) != value
                ),
                "metadata_check_required": True,
            }
        )
    return {
        "root_organization_id": root,
        "people_count": len(people),
        "organization_counts": {
            org: len(scope["people"]) for org, scope in state.items()
        },
        "missing_fields": dict(completeness),
        "formatting_patch_count": len(formatting),
        "formatting_patches": formatting,
        "issue_counts": dict(Counter(row["kind"] for row in issues)),
        "issues": issues,
        "compatible_party_id_candidates": candidates,
        "deferred_party_id_groups": deferred,
        "limitations": [
            "Syntax checks cannot prove that contact details are current or reachable.",
            "Missing country prevents assuming Polish postal codes or phone numbers.",
            "Account-linked merges need independently verified account links.",
        ],
    }
