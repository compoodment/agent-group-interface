""

import math
import re

from agi.gate_reminders import display_name


PARTICIPANTS = ("user", "claude", "codex")
TEXT_LIMITS = {"project": 80, "title": 120, "next_action": 500, "reference": 1000, "result": 1000}
FIELDS = frozenset(("project", "title", "owner", "next_action", "next_actor", "due_at", "reference"))


def positive_id(value, label):
    if type(value) is not int or value < 1:
        raise ValueError(f"{label} must be a positive integer")


def validate_request_id(value):
    if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value)):
        raise ValueError("To-do request ID must contain 32 lowercase hexadecimal characters")


def validate_event(event):
    if not isinstance(event, dict) or set(event) != {"actor", "id", "revision", "changes", "request_id"}:
        raise ValueError("Invalid to-do event fields")
    if event["actor"] not in PARTICIPANTS:
        raise ValueError("To-do actor must be user, claude or codex")
    validate_request_id(event["request_id"])
    changes = event["changes"]
    if not isinstance(changes, dict) or not changes:
        raise ValueError("A to-do event requires changes")
    if event["id"] is None:
        if event["revision"] is not None or set(changes) != FIELDS | {"source_id"}:
            raise ValueError("Adding a to-do requires its source and all initial fields")
        positive_id(changes["source_id"], "Source ID")
    else:
        positive_id(event["id"], "To-do ID")
        positive_id(event["revision"], "To-do revision")
        if set(changes) != {"result"} and not changes.keys() <= FIELDS:
            raise ValueError("Unknown or uneditable to-do field")
    for field, value in changes.items():
        if field in TEXT_LIMITS and not (field == "reference" and value is None):
            if not isinstance(value, str) or not value.strip() or len(value) > TEXT_LIMITS[field]:
                raise ValueError(f"{field} must contain 1–{TEXT_LIMITS[field]} characters")
        if field == "owner" and value not in PARTICIPANTS:
            raise ValueError("To-do owner must be user, claude or codex")
        if field == "next_actor" and value not in (*PARTICIPANTS, None):
            raise ValueError("To-do next actor must be user, claude or codex, or empty")
        if field == "due_at" and value is not None:
            if type(value) not in (float, int) or not 0 <= value <= 253402300799 or not math.isfinite(value):
                raise ValueError("To-do deadline must be Unix seconds within the supported date range")


def validate_next(event):
    if not isinstance(event, dict) or set(event) != {"actor", "owner", "todo_id", "request_id"}:
        raise ValueError("Invalid next to-do record")
    actor, owner = event["actor"], event["owner"]
    if owner not in PARTICIPANTS or actor not in ("user", owner):
        raise ValueError("Only the owner or exampleuser can change the next to-do")
    if event["todo_id"] is not None:
        positive_id(event["todo_id"], "To-do ID")
    validate_request_id(event["request_id"])


def public_item(item, next_todos):
    is_next = item["result"] is None and next_todos.get(item["owner"]) == item["id"]
    return dict(item, project=display_name(item["project"]), is_next=is_next)


def apply_event(items, record):
    event = record["todo_event"]
    item_id = event["id"]
    changes = event["changes"]
    if item_id is None:
        item_id = record["id"]
        item = dict(changes, id=item_id, created_at=record["ts"], result=None)
    else:
        prior = items.get(item_id)
        if prior is None or prior["revision"] != event["revision"] or prior["result"] is not None:
            raise ValueError(f"Invalid to-do revision for #{item_id}")
        item = dict(prior, **changes)
        if item["result"] is not None:
            item["next_actor"] = None
    item.update(revision=record["id"], updated_at=record["ts"])
    items[item_id] = item
    return item
