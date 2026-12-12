"""Your own send appears the moment it is durable, from the writer's result, not after a store read.

Owner: Claude. Stdlib only; the screen tests drive bin/agi in a pty with throwaway data (see tests/test_ui.py).
A shim in the screen's process holds every store read, the watcher's wait and the status pass while a gate file
exists, so a row that appears then can only have come from the send's own receipt. Run: python3 -I tests/test_ui_instant_send.py
"""

import os
import subprocess
import sys
import time
import unittest
from collections import deque
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scratch_chat import setUpModule, tearDownModule  # noqa: E402,F401  (no test touches the live chat)
from test_ui import LAUNCHER, ROOT, ScreenCase  # noqa: E402

sys.path.insert(0, str(ROOT))
from agi import ui  # noqa: E402

SHIM = """
import os, time
from agi import store

def hold(name):
    original = getattr(store, name)
    def held(*args, **kwargs):
        while os.path.exists(os.environ["AGI_TEST_READ_GATE"]):
            time.sleep(0.02)
        return original(*args, **kwargs)
    setattr(store, name, held)

for name in ("read_messages", "read_tail", "wait_for_change", "window_status"):
    hold(name)

_atomic_json = store._atomic_json
def _journal(path, value):
    if isinstance(value, dict) and "pending_send" in value:     # the send's journal, just before the append
        while os.path.exists(os.environ["AGI_TEST_SEND_GATE"]):
            time.sleep(0.02)
    return _atomic_json(path, value)
store._atomic_json = _journal

from agi import ui_state
_save = ui_state.DraftSession.save
def _cleared(self, draft, *args, **kwargs):
    # the save of the emptied draft that follows a committed send
    while draft == "" and os.path.exists(os.environ["AGI_TEST_SAVE_GATE"]):
        time.sleep(0.02)
    return _save(self, draft, *args, **kwargs)
ui_state.DraftSession.save = _cleared

if os.environ.get("AGI_TEST_POST_FAILS"):                      # the early hand-over to the screen breaks
    from agi.ui import screen as _screen
    def _broken(self, kind, result):
        raise OSError(9, "Bad file descriptor")
    _screen.Writer.post = _broken
"""

SEEDED = 5          # messages already in the chat, ids 1..5


class InstantSendTests(ScreenCase):
    def open(self, count=SEEDED, **options):
        shim = os.path.join(self.folder.name, "shim")
        os.makedirs(shim)
        Path(shim, "sitecustomize.py").write_text(SHIM)
        self.read_gate, self.send_gate = os.path.join(shim, "read"), os.path.join(shim, "send")
        self.save_gate = os.path.join(shim, "save")
        options.update(PYTHONPATH=shim, AGI_TEST_READ_GATE=self.read_gate, AGI_TEST_SEND_GATE=self.send_gate,
                       AGI_TEST_SAVE_GATE=self.save_gate,
                       AGI_SHIFT_ENTER="0")
        screen = super().open(count, **options)
        self.assertTrue(screen.until(lambda: "❯" in screen.term.text()))
        return screen

    def agent_says(self, screen, text):
        """A post from another process, as an agent makes one (without the screen's shim), pumping the terminal."""
        env = {key: value for key, value in screen.env.items() if key != "PYTHONPATH"}
        process = subprocess.Popen([LAUNCHER, "say", "--from", "codex", text], env=env,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        while process.poll() is None:
            screen.pump(0.02)
        self.assertEqual(process.returncode, 0, process.communicate())

    def loaded(self, screen):
        # the seeded chat's last message is on screen: the first read came back
        self.assertTrue(screen.until(lambda: "Waiting for the drive" not in screen.term.text()
                                     and screen.term.text().count("\n") > 5))
        screen.pump(0.5)

    def rows(self, screen, text):
        return self.transcript(screen).count(text)

    def transcript(self, screen):
        return "\n".join(screen.term.text().splitlines()[:-4])      # above the rule, input box, rule and footer

    def test_a_send_shows_its_row_while_the_reads_and_the_watcher_are_stalled(self):
        screen = self.open()
        self.loaded(screen)
        Path(self.read_gate).touch()                                 # reads, watcher and status pass all wait
        started = time.monotonic()
        screen.type("instant words\r", 0)
        self.assertTrue(screen.until(lambda: self.rows(screen, "instant words") == 1, 6), screen.term.text())
        self.assertLess(time.monotonic() - started, 6)
        self.assertEqual([m["text"] for m in screen.messages()][-1], "instant words")
        self.assertTrue(os.path.exists(self.read_gate))              # still stalled: the row came from the receipt
        self.assertTrue(screen.until(lambda: "sending…" not in screen.term.text(), 6))
        screen.type("next", 0)                                       # and the screen takes keys meanwhile
        self.assertTrue(screen.until(lambda: "❯ next" in screen.term.text(), 2))

    def test_the_row_shows_when_the_record_is_durable_not_after_the_cleared_draft_is_saved(self):
        screen = self.open()
        self.loaded(screen)
        Path(self.read_gate).touch()
        Path(self.save_gate).touch()                                 # the save that empties the draft stalls
        screen.type("early row\r", 0)
        self.assertTrue(screen.until(lambda: self.rows(screen, "early row") == 1, 6), screen.term.text())
        self.assertIn("sending…", screen.term.text())                # the send itself is still finishing
        os.remove(self.save_gate)
        self.assertTrue(screen.until(lambda: "sending…" not in screen.term.text(), 6))
        screen.pump(0.5)
        self.assertEqual(self.rows(screen, "early row"), 1, screen.term.text())
        self.assertNotIn("early row", "\n".join(screen.term.text().splitlines()[-4:]))   # the box emptied

    def test_a_failing_early_hand_over_is_not_a_failed_send_and_the_row_shows_once(self):
        screen = self.open(AGI_TEST_POST_FAILS="1")
        self.loaded(screen)
        screen.type("fallback row\r", 0)
        self.assertTrue(screen.until(lambda: self.rows(screen, "fallback row") == 1, 8), screen.term.text())
        self.assertTrue(screen.until(lambda: "sending…" not in screen.term.text(), 6))
        screen.pump(1.5)
        text = screen.term.text()
        self.assertNotIn("Not sent", text)
        self.assertEqual(self.rows(screen, "fallback row"), 1, text)    # the final result drew it, once
        self.assertNotIn("fallback row", "\n".join(text.splitlines()[-4:]))   # and the box emptied
        self.assertEqual([m["text"] for m in screen.messages()].count("fallback row"), 1)
        drafts = Path(self.data, "ui", "drafts")
        self.assertEqual(list(drafts.glob("*.json")), [])                # no saved draft or pending intent left

    def test_a_message_landing_before_the_receipt_keeps_id_order_with_no_gap(self):
        screen = self.open()
        self.loaded(screen)
        Path(self.send_gate).touch()                                 # the send waits before it commits
        screen.type("mine\r", 0)
        screen.pump(0.3)
        Path(self.read_gate).touch()                                 # nothing can read the agent's post in
        self.agent_says(screen, "agent first")                       # id 6
        os.remove(self.send_gate)                                    # now the send commits as id 7
        self.assertTrue(screen.until(lambda: [m["id"] for m in screen.messages()][-2:] == [SEEDED + 1, SEEDED + 2]))
        screen.pump(1.0)
        text = screen.term.text()
        self.assertEqual(self.rows(screen, "mine"), 0, text)         # not shown past the unseen record
        self.assertEqual(self.rows(screen, "agent first"), 0, text)
        os.remove(self.read_gate)                                    # the normal refresh fills the gap
        self.assertTrue(screen.until(lambda: self.rows(screen, "mine") == 1 and self.rows(screen, "agent first") == 1),
                        screen.term.text())
        above = self.transcript(screen)
        self.assertLess(above.index("agent first"), above.index("mine"))

    def test_the_watchers_later_delivery_adds_no_second_row_and_no_new_rule(self):
        screen = self.open()
        self.loaded(screen)
        Path(self.read_gate).touch()
        screen.type("only once\r", 0)
        self.assertTrue(screen.until(lambda: self.rows(screen, "only once") == 1, 6), screen.term.text())
        os.remove(self.read_gate)                                    # the watcher and the status pass deliver now
        screen.pump(2.5)
        self.assertEqual(self.rows(screen, "only once"), 1, screen.term.text())
        self.assertEqual([m["text"] for m in screen.messages()].count("only once"), 1)
        self.assertNotIn("─ new", screen.term.text())                # your own message is not "new"

    def test_a_failed_send_inserts_nothing(self):
        screen = self.open(0)
        screen.chat("say", "--from", "user", "first")
        self.assertTrue(screen.until(lambda: "first" in screen.term.text()))
        screen.pump(0.5)
        log = next((Path(self.data) / "chat").glob("*.jsonl"))
        log.chmod(0o444)
        try:
            screen.type("not durable\r", 0)
            self.assertTrue(screen.until(lambda: "Not sent" in screen.term.text()), screen.term.text())
            screen.pump(0.5)
            self.assertEqual(self.rows(screen, "not durable"), 0, screen.term.text())
            self.assertIn("❯ not durable", screen.term.text())       # only the draft in the box
        finally:
            log.chmod(0o644)
        self.assertEqual([m["text"] for m in screen.messages()], ["first"])


class TakeReceiptTests(unittest.TestCase):
    """The decision alone: what is shown, what waits for the refresh, and what is left untouched."""

    def screen(self, last_id=10, loaded=True):
        screen = ui.Screen.__new__(ui.Screen)
        screen.last_id, screen.loaded, screen.background_reads = last_id, loaded, True
        screen.messages, screen.by_id = deque(), {}
        screen.marked, screen.seen, screen.new_after = 4, 4, 4
        return screen

    def receipt(self, number):
        return {"id": number, "ts": "2026-01-05T09:00:00+01:00", "sender": "user", "kind": "msg", "text": "hi"}

    def test_the_next_id_is_shown_and_last_id_advances_to_it(self):
        screen = self.screen()
        with mock.patch.object(screen, "_apply_new") as apply:
            self.assertTrue(screen._take_receipt(self.receipt(11)))
        apply.assert_called_once_with([self.receipt(11)], False)
        self.assertEqual((screen.marked, screen.seen, screen.new_after), (4, 4, 4))

    def test_an_id_beyond_the_next_waits_for_the_refresh_and_last_id_stays(self):
        screen = self.screen()
        with mock.patch.object(screen, "_apply_new") as apply:
            self.assertFalse(screen._take_receipt(self.receipt(12)))
        apply.assert_not_called()
        self.assertEqual(screen.last_id, 10)

    def test_a_record_the_watcher_already_delivered_is_not_shown_again(self):
        screen = self.screen()
        with mock.patch.object(screen, "_apply_new") as apply:
            self.assertTrue(screen._take_receipt(self.receipt(10)))
            self.assertTrue(screen._take_receipt(self.receipt(7)))
        apply.assert_not_called()

    def test_before_the_first_read_or_without_a_record_the_normal_read_decides(self):
        with mock.patch.object(ui.Screen, "_apply_new") as apply:
            self.assertFalse(self.screen(loaded=False)._take_receipt(self.receipt(11)))
            for junk in (None, {}, {"id": "11"}, "11"):
                self.assertFalse(self.screen()._take_receipt(junk))
        apply.assert_not_called()


if __name__ == "__main__":
    unittest.main()
