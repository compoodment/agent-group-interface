"""A turn that keeps working runs past any fixed length; only silence ends it (the user, #26334: why pretend an
agent can't do a long task?). Tested on the provider channel with a stand-in provider printing lines on a schedule."""
import sys
import time
import unittest

sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.dirname(__import__("os").path.abspath(__file__))))
from agi.provider_stdio import ProviderError, channel


def provider(*steps):
    """A stand-in provider: for each (pause, text), wait `pause` seconds, then print the line."""
    script = "import sys, time\n" + "".join(
        f"time.sleep({pause}); print({text!r}, flush=True)\n" for pause, text in steps) + "time.sleep(30)\n"
    return [sys.executable, "-c", script]


def read_until_done(io):
    """As a protocol client does: each update it accepts counts as progress."""
    while True:
        line = io.receive()
        if line.get("done"):
            return
        if "update" in line:
            io.heard()


class QuietLimitTests(unittest.TestCase):
    def test_a_turn_that_keeps_reporting_runs_past_the_old_limit(self):
        steady = provider(*[(0.3, '{"update": %d}' % n) for n in range(8)], (0.3, '{"done": true}'))
        started = time.monotonic()
        with channel(steady, ".", 1, quiet=1) as io:
            read_until_done(io)
        self.assertGreater(time.monotonic() - started, 2, "well past the 1 s it would have had before")

    def test_silence_ends_it(self):
        stalls = provider((0.1, '{"update": 1}'), (5, '{"done": true}'))
        started = time.monotonic()
        with self.assertRaises(ProviderError) as caught:
            with channel(stalls, ".", 3, quiet=1) as io:
                read_until_done(io)
        self.assertEqual(caught.exception.kind, "timeout")
        self.assertLess(time.monotonic() - started, 3, "cut after a second of silence, not the startup limit")

    def test_a_running_tool_may_be_quiet_longer(self):
        tool = provider((0.1, '{"update": 1}'), (1.8, '{"done": true}'))
        with channel(tool, ".", 3, quiet=1, tool_quiet=3) as io:
            io.receive()
            io.tools_open = True                # as the ACP client sets it when a tool call starts
            io.heard()
            read_until_done(io)

    def test_a_finished_tool_returns_to_the_ordinary_quiet_limit(self):
        stalls = provider((0.1, '{"update": 1}'), (0.1, '{"update": 2}'), (5, '{"done": true}'))
        started = time.monotonic()
        with self.assertRaises(ProviderError):
            with channel(stalls, ".", 3, quiet=1, tool_quiet=4) as io:
                io.receive()
                io.tools_open = True
                io.heard()
                io.receive()
                io.tools_open = False           # the tool completed
                io.heard()
                read_until_done(io)
        self.assertLess(time.monotonic() - started, 2.5, "the tool's longer allowance ended with the tool")

    def test_a_stopped_agent_ends_its_turn_within_a_second_even_inside_a_quiet_tool(self):
        # Codex, #26347: with no fixed end, stop and replacement must still end a turn at once
        quiet_tool = provider((0.1, '{"update": 1}'), (20, '{"done": true}'))
        stop_at = time.monotonic() + 1
        started = time.monotonic()
        with self.assertRaises(ProviderError) as caught:
            with channel(quiet_tool, ".", 3, quiet=1, tool_quiet=60,
                         keep_going=lambda: time.monotonic() < stop_at) as io:
                io.receive()
                io.tools_open = True
                io.heard()
                read_until_done(io)
        self.assertEqual(caught.exception.kind, "stopped")
        self.assertLess(time.monotonic() - started, 2.5)

    def test_without_a_quiet_limit_the_one_deadline_covers_the_turn(self):
        steady = provider(*[(0.3, '{"update": %d}' % n) for n in range(8)], (0.3, '{"done": true}'))
        with self.assertRaises(ProviderError) as caught:
            with channel(steady, ".", 1) as io:
                read_until_done(io)
        self.assertEqual(caught.exception.kind, "timeout")


class StillWorkingTests(unittest.TestCase):
    def test_a_long_turn_keeps_its_working_status_and_lease_and_stops_renewing_after(self):
        from unittest import mock
        from agi import membership, on_demand, store
        agent = on_demand.Agent.__new__(on_demand.Agent)
        agent.agent = "ollama"
        renewed = []
        with mock.patch.object(on_demand.Agent, "HEARTBEAT_S", 0.1), \
                mock.patch.object(store, "set_presence", lambda *a, **k: renewed.append(("presence", k["ttl"]))), \
                mock.patch.object(membership, "observe", lambda *a, **k: renewed.append(("lease", k["ttl"]))), \
                mock.patch.object(membership, "can_deliver", lambda *a, **k: True):
            with agent._still_working("session", 60):
                time.sleep(0.35)
            during = len(renewed)
            time.sleep(0.3)
        self.assertGreaterEqual(during, 4, "renewed during the turn")
        self.assertEqual(len(renewed), during, "and not after it ended")
        self.assertIn(("presence", 95), renewed)
        self.assertIn(("lease", 110), renewed)


    def test_a_renewal_in_progress_finishes_before_the_turn_ends_and_none_follows(self):
        # Codex, #26360: a heartbeat waking as the turn finishes must not write "working" after it was cleared
        import threading
        from unittest import mock
        from agi import membership, on_demand, store
        agent = on_demand.Agent.__new__(on_demand.Agent)
        agent.agent = "ollama"
        events, entered, release = [], threading.Event(), threading.Event()

        def slow_presence(*args, **kwargs):
            entered.set()
            release.wait(2)                     # the write is still going when the turn ends
            events.append("working")
        with mock.patch.object(on_demand.Agent, "HEARTBEAT_S", 0.05), \
                mock.patch.object(store, "set_presence", slow_presence), \
                mock.patch.object(membership, "observe", lambda *a, **k: None), \
                mock.patch.object(membership, "can_deliver", lambda *a, **k: True):
            context = agent._still_working("s", 60)
            context.__enter__()
            entered.wait(2)
            closing = threading.Thread(target=lambda: (context.__exit__(None, None, None), events.append("ended")))
            closing.start()
            time.sleep(0.1)
            release.set()
            closing.join(2)
            time.sleep(0.2)
        self.assertEqual(events, ["working", "ended"], "the turn ended after the write, and nothing came after")

    def test_a_replaced_session_is_never_marked_working(self):
        from unittest import mock
        from agi import membership, on_demand, store
        agent = on_demand.Agent.__new__(on_demand.Agent)
        agent.agent = "ollama"
        written = []
        with mock.patch.object(on_demand.Agent, "HEARTBEAT_S", 0.05), \
                mock.patch.object(store, "set_presence", lambda *a, **k: written.append(a)), \
                mock.patch.object(membership, "observe", lambda *a, **k: written.append(a)), \
                mock.patch.object(membership, "can_deliver", lambda *a, **k: False):
            with agent._still_working("old session", 60):
                time.sleep(0.3)
        self.assertEqual(written, [])


class CommandProgressTests(unittest.TestCase):
    """command-v1: an adapter may send progress lines before its receipt; one that never does keeps one deadline."""
    SESSION = "0123456789abcdef0123456789abcdef"

    def adapter(self, progress_lines, pause, wrong_id=False):
        import os
        import tempfile
        import shutil
        folder = tempfile.mkdtemp(prefix="agi-adapter-", dir=os.environ.get("AGI_SCRATCH"))
        self.addCleanup(shutil.rmtree, folder, True)
        path = os.path.join(folder, "adapter")
        with open(path, "w") as out:
            out.write(f"""#!{sys.executable}
import json, sys, time
request = json.loads(sys.stdin.readline())
rid = "0" * 32 if {wrong_id!r} else request["id"]
for _ in range({progress_lines}):
    time.sleep({pause})
    print(json.dumps(dict(version=1, id=rid, progress={{"tool_running": False}})), flush=True)
time.sleep({pause})
print(json.dumps(dict(version=1, id=request["id"], result=dict(conversation_id="{self.SESSION}", status="SUCCESS"))),
      flush=True)
""")
        os.chmod(path, 0o700)
        return path

    def turn(self, adapter, timeout=1):
        from agi import command_v1
        return command_v1._request(".", adapter, timeout, "turn", ("conversation_id", "status"), quiet=timeout,
                                   conversation_id=self.SESSION, prompt="x", model=None, mcp_server={})

    def test_progress_lines_carry_a_turn_past_its_old_limit(self):
        started = time.monotonic()
        self.assertEqual(self.turn(self.adapter(8, 0.3))["status"], "SUCCESS")
        self.assertGreater(time.monotonic() - started, 2)

    def test_an_adapter_that_sends_no_progress_keeps_one_deadline(self):
        with self.assertRaises(ProviderError) as caught:
            self.turn(self.adapter(0, 2))
        self.assertEqual(caught.exception.kind, "timeout")

    def test_progress_for_another_request_is_refused(self):
        with self.assertRaises(ProviderError) as caught:
            self.turn(self.adapter(1, 0.1, wrong_id=True))
        self.assertEqual(caught.exception.kind, "invalid_response")


class StreamedTurnTests(unittest.TestCase):
    """Antigravity's stream-json (agy): each new step event is progress; the `result` event is the receipt."""
    SESSION = "4d05a934-c0ab-4f21-98a5-d83427e4601b"

    def agy(self, steps, pause, *, final_pause=None, other_session=False):
        session = "00000000-0000-0000-0000-000000000000" if other_session else self.SESSION
        events = [dict(event="init", init=dict(cwd="."))]
        events += [dict(event="step_update", step_update=dict(conversation_id=session, step_index=n, state="DONE",
                                                              step_type="agent_response")) for n in range(steps)]
        script = "import json, sys, time\n"
        for event in events:
            script += f"time.sleep({pause}); print(json.dumps({event!r}), flush=True)\n"
        script += (f"time.sleep({pause if final_pause is None else final_pause}); print(json.dumps("
                   f"{dict(event='result', result=dict(conversation_id=self.SESSION, status='SUCCESS'))!r}), flush=True)\n")
        return [sys.executable, "-c", script]

    def turn(self, command, timeout=1, keep_going=None):
        from agi import agent_command
        with __import__("unittest").mock.patch.object(agent_command, "provider_command", lambda argv: argv):
            return agent_command.stream_receipt(command, ".", self.SESSION, provider="Antigravity", timeout=timeout,
                                                keep_going=keep_going)

    def test_steps_carry_a_turn_past_its_old_limit(self):
        started = time.monotonic()
        self.assertEqual(self.turn(self.agy(6, 0.4))["status"], "SUCCESS")
        self.assertGreater(time.monotonic() - started, 2)

    def test_silence_ends_it(self):
        with self.assertRaises(ProviderError) as caught:
            self.turn(self.agy(1, 0.1, final_pause=5))
        self.assertEqual(caught.exception.kind, "timeout")

    def test_a_step_from_another_conversation_is_refused(self):
        with self.assertRaisesRegex(OSError, "different conversation"):
            self.turn(self.agy(1, 0.1, other_session=True))

    def test_stopping_the_agent_ends_the_turn_within_a_second(self):
        stop_at = time.monotonic() + 0.5
        started = time.monotonic()
        with self.assertRaises(ProviderError) as caught:
            self.turn(self.agy(40, 0.2), timeout=5, keep_going=lambda: time.monotonic() < stop_at)
        self.assertEqual(caught.exception.kind, "stopped")
        self.assertLess(time.monotonic() - started, 2)


if __name__ == "__main__":
    unittest.main()
