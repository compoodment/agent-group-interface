"""The cheap Watch (T24388, the user's #24377): what went wrong, as stable keys, and only what's new per caller."""
import importlib
from pathlib import Path
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import on_demand, store, watch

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


if __name__ == "__main__":
    unittest.main()
