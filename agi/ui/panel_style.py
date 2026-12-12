"""The panel every board, menu and list fills (T6712): a title, its rows, its keys, drawn as a box over the chat
with the rail on a band beside it, the user's pick of B and C (#10785, research in
Reports/Development/AGI/2026-11-29-ui-overhaul-research). Also the words and layout panels share: dates as people say
them, labelled fields, two-column rows and a to-do's history in sentences."""
import re

from .text import cell_width, fit, text_width


class Spanned(str):
    """A row's style (`"dim"`, `"menu_on"`...) that also says which cells of the row's text take another style
    (`spans`: [(first cell, end cell, style name)]) and, for a row of /todo's list, which to-do it shows (`todo`: its
    ID, for a click on that row). It still compares and hashes as the plain style, so every place that reads a
    row's kind keeps working; only the box's drawing looks at the rest."""

    def __new__(cls, kind, spans=(), todo=None):
        self = super().__new__(cls, kind)
        self.spans, self.todo = tuple(spans), todo
        return self


def spanned(kind, spans):
    """`kind` with `spans`, keeping the to-do it carries; the plain kind when there is nothing to carry."""
    todo = getattr(kind, "todo", None)
    return Spanned(kind, spans, todo) if spans or todo is not None else kind


def spans_of(kind):
    return getattr(kind, "spans", ())


def todo_of(kind):
    return getattr(kind, "todo", None)


def cut_cells(text, start, end):
    """The part of `text` in cells [start, end) and the cell it begins at, whole characters only."""
    out, at, first = "", 0, None
    for ch in text:
        width = cell_width(ch)
        if at >= start and at + width <= end:
            first = at if first is None else first
            out += ch
        at += width
    return out, (start if first is None else first)

KEY_WORDS = ("esc", "enter", "↑", "↓", "←", "→", "ctrl+", "tab", "choose", "closes", "back", "click")


_ARROWS = set("↑↓←→")
_WORD = re.compile(r"[a-z]+\+?|[↑↓←→]")


def _keys_part(part):
    """A hint about keys: one of KEY_WORDS as a whole word or an arrow, never inside another word ("description"
    held "esc", "feedback" held "back", and such a title lost its words to the key row; #22905, T22907)."""
    words = set(_WORD.findall(part.casefold()))
    return bool(words & set(KEY_WORDS)) or any(word.startswith("ctrl+") or word in _ARROWS for word in words)


NAMES = {"/todo": ("To-do", "to-do"), "/tasks": ("Tasks", "tasks"), "/who": ("Who's here", "who"),
         "/decisions": ("Decisions", "decisions"), "/gates": ("Checks and merges", "tasks"), "/whatsnew": ("What's new", "help"),
         "/find": ("Find", "chat"), "/catchup": ("Catch up", "chat"), "/settings": ("Settings", "settings"),
         "/secrets": ("Secrets", "settings")}


def shape(rows, menu=False, help=False, todo=False, command=None):
    """Today's note rows as (title, body rows, keys, tab). The first row is the title when it is a heading (a "key"
    row such as /settings' or /todo's rule); its key words move to the keys; a list's last hint row becomes the keys."""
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
    if any(kind == "buttons" for _, kind in rows):   # a question: its buttons, and the keys between them
        title, keys = "Confirm", "←→ choose · Enter presses it · Esc cancels"
    if not title and command in NAMES:
        title, tab = NAMES[command]
    if (todo or not keys) and rows and _keys_part(rows[-1][0]) and rows[-1][1] in ("dim", "key"):
        keys = rows.pop()[0]
    if tab == "settings":                     # two columns, laid out at drawing by lay() (fix 3)
        rows = [("\t".join(text.rsplit(": ", 1)), kind) for text, kind in rows]
    # panel rows read in normal text: dim only for what is secondary (fix 1)
    rows = [(text, Spanned("panel", spans_of(kind), todo_of(kind)) if kind == "dim" else kind) for text, kind in rows]
    if keys and "esc" not in keys.casefold():   # every box says how to close it
        keys += " · Esc closes"
    return title or "Panel", rows, keys or "Esc closes", tab


def box_width(width):
    """The box across the chat: the whole width, so no cut-off chat shows beside it (T6712)."""
    return width


def _rank(part):
    """Which key hint goes last when a row is short of room (research-controls.md, #10954): Esc never, then the
    main action, moving, help, and the Ctrl chords first."""
    low = part.casefold()
    if low.startswith("esc") or " esc" in low:
        return 0
    if "read it all" in low or (low.startswith("↓ ") and "more" in low):   # what a question still needs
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
    """The box's keys as one row inside it, most needed first. Short of room, each hint first takes its short form
    ("Esc", "↑↓"), then hints drop whole from the least needed, so nothing is cut mid-word and the keys that change
    things stay findable (the user, #10933; Codex, #10992: Settings showed only "Esc closes")."""
    parts = sorted((part.strip() for part in keys.split(" · ") if part.strip()), key=_rank)
    if text_width(" · ".join(parts)) > width:
        parts = [SHORT.get(part.casefold(), part) for part in parts]
    while parts and text_width(" · ".join(parts)) > width:
        parts.pop()
    return " · ".join(parts)


def boxed(title, rows, keys, width):
    """The box: ╔═ Title ═…╗, ║ rows ║, ║ keys ║ (always drawn, inside), ╚═…═╝, `width` wide."""
    inner = width - 4
    top = f"╔═ {fit(title, inner - 2)} "
    top += "═" * max(0, width - 1 - text_width(top)) + "╗"
    pad = lambda text: "║ " + fit(text, inner) + " " * max(0, inner - text_width(fit(text, inner))) + " ║"
    body = [pad(text) for text, _ in rows] + ([pad(key_row(keys, inner))] if keys is not None else [])
    bottom = "╚" + "═" * max(0, width - 2) + "╝"
    return top, body, bottom


def lay(rows, width, tail_style=None):
    """Two-column rows ("name\tvalue") at `width`: the names line up and each value shows whole; on a narrow
    screen the name gives way first. A third part ("name\tvalue\tcount") is a column of its own at the row's end,
    always whole: the value is cut before it, then the name (the to-do's "3/8 left"). `tail_style(count)` names the
    style its cells take (see Spanned)."""
    parts = [text.split("\t") for text, _ in rows if "\t" in text]
    names = [part[0] for part in parts]
    tails = [text_width(part[2]) for part in parts if len(part) > 2]
    tail = max(tails + [0])
    values = [text_width(part[1]) + (tail + 2 if tail else 0) for part in parts]
    column = max([text_width(name) for name in names] + [0]) + 3
    floor = min(column, max(12, width * 9 // 20))    # names first (#10785): at least ~45% of a narrow row
    column = max(floor, min(column, width - max(values + [0]) - 1))   # one column for every row
    if tail:                                         # the count stays whole, however narrow
        column = min(column, max(2, width - tail - 2))
    value_width = max([text_width(part[1]) for part in parts] + [0])
    laid = []
    for text, kind in rows:
        if "\t" not in text:
            laid.append((text, kind))
            continue
        name, value, *count = text.split("\t")
        at = column                         # every row's value starts in the same column; fit cuts a long one
        name = fit(name, at - 2)
        line = name + " " * (at - text_width(name))
        if count:                           # the values' column, then the counts' column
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
    """Format a date for the panel, including the year in a different calendar year."""
    from datetime import datetime
    now = now or datetime.now().astimezone()
    when = (datetime.fromisoformat(stamp) if isinstance(stamp, str) else datetime.fromtimestamp(stamp)).astimezone()
    days = (when.date() - now.date()).days
    clock = when.strftime("%H:%M")
    if days in (-1, 0, 1):
        return f"{('yesterday', 'today', 'tomorrow')[days + 1]} {clock}"
    day = when.strftime("%a %-d %b") + (when.strftime(" %Y") if when.year != now.year else "")
    return f"{day} {clock}"


LABEL = 8                                    # "Waits   " and the other field labels, one column


def field_rows(label, text, width, kind="panel"):
    """One labelled field: the label in its column, the text wrapped beside it, each wrapped line under the text."""
    import textwrap
    lines = textwrap.wrap(" ".join(str(text).split()), max(10, width - LABEL)) or [""]
    return [((label if at == 0 else "").ljust(LABEL) + line, kind)
            for at, line in enumerate(lines)]


CHANGED = {"next_action": "next step", "next_actor": "who's next", "due_at": "due date", "wait_for": "wait",
           "title": "title", "reference": "report", "owner": "owner", "project": "project"}


def history_line(message, todo_id):
    """A to-do event as a plain sentence, or None when the message isn't about this to-do."""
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
    renamed = isinstance(message.get("todo_name"), str)   # a rename rewrites the title as it was, beside the name
    named = [CHANGED[key] for key in changes if key in CHANGED and not (renamed and key == "title")]
    if message.get("todo_name") and not named:           # a rename alone is journalled beside the change (ff2b4ae)
        return f"{who} named it {message['todo_name']}" if isinstance(message["todo_name"], str) else f"{who} renamed it"
    return f"{who} changed the " + (" and ".join([", ".join(named[:-1]), named[-1]] if len(named) > 1 else named)
                                    if named else "details")
