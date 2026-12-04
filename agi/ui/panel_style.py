""
from .text import cell_width, fit, text_width


class Spanned(str):
    ""

    def __new__(cls, kind, spans=(), todo=None):
        self = super().__new__(cls, kind)
        self.spans, self.todo = tuple(spans), todo
        return self


def spanned(kind, spans):
    ""
    todo = getattr(kind, "todo", None)
    return Spanned(kind, spans, todo) if spans or todo is not None else kind


def spans_of(kind):
    return getattr(kind, "spans", ())


def todo_of(kind):
    return getattr(kind, "todo", None)


def cut_cells(text, start, end):
    ""
    out, at, first = "", 0, None
    for ch in text:
        width = cell_width(ch)
        if at >= start and at + width <= end:
            first = at if first is None else first
            out += ch
        at += width
    return out, (start if first is None else first)

KEY_WORDS = ("esc", "enter", "↑", "↓", "←", "→", "ctrl+", "tab", "choose", "closes", "back", "click")


def _keys_part(part):
    return any(word in part.casefold() for word in KEY_WORDS)


NAMES = {"/todo": ("To-do", "to-do"), "/tasks": ("Tasks", "tasks"), "/who": ("Who's here", "who"),
         "/decisions": ("Decisions", "decisions"), "/gates": ("Gates", "tasks"), "/whatsnew": ("What's new", "help"),
         "/find": ("Find", "chat"), "/catchup": ("Catch up", "chat"), "/settings": ("Settings", "settings")}


def shape(rows, menu=False, help=False, todo=False, command=None):
    ""
    rows = list(rows)
    title, keys, tab = "", "", "chat"
    if menu:
        title, keys, tab = "Commands", "↑↓ choose · Enter runs · Esc closes", "chat"
    elif help:
        title, keys, tab = "Shortcuts", "↑↓ scroll · Esc closes", "help"
    elif rows and rows[0][1] in ("key", "rule"):
        head = rows.pop(0)[0].strip("─ ").strip()
        parts = [part.strip() for part in head.split(" · ")]
        title = " · ".join(part for part in parts if not _keys_part(part))
        keys = " · ".join(part for part in parts if _keys_part(part))
        if title.casefold().startswith("to-do"):
            tab = "to-do"
        elif title.casefold().startswith("settings"):
            tab = "settings"
    if any(kind == "buttons" for _, kind in rows):
        title, keys = "Confirm", "←→ choose · Enter presses it · Esc cancels"
    if not title and command in NAMES:
        title, tab = NAMES[command]
    if (todo or not keys) and rows and _keys_part(rows[-1][0]) and rows[-1][1] in ("dim", "key"):
        keys = rows.pop()[0]
    if tab == "settings":
        rows = [("\t".join(text.rsplit(": ", 1)), kind) for text, kind in rows]

    rows = [(text, Spanned("panel", spans_of(kind), todo_of(kind)) if kind == "dim" else kind) for text, kind in rows]
    if keys and "esc" not in keys.casefold():
        keys += " · Esc closes"
    return title or "Panel", rows, keys or "Esc closes", tab


def box_width(width):
    ""
    return width


def _rank(part):
    ""
    low = part.casefold()
    if low.startswith("esc") or " esc" in low:
        return 0
    if "read it all" in low or (low.startswith("↓ ") and "more" in low):
        return 0
    if low.startswith("enter") or "more" in low:
        return 1
    if low.startswith(("↑", "←", "→")) or "choose" in low or "scroll" in low:
        return 2
    if low.startswith("?"):
        return 3
    return 4


SHORT = {"esc closes": "Esc", "esc back": "Esc", "esc cancels": "Esc", "↑↓ choose": "↑↓", "↑↓ scroll": "↑↓",
         "←→ change": "←→", "←→ choose": "←→"}


def key_row(keys, width):
    ""
    parts = sorted((part.strip() for part in keys.split(" · ") if part.strip()), key=_rank)
    if text_width(" · ".join(parts)) > width:
        parts = [SHORT.get(part.casefold(), part) for part in parts]
    while parts and text_width(" · ".join(parts)) > width:
        parts.pop()
    return " · ".join(parts)


def boxed(title, rows, keys, width):
    ""
    inner = width - 4
    top = f"╔═ {fit(title, inner - 2)} "
    top += "═" * max(0, width - 1 - text_width(top)) + "╗"
    pad = lambda text: "║ " + fit(text, inner) + " " * max(0, inner - text_width(fit(text, inner))) + " ║"
    body = [pad(text) for text, _ in rows] + ([pad(key_row(keys, inner))] if keys is not None else [])
    bottom = "╚" + "═" * max(0, width - 2) + "╝"
    return top, body, bottom


def lay(rows, width, tail_style=None):
    ""
    parts = [text.split("\t") for text, _ in rows if "\t" in text]
    names = [part[0] for part in parts]
    tails = [text_width(part[2]) for part in parts if len(part) > 2]
    tail = max(tails + [0])
    values = [text_width(part[1]) + (tail + 2 if tail else 0) for part in parts]
    column = max([text_width(name) for name in names] + [0]) + 3
    floor = min(column, max(12, width * 9 // 20))
    column = max(floor, min(column, width - max(values + [0]) - 1))
    if tail:
        column = min(column, max(2, width - tail - 2))
    value_width = max([text_width(part[1]) for part in parts] + [0])
    laid = []
    for text, kind in rows:
        if "\t" not in text:
            laid.append((text, kind))
            continue
        name, value, *count = text.split("\t")
        at = column
        name = fit(name, at - 2)
        line = name + " " * (at - text_width(name))
        if count:
            room = width - at - tail - 2
            value = fit(value, room) if 0 < room < text_width(value) else (value if room > 0 else "")
            line += value + " " * (min(value_width, max(room, 0)) - text_width(value)) + "  "
            start = text_width(line)
            spans = [(start, start + text_width(count[0]), tail_style(count[0]))] if tail_style else []
            laid.append((line + count[0], spanned(kind, spans)))
            continue
        laid.append((fit(line + value, width), kind))
    return laid


def friendly(stamp, now=None):
    ""
    from datetime import datetime
    now = now or datetime.now().astimezone()
    when = (datetime.fromisoformat(stamp) if isinstance(stamp, str) else datetime.fromtimestamp(stamp)).astimezone()
    days = (when.date() - now.date()).days
    clock = when.strftime("%H:%M")
    if days in (-1, 0, 1):
        return f"{('yesterday', 'today', 'tomorrow')[days + 1]} {clock}"
    day = when.strftime("%a %-d %b") + (when.strftime(" %Y") if when.year != now.year else "")
    return f"{day} {clock}"


LABEL = 8


def field_rows(label, text, width, kind="panel"):
    ""
    import textwrap
    lines = textwrap.wrap(" ".join(str(text).split()), max(10, width - LABEL)) or [""]
    return [((label if at == 0 else "").ljust(LABEL) + line, kind)
            for at, line in enumerate(lines)]


CHANGED = {"next_action": "next step", "next_actor": "who's next", "due_at": "due date", "wait_for": "wait",
           "title": "title", "reference": "report", "owner": "owner", "project": "project"}


def history_line(message, todo_id):
    ""
    event = message.get("todo_event")
    if not event:
        return None
    if event["id"] is None:
        if message["id"] != todo_id:
            return None
        return f"{event['actor'].capitalize()} added it"
    if event["id"] != todo_id:
        return None
    changes = event.get("changes") or {}
    who = event["actor"].capitalize()
    if "result" in changes:
        return f"{who} marked it done"
    renamed = isinstance(message.get("todo_name"), str)
    named = [CHANGED[key] for key in changes if key in CHANGED and not (renamed and key == "title")]
    if message.get("todo_name") and not named:
        return f"{who} named it {message['todo_name']}" if isinstance(message["todo_name"], str) else f"{who} renamed it"
    return f"{who} changed the " + (" and ".join([", ".join(named[:-1]), named[-1]] if len(named) > 1 else named)
                                    if named else "details")
