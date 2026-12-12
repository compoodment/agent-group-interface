"""The chat screen's input and draw thread never touches the drive (T23250).

On the Storage USB drive a single stat or open can wait for seconds behind a backup's fsync, and the screen froze
with it twice: a placeholder that stat'ed the participant profiles on every frame, and /who reading the registry
on a key. Timing tests miss a fast disk, so tests/ui_thread_probe.py records the calls themselves: after the first
load, any file open, listing, lock, SQLite connection or stat made on the main thread while the screen redraws,
resizes, scrolls, opens /who and edits a draft fails here, naming the agi frames that made it. Background threads may read."""

import os
import signal
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scratch_chat import setUpModule, tearDownModule  # noqa: E402,F401  (no test touches the live chat)
import test_ui  # noqa: E402
from test_ui import ScreenCase, seed  # noqa: E402

PROBE = str(Path(__file__).resolve().parent / "ui_thread_probe.py")


class MainThreadIOTests(ScreenCase):
    def open_probed(self, **options):
        log = Path(tempfile.mkdtemp(dir=Path(self.data).parent)) / "main-thread.log"
        options.setdefault("AGI_SHIFT_ENTER", "0")
        with mock.patch.object(test_ui, "LAUNCHER", PROBE):
            screen = self.open(AGI_THREAD_LOG=str(log), **options)
        return screen, log

    def loaded(self, screen):
        # open() already waited for the prompt, drawn after the probe set its signal handlers; this waits for the
        # first load and status pass too, so arming never catches them
        self.assertTrue(screen.until(lambda: "/who" in screen.term.text() or "·" in screen.term.text(), 10))
        screen.pump(1.5)

    def arm(self, screen, log):
        os.kill(screen.pid, signal.SIGUSR1)
        self.assertTrue(screen.until(lambda: log.exists() and "armed" in log.read_text(), 5))

    def calls(self, log):
        lines = log.read_text().splitlines()
        return lines[lines.index("armed") + 1:]

    def test_arrows_move_through_who_in_a_real_terminal(self):
        # the user, #23910: ↑↓ closed /who when a participant was shown as away (a red row)
        seed(self.data, 30)
        screen = self.open()
        self.loaded(screen)
        screen.type("/who\r", 0)
        self.assertTrue(screen.until(lambda: "Who's here" in screen.term.text(), 5))
        for key in ("\x1b[B", "\x1bOB", "\x1b[A", "\x1bOA"):         # both encodings terminals send
            screen.type(key, 0.3)
            self.assertIn("Who's here", screen.term.text(), repr(key))
        screen.type("\x1b", 0.3)
        self.assertTrue(screen.until(lambda: "Who's here" not in screen.term.text(), 3))

    def test_redraw_resize_scroll_and_typing_stay_off_the_drive(self):
        seed(self.data, 60)
        screen, log = self.open_probed()
        self.loaded(screen)
        self.arm(screen, log)
        for rows, cols in ((30, 100), (12, 44), (40, 120), (24, 80)) * 2:
            screen.resize(rows, cols)
        for key in ("\x1b[5~", "\x1b[5~", "\x1b[6~", "\x1b[6~"):        # Page Up and Page Down redraw the history
            screen.type(key, 0.1)
        screen.type("/who\r", 0)                                       # the panel that once read the registry on a key
        self.assertTrue(screen.until(lambda: "Who's here" in screen.term.text(), 5))
        for key in ("\x1b[B", "\x1b[B", "\x1b[A"):                   # moving through its rows redraws it
            screen.type(key, 0.1)
        screen.type("\x1b", 0.3)
        screen.type("a draft that is never sent", 0.3)
        screen.type("\x7f" * 5, 0.3)
        screen.pump(1.2)                    # the draft's save comes due and the status thread reports in
        calls = self.calls(log)
        self.assertEqual(screen.quit(), 0)
        self.assertEqual(calls, [], "drive calls on the screen's main thread:\n" + "\n".join(calls))

    def test_a_lock_on_a_file_opened_earlier_is_caught(self):
        # the tripwire's own check: a lock taken through an already open descriptor (Codex, #23327)
        seed(self.data, 5)
        screen, log = self.open_probed()
        self.loaded(screen)
        self.arm(screen, log)
        os.kill(screen.pid, signal.SIGUSR2)
        self.assertTrue(screen.until(lambda: any(line.startswith("fcntl.flock ") and line.split()[1].endswith(".lock")
                                                for line in self.calls(log)), 5), log.read_text())
        self.assertEqual(screen.quit(), 0)


if __name__ == "__main__":
    unittest.main()
