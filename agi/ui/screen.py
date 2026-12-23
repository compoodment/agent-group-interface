"""Screen state and data refresh; drawing and input live in the Renderer and Composer mixins."""

import curses
import functools
import os
import queue
import re
import threading
import textwrap
import time
from collections import deque
from datetime import datetime

from agi import addressing, gates, store, ui_state, updates
from agi.ui import colours, composer, agents
from agi.ui.colours import NAMED_COLOURS, colour_rgb, luminance, nearest_8, nearest_256   # noqa: F401 (re-exported)
from agi.ui.composer import QUIT_WINDOW, Composer
from agi.ui.tasks_panel import TasksPanel
from agi.ui.thread_view import ThreadView
from agi.ui.todo_panel import TodoPanel
from agi.ui.who_panel import WhoPanel
from agi.ui import panel_state, panel_style, pixbuf, sound
from agi.ui.desktop import Desktop
from agi.ui.render import RAIL_WIDTH, Renderer
from agi.ui.text import ME, TASK, clean, duration, fit, reason


HISTORY = 1000              # messages read at a time, and kept until you scroll further back
OLDER_RETRY_S = 5           # after older messages couldn't be read
STATUS_EVERY = 2            # seconds between presence/guard/latest-id refreshes (also the missed-wake bound)
NOTE_SECONDS = 20           # transient notes clear after this, or on the next key


# a finished run's word and row style: the gate says integrated or failed, a laptop check passed, failed or busy
GATE_OUTCOMES = {"integrated": ("✓ Merged", "panel"), "passed": ("✓ Passed", "panel"),
                 "failed": ("✗ Failed", "error"), "busy": ("– Busy", "dim")}

AGENT_FIRST = 50      # the first colour pair of an agent; each takes two (its name, its @mention)
MOST_AGENTS = 32      # how many get a pair of their own, however many pairs the terminal has


def pair_plan(total, rich=True):
    """How many agents get colour pairs of their own on a terminal with `total` pairs. The layout, from
    AGENT_FIRST: their name and @mention pairs (2 each), then, on a 256-colour terminal, one band twin for each
    of those (the same colours on the rail's band), then the picker's swatches; the ranges never overlap. Any
    agent beyond this count is drawn in the shared agent style."""
    return max(0, min(MOST_AGENTS, (total - AGENT_FIRST - len(colours.SWATCHES)) // (4 if rich else 2)))


def swatch_pair(total, rich=True):
    """The first of the picker's swatch pairs: after the agents' pairs and their twins."""
    return AGENT_FIRST + (4 if rich else 2) * pair_plan(total, rich)


class Attrs(dict):
    """The screen's styles. An agent's name is kept as `name:ID` and its @mention as `mention:ID`, so no ID can
    take the place of a screen style (`dim`, `code`, `claude_mention`): the colon is not in any ID. One with no style
    of its own (beyond the pairs the terminal has) takes the shared agent style instead of failing the draw
   ."""

    def __missing__(self, key):
        return self["agent_mention"] if str(key).startswith("mention:") else self["agent"]


def without_enter(keys):
    """`keys` without the Enter presses outside a bracketed paste (a pasted line break stays)."""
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
    """Runs disk writes (sends, draft saves) in order off the input thread; results return through a pipe."""

    def __init__(self, wake_fd):
        super().__init__(daemon=True)
        self.jobs, self.done, self.wake_fd = queue.Queue(), queue.Queue(), wake_fd

    def submit(self, kind, function, *args):
        self.jobs.put((kind, function, args))

    def post(self, kind, result):
        """Hand a result to the screen before the running job has finished (a send's record, once it is durable)."""
        self.done.put((kind, result, None))
        try:
            os.write(self.wake_fd, b"w")
        except BlockingIOError:
            pass

    def run(self):
        while True:
            kind, function, args = self.jobs.get()
            try:
                self.done.put((kind, function(*args), None))
            except Exception as error:      # reported on screen by apply_writes
                self.done.put((kind, None, error))
            self.jobs.task_done()
            try:
                os.write(self.wake_fd, b"w")
            except BlockingIOError:
                pass                        # the main loop is already due to wake

    def drain(self, timeout):
        """Wait up to `timeout` seconds for queued writes (used when quitting). True if all finished."""
        deadline = time.monotonic() + timeout
        while self.jobs.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.05)
        return not self.jobs.unfinished_tasks


class Screen(Renderer, WhoPanel, TodoPanel, TasksPanel, ThreadView, Composer):
    image_note_shown = frozenset()   # which missing-GTK notes appeared this run: "attach", "clipboard"
    preview = None                   # (who, colour) a picker shows before it is saved
    look = None                      # the profiles and your colour the colour pairs were last defined from

    def __init__(self, win):
        self.win = win
        self.messages = deque()
        self.kept = HISTORY         # messages held: grows as you scroll back past them (no limit on how far)
        self.older = None           # None, "loading" or "done" (the chat's first message is held)
        self.by_id = {}
        self.tasks = {}             # user message id -> [(claim | release | done, agent, ts)] from task records
        self.task_list = None       # /tasks: store.list_tasks() from the status thread, over the whole log
        self.todo_list = None       # /todo: the open commitments (docs/Todo.md)
        self.todo_filter = None     # /todo's find field (Ctrl+F), None when closed (T6712)
        self.todo_history = None    # (item_id, records) newest-first for the open to-do, capped at 20 (T30081)
        self.todo_history_token = 0 # invalidates late todo-history reads after leaving or reopening
        self.todo_all = None        # every to-do, done ones too, so a clicked T number opens whatever it is
        self.questions = None       # marked questions still waiting on the user, from the status pass (T23638)
        self.board = None           # the notes /tasks or /todo put up: refreshed with each status pass while shown
        self.board_kind = "tasks"
        self.gate_board = None      # /gates notes, refreshed only while visible
        self.body_height = 20       # transcript rows at the last draw, for /find jumps
        self.hint_shown = False     # whether that draw had the scroll/history hint row
        self.pinned = None          # a message a jump put at the top, measured again at the next draw
        self.jumped_target = None   # retained jump target for Alt+T/Alt+Y until navigation (T30020)
        self.rows_top, self.shown_rows, self.row_owners = 0, [], []   # the drawn transcript, for clicks
        self.found = None           # (query, id) of the last /find match
        self.found_list = None      # {"query", "before", "exhausted", "shown_ids"} for /find from: paging (T29827)
        self.found_list_notes = None
        self.highlight = None       # the /find words shown highlighted, until Esc or a send
        self.view = None            # older messages shown by /find; None means the live transcript
        self.thread_pending = None  # (nav, place) of a /thread still being read (T22885)
        self.thread_removed = {}    # messages removed while that thread is read: their replacements (Codex, #24819)
        self.thread_targets = {}    # id(view): (root, picked, complete, messages) for each /thread view (T22885)
        self.unfolded = set()       # oldest ids of runs of task and to-do updates you opened (T22885, #22863)
        self.new_after = None       # the user's read marker at startup: a "new" rule goes after it
        self.marked = 0             # the read marker as last written
        self.seen = 0               # newest id the user has seen at the live bottom, waiting to be written
        self.seen_written_at = 0
        self.interacted = False     # set by real keys and focus-in; never by arrivals or focus-out
        self.last_key_at = time.monotonic()   # the status thread waits for a quiet moment before its cold scan
        self.drafts = None          # ui_state.DraftSession: the unsent draft survives crashes
        self.focused = True         # from the terminal's focus reports; notifications only when unfocused
        self.away = 0               # messages that arrived while unfocused, shown in the window title
        self.desktop = Desktop()    # popups coordinated with any other open screen of this chat
        self.title = "AGI"
        self.saved_state, self.edited_at = None, None
        self.writer = None          # Writer thread, set by the app; None means write in place (tests)
        # Store reads wait behind the store's lock, which a send stuck on a slow drive holds for minutes
        # while a storage operation holds the lock. The app sets background_reads: every read the input thread would make then runs
        # off it (read_store), and the screen keeps what it has and says it is waiting. Tests read in place.
        self.background_reads = False
        self.background_wake = None     # fd written when background work finishes, so the loop wakes at once
        self.reads, self.read_since = 0, None   # background store reads in flight, and when the first began
        self.refreshing = self.refresh_wanted = False   # a refresh read is in flight; another is wanted after it
        self.loaded = False         # the first read of the chat has come back
        self.after_load = []        # what waits for that first read: the reading position
        self.opening = False        # the draft session is still opening: keys wait in `held` until it has
        self.held = []              # raw keys, pastes included, read meanwhile; handled in order once it is open
        self.fresh_rows = {}        # removed message number -> its row as the store has it, read with a refresh
        self.nav = 0                # bumped by each jump and by Esc: a late history read for an older one is dropped
        self.sending_since = None
        self.sending = None         # the outgoing message while its send is in flight (else None)
        self.send_queued = None     # the box as it was at an Enter pressed while only the last send's cleanup was
                                    # left: sent then, only if the box is still exactly that
        self.outgoing = None        # your message not yet shown as saved, or one that did not go (see show_outgoing)
        self.closing = False        # quit asked while a write was in flight: waiting for it, visibly
        self.force_quit = False     # quit anyway: the unsaved text is printed on exit
        self.unsaved = ""           # text that a forced quit left neither sent nor saved
        self.cache = {}             # message id -> rows, valid for self.cache_width
        self.cache_width = self.cache_day = None
        self.last_id = 0
        self.guard = {"mode": None}         # filled by the status thread; the footer says "checking mode…" until then
        self.retry_deadline = None          # monotonic time a rate refusal ends, for the countdown
        self.refused = False        # a guard refusal happened since the last user message
        self.claims = {}
        self.presence = {}
        self.acks = {}              # agent -> the id they have handled through (status thread); {} until it arrives
        self.wakes = {}             # agent -> (first id, last id) ranges handed to it (wake receipts); {} until they arrive
        self.marks = {}             # message id -> ((agent, acked), ...): its read marks
        self.status_wanted = threading.Event()   # set to make the status thread refresh now
        self.draft, self.cursor = "", 0
        self.history, self.history_pos, self.stash = [], None, ""
        self.scroll = 0
        self.unseen = {}            # message id -> sender: arrived while scrolled up, not yet on screen
        self.notes = []             # transient rows: (text, attr_name, expires_at or None)
        self.whatsnew = self.release_board = None   # an unread release entry; /whatsnew's rows
        self.decision_board = None                  # /decisions' rows
        self.help = False
        self.asked = False          # the keys were opened by typing ? on an empty draft (the ? is in the draft)
        self.esc_at = self.ctrl_c_at = 0
        self.pending = []           # keys read but not yet handled (escape sequences)
        self.pending_tail = []      # keys fetched while finishing a split escape sequence
        self.mouse_events = deque()  # each KEY_MOUSE's details, read with it, in order
        self.menu_index = 0         # the selected row of the / command menu
        self.menu_closed = False    # Esc hides the menu until the next typed character
        self.pasting = None         # list of characters collected inside a bracketed paste
        self.paste_at = 0.0         # when its last character arrived
        self.chips = {}             # paste chip label -> the full pasted text
        self.chip_count = 0         # chip numbers never repeat within a session
        self.saved_draft = ("", {}, [])  # the draft in progress, its chips and images, while browsing history
        self.stash_chips = {}       # the chips of a draft cleared with Esc Esc
        self.images = []            # the draft's attached images (store references), in order
        self.stash_images = []      # the images of a draft cleared with Esc Esc
        self.attaching = 0          # images being stored by the writer thread
        self.chip_numbers = {}      # a chip moved to a new character keeps the number its label shows
        self.drawn_minute = 0       # activity durations redraw once a minute
        self.running = True
        self._colors()

    def _colors(self, look=None):
        """(Re)define every colour pair from the registry's profiles and your own colour. Pair numbers depend only on
        an agent's place in the registry, so a live change (a /colour, a picker preview, another window's save)
        redefines the same pairs and the next frame shows it. `look` is what agents.current_look() read."""
        A = curses
        self.look = look = look or agents.current_look()
        agents.remember(look[0])      # what the draw and the input thread read: never the store itself
        self.attr = Attrs({"user": A.A_BOLD, "dim": A.A_DIM,
                     "error": A.A_BOLD, "warn": A.A_BOLD, "meta": A.A_DIM, "me": A.A_REVERSE | A.A_BOLD,
                     "band": 0, "rule": A.A_DIM, "key": A.A_BOLD, "code": A.A_BOLD, "menu_on": A.A_REVERSE,
                     "found": A.A_REVERSE, "sending": A.A_DIM, "quote": A.A_DIM, "panel": 0, "raised": 0,
                     "p_rule": A.A_DIM | A.A_BOLD, "ok": A.A_BOLD, "warn": A.A_BOLD,
                     "agent": A.A_BOLD, "agent_mention": A.A_BOLD})
        self.on_band = {}                   # colour pair -> the same colour on your messages' band
        self.agent_pairs = []         # every agent's pairs, for the band twins below
        if hasattr(self, "cache"):
            self.cache.clear()              # rows drawn in the old colours are laid out again
        if os.environ.get("NO_COLOR") or not curses.has_colors():
            return
        curses.use_default_colors()
        rich = curses.COLORS >= 256
        light = os.environ.get("AGI_THEME") == "light"   # set by app.detect_theme() unless the user chose
        profiles, mine = look
        preview = getattr(self, "preview", None)         # (who, colour) while a picker shows a colour not yet saved
        if preview and preview[0] == "you":
            mine = preview[1]
        # your green: a fixed index like the agents' colours, so 256-colour terminals use the same one, as captures do
        # 157 is the nearest of 256 to the brand's #a3f0b8 on dark, 28 on light; a colour
        # you chose for yourself replaces it
        user = (28 if light else 157) if rich else curses.COLOR_GREEN
        chosen = colour_rgb(mine)
        if chosen is not None:
            user = self.terminal_colour(chosen, rich, light)
        palette = {"user": user,
                   "error": curses.COLOR_RED,
                   # a muted amber for warnings; with few colours cyan, which the other names don't use
                   "warn": (136 if light else 178) if rich else curses.COLOR_CYAN}
        numbers = {"user": 1, "error": 4, "warn": 5}
        for name, color in palette.items():
            curses.init_pair(numbers[name], color, -1)
            self.attr[name] |= curses.color_pair(numbers[name])
        # any agent the registry's colours can't reach (too many for the terminal's pairs): one shared colour,
        # a magenta the built-in names don't use
        self.agent_pairs = [6, 7]     # their colours on the bands too, below
        curses.init_pair(6, (127 if light else 176) if rich else curses.COLOR_MAGENTA, -1)
        self.attr["agent"] |= curses.color_pair(6)
        curses.init_pair(7, (96 if light else 182) if rich else curses.COLOR_MAGENTA, -1)
        self.attr["agent_mention"] = curses.color_pair(7)
        self._agent_colours(profiles, preview, rich, light)
        for number, name in enumerate(colours.SWATCHES, swatch_pair(curses.COLOR_PAIRS, rich)):  # the picker's samples, in the shade drawn here
            if number < curses.COLOR_PAIRS:
                curses.init_pair(number, self.terminal_colour(colour_rgb(name), rich, light), -1)
                self.attr[f"swatch_{name}"] = curses.color_pair(number)
        self.attr["ok"] = self.attr["user"]                                           # your green, the amber warn:
                                                                                      # done marks, counts left
        curses.init_pair(10, (25 if light else 110) if rich else curses.COLOR_CYAN, -1)
        if rich:                            # /find matches: dark text on yellow, readable in both themes
            curses.init_pair(11, 16, 220)
            self.attr["found"] = curses.color_pair(11)
        self.attr["code"] = curses.color_pair(10)
        if rich:                            # a faint band behind your own messages, in either theme
            band = 254 if light else 236
            curses.init_pair(8, -1, band)
            self.attr["band"] = curses.color_pair(8)
            curses.init_pair(9, palette["user"], band)
            self.attr["user_band"] = curses.color_pair(9) | curses.A_BOLD
        # @admin in text: paler than its name in headers but easy to read (the agents' own are set above)
        curses.init_pair(14, (94 if light else 143) if rich else curses.COLOR_CYAN, -1)
        self.attr["admin_mention"] = curses.color_pair(14)
        self.attr.update({"panel": 0, "p_rule": self.attr["rule"] | A.A_BOLD, "raised": 0})   # without 256 colours
        if rich and curses.COLOR_PAIRS > 50:     # the rail's band (B, #10785): the same tint as your messages' band
            curses.init_pair(44, -1, 254 if light else 236)   # 8-colour terminals keep a ruled rail instead
            self.attr["raised"] = curses.color_pair(44)
        if rich and curses.COLOR_PAIRS > 40:   # every coloured style on the band keeps the band behind it: a pair
            for pair in (1, 4, 5, 10, 14):     # with the default background punched a dark hole there
                curses.init_pair(20 + pair, curses.pair_content(pair)[0], band)
                self.on_band[pair] = 20 + pair
            for pair in self.agent_pairs:
                twin = 20 + pair if pair < 10 else pair + 2 * pair_plan(curses.COLOR_PAIRS, rich)
                if twin < curses.COLOR_PAIRS:
                    curses.init_pair(twin, curses.pair_content(pair)[0], band)
                    self.on_band[pair] = twin

    @staticmethod
    def terminal_colour(rgb, rich, light):
        """The terminal colour that stands for `rgb` here: its readable shade, the nearest of 256 or of 8."""
        shade = colours.readable(rgb, light)
        return nearest_256(shade) if rich else nearest_8(shade)

    def _agent_colours(self, profiles, preview, rich, light):
        """Every agent in the colour its profile names: a name or #rrggbb, matched to the nearest
        terminal colour, its @mention paler on a dark background. A built-in agent still on its provider's
        default colour keeps the provider's hand-picked look (agents.PROVIDERS). A colour too pale for a
        light background is darkened there. `preview`: (who, colour) overrides one while a picker shows it."""
        pair = AGENT_FIRST
        for place, (agent, profile) in enumerate(profiles.items()):
            if place >= pair_plan(curses.COLOR_PAIRS, rich):
                break                       # the rest keep the shared agent style
            value = preview[1] if preview and preview[0] == agent else profile.get("colour", "")
            kind = agents.provider_look({**profile, "colour": value})
            if kind:
                number = 1 if light else 0
                shades = (kind["name"][number] if rich else kind["basic"],
                          kind["mention"][number] if rich else kind["basic"])
            else:
                rgb = colour_rgb(value)
                if rgb is None:
                    pair += 2
                    continue
                shade = colours.readable(rgb, light)
                soft = tuple(channel + (255 - channel) * (0.3 if not light else 0) for channel in shade)
                convert = nearest_256 if rich else nearest_8
                shades = (convert(shade), convert(soft))
            for number, (name, terminal) in enumerate(((f"name:{agent}", shades[0]), (f"mention:{agent}", shades[1])), pair):
                curses.init_pair(number, terminal, -1)
                self.attr[name] = curses.color_pair(number) | (curses.A_BOLD if name.startswith("name:") else 0)
                self.agent_pairs.append(number)
            pair += 2

    def apply_look(self, look):
        """The saved colours as the status thread read them: redraw in them when they changed, as another window's
        save, /colour or an agent joining does. True when the screen changed."""
        if look is None or look == getattr(self, "look", None):
            return False
        try:
            self._colors(look)
        except curses.error:                # no terminal to define colours in (tests)
            self.look = look
            agents.remember(look[0])
        self.refresh_who()                  # an open /who shows the saved colours, whatever else the pass found
        return True

    def set_preview(self, preview):
        """Show a colour not saved yet (the picker): (who, colour), or None to go back to what is saved."""
        self.preview = preview
        try:
            self._colors(getattr(self, "look", None))
        except curses.error:                # no terminal to define colours in (tests)
            pass

    # -- data -------------------------------------------------------------

    def refresh_data(self, initial=False, first=None):
        """Show what the store has that the screen doesn't. With background_reads (the app) the read runs off the
        input thread: the screen keeps what it has and shows "Waiting for the drive…" until it returns. `first`
        is work for that same thread before the read (the startup recovery of a cut-off removal)."""
        if not self.background_reads:
            new, fresh, early = self._fetch(initial, self.last_id, first)
            self._show_new(new, fresh, initial)
            if early:
                self.note(early, "error")
            return
        if self.refreshing:                 # one read at a time; the next starts when this one lands
            self.refresh_wanted = True
            return
        self.refreshing, after = True, self.last_id
        self.read_store(lambda: self._fetch(initial, after, first), lambda result: self._fetched(result, initial))

    def _fetch(self, initial, after, first=None):
        """The store reads of a refresh: (new messages, the stored row of each removed one, first's result)."""
        early = first() if first else None
        if initial:
            new = store.read_tail(HISTORY)  # only the newest messages: fast first paint on long logs
        else:
            new = store.read_messages(after)
        fresh = {}
        for message in new:                 # _forget needs the removed row: read here, not on the input thread
            if "removal_of" in message:
                number = message["removal_of"]
                found = store.read_messages(number - 1, limit=1)
                fresh[number] = found[0] if found and found[0]["id"] == number else None
        return new, fresh, early

    def _fetched(self, result, initial):
        """A background refresh came back (main thread)."""
        self.refreshing = False
        if isinstance(result, Exception):
            self.note(f"The chat couldn't be read · {reason(result)}", "error")
        else:
            new, fresh, early = result
            try:
                self._show_new(new, fresh, initial)
            except (ValueError, OSError) as error:   # a bad log line: say so, keep the screen and the draft
                self.note(f"The chat couldn't be read or saved · {reason(error)}", "error")
            if early:
                self.note(early, "error")
        if initial:
            self.loaded, waiting, self.after_load = True, self.after_load, []
            for work in waiting:
                work()
        if self.refresh_wanted:
            self.refresh_wanted = False
            self.refresh_data()

    def load_older(self):
        """Scrolled to the oldest message held: read the page before it off this thread (the user, #26278: the
        wheel silently stopped 1,000 messages back). At the chat's first message there's nothing older."""
        older = getattr(self, "older", None)
        if isinstance(older, float) and time.monotonic() >= older:
            older = self.older = None       # a failed read is tried again after a pause, not on every frame
        if older is not None or self.view is not None or not self.messages:
            return
        first = self.messages[0]["id"]
        if first <= 1:
            self.older = "done"
            return
        self.older = "loading"
        self.read_store(lambda: store.read_before(first, HISTORY), self._older_landed)

    def _older_landed(self, result):
        """Main thread: put the older page above what's held. The view is counted from the bottom, so the rows
        on screen stay where they are and the wheel carries on into the new ones."""
        self.older = None
        if isinstance(result, Exception):
            self.older = time.monotonic() + OLDER_RETRY_S      # Ollama, #26310: at the top it asked every frame
            self.note(f"Older messages couldn't be read · {reason(result)}", "error")
            return
        first = self.messages[0]["id"] if self.messages else None
        added = [message for message in result if first is None or message["id"] < first
                 and message["id"] not in self.by_id]
        if not added:
            self.older = "done"
            return
        for message in reversed(added):
            self.messages.appendleft(message)
            self.by_id[message["id"]] = message
        self.kept = getattr(self, "kept", HISTORY) + len(added)   # the main loop redraws once background work lands

    def read_store(self, work, then):
        """Run a store read off the input thread and hand its result (or the exception) to `then` on it. The read
        waits behind the store's lock; the input thread never does (a send stuck in an fsync holds it for
        minutes, and the screen stayed empty and deaf to Esc). Without background_reads it runs here."""
        if not self.background_reads:
            try:
                result = work()
            except Exception as error:      # the same hand-over as the background run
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
        """True once a background store read has been pending long enough that it isn't just a slow frame."""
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
        ring, notify, mentioned = None, [], None   # the message that rang, and why
        # reading older messages: what's on screen stays put as new ones arrive below it (UI bug hunt,
        # 2026-11-18). Anchored on the message at the bottom of the view, not a row count: at the history
        # limit an arrival also drops rows at the top, and the count came out even (Codex, #1447)
        anchor = self._view_anchor() if not initial and new and self.scroll and self.view is None else None
        for message in new:
            self._add(message)
            self.thread_arrival(message)    # a reply to the open thread joins it (T22885.2)
            self.todo_history_arrival(message)   # a matching event joins the open to-do's history (T30081)
            self._landed(message)
            if "removal_of" in message:     # housekeeping, not news: no unread mark, no bell (Codex, #10642)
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
            self._settle_outgoing()
        if anchor is not None:
            self._restore_anchor(anchor)
        if not initial:                     # at startup the first draw comes first; status follows
            self.request_status()
        if ring:
            curses.beep()
            sound.log("terminal bell", *ring)
        if notify:
            self.desktop_notify(notify)    # with its sound, unless /sound off
        elif mentioned and self.focused and sound.mode() == "always":
            sound.log("sound (always)", *mentioned)
            sound.play()

    def _view_anchor(self):
        """(message id, its rows below the view's bottom edge) for the message at the bottom of the view; only
        the blocks below the view are measured."""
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
        """A message removed for good (T6551): its words leave this screen too: the row is read again as the store
        now has it, rows quoting it redraw, and it leaves the input history."""
        self.__dict__.get("mark_names", {}).pop(number, None)    # its words changed: who it was for is read again
        if number in self.fresh_rows:       # read with the refresh, off the input thread
            fresh = self.fresh_rows[number]
        else:
            found = store.read_messages(number - 1, limit=1)
            fresh = found[0] if found and found[0]["id"] == number else None
        old = self.by_id.get(number)
        old_texts = {old["text"]} if old else set()
        posted = getattr(self, "posted", {})
        if number in posted:                # your own post, even after it left the window: Up can't bring it back
            old_texts.add(posted.pop(number))
        saved = [view for view, _ in getattr(self, "jumped_from", ())]
        views = [self.messages, *(view for view in [getattr(self, "view", None), *saved] if view)]
        for view in views:                  # the chat, a jump's history view and the ones Tab goes back to
            for index, message in enumerate(view):
                if message["id"] == number:
                    old_texts.add(message["text"])
                    view[index] = fresh or dict(message, text="(removed)", attachments=[])
        if old is not None:
            self.by_id[number] = fresh or dict(old, text="(removed)", attachments=[])
        if getattr(self, "thread_pending", None) is not None:   # a thread being read holds the old words
            self.thread_removed[number] = fresh                 # (Codex, #24819)
        self.cache.pop(number, None)
        for view in views:                  # a reply's preview of it, linked or only by its ↪ prefix, read by the
            for message in view:            # shared rule (↪ #00101 is #101; Codex, #10649)
                if message.get("reply_to") == number or addressing.reply_id(message["text"]) == number:
                    self.cache.pop(message["id"], None)
        self.__dict__.setdefault("removed_ids", set()).add(number)
        replacement = fresh["text"] if fresh else "(removed)"
        redacted_task = None
        if getattr(self, "task_list", None) is not None:
            new_tasks = []
            for task in self.task_list:
                if task["id"] == number:
                    redacted_task = dict(task, text=replacement)
                    new_tasks.append(redacted_task)
                else:
                    new_tasks.append(task)
            if redacted_task is not None:
                self.task_list = new_tasks      # new list invalidates rail_sorted identity cache (T29974)
        panel = getattr(self, "panel_state", None)
        panel_shown = panel is not None and self.notes == getattr(self, "panel_notes", None)
        if (getattr(self, "confirming", None)
                and getattr(self, "confirm_labels", (None, None))[1] == f"Remove #{number}"):
            self.confirming = self.confirm_still = self.confirm_warning = None
            self.note(f"#{number} was already removed")
        elif panel_shown and panel.kind == "decisions":
            updated, changed, skip_preview = [], False, False
            for row in panel.rows:
                if skip_preview and row.item is None and row.text.startswith("  "):
                    skip_preview = False
                    continue
                skip_preview = False
                if row.item == number:
                    updated.append(panel_state.Row(f"#{number} (removed)", row.kind, row.item, row.open))
                    changed = skip_preview = True
                else:
                    updated.append(row)
            if changed:
                panel.rows = updated
                self.sync_panel()
                self.decision_board = self.notes
        elif panel_shown and panel.kind == "task" and getattr(self, "task_detail_id", None) == number:
            if redacted_task is not None:
                detail = self.task_detail(redacted_task, self.chat_width() - 2)
                panel.rows = [panel_state.Row(text, style) for text, style in detail[1:-1]]
                self.sync_panel()
                self.task_detail_notes = self.notes
        elif (redacted_task is not None and getattr(self, "board", None)
              and self.notes == self.board and getattr(self, "board_kind", None) == "tasks"):
            self.show_board("tasks", fresh=False)
        elif self.notes == getattr(self, "catchup_notes", None):
            catchup_rows = getattr(self, "catchup_rows", {})
            self.notes = [(f"  #{number} (removed)", kind, until) if catchup_rows.get(idx) == number
                          else (text, kind, until) for idx, (text, kind, until) in enumerate(self.notes)]
            self.catchup_notes = self.notes
        else:
            was_found_list = self.notes == getattr(self, "found_list_notes", None)
            tag = f"#{number} "                 # a /find list or /reply quote showing its words
            self.notes = [(f"#{number} (removed)", kind, until) if text.startswith(tag) else (text, kind, until)
                          for text, kind, until in self.notes]
            if was_found_list:
                self.found_list_notes = self.notes
        self.history = [text for text in self.history if text not in old_texts]
        if self.history_pos is not None and self.draft in old_texts:   # recalled into the box: it goes too
            self.draft, self.cursor = "", 0
        self.history_pos = None

    def _add(self, message):
        if "removal_of" in message:
            self._forget(message["removal_of"])
        if len(self.messages) >= getattr(self, "kept", HISTORY):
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
            self.posted[message["id"]] = text   # which post each history entry came from (T6551)
        elif self._is_refusal(message):
            self.refused = True
        task = TASK.match(text) if kind in ("claim", "release") else None
        if task and kind == "claim" and message.get("doing_update"):   # what the owner is doing changed, not who owns
            task = None                     # it: the line under the request keeps who first took it (Codex, #5231)
        if task:
            target = int(task.group(1))
            ended = "done" if kind == "release" and message.get("done") is True else kind   # a release can be a
            self.tasks.setdefault(target, []).append((ended, sender, message["ts"]))           # handoff: only "done" is done
            self.cache.pop(target, None)

    @staticmethod
    def _is_refusal(message):
        return message["sender"] == "system" and message["text"].startswith(("Agent loop guard", "Agent rate guard"))

    def why_addressed(self, message):
        """Why a message is for the person, one rule for the sound log and the notification: "mentions you" (an
        @mention), "answers your message" (↪ #N is one of theirs; Routing.reply_target through addressed_to), else None."""
        if self.mentions_me(message):
            return "mentions you"
        return "answers your message" if self.addressed_to_me(message) else None

    def image_support_missing(self, kind):
        """An image paste or drop failed only because GTK for Python isn't here: say so once per run."""
        if kind == "attach":
            self.attaching = max(0, self.attaching - 1)
        else:
            self.notes = [note for note in self.notes if note[0] != "Reading the clipboard…"]
        if kind not in self.image_note_shown:   # each note once per run
            self.image_note_shown = self.image_note_shown | {kind}
            self.note(pixbuf.MISSING_NOTE if kind == "attach" else pixbuf.CLIPBOARD_NOTE, "error")

    def desktop_notify(self, messages):
        """A desktop notification for mentions while the window is unfocused. AGI_NOTIFY=0 turns it off."""
        if not self.notify_on:              # turned off in /settings
            return
        latest = messages[-1]
        verb = "replied to" if self.why_addressed(latest) == "answers your message" else "mentioned"
        title = f"{latest['sender']} {verb} you" + (f" (+{len(messages) - 1} more)" if len(messages) > 1 else "")
        self.desktop.notify(title, fit(" ".join(clean(latest["text"]).split()), 200), latest)

    # -- crash-safe state: read marker and draft ----------------------------

    def open_state(self):
        try:                                # T4270: new in this version, once, until /whatsnew or Esc (T4177's receipt)
            quiet = os.environ.get("AGI_RELEASE_NOTICE") == "0"     # tests: only the tests about it see it
            self.whatsnew = None if quiet else updates.unread_release(store.USER)
        except (ValueError, OSError):       # notes we can't read are no reason to stop the screen
            self.whatsnew = None
        try:
            marker = ui_state.get_read_marker()
            self.marked = self.seen = marker
        except (ValueError, OSError) as error:
            self.note(f"Couldn't find where you stopped reading · {reason(error)}", "error")
        if self.loaded or not self.background_reads:
            self.mark_new()
        else:
            self.after_load.append(self.mark_new)   # the rule needs the messages
        # The draft session may ask the store whether a send it journalled before a quit went through, and that
        # waits behind the store's lock: open it off the input thread, keys typed meanwhile wait in `held`
        # and are handled once it is open, so a restored draft never lands on top of new text.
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
            warnings = list(self.drafts.warnings)
            for warning in warnings:
                self.note(warning, "error", sticky=True)
            restored = self.drafts.restored
            if restored:
                self.draft, self.cursor = restored["draft"], restored["cursor"]
                self.chips, self.chip_count = dict(restored["chips"]), restored["chip_count"]
                self.images = [dict(ref) for ref in restored.get("attachments", [])]
                kept = without_enter(held)  # an Enter pressed before the draft was on screen sends nothing: you
                waited = len(kept) < len(held)    # see the draft with what you typed after it, and press Enter again
                if warnings:                # the warning says the draft may already be in the chat: a plain
                    self.note(" · ".join(warnings) + " · Restored your draft: it may already have been sent, so "
                              "check the chat before pressing Enter", "error", sticky=True)   # "Restored" hid it
                else:                       # and invited a duplicate (#22917, T22907.1)
                    self.note("Restored your unsent draft · your Enter waited: press it again to send" if waited
                              else "Restored your unsent draft")
                held = kept
            self.saved_state = self._draft_state()
            unsent = self.drafts.unsent
            if unsent:                      # a message from before the last quit that did not go, with other text in the box
                payload = unsent["payload"]
                state = (payload["draft"], payload["cursor"], dict(payload["chips"]), payload["chip_count"],
                         [dict(ref) for ref in payload.get("attachments", [])])
                self.show_outgoing({"text": unsent["pending"]["text"], "snap": state, "images": state[4],
                                    "since": time.monotonic(), "after": self.last_id, "id": None, "landed": False,
                                    "failed": "it did not finish saving before you last quit"})
        self.pending = held + self.pending  # typed, pasted and pressed meanwhile, now handled on top of it
        if held and self.background_wake is not None:
            try:
                os.write(self.background_wake, b"k")    # the loop looks at the keys now, not at its next idle second
            except OSError:
                pass

    def open_position(self, anchor):
        """Back where you were reading last time: the message is on screen, or its history is read first."""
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
        """Save the draft about a second after the last edit, or right away with now=True."""
        self.retry_intent()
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
        if self.writer:                     # off the input thread; a failure comes back via apply_writes
            self.writer.submit("save", functools.partial(self.drafts.save, attachments=state[4]), *state[:4])
            self.saved_state, self.edited_at = state, None
            return
        try:
            self.drafts.save(*state[:4], attachments=state[4])
            self.saved_state, self.edited_at = state, None
        except (ValueError, OSError) as error:
            self.note(f"Draft not saved · {reason(error)} · your text is still here", "error")
            self.edited_at = time.monotonic()

    def apply_writes(self):
        """Take finished writes from the writer thread. True if the screen changed."""
        changed = False
        while self.writer and not self.writer.done.empty():
            kind, result, error = self.writer.done.get()
            changed = True
            if kind in ("seen", "position"):   # read marker and reading position are convenience saves
                continue
            if kind == "committed":         # the send is durable; the cleared draft is still being saved
                if self.sending is not None and isinstance(result, dict):
                    self.sending["id"] = result.get("id")
                try:
                    if not self._take_receipt(result):
                        self.refresh_data()
                except (ValueError, OSError) as error:
                    self.note(f"The chat couldn't be read or saved · {reason(error)}", "error")
                continue
            if kind == "intent":            # the failed message's file, written again alone
                out = self.outgoing
                if out is not None and out.get("unsaved"):
                    out["retrying"], out["tried"] = False, time.monotonic()
                    if error is None:
                        out["unsaved"] = False
                        self.notes = [n for n in self.notes if not n[0].startswith("Not saved to disk")]
                        self.note("Saved: the message that was not sent is kept until you bring it back")
                continue
            if kind == "todo-next":
                self.next_todo_result(result, error)
                continue
            if kind == "todo-history":      # an opened to-do's saved history (Codex, #10920; T30081)
                if error is None:
                    token, item_id, records = result
                    self.apply_todo_history(token, item_id, records)
                continue
            if kind == "todo-check":
                self.note(f"Not saved · {reason(error)}" if error else result, "error" if error else "dim")
                continue
            if isinstance(error, pixbuf.ImageSupportMissing) and kind in ("attach", "clipboard"):
                self.image_support_missing(kind)    # one note per run, not the paste's own error
                continue
            if kind == "attach":            # an image stored: it joins the draft (or says why not)
                self.attached(result, error)
                continue
            if kind == "copy":              # the selection is on the clipboard (or why not)
                self.copied(result, error)
                continue
            if kind == "clipboard":         # Ctrl+V: the clipboard's text or image
                self.pasted(result, error)
                continue
            if kind == "save":
                if error:
                    self.saved_state = None     # try again on the next save
                    why = reason(error)
                    if self.closing:            # don't quit with unsaved text: stay open and say why
                        self.closing = False
                        self.note(f"Draft not saved · {why} · your text is still here; Ctrl+C twice to retry",
                                  "error", sticky=True)
                    else:
                        self.note(f"Draft not saved · {why}", "error")
                continue
            out, self.sending = self.sending, None
            if out is None:                 # a send nobody is waiting for (it was dropped): nothing to show
                continue
            if error:
                self.send_queued = None     # a failed send never sends the next one by itself
                self._send_failed(out, error)
                continue
            self.notes = [n for n in self.notes if n[1] != "error"]
            if isinstance(result, dict) and out.get("id") is None:
                out["id"] = result.get("id")
            try:
                if not self._take_receipt(result):
                    self.refresh_data()     # a gap before it, or no usable receipt: the normal read fills it
            except (ValueError, OSError) as error:
                self.note(f"Sent · the screen couldn't refresh yet · {reason(error)}", "error", sticky=True)
            self._settle_outgoing()
            queued, self.send_queued = self.send_queued, None
            if queued is not None:
                self.notes = [n for n in self.notes if n[0] != "sends when the last message has finished saving"]
                if queued == self._draft_state() and (self.draft.strip() or self.images):
                    self.submit(self.draft)     # the Enter pressed while the last send was finishing
                else:                           # edited since: never send what Enter wasn't pressed on
                    self.note("Edited after Enter · press Enter to send")
        return changed

    def _take_receipt(self, receipt):
        """Show your own send the moment it is durable, from the writer's result, without waiting for a store
        read. True when the record is on screen. It is inserted only when it is the very next id: if another
        message landed first the screen has not seen it, so the record is left to the refresh that reads
        everything after `last_id` in order, and `last_id` never jumps past an unseen record. A record the
        watcher already delivered is skipped, so a late delivery shows no second row."""
        number = receipt.get("id") if isinstance(receipt, dict) else None
        if not isinstance(number, int) or not (self.loaded or not self.background_reads):
            return False                    # the first read is still coming and will include it
        if number <= self.last_id:
            self._landed(receipt)           # the watcher had it first: it is the outgoing one, if it is yours
            return True
        if number != self.last_id + 1:
            return False
        self._apply_new([dict(receipt)], False)
        return True

    def show_outgoing(self, out):
        """Put your message at the foot of the chat as it will be (dimmed, saying `sending…`), or as a failed one,
        keeping your place if you are reading further up."""
        anchor = self._view_anchor() if self.scroll and self.view is None else None
        self.outgoing = out
        if anchor is not None:
            self._restore_anchor(anchor)

    def drop_outgoing(self):
        self.show_outgoing(None)

    def _settle_outgoing(self):
        """The outgoing row goes once its record is on screen (the watcher's delivery or the receipt put it there)
        and its send has finished."""
        out = self.outgoing
        if out is None or self.sending is out or out.get("failed"):
            return
        if out.get("landed") or (out.get("id") is not None and out["id"] <= self.last_id):
            self.outgoing = None            # already hidden or about to be replaced by the real row: no layout change

    def _landed(self, message):
        """A record just shown is the outgoing message, wherever it came from: the receipt's id, or (when the
        watcher came first) the same words from you, newer than anything seen when you pressed Enter."""
        out = self.outgoing
        if out is None or out.get("landed") or out.get("failed"):
            return
        if message["id"] == out.get("id") or (
                out.get("id") is None and message["id"] > out["after"] and message["kind"] == "msg"
                and message["sender"] == store.USER and message["text"] == out["text"]
                and message.get("attachments", []) == out["images"]):
            out["landed"] = True

    def _send_failed(self, out, error):
        why = reason(error)
        if isinstance(error, ui_state.IntentNotSaved):
            out["unsaved"], out["tried"] = True, time.monotonic()   # nothing on disk keeps it: written again, alone
        if self.draft or self.images:       # new text in the box: the failed message stays apart, as its own row
            out["failed"] = why
            self.show_outgoing(out)
            self._warn_unsaved(out, why)
            return
        self.drop_outgoing()                # the box is empty: the text goes back in, to retry with Enter
        self._restore(out["snap"])
        self.note(f"Not sent · {why} · your text is still here, press Enter to retry", "error", sticky=True)

    def _warn_unsaved(self, out, why):
        if out.get("unsaved"):
            self.note(f"Not saved to disk · {why} · AGI keeps trying; ↑ in an empty box brings the message back",
                      "error", sticky=True)

    def intent_unsaved(self):
        """The failed message whose file could not be written yet (it exists only in memory)."""
        out = self.outgoing
        return out if out is not None and out.get("failed") and out.get("unsaved") else None

    def retry_intent(self, now=False):
        """Write the failed message's file alone again, every few seconds (or at once on quit) until it lands."""
        out = self.intent_unsaved()
        if out is None or out.get("retrying") or not self.drafts or not self.writer:
            return
        if not now and time.monotonic() - out.get("tried", 0) < 2:
            return
        out["retrying"] = True
        draft, cursor, chips, chip_count, images = out["snap"]
        self.writer.submit("intent", functools.partial(self.drafts.keep_unsent, out["text"], attachments=images),
                           draft, cursor, chips, chip_count)

    def _restore(self, state):
        """The failed message back in the (empty) box, saved as the draft with its request id."""
        draft, cursor, chips, chip_count, images = state
        self.draft, self.cursor, self.history_pos = draft, cursor, None
        self.chips, self.chip_count, self.images = dict(chips), max(self.chip_count, chip_count), [dict(r) for r in images]
        self.saved_state = self._draft_state()
        if self.drafts and self.writer:
            self.writer.submit("save", functools.partial(self.drafts.reclaim, attachments=state[4]), *state[:4])
        elif self.drafts:
            self.saved_state = None

    def bring_back(self):
        """↑ in an empty box: the message that did not go returns to it."""
        out, self.outgoing = self.outgoing, None
        self._restore(out["snap"])
        self.notes = [n for n in self.notes if n[1] != "error"]
        self.note("Back in the box · press Enter to retry")

    def capture_seen(self):
        """After an interaction at the live bottom, everything on screen counts as seen."""
        # typing a /command isn't reading the chat (#6113: /catchup at the bottom marked 38 messages read)
        if (self.interacted and not getattr(self, "report", None) and self.view is None
                and not self.scroll and not self.draft.startswith("/")):
            self.seen = max(self.seen, self.last_id)
        self.interacted = False

    def flush_seen(self, now=False):
        """Write the captured id off the input thread, at most every 2 s; now=True writes it here (exit)."""
        if self.seen <= self.marked or (not now and time.monotonic() - self.seen_written_at < 2):
            return
        self.seen_written_at, target = time.monotonic(), self.seen

        def write():
            try:
                self.marked = max(self.marked, ui_state.mark_read(target))
            except (ValueError, OSError):
                pass                        # the marker is a convenience; never interrupt typing
        if now:
            write()
        else:
            threading.Thread(target=write, daemon=True).start()

    def writes_pending(self):
        return bool(self.writer and (self.sending or self.writer.jobs.unfinished_tasks or self.intent_unsaved()))

    def queue_final_writes(self):
        """On a normal quit: queue the dirty draft and the read marker on the writer, then wait for them."""
        if not self.writer:
            return
        self.retry_intent(now=True)
        self.save_draft(now=True)           # queues; a no-op when the draft is already saved
        if self.seen > self.marked:
            self.writer.submit("seen", ui_state.mark_read, self.seen)
            self.marked = self.seen

    def absorb_unhandled(self):
        """On the way out: the keys and pastes still waiting (`held` while the draft session opened, `pending` while
        a command waited on the store) are applied, in order, to the draft, so what was typed is printed and saved
        with it. An Enter among them sends nothing; Ctrl+C is the quit itself. If the box still held a command left
        waiting and something was typed after it, the typing is the draft: that command was submitted, not typed."""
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
            if self.pasting is not None:    # a paste cut off before its end marker is still what was pasted
                self.paste("".join(self.pasting).replace("\r\n", "\n").replace("\r", "\n"))
                self.pasting = None
        except Exception:                   # leaving must never fail on a key: keep the draft as it was
            self.draft, self.cursor, self.chips, self.images = had[0], had[1], had[2], had[3]
        self.pending = []
        return True

    def close_state(self):
        before_session = self.opening
        if self.opening and not self.force_quit:    # normally open within milliseconds: let it, so the text typed
            end = time.monotonic() + 1.5            # meanwhile is saved with the draft, not only printed
            while self.opening and time.monotonic() < end and self.background_reads:
                self.take_background()
                time.sleep(0.02)
        absorbed = self.absorb_unhandled()
        if before_session or self.abandoned is not None:   # no draft session yet, or leaving mid-command
            if self.draft.strip() or self.images:
                self.unsaved = self.expand(self.draft)
            if self.drafts and not self.opening and not self.force_quit:
                self.unsaved = ""           # the session opened in time: the draft is saved below, nothing to print
        if absorbed and self.writer and not self.force_quit:
            self.save_draft(now=True)
        if self.writer:
            if self.abandoned is not None:
                self.save_draft(now=True)   # the drive may be fine, only the lock held: try, but never wait for long
            finished = self.writer.drain(3 if self.abandoned is not None else 0 if self.force_quit else 15)
            self.apply_writes()
            self.writer = None
            dirty = bool(self.draft or self.images) and self._draft_state() != self.saved_state
            if self.force_quit or not finished or self.intent_unsaved():
                # Forced or signal exit, or a stuck disk: no writes from here (they could block on the same
                # disk) and no assumption that a journal landed. Print anything not known to be saved.
                if self.sending or dirty or not finished or self.abandoned is not None or self.intent_unsaved():
                    # the message being sent (its text is as sent) and the box, behind it in the writer's queue
                    parts = [self.sending["text"]] if self.sending else []
                    if self.intent_unsaved():
                        parts.append(self.outgoing["text"])     # a failed message no file keeps
                    if (self.draft.strip() or self.images) and (self.sending or dirty or not finished
                                                                or self.abandoned is not None or self.intent_unsaved()):
                        parts.append(self.expand(self.draft))   # what the user typed and pasted, not chip labels
                    self.unsaved = "\n\n".join(parts)
                return
            if self.drafts:                 # everything was written by the writer; just release the lock
                self.drafts.close()
            return
        self.save_draft(now=True)
        self.flush_seen(now=True)          # only what an interaction captured, never later arrivals
        if self.drafts:
            self.drafts.close()

    def request_status(self):
        """Ask the status thread for fresh guard/claims/presence; the store reads never block input."""
        self.status_wanted.set()

    def apply_status(self, result):
        """Take (guard, claims, presence, latest id, tasks, to-dos, acks, wakes) or an error from the status thread.
        True if it changed."""
        if isinstance(result, Exception):
            self.note(f"The chat couldn't be read · {reason(result)}", "error")
            return True
        guard, claims, presence, latest, tasks, todos, acks, wakes, questions = result
        removed = getattr(self, "removed_ids", None)
        if tasks is not None and removed:
            tasks = [dict(task, text="(removed)") if task["id"] in removed else task for task in tasks]
        before = (self.guard, self.claims, self.presence, self.task_list, self.todo_all, self.acks, self.wakes,
                  self.questions)
        self.questions = questions
        self.set_guard(guard)
        self.claims, self.presence, self.task_list, self.todo_all = claims, presence, tasks, todos
        self.todo_list = None if todos is None else [todo for todo in todos if todo["result"] is None]
        if self.todo_focus == 0 and self.todo_list and self.todo_filter is None:   # /todo opened before the list
            items = [todo["id"] for _, _, todo in self.todo_entries() if todo]     # came: its first row (#10931)
            self.todo_focus = items[0] if items else 0
        self.acks, self.wakes = acks, wakes
        changed = (guard, claims, presence, tasks, todos, acks, wakes, questions) != before
        if (acks, wakes) != before[5:]:     # read marks move
            self.update_marks()
        if changed and self.board and self.notes == self.board:   # still showing a board (by value: the notes
            self.show_board(self.board_kind, fresh=False)         # list is rebuilt on every draw): keep it current
        self.check_picker()
        if self.refresh_who():
            changed = True
        if latest > self.last_id:           # a wake was missed: catch up now instead of on the next key
            try:
                self.refresh_data()
            except (ValueError, OSError) as error:   # a bad log line: say so, keep the screen and the draft
                self.note(f"The chat couldn't be read or saved · {reason(error)}", "error")
            changed = True
        return changed

    def gates_visible(self):
        return self.notes == getattr(self, "gate_board", None)

    def show_release(self):
        """/whatsnew: the installed version's changelog entry, wrapped to the screen, first lines first; reading it
        is the receipt, as Esc on the notice is."""
        release = updates.current_release()
        if release is None:
            self.note("No release notes for this version.")
            return
        width = max(20, self.win.getmaxyx()[1] - (RAIL_WIDTH + 1 if self.rail_shown else 0) - 4)
        rows = []
        items = []                          # the changelog wraps its own lines: each bullet joined back first
        for line in release["markdown"].splitlines():
            bare = line.strip()
            if items and bare and items[-1] and not bare.startswith(("- ", "* ", "#")):
                items[-1] += " " + bare
            else:
                items.append(bare)
        for item in items:
            if item.startswith("#"):        # a heading ("### Added") as a plain, bold word
                rows.append((item.lstrip("# "), "key"))
                continue
            rows += [(text, "dim") for text in textwrap.wrap(item, width, subsequent_indent="  ")] or [("", "dim")]
        self.show_read("whatsnew", f"AGI {release['version']} · {release['date']}", rows)
        self.release_board = self.notes
        self.acknowledge_release(release["version"])

    def acknowledge_release(self, version=None):
        version = version or (self.whatsnew or {}).get("version")
        if version:
            try:
                self.off_thread(updates.acknowledge_release, store.USER, version)
            except (ValueError, OSError) as error:
                self.note(f"Couldn't record that you've read it · {reason(error)}", "error")
        # hidden once the choice is saved, so a quit right after the line goes can't bring it back next time
        # (the gate's test_esc_hides_the_new_version_line_for_good quit in that gap, 12 Dec)
        self.whatsnew = None

    @staticmethod
    def _decision_plain(text):
        """Readable question text for /decisions: drop leading reply/mention prefixes and raw link targets (T29849, T29887)."""
        stripped = re.sub(r"^(?:\s*(?:↪\s*#\d+|@[A-Za-z0-9_-]+[:,]?))+", "", clean(text))
        stripped = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", stripped)
        return re.sub(r"\*\*|`", "", " ".join(stripped.split()))

    @classmethod
    def _decision_preview(cls, text, terms=()):
        """One 200-char preview line for /decisions, shifting around the first match when it sits past char 200 (T29887)."""
        plain = cls._decision_plain(text)
        if not terms or len(plain) <= 200:
            return plain[:200]
        folded = plain.casefold()
        hits = [(pos, len(term)) for term in terms if (pos := folded.find(term)) >= 0]
        if not hits:
            return plain[:200]
        first, length = min(hits)
        if first + length <= 200:
            return plain[:200]
        start = max(0, first - 40)
        if start > 0:
            space = plain.find(" ", start, first)
            if space != -1:
                start = space + 1
        return "…" + plain[start:start + 199]

    def show_decisions(self, query=""):
        """/decisions [words] (T4178, T29849, T29887): each marked question, newest first, with the picks and where
        they were given, optionally filtered across #id, project and full link-stripped question text."""
        try:
            records = self.off_thread(functools.partial(store.list_decisions, with_questions=True))
        except (OSError, ValueError) as error:
            self.note(f"Couldn't load the questions · {reason(error)}", "error")
            return
        if not records:
            self.note("No marked questions yet")
            return
        clean_query = " ".join((query or "").split())
        terms = clean_query.casefold().split()
        rows, opens, matched = [], {}, 0    # ↑↓ choose a question, Enter goes to it (T6712)
        for record in sorted(records, key=lambda record: -record["question_id"]):
            question_text = record.get("question_text")
            plain = self._decision_plain(question_text) if question_text else ""
            if terms:
                fields = (f"#{record['question_id']}".casefold(),
                          (record.get("project") or "").casefold(),
                          plain.casefold())
                if not all(any(term in field for field in fields) for term in terms):
                    continue
            matched += 1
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
            closure = record.get("closure")
            if closure:                     # closed without a pick: who closed it and why, never shown as an answer
                reference = closure.get("reference_id")
                line += " · closed: " + (f"answered in #{reference}" if closure.get("reason") == "answered_elsewhere"
                                         and reference else "no longer needed")
            elif record.get("tracked") is False:   # asked before this room counted questions (T23638)
                line += " · from before tracking"
            elif open_ and chosen:
                line += " · open: " + " ".join(open_)
            rows.append((line, "dim"))
            if plain:
                rows.append(("  " + self._decision_preview(question_text, terms), "dim"))
        if terms and not matched:
            self.note(f"No decisions mention “{clean_query}” · /decisions shows all")
            return
        title = (f"Decisions with “{clean_query}” · {matched} · newest first" if terms
                 else "Decisions · newest first · ✎ you added words")
        self.show_read("decisions", title, rows, opens)
        self.decision_board = self.notes

    def show_found(self, query, before=None, below=False, paging=False):
        """/find (#6054, T29827): the matches as a list, each a click away (Tab returns to where you were). `below`:
        under the note of the jump /find just made, listing the older ones after it. Looking leaves the read marker
        and the reading position alone (#6079)."""
        from agi import history_view
        try:
            result = self.off_thread(history_view.find, query, before=before, limit=8)
        except (OSError, ValueError) as error:
            if not below:
                if before is None:
                    self.found_list = self.found_list_notes = None
                self.note(f"Search failed · {reason(error)}", "error")      # Codex, #24585: no raw path
            return
        hits = result["messages"]
        if not hits:
            if not below:
                if before is None:
                    self.found_list = self.found_list_notes = None
                    self.note(f"No messages match {query!r}", "error")
                else:
                    self.found_list = {"query": query, "before": before, "exhausted": True, "shown_ids": []}
                    self.found_list_notes = None
                    self.note("No older matches")
            return
        if not below and not paging:
            self.keep_place()               # a from: list: Tab comes back here from its hits too (#6103)
        if below:
            rows = [(f"Older matches{' (more with /find)' if result['more'] else ''} · click a # to jump, Tab "
                     "returns", "key")]
        else:
            rows = [(f"Found {len(hits)}{'+' if result['more'] else ''} for {query!r} · newest first · click a # "
                     "to jump, Tab returns · Esc closes", "key")]
        today = datetime.now().astimezone().date()
        for hit in hits:
            try:
                moment = datetime.fromisoformat(hit["ts"])
                when = moment.strftime("%-d %b %H:%M" if moment.date() != today else "%H:%M")
            except ValueError:
                when = hit["ts"][11:16]
            plain = re.sub(r"\*\*|`", "", " ".join(clean(hit["text"]).split()))
            rows.append((f"#{hit['id']} {hit['sender']} {when} · {plain[:160]}", "dim"))
        above = [(text, kind, composer.UNTIL_KEY) for text, kind, _ in self.notes] if below else []
        self.row_actions = {}
        if not below:
            oldest = hits[-1]["id"]
            self.found_list = {"query": query, "before": oldest, "exhausted": not result["more"],
                               "shown_ids": [hit["id"] for hit in hits]}
            if result["more"]:
                action_index = len(above) + len(rows)
                rows.append(("Older matches", "key"))
                self.row_actions[action_index] = functools.partial(self.show_found, query, before=oldest, paging=True)
        found = [(text, kind, composer.UNTIL_KEY) for text, kind in rows]
        self.notes = above + found
        if not below:
            self.found_list_notes = self.notes
        self.start_pick(len(above))

    def show_catchup(self):
        """/catchup (#6052, #6054): what is provably waiting for you since your read marker, what finished and
        what's in hand, built from records, never a summary; everything else stays unread."""
        from agi import history_view
        after = self.new_after if self.new_after is not None else self.marked
        try:
            view = self.off_thread(history_view.catch_up, after or 0)
        except (OSError, ValueError) as error:
            self.note(f"Couldn't load what you missed · {reason(error)}", "error")
            return
        link = {"decision": "#", "message": "#", "task": "#", "todo": "T"}
        rows, catchup_rows = [("Since you last read · click a # or T to open it · Tab returns · Esc closes", "key")], {}
        for title, key, kind in (("Waiting for you", "waiting", "user"), ("Finished", "finished", "dim"),
                                 ("In hand", "active", "dim")):
            items = view[key]
            if not items:
                continue
            rows.append((f"{title} ({len(items)})", kind))
            for item in items[:8]:
                plain = re.sub(r"\*\*|`", "", " ".join(clean(item["text"]).split()))
                prefix = link.get(item["kind"], "#")
                if prefix == "#":
                    catchup_rows[len(rows)] = item["id"]
                rows.append((f"  {prefix}{item['id']} · {plain[:150]}", "dim"))
            if len(items) > 8:
                rows.append((f"  and {len(items) - 8} more", "dim"))
        if len(rows) == 1:
            rows.append(("Nothing is waiting for you.", "dim"))
        rows.append((f"{view['other_unread']} other unread message{'s' if view['other_unread'] != 1 else ''} stay "
                     "unread below the new line.", "dim"))
        self.notes = [(text, kind, composer.UNTIL_KEY) for text, kind in rows]
        self.catchup_notes, self.catchup_rows = self.notes, catchup_rows
        self.keep_place()
        self.start_pick()

    def show_gates(self):
        self.notes = self.gate_board = [("Reading checks and merges…", "dim", composer.UNTIL_KEY)]
        self.request_status()

    def apply_gates(self, snapshot):
        rail = self.rail_shown and snapshot != self.gate_snapshot
        self.gate_snapshot = snapshot
        if not self.gates_visible():
            return rail
        rows = [("── Checks and merges · ↑↓ choose · Enter opens · Esc closes ", "rule", composer.UNTIL_KEY)]   # title, keys (T6712)
        for row in snapshot or ():
            project, stage, queued = row.label, row.stage, row.queued
            # a word per state; the branch and receipt are in the opened detail (Codex, #10970)
            what = ("– Idle" if stage == "Idle" else "? Unknown" if stage == "Status unavailable"
                    else "● Running" if row.runner else f"● Running · {stage.lower()}")
            line = f"{project}\t{what}"
            rows.append((line, "panel" if stage == "Idle" else "key", composer.UNTIL_KEY))
            if queued:
                rows.append((f"  Queued\t{len(queued)} waiting", "dim", composer.UNTIL_KEY))
        last = {}                           # each project's latest finished run, from its receipt (Codex, ff2b4ae)
        for run in getattr(self, "gate_receipts", None) or ():
            if run["project"] not in last or run["finished_at"] > last[run["project"]]["finished_at"]:
                last[run["project"]] = run
        if last:
            rows.append(("Last runs", "dim", composer.UNTIL_KEY))
            for project, run in sorted(last.items()):
                word, kind = GATE_OUTCOMES.get(run["outcome"], GATE_OUTCOMES["failed"])
                when = panel_style.friendly(run["finished_at"])
                rows.append((f"{project}\t{word} · {when}", kind, composer.UNTIL_KEY))
        if len(rows) == 1:                  # none set up (AGI_PROJECTS unset) is not the same as unreadable
            rows.append(("No projects are set up on this computer" if snapshot == () else
                         "Checks and merges can't be read right now", "dim", composer.UNTIL_KEY))
        changed = rows != self.gate_board
        self.notes = self.gate_board = rows
        projects = {row.label: row for row in snapshot or ()}
        live_end = next((at for at, row in enumerate(rows) if row[0] == "Last runs"), len(rows))   # live rows only
        self.row_actions = {index: functools.partial(self.open_gate, text.split("\t", 1)[0], projects[text.split("\t", 1)[0]], last.get(text.split("\t", 1)[0]))
                            for index, (text, kind, _) in enumerate(rows[:live_end])
                            if "\t" in text and text.split("\t", 1)[0] in projects}
        if self.pick not in self.row_actions:   # ↑↓ choose a project, Enter opens its gate (Codex, #10922)
            self.start_pick(1)
        return changed

    def open_gate(self, project, live, run):
        """One project's gate, or a runner, in a box: now, the branch in it, who's next, and its last run (T6712,
        Codex #10922)."""
        stage, owner, queued = live.stage, live.detail, live.queued
        laptop = live.runner                    # a runner's detail is (branch, filter, agent, since), not (branch, revision)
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
        self.pick, self.row_actions = None, {}   # a board to read: PgDn scrolls the receipt, Esc closes (#11008)
        self.show_read("gate", f"{project} checks" if laptop else f"{project} checks and merges", lines)

    def set_guard(self, guard):
        """Store a guard status. A blocked rate mode with a positive retry gets a deadline to count down to;
        paused and wait have no retry time, so they never get one (that would refresh in a loop)."""
        self.guard = guard
        retry = guard.get("retry_after")
        rate = guard.get("mode") in ("normal", "custom")
        timed = guard.get("blocked") and rate and isinstance(retry, (int, float)) and retry > 0
        self.retry_deadline = time.monotonic() + retry if timed else None

    def retry_left(self):
        deadline = getattr(self, "retry_deadline", None)
        return max(0, deadline - time.monotonic()) if deadline else 0

    def ticking(self):
        """True while something on screen changes by the second: a working agent's elapsed time, a rate
        countdown, or a two-press hint ('ctrl+c again to quit', 'esc again to clear') about to expire."""
        working = any(info.get("state") == "working" and info.get("since")
                      and time.time() - info["since"] < 3600 for info in self.presence.values())
        hint = time.time() - max(self.ctrl_c_at, self.esc_at) < QUIT_WINDOW + 1
        return working or self.retry_left() > 0 or hint

    def note(self, text, kind="dim", sticky=False, until_key=False):
        """One note: it clears after NOTE_SECONDS or on the next key; `until_key` keeps it until that key however
        long it takes; `sticky` keeps it until another note replaces it (a failed send, an export's name)."""
        expires = None if sticky else composer.UNTIL_KEY if until_key else time.monotonic() + NOTE_SECONDS
        self.notes = [(text, kind, expires)]
        self.pick, self.row_actions = None, {}

    def overlay_note(self, text, kind="dim"):
        """Show a status or error note beside an open panel or pick list without closing it (T30020)."""
        panel = getattr(self, "panel_state", None)
        if panel is not None and self.notes == getattr(self, "panel_notes", None):
            panel.note = text
            self.sync_panel()
            return
        if getattr(self, "pick", None) is not None and self.notes:
            was_found = self.notes == getattr(self, "found_list_notes", None)
            was_catchup = self.notes == getattr(self, "catchup_notes", None)
            kept = list(self.notes[:-1]) if getattr(self, "_list_note", None) == self.notes[-1] else list(self.notes)
            row = (text, kind, composer.UNTIL_KEY)
            kept.append(row)
            self.notes, self._list_note = kept, row
            if was_found:
                self.found_list_notes = self.notes
            if was_catchup:
                self.catchup_notes = self.notes
            return
        self.note(text, kind)
