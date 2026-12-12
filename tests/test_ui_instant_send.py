"""Your own send appears the moment it is durable, from the writer's result, not after a store read.

Owner: Claude. Stdlib only; the screen tests drive bin/agi in a pty with throwaway data (see tests/test_ui.py).
A shim in the screen's process holds every store read, the watcher's wait and the status pass while a gate file
exists, so a row that appears then can only have come from the send's own receipt. Run: python3 -I tests/test_ui_instant_send.py
"""

import json
import os
import re
import signal
import subprocess
import sys
import time
import unittest
from collections import deque
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scratch_chat import setUpModule, tearDownModule  # noqa: E402,F401  (no test touches the live chat)
from test_ui import LAUNCHER, ROOT, ChatScreen, ScreenCase  # noqa: E402
from test_ui_drive_stall import HOLDER  # noqa: E402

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
        if str(path).endswith(".unsent.json") and os.path.exists(os.environ.get("AGI_TEST_INTENT_FAIL", "-")):
            raise OSError(5, "injected intent failure")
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

if os.environ.get("AGI_TEST_DIE_AFTER_APPEND"):                # the process dies the moment the record is durable
    _append = store.append_message
    def _die(*args, **kwargs):
        _append(*args, **kwargs)
        os._exit(9)
    store.append_message = _die

if os.environ.get("AGI_TEST_BOX_SAVES_FAIL"):                  # saving the box (a non-empty draft) fails
    _plain_save = ui_state.DraftSession.save
    def _failing(self, draft, *args, **kwargs):
        if draft:
            raise OSError(5, "injected save failure")
        return _plain_save(self, draft, *args, **kwargs)
    ui_state.DraftSession.save = _failing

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
        # since 1a the row shows before the record is durable: wait for the log rather than read it at once
        self.assertTrue(screen.until(lambda: [m["text"] for m in screen.messages()][-1:] == ["instant words"], 6))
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
        # since 1a the row shows at once with sending…; it turns into the numbered record as soon as that is
        # durable, while the save that empties the draft is still held (checking for sending… here raced the
        # append: the gate failed it twice on 12 Dec)
        numbered = lambda: re.search(r"early row\s+#\d+ \d\d:\d\d", self.transcript(screen))
        self.assertTrue(screen.until(numbered, 6), screen.term.text())
        self.assertTrue(os.path.exists(self.save_gate))             # the emptied draft's save is still held
        os.remove(self.save_gate)
        self.assertTrue(screen.until(lambda: "sending…" not in screen.term.text(), 6))
        screen.pump(0.5)
        self.assertEqual(self.rows(screen, "early row"), 1, screen.term.text())
        self.assertNotIn("early row", "\n".join(screen.term.text().splitlines()[-4:]))   # the box emptied

    def test_enter_after_the_row_is_saved_but_before_its_cleanup_sends_once_the_cleanup_finishes(self):
        # Codex, #23645: the first message is durable (numbered row) while the save that empties the draft is
        # still held; an Enter then must not be dropped
        screen = self.open()
        self.loaded(screen)
        screen.type("first one", 0)
        screen.pump(1.6)                    # autosaved first, so the send's cleanup must empty the saved draft
        Path(self.save_gate).touch()
        screen.type("\r", 0)
        numbered = lambda: re.search(r"first one\s+#\d+ \d\d:\d\d", self.transcript(screen))
        self.assertTrue(screen.until(numbered, 6), screen.term.text())
        screen.type("second one", 0)
        self.assertTrue(screen.until(lambda: "❯ second one" in screen.term.text(), 3))
        screen.type("\r", 0.3)
        self.assertIn("second one", "\n".join(screen.term.text().splitlines()[-4:]))   # waits in the box
        os.remove(self.save_gate)
        self.assertTrue(screen.until(lambda: [m["text"] for m in screen.messages()][-2:] == ["first one", "second one"],
                                     20), screen.term.text())
        self.assertTrue(screen.until(lambda: "second one" not in "\n".join(screen.term.text().splitlines()[-4:]), 5))
        self.assertEqual([m["text"] for m in screen.messages()].count("second one"), 1)

    def test_an_edit_after_a_held_enter_cancels_it_and_nothing_unasked_is_sent(self):
        # Codex, #23664: the held Enter is bound to the box as it was; typing more afterwards must not send
        screen = self.open()
        self.loaded(screen)
        screen.type("first one", 0)
        screen.pump(1.6)
        Path(self.save_gate).touch()
        screen.type("\r", 0)
        numbered = lambda: re.search(r"first one\s+#\d+ \d\d:\d\d", self.transcript(screen))
        self.assertTrue(screen.until(numbered, 6), screen.term.text())
        screen.type("second", 0)
        screen.type("\r", 0.3)                                       # held: the cleanup is still going
        screen.type(" and more", 0.3)                                # then an edit
        os.remove(self.save_gate)
        self.assertTrue(screen.until(lambda: "Edited after Enter · press Enter to send" in screen.term.text(), 10), screen.term.text())
        screen.pump(0.5)
        self.assertEqual([m["text"] for m in screen.messages()][-1], "first one")   # nothing unasked went out
        self.assertIn("second and more", "\n".join(screen.term.text().splitlines()[-4:]))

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
        self.assertEqual(self.rows(screen, "mine"), 1, text)         # still the dimmed `sending…` row (1a): the
        self.assertIn("sending…", text)                              # record is not shown past the unseen one
        self.assertEqual(self.rows(screen, "agent first"), 0, text)
        os.remove(self.read_gate)                                    # the normal refresh fills the gap
        # The refresh may deliver the missing message before the send receipt replaces the pending row.
        # Both rows already contain their final text then. Wait for the committed ID too.
        self.assertTrue(screen.until(lambda: self.rows(screen, "mine") == 1
                                     and self.rows(screen, "agent first") == 1
                                     and f"#{SEEDED + 2} " in self.transcript(screen)),
                        screen.term.text())
        above = self.transcript(screen)
        self.assertLess(above.index("agent first"), above.index("mine"))
        self.assertEqual(self.rows(screen, "mine"), 1, screen.term.text())   # the real row replaced the dimmed one
        self.assertNotIn("sending…", screen.term.text())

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


class SendWhileTheDriveStallsTests(ScreenCase):
    """1a: Enter puts the message in the chat at once, dimmed and marked `sending…`, and the box is free again.
    The store's lock is held from another process, as a send stuck in an fsync holds it."""

    def open(self, count=SEEDED, **options):
        options.setdefault("AGI_SHIFT_ENTER", "0")
        screen = super().open(count, **options)
        self.assertTrue(screen.until(lambda: "❯" in screen.term.text()))
        self.assertTrue(screen.until(lambda: "Waiting for the drive" not in screen.term.text()
                                     and screen.term.text().count("\n") > 5))
        screen.pump(0.5)
        return screen

    def reopen(self, **options):
        options.setdefault("AGI_SHIFT_ENTER", "0")
        self.screen = ChatScreen(self.data, **options)
        return self.screen

    def hold_store(self):
        holder = subprocess.Popen([sys.executable, "-I", "-c", HOLDER, os.path.join(self.data, "lock")],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.assertEqual(holder.stdout.readline(), "held\n")
        self.held = holder
        self.addCleanup(self.release_store)

    def release_store(self):
        holder = getattr(self, "held", None)
        if holder is not None and holder.poll() is None:
            holder.stdin.write("\n")
            holder.stdin.flush()
            holder.wait(10)
        if holder is not None and not holder.stdin.closed:
            holder.stdin.close()
            holder.stdout.close()

    @staticmethod
    def above(screen):
        """The chat above the box (the right-hand part: the left side's agents list changes by itself)."""
        return "\n".join(line[26:] for line in screen.term.text().splitlines()[:-4])

    @staticmethod
    def box(screen):
        return "\n".join(screen.term.text().splitlines()[-4:])

    def texts(self, screen):
        return [m["text"] for m in screen.messages() if m["id"] > SEEDED and m["sender"] == "user"]

    def unsent_files(self):
        return list(Path(self.data, "ui", "drafts").glob("*.unsent.json"))

    def box_saved(self, text):
        """The box draft holds `text` on disk (its autosave runs on the writer, about a second after typing)."""
        for path in Path(self.data, "ui", "drafts").glob("*.json"):
            if not path.name.endswith(".unsent.json"):
                try:
                    if json.loads(path.read_text()).get("draft") == text:
                        return True
                except (OSError, ValueError):
                    pass
        return False

    def test_the_row_shows_dimmed_at_once_the_box_clears_and_the_real_row_replaces_it(self):
        screen = self.open()
        self.hold_store()
        screen.type("stalled words\r", 0)
        self.assertTrue(screen.until(lambda: "stalled words" in self.above(screen) and "sending…" in self.above(screen), 5),
                        screen.term.text())
        self.assertNotIn("stalled words", self.box(screen))          # the box is empty again
        self.assertEqual(self.texts(screen), [])                     # and nothing is in the log yet
        screen.type("next", 0)                                       # keys go straight into the box
        self.assertTrue(screen.until(lambda: "❯ next" in self.box(screen), 3), screen.term.text())
        self.release_store()
        self.assertTrue(screen.until(lambda: self.texts(screen) == ["stalled words"], 20))
        self.assertTrue(screen.until(lambda: "sending…" not in screen.term.text(), 20), screen.term.text())
        screen.pump(1.0)
        self.assertEqual(self.above(screen).count("stalled words"), 1, screen.term.text())   # one real row
        self.assertIn("❯ next", self.box(screen))                    # the text typed meanwhile is still there
        self.assertTrue(screen.until(lambda: self.unsent_files() == [], 5), self.unsent_files())   # written or removed on the writer thread

    def test_enter_while_one_is_saving_keeps_the_second_draft_and_says_so(self):
        screen = self.open()
        self.hold_store()
        screen.type("one\r", 0)
        self.assertTrue(screen.until(lambda: "sending…" in self.above(screen), 5))
        screen.type("two\r", 0)
        self.assertTrue(screen.until(lambda: "still saving your last message" in screen.term.text(), 3), screen.term.text())
        self.assertIn("❯ two", self.box(screen))
        self.release_store()
        self.assertTrue(screen.until(lambda: self.texts(screen) == ["one"], 20))
        self.assertTrue(screen.until(lambda: "sending…" not in screen.term.text(), 20))
        self.assertIn("❯ two", self.box(screen))
        screen.type("\r", 0)
        self.assertTrue(screen.until(lambda: self.texts(screen) == ["one", "two"], 20), screen.term.text())

    def refuse_writes(self):
        """The chat folder stops taking new log files: the send's append fails with an OSError (undone on cleanup)."""
        folder = Path(self.data, "chat")
        folder.chmod(0o555)
        self.addCleanup(lambda: folder.exists() and folder.chmod(0o755))
        return folder

    def test_a_failed_first_send_keeps_both_drafts_and_their_reply_targets_through_a_restart(self):
        screen = self.open()
        self.hold_store()
        screen.type("/reply 999 first\r", 0)                         # a reply to #999
        self.assertTrue(screen.until(lambda: "↪ #999" in self.above(screen) and "❯ first" in self.above(screen), 5), screen.term.text())
        screen.type("/reply 2 second", 0)                            # the second draft, another target
        self.assertTrue(screen.until(lambda: "/reply 2 second" in self.box(screen), 3))
        screen.pump(1.5)                                             # the box is saved too (behind the send)
        folder = self.refuse_writes()                                # the drive then refuses the append
        self.release_store()
        self.assertTrue(screen.until(lambda: "not sent ·" in screen.term.text(), 20), screen.term.text())
        text = screen.term.text()
        self.assertIn("❯ first", self.above(screen))                 # the failed message, apart, a red line under it
        self.assertIn("↪ #999", self.above(screen))
        self.assertIn("not sent · permission denied", text)
        self.assertIn("brings it back", text)
        self.assertIn("/reply 2 second", self.box(screen))           # the second draft is untouched
        self.assertEqual(self.texts(screen), [])
        self.assertEqual(len(self.unsent_files()), 1)
        screen.pump(1.5)
        screen.type("\x03\x03", 0)
        self.assertEqual(screen.quit_wait(10), 0)
        folder.chmod(0o755)
        again = self.reopen()                                        # a new screen on the same data
        self.assertTrue(again.until(lambda: "Restored your unsent draft" in again.term.text(), 20), again.term.text())
        self.assertIn("/reply 2 second", self.box(again))
        self.assertIn("↪ #999", self.above(again))
        self.assertIn("❯ first", self.above(again))
        self.assertIn("not sent ·", again.term.text())
        again.type("\x15", 0)                                        # empty the box, then ↑ brings the first back
        self.assertTrue(again.until(lambda: "/reply 2 second" not in self.box(again), 3))
        again.type("\x1b[A", 0.3)
        self.assertTrue(again.until(lambda: "/reply 999 first" in self.box(again), 5), again.term.text())
        self.assertNotIn("not sent ·", again.term.text())
        # it is the box's draft again; its unsent file goes on the writer thread, a moment after the screen shows it
        self.assertTrue(again.until(lambda: self.unsent_files() == [], 5), self.unsent_files())

    def test_a_failed_send_with_an_empty_box_returns_the_text_with_its_note(self):
        screen = self.open()
        self.hold_store()
        screen.type("/reply 999 only one\r", 0)
        self.assertTrue(screen.until(lambda: "❯ only one" in self.above(screen), 5))
        self.refuse_writes()
        self.release_store()
        self.assertTrue(screen.until(lambda: "Not sent" in screen.term.text(), 20), screen.term.text())
        self.assertTrue(screen.until(lambda: "/reply 999 only one" in self.box(screen), 3), screen.term.text())
        self.assertNotIn("❯ only one", self.above(screen))           # no row left: it is in the box
        self.assertTrue(screen.until(lambda: self.unsent_files() == [], 5))   # its file goes on the writer, after

    def test_killed_after_the_append_before_the_cleanup_leaves_no_ghost_and_no_duplicate(self):
        shim = os.path.join(self.folder.name, "shim")
        os.makedirs(shim)
        Path(shim, "sitecustomize.py").write_text(SHIM)
        screen = self.open(PYTHONPATH=shim, AGI_TEST_DIE_AFTER_APPEND="1", AGI_TEST_READ_GATE="/nonexistent-gate",
                           AGI_TEST_SEND_GATE="/nonexistent-gate", AGI_TEST_SAVE_GATE="/nonexistent-gate")
        screen.type("crash me", 0)
        screen.pump(1.8)                                             # the box draft is on disk
        self.assertEqual(len(list(Path(self.data, "ui", "drafts").glob("*.json"))), 1)
        screen.type("\r", 0)
        self.assertEqual(screen.quit_wait(10), 9)                    # gone right after the record became durable
        self.assertEqual(self.texts(screen), ["crash me"])
        self.assertEqual(len(self.unsent_files()), 1)                # the intent and the stale draft are still there
        again = self.reopen()
        self.assertTrue(again.until(lambda: "crash me" in again.term.text(), 20), again.term.text())
        again.pump(1.0)
        self.assertNotIn("Restored", again.term.text())
        self.assertNotIn("not sent", again.term.text())
        self.assertEqual(again.term.text().count("crash me"), 1)     # the one real row, nothing in the box
        self.assertNotIn("crash me", self.box(again))
        self.assertEqual(self.texts(again), ["crash me"])
        self.assertEqual(list(Path(self.data, "ui", "drafts").glob("*.json")), [])

    def test_killed_before_the_append_brings_the_message_back_and_a_retry_sends_it_once(self):
        screen = self.open()
        self.hold_store()
        screen.type("never landed\r", 0)
        self.assertTrue(screen.until(lambda: "sending…" in self.above(screen), 5))
        screen.pump(0.5)
        self.assertTrue(screen.until(lambda: len(self.unsent_files()) == 1, 5), self.unsent_files())   # written or removed on the writer thread
        os.kill(screen.pid, signal.SIGKILL)
        os.waitpid(screen.pid, 0)
        self.release_store()
        again = self.reopen()
        self.assertTrue(again.until(lambda: "Restored your unsent draft" in again.term.text(), 20), again.term.text())
        self.assertIn("❯ never landed", self.box(again))
        self.assertTrue(again.until(lambda: self.unsent_files() == [], 5), self.unsent_files())   # written or removed on the writer thread
        again.type("\r", 0)
        self.assertTrue(again.until(lambda: self.texts(again) == ["never landed"], 20))
        again.pump(1.0)
        self.assertEqual(self.texts(again), ["never landed"])

    def test_quitting_while_saving_waits_and_keeps_the_new_draft(self):
        screen = self.open()
        self.hold_store()
        screen.type("saving words\r", 0)
        self.assertTrue(screen.until(lambda: "sending…" in self.above(screen), 5))
        screen.type("new draft", 0)
        screen.type("\x03\x03", 0)
        self.assertTrue(screen.until(lambda: "still saving your message" in screen.term.text(), 5), screen.term.text())
        self.assertIsNone(screen.quit_wait(1.5))                     # it waits for the drive
        self.release_store()
        self.assertEqual(screen.quit_wait(20), 0)
        self.assertEqual(self.texts(screen), ["saving words"])
        again = self.reopen()
        self.assertTrue(again.until(lambda: "Restored your unsent draft" in again.term.text(), 20), again.term.text())
        self.assertIn("❯ new draft", self.box(again))
        self.assertTrue(again.until(lambda: self.unsent_files() == [], 5), self.unsent_files())   # written or removed on the writer thread

    def test_ctrl_c_again_leaves_at_once_and_prints_the_message_and_the_new_draft(self):
        screen = self.open()
        self.hold_store()
        screen.type("stuck words\r", 0)
        self.assertTrue(screen.until(lambda: "sending…" in self.above(screen), 5))
        screen.type("typed after", 0)
        screen.type("\x03\x03", 0)
        self.assertTrue(screen.until(lambda: "still saving your message" in screen.term.text(), 5))
        screen.type("\x03", 0)
        self.assertEqual(screen.quit_wait(10), 0)
        printed = screen.raw.decode("utf-8", "replace").split("NOT sent or saved")[-1]
        self.assertIn("stuck words", printed)
        self.assertIn("typed after", printed)

    def test_a_pasted_chip_sends_in_full_and_the_box_clears(self):
        screen = self.open()
        self.hold_store()
        words = "\n".join(f"pasted line {number}" for number in range(12))
        screen.type("\x1b[200~" + words + "\x1b[201~", 0.3)
        screen.type("\r", 0)
        self.assertTrue(screen.until(lambda: "pasted line 3" in self.above(screen) and "sending…" in self.above(screen), 5),
                        screen.term.text())
        screen.pump(0.3)
        self.assertNotIn("pasted", self.box(screen))                 # no chip left in the box
        self.release_store()
        self.assertTrue(screen.until(lambda: self.texts(screen) == [words], 20))

    def test_reading_further_up_stays_put_while_a_row_is_pending(self):
        screen = self.open(40)
        screen.type("\x1b[5~", 0.3)                                  # Page Up
        screen.pump(0.3)
        before = self.above(screen)
        self.hold_store()
        screen.type("below the fold\r", 0)
        screen.pump(0.8)
        self.assertEqual(self.above(screen), before)
        self.release_store()
        self.assertTrue(screen.until(lambda: self.texts(screen)[-1:] == ["below the fold"], 20))
        screen.pump(1.0)
        self.assertEqual(self.above(screen), before)

    def test_a_failed_save_of_the_new_draft_while_a_send_is_pending_loses_neither(self):
        shim = os.path.join(self.folder.name, "shim")
        os.makedirs(shim)
        Path(shim, "sitecustomize.py").write_text(SHIM)
        screen = self.open(PYTHONPATH=shim, AGI_TEST_BOX_SAVES_FAIL="1", AGI_TEST_READ_GATE="/nonexistent-gate",
                           AGI_TEST_SEND_GATE="/nonexistent-gate", AGI_TEST_SAVE_GATE="/nonexistent-gate")
        self.hold_store()
        screen.type("sent anyway\r", 0)
        self.assertTrue(screen.until(lambda: "sending…" in self.above(screen), 5))
        screen.type("second", 0)
        screen.pump(1.5)
        self.release_store()
        self.assertTrue(screen.until(lambda: self.texts(screen) == ["sent anyway"], 20))
        self.assertTrue(screen.until(lambda: "Draft not saved" in screen.term.text(), 20), screen.term.text())
        self.assertIn("❯ second", self.box(screen))
        self.assertEqual(self.texts(screen), ["sent anyway"])

    def shimmed(self, **options):
        shim = os.path.join(self.folder.name, "shim")
        os.makedirs(shim)
        Path(shim, "sitecustomize.py").write_text(SHIM)
        self.send_gate, self.intent_fail = os.path.join(shim, "send"), os.path.join(shim, "intent-fail")
        return self.open(PYTHONPATH=shim, AGI_TEST_READ_GATE="/nonexistent-gate", AGI_TEST_SAVE_GATE="/nonexistent-gate",
                         AGI_TEST_SEND_GATE=self.send_gate, AGI_TEST_INTENT_FAIL=self.intent_fail, **options)

    def test_a_message_whose_file_could_not_be_written_is_written_again_and_both_texts_survive(self):
        screen = self.shimmed()
        Path(self.send_gate).touch()
        Path(self.intent_fail).touch()                               # the very first write of the unsent file fails
        screen.type("first words\r", 0)
        screen.type("next", 0)
        screen.pump(0.3)
        os.remove(self.send_gate)
        self.assertTrue(screen.until(lambda: "Not saved to disk" in screen.term.text(), 10), screen.term.text())
        self.assertIn("❯ first words", self.above(screen))
        self.assertIn("❯ next", self.box(screen))
        self.assertEqual(self.unsent_files(), [])
        self.assertEqual(self.texts(screen), [])                     # and it was not sent
        os.remove(self.intent_fail)                                  # the drive recovers: the file alone is retried
        self.assertTrue(screen.until(lambda: len(self.unsent_files()) == 1, 10), screen.term.text())
        self.assertTrue(screen.until(lambda: "Not saved to disk" not in screen.term.text(), 5))
        # the box draft is saved too before the forced quit, which skips the final save (a fixed 1.5 s pump raced
        # the autosave under load)
        self.assertTrue(screen.until(lambda: self.box_saved("next"), 10))
        screen.type("\x03\x03", 0)
        self.assertEqual(screen.quit_wait(10), 0)
        again = self.reopen()
        self.assertTrue(again.until(lambda: "❯ first words" in self.above(again), 20), again.term.text())
        self.assertTrue(again.until(lambda: "❯ next" in self.box(again), 5), again.term.text())
        self.assertEqual(self.texts(again), [])

    def test_quitting_with_a_message_no_file_keeps_waits_and_prints_both_texts_on_the_second_ctrl_c(self):
        screen = self.shimmed()
        Path(self.send_gate).touch()
        Path(self.intent_fail).touch()
        screen.type("first words\r", 0)
        screen.type("next", 0)
        screen.pump(0.3)
        os.remove(self.send_gate)
        self.assertTrue(screen.until(lambda: "Not saved to disk" in screen.term.text(), 10))
        screen.type("\x03\x03", 0)
        self.assertTrue(screen.until(lambda: "still saving your message" in screen.term.text(), 5), screen.term.text())
        self.assertIsNone(screen.quit_wait(3))                       # it stays open with the warning
        screen.type("\x03", 0)
        self.assertEqual(screen.quit_wait(10), 0)
        printed = screen.raw.decode("utf-8", "replace").split("NOT sent or saved")[-1]
        self.assertIn("first words", printed)
        self.assertIn("next", printed)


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
