"""To-do event validation and projection, shared by the reader and writer."""

import math
import re

from agi import gate_reminders
from agi import participant_registry


def participants():
    return ("user", *participant_registry.ids())


def historical_participant(value):
    return value == "user" or participant_registry.valid_id(value)


def _validate_participant(value, historical):
    return historical_participant(value) if historical else value in participants()


TEXT_LIMITS = {"project": 80, "title": 120, "next_action": 500, "reference": 1000, "result": 1000}
ITEM_TEXT_LIMIT = 300
ITEM_OPS = ("item_add", "item_done", "item_move", "item_supersede")
ITEM_ID = re.compile(r"T([1-9][0-9]{0,11})\.([1-9][0-9]{0,5})")
INITIAL_FIELDS = frozenset(("project", "title", "owner", "next_action", "next_actor", "due_at", "reference"))
OPTIONAL_FIELDS = {"remind_next_actor", "asked_id"}
NAME_LIMIT = 24
FIELDS = INITIAL_FIELDS | OPTIONAL_FIELDS | {"wait_for", "follow_request", "name"}
RELEASE_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")


def wait_target(value):
    """Decode a stored prerequisite into its checked kind, project and target."""
    if not isinstance(value, str):
        raise ValueError("Invalid to-do prerequisite")
    parts = value.split(":")
    if len(parts) == 2 and parts[0] == "todo" and re.fullmatch(r"[1-9][0-9]{0,11}", parts[1]):
        return "todo", None, int(parts[1])
    if len(parts) == 3:
        kind, project, target = parts
        if kind == "gate":
            gate_reminders.validate_target_format(project, target)
            return kind, project, target
        if kind == "release" and gate_reminders.project_id(project) == project and RELEASE_TAG.fullmatch(target):
            return kind, project, target
    raise ValueError("Prerequisite must name a to-do, a full main commit or a public release tag")


def wait_label(value):
    kind, project, target = wait_target(value)
    if kind == "todo":
        return f"T{target} to finish"
    if kind == "gate":
        return f"{gate_reminders.display_name(project)} main to include {target}"
    return f"{gate_reminders.display_name(project)} to publish {target}"


def positive_id(value, label):
    if type(value) is not int or value < 1:
        raise ValueError(f"{label} must be a positive integer")


def _valid_deadline(value):
    return type(value) in (float, int) and 0 <= value <= 253402300799 and math.isfinite(value)


def validate_request_id(value):
    if value is not None and (not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value)):
        raise ValueError("To-do request ID must contain 32 lowercase hexadecimal characters")


def short_name(value):
    """Normalize an authored label shared by tasks and to-dos."""
    if not isinstance(value, str) or any(not char.isprintable() for char in value):
        raise ValueError("Name must be one line of text")
    name = " ".join(value.split())
    if not 1 <= len(name) <= NAME_LIMIT:
        raise ValueError(f"Name must contain 1–{NAME_LIMIT} characters")
    return name


def entry_id(todo_id, number):
    return f"T{todo_id}.{number}"


def parse_item_id(value):
    """Return (to-do id, item number) for an ID such as T15601.3."""
    match = ITEM_ID.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("An item ID looks like T15601.3")
    return int(match[1]), int(match[2])


def _item_link(value):
    if value is None:
        return
    if type(value) is int:
        positive_id(value, "Item link")
    elif not isinstance(value, str) or not value.strip() or len(value) > TEXT_LIMITS["reference"]:
        raise ValueError("An item link is a message ID or up to 1000 characters of evidence")


def _item_text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > ITEM_TEXT_LIMIT:
        raise ValueError(f"An item must contain 1–{ITEM_TEXT_LIMIT} characters")


def _validate_item_spec(spec):
    if not isinstance(spec, dict) or set(spec) != {"text", "link"}:
        raise ValueError("Invalid to-do item")
    _item_text(spec["text"])
    _item_link(spec["link"])


def _validate_item_op(op, arg):
    keys = {"item_add": {"text", "link"}, "item_done": {"item", "result"}, "item_move": {"item", "to"},
            "item_supersede": {"item", "by", "to"}}[op]
    if not isinstance(arg, dict) or set(arg) != keys:
        raise ValueError(f"Invalid {op.replace('_', ' ')}")
    if op == "item_add":
        _validate_item_spec(arg)
        return
    positive_id(arg["item"], "Item number")
    if op == "item_done" and (not isinstance(arg["result"], str) or not arg["result"].strip()
                              or len(arg["result"]) > TEXT_LIMITS["result"]):
        raise ValueError("An item result must contain 1–1000 characters")
    if op == "item_move":
        positive_id(arg["to"], "To-do ID")
    if op == "item_supersede":
        positive_id(arg["by"], "Superseding message ID")
        if arg["to"] is not None:
            parse_item_id(arg["to"])


def event_refs(event):
    """Chat message IDs an event cites: an item's link and the message that supersedes an item."""
    changes = event["changes"]
    refs = [spec["link"] for spec in changes.get("items", ()) if type(spec["link"]) is int]
    if (arg := changes.get("item_add")) is not None and type(arg["link"]) is int:
        refs.append(arg["link"])
    if (arg := changes.get("item_supersede")) is not None:
        refs.append(arg["by"])
    return refs


def validate_event(event, *, historical=False):
    if not isinstance(event, dict) or set(event) != {"actor", "id", "revision", "changes", "request_id"}:
        raise ValueError("Invalid to-do event fields")
    if not _validate_participant(event["actor"], historical):
        raise ValueError("To-do actor must be user or a registered participant")
    validate_request_id(event["request_id"])
    changes = event["changes"]
    if not isinstance(changes, dict) or not changes:
        raise ValueError("A to-do event requires changes")
    if event["id"] is None:
        required = INITIAL_FIELDS | {"source_id"}
        if event["revision"] is not None or not required <= changes.keys() <= required | OPTIONAL_FIELDS | {"follow_request", "items"}:
            raise ValueError("Adding a to-do requires its source and all initial fields")
        if changes["source_id"] is None:
            if (event["actor"], changes["owner"], changes["next_actor"]) != ("user", "user", "user"):
                raise ValueError("Only the user can add a personal to-do")
            if changes.get("follow_request"):
                raise ValueError("A following to-do needs a source request")
        else:
            positive_id(changes["source_id"], "Source ID")
    else:
        positive_id(event["id"], "To-do ID")
        positive_id(event["revision"], "To-do revision")
        if len(changes) == 1 and (op := next(iter(changes))) in ITEM_OPS:
            _validate_item_op(op, changes[op])
            return
        if set(changes) != {"result"} and not changes.keys() <= INITIAL_FIELDS | OPTIONAL_FIELDS:
            raise ValueError("Unknown or uneditable to-do field")
    if "items" in changes:
        if not isinstance(changes["items"], list):
            raise ValueError("Items must be a list")
        for spec in changes["items"]:
            _validate_item_spec(spec)
    for field, value in changes.items():
        if field == "items":
            continue
        if field in TEXT_LIMITS and not (field == "reference" and value is None):
            if not isinstance(value, str) or not value.strip() or len(value) > TEXT_LIMITS[field]:
                raise ValueError(f"{field} must contain 1–{TEXT_LIMITS[field]} characters")
        if field == "owner" and not _validate_participant(value, historical):
            raise ValueError("To-do owner must be user or a registered participant")
        if field == "next_actor" and value is not None and not _validate_participant(value, historical):
            raise ValueError("To-do next actor must be user, a registered participant or empty")
        if field == "due_at" and value is not None and not _valid_deadline(value):
            raise ValueError("To-do deadline must be Unix seconds within the supported date range")
        if field == "remind_next_actor" and type(value) is not bool:
            raise ValueError("Routing the deadline to the next actor must be true or false")
        if field == "follow_request" and value is not True:
            raise ValueError("A request link must be selected when the to-do is created")
        if field == "asked_id" and value is not None:
            positive_id(value, "To-do question ID")


def validate_check(check, message_id):
    fields = {"id", "schedule_revision", "due_at", "owner"}
    if (not isinstance(check, dict) or not fields <= check.keys() <= fields | {"recipient"}
            or not _valid_deadline(check["due_at"]) or not historical_participant(check["owner"])
            or not historical_participant(check.get("recipient", check["owner"]))):
        raise ValueError("Invalid timed to-do check")
    positive_id(check["id"], "To-do ID")
    positive_id(check["schedule_revision"], "To-do schedule revision")
    if not check["id"] <= check["schedule_revision"] < message_id:
        raise ValueError("To-do schedule must precede its check")


def check_recipient(item):
    return item["next_actor"] if item.get("remind_next_actor") else item["owner"]


def check_receipt(item, schedule_revision):
    receipt = dict(id=item["id"], schedule_revision=schedule_revision, due_at=item["due_at"], owner=item["owner"])
    recipient = check_recipient(item)
    if recipient != item["owner"]:
        receipt["recipient"] = recipient
    return receipt


def validate_answer_target(target, answer_id):
    if not isinstance(target, dict) or target.keys() != {"id", "revision", "owner"}:
        raise ValueError("Invalid to-do answer target")
    positive_id(target["id"], "To-do ID")
    positive_id(target["revision"], "To-do revision")
    if not target["id"] <= target["revision"] < answer_id or not participant_registry.valid_id(target["owner"]):
        raise ValueError("A to-do answer needs an earlier revision and an agent owner")


def is_answer_to(item, reply_to):
    return (item["result"] is None and item["next_actor"] == "user"
            and reply_to in (item["source_id"], item.get("asked_id")))


def validate_next(event, *, historical=False):
    if not isinstance(event, dict) or set(event) != {"actor", "owner", "todo_id", "request_id"}:
        raise ValueError("Invalid next to-do record")
    actor, owner = event["actor"], event["owner"]
    if not _validate_participant(owner, historical) or actor not in ("user", owner):
        raise ValueError("Only the owner or the user can change the next to-do")
    if event["todo_id"] is not None:
        positive_id(event["todo_id"], "To-do ID")
    validate_request_id(event["request_id"])


def _find_item(todos, ident):
    todo_id, number = parse_item_id(ident)
    entry = todos.get(todo_id)
    entries = entry.get("items", ()) if entry is not None else ()
    return (entry, entries[number - 1]) if number <= len(entries) else (entry, None)


def _is_open(todos, entry):
    """An item is open until it is done or superseded, or moved to an item that is closed."""
    seen = set()
    while entry["state"] == "moved":
        if entry["id"] in seen:
            return True
        seen.add(entry["id"])
        _, entry = _find_item(todos, entry["moved_to"])
        if entry is None:
            return True
    return entry["state"] == "open"


def open_items(todos, item):
    """IDs of a to-do's items that still block closing it, including points open in a child to-do."""
    return [entry["id"] for entry in item.get("items", ()) if _is_open(todos, entry)]


def public_item(item, next_todos, todos=None):
    is_next = item["result"] is None and next_todos.get(item["owner"]) == item["id"]
    entries = [dict(entry) for entry in item.get("items", ())]
    blocking = open_items(todos, item) if todos is not None else [e["id"] for e in entries if e["state"] == "open"]
    return dict(item, name=item.get("name"), project=gate_reminders.display_name(item["project"]), is_next=is_next,
                items=entries, open_items=blocking)


def _apply_item_op(todos, prior, event, record):
    """Return the changed to-dos {id: row} for one item operation on an open to-do."""
    changes, actor = event["changes"], event["actor"]
    op = next(iter(changes))
    arg = changes[op]
    entries = [dict(entry) for entry in prior.get("items", ())]
    stamp = dict(revision=record["id"], updated_at=record["ts"])
    if op == "item_add":
        entries.append(dict(id=entry_id(prior["id"], len(entries) + 1), text=arg["text"], link=arg["link"],
                            state="open"))
        return {prior["id"]: dict(prior, items=entries, **stamp)}
    number = arg["item"]
    if number > len(entries):
        raise ValueError(f"T{prior['id']} has no item {entry_id(prior['id'], number)}")
    entry = entries[number - 1]
    if entry["state"] != "open":
        raise ValueError(f"{entry['id']} is already {entry['state']}")
    changed = {}
    if op == "item_done":
        entry.update(state="done", result=arg["result"])
    elif op == "item_supersede":
        if type(entry["link"]) is int and arg["by"] <= entry["link"]:
            raise ValueError("Superseding an item requires a later decision than its linked message")
        seen = {entry["id"]}
        target = arg["to"]
        while target is not None:
            if target in seen:
                raise ValueError("Replacing this item would make a cycle")
            seen.add(target)
            _, replacement = _find_item(todos, target)
            if replacement is None:
                raise ValueError(f"No item {target}")
            target = replacement.get("moved_to") or replacement.get("superseded_to")
        entry.update(state="superseded", superseded_by=arg["by"], superseded_to=arg["to"])
    else:
        child = todos.get(arg["to"])
        if child is None or child["result"] is not None or child["id"] == prior["id"]:
            raise ValueError("An item can move only to another open to-do")
        landed = entry_id(child["id"], len(child.get("items", ())) + 1)
        entry.update(state="moved", moved_to=landed)
        child_entries = [dict(other) for other in child.get("items", ())]
        child_entries.append(dict(id=landed, text=entry["text"], link=entry["link"], state="open",
                                  moved_from=entry["id"]))
        changed[child["id"]] = dict(child, items=child_entries, **stamp)
    changed[prior["id"]] = dict(prior, items=entries, **stamp)
    return changed


def check_event(todos, event):
    """Refuse an update of an existing to-do that would break the item rules, without changing anything."""
    prior = todos.get(event["id"])
    changes = event["changes"]
    if prior is None:
        return
    if len(changes) == 1 and (op := next(iter(changes))) in ITEM_OPS:
        _apply_item_op(todos, prior, event, {"id": 0, "ts": ""})
    elif "result" in changes:
        blocking = open_items(todos, prior)
        if blocking:
            raise ValueError(f"T{prior['id']} still has open items: {', '.join(blocking)}. "
                             "Mark each done, move it or supersede it with the message that decided it.")


def apply_event(items, record):
    event = record["todo_event"]
    item_id = event["id"]
    changes = event["changes"]
    if item_id is None:
        item_id = record["id"]
        specs = changes.get("items", ())
        entries = [dict(id=entry_id(item_id, number), text=spec["text"], link=spec["link"], state="open")
                   for number, spec in enumerate(specs, 1)]
        item = dict({key: value for key, value in changes.items() if key != "items"},
                    id=item_id, created_at=record["ts"], result=None, items=entries)
    else:
        prior = items.get(item_id)
        if prior is None or prior["revision"] != event["revision"] or prior["result"] is not None:
            raise ValueError(f"Invalid to-do revision for #{item_id}")
        check_event(items, event)
        if len(changes) == 1 and next(iter(changes)) in ITEM_OPS:
            changed = _apply_item_op(items, prior, event, record)
            items.update(changed)
            return changed[item_id]
        if record.get("todo_ready") and (
                not prior.get("wait_for") or changes["next_actor"] != prior["owner"]):
            raise ValueError(f"Invalid to-do readiness for #{item_id}")
        item = dict(prior, **changes)
        if item["result"] is not None:
            item["next_actor"] = None
    if item.get("asked_id") is not None and item["source_id"] is None:
        raise ValueError("A personal to-do cannot link a question")
    if "todo_name" in record:
        item["name"] = record["todo_name"]
    if record.get("todo_wait") is not None:
        item["wait_for"] = record["todo_wait"]
    elif "todo_wait" in record or record.get("todo_ready") or item["result"] is not None:
        item.pop("wait_for", None)
    item.update(revision=record["id"], updated_at=record["ts"])
    items[item_id] = item
    return item
