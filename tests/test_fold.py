"""Folding routine task and to-do lines (T22885, settled in #22863): two or more in a row become one row,
"▸ N task and to-do updates", that a click opens; yours, anything addressed to you, errors and messages stay."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))
import test_ui  # noqa: E402

setUpModule, tearDownModule = test_ui.setUpModule, test_ui.tearDownModule   # a scratch chat with the agents in it


class FoldTests(unittest.TestCase):
    EVENT = {"actor": "codex", "id": 1, "revision": 3, "changes": {"next_action": "Check it"}}

    def screen(self):
        screen = test_ui.SelectionTests.screen(self, ("user", "Plan the release"), width=60)
        screen.unfolded = set()
        screen.addressed_to_me = lambda message: "@user" in message.get("text", "")
        screen.body_height, screen.hint_shown, screen.pinned = 20, True, None
        screen.note = lambda *args, **kwargs: None
        return screen

    def add(self, screen, kind, sender="system", text="", **more):
        number = max(screen.by_id) + 1
        ts = screen.by_id[max(screen.by_id)]["ts"]
        screen._add(dict({"id": number, "ts": ts, "sender": sender, "kind": kind, "text": text or f"line {number}"},
                         **more))
        return number

    def todo(self, screen, text="To-do updated · Something"):
        return self.add(screen, "system", text=text, todo_event=self.EVENT)

    def shown(self, screen):
        rows = []
        for message, block in screen.blocks_backward(60):
            rows[:0] = ["".join(text for text, _ in segments) for segments, _, _ in block]
        return "\n".join(rows)

    def test_routine_lines_in_a_row_fold_into_one_row(self):
        screen = self.screen()
        self.todo(screen)
        self.add(screen, "system", text="codex joined task #1", task_helper={"agent": "codex", "task": 1})
        self.todo(screen, "To-do updated · Last")
        text = self.shown(screen)
        self.assertIn("▸ 3 task and to-do updates", text)
        self.assertNotIn("· Last", text)
        self.assertIn("Plan the release", text)

    def test_one_routine_line_alone_is_not_folded(self):
        screen = self.screen()
        self.todo(screen)
        self.assertNotIn("▸", self.shown(screen))
        self.assertIn("· Something", self.shown(screen))

    def test_messages_errors_yours_and_lines_for_you_break_a_fold(self):
        for breaker in (dict(kind="msg", sender="codex", text="a real message"),
                        dict(kind="system", text="OpenCode could not complete its wake"),     # an error line
                        dict(kind="claim", sender="user", text="docs/notes.md"),              # yours
                        dict(kind="system", text="@user T5 is ready", todo_event=FoldTests.EVENT)):   # for you
            screen = self.screen()
            self.todo(screen)
            self.add(screen, **breaker)
            self.todo(screen)
            self.assertNotIn("▸", self.shown(screen), breaker)

    def test_the_new_line_ends_a_run(self):
        screen = self.screen()
        first = self.todo(screen)
        self.todo(screen)
        screen.new_after = first
        self.assertNotIn("▸", self.shown(screen))

    def test_a_click_opens_it_and_it_stays_open_as_more_arrive(self):
        screen = self.screen()
        key = self.todo(screen)
        self.todo(screen, "To-do added · Second")
        screen.toggle_fold(key)
        text = self.shown(screen)
        self.assertIn("hide these 2 updates", text)
        self.assertIn("· Second", text)
        self.todo(screen, "To-do added · Third")        # the run grows; its key is its oldest line, so it stays open
        self.assertIn("hide these 3 updates", self.shown(screen))
        screen.toggle_fold(key)
        self.assertIn("▸ 3 task and to-do updates", self.shown(screen))

    def test_a_jump_to_a_folded_line_opens_its_fold(self):
        screen = self.screen()
        self.todo(screen)
        hidden = self.todo(screen, "To-do added · The one")
        self.todo(screen)
        screen.jump_to(hidden)
        self.assertIn("· The one", self.shown(screen))

    def test_views_never_fold(self):
        screen = self.screen()
        self.todo(screen)
        self.todo(screen, "To-do added · Shown in find")
        screen.view = list(screen.messages)
        self.assertIn("· Shown in find", self.shown(screen))


class FoldReviewTests(FoldTests):
    """Codex's cases from #24860, through the real drawing, selection and click paths."""

    def screen(self):
        screen = super().screen()
        if self._testMethodName != "test_messages_errors_yours_and_lines_for_you_break_a_fold":
            del screen.addressed_to_me                  # the real rule, except where the case needs a stand-in
        screen.writer = None
        return screen

    def draw(self, screen, height=20):
        screen.rows_top = 0
        screen.shown_rows = screen.body_rows(60, height)
        return ["".join(text for text, _ in segments) for segments, _, _ in screen.shown_rows]

    def arrive(self, screen):
        screen.last_id = max(screen.by_id)
        screen.focused = True
        screen.update_marks = screen.request_status = lambda: None
        screen._show_new([dict(screen.messages[-1], id=screen.last_id + 1, text="To-do updated · Late")], {}, False)

    def test_a_selection_ending_on_a_line_keeps_it_when_a_fold_would_hide_it(self):
        screen = self.screen()
        self.todo(screen, "To-do updated · First")
        rows = self.draw(screen)
        start = next(n for n, text in enumerate(rows) if "Plan the release" in text)
        screen.selection = screen.spot(start, 0), screen.spot(len(rows) - 1, 59)
        text = screen.selected_text()
        self.assertIn("First", text)
        self.arrive(screen)                             # a second update: the pair would fold
        self.draw(screen)
        self.assertEqual(screen.selected_text(), text)

    def test_the_triangles_are_part_of_the_link(self):
        screen = self.screen()
        self.todo(screen)
        self.todo(screen)
        rows = self.draw(screen)
        line = next(n for n, text in enumerate(rows) if "▸" in text)
        self.assertTrue(screen.clicked(line, rows[line].index("▸")))
        rows = self.draw(screen)
        line = next(n for n, text in enumerate(rows) if "▾" in text)
        self.assertTrue(screen.clicked(line, rows[line].index("▾")))
        self.assertIn("▸ 2 task and to-do updates", "\n".join(self.draw(screen)))

    def test_finding_runs_wraps_no_hidden_text(self):
        screen = self.screen()
        for number in range(300):
            self.todo(screen, f"To-do updated · {number}")
        screen.cache.clear()
        self.draw(screen)
        self.assertLess(len(screen.cache), 20)          # was every message (Codex, #24860)


class FoldKeyReviewTests(unittest.TestCase):
    """Codex's cases from #24865: a folded row stays folded under a press, and the keys skip what it hides."""

    def setUp(self):
        import collections
        self.fold_tests = FoldReviewTests("test_the_triangles_are_part_of_the_link")
        screen = self.screen = self.fold_tests.screen()
        screen.draft, screen.mouse_events = "", collections.deque()
        self.copied, self.opened = [], []
        screen.copy_text = lambda text: self.copied.append(text) or True
        screen.show_thread = self.opened.append

    def fold(self):
        self.fold_tests.todo(self.screen, "To-do updated · First")
        self.fold_tests.todo(self.screen, "To-do updated · Second")
        return self.fold_tests.draw(self.screen)

    def test_press_redraw_release_on_a_folded_row_opens_it_once(self):
        import curses
        rows = self.fold()
        line = next(n for n, row in enumerate(rows) if "▸" in row)
        for buttons in (curses.BUTTON1_PRESSED, curses.BUTTON1_RELEASED):
            self.screen.mouse_events.append((0, 3, line, 0, buttons))
            self.screen.pointer()
            rows = self.fold_tests.draw(self.screen)
        self.assertIn("hide these 2", "\n".join(rows))

    def test_a_drag_ending_on_a_folded_row_copies_none_of_what_it_hides(self):
        rows = self.fold()
        start = next(n for n, row in enumerate(rows) if "Plan the release" in row)
        self.screen.selection = self.screen.spot(start, 0), self.screen.spot(len(rows) - 1, 59)
        self.assertEqual(self.screen.selected_text(), "Plan the release")

    def test_the_keys_act_on_the_newest_line_you_can_see(self):
        self.fold()
        self.screen.alt_keys()["y"]()
        self.screen.alt_keys()["t"]()
        self.assertEqual((self.copied, self.opened), (["Plan the release"], ["1"]))

    def test_alt_y_copies_exactly_what_the_copy_button_does(self):
        from agi.ui.render import CodeCopy
        self.fold_tests.add(self.screen, "msg", "codex", 'Demo\n```python\nprint("```")\nprint(2)\n```')
        self.fold_tests.draw(self.screen)
        shown = [row.code for row, _, _ in self.screen.shown_rows if isinstance(row, CodeCopy)]
        self.assertEqual(shown, ['print("```")\nprint(2)'])
        self.screen.alt_keys()["y"]()
        self.assertEqual(self.copied, shown)


class FoldArrivalTests(FoldKeyReviewTests):
    """Codex, #24875: a press or selection on a visible line, then an update arriving before the next draw."""

    def gesture_then_arrival(self, mode):
        import curses
        screen = self.screen
        self.fold_tests.todo(screen, "To-do updated · First")
        if mode == "folded":
            self.fold_tests.todo(screen, "To-do updated · Second")
        rows = self.fold_tests.draw(screen)
        last = len(rows) - 1
        if mode == "selection":
            start = next(n for n, row in enumerate(rows) if "Plan the release" in row)
            screen.selection = screen.spot(start, 0), screen.spot(last, 59)
        else:
            screen.mouse_events.append((0, 3, last, 0, curses.BUTTON1_PRESSED))
            screen.pointer()
        self.fold_tests.arrive(screen)                 # no draw in between
        return "\n".join(self.fold_tests.draw(screen))

    def test_a_pressed_line_stays_when_an_update_arrives(self):
        self.assertIn("· First", self.gesture_then_arrival("press"))

    def test_a_selected_line_stays_and_copies_when_an_update_arrives(self):
        self.assertIn("· First", self.gesture_then_arrival("selection"))
        self.assertEqual(self.screen.selected_text(), "Plan the release\n\nT1 changed · First")

    def test_a_row_already_folded_stays_folded_under_a_press(self):
        self.assertIn("▸ 3 task and to-do updates", self.gesture_then_arrival("folded"))


class OneKeyTests(unittest.TestCase):
    """Alt+T and Alt+Y act on the message you're answering, else the newest on screen (#22863)."""

    def screen(self):
        screen = test_ui.SelectionTests.screen(self, ("codex", "Run this:\n```sh\nmake check\n```"),
                                               ("claude", "Two blocks\n```\na\n```\n```\nb\n```"), width=60)
        screen.notes, screen.row_owners, screen.draft = [], [1, 2, 2], ""
        screen.note = lambda text, *args, **kwargs: screen.notes.append(text)
        screen.copied_text = []
        screen.copy_text = lambda text: screen.copied_text.append(text) or True
        screen.opened = []
        screen.show_thread = lambda number: screen.opened.append(number) or True
        return screen

    def test_alt_y_copies_the_one_code_block_of_the_message_you_answer(self):
        screen = self.screen()
        screen.draft = "/reply #1\nok"
        screen.alt_keys()["y"]()
        self.assertEqual(screen.copied_text, ["make check"])
        self.assertIn("its code block", screen.notes[-1])

    def test_alt_y_copies_the_whole_newest_message_when_it_has_several_blocks(self):
        screen = self.screen()
        screen.alt_keys()["y"]()
        self.assertEqual(screen.copied_text, ["Two blocks\n```\na\n```\n```\nb\n```"])
        self.assertIn("the message", screen.notes[-1])

    def test_alt_t_opens_the_thread_of_the_message_you_answer_or_the_newest(self):
        screen = self.screen()
        screen.draft = "↪ #1 thanks"
        screen.alt_keys()["t"]()
        screen.draft = ""
        screen.alt_keys()["t"]()
        self.assertEqual(screen.opened, ["1", "2"])


if __name__ == "__main__":
    unittest.main()
