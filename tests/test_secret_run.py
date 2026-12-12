"""Approved consumer checks, with disposable chat, private policy and fake keyring."""
import contextlib
import importlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import cli, membership, on_demand, secret_run, store
from agi.ui import secrets
from tests.scratch_chat import native_room


class SecretRunTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH")))).resolve()
        native_room(self.home / "data")
        self.addCleanup(importlib.reload, store)
        self.enterContext(patch.dict(os.environ, AGI_DATA=str(self.home / "data")))
        importlib.reload(store)
        os.environ.pop("AGI_PARTICIPANT", None)
        self.terminal = self.enterContext(patch.object(sys, "stdin"))
        self.terminal.isatty.return_value = True
        directory = self.home / "workspace"
        directory.mkdir()
        self.enterContext(contextlib.chdir(directory))
        self.policy = self.home / "secret-grants"
        self.enterContext(patch.object(secret_run, "POLICY", self.policy))
        self.keyring = self.enterContext(patch.object(secrets, "for_consumer", return_value="dummy-canary"))
        self.runner = self.join("worker")
        self.argv = ["token", "--", "/usr/bin/true", "--fixed"]
        # A user namespace may report unmapped owners for system files. Control the owner in
        # the fixture only. Keep real modes, links, contents, descriptor and execution.
        self.consumer = Path(self.argv[2])
        self.owners = dict.fromkeys((self.consumer, *self.consumer.parents), 0)
        lstat = Path.lstat

        def metadata(path):
            info = lstat(path)
            if path not in self.owners:
                return info
            return os.stat_result((*info[:4], self.owners[path], *info[5:]))

        self.enterContext(patch.object(Path, "lstat", metadata))

    def test_unmapped_program_or_parent_owner_is_refused_before_lookup(self):
        for path in self.owners:
            with self.subTest(path=path), patch.dict(self.owners, {path: 65534}):
                message = self.call("plan", "worker", *self.argv, status=1)
                self.assertIn("system-owned", message)
        self.keyring.assert_not_called()

    def join(self, agent):
        store.configure_agent(agent, agent.title(), "violet")
        runner = on_demand.Participant(agent)
        membership.observe(agent, "session")
        membership.request_join(agent, "session", workspace=str(Path.cwd()))
        runner._save(dict(conversation="session", workspace=str(Path.cwd()), adapter="command-v1",
                          access_by_adapter=True, access="workspace", executable="fixture",
                          enabled=True, status="listening"))
        return runner

    def call(self, *args, status=0):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            actual = cli.main(["secret", *args])
        self.assertNotIn("dummy-canary", out.getvalue())
        self.assertEqual(actual, status, out.getvalue())
        return out.getvalue()

    def grant(self, agent="worker"):
        line = self.call("plan", agent, *self.argv)
        self.assertRegex(line, "^" + agent + " token [a-f0-9]{64}\n$")
        self.keyring.assert_not_called()
        with self.policy.open("a") as stream:
            stream.write(line)
        self.policy.chmod(0o600)
        return line

    def test_operator_entry_point_audits_first_and_only_passes_stdin(self):
        self.call("run", *self.argv, status=1)
        self.grant()
        self.assertEqual(secret_run.configured_names("worker"), ["token"])
        self.assertEqual(secret_run.configured_names("other"), [])
        def receive(name):
            self.assertEqual(name, "token")
            self.assertEqual(store.read_messages()[-1]["text"], "Secret use requested for worker: token")
            return "dummy-canary"
        self.keyring.side_effect = receive
        real = subprocess.run
        with patch.object(secret_run.subprocess, "run", wraps=real) as run:
            self.call("run", *self.argv)
            fd, = run.call_args.kwargs["pass_fds"]
            run.assert_any_call(self.argv[2:], executable=f"/proc/self/fd/{fd}", pass_fds=(fd,),
                                input=b"dummy-canary", env={}, cwd="/", timeout=30,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        self.assertNotIn("dummy-canary", str(store.read_messages()))

    def test_stale_command_membership_and_no_audit_fail_before_lookup(self):
        self.grant()
        for argv in (["bad name", *self.argv[1:]], ["other", *self.argv[1:]], self.argv[:-1],
                     self.argv + ["more"], ["token", self.argv[2], "--fixed"], ["token", "--", "true"]):
            self.call("run", *argv, status=1)
        with patch.object(secret_run, "_program", return_value=contextlib.nullcontext(("changed", 1))):
            self.call("run", *self.argv, status=1)
        state = self.runner._state()
        for change in (dict(access="read-only"), dict(access="full"), dict(enabled=False),
                       dict(conversation="different"), dict(workspace="/"), dict(executable="other"),
                       dict(access_by_adapter=False), dict(status="error"), dict(status="working")):
            self.runner._save(dict(state, **change))
            self.call("run", *self.argv, status=1)
        self.runner._save(state)
        with patch.object(store, "_write_record", side_effect=OSError("disk full")):
            self.call("run", *self.argv, status=1)
        membership.set_delivery_paused("worker", True)
        self.call("run", *self.argv, status=1)
        self.keyring.assert_not_called()

    def test_ambiguous_malformed_or_shared_grants_refused(self):
        line = self.grant()
        self.join("helper")
        self.grant("helper")
        self.call("run", *self.argv, status=1)
        for data in (line + line, line + "invalid", "worker token abc"):
            self.policy.write_text(data)
            self.call("run", *self.argv, status=1)
        self.policy.write_text(line)
        self.policy.chmod(0o644)
        self.call("run", *self.argv, status=1)
        self.keyring.assert_not_called()

    def test_agent_and_noninteractive_calls_do_not_reach_the_keyring(self):
        self.grant()
        with patch.dict(os.environ, AGI_PARTICIPANT="worker"):
            self.call("run", *self.argv, status=1)
        self.terminal.isatty.return_value = False
        self.call("run", *self.argv, status=1)
        self.keyring.assert_not_called()

    def test_links_and_workspace_program_refused(self):
        program = Path.cwd() / "consumer"
        program.symlink_to(self.argv[2])
        self.call("plan", "worker", "token", "--", str(program), status=1)
        program.unlink()
        program.write_text("test")
        program.chmod(0o755)
        self.call("plan", "worker", "token", "--", str(program), status=1)
        self.keyring.assert_not_called()

    def test_program_replaced_during_unlock(self):
        self.grant()
        program = secret_run._program
        with patch.object(secret_run, "_program", side_effect=[
                program(self.argv[2]), contextlib.nullcontext(("changed", 1))]), patch.object(
                    secret_run.subprocess, "run") as run:
            self.call("run", *self.argv, status=1)
            self.keyring.assert_called_once_with("token")
            run.assert_not_called()

    def test_recheck_after_unlock_and_never_report_provider_details(self):
        self.grant()
        self.keyring.side_effect = RuntimeError("dummy-canary")
        self.call("run", *self.argv, status=1)
        def revoke(name):
            self.policy.unlink()
            return "dummy-canary"
        self.keyring.side_effect = revoke
        self.call("run", *self.argv, status=1)
        self.assertEqual(self.keyring.call_count, 2)


if __name__ == "__main__":
    unittest.main()
