"""Fresh process identities and self-refresh without touching a model or the user's conversation."""
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import membership, on_demand, runtime, store
from tests.scratch_chat import native_room


class RuntimeTree(unittest.TestCase):
    def test_only_documentation_changes_are_ignored(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir=os.getenv("AGI_SCRATCH"))))

        def commit(name):
            path = self.home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name)
            git("add", name)
            git("commit", "-qm", name)
            return git("rev-parse", "HEAD").strip()

        def git(*args):
            return subprocess.check_output(["git", "-C", self.home, "-c", "user.name=Test",
                                            "-c", "user.email=t@example.org", "-c", "commit.gpgsign=false",
                                            *args], text=True)

        git("init", "-q")
        with patch.object(runtime, "ROOT", self.home):
            base = commit("agi/runtime.py")
            self.assertTrue(runtime.same_code(base, commit("README.md")))
            self.assertFalse(runtime.same_code("f" * 40, base))
            for path in ("agi/ui/app.py", "agi/watch.py", "VERSION", "bin/agi"):
                after = commit(path)
                self.assertFalse(runtime.same_code(base, after))
                base = after


class Runtime(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir=os.getenv("AGI_SCRATCH"))))
        data = self.home / "data"
        native_room(data)
        self.addCleanup(importlib.reload, store)
        self.enterContext(patch.dict(os.environ, AGI_DATA=str(data)))
        importlib.reload(store)
        store.configure_agent("worker", "Worker", "cyan")
        self.runner = on_demand.Agent("worker")
        self.conversation = "fixture"
        membership.observe("worker", self.conversation)
        self.selected = membership.request_join("worker", self.conversation)
        self.runner._save(dict(enabled=True, status="listening", error="", conversation=self.conversation,
                               timeout=15, workspace=str(self.home), floor=0, attempted=0))
        self.enterContext(patch.object(runtime, "ROOT", self.home))
        self.old = "a" * 40
        self.new = "b" * 40
        (self.home / "BUILD_COMMIT").write_text(self.old)
        self.listener = runtime.Listener("runner", "worker")
        self.git = self.home / ".git"
        self.git.mkdir()
        self.head = self.enterContext(patch.object(runtime, "head", return_value=self.new))
        self.clean = self.enterContext(patch.object(runtime, "clean", return_value=True))
        self.enterContext(patch.object(runtime, "SETTLE_S", 0))
        self.rev = self.enterContext(patch.object(runtime, "revision", return_value=self.new))
        self.probe = self.enterContext(patch.object(runtime.subprocess, "run"))
        self.probe.return_value.returncode = 0
        self.probe.return_value.stdout = str(self.home)
        self.replace = self.enterContext(patch.object(runtime.os, "execv", side_effect=OSError("cannot exec")))

    def refresh(self):
        with self.listener.acquire(self.runner._path("-runner.lock")) as lease:
            self.fd = lease.fileno()
            self.listener.refresh(store.bridge_directory(), self.runner._state, self.conversation,
                                  prefix="agent-worker-")
            self.assertFalse(os.get_inheritable(self.fd))

    def test_competing_start_sees_running_during_real_exec_and_after_adoption(self):
        path = self.runner._path("-runner.lock")
        child = """
import os, sys
from agi import on_demand, runtime
runner = on_demand.Agent("worker")
path = runner._path("-runner.lock")
if len(sys.argv) == 1:
    first = runtime.Listener("runner", "worker")
    with first.acquire(path):
        first._replace([sys.executable, "-B", "-c", os.environ["LEASE_TEST"]])
assert runner.status()["running"], "competing Start sees an unowned session during exec"
with runtime.Listener("runner", "worker", sys.argv[1]).acquire(path) as lease:
    assert not os.get_inheritable(lease.fileno())
    assert runner.status()["running"]
"""
        with subprocess.Popen([sys.executable, "-B", "-c", child], cwd=store.CHECKOUT_ROOT,
                              env=dict(os.environ, LEASE_TEST=child)) as process:
            self.assertEqual(process.wait(timeout=20), 0)
        self.assertFalse(self.runner.status()["running"])
        with store._file_lock(path) as other, self.assertRaisesRegex(ValueError, "Wrong listener lock"):
            runtime.Listener("runner", "worker", other.fileno()).acquire(self.runner._path(".json"))

    def test_only_live_records_and_loaded_revision(self):
        row, = runtime.processes()
        self.assertEqual((row["revision"], row["pid"], row["agent"]), (self.old, os.getpid(), "worker"))
        path = store.bridge_directory() / "processes" / f"{os.getpid()}.json"
        data = json.loads(path.read_bytes())
        for change in (dict(boot="previous"), dict(started=-1), dict(pid=4)):
            path.write_text(json.dumps(dict(data, **change)))
            self.assertEqual(runtime.processes(), [])
        path.write_text("invalid")
        self.assertEqual(runtime.processes(), [])

    def test_exec_failure_keeps_cursor_session_and_draft_without_a_retry_loop(self):
        before = self.runner._state()
        message = store.append_message("claude", "Quiet")["id"]
        store.set_ack("worker", message)
        draft = store.DATA_DIR / "drafts" / "window.json"
        draft.parent.mkdir()
        draft.write_text("unsent")
        self.refresh()
        self.refresh()
        self.replace.assert_called_once_with(sys.executable, [sys.executable, "-P", "-m", "agi.on_demand",
                                                            "worker", self.selected["revision"], str(self.fd)])
        self.assertEqual(self.runner._state(), before)
        self.assertEqual(store.get_ack("worker"), message)
        self.assertEqual(membership.status("worker")["revision"], self.selected["revision"])
        self.assertEqual(draft.read_text(), "unsent")
        self.assertEqual(store.last_id(), message)

    def test_a_new_head_waits_until_it_has_settled(self):
        with patch.object(runtime, "SETTLE_S", 60):
            self.refresh()
            self.refresh()
        self.replace.assert_not_called()                     # seen, but not yet for a minute
        self.listener.seen = (self.new, runtime.time.monotonic() - 61)
        self.refresh()
        self.replace.assert_called_once()

    def test_a_dirty_or_switching_checkout_keeps_the_loaded_code(self):
        # Codex, #26627: a branch change is a reload, a half-done checkout or local edits are not
        self.clean.return_value = False
        self.refresh()
        self.refresh()
        self.replace.assert_not_called()
        self.clean.return_value = True
        self.refresh()
        self.replace.assert_called_once()

    def test_a_tree_that_changes_during_the_probe_is_not_loaded(self):
        # Codex, #26635: the import probe takes a moment, and a git checkout takes no lock
        def dirty_during_probe(*args, **kwargs):
            self.clean.return_value = False
            return self.probe.return_value
        self.probe.side_effect = dirty_during_probe
        self.refresh()
        self.replace.assert_not_called()
        self.assertIsNone(self.listener.seen, "it waits for the tree to settle again")
        moved = "c" * 40
        def moved_during_probe(*args, **kwargs):
            self.head.return_value = moved
            return self.probe.return_value
        self.clean.return_value, self.probe.side_effect, self.listener.checked = True, moved_during_probe, None
        self.refresh()
        self.replace.assert_not_called()

    def test_import_failure_leaves_the_existing_listener_alone(self):
        self.probe.return_value.returncode = 1
        self.refresh()
        self.refresh()
        self.replace.assert_not_called()
        self.probe.assert_called_once()
        self.assertEqual(self.runner._state()["status"], "listening")

    def test_skip_busy_unavailable_paused_stopped_or_uncertain_session(self):
        original = self.runner._state()
        for change in (dict(enabled=False), dict(error="quota"), dict(status="working"), dict(attempted=1),
                       dict(conversation="different"), dict(delivery_test=dict(state="queued")),
                       dict(status="starting"), dict(status="error", error="quota", reported_error=False),
                       dict(status="error", error="", reported_error=True)):
            self.runner._save(dict(original, **change))
            self.refresh()
        self.runner._save(original)
        for path in (self.git / "agi-integration.lock", store.bridge_directory() / "sign-in.lock",
                     self.runner._path("-manager.lock")):
            with store._file_lock(path):
                self.refresh()
        membership.set_delivery_paused("worker", True)
        self.refresh()
        membership.set_delivery_paused("worker", False)
        self.rev.return_value = None
        self.refresh()
        self.rev.return_value = self.new
        membership.leave("worker")
        self.refresh()
        self.replace.assert_not_called()

    def test_early_rejection_skips_git_clean_and_import_probe(self):
        # T29351: non-idle state or paused membership skips before clean(ROOT) or import probe
        original = self.runner._state()
        with patch.object(runtime, "clean", side_effect=AssertionError("unexpected clean()")):
            for change in (dict(enabled=False), dict(status="working"), dict(error="signed out"),
                           dict(status="error", error="signed out", reported_error=False),
                           dict(status="error", error="", reported_error=True)):
                self.runner._save(dict(original, **change))
                self.refresh()
            self.runner._save(original)
            membership.set_delivery_paused("worker", True)
            self.refresh()
            membership.set_delivery_paused("worker", False)
        self.probe.assert_not_called()
        self.replace.assert_not_called()

    def test_state_change_between_precheck_and_locked_check_blocks_replace(self):
        # T29351: a state transition after the unlocked pre-check must still be caught under lock
        original = self.runner._state()

        def mutate_during_clean(_root):
            self.runner._save(dict(original, error="signed out"))
            return True

        with patch.object(runtime, "clean", side_effect=mutate_during_clean):
            self.refresh()
        self.replace.assert_not_called()

    def test_refresh_rechecks_membership_without_rejoining(self):
        with patch.object(membership, "request_join", side_effect=AssertionError), \
                patch.object(membership, "resume", side_effect=AssertionError), \
                patch.object(self.runner, "_claim_wake", return_value=None) as claim, \
                patch.object(store, "wait_for_change", side_effect=InterruptedError):
            self.runner.watch(refresh_revision="other")
            claim.assert_not_called()
            with self.assertRaises(InterruptedError):
                self.runner.watch(refresh_revision=self.selected["revision"])
            claim.assert_called_once()

    def test_post_retry_listening_with_reported_error_reloads_within_attempted_limit(self):
        # T29540: agi agent retry clears error and sets listening while leaving reported_error=True
        original = self.runner._state()
        self.runner._save(dict(original, status="listening", error="", reported_error=True, attempted=1))
        self.refresh()
        self.replace.assert_not_called()

        self.runner._save(dict(original, status="listening", error="", reported_error=True, attempted=0))
        self.refresh()
        self.replace.assert_called_once()

    def test_resting_reported_error_runner_reloads_preserves_state_and_wakes_only_on_new_message(self):
        # T29540: a completed, reported failure reloads with attempted > ack without re-running or re-reporting
        old_msg = store.append_message("user", "@worker old failed ask")
        original = self.runner._state()
        errored = dict(original, status="error", error="signed out", reported_error=True,
                       floor=0, attempted=old_msg["id"])
        self.runner._save(errored)
        before_reports = sum(1 for m in store.read_messages(0) if "signed out" in m.get("text", ""))

        self.refresh()
        self.replace.assert_called_once()
        argv = self.replace.call_args.args[1]
        self.assertEqual(argv[-3:-1], ["worker", self.selected["revision"]])

        # Simulate the replacement process starting with --refresh-revision: no provider call on old batch.
        provider_calls = []

        class FakeAdapter:
            @staticmethod
            def run_turn(workspace, conversation, prompt, **kwargs):
                provider_calls.append(prompt)
                store.set_ack("worker", store.last_id())

        adapter_name = errored.get("adapter") or "fake"
        self.runner._save(dict(errored, adapter=adapter_name, workspace=str(self.git.parent), executable="fake",
                               model="", timeout=30, tools={}))
        with patch.dict(on_demand.ADAPTERS, {adapter_name: FakeAdapter}), \
                patch.object(store, "wait_for_change", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.runner.watch(refresh_revision=self.selected["revision"])

        self.assertEqual(provider_calls, [])
        after = self.runner._state()
        self.assertEqual(store.get_ack("worker"), 0)
        self.assertEqual((after["status"], after["error"], after["reported_error"], after["floor"], after["attempted"]),
                         ("error", "signed out", True, 0, old_msg["id"]))
        after_reports = sum(1 for m in store.read_messages(0) if "signed out" in m.get("text", ""))
        self.assertEqual(after_reports, before_reports)

        # A newer eligible direct message still wakes the replaced runner normally.
        new_msg = store.append_message("user", "@worker fresh ask")
        with patch.dict(on_demand.ADAPTERS, {adapter_name: FakeAdapter}), \
                patch.object(store, "wait_for_change", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.runner.watch(refresh_revision=self.selected["revision"])
        self.assertEqual(len(provider_calls), 1)
        self.assertEqual(store.get_ack("worker"), new_msg["id"])

    def test_resting_error_reload_aborts_on_pause_or_session_switch_during_probe(self):
        original = self.runner._state()
        errored = dict(original, status="error", error="signed out", reported_error=True, attempted=5)
        self.runner._save(errored)

        def pause_during_probe(*args, **kwargs):
            membership.set_delivery_paused("worker", True)
            return self.probe.return_value

        self.probe.side_effect = pause_during_probe
        self.refresh()
        self.replace.assert_not_called()
        membership.set_delivery_paused("worker", False)

        def switch_session_during_probe(*args, **kwargs):
            membership.request_join("worker", "other-session")
            return self.probe.return_value

        self.listener.checked = None
        self.probe.side_effect = switch_session_during_probe
        self.refresh()
        self.replace.assert_not_called()

    def test_bridge_requires_same_process_and_no_pending_delivery(self):
        self.listener.role = "bridge"
        current = dict(thread=self.conversation, pid=os.getpid(), enabled=True, status="listening", pending=None)
        selected = membership.status("worker")
        self.assertTrue(self.listener.idle(current, selected, self.conversation))
        for change in (dict(pid=-1), dict(status="working"), dict(pending={"id": "wake"}),
                       dict(probe_requested=True), dict(withdrawals=[1])):
            self.assertFalse(self.listener.idle(dict(current, **change), selected, self.conversation))


if __name__ == "__main__":
    unittest.main()


class HeadAndCleanTests(unittest.TestCase):
    """What a listener reads to decide: the commit checked out, and whether the tree is settled."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=os.getenv("AGI_SCRATCH"))))
        run = lambda *args: subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)
        run("init", "-q", "-b", "main")
        run("config", "user.email", "test@example.invalid")
        run("config", "user.name", "Test")
        (self.root / "file.txt").write_text("one\n")
        run("add", "file.txt")
        run("commit", "-q", "-m", "one")
        self.run_git = run
        self.tip = subprocess.run(["git", "-C", str(self.root), "rev-parse", "HEAD"], check=True,
                                  capture_output=True, text=True).stdout.strip()

    def test_head_reads_a_branch_a_packed_branch_and_a_detached_head(self):
        git = self.root / ".git"
        self.assertEqual(runtime.head(git), self.tip)
        self.run_git("pack-refs", "--all")
        self.assertFalse((git / "refs/heads/main").exists())
        self.assertEqual(runtime.head(git), self.tip)
        self.run_git("checkout", "-q", "--detach")
        self.assertEqual(runtime.head(git), self.tip)

    def test_clean_ignores_untracked_files_but_not_edits_or_a_checkout_under_way(self):
        self.assertTrue(runtime.clean(self.root))
        (self.root / "new.txt").write_text("untracked\n")
        self.assertTrue(runtime.clean(self.root))
        (self.root / "file.txt").write_text("two\n")
        self.assertFalse(runtime.clean(self.root))
        self.run_git("checkout", "-q", "--", "file.txt")
        (self.root / ".git" / "index.lock").write_text("")
        self.assertFalse(runtime.clean(self.root))

    def test_clean_uses_no_optional_locks_and_does_not_write_index(self):
        # T29281: read-only status checks must never take .git/index.lock or refresh the index
        index = self.root / ".git" / "index"
        tracked = self.root / "file.txt"
        before_stat = index.stat()
        os.utime(tracked, (before_stat.st_atime + 60, before_stat.st_mtime + 60))
        seen_commands = []
        real_run = runtime.subprocess.run

        def spy(cmd, *args, **kwargs):
            seen_commands.append(list(cmd))
            return real_run(cmd, *args, **kwargs)

        with patch.object(runtime.subprocess, "run", side_effect=spy):
            self.assertTrue(runtime.clean(self.root))
        self.assertEqual(len(seen_commands), 1)
        self.assertIn("--no-optional-locks", seen_commands[0])
        self.assertFalse((self.root / ".git" / "index.lock").exists())
        after_stat = index.stat()
        self.assertEqual((after_stat.st_ino, after_stat.st_mtime_ns), (before_stat.st_ino, before_stat.st_mtime_ns))
