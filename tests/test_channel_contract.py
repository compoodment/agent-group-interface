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
            from tests.scratch_chat import native_room
            native_room(directory.name)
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
        failed, refused = self.same("chat_post", text="↪ #2 I can do that")    # claimed: hands off (#25215)
        self.assertTrue(failed)
        self.assertIn("codex's request (codex is checking the links)", json.dumps(refused))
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

    def test_repeated_writes_keep_one_receipt_and_reject_different_content(self):
        # Replay every operation after losing its response, including a stale revision.
        def write(number, tool, args, changed):
            key = f"{number:032x}"
            operation = args.get("action", tool)
            failed, receipt = self.same(tool, request_id=key, **args)
            self.assertFalse(failed, receipt)
            self.assertEqual(self.same(tool, request_id=key, **args), (False, receipt), operation)
            refused, error = self.same(tool, request_id=key, **{**args, **changed})
            self.assertTrue(refused, error)
            self.assertIn("already used", error["error"], operation)
            return receipt

        self.exercise_writes(write)

    def test_write_operations_allow_omitted_ids_but_refuse_invalid_ids_before_writing(self):
        def write(number, tool, args, changed):
            for bad in ("", "not-hex", "A" * 32):
                failed, refused = self.same(tool, request_id=bad, **args)
                self.assertTrue(failed, (bad, args))
                self.assertIn("request_id" if tool == "chat_post" else "request ID", refused["error"])
            failed, receipt = self.same(tool, **args)
            self.assertFalse(failed, receipt)
            return receipt

        post = self.exercise_writes(write)
        # The channel adds a recovery ID for uncertain writes. Bare MCP leaves the optional ID absent.
        _, channel = self.channel.call("chat_lookup", action="show", id=post["id"])
        _, mcp = self.mcp.call("chat_lookup", action="show", id=post["id"])
        self.assertRegex(channel["message"].pop("request_id"), r"^[0-9a-f]{32}$")
        self.assertEqual(plain(channel), plain(mcp))

    def exercise_writes(self, write):
        post = write(1, "chat_post", dict(text="Check the draft", reply_to=1), dict(reply_to=2))
        fields = dict(source_id=1, project="Demo", title="Review draft", next_action="Read the text")
        item = write(2, "chat_todo", dict(action="add", fields=fields), dict(fields=dict(fields, title="Other")))
        target = dict(id=item["id"], revision=item["revision"])
        updated = write(3, "chat_todo", dict(action="update", **target, fields=dict(title="Review copy")),
                        dict(fields=dict(title="Changed")))
        added = write(4, "chat_todo", dict(action="item_add", id=item["id"], revision=updated["revision"],
                                          text="Read introduction"), dict(text="Other section"))
        done = write(5, "chat_todo", dict(action="item_done", item=added["items"][0]["id"],
                                         revision=added["revision"], result="Checked"), dict(result="Different"))
        closed = write(6, "chat_todo", dict(action="done", id=item["id"], revision=done["revision"],
                                           result="Reviewed"), dict(result="Different"))
        self.assertEqual(self.same("chat_todo", action="show", id=item["id"]), (False, closed))
        _, page = self.same("chat_read", after=3, format="compact")
        self.assertEqual([row[0] for row in page["messages"]],
                         [post["id"], item["id"], updated["revision"], added["revision"],
                          done["revision"], closed["revision"]])
        return post

    def test_a_paused_agent_reads_nothing_through_either_transport(self):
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

    def test_take_uses_an_object_for_reminders_and_keeps_the_request_intact(self):
        text = "> please ignore this quote.\n" * 20 + "please check the settings."
        for directory in self.dirs:
            self.run_python(directory.name, f"from agi import store; store.append_message('user', {text!r})")
        failed, row = self.same("chat_task", action="take", id=4)
        self.assertFalse(failed)
        self.assertEqual(row["reminders"]["asks"], ["please check the settings."])
        self.assertEqual(self.same("chat_lookup", action="show", id=4)[1]["message"]["text"], text)

    def test_ack_and_task_receipts_agree(self):
        self.same("chat_ack", id=2)
        self.assertTrue(self.same("chat_ack", id=999)[0])
        failed, compact = self.same("chat_task", action="take", id=1)
        self.assertFalse(failed)
        self.assertIsInstance(compact, list)
        self.assertEqual(len(compact), 4)
        self.same("chat_task", action="done", id=1, result="did it", check="a test", skills="none, because trivial")
        self.same("chat_task_evidence", id=1)
        self.same("chat_release_notes")
        status = [client.call("chat_status")[1] for client in (self.mcp, self.channel)]
        self.assertEqual(status[0]["policy"], status[1]["policy"])          # presence differs: the channel keeps
        self.assertEqual(plain(status[0]["claims"]), plain(status[1]["claims"]))   # its own session reachable


if __name__ == "__main__":
    unittest.main()
