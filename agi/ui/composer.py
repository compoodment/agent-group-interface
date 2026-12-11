""

import curses
import difflib
import functools
import os
import re
import select
import subprocess
import sys
import textwrap
import threading
import time
import unicodedata
import urllib.parse
from dataclasses import dataclass
from datetime import datetime

from agi import (__version__, backup, connect, delivery_probe, gate_reminders, installation, membership, startup,
                 store, todo as todo_state, ui_state)
from agi.ui import clipboard, panel_state, panel_style, pixbuf, secrets, sound, when
from agi.ui import keys as modified
from agi.ui.shiftkey import shift_held
from agi.ui_state import CHIP_FIRST, is_chip
from agi.ui.text import (REPLY, cell_width, clean, clusters, duration, fit, held_over_a_day, helpers_tag,
                         parse_duration, text_width, waiting_for)
from agi.ui.text import wrap as text_wrap


QUIT_WINDOW = 2
MENU_ROWS = 6
COMMAND_HELP = {
    "/reply": ("N text", "answer message N · Tab picks a reply"),
    "/find": ("words [from:codex]", "search messages: the newest, and a list of older ones"),
    "/catchup": ("", "what's waiting for you since you last read"),
    "/export": ("[A-B]", "save the chat as Markdown"),
    "/custom": ("N M [D]", "set a custom posting rate or reset with off"),
    "/mode": ("normal | wait", "default rate, or wait for you"), "/pause": ("", "stop agent posts"),
    "/resume": ("", "let agents post again"), "/who": ("", "agent status and response times · /who test claude checks delivery"),
    "/mouse": ("on | off", "scroll the chat, or select text normally"),
    "/sound": ("away | always | off", "a sound when you're mentioned"),
    "/claim": ("path", "claim a shared file"), "/release": ("path", "release a claimed file"),
    "/claims": ("", "list claimed files"), "/tasks": ("", "requests in hand, and the latest done"),
    "/connect": ("", "set up Claude Code or Codex for this chat"),
    "/join": ("claude | codex", "deliver the chat to that agent again"),
    "/leave": ("claude | codex", "stop delivering to that agent; its claims stay"),
    "/unclaim": ("#N", "take an agent's claim off request N"),
    "/remove": ("#N", "remove message N for good: it stays as (removed)"),
    "/secret": ("NAME", "type a password or key into your login keyring, never into the chat"),
    "/todo": ("[add what when | #N 30m | #N gate PROJECT SHA | #N off]",
              "to-dos, one of your own, or a check on a request"),
    "/gates": ("", "integration locks and waiting branches"),
    "/whatsnew": ("", "what's new in this version"),
    "/settings": ("", "sound, notifications, mouse, agents' posting and reminders, start at login"),
    "/update": ("", "check for a newer AGI and install it"),
    "/backup": ("", "save a copy of this chat as a ZIP"),
    "/decisions": ("", "your answers to marked questions"),
    "/help": ("", "keys and commands"), "/quit": ("", "leave"),
}
ARGUMENT_CHOICES = {
    "/mode": (("normal", "default posting rate"), ("wait", "wait for your next message")),
    "/mouse": (("on", "scroll the chat with the mouse"), ("off", "select text normally")),
    "/sound": (("away", "only while you're not looking at AGI"), ("always", "also while AGI is in front"),
               ("off", "no sound")),
    "/custom": (("off", "return to the default posting rate"),),
    "/connect": (("claude", "Claude Code"), ("codex", "Codex")),
    "/who": (("test claude", "check that messages reach Claude's session"),),
}
START_LINE = {"claude": "start Claude with `claude --dangerously-load-development-channels server:agi` and say "
                        "\"join the chat\"",
              "codex": "start Codex and say \"join the chat\""}
def codex_resume(agent, session=None):
    ""
    from agi import bridge
    return bridge.resume(session=session)


def timestamp(value):
    ""
    return float(value) if isinstance(value, (int, float)) else datetime.fromisoformat(value).timestamp()


ITEM_MARKS = {"done": "✓", "open": "☐", "moved": "→", "superseded": "⤳"}
ITEM_NOTE = 24


def item_number(item):
    ""
    try:
        return todo_state.parse_item_id(item.get("id"))[1]
    except ValueError:
        return 0


def item_count(todo):
    ""
    items = todo.get("items") or ()
    if not items:
        return None
    return sum(1 for item in items if item.get("state") == "open"), len(items)


def todo_label(item_id):
    ""
    try:
        return f"T{todo_state.parse_item_id(item_id)[0]}"
    except ValueError:
        return "another to-do"


def since_days(value):
    ""
    seconds = max(0, int(time.time() - timestamp(value)))
    if seconds < 3600:
        return duration(seconds)
    hours = seconds // 3600
    return f"{hours}h" if hours < 24 else f"{hours // 24}d" + (f" {hours % 24}h" if hours % 24 else "")


WHEEL_ROWS = 3
DRAG_ON, DRAG_OFF = "\x1b[?1002h", "\x1b[?1002l"
UNTIL_KEY = float("inf")

WAKE_LATE = 180

COMMANDS = tuple(COMMAND_HELP)
PASTE_START, PASTE_END = "[200~", "[201~"
PASTE_IDLE = 2.0
REPLY_DRAFT = re.compile(r"/reply(?:\s+#?(\d+))?\s*")
CHIP_CHARS, CHIP_LINES = 1000, 12


ANSWER = re.compile(r"([ \t]*)(\d{1,2})[a-zA-Z](?=[ \t,.;:!?)]|\Z)")


def answer_run(lines):
    ""
    last = expected = None
    for line in reversed(lines):
        found = ANSWER.match(line)
        if not found or (expected is not None and int(found.group(2)) != expected):
            break
        number = int(found.group(2))
        last = number if last is None else last
        if number == 1 or line.rstrip() == found.group(0):
            return last
        expected = number - 1
    return 0


LIST_ITEM = re.compile(r"([ \t]*)(?:(\d{1,9})([.)])(?:[ \t]+|(?=\n|\Z))|([-*\u2022])[ \t]+)")
HISTORY_KEYS = {curses.KEY_SR: -1, curses.KEY_SF: 1,
                b"kUP": -1, b"kDN": 1, b"kUP3": -1, b"kDN3": 1, b"kUP5": -1, b"kDN5": 1}


def onoff(value):
    ""
    return "can't tell" if value is None else "on" if value else "off"


@dataclass(frozen=True, slots=True)
class MenuChoice:
    draft: str
    title: str
    description: str
    runnable: bool


SLOW_READ = 0.5
SLOW_SEND = 3
WAITING = "Waiting for the drive…"
class QuitWhileWaiting(BaseException):
    ""


BACKGROUND_LOCK = threading.Lock()


class Composer:
    ""

    background_reads, background_wake, opening, loaded = False, None, False, False
    abandoned = None
    handling = -1
    held = ()
    reads, read_since, refreshing, refresh_wanted, sending_since, nav = 0, None, False, False, None, 0
    fresh_rows = {}
    confirming = None
    secret = None
    pick = None
    pick_from = 0
    background = None
    row_actions = {}
    notify_on = True
    todo_lines = {}
    kept_draft = None
    command_place = None
    restart_with = None

    images = stash_images = ()
    attaching = 0

    def composer_lines(self, width):
        ""
        if self.secret is not None:
            shown = fit(f"secret {self.secret['name']}: " + "•" * min(len(self.secret["value"]), 40), width - 3)
            return [shown], (0, text_width(shown))
        rows, _starts, cursor = self._composer_layout(width)
        if self.chips:
            rows = ["".join(fit(self.chip_label(ch), width - 2) if ch in self.chips else ch for ch in row)
                    for row in rows]
        return rows, cursor

    def _cells(self, ch, width):
        ""
        return min(text_width(self.chip_label(ch)), width - 2) if ch in self.chips else cell_width(ch)

    def _composer_layout(self, width):
        ""
        room = width - 2
        rows, starts, cursor = [], [], None
        position = 0
        for line in self.draft.split("\n"):
            chunk, used, start = "", 0, position
            row_start = position
            for offset, ch in enumerate(line + "\0"):
                if offset == len(line):
                    if position + offset == self.cursor and cursor is None:
                        if used >= room:
                            rows.append(chunk)
                            starts.append(row_start)
                            chunk, used, row_start = "", 0, position + offset
                        cursor = (len(rows), used)
                    break
                size = self._cells(ch, width)
                if used + size > room:
                    rows.append(chunk)
                    starts.append(row_start)
                    chunk, used, row_start = "", 0, position + offset
                if position + offset == self.cursor and cursor is None:
                    cursor = (len(rows), used)
                chunk += ch
                used += size
            rows.append(chunk)
            starts.append(row_start)
            position = start + len(line) + 1
        return rows, starts, cursor or (len(rows) - 1, 0)




    def read_keys(self):
        while True:
            try:
                self.pending.append(self.read_key())
            except curses.error:
                break

    def read_key(self):
        ""
        key = self.win.get_wch()
        if key == curses.KEY_MOUSE:
            try:
                self.mouse_events.append(curses.getmouse())
            except curses.error:
                self.mouse_events.append(None)
        return key

    def handle_pending(self):
        ""
        try:
            return self._handle_pending()
        except QuitWhileWaiting:
            self.pending = self.pending[self.handling + 1:]
            raise
        finally:
            self.handling = -1

    def _handle_pending(self):
        if self.opening:
            for key in self.pending:
                if key != "\x03":
                    self.held.append(key)
                elif not self.key(key):
                    self.pending = []
                    return False
            self.pending = []
            return True
        keys = self.pending
        index = 0
        while index < len(keys):
            key = keys[index]
            self.handling = index
            if self.pasting is not None and time.monotonic() - self.paste_at > PASTE_IDLE:
                self.paste("".join(self.pasting).replace("\r\n", "\n").replace("\r", "\n"))
                self.pasting = None

            if self.pasting is not None:
                if key == "\x1b" and "".join(str(k) for k in keys[index + 1:index + 6]) == PASTE_END:
                    self.paste("".join(self.pasting).replace("\r\n", "\n").replace("\r", "\n"))
                    self.interacted = True
                    self.pasting = None
                    index += 6
                    continue
                if key == "\x1b" and len(keys) - index < 6:
                    break
                if isinstance(key, str):
                    self.pasting.append(key)
                    self.paste_at = time.monotonic()
                index += 1
                continue
            if key == "\x1b":
                rest = keys[index + 1:]
                started = "".join(k for k in rest[:5] if isinstance(k, str))
                if len(rest) < 5 and PASTE_START.startswith(started):
                    if self.more_input():
                        keys = self.pending = keys + self.pending_tail
                        continue
                    if started:
                        break
                if "".join(str(k) for k in rest[:5]) == PASTE_START:
                    self.pasting, self.paste_at = [], time.monotonic()
                    index += 6
                    continue
                alt = self.alt_keys().get(rest[0]) if rest else None
                if alt:
                    alt()
                    self.interacted = True
                    index += 2
                    continue
                if rest and rest[0] == "]":
                    end = index + 2
                    while end < len(keys) and keys[end] != "\x07" and not (keys[end] == "\\" and keys[end - 1] == "\x1b"):
                        end += 1
                    if end >= len(keys):
                        break
                    index = end + 1
                    continue
                if rest[:2] in (["[", "I"], ["[", "O"]):
                    self.focus(rest[1] == "I")
                    index += 3
                    continue
                ss3 = rest[:1] == ["O"] and len(rest) > 1 and rest[1] in ("A", "B", "C", "D", "H", "F")
                if rest and (rest[0] == "[" or ss3):
                    end = index + 2
                    while not ss3 and end < len(keys) and not (isinstance(keys[end], str) and "@" <= keys[end] <= "~"):
                        end += 1
                    if end >= len(keys) and self.more_input():
                        keys = self.pending = keys + self.pending_tail
                        continue
                    decoded = modified.decode("".join(str(k) for k in keys[index + 1:end + 1]))
                    index = end + 1
                    if decoded is None:
                        continue
                    self.interacted = True
                    if decoded[0] == "newline":
                        self.newline()
                    elif decoded[0] == "escape":
                        self.escape()
                    elif decoded[0] == "alt":
                        action = self.alt_keys().get(decoded[1])
                        if action:
                            action()
                    elif not self.key(decoded[1]):
                        self.pending = []
                        return False
                    continue
                self.interacted = True
                self.escape()
                index += 1
                continue
            if not self.key(key):
                self.pending = []
                return False
            index += 1
        self.pending = keys[index:]
        return True

    def alt_keys(self):
        newline = self.newline
        return {"\r": newline, "\n": newline, curses.KEY_ENTER: newline, "b": self.word_left,
                "f": self.word_right, "\x7f": self.delete_word, curses.KEY_BACKSPACE: self.delete_word}

    def more_input(self):
        ""
        self.pending_tail = []
        if not select.select([sys.stdin], [], [], 0.03)[0]:
            return False
        while True:
            try:
                self.pending_tail.append(self.read_key())
            except curses.error:
                break
        return bool(self.pending_tail)

    def pointer(self):
        ""
        event = self.mouse_events.popleft() if self.mouse_events else None
        if event is None:
            return
        _, x, y, _, buttons = event
        if buttons & curses.BUTTON1_CLICKED:
            self.selection = self.press = None
            self.clicked(y, x)
        elif buttons & curses.BUTTON1_PRESSED:
            self.selection, spot = None, self.spot(y, x)
            self.press = (y, x, spot)
            if not spot:
                self.clicked(y, x)
        elif buttons & (curses.REPORT_MOUSE_POSITION | curses.BUTTON1_RELEASED):
            released = buttons & curses.BUTTON1_RELEASED
            if self.press is None:
                if released:
                    self.selection = None
                    self.clicked(y, x)
                    return
                self.selection, self.press = None, (y, x, self.spot(y, x))
            start_y, start_x, anchor = self.press
            if released and getattr(self, "box_area", None) and (y, x) != (start_y, start_x):
                self.press = None
                return
            end = self.spot(y, x, clamp=True)
            if anchor and end and (y, x) != (start_y, start_x):
                self.selection = (anchor, end)
            if released:
                self.press = None
                if anchor and not self.selection:
                    self.clicked(start_y, start_x)
        elif buttons & curses.BUTTON4_PRESSED:
            self.scroll += WHEEL_ROWS
        elif buttons & curses.BUTTON5_PRESSED:
            self.scroll = max(0, self.scroll - WHEEL_ROWS)
            if not self.scroll:
                self.unseen = {}

    def set_mouse(self, on):
        ""
        self.mouse = on
        self.selection = self.press = None
        clicks = curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED | curses.BUTTON1_RELEASED | curses.REPORT_MOUSE_POSITION
        curses.mousemask(curses.BUTTON4_PRESSED | curses.BUTTON5_PRESSED | clicks if on else 0)
        self.drag_mode = DRAG_ON if on else DRAG_OFF

    def copy_selection(self):
        ""
        text = self.selected_text()
        self.selection = self.press = None
        return self.copy_text(text)

    def copy_text(self, text):
        ""
        if not text.strip():
            return False
        lines = text.count("\n") + 1
        said = f"{lines} line{'s' if lines > 1 else ''}"
        if clipboard.over_ssh():
            try:
                clipboard.osc52(text)
                self.copied(None, None, sent=said)
            except ValueError as error:
                self.copied(None, error)
            return True
        if self.writer:
            self.writer.submit("copy", functools.partial(_copy, said), text)
            self.note(f"Copying {said}…")
            return True
        try:
            self.copied(_copy(said, text), None)
        except ValueError as error:
            self.copied(None, error)
        return True

    def copied(self, said, error, sent=None):
        if error:
            self.note(f"Not copied: {error}", "error")
        elif sent:
            self.note(f"Sent {sent} to your terminal's clipboard")
        else:
            self.note(f"Copied {said}")

    def paste_clipboard(self):
        ""
        if self.busy():
            return
        if self.writer:
            self.writer.submit("clipboard", _read_clipboard)
            self.note("Reading the clipboard…")
            return
        try:
            self.pasted(_read_clipboard(), None)
        except (ValueError, OSError) as error:
            self.pasted(None, error)

    def pasted(self, found, error):
        ""
        self.notes = [note for note in self.notes if note[0] != "Reading the clipboard…"]
        if self.secret is not None:
            if found and found[0] == "text":
                self.secret["value"] += "".join(found[1].splitlines())
            return
        if error:
            self.note(f"Not pasted: {error}", "error")
        elif found is None:
            self.note("The clipboard is empty", "error")
        elif found[0] == "text":
            if self.busy():
                self.note("Not pasted: your message is still sending", "error")
                return
            self.paste(found[1].replace("\r\n", "\n").replace("\r", "\n"))
            self.interacted = True
        elif len(self.images) >= store.MAX_ATTACHMENTS:
            self.note(f"A message holds up to {store.MAX_ATTACHMENTS} images", "error")
        else:
            self.images = [*self.images, found[1]]
            self.interacted = True

    def focus(self, gained):
        ""
        self.focused = gained
        self.desktop.focused(gained)
        if gained:
            self.interacted, self.away = True, 0

    def paste(self, text):
        ""
        if self.secret is not None:
            self.secret["value"] += "".join(text.splitlines())
            return
        if getattr(self, "todo_filter", None) is not None and self.todo_open is None:
            self.todo_filter += " ".join(text.split())
            return
        if self.busy():
            return
        if not text:
            self.paste_clipboard()
            return
        files = image_files(text)
        if files:
            for path in files:
                self.attach(functools.partial(_attach_file, path), os.path.basename(path))
            return
        lines = text.count("\n") + 1
        if len(text) <= CHIP_CHARS and lines <= CHIP_LINES:
            self.insert("".join(ch for ch in text.replace("\t", "    ")
                                if ch == "\n" or unicodedata.category(ch) != "Cc"))
            return
        self.chip_count += 1
        chip = self._fresh_chip()
        self.chips[chip], self.chip_numbers[chip] = text, self.chip_count
        at = self.snap(self.cursor)
        self.draft, self.cursor = self.draft[:at] + chip + self.draft[at:], at + 1
        self.menu_index, self.menu_closed, self.history_pos = 0, False, None

    def attach(self, job, name):
        ""
        if self.busy():
            return
        if len(self.images) + self.attaching >= store.MAX_ATTACHMENTS:
            self.note(f"A message holds up to {store.MAX_ATTACHMENTS} images", "error")
            return
        self.attaching += 1
        if self.writer:
            self.writer.submit("attach", job)
            return
        try:
            self.attached(job(), None)
        except (ValueError, OSError) as error:
            self.attached(None, error)

    def attached(self, ref, error):
        self.attaching = max(0, self.attaching - 1)
        if error:
            self.note(f"Not attached: {error}", "error")
        elif len(self.images) < store.MAX_ATTACHMENTS:
            self.images = [*self.images, ref]
            self.interacted = True

    def image_row(self, width):
        ""
        if not self.images and not self.attaching:
            return None
        names = [f"▣ image {n} · {ref['width']}×{ref['height']}" for n, ref in enumerate(self.images, 1)]
        if self.attaching:
            names.append("▣ attaching…")
        return fit("   ".join(names) + ("   · Backspace at the start removes the last" if self.images else ""),
                   width - 2)

    def _fresh_chip(self, avoid=""):
        ""
        code = CHIP_FIRST + self.chip_count
        while chr(code) in self.draft or chr(code) in avoid or chr(code) in self.chips:
            code += 1
        return chr(code)

    def chip_label(self, chip):
        text = self.chips[chip]
        lines = text.count("\n") + 1
        number = self.chip_numbers.get(chip, ord(chip) - CHIP_FIRST)
        return f"[Pasted text #{number} · {lines} lines]" if lines > 1 else f"[Pasted text #{number} · {len(text)} chars]"

    def expand(self, text):
        ""
        return "".join(self.chips.get(ch, ch) for ch in text) if self.chips else text

    def chip_spans(self):
        return [(index, index + 1) for index, ch in enumerate(self.draft) if ch in self.chips]

    def snap(self, position, forward=True):
        ""
        for start, end in self.chip_spans():
            if start < position < end:
                return end if forward else start
        bounds = clusters(self.draft, self.chips)
        if position in bounds:
            return position
        if forward:
            return next((b for b in bounds if b > position), len(self.draft))
        return max((b for b in bounds if b < position), default=0)

    def _step(self, position, forward):
        ""
        bounds = clusters(self.draft, self.chips)
        if forward:
            return next((b for b in bounds if b > position), len(self.draft))
        return max((b for b in bounds if b < position), default=0)

    def cut(self, start, end):
        ""
        self.history_pos = None
        if self.busy():
            return
        for chip_start, chip_end in self.chip_spans():
            if chip_start < end and start < chip_end:
                start, end = min(start, chip_start), max(end, chip_end)
        self.draft = self.draft[:start] + self.draft[end:]
        self.cursor = self.snap(start, forward=False)
        self.chips = {chip: text for chip, text in self.chips.items() if chip in self.draft}
        self.menu_index, self.menu_closed = 0, False

    def busy(self):
        ""
        return bool(self.sending)

    def insert(self, text):
        if self.busy():
            return
        self.menu_index, self.menu_closed = 0, False
        self.cursor = self.snap(self.cursor)
        for chip in [chip for chip in self.chips if chip in text]:
            fresh = self._fresh_chip(avoid=text)
            self.draft = self.draft.replace(chip, fresh)
            self.chips[fresh] = self.chips.pop(chip)
            self.chip_numbers[fresh] = self.chip_numbers.pop(chip, ord(chip) - CHIP_FIRST)
        self.draft = self.draft[:self.cursor] + text + self.draft[self.cursor:]
        self.cursor = self.snap(self.cursor + len(text))
        self.history_pos = None

    def newline(self):
        ""
        if self.busy():
            return
        if self._answer_newline():
            return
        found = LIST_ITEM.match(self.draft, self._line_bounds()[0])
        if not found or self.cursor < found.end():
            self.insert("\n")
            return
        start, end = self._line_bounds()
        above = self.draft.rfind("\n", 0, start - 1) + 1 if start else None
        listed = above is not None and LIST_ITEM.match(self.draft[above:start - 1])
        if self.cursor == end and not self.draft[found.end():end].strip() and listed:
            self.cut(found.start(), end)
            return
        indent, number, style, bullet = found.groups()
        self.insert("\n" + indent + (f"{int(number) + 1}{style}" if number else bullet) + " ")

    def _answer_newline(self):
        ""
        start, end = self._line_bounds()
        if self.cursor != end:
            return False
        run = answer_run(self.draft[:start].split("\n")[:-1])
        follows = lambda number: run and run + 1 == number
        line = self.draft[start:end]
        found = ANSWER.match(line)
        if found and (found.group(2) == "1" or follows(int(found.group(2))) or line.rstrip() == found.group(0)):
            self.insert("\n" + found.group(1) + str(int(found.group(2)) + 1))
            return True
        lone = re.fullmatch(r"[ \t]*(\d{1,2})", line)
        if lone and follows(int(lone.group(1))):
            self.cut(start, end)
            return True
        return False

    def word_left(self):
        while self.cursor and self.draft[self.cursor - 1].isspace():
            self.cursor -= 1
        while self.cursor and not self.draft[self.cursor - 1].isspace():
            self.cursor -= 1

    def word_right(self):
        size = len(self.draft)
        while self.cursor < size and self.draft[self.cursor].isspace():
            self.cursor += 1
        while self.cursor < size and not self.draft[self.cursor].isspace():
            self.cursor += 1

    def delete_word(self):
        end = self.cursor
        self.word_left()
        self.cut(self.cursor, end)

    def menu(self):
        ""
        if (self.menu_closed or not self.draft.startswith("/") or self.draft.startswith("//")
                or "\n" in self.draft or "\r" in self.draft
                or self.history_pos is not None):
            return []
        command, *rest = self.draft.split(maxsplit=1)
        query = command.casefold()
        if self.draft != command:
            return self._argument_menu(query, rest[0].strip() if rest else "")
        names = [name for name in COMMANDS if name.startswith(query)]
        if not names:
            return [MenuChoice(name, f"{name} {hint}".rstrip(), description, False)
                    for name, (hint, description) in COMMAND_HELP.items()
                    if query[1:] in description.casefold()]
        choices = []
        for name in names:
            hint, description = COMMAND_HELP[name]


            default = hint.startswith("[") and name == query
            repeat_find = name == "/find" and self.found
            choices.append(MenuChoice(name, f"{name} {hint}".rstrip(), description,
                                      not hint or default or bool(repeat_find)))
        return choices

    def _argument_menu(self, command, partial):
        if command == "/release":
            available = [(path, "release your claim") for path, owner in sorted(self.claims.items())
                         if owner == store.USER and not path.startswith("task:")]
        elif command in ("/join", "/leave"):
            available = [(name, f"{name.capitalize()}'s session") for name in store.AGENTS]
            partial = partial.casefold()
        else:
            available = ARGUMENT_CHOICES.get(command, ())
            partial = partial.casefold()
        choices = []
        for argument, description in available:
            if argument.startswith(partial):
                draft = f"{command} {argument}"
                choices.append(MenuChoice(draft, clean(draft), description, partial == argument))
        return choices

    def menu_pick(self, run):
        ""
        if self.busy():
            return True
        options = self.menu()
        choice = options[min(self.menu_index, len(options) - 1)]
        self.history_pos = None
        if run and choice.runnable:
            self.draft, self.cursor = choice.draft, len(choice.draft)
            return self.submit(choice.draft)
        argument = " " in choice.draft
        self.draft = choice.draft if argument else choice.draft + " "
        self.cursor, self.menu_index, self.menu_closed = len(self.draft), 0, argument
        if choice.draft == "/reply" and not run:
            self.pick_reply()
        return True

    def pick_reply(self):
        ""
        targets = [message for message in reversed(self.messages)
                   if message["kind"] == "msg" and message["sender"] != store.USER and self.addressed_to_me(message)]
        if not targets:
            self.note("Nothing mentions or answers you yet")
            return
        shown = REPLY_DRAFT.fullmatch(self.draft)
        current = int(shown.group(1)) if shown and shown.group(1) else None
        numbers = [message["id"] for message in targets]
        target = targets[(numbers.index(current) + 1) % len(targets)] if current in numbers else targets[0]
        self.draft = f"/reply #{target['id']}\n"
        self.cursor = len(self.draft)
        self.note(f"#{target['id']} {target['sender']}: {' '.join(REPLY.sub('', clean(target['text'])).split())}", "quote", sticky=True)

    def open_link(self, target):
        ""
        from agi.ui.render import safe_target
        path, refused = safe_target(target)
        if refused:
            self.note(f"Not opened: {refused}", "error")
            return
        command = link_command(path)
        try:
            child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as error:
            self.note(f"Not opened: {error.strerror or error}", "error")
            return



        if os.path.basename(command[0]) != "explorer.exe":
            name = os.path.basename(command[0])

            def watch():
                try:
                    return child.wait(timeout=2) != 0
                except subprocess.TimeoutExpired:
                    return False

            self.in_background(watch, lambda failed: failed is True
                               and self.note(f"Not opened: {name} couldn't open it", "error"))
        site = urllib.parse.urlsplit(path).hostname if re.match(r"https?://", path) else None
        self.note(f"Opening {site or os.path.basename(path.rstrip('/')) or path}")

    def start_reply(self, message_id):
        ""
        if self.busy():
            return
        typed = REPLY_DRAFT.sub("", self.draft, count=1) if self.draft.startswith("/reply") else self.draft
        self.draft = f"/reply #{message_id}\n" + typed.lstrip()
        self.cursor, self.history_pos = len(self.draft), None
        target = self.by_id.get(message_id)
        if target:
            self.note(f"#{message_id} {target['sender']}: {' '.join(REPLY.sub('', clean(target['text'])).split())}", "quote", sticky=True)

    def set_highlight(self, words):
        if words != self.highlight:
            self.highlight = words
            self.cache.clear()

    def enter_rail(self):
        ""
        self.show_board()
        tasks = self.rail_tasks()
        if tasks:
            self.rail_focus = tasks[0][0]["id"]
            self.notes = self.notes + [("↑ ↓ choose a task in the rail · Enter opens it · Esc back to typing", "dim",
                                        UNTIL_KEY)]

    def leave_rail(self):
        self.rail_focus = None
        self.notes = []


    def ask(self, question, yes, no=None, keep=False, *, keep_draft=False, action="Yes", danger=False, still=None,
            cancel="Cancel"):
        ""
        self.confirming = (yes, no, keep_draft)
        self.confirm_labels, self.confirm_focus = (cancel, action), (0 if danger else 1)
        self.confirm_still = still
        self.confirm_scroll, self.confirm_seen = 0, None
        self.confirm_warning = None
        rows = [(question, "user", None), (self.confirm_row(), "buttons", None)]
        self.notes = self.notes + rows if keep else rows

    def confirm_row(self):
        ""
        return "   ".join(f"▸ {label} ◂" if at == self.confirm_focus else f"  {label}  "
                          for at, label in enumerate(self.confirm_labels))

    def answer(self, yes):
        if yes and getattr(self, "confirm_seen", True) is False:
            self.confirm_warning = "↓ read it all first"
            return
        action = self.confirming[0 if yes else 1]
        still, self.confirm_still = getattr(self, "confirm_still", None), None
        self.confirming = None
        self.notes = []
        if yes and still is not None and not still():
            self.note("That changed while you were asked, so nothing was done · ask again to see it now", "error")
            return
        if action:
            action()

    def linked_rows(self):
        ""
        from agi.ui.render import Renderer
        rows = []
        for index, (text, _, _) in enumerate(self.notes):
            if index < self.pick_from:
                continue
            if index in self.row_actions:
                rows.append((index, "action", index))
                continue
            spots = Renderer.note_links(text, 0)
            if spots:
                rows.append((index, spots[0][2], spots[0][3]))
        return rows

    def here(self):
        return (self.view, self.row_owners[0] if self.scroll and getattr(self, "row_owners", None) else None)

    def keep_place(self):
        ""
        here, self.command_place = self.command_place or self.here(), None
        if not self.jumped_from or self.jumped_from[-1] != here:
            self.jumped_from = (self.jumped_from + [here])[-20:]

    def start_pick(self, first=0):
        ""
        self.pick_from = first
        rows = self.linked_rows()
        self.pick = rows[0][0] if rows else None

    def pick_key(self, key):
        ""
        rows = self.linked_rows()
        indexes = [index for index, _, _ in rows]
        if self.draft or self.pick not in indexes:
            return False
        if key in (curses.KEY_UP, curses.KEY_DOWN):
            here = indexes.index(self.pick)
            self.pick = indexes[max(0, min(len(indexes) - 1, here + (1 if key == curses.KEY_DOWN else -1)))]
            return True
        if key in ("\r", curses.KEY_ENTER):
            _, kind, number = rows[indexes.index(self.pick)]
            if kind == "action":
                self.row_actions[number]()
            elif kind == "todo":
                self.open_todo(number)
            else:
                back = list(self.jumped_from)
                self.go_to(number)
                self.jumped_from = back
            return True
        return False






    PREFERENCES = ("sound", "notifications", "mouse", "keep_agents_working", "idle_reminder")

    def settings_now(self):
        ""
        try:
            saved = ui_state.user_settings()
        except (OSError, ValueError):
            saved = {"notifications": self.notify_on, "mouse": self.mouse, "keep_agents_working": None,
                     "idle_reminder": None}
        try:
            login = startup.status()["enabled"]
        except (OSError, ValueError):
            login = None
        return dict(saved, sound=sound.mode(), posting=(self.guard or {}).get("mode") or "normal", startup=login)

    @staticmethod
    def setting_choices(name):
        if name == "sound":
            return list(sound.MODES)
        if name == "posting":
            return ["normal", "wait", "paused"]
        return [True, False]

    @staticmethod
    def setting_word(name, value):
        if value is None:
            return "can't tell"
        if name == "mouse" and value is False:
            return "off (select text normally)"
        return value if isinstance(value, str) else ("on" if value else "off")

    def show_settings(self, chosen=None):
        now = self.settings_now()
        pending = getattr(self, "settings_pending", None)
        if pending is None or chosen is None:
            pending = self.settings_pending = {}
        for name in list(pending):
            if pending[name] == now.get(name):
                del pending[name]
        labels = {"sound": "Sound when you're mentioned", "notifications": "Desktop notifications",
                  "mouse": "Mouse scrolls the chat", "posting": "Agents' posting",
                  "keep_agents_working": "Agents keep going until a marked request is done",
                  "idle_reminder": "Remind an idle agent of its next to-do", "startup": "Start at login"}
        rows = []
        for name in ("sound", "notifications", "mouse", "posting", "keep_agents_working", "idle_reminder",
                     "startup"):
            word = self.setting_word(name, now.get(name))
            if name in pending:
                word += f" → {self.setting_word(name, pending[name])}"
            rows.append(panel_state.Row(f"{labels[name]}\t{word}", "user" if name in pending else "dim", name,
                                        self.settings_enter))
        rows.append(panel_state.Row(f"Chat folder\t{str(store.DATA_DIR).replace(os.path.expanduser('~'), '~', 1)}",
                                    "dim"))
        panel = getattr(self, "panel_state", None)
        if panel is None or panel.kind != "settings":
            panel = self.panel_state = panel_state.Panel("settings", "Settings", rows)
            panel.choose_first()
        else:
            panel.rows = rows
        if chosen is not None and chosen in panel.choices():
            panel.chosen = chosen
        def enter():
            if panel.chosen in ("posting", "startup"):
                return "Enter asks" if panel.chosen in pending else "←→ first"
            count = sum(1 for name in self.PREFERENCES if name in pending)
            return f"Enter saves {count} change{'s' * (count != 1)}" if count else "Enter saves"
        panel.actions = [panel_state.Action("Esc closes", (), None, 0),
                         panel_state.Action(enter, ("\r", curses.KEY_ENTER), self.settings_enter, 1),
                         panel_state.Action("←→ change", (curses.KEY_LEFT,), lambda name: self.stage_setting(name, -1), 2),
                         panel_state.Action("", (curses.KEY_RIGHT,), lambda name: self.stage_setting(name, 1), 2),
                         panel_state.Action("↑↓ choose", (), None, 2)]
        self.sync_panel()

    def settings_changed(self):
        self.show_settings((getattr(self, "panel_state", None) or panel_state.Panel("", "", [])).chosen)

    def stage_setting(self, name, step):
        ""
        if name is None:
            return
        now = self.settings_now()
        choices = self.setting_choices(name)
        current = self.settings_pending.get(name, now.get(name))
        here = choices.index(current) if current in choices else 0
        value = choices[(here + step) % len(choices)]
        started = getattr(self, "settings_from", None)
        if started is None:
            started = self.settings_from = {}
        if value == now.get(name):
            self.settings_pending.pop(name, None)
            started.pop(name, None)
        else:
            self.settings_pending[name] = value
            started.setdefault(name, now.get(name))
        self.show_settings(name)

    def settings_enter(self, name):
        ""
        pending = getattr(self, "settings_pending", {})
        if name == "posting":
            value = pending.get("posting")
            if value is None:
                self.panel_state.note = "←→ choose the posting mode first"
                return
            command = {"normal": ("/mode", "normal"), "wait": ("/mode", "wait"), "paused": ("/pause", "")}[value]
            def apply():
                pending.pop("posting", None)
                self.set_mode(*command)
                self.show_settings("posting")
            self.ask(f"Set the agents' posting to {value}?", apply, lambda: self.show_settings("posting"),
                     action=f"Set {value}", danger=value == "paused")
            return
        if name == "startup":
            value = pending.get("startup")
            if value is None:
                self.panel_state.note = "←→ choose on or off first"
                return
            def turn():
                try:
                    (startup.enable if value else startup.disable)()
                    pending.pop("startup", None)
                    said = f"Start at login is {'on' if value else 'off'}"
                except (OSError, ValueError) as error:
                    said = f"Start at login not changed: {error} · it's as it was"
                self.show_settings("startup")
                self.panel_state.note = said
                self.sync_panel()
            self.ask(f"Turn start at login {'on' if value else 'off'}?", turn, lambda: self.show_settings("startup"),
                     action=f"Turn {'on' if value else 'off'}", danger=True)
            return
        self.save_settings()

    def save_settings(self):
        ""
        pending = getattr(self, "settings_pending", {})
        started = getattr(self, "settings_from", None) or {}
        saved, failed = [], []
        switches = {name: pending[name] for name in self.PREFERENCES if name in pending and name != "sound"}
        if switches:
            try:
                now = self.off_thread(ui_state.set_user_settings, switches, {name: started.get(name) for name in switches})
                if "mouse" in switches:
                    self.set_mouse(now["mouse"])
                if "notifications" in switches:
                    self.notify_on = now["notifications"]
                saved += list(switches)
            except ui_state.SettingsChanged as changed:
                failed += [f"{name} changed elsewhere to {self.setting_word(name, value)}, choose again"
                           for name, value in changed.now.items()]
                for name in changed.now:
                    pending.pop(name, None)
                    started.pop(name, None)
            except (OSError, ValueError) as error:
                failed.append(f"not saved: {error}")
            else:
                for name in switches:
                    pending.pop(name, None)
                    started.pop(name, None)
        if "sound" in pending:
            try:
                self.off_thread(sound.set_mode_if, started.get("sound"), pending["sound"])
                saved.append("sound")
            except (OSError, ValueError) as error:
                failed.append(f"sound {error}, choose again" if "elsewhere" in str(error) else f"sound: {error}")
            pending.pop("sound", None)
            started.pop("sound", None)
        chosen = self.panel_state.chosen if getattr(self, "panel_state", None) else None
        self.show_settings(chosen)
        if failed:
            self.panel_state.note = "; ".join(failed) + (f" · saved {len(saved)}" if saved else "")
        elif saved:
            self.panel_state.note = f"Saved {len(saved)} change{'s' * (len(saved) != 1)}"
        else:
            self.panel_state.note = "Nothing to save · ←→ change a setting first"
        self.sync_panel()

    def startup_row(self):
        ""
        try:
            state = startup.status()
        except (OSError, ValueError) as error:
            return f"Start at login: can't tell ({error})"
        return f"Start at login: {'on' if state['enabled'] else 'off'}"

    def off_thread(self, function, *args, **kwargs):
        ""
        if not self.background_reads:
            return function(*args, **kwargs)
        outcome, finished = [], threading.Event()

        def run():
            try:
                outcome.append((True, function(*args, **kwargs)))
            except Exception as error:
                outcome.append((False, error))
            finished.set()
        threading.Thread(target=run, daemon=True).start()
        if not self.reads:
            self.read_since = time.monotonic()
        self.reads += 1
        try:
            drawn, hinted = 0.0, False
            while not finished.wait(0.03):
                self.read_keys()
                for index in range(len(self.pending) - 1, self.handling, -1):
                    if self.pending[index] != "\x03":
                        continue
                    del self.pending[index]
                    if time.time() - self.ctrl_c_at < QUIT_WINDOW:
                        raise QuitWhileWaiting()
                    self.ctrl_c_at = time.time()
                    drawn, hinted = 0.0, True
                if (hinted or self.waiting_for_drive()) and time.monotonic() - drawn > 0.25:
                    drawn = time.monotonic()
                    self.draw()
        finally:
            self.reads -= 1
        ok, value = outcome[0]
        if not ok:
            raise value
        return value

    def in_background(self, work, then):
        def run():
            try:
                result = work()
            except Exception as error:
                result = error

            with BACKGROUND_LOCK:
                self.background = (self.background or []) + [(then, result)]
            if self.background_wake is not None:
                try:
                    os.write(self.background_wake, b"b")
                except OSError:
                    pass
        threading.Thread(target=run, daemon=True).start()

    def take_background(self):
        ""
        with BACKGROUND_LOCK:
            finished, self.background = self.background, None
        if not finished:
            return False
        for then, result in finished:
            then(result)
        return True

    def update_check(self):
        self.note("Checking for a newer AGI…", sticky=True)
        self.in_background(installation.check_update, self.update_found)

    def update_found(self, offer):
        if isinstance(offer, Exception):
            self.note(f"Couldn't check for an update: {offer}", "error", sticky=True)
            return
        if offer is None:
            self.note(f"AGI {__version__} is the newest release.")
            return
        lines = [line for line in installation.update_notes(offer).splitlines() if line.strip()][:12]
        self.notes = ([(f"AGI {offer.version} is out · what's new:", "key", UNTIL_KEY)]
                      + [("  " + line, "dim", UNTIL_KEY) for line in lines])
        self.ask(f"Install AGI {offer.version}? Your chat stays as it is", lambda: self.update_apply(offer), keep=True,
                 action="Install")

    def update_apply(self, offer):
        self.note(f"Installing AGI {offer.version}: download, check, switch…", sticky=True)
        self.in_background(lambda: installation.apply_update(offer), lambda result: self.update_done(offer, result))

    def update_done(self, offer, launcher):
        if isinstance(launcher, Exception):
            self.note(f"Not installed: {launcher} · AGI {__version__} stays as it was", "error", sticky=True)
            return
        self.ask(f"AGI {offer.version} is installed. Restart now? Your draft and your place stay",
                 lambda: self.restart_into(launcher), keep_draft=True, action="Restart now")

    def restart_into(self, launcher):
        ""
        self.restart_with = str(launcher)
        self.running = False

    def backup_saved(self, path):
        if isinstance(path, Exception):
            self.note(f"Backup not saved: {path}", "error", sticky=True)
            return
        folder = os.path.dirname(str(path)).replace(os.path.expanduser("~"), "~", 1)
        self.note(f"Backup saved · {os.path.basename(str(path))} · in {folder}", sticky=True)

    def start_todo_add(self):
        ""
        if self.todo_focus is not None:
            self.leave_todo()
        kept = (self.draft.strip() or self.images) and not self.draft.startswith("/todo add")
        if kept:
            self.kept_draft = (self.draft, dict(self.chips), list(self.images))
            self.chips, self.images = {}, []
        self.draft, self.cursor = "/todo add ", len("/todo add ")
        if kept:
            self.note("Your message is kept · it comes back after the to-do")

    def start_todo_done(self, todo):
        ""
        self.todo_done_revision = (todo["id"], todo["revision"])
        number = todo["id"]
        self.leave_todo()
        kept = (self.draft.strip() or self.images) and not self.draft.startswith("/todo ")
        if kept:
            self.kept_draft = (self.draft, dict(self.chips), list(self.images))
            self.chips, self.images = {}, []
        self.draft = f"/todo done T{number} "
        self.cursor = len(self.draft)
        self.note("Say what came of it, then Enter" + (" · your message is kept" if kept else ""))

    def finish_todo(self, text):
        ""
        number, _, result = text.partition(" ")
        number = number.removeprefix("T").removeprefix("t")
        if not number.isascii() or not number.isdigit() or not result.strip():
            self.note("Usage: /todo done T12 what came of it", "error")
            return False
        number = int(number)
        known = {todo["id"]: todo for todo in self.todo_all or ()}
        kept = getattr(self, "todo_done_revision", None)
        revision = kept[1] if kept and kept[0] == number else known.get(number, {}).get("revision")
        if revision is None:
            self.note(f"T{number} isn't an open to-do here", "error")
            return False
        try:
            self.off_thread(store.complete_todo, store.USER, number, revision, " ".join(result.split()))
        except (OSError, ValueError) as error:
            self.note(f"T{number} not closed: {error}", "error")
            return False
        self.todo_done_revision = None
        self.note(f"T{number} is done")
        self.request_status()
        self.restore_after_submit = True
        return True

    def add_own_todo(self, text):
        ""
        if not text:
            self.note("Usage: /todo add what [when] · e.g. /todo add check the release tomorrow 9:00", "error")
            return False
        try:
            title, due = when.parse(text)
        except ValueError as error:
            self.note(f"{error} · e.g. 30m · 2h · tomorrow 9:00 · fri 17:00 · 2026-11-25", "error")
            return False

        name, separator, details = title.partition(" | ")
        if separator:
            title = details.strip()
            if not title:
                self.note("Add a description after the name", "error")
                return False
        else:
            printable = "".join(char for char in title if char.isprintable())
            words = textwrap.wrap(printable, width=todo_state.NAME_LIMIT, break_long_words=False,
                                  break_on_hyphens=False)
            name = words[0][:todo_state.NAME_LIMIT] if words else "Personal to-do"
        try:
            name = todo_state.short_name(name)
        except ValueError as error:
            self.note(f"{error} · use name | details, then the due time", "error")
            return False

        def save():
            try:
                todo = self.off_thread(store.add_personal_todo, title, name=name, due_at=due.timestamp() if due else None)
            except (OSError, ValueError) as error:
                self.note(f"To-do not added: {error}", "error")
                return
            self.note(f"Added T{todo['id']} for you" + (f" · due {when.say(due)}" if due else "") + " · /todo lists it")
            self.request_status()

        def then(action):
            def run():
                if action:
                    action()
                self.restore_kept_draft()
            return run

        self.ask(f"Add “{title}” for you?", then(save), then(None), action="Add it")
        schedule = f"due {when.say(due)}" if due else "no due time"
        self.notes.insert(0, (f"{schedule} · {title}", "user", None))
        return True

    def restore_kept_draft(self):
        ""
        if self.kept_draft and not self.draft.strip() and not self.images:
            (self.draft, self.chips, self.images), self.kept_draft = self.kept_draft, None
            self.cursor = len(self.draft)

    def membership_command(self, command, agent):
        if agent not in store.AGENTS:
            choices = " · ".join(f"{command} {name}" for name in store.AGENTS)
            self.note(f"Usage: {choices}", "error")
            return False
        name = agent.capitalize()
        if agent not in START_LINE:
            from agi import on_demand

            participant = on_demand.Participant(agent)
            action = participant.resume if command == "/join" else participant.stop
            done = f"{name} rejoined the saved session" if command == "/join" else f"{name} left · its claims stay"
            return self.membership_step(lambda _agent: action(), agent, done)
        try:
            state = membership.status(agent)
        except ValueError as error:
            self.note(f"{name}: {error}", "error")
            return False
        resume = membership.resume if agent == "claude" else codex_resume
        if command == "/leave":
            self.membership_step(membership.leave, agent,
                                 f"{name} left · its claims stay · /join {agent} brings it back")
            return True
        pending = state.get("pending") if state.get("pending_reachable") else None
        if pending:
            self.ask(f"Another {name} session asked to join: move {name} there? The current one stops getting messages",
                     lambda: self.membership_step(functools.partial(resume, session=pending), agent,
                                                  f"{name} moved to the new session"),
                     lambda: self.membership_step(functools.partial(membership.decline, session=pending), agent,
                                                  f"{name} stays in its session"), action=f"Move {name}", danger=True)
            return True
        if not state.get("session") or (agent == "claude" and not state.get("reachable")):

            self.note(f"No {name} session is connected · {START_LINE[agent]}", "error", sticky=True)
            return False
        return self.membership_step(resume, agent, f"{name} joined · messages reach it again")

    def membership_step(self, step, agent, done):
        try:
            self.off_thread(step, agent)
        except (ValueError, OSError) as error:
            self.note(f"{agent.capitalize()}: {error}", "error")
            return False
        self.note(done)
        self.request_status()
        return True

    def unclaim(self, argument):
        number = argument.lstrip("#")
        if not number.isdigit():
            self.note("Usage: /unclaim #N · takes an agent's claim off request N", "error")
            return False
        try:
            claim = self.off_thread(store.task_claim, int(number))
        except ValueError as error:
            self.note(str(error), "error")
            return False
        if not claim:
            self.note(f"Nobody holds #{number}", "error")
            return False
        doing = f" (doing: {claim['doing']})" if claim.get("doing") else ""
        self.ask(f"Take #{number} from {claim['owner']}{doing}? It goes back to open",
                 lambda: self.release_claim(int(number), claim), action=f"Take #{number}", danger=True,
                 still=lambda: self.off_thread(store.task_claim, int(number)) == claim)
        return True

    def remove(self, argument):
        ""
        number = argument.strip().lstrip("#")
        if not number.isdigit() or int(number) < 1:
            self.note("Usage: /remove #N · removes message N for good", "error")
            return False
        found = self.off_thread(store.read_messages, int(number) - 1, limit=1)
        message = found[0] if found and found[0]["id"] == int(number) else None
        if message is None or message["kind"] != "msg" or message["sender"] not in (store.USER, *store.AGENTS):
            self.note(f"#{number} isn't a message you or an agent posted", "error")
            return False
        if message.get("removed"):
            self.note(f"#{number} is already removed", "error")
            return False
        words = " ".join(clean(message["text"]).split())
        pictures = len(message.get("attachments") or ())
        what = f"{message['sender']}: {words[:60]}{'…' if len(words) > 60 else ''}" + \
            (f" (+{pictures} picture{'s' if pictures > 1 else ''})" if pictures else "")
        self.ask(f"Remove #{number} for good? {what}", lambda: self.remove_now(int(number)),
                 action=f"Remove #{number}", danger=True,
                 still=lambda: [m["text"] for m in self.off_thread(store.read_messages, int(number) - 1, 1)][:1]
                 == [message["text"]])
        return True

    def remove_now(self, number):
        try:
            self.off_thread(store.remove_message, number)
        except (ValueError, OSError) as error:
            if "incomplete" in str(error):
                self.note(f"#{number} removal didn't finish: {error} · AGI finishes it when it next starts", "error")
            else:
                self.note(f"#{number} not removed: {error}", "error")
            return
        self.notes = [(f"Removed #{number}: its words and any pictures only it used are gone from the chat files; "
                       "the next backup won't have it · checking older backups…", "dim", UNTIL_KEY)]
        self.request_status()

        self.in_background(lambda: self.older_copies(number), lambda notes: self.copies_found(number, notes))

    @staticmethod
    def older_copies(number):
        from agi import backup
        notes = []
        try:
            copies = backup.message_removal_copies(number)
        except (ValueError, OSError) as error:
            return [(f"Couldn't check older backups: {error}", "error", UNTIL_KEY)]
        if copies.get("matches"):
            names = ", ".join(os.path.basename(path) for path in copies["matches"][:4])
            more = f" +{len(copies['matches']) - 4}" if len(copies["matches"]) > 4 else ""
            notes.append((f"Still in older backups: {names}{more} · left as they are", "dim", UNTIL_KEY))
        if copies.get("unreadable"):
            notes.append((f"Couldn't read {len(copies['unreadable'])} older backup(s) to check", "error", UNTIL_KEY))
        return notes

    def copies_found(self, number, notes):
        if isinstance(notes, Exception):
            notes = [(f"Couldn't check older backups: {notes}", "error", UNTIL_KEY)]
        head = [(f"Removed #{number}: its words and any pictures only it used are gone from the chat files; the "
                 "next backup won't have it", "dim", UNTIL_KEY)]
        tail = [("Not reachable from here: Claude's and Codex's own logs (ask them to scrub theirs) and anything "
                 "already sent to a provider", "dim", UNTIL_KEY)]
        self.notes = head + notes + tail

    SECRET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

    def secret_entry(self, argument):
        ""
        words = argument.split()
        try:
            if not words:
                names = secrets.names()
                self.note("Saved secrets: " + (", ".join(names) if names else "none") + " · /secret NAME adds one")
                return True
            if len(words) == 2 and words[1] == "--forget" and self.SECRET_NAME.fullmatch(words[0]):
                secrets.forget(words[0])
                self.note(f"Removed {words[0]} from your keyring")
                return True
        except (ValueError, OSError) as error:
            self.note(f"Keyring: {error}", "error")
            return False
        if len(words) != 1 or not self.SECRET_NAME.fullmatch(words[0]):
            self.note("Usage: /secret NAME (letters, digits, . _ -) · /secret lists · /secret NAME --forget", "error")
            return False
        self.secret = {"name": words[0], "value": ""}
        self.notes = [("Type it: saved to your login keyring, never posted · Enter saves · Esc cancels", "key", None)]
        return True

    def secret_key(self, key):
        if key == curses.KEY_MOUSE:
            if self.mouse_events:
                self.mouse_events.popleft()
            return True
        if key in ("\x1b", "\x03"):
            self.secret, self.notes = None, []
            self.note("Not saved")
        elif key in ("\r", "\n", curses.KEY_ENTER):
            name, value = self.secret["name"], self.secret["value"]
            self.secret = None
            if not value:
                self.note("Not saved: nothing typed")
                return True
            try:
                secrets.store(name, value)
            except (ValueError, OSError) as error:
                self.note(f"Not saved: {error}", "error")
                return True
            self.notes = []
            self.note(f"Saved {name} to your login keyring")
        elif key in (curses.KEY_BACKSPACE, "\x7f", "\x08"):
            self.secret["value"] = self.secret["value"][:-1]
        elif isinstance(key, str) and key.isprintable():
            self.secret["value"] += key
        return True

    def release_claim(self, number, claim):
        try:
            self.off_thread(store.release_task_claim, number, claim["claim_id"])
        except (ValueError, OSError, store.ClaimConflict) as error:
            self.note(f"#{number} not released: {error}", "error")
            return
        self.note(f"#{number} released from {claim['owner']}")
        self.request_status()

    def escape(self):
        now = time.time()
        if self.secret is not None:
            return self.secret_key("\x1b")
        if self.confirming:
            self.answer(False)
            return
        back = getattr(self, "panel_back", None)
        if back is not None and self.notes == getattr(self, "task_detail_notes", None):
            self.panel_state, self.panel_back = back, None
            self.show_board("tasks", fresh=False)
            return
        self.panel_back = None
        panel = getattr(self, "panel_state", None)
        staged = getattr(self, "settings_pending", None)
        if (panel is not None and panel.kind == "settings" and staged and self.notes == getattr(self, "panel_notes", None)):
            count = len(staged)
            def drop():
                staged.clear()
                self.notes, self.panel_state = [], None
            self.ask(f"Drop {count} unsaved change{'s' * (count != 1)} to Settings?", drop,
                     lambda: self.show_settings(panel.chosen), action="Drop them", danger=True, cancel="Keep editing")
            return
        notes = getattr(self, "notes", ())
        if notes and notes[0][2] is UNTIL_KEY and not self.draft:
            self.interacted = False
        if self.selection:
            self.selection = self.press = None
            return
        if self.todo_open is not None:
            self.todo_open, self.todo_scroll = None, 0
            return
        if self.todo_open is None and getattr(self, "todo_filter", None) is not None:
            self.todo_filter = None
            return
        if self.todo_focus is not None:
            self.leave_todo()
            return
        if self.rail_focus is not None:
            self.leave_rail()
            return
        self.set_highlight(None)
        self.rail_open = None
        if self.help:
            self.help = False
            if self.asked and self.draft == "?":
                self.cut(0, 1)
            self.asked = False
        elif self.menu():
            self.menu_closed = True
        elif self.view is not None or self.scroll:
            self.jump_to_latest()
        elif (self.draft or self.images) and now - self.esc_at < QUIT_WINDOW and not self.busy():
            self.stash, self.stash_chips = self.draft, dict(self.chips)
            self.stash_images, self.images = self.images, []
            cancelled = self.draft.startswith("/todo done ")
            self.draft, self.cursor, self.chips = "", 0, {}
            self.note("Draft cleared · ↑ brings it back")
            if cancelled:
                self.todo_done_revision = None
                self.restore_kept_draft()
            self.esc_at = 0
            return
        if getattr(self, "whatsnew", None) and not self.notes:
            self.acknowledge_release()
        self.notes = []
        self.esc_at = now

    def jump_to_latest(self):
        ""
        self.view, self.scroll, self.unseen = None, 0, {}
        self.nav += 1

    def _line_bounds(self):
        start = self.draft.rfind("\n", 0, self.cursor) + 1
        end = self.draft.find("\n", self.cursor)
        return start, len(self.draft) if end < 0 else end

    def vertical(self, step):
        ""
        width = self.chat_width()
        rows, starts, (row, column) = self._composer_layout(width)
        target = row + step
        if not 0 <= target < len(rows):
            if not self.draft or (self.history_pos is not None and not self.saved_draft[0]):
                self.recall(step)
            else:
                self.cursor = 0 if step < 0 else len(self.draft)
            return
        offset, used = starts[target], 0
        for ch in rows[target]:
            size = self._cells(ch, width)
            if used + size > column:
                break
            used += size
            offset += 1
        wrapped = target + 1 < len(starts) and starts[target + 1] == starts[target] + len(rows[target])
        if wrapped and offset == starts[target + 1] and rows[target]:
            offset -= 1

        self.cursor = self.snap(offset, forward=step > 0)

    def recall(self, step):
        if self.busy():
            return
        if not self.history and not self.stash:
            return

        entries = [(text, {}, []) for text in self.history]
        if (self.stash or self.stash_images) and self.stash not in self.history[-1:]:
            entries.append((self.stash, self.stash_chips, self.stash_images))
        if self.history_pos is None:
            if step > 0:
                return
            self.saved_draft = (self.draft, dict(self.chips), list(self.images))
            self.history_pos = len(entries)
        self.history_pos += step
        if self.history_pos >= len(entries):
            self.history_pos = None
            self.draft, chips, images = self.saved_draft
        else:
            self.history_pos = max(0, self.history_pos)
            self.draft, chips, images = entries[self.history_pos]
        self.chips, self.images = dict(chips), list(images)
        self.cursor = len(self.draft)

    def complete(self):
        ""
        if self.busy():
            return True
        if self.cursor == len(self.draft) and REPLY_DRAFT.fullmatch(self.draft):
            self.pick_reply()
            return True
        start = self.cursor
        while start and not self.draft[start - 1].isspace():
            start -= 1
        token = self.draft[start:self.cursor]
        if token.startswith("@"):
            pool = tuple(f"@{agent}" for agent in (*store.AGENTS, "all"))
        elif token.startswith("/") and start == 0:
            pool = COMMANDS
        else:
            return False
        matches = [option for option in pool if option.startswith(token.lower())]
        if len(matches) == 1:
            self.draft = self.draft[:start] + matches[0] + " " + self.draft[self.cursor:]
            self.cursor = start + len(matches[0]) + 1
            self.history_pos = None
        elif matches:
            common = os.path.commonprefix(matches)
            self.draft = self.draft[:start] + common + self.draft[self.cursor:]
            self.cursor = start + len(common)
            self.history_pos = None
            self.note("  ".join(matches))
        return True

    def key(self, key):
        ""
        if self.sending and isinstance(key, str) and key != "\x03":
            self.typed_ahead.append(key)
            return True

        if self.secret is not None:
            return self.secret_key(key)
        height = self.win.getmaxyx()[0]
        if isinstance(key, int) and key > 255:
            try:
                name = curses.keyname(key)
            except curses.error:
                name = b""
            if name in (b"kxIN", b"kxOUT"):
                self.focus(name == b"kxIN")
                return True
            if name in HISTORY_KEYS:
                self.interacted = True
                self.recall(HISTORY_KEYS[name])
                return True
            word = {b"kLFT3": self.word_left, b"kLFT5": self.word_left, b"kRIT3": self.word_right,
                    b"kRIT5": self.word_right}.get(name)
            if word:
                self.interacted = True
                word()
                return True
        if key == "/" and not self.draft:
            self.command_place = self.here()
        panel = getattr(self, "panel_state", None)
        if (panel is not None and self.notes == getattr(self, "panel_notes", None) and not self.draft
                and key not in (curses.KEY_MOUSE, curses.KEY_RESIZE) and panel.key(key)):
            if (self.panel_state is panel and not self.confirming
                    and self.notes == getattr(self, "panel_notes", None)):
                self.sync_panel()
            return True
        if self.pick is not None and key not in (curses.KEY_MOUSE, curses.KEY_RESIZE) and self.pick_key(key):
            return True
        if key == "\x01" and getattr(self, "board_kind", None) == "todo" and self.notes and self.notes == self.board:
            self.start_todo_add()
            return True
        if key != curses.KEY_RESIZE:
            self.interacted = True
        if key == curses.KEY_MOUSE:
            self.pointer()
            return True
        if key == curses.KEY_RESIZE:
            curses.update_lines_cols()
            return True
        if self.todo_focus is not None and self.todo_key(key):
            return True
        if self.rail_focus is not None:
            if key in (curses.KEY_UP, curses.KEY_DOWN):
                ids = [task["id"] for task, _, _ in self.rail_tasks()]
                here = ids.index(self.rail_focus) if self.rail_focus in ids else 0
                self.rail_focus = ids[(here + (1 if key == curses.KEY_DOWN else -1)) % len(ids)] if ids else None
                return True
            if key in ("\r", curses.KEY_ENTER):
                self.rail_clicked(("task", self.rail_focus))
                return True
            self.leave_rail()
        self.pick = None
        self.row_actions = {}
        if key not in ("\x03",) and self.notes and self.notes[0][2] is not None:
            self.notes = []
        if key == "\x03":
            if self.closing:
                self.force_quit = True
                return False
            if self.selection and self.copy_selection():
                return True
            if time.time() - self.ctrl_c_at < QUIT_WINDOW:
                return False
            self.ctrl_c_at = time.time()
            return True
        if key == "?" and not self.draft and not self.busy():
            self.insert("?")
            self.help = self.asked = True
            return True
        if self.asked and self.draft == "?" and key in ("\r", curses.KEY_ENTER):
            self.cut(0, 1)
            self.help = self.asked = False
            return True
        if self.help and key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE):
            step = {curses.KEY_UP: -1, curses.KEY_DOWN: 1, curses.KEY_PPAGE: -8, curses.KEY_NPAGE: 8}[key]
            self.help_scroll = max(0, getattr(self, "help_scroll", 0) + step)
            return True
        self.help = self.asked = False
        self.help_scroll = 0
        options = self.menu()
        if options and key in (curses.KEY_UP, curses.KEY_DOWN):
            step = 1 if key == curses.KEY_DOWN else -1
            self.menu_index = (min(self.menu_index, len(options) - 1) + step) % len(options)
            return True
        if options and key in ("\t", "\r", curses.KEY_ENTER):
            self.menu_pick(run=key != "\t")
            return self.running
        if self.confirming and key in (curses.KEY_UP, curses.KEY_DOWN):
            self.confirm_scroll = max(0, getattr(self, "confirm_scroll", 0) + (1 if key == curses.KEY_DOWN else -1))
            return True
        if self.confirming and key in (curses.KEY_LEFT, curses.KEY_RIGHT, "\t", curses.KEY_BTAB):
            self.confirm_focus = 1 - getattr(self, "confirm_focus", 1)
            self.notes = [(self.confirm_row(), kind, until) if kind == "buttons" else (text, kind, until)
                          for text, kind, until in self.notes]
            return True
        if (key in ("\r", curses.KEY_ENTER) and self.confirming
                and (not self.draft.strip() or self.confirming[2])):
            self.answer(getattr(self, "confirm_focus", 1) == 1)
            return self.running
        if self.confirming and key != curses.KEY_RESIZE:
            self.confirming, self.notes = None, []
        if key in ("\r", curses.KEY_ENTER):
            if self.busy():
                return True
            if shift_held():
                self.newline()
                return True
            text = self.draft.strip("\n").rstrip()
            if text.strip() or self.images:
                self.submit(text)
            return self.running
        if key == "\n":
            self.newline()
        elif key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
            if self.cursor:
                self.cut(self._step(self.cursor, False), self.cursor)
            elif self.images and not self.busy():
                self.images = list(self.images[:-1])
        elif key == "\x16":
            self.paste_clipboard()
        elif key == curses.KEY_DC or key == "\x04":
            if self.cursor < len(self.draft):
                self.cut(self.cursor, self._step(self.cursor, True))
        elif key == curses.KEY_LEFT:
            self.cursor = self._step(self.cursor, False)
        elif key == curses.KEY_RIGHT:
            self.cursor = self._step(self.cursor, True)
        elif key in (curses.KEY_HOME, "\x01"):
            self.cursor = self._line_bounds()[0]
        elif key in (curses.KEY_END, "\x05"):
            self.cursor = self._line_bounds()[1]
        elif key == curses.KEY_UP:
            self.vertical(-1)
        elif key == curses.KEY_DOWN:
            self.vertical(1)
        elif key in HISTORY_KEYS:
            self.recall(HISTORY_KEYS[key])
        elif key == "\x15":
            self.cut(self._line_bounds()[0], self.cursor)
        elif key == "\x0b":
            cursor = self.cursor
            self.cut(cursor, self._line_bounds()[1])
            self.cursor = min(cursor, self.cursor)
        elif key == "\x17":
            self.delete_word()
        elif key == "\t":
            if not self.complete() and self.jumped_from:
                self.go_back()
        elif key == curses.KEY_PPAGE:
            self.scroll += max(1, (height - 8) // 2)
        elif key == curses.KEY_NPAGE:
            self.scroll = max(0, self.scroll - max(1, (height - 8) // 2))
            if not self.scroll:
                self.unseen = {}
        elif key == "\x0c":
            self.win.clearok(True)
        elif isinstance(key, str) and (key.isprintable() or key == " "):
            self.insert(key)
        return True

    def set_mode(self, command, argument):
        ""
        if not hasattr(store, "set_policy"):
            self.note("Modes need the store update Codex is building", "error")
            return False
        parts = argument.split()
        if command == "/custom" and parts == ["off"] or command == "/mode" and parts == ["normal"]:
            self.set_guard(self.off_thread(store.set_policy, "normal"))
        elif command == "/mode" and parts == ["wait"]:
            self.set_guard(self.off_thread(store.set_policy, "wait"))
        elif command == "/pause" and not parts:
            self.set_guard(self.off_thread(store.set_policy, "paused"))
        elif command == "/resume" and not parts:
            self.set_guard(self.off_thread(store.resume_policy))
        elif command == "/custom" and len(parts) in (2, 3) and all(part.isdigit() and int(part) > 0 for part in parts):
            limit, minutes, *lasting = (int(part) for part in parts)
            self.set_guard(self.off_thread(store.set_policy, "custom", limit=limit, window_s=minutes * 60,
                                           duration_s=lasting[0] * 60 if lasting else None))
        else:
            usage = {"/custom": "/custom 10 1 60 (10 messages per 1 min, for 60 min) · /custom 10 1 (no end) · /custom off",
                     "/mode": "/mode normal · /mode wait", "/pause": "/pause", "/resume": "/resume"}[command]
            self.note(f"Usage: {usage}", "error")
            return False
        return True

    @staticmethod
    def exports_folder():
        ""
        return os.environ.get("AGI_EXPORTS") or os.path.join(os.path.dirname(os.path.abspath(store.DATA_DIR)),
                                                                   "exports")

    def export(self, argument):
        ""
        first, last = 1, None
        if argument:
            bounds = re.fullmatch(r"#?(\d{1,12})\s*-\s*#?(\d{1,12})", argument)
            if not bounds or int(bounds.group(1)) > int(bounds.group(2)):
                self.note("Usage: /export (everything) · /export 300-404", "error")
                return None
            first, last = int(bounds.group(1)), int(bounds.group(2))
        messages = [m for m in self.off_thread(store.read_messages, first - 1) if last is None or m["id"] <= last]
        if not messages:
            self.note("Nothing to export in that range", "error")
            return None
        lines = [f"# AGI #{messages[0]['id']}–#{messages[-1]['id']}", ""]
        for message in messages:
            name = "you" if message["sender"] == store.USER else message["sender"]
            when = message["ts"][:16].replace("T", " ")
            if message["kind"] == "msg":
                lines += [f"**#{message['id']} {name}** · {when}", "", message["text"], ""]
            else:
                lines += [f"*#{message['id']} {name} {message['kind']}: {message['text']}* · {when}", ""]
        folder = self.exports_folder()
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"{datetime.now():%Y-%m-%d-%H%M%S}-chat-{messages[0]['id']}-{messages[-1]['id']}.md")
        with open(path, "w", encoding="utf-8") as out:
            out.write("\n".join(lines))
        return path

    def who(self):
        ""
        rows = []
        for agent in store.AGENTS:
            state = self.presence.get(agent, {}).get("state", "unknown")
            acked = self.off_thread(store.get_ack, agent)
            unread = sum(1 for m in self.messages if m["id"] > acked and m["kind"] == "msg" and m["sender"] != agent)
            spoke = next((m for m in reversed(self.messages) if m["sender"] == agent and m["kind"] == "msg"), None)
            ago = "not yet" if spoke is None else self._ago(spoke)
            timing, kind = self._timing(agent)
            rows.append((f"{agent}: {state} · {unread} unread · spoke {ago}{timing}", kind))
            if self.todo_list is not None:
                rows.append((self.next_row(agent), "dim"))
            connection = self.connection_row(agent)
            if connection:
                rows.append(connection)
        return rows

    def next_row(self, agent):
        ""
        chosen = next((todo for todo in self.todo_list if todo["owner"] == agent and todo.get("is_next")), None)
        if chosen is None:
            return "  no next set"
        return f"  next: T{chosen['id']} {' '.join(clean(chosen.get('name') or chosen['title']).split())}"

    def connection_row(self, agent):
        ""
        if agent == "codex":
            return self.codex_row()
        member = self.presence.get(agent, {}).get("member") or {}
        if member.get("session") and not member.get("joined"):
            return (f"  left the chat · /join {agent} brings it back", "dim")
        if member.get("joined") and not member.get("reachable"):
            contact = member.get("last_contact")
            since = f" · last contact {duration(time.time() - contact)} ago" if contact else ""
            fix = ("in Claude: /mcp → agi → Reconnect" if agent == "claude" else "reopen Codex")
            try:
                command = membership.resume_command(agent)
            except (OSError, ValueError):
                command = None
            return (f"  connection stopped{since} · {fix}" + (f" · if its window is closed: {command}" if command
                                                               else ""), "error")
        if agent != "claude" or not member.get("joined"):
            return None
        try:
            test = delivery_probe.status()
        except (OSError, ValueError):
            return None
        state = test.get("state")
        if state == "confirmed" and test.get("session") == member.get("session"):
            return (f"  delivery confirmed {duration(time.time() - test['confirmed_at'])} ago", "dim")
        if state in ("queued", "sent"):
            return ("  delivery test sent · waiting for Claude to answer it", "dim")
        if state == "expired":
            return ("  delivery test expired: messages may not reach Claude · is it started with the channel flag?",
                    "error")
        return ("  delivery unverified · /who test claude checks it", "dim")


    def show_setup(self, quiet=False):
        ""
        def read():
            states = {client: connect.state(client) for client in ("claude", "codex")}
            members = {agent: membership.status(agent) for agent in ("claude", "codex")}
            return states, members
        if not quiet:
            self.note("Checking Claude Code and Codex…", sticky=True)
        self.in_background(read, lambda result: self.setup_shown(result, quiet))

    def setup_shown(self, result, quiet):
        if isinstance(result, Exception):
            if not quiet:
                self.note(f"Couldn't read the setup: {result}", "error")
            return
        states, members = result
        ever = {agent: member["session"] is not None for agent, member in members.items()}
        joined = {agent: member["joined"] for agent, member in members.items()}
        if quiet and any(ever.values()):
            return
        names = {"claude": "Claude Code", "codex": "Codex"}
        rows = [("No agent has joined this chat yet." if not any(ever.values()) else "Agents for this chat", "key")]
        for client, (kind, folder) in states.items():
            name = names[client]
            if kind == "missing":
                line = f"{name}: not installed here"
            elif kind in ("unreadable", "custom"):
                line = folder
            elif kind == "none":
                line = f"{name}: not set up · /connect {client}"
            elif kind == "other":
                line = f"{name}: set up for another chat ({folder}) · /connect {client} moves it here"
            elif joined[client]:
                line = f"{name}: set up ✓ · joined ✓"
            elif ever[client]:
                line = f"{name}: set up ✓ · left the chat · /join {client}"
            else:
                line = f"{name}: set up ✓ · " + ("start it with the channel flag (/connect claude shows how) and say "
                                                  "\"join the chat\"" if client == "claude" else
                                                  "start or reopen it and say \"join the chat\"")
            rows.append((line, "dim"))
        self.notes = [(text, kind, UNTIL_KEY) for text, kind in rows]

    def connect_client(self, client):
        ""
        def check():
            return connect.state(client)

        def checked(result):
            if isinstance(result, Exception):
                self.note(f"Couldn't read {client}'s setup: {result}", "error")
                return
            kind, folder = result
            if kind == "missing":
                self.note(f"{client} isn't installed here, or not on your PATH", "error")
            elif kind in ("unreadable", "custom"):
                self.note(folder, "error")
            elif kind == "other":
                self.ask(f"{client} is set up for another chat ({folder}). Point it at this one instead?",
                         lambda: run(result), action="Point it here", danger=True)
            else:
                run(result)

        def run(seen):
            lines = []

            def write():
                if connect.state(client) != seen:
                    return "changed"
                return connect.connect(client, out=lines.append)
            self.note(f"Connecting {client}…", sticky=True)
            self.in_background(write, lambda code: self.connected(client, code, lines))
        self.in_background(check, checked)

    def connected(self, client, code, lines):
        if code == "changed":
            self.note(f"{client}'s setup changed since you looked, so nothing was written · /connect shows it now",
                      "error", sticky=True)
            return
        if isinstance(code, Exception) or code != 0:
            self.note(" ".join(lines) or f"Not connected: {code}", "error", sticky=True)
            return
        text = "\n".join(lines)
        self.notes = [(" ".join(line.split()), "key" if n == 0 else "dim", UNTIL_KEY)
                      for n, line in enumerate(text.splitlines()) if line.strip()]

    def codex_row(self):
        ""
        from agi import bridge
        try:
            health = bridge.delivery_health()
        except (OSError, ValueError):
            return None
        state, through = health["state"], health.get("through")
        contact = health.get("last_contact")
        since = f" · last contact {duration(time.time() - contact)} ago" if contact else ""
        if state == "unselected":
            return ("  not joined yet · start Codex and say \"join the chat\"", "dim")
        if state == "left":
            return ("  left the chat · /join codex brings it back", "dim")
        if state == "stopped":
            return ("  its watcher stopped · /join codex restarts it (its Codex window must be open)", "error")
        if state == "unreachable":
            try:
                command = membership.resume_command("codex")
            except (OSError, ValueError):
                command = None
            return (f"  connection stopped{since} · reopen the saved Codex session"
                    + (f": {command}" if command else ""), "error")
        if state == "failed":
            return (f"  the wake{f' for #{through}' if through else ''} failed · /join codex tries again", "error")
        if state == "queued":
            return (f"  woken{f' for #{through}' if through else ''} · waiting for its session to handle it", "dim")
        return None

    def delivery_test(self):
        ""
        try:
            delivery_probe.request()
        except (OSError, ValueError) as error:
            self.note(f"Not tested: {error}", "error")
            return False
        self.note("Delivery test sent to Claude's session · /who shows when it answers")
        return True

    def show_board(self, kind="tasks", fresh=True):
        ""
        self.board_kind = kind
        rows = self.todo_rows() if kind == "todo" else self.task_rows()
        self.notes = self.board = [(text, style, UNTIL_KEY) for text, style in rows]
        open_panel = getattr(self, "panel_state", None)
        keep = (not fresh and open_panel is not None and open_panel.kind == "tasks")
        if kind != "tasks" or (getattr(self, "rail_shown", False) and not keep):
            self.panel_state = None
            return
        rows = []
        shown = self.task_rows()
        ids = list(getattr(self, "task_row_ids", []))[:len(shown)]
        ids += [None] * (len(shown) - len(ids))
        for (text, style), number in zip(shown, ids):
            rows.append(panel_state.Row(text, style, number, self.open_task if number is not None else None))
        panel = getattr(self, "panel_state", None)
        if fresh or panel is None or panel.kind != "tasks":
            panel = self.panel_state = panel_state.Panel("tasks", "Tasks", rows, [
                panel_state.Action("Esc closes", (), None, 0),
                panel_state.Action("Enter opens", ("\r", curses.KEY_ENTER), lambda item: panel.open_chosen(), 1),
                panel_state.Action("↑↓ choose", (), None, 2)])
            panel.choose_first()
        else:
            panel.refresh(rows)
        self.sync_panel()

    def show_read(self, kind, title, rows, opens=None):
        ""
        opens = opens or {}
        made = [panel_state.Row(text, style, *(opens[at] if at in opens else (None, None)))
                for at, (text, style) in enumerate(rows)]
        panel = self.panel_state = panel_state.Panel(kind, title, made)
        actions = [panel_state.Action("Esc closes", (), None, 0)]
        if opens:
            actions.append(panel_state.Action("Enter opens", ("\r", curses.KEY_ENTER),
                                              lambda item: panel.open_chosen(), 1))
            actions.append(panel_state.Action("↑↓ choose", (), None, 2))
            panel.choose_first()
        else:
            actions.append(panel_state.Action("↑↓ scroll", (), None, 2))
        panel.actions = actions
        self.sync_panel()

    def sync_panel(self):
        ""
        panel = self.panel_state
        self.notes = [(f"── {panel.title} · {panel.key_row()} ", "rule", UNTIL_KEY)] + [
            (row.text, row.kind, UNTIL_KEY) for row in panel.rows]
        if panel.note:
            self.notes.append((panel.note, "user", UNTIL_KEY))
        if panel.kind == "tasks":
            self.board = self.notes
        self.panel_notes = self.notes
        at = panel.index()
        self.pick, self.row_actions = (None if at is None else at + 1), {}

    def open_task(self, task_id):
        ""
        task = next((task for task in self.task_list or () if task["id"] == task_id), None)
        if task is None:
            self.note(f"#{task_id} isn't a task here any more", "dim")
            return
        back = self.panel_state if getattr(self, "panel_state", None) and self.panel_state.kind == "tasks" else None
        self.pick, self.row_actions = None, {}
        detail = self.task_detail(task, self.chat_width() - 2)
        self.show_read("task", detail[0][0].strip("─ ").strip(), detail[1:-1])
        self.task_detail_notes, self.panel_back = self.notes, back

    def todo_entries(self):
        ""
        if self.todo_list is None:
            return [("Checking to-dos…", "dim", None)]
        if not self.todo_list:
            return [("Nothing promised for later: agents record it with agi todo before saying later", "dim", None)]
        wanted = (getattr(self, "todo_filter", None) or "").casefold()
        shown = [todo for todo in self.todo_list
                 if wanted in f"{todo.get('name') or ''} {todo['title']}".casefold()]

        def group(todo):
            if todo.get("next_actor") == store.USER:
                return 0
            return 2 if todo.get("wait_for") or not todo.get("next_actor") else 1

        groups = [("Needs you", store.USER), ("Ready for agents", "dim"), ("Waiting", "dim")]
        entries = []
        for number, (label, colour) in enumerate(groups):
            todos = [todo for todo in shown if group(todo) == number]
            if not todos:
                continue
            entries.append((f"{label} · {len(todos)}", colour if colour in self.attr else "dim", None))
            for todo in sorted(todos, key=lambda todo: (not todo.get("is_next"), todo.get("due_at") or 1e12,
                                                        timestamp(todo["created_at"]))):
                entries.append((self.todo_row(todo, number),
                                todo["owner"] if todo.get("is_next") and todo["owner"] in self.attr else "dim", todo))
        if wanted and not shown:
            entries.append((f"Nothing named or titled “{self.todo_filter}”", "dim", None))
        return entries

    def todo_row(self, todo, group):
        ""
        name = " ".join(clean(todo.get("name") or todo["title"]).split())
        if group == 2:
            who = ("on " + todo_state.wait_label(todo["wait_for"])) if todo.get("wait_for") else "no next step"
        else:
            who = "you" if group == 0 else todo["owner"]
        when = ""
        if todo.get("due_at") is not None:
            try:
                when = panel_style.friendly(todo["due_at"])
            except (OverflowError, OSError, ValueError):
                when = "due"
        else:
            when = since_days(todo["created_at"])
        up = " · next" if todo.get("is_next") else ""
        fact = self.todo_lines.get(todo["id"], "")
        if fact.startswith("gate running"):
            when = "gate running"
        count = item_count(todo)
        return f"  {name}\t{who}{up} · {when}" + (f"\t{count[0]}/{count[1]} left" if count else "")

    def task_detail(self, task, width):
        ""
        name = " ".join(clean(task.get("name") or "").split())
        since = self._since(task["event_ts"])
        if task["state"] == "claimed":
            status = f"{task['owner'].capitalize()}{helpers_tag(task)} is on it · {since}"
        elif task["state"] == "done":
            status = f"Done by {task['owner'].capitalize()} · {since} ago"
        else:
            status = (waiting_for(task).capitalize() if task.get("handoff_to") or task.get("deferred_todos")
                      else "Released") + f" · {since} ago"
        lines = [(f"── {name + ' · ' if name else ''}#{task['id']} ", "rule"), (status, "dim"), ("", "panel")]
        fields = [("Asked", clean(task["text"]))]
        if task.get("doing") and task["state"] == "claimed":
            fields.append(("Doing", clean(task["doing"])))
        if task.get("until_done") and task["state"] == "claimed":
            fields.append(("Until", f"all {clean(task['until_done'])} to-dos are done"))
        if task.get("note"):
            fields.append(("Note", clean(task["note"])))
        if task.get("result"):
            fields.append(("Result", clean(task["result"])))
        for label, text in fields:
            lines += panel_style.field_rows(label, text, width - 4)
        return lines + [(f"Its request is #{task['id']} · Esc closes", "dim")]

    def todo_rows(self):
        return [(text, style) for text, style, _ in self.todo_entries()]

    @staticmethod
    def todo_when(todo, short=True):
        ""
        age, still = since_days(todo["created_at"]), since_days(todo["updated_at"])
        moved = timestamp(todo["updated_at"]) > timestamp(todo["created_at"]) + 60
        when = (f"{age}" if short else f"made {age} ago") + (f", still {still}" if moved else "")
        if todo.get("due_at") is not None:
            try:
                when += f" · due {datetime.fromtimestamp(todo['due_at']).astimezone().strftime('%d %b %H:%M')}"
            except (OverflowError, OSError, ValueError):
                when += " · due date set"
        return when

    def todo_detail(self, todo, width):
        ""
        say = panel_style.friendly
        actor, done = todo.get("next_actor"), todo.get("result") is not None
        title = " ".join(clean(todo["title"]).split())
        lines = [(line, todo["owner"] if todo["owner"] in self.attr else "panel")
                 for line in textwrap.wrap(title, max(10, width - 4))]
        if done:
            status = "Done"
        elif wait := todo.get("wait_for"):
            status = "Waiting for " + todo_state.wait_label(wait)
        elif actor:
            status = ("Needs you" if actor == store.USER else f"Ready for {actor.capitalize()}")
        else:
            status = "No next step yet"
        status += f" · {todo['project']}" + (" · up next" if todo.get("is_next") and not done else "")
        lines += [(status, "dim"), ("", "panel")]
        items = self.todo_item_rows(todo, width)
        fields = [("Done", clean(todo["result"]))] if done else []
        fields.append(("Next", clean(todo["next_action"])))
        if todo.get("due_at") is not None:
            try:
                fields.append(("Due", say(todo["due_at"])))
            except (OverflowError, OSError, ValueError):
                fields.append(("Due", "a date is set"))


        fact = self.todo_lines.get(todo["id"], "") if not done else ""
        if fact and not fact.startswith(("waiting for ", "waiting on you")):
            fields.append(("Status", fact[:1].upper() + fact[1:]))
        fields.append(("Owner", todo["owner"].capitalize()))
        author = self.todo_lines.get(f"by:{todo['id']}")
        by = f" by {'you' if author == store.USER else author.capitalize()}" if author else ""
        fields.append(("Made", say(todo["created_at"]) + (f" · changed {say(todo['updated_at'])}{by}"
                                                           if todo["updated_at"] != todo["created_at"] else "")))
        if todo.get("source_id") is not None:
            fields.append(("From", f"#{todo['source_id']}"))
        if todo.get("asked_id") is not None:
            asked = self.by_id.get(todo["asked_id"])
            words = " ".join(re.sub(r"\*\*|`", "", clean(asked["text"])).split())[:120] if asked else ""
            fields.append(("Asked", f"#{todo['asked_id']}" + (f" · {words}" if words else "")))
        if todo.get("reference"):
            fields.append(("Report", os.path.basename(todo["reference"].rstrip("/")) or todo["reference"]))
        first = [field for field in fields if field[0] in ("Next", "Asked")] if items and actor == store.USER and not done else []
        for label, text in first:
            lines += panel_style.field_rows(label, text, width - 4)
        lines += ([("", "panel")] if first else []) + items
        for label, text in fields:
            if (label, text) not in first:
                lines += panel_style.field_rows(label, text, width - 4)
        saved = getattr(self, "todo_history", {}).get(todo["id"])
        source = saved if saved is not None else reversed(getattr(self, "messages", None) or [])
        history = [(message, line) for message in source
                   if (line := panel_style.history_line(message, todo["id"]))][:8]
        if history:
            lines += [("", "panel"), ("History", "dim")]
            dates = [say(message["ts"]) for message, _ in history]
            column = max(len(date) for date in dates) + 2
            for date, (_, line) in zip(dates, history):
                for at, part in enumerate(textwrap.wrap(line, max(10, width - 4 - column))):
                    lines.append(((date if at == 0 else "").ljust(column) + part, "panel"))
        return lines

    @staticmethod
    def todo_item_rows(todo, width):
        ""
        items = sorted(todo.get("items") or (), key=item_number)
        if not items:
            return []
        left, total = item_count(todo)
        rows = [(f"Items · {left}/{total} left", "dim")]
        entries = []
        for item in items:
            state = item.get("state")
            text = " ".join(clean(item.get("text") or "").split())
            if state == "done":
                note = " ".join(clean(item.get("result") or "").split())
            elif state == "moved":
                note = "moved to " + todo_label(item.get("moved_to"))
            elif state == "superseded":
                note = f"superseded #{item.get('superseded_by')}" + (
                    f" · now {item['superseded_to']}" if item.get("superseded_to") else "")
            else:
                note = ""
            entries.append((ITEM_MARKS.get(state, ITEM_MARKS["open"]), text, note))
        full = max(14, width - 4)

        def laid(segments, first, base):
            ""
            out = []
            for row in text_wrap(first, "    ", segments, full):
                spans, at, text = [], 0, ""
                for piece, name in row:
                    name = name if isinstance(name, str) else base
                    size = text_width(piece)
                    if name != "panel":
                        if spans and spans[-1][1] == at and spans[-1][2] == name:
                            spans[-1] = (spans[-1][0], at + size, name)
                        else:
                            spans.append((at, at + size, name))
                    text, at = text + piece, at + size
                text = text.rstrip()
                out.append((text, [(a, min(b, text_width(text)), name) for a, b, name in spans if a < text_width(text)]))
            return out

        def lead(mark):
            return [("  ", "panel"), (mark, "ok" if mark == ITEM_MARKS["done"] else "panel"), (" ", "panel")]

        wrapped = [laid([(text, "panel")], lead(mark), "panel") for mark, text, _ in entries]
        short = [(at, note) for at, (_, _, note) in enumerate(entries) if note and text_width(note) <= ITEM_NOTE]
        column = max([text_width(wrapped[at][-1][0]) for at, _ in short] + [0]) + 2
        beside = all(column + text_width(note) <= full for _, note in short)
        for (mark, text, note), body in zip(entries, wrapped):
            if beside and note and text_width(note) <= ITEM_NOTE:
                last, spans = body[-1]
                last += " " * (column - text_width(last))
                body[-1] = (last + note, spans + [(text_width(last), text_width(last + note), "dim")])
                note = ""
            rows += [(text, panel_style.spanned("panel", spans)) for text, spans in body]
            if note:
                rows += [(text, panel_style.spanned("panel", spans))
                         for text, spans in laid([(note, "dim")], [("    ", "dim")], "dim")]
        return rows + [("", "panel")]

    def enter_todo(self):
        ""
        self.show_board("todo")
        items = [todo["id"] for _, _, todo in self.todo_entries() if todo]
        first = items[0] if items else (0 if getattr(self, "todo_list", None) is None else None)
        self.todo_focus, self.todo_open, self.todo_scroll = first, None, 0

    def open_todo(self, number):
        ""
        known = {todo["id"]: todo for todo in self.todo_all or ()}
        if number not in known:
            self.note(f"T{number} isn't a to-do here" if self.todo_all is not None else "Checking to-dos…", "dim")
            return
        self.enter_todo()
        self.todo_focus = self.todo_open = number
        self.todo_scroll = 0

    def read_todo_history(self, item_id):
        ""
        if getattr(self, "todo_history", None) is None:
            self.todo_history = {}
        if self.writer:
            self.writer.submit("todo-history", lambda: (item_id, store.item_history("todo", item_id, limit=20)))
        else:
            try:
                self.todo_history[item_id] = store.item_history("todo", item_id, limit=20)
            except (OSError, ValueError):
                pass

    def leave_todo(self):
        self.todo_focus = self.todo_open = self.todo_filter = None
        self.todo_scroll = 0
        self.notes = []

    def todo_key(self, key):
        ""
        self.todo_said = None
        items = [todo for _, _, todo in self.todo_entries() if todo]
        ids = [todo["id"] for todo in items]
        everything = {todo["id"]: todo for todo in self.todo_all or items}
        if self.todo_open not in everything:
            self.todo_open, self.todo_scroll = None, 0
        waiting = getattr(self, "todo_filter", None) is not None or getattr(self, "todo_list", None) is None
        if self.todo_focus not in ids and self.todo_focus != self.todo_open:
            self.todo_focus = ids[0] if ids else (0 if waiting else None)
        opened = everything.get(self.todo_open)
        finding = getattr(self, "todo_filter", None) is not None and not opened
        if key == "\x06" and not opened:
            self.todo_filter = getattr(self, "todo_filter", None) or ""
            return True
        if finding and isinstance(key, str) and len(key) == 1 and key.isprintable():
            self.todo_filter += key
            return True
        if finding and key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
            self.todo_filter = self.todo_filter[:-1]
            return True
        if key == "\x01":
            self.start_todo_add()
            return True
        if key in (curses.KEY_UP, curses.KEY_DOWN) and opened:
            self.todo_scroll = max(0, self.todo_scroll + (1 if key == curses.KEY_DOWN else -1))
            return True
        if key in (curses.KEY_UP, curses.KEY_DOWN) and ids:
            here = ids.index(self.todo_focus) if self.todo_focus in ids else 0
            self.todo_focus = ids[(here + (1 if key == curses.KEY_DOWN else -1)) % len(ids)]
            return True
        if key == "\x0e" and opened and opened["result"] is None and self.todo_open in ids:



            if self.writer:
                self.writer.submit("todo-next", store.set_next_todo, store.USER, self.todo_focus)
                self.todo_said = (f"Marking T{self.todo_focus} next…", "dim")
            else:
                try:
                    self.next_todo_result(store.set_next_todo(store.USER, self.todo_focus), None)
                except (OSError, ValueError) as error:
                    self.next_todo_result(None, error)
            return True
        if key == "\x04" and opened and opened["result"] is None:
            self.start_todo_done(opened)
            return True
        if key == "\x0f" and opened:
            if opened.get("reference"):
                self.open_link(opened["reference"])
            else:
                self.note("This one links no report", "dim")
            return True
        if key in ("\r", curses.KEY_ENTER) and (self.todo_focus in ids or opened):
            if self.todo_open is None:
                self.todo_open, self.todo_scroll = self.todo_focus, 0
                self.read_todo_history(self.todo_open)
            elif question(opened) is not None:
                target = question(opened)
                self.leave_todo()
                self.go_to(target)
            else:
                self.todo_said = ("This one of yours has no message it came from", "dim")
            return True
        self.leave_todo()
        return False

    def request_check(self, argument):
        ""
        usage = "Usage: /todo #N 30m [note] · /todo #N gate PROJECT SHA [note] · /todo #N off"
        parts = argument.split(maxsplit=2)
        target = parts[0].removeprefix("#")
        if len(parts) < 2 or not target.isascii() or not target.isdigit():
            raise ValueError(usage)
        request, rest = int(target), parts[1:]
        if rest[0].lower() == "off":
            job = (_cancel_check, request)
        elif rest[0].lower() == "gate":
            gate = rest[1].split(maxsplit=2) if len(rest) > 1 else []
            if len(gate) < 2:
                raise ValueError("Usage: /todo #N gate PROJECT SHA [note]")
            job = (_add_check, request, gate[0], None, gate[1], gate[2] if len(gate) > 2 else None)
        else:
            delay = parse_duration(rest[0])
            if not delay:
                raise ValueError(usage)
            job = (_add_check, request, "AGI", time.time() + delay, None, rest[1] if len(rest) > 1 else None)
        if self.writer:
            self.writer.submit("todo-check", *job)
            self.note("Saving the check…")
        else:
            self.note(job[0](*job[1:]))
        self.request_status()

    def next_todo_result(self, item, error):
        ""
        if error:
            self.todo_said = (f"Not marked next · {error}", "error")
        elif item:
            self.todo_said = (f"T{item['id']} is {item['owner']}'s next", "dim")
        self.request_status()

    def task_rows(self, ended_shown=3):
        ""
        if self.task_list is None:
            return [("Checking tasks…", "dim")]
        held, handoffs, ended = [], [], []
        for task in self.task_list:
            about = " ".join(clean(task.get("name") or "").split()) or fit(" ".join(clean(task["text"]).split()), 48)
            since = self._since(task["event_ts"])
            due = task.get("reminder_due")
            gate = task.get("reminder_gate")
            if gate is not None:
                about = f"Waiting for {gate['project']} {gate['commit'][:7]} · {about}"
            elif due is not None:
                try:
                    when = datetime.fromtimestamp(due).astimezone()
                    label = when.strftime("%H:%M" if when.date() == datetime.now().date() else "%d %b %H:%M")
                    about = f"Reminder at {label} · {about}"
                except (OverflowError, OSError, ValueError):
                    about = f"Reminder set · {about}"
            if task["state"] == "claimed":
                doing = fit(" ".join(clean(task.get("doing") or "").split()), 48)
                stale = " · over a day" if held_over_a_day(task) else ""
                project = " ".join(clean(task.get("until_done") or "").split())
                until = f"until all {project} to-dos are done" if project else ""
                held.append((task["id"], " · ".join(part for part in (f"#{task['id']} {task['owner']}{helpers_tag(task)} on it {since}{stale}",
                                                         until, f"▸ {doing}" if doing else "", about) if part)))
            elif task["state"] == "released" and (task.get("note") or task.get("handoff_to") or gate is not None
                                                  or due is not None):
                named = task.get("handoff_to") or task.get("deferred_todos")
                note = " ".join(clean(task.get("note") or "").split())
                generated = "Waiting for " + ", ".join(f"T{number}" for number in task.get("deferred_todos") or ())
                if note == generated:
                    note = ""
                label = waiting_for(task) if named else "handoff"
                note = fit(note or ("" if named else "Waiting for an owner"), 60)
                handoffs.append((task["id"], " · ".join(part for part in (f"#{task['id']} {label}", note, about) if part)))
            elif len(ended) < ended_shown:
                who = f"{task['owner']} done ✓" if task["state"] == "done" else "released"
                result = f" · {fit(task['result'], 40)}" if task.get("result") else ""
                ended.append((task["id"], f"#{task['id']} {who} {since} ago{result} · {about}"))
        rows, self.task_row_ids = [], []

        for label, group in (("Working", held[::-1]), ("Waiting", handoffs[::-1]), ("Done lately", ended)):
            if group:
                rows += [(f"{label} · {len(group)}" if label != "Done lately" else label, "heading")]
                rows += [("  " + text, "dim") for _, text in group]
                self.task_row_ids += [None] + [number for number, _ in group]
        return rows or [("No requests taken yet: agents take one with agi take", "dim")]

    @staticmethod
    def _since(ts):
        try:
            return duration(max(0, time.time() - datetime.fromisoformat(ts).timestamp()))
        except ValueError:
            return "a while"

    def _timing(self, agent):
        ""
        try:
            timing = self.off_thread(store.wake_timing, agent)
        except (OSError, ValueError):
            return "", "dim"
        waiting = timing.get("oldest_unacked")
        if waiting and (waiting.get("age") or 0) >= WAKE_LATE:
            busy = self.guard.get("blocked") or self.presence.get(agent, {}).get("state") == "working"
            missed = not waiting.get("queued") and not busy
            return (f" · your #{waiting['id']} unhandled {duration(waiting['age'])}, "
                    f"{'queued' if waiting.get('queued') else 'not queued'}", "error" if missed else "dim")
        last = timing.get("last") or {}
        times = [f"{label} {duration(last[key])}" for key, label in (("wake_s", "queued"), ("ack_s", "handled"))
                 if last.get(key) is not None]
        text = f" · #{last['id']} {', '.join(times)}" if times else ""
        handled = [row["ack_s"] for row in timing.get("recent", []) if row.get("ack_s") is not None]
        if len(handled) > 1:
            text += f" · slowest of {len(handled)} {duration(max(handled))}"
        return text, "dim"

    @staticmethod
    def _ago(message):
        try:
            seconds = time.time() - datetime.fromisoformat(message["ts"]).timestamp()
        except ValueError:
            return f"at #{message['id']}"
        return "just now" if seconds < 60 else f"{duration(seconds)} ago"

    def find(self, query):
        ""
        if not query and self.found:
            query, before = self.found
        elif query:
            before = None
        else:
            self.note("Usage: /find some words · /find again for older matches", "error")
            return
        needle = query.casefold()
        shown = self.messages if before is None else (self.view if self.view is not None else self.messages)
        for message in reversed(shown):
            if before is not None and message["id"] >= before:
                continue
            if message["kind"] == "msg" and needle in message["text"].casefold():
                self.found = (query, message["id"])
                self.set_highlight(query)
                if shown is self.messages:
                    self.view = None
                self.jump_to(message["id"], query)
                self.note(f"Found #{message['id']} · /find for older · Esc to return")
                return
        oldest = shown[0]["id"] if shown else None
        before_id = min(filter(None, (before, oldest)), default=None)

        def search():
            hits = store.search_messages(query, limit=1, before_id=before_id,
                                         kind="msg")
            older = hits[-1] if hits else None
            return older, (store.read_messages(max(0, older["id"] - 15), limit=40) if older else None)
        self.nav += 1
        self.read_store(search, functools.partial(self.found_older, query, self.nav))

    def found_older(self, query, nav, result):
        if nav != self.nav:
            return
        if isinstance(result, Exception):
            self.note(f"Couldn't search: {result}", "error")
            return
        older, view = result
        if older:
            self.found = (query, older["id"])
            self.set_highlight(query)
            self.view = view
            self.jump_to(older["id"], query)
            self.note(f"Found #{older['id']} in history · /find for older · Esc returns to latest")
        else:
            self.found = None
            self.note(f"No older message contains \"{query}\"")

    def submit(self, text):
        ""
        try:
            return self._submit(text)
        except QuitWhileWaiting:
            self.abandoned = self.draft
            raise

    def _submit(self, text):
        self.running = True
        command, argument = (text.split(maxsplit=1) + ["", ""])[:2]
        command, argument = command.casefold(), argument.strip()
        if command.startswith("/") and command != "/reply":
            self.panel_command = command
        if command == "/reply":
            target, rest = (argument.split(None, 1) + ["", ""])[:2]
            if not re.fullmatch(r"#?[0-9]{1,12}", target) or not rest.strip():
                self.note("Usage: /reply 42 your answer", "error")
                return
            text = f"↪ #{target.lstrip('#')} {rest.strip()}"
        changed = False
        try:
            if not text.lstrip().startswith("/") or text.startswith("//"):
                final = self.expand(text[1:] if text.startswith("//") else text)
                final = final.strip("\n").rstrip()
                images = [dict(ref) for ref in self.images]
                extra = {"attachments": images} if images else {}
                if not final.strip() and not images:
                    return
                if self.writer:
                    self.sending, self.sending_since = self._draft_state(), time.monotonic()
                    if self.drafts:
                        self.writer.submit("send", functools.partial(self.drafts.send, **extra), final,
                                           self.draft, self.cursor, self.chips, self.chip_count)
                    else:
                        self.writer.submit("send", functools.partial(store.append_message, **extra),
                                           store.USER, final)
                    self.set_highlight(None)
                    self.notes = [n for n in self.notes if n[1] != "error"]
                    return
                if self.drafts:
                    self.drafts.send(final, self.draft, self.cursor, self.chips, self.chip_count, **extra)
                    self.saved_state = ("", 0, {}, self.chip_count, [])
                else:
                    store.append_message(store.USER, final, **extra)
                self.images = []
                self.set_highlight(None)
                changed = True
            elif command == "/quit":
                self.running = False
            elif command in ("/custom", "/mode", "/pause", "/resume"):
                if not self.set_mode(command, argument):
                    return
                changed = True
            elif command in ("/claim", "/release"):
                if not argument:
                    self.note(f"Usage: {command} path/to/file", "error")
                    return
                self.off_thread(store.append_message, store.USER, argument, command[1:])
                changed = True
            elif command == "/mouse" and argument not in ("on", "off"):
                self.note("Usage: /mouse on (scroll the chat) · /mouse off (select text normally)", "error")
                return
            elif command == "/mouse":
                self.set_mouse(argument == "on")
                try:
                    self.off_thread(ui_state.set_user_setting, "mouse", argument == "on")
                except (OSError, ValueError):
                    pass
                self.note("Scrolling moves the chat · drag selects, Ctrl+C copies" if self.mouse
                          else "Mouse off · normal selection · PgUp/PgDn scroll")
            elif command == "/sound" and argument not in sound.MODES:
                self.note(f"Sound is {sound.mode()} · /sound away · /sound always · /sound off",
                          "error" if argument else "dim")
                return
            elif command == "/sound":
                try:
                    self.off_thread(sound.set_mode, argument)
                except OSError as error:
                    self.note(f"Couldn't save the sound setting: {error}", "error")
                    return
                self.note({"away": "Sound on while you're away from AGI", "always": "Sound on for every mention",
                           "off": "Sound off"}[argument])
            elif command == "/find":
                if "from:" in argument:
                    self.show_found(argument)
                else:
                    self.keep_place()
                    self.find(argument)
                    if argument or self.found:
                        self.show_found(argument or self.found[0], before=self.found[1] if self.found else None,
                                        below=True)
            elif command == "/catchup":
                self.show_catchup()
            elif command == "/settings":
                self.show_settings()
            elif command == "/update":
                self.update_check()
            elif command == "/backup":
                self.note("Saving a backup…", sticky=True)
                self.in_background(backup.create, self.backup_saved)
            elif command == "/whatsnew":
                self.show_release()
            elif command == "/decisions":
                self.show_decisions()
            elif command == "/claims":
                self.note("; ".join(f"{path} → {who}" for path, who in sorted(self.claims.items()))
                          or "No active claims.", until_key=True)
            elif command == "/export":
                path = self.export(argument)
                if path is None:
                    return
                folder = os.path.dirname(path).replace(os.path.expanduser("~"), "~", 1)
                self.note(f"Saved {os.path.basename(path)} · in {folder}", sticky=True)
            elif command == "/tasks":
                self.enter_rail() if self.rail_shown else self.show_board()
            elif command == "/todo" and argument.startswith("done "):
                if not self.finish_todo(argument[5:].strip()):
                    return
            elif command == "/todo" and (argument == "add" or argument.startswith("add ")):
                if not self.add_own_todo(argument[3:].strip()):
                    return
            elif command == "/todo" and argument:
                self.request_check(argument)
            elif command == "/todo":
                self.enter_todo()
            elif command == "/gates":
                self.show_gates()
            elif command == "/connect" and argument in ("claude", "codex"):
                self.connect_client(argument)
            elif command == "/connect":
                self.show_setup()
            elif command in ("/join", "/leave"):
                if not self.membership_command(command, argument):
                    return
            elif command == "/unclaim":
                if not self.unclaim(argument):
                    return
            elif command == "/secret":
                if not self.secret_entry(argument):
                    return
            elif command == "/remove":
                if not self.remove(argument):
                    return
            elif command == "/who" and argument == "test claude":
                if not self.delivery_test():
                    return
            elif command == "/who":
                self.show_read("who", "Who's here", self.who())
            elif command == "/help":
                self.help = True
            else:
                guess = difflib.get_close_matches(command, COMMANDS, n=1)
                hint = (f" · did you mean {guess[0]}?" if guess else " · ? lists commands") + \
                    " · start with // to send text beginning with /"
                self.note(f"Unknown command {command}{hint}", "error")
                return
        except (store.GuardBlocked, store.ClaimConflict, ValueError, OSError) as error:
            reason = error.strerror.lower() if isinstance(error, OSError) and error.strerror else str(error)
            self.note(f"Not sent: {reason} · your text is still here, press Enter to retry", "error", sticky=True)
            return
        if text not in self.history[-1:] and text.startswith("/"):
            self.history.append(text)
        if text.startswith("/"):
            self.interacted = False
        self.draft, self.cursor, self.history_pos, self.stash = "", 0, None, ""
        self.chips, self.stash_chips = {}, {}
        self.notes = [n for n in self.notes if n[1] != "error"]
        if getattr(self, "restore_after_submit", False):
            self.restore_after_submit = False
            self.restore_kept_draft()
        self.save_draft(now=True)
        if changed:
            try:
                self.refresh_data()
            except (ValueError, OSError) as error:
                self.note(f"Sent · the screen couldn't refresh yet: {error}", "error", sticky=True)


IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".avif")


def image_files(text):
    ""
    from urllib.parse import unquote, urlparse
    import shlex

    def image(word):
        word = word.strip()
        if word.startswith("file://"):
            word = unquote(urlparse(word).path)
        path = os.path.expanduser(word)
        return path if word and path.lower().endswith(IMAGE_SUFFIXES) and os.path.isfile(path) else None

    paths = []
    for line in text.strip().splitlines():
        whole = image(line.strip().strip("'\""))
        if whole:
            paths.append(whole)
            continue
        try:
            words = shlex.split(line)
        except ValueError:
            return []
        found = [image(word) for word in words]
        if not words or not all(found):
            return []
        paths += found
    return paths[:store.MAX_ATTACHMENTS]


def _copy(said, text):
    clipboard.copy(text)
    return said


def _read_clipboard():
    ""
    found = clipboard.read()
    if found and found[0] == "image":
        return "image", store.attach(found[1])
    return found


def _attach_file(path):
    data = pixbuf.file_png(path)
    if not data:
        raise ValueError(f"{os.path.basename(path)} couldn't be read as an image")
    return store.attach(data)


def on_wsl():
    ""
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        with open("/proc/sys/kernel/osrelease", encoding="utf-8") as release:
            return "microsoft" in release.read().lower()
    except OSError:
        return False


def link_command(path):
    ""
    chosen = os.environ.get("AGI_OPEN")
    if chosen:
        return [chosen, path]
    if re.match(r"https?://", path) and on_wsl():


        return ["explorer.exe", path]
    return ["xdg-open", path]


def _open_checks(request):
    return [item for item in store.list_todos() if item["source_id"] == request and item.get("follow_request")]


def _one_check(request):
    ""
    checks = _open_checks(request)
    if len(checks) > 1:
        numbers = ", ".join(f"T{item['id']}" for item in checks)
        raise ValueError(f"#{request} has several checks ({numbers}); change them in /todo")
    return checks[0] if checks else None


def _add_check(request, project, due_at, commit, note):
    ""
    holder = next((task["owner"] for task in store.list_tasks() if task["id"] == request and task["state"] == "claimed"),
                  None)
    if holder is None:
        raise ValueError(f"Nobody holds #{request} now; a check follows whoever holds it")
    wait = f"gate:{gate_reminders.project_id(project)}:{commit}" if commit else None

    label = gate_reminders.display_name(gate_reminders.project_id(project)) if commit else project
    when = f"when {commit[:7]} reaches {label} main" if commit else f"at {time.strftime('%H:%M', time.localtime(due_at))}"
    existing = _one_check(request)
    if existing is not None:
        changes = {}
        if due_at != existing.get("due_at"):
            changes["due_at"] = due_at
        if wait != existing.get("wait_for"):
            changes["wait_for"] = wait
        if label != existing.get("project"):
            changes["project"] = label
        if note and (note, note) != (existing.get("title"), existing.get("next_action")):
            changes.update(title=note, next_action=note)
        if not changes:
            return f"T{existing['id']} already checks #{request} {when}"
        item = store.update_todo(store.USER, existing["id"], existing["revision"], **changes)
        return f"T{item['id']} now checks #{request} {when}"
    item = store.add_todo(store.USER, request, label, note or f"Check on #{request}", holder,
                          note or "See where it stands", next_actor=holder, due_at=due_at, wait_for=wait,
                          follow_request=True, name=f"Check #{request}")
    return f"T{item['id']} checks #{request} {when}, with whoever holds it then"


def _cancel_check(request):
    check = _one_check(request)
    if check is None:
        raise ValueError(f"No open check on #{request}")
    store.complete_todo(store.USER, check["id"], check["revision"], "Cancelled")
    return f"Cancelled T{check['id']}"


def question(todo):
    ""
    return todo.get("asked_id") if todo.get("asked_id") is not None else todo.get("source_id")
