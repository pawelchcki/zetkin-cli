"""Synchronous and asynchronous HTTP transports."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import unquote

import httpx

from .auth import TokenManager
from .errors import ZetkinConfigError, ZetkinHTTPError, ZetkinTransportError
from .models import ApiResult, JsonValue

Params = Mapping[str, str | int | float | bool | None]


@dataclass(frozen=True)
class NameWhitespacePatch:
    """Authorize only removing excess whitespace from one contact's names."""

    org_id: int
    person_id: int
    before: tuple[tuple[str, str], ...]

    def payload(self) -> dict[str, str]:
        if (
            type(self.org_id) is not int
            or self.org_id <= 0
            or type(self.person_id) is not int
            or self.person_id <= 0
            or not self.before
            or len(dict(self.before)) != len(self.before)
        ):
            raise ValueError("Invalid name whitespace patch")
        result = {}
        for field, value in self.before:
            if field not in {"first_name", "last_name"} or type(value) is not str:
                raise ValueError("Only contact name whitespace can be changed")
            cleaned = " ".join(value.split())
            if not cleaned or cleaned == value:
                raise ValueError("A patch must remove excess name whitespace")
            result[field] = cleaned
        return result


class Transport:
    def __init__(
        self,
        base_url: str,
        token_manager: TokenManager | None,
        *,
        timeout: float = 30,
        client: httpx.Client | None = None,
        session_cookie: str | None = None,
        session_merge_org_id: int | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token_manager = token_manager
        self.browser_session = bool(session_cookie)
        self.session_merge_org_id = session_merge_org_id
        self.name_whitespace_patch: NameWhitespacePatch | None = None
        _validate_session_cookie(self.base_url, session_cookie)
        self._owns_client = client is None
        self.client = client or httpx.Client(timeout=timeout, follow_redirects=False)
        if session_cookie:
            self.client.cookies.set(
                "zsid", session_cookie, domain="app.zetkin.org", path="/"
            )

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def request(
        self,
        method: str,
        path: str,
        *,
        version: int,
        params: Params | None = None,
        json: JsonValue = None,
        data: Mapping[str, str] | None = None,
        content: bytes | None = None,
        files: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> ApiResult[JsonValue | bytes]:
        _check_read_only(
            method,
            self.browser_session,
            version,
            path,
            json,
            self.session_merge_org_id,
            self.name_whitespace_patch,
            data is not None or content is not None or files is not None,
        )
        url = build_resource_url(
            self.base_url, version, path, session=self.browser_session
        )
        request_headers = _safe_headers(headers)
        if not self.browser_session:
            _authorize(request_headers, self.token_manager)
        try:
            response = self.client.request(
                method.upper(),
                url,
                params=_clean_params(params),
                json=json if json is not None else None,
                data=data,
                content=content,
                files=files,
                headers=request_headers,
                follow_redirects=False,
            )
            if not self.browser_session and _should_refresh(
                response, self.token_manager
            ):
                access_token = self.token_manager.refresh_sync(self.client)  # type: ignore[union-attr]
                request_headers["Authorization"] = f"Bearer {access_token}"
                response = self.client.request(
                    method.upper(),
                    url,
                    params=_clean_params(params),
                    json=json if json is not None else None,
                    data=data,
                    content=content,
                    files=files,
                    headers=request_headers,
                )
        except httpx.HTTPError as exc:
            raise ZetkinTransportError(f"Request failed: {exc}") from exc
        return _parse_response(response)


class AsyncTransport:
    def __init__(
        self,
        base_url: str,
        token_manager: TokenManager | None,
        *,
        timeout: float = 30,
        client: httpx.AsyncClient | None = None,
        session_cookie: str | None = None,
        session_merge_org_id: int | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token_manager = token_manager
        self.browser_session = bool(session_cookie)
        self.session_merge_org_id = session_merge_org_id
        self.name_whitespace_patch: NameWhitespacePatch | None = None
        _validate_session_cookie(self.base_url, session_cookie)
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient(
            timeout=timeout, follow_redirects=False
        )
        if session_cookie:
            self.client.cookies.set(
                "zsid", session_cookie, domain="app.zetkin.org", path="/"
            )

    async def close(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    async def request(
        self,
        method: str,
        path: str,
        *,
        version: int,
        params: Params | None = None,
        json: JsonValue = None,
        data: Mapping[str, str] | None = None,
        content: bytes | None = None,
        files: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> ApiResult[JsonValue | bytes]:
        _check_read_only(
            method,
            self.browser_session,
            version,
            path,
            json,
            self.session_merge_org_id,
            self.name_whitespace_patch,
            data is not None or content is not None or files is not None,
        )
        url = build_resource_url(
            self.base_url, version, path, session=self.browser_session
        )
        request_headers = _safe_headers(headers)
        if not self.browser_session:
            _authorize(request_headers, self.token_manager)
        try:
            response = await self.client.request(
                method.upper(),
                url,
                params=_clean_params(params),
                json=json if json is not None else None,
                data=data,
                content=content,
                files=files,
                headers=request_headers,
                follow_redirects=False,
            )
            if not self.browser_session and _should_refresh(
                response, self.token_manager
            ):
                access_token = await self.token_manager.refresh_async(self.client)  # type: ignore[union-attr]
                request_headers["Authorization"] = f"Bearer {access_token}"
                response = await self.client.request(
                    method.upper(),
                    url,
                    params=_clean_params(params),
                    json=json if json is not None else None,
                    data=data,
                    content=content,
                    files=files,
                    headers=request_headers,
                )
        except httpx.HTTPError as exc:
            raise ZetkinTransportError(f"Request failed: {exc}") from exc
        return _parse_response(response)


def _validate_session_cookie(base_url: str, cookie: str | None) -> None:
    if cookie is None:
        return
    if not cookie or any(char in cookie for char in "\r\n;\t "):
        raise ZetkinConfigError(
            "Supply only the zsid cookie value, without other cookies"
        )
    if base_url != "https://api.zetk.in":
        raise ZetkinConfigError(
            "Browser sessions support only the production Zetkin API; "
            "unset ZETKIN_BASE_URL or select a production profile"
        )


def _check_read_only(
    method: str,
    session: bool,
    version: int,
    path: str,
    payload: JsonValue,
    merge_org_id: int | None,
    name_patch: NameWhitespacePatch | None = None,
    other_body: bool = False,
) -> None:
    # Explicit opt-in is limited to one organization's native person merge.
    # Ordinary requests, updates, and deletes retain the read-only default.
    if session and other_body and method.upper() not in {"GET", "HEAD"}:
        raise ValueError("Browser session access is read-only for non-JSON writes")
    if (
        session
        and name_patch is not None
        and method.upper() == "PATCH"
        and version == 1
        and path == f"/orgs/{name_patch.org_id}/people/{name_patch.person_id}"
        and payload == name_patch.payload()
    ):
        return
    override = payload.get("override") if isinstance(payload, dict) else None
    if (
        session
        and type(merge_org_id) is int
        and merge_org_id > 0
        and method.upper() == "POST"
        and version == 1
        and path == f"/orgs/{merge_org_id}/merges"
        and isinstance(payload, dict)
        and set(payload) == {"objects", "override", "type"}
        and payload.get("type") == "person"
        and isinstance(override, dict)
        and not {"id", "is_user"}.intersection(override)
    ):
        objects = payload.get("objects")
        if (
            isinstance(objects, list)
            and len(objects) >= 2
            and all(type(item) is int and item > 0 for item in objects)
            and len(set(objects)) == len(objects)
        ):
            return
    if session and method.upper() not in {"GET", "HEAD"}:
        raise ValueError(
            "Browser session access is read-only; only GET and HEAD are allowed"
        )


def build_resource_url(
    base_url: str, version: int, path: str, *, session: bool = False
) -> str:
    if version not in {1, 2}:
        raise ValueError("API version must be 1 or 2")
    clean = path.strip()
    if clean.startswith(("http://", "https://")):
        raise ValueError("Absolute request URLs are not allowed")
    clean = clean.lstrip("/")
    if clean.startswith(("v1/", "v2/")):
        raise ValueError("Pass an unversioned resource path")
    if session:
        decoded = clean
        while unquote(decoded) != decoded:
            decoded = unquote(decoded)
        if any(
            part in {".", ".."} for part in decoded.replace("\\", "/").split("/")
        ) or any(char in decoded for char in "?#\\"):
            raise ValueError(
                "Use a resource path without traversal or query; use --param"
            )
        prefix = "api" if version == 1 else "api2"
        return f"https://app.zetkin.org/{prefix}/{clean}"
    return f"{base_url}/v{version}/{clean}"


def _safe_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    output = {"Accept": "application/json"}
    blocked = {"authorization", "host", "content-length", "cookie"}
    for key, value in (headers or {}).items():
        if key.lower() in blocked:
            raise ValueError(f"Header {key!r} is managed by the SDK")
        output[key] = value
    return output


def _authorize(headers: dict[str, str], manager: TokenManager | None) -> None:
    if manager and manager.access_token:
        headers["Authorization"] = f"Bearer {manager.access_token}"


def _clean_params(params: Params | None) -> dict[str, str | int | float | bool]:
    return {key: value for key, value in (params or {}).items() if value is not None}


def _should_refresh(response: httpx.Response, manager: TokenManager | None) -> bool:
    if not manager or not manager.can_refresh:
        return False
    if manager.token and manager.token.expired():
        return True
    if response.status_code != 401:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and "invalid_token" in str(
        payload.get("error", "")
    )


def _parse_response(response: httpx.Response) -> ApiResult[JsonValue | bytes]:
    headers = {
        key: value for key, value in response.headers.items() if key != "set-cookie"
    }
    body: JsonValue | bytes = response.content
    if response.status_code == 204:
        payload: JsonValue | bytes = None
        meta = None
    elif "json" in response.headers.get("content-type", "").lower():
        try:
            body = response.json()
        except ValueError:
            body = {"error": "invalid_json", "message": response.text}
        if isinstance(body, dict) and "data" in body:
            payload = cast(JsonValue, body["data"])
            raw_meta = body.get("meta")
            meta = raw_meta if isinstance(raw_meta, dict) else None
        else:
            payload = cast(JsonValue, body)
            meta = None
    else:
        payload = response.content
        meta = None
    if response.is_error:
        message = _error_message(body)
        raise ZetkinHTTPError(
            response.status_code,
            message,
            body=payload,
            request_id=response.headers.get("x-request-id"),
        )
    return ApiResult(
        data=payload,
        status_code=response.status_code,
        headers=headers,
        meta=meta,
    )


def _error_message(payload: JsonValue | bytes) -> str:
    if isinstance(payload, dict):
        for key in ("message", "error_description", "error"):
            if isinstance(payload.get(key), str):
                return str(payload[key])
    if isinstance(payload, bytes):
        return payload.decode(errors="replace")[:500]
    return str(payload)
