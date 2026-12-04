from __future__ import annotations

import copy
from typing import Any

import pytest

from zetkin_cli.errors import ZetkinError
from zetkin_cli.event_links import (
    expected_event_counts,
    verify_event_links,
)


def test_event_relation_checks_preserve_markers_and_signup_dates() -> None:
    plan = {
        "person_ids": [10, 20],
        "account_person_id": 20,
        "expected_person": {
            "id": 20,
            "first_name": "Clara",
            "last_name": "Zetkin",
            "is_user": True,
        },
    }
    marker = "2026-08-19T20:36:12+00:00"
    before: dict[str, Any] = {
        "1/100/participants": [
            {"id": 10, "is_user": False, "reminder_sent": marker, "cancelled": None},
            {"id": 20, "is_user": True, "reminder_sent": None, "cancelled": None},
        ],
        "1/100/responses": [
            {
                "id": 20,
                "action": {
                    "id": 100,
                    "organization": {"id": 1},
                    "num_participants_available": 2,
                },
                "person": {"id": 20},
                "response_date": "2026-08-20",
            }
        ],
    }
    assert expected_event_counts(before, plan) == {"1/100": 1}
    before["1/100/participants"][0]["cancelled"] = "different"
    with pytest.raises(ZetkinError, match="Conflicting event participants"):
        expected_event_counts(before, plan)
    before["1/100/participants"][0]["cancelled"] = None
    before["1/100/participants"][1]["reminder_sent"] = marker
    assert expected_event_counts(before, plan) == {"1/100": 1}
    after = copy.deepcopy(before)
    after["1/100/participants"].pop(0)
    after["1/100/responses"][0]["action"]["num_participants_available"] = 1
    verify_event_links(before, after, plan)
    after["1/100/participants"][0]["reminder_sent"] = None
    with pytest.raises(ZetkinError, match="metadata changed"):
        verify_event_links(before, after, plan)
