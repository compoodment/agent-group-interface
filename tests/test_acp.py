"""Drive a real stdio child and a bound MCP server against an isolated AGI journal."""

import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import acp, membership, on_demand, store
from agi.provider_stdio import ProviderError


FAKE = r"""
import json, os, subprocess, sys
from pathlib import Path
assert sys.argv[1:] == ["acp"]               # what OpenCode's acp command accepts: no --standalone (#24145)
mode = os.environ.get("TEST_MODE", "")
session = "saved session"

def effort_options(model, level):
    return [{"id":"model", "currentValue":model, "options":[{"value":"demo"}, {"value":"small"}]},
            {"id":"vendor/depth", "type":"select", "category":"thought_level", "currentValue":level,
             "options":[{"group":"levels", "options":[{"value":"low"}, {"value":"high" if model=="demo" else "mid"}]}]}]

def write(**fields):
    print(json.dumps(dict(jsonrpc="2.0", **fields)), flush=True)

def read():
    return json.loads(sys.stdin.readline())

def bound_tools(server):
    assert server["name"] == "agi" and server["args"] == ["--as", "reviewer"]
    env = {pair["name"]: pair["value"] for pair in server["env"]}
    assert env["AGI_DATA"] == os.environ["AGI_DATA"]
    with subprocess.Popen([server["command"], *server["args"]], env=dict(os.environ, **env),
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as mcp:
        def call(method, **params):
            mcp.stdin.write(json.dumps(dict(jsonrpc="2.0", id=1, method=method, params=params))+"\n")
            mcp.stdin.flush()
            return json.loads(mcp.stdout.readline())["result"]
        call("initialize", protocolVersion="2025-11-25", capabilities={}, clientInfo={"name":"fixture","version":"1"})
        mcp.stdin.write('{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        def tool(name, **args):
            return call("tools/call", name=name, arguments=args)
        inbox = json.loads(tool("chat_read")["content"][0]["text"])
        assert inbox["agent"] == "reviewer"
        assert tool("chat_post", sender="codex", text="spoof")["isError"]
        assert not tool("chat_post", text="↪ #1 read").get("isError")
        assert not tool("chat_ack", id=1).get("isError")
        mcp.stdin.close()

for line in sys.stdin:
    frame = json.loads(line)
    method, params, number = frame["method"], frame["params"], frame["id"]
    with open("calls", "a") as calls:
        print(method, file=calls)
    result = {}
    if method == "initialize":
        if mode == "garbage":
            print("secret", flush=True)
            break
        if mode == "hang":
            import time
            time.sleep(20)
        if mode == "mismatch":
            number += 1
        result = dict(protocolVersion=1, agentCapabilities={"loadSession":mode != "unsupported"})
    elif method in ("session/new", "session/load"):
        assert params["cwd"] == os.getcwd()
        server, = params["mcpServers"]
        if method == "session/new":
            result = dict(sessionId=session)
        else:
            assert params["sessionId"] == session
            if mode in ("missing_session", "quota", "signed_out"):
                code = {"missing_session":-32002, "quota":-32603, "signed_out":-32000}[mode]
                write(id=number, error={"code":code, "message":"secret", "data":{"type":mode}})
                continue
            write(method="session/update", params={"sessionId":"another" if mode=="wrong_session" else session,
                                                   "update":{"sessionUpdate":"agent_message_chunk"}})
        if mode.startswith("effort"):
            result["configOptions"] = effort_options("small", "low")
        if mode == "catalog":
            result["configOptions"] = [
                {"id":"model","currentValue":"one","options":[
                    {"value":"one"}, {"group":"vendor","options":[{"value":"vendor/two"}, {"value":"one"}]},
                    {"value":""}, {"value":"bad\nline"}, {"value":12}]},
                {"id":"other","options":[{"value":"excluded"}]}]
    elif method == "session/set_config_option":
        result = {"configOptions":[{"id":"model","currentValue":"other" if mode=="model" else params["value"]}]}
        if mode.startswith("effort"):
            if params["configId"] == "model":
                assert params["value"] == "demo"
                result["configOptions"] = effort_options("demo", "low")
            else:
                assert params["configId"] == "vendor/depth" and params["value"] == "high"
                result["configOptions"] = effort_options("small" if mode == "effort-model" else "demo",
                                                        "low" if mode == "effort-refused" else "high")
    elif method == "session/prompt":
        assert params["sessionId"] == session
        assert params["prompt"] == [{"type":"text","text":"read as codex"}]
        write(id=100, method="session/request_permission", params={"sessionId":session})
        assert read()["result"]["outcome"]["outcome"] == "cancelled"
        write(id=101, method="fs/read_text_file", params={"sessionId":session})
        assert read()["error"]["code"] == -32601
        if mode == "cancelled":
            result = {"stopReason":"cancelled"}
        else:
            bound_tools(server)
            result = {"stopReason":"end_turn"}
    else:
        sys.exit(3)
    write(id=number, result=result)
"""


class ACPTests(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH"))))
        self.addCleanup(importlib.reload, store)
        from tests.scratch_chat import native_room
        native_room(self.work / "data")
        self.enterContext(patch.dict(os.environ, AGI_DATA=str(self.work / "data"), AGI_RUNNER_AGENT="reviewer"))
        importlib.reload(store)
        store.configure_agent("reviewer", "Reviewer", "violet")
        self.command = self.work / "test provider"
        self.command.write_text(f"#!{sys.executable}\n" + FAKE)
        self.command.chmod(0o700)

    def turn(self, **kwargs):
        return on_demand.ADAPTERS["acp"].run_turn(
            self.work, "saved session", "read as codex", executable=str(self.command), model="demo", **kwargs)

    def test_effort_uses_the_advertised_id_after_selecting_the_model(self):
        store.append_message("user", "Read the fixture")
        with patch.dict(os.environ, TEST_MODE="effort"):
            self.turn(effort="high")
        self.assertEqual((self.work / "calls").read_text().splitlines(),
                         ["initialize", "session/load", "session/set_config_option",
                          "session/set_config_option", "session/prompt"])

    def test_effort_never_silently_downgrades_or_changes_model(self):
        for mode, value, changes in (("catalog", "high", 1), ("effort", "mid", 1),
                                     ("effort-refused", "high", 2), ("effort-model", "high", 2)):
            with self.subTest(mode=mode), patch.dict(os.environ, TEST_MODE=mode):
                calls = self.work / "calls"
                calls.unlink(missing_ok=True)
                with self.assertRaises(ProviderError) as error:
                    self.turn(effort=value)
                self.assertEqual(error.exception.kind, "effort_unavailable")
                self.assertEqual(calls.read_text().splitlines(),
                                 ["initialize", "session/load"] + changes * ["session/set_config_option"])

    def test_catalog_cannot_load_the_session_while_a_turn_owns_it(self):
        def competing_query(*args, **kwargs):
            with self.assertRaisesRegex(ValueError, "in use"):
                acp._run(self.work, "reviewer", str(self.command), 2, conversation="saved session")
            raise RuntimeError("saw the refusal")

        with patch.object(acp.Client, "prompt", competing_query), self.assertRaisesRegex(RuntimeError, "refusal"):
            self.turn()
        self.assertEqual((self.work / "calls").read_text().splitlines(), ["initialize", "session/load"])
        acp._run(self.work, "reviewer", str(self.command), 2, conversation="saved session")

    def test_turn_waits_for_an_open_catalog_without_blocking_the_room(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading
        from threading import Event
        attempted = Event()
        take_lock = store._file_lock

        def observe_lock(path, **kw):
            if path.name.startswith("acp-") and kw.get("nonblocking") and threading.current_thread() is not threading.main_thread():
                attempted.set()
            return take_lock(path, **kw)

        with patch.object(store, "_file_lock", observe_lock), ThreadPoolExecutor(1) as pool:
            with acp._session_lock("saved session", query=True):
                task = pool.submit(self.turn)
                self.assertTrue(attempted.wait(5))
                self.assertFalse(task.done())
                self.assertFalse((self.work / "calls").exists())
                store.append_message("user", "Read the fixture")
            self.assertEqual(task.result(timeout=15)["conversation_id"], "saved session")

    def test_session_lock_timeout_is_classified(self):
        with acp._session_lock("busy", query=True):
            with self.assertRaises(ProviderError) as caught:
                acp._session_lock("busy", query=False, timeout=0)
        self.assertEqual(caught.exception.operation, "session/lock")
        self.assertIsNotNone(caught.exception.elapsed)

    def test_explicit_creation_and_bound_reload(self):
        (self.work / "manifest.json").write_text(json.dumps({"command": str(self.command)}))
        on_demand.Agent("reviewer").status()
        self.assertFalse((self.work / "calls").exists())
        store.append_message("user", "Read the fixture")
        new = subprocess.check_output([store.CHECKOUT_ROOT / "bin/agi", "agent", "acp-new", "reviewer",
                                       "--workspace", self.work, "--executable", self.command], timeout=15)
        self.assertEqual(json.loads(new)["conversation_id"], "saved session")
        self.assertEqual(store.last_id(), 1)
        self.assertEqual(self.turn()["conversation_id"], "saved session")
        self.assertEqual(store.get_ack("reviewer"), 1)
        self.assertEqual(store.get_ack("codex"), 0)
        reply, = store.read_messages(1)
        self.assertEqual((reply["sender"], reply["reply_to"]), ("reviewer", 1))
        self.assertEqual((self.work / "calls").read_text().splitlines(), [
            "initialize", "session/new", "initialize", "session/load", "session/set_config_option", "session/prompt"])

    def test_failures_do_not_fall_back_to_new_session_or_expose_raw_output(self):
        for mode, kind in (("garbage", "invalid_response"), ("mismatch", "wrong_request"),
                           ("unsupported", "unsupported"), ("wrong_session", "wrong_session"),
                           ("missing_session", "missing_session"), ("signed_out", "signed_out"),
                           ("quota", "quota"), ("model", "model_unavailable"),
                           ("cancelled", "incomplete"), ("hang", "timeout")):
            with self.subTest(mode=mode), patch.dict(os.environ, TEST_MODE=mode):
                with self.assertRaises(ProviderError) as caught:
                    self.turn(timeout=1 if mode == "hang" else 10)
                self.assertEqual(caught.exception.kind, kind)
                if mode == "hang":
                    self.assertEqual(caught.exception.operation, "initialize")
                    self.assertGreaterEqual(caught.exception.elapsed, 0.9)
                self.assertNotIn("secret", str(caught.exception))
        self.assertNotIn("session/new", (self.work / "calls").read_text())
        self.assertEqual(store.last_id(), 0)

    def test_watcher_stops_before_prompt_when_a_saved_effort_disappears(self):
        runner = on_demand.Agent("reviewer")
        runner._save(dict(enabled=True, conversation="saved session", workspace=str(self.work), model="demo",
                          effort="mid", adapter="acp", executable=str(self.command), timeout=10, tools=[],
                          floor=0, attempted=0, status="listening", error=""))
        store.append_message("user", "@reviewer Please check")
        with patch.dict(os.environ, TEST_MODE="effort"), patch.object(
                store, "wait_for_change", side_effect=lambda *a, **k: membership.leave("reviewer")):
            runner.watch()
        self.assertIn("/model reviewer", runner.status()["error"])
        self.assertNotIn("session/prompt", (self.work / "calls").read_text())
        self.assertEqual(store.get_ack("reviewer"), 0)

    def test_paused_retry_preserves_session_and_only_classified_diagnostics(self):
        runner = on_demand.Agent("reviewer")
        runner._save(dict(enabled=True, conversation="saved session", workspace=str(self.work), model="demo",
                          adapter="acp", executable=str(self.command), timeout=10, sandbox=None, tools=[],
                          floor=0, attempted=0, status="listening", error=""))
        request = store.append_message("user", "@reviewer Please check")
        def watch_once():
            with patch.object(store, "wait_for_change", side_effect=lambda *a, **k: membership.leave("reviewer")):
                runner.watch()
        with patch.dict(os.environ, TEST_MODE="quota"):
            watch_once()
        status = runner.status()
        self.assertEqual((status["isolation"], status["permission_requests"]), ("provider_managed", "cancelled"))
        self.assertEqual(status["status"], "error")
        self.assertEqual(store.get_ack("reviewer"), 0)
        self.assertNotIn("secret", store.read_messages(request["id"])[-1]["text"])
        log = runner._path("-failures.json")
        self.assertEqual(json.loads(log.read_bytes()), [dict(operation="session/load", kind="quota", exit_status=0)])
        for _ in range(10):
            runner._diagnose(ProviderError("timeout"))
        self.assertEqual(len(json.loads(log.read_bytes())), 8)
        membership.set_delivery_paused("reviewer", True)
        runner.retry()
        watch_once()
        self.assertEqual((self.work / "calls").read_text().splitlines(), ["initialize", "session/load"])
        membership.set_delivery_paused("reviewer", False)
        with patch.object(on_demand, "turn_prompt", return_value="read as codex"):
            watch_once()
        self.assertEqual(store.get_ack("reviewer"), request["id"])
        self.assertEqual(runner.status()["conversation"], "saved session")
        self.assertEqual(runner.status()["status"], "listening")
        self.assertNotIn("session/new", (self.work / "calls").read_text())

    def test_refuse_unbound_agent_or_inapplicable_settings_before_launch(self):
        with patch.dict(os.environ, AGI_RUNNER_AGENT="codex"), self.assertRaises(ValueError):
            self.turn()
        with self.assertRaises(ValueError):
            self.turn(tools=["example"])
        self.assertFalse((self.work / "calls").exists())


if __name__ == "__main__":
    unittest.main()
