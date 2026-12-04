from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from zetkin_cli import ZetkinClient, merging
from zetkin_cli.accounts import (
    account_details_preserved,
    capture_account_details,
    capture_account_profiles,
    collapse_account_profile_rows,
    expected_account_profiles,
    identify_account,
)
from zetkin_cli.errors import ZetkinError


def state(merged: bool = False) -> dict[str, Any]:
    result = {}
    for org, ids in ((1, [20] if merged else [10, 20]), (2, [20]), (3, [])):
        people = [
            {
                "id": pid,
                "ext_id": "party-1",
                "first_name": "Clara",
                "last_name": "Zetkin",
                "email": "clara@example.org",
                "phone": "+48123456789",
                "is_user": pid == 20,
            }
            for pid in ids
        ]
        selected = {}
        for person in people:
            pid = person["id"]
            orgs = [1, 2] if org == 1 and (pid == 20 or merged) else [org]
            selected[str(pid)] = {
                "person": copy.deepcopy(person),
                "connections": [
                    {
                        "organization": {"id": oid},
                        "profile": {"id": pid},
                        "role": None,
                        "follow": True,
                        "inherited": False,
                    }
                    for oid in orgs
                ],
                "fields": [],
                "tags": [],
                "notes": [],
                "timeline": [],
                "journey_instances": [],
            }
        result[str(org)] = {"people": people, "selected": selected}
    return result


def test_account_plan_retains_linked_id_and_party_data() -> None:
    before = state()
    with pytest.raises(ZetkinError, match="Linked user"):
        merging.make_plan(1, [10, 20], 10, before)
    plan = merging.make_plan(1, [10, 20], 10, before, preserve_account=True)
    assert plan["payload"]["objects"] == [20, 10]
    assert plan["expected_person"]["is_user"] is True
    assert plan["payload"]["override"]["ext_id"] == "party-1"
    assert "is_user" not in plan["payload"]["override"]
    merging.verify_merge(plan, before, state(True), 20)
    with pytest.raises(ZetkinError, match="account-linked contact ID"):
        merging.verify_merge(plan, before, state(True), 10)
    after = state(True)
    after["1"]["selected"]["20"]["person"]["is_user"] = False
    with pytest.raises(ZetkinError, match="fields changed"):
        merging.verify_merge(plan, before, after, 20)
    before["1"]["selected"]["10"]["person"]["is_user"] = True
    with pytest.raises(ZetkinError, match="exactly one"):
        merging.make_plan(1, [10, 20], 10, before, preserve_account=True)


def test_account_identification_rejects_ambiguous_or_conflicting_users() -> None:
    user = {"id": 77, "email": "clara@example.org", "phone": "+48123456789"}
    contact = {"email": user["email"], "phone": user["phone"]}
    assert identify_account(contact, [json.dumps(user)]) == 77
    for users in (
        [],
        [user, {**user, "id": 88}],
        [{**user, "email": "other@example.org"}, {**user, "id": 88, "phone": "999"}],
    ):
        with pytest.raises(ZetkinError):
            identify_account(contact, [json.dumps(row) for row in users])


def test_account_collection_retries_only_malformed_reads() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        assert request.method == "GET" and request.url.path == "/api2/orgs/1/users"
        calls += 1
        return httpx.Response(200, json={"data": None if calls == 1 else [{"id": 77}]})

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as http,
        ZetkinClient(session_cookie="cookie", http_client=http) as client,
    ):
        assert capture_account_profiles(client, [1]) == {"1": ['{"id": 77}']}
        assert calls == 2


@pytest.mark.parametrize("account", [False, True])
def test_activity_owner_retains_tags_and_event_history(account: bool) -> None:
    before, after = state(), state(True)
    for data in (before, after):
        for scope in data.values():
            for row in scope["people"]:
                row["is_user"] = account and row["id"] == 20
            for pid, detail in scope["selected"].items():
                detail["person"]["is_user"] = account and pid == "20"
                if pid == "20":
                    detail["tags"] = [{"id": 90, "value": "original"}]
                    detail["timeline"] = [
                        {
                            "event": "action",
                            "timestamp": "2026-01-01T00:00:00Z",
                            "data": {
                                "action": {
                                    "id": 100,
                                    "organization": {"id": 2},
                                    "title": "Original event",
                                    "contact": {"id": 20, "name": "Clara Zetkin"},
                                }
                            },
                        }
                    ]
    plan = merging.make_plan(
        1, [10, 20], 10, before, preserve_account=account, preserve_activity=True
    )
    assert plan["payload"]["objects"] == [20, 10]
    merging.verify_merge(plan, before, after, 20)
    for resource in ("tags", "timeline"):
        lost = copy.deepcopy(after)
        lost["2"]["selected"]["20"][resource] = []
        with pytest.raises(ZetkinError, match=resource):
            merging.verify_merge(plan, before, lost, 20)
    with pytest.raises(ZetkinError, match="contact ID"):
        merging.verify_merge(plan, before, after, 30)
    before["1"]["selected"]["10"]["timeline"] = before["1"]["selected"]["20"][
        "timeline"
    ]
    with pytest.raises(ZetkinError, match="one timeline owner"):
        merging.make_plan(
            1, [10, 20], 10, before, preserve_account=account, preserve_activity=True
        )


def test_party_email_preference_preserves_account_identity() -> None:
    before = state()
    before["1"]["people"][0]["email"] = "party@example.org"
    before["1"]["selected"]["10"]["person"]["email"] = "party@example.org"
    with pytest.raises(ZetkinError, match="email"):
        merging.make_plan(1, [10, 20], 10, before, preserve_account=True)
    plan = merging.make_plan(
        1, [10, 20], 10, before, preserve_account=True, prefer_primary_fields=("email",)
    )
    assert plan["payload"]["objects"] == [20, 10]
    assert plan["payload"]["override"]["email"] == "party@example.org"
    assert before["1"]["selected"]["20"]["person"]["email"] == "clara@example.org"
    after = state(True)
    for scope in after.values():
        for row in scope["people"]:
            row["email"] = "party@example.org"
        for detail in scope["selected"].values():
            detail["person"]["email"] = "party@example.org"
    merging.verify_merge(plan, before, after, 20)
    with pytest.raises(ZetkinError, match="party source"):
        merging.make_plan(
            1,
            [10, 20],
            10,
            before,
            preserve_account=True,
            prefer_primary_fields=("ext_id",),
        )


def test_three_contacts_preserve_account_tags_and_custom_fields() -> None:
    before, after = state(), state(True)
    config = {"id": 71, "slug": "member"}
    for org in ("1", "2"):
        source = copy.deepcopy(before[org]["selected"]["20"])
        source["person"].update(id=30, is_user=False)
        for conn in source["connections"]:
            conn["profile"]["id"] = 30
            if conn["organization"]["id"] == 2:
                conn["follow"] = False
        before[org]["people"].append(copy.deepcopy(source["person"]))
        before[org]["selected"]["30"] = source
    for scope in before.values():
        for detail in scope["selected"].values():
            linked = detail["person"]["id"] == 20
            detail["person"]["member"] = None if linked else "yes"
            detail["fields"] = [] if linked else [{"field": config, "value": "yes"}]
    before["2"]["selected"]["30"]["tags"] = [{"id": 90, "value": "keep"}]
    timeline = [
        {
            "event": "action",
            "timestamp": "2026-01-01",
            "data": {"action": {"id": 101, "organization": {"id": 2}}},
        }
    ]
    before["2"]["selected"]["20"]["timeline"] = copy.deepcopy(timeline)
    plan = merging.make_plan(
        1, [10, 30, 20], 10, before, preserve_account=True, preserve_activity=True
    )
    assert plan["payload"]["objects"][0] == 20
    assert plan["expected_person"]["member"] == "yes"
    for scope in after.values():
        for row in scope["people"]:
            row["member"] = "yes"
        for detail in scope["selected"].values():
            detail["person"]["member"] = "yes"
            detail["fields"] = [{"field": config, "value": "yes"}]
    after["2"]["selected"]["20"]["tags"] = [{"id": 90, "value": "keep"}]
    after["2"]["selected"]["20"]["timeline"] = copy.deepcopy(timeline)
    merging.verify_merge(plan, before, after, 20)
    after["2"]["selected"]["20"]["connections"][0]["follow"] = False
    with pytest.raises(ZetkinError, match="connections"):
        merging.verify_merge(plan, before, after, 20)


@pytest.mark.parametrize("count", [2, 3])
def test_contact_matching_handles_missing_party_ids_without_inventing_one(
    count: int,
) -> None:
    before, after = state(), state(True)
    for data in (before, after):
        for scope in data.values():
            for person in scope["people"]:
                person.update(ext_id=None, is_user=False)
            for detail in scope["selected"].values():
                detail["person"].update(ext_id=None, is_user=False)
    ids = [10, 20]
    if count == 3:
        third = copy.deepcopy(before["1"]["selected"]["10"])
        third["person"]["id"] = 30
        third["connections"][0]["profile"]["id"] = 30
        before["1"]["people"].append(copy.deepcopy(third["person"]))
        before["1"]["selected"]["30"] = third
        ids.append(30)
    plan = merging.make_plan(1, ids, 10, before, match_by_contact=True)
    assert plan["expected_person"]["ext_id"] is None
    assert plan["payload"]["override"]["ext_id"] is None
    merging.verify_merge(plan, before, after, 20)
    other = {**before["1"]["people"][0], "id": 99}
    before["1"]["people"].append(other)
    with pytest.raises(ZetkinError, match="every record"):
        merging.make_plan(1, ids, 10, before, match_by_contact=True)


def test_contact_matched_execution_finds_survivor_among_unassigned_contacts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    posted = False

    def capture(*args: Any) -> dict[str, Any]:
        data = state(posted)
        for scope in data.values():
            for row in scope["people"]:
                row.update(ext_id=None, is_user=False)
            for detail in scope["selected"].values():
                detail["person"].update(ext_id=None, is_user=False)
        data["1"]["people"].append(
            {
                "id": 99,
                "ext_id": None,
                "first_name": "Rosa",
                "last_name": "Luxemburg",
                "email": "rosa@example.org",
                "is_user": False,
            }
        )
        return data

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posted
        assert request.method == "POST"
        assert json.loads(request.content)["override"]["ext_id"] is None
        posted = True
        return httpx.Response(200, json={"data": {"id": 20}})

    def orgs(*args: Any) -> list[int]:
        return [1, 2, 3]

    def details(*args: Any) -> None:
        pass

    monkeypatch.setattr(merging, "organization_ids", orgs)
    monkeypatch.setattr(merging, "capture", capture)
    monkeypatch.setattr(merging, "capture_details", details)
    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as http,
        ZetkinClient(
            session_cookie="cookie", session_merge_org_id=1, http_client=http
        ) as client,
    ):
        result = merging._run_merge(  # pyright: ignore[reportPrivateUsage]
            client,
            1,
            [10, 20],
            10,
            tmp_path,
            True,
            {"organization_ids": [1, 2, 3]},
            match_by_contact=True,
        )
        assert result["status"] == "verified" and result["survivor_id"] == 20


def test_contact_matching_rejects_namesakes_and_conflicting_party_ids() -> None:
    before = state()
    before["1"]["selected"]["10"]["person"]["email"] = "other@example.org"
    with pytest.raises(ZetkinError, match="Full name and email"):
        merging.make_plan(
            1, [10, 20], 10, before, match_by_contact=True, preserve_account=True
        )


def test_same_login_profile_rows_can_collapse_without_changing_user_data() -> None:
    before = state()
    before["1"]["selected"]["10"]["person"]["is_user"] = True
    plan = merging.make_plan(
        1, [10, 20], 10, before, preserve_account=True, same_account_profiles=True
    )
    assert plan["account_person_id"] == 10 and plan["linked_person_ids"] == [10, 20]
    user = {"id": 77, "first_name": "Clara", "email": "clara@example.org"}
    row = json.dumps(user)
    profiles = {"1": [row, row], "2": [row], "3": []}
    collapsed = collapse_account_profile_rows(profiles, before, {10, 20}, 77)
    assert collapsed == {"1": [row], "2": [row], "3": []}
    details_before = {"1": {"unavailable_status": 500}}
    details_after = {"1": {"data": {**user, "email_is_verified": True}}}
    assert account_details_preserved(details_before, details_after, 77, user)
    details_after["1"]["data"]["email"] = "changed@example.org"
    assert not account_details_preserved(details_before, details_after, 77, user)
    with pytest.raises(ZetkinError, match="identical account data"):
        collapse_account_profile_rows(
            {
                **profiles,
                "1": [row, json.dumps({**user, "email": "other@example.org"})],
            },
            before,
            {10, 20},
            77,
        )


def test_only_proven_duplicate_scopes_can_record_unreadable_account_details() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "/orgs/1/" in request.url.path:
            return httpx.Response(500, json={"error": "Duplicate profile rows"})
        return httpx.Response(
            200, json={"data": {"id": 77, "email": "clara@example.org"}}
        )

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as http,
        ZetkinClient(session_cookie="cookie", http_client=http) as client,
    ):
        result = capture_account_details(client, [1, 2], 77, frozenset({1}))
        assert result["1"]["unavailable_status"] == 500
        assert result["2"]["data"]["id"] == 77
        with pytest.raises(ZetkinError):
            capture_account_details(client, [1], 77)


def test_merge_extends_account_visibility_only_to_existing_contact_scopes() -> None:
    before = state()
    # Regional contact exists, while its duplicate's login profile is root-only.
    before["2"]["selected"] = {"10": before["1"]["selected"]["10"]}
    user = {"id": 77, "email": "clara@example.org"}
    other = json.dumps({"id": 88}, sort_keys=True)
    row = json.dumps(user, sort_keys=True, ensure_ascii=False)
    profiles = {"1": [other, row], "2": [other], "3": []}
    expected = expected_account_profiles(profiles, before, {20}, 77, user)
    assert expected == {"1": [other, row], "2": sorted([other, row]), "3": []}
    assert profiles["2"] == [other]
    # A pre-existing account row must not be duplicated.
    profiles["2"].append(row)
    assert expected_account_profiles(profiles, before, {20}, 77, user) == profiles


@pytest.mark.parametrize(
    ("first", "last", "preferred"),
    [("Clára", "Zetkin", "first_name"), ("Clara", "Zetkin Smith", "last_name")],
)
def test_dual_channels_allow_reviewed_name_variants(
    first: str, last: str, preferred: str
) -> None:
    before = state()
    for scope in before.values():
        if "20" in scope["selected"]:
            person = scope["selected"]["20"]["person"]
            person.update(first_name=first, last_name=last)
    plan = merging.make_plan(
        1,
        [10, 20],
        10,
        before,
        match_by_contact=True,
        contact_match_field="email-phone",
        preserve_account=True,
        prefer_primary_fields=(preferred,),
    )
    assert (
        plan["expected_person"][preferred]
        == before["1"]["selected"]["10"]["person"][preferred]
    )
    before["1"]["selected"]["20"]["person"]["first_name"] = "Other"
    with pytest.raises(ZetkinError, match="compatible given and family names"):
        merging.make_plan(
            1,
            [10, 20],
            10,
            before,
            match_by_contact=True,
            contact_match_field="email-phone",
            preserve_account=True,
            prefer_primary_fields=(preferred,),
        )


def test_phone_merge_without_party_id_requires_reviewed_import_email() -> None:
    before = state()
    for scope in before.values():
        for person in scope["people"]:
            person["ext_id"] = None
        for detail in scope["selected"].values():
            detail["person"]["ext_id"] = None
            if detail["person"]["is_user"]:
                detail["person"]["email"] = "login@example.org"
    options: dict[str, Any] = dict(
        match_by_contact=True,
        contact_match_field="phone",
        preserve_account=True,
        prefer_primary_fields=("email",),
    )
    with pytest.raises(ZetkinError, match="authoritative party ID"):
        merging.make_plan(1, [10, 20], 10, before, **options)
    plan = merging.make_plan(
        1, [10, 20], 10, before, **options, reviewed_import_source=True
    )
    assert plan["reviewed_import_source"] and plan["expected_person"]["ext_id"] is None
    assert plan["expected_person"]["email"] == "clara@example.org"
    with pytest.raises(ZetkinError, match="Reviewed import source"):
        merging.make_plan(
            1,
            [10, 20],
            10,
            before,
            match_by_contact=True,
            preserve_account=True,
            reviewed_import_source=True,
        )


def test_disjoint_event_histories_can_be_combined_with_relation_checks() -> None:
    before, after = state(), state(True)

    def event(aid: int) -> dict[str, Any]:
        return {
            "event": "action",
            "timestamp": "2026-01-01",
            "data": {
                "action": {
                    "id": aid,
                    "organization": {"id": 1},
                    "num_participants_available": 1,
                }
            },
        }

    before["1"]["selected"]["10"]["timeline"] = [event(100)]
    before["1"]["selected"]["20"]["timeline"] = [event(101)]
    plan = merging.make_plan(
        1,
        [10, 20],
        10,
        before,
        preserve_account=True,
        preserve_activity=True,
        shared_timeline=True,
    )
    plan["event_counts_after"] = {"1/100": 1, "1/101": 1}
    after["1"]["selected"]["20"]["timeline"] = [event(101), event(100)]
    merging.verify_merge(plan, before, after, 20)
    after["1"]["selected"]["20"]["timeline"].pop()
    with pytest.raises(ZetkinError, match="timeline"):
        merging.verify_merge(plan, before, after, 20)


def test_phone_identity_requires_party_anchor_and_matching_number() -> None:
    before = state()
    plan = merging.make_plan(
        1,
        [10, 20],
        10,
        before,
        match_by_contact=True,
        preserve_account=True,
        contact_match_field="phone",
    )
    assert plan["contact_identity"][-1] == "48123456789"
    before["1"]["selected"]["10"]["person"]["ext_id"] = None
    with pytest.raises(ZetkinError, match="authoritative party ID"):
        merging.make_plan(
            1,
            [10, 20],
            10,
            before,
            match_by_contact=True,
            preserve_account=True,
            contact_match_field="phone",
        )
    before = state()
    before["1"]["selected"]["10"]["person"]["ext_id"] = "other-party"
    with pytest.raises(ZetkinError, match="Different party IDs"):
        merging.make_plan(
            1, [10, 20], 10, before, match_by_contact=True, preserve_account=True
        )


def test_shared_timeline_requires_identical_history_and_correct_event_count() -> None:
    before, after = state(), state(True)
    event: dict[str, Any] = {
        "event": "action",
        "timestamp": "2026-08-23",
        "data": {
            "action": {
                "id": 100,
                "organization": {"id": 1},
                "num_participants_available": 2,
            }
        },
    }
    for detail in before["1"]["selected"].values():
        detail["timeline"] = [copy.deepcopy(event)]
    plan = merging.make_plan(
        1,
        [10, 20],
        10,
        before,
        preserve_account=True,
        preserve_activity=True,
        shared_timeline=True,
    )
    plan["event_counts_after"] = {"1/100": 1}
    event["data"]["action"]["num_participants_available"] = 1
    after["1"]["selected"]["20"]["timeline"] = [event]
    merging.verify_merge(plan, before, after, 20)
    event["data"]["action"]["num_participants_available"] = 2
    with pytest.raises(ZetkinError, match="participant count"):
        merging.verify_merge(plan, before, after, 20)
    before["1"]["selected"]["10"]["timeline"][0]["timestamp"] = "different"
    with pytest.raises(ZetkinError, match="Conflicting event timeline"):
        merging.make_plan(
            1,
            [10, 20],
            10,
            before,
            preserve_account=True,
            preserve_activity=True,
            shared_timeline=True,
        )


@pytest.mark.parametrize("account_changed", [False, True])
def test_account_merge_verifies_credentials_profile_before_and_after(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, account_changed: bool
) -> None:
    posted = False
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posted, calls
        assert request.method == "POST"
        assert json.loads(request.content)["objects"] == [20, 10]
        posted = True
        calls += 1
        return httpx.Response(200, json={"data": {"id": 20}})

    def orgs(*args: Any) -> list[int]:
        return [1, 2, 3]

    def capture(*args: Any) -> dict[str, Any]:
        return state(posted)

    def capture_details(*args: Any) -> None:
        pass

    def profiles(*args: Any) -> dict[str, list[str]]:
        value = {"id": 77, "email": "clara@example.org", "phone": "+48123456789"}
        if posted and account_changed:
            value["email"] = "unexpected@example.org"
        return {str(org): [json.dumps(value)] for org in (1, 2, 3)}

    def details(
        client: ZetkinClient, org_ids: list[int], user_id: int
    ) -> dict[str, Any]:
        assert org_ids == [1, 2] and user_id == 77
        return {str(org): {"id": 77, "email_is_verified": True} for org in org_ids}

    monkeypatch.setattr(merging, "organization_ids", orgs)
    monkeypatch.setattr(merging, "capture", capture)
    monkeypatch.setattr(merging, "capture_details", capture_details)
    monkeypatch.setattr(merging, "capture_account_profiles", profiles)
    monkeypatch.setattr(merging, "capture_account_details", details)
    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as http,
        ZetkinClient(
            session_cookie="cookie", session_merge_org_id=1, http_client=http
        ) as client,
    ):
        if account_changed:
            with pytest.raises(ZetkinError, match="Account data"):
                merging._run_merge(  # pyright: ignore[reportPrivateUsage]
                    client,
                    1,
                    [10, 20],
                    10,
                    tmp_path,
                    True,
                    {"organization_ids": [1, 2, 3]},
                    preserve_account=True,
                )
            assert not list(tmp_path.rglob("verified.json"))
        else:
            result = merging._run_merge(  # pyright: ignore[reportPrivateUsage]
                client,
                1,
                [10, 20],
                10,
                tmp_path,
                True,
                {"organization_ids": [1, 2, 3]},
                preserve_account=True,
            )
            assert result["status"] == "verified" and result["survivor_id"] == 20
            assert (Path(result["journal"]) / "linked-account-after.json").exists()
        assert calls == 1
