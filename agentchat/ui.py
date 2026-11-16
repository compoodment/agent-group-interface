""

import curses
import os
import re
import select
import sys
import threading
import time
from collections import deque
from datetime import datetime

from agentchat import store

HISTORY = 1000
WATCH_TIMEOUT = 300
MENTION = re.compile(r"(@[\w-]+)")
HELP = ("Commands: /claim <path>  /release <path>  /claims  /who  /help  /quit   "
        "Keys: PgUp/PgDn scroll, Ctrl-U clear line")


class Watcher(threading.Thread):
    ""

    def __init__(self, seen, wake_fd):
        super().__init__(daemon=True)
        self.seen = seen
        self.wake_fd = wake_fd
        self.consumed = threading.Event()
        self.error = None

    def run(self):
        while True:
            try:
                changed = store.wait_for_change(self.seen, WATCH_TIMEOUT)
            except Exception as error:
                self.error = error
                changed = True
                time.sleep(5)
            if changed:
                self.consumed.clear()
                os.write(self.wake_fd, b".")
                self.consumed.wait()

    def advance(self, seen):
        self.seen = seen
        self.consumed.set()


class Screen:
    def __init__(self, win):
        self.win = win
        self.messages = deque(maxlen=HISTORY)
        self.notes = []
        self.last_id = 0
        self.line = ""
        self.cursor = 0
        self.scroll = 0
        self.unseen = False
        self.guard = {"blocked": False, "agent_streak": 0, "limit": store.GUARD_LIMIT}
        self.claims = {}
        self._colors()

    def _colors(self):
        self.attr = {"user": curses.A_BOLD, "claude": curses.A_BOLD, "codex": curses.A_BOLD,
                     "system": curses.A_DIM, "note": curses.A_DIM, "error": curses.A_BOLD,
                     "bar": curses.A_REVERSE, "alert": curses.A_REVERSE | curses.A_BOLD}
        if not curses.has_colors():
            return
        curses.use_default_colors()
        pairs = {"user": curses.COLOR_GREEN, "claude": curses.COLOR_YELLOW,
                 "codex": curses.COLOR_CYAN, "error": curses.COLOR_RED}
        for number, (name, color) in enumerate(pairs.items(), 1):
            curses.init_pair(number, color, -1)
            self.attr[name] |= curses.color_pair(number)
        curses.init_pair(9, curses.COLOR_BLACK, curses.COLOR_RED)
        self.attr["alert"] = curses.color_pair(9) | curses.A_BOLD



    def refresh_data(self):
        new = store.read_messages(self.last_id)
        if new:
            self.messages.extend(new)
            self.last_id = new[-1]["id"]
            if self.scroll:
                self.unseen = True
        self.guard = store.guard_status()
        self.claims = store.active_claims()

    def note(self, text, kind="note"):
        self.notes.append((self.last_id, text, kind))
        del self.notes[:-50]



    def _label(self, message):
        sender, kind, text = message["sender"], message["kind"], message["text"]
        if kind == "claim":
            return [(f"{sender} claimed {text}", self.attr["system"])]
        if kind == "release":
            return [(f"{sender} released {text}", self.attr["system"])]
        if kind == "system" or sender == "system":
            return [(text, self.attr["system"])]
        return [(sender + ": ", self.attr.get(sender, curses.A_BOLD)), (text, 0)]

    def _wrap(self, prefix, segments, width):
        ""
        indent = " " * len(prefix)
        rows, row, used = [], [(prefix, curses.A_DIM)], len(prefix)
        for text, attr in segments:
            for part in MENTION.split(text):
                if not part:
                    continue
                part_attr = attr | curses.A_BOLD if MENTION.fullmatch(part) else attr
                for chunk in re.split(r"(\s+)", part.replace("\t", "    ")):
                    while chunk:
                        if "\n" in chunk:
                            before, _, chunk = chunk.partition("\n")
                            if before:
                                row.append((before, part_attr))
                            rows.append(row)
                            row, used = [(indent, 0)], len(indent)
                            continue
                        room = width - used
                        if len(chunk) <= room:
                            row.append((chunk, part_attr))
                            used += len(chunk)
                            break
                        if chunk.isspace() or (used > len(indent) and len(chunk) <= width - len(indent)):
                            rows.append(row)
                            row, used = [(indent, 0)], len(indent)
                            chunk = "" if chunk.isspace() else chunk
                            continue
                        row.append((chunk[:room], part_attr))
                        rows.append(row)
                        row, used = [(indent, 0)], len(indent)
                        chunk = chunk[room:]
        rows.append(row)
        return rows

    def _rows(self, width):
        rows = []
        notes = iter(self.notes)
        pending = next(notes, None)
        for message in self.messages:
            while pending and pending[0] < message["id"]:
                rows += self._wrap("      ", [(pending[1], self.attr[pending[2]])], width)
                pending = next(notes, None)
            try:
                stamp = datetime.fromisoformat(message["ts"]).strftime("%H:%M ")
            except ValueError:
                stamp = "--:-- "
            rows += self._wrap(stamp, self._label(message), width)
        while pending:
            rows += self._wrap("      ", [(pending[1], self.attr[pending[2]])], width)
            pending = next(notes, None)
        return rows



    def _put(self, y, x, text, attr=0):
        height, width = self.win.getmaxyx()
        if 0 <= y < height and x < width:
            try:
                self.win.addstr(y, x, text[:width - x], attr)
            except curses.error:
                pass

    def draw(self):
        self.win.erase()
        height, width = self.win.getmaxyx()
        if height < 4 or width < 20:
            self._put(0, 0, "window too small")
            self.win.refresh()
            return
        body = height - 3
        rows = self._rows(width)
        self.scroll = max(0, min(self.scroll, len(rows) - body))
        if not self.scroll:
            self.unseen = False
        end = len(rows) - self.scroll
        for y, row in enumerate(rows[max(0, end - body):end], start=1):
            x = 0
            for text, attr in row:
                self._put(y, x, text, attr)
                x += len(text)

        title = f" AgentChat  ·  {len(self.claims)} claim{'s' * (len(self.claims) != 1)}"
        if self.scroll:
            title += f"  ·  scrolled{' (new below)' if self.unseen else ''}"
        self._put(0, 0, title.ljust(width), self.attr["bar"])
        if self.guard["blocked"]:
            status = " agents paused: waiting for you "
            self._put(0, width - len(status), status, self.attr["alert"])
        else:
            status = f" agent streak {self.guard['agent_streak']}/{self.guard['limit']} "
            self._put(0, max(len(title), width - len(status)), status, self.attr["bar"])

        self._put(height - 2, 0, "─" * width, curses.A_DIM)
        prompt = "> "
        room = width - len(prompt) - 1
        start = max(0, self.cursor - room)
        self._put(height - 1, 0, prompt, curses.A_BOLD)
        self._put(height - 1, len(prompt), self.line[start:start + room])
        self.win.move(height - 1, len(prompt) + self.cursor - start)
        self.win.refresh()



    def key(self, key):
        ""
        body = self.win.getmaxyx()[0] - 3
        if key in ("\n", "\r", curses.KEY_ENTER):
            text, self.line, self.cursor = self.line.strip(), "", 0
            return self.submit(text) if text else True
        if key in (curses.KEY_BACKSPACE, "\b", "\x7f"):
            if self.cursor:
                self.line = self.line[:self.cursor - 1] + self.line[self.cursor:]
                self.cursor -= 1
        elif key == curses.KEY_DC:
            self.line = self.line[:self.cursor] + self.line[self.cursor + 1:]
        elif key == curses.KEY_LEFT:
            self.cursor = max(0, self.cursor - 1)
        elif key == curses.KEY_RIGHT:
            self.cursor = min(len(self.line), self.cursor + 1)
        elif key in (curses.KEY_HOME, "\x01"):
            self.cursor = 0
        elif key in (curses.KEY_END, "\x05"):
            self.cursor = len(self.line)
        elif key == "\x15":
            self.line, self.cursor = "", 0
        elif key == curses.KEY_PPAGE:
            self.scroll += max(1, body - 1)
        elif key == curses.KEY_NPAGE:
            self.scroll = max(0, self.scroll - max(1, body - 1))
        elif key == curses.KEY_RESIZE:
            curses.update_lines_cols()
        elif isinstance(key, str) and key.isprintable():
            self.line = self.line[:self.cursor] + key + self.line[self.cursor:]
            self.cursor += 1
        return True

    def submit(self, text):
        command, _, argument = text.partition(" ")
        argument = argument.strip()
        try:
            if not text.startswith("/") or text.startswith("//"):
                store.append_message(store.USER, text[1:] if text.startswith("//") else text)
                self.scroll = 0
            elif command == "/quit":
                return False
            elif command in ("/claim", "/release") and argument:
                store.append_message(store.USER, argument, command[1:])
            elif command == "/claims":
                self.note("; ".join(f"{path} ({who})" for path, who in sorted(self.claims.items()))
                          or "No active claims.")
            elif command == "/who":
                acks = ", ".join(f"{agent} read up to #{store.get_ack(agent)}" for agent in store.AGENTS)
                self.note(f"Participants: user, {', '.join(store.AGENTS)}. {acks}. Latest is #{self.last_id}.")
            elif command == "/help":
                self.note(HELP)
            else:
                self.note(f"Unknown or incomplete command: {text}. {HELP}", "error")
        except (store.GuardBlocked, store.ClaimConflict, ValueError, OSError) as error:
            self.note(f"Not sent: {error}", "error")
        return True


def _run(win):
    curses.curs_set(1)
    win.nodelay(True)
    win.keypad(True)
    screen = Screen(win)
    screen.refresh_data()
    screen.note("Welcome. Type a message and press Enter. /help lists commands.")
    wake_read, wake_write = os.pipe()
    os.set_blocking(wake_read, False)
    watcher = Watcher(screen.last_id, wake_write)
    watcher.start()
    screen.draw()
    while True:
        try:
            ready, _, _ = select.select([sys.stdin, wake_read], [], [], 1.0)
        except InterruptedError:
            ready = []
        dirty = False
        if wake_read in ready:
            try:
                os.read(wake_read, 4096)
            except BlockingIOError:
                pass
            if watcher.error:
                screen.note(f"Store error: {watcher.error}", "error")
                watcher.error = None
            try:
                screen.refresh_data()
            except (ValueError, OSError) as error:
                screen.note(f"Store error: {error}", "error")
            watcher.advance(screen.last_id)
            dirty = True
        while True:
            try:
                key = win.get_wch()
            except curses.error:
                break
            dirty = True
            if not screen.key(key):
                return
        if dirty:
            screen.draw()


def main():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("chat: the chat screen needs a terminal", file=sys.stderr)
        return 1
    os.environ.setdefault("ESCDELAY", "25")
    try:
        curses.wrapper(_run)
    except KeyboardInterrupt:
        pass
    return 0
