"""Thread Focus (agi/ui/thread_view.py; T22885, settled in #22863): one conversation on its own, without moving the
chat's read marker, and plain messages answering the message it was opened on."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_ui                  # its in-process screen (test_ui.ChipTests.screen), shared by the screen tests
from scratch_chat import setUpModule, tearDownModule  # noqa: F401  (a disposable chat, never the live one)
from agi.ui import thread_view


def journal(*rows):
    """A fake read over (id, sender, text, reply_to) rows."""
    messages = [dict(id=i, sender=s, kind="msg", text=t, ts="2026-12-12T10:00:00+01:00", **({"reply_to": r} if r else {}))
                for i, s, t, r in rows]

    def read(after, limit=None):
        found = [m for m in messages if m["id"] > after]
        return found[:limit] if limit else found
    return read


class ThreadTests(unittest.TestCase):
    def test_a_thread_is_its_root_and_every_reply_that_leads_back_to_it_in_time_order(self):
        read = journal((1, "user", "Plan the release", None), (2, "codex", "Unrelated", None),
                       (3, "claude", "↪ #1 I'll draft it", None), (4, "codex", "Fine", 3),
                       (5, "user", "↪ #2 not this one", None), (6, "user", "↪ #4 thanks", None))
        for picked in (1, 3, 4, 6):          # from anywhere in it, the same thread
            root, shown, complete = thread_view.thread(picked, read)
            self.assertTrue(complete)
            self.assertEqual((root, [m["id"] for m in shown]), (1, [1, 3, 4, 6]), picked)

    def test_a_reply_to_a_message_thats_gone_starts_the_thread_where_the_chain_breaks(self):
        read = journal((5, "claude", "↪ #2 answering a removed message", None), (6, "user", "ok", 5))
        root, _, complete = thread_view.thread(6, read)
        self.assertEqual((root, complete), (5, False))           # and it says its start isn't in the log

    def test_a_long_chain_reaches_its_real_root(self):
        # Codex, #24775: opened at #204 of a 204-message chain it used to start at #4, silently
        rows = [(1, "user", "start", None)] + [(n, "codex", f"↪ #{n - 1} next", None) for n in range(2, 205)]
        root, shown, complete = thread_view.thread(204, journal(*rows))
        self.assertEqual((root, len(shown), complete), (1, 204, True))

    def test_no_such_message_is_a_plain_refusal(self):
        with self.assertRaisesRegex(ValueError, "There's no message #9"):
            thread_view.thread(9, journal((1, "user", "hi", None)))


class ThreadScreenTests(unittest.TestCase):
    def screen(self):
        import curses
        screen = test_ui.SelectionTests.screen(self, ("user", "one"), ("codex", "two"))

        def no_more_keys(*args):             # a bare Esc: nothing follows it, as from a real terminal
            raise curses.error("no input")
        screen.win.get_wch = screen.win.getch = no_more_keys
        screen.win.nodelay = screen.win.timeout = lambda *args: None
        screen.seen, screen.last_id = 0, 50
        screen.jumped_from, screen.thread_targets = [], {}
        return screen

    def rows(self, *ids):
        return [dict(id=i, sender="user", kind="msg", text=f"m{i}", ts="x") for i in ids]

    def open(self, screen, picked, rows):
        screen.nav += 1
        asked = screen.thread_pending = (screen.nav, screen.here(), screen.here())   # as show_thread records it
        screen.thread_read(picked, asked, (rows[0]["id"], rows, True))

    def test_reading_a_thread_never_moves_the_read_marker_even_through_esc(self):
        # Codex, #24775: Esc counted as interaction and went to the latest, so seen jumped to 50
        screen = self.screen()
        self.open(screen, 3, self.rows(1, 3))
        self.assertEqual(screen.thread_target(), 3)
        screen.interacted = True             # as a real key press sets it before Esc runs
        screen.escape()
        screen.capture_seen()
        self.assertEqual(screen.seen, 0)
        self.assertIsNone(screen.thread_target())

    def test_esc_or_tab_while_a_thread_is_read_cancels_it_through_the_real_keys(self):
        # Codex, #24777: at the live bottom neither key changed nav or here(), so the late read reopened the thread
        # and Esc marked everything read. Driven through handle_pending, as a real key press is.
        for key in ("\x1b", "\t"):
            screen = self.screen()
            held = []
            screen.read_store = lambda work, then, held=held: held.append(then)   # the read comes back later
            screen.show_thread("3")
            screen.pending, screen.pasting, screen.esc_at = [key], None, 0
            screen.handle_pending()
            screen.capture_seen()
            held[0]((1, self.rows(1, 3), True))                                   # now it arrives
            self.assertIsNone(screen.view, repr(key))
            self.assertIsNone(screen.thread_target(), repr(key))
            self.assertEqual((screen.seen, screen.jumped_from), (0, []), repr(key))

    def test_a_failed_thread_leaves_no_return_point_so_esc_cant_lead_back_into_another(self):
        # Codex, #24780: /thread 1 then /thread 99 (missing), Esc, "in general" went out as a reply to #1
        screen = self.screen()
        first = self.rows(1)
        self.open(screen, 1, first)
        depth = len(screen.jumped_from)
        held = []
        screen.read_store = lambda work, then: held.append(then)
        screen.show_thread("99")
        held[0](ValueError("There's no message #99"))
        self.assertEqual(len(screen.jumped_from), depth)          # nothing added for the failed one
        self.assertIsNone(screen.thread_pending)
        self.assertIs(screen.view, first)                         # still in #1's thread, as before the failed one

    def test_a_read_that_lands_after_you_scrolled_is_settled_not_left_pending(self):
        # Codex, #24780: scrolling during the read left thread_pending set, so the next Tab cancelled a finished read
        screen = self.screen()
        held = []
        screen.read_store = lambda work, then: held.append(then)
        screen.show_thread("3")
        screen.scroll, screen.row_owners = 4, [2]                  # you scrolled meanwhile
        held[0]((1, self.rows(1, 3), True))
        self.assertIsNone(screen.thread_pending)
        self.assertIsNone(screen.thread_target())                 # not opened: you'd moved on
        self.assertEqual(screen.jumped_from, [])
        self.assertFalse(screen.cancel_thread())                  # Tab now does its usual job

    def test_the_hint_row_names_the_thread_while_you_type(self):
        screen = self.screen()
        self.open(screen, 3, self.rows(1, 3))
        hint = screen.jump_hint(90)
        self.assertIn("answering #3", "".join(part for part, *_ in hint) if isinstance(hint, list) else str(hint))

    def test_tab_back_to_an_earlier_thread_answers_that_thread_again(self):
        screen = self.screen()
        first = self.rows(1, 3)
        self.open(screen, 3, first)
        self.open(screen, 9, self.rows(7, 9))
        self.assertEqual(screen.thread_target(), 9)
        screen.go_back()
        self.assertIs(screen.view, first)
        self.assertEqual(screen.thread_target(), 3)
        self.assertIn("answers #3", screen.notes[-1][0])


class ThreadPtyTests(test_ui.ScreenCase):
    """One fresh screen per send: in a thread the outgoing row is hidden, so a second send typed straight after
    could meet "still saving your last message" and look like a lost Enter (Codex, #24785)."""

    def thread_screen(self):
        import importlib
        import os
        from unittest import mock
        from agi import store
        environment = mock.patch.dict(os.environ, AGI_DATA=self.data)   # write into this test's own chat
        environment.start()
        self.addCleanup(importlib.reload, store)
        self.addCleanup(environment.stop)
        importlib.reload(store)
        first = store.append_message("user", "Plan the release")
        store.append_message("codex", "Something else entirely")
        reply = store.append_message("claude", f"↪ #{first['id']} I'll draft it")
        screen = self.open()
        self.assertTrue(screen.until(lambda: "I'll draft it" in screen.term.text()))
        screen.type(f"/thread {reply['id']}\r")
        self.assertTrue(screen.until(lambda: f"Thread #{first['id']}" in screen.term.text()), screen.term.text())
        return screen, reply["id"]

    def send(self, screen, text):
        """Type it, see it in the box, then Enter: "/" opens the menu first, so Enter waits for the text."""
        screen.type(text)
        self.assertTrue(screen.until(lambda: text.strip()[-6:] in screen.term.text()), screen.term.text())
        screen.type("\r")

    def test_a_thread_shows_one_conversation_and_esc_goes_back(self):
        screen, _ = self.thread_screen()
        self.assertNotIn("Something else entirely", screen.term.text())    # only the conversation
        screen.type("\x1b")
        self.assertTrue(screen.until(lambda: "Something else entirely" in screen.term.text()))

    def test_a_plain_message_answers_the_thread(self):
        screen, picked = self.thread_screen()
        self.send(screen, "thanks")
        self.assertTrue(screen.until(lambda: screen.messages()[-1]["text"] == f"↪ #{picked} thanks"),
                        [m["text"] for m in screen.messages()])

    def test_only_spaces_send_nothing(self):
        screen, _ = self.thread_screen()
        before = len(screen.messages())
        screen.type("   \r")
        self.assertFalse(screen.until(lambda: len(screen.messages()) > before, 2))   # nothing reaches the chat

    def test_an_escaped_slash_still_answers_the_thread(self):
        screen, picked = self.thread_screen()
        self.send(screen, "//literal")
        self.assertTrue(screen.until(lambda: screen.messages()[-1]["text"] == f"↪ #{picked} /literal"),
                        [m["text"] for m in screen.messages()])

    def test_an_arrow_alone_is_no_reply_and_still_answers_the_thread(self):
        screen, picked = self.thread_screen()
        self.send(screen, "↪ this is text")
        self.assertTrue(screen.until(lambda: screen.messages()[-1]["text"] == f"↪ #{picked} ↪ this is text"),
                        [m["text"] for m in screen.messages()])

if __name__ == "__main__":
    unittest.main()
