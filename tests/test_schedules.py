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

    def test_a_required_reply_is_carried_on_the_notice_only_when_set(self):
        with patch.dict(os.environ, AGI_SCHEDULES=json.dumps([dict(REVIEW, required_reply="yes")])):
            self.assertEqual(schedules.jobs(), [])                  # a non-boolean turns every job off
        with patch.dict(os.environ, AGI_SCHEDULES=json.dumps([dict(REVIEW, required_reply=True)])):
            notice, = self.awake(START)
        self.assertEqual(notice["schedule_turn"],
                         {"schedule": "Review", "owner": "claude", "start": START, "required_reply": True})
        store.set_ack("claude", notice["id"])
        following, = self.awake(START + LENGTH)                    # the setting without it: no flag on the notice
        self.assertNotIn("required_reply", following["schedule_turn"])

    def test_watch_flags_a_required_notice_handled_without_its_own_answer(self):
        # T24970 (Codex, #24991): two required notices together; answering one never covers the other; only a normal
        # message replying to the notice counts; a late answer clears it; an unhandled notice isn't a skip
        from agi import watch
        jobs = [dict(REVIEW, name="Watch", turns=["claude"], required_reply=True),
                dict(REVIEW, name="Conversation", turns=["claude"], required_reply=True),
                dict(REVIEW, name="Old", turns=["claude"])]
        with patch.dict(os.environ, AGI_SCHEDULES=json.dumps(jobs)):
            posted = self.awake(START)
        notices = {n["schedule_turn"]["schedule"]: n for n in posted}
        self.assertEqual(set(notices), {"Watch", "Conversation", "Old"})

        def unanswered():
            return sorted(p["key"] for p in watch.problems() if p["key"].startswith("unanswered:"))
        self.assertEqual(unanswered(), [])                          # not handled yet: a delivery matter
        store.set_ack("claude", max(n["id"] for n in posted))
        self.assertEqual(unanswered(), [f"unanswered:{notices['Watch']['id']}",
                                        f"unanswered:{notices['Conversation']['id']}"])
        # posting reads the limit's (status, noticed); the dispatcher's stand-in above gives only the status
        self.enterContext(patch.object(store, "_guard_state", lambda messages, now=None, **kw: ({"blocked": False}, True)))
        store.append_message("claude", f"↪ #{notices['Watch']['id']} checked #1-#9: nothing new",
                             reply_to=notices["Watch"]["id"])
        self.assertEqual(unanswered(), [f"unanswered:{notices['Conversation']['id']}"])   # Watch's answer only
        store.append_message("claude", "docs/x.md", kind="claim")    # a claim is no answer
        self.assertEqual(unanswered(), [f"unanswered:{notices['Conversation']['id']}"])
        for _ in range(3):                                          # the recent window moves on (Codex, #25047)
            store.append_message(store.USER, "unrelated")
        with patch.object(watch, "RECENT", 2):
            self.assertEqual(unanswered(), [f"unanswered:{notices['Conversation']['id']}"])
        store.append_message("claude", f"↪ #{notices['Conversation']['id']} Point 1: …",
                             reply_to=notices["Conversation"]["id"])
        self.assertEqual(unanswered(), [])                          # a late answer clears it

    def test_agi_schedules_shows_each_job_its_latest_notice_and_what_waits_for_an_answer(self):
        import contextlib
        import io
        from agi import cli
        jobs = [dict(REVIEW, name="Watch", turns=["claude"], required_reply=True), dict(REVIEW, name="Quiet")]

        def shown():
            out = io.StringIO()
            with patch.dict(os.environ, AGI_SCHEDULES=json.dumps(jobs)), contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["schedules"]), 0)
            return {job["name"]: job for job in json.loads(out.getvalue())}
        before = shown()
        self.assertEqual((before["Watch"]["last"], before["Watch"]["unanswered"]), (None, []))
        self.assertTrue(before["Watch"]["required_reply"])
        with patch.dict(os.environ, AGI_SCHEDULES=json.dumps(jobs)):
            posted = {n["schedule_turn"]["schedule"]: n for n in self.awake(START)}
        watch = posted["Watch"]
        after = shown()
        self.assertEqual(after["Watch"]["last"]["id"], watch["id"])
        self.assertEqual(after["Watch"]["unanswered"], [dict(id=watch["id"], owner="claude", handled=False)])
        self.assertEqual(after["Quiet"]["unanswered"], [])           # no reply required there
        store.set_ack("claude", max(n["id"] for n in posted.values()))
        self.assertTrue(shown()["Watch"]["unanswered"][0]["handled"])
        self.assertIsNone(shown()["Watch"]["last_answer"])
        # an answer is kept as evidence, even after a newer turn goes unanswered (Codex, #25147)
        self.enterContext(patch.object(store, "_guard_state", lambda messages, now=None, **kw: ({"blocked": False}, True)))
        reply = store.append_message("claude", f"↪ #{watch['id']} checked: nothing new", reply_to=watch["id"])
        self.assertEqual(shown()["Watch"]["last_answer"], dict(notice=watch["id"], reply=reply["id"], ts=reply["ts"]))
        with patch.dict(os.environ, AGI_SCHEDULES=json.dumps(jobs)):
            newer = {n["schedule_turn"]["schedule"]: n for n in self.awake(START + LENGTH)}["Watch"]
        latest = shown()["Watch"]
        self.assertEqual(latest["last"]["id"], newer["id"])
        self.assertEqual([n["id"] for n in latest["unanswered"]], [newer["id"]])
        self.assertEqual(latest["last_answer"]["reply"], reply["id"])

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
