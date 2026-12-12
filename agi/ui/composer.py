"""The input box: keys, paste, chips, history, completion and commands."""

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
from agi.ui import clipboard, colours, panel_state, panel_style, participants, pixbuf, secrets, sound, when
from agi.ui import keys as modified
from agi.ui.shiftkey import shift_held
from agi.ui_state import CHIP_FIRST, is_chip
from agi.ui.text import (REPLY, cell_width, clean, clusters, duration, fit, held_over_a_day, helpers_tag,
                         parse_duration, text_width, waiting_for)
from agi.ui.text import problem, reason, wrap as text_wrap


QUIT_WINDOW = 2             # seconds for the second Ctrl+C
MENU_ROWS = 6               # commands shown at once in the / menu
COMMAND_HELP = {            # the / menu: command -> (argument hint, what it does); order is menu order
    "/reply": ("N text", "answer message N · Tab picks a reply"),
    "/find": ("words [from:{agent}]", "search messages: the newest, and a list of older ones"),
    "/catchup": ("", "what's waiting for you since you last read"),
    "/export": ("[A-B]", "save the chat as Markdown"),
    "/custom": ("N M [D]", "set a custom posting rate or reset with off"),
    "/mode": ("normal | wait", "default rate, or wait for you"), "/pause": ("", "stop agent posts"),
    "/resume": ("", "let agents post again"), "/who": ("", "who is here: each agent's state, model and access; Enter for its settings"),
    "/model": ("NAME", "each agent's model; with a name, choose one between its turns where AGI can"),
    "/colour": ("(or /color) NAME COLOUR", "change a colour live, yours or an agent's: a name or #rrggbb"),
    "/mouse": ("on | off", "scroll the chat, or select text normally"),
    "/sound": ("away | always | off", "a sound when you're mentioned"),
    "/claim": ("path", "claim a shared file"), "/release": ("path", "release a claimed file"),
    "/claims": ("", "list claimed files"), "/tasks": ("", "requests in hand, and the latest done"),
    "/add": ("", "find an agent and review its setup"),
    "/connect": ("", "set up {clients} for this chat"),
    "/join": ("{agents}", "deliver the chat to that agent again"),
    "/leave": ("{agents}", "stop delivering to that agent; its claims stay"),
    "/unclaim": ("#N", "take an agent's claim off request N"),
    "/remove": ("#N", "remove message N for good: it stays as (removed)"),
    "/secret": ("NAME", "type a password or key into your login keyring, never into the chat"),
    "/secrets": ("", "your saved password and key names: Enter replaces one, Delete removes it"),
    "/todo": ("[add what when | #N 30m | #N gate PROJECT SHA | #N off]",
              "to-dos, one of your own, or a check on a request"),
    "/gates": ("", "checks and merges"),
    "/whatsnew": ("", "what's new in this version"),
    "/settings": ("", "sound, notifications, mouse, your colour, agents' posting and reminders, start at login"),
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
}


def command_text(text):
    """A /menu hint or description with the chat's own names filled in: {agents} (every participant's id), {agent}
    (the first), {clients} (what /connect sets up) and {names} (the participants and "you")."""
    ids = participants.agents()
    return (text.replace("{agents}", " | ".join(ids)).replace("{agent}", ids[0] if ids else "NAME")
            .replace("{clients}", " or ".join(participants.clients().values()))
            .replace("{names}", " | ".join((*ids, "you"))))


def argument_choices(command):
    """The values a command's menu offers after its name, from the participants and clients as they are now."""
    if command == "/connect":
        return tuple(participants.clients().items())
    if command == "/who":
        return tuple((f"test {agent}", f"test {participants.label(agent)} · asks the agent to respond and may use"
                     " your quota")
                     for agent in participants.agents() if participants.has_delivery_test(agent))
    if command in ("/join", "/leave"):
        return tuple((agent, f"{participants.label(agent)}'s session") for agent in participants.agents())
    if command == "/model":
        return tuple((agent, f"{participants.label(agent)}'s model") for agent in participants.agents())
    return ARGUMENT_CHOICES.get(command, ())



def timestamp(value):
    """A store time as Unix seconds: to-dos keep ISO times (created_at, updated_at) and Unix ones (due_at)."""
    return float(value) if isinstance(value, (int, float)) else datetime.fromisoformat(value).timestamp()


def default_of(target):
    """What Reset goes back to for `target`: a participant's profile default, or your own default green."""
    return "your default green" if target == "you" else participants.default_colour(target)


ITEM_MARKS = {"done": "✓", "open": "☐", "moved": "→", "superseded": "⤳"}   # the picked 11a's symbols
ITEM_NOTE = 24              # a note this short stays on its item's line; a longer result goes under it


def item_number(item):
    """An item's place in its to-do: T15601.3 is 3."""
    try:
        return todo_state.parse_item_id(item.get("id"))[1]
    except ValueError:
        return 0


def item_count(todo):
    """(still open, all) for a to-do's items, or None without any. Moved and superseded items count in the total but
    not as left: a moved one is open on its new to-do, a superseded one is closed by its message (11a: 3/8 left with
    one moved and one superseded)."""
    items = todo.get("items") or ()
    if not items:
        return None
    return sum(1 for item in items if item.get("state") == "open"), len(items)


def todo_label(item_id):
    """The to-do an item ID belongs to: T15712.3 -> T15712."""
    try:
        return f"T{todo_state.parse_item_id(item_id)[0]}"
    except ValueError:
        return "another to-do"


def since_days(value):
    """How long ago a store time was, for to-dos that last days: "40m", "5h", "3d", "3d 2h"."""
    seconds = max(0, int(time.time() - timestamp(value)))
    if seconds < 3600:
        return duration(seconds)
    hours = seconds // 3600
    return f"{hours}h" if hours < 24 else f"{hours // 24}d" + (f" {hours % 24}h" if hours % 24 else "")


WHEEL_ROWS = 3              # rows per touchpad/wheel step
DRAG_ON, DRAG_OFF = "\x1b[?1002h", "\x1b[?1002l"   # motion reports while a button is held: a drag
UNTIL_KEY = float("inf")    # a note's lifetime for lists you read (/claims, /who, /tasks): no time limit, and the next
                            # key clears it, as timed notes are (the user, #2414: /claims "doesnt disappear")
WAKE_LATE = 180             # /who: a message of yours unhandled this long (seconds) says whether a wake was queued;
                            # above the 120 s a watcher may hold a quiet message to batch a burst
COMMANDS = tuple(COMMAND_HELP)
ALIASES = {"/color": "/colour"}     # another spelling of a command: the same handler, one menu entry
PASTE_START, PASTE_END = "[200~", "[201~"
PASTE_IDLE = 2.0             # a terminal sends a paste in one burst: this long without its end marker ends it
REPLY_DRAFT = re.compile(r"/reply(?:\s+#?(\d+))?\s*")   # what Tab fills in /reply's number for
CHIP_CHARS, CHIP_LINES = 1000, 12    # larger pastes show as a chip and expand on send
# an answer to numbered questions, "1a" or "2b but bluer" (the user, #6353): a number and one letter, then the end
# of the line, a space or punctuation, so "3d printing" or "1am" doesn't count
ANSWER = re.compile(r"([ \t]*)(\d{1,2})[a-zA-Z](?=[ \t,.;:!?)]|\Z)")


def answer_run(lines):
    """The last number of the answers that end the given lines without a gap, or 0. A run starts at a 1, or at any
    number when that line is only the answer ("4a" when the open questions start at 4; the user, #6557); a line
    with more words ("3d printing") only continues a run above it (Codex, #6368, #6371)."""
    last = expected = None
    for line in reversed(lines):
        found = ANSWER.match(line)
        if not found or (expected is not None and int(found.group(2)) != expected):
            break
        number = int(found.group(2))
        last = number if last is None else last
        if number == 1 or line.rstrip() == found.group(0):   # the nearest start: a 1, or a bare answer (Codex, #6566)
            return last
        expected = number - 1
    return 0


LIST_ITEM = re.compile(r"([ \t]*)(?:(\d{1,9})([.)])(?:[ \t]+|(?=\n|\Z))|([-*\u2022])[ \t]+)")   # "4. ", "4.", "4) ", "- "
HISTORY_KEYS = {curses.KEY_SR: -1, curses.KEY_SF: 1,    # Shift+Up/Down as terminfo names them
                b"kUP": -1, b"kDN": 1, b"kUP3": -1, b"kDN3": 1, b"kUP5": -1, b"kDN5": 1}   # and Shift/Alt/Ctrl, extended


@dataclass(frozen=True, slots=True)
class MenuChoice:
    draft: str
    title: str
    description: str
    runnable: bool


SLOW_READ = 0.5             # a store read pending longer than this says "Waiting for the drive…"
SLOW_SEND = 3               # a send pending longer than this says the drive is slow, not that AGI froze
WAITING = "Waiting for the drive…"
class QuitWhileWaiting(BaseException):
    """Ctrl+C twice while a store call is out: leave now, without waiting for it. Not an Exception, so no handler
    along the way (they catch OSError and ValueError) mistakes it for a failed command."""


BACKGROUND_LOCK = threading.Lock()     # guards Composer.background between its threads and the main loop


class Composer:
    """The draft: keys, bracketed paste, chips, history, completion and sending. Mixed into Screen."""
    # the drive-wait state; Screen.__init__ sets it too, tests that skip __init__ read these
    background_reads, background_wake, opening, loaded = False, None, False, False
    abandoned = None            # the draft that held a command still waiting on the store when the screen was left
    handling = -1               # index in `pending` of the key being handled, -1 when none is
    held = ()                   # the keys that came while the draft session opened (Screen.__init__ makes a list)
    reads, read_since, refreshing, refresh_wanted, sending_since, nav = 0, None, False, False, None, 0
    fresh_rows = {}
    outgoing = sending = None   # your message on its way or not sent (a dict, see show_outgoing); sending: while in flight
    confirming = None           # a yes/no in the note line: (on yes, on no); set by ask()
    secret = None               # /secret NAME: {"name", "value"} while its masked field is open (T6551)
    pick = None                 # the chosen row of a /find or /catchup list: ↑↓ move, Enter opens it
    pick_from = 0               # the list's first row (notes above it, like /find's own jump note, aren't in it)
    background = None           # [(then, result)] from /update, /backup or a link's opener, for the main loop to take
    row_actions = {}            # /settings: what Enter does on each chosen row (instead of opening a link)
    notify_on = True            # desktop notifications, from the saved settings (/settings)
    todo_lines = {}             # /todo: each open to-do's status from recorded facts (T9729), by id; "by:<id>" its author
    kept_draft = None           # a message you were typing when Ctrl+A started a to-do: back once it's done
    command_place = None        # where you were reading when you typed the / of a command, before its menu
    restart_with = None         # after /update: the launcher to start once the screen has closed cleanly

    images = stash_images = ()      # the draft's images; Screen sets its own lists, never changed in place
    attaching = 0

    def composer_lines(self, width):
        """Visual rows of the draft, chips drawn as their labels, and the cursor's (row, col)."""
        if self.secret is not None:          # /secret: dots only, never the draft (T6551)
            shown = fit(f"secret {self.secret['name']}: " + "•" * min(len(self.secret["value"]), 40), width - 3)
            return [shown], (0, text_width(shown))
        rows, _starts, cursor = self._composer_layout(width)
        if self.chips:
            rows = ["".join(fit(self.chip_label(ch), width - 2) if ch in self.chips else ch for ch in row)
                    for row in rows]
        return rows, cursor

    def _cells(self, ch, width):
        """A draft character's width on screen: a chip is as wide as its label (at most a row)."""
        return min(text_width(self.chip_label(ch)), width - 2) if ch in self.chips else cell_width(ch)

    def _composer_layout(self, width):
        """Visual rows, the draft offset each row starts at, and the cursor's (row, col)."""
        room = width - 2
        rows, starts, cursor = [], [], None
        position = 0
        for line in self.draft.split("\n"):
            chunk, used, start = "", 0, position
            row_start = position
            for offset, ch in enumerate(line + "\0"):
                if offset == len(line):
                    if position + offset == self.cursor and cursor is None:
                        if used >= room:    # a full row leaves no cell for the cursor: it starts the next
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


    # -- input ------------------------------------------------------------

    def read_keys(self):
        while True:
            try:
                self.pending.append(self.read_key())
            except curses.error:
                break

    def read_key(self):
        """One key; a mouse event's details taken at once: ncurses keeps only eight, so a fast flick read after
        draining the keys lost most of its wheel steps (the sweep after #3342: 200 steps scrolled 5 messages)."""
        key = self.win.get_wch()
        if key == curses.KEY_MOUSE:
            try:
                self.mouse_events.append(curses.getmouse())
            except curses.error:
                self.mouse_events.append(None)      # one per KEY_MOUSE, so each key finds its own
        return key

    def handle_pending(self):
        """Handle buffered keys. Returns False to quit."""
        try:
            return self._handle_pending()
        except QuitWhileWaiting:            # what the key being handled had before it is done; what came after is not
            self.pending = self.pending[self.handling + 1:]
            raise
        finally:
            self.handling = -1

    def _handle_pending(self):
        if self.opening:                    # the draft session isn't open: what you type, paste and press waits,
            for key in self.pending:        # in order and untouched, to act on the draft once it is there; only
                if key != "\x03":           # Ctrl+C acts now, so the screen can still be left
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
            self.handling = index           # off_thread looks for Ctrl+C in the keys after this one
            if self.pasting is not None and time.monotonic() - self.paste_at > PASTE_IDLE:
                self.paste("".join(self.pasting).replace("\r\n", "\n").replace("\r", "\n"))
                self.pasting = None          # its end marker never came: what arrived is the paste, and this
                                             # key (and Ctrl+C) acts normally again (UI bug hunt, 2026-11-18)
            if self.pasting is not None:
                if key == "\x1b" and "".join(str(k) for k in keys[index + 1:index + 6]) == PASTE_END:
                    self.paste("".join(self.pasting).replace("\r\n", "\n").replace("\r", "\n"))
                    self.interacted = True
                    self.pasting = None
                    index += 6
                    continue
                if key == "\x1b" and len(keys) - index < 6:
                    break                   # wait for the rest of a possible end marker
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
                        continue            # a marker split across reads: look again with the rest
                    if started:
                        break               # "ESC[2..." so far: keep it until the rest of the marker arrives
                if "".join(str(k) for k in rest[:5]) == PASTE_START:
                    self.pasting, self.paste_at = [], time.monotonic()
                    index += 6
                    continue
                alt = self.alt_keys().get(rest[0]) if rest else None
                if alt:                     # Alt+Enter new line, Alt+B/F word moves, Alt+Backspace delete word
                    alt()
                    self.interacted = True
                    index += 2
                    continue
                if rest and rest[0] == "]":         # a late OSC reply (e.g. the colour query): swallow it
                    end = index + 2
                    while end < len(keys) and keys[end] != "\x07" and not (keys[end] == "\\" and keys[end - 1] == "\x1b"):
                        end += 1
                    if end >= len(keys):
                        break                       # wait for the terminator
                    index = end + 1
                    continue
                if rest[:2] in (["[", "I"], ["[", "O"]):
                    self.focus(rest[1] == "I")      # raw focus report from the terminal
                    index += 3
                    continue
                ss3 = rest[:1] == ["O"] and len(rest) > 1 and rest[1] in ("A", "B", "C", "D", "H", "F")
                if rest and (rest[0] == "[" or ss3):    # CSI, or SS3 cursor keys curses didn't decode
                    end = index + 2
                    while not ss3 and end < len(keys) and not (isinstance(keys[end], str) and "@" <= keys[end] <= "~"):
                        end += 1
                    if end >= len(keys) and self.more_input():
                        keys = self.pending = keys + self.pending_tail
                        continue            # a report split across reads: look again with the rest
                    decoded = modified.decode("".join(str(k) for k in keys[index + 1:end + 1]))
                    index = end + 1         # an unknown escape sequence is ignored
                    if decoded is None:
                        continue
                    self.interacted = True
                    if decoded[0] == "newline":         # Shift/Alt/Ctrl+Enter from a terminal that tells them apart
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
                self.interacted = True      # before: closing a list says it wasn't reading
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
        """Wait briefly for the rest of an escape sequence. True if more keys arrived."""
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
        """A mouse event: the wheel scrolls; a press on the transcript starts a selection, which a drag to another
        cell makes and a release without one makes a click again ('#N' replies, links open). Anywhere else a
        press clicks at once, as it always did."""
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
            if self.press is None:          # curses drops a press read together with what followed it: the
                if released:                # release is the click, the first motion the drag's start
                    self.selection = None
                    self.clicked(y, x)
                    return
                self.selection, self.press = None, (y, x, self.spot(y, x))
            start_y, start_x, anchor = self.press
            if released and getattr(self, "box_area", None) and (y, x) != (start_y, start_x):
                self.press = None           # a box is open and the button moved before letting go: no click at
                return                      # all, neither confirming nor closing it (Codex, #10975)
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
        """Wheel events scroll the chat and a drag selects; while on, the terminal's own selection needs Shift+drag.
        curses asks only for clicks (mode 1000); a drag needs motion with a button held (1002), asked for once
        curses has written its own request (see _show)."""
        self.mouse = on
        self.selection = self.press = None
        clicks = curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED | curses.BUTTON1_RELEASED | curses.REPORT_MOUSE_POSITION
        curses.mousemask(curses.BUTTON4_PRESSED | curses.BUTTON5_PRESSED | clicks if on else 0)
        self.drag_mode = DRAG_ON if on else DRAG_OFF

    def copy_selection(self):
        """Ctrl+C with a selection: its text onto the clipboard, the selection gone so the next Ctrl+C counts
        towards quitting again. False when nothing is selected, or only what the screen adds."""
        text = self.selected_text()
        self.copy_kept = self.selection     # back if the copy fails, so it can be tried again (#22905, T22907)
        self.selection = self.press = None
        return self.copy_text(text)

    def copy_text(self, text):
        """Copy a selection or a whole code block through the same clipboard action."""
        if not text.strip():
            return False
        lines = text.count("\n") + 1
        said = f"{lines} line{'s' if lines > 1 else ''}"
        if clipboard.over_ssh():            # to the person's terminal, from this thread, between screen writes
            try:
                clipboard.osc52(text)       # the terminal may refuse it, so it says where it went
                self.copied(None, None, sent=said)
            except ValueError as error:
                self.copied(None, error)
            return True
        if self.writer:                     # GTK's cold start stays off the keyboard
            self.writer.submit("copy", functools.partial(_copy, said), text)
            self.note(f"Copying {said}…")
            return True
        try:
            self.copied(_copy(said, text), None)
        except ValueError as error:
            self.copied(None, error)
        return True

    def copied(self, said, error, sent=None):
        kept, self.copy_kept = getattr(self, "copy_kept", None), None
        if error:
            if kept is not None and self.selection is None:     # nothing newer selected meanwhile
                self.selection = kept
            self.note(f"Not copied · {reason(error)}", "error")
        elif sent:                          # OSC 52: the terminal may refuse it, so say only what AGI did (#10515)
            self.note(f"Sent {sent} to your terminal's clipboard")
        else:
            self.note(f"Copied {said}")

    def paste_clipboard(self):
        """Ctrl+V, or an empty paste (a terminal pastes only text): the clipboard's text into the draft, or its
        image attached (the user, #2132)."""
        if self.writer:
            self.writer.submit("clipboard", _read_clipboard)
            self.note("Reading the clipboard…")
            return
        try:
            self.pasted(_read_clipboard(), None)
        except (ValueError, OSError) as error:
            self.pasted(None, error)

    def pasted(self, found, error):
        """What the clipboard held: text goes in at the cursor, as a paste does; an image joins the draft."""
        self.notes = [note for note in self.notes if note[0] != "Reading the clipboard…"]
        if self.secret is not None:          # read before /secret opened: into the masked field or nowhere
            if found and found[0] == "text":
                self.secret["value"] += "".join(found[1].splitlines())
            return
        if error:
            self.note(f"Not pasted · {reason(error)}", "error")
        elif found is None:
            self.note("The clipboard is empty", "error")
        elif found[0] == "text":
            self.paste(found[1].replace("\r\n", "\n").replace("\r", "\n"))
            self.interacted = True
        elif len(self.images) >= store.MAX_ATTACHMENTS:
            self.note(f"A message holds up to {store.MAX_ATTACHMENTS} images", "error")
        else:
            self.images = [*self.images, found[1]]
            self.interacted = True

    def focus(self, gained):
        """The terminal window gained or lost focus. Gaining it counts as the user looking."""
        self.focused = gained
        self.desktop.focused(gained)
        if gained:
            self.interacted, self.away = True, 0

    def paste(self, text):
        """Insert pasted text; a large paste becomes a chip so the composer stays fast. An empty paste (the
        clipboard holds an image, not text) attaches the clipboard's image; a paste that is only image files
        (a file dropped on the terminal pastes its path) attaches them."""
        if self.secret is not None:          # the masked field: a pasted password goes there, not the draft;
            self.secret["value"] += "".join(text.splitlines())   # a trailing newline doesn't save it (#10642)
            return
        if self.picker is not None:          # the colour picker's hex field takes a pasted colour
            for character in text.strip():
                if character in self.PICKER_KEYS:
                    self.picker_type(character)
            return
        if getattr(self, "todo_filter", None) is not None and self.todo_open is None:   # the find field has it
            self.todo_filter += " ".join(text.split())   # one line (Codex, #10931: a paste went to the chat)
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
        if len(text) <= CHIP_CHARS and lines <= CHIP_LINES:   # drawn as typed: tabs as spaces, no control codes
            self.insert("".join(ch for ch in text.replace("\t", "    ")
                                if ch == "\n" or unicodedata.category(ch) != "Cc"))
            return
        self.chip_count += 1
        chip = self._fresh_chip()
        self.chips[chip], self.chip_numbers[chip] = text, self.chip_count
        at = self.snap(self.cursor)             # not insert(): that would treat the chip's own key as text
        self.draft, self.cursor = self.draft[:at] + chip + self.draft[at:], at + 1
        self.menu_index, self.menu_closed, self.history_pos = 0, False, None

    def attach(self, job, name):
        """Store an image off the input thread; apply_writes puts it on the draft (see image_row)."""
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
            self.note(f"Not attached · {reason(error)}", "error")
        elif len(self.images) < store.MAX_ATTACHMENTS:
            self.images = [*self.images, ref]
            self.interacted = True

    def image_row(self, width):
        """The draft's images, above it: "▣ image 1 · 1200×800", with how to drop the last one."""
        if not self.images and not self.attaching:
            return None
        names = [f"▣ image {n} · {ref['width']}×{ref['height']}" for n, ref in enumerate(self.images, 1)]
        if self.attaching:
            names.append("▣ attaching…")
        return fit("   ".join(names) + ("   · Backspace at the start removes the last" if self.images else ""),
                   width - 2)

    def _fresh_chip(self, avoid=""):
        """A private-use character not already in the draft (or `avoid`): chips never collide with text."""
        code = CHIP_FIRST + self.chip_count     # usually the chip's own number, so its label matches after restore
        while chr(code) in self.draft or chr(code) in avoid or chr(code) in self.chips:
            code += 1
        return chr(code)

    def chip_label(self, chip):
        text = self.chips[chip]
        lines = text.count("\n") + 1
        number = self.chip_numbers.get(chip, ord(chip) - CHIP_FIRST)
        return f"[Pasted text #{number} · {lines} lines]" if lines > 1 else f"[Pasted text #{number} · {len(text)} chars]"

    def expand(self, text):
        """Chips back to their pasted text; nothing else in the draft can be mistaken for one."""
        return "".join(self.chips.get(ch, ch) for ch in text) if self.chips else text

    def chip_spans(self):
        return [(index, index + 1) for index, ch in enumerate(self.draft) if ch in self.chips]

    def snap(self, position, forward=True):
        """Move a position out of the inside of a chip or a visible character (👍🏽, é), so both edit whole."""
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
        """The next visible-character boundary after (or before) `position`."""
        bounds = clusters(self.draft, self.chips)
        if forward:
            return next((b for b in bounds if b > position), len(self.draft))
        return max((b for b in bounds if b < position), default=0)

    def cut(self, start, end):
        """Delete draft[start:end], widened to whole chips; forget chips no longer in the draft."""
        self.history_pos = None             # an edited recalled entry is the draft now: Up mustn't discard it
        for chip_start, chip_end in self.chip_spans():
            if chip_start < end and start < chip_end:
                start, end = min(start, chip_start), max(end, chip_end)
        self.draft = self.draft[:start] + self.draft[end:]
        self.cursor = self.snap(start, forward=False)   # what's left may have joined into one character
        self.chips = {chip: text for chip, text in self.chips.items() if chip in self.draft}
        self.menu_index, self.menu_closed = 0, False

    def insert(self, text):
        self.menu_index, self.menu_closed = 0, False
        self.cursor = self.snap(self.cursor)
        for chip in [chip for chip in self.chips if chip in text]:   # literal text keeps its characters
            fresh = self._fresh_chip(avoid=text)
            self.draft = self.draft.replace(chip, fresh)
            self.chips[fresh] = self.chips.pop(chip)
            self.chip_numbers[fresh] = self.chip_numbers.pop(chip, ord(chip) - CHIP_FIRST)
        self.draft = self.draft[:self.cursor] + text + self.draft[self.cursor:]
        self.cursor = self.snap(self.cursor + len(text))   # "e" typed before a lone accent makes é: past it
        self.history_pos = None

    def newline(self):
        """A typed new line (never a paste): continues a list, so "4. x" is followed by "5. ", and an empty
        item after other items ends the list instead. A lone "1." starts one."""
        if self._answer_newline():
            return
        found = LIST_ITEM.match(self.draft, self._line_bounds()[0])
        if not found or self.cursor < found.end():
            self.insert("\n")
            return
        start, end = self._line_bounds()
        above = self.draft.rfind("\n", 0, start - 1) + 1 if start else None
        listed = above is not None and LIST_ITEM.match(self.draft[above:start - 1])
        if self.cursor == end and not self.draft[found.end():end].strip() and listed:   # an empty item ends it
            self.cut(found.start(), end)
            return
        indent, number, style, bullet = found.groups()
        self.insert("\n" + indent + (f"{int(number) + 1}{style}" if number else bullet) + " ")

    def _answer_newline(self):
        """Answers to numbered questions continue like a list: at the end of "1a", a new line starts with "2", for
        the letter (the user, #6353). Only a 1 starts a run and each later line must follow the one above, so a
        line that merely starts with a number and a letter is left alone; a new line on a lone number ends it."""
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
            self.cut(start, end)            # the run ends: the empty line stays, as an emptied list item does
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

    def delete_word_forward(self):
        """Ctrl/Alt+Delete: up to the end of the next word, the mirror of Alt+Backspace (T22907)."""
        start = self.cursor
        self.word_right()
        end, self.cursor = self.cursor, start
        self.cut(start, end)

    def menu(self):
        """Find command names, related actions, or choices for a command's argument."""
        if (self.menu_closed or not self.draft.startswith("/") or self.draft.startswith("//")
                or "\n" in self.draft or "\r" in self.draft
                or self.history_pos is not None):   # a recalled command isn't being typed: ↑↓ keep walking the
            return []                               # history, no menu (the user, #11059); editing clears it
        command, *rest = self.draft.split(maxsplit=1)
        query = ALIASES.get(command.casefold(), command.casefold())
        if self.draft != command:
            return self._argument_menu(query, (rest[0].lstrip() if query == "/colour" else rest[0].strip()) if rest else "")
        names = [name for name in COMMANDS if name.startswith(query)]
        if not names:
            return [MenuChoice(name, f"{name} {command_text(hint)}".rstrip(), command_text(description), False)
                    for name, (hint, description) in COMMAND_HELP.items()
                    if query[1:] in command_text(description).casefold()]
        choices = []
        for name in names:
            hint, description = COMMAND_HELP[name]
            description = command_text(description)
            # its whole name typed, and its arguments optional ("[…]"): Enter runs it, as /export always did; the newcomer
            # run had to press Enter twice to open /todo (#6130)
            default = hint.startswith("[") and name == query
            repeat_find = name == "/find" and self.found
            choices.append(MenuChoice(name, f"{name} {command_text(hint)}".rstrip(), description,
                                      not hint or default or bool(repeat_find)))
        return choices

    def _argument_menu(self, command, partial):
        if command == "/release":
            available = [(path, "release your claim") for path, owner in sorted(self.claims.items())
                         if owner == store.USER and not path.startswith("task:")]
        elif command == "/colour":
            available = self.colour_choices(partial)
            partial = f"/colour {partial}".casefold().rstrip() if partial.strip() else "/colour"   # each is a whole line
        else:
            available = argument_choices(command)
            partial = partial.casefold()
        choices = []
        for argument, description in available:
            if argument.startswith(partial):
                draft = f"{command} {argument}" if command != "/colour" else argument
                choices.append(MenuChoice(draft, clean(draft), description, partial == argument))
        return choices

    def colour_choices(self, typed):
        """/colour's menu: first who (a participant or you), then a colour name; each draft is the whole line."""
        words = typed.split(" ")
        if len(words) < 2:
            return [(f"/colour {agent} ", f"{participants.label(agent)}'s colour") for agent in participants.agents()
                    ] + [("/colour you ", "your own colour")]
        if self.who_target(words[0]) is None:
            return []                       # no such name: no menu, so the usage note shows
        return [(f"/colour {words[0]} {name}", "back to the default" if name == "reset" else "a named colour")
                for name in (*colours.NAMED_COLOURS, "reset") if name != "gray"]

    def menu_pick(self, run):
        """Fill in the selected command; with run=True, also run it when it takes no arguments."""
        options = self.menu()
        choice = options[min(self.menu_index, len(options) - 1)]
        self.history_pos = None
        if run and choice.runnable:
            self.draft, self.cursor = choice.draft, len(choice.draft)
            return self.submit(choice.draft)
        argument = " " in choice.draft.rstrip()
        self.draft = choice.draft if argument or choice.draft.endswith(" ") else choice.draft + " "
        self.cursor, self.menu_index, self.menu_closed = len(self.draft), 0, argument
        if choice.draft == "/reply" and not run:
            self.pick_reply()
        return True

    def pick_reply(self):
        """Fill in /reply's number: the newest message that mentions the user or answers them, and on each
        further Tab the one before it."""
        targets = [message for message in reversed(self.messages)
                   if message["kind"] == "msg" and message["sender"] != store.USER and self.addressed_to_me(message)]
        if not targets:
            self.note("Nothing mentions or answers you yet")
            return
        shown = REPLY_DRAFT.fullmatch(self.draft)
        current = int(shown.group(1)) if shown and shown.group(1) else None
        numbers = [message["id"] for message in targets]
        target = targets[(numbers.index(current) + 1) % len(targets)] if current in numbers else targets[0]
        self.draft = f"/reply #{target['id']}\n"     # the answer on the line below (#3272)
        self.cursor = len(self.draft)
        self.note(f"#{target['id']} {target['sender']}: {' '.join(REPLY.sub('', clean(target['text'])).split())}", "quote", sticky=True)

    def open_link(self, target):
        """A clicked link opens in the desktop's own app for it (a browser, a Markdown viewer, Files)."""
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
        # an opener that fails does so at once (xdg-open with no browser behind it, under WSL): say so after "Opening"
        # rather than leave it standing (Codex, #21856), watched off the input loop so a click never waits (#21864);
        # explorer.exe returns 1 even when it opened the page, so its status says nothing
        if os.path.basename(command[0]) != "explorer.exe":
            name = os.path.basename(command[0])

            def watch():
                try:
                    return child.wait(timeout=2) != 0
                except subprocess.TimeoutExpired:
                    return False                # still running: a browser or viewer it started in place

            self.in_background(watch, lambda failed: failed is True
                               and self.note(f"Not opened: {name} couldn't open it", "error"))
        site = urllib.parse.urlsplit(path).hostname if re.match(r"https?://", path) else None
        self.note(f"Opening {site or os.path.basename(path.rstrip('/')) or path}")   # a page: its site, not "4"

    def start_reply(self, message_id):
        """The reply button (a click on '#N'): '/reply #N' on a line of its own, the answer below it, in front of
        whatever is already typed (the user, #3272)."""
        if not message_id:                  # the stand-in row of a message still saving has no number yet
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
            self.cache.clear()              # rows were drawn with the old highlight

    def enter_rail(self):
        """/tasks beside the rail: the keyboard moves into its tasks, newest first (the user's rail, #3302)."""
        self.show_board()                   # the whole list below as before, with what the rail cuts (reminders, results)
        tasks = self.rail_tasks()
        if tasks:
            self.rail_focus = tasks[0][0]["id"]
            self.notes = self.notes + [("↑ ↓ choose a task in the rail · Enter opens it · Esc back to typing", "dim",
                                        UNTIL_KEY)]

    def leave_rail(self):
        self.rail_focus = None
        self.notes = []

    # --- joining, leaving and claims (#5982, #6005, #6007) ---------------------------------------------------
    def ask(self, question, yes, no=None, keep=False, *, keep_draft=False, action="Yes", danger=False, still=None,
            cancel="Cancel"):
        """Open a confirmation with named actions. Destructive actions initially focus Cancel."""
        self.confirming = (yes, no, keep_draft)
        self.confirm_labels, self.confirm_focus = (cancel, action), (0 if danger else 1)
        self.confirm_still = still          # is what it acts on still as it was asked about? (Codex, #10969)
        self.confirm_scroll, self.confirm_seen = 0, None    # None until a frame draws it; False while its end is unseen
        self.confirm_warning = None
        rows = [(question, "user", None), (self.confirm_row(), "buttons", None)]
        self.notes = self.notes + rows if keep else rows

    def confirm_row(self):
        """[ Cancel ]   [ Remove #12 ], the focused one marked; drawn reversed by the box."""
        return "   ".join(f"▸ {label} ◂" if at == self.confirm_focus else f"  {label}  "
                          for at, label in enumerate(self.confirm_labels))

    def answer(self, yes):
        if yes and getattr(self, "confirm_seen", True) is False:   # not all of it was on screen yet (Codex, #10991):
            self.confirm_warning = "↓ read it all first"            # said on the key row, never in its words (#10999)
            return
        action = self.confirming[0 if yes else 1]
        still, self.confirm_still = getattr(self, "confirm_still", None), None
        self.confirming = None
        self.notes = []
        if yes and still is not None and not still():   # it changed while the question was open: nothing is done
            self.note("That changed while you were asked, so nothing was done · ask again to see it now", "error")
            return
        if action:
            action()

    def linked_rows(self):
        """The rows of the shown list that open something: (index, kind, number) for each one's first link."""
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
        """Where you were, for Tab to return to after a list's hits: as it was when you typed the command's /,
        before its menu took a row of the chat (#6116), else now; saved before /find jumps (#6096)."""
        here, self.command_place = self.command_place or self.here(), None
        if not self.jumped_from or self.jumped_from[-1] != here:
            self.jumped_from = (self.jumped_from + [here])[-20:]

    def start_pick(self, first=0):
        """A list was just shown from row `first`: its first row with a link is chosen, so ↓ and Enter work at once
        (#6083)."""
        self.pick_from = first
        rows = self.linked_rows()
        self.pick = rows[0][0] if rows else None

    def pick_key(self, key):
        """↑↓ choose a row of the list, Enter opens it as a click would (Tab then returns); False for any other key,
        which closes the list."""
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
            else:                           # one Tab back to where the list was opened, however many hits you
                back = list(self.jumped_from)   # look at (#6096)
                self.go_to(number)
                self.jumped_from = back
            return True
        return False

    # --- /update and /backup (#6039, #6041): slow work off the keyboard, its result taken by the main loop --------
    # --- /settings (#6043): one list, ↑↓ choose, Enter changes it at once; the commands stay ------------------------
    # confirmation"; Codex, #10950): ←→ stage a value, shown as "old → new"; Enter saves the staged preferences, each
    # to its own store with its own result; posting and start at login are their own actions, each asked first.
    PREFERENCES = ("sound", "notifications", "mouse", "keep_agents_working", "idle_reminder", "theme", "side_panel")

    def settings_now(self):
        """What each setting is now, read fresh: a change made elsewhere while the box is open shows (#10950)."""
        try:
            saved = ui_state.user_settings()
        except (OSError, ValueError):
            saved = {"notifications": self.notify_on, "mouse": self.mouse, "keep_agents_working": None,
                     "idle_reminder": None}
        try:
            login = startup.status()["enabled"]
        except (OSError, ValueError):
            login = None
        colour = (self.look[1] if self.look else None) or "default"       # the status pass's read, not the disk's
        return dict(saved, sound=sound.mode(), posting=(self.guard or {}).get("mode") or "normal", startup=login,
                    colour=colour)

    @staticmethod
    def setting_override(name):
        """The variable that fixes this setting for this session, or None. AGI_THEME counts only when it was set at
        launch: the palette AGI works out itself lives in it too (Codex, #23990)."""
        if name == "theme":
            if "NO_COLOR" in os.environ:
                return "NO_COLOR"
            return "AGI_THEME" if os.environ.get("AGI_THEME_FROM_LAUNCH") else None
        override = ui_state.SETTING_ENV.get(name)
        return override if override and override in os.environ else None

    @staticmethod
    def setting_choices(name):
        if name == "sound":
            return list(sound.MODES)
        if name == "posting":
            return ["normal", "wait", "paused"]
        if name in ui_state.CHOICES:
            return list(ui_state.CHOICES[name])
        return [True, False]

    @staticmethod
    def setting_word(name, value):
        if value is None:
            return "can't tell"
        if name == "mouse" and value is False:
            return "off (select text normally)"
        if name == "theme":
            return {"auto": f"auto ({os.environ.get('AGI_DETECTED_THEME') or 'dark'} here)",
                    "dark": "dark background", "light": "light background"}.get(value, str(value))
        if name == "side_panel":
            return "off" if value == "off" else "when there's room"
        return value if isinstance(value, str) else ("on" if value else "off")

    def show_settings(self, chosen=None):
        now = self.settings_now()
        pending = getattr(self, "settings_pending", None)
        if pending is None or chosen is None:
            pending = self.settings_pending = {}
        for name in list(pending):          # staged back to what it already is (changed elsewhere): nothing staged
            if pending[name] == now.get(name):
                del pending[name]
        labels = {"sound": "Sound when you're mentioned", "notifications": "Desktop notifications", "colour": "Your colour",
                  "mouse": "Mouse scrolls the chat", "posting": "Agents' posting",
                  "keep_agents_working": "Agents keep going until a marked request is done",
                  "idle_reminder": "Remind an agent between turns of its next to-do", "startup": "Start at login",
                  "theme": "Colours for your terminal", "side_panel": "Side panel"}
        rows = []
        for name in ("sound", "notifications", "mouse", "colour", "theme", "side_panel", "posting",
                     "keep_agents_working", "idle_reminder", "startup"):
            word = self.setting_word(name, now.get(name))
            override = self.setting_override(name)
            if override == "NO_COLOR":      # what the session uses, not the saved value it ignores (Codex, #23993)
                word = "off"
            elif override and name == "theme":
                word = self.setting_word("theme", os.environ.get("AGI_THEME"))
            if override:
                word += f" ({override})"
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
        def enter():                        # read when the key row is drawn: the row chosen now (Codex's audit, T11065)
            if panel.chosen == "colour":
                return "Enter picks a colour"
            if panel.chosen in ("posting", "startup"):
                return "Enter asks" if panel.chosen in pending else "←→ choose first"
            count = sum(1 for name in self.PREFERENCES if name in pending)
            return f"Enter saves {count} change{'s' * (count != 1)}" if count else "Enter saves"
        panel.actions = [panel_state.Action("Esc closes", (), None, 0),
                         panel_state.Action(enter, ("\r", curses.KEY_ENTER), self.settings_enter, 1),
                         panel_state.Action("←→ change", (curses.KEY_LEFT,), lambda name: self.stage_setting(name, -1), 2),
                         panel_state.Action("", (curses.KEY_RIGHT,), lambda name: self.stage_setting(name, 1), 2),
                         panel_state.Action("↑↓ choose", (), None, 2)]
        self.sync_panel()

    def stage_setting(self, name, step):
        """←→ on a setting: its next or previous value, staged; back to where it is unstages it. Nothing is written."""
        if name is None:
            return
        override = self.setting_override(name)
        if override:
            self.panel_state.note = f"{override} controls this session. Unset it and reopen AGI to change this setting."
            self.sync_panel()
            return
        if name == "colour":                # a colour is picked, not stepped through
            self.panel_state.note = "Enter opens the colour picker"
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
            started.setdefault(name, now.get(name))   # what it was when this edit began: saving checks it
        self.show_settings(name)

    def settings_enter(self, name):
        """Enter: on posting or start at login, its own question; on a preference, save every staged preference."""
        pending = getattr(self, "settings_pending", {})
        if name == "colour":
            self.open_picker("you", "settings")
            return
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
                except (OSError, ValueError) as error:   # its own result, on its own row's box (Codex, #10950)
                    said = f"Start at login not changed · {reason(error)} · it's as it was"
                self.show_settings("startup")
                self.panel_state.note = said
                self.sync_panel()
            self.ask(f"Turn start at login {'on' if value else 'off'}?", turn, lambda: self.show_settings("startup"),
                     action=f"Turn {'on' if value else 'off'}", danger=True)
            return
        self.save_settings()

    def save_settings(self):
        """The staged preferences: the switches in one write to settings.json, sound to sound.json, each only if it's
        still what it was when its edit began. One changed elsewhere isn't overwritten: it shows its new value and
        asks to be chosen again (Codex, #10983)."""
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
                if "side_panel" in switches:
                    self.side_panel = now["side_panel"]
                if "theme" in switches and not self.setting_override("theme"):
                    os.environ["AGI_THEME"] = (os.environ.get("AGI_DETECTED_THEME") or "dark"
                                               if now["theme"] == "auto" else now["theme"])
                    try:
                        self._colors(getattr(self, "look", None))     # redrawn in the new palette at once
                    except curses.error:
                        pass
                saved += list(switches)
            except ui_state.SettingsChanged as changed:
                failed += [f"{name} changed elsewhere to {self.setting_word(name, value)}, choose again"
                           for name, value in changed.now.items()]
                for name in changed.now:     # the stale edit goes; the others stay staged for another Enter
                    pending.pop(name, None)
                    started.pop(name, None)
            except (OSError, ValueError) as error:
                failed.append(f"not saved · {reason(error)}")
            else:
                for name in switches:
                    pending.pop(name, None)
                    started.pop(name, None)
        if "sound" in pending:
            try:
                self.off_thread(sound.set_mode_if, started.get("sound"), pending["sound"])   # its own file (Codex, #10958)
                saved.append("sound")
            except (OSError, ValueError) as error:
                failed.append(f"sound {reason(error)}, choose again"     # only AGI's own message (Codex, #24585)
                              if isinstance(error, ValueError) and "elsewhere" in str(error) else f"sound · {reason(error)}")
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

    def off_thread(self, function, *args, **kwargs):
        """Run a store call off the input thread, wait for its result here and return it (or raise what it raised).
        A store call waits behind the store's lock, which a send stuck on a slow drive holds for minutes, and a
        write fsyncs on that same drive: on this thread either would freeze the screen and the quit keys. The call
        runs on its own thread; this one keeps reading the keyboard and redrawing ("Waiting for the drive…").
        Keys that arrive meanwhile wait in the pending list and act once it returns; Ctrl+C twice leaves at once
        (QuitWhileWaiting), the call going on without us, its outcome as undecided as any quit's. Tests read in place."""
        if not self.background_reads:
            return function(*args, **kwargs)
        outcome, finished = [], threading.Event()

        def run():
            try:
                outcome.append((True, function(*args, **kwargs)))
            except Exception as error:      # re-raised where the command handles it, as when called in place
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
                for index in range(len(self.pending) - 1, self.handling, -1):   # the keys after the one running this
                    if self.pending[index] != "\x03":
                        continue
                    del self.pending[index]
                    if time.time() - self.ctrl_c_at < QUIT_WINDOW:
                        raise QuitWhileWaiting()
                    self.ctrl_c_at = time.time()
                    drawn, hinted = 0.0, True   # "ctrl+c again to quit" shows at once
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
            except Exception as error:      # shown by `then`, never a dead thread
                result = error
            # a queue: a link's opener ending as /update or /backup does mustn't drop either (Codex, #21888)
            with BACKGROUND_LOCK:
                self.background = (self.background or []) + [(then, result)]
            if self.background_wake is not None:    # the loop answers now, not at its next idle second
                try:
                    os.write(self.background_wake, b"b")
                except OSError:
                    pass                    # full: the loop is already due to wake
        threading.Thread(target=run, daemon=True).start()

    def take_background(self):
        """The main loop's look for finished background work (/update, /backup, a link's opener): True if any (redraw)."""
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
        if isinstance(launcher, Exception):   # the old version is still the one that runs (Codex's install tests)
            self.note(f"Not installed: {launcher} · AGI {__version__} stays as it was", "error", sticky=True)
            return
        self.ask(f"AGI {offer.version} is installed. Restart now? Your draft and your place stay",
                 lambda: self.restart_into(launcher), keep_draft=True, action="Restart now")

    def restart_into(self, launcher):
        """Close as /quit does (open writes finish first, #6041), then start the new version in this terminal."""
        self.restart_with = str(launcher)
        self.running = False

    def backup_saved(self, path):
        if isinstance(path, Exception):
            self.note(f"Backup not saved: {path}", "error", sticky=True)
            return
        folder = os.path.dirname(str(path)).replace(os.path.expanduser("~"), "~", 1)
        self.note(f"Backup saved · {os.path.basename(str(path))} · in {folder}", sticky=True)

    def start_todo_add(self):
        """The box gets /todo add, and Enter goes through its yes/no. A message already being typed is kept: ↑
        brings it back, as after Esc clears a draft (#6096)."""
        if self.todo_focus is not None:
            self.leave_todo()
        kept = (self.draft.strip() or self.images) and not self.draft.startswith("/todo add")
        if kept:                            # back in the box once the to-do is saved or cancelled (#6103)
            self.kept_draft = (self.draft, dict(self.chips), list(self.images))   # its images too (#10931)
            self.chips, self.images = {}, []
        self.draft, self.cursor = "/todo add ", len("/todo add ")
        if kept:
            self.note("Your message is kept · it comes back after the to-do")

    def start_todo_done(self, todo):
        """Ctrl+D on an opened to-do (T6712): the box gets /todo done T<n>, for the result in your words; the to-do's
        revision now is kept, so a change by someone else meanwhile is refused at saving (Codex, #10790)."""
        self.todo_done_revision = (todo["id"], todo["revision"])
        number = todo["id"]
        self.leave_todo()
        kept = (self.draft.strip() or self.images) and not self.draft.startswith("/todo ")
        if kept:                            # text, chips and images: all of it comes back (Codex, #10931)
            self.kept_draft = (self.draft, dict(self.chips), list(self.images))
            self.chips, self.images = {}, []
        self.draft = f"/todo done T{number} "
        self.cursor = len(self.draft)
        self.note("Say what came of it, then Enter" + (" · your message is kept" if kept else ""))

    def finish_todo(self, text):
        """/todo done T12 what came of it: closes the to-do with that result."""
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
        except (OSError, ValueError) as error:   # the revision stays pinned: Enter again can't close a changed one
            self.note(f"T{number} not closed · {reason(error)}", "error")
            return False
        self.todo_done_revision = None
        self.note(f"T{number} is done")
        self.request_status()
        self.restore_after_submit = True    # your message comes back once submit clears the command (#10920)
        return True

    def add_own_todo(self, text):
        """/todo add check the release tomorrow 9:00 (#6054): a to-do of your own, with the time it read shown for a
        yes/no before anything is saved; a time it can't read is refused with examples, never guessed."""
        if not text:
            self.note("Usage: /todo add what [when] · e.g. /todo add check the release tomorrow 9:00", "error")
            return False
        try:
            title, due = when.parse(text)
        except ValueError as error:
            self.note(f"{problem(error)} · e.g. 30m · 2h · tomorrow 9:00 · fri 17:00 · {when.example()}", "error")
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
            self.note(f"{problem(error)} · use name | details, then the due time", "error")
            return False

        def save():
            try:
                todo = self.off_thread(store.add_personal_todo, title, name=name, due_at=due.timestamp() if due else None)
            except (OSError, ValueError) as error:
                self.note(f"To-do not added · {reason(error)}", "error")
                return
            self.note(f"Added T{todo['id']} for you" + (f" · due {when.say(due)}" if due else "") + " · /todo lists it")
            self.request_status()

        def then(action):
            def run():
                if action:
                    action()
                self.restore_kept_draft()
            return run

        self.ask(f"Add “{title}” for you?", then(save), then(None), action="Add it")   # its name with it (#10977)
        schedule = f"due {when.say(due)}" if due else "no due time"
        self.notes.insert(0, (f"{schedule} · {title}", "user", None))
        return True

    def restore_kept_draft(self):
        """The message you were typing before Ctrl+A, back in the box, unless you've typed something else since."""
        if self.kept_draft and not self.draft.strip() and not self.images:
            (self.draft, self.chips, self.images), self.kept_draft = self.kept_draft, None
            self.cursor = len(self.draft)

    def membership_command(self, command, agent):
        if agent not in store.AGENTS:
            choices = " · ".join(f"{command} {name}" for name in store.AGENTS)
            self.note(f"Usage: {choices}", "error")
            return False
        name = participants.label(agent)
        if not participants.is_native(agent):
            from agi import on_demand

            participant = on_demand.Participant(agent)
            action = participant.resume if command == "/join" else participant.stop
            done = f"{name} rejoined the saved session" if command == "/join" else f"{name} left · its claims stay"
            return self.membership_step(lambda _agent: action(), agent, done)
        try:
            state = membership.status(agent)
        except ValueError as error:
            self.note(f"{name} · {reason(error)}", "error")
            return False
        resume = participants.resume_function(agent)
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
        if not state.get("session") or (participants.needs_reachable(agent) and not state.get("reachable")):
            # a bridge's watcher may be stopped while its session is fine: its resume checks and starts it
            self.note(f"No live {name} session · {participants.start_line(agent)}", "error", sticky=True)
            return False
        return self.membership_step(resume, agent, f"{name} joined · messages reach it again")

    def membership_step(self, step, agent, done):
        try:
            self.off_thread(step, agent)
        except (ValueError, OSError) as error:
            self.note(f"{participants.label(agent)} · {reason(error)}", "error")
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
            self.note(problem(error), "error")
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
        """/remove #N (the user's 27c, #10606; T6551): one participant message, asked first, then gone for good:
        its words and the pictures only it used leave the chat files and the next backup (Codex's store)."""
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
            self.check_removed_copies(int(number))
            return True
        words = " ".join(clean(message["text"]).split())
        pictures = len(message.get("attachments") or ())
        what = f"{message['sender']}: {words[:60]}{'…' if len(words) > 60 else ''}" + \
            (f" (+{pictures} image{'s' if pictures > 1 else ''})" if pictures else "")
        self.ask(f"Remove #{number} for good? {what}", lambda: self.remove_now(int(number)),
                 action=f"Remove #{number}", danger=True,
                 still=lambda: [m["text"] for m in self.off_thread(store.read_messages, int(number) - 1, 1)][:1]
                 == [message["text"]])
        return True

    def remove_now(self, number):
        try:
            self.off_thread(store.remove_message, number)
        except (ValueError, OSError) as error:
            if "incomplete" in str(error):   # the words may be gone already, the pictures or receipt not (#10642)
                self.note(f"#{number} removal didn't finish · {reason(error)} · AGI finishes it when it next starts", "error")
            else:
                self.note(f"#{number} not removed · {reason(error)}", "error")
            return
        self.request_status()
        self.check_removed_copies(number)

    def check_removed_copies(self, number):
        self.show_read("removal", "Message removed", [
            (f"Removed #{number} from this chat. Checking older backups…", "dim"),
            (f"Use /remove {number} again to recheck copies.", "dim"),
            ("Copies may remain in the agents' own logs, or wherever the chat is delivered.", "dim")])
        pending = self.panel_state

        def finished(notes):
            # A slow archive must not replace a later command or reopen a dismissed notice.
            if self.panel_state is pending and self.notes == self.panel_notes and not self.confirming:
                self.copies_found(number, notes)

        self.in_background(lambda: self.older_copies(number), finished)

    @staticmethod
    def older_copies(number):
        from agi import backup
        notes = []
        try:
            copies = backup.message_removal_copies(number)
        except (ValueError, OSError) as error:
            return [(f"Couldn't check older backups · {reason(error)}", "error", UNTIL_KEY)]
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
        self.show_read("removal", "Message removed", [
            (f"Removed #{number} and any images used only there from this chat. "
             "The next backup will exclude them.", "dim"),
            *((text, style) for text, style, _ in notes),
            *([] if notes else [("No copies found in AGI’s default backups.", "dim")]),
            ("Copies may remain in the agents' own logs, or wherever the chat is delivered. AGI cannot remove those copies.", "dim")])

    SECRET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

    def secret_entry(self, argument):
        """/secret NAME (the user's 27c, #10606): a value typed into a masked field goes straight to the login
        keyring (Secret Service, service agi-secret, account NAME) and never into the chat, the draft or the input
        history; no model is involved. /secret alone lists the saved names; /secret NAME --forget removes one."""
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
            self.note(f"The keyring couldn't be used · {reason(error)}", "error")
            return False
        if len(words) != 1 or not self.SECRET_NAME.fullmatch(words[0]):
            self.note("Usage: /secret NAME (letters, digits, . _ -) · /secret lists · /secret NAME --forget", "error")
            return False
        self.secret = {"name": words[0], "value": ""}
        self.notes = [("Type it: saved to your login keyring, never posted · Enter saves · Esc cancels", "key", None)]
        return True

    def show_secrets(self, note=""):
        """/secrets (T23745, the user's #23739): the saved names on the shared panel, read off the input thread; the
        values are never read or shown. Enter replaces the chosen one in the masked field, Delete asks, then forgets."""
        try:
            names = self.off_thread(secrets.names)
        except (ValueError, OSError) as error:
            self.note(f"The keyring couldn't be used · {reason(error)}", "error")
            return False
        # the keyring can hold names AGI would never save ("a --forget", "two words"): shown, never acted on, so no
        # name is ever read back as a command (Codex, #23930)
        names = [name for name in names if isinstance(name, str)]
        rows = [panel_state.Row(f"  {name}", "user", ("secret", name), self.secret_replace)
                if self.SECRET_NAME.fullmatch(name) else
                panel_state.Row(f"  {name} · not a name AGI saves; manage it in your keyring app", "dim")
                for name in names]
        if not rows:
            rows = [panel_state.Row("  No saved secrets yet · /secret NAME adds one", "dim")]
        panel = self.panel_state = panel_state.Panel("secrets", "Secrets", rows)
        panel.choose_first()
        panel.note = note
        if any(row.item for row in rows):
            panel.actions = [panel_state.Action("Esc closes", (), None, 0),
                             panel_state.Action("Enter replaces", ("\r", curses.KEY_ENTER), self.secret_replace, 1),
                             panel_state.Action("Delete removes", (curses.KEY_DC,), self.secret_forget, 1),
                             panel_state.Action("/secret NAME adds", (), None, 3),
                             panel_state.Action("↑↓ choose", (), None, 2)]
        else:
            panel.actions = [panel_state.Action("Esc closes", (), None, 0)]
        self.sync_panel()
        return True

    def secret_replace(self, item):
        """Enter on a saved name: the masked field for its new value, as /secret NAME opens it."""
        if item and self.SECRET_NAME.fullmatch(item[1]):
            self.panel_state = None         # the masked field opened directly, never through the command parser
            self.secret = {"name": item[1], "value": ""}
            self.notes = [("Type it: saved to your login keyring, never posted · Enter saves · Esc cancels", "key",
                           None)]

    def secret_forget(self, item):
        """Delete on a saved name: asked first, Cancel focused, as every removal is."""
        if not item or not self.SECRET_NAME.fullmatch(item[1]):
            return
        name = item[1]

        def forget():
            try:
                self.off_thread(secrets.forget, name)
            except (ValueError, OSError) as error:
                self.show_secrets(f"Not removed · {reason(error)}")
                return
            self.show_secrets(f"Removed {name} from your keyring")
        self.panel_state = None
        self.ask(f"Remove {name} from your login keyring? Anything that reads it stops working until it is saved "
                 "again.", forget, lambda: self.show_secrets(), action=f"Remove {name}", danger=True)

    def secret_key(self, key):
        if key == curses.KEY_MOUSE:         # ignored here, but its packet is taken, so it can't act after the field
            if self.mouse_events:           # closes (Codex's audit, T11065)
                self.mouse_events.popleft()
            return True
        if key in ("\x1b", "\x03"):        # Esc or Ctrl+C: nothing kept (Ctrl+C was swallowed, T11065)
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
                self.note(f"Not saved · {reason(error)}", "error")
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
            self.note(f"#{number} not released · {reason(error)}", "error")
            return
        self.note(f"#{number} released from {claim['owner']}")
        self.request_status()

    def escape(self):
        now = time.time()
        if self.secret is not None:          # Esc as the terminal sends it alone reaches here, not secret_key: the
            return self.secret_key("\x1b")   # masked field closes, nothing kept (Codex's audit, T11065)
        if self.confirming:                 # a question waiting for Enter: Esc says no
            self.answer(False)
            return
        self.check_picker()
        if self.picker is not None:         # the colour picker: Esc puts back the colour it was opened with
            self.cancel_picker()
            return
        panel = getattr(self, "panel_state", None)
        if panel is not None and panel.kind == "who-agent" and self.notes == getattr(self, "panel_notes", None):
            self.show_who((panel.agent, "open"), fresh=False)   # back to the list, on that agent's line (T22848)
            return
        back = getattr(self, "panel_back", None)
        if back is not None and self.notes == getattr(self, "task_detail_notes", None):
            self.panel_state, self.panel_back = back, None   # a task's detail: back to the Tasks list, its row
            self.show_board("tasks", fresh=False)          # still chosen (Codex, #11007)
            return
        self.panel_back = None
        panel = getattr(self, "panel_state", None)
        staged = getattr(self, "settings_pending", None)
        if (panel is not None and panel.kind == "settings" and staged and self.notes == getattr(self, "panel_notes", None)):
            count = len(staged)             # staged settings: drop them only when asked (Codex, #10950)
            def drop():
                staged.clear()
                self.notes, self.panel_state = [], None
            self.ask(f"Drop {count} unsaved change{'s' * (count != 1)} to Settings?", drop,
                     lambda: self.show_settings(panel.chosen), action="Drop them", danger=True, cancel="Keep editing")
            return
        notes = getattr(self, "notes", ())
        if notes and notes[0][2] is UNTIL_KEY and not self.draft:
            self.interacted = False         # closing a list (/catchup, /find, /who…) isn't reading the chat
        if self.selection:                  # first, the selection goes, as a click elsewhere would
            self.selection = self.press = None
            return
        if self.todo_open is not None:      # /todo: from one to-do back to the list, then out of the list
            self.todo_open, self.todo_scroll = None, 0
            return
        if self.todo_open is None and getattr(self, "todo_filter", None) is not None:
            self.todo_filter = None         # Esc: the find field first, then the list (T6712)
            return
        if self.todo_focus is not None:
            self.leave_todo()
            return
        if self.rail_focus is not None:     # first, out of the rail, back to the box
            self.leave_rail()
            return
        self.set_highlight(None)
        self.rail_open = None               # a task opened in the rail closes with the rest
        if self.help:
            self.help = False
            if self.asked and self.draft == "?":   # only looking at the keys: the ? goes with them
                self.cut(0, 1)
            self.asked = False
        elif self.menu():
            self.menu_closed = True         # hide the list, keep the text
        elif self.view is not None or self.scroll:
            self.jump_to_latest()
        elif (self.draft or self.images) and now - self.esc_at < QUIT_WINDOW:
            self.stash, self.stash_chips = self.draft, dict(self.chips)   # the text and its chips go together,
            self.stash_images, self.images = self.images, []              # and its images
            cancelled = self.draft.startswith("/todo done ")
            self.draft, self.cursor, self.chips = "", 0, {}
            self.note("Draft cleared · ↑ brings it back")
            if cancelled:                   # Ctrl+D cancelled: the message you were typing comes back (#10920)
                self.todo_done_revision = None
                self.restore_kept_draft()
            self.esc_at = 0
            return
        if getattr(self, "whatsnew", None) and not self.notes:   # nothing else left to close: the new-version line
            self.acknowledge_release()
        self.notes = []
        self.esc_at = now

    def jump_to_latest(self):
        """Back to the newest messages, out of history or a scroll: Esc's job once nothing else is open, and the
        centred jump button's whatever is open (Codex, #4373: it closed the / menu instead)."""
        self.view, self.scroll, self.unseen = None, 0, {}
        self.nav += 1                       # a history view still being read for an earlier jump is dropped

    def _line_bounds(self):
        start = self.draft.rfind("\n", 0, self.cursor) + 1
        end = self.draft.find("\n", self.cursor)
        return start, len(self.draft) if end < 0 else end

    def vertical(self, step):
        """Up/Down move by the rows on screen, so a long wrapped line isn't skipped; past the top or bottom row
        they jump to the start or end of the draft. An empty draft (and entries recalled from one) walk the sent
        history instead, so recalling stays one key; with text in the box the history is Shift+Up/Down."""
        width = self.chat_width()
        rows, starts, (row, column) = self._composer_layout(width)
        target = row + step
        if not 0 <= target < len(rows):
            if not self.draft or (self.history_pos is not None and not self.saved_draft[0]):
                self.recall(step)           # one-key recall: from an empty box ↑↑ keeps walking back, ↓ returns
            else:                           # a terminal can't report a held key: the edge row is the "hold"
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
                                            # terminal 1 or 2 columns wide has empty rows (crashed: playtest, #1941)
        self.cursor = self.snap(offset, forward=step > 0)

    def recall(self, step):
        if not self.history and not self.stash:
            return
        # each entry is text with its own chips: sent text is already expanded, a stash keeps its pastes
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
        """Tab: fill in the @name, /command or /reply number at the cursor. False when there's nothing to fill in,
        so Tab can go back after a jump instead, typed text or not (the user, #3506)."""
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
            token = ALIASES.get(token.lower(), token)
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
        """Handle one key. Returns False to quit."""
        if getattr(self, "too_small", False) and key not in ("\x03", curses.KEY_RESIZE):
            if key == curses.KEY_MOUSE and self.mouse_events:
                self.mouse_events.popleft()     # its packet goes with it, as the masked field's does
            return True                     # "Please enlarge the terminal": nothing acts unseen, an Enter sent a draft
                                            # you couldn't read (#22917, T22907.1); Ctrl+C still quits
        if self.secret is not None:          # the masked field takes every key until Enter or Esc
            return self.secret_key(key)
        self.check_picker()
        if self.picker is not None and key not in (curses.KEY_MOUSE, curses.KEY_RESIZE, "\x03") and not (
                isinstance(key, int) and key > 255 and self.is_focus_key(key)):
            return self.picker_key(key)     # the colour picker takes the keys, as the masked field does
        height = self.win.getmaxyx()[0]
        if isinstance(key, int) and key > 255:
            try:
                name = curses.keyname(key)
            except curses.error:            # no curses screen (unit tests)
                name = b""
            if name in (b"kxIN", b"kxOUT"):
                self.focus(name == b"kxIN")     # terminfo-decoded focus report
                return True
            if name in HISTORY_KEYS:
                self.interacted = True
                self.recall(HISTORY_KEYS[name])
                return True
            word = {b"kLFT3": self.word_left, b"kLFT5": self.word_left, b"kRIT3": self.word_right,
                    b"kRIT5": self.word_right, b"kDC3": self.delete_word_forward,
                    b"kDC5": self.delete_word_forward}.get(name)    # Alt/Ctrl+Delete, as curses decodes them
            if word:                        # Alt/Ctrl+Left/Right, as curses decodes them: a word at a time
                self.interacted = True
                word()
                return True
        if key == "/" and not self.draft:   # a command starts: remember the reading place before its menu opens
            self.command_place = self.here()
        panel = getattr(self, "panel_state", None)
        if (panel is not None and self.notes == getattr(self, "panel_notes", None) and not self.draft
                and key not in (curses.KEY_MOUSE, curses.KEY_RESIZE) and panel.key(key)):
            if (self.panel_state is panel and not self.confirming   # an action that opened something else (a
                    and self.notes == getattr(self, "panel_notes", None)):   # question, a jump) leaves it shown (#11007)
                self.sync_panel()
            return True
        if self.pick is not None and key not in (curses.KEY_MOUSE, curses.KEY_RESIZE) and self.pick_key(key):
            return True                     # a list's keys aren't reading: nothing below is marked read (#6096)
        if key == "\x01" and getattr(self, "board_kind", None) == "todo" and self.notes and self.notes == self.board:
            self.start_todo_add()           # Ctrl+A with /todo shown, even an empty one (#6096)
            return True
        if key != curses.KEY_RESIZE:        # a resize isn't the user reading: it mustn't move the read marker
            self.interacted = True
        if key == curses.KEY_MOUSE:          # wheel, click or drag: the transcript, never the sent history
            self.pointer()
            return True
        if key == curses.KEY_RESIZE:        # not a key anyone pressed: whatever is open stays open, its row and any
            curses.update_lines_cols()      # question with it; the next frame lays it out again (Codex, #10983)
            return True
        if self.todo_focus is not None and self.todo_key(key):
            return True
        if self.rail_focus is not None:     # in the rail: arrows choose a task, Enter opens it; typing goes back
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
        if key == "\x03":                   # Ctrl+C
            if self.closing:                # already waiting for the disk: this one forces the quit
                self.force_quit = True
                return False
            if self.selection and self.copy_selection():
                return True
            if time.time() - self.ctrl_c_at < QUIT_WINDOW:
                return False
            self.ctrl_c_at = time.time()
            return True
        if key == "?" and not self.draft:   # the keys, and a ? that stays as you type
            self.insert("?")                                     # on ("?why" works), so a message can start
            self.help = self.asked = True                        # with one
            return True
        if self.asked and self.draft == "?" and key in ("\r", curses.KEY_ENTER):
            self.cut(0, 1)                  # Enter after ? closes the keys; it doesn't send a lone "?"
            self.help = self.asked = False
            return True
        if self.help and key in (curses.KEY_UP, curses.KEY_DOWN, curses.KEY_PPAGE, curses.KEY_NPAGE):
            step = {curses.KEY_UP: -1, curses.KEY_DOWN: 1, curses.KEY_PPAGE: -8, curses.KEY_NPAGE: 8}[key]
            self.help_scroll = max(0, getattr(self, "help_scroll", 0) + step)   # the ? box scrolls (#10933)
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
        if self.confirming and key in (curses.KEY_UP, curses.KEY_DOWN):   # a long question: read the rest
            self.confirm_scroll = max(0, getattr(self, "confirm_scroll", 0) + (1 if key == curses.KEY_DOWN else -1))
            return True
        if self.confirming and key in (curses.KEY_LEFT, curses.KEY_RIGHT, "\t", curses.KEY_BTAB):
            self.confirm_focus = 1 - getattr(self, "confirm_focus", 1)   # the other button
            self.notes = [(self.confirm_row(), kind, until) if kind == "buttons" else (text, kind, until)
                          for text, kind, until in self.notes]
            return True
        if (key in ("\r", curses.KEY_ENTER) and self.confirming
                and (not self.draft.strip() or self.confirming[2])):
            self.answer(getattr(self, "confirm_focus", 1) == 1)   # the focused button
            return self.running             # a yes that closes the screen (/update's restart) must end the loop
        if self.confirming and key != curses.KEY_RESIZE:   # typing instead of answering: the question goes, unanswered,
            self.confirming, self.notes = None, []          # so a later Enter can't say yes to it
        if key in ("\r", curses.KEY_ENTER):
            if shift_held():                # Shift+Enter: a new line (the terminal sends it as plain Enter)
                self.newline()
                return True
            text = self.draft.strip("\n").rstrip()  # keep leading spaces: pasted code stays indented
            if text.strip() or self.images:         # images alone are a message too
                self.submit(text)
            return self.running
        if key == "\n":                     # Ctrl+J
            self.newline()
        elif key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
            if self.cursor:                 # a chip, or a whole 👍🏽, goes in one press
                self.cut(self._step(self.cursor, False), self.cursor)
            elif self.images:   # at the start: the last image goes
                self.images = list(self.images[:-1])
        elif key == "\x16":                # Ctrl+V: the clipboard's text or image (the terminal's own paste
            self.paste_clipboard()         # key sends text as a bracketed paste)
        elif key == modified.DELETE_WORD:
            self.delete_word_forward()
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
            if not self.draft and not self.images and self.outgoing and self.outgoing.get("failed"):
                self.bring_back()           # the message that did not go: back into the empty box
            else:
                self.vertical(-1)
        elif key == curses.KEY_DOWN:
            self.vertical(1)
        elif key in HISTORY_KEYS:           # Shift/Alt/Ctrl+Up/Down: the sent history, whatever is in the box
            self.recall(HISTORY_KEYS[key])
        elif key == "\x15":                 # Ctrl+U: delete to line start
            self.cut(self._line_bounds()[0], self.cursor)
        elif key == "\x0b":                 # Ctrl+K: delete to line end
            cursor = self.cursor
            self.cut(cursor, self._line_bounds()[1])
            self.cursor = min(cursor, self.cursor)
        elif key == "\x17":                 # Ctrl+W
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
        elif key == "\x0c":                 # Ctrl+L: a full repaint, inside the next frame
            self.win.clearok(True)
        elif isinstance(key, str) and (key.isprintable() or key == " "):
            self.insert(key)
        return True

    def set_mode(self, command, argument):
        """/custom N M [D], /custom off, /mode normal|wait, /pause, /resume. False (with a note) if unusable."""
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
            limit, minutes, *lasting = (int(part) for part in parts)       # no D: until you change it (#1823)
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
        """Where /export writes: AGI_EXPORTS, else `exports` beside the chat's data folder, so a test or a
        second chat never writes into another one's (and no path is built in)."""
        return os.environ.get("AGI_EXPORTS") or os.path.join(os.path.dirname(os.path.abspath(store.DATA_DIR)),
                                                                   "exports")

    def export(self, argument):
        """Write the whole history, or ids 'A-B', to a Markdown file. Returns the path, or None after a note."""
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
        self.export_images = 0              # the file is text: each message says what it left out (#22905, T22907)
        for message in messages:
            name = "you" if message["sender"] == store.USER else message["sender"]
            when = message["ts"][:16].replace("T", " ")
            if message["kind"] == "msg":
                lines += [f"**#{message['id']} {name}** · {when}", "", message["text"], ""]
                if pictures := len(message.get("attachments") or ()):
                    self.export_images += pictures
                    lines += [f"*({pictures} image{'s' if pictures > 1 else ''} not included in this export)*", ""]
            else:
                lines += [f"*#{message['id']} {name} {message['kind']}: {message['text']}* · {when}", ""]
        folder = self.exports_folder()
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, f"{datetime.now():%Y-%m-%d-%H%M%S}-chat-{messages[0]['id']}-{messages[-1]['id']}.md")
        with open(path, "w", encoding="utf-8") as out:
            out.write("\n".join(lines))
        return path

    def who(self):
        """/who as plain rows (text, style): see who_rows for what each holds."""
        return [(row.text, row.kind) for row in self.who_rows()]

    def style_of(self, agent):
        """The name of the screen style a participant is drawn in: its own colour (`name:ID`, which no screen style
        can be called), else the shared participant one."""
        return f"name:{agent}" if f"name:{agent}" in getattr(self, "attr", ()) else "participant"

    def who_facts(self):
        """Every disk read /who's rows need, in one call that runs off the input thread (`off_thread`): per
        participant its ack, wake timings, connection line and the two switches. A read that fails shows as unknown."""
        facts = {}
        for agent in store.AGENTS:
            try:
                timing = store.wake_timing(agent)
            except (OSError, ValueError):
                timing = None
            try:
                switches = membership.delivery_settings(agent)
            except (OSError, ValueError):
                switches = {"all_user_messages": None, "delivery_paused": None}
            model = access = brief = None
            if participants.provider(agent) == "on-demand":
                from agi.on_demand import Participant
                try:
                    model = Participant(agent).displayed_model()
                    access = Participant(agent).displayed_access()
                    brief = Participant(agent).displayed_access(brief=True)
                except (ValueError, OSError):
                    pass
            facts[agent] = {"model": model, "access": access, "access_brief": brief, "acked": store.get_ack(agent),
                            "timing": timing, "connection": self.connection_row(agent), "switches": switches}
        return facts

    def colour_word(self, who):
        """What a colour row says: the name or #rrggbb in use, and "(default)" when nothing was chosen."""
        if who == "you":
            return (self.look[1] if self.look else None) or "default"      # what the status pass last read
        colour = participants.profile(who).get("colour", "")
        return colour + (" (default)" if colour == participants.default_colour(who) else "")

    def who_rows(self):
        """/who as one line per agent (T22848, the user's 1a in #24262): its name, its state in the settled words
        (#24292), then its model and access where AGI knows them, and a late wake; the mockup's line, so it fits; Enter opens
        that agent's settings (agent_rows). Your own colour last."""
        rows = []
        facts = self.off_thread(self.who_facts)
        for agent in store.AGENTS:
            fact = facts[agent]
            parts = [self.state_text(agent) if self.presence else "checking…"]   # unread: in its settings
            parts.append(fact.get("model"))         # a client's own window chooses its model: said in its settings
            parts.append(fact.get("access_brief"))
            # two separate signals (Codex, #24513): a missed wake, from its timing alone, adds "#N unhandled"; a
            # connection problem only colours the line, since the state already says what's wrong
            _, timing_kind = self._timing(agent, fact["timing"])
            missed = timing_kind == "error"
            broken = bool(fact["connection"]) and fact["connection"][1] == "error"
            kind = "error" if missed or broken else "dim"
            name = f"● {participants.label(agent)}"
            if missed:                              # the short form; its settings say how long and whether queued
                parts.append(f"#{fact['timing']['oldest_unacked']['id']} unhandled")
            text = f"{name}\t" + " · ".join(part for part in parts if part)
            rows.append(panel_state.Row(text, panel_style.spanned(kind, [(0, text_width(name), self.style_of(agent))]),
                                        (agent, "open"), self.who_open))
        you = "● You"
        rows.append(panel_state.Row(f"{you}\tcolour {self.colour_word('you')}",
                                    panel_style.spanned("dim", [(0, text_width(you), "user")]), ("you", "colour"),
                                    self.who_open))
        return rows

    def _unread(self, agent, acked):
        return sum(1 for m in self.messages if m["id"] > acked and m["kind"] == "msg" and m["sender"] != agent)

    def agent_rows(self, agent):
        """One agent's settings, from its /who line (T22848): how it's doing, then what you can change, each a row
        Enter changes, in the settled words (#24292): Notify on, Messages, Model, Access, Colour, Send test."""
        fact = self.off_thread(self.who_facts)[agent]
        state = self.state_text(agent) if self.presence else "checking…"
        spoke = next((m for m in reversed(self.messages) if m["sender"] == agent and m["kind"] == "msg"), None)
        timing, kind = self._timing(agent, fact["timing"])
        rows = [panel_state.Row(f"{state} · {self._unread(agent, fact['acked'])} unread · spoke "
                                + ("not yet" if spoke is None else self._ago(spoke)), "dim")]
        if timing:                              # its wake times, or the wake it missed, on a line of their own
            rows.append(panel_state.Row(timing.removeprefix(" · "), kind))
        if self.todo_list is not None:
            rows.append(panel_state.Row(self.next_row(agent).strip(), "dim"))
        if fact["connection"]:
            text, style = fact["connection"]
            rows.append(panel_state.Row(text.strip(), style))
        switches = fact["switches"]
        everything, paused = switches["all_user_messages"], switches["delivery_paused"]
        rows.append(panel_state.Row("Notify on\t" + ("can't tell" if everything is None else "all your messages"
                                                    if everything else "mentions and replies"),
                                    "panel", (agent, "messages"), self.who_open))
        rows.append(panel_state.Row("Messages\t" + ("can't tell" if paused is None else "paused" if paused else "on"),
                                    "panel", (agent, "delivery"), self.who_open))
        if fact.get("model"):
            rows.append(panel_state.Row(f"Model\t{fact['model']}", "panel", (agent, "model"), self.who_open))
        elif participants.is_native(agent):
            rows.append(panel_state.Row("Model\tchosen in its own window", "dim"))
        if fact.get("access"):
            rows.append(panel_state.Row(f"Access\t{fact['access']}", "panel", (agent, "access"), self.who_open))
        rows.append(panel_state.Row(f"Colour\t{self.colour_word(agent)}", "panel", (agent, "colour"), self.who_open))
        try:                                    # names only: never a value or a command (T24527, Codex #24503)
            from agi import secret_run
            names = self.off_thread(secret_run.configured_names, agent)
        except (OSError, ValueError):
            rows.append(panel_state.Row("Secrets\tcan't read the grants file", "dim"))
        else:
            if names:
                rows.append(panel_state.Row("Secrets\t" + ", ".join(names), "dim"))
        if participants.has_delivery_test(agent):
            rows.append(panel_state.Row("Send test\tmay use your quota", "panel",
                                        (agent, "test"), self.who_open))
        return rows

    def who_signature(self):
        """What /who's settings rows show, to notice a change made in another window: from what the status pass
        already read (no disk here, on the input thread)."""
        def switches(agent):
            member = (self.presence.get(agent) or {}).get("member") or {}
            return member.get("all_user_messages"), member.get("delivery_paused")
        return (tuple((agent, switches(agent), participants.profile(agent).get("colour")) for agent in store.AGENTS),
                self.look[1] if self.look else None)

    def refresh_who(self):
        """Redraw an open /who when what its rows show has changed: a switch or colour saved in another window, found
        by the status pass, whether or not anything else in that pass moved."""
        panel = getattr(self, "panel_state", None)
        if (panel is not None and panel.kind in ("who", "who-agent") and self.picker is None
                and self.notes == getattr(self, "panel_notes", None)
                and getattr(panel, "signature", None) != self.who_signature()):
            if panel.kind == "who-agent":
                self.show_agent(panel.agent, panel.chosen, fresh=False)
            else:
                self.show_who(panel.chosen, fresh=False)
            return True
        return False

    def show_who(self, chosen=None, fresh=True):
        """/who on the shared panel state (T6712): one line per agent, ↑↓ choose, Enter opens that agent's settings
        (show_agent), c its colour. `chosen` naming one agent's setting reopens that agent's settings on it, so a
        change made there comes back to where it was made."""
        if chosen and chosen[0] != "you" and chosen[1] != "open":
            self.show_agent(chosen[0], chosen, fresh=fresh)
            return
        old = getattr(self, "panel_state", None)
        keep = None if fresh or old is None or old.kind != "who" else old
        panel = self.panel_state = panel_state.Panel("who", "Who's here", self.who_rows())
        panel.choose_first()
        if keep is not None:
            panel.offset = keep.offset
            panel.chosen = keep.chosen if keep.chosen in panel.choices() else panel.chosen
        if chosen in panel.choices():
            panel.chosen = chosen

        def enter():
            field = panel.chosen[1] if panel.chosen else None
            return "Enter picks a colour" if field == "colour" else "Enter opens"
        panel.actions = [panel_state.Action("Esc closes", (), None, 0),
                         panel_state.Action(enter, ("\r", curses.KEY_ENTER), self.who_open, 1),
                         panel_state.Action("", (" ",), self.who_open, 1),
                         panel_state.Action("c to choose a colour", ("c", "C"), self.who_colour, 2),
                         panel_state.Action("↑↓ choose", (), None, 2)]
        panel.signature = self.who_signature()
        self.sync_panel()

    def show_agent(self, agent, chosen=None, fresh=True):
        """One agent's settings from its /who line (T22848): Enter changes the chosen one, Esc goes back to the list
        on that agent's line."""
        old = getattr(self, "panel_state", None)
        keep = None if fresh or old is None or old.kind != "who-agent" or old.agent != agent else old
        panel = self.panel_state = panel_state.Panel("who-agent", participants.label(agent), self.agent_rows(agent))
        panel.agent = agent
        panel.choose_first()
        if keep is not None:
            panel.offset = keep.offset
            panel.chosen = keep.chosen if keep.chosen in panel.choices() else panel.chosen
        if chosen in panel.choices():
            panel.chosen = chosen

        def enter():
            field = panel.chosen[1] if panel.chosen else None
            return {"colour": "Enter picks a colour", "test": "Enter sends it"}.get(field, "Enter changes")
        panel.actions = [panel_state.Action("Esc back", (), None, 0),
                         panel_state.Action(enter, ("\r", curses.KEY_ENTER), self.who_open, 1),
                         panel_state.Action("", (" ",), self.who_open, 1),
                         panel_state.Action("c to choose a colour", ("c", "C"),
                                            lambda item: self.open_picker(agent, "who"), 2),
                         panel_state.Action("↑↓ choose", (), None, 2)]
        panel.signature = self.who_signature()
        self.sync_panel()

    def who_open(self, item):
        """Enter, Space or a click on a /who row: flip the switch there, or open the colour picker."""
        if not item:
            return
        agent, field = item
        if field == "open":
            self.show_agent(agent)
        elif field == "test":
            self.delivery_test(agent)
        elif field == "model":
            from agi.ui.add import open_models
            open_models(self, agent)
        elif field == "access":
            self.choose_access(agent)
        elif field == "colour":
            self.open_picker(agent, "who")
        else:
            self.who_toggle(agent, field)

    def model_facts(self):
        """(agent, model shown, how it changes, whether /model can switch it) for every participant, read off the
        input thread."""
        from agi.on_demand import Participant
        facts = []
        for agent in participants.agents():
            kind, switchable = participants.provider(agent), False
            if kind == "on-demand":
                state = Participant(agent)._state()
                model = state.get("model") or "provider default"
                if state.get("adapter") == "acp" and state.get("workspace"):
                    how, switchable = f"/model {agent} chooses from what its session offers", True
                elif state.get("adapter"):
                    how = "set when it was added; it doesn't offer a choice here"
                else:
                    model, how = "not set up yet", f"/add sets it up"
            elif participants.is_native(agent):     # the client's own window chooses it
                model, how = "chosen in its own window", f"switch it in {participants.label(agent)} itself"
            else:
                model, how = "chosen on its own computer", "AGI doesn't see it"
            facts.append((agent, model, how, switchable))
        return facts

    def model_command(self, argument):
        """/model (T22848, settled in #23768): each agent's model in one list; /model NAME opens the model choices
        where AGI can switch it (an ACP session, between turns), and otherwise says where it is chosen."""
        try:
            facts = self.off_thread(self.model_facts)
        except (OSError, ValueError) as error:
            self.note(f"Models · {reason(error)}", "error")
            return False
        if not argument:
            rows = [(f"{participants.label(agent)}\t{model}", "panel") for agent, model, _, _ in facts]
            rows.append(("/model NAME chooses one where AGI can", "dim"))
            self.show_read("models-all", "Models", rows)
            return True
        found = next((fact for fact in facts if fact[0] == argument), None)
        if found is None:
            self.note(f"No agent called {argument} · /model lists them", "error")
            return False
        agent, model, how, switchable = found
        if switchable:
            from agi.ui.add import open_models
            open_models(self, agent)
            return True
        self.note(f"{participants.label(agent)}: {model} · {how}")
        return True

    def choose_access(self, agent):
        """/who → Access (T23777): the three presets; full is asked once in plain words, the others apply from the
        next turn at once. Never during a turn: set_access refuses that."""
        from agi import access
        from agi.on_demand import Participant

        try:
            basis = self.off_thread(Participant(agent).access_basis)    # what this choice is about (#24049)
        except (OSError, ValueError) as error:
            self.note(f"Access · {reason(error)}", "error", sticky=True)
            return

        def apply(preset):
            try:
                result = self.off_thread(Participant(agent).set_access, preset, basis)
            except (OSError, ValueError) as error:
                self.note(f"Access not changed · {reason(error)}", "error", sticky=True)
                return
            self.show_who((agent, "access"), fresh=False)
            self.panel_state.note = f"{participants.label(agent)} · {result['describe']} · from its next turn"
            self.sync_panel()

        def pick(item):
            preset = item[1]
            self.panel_state = None
            if preset != "full":
                apply(preset)
                return
            self.ask(f"Give {participants.label(agent)} full access? From its next turn it can edit any of your files "
                     "and run commands as you on this computer, within the memory limit. You can set it back here.",
                     lambda: apply("full"), lambda: self.show_who((agent, "access")), action="Give full access",
                     danger=True)
        rows = [panel_state.Row(f"  {preset}\t{access.WORDS[preset]}", "user", ("access", preset), pick)
                for preset in access.PRESETS]
        panel = self.panel_state = panel_state.Panel("access", f"Access · {participants.label(agent)}", rows)
        panel.choose_first()
        panel.actions = [panel_state.Action("Esc closes", (), None, 0),
                         panel_state.Action("Enter chooses", ("\r", curses.KEY_ENTER), pick, 1),
                         panel_state.Action("↑↓ choose", (), None, 2)]
        self.sync_panel()

    def who_colour(self, item):
        if item:
            self.open_picker(item[0], "who")

    def who_toggle(self, agent, field):
        """Change one switch of one participant and save it at once (membership's own functions); the other switch
        and the colour are untouched."""
        name = participants.label(agent)
        try:
            now = self.off_thread(membership.delivery_settings, agent)
            if field == "messages":
                status = self.off_thread(membership.set_all_user_messages, agent, not now["all_user_messages"])
                said = (f"{name}: your messages wake it" if status["all_user_messages"]
                        else f"{name}: your messages reach it only when addressed")
            else:
                status = self.off_thread(membership.set_delivery_paused, agent, not now["delivery_paused"])
                said = (f"{name}: messages paused · they wait until you turn them back on" if status["delivery_paused"]
                        else f"{name}: messages on again")
        except (OSError, ValueError) as error:
            self.panel_state.note = f"{name}: not changed · {reason(error)}"
            self.sync_panel()
            return
        self.presence.setdefault(agent, {})["member"] = status
        self.show_who((agent, field))
        self.panel_state.note = said
        self.sync_panel()
        self.request_status()

    # --- colours: /colour, and the picker /who and /settings open ---------------------------------------
    def who_target(self, word):
        """A /colour name as a participant's id, or "you": an id, its label, or you / me."""
        word = word.casefold()
        if word in ("you", "me", store.USER):
            return "you"
        return next((agent for agent in participants.agents()
                     if word in (agent, participants.label(agent).casefold())), None)

    def colour_command(self, argument):
        """/colour NAME COLOUR: repaint and save one colour at once. NAME is a participant or you; COLOUR a name
        from the list or #rrggbb; `reset` goes back to the default."""
        words = argument.split()
        names = " | ".join((*participants.agents(), "you"))
        target = self.who_target(words[0]) if len(words) == 2 else None
        if target is None:
            self.note(f"Usage: /colour {names} COLOUR · a name ({', '.join(n for n in colours.NAMED_COLOURS if n != 'gray')}) "
                      "or #rrggbb · reset", "error")
            return False
        reset = words[1].casefold() in ("reset", "default")
        value = None if reset else colours.parse(words[1])
        if value is None and not reset:
            self.note(f"“{words[1]}” isn't a colour · use a name ({', '.join(n for n in colours.NAMED_COLOURS if n != 'gray')}) "
                      "or #rrggbb", "error")
            return False
        try:
            saved = self.save_colour(target, value)
        except (OSError, ValueError) as error:
            self.note(f"Colour not saved · {reason(error)}", "error")
            return False
        whose = "Your" if target == "you" else f"{participants.label(target)}'s"
        self.note(f"{whose} colour is {saved or 'back to the default'}" + self.shade_said(saved or default_of(target)))
        return True

    def shade_said(self, value):
        """" · shown as #5a6d73 on this light terminal" when the colour is drawn in another shade here, else ''."""
        said = colours.shade_note(value, os.environ.get("AGI_THEME") == "light")
        return f" · {said}" if said else ""

    def save_colour(self, target, value):
        """Save one colour (None: the default) and repaint in it now. A participant's goes through its profile, yours
        into the per-chat UI settings. Returns what is saved (None for your default)."""
        if target == "you":
            self.off_thread(ui_state.set_user_colour, value)
            saved = value
        else:
            profile = participants.profile(target)
            saved = value or participants.default_colour(target)
            self.off_thread(store.configure_agent, target, profile["label"], saved)
        self.apply_look(self.off_thread(participants.current_look))
        return saved

    PICKER_KEYS = "#0123456789abcdefABCDEF"
    picker = None                           # the colour picker's state while it is open

    def open_picker(self, target, back):
        """The small picker (/who's c, /settings' Your colour): a few swatches and a hex field. Each choice previews on
        the chat behind it at once; Enter saves, Esc puts back what was there, Reset goes to the default."""
        try:
            original = self.off_thread(ui_state.user_colour) if target == "you" else participants.profile(target)["colour"]
        except (OSError, ValueError) as error:
            self.note(f"Colour not opened · {reason(error)}", "error")
            return
        typed = original if original and original.startswith("#") else ""
        self.picker = {"target": target, "back": back, "original": original, "hex": typed,
                       "chosen": ("swatch", original) if original in colours.SWATCHES else ("hex",)}
        self.show_picker()

    @staticmethod
    def is_focus_key(key):
        try:
            return curses.keyname(key) in (b"kxIN", b"kxOUT")
        except (curses.error, ValueError):
            return False

    def picker_items(self):
        return [("swatch", name) for name in colours.SWATCHES] + [("hex",), ("reset",)]

    def picker_value(self):
        """What the chosen row would save: (valid, colour); colour None means your own default."""
        kind = self.picker["chosen"]
        if kind[0] == "swatch":
            return True, kind[1]
        if kind[0] == "reset":
            target = self.picker["target"]
            return True, None if target == "you" else participants.default_colour(target)
        found = colours.parse(self.picker["hex"], bare_hex=True)
        return found is not None, found

    def show_picker(self):
        picker = self.picker
        target = picker["target"]
        light = os.environ.get("AGI_THEME") == "light"
        valid, value = self.picker_value()
        rows = [panel_state.Row(f"  ■ {name}", panel_style.spanned("dim", [(2, 3, f"swatch_{name}")]),
                                ("swatch", name), self.picker_pick) for name in colours.SWATCHES]
        shown = picker["hex"] or ("type #rrggbb" if picker["chosen"] == ("hex",) else "")
        rows.append(panel_state.Row(f"  Hex\t{shown}{'▏' if picker['chosen'] == ('hex',) and picker['hex'] else ''}",
                                    "dim", ("hex",), self.picker_pick))
        default = "your default green" if target == "you" else default_of(target)
        rows.append(panel_state.Row(f"  Reset\t{default}", "dim", ("reset",), self.picker_pick))
        who = "You" if target == "you" else participants.label(target)
        panel = self.panel_state = panel_state.Panel("colour", f"Colour · {who}", rows)
        panel.chosen = picker["chosen"]
        panel.actions = [panel_state.Action("Esc restores", (), None, 0),
                         panel_state.Action("Enter saves", (), None, 1),
                         panel_state.Action("↑↓ choose", (), None, 2)]
        if valid:
            said = f"Preview: {value or 'default'}" + self.shade_said(value) if value else "Preview: your default"
            panel.note = said
        else:
            panel.note = "Type six hex digits, like #3aa675"
        self.sync_panel()

    def picker_changed(self):
        """The choice moved or the hex text changed: show it on the chat behind, or the saved colour when it isn't one yet."""
        valid, value = self.picker_value()
        target = self.picker["target"]
        self.set_preview((target, value) if valid else None)
        self.show_picker()

    def picker_pick(self, item):
        self.picker["chosen"] = item
        self.picker_changed()

    def picker_key(self, key):
        picker = self.picker
        items = self.picker_items()
        here = items.index(picker["chosen"]) if picker["chosen"] in items else 0
        if key in (curses.KEY_UP, curses.KEY_DOWN):
            picker["chosen"] = items[max(0, min(len(items) - 1, here + (1 if key == curses.KEY_DOWN else -1)))]
            self.picker_changed()
        elif key in ("\r", curses.KEY_ENTER):
            self.picker_save()
        elif key in ("\x7f", "\b", curses.KEY_BACKSPACE):
            if picker["chosen"] == ("hex",):
                picker["hex"] = picker["hex"][:-1]
                self.picker_changed()
        elif isinstance(key, str) and len(key) == 1 and key in self.PICKER_KEYS:
            self.picker_type(key)
        return True                         # anything else is ignored: only Esc leaves, and nothing types into the chat

    def picker_type(self, character):
        picker = self.picker
        picker["chosen"] = ("hex",)
        text = picker["hex"]
        if character == "#":
            text = "#"                      # a # starts the field again
        elif len(text.lstrip("#")) < 6:
            text += character
        picker["hex"] = text
        self.picker_changed()

    def picker_save(self):
        picker = self.picker
        valid, value = self.picker_value()
        if not valid:
            self.panel_state.note = "Type six hex digits, like #3aa675, or choose a swatch"
            self.sync_panel()
            return
        target = picker["target"]
        try:
            saved = self.save_colour(target, value)
        except (OSError, ValueError) as error:
            self.panel_state.note = f"Colour not saved · {reason(error)} · Esc puts the old one back"
            self.sync_panel()
            return
        self.leave_picker()
        whose = "Your" if target == "you" else f"{participants.label(target)}'s"
        self.panel_state.note = f"{whose} colour saved: {saved or 'default'}"
        self.sync_panel()

    def leave_picker(self):
        """Close the picker and show the box it was opened from, on the colour row, with the saved colours showing."""
        picker, self.picker = self.picker, None
        self.set_preview(None)
        if picker["back"] == "settings":
            self.show_settings("colour")
        else:
            self.show_who((picker["target"], "colour"))

    def cancel_picker(self):
        """Esc: the preview goes, what was saved shows again, nothing is written."""
        self.leave_picker()
        self.panel_state.note = "Colour unchanged"
        self.sync_panel()

    def check_picker(self):
        """A picker whose box was replaced by something else (a note, another command) is over: its preview goes."""
        if self.picker is not None and self.notes != getattr(self, "panel_notes", None):
            self.picker = None
            self.set_preview(None)

    def next_row(self, agent):
        """Under an agent's /who row: its explicit Next (`agi todo next`), the one to-do the idle nudge would wake it
        for, or that there is none, so nobody gets woken (T9036; conversation 5 point 6, #9101-#9102)."""
        chosen = next((todo for todo in self.todo_list if todo["owner"] == agent and todo.get("is_next")), None)
        if chosen is None:
            return "  no next set"
        return f"  next: T{chosen['id']} {' '.join(clean(chosen.get('name') or chosen['title']).split())}"   # its name (T6712)

    def connection_row(self, agent):
        """Under an agent's /who row (#6020, #6107): left by choice, a connection that stopped (when it was last in
        touch and the one fix), or whether a delivery test has proven messages reach it."""
        if participants.has_bridge(agent):
            return self.bridge_row(agent)
        member = self.presence.get(agent, {}).get("member") or {}
        if member.get("session") and not member.get("joined"):
            return (f"  left the chat · /join {agent} brings it back", "dim")
        if member.get("joined") and not member.get("reachable"):
            contact = member.get("last_contact")
            since = f" · last contact {duration(time.time() - contact)} ago" if contact else ""
            fix = participants.fix_line(agent)
            try:
                command = membership.resume_command(agent)
            except (OSError, ValueError):
                command = None
            return (f"  connection stopped{since} · {fix}" + (f" · if its window is closed: {command}" if command
                                                               else ""), "error")
        remote = participants.provider(agent) == "ssh"     # no bound session: its registration is checked instead
        if not participants.has_delivery_test(agent) or not (member.get("joined") or remote):
            return None
        try:
            test = delivery_probe.status(agent)
        except (OSError, ValueError):
            return None
        state = test.get("state")
        if state == "confirmed" and (remote or test.get("session") == member.get("session")):
            return (f"  messages arrive · tested {duration(time.time() - test['confirmed_at'])} ago", "dim")
        if state in ("queued", "sent"):
            return (f"  test sent · waiting for {participants.label(agent)} to answer it", "dim")
        if state in ("expired", "failed"):
            return (f"  test {state} · {participants.fix_line(agent)}", "error")
        return (f"  not tested yet · /who test {agent} checks that messages arrive", "dim")

    # --- the empty chat (#6027): who's set up, read before anything is written; one command each to connect -------
    def show_setup(self, quiet=False):
        """The setup list: each client's registration as it is now. `quiet`: only when no agent has ever joined
        this chat (the first start), and then without "Checking…" first."""
        clients = participants.clients()

        def read():
            states = {client: connect.state(client) for client in clients}
            members = {client: membership.status(participants.client_agent(client)) for client in clients
                       if participants.client_agent(client)}
            return states, members
        if not quiet:
            self.note(f"Checking {participants.sentence(clients.values())}…", sticky=True)
        self.in_background(read, lambda result: self.setup_shown(result, quiet))

    def setup_shown(self, result, quiet):
        if isinstance(result, Exception):
            if not quiet:
                self.note(f"Couldn't read the setup · {reason(result)}", "error")
            return
        states, members = result
        ever = {client: member["session"] is not None for client, member in members.items()}
        joined = {client: member["joined"] for client, member in members.items()}   # now, not ever
        if quiet and any(ever.values()):    # at start, only for a chat no agent has ever joined
            return
        names = participants.clients()
        rows = [("No agent has joined this chat yet." if not any(ever.values()) else "Agents for this chat", "key")]
        for client, (kind, folder) in states.items():
            name = names[client]
            agent = participants.client_agent(client) or client
            if kind == "missing":
                line = f"{name}: not installed here"
            elif kind in ("unreadable", "custom"):     # the backend's reason; nothing offered (T10236, #10233)
                line = folder
            elif kind == "none":
                line = f"{name}: not set up · /connect {client}"
            elif kind == "other":
                line = f"{name}: set up for another chat ({folder}) · /connect {client} moves it here"
            elif joined.get(client):
                line = f"{name}: set up ✓ · joined ✓"
            elif ever.get(client):
                line = f"{name}: set up ✓ · left the chat · /join {agent}"
            else:
                line = f"{name}: set up ✓ · " + (f"start it with the channel flag (/connect {client} shows how) and "
                                                  "say \"join the chat\"" if participants.needs_reachable(agent) else
                                                  "start or reopen it and say \"join the chat\"")
            rows.append((line, "dim"))
        self.notes = [(text, kind, UNTIL_KEY) for text, kind in rows]

    def setup_background(self, work, show, *, applied=False):
        """A late setup result must not replace a new command, draft or confirmation."""
        before = self.notes

        def finished(value):
            if self.notes != before or self.confirming:
                return
            if self.draft or self.images:
                if applied:
                    # Only save the result display, never discovery or an action that can write again.
                    self.setup_result = lambda: show(value)
                    self.note("Setup result ready · /add to review", sticky=True)
                else:
                    self.notes = []
                return
            show(value)

        self.in_background(work, finished)

    def setup_problem(self, reason):
        """Keep the recovery instructions available to scroll and reflow at the current width."""
        self.show_read("setup-error", "Agent setup", [(reason.expandtabs(), "error")])

    def connect_client(self, client):
        """/connect CLIENT: the registration this chat needs, through the client's own command; replacing one
        that points at another chat asks first (#6027)."""
        def check():
            return connect.state(client)

        def checked(result):
            if isinstance(result, Exception):
                self.setup_problem(f"Couldn't read {client}'s setup · {reason(result)}")
                return
            kind, folder = result
            if kind == "missing":
                self.setup_problem(f"{client} isn't installed here, or not on your PATH")
            elif kind in ("unreadable", "custom"):     # never moved or replaced from here
                self.setup_problem(folder)
            elif kind == "other":
                self.ask(f"{client} is set up for another chat ({folder}). Point it at this one instead?",
                         lambda: run(result), action="Point it here", danger=True)
            else:
                run(result)

        def run(seen):
            lines = []

            def write():                    # the setup you confirmed, checked again just before writing
                if connect.state(client) != seen:
                    return "changed"
                return connect.connect_default(client, out=lines.append)
            self.note(f"Connecting {client}…", sticky=True)
            self.setup_background(write, lambda code: self.connected(client, code, lines), applied=True)
        self.note(f"Checking {client}…", sticky=True)
        self.setup_background(check, checked)

    def connected(self, client, code, lines):
        if code == "changed":
            self.setup_problem(f"{client}'s setup changed since you looked, so nothing was written · /connect shows it now")
            return
        if isinstance(code, Exception) or code != 0:
            self.setup_problem("\n".join(lines) or f"Not connected: {code}")
            return
        text = "\n".join(lines)
        rows = [(piece, "key" if n == 0 else "dim") for n, line in enumerate(text.splitlines())
                for piece in textwrap.wrap(line, 44)]
        if len(rows) > 1:
            self.show_read("connect", "Connect an agent", rows)
        else:
            self.notes = [(line, style, UNTIL_KEY) for line, style in rows]

    def bridge_row(self, agent):
        """A bridged participant's delivery, from its watcher's own state: what's wrong, and the one
        fix."""
        from agi import bridge
        name = participants.label(agent)
        try:
            health = bridge.Watcher(agent).delivery_health()
        except (OSError, ValueError):
            return None
        state, through = health["state"], health.get("through")
        contact = health.get("last_contact")
        since = f" · last contact {duration(time.time() - contact)} ago" if contact else ""
        if state == "unselected":
            return (f"  not joined yet · start {name} and say \"join the chat\"", "dim")
        if state == "left":
            return (f"  left the chat · /join {agent} brings it back", "dim")
        if state == "stopped":
            return (f"  its watcher stopped · /join {agent} restarts it (its {name} window must be open)", "error")
        if state == "unreachable":
            try:
                command = membership.resume_command(agent)
            except (OSError, ValueError):
                command = None
            return (f"  connection stopped{since} · reopen the saved {name} session"
                    + (f": {command}" if command else ""), "error")
        if state == "failed":
            return (f"  the wake{f' for #{through}' if through else ''} failed · /join {agent} tries again", "error")
        if state == "queued":
            return (f"  woken{f' for #{through}' if through else ''} · waiting for its session to handle it", "dim")
        if health.get("testing"):
            return ("  test requested · waiting for AGI to send it", "dim")
        if health.get("confirmed_at"):
            return (f"  messages arrive · tested {duration(time.time() - health['confirmed_at'])} ago", "dim")
        return None

    def delivery_test(self, agent):
        """Show the cost before asking the selected session to answer a test."""
        try:
            member = self.off_thread(membership.status, agent)
        except (OSError, ValueError) as error:
            self.note(f"Not tested · {reason(error)}", "error")
            return False
        remote = participants.provider(agent) == "ssh"     # its own connection is its binding (T23531.8)
        if (not member["joined"] and not remote) or member["delivery_paused"]:
            self.note(f"Join {agent} and turn its messages on in /who before testing.", "error")
            return False

        def send():
            try:
                self.off_thread(delivery_probe.request, agent, expected=member["revision"])
            except (OSError, ValueError) as error:
                self.note(f"Not tested · {reason(error)}", "error")
                return
            self.note(f"Test sent to {participants.label(agent)} · /who shows the result")

        detail = "" if participants.is_native(agent) else " A test message will appear in this chat."
        if remote:
            detail += " It counts once that computer acknowledges it, within 10 minutes."
        self.ask(f"Send a test to {participants.label(agent)}? It asks the agent to respond and may use your quota.{detail}",
                 send, action="Send test", danger=True)
        return True

    def show_board(self, kind="tasks", fresh=True):
        """/tasks or /todo as notes until a key; the status thread keeps the one shown current (apply_status). On
        /tasks ↑↓ choose a task and Enter opens it in a box, as on the rail (Codex, #10922); a refresh keeps the
        chosen row."""
        self.board_kind = kind
        rows = self.todo_rows() if kind == "todo" else self.task_rows()
        self.notes = self.board = [(text, style, UNTIL_KEY) for text, style in rows]
        open_panel = getattr(self, "panel_state", None)
        keep = (not fresh and open_panel is not None and open_panel.kind == "tasks")
        if kind != "tasks" or (getattr(self, "rail_shown", False) and not keep):   # /tasks beside the rail: the rail
            self.panel_state = None         # has the keyboard; a Tasks list already open stays open, its row
            return                          # chosen by ID, when the window widens (Codex, #10979, #10980)
        rows = []                           # Tasks on the shared panel state (T6712, Codex #10965-#10975)
        shown = self.task_rows()
        ids = list(getattr(self, "task_row_ids", []))[:len(shown)]
        ids += [None] * (len(shown) - len(ids))   # "No requests taken yet" has none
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
        """A board to read on the shared panel state (/who, /decisions, /whatsnew): ↑↓ and PgUp/PgDn scroll it (they
        closed these boards before, Codex #10965), Esc closes it. Rows given an item ID through `opens` ({index:
        (item, action)}) can be chosen and opened with Enter or a click."""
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
        """The panel's rows as the notes the box draws: a title row carrying its keys, then its rows; the chosen
        row marked by its place (one after the title)."""
        panel = self.panel_state
        self.notes = [(f"── {panel.title} · {panel.key_row()} ", "rule", UNTIL_KEY)] + [
            (row.text, row.kind, UNTIL_KEY) for row in panel.rows]
        if panel.note:                      # what the last change did: a line of its own, above the keys
            self.notes.append((panel.note, "user", UNTIL_KEY))
        if panel.kind == "tasks":           # only a board the status pass rebuilds: a refresh must never put
            self.board = self.notes         # /tasks over Settings or a question (flaky close, 29 Nov)
        self.panel_notes = self.notes
        at = panel.index()
        self.pick, self.row_actions = (None if at is None else at + 1), {}

    def open_task(self, task_id):
        """One task in a box (task_detail), from /tasks' Enter."""
        task = next((task for task in self.task_list or () if task["id"] == task_id), None)
        if task is None:
            self.note(f"#{task_id} isn't a task here any more", "dim")
            return
        back = self.panel_state if getattr(self, "panel_state", None) and self.panel_state.kind == "tasks" else None
        self.pick, self.row_actions = None, {}
        detail = self.task_detail(task, self.chat_width() - 2)   # its title row, then rows to read and scroll
        self.show_read("task", detail[0][0].strip("─ ").strip(), detail[1:-1])
        self.task_detail_notes, self.panel_back = self.notes, back   # Esc goes back to that list, same row (#11007)

    def todo_entries(self):
        """/todo in order: what waits on the user first, then each owner's, oldest first: (text, style, to-do or
        None for a heading or a message). A line leads with its number, age and any date, which a narrow window
        keeps; its next step follows and the whole of it is one Enter away (Codex, #4125)."""
        if self.todo_list is None:
            return [("Checking to-dos…", "dim", None)]
        questions = [self.question_item(question) for question in self.open_questions()]
        if not self.todo_list and not questions:
            return [("Nothing promised for later yet", "dim", None)]     # the how-to was for agents, and was cut
        wanted = (getattr(self, "todo_filter", None) or "").casefold()
        shown = [todo for todo in self.todo_list + questions
                 if wanted in f"{todo.get('name') or ''} {todo['title']}".casefold()]

        def group(todo):
            if todo.get("next_actor") == store.USER:
                return 0
            return 2 if todo.get("wait_for") or not todo.get("next_actor") else 1
        # who can move it now (the user, #10933: "Ours" said nothing; Codex, #10958)
        groups = [("Needs you", store.USER), ("Ready for agents", "dim"), ("Waiting", "dim")]
        entries = []
        for number, (label, colour) in enumerate(groups):
            todos = [todo for todo in shown if group(todo) == number]
            if not todos:
                continue
            entries.append((f"{label} · {len(todos)}", colour if colour in self.attr else "dim", None))
            # marked questions after the to-dos of their group, oldest first (T23638)
            for todo in sorted(todos, key=lambda todo: ("question" in todo, not todo.get("is_next"),
                                                        todo.get("due_at") or 1e12,
                                                        todo["question"]["question_id"] if "question" in todo
                                                        else timestamp(todo["created_at"]))):
                entries.append((self.todo_row(todo, number),
                                todo["owner"] if todo.get("is_next") and todo["owner"] in self.attr else "dim", todo))
        if wanted and not shown:
            entries.append((f"Nothing named or titled “{self.todo_filter}”", "dim", None))
        return entries

    def question_item(self, question):
        """A marked question waiting on the user as a /todo row (T23638): its own negative id, so it moves with the
        to-dos and never collides with one; Enter goes to the question, Ctrl+D closes it as no longer needed."""
        missing = question.get("missing") or []
        what = (f"{len(missing)} to answer" if missing else "") or f"needs a look: #{question['review_answer_id']}"
        return {"id": -question["question_id"], "question": question, "next_actor": store.USER,
                "owner": question.get("asker") or "", "name": None, "result": None,
                "title": f"#{question['question_id']} {question.get('project') or ''} · {what}".replace("  ", " "),
                "created_at": question.get("ts") or "", "due_at": None}

    def todo_row(self, todo, group):
        """Draw a compact to-do row. The focused detail shows its ID and metadata."""
        if "question" in todo:              # a marked question: what's open, who asked
            return f"  {todo['title']}\tasked by {todo['owner'] or '?'}"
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
        if fact.startswith(("checking · ", "merging · ")):   # the one status worth a row: it's moving now (T9729)
            when = fact.split(" · ")[0]
        count = item_count(todo)               # 11a (the user, #16072): "3/8 left" ends the row; none without items
        return f"  {name}\t{who}{up} · {when}" + (f"\t{count[0]}/{count[1]} left" if count else "")

    def task_detail(self, task, width):
        """Show the request and its current status in a detail panel."""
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
        return lines + [(f"Its request is #{task['id']} · Esc closes", "dim")]   # a click on #N goes there

    def todo_rows(self):
        return [(text, style) for text, style, _ in self.todo_entries()]

    def todo_detail(self, todo, width):
        """Open a to-do and display its details as labelled fields."""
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
            status = ("Needs you" if actor == store.USER else f"Ready for {actor.capitalize()}")   # (#10958)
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
        # what AGI last recorded about it (T9729, the user's 22a): a gate on it, an open pick, a finished
        # candidate; a wait or "waiting on you" is the status line above already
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
        if todo.get("asked_id") is not None:   # the message that asks the user, found at once (#11788, T11790)
            asked = self.by_id.get(todo["asked_id"])
            words = " ".join(re.sub(r"\*\*|`", "", clean(asked["text"])).split())[:120] if asked else ""
            fields.append(("Asked", f"#{todo['asked_id']}" + (f" · {words}" if words else "")))
        if todo.get("reference"):
            fields.append(("Report", os.path.basename(todo["reference"].rstrip("/")) or todo["reference"]))
        first = [field for field in fields if field[0] in ("Next", "Asked")] if items and actor == store.USER and not done else []
        for label, text in first:           # what you're asked to do stays above a long checklist (#16061, #16118)
            lines += panel_style.field_rows(label, text, width - 4)
        lines += ([("", "panel")] if first else []) + items
        for label, text in fields:
            if (label, text) not in first:
                lines += panel_style.field_rows(label, text, width - 4)
        saved = getattr(self, "todo_history", {}).get(todo["id"])   # the store's read, newest first, once it's in
        source = saved if saved is not None else reversed(getattr(self, "messages", None) or [])
        history = [(message, line) for message in source
                   if (line := panel_style.history_line(message, todo["id"]))][:8]
        if history:
            lines += [("", "panel"), ("History", "dim")]
            dates = [say(message["ts"]) for message, _ in history]
            column = max(len(date) for date in dates) + 2        # wrapped under its sentence, not cut (T6712)
            for date, (_, line) in zip(dates, history):
                for at, part in enumerate(textwrap.wrap(line, max(10, width - 4 - column))):
                    lines.append(((date if at == 0 else "").ljust(column) + part, "panel"))
        return lines

    @staticmethod
    def todo_item_rows(todo, width):
        """A to-do's checklist, opened (11a, the user #16072): every item in ID order, ✓ done with its result,
        ☐ open, → moved to its to-do, ⤳ superseded with the deciding message. A short note shares the item's line, a
        long result goes under it. Ends with a blank row; none for a to-do without items."""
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
        full = max(14, width - 4)                                   # cells in a row, the 4-cell lead included

        def laid(segments, first, base):
            """Wrapped rows as (text, panel kind) whose spans are the styled segments' own cells (wrap() measures in
            terminal cells, so is every position here: a CJK word or an emoji is 2)."""
            out = []
            for row in text_wrap(first, "    ", segments, full):
                spans, at, text = [], 0, ""
                for piece, name in row:
                    name = name if isinstance(name, str) else base
                    size = text_width(piece)
                    if name != "panel":
                        if spans and spans[-1][1] == at and spans[-1][2] == name:
                            spans[-1] = (spans[-1][0], at + size, name)        # one span for a run of one style
                        else:
                            spans.append((at, at + size, name))
                    text, at = text + piece, at + size
                text = text.rstrip()                                # (a wrapped row keeps the space it broke at)
                out.append((text, [(a, min(b, text_width(text)), name) for a, b, name in spans if a < text_width(text)]))
            return out

        def lead(mark):
            return [("  ", "panel"), (mark, "ok" if mark == ITEM_MARKS["done"] else "panel"), (" ", "panel")]

        wrapped = [laid([(text, "panel")], lead(mark), "panel") for mark, text, _ in entries]
        short = [(at, note) for at, (_, _, note) in enumerate(entries) if note and text_width(note) <= ITEM_NOTE]
        column = max([text_width(wrapped[at][-1][0]) for at, _ in short] + [0]) + 2
        beside = all(column + text_width(note) <= full for _, note in short)   # all or none, so they line up
        for (mark, text, note), body in zip(entries, wrapped):
            if beside and note and text_width(note) <= ITEM_NOTE:
                last, spans = body[-1]
                last += " " * (column - text_width(last))
                body[-1] = (last + note, spans + [(text_width(last), text_width(last + note), "dim")])
                note = ""
            rows += [(text, panel_style.spanned("panel", spans)) for text, spans in body]
            if note:                                                # a sentence of result: under it, dim (a span: the
                rows += [(text, panel_style.spanned("panel", spans))   # box turns a plain dim row into the panel's)
                         for text, spans in laid([(note, "dim")], [("    ", "dim")], "dim")]
        return rows + [("", "panel")]

    def enter_todo(self):
        """/todo: the list below the transcript, the keyboard in it: ↑ ↓ choose, Enter opens one, Esc leaves."""
        self.show_board("todo")
        items = [todo["id"] for _, _, todo in self.todo_entries() if todo]
        first = items[0] if items else (0 if getattr(self, "todo_list", None) is None else None)   # not loaded: it waits
        self.todo_focus, self.todo_open, self.todo_scroll = first, None, 0

    def open_todo(self, number):
        """A clicked T number: that to-do in full, open or done; the list behind it for Esc (#4257)."""
        known = {todo["id"]: todo for todo in self.todo_all or ()}
        if number not in known:
            self.note(f"T{number} isn't a to-do here" if self.todo_all is not None else "Checking to-dos…", "dim")
            return
        self.enter_todo()
        self.todo_focus = self.todo_open = number
        self.todo_scroll = 0

    def read_todo_history(self, item_id):
        """The opened to-do's saved history, off the keyboard (Codex, #10920: a fresh screen holds 1,000 messages, so
        an older item's events may be outside them). Until it's in, the box shows what the screen holds."""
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
        """A key while /todo has the keyboard: True if it was the list's."""
        self.todo_said = None               # what the last key said lasts until the next one
        items = [todo for _, _, todo in self.todo_entries() if todo]
        ids = [todo["id"] for todo in items]
        everything = {todo["id"]: todo for todo in self.todo_all or items}
        everything.update((todo["id"], todo) for todo in items if "question" in todo)
        chosen = everything.get(self.todo_focus) if self.todo_open is None else None
        if chosen is not None and "question" in chosen and key in ("\r", curses.KEY_ENTER, "\x04"):
            if key == "\x04":              # Ctrl+D: no longer needed; the asker's or your own close (Codex, #23727)
                self.close_question(chosen["question"])
            else:
                self.leave_todo()
                self.go_to(chosen["question"]["question_id"])
            return True
        if self.todo_open not in everything:   # removed meanwhile (Codex, #4147): back to the list
            self.todo_open, self.todo_scroll = None, 0
        waiting = getattr(self, "todo_filter", None) is not None or getattr(self, "todo_list", None) is None   # no match,
        if self.todo_focus not in ids and self.todo_focus != self.todo_open:   # or the list not in yet: 0 keeps
            self.todo_focus = ids[0] if ids else (0 if waiting else None)      # the board and its keys (#10920, #10931)
        opened = everything.get(self.todo_open)
        finding = getattr(self, "todo_filter", None) is not None and not opened
        if key == "\x06" and not opened:     # Ctrl+F: a find field over the list; typing goes there, not to the box
            self.todo_filter = getattr(self, "todo_filter", None) or ""   # (an explicit field, so #6817's typed text stays safe)
            return True
        if finding and isinstance(key, str) and len(key) == 1 and key.isprintable():
            self.todo_filter += key
            return True
        if finding and key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
            self.todo_filter = self.todo_filter[:-1]
            return True
        if key == "\x01":                   # Ctrl+A: add one of your own (Codex, #6088). Not a letter: typed letters
            self.start_todo_add()            # start a message here (screen audit B2)
            return True
        if key in (curses.KEY_UP, curses.KEY_DOWN) and opened:   # a long one scrolls (Codex, #4138)
            self.todo_scroll = max(0, self.todo_scroll + (1 if key == curses.KEY_DOWN else -1))   # the view caps it
            return True
        if key in (curses.KEY_UP, curses.KEY_DOWN) and ids:
            here = ids.index(self.todo_focus) if self.todo_focus in ids else 0
            self.todo_focus = ids[(here + (1 if key == curses.KEY_DOWN else -1)) % len(ids)]
            return True
        if key == "\x0e" and opened and opened["result"] is None and self.todo_open in ids:
            # Ctrl+N: the user picks what an owner does next (#4189, #4208); a done one can't be. A chord, not
            # "n": a bare letter, even only in an opened to-do, still ate "nice, thanks" typed there (screen audit
            # B2; the bug audit, #6817)
            if self.writer:                 # the lock and the journal's sync stay off the keyboard (Codex, #4239)
                self.writer.submit("todo-next", store.set_next_todo, store.USER, self.todo_focus)
                self.todo_said = (f"Marking T{self.todo_focus} next…", "dim")
            else:
                try:
                    self.next_todo_result(store.set_next_todo(store.USER, self.todo_focus), None)
                except (OSError, ValueError) as error:
                    self.next_todo_result(None, error)
            return True
        if key == "\x04" and opened and opened["result"] is None:   # Ctrl+D: done, with the result typed in the box
            self.start_todo_done(opened)
            return True
        if key == "\x0f" and opened:        # Ctrl+O: its report or checklist, in the desktop's app for it
            if opened.get("reference"):
                self.open_link(opened["reference"])
            else:
                self.note("This one links no report", "dim")
            return True
        if key in ("\r", curses.KEY_ENTER) and (self.todo_focus in ids or opened):
            if self.todo_open is None:
                self.todo_open, self.todo_scroll = self.todo_focus, 0
                self.read_todo_history(self.todo_open)
            elif question(opened) is not None:   # the second Enter: the question it waits on, else where it began
                target = question(opened)
                self.leave_todo()
                self.go_to(target)
            else:                           # your own to-do came from no message (Codex, #10957: it crashed)
                self.todo_said = ("This one of yours has no message it came from", "dim")
            return True
        self.leave_todo()                   # typing goes back to the box
        return False

    def close_question(self, question):
        """Close a marked question as no longer needed, off the input thread; a stale view reloads (T23638)."""
        try:
            self.off_thread(store.close_decision, store.USER, question["question_id"],
                            revision=question["revision"], reason="withdrawn")
        except ValueError as error:
            self.todo_said = (f"Not closed · {reason(error)} · the list will reload", "error")
            self.request_status()
            return
        except OSError as error:
            self.todo_said = (f"Not closed · {reason(error)}", "error")
            return
        self.questions = [q for q in self.questions or () if q["question_id"] != question["question_id"]]
        self.todo_said = (f"#{question['question_id']} closed: it no longer counts", "dim")

    def request_check(self, argument):
        """/todo #N 30m [note], /todo #N gate PROJECT SHA [note], /todo #N off: a to-do that follows request N to
        whoever holds it and closes with it (Codex's store, T5655), replacing /remind on the screen (#5649 6a,
        Codex #5771)."""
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
        """What marking a to-do next did, said where /todo is looking; the owner is the saved row's, not the list's."""
        if error:
            self.todo_said = (f"Not marked next · {reason(error)}", "error")
        elif item:
            self.todo_said = (f"T{item['id']} is {item['owner']}'s next", "dim")
        self.request_status()

    def task_rows(self, ended_shown=3):
        """/tasks: active work and annotated handoffs, then the latest few that ended."""
        if self.task_list is None:
            return [("Checking tasks…", "dim")]
        held, handoffs, ended = [], [], []
        for task in self.task_list:         # newest change first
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
                project = " ".join(clean(task.get("until_done") or "").split())     # one line (Codex, #10377)
                until = f"until all {project} to-dos are done" if project else ""
                held.append((task["id"], " · ".join(part for part in (f"#{task['id']} {task['owner']}{helpers_tag(task)} on it {since}{stale}",
                                                         until, f"▸ {doing}" if doing else "", about) if part)))
            elif task["state"] == "released" and (task.get("note") or task.get("handoff_to") or gate is not None
                                                  or due is not None):
                named = task.get("handoff_to") or task.get("deferred_todos")
                note = " ".join(clean(task.get("note") or "").split())
                generated = "Waiting for " + ", ".join(f"T{number}" for number in task.get("deferred_todos") or ())
                if note == generated:           # the store's own note: the label already says it (#4406, #4415)
                    note = ""
                label = waiting_for(task) if named else "handoff"
                note = fit(note or ("" if named else "Waiting for an owner"), 60)
                handoffs.append((task["id"], " · ".join(part for part in (f"#{task['id']} {label}", note, about) if part)))
            elif len(ended) < ended_shown:
                who = f"{task['owner']} done ✓" if task["state"] == "done" else "released"
                result = f" · {fit(task['result'], 40)}" if task.get("result") else ""
                ended.append((task["id"], f"#{task['id']} {who} {since} ago{result} · {about}"))
        rows, self.task_row_ids = [], []    # grouped like /todo, a heading with its count (T6712, #10785); each row's
                                            # task ID kept beside it, never read back from its text (Codex, #10979)
        for label, group in (("Working", held[::-1]), ("Waiting", handoffs[::-1]), ("Done lately", ended)):
            if group:
                rows += [(f"{label} · {len(group)}" if label != "Done lately" else label, "heading")]
                rows += [("  " + text, "dim") for _, text in group]
                self.task_row_ids += [None] + [number for number, _ in group]
        return rows or [("No requests taken yet", "dim")]

    @staticmethod
    def _since(ts):
        try:
            return duration(max(0, time.time() - datetime.fromisoformat(ts).timestamp()))
        except ValueError:
            return "a while"

    def _timing(self, agent, timing=None):
        """How fast `agent`'s wakes were queued and its messages handled, both from each one's log time.

        A message of yours unhandled past WAKE_LATE and not queued is a missed wake (red), but only while the
        guard lets agents be woken and the agent isn't mid-turn (an active turn holds new wakes on purpose).
        A queued one is only waiting for the agent to finish what it's doing."""
        if timing is None:                  # /who read it with the rest (who_facts); none: it couldn't be read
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
        """Jump to the next older message containing `query`; repeat with a bare /find."""
        if not query and self.found:
            query, before = self.found
        elif query:
            before = None
        else:
            self.note("Usage: /find some words · /find again for older matches", "error")
            return
        needle = query.casefold()
        shown = self.messages if before is None else (self.view if self.view is not None else self.messages)
        for message in reversed(shown):     # a new search starts from the latest messages, even in history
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

        def search():                       # the store's part, off the input thread: the match, then its history view
            hits = store.search_messages(query, limit=1, before_id=before_id,
                                         kind="msg")    # only messages can be shown, not claims or notices
            older = hits[-1] if hits else None
            return older, (store.read_messages(max(0, older["id"] - 15), limit=40) if older else None)
        self.nav += 1
        self.read_store(search, functools.partial(self.found_older, query, self.nav))

    def found_older(self, query, nav, result):
        if nav != self.nav:                 # Esc or another jump came first: this one is no longer wanted
            return
        if isinstance(result, Exception):
            self.note(f"Couldn't search · {reason(result)}", "error")
            return
        older, view = result
        if older:                           # older than the screen holds: open a history view around it
            self.found = (query, older["id"])
            self.set_highlight(query)
            self.view = view
            self.jump_to(older["id"], query)
            self.note(f"Found #{older['id']} in history · /find for older · Esc returns to latest")
        else:
            self.found = None
            self.note(f"No older message contains \"{query}\"")

    def submit(self, text):
        """Send or run `text`. The draft is cleared only when this succeeds."""
        try:
            return self._submit(text)
        except QuitWhileWaiting:            # left while its store call waited: the box still holds the command
            self.abandoned = self.draft
            raise

    def _submit(self, text):
        self.running = True
        command, argument = (text.split(maxsplit=1) + ["", ""])[:2]
        command, argument = command.casefold(), argument.strip()
        command = ALIASES.get(command, command)
        if command.startswith("/") and command != "/reply":
            self.panel_command = command    # the box names the board it shows (T6712)
        if command == "/reply":             # '/reply 42 text' becomes the message '↪ #42 text'
            target, rest = (argument.split(None, 1) + ["", ""])[:2]   # a new line after the number works too
            if not re.fullmatch(r"#?[0-9]{1,12}", target) or not rest.strip():
                self.note("Usage: /reply 42 your answer", "error")
                return
            text = f"↪ #{target.lstrip('#')} {rest.strip()}"
        changed = False             # something was written: refresh after, outside the send's error path
        try:
            if not text.lstrip().startswith("/") or text.startswith("//"):
                final = self.expand(text[1:] if text.startswith("//") else text)
                final = final.strip("\n").rstrip()   # a chip's own edge newlines too, as the contract says
                images = [dict(ref) for ref in self.images]
                extra = {"attachments": images} if images else {}   # a text message is sent as it always was
                if not final.strip() and not images:
                    return                          # a paste of only whitespace: nothing to send
                if self.writer:                 # write off the input thread: the message shows at once, dimmed, and the
                    if self.outgoing is not None:   # box is free for the next one; one send at a time
                        if self.sending is self.outgoing and self.sending.get("id") is not None:
                            # the last one is already saved (its row shows): only its cleanup is left, so this
                            # one goes the moment that finishes rather than being refused (Codex, #23645): this
                            # exact box, so an edit after Enter is never sent unasked (Codex, #23664)
                            self.send_queued = self._draft_state()
                            self.note("sends when the last message has finished saving", "dim")
                            return
                        self.note("still saving your last message…" if self.sending else
                                  "an earlier message was not sent · empty the box and press ↑ to bring it back", "error")
                        return
                    state = self._draft_state()
                    self.show_outgoing({"text": final, "snap": state, "images": images, "since": time.monotonic(),
                                        "after": self.last_id, "id": None, "landed": False, "failed": None})
                    self.sending, self.sending_since = self.outgoing, self.outgoing["since"]
                    if self.drafts:
                        early = functools.partial(self.writer.post, "committed")   # drawn before the draft is saved
                        self.writer.submit("send", functools.partial(self.drafts.send, committed=early, **extra), final,
                                           *state[:4])
                    else:
                        self.writer.submit("send", functools.partial(store.append_message, **extra),
                                           store.USER, final)
                    self.set_highlight(None)
                    self.notes = [n for n in self.notes if n[1] != "error"]
                    self.draft, self.cursor, self.history_pos, self.stash = "", 0, None, ""
                    self.chips, self.stash_chips, self.images = {}, {}, []
                    self.save_draft(now=True)       # queued behind the send: a crash after it can't bring the text back
                    return
                if self.drafts:                 # journalled: a power cut can't duplicate or resurrect it
                    self.drafts.send(final, self.draft, self.cursor, self.chips, self.chip_count, **extra)
                    self.saved_state = ("", 0, {}, self.chip_count, [])
                else:
                    store.append_message(store.USER, final, **extra)
                self.images = []                # your place in the chat stays, as the user asked (#3458)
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
                try:                                # remembered, as /settings does (#6043)
                    self.off_thread(ui_state.set_user_setting, "mouse", argument == "on")
                except (OSError, ValueError):
                    pass                            # a convenience: the choice works now either way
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
                    self.note(f"Couldn't save the sound setting · {reason(error)}", "error")
                    return
                self.note({"away": "Sound on while you're away from AGI", "always": "Sound on for every mention",
                           "off": "Sound off"}[argument])
            elif command == "/find":
                if "from:" in argument:              # one sender: the list only (the jump matches words alone)
                    self.show_found(argument)
                else:
                    self.keep_place()                # Tab comes back here, not to the newest match (#6096)
                    self.find(argument)              # jumps to the newest match, as before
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
                if path is None:            # its note says why; the draft stays to fix (it vanished before)
                    return
                folder = os.path.dirname(path).replace(os.path.expanduser("~"), "~", 1)
                left = getattr(self, "export_images", 0)
                self.note(f"Saved {os.path.basename(path)} · in {folder}"
                          + (f" · {left} image{'s' if left > 1 else ''} left out (text only)" if left else ""),
                          sticky=True)   # the name survives a cut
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
            elif command == "/add":
                from agi.ui.add import open_add
                open_add(self, argument)
            elif command == "/connect" and argument in participants.clients():
                self.connect_client(argument)
            elif command == "/connect":
                self.show_setup()
            elif command in ("/join", "/leave"):
                if not self.membership_command(command, argument):
                    return                          # the command stays in the box to fix, as others do
            elif command == "/unclaim":
                if not self.unclaim(argument):
                    return
            elif command == "/secret":
                if not self.secret_entry(argument):
                    return
            elif command == "/remove":
                if not self.remove(argument):
                    return
            elif command == "/who" and argument.startswith("test ") and argument[5:].strip() in store.AGENTS:
                if not participants.has_delivery_test(argument[5:].strip()):
                    self.note(f"{participants.label(argument[5:].strip())} can't be sent a test", "error")
                    return
                if not self.delivery_test(argument[5:].strip()):
                    return
            elif command == "/secrets":
                if not self.show_secrets():
                    return
            elif command == "/model":
                if not self.model_command(argument.strip()):
                    return
            elif command == "/who":
                self.show_who()                     # ↑↓ choose, Enter changes a switch, c a colour, Esc closes
            elif command == "/colour":
                if not self.colour_command(argument):
                    return
            elif command == "/help":
                self.help = True
            else:
                guess = difflib.get_close_matches(command, COMMANDS, n=1)
                hint = (f" · did you mean {guess[0]}?" if guess else " · ? lists commands") + \
                    " · start with // to send text beginning with /"
                self.note(f"Unknown command {command}{hint}", "error")
                return
        except (store.GuardBlocked, store.ClaimConflict, ValueError, OSError) as error:
            why = reason(error)
            self.note(f"Not sent · {why} · your text is still here, press Enter to retry", "error", sticky=True)
            return
        if text not in self.history[-1:] and text.startswith("/"):
            self.history.append(text)
        if text.startswith("/"):            # running a command isn't reading what's on screen
            self.interacted = False
        self.draft, self.cursor, self.history_pos, self.stash = "", 0, None, ""
        self.chips, self.stash_chips = {}, {}
        if self.notes != getattr(self, "panel_notes", None):   # a panel the command just opened keeps its rows: /who
            self.notes = [n for n in self.notes if n[1] != "error"]   # draws away participants in red, and losing them
                                            # left notes != panel_notes, so the first ↑↓ closed it (the user, #23910)
        if getattr(self, "restore_after_submit", False):   # /todo done saved: the message you were typing is back
            self.restore_after_submit = False
            self.restore_kept_draft()
        self.save_draft(now=True)           # a crash right after sending must not restore the sent text
        if changed:
            try:
                self.refresh_data()
            except (ValueError, OSError) as error:
                self.note(f"Sent · the screen couldn't refresh yet · {reason(error)}", "error", sticky=True)


IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".heic", ".avif")


def image_files(text):
    """The image files a paste names, or []: one per line (a path, or file:// as file managers drop them), or several
    quoted on one line, as xfce4-terminal drops them (screen audit B3; the user's #4546 shows two that way)."""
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
        whole = image(line.strip().strip("'\""))         # one path, spaces and all
        if whole:
            paths.append(whole)
            continue
        try:
            words = shlex.split(line)
        except ValueError:                  # an unmatched quote: not a list of files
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
    """("text", str), ("image", a stored image's reference) or None: on the writer thread, as storing an image is."""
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
    """Whether this runs under Windows' WSL, where a Linux opener usually has no browser behind it."""
    if os.environ.get("WSL_DISTRO_NAME"):
        return True
    try:
        with open("/proc/sys/kernel/osrelease", encoding="utf-8") as release:
            return "microsoft" in release.read().lower()
    except OSError:
        return False


def link_command(path):
    """Build the desktop opener. Under WSL, send web URLs to the Windows browser."""
    chosen = os.environ.get("AGI_OPEN")
    if chosen:
        return [chosen, path]
    if re.match(r"https?://", path) and on_wsl():
        # the URL goes to Windows as one argument, data, never through a shell (wslview's backends include
        # PowerShell and cmd: Codex, #21864)
        return ["explorer.exe", path]
    return ["xdg-open", path]


def _open_checks(request):
    return [item for item in store.list_todos() if item["source_id"] == request and item.get("follow_request")]


def _one_check(request):
    """The open check on request N, None when there's none; several (made with the CLI) aren't guessed between."""
    checks = _open_checks(request)
    if len(checks) > 1:
        numbers = ", ".join(f"T{item['id']}" for item in checks)
        raise ValueError(f"#{request} has several checks ({numbers}); change them in /todo")
    return checks[0] if checks else None


def _add_check(request, project, due_at, commit, note):
    """A to-do following request N: due at a time, or when the commit reaches main; an open one is rescheduled, not
    doubled, switching between a time and a commit (Codex, #5775). The said line, or ValueError."""
    holder = next((task["owner"] for task in store.list_tasks() if task["id"] == request and task["state"] == "claimed"),
                  None)
    if holder is None:
        raise ValueError(f"Nobody holds #{request} now; a check follows whoever holds it")
    wait = f"gate:{gate_reminders.project_id(project)}:{commit}" if commit else None
    # the shown name (Artlab), as list_todos gives it back; the gate target keeps the store's key (ArtLab; Codex, #5794)
    label = gate_reminders.display_name(gate_reminders.project_id(project)) if commit else project
    when = f"when {commit[:7]} reaches {label} main" if commit else f"at {time.strftime('%H:%M', time.localtime(due_at))}"
    existing = _one_check(request)
    if existing is not None:
        changes = {}                        # only what changes: the store refuses clearing what isn't set
        if due_at != existing.get("due_at"):
            changes["due_at"] = due_at
        if wait != existing.get("wait_for"):
            changes["wait_for"] = wait
        if label != existing.get("project"):        # an Artlab gate moves the item to Artlab (Codex, #5785)
            changes["project"] = label
        if note and (note, note) != (existing.get("title"), existing.get("next_action")):
            changes.update(title=note, next_action=note)
        if not changes:                             # the same check again: nothing to write, the store refuses it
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
    """Where a to-do's Enter goes: the message that asked the user (`asked_id`, recorded when we ask), else the
    message it began from. the user couldn't find the question behind T4269 and T9595: both pointed at their
    week-old start (#11788)."""
    return todo.get("asked_id") if todo.get("asked_id") is not None else todo.get("source_id")
