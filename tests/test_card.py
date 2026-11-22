""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = os.environ.get("AGI_SCRATCH") or "/var/tmp"


class CardTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix="agi-card-", dir=SCRATCH)
        self.env = dict(os.environ, AGI_DATA=self.folder.name, PYTHONPATH=str(ROOT))

    def tearDown(self):
        self.folder.cleanup()

    def agi(self, *args):
        done = subprocess.run([str(ROOT / "bin" / "agi"), *args], env=self.env, cwd=ROOT,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def card(self, agent="claude"):
        done = subprocess.run([sys.executable, "-P", "-m", "agi.card", "--as", agent], env=self.env, cwd=ROOT,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_a_fresh_chat_says_none_everywhere_and_keeps_the_rules(self):
        shown = self.card()
        self.assertIn("Requests you hold: none", shown)
        self.assertIn("To-dos waiting on you (0", shown)
        self.assertIn("Unread for you since #0: none", shown)
        self.assertIn("Rules that keep slipping:", shown)

    def test_it_shows_what_is_held_waiting_and_unread_and_only_for_that_agent(self):
        self.agi("say", "--from", "user", "please make the thing")
        self.agi("take", "--as", "claude", "1")
        self.agi("todo", "add", "--as", "claude", "--owner", "claude", "--source", "1", "--project", "AGI",
                 "--title", "Follow up the thing", "--next-action", "check it", "--next-actor", "claude")
        self.agi("todo", "add", "--as", "codex", "--owner", "codex", "--source", "1", "--project", "AGI",
                 "--title", "Codex's own thing", "--next-action", "do it", "--next-actor", "codex")
        self.agi("say", "--from", "codex", "@claude a question for you")
        self.agi("say", "--from", "codex", "a note for nobody in particular")
        shown = self.card()
        self.assertIn("#1 please make the thing", shown)
        self.assertIn("Follow up the thing", shown)
        self.assertNotIn("Codex's own thing", shown)
        self.assertIn("codex: @claude a question for you", shown)
        self.assertNotIn("nobody in particular", shown)
        self.assertIn("Codex's own thing", self.card("codex"))

    def test_a_reply_to_an_older_message_counts_as_unread(self):

        self.agi("say", "--from", "codex", "which one?")
        self.agi("ack", "--as", "codex", "1")
        self.agi("say", "--from", "user", "↪ #1 the second")
        self.assertIn("user: ↪ #1 the second", self.card("codex"))


if __name__ == "__main__":
    unittest.main()
