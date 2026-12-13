"""Scrolling back has no limit, and stays quick however far back you are (the user, #26278): the screen held only
the newest 1,000 messages and the wheel silently stopped there, and each redraw rebuilt every row above the view."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import test_ui                  # its in-process screen
from scratch_chat import setUpModule, tearDownModule  # noqa: F401  (a disposable chat, never the live one)
from test_store import StoreFixture
from agi import store


class ReadBeforeTests(StoreFixture):
    def test_the_page_just_older_than_a_message_oldest_first(self):
        for number in range(30):
            store.append_message("user", f"message {number + 1}")
        for indexed in (False, True):           # the journal itself, and its index once the log is big enough
            with mock.patch.object(store, "_INDEX_BYTES", 0 if indexed else 10**12):
                self.assertEqual([m["id"] for m in store.read_before(20, 5)], [15, 16, 17, 18, 19], indexed)
                self.assertEqual([m["id"] for m in store.read_before(3, 10)], [1, 2], indexed)
                self.assertEqual(store.read_before(1, 10), [], indexed)


class OlderHistoryTests(unittest.TestCase):
    def screen(self, count):
        screen = test_ui.SelectionTests.screen(self, *[("user", f"message {n}") for n in range(1, count + 1)])
        def read_store(work, then):             # as the screen's own: an exception goes to `then` too
            try:
                result = work()
            except Exception as error:
                result = error
            then(result)
        screen.read_store = read_store
        return screen

    def test_at_the_top_of_what_it_holds_the_screen_reads_further_back(self):
        screen = self.screen(30)
        for number in range(1, 21):             # as if the newest held were 21-30 of a longer chat
            del screen.by_id[number]
            screen.messages.popleft()
        older = [dict(screen_row, id=n) for n, screen_row in zip(range(11, 21), [screen.by_id[21]] * 10)]
        asked = []

        def read_before(before, limit):
            asked.append(before)
            return older if before == 21 else []
        with mock.patch.object(store, "read_before", read_before):
            screen.scroll = 10**6                # the wheel went past the oldest held
            screen.body_rows(40, 10)
            self.assertEqual(asked, [21])
            self.assertEqual(screen.messages[0]["id"], 11, "the older page is above what was held")
            screen.scroll = 10**6
            screen.body_rows(40, 10)
            screen.scroll = 10**6
            screen.body_rows(40, 10)
            self.assertEqual(asked, [21, 11], "at the chat's start it stops asking")
            self.assertEqual(screen.older, "done")

    def test_who_each_message_is_for_is_worked_out_once(self):
        # the status pass recomputed it for every held message at each read-position change, on the screen's thread
        from agi import admin_view
        screen = self.screen(20)
        for number in range(2, 21):
            screen.by_id[number]["reply_to"] = number - 1
        screen.acks, screen.wakes, screen.cache = {}, {}, {}
        with mock.patch.object(admin_view, "addressed_to_admin", wraps=admin_view.addressed_to_admin) as scan:
            screen.update_marks()
            first = scan.call_count
            screen.update_marks()
            self.assertEqual((first, scan.call_count), (19, 19), "the second pass scans nothing")
            screen.__dict__["mark_names"].pop(5)        # as _forget does for a removed message
            screen.update_marks()
            self.assertEqual(scan.call_count, 20, "a removed message is worked out again")

    def test_a_failed_read_is_tried_again_after_a_pause_not_every_frame(self):
        screen = self.screen(30)
        screen.note = lambda *args, **kwargs: None
        for number in range(1, 11):
            del screen.by_id[number]
            screen.messages.popleft()
        tries = []

        def failing(before, limit):
            tries.append(before)
            raise OSError("the drive went away")
        with mock.patch.object(store, "read_before", failing):
            for _ in range(5):
                screen.scroll = 10**6
                screen.body_rows(40, 10)
            self.assertEqual(len(tries), 1, "one try, then a pause")
            screen.older = 0.0                  # the pause is over
            screen.scroll = 10**6
            screen.body_rows(40, 10)
            self.assertEqual(len(tries), 2)

    def test_the_visible_rows_are_exactly_the_window_at_any_depth(self):
        screen = self.screen(60)
        blocks = [block for _, block in screen.blocks_backward(40, drawing=True)][::-1]
        everything = [row for block in blocks for row in block]
        for scroll in (0, 1, 7, 33, len(everything) - 10):
            screen.scroll = scroll
            shown = screen.body_rows(40, 10)
            end = len(everything) - screen.scroll
            self.assertEqual(shown, everything[max(0, end - 10):end], scroll)


if __name__ == "__main__":
    unittest.main()
