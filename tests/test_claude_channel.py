""
import io
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SCRATCH = os.environ.get("AGI_SCRATCH") or "/var/tmp"



ARRIVES = 10
QUIET = 1.5


class ChannelTest(unittest.TestCase):


    LONG_HOLD = {"test_user_message_notifies_quickly_and_ack_works", "test_code_and_quoted_mentions_do_not_wake",
                 "test_an_answer_to_claude_wakes_it_like_a_mention", "test_a_peer_message_waits_for_the_next_wake",
                 "test_a_held_note_acked_by_hand_does_not_come_with_the_next_wake",
                 "test_a_request_handed_to_claude_wakes_it"}

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="agi-channel-", dir=SCRATCH)
        cap = "120" if self._testMethodName in self.LONG_HOLD else "3"
        self.env = dict(os.environ, AGI_DATA=self.directory.name, CHANNEL_HOLD_MAX_S=cap,
                        PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")
        for inherited in ("CLAUDE_CODE_SESSION_ID", "AGI_CHANNEL_SESSION"):
            self.env.pop(inherited, None)
        self.proc = subprocess.Popen([sys.executable, "-m", "agi.claude_channel"], cwd=ROOT, env=self.env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True)
        self.lines, self.raw, self.next_id = queue.Queue(), [], 1
        threading.Thread(target=self.pump, daemon=True).start()

        os.environ["AGI_DATA"] = self.directory.name
        from agi import store
        import importlib
        self.store = importlib.reload(store)

    def tearDown(self):
        self.proc.stdin.close()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.proc.stdout.close()
        os.environ.pop("AGI_DATA", None)
        self.directory.cleanup()

    def pump(self):
        for line in self.proc.stdout:
            self.raw.append(line)
            self.lines.put(line)

    def get(self, timeout=5):
        try:
            return json.loads(self.lines.get(timeout=timeout))
        except queue.Empty:
            return None

    def request(self, method, params=None):
        ident, self.next_id = self.next_id, self.next_id + 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": ident, "method": method, "params": params or {}}) + "\n")
        self.proc.stdin.flush()
        while True:
            message = self.get(ARRIVES)
            self.assertIsNotNone(message, f"no reply to {method}")
            if message.get("id") == ident:
                return message

    def start(self, version="2025-06-18", join=True):
        ""
        reply = self.request("initialize", {"protocolVersion": version, "capabilities": {},
                                            "clientInfo": {"name": "test", "version": "0"}})
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        self.proc.stdin.flush()
        if join:
            self.assertIn("joined", self.call("chat_join"))
        return reply

    def call(self, name, **arguments):
        result = self.request("tools/call", {"name": name, "arguments": arguments})["result"]
        return result["content"][0]["text"]

    def notification(self, timeout):
        while True:
            message = self.get(timeout)
            if message is None or message.get("method") == "notifications/claude/channel":
                return message

    def test_chat_help_lists_the_installed_topics_and_reads_one(self):

        from agi import __version__, help_docs
        reply = self.start(join=False)
        self.assertIn("chat_help", reply["result"]["instructions"])
        listing = self.call("chat_help")
        self.assertTrue(listing.startswith(f"AGI {__version__} docs"))
        topics = [item["topic"] for item in help_docs.lookup()["topics"]]
        self.assertTrue(topics)
        for topic in topics:
            self.assertIn(f"- {topic}: ", listing)
        page = self.call("chat_help", topic=topics[0])
        self.assertTrue(page.startswith(f"AGI {__version__} · {topics[0]}\n\n# "))
        result = self.request("tools/call", {"name": "chat_help", "arguments": {"topic": "../README"}})["result"]
        self.assertTrue(result.get("isError"))
        self.assertIn("Unknown AGI docs topic", result["content"][0]["text"])

    def test_the_handshake_names_the_running_release(self):

        from agi import __version__
        reply = self.start(join=False)
        self.assertEqual(reply["result"]["serverInfo"], {"name": "agi", "version": __version__})

    def test_initialize_and_tools(self):
        self.proc.stdin.buffer.write(b"\xff\n")
        self.proc.stdin.flush()
        self.assertEqual(self.get(ARRIVES)["error"]["code"], -32700)
        result = self.start("future-fixture")["result"]
        self.assertIn("claude/channel", result["capabilities"]["experimental"])
        self.assertIn("tools", result["capabilities"])
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        names = {t["name"] for t in self.request("tools/list")["result"]["tools"]}
        self.assertEqual(names, {"chat_reply", "chat_ack", "chat_release_notes", "chat_help", "chat_take", "chat_doing", "chat_done",
                                 "chat_read", "chat_join", "chat_leave", "chat_confirm_delivery", "chat_evidence"})
        self.assertEqual(self.request("ping")["result"], {})

    def test_nothing_arrives_until_the_session_joins(self):

        self.start(join=False)
        self.store.append_message("user", "@claude are you there?")
        notice = json.dumps(self.notification(ARRIVES))
        self.assertIn("no Claude session has joined", notice)
        self.assertNotIn("are you there?", notice)
        self.assertIn("joined", self.call("chat_join"))
        delivered = json.dumps(self.notification(ARRIVES))
        self.assertIn("are you there?", delivered)
        self.assertIn("1 message arrived while this session was away", delivered)

    def test_joining_records_the_folder_the_session_runs_in(self):

        from agi import membership
        self.start()
        session = membership.status("claude")["session"]
        self.assertEqual(membership.workspace("claude", session), str(ROOT))

    def test_a_resumed_claude_session_is_still_the_joined_one_after_a_restart(self):


        from agi import membership
        self.proc.stdin.close()
        self.proc.wait(5)
        self.proc.stdout.close()
        conversation = "5f0c2a1e-0000-4000-8000-00000000c1a0"

        def boot():
            self.env["CLAUDE_CODE_SESSION_ID"] = conversation
            self.proc = subprocess.Popen([sys.executable, "-m", "agi.claude_channel"], cwd=ROOT, env=self.env,
                                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                         text=True)
            self.lines, self.raw, self.next_id = queue.Queue(), [], 1
            threading.Thread(target=self.pump, daemon=True).start()

        boot()
        self.start()
        self.assertEqual(membership.status("claude")["session"], conversation)
        self.proc.stdin.close()
        self.proc.wait(5)
        self.proc.stdout.close()
        boot()
        self.start(join=False)
        self.store.append_message("user", "@claude back after the reboot?")
        self.assertIn("back after the reboot", json.dumps(self.notification(ARRIVES)))

    def test_claude_hears_at_once_when_the_person_takes_a_request_back(self):

        self.start()
        request = self.store.append_message("user", "please look at the footer")

        self.assertIn("please look at the footer", json.dumps(self.notification(ARRIVES)))
        self.call("chat_take", id=request["id"])
        claim = self.store.task_claim(request["id"])
        self.store.release_task_claim(request["id"], claim["claim_id"])
        delivered = json.dumps(self.notification(ARRIVES))
        self.assertIn(f"The person took #{request['id']} back from you", delivered)

    def test_a_session_nobody_joined_is_told_once_that_messages_wait(self):

        self.start(join=False)
        self.store.append_message("user", "@claude are you there?")
        self.store.append_message("user", "@claude hello?")
        notice = json.dumps(self.notification(ARRIVES))
        self.assertIn("are waiting, but no Claude session has joined the chat", notice)
        self.assertNotIn("are you there?", notice)
        self.store.append_message("user", "@claude still?")
        self.assertIsNone(self.notification(QUIET))
        self.call("chat_join")
        self.assertIn("still?", json.dumps(self.notification(ARRIVES)))

    def test_a_session_that_left_by_choice_is_not_nudged(self):
        self.start()
        self.call("chat_leave")
        self.store.append_message("user", "@claude anything?")
        self.assertIsNone(self.notification(QUIET))

    def test_a_delivery_test_reaches_the_joined_session_and_comes_back_confirmed(self):

        from agi import delivery_probe
        self.start()
        before = self.store.get_ack("claude")
        delivery_probe.request()
        notice = self.notification(ARRIVES)
        probe = notice["params"]["meta"]["delivery_test"]
        self.assertIn("AGI delivery test", notice["params"]["content"])
        self.assertIn("confirmed", self.call("chat_confirm_delivery", id=probe))
        self.assertEqual(delivery_probe.status()["state"], "confirmed")
        self.assertEqual(self.store.get_ack("claude"), before)
        self.assertEqual([m for m in self.store.read_messages(0) if m["kind"] == "msg"], [])

    def test_evidence_suggests_the_skills_recorded_since_the_claim(self):

        from agi import skills
        self.start()
        request = self.store.append_message("user", "@claude please tidy the footer")
        self.call("chat_take", id=request["id"])
        found = self.call("chat_evidence", id=request["id"])
        self.assertIn("skills: none recorded since the claim", found)
        self.assertIn("Review both", found)
        shelf = Path(self.directory.name) / "skills-shelf"
        (shelf / "clean-ui").mkdir(parents=True)
        (shelf / "clean-ui" / "SKILL.md").write_text("# Clean UI\n")
        os.environ["AGI_SKILLS_DIR"] = str(shelf)
        try:
            skills.read("claude", "clean-ui")
        finally:
            os.environ.pop("AGI_SKILLS_DIR")
        self.assertIn("skills: clean-ui", self.call("chat_evidence", id=request["id"]))

    def reboot_into(self, conversation):
        ""
        self.proc.stdin.close()
        self.proc.wait(5)
        self.proc.stdout.close()
        self.env["CLAUDE_CODE_SESSION_ID"] = conversation
        self.proc = subprocess.Popen([sys.executable, "-m", "agi.claude_channel"], cwd=ROOT, env=self.env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.lines, self.raw, self.next_id = queue.Queue(), [], 1
        threading.Thread(target=self.pump, daemon=True).start()

    def test_reboot_with_two_sessions_in_one_folder_keeps_the_joined_one(self):


        from agi import membership
        joined, other = "5f0c2a1e-0000-4000-8000-0000000000a1", "5f0c2a1e-0000-4000-8000-0000000000b2"
        self.reboot_into(joined)
        self.start()
        membership.observe("claude", other)
        self.assertEqual(membership.request_join("claude", other)["pending"], other)
        self.reboot_into(joined)
        self.start(join=False)
        self.store.append_message("user", "@claude after the reboot")
        self.assertIn("after the reboot", json.dumps(self.notification(ARRIVES)))
        self.assertEqual(membership.status("claude")["session"], joined)

    def test_reboot_after_leaving_stays_quiet(self):


        conversation = "5f0c2a1e-0000-4000-8000-0000000000c3"
        self.reboot_into(conversation)
        self.start()
        self.call("chat_leave")
        self.reboot_into(conversation)
        self.start(join=False)
        self.store.append_message("user", "@claude are you back?")
        self.assertIsNone(self.notification(QUIET))

    def test_leaving_stops_delivery_and_rejoining_brings_the_missed_ones(self):
        self.start()
        self.assertIn("left", self.call("chat_leave"))
        self.store.append_message("user", "@claude one")
        self.store.append_message("user", "@claude two")
        self.assertIsNone(self.notification(QUIET))
        from agi import membership
        status = membership.status("claude")
        self.assertFalse(status["joined"])
        self.assertIsNotNone(status["session"])
        membership.resume("claude")
        delivered = json.dumps(self.notification(ARRIVES))
        self.assertIn("2 messages arrived while this session was away", delivered)
        self.assertIn("one", delivered)
        self.assertIn("two", delivered)

    def test_leaving_and_rejoining_between_two_looks_still_catches_up(self):

        import io
        from unittest import mock
        from agi import claude_channel, membership
        out = io.StringIO()
        channel = claude_channel.Channel(out=out)
        membership.observe("claude", channel.session)
        membership.request_join("claude", channel.session)
        self.assertTrue(channel.joined())
        first = self.store.append_message("user", "@claude missed while away")
        channel.delivered = first["id"]
        membership.leave("claude")
        membership.resume("claude")
        self.assertTrue(channel.joined())
        self.assertTrue(channel.away)
        self.assertFalse(membership.can_deliver("claude", channel.session, revision="0" * 32))

    def test_a_second_session_asks_and_the_person_moves_claude_there(self):
        self.start()
        other = subprocess.Popen([sys.executable, "-m", "agi.claude_channel"], cwd=ROOT, env=self.env,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)

        def stop_other():
            other.stdin.close()
            try:
                other.wait(5)
            except subprocess.TimeoutExpired:
                other.kill()
                other.wait(5)
            other.stdout.close()
        lines = queue.Queue()
        threading.Thread(target=lambda: [lines.put(line) for line in other.stdout], daemon=True).start()

        def ask(method, params, ident):
            other.stdin.write(json.dumps({"jsonrpc": "2.0", "id": ident, "method": method, "params": params}) + "\n")
            other.stdin.flush()
            while True:
                message = json.loads(lines.get(timeout=ARRIVES))
                if message.get("id") == ident:
                    return message

        try:
            ask("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}, 1)
            other.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
            other.stdin.flush()
            answer = ask("tools/call", {"name": "chat_join", "arguments": {}}, 2)["result"]["content"][0]["text"]
            self.assertIn("asked to join", answer)
            from agi import membership
            pending = membership.status("claude")["pending"]
            self.assertIsNotNone(pending)
            membership.resume("claude", session=pending)
            self.store.append_message("user", "@claude which one of you gets this?")
            self.assertIsNone(self.notification(QUIET))
            while True:
                message = json.loads(lines.get(timeout=ARRIVES))
                if message.get("method") == "notifications/claude/channel":
                    break
            self.assertIn("which one of you", json.dumps(message))
        finally:
            stop_other()

    def test_unknown_method_is_error(self):
        self.start()
        self.assertEqual(self.request("nope/nothing")["error"]["code"], -32601)

    def relaunch_from_a_copy(self, run_from=None):
        ""
        import shutil
        self.proc.stdin.close()
        self.proc.wait(5)
        self.proc.stdout.close()
        copy = Path(self.directory.name) / "code"
        shutil.copytree(ROOT / "agi", copy / "agi", ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("VERSION", "CHANGELOG.md"):
            shutil.copy(ROOT / name, copy / name)
        start = run_from(copy) if run_from else copy
        env = dict(self.env, PYTHONPATH=str(start), CHANNEL_CODE_CHECK_S="0.2", CHANNEL_SETTLE_CODE_S="0.4")
        self.proc = subprocess.Popen([sys.executable, "-P", "-m", "agi.claude_channel"], cwd=start, env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True)
        self.lines, self.raw, self.next_id = queue.Queue(), [], 1
        threading.Thread(target=self.pump, daemon=True).start()
        return copy / "agi" / "claude_channel.py"

    def tool_names(self):
        return {tool["name"] for tool in self.request("tools/list")["result"]["tools"]}

    def test_new_code_on_disk_takes_over_the_same_connection(self):


        source = self.relaunch_from_a_copy()
        self.start()
        pid = self.proc.pid
        self.store.append_message("user", "@claude before the change")
        self.assertIsNotNone(self.notification(ARRIVES))
        self.assertNotIn("chat_probe", self.tool_names())
        code = source.read_text()
        source.write_text(code.replace('TOOLS = [\n', 'TOOLS = [\n    tool("chat_probe", "A tool only the new code has.", {}),\n', 1))
        deadline = time.time() + 20
        while time.time() < deadline and "chat_probe" not in self.tool_names():
            time.sleep(0.3)
        self.assertIn("chat_probe", self.tool_names())
        self.assertEqual(self.proc.pid, pid)
        self.assertTrue(any("tools/list_changed" in line for line in self.raw))
        result = self.request("tools/call", {"name": "chat_reply", "arguments": {"text": "after the change"}})["result"]
        self.assertFalse(result["isError"])
        self.assertEqual([m["text"] for m in self.store.read_messages()].count("after the change"), 1)
        self.store.append_message("user", "@claude after the restart")
        delivered = self.notification(ARRIVES)
        self.assertIn("after the restart", json.dumps(delivered))
        self.assertNotIn("before the change", json.dumps(delivered))

    def test_a_reload_sends_a_held_message_once_and_nothing_twice(self):


        marker = Path(self.directory.name) / "held"
        self.env.update(CHANNEL_HOLD_MAX_S="120", AGI_TEST_HELD=str(marker))

        def instrument(copy):
            source = copy / "agi" / "claude_channel.py"
            source.write_text(source.read_text().replace("            self.held += fresh\n",
                "            self.held += fresh\n            __import__('pathlib').Path(__import__('os').environ"
                "['AGI_TEST_HELD']).write_text(' '.join(str(m['id']) for m in self.held))\n", 1))
            return copy
        source = self.relaunch_from_a_copy(run_from=instrument)
        self.start()
        self.store.append_message("user", "@claude delivered first")
        self.assertIn("delivered first", json.dumps(self.notification(ARRIVES)))
        peer = self.store.append_message("codex", "peer note while held")
        deadline = time.time() + 10
        while time.time() < deadline and str(peer["id"]) not in (marker.read_text().split() if marker.exists() else []):
            time.sleep(0.1)
        self.assertIn(str(peer["id"]), marker.read_text().split(), "the peer message itself is held, not sent")
        code = source.read_text()
        source.write_text(code.replace('TOOLS = [\n', 'TOOLS = [\n    tool("chat_probe", "New code.", {}),\n', 1))
        deadline = time.time() + 20
        while time.time() < deadline and "chat_probe" not in self.tool_names():
            time.sleep(0.3)
        self.assertIn("chat_probe", self.tool_names())


        barrier = self.store.append_message("user", "@claude anything else?")
        note = self.notification(ARRIVES)
        after = json.dumps(note)
        self.assertEqual(after.count("peer note while held"), 1)
        self.assertNotIn("delivered first", after)
        self.assertEqual(note["params"]["meta"]["last_id"], str(barrier["id"]))

    def test_an_update_that_moves_the_current_link_takes_over(self):



        import shutil
        prefix = Path(self.directory.name) / "install"

        def install(copy):
            (prefix / "versions").mkdir(parents=True)
            shutil.copytree(copy, prefix / "versions" / "a")
            shutil.copytree(copy, prefix / "versions" / "b")
            new = prefix / "versions" / "b" / "agi" / "claude_channel.py"
            new.write_text(new.read_text().replace(
                'TOOLS = [\n', 'TOOLS = [\n    tool("chat_probe", "A tool only the new version has.", {}),\n', 1))
            (prefix / "current").symlink_to("versions/a")
            return prefix / "current"

        self.relaunch_from_a_copy(install)
        self.start()
        pid = self.proc.pid
        self.assertNotIn("chat_probe", self.tool_names())
        (prefix / "current.new").symlink_to("versions/b")
        os.replace(prefix / "current.new", prefix / "current")
        deadline = time.time() + 20
        while time.time() < deadline and "chat_probe" not in self.tool_names():
            time.sleep(0.3)
        self.assertIn("chat_probe", self.tool_names())
        self.assertEqual(self.proc.pid, pid)

    def test_broken_new_code_keeps_the_running_version(self):
        source = self.relaunch_from_a_copy()
        self.start()
        source.write_text(source.read_text() + "\nthis is not python\n")
        time.sleep(2)
        result = self.request("tools/call", {"name": "chat_reply", "arguments": {"text": "still here"}})["result"]
        self.assertFalse(result["isError"])
        self.assertIsNone(self.proc.poll())

    def test_a_client_that_leaves_wins_over_a_reload(self):
        source = self.relaunch_from_a_copy()
        self.start()
        source.write_text(source.read_text() + "\n# changed\n")
        self.proc.stdin.close()
        self.assertEqual(self.proc.wait(10), 0)

    def test_a_reply_with_choices_is_a_marked_question_and_its_answer_a_decision(self):

        self.start()
        result = self.request("tools/call", {"name": "chat_reply", "arguments": {
            "text": "Which one? 1a red 1b blue", "choices": ["1a", "1b"], "project": "AGI"}})["result"]
        self.assertFalse(result["isError"], result)
        question = self.store.read_messages()[-1]
        self.assertEqual(question["decision_prompt"], {"project": "AGI", "choices": ["1a", "1b"]})
        self.store.append_message("user", f"↪ #{question['id']} 1b")
        [decision] = self.store.list_decisions()
        self.assertEqual(decision["selections"]["1"]["choice"], "1b")
        missing = self.request("tools/call", {"name": "chat_reply", "arguments": {
            "text": "Which? 1a 1b", "choices": ["1a", "1b"]}})["result"]
        self.assertTrue(missing["isError"])
        self.assertIn("project", missing["content"][0]["text"])

    def test_reply_appends_as_claude(self):
        self.start()
        result = self.request("tools/call", {"name": "chat_reply", "arguments": {"text": "hi there"}})["result"]
        self.assertFalse(result["isError"])
        last = self.store.read_messages()[-1]
        self.assertEqual((last["sender"], last["text"]), ("claude", "hi there"))

    def test_a_reply_whose_write_landed_before_an_error_retries_without_a_second_copy(self):



        import io
        from unittest import mock
        from agi import claude_channel
        channel = claude_channel.Channel(out=io.StringIO())
        real, failed = self.store._sync_directory, []

        def once(path):
            if not failed:
                failed.append(path)
                raise OSError(5, "Input/output error")
            return real(path)

        with mock.patch.object(self.store, "_sync_directory", once):
            text, error = channel.call_tool("chat_reply", {"text": "posted once"})
        self.assertTrue(error, text)
        self.assertEqual([m["text"] for m in self.store.read_messages()].count("posted once"), 1)
        self.assertIn("request_id ", text)
        request_id = text.rsplit("request_id ", 1)[1].split()[0]
        text, error = channel.call_tool("chat_reply", {"text": "posted once", "request_id": request_id})
        self.assertFalse(error, text)
        copies = [m for m in self.store.read_messages() if m["text"] == "posted once"]
        self.assertEqual(len(copies), 1)
        self.assertIn(f"posted #{copies[0]['id']}", text)

    def test_a_reply_into_codexs_request_says_whose_it_is_and_what_codex_is_doing(self):


        self.start()
        asked = self.store.append_message("user", "rename the repo")
        self.store.take_task("codex", asked["id"], doing="renaming the GitHub repositories")
        call = lambda name, **arguments: self.request("tools/call", {"name": name, "arguments": arguments})["result"]
        result = call("chat_reply", text=f"↪ #{asked['id']} I can do that")
        self.assertIn(f"note: #{asked['id']} is codex's, doing: renaming the GitHub repositories",
                      result["content"][0]["text"])
        mine = self.store.append_message("user", "and the docs")
        self.assertFalse(call("chat_take", id=mine["id"], doing="writing the docs")["isError"])
        self.assertFalse(call("chat_doing", id=mine["id"], doing="checking the links")["isError"])
        own = call("chat_reply", text=f"↪ #{mine['id']} on it")
        self.assertNotIn("note:", own["content"][0]["text"])

    def test_a_promise_for_later_comes_back_as_a_question_not_a_todo(self):

        self.start()
        asked = self.store.append_message("user", "fix the footer")
        call = lambda text: self.request("tools/call", {"name": "chat_reply",
                                                        "arguments": {"text": text}})["result"]["content"][0]["text"]
        before = len(self.store.list_todos(include_done=True))
        promised = call(f"↪ #{asked['id']} Done for the page.\nI'll check the phone layout later.")
        self.assertIn("question:", promised)
        self.assertIn("I'll check the phone layout later.", promised)
        self.assertEqual(len(self.store.list_todos(include_done=True)), before)
        self.assertNotIn("question:", call(f"↪ #{asked['id']} The footer is fixed and live."))

    def test_user_message_notifies_quickly_and_ack_works(self):
        self.start()
        user = self.store.append_message("user", "hello claude")
        note = self.notification(ARRIVES)
        self.assertIsNotNone(note)
        self.assertEqual(note["params"]["meta"]["last_id"], str(user["id"]))
        self.assertIn(f"#{user['id']} user:\nhello claude", note["params"]["content"])
        self.assertEqual(self.store.get_ack("claude"), 0)
        ack = self.request("tools/call", {"name": "chat_ack", "arguments": {"id": user["id"]}})["result"]
        self.assertFalse(ack["isError"])
        self.assertEqual(self.store.get_ack("claude"), user["id"])
        bad = self.request("tools/call", {"name": "chat_ack", "arguments": {"id": 999}})["result"]
        self.assertTrue(bad["isError"])

    def test_a_restart_skips_only_what_was_handed_over(self):


        from agi.claude_channel import notified_through
        row = lambda n: {"id": n}
        self.assertEqual(notified_through(12, []), 12, "nothing held: everything read was handed over")
        self.assertEqual(notified_through(12, [row(11), row(12)]), 10, "held 11 and 12 come again after a reload")

        self.assertEqual(notified_through(12, [row(9), row(12)]), 8)

    def test_an_answer_is_one_per_request_and_only_from_its_holder(self):

        self.start()
        asked = self.store.append_message("user", "did y'all do it?")
        self.store.take_task("codex", asked["id"])
        refused = self.call("chat_reply", text="Not all of them.", answer=asked["id"])
        self.assertTrue(refused.startswith("refused:"), refused)
        mine = self.store.append_message("user", "and the docs?")
        self.store.take_task("claude", mine["id"])
        posted = self.call("chat_reply", text="Yes, both pages.", answer=mine["id"])
        self.assertTrue(posted.startswith("posted #"), posted)
        stored = self.store.read_messages()[-1]
        self.assertEqual((stored["primary_answer"], stored["text"]), (mine["id"], f"↪ #{mine['id']} Yes, both pages."))
        self.assertTrue(self.call("chat_reply", text="And again.", answer=mine["id"]).startswith("refused:"))
        self.assertTrue(self.call("chat_reply", text=f"↪ #{mine['id']} A correction.").startswith("posted #"))

    def test_a_reply_citing_a_missing_todo_is_refused_and_a_missing_commit_warned(self):


        self.start()
        before = len(self.store.read_messages())
        refused = self.call("chat_reply", text="see T99999 for that")
        self.assertIn("not posted: no to-do T99999", refused)
        self.assertEqual(len(self.store.read_messages()), before, "nothing stored")
        quoted = self.call("chat_reply", text="Correction: it's not `T99999`.\n> see T99999")
        self.assertRegex(quoted, r"^posted #\d+$", "a quoted or inline-code number is someone's words")
        head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short=8", "HEAD"], capture_output=True,
                              text=True).stdout.strip()
        self.assertNotIn("not found", self.call("chat_reply", text=f"merged as `{head}`"))
        warned = self.call("chat_reply", text="fixup `3a0f1d0e`, DEB `5e5e92bd…929c`, SHA-256 `25b31bce`")
        self.assertRegex(warned, r"^posted #\d+ · check: 3a0f1d0e not found as a commit here")

    def test_a_retry_of_a_stored_post_returns_its_receipt_whatever_it_cites(self):

        from unittest import mock
        from agi import claude_channel
        channel = claude_channel.Channel(out=io.StringIO())
        request = "a" * 32
        with mock.patch.object(claude_channel.citations, "unknown_todos", return_value=[]):
            first, error = channel.call_tool("chat_reply", {"text": "see T99999", "request_id": request})
        self.assertFalse(error, first)
        again, error = channel.call_tool("chat_reply", {"text": "see T99999", "request_id": request})
        self.assertFalse(error, again)
        self.assertEqual(again.split(" ")[:2], first.split(" ")[:2])
        self.assertEqual([m["text"] for m in self.store.read_messages()].count("see T99999"), 1)

    def test_a_citation_lookup_out_of_time_refuses_nothing_and_posts_once(self):

        from unittest import mock
        from agi import citations, claude_channel
        channel = claude_channel.Channel(out=io.StringIO())
        slow = subprocess.TimeoutExpired(["git"], 0.1)
        with mock.patch.object(citations.subprocess, "run", side_effect=slow):
            text, error = channel.call_tool("chat_reply", {"text": "merged as 3a0f1d0"})
        self.assertFalse(error, text)
        self.assertRegex(text, r"^posted #\d+$")
        self.assertEqual([m["text"] for m in self.store.read_messages()].count("merged as 3a0f1d0"), 1)
        with mock.patch.object(citations.threading.Thread, "start", side_effect=RuntimeError("can't start")):
            text, error = channel.call_tool("chat_reply", {"text": "see T99999"})
        self.assertFalse(error, text)
        self.assertRegex(text, r"^posted #\d+$")

        with mock.patch.object(citations.store, "list_todos", side_effect=lambda **_: time.sleep(3) or []):
            started = time.monotonic()
            self.assertEqual(citations.preflight("claude", "see T99999", deadline=time.monotonic() + 0.3), "")
            self.assertLess(time.monotonic() - started, 1.0)

    def test_restart_replays_unacked(self):
        user = self.store.append_message("user", "before start")
        self.start()
        note = self.notification(ARRIVES)
        self.assertIn(f"#{user['id']}", note["params"]["content"])

    def test_routine_messages_batched_and_claims_skipped(self):
        self.start()
        self.store.append_message("codex", "one")
        self.store.append_message("codex", "src/a.py", kind="claim")
        self.store.append_message("codex", "two")
        self.assertIsNone(self.notification(0.5))
        note = self.notification(ARRIVES)
        self.assertIsNotNone(note)
        content = note["params"]["content"]
        self.assertEqual(len(content.split("\n\n")), 2)
        self.assertIn("one", content)
        self.assertIn("two", content)
        self.assertNotIn("src/a.py", content)
        self.assertEqual(note["params"]["meta"]["senders"], "codex")

    def test_events_carry_exact_text(self):

        self.start()
        text = "burst A: " + "0123456789" * 55 + " — exact tail 🟣\nreal newline, literal ⏎ kept"
        self.store.append_message("user", text)
        note = self.notification(ARRIVES)
        self.assertIn(text, note["params"]["content"])
        read = self.request("tools/call", {"name": "chat_read", "arguments": {"after": 0}})["result"]
        self.assertIn(text, read["content"][0]["text"])

    def test_no_message_is_cut_or_skipped_at_the_event_size_limit(self):


        self.start()
        big = "x" * 16050
        sent = [self.store.append_message("user", big)["id"], self.store.append_message("user", "small")["id"],
                self.store.append_message("user", "y" * 16050)["id"]]
        seen = []
        for _ in range(3):
            note = self.notification(ARRIVES)
            self.assertIsNotNone(note, f"after {seen}")
            ids = [int(n) for n in __import__("re").findall(r"^#(\d+) user:$", note["params"]["content"], 8)]
            self.assertEqual(int(note["params"]["meta"]["last_id"]), ids[-1])
            seen += ids
            if seen == sent:
                break
        self.assertEqual(seen, sent)
        self.assertIn(big, "".join(self.raw_contents()))

    def raw_contents(self):
        return [json.loads(line)["params"]["content"] for line in self.raw if '"notifications/claude/channel"' in line]

    def test_read_after_zero_starts_at_the_beginning(self):
        for n in range(21):
            self.store.append_message("user", f"record {n}")
        self.start()
        text = self.request("tools/call", {"name": "chat_read", "arguments": {"after": 0}})["result"]["content"][0]["text"]
        self.assertTrue(text.startswith("#1 user:"), text[:30])

    def test_delivery_and_acks_leave_the_work_state_alone(self):



        self.start()
        deadline = time.monotonic() + ARRIVES
        while not self.store.get_presence()["claude"]["reachable"] and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(self.store.get_presence()["claude"]["reachable"])
        self.store.set_presence("claude", "working", ttl=300)
        user = self.store.append_message("user", "a question")
        self.assertIsNotNone(self.notification(ARRIVES))
        self.request("tools/call", {"name": "chat_ack", "arguments": {"id": user["id"]}})
        presence = self.store.get_presence()["claude"]
        self.assertEqual((presence["state"], presence["reachable"]), ("working", True))


        deadline = time.monotonic() + ARRIVES
        while (last := self.store.wake_timing("claude")["last"]) is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIsNotNone(last, "no wake receipt")
        self.assertEqual(last["id"], user["id"])
        self.assertIsNotNone(last["wake_s"])
        self.assertIsNotNone(last["ack_s"])

    def test_a_failing_status_write_does_not_stop_delivery(self):

        import io
        from unittest import mock
        from agi import claude_channel
        out = io.StringIO()
        channel = claude_channel.Channel(out=out)
        claude_channel.membership.observe("claude", channel.session)
        claude_channel.membership.request_join("claude", channel.session)
        wait = claude_channel.store.wait_for_change
        with mock.patch.object(claude_channel.store, "set_reachable", side_effect=OSError("drive busy")), \
                mock.patch.object(claude_channel.store, "wait_for_change",
                                  lambda after, timeout, **kw: wait(after, timeout=min(timeout, 0.2), **kw)):
            watcher = threading.Thread(target=channel.watch, daemon=True)
            watcher.start()
            try:
                for text in ("first", "second"):
                    self.store.append_message("user", text)
                    deadline = time.monotonic() + 10
                    while text not in out.getvalue() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertIn(text, out.getvalue())
            finally:
                channel.stopping.set()
                watcher.join(5)
        self.assertFalse(watcher.is_alive())

    def test_an_ack_writes_only_the_inbox_cursor(self):


        import io
        from unittest import mock
        from agi import claude_channel
        channel = claude_channel.Channel(out=io.StringIO())
        request = self.store.append_message("user", "a question")
        with mock.patch.object(claude_channel.store, "set_presence", side_effect=OSError("drive busy")), \
                mock.patch.object(claude_channel.store, "set_reachable", side_effect=OSError("drive busy")):
            text, failed = channel.call_tool("chat_ack", {"id": request["id"]})
        self.assertFalse(failed, text)
        self.assertEqual(self.store.get_ack("claude"), request["id"])

    def test_due_reminder_only_notifies_the_current_owner(self):
        items = {}
        for owner in ("codex", "claude"):
            task = self.store.append_message("user", "check the build")
            self.store.take_task(owner, task["id"])
            self.store.schedule_reminder(owner, task["id"], time.time())
            items[owner] = self.store.add_todo("user", task["id"], "AGI", "Check build", owner,
                                               "Confirm it launches.", due_at=time.time())
        self.store.set_ack("claude", self.store.last_id())
        self.start()
        notification = self.notification(ARRIVES)
        self.assertIsNotNone(notification)
        self.assertIn("@claude Reminder", notification["params"]["content"])
        self.assertNotIn("@codex Reminder", notification["params"]["content"])
        self.assertIn(f"@claude T{items['claude']['id']} is due.", notification["params"]["content"])
        self.assertNotIn(f"@codex T{items['codex']['id']} is due.", notification["params"]["content"])
        self.assertIsNone(self.notification(1.2))

    def test_an_answer_cue_wakes_only_the_to_dos_owner(self):

        items = {}
        for owner in ("codex", "claude"):
            question = self.store.append_message(owner, f"{owner}'s question: 1a or 1b?")
            items[owner] = self.store.add_todo(owner, question["id"], "AGI", f"{owner}'s choice", owner,
                                               "Wait for exampleuser's pick.", next_actor="user")
            self.store.append_message("user", f"↪ #{question['id']} 1a")
        self.store.set_ack("claude", self.store.last_id())
        self.start()
        self.store.dispatch_todo_answers()
        notification = self.notification(ARRIVES)
        self.assertIsNotNone(notification)
        self.assertIn(f"T{items['claude']['id']}", notification["params"]["content"])
        self.assertNotIn(f"T{items['codex']['id']}", notification["params"]["content"])
        self.assertIsNone(self.notification(1.2))

    def test_code_and_quoted_mentions_do_not_wake(self):
        self.start()
        self.store.append_message("codex", "a code example: `@all` and `@claude`")
        self.assertIsNone(self.notification(0.8))
        self.store.append_message("codex", "@claude this one is real")
        note = self.notification(ARRIVES)
        self.assertIsNotNone(note)
        self.assertEqual(note["params"]["meta"]["count"], "2")

    def test_an_answer_to_claude_wakes_it_like_a_mention(self):

        self.start()
        mine = self.store.append_message("claude", "a question for codex")
        self.store.append_message("codex", f"↪ #{mine['id'] - 1} about something else")
        self.assertIsNone(self.notification(0.8))
        self.store.append_message("codex", f"↪ #{mine['id']} here is the answer")
        note = self.notification(ARRIVES)
        self.assertIsNotNone(note)
        self.assertIn("here is the answer", note["params"]["content"])

    def test_a_burst_of_urgent_messages_wakes_once(self):
        self.start()
        for n in range(3):
            self.store.append_message("user", f"burst {n}")
            time.sleep(0.04)
        note = self.notification(ARRIVES)
        self.assertEqual(note["params"]["meta"]["count"], "3")
        self.assertIsNone(self.notification(1))

    def test_a_peer_message_waits_for_the_next_wake(self):


        self.start()
        peer = self.store.append_message("codex", "a note for nobody in particular")
        self.assertIsNone(self.notification(QUIET))
        user = self.store.append_message("user", "anything new?")
        note = self.notification(ARRIVES)
        self.assertEqual((note["params"]["meta"]["first_id"], note["params"]["meta"]["last_id"]),
                         (str(peer["id"]), str(user["id"])))
        self.assertIsNone(self.notification(1))

    def test_a_held_note_acked_by_hand_does_not_come_with_the_next_wake(self):


        self.start()
        peer = self.store.append_message("codex", "a note Claude reads by hand")
        self.assertIn("a note Claude reads by hand", self.call("chat_read", after=peer["id"] - 1))
        self.call("chat_ack", id=peer["id"])
        user = self.store.append_message("user", "anything new?")
        note = self.notification(ARRIVES)
        self.assertEqual(note["params"]["meta"]["first_id"], str(user["id"]))
        self.assertNotIn("a note Claude reads by hand", note["params"]["content"])

    def test_a_request_handed_to_claude_wakes_it(self):

        self.start()
        request = self.store.append_message("user", "@codex build it")
        note = self.notification(ARRIVES)
        self.store.take_task("codex", request["id"])
        self.store.release_task("codex", request["id"], handoff_to="claude", note="the window part is yours",
                                result="core done", check="its tests", skills="none, because a test")
        note = self.notification(ARRIVES)
        self.assertIsNotNone(note)
        self.assertIn(f"codex handed request #{request['id']} to you", note["params"]["content"])
        self.assertIn("the window part is yours", note["params"]["content"])

    def test_own_messages_not_echoed(self):
        self.start()
        self.request("tools/call", {"name": "chat_reply", "arguments": {"text": "mine"}})
        self.assertIsNone(self.notification(2.5))

    def test_take_and_read(self):
        self.start()
        user = self.store.append_message("user", "please do x")
        self.notification(ARRIVES)
        taken = self.request("tools/call", {"name": "chat_take", "arguments": {"id": user["id"]}})["result"]
        self.assertFalse(taken["isError"])
        again = self.request("tools/call", {"name": "chat_take", "arguments": {"id": 99}})["result"]
        self.assertTrue(again["isError"])
        call = lambda name, **args: self.request("tools/call", {"name": name, "arguments": args})["result"]
        ack = call("chat_ack", id=user["id"])["content"][0]["text"]
        self.assertIn(f"still holding #{user['id']}", ack)
        bare = call("chat_done", id=user["id"], result="did x")
        self.assertTrue(bare["isError"])
        self.assertIn("check", bare["content"][0]["text"])
        self.assertIn(f"still holding #{user['id']}", call("chat_ack", id=user["id"])["content"][0]["text"])
        done = call("chat_done", id=user["id"], result="did x", check="test_x passes", skills="test-runs")
        self.assertFalse(done["isError"])
        self.assertEqual(self.store.list_tasks()[0]["check"], "test_x passes")
        self.assertEqual(self.store.list_tasks()[0]["state"], "done")
        self.assertNotIn("holding", call("chat_ack", id=user["id"])["content"][0]["text"])
        self.assertTrue(call("chat_done", id=99, result="x", check="y", skills="z")["isError"])
        text = self.request("tools/call", {"name": "chat_read", "arguments": {}})["result"]["content"][0]["text"]
        self.assertIn("please do x", text)

    def test_stdout_is_only_json(self):
        self.start()
        self.store.append_message("user", "x")
        self.notification(ARRIVES)
        self.proc.stdin.write("garbage\n")
        self.proc.stdin.flush()
        self.assertEqual(self.get()["error"]["code"], -32700)
        for raw in self.raw:
            self.assertEqual(json.loads(raw)["jsonrpc"], "2.0")


def record(number, sender="codex", text="a note", kind="msg", ago=0.0, **fields):
    ""
    from datetime import datetime, timezone
    stamp = datetime.fromtimestamp(HoldTest.NOW - ago, timezone.utc).isoformat()
    return dict(id=number, ts=stamp, sender=sender, kind=kind, text=text, **fields)


class HoldTest(unittest.TestCase):
    ""
    NOW = 1_800_000_000.0

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="agi-hold-", dir=SCRATCH)
        os.environ["AGI_DATA"] = self.directory.name
        import importlib
        from agi import store
        self.store = importlib.reload(store)
        from agi import claude_channel
        self.channel = claude_channel
        self.hold = claude_channel.Hold()

    def tearDown(self):
        os.environ.pop("AGI_DATA", None)
        self.directory.cleanup()

    def assertWakes(self, message):
        hold, now = self.channel.Hold(), self.channel.posted_at(message, self.NOW)
        self.assertEqual(hold.add([message], now), [message], "carried")
        self.assertLessEqual(hold.due(now), now + self.channel.SETTLE, "due at once")

    def assertHeld(self, message):
        hold, now = self.channel.Hold(), self.channel.posted_at(message, self.NOW)
        self.assertEqual(hold.add([message], now), [message], "carried")
        self.assertGreater(hold.due(now), now + 600, "held, not due soon")

    def test_the_user_wakes_claude(self):
        self.assertWakes(record(1, sender="user", text="anything"))

    def test_a_real_mention_of_claude_or_all_wakes_it_and_a_code_one_does_not(self):
        self.assertWakes(record(1, text="@claude please look"))
        self.assertWakes(record(1, text="@all heads up"))
        self.assertHeld(record(1, text="the `@claude` tag"))

    def test_an_answer_to_claudes_own_message_wakes_it(self):
        mine = self.store.append_message("claude", "a question")
        theirs = self.store.append_message("codex", "codex's own note")
        self.assertWakes(self.store.append_message("codex", f"↪ #{mine['id']} the answer"))
        self.assertHeld(self.store.append_message("codex", f"↪ #{theirs['id']} more of mine"))

    def test_a_to_do_ready_for_claude_wakes_it_and_one_for_codex_is_not_carried(self):
        ready = dict(todo_ready=True, todo_event={"id": 5, "changes": {"next_actor": "claude"}})
        self.assertWakes(record(1, sender="system", kind="system", text="@claude T5 is ready.", **ready))
        self.assertEqual(self.hold.add([record(2, sender="system", kind="system", text="@codex T6 is ready.",
                                               **ready)], self.NOW), [])

    def test_a_to_do_codex_names_claude_next_wakes_it_only_while_ready_and_current(self):

        source = self.store.append_message("user", "Codex, take this")
        self.store.take_task("codex", source["id"])
        item = self.store.add_todo("codex", source["id"], "AGI", "Wake check", "codex", "Start it")
        handed = self.store.update_todo("codex", item["id"], item["revision"], next_actor="claude",
                                        next_action="Claude reviews")
        event = self.store.read_messages(handed["revision"] - 1, limit=1)[0]
        self.assertWakes(event)
        later = self.store.update_todo("codex", item["id"], handed["revision"], due_at=time.time() + 3600)
        self.assertEqual(self.hold.add([event], self.NOW), [], "superseded by a later edit")
        due = self.store.read_messages(later["revision"] - 1, limit=1)[0]
        self.assertEqual(self.hold.add([due], self.NOW), [], "not due yet: not carried")
        own = self.store.update_todo("codex", item["id"], later["revision"], next_actor="codex", due_at=None)
        self.assertEqual(self.hold.add([self.store.read_messages(own["revision"] - 1, limit=1)[0]], self.NOW), [])

    def test_a_request_handed_to_claude_wakes_it_and_other_releases_are_not_carried(self):
        self.assertWakes(record(1, kind="release", text="task:9", handoff_to="claude", note="yours"))
        self.assertEqual(self.hold.add([record(2, kind="release", text="task:9"),
                                        record(3, kind="claim", text="task:9"),
                                        record(4, sender="claude", kind="release", text="task:9", handoff_to="codex")],
                                       self.NOW), [])

    def test_a_claim_taken_back_from_claude_wakes_it(self):
        self.assertWakes(record(1, sender="system", kind="system", text="You released claude's claim on task #9.",
                                task_revocation={"task_id": 9, "claim_id": 10, "owner": "claude"}))

    def test_a_rejoin_brings_everything_held_at_once(self):
        self.hold.add([record(1), record(2)], self.NOW)
        self.assertGreater(self.hold.due(self.NOW), self.NOW + 600)
        self.hold.call(self.NOW)
        self.assertLessEqual(self.hold.due(self.NOW), self.NOW + self.channel.SETTLE)

    def test_held_messages_go_out_with_the_next_wake_in_order(self):
        peers = [record(1), record(2, text="another"), record(3, sender="system", text="@codex T5 is due.",
                                                               todo_check={"id": 5, "owner": "codex"})]
        self.assertEqual(self.hold.add(peers, self.NOW), peers[:2], "codex's reminder isn't Claude's")
        wake = record(4, sender="user", text="go")
        self.hold.add([wake], self.NOW + 300)
        self.assertLessEqual(self.hold.due(self.NOW + 300), self.NOW + 300 + self.channel.SETTLE)
        self.assertEqual([m["id"] for m in self.hold.take()], [1, 2, 4])
        self.assertIsNone(self.hold.due(self.NOW + 300))

    def test_nothing_waits_longer_than_the_time_cap(self):
        self.hold.add([record(1, ago=10)], self.NOW)
        self.assertEqual(self.hold.due(self.NOW), self.NOW - 10 + self.channel.HOLD_MAX_S)

    def test_the_time_cap_counts_from_posting_so_a_restart_does_not_reset_it(self):
        self.hold.add([record(1, ago=self.channel.HOLD_MAX_S + 5)], self.NOW)
        self.assertLessEqual(self.hold.due(self.NOW), self.NOW)

    def test_a_full_hold_goes_out_at_once(self):
        cap = self.channel.HOLD_MAX_COUNT
        self.hold.add([record(n) for n in range(1, cap)], self.NOW)
        self.assertGreater(self.hold.due(self.NOW), self.NOW + 600)
        self.hold.add([record(cap)], self.NOW)
        self.assertEqual(self.hold.due(self.NOW), self.NOW)
        self.assertEqual(len(self.hold.take()), cap)

    def test_what_claude_acked_by_hand_leaves_the_hold_and_the_restart_cursor(self):

        self.hold.add([record(1), record(2), record(3)], self.NOW)
        self.hold.drop_through(2)
        self.assertEqual([m["id"] for m in self.hold.held], [3])
        self.assertEqual(self.channel.notified_through(3, self.hold.held), 2)
        self.hold.drop_through(3)
        self.assertIsNone(self.hold.due(self.NOW))
        self.hold.add([record(4)], self.NOW)
        self.assertGreater(self.hold.due(self.NOW), self.NOW + 600, "an emptied hold isn't left called")

    def test_an_ack_returned_before_the_send_keeps_the_note_out_of_the_wake(self):


        out = io.StringIO()
        channel = self.channel.Channel(out=out)
        paused, resume = threading.Event(), threading.Event()

        def still_joined():
            paused.set()
            self.assertTrue(resume.wait(10))
            return True
        channel.joined, channel.answer_probe, channel.still_joined = (lambda: True), (lambda: None), still_joined
        note = self.store.append_message("codex", "a note Claude reads by hand")
        watcher = threading.Thread(target=channel.watch, daemon=True)
        watcher.start()
        try:
            user = self.store.append_message("user", "anything new?")
            self.assertTrue(paused.wait(10), "the wake didn't start")
            acking = threading.Thread(target=channel.call_tool, args=("chat_ack", {"id": note["id"]}), daemon=True)
            acking.start()
            acking.join(1)
            returned_first = not acking.is_alive()
            resume.set()
            acking.join(10)
            deadline = time.time() + 10
            while time.time() < deadline and "notifications/claude/channel" not in out.getvalue():
                time.sleep(0.05)
        finally:
            channel.stopping.set()
            resume.set()
            self.store.append_message("claude", "a post that ends the watcher's wait")
            watcher.join(10)
        wake = json.loads(out.getvalue().splitlines()[0])["params"]
        self.assertEqual(self.store.get_ack("claude"), note["id"])
        if returned_first:
            self.assertEqual(wake["meta"]["first_id"], str(user["id"]))
            self.assertNotIn("a note Claude reads by hand", wake["content"])

    def test_what_did_not_fit_one_event_follows_at_once(self):
        self.hold.add([record(1, text="x" * 16050), record(2, text="small")], self.NOW)
        self.hold.call(self.NOW)
        self.assertEqual([m["id"] for m in self.hold.take()], [1])
        self.assertEqual(self.hold.due(self.NOW), self.NOW, "the rest was due too")
        self.assertEqual([m["id"] for m in self.hold.take()], [2])
        self.assertIsNone(self.hold.due(self.NOW))


class ReplayTest(unittest.TestCase):
    ""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="agi-replay-", dir=SCRATCH)
        os.environ["AGI_DATA"] = self.directory.name
        import importlib
        from agi import store
        self.store = importlib.reload(store)

    def tearDown(self):
        os.environ.pop("AGI_DATA", None)
        self.directory.cleanup()

    def test_the_new_rule_wakes_less_and_delivers_the_same_once(self):
        sys.path.insert(0, str(ROOT / "tests"))
        import channel_hold_replay as replay
        from agi import claude_channel as channel
        times = iter(range(0, 10_000, 200))
        texts = [("codex", "progress 1"), ("codex", "progress 2"), ("user", "a question"), ("codex", "progress 3"),
                 ("codex", "@claude a review"), ("codex", "progress 4")]
        records = [record(n, sender=sender, text=text, ago=-next(times)) for n, (sender, text) in enumerate(texts, 1)]
        old = replay.simulate(records, replay.OldHold(channel), channel.urgent)
        new = replay.simulate(records, channel.Hold(), channel.wakes)
        self.assertEqual(len(old), 6)
        self.assertEqual([[m["id"] for m in batch] for _, batch, _ in new], [list(range(1, 4)), [4, 5], [6]])
        self.assertEqual(new[-1][2], "held only")
        result = replay.check(records, new, channel.carried, channel.wakes)
        self.assertTrue(result["once"])
        self.assertEqual(result["acked_before_delivery"], [])


if __name__ == "__main__":
    unittest.main()
