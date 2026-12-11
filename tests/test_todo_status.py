"""T9729: /todo's status line comes from recorded facts only, in Codex's order (#10384)."""
from datetime import datetime
from pathlib import Path
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi.ui import todo_status as status  # noqa: E402

NOW = time.time()


def todo(**fields):
    item = {"id": 10315, "next_actor": "claude", "wait_for": None,
            "updated_at": datetime.fromtimestamp(NOW - 600).astimezone().isoformat()}
    item.update(fields)
    return item


class StatusLine(unittest.TestCase):
    def test_a_running_gate_comes_first(self):
        gate = {"state": "mini_requested", "live": True, "started_at": NOW - 240}
        self.assertEqual(status.line(todo(wait_for="todo:1"), gate=gate, wait_label="T1", now=NOW),
                         "gate running · Mini requested · 4 min")

    def test_a_wait_or_a_choice_outranks_a_finished_gate(self):
        gate = {"state": "integrated", "live": False, "updated_at": NOW - 60}
        self.assertEqual(status.line(todo(wait_for="todo:10141"), gate=gate, wait_label="T10141"),
                         "waiting for T10141")
        self.assertEqual(status.line(todo(next_actor="user"), gate=gate, choices=["25a", "25b"]),
                         "needs your pick: 25a/25b")
        self.assertEqual(status.line(todo(next_actor="user"), gate=gate), "waiting on you")

    def test_a_finished_gate_speaks_for_its_candidate(self):
        passed = {"state": "integrated", "updated_at": NOW}
        self.assertTrue(status.line(todo(), gate=passed).startswith("candidate passed "))
        failed = dict(passed, state="failed")
        self.assertTrue(status.line(todo(), gate=failed).startswith("candidate failed "))

    def test_otherwise_nothing_the_row_already_says(self):
        self.assertEqual(status.line(todo()), "")

    def test_gates_are_matched_by_the_candidates_commit_subject(self):
        subjects = {"a" * 40: "Settings: switches (T10315)", "b" * 40: "Docs (T9609 and T10315)",
                    "c" * 40: "no number here"}
        records = [{"candidate": "a" * 40, "updated_at": 1}, {"candidate": "b" * 40, "updated_at": 2},
                   {"candidate": "c" * 40, "updated_at": 3}, {"candidate": None, "updated_at": 4}]
        found = status.gates_by_todo(records, subjects.get)
        self.assertEqual(found[10315]["candidate"], "b" * 40)               # the newest naming it
        self.assertEqual(found[9609]["candidate"], "b" * 40)
        self.assertEqual(set(found), {9609, 10315})
        live_older = {"candidate": "a" * 40, "updated_at": 1, "live": True}
        finished_newer = {"candidate": "b" * 40, "updated_at": 2, "state": "integrated"}
        self.assertIs(status.gates_by_todo([finished_newer, live_older], subjects.get)[10315], live_older)
        self.assertIs(status.gates_by_todo([live_older, finished_newer], subjects.get)[10315], live_older)

    def test_only_unanswered_questions_count_as_a_pick(self):
        questions = {1: "Two questions (T10343): 25 …", 2: "About T9729: 22a or 22b", 3: "T5 old"}
        decisions = [{"question_id": 1, "choices": ["25a", "25b"], "selections": {}},
                     {"question_id": 2, "choices": ["22a", "22b"], "selections": {}, "review_answer_id": 9},
                     {"question_id": 3, "choices": ["1a"], "selections": {"1": {"choice": "1a"}}},
                     {"question_id": 4, "choices": ["7a", "7b", "8a", "8b"], "selections": {"7": {"choice": "7a"}}}]
        questions[4] = "T4242: two parts"
        self.assertEqual(status.open_choices(decisions, questions.get), {10343: ["25a", "25b"], 4242: ["8a", "8b"]})


class Collecting(unittest.TestCase):
    """The collector end to end, with AGI's readers replaced (the Opus review's test gap, #10499)."""

    def collect(self, todos, messages, records=(), decisions=(), subjects=None, fail=None):
        from pathlib import Path
        from unittest import mock
        from agi import gates, store
        collector = status.Collector(Path("/nonexistent"))
        subjects = subjects or {}
        collector.subject = lambda project, sha: subjects.get(sha)
        with mock.patch.object(gates, "recent", side_effect=fail, return_value=list(records)), \
                mock.patch.object(store, "list_decisions", return_value=list(decisions)), \
                mock.patch.object(store, "read_messages",
                                  side_effect=lambda after, limit: [m for m in messages if m["id"] == after + 1]):
            return collector.lines(todos, now=NOW)

    def test_lines_authors_and_what_names_no_one(self):
        todos = [todo(id=1001, revision=11), todo(id=1002, revision=12, wait_for=None),
                 todo(id=1003, revision=13, result="done")]
        messages = [{"id": 11, "todo_event": {"actor": "codex"}},
                    {"id": 12, "todo_event": {"actor": "claude"}, "todo_ready": True}]   # AGI ended its wait
        records = [{"project": "AGI", "state": "integrated", "candidate": "c" * 40, "updated_at": NOW, "live": False}]
        found = self.collect(todos, messages, records, subjects={"c" * 40: "Fix it (T1001)"})
        self.assertTrue(found[1001].startswith("candidate passed "))
        self.assertEqual(found["by:1001"], "codex")
        self.assertNotIn("by:1002", found)                       # nobody did that: AGI did
        self.assertNotIn(1003, found)                             # done: no line

    def test_a_far_future_time_never_raises(self):
        self.assertEqual(status.clock(10 ** 18), "at an unreadable time")


if __name__ == "__main__":
    unittest.main()
