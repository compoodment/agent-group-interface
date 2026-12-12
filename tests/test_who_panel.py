"""/who as one line per agent with each agent's settings (agi/ui/who_panel.py; T22848, the user's 1a, #24262). Moved
out of test_ui.py with the code it checks (T23838 point 1, #24675)."""
import os
from pathlib import Path
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_ui                  # its in-process screen (test_ui.ChipTests.screen), shared by the screen tests
from scratch_chat import setUpModule, tearDownModule  # noqa: F401  (a disposable chat, never the live one)


class WhoTests(unittest.TestCase):
    """/who: a row per agent with how fast it was woken for and handled messages."""

    def screen(self, timings, mode=None, state="idle", todos=None):
        screen = test_ui.ChipTests.screen(self)
        screen.presence, screen.messages, screen.claims = {"claude": {"state": state}}, [], {}
        screen.guard = {"mode": mode, "blocked": mode in ("paused", "wait")}
        screen.todo_list = todos
        return screen

    def patched(self, timings):
        from unittest import mock
        from agi import store
        return (mock.patch.object(store, "get_ack", lambda agent: 0),
                mock.patch.object(store, "wake_timing", lambda agent: timings.get(agent, {}), create=True))

    def rows(self, timings, mode=None, state="idle", todos=None, everything=False):
        """/who's list: one line per agent (T22848, 1a in #24262)."""
        from agi import store
        screen = self.screen(timings, mode, state, todos)
        first, second = self.patched(timings)
        with first, second:
            rows = screen.who()
        if everything:
            return rows
        return {agent: next(row for row in rows if row[0].startswith(f"● {agent.capitalize()}\t")) for agent in store.AGENTS}

    def drawer(self, agent, timings=None, mode=None, state="idle", todos=None):
        """One agent's settings, opened from its line."""
        screen = self.screen(timings or {}, mode, state, todos)
        first, second = self.patched(timings or {})
        with first, second:
            return [(row.text, row.kind) for row in screen.agent_rows(agent)]

    @staticmethod
    def todo(number, owner, title, is_next):
        return {"id": number, "owner": owner, "title": title, "is_next": is_next, "result": None}

    def test_one_line_per_agent_in_the_settled_words(self):
        # the user's 1a (#24262) with the glossary (#24292): state, then the model where AGI knows it (a client
        # chooses its own, said in its settings, so the line fits beside the side panel)
        rows = self.rows({})
        self.assertEqual(rows["claude"], ("● Claude\tlistening", "dim"))
        self.assertEqual(rows["codex"], ("● Codex\tnot joined", "dim"))   # never seen, no contact
        everything = self.rows({}, everything=True)
        self.assertEqual(len(everything), 3)                                  # two agents and you, nothing else
        self.assertTrue(everything[-1][0].startswith("● You\tcolour "))

    def test_each_agent_shows_its_explicit_next_or_that_none_is_set(self):
        # T9036 (#9101-#9102): the idle nudge wakes an agent only for its explicit Next; its settings show which
        todos = [self.todo(41, "claude", "Older one", False), self.todo(42, "claude", "Build the\n  thing", True),
                 self.todo(43, "codex", "Codex's own, not picked", False)]
        self.assertIn(("next: T42 Build the thing", "dim"), self.drawer("claude", todos=todos))
        self.assertIn(("no next set", "dim"), self.drawer("codex", todos=todos))

    def test_someone_elses_next_is_not_an_agents_own(self):
        todos = [self.todo(7, "codex", "Codex's pick", True)]
        self.assertIn(("no next set", "dim"), self.drawer("claude", todos=todos))
        self.assertIn(("next: T7 Codex's pick", "dim"), self.drawer("codex", todos=todos))

    def test_no_next_row_before_the_to_dos_have_loaded(self):
        rows = self.drawer("claude", todos=None)
        self.assertFalse([text for text, _ in rows if "next" in text], rows)      # unknown is not "none set"

    def test_each_agent_gets_its_last_and_slowest_times_in_its_settings(self):
        timings = {"claude": {"last": {"id": 1604, "wake_s": 2, "ack_s": 40},
                              "recent": [{"id": 1600, "wake_s": 1, "ack_s": 180}, {"id": 1604, "ack_s": 40}]}}
        self.assertEqual(self.drawer("claude", timings)[:2],
                         [("listening · 0 unread · spoke not yet", "dim"),
                          ("#1604 queued 2s, handled 40s · slowest of 2 3m", "dim")])
        self.assertEqual(self.rows(timings)["claude"], ("● Claude\tlistening", "dim"))   # not on the line

    def test_a_connection_problem_and_a_missed_wake_are_separate_signals(self):
        # Codex, #24513: a failed connection test made a handled #14 read "a wake was missed" and a queued #15 red
        from unittest import mock
        from agi import store
        from agi.ui import composer
        screen = self.screen({})
        screen.presence = {}
        cases = ((dict(last=dict(id=14, ack_s=4)), "● Test\tchecking…"),
                 (dict(oldest_unacked=dict(id=15, age=900, queued=True)), "● Test\tchecking…"),
                 (dict(oldest_unacked=dict(id=16, age=900, queued=False)), "● Test\tchecking… · #16 unhandled"))
        with mock.patch.object(store, "AGENTS", ("example",)), \
                mock.patch.object(composer.agents, "label", return_value="Test"):
            for timing, text in cases:
                facts = {"example": {"connection": ("delivery test failed", "error"), "timing": timing, "model": None,
                                     "access_brief": None, "acked": 0, "switches": {}}}
                with mock.patch.object(type(screen), "who_facts", lambda self, facts=facts: facts):
                    row = screen.who_rows()[0]
                self.assertEqual((row.text, row.kind), (text, "error"), timing)   # red for the connection only

    def test_secrets_show_by_name_only_and_only_when_granted(self):
        # T24527 (Codex, #24503): configured names, read-only; a bad grants file says so; none, no row
        from unittest import mock
        from agi import secret_run
        for found, shown in ((["github", "npm"], ("Secrets\tgithub, npm", "dim")), ([], None),
                             (ValueError("bad"), ("Secrets\tcan't read the grants file", "dim"))):
            effect = {"side_effect": found} if isinstance(found, Exception) else {"return_value": found}
            with mock.patch.object(secret_run, "configured_names", **effect):
                rows = [row for row in self.drawer("claude") if row[0].startswith("Secrets")]
            self.assertEqual(rows, [shown] if shown else [])

    def test_the_settings_rows_use_the_settled_words(self):
        texts = [text.split("\t")[0] for text, _ in self.drawer("claude")]
        for label in ("Notify on", "Messages", "Model", "Colour"):
            self.assertIn(label, texts)
        for old in ("Delivery", "Your messages"):
            self.assertNotIn(old, texts)

    def test_a_missed_wake_is_red_only_when_a_wake_was_due(self):
        missed = {"claude": {"oldest_unacked": {"id": 1610, "age": 360, "queued": False},
                             "last": {"id": 1604, "ack_s": 40}}}
        self.assertEqual(self.rows(missed)["claude"],
                         ("● Claude\tlistening · #1610 unhandled", "error"))
        self.assertIn(("your #1610 unhandled 6m, not queued", "error"), self.drawer("claude", missed))   # the detail
        self.assertEqual(self.rows(missed, mode="paused")["claude"][1], "dim")   # no wakes while paused
        self.assertEqual(self.rows(missed, state="working")["claude"][1], "dim")  # a turn holds wakes on purpose
        missed["claude"]["oldest_unacked"]["queued"] = True          # queued: it's busy, not lost
        self.assertEqual(self.rows(missed)["claude"][1], "dim")
        self.assertIn("6m, queued", self.drawer("claude", missed)[1][0])
        for age in (30, None):                                        # too recent, or the clock went backwards
            missed["claude"]["oldest_unacked"]["age"] = age
            self.assertIn("#1604 handled 40s", self.drawer("claude", missed)[1][0])




if __name__ == "__main__":
    unittest.main()
