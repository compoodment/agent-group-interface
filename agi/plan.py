"""The plan, generated from the to-do records: one tree per project, never edited by hand (#18067).

A hand-written plan page drifted from the records within hours. This view reads them each time instead: every open
to-do sits under the request it came from (`source_id`), a to-do that waits for another sits under that one
(`todo:N`), and each row says who moves next, using the stored Next and hold state. To-dos nobody can be offered come
from `store.lint_todos`, the watcher's own rule, so this module keeps no copy of it.
"""
from datetime import datetime, timezone

from . import todo


def _state(item, now, held):
    """Who or what the row waits on, in a few words."""
    if item["id"] in held:
        return "held: " + held[item["id"]]
    wait = item.get("wait_for")
    if wait:
        return "waits on " + wait
    due = item.get("due_at")
    if due is not None and due > now:
        return "due " + datetime.fromtimestamp(due, timezone.utc).astimezone().strftime("%d %b %H:%M")
    actor = item.get("next_actor")
    if actor is None:
        # a pinned Next is offered to its owner even without a next actor (`agi todo ready`)
        return f"{item.get('owner')} (Next)" if item.get("is_next") else "no next actor"
    return "you" if actor == "user" else actor


def _waits_on_todo(item):
    wait = item.get("wait_for")
    if not wait:
        return None
    try:
        kind, _, target = todo.wait_target(wait)
    except ValueError:
        return None
    return target if kind == "todo" else None


def _in_project(item, project):
    return project is None or (item.get("project") or "").lower() == project.lower()


def build(items, *, project=None, now=None, held=None):
    """[(source_id or None, [node, ...])] in request order; a node is {item, state, children}.

    `items` are `store.list_todos()` rows and `held` is `store.held_todos()`. Only open to-dos appear. One that waits for another open to-do is placed
    under it; one that waits for a closed or missing to-do stays under its own request."""
    now = now if now is not None else datetime.now(timezone.utc).timestamp()
    held = held or {}
    open_rows = [item for item in items if item.get("result") is None and _in_project(item, project)]
    nodes = {item["id"]: {"item": item, "state": _state(item, now, held), "children": []} for item in open_rows}
    roots = []
    for item in open_rows:
        parent = _waits_on_todo(item)
        if parent in nodes and parent != item["id"]:
            nodes[parent]["children"].append(nodes[item["id"]])
        else:
            roots.append(nodes[item["id"]])
    groups = {}
    for node in roots:
        groups.setdefault(node["item"].get("source_id"), []).append(node)
    return sorted(groups.items(), key=lambda pair: (pair[0] is None, pair[0] or 0))


def _line(node, depth, width):
    item = node["item"]
    count = len(item.get("open_items") or ())
    items = f" · {count} open item{'s' if count != 1 else ''}" if count else ""
    head = f"{'  ' * depth}T{item['id']} {item.get('owner', '?')} [{node['state']}]{items}  {item.get('title', '')}"
    return head if len(head) <= width else head[:width - 1] + "…"


def render(groups, *, title_of=None, width=120):
    """Plain text: a line per request, its to-dos indented under it, waiting ones under what they wait for."""
    out = []
    for source, nodes in groups:
        label = f"#{source}" if source is not None else "no source request"
        if source is not None and title_of is not None:
            words = " ".join((title_of(source) or "").split())
            if words:
                label = (label + "  " + words)[:width]
        out.append(label)
        stack = [(node, 1) for node in reversed(nodes)]
        while stack:
            node, depth = stack.pop()
            out.append(_line(node, depth, width))
            stack.extend((child, depth + 1) for child in reversed(node["children"]))
        out.append("")
    return "\n".join(out).rstrip("\n") + "\n" if out else "Nothing open.\n"
