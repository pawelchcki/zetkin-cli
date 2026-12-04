"""Read-only checks of organization-scoped account data."""

from __future__ import annotations

import json
from typing import Any

from .client import ZetkinClient
from .errors import ZetkinError, ZetkinHTTPError


def capture_account_profiles(
    client: ZetkinClient, orgs: list[int]
) -> dict[str, list[str]]:
    output = {}
    for org in orgs:
        rows = []
        for page in range(1, 1001):
            result = None
            for _attempt in range(3):
                result = client.request(
                    "GET",
                    f"/orgs/{org}/users",
                    version=2,
                    params={"page": page, "size": 100},
                )
                if result.status_code == 200 and isinstance(result.data, list):
                    break
            assert result is not None
            if result.status_code != 200 or not isinstance(result.data, list):
                raise ZetkinError(
                    f"Cannot verify organization {org} user accounts, page {page}: "
                    f"HTTP {result.status_code}, {type(result.data).__name__}"
                )
            values = [
                json.dumps(row, sort_keys=True, ensure_ascii=False)
                for row in result.data
            ]
            if values and set(values) <= set(rows):
                raise ZetkinError("Organization users pagination repeated a page")
            rows.extend(values)
            if len(result.data) < 100:
                break
        else:
            raise ZetkinError("Organization users pagination did not finish")
        output[str(org)] = sorted(rows)
    return output


def identify_account(person: dict[str, Any], profiles: list[str]) -> int:
    users = [json.loads(value) for value in profiles]
    matches = []
    for field in ("email", "phone"):
        value = person.get(field)
        if not value:
            continue
        ids = {
            row["id"]
            for row in users
            if row.get(field)
            and str(row[field]).strip().casefold() == str(value).strip().casefold()
        }
        if ids:
            matches.append(ids)
    if (
        not matches
        or any(len(ids) != 1 for ids in matches)
        or len(set.union(*matches)) != 1
    ):
        raise ZetkinError(
            "Linked contact does not match exactly one scoped user account"
        )
    return next(iter(matches[0]))


def capture_account_details(
    client: ZetkinClient,
    orgs: list[int],
    user_id: int,
    duplicate_profile_orgs: frozenset[int] = frozenset(),
) -> dict[str, Any]:
    result = {}
    for org in orgs:
        try:
            response = client.request("GET", f"/orgs/{org}/users/{user_id}", version=2)
        except ZetkinHTTPError as error:
            if error.status_code == 500 and org in duplicate_profile_orgs:
                result[str(org)] = {
                    "unavailable_status": 500,
                    "reason": "duplicate profiles for one verified scoped account",
                }
                continue
            raise
        if (
            response.status_code != 200
            or not isinstance(response.data, dict)
            or response.data.get("id") != user_id
        ):
            raise ZetkinError("Cannot verify the linked organization account")
        result[str(org)] = {"data": response.data, "meta": response.meta}
    return result


def collapse_account_profile_rows(
    profiles: dict[str, list[str]],
    state: dict[str, Any],
    linked_person_ids: set[int],
    user_id: int,
) -> dict[str, list[str]]:
    expected = {org: list(rows) for org, rows in profiles.items()}
    for org, scope in state.items():
        visible_linked = linked_person_ids & {int(pid) for pid in scope["selected"]}
        if len(visible_linked) < 2:
            continue
        matching = [row for row in profiles[org] if json.loads(row)["id"] == user_id]
        if len(matching) < len(visible_linked) or len(set(matching)) != 1:
            raise ZetkinError(
                "Duplicate profile rows do not prove identical account data"
            )
        for _ in range(len(visible_linked) - 1):
            expected[org].remove(matching[0])
    return expected


def account_details_preserved(
    before: dict[str, Any],
    after: dict[str, Any],
    user_id: int,
    user_row: dict[str, Any],
) -> bool:
    if set(before) != set(after):
        return False
    for org, old in before.items():
        current = after[org]
        if old.get("unavailable_status") == 500:
            data = current.get("data", {})
            if data.get("id") != user_id or any(
                data.get(key) != value for key, value in user_row.items()
            ):
                return False
        elif old != current:
            return False
    return True


def expected_account_profiles(
    profiles: dict[str, list[str]],
    state: dict[str, Any],
    linked_person_ids: set[int],
    user_id: int,
    user_row: dict[str, Any],
    *,
    collapse_duplicates: bool = False,
) -> dict[str, list[str]]:
    """Account visibility follows the verified union of contact connections."""
    expected = (
        collapse_account_profile_rows(profiles, state, linked_person_ids, user_id)
        if collapse_duplicates
        else {org: list(rows) for org, rows in profiles.items()}
    )
    encoded = json.dumps(user_row, sort_keys=True, ensure_ascii=False)
    for org, scope in state.items():
        visible_linked = linked_person_ids & {int(pid) for pid in scope["selected"]}
        matching = [row for row in profiles[org] if json.loads(row)["id"] == user_id]
        if scope["selected"] and not visible_linked and not matching:
            expected[org] = sorted([*expected[org], encoded])
    return expected
