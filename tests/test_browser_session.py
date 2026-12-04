from __future__ import annotations

import httpx
import pytest

from zetkin_cli import AsyncZetkinClient, ZetkinClient
from zetkin_cli.errors import ZetkinConfigError


def test_session_reads_v1_data_and_keeps_renewed_cookie_private() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        assert request.url == "https://app.zetkin.org/api/orgs/1/people?pp=1"
        assert "authorization" not in request.headers
        assert request.headers["cookie"] == (
            "zsid=initial-cookie" if calls == 0 else "zsid=renewed-cookie"
        )
        calls += 1
        return httpx.Response(
            200,
            json={"data": [{"id": 1, "data": {"custom": "field"}}]},
            headers={"set-cookie": "zsid=renewed-cookie; Path=/; HttpOnly; Secure"},
        )

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as http,
        ZetkinClient(
            session_cookie="initial-cookie", access_token="ignored", http_client=http
        ) as client,
    ):
        for _ in range(2):
            result = client.request("GET", "/orgs/1/people", params={"pp": 1})
            assert result.data == [{"id": 1, "data": {"custom": "field"}}]
            assert "set-cookie" not in result.headers
        assert client.token_manager.token is None


def test_session_preserves_data_field_on_v1_resource() -> None:
    payload = {"id": 1, "data": {"custom": "field"}}
    with (
        httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(200, json={"data": payload})
            )
        ) as http,
        ZetkinClient(session_cookie="cookie", http_client=http) as client,
    ):
        assert client.request("GET", "/orgs/1/people/1").data == payload


def test_session_routes_v2_and_unwraps_its_envelope() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://app.zetkin.org/api2/orgs/1/areas"
        assert request.headers["cookie"] == "zsid=cookie"
        return httpx.Response(200, json={"data": [], "meta": {"page": 0}})

    with (
        httpx.Client(transport=httpx.MockTransport(handler)) as http,
        ZetkinClient(session_cookie="cookie", http_client=http) as client,
    ):
        result = client.request("GET", "/orgs/1/areas", version=2)
        assert result.data == []
        assert result.meta == {"page": 0}


@pytest.mark.parametrize("method", ["POST", "put", "PATCH", "DELETE", "OPTIONS"])
def test_session_blocks_non_read_methods_before_network(method: str) -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("Read-only guard allowed a network request")

    with (
        httpx.Client(transport=httpx.MockTransport(unexpected)) as http,
        ZetkinClient(session_cookie="cookie", http_client=http) as client,
        pytest.raises(ValueError, match="read-only"),
    ):
        client.request(method, "/orgs/1/people", json={"first_name": "Test"})


@pytest.mark.parametrize(
    "path",
    [
        "https://other.test/",
        "../logout",
        "%2e%2e/logout",
        "%252e%252e/logout",
        "orgs/../../../logout",
        "..\\logout",
        "orgs?extra=query",
    ],
)
def test_session_cannot_escape_api_proxy(path: str) -> None:
    with (
        ZetkinClient(session_cookie="cookie") as client,
        pytest.raises(ValueError),
    ):
        client.request("GET", path)


def test_session_does_not_follow_redirects_even_with_injected_client() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://other.test/"})

    with (
        httpx.Client(
            transport=httpx.MockTransport(handler), follow_redirects=True
        ) as http,
        ZetkinClient(session_cookie="cookie", http_client=http) as client,
    ):
        assert client.request("GET", "/users/me").status_code == 302
    assert paths == ["https://app.zetkin.org/api/users/me"]


def test_session_rejects_custom_api_host() -> None:
    with pytest.raises(ZetkinConfigError, match="production"):
        ZetkinClient(session_cookie="cookie", base_url="https://other.test")


def test_session_rejects_cookie_header_without_echoing_secret() -> None:
    with pytest.raises(ZetkinConfigError) as exc:
        ZetkinClient(session_cookie="secret; other=tracking")
    assert "secret" not in str(exc.value)


def test_contact_corrections_and_merges_are_blocked_in_session_mode() -> None:
    def unexpected(request: httpx.Request) -> httpx.Response:
        pytest.fail("A contact mutation reached the network")

    with (
        httpx.Client(transport=httpx.MockTransport(unexpected)) as http,
        ZetkinClient(session_cookie="cookie", http_client=http) as client,
    ):
        with pytest.raises(ValueError, match="read-only"):
            client.v1.people.update(1, 1, {"email": "clara@example.org"})
        with pytest.raises(ValueError, match="read-only"):
            client.v1.ops.post_orgs_by_org_id_merges(
                org_id=1, json={"type": "person", "objects": [1, 2]}
            )


@pytest.mark.asyncio
async def test_async_session_reads_v1_and_v2_and_blocks_writes() -> None:
    paths: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        assert request.headers["cookie"] == "zsid=cookie"
        assert "authorization" not in request.headers
        return httpx.Response(200, json={"data": []})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http,
        AsyncZetkinClient(session_cookie="cookie", http_client=http) as client,
    ):
        assert (await client.v1.people.list(1)).items == []
        assert (await client.v2.areas.list(1)).items == []
        with pytest.raises(ValueError, match="read-only"):
            await client.request("POST", "/orgs/1/people")
        with pytest.raises(ValueError):
            await client.request("GET", "../logout")
    assert paths == ["/api/orgs/1/people", "/api2/orgs/1/areas"]
