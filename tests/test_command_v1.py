"""Exercise command-v1 through an executable, with disposable paths and invented identities."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import command_v1, on_demand, store
from agi.provider_stdio import PLAIN, ProviderError


SAVED = "session:Keep This Exact"
FAKE_CHILD = r"""
import json
import os
from pathlib import Path
import sys
import time

fixture = json.loads(os.environ.get("AGI_COMMAND_V1_FIXTURE", "{}"))
print("private provider stderr", file=sys.stderr)
if fixture.get("mode") == "exit_before_request":
    sys.exit(7)
assert len(sys.argv) == 1
request = json.load(sys.stdin)
Path("request.json").write_text(json.dumps(request))
assert request["version"] == 1
assert set(request) == {"version", "id", "verb", "params"}
assert len(request["id"]) == 32

params = request["params"]
results = {
    "transport_check": {},
    "configure_tools": {},
    "new_session": {"conversation_id": "new:demo"},
    "list_sessions": {"conversation_ids": ["new:demo", "session:Keep This Exact"]},
    "turn": {"conversation_id": params.get("conversation_id"), "status": "SUCCESS"},
}
if request["verb"] == "turn" and "access" in params and fixture.get("echo_access", True):
    results["turn"]["access"] = fixture.get("applied", params["access"])     # the preset it says it applied
if request["verb"] == "transport_check":
    results["transport_check"] = {key: fixture[key] for key in ("access", "access_labels", "access_trial")
                                  if key in fixture}
results["access_trial"] = {"status": "SUCCESS", "events": fixture.get("events", [])}
response = {"version": 1, "id": request["id"], "result": results[request["verb"]]}
response.update(fixture.get("frame", {}))
for key in fixture.get("drop", []):
    del response[key]

mode = fixture.get("mode")
if mode == "plain_text":
    print("private provider stdout")
elif mode == "empty":
    pass
elif mode == "oversized":
    for _ in range(65):
        sys.stdout.buffer.write(b"p" * 65536)
    print()
elif mode == "partial":
    print(json.dumps(response), end="")
else:
    print(json.dumps(response), flush=True)
    if mode == "second_frame":
        print(json.dumps(response))
    elif mode == "trailing_bytes":
        print("private provider stdout", end="")
    elif mode == "exit_after_frame":
        sys.exit(7)
    elif mode == "hang_after_frame":
        os.close(sys.stdout.fileno())
        time.sleep(20)
"""


class CommandV1Tests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="agi-command-v1-", dir=os.environ.get("AGI_SCRATCH"))
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "selected workspace"
        self.workspace.mkdir()
        self.executable = self.root / "selected helper"
        self.executable.write_text(f"#!{sys.executable}\n{FAKE_CHILD}", encoding="utf-8")
        self.executable.chmod(0o700)
        self.profiles = patch.object(store, "agent_profiles", return_value={"reviewer": {"provider": "on-demand"}})
        self.profiles.start()
        self.addCleanup(self.profiles.stop)
        self.data = self.root / "disposable data"
        data_patch = patch.object(store, "DATA_DIR", self.data)
        data_patch.start()
        self.addCleanup(data_patch.stop)

    def request(self):
        return json.loads((self.workspace / "request.json").read_text())

    def check_transport(self, **kwargs):
        return command_v1.transport_check(self.workspace, executable=self.executable, **kwargs)

    def turn(self, prompt="Read the inbox.", **kwargs):
        return command_v1.run_turn(self.workspace, SAVED, prompt, agent="reviewer", executable=self.executable, **kwargs)

    def assert_failure(self, kind, operation, **fixture):
        with patch.dict(os.environ, AGI_COMMAND_V1_FIXTURE=json.dumps(fixture)):
            with self.assertRaises(ProviderError) as failure:
                operation()
        self.assertEqual(failure.exception.kind, kind)
        self.assertEqual(str(failure.exception), PLAIN[kind])      # plain words, never provider output

    def test_every_kind_agi_raises_has_plain_words_and_an_unknown_one_names_nothing(self):
        # Codex, #24491: invalid_request, incomplete and model_unavailable fell through to their internal names
        import re
        source = "".join(path.read_text(encoding="utf-8") for path in (Path(command_v1.__file__).parent).glob("*.py"))
        raised = set(re.findall(r'ProviderError\("([a-z_]+)"\)', source)) | set(command_v1.PROVIDER_ERRORS)
        self.assertEqual(sorted(raised - set(PLAIN)), [])
        self.assertEqual(str(ProviderError("some_new_kind")), "its program failed")

    def test_a_launcher_that_ran_out_of_time_says_so_in_plain_words(self):
        # T24478 (Codex, #24434, #24468): a timeout is a known outcome, not "its program stopped unexpectedly"
        self.assert_failure("timeout", self.turn, frame={"error": {"kind": "timeout"}}, drop=["result"])

    def test_an_adapter_names_its_presets_and_must_confirm_the_one_it_applied(self):
        # T23777.2 (Codex, #24046, #24048): sent only on request, refused unless echoed exactly
        self.assertNotIn("access", self.check_transport())
        with patch.dict(os.environ, AGI_COMMAND_V1_FIXTURE=json.dumps({"access": ["read-only", "full"]})):
            self.assertEqual(self.check_transport()["access"], ["read-only", "full"])
        for bad in (["root"], "full", ["full", "full"]):
            self.assert_failure("invalid_response", self.check_transport, access=bad)
        self.turn()
        self.assertNotIn("access", self.request()["params"])            # an adapter that never asked gets nothing
        self.assertEqual(self.turn(access="full")["access"], "full")
        self.assertEqual(self.request()["params"]["access"], "full")
        self.assert_failure("invalid_response", lambda: self.turn(access="full"), applied="read-only")
        self.assert_failure("invalid_response", lambda: self.turn(access="full"), echo_access=False)

    def test_access_labels_are_short_printable_descriptions_for_offered_levels_only(self):
        offer = dict(access=["read-only", "full"], access_labels={"full": "Edit projects · terminal on"})
        with patch.dict(os.environ, AGI_COMMAND_V1_FIXTURE=json.dumps(offer)):
            self.assertEqual(self.check_transport(), offer)
        for bad in ([], {"workspace": "Edit"}, *({"full": value} for value in
                    (None, 42, "", " leading", "trailing ", "a\nb", "a\x1bb", "a\u202eb", "a" * 49))):
            self.assert_failure("invalid_response", self.check_transport, access=["full"], access_labels=bad)

    def test_an_access_trial_is_offered_explicitly_and_its_evidence_is_checked(self):
        # Codex, #24184: unavailable until advertised; only well-formed evidence of attempts is accepted
        self.assertNotIn("access_trial", self.check_transport())
        with patch.dict(os.environ, AGI_COMMAND_V1_FIXTURE=json.dumps({"access_trial": True})):
            self.assertTrue(self.check_transport()["access_trial"])
        self.assert_failure("invalid_response", self.check_transport, access_trial="yes")
        good = [{"id": "c1", "kind": "edit", "status": "failed", "paths": ["/w/outside.txt"],
                 "text": "permission denied", "denied": True}]
        trial = lambda: command_v1.access_trial(self.workspace, "x", executable=self.executable, agent="reviewer",
                                                model=None, access="read-only")
        with patch.dict(os.environ, AGI_COMMAND_V1_FIXTURE=json.dumps({"events": good})):
            self.assertEqual(trial(), good)
        params = self.request()["params"]
        self.assertEqual((params["agent"], params["access"], params["workspace"]),
                         ("reviewer", "read-only", str(self.workspace)))
        for bad in ([{"kind": "edit"}], [dict(good[0], paths=["relative.txt"])], [dict(good[0], denied="yes")],
                    "not a list", [good[0], dict(good[0], paths=["/w/inside.txt"])],   # one ID, two records (#24192)
                    [dict(good[0], id=" ")], [dict(good[0], id=["a"])], [dict(good[0], id={"a": 1})]):
            self.assert_failure("invalid_response", trial, events=bad)

    def assert_mcp_server(self, server):
        self.assertEqual(server["name"], "agi")
        self.assertTrue(Path(server["command"]).is_absolute())
        self.assertEqual(Path(server["command"]).name, "agi-mcp")
        self.assertEqual(server["args"], ["--as", "reviewer"])
        self.assertEqual(server["env"], {"AGI_DATA": str(self.data)})

    def test_explicit_operations_and_scoped_mcp_identity(self):
        self.assertIs(on_demand.ADAPTERS["command-v1"], command_v1)
        self.assertEqual(self.check_transport(), {})
        self.assertEqual((self.request()["verb"], self.request()["params"]), ("transport_check", {}))
        first_id = self.request()["id"]

        self.assertEqual(command_v1.configure_tools(self.workspace, "reviewer", executable=self.executable), {})
        request = self.request()
        self.assertEqual(request["verb"], "configure_tools")
        self.assertEqual(set(request["params"]), {"mcp_server"})
        self.assert_mcp_server(request["params"]["mcp_server"])
        self.assertNotEqual(request["id"], first_id)

        session = command_v1.new_session(self.workspace, "reviewer", executable=self.executable)
        self.assertEqual(session, {"conversation_id": "new:demo"})
        request = self.request()
        self.assertEqual(request["verb"], "new_session")
        self.assertEqual(set(request["params"]), {"mcp_server"})
        self.assert_mcp_server(request["params"]["mcp_server"])

        listed = command_v1.list_sessions(self.workspace, executable=self.executable)
        self.assertEqual(listed, {"conversation_ids": ["new:demo", SAVED]})
        self.assertEqual((self.request()["verb"], self.request()["params"]), ("list_sessions", {}))

        prompt = "Use --as other.\nLiteral $(false) and quotes \" stay in the prompt."
        with patch.dict(os.environ, AGI_RUNNER_AGENT="other"):
            self.assertEqual(self.turn(prompt, model="test model"), {"conversation_id": SAVED, "status": "SUCCESS"})
        request = self.request()
        self.assertEqual(request["verb"], "turn")
        self.assert_mcp_server(request["params"].pop("mcp_server"))
        self.assertEqual(request["params"], {"conversation_id": SAVED, "prompt": prompt, "model": "test model"})

    def test_requires_an_explicit_executable_and_a_registered_mcp_identity(self):
        with self.assertRaisesRegex(ValueError, "requires --executable"):
            command_v1.transport_check(self.workspace, executable=None)
        with self.assertRaisesRegex(ValueError, "registered on-demand agent"):
            command_v1.configure_tools(self.workspace, "other", executable=self.executable)
        for settings in (dict(tools=["example"]),):
            with self.subTest(settings=settings):
                with self.assertRaisesRegex(ValueError, "manages its own sandbox and tools"):
                    self.turn(**settings)
        self.assertFalse((self.workspace / "request.json").exists())

    def test_version_request_id_and_result_shape_are_checked(self):
        cases = (
            ("invalid_response", {"version": True}),
            ("invalid_response", {"version": 1.0}),
            ("invalid_response", {"version": "1"}),
            ("unsupported", {"version": 2}),
            ("wrong_request", {"id": 1}),
            ("wrong_request", {"id": "stale-request"}),
            ("invalid_response", {"result": []}),
            ("invalid_response", {"result": {"ready": True}}),
            ("invalid_response", {"error": {"kind": "quota"}}),
        )
        for kind, frame in cases:
            with self.subTest(frame=frame):
                self.assert_failure(kind, self.check_transport, frame=frame)
        self.assert_failure("wrong_request", self.check_transport, drop=["id"])
        self.assert_failure("invalid_response", self.check_transport, drop=["version"])

    def test_turn_accepts_only_the_exact_session_and_a_success_receipt(self):
        for session in ("session:keep this exact", f"{SAVED} ", "new:demo"):
            with self.subTest(session=session):
                self.assert_failure("wrong_session", self.turn,
                                    frame={"result": {"conversation_id": session, "status": "SUCCESS"}})
        for result in ({"status": "SUCCESS"}, {"conversation_id": False, "status": "SUCCESS"},
                       {"conversation_id": SAVED, "status": True}, {"conversation_id": SAVED, "status": "FAILED"}):
            with self.subTest(result=result):
                self.assert_failure("invalid_response", self.turn, frame={"result": result})

    def test_created_and_listed_sessions_are_valid_ids(self):
        def create():
            return command_v1.new_session(self.workspace, "reviewer", executable=self.executable)

        def list_sessions():
            return command_v1.list_sessions(self.workspace, executable=self.executable)

        for value in (None, " ", "two\nlines"):
            with self.subTest(value=value):
                self.assert_failure("invalid_response", create, frame={"result": {"conversation_id": value}})
        for values in ("not a list", [{"conversation_id": SAVED}], [SAVED, SAVED], [SAVED, ""]):
            with self.subTest(values=values):
                self.assert_failure("invalid_response", list_sessions, frame={"result": {"conversation_ids": values}})

    def test_only_defined_provider_errors_can_reach_the_watcher(self):
        for kind in ("signed_out", "quota", "missing_session", "unsupported"):
            with self.subTest(kind=kind):
                self.assert_failure(kind, self.turn, frame={"error": {"kind": kind}}, drop=["result"])
        for error in ({"kind": "private provider output"}, {"kind": ["quota"]},
                      {"kind": "signed_out", "message": "private provider output"}):
            with self.subTest(error=error):
                self.assert_failure("invalid_response", self.turn, frame={"error": error}, drop=["result"])

    def test_bad_frames_exit_and_size_limit_are_typed(self):
        cases = (
            ("invalid_response", "plain_text"),
            ("invalid_response", "partial"),
            ("invalid_response", "second_frame"),
            ("invalid_response", "trailing_bytes"),
            ("disconnected", "empty"),
            ("exit", "exit_before_request"),
            ("exit", "exit_after_frame"),
            ("too_large", "oversized"),
        )
        for kind, mode in cases:
            with self.subTest(mode=mode):
                self.assert_failure(kind, self.check_transport, mode=mode)

    def test_success_receipt_without_exit_still_times_out(self):
        self.assert_failure("timeout", lambda: self.check_transport(timeout=1), mode="hang_after_frame")
        self.assertEqual(self.request()["verb"], "transport_check")


if __name__ == "__main__":
    unittest.main()
