from __future__ import annotations

import json
import stat
from pathlib import Path

import httpx
import pytest

from zetkin_cli.backup import BackupExporter, verify_backup
from zetkin_cli.errors import ZetkinHTTPError


@pytest.mark.asyncio
async def test_backup_preserves_signups_unknown_fields_and_org_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ZETKIN_SESSION_COOKIE", "private-cookie")
    monkeypatch.delenv("ZETKIN_BASE_URL", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    calls: list[str] = []
    signup = {
        "id": 7,
        "state": "accepted",
        "submitted": "2026-10-01",
        "accepted": "2026-10-02",
        "person_data": {"email": "a@example.org", "new_field": 42},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.host == "app.zetkin.org"
        assert "zsid=private-cookie" in request.headers["cookie"].split("; ")
        path = request.url.path
        calls.append(path)
        data: object = []
        if path == "/api/orgs/1/sub_organizations":
            data = [{"id": 2, "sub_orgs": []}]
        elif path in {"/api/orgs/1", "/api/orgs/2"}:
            data = {"id": int(path.rsplit("/", 1)[1]), "title": "Test"}
        elif path.endswith("/join_submissions"):
            data = [signup]
        elif path.endswith("/join_submissions/7"):
            data = {**signup, "new_detail_field": "kept"}
        elif path.endswith("/join_requests"):
            data = [
                {
                    "id": 8,
                    "user_id": 22,
                    "is_accepted": False,
                    "organization": {"id": 1},
                },
                {
                    "id": 9,
                    "user_id": 99,
                    "organization": {"id": 999},
                    "email": "foreign@example.org",
                },
            ]
        elif path == "/api/users/22":
            data = {"id": 22, "email": "pending@example.org"}
        elif path.endswith("/people"):
            data = [{"id": 11, "source": "join-form", "unknown": {"keep": True}}]
        elif path.endswith("/people/11"):
            data = {"id": 11, "created": "2026-10-01", "arbitrary_metadata": [1, 2]}
        elif path.endswith("/people/11/notes"):
            return httpx.Response(403, json={"message": "No permission"})
        return httpx.Response(
            200,
            json={"data": data, "meta": {"future": True}, "related": {"extra": 123}},
            headers={"set-cookie": "tracking=hidden-cookie; Path=/"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        exporter = BackupExporter(1, tmp_path / "backups", http_client=http)
        snapshot = await exporter.run()

    manifest = json.loads((snapshot / "manifest.json").read_text())
    assert manifest["organization_ids"] == [1, 2]
    assert manifest["unique_people"] == 1
    assert manifest["status"] == "complete_with_gaps"
    assert any(gap.get("status") == 403 for gap in manifest["gaps"])
    assert json.loads(
        (snapshot / "datasets/v1/orgs/1/join_submissions.json").read_text()
    ) == [signup]
    requests = json.loads((snapshot / "requests.json").read_text())
    detail = next(
        item for item in requests if item["url"].endswith("/join_submissions/7")
    )
    raw = json.loads((snapshot / detail["file"]).read_text())
    assert raw["data"]["new_detail_field"] == "kept"
    assert raw["related"] == {"extra": 123}
    assert "/api/orgs/1/people/11/connections" in calls
    assert "/api/orgs/2/people/11/connections" in calls
    assert "/api/users/22" in calls
    assert "/api/users/99" not in calls
    assert "/api/orgs/1/join_requests/8" not in calls
    assert verify_backup(snapshot) > len(requests)
    for file in snapshot.rglob("*"):
        if file.is_file():
            assert stat.S_IMODE(file.stat().st_mode) == 0o600
            assert b"private-cookie" not in file.read_bytes()
            assert b"hidden-cookie" not in file.read_bytes()
            assert b"foreign@example.org" not in file.read_bytes()
    assert stat.S_IMODE(snapshot.stat().st_mode) == 0o700
    (snapshot / "summary.json").write_text("tampered")
    with pytest.raises(ValueError, match="checksum mismatch"):
        verify_backup(snapshot)


@pytest.mark.asyncio
async def test_backup_stops_on_expired_session_and_keeps_partial_snapshot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ZETKIN_SESSION_COOKIE", "cookie")
    monkeypatch.delenv("ZETKIN_BASE_URL", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(401, json={"error": "expired"})
        )
    ) as http:
        exporter = BackupExporter(1, tmp_path, http_client=http)
        with pytest.raises(ZetkinHTTPError):
            await exporter.run()
    assert (
        json.loads((exporter.path / "manifest.json").read_text())["status"]
        == "interrupted"
    )
    assert not (exporter.path / "SHA256SUMS").exists()


def test_verify_rejects_checksum_path_outside_snapshot(tmp_path: Path) -> None:
    (tmp_path / "SHA256SUMS").write_text("bad  ../outside\n")
    with pytest.raises(ValueError, match="outside"):
        verify_backup(tmp_path)


@pytest.mark.asyncio
async def test_resume_reuses_verified_responses_and_keeps_completed_snapshot_immutable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ZETKIN_SESSION_COOKIE", "cookie")
    monkeypatch.delenv("ZETKIN_BASE_URL", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    def interrupted(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/orgs/1":
            return httpx.Response(200, json={"data": {"id": 1, "extra": "preserved"}})
        return httpx.Response(401, json={"error": "expired"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(interrupted)) as http:
        first = BackupExporter(1, tmp_path, http_client=http)
        with pytest.raises(ZetkinHTTPError):
            await first.run()

    def continued(request: httpx.Request) -> httpx.Response:
        assert request.url.path != "/api/orgs/1", (
            "Successful response was fetched again"
        )
        return httpx.Response(200, json={"data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(continued)) as http:
        resumed = BackupExporter(1, tmp_path, http_client=http, resume=first.path)
        assert await resumed.run() == first.path
        assert verify_backup(first.path) > 1
        immutable = BackupExporter(1, tmp_path, http_client=http, resume=first.path)
        with pytest.raises(ValueError, match="immutable"):
            await immutable.run()
