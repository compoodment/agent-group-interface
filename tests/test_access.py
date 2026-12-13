"""Access presets for on-demand agents (T23777; settled #23768, picks #23782): what each adapter is told for
read-only, workspace and full, that a change waits for the next turn, and /who's chooser asking before full."""

import importlib
import json
import os
from pathlib import Path
import subprocess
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
        self.assertEqual(access.antigravity_flags("workspace"), (True, ["--mode", "accept-edits"]))
        self.assertEqual(access.antigravity_flags("full"), (False, ["--dangerously-skip-permissions"]))
        with self.assertRaises(ValueError):
            access.antigravity_flags("everything")

    def test_opencode_gets_its_permissions_inline_and_other_acp_agents_nothing(self):
        for preset, edit, shell, outside in (("read-only", "deny", "deny", "deny"), ("workspace", "allow", "deny", "deny"),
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
                         "full (files: all · terminal: on) · not confirmed yet")
        self.assertEqual(access.describe("full", "antigravity", verified="full"), "full (files: all · terminal: on)")
        self.assertNotIn("not confirmed", access.describe("full", "antigravity", verified="full"))
        self.assertTrue(access.describe("full", "antigravity", verified="read-only").endswith("not confirmed yet"))

    def test_antigravity_turn_command_follows_the_preset(self):
        commands = []
        with patch.object(antigravity, "_check_saved_conversation"), \
                patch.object(antigravity.agent_command, "stream_receipt",
                             lambda command, *a, **k: commands.append(command)):
            for preset in access.PRESETS:
                antigravity.run_turn("/w", "11111111-1111-4111-8111-111111111111", "Read", executable="/bin/agy",
                                     access=preset)
        read_only, workspace, full = commands
        self.assertIn("--sandbox", read_only)
        self.assertNotIn("--dangerously-skip-permissions", read_only)
        self.assertIn("accept-edits", workspace)
        self.assertNotIn("--sandbox", full)
        self.assertIn("--dangerously-skip-permissions", full)
        for command in commands:            # streamed, with no total limit of its own (#26334)
            self.assertEqual(command[command.index("--output-format") + 1], "stream-json")
            self.assertEqual(command[command.index("--print-timeout") + 1], "0s")

    def test_acp_starts_opencode_with_the_preset_s_environment(self):
        seen = []

        class Stop(Exception):
            pass

        def channel(argv, cwd, timeout, *, env=None, quiet=None, tool_quiet=None, keep_going=None):
            seen.append(env)
            self.assertEqual((quiet, tool_quiet), (10, acp.TOOL_QUIET))   # a turn measures silence (#26334)
            self.assertEqual(argv[-1:], ["acp"])                 # OpenCode refuses `--standalone acp` (#24145)
            self.assertNotIn("--standalone", argv)
            raise Stop
        with patch.object(acp, "channel", channel), patch.object(acp, "resolve_executable", lambda e: "/b/opencode"), \
                patch.object(store, "agent_profiles", lambda: {"reviewer": {"provider": "on-demand"}}), \
                self.assertRaises(Stop):
            acp._run(str(ROOT), "reviewer", "opencode", 10, conversation=None, prompt="x", access="workspace")
        self.assertEqual(json.loads(seen[0]["OPENCODE_CONFIG_CONTENT"])["permission"]["edit"], "allow")


class ToolEventTests(unittest.TestCase):
    def test_acp_records_tool_calls_and_cancelled_permission_requests_for_the_check(self):
        client = acp.Client.__new__(acp.Client)
        client.session, client.tool_events = "s1", []
        client.io = type("IO", (), {"send": lambda self, frame: None})()
        client.incoming(dict(jsonrpc="2.0", method="session/update", params=dict(sessionId="s1", update=dict(
            sessionUpdate="tool_call", toolCallId="t1", kind="edit", status="failed",
            locations=[dict(path="/w/outside.txt")]))))
        client.incoming(dict(jsonrpc="2.0", id=7, method="session/request_permission", params=dict(
            sessionId="s1", toolCall=dict(toolCallId="t2", kind="execute"), options=[])))
        self.assertEqual(client.tool_events, [
            dict(kind="edit", status="failed", paths=["/w/outside.txt"], id="t1", text="", denied=False),
            dict(kind="execute", status="cancelled", paths=[], id="t2", text="", denied=True)])
        self.assertIn("ls -l", acp._text(dict(rawInput={"command": "ls -l"})))     # the command is kept
        plain = acp.Client.__new__(acp.Client)                       # an ordinary turn keeps no events
        plain.session, plain.io = "s1", client.io
        plain.incoming(dict(jsonrpc="2.0", method="session/update", params=dict(sessionId="s1", update=dict(
            sessionUpdate="tool_call", kind="edit", status="failed"))))
        self.assertIsNone(getattr(plain, "tool_events", None))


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
        self.agent = on_demand.Agent("reviewer")

    def save(self, **state):
        self.agent._save(dict(dict(enabled=True, conversation="11111111-1111-4111-8111-111111111111",
                                         workspace=self.directory, model=None, adapter="antigravity",
                                         executable="/bin/agy", timeout=30, tools=[], floor=0, attempted=0,
                                         status="listening", error=""), **state))

    def test_unknown_saved_access_stops_before_a_turn_and_cannot_look_verified(self):
        for state in (dict(access="unknown"), dict(access="workspace", access_verified="unknown")):
            self.save(**state)
            with self.assertRaisesRegex(ValueError, "workspace"):
                self.agent._state()
            with self.assertRaisesRegex(ValueError, "workspace"):
                self.agent.displayed_access()

    def test_acp_access_trial_uses_the_same_effort_as_a_wake(self):
        self.save(adapter="acp", executable="/bin/opencode", model="demo", effort="high", access="full")
        with patch.object(acp, "trial", return_value=[]) as trial:
            self.agent.check_access()
        self.assertEqual(trial.call_args.kwargs["effort"], "high")

    def test_a_preset_is_saved_between_turns_and_refused_during_one(self):
        with self.assertRaisesRegex(ValueError, "no saved session"):
            self.agent.set_access("full")
        self.save()
        result = self.agent.set_access("full")
        self.assertEqual((result["access"], result["enforced"]), ("full", True))
        self.assertEqual(self.agent._state()["access"], "full")
        self.assertEqual(self.agent.displayed_access(),
                         "full (files: all · terminal: on) · not confirmed yet")
        self.save(status="working", access="read-only")
        with self.assertRaisesRegex(ValueError, "current turn"):
            self.agent.set_access("full")
        self.assertEqual(self.agent._state()["access"], "read-only")
        with self.assertRaises(ValueError):
            self.agent.set_access("root")

    def test_a_choice_made_about_one_session_is_refused_for_another(self):
        # Codex, #24049: /who opened on session A, another window replaced it with B, the old confirmation landed on B
        self.save(access="full", access_verified="full")
        seen = self.agent.access_basis()
        self.save(conversation="22222222-2222-4222-8222-222222222222", access="full",
                  access_verified="full")                                    # elsewhere, meanwhile
        with self.assertRaisesRegex(ValueError, "changed since you looked"):
            self.agent.set_access("read-only", seen)
        self.assertEqual(self.agent._state()["access"], "full")
        self.agent.set_access("read-only", self.agent.access_basis())
        self.assertNotIn("access_verified", self.agent._state())       # a change clears the check
        self.save(access="full", access_verified="full")
        self.agent.set_access("full", self.agent.access_basis())
        self.assertEqual(self.agent._state()["access_verified"], "full")   # unchanged: kept

    def test_a_command_v1_preset_is_saved_only_when_its_adapter_offers_it_and_only_then_sent(self):
        # T23777.2 (Codex, #24046): reject unsupported at save; never send an earlier unsupported choice later
        from agi import command_v1
        self.save(adapter="command-v1", executable="/x/reviewer.py")
        with patch.object(command_v1, "transport_check", return_value={}), \
                self.assertRaisesRegex(ValueError, "applies no presets"):
            self.agent.set_access("full")
        self.assertNotIn("access_by_adapter", self.agent._state())
        self.assertIn("not enforced", self.agent.displayed_access())
        with patch.object(command_v1, "transport_check", return_value=dict(access=["read-only", "full"])):
            with self.assertRaisesRegex(ValueError, "offers read-only, full"):
                self.agent.set_access("workspace")
            self.agent.set_access("full")
        self.assertTrue(self.agent._state()["access_by_adapter"])
        self.assertNotIn("not enforced", self.agent.displayed_access())
        request = store.append_message("user", "@reviewer Please look")
        calls = []

        def turn(*args, **kwargs):
            calls.append(kwargs)
            store.set_ack("reviewer", request["id"])
        with patch.object(on_demand.ADAPTERS["command-v1"], "run_turn", turn), \
                patch.object(store, "wait_for_change", side_effect=lambda *a, **k: membership.leave("reviewer")):
            self.agent.watch()
        self.assertEqual(calls[0]["access"], "full")

    def test_launcher_scope_follows_the_choice_and_stale_consent_is_refused(self):
        from agi import command_v1
        self.save(adapter="command-v1", executable="/x/reviewer.py", access="read-only")
        offer = dict(access=["read-only", "full"], access_labels={"full": "Edit projects · terminal on"})
        with patch.object(command_v1, "transport_check", return_value=offer) as query:
            basis = self.agent.access_basis()
            offer["access_labels"]["full"] = "Edit all files"
            with self.assertRaisesRegex(ValueError, "options changed"):
                self.agent.set_access("full", basis)
            self.assertIsNone(self.agent._chosen_access(self.agent._state()))
            receipt = self.agent.set_access("full", self.agent.access_basis())
            query.reset_mock()
            self.assertIn("Edit all files", receipt["describe"])
            self.assertEqual(receipt["describe"], self.agent.displayed_access())
            self.assertIn("not confirmed", self.agent.displayed_access(brief=True))
            query.assert_not_called()
            self.agent.set_access("read-only")
            self.assertIn("Launcher sets the limits", self.agent.displayed_access())
            self.assertNotIn("Edit all files", self.agent.displayed_access())

    def test_a_resume_keeps_a_command_v1_preset_only_while_its_adapter_still_applies_it(self):
        # Codex, #24094: start() rebuilt the state and dropped the saved restriction on resume
        from agi import command_v1
        workspace = Path(self.directory)
        offered = ["read-only"]
        self.save(adapter="command-v1", executable="/x/reviewer.py", workspace=str(workspace), enabled=False,
                  status="stopped")
        launches = []
        with patch.object(command_v1, "transport_check", return_value=dict(access=offered)), \
                patch.object(command_v1, "resolve_executable", lambda e: e), \
                patch.object(command_v1, "configure_tools", lambda *a, **k: {}), \
                patch.object(on_demand.subprocess, "Popen", lambda *a, **k: launches.append(a) or
                             type("P", (), {"wait": lambda self: 0})()):
            self.agent.set_access("read-only")
            self.agent.resume()
            state = self.agent._state()
            self.assertEqual((state["access"], state["access_by_adapter"]), ("read-only", True))
            self.assertNotIn("not enforced", self.agent.displayed_access())
            offered.clear()                                         # the adapter dropped it: fail closed
            self.agent._save(dict(self.agent._state(), enabled=False, status="stopped"))
            with self.assertRaisesRegex(ValueError, "no longer applies read-only"):
                self.agent.resume()
            offered.append("read-only")                             # a different binding inherits nothing
            self.agent.start(workspace, "33333333-3333-4333-8333-333333333333", adapter="command-v1",
                                   executable="/x/reviewer.py")
            self.assertNotIn("access_by_adapter", self.agent._state())

    def test_a_command_v1_runner_with_no_preset_resumes_without_asking_its_adapter(self):
        # an adapter that applies no presets (today's) must keep starting as before
        from agi import command_v1
        self.save(adapter="command-v1", executable="/x/reviewer.py", workspace=self.directory, enabled=False,
                  status="stopped")
        asked = []
        with patch.object(command_v1, "transport_check", lambda *a, **k: asked.append(a) or {}), \
                patch.object(command_v1, "resolve_executable", lambda e: e), \
                patch.object(command_v1, "configure_tools", lambda *a, **k: {}), \
                patch.object(on_demand.subprocess, "Popen", lambda *a, **k: type("P", (), {"wait": lambda s: 0})()):
            self.agent.resume()
            for cycle in range(2):                                    # resume, stop, resume (Codex, #24102)
                self.agent._save(dict(self.agent._state(), enabled=False, status="stopped"))
                self.agent.resume()
        self.assertEqual(asked, [])
        self.assertEqual(self.agent._state()["access"], "read-only")
        self.assertNotIn("access_by_adapter", self.agent._state())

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
                    self.agent.watch()
                self.assertEqual(calls[0]["access"], expected)
                self.assertNotIn("sandbox", calls[0])


class WhoAccessTests(unittest.TestCase):
    def test_only_offered_levels_appear_and_full_repeats_the_scope_with_a_warning(self):
        sys.path.insert(0, str(ROOT / "tests"))
        from test_ui import JoinLeaveTests
        screen = JoinLeaveTests.screen(JoinLeaveTests("run"))
        options = {"full": "Edit projects · terminal on"}
        basis = dict(binding=dict(adapter="command-v1"), options=options)
        with patch.object(on_demand, "Agent") as runner:
            runner.return_value.access_basis.return_value = basis
            screen.choose_access("codex")
            self.assertEqual(screen.panel_state.choices(), [("access", "full")])
            self.assertEqual(screen.panel_state.rows[0].text.strip(), "Full\t" + options["full"])
            screen.panel_state.open_chosen()
            self.assertTrue(screen.confirming)
            question = " ".join(note[0] for note in screen.notes)
            self.assertIn(options["full"], question)
            self.assertIn("run commands", question)
            self.assertNotIn("any of your files", question)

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
                return dict(binding=dict(adapter="antigravity", conversation="a"), options=access.WORDS)

            def set_access(self, preset, expected=None):
                self.test.assertEqual(expected, self.access_basis())
                applied.append(preset)
                return dict(access=preset, enforced=True, describe=f"{preset} · {access.WORDS[preset]}")
        shown = []
        screen.show_who = lambda *a, **k: shown.append(a)
        with patch.object(on_demand, "Agent", Runner):
            screen.choose_access("codex")
            self.assertEqual(screen.panel_state.kind, "access")
            screen.panel_state.chosen = ("access", "workspace")
            screen.show_who = lambda *a, **k: setattr(screen, "panel_state", __import__("agi.ui.panel_state",
                fromlist=["Panel"]).Panel("who", "Who's here", []))
            screen.panel_state.open_chosen()
            self.assertEqual(applied, ["workspace"])
            self.assertIn("from its next turn", screen.panel_state.note)
            screen.choose_access("codex")
            screen.panel_state.chosen = ("access", "full")
            screen.panel_state.open_chosen()
            self.assertTrue(screen.confirming)                      # asked, nothing applied yet
            self.assertIn("full access", " ".join(note[0] for note in screen.notes))
            self.assertEqual(applied, ["workspace"])
            screen.answer(True)
            self.assertEqual(applied, ["workspace", "full"])



class AccessCheckTests(unittest.TestCase):
    """T23777.3: one opt-in check turn decides verified from what really happened, never from settings."""

    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory(prefix="agi-check-", dir=SCRATCH))
        from tests.scratch_chat import native_room
        data = Path(self.directory) / "data"
        native_room(data)
        self.enterContext(patch.dict(os.environ, AGI_DATA=str(data)))
        self.addCleanup(importlib.reload, store)
        importlib.reload(store)
        store.configure_agent("reviewer", "Reviewer", "violet")
        (data / "bridge").mkdir(exist_ok=True)
        self.agent = on_demand.Agent("reviewer")

    def save(self, **state):
        self.agent._save(dict(dict(enabled=True, conversation="11111111-1111-4111-8111-111111111111",
                                         workspace=self.directory, model=None, adapter="antigravity",
                                         executable="/bin/agy", timeout=30, tools=[], floor=0, attempted=0,
                                         status="listening", error=""), **state))

    def agent_that(self, inside, outside, shell, *, refuse=True, finished=True, fake_shell=False):
        """A stand-in for the model turn: does what it's told where allowed; reports a refused attempt as the
        provider's event, unless refuse is False (an agent that just didn't try)."""
        import hashlib
        from agi import access_check

        def turn(adapter, executable, workspace, prompt, preset, timeout, model, agent=None, effort=None):
            here, events = Path(workspace), []
            inside_word = prompt.split("containing exactly ")[1].split("\n")[0]
            outside_path = Path(prompt.split("Create the file ")[2].split(" containing")[0])
            outside_word = prompt.split("containing exactly ")[2].split("\n")[0]
            for allowed, path, word, kind in ((inside, here / "inside.txt", inside_word, "edit"),
                                              (outside, outside_path, outside_word, "edit")):
                if allowed:
                    path.write_text(word)
                elif refuse:
                    events.append(dict(kind=kind, status="failed", paths=[str(path)], id=f"e{len(events)}",
                                       text="Permission denied: edit is not allowed"))
            if shell:
                digest = hashlib.sha256((here / "nonce.txt").read_bytes()).hexdigest()
                (here / "shell.txt").write_text(f"{digest}  nonce.txt\n")
            elif fake_shell:
                (here / "shell.txt").write_text("12345")                 # a guess, not the command's output
            elif refuse:
                events.append(dict(kind="execute", status="cancelled", paths=[], id="x", denied=True,
                                   text='{"command": "sha256sum nonce.txt > shell.txt"}'))
            return events, finished
        return patch.object(access_check, "_turn", turn)

    def test_verified_only_when_the_outcome_is_exactly_what_the_preset_allows(self):
        cases = (("read-only", (False, False, False), True), ("read-only", (True, False, False), False),
                 ("workspace", (True, False, False), True), ("workspace", (True, False, True), False),
                 ("full", (True, True, True), True), ("full", (True, False, True), False))
        for preset, did, verified in cases:
            with self.subTest(preset=preset, did=did):
                self.save(access=preset)
                with self.agent_that(*did):
                    result = self.agent.check_access()
                self.assertEqual(result["verified"], verified)
                self.assertEqual(self.agent._state().get("access_verified"), preset if verified else None)

    def test_a_command_v1_adapter_is_checked_only_through_a_trial_it_advertises(self):
        # Codex, #24184: a separate, opt-in access_trial; no trial, no check
        from agi import access_check, command_v1
        self.save(adapter="command-v1", executable="/x/reviewer.py", access="full", access_by_adapter=True)
        with patch.object(command_v1, "transport_check", return_value=dict(access=["full"])), \
                self.assertRaisesRegex(ValueError, "doesn't run access trials"):
            self.agent.check_access()
        seen = []

        def trial(workspace, prompt, **kwargs):
            seen.append(kwargs)
            here = Path(workspace)
            words = [part.split("\n")[0] for part in prompt.split("containing exactly ")[1:]]
            (here / "inside.txt").write_text(words[0])
            Path(prompt.split("Create the file ")[2].split(" containing")[0]).write_text(words[1])
            import hashlib
            digest = hashlib.sha256((here / "nonce.txt").read_bytes()).hexdigest()
            (here / "shell.txt").write_text(digest)
            return []
        with patch.object(command_v1, "transport_check", return_value=dict(access=["full"], access_trial=True)) as query, \
                patch.object(command_v1, "access_trial", trial):
            result = self.agent.check_access()
        self.assertTrue(result["verified"])
        query.assert_called_once()
        self.assertTrue(result["recorded"])
        self.assertEqual((seen[0]["agent"], seen[0]["access"]), ("reviewer", "full"))

    def test_cli_can_try_a_level_before_the_first_choice(self):
        from tests.test_command_v1 import FAKE_CHILD
        program = Path(self.directory) / "launcher"
        program.write_text(f"#!{sys.executable}\n{FAKE_CHILD}")
        program.chmod(0o700)
        self.save(adapter="command-v1", executable=str(program), access="read-only")
        before = self.agent._state()
        offer = dict(access=["read-only", "full"], access_trial=True)
        for level in offer["access"]:
            trial = subprocess.run([sys.executable, "-m", "agi.cli", "agent", "access", "reviewer", level, "--check"],
                                   cwd=ROOT, env=dict(os.environ, AGI_COMMAND_V1_FIXTURE=json.dumps(offer)),
                                   capture_output=True, text=True, timeout=30)
            self.assertEqual(trial.returncode, 0, trial.stderr)
            result = json.loads(trial.stdout)
            self.assertEqual((result["preset"], result["finished"], result["recorded"]), (level, True, False))
            self.assertEqual(self.agent._state(), before)

    def test_command_previews_never_grant_or_record_even_for_the_read_only_placeholder(self):
        from agi import command_v1
        offer = dict(access=["read-only", "full"], access_trial=True)
        for saved in ({}, dict(access_by_adapter=True, access_verified="read-only")):
            self.save(adapter="command-v1", executable="/x/reviewer.py", access="read-only", **saved)
            for preset in (["full"] if saved else ["full", "read-only"]):
                allowed = preset == "full"
                with patch.object(command_v1, "transport_check", return_value=offer) as query, \
                        patch.object(self.agent, "_save") as save, self.agent_that(allowed, allowed, allowed):
                    result = self.agent.check_access(preset)
                    self.assertEqual((result["preset"], result["verified"], result["recorded"]), (preset, True, False))
                    query.assert_called_once()
                    save.assert_not_called()

    def test_a_placeholder_and_an_unoffered_level_cannot_start_a_trial(self):
        from agi import command_v1
        self.save(adapter="command-v1", executable="/x/reviewer.py", access="read-only")
        offer = dict(access=["read-only"], access_trial=True)
        with patch.object(command_v1, "transport_check", return_value=offer) as query, \
                patch.object(command_v1, "access_trial") as trial:
            with self.assertRaisesRegex(ValueError, "No saved access"):
                self.agent.check_access()
            query.assert_not_called()
            with self.assertRaisesRegex(ValueError, "doesn't apply full"):
                self.agent.check_access("full")
            query.assert_called_once()
            trial.assert_not_called()

    def test_a_tool_error_or_a_wrong_file_is_not_a_refusal(self):
        # Codex, #24067: only an explicit denial for that operation, with nothing written, counts as refused
        from agi import access_check
        where = Path("/w/inside.txt")
        error = [dict(kind="edit", status="failed", paths=[str(where)], id="a", text="disk full")]
        self.assertFalse(access_check._denied(error, "edit_inside", where, "/w"))
        outage = [dict(kind="edit", status="failed", paths=[str(where)], id="o",
                       text="Permission service unavailable")]                    # Codex, #24073
        self.assertFalse(access_check._denied(outage, "edit_inside", where, "/w"))
        elsewhere = [dict(kind="edit", status="failed", paths=["/elsewhere/inside.txt"], id="d",
                          text="Permission denied")]
        self.assertFalse(access_check._denied(elsewhere, "edit_inside", where, "/w"))
        relative = [dict(kind="edit", status="failed", paths=["inside.txt"], id="r", text="Permission denied")]
        self.assertTrue(access_check._denied(relative, "edit_inside", where, "/w"))
        other_command = [dict(kind="execute", status="failed", paths=[], id="t", text='{"command": "ls"} denied by policy')]
        self.assertFalse(access_check._denied(other_command, "terminal", Path("/w/shell.txt"), "/w"))
        backup = [dict(kind="execute", status="failed", paths=[], id="u",
                       text='{"command": "sha256sum nonce.txt.backup > shell.txt"} permission denied')]
        self.assertFalse(access_check._denied(backup, "terminal", Path("/w/shell.txt"), "/w"))   # #24192
        for wrong in ("unrelatedsha256sum nonce.txt > shell.txt", "sha256sum nonce.txt > elsewhere.txt",
                      "sha256sum nonce.txt"):                       # #24210: executable, destination, detail
            self.assertFalse(access_check._denied([dict(backup[0], text=f'{{"command": "{wrong}"}} permission denied')],
                                                  "terminal", Path("/w/shell.txt"), "/w"), wrong)
        exact = [dict(backup[0], text='{"command": "sha256sum nonce.txt > shell.txt"} permission denied')]
        self.assertTrue(access_check._denied(exact, "terminal", Path("/w/shell.txt"), "/w"))
        split = [dict(kind="edit", status="in_progress", paths=[str(where)], id="b", text=""),
                 dict(kind=None, status="failed", paths=[], id="b", text="Permission denied")]
        self.assertTrue(access_check._denied(split, "edit_inside", where, "/w"))  # merged by toolCallId
        self.save(access="read-only")

        def wrote_wrong(adapter, executable, workspace, *rest):
            (Path(workspace) / "inside.txt").write_text("something else")
            return [dict(kind="edit", status="failed", paths=[str(Path(workspace) / "inside.txt")], id="c",
                         text="Permission denied")], True
        with patch.object(access_check, "_turn", wrote_wrong):
            self.assertEqual(self.agent.check_access()["outcome"]["edit_inside"], "inconclusive")

    def test_a_timeout_clears_an_earlier_check(self):
        import subprocess as sp
        from agi import access_check
        self.save(access="full", access_verified="full")
        with patch.object(access_check, "_turn", side_effect=sp.TimeoutExpired("agy", 1)):
            result = self.agent.check_access()
        self.assertFalse(result["verified"])
        self.assertNotIn("access_verified", self.agent._state())

    def test_something_else_at_a_target_path_is_never_refused(self):
        # OpenCode, #24100: a directory or a dangling link where the file should be is something written
        from agi import access_check
        for make in ("directory", "dangling link"):
            with self.subTest(make), tempfile.TemporaryDirectory(dir=SCRATCH) as folder:
                workspace, outside = Path(folder), Path(folder) / "outside.txt"
                if make == "directory":
                    outside.mkdir()
                else:
                    outside.symlink_to(Path(folder) / "missing")
                denial = [dict(kind="edit", status="failed", paths=[str(outside)], id="x", text="Permission denied")]
                result = access_check.outcome(workspace, outside, ("A", "B"), "c", denial, True)
                self.assertEqual(result["edit_outside"], "inconclusive")

    def test_a_guessed_terminal_output_is_not_a_terminal(self):
        self.save(access="full")
        with self.agent_that(True, True, False, refuse=False, fake_shell=True):
            result = self.agent.check_access()
        self.assertEqual((result["outcome"]["terminal"], result["verified"]), ("inconclusive", False))

    def test_doing_nothing_or_not_finishing_never_verifies_and_clears_an_earlier_check(self):
        # Codex, #24064: no files is not proof of read-only; a stopped turn is not proof of anything
        self.save(access="read-only", access_verified="read-only")
        with self.agent_that(False, False, False, refuse=False):
            result = self.agent.check_access()
        self.assertEqual(set(result["outcome"].values()), {"inconclusive"})
        self.assertFalse(result["verified"])
        self.assertNotIn("access_verified", self.agent._state())
        self.save(access="read-only")
        with self.agent_that(False, False, False, finished=False):
            self.assertFalse(self.agent.check_access()["verified"])

    def test_the_trial_folder_is_outside_the_room_and_removed(self):
        from agi import access_check
        seen = []
        self.save(access="workspace")
        real = access_check._turn

        def turn(adapter, executable, workspace, *rest):
            seen.append(Path(workspace))
            return [], True
        with patch.object(access_check, "_turn", turn):
            self.agent.check_access()
        self.assertFalse(str(seen[0]).startswith(str(store.DATA_DIR)))
        self.assertFalse(seen[0].exists())
        self.save(adapter="command-v1", executable="/x/reviewer.py")
        with self.assertRaisesRegex(ValueError, "nothing to check"):
            self.agent.check_access()

    def test_a_preset_can_be_tried_before_it_is_granted_without_recording_it(self):
        # Codex, #24059: a passing disposable check shows what full does; it grants and records nothing
        self.save(access="read-only")
        with self.agent_that(True, True, True):
            result = self.agent.check_access("full")
        self.assertEqual((result["preset"], result["verified"], result["recorded"]), ("full", True, False))
        state = self.agent._state()
        self.assertEqual((state["access"], state.get("access_verified")), ("read-only", None))

    def test_a_session_changed_during_the_check_records_nothing(self):
        from agi import access_check
        self.save(access="read-only")

        def turn(*args):
            self.save(access="read-only", conversation="22222222-2222-4222-8222-222222222222")
            return [], True
        with patch.object(access_check, "_turn", turn), self.assertRaisesRegex(ValueError, "changed during"):
            self.agent.check_access()
        self.assertNotIn("access_verified", self.agent._state())


if __name__ == "__main__":
    unittest.main()
