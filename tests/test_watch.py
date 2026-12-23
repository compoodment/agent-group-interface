"""The cheap Watch (T24388, the user's #24377): what went wrong, as stable keys, and only what's new per caller."""
import importlib
import json
from pathlib import Path
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import on_demand, store, watch
from tests.scratch_chat import schedule_file
from tests.test_ssh_agents import KEY

SCRATCH = os.environ.get("AGI_SCRATCH")


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="agi-watch-", dir=SCRATCH)
        self.addCleanup(self.directory.cleanup)
        from tests.scratch_chat import native_room
        native_room(Path(self.directory.name) / "data")
        environment = patch.dict(os.environ, AGI_DATA=str(Path(self.directory.name) / "data"))
        environment.start()
        self.addCleanup(importlib.reload, store)
        self.addCleanup(environment.stop)
        importlib.reload(store)
        # these tests make ready to-dos for agents that never post; only the idle test looks at that finding
        working = patch.object(store, "get_presence", return_value={a: {"state": "working"} for a in
                                                                    ("claude", "codex", "reviewer")})
        working.start()
        self.addCleanup(working.stop)

    def keys(self, found):
        return sorted(problem["key"] for problem in found)

    def test_a_runner_that_should_run_but_doesnt_is_a_problem_for_its_owner(self):
        store.configure_agent("reviewer", "Reviewer", "violet", provider="on-demand")
        on_demand.Agent("reviewer")._save(dict(
            enabled=True, conversation="s1", workspace=self.directory.name, model=None, adapter="command",
            executable="fixture", timeout=10, tools=[], floor=0, attempted=0, status="listening", error=""))
        found = watch.problems()
        self.assertIn("agent:reviewer:not-running", self.keys(found))
        self.assertEqual(next(p for p in found if p["key"] == "agent:reviewer:not-running")["owner"], "reviewer")

    def test_overdue_and_stuck_to_dos_and_a_quiet_claim(self):
        source = store.append_message("user", "Please fix the thing")
        overdue = store.add_todo("claude", source["id"], "AGI", "Overdue", "claude", "do it",
                                 next_actor="claude", due_at=time.time() - 60)
        stuck = store.add_todo("claude", source["id"], "AGI", "Stuck", "claude", "do it", next_actor="codex")
        store.take_task("codex", source["id"], doing="fixing")
        later = time.time() + 3 * 3600                           # three hours on: the claim and to-do went quiet
        found = self.keys(watch.problems(now=later))
        self.assertIn(f"todo:{overdue['id']}:overdue", found)
        self.assertIn(f"claim:{source['id']}", found)
        self.assertNotIn(f"todo:{stuck['id']}:stale", found)    # a day has not passed
        self.assertIn(f"todo:{stuck['id']}:stale", self.keys(watch.problems(now=time.time() + 2 * 86400)))

    def test_a_choice_put_to_the_user_that_is_not_on_their_list_is_flagged(self):
        # #26570 asked the user 1a/1b in a post alone; Watch ran every 30 minutes and never said (the user, #26609)
        request = store.append_message("user", "Please tidy the contract")
        loose = store.append_message("claude", "One choice for you:\n1a Keep them\n1b Move them out")
        recorded = store.append_message("claude", "Another choice:\n1a Ship it\n1b Wait")
        store.add_todo("claude", request["id"], "AGI", "Ship it or wait?", "claude",
                       "Ship it or wait? 1a or 1b in the thread", next_actor="user", asked_id=recorded["id"])
        answered = store.append_message("claude", "A third:\n1a Red\n1b Blue")
        store.append_message("user", f"↪ #{answered['id']} 1a")
        plain = store.append_message("claude", "Done: the contract is tidy.")
        found = {problem["key"]: problem for problem in watch.problems()}
        self.assertIn(f"question:{loose['id']}", found)
        self.assertEqual(found[f"question:{loose['id']}"]["owner"], "claude")
        self.assertIn(f"--asked {loose['id']}", found[f"question:{loose['id']}"]["text"])
        for fine in (recorded, answered, plain, request):
            self.assertNotIn(f"question:{fine['id']}", found)

    def test_a_to_do_dated_later_or_waiting_on_another_is_not_stuck(self):
        # Codex, #24611: due nine days out, two days on, it read "hasn't moved for a day"
        source = store.append_message("user", "Please fix the thing")
        later = store.add_todo("claude", source["id"], "AGI", "Later", "claude", "do it", next_actor="claude",
                               due_at=time.time() + 9 * 86400)
        first = store.add_todo("claude", source["id"], "AGI", "First", "claude", "do it", next_actor="claude")
        blocked = store.add_todo("claude", source["id"], "AGI", "Blocked", "claude", "do it", next_actor="claude",
                                 wait_for=f"todo:{first['id']}")
        found = self.keys(watch.problems(now=time.time() + 2 * 86400))
        self.assertNotIn(f"todo:{later['id']}:stale", found)
        self.assertNotIn(f"todo:{blocked['id']}:stale", found)
        self.assertIn(f"todo:{first['id']}:stale", found)

    def test_a_check_running_over_half_an_hour_is_flagged_and_a_short_one_isnt(self):
        from agi import gates
        now = time.time()
        rows = [dict(project="AGI", state="checking_local", branch="claude/x", candidate=None, started_at=now - 40 * 60,
                     updated_at=now, live=True, run_id="a" * 32),
                dict(project="AGI", state="checking_local", branch="claude/y", candidate=None, started_at=now - 60,
                     updated_at=now, live=True, run_id="b" * 32)]
        with patch.object(gates, "recent", return_value=rows):
            found = self.keys(watch.problems(now=now))
        self.assertIn("check:" + "a" * 32, found)
        self.assertNotIn("check:" + "b" * 32, found)

    def test_a_process_on_older_code_is_flagged_by_its_agent(self):
        from agi import runtime
        processes = [dict(pid=11, role="runner", agent="gemini", version="x", revision="a" * 40),
                     dict(pid=12, role="runner", agent="opencode", version="x", revision="b" * 40)]
        with patch.object(runtime, "revision", return_value="b" * 40), \
                patch.object(runtime, "processes", return_value=processes):
            found = watch.problems()
        stale = [problem for problem in found if problem["key"].startswith("process:")]
        self.assertEqual([(p["key"], p["owner"]) for p in stale], [("process:11:" + "a" * 12, "gemini")])
        self.assertIn("aaaaaaa", stale[0]["text"])

    def test_docs_only_drift_is_checked_once_and_does_not_change_records(self):
        from agi import runtime
        rows = [dict(pid=i, role="runner", revision="a" * 40) for i in (11, 12)]
        with patch.object(runtime, "revision", return_value="b" * 40), patch.object(
                runtime, "processes", return_value=rows), patch.object(runtime, "same_code", return_value=True) as same:
            self.assertFalse(any(p["key"].startswith("process:") for p in watch.problems()))
        same.assert_called_once_with("a" * 40, "b" * 40)
        self.assertEqual(rows[0]["revision"], "a" * 40)

    def test_a_damaged_seen_file_reads_as_nothing_seen(self):
        # Codex, #24611: JSON null crashed the next check
        source = store.append_message("user", "Please fix the thing")
        store.add_todo("claude", source["id"], "AGI", "Overdue", "claude", "do it", next_actor="claude",
                       due_at=time.time() - 60)
        for damaged in ("null", '{"a": 1}', "[1, 2]", "not json"):
            (store.bridge_directory() / "watch-codex.json").write_text(damaged)
            self.assertEqual(len(watch.since_last("codex")["new"]), 1, damaged)

    def test_a_watch_that_dies_before_posting_gets_the_same_problems_again(self):
        # OpenCode, #24635: reading consumed the findings, so a turn that died after it lost them
        source = store.append_message("user", "Please fix the thing")
        overdue = store.add_todo("claude", source["id"], "AGI", "Overdue", "claude", "do it", next_actor="claude",
                                 due_at=time.time() - 60)
        key = f"todo:{overdue['id']}:overdue"
        self.assertEqual([p["key"] for p in watch.since_last("codex")["new"]], [key])
        self.assertEqual([p["key"] for p in watch.since_last("codex")["new"]], [key])   # no post: still new
        store.append_message("codex", "T is overdue")                                  # it reported them
        again = watch.since_last("codex")
        self.assertEqual((again["new"], again["still"]), ([], 1))

    def test_a_scheduled_watcher_confirms_only_by_answering_its_watch(self):
        # OpenCode, #24662: for an agent with scheduled turns, an unrelated post mustn't confirm a finding
        source = store.append_message("user", "Please fix the thing")
        overdue = store.add_todo("claude", source["id"], "AGI", "Overdue", "claude", "do it", next_actor="claude",
                                 due_at=time.time() - 60)
        key = f"todo:{overdue['id']}:overdue"
        with store._locked(exclusive=True):
            turn = store._write_record("system", "@codex Watch: look", "msg", store._records(),
                                       schedule_turn={"schedule": "Watch", "owner": "codex", "start": 0})
        self.assertEqual([p["key"] for p in watch.since_last("codex")["new"]], [key])
        store.append_message("codex", "Something else entirely")               # busy, but not the Watch's answer
        self.assertEqual([p["key"] for p in watch.since_last("codex")["new"]], [key])
        store.append_message("codex", "Watch: T overdue", reply_to=turn["id"])   # the answer to its Watch
        again = watch.since_last("codex")
        self.assertEqual((again["new"], again["still"]), ([], 1))

    def test_an_agent_quiet_for_20_minutes_with_ready_work_is_flagged(self):
        # the user, waking to a quiet chat (#24795): the gap should be the Watch's to catch, not theirs
        from unittest.mock import patch
        source = store.append_message("user", "Please fix the thing")
        ready = store.add_todo("claude", source["id"], "AGI", "Ready", "claude", "do it", next_actor="claude")
        store.add_todo("claude", source["id"], "AGI", "Later", "codex", "do it", next_actor="codex",
                       due_at=time.time() + 86400)               # a dated one isn't ready yet
        store.append_message("claude", "Landed it")
        later = time.time() + 25 * 60
        with patch.object(store, "get_presence", return_value={}):
            found = {p["key"]: p for p in watch.problems(now=later)}
            soon = watch.problems(now=time.time() + 5 * 60)
        idle = [p for p in found.values() if p["key"].startswith("idle:claude:")]
        self.assertEqual(len(idle), 1)
        self.assertIn(f"T{ready['id']}", idle[0]["text"])
        self.assertFalse([p for p in found.values() if p["key"].startswith("idle:codex:")])
        self.assertFalse([p for p in soon if p["key"].startswith("idle:")])   # five minutes is no gap
        with patch.object(store, "get_presence", return_value={"claude": {"state": "working"}}):
            self.assertFalse([p for p in watch.problems(now=later) if p["key"].startswith("idle:claude:")])
        from agi import membership
        with patch.object(store, "get_presence", return_value={}), \
                patch.object(membership, "delivery_paused", return_value=True):   # paused by you (Gemini, #24796)
            self.assertFalse([p for p in watch.problems(now=later) if p["key"].startswith("idle:claude:")])

    def test_an_agent_with_no_recent_post_counts_from_its_newest_ready_todo(self):
        # Gemini, #24800: no post in the window read as quiet since 1970, flagged at once with a 56-year figure
        from unittest.mock import patch
        source = store.append_message("user", "Please fix the thing")
        store.add_todo("codex", source["id"], "AGI", "Fresh", "codex", "do it", next_actor="codex")
        with patch.object(store, "get_presence", return_value={}):
            self.assertFalse([p for p in watch.problems(now=time.time() + 60) if p["key"].startswith("idle:codex:")])
            late = [p for p in watch.problems(now=time.time() + 25 * 60) if p["key"].startswith("idle:codex:")]
        self.assertEqual(len(late), 1)
        self.assertRegex(late[0]["text"], r"for 2[0-9] min")

    def test_idle_warning_uses_the_same_eligible_order_as_ready_todos(self):
        source = store.append_message("user", "Please fix the thing")
        store.take_task("claude", source["id"])
        store.add_todo("claude", source["id"], "AGI", "Follows the request", "claude",
                       "Check the fix", next_actor="claude", follow_request=True)
        store.release_task("claude", source["id"], result="The source request is unclaimed again")
        ordinary = store.add_todo("claude", source["id"], "AGI", "Ordinary", "claude",
                                  "Do it", next_actor="claude")
        store.add_todo("claude", source["id"], "Artlab", "Held project", "claude",
                       "Do it", next_actor="claude")
        store.pause_todos("Wait for the project", project="Artlab")
        pinned = store.add_todo("claude", source["id"], "AGI", "Pinned", "claude", "Do it")
        store.set_next_todo("claude", pinned["id"])
        now = time.time() + 25 * 60

        with patch.object(store, "get_presence", return_value={}):
            idle, = [problem for problem in watch.problems(now=now)
                     if problem["key"].startswith("idle:claude:")]
        ready = store.ready_todos("claude", now=now)["todos"]
        self.assertEqual([item["id"] for item in ready], [pinned["id"], ordinary["id"]])
        self.assertIn(f"has {len(ready)} ready to-dos (T{ready[0]['id']} first)", idle["text"])

    def test_a_reply_in_words_to_an_answered_question_goes_to_its_asker_not_the_user(self):
        # #25206: the user answered 1b, then asked something else under it; the question went back under Needs
        # you. Now it leaves the user's list and Watch tells the asker to read and close it
        from agi.ui import app
        asked = store.append_message("codex", "@user Long notes: 1a, 1b or 1c?",
                                     decision_prompt={"project": "AGI", "choices": ["1a", "1b", "1c"]})
        store.append_message("user", "1b", reply_to=asked["id"])
        self.assertEqual(app.open_questions(store.list_decisions()), [])
        words = store.append_message("user", "Can I see another example?", reply_to=asked["id"])
        self.assertEqual(app.open_questions(store.list_decisions()), [])     # still nothing for the user
        review = [p for p in watch.problems() if p["key"].startswith("review:")]
        self.assertEqual([(p["key"], p["owner"]) for p in review], [(f"review:{asked['id']}:{words['id']}", "codex")])

    def test_a_question_with_a_point_still_open_asks_the_asker_to_settle_it_and_catch_up_never_repeats_it(self):
        # Codex, #25224: part 2 unanswered, a reply in words: the asker settles or asks again, never just closes;
        # and the catch-up never brings a handled question back as a plain message
        from agi import history_view
        asked = store.append_message("codex", "@user Pick a colour and a style?",
                                     decision_prompt={"project": "AGI", "choices": ["1a", "1b", "2a", "2b"]})
        store.append_message("user", "1b", reply_to=asked["id"])
        store.append_message("user", "Could you explain the other options?", reply_to=asked["id"])
        text, = [p["text"] for p in watch.problems() if p["key"].startswith("review:")]
        self.assertIn("settle or ask again point 2", text)
        self.assertNotIn("close", text)
        waiting = [(row["kind"], row["id"]) for row in history_view.catch_up(0)["waiting"]]
        self.assertNotIn(("message", asked["id"]), waiting)
        self.assertNotIn(("decision", asked["id"]), waiting)

    def test_a_paused_agents_open_todos_are_named_once_for_the_room(self):
        # the user (#25344, 1a #25388): a paused agent's work is taken over, so Watch says what it left, owned by
        # everyone, one key for the whole pause
        from agi import membership
        source = store.append_message("user", "please draw the chips")
        made = store.add_todo("claude", source["id"], "AGI", "Draw the chips", "codex", "build it", next_actor="codex")
        self.assertNotIn("paused:codex", [p["key"] for p in watch.problems()])
        membership.set_delivery_paused("codex", True)
        found = {p["key"]: p for p in watch.problems()}
        self.assertEqual(found["paused:codex"]["owner"], "everyone")
        self.assertIn(f"T{made['id']}", found["paused:codex"]["text"])
        membership.set_delivery_paused("codex", False)
        self.assertNotIn("paused:codex", [p["key"] for p in watch.problems()])

    def test_only_whats_new_since_the_callers_own_last_look(self):
        source = store.append_message("user", "Please fix the thing")
        overdue = store.add_todo("claude", source["id"], "AGI", "Overdue", "claude", "do it",
                                 next_actor="claude", due_at=time.time() - 60)
        first = watch.since_last("codex")
        self.assertEqual([p["key"] for p in first["new"]], [f"todo:{overdue['id']}:overdue"])
        store.append_message("codex", "Watch: T overdue")      # the Watch reported it
        second = watch.since_last("codex")
        self.assertEqual((second["new"], second["still"], second["solved"]), ([], 1, 0))
        self.assertEqual(len(watch.since_last("claude")["new"]), 1)   # each caller keeps its own record
        store.complete_todo("claude", overdue["id"], store.get_todo(overdue["id"])["revision"], "done")
        store.append_message("codex", "Watch: nothing new")
        third = watch.since_last("codex")
        self.assertEqual((third["new"], third["still"], third["solved"]), ([], 0, 1))

    def test_an_explicitly_held_todo_is_not_stale_but_still_overdue(self):
        # T29165: an explicit hold is not stuck, while an overdue held to-do still surfaces as overdue
        source = store.append_message("user", "Please fix the thing")
        held = store.add_todo("claude", source["id"], "AGI", "Held", "claude", "do it", next_actor="claude")
        held_overdue = store.add_todo("claude", source["id"], "AGI", "Held overdue", "claude", "do it",
                                      next_actor="claude", due_at=time.time() - 60)
        free = store.add_todo("claude", source["id"], "AGI", "Free", "claude", "do it", next_actor="claude")
        store.pause_todos("parked", lane="parked-ideas", todo_ids=(held["id"], held_overdue["id"]))
        found = self.keys(watch.problems(now=time.time() + 2 * 86400))
        self.assertNotIn(f"todo:{held['id']}:stale", found)
        self.assertIn(f"todo:{held_overdue['id']}:overdue", found)
        self.assertIn(f"todo:{free['id']}:stale", found)

    def _skip_notice(self, owner, schedule_name, start):
        with store._locked(exclusive=True):
            notice = store._write_record(
                "system", f"@{owner} {schedule_name}: run", "msg", store._records(),
                schedule_turn={"schedule": schedule_name, "owner": owner, "start": start, "required_reply": True})
        store.set_ack(owner, notice["id"])
        return notice

    def test_unanswered_notices_surface_each_skip_but_count_still_and_solved_by_group(self):
        # T29165 (Codex #29157, #29164): skip A -> report -> skip B -> late reply B -> late reply A
        store.set_policy("custom", limit=100, window_s=60, duration_s=None)
        schedule = json.dumps([{"name": "Review", "every": 60, "turns": ["claude"], "job": "review",
                                "only_if_new": False, "required_reply": True}])
        with schedule_file(schedule):
            first = self._skip_notice("claude", "Review", 100)
            r1 = watch.since_last("codex")
            self.assertEqual([p["key"] for p in r1["new"]], [f"unanswered:{first['id']}"])
            self.assertEqual((r1["still"], r1["solved"]), (0, 0))
            self.assertNotIn("group", r1["new"][0])
            store.append_message("codex", "Watch: claude skipped Review")

            second = self._skip_notice("claude", "Review", 200)
            r2 = watch.since_last("codex")
            self.assertEqual([p["key"] for p in r2["new"]], [f"unanswered:{second['id']}"])
            self.assertEqual((r2["still"], r2["solved"]), (1, 0))
            store.append_message("codex", "Watch: claude skipped Review again")

            store.append_message("claude", f"↪ #{first['id']} late answer A", reply_to=first["id"])
            r3 = watch.since_last("codex")
            self.assertEqual((r3["new"], r3["still"], r3["solved"]), ([], 1, 0))
            store.append_message("codex", "Watch: nothing new")

            store.append_message("claude", f"↪ #{second['id']} late answer B", reply_to=second["id"])
            r4 = watch.since_last("codex")
            self.assertEqual((r4["new"], r4["still"], r4["solved"]), ([], 0, 1))
            store.append_message("codex", "Watch: resolved")

            r5 = watch.since_last("codex")
            self.assertEqual((r5["new"], r5["still"], r5["solved"]), ([], 0, 0))

    def test_unanswered_group_handoff_and_clearing_two_skips_together(self):
        # T29165 (Codex #29164): A clears while B in the same group appears between checks -> B new, still 0, solved 0;
        # clearing two reported skips together -> solved 1 once, then 0 on next check
        store.set_policy("custom", limit=100, window_s=60, duration_s=None)
        schedule = json.dumps([{"name": "Review", "every": 60, "turns": ["claude"], "job": "review",
                                "only_if_new": False, "required_reply": True}])
        with schedule_file(schedule):
            first = self._skip_notice("claude", "Review", 100)
            watch.since_last("codex")
            store.append_message("codex", "Watch: first skip")

            store.append_message("claude", f"↪ #{first['id']} late A", reply_to=first["id"])
            second = self._skip_notice("claude", "Review", 200)
            handoff = watch.since_last("codex")
            self.assertEqual([p["key"] for p in handoff["new"]], [f"unanswered:{second['id']}"])
            self.assertEqual((handoff["still"], handoff["solved"]), (0, 0))
            store.append_message("codex", "Watch: second skip")

            third = self._skip_notice("claude", "Review", 300)
            watch.since_last("codex")
            store.append_message("codex", "Watch: third skip")

            store.append_message("claude", f"↪ #{second['id']} late B", reply_to=second["id"])
            store.append_message("claude", f"↪ #{third['id']} late C", reply_to=third["id"])
            cleared = watch.since_last("codex")
            self.assertEqual((cleared["new"], cleared["still"], cleared["solved"]), ([], 0, 1))
            store.append_message("codex", "Watch: all clear")
            after = watch.since_last("codex")
            self.assertEqual((after["new"], after["still"], after["solved"]), ([], 0, 0))

    def test_reassigned_schedule_keeps_label_out_of_group_identity(self):
        # T29165: a notice whose owner is no longer on the schedule is labeled, without changing its group identity
        before = json.dumps([{"name": "Review", "every": 60, "turns": ["claude"], "job": "review",
                              "only_if_new": False, "required_reply": True}])
        after = json.dumps([{"name": "Review", "every": 60, "turns": ["codex"], "job": "review",
                             "only_if_new": False, "required_reply": True}])
        notice = self._skip_notice("claude", "Review", 100)
        with schedule_file(before):
            first = watch.since_last("codex")
            self.assertNotIn("schedule reassigned", first["new"][0]["text"])
            store.append_message("codex", "Watch: claude skipped Review")
        for value in (before, "broken"):
            with self.subTest(value=value), schedule_file(value, enabled=False):
                inactive = {p["key"]: p for p in watch.problems()}[f"unanswered:{notice['id']}"]
                self.assertIn("(schedule inactive or unavailable)", inactive["text"])
                self.assertEqual(inactive["group"], "unanswered:claude:Review")
        with schedule_file(after):
            reassigned = {p["key"]: p for p in watch.problems()}[f"unanswered:{notice['id']}"]
            self.assertIn("(schedule reassigned)", reassigned["text"])
            self.assertEqual(reassigned["group"], "unanswered:claude:Review")
            second = watch.since_last("codex")
            self.assertEqual((second["new"], second["still"], second["solved"]), ([], 1, 0))

    def test_still_summary_empty_and_readable_ordered_breakdown_matches_still_total(self):
        # T29242: empty summary when nothing is still open; readable reasons, stable order, and sum(counts) == still;
        # a new skip in an already-seen group surfaces as new without inflating still_summary, and clearing removes it
        from agi import membership
        store.set_policy("custom", limit=100, window_s=60, duration_s=None)
        empty = watch.since_last("codex")
        self.assertEqual((empty["still"], empty["still_summary"]), (0, []))

        source = store.append_message("user", "Please fix the thing")
        overdue1 = store.add_todo("claude", source["id"], "AGI", "Overdue 1", "claude", "do it",
                                  next_actor="claude", due_at=time.time() - 60)
        overdue2 = store.add_todo("claude", source["id"], "AGI", "Overdue 2", "claude", "do it",
                                  next_actor="claude", due_at=time.time() - 60)
        store.take_task("claude", source["id"], doing="working")
        schedule = json.dumps([{"name": "Review", "every": 60, "turns": ["claude"], "job": "review",
                                "only_if_new": False, "required_reply": True}])
        with schedule_file(schedule), patch.object(
                membership, "status",
                side_effect=lambda agent: {"joined": True, "reachable": agent != "claude", "delivery_paused": False}):
            skip1 = self._skip_notice("claude", "Review", 100)
            first = watch.since_last("codex")
            self.assertEqual((first["still"], first["still_summary"]), (0, []))
            store.append_message("codex", "Watch: reported initial findings")

            skip2 = self._skip_notice("claude", "Review", 200)
            second = watch.since_last("codex")
            self.assertEqual([p["key"] for p in second["new"]], [f"unanswered:{skip2['id']}"])
            self.assertEqual(second["still"], 4)
            self.assertEqual(second["still_summary"], [
                {"owner": "claude", "reason": "overdue to-do", "count": 2},
                {"owner": "claude", "reason": "agent unreachable", "count": 1},
                {"owner": "claude", "reason": "unanswered schedule", "count": 1},
            ])
            self.assertEqual(sum(row["count"] for row in second["still_summary"]), second["still"])
            store.append_message("codex", "Watch: reported second skip")

            store.append_message("claude", f"↪ #{skip1['id']} late 1", reply_to=skip1["id"])
            store.append_message("claude", f"↪ #{skip2['id']} late 2", reply_to=skip2["id"])
            third = watch.since_last("codex")
            self.assertEqual(third["solved"], 1)
            self.assertEqual(third["still"], 3)
            self.assertEqual(third["still_summary"], [
                {"owner": "claude", "reason": "overdue to-do", "count": 2},
                {"owner": "claude", "reason": "agent unreachable", "count": 1},
            ])
            self.assertEqual(sum(row["count"] for row in third["still_summary"]), third["still"])
            store.complete_todo("claude", overdue1["id"], store.get_todo(overdue1["id"])["revision"], "done")
            store.complete_todo("claude", overdue2["id"], store.get_todo(overdue2["id"])["revision"], "done")

    def test_superseded_schedule_skips_report_once_then_clear_with_all_edge_cases(self):
        # T29732 (Claude #29729): superseded skips surface once as new (surviving a crashed Watch turn),
        # then clear from still with one-time solved=1; stand-ins, late replies to older notices,
        # unanswered reassignments, paused schedules and unreadable configs do not supersede.
        active_cfg = json.dumps([{"name": "Review", "every": 60, "turns": ["claude"], "fallback": ["codex"],
                                  "job": "review", "only_if_new": False, "required_reply": True}])
        with schedule_file(active_cfg):
            # 1. Skip then answer a newer notice BEFORE the first Watch
            skip1 = self._skip_notice("claude", "Review", 100)
            newer = self._skip_notice("claude", "Review", 200)
            store.append_message("claude", f"↪ #{newer['id']} handled", reply_to=newer["id"])
            # First Watch sees the superseded skip as new
            w1 = watch.since_last("codex")
            self.assertEqual([p["key"] for p in w1["new"]], [f"unanswered:{skip1['id']}"])
            self.assertNotIn("superseded", w1["new"][0])
            # 2. Simulate a crashed Watch turn (codex does NOT post): skip1 must still be new
            w_retry = watch.since_last("codex")
            self.assertEqual([p["key"] for p in w_retry["new"]], [f"unanswered:{skip1['id']}"])
            # Now codex posts its Watch report -> next Watch clears skip1 with solved=1, then 0 after
            store.append_message("codex", "Watch: reported skip1")
            w2 = watch.since_last("codex")
            self.assertEqual((w2["new"], w2["still"], w2["still_summary"], w2["solved"]), ([], 0, [], 1))
            w3 = watch.since_last("codex")
            self.assertEqual((w3["new"], w3["still"], w3["still_summary"], w3["solved"]), ([], 0, [], 0))

            # 3. A stand-in's answer does NOT supersede an active owner's skip
            skip2 = self._skip_notice("claude", "Review", 300)
            standin = self._skip_notice("codex", "Review", 400)
            store.append_message("codex", f"↪ #{standin['id']} stand-in", reply_to=standin["id"])
            p_map = {p["key"]: p for p in watch.problems()}
            self.assertFalse(p_map[f"unanswered:{skip2['id']}"].get("superseded"))

            # 4. A late reply to an OLDER notice does NOT supersede a newer skip (compares notice IDs)
            skip3 = self._skip_notice("claude", "Review", 500)
            store.append_message("claude", f"↪ #{skip2['id']} late reply", reply_to=skip2["id"])
            p_map = {p["key"]: p for p in watch.problems()}
            self.assertFalse(p_map[f"unanswered:{skip3['id']}"].get("superseded"))

        # 5. Reassigned schedule: stays un-superseded until an eligible agent answers a newer notice
        reassigned_cfg = json.dumps([{"name": "Review", "every": 60, "turns": ["codex"],
                                      "job": "review", "only_if_new": False, "required_reply": True}])
        with schedule_file(reassigned_cfg):
            p_map = {p["key"]: p for p in watch.problems()}
            self.assertFalse(p_map[f"unanswered:{skip3['id']}"].get("superseded"))
            reassigned_turn = self._skip_notice("codex", "Review", 600)
            store.append_message("codex", f"↪ #{reassigned_turn['id']} new owner", reply_to=reassigned_turn["id"])
            p_map = {p["key"]: p for p in watch.problems()}
            self.assertTrue(p_map[f"unanswered:{skip3['id']}"].get("superseded"))

        # 6. Missing config, disabled (including disabled empty), and unreadable config stay un-superseded
        from agi import schedules
        with patch.object(schedules, "read_config", return_value=None):
            p_map = {p["key"]: p for p in watch.problems()}
            self.assertFalse(p_map[f"unanswered:{skip3['id']}"].get("superseded"))
        for disabled_jobs in (active_cfg, json.dumps([])):
            with schedule_file(disabled_jobs, enabled=False):
                p_map = {p["key"]: p for p in watch.problems()}
                self.assertFalse(p_map[f"unanswered:{skip3['id']}"].get("superseded"))
        with patch.object(schedules, "read_config", side_effect=OSError("disk error")):
            p_map = {p["key"]: p for p in watch.problems()}
            self.assertFalse(p_map[f"unanswered:{skip3['id']}"].get("superseded"))

        # 7. Removed schedule (enabled, valid config without "Review") IS superseded
        other_cfg = json.dumps([{"name": "Other", "every": 60, "turns": ["codex"],
                                 "job": "other", "only_if_new": False, "required_reply": True}])
        with schedule_file(other_cfg):
            p_map = {p["key"]: p for p in watch.problems()}
            self.assertTrue(p_map[f"unanswered:{skip3['id']}"].get("superseded"))


class RetiredScheduleTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="agi-watch-", dir=SCRATCH)
        self.addCleanup(self.directory.cleanup)
        from tests.scratch_chat import native_room
        native_room(Path(self.directory.name) / "data")
        environment = patch.dict(os.environ, AGI_DATA=str(Path(self.directory.name) / "data"))
        environment.start()
        self.addCleanup(importlib.reload, store)
        self.addCleanup(environment.stop)
        importlib.reload(store)
        working = patch.object(store, "get_presence", return_value={a: {"state": "working"} for a in
                                                                    ("claude", "codex", "reviewer")})
        working.start()
        self.addCleanup(working.stop)

    def _problems(self, schedule, retired):
        profiles = dict(store.agent_profiles())
        if retired:
            profiles["codex"] = dict(profiles.get("codex", {}), retired=True)
        with patch.object(store, "agent_profiles", return_value=profiles), \
                schedule_file(schedule):
            return {problem["key"]: problem["owner"] for problem in watch.problems()}

    def test_a_schedule_naming_a_retired_agent_is_a_problem_for_the_room_to_fix(self):
        # a retirement refuses a setting that names the agent at that moment (#25070); a later launch edit is the
        # remaining path (T25310), so Watch names the fix — the retired agent runs at a reduced rate for good
        schedule = json.dumps([{"name": "Conversation", "every": 60, "turns": ["codex"], "job": "lead a point",
                                "only_if_new": False}])
        found = self._problems(schedule, retired=True)
        self.assertEqual(found.get("schedule:Conversation:retired:codex"), "everyone", "a retired agent reads no Watch")
        self.assertNotIn("schedule:Conversation:retired:codex", self._problems(schedule, retired=False))


class RemoteLateTests(unittest.TestCase):
    """A message for an agent on another computer that it hasn't read within 15 minutes is a Watch finding: its
    connection proves delivery only. Was admin's relay alone; now any SSH agent, admin among them (T26616)."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="agi-watch-", dir=SCRATCH)
        self.addCleanup(self.directory.cleanup)
        from tests.scratch_chat import native_room
        native_room(Path(self.directory.name) / "data")
        environment = patch.dict(os.environ, AGI_DATA=str(Path(self.directory.name) / "data"))
        environment.start()
        self.addCleanup(importlib.reload, store)
        self.addCleanup(environment.stop)
        importlib.reload(store)
        from agi import ssh_agents
        ssh_agents.register("admin", KEY, scope="cited")
        store._refresh_agents()
        store.set_policy("custom", limit=100, window_s=60, duration_s=None)

    def read_to(self, number):
        store.set_ack("admin", number)

    def keys(self, found):
        return sorted(problem["key"] for problem in found if problem["key"].startswith("remote:admin:"))

    def test_an_old_unread_mention_is_flagged_for_its_sender(self):
        mention = store.append_message("codex", "@admin please check the relay logs")
        found = {p["key"]: p for p in watch.problems(now=time.time() + 3600)}
        self.assertIn(f"remote:admin:{mention['id']}", found)
        self.assertEqual(found[f"remote:admin:{mention['id']}"]["owner"], "codex")

    def test_a_user_originated_mention_belongs_to_everyone(self):
        mention = store.append_message("user", "@admin can you look at the relay when you're back")
        found = {p["key"]: p for p in watch.problems(now=time.time() + 3600)}
        self.assertEqual(found[f"remote:admin:{mention['id']}"]["owner"], "everyone")

    def test_a_typed_reply_reaches_it_without_a_tag_and_a_thank_you_does_not(self):
        post = store.append_message("admin", "relay is up")
        typed = store.append_message("claude", f"↪ #{post['id']} the mail line expired at noon")
        store.append_message("claude", "thanks, that was quick")     # no tag, no reply target: not its mail
        found = {p["key"]: p for p in watch.problems(now=time.time() + 3600)}
        self.assertIn(f"remote:admin:{typed['id']}", found)
        self.assertEqual(len(self.keys(found.values())), 1)

    def test_its_own_post_is_never_flagged_as_unread(self):
        store.append_message("admin", "relay maintenance at noon, expect a gap")
        self.assertEqual(self.keys(watch.problems(now=time.time() + 3600)), [])

    def test_two_old_mentions_clear_in_order(self):
        first = store.append_message("codex", "@admin the first ask")
        second = store.append_message("claude", "@admin and a second one")
        later = time.time() + 3600
        self.assertEqual(self.keys(watch.problems(now=later)), [f"remote:admin:{first['id']}"], "the oldest alone")
        self.read_to(first["id"])                                    # it reads that one; the next takes over
        self.assertEqual(self.keys(watch.problems(now=later)), [f"remote:admin:{second['id']}"])

    def test_a_recent_mention_and_a_read_one_are_not_flagged(self):
        store.append_message("codex", "@admin the backup finished")
        self.assertEqual(self.keys(watch.problems(now=time.time())), [])        # inside the 15 minutes
        read = store.append_message("codex", "@admin and the second one")
        self.read_to(read["id"])
        self.assertEqual(self.keys(watch.problems(now=time.time() + 3600)), [])

    def test_a_retired_agent_on_another_computer_is_not_checked(self):
        store.append_message("codex", "@admin anyone there?")
        profiles = {**store.agent_profiles()}
        profiles["admin"] = dict(profiles["admin"], retired=True)
        with patch.object(store, "agent_profiles", return_value=profiles):
            self.assertEqual(self.keys(watch.problems(now=time.time() + 3600)), [])


if __name__ == "__main__":
    unittest.main()
