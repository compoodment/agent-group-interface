"""Scheduled jobs (T23684): one turn per job and window, decided once for the room, never a backlog."""

import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import membership, schedules, store
from tests.scratch_chat import schedule_file

REVIEW = {"name": "Review", "every": 30, "turns": ["claude", "codex"], "job": "check one recent change"}
LENGTH = REVIEW["every"] * 60
START = 1_800_000_000 - 1_800_000_000 % (24 * 3600)      # a boundary of every interval tested; even, so claude


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH")))
        self.addCleanup(importlib.reload, store)
        from tests.scratch_chat import native_room
        native_room(directory)
        self.enterContext(patch.dict(os.environ, AGI_DATA=directory))
        importlib.reload(store)
        self.enterContext(schedule_file(json.dumps([REVIEW])))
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
            with self.subTest(value=value), schedule_file(value):
                self.assertEqual(schedules.jobs(), [])
                self.assertEqual(self.awake(START), [])
        self.assertEqual(self.turns(), [])

    def test_a_fresh_process_knows_every_registered_agent(self):
        store.configure_agent("reviewer", "Reviewer", "cyan", provider="claude")
        importlib.reload(store)                         # a newly started dispatcher, before it reads the chat
        with schedule_file(json.dumps([dict(REVIEW, turns=["reviewer", "claude"])])):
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
        with schedule_file(json.dumps([dict(REVIEW, required_reply="yes")])):
            self.assertEqual(schedules.jobs(), [])                  # a non-boolean turns every job off
        with schedule_file(json.dumps([dict(REVIEW, required_reply=True)])):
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
        with schedule_file(json.dumps(jobs)):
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
        jobs = [dict(REVIEW, name="Watch", turns=["claude"], required_reply=True, fallback=["codex"]),
                dict(REVIEW, name="Quiet")]

        def shown():
            out = io.StringIO()
            with schedule_file(json.dumps(jobs)), contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["schedules"]), 0)
            return {job["name"]: job for job in json.loads(out.getvalue())}
        before = shown()
        self.assertEqual(before["Watch"]["source"], "schedule-config.json")
        self.assertEqual((before["Watch"]["last"], before["Watch"]["unanswered"]), (None, []))
        self.assertEqual((before["Watch"]["fallback"], before["Quiet"]["fallback"]), (["codex"], []))   # #25560
        self.assertTrue(before["Watch"]["required_reply"])
        with schedule_file(json.dumps(jobs)):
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
        with schedule_file(json.dumps(jobs)):
            newer = {n["schedule_turn"]["schedule"]: n for n in self.awake(START + LENGTH)}["Watch"]
        latest = shown()["Watch"]
        self.assertEqual(latest["last"]["id"], newer["id"])
        self.assertEqual([n["id"] for n in latest["unanswered"]], [newer["id"]])
        self.assertEqual(latest["last_answer"]["reply"], reply["id"])

    def test_jobs_run_independently(self):
        standup = {"name": "Standup", "every": 60, "turns": ["codex"], "job": "say what you are on"}
        with schedule_file(json.dumps([REVIEW, standup])):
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

    def fallback(self, **extra):
        job = dict(REVIEW, turns=["claude"], fallback=["codex"], **extra)
        return self.enterContext(schedule_file(json.dumps([job])))

    def test_a_paused_owners_turn_goes_to_its_fallback_and_says_whose_it_was(self):
        # the user's 1a (#25388): pausing an agent shouldn't silently stop its role; owner is who got it, so a
        # required reply is theirs; the notice text names whose turn it was (no new receipt key, #25419)
        self.fallback(required_reply=True)
        membership.set_delivery_paused("claude", True)
        notice, = self.awake(START)
        self.assertEqual(notice["schedule_turn"],
                         {"schedule": "Review", "owner": "codex", "start": START, "required_reply": True})
        self.assertEqual(notice["text"],
                         "@codex Review: check one recent change (standing in for claude, who can't take it now)")
        self.assertTrue(store.routing().addressed_to(notice, "codex"))
        store.set_ack("codex", notice["id"])
        membership.set_delivery_paused("claude", False)
        back, = self.awake(START + LENGTH)                             # claude back: its turns are its own again
        self.assertEqual(back["schedule_turn"]["owner"], "claude")
        self.assertEqual(back["text"], "@claude Review: check one recent change")

    def test_a_healthy_primary_keeps_every_turn_and_a_busy_one_is_skipped_not_handed_on(self):
        # Gemini, #25411: a fallback isn't a second rotation; a busy agent's turn isn't given away
        self.fallback()
        first, = self.awake(START)
        self.assertEqual(first["schedule_turn"]["owner"], "claude")
        store.set_ack("claude", first["id"])
        with patch.object(store, "get_presence", lambda: {"claude": {"state": "working"}}):
            self.assertEqual(self.awake(START + LENGTH), [])

    def test_a_retired_or_unreachable_owner_passes_on_and_nobody_able_means_a_skip(self):
        self.fallback()
        with patch.object(store, "RETIRED", frozenset({"claude"})), \
                patch.object(store.agent_registry, "retired_ids", lambda *args: frozenset({"claude"})):
            notice, = self.awake(START)
        self.assertEqual(notice["schedule_turn"]["owner"], "codex")
        store.set_ack("codex", notice["id"])
        self.joined["claude"] = False
        unreachable, = self.awake(START + LENGTH)
        self.assertEqual(unreachable["schedule_turn"]["owner"], "codex")
        store.set_ack("codex", unreachable["id"])
        self.joined["codex"] = False                                  # the stand-in is out too: the window is skipped
        self.assertEqual(self.awake(START + 2 * LENGTH), [])

    def test_the_primary_back_in_the_same_window_after_a_stand_in_posted_gets_no_second_notice(self):
        # Codex, #25419: a crash after the stand-in's notice, then a dispatcher in the same window with claude back
        self.fallback()
        membership.set_delivery_paused("claude", True)
        notice, = self.awake(START)
        membership.set_delivery_paused("claude", False)
        state = schedules._state_path()
        state.unlink()                                                # the state write lost: only the notice remains
        schedules._last_check = START - 30
        self.assertEqual(schedules.dispatch(START + 40), [])
        self.assertEqual(self.turns(), [notice])

    def test_a_stand_in_still_on_its_last_turn_passes_the_window_to_the_next_fallback(self):
        # Codex, #25446: claude paused, codex reachable but hasn't handled its last notice, reviewer clear: reviewer
        # gets the window, not a skip; a healthy primary's own unhandled turn is still a skip
        store.configure_agent("reviewer", "Reviewer", "cyan", provider="claude")
        importlib.reload(store)
        self.joined["reviewer"] = True
        self.enterContext(schedule_file(json.dumps([dict(REVIEW, turns=["claude"],
                                                                                fallback=["codex", "reviewer"])])))
        membership.set_delivery_paused("claude", True)
        first, = self.awake(START)
        self.assertEqual(first["schedule_turn"]["owner"], "codex")      # codex never acks it
        second, = self.awake(START + LENGTH)
        self.assertEqual(second["schedule_turn"]["owner"], "reviewer")
        self.assertIn("standing in for claude", second["text"])

    def on_demand(self, states):
        """claude and codex as on-demand runners whose saved status is states[agent] (default listening)."""
        real = store.agent_profiles

        def profiles():
            return {name: dict(profile, provider="on-demand") if name in ("claude", "codex") else profile
                    for name, profile in real().items()}

        class Runner:
            def __init__(self, agent):
                self.agent = agent

            def status(self):
                return {"enabled": True, "status": states.get(self.agent, "listening"), "error": ""}
        self.enterContext(patch.object(store, "agent_profiles", profiles))
        self.enterContext(patch("agi.on_demand.Agent", Runner))

    def test_a_reachable_runner_whose_last_turn_failed_is_out_until_a_good_wake(self):
        # Gemini's exit 3 (#25526): joined, reachable, unpaused, yet its runner says error; its turn goes to the
        # stand-in, and once a wake succeeds (listening) its turns are its own again (#25527, #25538)
        states = {"claude": "error"}
        self.on_demand(states)
        self.fallback()
        notice, = self.awake(START)
        self.assertEqual(notice["schedule_turn"]["owner"], "codex")
        self.assertIn("standing in for claude", notice["text"])
        store.set_ack("codex", notice["id"])
        states["claude"] = "listening"                                # a successful wake cleared it
        back, = self.awake(START + LENGTH)
        self.assertEqual(back["schedule_turn"]["owner"], "claude")

    def test_an_errored_primary_with_nobody_to_stand_in_keeps_its_turn_as_a_new_wake(self):
        self.on_demand({"claude": "error"})
        self.enterContext(schedule_file(json.dumps([dict(REVIEW, turns=["claude"])])))
        notice, = self.awake(START)
        self.assertEqual(notice["text"], "@claude Review: check one recent change")

    def test_an_errored_first_stand_in_is_passed_over_for_the_next(self):
        store.configure_agent("reviewer", "Reviewer", "cyan", provider="claude")
        importlib.reload(store)
        self.joined["reviewer"] = True
        self.on_demand({"codex": "error"})
        self.enterContext(schedule_file(json.dumps([dict(REVIEW, turns=["claude"],
                                                                                fallback=["codex", "reviewer"])])))
        membership.set_delivery_paused("claude", True)
        notice, = self.awake(START)
        self.assertEqual(notice["schedule_turn"]["owner"], "reviewer")

    def test_a_fallback_must_name_known_agents(self):
        for bad in ("codex", ["nobody"], [1]):
            with self.subTest(bad=bad), schedule_file(json.dumps([dict(REVIEW, fallback=bad)])):
                self.assertEqual(schedules.jobs(), [])

    def test_only_if_new_skips_a_turn_when_nobody_posted_since_the_last(self):
        with schedule_file(json.dumps([dict(REVIEW, turns=["claude"], only_if_new=True)])):
            first, = self.awake(START)
            store.set_ack("claude", first["id"])
            self.assertEqual(self.awake(START + LENGTH), [])            # nothing new since the first turn
            store.append_message(store.USER, "something new")
            self.assertEqual(len(self.awake(START + 2 * LENGTH)), 1)

    def test_another_job_s_notice_is_not_new_work(self):
        # Codex, #23842: two unrelated jobs on one boundary; one's notice must not wake the other's only_if_new
        quiet = dict(REVIEW, name="Quiet", turns=["claude"], only_if_new=True)
        other = {"name": "Other", "every": 30, "turns": ["codex"], "job": "something else"}
        with schedule_file(json.dumps([quiet, other])):
            posted = self.awake(START)
            self.assertEqual(len(posted), 2)
            for notice in posted:
                store.set_ack(notice["schedule_turn"]["owner"], notice["id"])
            again = self.awake(START + LENGTH)
        self.assertEqual([n["schedule_turn"]["schedule"] for n in again], ["Other"])

    def test_an_edit_reaches_a_running_dispatcher_and_its_turn_goes_out_once(self):
        # T26313 (#26662): two dispatchers read the old jobs, the owner changes the turn order, and the window is
        # decided once, for the new recipient: the copy read before the edit never wins
        stale = schedules.jobs()
        self.assertEqual(stale[0]["turns"], ["claude", "codex"])
        schedules.dispatch(START - 30)
        schedules.save([dict(REVIEW, turns=["codex"])])
        notice = schedules._dispatch_job(stale[0], START + 10, START - 30)      # first dispatcher, old copy in hand
        self.assertEqual(notice["schedule_turn"]["owner"], "codex")
        self.assertEqual(notice["text"], "@codex Review: check one recent change")
        self.assertIsNone(schedules._dispatch_job(stale[0], START + 12, START - 25))   # the second one
        self.assertEqual(schedules.dispatch(START + 14), [])
        self.assertEqual([turn["schedule_turn"]["owner"] for turn in self.turns()], ["codex"])

    def test_a_job_removed_before_its_window_is_decided_posts_nothing(self):
        stale = schedules.jobs()
        schedules.dispatch(START - 30)
        schedules.save([])
        self.assertIsNone(schedules._dispatch_job(stale[0], START + 10, START - 30))
        self.assertEqual(self.turns(), [])

    def test_saving_checks_the_jobs_and_keeps_them_on_or_off(self):
        with self.assertRaisesRegex(ValueError, "Job 'Review' is invalid"):
            schedules.save([dict(REVIEW, turns=["nobody"])])
        self.assertEqual(schedules.jobs()[0]["turns"], ["claude", "codex"])        # the refused edit wrote nothing
        schedules.set_enabled(False)
        self.assertEqual(schedules.jobs(), [])
        self.assertEqual(self.awake(START), [])
        schedules.save([dict(REVIEW, every=60)])
        self.assertEqual(schedules.read_config()["enabled"], False)                 # an edit never turns them on
        schedules.set_enabled(True)
        self.assertEqual(schedules.jobs()[0]["every"], 60)
        schedules.config_path().unlink()
        with self.assertRaisesRegex(ValueError, "no scheduled jobs yet"):
            schedules.set_enabled(True)

    def test_the_command_sets_enables_and_lists_the_jobs(self):
        from agi import cli
        jobs = Path(os.environ["AGI_DATA"]) / "jobs.json"
        jobs.write_text(json.dumps([dict(REVIEW, name="Watch", turns=["codex"])]))
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(cli.main(["schedules", "set", str(jobs)]), 0)
            self.assertEqual(cli.main(["schedules", "disable"]), 0)
            self.assertEqual(cli.main(["schedules", "set"]), 1)
            jobs.write_text("[{")
            self.assertEqual(cli.main(["schedules", "set", str(jobs)]), 1)
        listings = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([(job["name"], job["enabled"]) for job in listings[0]], [("Watch", True)])
        self.assertEqual([(job["name"], job["enabled"]) for job in listings[1]], [("Watch", False)])   # still shown
        self.assertEqual(schedules.jobs(), [])                                      # but nothing runs
        self.assertIn("Name the JSON file", err.getvalue())
        self.assertIn("aren't valid JSON", err.getvalue())
        self.assertEqual(schedules.read_config()["jobs"][0]["turns"], ["codex"])

    def test_a_damaged_file_is_repaired_by_set_and_comes_back_switched_off(self):
        # Codex's review of adf3425: Watch says to fix it with set, so set must replace it
        from agi import cli
        schedules.config_path().write_text("{broken")
        jobs = Path(os.environ["AGI_DATA"]) / "jobs.json"
        jobs.write_text(json.dumps([REVIEW]))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["schedules", "set", str(jobs)]), 0)
        self.assertEqual(schedules.read_config(), {"enabled": False, "jobs": [REVIEW]})
        self.assertEqual([job["enabled"] for job in json.loads(out.getvalue())], [False])
        self.assertEqual(schedules.jobs(), [])
        schedules.set_enabled(True)
        self.assertEqual(len(schedules.jobs()), 1)
        # well-formed but with an invalid job, switched on: it ran nothing, so the repair must not start anything
        schedules.config_path().write_text(json.dumps({"enabled": True, "jobs": [dict(REVIEW, turns=["nobody"])]}))
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["schedules", "set", str(jobs)]), 0)
        self.assertEqual(schedules.read_config()["enabled"], False)
        self.assertEqual(schedules.jobs(), [])

    def test_retirement_sees_a_switched_off_job_naming_the_agent(self):
        schedules.set_enabled(False)
        self.assertEqual([job["name"] for job in store._scheduled_jobs_for("codex")], ["Review"])

    def test_the_old_launch_setting_is_ignored_and_named_by_watch(self):
        from agi import watch
        with patch.dict(os.environ, AGI_SCHEDULES=json.dumps([dict(REVIEW, turns=["codex"])])):
            self.assertEqual(schedules.jobs()[0]["turns"], ["claude", "codex"])
            self.assertIn("schedule:leftover-setting", {p["key"] for p in watch.problems()})
        self.assertNotIn("schedule:leftover-setting", {p["key"] for p in watch.problems()})
        with schedule_file("not json"):
            self.assertEqual(schedules.jobs(), [])
            self.assertEqual({p["key"]: p["owner"] for p in watch.problems()}.get("schedule:invalid"), "everyone")
        self.assertNotIn("schedule:invalid", {p["key"] for p in watch.problems()})

    def test_a_restored_chat_gets_its_jobs_back_switched_off(self):
        from agi import backup
        root = Path(os.environ["AGI_DATA"]) / "restored"
        root.mkdir()
        (root / "schedule-config.json").write_text(json.dumps({"enabled": True, "jobs": [REVIEW]}))
        backup._restore_schedules_off(root)
        self.assertEqual(json.loads((root / "schedule-config.json").read_text()),
                         {"enabled": False, "jobs": [REVIEW]})
        self.assertIn("schedule-config.json", backup.FILES)
        (root / "schedule-config.json").write_text("[]")
        with self.assertRaisesRegex(ValueError, "scheduled jobs are unreadable"):
            backup._restore_schedules_off(root)

    def test_changing_a_job_s_interval_keeps_it_running(self):
        # Codex, #23852: a window number saved at 30 minutes is twice the 60-minute one and silenced the job
        first, = self.awake(START)
        store.set_ack("claude", first["id"])
        with schedule_file(json.dumps([dict(REVIEW, every=60)])):
            following, = self.awake(START + 3600)
        self.assertEqual(following["schedule_turn"]["start"], START + 3600)

    def test_only_if_new_posts_nothing_in_a_room_where_nobody_has_written(self):
        # Codex, #23852: an empty room has nothing to review
        directory = self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH")))
        from tests.scratch_chat import native_room
        native_room(directory)
        with patch.dict(os.environ, AGI_DATA=directory):
            importlib.reload(store)
            self.enterContext(schedule_file(json.dumps([dict(REVIEW, only_if_new=True)])))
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
