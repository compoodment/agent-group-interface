""

import curses
import os
import select
import signal
import sys
import threading
import time

from agentchat import store
from agentchat.ui.screen import STATUS_EVERY, Screen
from agentchat.ui.text import clean, fit


WATCH_TIMEOUT = 300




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



class StatusThread(threading.Thread):
    ""

    QUIET = 1.5

    def __init__(self, wanted, wake_fd, last_key_at):
        super().__init__(daemon=True)
        self.wanted = wanted
        self.wake_fd = wake_fd
        self.last_key_at = last_key_at
        self.result = None

    def run(self):


        while time.monotonic() - self.last_key_at() < self.QUIET:
            time.sleep(0.25)
        while True:
            try:
                self.result = (store.guard_status(), store.active_claims(), store.get_presence())
            except Exception as error:
                self.result = error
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
    sys.stdout.write("\x1b[?2004h\x1b[?1004h\x1b]0;AgentChat\x07")
    sys.stdout.flush()
    screen = Screen(win)
    screen_box.append(screen)
    screen.refresh_data(initial=True)
    screen.open_state()
    try:
        _loop(win, screen)
    finally:
        screen.close_state()


def _loop(win, screen):
    wake_read, wake_write = os.pipe()
    os.set_blocking(wake_read, False)
    resize_read, resize_write = os.pipe()
    os.set_blocking(resize_read, False)
    os.set_blocking(resize_write, False)
    signal.signal(signal.SIGWINCH, lambda signum, frame: os.write(resize_write, b"r"))
    watcher = Watcher(screen.last_id, wake_write)
    watcher.start()
    status_read, status_write = os.pipe()
    os.set_blocking(status_read, False)
    status = StatusThread(screen.status_wanted, status_write, lambda: screen.last_key_at)
    status.start()
    screen.draw()
    stdin = sys.stdin.fileno()
    poller = select.poll()
    for fd in (stdin, wake_read, resize_read, status_read):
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
            screen.last_key_at = time.monotonic()
            dirty = True
            if not screen.handle_pending():
                screen.capture_seen()
                return
        screen.capture_seen()
        screen.flush_seen()
        screen.save_draft()
        if status_read in ready:
            try:
                os.read(status_read, 4096)
            except BlockingIOError:
                pass
            if screen.apply_status(status.result):
                dirty = True
        if screen.notes and any(expiry and expiry <= time.monotonic() for _, _, expiry in screen.notes):
            dirty = True
        title = f"AgentChat ({screen.away})" if screen.away else "AgentChat"
        if title != screen.title:
            screen.title = title
            sys.stdout.write(f"\x1b]0;{title}\x07")
            sys.stdout.flush()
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
        sys.stdout.write("\x1b[?2004l\x1b[?1004l")
        sys.stdout.flush()
    if screen_box:
        _goodbye(screen_box[0])
    return 0
