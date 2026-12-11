""

import curses
import functools
import os
import re
import sys
import textwrap
import time
import unicodedata
from datetime import datetime

from agi import __version__, admin_view, gates, store
from agi.ui import panel_style
from agi.ui.composer import MENU_ROWS, QUIT_WINDOW, SLOW_SEND, UNTIL_KEY, WAITING, question
from agi.ui.text import (ISO, ME, MENTION, REPLY, TASK, cell_width, clean, duration, fit, held_over_a_day,
                         helpers_tag, text_width, waiting_for, wrap)


LINK_ROOT = os.path.realpath(os.path.expanduser(os.environ.get("AGI_LINK_ROOT", "~")))
INLINE = re.compile(r"(`[^`\n]+`|\*\*[^*\n]+\*\*|~~[^~\n]+~~|(?<![\w*])\*[^*\s][^*\n]*?\*(?![\w*])"
                    r"|(?<!\w)_[^_\s][^_\n]*?_(?!\w)|\[[^\[\]\n]+\]\((?:https?://|/|~/)[^)\s]+\)|https?://[^\s)>]+)")

LINK = re.compile(r"\[([^\[\]\n]+)\]\(((?:https?://|/|~/)[^)\s]+)\)")
ITALIC = getattr(curses, "A_ITALIC", curses.A_DIM)
STYLE_BITS = curses.A_BOLD | curses.A_UNDERLINE | ITALIC
COMPOSER_ROWS = 5
FRAME_START = b"\x1b[?2026h\x1b[?25l"
FRAME_END = b"\x1b[?25h\x1b[?2026l"


HELP = [("Writing", None),
        ("Enter", "send"),
        ("Ctrl+J or Alt+Enter", "a new line (continues 1. and - lists)"),
        ("Tab", "complete a name or a command"),
        ("@", "mention claude or codex"),
        ("Ctrl+W", "delete the word before the cursor"),
        ("Esc Esc", "clear the message (↑ brings it back)"),
        ("Moving around", None),
        ("↑ ↓", "move in your message, or between lines"),
        ("Shift+↑ ↓", "your sent messages, to send again"),
        ("PgUp PgDn, wheel", "scroll the chat"),
        ("Esc", "back to the latest message"),
        ("Copy and paste", None),
        ("drag", "select text in the chat"),
        ("Ctrl+C", "copy the selection"),
        ("Ctrl+V", "paste text or an image"),
        ("drop a file", "attach it"),
        ("Backspace at the start", "drop the last attachment"),
        ("Boxes and lists", None),
        ("↑ ↓", "choose a row"),
        ("Enter", "open it, or confirm"),
        ("Esc", "back one step, changing nothing"),
        ("Ctrl+F", "find a to-do in /todo"),
        ("Commands", None),
        ("/", "every command, with what it does"),
        ("/reply N", "answer message N"),
        ("/find", "search the chat"),
        ("/todo /tasks /gates", "what's promised, in hand and merging"),
        ("/settings", "sound, notifications, mouse, posting"),
        ("Leaving", None),
        ("Ctrl+C twice", "quit")]


def help_rows(inner):
    ""
    column = max(text_width(name) for name, what in HELP if what is not None) + 4
    beside = inner - column >= 18
    rows = []
    for name, what in HELP:
        if what is None:
            rows.append((name, "heading"))
        elif beside:
            lines = textwrap.wrap(what, inner - column) or [""]
            rows.append((("  " + name).ljust(column) + lines[0], "panel"))
            rows += [(" " * column + line, "panel") for line in lines[1:]]
        else:
            rows.append(("  " + name, "key"))
            rows += [("    " + line, "panel") for line in textwrap.wrap(what, max(8, inner - 4))]
    return rows


PLACEHOLDER = "Message claude and codex · @ to mention"
SHORTCUTS_HINT = "? for shortcuts · ctrl+j newline"


PARTICIPANTS = ("claude", "codex", "admin")
ADMIN = store.ADMIN
MARK_GLYPHS = {"claude": "✓", "codex": "✓", "admin": "✓"}
RAIL_WIDTH, RAIL_FROM = 26, 80

REF = re.compile(r"(?<![\w#&/])([#T])(\d{1,9})\b")
TABLE_ROW = re.compile(r"\s*\|.*\|\s*")
TABLE_RULE = re.compile(r"\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*")
LEADING_NAMES = re.compile(r"^(?:@[\w-]+[\s,:]*)+")
DELIVERED = "○"


@functools.lru_cache(maxsize=1024)
def rail_words(text):
    ""
    return LEADING_NAMES.sub("", REPLY.sub("", " ".join(clean(text).split()))) or "…"


def glyph(name, acked):
    return MARK_GLYPHS[name] if acked else DELIVERED


@functools.lru_cache(maxsize=4096)
def recipients(sender, kind, text):
    ""
    if kind != "msg" or sender not in (store.USER, ADMIN, *store.AGENTS):
        return ()
    names = set(store.AGENTS) if sender == store.USER else set()
    if "@" in text:
        names |= store.mentioned_agents(text) - {sender}
    if "@" in text and store.mentioned(text, ("admin",)) and sender != ADMIN:
        names.add("admin")
    return tuple(name for name in PARTICIPANTS if name in names)


DATED_WIDTH = 60


class Meta(str):
    ""

    def __new__(cls, base, marks=()):
        glyphs = "".join(glyph(name, acked) + " " for name, acked in marks)
        value = super().__new__(cls, glyphs + base)
        value.marks, value.base = tuple(marks), base
        return value


class Mark(int):
    ""


class Source(list):
    ""


class CodeCopy(list):
    ""
    label = "Copy code"

    def __init__(self, segments, code):
        super().__init__(segments + [(self.label, curses.A_UNDERLINE)])
        self.column = sum(text_width(text) for text, _ in segments)
        self.code = code


def _table_cells(line):
    ""
    inner = line.strip()
    inner = inner[1:] if inner.startswith("|") else inner
    inner = inner[:-1] if inner.endswith("|") and not inner.endswith("\\|") else inner
    return [cell.strip().replace("\\|", "|") for cell in re.split(r"(?<!\\)\|", inner)]


def _tables(lines):
    ""
    found, fence, number = [], False, 0
    while number < len(lines):
        line = lines[number]
        if line.lstrip().startswith("```"):
            fence = not fence
        elif (not fence and number + 1 < len(lines) and TABLE_ROW.fullmatch(line)
              and TABLE_RULE.fullmatch(lines[number + 1])
              and len(_table_cells(lines[number + 1])) == len(_table_cells(line))):
            last = number + 1
            while last + 1 < len(lines) and TABLE_ROW.fullmatch(lines[last + 1]):
                last += 1
            found.append((number, last))
            number = last + 1
            continue
        number += 1
    return found


def _sourced(body, info, lines, code_rows=None):
    rows = []
    for segments, (line, joint, lead) in zip(body, info):
        if line is None:
            rows.append(segments)
            continue
        code_row = code_rows.get(line) if code_rows is not None else None
        if isinstance(code_row, range):
            code = "\n".join(lines[code_row.start:code_row.stop])
            rows.append(CodeCopy(segments, code) if code.strip() else segments)
            continue
        if code_row is False:
            rows.append(segments)
            continue
        row = Source(segments)
        row.line, row.joint, row.lead = line, joint, lead
        row.text = lines[line] if line < len(lines) else ""
        rows.append(row)
    return rows


def _written(text):
    ""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return ["".join(ch for ch in line if ch == "\t" or unicodedata.category(ch) != "Cc") for line in lines]


def _clusters(segments):
    ""
    column, out = 0, []
    for text, attr in segments:
        for ch in text:
            size = cell_width(ch)
            if not size and out:
                out[-1][0] += ch
                continue
            out.append([ch, attr, column, size])
            column += size
    return out


def _is_mark(attr):
    return isinstance(attr, Mark) or getattr(attr, "mark", False)


def _cut(row, cells):
    ""
    start, end = cells
    text, first, last = "", None, None
    for characters, attr, column, size in _clusters(row):
        if column < row.lead or _is_mark(attr):
            continue
        if not characters.isspace():
            first = column if first is None else first
            last = column + size
        if column + size > start and column < end:
            text += characters
    if first is None:
        return "", True, True
    return text, start <= first, end >= last


def _rows(body, meta=None, band=False):
    ""
    return [(row, meta if number == 0 else None, band) for number, row in enumerate(body)]


class Renderer:
    ""
    notes_first = 0

    left, rail_shown, gate_snapshot = 0, False, None
    drawn_rows, drawn_body = None, None
    rail_sorted = (None, [])
    rail_actions, rail_open = {}, None
    jumped_from = []
    rail_focus = None
    todo_focus = None
    todo_open = None
    todo_scroll = 0
    todo_said = None
    todo_all = None
    row_offsets = []
    selection = None
    press = None
    drag_mode = None



    def _inline(self, text, attr, out):
        ""
        for part in INLINE.split(text):
            if not part:
                continue
            link = LINK.fullmatch(part)
            if part.startswith("`") and part.endswith("`") and len(part) > 2:
                out.append((part[1:-1], self.attr["code"]))
            elif part.startswith("**") and part.endswith("**") and len(part) > 4:
                self._inline(part[2:-2], attr | curses.A_BOLD, out)
            elif part.startswith("~~") and part.endswith("~~") and len(part) > 4:
                self._inline(part[2:-2], attr | curses.A_DIM, out)
            elif len(part) > 2 and part[0] == part[-1] and part[0] in "*_":
                self._inline(part[1:-1], attr | ITALIC, out)
            elif link:
                site = re.match(r"https?://([^/]+)", link.group(2))
                target = link.group(2)
                hint = site.group(1) if site else link_hint(target)
                out += [(link.group(1), LinkAttr(attr | curses.A_UNDERLINE, target)),
                        (f" ↗ {hint}" if hint else " ↗", LinkAttr(self.attr["dim"], target, mark=True))]
            elif part.startswith(("http://", "https://")):
                out.append((part, LinkAttr(attr | curses.A_UNDERLINE, part)))
            else:
                for piece in MENTION.split(part):
                    if not piece:
                        continue
                    if MENTION.fullmatch(piece):
                        name = piece.lower()[1:]
                        fallback = attr | curses.A_BOLD
                        if name in store.AGENTS:
                            fallback = self.attr.get("participant_mention", fallback)
                        out.append((piece, self.attr["me"] if piece.lower() in ME else
                                    self.attr.get(f"{name}_mention", fallback)))
                    elif REF.search(piece):
                        at = 0
                        for found in REF.finditer(piece):
                            if found.start() > at:
                                out.append((piece[at:found.start()], attr))
                            kind = "message" if found.group(1) == "#" else "todo"
                            out.append((found.group(0), LinkAttr(attr | curses.A_UNDERLINE, (kind, int(found.group(2))))))
                            at = found.end()
                            target = (getattr(self, "by_id", None) or {}).get(int(found.group(2))) if kind == "message" else None
                            if target and piece[:found.start()].endswith("↪ "):
                                mine = target["sender"] == store.USER
                                out.append((" " + ("you" if mine else target["sender"]),
                                            Mark(self.attr["me"] if mine else self.attr["dim"])))
                        if at < len(piece):
                            out.append((piece[at:], attr))
                    elif self.highlight:
                        for bit in re.split(f"({re.escape(self.highlight)})", piece, flags=re.IGNORECASE):
                            if bit:
                                out.append((bit, self.attr["found"] if bit.casefold() == self.highlight.casefold()
                                            else attr))
                    else:
                        out.append((piece, attr))

    def _spans(self, text, attr=0, hangs=None, code_rows=None):
        ""
        out, fence_start, hangs = [], None, [] if hangs is None else hangs
        for number, line in enumerate(clean(text).split("\n")):
            if number:
                out.append(("\n", attr))
            hangs.append([])
            if line.lstrip().startswith("```"):
                if code_rows is not None:
                    code_rows[number] = False if fence_start is None else range(fence_start + 1, number)
                fence_start = number if fence_start is None else None
                continue
            if fence_start is not None:
                if code_rows is not None:
                    code_rows[number] = True
                out.append((line, self.attr["code"]))
                continue
            heading = re.match(r"#{1,4} (.*)", line)
            task = re.match(r"(\s*)[-*] \[([ xX])\] (.*)", line)
            bullet = re.match(r"(\s*)[-*] (.*)", line)
            numbered = re.match(r"(\s*)(\d{1,4}[.)]) (.*)", line)
            quote = re.match(r"\s*> ?(.*)", line)
            if heading:
                self._inline(heading.group(1), attr | curses.A_BOLD | curses.A_UNDERLINE, out)
            elif re.fullmatch(r"\s*(-{3,}|\*{3,}|_{3,})\s*", line):
                out.append(("─" * 12, Mark(self.attr["dim"])))
            elif task:
                out.append((task.group(1) + ("☑ " if task.group(2) != " " else "☐ "), Mark(self.attr["dim"])))
                hangs[-1] = [(" " * text_width(task.group(1) + "☐ "), 0)]
                self._inline(task.group(3), attr | curses.A_DIM if task.group(2) != " " else attr, out)
            elif bullet:
                out.append((bullet.group(1) + "• ", Mark(self.attr["dim"])))
                hangs[-1] = [(" " * text_width(bullet.group(1) + "• "), 0)]
                self._inline(bullet.group(2), attr, out)
            elif numbered:
                out.append((f"{numbered.group(1)}{numbered.group(2)} ", self.attr["dim"]))
                hangs[-1] = [(" " * text_width(f"{numbered.group(1)}{numbered.group(2)} "), 0)]
                self._inline(numbered.group(3), attr, out)
            elif re.match(r"skills:\s", line, re.IGNORECASE):
                self._inline(line, self.attr["dim"], out)
            elif quote:
                out.append(("▎ ", Mark(self.attr["dim"])))
                hangs[-1] = [("▎ ", self.attr["dim"])]
                self._inline(quote.group(1), attr | ITALIC, out)
            else:
                self._inline(line, attr, out)
        return out

    def _gridded(self, text, body, info, width, room):
        ""
        lines = clean(text).split("\n")
        for first, last in reversed(_tables(lines)):
            at = [n for n, row in enumerate(info) if row.line is not None and first <= row.line <= last]
            if not at:
                continue
            start = at[0]
            lead = body[start][0] if start == 0 else ("  ", 0)
            grid = self._grid(lines, first, last, (room if start == 0 else width) - text_width(lead[0]), lead)
            if grid is not None:
                body[start:at[-1] + 1] = [segments for segments, _ in grid]
                info[start:at[-1] + 1] = [row for _, row in grid]
        return body, info

    def _grid(self, lines, first, last, room, lead):
        ""
        from agi.ui.text import RowInfo
        count = len(_table_cells(lines[first]))
        sources = [first] + list(range(first + 2, last + 1))
        cells = []
        if any(len(_table_cells(lines[number])) > count for number in sources):
            return None
        for number in sources:
            written = (_table_cells(lines[number]) + [""] * count)[:count]
            row = []
            for cell in written:
                out = []
                self._inline(cell, curses.A_BOLD if number == first else 0, out)
                row.append(out)
            cells.append(row)
        widths = [max(1, max(sum(text_width(t) for t, _ in row[column]) for row in cells)) for column in range(count)]


        words = [max(1, max((text_width(word) for row in cells for word in "".join(t for t, _ in row[column]).split()),
                            default=1)) for column in range(count)]
        while 1 + sum(size + 3 for size in widths) > room:
            slack = [column for column in range(count) if widths[column] > words[column]]
            if not slack:
                return self._stacked(cells, sources, first, room, lead)
            widest = max(slack, key=lambda column: widths[column] - words[column])
            widths[widest] -= 1
        dim = Mark(self.attr["dim"])
        indent = text_width(lead[0])

        def border(left, middle, right):
            return [lead, (left + middle.join("─" * (size + 2) for size in widths) + right, dim)]

        grid = [(border("┌", "┬", "┐"), RowInfo(None, None, indent))]
        for index, (number, row) in enumerate(zip(sources, cells)):
            wrapped = [wrap([], "", segments, size) if segments else [[]] for segments, size in zip(row, widths)]
            for part in range(max(len(rows) for rows in wrapped)):
                segments = [lead, ("│", dim)]
                for rows, size in zip(wrapped, widths):
                    piece = [(t, a) for t, a in (rows[part] if part < len(rows) else [])]
                    while piece and piece[-1][0].isspace():
                        piece.pop()
                    segments += [(" ", 0)] + piece + [(" " * (size - sum(text_width(t) for t, _ in piece) + 1), 0),
                                                      ("│", dim)]
                grid.append((segments, RowInfo(number, None if part == 0 else " ", indent)))
            if index == 0:
                grid.append((border("├", "┼", "┤"), RowInfo(first + 1, None, indent)))
        grid.append((border("└", "┴", "┘"), RowInfo(None, None, indent)))
        return grid

    def _stacked(self, cells, sources, first, room, lead):
        ""
        from agi.ui.text import RowInfo
        size = room - 4
        if size < 8:
            return None
        dim = Mark(self.attr["dim"])
        indent = text_width(lead[0])

        def boxed(segments, line, top=False):
            out = []
            for part, row in enumerate(wrap([], "", segments, size) if segments else [[]]):
                while row and row[-1][0].isspace():
                    row = row[:-1]
                out.append(([lead, ("│ ", dim)] + row + [(" " * (size - sum(text_width(t) for t, _ in row)), 0),
                                                         (" │", dim)],
                            RowInfo(line, None if part == 0 else " ", indent)))
            return out

        def border(left, right, line):
            return [lead, (left + "─" * (size + 2) + right, dim)], RowInfo(line, None, indent)

        names = cells[0]
        header = []
        for number, name in enumerate(names):
            header += ([(" · ", self.attr["dim"])] if number else []) + name
        grid = [border("┌", "┐", None)] + boxed(header, first) + [border("├", "┤", first + 1)]
        for index, (number, row) in enumerate(zip(sources[1:], cells[1:])):
            if index:
                grid.append(border("├", "┤", None))
            lines = []
            for name, value in zip(names, row):
                lines += name + [(": ", 0)] + value + [("\n", 0)]
            section = boxed(lines[:-1], number)
            grid += section
        grid.append(border("└", "┘", None))
        return grid

    def _meta(self, message, width=None):
        ""
        try:
            when = datetime.fromisoformat(message["ts"])
            dated = (width is None or width >= DATED_WIDTH) and when.astimezone().date() != datetime.now().astimezone().date()
            stamp = when.strftime("%-d %b %H:%M" if dated else "%H:%M")
        except ValueError:
            stamp = "--:--"
        return Meta(f"#{message['id']} {stamp}", self.marks.get(message["id"], ()))

    def faint(self, name):
        ""
        return (self.attr[name] & ~curses.A_BOLD) | curses.A_DIM

    @staticmethod
    def _folded(message, by_id):
        ""
        task = TASK.match(message["text"]) if message["kind"] in ("claim", "release") else None
        if task and message["kind"] == "claim" and message.get("doing_update"):
            return True
        return bool(task) and int(task.group(1)) in by_id

    def update_marks(self):
        ""
        marks = {}
        for message in self.messages:
            number = message["id"]
            row = []
            names = recipients(message["sender"], message["kind"], message["text"])
            if ADMIN not in names and "reply_to" in message and admin_view.addressed_to_admin(message, lookup=self.by_id.get):
                names += (ADMIN,)
            for name in names:
                if self.acks.get(name, 0) >= number:
                    row.append((name, True))
                elif name != "admin" and any(first <= number <= last for first, last in self.wakes.get(name, ())):
                    row.append((name, False))
            if row:
                marks[number] = tuple(row)
        for number in self.marks.keys() | marks.keys():
            if self.marks.get(number) != marks.get(number):
                self.cache.pop(number, None)
        self.marks = marks

    def _proto_text(self, message):
        sender, kind, text = message["sender"], message["kind"], clean(message["text"])
        if kind == "claim":
            return f"{sender} claimed {text}", "dim"
        if kind == "release":
            return f"{sender} released {text}", "dim"
        todo_line = self._todo_text(message, text)
        if todo_line:
            return todo_line, "dim"
        text = ISO.sub(lambda match: match.group(1), text)
        text = re.sub(r"(\d+) seconds", lambda m: f"{int(m.group(1)) // 60} min" if int(m.group(1)) % 60 == 0
                      else duration(int(m.group(1))), text)
        text = text.replace("Agent loop guard: ", "Loop guard: ").replace("Agent rate guard: ", "Rate limit: ")
        text = text.replace("Autonomous mode enabled until", "Auto mode on until")
        text = text.replace("Autonomous mode disabled", "Auto mode off").replace(" agent messages per ", " agent messages / ")
        text = text.replace("; ", " · ").rstrip(".")
        return text, ("error" if self._is_refusal(message) else "dim")

    @staticmethod
    def _refs(text, attr):
        ""
        out, at = [], 0
        for found in REF.finditer(text):
            if found.start() > at:
                out.append((text[at:found.start()], attr))
            kind = "message" if found.group(1) == "#" else "todo"
            out.append((found.group(0), LinkAttr(attr | curses.A_UNDERLINE, (kind, int(found.group(2))))))
            at = found.end()
        return out + ([(text[at:], attr)] if at < len(text) or not out else [])

    @staticmethod
    def _todo_text(message, text):
        ""
        event, selection = message.get("todo_event"), message.get("todo_next")
        if event:
            changes, number = event["changes"], event["id"] or message["id"]
            title = text.split(" · ", 1)[1] if " · " in text else text
            if message.get("todo_ready"):
                return f"T{number} ready · next for {changes['next_actor']}"
            if event["id"] is None:
                due = changes.get("due_at")
                when = ""
                if due is not None:
                    try:
                        when = f" · due {datetime.fromtimestamp(due).astimezone().strftime('%d %b %H:%M')}"
                    except (OverflowError, OSError, ValueError):
                        when = " · due date set"
                return f"T{number} {changes['owner']} · {title}{when}"
            if set(changes) == {"result"}:
                return f"T{number} done · {' '.join(clean(changes['result']).split())}"
            return f"T{number} changed · {title}"
        if selection:
            if selection["todo_id"] is None:
                return f"{selection['owner']}'s next cleared"
            return f"T{selection['todo_id']} is {selection['owner']}'s next"
        return None

    def block(self, message, width):
        ""
        rows = self.cache.get(message["id"])
        if rows is not None:
            return rows
        meta = self._meta(message, width)
        room = width - text_width(meta) - 2
        sender, kind = message["sender"], message["kind"]
        text, quote = self._reply(message, width) if kind == "msg" else (message["text"], [])
        if kind == "msg" and message.get("attachments"):
            links = "\n".join(f"[▣ image · {ref['width']}×{ref['height']}]({store.attachment_path(ref)})"
                              for ref in message["attachments"])
            text = f"{text}\n{links}" if text.strip() else links
        if kind == "msg" and sender == store.USER:
            arrow = self.attr.get("user_band", self.attr["user"])
            hangs, info, code_rows = [], [], {}
            body = wrap([("❯ ", arrow)], "  ", self._spans(text, hangs=hangs, code_rows=code_rows),
                        room, hangs=hangs, info=info)
            body, info = self._gridded(text, body, info, room, room)
            rows = quote + _rows(_sourced(body, info, _written(text), code_rows), meta, band=True)
            events = self.tasks.get(message["id"], [])
            if events:
                rows.append(([("  └  ", self.attr["dim"]),
                              (self._task_summary(events), self.attr["dim"])], None, False))
        elif kind == "msg" and sender in (ADMIN, *store.AGENTS):
            header = [("● " + sender, self.attr[sender])]
            mine = self.addressed_to_me(message)
            rows = [(header, meta, False)] + quote

            hangs, info, code_rows = [], [], {}
            body = wrap([("  ", 0)], "  ", self._spans(text, hangs=hangs, code_rows=code_rows),
                        width, first_width=room, hangs=hangs, info=info)
            body, info = self._gridded(text, body, info, width, room)
            if mine:
                body = [row if line in code_rows else [("▌", self.attr["user"]), (row[0][0][1:], row[0][1])] + row[1:]
                        for row, (line, _, _) in zip(body, info)]
            rows += _rows(_sourced(body, info, _written(text), code_rows))
        elif self._folded(message, self.by_id):
            rows = []
        else:
            text, kind_name = self._proto_text(message)
            symbol = ("⚑ " if kind in ("claim", "release")
                      else "◷ " if message.get("todo_event") or message.get("todo_next") else "· ")
            info = []
            body = wrap([(symbol, self.attr["dim"])], "  ", self._refs(text, self.attr[kind_name]), room, info=info)
            rows = _rows(_sourced(body, info, text.split("\n")), meta)
        self.cache[message["id"]] = rows
        return rows

    def _reply(self, message, width):
        ""
        match = REPLY.match(message["text"])
        if not match:
            return message["text"], []
        target = self.by_id.get(int(match.group(1)))
        quote = [("  ", 0), (f"↪ #{match.group(1)}", self.attr["dim"])]
        if target:
            mine = target["sender"] == store.USER
            name = "you" if mine else target["sender"]
            snippet = " ".join(REPLY.sub("", clean(target["text"])).split())
            used = 2 + text_width(quote[1][0]) + 1 + text_width(name) + 2
            quote += [(" ", 0), (name, self.attr["me"] if mine else self.attr["dim"]),
                      (": " + fit(snippet, max(1, width - used - 2)), self.attr["dim"])]
        return message["text"][match.end():], [(quote, None, False)]

    def addressed_to_me(self, message):
        ""
        return store.addressed_to(message, store.USER, lookup=self.by_id.get)

    @staticmethod
    def mentions_me(message):
        ""
        return bool(store.mentioned(message["text"], tuple(name[1:] for name in ME)))

    @staticmethod
    def _task_summary(events):
        ""
        held, order, ended = {}, [], None
        for kind, agent, _ in events:
            if kind == "claim":
                held[agent] = True
                order.append(agent)
            elif agent in held:
                held[agent], ended = False, kind
        names = " → ".join(dict.fromkeys(order))
        if any(held.values()):
            return f"{names} is on it" if len(order) == 1 else f"{names} (on it)"
        return f"{names} took this · {'done ✓' if ended == 'done' else 'released'}"

    def _date_rule(self, message, width):
        try:
            label = datetime.fromisoformat(message["ts"]).strftime("%a %d %b %Y")
        except ValueError:
            label = message["ts"][:10]
        return self._rule(label, self.attr["rule"], width)

    def _rule(self, label, attr, width):
        ""
        label = f" {label} "
        side = max(2, (width - text_width(label)) // 2)
        return ([("─" * side + label + "─" * (width - side - text_width(label)), attr)], None, False)

    def blocks_backward(self, width):
        ""

        day = datetime.now().astimezone().date()
        if width != self.cache_width or day != getattr(self, "cache_day", None):
            self.cache.clear()
            self.cache_width, self.cache_day = width, day
            self.selection = None
        messages = self.view if self.view is not None else self.messages
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            block = self.block(message, width)
            if not block:
                continue
            previous = None
            for back in range(index - 1, -1, -1):
                if self.block(messages[back], width):
                    previous = messages[back]
                    break
            if (self.view is None and previous is not None and self.new_after is not None
                    and previous["id"] <= self.new_after < message["id"]):
                day = [self._date_rule(message, width)] if previous["ts"][:10] != message["ts"][:10] else []

                separator = [([], None, False), *day,
                             self._rule("new", LinkAttr(self.attr["user"], ("catchup", 0)), width),
                             ([], None, False)]
            elif previous is None or previous["ts"][:10] != message["ts"][:10]:
                separator = [([], None, False), self._date_rule(message, width), ([], None, False)]
            elif self._continues(previous, message):
                separator, block = [([], None, False)], self._without_header(block, width)
            elif previous["kind"] == "msg" or message["kind"] == "msg":
                separator = [([], None, False)]
            else:
                separator = []
            yield message, separator + block

    GROUP_SECONDS = 180

    def _continues(self, previous, message):
        ""
        if not (message["kind"] == previous["kind"] == "msg" and message["sender"] == previous["sender"]
                and message["sender"] in (ADMIN, *store.AGENTS) and not self.addressed_to_me(message)):
            return False
        try:
            gap = datetime.fromisoformat(message["ts"]) - datetime.fromisoformat(previous["ts"])
        except (ValueError, TypeError):
            return False
        return 0 <= gap.total_seconds() <= self.GROUP_SECONDS

    def _without_header(self, block, width):
        ""
        header, body = block[0], block[1:]
        meta = header[1]
        if not body or not meta:
            return block
        segments, _, band = body[0]
        if sum(text_width(text) for text, _ in segments) + text_width(meta) + 2 > width:
            return block
        return [(segments, meta, band)] + body[1:]

    def body_rows(self, width, height):
        ""
        need = height + self.scroll
        rows, owners, offsets, exhausted = [], [], [], True
        for message, block in self.blocks_backward(width):
            rows[:0] = block
            owners[:0] = [message["id"]] * len(block)
            offsets[:0] = range(len(block))
            if len(rows) >= need:
                exhausted = False
                break
        if exhausted:
            self.scroll = max(0, min(self.scroll, len(rows) - height))
        end = len(rows) - self.scroll
        self.row_owners = owners[max(0, end - height):end]
        self.row_offsets = offsets[max(0, end - height):end]
        return rows[max(0, end - height):end]



    def spot(self, y, x, clamp=False):
        ""
        index, column = y - self.rows_top, x - self.left
        count = len(self.shown_rows)
        if not count or not clamp and (column < 0 or not 0 <= index < count):
            return None
        if index < 0:
            index, column = 0, 0
        elif index >= count:
            index, column = count - 1, sys.maxsize
        return self.row_owners[index], self.row_offsets[index], max(0, column)

    def selected_cells(self, key):
        ""
        if not self.selection:
            return None
        first, last = sorted(self.selection)
        if not first[:2] <= key <= last[:2]:
            return None
        start = first[2] if key == first[:2] else 0
        end = last[2] + 1 if key == last[:2] else sys.maxsize
        return (start, end) if start < end else None

    def selected_text(self):
        ""
        if not self.selection:
            return ""
        first, last = sorted(self.selection)
        messages = []
        for message, block in self.blocks_backward(self.cache_width or self.chat_width()):
            if message["id"] < first[0]:
                break
            if message["id"] > last[0]:
                continue
            lines, group = [], []
            for offset, (segments, _, _) in enumerate(block):
                if not isinstance(segments, Source):
                    continue
                if group and segments.joint is None:
                    lines.append(self._copied_line(group))
                    group = []
                group.append((segments, self.selected_cells((message["id"], offset))))
            if group:
                lines.append(self._copied_line(group))
            lines = [line for line in lines if line is not None]
            if lines:
                messages.append("\n".join(lines))
        return "\n\n".join(reversed(messages))

    @staticmethod
    def _copied_line(group):
        ""
        cuts = [(row, _cut(row, cells)) for row, cells in group if cells]
        if not cuts:
            return None
        whole = len(cuts) == len(group) and cuts[0][1][1] and cuts[-1][1][2]
        if whole:
            return group[0][0].text
        text = ""
        for number, (row, (piece, _, _)) in enumerate(cuts):
            text += (row.joint or "") + piece if number else piece
        return text.rstrip() or None

    def clicked(self, y, x):
        ""
        area = getattr(self, "box_area", None)
        if area is not None:
            inside = area[0] <= y <= area[1] and x >= self.left
            return self.box_clicked(y, x - self.left) if inside else (self.escape() or True)
        if self.rail_shown and x < RAIL_WIDTH:
            return self.rail_clicked(self.rail_actions.get(y))
        index, x = y - self.rows_top, x - self.left
        for row, start, end, kind, number in getattr(self, "note_spots", ()):
            if y == row and start <= x < end:
                self.open_todo(number) if kind == "todo" else self.go_to(number)
                return True
        spot = getattr(self, "hint_spot", None)
        if spot and y == spot[0] and spot[1] <= x < spot[2]:
            self.jump_to_latest()
            return True
        if x < 0 or not 0 <= index < len(self.shown_rows):
            return False
        segments, right, _ = self.shown_rows[index]
        if isinstance(segments, CodeCopy) and segments.column <= x < segments.column + len(segments.label):
            self.copy_text(segments.code)
            return True
        width = self.chat_width()
        if right and x >= width - text_width(right) - 1:
            self.start_reply(self.row_owners[index])
            return True
        quoted = next((REPLY.match(text + " ") for text, _ in segments if text.startswith("↪ #")), None)
        if quoted:
            self.go_to(int(quoted.group(1)))
            return True
        column = 0
        for text, attr in segments:
            column += text_width(text)
            if x < column:
                target = getattr(attr, "target", None)
                if isinstance(target, tuple) and target[0] == "catchup":
                    self.show_catchup()
                    return True
                if isinstance(target, tuple):
                    self.open_todo(target[1]) if target[0] == "todo" else self.go_to(target[1])
                    return True
                if target:
                    self.open_link(target)
                    return True
                break
        return False

    def box_clicked(self, y, x):
        ""
        spot = (getattr(self, "box_rows", None) or {}).get(y)
        if spot is None:
            return True
        kind, value = spot
        if kind == "todo":
            self.todo_focus = value
            self.todo_key("\r")
            return True
        if kind == "buttons" and getattr(self, "confirming", None):
            start, text = value
            at = x - start
            for number, label in enumerate(getattr(self, "confirm_labels", ())):
                cell = f"▸ {label} ◂" if number == getattr(self, "confirm_focus", 1) else f"  {label}  "
                begin = text.find(cell)
                if begin >= 0 and begin <= at < begin + len(cell):
                    self.answer(number == 1)
                    return True
            return True
        panel = getattr(self, "panel_state", None)
        if panel is not None and self.notes == getattr(self, "panel_notes", None):
            if 1 <= value <= len(panel.rows) and panel.rows[value - 1].open is not None and panel.kind == "settings":
                panel.chosen = panel.rows[value - 1].item
                self.sync_panel()
                return True
            if 1 <= value <= len(panel.rows) and panel.rows[value - 1].open is not None:
                panel.chosen = panel.rows[value - 1].item
                shown = self.notes
                panel.open_chosen()
                if self.panel_state is panel and self.notes == shown and not self.confirming:
                    self.sync_panel()
            return True
        if value in getattr(self, "row_actions", {}) or value in [index for index, _, _ in self.linked_rows()]:
            self.pick = value
            self.pick_key("\r")
        return True

    def rail_clicked(self, action):
        if not action:
            return False
        if action[0] == "task":
            self.rail_open = action[1]
            self.go_to(action[1])
        elif action[0] == "todo":
            self.enter_todo()
        elif action[0] == "tasks":
            self.enter_rail()
        elif action[0] == "person":
            lines = textwrap.wrap(action[1], max(10, self.chat_width() - 3), subsequent_indent="  ")
            self.notes = [(line, "dim", UNTIL_KEY) for line in lines]
        else:
            self.show_gates()
        return True

    def go_to(self, message_id):
        ""
        here = (self.view, self.row_owners[0] if self.scroll and self.row_owners else None)
        if not self.jumped_from or self.jumped_from[-1] != here:
            self.jumped_from = (self.jumped_from + [here])[-20:]
        if self.jump_to(message_id):
            self.note(f"#{message_id} · Tab goes back · Esc to latest")
            return
        self.nav += 1
        self.read_store(lambda: store.read_messages(max(0, message_id - 15), limit=40),
                        functools.partial(self.went_to, message_id, self.nav))

    def went_to(self, message_id, nav, view):
        if nav != self.nav:
            return
        if isinstance(view, Exception):
            self.note(f"#{message_id} couldn't be read: {view}", "error")
            return
        self.view = view
        if not self.jump_to(message_id):
            self.view = None
            self.note(f"#{message_id} isn't in the chat log")
            return
        self.note(f"#{message_id} · Tab goes back · Esc to latest")

    def go_back(self):
        ""
        view, top = self.jumped_from.pop()
        self.view = view
        self.interacted = False
        if top is None or not self.jump_to(top):
            self.scroll = 0
        self.note("Back where you were" + (" · Tab again" if self.jumped_from else ""))

    def jump_to(self, message_id, needle=None):
        ""
        rows = self.body_height - (0 if self.hint_shown else 1)
        scroll = self._scroll_to(message_id, rows, needle)
        if scroll is None:
            return False
        self.scroll, self.pinned = scroll, (message_id, needle)
        return True

    @staticmethod
    def _match_row(block, needle):
        ""
        words = needle.casefold().split()
        if not words:
            return None
        flat, starts = "", []
        for segments, _, _ in block:
            starts.append(len(flat))
            flat += " ".join("".join(text for text, _ in segments).casefold().split()) + " "
        found = flat.find(" ".join(words))
        if found < 0:
            return None
        return max(n for n, start in enumerate(starts) if start <= found)

    def _scroll_to(self, message_id, rows, needle=None, *, width=None):
        ""
        below = 0
        for message, block in self.blocks_backward(width or self.cache_width or 80):
            below += len(block)
            if message["id"] == message_id:
                separator = next((n for n, row in enumerate(block) if row[0]), 0)
                down = 0
                match = self._match_row(block, needle) if needle else None
                if match is not None and match - separator >= rows - 1:
                    context = max(0, min(2, rows - 1))
                    down = match - separator - context
                return max(0, below - separator - rows - down)
        return None



    def chat_width(self):
        ""
        return self.win.getmaxyx()[1] - self.left

    def _put(self, y, x, text, attr=0):
        ""
        x += self.left
        height, width = self.win.getmaxyx()
        if 0 <= y < height and 0 <= x < width:
            try:
                self.win.addstr(y, x, fit(text, width - x) if text_width(text) > width - x else text, attr)
            except curses.error:
                pass

    def _band_attr(self, attr, band):
        ""
        if not (band and self.attr["band"]):
            return attr
        pair = curses.pair_number(attr & curses.A_COLOR)
        if not pair:
            return attr | self.attr["band"]
        if pair in self.on_band:
            return (attr & ~curses.A_COLOR) | curses.color_pair(self.on_band[pair])
        return attr

    def _draw_box(self, body, width):
        ""
        title, rows, keys, tab = self.panel
        box_width = panel_style.box_width(width)
        x = (width - box_width) // 2
        if len(rows) > body - 3 and tab != "help":
            rows = [row for row in rows if row[1] != "heading"]
        compact = body < 7
        titled = compact and body >= 4
        asking = bool(getattr(self, "confirming", None))
        if asking:
            inner = (width - 2) if compact else (box_width - 4)
            rows = [(line, kind) for text, kind in rows
                    for line in (textwrap.wrap(text, max(10, inner)) if kind == "user" else [text]) or [""]]
        keys_row = True
        room = max(0, body - (1 + titled) if compact else body - 3)
        lead = getattr(self, "panel_lead", 0)
        chosen = next((at for at, row in enumerate(rows) if row[1] in ("menu_on", "buttons")),
                      self.pick - self.notes_first - lead if self.pick is not None else 0)
        first = max(0, min(chosen - room + 1, len(rows) - room)) if chosen >= room else 0
        if tab == "help":
            first = self.help_scroll = max(0, min(getattr(self, "help_scroll", 0), len(rows) - room))
        if asking:
            words = [row for row in rows if row[1] != "buttons"]
            buttons = [row for row in rows if row[1] == "buttons"]
            space = max(1, room - len(buttons))
            scroll = self.confirm_scroll = max(0, min(getattr(self, "confirm_scroll", 0), len(words) - space))
            shown_all = scroll + space >= len(words)
            if shown_all or getattr(self, "confirm_seen", None) is not True:
                self.confirm_seen = shown_all or getattr(self, "confirm_seen", None) is True
            more = len(words) - scroll - space
            rows = words[scroll:scroll + space] + buttons
            said = [getattr(self, "confirm_warning", None)] if getattr(self, "confirm_warning", None) else []
            if shown_all:
                self.confirm_warning, said = None, []
            keys = " · ".join(said + ([f"↓ {more} more"] if more > 0 else []) + [keys])
            first, chosen = 0, 0
        panel = getattr(self, "panel_state", None)
        if panel is not None and self.pick is None and self.notes == getattr(self, "panel_notes", None):
            panel.offset = max(0, min(panel.offset, len(rows) - room))
            first = panel.offset
        rows = panel_style.lay(rows[first:first + room], box_width - 4)
        if compact:
            lines = ([(fit(title, width), curses.A_BOLD)] if titled else []) + [
                (fit(text, width - 2), None, kind) for text, kind in rows]
            y = max(0, body - len(lines) - 1)
            self.box_area, self.box_rows = (y, y + len(lines)), {}
            for row in range(y, y + len(lines) + 1):
                self._put(row, 0, " " * width, 0)
            for number, line in enumerate(lines):
                if len(line) == 2:
                    self._put(y + number, 0, line[0], line[1])
                    continue
                text, _, kind = line
                at = number - titled
                self.box_rows[y + number] = ("buttons", (1, text)) if kind == "buttons" else (
                    ("todo", panel_style.todo_of(kind)) if panel_style.todo_of(kind) is not None else
                    ("row", self.notes_first + first + at + lead))
                chosen = kind == "menu_on" or (self.pick is not None and self.pick == self.notes_first + first + at + lead)
                own = (0 if kind in ("panel", "dim") else curses.A_BOLD if kind == "heading"
                       else self.attr.get(kind, 0))
                self._put(y + number, 1, text, self.attr["menu_on"] if chosen else own)
                self._put_spans(y + number, 1, text, kind, chosen)
            if keys_row:
                self._put(y + len(lines), 1, panel_style.key_row(keys, width - 2), self.attr["dim"])
            return
        top, lines, bottom = panel_style.boxed(title, rows, keys if keys_row else None, box_width)
        y = max(0, body - len(lines) - 2)
        self.box_area, self.box_rows = (y, y + len(lines) + 1), {}
        self._put(y, x, top, self.attr["key"])
        rows = rows + [("", "keys")] * keys_row
        for number, (line, (_, kind)) in enumerate(zip(lines, rows)):
            chosen = kind == "menu_on" or (self.pick is not None
                                           and self.pick == self.notes_first + first + number + lead)
            self._put(y + 1 + number, x, line, self.attr["rule"])
            if kind != "keys":
                self.box_rows[y + 1 + number] = ("buttons", (x + 2, line[2:-2])) if kind == "buttons" else (
                    ("todo", panel_style.todo_of(kind)) if panel_style.todo_of(kind) is not None else
                    ("row", self.notes_first + first + number + lead))
            own = (0 if kind in ("panel", "dim") else curses.A_BOLD if kind in ("heading", "buttons")
                   else self.attr["dim"] if kind == "keys" else self.attr.get(kind, 0))
            self._put(y + 1 + number, x + 2, line[2:-2], self.attr["menu_on"] if chosen else own)
            self._put_spans(y + 1 + number, x + 2, line[2:-2], kind, chosen)
        self._put(y + 1 + len(lines), x, bottom, self.attr["key"])

    def _put_spans(self, y, x, text, kind, chosen):
        ""
        for start, end, name in panel_style.spans_of(kind):
            piece, at = panel_style.cut_cells(text, start, end)
            if piece:
                self._put(y, x + at, piece, self.attr.get(name, 0) | (curses.A_REVERSE if chosen else 0))

    def _put_row(self, y, row, width):
        if getattr(self, "scrim", False):
            original = self._put

            def dimmed(y, x, text, attr=0):
                original(y, x, text, attr | curses.A_DIM)
            self._put = dimmed
            try:
                return self._put_row_plain(y, row, width)
            finally:
                del self._put
        return self._put_row_plain(y, row, width)

    def _put_row_plain(self, y, row, width):
        segments, right, band = row
        if band and self.attr["band"]:
            self._put(y, 0, " " * width, self.attr["band"])
        x = 0
        for text, attr in segments:
            self._put(y, x, text, self._band_attr(attr, band))
            x += text_width(text)
        if right:
            x = width - text_width(right)
            for name, acked in getattr(right, "marks", ()):
                self._put(y, x, glyph(name, acked), self._band_attr(self.faint(name), band))
                x += 2
            base = getattr(right, "base", right)
            self._put(y, x, base, self.attr["meta"] | (self.attr["band"] if band else 0))

    def _put_selected(self, y, row, cells):
        ""
        segments, _, _ = row
        start, end = cells
        for characters, attr, column, size in _clusters(segments):
            if column >= segments.lead and column + size > start and column < end:


                self._put(y, column, characters, attr & STYLE_BITS | curses.A_REVERSE)

    def activity(self, width):
        if not self.presence:
            return [("○ checking who's here…", self.attr["dim"])]
        parts = []
        now = time.time()
        for agent in store.AGENTS:




            info = self.presence.get(agent, {})
            state = info.get("state", "unknown")
            held = sorted(int(path[5:]) for path, who in self.claims.items()
                          if who == agent and path.startswith("task:")
                          and path[5:].isascii() and path[5:].isdigit())

            task = f"#{held[-1]}" + (f" +{len(held) - 1}" if len(held) > 1 else "") if held else ""
            since = info.get("since")
            if state == "working":
                text = f"✻ {agent} working" + (f" · {task}" if task else "") + \
                    (f" · {duration(now - since)}" if since else "")
                attr = self.attr[agent]
            elif state == "unknown" and info.get("reachable"):


                text = f"○ {agent} idle" + (f" · {task}" if task else "") + \
                    (f" · {duration(now - since)}" if since else "")
                attr = self.attr["dim"]
            elif info.get("reachable", state in ("idle", "listening")):
                text = f"○ {agent} waiting · {task}" if task else f"○ {agent} idle"
                attr = self.attr[agent] if task else self.attr["dim"]
            else:
                text, attr = f"○ {agent} away" + (f" · {task}" if task else ""), self.attr["dim"]
            member = info.get("member") or {}
            if member.get("session") and not member.get("joined"):
                text, attr = f"○ {agent} left" + (f" · {task}" if task else "") + f" · /join {agent}", self.attr["dim"]
            elif member.get("joined") and not member.get("reachable") and state != "working":

                text, attr = (f"○ {agent} connection stopped" + (f" · {task}" if task else "") + " · /who",
                              self.attr["error"] if "error" in self.attr else self.attr["dim"])
            if member.get("pending") and member.get("pending_reachable"):
                text += f" · another session wants to join: /join {agent}"
            if info.get("note"):
                text += f" · {' '.join(clean(info['note']).split())}"
            parts.append((text, attr))
        return parts

    def jump_hint(self, width):
        ""
        count, senders = len(self.unseen), ", ".join(dict.fromkeys(self.unseen.values()))
        if self.view is not None:
            waiting = f" · {count} new" if count else ""
            return self._hint(width, f" History view{waiting} · Esc returns to latest ", f" History{waiting} · Esc ")
        if self.scroll and self.unseen:
            return self._hint(width, f" ▼ {count} new · {senders} · Esc to jump ",
                              f" ▼ {count} new · Esc to jump ", f" ▼ {count} new · Esc ")
        if self.scroll:
            return self._hint(width, " ▼ Esc to jump to latest ", " ▼ Esc ")
        return ""

    @staticmethod
    def _hint(width, *options):
        ""
        return next((text for text in options if text_width(text) <= width), None) or fit(options[-1], width)

    @staticmethod
    def _share(parts, width, gap=3):
        ""
        room = width - gap * (len(parts) - 1)
        left, out = len(parts), {}
        for number in sorted(range(len(parts)), key=lambda n: text_width(parts[n][0])):
            cap = min(text_width(parts[number][0]), max(1, room // left))
            out[number] = (fit(parts[number][0], cap), parts[number][1])
            room, left = room - cap, left - 1
        return [out[number] for number in range(len(parts))]

    def footer(self):
        guard = self.guard
        mode = guard.get("mode")
        if mode is None:
            return "checking mode…", self.attr["dim"]
        if mode in ("normal", "auto", "custom"):
            label = "custom" if mode == "auto" else mode
            window = guard.get("window_seconds") or 60
            per = "min" if window == 60 else f"{window // 60} min" if window % 60 == 0 else f"{window} s"
            left = f"{label} · {guard.get('used', 0)}/{guard.get('message_limit')} per {per}"
            if label == "custom" and guard.get("expires_at"):
                left += f" until {datetime.fromtimestamp(guard['expires_at']).strftime('%H:%M')}"
            if guard.get("blocked") and self.retry_left() > 0:
                return f"{left} · full, agents wait {duration(self.retry_left())}", self.attr["error"]
            return left, self.attr["dim"]
        if mode in ("quiet", "paused"):
            return "paused · agents can't post · /resume", self.attr["error"]
        if mode == "autonomous":
            left = f"auto until {datetime.fromtimestamp(guard['expires_at']).strftime('%H:%M')}"
            if guard.get("blocked") and self.retry_left() > 0:
                left += f" · agents rate-limited for {duration(self.retry_left())}"
                return left, self.attr["error"]
            return left, self.attr["dim"]
        if guard.get("blocked"):
            if self.refused:
                return "agents paused · your turn", self.attr["error"]
            return "your turn", self.attr["dim"]
        return f"agents {guard.get('agent_streak', 0)}/{guard.get('limit', store.GUARD_LIMIT)} before your turn", self.attr["dim"]

    def draw(self):
        self.win.erase()
        height, width = self.win.getmaxyx()
        if height < 8 or width < 30:
            self._put(0, 0, "Please enlarge the terminal")
            self._show()
            return
        now = time.monotonic()

        self.notes = [n for n in self.notes if (n[2] is None or n[2] > now)
                      and (n[1] != "quote" or self.draft.startswith("/reply"))]
        full = width
        self.rail_shown = width >= RAIL_FROM
        self.left = 0
        if self.rail_shown:
            self.draw_rail(height - 1)
            self.left = RAIL_WIDTH + 1
            width -= self.left
        lines, (cursor_row, cursor_col) = self.composer_lines(width)
        options = self.menu()
        if options:
            want = min(len(options), MENU_ROWS)
        else:
            want = len(HELP) + 2 if self.help else len(self.notes)
            if self.todo_focus is not None:
                want = max(want + 1, 12)



        rule_note = None


        if (not options and not self.help and self.todo_focus is None and len(self.notes) == 1
                and self.notes[0][1] != "quote" and not (self.notes == self.board or self.gates_visible())):
            rule_note, want = self.notes[0][:2], 0



        hint = None if getattr(self, "confirming", None) else self.jump_hint(width)
        activity = not self.rail_shown
        room = height - 4 - activity - bool(hint)
        shown = max(1, min(len(lines), COMPOSER_ROWS, room - want))
        want = min(want, room - shown)
        top = max(0, min(cursor_row - shown + 1, len(lines) - shown))
        if options:
            selected = min(self.menu_index, len(options) - 1)
            first = max(0, min(selected - want + 1, len(options) - want))
            note_rows = []
            for number in range(first, first + want):
                choice = options[number]
                marker = "› " if number == selected else "  "
                line = f"{marker}{choice.title} · {choice.description}"
                note_rows.append((fit(line, width - 2), "menu_on" if number == selected else "dim"))
        elif self.help:
            inner = panel_style.box_width(width) - 4
            rows = help_rows(inner) + [("", "panel"), (f"AGI {__version__}", "dim")]
            self.help_scroll = max(0, getattr(self, "help_scroll", 0))
            note_rows = rows
        else:

            board_visible = (self.notes == self.board or self.gates_visible()
                             or self.notes == getattr(self, "release_board", None)
                             or self.notes == getattr(self, "decision_board", None))
            first = 0 if board_visible else max(0, len(self.notes) - want)
            if self.pick is not None and want > 0:
                first = min(max(first, self.pick - want + 1), self.pick)
            if self.notes == getattr(self, "panel_notes", None):
                first, want = 0, len(self.notes)
            visible = self.notes[first:first + want]
            self.notes_first = first
            whole = self.notes == getattr(self, "panel_notes", None)
            note_rows = [(text if whole or (self.confirming and kind == "user") else fit(text, width - 2), kind)
                         for text, kind, _ in visible]
            if self.todo_focus is not None:
                note_rows = self.todo_view(width, want)
        images = self.image_row(width)
        if images:
            note_rows = note_rows + [(images, "user")]

        panel_open = bool(note_rows) and (bool(options) or bool(self.help) or self.todo_focus is not None
                                          or (rule_note is None and len(self.notes) > 1))
        self.panel = None
        if panel_open:
            self.panel_lead = 1 if note_rows and note_rows[0][1] in ("key", "rule") else 0
            self.panel = panel_style.shape(note_rows, menu=bool(options), help=bool(self.help),
                                           todo=self.todo_focus is not None,
                                           command=getattr(self, "panel_command", None))
            note_rows = []
        self.scrim = bool(self.panel)


        bottom = 1 + 1 + shown + 1 + activity + len(note_rows) + bool(hint)
        body = max(1, height - bottom)
        self.body_height, self.hint_shown = body, bool(hint)
        if self.pinned is not None:
            (message_id, needle), self.pinned = self.pinned, None
            scroll = self._scroll_to(message_id, body, needle, width=width)
            self.scroll = self.scroll if scroll is None else scroll
        rows = self.body_rows(width, body)
        if self.unseen and any(self.row_owners):
            newest = max(owner for owner in self.row_owners if owner)
            self.unseen = {message_id: sender for message_id, sender in self.unseen.items() if message_id > newest}
            hint = self.jump_hint(width) if hint else hint
        if self.rail_shown and (rows, body) != (self.drawn_rows, self.drawn_body):




            self.win.redrawln(0, height)
        self.drawn_rows, self.drawn_body = rows, body
        y = body - len(rows)
        self.rows_top, self.shown_rows = y, rows
        for index, row in enumerate(rows):
            self._put_row(y, row, width)
            cells = self.selection and isinstance(row[0], Source) and self.selected_cells(
                (self.row_owners[index], self.row_offsets[index]))
            if cells:
                self._put_selected(y, row, cells)
            y += 1
        self.box_area = self.box_rows = None
        if self.panel:
            self._draw_box(body, width)
        self.hint_spot = None
        if hint:
            x = max(0, (width - text_width(hint)) // 2)
            self._put(body, x, hint, curses.A_REVERSE)
            self.hint_spot = (body, x, x + text_width(hint))
        y = body + bool(hint)
        self.note_spots = []
        for number, (text, kind) in enumerate(note_rows):
            chosen = self.pick is not None and self.pick == self.notes_first + number
            self._put(y, 2, text, self.attr["menu_on"] if chosen else self.attr[kind])
            self.note_spots += [(y, *spot) for spot in self.note_links(text, 2)]
            y += 1
        if activity:
            x = 0
            for text, attr in self._share(self.activity(width), width):
                self._put(y, x, text, attr)
                x += text_width(text) + 3
            y += 1
        self._put(y, 0, "─" * width, self.attr["rule"])


        x = 1
        status = []
        if self.sending:
            slow = self.sending_since is not None and time.monotonic() - self.sending_since > SLOW_SEND
            status.append(("sending… slow drive" if slow else "sending…", self.attr["sending"]))
        elif self.waiting_for_drive() or (self.opening and not self.loaded):
            status.append((WAITING, self.attr["sending"]))
        if time.time() - self.ctrl_c_at < QUIT_WINDOW:
            status.append(("ctrl+c again to quit", self.attr["dim"]))
        elif self.draft and time.time() - self.esc_at < QUIT_WINDOW:
            status.append(("esc again to clear", self.attr["dim"]))
        elif self.esc_hint() and not getattr(self, "panel", None):
            status.append((self.esc_hint(), self.attr["dim"]))
        for text, attr in status:
            self._put(y, x, f" {text} ", attr)
            x += text_width(text) + 3
        if rule_note is None and getattr(self, "whatsnew", None) and x + 6 < width:
            rule_note = (f"new in AGI {self.whatsnew['version']} · /whatsnew · Esc hides it", "key")
        if rule_note is not None and x + 6 < width:
            text = fit(rule_note[0], width - x - 3)
            self._put(y, x, f" {text} ", self.attr[rule_note[1]])
            self.note_spots += [(y, *spot) for spot in self.note_links(text, x + 1)]
        y += 1
        composer_top = y
        for number in range(shown):
            index = top + number
            prefix = "❯ " if index == 0 else "  "
            self._put(y, 0, prefix, self.attr["user"])
            self._put(y, 2, lines[index], 0)
            y += 1

        footer_has_hint = text_width(self.footer()[0]) + text_width(SHORTCUTS_HINT) + 6 <= full
        if not self.draft and getattr(self, "secret", None) is None:
            placeholder = PLACEHOLDER if footer_has_hint else "? for shortcuts · " + PLACEHOLDER
            self._put(composer_top, 2, fit(placeholder, width - 3), self.attr["dim"])
        self._put(y, 0, "─" * width, self.attr["rule"])
        y += 1
        chat_left, self.left, width = self.left, 0, full
        left, left_attr = self.footer()
        hints = SHORTCUTS_HINT
        self._put(y, 2, left, left_attr)
        if text_width(left) + text_width(hints) + 6 <= width:
            self._put(y, width - text_width(hints) - 1, hints, self.attr["dim"])
        self.left = chat_left
        self.win.move(composer_top + cursor_row - top, min(full - 1, chat_left + 2 + cursor_col))
        self._show()

    def draw_rail(self, height):
        ""
        people, tasks, gates, todo = self.rail_people(), self.rail_tasks(), self.rail_gates(), self.rail_todo()
        room = height - len(people) - (len(gates) + 1 if gates else 0) - len(todo) - 2
        kept, shown = [], 0
        for task in tasks:
            rows = self.rail_task(*task)
            left = len(tasks) - shown - 1
            if len(kept) + len(rows) + (left > 0) > room:
                break
            kept += rows
            shown += 1
        dim = self.attr["dim"]
        more = [(f"+{len(tasks) - shown} more", dim, ("tasks",))] if shown < len(tasks) else []
        empty = "checking…" if self.task_list is None else "none in hand"
        rows = (people + [("", 0, None), ("tasks", dim, None)] + (kept or ([] if more else [(empty, dim, None)]))
                + more + todo)
        if gates:
            rows += [("", 0, None)] + gates
        self.rail_actions = {}
        band = self.attr.get("raised")
        for y, (text, attr, action) in enumerate(rows[:height]):
            if band:
                self._put(y, 0, " " * RAIL_WIDTH, self.attr["raised"])
            if text in ("agents", "tasks", "to-do", "gates"):
                heading = text.upper() + " "
                if band:
                    self._put(y, 0, heading, self.attr["raised"] | curses.A_BOLD)
                else:
                    self._put(y, 0, heading + "─" * (RAIL_WIDTH - 2 - len(heading)),
                              self.attr.get("p_rule", self.attr.get("rule", 0)))
            else:
                self._put(y, 0, fit(text, RAIL_WIDTH - 1), self._band_attr(attr, True) if band else attr)
            if action:
                self.rail_actions[y] = action
        if band:
            for y in range(len(rows[:height]), height):
                self._put(y, 0, " " * RAIL_WIDTH, self.attr["raised"])
        for y in range(height):
            self._put(y, RAIL_WIDTH, "│", self.attr["rule"])

    def rail_people(self):
        ""
        dim = self.attr["dim"]
        rows = [("agents", dim, None)]
        for text, attr in self.activity(RAIL_WIDTH):
            head, _, rest = text.partition(" · ")
            rows.append((head, attr, ("person", text)))
            if rest:
                rows.append(("  " + rest, dim, ("person", text)))
        if "admin" in self.acks:
            rows.append((f"{MARK_GLYPHS['admin']} admin read #{self.acks['admin']}", self.faint("admin"), None))
        return rows

    def rail_tasks(self):
        ""
        if self.task_list is None:
            return []
        if self.rail_sorted[0] is self.task_list:
            return self.rail_sorted[1]
        held, handoffs, ended = [], [], []
        dim = self.attr["dim"]
        for task in self.task_list:
            if task["state"] == "claimed":

                stale = held_over_a_day(task)
                held.append((task, task["owner"], self.attr.get(store.USER if stale else task["owner"], 0)))
            elif task["state"] == "released" and (task.get("note") or task.get("handoff_to")
                                                  or task.get("reminder_gate") is not None
                                                  or task.get("reminder_due") is not None):
                handoffs.append((task, waiting_for(task), dim))
            elif task["state"] == "done" and len(ended) < 3:
                ended.append((task, f"✓ {task['owner']}", dim))
        self.rail_sorted = (self.task_list, held + handoffs + ended)
        return self.rail_sorted[1]

    def esc_hint(self):
        ""
        if getattr(self, "confirming", None):
            return None
        if getattr(self, "selection", None):
            return "esc clears the selection"
        if getattr(self, "todo_open", None) is not None:
            return "esc back to the list"
        if getattr(self, "todo_focus", None) is not None or getattr(self, "rail_focus", None) is not None:
            return "esc back to typing"
        return None

    STALE_CONTACT = 30 * 60

    def out_of_touch(self, task):
        ""
        if task["state"] != "claimed":
            return None
        member = (getattr(self, "presence", {}).get(task["owner"]) or {}).get("member") or {}
        contact = member.get("last_contact")
        if member.get("reachable") or not contact or time.time() - contact < self.STALE_CONTACT:
            return None
        return duration(time.time() - contact)

    def rail_task(self, task, who, attr):
        ""
        action, words = ("task", task["id"]), rail_words(task["text"])
        header = (f"#{task['id']} {who}{helpers_tag(task)} {self._since(task['event_ts'])}", attr, action)
        if task["id"] == self.rail_focus:
            header = (header[0], self.attr["menu_on"], action)

        doing = " ".join(clean(task.get("doing") or "").split()) if task["state"] == "claimed" else ""
        quiet = self.out_of_touch(task)
        if quiet:
            words_rows = [(fit(f"  away {quiet}: /unclaim", RAIL_WIDTH - 1), self.attr.get(store.USER, attr),
                           action)]
        else:
            words_rows = []
        name = " ".join(clean(task.get("name") or "").split())
        if task["id"] != self.rail_open and name:
            head = (name, self.attr["menu_on"] if task["id"] == self.rail_focus else attr, action)
            return [head, (fit("  " + header[0], RAIL_WIDTH - 1), self.attr["dim"], action)] + words_rows
        if task["id"] != self.rail_open:
            return ([header] + ([("  ▸ " + doing, attr, action)] if doing else []) + words_rows
                    + [("  " + words, self.attr["dim"], action)])
        lines = lambda text, lead: ["".join(piece for piece, _ in row)
                                    for row in wrap([(lead, 0)], "  ", [(text, 0)], RAIL_WIDTH - 1)]
        rows = [(line, attr, action) for line in lines(doing, "  ▸ ")[:3]] if doing else []
        if task["state"] == "claimed" and task.get("until_done"):
            rows += [(line, self.attr["dim"], action)
                     for line in lines(f"until all {' '.join(clean(task['until_done']).split())} to-dos are done", "  ")[:2]]
        return ([(header[0], self.attr["menu_on"], action)] + rows
                + [(line, self.attr["dim"], action) for line in lines(words, "  ")[:6]])

    def todo_view(self, width, want):
        ""
        entries = self.todo_entries()
        opened = {todo["id"]: todo for todo in self.todo_all or [t for _, _, t in entries if t]}.get(self.todo_open)
        rule = [self.todo_rule(width)]
        want -= 1
        if opened:
            name = " ".join(clean(opened.get("name") or "").split())
            rule = [(f"── {name + ' · ' if name else ''}T{opened['id']} ", "rule")]
            rows = self.todo_detail(opened, width - 2)
            report = bool(opened.get("reference"))
            chords = (["Ctrl+D done", "Ctrl+N next"] if opened["result"] is None else []) + (["Ctrl+O report"] if report else [])
            source = question(opened)
            enter = ([f"Enter goes to the question #{source}" if opened.get("asked_id") is not None
                      else f"Enter goes to #{source}"] if source is not None else [])
            wide = " · ".join(["↑ ↓ scroll"] + enter + chords + ["Esc back"])
            short = " · ".join(["↑↓", "Esc"] + [f"Enter #{source}"] * (source is not None) + chords)
            fits = lambda keys: text_width(keys) + 12 <= width - 8
            narrow = not fits(short)
            if narrow and chords:
                rows = rows + [("", "panel"), (" · ".join(chords), "dim")]
            room = max(1, want - 1)
            self.todo_scroll = min(self.todo_scroll, max(0, len(rows) - room))
            shown = rows[self.todo_scroll:self.todo_scroll + room]
            below = len(rows) - self.todo_scroll - len(shown)
            scrolls = len(rows) > room
            more = f"↓ {below} more · " if below else ""
            if narrow:
                hint = more + " · ".join((["↑↓"] if scrolls else []) + ["Esc"] + [f"Enter #{source}"] * (source is not None))
            elif not fits(wide):
                hint = more + " · ".join((["↑↓"] if scrolls else []) + ["Esc"] + [f"Enter #{source}"] * (source is not None)
                                         + chords)
            else:
                hint = more + " · ".join((["↑ ↓ scroll"] if scrolls else []) + enter + chords + ["Esc back"])
            said = self.todo_said or (hint, "dim")
            return rule + [(fit(text, width - 2), style) for text, style in shown] + [(fit(said[0], width - 2), said[1])]
        finding = getattr(self, "todo_filter", None)
        hint = self.todo_said or (("Type to find · Enter opens it · Esc clears" if finding is not None else
                                   "↑ ↓ choose · Enter opens it · Ctrl+F finds · Ctrl+A adds one · Esc back to typing"),
                                  "dim")
        if finding is not None:
            rule = rule + [(fit(f"Find: {finding}▏", width - 2), "key")]
            want -= 1
        lines = [(("› " + text[2:] if todo and todo["id"] == self.todo_focus else text),
                  panel_style.Spanned("menu_on" if todo and todo["id"] == self.todo_focus else style, (),
                                      todo["id"] if todo else None)) for text, style, todo in entries]
        lines = panel_style.lay(lines, width - 4,
                                tail_style=lambda count: "dim" if count.startswith("0/") else "warn")
        room = max(1, want - 1)
        chosen = next((at for at, (_, _, todo) in enumerate(entries) if todo and todo["id"] == self.todo_focus), 0)
        first = max(0, min(chosen - room + 1, len(lines) - room))
        return rule + [(fit(text, width - 2), style) for text, style in lines[first:first + room]] + [hint]

    def todo_rule(self, width):
        ""
        todos = self.todo_list or []
        yours = sum(1 for todo in todos if todo.get("next_actor") == store.USER)
        waiting = sum(1 for todo in todos if todo.get("next_actor") != store.USER
                      and (todo.get("wait_for") or not todo.get("next_actor")))
        counts = [f"{yours} need you"] if yours else []
        counts += [f"{len(todos) - yours - waiting} ready for agents"] if len(todos) - yours - waiting else []
        counts += [f"{waiting} waiting"] if waiting else []
        label = " · ".join(["── to-do"] + counts) + " "
        return (fit(label + "─" * max(0, width - 2 - text_width(label)), width - 2), "rule")

    @staticmethod
    def note_links(text, x):
        ""
        spots = []
        for found in REF.finditer(text):
            if text[found.end():found.end() + 1] == "…":
                continue
            start = x + text_width(text[:found.start()])
            spots.append((start, start + text_width(found.group(0)),
                          "message" if found.group(1) == "#" else "todo", int(found.group(2))))
        return spots

    def rail_todo(self):
        ""
        if not self.todo_list:
            return []
        dim = self.attr["dim"]
        yours = sum(1 for todo in self.todo_list if todo.get("next_actor") == store.USER)
        rows = [("", 0, None), ("to-do", dim, None)]
        waiting = sum(1 for todo in self.todo_list if todo.get("next_actor") != store.USER
                      and (todo.get("wait_for") or not todo.get("next_actor")))
        ours = len(self.todo_list) - yours - waiting
        if yours:
            rows.append((f"needs you {yours}", self.attr.get(store.USER, 0), ("todo",)))
        if ours or waiting:
            rows.append((" · ".join([f"ready {ours}"] * bool(ours) + [f"waiting {waiting}"] * bool(waiting)),
                         dim, ("todo",)))
        return rows

    def rail_gates(self):
        ""
        if not self.gate_snapshot:
            return []
        dim = self.attr["dim"]
        rows = [("gates", dim, ("gates",))]
        laptop = next((row for row in self.gate_snapshot if row[0] == gates.LAPTOP), None)
        for project, stage, detail, queued in self.gate_snapshot:
            if project == gates.LAPTOP:
                continue
            active = stage not in ("Idle", "Status unavailable")
            merging = stage == "Merging"
            branch = detail[0] if active and detail else None
            testing = laptop[2][0] if project == "Editor" and laptop and laptop[1] != "Idle" and laptop[2] else None
            waiting = set(queued) | (set(laptop[3]) if project == "Editor" and laptop else set())
            waiting.discard(branch)
            state = ("merging" if merging else "testing" if active or testing
                     else "unknown" if stage == "Status unavailable" else "idle")
            rows.append((f"{project}: {state}", 0 if state != "idle" else dim, ("gates",)))
            if branch:
                rows.append((rail_name("  ", branch), dim, ("gates",)))
            if testing and testing != branch:
                rows.append((rail_name("  test " if branch else "  ", testing), dim, ("gates",)))
            if waiting:
                rows.append((f"  {len(waiting)} waiting", dim, ("gates",)))
        return rows

    def _show(self):
        ""
        os.write(sys.stdout.fileno(), FRAME_START)
        self.win.noutrefresh()
        curses.doupdate()
        if self.drag_mode:
            os.write(sys.stdout.fileno(), self.drag_mode.encode())
            self.drag_mode = None
        os.write(sys.stdout.fileno(), FRAME_END)


def rail_name(lead, branch):
    ""
    name = branch.split("/", 1)[1] if branch.startswith(("claude/", "codex/")) else branch
    room = RAIL_WIDTH - 1 - text_width(lead)
    if text_width(name) <= room:
        return lead + name
    def take(chars, cells):
        taken, used = [], 0
        for ch in chars:
            if used + cell_width(ch) > cells:
                break
            taken.append(ch)
            used += cell_width(ch)
        return taken, used
    tail, used = take(reversed(name), (room - 1) // 2)
    head, _ = take(name, room - 1 - used)
    return lead + "".join(head) + "…" + "".join(reversed(tail))


class LinkAttr(int):
    ""

    def __new__(cls, attr, target, mark=False):
        value = super().__new__(cls, attr)
        value.target, value.mark = target, mark
        return value


IMAGES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
_hints = {}


def link_hint(target):
    ""
    path = os.path.realpath(os.path.expanduser(target))
    try:
        modified = os.stat(path).st_mtime_ns
    except OSError:
        return "missing"
    cached = _hints.get(path)
    if cached and cached[0] == modified:
        return cached[1]
    hint = ""
    try:
        with open(path, "rb") as file:
            head = file.read(4096)
        lower = path.lower()
        if lower.endswith(".png") and head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
            hint = f"▣ {int.from_bytes(head[16:20], 'big')}×{int.from_bytes(head[20:24], 'big')}"
        elif lower.endswith(IMAGES):
            hint = "▣ image"
        elif lower.endswith(".md"):
            title = next((line[2:].strip() for line in head.decode("utf-8", "replace").splitlines()
                          if line.startswith("# ")), "")
            hint = title[:48] + ("…" if len(title) > 48 else "")
    except (OSError, IsADirectoryError):
        hint = ""
    _hints[path] = (modified, hint)
    return hint


def safe_target(target):
    ""
    if target.startswith(("http://", "https://")):
        return target, None
    path = os.path.realpath(os.path.expanduser(target))
    if not path.startswith(LINK_ROOT + os.sep):
        return None, f"only links inside {LINK_ROOT.replace(os.path.expanduser('~'), '~', 1)} open"
    if not os.path.exists(path):
        return None, f"{os.path.basename(path)} doesn't exist (any more)"
    if path.endswith(".desktop") or (os.path.isfile(path) and os.access(path, os.X_OK)):
        return None, f"{os.path.basename(path)} is a program; open it yourself if you mean to"
    return path, None
