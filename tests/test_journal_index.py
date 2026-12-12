"""Parity, isolation and interruption checks for the disposable SQLite index."""

from concurrent.futures import ThreadPoolExecutor
import importlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from agi import history_view, store
from agi.journal_index import Store


class IndexedJournalTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH")))
        self.root = Path(directory)
        self.addCleanup(importlib.reload, store)
        self.enterContext(patch.dict(os.environ, AGI_DATA=directory))
        importlib.reload(store)
        self.enterContext(patch.object(store, "_INDEX_BYTES", 0))
        self.index = Store(directory)

    def test_isolated_concurrent_reads_with_overlapping_ids(self):
        def read(name):
            root = self.root / name
            chat = root / "chat"
            chat.mkdir(parents=True)
            row = dict(id=1, ts="2025-01-01T00:00:00+00:00", kind="msg", sender="user", text=name, request_id="3"*32)
            (chat / "day.jsonl").write_text(json.dumps(row) + "\n")
            with Store(root).read() as view:
                self.assertEqual(view.receipt("3"*32), row)
                self.assertEqual(view.get(1), row)
                self.assertEqual(list(view.after(0)), [row])
                self.assertEqual(view.find(name, None, None, 1)["messages"], [row])
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(read, ("north", "south")))

    def test_board_and_queries_match_replay_across_appends_and_replacement(self):
        request = store.append_message("user", "Straße [.*] 1", request_id="1"*32)
        store.take_task("codex", request["id"], doing="Inspect")
        store.add_todo("codex", request["id"], "Project", "Request", "codex", "Check reply")
        reply = store.append_message("codex", "STRASSE [.*] 2", reply_to=request["id"])
        with patch.object(store, "_INDEX_BYTES", sys.maxsize):
            expected = store.window_status()
        with patch.object(store, "_records", side_effect=AssertionError("unexpected full replay")):
            for _ in range(2):
                result = store.window_status()
                self.assertEqual(result[:3], expected[:3])
                self.assertEqual(result[3][1:], expected[3][1:])
            self.assertIs(store.window_status(result[3])[3], result[3])
            self.assertEqual(history_view.find("strasse [.*]", limit=1), dict(messages=[reply], more=True))
            self.assertEqual(history_view.find("from:user STRASSE", before=reply["id"])["messages"], [request])
            self.assertEqual(store.read_messages(0, 1), [request])
            self.assertEqual(store.find_request("1"*32), request)
            store.append_message("user", "tail")
            self.assertEqual(store.window_status()[2], reply["id"] + 1)
        store.remove_message(request["id"])
        self.assertFalse(self.index.path.exists())
        self.assertEqual(history_view.find("from:user STRASSE")["messages"], [])
        self.assertTrue(store.append_message("user", request["text"], request_id="1"*32)["removed"])
        self.assertEqual(store.window_status()[3].tasks[0]["text"], store.find_request("1"*32)["text"])

    def test_interruption_after_log_sync_and_after_removal_replacement(self):
        store.append_message("user", "prefix")
        self.assertEqual(store.last_id(), 1)
        def interrupt(body):
            child = subprocess.run([sys.executable, "-B", "-c",
                                    "import os\nfrom agi import store\nstore._INDEX_BYTES=0\n" + body],
                                   cwd=store.CHECKOUT_ROOT, timeout=20)
            self.assertEqual(child.returncode, 73)
        interrupt("store._atomic_write=lambda *args: os._exit(73)\n"
                  "store.append_message('user','durable',request_id='2'*32)")
        receipt = store.append_message("user", "durable", request_id="2"*32)
        self.assertEqual(receipt["id"], 2)
        self.assertEqual(len(store.read_messages()), 2)
        interrupt("store._cleanup_removed_images=lambda *args: os._exit(73)\nstore.remove_message(2)")
        self.assertNotIn("durable", [m["text"] for m in store.read_messages()])
        notice = store.recover_message_removal()
        self.assertEqual(store.remove_message(2), notice)
        self.assertEqual(store.find_request("2"*32)["id"], 2)
        self.assertTrue(store.find_request("2"*32)["removed"])

    def test_ignores_partial_commit_and_invalidates_corrupt_index_and_same_size_edit(self):
        msg = store.append_message("user", "alpha")
        path, = store.CHAT_DIR.glob("*.jsonl")
        with path.open("ab") as stream:
            stream.write(b'{"id":2')
        self.assertEqual(store.read_messages(), [msg])
        store.append_message("user", "beta")
        self.assertEqual(store.last_id(), 2)
        self.index.path.write_bytes(b"corrupt")
        with patch.object(store, "_records", side_effect=AssertionError("expected an index rebuild")):
            self.assertEqual(store.last_id(), 2)
            path.write_bytes(path.read_bytes().replace(b"alpha", b"gamma"))
            self.assertEqual(store.read_messages()[0]["text"], "gamma")
            expected = store.window_status()
            db = sqlite3.connect(self.index.path)
            with db:
                db.execute("UPDATE board SET payload=x'00'")
            db.close()
            self.assertEqual(store.window_status(), expected)
