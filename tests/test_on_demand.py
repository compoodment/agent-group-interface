"""Several possible wakes, one Antigravity conversation and one AGI cursor."""

import importlib
from pathlib import Path
import os
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import agent_command, antigravity, bridge, delivery_probe, membership, on_demand, store


CONVERSATION = "b7250fa1-5674-4d9d-b23a-3297d6a86fcd"
SCRATCH = os.environ.get("AGI_SCRATCH")


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="agi-agent-", dir=SCRATCH)
        self.addCleanup(self.directory.cleanup)
        from tests.scratch_chat import native_room
        native_room(Path(self.directory.name) / "data")
        environment = patch.dict(os.environ, AGI_DATA=str(Path(self.directory.name) / "data"))
        environment.start()
        self.addCleanup(importlib.reload, store)
        self.addCleanup(environment.stop)
        importlib.reload(store)
        store.configure_agent("reviewer", "Reviewer", "violet")
        self.agent = on_demand.Agent("reviewer")

    def _listener(self):
        membership.observe("reviewer", CONVERSATION)
        membership.request_join("reviewer", CONVERSATION)
        self.agent._save(dict(
            enabled=True, conversation=CONVERSATION, workspace=self.directory.name, model=None,
            adapter="command", executable="fixture", timeout=10, tools=[],
            floor=0, attempted=0, status="listening", error="", can_test_delivery=True,
        ))

    def test_delivery_test_needs_a_matching_turn_receipt_and_ack(self):
        self._listener()
        earlier = store.append_message("claude", "Unrelated")
        probe = delivery_probe.request("reviewer")
        self.assertEqual(store.get_ack("reviewer"), 0)
        marker, = store.read_messages(earlier["id"])
        self.assertEqual(marker["sender"], "system")
        self.assertEqual(marker["id"], probe["through"])
        self.assertFalse(store.requests_wake(marker, "codex", all_user_messages=True))
        self.assertEqual(delivery_probe.status("reviewer")["state"], "queued")
        with self.assertRaisesRegex(ValueError, "pending"):
            delivery_probe.request("reviewer")

        def turn(workspace, conversation, prompt, **kwargs):
            self.assertEqual(conversation, CONVERSATION)
            self.assertIn(f'at least #{marker["id"]}', prompt)
            self.assertEqual(delivery_probe.status("reviewer")["state"], "sent")
            store.set_ack("reviewer", marker["id"])
            self.assertNotEqual(delivery_probe.status("reviewer")["state"], "confirmed")

        with patch.object(on_demand.agent_command, "run_turn", side_effect=turn) as run, \
                patch.object(store, "wait_for_change", side_effect=StopIteration), self.assertRaises(StopIteration):
            self.agent.watch()
        run.assert_called_once()
        self.assertEqual(delivery_probe.status("reviewer")["state"], "confirmed")
        self.assertEqual(store.last_id(), marker["id"])
        membership.leave("reviewer")
        self.assertEqual(delivery_probe.status("reviewer")["state"], "cancelled")

    def test_delivery_test_rejects_pauses_and_never_follows_a_rejoin(self):
        self._listener()
        membership.set_delivery_paused("reviewer", True)
        with self.assertRaisesRegex(ValueError, "paused"):
            delivery_probe.request("reviewer")
        membership.set_delivery_paused("reviewer", False)
        delivery_probe.request("reviewer")
        membership.leave("reviewer")
        membership.request_join("reviewer", CONVERSATION)
        self.assertIsNone(self.agent._claim_wake())
        self.assertEqual(delivery_probe.status("reviewer")["state"], "cancelled")

    def test_marker_arriving_during_a_scan_is_not_skipped(self):
        self._listener()
        read = store.read_messages

        def concurrent(after):
            delivery_probe.request("reviewer")
            store.append_message("claude", "@reviewer New work")
            return read(after)

        with patch.object(store, "read_messages", side_effect=concurrent):
            self.assertIsNone(self.agent._claim_wake())
        marker, work = read(0)
        self.assertEqual(self.agent._claim_wake()[1:], (0, work["id"], marker["id"]))
        self.assertEqual(delivery_probe.status("reviewer")["state"], "sent")

    def test_expired_delivery_test_cannot_wake_a_runner(self):
        self._listener()
        request = delivery_probe.request("reviewer")
        with patch.object(on_demand.time, "time", return_value=request["expires_at"] + 1):
            self.assertIsNone(self.agent._claim_wake())
            self.assertEqual(delivery_probe.status("reviewer")["state"], "expired")

    def test_delivery_test_missing_ack_fails_once(self):
        self._listener()
        delivery_probe.request("reviewer")
        with patch.object(on_demand.agent_command, "run_turn") as run, \
                patch.object(store, "wait_for_change", side_effect=StopIteration), self.assertRaises(StopIteration):
            self.agent.watch()
        run.assert_called_once()
        self.assertEqual(delivery_probe.status("reviewer")["state"], "failed")
        self.agent.retry()
        self.assertIsNone(self.agent._claim_wake())

    def test_normal_peer_wakes_and_optional_ordinary_user_wakes(self):
        own = store.append_message("reviewer", "@all I handled that.")
        ordinary_user = store.append_message("user", "A different topic")
        mention = store.append_message("claude", "@reviewer Review this")
        all_agents = store.append_message("codex", "@all Any findings?")
        reply = store.append_message("user", f"↪ #{own['id']} Please elaborate")
        quote = store.append_message("claude", "Typing `@reviewer` is an example.")

        self.assertFalse(on_demand.wakes("reviewer", own, all_user_messages=True))
        self.assertFalse(on_demand.wakes("reviewer", ordinary_user, all_user_messages=False))
        self.assertTrue(on_demand.wakes("reviewer", ordinary_user, all_user_messages=True))
        self.assertTrue(on_demand.wakes("reviewer", mention, all_user_messages=False))
        self.assertTrue(on_demand.wakes("reviewer", all_agents, all_user_messages=False))
        self.assertTrue(on_demand.wakes("reviewer", reply, all_user_messages=False))
        self.assertFalse(on_demand.wakes("reviewer", quote, all_user_messages=False))

    def test_watchers_share_addressing_but_only_on_demand_adds_direct_releases(self):
        for row, expected in [
            (dict(sender="claude", kind="msg", text="@codex check"), True),
            (dict(sender="claude", kind="msg", text="`@codex`"), False),
            (dict(sender="user", kind="msg", text="other"), False),
            (dict(sender="system", kind="system", task_revocation=dict(owner="codex")), True),
        ]:
            self.assertEqual(bridge.relevant(row, all_user_messages=False), expected)
            self.assertEqual(on_demand.wakes("codex", row, all_user_messages=False), expected)
        handoff = dict(sender="claude", kind="release", handoff_to="codex")
        self.assertTrue(on_demand.wakes("codex", handoff, all_user_messages=False))
        self.assertFalse(bridge.relevant(handoff, all_user_messages=False))

    def test_wake_persists_before_call_and_waits_for_explicit_retry(self):
        earlier = store.append_message("user", "@reviewer Historical record")
        request = store.append_message("codex", "@reviewer Check this fixture")
        membership.observe("reviewer", CONVERSATION)
        membership.request_join("reviewer", CONVERSATION)
        self.agent._save(dict(
            enabled=True, conversation=CONVERSATION, floor=earlier["id"], attempted=earlier["id"],
            status="listening", error="",
        ))
        paused = membership.set_delivery_paused("reviewer", True)
        self.assertTrue(paused["joined"])
        self.assertEqual(paused["session"], CONVERSATION)
        self.assertIsNone(self.agent._claim_wake())
        self.assertEqual(store.get_ack("reviewer"), 0)
        membership.set_delivery_paused("reviewer", False)
        self.assertEqual(self.agent._claim_wake()[1:], (earlier["id"], request["id"], request["id"]))
        self.assertEqual(self.agent.status()["attempted"], request["id"])
        self.assertEqual(store.get_ack("reviewer"), 0)
        self.assertIsNone(self.agent._claim_wake())
        self.agent._finish("error", "Interrupted")
        self.agent.retry()
        self.assertEqual(self.agent._claim_wake()[2], request["id"])
        store.set_ack("reviewer", request["id"])
        self.assertIsNone(self.agent._claim_wake())
        self.assertEqual(store.get_ack("codex"), 0)

    def test_turn_resumes_only_the_given_id(self):
        workspace = Path(self.directory.name)
        executable = workspace / "agy"
        executable.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            "if sys.argv[1:3] == ['conversations', 'list']:\n"
            f"    print('{CONVERSATION}  Test conversation')\n"
            "    sys.exit(0)\n"
            "conversation = sys.argv[sys.argv.index('--conversation') + 1]\n"
            "if '--model' in sys.argv and sys.argv[sys.argv.index('--model') + 1] == 'unexpected':\n"
            "    conversation = '00000000-0000-0000-0000-000000000000'\n"
            "print(json.dumps({'event': 'result', 'result': {'conversation_id': conversation, 'status': 'SUCCESS'}}))\n"
        )
        executable.chmod(0o700)
        result = antigravity.run_turn(workspace, CONVERSATION, "Read inbox", executable=str(executable))
        self.assertEqual(result["conversation_id"], CONVERSATION)
        with self.assertRaisesRegex(OSError, "conversation is missing"):
            antigravity.run_turn(workspace, "00000000-0000-0000-0000-000000000000", "Read inbox", executable=str(executable))
        with self.assertRaisesRegex(OSError, "different conversation"):
            antigravity.run_turn(workspace, CONVERSATION, "Read inbox", executable=str(executable), model="unexpected")

    def fake_agy(self, body):
        workspace = Path(self.directory.name)
        executable = workspace / "agy"
        executable.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "if sys.argv[1:3] == ['conversations', 'list']:\n"
            f"    print('{CONVERSATION}  Test conversation')\n"
            "    sys.exit(0)\n"
            "if sys.argv[1:2] == ['models']:\n"
            "    print('Fetching available models...')\n"
            "    print('gemini-4-neon-medium\\tGemini 4 Neon (Medium)')\n"
            "    print('claude-sonnet-5-5-high\\tClaude Sonnet 5.5 (High)')\n"
            "    sys.exit(0)\n" + body)
        executable.chmod(0o700)
        return workspace, executable

    def test_a_usage_limit_reads_plainly_and_keeps_the_providers_words_private(self):
        # #25545: a five-hour model limit read as "exit 3"; the cause is named, the provider's text never posted
        workspace, executable = self.fake_agy(
            "conversation = sys.argv[sys.argv.index('--conversation') + 1]\n"
            "print('RESOURCE_EXHAUSTED: quota for project secret-name exceeded', file=sys.stderr)\n"
            "print(json.dumps({'event': 'result', 'result': {'conversation_id': conversation, 'status': 'FAILED'}}))\n"
            "sys.exit(3)\n")
        with self.assertRaises(OSError) as raised:
            antigravity.run_turn(workspace, CONVERSATION, "Read inbox", executable=str(executable))
        said = str(raised.exception)
        self.assertIn("usage limit", said)
        self.assertIn("/model", said)
        self.assertNotIn("secret-name", said)
        # the real signature (Codex, #25605), with no receipt at all on stdout
        workspace, executable = self.fake_agy(
            "print('Error: 5-hour third-party usage limit reached (RESOURCE_EXHAUSTED, code 429)', file=sys.stderr)\n"
            "sys.exit(3)\n")
        with self.assertRaisesRegex(OSError, "usage limit"):
            antigravity.run_turn(workspace, CONVERSATION, "Read inbox", executable=str(executable))
        # an adapter /model can't switch is never pointed at /model (OpenCode, #25643)
        script = Path(self.directory.name) / "limited"
        script.write_text(f"#!{sys.executable}\nimport sys\nprint('usage limit reached', file=sys.stderr)\nsys.exit(3)\n")
        script.chmod(0o700)
        with self.assertRaises(OSError) as plain:
            agent_command.turn_receipt([str(script)], self.directory.name, CONVERSATION, provider="Other", timeout=10)
        self.assertIn("usage limit", str(plain.exception))
        self.assertNotIn("/model", str(plain.exception))
        for other in ("Disk quota exceeded", "Failed to refresh quota: connection reset"):
            with self.subTest(other=other):
                self.assertFalse(agent_command.usage_limited(other), "another failure, not a used-up model")
        workspace, executable = self.fake_agy(
            "print('connection reset', file=sys.stderr)\n"
            "print(json.dumps({'event': 'result', 'result': {'status': 'FAILED'}}))\n"
            "sys.exit(3)\n")
        with self.assertRaisesRegex(OSError, r"did not finish this turn \(exit 3\)"):
            antigravity.run_turn(workspace, CONVERSATION, "Read inbox", executable=str(executable))

    def test_model_for_an_antigravity_agent_lists_agy_models_and_saves_for_the_next_turn_only(self):
        # T25595 (#25599): no restart; a choice is saved and taken by the next turn's --model; choosing never
        # replays a failed or partial turn (Codex, #25592)
        workspace, executable = self.fake_agy("sys.exit(1)\n")
        old = store.append_message("user", "@reviewer earlier")
        self.agent._save(dict(
            enabled=True, conversation=CONVERSATION, workspace=str(workspace), model="gemini-4-neon-medium",
            adapter="antigravity", executable=str(executable), timeout=300, sandbox=True, tools=[],
            floor=old["id"], attempted=old["id"], status="error", error="Antigravity's model hit its usage limit",
        ))
        choices = self.agent.models()
        self.assertEqual(choices.choices, ("gemini-4-neon-medium", "claude-sonnet-5-5-high"))
        self.assertEqual(choices.selected, "gemini-4-neon-medium")
        before = self.agent._state()
        choices.choose("claude-sonnet-5-5-high")
        after = self.agent._state()
        self.assertEqual(after["model"], "claude-sonnet-5-5-high")
        self.assertEqual({k: v for k, v in after.items() if k not in ("model", "effort")},
                         {k: v for k, v in before.items() if k not in ("model", "effort")},
                         "nothing else moves: no replay, the error and its retry stay as they were")
        with self.assertRaisesRegex(ValueError, "offered by this session"):
            self.agent.models().choose("made-up-model")
        # both /who entry points show it as choosable (Codex, #25605)
        self.assertEqual(self.agent.displayed_model(), "claude-sonnet-5-5-high")
        from agi.ui.who_panel import WhoPanel
        row = next(fact for fact in WhoPanel.model_facts(types.SimpleNamespace()) if fact[0] == "reviewer")
        self.assertEqual(row[1:], ("claude-sonnet-5-5-high", "/model reviewer chooses from what its session offers", True))

    def test_command_adapter_keeps_arguments_and_identity_separate(self):
        workspace = Path(self.directory.name)
        executable = workspace / "adapter"
        executable.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            "assert len(sys.argv) == 4\n"
            "assert sys.argv[2] == 'literal prompt $(false)'\n"
            "assert sys.argv[3] == 'test model'\n"
            "assert os.environ['AGI_RUNNER_AGENT'] == 'reviewer'\n"
            "assert os.environ['AGI_MCP_LAUNCHER'].endswith('/bin/agi-mcp')\n"
            "print(json.dumps({'conversation_id': sys.argv[1], 'status': 'SUCCESS'}))\n"
        )
        executable.chmod(0o700)
        with patch.dict(os.environ, AGI_RUNNER_AGENT="reviewer"):
            result = on_demand.ADAPTERS["command"].run_turn(
                workspace, "saved:test", "literal prompt $(false)", executable=str(executable), model="test model"
            )
        self.assertEqual(result["conversation_id"], "saved:test")

    def test_command_adapter_rejects_antigravity_settings_before_launch(self):
        workspace = Path(self.directory.name)
        provider = on_demand.ADAPTERS["command"]
        for settings in (dict(tools=["example"]),):
            with self.subTest(settings=settings):
                with self.assertRaisesRegex(ValueError, "manages its own sandbox and tools"):
                    self.agent.start(workspace, "saved:test", adapter="command", **settings)
                with self.assertRaisesRegex(ValueError, "manages its own sandbox and tools"):
                    provider.run_turn(workspace, "saved:test", "Read inbox", executable="missing", **settings)
        self.assertFalse(self.agent.status()["enabled"])

    def test_invalid_adapter_settings_report_a_failed_wake(self):
        workspace = Path(self.directory.name)
        self.agent._save(dict(
            enabled=True, conversation=CONVERSATION, workspace=str(workspace), model=None,
            adapter="command", executable="missing", timeout=1, sandbox=None, tools=["example"],
            floor=0, attempted=0, status="stopped", error="",
        ))
        request = store.append_message("user", "@reviewer Please check the fixture")
        with patch.object(store, "wait_for_change", side_effect=lambda *args, **kwargs: membership.leave("reviewer")):
            self.agent.watch()
        state = self.agent.status()
        self.assertEqual((state["status"], state["attempted"]), ("error", request["id"]))
        self.assertIn("manages its own sandbox and tools", state["error"])
        self.assertEqual(store.get_ack("reviewer"), 0)
        self.assertEqual(store.get_presence()["reviewer"]["state"], "unknown")
        self.assertEqual(len([m for m in store.read_messages(request["id"])
                              if "could not finish its turn" in m["text"]]), 1)

    def test_unexpected_adapter_exception_keeps_watcher_running(self):
        self.agent._save(dict(
            enabled=True, conversation=CONVERSATION, workspace=self.directory.name, model=None,
            adapter="command", executable="missing", timeout=1, sandbox=None, tools=[],
            floor=0, attempted=0, status="stopped", error="",
        ))
        request = store.append_message("user", "@reviewer Please check the fixture")
        with (patch.object(store, "wait_for_change", side_effect=lambda *args, **kwargs: membership.leave("reviewer")) as idle,
              patch.object(on_demand.ADAPTERS["command"], "run_turn", side_effect=KeyError("vendor data")),
              patch.object(on_demand.traceback, "print_exc") as local_log):
            self.agent.watch()
        idle.assert_called_once()
        local_log.assert_called_once()
        self.assertIn("KeyError", self.agent.status()["error"])
        notice = store.read_messages(request["id"])[-1]["text"]
        self.assertIn("KeyError", notice)
        self.assertNotIn("vendor data", notice)
        self.assertEqual(store.get_ack("reviewer"), 0)

    def test_busy_adapter_retries_the_same_wake_later_without_an_error(self):
        # T24319 (#24313): a launcher waiting for other work answers busy; the messages stay unread, the wake is
        # tried again after a growing wait, and nothing reaches the chat or the status as an error
        from agi.provider_stdio import ProviderError
        self.agent._save(dict(
            enabled=True, conversation=CONVERSATION, workspace=self.directory.name, model=None,
            adapter="command", executable="missing", timeout=1, sandbox=None, tools=[],
            floor=0, attempted=0, status="stopped", error="",
        ))
        request = store.append_message("user", "@reviewer Please check the fixture")
        waits, turns = [], []

        def turn(*args, **kwargs):
            turns.append(self.agent._state()["attempted"])
            if len(turns) < 3:
                raise ProviderError("busy")
            membership.leave("reviewer")
            raise ProviderError("busy")

        with (patch.object(on_demand.Agent, "_back_off", lambda agent, seconds: waits.append(seconds)),
              patch.object(on_demand.ADAPTERS["command"], "run_turn", side_effect=turn)):
            self.agent.watch()
        self.assertEqual(turns, [request["id"]] * 3)          # the same wake each time
        self.assertEqual(waits, [15, 30, 60])                  # longer each time, never a tight loop
        state = self.agent.status()
        self.assertEqual((state["status"], state["error"]), ("listening", ""))
        self.assertEqual(state["attempted"], 0)                # still unread: the next try covers it
        self.assertEqual([m["id"] for m in store.read_messages(0)], [request["id"]])   # no notice in the chat

    def test_busy_keeps_a_delivery_test_for_the_next_try(self):
        # Codex, #24334: a delivery test as the only pending message, busy, then success: the test is confirmed
        from agi.provider_stdio import ProviderError
        self._listener()
        probe = delivery_probe.request("reviewer")
        calls = []

        def turn(workspace, conversation, prompt, **kwargs):
            calls.append(delivery_probe.status("reviewer")["state"])
            if len(calls) == 1:
                raise ProviderError("busy")
            store.set_ack("reviewer", probe["through"])

        waits = []

        def back_off(agent, seconds):
            waits.append(seconds)
            self.assertEqual(delivery_probe.status("reviewer")["state"], "queued")   # waiting, not failed

        with patch.object(on_demand.agent_command, "run_turn", side_effect=turn), \
                patch.object(on_demand.Agent, "_back_off", back_off), \
                patch.object(store, "wait_for_change", side_effect=StopIteration), self.assertRaises(StopIteration):
            self.agent.watch()
        self.assertEqual((calls, waits), (["sent", "sent"], [15]))
        self.assertEqual(delivery_probe.status("reviewer")["state"], "confirmed")

    def test_repeated_busy_keeps_the_first_deadline_and_a_new_test_can_follow(self):
        # Codex, #24347: every retry used to set a fresh deadline, so a busy launcher held Send test forever
        from agi.provider_stdio import ProviderError
        self._listener()
        delivery_probe.request("reviewer")
        clock = [1000.0]
        deadlines = []

        def turn(workspace, conversation, prompt, **kwargs):
            deadlines.append(self.agent._state()["delivery_test"]["expires_at"])
            raise ProviderError("busy")

        def back_off(agent, seconds):
            clock[0] += seconds

        with patch.object(on_demand.time, "time", lambda: clock[0]), \
                patch.object(on_demand.agent_command, "run_turn", side_effect=turn), \
                patch.object(on_demand.Agent, "_back_off", back_off), \
                patch.object(store, "wait_for_change", side_effect=StopIteration), self.assertRaises(StopIteration):
            self.agent.watch()
        self.assertGreaterEqual(len(deadlines), 2)                   # retried, then the expired test stopped it
        self.assertEqual(len(set(deadlines)), 1, deadlines)          # one deadline across every retry
        with patch.object(on_demand.time, "time", lambda: clock[0]):
            self.assertEqual(delivery_probe.status("reviewer")["state"], "expired")
            delivery_probe.request("reviewer")                       # a new test can be sent after it
            self.assertEqual(delivery_probe.status("reviewer")["state"], "queued")

    def test_busy_back_off_returns_at_once_when_already_switched_off(self):
        self.agent._save(dict(enabled=False, status="stopped", error=""))
        with patch.object(store, "wait_for_change", side_effect=AssertionError("waited")):
            self.agent._back_off(60)

    def test_busy_back_off_ends_when_the_runner_is_switched_off(self):
        self._listener()
        started = time.monotonic()
        with patch.object(store, "wait_for_change",
                          side_effect=lambda *a, **k: self.agent._save(dict(enabled=False))):
            self.agent._back_off(60)
        self.assertLess(time.monotonic() - started, 5)

    def test_saved_list_timeout_records_stage_without_provider_text(self):
        import json
        import subprocess
        failure = subprocess.TimeoutExpired("private", 45)
        with patch.object(subprocess, "run", side_effect=failure), self.assertRaises(antigravity.ProviderError) as caught:
            antigravity._check_saved_conversation("agy", self.directory.name, CONVERSATION)
        self.agent._diagnose(caught.exception)
        record, = json.loads(self.agent._path("-failures.json").read_bytes())
        self.assertEqual(record["operation"], "conversations/list")
        self.assertIn("elapsed_ms", record)
        self.assertNotIn("private", str(record))

    def test_timeout_is_visible_once_and_recovery_is_visible(self):
        workspace = Path(self.directory.name)
        executable = workspace / "adapter"
        executable.write_text(f"#!{sys.executable}\nimport time\ntime.sleep(30)\n")
        executable.chmod(0o700)
        self.agent._save(dict(enabled=True, status="working", error=""))
        with self.assertRaisesRegex(OSError, "timed out") as failure:
            on_demand.ADAPTERS["command"].run_turn(
                workspace, "saved:test", "Read inbox", executable=str(executable), timeout=1
            )
        self.agent._finish("error", str(failure.exception))
        self.agent._finish("error", str(failure.exception))
        self.assertEqual(self.agent.status()["status"], "error")
        self.assertEqual(len(store.read_messages(0)), 1)
        self.assertIn("Reviewer", store.read_messages(0)[0]["text"])
        self.agent._finish("listening")
        self.assertEqual(len(store.read_messages(0)), 1)
        self.agent._finish("listening", recovered=True)
        self.agent._finish("listening", recovered=True)
        self.assertEqual(len(store.read_messages(0)), 2)
        self.assertIn("resumed the saved conversation", store.read_messages(0)[1]["text"])

    def test_profiles_and_preferences_survive_backup(self):
        from agi import backup

        store.configure_agent("reader", "Reader", "#a289ff")
        membership.set_all_user_messages("reader", True)
        membership.set_delivery_paused("reader", True)
        first = store.append_message("reviewer", "A different agent")
        root = Path(self.directory.name)
        archive = backup.create(root / "backup.zip")
        self.assertTrue(archive.is_file())
        restored = backup.restore(archive, root / "restored")
        with patch.dict(os.environ, AGI_DATA=str(restored)):
            importlib.reload(store)
            self.assertEqual(store.agent_profiles()["reader"]["label"], "Reader")
            self.assertTrue(membership.delivery_settings("reader")["all_user_messages"])
            self.assertTrue(membership.delivery_paused("reader"))
            self.assertEqual(store.read_messages(first["id"] - 1)[0]["sender"], "reviewer")

    def test_pause_blocks_inbox_reads_during_a_turn(self):
        from agi import codex_mcp

        first = store.append_message("claude", "@reviewer First assignment")
        server = codex_mcp.Server("reviewer")
        self.assertEqual(server.call("chat_read", {})["through"], first["id"])
        membership.set_delivery_paused("reviewer", True)
        second = store.append_message("claude", "@reviewer Work posted during the turn")
        with self.assertRaisesRegex(ValueError, "delivery is paused"):
            server.call("chat_read", {"after": first["id"]})
        self.assertEqual(store.get_ack("reviewer"), 0)
        membership.set_delivery_paused("reviewer", False)
        self.assertEqual(server.call("chat_read", {"after": first["id"]})["through"], second["id"])

    def test_login_restores_same_conversation_and_holds_delivery_while_paused(self):
        root = Path(self.directory.name)
        workspace = root / "workspace"
        workspace.mkdir()
        executable = root / "agy"
        executable.write_text(
            f"#!{sys.executable}\n"
            "import json, re, sys\n"
            "from agi import store\n"
            "if sys.argv[1:3] == ['conversations', 'list']:\n"
            f"    print('{CONVERSATION}  Test conversation')\n"
            "    sys.exit(0)\n"
            "conversation = sys.argv[sys.argv.index('--conversation') + 1]\n"
            "through = int(re.search(r'at least #([0-9]+)', sys.argv[2])[1])\n"
            "reply = store.append_message('reviewer', f'↪ #{through} Handled in {conversation}.')\n"
            "store.set_ack('reviewer', reply['id'])\n"
            "print(json.dumps({'event': 'result', 'result': {'conversation_id': conversation, 'status': 'SUCCESS'}}))\n"
        )
        executable.chmod(0o700)
        old = store.append_message("user", "@reviewer Posted before joining")
        self.agent._save(dict(
            enabled=True, conversation=CONVERSATION, workspace=str(workspace), model=None,
            adapter="antigravity", executable=str(executable), timeout=300, sandbox=True, tools=[],
            floor=old["id"], attempted=old["id"], status="stopped", error="",
        ))
        membership.set_delivery_paused("reviewer", True)

        def wait_until(predicate):
            deadline = time.monotonic() + 10
            while not predicate():
                self.assertLess(time.monotonic(), deadline, "Agent watcher did not reach expected state")
                time.sleep(0.02)

        with patch.dict(os.environ, PATH=f"{root}:{os.environ['PATH']}"):
            on_demand.login_start()
            try:
                wait_until(lambda: membership.status("reviewer")["joined"])
                request = store.append_message("claude", "@reviewer Work to hold until resumed")
                self.assertTrue(membership.status("reviewer")["delivery_paused"])
                self.assertEqual(self.agent.status()["attempted"], old["id"])
                self.assertEqual(store.get_ack("reviewer"), 0)
                membership.set_delivery_paused("reviewer", False)
                wait_until(lambda: store.get_ack("reviewer") > request["id"])
                reply = store.read_messages(request["id"])[0]
                self.assertEqual((reply["sender"], reply["reply_to"]), ("reviewer", request["id"]))
                self.assertIn(CONVERSATION, reply["text"])
                self.assertEqual(membership.status("reviewer")["session"], CONVERSATION)
            finally:
                self.agent.stop()
                wait_until(lambda: not self.agent.status()["running"])


class LockHeldTests(unittest.TestCase):
    """The screen asks whether a runner holds its lock without taking it (#23522): taking it, even briefly, could
    make a runner that starts at that moment find it busy and exit."""

    def test_a_held_lock_is_seen_and_never_taken(self):
        import fcntl
        import subprocess
        with tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH")) as folder:
            path = Path(folder) / "agent-x-runner.lock"
            self.assertFalse(on_demand.lock_held(path))                 # no file: no runner
            path.write_text("")
            self.assertFalse(on_demand.lock_held(path))
            holder = subprocess.Popen([sys.executable, "-I", "-c",
                                       "import fcntl, sys\n"
                                       "f = open(sys.argv[1])\n"
                                       "fcntl.flock(f, fcntl.LOCK_EX)\n"
                                       "print('held', flush=True)\n"
                                       "sys.stdin.readline()\n", str(path)],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(holder.stdout.readline(), "held\n")
                self.assertTrue(on_demand.lock_held(path))
            finally:
                holder.stdin.write("\n")
                holder.stdin.close()
                holder.wait(10)
                holder.stdout.close()
            self.assertFalse(on_demand.lock_held(path))
            with path.open() as stream:                                 # lock_held took nothing: free to take
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch("builtins.open", side_effect=FileNotFoundError()):  # no lock table (#23538)
                self.assertIsNone(on_demand.lock_held(path))


if __name__ == "__main__":
    unittest.main()
