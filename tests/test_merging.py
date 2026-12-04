from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from zetkin_cli import AsyncZetkinClient, ZetkinClient, merging
from zetkin_cli.errors import ZetkinError, ZetkinTransportError
from zetkin_cli.models import JsonValue


def person(pid: int) -> dict[str, Any]:
    return {
        "id": pid,
        "first_name": "Clara",
        "last_name": "Zetkin",
        "ext_id": "party-1",
        "email": "clara@example.org",
        "phone": "+48123456789",
        "is_user": False,
    }


def detail(pid: int, orgs: tuple[int, ...]) -> dict[str, Any]:
    return {
        "person": person(pid),
        "connections": [
            {
                "organization": {"id": org, "title": str(org)},
                "profile": {"id": pid, "name": "Clara Zetkin"},
                "role": None,
                "follow": True,
                "inherited": False,
            }
            for org in orgs
        ],
        "fields": [{"field": {"id": 50, "slug": "member"}, "value": "yes"}],
        "tags": [],
        "notes": [],
        "timeline": [],
        "journey_instances": [],
    }


def states() -> tuple[dict[str, Any], dict[str, Any]]:
    before = {
        "1": {
            "people": [person(10), person(20)],
            "selected": {"10": detail(10, (1,)), "20": detail(20, (1, 2, 3))},
        },
        "2": {"people": [person(20)], "selected": {"20": detail(20, (2, 3))}},
        "3": {"people": [person(20)], "selected": {"20": detail(20, (3,))}},
        "4": {"people": [], "selected": {}},
    }
    after = {
        "1": {"people": [person(30)], "selected": {"30": detail(30, (1, 2, 3))}},
        "2": {"people": [person(30)], "selected": {"30": detail(30, (2, 3))}},
        "3": {"people": [person(30)], "selected": {"30": detail(30, (3,))}},
        "4": {"people": [], "selected": {}},
    }
    return before, after


def test_plan_and_verification_preserve_all_org_scopes() -> None:
    before, after = states()
    plan = merging.make_plan(1, [10, 20], 10, before)
    assert plan["party_id"] == "party-1"
    assert plan["visibility_before"] == {"1": [10, 20], "2": [20], "3": [20], "4": []}
    merging.verify_merge(plan, before, after, 30)


@pytest.mark.parametrize(
    "change",
    ["lost_child", "added_branch", "lost_connection", "party_id", "custom_field"],
)
def test_verification_detects_organization_or_data_loss(change: str) -> None:
    before, after = states()
    plan = merging.make_plan(1, [10, 20], 10, before)
    if change == "lost_child":
        after["3"] = {"people": [], "selected": {}}
    elif change == "added_branch":
        after["4"] = copy.deepcopy(after["3"])
    elif change == "lost_connection":
        after["1"]["selected"]["30"]["connections"].pop()
    elif change == "party_id":
        after["1"]["selected"]["30"]["person"]["ext_id"] = "wrong"
    else:
        after["3"]["selected"]["30"]["fields"][0]["value"] = "no"
    with pytest.raises(ZetkinError):
        merging.verify_merge(plan, before, after, 30)


@pytest.mark.parametrize(
    "change",
    ["conflict", "user", "activity", "foreign", "extra_party_id", "no_party_id"],
)
def test_unsafe_pairs_are_rejected_before_writing(change: str) -> None:
    before, _ = states()
    p = before["1"]["selected"]["10"]["person"]
    if change == "conflict":
        p["email"] = "different@example.org"
    elif change == "user":
        p["is_user"] = True
    elif change == "activity":
        before["2"]["selected"]["20"]["notes"].append({"id": 99})
    elif change == "foreign":
        before["1"]["selected"]["20"]["connections"].append(
            detail(20, (99,))["connections"][0]
        )
    elif change == "extra_party_id":
        before["1"]["people"].append(person(99))
    else:
        p["ext_id"] = None
    with pytest.raises(ZetkinError):
        merging.make_plan(1, [10, 20], 10, before)


def test_browser_merge_opt_in_still_blocks_other_writes() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"data": person(30)})

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as http,
        ZetkinClient(
            session_cookie="cookie", session_merge_org_id=1, http_client=http
        ) as client,
    ):
        payload: dict[str, JsonValue] = {
            "objects": [10, 20],
            "override": {"ext_id": "party-1"},
            "type": "person",
        }
        client.request("POST", "/orgs/1/merges", json=payload)
        assert len(calls) == 1
        for method, path, version, body in (
            ("POST", "/orgs/2/merges", 1, payload),
            ("POST", "/orgs/1/merges", 2, payload),
            ("PATCH", "/orgs/1/people/10", 1, {}),
            ("DELETE", "/orgs/1/people/10", 1, None),
            ("POST", "/orgs/1/merges", 1, {**payload, "type": "user"}),
            ("POST", "/orgs/1/merges", 1, {**payload, "objects": [10, 10]}),
            ("POST", "/orgs/1/merges", 1, {**payload, "override": {"id": 10}}),
        ):
            with pytest.raises(ValueError, match="read-only"):
                client.request(
                    method, path, version=version, json=cast(JsonValue, body)
                )
        assert len(calls) == 1


@pytest.mark.asyncio
async def test_async_browser_merge_scope() -> None:
    with pytest.raises(ValueError, match="read-only"):
        async with AsyncZetkinClient(
            session_cookie="cookie", session_merge_org_id=1
        ) as client:
            await client.request(
                "POST",
                "/orgs/2/merges",
                json={"type": "person", "objects": [10, 20], "override": {}},
            )


def test_post_timeout_is_journaled_and_never_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before, _ = states()
    snapshot = tmp_path / "snapshot"
    people_dir = snapshot / "datasets/v1/orgs/1"
    people_dir.mkdir(parents=True)
    (people_dir / "people.json").write_text(json.dumps([person(10), person(20)]))
    (snapshot / "manifest.json").write_text(
        json.dumps(
            {
                "root_organization_id": 1,
                "status": "complete",
                "organization_ids": [1, 2, 3, 4],
            }
        )
    )

    def verified(path: Path) -> int:
        return 1

    def org_ids(client: ZetkinClient, root: int) -> list[int]:
        return [1, 2, 3, 4]

    def capture(
        client: ZetkinClient, orgs: list[int], ids: list[int]
    ) -> dict[str, Any]:
        return before

    monkeypatch.setattr(merging, "verify_backup", verified)
    monkeypatch.setattr(merging, "organization_ids", org_ids)
    monkeypatch.setattr(merging, "capture", capture)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("Timed out", request=request)

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as http,
        ZetkinClient(
            session_cookie="cookie", session_merge_org_id=1, http_client=http
        ) as client,
        pytest.raises(ZetkinTransportError),
    ):
        merging.run_merge(
            client,
            1,
            [10, 20],
            10,
            tmp_path / "journals",
            execute=True,
            backup=snapshot,
        )
    assert calls == 1
    journal = next((tmp_path / "journals").iterdir())
    assert (journal / "before.json").exists()
    assert (
        json.loads((journal / "unverified.json").read_text())["automatic_retry"]
        is False
    )
    assert journal.stat().st_mode & 0o777 == 0o700
    assert (journal / "before.json").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("execute", [False, True])
def test_complete_workflow_with_three_levels_and_unrelated_branch(
    tmp_path: Path, execute: bool
) -> None:
    before, after = states()
    snapshot = tmp_path / "snapshot"
    people_dir = snapshot / "datasets/v1/orgs/1"
    people_dir.mkdir(parents=True)
    (people_dir / "people.json").write_text(json.dumps(before["1"]["people"]))
    (snapshot / "manifest.json").write_text(
        json.dumps(
            {
                "root_organization_id": 1,
                "status": "complete",
                "organization_ids": [1, 2, 3, 4],
            }
        )
    )
    (snapshot / "SHA256SUMS").write_text(
        "".join(
            f"{hashlib.sha256(path.read_bytes()).hexdigest()}  "
            f"{path.relative_to(snapshot)}\n"
            for path in (snapshot / "manifest.json", people_dir / "people.json")
        )
    )
    post_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_count
        parts = request.url.path.strip("/").split("/")
        if request.method == "POST":
            assert parts == ["api", "orgs", "1", "merges"]
            assert json.loads(request.content)["objects"] == [10, 20]
            post_count += 1
            # The response ID deliberately does not identify the survivor.
            return httpx.Response(201, json={"data": {"id": 999}})
        assert request.method == "GET"
        if parts[-1] == "sub_organizations":
            assert "recursive" in request.url.params
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": 2, "sub_orgs": [{"id": 3, "sub_orgs": []}]},
                        {"id": 4, "sub_orgs": []},
                    ]
                },
            )
        scope = (after if post_count else before)[parts[2]]
        if len(parts) == 4:
            # Production currently fails for explicit p/pp, even though its
            # default full-list endpoint works.
            assert "p" not in request.url.params
            assert "pp" not in request.url.params
            data = scope["people"]
        else:
            record = scope["selected"][parts[4]]
            data = record["person" if len(parts) == 5 else parts[5]]
        return httpx.Response(200, json={"data": data})

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as http,
        ZetkinClient(
            session_cookie="cookie",
            session_merge_org_id=1 if execute else None,
            http_client=http,
        ) as client,
    ):
        result = merging.run_merge(
            client,
            1,
            [10, 20],
            10,
            tmp_path / "journals",
            execute=execute,
            backup=snapshot,
        )
    assert post_count == int(execute)
    assert result["status"] == ("verified" if execute else "planned")
    if execute:
        assert result["survivor_id"] == 30
        assert (Path(result["journal"]) / "verified.json").exists()


@pytest.mark.parametrize("execute", [False, True])
def test_batch_stops_on_failure_and_verifies_backup_only_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, execute: bool
) -> None:
    calls: list[list[int]] = []
    backups: list[list[int]] = []

    def load_backup(path: Path | None, root: int, ids: list[int]) -> dict[str, Any]:
        backups.append(ids)
        return {"organization_ids": [1, 2, 3, 4]}

    def merge(
        client: ZetkinClient,
        root: int,
        ids: list[int],
        primary: int,
        destination: Path,
        write: bool,
        manifest: dict[str, Any],
        baseline: merging.MergeBaseline | None = None,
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
        calls.append(ids)
        assert write == execute
        if len(calls) == 2:
            raise ZetkinError("Connection lost after the second POST")
        return {
            "plan": {"party_id": "party-1"},
            "status": "verified",
            "survivor_id": ids[0],
            "journal": str(destination / "merge-1"),
        }

    monkeypatch.setattr(merging, "_load_backup", load_backup)
    monkeypatch.setattr(merging, "_run_merge", merge)
    with (
        ZetkinClient(session_cookie="cookie") as client,
        pytest.raises(ZetkinError, match="Connection lost"),
    ):
        merging.run_batch_merge(
            client,
            1,
            [{"ids": [10, 20]}, {"ids": [30, 40]}, {"ids": [50, 60]}],
            tmp_path / "batches",
            execute=execute,
            backup=tmp_path / "backup",
        )
    assert calls == [[10, 20], [30, 40]]
    assert backups == ([[10, 20, 30, 40, 50, 60]] if execute else [])
    batch = next((tmp_path / "batches").iterdir())
    report = json.loads((batch / "report.json").read_text())
    assert report["status"] == "halted"
    assert len(report["completed"]) == 1
    assert report["automatic_retry"] is False


def test_overlapping_batch_pairs_are_rejected_before_network(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        pytest.fail("Overlapping candidates must be rejected before network access")

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as http,
        ZetkinClient(session_cookie="cookie", http_client=http) as client,
        pytest.raises(ZetkinError, match="overlap"),
    ):
        merging.run_batch_merge(
            client,
            1,
            [{"ids": [10, 20]}, {"ids": [20, 30]}],
            tmp_path,
            execute=True,
            backup=tmp_path / "missing",
        )


@pytest.mark.parametrize(
    "case", ["fresh", "stale", "unrelated_change", "activity_added"]
)
def test_verified_baseline_rechecks_details_and_detects_unrelated_changes(
    tmp_path: Path, case: str
) -> None:
    before, after = states()
    if case == "unrelated_change":
        unrelated = {**person(99), "ext_id": "party-99"}
        before["1"]["people"].append(unrelated)
    if case == "activity_added":
        before["3"]["selected"]["20"]["notes"] = [{"id": 7}]
    baseline = merging.MergeBaseline(
        state=before, verified_at=0 if case == "stale" else merging.monotonic()
    )
    posts = 0
    before_list_reads = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posts, before_list_reads
        parts = request.url.path.strip("/").split("/")
        if request.method == "POST":
            posts += 1
            return httpx.Response(200, json={"data": {"id": 999}})
        if parts[-1] == "sub_organizations":
            data = [{"id": 2, "sub_orgs": [{"id": 3}]}, {"id": 4}]
        else:
            scope = (after if posts else before)[parts[2]]
            if len(parts) == 4:
                if not posts:
                    before_list_reads += 1
                data = scope["people"]
            else:
                detail = scope["selected"][parts[4]]
                data = detail["person" if len(parts) == 5 else parts[5]]
        return httpx.Response(200, json={"data": data})

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as http,
        ZetkinClient(
            session_cookie="cookie", session_merge_org_id=1, http_client=http
        ) as client,
    ):
        if case in {"unrelated_change", "activity_added"}:
            with pytest.raises(ZetkinError):
                merging._run_merge(  # pyright: ignore[reportPrivateUsage]
                    client,
                    1,
                    [10, 20],
                    10,
                    tmp_path,
                    True,
                    {"organization_ids": [1, 2, 3, 4]},
                    baseline,
                )
        else:
            result = merging._run_merge(  # pyright: ignore[reportPrivateUsage]
                client,
                1,
                [10, 20],
                10,
                tmp_path,
                True,
                {"organization_ids": [1, 2, 3, 4]},
                baseline,
            )
            assert result["status"] == "verified"
            assert result["plan"]["lists_from_preceding_verified_merge"] == (
                case == "fresh"
            )
            assert baseline.state == after
    assert posts == (0 if case == "activity_added" else 1)
    assert before_list_reads == (4 if case == "stale" else 0)
