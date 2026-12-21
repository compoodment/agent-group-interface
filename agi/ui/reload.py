"""The chat window stays current without being closed (T25188 part 2; settled in #25179-#25186): while it sits idle
with nothing in hand, a change to AGI's code that has settled and imports makes it close as /quit does and start
again in the same terminal, on the same chat. A person never loses a key, a draft or their place: it waits for an
empty box, the live bottom of the chat, no question, panel, list pick or thread open, and two minutes without a key.
The new process checks it opened the same chat folder before it reads anything (Codex, #25181)."""

import os
import time

from agi.mcp_stdio import code_stamp, imports_cleanly

CHECK_S = float(os.environ.get("AGI_SCREEN_CODE_CHECK_S", 5))     # how often the code on disk is looked at
SETTLE_S = float(os.environ.get("AGI_SCREEN_SETTLE_S", 5))        # a merge writes file by file: wait for quiet
IDLE_S = float(os.environ.get("AGI_SCREEN_IDLE_S", 120))          # no key for this long
CONFIRM_FRESH_S = 1.5       # a confirmation older than this is asked for again (the main loop wakes every second)
RELOAD = "reload"           # restart_with's value for this: the same command again, not another launcher
ROOM = "AGI_RELOAD_ROOM"    # the chat folder the old process had open, for the new one to check


def at_rest(screen, now):
    """The six conditions (Gemini, #25186): nothing typed or kept, the live bottom, no question, no panel or pick,
    no thread or jump, and no key for IDLE_S. Also nothing still being written."""
    return (not getattr(screen, "report", None) and not screen.draft and screen.kept_draft is None
            and screen.view is None and not screen.scroll and getattr(screen, "thread_pending", None) is None
            and not screen.confirming
            and getattr(screen, "panel_state", None) is None and screen.pick is None
            and screen.todo_focus is None and not screen.help
            and now - screen.last_key_at >= IDLE_S
            and not screen.sending and not screen.writes_pending())


class Watcher:
    """Remembers AGI's code as this window started with it; `due` says when to reload. Every look at the disk (each
    module's stat, the import check, which can take seconds) runs on a thread of its own: the screen's main thread
    never touches the drive (test_ui_thread_io; a slow drive must not freeze the window)."""

    def __init__(self, stamp=code_stamp, imports=lambda: imports_cleanly("agi.ui.app"), thread=True, wake=None):
        self.stamp_of, self.imports = stamp, imports
        # a confirmation wakes the main loop at once: waiting out its poll (up to a second) on a busy machine let
        # each one go stale before it was looked at, so the window kept asking and never reloaded (T26151)
        self.wake = wake
        self.stale = 0                      # confirmations that went stale before use, for the log
        self.log_path = os.environ.get("AGI_RELOAD_LOG")    # tests: the worker's decisions, for a failure message
        self.stamp = None
        self.changed_at = None
        self.ready = False                  # a settled change that imports: set by `step`, read by `due`
        # just before closing, the main loop asks for a fresh look; the window stays open and usable until the
        # worker has confirmed the code is unchanged and still starts (Codex, #25607; OpenCode, #25597)
        self.confirm_wanted = False
        self.confirmed_at = None
        if thread:
            import threading
            threading.Thread(target=self._loop, name="agi-code-watch", daemon=True).start()

    def _loop(self):
        while True:
            self.step()
            # a wanted confirmation is looked at within a fraction of a second, not after a whole CHECK_S
            for _ in range(max(1, int(CHECK_S / 0.2))):
                if self.ready and self.confirm_wanted:
                    break                   # only a request it can act on cuts the sleep short (Codex, #25613)
                time.sleep(0.2)

    def step(self, now=None):
        """One look at the code on disk (the watcher thread's; tests call it directly)."""
        now = time.monotonic() if now is None else now
        if self.confirm_wanted and not self.ready:
            self.confirm_wanted = False     # stale: asked during a check that then failed; never a busy loop
        if self.ready and self.confirm_wanted:
            self.confirm_wanted = False
            current = self.stamp_of()
            started = current == self.stamp and self.imports()
            after = self.stamp_of()
            if started and after == current:
                self.confirmed_at = time.monotonic()
                self._log("confirmed")
                if self.wake is not None:
                    self.wake()
            else:                           # changed or broken since it was ready: settle and check again
                self.stamp, self.changed_at, self.ready, self.confirmed_at = after, now, False, None
                self.confirm_wanted = False     # a request made during this check is stale too
            return
        current = self.stamp_of()
        if self.stamp is None:              # the code as this window started with it
            self.stamp = current
            self._log("watching")
            return
        if current != self.stamp:           # still changing: wait until it settles
            self.stamp, self.changed_at, self.ready = current, now, False
            self._log("changed")
            return
        if self.changed_at is not None and not self.ready and now - self.changed_at >= SETTLE_S:
            started = time.monotonic()
            imported = self.imports()
            after = self.stamp_of()
            self._log(f"import {'ok' if imported else 'failed'} in {time.monotonic() - started:.2f}s"
                      f"{'' if after == self.stamp else ', changed meanwhile'}")
            if after != self.stamp:         # another merge landed during the check: what imported isn't what's
                self.stamp, self.changed_at = after, now    # there now; settle and check again (Codex, #25573)
            elif imported:
                self.ready = True
                self._log("ready")
            else:
                self.changed_at = None      # broken on disk: stay on this version until the next change

    def due(self, screen, now=None):
        """Main thread: no disk, only the flags and the screen's own state. True only right after a fresh
        confirmation; until then it asks for one and the window carries on as usual."""
        now = time.monotonic() if now is None else now
        if not self.ready or not at_rest(screen, now):
            return False
        if self.confirmed_at is not None and time.monotonic() - self.confirmed_at < CONFIRM_FRESH_S:
            self.confirmed_at = None        # used once
            return True
        if self.confirmed_at is not None:
            self.stale += 1                 # counted here (no disk on this thread), logged by the worker
        self.confirmed_at = None
        self.confirm_wanted = True
        return False

    def _log(self, event):
        """Worker thread only. Appends one line when AGI_RELOAD_LOG names a file (tests); otherwise nothing."""
        if self.log_path:
            with open(self.log_path, "a", encoding="utf-8") as out:
                out.write(f"{time.monotonic():.3f} {event} stale={self.stale}\n")


def environment(environ, room):
    """The new process's environment: this one's, minus the palette AGI worked out itself (as /update's, Codex
    #23990), with the chat folder it must find."""
    env = dict(environ)
    if not env.pop("AGI_THEME_FROM_LAUNCH", None):
        env.pop("AGI_THEME", None)
    env.pop("AGI_DETECTED_THEME", None)
    env[ROOM] = room
    return env
