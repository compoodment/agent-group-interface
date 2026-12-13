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

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import history_view, journal_index, store
from agi.journal_index import Store


class IndexedJournalTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH")))
        self.root = Path(directory)
        self.addCleanup(importlib.reload, store)
        from tests.scratch_chat import native_room
        native_room(directory)
        self.enterContext(patch.dict(os.environ, AGI_DATA=directory))
        importlib.reload(store)
        self.enterContext(patch.object(store, "_INDEX_BYTES", 0))
        self.index = Store(directory)

    def test_only_a_first_build_reports_that_it_is_indexing(self):
        # T23236: the screen says "Indexing the chat…" only while an index is built from the start
        with patch.object(store, "_INDEX_BYTES", 1 << 20):
            for number in range(3):
                store.append_message("user", f"Message {number}")
        seen = []
        real = store._fold_summary

        def watching(*args):
            seen.append(journal_index.building())
            return real(*args)
        with patch.object(store, "_fold_summary", watching):
            with self.index.read():
                pass
            first, seen[:] = list(seen), []
            store.append_message("user", "One more")
            with self.index.read():
                pass
        self.assertTrue(first and all(first))
        self.assertFalse(any(seen))
        self.assertFalse(journal_index.building())

    def test_another_board_format_cannot_evict_the_current_checkpoint(self):
        with patch.object(store, "_INDEX_BYTES", 1 << 20):
            store.append_message("user", "First")
        with self.index.read() as rows:
            expected = rows.summary(store._fold_summary)
        for _ in range(2):
            # Another open reader checkpoints its own projection under the same index lock.
            with self.index.read() as rows, rows.db:
                rows.db.execute("CREATE TABLE IF NOT EXISTS board(last_id INTEGER, payload BLOB, digest BLOB)")
                rows.db.execute("DELETE FROM board")
                rows.db.execute("INSERT INTO board VALUES (1, ?, ?)", (b"{}", b"other format"))
            with self.index.read() as rows:
                self.assertEqual(rows.summary(lambda *_: self.fail("unexpected full journal replay")), expected)

    def test_parallel_board_formats_reuse_their_own_snapshots(self):
        with patch.object(store, "_INDEX_BYTES", 1 << 20):
            store.append_message("user", "First")
        with self.index.read() as rows:
            expected = rows.summary(store._fold_summary)
        for _ in range(2):
            with patch.object(journal_index, "_BOARD_FORMAT", "another-format"):
                with self.index.read() as rows, rows.db:
                    rows._save_board(dict(expected, streak=7))
            for version, streak in ((journal_index._BOARD_FORMAT, expected["streak"]), ("another-format", 7)):
                with patch.object(journal_index, "_BOARD_FORMAT", version), self.index.read() as rows:
                    loaded = rows.summary(lambda *_: self.fail("unexpected full journal replay"))
                    self.assertEqual(loaded["streak"], streak)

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
                db.execute("UPDATE boards SET payload=x'00'")
            db.close()
            self.assertEqual(store.window_status(), expected)

    def test_indexed_claim_reply_guard_and_retry_receipts_match_full_replay(self):
        full_replay = store._records
        with patch.object(store, "_records", side_effect=AssertionError("unexpected full replay")) as replay:
            source = store.append_message("user", "Please check")
            store.take_task("codex", source["id"], doing="Reading")
            self.assertEqual(store.task_claim(source["id"])["owner"], "codex")
            with self.assertRaises(store.ClaimConflict):
                store.take_task("claude", source["id"])
            args = dict(reply_to=source["id"], seen_through=0, with_hints=True, request_id="4"*32)
            with self.assertRaises(store.ClaimConflict):          # a peer keeps out of a held request (#25215)
                store.append_message("claude", "Found it", **args)
            replay.side_effect = full_replay                      # joining replays in full, as it did before
            store.join_task("claude", source["id"])               # a joined helper may reply, with the hint
            replay.side_effect = AssertionError("unexpected full replay")
            note = store.append_message("claude", "Found it", **args)
            self.assertEqual(note["task_hint"]["owner"], "codex")
            self.assertEqual(note["missed"], {"ids": [1, 2, 3], "more": False})   # with the join
            answer = store.append_message("codex", "Checked", primary_answer=source["id"])
            with self.assertRaises(store.ClaimConflict):
                store.append_message("codex", "Again", primary_answer=source["id"])
            self.assertEqual(store.append_message("claude", "Found it", **args), note)
            self.assertEqual(store.append_message("user", "Thanks", reply_to=answer["id"])["reply_to"], answer["id"])
            board = store.window_status()
            self.assertEqual(store.active_claims(), board[1])
            self.assertEqual(store.list_tasks(), board[3].tasks)
        with patch.object(store, "_INDEX_BYTES", sys.maxsize):
            self.assertEqual(store.append_message("claude", "Found it", **args), note)
            self.assertEqual(store.window_status()[3].tasks, board[3].tasks)
            self.assertEqual(store.last_id(), 6)

    def test_no_retry_after_a_write_reports_a_lost_receipt(self):
        append = store._append_line
        def lost(*args):
            append(*args)
            raise OSError("interrupted after append")
        with patch.object(store, "_append_line", side_effect=lost) as writes:
            with self.assertRaisesRegex(OSError, "interrupted"):
                store.append_message("user", "Once", request_id="5"*32)
            writes.assert_called_once()
        receipt = store.append_message("user", "Once", request_id="5"*32)
        self.assertEqual(store.read_messages(), [receipt])

    def test_index_may_not_follow_a_symlink_to_another_room(self):
        other = self.root / "other"
        other.mkdir()
        (other / "journal.sqlite").write_bytes(b"untouched")
        self.index.cache.symlink_to(other, target_is_directory=True)
        self.assertEqual(store.append_message("user", "Safe")["id"], 1)
        self.assertEqual(store.last_id(), 1)
        self.assertEqual((other / "journal.sqlite").read_bytes(), b"untouched")

    def test_first_board_replays_day_files_in_id_order_after_clock_rollback(self):
        store._prepare()
        stamp = "2026-01-02T10:00:00+00:00"
        for day, entries in (("02", [(1, "user", "msg", "Request"), (2, "codex", "claim", "task:1")]),
                             ("01", [(3, "codex", "release", "task:1")])):
            path = store.CHAT_DIR / f"2026-01-{day}.jsonl"
            path.write_text("".join(json.dumps(dict(id=n, sender=sender, kind=kind, text=text, ts=stamp)) + "\n"
                                    for n, sender, kind, text in entries))
        with patch.object(store, "_INDEX_BYTES", sys.maxsize):
            replay = store.window_status()
            catch_up = history_view.catch_up(0)
        with patch.object(store, "_records", side_effect=AssertionError("unexpected full replay")):
            indexed = store.window_status()
            self.assertEqual(indexed[:3], replay[:3])
            self.assertEqual(indexed[3].tasks, replay[3].tasks)
            self.assertEqual(history_view.catch_up(0), catch_up)
            self.assertEqual([m["id"] for m in store.search_messages("TASK:")], [2, 3])
            self.assertEqual([m["id"] for m in store.search_messages("TASK:", kind="claim")], [2])

    def test_tail_repair_reuses_an_unchanged_prefix_but_rejects_an_edited_one(self):
        store.append_message("user", "alpha")
        path, = store.CHAT_DIR.glob("*.jsonl")
        with path.open("ab") as stream:
            stream.write(b'{"id":2')
        self.assertEqual(store.last_id(), 1)
        with patch.object(Store, "discard", side_effect=AssertionError("rebuilding a verified prefix")):
            store.append_message("user", "beta")
            self.assertEqual(store.last_id(), 2)
        original = path.read_bytes()
        path.write_bytes(original + b'{"id":3')
        self.assertEqual(store.last_id(), 2)
        path.write_bytes(original.replace(b"alpha", b"gamma"))
        self.assertEqual(history_view.find("gamma")["messages"][0]["id"], 1)
        self.assertEqual(history_view.find("alpha")["messages"], [])


if __name__ == "__main__":
    unittest.main()
