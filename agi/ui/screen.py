""

import curses
import functools
import os
import queue
import re
import threading
import textwrap
import time
from collections import deque

from agi import gates, store, ui_state, updates
from agi.ui import composer
from agi.ui.composer import QUIT_WINDOW, Composer
from agi.ui import panel_style, pixbuf, sound
from agi.ui.desktop import Desktop
from agi.ui.render import RAIL_WIDTH, Renderer
from agi.ui.text import ME, TASK, clean, duration, fit


HISTORY = 1000
STATUS_EVERY = 2
NOTE_SECONDS = 20



GATE_OUTCOMES = {"integrated": ("✓ Passed", "panel"), "passed": ("✓ Passed", "panel"),
                 "failed": ("✗ Failed", "error"), "busy": ("– Busy", "dim")}

NAMED_COLOURS = {"white": (255, 255, 255), "lightblue": (190, 225, 255), "blue": (106, 134, 242),
                 "cyan": (95, 215, 215), "teal": (0, 175, 175), "green": (135, 215, 135), "yellow": (215, 175, 95),
                 "orange": (255, 175, 95), "red": (255, 95, 95), "pink": (255, 135, 215), "magenta": (215, 95, 215),
                 "violet": (175, 135, 255), "purple": (135, 95, 215), "grey": (178, 178, 178), "gray": (178, 178, 178)}


def colour_rgb(value):
    ""
    if isinstance(value, str) and len(value) == 7 and value.startswith("#"):
        try:
            return tuple(int(value[i:i + 2], 16) for i in (1, 3, 5))
        except ValueError:
            return None
    return NAMED_COLOURS.get(value)


def luminance(rgb):
    return (0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]) / 255


def nearest_256(rgb):
    ""
    levels = (0, 95, 135, 175, 215, 255)
    cube = [min(range(6), key=lambda i: abs(levels[i] - channel)) for channel in rgb]
    best = (16 + 36 * cube[0] + 6 * cube[1] + cube[2], tuple(levels[i] for i in cube))
    grey = min(range(24), key=lambda i: abs(8 + 10 * i - sum(rgb) / 3))
    candidates = [best, (232 + grey, (8 + 10 * grey,) * 3)]
    return min(candidates, key=lambda item: sum((a - b) ** 2 for a, b in zip(item[1], rgb)))[0]


def nearest_8(rgb):
    basic = {curses.COLOR_RED: (205, 0, 0), curses.COLOR_GREEN: (0, 205, 0), curses.COLOR_YELLOW: (205, 205, 0),
             curses.COLOR_BLUE: (0, 0, 238), curses.COLOR_MAGENTA: (205, 0, 205), curses.COLOR_CYAN: (0, 205, 205),
             curses.COLOR_WHITE: (229, 229, 229)}
    return min(basic, key=lambda colour: sum((a - b) ** 2 for a, b in zip(basic[colour], rgb)))


class Attrs(dict):
    ""

    def __missing__(self, key):
        return self["participant_mention"] if str(key).endswith("_mention") else self["participant"]


def without_enter(keys):
    ""
    kept, index, inside = [], 0, False
    while index < len(keys):
        key = keys[index]
        if key == "\x1b" and "".join(str(k) for k in keys[index + 1:index + 6]) == (composer.PASTE_END if inside
                                                                                    else composer.PASTE_START):
            kept += keys[index:index + 6]
            index, inside = index + 6, not inside
            continue
        if inside or key not in ("\r", curses.KEY_ENTER):
            kept.append(key)
        index += 1
    return kept


class Writer(threading.Thread):
    ""

    def __init__(self, wake_fd):
        super().__init__(daemon=True)
        self.jobs, self.done, self.wake_fd = queue.Queue(), queue.Queue(), wake_fd

    def submit(self, kind, function, *args):
        self.jobs.put((kind, function, args))

    def run(self):
        while True:
            kind, function, args = self.jobs.get()
            try:
                self.done.put((kind, function(*args), None))
            except Exception as error:
                self.done.put((kind, None, error))
            self.jobs.task_done()
            try:
                os.write(self.wake_fd, b"w")
            except BlockingIOError:
                pass

    def drain(self, timeout):
        ""
        deadline = time.monotonic() + timeout
        while self.jobs.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.05)
        return not self.jobs.unfinished_tasks


class Screen(Renderer, Composer):
    image_note_shown = frozenset()

    def __init__(self, win):
        self.win = win
        self.messages = deque()
        self.by_id = {}
        self.tasks = {}
        self.task_list = None
        self.todo_list = None
        self.todo_filter = None
        self.todo_history = {}
        self.todo_all = None
        self.board = None
        self.board_kind = "tasks"
        self.gate_board = None
        self.body_height = 20
        self.hint_shown = False
        self.pinned = None
        self.rows_top, self.shown_rows, self.row_owners = 0, [], []
        self.found = None
        self.highlight = None
        self.view = None
        self.new_after = None
        self.marked = 0
        self.seen = 0
        self.seen_written_at = 0
        self.interacted = False
        self.last_key_at = time.monotonic()
        self.drafts = None
        self.focused = True
        self.away = 0
        self.desktop = Desktop()
        self.title = "AGI"
        self.saved_state, self.edited_at = None, None
        self.writer = None



        self.background_reads = False
        self.background_wake = None
        self.reads, self.read_since = 0, None
        self.refreshing = self.refresh_wanted = False
        self.loaded = False
        self.after_load = []
        self.opening = False
        self.held = []
        self.fresh_rows = {}
        self.nav = 0
        self.sending_since = None
        self.sending = None
        self.typed_ahead = []
        self.closing = False
        self.force_quit = False
        self.unsaved = ""
        self.cache = {}
        self.cache_width = self.cache_day = None
        self.last_id = 0
        self.guard = {"mode": None}
        self.retry_deadline = None
        self.refused = False
        self.claims = {}
        self.presence = {}
        self.acks = {}
        self.wakes = {}
        self.marks = {}
        self.status_wanted = threading.Event()
        self.draft, self.cursor = "", 0
        self.history, self.history_pos, self.stash = [], None, ""
        self.scroll = 0
        self.unseen = {}
        self.notes = []
        self.whatsnew = self.release_board = None
        self.decision_board = None
        self.help = False
        self.asked = False
        self.esc_at = self.ctrl_c_at = 0
        self.pending = []
        self.pending_tail = []
        self.mouse_events = deque()
        self.menu_index = 0
        self.menu_closed = False
        self.pasting = None
        self.paste_at = 0.0
        self.chips = {}
        self.chip_count = 0
        self.saved_draft = ("", {}, [])
        self.stash_chips = {}
        self.images = []
        self.stash_images = []
        self.attaching = 0
        self.chip_numbers = {}
        self.drawn_minute = 0
        self.running = True
        self._colors()

    def _colors(self):
        A = curses
        self.attr = Attrs({"user": A.A_BOLD, "claude": A.A_BOLD, "codex": A.A_BOLD, "dim": A.A_DIM,
                     "error": A.A_BOLD, "admin": A.A_BOLD, "meta": A.A_DIM, "me": A.A_REVERSE | A.A_BOLD,
                     "band": 0, "rule": A.A_DIM, "key": A.A_BOLD, "code": A.A_BOLD, "menu_on": A.A_REVERSE,
                     "found": A.A_REVERSE, "sending": A.A_DIM, "quote": A.A_DIM, "panel": 0, "raised": 0,
                     "p_rule": A.A_DIM | A.A_BOLD, "ok": A.A_BOLD, "warn": A.A_BOLD,
                     "participant": A.A_BOLD, "participant_mention": 0})
        self.on_band = {}
        if os.environ.get("NO_COLOR") or not curses.has_colors():
            return
        curses.use_default_colors()
        rich = curses.COLORS >= 256
        light = os.environ.get("AGI_THEME") == "light"


        palette = {"user": (28 if light else 157) if rich else curses.COLOR_GREEN,
                   "claude": (166 if light else 173) if rich else curses.COLOR_YELLOW,

                   "codex": (26 if light else 69) if rich else curses.COLOR_BLUE,
                   "error": curses.COLOR_RED,

                   "admin": (136 if light else 178) if rich else curses.COLOR_CYAN}
        for number, (name, color) in enumerate(palette.items(), 1):
            curses.init_pair(number, color, -1)
            self.attr[name] |= curses.color_pair(number)


        self.participant_pairs = [6, 7]
        curses.init_pair(6, (127 if light else 176) if rich else curses.COLOR_MAGENTA, -1)
        self.attr["participant"] |= curses.color_pair(6)
        curses.init_pair(7, (96 if light else 182) if rich else curses.COLOR_MAGENTA, -1)
        self.attr["participant_mention"] = curses.color_pair(7)
        self._participant_colours(rich, light)
        self.attr["ok"], self.attr["warn"] = self.attr["user"], self.attr["admin"]

        curses.init_pair(10, (25 if light else 110) if rich else curses.COLOR_CYAN, -1)
        if rich:
            curses.init_pair(11, 16, 220)
            self.attr["found"] = curses.color_pair(11)
        self.attr["code"] = curses.color_pair(10)
        if rich:
            band = 254 if light else 236
            curses.init_pair(8, -1, band)
            self.attr["band"] = curses.color_pair(8)
            curses.init_pair(9, palette["user"], band)
            self.attr["user_band"] = curses.color_pair(9) | curses.A_BOLD

        soft = {"claude": (137 if light else 180) if rich else curses.COLOR_YELLOW,
                "codex": (26 if light else 69) if rich else curses.COLOR_BLUE,
                "admin": (94 if light else 143) if rich else curses.COLOR_CYAN}
        for number, (name, color) in enumerate(soft.items(), 12):
            curses.init_pair(number, color, -1)
            self.attr[f"{name}_mention"] = curses.color_pair(number)
        self.attr.update({"panel": 0, "p_rule": self.attr["rule"] | A.A_BOLD, "raised": 0})
        if rich and curses.COLOR_PAIRS > 50:
            curses.init_pair(44, -1, 254 if light else 236)
            self.attr["raised"] = curses.color_pair(44)
        if rich and curses.COLOR_PAIRS > 40:
            for pair in (*range(1, 6), 10, *range(12, 15)):
                curses.init_pair(20 + pair, curses.pair_content(pair)[0], band)
                self.on_band[pair] = 20 + pair

            for pair in self.participant_pairs:
                twin = 20 + pair if pair < 10 else 100 + pair
                if twin < curses.COLOR_PAIRS:
                    curses.init_pair(twin, curses.pair_content(pair)[0], band)
                    self.on_band[pair] = twin

    def _participant_colours(self, rich, light):
        ""
        try:
            profiles = store.agent_profiles()
        except (OSError, ValueError):
            return
        pair = 50
        for agent, profile in profiles.items():
            if agent in ("claude", "codex") or pair + 1 >= curses.COLOR_PAIRS:
                continue
            rgb = colour_rgb(profile.get("colour", ""))
            if rgb is None:
                continue
            if light and luminance(rgb) > 0.55:
                rgb = tuple(channel * 0.45 for channel in rgb)
            soft = tuple(channel + (255 - channel) * (0.3 if not light else 0) for channel in rgb)
            for number, (name, value) in enumerate(((agent, rgb), (f"{agent}_mention", soft)), pair):
                curses.init_pair(number, nearest_256(value) if rich else nearest_8(value), -1)
                self.attr[name] = curses.color_pair(number) | (curses.A_BOLD if name == agent else 0)
                self.participant_pairs.append(number)
            pair += 2



    def refresh_data(self, initial=False, first=None):
        ""
        if not self.background_reads:
            new, fresh, early = self._fetch(initial, self.last_id, first)
            self._show_new(new, fresh, initial)
            if early:
                self.note(early, "error")
            return
        if self.refreshing:
            self.refresh_wanted = True
            return
        self.refreshing, after = True, self.last_id
        self.read_store(lambda: self._fetch(initial, after, first), lambda result: self._fetched(result, initial))

    def _fetch(self, initial, after, first=None):
        ""
        early = first() if first else None
        if initial and hasattr(store, "read_tail"):
            new = store.read_tail(HISTORY)
        else:
            new = store.read_messages(after)
        fresh = {}
        for message in new:
            if "removal_of" in message:
                number = message["removal_of"]
                found = store.read_messages(number - 1, limit=1)
                fresh[number] = found[0] if found and found[0]["id"] == number else None
        return new, fresh, early

    def _fetched(self, result, initial):
        ""
        self.refreshing = False
        if isinstance(result, Exception):
            self.note(f"Store error: {result}", "error")
        else:
            new, fresh, early = result
            try:
                self._show_new(new, fresh, initial)
            except (ValueError, OSError) as error:
                self.note(f"Store error: {error}", "error")
            if early:
                self.note(early, "error")
        if initial:
            self.loaded, waiting, self.after_load = True, self.after_load, []
            for work in waiting:
                work()
        if self.refresh_wanted:
            self.refresh_wanted = False
            self.refresh_data()

    def read_store(self, work, then):
        ""
        if not self.background_reads:
            try:
                result = work()
            except Exception as error:
                result = error
            then(result)
            return
        if not self.reads:
            self.read_since = time.monotonic()
        self.reads += 1

        def landed(result):
            self.reads -= 1
            then(result)
        self.in_background(work, landed)

    def waiting_for_drive(self):
        ""
        return bool(self.reads and self.read_since is not None and time.monotonic() - self.read_since > composer.SLOW_READ)

    def _show_new(self, new, fresh, initial):
        if not initial:
            new = [message for message in new if message["id"] > self.last_id]
        self.fresh_rows = fresh
        try:
            self._apply_new(new, initial)
        finally:
            self.fresh_rows = {}

    def _apply_new(self, new, initial):
        ring, notify, mentioned = None, [], None



        anchor = self._view_anchor() if not initial and new and self.scroll and self.view is None else None
        for message in new:
            self._add(message)
            if "removal_of" in message:
                continue
            if not initial and message["sender"] != store.USER:
                if self.scroll or self.view is not None:
                    self.unseen[message["id"]] = message["sender"]
                addressed = self.addressed_to_me(message)
                if addressed or self._is_refusal(message):
                    ring = (message, self.why_addressed(message) or "a guard refused a post")
                if addressed:
                    mentioned = ring
                    if not self.focused:
                        notify.append(message)
                if not self.focused and message["kind"] == "msg":
                    self.away += 1
        if new:
            self.last_id = new[-1]["id"]
            self.update_marks()
        if anchor is not None:
            self._restore_anchor(anchor)
        if not initial:
            self.request_status()
        if ring:
            curses.beep()
            sound.log("terminal bell", *ring)
        if notify:
            self.desktop_notify(notify)
        elif mentioned and self.focused and sound.mode() == "always":
            sound.log("sound (always)", *mentioned)
            sound.play()

    def _view_anchor(self):
        ""
        below = 0
        for message, block in self.blocks_backward(self.cache_width or 80):
            if below + len(block) > self.scroll:
                return message["id"], self.scroll - below
            below += len(block)
        return None

    def _restore_anchor(self, anchor):
        message_id, inside = anchor
        below = 0
        for message, block in self.blocks_backward(self.cache_width or 80):
            if message["id"] == message_id:
                self.scroll = below + inside
                return
            below += len(block)

    def _forget(self, number):
        ""
        if number in self.fresh_rows:
            fresh = self.fresh_rows[number]
        else:
            found = store.read_messages(number - 1, limit=1)
            fresh = found[0] if found and found[0]["id"] == number else None
        old = self.by_id.get(number)
        old_texts = {old["text"]} if old else set()
        posted = getattr(self, "posted", {})
        if number in posted:
            old_texts.add(posted.pop(number))
        saved = [view for view, _ in getattr(self, "jumped_from", ())]
        views = [self.messages, *(view for view in [getattr(self, "view", None), *saved] if view)]
        for view in views:
            for index, message in enumerate(view):
                if message["id"] == number:
                    old_texts.add(message["text"])
                    view[index] = fresh or dict(message, text="(removed)", attachments=[])
        if old is not None:
            self.by_id[number] = fresh or dict(old, text="(removed)", attachments=[])
        self.cache.pop(number, None)
        for view in views:
            for message in view:
                linked = store._REPLY_PREFIX.match(message["text"])
                if message.get("reply_to") == number or (linked and int(linked[1]) == number):
                    self.cache.pop(message["id"], None)
        tag = f"#{number} "
        self.notes = [(f"#{number} (removed)", kind, until) if text.startswith(tag) else (text, kind, until)
                      for text, kind, until in self.notes]
        self.history = [text for text in self.history if text not in old_texts]
        if self.history_pos is not None and self.draft in old_texts:
            self.draft, self.cursor = "", 0
        self.history_pos = None

    def _add(self, message):
        if "removal_of" in message:
            self._forget(message["removal_of"])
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
            if not hasattr(self, "posted"):
                self.posted = {}
            self.posted[message["id"]] = text
        elif self._is_refusal(message):
            self.refused = True
        task = TASK.match(text) if kind in ("claim", "release") else None
        if task and kind == "claim" and message.get("doing_update"):
            task = None
        if task:
            target = int(task.group(1))
            ended = "done" if kind == "release" and message.get("done") is True else kind
            self.tasks.setdefault(target, []).append((ended, sender, message["ts"]))
            self.cache.pop(target, None)

    @staticmethod
    def _is_refusal(message):
        return message["sender"] == "system" and message["text"].startswith(("Agent loop guard", "Agent rate guard"))

    def why_addressed(self, message):
        ""
        if self.mentions_me(message):
            return "mentions you"
        return "answers your message" if self.addressed_to_me(message) else None

    def image_support_missing(self, kind):
        ""
        if kind == "attach":
            self.attaching = max(0, self.attaching - 1)
        else:
            self.notes = [note for note in self.notes if note[0] != "Reading the clipboard…"]
        if kind not in self.image_note_shown:
            self.image_note_shown = self.image_note_shown | {kind}
            self.note(pixbuf.MISSING_NOTE if kind == "attach" else pixbuf.CLIPBOARD_NOTE, "error")

    def desktop_notify(self, messages):
        ""
        if not self.notify_on:
            return
        latest = messages[-1]
        verb = "replied to" if self.why_addressed(latest) == "answers your message" else "mentioned"
        title = f"{latest['sender']} {verb} you" + (f" (+{len(messages) - 1} more)" if len(messages) > 1 else "")
        self.desktop.notify(title, fit(" ".join(clean(latest["text"]).split()), 200), latest)



    def open_state(self):
        try:
            quiet = os.environ.get("AGI_RELEASE_NOTICE") == "0"
            self.whatsnew = None if quiet else updates.unread_release(store.USER)
        except (ValueError, OSError):
            self.whatsnew = None
        try:
            marker = ui_state.get_read_marker()
            self.marked = self.seen = marker
        except (ValueError, OSError) as error:
            self.note(f"Read marker unavailable: {error}", "error")
        if self.loaded or not self.background_reads:
            self.mark_new()
        else:
            self.after_load.append(self.mark_new)



        self.opening = True
        self.read_store(ui_state.DraftSession, self.drafts_opened)

    def mark_new(self):
        if self.messages and self.messages[0]["id"] <= self.marked < self.last_id:
            self.new_after = self.marked

    def drafts_opened(self, session):
        self.opening = False
        held, self.held = self.held, []
        if isinstance(session, Exception):
            self.note(f"Draft saving unavailable: {session}", "error")
        else:
            self.drafts = session
            for warning in self.drafts.warnings:
                self.note(warning, "error", sticky=True)
            restored = self.drafts.restored
            if restored:
                self.draft, self.cursor = restored["draft"], restored["cursor"]
                self.chips, self.chip_count = dict(restored["chips"]), restored["chip_count"]
                self.images = [dict(ref) for ref in restored.get("attachments", [])]
                self.note("Restored your unsent draft")
                kept = without_enter(held)
                if len(kept) < len(held):
                    self.note("Restored your unsent draft · your Enter waited: press it again to send")
                held = kept
            self.saved_state = self._draft_state()
        self.pending = held + self.pending
        if held and self.background_wake is not None:
            try:
                os.write(self.background_wake, b"k")
            except OSError:
                pass

    def open_position(self, anchor):
        ""
        if anchor in self.by_id:
            if not self.jump_to(anchor):
                self.view = None
            return
        self.nav += 1

        def show(view, nav=self.nav):
            if nav != self.nav:
                return
            self.view = None if isinstance(view, Exception) else view
            if not self.jump_to(anchor):
                self.view = None
        self.read_store(lambda: store.read_messages(max(0, anchor - 15), limit=40), show)

    def _draft_state(self):
        return (self.draft, self.cursor, dict(self.chips), self.chip_count, [dict(ref) for ref in self.images])

    def save_draft(self, now=False):
        ""
        if not self.drafts or self.sending:
            return
        state = self._draft_state()
        if state == self.saved_state:
            self.edited_at = None
            return
        if self.edited_at is None:
            self.edited_at = time.monotonic()
        if not now and time.monotonic() - self.edited_at < 1:
            return
        if self.writer:
            self.writer.submit("save", functools.partial(self.drafts.save, attachments=state[4]), *state[:4])
            self.saved_state, self.edited_at = state, None
            return
        try:
            self.drafts.save(*state[:4], attachments=state[4])
            self.saved_state, self.edited_at = state, None
        except (ValueError, OSError) as error:
            self.note(f"Draft not saved: {error}", "error")
            self.edited_at = time.monotonic()

    def apply_writes(self):
        ""
        changed = False
        while self.writer and not self.writer.done.empty():
            kind, result, error = self.writer.done.get()
            changed = True
            if kind in ("seen", "position"):
                continue
            if kind == "todo-next":
                self.next_todo_result(result, error)
                continue
            if kind == "todo-history":
                if error is None:
                    item_id, records = result
                    self.todo_history[item_id] = records
                continue
            if kind == "todo-check":
                self.note(f"Not saved · {error}" if error else result, "error" if error else "dim")
                continue
            if isinstance(error, pixbuf.ImageSupportMissing) and kind in ("attach", "clipboard"):
                self.image_support_missing(kind)
                continue
            if kind == "attach":
                self.attached(result, error)
                continue
            if kind == "copy":
                self.copied(result, error)
                continue
            if kind == "clipboard":
                self.pasted(result, error)
                continue
            if kind == "save":
                if error:
                    self.saved_state = None
                    reason = error.strerror.lower() if isinstance(error, OSError) and error.strerror else str(error)
                    if self.closing:
                        self.closing = False
                        self.note(f"Draft not saved: {reason} · your text is still here; Ctrl+C twice to retry",
                                  "error", sticky=True)
                    else:
                        self.note(f"Draft not saved: {reason}", "error")
                continue
            snapshot, self.sending = self.sending, None
            if error:
                reason = error.strerror.lower() if isinstance(error, OSError) and error.strerror else str(error)
                self.note(f"Not sent: {reason} · your text is still here, press Enter to retry", "error", sticky=True)
                self._keep_typed_ahead()
                continue
            self.draft, self.cursor, self.history_pos, self.stash, self.chips = "", 0, None, "", {}
            self.stash_chips, self.images = {}, []
            self.saved_state = self._draft_state()
            self.notes = [n for n in self.notes if n[1] != "error"]
            try:
                self.refresh_data()
            except (ValueError, OSError) as error:
                self.note(f"Sent · the screen couldn't refresh yet: {error}", "error", sticky=True)
            self._replay_typed_ahead()
        return changed

    def _keep_typed_ahead(self):
        ""
        ahead, self.typed_ahead = self.typed_ahead, []
        text = "".join("\n" if key in ("\r", "\n") else key for key in ahead
                       if key in ("\r", "\n") or key.isprintable())
        if text.strip():
            self.draft = self.draft.rstrip("\n") + "\n" + text.lstrip("\n")
            self.cursor = len(self.draft)

    def _replay_typed_ahead(self):
        ""
        ahead, self.typed_ahead = self.typed_ahead, []
        for index, key in enumerate(ahead):
            if self.sending:
                self.typed_ahead = ahead[index:] + self.typed_ahead
                return
            self.key(key)

    def capture_seen(self):
        ""

        if self.interacted and self.view is None and not self.scroll and not self.draft.startswith("/"):
            self.seen = max(self.seen, self.last_id)
        self.interacted = False

    def flush_seen(self, now=False):
        ""
        if self.seen <= self.marked or (not now and time.monotonic() - self.seen_written_at < 2):
            return
        self.seen_written_at, target = time.monotonic(), self.seen

        def write():
            try:
                self.marked = max(self.marked, ui_state.mark_read(target))
            except (ValueError, OSError):
                pass
        if now:
            write()
        else:
            threading.Thread(target=write, daemon=True).start()

    def writes_pending(self):
        return bool(self.writer and (self.sending or self.writer.jobs.unfinished_tasks))

    def queue_final_writes(self):
        ""
        if not self.writer:
            return
        self.save_draft(now=True)
        if self.seen > self.marked:
            self.writer.submit("seen", ui_state.mark_read, self.seen)
            self.marked = self.seen

    def absorb_unhandled(self):
        ""
        keys = [key for key in self.held + self.pending if key != "\x03"]
        self.held, self.pending = [], []
        if not keys:
            return False
        keys = without_enter(keys)
        had = (self.draft, self.cursor, dict(self.chips), list(self.images))
        if self.abandoned is not None and self.draft == self.abandoned:
            self.draft, self.cursor, self.chips = "", 0, {}
        self.opening = False
        self.pending = keys
        try:
            self._handle_pending()
            if self.pasting is not None:
                self.paste("".join(self.pasting).replace("\r\n", "\n").replace("\r", "\n"))
                self.pasting = None
        except Exception:
            self.draft, self.cursor, self.chips, self.images = had[0], had[1], had[2], had[3]
        self.pending = []
        return True

    def close_state(self):
        before_session = self.opening
        if self.opening and not self.force_quit:
            end = time.monotonic() + 1.5
            while self.opening and time.monotonic() < end and self.background_reads:
                self.take_background()
                time.sleep(0.02)
        absorbed = self.absorb_unhandled()
        if before_session or self.abandoned is not None:
            if self.draft.strip() or self.images:
                self.unsaved = self.expand(self.draft)
            if self.drafts and not self.opening and not self.force_quit:
                self.unsaved = ""
        if absorbed and self.writer and not self.force_quit:
            self.save_draft(now=True)
        if self.writer:
            if self.abandoned is not None:
                self.save_draft(now=True)
            finished = self.writer.drain(3 if self.abandoned is not None else 0 if self.force_quit else 15)
            self.apply_writes()
            self.writer = None
            dirty = bool(self.draft or self.images) and self._draft_state() != self.saved_state
            if self.force_quit or not finished:


                if self.sending or dirty or not finished or self.abandoned is not None:
                    draft, _, chips, *_ = self.sending or self._draft_state()
                    self.chips = chips
                    self.unsaved = self.expand(draft)
                return
            if self.drafts:
                self.drafts.close()
            return
        self.save_draft(now=True)
        self.flush_seen(now=True)
        if self.drafts:
            self.drafts.close()

    def request_status(self):
        ""
        self.status_wanted.set()

    def apply_status(self, result):
        ""
        if isinstance(result, Exception):
            self.note(f"Store error: {result}", "error")
            return True
        guard, claims, presence, latest, tasks, todos, acks, wakes = result
        before = (self.guard, self.claims, self.presence, self.task_list, self.todo_all, self.acks, self.wakes)
        self.set_guard(guard)
        self.claims, self.presence, self.task_list, self.todo_all = claims, presence, tasks, todos
        self.todo_list = None if todos is None else [todo for todo in todos if todo["result"] is None]
        if self.todo_focus == 0 and self.todo_list and self.todo_filter is None:
            items = [todo["id"] for _, _, todo in self.todo_entries() if todo]
            self.todo_focus = items[0] if items else 0
        self.acks, self.wakes = acks, wakes
        changed = (guard, claims, presence, tasks, todos, acks, wakes) != before
        if (acks, wakes) != before[5:]:
            self.update_marks()
        if changed and self.board and self.notes == self.board:
            self.show_board(self.board_kind, fresh=False)
        if latest > self.last_id:
            try:
                self.refresh_data()
            except (ValueError, OSError) as error:
                self.note(f"Store error: {error}", "error")
            changed = True
        return changed

    def gates_visible(self):
        return self.notes == getattr(self, "gate_board", None)

    def show_release(self):
        ""
        release = updates.current_release()
        if release is None:
            self.note("No release notes for this version.")
            return
        width = max(20, self.win.getmaxyx()[1] - (RAIL_WIDTH + 1 if self.rail_shown else 0) - 4)
        rows = []
        items = []
        for line in release["markdown"].splitlines():
            bare = line.strip()
            if items and bare and items[-1] and not bare.startswith(("- ", "* ", "#")):
                items[-1] += " " + bare
            else:
                items.append(bare)
        for item in items:
            if item.startswith("#"):
                rows.append((item.lstrip("# "), "key"))
                continue
            rows += [(text, "dim") for text in textwrap.wrap(item, width, subsequent_indent="  ")] or [("", "dim")]
        self.show_read("whatsnew", f"AGI {release['version']} · {release['date']}", rows)
        self.release_board = self.notes
        self.acknowledge_release(release["version"])

    def acknowledge_release(self, version=None):
        version = version or (self.whatsnew or {}).get("version")
        self.whatsnew = None
        if version:
            try:
                self.off_thread(updates.acknowledge_release, store.USER, version)
            except (ValueError, OSError) as error:
                self.note(f"Couldn't record that you've read it: {error}", "error")

    def show_decisions(self):
        ""
        try:
            records = self.off_thread(store.list_decisions)
        except (OSError, ValueError) as error:
            self.note(f"Decisions unavailable: {error}", "error")
            return
        if not records:
            self.note("No marked questions yet: an agent marks one with its choices (1a, 1b, …).")
            return
        rows, opens = [], {}
        for record in sorted(records, key=lambda record: -record["question_id"]):
            opens[len(rows)] = (record["question_id"], self.go_to)
            picks = sorted(record["selections"].items(), key=lambda pick: int(pick[0]))
            chosen = " ".join(pick["choice"] + ("✎" if pick["qualified"] else "") for _, pick in picks)
            asked = sorted({code[:-1] for code in record["choices"]}, key=int)
            open_ = [number for number in asked if number not in record["selections"]]
            where = sorted({pick["answer_id"] for _, pick in picks})
            line = f"#{record['question_id']} {record['project']} · {chosen or 'no answer yet'}"
            if where:
                line += " · in " + " ".join(f"#{answer}" for answer in where)
            if record["review_answer_id"]:
                line += f" · needs a look: #{record['review_answer_id']}"
            elif open_ and chosen:
                line += " · open: " + " ".join(open_)
            rows.append((line, "dim"))
            question = self.by_id.get(record["question_id"])
            if question:
                plain = re.sub(r"\*\*|`", "", " ".join(clean(question["text"]).split()))
                rows.append(("  " + plain[:200], "dim"))
        self.show_read("decisions", "Decisions · newest first · ✎ you added words", rows, opens)
        self.decision_board = self.notes

    def show_found(self, query, before=None, below=False):
        ""
        from agi import history_view
        try:
            result = self.off_thread(history_view.find, query, before=before, limit=8)
        except (OSError, ValueError) as error:
            if not below:
                self.note(str(error), "error")
            return
        hits = result["messages"]
        if not hits:
            if not below:
                self.note(f"No messages match {query!r}", "error")
            return
        if not below:
            self.keep_place()
        if below:
            rows = [(f"Older matches{' (more with /find)' if result['more'] else ''} · click a # to jump, Tab "
                     "returns", "key")]
        else:
            rows = [(f"Found {len(hits)}{'+' if result['more'] else ''} for {query!r} · newest first · click a # "
                     "to jump, Tab returns · Esc closes", "key")]
        for hit in hits:
            when = hit["ts"][11:16]
            plain = re.sub(r"\*\*|`", "", " ".join(clean(hit["text"]).split()))
            rows.append((f"#{hit['id']} {hit['sender']} {when} · {plain[:160]}", "dim"))
        found = [(text, kind, composer.UNTIL_KEY) for text, kind in rows]
        above = [(text, kind, composer.UNTIL_KEY) for text, kind, _ in self.notes] if below else []
        self.notes = above + found
        self.start_pick(len(above))

    def show_catchup(self):
        ""
        from agi import history_view
        after = self.new_after if self.new_after is not None else self.marked
        try:
            view = self.off_thread(history_view.catch_up, after or 0)
        except (OSError, ValueError) as error:
            self.note(f"Catch-up unavailable: {error}", "error")
            return
        link = {"decision": "#", "message": "#", "task": "#", "todo": "T"}
        rows = [("Since you last read · click a # or T to open it · Tab returns · Esc closes", "key")]
        for title, key, kind in (("Waiting for you", "waiting", "user"), ("Finished", "finished", "dim"),
                                 ("In hand", "active", "dim")):
            items = view[key]
            if not items:
                continue
            rows.append((f"{title} ({len(items)})", kind))
            for item in items[:8]:
                plain = re.sub(r"\*\*|`", "", " ".join(clean(item["text"]).split()))
                rows.append((f"  {link.get(item['kind'], '#')}{item['id']} · {plain[:150]}", "dim"))
            if len(items) > 8:
                rows.append((f"  and {len(items) - 8} more", "dim"))
        if len(rows) == 1:
            rows.append(("Nothing is waiting for you.", "dim"))
        rows.append((f"{view['other_unread']} other unread message{'s' if view['other_unread'] != 1 else ''} stay "
                     "unread below the new line.", "dim"))
        self.notes = [(text, kind, composer.UNTIL_KEY) for text, kind in rows]
        self.keep_place()
        self.start_pick()

    def show_gates(self):
        self.notes = self.gate_board = [("Checking integration gates…", "dim", composer.UNTIL_KEY)]
        self.request_status()

    def apply_gates(self, snapshot):
        rail = self.rail_shown and snapshot != self.gate_snapshot
        self.gate_snapshot = snapshot
        if not self.gates_visible():
            return rail
        rows = [("── Gates · ↑↓ choose · Enter opens · Esc closes ", "rule", composer.UNTIL_KEY)]
        for project, stage, owner, queued in snapshot or ():

            what = ("– Idle" if stage == "Idle" else "? Unknown" if stage == "Status unavailable"
                    else "● Running" if project == gates.LAPTOP else f"● Running · {stage.lower()}")
            line = f"{project}\t{what}"
            rows.append((line, "panel" if stage == "Idle" else "key", composer.UNTIL_KEY))
            if queued:
                rows.append((f"  Queued\t{len(queued)} waiting", "dim", composer.UNTIL_KEY))
        last = {}
        for run in getattr(self, "gate_receipts", None) or ():
            if run["project"] not in last or run["finished_at"] > last[run["project"]]["finished_at"]:
                last[run["project"]] = run
        if last:
            rows.append(("Last runs", "dim", composer.UNTIL_KEY))
            for project, run in sorted(last.items()):
                word, kind = GATE_OUTCOMES.get(run["outcome"], GATE_OUTCOMES["failed"])
                when = panel_style.friendly(run["finished_at"])
                rows.append((f"{project}\t{word} · {when}", kind, composer.UNTIL_KEY))
        if len(rows) == 1:
            rows.append(("Integration status unavailable", "dim", composer.UNTIL_KEY))
        changed = rows != self.gate_board
        self.notes = self.gate_board = rows
        projects = {project: (stage, owner, queued) for project, stage, owner, queued in snapshot or ()}
        live_end = next((at for at, row in enumerate(rows) if row[0] == "Last runs"), len(rows))
        self.row_actions = {index: functools.partial(self.open_gate, text.split("\t", 1)[0], projects[text.split("\t", 1)[0]], last.get(text.split("\t", 1)[0]))
                            for index, (text, kind, _) in enumerate(rows[:live_end])
                            if "\t" in text and text.split("\t", 1)[0] in projects}
        if self.pick not in self.row_actions:
            self.start_pick(1)
        return changed

    def open_gate(self, project, live, run):
        ""
        stage, owner, queued = live
        laptop = project == gates.LAPTOP
        branch, revision = (tuple(owner) + ("", "", "", None))[:2]
        lines = [("Idle" if stage == "Idle" else "Running" if laptop else f"Running · {stage}", "dim"), ("", "panel")]
        fields = [("Now", stage)]
        if branch:
            fields.append(("Branch", branch + (f" {revision}" if revision and not laptop else "")))
        if laptop and branch:
            agent, since = (tuple(owner) + ("", "", "", None))[2:4]
            fields += [("Filter", revision or "workspace")]
            fields += [("Agent", agent)] * bool(agent)
            fields += [("Since", panel_style.friendly(since))] * (since is not None)
        fields.append(("Next", ", ".join(queued) if queued else "nobody waiting"))
        if run:
            fields.append(("Last", GATE_OUTCOMES.get(run["outcome"], GATE_OUTCOMES["failed"])[0][2:].lower()
                           + f" · {panel_style.friendly(run['finished_at'])} · took {duration(run['duration'])}"))
            fields.append(("Of", run["branch"] + (f" {run['commit'][:9]}" if run.get("commit") else "")))
        for label, text in fields:
            lines += panel_style.field_rows(label, text, self.chat_width() - 6)
        self.pick, self.row_actions = None, {}
        self.show_read("gate", "Laptop checks" if laptop else f"{project} gate", lines)

    def set_guard(self, guard):
        ""
        self.guard = guard
        retry = guard.get("retry_after")
        rate = guard.get("mode") in ("normal", "custom", "auto", "autonomous")
        timed = guard.get("blocked") and rate and isinstance(retry, (int, float)) and retry > 0
        self.retry_deadline = time.monotonic() + retry if timed else None

    def retry_left(self):
        deadline = getattr(self, "retry_deadline", None)
        return max(0, deadline - time.monotonic()) if deadline else 0

    def ticking(self):
        ""
        working = any(info.get("state") == "working" and info.get("since")
                      and time.time() - info["since"] < 3600 for info in self.presence.values())
        hint = time.time() - max(self.ctrl_c_at, self.esc_at) < QUIT_WINDOW + 1
        return working or self.retry_left() > 0 or hint

    def note(self, text, kind="dim", sticky=False, until_key=False):
        ""
        expires = None if sticky else composer.UNTIL_KEY if until_key else time.monotonic() + NOTE_SECONDS
        self.notes = [(text, kind, expires)]
