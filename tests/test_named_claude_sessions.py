"""Named Claude sessions resolve to independent AGI participant identities."""

from contextlib import ExitStack
import io
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import membership, store


FIRST = "11111111-1111-4111-8111-111111111111"
SECOND = "22222222-2222-4222-8222-222222222222"
THIRD = "33333333-3333-4333-8333-333333333333"


class NamedClaudeSessionTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        scratch = os.environ.get("AGI_SCRATCH")
        data = Path(stack.enter_context(tempfile.TemporaryDirectory(
            prefix="agi-named-claude-", dir=scratch,
        )))
        stack.enter_context(mock.patch.multiple(
            store, DATA_DIR=data, CHAT_DIR=data / "chat", CURSOR_DIR=data / "cursors",
        ))
        from tests.scratch_chat import native_room
        native_room(data)
        self.data = data
        self.processes = []
        self.addCleanup(self.close_processes)
        store._refresh_participants()

    def register_alias(self):
        return store.configure_agent("reviewer", "Review Claude", "cyan", provider="claude")

    def test_registered_alias_binds_its_exact_claude_session(self):
        self.register_alias()
        bound = membership.bind("reviewer", FIRST)

        self.assertEqual(bound["session"], FIRST)
        self.assertFalse(bound["joined"])
        self.assertEqual(membership.resolve_agent("claude", FIRST), "reviewer")

    def test_bound_agent_names_only_sessions_bound_to_the_room(self):
        # T23790: the hooks run in every Claude session on the machine and must act only for the room's
        self.assertIsNone(membership.bound_agent("claude", FIRST))       # resolve_agent would answer "claude"
        self.assertEqual(membership.resolve_agent("claude", FIRST), "claude")
        membership.observe("claude", FIRST)
        membership.request_join("claude", FIRST)
        self.register_alias()
        membership.bind("reviewer", SECOND)
        self.assertEqual(membership.bound_agent("claude", FIRST), "claude")
        self.assertEqual(membership.bound_agent("claude", SECOND), "reviewer")
        self.assertIsNone(membership.bound_agent("claude", THIRD))
        self.assertIsNone(membership.bound_agent("codex", SECOND))

    def test_selected_or_pending_session_cannot_be_bound_to_another_alias(self):
        membership.observe("claude", FIRST)
        membership.request_join("claude", FIRST)
        membership.observe("claude", SECOND)
        membership.request_join("claude", SECOND)
        self.register_alias()

        with self.assertRaisesRegex(ValueError, "already bound"):
            membership.bind("reviewer", FIRST)
        with self.assertRaisesRegex(ValueError, "already bound"):
            membership.bind("reviewer", SECOND)
        membership.observe("reviewer", SECOND)
        with self.assertRaisesRegex(ValueError, "already bound"):
            membership.request_join("reviewer", SECOND)
        self.assertIsNone(membership.status("reviewer")["session"])
        with mock.patch.object(store, "_atomic_json") as write:
            with self.assertRaisesRegex(ValueError, "already bound"):
                membership._change(membership._read(), "reviewer", membership.EMPTY,
                                   session=SECOND, joined=False, pending=None)
            write.assert_not_called()

    def test_on_demand_ids_remain_scoped_by_participant(self):
        store.configure_agent("reviewer", "Reviewer", "cyan")
        store.configure_agent("writer", "Writer", "blue")
        for agent in ("reviewer", "writer"):
            membership.observe(agent, "shared-conversation-id")
            membership.request_join(agent, "shared-conversation-id")
        self.assertTrue(membership.status("reviewer")["joined"])
        self.assertTrue(membership.status("writer")["joined"])

    def test_unknown_session_fails_closed_when_named_aliases_exist(self):
        self.register_alias()

        with self.assertRaisesRegex(ValueError, "no saved claude session binding"):
            membership.resolve_agent("claude", THIRD)

    def test_channel_identity_checks_actual_and_restart_carried_sessions(self):
        from agi.claude_channel import channel_identity

        self.register_alias()
        membership.bind("reviewer", FIRST)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": FIRST}, clear=False):
            self.assertEqual(channel_identity(), ("reviewer", FIRST))
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": THIRD}, clear=False):
            with self.assertRaisesRegex(ValueError, "no saved claude session binding"):
                channel_identity()
        with mock.patch.dict(os.environ, {
            "CLAUDE_CODE_SESSION_ID": FIRST,
            "AGI_CHANNEL_SESSION": SECOND,
        }, clear=False):
            with self.assertRaisesRegex(ValueError, "does not match"):
                channel_identity()
        with mock.patch.dict(os.environ, {
            "CLAUDE_CODE_SESSION_ID": FIRST,
            "AGI_CHANNEL_SESSION": FIRST,
            "AGI_CHANNEL_AGENT": "claude",
        }, clear=False):
            with self.assertRaisesRegex(ValueError, "different participant"):
                channel_identity()

    def test_binding_loss_holds_then_recovers_once_without_switching_name(self):
        from agi.claude_channel import Channel

        with mock.patch.dict(os.environ, CLAUDE_CODE_SESSION_ID=FIRST):
            channel = Channel(out=io.StringIO())
        self.register_alias()
        membership.bind("reviewer", FIRST)
        self.assertTrue(channel.call_tool("chat_read", {})[1])
        attempts = []

        def repair(delay):
            attempts.append(delay)
            if len(attempts) == 2:
                membership.bind("reviewer", SECOND)
                membership.bind("claude", FIRST)
            if len(attempts) > 2:
                channel.stopping.set()

        with (mock.patch.object(channel.stopping, "wait", side_effect=repair),
              mock.patch.object(store, "wait_for_change", side_effect=lambda *a, **k: channel.stopping.set())):
            channel.watch()
        self.assertEqual(len(attempts), 2)
        self.assertFalse(channel.call_tool("chat_read", {})[1])
        self.assertEqual(channel.agent, "claude")
        notices = [m for m in store.read_messages(0) if m["sender"] == "system"]
        self.assertEqual(len(notices), 1)
        self.assertIn("binding", notices[0]["text"])
        self.assertEqual(store.get_ack("claude"), 0)

    def test_restarted_channel_holds_original_identity_across_a_rebind(self):
        from agi.claude_channel import Channel

        self.register_alias()
        membership.bind("reviewer", FIRST)
        with mock.patch.dict(os.environ, CLAUDE_CODE_SESSION_ID=FIRST, AGI_CHANNEL_RESUMED="1",
                             AGI_CHANNEL_SESSION=FIRST, AGI_CHANNEL_AGENT="claude"):
            channel = Channel(out=io.StringIO())
        self.assertEqual(channel.agent, "claude")
        self.assertTrue(channel.call_tool("chat_read", {})[1])

    def test_activity_and_session_leases_never_overlap(self):
        store.configure_agent("claude-session-one", "One", "cyan", provider="claude")
        membership.observe("claude", "one")
        store.set_presence("claude-session-one", "working")
        membership.observe("claude", "one")
        self.assertEqual(store.get_presence()["claude-session-one"]["state"], "working")

    def test_hot_reload_carries_the_resolved_alias_and_session(self):
        import agi.claude_channel as claude_channel

        self.register_alias()
        membership.bind("reviewer", FIRST)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": FIRST}, clear=False):
            channel = claude_channel.Channel(out=io.StringIO())
        captured = {}
        with (mock.patch.object(claude_channel.os, "execve",
                                side_effect=lambda executable, args, env: captured.update(env)),
              mock.patch.object(claude_channel.sys, "stdout", io.StringIO())):
            channel._restart()
        self.assertEqual(captured["AGI_CHANNEL_SESSION"], FIRST)
        self.assertEqual(captured["AGI_CHANNEL_AGENT"], "reviewer")

    def test_bound_tools_and_acknowledgments_use_the_resolved_alias(self):
        from agi.claude_channel import Channel

        self.register_alias()
        membership.bind("claude", FIRST)
        membership.bind("reviewer", SECOND)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": FIRST}, clear=False):
            default = Channel(out=io.StringIO())
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": SECOND}, clear=False):
            reviewer = Channel(out=io.StringIO())

        _, error = reviewer.call_tool("chat_post", {"text": "posted by the named session"})
        self.assertFalse(error)
        message = store.read_tail(1)[0]
        self.assertEqual((reviewer.agent, message["sender"]), ("reviewer", "reviewer"))
        default.call_tool("chat_ack", {"id": message["id"]})
        self.assertEqual(store.get_ack("claude"), message["id"])
        self.assertEqual(store.get_ack("reviewer"), 0)
        from agi.claude_channel import urgent
        self.assertTrue(urgent({"id": 1, "kind": "msg", "sender": "user", "text": "@all hello"},
                               agent="reviewer"))
        membership.bind("reviewer", THIRD)
        rejected, stale_error = reviewer.call_tool("chat_post", {"text": "old session"})
        self.assertTrue(stale_error)
        self.assertIn("no longer matches", rejected)
        joined, join_error = reviewer.session_tool("chat_join", {})
        self.assertTrue(join_error)
        self.assertIn("no longer matches", joined)

    def test_delivery_probes_are_independent_per_claude_alias(self):
        from agi import delivery_probe

        self.register_alias()
        with self.assertRaisesRegex(ValueError, "Unknown agent"):
            delivery_probe.request("missing")
        for agent, session in (("claude", FIRST), ("reviewer", SECOND)):
            membership.bind(agent, session)
            membership.observe(agent, session)
            membership.request_join(agent, session)
        one = delivery_probe.request("claude")
        two = delivery_probe.request("reviewer")
        self.assertNotEqual(one["id"], two["id"])
        self.assertEqual(delivery_probe.status("claude")["session"], FIRST)
        self.assertEqual(delivery_probe.status("reviewer")["session"], SECOND)
        delivery_probe.take_pending(SECOND, membership.status("reviewer")["revision"], "reviewer")
        delivery_probe.confirm(SECOND, two["id"], "reviewer")
        self.assertEqual(delivery_probe.status("reviewer")["state"], "confirmed")
        self.assertEqual(delivery_probe.status("claude")["state"], "queued")

    def test_cli_register_and_bind_selects_a_named_claude_session(self):
        from contextlib import redirect_stdout
        from agi import cli

        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["participant", "register", "reviewer", "--provider", "claude",
                                       "--label", "Reviewer", "--colour", "cyan"]), 0)
            self.assertEqual(cli.main(["participant", "bind", "reviewer", FIRST]), 0)
        self.assertEqual(membership.resolve_agent("claude", FIRST), "reviewer")
        membership.observe("reviewer", FIRST)
        membership.request_join("reviewer", FIRST)
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["delivery-test", "reviewer"]), 0)
        self.assertEqual(json.loads(output.getvalue())["state"], "queued")

    def test_ui_identifies_named_claude_by_provider(self):
        from agi.ui import participants

        self.register_alias()
        store.configure_agent("reviewer", "Review Claude", "yellow")
        profile = store.agent_profiles()["reviewer"]
        self.assertEqual(participants.default_colour("reviewer"), "yellow")
        self.assertEqual(participants.provider_look(profile), participants.PROVIDERS["claude"])
        self.assertTrue(participants.start_line("reviewer").startswith("start Review Claude"))
        self.assertTrue(participants.has_delivery_test("reviewer"))
        store.configure_agent("reviewer", "Review Claude", "blue")
        self.assertEqual(store.agent_profiles()["reviewer"]["provider"], "claude")

    def test_login_plan_reopens_each_joined_claude_binding(self):
        from agi import startup

        self.register_alias()
        workspace = self.data / "reviewer-project"
        workspace.mkdir()
        membership.bind("reviewer", SECOND, workspace=str(workspace))
        membership.observe("reviewer", SECOND)
        membership.request_join("reviewer", SECOND, workspace=str(workspace))
        with mock.patch.object(startup.connect, "find", return_value="/clients/claude"):
            plan = list(startup._launch_plan([]))
        reopened = next(item for item in plan if item[0] == "Review Claude (AGI)")
        self.assertEqual(reopened[1][:4], ["/clients/claude", "--resume", SECOND,
                                          "--dangerously-load-development-channels"])
        self.assertEqual(reopened[2], str(workspace))

    def test_backup_keeps_alias_binding_but_detaches_delivery(self):
        from agi import backup

        self.register_alias()
        membership.bind("reviewer", SECOND, workspace=str(self.data.parent))
        membership.observe("reviewer", SECOND)
        membership.request_join("reviewer", SECOND, workspace=str(self.data.parent))
        ack_message = store.append_message("user", "backup marker")
        store.set_ack("reviewer", ack_message["id"])
        archive = backup.create(self.data.parent / f"{self.data.name}-named-session.zip")
        self.addCleanup(archive.unlink, missing_ok=True)
        restored = backup.restore(archive, self.data / "restored")
        with mock.patch.multiple(store, DATA_DIR=restored, CHAT_DIR=restored / "chat",
                                 CURSOR_DIR=restored / "cursors"):
            store._refresh_participants()
            state = membership.status("reviewer")
            self.assertEqual(state["session"], SECOND)
            self.assertFalse(state["joined"])
            self.assertEqual(store.get_ack("reviewer"), ack_message["id"])
            self.assertEqual(membership.resolve_agent("claude", SECOND), "reviewer")

    def _channel_process(self, session):
        env = dict(os.environ, AGI_DATA=str(self.data), CLAUDE_CODE_SESSION_ID=session,
                   CHANNEL_HOLD_MAX_S="5", PYTHONPATH=str(Path(__file__).resolve().parents[1]),
                   PYTHONDONTWRITEBYTECODE="1")
        proc = subprocess.Popen([sys.executable, "-m", "agi.claude_channel"],
                                cwd=Path(__file__).resolve().parents[1], env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True)
        client = _ChannelClient(proc)
        self.processes.append(client)
        return client

    def close_processes(self):
        for client in self.processes:
            client.close()

    def test_two_channels_get_all_and_resume_only_their_own_paused_inbox(self):
        self.register_alias()
        store.configure_agent("writer", "Writing Claude", "blue", provider="claude")
        for agent, session in (("reviewer", FIRST), ("writer", SECOND)):
            membership.bind(agent, session)
        reviewer = self._channel_process(FIRST)
        writer = self._channel_process(SECOND)
        reviewer.start()
        writer.start()

        all_message = store.append_message("user", "@all independently")
        self.assertIn("@all independently", reviewer.notification(10)["params"]["content"])
        self.assertIn("@all independently", writer.notification(10)["params"]["content"])
        membership.set_all_user_messages("reviewer", False)
        membership.set_all_user_messages("writer", False)
        only_reviewer = store.append_message("user", "@reviewer this one is separate")
        self.assertIn("@reviewer this one is separate", reviewer.notification(10)["params"]["content"])
        self.assertIsNone(writer.notification(1.5))

        membership.set_delivery_paused("writer", True)
        first = store.append_message("user", "@all held first")
        second = store.append_message("user", "@all held second")
        reviewer_held = self._collect(reviewer, ("@all held first", "@all held second"), 10)
        self.assertLess(reviewer_held.index("@all held first"), reviewer_held.index("@all held second"))
        self.assertIsNone(writer.notification(1.5))

        membership.set_delivery_paused("writer", False)
        resumed = self._collect(writer, ("@all held first", "@all held second"), 10)
        self.assertLess(resumed.index("@all held first"), resumed.index("@all held second"))
        self.assertEqual(store.get_ack("reviewer"), 0)
        self.assertEqual(store.get_ack("writer"), 0)
        self.assertGreater(second["id"], first["id"])
        self.assertGreater(all_message["id"], 0)
        self.assertGreater(only_reviewer["id"], all_message["id"])

    @staticmethod
    def _collect(client, expected, timeout):
        end = time.monotonic() + timeout
        content = ""
        while time.monotonic() < end:
            notification = client.notification(max(0.01, end - time.monotonic()))
            if notification is None:
                break
            content += "\n" + notification["params"]["content"]
            if all(item in content for item in expected):
                return content
        raise AssertionError(f"Did not receive messages in order: {expected!r}; got {content!r}")


class _ChannelClient:
    def __init__(self, process):
        self.process = process
        self.lines = queue.Queue()
        self.ident = 0
        self.reader = threading.Thread(target=self._pump, daemon=True)
        self.reader.start()

    def _pump(self):
        for line in self.process.stdout:
            try:
                self.lines.put(json.loads(line))
            except json.JSONDecodeError:
                continue

    def _get(self, timeout):
        try:
            return self.lines.get(timeout=timeout)
        except queue.Empty:
            return None

    def request(self, method, params=None, timeout=10):
        self.ident += 1
        ident = self.ident
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": ident,
                                             "method": method, "params": params or {}}) + "\n")
        self.process.stdin.flush()
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            message = self._get(max(0.01, end - time.monotonic()))
            if message is None:
                break
            if message.get("id") == ident:
                return message
        raise AssertionError(f"No reply to {method}")

    def start(self):
        self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                     "clientInfo": {"name": "test", "version": "0"}})
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self.process.stdin.flush()
        result = self.request("tools/call", {"name": "chat_join", "arguments": {}})
        self.assert_joined(result)

    @staticmethod
    def assert_joined(result):
        text = result.get("result", {}).get("content", [{}])[0].get("text", "")
        if "joined" not in text:
            raise AssertionError(f"Channel did not join: {text}")

    def notification(self, timeout):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            message = self._get(max(0.01, end - time.monotonic()))
            if message is None:
                return None
            if message.get("method") == "notifications/claude/channel":
                return message
        return None

    def close(self):
        if self.process.stdin and not self.process.stdin.closed:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait(timeout=2)
        if self.process.stdout and not self.process.stdout.closed:
            self.process.stdout.close()


if __name__ == "__main__":
    unittest.main()
