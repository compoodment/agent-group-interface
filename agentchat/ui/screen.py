""

import curses
import os
import threading
import time
from collections import deque

from agentchat import store, ui_state
from agentchat.ui.composer import Composer
from agentchat.ui.render import Renderer
from agentchat.ui.text import ME, TASK


HISTORY = 1000
STATUS_EVERY = 5
NOTE_SECONDS = 20


class Screen(Renderer, Composer):
    def __init__(self, win):
        self.win = win
        self.messages = deque()
        self.by_id = {}
        self.tasks = {}
        self.expanded = set()
        self.body_height = 20
        self.found = None
        self.view = None
        self.new_after = None
        self.marked = self.marked_at = 0
        self.drafts = None
        self.saved_state, self.edited_at = None, None
        self.cache = {}
        self.cache_width = None
        self.last_id = 0
        self.guard = {"blocked": False, "agent_streak": 0, "limit": store.GUARD_LIMIT, "mode": "supervised"}
        self.refused = False
        self.claims = {}
        self.presence = {}
        self.status_wanted = threading.Event()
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
                     "band": 0, "rule": A.A_DIM, "key": A.A_BOLD, "code": A.A_BOLD}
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
        curses.init_pair(10, 110 if rich else curses.COLOR_CYAN, -1)
        self.attr["code"] = curses.color_pair(10)
        if rich and os.environ.get("AGENTCHAT_THEME", "dark") != "light":
            curses.init_pair(8, -1, 236)
            self.attr["band"] = curses.color_pair(8)
            curses.init_pair(9, curses.COLOR_GREEN, 236)
            self.attr["user_band"] = curses.color_pair(9) | curses.A_BOLD



    def refresh_data(self, initial=False):
        if initial and hasattr(store, "read_tail"):
            new = store.read_tail(HISTORY)
        else:
            new = store.read_messages(self.last_id)
        ring = False
        for message in new:
            self._add(message)
            if not initial and message["sender"] != store.USER:
                if self.scroll or self.view is not None:
                    self.unseen[message["sender"]] = self.unseen.get(message["sender"], 0) + 1
                if self.mentions_me(message) or self._is_refusal(message):
                    ring = True
        if new:
            self.last_id = new[-1]["id"]
        if not initial:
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



    def open_state(self):
        try:
            marker = ui_state.get_read_marker()
            self.marked = marker
            if self.messages and self.messages[0]["id"] <= marker < self.last_id:
                self.new_after = marker
        except (ValueError, OSError) as error:
            self.note(f"Read marker unavailable: {error}", "error")
        try:
            self.drafts = ui_state.DraftSession()
        except (ValueError, OSError) as error:
            self.note(f"Draft saving unavailable: {error}", "error")
            return
        for warning in self.drafts.warnings:
            self.note(warning, "error", sticky=True)
        restored = self.drafts.restored
        if restored:
            self.draft, self.cursor = restored["draft"], restored["cursor"]
            self.chips, self.chip_count = dict(restored["chips"]), restored["chip_count"]
            self.note("Restored your unsent draft")
        self.saved_state = self._draft_state()

    def _draft_state(self):
        return (self.draft, self.cursor, dict(self.chips), self.chip_count)

    def save_draft(self, now=False):
        ""
        if not self.drafts:
            return
        state = self._draft_state()
        if state == self.saved_state:
            self.edited_at = None
            return
        if self.edited_at is None:
            self.edited_at = time.monotonic()
        if not now and time.monotonic() - self.edited_at < 1:
            return
        try:
            self.drafts.save(*state)
            self.saved_state, self.edited_at = state, None
        except (ValueError, OSError) as error:
            self.note(f"Draft not saved: {error}", "error")
            self.edited_at = time.monotonic()

    def mark_seen(self, now=False):
        ""
        if self.last_id <= self.marked or (not now and time.monotonic() - self.marked_at < 2):
            return
        self.marked_at = time.monotonic()
        try:
            self.marked = ui_state.mark_read(self.last_id)
        except (ValueError, OSError):
            pass

    def close_state(self):
        self.save_draft(now=True)
        self.mark_seen(now=True)
        if self.drafts:
            self.drafts.close()

    def refresh_status(self, force=False):
        ""
        self.status_wanted.set()

    def apply_status(self, result):
        ""
        if isinstance(result, Exception):
            self.note(f"Store error: {result}", "error")
            return True
        before = (self.guard, self.claims, self.presence)
        self.guard, self.claims, self.presence = result
        return result != before

    def note(self, text, kind="dim", sticky=False):
        self.notes = [(text, kind, None if sticky else time.monotonic() + NOTE_SECONDS)]
