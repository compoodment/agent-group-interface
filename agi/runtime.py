"""Diagnostic records for long-running AGI processes. Never use a record to signal a PID."""
import atexit
from contextlib import suppress
import fcntl
import json
import os
import re
import subprocess
import sys
import time

from agi import __version__, gates, membership, store

REVISION = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
ROOT = store.CHECKOUT_ROOT


def revision(root):
    """Read the build identity once at startup. A release archive may have just a version."""
    try:
        if (root / ".git").exists():
            value = subprocess.check_output(["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
                                            timeout=5, stderr=subprocess.DEVNULL, text=True).strip()
        else:
            value = (root / "BUILD_COMMIT").read_text(encoding="ascii").strip()
        return value if REVISION.fullmatch(value) else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def same_code(loaded, current):
    """Only suppress drift when Git can prove the runtime inputs are identical."""
    if not (ROOT / ".git").exists() or not all(REVISION.fullmatch(x) for x in (loaded, current)):
        return False
    try:
        return subprocess.run(
            ["git", "-C", str(ROOT), "diff", "--quiet", "--no-ext-diff", loaded, current, "--",
             ":(glob)agi/**/*.py", "VERSION", "bin"], stderr=subprocess.DEVNULL, timeout=3
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def record(role, agent=None):
    """Best effort. A read-only folder or missing /proc is no reason to stop the chat."""
    loaded = revision(ROOT)
    with suppress(OSError, ValueError):
        pid = os.getpid()
        folder = store.bridge_directory() / "processes"
        folder.mkdir(mode=0o700, exist_ok=True)
        path = folder / f"{pid}.json"
        store._atomic_json(path, dict(pid=pid, role=role, agent=agent, version=__version__, revision=loaded,
                                     boot=gates._boot_id(), started=gates._process_start(pid)))
        atexit.register(_forget, path)
    return loaded


def _forget(path):
    with suppress(OSError):
        path.unlink()


def processes():
    """Exclude stale PID files after crashes, reboots and PID reuse. Never return private process arguments."""
    folder = store.DATA_DIR / "bridge" / "processes"
    found = []
    for path in sorted(folder.glob("*.json")):
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
                continue
            row = json.loads(path.read_bytes())
            pid = int(path.stem)
            if (pid > 0 and row["pid"] == pid and row["boot"] == gates._boot_id()
                    and row["started"] == gates._process_start(pid)):
                found.append({key: row[key] for key in ("pid", "role", "agent", "version", "revision")})
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return found


SETTLE_S = 5                # how long a new HEAD must stay before a listener loads it


def head(git):
    """The checked-out commit, read from .git without starting Git: HEAD, the branch it names, or packed-refs."""
    text = (git / "HEAD").read_text(encoding="ascii").strip()
    if REVISION.fullmatch(text):
        return text
    if not text.startswith("ref: refs/"):
        return None
    ref = text[5:]
    loose = git / ref
    if loose.is_file():
        value = loose.read_text(encoding="ascii").strip()
        return value if REVISION.fullmatch(value) else None
    with suppress(FileNotFoundError):
        for line in (git / "packed-refs").read_text(encoding="ascii").splitlines():
            value, _, name = line.partition(" ")
            if name == ref and REVISION.fullmatch(value):
                return value
    return None


def clean(root):
    """No checkout under way and no uncommitted change to tracked files; untracked files don't count."""
    if (root / ".git" / "index.lock").exists():
        return False
    try:
        return subprocess.run(
            ["git", "--no-optional-locks", "-C", str(root), "status", "--porcelain", "--untracked-files=no"],
            capture_output=True, timeout=5, text=True, check=True,
        ).stdout == ""
    except (OSError, subprocess.SubprocessError):
        return False


class Listener:
    """Only the live listener can replace itself. A checkout marker is never a command or a path."""
    def __init__(self, role, agent, inherited=None):
        self.inherited = inherited
        self.role, self.agent = role, agent
        self.loaded = record(role, agent)
        self.attempted = self.checked = self.seen = None

    def acquire(self, path):
        """Keep the one-runner lock continuously held across exec, including during imports."""
        if self.inherited is None:
            self.lease = store._file_lock(path, nonblocking=True)
        else:
            fd = int(self.inherited)
            if fd < 3 or not os.path.samestat(os.fstat(fd), path.stat()):
                raise ValueError("Wrong listener lock")
            os.set_inheritable(fd, False)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.lease = os.fdopen(fd, "r+b")
        return self.lease

    def _replace(self, args):
        fd = self.lease.fileno()
        os.set_inheritable(fd, True)
        try:
            os.execv(sys.executable, [*args, str(fd)])
        finally:
            os.set_inheritable(fd, False)  # exec failed, keep the current lease private

    def refresh(self, directory, read_state, session, *, prefix=""):
        """Load the checkout's new commit once it has settled: HEAD moved and stayed for SETTLE_S, the tree is clean
        and no checkout is under way. Anyone's `git pull` or merge counts; a tool that changes the tree holds
        `.git/agi-integration.lock` exclusively meanwhile, and a reload takes it shared."""
        git = ROOT / ".git"
        if not self.loaded or not git.is_dir():
            return
        try:
            tip = head(git)
            if tip is None or tip in (self.loaded, self.attempted):
                self.seen = None
                return
            now = time.monotonic()
            if self.seen is None or self.seen[0] != tip:
                self.seen = (tip, now)
            if now - self.seen[1] < SETTLE_S:
                return              # still moving: stay on the loaded code
            if (not self._state_idle(read_state(), session)
                    or not self._membership_idle(membership.status(self.agent), session)):
                return              # cheap unlocked skip before spawning git status or import probe (T29351)
            if not clean(ROOT):
                return              # uncommitted changes or a checkout under way: stay on the loaded code
            module = "agi.bridge" if self.role == "bridge" else "agi.on_demand"
            # Share the integration lock only while checking and replacing. Only the runner
            # lease survives exec. A competing start must always see a live listener.
            with store._file_lock(git / "agi-integration.lock", exclusive=False, nonblocking=True):
                if revision(ROOT) != tip:
                    return
                if self.checked != tip:
                    # Check the import from the same directory and environment that exec will use.
                    probe = [sys.executable, "-P", "-c",
                             f"import {module} as m; print(m.store.CHECKOUT_ROOT)"]
                    result = subprocess.run(probe, capture_output=True, timeout=15, text=True)
                    if result.returncode or result.stdout.strip() != str(ROOT):
                        self.attempted = tip
                        return
                    self.checked = tip
                with store._file_lock(directory / (prefix + "manager.lock"), nonblocking=True), \
                        store._file_lock(store.bridge_directory() / "sign-in.lock", nonblocking=True):
                    with store._locked(), store._file_lock(directory / (prefix + "state.lock")):
                        state = read_state()
                        selected = membership.status(self.agent)
                        if (not self.idle(state, selected, session)
                                or store._projection(store._guard_state)[0]["blocked"]):
                            return
                        # a plain git checkout takes no lock, so the tree is read again right before the replace
                        # (Codex, #26635): moved or dirtied during the probe means wait for it to settle again
                        if head(git) != tip or not clean(ROOT):
                            self.seen = None
                            return
                        self.attempted = tip
                        args = [sys.executable, "-P", "-m", module, self.agent]
                        if self.role != "bridge":
                            args.append(selected["revision"])
                        self._replace(args)
        except (OSError, ValueError, subprocess.SubprocessError):
            # A failed exec leaves this listener and its lease intact. Never spin on a failed revision.
            return

    def _resting_error(self, state):
        return (self.role == "runner" and state["status"] == "error"
                and bool(state.get("error")) and bool(state.get("reported_error")))

    def _state_idle(self, state, session):
        if not state["enabled"]:
            return False
        if self.role == "bridge":
            return (state["status"] == "listening" and not state.get("error")
                    and state["thread"] == session and state["pid"] == os.getpid() and not state["pending"]
                    and not state.get("probe_requested") and not state.get("withdrawals"))
        if self.role == "runner":
            ok = (state["status"] == "listening" and not state.get("error")) or self._resting_error(state)
        else:
            ok = state["status"] == "listening" and not state.get("error") and not state.get("reported_error")
        return (ok and state["conversation"] == session
                and (state.get("delivery_test") or {}).get("state") not in ("queued", "sent"))

    def _membership_idle(self, selected, session):
        return bool(selected["joined"] and selected["reachable"] and selected["revision"]
                    and not selected["pending"] and not selected["delivery_paused"]
                    and selected["session"] == session)

    def idle(self, state, selected, session):
        if not self._state_idle(state, session) or not self._membership_idle(selected, session):
            return False
        if self.role == "bridge" or self._resting_error(state):
            return True
        return state["attempted"] <= max(state["floor"], store._ack(self.agent))
