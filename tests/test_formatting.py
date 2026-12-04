from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from zetkin_cli import ZetkinClient, formatting
from zetkin_cli.errors import ZetkinError, ZetkinHTTPError
from zetkin_cli.models import JsonValue
from zetkin_cli.transport import NameWhitespacePatch


def state() -> dict[str, Any]:
    person = {
        "id": 1,
        "first_name": " Clara  ",
        "last_name": "Zetkin",
        "email": "clara@example.org",
        "is_user": True,
        "ext_id": "party-1",
    }
    detail = {
        "person": person,
        "connections": [{"organization": {"id": 10}, "profile": {"id": 1}}],
        "fields": [],
        "tags": [{"id": 3}],
        "notes": [{"id": 4, "text": "Keep this note"}],
        "timeline": [],
        "journey_instances": [],
    }
    return {
        str(org): {
            "people": [copy.deepcopy(person)],
            "selected": {"1": copy.deepcopy(detail)},
        }
        for org in (10, 11)
    }


def test_name_authorization_limits_path_fields_and_whitespace() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"data": {"id": 1}})

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as http,
        ZetkinClient(session_cookie="cookie", http_client=http) as client,
    ):
        client._transport.name_whitespace_patch = NameWhitespacePatch(  # pyright: ignore[reportPrivateUsage]
            10, 1, (("first_name", " Clara  "),)
        )
        for path, payload in [
            ("/orgs/11/people/1", {"first_name": "Clara"}),
            ("/orgs/10/people/2", {"first_name": "Clara"}),
            ("/orgs/10/people/1", {"first_name": "Clarissa"}),
            ("/orgs/10/people/1", {"first_name": "Clara", "email": "new@example.org"}),
        ]:
            with pytest.raises(ValueError, match="read-only"):
                client.request("PATCH", path, json=cast(JsonValue, payload))
        assert not calls
        with pytest.raises(ValueError, match="read-only"):
            client.request(
                "PATCH",
                "/orgs/10/people/1",
                json={"first_name": "Clara"},
                data={"email": "new@example.org"},
            )
        assert not calls
        client.request("PATCH", "/orgs/10/people/1", json={"first_name": "Clara"})
        assert len(calls) == 1
        assert NameWhitespacePatch(10, 1, (("last_name", " Żółć  "),)).payload() == {
            "last_name": "Żółć"
        }
        with pytest.raises(ValueError):
            NameWhitespacePatch(10, 1, (("email", " x@example.org "),)).payload()


def test_name_verification_rejects_lost_metadata_and_unrelated_contact_changes() -> (
    None
):
    before = state()
    after = copy.deepcopy(before)
    for scope in after.values():
        scope["people"][0]["first_name"] = "Clara"
        scope["selected"]["1"]["person"]["first_name"] = "Clara"
    formatting.verify_name_change(before, after, 1, {"first_name": "Clara"})
    after["11"]["selected"]["1"]["notes"] = []
    with pytest.raises(ZetkinError, match="notes"):
        formatting.verify_name_change(before, after, 1, {"first_name": "Clara"})
    after = copy.deepcopy(before)
    after["11"]["people"] = []
    with pytest.raises(ZetkinError, match="visibility"):
        formatting.verify_name_change(before, after, 1, {"first_name": "Clara"})


def test_name_cleanup_updates_only_own_event_contact_caption() -> None:
    before = state()
    before["11"]["selected"]["1"]["timeline"] = [
        {
            "event": "action",
            "timestamp": "2026-01-01",
            "data": {
                "action": {"id": 100, "contact": {"id": 1, "name": " Clara   Zetkin"}}
            },
        }
    ]
    after = copy.deepcopy(before)
    for scope in after.values():
        scope["people"][0]["first_name"] = "Clara"
        scope["selected"]["1"]["person"]["first_name"] = "Clara"
    after["11"]["selected"]["1"]["timeline"][0]["data"]["action"]["contact"]["name"] = (
        "Clara Zetkin"
    )
    formatting.verify_name_change(before, after, 1, {"first_name": "Clara"})
    after["11"]["selected"]["1"]["timeline"][0]["timestamp"] = "different"
    with pytest.raises(ZetkinError, match="timeline"):
        formatting.verify_name_change(before, after, 1, {"first_name": "Clara"})


@pytest.mark.parametrize("fail", [False, True])
def test_cleanup_preserves_accounts_activity_and_restores_read_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fail: bool
) -> None:
    data = state()
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            assert request.url.path.endswith("/users")
            return httpx.Response(200, json={"data": []})
        assert request.method == "PATCH"
        payload = json.loads(request.content)
        assert payload == {"first_name": "Clara"}
        calls.append(request)
        if fail:
            return httpx.Response(500, json={"error": "Failed once"})
        for scope in data.values():
            scope["people"][0].update(payload)
            scope["selected"]["1"]["person"].update(payload)
        return httpx.Response(200, json={"data": data["10"]["people"][0]})

    def org_ids(*args: Any) -> list[int]:
        return [10, 11]

    def capture(*args: Any) -> dict[str, Any]:
        return copy.deepcopy(data)

    def backup_manifest(*args: Any) -> dict[str, Any]:
        return {"organization_ids": [10, 11]}

    monkeypatch.setattr(formatting, "organization_ids", org_ids)
    monkeypatch.setattr(formatting, "capture", capture)
    monkeypatch.setattr(formatting, "_load_backup", backup_manifest)
    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as http,
        ZetkinClient(session_cookie="cookie", http_client=http) as client,
    ):
        if fail:
            with pytest.raises(ZetkinHTTPError):
                formatting.run_name_cleanup(
                    client, 10, tmp_path, execute=True, backup=tmp_path
                )
            journal = next(tmp_path.glob("names-*"))
            result = json.loads((journal / "report.json").read_text())
            assert result["status"] == "halted"
            assert result["automatic_retry"] is False
            assert result["completed"] == []
        else:
            result = formatting.run_name_cleanup(
                client,
                10,
                tmp_path,
                execute=True,
                backup=tmp_path,
                progress=lambda message: None,
            )
            assert result["status"] == "verified"
            assert len(result["completed"]) == 1
        assert len(calls) == 1
        assert client._transport.name_whitespace_patch is None  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(ValueError, match="read-only"):
            client.request(
                "PATCH", "/orgs/10/people/1", json={"first_name": "Clarissa"}
            )
        assert data["10"]["people"][0]["is_user"] is True
        assert data["11"]["selected"]["1"]["notes"]
        assert (Path(result["journal"]) / "report.json").stat().st_mode & 0o777 == 0o600
