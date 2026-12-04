"""Private, read-only snapshots of people and their organization context."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from urllib.parse import quote

import httpx

from .client import AsyncZetkinClient
from .errors import ZetkinHTTPError, ZetkinTransportError
from .models import JsonValue
from .transport import Params, build_resource_url

type Record = dict[str, JsonValue]

# Collections include both the public catalog and person-related resources used
# by the official web app. Unsupported/forbidden resources are recorded as gaps.
COLLECTIONS = (
    "join_submissions",
    "join_forms",
    "join_requests",
    "people",
    "people/fields",
    "people/tags",
    "people/duplicates",
    "people/queries",
    "people/views",
    "imports",
    "groups",
    "group_categories",
    "officials",
    "surveys",
    "survey_submissions",
    "journeys",
    "journey_instances",
    "campaigns",
    "actions",
    "activities",
    "locations",
    "calls",
    "call_assignments",
    "invites",
)
PERSON_COLLECTIONS = (
    "fields",
    "tags",
    "notes",
    "timeline",
    "connections",
    "journey_instances",
)
CHILDREN: dict[str, tuple[str, ...]] = {
    "join_forms": ("submissions",),
    "groups": ("members", "managers"),
    "surveys": ("elements", "element_order", "submissions"),
    "people/queries": ("matches",),
    "people/views": ("columns", "rows"),
    "journeys": ("milestones", "instances"),
    "journey_instances": ("notes", "assignees", "subjects", "milestones"),
    "actions": ("participants", "responses", "reminders"),
    "call_assignments": ("callers", "calls", "queues", "stats", "targets"),
}


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _ignore_progress(message: str) -> None:
    pass


def _url_key(url: str | httpx.URL) -> str:
    parsed = httpx.URL(url)
    return (
        str(parsed.copy_with(query=None))
        + "?"
        + str(sorted(parsed.params.multi_items()))
    )


def _write(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as output:
        output.write(data)
    temporary.replace(path)


def _json(path: Path, data: object) -> None:
    _write(path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())


def verify_backup(snapshot: Path) -> int:
    """Verify every file against SHA256SUMS; raise on a missing/changed file."""
    count = 0
    for line in (snapshot / "SHA256SUMS").read_text().splitlines():
        expected, name = line.split("  ", 1)
        path = (snapshot / name).resolve()
        if not path.is_relative_to(snapshot.resolve()):
            raise ValueError("Checksum entry points outside the snapshot")
        if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise ValueError(f"Backup checksum mismatch: {name}")
        count += 1
    if not count:
        raise ValueError("Backup has no checksum entries")
    return count


class BackupExporter:
    def __init__(
        self,
        root_org_id: int,
        destination: Path,
        *,
        profile: str | None = None,
        concurrency: int = 6,
        progress: Callable[[str], None] | None = None,
        http_client: httpx.AsyncClient | None = None,
        resume: Path | None = None,
    ) -> None:
        if concurrency < 1:
            raise ValueError("Concurrency must be at least 1")
        self.root_org_id = root_org_id
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        self.path = (
            destination.expanduser().resolve() / f"zetkin-{root_org_id}-{timestamp}"
        )
        self.resume = resume
        if resume is not None:
            self.path = resume.expanduser().resolve()
        self.profile = profile
        self.progress = progress or _ignore_progress
        self.http = http_client
        self.semaphore = asyncio.Semaphore(concurrency)
        self.cache: dict[str, asyncio.Task[JsonValue | bytes]] = {}
        self.saved_data: dict[str, JsonValue | bytes] = {}
        self.responses: list[dict[str, object]] = []
        self.gaps: list[dict[str, object]] = []
        self.scope_exclusions: dict[str, int] = {}
        self.organizations: list[int] = []
        self.datasets: dict[str, int] = {}
        self.people_ids: set[int | str] = set()
        self.started_at = _now()
        self.client: AsyncZetkinClient

    def filter_scope(self, data: JsonValue | bytes) -> tuple[JsonValue | bytes, int]:
        allowed = set(self.organizations or [self.root_org_id])

        def belongs(record: JsonValue) -> bool:
            if not isinstance(record, dict):
                return True
            owner = record.get("organization", record.get("organization_id"))
            if isinstance(owner, dict):
                owner = owner.get("id")
            return not isinstance(owner, int) or owner in allowed

        if isinstance(data, list):
            kept = [item for item in data if belongs(item)]
            return kept, len(data) - len(kept)
        if isinstance(data, dict) and not belongs(data):
            return None, 1
        return data, 0

    async def capture(self, response: httpx.Response) -> None:
        # OAuth exchanges, request headers and Set-Cookie must never be backed up.
        if response.request.method != "GET":
            return
        await response.aread()
        url = str(response.request.url)
        body = response.content
        excluded = 0
        if "/orgs/" in response.request.url.path and "json" in response.headers.get(
            "content-type", ""
        ):
            payload = response.json()
            if isinstance(payload, dict) and "data" in payload:
                payload["data"], excluded = self.filter_scope(payload["data"])
                if excluded:
                    payload.pop("related", None)
                    body = json.dumps(payload, ensure_ascii=False).encode()
                    self.scope_exclusions[url] = excluded
        key = hashlib.sha256(url.encode()).hexdigest()
        suffix = (
            ".json" if "json" in response.headers.get("content-type", "") else ".bin"
        )
        relative = f"responses/{key}-{len(self.responses):07d}{suffix}"
        _write(self.path / relative, body)
        self.responses.append(
            {
                "method": "GET",
                "url": url,
                "status": response.status_code,
                "retrieved_at": _now(),
                "file": relative,
                "sha256": hashlib.sha256(body).hexdigest(),
                "foreign_organization_records_excluded": excluded,
                "headers": {
                    key: value
                    for key, value in response.headers.items()
                    if key
                    in {
                        "content-type",
                        "content-length",
                        "date",
                        "etag",
                        "last-modified",
                        "x-request-id",
                    }
                },
            }
        )
        descriptor = os.open(
            self.path / "requests.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600
        )
        with os.fdopen(descriptor, "a") as journal:
            journal.write(json.dumps(self.responses[-1], ensure_ascii=False) + "\n")
        if len(self.responses) % 250 == 0:
            self.progress(f"Saved {len(self.responses)} API responses")
            self.checkpoint("running")

    def checkpoint(self, status: str) -> None:
        _json(
            self.path / "manifest.json",
            {
                "format_version": 1,
                "status": status,
                "read_only": True,
                "root_organization_id": self.root_org_id,
                "organization_ids": self.organizations,
                "started_at": self.started_at,
                "updated_at": _now(),
                "unique_people": len(self.people_ids),
                "datasets": self.datasets,
                "response_count": len(self.responses),
                "gaps": self.gaps,
                "scope_exclusions": self.scope_exclusions,
                "scope": (
                    "People, original join submissions, "
                    "and related organization metadata"
                ),
                "limitations": [
                    "Only data exposed to the authenticated account can be copied.",
                    "Live export; records may change while the backup runs.",
                    "Image/attachment metadata is retained, but not file contents.",
                    "Deleted data/history unavailable through GET cannot be copied.",
                ],
            },
        )
        _json(self.path / "requests.json", self.responses)

    async def get(
        self, path: str, *, params: Params | None = None, version: int = 1
    ) -> JsonValue | bytes:
        url = httpx.URL(
            build_resource_url(
                self.client.base_url, version, path, session=self.client.browser_session
            ),
            params=params,
        )
        saved_key = _url_key(url)
        if saved_key in self.saved_data:
            return self.saved_data[saved_key]
        if params is None and version == 1:
            # Reuse a complete short first page from an interrupted older exporter.
            paged_key = _url_key(url.copy_merge_params({"p": 0, "pp": 100}))
            paged = self.saved_data.get(paged_key)
            if isinstance(paged, list) and len(paged) < 100:
                return paged
        key = json.dumps([version, path, params], sort_keys=True)
        if key not in self.cache:
            self.cache[key] = asyncio.create_task(self._get(path, params, version))
        return await self.cache[key]

    async def _get(
        self, path: str, params: Params | None, version: int
    ) -> JsonValue | bytes:
        for attempt in range(4):
            try:
                async with self.semaphore:
                    result = await self.client.request(
                        "GET", path, version=version, params=params
                    )
                if 300 <= result.status_code < 400:
                    self.gaps.append(
                        {
                            "path": path,
                            "version": version,
                            "status": result.status_code,
                            "reason": "redirect not followed",
                        }
                    )
                    return None
                return (
                    self.filter_scope(result.data)[0]
                    if path.startswith("/orgs/")
                    else result.data
                )
            except ZetkinHTTPError as exc:
                if exc.status_code == 401:
                    raise
                if exc.status_code in {429, 500, 502, 503, 504} and attempt < 3:
                    await asyncio.sleep(2**attempt)
                    continue
                self.gaps.append(
                    {
                        "path": path,
                        "params": dict(params or {}),
                        "version": version,
                        "status": exc.status_code,
                    }
                )
                return None
            except ZetkinTransportError:
                if attempt < 3:
                    await asyncio.sleep(2**attempt)
                    continue
                self.gaps.append(
                    {"path": path, "version": version, "reason": "transport error"}
                )
                return None
        return None

    async def collection(
        self, path: str, *, version: int = 1, params: Params | None = None
    ) -> list[Record]:
        output: list[Record] = []
        seen: set[str] = set()
        paginated = version == 2 or path == f"/orgs/{path.split('/')[2]}/people"
        for page in range(10000):
            paging: dict[str, str | int | float | bool | None] = dict(params or {})
            if paginated:
                paging.update(
                    {"p": page, "pp": 100}
                    if version == 1
                    else {"page": page + 1, "size": 100}
                )
            data = await self.get(path, params=paging or None, version=version)
            if not isinstance(data, list):
                if data is not None:
                    self.gaps.append(
                        {
                            "path": path,
                            "version": version,
                            "reason": "non-list collection",
                        }
                    )
                break
            fingerprints = [
                json.dumps(item, sort_keys=True, ensure_ascii=False) for item in data
            ]
            fresh = [
                item
                for item, key in zip(data, fingerprints, strict=True)
                if key not in seen
            ]
            if data and not fresh:
                self.gaps.append(
                    {
                        "path": path,
                        "version": version,
                        "reason": "pagination repeated a page",
                    }
                )
                break
            seen.update(fingerprints)
            output.extend(item for item in fresh if isinstance(item, dict))
            if not paginated or len(data) < 100:
                break
        else:
            self.gaps.append(
                {"path": path, "version": version, "reason": "pagination limit reached"}
            )
        relative = f"datasets/v{version}{path}.json"
        if params:
            relative = (
                relative.removesuffix(".json")
                + "-"
                + hashlib.sha256(
                    json.dumps(dict(params), sort_keys=True).encode()
                ).hexdigest()[:10]
                + ".json"
            )
        _json(self.path / relative, output)
        self.datasets[f"v{version}:{path}" + (f":{dict(params)}" if params else "")] = (
            len(output)
        )
        return output

    @staticmethod
    def identifier(record: Record) -> str | None:
        value = record.get("id")
        if not isinstance(value, (int, str)):
            return None
        return quote(str(value), safe="")

    async def details(
        self,
        base: str,
        records: list[Record],
        children: tuple[str, ...] = (),
        *,
        version: int = 1,
    ) -> None:
        async def one(record: Record) -> None:
            item_id = self.identifier(record)
            if item_id is None:
                return
            path = f"{base}/{item_id}"
            await self.get(path, version=version)
            for child in children:
                if child in {"stats", "element_order"}:
                    await self.get(f"{path}/{child}", version=version)
                    continue
                child_records = await self.collection(
                    f"{path}/{child}", version=version
                )
                if child in {"submissions", "instances"}:
                    # Submission detail contains original person_data / survey answers.
                    collection_name = (
                        "join_submissions"
                        if "/join_forms/" in path
                        else "survey_submissions"
                    )
                    if child == "instances":
                        collection_name = "journey_instances"
                    org_base = "/".join(base.split("/")[:3])
                    await self.details(f"{org_base}/{collection_name}", child_records)

        # Batches bound task/memory usage for large organizations.
        for offset in range(0, len(records), 100):
            await asyncio.gather(
                *(one(record) for record in records[offset : offset + 100])
            )

    async def person_details(self, org_id: int, people: list[Record]) -> None:
        base = f"/orgs/{org_id}/people"
        if not people:
            return
        # Probe two people before suppressing routes absent from this deployment.
        samples = people[:2]
        enabled: list[str] = []
        for child in PERSON_COLLECTIONS:
            results = await asyncio.gather(
                *(
                    self.get(f"{base}/{self.identifier(person)}/{child}")
                    for person in samples
                )
            )
            if any(result is not None for result in results):
                enabled.append(child)
            else:
                self.gaps.append(
                    {
                        "path": f"{base}/{{person_id}}/{child}",
                        "reason": "route unavailable for samples; others not probed",
                    }
                )

        async def one(person: Record) -> None:
            item_id = self.identifier(person)
            if item_id is None:
                return
            value = person.get("id")
            if isinstance(value, (int, str)):
                self.people_ids.add(value)
            await self.get(f"{base}/{item_id}")
            await asyncio.gather(
                *(self.collection(f"{base}/{item_id}/{child}") for child in enabled)
            )

        for offset in range(0, len(people), 100):
            await asyncio.gather(
                *(one(person) for person in people[offset : offset + 100])
            )
            self.progress(
                f"Organization {org_id}: person metadata "
                f"{min(offset + 100, len(people))}/{len(people)}"
            )

    async def organization(self, org_id: int) -> None:
        self.progress(f"Organization {org_id}: backing up signups and people")
        await self.get(f"/orgs/{org_id}")
        base = f"/orgs/{org_id}"
        collections: dict[str, list[Record]] = {}
        for resource in COLLECTIONS:
            collections[resource] = await self.collection(f"{base}/{resource}")
            if resource in {"join_submissions", "join_forms"}:
                await self.details(
                    f"{base}/{resource}",
                    collections[resource],
                    CHILDREN.get(resource, ()),
                )
        # Both signup collections are unfiltered: accepted and pending are retained.
        for resource, records in collections.items():
            if resource in {
                "people",
                "join_submissions",
                "join_forms",
                "people/duplicates",
                "join_requests",
                "imports",
            }:
                continue
            await self.details(
                f"{base}/{resource}", records, CHILDREN.get(resource, ())
            )
        # Legacy requests may reference people who have no person record yet.
        # Read those account records too, without traversing unrelated memberships.
        account_ids = {
            user_id
            for row in collections["join_requests"]
            if isinstance(user_id := row.get("user_id"), int)
        }
        for offset in range(0, len(account_ids), 100):
            batch = sorted(account_ids)[offset : offset + 100]
            await asyncio.gather(*(self.get(f"/users/{user_id}") for user_id in batch))
        for resource in ("areas", "area_assignments", "locations", "users"):
            records = await self.collection(f"{base}/{resource}", version=2)
            children = {
                "areas": ("stats",),
                "area_assignments": (
                    "assignees",
                    "areas",
                    "locations",
                    "metrics",
                    "stats",
                ),
                "locations": ("households",),
            }.get(resource, ())
            await self.details(f"{base}/{resource}", records, children, version=2)
        await self.person_details(org_id, collections["people"])
        self.checkpoint("running")

    async def run(self) -> Path:
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.resume is None:
            self.path.mkdir(mode=0o700, parents=True, exist_ok=False)
        else:
            previous = json.loads((self.path / "manifest.json").read_text())
            if previous["root_organization_id"] != self.root_org_id:
                raise ValueError("Snapshot belongs to a different root organization")
            if previous["status"] not in {"running", "interrupted"}:
                raise ValueError(
                    "Completed snapshots are immutable; start a new backup"
                )
            self.started_at = previous["started_at"]
            self.scope_exclusions = previous.get("scope_exclusions", {})
            self.responses = cast(
                list[dict[str, object]],
                json.loads((self.path / "requests.json").read_text()),
            )
            journal = self.path / "requests.jsonl"
            if journal.exists():
                self.responses = [
                    json.loads(line) for line in journal.read_text().splitlines()
                ]
            for record in self.responses:
                name = record["file"]
                if not isinstance(name, str):
                    raise ValueError("Invalid snapshot response index")
                response_path = (self.path / name).resolve()
                if not response_path.is_relative_to(self.path):
                    raise ValueError("Response index points outside snapshot")
                body = response_path.read_bytes()
                if hashlib.sha256(body).hexdigest() != record["sha256"]:
                    raise ValueError("Cannot resume a damaged response file")
                status = record["status"]
                url = record["url"]
                if (
                    isinstance(status, int)
                    and 200 <= status < 300
                    and isinstance(url, str)
                ):
                    try:
                        payload = json.loads(body)
                    except ValueError:
                        payload = body
                    self.saved_data[_url_key(url)] = (
                        payload.get("data", payload)
                        if isinstance(payload, dict)
                        else payload
                    )
            _write(
                journal,
                (
                    "".join(
                        json.dumps(row, ensure_ascii=False) + "\n"
                        for row in self.responses
                    )
                ).encode(),
            )
        self.progress(f"Snapshot: {self.path}")
        self.checkpoint("running")
        owns_http = self.http is None
        http = self.http or httpx.AsyncClient(
            timeout=45, follow_redirects=False, limits=httpx.Limits(max_connections=8)
        )
        http.event_hooks["response"].append(self.capture)
        try:
            async with AsyncZetkinClient.from_env(
                profile=self.profile, http_client=http
            ) as client:
                self.client = client
                await self.get(f"/orgs/{self.root_org_id}")
                tree = await self.get(
                    f"/orgs/{self.root_org_id}/sub_organizations",
                    params={"recursive": ""},
                )
                self.organizations = [self.root_org_id]

                def walk(value: JsonValue | bytes) -> None:
                    if not isinstance(value, list):
                        return
                    for item in value:
                        if isinstance(item, dict):
                            org_id = item.get("id")
                            if (
                                isinstance(org_id, int)
                                and org_id not in self.organizations
                            ):
                                self.organizations.append(org_id)
                            walk(item.get("sub_orgs"))

                walk(tree)
                for org_id in self.organizations:
                    await self.organization(org_id)
            self.checkpoint("complete_with_gaps" if self.gaps else "complete")
            _json(
                self.path / "summary.json",
                {
                    "organization_count": len(self.organizations),
                    "unique_people": len(self.people_ids),
                    "response_count": len(self.responses),
                    "gap_status_counts": dict(
                        Counter(
                            str(gap.get("status", gap.get("reason")))
                            for gap in self.gaps
                        )
                    ),
                },
            )
            lines = []
            for file in sorted(self.path.rglob("*")):
                if file.is_file():
                    lines.append(
                        f"{hashlib.sha256(file.read_bytes()).hexdigest()}  "
                        f"{file.relative_to(self.path)}\n"
                    )
            _write(self.path / "SHA256SUMS", "".join(lines).encode())
            count = verify_backup(self.path)
            self.progress(f"Verified {count} backup files: {self.path}")
            return self.path
        except BaseException:
            self.checkpoint("interrupted")
            raise
        finally:
            http.event_hooks["response"].remove(self.capture)
            if owns_http:
                await http.aclose()
