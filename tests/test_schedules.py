"""Scheduled jobs (T23684): one turn per job and window, decided once for the room, never a backlog."""

import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import membership, schedules, store

REVIEW = {"name": "Review", "every": 30, "turns": ["claude", "codex"], "job": "check one recent change"}
LENGTH = REVIEW["every"] * 60
START = 1_800_000_000 - 1_800_000_000 % (24 * 3600)      # a boundary of every interval tested; even, so claude


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH")))
        self.addCleanup(importlib.reload, store)
        from tests.scratch_chat import native_room
        native_room(directory)
        self.enterContext(patch.dict(os.environ, AGI_DATA=directory, AGI_SCHEDULES=json.dumps([REVIEW])))
        importlib.reload(store)
        store.append_message(store.USER, "a request")
        schedules._last_check = None
        self.addCleanup(setattr, schedules, "_last_check", None)
        self.enterContext(patch.object(store, "get_presence", lambda: {}))
        self.enterContext(patch.object(store, "_guard_state",
                                       lambda messages, now=None, **kw: ({"blocked": False},)))
        self.joined = {"claude": True, "codex": True}
        self.enterContext(patch.object(membership, "status", lambda agent: {
            "joined": self.joined[agent], "reachable": self.joined[agent],
            "delivery_paused": membership.delivery_settings(agent)["delivery_paused"]}))

    def turns(self):
        return [m for m in store.read_messages() if "schedule_turn" in m]

    def awake(self, window_start, offset=10):
        """A dispatcher that was running just before the window began, then checks inside it."""
        schedules.dispatch(window_start - 30)
        return schedules.dispatch(window_start + offset)

    def test_nothing_runs_unless_the_room_sets_valid_jobs(self):
        bad = [
            "", "not json", json.dumps({"name": "x"}),
            json.dumps([dict(REVIEW, turns=["nobody"])]), json.dumps([dict(REVIEW, turns=[[]])]),
            json.dumps([dict(REVIEW, turns=[])]), json.dumps([dict(REVIEW, job=" ")]),
            json.dumps([dict(REVIEW, every=5)]), json.dumps([dict(REVIEW, every="30")]),
            json.dumps([dict(REVIEW, name="Re: view")]), json.dumps([REVIEW, REVIEW]),
            json.dumps([dict(REVIEW, colour="blue")]), json.dumps([dict(REVIEW, only_if_new="yes")]),
        ]
        for value in bad:
            with self.subTest(value=value), patch.dict(os.environ, AGI_SCHEDULES=value):
                self.assertEqual(schedules.jobs(), [])
                self.assertEqual(self.awake(START), [])
        self.assertEqual(self.turns(), [])

    def test_a_fresh_process_knows_every_registered_agent(self):
        store.configure_agent("reviewer", "Reviewer", "cyan", provider="claude")
        importlib.reload(store)                         # a newly started dispatcher, before it reads the chat
        with patch.dict(os.environ, AGI_SCHEDULES=json.dumps([dict(REVIEW, turns=["reviewer", "claude"])])):
            self.assertEqual(schedules.jobs()[0]["turns"], ["reviewer", "claude"])

    def test_one_turn_per_window_for_its_owner_and_owners_take_turns(self):
        notice, = self.awake(START)
        self.assertEqual(notice["schedule_turn"], {"schedule": "Review", "owner": "claude", "start": START})
        self.assertEqual(notice["text"], "@claude Review: check one recent change")
        self.assertTrue(store.routing().addressed_to(notice, "claude"))
        self.assertFalse(store.routing().addressed_to(notice, "codex"))
        self.assertEqual(schedules.dispatch(START + 20), [])          # a second dispatcher in the same window
        store.set_ack("claude", notice["id"])
        following, = self.awake(START + LENGTH)
        self.assertEqual(following["schedule_turn"]["owner"], "codex")
        self.assertEqual(len(self.turns()), 2)

    def test_jobs_run_independently(self):
        standup = {"name": "Standup", "every": 60, "turns": ["codex"], "job": "say what you are on"}
        with patch.dict(os.environ, AGI_SCHEDULES=json.dumps([REVIEW, standup])):
            posted = self.awake(START)
        self.assertEqual(sorted(n["schedule_turn"]["schedule"] for n in posted), ["Review", "Standup"])
        self.assertEqual({n["schedule_turn"]["owner"] for n in posted}, {"claude", "codex"})

    def test_a_sleep_a_restart_or_a_start_inside_a_window_never_catches_up(self):
        schedules.dispatch(START - 30)
        self.assertEqual(schedules.dispatch(START + 2 * LENGTH + 10), [])   # asleep across two windows
        schedules._last_check = None                                       # a freshly started process
        self.assertEqual(schedules.dispatch(START + 4 * LENGTH + 10), [])
        self.assertEqual(schedules.dispatch(START + 4 * LENGTH + 30), [])   # its second check in that window
        self.assertEqual(self.turns(), [])

    def test_late_in_a_window_nothing_is_posted(self):
        schedules.dispatch(START + schedules.MAX_GRACE)
        self.assertEqual(schedules.dispatch(START + schedules.MAX_GRACE + 1), [])
        self.assertEqual(self.turns(), [])

    def test_a_window_skipped_at_its_boundary_stays_skipped_for_every_dispatcher(self):
        membership.set_delivery_paused("claude", True)
        self.assertEqual(self.awake(START), [])
        membership.set_delivery_paused("claude", False)
        self.assertEqual(schedules.dispatch(START + 30), [])
        schedules._last_check = START - 30                            # a second process that was running too
        self.assertEqual(schedules.dispatch(START + 40), [])
        self.assertEqual(self.turns(), [])

    def test_an_owner_who_is_away_busy_or_still_on_the_last_turn_is_skipped(self):
        self.joined["claude"] = False
        self.assertEqual(self.awake(START), [])
        self.joined["claude"] = True
        with patch.object(store, "get_presence", lambda: {"claude": {"state": "working"}}):
            self.assertEqual(self.awake(START + 2 * LENGTH), [])
        first, = self.awake(START + 4 * LENGTH)
        self.assertEqual(self.awake(START + 6 * LENGTH), [])         # claude never handled its last turn
        self.assertEqual(len(self.turns()), 1)

    def test_only_if_new_skips_a_turn_when_nobody_posted_since_the_last(self):
        with patch.dict(os.environ, AGI_SCHEDULES=json.dumps([dict(REVIEW, turns=["claude"], only_if_new=True)])):
            first, = self.awake(START)
            store.set_ack("claude", first["id"])
            self.assertEqual(self.awake(START + LENGTH), [])            # nothing new since the first turn
            store.append_message(store.USER, "something new")
            self.assertEqual(len(self.awake(START + 2 * LENGTH)), 1)

    def test_another_job_s_notice_is_not_new_work(self):
        # Codex, #23842: two unrelated jobs on one boundary; one's notice must not wake the other's only_if_new
        quiet = dict(REVIEW, name="Quiet", turns=["claude"], only_if_new=True)
        other = {"name": "Other", "every": 30, "turns": ["codex"], "job": "something else"}
        with patch.dict(os.environ, AGI_SCHEDULES=json.dumps([quiet, other])):
            posted = self.awake(START)
            self.assertEqual(len(posted), 2)
            for notice in posted:
                store.set_ack(notice["schedule_turn"]["owner"], notice["id"])
            again = self.awake(START + LENGTH)
        self.assertEqual([n["schedule_turn"]["schedule"] for n in again], ["Other"])

    def test_changing_a_job_s_interval_keeps_it_running(self):
        # Codex, #23852: a window number saved at 30 minutes is twice the 60-minute one and silenced the job
        first, = self.awake(START)
        store.set_ack("claude", first["id"])
        with patch.dict(os.environ, AGI_SCHEDULES=json.dumps([dict(REVIEW, every=60)])):
            following, = self.awake(START + 3600)
        self.assertEqual(following["schedule_turn"]["start"], START + 3600)

    def test_only_if_new_posts_nothing_in_a_room_where_nobody_has_written(self):
        # Codex, #23852: an empty room has nothing to review
        directory = self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH")))
        from tests.scratch_chat import native_room
        native_room(directory)
        with patch.dict(os.environ, AGI_DATA=directory,
                        AGI_SCHEDULES=json.dumps([dict(REVIEW, only_if_new=True)])):
            importlib.reload(store)
            self.assertEqual(self.awake(START), [])
            store.append_message(store.USER, "the first request")
            self.assertEqual(len(self.awake(START + LENGTH)), 1)

    def test_a_failed_state_write_after_a_post_never_duplicates_it(self):
        real = store._atomic_json

        def failing(path, value):
            if Path(path).name == "schedules.json":
                raise OSError(28, "No space left on device")
            return real(path, value)
        with patch.object(store, "_atomic_json", failing), self.assertRaises(OSError):
            self.awake(START)
        self.assertEqual(len(self.turns()), 1)
        schedules._last_check = START - 30                            # a second dispatcher crossing the boundary
        self.assertEqual(schedules.dispatch(START + 40), [])
        self.assertEqual(self.awake(START + 2 * LENGTH), [])         # still claude's unhandled turn
        self.assertEqual(len(self.turns()), 1)

    def test_a_blocked_guard_posts_nothing(self):
        with patch.object(store, "_guard_state", lambda messages, now=None, **kw: ({"blocked": True},)):
            self.assertEqual(self.awake(START), [])
        self.assertEqual(self.turns(), [])

    def test_the_store_refuses_a_malformed_turn(self):
        messages = store._records()
        for receipt, text in (({"owner": "claude", "start": 1}, "@claude Review: x"),
                              ({"schedule": "Review", "owner": "claude", "window": 1}, "@claude Review: x"),
                              ({"schedule": "Review", "owner": "claude", "start": -1}, "@claude Review: x"),
                              ({"schedule": "Re: view", "owner": "claude", "start": 1}, "@claude Re: view: x"),
                              ({"schedule": "Review", "owner": "claude", "start": 3}, "@codex Review: x")):
            with self.subTest(receipt=receipt), self.assertRaises(ValueError):
                store._write_record("system", text, "msg", messages, schedule_turn=receipt)
                store.read_messages()


if __name__ == "__main__":
    unittest.main()
