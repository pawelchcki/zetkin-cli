"""Checks for explicitly reviewed duplicates sharing event participation."""

from __future__ import annotations

import copy
import json
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from .client import ZetkinClient
from .errors import ZetkinError


def capture_event_links(client: ZetkinClient, state: dict[str, Any]) -> dict[str, Any]:
    events = set()
    for scope in state.values():
        for detail in scope["selected"].values():
            for row in detail["timeline"]:
                action = row["data"]["action"]
                events.add((action["organization"]["id"], action["id"]))
    jobs = [
        (org, action, kind)
        for org, action in sorted(events)
        for kind in ("participants", "responses", "reminders")
    ]

    def read(job: tuple[int, int, str]) -> tuple[str, Any]:
        org, action, kind = job
        path = f"/orgs/{org}/actions/{action}/{kind}"
        response = client.request("GET", path)
        if response.status_code != 200 or not isinstance(response.data, list):
            raise ZetkinError(f"Cannot verify event {kind}")
        return f"{org}/{action}/{kind}", response.data

    with ThreadPoolExecutor(max_workers=6) as pool:
        return dict(pool.map(read, jobs))


def normalized_event_rows(
    rows: list[dict[str, Any]],
    kind: str,
    plan: dict[str, Any],
    combine_blank_reminders: bool = False,
) -> list[str]:
    result = {}
    old_ids = set(plan["person_ids"])
    survivor = plan["account_person_id"]
    person = plan["expected_person"]
    for source in rows:
        row = copy.deepcopy(source)
        if row.get("id") in old_ids:
            row["id"] = survivor
            if kind == "participants":
                for field in row.keys() & person.keys():
                    row[field] = person[field]
            elif isinstance(row.get("person"), dict):
                row["person"]["id"] = survivor
                for field in row["person"].keys() & person.keys():
                    row["person"][field] = person[field]
                if "name" in row["person"]:
                    row["person"]["name"] = (
                        f"{person['first_name']} {person['last_name']}"
                    )
        if kind == "reminders" and row.get("person", {}).get("id") in old_ids:
            row["person"]["id"] = survivor
            if "name" in row["person"]:
                row["person"]["name"] = f"{person['first_name']} {person['last_name']}"
        if kind == "responses" and "action" in row:
            action = row["action"]
            row["action"] = {"id": action["id"], "organization": action["organization"]}
        key = (
            row.get("id")
            if kind != "reminders"
            else json.dumps([row["action"]["id"], row["person"]["id"], row["sent"]])
        )
        value = json.dumps(row, sort_keys=True, ensure_ascii=False)
        if key in result and result[key] != value:
            previous = json.loads(result[key])
            if (
                kind == "participants"
                and combine_blank_reminders
                and {
                    name: item
                    for name, item in previous.items()
                    if name != "reminder_sent"
                }
                == {name: item for name, item in row.items() if name != "reminder_sent"}
                and (
                    previous.get("reminder_sent") is None
                    or row.get("reminder_sent") is None
                )
            ):
                row["reminder_sent"] = previous.get("reminder_sent") or row.get(
                    "reminder_sent"
                )
                value = json.dumps(row, sort_keys=True, ensure_ascii=False)
            else:
                raise ZetkinError(f"Conflicting event {kind} metadata; merge is unsafe")
        result[key] = value
    return sorted(result.values())


def expected_event_counts(
    links: dict[str, Any], plan: dict[str, Any]
) -> dict[str, int]:
    counts = {}
    for path, rows in links.items():
        kind = path.rsplit("/", 1)[1]
        normalized = normalized_event_rows(
            rows, kind, plan, combine_blank_reminders=True
        )
        if kind == "participants":
            event = path.rsplit("/", 1)[0]
            baseline = plan.get("event_counts_before", {}).get(event)
            if baseline is None:
                counts[event] = sum(
                    not json.loads(row).get("cancelled") for row in normalized
                )
            else:
                available_ids = {row["id"] for row in rows if not row.get("cancelled")}
                available_ids.update(
                    row["id"] for row in links.get(event + "/responses", [])
                )
                collapsed = max(0, len(available_ids & set(plan["person_ids"])) - 1)
                counts[event] = baseline - collapsed
    return counts


def verify_event_links(
    before: dict[str, Any], after: dict[str, Any], plan: dict[str, Any]
) -> None:
    if set(before) != set(after):
        raise ZetkinError("Related event collections changed")
    for path, rows in before.items():
        kind = path.rsplit("/", 1)[1]
        expected = normalized_event_rows(rows, kind, plan, combine_blank_reminders=True)
        actual = normalized_event_rows(after[path], kind, plan)
        if expected != actual:
            raise ZetkinError(f"Event participation metadata changed: {path}")
        if any(
            (row.get("id") if kind != "reminders" else row["person"]["id"])
            in set(plan["person_ids"]) - {plan["account_person_id"]}
            for row in after[path]
        ):
            raise ZetkinError("An event still references the retired duplicate")
