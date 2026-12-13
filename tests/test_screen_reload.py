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
            watcher = reloading.Watcher(stamp=lambda: disk[0], imports=lambda: next(imported), thread=False)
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
            self.assertTrue(watcher.due(resting(), at + 6))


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
        screen = ChatScreen(self.data, **FAST)
        self.assertTrue(screen.until(lambda: "Message" in screen.term.text()))
        source = ROOT / "agi" / "ui" / "reload.py"
        before = source.stat()
        self.addCleanup(os.utime, source, ns=(before.st_atime_ns, before.st_mtime_ns))
        os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns + 10**9))   # new code lands
        environ = Path(f"/proc/{screen.pid}/environ")
        self.assertTrue(screen.until(lambda: f"{reloading.ROOM}=".encode() in environ.read_bytes(), 40),
                        "the same process started again in place")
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
