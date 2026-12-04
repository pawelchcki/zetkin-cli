"""Journaled removal of excess whitespace from contact names only."""

from __future__ import annotations

import copy
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .accounts import capture_account_profiles
from .client import ZetkinClient
from .errors import ZetkinError
from .merging import (
    RESOURCES,
    _connections,  # pyright: ignore[reportPrivateUsage]
    _fingerprint,  # pyright: ignore[reportPrivateUsage]
    _load_backup,  # pyright: ignore[reportPrivateUsage]
    _save,  # pyright: ignore[reportPrivateUsage]
    capture,
    organization_ids,
)
from .quality import audit_quality
from .transport import NameWhitespacePatch


def verify_name_change(
    before: dict[str, Any],
    after: dict[str, Any],
    person_id: int,
    patch: dict[str, str],
) -> None:
    if set(before) != set(after):
        raise ZetkinError("Organization scopes changed during name cleanup")
    for org, previous in before.items():
        current = after[org]
        old_people = {row["id"]: row for row in previous["people"]}
        new_people = {row["id"]: row for row in current["people"]}
        expected = {
            pid: {**row, **(patch if pid == person_id else {})}
            for pid, row in old_people.items()
        }
        if new_people != expected:
            raise ZetkinError(f"Unexpected contact data or visibility in org {org}")
        if set(previous["selected"]) != set(current["selected"]):
            raise ZetkinError(f"Selected contact visibility changed in org {org}")
        for pid, detail in previous["selected"].items():
            updated = current["selected"][pid]
            if updated["person"] != {**detail["person"], **patch}:
                raise ZetkinError(f"Unexpected contact field change in org {org}")
            if _connections([detail]) != _connections([updated]):
                raise ZetkinError(f"Contact connections changed in org {org}")
            for resource in RESOURCES:
                expected_resource = copy.deepcopy(detail[resource])
                if resource == "timeline":
                    for entry in expected_resource:
                        contact = entry.get("data", {}).get("action", {}).get("contact")
                        if (
                            isinstance(contact, dict)
                            and contact.get("id") == person_id
                            and "name" in contact
                        ):
                            person = updated["person"]
                            contact["name"] = (
                                f"{person['first_name']} {person['last_name']}"
                            )
                if resource != "connections" and _fingerprint(
                    expected_resource
                ) != _fingerprint(updated[resource]):
                    raise ZetkinError(f"Contact {resource} changed in org {org}")


def run_name_cleanup(
    client: ZetkinClient,
    root: int,
    destination: Path,
    *,
    execute: bool = False,
    backup: Path | None = None,
    progress: Callable[[str], None] = print,
) -> dict[str, Any]:
    orgs = organization_ids(client, root)
    initial = capture(client, orgs, [])
    # Other field formatting is deliberately excluded from this write workflow.
    patches: list[dict[str, Any]] = [
        {
            **row,
            "before": {
                key: value
                for key, value in row["before"].items()
                if key in {"first_name", "last_name"}
            },
            "patch": {
                key: value
                for key, value in row["patch"].items()
                if key in {"first_name", "last_name"}
            },
        }
        for row in audit_quality(initial, root)["formatting_patches"]
        if {"first_name", "last_name"}.intersection(row["patch"])
    ]
    if execute:
        manifest = _load_backup(backup, root, [row["person_id"] for row in patches])
        if set(orgs) != set(manifest["organization_ids"]):
            raise ZetkinError("Organization tree differs from the backup")
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    journal = destination / datetime.now(UTC).strftime("names-%Y%m%dT%H%M%S%fZ")
    journal.mkdir(mode=0o700)
    _save(journal, "initial.json", initial)
    _save(journal, "patches.json", patches)
    report: dict[str, Any] = {
        "status": "planned",
        "journal": str(journal),
        "candidate_count": len(patches),
        "completed": [],
    }
    if not execute:
        _save(journal, "report.json", report)
        return report
    try:
        accounts = capture_account_profiles(client, orgs)
        _save(journal, "accounts-before.json", accounts)
        for index, row in enumerate(patches, 1):
            pid = row["person_id"]
            before = capture(client, orgs, [pid])
            for scope in before.values():
                for detail in scope["selected"].values():
                    if any(
                        detail["person"].get(field) != value
                        for field, value in row["before"].items()
                    ):
                        raise ZetkinError("Name changed since the cleanup plan")
            if str(pid) not in before[str(root)]["selected"]:
                raise ZetkinError("Contact disappeared since the cleanup plan")
            grant = NameWhitespacePatch(root, pid, tuple(sorted(row["before"].items())))
            if grant.payload() != row["patch"]:
                raise ZetkinError("Patch must only remove excess name whitespace")
            step = journal / f"contact-{index:04d}-{pid}"
            step.mkdir(mode=0o700)
            _save(step, "before.json", before)
            _save(step, "patch.json", row)
            _save(step, "attempt.json", {"started_at": datetime.now(UTC).isoformat()})
            response = client.normalize_person_name(root, pid, row["before"])
            _save(
                step,
                "response.json",
                {"status": response.status_code, "data": response.data},
            )
            if not 200 <= response.status_code < 300:
                raise ZetkinError("Name cleanup did not return a successful status")
            after = capture(client, orgs, [pid])
            _save(step, "after.json", after)
            verify_name_change(before, after, pid, row["patch"])
            verified = {"person_id": pid, "status": "verified", "journal": str(step)}
            _save(step, "verified.json", verified)
            report["completed"].append(verified)
            progress(f"{index}/{len(patches)}: contact {pid} verified")
        _save(journal, "final.json", capture(client, orgs, []))
        current_accounts = capture_account_profiles(client, orgs)
        _save(journal, "accounts-after.json", current_accounts)
        if current_accounts != accounts:
            raise ZetkinError("Organization user accounts changed during name cleanup")
        report["status"] = "verified"
    except Exception as exc:
        report.update(status="halted", error=str(exc), automatic_retry=False)
        _save(journal, "report.json", report)
        raise
    _save(journal, "report.json", report)
    return report
