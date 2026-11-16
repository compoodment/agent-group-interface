""

import curses
import difflib
import os
import re
import select
import signal
import sys
import threading
import time
import unicodedata
from collections import deque
from datetime import datetime

from agentchat import store

HISTORY = 1000
WATCH_TIMEOUT = 300
STATUS_EVERY = 5
NOTE_SECONDS = 20
COMPOSER_ROWS = 5
QUIT_WINDOW = 2
MENTION = re.compile(r"(?<![\w.])(@[\w-]+)")
ME = ("@user", "@you", "@all", "@exampleuser")
TASK = re.compile(r"^task:(\d+)$")
ISO = re.compile(r"\d{4}-\d\d-\d\dT(\d\d:\d\d)[\d:.]*(?:[+-]\d\d:\d\d|Z)?")
NAMES = ("@claude", "@codex", "@all")
COMMANDS = ("/auto", "/claim", "/release", "/claims", "/who", "/help", "/quit")
PLACEHOLDER = "Message claude and codex · @ to mention · ? for shortcuts"
HELP = ["Enter send · Ctrl+J or Alt+Enter new line · ↑↓ history · Tab completes names",
        "PgUp/PgDn scroll · Esc latest (twice: clear draft) · Ctrl+W word · Ctrl+C ×2 quit",
        "/auto 2h · /auto off · /claim path · /release path · /claims · /who · /quit"]
PASTE_START, PASTE_END = "[200~", "[201~"
CHIP_CHARS, CHIP_LINES = 1000, 12




_widths = {}


def cell_width(ch):
    ""
    width = _widths.get(ch)
    if width is None:
        if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
            width = 0
        elif unicodedata.east_asian_width(ch) in ("W", "F"):
            width = 2
        else:
            width = 1
        _widths[ch] = width
    return width


def text_width(text):
    return sum(cell_width(ch) for ch in text)


def clean(text):
    ""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
    text = text.replace("\u200d", "").replace("\ufe0f", "")
    return "".join(ch if ch == "\n" or unicodedata.category(ch) != "Cc" else "\ufffd" for ch in text)


def fit(text, width):
    ""
    if text_width(text) <= width:
        return text
    out, used = "", 0
    for ch in text:
        if used + cell_width(ch) > width - 1:
            break
        out += ch
        used += cell_width(ch)
    return out + "…"


def wrap(first, indent, segments, width):
    ""
    rows, row = [], list(first)
    start = text_width(indent)
    used = sum(text_width(text) for text, _ in first)

    def newline():
        nonlocal row, used
        rows.append(row)
        row, used = [(indent, 0)] if indent else [], start

    for text, attr in segments:
        for number, line in enumerate(text.split("\n")):
            if number:
                newline()
            for word in re.split(r"(\s+)", line):
                if not word:
                    continue
                size = text_width(word)
                if word.isspace():
                    if used > start and used + size <= width:
                        row.append((word, attr))
                        used += size
                    continue
                if used + size > width and used > start:
                    newline()
                if used + size > width:
                    begin, taken = 0, 0
                    for index, ch in enumerate(word):
                        cells = cell_width(ch)
                        if used + taken + cells > width and index > begin:
                            row.append((word[begin:index], attr))
                            newline()
                            begin, taken = index, 0
                        taken += cells
                    word, size = word[begin:], taken
                if word:
                    row.append((word, attr))
                    used += size
    rows.append(row)
    return rows


def duration(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h {seconds % 3600 // 60:02d}m"


def parse_duration(text):
    ""
    text = text.strip().lower()
    if text in ("off", "0", "stop"):
        return 0
    parts = re.fullmatch(r"(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s)?", text)
    if not text or not parts or not any(parts.groups()):
        return int(text) * 60 if text.isdigit() else None
    hours, minutes, seconds = (int(value or 0) for value in parts.groups())
    return hours * 3600 + minutes * 60 + seconds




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
        self.messages = deque()
        self.by_id = {}
        self.tasks = {}
        self.cache = {}
        self.cache_width = None
        self.last_id = 0
        self.guard = {"blocked": False, "agent_streak": 0, "limit": store.GUARD_LIMIT, "mode": "supervised"}
        self.refused = False
        self.claims = {}
        self.presence = {}
        self.status_at = 0
        self.draft, self.cursor = "", 0
        self.history, self.history_pos, self.stash = [], None, ""
        self.scroll = 0
        self.unseen = {}
        self.notes = []
        self.help = False
        self.esc_at = self.ctrl_c_at = 0
        self.pending = []
        self.pending_tail = []
        self.pasting = None
        self.chips = {}
        self.chip_count = 0
        self.saved_draft = ""
        self.drawn_minute = 0
        self.running = True
        self._colors()

    def _colors(self):
        A = curses
        self.attr = {"user": A.A_BOLD, "claude": A.A_BOLD, "codex": A.A_BOLD, "dim": A.A_DIM,
                     "error": A.A_BOLD, "meta": A.A_DIM, "me": A.A_REVERSE | A.A_BOLD,
                     "band": 0, "rule": A.A_DIM, "key": A.A_BOLD}
        if os.environ.get("NO_COLOR") or not curses.has_colors():
            return
        curses.use_default_colors()
        rich = curses.COLORS >= 256
        palette = {"user": curses.COLOR_GREEN,
                   "claude": 173 if rich else curses.COLOR_YELLOW,
                   "codex": 140 if rich else curses.COLOR_MAGENTA,
                   "error": curses.COLOR_RED}
        for number, (name, color) in enumerate(palette.items(), 1):
            curses.init_pair(number, color, -1)
            self.attr[name] |= curses.color_pair(number)
        if rich and os.environ.get("AGENTCHAT_THEME", "dark") != "light":
            curses.init_pair(8, -1, 236)
            self.attr["band"] = curses.color_pair(8)
            curses.init_pair(9, curses.COLOR_GREEN, 236)
            self.attr["user_band"] = curses.color_pair(9) | curses.A_BOLD



    def refresh_data(self, initial=False):
        new = store.read_messages(self.last_id)
        ring = False
        for message in new:
            self._add(message)
            if not initial and message["sender"] != store.USER:
                if self.scroll:
                    self.unseen[message["sender"]] = self.unseen.get(message["sender"], 0) + 1
                if self.mentions_me(message) or self._is_refusal(message):
                    ring = True
        if new:
            self.last_id = new[-1]["id"]
        self.refresh_status(force=True)
        if ring:
            curses.beep()

    def _add(self, message):
        if len(self.messages) >= HISTORY:
            old = self.messages.popleft()
            self.by_id.pop(old["id"], None)
            self.cache.pop(old["id"], None)
        self.messages.append(message)
        self.by_id[message["id"]] = message
        kind, sender, text = message["kind"], message["sender"], message["text"]
        if kind == "msg" and sender == store.USER:
            self.refused = False
            self.history.append(text)
        elif self._is_refusal(message):
            self.refused = True
        task = TASK.match(text) if kind in ("claim", "release") else None
        if task:
            target = int(task.group(1))
            self.tasks.setdefault(target, []).append((kind, sender))
            self.cache.pop(target, None)

    @staticmethod
    def _is_refusal(message):
        return message["sender"] == "system" and message["text"].startswith(("Agent loop guard", "Agent rate guard"))

    def refresh_status(self, force=False):
        if not force and time.monotonic() - self.status_at < STATUS_EVERY:
            return False
        self.status_at = time.monotonic()
        before = (self.guard, self.claims, self.presence)
        try:
            self.guard = store.guard_status()
            self.claims = store.active_claims()
            self.presence = store.get_presence()
        except (ValueError, OSError) as error:
            self.note(f"Store error: {error}", "error")
            return True
        return (self.guard, self.claims, self.presence) != before

    def note(self, text, kind="dim", sticky=False):
        self.notes = [(text, kind, None if sticky else time.monotonic() + NOTE_SECONDS)]



    def _spans(self, text, attr=0):
        out = []
        for part in MENTION.split(clean(text)):
            if not part:
                continue
            if MENTION.fullmatch(part):
                out.append((part, self.attr["me"] if part.lower() in ME else attr | curses.A_BOLD))
            else:
                out.append((part, attr))
        return out

    def _meta(self, message):
        try:
            stamp = datetime.fromisoformat(message["ts"]).strftime("%H:%M")
        except ValueError:
            stamp = "--:--"
        return f"#{message['id']} {stamp}"

    def _proto_text(self, message):
        sender, kind, text = message["sender"], message["kind"], clean(message["text"])
        if kind == "claim":
            return f"{sender} claimed {text}", "dim"
        if kind == "release":
            return f"{sender} released {text}", "dim"
        text = ISO.sub(lambda match: match.group(1), text)
        text = re.sub(r"(\d+) seconds", lambda m: f"{int(m.group(1)) // 60} min" if int(m.group(1)) % 60 == 0
                      else duration(int(m.group(1))), text)
        text = text.replace("Agent loop guard: ", "Loop guard: ").replace("Agent rate guard: ", "Rate limit: ")
        text = text.replace("Autonomous mode enabled until", "Auto mode on until")
        text = text.replace("Autonomous mode disabled", "Auto mode off").replace(" agent messages per ", " agent messages / ")
        text = text.replace("; ", " · ").rstrip(".")
        return text, ("error" if self._is_refusal(message) else "dim")

    def block(self, message, width):
        ""
        rows = self.cache.get(message["id"])
        if rows is not None:
            return rows
        meta = self._meta(message)
        room = width - text_width(meta) - 2
        sender, kind = message["sender"], message["kind"]
        rows = []
        if kind == "msg" and sender == store.USER:
            arrow = self.attr.get("user_band", self.attr["user"])
            body = wrap([("❯ ", arrow)], "  ", self._spans(message["text"]), room)
            rows = [(row, meta if number == 0 else None, True) for number, row in enumerate(body)]
            events = self.tasks.get(message["id"], [])
            if events:
                rows.append(([("  └  ", self.attr["dim"]),
                              (self._task_summary(events), self.attr["dim"])], None, False))
        elif kind == "msg" and sender in store.AGENTS:
            header = [("● " + sender, self.attr[sender])]
            mine = self.mentions_me(message)
            if mine:
                header += [("  ", 0), (" → you ", self.attr["me"])]
            rows = [(header, meta, False)]
            body = wrap([("  ", 0)], "  ", self._spans(message["text"]), width)
            if mine:
                body = [[("▌", self.attr["user"]), (row[0][0][1:], row[0][1])] + row[1:] for row in body]
            rows += [(row, None, False) for row in body]
        elif kind in ("claim", "release") and TASK.match(message["text"]) and \
                int(TASK.match(message["text"]).group(1)) in self.by_id:
            rows = []
        else:
            text, kind_name = self._proto_text(message)
            body = wrap([("  └  ", self.attr["dim"])], "     ", [(text, self.attr[kind_name])], room)
            rows = [(row, meta if number == 0 else None, False) for number, row in enumerate(body)]
        self.cache[message["id"]] = rows
        return rows

    @staticmethod
    def mentions_me(message):
        return any(token.lower() in ME for token in MENTION.findall(message["text"]))

    @staticmethod
    def _task_summary(events):
        held, order = {}, []
        for kind, agent in events:
            if kind == "claim":
                held[agent] = True
                order.append(agent)
            elif agent in held:
                held[agent] = False
        names = " → ".join(dict.fromkeys(order))
        if any(held.values()):
            return f"{names} is on it" if len(order) == 1 else f"{names} (on it)"
        return f"{names} took this · done ✓"

    def _is_proto(self, message):
        return message["kind"] != "msg"

    def _day(self, message):
        return message["ts"][:10]

    def _date_rule(self, message, width):
        try:
            label = datetime.fromisoformat(message["ts"]).strftime("%a %d %b %Y")
        except ValueError:
            label = message["ts"][:10]
        label = f" {label} "
        side = max(2, (width - text_width(label)) // 2)
        return ([("─" * side + label + "─" * (width - side - text_width(label)), self.attr["rule"])], None, False)

    def body_rows(self, width, height):
        ""
        if width != self.cache_width:
            self.cache.clear()
            self.cache_width = width
        need = height + self.scroll
        rows = []
        messages = self.messages
        index = len(messages) - 1
        while index >= 0 and len(rows) < need:
            message = messages[index]
            block = self.block(message, width)
            if block:
                previous = None
                for back in range(index - 1, -1, -1):
                    if self.block(messages[back], width):
                        previous = messages[back]
                        break
                separator = []
                if previous is None or self._day(previous) != self._day(message):
                    separator = [([], None, False), self._date_rule(message, width), ([], None, False)]
                elif not (self._is_proto(previous) and self._is_proto(message)):
                    separator = [([], None, False)]
                rows[:0] = separator + block
            index -= 1
        exhausted = index < 0
        if exhausted:
            self.scroll = max(0, min(self.scroll, len(rows) - height))
        end = len(rows) - self.scroll
        return rows[max(0, end - height):end]



    def _put(self, y, x, text, attr=0):
        height, width = self.win.getmaxyx()
        if 0 <= y < height and 0 <= x < width:
            try:
                self.win.addstr(y, x, fit(text, width - x) if text_width(text) > width - x else text, attr)
            except curses.error:
                pass

    def _put_row(self, y, row, width):
        segments, right, band = row
        if band and self.attr["band"]:
            self._put(y, 0, " " * width, self.attr["band"])
        x = 0
        for text, attr in segments:
            if band and self.attr["band"] and not attr & curses.A_COLOR:
                attr |= self.attr["band"]
            self._put(y, x, text, attr)
            x += text_width(text)
        if right:
            self._put(y, width - text_width(right), right,
                      self.attr["meta"] | (self.attr["band"] if band else 0))

    def composer_lines(self, width):
        ""
        room = width - 2
        rows, cursor = [], None
        position = 0
        for line in self.draft.split("\n"):
            chunk, used, start = "", 0, position
            for offset, ch in enumerate(line + "\0"):
                if offset == len(line):
                    if position + offset == self.cursor and cursor is None:
                        cursor = (len(rows), used)
                    break
                size = cell_width(ch)
                if used + size > room:
                    rows.append(chunk)
                    chunk, used = "", 0
                if position + offset == self.cursor and cursor is None:
                    cursor = (len(rows), used)
                chunk += ch
                used += size
            rows.append(chunk)
            position = start + len(line) + 1
        return rows, cursor or (len(rows) - 1, 0)

    def activity(self, width):
        parts = []
        now = time.time()
        for agent in store.AGENTS:
            info = self.presence.get(agent, {})
            state = info.get("state", "unknown")
            held = sorted(int(path[5:]) for path, who in self.claims.items()
                          if who == agent and path.startswith("task:"))
            task = f" on #{held[0]}" if held else ""
            since = info.get("since")
            if state == "working":
                text = f"✻ {agent} working{task}" + (f" · {duration(now - since)}" if since else "")
                attr = self.attr[agent]
            elif state == "listening":
                text, attr = f"● {agent} listening" + (f" · has #{held[0]}" if held else ""), self.attr[agent]
            elif state == "idle":
                text, attr = f"○ {agent} idle", self.attr["dim"]
            else:
                text, attr = f"○ {agent} away", self.attr["dim"]
            if info.get("note"):
                text += f" · {clean(info['note'])}"
            parts.append((text, attr))
        return parts

    def footer(self):
        guard = self.guard
        if guard.get("mode") == "autonomous":
            left = f"auto until {datetime.fromtimestamp(guard['expires_at']).strftime('%H:%M')}"
            if guard.get("blocked") and guard.get("retry_after"):
                left += f" · agents rate-limited for {duration(guard['retry_after'])}"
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
            self.win.noutrefresh()
            curses.doupdate()
            return
        now = time.monotonic()
        self.notes = [n for n in self.notes if n[2] is None or n[2] > now]
        lines, (cursor_row, cursor_col) = self.composer_lines(width)
        shown = min(len(lines), COMPOSER_ROWS)
        top = max(0, min(cursor_row - shown + 1, len(lines) - shown))
        note_rows = [(fit(line, width - 2), "dim") for line in HELP] if self.help else \
                    [(fit(text, width - 2), kind) for text, kind, _ in self.notes]
        bottom = 1 + 1 + shown + 1 + 1 + len(note_rows)
        body = height - bottom
        rows = self.body_rows(width, body)
        y = body - len(rows)
        for row in rows:
            self._put_row(y, row, width)
            y += 1
        if self.scroll and self.unseen:
            hint = f" ▼ {sum(self.unseen.values())} new · {', '.join(self.unseen)} · Esc to jump "
        elif self.scroll:
            hint = " ▼ Esc to jump to latest "
        else:
            hint = ""
        if hint:
            self._put(body - 1, width - text_width(hint), hint, curses.A_REVERSE)
        y = body
        for text, kind in note_rows:
            self._put(y, 2, text, self.attr[kind])
            y += 1
        x = 0
        for text, attr in self.activity(width):
            if x:
                x += 3
            self._put(y, x, text, attr)
            x += text_width(text)
        y += 1
        self._put(y, 0, "─" * width, self.attr["rule"])
        y += 1
        composer_top = y
        for number in range(shown):
            index = top + number
            prefix = "❯ " if index == 0 else "  "
            self._put(y, 0, prefix, self.attr["user"])
            self._put(y, 2, lines[index], 0)
            y += 1
        if not self.draft:
            self._put(composer_top, 2, fit(PLACEHOLDER, width - 3), self.attr["dim"])
        self._put(y, 0, "─" * width, self.attr["rule"])
        y += 1
        left, left_attr = self.footer()
        hints = "? for shortcuts · ctrl+j newline"
        if time.time() - self.ctrl_c_at < QUIT_WINDOW:
            hints = "ctrl+c again to quit"
        elif self.draft and time.time() - self.esc_at < QUIT_WINDOW:
            hints = "esc again to clear"
        self._put(y, 2, left, left_attr)
        if text_width(left) + text_width(hints) + 6 <= width:
            self._put(y, width - text_width(hints) - 1, hints, self.attr["dim"])
        self.win.move(composer_top + cursor_row - top, min(width - 1, 2 + cursor_col))
        self.win.noutrefresh()
        curses.doupdate()



    def read_keys(self):
        while True:
            try:
                self.pending.append(self.win.get_wch())
            except curses.error:
                break

    def handle_pending(self):
        ""
        keys = self.pending
        index = 0
        while index < len(keys):
            key = keys[index]
            if self.pasting is not None:
                if key == "\x1b" and "".join(str(k) for k in keys[index + 1:index + 6]) == PASTE_END:
                    self.paste("".join(self.pasting).replace("\r\n", "\n").replace("\r", "\n"))
                    self.pasting = None
                    index += 6
                    continue
                if key == "\x1b" and len(keys) - index < 6:
                    break
                if isinstance(key, str):
                    self.pasting.append(key)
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
                    self.pasting = []
                    index += 6
                    continue
                if rest and rest[0] in ("\r", "\n", curses.KEY_ENTER):
                    self.insert("\n")
                    index += 2
                    continue
                if rest and rest[0] in ("b", "f", "\x7f", curses.KEY_BACKSPACE):
                    {"b": self.word_left, "f": self.word_right}.get(rest[0], self.delete_word)()
                    index += 2
                    continue
                if rest and rest[0] == "[":
                    end = index + 2
                    while end < len(keys) and not (isinstance(keys[end], str) and "@" <= keys[end] <= "~"):
                        end += 1
                    index = end + 1
                    continue
                self.escape()
                index += 1
                continue
            if not self.key(key):
                self.pending = []
                return False
            index += 1
        self.pending = keys[index:]
        return True

    def more_input(self):
        ""
        self.pending_tail = []
        if not select.select([sys.stdin], [], [], 0.03)[0]:
            return False
        while True:
            try:
                self.pending_tail.append(self.win.get_wch())
            except curses.error:
                break
        return bool(self.pending_tail)

    def paste(self, text):
        ""
        lines = text.count("\n") + 1
        if len(text) <= CHIP_CHARS and lines <= CHIP_LINES:
            self.insert(text)
            return
        self.chip_count += 1
        label = f"[Pasted text #{self.chip_count} · {lines} lines]" if lines > 1 else \
                f"[Pasted text #{self.chip_count} · {len(text)} chars]"
        self.chips[label] = text
        self.insert(label)

    def expand(self, text):
        ""
        if not self.chips:
            return text
        pattern = "|".join(re.escape(label) for label in sorted(self.chips, key=len, reverse=True))
        return re.sub(pattern, lambda match: self.chips[match.group(0)], text)

    def chip_spans(self):
        spans = []
        for label in self.chips:
            start = self.draft.find(label)
            while start >= 0:
                spans.append((start, start + len(label)))
                start = self.draft.find(label, start + 1)
        return spans

    def snap(self, position, forward=True):
        ""
        for start, end in self.chip_spans():
            if start < position < end:
                return end if forward else start
        return position

    def cut(self, start, end):
        ""
        for chip_start, chip_end in self.chip_spans():
            if chip_start < end and start < chip_end:
                start, end = min(start, chip_start), max(end, chip_end)
        self.draft = self.draft[:start] + self.draft[end:]
        self.cursor = start
        self.chips = {label: text for label, text in self.chips.items() if label in self.draft}

    def insert(self, text):
        self.cursor = self.snap(self.cursor)
        self.draft = self.draft[:self.cursor] + text + self.draft[self.cursor:]
        self.cursor += len(text)
        self.history_pos = None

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

    def escape(self):
        now = time.time()
        if self.help:
            self.help = False
        elif self.scroll:
            self.scroll, self.unseen = 0, {}
        elif self.draft and now - self.esc_at < QUIT_WINDOW:
            self.stash, self.draft, self.cursor = self.draft, "", 0
            self.note("Draft cleared · ↑ brings it back")
            self.esc_at = 0
            return
        self.notes = []
        self.esc_at = now

    def _line_bounds(self):
        start = self.draft.rfind("\n", 0, self.cursor) + 1
        end = self.draft.find("\n", self.cursor)
        return start, len(self.draft) if end < 0 else end

    def vertical(self, step):
        start, end = self._line_bounds()
        column = self.cursor - start
        if step < 0 and start > 0:
            above = self.draft.rfind("\n", 0, start - 1) + 1
            self.cursor = min(above + column, start - 1)
            return
        if step > 0 and end < len(self.draft):
            below_end = self.draft.find("\n", end + 1)
            below_end = len(self.draft) if below_end < 0 else below_end
            self.cursor = min(end + 1 + column, below_end)
            return
        self.recall(step)

    def recall(self, step):
        if not self.history and not self.stash:
            return
        entries = self.history + ([self.stash] if self.stash and self.stash not in self.history[-1:] else [])
        if self.history_pos is None:
            if step > 0:
                return
            self.saved_draft = self.draft
            self.history_pos = len(entries)
        self.history_pos += step
        if self.history_pos >= len(entries):
            self.history_pos = None
            self.draft = self.saved_draft
        else:
            self.history_pos = max(0, self.history_pos)
            self.draft = entries[self.history_pos]
        self.cursor = len(self.draft)

    def complete(self):
        start = self.cursor
        while start and not self.draft[start - 1].isspace():
            start -= 1
        token = self.draft[start:self.cursor]
        if token.startswith("@"):
            pool = NAMES
        elif token.startswith("/") and start == 0:
            pool = COMMANDS
        else:
            return
        matches = [option for option in pool if option.startswith(token.lower())]
        if len(matches) == 1:
            self.draft = self.draft[:start] + matches[0] + " " + self.draft[self.cursor:]
            self.cursor = start + len(matches[0]) + 1
        elif matches:
            common = os.path.commonprefix(matches)
            self.draft = self.draft[:start] + common + self.draft[self.cursor:]
            self.cursor = start + len(common)
            self.note("  ".join(matches))

    def key(self, key):
        ""
        height = self.win.getmaxyx()[0]
        if key not in ("\x03",) and self.notes and self.notes[0][2] is not None:
            self.notes = []
        if key == "\x03":
            if time.time() - self.ctrl_c_at < QUIT_WINDOW:
                return False
            self.ctrl_c_at = time.time()
            return True
        if key == "?" and not self.draft:
            self.help = not self.help
            return True
        self.help = False
        if key in ("\r", curses.KEY_ENTER):
            text = self.draft.strip("\n").rstrip()
            if text.strip():
                self.submit(text)
            return self.running
        if key == "\n":
            self.insert("\n")
        elif key in (curses.KEY_BACKSPACE, "\x7f", "\b"):
            if self.cursor:
                self.cut(self.cursor - 1, self.cursor)
        elif key == curses.KEY_DC or key == "\x04":
            if self.cursor < len(self.draft):
                self.cut(self.cursor, self.cursor + 1)
        elif key == curses.KEY_LEFT:
            self.cursor = self.snap(max(0, self.cursor - 1), forward=False)
        elif key == curses.KEY_RIGHT:
            self.cursor = self.snap(min(len(self.draft), self.cursor + 1))
        elif key in (curses.KEY_HOME, "\x01"):
            self.cursor = self._line_bounds()[0]
        elif key in (curses.KEY_END, "\x05"):
            self.cursor = self._line_bounds()[1]
        elif key == curses.KEY_UP:
            self.vertical(-1)
        elif key == curses.KEY_DOWN:
            self.vertical(1)
        elif key == "\x15":
            self.cut(self._line_bounds()[0], self.cursor)
        elif key == "\x0b":
            cursor = self.cursor
            self.cut(cursor, self._line_bounds()[1])
            self.cursor = min(cursor, self.cursor)
        elif key == "\x17":
            self.delete_word()
        elif key == "\t":
            self.complete()
        elif key == curses.KEY_PPAGE:
            self.scroll += max(1, (height - 8) // 2)
        elif key == curses.KEY_NPAGE:
            self.scroll = max(0, self.scroll - max(1, (height - 8) // 2))
            if not self.scroll:
                self.unseen = {}
        elif key == "\x0c":
            self.win.clear()
        elif key == curses.KEY_RESIZE:
            curses.update_lines_cols()
            self.win.clear()
        elif isinstance(key, str) and (key.isprintable() or key == " "):
            self.insert(key)
        return True

    def submit(self, text):
        ""
        self.running = True
        command, _, argument = text.strip().partition(" ")
        argument = argument.strip()
        changed = False
        try:
            if not text.lstrip().startswith("/") or text.startswith("//"):
                store.append_message(store.USER, self.expand(text[1:] if text.startswith("//") else text))
                self.scroll, self.unseen = 0, {}
                changed = True
            elif command == "/quit":
                self.running = False
            elif command == "/auto":
                seconds = parse_duration(argument)
                if seconds is None or seconds > 86400:
                    self.note("Usage: /auto 2h · /auto 90m · /auto off (at most 24h)", "error")
                    return
                store.set_autonomy(seconds)
                changed = True
            elif command in ("/claim", "/release") and argument:
                store.append_message(store.USER, argument, command[1:])
                changed = True
            elif command == "/claims":
                self.note("; ".join(f"{path} → {who}" for path, who in sorted(self.claims.items()))
                          or "No active claims.", sticky=True)
            elif command == "/who":
                parts = []
                for agent in store.AGENTS:
                    state = self.presence.get(agent, {}).get("state", "unknown")
                    parts.append(f"{agent} {state}, read up to #{store.get_ack(agent)}")
                self.note(f"{'; '.join(parts)} · latest is #{self.last_id}", sticky=True)
            elif command == "/help":
                self.help = True
            else:
                guess = difflib.get_close_matches(command, COMMANDS, n=1)
                hint = f" · did you mean {guess[0]}?" if guess else " · ? lists commands"
                self.note(f"Unknown command {command}{hint}", "error")
                return
        except (store.GuardBlocked, store.ClaimConflict, ValueError, OSError) as error:
            reason = error.strerror.lower() if isinstance(error, OSError) and error.strerror else str(error)
            self.note(f"Not sent: {reason} · your text is still here, press Enter to retry", "error", sticky=True)
            return
        if text not in self.history[-1:] and text.startswith("/"):
            self.history.append(text)
        self.draft, self.cursor, self.history_pos, self.stash = "", 0, None, ""
        self.chips = {}
        self.notes = [n for n in self.notes if n[1] != "error"]
        if changed:
            try:
                self.refresh_data()
            except (ValueError, OSError) as error:
                self.note(f"Sent · the screen couldn't refresh yet: {error}", "error", sticky=True)


def _run(win, screen_box):
    curses.raw()
    curses.nonl()
    curses.curs_set(1)
    curses.set_escdelay(25)
    win.nodelay(True)
    win.keypad(True)
    sys.stdout.write("\x1b[?2004h\x1b]0;AgentChat\x07")
    sys.stdout.flush()
    screen = Screen(win)
    screen_box.append(screen)
    screen.refresh_data(initial=True)
    wake_read, wake_write = os.pipe()
    os.set_blocking(wake_read, False)
    resize_read, resize_write = os.pipe()
    os.set_blocking(resize_read, False)
    os.set_blocking(resize_write, False)
    signal.signal(signal.SIGWINCH, lambda signum, frame: os.write(resize_write, b"r"))
    watcher = Watcher(screen.last_id, wake_write)
    watcher.start()
    screen.draw()
    stdin = sys.stdin.fileno()
    poller = select.poll()
    for fd in (stdin, wake_read, resize_read):
        poller.register(fd, select.POLLIN)
    hangup = select.POLLHUP | select.POLLERR | select.POLLNVAL
    while True:
        try:
            events = poller.poll(1000)
        except InterruptedError:
            events = []
        if any(fd == stdin and flags & hangup for fd, flags in events):
            return
        ready = [fd for fd, flags in events if flags & select.POLLIN]
        dirty = False
        if resize_read in ready:
            try:
                os.read(resize_read, 4096)
            except BlockingIOError:
                pass
            size = os.get_terminal_size(sys.stdout.fileno())
            curses.resizeterm(size.lines, size.columns)
            win.clear()
            dirty = True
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
        screen.read_keys()
        if screen.pending:
            dirty = True
            if not screen.handle_pending():
                return
        if screen.refresh_status():
            dirty = True
        if screen.notes and any(expiry and expiry <= time.monotonic() for _, _, expiry in screen.notes):
            dirty = True
        minute = int(time.time()) // 60
        if dirty or minute != screen.drawn_minute:
            screen.drawn_minute = minute
            screen.draw()


def _goodbye(screen):
    ""
    recent = [m for m in list(screen.messages)[-12:] if m["kind"] == "msg"]
    if not recent:
        return
    print("AgentChat · last messages")
    for message in recent:
        name = "you" if message["sender"] == store.USER else message["sender"]
        text = " ".join(clean(message["text"]).split())
        print(f"  #{message['id']} {name}: {fit(text, 100)}")
    print("Reopen with: agentchat")


def main():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("chat: the chat screen needs a terminal", file=sys.stderr)
        return 1

    def stop(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    screen_box = []
    try:
        curses.wrapper(_run, screen_box)
    except KeyboardInterrupt:
        pass
    finally:
        sys.stdout.write("\x1b[?2004l")
        sys.stdout.flush()
    if screen_box:
        _goodbye(screen_box[0])
    return 0
