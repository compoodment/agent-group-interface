"""Claude channel tests: the MCP server runs as a subprocess on a throwaway data root."""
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
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SCRATCH = os.environ.get("AGI_SCRATCH") or tempfile.gettempdir()
                                                                                                  # runner gives each run its own


ARRIVES = 10      # a notification that must come: returns when it does, so a loaded machine never fails it
QUIET = 1.5       # how long a notification that must NOT come is waited for: three times the channel's 0.5 s
                  # settle; these waits were 3-4 s and made up most of the file's 74 s on the Mini (T6663)

class ChannelTest(unittest.TestCase):
    # tests that prove a message is NOT held: routine messages wait a minute there, so an arrival within ARRIVES
    # can only be the immediate path, however slow the machine (a 2.5 s race flaked under integration load)
    LONG_HOLD = {"test_user_message_notifies_quickly_and_ack_works", "test_code_and_quoted_mentions_do_not_wake",
                 "test_an_answer_to_claude_wakes_it_like_a_mention", "test_a_peer_message_waits_for_the_next_wake",
                 "test_a_held_note_acked_by_hand_does_not_come_with_the_next_wake",
                 "test_a_request_handed_to_claude_wakes_it",
                 "test_with_your_messages_set_to_only_when_addressed_a_plain_user_message_waits_for_a_mention"}

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="agi-channel-", dir=SCRATCH)
        from tests.scratch_chat import native_room
        native_room(self.directory.name)
        cap = "120" if self._testMethodName in self.LONG_HOLD else "3"   # how long a held message may wait
        self.env = dict(os.environ, AGI_DATA=self.directory.name, CHANNEL_HOLD_MAX_S=cap,
                        PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1")
        for inherited in ("CLAUDE_CODE_SESSION_ID", "AGI_CHANNEL_SESSION"):   # run from inside a Claude session, the
            self.env.pop(inherited, None)                                    # tests mustn't share its ID
        self.proc = subprocess.Popen([sys.executable, "-m", "agi.claude_channel"], cwd=ROOT, env=self.env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True)
        self.lines, self.raw, self.next_id = queue.Queue(), [], 1
        threading.Thread(target=self.pump, daemon=True).start()
        # a store in this process on the same data root, for posting as other senders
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
            message = self.get(ARRIVES)             # a reply must come: on a loaded machine it can take over 5 s
            self.assertIsNotNone(message, f"no reply to {method}")
            if message.get("id") == ident:
                return message

    def start(self, version="2025-06-18", join=True):
        """The client's handshake, then, as the person says "join the chat", chat_join (#6019: joining is explicit)."""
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
        # the docs decision (#6291, #6353 2a): the running version's docs, a list first, then one section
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
        from agi import mcp_tools
        self.assertEqual(names, {item["name"] for item in mcp_tools.TOOLS} | {"chat_join", "chat_leave", "chat_confirm_delivery"})
        shared = [item for item in self.request("tools/list")["result"]["tools"] if item["name"] in mcp_tools.BY_NAME]
        self.assertEqual(shared, mcp_tools.TOOLS)          # the one schema, not a copy that can drift
        self.assertEqual(self.request("ping")["result"], {})

    def test_nothing_arrives_until_the_session_joins(self):
        # #6019: a window started without the flag loads the server too, so a session joins only when asked
        self.start(join=False)
        self.store.append_message("user", "@claude are you there?")
        notice = json.dumps(self.notification(ARRIVES))                 # only the one notice: no message text
        self.assertIn("no Claude session has joined", notice)
        self.assertNotIn("are you there?", notice)
        self.assertIn("joined", self.call("chat_join"))
        delivered = json.dumps(self.notification(ARRIVES))
        self.assertIn("are you there?", delivered)
        self.assertIn("1 message arrived while this session was away", delivered)

    def test_joining_records_the_folder_the_session_runs_in(self):
        # login startup resumes Claude in its own folder (#6605, Codex #6631): the server runs where Claude started it
        from agi import membership
        self.start()
        session = membership.status("claude")["session"]
        self.assertEqual(membership.workspace("claude", session), str(ROOT))

    def test_a_resumed_claude_session_is_still_the_joined_one_after_a_restart(self):
        # #6032: after a reboot, claude --continue resumes the same conversation with the same CLAUDE_CODE_SESSION_ID;
        # the chat still delivers to it without anyone approving it again, and a session left before stays quiet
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
        self.proc.stdin.close()                                         # the laptop goes down
        self.proc.wait(5)
        self.proc.stdout.close()
        boot()
        self.start(join=False)                                          # nobody says "join" after the reboot
        self.store.append_message("user", "@claude back after the reboot?")
        self.assertIn("back after the reboot", json.dumps(self.notification(ARRIVES)))

    def test_claude_hears_at_once_when_the_person_takes_a_request_back(self):
        # #6036: /unclaim writes a system record; Claude must not keep working on a request no longer its own
        self.start()
        request = self.store.append_message("user", "please look at the footer")
        # seen first, then taken, as Claude does: a take's reply read first would consume the notification (Codex, #10296)
        self.assertIn("please look at the footer", json.dumps(self.notification(ARRIVES)))   # the request itself
        self.call("chat_task", action="take", id=request["id"])
        claim = self.store.task_claim(request["id"])
        self.store.release_task_claim(request["id"], claim["claim_id"])
        delivered = json.dumps(self.notification(ARRIVES))
        self.assertIn(f"The person took #{request['id']} back from you", delivered)

    def test_a_session_nobody_joined_is_told_once_that_messages_wait(self):
        # 2026-11-22: after the update, the channel went quiet and so did Claude, since it's what wakes Claude
        self.start(join=False)
        self.store.append_message("user", "@claude are you there?")
        self.store.append_message("user", "@claude hello?")
        notice = json.dumps(self.notification(ARRIVES))
        self.assertIn("are waiting, but no Claude session has joined the chat", notice)
        self.assertNotIn("are you there?", notice)                      # the messages only after joining
        self.store.append_message("user", "@claude still?")
        self.assertIsNone(self.notification(QUIET))                         # once, not per message
        self.call("chat_join")
        self.assertIn("still?", json.dumps(self.notification(ARRIVES)))

    def test_a_session_that_left_by_choice_is_not_nudged(self):
        self.start()
        self.call("chat_leave")
        self.store.append_message("user", "@claude anything?")
        self.assertIsNone(self.notification(QUIET))

    def test_a_delivery_test_reaches_the_joined_session_and_comes_back_confirmed(self):
        # /who test claude (#6020, Codex #6097): one notice, confirmed by chat_confirm_delivery, no post and no ack moved
        from agi import delivery_probe
        self.start()
        before = self.store.get_ack("claude")
        delivery_probe.request("claude")
        notice = self.notification(ARRIVES)
        probe = notice["params"]["meta"]["delivery_test"]
        self.assertIn("AGI delivery test", notice["params"]["content"])
        self.assertIn("confirmed", self.call("chat_confirm_delivery", id=probe))
        self.assertEqual(delivery_probe.status("claude")["state"], "confirmed")
        self.assertEqual(self.store.get_ack("claude"), before)
        self.assertEqual([m for m in self.store.read_messages(0) if m["kind"] == "msg"], [])   # nothing posted

    def test_evidence_suggests_the_skills_recorded_since_the_claim(self):
        # #6059: skills come from receipts, not memory; the agent reviews them before chat_task done
        from agi import skills
        self.start()
        request = self.store.append_message("user", "@claude please tidy the footer")
        self.call("chat_task", action="take", id=request["id"])
        found = json.loads(self.call("chat_task_evidence", id=request["id"]))
        self.assertEqual(found["skills"], [])
        shelf = Path(self.directory.name) / "skills-shelf"               # an installed skill, read after the claim
        (shelf / "clean-ui").mkdir(parents=True)
        (shelf / "clean-ui" / "SKILL.md").write_text("# Clean UI\n")
        os.environ["AGI_SKILLS_DIR"] = str(shelf)
        try:
            skills.read("claude", "clean-ui")
        finally:
            os.environ.pop("AGI_SKILLS_DIR")
        self.assertEqual(json.loads(self.call("chat_task_evidence", id=request["id"]))["skills"], ["clean-ui"])

    def reboot_into(self, conversation):
        """The laptop goes down and Claude's conversation is resumed: a new channel process with the same ID."""
        self.proc.stdin.close()
        self.proc.wait(5)
        self.proc.stdout.close()
        self.env["CLAUDE_CODE_SESSION_ID"] = conversation
        self.proc = subprocess.Popen([sys.executable, "-m", "agi.claude_channel"], cwd=ROOT, env=self.env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        self.lines, self.raw, self.next_id = queue.Queue(), [], 1
        threading.Thread(target=self.pump, daemon=True).start()

    def test_reboot_with_two_sessions_in_one_folder_keeps_the_joined_one(self):
        # the reboot rehearsal (#6032, #6130): two Claude conversations in one folder; after a reboot only the one
        # that was joined gets messages, without anyone saying join, and the other doesn't take over
        from agi import membership
        joined, other = "5f0c2a1e-0000-4000-8000-0000000000a1", "5f0c2a1e-0000-4000-8000-0000000000b2"
        self.reboot_into(joined)
        self.start()
        membership.observe("claude", other)
        self.assertEqual(membership.request_join("claude", other)["pending"], other)   # it can only ask
        self.reboot_into(joined)
        self.start(join=False)
        self.store.append_message("user", "@claude after the reboot")
        self.assertIn("after the reboot", json.dumps(self.notification(ARRIVES)))
        self.assertEqual(membership.status("claude")["session"], joined)

    def test_reboot_after_leaving_stays_quiet(self):
        # the reboot rehearsal (#6032, #6130): a conversation that left before shutdown reopens quietly: no
        # messages and no "messages are waiting" nudge, until the person asks it to join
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
        self.assertIsNotNone(status["session"])                         # left by choice, not never-joined
        membership.resume("claude")                                     # /join claude, from the chat screen
        delivered = json.dumps(self.notification(ARRIVES))
        self.assertIn("2 messages arrived while this session was away", delivered)
        self.assertIn("one", delivered)
        self.assertIn("two", delivered)

    def test_leaving_and_rejoining_between_two_looks_still_catches_up(self):
        # Codex (#6047): joined before and after, but a new revision in between is a rejoin, from the ack
        import io
        from unittest import mock
        from agi import claude_channel, membership
        out = io.StringIO()
        channel = claude_channel.Channel(out=out)
        membership.observe("claude", channel.session)
        membership.request_join("claude", channel.session)
        self.assertTrue(channel.joined())
        first = self.store.append_message("user", "@claude missed while away")
        channel.delivered = first["id"]                                 # read, but not handled (no ack)
        membership.leave("claude")
        membership.resume("claude")                                     # both before the channel looks again
        self.assertTrue(channel.joined())
        self.assertTrue(channel.away)                                   # treated as a rejoin
        self.assertFalse(membership.can_deliver("claude", channel.session, revision="0" * 32))

    def test_a_second_session_asks_and_the_person_moves_claude_there(self):
        self.start()
        other = subprocess.Popen([sys.executable, "-m", "agi.claude_channel"], cwd=ROOT, env=self.env,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)

        def stop_other():                           # before tearDown removes the data folder (an addCleanup runs
            other.stdin.close()                     # after it, and the gate caught this one still writing, #6040)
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
            membership.resume("claude", session=pending)                    # the person says yes in the chat screen
            self.store.append_message("user", "@claude which one of you gets this?")
            self.assertIsNone(self.notification(QUIET))                         # the first session no longer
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
        """The channel run from a copy of the code that the test can change under it, checking it every 0.2 s;
        run_from(copy) can return another path to start it through (an install's `current` link)."""
        import shutil
        self.proc.stdin.close()
        self.proc.wait(5)
        self.proc.stdout.close()
        copy = Path(self.directory.name) / "code"
        shutil.copytree(ROOT / "agi", copy / "agi", ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("VERSION", "CHANGELOG.md"):                     # read by the package at import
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

    def test_channel_reload_waits_out_an_offline_chat_switch(self):
        import fcntl
        source = self.relaunch_from_a_copy()
        self.start()
        self.store.append_message("user", "@claude already delivered")
        self.assertIn("already delivered", json.dumps(self.notification(ARRIVES)))
        data = Path(self.directory.name)
        marker = data.with_name(f".{data.name}.maintenance.lock")
        signal = data / "resuming"
        pid = self.proc.pid
        with marker.open("xb") as lock:
            self.addCleanup(marker.unlink, missing_ok=True)
            fcntl.flock(lock, fcntl.LOCK_EX)
            # Instrument only the replacement's entry point. The import probe must still finish.
            code = source.read_text().replace("def main():\n", f"def main():\n    Path({str(signal)!r}).touch()\n")
            source.write_text(code)
            deadline = time.monotonic() + 20
            while not signal.exists() and self.proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(signal.exists())
            self.assertIsNone(self.get(0.7), "new channel announced itself before the switch finished")
            self.assertIsNone(self.proc.poll())
            self.store.append_message("user", "@claude queued during switch")
        message = json.dumps(self.notification(ARRIVES))
        self.assertEqual(self.proc.pid, pid)
        self.assertTrue(any("tools/list_changed" in line for line in self.raw) or
                        self.get(ARRIVES)["method"] == "notifications/tools/list_changed")
        self.assertIn("queued during switch", message)
        self.assertNotIn("already delivered", message)
        self.assertIn("chat_post", self.tool_names())

    def test_new_code_on_disk_takes_over_the_same_connection(self):
        # the user (#5588): the channel ran day-old code until a manual /mcp reconnect (#5577). Now it replaces
        # itself in place: same process, same pipes, no new handshake, the new tools announced (Codex, #5593)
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
        self.assertIn("chat_probe", self.tool_names())                  # the new code answers
        self.assertEqual(self.proc.pid, pid)                           # in the same process, on the same pipes
        self.assertTrue(any("tools/list_changed" in line for line in self.raw))
        result = self.request("tools/call", {"name": "chat_post", "arguments": {"text": "after the change"}})["result"]
        self.assertFalse(result["isError"])                            # a reply after it lands exactly once
        self.assertEqual([m["text"] for m in self.store.read_messages()].count("after the change"), 1)
        self.store.append_message("user", "@claude after the restart")
        delivered = self.notification(ARRIVES)
        self.assertIn("after the restart", json.dumps(delivered))
        self.assertNotIn("before the change", json.dumps(delivered))    # nothing handed over twice

    def test_a_reload_sends_a_held_message_once_and_nothing_twice(self):
        # the audit (#6817) and Codex (#6823, #6830, #6844): a peer message read and held for its batch was lost when
        # new code reloaded the channel; an earlier, delivered and still unacked one mustn't come again either
        marker = Path(self.directory.name) / "held"
        self.env.update(CHANNEL_HOLD_MAX_S="120", AGI_TEST_HELD=str(marker))   # only the barrier releases it (#10296)

        def instrument(copy):                           # the copy names the IDs it holds (test only), before it starts
            source = copy / "agi" / "claude_channel.py"
            source.write_text(source.read_text().replace("            self.held += fresh\n",
                "            self.held += fresh\n            __import__('pathlib').Path(__import__('os').environ"
                "['AGI_TEST_HELD']).write_text(' '.join(str(m['id']) for m in self.held))\n", 1))
            return copy
        source = self.relaunch_from_a_copy(run_from=instrument)
        self.start()
        self.store.append_message("user", "@claude delivered first")
        self.assertIn("delivered first", json.dumps(self.notification(ARRIVES)))   # handed over, left unacked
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
        self.assertIn("chat_probe", self.tool_names())  # reloaded in place
        # a wake carries everything held or still owed, in order (T9713), so the next one shows at once what the
        # new code holds, instead of waiting out the hold and then a quiet stretch (T6663: 28 s of this file's run)
        barrier = self.store.append_message("user", "@claude anything else?")
        note = self.notification(ARRIVES)
        after = json.dumps(note)
        self.assertEqual(after.count("peer note while held"), 1)   # the held one, once
        self.assertNotIn("delivered first", after)                  # and not the one already handed over
        self.assertEqual(note["params"]["meta"]["last_id"], str(barrier["id"]))

    def test_an_update_that_moves_the_current_link_takes_over(self):
        # an install keeps versions side by side and switches `current` in one step (#5968, Codex #5963). A channel
        # registered through the link (agi connect does that) sees the switch, because code_stamp() resolves the link
        # on every check, and restarts into the new version, because PYTHONPATH still names the link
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
        os.replace(prefix / "current.new", prefix / "current")           # the update's one-step switch
        deadline = time.time() + 20
        while time.time() < deadline and "chat_probe" not in self.tool_names():
            time.sleep(0.3)
        self.assertIn("chat_probe", self.tool_names())
        self.assertEqual(self.proc.pid, pid)

    def test_broken_new_code_keeps_the_running_version(self):
        source = self.relaunch_from_a_copy()
        self.start()
        source.write_text(source.read_text() + "\nthis is not python\n")
        time.sleep(2)                                                  # well past settling and the import check
        result = self.request("tools/call", {"name": "chat_post", "arguments": {"text": "still here"}})["result"]
        self.assertFalse(result["isError"])
        self.assertIsNone(self.proc.poll())

    def test_a_client_that_leaves_wins_over_a_reload(self):
        source = self.relaunch_from_a_copy()
        self.start()
        source.write_text(source.read_text() + "\n# changed\n")
        self.proc.stdin.close()                                        # the client goes as the change lands
        self.assertEqual(self.proc.wait(10), 0)

    def test_a_reply_with_choices_is_a_marked_question_and_its_answer_a_decision(self):
        # T4178: Claude marks a question in the reply itself, not with a separate command it could forget
        self.start()
        result = self.request("tools/call", {"name": "chat_post", "arguments": {
            "text": "Which one? 1a red 1b blue", "choices": ["1a", "1b"], "project": "AGI"}})["result"]
        self.assertFalse(result["isError"], result)
        question = self.store.read_messages()[-1]
        self.assertEqual(question["decision_prompt"], {"project": "AGI", "choices": ["1a", "1b"]})
        self.store.append_message("user", f"↪ #{question['id']} 1b")
        [decision] = self.store.list_decisions()
        self.assertEqual(decision["selections"]["1"]["choice"], "1b")
        missing = self.request("tools/call", {"name": "chat_post", "arguments": {
            "text": "Which? 1a 1b", "choices": ["1a", "1b"]}})["result"]
        self.assertTrue(missing["isError"])                     # a question needs its project
        self.assertIn("project", missing["content"][0]["text"])

    def test_reply_appends_as_claude(self):
        self.start()
        result = self.request("tools/call", {"name": "chat_post", "arguments": {"text": "hi there"}})["result"]
        self.assertFalse(result["isError"])
        last = self.store.read_messages()[-1]
        self.assertEqual((last["sender"], last["text"]), ("claude", "hi there"))

    def test_a_reply_whose_write_landed_before_an_error_retries_without_a_second_copy(self):
        # Codex's audit (#5554): the reply was appended, a directory sync then failed and returned an error, and the
        # retry posted a second copy. The error now gives the post's request id, and a retry with it returns the
        # first post
        import io
        from unittest import mock
        from agi import claude_channel
        channel = claude_channel.Channel(out=io.StringIO())
        real, failed = self.store._sync_directory, []

        def once(path):                     # the first sync after the append fails; the record is already written
            if not failed:
                failed.append(path)
                raise OSError(5, "Input/output error")
            return real(path)

        with mock.patch.object(self.store, "_sync_directory", once):
            text, error = channel.call_tool("chat_post", {"text": "posted once"})
        self.assertTrue(error, text)
        self.assertEqual([m["text"] for m in self.store.read_messages()].count("posted once"), 1)   # it did land
        request_id = json.loads(text)["error"].rsplit("request_id ", 1)[1].split()[0]
        text, error = channel.call_tool("chat_post", {"text": "posted once", "request_id": request_id})
        self.assertFalse(error, text)
        copies = [m for m in self.store.read_messages() if m["text"] == "posted once"]
        self.assertEqual(len(copies), 1)
        self.assertEqual(json.loads(text)["id"], copies[0]["id"])

    def test_a_reply_into_codexs_request_says_whose_it_is_and_what_codex_is_doing(self):
        # the user (#5215-#5218): Codex offered a GitHub rename Claude was already doing; the reply's result says
        # whose request it went into and what they're doing, and Claude's own claims carry what Claude is doing
        self.start()
        asked = self.store.append_message("user", "rename the repo")
        self.store.take_task("codex", asked["id"], doing="renaming the GitHub repositories")
        call = lambda name, **arguments: self.request("tools/call", {"name": name, "arguments": arguments})["result"]
        result = call("chat_post", text=f"↪ #{asked['id']} I can do that")   # claimed: refused, saying by whom (#25215)
        self.assertTrue(result["isError"])
        self.assertIn("codex's request (codex is renaming the GitHub repositories)", result["content"][0]["text"])
        mine = self.store.append_message("user", "and the docs")
        self.assertFalse(call("chat_task", action="take", id=mine["id"], doing="writing the docs")["isError"])
        self.assertFalse(call("chat_task", action="doing", id=mine["id"], doing="checking the links")["isError"])
        own = call("chat_post", text=f"↪ #{mine['id']} on it")
        self.assertNotIn("task_hint", json.loads(own["content"][0]["text"]))   # Claude's own request: nothing to warn about

    def test_a_promise_for_later_comes_back_as_a_question_not_a_todo(self):
        # the user (#5297): AGI asks whether a promise is a to-do; the agent checks; nothing is created by itself
        self.start()
        asked = self.store.append_message("user", "fix the footer")
        call = lambda text: json.loads(self.request("tools/call", {"name": "chat_post",
                                                                   "arguments": {"text": text}})["result"]["content"][0]["text"])
        before = len(self.store.list_todos(include_done=True))
        promised = call(f"↪ #{asked['id']} Done for the page.\nI'll check the phone layout later.")
        self.assertEqual(promised["todo_hint"]["candidate"], "I'll check the phone layout later.")
        self.assertEqual(promised["todo_hint"]["source_id"], asked["id"])
        self.assertEqual(len(self.store.list_todos(include_done=True)), before)     # asked, never recorded by itself
        self.assertNotIn("todo_hint", call(f"↪ #{asked['id']} The footer is fixed and live."))

    def test_user_message_notifies_quickly_and_ack_works(self):
        self.start()
        user = self.store.append_message("user", "hello claude")
        note = self.notification(ARRIVES)
        self.assertIsNotNone(note)
        self.assertEqual(note["params"]["meta"]["last_id"], str(user["id"]))
        self.assertIn(f"#{user['id']} user:\nhello claude", note["params"]["content"])
        self.assertEqual(self.store.get_ack("claude"), 0)  # never acked by the server itself
        ack = self.request("tools/call", {"name": "chat_ack", "arguments": {"id": user["id"]}})["result"]
        self.assertFalse(ack["isError"])
        self.assertEqual(self.store.get_ack("claude"), user["id"])
        bad = self.request("tools/call", {"name": "chat_ack", "arguments": {"id": 999}})["result"]
        self.assertTrue(bad["isError"])

    def test_a_restart_skips_only_what_was_handed_over(self):
        # the audit (#6817, Codex #6823): a peer message read and held for its batch was lost on a reload, because
        # the cursor the restart exports moved when it was read; and a split batch must send its second page once
        from agi.claude_channel import notified_through
        row = lambda n: {"id": n}
        self.assertEqual(notified_through(12, []), 12, "nothing held: everything read was handed over")
        self.assertEqual(notified_through(12, [row(11), row(12)]), 10, "held 11 and 12 come again after a reload")
        # page one (7, 8) sent, page two (9, 12) still held, 10 and 11 were filtered (claims): page two once
        self.assertEqual(notified_through(12, [row(9), row(12)]), 8)

    def test_an_answer_is_one_per_request_and_only_from_its_holder(self):
        # T10422/T10442: #10302 got two status answers; the request's holder gives the one answer
        self.start()
        asked = self.store.append_message("user", "did y'all do it?")
        self.store.take_task("codex", asked["id"])
        refused = self.request("tools/call", {"name": "chat_post", "arguments": {
            "text": "Not all of them.", "primary_answer": asked["id"]}})["result"]
        self.assertTrue(refused["isError"], refused)
        mine = self.store.append_message("user", "and the docs?")
        self.store.take_task("claude", mine["id"])
        posted = json.loads(self.call("chat_post", text="Yes, both pages.", primary_answer=mine["id"]))
        self.assertEqual(posted["primary_answer"], mine["id"])
        stored = self.store.read_messages()[-1]
        self.assertEqual((stored["primary_answer"], stored["text"]), (mine["id"], f"↪ #{mine['id']} Yes, both pages."))
        again = self.request("tools/call", {"name": "chat_post", "arguments": {
            "text": "And again.", "primary_answer": mine["id"]}})["result"]
        self.assertTrue(again["isError"])
        self.assertIn("id", json.loads(self.call("chat_post", text=f"↪ #{mine['id']} A correction.")))

    def test_a_reply_citing_a_missing_todo_is_refused_and_a_missing_commit_warned(self):
        # T9939: numbers typed from memory (#9318, #10030) were in the chat before the note came; a missing to-do now
        # refuses the post, nothing stored; a commit only warns (Codex, #10226)
        self.start()
        before = len(self.store.read_messages())
        refused = self.request("tools/call", {"name": "chat_post", "arguments": {"text": "see T99999 for that"}})["result"]
        self.assertTrue(refused["isError"])
        self.assertIn("not posted: no to-do T99999", json.loads(refused["content"][0]["text"])["error"])
        self.assertEqual(len(self.store.read_messages()), before, "nothing stored")
        quoted = self.call("chat_post", text="Correction: it's not `T99999`.\n> see T99999")
        self.assertNotIn("citation_warning", json.loads(quoted), "a quoted or inline-code number is someone's words")
        head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short=8", "HEAD"], capture_output=True,
                              text=True).stdout.strip()
        self.assertNotIn("citation_warning", json.loads(self.call("chat_post", text=f"merged as `{head}`")))
        warned = json.loads(self.call("chat_post", text="fixup `3a0f1d0e`, DEB `5e5e92bd…929c`, SHA-256 `25b31bce`"))
        self.assertRegex(warned["citation_warning"], r"^3a0f1d0e not found as a commit here")

    def test_a_retry_of_a_stored_post_returns_its_receipt_whatever_it_cites(self):
        # Codex (#10224): the same request id after the post was stored returns that post, not a refusal
        from unittest import mock
        from agi import citations, claude_channel
        channel = claude_channel.Channel(out=io.StringIO())
        request = "a" * 32
        with mock.patch.object(citations, "unknown_todos", return_value=[]):
            first, error = channel.call_tool("chat_post", {"text": "see T99999", "request_id": request})
        self.assertFalse(error, first)
        again, error = channel.call_tool("chat_post", {"text": "see T99999", "request_id": request})
        self.assertFalse(error, again)
        self.assertEqual(json.loads(again)["id"], json.loads(first)["id"])
        self.assertEqual([m["text"] for m in self.store.read_messages()].count("see T99999"), 1)

    def test_a_citation_lookup_out_of_time_refuses_nothing_and_posts_once(self):
        # Codex (#6975, #10201): an undecided lookup stays undecided: the post goes out as before
        from unittest import mock
        from agi import citations, claude_channel
        channel = claude_channel.Channel(out=io.StringIO())
        slow = subprocess.TimeoutExpired(["git"], 0.1)
        with mock.patch.object(citations.subprocess, "run", side_effect=slow):
            text, error = channel.call_tool("chat_post", {"text": "merged as 3a0f1d0"})
        self.assertFalse(error, text)
        self.assertIsInstance(json.loads(text)["id"], int)
        self.assertEqual([m["text"] for m in self.store.read_messages()].count("merged as 3a0f1d0"), 1)
        with mock.patch.object(citations.threading.Thread, "start", side_effect=RuntimeError("can't start")):
            text, error = channel.call_tool("chat_post", {"text": "see T99999"})   # no worker: not refused
        self.assertFalse(error, text)
        self.assertIsInstance(json.loads(text)["id"], int)
        # the to-do list behind a busy lock: gives up at the deadline instead of waiting (#6978)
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
        self.assertIsNone(self.notification(0.5))  # held, not immediate
        note = self.notification(ARRIVES)
        self.assertIsNotNone(note)
        content = note["params"]["content"]
        self.assertEqual(len(content.split("\n\n")), 2)     # two messages, each a header and its text
        self.assertIn("one", content)
        self.assertIn("two", content)
        self.assertNotIn("src/a.py", content)
        self.assertEqual(note["params"]["meta"]["senders"], "codex")

    def test_events_carry_exact_text(self):
        # the real run (#1176-): a 582-character message lost its tail, and a typed ⏎ looked like a line break
        self.start()
        text = "burst A: " + "0123456789" * 55 + " — exact tail 🟣\nreal newline, literal ⏎ kept"
        self.store.append_message("user", text)
        note = self.notification(ARRIVES)
        self.assertIn(text, note["params"]["content"])
        read = self.request("tools/call", {"name": "chat_read", "arguments": {"after": 0}})["result"]
        self.assertIn(text, [row[3] for row in json.loads(read["content"][0]["text"])["messages"]])

    def test_no_message_is_cut_or_skipped_at_the_event_size_limit(self):
        # Codex's review: a first message over the limit wasn't capped, and an omitted later one still showed as
        # last_id, so acking it would skip text Claude never saw
        self.start()
        big = "x" * 16050
        sent = [self.store.append_message("user", big)["id"], self.store.append_message("user", "small")["id"],
                self.store.append_message("user", "y" * 16050)["id"]]
        seen = []
        for _ in range(3):
            note = self.notification(ARRIVES)
            self.assertIsNotNone(note, f"after {seen}")
            ids = [int(n) for n in __import__("re").findall(r"^#(\d+) user:$", note["params"]["content"], 8)]
            self.assertEqual(int(note["params"]["meta"]["last_id"]), ids[-1])   # last_id = last carried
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
        self.assertEqual(json.loads(text)["messages"][0][:2], [1, "user"])
        newest = json.loads(self.call("chat_read"))            # no `after`: this channel shows the last 20, not the inbox
        self.assertEqual([row[0] for row in newest["messages"]], list(range(2, 22)))
        self.assertEqual(newest["through"], 21)
        self.assertEqual(self.store.get_ack("claude"), 0)

    def test_delivery_and_acks_leave_the_work_state_alone(self):
        # the user (#1500, #1505): a status must be true. Deliveries and acks said nothing about whether Claude
        # was working (they marked "working" until an ack, then "listening" through hours of work); now the
        # channel only keeps Claude reachable, and work comes from Claude's own turns
        self.start()
        deadline = time.monotonic() + ARRIVES                    # the channel's loop renews it once running
        while not self.store.get_presence()["claude"]["reachable"] and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(self.store.get_presence()["claude"]["reachable"])
        self.store.set_presence("claude", "working", ttl=300)          # as the turn hook reports it
        user = self.store.append_message("user", "a question")
        self.assertIsNotNone(self.notification(ARRIVES))
        self.request("tools/call", {"name": "chat_ack", "arguments": {"id": user["id"]}})
        presence = self.store.get_presence()["claude"]
        self.assertEqual((presence["state"], presence["reachable"]), ("working", True))
        # /who can time the wake and the handling. The channel writes the receipt just after the notification
        # goes out, so a busy drive can land it after the ack (the gate run of b6c9468, "drive busy"): wait for it
        deadline = time.monotonic() + ARRIVES
        while (last := self.store.wake_timing("claude")["last"]) is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertIsNotNone(last, "no wake receipt")
        self.assertEqual(last["id"], user["id"])
        self.assertIsNotNone(last["wake_s"])
        self.assertIsNotNone(last["ack_s"])

    def test_a_failing_status_write_does_not_stop_delivery(self):
        # Codex (#1242): a status write error ended the watcher, after which messages stopped silently
        import io
        from unittest import mock
        from agi import claude_channel
        out = io.StringIO()
        channel = claude_channel.Channel(out=out)
        claude_channel.membership.observe("claude", channel.session)       # the session joined, as a person asks
        claude_channel.membership.request_join("claude", channel.session)
        wait = claude_channel.store.wait_for_change
        with mock.patch.object(claude_channel.store, "set_reachable", side_effect=OSError("drive busy")), \
                mock.patch.object(claude_channel.store, "wait_for_change",   # short, so it can stop promptly
                                  lambda after, timeout, **kw: wait(after, timeout=min(timeout, 0.2), **kw)):
            watcher = threading.Thread(target=channel.watch, daemon=True)
            watcher.start()
            try:
                for text in ("first", "second"):
                    self.store.append_message("user", text)
                    deadline = time.monotonic() + 10
                    while text not in out.getvalue() and time.monotonic() < deadline:
                        time.sleep(0.05)
                    self.assertIn(text, out.getvalue())             # delivered, and still watching after
            finally:
                channel.stopping.set()                              # nothing may keep writing into this folder
                watcher.join(5)
        self.assertFalse(watcher.is_alive())

    def test_an_ack_writes_only_the_inbox_cursor(self):
        # Codex (#1244): an ack once failed on its status write after the cursor committed; it writes no status
        # at all now (#1512), so presence failing can't touch it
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
        # Codex's T5654: the user answers a to-do's question; the owner gets a cue, the other agent isn't woken
        items = {}
        for owner in ("codex", "claude"):
            question = self.store.append_message(owner, f"{owner}'s question: 1a or 1b?")
            items[owner] = self.store.add_todo(owner, question["id"], "AGI", f"{owner}'s choice", owner,
                                               "Which option do you pick?", next_actor="user")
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
        self.assertIsNone(self.notification(0.8))           # held like any routine message
        self.store.append_message("codex", "@claude this one is real")
        note = self.notification(ARRIVES)                   # the held example comes with it, not before it
        self.assertIsNotNone(note)
        self.assertEqual(note["params"]["meta"]["count"], "2")

    def test_an_answer_to_claude_wakes_it_like_a_mention(self):
        # live run (#1665/#1666): Codex's '↪ #1665' answer to Claude's #1665 waited out the 45 s quiet
        self.start()
        mine = self.store.append_message("claude", "a question for codex")
        self.store.append_message("codex", f"↪ #{mine['id'] - 1} about something else")   # not Claude's
        self.assertIsNone(self.notification(0.8))           # held like any routine message
        self.store.append_message("codex", f"↪ #{mine['id']} here is the answer")
        note = self.notification(ARRIVES)
        self.assertIsNotNone(note)
        self.assertIn("here is the answer", note["params"]["content"])

    def test_a_burst_of_urgent_messages_wakes_once(self):
        self.start()
        for n in range(3):                                   # 40 ms apart, as in the real run
            self.store.append_message("user", f"burst {n}")
            time.sleep(0.04)
        note = self.notification(ARRIVES)
        self.assertEqual(note["params"]["meta"]["count"], "3")
        self.assertIsNone(self.notification(1))

    def test_a_peer_message_waits_for_the_next_wake(self):
        # T9713: an unaddressed peer message no longer goes out after 45 s on its own; it waits, in order, for the
        # next message that wakes Claude, and that one event carries both
        self.start()
        peer = self.store.append_message("codex", "a note for nobody in particular")
        self.assertIsNone(self.notification(QUIET))         # past the old 1 s quiet these tests used
        user = self.store.append_message("user", "anything new?")
        note = self.notification(ARRIVES)
        self.assertEqual((note["params"]["meta"]["first_id"], note["params"]["meta"]["last_id"]),
                         (str(peer["id"]), str(user["id"])))
        self.assertIsNone(self.notification(1))

    def test_a_held_note_acked_by_hand_does_not_come_with_the_next_wake(self):
        # Codex's review of 332948f (#9764): Claude read a held peer note with chat_read and acked it; the next wake
        # carried it again, as if unhandled
        self.start()
        peer = self.store.append_message("codex", "a note Claude reads by hand")
        self.assertEqual(json.loads(self.call("chat_read", after=peer["id"] - 1))["messages"][0][3],
                         "a note Claude reads by hand")
        self.call("chat_ack", id=peer["id"])
        user = self.store.append_message("user", "anything new?")
        note = self.notification(ARRIVES)
        self.assertEqual(note["params"]["meta"]["first_id"], str(user["id"]))
        self.assertNotIn("a note Claude reads by hand", note["params"]["content"])

    def test_a_request_handed_to_claude_wakes_it(self):
        # T9713: a handover by name is an assignment, so it wakes Claude at once and says what it means
        self.start()
        request = self.store.append_message("user", "@codex build it")
        note = self.notification(ARRIVES)                   # the user wakes Claude too
        self.store.take_task("codex", request["id"])
        self.store.release_task("codex", request["id"], handoff_to="claude", note="the window part is yours",
                                result="core done", check="its tests", skills="none, because a test")
        note = self.notification(ARRIVES)
        self.assertIsNotNone(note)
        self.assertIn(f"codex handed request #{request['id']} to you", note["params"]["content"])
        self.assertIn("the window part is yours", note["params"]["content"])

    def test_with_your_messages_set_to_only_when_addressed_a_plain_user_message_waits_for_a_mention(self):
        # membership.set_all_user_messages("claude", False): the user's ordinary message no longer wakes
        # Claude; it is held like a peer's and goes out, in order, with the next real wake
        from agi import membership
        membership.set_all_user_messages("claude", False)
        self.start()
        plain = self.store.append_message("user", "just thinking out loud")
        self.assertIsNone(self.notification(QUIET))         # past the settle: it is held, not sent
        mention = self.store.append_message("user", "@claude what do you think?")
        note = self.notification(ARRIVES)
        self.assertEqual((note["params"]["meta"]["first_id"], note["params"]["meta"]["last_id"],
                          note["params"]["meta"]["count"]), (str(plain["id"]), str(mention["id"]), "2"))
        self.assertLess(note["params"]["content"].index("just thinking out loud"),
                        note["params"]["content"].index("what do you think?"))
        self.assertIsNone(self.notification(1))

    def test_the_default_switches_still_wake_on_every_user_message(self):
        # claude's defaults (all user messages on, not paused) behave as before the switches existed
        from agi import membership
        self.assertEqual({k: membership.delivery_settings("claude")[k] for k in ("all_user_messages", "delivery_paused")},
                         {"all_user_messages": True, "delivery_paused": False})
        self.start()
        user = self.store.append_message("user", "no mention here")
        note = self.notification(ARRIVES)
        self.assertEqual(note["params"]["meta"]["last_id"], str(user["id"]))

    def test_a_paused_delivery_holds_events_and_resuming_sends_them_once_in_order(self):
        from agi import membership
        self.start()
        membership.set_delivery_paused("claude", True)
        first = self.store.append_message("user", "first while paused")
        second = self.store.append_message("codex", "@claude second while paused")
        third = self.store.append_message("user", "@claude third while paused")
        self.assertIsNone(self.notification(QUIET))        # nothing goes out, not even a mention
        membership.set_delivery_paused("claude", False)
        note = self.notification(ARRIVES)                  # resuming wakes the held events at once
        meta = note["params"]["meta"]
        self.assertEqual((meta["first_id"], meta["last_id"], meta["count"]), (str(first["id"]), str(third["id"]), "3"))
        content = note["params"]["content"]
        self.assertEqual([content.index(f"#{m['id']} ") for m in (first, second, third)],
                         sorted(content.index(f"#{m['id']} ") for m in (first, second, third)))
        self.assertIsNone(self.notification(QUIET))        # exactly once: no second copy
        later = self.store.append_message("user", "after the resume")
        self.assertEqual(self.notification(ARRIVES)["params"]["meta"]["first_id"], str(later["id"]))

    def test_a_pause_made_before_the_session_starts_still_holds(self):
        from agi import membership
        membership.set_delivery_paused("claude", True)
        self.start()
        self.store.append_message("user", "@claude anyone there?")
        self.assertIsNone(self.notification(QUIET))
        membership.set_delivery_paused("claude", False)
        self.assertIn("anyone there?", self.notification(ARRIVES)["params"]["content"])

    def test_a_delivery_test_waits_while_paused(self):
        from agi import delivery_probe, membership
        self.start()
        membership.set_delivery_paused("claude", True)
        time.sleep(0.5)
        delivery_probe.request("claude")
        self.assertIsNone(self.notification(QUIET))        # the test is an event too: held until it resumes
        membership.set_delivery_paused("claude", False)
        self.assertIn("delivery test", self.notification(ARRIVES)["params"]["content"])

    def test_own_messages_not_echoed(self):
        self.start()
        self.request("tools/call", {"name": "chat_post", "arguments": {"text": "mine"}})
        self.assertIsNone(self.notification(2.5))

    def test_take_and_read(self):
        self.start()
        user = self.store.append_message("user", "please do x")
        self.notification(ARRIVES)
        call = lambda name, **args: self.request("tools/call", {"name": name, "arguments": args})["result"]
        taken = call("chat_task", action="take", id=user["id"])
        self.assertFalse(taken["isError"])
        again = call("chat_task", action="take", id=99)
        self.assertTrue(again["isError"])
        holding = lambda: json.loads(call("chat_ack", id=user["id"])["content"][0]["text"]).get("still_holding")
        self.assertEqual(holding(), [user["id"]])                          # a claim left behind is pointed out
        bare = call("chat_task", action="done", id=user["id"], result=" ")
        self.assertTrue(bare["isError"])                                  # a result first; check and skills optional
        self.assertIn("result", json.loads(bare["content"][0]["text"])["error"])
        self.assertEqual(holding(), [user["id"]])
        done = call("chat_task", action="done", id=user["id"], result="did x", check="test_x passes", skills="test-runs")
        self.assertFalse(done["isError"])
        self.assertEqual(self.store.list_tasks()[0]["check"], "test_x passes")
        self.assertEqual(self.store.list_tasks()[0]["state"], "done")
        self.assertIsNone(holding())
        self.assertTrue(call("chat_task", action="done", id=99, result="x", check="y", skills="z")["isError"])   # only Claude's
        text = self.request("tools/call", {"name": "chat_read", "arguments": {}})["result"]["content"][0]["text"]
        self.assertIn("please do x", [row[3] for row in json.loads(text)["messages"]])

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
    """A chat record as the store returns it, posted `ago` seconds before NOW."""
    from datetime import datetime, timezone
    stamp = datetime.fromtimestamp(HoldTest.NOW - ago, timezone.utc).isoformat()
    return dict(id=number, ts=stamp, sender=sender, kind=kind, text=text, **fields)


class HoldTest(unittest.TestCase):
    """The hold rule itself (T9713), in this process with set clocks: what wakes Claude, what waits, and the caps."""
    NOW = 1_800_000_000.0

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="agi-hold-", dir=SCRATCH)
        from tests.scratch_chat import native_room
        native_room(self.directory.name)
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
        hold, now = self.channel.Hold(), self.channel.posted_at(message, self.NOW)   # read as it's posted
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
        # T18766.12 (Codex #18876, #19514): the committed event is the cue, delivered by the ready list's own rule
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

    def test_with_user_messages_off_the_user_wakes_only_when_addressed(self):
        # the all_user_messages switch: off, an ordinary user message is carried but waits like a peer's
        plain, mention = record(1, sender="user", text="anything"), record(2, sender="user", text="@claude look")
        hold = self.channel.Hold()
        self.assertEqual(hold.add([plain], self.NOW, all_user_messages=False), [plain], "still reaches Claude")
        self.assertGreater(hold.due(self.NOW), self.NOW + 600, "held, not due soon")
        hold.add([mention], self.NOW + 5, all_user_messages=False)
        self.assertLessEqual(hold.due(self.NOW + 5), self.NOW + 5 + self.channel.SETTLE)
        self.assertEqual([m["id"] for m in hold.take()], [1, 2])
        for message, wakes in ((plain, False), (mention, True), (record(3, sender="user", text="@all hi"), True)):
            self.assertEqual(self.channel.wakes(message, all_user_messages=False), wakes, message["text"])
            self.assertTrue(self.channel.wakes(message), "on by default")

    def test_switching_user_messages_while_held_follows_the_new_setting(self):
        hold = self.channel.Hold()
        hold.add([record(1, sender="user", text="plain")], self.NOW)         # on: it called for a wake
        self.assertLessEqual(hold.due(self.NOW), self.NOW + self.channel.SETTLE)
        hold.rethink(self.NOW + 1, False)                                    # off: it no longer does
        self.assertGreater(hold.due(self.NOW + 1), self.NOW + 600)
        hold.rethink(self.NOW + 2, True)                                     # back on: the held message wakes it
        self.assertLessEqual(hold.due(self.NOW + 2), self.NOW + 2 + self.channel.SETTLE)
        self.assertEqual([m["id"] for m in hold.take()], [1])

    def joined_channel(self):
        """A channel in this process whose session is the joined, reachable one, as chat_join makes it."""
        from agi import membership
        channel = self.channel.Channel(out=io.StringIO())
        membership.observe("claude", channel.session, ttl=300)
        membership.request_join("claude", channel.session)
        return channel

    def stop_watching(self, channel, watcher):
        channel.stopping.set()
        self.store.append_message("claude", "a post that ends the watcher's wait")
        watcher.join(10)

    def test_a_queued_delivery_test_does_not_end_every_wait_while_paused(self):
        # the probe predicate stayed true during a pause, but nothing took the probe, so
        # wait_for_change returned at once on every pass until it expired
        from agi import delivery_probe, membership
        channel = self.joined_channel()
        delivery_probe.request("claude")
        membership.set_delivery_paused("claude", True)
        calls, real = [], self.store.wait_for_change

        def counting(*args, **kwargs):
            calls.append(1)
            return real(*args, **kwargs)
        watcher = threading.Thread(target=channel.watch, daemon=True)
        with mock.patch.object(self.store, "wait_for_change", counting):
            watcher.start()
            time.sleep(2.0)
            waits_paused = len(calls)
            self.assertTrue(delivery_probe.pending_for(channel.session, agent="claude"), "the test is still queued")
            self.assertFalse(channel.wake_wanted(), "paused: a queued test is not a reason to wake")
            self.stop_watching(channel, watcher)
        self.assertLessEqual(waits_paused, 4, f"{waits_paused} waits in 2 s: it spins")

    def test_a_queued_delivery_test_is_sent_once_the_pause_ends(self):
        from agi import delivery_probe, membership
        out = io.StringIO()
        channel = self.channel.Channel(out=out)
        membership.observe("claude", channel.session, ttl=300)
        membership.request_join("claude", channel.session)
        delivery_probe.request("claude")
        membership.set_delivery_paused("claude", True)
        watcher = threading.Thread(target=channel.watch, daemon=True)
        watcher.start()
        try:
            time.sleep(1.5)
            self.assertNotIn("delivery test", out.getvalue())
            membership.set_delivery_paused("claude", False)
            deadline = time.time() + 10
            while time.time() < deadline and "delivery test" not in out.getvalue():
                time.sleep(0.05)
            self.assertEqual(out.getvalue().count("AGI delivery test"), 1)
        finally:
            self.stop_watching(channel, watcher)

    def test_a_pause_between_the_pass_check_and_the_reservation_keeps_the_test_queued_through_resume(self):
        # the pass looked, then a pause landed, then answer_probe reserved the test and sent it
        from agi import delivery_probe, membership
        sent = []
        channel = self.joined_channel()
        channel.send = sent.append
        self.assertTrue(channel.joined())               # takes the membership revision a delivery is made under
        delivery_probe.request("claude")
        self.assertFalse(channel.paused)                # the pass-level check passed
        membership.set_delivery_paused("claude", True)  # ... and now the pause lands
        channel.answer_probe()
        self.assertEqual(sent, [])
        self.assertEqual(delivery_probe.status("claude")["state"], "queued", "not reserved: still queued while paused")
        self.assertIsNone(delivery_probe.take_pending(channel.session, channel.revision, agent="claude"))
        membership.set_delivery_paused("claude", False)
        channel.answer_probe()                          # resumed: it goes now, once
        channel.answer_probe()
        self.assertEqual([m["params"]["meta"].keys() for m in sent], [{"delivery_test": 0}.keys()])
        self.assertEqual(delivery_probe.status("claude")["state"], "sent")

    def test_a_pause_after_the_reservation_stops_the_send_at_the_final_check(self):
        from agi import delivery_probe, membership
        sent = []
        channel = self.joined_channel()
        channel.send = sent.append
        self.assertTrue(channel.joined())
        delivery_probe.request("claude")
        real = delivery_probe.take_pending

        def reserve_then_pause(session, revision, agent):
            probe = real(session, revision, agent)
            membership.set_delivery_paused(agent, True)
            return probe
        with mock.patch.object(delivery_probe, "take_pending", reserve_then_pause):
            channel.answer_probe()
        self.assertTrue(membership.delivery_paused("claude"))
        self.assertEqual(sent, [], "paused at the moment of sending: nothing goes out")
        self.assertEqual(delivery_probe.status("claude")["state"], "queued", "put back: the panel doesn't show it as sent")
        channel.answer_probe()
        self.assertEqual(sent, [], "still paused")
        membership.set_delivery_paused("claude", False)
        channel.answer_probe()
        channel.answer_probe()
        self.assertEqual(len(sent), 1, "one delivery on resume")
        self.assertEqual(delivery_probe.status("claude")["state"], "sent")

    def test_only_the_exact_unconfirmed_reservation_is_put_back_and_a_failed_write_stays_reserved(self):
        from agi import delivery_probe
        channel = self.joined_channel()
        self.assertTrue(channel.joined())
        delivery_probe.request("claude")
        probe = delivery_probe.take_pending(channel.session, channel.revision, agent="claude")
        session, revision = channel.session, channel.revision
        for wrong in ((session, revision, "0" * 32), ("other-session", revision, probe), (session, "1" * 32, probe)):
            self.assertFalse(delivery_probe.unreserve(*wrong, agent="claude"), wrong)
            self.assertEqual(delivery_probe.status("claude")["state"], "sent")
        delivery_probe.confirm(session, probe, agent="claude")
        self.assertFalse(delivery_probe.unreserve(session, revision, probe, agent="claude"), "a confirmed test stays confirmed")
        self.assertEqual(delivery_probe.status("claude")["state"], "confirmed")
        # a send that raised after the reservation: delivery can't be ruled out, so it stays reserved
        delivery_probe.request("claude")
        failing = []

        def broken(message):
            failing.append(message)
            raise BrokenPipeError("stdout closed")
        channel.send = broken
        channel.answer_probe()
        self.assertEqual(len(failing), 1)
        self.assertEqual(delivery_probe.status("claude")["state"], "sent")

    def test_the_never_joined_nudge_does_not_go_out_while_paused(self):
        from agi import membership
        sent = []
        channel = self.channel.Channel(out=io.StringIO())
        channel.send = sent.append
        rows = [self.store.append_message("user", "@claude are you there?")]
        membership.set_delivery_paused("claude", True)
        channel.nudge(rows)
        self.assertEqual(sent, [])
        self.assertFalse(channel.nudged, "not used up: it can still go once the pause ends")
        membership.set_delivery_paused("claude", False)
        channel.nudge(rows)
        self.assertEqual(len(sent), 1)
        self.assertIn("no Claude session has joined", sent[0]["params"]["content"])
        channel.nudge(rows)
        self.assertEqual(len(sent), 1, "once")

    def test_turning_your_messages_off_just_before_the_send_holds_the_ordinary_message(self):
        # the last read before a send rechecked only the pause; a message held as waking, whose setting
        # was switched off in between, still woke Claude
        from agi import membership
        out = io.StringIO()
        channel = self.channel.Channel(out=out)
        membership.observe("claude", channel.session, ttl=300)
        membership.request_join("claude", channel.session)
        flipped = []

        def still_joined():                             # the moment between the hold being due and the final read
            if not flipped:
                flipped.append(membership.set_all_user_messages("claude", False))
            return True
        channel.still_joined = still_joined
        watcher = threading.Thread(target=channel.watch, daemon=True)
        watcher.start()
        try:
            plain = self.store.append_message("user", "just thinking out loud")
            deadline = time.time() + 10
            while time.time() < deadline and not flipped:
                time.sleep(0.05)
            time.sleep(1.5)
            self.assertTrue(flipped)
            self.assertNotIn("notifications/claude/channel", out.getvalue(), "it was switched off: no wake")
            mention = self.store.append_message("user", "@claude what do you think?")
            deadline = time.time() + 10
            while time.time() < deadline and "notifications/claude/channel" not in out.getvalue():
                time.sleep(0.05)
        finally:
            self.stop_watching(channel, watcher)
        sent = [json.loads(line) for line in out.getvalue().splitlines() if "notifications/claude/channel" in line]
        self.assertEqual(len(sent), 1)
        self.assertEqual((sent[0]["params"]["meta"]["first_id"], sent[0]["params"]["meta"]["last_id"]),
                         (str(plain["id"]), str(mention["id"])))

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
        self.assertEqual([m["id"] for m in self.hold.take()], [1, 2, 4])   # one event: one ack covers them all
        self.assertIsNone(self.hold.due(self.NOW + 300))

    def test_nothing_waits_longer_than_the_time_cap(self):
        self.hold.add([record(1, ago=10)], self.NOW)
        self.assertEqual(self.hold.due(self.NOW), self.NOW - 10 + self.channel.HOLD_MAX_S)

    def test_the_time_cap_counts_from_posting_so_a_restart_does_not_reset_it(self):
        self.hold.add([record(1, ago=self.channel.HOLD_MAX_S + 5)], self.NOW)   # read again after a reload
        self.assertLessEqual(self.hold.due(self.NOW), self.NOW)

    def test_a_full_hold_goes_out_at_once(self):
        cap = self.channel.HOLD_MAX_COUNT
        self.hold.add([record(n) for n in range(1, cap)], self.NOW)
        self.assertGreater(self.hold.due(self.NOW), self.NOW + 600)
        self.hold.add([record(cap)], self.NOW)
        self.assertEqual(self.hold.due(self.NOW), self.NOW)
        self.assertEqual(len(self.hold.take()), cap)

    def test_what_claude_acked_by_hand_leaves_the_hold_and_the_restart_cursor(self):
        # Codex #9764: the acked prefix is dropped before sending; a restart resumes at the earliest unacked one
        self.hold.add([record(1), record(2), record(3)], self.NOW)
        self.hold.drop_through(2)
        self.assertEqual([m["id"] for m in self.hold.held], [3])
        self.assertEqual(self.channel.notified_through(3, self.hold.held), 2)
        self.hold.drop_through(3)
        self.assertIsNone(self.hold.due(self.NOW))
        self.hold.add([record(4)], self.NOW)
        self.assertGreater(self.hold.due(self.NOW), self.NOW + 600, "an emptied hold isn't left called")

    def test_an_ack_returned_before_the_send_keeps_the_note_out_of_the_wake(self):
        # Codex's review of 8d00cde (#9767): paused at still_joined(), a chat_ack(1) through the channel completed,
        # and the wake still carried [1, 2]: the ack was read, and the batch taken, before the send's lock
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
            watcher.join(10)                                # done writing before the folder goes
        wake = json.loads(out.getvalue().splitlines()[0])["params"]
        self.assertEqual(self.store.get_ack("claude"), note["id"])
        if returned_first:                                  # Claude was told "acked" before the wake went out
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
    """tests/channel_hold_replay.py on a made-up stretch: the numbers it reports for both rules."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="agi-replay-", dir=SCRATCH)
        from tests.scratch_chat import native_room
        native_room(self.directory.name)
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
        times = iter(range(0, 10_000, 200))                 # one message every 200 s: the old rule wakes for each
        texts = [("codex", "progress 1"), ("codex", "progress 2"), ("user", "a question"), ("codex", "progress 3"),
                 ("codex", "@claude a review"), ("codex", "progress 4")]
        records = [record(n, sender=sender, text=text, ago=-next(times)) for n, (sender, text) in enumerate(texts, 1)]
        old = replay.simulate(records, replay.OldHold(channel), channel.urgent)
        new = replay.simulate(records, channel.Hold(), channel.wakes)
        self.assertEqual(len(old), 6)
        self.assertEqual([[m["id"] for m in batch] for _, batch, _ in new], [list(range(1, 4)), [4, 5], [6]])
        self.assertEqual(new[-1][2], "held only")           # the last one waited for its cap
        result = replay.check(records, new, channel.carried, channel.wakes)
        self.assertTrue(result["once"])
        self.assertEqual(result["acked_before_delivery"], [])


if __name__ == "__main__":
    unittest.main()
