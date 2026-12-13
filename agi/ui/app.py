"""The main loop: watcher thread, poll loop, resize, hangup and clean exit. Owner: Claude."""

import curses
import functools
import os
import re
import select
import signal
import sys
import termios
import threading
import time
import tty
from pathlib import Path

from agi import admin_view, gates, membership, on_demand, reminders, store, ui_state
from agi.ui import keys as modified, agents
from agi.ui.text import reason
from agi.ui.composer import DRAG_OFF, SLOW_SEND, QuitWhileWaiting
from agi.ui.screen import STATUS_EVERY, Screen, Writer


WATCH_TIMEOUT = 300         # seconds per wait_for_change call; only bounds thread wakeups
MODIFIED_KEYS = os.environ.get("AGI_KEYS") != "legacy"   # ask terminals to report Shift+Enter and friends


def open_questions(records):
    """Marked questions that still wait on the user (T23638): asked since this room began tracking them, not closed,
    with a number not yet answered; oldest first. Once the user has replied in words the asker must read (a reply that
    needs a look), it waits on the asker, not on them: an answered question stayed on the user's list (#25206)."""
    waiting = []
    for record in records:
        if not record.get("tracked") or record.get("closure") is not None:
            continue
        asked = sorted({code[:-1] for code in record["choices"]}, key=int)
        missing = [number for number in asked if number not in record["selections"]]
        if missing and not record["review_answer_id"]:
            waiting.append(dict(record, missing=missing))
    return sorted(waiting, key=lambda record: record["question_id"])


# -- background watcher -----------------------------------------------------

def with_membership(presence):
    """Presence with each agent's chat membership beside it (#6005): joined, left by choice, or another session
    asking to join. A membership file that can't be read shows as nothing extra, never as a crash."""
    try:
        profiles = store.agent_profiles()
    except Exception:
        profiles = {}
    for agent in agents.ids():
        try:
            presence.setdefault(agent, {})["member"] = membership.status(agent)
        except Exception:
            pass
        if profiles.get(agent, {}).get("provider") == "on-demand":
            try:                            # an agent that answers through a runner, not a live session
                presence[agent]["runner"] = on_demand.Agent(agent).view()
            except Exception:
                pass
    return presence


class Watcher(threading.Thread):
    """Waits for messages newer than `seen` and writes a byte to `wake_fd`."""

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
            except Exception as error:      # surfaced on screen, then retried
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



def read_acks():
    """Each agent's ack cursor, for the read marks. One that can't be read is left out, never an error."""
    acks = {}
    for name, read in (*((agent, functools.partial(store.get_ack, agent)) for agent in store.AGENTS),
                       ("admin", admin_view.get_ack)):
        try:
            value = read()
        except (OSError, ValueError, RecursionError):
            continue
        if value is not None:
            acks[name] = value
    return acks


def read_wakes():
    """Each agent's delivery receipts as (first id, last id) ranges, for the read marks' hollow dots. The store keeps
    the 20 most recent per agent in its cursor file; one that can't be read is left out, never an error."""
    wakes = {}
    for agent in store.AGENTS:
        try:
            wakes[agent] = store.wake_ranges(agent)
        except (OSError, ValueError, RecursionError):
            continue
    return wakes


class StatusThread(threading.Thread):
    """Loads guard, claims, presence and the task board off the input thread, every few seconds or when asked."""

    QUIET = 1.5                             # seconds without a key before the cold first scan
    QUIET_AT_MOST = 4.0                     # how long the first scan waits for that, at most

    def __init__(self, wanted, wake_fd, last_key_at, gates_visible, todo_visible=lambda: False):
        super().__init__(daemon=True)
        self.wanted = wanted
        self.wake_fd = wake_fd
        self.last_key_at = last_key_at      # callable: monotonic time of the latest keypress
        self.result = None
        self.gates_visible = gates_visible
        self.gate_result = None
        self.todo_visible = todo_visible
        self.todo_lines = {}                # /todo's status line per open to-do (T9729), while /todo is shown
        self.todo_collector = None
        self.board = None                   # store.window_status's board, handed back so an unchanged log is reused
        self.look = None                    # the colours the screen is drawn in as saved now (agents.current_look)
        self.questions = None               # marked questions still waiting on the user (T23638)

    def read_status(self):
        """One pass: (guard, claims, presence, latest id, tasks, to-dos, acks, wakes)."""
        # The whole log's requests and to-dos (the rail's count, /todo, a clicked T# that's done, #4092, #4257) come
        # from the store's board, rebuilt only when its record snapshot changes, removals under the same id included
        # (Codex, #22264, #22268). Reading them on every pass was most of an idle window's CPU at 22k messages
        # (the user, #22255); the same objects come back, so the screen compares them by identity.
        board = self.board
        guard, claims, latest, self.board = store.window_status(self.board)
        if self.board is not board or self.questions is None:     # only when the log moved, as the board
            self.questions = open_questions(store.list_decisions())
        return (guard, claims, with_membership(store.get_presence()), latest, self.board.tasks, self.board.todos,
                read_acks(), read_wakes(), self.questions)

    def run(self):
        # Who's here and the posting mode come first, at once: on a 13,000-message chat this pass takes ~40 ms
        # with the journal index, while the side panel said "checking who's here…" for 3.2 s behind a fixed
        # 1.5 s quiet wait and the reminder checks' cold first run (0.85 s). Those cold checks parse the log in pure
        # Python and compete with typing for the GIL, so they still wait for a quiet moment, but after the
        # screen has its status.
        first = True
        while True:
            try:
                if not first:
                    reminders.wait_limit(STATUS_EVERY)
                self.result = self.read_status()
            except Exception as error:      # shown on screen by apply_status
                self.result = error
            if self.gates_visible():
                try:
                    # tests: never the live gates of the repository they run beside, which changed under them
                    # whenever one of our merges ran (a rail that "moved" in a flicker test, #5537)
                    live = os.environ.get("AGI_GATES") != "0"
                    self.gate_result = gates.snapshot() if live else []
                    self.gate_receipts = gates.receipts() if live else []   # /gates' last runs
                except (OSError, ValueError):
                    self.gate_result = self.gate_receipts = None
            if self.todo_visible() and not isinstance(self.result, Exception) and os.environ.get("AGI_GATES") != "0":
                try:
                    from agi.ui import todo_status
                    self.todo_collector = self.todo_collector or todo_status.Collector()
                    self.todo_lines = self.todo_collector.lines(self.result[5])
                except Exception:           # noqa: BLE001 - a status line must never stop the status thread (Opus F1)
                    self.todo_lines = {}
            elif self.todo_lines:
                self.todo_lines = {}        # closed: no stale "gate running" when /todo opens again (Opus F4)
            try:                            # a colour saved in another window, or an agent joining: redrawn in it
                self.look = agents.current_look()
            except Exception:               # noqa: BLE001 - the colours stay as they are
                pass
            os.write(self.wake_fd, b"s")
            if first:
                first = False
                started = time.monotonic()  # not for ever: scrolling or typing on would hold off reminders (sweep)
                while (time.monotonic() - self.last_key_at() < self.QUIET
                       and time.monotonic() - started < self.QUIET_AT_MOST):
                    time.sleep(0.25)
                continue
            self.wanted.wait(STATUS_EVERY)
            self.wanted.clear()


def _run(win, screen_box):
    curses.raw()
    curses.nonl()
    curses.curs_set(1)
    curses.set_escdelay(25)
    win.nodelay(True)
    win.keypad(True)
    curses.mouseinterval(0)                 # wheel steps arrive at once, no click-detection delay
    # paste mode, focus reports, title; and modified-key reports, so Shift+Enter can be told from Enter
    # ?1007: save, then turn off the terminal's "wheel sends arrows" while AGI runs; with mouse scrolling off the
    # wheel walked the sent history (the user, #11032; Codex's probe, #11043). Restored on the way out.
    sys.stdout.write("\x1b[?1007s\x1b[?1007l\x1b[?2004h\x1b[?1004h\x1b]0;AGI\x07"
                     + (modified.ENABLE if MODIFIED_KEYS else ""))
    sys.stdout.flush()
    screen = Screen(win)
    # typed or pasted during the colour probe: first in the screen's own key list, which takes any length (curses'
    # pushback overflowed on a 512-character paste, Codex #23960) and parses escape sequences and paste markers
    screen.pending = list(_typed_early) + screen.pending
    agents.follow()                   # from here the input and draw thread read no agent from the disk
    screen_box.append(screen)
    screen.background_reads = True          # the chat is read off this thread: the first frame never waits for the drive
    background_read, background_write = _pipe()
    screen.background_wake = background_write
    screen.refresh_data(initial=True, first=_recover_removal)
    try:                                    # the saved /settings; AGI_MOUSE and AGI_NOTIFY still override them
        settings = ui_state.user_settings()
    except (OSError, ValueError):
        settings = {"mouse": os.environ.get("AGI_MOUSE") != "0", "notifications": True}
    screen.set_mouse(settings["mouse"])
    screen.notify_on = settings["notifications"]
    screen.side_panel = settings.get("side_panel", "auto")
    screen.open_state()
    if os.environ.get("AGI_SETUP_NOTICE") != "0":   # tests: only the tests about it see it
        from agi.ui.add import open_add
        open_add(screen, quiet=True)
    try:
        position = _open_reading_position(screen)
        try:
            _loop(win, screen, background_read)
        except QuitWhileWaiting:            # Ctrl+C twice while a store call waited on the drive: leave, text printed
            screen.force_quit = True
        if position is not None and not screen.force_quit and screen.row_owners:
            historical = screen.view is not None or screen.scroll
            anchor = screen.row_owners[0] if historical else None
            if anchor != position.anchor:
                screen.writer.submit("position", position.save, anchor)
    finally:
        screen.close_state()


def _recover_removal():
    """A removal cut off last time finishes before anything is read (T6551). It takes the store's lock, so it runs
    with the first read, off the input thread; the note comes back with it. Only when one was cut off."""
    if not (store.CHAT_DIR / store._REMOVAL_INTENT).exists():
        return None
    try:
        store.recover_message_removal()
    except (OSError, ValueError) as error:
        return f"An interrupted message removal didn't finish · {reason(error)}"
    return None


def _open_reading_position(screen):
    try:
        position = ui_state.ReadingPosition()
    except OSError:
        return None                    # a temporary UI preference never prevents opening the chat
    anchor = position.anchor
    if anchor is not None:             # once the chat is loaded: its history may have to be read
        if screen.loaded:
            screen.open_position(anchor)
        else:
            screen.after_load.append(lambda: screen.open_position(anchor))
    return position


def _poke(fd):
    """Wake the main loop from another thread. A full pipe already holds a wake-up, so that's not an error."""
    try:
        os.write(fd, b".")
    except BlockingIOError:
        pass


def _pipe():
    """A non-blocking pipe that background threads and signal handlers use to wake the main loop."""
    read, write = os.pipe()
    os.set_blocking(read, False)
    os.set_blocking(write, False)
    return read, write


def _drain(fd):
    try:
        os.read(fd, 4096)
    except BlockingIOError:
        pass


def _loop(win, screen, background_read):
    wake_read, wake_write = _pipe()
    resize_read, resize_write = _pipe()
    signal.signal(signal.SIGWINCH, lambda signum, frame: os.write(resize_write, b"r"))
    watcher = Watcher(screen.last_id, wake_write)
    watcher.start()
    status_read, status_write = _pipe()
    writes_read, writes_write = _pipe()
    screen.writer = Writer(writes_write)
    screen.writer.start()
    status = StatusThread(screen.status_wanted, status_write, lambda: screen.last_key_at,
                          lambda: screen.gates_visible() or screen.rail_shown,
                          lambda: screen.todo_focus is not None)
    status.start()
    screen.draw()                           # first paint: messages only; status arrives from its thread
    stdin = sys.stdin.fileno()
    poller = select.poll()
    for fd in (stdin, wake_read, resize_read, status_read, writes_read, background_read):
        poller.register(fd, select.POLLIN)
    hangup = select.POLLHUP | select.POLLERR | select.POLLNVAL
    slow_shown = (False, False)             # what the last frame said about a slow drive
    from agi.ui import reload as reloading
    code_read, code_write = _pipe()         # the code watcher's confirmation wakes the loop at once (T26151)
    poller.register(code_read, select.POLLIN)
    code = reloading.Watcher(wake=lambda: _poke(code_write))   # new code, settled and importing, reloads an idle
                                                               # window (T25188)
    seen_by_watcher = False                 # the watcher woke us and waits until the screen has read what it saw
    while True:
        edited = screen.edited_at           # a draft waiting to be saved wakes the loop when it's due, not up to a
        due = 1000 if edited is None else int((edited + 1 - time.monotonic()) * 1000) + 5   # second late: a
        if screen.reads or screen.sending:  # a read or send is waiting on the drive: look again soon, so its
            due = min(due, 250)             # "Waiting for the drive…" appears by itself once it has waited a while
        try:                                # power cut then loses about a second of typing at most (playtest, #1941)
            events = poller.poll(max(10, min(1000, due)))
        except InterruptedError:
            events = []
        if any(fd == stdin and flags & hangup for fd, flags in events):
            return                          # the terminal is gone: exit instead of spinning
        ready = [fd for fd, flags in events if flags & select.POLLIN]
        dirty = False
        if resize_read in ready:
            _drain(resize_read)
            try:
                size = os.get_terminal_size(sys.stdout.fileno())
                curses.resizeterm(size.lines, size.columns)
            except (OSError, curses.error):  # a terminal can briefly report 0x0 mid-resize: draw at the old size
                pass
            win.clearok(True)               # a full repaint, inside one frame: clearing now flashed a blank screen
            screen.draw()                   # before the next key read, whose implicit refresh would repaint first
        if code_read in ready:
            _drain(code_read)               # nothing to read: waking is the message; due() below looks
        if wake_read in ready:
            _drain(wake_read)
            if watcher.error:
                screen.note(f"The chat couldn't be read · {reason(watcher.error)}", "error")
                watcher.error = None
            try:
                screen.refresh_data()       # read off this thread; the watcher is released when the read lands
            except (ValueError, OSError) as error:
                screen.note(f"The chat couldn't be read or saved · {reason(error)}", "error")
            seen_by_watcher = True
            dirty = True
        screen.read_keys()
        if screen.pending:
            screen.last_key_at = time.monotonic()
            dirty = True
            if not screen.handle_pending():
                screen.capture_seen()       # the quit key itself is an interaction
                if not screen.force_quit:
                    screen.queue_final_writes()
                if screen.force_quit or not screen.writes_pending():
                    return
                screen.closing = True       # a send or save is still on the disk: wait for it, visibly
                screen.notes = [("still saving your message… · Ctrl+C again to quit anyway", "error", None)]
                dirty = True
        if not screen.closing and code.due(screen) and _still_at_rest(screen, reloading):
            screen.capture_seen()
            screen.restart_with = reloading.RELOAD     # closes as /quit does, then main starts it again here
            screen.queue_final_writes()
            if not screen.writes_pending():
                return
            screen.closing = True
        if screen.closing:
            dirty |= screen.apply_writes()  # see a failed save first: it cancels closing
            if screen.closing and not screen.writes_pending():
                return                      # the writer finished cleanly: now it's safe to quit
        screen.capture_seen()
        screen.flush_seen()
        screen.save_draft()
        if writes_read in ready:
            _drain(writes_read)
            if screen.apply_writes():
                dirty = True
        if background_read in ready:
            _drain(background_read)
        dirty |= screen.take_background()    # a finished /update or /backup step, or a store read
        if seen_by_watcher and not screen.refreshing:
            watcher.advance(screen.last_id)
            seen_by_watcher = False
        slow = (screen.waiting_for_drive(), screen.sending_since is not None and bool(screen.sending) and time.monotonic() - screen.sending_since > SLOW_SEND)
        if slow != slow_shown:
            slow_shown, dirty = slow, True  # "Waiting for the drive…" / "sending… slow drive" on time
        if status_read in ready:
            _drain(status_read)
            dirty |= screen.apply_status(status.result)
            dirty |= screen.apply_look(status.look)
            screen.gate_receipts = getattr(status, "gate_receipts", None)
            dirty |= screen.apply_gates(status.gate_result)
            if status.todo_lines != screen.todo_lines:
                screen.todo_lines, dirty = status.todo_lines, True
        if screen.notes and any(expiry and expiry <= time.monotonic() for _, _, expiry in screen.notes):
            dirty = True
        title = f"AGI ({screen.away})" if screen.away else "AGI"
        if title != screen.title:           # the window title counts messages that arrived while away
            screen.title = title
            sys.stdout.write(f"\x1b]0;{title}\x07")
            sys.stdout.flush()
        if screen.retry_deadline and screen.retry_left() == 0:
            screen.retry_deadline = None    # the countdown ran out: ask for the fresh status once
            screen.request_status()
        # Redraw on change, every second while a seconds-level clock shows, else once a minute.
        tick = int(time.time()) if screen.ticking() else int(time.time()) // 60
        if dirty or tick != screen.drawn_minute:
            screen.drawn_minute = tick
            screen.draw()


def _still_at_rest(screen, reloading):
    """The import check can take seconds: a key typed meanwhile stays in the live editor and the reload waits for
    the next quiet spell (Codex, #25517)."""
    screen.read_keys()
    return not screen.pending and reloading.at_rest(screen, time.monotonic())


LOGO = ((163, 240, 184), (238, 105, 44), (106, 134, 242))   # the lockup's three discs: green, orange, blue
LOGO_256 = (157, 202, 69)                                     # their nearest in 256 colours


def goodbye_line(screen, colour=None):
    """The one line AGI leaves when you quit (the user's pick 1c, #23631): the logo's three dots, then what
    waits on you and where you were, plain when the terminal shows no colour."""
    if colour is None:
        colour = sys.stdout.isatty() and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"
    needs = screen.needs_you()
    waiting = f"{needs} {'needs' if needs == 1 else 'need'} you"
    last = next((m["id"] for m in reversed(list(screen.messages)) if m["kind"] == "msg"), None)
    if not colour:
        return " · ".join(["●●● AGI closed"] + [waiting] * bool(needs)
                          + [f"last #{last}"] * (last is not None) + ["agi to reopen"])
    truecolor = os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit")
    dots = "".join((f"\x1b[38;2;{r};{g};{b}m" if truecolor else f"\x1b[38;5;{index}m") + "●"
                   for (r, g, b), index in zip(LOGO, LOGO_256))
    dim, plain, bold = "\x1b[2m", "\x1b[22m", "\x1b[1m"
    parts = [f"{dim}AGI closed"] + [waiting] * bool(needs)
    if last is not None:
        parts.append(f"last {plain}#{last}{dim}")
    parts.append(f"{plain}{bold}agi{plain}{dim} to reopen")
    return f"{dots}\x1b[39m {f' · '.join(parts)}\x1b[0m"


def _goodbye(screen):
    """Any text that wasn't saved, in full, then one line: the logo, what waits on you, where you were."""
    if screen.unsaved:
        print("AGI · NOT sent or saved (the disk was still busy when you quit). Your text:")
        print(screen.unsaved)
        print()
    print(goodbye_line(screen))


_typed_early = ""                           # keys typed while the colour probe listened, given to the screen (T22907)


def _without_reply(reply):
    """What was typed during the probe: the bytes around the terminal's OSC 11 answer, if any."""
    start = reply.find(b"\x1b]11;")
    if start < 0:
        return reply
    ends = [at + len(mark) for mark in (b"\x07", b"\x1b\\") if (at := reply.find(mark, start)) >= 0]
    return reply[:start] + (reply[min(ends):] if ends else b"")


def restart_environment(environ, old):
    """The new version's environment: without this version's folder on the path, and without the palette AGI worked
    out itself, which would otherwise arrive as if AGI_THEME had been set at launch (Codex, #23990)."""
    path = [entry for entry in environ.get("PYTHONPATH", "").split(os.pathsep)
            if entry and os.path.realpath(entry) != old]
    environment = dict(environ, PYTHONPATH=os.pathsep.join(path))
    if not path:
        environment.pop("PYTHONPATH")
    if not environment.pop("AGI_THEME_FROM_LAUNCH", None):
        environment.pop("AGI_THEME", None)
    environment.pop("AGI_DETECTED_THEME", None)
    return environment


def detect_theme(timeout=0.25):
    """Ask the terminal for its background colour (OSC 11). 'light', 'dark', or None when it doesn't answer.
    Keys typed meanwhile used to be read as part of the answer and lost, a first draft on a terminal that never
    answers (#22905): they are kept in _typed_early for the screen."""
    global _typed_early
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        tty.setraw(fd, termios.TCSANOW)     # not the default TCSAFLUSH: that threw away what was already typed
        sys.stdout.write("\x1b]11;?\x07")
        sys.stdout.flush()
        reply, deadline = b"", time.monotonic() + timeout
        while time.monotonic() < deadline and not reply.endswith((b"\x07", b"\x1b\\")):
            if select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
                reply += os.read(fd, 64)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
    _typed_early = _without_reply(reply).decode("utf-8", "replace")
    match = re.search(rb"rgb:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)", reply)
    if not match:
        return None
    red, green, blue = (int(part, 16) / (16 ** len(part) - 1) for part in match.groups())
    return "light" if 0.2126 * red + 0.7152 * green + 0.0722 * blue > 0.5 else "dark"


def main():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("agi: the chat screen needs a terminal", file=sys.stderr)
        return 1
    from agi import runtime, store
    from agi.ui import reload as reloading
    room = os.environ.pop(reloading.ROOM, None)
    if room is not None and os.path.realpath(store.DATA_DIR) != room:
        # an idle reload starts again on the chat it had open, or not at all: a launch path that now resolves to
        # another folder (a trial room, a moved chat) must never switch this window's chat (Codex, #25181)
        print(f"agi: this window had {room} open, but this start would open {os.path.realpath(store.DATA_DIR)}; "
              "not opening. Start agi again yourself.", file=sys.stderr)
        return 1
    if os.environ.pop("AGI_ONLY_WINDOW", None) == "1":
        # a launch an agent makes (a restart onto new code) never adds a second window to a chat that has one; a
        # person can still open as many as they like (#25168; Codex, #25184). The check and this window's record
        # happen under one lock, so two such launches at once can't both pass (Codex, #25190)
        with ui_state.launch_lock():
            running = [row["pid"] for row in runtime.processes()
                       if row["role"] == "screen" and row["pid"] != os.getpid()]
            if running:
                print(f"agi: this chat is already open in a window (process {running[0]}); not opening another.",
                      file=sys.stderr)
                return 1
            runtime.record("screen", None)
            if not any(row["pid"] == os.getpid() for row in runtime.processes()):
                # recording is best effort; unrecorded, this window would be invisible to the next launch
                print("agi: this window couldn't register itself, so another could open beside it; not opening.",
                      file=sys.stderr)
                return 1
    else:
        runtime.record("screen", None)
    if "AGI_THEME" in os.environ:          # set before AGI started: it controls the palette, not /settings (#23990)
        os.environ["AGI_THEME_FROM_LAUNCH"] = "1"
    elif "NO_COLOR" not in os.environ:
        detected = detect_theme() or "dark"
        os.environ["AGI_DETECTED_THEME"] = detected     # what "auto" means in /settings
        try:
            chosen = ui_state.user_settings()["theme"]  # /settings' Theme (T22721); AGI_THEME still wins over it
        except (OSError, ValueError):
            chosen = "auto"
        os.environ["AGI_THEME"] = detected if chosen == "auto" else chosen

    def stop(signum, frame):
        if screen_box:                      # a signal means "go now": don't wait on a stuck disk
            screen_box[0].force_quit = True
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    screen_box = []
    try:
        curses.wrapper(_run, screen_box)
    except KeyboardInterrupt:
        pass
    finally:
        sys.stdout.write("\x1b[?2004l\x1b[?1004l\x1b[?1007r" + DRAG_OFF + (modified.DISABLE if MODIFIED_KEYS else ""))
        sys.stdout.flush()
        if screen_box:                      # also on SIGTERM/SIGHUP, whose SystemExit skips code after this block
            _goodbye(screen_box[0])
    launcher = screen_box[0].restart_with if screen_box else None
    if launcher == reloading.RELOAD and not screen_box[0].unsaved:   # idle reload: this command again, same chat
        os.execve(sys.executable, sys.orig_argv, reloading.environment(os.environ, os.path.realpath(store.DATA_DIR)))
    if launcher and not screen_box[0].unsaved:   # /update: the new version, in this terminal, on the same chat
        # without this version's folder on the path: the new launcher puts its own first, and a module the new
        # version dropped mustn't quietly load from the old one (the /update rehearsal, T6168)
        os.execve(launcher, [launcher], restart_environment(os.environ, str(Path(__file__).resolve().parents[2])))
    return 0
