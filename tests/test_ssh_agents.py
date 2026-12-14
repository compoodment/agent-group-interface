"""Agents on other machines through SSH (T23531; design settled in #23970-#23974): the key line pins who it
is, a registration ID and the newest connection are checked on every call, scopes intersect, and chat_wait wakes a
remote client over its own connection without acking anything."""

import io
import importlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agi import ssh_mcp, ssh_agents, store  # noqa: E402

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBi9u7FY+zGn5mVFsgifmTOTGZRvL/sD2CJdsajVp5U4 remote"
OTHER_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAbYuueE0ZKtsgmIYx5QzIy773s2v5KNJtjC8RMxEqkg other"


class SshAgentTests(unittest.TestCase):
    def setUp(self):
        self.data = self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH")))
        self.addCleanup(importlib.reload, store)
        self.enterContext(mock.patch.dict(os.environ, AGI_DATA=self.data))
        importlib.reload(store)
        store.configure_agent("codex", "Codex", "blue", provider="codex")      # rooms name every agent
        store.append_message(store.USER, "hello room")

    def register(self, name="remote", scope="relay", key=KEY):
        return ssh_agents.register(name, key, scope=scope)

    def server(self, name, registration, scope):
        return ssh_mcp.Server(name, registration, scope, output=io.StringIO())

    def stdio(self, registration, name="remote", scope="relay", original=None, calls=()):
        """Run the real entry point over stdio with sshd's empty environment, and return its replies by id. `calls`
        are further (tool, arguments) pairs, answered as ids 4, 5, …"""
        requests = [dict(jsonrpc="2.0", id=1, method="initialize", params=dict(protocolVersion="2025-06-18")),
                    dict(jsonrpc="2.0", method="notifications/initialized"),
                    dict(jsonrpc="2.0", id=2, method="tools/list"),
                    dict(jsonrpc="2.0", id=3, method="tools/call", params=dict(name="chat_read", arguments={})),
                    *(dict(jsonrpc="2.0", id=4 + n, method="tools/call", params=dict(name=tool, arguments=args))
                      for n, (tool, args) in enumerate(calls))]
        env = {key: value for key, value in os.environ.items() if key != "AGI_DATA"}   # sshd passes none (#24007)
        env["SSH_ORIGINAL_COMMAND"] = original or "agi-mcp-ssh --as claude --scope all"           # what the remote asked: ignored
        command = [str(ROOT / "bin" / "agi-mcp-ssh"), "--data", self.data, "--as", name,
                   "--registration", registration, "--scope", scope]
        done = subprocess.run(command, env=env, capture_output=True, text=True,
                              input="".join(json.dumps(r) + "\n" for r in requests), timeout=30)
        return done, {reply["id"]: reply for reply in map(json.loads, done.stdout.splitlines())}

    def test_key_restricts_forwarding_and_requested_shell_is_ignored(self):
        shown = self.register()
        self.assertTrue(shown["line"].startswith('restrict,command="'))
        self.assertEqual(shown["line"].split('"')[2].strip().split()[0], "ssh-ed25519")
        ssh_agents.activate("remote", shown["registration"])
        marker = Path(self.data) / "unexpected"
        result, replies = self.stdio(shown["registration"], original=f"touch {marker}")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("result", replies[1])
        self.assertFalse(marker.exists())

    def raw_stdio(self, registration, name="remote", scope="relay"):
        """The same run with stderr kept: a dead line refuses at startup, before any reply."""
        requests = [dict(jsonrpc="2.0", id=1, method="initialize", params=dict(protocolVersion="2025-06-18")),
                    dict(jsonrpc="2.0", method="notifications/initialized"),
                    dict(jsonrpc="2.0", id=3, method="tools/call", params=dict(name="chat_read", arguments={}))]
        env = {key: value for key, value in os.environ.items() if key != "AGI_DATA"}   # sshd passes none (#24007)
        env["SSH_ORIGINAL_COMMAND"] = "agi-mcp-ssh --as claude --scope all"           # what the remote asked: ignored
        command = [str(ROOT / "bin" / "agi-mcp-ssh"), "--data", self.data, "--as", name,
                   "--registration", registration, "--scope", scope]
        return subprocess.run(command, env=env, capture_output=True, text=True,
                              input="".join(json.dumps(r) + "\n" for r in requests), timeout=30)

    def test_the_key_line_pins_the_launcher_name_registration_and_scope(self):
        shown = self.register()
        line = shown["line"]
        self.assertTrue(line.startswith('restrict,command="/'))
        self.assertIn(f'--data {Path(self.data).resolve()} --as remote --registration {shown["registration"]} --scope relay" ssh-ed25519 ', line)
        self.assertTrue(line.endswith(" agi-remote"))
        self.assertEqual(store.agent_profiles()["remote"]["provider"], "ssh")
        if shutil.which("ssh-keygen"):
            folder = Path(self.data) / "key.pub"
            folder.write_text(KEY + "\n")
            printed = subprocess.run(["ssh-keygen", "-lf", str(folder)], capture_output=True, text=True).stdout
            self.assertEqual(printed.split()[1], shown["fingerprint"])
        with self.assertRaisesRegex(ValueError, "already remote's"):
            self.register("second")                                 # one key, one agent
        store.configure_agent("claude", "Claude", "yellow", provider="claude")     # rooms name natives explicitly
        with self.assertRaisesRegex(ValueError, "already a claude agent"):
            ssh_agents.register("claude", OTHER_KEY)
        for bad in ("", "not a key", "ssh-ed25519 !!!", "ssh-rsa " + KEY.split()[1]):
            with self.subTest(bad), self.assertRaises(ValueError):
                ssh_agents.parse_key(bad)

    def test_new_only_refuses_an_existing_registration(self):
        self.register()
        with self.assertRaisesRegex(ValueError, "already an agent on another computer"):
            ssh_agents.register("remote", KEY, new_only=True)

    def test_an_unsafe_install_path_prints_no_line(self):
        with mock.patch.dict(os.environ, AGI_SSH_LAUNCHER='/opt/agi" evil/bin/agi-mcp-ssh'), \
                self.assertRaisesRegex(ValueError, "can't carry safely"):
            self.register()
        self.assertNotIn("remote", ssh_agents._read())

    def test_over_stdio_it_initialises_lists_its_scope_and_reads_back_its_identity(self):
        shown = self.register()
        requests = [dict(jsonrpc="2.0", id=1, method="initialize", params=dict(protocolVersion="2025-06-18")),
                    dict(jsonrpc="2.0", method="notifications/initialized"),
                    dict(jsonrpc="2.0", id=2, method="tools/list"),
                    dict(jsonrpc="2.0", id=3, method="tools/call", params=dict(name="chat_read", arguments={}))]
        env = {key: value for key, value in os.environ.items() if key != "AGI_DATA"}   # sshd passes none (#24007)
        env["SSH_ORIGINAL_COMMAND"] = "agi-mcp-ssh --as claude --scope all"           # what the remote asked: ignored
        command = [str(ROOT / "bin" / "agi-mcp-ssh"), "--data", self.data, "--as", "remote", "--registration",
                   shown["registration"], "--scope", "relay"]
        gone = subprocess.run(command, env=env, capture_output=True, text=True, input="", timeout=30)
        self.assertEqual(gone.returncode, 0)
        self.assertEqual(ssh_agents._read()["remote"]["state"], "pending")   # a client that left at once
        done = subprocess.run(command, env=env, capture_output=True, text=True,
                              input="".join(json.dumps(r) + "\n" for r in requests), timeout=30)
        replies = {reply["id"]: reply for reply in map(json.loads, done.stdout.splitlines())}
        self.assertIn("act as remote", replies[1]["result"]["instructions"])
        self.assertEqual(sorted(tool["name"] for tool in replies[2]["result"]["tools"]),
                         sorted(ssh_agents.SCOPES["relay"]))
        self.assertEqual(json.loads(replies[3]["result"]["content"][0]["text"])["agent"], "remote")
        self.assertEqual(ssh_agents._read()["remote"]["state"], "active")    # its first readback

    def test_a_wrong_or_removed_registration_acts_on_nothing(self):
        shown = self.register()
        with self.assertRaisesRegex(ValueError, "registration was removed or replaced"):
            self.server("remote", "0" * 32, "relay")
        with self.assertRaisesRegex(ValueError, "removed or replaced"):
            self.server("claude", shown["registration"], "relay")
        server = self.server("remote", shown["registration"], "relay")
        ssh_agents.remove("remote")
        again = self.register()                                     # same name, new registration
        text, failed = server.call_tool("chat_read", {})
        self.assertTrue(failed)
        self.assertIn("removed or replaced", text)
        self.assertNotEqual(again["registration"], shown["registration"])

    def test_relay_sees_only_its_own_messages_and_cannot_act_on_the_room(self):
        shown = self.register()
        store.append_message("codex", "not for you")
        mine = store.append_message("codex", "@remote one for you")
        server = self.server("remote", shown["registration"], "relay")
        read = server.call("chat_read", {})
        self.assertEqual([row[0] for row in read["messages"]], [mine["id"]])
        for name, args in (("chat_lookup", {"action": "show", "id": 1}), ("chat_lookup", {"action": "search", "query": "x"}),
                           ("chat_task", {"action": "take", "id": 1}),
                           ("chat_post", {"text": "x", "kind": "claim"})):
            with self.subTest(name):
                text, failed = server.call_tool(name, args)
                self.assertTrue(failed)
        posted = server.call("chat_post", {"text": "hi from far away"})
        self.assertEqual(posted["sender"], "remote")

    def test_the_cited_scope_shows_one_message_its_own_mail_explicitly_cites(self):
        # admin, #26628: checking the user's own words that an agent cites; Codex's limits, #26635
        store.set_policy("custom", limit=100, window_s=60, duration_s=None)    # more agent posts than a minute allows
        shown = self.register(scope="cited")
        said = store.append_message(store.USER, "yes, ship it")
        other = store.append_message(store.USER, "a private aside")
        quoted = store.append_message(store.USER, "only quoted")
        mine = store.append_message("codex", f"@remote the user approved in #{said['id']}.\n"
                                             f"> as #{quoted['id']} said\n`#{other['id']}` is an example")
        reply = store.append_message("codex", f"↪ #{said['id']} @remote see the message I reply to")
        server = self.server("remote", shown["registration"], "cited")
        lookup = lambda connection: next(t for t in connection.tools if t["name"] == "chat_lookup")
        self.assertIn("via", lookup(server)["inputSchema"]["properties"], "a cited connection is told how")
        whole = server.call("chat_lookup", {"action": "show", "id": said["id"], "via": mine["id"]})
        self.assertEqual(whole["message"]["text"], "yes, ship it")
        self.assertEqual(server.call("chat_lookup", {"action": "show", "id": said["id"], "via": reply["id"]})
                         ["message"]["id"], said["id"])                          # a typed reply counts
        after_fence = store.append_message("codex", f"@remote see below:\n```\ncode\n```\napproved in #{other['id']}")
        self.assertEqual(server.call("chat_lookup", {"action": "show", "id": other["id"], "via": after_fence["id"]})
                         ["message"]["id"], other["id"])                         # prose after a closed fence counts
        for refused in (dict(id=quoted["id"], via=mine["id"]),                   # in a quote
                        dict(id=other["id"], via=mine["id"]),                    # in code
                        dict(id=other["id"]),                                    # guessed, no via
                        dict(id=said["id"], via=said["id"]),                     # via must be its own mail
                        dict(id=mine["id"], via=mine["id"])):                    # not itself, not later
            with self.subTest(refused=refused):
                text, failed = server.call_tool("chat_lookup", dict(action="show", **refused))
                self.assertTrue(failed)
        spanning = store.append_message("codex", f"@remote see `the example\n#{other['id']} still code` here")
        fenced = store.append_message("codex", f"@remote example:\n```\n#{other['id']}\n```")
        unmatched = store.append_message("codex", f"@remote odd `tick, then #{other['id']}")
        mixed = (f"@remote a fence holding a tick:\n```\n` #{other['id']}\n```",                  # Codex, #26669
                 f"@remote x:\n```\nnever closed\n#{other['id']}",
                 f"@remote x:\n~~~\n#{other['id']}\n```\nstill in the tilde fence",
                 f"@remote `` a ` b ``\n    #{other['id']} indented",
                 f"@remote > quoted\n> #{other['id']}",
                 f"@remote ``a` b\nthen #{other['id']}",                    # unequal runs: two, not closed (#26671)
                 f"@remote `x` and #{other['id']} on one line")
        mixed = [store.append_message("codex", text) for text in mixed]
        for source in (spanning, fenced, unmatched, *mixed):                       # Codex, #26667
            with self.subTest(source=source["text"]):
                text, failed = server.call_tool("chat_lookup", {"action": "show", "id": other["id"],
                                                                "via": source["id"]})
                self.assertTrue(failed)
        own = server.call("chat_post", {"text": "a question from far away"})
        removed_reply = store.append_message("codex", f"↪ #{own['id']} an answer")   # addressed by its reply
        self.assertEqual(server.call("chat_lookup", {"action": "show", "id": own["id"], "via": removed_reply["id"]})
                         ["message"]["id"], own["id"])
        store.remove_message(removed_reply["id"])
        text, failed = server.call_tool("chat_lookup", {"action": "show", "id": own["id"], "via": removed_reply["id"]})
        self.assertTrue(failed, "a removed source opens nothing, though it keeps its reply target")
        store.remove_message(said["id"])
        text, failed = server.call_tool("chat_lookup", {"action": "show", "id": said["id"], "via": mine["id"]})
        self.assertTrue(failed, "a removed message stays removed")
        relay = self.server("remote", shown["registration"], "relay")     # a newer connection, at relay scope
        self.assertNotIn("via", lookup(relay)["inputSchema"]["properties"])

    def test_cited_reads_and_refusals_hold_through_the_real_ssh_entry_point(self):
        # Codex, #26667: the denials checked where a remote client actually calls them
        store.set_policy("custom", limit=100, window_s=60, duration_s=None)
        shown = self.register(scope="cited")
        said = store.append_message(store.USER, "yes, ship it")
        aside = store.append_message(store.USER, "a private aside")
        mine = store.append_message("codex", f"@remote approved in #{said['id']}")
        spanning = store.append_message("codex", f"@remote `start\n#{aside['id']} end`")
        fenced = store.append_message("codex", f"@remote x:\n```\n` #{aside['id']}\n```")
        after = store.append_message("codex", f"@remote x:\n```\ncode\n```\nsee #{said['id']}")
        done, replies = self.stdio(shown["registration"], scope="cited", calls=(
            ("chat_lookup", dict(action="show", id=said["id"], via=mine["id"])),
            ("chat_lookup", dict(action="show", id=aside["id"], via=spanning["id"])),
            ("chat_lookup", dict(action="show", id=aside["id"])),
            ("chat_lookup", dict(action="show", id=aside["id"], via=mine["id"])),
            ("chat_lookup", dict(action="show", id=aside["id"], via=fenced["id"])),
            ("chat_lookup", dict(action="show", id=said["id"], via=after["id"]))))
        self.assertEqual(done.returncode, 0)
        allowed = replies[4]["result"]
        self.assertFalse(allowed.get("isError"))
        self.assertEqual(json.loads(allowed["content"][0]["text"])["message"]["text"], "yes, ship it")
        self.assertFalse(replies[9]["result"].get("isError"), "prose after a closed fence still cites")
        for number in (5, 6, 7, 8):
            with self.subTest(call=number):
                self.assertTrue(replies[number]["result"]["isError"])
                self.assertNotIn("private aside", replies[number]["result"]["content"][0]["text"])

    def test_a_name_with_history_is_taken_only_when_adopted(self):
        # admin's move to an SSH agent (T26616): its old posts are its own, but a newcomer never inherits a name's past
        store.append_message(store.USER, "@admin hello")
        path = store.DATA_DIR / "chat"
        day = sorted(path.glob("*.jsonl"))[-1]
        with day.open("a") as log:                       # a post from before, under that name
            log.write(json.dumps({"id": store.last_id() + 1, "ts": "2026-12-01T09:00:00+01:00", "sender": "admin",
                                  "kind": "msg", "text": "an old post"}) + "\n")
        (store.DATA_DIR / "seq").write_text(f"{store.last_id()}\n")
        with self.assertRaisesRegex(ValueError, "adopt-history"):
            ssh_agents.register("admin", KEY, scope="cited")
        self.assertNotIn("admin", store.agent_profiles())
        ssh_agents.register("admin", KEY, scope="cited", colour="#d7af00", adopt_history=True)
        self.assertEqual(store.agent_profiles()["admin"]["provider"], "ssh")

    def test_relay_ignores_via_and_the_narrower_scope_wins(self):
        shown = self.register(scope="cited")
        said = store.append_message(store.USER, "yes")
        mine = store.append_message("codex", f"@remote approved in #{said['id']}")
        strict = self.server("remote", shown["registration"], "relay")            # the key line says relay
        text, failed = strict.call_tool("chat_lookup", {"action": "show", "id": said["id"], "via": mine["id"]})
        self.assertTrue(failed)
        relay_only = self.register(name="far", scope="relay", key=OTHER_KEY)
        wide_line = self.server("far", relay_only["registration"], "cited")       # a wider key line: still relay
        text, failed = wide_line.call_tool("chat_lookup", {"action": "show", "id": said["id"], "via": mine["id"]})
        self.assertTrue(failed)

    def test_mail_behind_many_unrelated_posts_is_read_and_wakes_the_wait(self):
        # Codex, #24007: a first page of 200 unrelated records hid the 201st, addressed one, for good
        shown = self.register()
        for number in range(600):
            store.append_message(store.USER, f"chatter {number}")      # the user: no posting limit
        mine = store.append_message("codex", "@remote the one for you")
        server = self.server("remote", shown["registration"], "relay")
        read = server.call("chat_read", {"limit": 5})
        self.assertEqual([row[0] for row in read["messages"]], [mine["id"]])
        self.assertEqual(read["through"], mine["id"])
        with mock.patch.object(ssh_mcp, "WAIT_STEP", 0.05):
            self.assertEqual(server.call("chat_wait", {"timeout": 1})["newest"], mine["id"])

    def test_relay_reads_keep_the_budget_and_an_oversized_message_can_still_be_read(self):
        # Codex, #24014: the advertised max_chars was refused, and a record over the budget had no way to be read
        shown = self.register()
        big = store.append_message("codex", "@remote " + "x" * 5000)
        server = self.server("remote", shown["registration"], "relay")
        read = server.call("chat_read", {"max_chars": 100})
        self.assertEqual((read["messages"], read["oversized"]["id"]), ([], big["id"]))
        whole = server.call("chat_lookup", {"action": "show", "id": big["id"]})
        self.assertEqual(len(whole["message"]["text"]), len(big["text"]))
        membership_paused = mock.patch("agi.membership.delivery_paused", side_effect=[False, True])
        with membership_paused, self.assertRaisesRegex(ValueError, "paused"):
            server.call("chat_read", {})                            # paused during the scan: nothing returned

    def test_a_key_taken_while_registering_leaves_no_second_agent(self):
        # Codex, #24007: uniqueness decided again under the write lock; the loser leaves no orphan profile
        self.register("first")
        with mock.patch.object(ssh_agents, "preview", lambda agent, key, scope="relay": {}), \
                self.assertRaisesRegex(ValueError, "already first's"):
            ssh_agents.register("second", KEY)
        self.assertNotIn("second", store.agent_profiles())
        self.assertNotIn("second", ssh_agents._read())

    def test_scopes_intersect_so_an_edited_key_line_cannot_widen_one(self):
        shown = self.register(scope="relay")
        server = self.server("remote", shown["registration"], "all")     # the line edited to say all
        self.assertNotIn("chat_task", {tool["name"] for tool in server.tools})
        text, failed = server.call_tool("chat_task", {"action": "take", "id": 1})
        self.assertTrue(failed)

    def test_the_newest_connection_wins(self):
        shown = self.register()
        old = self.server("remote", shown["registration"], "relay")
        new = self.server("remote", shown["registration"], "relay")
        text, failed = old.call_tool("chat_read", {})
        self.assertTrue(failed)
        self.assertIn("Replaced by a newer connection", text)
        self.assertFalse(new.call_tool("chat_read", {})[1])

    def test_chat_wait_wakes_on_a_message_for_it_and_times_out_without_acking(self):
        shown = self.register()
        server = self.server("remote", shown["registration"], "relay")
        before = store.get_ack("remote")
        with mock.patch.object(ssh_mcp, "WAIT_STEP", 0.05):
            started = time.monotonic()
            self.assertEqual(server.call("chat_wait", {"timeout": 1})["waiting"], 0)
            self.assertGreaterEqual(time.monotonic() - started, 0.9)
            threading.Timer(0.2, lambda: store.append_message("codex", "@remote wake up")).start()
            woke = server.call("chat_wait", {"timeout": 5})
        self.assertEqual(woke["waiting"], 1)
        self.assertEqual(store.get_ack("remote"), before)          # nothing acked
        with self.assertRaises(ValueError):
            server.call("chat_wait", {"timeout": 51})

    def test_its_calls_and_waits_are_its_contact(self):
        # an agent on another computer talked over its connection while the status row said "not joined"
        shown = self.register()
        self.assertFalse(store.get_presence().get("remote", {}).get("reachable"), "no contact before it calls")
        server = self.server("remote", shown["registration"], "relay")
        server.call("chat_read", {})
        self.assertTrue(store.get_presence()["remote"]["reachable"], "a call is contact")
        store.set_reachable("remote", ttl=0)                       # its lease ran out
        self.assertFalse(store.get_presence()["remote"]["reachable"])
        # a short lease: a wait that ends a second later is in contact as it returns, from its own end
        with mock.patch.object(ssh_mcp, "WAIT_STEP", 0.05), mock.patch.object(ssh_mcp, "REACH_TTL", 0.3):
            server.call("chat_wait", {"timeout": 1})
            self.assertTrue(store.get_presence()["remote"]["reachable"], "a wait's end is contact")
        # a superseded connection can't refresh it
        store.set_reachable("remote", ttl=0)
        self.server("remote", shown["registration"], "relay")          # a newer connection
        with self.assertRaises(ValueError):
            server.call("chat_read", {})
        self.assertFalse(store.get_presence()["remote"]["reachable"], "the old connection made no contact")
        # a failed contact write never fails the read it rides on
        newer = self.server("remote", shown["registration"], "relay")
        with mock.patch.object(store, "set_reachable", side_effect=OSError("disk full")):
            self.assertIn("messages", newer.call("chat_read", {}))

    def test_a_delivery_test_is_confirmed_only_by_its_own_ack(self):
        # T23531.8: a marker addressed to it; confirmed when that computer acknowledges it
        from agi import delivery_probe
        shown = self.register()
        with self.assertRaisesRegex(ValueError, "hasn't connected yet"):
            delivery_probe.request("remote")
        ssh_agents.activate("remote", shown["registration"])
        test = delivery_probe.request("remote")
        self.assertEqual(test["state"], "sent")
        marker = store.read_messages(test["through"] - 1, limit=1)[0]
        self.assertTrue(store.routing().addressed_to(marker, "remote"))
        with self.assertRaisesRegex(ValueError, "already pending"):
            delivery_probe.request("remote")
        server = self.server("remote", shown["registration"], "relay")
        self.assertEqual(server.call("chat_read", {})["messages"][-1][0], marker["id"])   # it reaches the relay
        server.call("chat_ack", {"id": marker["id"]})
        self.assertEqual(delivery_probe.status("remote")["state"], "confirmed")
        first = delivery_probe.status("remote")["confirmed_at"]
        self.assertEqual(delivery_probe.status("remote")["confirmed_at"], first)   # recorded once (Codex, #24133)
        with mock.patch.object(ssh_agents.time, "time", return_value=time.time() + 700):
            later = delivery_probe.request("remote")
            self.assertEqual(later["state"], "sent")
        with mock.patch.object(ssh_agents.time, "time", return_value=time.time() + 2000):
            self.assertEqual(delivery_probe.status("remote")["state"], "expired")
            server.call("chat_ack", {"id": later["through"]})     # a late ack can't turn it green
            self.assertEqual(delivery_probe.status("remote")["state"], "expired")
        ssh_agents.remove("remote")
        self.register()                                            # a new key: the old test doesn't count
        self.assertEqual(delivery_probe.status("remote")["state"], "cancelled")

    def test_an_ack_in_time_stays_confirmed_however_late_it_is_looked_at(self):
        # Codex, #24148: ack at once, look after ten minutes: it was expired; and a later ack moved the cursor on
        from agi import delivery_probe
        shown = self.register()
        ssh_agents.activate("remote", shown["registration"])
        test = delivery_probe.request("remote")
        server = self.server("remote", shown["registration"], "relay")
        server.call("chat_ack", {"id": test["through"]})
        store.append_message(store.USER, "@remote later")
        server.call("chat_ack", {"id": store.last_id()})
        with mock.patch.object(ssh_agents.time, "time", return_value=time.time() + 2000):
            settled = delivery_probe.status("remote")
        self.assertEqual(settled["state"], "confirmed")
        self.assertLess(settled["confirmed_at"], test["expires_at"])

    def test_a_removal_during_a_wait_ends_it(self):
        shown = self.register()
        server = self.server("remote", shown["registration"], "relay")
        threading.Timer(0.2, lambda: ssh_agents.remove("remote")).start()
        with mock.patch.object(ssh_mcp, "WAIT_STEP", 0.05):
            text, failed = server.call_tool("chat_wait", {"timeout": 5})
        self.assertTrue(failed)
        self.assertIn("removed or replaced", text)

    def test_the_same_name_reuses_over_stdio_after_a_removal(self):
        # T23531.6, the uncovered case: the name survives a key swap; the old line dies, the new one works whole
        shown = self.register()
        first, replies = self.stdio(shown["registration"])
        self.assertEqual(first.returncode, 0)
        self.assertEqual(ssh_agents._read()["remote"]["state"], "active")
        ssh_agents.remove("remote")
        again = self.register()                                     # same name, new registration and line
        stale = self.raw_stdio(shown["registration"])
        self.assertNotEqual(stale.returncode, 0)                    # the entry point refuses a dead line at startup
        self.assertIn("removed or replaced", stale.stderr)
        self.assertEqual(stale.stdout, "")
        fresh, replies = self.stdio(again["registration"])
        self.assertEqual(fresh.returncode, 0)
        self.assertEqual(sorted(tool["name"] for tool in replies[2]["result"]["tools"]),
                         sorted(ssh_agents.SCOPES["relay"]))
        self.assertEqual(json.loads(replies[3]["result"]["content"][0]["text"])["agent"], "remote")
        self.assertEqual(ssh_agents._read()["remote"]["state"], "active")

    def reply(self, process, seconds, wanted_id):
        """The next JSON-RPC reply for `wanted_id` within the whole budget, or None: the deadline bounds every
        read, not just the gap between reads, so a silent child can't hang the test."""
        import selectors
        end = time.monotonic() + seconds
        buffer = b""
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        try:
            while time.monotonic() < end:
                if not selector.select(max(0.05, end - time.monotonic())):
                    continue
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    return None                     # the child closed its stdout
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if not line.strip():
                        continue
                    reply = json.loads(line)
                    if reply.get("id") == wanted_id:
                        return reply
        finally:
            selector.close()
        return None

    def test_a_removal_during_a_real_stdio_wait_ends_it(self):
        shown = self.register()
        env = {key: value for key, value in os.environ.items() if key != "AGI_DATA"}
        env["SSH_ORIGINAL_COMMAND"] = "agi-mcp-ssh --as claude --scope all"
        command = [str(ROOT / "bin" / "agi-mcp-ssh"), "--data", self.data, "--as", "remote",
                   "--registration", shown["registration"], "--scope", "relay"]
        process = subprocess.Popen(command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE)
        timer = threading.Timer(0.5, lambda: ssh_agents.remove("remote"))
        def stop():
            if process.poll() is None:
                process.kill()
            process.wait(5)
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
        self.addCleanup(stop)
        process.stdin.write(json.dumps(dict(jsonrpc="2.0", id=1, method="initialize",
                                            params=dict(protocolVersion="2025-06-18"))).encode() + b"\n")
        process.stdin.write(json.dumps(dict(jsonrpc="2.0", method="notifications/initialized")).encode() + b"\n")
        process.stdin.flush()
        self.assertEqual(self.reply(process, 15, 1)["id"], 1)          # initialized: now the wait and the removal
        process.stdin.write(json.dumps(dict(jsonrpc="2.0", id=2, method="tools/call",
                                            params=dict(name="chat_wait", arguments={"timeout": 20}))).encode() + b"\n")
        process.stdin.flush()
        timer.start()                           # removed while it waits; after initialize, so a slow runner
        self.addCleanup(timer.join)             # can't be removed before startup (codex) — join before cancel:
        self.addCleanup(timer.cancel)           # cleanups run last-in first-out, so cancel runs, then join
        answer = self.reply(process, 30, 2)
        self.assertIsNotNone(answer, "the wait ended with an answer, not silence")
        self.assertTrue(answer["result"]["isError"], "a tool failure rides as a result with isError")
        self.assertIn("removed or replaced", answer["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
