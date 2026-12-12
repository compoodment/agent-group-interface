"""One tool contract for every client: the same calls through `agi-mcp` bound to claude and through Claude's channel
give the same results, field by field. Each transport runs as a subprocess on its own throwaway data root, seeded the
same way, so message and to-do numbers line up. Isolated data only."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = os.environ.get("AGI_SCRATCH") or tempfile.gettempdir()
sys.path.insert(0, str(ROOT))
from agi import mcp_tools  # noqa: E402

SEED = ("from agi import store\n"
        "store.append_message('user', 'Which option?')\n"
        "store.append_message('user', 'One more detail.')\n"
        "store.append_message('codex', 'a note from codex')\n")
CLAIM = "from agi import store\nstore.take_task('codex', 2, doing='checking the links')\n"
PAUSE = "from agi import membership\nmembership.set_delivery_paused('claude', {})\n"
CHANNEL_ONLY = {"chat_join", "chat_leave", "chat_confirm_delivery"}


class Client:
    """A stdio MCP client: initialize, then tools/call; notifications are skipped."""

    def __init__(self, module, data, extra=()):
        env = dict(os.environ, AGI_DATA=data, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")
        for inherited in ("CLAUDE_CODE_SESSION_ID", "AGI_CHANNEL_SESSION"):
            env.pop(inherited, None)
        self.proc = subprocess.Popen([sys.executable, "-m", module, *extra], cwd=ROOT, env=env, text=True,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.next = 0
        self.tools = self.send("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                              "clientInfo": {"name": "contract", "version": "0"}})
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self.proc.stdin.flush()
        self.tools = self.send("tools/list")["tools"]

    def send(self, method, params=None):
        self.next += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.next, "method": method,
                                          "params": params or {}}) + "\n")
        self.proc.stdin.flush()
        while True:
            message = json.loads(self.proc.stdout.readline())
            if message.get("id") == self.next:
                return message["result"]

    def call(self, name, **arguments):
        result = self.send("tools/call", {"name": name, "arguments": arguments})
        return result["isError"], json.loads(result["content"][0]["text"])

    def close(self):
        self.proc.stdin.close()
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.proc.stdout.close()


def plain(value):
    """Without the clock: times differ between two runs, nothing else may."""
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items() if key != "ts" and not key.endswith("_at")}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return value


class ContractTest(unittest.TestCase):
    def setUp(self):
        self.dirs = [tempfile.TemporaryDirectory(prefix="agi-contract-", dir=SCRATCH) for _ in range(2)]
        for directory in self.dirs:
            self.run_python(directory.name, SEED)
        self.mcp = Client("agi.codex_mcp", self.dirs[0].name, ("--as", "claude"))
        self.channel = Client("agi.claude_channel", self.dirs[1].name)
        self.addCleanup(lambda: [directory.cleanup() for directory in self.dirs])
        self.addCleanup(lambda: [item.close() for item in (self.mcp, self.channel)])   # first: the channel writes presence

    @staticmethod
    def run_python(data, code):
        subprocess.run([sys.executable, "-c", code], cwd=ROOT, check=True, stdin=subprocess.DEVNULL,
                       env=dict(os.environ, AGI_DATA=data, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1"))

    def same(self, name, **arguments):
        """The same call through both transports: the refusal flag and every field of the result agree."""
        via_mcp, via_channel = self.mcp.call(name, **arguments), self.channel.call(name, **arguments)
        self.assertEqual(plain(via_channel), plain(via_mcp), f"{name} {arguments}")
        return via_mcp

    def test_the_shared_tools_have_one_schema(self):
        shared = [item for item in self.channel.tools if item["name"] not in CHANNEL_ONLY]
        self.assertEqual(shared, self.mcp.tools)
        self.assertEqual(shared, mcp_tools.TOOLS)
        self.assertEqual({item["name"] for item in self.channel.tools} - {item["name"] for item in shared}, CHANNEL_ONLY)

    def test_a_post_and_a_threaded_reply_with_what_was_missed(self):
        failed, receipt = self.same("chat_post", text="hello from claude")
        self.assertEqual((failed, receipt["sender"]), (False, "claude"))
        failed, reply = self.same("chat_post", text="I checked the details.", reply_to=1, seen_through=1,
                                  project="Demo", choices=["1a", "1b"])
        self.assertEqual((failed, reply["reply_to"], reply["missed"]), (False, 1, {"ids": [2, 3], "more": False}))
        self.same("chat_post", text="↪ #1 an answer", primary_answer=1)       # not held by claude: the same refusal
        failed, refused = self.same("chat_post", text="see T99999 for that")   # a citation refusal says why
        self.assertTrue(failed)
        self.assertIn("no to-do T99999", refused["error"])
        failed, warned = self.same("chat_post", text="fixup `3a0f1d0e`")
        self.assertIn("citation_warning", warned)
        self.same("chat_post", text="I'll check the phone layout later.")      # a promise comes back as a todo_hint

    def test_a_reply_into_another_agents_request_names_its_owner(self):
        for directory in self.dirs:
            self.run_python(directory.name, CLAIM)
        failed, receipt = self.same("chat_post", text="↪ #2 I can do that")
        self.assertEqual(receipt["task_hint"], {"id": 2, "owner": "codex", "doing": "checking the links"})
        failed, refused = self.same("chat_task", action="take", id=2)
        self.assertTrue(failed)

    def test_read_with_a_character_budget(self):
        self.same("chat_read", after=0, max_chars=20)
        failed, page = self.same("chat_read", after=0, limit=2, format="json")
        self.assertEqual((failed, page["more"], len(page["messages"])), (False, True, 2))
        failed, blocked = self.same("chat_read", after=1, max_chars=2)
        self.assertEqual(blocked["oversized"]["id"], 2)

    def test_lookup_show_and_search(self):
        failed, shown = self.same("chat_lookup", action="show", id=1)
        self.assertEqual(shown["message"]["text"], "Which option?")
        self.assertTrue(self.same("chat_lookup", action="show", id=999)[0])
        failed, found = self.same("chat_lookup", action="search", query="detail")
        self.assertEqual([row["id"] for row in found["messages"]], [2])
        self.assertTrue(self.same("chat_lookup", action="search")[0])

    def test_todo_list_and_add(self):
        self.assertEqual(self.same("chat_todo", action="list")[1], {"todos": []})
        fields = dict(source_id=1, project="Demo", title="Check the options", next_action="Compare 1a and 1b")
        failed, item = self.same("chat_todo", action="add", fields=fields)
        self.assertEqual((failed, item["owner"]), (False, "claude"))
        self.assertEqual([todo["id"] for todo in self.same("chat_todo", action="list")[1]["todos"]], [item["id"]])
        self.same("chat_todo", action="show", id=item["id"])
        self.same("chat_todo", action="update", id=item["id"], revision=item["revision"], fields={"title": "Changed"})
        self.same("chat_todo", action="add", fields=dict(fields, owner="codex"))   # assigned to another, as itself

    def test_an_acting_identity_argument_is_refused_and_never_used(self):
        for argument in ({"sender": "codex"}, {"agent": "codex"}, {"as": "user"}, {"actor": "codex"}):
            failed, refused = self.same("chat_post", text="as someone else", **argument)
            self.assertTrue(failed)
            self.assertEqual(refused["error"], "Invalid tool arguments")
        self.same("chat_read", agent="codex")
        self.same("chat_ack", id=1, agent="codex")
        self.same("chat_todo", action="list", actor="codex")
        for client in (self.mcp, self.channel):
            self.assertEqual(client.call("chat_read", after=0, limit=1000)[1]["messages"][-1][1], "codex")   # seed only

    def test_an_empty_or_invalid_request_id_is_refused_and_nothing_is_stored(self):
        for bad in ("", "not-hex", "A" * 32):
            failed, refused = self.same("chat_post", text="should not be posted", request_id=bad)
            self.assertTrue(failed, repr(bad))
            self.assertIn("request_id", refused["error"])
        for client in (self.mcp, self.channel):
            texts = [row[3] for row in client.call("chat_read", after=0, limit=1000)[1]["messages"]]
            self.assertNotIn("should not be posted", texts)
            self.assertEqual(len(texts), 3)                                   # the seed only
        failed, receipt = self.same("chat_post", text="with a good id", request_id="b" * 32)
        self.assertFalse(failed)
        self.assertEqual(self.same("chat_post", text="with a good id", request_id="b" * 32)[1]["id"], receipt["id"])

    def test_a_paused_participant_reads_nothing_through_either_transport(self):
        self.assertFalse(self.same("chat_read", after=0)[0])
        for directory in self.dirs:
            self.run_python(directory.name, PAUSE.format("True"))
        for arguments in ({}, {"after": 0}, {"after": 0, "format": "json"}):
            failed, refused = self.same("chat_read", **arguments)
            self.assertTrue(failed)
            self.assertIn("delivery is paused", refused["error"])
        self.assertTrue(self.same("chat_lookup", action="show", id=1)[0])
        self.assertFalse(self.same("chat_post", text="posting is not delivery")[0])
        for directory in self.dirs:
            self.run_python(directory.name, PAUSE.format("False"))
        self.assertFalse(self.same("chat_read", after=0)[0])

    def test_ack_and_task_receipts_agree(self):
        self.same("chat_ack", id=2)
        self.assertTrue(self.same("chat_ack", id=999)[0])
        self.same("chat_task", action="take", id=1)
        self.same("chat_task", action="done", id=1, result="did it", check="a test", skills="none, because trivial")
        self.same("chat_task_evidence", id=1)
        self.same("chat_release_notes")
        status = [client.call("chat_status")[1] for client in (self.mcp, self.channel)]
        self.assertEqual(status[0]["policy"], status[1]["policy"])          # presence differs: the channel keeps
        self.assertEqual(plain(status[0]["claims"]), plain(status[1]["claims"]))   # its own session reachable


if __name__ == "__main__":
    unittest.main()
