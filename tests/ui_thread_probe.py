#!/usr/bin/python3 -P
"""Run the chat screen with a tripwire on its main thread, for tests/test_ui_thread_io.py.

The input and draw thread must never touch the drive: on the Storage USB drive one stat or open can wait for
seconds behind a backup's fsync, and the screen freezes with it. A timer misses a fast disk call, so this
launcher records the calls themselves. Once the test sends SIGUSR1 (after the first load), every file open,
directory listing, lock, SQLite connection or stat made on the main thread is written to the log named by
AGI_THREAD_LOG, with the agi frames that made it. Background threads may read freely; the terminal and /dev
don't count."""

import os
import signal
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

LOG = os.open(os.environ["AGI_THREAD_LOG"], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
MAIN = threading.main_thread()
EVENTS = {"open", "os.listdir", "os.scandir", "fcntl.flock", "fcntl.lockf", "sqlite3.connect", "os.rename",
          "os.remove", "os.truncate", "shutil.copyfile"}
armed = False
busy = threading.local()


def arm(signum, frame):
    global armed
    armed = True
    os.write(LOG, b"armed\n")


def caller():
    """The agi frames that led here, innermost first, without reading any source file."""
    frame, spots = sys._getframe(2), []
    while frame is not None and len(spots) < 6:
        name = frame.f_code.co_filename
        if os.sep + "agi" + os.sep in name:
            spots.append(f"{os.path.relpath(name, ROOT)}:{frame.f_lineno} {frame.f_code.co_name}")
        frame = frame.f_back
    return " < ".join(spots) or "outside agi"


def counts(path):
    if isinstance(path, int) or path is None:
        return False                        # an open file descriptor: the terminal, a pipe
    path = os.fsdecode(path) if isinstance(path, (bytes, os.PathLike)) else str(path)
    return not path.startswith(("/dev/", "/proc/self/"))


def record(kind, path):
    if not armed or threading.current_thread() is not MAIN or getattr(busy, "on", False):
        return
    busy.on = True
    try:
        if counts(path):
            os.write(LOG, f"{kind} {path} from {caller()}\n".encode(errors="replace"))
    finally:
        busy.on = False


def audit(event, args):
    if event in ("fcntl.flock", "fcntl.lockf"):
        record(event, descriptor(args[0]))  # a lock waits on the drive's lock even on a file opened earlier
    elif event in EVENTS:
        record(event, args[0] if args else None)


def descriptor(fd):
    """The path behind a locked descriptor, so a lock is never excused as "the terminal" (Codex, #23327)."""
    try:
        return os.readlink(f"/proc/self/fd/{fd if isinstance(fd, int) else fd.fileno()}")
    except (OSError, AttributeError, ValueError):
        return f"descriptor {fd}"


def watched(function, kind):
    def call(path, *args, **kwargs):
        record(kind, path)
        return function(path, *args, **kwargs)
    return call


sys.addaudithook(audit)
os.stat = watched(os.stat, "stat")          # stat and exists aren't audit events, and were the placeholder bug
os.lstat = watched(os.lstat, "lstat")
signal.signal(signal.SIGUSR1, arm)


def self_check(signum, frame):
    """SIGUSR2 takes a lock on a file opened before arming, on the main thread: proves locks are seen."""
    import fcntl
    fcntl.flock(CHECK, fcntl.LOCK_SH | fcntl.LOCK_NB)
    fcntl.flock(CHECK, fcntl.LOCK_UN)


CHECK = os.open(os.environ["AGI_THREAD_LOG"] + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
signal.signal(signal.SIGUSR2, self_check)

from agi import cli  # noqa: E402

sys.exit(cli.main([]))
