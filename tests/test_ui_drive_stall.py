""

import glob
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scratch_chat import setUpModule, tearDownModule
from test_ui import ScreenCase, seed

HOLDER = ("import fcntl, sys\n"
          "stream = open(sys.argv[1], 'a+')\n"
          "fcntl.flock(stream, fcntl.LOCK_EX)\n"
          "print('held', flush=True)\n"
          "sys.stdin.readline()\n")


def seeded(data):
    ""
    seed(data, 5)
    log = Path(data) / "chat" / "2026-01-05.jsonl"
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    rows[-1]["text"] = "the drive came back"
    log.write_text("".join(json.dumps(row) + "\n" for row in rows))


class DriveStallTests(ScreenCase):
    def open(self, count=0, **options):

        options.setdefault("AGI_SHIFT_ENTER", "0")
        return super().open(count, **options)

    def hold_store(self):
        ""
        os.makedirs(self.data, exist_ok=True)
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
        if holder is not None:
            holder.stdin.close()
            holder.stdout.close()

    def test_the_screen_draws_says_it_waits_and_quits_while_the_store_is_locked(self):
        seeded(self.data)
        self.hold_store()
        screen = self.open()
        self.assertIn("❯", screen.term.text())
        self.assertTrue(screen.until(lambda: "Waiting for the drive" in screen.term.text(), 5))
        screen.type("abc")
        self.assertTrue(screen.until(lambda: "❯ abc" in screen.term.text(), 5))
        self.assertEqual(screen.quit(), 0)
        self.assertIsNone(self.held.poll())

    def test_the_chat_appears_once_the_lock_is_released(self):
        seeded(self.data)
        self.hold_store()
        screen = self.open()
        self.assertTrue(screen.until(lambda: "Waiting for the drive" in screen.term.text(), 5))
        self.release_store()
        self.assertTrue(screen.until(lambda: "Waiting for the drive" not in screen.term.text()
                                     and "the drive came back" in screen.term.text(), 40), screen.term.text())

    def strand_a_send(self):
        ""
        os.makedirs(self.data, exist_ok=True)
        self.hold_store()
        screen = self.open()
        screen.type("hello\r")
        self.assertTrue(screen.until(lambda: "sending… slow drive" in screen.term.text(), 20),
                        screen.term.text())
        self.assertIn("hello", screen.term.text())
        screen.type("\x03\x03", 0)
        self.assertTrue(screen.until(lambda: "still saving your message" in screen.term.text()))
        screen.type("\x03", 0)
        self.assertEqual(screen.quit_wait(10), 0)
        return screen

    def test_a_send_stuck_behind_the_lock_shows_it_quits_and_keeps_its_journal(self):
        screen = self.strand_a_send()
        self.assertIn("NOT sent or saved", screen.term.text())
        self.assertIn("hello", screen.term.text().split("NOT sent or saved")[1])
        journals = [json.loads(Path(path).read_text()) for path in glob.glob(os.path.join(self.data, "ui/drafts/*.json"))]
        self.assertEqual([record["pending_send"]["text"] for record in journals], ["hello"])


        self.screen = again = self.open_again()
        self.assertIn("❯", again.term.text())
        self.assertTrue(again.until(lambda: "Waiting for the drive" in again.term.text(), 5))
        self.assertEqual(again.quit(), 0)


        self.release_store()
        self.screen = last = self.open_again()
        self.assertTrue(last.until(lambda: "Restored your unsent draft" in last.term.text(), 40), last.term.text())
        last.type("\r")
        self.assertTrue(last.until(lambda: [m["text"] for m in last.messages()] == ["hello"], 40))
        last.type("\x03\x03", 0)
        self.assertEqual([m["text"] for m in last.messages()], ["hello"])

    def test_a_paste_and_an_enter_wait_for_the_recovered_draft_and_the_enter_is_pressed_again(self):
        self.strand_a_send()
        self.screen = again = self.open_again()
        again.type("\x1b[200~ pasted words\x1b[201~\r", 0)
        self.assertTrue(again.until(lambda: "Waiting for the drive" in again.term.text(), 5))
        again.pump(0.5)
        self.assertNotIn("pasted", again.term.text())
        self.release_store()
        self.assertTrue(again.until(lambda: "hello pasted words" in again.term.text(), 40), again.term.text())
        again.pump(1)
        self.assertEqual(again.messages(), [])
        again.type("\r")
        self.assertTrue(again.until(lambda: [m["text"] for m in again.messages()] == ["hello pasted words"], 40))
        self.assertEqual(again.quit(), 0)

    def test_a_command_waiting_on_the_lock_still_quits(self):
        os.makedirs(self.data, exist_ok=True)
        for command in ("/who", "/mode wait", "/claim notes.txt", "/decisions", "/remove #1", "/export"):
            with self.subTest(command=command):
                self.hold_store()
                try:
                    screen = self.open()
                    screen.type(command + "\r", 0)
                    self.assertTrue(screen.until(lambda: "Waiting for the drive" in screen.term.text(), 5), command)
                    self.assertEqual(screen.quit(), 0, command + "\n" + screen.term.text())
                finally:
                    self.release_store()

    def test_a_command_waiting_on_the_lock_runs_and_finishes_when_it_is_released(self):
        os.makedirs(self.data, exist_ok=True)
        self.hold_store()
        screen = self.open()
        screen.type("/claim notes.txt\r", 0)
        self.assertTrue(screen.until(lambda: "Waiting for the drive" in screen.term.text(), 5))
        self.assertEqual(screen.messages(), [])
        self.release_store()
        self.assertTrue(screen.until(lambda: [(m["kind"], m["text"]) for m in screen.messages()]
                                     == [("claim", "notes.txt")], 40), screen.term.text())
        self.assertTrue(screen.until(lambda: "/claim" not in screen.term.text().split("❯")[-1], 5))
        self.assertEqual(screen.quit(), 0)

    def printed_text(self, screen):
        ""
        after = screen.raw.decode("utf-8", "replace").split("Your text:")[-1]
        return [line.strip() for line in after.splitlines() if line.strip()][:1]

    def test_what_is_typed_while_a_command_waits_is_printed_and_saved_on_quit(self):
        os.makedirs(self.data, exist_ok=True)
        for typing, expected in (("my new draft", "my new draft"),
                                 ("abc\x1b[200~ pasted words\x1b[201~", "abc pasted words")):
            with self.subTest(typing=typing):
                self.hold_store()
                try:
                    screen = self.open()
                    screen.type("/who\r", 0)
                    screen.pump(1)
                    self.assertTrue(screen.until(lambda: "Waiting for the drive" in screen.term.text(), 5))
                    screen.type(typing, 0)
                    screen.pump(0.5)
                    screen.type("\x03\x03", 0)
                    self.assertEqual(screen.quit_wait(10), 0, screen.term.text())
                    self.assertEqual(self.printed_text(screen), [expected])
                    saved = [json.loads(Path(path).read_text())["draft"]
                             for path in glob.glob(os.path.join(self.data, "ui/drafts/*.json"))]
                    self.assertEqual(saved, [expected])
                    for path in glob.glob(os.path.join(self.data, "ui/drafts/*")):
                        os.unlink(path)
                finally:
                    self.release_store()

    def test_text_typed_before_the_draft_session_opens_is_printed_when_it_never_does(self):
        self.strand_a_send()
        self.screen = again = self.open_again()
        again.type("abc", 0)
        again.pump(0.5)
        again.type("\x03\x03", 0)
        self.assertEqual(again.quit_wait(10), 0, again.term.text())
        self.assertEqual(self.printed_text(again), ["abc"])

    def test_quit_keys_already_read_with_the_command_still_quit(self):
        ""
        os.makedirs(self.data, exist_ok=True)
        for command in ("/who", "/export", "/mode wait"):
            with self.subTest(command=command):
                self.hold_store()
                try:
                    screen = self.open()
                    screen.type(command + "\r\x03\x03", 0)
                    self.assertEqual(screen.quit_wait(5), 0, command + "\n" + screen.term.text())
                finally:
                    self.release_store()

    def open_again(self):
        from test_ui import ChatScreen
        return ChatScreen(self.data, AGI_SHIFT_ENTER="0")


if __name__ == "__main__":
    unittest.main()
