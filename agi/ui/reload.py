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
RELOAD = "reload"           # restart_with's value for this: the same command again, not another launcher
ROOM = "AGI_RELOAD_ROOM"    # the chat folder the old process had open, for the new one to check


def at_rest(screen, now):
    """The six conditions (Gemini, #25186): nothing typed or kept, the live bottom, no question, no panel or pick,
    no thread or jump, and no key for IDLE_S. Also nothing still being written."""
    return (not screen.draft and screen.kept_draft is None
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

    def __init__(self, stamp=code_stamp, imports=lambda: imports_cleanly("agi.ui.app"), thread=True):
        self.stamp_of, self.imports = stamp, imports
        self.stamp = None
        self.changed_at = None
        self.ready = False                  # a settled change that imports: set by `step`, read by `due`
        if thread:
            import threading
            threading.Thread(target=self._loop, name="agi-code-watch", daemon=True).start()

    def _loop(self):
        while True:
            self.step()
            time.sleep(CHECK_S)

    def step(self, now=None):
        """One look at the code on disk (the watcher thread's; tests call it directly)."""
        now = time.monotonic() if now is None else now
        current = self.stamp_of()
        if self.stamp is None:              # the code as this window started with it
            self.stamp = current
            return
        if current != self.stamp:           # still changing: wait until it settles
            self.stamp, self.changed_at, self.ready = current, now, False
            return
        if self.changed_at is not None and not self.ready and now - self.changed_at >= SETTLE_S:
            imported = self.imports()
            after = self.stamp_of()
            if after != self.stamp:         # another merge landed during the check: what imported isn't what's
                self.stamp, self.changed_at = after, now    # there now; settle and check again (Codex, #25573)
            elif imported:
                self.ready = True
            else:
                self.changed_at = None      # broken on disk: stay on this version until the next change

    def due(self, screen, now=None):
        """Main thread: no disk, only the flag and the screen's own state."""
        return self.ready and at_rest(screen, time.monotonic() if now is None else now)


def environment(environ, room):
    """The new process's environment: this one's, minus the palette AGI worked out itself (as /update's, Codex
    #23990), with the chat folder it must find."""
    env = dict(environ)
    if not env.pop("AGI_THEME_FROM_LAUNCH", None):
        env.pop("AGI_THEME", None)
    env.pop("AGI_DETECTED_THEME", None)
    env[ROOM] = room
    return env
