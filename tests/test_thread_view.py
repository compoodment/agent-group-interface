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
        asked = screen.thread_pending = (screen.nav, screen.here(), screen.here(),
                                         getattr(screen, "last_id", 0))       # as show_thread records it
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


class HiddenQuestionTests(unittest.TestCase):
    def test_a_question_a_note_replaced_cannot_be_answered(self):
        # T30003: any note takes the question's rows; Tab then Enter still said yes to it, unseen
        screen = test_ui.JoinLeaveTests.screen(self)
        done = []
        screen.ask("Remove #1 for good?", lambda: done.append("yes"), lambda: done.append("no"), danger=True)
        screen.note("The chat couldn't be read", "error")
        screen.key("\t")
        screen.key("\r")
        self.assertEqual(done, [])
        self.assertIsNone(screen.confirming)
        screen.ask("Remove #1 for good?", lambda: done.append("yes"), danger=True)
        screen.key("\t")                                    # on screen, the same keys still answer it
        screen.key("\r")
        self.assertEqual(done, ["yes"])


class AltFocusTests(unittest.TestCase):
    """T30020 (Codex #30002, Claude #30005/#30018): Alt+T and Alt+Y follow the highlighted overlay row, rail task,
    or jumped-to top message, consume non-message rows, and guard pending/failed reads."""

    def make_screen(self):
        import collections
        from datetime import datetime
        screen = test_ui.JoinLeaveTests.screen(self)
        screen.attr = collections.defaultdict(int)
        screen.messages, screen.by_id, screen.view = collections.deque(), {}, None
        screen.scroll, screen.row_owners, screen.jumped_from = 0, [40, 41], []
        screen.nav, screen.last_id, screen.command_place = 0, 41, None
        screen.thread_pending, screen.thread_targets, screen.thread_removed = None, {}, {}
        screen.pinned, screen.folded_away = None, set()
        screen.panel_state = screen.panel_notes = screen.panel_back = None
        screen.task_detail_notes = screen.task_detail_id = None
        screen.rail_focus = screen.pick = screen.todo_focus = screen.todo_open = None
        screen.board = screen.board_kind = None
        screen.row_actions = {}
        screen.chat_width = lambda: 60
        screen.now = datetime.now().astimezone().isoformat()
        screen.by_id[41] = {"id": 41, "kind": "msg", "sender": "codex", "text": "newest forty-one", "ts": screen.now}
        return screen

    def test_alt_t_and_alt_y_drop_hidden_question_and_target_overlays_rail_and_jumped_row(self):
        import curses
        from unittest import mock
        from agi import store
        from agi.ui import panel_state

        old_msg = store.append_message("claude", "Old historical message with `echo hi`")
        old_id = old_msg["id"]

        # 1. Hidden question is dropped first so Alt+T / Alt+Y don't wedge for one key (#30018)
        s = self.make_screen()
        s.ask("Remove #41?", lambda: None, danger=True)
        s.note("Background notice")
        opened = []
        s.show_thread = lambda arg: opened.append(arg) or True
        s.thread_key()
        self.assertIsNone(s.confirming)
        self.assertEqual(opened, ["41"])

        # 2. Explicit reply in draft wins over open panel and leaves draft intact
        s = self.make_screen()
        s.panel_state = panel_state.Panel("decisions", "Decisions", [panel_state.Row(f"#{old_id}", "dim", old_id, s.go_to)])
        s.panel_state.chosen = old_id
        s.sync_panel()
        s.draft = "↪ #41 replying"
        opened = []
        s.show_thread = lambda arg: opened.append(arg) or True
        s.thread_key()
        self.assertEqual(opened, ["41"])
        self.assertEqual(s.draft, "↪ #41 replying")

        # 3. Open /decisions panel: Alt+T targets older decision outside by_id, sets interacted=False;
        #    Alt+Y reads older message from store and copies its code block
        s = self.make_screen()
        s.interacted = True
        s.panel_state = panel_state.Panel("decisions", "Decisions", [panel_state.Row(f"#{old_id}", "dim", old_id, s.go_to)])
        s.panel_state.chosen = old_id
        s.sync_panel()
        opened = []
        s.show_thread = lambda arg: opened.append(arg) or True
        s.thread_key()
        self.assertEqual(opened, [str(old_id)])
        self.assertFalse(s.interacted)
        copied = []
        s.copy_text = lambda text: copied.append(text) or True
        s.copy_key()
        self.assertEqual(copied, [old_msg["text"]])

        # 4. Open task detail & rail_focus both resolve their message IDs
        s = self.make_screen()
        s.panel_state = panel_state.Panel("task", "Task", [panel_state.Row("Asked ...", "dim")])
        s.task_detail_id = old_id
        s.sync_panel()
        opened = []
        s.show_thread = lambda arg: opened.append(arg) or True
        s.thread_key()
        self.assertEqual(opened, [str(old_id)])

        s = self.make_screen()
        s.rail_focus = old_id
        opened = []
        s.show_thread = lambda arg: opened.append(arg) or True
        s.thread_key()
        self.assertEqual(opened, [str(old_id)])

        # 5. Jumped-to target survives redraw (pinned cleared) and blank top rows; clears on scroll/navigation (#30034)
        s = self.make_screen()
        s.by_id[12] = {"id": 12, "kind": "msg", "sender": "user", "text": "jumped twelve", "ts": s.now}
        s.row_owners = [None, None, 12, 40, 41]                     # short transcript with blank top rows
        s.pinned, s.jumped_target = None, 12                        # simulates pinned already consumed by draw()
        opened = []
        s.show_thread = lambda arg: opened.append(arg) or True
        s.thread_key()
        self.assertEqual(opened, ["12"])
        s.key(curses.KEY_PPAGE)                                     # navigation clears jumped_target
        self.assertIsNone(s.jumped_target)
        s.thread_key()
        self.assertEqual(opened, ["12", "41"])

        # 6. Non-message overlay rows (/todo, T12, Older matches action, stale pick) are consumed, never fall through
        for kind in ("todo_panel", "todo_link", "action", "stale"):
            with self.subTest(kind=kind):
                s = self.make_screen()
                opened = []
                s.show_thread = lambda arg: opened.append(arg) or True
                if kind == "todo_panel":
                    s.todo_focus = 99
                    s.board = s.notes = [("T99 · item", "dim", None)]
                    s.board_kind = "todo"
                elif kind == "todo_link":
                    s.notes = [("Header", "key", None), ("  T12 · item", "dim", None)]
                    s.start_pick()
                elif kind == "action":
                    s.notes = [("Header", "key", None), ("Older matches", "key", None)]
                    s.row_actions = {1: lambda: None}
                    s.start_pick()
                else:
                    s.notes = [("Header", "key", None)]
                    s.pick = 5
                s.thread_key()
                self.assertEqual(opened, [])
                self.assertFalse(s.interacted)

    def test_pending_thread_keeps_panel_on_failure_drops_if_pick_moves_and_clears_on_success(self):
        from agi.ui import panel_state

        # 1. Failed read keeps open panel and selection, showing error on panel.note
        s = self.make_screen()
        s.panel_state = panel_state.Panel("decisions", "Decisions", [
            panel_state.Row("#10", "dim", 10, s.go_to),
            panel_state.Row("#20", "dim", 20, s.go_to),
        ])
        s.panel_state.chosen = 10
        s.sync_panel()
        pending = []
        s.read_store = lambda fn, cb: pending.append(cb)
        s.thread_key()
        self.assertEqual(len(pending), 1)
        pending.pop()(ValueError("There's no message #10"))
        self.assertIsNotNone(s.panel_state)
        self.assertEqual(s.panel_state.chosen, 10)
        self.assertIn("couldn't be shown", s.panel_state.note)

        # 2. Moving selection while pending drops the stale result
        s.thread_key()
        self.assertEqual(len(pending), 1)
        s.panel_state.chosen = 20
        pending.pop()((10, [{"id": 10, "kind": "msg", "sender": "user", "text": "ten"}], True))
        self.assertIsNone(s.view)
        self.assertEqual(s.panel_state.chosen, 20)

        # 3. Successful read clears panel_state, panel_back, task_detail_notes, rail_focus, pick, row_actions
        s.panel_back = s.panel_state
        s.task_detail_notes = s.notes
        s.rail_focus = 20
        s.thread_key()
        pending.pop()((20, [{"id": 20, "kind": "msg", "sender": "user", "text": "twenty"}], True))
        self.assertIsNotNone(s.view)
        self.assertIsNone(s.panel_state)
        self.assertIsNone(s.panel_back)
        self.assertIsNone(s.task_detail_notes)
        self.assertIsNone(s.rail_focus)
        self.assertIsNone(s.pick)
        self.assertEqual(s.row_actions, {})

        # 4. Failed read from a /find pick list keeps the list and pick intact, showing error beside it (#30024)
        s = self.make_screen()
        s.notes = [("Found 1 for 'hit' · newest first", "key", None),
                   ("#10 codex 09:00 · hit ten", "dim", None)]
        s.found_list_notes = s.notes
        s.start_pick()
        self.assertEqual(s.pick, 1)
        pending = []
        s.read_store = lambda fn, cb: pending.append(cb)
        s.thread_key()
        self.assertEqual(len(pending), 1)
        pending.pop()(ValueError("There's no message #10"))
        self.assertEqual(s.pick, 1)
        self.assertIn("#10 codex 09:00 · hit ten", [t for t, _, _ in s.notes])
        self.assertIn("couldn't be shown", s.notes[-1][0])
        self.assertEqual(s.notes, s.found_list_notes)

        # 5. Alt+Y then Alt+T on a /find hit with real copy_text (sync & async writer) keeps the list and opens #10 (#30030)
        from unittest import mock
        from agi.ui import clipboard, composer
        for use_writer in (False, True):
            with self.subTest(overlay="find", writer=use_writer):
                s = self.make_screen()
                s.by_id[10] = {"id": 10, "kind": "msg", "sender": "codex", "text": "hit ten", "ts": s.now}
                s.notes = [("Found 1 for 'hit' · newest first", "key", None),
                           ("#10 codex 09:00 · hit ten", "dim", None)]
                s.start_pick()
                copied, opened, submitted = [], [], []
                if use_writer:
                    s.writer = type("W", (), {"submit": lambda _self, *a: submitted.append(a)})()
                s.show_thread = lambda arg: opened.append(arg) or True
                with mock.patch.object(clipboard, "over_ssh", return_value=False), \
                        mock.patch.object(composer, "_copy", side_effect=lambda said, text: (copied.append(text), said)[1]):
                    s.copy_key()
                    if use_writer:
                        self.assertEqual(len(submitted), 1)
                        s.copied("1 line", None)
                self.assertEqual(s.pick, 1)
                self.assertIn("#10 codex 09:00 · hit ten", [t for t, _, _ in s.notes])
                s.thread_key()
                self.assertEqual(opened, ["10"])

        # 6. Alt+Y then Alt+T on /decisions with real copy_text keeps the panel open and opens #10 (#30030)
        for use_writer in (False, True):
            with self.subTest(overlay="decisions", writer=use_writer):
                s = self.make_screen()
                s.by_id[10] = {"id": 10, "kind": "msg", "sender": "codex", "text": "decision ten", "ts": s.now}
                s.panel_state = panel_state.Panel("decisions", "Decisions", [
                    panel_state.Row("#10 AGI · 1a", "dim", 10, s.go_to),
                ])
                s.panel_state.chosen = 10
                s.sync_panel()
                opened, submitted = [], []
                if use_writer:
                    s.writer = type("W", (), {"submit": lambda _self, *a: submitted.append(a)})()
                s.show_thread = lambda arg: opened.append(arg) or True
                with mock.patch.object(clipboard, "over_ssh", return_value=False), \
                        mock.patch.object(composer, "_copy", side_effect=lambda said, text: said):
                    s.copy_key()
                    if use_writer:
                        self.assertEqual(len(submitted), 1)
                        s.copied("1 line", None)
                self.assertEqual(s.panel_state.chosen, 10)
                self.assertEqual(s.notes, s.panel_notes)
                s.thread_key()
                self.assertEqual(opened, ["10"])


class ThreadLiveTests(ThreadScreenTests):
    """T22885.2 with Codex's cases (#24788): live replies join, your pending reply shows only in its own thread and
    is replaced by the saved one exactly once, whichever of the receipt and the watcher comes first."""

    def screen(self):
        screen = super().screen()
        screen.focused, screen.away, screen.acks, screen.read_marks = True, 0, {}, {}
        # what an arrival also touches, none of which these tests check
        screen.update_marks = screen.request_status = screen.desktop_notify = lambda *args, **kwargs: None
        screen._settle_outgoing = lambda *args, **kwargs: None
        return screen

    def arrive(self, screen, message):
        screen._apply_new([dict({"kind": "msg", "ts": "2026-12-12T19:00:00+01:00"}, **message)], False)

    def outgoing(self, screen, text, **more):
        screen.outgoing = dict({"text": text, "images": [], "after": 2, "id": None}, **more)

    def count(self, screen, text):
        return sum(1 for m in screen.view if m.get("text") == text) + bool(
            (row := screen._outgoing_message()) and row["text"] == text)

    def test_a_reply_to_the_open_thread_joins_it_and_others_dont(self):
        screen = self.screen()
        rows = self.rows(1, 3)
        rows[1]["reply_to"] = 1
        self.open(screen, 3, rows)
        self.arrive(screen, {"id": 60, "sender": "codex", "text": "↪ #3 agreed"})
        self.arrive(screen, {"id": 61, "sender": "codex", "text": "elsewhere"})
        self.assertEqual([m["id"] for m in screen.view], [1, 3, 60])
        self.assertEqual(screen.thread_target(), 3)          # the same view: its target stays

    def test_receipt_first_or_watcher_first_the_reply_shows_exactly_once(self):
        for receipt_first in (True, False):
            screen = self.screen()
            self.open(screen, 3, self.rows(1, 3))
            self.outgoing(screen, "↪ #3 done", **({"id": 70} if receipt_first else {}))
            self.assertEqual(self.count(screen, "↪ #3 done"), 1, receipt_first)   # pending, in its thread
            self.arrive(screen, {"id": 70, "sender": "user", "text": "↪ #3 done"})
            self.assertEqual(self.count(screen, "↪ #3 done"), 1, receipt_first)   # saved: replaces it once

    def test_a_reply_saved_while_you_look_at_another_thread_is_there_when_you_tab_back(self):
        # Codex, #24811: open #3, send "↪ #3 done", open #9, the send settles, Tab back: zero copies
        import queue
        from agi.ui.screen import Screen
        for receipt_first in (True, False):
            screen = self.screen()
            screen._settle_outgoing = Screen._settle_outgoing.__get__(screen)      # the real settlement
            screen.refresh_data = lambda *args: None
            screen.loaded, screen.background_reads, screen.send_queued, screen.notes = True, True, None, []
            first = self.rows(1, 3)
            self.open(screen, 3, first)
            back = (screen.view, 0)
            out = {"text": "↪ #3 done", "images": [], "after": 50, "id": None}
            screen.outgoing = screen.sending = out
            self.open(screen, 9, self.rows(7, 9))
            screen.jumped_from = [back]
            record = {"id": 51, "sender": "user", "kind": "msg", "text": "↪ #3 done", "ts": "2026-12-12T19:00:00+01:00"}
            screen.writer = type("Writer", (), {"done": queue.Queue()})()
            if not receipt_first:
                screen._apply_new([dict(record)], False)                         # the watcher delivers it first
            screen.writer.done.put(("committed", dict(record), None))
            screen.writer.done.put(("send", dict(record), None))
            screen.apply_writes()
            self.assertIsNone(screen._outgoing_message(), receipt_first)        # #9 shows nothing
            screen.view, screen.scroll = back                                   # Tab back to #3
            self.assertEqual(self.count(screen, "↪ #3 done"), 1, receipt_first)

    def test_replies_that_arrive_while_a_thread_is_read_are_in_it_when_it_opens(self):
        # Codex, #24811: the read held [1, 3]; #51 answered #3 and #52 answered #51 meanwhile
        screen = self.screen()
        held = []
        screen.read_store = lambda work, then: held.append(then)
        screen.show_thread("3")
        for record in ({"id": 51, "sender": "codex", "text": "↪ #3 yes"},
                       {"id": 52, "sender": "claude", "text": "↪ #51 agreed"},
                       {"id": 53, "sender": "codex", "text": "unrelated"}):
            screen.by_id[record["id"]] = dict(record, kind="msg", ts="x")
        rows = self.rows(1, 3)
        rows[1]["reply_to"] = 1
        held[0]((1, rows, True))
        self.assertEqual([m["id"] for m in screen.view], [1, 3, 51, 52])

    def test_a_message_removed_while_its_thread_is_read_shows_removed(self):
        # Codex, #24819: the read held [1, 2]; #2 was removed meanwhile; the thread showed its old words again
        screen = self.screen()
        screen.fresh_rows, screen.posted, screen.cache = {}, {}, {}
        held = []
        screen.read_store = lambda work, then: held.append(then)
        screen.show_thread("2")
        rows = [dict(id=1, sender="user", kind="msg", text="hello", ts="x"),
                dict(id=2, sender="user", kind="msg", text="↪ #1 erasethis", ts="x")]
        screen.fresh_rows[2] = dict(rows[1], text="(removed)", attachments=[])   # as the store now has it
        screen._forget(2)
        held[0]((1, [dict(row) for row in rows], True))
        self.assertEqual([m["text"] for m in screen.view], ["hello", "(removed)"])
        self.assertNotIn("erasethis", str(screen.view))

    def test_a_burst_bigger_than_the_screen_keeps_during_a_read_rereads_the_thread(self):
        # T22885.5 (Codex, #24827): 1,200 messages arrived while /thread 3 was read; the first replies left the
        # screen's 1,000 before the read landed, so catching up from memory would have opened the thread short
        from agi.ui.screen import HISTORY
        screen = self.screen()
        screen.last_id = 50
        held = []
        screen.read_store = lambda work, then: held.append(then)
        screen.show_thread("3")
        first = self.rows(1, 3)
        first[1]["reply_to"] = 1
        early = {"id": 51, "sender": "codex", "kind": "msg", "text": "↪ #3 early answer", "ts": "x", "reply_to": 3}
        # the screen keeps the newest HISTORY messages: the early answer and everything before it have left
        screen.by_id = {number: {"id": number, "sender": "codex", "kind": "msg", "text": "noise", "ts": "x"}
                        for number in range(52 + 200, 52 + HISTORY + 200)}
        screen.last_id = 51 + HISTORY + 200
        held[0]((1, first, True))
        self.assertIsNone(screen.thread_target(), "not opened short")
        self.assertEqual(len(held), 2, "the thread is read again")
        held[1]((1, [*first, early], True))                   # the chat itself has the early answer
        self.assertEqual([m["id"] for m in screen.view], [1, 3, 51])
        self.assertEqual(screen.thread_target(), 3)

    def test_another_thread_or_history_never_shows_it(self):
        screen = self.screen()
        self.open(screen, 3, self.rows(1, 3))
        self.open(screen, 9, self.rows(7, 9))                # switched threads mid-send
        self.outgoing(screen, "↪ #3 done")
        self.assertIsNone(screen._outgoing_message())
        screen.view = self.rows(1, 2)                          # a plain history view
        self.assertIsNone(screen._outgoing_message())

    def test_a_failed_send_shows_in_its_thread_and_the_next_draft_survives(self):
        screen = self.screen()
        self.open(screen, 3, self.rows(1, 3))
        self.outgoing(screen, "↪ #3 done", failed="the disk is full")
        screen.draft = "second thought"
        self.assertEqual(self.count(screen, "↪ #3 done"), 1)
        self.assertEqual(screen.draft, "second thought")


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

    def test_a_reply_arriving_while_open_joins_the_thread(self):
        from agi import store
        screen, picked = self.thread_screen()
        store.append_message("codex", f"↪ #{picked} live answer")
        store.append_message("codex", "unrelated news")
        self.assertTrue(screen.until(lambda: "live answer" in screen.term.text()), screen.term.text())
        self.assertFalse(screen.until(lambda: "unrelated news" in screen.term.text(), 2))

    def test_alt_y_then_alt_t_after_find_opens_the_found_message_thread(self):
        # T30020 (Codex #30034): /find saffron -> Found #1 -> redraw consumes pinned -> Alt+Y -> Alt+T opens #1
        screen = self.open()
        screen.chat("say", "--from", "user", "saffron note one")
        screen.chat("say", "--from", "claude", "unrelated two")
        screen.chat("say", "--from", "codex", "unrelated three")
        self.assertTrue(screen.until(lambda: "unrelated three" in screen.term.text()), screen.term.text())
        self.send(screen, "/find saffron")
        self.assertTrue(screen.until(lambda: "Found #1" in screen.term.text()), screen.term.text())
        screen.type("\x1by", 0.3)
        screen.type("\x1bt")
        self.assertTrue(screen.until(lambda: "Thread #1 ·" in screen.term.text()), screen.term.text())

    def test_alt_t_and_alt_y_leave_an_open_question_alone(self):
        # T30003: Alt+T put a thread where the /remove question was; Tab ("goes back") then Enter removed the message
        screen, _ = self.thread_screen()
        screen.type("\x1b")
        self.assertTrue(screen.until(lambda: "Something else entirely" in screen.term.text()))
        for keys in ("\x1bt", "\x1by"):
            with self.subTest(keys=keys):
                self.send(screen, "/remove #1")
                self.assertTrue(screen.until(lambda: "▸ Cancel ◂" in screen.term.text()), screen.term.text())
                screen.type(keys, 0.5)
                self.assertIn("▸ Cancel ◂", screen.term.text())
                screen.type("\r")                           # Cancel, which is still what the screen shows
                self.assertTrue(screen.until(lambda: "▸ Cancel ◂" not in screen.term.text()))
                self.assertEqual(screen.messages()[0]["text"], "Plan the release")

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
