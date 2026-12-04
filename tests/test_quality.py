from __future__ import annotations

import copy
from typing import Any

import pytest

from zetkin_cli.errors import ZetkinError
from zetkin_cli.merging import make_plan, verify_merge
from zetkin_cli.quality import (
    audit_quality,
    combine_compatible_people,
    matches_expected,
)


def people() -> list[dict[str, Any]]:
    return [
        {
            "id": 1,
            "ext_id": "party-1",
            "first_name": "Clara",
            "last_name": "Zetkin",
            "email": "clara@example.org",
            "phone": "+48123456789",
            "city": "",
            "zip_code": "",
            "is_user": False,
        },
        {
            "id": 2,
            "ext_id": "party-1",
            "first_name": "Clara",
            "last_name": "Zetkin",
            "email": "clara@example.org",
            "phone": "+48123456789",
            "city": "Poznań",
            "zip_code": None,
            "is_user": False,
        },
    ]


def test_blank_serializations_and_single_nonempty_value_combine_without_guessing() -> (
    None
):
    rows = people()
    combined = combine_compatible_people(rows, rows[0])
    assert combined["city"] == "Poznań"
    assert combined["zip_code"] is None
    assert combined["ext_id"] == "party-1"
    assert matches_expected({"id": 1, **combined, "zip_code": ""}, combined)
    assert not matches_expected({"id": 1, **combined, "city": "Kraków"}, combined)


@pytest.mark.parametrize(
    "field,value",
    [
        ("email", "different@example.org"),
        ("phone", "987654321"),
        ("first_name", "Clarissa"),
        ("ext_id", "party-2"),
        ("is_user", True),
    ],
)
def test_compatible_combination_rejects_conflicts_and_accounts(
    field: str, value: Any
) -> None:
    rows = people()
    rows[1][field] = value
    with pytest.raises(ZetkinError):
        combine_compatible_people(rows, rows[0])


def test_quality_audit_plans_formatting_without_inventing_contact_or_country_data() -> (
    None
):
    rows = people()
    rows[0].update(
        first_name=" Clara ",
        last_name=" Zetkin ",
        email="",
        phone="",
        zip_code="2518",
        country=None,
    )
    rows[1]["ext_id"] = None
    state = {
        "10": {"people": rows, "selected": {}},
        "11": {"people": [rows[1]], "selected": {}},
    }
    before = copy.deepcopy(state)
    result = audit_quality(state, 10)
    assert state == before
    assert result["formatting_patch_count"] == 1
    assert result["formatting_patches"][0]["patch"] == {
        "first_name": "Clara",
        "last_name": "Zetkin",
    }
    assert result["issue_counts"]["no_contact_channel"] == 1
    assert result["issue_counts"]["postcode_country_review"] == 1
    assert rows[0]["zip_code"] == "2518" and rows[0]["country"] is None


def test_compatible_merge_preserves_filled_fields_and_organization_visibility() -> None:
    rows = people()

    def detail(row: dict[str, Any], orgs: list[int]) -> dict[str, Any]:
        return {
            "person": row,
            "connections": [
                {
                    "profile": {"id": row["id"]},
                    "organization": {"id": org},
                    "role": None,
                    "follow": True,
                    "inherited": False,
                }
                for org in orgs
            ],
            "fields": [],
            "tags": [],
            "notes": [],
            "timeline": [],
            "journey_instances": [],
        }

    before = {
        "10": {
            "people": rows,
            "selected": {"1": detail(rows[0], [10]), "2": detail(rows[1], [10, 11])},
        },
        "11": {"people": [rows[1]], "selected": {"2": detail(rows[1], [11])}},
    }
    with pytest.raises(ZetkinError, match="Conflicting person data"):
        make_plan(10, [1, 2], 1, before)
    plan = make_plan(10, [1, 2], 1, before, compatible_fields=True)
    merged = {"id": 1, **plan["expected_person"]}
    after: dict[str, Any] = {
        "10": {"people": [merged], "selected": {"1": detail(merged, [10, 11])}},
        "11": {"people": [merged], "selected": {"1": detail(merged, [11])}},
    }
    verify_merge(plan, before, after, 1)
    assert merged["city"] == "Poznań" and merged["zip_code"] is None
    after["11"]["selected"]["1"]["person"] = {**merged, "city": ""}
    with pytest.raises(ZetkinError, match="Person fields changed"):
        verify_merge(plan, before, after, 1)
