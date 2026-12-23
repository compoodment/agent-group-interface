"""Store regression tests with disposable data."""
import concurrent.futures
from datetime import datetime
import importlib
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import zlib

from agi import membership, store

SCRATCH = os.environ.get("AGI_SCRATCH")


def setUpModule():
    # Exact-commit reminders and decisions name configured projects (agi.projects, T23801): AGI at this checkout,
    # and a stored "ArtLab" id with its label, whose repository these tests never open.
    setting = {"projects": [{"id": "AGI", "label": "AGI", "repo": str(Path(__file__).resolve().parents[1])},
                            {"id": "ArtLab", "label": "Artlab", "repo": "/nonexistent/artlab"}]}
    patcher = mock.patch.dict(os.environ, AGI_PROJECTS=json.dumps(setting))
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


TASK_RESULT = "Reviewed the fixture"
TASK_CHECK = "Replayed the fixture"
TASK_SKILLS = "none, because this is a synthetic fixture"


class PolicyClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(store.time.time(), tz)


class StoreFixture(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='agi-test-', dir=SCRATCH)
        from tests.scratch_chat import native_room
        native_room(self.directory.name)
        self.environment = mock.patch.dict(os.environ, AGI_DATA=self.directory.name)
        self.environment.start()
        importlib.reload(store)
        store._refresh_agents()

    def tearDown(self):
        self.environment.stop()
        self.directory.cleanup()

    def user(self, text='hello'):
        return store.append_message('user', text)

    def policy_clock(self):
        clock = self.enterContext(mock.patch.object(store.time, 'time', return_value=1_800_000_000))
        self.enterContext(mock.patch.object(store, 'datetime', PolicyClock))
        return clock


class BoardDataTests(StoreFixture):
    def test_retired_registry_is_refused_before_any_new_registration_or_write(self):
        for name in ("participants.json", "ssh-participants.json"):
            path = store.DATA_DIR / name
            current = store.DATA_DIR / "agents.json"
            original = current.read_bytes()
            if name == "participants.json":
                current.rename(path)
            else:
                path.write_bytes(b'{"version":1,"participants":{}}')
            try:
                contents = path.read_bytes()
                with self.assertRaisesRegex(ValueError, "earlier AGI"):
                    store.agent_profiles()
                with self.assertRaisesRegex(ValueError, "earlier AGI"):
                    self.user()
                with self.assertRaisesRegex(ValueError, "earlier AGI"):
                    store.configure_agent("sample", "Sample", "blue")
                self.assertEqual(path.read_bytes(), contents)
                if name == "participants.json":
                    self.assertFalse(current.exists())
                else:
                    self.assertEqual(current.read_bytes(), original)
            finally:
                path.unlink()
                current.write_bytes(original)

    def test_removed_registration_does_not_change_history_or_authorize_new_writes(self):
        from agi import history_view

        store.configure_agent("reviewer", "Reviewer", "violet")
        request = self.user("Please check the fixture")
        store.take_task("reviewer", request["id"], doing="Reading the fixture")
        answer = store.append_message("reviewer", "The fixture passed.", primary_answer=request["id"])
        item = store.add_todo("reviewer", request["id"], "AGI", "Review", "reviewer", "Record the results",
                              next_actor="reviewer", due_at=time.time() - 1)
        store.set_next_todo("reviewer", item["id"])
        self.assertTrue(store.dispatch_due_reminders())
        store.woke("reviewer", request["id"])
        store.set_ack("reviewer", request["id"])
        guard, claims, latest, board = store.window_status()
        history = store.read_messages(0)
        cursor = store.wake_ranges("reviewer")
        self.assertGreater(guard["used"], 0)

        # Model a detached registry, then reopen with no process-local identity or board cache.
        with store._locked(exclusive=True):
            store._atomic_json(store.DATA_DIR / "agents.json", {})
        importlib.reload(store)

        self.assertEqual(store.read_messages(0), history)
        self.assertEqual(store.wake_ranges("reviewer"), cursor)
        after_guard, after_claims, after_latest, after_board = store.window_status()
        self.assertEqual((after_guard["used"], after_claims, after_latest, after_board.todos, after_board.tasks),
                         (guard["used"], claims, latest, board.todos, board.tasks))
        self.assertEqual(history_view.find("from:reviewer")["messages"], [answer])
        with self.assertRaisesRegex(ValueError, "Unknown sender"):
            store.append_message("reviewer", "The detached agent cannot post.")
        with self.assertRaisesRegex(ValueError, "To-do actor"):
            store.update_todo("reviewer", item["id"], item["revision"], title="Detached edit")
        with self.assertRaisesRegex(ValueError, "Unknown agent"):
            store.set_ack("reviewer", answer["id"])
        with self.assertRaisesRegex(ValueError, "already has history"):
            store.configure_agent("reviewer", "A different reviewer", "violet")
        self.assertEqual(store.last_id(), latest)

    def test_removed_registration_reserves_an_id_that_only_owned_a_todo(self):
        store.configure_agent("reviewer", "Reviewer", "violet")
        request = self.user("Please check the fixture")
        item = store.add_todo("codex", request["id"], "AGI", "Review", "reviewer", "Record the results")
        store.update_todo("user", item["id"], item["revision"], owner="codex")
        with store._locked(exclusive=True):
            store._atomic_json(store.DATA_DIR / "agents.json", {})
        with self.assertRaisesRegex(ValueError, "already has history"):
            store.configure_agent("reviewer", "A different reviewer", "violet")
        self.assertEqual(store.configure_agent("new-reviewer", "New reviewer", "violet")["label"], "New reviewer")

    def test_completed_task_drops_historical_helpers(self):
        store.configure_agent("reviewer", "Reviewer", "violet")
        task = self.user("Check the fixture")["id"]
        store.take_task("codex", task)
        store.join_task("reviewer", task)
        store.release_task("codex", task, done=True, result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        with store._locked(exclusive=True):
            store._atomic_json(store.DATA_DIR / "agents.json", {})
        importlib.reload(store)
        row, = store.list_tasks()
        self.assertEqual(row["helpers"], [])

    def test_window_reuses_unchanged_board_but_rereads_policy(self):
        source = self.user("A project request")
        store.take_task("codex", source["id"])
        store.add_todo("codex", source["id"], "AGI", "Check the request", "codex", "Review the evidence")
        guard, claims, latest, board = store.window_status()
        self.assertEqual((guard, claims, latest), (store.guard_status(), store.active_claims(), store.last_id()))
        self.assertEqual((board.tasks, board.todos), (store.list_tasks(), store.list_todos(include_done=True)))

        # A policy write can succeed even when writing its chat notice fails.
        with mock.patch.object(store, "_write_record", side_effect=OSError("interrupted policy notice")):
            store.set_policy("paused")
        next_guard, next_claims, next_latest, next_board = store.window_status(board)
        self.assertTrue(next_guard["blocked"])
        self.assertEqual((next_claims, next_latest), (claims, latest))
        self.assertIs(next_board, board)

        self.user("A new record")
        _, _, added, next_board = store.window_status(board)
        self.assertGreater(added, latest)
        self.assertIsNot(next_board, board)

    def test_window_refreshes_board_after_removal_without_a_new_id(self):
        source = self.user("A request to remove")
        store.take_task("codex", source["id"])
        _, _, latest, board = store.window_status()
        self.assertEqual(board.tasks[0]["text"], source["text"])

        with mock.patch.object(store, "_cleanup_removed_images", side_effect=OSError("interrupted cleanup")):
            with self.assertRaisesRegex(OSError, "removal cleanup incomplete"):
                store.remove_message(source["id"])
        _, _, next_latest, next_board = store.window_status(board)
        self.assertEqual(next_latest, latest)
        self.assertIsNot(next_board, board)
        self.assertEqual(next_board.tasks[0]["text"], "(removed)")

    def test_names_replay_and_todo_history_pages_by_record(self):
        source = self.user("Please check the whole report")
        task = source["id"]
        claim = store.take_task("codex", task, name="Report review")
        item = store.add_todo("codex", task, "AGI", "Check the whole report",
                              "codex", "Verify each finding", name="Proof check")
        other = store.add_todo("codex", task, "AGI", "A second check", "codex", "Read the draft")
        retry_id = "d" * 32
        rename = store.update_todo("codex", item["id"], item["revision"], name="  Check  proof  ", request_id=retry_id)
        self.assertEqual(store.update_todo("codex", item["id"], item["revision"],
                                          name="Check proof", request_id=retry_id), rename)
        with self.assertRaisesRegex(ValueError, "different change"):
            store.update_todo("codex", item["id"], item["revision"], name="Other name", request_id=retry_id)
        handoff = store.release_task("codex", task, handoff_to="claude", result=TASK_RESULT,
                                     check=TASK_CHECK, skills=TASK_SKILLS)
        reclaim = store.take_task("claude", task)
        importlib.reload(store)

        self.assertEqual(store.list_tasks()[0]["name"], "Report review")
        by_id = {row["id"]: row for row in store.list_todos()}
        self.assertEqual(by_id[item["id"]]["name"], "Check proof")
        self.assertIsNone(by_id[other["id"]]["name"])
        newest, = store.item_history("todo", item["id"], limit=1)
        self.assertEqual(newest["id"], rename["revision"])
        earlier, = store.item_history("todo", item["id"], before_id=newest["id"])
        self.assertEqual(earlier["id"], item["id"])
        newest["todo_name"] = "Outside the journal"
        newest["todo_event"]["changes"]["title"] = "Outside the journal"
        stored = store.item_history("todo", item["id"])[0]
        self.assertEqual(stored["todo_name"], "Check proof")
        self.assertEqual(stored["todo_event"]["changes"], {"title": item["title"]})
        self.assertEqual([row["id"] for row in store.item_history("task", task)],
                         [reclaim["id"], handoff["id"], claim["id"]])

    def test_todo_item_history_events_only_excludes_next_and_check_noise(self):
        source = self.user("Track a busy item")
        item = store.add_todo("codex", source["id"], "AGI", "Busy item", "codex", "Step 0")
        other = store.add_todo("codex", source["id"], "AGI", "Other item", "codex", "Other step")
        rev = item["revision"]
        for step in range(1, 8):
            item = store.update_todo("codex", item["id"], rev, next_action=f"Step {step}")
            rev = item["revision"]
        # Alternate next-choice 15 times so 15 todo_next records for item follow the 8 todo_event records.
        for _ in range(15):
            store.set_next_todo("user", item["id"])
            store.set_next_todo("user", other["id"])

        default_rows = store.item_history("todo", item["id"], limit=20)
        self.assertTrue(any("todo_next" in row for row in default_rows))
        self.assertLess(sum(1 for row in default_rows if "todo_event" in row), 8)

        event_rows = store.item_history("todo", item["id"], limit=20, events_only=True)
        self.assertEqual(len(event_rows), 8)
        self.assertTrue(all("todo_event" in row for row in event_rows))
        self.assertEqual([row["id"] for row in event_rows], sorted([row["id"] for row in event_rows], reverse=True))

    def test_renaming_a_due_todo_keeps_its_delivery_and_next_action(self):
        due = time.time() + 60
        item = store.add_todo("codex", self.user()["id"], "AGI", "Detailed title",
                              "codex", "Verify each finding", due_at=due, name="Report review")
        with self.assertRaisesRegex(ValueError, "one line"):
            store.update_todo("codex", item["id"], item["revision"], name="bad\nname")
        renamed = store.update_todo("codex", item["id"], item["revision"], name="Check report")
        notice, = store.dispatch_due_reminders(due)
        self.assertEqual(notice["text"].splitlines(), [
            f"@codex T{item['id']} is due.", "> Check report", "> Verify each finding"])
        self.assertNotEqual(notice["todo_check"]["schedule_revision"], renamed["revision"])
        self.assertEqual(store.dispatch_due_reminders(due), [])


class RemovalTests(StoreFixture):
    def image(self, value):
        def chunk(kind, data):
            return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

        header = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0)
        path = store.DATA_DIR / f"fixture-{value}.png"
        path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
                         + chunk(b"IDAT", zlib.compress(bytes([0, value])))
                         + chunk(b"IEND", b""))
        return store.attach(path)

    def test_legacy_reply_keeps_neighbors_suffix_and_request(self):
        self.policy_clock()
        store._prepare()
        earlier = store.CHAT_DIR / "2001-01-01.jsonl"
        earlier.write_bytes(b'{"id":1,"sender":"codex","ts":"then","kind":"msg","text":"source"}\n')
        day = store.CHAT_DIR / (store.datetime.now().astimezone().date().isoformat() + ".jsonl")
        request = "f" * 32
        legacy = dict(id=2, sender="user", kind="msg", text="↪ #01 legacy fixture",
                      request_id=request, ts="../../not-a-day")
        neighbor = b'{ "text":"neighbor", "ts":"now","id":3,"sender":"admin","kind":"msg" }\r\n'
        suffix = b'{"incomplete":'
        day.write_bytes(json.dumps(legacy).encode() + b"\n" + neighbor + suffix)
        spec = importlib.util.find_spec("agi.store")
        reader = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(reader)
        self.assertEqual(reader.search_messages("legacy fixture"), [legacy])
        receipt = store.remove_message(2)
        tomb = store.find_request(request)
        self.assertEqual(tomb, dict(legacy, text="↪ #1 (removed)", reply_to=1, removed=True))
        removed_line, kept_line, notice_line, tail = day.read_bytes().splitlines(keepends=True)
        self.assertEqual((kept_line, tail), (neighbor, suffix))
        self.assertEqual((json.loads(removed_line), json.loads(notice_line)), (tomb, receipt))
        self.assertEqual((receipt["removal_of"], receipt["id"]), (2, 4))
        # Two atomic replacements can reuse the original inode. Force that
        # observation so this regression holds on filesystems that don't.
        stamp, *cached = reader._file_cache[str(day)]
        current = day.stat()
        reader._file_cache[str(day)] = (stamp[:1] + (current.st_dev, current.st_ino) + stamp[3:], *cached)
        self.assertEqual(reader.search_messages("legacy fixture"), [])
        self.assertEqual(store.remove_message(2), receipt)
        self.assertEqual(store.append_message("user", legacy["text"], request_id=request), tomb)
        with self.assertRaises(ValueError):
            store.append_message("codex", legacy["text"], request_id=request)

    def test_task_and_primary_answer_survive(self):
        task = self.user("fixture task")
        claim = store.take_task("codex", task["id"])
        request = "a" * 32
        answer = store.append_message("codex", "fixture result", primary_answer=task["id"], request_id=request)
        streak = store.guard_status()["agent_streak"]
        store.remove_message(answer["id"])
        self.assertEqual(store.guard_status()["agent_streak"], streak)
        self.assertEqual(store.find_request(request)["primary_answer"], task["id"])
        receipt = store.remove_message(task["id"])
        row, = store.list_tasks()
        self.assertEqual((row["text"], row["state"], row["event_id"]), ("(removed)", "claimed", claim["id"]))
        system = store.append_message("system", "fixture notice")
        for invalid in (False, 0, -1, 999, claim["id"], system["id"], receipt["id"]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                store.remove_message(invalid)

    def test_removed_choice_and_todo_trigger_do_not_fold(self):
        question = store.append_message("claude", "choose",
                                        decision_prompt={"project": "fixture", "choices": ["1a", "1b"]})
        prefix = f"↪ #{question['id']} "
        first = self.user(prefix + "1a")
        item = store.add_todo("claude", question["id"], "AGI", "fixture", "claude", "Can you check it?", next_actor="user")
        last = self.user(prefix + "1b")
        self.assertEqual(last["todo_answer_targets"][0]["id"], item["id"])
        store.remove_message(last["id"])
        decision, = store.list_decisions()
        self.assertEqual(decision["selections"]["1"]["answer_id"], first["id"])
        self.assertIsNone(decision["review_answer_id"])
        self.assertEqual(store.dispatch_todo_answers(), [])
        store.remove_message(question["id"])
        self.assertEqual(store.list_decisions(), [])

    def test_strict_record_shapes(self):
        original = self.user("(removed)")
        receipt = store.remove_message(original["id"])
        row = store.read_messages()[0]
        for bad in (dict(row, removed=1), dict(row, removed=False), dict(row, text="other"),
                    dict(row, attachments=[]), dict(row, digest="x"), dict(row, sender="system"),
                    dict(receipt, removal_of=True), dict(receipt, text="other"), dict(receipt, note="extra")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                store._parse_record(json.dumps(bad), "fixture")

    def test_before_replace_cancels_without_deleting_images(self):
        image = self.image(1)
        post = store.append_message("user", "fixture", attachments=[image])
        day, = store.CHAT_DIR.glob("*.jsonl")
        original = day.read_bytes()
        replace = os.replace

        def fail(src, dst):
            if dst == day:
                raise OSError("fixture")
            replace(src, dst)

        with mock.patch.object(store.os, "replace", side_effect=fail), self.assertRaises(OSError):
            store.remove_message(post["id"])
        intent = json.loads((store.CHAT_DIR / store._REMOVAL_INTENT).read_bytes())
        self.assertEqual(intent, dict(id=post["id"], attachments=[image]))
        temp = store.CHAT_DIR / (store._REMOVAL_TEMP + "interrupted")
        other = store.CHAT_DIR / ".agi-unrelated"
        temp.touch()
        other.touch()
        self.assertIsNone(store.recover_message_removal())
        self.assertFalse(temp.exists())
        self.assertTrue(other.exists())
        self.assertEqual(day.read_bytes(), original)
        self.assertTrue(store.attachment_path(image).exists())
        store.remove_message(post["id"])
        self.assertFalse(store.attachment_path(image).exists())

    def test_cleanup_rechecks_references_after_replace_and_unlink(self):
        shared, sole, reused = (self.image(n) for n in (1, 2, 3))
        post = store.append_message("user", "fixture", attachments=[shared, sole, sole, reused],
                                    request_id="b" * 32)
        store.append_message("user", "shared", attachments=[shared])
        image_dir = store.attachment_path(sole).parent
        sync = store._sync_directory
        day, = store.CHAT_DIR.glob("*.jsonl")

        def after_replace(path):
            if path == store.CHAT_DIR and b'"removed": true' in day.read_bytes():
                raise OSError("fixture")
            sync(path)

        with mock.patch.object(store, "_sync_directory", side_effect=after_replace), self.assertRaises(OSError):
            store.remove_message(post["id"])
        self.assertTrue(store.read_messages()[0]["removed"])
        self.assertTrue(store.attachment_path(sole).exists())
        moved = image_dir.rename(image_dir.with_name("fixture-images"))
        image_dir.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(ValueError):
            store.recover_message_removal()
        self.assertTrue(store.attachment_path(sole).exists())
        image_dir.unlink()
        moved.rename(image_dir)

        def after_unlink(path):
            if path == image_dir:
                raise OSError("fixture")
            sync(path)

        with mock.patch.object(store, "_sync_directory", side_effect=after_unlink), self.assertRaises(OSError):
            store.recover_message_removal()
        self.assertFalse(store.attachment_path(sole).exists())
        self.assertFalse(store.attachment_path(reused).exists())
        store.append_message("user", "new upload", attachments=[self.image(3)])
        with mock.patch.object(store, "_sync_directory", wraps=sync) as synced:
            receipt = store.recover_message_removal()
        synced.assert_any_call(image_dir)
        self.assertEqual(store.remove_message(post["id"]), receipt)
        self.assertTrue(store.attachment_path(reused).exists())
        self.assertTrue(store.attachment_path(shared).exists())
        replay = store.append_message("user", "fixture", attachments=post["attachments"], request_id="b" * 32)
        self.assertTrue(replay["removed"])

    def test_existing_receipt_is_reused_after_interruption(self):
        post = self.user()
        write = store._write_record

        def interrupted(*args, **kwargs):
            write(*args, **kwargs)
            raise OSError("fixture")

        with mock.patch.object(store, "_write_record", side_effect=interrupted), self.assertRaises(OSError):
            store.remove_message(post["id"])
        store.append_message(store.USER, "between attempts")
        receipt = store.remove_message(post["id"])
        self.assertEqual([m for m in store.read_messages() if "removal_of" in m], [receipt])
        self.assertIsNone(store.recover_message_removal())


class TodoTests(StoreFixture):
    def add_item(self, **options):
        source = store.append_message('claude', 'I will try the Properties test after release.')
        ask = ('Can you try the pinned UI harness after release?' if options.get('next_actor') == 'user'
               else 'Try the pinned UI harness after release.')   # a to-do for the user asks (#25707)
        return store.add_todo('claude', source['id'], 'ArtLab', 'Properties test', 'claude', ask, **options)

    def test_idle_nudge_respects_policy_and_records_one_receipt_per_selection(self):
        membership.observe('claude', 'session-a')
        revision = membership.request_join('claude', 'session-a')['revision']
        scope = ('claude', 'stop_hook', 'session-a', revision)
        item = self.add_item(next_actor='claude')
        store.set_next_todo('claude', item['id'])
        selection = store.last_id()
        token = store.observe_working_turn(*scope)['token']
        self.assertEqual(store.dispatch_idle_nudges(), [])

        store.set_policy('paused')
        store.record_turn_end(*scope, ends=token)
        self.assertEqual(store.dispatch_idle_nudges(), [])
        store.resume_policy()

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            batches = list(pool.map(lambda _: store.dispatch_idle_nudges(), range(2)))
        notice, = [notice for batch in batches for notice in batch]
        self.assertEqual(notice['idle_nudge'], dict(owner='claude', todo_id=item['id'], selection=selection))
        self.assertTrue(store.routing().addressed_to(notice, 'claude'))
        self.assertFalse(store.routing().addressed_to(notice, 'codex'))
        self.assertEqual(store.read_messages(notice['id'] - 1), [notice])
        store.update_todo('claude', item['id'], item['revision'], next_action='Use the updated fixture.')
        token = store.observe_working_turn(*scope)['token']
        store.record_turn_end(*scope, ends=token)
        self.assertEqual(store.dispatch_idle_nudges(), [])

    def test_marked_request_uses_ready_project_work_and_survives_action_updates(self):
        request = self.user("Finish the remaining work")
        second = self.user("Finish another project too")
        item = self.add_item(next_actor="claude")
        chosen = self.add_item()
        parked = self.add_item()
        self.add_item(next_actor="user")
        self.add_item(next_actor="claude", due_at=time.time() + 3600)
        store.add_todo("claude", request["id"], "AGI", "Other project", "claude",
                       "Work separately", next_actor="claude")
        store.add_todo("claude", request["id"], "Artlab", "Prerequisite", "claude",
                       "Wait first", wait_for=f"todo:{parked['id']}")
        store.set_next_todo("claude", chosen["id"])
        unmarked = store.ready_todos("claude", until_done=True)   # nothing marked: all ready work keeps it going
        self.assertIsNone(unmarked["request"])
        self.assertEqual(unmarked, store.ready_todos("claude"))
        self.assertIn(chosen["id"], [row["id"] for row in unmarked["todos"]])
        claim = store.take_task("claude", request["id"], until_done="Artlab")
        self.assertEqual(claim["until_done"], "Artlab")
        store.set_task_doing("claude", request["id"], "Working on the first item")
        store.take_task("claude", request["id"])
        self.assertEqual(store.list_tasks()[0]["until_done"], "Artlab")
        before = store.last_id()
        with self.assertRaisesRegex(store.ClaimConflict, "already marked"):
            store.take_task("claude", second["id"], until_done="AGI")
        self.assertEqual(store.last_id(), before)
        self.assertEqual(store.ready_todos("claude", until_done=True), {
            "request": request["id"],
            "todos": [{"id": chosen["id"], "revision": chosen["revision"], "why": "next"},
                      {"id": item["id"], "revision": item["revision"], "why": "actor"}],
        })
        store.release_task("claude", request["id"], result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        self.assertEqual(store.ready_todos("claude", until_done=True), store.ready_todos("claude"))
        self.assertEqual(store.take_task("claude", second["id"], until_done="AGI")["until_done"], "AGI")

    def test_switches_independently_control_stop_and_idle_reminders(self):
        from agi import ui_state

        request = self.user("Finish all Artlab to-dos")
        store.take_task("claude", request["id"], until_done="Artlab")
        item = self.add_item()
        store.set_next_todo("claude", item["id"])
        membership.observe("claude", "session-a")
        revision = membership.request_join("claude", "session-a")["revision"]
        scope = ("claude", "stop_hook", "session-a", revision)
        ui_state.set_user_setting("idle_reminder", False)
        token = store.observe_working_turn(*scope)["token"]
        store.record_turn_end(*scope, ends=token)
        self.assertEqual(store.dispatch_idle_nudges(), [])
        self.assertEqual(store.ready_todos("claude", until_done=True)["request"], request["id"])
        store.set_policy("paused")
        self.assertEqual(store.ready_todos("claude", until_done=True), {"request": None, "todos": []})
        self.assertTrue(store.ready_todos("claude")["todos"])  # ordinary inspection stays available
        store.resume_policy()
        store.set_policy("wait")
        self.assertEqual(store.ready_todos("claude", until_done=True)["request"], request["id"])
        store.set_policy("normal")
        ui_state.set_user_setting("keep_agents_working", False)
        ui_state.set_user_setting("idle_reminder", True)
        self.assertEqual(store.ready_todos("claude", until_done=True), {"request": None, "todos": []})
        self.assertEqual(len(store.dispatch_idle_nudges()), 1)

    def test_idle_nudge_uses_the_oldest_ready_assignment_without_a_runnable_next(self):
        membership.observe("claude", "session-a")
        revision = membership.request_join("claude", "session-a")["revision"]
        scope = ("claude", "stop_hook", "session-a", revision)
        waiting = self.add_item(next_actor="user")
        first = self.add_item(next_actor="claude")
        self.add_item(next_actor="claude")
        token = store.observe_working_turn(*scope)["token"]
        store.record_turn_end(*scope, ends=token)
        self.assertEqual(store.ready_todos("claude")["todos"][0]["id"], first["id"])
        notice, = store.dispatch_idle_nudges()
        self.assertEqual(notice["idle_nudge"], {
            "owner": "claude", "todo_id": first["id"], "todo_revision": first["revision"],
        })
        self.assertEqual(store.dispatch_idle_nudges(), [])
        store.set_next_todo("claude", waiting["id"])
        changed = store.update_todo("claude", first["id"], first["revision"], next_action="Try the new fixture.")
        self.assertEqual(store.dispatch_idle_nudges(), [])
        token = store.observe_working_turn(*scope)["token"]
        store.record_turn_end(*scope, ends=token)
        ready = store.ready_todos("claude")["todos"][0]
        fallback, = store.dispatch_idle_nudges()
        self.assertEqual(ready["id"], fallback["idle_nudge"]["todo_id"])
        self.assertEqual(ready["revision"], changed["revision"])
        self.assertEqual(fallback["idle_nudge"]["todo_revision"], ready["revision"])
        self.assertTrue(next(item for item in store.list_todos() if item["id"] == waiting["id"])["is_next"])
        self.assertEqual(store.dispatch_idle_nudges(), [])

    def test_empty_ready_list_prompts_for_triage_once_without_assigning_work(self):
        membership.observe("claude", "session-a")
        revision = membership.request_join("claude", "session-a")["revision"]
        scope = ("claude", "stop_hook", "session-a", revision)
        source = self.user("Check the available work")["id"]

        def add(title, **options):
            return store.add_todo("claude", source, "AGI", title, "claude", f"Review {title}.", **options)

        waiting = store.add_todo("claude", source, "AGI", "Handoff", "claude", "Can you review the handoff?",
                                 next_actor="user")
        add("Dependency", wait_for=f"todo:{waiting['id']}")
        add("Scheduled", due_at=time.time() + 3600)
        self.assertEqual(store.lint_todos(), [])
        token = store.observe_working_turn(*scope)["token"]
        store.record_turn_end(*scope, ends=token)
        self.assertEqual(store.dispatch_idle_nudges(), [])

        parked = add("First unassigned item")
        other = add("Second unassigned item")
        held = add("Held item")
        store.pause_todos("Wait for review", lane="fixture", todo_ids=[held["id"]])
        self.assertEqual([item["id"] for item in store.lint_todos("claude")], [parked["id"], other["id"]])
        self.assertEqual(store.lint_todos("codex"), [])
        store.set_next_todo("claude", other["id"])
        self.assertEqual([item["id"] for item in store.lint_todos()], [parked["id"]])
        launcher = Path(store.__file__).resolve().parents[1] / "bin/agi"
        before = store.last_id()
        result = subprocess.run([str(launcher), "todo", "lint", "--owner", "claude"],
                                check=True, capture_output=True, text=True)
        self.assertEqual([item["id"] for item in json.loads(result.stdout)], [parked["id"]])
        self.assertEqual(store.last_id(), before)
        store.set_next_todo("claude", None)
        self.assertEqual(store.dispatch_idle_nudges(), [])
        token = store.observe_working_turn(*scope)["token"]
        store.record_turn_end(*scope, ends=token)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            batches = list(pool.map(lambda _: store.dispatch_idle_nudges(), range(2)))
        notice, = [notice for batch in batches for notice in batch]
        self.assertEqual(notice["idle_triage"], {"owner": "claude", "through": other["revision"]})
        self.assertIn(f"T{parked['id']}, T{other['id']}", notice["text"])
        self.assertTrue(store.routing().addressed_to(notice, "claude"))
        self.assertFalse(store.routing().addressed_to(notice, "codex"))
        self.assertEqual(store.ready_todos("claude")["todos"], [])

        importlib.reload(store)
        token = store.observe_working_turn(*scope)["token"]
        store.record_turn_end(*scope, ends=token)
        self.assertEqual(store.dispatch_idle_nudges(), [])

        new = add("Later unassigned item")
        self.assertEqual(store.dispatch_idle_nudges(), [])
        token = store.observe_working_turn(*scope)["token"]
        store.record_turn_end(*scope, ends=token)
        later, = store.dispatch_idle_nudges()
        self.assertEqual(later["idle_triage"]["through"], new["revision"])
        self.assertIn(f"T{new['id']}.", later["text"])
        self.assertNotIn(f"T{parked['id']}", later["text"])
        store.complete_todo("claude", new["id"], new["revision"], "Reviewed")
        token = store.observe_working_turn(*scope)["token"]
        store.record_turn_end(*scope, ends=token)
        self.assertEqual(store.dispatch_idle_nudges(), [])

        assigned = store.update_todo("claude", parked["id"], parked["revision"], next_actor="claude")
        token = store.observe_working_turn(*scope)["token"]
        store.record_turn_end(*scope, ends=token)
        ready, = store.dispatch_idle_nudges()
        self.assertEqual(ready["idle_nudge"]["todo_revision"], assigned["revision"])

    def test_idle_nudge_repeats_after_a_quiet_stretch_while_the_work_stays_ready(self):
        # a to-do that stayed first and unchanged was nudged once and never again; the real thresholds: the Stop's idle
        # lease (900 s) is over by the repeat (1,800 s), so the listener's live contact stands in (Codex, #26992)
        clock = self.policy_clock()
        membership.observe('claude', 'session-a')
        revision = membership.request_join('claude', 'session-a')['revision']
        scope = ('claude', 'stop_hook', 'session-a', revision)
        item = self.add_item(next_actor='claude')
        token = store.observe_working_turn(*scope)['token']
        store.record_turn_end(*scope, ends=token)
        first, = store.dispatch_idle_nudges()
        self.assertEqual(first['idle_nudge']['todo_id'], item['id'])
        token = store.observe_working_turn(*scope)['token']
        store.record_turn_end(*scope, ends=token)          # woke, did nothing with it, stopped again
        self.assertEqual(store.dispatch_idle_nudges(), [], "not again within the quiet stretch")
        clock.return_value += store.IDLE_REPEAT_S + 1
        self.assertEqual(store.dispatch_idle_nudges(), [], "no live contact: nothing to wake")
        store.set_reachable('claude')
        again, = store.dispatch_idle_nudges()
        self.assertEqual(again['idle_nudge'], first['idle_nudge'])
        clock.return_value += store.IDLE_REPEAT_S + 1
        store.set_reachable('claude')                       # still listening at the second window
        self.assertEqual(store.dispatch_idle_nudges(), [], "a repeat needs a turn that ended with the last nudge in view")
        token = store.observe_working_turn(*scope)['token']
        store.record_turn_end(*scope, ends=token)
        clock.return_value += store.IDLE_REPEAT_S + 1
        store.set_reachable('claude')
        self.assertEqual(len(store.dispatch_idle_nudges()), 1)

    def test_idle_nudge_requires_a_fresh_end_after_selection(self):
        membership.observe('claude', 'session-a')
        revision = membership.request_join('claude', 'session-a')['revision']
        scope = ('claude', 'stop_hook', 'session-a', revision)
        item = self.add_item()
        token = store.observe_working_turn(*scope)['token']
        store.record_turn_end(*scope, ends=token)
        triage, = store.dispatch_idle_nudges()
        self.assertEqual(triage["idle_triage"]["through"], item["revision"])
        store.set_next_todo('claude', item['id'])
        self.assertEqual(store.dispatch_idle_nudges(), [])
        token = store.observe_working_turn(*scope)['token']
        store.record_turn_end(*scope, ends=token)
        self.assertEqual(len(store.dispatch_idle_nudges()), 1)
        store.set_next_todo('claude', None)
        store.set_next_todo('claude', item['id'])
        self.assertEqual(store.dispatch_idle_nudges(), [])
        token = store.observe_working_turn(*scope)['token']
        store.record_turn_end(*scope, ends=token)
        self.assertEqual(len(store.dispatch_idle_nudges()), 1)

    def test_idle_nudge_waits_for_due_time_and_the_owner(self):
        now = time.time()
        membership.observe('claude', 'session-a')
        revision = membership.request_join('claude', 'session-a')['revision']
        scope = ('claude', 'stop_hook', 'session-a', revision)
        item = self.add_item(next_actor='user', due_at=now + 30)
        store.set_next_todo('claude', item['id'])
        token = store.observe_working_turn(*scope)['token']
        end = store.record_turn_end(*scope, ends=token)
        self.assertEqual(store.dispatch_idle_nudges(end['transition']['at'] + 1), [])
        self.assertEqual(store.dispatch_idle_nudges(now + 31), [])
        store.update_todo('claude', item['id'], item['revision'], next_actor='claude')
        self.assertEqual(store.dispatch_idle_nudges(now + 15), [])
        self.assertEqual(len(store.dispatch_idle_nudges(now + 31)), 1)

    def test_the_next_actor_sees_a_todo_another_agent_owns(self):
        # T17878 sat in neither ready list for about 23 hours: owned by Claude, Codex next (#18585, #18848)
        request = self.user("Finish all Artlab to-dos")
        item = self.add_item(next_actor='codex')
        self.assertEqual(store.ready_todos('codex')['todos'],
                         [{"id": item["id"], "revision": item["revision"], "why": "actor"}])
        self.assertEqual(store.ready_todos('claude')['todos'], [])
        store.take_task('codex', request['id'], until_done='Artlab')
        self.assertEqual([row['id'] for row in store.ready_todos('codex', until_done=True)['todos']], [item['id']])
        # the next actor does the step and hands the to-do back; anything else is the owner's to record (Codex, #18849)
        with self.assertRaisesRegex(ValueError, 'owned by claude. You can only hand it back: next actor claude'):
            store.update_todo('codex', item['id'], item['revision'], next_action='Codex took the step.')
        # the owner's pinned Next stays the owner's alone
        store.update_todo('claude', item['id'], item['revision'], next_actor=None)
        store.set_next_todo('claude', item['id'])
        self.assertEqual([row['id'] for row in store.ready_todos('claude')['todos']], [item['id']])
        self.assertEqual(store.ready_todos('codex')['todos'], [])

    def test_the_next_actor_can_only_hand_a_todo_back_to_its_owner(self):
        request = self.user("Finish all Artlab to-dos")
        store.take_task('codex', request['id'])
        item = store.add_todo_item('claude', self.add_item(next_actor='codex')['id'], 'Check the clip')
        pinned = store.add_todo('codex', self.add_item()['source_id'], 'Artlab', 'Own work', 'codex', 'Do it')
        store.set_next_todo('codex', pinned['id'])
        back = dict(next_actor='claude', next_action='Claude: merge it, the review passed.')

        def refused(todo_id, revision, changes, actor='codex', why='owned by'):
            with self.assertRaisesRegex(ValueError, why):
                store.update_todo(actor, todo_id, revision, **changes)

        for changes in (dict(next_actor='claude'), dict(next_action='Later.'), dict(back, next_actor='codex'),
                        dict(back, next_actor=None), dict(back, next_actor='user', next_action='Merge it?'),
                        dict(back, wait_for=None), dict(back, name='clip'), dict(back, title='Other'),
                        dict(back, owner='codex'), dict(back, due_at=None), dict(back, remind_next_actor=False)):
            with self.subTest(changes):
                refused(item['id'], item['revision'], changes)
        refused(item['id'], item['revision'] - 1, back, why='changed')

        claims = store.active_claims()
        returned = store.update_todo('codex', item['id'], item['revision'], **back)
        self.assertEqual((returned['owner'], returned['next_actor'], returned['next_action'], returned['title']),
                         ('claude', 'claude', back['next_action'], item['title']))
        self.assertEqual(returned['items'], item['items'])
        self.assertEqual([row['id'] for row in store.ready_todos('codex')['todos']], [pinned['id']])
        self.assertIn(item['id'], [row['id'] for row in store.ready_todos('claude')['todos']])
        self.assertTrue(store.get_todo(pinned['id'])['is_next'])
        self.assertEqual(store.active_claims(), claims)
        refused(item['id'], returned['revision'], back)             # no longer theirs to hand back

        moved = store.update_todo('claude', item['id'], returned['revision'], next_actor='codex')
        store.update_todo('claude', item['id'], moved['revision'], next_actor='claude')
        refused(item['id'], moved['revision'], back)                # reassigned while they worked
        done = self.add_item(next_actor='codex')
        store.complete_todo('claude', done['id'], done['revision'], 'Done')
        refused(done['id'], done['revision'], back)
        mine = store.add_todo('claude', item['source_id'], 'Artlab', 'For the user', 'user', 'Look', next_actor='codex')
        refused(mine['id'], mine['revision'], dict(next_actor='user', next_action='Does it look right?'))

    def test_the_idle_nudge_brings_a_handed_step_at_the_next_actors_next_end(self):
        membership.observe('codex', 'session-b')
        revision = membership.request_join('codex', 'session-b')['revision']
        scope = ('codex', 'native', 'session-b', revision)
        item = self.add_item()
        handed = store.update_todo('claude', item['id'], item['revision'], next_actor='codex')
        store.record_turn_end(*scope, ends=store.observe_working_turn(*scope)['token'])
        nudge, = store.dispatch_idle_nudges()
        self.assertEqual(nudge['idle_nudge'], dict(owner='codex', todo_id=item['id'], todo_revision=handed['revision']))
        self.assertTrue(store.routing().addressed_to(nudge, 'codex'))
        self.assertFalse(store.routing().addressed_to(nudge, 'claude'))
        store.record_turn_end(*scope, ends=store.observe_working_turn(*scope)['token'])
        self.assertEqual(store.dispatch_idle_nudges(), [], "once per revision")

    def test_conversation_deadline_waits_for_a_speaker_and_cues_them_once(self):
        when = 1_796_000_000
        item = self.add_item(due_at=when, remind_next_actor=True)
        self.assertIsNone(store.next_reminder_deadline(when))
        self.assertEqual(store.dispatch_due_reminders(when), [])
        item = store.update_todo('claude', item['id'], item['revision'], next_actor='codex')
        self.assertEqual(store.next_reminder_deadline(when), when)
        notice, = store.dispatch_due_reminders(when)
        self.assertTrue(store.routing().addressed_to(notice, 'codex'))
        self.assertFalse(store.routing().addressed_to(notice, 'claude'))
        self.assertEqual(notice['todo_check']['recipient'], 'codex')
        self.assertEqual(notice['todo_check']['owner'], 'claude')
        self.assertIn(item['next_action'], notice['text'])
        importlib.reload(store)
        stored, = store.list_todos()
        self.assertEqual(stored, item)
        store.update_todo('claude', item['id'], item['revision'], next_actor='claude')
        self.assertEqual(store.dispatch_due_reminders(when), [])

    def test_answer_to_a_waiting_todo_cues_only_its_current_owner_once(self):
        item = self.add_item(next_actor='user')
        store.set_policy('paused')
        self.user(f"↪ #{item['source_id']} Start with Linux.")
        answer = self.user(f"↪ #{item['source_id']} Use the larger Linux fixture.")
        self.assertEqual(store.dispatch_todo_answers(), [])

        importlib.reload(store)
        store.resume_policy()
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: store.dispatch_todo_answers(), range(2)))
        cue, = [row for notices in results for row in notices]
        self.assertEqual(cue['todo_answer']['answer'], answer['id'])
        self.assertIn(f"Is T{item['id']} still waiting on them?", cue['text'])
        self.assertTrue(store.routing().addressed_to(cue, 'claude'))
        self.assertFalse(store.routing().addressed_to(cue, 'codex'))
        self.assertFalse(store.routing().addressed_to(cue, 'user'))
        self.assertEqual(store.list_todos(), [item])

        self.user(f"↪ #{item['source_id']} One more detail.")
        updated = store.update_todo('claude', item['id'], item['revision'], next_actor='claude')
        self.assertEqual(store.dispatch_todo_answers(), [])
        self.user(f"↪ #{item['source_id']} This item now waits on Claude.")
        self.assertEqual(store.dispatch_todo_answers(), [])
        self.assertEqual(store.list_todos(), [updated])

    def test_waiting_todo_links_to_the_latest_question_and_keeps_its_source(self):
        item = self.add_item(next_actor='user')
        first = store.append_message('claude', '@user Try the Linux fixture?')
        item = store.update_todo('claude', item['id'], item['revision'], asked_id=first['id'])
        latest = store.append_message('codex', '@user Try the larger Linux fixture?')
        item = store.update_todo('claude', item['id'], item['revision'], asked_id=latest['id'])

        old_answer = self.user(f"↪ #{first['id']} Yes, try it.")
        self.assertNotIn('todo_answer_targets', old_answer)
        answer = self.user(f"↪ #{latest['id']} Use the larger fixture.")
        importlib.reload(store)
        self.assertEqual(store.list_todos(), [item])
        self.assertEqual(item['asked_id'], latest['id'])
        cue, = store.dispatch_todo_answers()
        self.assertEqual(cue['todo_answer']['answer'], answer['id'])
        self.assertTrue(store.routing().addressed_to(cue, 'claude'))

        answer = self.user(f"↪ #{item['source_id']} And use the same window size.")
        cue, = store.dispatch_todo_answers()
        self.assertEqual(cue['todo_answer']['answer'], answer['id'])
        cleared = store.update_todo('claude', item['id'], item['revision'], asked_id=None)
        self.assertIsNone(cleared.get('asked_id'))
        self.assertEqual(cleared['source_id'], item['source_id'])
        self.user(f"↪ #{latest['id']} One more detail.")
        self.assertEqual(store.dispatch_todo_answers(), [])

    def test_todo_question_must_reference_an_agent_message_and_a_linked_todo(self):
        item = self.add_item(next_actor='user')
        valid = store.append_message('claude', '@user Which fixture?')
        for invalid in (0, True, valid['id'] + 100, item['id'], self.user()['id']):
            with self.subTest(asked_id=invalid), self.assertRaisesRegex(ValueError, 'question'):
                store.update_todo('claude', item['id'], item['revision'], asked_id=invalid)
        personal = store.add_personal_todo('Book a ticket')
        self.assertIsNone(personal.get('asked_id'))
        with self.assertRaisesRegex(ValueError, 'personal'):
            store.update_todo('user', personal['id'], personal['revision'], asked_id=valid['id'])
        self.assertEqual(store.list_todos(), [item, personal])

    def test_user_todo_reminder_links_to_the_question(self):
        due = 1_796_000_000
        question = store.append_message('codex', '@user Which fixture?')
        item = self.add_item(next_actor='user', due_at=due, remind_next_actor=True, asked_id=question['id'])
        notice, = store.dispatch_due_reminders(now=due)
        self.assertEqual(notice['todo_check']['id'], item['id'])
        self.assertEqual(notice['todo_check']['recipient'], 'user')
        self.assertIn(f"Question #{question['id']}", notice['text'])

    def test_following_checks_wait_for_a_claim_and_keep_the_exact_gate(self):
        request = self.user('Check the candidate before closing this request')['id']
        when = 1_796_000_000
        commit, head = 'a' * 40, 'b' * 40

        def following(title, **fields):
            return store.add_todo('codex', request, 'AGI', title, 'codex', 'Inspect the candidate',
                                  follow_request=True, **fields)

        with self.assertRaisesRegex(ValueError, 'claimed by its owner'):
            following('Timed replay', due_at=when)
        store.take_task('codex', request)
        timed = following('Timed replay', due_at=when)
        with mock.patch.object(store.gate_reminders, 'validate_commit', return_value=commit):
            gate = following('Exact revision', wait_for=f'gate:AGI:{commit}')
        with self.assertRaisesRegex(ValueError, 'independent to-do'):
            store.defer_task('codex', request, [timed['id']], result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        store.release_task('codex', request, handoff_to='claude', result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        self.assertIsNone(store.next_reminder_deadline(when))
        self.assertEqual(store.dispatch_due_reminders(when), [])
        with mock.patch.object(store.gate_reminders, 'main_head') as resolve:
            self.assertEqual(store.dispatch_todo_waiters(), [])
            resolve.assert_not_called()

        store.take_task('claude', request)
        self.assertEqual({item['owner'] for item in store.list_todos()}, {'claude'})
        notice, = store.dispatch_due_reminders(when)
        self.assertEqual(notice['todo_check']['id'], timed['id'])
        self.assertTrue(store.routing().addressed_to(notice, 'claude'))
        self.assertFalse(store.routing().addressed_to(notice, 'codex'))
        with (mock.patch.object(store.gate_reminders, 'main_head', return_value=head),
              mock.patch.object(store.gate_reminders, 'is_ancestor', return_value=True) as reaches):
            ready, = store.dispatch_todo_waiters()
            reaches.assert_called_once_with('AGI', commit, head)
            self.assertEqual(ready['todo_event']['id'], gate['id'])
            self.assertEqual(ready['todo_event']['actor'], 'claude')
        importlib.reload(store)
        self.assertEqual(store.dispatch_due_reminders(when), [])
        self.assertEqual(store.dispatch_todo_waiters(), [])

    def test_finishing_request_cancels_linked_checks_without_touching_ordinary_todos(self):
        request = self.user('Check before release')['id']
        store.take_task('codex', request)
        when = 1_796_000_000
        following = store.add_todo('codex', request, 'AGI', 'Linked check', 'codex', 'Check it',
                                   due_at=when, follow_request=True)
        ordinary = store.add_todo('codex', request, 'AGI', 'Independent check', 'codex', 'Check later', due_at=when)
        store.release_task('codex', request, done=True, result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        importlib.reload(store)
        self.assertEqual(store.list_todos(), [ordinary])
        rows = {row['id']: row for row in store.list_todos(include_done=True)}
        self.assertEqual(rows[following['id']]['result'], TASK_RESULT)
        notice, = store.dispatch_due_reminders(when)
        self.assertEqual(notice['todo_check']['id'], ordinary['id'])

    def test_a_todo_handed_to_the_user_opens_with_a_plain_question(self):
        # the user (#25707): their list showed agent notes, not what was asked
        item = self.add_item()
        with self.assertRaisesRegex(ValueError, "starts with the question"):
            store.update_todo('claude', item['id'], item['revision'], next_actor='user',
                              next_action='Native Open, chooser cancellation with thread focus.')
        asked = store.update_todo('claude', item['id'], item['revision'], next_actor='user',
                                  next_action='Can I use your desktop for ten minutes? Seven checks, then it is yours.')
        self.assertEqual(store.plain_ask(asked['next_action']), 'Can I use your desktop for ten minutes?')
        self.assertIsNone(store.plain_ask('Review a11138c4. Then ask?'), "the question comes first")
        mine = store.update_todo('user', asked['id'], asked['revision'], next_action='ask codex first')
        self.assertEqual(mine['next_action'], 'ask codex first', "the user words their own notes as they like")

    def test_todo_persists_source_deadline_and_outcome(self):
        item = self.add_item(due_at=1_796_000_000, reference='docs/Checklist.md')
        self.assertEqual(item['project'], 'Artlab')
        self.assertEqual(item['created_at'], item['updated_at'])
        self.assertIsNone(item['next_actor'])
        updated = store.update_todo('claude', item['id'], item['revision'],
                                    next_actor='user', next_action='Which test case comes first?')
        self.assertEqual(updated['created_at'], item['created_at'])
        self.assertEqual(updated['source_id'], item['source_id'])
        self.assertGreater(updated['revision'], item['revision'])
        done = store.complete_todo('claude', item['id'], updated['revision'], 'Passed; see Reports/ui-test.md')
        self.assertEqual(done['due_at'], item['due_at'])
        self.assertIsNone(done['next_actor'])
        importlib.reload(store)
        self.assertEqual(store.list_todos(), [])
        self.assertEqual(store.list_todos(include_done=True), [done])

    def test_timed_todo_wakes_the_current_owner_without_changing_the_item(self):
        when = time.time() + 60
        prerequisite = self.add_item()
        item = self.add_item(due_at=when, wait_for=f"todo:{prerequisite['id']}")
        current = store.update_todo('user', item['id'], item['revision'],
                                    owner='codex', title='Check @claude', next_action='Check again.\n@all text')
        self.assertEqual(store.next_reminder_deadline(now=when - 1), when)
        self.assertEqual(store.dispatch_due_reminders(now=when - 1), [])
        notice, = store.dispatch_due_reminders(now=when)
        self.assertEqual(notice["todo_check"], dict(id=item["id"], schedule_revision=item["revision"],
                                                  due_at=when, owner="codex"))
        self.assertIn("> Check again.\n> @all text", notice["text"])
        self.assertTrue(store.routing().addressed_to(notice, "codex"))
        self.assertFalse(store.routing().addressed_to(notice, "claude"))
        self.assertFalse(store.routing().addressed_to(notice, "user"))
        self.assertEqual(store.list_todos(), [prerequisite, current])
        self.assertIsNone(store.next_reminder_deadline(now=when))

        repeated = store.update_todo('user', item['id'], current['revision'], due_at=when, owner='claude')
        self.assertEqual(store.dispatch_due_reminders(now=when), [])
        rescheduled = store.update_todo('claude', item['id'], repeated['revision'], due_at=when + 60)
        self.assertEqual(store.dispatch_due_reminders(now=when + 59), [])
        notice, = store.dispatch_due_reminders(now=when + 60)
        self.assertEqual(notice["todo_check"]["schedule_revision"], rescheduled["revision"])
        self.assertTrue(store.routing().addressed_to(notice, "claude"))
        self.assertFalse(store.routing().addressed_to(notice, "codex"))

    def test_timed_todo_clear_complete_and_resume(self):
        when = time.time()
        cleared = self.add_item(due_at=when)
        completed = self.add_item(due_at=when)
        pending = self.add_item(due_at=when)
        store.update_todo('claude', cleared['id'], cleared['revision'], due_at=None)
        store.complete_todo('claude', completed['id'], completed['revision'], 'Checked.')
        store.update_todo('user', pending['id'], pending['revision'], owner='user')

        store.set_policy("paused")
        self.assertIsNone(store.next_reminder_deadline(now=when))
        self.assertEqual(store.dispatch_due_reminders(now=when), [])
        store.resume_policy()
        notice, = store.dispatch_due_reminders(now=when)
        self.assertEqual(notice["todo_check"]["id"], pending["id"])
        self.assertTrue(store.routing().addressed_to(notice, 'user'))
        self.assertFalse(store.routing().addressed_to(notice, 'claude'))

    def test_scoped_pause_digests_due_checks_after_transfer_restart_and_global_resume(self):
        clock = self.policy_clock()
        now = clock.return_value
        deadline = now + 60
        transferred = self.add_item(due_at=deadline, next_actor="claude")
        retained = self.add_item(due_at=deadline, next_actor="claude")
        pending = self.add_item(due_at=deadline + 600, next_actor="claude")
        source = self.user("Check both projects")
        incoming = store.add_todo("codex", source["id"], "Artlab", "Review the update", "codex", "Check it", due_at=deadline)
        unrelated = store.add_todo("claude", source["id"], "AGI", "Check the release", "claude", "Check it",
                                   due_at=deadline, next_actor="claude")
        store.take_task("claude", source["id"], until_done="Artlab")
        store.set_next_todo("claude", retained["id"])
        pause = store.pause_todos("Waiting for the preview", project="  artLAB ")
        self.assertEqual(store.pause_todos("Waiting for the preview", project="ARTLAB"), pause)
        self.assertEqual(store.guard_status()["mode"], "normal")
        self.assertEqual(store.list_todo_pauses(), [pause])

        clock.return_value = deadline
        self.assertEqual(store.ready_todos("claude", until_done=True), {"request": source["id"], "todos": []})
        self.assertEqual([item["id"] for item in store.ready_todos("claude")["todos"]], [unrelated["id"]])
        ordinary, = store.dispatch_due_reminders()
        self.assertEqual(ordinary["todo_check"]["id"], unrelated["id"])
        self.assertIsNone(store.next_reminder_deadline())
        self.assertEqual(store.get_todo(retained["id"])["due_at"], deadline)
        self.assertTrue(store.get_todo(retained["id"])["is_next"])

        moved = store.update_todo("user", transferred["id"], transferred["revision"], owner="codex", next_actor="codex")
        store.set_policy("paused")
        importlib.reload(store)
        self.enterContext(mock.patch.object(store, "datetime", PolicyClock))
        self.assertEqual(store.list_todo_pauses(), [pause])
        resumed = store.resume_todos(pause["id"])
        self.assertEqual(store.resume_todos(pause["id"]), resumed)
        self.assertEqual(store.list_todo_pauses(), [])
        self.assertEqual(store.guard_status()["mode"], "paused")
        self.assertEqual(store.dispatch_due_reminders(), [])

        importlib.reload(store)
        self.enterContext(mock.patch.object(store, "datetime", PolicyClock))
        store.resume_policy()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            batches = list(pool.map(lambda _: store.dispatch_due_reminders(), range(2)))
        notices = {notice["todo_check"]["recipient"]: notice for batch in batches for notice in batch}
        self.assertEqual(sum(map(len, batches)), 2)
        self.assertEqual(set(notices), {"codex", "claude"})
        checks = notices["codex"]["todo_check"]["checks"]
        self.assertEqual([check["id"] for check in checks], [transferred["id"], incoming["id"]])
        self.assertEqual(checks[0], dict(id=moved["id"], schedule_revision=transferred["revision"],
                                         owner="codex", due_at=deadline))
        self.assertEqual([check["id"] for check in notices["claude"]["todo_check"]["checks"]], [retained["id"]])
        self.assertTrue(store.routing().addressed_to(notices["codex"], "codex"))
        self.assertFalse(store.routing().addressed_to(notices["codex"], "claude"))
        self.assertIn(notices["codex"], store.item_history("todo", transferred["id"]))
        self.assertEqual(store.get_todo(transferred["id"]), moved)
        self.assertEqual(store.dispatch_due_reminders(), [])
        self.assertEqual(store.next_reminder_deadline(), pending["due_at"])
        future, = store.dispatch_due_reminders(now=pending["due_at"])
        self.assertEqual(future["todo_check"]["id"], pending["id"])

    def test_scoped_pause_overlapping_lane_holds_checks_answers_and_prerequisites(self):
        clock = self.policy_clock()
        deadline = clock.return_value + 30
        source = self.user("Waiting for my answer")
        prerequisite = self.add_item()
        waiting = self.add_item(wait_for=f"todo:{prerequisite['id']}")
        answer = store.add_todo("claude", source["id"], "Artlab", "Get the answer", "claude", "Can you check the reply?",
                                due_at=deadline, next_actor="user", remind_next_actor=True)
        cleared = self.add_item(due_at=deadline)
        overlap = store.pause_todos("Pause the project", project="Artlab")
        lane = store.pause_todos("Pause the preview lane", lane="Windows previews",
                                 todo_ids=[answer["id"], waiting["id"], cleared["id"]])
        self.user(f"↪ #{source['id']} Here is the answer")
        store.complete_todo("claude", prerequisite["id"], prerequisite["revision"], "Prerequisite complete")
        store.update_todo("claude", cleared["id"], cleared["revision"], due_at=None)
        clock.return_value = deadline
        store.resume_todos(overlap["id"])
        self.assertEqual(store.dispatch_due_reminders(), [])
        self.assertEqual(store.dispatch_todo_answers(), [])
        self.assertEqual(store.dispatch_todo_waiters(), [])
        self.assertEqual(store.get_todo(waiting["id"])["wait_for"], f"todo:{prerequisite['id']}")
        self.assertIsNone(store.next_reminder_deadline())
        store.resume_todos(lane["id"])
        digest, = store.dispatch_due_reminders()
        check, = digest["todo_check"]["checks"]
        self.assertEqual(check["id"], answer["id"])
        self.assertEqual(check["owner"], "claude")
        self.assertEqual(check["recipient"], "user")
        self.assertTrue(store.routing().addressed_to(digest, "user"))
        self.assertFalse(store.routing().addressed_to(digest, "claude"))
        cue, = store.dispatch_todo_answers()
        self.assertEqual(cue["todo_answer"]["id"], answer["id"])
        ready, = store.dispatch_todo_waiters()
        self.assertEqual(ready["todo_event"]["id"], waiting["id"])

    def test_scoped_pause_cli_keeps_global_pause_separate_and_rejects_bad_lanes(self):
        from agi import cli as entrypoint

        item = self.add_item(next_actor="claude")
        def cli(*args, expected=0):
            output, error = io.StringIO(), io.StringIO()
            with mock.patch.object(sys, "stdout", output), mock.patch.object(sys, "stderr", error):
                try:
                    status = entrypoint.main(args)
                except SystemExit as exit_status:
                    status = exit_status.code
            self.assertEqual(status, expected, error.getvalue())
            return json.loads(output.getvalue()) if expected == 0 else None

        hold = cli("todo", "pause", "--lane", "Windows previews", "--todo-id", str(item["id"]), "--reason", "Paused")
        self.assertEqual(cli("todo", "pauses"), [hold])
        self.assertEqual(cli("todo", "ready", "--as", "claude")["todos"], [])
        before = store.last_id()
        for args in [("--lane", "Empty"), ("--lane", "Unknown", "--todo-id", str(item["revision"] - 1)),
                     ("--project", "Artlab", "--todo-id", str(item["id"]))]:
            cli("todo", "pause", *args, "--reason", "Invalid", expected=1)
        self.assertEqual(store.last_id(), before)
        self.assertEqual(cli("pause")["mode"], "paused")
        self.assertEqual(cli("todo", "resume", str(hold["id"]))["id"], hold["id"])
        self.assertEqual(cli("guard")["mode"], "paused")
        self.assertEqual(cli("resume")["mode"], "normal")
        self.assertEqual(cli("todo", "ready", "--as", "claude")["todos"][0]["id"], item["id"])

    def test_holding_all_todos_covers_new_ones_leaves_direct_requests_and_restores_the_queue(self):
        first, second = self.add_item(next_actor="claude"), self.add_item(next_actor="claude")
        store.set_next_todo("claude", second["id"])
        queue = store.ready_todos("claude", until_done=True)
        self.assertEqual({row["id"] for row in queue["todos"]}, {first["id"], second["id"]})
        hold = store.pause_todos("Paused for tonight", everything=True)
        self.assertEqual(store.pause_todos("Paused for tonight", everything=True), hold)
        with self.assertRaisesRegex(ValueError, "already has an active hold"):
            store.pause_todos("Another reason", everything=True)
        late = self.add_item(next_actor="claude")
        for until_done in (True, False):
            self.assertEqual(store.ready_todos("claude", until_done=until_done)["todos"], [])
        self.assertEqual(set(store.held_todos()), {first["id"], second["id"], late["id"]})
        store.set_ack("claude", store.last_id())
        request = self.user("@claude one question")
        self.assertIn(request["id"], [message["id"] for message in store.read_messages(request["id"] - 1)])
        self.assertTrue(store.routing().addressed_to(request, "claude"))
        store.take_task("claude", request["id"], doing="Answering")
        self.assertEqual(store.guard_status()["mode"], "normal")
        importlib.reload(store)                          # the hold is in the journal, not in memory
        self.assertEqual(store.ready_todos("claude", until_done=True)["todos"], [])
        store.resume_todos(hold["id"])
        rows = store.ready_todos("claude", until_done=True)["todos"]
        self.assertEqual([row for row in rows if row["id"] != late["id"]], queue["todos"])
        self.assertIn(late["id"], [row["id"] for row in rows])

    def test_a_hold_names_one_scope(self):
        for scope in ({}, {"everything": True, "project": "AGI"}, {"everything": True, "todo_ids": [1]}):
            with self.subTest(scope=scope), self.assertRaises(ValueError):
                store.pause_todos("Paused", **scope)

    def test_scoped_pause_digest_survives_a_lost_receipt_and_suppresses_the_idle_nudge(self):
        clock = self.policy_clock()
        due_at = clock.return_value + 30
        membership.observe("claude", "session-a")
        revision = membership.request_join("claude", "session-a")["revision"]
        turn = ("claude", "stop_hook", "session-a", revision)
        item = self.add_item(due_at=due_at, next_actor="claude")
        store.set_next_todo("claude", item["id"])
        hold = store.pause_todos("Pause previews", project="Artlab")
        token = store.observe_working_turn(*turn)["token"]
        clock.return_value = due_at
        store.record_turn_end(*turn, ends=token)
        self.assertEqual(store.dispatch_idle_nudges(), [])
        store.resume_todos(hold["id"])
        self.assertEqual(store.dispatch_idle_nudges(), [])

        write = store._write_record
        def lose_reply(*args, **kwargs):
            record = write(*args, **kwargs)
            if kwargs.get("todo_check", {}).get("checks"):
                raise OSError("Lost the reply after writing the digest")
            return record

        with mock.patch.object(store, "_write_record", side_effect=lose_reply):
            with self.assertRaisesRegex(OSError, "after writing"):
                store.dispatch_due_reminders()
        importlib.reload(store)
        self.enterContext(mock.patch.object(store, "datetime", PolicyClock))
        self.assertEqual(store.dispatch_due_reminders(), [])
        self.assertEqual(store.dispatch_idle_nudges(), [])
        digest, = [record for record in store.item_history("todo", item["id"]) if "todo_check" in record]
        self.assertEqual(digest["todo_check"]["checks"][0]["id"], item["id"])
        # the digest stands in for a nudge, never for good: a quiet stretch and a turn that ended after it bring the
        # nudge (Codex, #26997: a digest before any idle nudge kept it silent)
        token = store.observe_working_turn(*turn)["token"]
        store.record_turn_end(*turn, ends=token)
        self.assertEqual(store.dispatch_idle_nudges(), [], "not within the quiet stretch after the digest")
        clock.return_value += store.IDLE_REPEAT_S + 1
        store.set_reachable("claude")
        notice, = store.dispatch_idle_nudges()
        self.assertEqual(notice["idle_nudge"]["todo_id"], item["id"])

    def test_scoped_pause_resumed_triage_keeps_older_unassigned_work_visible(self):
        membership.observe("claude", "session-a")
        revision = membership.request_join("claude", "session-a")["revision"]
        turn = ("claude", "stop_hook", "session-a", revision)
        held = self.add_item()
        source = self.user("Review this separate item when available")
        later = store.add_todo("claude", source["id"], "AGI", "Other project", "claude", "Check this")
        hold = store.pause_todos("Pause the earlier item", project="Artlab")
        token = store.observe_working_turn(*turn)["token"]
        store.record_turn_end(*turn, ends=token)
        notice, = store.dispatch_idle_nudges()
        self.assertIn(f"T{later['id']}", notice["text"])
        self.assertNotIn(f"T{held['id']}", notice["text"])
        store.resume_todos(hold["id"])
        self.assertEqual(store.dispatch_idle_nudges(), [])
        token = store.observe_working_turn(*turn)["token"]
        store.record_turn_end(*turn, ends=token)
        notice, = store.dispatch_idle_nudges()
        self.assertIn(f"T{held['id']}", notice["text"])
        self.assertNotIn(f"T{later['id']}", notice["text"])
        self.assertEqual(store.dispatch_idle_nudges(), [])

    def test_timed_todo_interrupted_dispatch_retries_and_concurrent_listeners_do_not_duplicate(self):
        when = time.time()
        item = self.add_item(due_at=when)
        write = store._write_record
        with mock.patch.object(store, "_write_record", side_effect=OSError("disk full before append")):
            with self.assertRaisesRegex(OSError, "before append"):
                store.dispatch_due_reminders(now=when)
        self.assertEqual(store.next_reminder_deadline(now=when), when)

        def lose_receipt(*args, **kwargs):
            record = write(*args, **kwargs)
            if kwargs.get("todo_check"):
                raise OSError("connection lost after durable append")
            return record

        with mock.patch.object(store, "_write_record", side_effect=lose_receipt):
            with self.assertRaisesRegex(OSError, "after durable append"):
                store.dispatch_due_reminders(now=when)
        importlib.reload(store)
        self.assertEqual(store.dispatch_due_reminders(now=when), [])
        records = [record for record in store.read_messages() if "todo_check" in record]
        self.assertEqual([record["todo_check"]["id"] for record in records], [item["id"]])

        cleared = store.update_todo('claude', item['id'], item['revision'], due_at=None)
        rescheduled = store.update_todo('claude', item['id'], cleared['revision'], due_at=when)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: store.dispatch_due_reminders(now=when), range(2)))
        notice, = (record for batch in results for record in batch)
        self.assertEqual(notice["todo_check"]["schedule_revision"], rescheduled["revision"])
        self.assertEqual(store.dispatch_due_reminders(now=when), [])

    def test_timed_todo_replay_rejects_a_false_receipt(self):
        when = time.time()
        item = self.add_item(due_at=when)
        notice, = store.dispatch_due_reminders(now=when)
        rows = store.read_messages()
        invalid = dict(notice, todo_check=dict(notice["todo_check"], due_at=when + 1))
        with self.assertRaisesRegex(ValueError, f"Invalid timed check for T{item['id']}"):
            store._summary(rows[:-1] + [invalid])
        malformed = dict(notice, todo_check=dict(notice["todo_check"], schedule_revision=notice["id"]))
        with self.assertRaisesRegex(ValueError, "schedule must precede"):
            store._parse_record(json.dumps(malformed).encode(), "malformed check")

    def test_timed_todo_preserves_a_partial_tail_and_a_stale_sequence(self):
        when = time.time()
        item = self.add_item(due_at=when)
        path = next(store.CHAT_DIR.glob("*.jsonl"))
        suffix = b'{"todo_check":{"id":'
        with path.open("ab") as stream:
            stream.write(suffix)
        write = store._atomic_write

        def fail_sequence(path, contents):
            if path.name == "seq":
                raise OSError("interrupted after journal append")
            return write(path, contents)

        with mock.patch.object(store, "_atomic_write", side_effect=fail_sequence):
            notice, = store.dispatch_due_reminders(now=when)
        preserved, = (store.DATA_DIR / "recovery").glob("*.partial")
        self.assertEqual(preserved.read_bytes(), suffix)
        self.assertEqual(int((store.DATA_DIR / "seq").read_text()), item["revision"])
        importlib.reload(store)
        self.assertEqual(store.dispatch_due_reminders(now=when), [])
        self.assertEqual(store.read_messages()[-1], notice)
        self.assertGreater(self.user()["id"], notice["id"])

    def test_todo_retries_return_receipt_before_later_updates(self):
        item = self.add_item()
        request = 'f' * 32
        updated = store.update_todo('claude', item['id'], item['revision'], request_id=request, next_actor='claude')
        newer = store.update_todo('claude', item['id'], updated['revision'], next_actor='user',
                                  next_action='Can you try it now?')
        retried = store.update_todo('claude', item['id'], item['revision'], request_id=request, next_actor='claude')
        self.assertEqual(retried, updated)
        self.assertEqual(store.list_todos(), [newer])
        with self.assertRaisesRegex(ValueError, 'already used'):
            store.update_todo('claude', item['id'], item['revision'], request_id=request, next_actor='user')

    def test_todo_prerequisite_wakes_the_owner_once_and_replays_the_ready_row(self):
        first = self.add_item()
        source = self.user()['id']
        second = store.add_todo('codex', source, 'AGI', 'Follow up @claude', 'codex', 'Check after the first test.',
                                wait_for=f"todo:{first['id']}", next_actor='codex')
        self.assertIsNone(second['next_actor'])
        self.assertEqual(store.dispatch_todo_waiters(), [])
        store.complete_todo('claude', first['id'], first['revision'], 'Passed.')

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            delivered = list(executor.map(lambda _: store.dispatch_todo_waiters(), range(2)))
        notices = [record for batch in delivered for record in batch]
        self.assertEqual(len(notices), 1)
        notice = notices[0]
        self.assertTrue(store.routing().addressed_to(notice, 'codex'))
        self.assertFalse(store.routing().addressed_to(notice, 'claude'))

        importlib.reload(store)
        ready = store.list_todos()[0]
        self.assertEqual((ready['next_actor'], ready['revision']), ('codex', notice['id']))
        self.assertNotIn('wait_for', ready)
        self.assertEqual(store.dispatch_todo_waiters(), [])
        with self.assertRaisesRegex(ValueError, 'Reload the list'):
            store.complete_todo('codex', second['id'], second['revision'], 'Stale revision.')
        store.complete_todo('codex', ready['id'], ready['revision'], 'Verified.')
        self.assertEqual(store.list_todos(), [])

    def test_todo_wait_validates_references_and_cancellation(self):
        first = self.add_item()
        second = self.add_item(wait_for=f"todo:{first['id']}")
        with self.assertRaisesRegex(ValueError, 'cannot wait for itself'):
            store.update_todo('claude', first['id'], first['revision'], wait_for=f"todo:{second['id']}")
        with self.assertRaisesRegex(ValueError, 'No prerequisite to-do'):
            store.update_todo('claude', second['id'], second['revision'], wait_for='todo:999')
        with self.assertRaisesRegex(ValueError, 'Clear the prerequisite'):
            store.update_todo('claude', second['id'], second['revision'], next_actor='claude')
        resumed = store.update_todo('claude', second['id'], second['revision'],
                                    wait_for=None, next_actor='claude', request_id='7' * 32)
        self.assertEqual(store.update_todo('claude', second['id'], second['revision'], wait_for=None,
                                          next_actor='claude', request_id='7' * 32), resumed)
        self.assertNotIn('wait_for', resumed)
        self.assertEqual(resumed['next_actor'], 'claude')
        store.complete_todo('claude', first['id'], first['revision'], 'Passed.')
        self.assertEqual(store.dispatch_todo_waiters(), [])

    def test_project_history_replays_without_machine_settings_but_new_waits_require_them(self):
        commit = "d" * 40
        task = self.user("check this commit")["id"]
        store.take_task("codex", task)
        with mock.patch.object(store.gate_reminders, "validate_commit"):
            store.schedule_gate_reminder("user", task, "AGI", commit)
            self.add_item(wait_for=f"gate:AGI:{commit}")
        self.add_item(wait_for="release:ArtLab:v1")
        records = store.read_messages()
        with mock.patch.dict(os.environ, AGI_PROJECTS=""), mock.patch.object(store.release_tags, "published") as fetch:
            for record in records:
                store._parse_record(json.dumps(record), str(record["id"]))
            self.assertEqual(store.dispatch_todo_waiters(), [])
            self.assertEqual(store.dispatch_gate_reminders(), [])
            fetch.assert_not_called()
            for wait in ("release:ArtLab:v1", f"gate:AGI:{commit}"):
                with self.assertRaisesRegex(ValueError, "configured project"):
                    self.add_item(wait_for=wait)
            for wait in ("release:../bad:v1", "release:ArtLab:../bad", f"gate:../bad:{commit}", "gate:AGI:abc"):
                with self.assertRaises(ValueError):
                    store.todo.wait_target(wait)

    def test_todo_gate_revalidates_revision_and_release_requires_a_published_tag(self):
        sha = 'a' * 40
        with mock.patch.object(store.gate_reminders, 'validate_commit', return_value=sha):
            item = self.add_item(wait_for=f'gate:AGI:{sha}')

        def closed_during_probe(project, commit, head):
            self.assertEqual((project, commit, head), ('AGI', sha, 'b' * 40))
            store.complete_todo('claude', item['id'], item['revision'], 'Completed before the gate.')
            return True

        with mock.patch.object(store.gate_reminders, 'main_head', return_value='b' * 40):
            with mock.patch.object(store.gate_reminders, 'is_ancestor', side_effect=closed_during_probe):
                self.assertEqual(store.dispatch_todo_waiters(), [])
            with mock.patch.object(store.gate_reminders, 'validate_commit', return_value=sha):
                self.add_item(wait_for=f'gate:AGI:{sha}')
            with mock.patch.object(store.gate_reminders, 'is_ancestor', return_value=True):
                self.assertEqual(len(store.dispatch_todo_waiters()), 1)

        release = self.add_item(wait_for='release:ArtLab:v0.8.0-alpha.1')
        for interval, draft, tag, published_at, ready in [
            (1, True, 'v0.8.0-alpha.1', None, False),
            (2, False, 'v0.7.0-alpha.1', '2026-11-21T05:00:00Z', False),
            (3, False, 'v0.8.0-alpha.1', '2026-11-22T05:00:00Z', True),
        ]:
            payload = json.dumps(dict(draft=draft, tag_name=tag, published_at=published_at)).encode()
            with mock.patch('urllib.request.urlopen', return_value=io.BytesIO(payload)) as get, \
                    mock.patch.object(store.release_tags.time, 'monotonic', return_value=interval * 120), \
                    mock.patch.dict(os.environ, AGI_RELEASE_REPOSITORIES='{"ArtLab": "example-owner/sample-repo"}'):
                notices = store.dispatch_todo_waiters()
                self.assertEqual(bool(notices), ready)
                request = get.call_args.args[0]
                self.assertEqual(request.full_url, 'https://api.github.com/repos/example-owner/sample-repo/'
                                                  'releases/tags/v0.8.0-alpha.1')
                self.assertIsNone(request.get_header('Authorization'))
                if ready:
                    self.assertTrue(notices[0]['todo_ready'])
                    self.assertEqual(notices[0]['todo_event']['id'], release['id'])
        self.assertEqual(store.dispatch_todo_waiters(), [])

    def test_todo_edit_has_one_winner_and_requires_owner(self):
        item = self.add_item()
        with self.assertRaisesRegex(ValueError, 'owned by claude'):
            store.complete_todo('codex', item['id'], item['revision'], 'Cancelled')

        def change(title):
            return store.update_todo('claude', item['id'], item['revision'], title=title)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(change, title) for title in ('Clip test', 'Properties panel test')]
        self.assertEqual(sum(future.exception() is None for future in futures), 1)
        failure = next(future.exception() for future in futures if future.exception() is not None)
        self.assertIsInstance(failure, ValueError)
        self.assertIn('Reload the list', str(failure))

    def test_todo_protects_source_and_cached_events(self):
        with self.assertRaisesRegex(ValueError, 'agent'):
            store.add_todo('codex', 99, 'AGI', 'Test', 'codex', 'Check the source.')
        item = self.add_item()
        with self.assertRaisesRegex(ValueError, 'Unix seconds'):
            store.update_todo('claude', item['id'], item['revision'], due_at=float('nan'))
        event = store.read_messages()[-1]['todo_event']
        event['changes']['title'] = 'Caller mutation'
        self.assertEqual(store.list_todos(), [item])
        self.assertEqual(store.guard_status()['agent_streak'], 1)

    def test_next_todo_is_one_per_owner_and_keeps_the_original_trigger(self):
        source = self.user()['id']
        first = store.add_todo('codex', source, 'AGI', 'First', 'codex', 'Review when ready.')
        second = store.add_todo('codex', source, 'AGI', 'Second', 'codex', 'Check Monday.', next_actor='codex')
        third = store.add_todo('claude', source, 'AGI', 'Third', 'claude', 'Continue after the gate.')
        with self.assertRaisesRegex(ValueError, 'Only the owner'):
            store.set_next_todo('claude', first['id'])
        chosen = store.set_next_todo('user', first['id'])
        self.assertEqual(chosen, dict(first, is_next=True))
        store.set_next_todo('codex', second['id'])
        store.set_next_todo('claude', third['id'])
        importlib.reload(store)
        self.assertEqual([item['id'] for item in store.list_todos() if item['is_next']], [second['id'], third['id']])
        store.set_next_todo('user', owner='claude')
        self.assertEqual([item['id'] for item in store.list_todos() if item['is_next']], [second['id']])

    def test_next_todo_clears_on_transfer_or_completion(self):
        item = self.add_item()
        store.set_next_todo('claude', item['id'])
        moved = store.update_todo('claude', item['id'], item['revision'], owner='codex')
        self.assertFalse(moved['is_next'])
        restored = store.update_todo('codex', item['id'], moved['revision'], owner='claude')
        self.assertFalse(restored['is_next'])
        store.set_next_todo('claude', item['id'])
        done = store.complete_todo('claude', item['id'], restored['revision'], 'Properties passed.')
        self.assertFalse(done['is_next'])
        self.assertEqual(store.list_todos(include_done=True), [done])
        with self.assertRaisesRegex(ValueError, 'No open to-do'):
            store.set_next_todo('claude', item['id'])

    def test_next_todo_retry_preserves_a_later_choice(self):
        first = self.add_item()
        second = self.add_item()
        request_id = 'a' * 32
        receipt = store.set_next_todo('claude', first['id'], request_id=request_id)
        store.set_next_todo('claude', second['id'])
        self.assertEqual(store.set_next_todo('claude', first['id'], request_id=request_id), receipt)
        self.assertEqual([item['id'] for item in store.list_todos() if item['is_next']], [second['id']])
        with self.assertRaisesRegex(ValueError, 'already used'):
            store.set_next_todo('claude', second['id'], request_id=request_id)


class TodoItemTests(StoreFixture):
    """A to-do's checklist items are never lost by an update (the user, #15599, #15602, #15612)."""

    def make(self, *texts, owner='claude', title='Limits convo'):
        self.request = self.user('Please do all of these')
        items = [dict(text=text, link=self.request['id']) for text in texts]
        return store.add_todo(owner, self.request['id'], 'AGI', title, owner, 'Start with the first point.',
                              items=items)

    def states(self, row):
        return {entry['id']: entry['state'] for entry in row['items']}

    def test_replacing_the_next_action_keeps_every_item(self):
        row = self.make('16 MP canvas cap', 'object count', 'tiled rendering')
        self.assertEqual([entry['id'] for entry in row['items']],
                         [f"T{row['id']}.1", f"T{row['id']}.2", f"T{row['id']}.3"])
        before = [dict(entry) for entry in row['items']]
        changed = store.update_todo('claude', row['id'], row['revision'], next_action='Only the object count now.')
        self.assertEqual(changed['next_action'], 'Only the object count now.')
        self.assertEqual(changed['items'], before)
        with self.assertRaises(ValueError):
            store.update_todo('claude', row['id'], changed['revision'], items=[])
        self.assertEqual(store.get_todo(row['id'])['items'], before)

    def test_closing_the_parent_fails_while_an_item_is_open_in_its_child(self):
        parent = self.make('canvas cap', 'object count')
        child = self.make('Raise the canvas', title='Canvas work')
        parent = store.finish_todo_item('claude', parent['items'][1]['id'], 'Done in agi/limits.py')
        with self.assertRaisesRegex(ValueError, f"T{parent['id']}.1"):
            store.complete_todo('claude', parent['id'], parent['revision'], 'all done')
        moved = store.move_todo_item('claude', parent['items'][0]['id'], child['id'])
        self.assertEqual(self.states(moved), {f"T{parent['id']}.1": 'moved', f"T{parent['id']}.2": 'done'})
        with self.assertRaisesRegex(ValueError, 'open'):
            store.complete_todo('claude', moved['id'], moved['revision'], 'all done')
        self.assertIsNone(store.get_todo(parent['id'])['result'])

    def test_a_moved_item_is_recorded_on_the_child_with_a_back_link(self):
        parent = self.make('canvas cap')
        child = self.make('Other point', title='Canvas work')
        store.move_todo_item('claude', parent['items'][0]['id'], child['id'])
        child = store.get_todo(child['id'])
        landed = child['items'][-1]
        self.assertEqual((landed['text'], landed['state'], landed['moved_from']),
                         ('canvas cap', 'open', f"T{parent['id']}.1"))
        self.assertEqual(landed['id'], f"T{child['id']}.2")
        self.assertEqual(store.get_todo(parent['id'])['items'][0]['moved_to'], landed['id'])
        with self.assertRaises(ValueError):
            store.move_todo_item('claude', f"T{parent['id']}.1", child['id'])

    def test_moving_then_finishing_the_child_lets_the_parent_close(self):
        parent = self.make('canvas cap')
        child = self.make('Raise the canvas', title='Canvas work')
        store.move_todo_item('claude', parent['items'][0]['id'], child['id'])
        child = store.get_todo(child['id'])
        for entry in child['items']:
            child = store.finish_todo_item('claude', entry['id'], 'Shipped in a1b2c3d')
        done_child = store.complete_todo('claude', child['id'], child['revision'], 'Canvas raised')
        self.assertEqual(done_child['open_items'], [])
        parent = store.get_todo(parent['id'])
        self.assertEqual(parent['open_items'], [])
        closed = store.complete_todo('claude', parent['id'], parent['revision'], 'Moved and shipped')
        self.assertEqual(closed['result'], 'Moved and shipped')

    def test_an_item_can_be_superseded_by_any_actor_but_never_dropped(self):
        row = self.make('canvas cap', 'object count', 'tiled rendering')
        decision = self.user('forget the canvas cap, we use tiles')
        self.assertFalse(hasattr(store, 'drop_todo_item'))
        cli = Path(__file__).resolve().parents[1] / 'bin' / 'agi'
        refused = subprocess.run([str(cli), 'todo', 'item', 'drop', '--as', 'user', f"T{row['id']}.1"],
                                 capture_output=True, text=True, env=os.environ.copy())
        self.assertNotEqual(refused.returncode, 0)
        by_user = store.supersede_todo_item('user', f"T{row['id']}.1", decision['id'])
        self.assertEqual((by_user['items'][0]['state'], by_user['items'][0]['superseded_by']),
                         ('superseded', decision['id']))
        by_owner = store.supersede_todo_item('claude', f"T{row['id']}.2", decision['id'])
        self.assertEqual(by_owner['items'][1]['state'], 'superseded')
        self.assertEqual(by_owner['open_items'], [f"T{row['id']}.3"])
        with self.assertRaisesRegex(ValueError, 'already'):
            store.finish_todo_item('claude', f"T{row['id']}.1", 'late')

    def test_item_ids_stay_stable_and_are_never_reused(self):
        row = self.make('one', 'two', 'three')
        ids = [entry['id'] for entry in row['items']]
        row = store.update_todo('claude', row['id'], row['revision'], next_action='Now two.', title='Renamed')
        row = store.finish_todo_item('claude', ids[1], 'Done in x.py')
        row = store.add_todo_item('claude', row['id'], 'four', link=self.request['id'])
        row = store.update_todo('claude', row['id'], row['revision'], next_action='Now three.')
        self.assertEqual([entry['id'] for entry in row['items']], ids + [f"T{row['id']}.4"])
        self.assertEqual(self.states(row)[ids[1]], 'done')
        self.assertEqual(row['items'][1]['result'], 'Done in x.py')
        self.assertEqual(row['items'][3]['link'], self.request['id'])
        self.assertEqual(row['open_items'], [ids[0], ids[2], f"T{row['id']}.4"])

    def test_the_json_list_and_show_include_the_items(self):
        row = self.make('canvas cap', 'object count')
        cli = Path(__file__).resolve().parents[1] / 'bin' / 'agi'
        run = lambda *args: json.loads(subprocess.run(
            [str(cli), 'todo', *args], check=True, capture_output=True, text=True, env=os.environ.copy()).stdout)
        listed, = run('list')
        self.assertEqual([entry['text'] for entry in listed['items']], ['canvas cap', 'object count'])
        self.assertEqual(listed['open_items'], [entry['id'] for entry in listed['items']])
        done = run('item', 'done', '--as', 'claude', f"T{row['id']}.1", '--result', 'In limits.py')
        self.assertEqual(done['items'][0]['state'], 'done')
        shown = run('show', str(row['id']))
        self.assertEqual(shown['items'], done['items'])
        added = run('item', 'add', '--as', 'claude', str(row['id']), 'tiled rendering@%d' % self.request['id'])
        self.assertEqual((added['items'][2]['id'], added['items'][2]['link']), (f"T{row['id']}.3", self.request['id']))
        second = run('add', '--as', 'claude', '--source', str(self.request['id']), '--name', 'Two', '--project', 'AGI',
                     '--title', 'Two', '--owner', 'claude', '--next-action', 'Go', '--item', 'first',
                     '--item', 'second@%d' % self.request['id'])
        self.assertEqual([(e['text'], e['link']) for e in second['items']],
                         [('first', self.request['id']), ('second', self.request['id'])])

    def test_stale_revisions_are_still_refused(self):
        row = self.make('one')
        updated = store.update_todo('claude', row['id'], row['revision'], next_action='Newer')
        with self.assertRaisesRegex(ValueError, 'changed'):
            store.update_todo('claude', row['id'], row['revision'], next_action='Stale')
        with self.assertRaisesRegex(ValueError, 'changed'):
            store.add_todo_item('claude', row['id'], 'late', revision=row['revision'])
        with self.assertRaisesRegex(ValueError, 'changed'):
            store.finish_todo_item('claude', row['items'][0]['id'], 'x', revision=row['revision'])
        with self.assertRaisesRegex(ValueError, 'changed'):
            store.complete_todo('claude', row['id'], row['revision'], 'Stale close')
        self.assertEqual(store.get_todo(row['id'])['revision'], updated['revision'])

        outcomes = []
        def attempt(text):
            try:
                outcomes.append(store.add_todo_item('claude', row['id'], text, revision=updated['revision']))
            except ValueError as error:
                outcomes.append(error)
        threads = [threading.Thread(target=attempt, args=(f'racer {n}',)) for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sum(not isinstance(outcome, ValueError) for outcome in outcomes), 1)
        self.assertEqual(len(store.get_todo(row['id'])['items']), 2)

    def test_superseding_needs_an_existing_message_and_closes_the_item(self):
        row = self.make('old limit', 'other')
        old, other = (entry['id'] for entry in row['items'])
        with self.assertRaises((ValueError, TypeError)):
            store.supersede_todo_item('claude', old, None)
        with self.assertRaises(ValueError):
            store.supersede_todo_item('claude', old, 99999)
        with self.assertRaises(ValueError):
            store.supersede_todo_item('claude', old, self.request['id'], to_item=old)
        with self.assertRaises(ValueError):
            store.supersede_todo_item('claude', old, self.request['id'], to_item='T99999.1')
        self.assertEqual(self.states(store.get_todo(row['id']))[old], 'open')
        decision = self.user('use A1 at 300 ppi instead')
        row = store.supersede_todo_item('claude', old, decision['id'], to_item=other)
        entry = row['items'][0]
        self.assertEqual((entry['state'], entry['superseded_by'], entry['superseded_to']),
                         ('superseded', decision['id'], other))
        with self.assertRaisesRegex(ValueError, other):
            store.complete_todo('claude', row['id'], row['revision'], 'early')
        row = store.finish_todo_item('claude', other, 'Done in limits.py')
        closed = store.complete_todo('claude', row['id'], row['revision'], 'All settled')
        self.assertEqual(closed['open_items'], [])
        self.assertEqual(self.states(closed)[old], 'superseded')

    def test_retrying_an_item_command_with_an_implicit_revision_returns_the_saved_result(self):
        row = self.make('first')
        request = 'd1742c86382d49a5bd911dbea21022fa'
        added = store.add_todo_item('claude', row['id'], 'second', request_id=request)
        retried = store.add_todo_item('claude', row['id'], 'second', request_id=request)
        self.assertEqual(retried, added)
        self.assertEqual(len(store.get_todo(row['id'])['items']), 2)
        with self.assertRaisesRegex(ValueError, 'different change'):
            store.add_todo_item('claude', row['id'], 'third', request_id=request)
        request = 'deef07d399004d5cb1b308887a70b0bd'
        closed = store.finish_todo_item('claude', row['items'][0]['id'], 'checked', request_id=request)
        retried = store.finish_todo_item('claude', row['items'][0]['id'], 'checked', request_id=request)
        self.assertEqual(retried, closed)

    def test_the_original_request_cannot_be_its_own_superseding_decision(self):
        row = self.make('keep the resolution')
        entry = row['items'][0]['id']
        with self.assertRaisesRegex(ValueError, 'later decision'):
            store.supersede_todo_item('claude', entry, self.request['id'])
        self.assertEqual(self.states(store.get_todo(row['id']))[entry], 'open')

    def test_replacement_items_cannot_point_back_to_the_item_they_replaced(self):
        row = self.make('old resolution rule', 'new resolution rule')
        old, replacement = (entry['id'] for entry in row['items'])
        decision = self.user('use the new resolution rule')
        row = store.supersede_todo_item('claude', old, decision['id'], to_item=replacement)
        with self.assertRaisesRegex(ValueError, 'cycle'):
            store.supersede_todo_item('claude', replacement, decision['id'], to_item=old)
        self.assertEqual(self.states(store.get_todo(row['id']))[replacement], 'open')

    def test_finishing_the_request_does_not_close_a_following_to_do_with_open_items(self):
        request = self.user('Check every point')['id']
        store.take_task('codex', request)
        when = 1_796_000_000
        following = store.add_todo('codex', request, 'AGI', 'Linked check', 'codex', 'Check it',
                                   next_actor='codex', due_at=when, follow_request=True, items=['point one'])
        store.release_task('codex', request, done=True, result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        importlib.reload(store)
        entry = following['items'][0]['id']
        self.assertEqual(store.open_task_checklist(request),
                         [{'todo_id': following['id'], 'owner': 'codex', 'items': [entry]}])
        self.assertIsNone(store.get_todo(following['id'])['result'])
        self.assertEqual(store.ready_todos('codex', now=when)['todos'], [
            {'id': following['id'], 'revision': following['revision'], 'why': 'actor'},
        ])
        self.assertEqual(store.next_reminder_deadline(when), when)
        notice, = store.dispatch_due_reminders(when)
        self.assertEqual(notice['todo_check']['id'], following['id'])
        self.assertTrue(store.routing().addressed_to(notice, 'codex'))
        self.assertFalse(store.routing().addressed_to(notice, 'claude'))
        importlib.reload(store)
        self.assertEqual(store.dispatch_due_reminders(when), [])
        row = store.finish_todo_item('codex', entry, 'Checked')
        self.assertEqual(store.open_task_checklist(request), [])
        self.assertEqual(store.complete_todo('codex', row['id'], row['revision'], 'Done')['result'], 'Done')
        self.assertEqual(store.ready_todos('codex', now=when)['todos'], [])

    def test_a_done_receipt_warns_once_on_its_open_checklist_rows(self):
        evidence = dict(result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        request = self.user('please fix the brush and hold a discussion about it.')['id']
        store.take_task('codex', request)
        following = store.add_todo('codex', request, 'AGI', 'Linked check', 'codex', 'Check it',
                                   follow_request=True, items=['point one'])
        row = store.release_task('codex', request, done=True, **evidence)
        receipt = store.task_receipt(row, request)
        self.assertEqual(receipt['warnings'],
                         [f"Completed with checklist rows still open: T{following['id']} "
                          f"({following['items'][0]['id']})"])
        self.assertEqual(receipt['reminders']['checklist'],
                         [{'todo_id': following['id'], 'owner': 'codex',
                           'items': [following['items'][0]['id']]}])
        # the idempotent repeat tells the same truth
        again = store.release_task('codex', request, done=True, **evidence)
        self.assertEqual(store.task_receipt(again, request)['warnings'], receipt['warnings'])
        # and once every row is closed, the same completion carries no warning
        done_row = store.finish_todo_item('codex', following['items'][0]['id'], 'Checked')
        store.complete_todo('codex', done_row['id'], done_row['revision'], 'Done')
        receipt = store.task_receipt(store.release_task('codex', request, done=True, **evidence), request)
        self.assertNotIn('warnings', receipt)
        self.assertEqual(receipt.get('reminders', {}).get('checklist', []), [])

    def test_a_done_receipt_without_a_checklist_carries_no_warning(self):
        evidence = dict(result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        request = self.user('please fix the brush')['id']
        store.take_task('codex', request)
        receipt = store.task_receipt(store.release_task('codex', request, done=True, **evidence), request)
        self.assertNotIn('warnings', receipt)
        self.assertNotIn('reminders', receipt)

    def test_request_reminders_list_the_asks_and_the_open_checklist(self):
        text = ("please make the layer list clearer. " + "also add a few brush presets i can pick from. " * 3
                + "hold a discussion about all of this. " + "and the saved layouts should be easy to find. " * 6)
        request = self.user(text)['id']
        short = self.user('please fix the brush')['id']
        store.take_task('codex', request)
        following = store.add_todo('codex', request, 'AGI', 'Linked check', 'codex', 'Check it',
                                   follow_request=True, items=['point one'])
        found = store.request_reminders(request)
        self.assertIn('hold a discussion about all of this.', found['asks'])
        self.assertEqual(found['checklist'], [{'todo_id': following['id'], 'owner': 'codex',
                                               'items': [following['items'][0]['id']]}])
        self.assertIn('hold a discussion about all of this.', store.reminder_text(request))
        self.assertIn(f"Open in T{following['id']} (codex)", store.reminder_text(request))
        self.assertEqual(store.request_reminders(short), {'asks': [], 'checklist': []})
        self.assertEqual(store.reminder_text(short), '')

        from agi import skills

        root = Path(self.directory.name) / "skill-fixtures"
        fixture = root / "claim-skill-fixture" / "SKILL.md"
        fixture.parent.mkdir(parents=True)
        fixture.write_text("First version", encoding="utf-8")
        with mock.patch.dict(os.environ, AGI_SKILLS_DIR=str(root)):
            _, receipt = skills.read("codex", "claim-skill-fixture")
            fixture.write_text("Second version", encoding="utf-8")
            store.release_task("codex", request, done=True, result=TASK_RESULT, check=TASK_CHECK,
                               skills="claim-skill-fixture")
            stale, = store.request_reminders(request)["stale_skills"]
            self.assertEqual(stale["read_sha256"], receipt["sha256"])
            self.assertIn("Skill changed after the recorded read · claim-skill-fixture", store.reminder_text(request))

    def test_to_dos_without_items_and_replay_keep_working(self):
        source = self.user('plain')
        plain = store.add_todo('claude', source['id'], 'AGI', 'Plain', 'claude', 'Do it')
        self.assertEqual((plain['items'], plain['open_items']), ([], []))
        row = self.make('a', 'b')
        row = store.finish_todo_item('claude', row['items'][0]['id'], 'ok')
        importlib.reload(store)
        self.assertEqual(store.get_todo(row['id']), row)
        self.assertEqual(store.complete_todo('claude', plain['id'], plain['revision'], 'Done')['result'], 'Done')


class DecisionTests(StoreFixture):
    def test_choice_codes_on_the_askers_previous_message_answer_the_open_question(self):
        from agi.ui.app import open_questions

        request = self.user("Please review the design.")
        previous = store.append_message("codex", "Here is the result of the last check.")
        asked = store.append_message("codex", "Choose the review format and timing.",
                                     decision_prompt={"project": "AGI", "choices": ["1a", "1b", "2a", "2b"]})
        item = store.add_todo("codex", request["id"], "AGI", "Set review format and timing", "codex",
                              "Which format and timing do you prefer?", next_actor="user", asked_id=asked["id"])
        answer = store.append_message("user", "1b\n2a", reply_to=previous["id"], request_id="b" * 32)
        self.assertEqual(answer["reply_to"], previous["id"])
        self.assertEqual(answer.get("decision_answer_to"), asked["id"])
        self.assertEqual(store.append_message("user", "1b\n2a", reply_to=previous["id"],
                                              request_id="b" * 32), answer)
        importlib.reload(store)
        row, = store.list_decisions()
        self.assertEqual([pick["choice"] for pick in row["selections"].values()], ["1b", "2a"])
        self.assertEqual({pick["answer_id"] for pick in row["selections"].values()}, {answer["id"]})
        self.assertEqual(open_questions([row]), [])
        self.assertEqual(store.read_tail(1)[0]["text"], answer["text"])
        cue, = store.dispatch_todo_answers()
        self.assertEqual((cue["todo_answer"]["id"], cue["todo_answer"]["answer"]), (item["id"], answer["id"]))

    def test_two_matching_questions_require_an_explicit_reply(self):
        first, second = self.ask(), self.ask()
        self.assertNotIn("decision_answer_to", self.user("1b"))
        self.assertTrue(all(not row["selections"] for row in store.list_decisions()))
        answer = store.append_message("user", "1b", reply_to=second["id"])
        rows = {row["question_id"]: row for row in store.list_decisions()}
        self.assertEqual(rows[first["id"]]["selections"], {})
        self.assertEqual(rows[second["id"]]["selections"]["1"]["answer_id"], answer["id"])
        self.assertNotIn("decision_answer_to", self.user("1a 2b"))
        store.remove_message(first["id"])
        self.assertEqual(store.list_decisions()[0]["selections"].keys(), {"1"})

    def test_implicit_answer_does_not_attach_to_an_old_question(self):
        clock = self.policy_clock()
        asked = self.ask()
        clock.return_value += 86400 + 1
        self.assertNotIn("decision_answer_to", self.user("1a"))
        answer = store.append_message("user", "1a", reply_to=asked["id"])
        self.assertEqual(store.list_decisions()[0]["selections"]["1"]["answer_id"], answer["id"])

    def test_implicit_answer_leaves_words_and_unrelated_replies_unassigned(self):
        previous = store.append_message("claude", "Here is the result of another check.")
        asked = self.ask()
        for answer in (self.user("1a because it reads better"),
                       self.user("1a 1b"), self.user("1a 4b"),
                       store.append_message("user", "1a", reply_to=previous["id"])):
            self.assertNotIn("decision_answer_to", answer)
        self.assertEqual(store.list_decisions()[0]["selections"], {})
        answer = self.user("1a")
        self.assertEqual(answer.get("decision_answer_to"), asked["id"])
        self.assertTrue(store.routing().addressed_to(answer, "codex"))
        self.assertNotIn("decision_answer_to", self.user("1b 2a"))
        self.assertEqual(store.list_decisions()[0]["selections"]["1"]["choice"], "1a")

    def test_decision_command_links_consulted_sources_and_can_retry(self):
        source = self.user("Use the existing project rule.")["id"]
        repo = Path(self.directory.name) / "project"
        repo.mkdir()
        (repo / "AGENTS.md").write_text("The rule.\n", encoding="utf-8")
        launcher = Path(store.__file__).resolve().parents[1] / "bin/agi"
        base = [str(launcher), "decision", "ask", "--as", "codex", "--project", "AGI",
                "--choice", "1a", "--choice", "1b", "--request-id", "a" * 32]
        environment = dict(os.environ, AGI_PROJECTS=json.dumps({"projects": [{"id": "AGI", "label": "AGI",
                                                                                 "repo": str(repo)}]}))
        question = "Which review timing?"
        rejected = subprocess.run([*base, "--consulted", "AGENTS.md:2", question], env=environment,
                                  text=True, capture_output=True)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("No text at AGENTS.md:2", rejected.stderr)
        self.assertEqual(store.last_id(), source)
        command = [*base, "--consulted", f"#{source}", "--consulted", "AGENTS.md:1", question]
        asked = json.loads(subprocess.check_output(command, env=environment, text=True))
        self.assertTrue(asked["text"].endswith(f"Consulted #{source} · [AGENTS.md:1]({repo}/AGENTS.md:1)"))
        (repo / "AGENTS.md").write_text("", encoding="utf-8")
        self.assertEqual(json.loads(subprocess.check_output(command, env=environment, text=True)), asked)

    def ask(self, request_id=None):
        prompt = {'project': 'AGI', 'choices': ['1a', '1b', '2a', '2b', '3a', '3b']}
        return store.append_message('codex', 'Choose the review, timing and record format.',
                                    decision_prompt=prompt, request_id=request_id)

    def test_question_tracking_has_a_fixed_first_day_and_survives_reopen(self):
        clock = self.policy_clock()
        self.ask()
        # A room with history but no activation marker yet.
        (store.DATA_DIR / "decision-start.json").unlink(missing_ok=True)
        clock.return_value += 86400 * 2
        second = self.ask()
        self.assertEqual([row["tracked"] for row in store.list_decisions()], [False, True])
        clock.return_value += 86400 * 3
        importlib.reload(store)
        old, current = store.list_decisions()
        self.assertFalse(old["tracked"])
        self.assertTrue(current["tracked"])
        self.assertEqual((current["revision"], current["asker"], current["closure"]),
                         (second["id"], "codex", None))

    def test_asker_can_cite_their_own_relay_without_filling_in_a_choice(self):
        before = store.append_message("codex", "Earlier discussion.")["id"]
        q = self.ask()["id"]
        other = store.append_message("claude", "Reported elsewhere.")["id"]
        another_question = self.ask()["id"]
        relay = store.append_message("codex", "They confirmed option 1a in the terminal.")["id"]

        def close(reference):
            return store.close_decision("codex", q, revision=q, reason="answered_elsewhere",
                                        reference_id=reference)

        for reference in (before, q, other, another_question):
            with self.subTest(reference=reference), self.assertRaises(ValueError):
                close(reference)
        result = close(relay)
        self.assertIn(f"#{relay} (relayed by codex)", store.read_tail(1)[0]["text"])
        importlib.reload(store)
        row = next(item for item in store.list_decisions() if item["question_id"] == q)
        self.assertEqual(row["closure"], result)
        self.assertEqual(row["selections"], {})

    def test_close_rechecks_actor_revision_and_user_evidence(self):
        from agi import history_view
        q = self.ask()["id"]
        partial = self.user(f"↪ #{q} 1a")["id"]
        review = self.user(f"↪ #{q} still thinking")["id"]
        evidence = self.user("We decided the other parts separately.")["id"]

        def close(actor, revision, reference):
            return store.close_decision(actor, q, revision=revision, reason="answered_elsewhere",
                                        reference_id=reference)

        for args in [("claude", review, evidence), ("codex", partial, evidence),
                     ("codex", review, None), ("codex", review, 999), ("user", review, q),
                     ("user", review, True)]:
            with self.subTest(args=args), self.assertRaises(ValueError):
                close(*args)
        result = close("codex", review, evidence)
        self.assertEqual(result, dict(id=store.last_id(), actor="codex", reason="answered_elsewhere",
                                      reference_id=evidence))
        result["actor"] = "bad"
        importlib.reload(store)
        row, = store.list_decisions()
        self.assertEqual(row["closure"]["actor"], "codex")
        self.assertEqual(row["selections"]["1"]["answer_id"], partial)
        self.assertEqual(row["review_answer_id"], review)
        self.assertEqual(row["revision"], row["closure"]["id"])
        self.assertFalse(any(item["kind"] == "decision" for item in history_view.catch_up(0)["waiting"]))
        with self.assertRaises(ValueError):
            close("user", row["revision"], evidence)
        store.remove_message(q)
        self.assertEqual(store.list_decisions(), [])

    def test_racing_user_reply_is_retained_and_closure_never_guesses_an_answer(self):
        q = self.ask()["id"]
        barrier = threading.Barrier(2)
        def withdraw():
            barrier.wait(timeout=5)
            try:
                return store.close_decision("codex", q, revision=q, reason="withdrawn")
            except ValueError:
                return None
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            result = pool.submit(withdraw)
            barrier.wait(timeout=5)
            reply = self.user(f"↪ #{q} 2b")["id"]
        row, = store.list_decisions()
        self.assertEqual(row["closure"], result.result())
        self.assertEqual(row["revision"], reply)
        self.assertEqual(set(row["selections"]), {"2"})
        self.assertEqual(row["selections"]["2"]["answer_id"], reply)

    def test_cli_withdrawal_and_failed_commit(self):
        q = self.ask()["id"]
        with mock.patch.object(store, "_commit_record", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                store.close_decision("codex", q, revision=q, reason="withdrawn")
        self.assertIsNone(store.list_decisions()[0]["closure"])
        launcher = Path(store.__file__).resolve().parents[1] / "bin/agi"
        receipt = json.loads(subprocess.check_output([str(launcher), "decision", "close", str(q),
                                                      "--as", "codex", "--revision", str(q), "--withdraw"]))
        self.assertEqual(receipt["reason"], "withdrawn")
        self.assertEqual(store.list_decisions()[0]["closure"], receipt)

    def test_concurrent_closures_commit_once(self):
        q = self.ask()["id"]
        barrier = threading.Barrier(2)
        def attempt(actor):
            barrier.wait(timeout=5)
            try:
                return store.close_decision(actor, q, revision=q, reason="withdrawn")
            except ValueError:
                return None
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(attempt, ("user", "codex")))
        winner, = [result for result in outcomes if result is not None]
        self.assertEqual(store.list_decisions()[0]["closure"], winner)
        self.assertEqual(store.last_id(), q + 1)

    def test_reopen_decision_preserves_selections_clears_review_and_matches_index_and_ui(self):
        # T29318: explicit reopen returns a clarified question to the user's open list without losing partial picks,
        # clears Watch's review finding, keeps journal replay and indexed reads equivalent, and does not duplicate
        # the linked to-do row in todo_status / todo_panel.
        from agi import history_view, journal_index, mcp_tools, watch
        from agi.ui import todo_status

        q = self.ask()["id"]
        linked = store.add_todo("codex", q, "AGI", "Pick options", "codex",
                                "Which options fit? 1a/1b, 2a/2b, 3a/3b", next_actor="user", asked_id=q)
        partial = self.user(f"↪ #{q} 1a")["id"]
        prose = self.user(f"↪ #{q} what does 2b mean?")["id"]
        row, = store.list_decisions()
        self.assertEqual(row["review_answer_id"], prose)
        self.assertEqual(row["selections"]["1"]["choice"], "1a")
        self.assertIn(f"review:{q}:{prose}", [p["key"] for p in watch.problems()])

        unrelated = store.append_message("codex", "Unrelated status update.")["id"]
        clarify = store.append_message("codex", f"↪ #{prose} 2b keeps the original edge.", reply_to=prose)["id"]

        # Refusals: wrong actor, stale revision, wrong review_answer_id, invalid/unrelated clarification
        with self.assertRaisesRegex(ValueError, "Only the agent who asked"):
            store.reopen_decision("claude", q, revision=row["revision"],
                                  review_answer_id=prose, clarification_id=clarify)
        with self.assertRaisesRegex(ValueError, "Reload the decision list"):
            store.reopen_decision("codex", q, revision=partial,
                                  review_answer_id=prose, clarification_id=clarify)
        with self.assertRaisesRegex(ValueError, "not waiting for review"):
            store.reopen_decision("codex", q, revision=row["revision"],
                                  review_answer_id=partial, clarification_id=clarify)
        with self.assertRaisesRegex(ValueError, "clarifying reply"):
            store.reopen_decision("codex", q, revision=row["revision"],
                                  review_answer_id=prose, clarification_id=prose)
        with self.assertRaisesRegex(ValueError, "clarifying reply"):
            store.reopen_decision("codex", q, revision=row["revision"],
                                  review_answer_id=prose, clarification_id=unrelated)

        # Force the indexed path (matching test_journal_index.py:29) and build the index before reopening
        with mock.patch.object(store, "_INDEX_BYTES", 0):
            self.assertEqual(store.list_decisions()[0]["review_answer_id"], prose)

            # Shared MCP path (chat_decision) reopens it cleanly
            tools = mcp_tools.BoundTools("codex")
            listed = tools.call("chat_decision", {"action": "list"})["decisions"]
            self.assertEqual(listed[0]["review_answer_id"], prose)
            receipt = tools.call("chat_decision", {
                "action": "reopen", "id": q, "revision": row["revision"],
                "review_answer_id": prose, "clarification_id": clarify,
            })
            self.assertEqual(receipt["clarification_id"], clarify)

            # Already-open refusal
            with self.assertRaisesRegex(ValueError, "not waiting for review"):
                store.reopen_decision("codex", q, revision=receipt["revision"],
                                      review_answer_id=prose, clarification_id=clarify)

            # Assert indexed read runs without falling back to _records(), matches replay and full rebuild
            with mock.patch.object(store, "_records", side_effect=AssertionError("unexpected journal fallback")):
                reopened_indexed, = store.list_decisions()
            self.assertIsNone(reopened_indexed["review_answer_id"])
            self.assertEqual(reopened_indexed["clarification_id"], clarify)
            self.assertEqual(reopened_indexed["selections"]["1"]["choice"], "1a")
            self.assertNotIn(f"review:{q}:{prose}", [p["key"] for p in watch.problems()])

            reopened_journal = dict(store._summary(store.read_messages())["decisions"][q], tracked=True)
            self.assertEqual(reopened_journal, reopened_indexed)
            store.Store(store.DATA_DIR).discard()
            with mock.patch.object(store, "_records", side_effect=AssertionError("unexpected journal fallback")):
                reopened_rebuilt, = store.list_decisions()
            self.assertEqual(reopened_rebuilt, reopened_indexed)

            # Returned to user's open list & linked T row resumes missing codes without duplicating
            catchup = history_view.catch_up(0)
            self.assertEqual([item["id"] for item in catchup["waiting"] if item["kind"] == "decision"], [q])
            self.assertEqual([item["id"] for item in catchup["waiting"] if item["kind"] == "todo"], [linked["id"]])
            choices = todo_status.open_choices(store.list_decisions(), lambda _qid: "Which options fit T999?")
            self.assertEqual(choices[999], ["2a", "2b", "3a", "3b"])

            # Incremental index update after reopen: bare reply matches within 24 h without fallback
            bare = self.user("2b 3a")["id"]
            with mock.patch.object(store, "_records", side_effect=AssertionError("unexpected journal fallback")):
                done_row, = store.list_decisions()
            self.assertEqual(done_row["selections"]["2"]["choice"], "2b")
            self.assertEqual(done_row["selections"]["3"]["choice"], "3a")
            self.assertEqual(done_row["selections"]["2"]["answer_id"], bare)
            self.assertEqual(done_row, dict(store._summary(store.read_messages())["decisions"][q], tracked=True))

            # Fully answered refusal
            with self.assertRaisesRegex(ValueError, "not waiting for review|answers for every point"):
                store.reopen_decision("codex", q, revision=done_row["revision"],
                                      review_answer_id=prose, clarification_id=clarify)

    def test_reopen_decision_rejects_pre_tracking_questions(self):
        # T29318: questions predating decision-start.json must be rejected so they cannot appear reopened while hidden
        clock = self.policy_clock()
        old_q = self.ask()["id"]
        prose = self.user(f"↪ #{old_q} what does 1a mean?")["id"]
        clarify = store.append_message("codex", f"↪ #{prose} 1a keeps defaults.", reply_to=prose)["id"]
        (store.DATA_DIR / "decision-start.json").unlink(missing_ok=True)
        clock.return_value += 86400 * 2
        self.ask()
        old_row = store.list_decisions()[0]
        self.assertFalse(old_row["tracked"])
        with self.assertRaisesRegex(ValueError, "Only tracked questions can be reopened"):
            store.reopen_decision("codex", old_q, revision=old_row["revision"],
                                  review_answer_id=prose, clarification_id=clarify)

    def test_reopen_decision_cli_refuses_new_answer_and_keeps_24h_bare_match_cutoff(self):
        # T29318: CLI reopen works; a new answer arriving before reopen causes a reload refusal;
        # reopening a question older than 24 h does not restore bare-code matching (direct reply still works).
        q = self.ask()["id"]
        prose = self.user(f"↪ #{q} explain 1a")["id"]
        row, = store.list_decisions()
        clarify = store.append_message("codex", f"↪ #{prose} 1a keeps defaults.", reply_to=prose)["id"]

        # New answer arrives before reopen -> stale revision refusal
        late = self.user(f"↪ #{q} 1a")["id"]
        with self.assertRaisesRegex(ValueError, "Reload the decision list"):
            store.reopen_decision("codex", q, revision=row["revision"],
                                  review_answer_id=prose, clarification_id=clarify)

        # Second prose reply on remaining points -> CLI reopen succeeds
        prose2 = self.user(f"↪ #{q} what about 2a?")["id"]
        row2, = store.list_decisions()
        clarify2 = store.append_message("codex", f"↪ #{prose2} 2a is simpler.", reply_to=prose2)["id"]
        launcher = Path(store.__file__).resolve().parents[1] / "bin/agi"
        receipt = json.loads(subprocess.check_output([
            str(launcher), "decision", "reopen", str(q), "--as", "codex",
            "--revision", str(row2["revision"]), "--review", str(prose2), "--clarified-in", str(clarify2),
        ]))
        self.assertEqual(receipt["clarification_id"], clarify2)
        self.assertEqual(store.list_decisions()[0]["selections"]["1"]["answer_id"], late)

        # Past 24 h cutoff: bare reply does not auto-match, direct reply does
        old_ts = time.time() - 2 * 86400
        with mock.patch.object(store, "_timestamp", side_effect=lambda m, default: old_ts if m["id"] == q else default):
            self.user("2a 3a")
            self.assertNotIn("2", store.list_decisions()[0]["selections"])
            self.user(f"↪ #{q} 2a 3a")
            self.assertEqual(store.list_decisions()[0]["selections"]["2"]["choice"], "2a")

    def test_direct_reply_records_selections_and_retains_original_qualification(self):
        question = self.ask()
        body = '1. a yes when the same task is shared.\n2. a\n3. a'
        answer = self.user(f'↪ #{question["id"]} {body}')
        importlib.reload(store)
        row, = store.list_decisions()
        self.assertEqual(row['question_id'], question['id'])
        self.assertEqual(row['selections'], {
            '1': {'choice': '1a', 'answer_id': answer['id'], 'qualified': True},
            '2': {'choice': '2a', 'answer_id': answer['id'], 'qualified': False},
            '3': {'choice': '3a', 'answer_id': answer['id'], 'qualified': False},
        })
        self.assertTrue(store.read_messages(answer['id'] - 1)[0]['text'].endswith(body))

    def test_mixed_reply_records_explicit_picks_and_links_the_complete_answer(self):
        question = self.ask()
        body = '1a for overnight reviews\n2a\n3a\n\nPlease include checklist items 3 and 4 in the notes.'
        message = f'↪ #{question["id"]} {body}'
        answer = self.user(message)
        importlib.reload(store)
        row, = store.list_decisions()
        self.assertEqual(row['selections'], {
            '1': {'choice': '1a', 'answer_id': answer['id'], 'qualified': True},
            '2': {'choice': '2a', 'answer_id': answer['id'], 'qualified': False},
            '3': {'choice': '3a', 'answer_id': answer['id'], 'qualified': False},
        })
        self.assertIsNone(row['review_answer_id'])
        self.assertEqual(store.read_messages(answer['id'] - 1)[0]['text'], message)

    def test_mixed_reply_accepts_old_choice_formats_and_ignores_unrelated_notes(self):
        question = self.ask()
        body = '1. a for overnight reviews\n2b, 3a\n\n3d printing belongs in a separate note on page 2.'
        self.user(f'↪ #{question["id"]} {body}')
        row, = store.list_decisions()
        self.assertEqual([pick['choice'] for pick in row['selections'].values()], ['1a', '2b', '3a'])
        self.assertIsNone(row['review_answer_id'])

    def test_mixed_reply_with_uncertainty_or_conflict_keeps_previous_picks(self):
        question = self.ask()
        reply = f'↪ #{question["id"]} '
        self.user(reply + '1a 2b')
        previous = store.list_decisions()[0]['selections']
        for body in (
            '1b for overnight reviews\n1a\nPlease update the notes.',
            '1b maybe\n3a\nPlease update the notes.',
            '1b (I think)\n3a\nPlease update the notes.',
            '1b, or 1a\n3a\nPlease update the notes.',
            '1b\n3a\nor b',
            '1b for overnight reviews\n3a\nI might take 1a instead.',
            '1b for overnight reviews\nPlease update the notes.\n3a',
            'The example uses 1b.\n3a',
        ):
            with self.subTest(body=body):
                answer = self.user(reply + body)
                row, = store.list_decisions()
                self.assertEqual(row['review_answer_id'], answer['id'])
                self.assertEqual(row['selections'], previous)

    def test_ambiguity_cannot_replace_a_prior_pick(self):
        question = self.ask()
        reply = f'↪ #{question["id"]} '
        store.append_message('claude', reply + '1b')
        self.assertEqual(store.list_decisions()[0]['selections'], {})
        first = self.user(reply + '1a 2b')
        uncertain = self.user(reply + '1. a or b')
        row, = store.list_decisions()
        self.assertEqual(row['review_answer_id'], uncertain['id'])
        self.assertEqual(row['selections']['1']['answer_id'], first['id'])
        corrected = self.user(reply + '1b')
        row, = store.list_decisions()
        self.assertIsNone(row['review_answer_id'])
        self.assertEqual(row['selections']['1']['answer_id'], corrected['id'])
        self.assertEqual(row['selections']['2']['choice'], '2b')

    def test_marked_prompt_shares_posting_policy_and_request_receipt(self):
        request_id = 'f' * 32
        question = self.ask(request_id)
        store.set_policy('paused')
        self.assertEqual(self.ask(request_id), question)
        with self.assertRaisesRegex(ValueError, 'different message content'):
            store.append_message('codex', question['text'], request_id=request_id)
        with self.assertRaises(store.GuardBlocked):
            self.ask()
        self.assertEqual(len(store.list_decisions()), 1)


class StoreTests(StoreFixture):
    def test_helper_links_accumulate_and_a_done_names_the_open_ones(self):
        # A second link used to hide the first, and a completion cleared them silently
        request = self.user('please check the settings and the backups')['id']
        store.take_task('codex', request)
        mine = store.add_todo('claude', request, 'AGI', 'Link one', 'claude', 'Check settings')
        store.join_task('claude', request, todo_id=mine['id'])
        later = store.add_todo('claude', request, 'AGI', 'Link two', 'claude', 'Check backups')
        store.leave_task('claude', request)
        store.join_task('claude', request, todo_id=later['id'])
        row, = [task for task in store.list_tasks() if task["id"] == request]
        self.assertEqual(row["helpers"], ["claude"])
        self.assertEqual(row["helper_todos"], {"claude": sorted([mine['id'], later['id']])},
                         "both links survive a rejoin and a leave")
        with self.assertRaisesRegex(ValueError, "open helper to-dos"):
            store.release_task('codex', request, done=True, result=TASK_RESULT, check=TASK_CHECK,
                               skills=TASK_SKILLS)
        self.assertEqual(store.list_tasks()[0]["state"], "claimed", "the refusal leaves the claim intact")
        with self.assertRaisesRegex(ValueError, f"T{mine['id']}"):
            store.release_task('codex', request, done=True, result=TASK_RESULT, check=TASK_CHECK,
                               skills=TASK_SKILLS, follow_ups=[later['id']])
        done = store.release_task('codex', request, done=True, result=TASK_RESULT, check=TASK_CHECK,
                                  skills=TASK_SKILLS, follow_ups=[mine['id'], later['id']])
        self.assertTrue(done.get("done"))
        again = store.release_task('codex', request, done=True, result=TASK_RESULT, check=TASK_CHECK,
                                   skills=TASK_SKILLS, follow_ups=[mine['id'], later['id']])
        self.assertEqual(again["id"], done["id"], "the accepted completion stays idempotent")

    def test_a_link_added_between_the_warning_and_the_acceptance_rewarns(self):
        request = self.user('please check both ends')['id']
        store.take_task('codex', request)
        first = store.add_todo('claude', request, 'AGI', 'Link one', 'claude', 'Check one')
        store.join_task('claude', request, todo_id=first['id'])
        with self.assertRaisesRegex(ValueError, "open helper to-dos"):
            store.release_task('codex', request, done=True, result=TASK_RESULT, check=TASK_CHECK,
                               skills=TASK_SKILLS)
        second = store.add_todo('claude', request, 'AGI', 'Link two', 'claude', 'Check two')
        store.join_task('claude', request, todo_id=second['id'])   # a new link arrives before the retry
        with self.assertRaisesRegex(ValueError, f"T{second['id']}"):
            store.release_task('codex', request, done=True, result=TASK_RESULT, check=TASK_CHECK,
                               skills=TASK_SKILLS, follow_ups=[first['id']])
        done = store.release_task('codex', request, done=True, result=TASK_RESULT, check=TASK_CHECK,
                                  skills=TASK_SKILLS, follow_ups=[first['id'], second['id']])
        self.assertTrue(done.get("done"))

    def test_helper_retry_and_departure_keep_the_record_of_work(self):
        from agi.mcp_tools import BoundTools
        request = self.user()['id']
        store.take_task('codex', request)
        ids = [store.add_todo('claude', request, 'AGI', title, 'claude', 'Check it')['id']
               for title in ('First', 'Second')]
        first, second = [store.join_task('claude', request, todo_id=i) for i in ids]
        self.assertEqual(store.join_task('claude', request, todo_id=ids[0]), first)
        self.assertEqual(store.join_task('claude', request), second)
        self.assertEqual(store.last_id(), second['id'])
        store.leave_task('claude', request)
        row, = store.list_tasks()
        self.assertEqual(row['helpers'], [])
        self.assertEqual(row['helper_todos'], {'claude': ids})
        tools = BoundTools('codex')
        evidence = dict(id=request, result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        for action in ('take', 'doing', 'release'):
            with self.assertRaisesRegex(ValueError, 'Follow-ups'):
                tools.call('chat_task', dict(action=action, id=request, follow_ups=ids))
        for wrong in ([], ids + [9999], [True], 'invalid'):
            with self.assertRaises(ValueError):
                tools.call('chat_task', dict(evidence, action='done', follow_ups=wrong))
        tools.call('chat_task', dict(evidence, action='done', follow_ups=ids))
        self.assertEqual(store.list_tasks()[0]['helper_todos'], {})
        self.assertEqual(sorted(t['id'] for t in store.list_todos()), ids)

    def test_plain_completion_without_links(self):
        request = self.user('plain completion')['id']
        store.take_task('codex', request)
        done = store.release_task('codex', request, done=True, result=TASK_RESULT, check=TASK_CHECK,
                                  skills=TASK_SKILLS)
        self.assertTrue(done.get("done"))
        row, = [task for task in store.list_tasks() if task["id"] == request]
        self.assertEqual(row["helper_todos"], {}, "links clear with the roles on completion")

    def test_only_one_claimed_primary_answer_lands_and_peers_can_correct_it(self):
        source = self.user("How did the two checks go?")
        target = source["id"]
        store.take_task("codex", target)
        with self.assertRaisesRegex(store.ClaimConflict, "held by codex"):
            store.append_message("claude", "My status report", primary_answer=target)

        def post(request_id):
            try:
                return store.append_message("codex", "Both checks passed", primary_answer=target,
                                            request_id=request_id)
            except store.ClaimConflict:
                return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(post, ["a" * 32, "b" * 32])
        answer, = [reply for reply in (first, second) if reply is not None]
        self.assertEqual((answer["reply_to"], answer["primary_answer"]), (target, target))
        # a peer's correction goes to the owner's answer, not into the request (#25215)
        with self.assertRaisesRegex(store.ClaimConflict, f"is codex's request. To add something, reply to codex's answer #{answer['id']}"):
            store.append_message("claude", f"↪ #{target} One check used a fixture.")
        correction = store.append_message("claude", f"↪ #{answer['id']} One check used a fixture.")
        self.assertEqual(correction["reply_to"], answer["id"])
        self.assertNotIn("primary_answer", correction)
        store.release_task("codex", target, result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS,
                           handoff_to="claude")
        store.take_task("claude", target)
        self.assertEqual(post(answer["request_id"]), answer)
        with self.assertRaisesRegex(store.ClaimConflict, "already has a primary answer"):
            store.append_message("claude", "A second combined report", primary_answer=target)

    def test_guard_four_and_once_per_episode(self):
        store.set_policy('wait')
        self.user()
        for index in range(4):
            store.append_message(store.AGENTS[index % 2], str(index))
        for _ in range(3):
            with self.assertRaises(store.GuardBlocked):
                store.append_message('codex', 'blocked')
        notices = [m for m in store.read_messages() if m['text'].startswith(store._GUARD_NOTICE)]
        self.assertEqual(len(notices), 1)
        self.assertTrue(store.guard_status()['blocked'])
        self.user('reset')
        self.assertEqual(store.guard_status()['agent_streak'], 0)

    def test_cached_log_shares_common_schema_strings_across_records(self):
        first = self.user("First fixture text")
        second = self.user("Second fixture text")
        rows = store.read_messages()
        self.assertEqual(rows, [first, second])
        first_keys = {key: key for key in rows[0]}
        for key in rows[1]:
            self.assertIs(key, first_keys[key])
        for key in ("sender", "kind"):
            self.assertIs(rows[0][key], rows[1][key])

    def test_cache_unchanged_and_independent_results(self):
        msg = self.user()
        with mock.patch.object(store, '_read_file', wraps=store._read_file) as read:
            result = store.read_messages()
            result[0]['text'] = 'changed outside'
            store.read_messages()
            self.assertEqual(read.call_count, 1)
        self.assertEqual(store.read_messages()[0], msg)

    def test_append_reads_only_new_bytes(self):
        self.user()
        store.read_messages()
        self.user('next')
        with mock.patch.object(store, '_read_file', wraps=store._read_file) as read:
            self.assertEqual(len(store.read_messages()), 2)
            self.assertGreater(read.call_args.args[2], 0)

    def test_same_size_edits_in_one_filesystem_tick(self):
        self.user("aaaa")
        path = next(store.CHAT_DIR.glob("*.jsonl"))
        stamp = path.stat()
        stat = Path.stat

        def same_tick(file, *args, **kwargs):
            return stamp if file == path else stat(file, *args, **kwargs)

        with mock.patch.object(Path, "stat", same_tick), mock.patch.object(
                store.time, "time_ns", return_value=stamp.st_ctime_ns) as clock:
            self.assertEqual(store.read_messages()[0]["text"], "aaaa")
            path.write_text(path.read_text().replace("aaaa", "bbbb"))
            self.assertEqual(store.read_messages()[0]["text"], "bbbb")
            path.write_text(path.read_text().replace("bbbb", "cccc"))
            clock.return_value += 3_000_000_000
            self.assertEqual(store.read_messages()[0]["text"], "cccc")

    def test_replacement_truncation_same_size_and_removal(self):
        self.user('aaaa')
        old = store.read_messages()[0]
        path = next(store.CHAT_DIR.glob('*.jsonl'))
        text = path.read_text().replace('aaaa', 'bbbb')
        path.write_text(text)
        self.assertEqual(store.read_messages()[0]['text'], 'bbbb')
        replacement = path.with_suffix('.new')
        replacement.write_text(text.replace('bbbb', 'cccc'))
        replacement.replace(path)
        self.assertEqual(store.read_messages()[0]['text'], 'cccc')
        path.write_text('')
        self.assertEqual(store.last_id(), 0)
        path.unlink()
        self.assertEqual(store.read_messages(), [])

    def test_partial_tail_recovery(self):
        msg = self.user()
        path = next(store.CHAT_DIR.glob('*.jsonl'))
        with path.open('ab') as f:
            f.write(b'{"id":999')
        self.assertEqual(store.read_messages(), [msg])
        self.user('after recovery')
        self.assertEqual(len(store.read_messages()), 2)
        partials = list((store.DATA_DIR/'recovery').glob('*.partial'))
        self.assertEqual(partials[0].read_bytes(), b'{"id":999')

    def test_completed_partial_line_becomes_visible(self):
        self.user()
        path = next(store.CHAT_DIR.glob('*.jsonl'))
        m = {'id':2, 'ts':'2026-11-16', 'sender':'user', 'kind':'msg', 'text':'next'}
        data = json.dumps(m).encode()
        with path.open('ab') as f:f.write(data[:10])
        self.assertEqual(store.last_id(),1)
        with path.open('ab') as f:f.write(data[10:]+b'\n')
        self.assertEqual(store.last_id(),2)

    def test_duplicate_and_invalid_committed_record_rejected(self):
        self.user()
        path = next(store.CHAT_DIR.glob('*.jsonl'))
        with path.open('ab') as f:f.write(path.read_bytes())
        with self.assertRaisesRegex(ValueError,'duplicate'):store.read_messages()
        path.write_bytes(b'not json\n')
        with self.assertRaisesRegex(ValueError,'Invalid log'):store.read_messages()

    def test_ack_bounds_and_monotonicity(self):
        first=self.user()['id'];second=self.user()['id']
        store.set_ack('codex',second)
        with self.assertRaises(ValueError):store.set_ack('codex',first)
        with self.assertRaises(ValueError):store.set_ack('codex',second+1)
        self.assertEqual(store.get_ack('codex'),second)

    def test_concurrent_process_writers(self):
        code = 'from agi import membership, store; [store.append_message("user", str(i)) for i in range(15)]'
        env=dict(os.environ, PYTHONPATH=str(Path(store.__file__).resolve().parents[1]))
        processes=[subprocess.Popen([sys.executable,'-c',code],env=env,stdout=subprocess.DEVNULL) for _ in range(4)]
        for process in processes:self.assertEqual(process.wait(timeout=20),0)
        ids=[m['id'] for m in store.read_messages()]
        self.assertEqual(ids,list(range(1,61)))

    def test_task_race_and_assignment(self):
        task=self.user('shared request')['id']
        def take(agent):
            try:store.take_task(agent, task, doing=f"{agent} checks the request");return True
            except store.ClaimConflict:return False
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            wins=list(pool.map(take,store.AGENTS))
        self.assertEqual(sum(wins),1)
        targeted=self.user('@CoDeX only')['id']
        with self.assertRaises(store.ClaimConflict):store.take_task('claude',targeted)
        store.take_task('codex',targeted)

    def test_current_task_action_follows_its_owner(self):
        task = self.user("Rename the GitHub repositories")["id"]
        claim = store.take_task("claude", task, doing="Checking the repository names")
        self.assertEqual(claim["doing"], "Checking the repository names")
        self.assertEqual(store.list_tasks()[0]["doing"], claim["doing"])
        with self.assertRaises(store.ClaimConflict):
            store.set_task_doing("codex", task, "Starting the rename")
        with self.assertRaises(ValueError):
            store.set_task_doing("claude", task, "One line\nAnother line")

        updated = store.set_task_doing("claude", task, "Renaming the GitHub repositories")
        row = store.list_tasks()[0]
        self.assertEqual(row["doing"], updated["doing"])
        self.assertEqual((row["event_id"], row["event_ts"]), (claim["id"], claim["ts"]))
        self.assertEqual(store.set_task_doing("claude", task, updated["doing"])["id"], updated["id"])
        self.assertEqual(store.take_task("claude", task)["doing"], updated["doing"])
        store.release_task("claude", task, handoff_to="codex", result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        self.assertNotIn("doing", store.list_tasks()[0])
        store.take_task("codex", task, doing="Checking the links")
        store.release_task("codex", task, done=True, result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        self.assertNotIn("doing", store.list_tasks()[0])

    def test_task_handoff_stays_open_and_completion_closes_it(self):
        request = self.user("repair this")
        task = request["id"]
        store.take_task("codex", task)
        release = store.release_task("codex", task, result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        self.assertEqual(store.list_tasks()[0]["state"], "released")
        self.assertIsNone(store.list_tasks()[0]["owner"])
        self.assertNotIn("note", store.list_tasks()[0])
        self.assertNotIn("done", release)
        store.take_task("claude", task)
        with self.assertRaises(store.ClaimConflict):
            store.release_task("codex", task, done=True, result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        completion = store.release_task("claude", task, done=True, result="fixed in abc123", check=TASK_CHECK, skills=TASK_SKILLS)
        self.assertEqual(completion["kind"], "release")
        self.assertTrue(completion["done"])
        self.assertEqual(store.list_tasks(), [{
            "id": task, "name": None, "text": request["text"], "ts": request["ts"], "state": "done",
            "owner": "claude", "result": "fixed in abc123", "event_id": completion["id"],
            "event_ts": completion["ts"],                # when it ended, for /tasks' ages
            "helpers": [], "helper_todos": {},
            "check": TASK_CHECK, "skills": TASK_SKILLS,
        }])
        self.assertEqual(store.active_claims(), {})
        self.assertEqual(store.release_task("claude", task, done=True, result="fixed in abc123", check=TASK_CHECK, skills=TASK_SKILLS), completion)
        self.assertEqual(store.last_id(), completion["id"])
        with self.assertRaises(store.ClaimConflict):
            store.release_task("claude", task, done=True, result="different", check=TASK_CHECK, skills=TASK_SKILLS)
        with self.assertRaises(store.ClaimConflict):
            store.take_task("codex", task)

    def test_reply_claim_is_reserved_for_its_author(self):
        question = store.append_message('codex', 'Which version?')['id']
        task = self.user(f'↪ #{question} Use the current version.')['id']
        with self.assertRaisesRegex(store.ClaimConflict, 'addressed to codex.*helper'):
            store.take_task('claude', task)
        store.take_task('codex', task)
        store.join_task('claude', task)
        self.assertEqual(store.list_tasks()[0]['helpers'], ['claude'])

    def test_reply_claim_includes_explicit_mentions_and_allows_replies_to_a_remote_agent(self):
        # a reply to an agent on another computer with no task tools (admin, since T26616) is open to all
        from agi import ssh_agents
        from tests.test_ssh_agents import KEY
        ssh_agents.register("admin", KEY, scope="cited")
        store._refresh_agents()
        question = store.append_message('codex', 'Ready for review?')['id']
        admin = store.append_message('admin', 'Another question')['id']
        for source, body in ((question, '@claude let us review.'), (question, '@all review.'),
                             (admin, 'Please review.')):
            with self.subTest(source=source, body=body):
                task = self.user(f'↪ #{source} {body}')['id']
                store.take_task('codex', task)
                store.release_task('codex', task, result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
                store.take_task('claude', task)
        task = self.user(f'↪ #{admin} @codex please review.')['id']
        with self.assertRaisesRegex(store.ClaimConflict, 'addressed to codex'):
            store.take_task('claude', task)

    def test_named_handoff_reserves_a_reply_for_the_incoming_driver(self):
        question = store.append_message('claude', 'Ready?')['id']
        task = self.user(f'↪ #{question} Proceed.')['id']
        store.take_task('claude', task)
        with self.assertRaises(store.ClaimConflict):
            store.release_task('codex', task, handoff_to='claude', result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        with self.assertRaises(ValueError):
            store.release_task('claude', task, done=True, handoff_to='codex', result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        receipt = store.release_task('claude', task, handoff_to='codex', note='Check the candidate.', result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        self.assertEqual(store.release_task('claude', task, handoff_to='codex', note='Check the candidate.', result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS), receipt)
        importlib.reload(store)
        self.assertEqual(store.list_tasks()[0]['handoff_to'], 'codex')
        with self.assertRaisesRegex(store.ClaimConflict, 'addressed to codex'):
            store.take_task('claude', task)
        store.take_task('codex', task)
        self.assertEqual(store.list_tasks()[0]['owner'], 'codex')
        self.assertNotIn('handoff_to', store.list_tasks()[0])

    def test_deferred_task_closes_when_its_last_selected_todo_finishes(self):
        task = self.user('Review and test the release.')['id']
        store.take_task('codex', task)
        review = store.add_todo('codex', task, 'AGI', 'Review', 'codex', 'Review the release.')
        proof = store.add_todo('claude', task, 'AGI', 'Test', 'claude', 'Run the candidate.')
        separate = store.add_todo('codex', task, 'AGI', 'Follow-up', 'codex', 'Compare later versions.')
        store.set_next_todo('claude', proof['id'])
        store.join_task('claude', task, todo_id=proof['id'])
        self.assertEqual(store.list_tasks()[0]['state'], 'claimed')
        selected = [proof['id'], review['id']]
        release = store.defer_task('codex', task, selected, result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        self.assertEqual(store.defer_task('codex', task, list(reversed(selected)), result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS), release)
        self.assertEqual(store.active_claims(), {})
        row, = store.list_tasks()
        self.assertEqual((row['state'], row['deferred_todos']), ('released', sorted(selected)))
        store.complete_todo('codex', review['id'], review['revision'], 'Review passed.')
        self.assertEqual(store.list_tasks()[0]['state'], 'released')
        finished = store.complete_todo('claude', proof['id'], proof['revision'], 'Candidate passed.')
        importlib.reload(store)
        row, = store.list_tasks()
        self.assertEqual((row['state'], row['owner'], row['result']), ('done', 'codex', 'Candidate passed.'))
        self.assertEqual(row['event_id'], finished['revision'])
        self.assertEqual(row['helpers'], [])
        self.assertEqual(store.list_todos(), [separate])
        self.assertFalse(next(item for item in store.list_todos(include_done=True) if item['id'] == proof['id'])['is_next'])
        with self.assertRaisesRegex(store.ClaimConflict, 'was completed'):
            store.take_task('claude', task)

    def test_deferred_completion_does_not_close_a_resumed_claim(self):
        task = self.user()['id']
        store.take_task('codex', task)
        item = store.add_todo('codex', task, 'AGI', 'Remaining', 'codex', 'Check the output.')
        store.defer_task('codex', task, [item['id']], result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        store.take_task('codex', task)
        store.complete_todo('codex', item['id'], item['revision'], 'Check passed.')
        self.assertEqual(store.list_tasks()[0]['state'], 'claimed')
        self.assertEqual(store.active_claims(), {f'task:{task}': 'codex'})

    def test_invalid_deferral_keeps_the_current_claim(self):
        task = self.user()['id']
        store.take_task('codex', task)
        item = store.add_todo('codex', task, 'AGI', 'Remaining', 'codex', 'Check the output.')
        with self.assertRaises(store.ClaimConflict):
            store.defer_task('claude', task, [item['id']], result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        for numbers in ([], [item['id'], item['id']], [99999]):
            with self.subTest(numbers=numbers), self.assertRaises(ValueError):
                store.defer_task('codex', task, numbers, result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        store.complete_todo('codex', item['id'], item['revision'], 'Check passed.')
        with self.assertRaisesRegex(ValueError, 'No open to-do'):
            store.defer_task('codex', task, [item['id']], result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        self.assertEqual(store.active_claims(), {f'task:{task}': 'codex'})

    def test_helper_keeps_one_driver_and_can_link_owned_work(self):
        task = self.user("Split the store and screen")['id']
        store.take_task('claude', task)
        before = store.guard_status()
        item = store.add_todo('codex', task, 'AGI', 'Store', 'codex', 'Implement the store.')
        event = store.join_task('codex', task, todo_id=item['id'])
        self.assertEqual(store.join_task('codex', task), event)
        self.assertEqual(store.active_claims(), {f'task:{task}': 'claude'})
        self.assertEqual(store.guard_status()['agent_streak'], before['agent_streak'])
        with self.assertRaises(store.ClaimConflict):
            store.release_task('codex', task, done=True, result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        store.complete_todo('codex', item['id'], item['revision'], 'Store tested.')
        importlib.reload(store)
        row, = store.list_tasks()
        self.assertEqual(row['owner'], 'claude')
        self.assertEqual(row['helpers'], ['codex'])
        self.assertEqual(row['helper_todos'], {'codex': [item['id']]})
        store.leave_task('codex', task)
        self.assertIsNone(store.leave_task('codex', task))
        self.assertEqual(store.list_tasks()[0]['helpers'], [])
        self.assertEqual(store.active_claims(), {f'task:{task}': 'claude'})

    def test_helper_survives_handoff_and_drops_when_promoted_or_closed(self):
        task = self.user()['id']
        with self.assertRaisesRegex(store.ClaimConflict, 'no current driver'):
            store.join_task('codex', task)
        store.take_task('claude', task)
        with self.assertRaisesRegex(store.ClaimConflict, 'already drives'):
            store.join_task('claude', task)
        store.join_task('codex', task)
        store.release_task('claude', task, note='Codex will take over.', result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        self.assertEqual(store.list_tasks()[0]['helpers'], ['codex'])
        store.take_task('codex', task)
        self.assertEqual(store.list_tasks()[0]['helpers'], [])
        store.join_task('claude', task)
        store.release_task('codex', task, done=True, result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        self.assertEqual(store.list_tasks()[0]['helpers'], [])

    def test_helper_rejects_unrelated_or_other_owner_todo(self):
        task = self.user()['id']
        other_task = self.user('Another request')['id']
        store.take_task('claude', task)
        other_owner = store.add_todo('claude', task, 'AGI', 'Screen', 'claude', 'Build the screen.')
        other_source = store.add_todo('codex', other_task, 'AGI', 'Other', 'codex', 'Try another command.')
        for item in (other_owner, other_source):
            with self.assertRaisesRegex(ValueError, 'open to-do you own'):
                store.join_task('codex', task, todo_id=item['id'])
        self.assertEqual(store.list_tasks()[0]['helpers'], [])

    def test_helper_join_racing_completion_cannot_leave_a_role(self):
        task = self.user()['id']
        store.take_task('claude', task)
        start = threading.Barrier(2)

        def join():
            start.wait(timeout=5)
            try:
                store.join_task('codex', task)
            except store.ClaimConflict:
                pass  # completion can win the lock first

        def complete():
            start.wait(timeout=5)
            store.release_task('claude', task, done=True, result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(action) for action in (join, complete)]
            for future in futures:
                future.result(timeout=10)
        row, = store.list_tasks()
        self.assertEqual((row['state'], row['helpers']), ('done', []))

    def test_completion_metadata_is_only_valid_on_agent_task_releases(self):
        completion = dict(self.user(), sender="codex", text="task:1", kind="release", done=True)
        self.assertEqual(store._parse_record(json.dumps(completion), "fixture"), completion)
        for invalid in (dict(sender="user"), dict(kind="msg"), dict(text="README.md"),
                        dict(text="task:0"), dict(done=False), dict(result=" ")):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "Invalid log record"):
                store._parse_record(json.dumps(dict(completion, **invalid)), "fixture")

    def test_handoff_note_round_trips_and_stays_distinct_from_completion(self):
        request = self.user("finish the verification")
        task = request["id"]
        store.take_task("codex", task)
        cli = Path(__file__).resolve().parents[1] / "bin" / "agi"
        result = subprocess.run(
            [str(cli), "release-task", "--as", "codex", str(task), "--result", TASK_RESULT,
             "--check", TASK_CHECK, "--skills", TASK_SKILLS, "--note",
             "Windows rehearsal remains; run the installed candidate next."],
            check=True, capture_output=True, text=True, env=os.environ.copy())
        release = json.loads(result.stdout)
        self.assertEqual(release["note"], "Windows rehearsal remains; run the installed candidate next.")
        row = store.list_tasks()[0]
        self.assertEqual(row["state"], "released")
        self.assertEqual(row["note"], release["note"])
        self.assertEqual((row["result"], row["check"], row["skills"]), (TASK_RESULT, TASK_CHECK, TASK_SKILLS))
        self.assertEqual(store.release_task("codex", task, note=release["note"], result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS), release)

        store.take_task("claude", task)
        completion = store.release_task("claude", task, done=True, result="verified on candidate", check=TASK_CHECK, skills=TASK_SKILLS)
        row = store.list_tasks()[0]
        self.assertEqual(row["state"], "done")
        self.assertEqual(row["result"], "verified on candidate")
        self.assertNotIn("note", row)
        self.assertNotIn("note", completion)

    def test_a_task_closes_with_a_result_alone(self):
        # how it was checked and which skills guided it are a team's own rules, not AGI's (#26613)
        request = self.user("tidy the readme")
        store.take_task("codex", request["id"])
        cli = Path(__file__).resolve().parents[1] / "bin" / "agi"
        released = json.loads(subprocess.run([str(cli), "release-task", "--as", "codex", str(request["id"]),
                                              "--result", "half tidied"], check=True, capture_output=True,
                                             text=True, env=os.environ.copy()).stdout)
        self.assertNotIn("check", released)
        self.assertNotIn("skills", released)
        store.take_task("claude", request["id"])
        done = store.release_task("claude", request["id"], done=True, result="tidied", skills="write-project-docs")
        self.assertEqual((done["result"], done.get("check"), done["skills"]), ("tidied", None, "write-project-docs"))
        row = store.list_tasks()[0]
        self.assertEqual((row["state"], row["result"]), ("done", "tidied"))
        self.assertEqual(store.read_messages(done["id"] - 1)[-1]["id"], done["id"], "the record reads back")
        with self.assertRaisesRegex(ValueError, "requires result"):
            store.release_task("claude", self.user("another")["id"], result=" ")

    def test_check_or_skills_alone_reach_the_task_list_and_a_retry_returns_the_same_record(self):
        # Codex, #26645: the task list copied check and skills as a pair
        for given in (dict(check="test_x passes"), dict(skills="review-code-change")):
            with self.subTest(given=given):
                request = self.user("one more thing")
                store.take_task("codex", request["id"])
                done = store.release_task("codex", request["id"], done=True, result="did it", **given)
                row = next(task for task in store.list_tasks() if task["id"] == request["id"])
                self.assertEqual(row["state"], "done")
                for name in ("check", "skills"):
                    self.assertEqual(row.get(name), given.get(name))
                again = store.release_task("codex", request["id"], done=True, result="did it", **given)
                self.assertEqual(again, done, "an identical retry returns the committed record")

    def test_handoff_note_requires_the_owner_and_valid_release_record(self):
        request = self.user("handoff")
        task = request["id"]
        store.take_task("codex", task)
        with self.assertRaises(store.ClaimConflict):
            store.release_task("claude", task, note="continue", result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        with self.assertRaisesRegex(ValueError, "cannot accompany completion"):
            store.release_task("codex", task, done=True, result="finished", note="continue", check=TASK_CHECK, skills=TASK_SKILLS)
        with self.assertRaisesRegex(ValueError, "at most"):
            store.release_task("codex", task, note="あ" * (store.MAX_HANDOFF_NOTE_CHARS + 1), result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        release = dict(self.user(), sender="codex", text=f"task:{task}", kind="release", note="continue")
        self.assertEqual(store._parse_record(json.dumps(release), "fixture"), release)
        for invalid in (dict(sender="user"), dict(text="README.md"), dict(note=" "), dict(done=True)):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "Invalid log record"):
                store._parse_record(json.dumps(dict(release, **invalid)), "fixture")

    def test_task_releases_allow_handoffs_while_agent_messages_are_paused(self):
        first = self.user("one task")["id"]
        second = self.user("another task")["id"]
        store.take_task("codex", first)
        store.take_task("claude", second)
        store.set_policy("paused")
        self.assertEqual(store.release_task("codex", first, result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)["kind"], "release")
        self.assertEqual(store.release_task("claude", second, note="Try later", result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)["note"], "Try later")
        self.assertTrue(store.guard_status()["blocked"])
        self.assertEqual(store.active_claims(), {})
    def test_task_reminder_reschedule_cancel_and_done_suppression(self):
        request = self.user("verify the next build")
        task_id = request["id"]
        store.take_task("codex", task_id)
        now = time.time()
        first = store.schedule_reminder("user", task_id, now + 20, "check the build")
        moved = store.schedule_reminder("codex", task_id, now + 40, "check the build")
        self.assertEqual(moved["id"], first["id"])
        self.assertEqual(store.next_reminder_deadline(now=now), now + 40)
        self.assertEqual(store.dispatch_due_reminders(now=now + 21), [])
        cancelled = store.cancel_reminder("user", task_id)
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertIsNone(store.next_reminder_deadline(now=now + 41))
        self.assertEqual(store.dispatch_due_reminders(now=now + 41), [])

        second = store.schedule_reminder("user", task_id, now + 50)
        self.assertNotEqual(second["id"], first["id"])
        store.release_task("codex", task_id, done=True, result="verified", check=TASK_CHECK, skills=TASK_SKILLS)
        self.assertIsNone(store.next_reminder_deadline(now=now + 51))
        self.assertEqual(store.dispatch_due_reminders(now=now + 51), [])
        self.assertEqual(store.cancel_reminder("user", task_id, second["id"])["state"], "suppressed")

    def test_due_task_reminder_catches_up_once_after_partial_tail_and_restart(self):
        request = self.user("do the scheduled check")
        task_id = request["id"]
        store.take_task("codex", task_id)
        now = time.time()
        reminder = store.schedule_reminder("user", task_id, now - 10)
        path = next(store.CHAT_DIR.glob("*.jsonl"))
        with path.open("ab") as stream:
            stream.write(b'{"id":999,"sender":"system"')

        write_record = store._write_record
        def fail_after_durable_delivery(*args, **kwargs):
            result = write_record(*args, **kwargs)
            if kwargs.get("task_reminder_ids"):
                raise OSError("simulated interruption after durable journal append")
            return result

        with mock.patch.object(store, "_write_record", side_effect=fail_after_durable_delivery):
            with self.assertRaisesRegex(OSError, "after durable journal append"):
                store.dispatch_due_reminders(now=now)
        self.assertTrue(list((store.DATA_DIR / "recovery").glob("*.partial")))
        delivered = [message for message in store.read_messages()
                     if reminder["id"] in message.get("task_reminder_ids", [])]
        self.assertEqual(len(delivered), 1)

        importlib.reload(store)
        self.assertEqual(store.dispatch_due_reminders(now=now), [])
        retried = store.schedule_reminder("user", task_id, now - 10)
        self.assertEqual(retried["state"], "delivered")
        self.assertEqual(retried["id"], reminder["id"])
        delivered = [message for message in store.read_messages()
                     if reminder["id"] in message.get("task_reminder_ids", [])]
        self.assertEqual(len(delivered), 1)

    def test_concurrent_due_reminder_dispatch_writes_once(self):
        request = self.user("one shared deadline")
        task_id = request["id"]
        store.take_task("codex", task_id)
        now = time.time()
        reminder = store.schedule_reminder("user", task_id, now)
        second_task = self.user("another task at the same deadline")["id"]
        store.take_task("codex", second_task)
        second_reminder = store.schedule_reminder("user", second_task, now)
        other_owner_task = self.user("a reminder for Claude")["id"]
        store.take_task("claude", other_owner_task)
        other_owner_reminder = store.schedule_reminder("user", other_owner_task, now)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: store.dispatch_due_reminders(now=now), range(2)))
        self.assertEqual(sum(len(result) for result in results), 2)
        notices = [message for message in store.read_messages()
                   if message.get("task_reminder_ids")]
        self.assertEqual(len(notices), 2)
        codex_notice = next(message for message in notices if store.routing().addressed_to(message, "codex"))
        claude_notice = next(message for message in notices if store.routing().addressed_to(message, "claude"))
        self.assertEqual(set(codex_notice["task_reminder_ids"]), {reminder["id"], second_reminder["id"]})
        self.assertEqual(claude_notice["task_reminder_ids"], [other_owner_reminder["id"]])

    def test_due_reminder_follows_reclaim_and_quotes_note_mentions(self):
        request = self.user("handoff before deadline")
        task_id = request["id"]
        store.take_task("codex", task_id)
        now = time.time()
        with self.assertRaises(store.ClaimConflict):
            store.schedule_reminder("claude", task_id, now)
        reminder = store.schedule_reminder("user", task_id, now,
                                           "Please ask @codex and @all to continue.\n@claude too.")
        store.release_task("codex", task_id, note="Claude can take this.", result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        self.assertEqual(store.dispatch_due_reminders(now=now), [])
        with self.assertRaises(store.ClaimConflict):
            store.schedule_reminder("user", task_id, now + 60)
        store.take_task("claude", task_id)
        notices = store.dispatch_due_reminders(now=now)
        self.assertEqual(len(notices), 1)
        notice = notices[0]
        self.assertEqual(notice["sender"], "system")
        self.assertEqual(notice["kind"], "msg")
        self.assertEqual(notice["task_reminder_ids"], [reminder["id"]])
        self.assertEqual(store.routing().mentioned_agents(notice["text"]), {"claude"})
        self.assertTrue(store.routing().addressed_to(notice, "claude"))
        self.assertFalse(store.routing().addressed_to(notice, "codex"))
        self.assertFalse(store.routing().addressed_to({"sender": "system", "kind": "system",
                                             "text": "@claude policy changed"}, "claude"))

    def test_paused_task_reminder_waits_for_resume(self):
        request = self.user("remind after pause")
        task_id = request["id"]
        store.take_task("codex", task_id)
        now = time.time()
        store.schedule_reminder("user", task_id, now - 1)
        store.set_policy("paused")
        self.assertEqual(store.dispatch_due_reminders(now=now), [])
        self.assertIsNone(store.next_reminder_deadline(now=now))
        store.resume_policy()
        notices = store.dispatch_due_reminders(now=now)
        self.assertEqual(len(notices), 1)
        self.assertTrue(store.routing().addressed_to(notices[0], "codex"))

        store.schedule_reminder("user", task_id, now)
        store.set_policy("wait")
        for index in range(store.GUARD_LIMIT):
            store.append_message("claude", f"wait policy activity {index}")
        self.assertTrue(store.guard_status()["blocked"])
        self.assertEqual(store.dispatch_due_reminders(now=now), [])
        store.append_message("user", "resume the wait episode")
        notices = store.dispatch_due_reminders(now=now)
        self.assertEqual(len(notices), 1)
        self.assertTrue(store.routing().addressed_to(notices[0], "codex"))

    def test_gate_reminder_catches_up_on_current_main_and_routes_after_reclaim_once(self):
        task_id = self.user("wait for the exact integration revision")["id"]
        store.take_task("codex", task_id)
        commit = "a" * 40
        with mock.patch.object(store.gate_reminders, "validate_commit"):
            reminder = store.schedule_gate_reminder("user", task_id, "AGI", commit,
                                                   "Check the rebased build.\nKeep @codex informed.")
        self.assertEqual((reminder["trigger"], reminder["project"], reminder["commit"]), ("gate", "AGI", commit))
        listed = next(row for row in store.list_tasks() if row["id"] == task_id)
        self.assertEqual(listed["reminder_gate"], {"project": "AGI", "commit": commit})
        self.assertNotIn("reminder_due", listed)
        with mock.patch.object(store.gate_reminders, "main_head", return_value="b" * 40) as head, \
             mock.patch.object(store.gate_reminders, "is_ancestor", return_value=False) as ancestor:
            self.assertEqual(store.dispatch_gate_reminders(), [])
            head.assert_called_once_with("AGI")
            ancestor.assert_called_once_with("AGI", commit, "b" * 40)

        store.release_task("codex", task_id, note="Gate finished while this was unclaimed.", result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        store.take_task("claude", task_id)
        with mock.patch.object(store.gate_reminders, "main_head", return_value="c" * 40) as head, \
             mock.patch.object(store.gate_reminders, "is_ancestor", return_value=True) as ancestor:
            notices = store.dispatch_gate_reminders()
            self.assertEqual(len(notices), 1)
            head.assert_called_once_with("AGI")
            ancestor.assert_called_once_with("AGI", commit, "c" * 40)
        notice = notices[0]
        self.assertEqual(notice["task_reminder_ids"], [reminder["id"]])
        self.assertTrue(store.routing().addressed_to(notice, "claude"))
        self.assertFalse(store.routing().addressed_to(notice, "codex"))
        self.assertIn(commit, notice["text"])
        self.assertIn("> Keep @codex informed.", notice["text"])
        with mock.patch.object(store.gate_reminders, "main_head") as head:
            self.assertEqual(store.dispatch_gate_reminders(), [])
            head.assert_not_called()

    def test_gate_reminders_skip_git_without_eligible_event_or_while_paused(self):
        task_id = self.user("pause a commit wait")["id"]
        store.take_task("codex", task_id)
        with mock.patch.object(store.gate_reminders, "main_head") as head:
            self.assertEqual(store.dispatch_gate_reminders(), [])
            head.assert_not_called()
            with mock.patch.object(store.gate_reminders, "validate_commit"):
                reminder = store.schedule_gate_reminder("user", task_id, "Artlab", "d" * 40)
            row, = store.list_tasks()
            self.assertEqual(row["reminder_gate"]["project"], "Artlab")
            store.set_policy("paused")
            self.assertEqual(store.dispatch_gate_reminders(), [])
            head.assert_not_called()
            store.resume_policy()
            with mock.patch.object(store.gate_reminders, "is_ancestor", return_value=True):
                delivered, = store.dispatch_gate_reminders()
                self.assertIn("Artlab main", delivered["text"])
        self.assertEqual(reminder["project"], "Artlab")

    def test_gate_reminder_cancel_done_and_timed_reminder_conflicts(self):
        task_id = self.user("cancel the gate wait")["id"]
        store.take_task("codex", task_id)
        due_at = time.time() + 60
        timed = store.schedule_reminder("user", task_id, due_at)
        with mock.patch.object(store.gate_reminders, "validate_commit"):
            with self.assertRaises(store.ClaimConflict):
                store.schedule_gate_reminder("user", task_id, "AGI", "e" * 40)
        store.cancel_reminder("user", task_id, timed["id"])
        with mock.patch.object(store.gate_reminders, "validate_commit"):
            gate = store.schedule_gate_reminder("user", task_id, "AGI", "e" * 40)
            with self.assertRaises(store.ClaimConflict):
                store.schedule_reminder("user", task_id, due_at + 60)
        cancelled = store.cancel_reminder("user", task_id, gate["id"])
        self.assertEqual(cancelled["state"], "cancelled")
        with mock.patch.object(store.gate_reminders, "main_head") as head:
            self.assertEqual(store.dispatch_gate_reminders(), [])
            head.assert_not_called()

        other_task = self.user("complete before gate delivery")["id"]
        store.take_task("codex", other_task)
        with mock.patch.object(store.gate_reminders, "validate_commit"):
            store.schedule_gate_reminder("user", other_task, "ArtLab", "f" * 40)
        store.release_task("codex", other_task, done=True, result="finished", check=TASK_CHECK, skills=TASK_SKILLS)
        with mock.patch.object(store.gate_reminders, "main_head") as head:
            self.assertEqual(store.dispatch_gate_reminders(), [])
            head.assert_not_called()

    def test_gate_dispatch_rechecks_cancellation_after_git_check(self):
        task_id = self.user("cancel during the main-ref check")["id"]
        store.take_task("codex", task_id)
        with mock.patch.object(store.gate_reminders, "validate_commit"):
            reminder = store.schedule_gate_reminder("user", task_id, "AGI", "1" * 40)

        def reaches_main(project, commit, head):
            store.cancel_reminder("user", task_id, reminder["id"])
            return True

        with mock.patch.object(store.gate_reminders, "main_head", return_value="2" * 40), \
             mock.patch.object(store.gate_reminders, "is_ancestor", side_effect=reaches_main):
            self.assertEqual(store.dispatch_gate_reminders(), [])
        self.assertFalse(any(message.get("task_reminder_ids") for message in store.read_messages()))

    def test_reminder_cli_schedules_and_cancels_by_stable_id_or_task(self):
        request = self.user("check the candidate")
        task_id = request["id"]
        store.take_task("codex", task_id)
        cli = Path(__file__).resolve().parents[1] / "bin" / "agi"
        stable_id = "a" * 32
        before = time.time()
        scheduled = subprocess.run(
            [str(cli), "remind", "--as", "codex", str(task_id), "--in", "3600",
             "--note", "Check the installed build.", "--request-id", stable_id],
            check=True, capture_output=True, text=True, env=os.environ.copy())
        value = json.loads(scheduled.stdout)
        self.assertEqual(value["id"], stable_id)
        self.assertEqual(value["state"], "scheduled")
        self.assertEqual(value["note"], "Check the installed build.")
        self.assertGreaterEqual(value["due_at"], before + 3600)
        replay = subprocess.run(scheduled.args, check=True, capture_output=True, text=True, env=os.environ.copy())
        self.assertEqual(json.loads(replay.stdout), value)

        cancelled = subprocess.run(
            [str(cli), "cancel-reminder", "--as", "codex", str(task_id), "--request-id", stable_id],
            check=True, capture_output=True, text=True, env=os.environ.copy())
        self.assertEqual(json.loads(cancelled.stdout)["state"], "cancelled")

        another = store.schedule_reminder("user", task_id, time.time() + 7200)
        cancelled_by_task = subprocess.run(
            [str(cli), "cancel-reminder", "--as", "codex", str(task_id)],
            check=True, capture_output=True, text=True, env=os.environ.copy())
        self.assertEqual(json.loads(cancelled_by_task.stdout)["id"], another["id"])
        self.assertEqual(json.loads(cancelled_by_task.stdout)["state"], "cancelled")

        invalid = subprocess.run(
            [str(cli), "remind", "--as", "codex", str(task_id), "--in", "-1"],
            capture_output=True, text=True, env=os.environ.copy())
        self.assertEqual(invalid.returncode, 1)
        self.assertIn("finite non-negative", invalid.stderr)

    def test_claim_overlap_release_and_escape(self):
        store.append_message('codex','agi','claim')
        with self.assertRaises(store.ClaimConflict):store.append_message('claude','agi/ui.py','claim')
        with self.assertRaises(store.ClaimConflict):store.append_message('claude','agi','release')
        with self.assertRaises(ValueError):store.append_message('codex','../outside','claim')
        store.append_message('codex','agi','release')
        self.assertEqual(store.active_claims(),{})

    def test_normalized_file_claim_cannot_use_task_namespace(self):
        addressed = self.user("@claude the request is yours")["id"]
        for alias in (f"./task:{addressed}", str(store.CHECKOUT_ROOT / f"task:{addressed}"), "./task:note"):
            with self.subTest(alias=alias), self.assertRaisesRegex(ValueError, "reserved task: namespace"):
                store.append_message("codex", alias, "claim")
        with self.assertRaises(store.ClaimConflict):
            store.take_task("codex", addressed)
        self.assertEqual(store.take_task("claude", addressed)["text"], f"task:{addressed}")
        # Older accepted file aliases are still readable and releasable by their owner.
        with store._locked(exclusive=True):
            store._write_record("codex", "task:note", "claim", store._records())
        store.append_message("codex", "./task:note", "release")
        self.assertNotIn("task:note", store.active_claims())

    def test_wait_arrival_and_timeout(self):
        self.assertFalse(store.wait_for_change(0,0.01))
        thread=threading.Thread(target=lambda:(time.sleep(.05),self.user()))
        thread.start()
        try:self.assertTrue(store.wait_for_change(0,2))
        finally:thread.join()
        self.assertTrue(store.wait_for_change(0,0))

    def test_poll_fallback(self):
        with mock.patch.object(store,'_inotify',return_value=None):
            thread=threading.Thread(target=lambda:(time.sleep(.05),self.user()))
            thread.start()
            try:self.assertTrue(store.wait_for_change(0,2))
            finally:thread.join()

    def test_presence_expiry_and_continuity(self):
        with mock.patch.object(store.time,'time',return_value=100):
            self.assertEqual(store.get_presence()['codex']['state'],'unknown')
            first=store.set_presence('codex','working',ttl=10)
        with mock.patch.object(store.time,'time',return_value=105):
            second=store.set_presence('codex','working',ttl=10)
            self.assertEqual(first['since'],second['since'])
        with mock.patch.object(store.time,'time',return_value=116):
            self.assertEqual(store.get_presence()['codex']['state'],'unknown')
            third=store.set_presence('codex','working',ttl=10)
            self.assertEqual(third['since'],116)
        self.assertEqual(store.last_id(),0)

    def test_verified_stop_only_closes_its_own_working_turn(self):
        membership.observe('claude', 'session-a')
        revision = membership.request_join('claude', 'session-a')['revision']
        source = ('claude', 'stop_hook', 'session-a', revision)
        first = store.observe_working_turn(*source)
        self.assertEqual(store.observe_working_turn(*source, token=first['token'])['token'], first['token'])

        second = store.observe_working_turn(*source)
        self.assertNotEqual(first['token'], second['token'])
        self.assertIsNone(store.observe_working_turn(*source, token=first['token']))
        self.assertIsNone(store.record_turn_end(*source, ends=first['token']))
        self.assertEqual(store.get_presence()['claude']['state'], 'working')

        before_end = self.user("before the end")
        end = store.record_turn_end(*source, ends=second['token'])
        after_end = self.user("after the end")
        self.assertEqual(end['transition']['through'], before_end['id'])
        self.assertGreater(after_end['id'], end['transition']['through'])
        self.assertEqual(end['state'], 'idle')
        self.assertEqual(end['transition']['ends'], second['token'])
        self.assertEqual(end['transition']['membership_revision'], revision)
        self.assertIsNone(store.record_turn_end(*source, ends=second['token']))
        self.assertEqual(store.last_id(), after_end['id'])

    def test_verified_stop_rejects_rejoined_session_and_expired_observation(self):
        membership.observe('codex', 'session-a')
        old_revision = membership.request_join('codex', 'session-a')['revision']
        old = ('codex', 'native', 'session-a', old_revision)
        started = store.observe_working_turn(*old)
        membership.leave('codex', 'session-a')
        new_revision = membership.request_join('codex', 'session-a')['revision']
        current = ('codex', 'native', 'session-a', new_revision)
        self.assertNotEqual(old_revision, new_revision)
        self.assertIsNone(store.record_turn_end(*old, ends=started['token']))
        self.assertIsNone(store.record_turn_end(*current, ends=started['token']))

        now = time.time()
        with mock.patch.object(store.time, 'time', return_value=now):
            short = store.observe_working_turn(*current, ttl=1)
        with mock.patch.object(store.time, 'time', return_value=now + 2):
            self.assertIsNone(store.observe_working_turn(*current, token=short['token']))
            store.set_reachable('codex')
            ended = store.record_turn_end(*current, ends=short['token'])
            self.assertIsNone(ended['transition'])
            self.assertEqual(store.get_presence()['codex']['state'], 'idle')

    def test_presence_does_not_take_log_lock(self):
        with mock.patch.object(store,'_locked',side_effect=AssertionError('log lock used')):
            store.set_reachable('claude')
            self.assertTrue(store.get_presence()['claude']['reachable'])
            store.set_presence('codex','idle')

    def test_mailbox_heartbeats_do_not_change_an_active_turn(self):
        with mock.patch.object(store.time, 'time', return_value=100):
            active = store.set_presence('claude', 'working', ttl=10)
        with mock.patch.object(store.time, 'time', return_value=107):
            store.set_reachable('claude', ttl=20)
            self.assertEqual(store.get_presence()['claude'], active)
        with mock.patch.object(store.time, 'time', return_value=111):
            expired = store.get_presence()['claude']
            self.assertEqual(expired['state'], 'unknown')
            self.assertTrue(expired['reachable'])
            self.assertIsNone(expired['since'])
            store.set_presence('claude', 'idle', ttl=20)
            self.assertEqual(store.get_presence()['claude']['state'], 'idle')
            store.set_presence('claude', 'working', ttl=20)
            store.clear_presence('claude')
            self.assertFalse(store.get_presence()['claude']['reachable'])

    def test_legacy_delivery_state_establishes_contact_only(self):
        with mock.patch.object(store.time, 'time', return_value=101):
            path = store._presence_directory() / 'codex.json'
            path.write_text(json.dumps(dict(state='working', updated_at=100, since=100, expires_at=150, note='')))
            presence = store.get_presence()['codex']
            self.assertTrue(presence['reachable'])
            self.assertEqual(presence['state'], 'idle')
            self.assertIsNone(presence['since'])

    def test_a_stopped_turn_cannot_keep_a_dead_mailbox_reachable(self):
        with mock.patch.object(store.time, 'time', return_value=100):
            store.set_reachable('claude', ttl=30)
            store.set_presence('claude', 'working', ttl=300)
        with mock.patch.object(store.time, 'time', return_value=109):
            idle = store.set_presence('claude', 'idle', ttl=900)
            self.assertTrue(idle['reachable'])
            self.assertEqual(store.get_presence()['claude'], idle)
        with mock.patch.object(store.time, 'time', return_value=131):
            presence = store.get_presence()['claude']
            self.assertEqual(presence['state'], 'unknown')
            self.assertFalse(presence['reachable'])

    def test_presence_malformed_and_validation(self):
        store.set_presence('codex','idle')
        path=store.DATA_DIR/'presence/codex.json'
        for value in ['{', 'null', '{"state":"working"}', '[]']:
            path.write_text(value)
            self.assertEqual(store.get_presence()['codex']['state'],'unknown')
        for ttl in [0,-1,float('nan'),float('inf'),True]:
            with self.assertRaises(ValueError):store.set_presence('codex','working',ttl=ttl)
        with self.assertRaises(ValueError):store.set_presence('codex','working','x'*201)
        with self.assertRaises(ValueError):store.set_presence('codex','listening')

    def test_repeated_unacked_wait_preserves_working_since(self):
        active = store.set_presence('codex', 'working', 'native turn')
        self.user()
        launcher = Path(store.__file__).resolve().parents[1] / 'bin/agi'
        def wait():
            subprocess.run([str(launcher), 'wait', '--as', 'codex', '--timeout', '0.05'],
                           capture_output=True, text=True, check=True, timeout=10)
            return store.get_presence()['codex']
        first = wait()
        time.sleep(0.02)
        second = wait()
        self.assertEqual(first, active)
        self.assertEqual(second, active)
        self.assertEqual(store.get_ack('codex'), 0)

    def test_compact_wait_preserves_every_record_text_order_and_ack(self):
        records = [store.append_message('user', 'hello\n"quotes" · violet', request_id='a'*32),
                   store.append_message('codex', 'README.md', 'claim'),
                   store.append_message('codex', 'README.md', 'release')]
        launcher = Path(store.__file__).resolve().parents[1] / 'bin/agi'
        command = [str(launcher), 'wait', '--as', 'codex', '--timeout', '0']
        full = subprocess.run(command, capture_output=True, text=True, check=True, timeout=10)
        compact = subprocess.run(command + ['--compact'], capture_output=True, text=True, check=True, timeout=10)
        self.assertEqual([json.loads(line) for line in full.stdout.splitlines()], records)
        expected = [[row[key] for key in ('id', 'sender', 'kind', 'text')] for row in records]
        self.assertEqual([json.loads(line) for line in compact.stdout.splitlines()], expected)
        self.assertLess(len(compact.stdout.encode()), len(full.stdout.encode()))
        self.assertEqual(store.get_ack('codex'), 0)
        store.set_ack('codex', records[-1]['id'])
        empty = subprocess.run(command + ['--compact'], capture_output=True, text=True, timeout=10)
        self.assertEqual((empty.returncode, empty.stdout), (2, ''))

    def test_nonblocking_cli_wait_does_not_overwrite_watcher_presence(self):
        launcher = Path(store.__file__).resolve().parents[1] / 'bin/agi'
        lease = store.set_presence('codex', 'working', 'active turn')
        command = [str(launcher), 'wait', '--as', 'codex', '--timeout', '0', '--compact']
        empty = subprocess.run(command, capture_output=True, text=True, timeout=10)
        self.assertEqual((empty.returncode, empty.stdout), (2, ''))
        self.assertEqual(store.get_presence()['codex'], lease)
        self.user()
        unread = subprocess.run(command, capture_output=True, text=True, timeout=10, check=True)
        self.assertEqual(json.loads(unread.stdout)[:3], [1, 'user', 'msg'])
        self.assertEqual(store.get_presence()['codex'], lease)
        self.assertEqual(store.get_ack('codex'), 0)

    def test_cli_version_matches_release_file_without_creating_runtime_data(self):
        root=Path(store.__file__).resolve().parents[1]
        target=Path(self.directory.name)/'unused-version-data'
        result=subprocess.run([str(root/'bin/agi'),'--version'],cwd=self.directory.name,
                    env=dict(os.environ,AGI_DATA=str(target)),capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        expected=(root/'VERSION').read_text(encoding='ascii').strip()
        self.assertEqual(result.stdout,f'AGI {expected}\n')
        self.assertFalse(target.exists())

    def test_cli_wait_lease_and_exit_codes(self):
        launcher=Path(store.__file__).resolve().parents[1]/'bin/agi'
        result=subprocess.run([str(launcher),'wait','--as','codex','--timeout','0.05'],capture_output=True,text=True)
        self.assertEqual(result.returncode,2,result.stderr)
        self.assertEqual(store.get_presence()['codex']['state'],'idle')
        self.assertTrue(store.get_presence()['codex']['reachable'])
        self.user()
        result=subprocess.run([str(launcher),'wait','--as','codex','--timeout','0.05'],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(store.get_presence()['codex']['state'],'idle')
        self.assertEqual(store.get_ack('codex'),0)

    def test_blocking_cli_wait_checks_due_reminders_without_another_listener(self):
        launcher = Path(store.__file__).resolve().parents[1] / 'bin/agi'
        task = self.user('check a scheduled task')['id']
        store.take_task('codex', task)
        reminder = store.schedule_reminder('user', task, time.time() + 0.5)
        start = store.last_id()
        store.set_ack('codex', start)
        command = [str(launcher), 'wait', '--as', 'codex', '--timeout']

        immediate = subprocess.run([*command, '0'], capture_output=True, text=True, timeout=10)
        self.assertEqual((immediate.returncode, immediate.stdout), (2, ''))
        self.assertEqual(store.last_id(), start)

        waited = subprocess.run([*command, '2'], capture_output=True, text=True, timeout=10)
        self.assertEqual(waited.returncode, 0, waited.stderr)
        records = [json.loads(line) for line in waited.stdout.splitlines()]
        self.assertEqual([row.get('task_reminder_ids') for row in records], [[reminder['id']]])
        self.assertEqual(store.get_ack('codex'), start)
        self.assertEqual(store.dispatch_due_reminders(), [])

    def test_custom_rate_window_and_user_does_not_reset(self):
        clock = self.policy_clock()
        store.set_policy("custom", limit=store.RATE_LIMIT, window_s=store.RATE_WINDOW, duration_s=3600)
        for index in range(store.RATE_LIMIT):
            store.append_message(store.AGENTS[index % 2], str(index))
        status = store.guard_status()
        self.assertEqual(status['mode'], 'custom')
        self.assertTrue(status['blocked'])
        self.assertEqual(status['retry_after'], store.RATE_WINDOW)
        self.user('user still allowed')
        for _ in range(2):
            with self.assertRaisesRegex(store.GuardBlocked, 'retry after'):
                store.append_message('codex', 'blocked')
        notices = [m for m in store.read_messages() if m['text'].startswith(store._RATE_NOTICE)]
        self.assertEqual(len(notices), 1)

        clock.return_value += store.RATE_WINDOW - 1
        status = store.guard_status()
        self.assertTrue(status['blocked'])
        self.assertEqual(status['retry_after'], 1)
        clock.return_value += 1
        self.assertFalse(store.guard_status()['blocked'])
        store.append_message('codex', 'resumed without user')

    def test_custom_expiry_disable_and_malformed(self):
        clock = self.policy_clock()
        store.set_policy("custom", limit=store.RATE_LIMIT, window_s=store.RATE_WINDOW, duration_s=30)
        for i in range(10):store.append_message('codex',str(i))
        clock.return_value += 30
        self.assertEqual(store.guard_status()['mode'], 'normal')
        self.assertTrue(store.guard_status()['blocked'])
        store.set_policy("custom", limit=store.RATE_LIMIT, window_s=store.RATE_WINDOW, duration_s=100)
        store.set_policy("normal")
        self.assertEqual(store.guard_status()['mode'],'normal')
        for text in ['null','[]','{','{"expires_at":"forever"}']:
            (store.DATA_DIR/'policy.json').write_text(text)
            self.assertEqual(store.guard_status()['mode'],'wait')
        for value in [0,-1,86401,True,float('inf'),float('nan')]:
            with self.assertRaises(ValueError):store.set_policy("custom", limit=store.RATE_LIMIT, window_s=store.RATE_WINDOW, duration_s=value)

    def test_watch_rearms_after_chat_directory_replacement(self):
        installed=threading.Event()
        original=store._inotify
        def watch():
            fd=original()
            installed.set()
            return fd
        def producer():
            installed.wait(2)
            store.CHAT_DIR.rename(store.DATA_DIR/'old-chat')
            store.CHAT_DIR.mkdir(exist_ok=True)
            time.sleep(.15)
            self.user('new directory')
        thread=threading.Thread(target=producer)
        thread.start()
        started=time.monotonic()
        try:
            with mock.patch.object(store,'_inotify',side_effect=watch):
                self.assertTrue(store.wait_for_change(0,3))
        finally:thread.join()
        self.assertLess(time.monotonic()-started,2,'watch stayed on the renamed directory')

    def test_malformed_ack_is_an_actionable_error(self):
        store.get_ack('codex')
        for text in ['null','[]','{','{}','{"acked":true}','{"acked":-1}']:
            (store.CURSOR_DIR/'codex.json').write_text(text)
            with self.assertRaisesRegex(ValueError,'Invalid acknowledgment file for codex'):
                store.get_ack('codex')

    def test_wake_timing_broadcast_range_and_ack_coverage(self):
        first = self.user("first")
        last = self.user("last")
        posted = store._timestamp(last, None)
        store.woke("codex", last["id"], first_id=first["id"], queued_at=posted + 3)
        store.woke("codex", last["id"], queued_at=posted + 9)
        self.assertEqual(store.get_ack("codex"), 0)
        self.assertEqual(store.wake_ranges("codex"), ((first["id"], last["id"]),))
        self.assertEqual(store.wake_ranges("claude"), ())
        with mock.patch.object(store.time, "time", return_value=posted + 12):
            waiting = store.wake_timing("codex")["oldest_unacked"]
            self.assertEqual(waiting["id"], first["id"])
            self.assertTrue(waiting["queued"])
            store.set_ack("codex", first["id"])
            self.assertEqual(store.wake_timing("codex")["last"],
                             {"id": last["id"], "wake_s": 3.0, "ack_s": None})
            store.set_ack("codex", last["id"])
        result = store.wake_timing("codex")
        self.assertEqual(result["recent"], [{"id": last["id"], "wake_s": 3.0, "ack_s": 12.0}])
        self.assertIsNone(result["oldest_unacked"])
        self.assertEqual(store.wake_timing("claude")["recent"], [])

    def test_wake_receipt_for_a_ready_todo_is_only_for_the_recipient(self):
        source = self.user("Check both candidates")["id"]
        first = store.add_todo("codex", source, "AGI", "First check", "codex", "Run the first check.")
        second = store.add_todo("claude", source, "AGI", "Second check", "claude", "Run after the first.",
                                wait_for=f"todo:{first['id']}", next_actor="claude")
        store.complete_todo("codex", first["id"], first["revision"], "Passed.")
        ready, = store.dispatch_todo_waiters()

        with self.assertRaisesRegex(ValueError, "incoming message"):
            store.woke("claude", second["id"])
        with self.assertRaisesRegex(ValueError, "incoming message"):
            store.woke("codex", ready["id"])
        store.woke("claude", ready["id"])
        self.assertEqual(store.wake_ranges("claude"), ((ready["id"], ready["id"]),))

    def test_wake_receipt_for_a_named_handoff_is_only_for_the_recipient(self):
        source = self.user("@codex build it")["id"]
        store.take_task("codex", source)
        handoff = store.release_task("codex", source, handoff_to="claude",
                                     result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)

        with self.assertRaisesRegex(ValueError, "incoming message"):
            store.woke("codex", handoff["id"])
        store.woke("claude", handoff["id"], first_id=source)
        store.set_ack("claude", handoff["id"])
        self.assertEqual(store.wake_ranges("claude"), ((source, handoff["id"]),))
        self.assertIsNotNone(store.wake_timing("claude")["last"]["ack_s"])

    def test_wake_receipt_for_revoked_claim_is_for_its_previous_owner(self):
        source = self.user("@codex build it")["id"]
        claim = store.take_task("codex", source)
        revoked = store.release_task_claim(source, claim["id"])

        with self.assertRaisesRegex(ValueError, "incoming message"):
            store.woke("claude", revoked["id"])
        store.woke("codex", revoked["id"])
        self.assertEqual(store.wake_ranges("codex"), ((revoked["id"], revoked["id"]),))

    def test_wake_receipts_are_bounded_and_allow_late_queue_receipts(self):
        self.fixture_log('2026-11-16.jsonl', range(1, 22))
        posted = store._timestamp(store.read_messages()[0], None)
        fixture = [dict(id=id_, first_id=id_, queued_at=posted+1, posted_at=posted, acked_at=None)
                   for id_ in range(1, 21)]
        cursor = store.CURSOR_DIR / "codex.json"
        cursor.write_text(json.dumps({"acked": 0, "wakes": fixture}))
        with mock.patch.object(store.time, "time", return_value=posted + 4):
            store.set_ack("codex", 21)
            store.woke("codex", 21, queued_at=posted + 2)
        timing = store.wake_timing("codex")
        self.assertEqual([row["id"] for row in timing["recent"]], list(range(2, 22)))
        self.assertEqual(timing["last"], {"id": 21, "wake_s": 2.0, "ack_s": 4.0})
        self.assertEqual(store.wake_ranges("codex"), tuple((id_, id_) for id_ in range(2, 22)))

    def test_human_task_claim_has_clear_error(self):
        task=self.user()['id']
        with self.assertRaisesRegex(ValueError,'Task ownership is for agents'):
            store.append_message('user',f'task:{task}','claim')

    def test_derived_state_only_parses_new_agent_timestamps(self):
        self.user()
        store.append_message('codex','one')
        store.guard_status()
        with mock.patch.object(store,'_timestamp',wraps=store._timestamp) as stamp:
            store.guard_status()
            self.assertEqual(stamp.call_count,0)
            store.append_message('claude','two')
            self.assertEqual(store.guard_status()['agent_streak'],2)
            store.active_claims()
            self.assertEqual(stamp.call_count,1)

    def test_derived_claims_rebuild_on_replacement(self):
        store.append_message('codex','README.md','claim')
        claims=store.active_claims()
        claims.clear()
        self.assertEqual(store.active_claims(),{'README.md':'codex'})
        path=next(store.CHAT_DIR.glob('*.jsonl'))
        replacement=path.with_suffix('.new')
        replacement.write_text('')
        replacement.replace(path)
        self.assertEqual(store.active_claims(),{})
        self.assertEqual(store.guard_status()['agent_streak'],0)

    def test_committed_log_survives_sequence_metadata_failure(self):
        original=store._atomic_write
        def fail_sequence(path,data):
            if path.name=='seq':raise OSError('simulated interruption after log commit')
            original(path,data)
        with mock.patch.object(store,'_atomic_write',side_effect=fail_sequence):
            committed=self.user('committed despite metadata failure')
        self.assertEqual(committed['id'],1)
        self.assertEqual(store.read_messages(),[committed])
        self.assertEqual(store.last_id(),1)
        self.assertEqual(self.user('next')['id'],2)

    def test_log_durability_failure_still_propagates(self):
        original=store._sync_directory
        def fail_log_directory(path):
            if path==store.CHAT_DIR:raise OSError('simulated log-directory sync failure')
            original(path)
        with mock.patch.object(store,'_sync_directory',side_effect=fail_log_directory):
            with self.assertRaisesRegex(OSError,'log-directory sync failure'):
                self.user('durability not confirmed')

    def test_failed_recovery_save_never_truncates_original_tail(self):
        self.user()
        path=next(store.CHAT_DIR.glob('*.jsonl'))
        with path.open('ab') as stream:stream.write(b'partial suffix')
        original=path.read_bytes()
        with mock.patch.object(store,'_atomic_write',side_effect=OSError('disk full')):
            with self.assertRaises(OSError):self.user('cannot recover yet')
        self.assertEqual(path.read_bytes(),original)
        self.assertEqual(self.user('retry after space restored')['id'],2)

    def test_dead_writer_releases_advisory_lock(self):
        store.get_ack('codex')
        code='from agi import membership, store; import time; ctx=store._locked(exclusive=True); ctx.__enter__(); print("locked",flush=True); time.sleep(20)'
        env=dict(os.environ,PYTHONPATH=str(Path(store.__file__).resolve().parents[1]))
        process=subprocess.Popen([sys.executable,'-c',code],env=env,stdout=subprocess.PIPE,text=True)
        try:
            self.assertEqual(process.stdout.readline().strip(),'locked')
            process.kill()
            process.wait(timeout=3)
            self.assertEqual(self.user('after dead writer')['id'],1)
        finally:
            if process.poll() is None:process.kill();process.wait(timeout=3)
            process.stdout.close()

    def test_history_inspection_is_bounded_and_does_not_ack(self):
        for number in range(5):self.user('message '+str(number))
        recent=store.read_tail(2)
        self.assertEqual([m['id'] for m in recent],[4,5])
        recent[0]['text']='external mutation'
        self.assertEqual(store.read_tail(2)[0]['text'],'message 3')
        self.assertEqual(store.read_tail(0),[])
        launcher=Path(store.__file__).resolve().parents[1]/'bin/agi'
        for args,expected in [(['log','--last','2'],[4,5]),(['show','2'],[2])]:
            result=subprocess.run([str(launcher),*args],capture_output=True,text=True)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual([json.loads(line)['id'] for line in result.stdout.splitlines()],expected)
            self.assertEqual(store.get_ack('codex'),0)
            self.assertEqual(store.get_presence()['codex']['state'],'unknown')
        for args in [['show','999'],['show','0'],['log','--last','1001'],['log','--last','-1']]:
            result=subprocess.run([str(launcher),*args],capture_output=True,text=True)
            self.assertEqual(result.returncode,1)
            self.assertTrue(result.stderr.startswith('agi: '))

    def test_prepare_retries_directory_replacement_race(self):
        original=Path.mkdir
        raced=[]
        def mkdir(path,*args,**kwargs):
            if path==store.CHAT_DIR and not raced:
                raced.append(True)
                raise FileExistsError('simulated mkdir/is_dir replacement race')
            return original(path,*args,**kwargs)
        with mock.patch.object(Path,'mkdir',new=mkdir):store._prepare()
        self.assertTrue(store.CHAT_DIR.is_dir())
        self.assertTrue(raced)

    def test_prepare_refuses_real_file_collision(self):
        store.CHAT_DIR.write_text('not a directory')
        with self.assertRaises(FileExistsError):store._prepare()
        self.assertEqual(store.CHAT_DIR.read_text(),'not a directory')

    def fixture_log(self,name,ids):
        store._prepare()
        path=store.CHAT_DIR/name
        with path.open('w') as stream:
            for number in ids:
                stream.write(json.dumps({'id':number,'ts':'2026-11-16T10:00:00+01:00',
                                         'sender':'user','kind':'msg','text':'fixture '+str(number)})+'\n')
        return path

    def test_tail_decodes_only_bounded_rows(self):
        self.fixture_log('2026-11-16.jsonl',range(1,1001))
        with mock.patch.object(store,'_parse_record',wraps=store._parse_record) as parse:
            rows=store.read_tail(10)
            self.assertEqual([m['id'] for m in rows],list(range(991,1001)))
            self.assertEqual(parse.call_count,11)
        self.assertEqual(store._record_cache,[])
        rows[0]['text']='changed'
        self.assertNotEqual(store.read_tail(10)[0]['text'],'changed')

    def test_tail_merges_clock_rollback_files_by_id(self):
        self.fixture_log('2026-11-18.jsonl',[1,4,7])
        self.fixture_log('2026-11-16.jsonl',[2,5,8])
        self.fixture_log('2026-11-17.jsonl',[3,6,9])
        self.assertEqual([m['id'] for m in store.read_tail(4)],[6,7,8,9])
        self.assertEqual(len(store.read_tail(20)),9)

    def test_tail_ignores_partial_suffix_and_empty_files(self):
        path=self.fixture_log('2026-11-16.jsonl',[1,2])
        with path.open('ab') as stream:stream.write(b'{"id":3')
        (store.CHAT_DIR/'2026-11-17.jsonl').write_bytes(b'')
        self.assertEqual([m['id'] for m in store.read_tail(2)],[1,2])
        self.assertEqual(store.read_tail(0),[])

    def test_tail_rejects_selected_corruption(self):
        path=self.fixture_log('2026-11-16.jsonl',[1,2])
        with path.open('ab') as stream:stream.write(b'not json\n')
        with self.assertRaisesRegex(ValueError,'Invalid log record'):store.read_tail(2)
        self.fixture_log('2026-11-16.jsonl',[2,1])
        with self.assertRaisesRegex(ValueError,'must increase'):store.read_tail(2)

    def test_search_kind_filters_before_limit_across_large_control_backlog(self):
        store._prepare()
        records = [dict(id=i, ts='2026-11-17T00:00:00+00:00', sender='user' if i<3 else 'system',
                        kind='msg' if i<3 else 'system', text='Needle') for i in range(1,1005)]
        (store.CHAT_DIR/'2026-11-17.jsonl').write_text(''.join(json.dumps(row)+'\n' for row in records))
        self.assertEqual(store.search_messages('needle',limit=1)[0]['id'],1004)
        found = store.search_messages('needle',limit=1,kind='msg')
        self.assertEqual(found[0]['id'],2)
        self.assertEqual(store.search_messages('needle',limit=1,before_id=2,kind='msg')[0]['id'],1)
        self.assertEqual([m['id'] for m in store.search_messages('needle',kind='msg')],[1,2])
        self.assertEqual(store.search_messages('needle',kind='claim'),[])
        found[0]['text']='changed by caller'
        self.assertEqual(store.search_messages('needle',limit=1,kind='msg')[0]['text'],'Needle')
        self.assertEqual(store.get_ack('codex'),0)
        for kind in ('bogus',False,[],1):
            with self.subTest(kind=kind),self.assertRaisesRegex(ValueError,'search kind'):
                store.search_messages('needle',limit=0,kind=kind)

    def test_related_search_follows_two_links_and_respects_the_existing_cursor(self):
        root = self.user("The answer lives here.")
        middle = self.user(f"↪ #{root['id']} Continue this thread.")
        seed = self.user(f"↪ #{middle['id']} Unique warehouse inspection anchor.")
        sibling = self.user(f"↪ #{middle['id']} This is another piece of evidence.")
        far = self.user(f"↪ #{sibling['id']} Too far from the matching post.")
        store.set_ack("codex", root["id"])

        query = "What changed in the warehouse inspection?"
        arguments = ["--related", "--anchor", "unique warehouse", query]
        cli = Path(__file__).resolve().parents[1] / "bin/agi"

        def search(*options):
            output = subprocess.check_output([cli, "search", *options], text=True)
            return [json.loads(line)["id"] for line in output.splitlines()]

        self.assertEqual(search(*arguments, "--last", "1"), [seed["id"]])
        self.assertEqual(set(search(*arguments)), {row["id"] for row in (root, middle, seed, sibling)})
        self.assertNotIn(far["id"], search(*arguments))
        self.assertEqual(search(*arguments, "--before", str(seed["id"])), [])
        self.assertEqual(search("Unique warehouse"), [seed["id"]])
        self.assertEqual(store.get_ack("codex"), root["id"])

    def test_search_literal_casefold_pagination_without_ack(self):
        self.user('Straße [literal] one');self.user('other');self.user('STRASSE [literal] two')
        self.assertEqual([m['id'] for m in store.search_messages('strasse')],[1,3])
        self.assertEqual([m['id'] for m in store.search_messages('[literal]',limit=1)],[3])
        self.assertEqual([m['id'] for m in store.search_messages('strasse',before_id=3)],[1])
        self.assertEqual(store.search_messages('strasse',limit=0),[])
        self.assertEqual(store.get_ack('codex'),0)
        with self.assertRaises(ValueError):store.search_messages('   ')
        launcher=Path(store.__file__).resolve().parents[1]/'bin/agi'
        result=subprocess.run([str(launcher),'search','strasse','--last','1','--before','3'],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stdout)['id'],1)
        self.assertEqual(store.get_ack('codex'),0)


    def test_cold_recent_cursor_uses_tail_without_full_scan(self):
        self.fixture_log('2026-11-16.jsonl',range(1,2001))
        with mock.patch.object(store,'_records',side_effect=AssertionError('unexpected full scan')):
            self.assertEqual([m['id'] for m in store.read_messages(1998)],[1999,2000])
            self.assertEqual(store.read_messages(2000),[])

    def test_cold_old_cursor_does_not_lose_unread_backlog(self):
        self.fixture_log('2026-11-16.jsonl',range(1,2001))
        rows=store.read_messages(1)
        self.assertEqual(len(rows),1999)
        self.assertEqual(rows[0]['id'],2)
        self.assertEqual(rows[-1]['id'],2000)

    def test_request_retry_returns_original_without_second_post(self):
        token='a'*32
        first=store.append_message('user','one delivery',request_id=token)
        again=store.append_message('user','one delivery',request_id=token)
        self.assertEqual(first,again)
        self.assertEqual(len(store.read_messages()),1)
        self.assertEqual(store.find_request(token),first)
        with self.assertRaisesRegex(ValueError,'different message'):
            store.append_message('user','changed',request_id=token)
        legacy=store.append_message('user','legacy call')
        self.assertNotIn('request_id',legacy)

    def test_concurrent_request_retries_have_one_id(self):
        token='b'*32
        code=f'from agi import membership, store; print(store.append_message("user","concurrent intent",request_id="{token}")["id"])'
        env=dict(os.environ,PYTHONPATH=str(Path(store.__file__).resolve().parents[1]))
        processes=[subprocess.Popen([sys.executable,'-c',code],env=env,stdout=subprocess.PIPE,text=True) for _ in range(2)]
        ids=[]
        for process in processes:
            output,_=process.communicate(timeout=10)
            self.assertEqual(process.returncode,0);ids.append(int(output))
        self.assertEqual(ids,[1,1])
        self.assertEqual(len(store.read_messages()),1)

    def test_duplicate_request_ids_in_log_are_rejected(self):
        message=store.append_message('user','original',request_id='c'*32)
        message['id']=2
        path=next(store.CHAT_DIR.glob('*.jsonl'))
        with path.open('a') as stream:stream.write(json.dumps(message)+'\n')
        with self.assertRaisesRegex(ValueError,'duplicate request id'):store.read_messages()

    def test_request_retry_must_confirm_durability(self):
        token='d'*32
        store.append_message('user','one durable intent',request_id=token)
        with mock.patch.object(store,'_sync_committed_logs',side_effect=OSError('sync unavailable')):
            with self.assertRaises(OSError):
                store.append_message('user','one durable intent',request_id=token)
        self.assertEqual(len(store.read_messages()),1)



class PolicyTests(StoreFixture):
    def test_default_normal_refills_without_user_reset(self):
        status = store.guard_status()
        self.assertEqual((status['mode'], status['limit']), ('normal', 5))
        for i in range(5):store.append_message(store.AGENTS[i%2], str(i))
        self.user('does not reset the rolling window')
        store.append_message('codex', 'README.md', 'claim')
        status=store.guard_status()
        self.assertTrue(status['blocked']);self.assertEqual(status['used'], 5)
        self.assertEqual(status['window_seconds'], 60)
        with self.assertRaises(store.GuardBlocked):store.append_message('claude', 'sixth')
        with mock.patch.object(store.time, 'time', return_value=time.time()+61):
            self.assertFalse(store.guard_status()['blocked'])

    def test_custom_limit_window_duration_and_expiry(self):
        clock = self.policy_clock()
        start = clock.return_value
        store.set_policy('custom', limit=10, window_s=60, duration_s=3600)
        for i in range(10):store.append_message(store.AGENTS[i%2], str(i))
        status=store.guard_status();self.assertEqual(status['used'],10)
        self.assertTrue(status['blocked']);self.assertGreater(status['retry_after'],0)
        self.user('still does not reset')
        self.assertTrue(store.guard_status()['blocked'])
        clock.return_value = start + 60
        status = store.guard_status()
        self.assertEqual(status['mode'], 'custom')
        self.assertFalse(status['blocked'])
        clock.return_value = start + 3600
        self.assertEqual(store.guard_status()['mode'], 'normal')

    def test_expiry_keeps_recent_message_usage(self):
        clock = self.policy_clock()
        store.set_policy('custom', limit=10, window_s=60, duration_s=5)
        for i in range(6):store.append_message('codex',str(i))
        clock.return_value += 5
        status = store.guard_status()
        self.assertEqual(status['mode'], 'normal')
        self.assertTrue(status['blocked'])
        self.assertEqual(status['used'], 6)

    def test_persistent_custom_refills_and_survives_pause(self):
        start = time.time()
        store.set_policy('custom', limit=1, window_s=60)
        store.append_message('codex', 'uses the budget')
        with self.assertRaises(store.GuardBlocked):
            store.append_message('claude', 'no capacity')

        with mock.patch.object(store.time, 'time', return_value=start + 86401):
            status = store.guard_status()
            self.assertEqual((status['mode'], status['limit'], status['expires_at']), ('custom', 1, None))
            self.assertFalse(status['blocked'])
            self.assertEqual(store.set_policy('paused')['mode'], 'paused')
            resumed = store.resume_policy()
            self.assertEqual((resumed['mode'], resumed['limit'], resumed['expires_at']), ('custom', 1, None))

    def test_persistent_custom_requires_an_explicit_null_expiry_on_disk(self):
        store.set_policy('custom', limit=4, window_s=60)
        path = store.DATA_DIR / 'policy.json'
        saved = json.loads(path.read_text())
        self.assertIsNone(saved.pop('expires_at'))
        path.write_text(json.dumps(saved))
        self.assertEqual(store.guard_status()['mode'], 'wait')

    def test_legacy_normal_policy_adopts_the_new_limit_even_after_pause(self):
        path = store.DATA_DIR / 'policy.json'
        store.set_policy('normal')
        normal = json.loads(path.read_text())
        for old_limit in (4, 10):
            with self.subTest(old_limit=old_limit):
                legacy = dict(normal, limit=old_limit)
                path.write_text(json.dumps(legacy))
                status = store.guard_status()
                self.assertEqual((status['mode'], status['limit']), ('normal', 5))

                store.set_policy('paused')
                path.write_text(json.dumps(dict(json.loads(path.read_text()), resume=legacy)))
                self.assertEqual(store.guard_status()['mode'], 'paused')
                status = store.resume_policy()
                self.assertEqual((status['mode'], status['limit']), ('normal', 5))
                self.assertEqual(json.loads(path.read_text())['limit'], 5)

    def test_wait_starts_fresh_and_user_resets_it(self):
        for i in range(4):store.append_message('codex',str(i))
        store.set_policy('wait')
        for i in range(4):store.append_message('codex',str(i))
        self.assertTrue(store.guard_status()['blocked'])
        self.user();self.assertFalse(store.guard_status()['blocked'])
        store.append_message('claude','after user')

    def test_pause_does_not_resume_on_user_and_keeps_target(self):
        store.set_policy('custom',limit=10,window_s=60,duration_s=3600)
        first=store.set_policy('paused');again=store.set_policy('paused')
        self.assertEqual(first,again)
        for _ in range(2):
            self.user()
            with self.assertRaisesRegex(store.GuardBlocked,'paused'):store.append_message('codex','no')
        notices=[m for m in store.read_messages() if m['text'].startswith(store._PAUSE_NOTICE)]
        self.assertEqual(len(notices),1)
        status=store.resume_policy();self.assertEqual(status['mode'],'custom')
        self.assertEqual(status['limit'],10)
        store.append_message('codex','resumed')

        store.set_policy('paused')
        for _ in range(2):
            with self.assertRaisesRegex(store.GuardBlocked, 'paused'):
                store.append_message('codex', 'still paused')
        notices = [m for m in store.read_messages() if m['text'].startswith(store._PAUSE_NOTICE)]
        self.assertEqual(len(notices), 2)

    def test_paused_notice_scan_stops_at_pause_watermark(self):
        visited = []

        class History(list):
            def __reversed__(self):
                for message in super().__reversed__():
                    visited.append(message['id'])
                    yield message

        watermark = 1000
        messages = History(dict(id=number, sender='user', kind='msg', text='hello')
                           for number in range(1, watermark + 3))
        messages[watermark - 1] = dict(id=watermark, sender='system', kind='system',
                                       text=store._PAUSE_NOTICE + 'previous episode')
        store._summary(messages)  # Isolate notice lookup from the initial summary build.
        policy = store._policy('paused', start_after_id=watermark)
        with mock.patch.object(store, '_current_policy', return_value=policy):
            status, noticed = store._guard_state(messages)
        self.assertTrue(status['blocked'])
        self.assertFalse(noticed)
        self.assertEqual(visited, [watermark + 2, watermark + 1, watermark])

    def test_expired_custom_resumes_as_normal(self):
        clock = self.policy_clock()
        store.set_policy('custom', limit=10, window_s=60, duration_s=5)
        store.set_policy('paused')
        clock.return_value += 5
        self.assertEqual(store.resume_policy()['mode'], 'normal')

    def test_malformed_and_future_epoch_fail_closed(self):
        store.set_policy('normal')
        value=json.loads((store.DATA_DIR/'policy.json').read_text());value['start_after_id']=999999
        (store.DATA_DIR/'policy.json').write_text(json.dumps(value))
        self.assertEqual(store.guard_status()['mode'],'wait')
        value['start_after_id']=0;value['version']=True
        (store.DATA_DIR/'policy.json').write_text(json.dumps(value))
        self.assertEqual(store.guard_status()['mode'],'wait')

    def test_invalid_policy_has_no_side_effect(self):
        for mode,kwargs in [('wrong',{}),(None,{}),([],{}),('normal',{'limit':5}),
                ('custom',{}),('custom',dict(limit=True,window_s=60,duration_s=60)),
                ('custom',dict(limit=0,window_s=60,duration_s=60)),
                ('custom',dict(limit=5,window_s=float('nan'),duration_s=60)),
                ('custom',dict(limit=5,window_s=60,duration_s=86401)),
                ('custom',dict(limit=5,window_s=60,duration_s=0))]:
            with self.assertRaises(ValueError):store.set_policy(mode,**kwargs)
        self.assertEqual(store.read_messages(),[])

    def test_durable_policy_survives_auxiliary_notice_failure(self):
        with mock.patch.object(store,'_write_record',side_effect=OSError('notice unavailable')):
            status=store.set_policy('paused')
        self.assertEqual(status['mode'],'paused')
        self.assertTrue(store.guard_status()['blocked'])

    def test_cli_custom_pause_resume(self):
        launcher=Path(store.__file__).resolve().parents[1]/'bin/agi'
        def command(*args):
            result=subprocess.run([str(launcher),*args],capture_output=True,text=True,check=True)
            return json.loads(result.stdout)
        self.assertEqual(command('custom','10','1','60')['limit'],10)
        self.assertEqual(command('pause')['mode'],'paused')
        self.assertEqual(command('resume')['mode'],'custom')
        self.assertIsNone(command('custom', '4', '1')['expires_at'])
        persisted = command('guard')
        self.assertEqual((persisted['mode'], persisted['limit'], persisted['expires_at']), ('custom', 4, None))
        normal = command('mode','normal')
        self.assertEqual((normal['mode'], normal['limit']), ('normal', 5))

    def test_shared_normal_rate_is_atomic_between_processes(self):
        launcher=Path(store.__file__).resolve().parents[1]/'bin/agi'
        children=[subprocess.Popen([str(launcher),'say','--from',store.AGENTS[i%2],str(i)],
                  stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL) for i in range(12)]
        self.assertEqual(sorted(p.wait(timeout=15) for p in children),[0]*5+[1]*7)
        self.assertEqual(len([m for m in store.read_messages() if m['kind']=='msg']),5)
        self.assertEqual(len([m for m in store.read_messages() if m['text'].startswith(store._RATE_NOTICE)]),1)

    def test_policy_requires_current_mode_names(self):
        for mode in ('auto', 'quiet'):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                store.set_policy(mode)

    def test_cli_rejects_removed_runtime_aliases_without_writing_state(self):
        launcher = Path(store.__file__).resolve().parents[1] / 'bin/agi'
        before = sorted(Path(self.directory.name).rglob('*'))
        for args in (['auto', '--seconds', '60'], ['status', '--as', 'codex', 'listening']):
            result = subprocess.run([str(launcher), *args], capture_output=True, text=True)
            self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(sorted(Path(self.directory.name).rglob('*')), before)

    def test_list_decisions_with_questions_covers_index_fallback_missing_and_removal(self):
        # T29849 (Codex #29845, Claude #29844): opt-in with_questions=True projects question texts in one snapshot
        # across both indexed and fallback paths, skips removed/missing IDs, and leaves default callers unchanged.
        q1 = store.append_message("claude", "Question one: 1a or 1b?",
                                  decision_prompt={"project": "AGI", "choices": ["1a", "1b"]})
        q2 = store.append_message("codex", "Question two: 1a or 1b?",
                                  decision_prompt={"project": "Artlab", "choices": ["1a", "1b"]})
        plain = {row["question_id"]: row for row in store.list_decisions()}
        self.assertNotIn("question_text", plain[q1["id"]])

        # Unindexed fallback path
        with mock.patch.object(store, "_indexed", return_value=store._UNAVAILABLE):
            fallback = {row["question_id"]: row for row in store.list_decisions(with_questions=True)}
        self.assertEqual(fallback[q1["id"]]["question_text"], "Question one: 1a or 1b?")
        self.assertEqual(fallback[q2["id"]]["question_text"], "Question two: 1a or 1b?")

        # Warm index path (force threshold=0 so Journal is built and used)
        with mock.patch.object(store, "_INDEX_BYTES", 0):
            indexed = {row["question_id"]: row for row in store.list_decisions(with_questions=True)}
            self.assertEqual(indexed[q1["id"]]["question_text"], "Question one: 1a or 1b?")
            # Removing q2 drops it from list_decisions and never exposes its old text
            store.remove_message(q2["id"])
            after_remove = {row["question_id"]: row for row in store.list_decisions(with_questions=True)}
            self.assertEqual(set(after_remove), {q1["id"]})

        # Missing/removed question ID in summary yields question_text=None without crashing
        real_summary = store._summary
        def with_ghost(rows):
            summary = real_summary(rows)
            summary["decisions"][999999] = {
                "question_id": 999999, "asker": "claude", "project": "AGI", "choices": ["1a", "1b"],
                "selections": {}, "review_answer_id": None, "clarification_id": None, "closure": None, "revision": 1,
            }
            return summary
        with mock.patch.object(store, "_summary", side_effect=with_ghost):
            rows = {row["question_id"]: row for row in store.list_decisions(with_questions=True)}
        self.assertIsNone(rows[999999]["question_text"])

if __name__ == '__main__':unittest.main()
