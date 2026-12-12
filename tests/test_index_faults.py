"""Verify that journal reads and retries recover from disposable index faults."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import importlib
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from threading import Barrier
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import history_view, store
from agi.journal_index import Store


class IndexFaultTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH")))
        self.addCleanup(importlib.reload, store)
        self.enterContext(patch.dict(os.environ, AGI_DATA=directory))
        importlib.reload(store)
        self.enterContext(patch.object(store, "_INDEX_BYTES", 0))
        self.index = Store(directory)

    def alter_index(self, sql, *params):
        with closing(sqlite3.connect(self.index.path)) as db, db:
            db.execute(sql, params)

    def test_corrupt_index_row_cannot_hide_committed_history(self):
        first = store.append_message("user", "First message")
        second = store.append_message("user", "Second message")
        self.assertEqual(store.read_messages(), [first, second])
        with self.subTest("incorrect search text"):
            self.alter_index("UPDATE record SET folded=? WHERE id=?", b"unrelated", first["id"])
            self.assertEqual(history_view.find("first message"), {"messages": [first], "more": False})
            self.assertEqual(history_view.find("unrelated"), {"messages": [], "more": False})
        with self.subTest("missing row"):
            self.alter_index("DELETE FROM record WHERE id=?", first["id"])
            self.assertEqual(store.read_messages(), [first, second])

    def test_missing_index_receipt_cannot_duplicate_a_send(self):
        request = "1" * 32
        first = store.append_message("user", "Send once", request_id=request)
        self.assertEqual(store.find_request(request), first)
        self.alter_index("UPDATE record SET request=NULL WHERE id=?", first["id"])
        self.assertEqual(store.append_message("user", "Send once", request_id=request), first)
        self.assertEqual(store.find_request(request), first)
        with patch.object(store, "_INDEX_BYTES", sys.maxsize):
            self.assertEqual(store.read_messages(), [first])

    def test_invalid_cached_offset_does_not_make_the_journal_unreadable(self):
        request = "2" * 32
        original = store.append_message("user", "Committed message", request_id=request)
        self.assertEqual(store.find_request(request), original)
        self.alter_index("UPDATE record SET offset=offset+1 WHERE id=?", original["id"])
        self.assertEqual(store.find_request(request), original)
        self.assertEqual(store.read_messages(), [original])

    def test_concurrent_retries_recover_an_unterminated_send_once(self):
        first = store.append_message("user", "Committed prefix")
        request = "3" * 32
        partial = dict(first, id=first["id"] + 1, text="Uncommitted text", request_id=request)
        suffix = json.dumps(partial).encode()
        path, = store.CHAT_DIR.glob("*.jsonl")
        with path.open("ab") as stream:
            stream.write(suffix)
        self.assertIsNone(store.find_request(request))
        start = Barrier(2, timeout=5)

        def send():
            start.wait()
            return store.append_message("user", "Retry after interruption", request_id=request)

        with ThreadPoolExecutor(max_workers=2) as pool:
            writes = [pool.submit(send) for _ in range(2)]
            original, replay = (write.result() for write in writes)
        self.assertEqual(original, replay)
        self.assertEqual(original["id"], first["id"] + 1)
        self.assertEqual(store.read_messages(), [first, original])
        recovered, = (store.DATA_DIR / "recovery").glob("*.partial")
        self.assertEqual(recovered.read_bytes(), suffix)

    def test_checkpoint_retains_helper_and_applies_historical_reminder_delivery(self):
        task = store.append_message("user", "Check the release")["id"]
        store.take_task("codex", task)
        todo = store.add_todo("claude", task, "Project", "Review release", "claude", "Check the notes")
        store.join_task("claude", task, todo_id=todo["id"])
        store.schedule_reminder("user", task, 1_800_000_000)
        prior = store.window_status()[3]
        self.assertEqual(prior.tasks[0]["helper_todos"], {"claude": todo["id"]})
        self.assertEqual(prior.tasks[0]["reminder_due"], 1_800_000_000)

        self.assertEqual(len(store.dispatch_due_reminders(now=1_800_000_001)), 1)
        indexed = store.window_status(prior)
        with patch.object(store, "_INDEX_BYTES", sys.maxsize):
            replayed = store.window_status()
        self.assertEqual(indexed[:3], replayed[:3])
        self.assertEqual(indexed[3][1:], replayed[3][1:])
        self.assertEqual(indexed[3].tasks[0]["helper_todos"], {"claude": todo["id"]})
        self.assertNotIn("reminder_due", indexed[3].tasks[0])


if __name__ == "__main__":
    unittest.main()
