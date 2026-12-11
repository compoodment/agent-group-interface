""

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

from agi import admin_view, gates, membership, reminders, store, ui_state
from agi.ui import keys as modified
from agi.ui.composer import DRAG_OFF, SLOW_SEND, QuitWhileWaiting
from agi.ui.screen import STATUS_EVERY, Screen, Writer
from agi.ui.text import clean, fit


WATCH_TIMEOUT = 300
MODIFIED_KEYS = os.environ.get("AGI_KEYS") != "legacy"




def with_membership(presence):
    ""
    for agent in store.AGENTS:
        try:
            presence.setdefault(agent, {})["member"] = membership.status(agent)
        except Exception:
            pass
    return presence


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



def read_acks():
    ""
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
    ""
    wakes = {}
    for agent in store.AGENTS:
        try:
            wakes[agent] = store.wake_ranges(agent)
        except (OSError, ValueError, RecursionError):
            continue
    return wakes


class StatusThread(threading.Thread):
    ""

    QUIET = 1.5
    QUIET_AT_MOST = 4.0

    def __init__(self, wanted, wake_fd, last_key_at, gates_visible, todo_visible=lambda: False):
        super().__init__(daemon=True)
        self.wanted = wanted
        self.wake_fd = wake_fd
        self.last_key_at = last_key_at
        self.result = None
        self.gates_visible = gates_visible
        self.gate_result = None
        self.todo_visible = todo_visible
        self.todo_lines = {}
        self.todo_collector = None
        self.board = None

    def read_status(self):
        ""




        guard, claims, latest, self.board = store.window_status(self.board)
        return (guard, claims, with_membership(store.get_presence()), latest, self.board.tasks, self.board.todos,
                read_acks(), read_wakes())

    def run(self):


        started = time.monotonic()
        while time.monotonic() - self.last_key_at() < self.QUIET and time.monotonic() - started < self.QUIET_AT_MOST:
            time.sleep(0.25)
        while True:
            try:
                reminders.wait_limit(STATUS_EVERY)
                self.result = self.read_status()
            except Exception as error:
                self.result = error
            if self.gates_visible():
                try:


                    live = os.environ.get("AGI_GATES") != "0"
                    self.gate_result = gates.snapshot(store._main_root()) if live else []
                    self.gate_receipts = gates.receipts(store._main_root()) if live else []
                except (OSError, ValueError):
                    self.gate_result = self.gate_receipts = None
            if self.todo_visible() and not isinstance(self.result, Exception) and os.environ.get("AGI_GATES") != "0":
                try:
                    from agi.ui import todo_status
                    self.todo_collector = self.todo_collector or todo_status.Collector(store._main_root())
                    self.todo_lines = self.todo_collector.lines(self.result[5])
                except Exception:
                    self.todo_lines = {}
            elif self.todo_lines:
                self.todo_lines = {}
            os.write(self.wake_fd, b"s")
            self.wanted.wait(STATUS_EVERY)
            self.wanted.clear()


def _run(win, screen_box):
    curses.raw()
    curses.nonl()
    curses.curs_set(1)
    curses.set_escdelay(25)
    win.nodelay(True)
    win.keypad(True)
    curses.mouseinterval(0)



    sys.stdout.write("\x1b[?1007s\x1b[?1007l\x1b[?2004h\x1b[?1004h\x1b]0;AGI\x07"
                     + (modified.ENABLE if MODIFIED_KEYS else ""))
    sys.stdout.flush()
    screen = Screen(win)
    screen_box.append(screen)
    screen.background_reads = True
    background_read, background_write = _pipe()
    screen.background_wake = background_write
    screen.refresh_data(initial=True, first=_recover_removal)
    try:
        settings = ui_state.user_settings()
    except (OSError, ValueError):
        settings = {"mouse": os.environ.get("AGI_MOUSE") != "0", "notifications": True}
    screen.set_mouse(settings["mouse"])
    screen.notify_on = settings["notifications"]
    screen.open_state()
    if os.environ.get("AGI_SETUP_NOTICE") != "0":
        screen.show_setup(quiet=True)
    try:
        position = _open_reading_position(screen)
        try:
            _loop(win, screen, background_read)
        except QuitWhileWaiting:
            screen.force_quit = True
        if position is not None and not screen.force_quit and screen.row_owners:
            historical = screen.view is not None or screen.scroll
            anchor = screen.row_owners[0] if historical else None
            if anchor != position.anchor:
                screen.writer.submit("position", position.save, anchor)
    finally:
        screen.close_state()


def _recover_removal():
    ""
    if not (store.CHAT_DIR / store._REMOVAL_INTENT).exists():
        return None
    try:
        store.recover_message_removal()
    except (OSError, ValueError) as error:
        return f"An interrupted message removal didn't finish: {error}"
    return None


def _open_reading_position(screen):
    try:
        position = ui_state.ReadingPosition()
    except OSError:
        return None
    anchor = position.anchor
    if anchor is not None:
        if screen.loaded:
            screen.open_position(anchor)
        else:
            screen.after_load.append(lambda: screen.open_position(anchor))
    return position


def _pipe():
    ""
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
    screen.draw()
    stdin = sys.stdin.fileno()
    poller = select.poll()
    for fd in (stdin, wake_read, resize_read, status_read, writes_read, background_read):
        poller.register(fd, select.POLLIN)
    hangup = select.POLLHUP | select.POLLERR | select.POLLNVAL
    slow_shown = (False, False)
    seen_by_watcher = False
    while True:
        edited = screen.edited_at
        due = 1000 if edited is None else int((edited + 1 - time.monotonic()) * 1000) + 5
        if screen.reads or screen.sending:
            due = min(due, 250)
        try:
            events = poller.poll(max(10, min(1000, due)))
        except InterruptedError:
            events = []
        if any(fd == stdin and flags & hangup for fd, flags in events):
            return
        ready = [fd for fd, flags in events if flags & select.POLLIN]
        dirty = False
        if resize_read in ready:
            _drain(resize_read)
            try:
                size = os.get_terminal_size(sys.stdout.fileno())
                curses.resizeterm(size.lines, size.columns)
            except (OSError, curses.error):
                pass
            win.clearok(True)
            screen.draw()
        if wake_read in ready:
            _drain(wake_read)
            if watcher.error:
                screen.note(f"Store error: {watcher.error}", "error")
                watcher.error = None
            try:
                screen.refresh_data()
            except (ValueError, OSError) as error:
                screen.note(f"Store error: {error}", "error")
            seen_by_watcher = True
            dirty = True
        screen.read_keys()
        if screen.pending:
            screen.last_key_at = time.monotonic()
            dirty = True
            if not screen.handle_pending():
                screen.capture_seen()
                if not screen.force_quit:
                    screen.queue_final_writes()
                if screen.force_quit or not screen.writes_pending():
                    return
                screen.closing = True
                screen.notes = [("still saving your message… · Ctrl+C again to quit anyway", "error", None)]
                dirty = True
        if screen.closing:
            dirty |= screen.apply_writes()
            if screen.closing and not screen.writes_pending():
                return
        screen.capture_seen()
        screen.flush_seen()
        screen.save_draft()
        if writes_read in ready:
            _drain(writes_read)
            if screen.apply_writes():
                dirty = True
        if background_read in ready:
            _drain(background_read)
        dirty |= screen.take_background()
        if seen_by_watcher and not screen.refreshing:
            watcher.advance(screen.last_id)
            seen_by_watcher = False
        slow = (screen.waiting_for_drive(), screen.sending_since is not None and bool(screen.sending) and time.monotonic() - screen.sending_since > SLOW_SEND)
        if slow != slow_shown:
            slow_shown, dirty = slow, True
        if status_read in ready:
            _drain(status_read)
            dirty |= screen.apply_status(status.result)
            screen.gate_receipts = getattr(status, "gate_receipts", None)
            dirty |= screen.apply_gates(status.gate_result)
            if status.todo_lines != screen.todo_lines:
                screen.todo_lines, dirty = status.todo_lines, True
        if screen.notes and any(expiry and expiry <= time.monotonic() for _, _, expiry in screen.notes):
            dirty = True
        title = f"AGI ({screen.away})" if screen.away else "AGI"
        if title != screen.title:
            screen.title = title
            sys.stdout.write(f"\x1b]0;{title}\x07")
            sys.stdout.flush()
        if screen.retry_deadline and screen.retry_left() == 0:
            screen.retry_deadline = None
            screen.request_status()

        tick = int(time.time()) if screen.ticking() else int(time.time()) // 60
        if dirty or tick != screen.drawn_minute:
            screen.drawn_minute = tick
            screen.draw()


def _goodbye(screen):
    ""
    if screen.unsaved:
        print("AGI · NOT sent or saved (the disk was still busy when you quit). Your text:")
        print(screen.unsaved)
        print()
    recent = [m for m in list(screen.messages)[-12:] if m["kind"] == "msg"]
    if not recent:
        return
    print("AGI · last messages")
    for message in recent:
        name = "you" if message["sender"] == store.USER else message["sender"]
        text = " ".join(clean(message["text"]).split())
        print(f"  #{message['id']} {name}: {fit(text, 100)}")
    print("Reopen with: agi")


def detect_theme(timeout=0.25):
    ""
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        sys.stdout.write("\x1b]11;?\x07")
        sys.stdout.flush()
        reply, deadline = b"", time.monotonic() + timeout
        while time.monotonic() < deadline and not reply.endswith((b"\x07", b"\x1b\\")):
            if select.select([fd], [], [], max(0, deadline - time.monotonic()))[0]:
                reply += os.read(fd, 64)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
    match = re.search(rb"rgb:([0-9a-fA-F]+)/([0-9a-fA-F]+)/([0-9a-fA-F]+)", reply)
    if not match:
        return None
    red, green, blue = (int(part, 16) / (16 ** len(part) - 1) for part in match.groups())
    return "light" if 0.2126 * red + 0.7152 * green + 0.0722 * blue > 0.5 else "dark"


def main():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("chat: the chat screen needs a terminal", file=sys.stderr)
        return 1
    if "AGI_THEME" not in os.environ and "NO_COLOR" not in os.environ:
        os.environ["AGI_THEME"] = detect_theme() or "dark"

    def stop(signum, frame):
        if screen_box:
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
        if screen_box:
            _goodbye(screen_box[0])
    launcher = screen_box[0].restart_with if screen_box else None
    if launcher and not screen_box[0].unsaved:


        old = str(Path(__file__).resolve().parents[2])
        path = [entry for entry in os.environ.get("PYTHONPATH", "").split(os.pathsep)
                if entry and os.path.realpath(entry) != old]
        environment = dict(os.environ, PYTHONPATH=os.pathsep.join(path))
        if not path:
            environment.pop("PYTHONPATH")
        os.execve(launcher, [launcher], environment)
    return 0
