"""The review rota (T23684): one notice per half-hour window, never a backlog (#23447, #23448)."""

import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import membership, review_rota, store

ROTA = json.dumps([{"agent": "claude", "job": "compare a recent request with what shipped"},
                   {"agent": "codex", "job": "check a finished change against its code and tests"}])
START = 1_800_000_000 - 1_800_000_000 % review_rota.WINDOW      # a window boundary; even, so claude leads


class ReviewRotaTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH")))
        self.addCleanup(importlib.reload, store)
        self.enterContext(patch.dict(os.environ, AGI_DATA=directory, AGI_REVIEW_ROTA=ROTA))
        importlib.reload(store)
        store.append_message(store.USER, "a request")
        review_rota._last_check = None
        self.addCleanup(setattr, review_rota, "_last_check", None)
        self.enterContext(patch.object(store, "get_presence", lambda: {}))
        self.joined = {"claude": True, "codex": True}
        self.enterContext(patch.object(membership, "status", lambda agent: {
            "joined": self.joined[agent], "reachable": self.joined[agent],
            "delivery_paused": membership.delivery_settings(agent)["delivery_paused"]}))
        self.enterContext(patch.object(store, "_guard_state",
                                       lambda messages, now=None, **kw: ({"blocked": False},)))

    def shifts(self):
        return [m for m in store.read_messages() if "review_shift" in m]

    def awake(self, window_start, offset=10):
        """A dispatcher that was running just before the window began, then checks inside it."""
        review_rota.dispatch(window_start - 30)
        return review_rota.dispatch(window_start + offset)

    def test_off_unless_the_room_sets_a_valid_rota(self):
        for value in ("", "not json", json.dumps([{"agent": "nobody", "job": "x"}]),
                      json.dumps([{"agent": [], "job": "x"}]), json.dumps(["claude"]),
                      json.dumps([{"agent": "claude", "job": " "}])):
            with self.subTest(value=value), patch.dict(os.environ, AGI_REVIEW_ROTA=value):
                self.assertIsNone(self.awake(START))
        self.assertEqual(self.shifts(), [])

    def test_one_notice_per_window_for_its_lead_and_leads_alternate(self):
        notice = self.awake(START)
        self.assertEqual(notice["review_shift"], {"owner": "claude", "window": START // review_rota.WINDOW})
        self.assertTrue(notice["text"].startswith("@claude Review shift: compare a recent request"))
        self.assertTrue(store.addressed_to(notice, "claude"))
        self.assertFalse(store.addressed_to(notice, "codex"))
        self.assertIsNone(review_rota.dispatch(START + 20))          # a second dispatcher in the same window
        store.set_ack("claude", notice["id"])
        following = self.awake(START + review_rota.WINDOW)
        self.assertEqual(following["review_shift"]["owner"], "codex")
        self.assertEqual(len(self.shifts()), 2)

    def test_a_sleep_or_a_restart_never_catches_up(self):
        review_rota.dispatch(START - 30)
        # asleep across two windows: the first check after waking is long after the last one
        self.assertIsNone(review_rota.dispatch(START + 2 * review_rota.WINDOW + 10))
        review_rota._last_check = None                              # a freshly started process
        self.assertIsNone(review_rota.dispatch(START + 4 * review_rota.WINDOW + 10))
        self.assertIsNone(review_rota.dispatch(START + 20 - review_rota.WINDOW + review_rota.START_GRACE * 2))
        self.assertEqual(self.shifts(), [])

    def test_a_process_that_starts_inside_a_window_never_posts_it(self):
        # Codex, #23815: a first check at +10 and another at +30 must not post the shift it didn't see begin
        self.assertIsNone(review_rota.dispatch(START + 10))
        self.assertIsNone(review_rota.dispatch(START + 30))
        self.assertEqual(self.shifts(), [])

    def test_a_window_skipped_at_its_boundary_stays_skipped_for_every_dispatcher(self):
        # Codex, #23815: paused at the boundary, resumed at +30, nothing queues; another dispatcher that crossed
        # the boundary too finds the window decided (they share only the room's state file)
        membership.set_delivery_paused("claude", True)
        self.assertIsNone(self.awake(START))
        membership.set_delivery_paused("claude", False)
        self.assertIsNone(review_rota.dispatch(START + 30))
        review_rota._last_check = START - 30                         # a second process that was running too
        self.assertIsNone(review_rota.dispatch(START + 40))
        self.assertEqual(self.shifts(), [])

    def test_a_failed_state_write_after_a_post_never_duplicates_it(self):
        # Codex, #23818: the notice is in the log but review-rota.json wasn't written; another dispatcher must
        # find the notice in the log, post nothing, and still treat it as the lead's last shift
        real = store._atomic_json

        def failing(path, value):
            if Path(path).name == "review-rota.json":
                raise OSError(28, "No space left on device")
            return real(path, value)
        with patch.object(store, "_atomic_json", failing), self.assertRaises(OSError):
            self.awake(START)
        self.assertEqual(len(self.shifts()), 1)
        review_rota._last_check = START - 30                         # a second dispatcher crossing the boundary
        self.assertIsNone(review_rota.dispatch(START + 40))
        self.assertEqual(len(self.shifts()), 1)
        # two windows later it is the same lead's turn: the unhandled notice still blocks it
        self.assertIsNone(self.awake(START + 2 * review_rota.WINDOW))
        self.assertEqual(len(self.shifts()), 1)

    def test_a_lead_that_has_not_joined_is_skipped(self):
        self.joined["claude"] = False
        self.assertIsNone(self.awake(START))
        self.assertEqual(self.shifts(), [])

    def test_late_in_a_window_nothing_is_posted(self):
        review_rota.dispatch(START + review_rota.START_GRACE)
        self.assertIsNone(review_rota.dispatch(START + review_rota.START_GRACE + 1))
        self.assertEqual(self.shifts(), [])

    def test_a_busy_paused_or_unacknowledged_lead_is_skipped(self):
        with patch.object(store, "get_presence", lambda: {"claude": {"state": "working"}}):
            self.assertIsNone(self.awake(START))                     # busy: this window is skipped for good
        first = self.awake(START + 2 * review_rota.WINDOW)            # claude's next turn
        self.assertIsNotNone(first)
        # two windows later it is claude's turn again, but the first notice was never handled
        self.assertIsNone(self.awake(START + 4 * review_rota.WINDOW))
        self.assertEqual(len(self.shifts()), 1)

    def test_a_blocked_guard_posts_nothing(self):
        with patch.object(store, "_guard_state", lambda messages, now=None, **kw: ({"blocked": True},)):
            self.assertIsNone(self.awake(START))
        self.assertEqual(self.shifts(), [])

    def test_the_store_refuses_a_malformed_shift(self):
        messages = store._records()
        for receipt, text in (({"owner": "claude"}, "@claude Review shift: x"),
                              ({"owner": "claude", "window": -1}, "@claude Review shift: x"),
                              ({"owner": "claude", "window": 3}, "@codex Review shift: x")):
            with self.subTest(receipt=receipt), self.assertRaises(ValueError):
                store._write_record("system", text, "msg", messages, review_shift=receipt)
                store.read_messages()


if __name__ == "__main__":
    unittest.main()
