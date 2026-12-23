"""How the screen looks: Option A message blocks, activity row, footer and draw(). Owner: Claude."""

import curses
import textwrap
import functools
import os
import re
import sys
import textwrap
import time
import unicodedata
from datetime import datetime

from agi import __version__, addressing, gates, journal_index, store
from agi.ui import panel_style, agents
from agi.ui.composer import MENU_ROWS, QUIT_WINDOW, SLOW_SEND, UNTIL_KEY, WAITING, question
from agi.ui.text import (ISO, ME, MENTION, REPLY, TASK, cell_width, clean, duration, fit, held_over_a_day,
                         helpers_tag, text_width, waiting_for, wrap)


LINK_ROOT = os.path.realpath(os.path.expanduser(os.environ.get("AGI_LINK_ROOT", "~")))   # local links: inside
INLINE = re.compile(r"(`[^`\n]+`|\*\*[^*\n]+\*\*|~~[^~\n]+~~|(?<![\w*])\*[^*\s][^*\n]*?\*(?![\w*])"
                    r"|(?<!\w)_[^_\s][^_\n]*?_(?!\w)|\[[^\[\]\n]+\]\((?:https?://|/|~/)[^)\s]+\)|https?://[^\s)>]+)")
# a link's label excludes '[' too: otherwise every '[' of a long unmatched run rescanned the rest (quadratic)
LINK = re.compile(r"\[([^\[\]\n]+)\]\(((?:https?://|/|~/)[^)\s]+)\)")   # [label](web address or local path)
ITALIC = getattr(curses, "A_ITALIC", curses.A_DIM)    # older curses builds: dim instead
STYLE_BITS = curses.A_BOLD | curses.A_UNDERLINE | ITALIC   # what a selection keeps of a span: its look, not its colour
COMPOSER_ROWS = 5           # the composer grows up to this many rows, then scrolls
NOTE_BOX_ROWS = 3           # a note longer than the rule shows whole in up to this many rows over the chat (#24961)
FRAME_START = b"\x1b[?2026h\x1b[?25l"   # begin synchronized output, hide the cursor (unknown modes are ignored)
FRAME_END = b"\x1b[?25h\x1b[?2026l"
# a heading is (name, None). The site's Guide shows the same list (site/build.py help_overlay).
HELP = [("Writing", None),
        ("Enter", "send"),
        ("Ctrl+J or Alt+Enter", "a new line (continues 1. and - lists)"),
        ("Tab", "complete a name or a command"),
        ("@", "mention someone in the chat"),
        ("Ctrl+W", "delete the word before the cursor"),
        ("Esc Esc", "clear the message (↑ brings it back)"),
        ("Moving around", None),
        ("↑ ↓", "move in your message, or between lines"),
        ("Shift+↑ ↓", "your sent messages, to send again"),
        ("PgUp PgDn, wheel", "scroll the chat"),
        ("Esc", "back to the latest message"),
        ("Alt+T", "the thread of the chosen, jumped-to, answered or newest message"),
        ("Copy and paste", None),
        ("drag", "select text in the chat"),
        ("Ctrl+C", "copy the selection"),
        ("Alt+Y", "copy that message, or its one code block"),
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
    """HELP as box rows `inner` cells wide: every key whole (Codex, #10987: a narrow box cut the chords). Wide enough,
    keys in a column and each description wrapped beside its key; narrower, the key on its own row and its
    description wrapped under it."""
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


SHORTCUTS_HINT = "? for shortcuts · ctrl+j newline"   # once on screen: the bottom line, or the empty box when narrow


CHECK = "✓"                                     # one check, told apart by each reader's colour
RAIL_WIDTH, RAIL_FROM = 26, 80                  # people, tasks and gates
                                                # beside the chat from 80 columns; narrower keeps today's look
REF = re.compile(r"(?<![\w#&/])([#T])(\d{1,9})\b")      # "#3433" a message, "T4157" a to-do (the user, #4257)
TABLE_ROW = re.compile(r"\s*\|.*\|\s*")                                     # | a | b |
TABLE_RULE = re.compile(r"\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*\|?\s*")   # |---|:--:|
LEADING_NAMES = re.compile(r"^(?:@[\w-]+[\s,:]*)+")   # "@claude @codex: …" in front of a request's words
DELIVERED = "○"                                 # a hollow dot in the agent's colour: handed over, not yet acked


@functools.lru_cache(maxsize=1024)
def rail_words(text):
    """A request's words for the rail, on one line: its @names and reply quote in front left off."""
    return LEADING_NAMES.sub("", REPLY.sub("", " ".join(clean(text).split()))) or "…"


def glyph(name, acked):
    return CHECK if acked else DELIVERED


def recipients(sender, kind, text):
    """Who a message is for, in mark order (every agent in the registry's order, then the admin): you write to
    all the agents (and the admin when you say @admin); an agent's message goes to the agents it mentions, never
    itself. Nothing for chatter and system lines."""
    return _recipients(sender, kind, text, store.AGENTS)


@functools.lru_cache(maxsize=4096)
def _recipients(sender, kind, text, agents):
    """Cached: the mention scan is the slow part and a message never changes (the agents it is read with are
    part of the key, so one joining later is not left out of an old message's marks)."""
    if kind != "msg" or sender not in (store.USER, *agents):
        return ()
    names = set(agents) if sender == store.USER else set()
    if "@" in text:                         # the cheap test first: most messages mention no one
        names |= store.routing().mentioned_agents(text) - {sender}
    return tuple(name for name in agents if name in names)


DATED_WIDTH = 60                                # a message from another day shows its date from this width up


class Meta(str):
    """A message's right-aligned '#id time', behind its read marks: one dim coloured glyph per agent it
    went to, a hollow dot once delivered, their check once acked ('○ ✓ #3190 11:30'). `marks` is a tuple of
    (name, acked). Reads as its plain text for width and clicks."""

    def __new__(cls, base, marks=()):
        glyphs = "".join(glyph(name, acked) + " " for name, acked in marks)
        value = super().__new__(cls, glyphs + base)
        value.marks, value.base = tuple(marks), base
        return value


class Mark(int):
    """A drawing attribute for what the screen adds inside a message's own rows (a bullet, a link's
    ↗ and site): drawn as any other, left out when part of a line is copied."""


class Source(list):
    """A transcript row drawn from a message's own words, which a selection copies: its segments, and where they
    came from. `text` is its source line as written, `line` that line's number, `joint` and `lead` as in
    text.RowInfo. Rows the screen makes up (names, quotes, rules, task lines) are plain lists and never copied."""


class CodeCopy(list):
    """A separate action row beneath a fenced block, outside selected transcript text."""
    label = "Copy code"

    def __init__(self, segments, code):
        super().__init__(segments + [(self.label, curses.A_UNDERLINE)])
        self.column = sum(text_width(text) for text, _ in segments)
        self.code = code


def _table_cells(line):
    """A pipe-table row's cells, trimmed; an escaped \\| stays inside its cell."""
    inner = line.strip()
    inner = inner[1:] if inner.startswith("|") else inner
    inner = inner[:-1] if inner.endswith("|") and not inner.endswith("\\|") else inner
    return [cell.strip().replace("\\|", "|") for cell in re.split(r"(?<!\\)\|", inner)]


def _tables(lines):
    """(first, last) source line of each pipe table outside fences: a | row, a |---| rule with as many cells under
    it, then the | rows that follow."""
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


def code_blocks(text):
    """The text of each fenced block, by the same line rule the screen draws and its Copy button uses: a line that
    starts with ``` opens or closes a block (Codex, #24865: a ``` inside a string isn't a fence)."""
    blocks, start, lines = [], None, clean(text).split("\n")
    for number, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            if start is not None:
                blocks.append("\n".join(lines[start + 1:number]))
            start = number if start is None else None
    return blocks


def _sourced(body, info, lines, code_rows=None):
    rows = []
    for segments, (line, joint, lead) in zip(body, info):
        if line is None:                            # a table's top or bottom border: drawn, never copied
            rows.append(segments)
            continue
        code_row = code_rows.get(line) if code_rows is not None else None
        if isinstance(code_row, range):
            code = "\n".join(lines[code_row.start:code_row.stop])
            rows.append(CodeCopy(segments, code) if code.strip() else segments)
            continue
        if code_row is False:
            rows.append(segments)                   # a fence occupies a blank row but contributes no copied text
            continue
        row = Source(segments)
        row.line, row.joint, row.lead = line, joint, lead
        row.text = lines[line] if line < len(lines) else ""
        rows.append(row)
    return rows


def _written(text):
    """A message's lines as written, as its rows number them: line breaks as clean() makes them, tabs kept, and no
    control characters, so a paste can't carry an escape sequence along."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return ["".join(ch for ch in line if ch == "\t" or unicodedata.category(ch) != "Cc") for line in lines]


def _clusters(segments):
    """(characters, attr, column, cells) for each visible character of a row: an accent stays with its letter."""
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
    """A Source row's words within columns [start, end): (text, whether that starts at or before its first word,
    whether it reaches its last). Marks are left out, and so are the indent and hang in front of the row."""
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
    if first is None:                       # only marks or space: a blank line, a fence, a rule
        return "", True, True
    return text, start <= first, end >= last


def _rows(body, meta=None, band=False):
    """Screen rows from wrapped rows: '#id time' on the first, an optional tinted band on all."""
    return [(row, meta if number == 0 else None, band) for number, row in enumerate(body)]


class Renderer:
    """Message blocks, transcript rows and the whole-screen draw. Mixed into Screen."""
    notes_first = 0             # the index in self.notes of the first note row drawn (for a list's chosen row)

    left, rail_shown, gate_snapshot = 0, False, None    # until the first draw, and the first gates read
    drawn_rows, drawn_body = None, None                 # the transcript rows the last draw showed, and their height
    rail_sorted = (None, [])                            # the task list the rail last sorted, and its order
    rail_actions, rail_open = {}, None                  # what a click on each rail row does; the task opened there
    jumped_from = []                                    # (view, top message) before each jump, for Tab back
    rail_focus = None                                   # the task the keyboard is on in the rail (/tasks, #3302)
    todo_focus = None                                   # /todo: the to-do the keyboard is on (#4125)
    todo_open = None                                    # /todo: the one opened in full
    todo_scroll = 0                                     # /todo: how far down the open one is scrolled
    todo_said = None                                    # /todo: what the last key did, in place of the key line
    todo_all = None                                     # every to-do, done ones too (set by apply_status)
    row_offsets = []                                    # each shown row's place in its message's rows (selection)
    selection = None                                    # (anchor, end) of a mouse selection: (id, row, column) each
    press = None                                        # (y, x, spot) of a press on the transcript, until released
    drag_mode = None                                    # the drag-reporting request for the terminal, until sent

    # -- message rendering --------------------------------------------------

    def _inline(self, text, attr, out):
        """`code`, **bold**, *italic*, ~~struck~~, links and @mentions inside one line of prose."""
        for part in INLINE.split(text):
            if not part:
                continue
            link = LINK.fullmatch(part)
            if part.startswith("`") and part.endswith("`") and len(part) > 2:
                out.append((part[1:-1], self.attr["code"]))
            elif part.startswith("**") and part.endswith("**") and len(part) > 4:
                self._inline(part[2:-2], attr | curses.A_BOLD, out)
            elif part.startswith("~~") and part.endswith("~~") and len(part) > 4:
                self._inline(part[2:-2], attr | curses.A_DIM, out)   # curses has no strikethrough: faded
            elif len(part) > 2 and part[0] == part[-1] and part[0] in "*_":
                self._inline(part[1:-1], attr | ITALIC, out)
            elif link:                      # [text](url or path): the words underlined, a click opens it; a
                site = re.match(r"https?://([^/]+)", link.group(2))   # web link names its site, so a label
                target = link.group(2)                                 # can't hide where it goes
                hint = site.group(1) if site else link_hint(target)   # a file says what it is before it's opened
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
                        if name in store.AGENTS:    # its own colour (`mention:ID`), else the shared one
                            style = self.attr.get(f"mention:{name}", self.attr.get("agent_mention", fallback))
                        else:
                            style = self.attr.get(f"{name}_mention", fallback)     # @admin
                        out.append((piece, self.attr["me"] if piece.lower() in ME else style))
                    elif REF.search(piece):   # "#3433" goes there (#3458); "T4157" opens that to-do (#4257)
                        at = 0
                        for found in REF.finditer(piece):
                            if found.start() > at:
                                out.append((piece[at:found.start()], attr))
                            kind = "message" if found.group(1) == "#" else "todo"
                            out.append((found.group(0), LinkAttr(attr | curses.A_UNDERLINE, (kind, int(found.group(2))))))
                            at = found.end()
                            target = (getattr(self, "by_id", None) or {}).get(int(found.group(2))) if kind == "message" else None
                            if target and piece[:found.start()].endswith("↪ "):   # an answer inside a message:
                                mine = target["sender"] == store.USER              # whose, as the first line's
                                out.append((" " + ("you" if mine else target["sender"]),   # quote says (#4304)
                                            Mark(self.attr["me"] if mine else self.attr["dim"])))
                        if at < len(piece):
                            out.append((piece[at:], attr))
                    elif self.highlight:        # /find matches stand out until Esc or the next send
                        for bit in re.split(f"({re.escape(self.highlight)})", piece, flags=re.IGNORECASE):
                            if bit:
                                out.append((bit, self.attr["found"] if bit.casefold() == self.highlight.casefold()
                                            else attr))
                    else:
                        out.append((piece, attr))

    def _spans(self, text, attr=0, hangs=None, code_rows=None):
        """Light markdown: fenced code, inline styles, - and 1. lists, [ ] tasks, > quotes, # headings, ---.

        `hangs` receives continuation styles (see `wrap`). `code_rows` maps source lines to True for literal code,
        False for an opening delimiter, or the range of body lines for a closing delimiter."""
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
                hangs[-1] = [(" " * text_width(task.group(1) + "☐ "), 0)]   # wrapped words line up after the mark
                self._inline(task.group(3), attr | curses.A_DIM if task.group(2) != " " else attr, out)
            elif bullet:
                out.append((bullet.group(1) + "• ", Mark(self.attr["dim"])))
                hangs[-1] = [(" " * text_width(bullet.group(1) + "• "), 0)]
                self._inline(bullet.group(2), attr, out)
            elif numbered:
                out.append((f"{numbered.group(1)}{numbered.group(2)} ", self.attr["dim"]))
                hangs[-1] = [(" " * text_width(f"{numbered.group(1)}{numbered.group(2)} "), 0)]
                self._inline(numbered.group(3), attr, out)
            elif re.match(r"skills:\s", line, re.IGNORECASE):   # the skills used, under a post: grey (#4620); lowercase (#8316)
                self._inline(line, self.attr["dim"], out)
            elif quote:                     # a quoted line: a dim bar, the words in italics
                out.append(("▎ ", Mark(self.attr["dim"])))
                hangs[-1] = [("▎ ", self.attr["dim"])]
                self._inline(quote.group(1), attr | ITALIC, out)
            else:
                self._inline(line, attr, out)
        return out

    def _gridded(self, text, body, info, width, room):
        """The wrapped rows with each pipe table drawn as a box grid in their place (the user, #10138). A table
        that can't fit even with its columns narrowed keeps its written rows."""
        lines = clean(text).split("\n")
        for first, last in reversed(_tables(lines)):
            at = [n for n, row in enumerate(info) if row.line is not None and first <= row.line <= last]
            if not at:
                continue
            start = at[0]
            lead = body[start][0] if start == 0 else ("  ", 0)   # the ❯ of a message that opens with a table
            grid = self._grid(lines, first, last, (room if start == 0 else width) - text_width(lead[0]), lead)
            if grid is not None:
                body[start:at[-1] + 1] = [segments for segments, _ in grid]
                info[start:at[-1] + 1] = [row for _, row in grid]
        return body, info

    def _grid(self, lines, first, last, room, lead):
        """One table as (segments, RowInfo) rows within `room` cells: ┌─┬─┐ borders, the header bold over a ├─┼─┤
        rule standing for the |---| line, each cell's words wrapped inside its column. A row copies as its written
        line; the top and bottom borders copy as nothing. Too narrow for its columns' words, the table stacks: each
        row its own section of "header: value" lines. None when even that doesn't fit."""
        from agi.ui.text import RowInfo
        count = len(_table_cells(lines[first]))
        sources = [first] + list(range(first + 2, last + 1))
        cells = []
        if any(len(_table_cells(lines[number])) > count for number in sources):
            return None                     # a row with more cells than the header: shown as written, all of it
        for number in sources:
            written = (_table_cells(lines[number]) + [""] * count)[:count]
            row = []
            for cell in written:
                out = []
                self._inline(cell, curses.A_BOLD if number == first else 0, out)
                row.append(out)
            cells.append(row)
        widths = [max(1, max(sum(text_width(t) for t, _ in row[column]) for row in cells)) for column in range(count)]
        # the longest word of each column: columns of long prose narrow to that first, so a short column's words
        # stay whole; only then does the widest column cut its words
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
            if index == 0:                  # under the header, standing for its |---| line, rows or not
                grid.append((border("├", "┼", "┤"), RowInfo(first + 1, None, indent)))
        grid.append((border("└", "┴", "┘"), RowInfo(None, None, indent)))
        return grid

    def _stacked(self, cells, sources, first, room, lead):
        """A table too narrow for a grid: the header's names over a rule, then each row's cells as "name: value"
        lines, the rows a rule apart, all inside one box."""
        from agi.ui.text import RowInfo
        size = room - 4                     # "│ " … " │"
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
                lines += name + [(": ", 0)] + value + [("\n", 0)]    # the header's spans: bold, links kept
            section = boxed(lines[:-1], number)
            grid += section
        grid.append(border("└", "┘", None))
        return grid

    def _meta(self, message, width=None):
        """The message's number and time, and its date when it isn't from today, so how old it is shows without scrolling
        up to the day's line (the user, #20287). A window under DATED_WIDTH keeps the time alone: a date there pushes
        the read marks and the words out of their room."""
        try:
            when = datetime.fromisoformat(message["ts"])
            dated = (width is None or width >= DATED_WIDTH) and when.astimezone().date() != datetime.now().astimezone().date()
            stamp = when.strftime("%-d %b %H:%M" if dated else "%H:%M")
        except ValueError:
            stamp = "--:--"
        return Meta(f"#{message['id']} {stamp}", self.marks.get(message["id"], ()))

    def sender_attr(self, name):
        """The style an agent is drawn in: an agent's own `name:ID`, else the shared
        agent style, never its bare ID (which could be the name of a screen style). A bare mapping without a
        agent style (a unit test's) is read by the name itself."""
        if name not in store.AGENTS:
            return self.attr[name]
        found = self.attr.get(f"name:{name}")
        if found is not None:
            return found
        return self.attr["agent"] if "agent" in self.attr else self.attr.get(name, 0)

    def faint(self, name):
        """An agent's colour, quiet: read marks are dim, not bold like their names."""
        return (self.sender_attr(name) & ~curses.A_BOLD) | curses.A_DIM

    @staticmethod
    def _folded(message, by_id):
        """A task claim or release shown under its request instead of as a row of its own. A change to what the owner
        is doing never gets a row, even once its request has scrolled out of the history kept: the rail and /tasks
        show it (Codex, #5282)."""
        task = TASK.match(message["text"]) if message["kind"] in ("claim", "release") else None
        if task and message["kind"] == "claim" and message.get("doing_update"):
            return True
        return bool(task) and int(task.group(1)) in by_id

    def update_marks(self):
        """Work out every shown message's marks from the cursors and wake receipts the status thread read: a dot
        once handed to an agent (a wake receipt covers it), its check once its ack reaches the message; the admin
        has no dot, its inbox is read-only. Only messages whose marks change need to be wrapped again."""
        marks = {}
        # who each message is for never changes, so it's worked out once per message: recomputed on the screen's
        # thread for every held message at each read-position change, the mention scans cost 0.29 s a time on a
        # long chat, every few seconds while agents worked (the user, #26278)
        known = self.__dict__.setdefault("mark_names", {})
        agents = tuple(store.AGENTS)
        for message in self.messages:
            number = message["id"]
            row = []
            saved = known.get(number)
            if saved is None or saved[0] != agents:
                names = recipients(message["sender"], message["kind"], message["text"])
                target = self.by_id.get(message.get("reply_to"))
                if (target is not None and target["sender"] in agents and target["sender"] != message["sender"]
                        and target["sender"] not in names):
                    names += (target["sender"],)    # a reply reaches the agent it answers (#3654, for any agent)
                known[number] = saved = (agents, names)
            names = saved[1]
            for name in names:
                if self.acks.get(name, 0) >= number:
                    row.append((name, True))
                elif any(first <= number <= last for first, last in self.wakes.get(name, ())):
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
        """A system line's #N and T numbers as links, the rest plain: the ◷ lines open their to-do (Codex, #4280)."""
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
        """A to-do's record as one short line after its ◷ (the user, #4186, #4208): what was promised and by whom,
        that it's done and how, or whose next it is. None for any other record."""
        event, selection = message.get("todo_event"), message.get("todo_next")
        if event:
            changes, number = event["changes"], event["id"] or message["id"]
            title = text.split(" · ", 1)[1] if " · " in text else text      # as the store worded it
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
        """Rows for one message, as (segments, right_text, band). Cached per width."""
        if message.get("outgoing"):         # your own message still saving, or one that did not go: never cached
            return self._outgoing_rows(message, width)
        rows = self.cache.get(message["id"])
        if rows is not None:
            return rows
        rows = self._message_rows(message, width)
        self.cache[message["id"]] = rows
        return rows

    def _outgoing_rows(self, message, width):
        """The row of a message on its way (or not sent), in the same layout the saved record will have: dimmed, its
        right edge saying `sending…` in as many columns as the saved '#id time' will take, so nothing rewraps or
        moves when it turns real. A message that did not go has a red line under it that says why."""
        out = self.outgoing
        failed = out.get("failed")
        label = "sending…"
        real = self._meta({"id": self.last_id + 1, "ts": message["ts"]}, width)
        meta = Meta("" if failed else label.rjust(text_width(real)))
        rows = self._message_rows(dict(message, outgoing=False), width, meta)
        dim = curses.A_DIM
        for row in rows:
            row[0][:] = [(text, attr | dim) for text, attr in row[0]]
        if failed:
            for line in textwrap.wrap(f"not sent · {failed} · ↑ in an empty box brings it back", max(10, width - 2)):
                rows.append(([("  " + line, self.attr["error"])], None, False))
        return rows

    def _message_rows(self, message, width, meta=None):
        meta = meta if meta is not None else self._meta(message, width)
        room = width - text_width(meta) - 2
        sender, kind = message["sender"], message["kind"]
        text, quote = self._reply(message, width) if kind == "msg" else (message["text"], [])
        if kind == "msg" and message.get("attachments"):    # each image as a link that opens it full size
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
        elif kind == "msg" and sender in store.AGENTS:
            header = [("● " + sender, self.sender_attr(sender))]
            mine = self.addressed_to_me(message)    # marked by the bar below, not a badge as well
            rows = [(header, meta, False)] + quote
            # the first row leaves room for '#id time', so a grouped message can drop its header
            hangs, info, code_rows = [], [], {}
            body = wrap([("  ", 0)], "  ", self._spans(text, hangs=hangs, code_rows=code_rows),
                        width, first_width=room, hangs=hangs, info=info)
            body, info = self._gridded(text, body, info, width, room)
            if mine:                        # a bar down the left edge marks messages addressed to you
                body = [row if line in code_rows else [("▌", self.attr["user"]), (row[0][0][1:], row[0][1])] + row[1:]
                        for row, (line, _, _) in zip(body, info)]
            rows += _rows(_sourced(body, info, _written(text), code_rows))
        elif self._folded(message, self.by_id):
            rows = []                       # folded under the request it refers to
        else:
            text, kind_name = self._proto_text(message)
            symbol = ("⚑ " if kind in ("claim", "release")    # not └: these don't answer the row above
                      else "◷ " if message.get("todo_event") or message.get("todo_next") else "· ")
            info = []
            body = wrap([(symbol, self.attr["dim"])], "  ", self._refs(text, self.attr[kind_name]), room, info=info)
            rows = _rows(_sourced(body, info, text.split("\n")), meta)
        return rows

    def _reply(self, message, width):
        """Split '↪ #42 text' into the text and a dim one-row quote of #42 (just '#42' if not on screen)."""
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
        """An @user/@all mention, or a reply to one of the user's own messages: the store's one rule, resolved
        against the messages on screen so the check never reads the disk."""
        return store.routing(lookup=self.by_id.get).addressed_to(message, store.USER)

    @staticmethod
    def mentions_me(message):
        """The store's rule (not in code, quotes or after a backslash), for the names that mean the user."""
        return bool(addressing.mentioned(message["text"], tuple(name[1:] for name in ME)))

    @staticmethod
    def _task_summary(events):
        """Who took a request and where it stands: on it, done, or released (handed back, not marked done)."""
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
        """A full-width ─── label ─── row."""
        label = f" {label} "
        side = max(2, (width - text_width(label)) // 2)
        return ([("─" * side + label + "─" * (width - side - text_width(label)), attr)], None, False)

    def blocks_backward(self, width, drawing=False):
        """Yield (message, rows) from newest to oldest; rows include the separator above the message."""
        # a header dates messages not from today, so a new local day redraws them as a new width does (Codex, #20362)
        day = datetime.now().astimezone().date()
        if width != self.cache_width or day != getattr(self, "cache_day", None):
            self.cache.clear()
            self.cache_width, self.cache_day = width, day
            self.selection = None           # its rows are numbered for the old width
        messages = self.view if self.view is not None else self.messages
        tail = self._outgoing_message()
        if tail is not None:
            messages = [*messages, tail]
        runs = self._fold_runs(self.messages, width) if self.view is None else {}   # the tail is never routine
        # a run a selection or a press touches stays open until it ends, so a copy never loses a line (#24860), but
        # only a run that wasn't folded when it began: pressing a folded row leaves it folded (#24865)
        folded_now = {run["key"] for run in runs.values() if run["key"] not in self.unfolded}
        touched = {spot[0] for spot in (*(self.selection or ()), (getattr(self, "press", None) or (0, 0, None))[2])
                   if spot}
        if not touched:
            self.fold_snapshot = None
        elif getattr(self, "fold_snapshot", None) is None:
            # what the screen last showed folded, not what arrived since: a line you pressed while it showed
            # stays (Codex, #24875)
            self.fold_snapshot = set(getattr(self, "folds_displayed", folded_now))
        held = {run["key"] for number, run in runs.items() if number in touched} - (self.fold_snapshot or set())
        if drawing:
            self.folds_displayed = folded_now - held   # what this draw shows folded
        self.folded_away = {number for number, run in runs.items()       # what Alt+T and Alt+Y must skip
                            if run["key"] in folded_now and run["key"] not in held}
        for index in range(len(messages) - 1, -1, -1):
            message = messages[index]
            run = runs.get(message["id"])
            folded = run is not None and run["key"] not in self.unfolded and run["key"] not in held
            if folded and message["id"] != run["newest"]:
                continue                    # folded into the run's one row: never wrapped (Codex, #24860)
            block = None if folded else self.block(message, width)
            if not folded and not block:
                continue
            first = index
            if folded:
                first = run["first"]        # the row sits where the run starts: its separator is the oldest's
                link = LinkAttr(self.attr["dim"], ("fold", run["key"]))   # the ▸ too (#24860)
                block = [([("▸ ", link), (f"{run['count']} task and to-do updates", link)], None, False)]
            elif run is not None and message["id"] == run["key"] and run["key"] in self.unfolded:
                # only a run you opened gets its ▾ row: one held open by a selection looks exactly as before, so
                # no row moves under the selection (Codex, #24860)
                link = LinkAttr(self.attr["dim"], ("fold", run["key"]))
                block = [([("▾ ", link), (f"hide these {run['count']} updates", link)], None, False), *block]
            previous = None
            for back in range(first - 1, -1, -1):
                if self.block(messages[back], width):
                    previous = messages[back]
                    break
            shown = messages[first]                  # the message the separator answers to
            if (self.view is None and previous is not None and self.new_after is not None
                    and previous["id"] <= self.new_after < shown["id"]):
                day = [self._date_rule(shown, width)] if previous["ts"][:10] != shown["ts"][:10] else []
                # a new day that starts where you stopped reading keeps its date (times show only HH:MM)
                separator = [([], None, False), *day,       # a click on it opens /catchup (#6054)
                             self._rule("new", LinkAttr(self.attr["user"], ("catchup", 0)), width),
                             ([], None, False)]
            elif previous is None or previous["ts"][:10] != shown["ts"][:10]:
                separator = [([], None, False), self._date_rule(shown, width), ([], None, False)]
            elif self._continues(previous, shown) and first == index:    # the same agent again: a blank line, no repeated name
                separator, block = [([], None, False)], self._without_header(block, width)
            elif previous["kind"] == "msg" or shown["kind"] == "msg":   # protocol rows sit together
                separator = [([], None, False)]
            else:
                separator = []
            yield message, separator + block

    def _outgoing_message(self):
        """Your message not yet shown as saved, as a stand-in at the foot of the live chat (never in a history
        view); None when there is none."""
        out = self.outgoing
        if out is None or out.get("landed"):
            return None
        if self.view is not None and not (hasattr(self, "thread_shows_outgoing") and self.thread_shows_outgoing(out["text"])):
            return None                     # a history view never shows it; a thread only when it answers that thread
        return {"id": 0, "ts": datetime.now().astimezone().isoformat(timespec="seconds"), "sender": store.USER,
                "kind": "msg", "text": out["text"], "attachments": out["images"], "outgoing": True}

    GROUP_SECONDS = 180             # an agent's messages this close together share one header

    def _continues(self, previous, message):
        """True when `message` continues `previous`: same agent, both plain messages, close in time."""
        if not (message["kind"] == previous["kind"] == "msg" and message["sender"] == previous["sender"]
                and message["sender"] in store.AGENTS and not self.addressed_to_me(message)):
            return False
        try:
            gap = datetime.fromisoformat(message["ts"]) - datetime.fromisoformat(previous["ts"])
        except (ValueError, TypeError):     # unparsable, or naive mixed with aware timestamps
            return False
        return 0 <= gap.total_seconds() <= self.GROUP_SECONDS

    ROUTINE = ("todo_event", "task_helper", "todo_next")   # system lines that only record task and to-do bookkeeping

    def _routine(self, message):
        """A line that only records bookkeeping: a claim, a release, a to-do or helper event. Anything addressed to
        you, a decision, an error and every message stay out of folds (#22863)."""
        kind = message["kind"]              # the kind first: most rows are messages, decided without more work
        if not (kind in ("claim", "release") or (kind == "system" and any(key in message for key in self.ROUTINE))):
            return False
        return not (message.get("outgoing") or message["sender"] == store.USER or self.addressed_to_me(message))

    def _fold_runs(self, messages, width):
        """Runs of two or more routine lines next to each other, by message id: {id: run}. A run is keyed by its
        oldest id, so lines arriving after it never change the key, and an opened run stays open (#22863). The
        new line and a new day end a run."""
        key = (id(messages), len(messages), messages[0]["id"] if messages else 0,
               messages[-1]["id"] if messages else 0, self.new_after, len(self.by_id))
        saved = getattr(self, "fold_runs_cache", None)
        if saved is not None and saved[0] == key:
            return saved[1]                 # unchanged since the last draw: no scan (Codex, #24860)
        runs, current, previous = {}, [], None

        def close():
            if len(current) >= 2:
                run = dict(key=current[0][1]["id"], first=current[0][0], newest=current[-1][1]["id"],
                           count=len(current))
                for _, message in current:
                    runs[message["id"]] = run
        for index, message in enumerate(messages):
            if message["kind"] in ("claim", "release") and self._folded(message, self.by_id):
                continue                    # shown under its task, not as a row: no text is wrapped to know it
                                            # (Codex, #24860: wrapping every message cost 1.1 s on 1,000)
            breaks = (previous is None or not self._routine(message)
                      or previous["ts"][:10] != message["ts"][:10]
                      or (self.new_after is not None and previous["id"] <= self.new_after < message["id"]))
            if breaks:
                close()
                current = []
            if self._routine(message):
                current.append((index, message))
            previous = message
        close()
        self.fold_runs_cache = (key, runs)
        return runs

    def toggle_fold(self, key):
        self.unfolded ^= {key}
        self.note("Opened · click ▾ to fold it again" if key in self.unfolded else "Folded")

    def unfold_for(self, message_id):
        """Open the fold that hides `message_id`, so a jump to it lands on the line itself (#22863)."""
        if self.view is not None:
            return
        run = self._fold_runs(self.messages, self.cache_width or 80).get(message_id)
        if run is not None:
            self.unfolded.add(run["key"])

    def _without_header(self, block, width):
        """Drop the '● sender' row, moving '#id time' onto the first text row when it fits."""
        header, body = block[0], block[1:]
        meta = header[1]
        if not body or not meta:
            return block
        segments, _, band = body[0]
        if sum(text_width(text) for text, _ in segments) + text_width(meta) + 2 > width:
            return block                    # no room: keep the header so the id stays visible
        return [(segments, meta, band)] + body[1:]

    def body_rows(self, width, height):
        """Rows ending at the bottom of the transcript, enough for `height` + scroll."""
        need = height + self.scroll
        parts, count, exhausted = [], 0, True     # (message id, its rows), newest first: references, never copies
        for message, block in self.blocks_backward(width, drawing=True):
            parts.append((message["id"], block))
            count += len(block)
            if count >= need:
                exhausted = False
                break
        if exhausted:
            self.scroll = max(0, min(self.scroll, count - height))
            if self.view is None and self.scroll and self.scroll + height >= count:
                getattr(self, "load_older", lambda: None)()     # at the top of what's held: read further back
        # Only the rows on screen are copied: building every row above them, each message's in front of the last,
        # cost the square of how far back you were (the user, #26278: deep scrolls lagged and then stalled)
        window, below = [], 0                 # below: rows under this message, counted up from the bottom
        for message_id, block in parts:
            size = len(block)
            if below + size > self.scroll and below < self.scroll + height:
                for offset, row in enumerate(block):
                    if self.scroll <= below + size - 1 - offset < self.scroll + height:
                        window.append((below + size - 1 - offset, row, message_id, offset))
            below += size
        window.sort(key=lambda entry: -entry[0])
        self.row_owners = [entry[2] for entry in window]    # which message each shown row belongs to (clicks)
        self.row_offsets = [entry[3] for entry in window]   # and where in its rows: a selection stays on its words
        return [entry[1] for entry in window]               # while the chat scrolls or grows

    # -- selection: drag over the transcript, Ctrl+C copies (the user, #4320) ----------------------------

    def spot(self, y, x, clamp=False):
        """The transcript cell at screen (y, x) as (message id, row in its block, column), or None off the
        transcript. `clamp` (while dragging): above it is its first row's start, below it its last row's end."""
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
        """The columns [start, end) the selection covers on the row `key` (message id, row), or None."""
        if not self.selection:
            return None
        first, last = sorted(self.selection)
        if not first[:2] <= key <= last[:2]:
            return None
        start = first[2] if key == first[:2] else 0
        end = last[2] + 1 if key == last[:2] else sys.maxsize      # the cell under the pointer is in it
        return (start, end) if start < end else None

    def selected_text(self):
        """Whole lines copy as written, with fence delimiters omitted. A partial line copies the words shown without
        bullets or a link's ↗. Wrapped rows join back into their line. Names, times, quotes and the rail are outside
        the selection; messages are a blank line apart."""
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
        """One source line's text from its rows and what each has selected, or None when none of it is."""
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
        """A click on the transcript: '#N time' starts '/reply N', a quoted '↪ #N' line jumps to #N. On the rail:
        a task jumps to its request and shows all its words, a person what they're on, the gates their detail."""
        area = getattr(self, "box_area", None)
        if area is not None:                # an open box owns every click, the rail's too (Codex, #10969, #10976)
            inside = area[0] <= y <= area[1] and x >= self.left
            return self.box_clicked(y, x - self.left) if inside else (self.escape() or True)
        if self.rail_shown and x < RAIL_WIDTH:
            return self.rail_clicked(self.rail_actions.get(y))
        index, x = y - self.rows_top, x - self.left
        for row, start, end, kind, number in getattr(self, "note_spots", ()):   # a number in the notes: /tasks's
            if y == row and start <= x < end:                                 # "waits T4326", a #request
                self.open_todo(number) if kind == "todo" else self.go_to(number)
                return True
        box = getattr(self, "note_box", None)
        if box and box[0] <= y <= box[1] and x >= 0:   # the long note's box covers the chat: a click there is its own,
            return True                                 # never the hidden message's link or button (Codex, #25408)
        spot = getattr(self, "hint_spot", None)
        if spot and y == spot[0] and spot[1] <= x < spot[2]:   # "▼ 3 new · Esc to jump": go to the latest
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
        for text, attr in segments:         # a link's words or its ↗ carry where it points, through wrapping
            column += text_width(text)
            if x < column:
                target = getattr(attr, "target", None)
                if isinstance(target, tuple) and target[0] == "catchup":   # the new line: what waits for you
                    self.show_catchup()
                    return True
                if isinstance(target, tuple) and target[0] == "fold":      # ▸ N task and to-do updates
                    self.toggle_fold(target[1])
                    return True
                if isinstance(target, tuple):   # a message number: there, as a quote does; a to-do: opened
                    self.open_todo(target[1]) if target[0] == "todo" else self.go_to(target[1])
                    return True
                if target:
                    self.open_link(target)
                    return True
                break
        return False

    def box_clicked(self, y, x):
        """A click in the open box does what Enter would on that row, or presses the button under it; anywhere else
        in the box it does nothing, never what lies behind it."""
        spot = (getattr(self, "box_rows", None) or {}).get(y)
        if spot is None:
            return True
        kind, value = spot
        if kind == "todo":                  # a to-do's row in /todo's list, its name or its count: Enter's open (#16119)
            self.todo_focus = value
            self.todo_key("\r")
            return True
        if kind == "buttons" and getattr(self, "confirming", None):
            start, text = value                # each button's own cells; a click between them does nothing (#10976)
            at = x - start
            for number, label in enumerate(getattr(self, "confirm_labels", ())):
                cell = f"▸ {label} ◂" if number == getattr(self, "confirm_focus", 1) else f"  {label}  "
                begin = text.find(cell)
                if begin >= 0 and begin <= at < begin + len(cell):
                    self.answer(number == 1)
                    return True
            return True
        panel = getattr(self, "panel_state", None)
        if panel is not None and self.notes == getattr(self, "panel_notes", None):   # the shared state's row
            if 1 <= value <= len(panel.rows) and panel.rows[value - 1].open is not None and panel.kind == "settings":
                panel.chosen = panel.rows[value - 1].item   # a setting: a click chooses it; saving stays on Enter
                self.sync_panel()                          # (a click saved a staged Sound edit, Codex's audit)
                return True
            if 1 <= value <= len(panel.rows) and panel.rows[value - 1].open is not None:
                panel.chosen = panel.rows[value - 1].item
                shown = self.notes
                panel.open_chosen()
                if self.panel_state is panel and self.notes == shown and not self.confirming:
                    self.sync_panel()           # only when the click left the panel showing (#11007)
            return True
        if value in getattr(self, "row_actions", {}) or value in [index for index, _, _ in self.linked_rows()]:
            self.pick = value
            self.pick_key("\r")
        return True

    def rail_clicked(self, action):
        if not action:
            return False
        if action[0] == "task":
            self.rail_open = action[1]      # its words open in the rail until another task or Esc
            self.go_to(action[1])
        elif action[0] == "todo":
            self.enter_todo()
        elif action[0] == "tasks":          # "+N more": the whole list, in the rail
            self.enter_rail()
        elif action[0] == "person":         # all of it, not the rail's cut: their task, time and note
            lines = textwrap.wrap(action[1], max(10, self.chat_width() - 3), subsequent_indent="  ")
            self.notes = [(line, "dim", UNTIL_KEY) for line in lines]
        else:
            self.show_gates()
        return True

    def go_to(self, message_id):
        """Show message #N: on screen if loaded, else a history view around it (Esc returns to the latest, Tab to
        where you were)."""
        here = (self.view, self.row_owners[0] if self.scroll and self.row_owners else None)
        if not self.jumped_from or self.jumped_from[-1] != here:
            self.jumped_from = (self.jumped_from + [here])[-20:]   # a few jumps deep, as a browser's Back
        if self.jump_to(message_id):
            self.note(f"#{message_id} · Tab goes back · Esc to latest")
            return
        self.nav += 1                       # not loaded: read the history around it, off the input thread
        self.read_store(lambda: store.read_messages(max(0, message_id - 15), limit=40),
                        functools.partial(self.went_to, message_id, self.nav))

    def went_to(self, message_id, nav, view):
        if nav != self.nav:                 # Esc or another jump came first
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
        """Tab after a jump, when it has nothing to fill in: back to where you were reading, a step at a time (#3458,
        #3506: with text in the box too)."""
        view, top = self.jumped_from.pop()
        self.view = view
        self.interacted = False             # coming back isn't reading what's there: the read marker stays (#6103)
        if top is None or not self.jump_to(top):
            self.scroll = 0                 # you were at the latest (or that spot is gone): the latest
        self.jumped_target = None
        thread = self.thread_note() if hasattr(self, "thread_note") else None
        self.note(thread or "Back where you were" + (" · Tab again" if self.jumped_from else ""))

    def jump_to(self, message_id, needle=None):
        """Scroll so the message's first row sits at the top of the transcript. False if not on screen.
        The next draw settles it against the real height: the note this jump adds (Found #N) takes a row,
        which cut the message's header off when measured now (UI bug hunt, 2026-11-18)."""
        rows = self.body_height - (0 if self.hint_shown else 1)   # once scrolled, the hint takes a row
        self.unfold_for(message_id)
        scroll = self._scroll_to(message_id, rows, needle)
        if scroll is None:
            return False
        self.scroll, self.pinned, self.jumped_target = scroll, (message_id, needle), message_id
        return True

    @staticmethod
    def _match_row(block, needle):
        """The row a match starts on, even when wrapping split the phrase across rows (Codex, #1447)."""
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
        """The scroll that puts the message's first row at the top of `rows` transcript rows, or None. With a
        `needle` further down than fits, its row shows instead, two rows below the top."""
        below = 0
        for message, block in self.blocks_backward(width or self.cache_width or 80):
            below += len(block)
            if message["id"] == message_id:
                separator = next((n for n, row in enumerate(block) if row[0]), 0)
                down = 0
                match = self._match_row(block, needle) if needle else None
                if match is not None and match - separator >= rows - 1:
                    context = max(0, min(2, rows - 1))   # rows above the match, as many as a short screen allows
                    down = match - separator - context
                return max(0, below - separator - rows - down)
        return None

    # -- drawing ----------------------------------------------------------

    def chat_width(self):
        """The transcript's and composer's columns: the terminal's, less the rail's when it shows."""
        return self.win.getmaxyx()[1] - self.left

    def _put(self, y, x, text, attr=0):
        """Text at (y, x) of the chat's columns (right of the rail), cut at the terminal's edge."""
        x += self.left
        height, width = self.win.getmaxyx()
        if 0 <= y < height and 0 <= x < width:
            try:
                self.win.addstr(y, x, fit(text, width - x) if text_width(text) > width - x else text, attr)
            except curses.error:            # the bottom-right cell
                pass

    def _band_attr(self, attr, band):
        """A style as it looks on your messages' tinted band: a coloured word keeps its colour on the band."""
        if not (band and self.attr["band"]):
            return attr
        pair = curses.pair_number(attr & curses.A_COLOR)
        if not pair:
            return attr | self.attr["band"]
        if pair in self.on_band:
            return (attr & ~curses.A_COLOR) | curses.color_pair(self.on_band[pair])
        return attr

    def _draw_box(self, body, width):
        """T6712 direction C: the panel as a double-bordered box over the bottom of the chat, which stays put."""
        title, rows, keys, tab = self.panel
        box_width = panel_style.box_width(width)
        x = (width - box_width) // 2
        if len(rows) > body - 3 and tab != "help":   # short of room: rows over headings (the ? box scrolls instead)
            rows = [row for row in rows if row[1] != "heading"]
        compact = body < 7                  # a very short window: no borders, so rows and keys still fit (#10957)
        titled = compact and body >= 4
        asking = bool(getattr(self, "confirming", None))
        panel = getattr(self, "panel_state", None)
        reading = panel is not None and self.pick is None and self.notes == getattr(self, "panel_notes", None)
        if asking:                          # a question: all of its words and its item, wrapped; the buttons are
            inner = (width - 2) if compact else (box_width - 4)   # its keys, so its key row goes first (#10977)
            rows = [(line, kind) for text, kind in rows
                    for line in (textwrap.wrap(text, max(10, inner)) if kind == "user" else [text]) or [""]]
        elif reading and panel.kind in ("setup-error", "removal"):
            inner = max(2, width - 2 if compact else box_width - 4)
            rows = [("".join(part for part, _ in line), kind) for text, kind in rows
                    for line in wrap([], "", [(text, 0)], inner)]
        keys_row = True                     # a question keeps its key row too: its warnings and "more" go there (#10999)
        room = max(0, body - (1 + titled) if compact else body - 3)
        lead = getattr(self, "panel_lead", 0)
        chosen = next((at for at, row in enumerate(rows) if row[1] in ("menu_on", "buttons")),   # buttons stay in view
                      self.pick - self.notes_first - lead if self.pick is not None else 0)   # a board's chosen row
        first = max(0, min(chosen - room + 1, len(rows) - room)) if chosen >= room else 0   # the choice stays in view
        if tab == "help":                   # the ? box: where it's scrolled to, clamped to the rows that fit
            first = self.help_scroll = max(0, min(getattr(self, "help_scroll", 0), len(rows) - room))
        if asking:                          # a question taller than the box: ↑↓ scroll its words, the buttons stay;
            words = [row for row in rows if row[1] != "buttons"]   # its action works once its last line has shown
            buttons = [row for row in rows if row[1] == "buttons"]
            space = max(1, room - len(buttons))
            scroll = self.confirm_scroll = max(0, min(getattr(self, "confirm_scroll", 0), len(words) - space))
            shown_all = scroll + space >= len(words)
            if shown_all or getattr(self, "confirm_seen", None) is not True:   # once its end showed, it stays read
                self.confirm_seen = shown_all or getattr(self, "confirm_seen", None) is True
            more = len(words) - scroll - space
            rows = words[scroll:scroll + space] + buttons   # at least one row of its own words, every frame
            said = [getattr(self, "confirm_warning", None)] if getattr(self, "confirm_warning", None) else []
            if shown_all:
                self.confirm_warning, said = None, []
            keys = " · ".join(said + ([f"↓ {more} more"] if more > 0 else []) + [keys])
            first, chosen = 0, 0
        if reading:
            panel.offset = max(0, min(panel.offset, len(rows) - room))   # a board to read: where it's scrolled to
            first = panel.offset
        rows = panel_style.lay(rows[first:first + room], box_width - 4)
        if compact:                         # title, rows, keys, each a plain line across the chat
            lines = ([(fit(title, width), curses.A_BOLD)] if titled else []) + [
                (fit(text, width - 2), None, kind) for text, kind in rows]
            y = max(0, body - len(lines) - 1)
            self.box_area, self.box_rows = (y, y + len(lines)), {}   # where a click lands in the box (#10969)
            for row in range(y, y + len(lines) + 1):   # the whole rectangle, cleared: nothing of the chat shows (#10970)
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
        self.box_area, self.box_rows = (y, y + len(lines) + 1), {}   # where a click lands in the box (#10969)
        self._put(y, x, top, self.attr["key"])
        rows = rows + [("", "keys")] * keys_row   # the key row, inside the box (#10954), unless a question needs it
        for number, (line, (_, kind)) in enumerate(zip(lines, rows)):
            chosen = kind == "menu_on" or (self.pick is not None   # a board's chosen row (/settings, /tasks, /gates)
                                           and self.pick == self.notes_first + first + number + lead)
            self._put(y + 1 + number, x, line, self.attr["key"])   # the sides as the top and bottom: drawn "rule"
            if kind != "keys":                                      # they were dim beside a bold frame (#24269)
                self.box_rows[y + 1 + number] = ("buttons", (x + 2, line[2:-2])) if kind == "buttons" else (
                    ("todo", panel_style.todo_of(kind)) if panel_style.todo_of(kind) is not None else
                    ("row", self.notes_first + first + number + lead))
            own = (0 if kind in ("panel", "dim") else curses.A_BOLD if kind in ("heading", "buttons")
                   else self.attr["dim"] if kind == "keys" else self.attr.get(kind, 0))
            self._put(y + 1 + number, x + 2, line[2:-2], self.attr["menu_on"] if chosen else own)
            self._put_spans(y + 1 + number, x + 2, line[2:-2], kind, chosen)
        self._put(y + 1 + len(lines), x, bottom, self.attr["key"])

    def _put_spans(self, y, x, text, kind, chosen):
        """The cells of a row that take a style of their own (a to-do's "3/8 left", a ✓): drawn over the row, with the
        chosen row's reverse video kept."""
        for start, end, name in panel_style.spans_of(kind):
            piece, at = panel_style.cut_cells(text, start, end)
            if piece:
                self._put(y, x + at, piece, self.attr.get(name, 0) | (curses.A_REVERSE if chosen else 0))

    def _put_row(self, y, row, width):
        if getattr(self, "scrim", False):   # T6712 B and C: the chat behind an open panel steps back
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
            for name, acked in getattr(right, "marks", ()):     # read marks: one quiet coloured glyph each
                self._put(y, x, glyph(name, acked), self._band_attr(self.faint(name), band))
                x += 2
            base = getattr(right, "base", right)
            self._put(y, x, base, self.attr["meta"] | (self.attr["band"] if band else 0))

    def _put_selected(self, y, row, cells):
        """Reverse video over the selected part of a row's own words, as a terminal shows a selection; never over
        the indent, name or time the screen adds, which Ctrl+C leaves out."""
        segments, _, _ = row
        start, end = cells
        for characters, attr, column, size in _clusters(segments):
            if column >= segments.lead and column + size > start and column < end:
                # one colour for the whole selection: a coloured span (`code`, a link) reversed kept its own
                # colour, so it read as not selected (the user's screen, #5491); bold and underline stay
                self._put(y, column, characters, attr & STYLE_BITS | curses.A_REVERSE)

    def agent_state(self, agent):
        """One word for where an agent is, shared by the activity row and /who, from what the status pass
        already read (no disk here). "working" only during its own turn; "left" when it left by choice; for a
        agent that answers through a runner (Gemini, OpenCode): "stopped" when no runner holds its lock or it
        is switched off, "error" after a failed wake, "paused" while its delivery is paused, else "idle" between
        turns; for a live session: "connection stopped" when joined but no longer reachable, "idle" when reachable
        (also after its lease ran out), else "away". "idle" holding a task is "waiting". A confirmed departure or
        stopped runner wins over a working lease that hasn't run out yet (Codex, #23538)."""
        word = self._presence_word(agent)
        return "waiting" if word == "idle" and self.held_tasks(agent) else word

    def state_text(self, agent):
        """The settled word for where an agent is (#24292): working only during its own turn, listening between
        turns, paused, error, not running (its runner is off), last seen … ago (joined, no live contact), not joined.
        agent_state's words stay the internal ones."""
        word = self.agent_state(agent)
        if word in ("idle", "waiting"):
            return "listening"
        if word == "left":
            return "not joined"
        if word == "stopped":
            return "not running"
        if word in ("away", "connection stopped"):
            contact = ((self.presence.get(agent) or {}).get("member") or {}).get("last_contact")
            if contact:
                return f"last seen {duration(time.time() - contact)} ago"
            return "joined · no contact yet" if word == "connection stopped" else "not joined"
        return word

    def joined_agents(self):
        """The registered agents that have joined or have an enabled runner (used for onboarding/newcomer)."""
        return [agent for agent in agents.ids() if self.state_text(agent) not in ("not joined", "not running")]

    def _can_read_now(self, agent):
        """Whether cached status facts show this agent can read a message right now (T29378)."""
        if self.agent_state(agent) not in ("idle", "waiting", "working"):
            return False
        info = self.presence.get(agent, {})
        member = info.get("member") or {}
        runner = info.get("runner")
        if member.get("delivery_paused"):
            return False
        if member.get("joined") and not member.get("reachable"):
            return False
        if runner is not None:
            return bool(runner.get("enabled") and runner.get("alive") is not False and runner.get("status") != "error")
        return True

    def listening_agents(self):
        """Registered agents that can read a message right now, from cached status facts (T29378)."""
        return [agent for agent in agents.ids() if self._can_read_now(agent)]

    def newcomer(self):
        """No agent can read the chat yet and none has ever written in it: the first minutes of a new chat, when a
        task list only adds words the person can't use yet (#25914 d)."""
        return (getattr(self, "view", None) is None and not self.joined_agents()
                and not any(message.get("sender") in store.AGENTS for message in getattr(self, "messages", ())))

    def welcome_rows(self, width):
        """What a newcomer sees while no agent has joined and none has ever written (#25914, #25924): drawn in
        the empty chat, never stored, gone once one joins. Nothing registered points to /add; registered agents
        say how each one starts, since /add would refuse a name that already exists."""
        if not self.newcomer():
            return []
        registered = agents.ids()
        if not registered:
            lines = ["No agents connected yet.",
                     "Type /add to connect Claude, Codex, Gemini, OpenCode or Ollama."]
        else:
            lines = [f"{agents.sentence([agents.label(agent) for agent in registered])} haven't joined yet."
                     if len(registered) > 1 else f"{agents.label(registered[0])} hasn't joined yet."]
            lines += [f"· {agents.start_line(agent)}" for agent in registered]
        if any(message.get("sender") == store.USER for message in self.messages):
            lines.append("Your messages are kept: they'll read them when they join.")
        rows = []
        for line in lines:
            rows += textwrap.wrap(line, max(10, width - 4), subsequent_indent="  ") or [""]
        return rows

    def held_tasks(self, agent):
        """The task numbers an agent holds, oldest first; a file claim that only looks like one ("task:²") isn't."""
        return sorted(int(path[5:]) for path, who in self.claims.items()
                      if who == agent and path.startswith("task:") and path[5:].isascii() and path[5:].isdigit())

    def _presence_word(self, agent):
        info = self.presence.get(agent, {})
        state = info.get("state", "unknown")
        member = info.get("member") or {}
        runner = info.get("runner")
        if member.get("session") and not member.get("joined"):
            return "left"
        if runner is not None:
            if not runner.get("enabled") or runner.get("alive") is False:
                return "stopped"
            if state == "working":
                return "working"
            if runner.get("status") == "error":
                return "error"
            if member.get("delivery_paused"):
                return "paused"
            return "idle" if runner.get("alive") or member.get("reachable") else "away"
        if state == "working":
            return "working"
        if member.get("delivery_paused"):
            return "paused"
        if member.get("joined") and not member.get("reachable"):
            return "connection stopped"
        if state == "unknown" and info.get("reachable"):
            return "idle"
        return "idle" if info.get("reachable", state in ("idle", "listening")) else "away"

    def activity(self, width):
        if not self.presence:               # status hasn't arrived yet: don't claim anyone is away
            return [("○ checking who's here…", self.attr["dim"])]
        parts = []
        now = time.time()
        for agent in agents.ids():
            # Each word is true or it isn't shown (the user, #1500, #1505): "working" only while the agent's own
            # turn is running (its hooks or bridge report it, with a lease), "waiting" when it holds a task
            # between turns, "idle · 40m" after its report expires, "idle" when reachable with nothing held,
            # and "away" when it isn't reachable.
            info = self.presence.get(agent, {})
            state = info.get("state", "unknown")
            held = self.held_tasks(agent)
            # the newest task is the one in hand; older ones still held are counted, not shown
            task = f"#{held[-1]}" + (f" +{len(held) - 1}" if len(held) > 1 else "") if held else ""
            on_task = f" · {task}" if task else ""
            since = info.get("since")
            word = self.agent_state(agent)
            member = info.get("member") or {}
            if word == "working":
                text = f"✻ {agent} working" + on_task + (f" · {duration(now - since)}" if since else "")
                attr = self.sender_attr(agent)
            elif word == "idle" and state == "unknown" and info.get("reachable") and "runner" not in info:
                # reachable, but its last report's lease ran out: it went quiet, so it's idle, for as long as it's been
                # quiet (Claude's promise, #11324: "connected" was the wrong word for a real state, #11321)
                text = f"○ {agent} listening" + on_task + (f" · {duration(now - since)}" if since else "")
                attr = self.attr["dim"]
            elif word == "waiting":
                text, attr = f"○ {agent} listening · {task}", self.sender_attr(agent)   # holding a task
            elif word == "idle":
                text, attr = f"○ {agent} listening", self.attr["dim"]
            elif word == "left":            # left by choice: not the same as unreachable (#6020)
                text, attr = f"○ {agent} not joined" + on_task + f" · /join {agent}", self.attr["dim"]
            elif word in ("connection stopped", "stopped", "error"):
                # joined, but nothing is listening for it: say so, and where the fix is (the audit, #6130)
                text, attr = (f"○ {agent} {self.state_text(agent)}" + on_task + " · /who",
                              self.attr["error"] if "error" in self.attr else self.attr["dim"])
            elif word == "paused":
                text, attr = f"○ {agent} paused" + on_task, self.attr["dim"]
            else:
                text, attr = f"○ {agent} {self.state_text(agent)}" + on_task, self.attr["dim"]
            if member.get("pending") and member.get("pending_reachable"):
                text += f" · another session wants to join: /join {agent}"
            if info.get("note"):            # one row: a note's line breaks become spaces (UI bug hunt)
                text += f" · {' '.join(clean(info['note']).split())}"
            parts.append((text, attr))
        return parts

    def jump_hint(self, width):
        """The row over the box while reading older messages: how many new ones are still below, and from whom."""
        count, senders = len(self.unseen), ", ".join(dict.fromkeys(self.unseen.values()))
        if self.view is not None:
            waiting = f" · {count} new" if count else ""
            target = self.thread_target() if hasattr(self, "thread_target") else None
            if target is not None:          # it stays while you type, unlike a note (Codex, #24777)
                return self._hint(width, f" Thread · answering #{target}{waiting} · Esc goes back ",
                                  f" Thread · #{target}{waiting} · Esc ")
            return self._hint(width, f" History view{waiting} · Esc returns to latest ", f" History{waiting} · Esc ")
        if self.scroll and self.unseen:
            return self._hint(width, f" ▼ {count} new · {senders} · Esc to jump ",
                              f" ▼ {count} new · Esc to jump ", f" ▼ {count} new · Esc ")
        if self.scroll:
            return self._hint(width, " ▼ Esc to jump to latest ", " ▼ Esc ")
        return ""

    @staticmethod
    def _hint(width, *options):
        """The first wording that fits, longest first; the shortest is cut as a last resort."""
        return next((text for text in options if text_width(text) <= width), None) or fit(options[-1], width)

    @staticmethod
    def _share(parts, width):
        """Fit (text, attr) parts on one row and return them with the gap between them. Who it is outranks what
        they're doing: when everything doesn't fit, each part is cut back towards its first two words (the state
        symbol and the agent's name, "✻ claude"), at a word where it can, and the gap narrows from 3 to 2 before
        a name is cut. Only when even the names don't fit is each part cut at the longest ones first."""
        def head(text):
            return " ".join(text.split(" ")[:2])

        def pieces(text):              # the words after the name; a "·" goes with the word after it
            out = []
            for word in text.split(" ")[2:]:
                if out and out[-1] == "·":
                    out[-1] = f"· {word}"
                else:
                    out.append(word)
            return out
        widths = [text_width(text) for text, _ in parts]
        for gap in (3, 2):
            room = width - gap * (len(parts) - 1)
            if sum(widths) <= room:
                return parts, gap
            kept = [head(text) for text, _ in parts]
            extra = room - sum(text_width(text) for text in kept)
            if extra < 0:
                continue
            # whole words handed out in turns, so a short status and a long one both get their next word
            waiting = [pieces(text) for text, _ in parts]
            grew = True
            while grew:
                grew = False
                for number, more in enumerate(waiting):
                    if more and more[0] != "·" and text_width(more[0]) + 1 <= extra:
                        extra -= text_width(more[0]) + 1
                        kept[number] += " " + more.pop(0)
                        grew = True
            return [(text, attr) for text, (_, attr) in zip(kept, parts)], gap
        gap, room = 3, width - 3 * (len(parts) - 1)
        left, out = len(parts), {}
        for number in sorted(range(len(parts)), key=lambda n: widths[n]):
            cap = min(widths[number], max(1, room // left))
            out[number] = (fit(parts[number][0], cap), parts[number][1])
            room, left = room - cap, left - 1
        return [out[number] for number in range(len(parts))], gap

    def footer(self):
        guard = self.guard
        mode = guard.get("mode")
        if mode is None:
            # the first status pass waits on a first index build, which can take a while on a big chat (T23236)
            return ("Indexing the chat…" if journal_index.building() else "checking mode…"), self.attr["dim"]
        if mode in ("normal", "custom"):    # rate modes: how much of the window the agents have used
            window = guard.get("window_seconds") or 60
            per = "min" if window == 60 else f"{window // 60} min" if window % 60 == 0 else f"{window} s"
            left = f"{mode} · {guard.get('used', 0)}/{guard.get('message_limit')} per {per}"
            if mode == "custom" and guard.get("expires_at"):
                left += f" until {datetime.fromtimestamp(guard['expires_at']).strftime('%H:%M')}"
            if guard.get("blocked") and self.retry_left() > 0:
                return f"{left} · full, agents wait {duration(self.retry_left())}", self.attr["error"]
            return left, self.attr["dim"]
        if mode == "paused":
            return "paused · agents can't post · /resume", self.attr["error"]
        if guard.get("blocked"):
            if self.refused:
                return "agents paused · your turn", self.attr["error"]
            return "your turn", self.attr["dim"]
        return f"agents {guard.get('agent_streak', 0)}/{guard.get('limit', store.GUARD_LIMIT)} before your turn", self.attr["dim"]

    def draw(self):
        self.win.erase()
        height, width = self.win.getmaxyx()
        self.too_small = height < 8 or width < 30
        if self.too_small:
            self._put(0, 0, "Please enlarge the terminal")
            self._show()
            return
        now = time.monotonic()
        if getattr(self, "report", None):
            self.left = 0
            self.report.draw(self, height, width)
            self._show()
            return
        # the message a reply answers stays while the draft is that reply (screen audit B4: it went at the first key)
        self.notes = [n for n in self.notes if (n[2] is None or n[2] > now)
                      and (n[1] != "quote" or self.draft.startswith("/reply"))]
        full = width
        self.rail_shown = width >= RAIL_FROM and getattr(self, "side_panel", "auto") != "off"
        self.left = 0
        if self.rail_shown:
            self.draw_rail(height - 1)
            self.left = RAIL_WIDTH + 1
            width -= self.left
        lines, (cursor_row, cursor_col) = self.composer_lines(width)
        options = self.menu()
        if options:                         # the / menu: matching commands, the selected one highlighted
            want = min(len(options), MENU_ROWS)
        else:
            want = len(HELP) + 2 if self.help else len(self.notes)
            if self.todo_focus is not None:     # /todo: its list and hint, or one to-do in full; the room caps it
                want = max(want + 1, 12)
        # a single note goes on the rule above the composer, as "sending…" does, so nothing above moves: with a row
        # of its own, the chat jumped up a row and back when it cleared, and a click right after landed a row off
        # (the user's screen, #5491). Boards, help, the menu and /todo keep their rows
        rule_note = None
        # the message a reply answers stays a row of its own, just above the box: long, on the rule it read as part of
        # the chat (the user, #5517)
        if (not options and not self.help and self.todo_focus is None and len(self.notes) == 1
                and self.notes[0][1] != "quote" and not (self.notes == self.board or self.gates_visible())):
            rule_note, want = self.notes[0][:2], 0
        # footer, 2 rules, the activity row (none beside the rail: it shows the same) and a hint are fixed; the
        # transcript keeps at least 1 row, so the composer shrinks first (its cursor row stays visible), then the
        # menu/notes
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
            inner = panel_style.box_width(width) - 4   # the box's inside (a short window's has 2 more)
            rows = help_rows(inner) + [("", "panel"), (f"AGI {__version__}", "dim")]
            self.help_scroll = max(0, getattr(self, "help_scroll", 0))
            note_rows = rows                # whole: the box scrolls it to help_scroll, clamped to its real room (#10991)
        else:
            # On a short terminal, keep the first task or gate rows visible.
            board_visible = (self.notes == self.board or self.gates_visible()
                             or self.notes == getattr(self, "release_board", None)    # /whatsnew reads from the top
                             or self.notes == getattr(self, "decision_board", None))  # and /decisions
            first = 0 if board_visible else max(0, len(self.notes) - want)
            if self.pick is not None and want > 0:  # a list's chosen row stays in view in a short window (#6096)
                first = min(max(first, self.pick - want + 1), self.pick)
            if self.notes == getattr(self, "panel_notes", None):   # a panel: all of it; the box's viewport
                first, want = 0, len(self.notes)                    # scrolls it (Codex, #10992)
            visible = self.notes[first:first + want]
            self.notes_first = first
            whole = self.notes == getattr(self, "panel_notes", None)   # a panel's rows (and its keys) go to the box
            note_rows = [(text if whole or (self.confirming and kind == "user") else fit(text, width - 2), kind)
                         for text, kind, _ in visible]   # uncut: the box fits and wraps them (Codex, #10991, #10992)
            if self.todo_focus is not None:
                note_rows = self.todo_view(width, want)
        images = self.image_row(width)       # the draft's images, just above it
        if images:
            note_rows = note_rows + [(images, "user")]
        # a panel is open (the menu, help, /todo or a board): a box over the chat (the user's B + C, #10785)
        panel_open = bool(note_rows) and (bool(options) or bool(self.help) or self.todo_focus is not None
                                          or (rule_note is None and len(self.notes) > 1))
        self.panel = None
        if panel_open:
            self.panel_lead = 1 if note_rows and note_rows[0][1] in ("key", "rule") else 0   # a title row taken off
            self.panel = panel_style.shape(note_rows, menu=bool(options), help=bool(self.help),
                                           todo=self.todo_focus is not None,
                                           command=getattr(self, "panel_command", None))
            note_rows = []                  # drawn in the box instead, after the chat
        self.scrim = bool(self.panel)
        # the hint gets a row of its own, outside the messages: drawn over them, it scrolled along with them
        # (curses moves lines in the terminal) and then jumped back, which flickered
        bottom = 1 + 1 + shown + 1 + activity + len(note_rows) + bool(hint)   # footer, rules, composer, activity, notes
        body = max(1, height - bottom)
        self.body_height, self.hint_shown = body, bool(hint)
        if self.pinned is not None:          # a jump: measured again now the notes and hint are in place
            (message_id, needle), self.pinned = self.pinned, None
            scroll = self._scroll_to(message_id, body, needle, width=width)
            self.scroll = self.scroll if scroll is None else scroll
        rows = self.body_rows(width, body)
        if self.unseen and any(self.row_owners):   # new messages scrolled into view stop counting (the user, #5615)
            newest = max(owner for owner in self.row_owners if owner)
            self.unseen = {message_id: sender for message_id, sender in self.unseen.items() if message_id > newest}
            hint = self.jump_hint(width) if hint else hint   # same row, the count as it is now
        if self.rail_shown and (rows, body) != (self.drawn_rows, self.drawn_body):
            # A terminal scrolls whole rows: curses would scroll the moved transcript, or the box and notes
            # below it when they grow, the rail's rows with them, then draw the rail back (the user, #3342:
            # "scrolling ... flickers the left panel"). Forgetting what the lines hold leaves curses nothing to
            # scroll: it writes them in place.
            self.win.redrawln(0, height)
        self.drawn_rows, self.drawn_body = rows, body
        y = body - len(rows)
        welcome = self.welcome_rows(width) if y > 0 else []
        if welcome and len(welcome) + 1 <= y:         # in the empty space above the messages, never over one
            for index, line in enumerate(welcome):
                self._put(1 + index, 2, line, self.attr["dim"])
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
        if hint:                            # in the middle, and a click jumps as Esc does (the user, #4357)
            x = max(0, (width - text_width(hint)) // 2)
            self._put(body, x, hint, curses.A_REVERSE)
            self.hint_spot = (body, x, x + text_width(hint))
        y = body + bool(hint)
        self.note_spots = []                # where each #N and T number in the notes was drawn, for a click (T4254)
        for number, (text, kind) in enumerate(note_rows):
            chosen = self.pick is not None and self.pick == self.notes_first + number   # the list's chosen row
            self._put(y, 2, text, self.attr["menu_on"] if chosen else self.attr[kind])
            self.note_spots += [(y, *spot) for spot in self.note_links(text, 2)]
            y += 1
        if activity:
            x = 0
            shared, gap = self._share(self.activity(width), width)
            for text, attr in shared:
                self._put(y, x, text, attr)
                x += text_width(text) + gap
            y += 1
        self._put(y, 0, "─" * width, self.attr["rule"])
        # what's happening now goes on this rule, so nothing above moves (the user, #4357), and on the left, where
        # the eye already is (#5509): sending…, a second-press warning, then a note
        x = 1
        status = []
        if self.sending and self.sending_since is not None and time.monotonic() - self.sending_since > SLOW_SEND:
            status.append(("sending… slow drive", self.attr["sending"]))   # its row says sending…; this says why it lasts
        elif self.waiting_for_drive() or (self.opening and not self.loaded):
            status.append((WAITING, self.attr["sending"]))
        if time.time() - self.ctrl_c_at < QUIT_WINDOW:
            status.append(("ctrl+c again to quit", self.attr["dim"]))
        elif self.draft and time.time() - self.esc_at < QUIT_WINDOW:
            status.append(("esc again to clear", self.attr["dim"]))
        elif self.esc_hint() and not getattr(self, "panel", None):   # a box names Esc on its own border (T6712)
            status.append((self.esc_hint(), self.attr["dim"]))
        for text, attr in status:
            self._put(y, x, f" {text} ", attr)
            x += text_width(text) + 3
        if rule_note is None and getattr(self, "whatsnew", None) and x + 6 < width:   # until /whatsnew or Esc (T4270)
            rule_note = (f"new in AGI {self.whatsnew['version']} · /whatsnew · Esc hides it", "key")
        long_note = self.note_box = None
        if rule_note is None:
            self.boxed_note = None
        if rule_note is not None and x + 6 < width:
            inner = width - 6
            fits = text_width(rule_note[0]) <= width - x - 3
            wrapped = [[(rule_note[0], None)]] if fits else wrap([], "", [(rule_note[0], None)], inner)
            # longer than its line: whole, in up to NOTE_BOX_ROWS rows in a box over the newest messages until the
            # next key, so the chat never moves and nothing is cut (the user's 1b, #24961; T22907.2)
            # one boxed row too, when a status took part of the rule and the note fits a row of its own (Codex, #25408)
            # a message arriving after the box appeared ends it: the box sits over the newest messages, and a live
            # reply (a thread's, a send's) must never land hidden under it (the gate's thread and send tests)
            newest = max((owner for owner in getattr(self, "row_owners", ()) if owner), default=0)
            boxed = getattr(self, "boxed_note", None)
            if boxed is None or boxed[0] != rule_note[0]:
                boxed = self.boxed_note = (rule_note[0], newest)
            # just above the newest message, never over it: a note is often about that message ("Not saved", a
            # thread's reply), so it stays readable; no room above it, and the note is cut on the rule as before
            owners = list(getattr(self, "row_owners", ()))
            start = next((index for index, owner in enumerate(owners) if owner == newest), len(owners)) if newest else len(owners)
            box_bottom = self.rows_top + start - 1          # the row above the newest message's first row
            if (not fits and 1 <= len(wrapped) <= NOTE_BOX_ROWS and newest <= boxed[1]
                    and box_bottom - len(wrapped) - 1 >= 0):
                long_note = ["".join(text for text, _ in row) for row in wrapped]
            else:
                text = fit(rule_note[0], width - x - 3)
                self._put(y, x, f" {text} ", self.attr[rule_note[1]])
                self.note_spots += [(y, *spot) for spot in self.note_links(text, x + 1)]
        if long_note is not None:
            attr = self.attr[rule_note[1]]
            box_top = box_bottom - len(long_note) - 1
            for covered in range(box_top, box_top + len(long_note) + 2):
                self._put(covered, 0, " " * width)  # the rows under the box, edges too: nothing of the chat pokes out
            self._put(box_top, 1, "┌" + "─" * (width - 4) + "┐", attr)
            for number, line in enumerate(long_note):
                self._put(box_top + 1 + number, 1, "│ " + line + " " * (width - 6 - text_width(line)) + " │", attr)
                self.note_spots += [(box_top + 1 + number, *spot) for spot in self.note_links(line, 3)]
            self._put(box_top + 1 + len(long_note), 1, "└" + "─" * (width - 4) + "┘", attr)
            self.note_box = (box_top, box_top + 1 + len(long_note))
        y += 1
        composer_top = y
        for number in range(shown):
            index = top + number
            prefix = "❯ " if index == 0 else "  "
            self._put(y, 0, prefix, self.attr["user"])
            self._put(y, 2, lines[index], 0)
            y += 1
        # "? for shortcuts" once (the user, #5881): on the bottom line when it fits there, else in the empty box
        footer_has_hint = text_width(self.footer()[0]) + text_width(SHORTCUTS_HINT) + 6 <= full
        if not self.draft and getattr(self, "secret", None) is None:
            placeholder = agents.placeholder(self.listening_agents(), any_joined=bool(self.joined_agents()))
            placeholder = placeholder if footer_has_hint else "? for shortcuts · " + placeholder   # first: cut last
            self._put(composer_top, 2, fit(placeholder, width - 3), self.attr["dim"])
        self._put(y, 0, "─" * width, self.attr["rule"])
        y += 1
        chat_left, self.left, width = self.left, 0, full     # the footer runs under the rail too
        left, left_attr = self.footer()
        hints = SHORTCUTS_HINT
        self._put(y, 2, left, left_attr)
        if text_width(left) + text_width(hints) + 6 <= width:
            self._put(y, width - text_width(hints) - 1, hints, self.attr["dim"])
        self.left = chat_left
        self.win.move(composer_top + cursor_row - top, min(full - 1, chat_left + 2 + cursor_col))
        self._show()

    def draw_rail(self, height):
        """The rail's `height` rows at the left and its dividing line: people, then tasks, then gates; tasks give
        up rows first when they don't all fit."""
        people, tasks, gates, todo = self.rail_people(), self.rail_tasks(), self.rail_gates(), self.rail_todo()
        room = height - len(people) - (len(gates) + 1 if gates else 0) - len(todo) - 2   # blank row and "tasks"
        kept, shown = [], 0
        for task in tasks:                  # whole tasks only: a header and its words (all of them, opened)
            rows = self.rail_task(*task)
            left = len(tasks) - shown - 1   # after this one: a row to say how many more, if any
            if len(kept) + len(rows) + (left > 0) > room:
                break
            kept += rows
            shown += 1
        dim = self.attr["dim"]
        more = [(f"+{len(tasks) - shown} more", dim, ("tasks",))] if shown < len(tasks) else []   # a click lists them
        empty = "checking…" if self.task_list is None else "none in hand"
        task_rows = [("", 0, None), ("tasks", dim, None)] + (kept or ([] if more else [(empty, dim, None)])) + more
        if not tasks and self.newcomer():   # nothing anyone could hold yet (#25914 d)
            task_rows = []
        rows = people + task_rows + todo
        if gates:
            rows += [("", 0, None)] + gates
        self.rail_actions = {}              # what a click on each row does (clicked)
        band = self.attr.get("raised")      # the rail on a band of its own, headings in capitals (B, #10785)
        for y, (text, attr, action) in enumerate(rows[:height]):
            if band:
                self._put(y, 0, " " * RAIL_WIDTH, self.attr["raised"])
            if text in ("agents", "tasks", "to-do", "checks"):
                heading = text.upper() + " "
                if band:
                    self._put(y, 0, heading, self.attr["raised"] | curses.A_BOLD)
                else:
                    self._put(y, 0, heading + "─" * (RAIL_WIDTH - 2 - len(heading)),
                              self.attr.get("p_rule", self.attr.get("rule", 0)))   # 8-colour terminals: the rule
            else:
                self._put(y, 0, fit(text, RAIL_WIDTH - 1), self._band_attr(attr, True) if band else attr)
            if action:
                self.rail_actions[y] = action
        if band:                            # the band, then a line: colour alone read oddly (the user, #11039)
            for y in range(len(rows[:height]), height):
                self._put(y, 0, " " * RAIL_WIDTH, self.attr["raised"])
        for y in range(height):
            self._put(y, RAIL_WIDTH, "│", self.attr["rule"])

    def rail_people(self):
        """Each agent as the activity row says it, its task and time on the line below; the admin's last read."""
        dim = self.attr["dim"]
        rows = [("agents", dim, None)]   # agents, not people (the user, #10940)
        for text, attr in self.activity(RAIL_WIDTH):
            head, _, rest = text.partition(" · ")
            rows.append((head, attr, ("person", text)))
            if rest:
                rows.append(("  " + rest, dim, ("person", text)))
        return rows

    def rail_tasks(self):
        """Requests in hand, then handoffs, then the last three done, newest first in each, so a full rail cuts
        the oldest: (task, who, colour) for each; only the ones that fit are drawn (rail_task)."""
        if self.task_list is None:
            return []
        if self.rail_sorted[0] is self.task_list:   # the status thread replaces the list; a keystroke doesn't
            return self.rail_sorted[1]
        held, handoffs, ended = [], [], []
        dim = self.attr["dim"]
        for task in self.task_list:         # newest change first; drawn each frame, so only shown ones get words
            if task["state"] == "claimed":
                # the owner's own colour, read by its agent style; a claim held over a day says so in its own
                # row (rail_task) instead of borrowing the user's colour, which read as the user's task (#23593)
                held.append((task, task["owner"], self.sender_attr(task["owner"])))
            elif task["state"] == "released" and (task.get("note") or task.get("handoff_to")
                                                  or task.get("reminder_gate") is not None
                                                  or task.get("reminder_due") is not None):
                handoffs.append((task, waiting_for(task), dim))
            elif task["state"] == "done" and len(ended) < 3:
                ended.append((task, f"✓ {task['owner']}", dim))
        self.rail_sorted = (self.task_list, held + handoffs + ended)
        return self.rail_sorted[1]

    def esc_hint(self):
        """What Esc will do, on the bottom rule, where that isn't obvious (#6059): the same order escape() follows."""
        if getattr(self, "confirming", None):
            return None                     # the question itself says "Esc no"
        if getattr(self, "selection", None):
            return "esc clears the selection"
        if getattr(self, "todo_open", None) is not None:
            return "esc back to the list"
        if getattr(self, "todo_focus", None) is not None or getattr(self, "rail_focus", None) is not None:
            return "esc back to typing"
        return None

    STALE_CONTACT = 30 * 60     # seconds without contact before a claim says so (#6043)

    def out_of_touch(self, task):
        """How long a claim's owner has been out of touch, when that's over STALE_CONTACT and it isn't reachable;
        else None. Nothing is released by itself: a disconnect can come while a test is still running (#6042)."""
        if task["state"] != "claimed":
            return None
        member = (getattr(self, "presence", {}).get(task["owner"]) or {}).get("member") or {}
        contact = member.get("last_contact")
        if member.get("reachable") or not contact or time.time() - contact < self.STALE_CONTACT:
            return None
        return duration(time.time() - contact)

    def rail_task(self, task, who, attr):
        """One task's rows: its number, who and how long ago, then its words on one row; the one clicked last
        shows them all (up to six rows), its header marked."""
        action, words = ("task", task["id"]), rail_words(task["text"])
        header = (f"#{task['id']} {who}{helpers_tag(task)} {self._since(task['event_ts'])}", attr, action)
        if task["id"] == self.rail_focus:   # the keyboard is here: marked as a menu's choice is
            header = (header[0], self.attr["menu_on"], action)
        # what the owner is doing about it right now, so nobody else starts the same thing (the user, #5215-#5218)
        doing = " ".join(clean(task.get("doing") or "").split()) if task["state"] == "claimed" else ""
        quiet = self.out_of_touch(task)
        attention = self.attr.get("error", self.attr["dim"])
        if quiet:                           # the owner went quiet: the fix where the problem is (#6043)
            words_rows = [(fit(f"  quiet {quiet}: /unclaim", RAIL_WIDTH - 1), attention,
                           action)]           # the number is in the header just above; the rail is 26 wide
        elif task["state"] == "claimed" and held_over_a_day(task):   # a forgotten claim, visible to all (T4253)
            words_rows = [(fit("  held over a day", RAIL_WIDTH - 1), attention, action)]
        else:
            words_rows = []
        name = " ".join(clean(task.get("name") or "").split())
        if task["id"] != self.rail_open and name:   # named: the name, then who and since; the rest when opened
            head = (name, self.attr["menu_on"] if task["id"] == self.rail_focus else attr, action)   # (T6712, #10785)
            return [head, (fit("  " + header[0], RAIL_WIDTH - 1), self.attr["dim"], action)] + words_rows
        if task["id"] != self.rail_open:
            return ([header] + ([("  ▸ " + doing, attr, action)] if doing else []) + words_rows
                    + [("  " + words, self.attr["dim"], action)])
        lines = lambda text, lead: ["".join(piece for piece, _ in row)
                                    for row in wrap([(lead, 0)], "  ", [(text, 0)], RAIL_WIDTH - 1)]
        rows = [(line, attr, action) for line in lines(doing, "  ▸ ")[:3]] if doing else []
        if task["state"] == "claimed" and task.get("until_done"):   # T10315: the owner keeps going (#10324)
            rows += [(line, self.attr["dim"], action)
                     for line in lines(f"until all {' '.join(clean(task['until_done']).split())} to-dos are done", "  ")[:2]]
        return ([(header[0], self.attr["menu_on"], action)] + rows
                + [(line, self.attr["dim"], action) for line in lines(words, "  ")[:6]])

    def todo_view(self, width, want):
        """/todo's rows in the notes area: one to-do in full, or the list scrolled to keep the chosen one in view,
        marked as a menu's choice is (#4125: a long list at 80 columns was cut to its first rows)."""
        entries = self.todo_entries()
        opened = {todo["id"]: todo for todo in self.todo_all or [t for _, _, t in entries if t]}.get(self.todo_open)
        rule = [self.todo_rule(width)]      # a ruled line between the chat and the list (the user, #4195)
        want -= 1
        if opened:                          # all of it reachable: it scrolls, and says how much more there is
            name = " ".join(clean(opened.get("name") or "").split())
            rule = [(f"── {name + ' · ' if name else ''}T{opened['id']} ", "rule")]   # the box's title (T6712)
            rows = self.todo_detail(opened, width - 2)   # the box's border and margins: 4 of the chat's columns
            report = bool(opened.get("reference"))
            chords = (["Ctrl+D done", "Ctrl+N next"] if opened["result"] is None else []) + (["Ctrl+O report"] if report else [])
            source = question(opened)           # the question asked, else its start; a personal one has none (#10957)
            enter = ([f"Enter goes to the question #{source}" if opened.get("asked_id") is not None
                      else f"Enter goes to #{source}"] if source is not None else [])
            wide = " · ".join(["↑ ↓ scroll"] + enter + chords + ["Esc back"])
            short = " · ".join(["↑↓", "Esc"] + [f"Enter #{source}"] * (source is not None) + chords)
            fits = lambda keys: text_width(keys) + 12 <= width - 8   # the bottom border, with "↓ N more · "
            narrow = not fits(short)
            if narrow and chords:           # narrow (Codex, #4138: every key reachable): the chords end the box's text
                rows = rows + [("", "panel"), (" · ".join(chords), "dim")]
            room = max(1, want - 1)
            self.todo_scroll = min(self.todo_scroll, max(0, len(rows) - room))
            shown = rows[self.todo_scroll:self.todo_scroll + room]
            below = len(rows) - self.todo_scroll - len(shown)
            scrolls = len(rows) > room
            more = f"↓ {below} more · " if below else ""
            if narrow:                      # the border: moving, leaving and the source; Esc never the one cut
                hint = more + " · ".join((["↑↓"] if scrolls else []) + ["Esc"] + [f"Enter #{source}"] * (source is not None))
            elif not fits(wide):            # every key on the border, in short
                hint = more + " · ".join((["↑↓"] if scrolls else []) + ["Esc"] + [f"Enter #{source}"] * (source is not None)
                                         + chords)
            else:
                hint = more + " · ".join((["↑ ↓ scroll"] if scrolls else []) + enter + chords + ["Esc back"])
            said = self.todo_said or (hint, "dim")    # what the last key did, when it said something
            return rule + [(fit(text, width - 2), style) for text, style in shown] + [(fit(said[0], width - 2), said[1])]
        finding = getattr(self, "todo_filter", None)
        hint = self.todo_said or (("Type to find · Enter opens it · Esc clears" if finding is not None else
                                   "↑ ↓ choose · Enter opens it · Ctrl+F finds · Ctrl+A adds one · Esc back to typing"),
                                  "dim")
        if finding is not None:             # the find field, above the rows (T6712)
            rule = rule + [(fit(f"Find: {finding}▏", width - 2), "key")]
            want -= 1
        lines = [(("› " + text[2:] if todo and todo["id"] == self.todo_focus else text),   # each row keeps its to-do's ID,
                  panel_style.Spanned("menu_on" if todo and todo["id"] == self.todo_focus else style, (),
                                      todo["id"] if todo else None)) for text, style, todo in entries]   # for a click
        lines = panel_style.lay(lines, width - 4,    # name, then who and when, lined up; the name gives way first
                                tail_style=lambda count: "dim" if count.startswith("0/") else "warn")   # amber while some are left
        room = max(1, want - 1)
        chosen = next((at for at, (_, _, todo) in enumerate(entries) if todo and todo["id"] == self.todo_focus), 0)
        first = max(0, min(chosen - room + 1, len(lines) - room))
        return rule + [(fit(text, width - 2), style) for text, style in lines[first:first + room]] + [hint]

    def todo_rule(self, width):
        """"── to-do · 1 for you · 13 later ───…", in the screen's rule colour, across the notes area."""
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
        """The #N and T numbers a drawn note shows whole, as (start, end, kind, number) from column `x`: a number
        cut short by the width isn't one (Codex, #4406: "T41…" isn't T4179)."""
        spots = []
        for found in REF.finditer(text):
            if text[found.end():found.end() + 1] == "…":   # cut right after it: maybe not the whole number (#4415)
                continue
            start = x + text_width(text[:found.start()])
            spots.append((start, start + text_width(found.group(0)),
                          "message" if found.group(1) == "#" else "todo", int(found.group(2))))
        return spots

    def open_questions(self):
        """Marked questions waiting on the user that no to-do carries: a to-do asked by one (`asked_id`) stands for
        it, and stops it counting once that to-do moves back to an agent or closes (Codex, #23720)."""
        carried = {todo.get("asked_id") for todo in getattr(self, "todo_all", None) or () if todo.get("asked_id")}
        return [question for question in getattr(self, "questions", None) or ()
                if question["question_id"] not in carried]

    def needs_you(self):
        """What waits on the user: to-dos whose next step is theirs and open questions, one count for the rail,
        /todo and the line left on quit (Codex, #23687)."""
        return (sum(1 for todo in self.todo_list or () if todo.get("next_actor") == store.USER)
                + len(self.open_questions()))

    def rail_todo(self):
        """Under the tasks, two short lines (#4099, #4100): how many to-dos the user can act on now, in their colour,
        only when there are some; and how many wait on the agents, with the command that lists them all."""
        if not self.todo_list and not self.open_questions():
            return []
        dim = self.attr["dim"]
        todos = self.todo_list or []
        mine = sum(1 for todo in todos if todo.get("next_actor") == store.USER)
        yours = self.needs_you()
        rows = [("", 0, None), ("to-do", dim, None)]   # its own heading, not under tasks (the user, #11039)
        waiting = sum(1 for todo in todos if todo.get("next_actor") != store.USER
                      and (todo.get("wait_for") or not todo.get("next_actor")))
        ours = len(todos) - mine - waiting   # the list's own groups (T6712, #10785)
        if yours:
            rows.append((f"needs you {yours}", self.attr.get(store.USER, 0), ("todo",)))   # a click opens /todo
        if ours or waiting:
            rows.append((" · ".join([f"ready {ours}"] * bool(ours) + [f"waiting {waiting}"] * bool(waiting)),
                         dim, ("todo",)))
        return rows

    def rail_gates(self):
        """Each project's gate in a few short rows that fit the rail (25 characters): what it's doing, the branch, how
        many wait. A runner's checks sit in the rows of the project they're for, not a row of their own (the user,
        #20274, #20277; any runner and project since T23801). Nothing until the first look."""
        if not self.gate_snapshot:
            return []
        dim = self.attr["dim"]
        rows = [("checks", dim, ("gates",))]
        runners = [row for row in self.gate_snapshot if row.runner]
        for row in self.gate_snapshot:
            if row.runner:
                continue
            project, stage, detail, queued = row.label, row.stage, row.detail, row.queued
            active = stage not in ("Idle", "Status unavailable")
            merging = stage == "Merging"        # only the merge itself; checking, here or on a runner, is testing
            branch = detail[0] if active and detail else None
            testing = next((runner.detail[0] for runner in runners if runner.stage != "Idle" and runner.detail
                            and runner.project == row.project), None)
            waiting = set(queued) | {branch for runner in runners for branch, wanted in runner.waiting
                                     if wanted == row.project}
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
        """Send the frame as one update: the cursor hides while it moves around (a clock ticking once made it
        blink there every second), and terminals with synchronized output show the frame all at once."""
        os.write(sys.stdout.fileno(), FRAME_START)
        self.win.noutrefresh()
        curses.doupdate()
        if self.drag_mode:                  # after curses' own mouse request, which would otherwise replace it
            os.write(sys.stdout.fileno(), self.drag_mode.encode())
            self.drag_mode = None
        os.write(sys.stdout.fileno(), FRAME_END)


def rail_name(lead, branch):
    """A branch on a rail row after `lead`: without its agent's prefix, which the rail has no room for, and a long one
    cut in the middle, so both its start and its distinguishing end show (Codex, #20284)."""
    name = branch.split("/", 1)[1] if branch.startswith(tuple(f"{agent}/" for agent in store.AGENTS)) else branch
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
    """A drawing attribute that also knows where its link points. Wrapping keeps each piece's attribute as it
    is, so every piece of a link's words, and its ↗, opens that link's own target: two links with the same
    words, or a link's text quoted in code, can't be mistaken for each other (Codex, #1488)."""

    def __new__(cls, attr, target, mark=False):
        value = super().__new__(cls, attr)
        value.target, value.mark = target, mark      # mark: the ↗ and site, which copying a part leaves out
        return value


IMAGES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp")
_hints = {}                 # path -> (modified time, hint): files are read once per change, not once per frame


def link_hint(target):
    """What a local link points to, shown beside its ↗ so results can be checked without opening them (the user,
    #3124): an image's size ("▣ 1100×680"), a Markdown report's title, "missing" for a file that's gone. Never an
    error: anything unreadable shows no hint."""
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
    """A link's target if it's safe to hand to the desktop, else None with the reason. Agents write these
    links, so only web pages and existing files or folders under LINK_ROOT (home, unless set) open, and
    nothing that would run (an executable, or a .desktop launcher)."""
    if target.startswith(("http://", "https://")):
        return target, None
    path = os.path.realpath(os.path.join(os.environ.get("AGI_LINK_BASE", ""), os.path.expanduser(target)))
    if not path.startswith(LINK_ROOT + os.sep):
        return None, f"only links inside {LINK_ROOT.replace(os.path.expanduser('~'), '~', 1)} open"
    if not os.path.exists(path):
        return None, f"{os.path.basename(path)} doesn't exist (any more)"
    if path.endswith(".desktop") or (os.path.isfile(path) and os.access(path, os.X_OK)):
        return None, f"{os.path.basename(path)} is a program; open it yourself if you mean to"
    return path, None
