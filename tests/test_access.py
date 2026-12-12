"""Access presets for on-demand participants (T23777; settled #23768, picks #23782): what each adapter is told for
read-only, worktree and full, that a change waits for the next turn, and /who's chooser asking before full."""

import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agi import access, acp, antigravity, membership, on_demand, store  # noqa: E402

SCRATCH = os.environ.get("AGI_SCRATCH")


class PresetTests(unittest.TestCase):
    def test_antigravity_is_sandboxed_unless_full(self):
        self.assertEqual(access.antigravity_flags("read-only"), (True, ["--mode", "auto"]))
        self.assertEqual(access.antigravity_flags("worktree"), (True, ["--mode", "accept-edits"]))
        self.assertEqual(access.antigravity_flags("full"), (False, ["--dangerously-skip-permissions"]))
        with self.assertRaises(ValueError):
            access.antigravity_flags("everything")

    def test_opencode_gets_its_permissions_inline_and_other_acp_agents_nothing(self):
        for preset, edit, shell, outside in (("read-only", "deny", "deny", "deny"), ("worktree", "allow", "deny", "deny"),
                                             ("full", "allow", "allow", "allow")):
            with self.subTest(preset):
                env = access.acp_environment(preset, "/home/me/.local/bin/opencode")
                permission = json.loads(env["OPENCODE_CONFIG_CONTENT"])["permission"]
                self.assertEqual((permission["edit"], permission["bash"], permission["external_directory"]),
                                 (edit, shell, outside))
        self.assertIsNone(access.acp_environment("full", "/usr/bin/other-agent"))
        self.assertIn("not enforced", access.describe("full", "acp", "/usr/bin/other-agent"))
        self.assertIn("not enforced", access.describe("full", "command-v1", "/x/reviewer.py"))
        # requested, never claimed as enforced until a check confirmed it (Codex, #24046)
        self.assertEqual(access.describe("full", "antigravity"),
                         "full requested (files: all · terminal: on) · not checked yet")
        self.assertTrue(access.describe("full", "antigravity", verified="full").endswith("· checked"))
        self.assertTrue(access.describe("full", "antigravity", verified="read-only").endswith("not checked yet"))

    def test_antigravity_turn_command_follows_the_preset(self):
        commands = []
        with patch.object(antigravity, "_check_saved_conversation"), \
                patch.object(antigravity.participant_command, "turn_receipt",
                             lambda command, *a, **k: commands.append(command)):
            for preset in access.PRESETS:
                antigravity.run_turn("/w", "11111111-1111-4111-8111-111111111111", "Read", executable="/bin/agy",
                                     access=preset)
        read_only, worktree, full = commands
        self.assertIn("--sandbox", read_only)
        self.assertNotIn("--dangerously-skip-permissions", read_only)
        self.assertIn("accept-edits", worktree)
        self.assertNotIn("--sandbox", full)
        self.assertIn("--dangerously-skip-permissions", full)

    def test_acp_starts_opencode_with_the_preset_s_environment(self):
        seen = []

        class Stop(Exception):
            pass

        def channel(argv, cwd, timeout, *, env=None):
            seen.append(env)
            self.assertIn("--standalone", argv)                   # its own server, which honours the preset
            raise Stop
        with patch.object(acp, "channel", channel), patch.object(acp, "resolve_executable", lambda e: "/b/opencode"), \
                patch.object(store, "agent_profiles", lambda: {"reviewer": {"provider": "on-demand"}}), \
                self.assertRaises(Stop):
            acp._run(str(ROOT), "reviewer", "opencode", 10, conversation=None, prompt="x", access="worktree")
        self.assertEqual(json.loads(seen[0]["OPENCODE_CONFIG_CONTENT"])["permission"]["edit"], "allow")


class RunnerAccessTests(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory(prefix="agi-access-", dir=SCRATCH))
        from tests.scratch_chat import native_room
        data = Path(self.directory) / "data"
        native_room(data)
        self.enterContext(patch.dict(os.environ, AGI_DATA=str(data)))
        self.addCleanup(importlib.reload, store)
        importlib.reload(store)
        store.configure_agent("reviewer", "Reviewer", "violet")
        self.participant = on_demand.Participant("reviewer")

    def save(self, **state):
        self.participant._save(dict(dict(enabled=True, conversation="11111111-1111-4111-8111-111111111111",
                                         workspace=self.directory, model=None, adapter="antigravity",
                                         executable="/bin/agy", timeout=30, tools=[], floor=0, attempted=0,
                                         status="listening", error=""), **state))

    def test_a_preset_is_saved_between_turns_and_refused_during_one(self):
        with self.assertRaisesRegex(ValueError, "no saved session"):
            self.participant.set_access("full")
        self.save()
        result = self.participant.set_access("full")
        self.assertEqual((result["access"], result["enforced"]), ("full", True))
        self.assertEqual(self.participant._state()["access"], "full")
        self.assertEqual(self.participant.displayed_access(),
                         "full requested (files: all · terminal: on) · not checked yet")
        self.save(status="working", access="read-only")
        with self.assertRaisesRegex(ValueError, "current turn"):
            self.participant.set_access("full")
        self.assertEqual(self.participant._state()["access"], "read-only")
        with self.assertRaises(ValueError):
            self.participant.set_access("root")

    def test_a_choice_made_about_one_session_is_refused_for_another(self):
        # Codex, #24049: /who opened on session A, another window replaced it with B, the old confirmation landed on B
        self.save(access="full", access_verified="full")
        seen = self.participant.access_basis()
        self.save(conversation="22222222-2222-4222-8222-222222222222", access="full",
                  access_verified="full")                                    # elsewhere, meanwhile
        with self.assertRaisesRegex(ValueError, "changed since you looked"):
            self.participant.set_access("read-only", seen)
        self.assertEqual(self.participant._state()["access"], "full")
        self.participant.set_access("read-only", self.participant.access_basis())
        self.assertNotIn("access_verified", self.participant._state())       # a change clears the check
        self.save(access="full", access_verified="full")
        self.participant.set_access("full", self.participant.access_basis())
        self.assertEqual(self.participant._state()["access_verified"], "full")   # unchanged: kept

    def test_the_next_turn_gets_the_preset_and_a_runner_without_one_is_read_only(self):
        for saved, expected in ((None, "read-only"), ("full", "full")):
            with self.subTest(saved=saved):
                state = {} if saved is None else {"access": saved}
                self.save(**state)
                request = store.append_message("user", "@reviewer Please look")
                calls = []

                def turn(*args, **kwargs):
                    calls.append(kwargs)
                    store.set_ack("reviewer", request["id"])
                with patch.object(on_demand.ADAPTERS["antigravity"], "run_turn", turn), \
                        patch.object(store, "wait_for_change",
                                     side_effect=lambda *a, **k: membership.leave("reviewer")):
                    self.participant.watch()
                self.assertEqual(calls[0]["access"], expected)
                self.assertNotIn("sandbox", calls[0])


class WhoAccessTests(unittest.TestCase):
    def test_full_is_asked_first_and_the_others_apply_at_once(self):
        sys.path.insert(0, str(ROOT / "tests"))
        from test_ui import JoinLeaveTests
        holder = JoinLeaveTests("run")
        screen = JoinLeaveTests.screen(holder)
        applied = []

        case = self

        class Runner:
            test = case

            def __init__(self, agent):
                self.agent = agent

            def access_basis(self):
                return {"conversation": "a"}

            def set_access(self, preset, expected=None):
                self.test.assertEqual(expected, {"conversation": "a"})
                applied.append(preset)
                return dict(access=preset, enforced=True, describe=f"{preset} · {access.WORDS[preset]}")
        shown = []
        screen.show_who = lambda *a, **k: shown.append(a)
        with patch.object(on_demand, "Participant", Runner):
            screen.choose_access("codex")
            self.assertEqual(screen.panel_state.kind, "access")
            screen.panel_state.chosen = ("access", "worktree")
            screen.show_who = lambda *a, **k: setattr(screen, "panel_state", __import__("agi.ui.panel_state",
                fromlist=["Panel"]).Panel("who", "Who's here", []))
            screen.panel_state.open_chosen()
            self.assertEqual(applied, ["worktree"])
            self.assertIn("from its next turn", screen.panel_state.note)
            screen.choose_access("codex")
            screen.panel_state.chosen = ("access", "full")
            screen.panel_state.open_chosen()
            self.assertTrue(screen.confirming)                      # asked, nothing applied yet
            self.assertIn("full access", " ".join(note[0] for note in screen.notes))
            self.assertEqual(applied, ["worktree"])
            screen.answer(True)
            self.assertEqual(applied, ["worktree", "full"])


if __name__ == "__main__":
    unittest.main()
