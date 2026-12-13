"""An idle chat window starts itself again on new code, on the same chat (T25188 part 2; #25179-#25186)."""

import os
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
from scratch_chat import setUpModule, tearDownModule  # noqa: E402,F401  (no test touches the live chat)
from test_ui import ChatScreen, ROOT  # noqa: E402

from agi.ui import reload as reloading  # noqa: E402

LATE = 10 ** 6                                  # a time long after the last key, whatever this machine's clock says
FAST = dict(AGI_SCREEN_CODE_CHECK_S="0.1", AGI_SCREEN_SETTLE_S="0.3", AGI_SCREEN_IDLE_S="0.5")


def resting(**changes):
    screen = types.SimpleNamespace(draft="", kept_draft=None, view=None, scroll=0, thread_pending=None,
                                   confirming=None, panel_state=None, pick=None, todo_focus=None, help=False,
                                   last_key_at=0.0, sending=None, writes_pending=lambda: False)
    for key, value in changes.items():
        setattr(screen, key, value)
    return screen


class AtRestTests(unittest.TestCase):
    def test_each_condition_holds_the_reload_back(self):
        now = reloading.IDLE_S + 1
        self.assertTrue(reloading.at_rest(resting(), now))
        for change in (dict(draft="half a thought"), dict(kept_draft="kept"), dict(view=[]), dict(scroll=3),
                       dict(thread_pending=(1, 2, 3, 4)), dict(confirming=("yes", None, False)),
                       dict(panel_state=object()), dict(pick=0), dict(todo_focus=0), dict(help=True),
                       dict(last_key_at=now - 1), dict(sending=object()), dict(writes_pending=lambda: True)):
            with self.subTest(change=change):
                self.assertFalse(reloading.at_rest(resting(**change), now))

    def test_a_change_reloads_only_once_settled_at_rest_and_importing(self):
        disk, imported = [1], iter([False, True])
        with mock.patch.object(reloading, "SETTLE_S", 1):
            watcher = reloading.Watcher(stamp=lambda: disk[0], imports=lambda: next(imported, True), thread=False)
            at = reloading.IDLE_S + 10
            watcher.step(at)                                            # the code as the window started
            disk[0] = 2
            watcher.step(at + 1)                                        # changed: settling
            self.assertFalse(watcher.due(resting(), at + 1))
            watcher.step(at + 1.5)                                      # not settled yet
            self.assertFalse(watcher.ready)
            watcher.step(at + 3)                                        # settled, but broken on disk
            self.assertFalse(watcher.due(resting(), at + 3), "a broken change waits for the next one")
            disk[0] = 3
            watcher.step(at + 4)                                        # the next change
            watcher.step(at + 6)                                        # settled and importing
            self.assertTrue(watcher.ready)
            self.assertFalse(watcher.due(resting(draft="x"), at + 6), "someone is typing")
            self.assertFalse(watcher.due(resting(), at + 6), "a fresh confirmation first")
            watcher.step(at + 6.2)
            self.assertTrue(watcher.due(resting(), at + 6.3))


class ChangeDuringTheImportCheckTests(unittest.TestCase):
    def test_a_merge_landing_while_the_import_is_checked_settles_again(self):
        # Codex, #25573: the check passed for stamp 2 while the disk became 3; ready would have exec'd untested code
        disk = [1]
        def imports():
            disk[0] = 3
            return True
        with mock.patch.object(reloading, "SETTLE_S", 1):
            watcher = reloading.Watcher(stamp=lambda: disk[0], imports=imports, thread=False)
            watcher.step(0)
            disk[0] = 2
            watcher.step(1)
            watcher.step(3)                                             # settled on 2; the check sees 3 arrive
            self.assertFalse(watcher.ready)
            self.assertEqual(watcher.stamp, 3)
            watcher.step(5)                                             # settled on 3 and importing
            self.assertTrue(watcher.ready)


class ConfirmBeforeClosingTests(unittest.TestCase):
    """OpenCode #25597, Codex #25607: the window closes only right after the worker confirmed, at that moment, that
    the code is unchanged and starts; until then (or forever, if it never starts) it stays open and usable."""

    def ready_watcher(self, disk, imports):
        with mock.patch.object(reloading, "SETTLE_S", 1):
            watcher = reloading.Watcher(stamp=lambda: disk[0], imports=imports, thread=False)
            watcher.step(0)
            disk[0] += 1
            watcher.step(1)
            watcher.step(3)
        self.assertTrue(watcher.ready)
        return watcher

    def test_it_closes_only_after_a_fresh_confirmation(self):
        disk = [1]
        watcher = self.ready_watcher(disk, lambda: True)
        self.assertFalse(watcher.due(resting(), LATE), "first it asks for a confirmation")
        self.assertTrue(watcher.confirm_wanted)
        watcher.step()
        self.assertTrue(watcher.due(resting(), LATE), "confirmed just now")
        self.assertFalse(watcher.due(resting(), LATE), "a confirmation is used once")

    def test_a_confirmation_wakes_the_window_instead_of_waiting_for_its_next_poll(self):
        # T26151: on a busy machine the window looked again only after its poll, past the freshness window, so every
        # confirmation went stale and it never reloaded
        disk, woken = [1], []
        watcher = self.ready_watcher(disk, lambda: True)
        watcher.wake = lambda: woken.append(True)
        watcher.due(resting(), LATE)
        watcher.step()
        self.assertEqual(woken, [True])
        with mock.patch.object(reloading.time, "monotonic", return_value=time.monotonic() + 60):
            self.assertFalse(watcher.due(resting(), LATE), "looked at too late: stale, asked again")
        self.assertEqual(watcher.stale, 1)

    def test_a_merge_landing_after_ready_stops_it_and_settles_again(self):
        disk = [1]
        watcher = self.ready_watcher(disk, lambda: True)
        watcher.due(resting(), LATE)
        disk[0] += 1                                                    # a second merge since it was ready
        watcher.step()
        self.assertFalse(watcher.ready)
        self.assertFalse(watcher.due(resting(), LATE))

    def test_code_that_never_starts_leaves_the_window_open(self):
        disk, results = [1], iter([True] + [False] * 10)
        watcher = self.ready_watcher(disk, lambda: next(results))
        for _ in range(3):
            self.assertFalse(watcher.due(resting(), LATE))
            watcher.step()
        self.assertFalse(watcher.ready, "broken now: no restart, the chat stays as it is")


class SecondRequestDuringTheCheckTests(unittest.TestCase):
    def test_a_request_made_while_a_failing_check_runs_leaves_no_busy_loop(self):
        # Codex, #25613: another frame asks again during the import, the import then fails; the request must not stay
        # set with ready gone, or the worker never sleeps
        disk, watcher = [1], None

        def imports():
            watcher.due(resting(), LATE)                                # a second UI frame during the check
            return False
        with mock.patch.object(reloading, "SETTLE_S", 1):
            watcher = reloading.Watcher(stamp=lambda: disk[0], imports=lambda: True, thread=False)
            watcher.step(0)
            disk[0] = 2
            watcher.step(1)
            watcher.step(3)
            self.assertTrue(watcher.ready)
            watcher.imports = imports
            watcher.due(resting(), LATE)                                # asks for the confirmation
            watcher.step(4)                                             # the check fails, a request arrived meanwhile
            for at in range(5, 15):
                watcher.step(at)
            self.assertEqual((watcher.ready, watcher.confirm_wanted), (False, False))


class KeyDuringTheImportCheckTests(unittest.TestCase):
    def test_a_key_typed_while_the_import_was_checked_keeps_the_window(self):
        # Codex, #25517: the import probe can take seconds; a key arriving then stays in the live editor
        from agi.ui import app
        screen = resting(last_key_at=-10 * reloading.IDLE_S, pending=[])
        screen.read_keys = lambda: screen.pending.append("k")
        self.assertFalse(app._still_at_rest(screen, reloading))
        quiet = resting(last_key_at=-10 * reloading.IDLE_S, pending=[])
        quiet.read_keys = lambda: None
        self.assertTrue(app._still_at_rest(quiet, reloading))


class ReloadInTheTerminalTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH"))
        self.addCleanup(self.folder.cleanup)
        from scratch_chat import native_room
        self.data = os.path.join(self.folder.name, "data")
        native_room(self.data)

    def test_an_idle_window_starts_again_on_new_code_on_the_same_chat(self):
        self.log = os.path.join(self.folder.name, "reload.log")    # why it didn't, if it doesn't (T26151)
        screen = ChatScreen(self.data, **FAST, AGI_RELOAD_LOG=self.log)
        self.assertTrue(screen.until(lambda: "Waiting for an agent" in screen.term.text()))
        # the watcher's starting point must be taken before the code changes, or the change is its starting point
        # and nothing ever differs: under a loaded gate its thread started after the touch below (T26151, the log
        # showed "watching" and no change)
        logged = lambda: os.path.exists(self.log) and "watching" in Path(self.log).read_text()
        self.assertTrue(screen.until(logged, 20), "the watcher never started")
        source = ROOT / "agi" / "ui" / "reload.py"
        before = source.stat()
        self.addCleanup(os.utime, source, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns + 10**9))   # new code lands
        environ = Path(f"/proc/{screen.pid}/environ")
        reloaded = screen.until(lambda: f"{reloading.ROOM}=".encode() in environ.read_bytes(), 40)
        decisions = Path(self.log).read_text() if Path(self.log).exists() else "(no decisions logged)"
        self.assertTrue(reloaded, f"the same process started again in place; the watcher's decisions:\n{decisions}")
        self.assertIn(os.path.realpath(self.data).encode(), environ.read_bytes())
        screen.chat("say", "--from", "codex", "still the same chat")
        self.assertTrue(screen.until(lambda: "still the same chat" in screen.term.text()))
        self.assertEqual(screen.quit(), 0)

    def test_a_start_that_would_open_another_chat_is_refused(self):
        # Codex, #25181: a launch path resolving to another folder must never switch the window's chat
        screen = ChatScreen(self.data, **{reloading.ROOM: os.path.join(self.folder.name, "another")})
        self.assertEqual(screen.quit_wait(15), 1)
        self.assertIn("agi: this window had", screen.term.text())


if __name__ == "__main__":
    unittest.main()
