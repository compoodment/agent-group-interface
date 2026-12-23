"""A tool server follows main while idle without losing a request (T25124; Codex, #25123): it reads stdin into its
own buffer, answers every complete line before it may reload, never reloads under half a line, and after the reload
the same connection keeps working, with the client told the tools may have changed."""

import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PROBE = '''
"""A small server for the reload test."""
import os
from agi.mcp_stdio import StdioServer, tool

VERSION = "old"


class Probe(StdioServer):
    RELOAD_MODULE = "agi._reload_probe"

    def __init__(self):
        super().__init__(None, [tool("which", "This code's version and process")], name="probe", version="1",
                         instructions="", require_version=False)

    def call_tool(self, name, arguments):
        return f"{VERSION} {os.getpid()}", False


if __name__ == "__main__":
    if os.environ.get("PROBE_CAP"):                            # a small request limit, to test it with short lines
        import agi.mcp_stdio
        agi.mcp_stdio.MAX_REQUEST = int(os.environ["PROBE_CAP"])
    Probe().serve()
'''


class ReloadTests(unittest.TestCase):
    def setUp(self):
        self.start()

    def start(self, **extra):
        if getattr(self, "proc", None) is not None:              # restarting with other settings
            self.stop()
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH"))))
        shutil.copytree(ROOT / "agi", self.directory / "agi", ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("VERSION", "CHANGELOG.md"):                    # read by the package at import
            shutil.copy(ROOT / name, self.directory / name)
        self.probe = self.directory / "agi" / "_reload_probe.py"
        self.probe.write_text(PROBE)
        env = dict(os.environ, PYTHONPATH=str(self.directory), AGI_MCP_CODE_CHECK_S="0.1", AGI_MCP_SETTLE_CODE_S="0.3")
        env.pop("AGI_MCP_RESUMED", None)
        env.update(extra)
        record_stderr = env.pop("RECORD_STDERR", False)
        self.stderr_file = self.directory / "probe.err"
        self.stderr = open(self.stderr_file, "a+b") if record_stderr else subprocess.DEVNULL
        self.proc = subprocess.Popen([sys.executable, "-P", "-m", "agi._reload_probe"], cwd=self.directory, env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.stderr)
        self.addCleanup(self.stop)
        self.lines = queue.Queue()
        threading.Thread(target=self.pump, daemon=True).start()

    def stop(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(5)
        for stream in (self.proc.stdin, self.proc.stdout):
            stream.close()
        if self.stderr not in (None, subprocess.DEVNULL):
            self.stderr.close()

    def pump(self):
        for line in self.proc.stdout:
            self.lines.put(json.loads(line))

    def write(self, data):
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def request(self, ident, method, params=None):
        return json.dumps(dict(jsonrpc="2.0", id=ident, method=method, params=params or {})).encode() + b"\n"

    def answers(self, count, seconds=10):
        got = []
        deadline = time.monotonic() + seconds
        while len(got) < count and time.monotonic() < deadline:
            try:
                got.append(self.lines.get(timeout=0.2))
            except queue.Empty:
                pass
        return got

    def which(self, ident):
        return self.request(ident, "tools/call", {"name": "which", "arguments": {}})

    def reload(self):
        """Change the code on disk and wait for the server to replace itself (its list_changed notice)."""
        self.probe.write_text(PROBE.replace('VERSION = "old"', 'VERSION = "newer"'))
        notice, = self.answers(1, 15)
        self.assertEqual(notice.get("method"), "notifications/tools/list_changed")

    def text(self, answer):
        return answer["result"]["content"][0]["text"]

    def test_two_requests_in_one_write_are_both_answered(self):
        self.write(self.request(1, "initialize") + self.which(2))
        first, second = self.answers(2)
        self.assertEqual((first["id"], second["id"]), (1, 2))
        self.assertTrue(self.text(second).startswith("old "))

    def test_half_a_request_holds_a_reload_back_and_is_answered_whole(self):
        self.write(self.request(1, "initialize"))
        self.answers(1)
        call = self.which(2)
        self.write(call[:10])                                      # half a line, then the code changes
        self.probe.write_text(PROBE.replace('VERSION = "old"', 'VERSION = "newer"'))
        time.sleep(1.0)                                            # well past settling: no reload under half a line
        self.write(call[10:])
        answer, = self.answers(1)
        self.assertEqual(answer["id"], 2)
        self.assertTrue(self.text(answer).startswith("old "), "the old code answered the call it had begun")

    def test_after_a_reload_the_same_connection_works_and_nothing_is_answered_twice(self):
        self.write(self.request(1, "initialize"))
        self.answers(1)
        self.write(self.which(2))
        before, = self.answers(1)
        old_pid = self.text(before).split()[1]
        self.reload()
        self.write(self.which(3))                                  # no new initialize: the client wouldn't send one
        after = self.answers(2, 3)
        self.assertEqual([answer["id"] for answer in after], [3], "#2 is not answered again")
        version, pid = self.text(after[0]).split()
        # "newer", not "new": a same-sized edit in the same second can be served from Python's bytecode cache
        self.assertEqual((version, pid), ("newer", old_pid), "new code, same process and pipes")


    def test_a_reloading_server_says_its_tools_can_change(self):
        self.write(self.request(1, "initialize"))
        answer, = self.answers(1)
        self.assertEqual(answer["result"]["capabilities"]["tools"], {"listChanged": True})

    def test_the_size_limit_is_per_request_not_per_read(self):
        # Codex, #25132: two requests under the limit, together over it, got one size error and a disconnect
        self.start(PROBE_CAP="100")
        first, second = self.request(1, "initialize"), self.request(2, "ping")
        self.assertLess(len(first), 100)
        self.assertLess(len(second), 100)
        self.assertGreater(len(first + second), 100)
        self.write(first + second)
        self.assertEqual([answer.get("id") for answer in self.answers(2)], [1, 2])
        self.write(b'{"jsonrpc":"2.0","id":3,"method":"ping","params":{"pad":"' + b"x" * 200 + b'"}}\n')
        answer, = self.answers(1)
        self.assertEqual(answer["error"]["message"], "Request too large")

    def test_a_broken_merge_is_reported_not_silent(self):
        # opencode, #25189: the channel logged a failing import; the shared loop stayed silent and a broken main
        # stranded a stale server with no signal. The server says so on stderr, and keeps the old code running.
        self.start(RECORD_STDERR=True)
        self.write(self.request(1, "initialize"))
        self.answers(1)
        self.probe.write_text("this is not python (\n")   # the merge writes broken code; the server must say so
        logged = b""
        for _ in range(50):                              # code check 0.1 s + settle 0.3 s, then the import probe
            time.sleep(0.2)
            self.stderr.seek(0)
            logged = self.stderr.read()
            if b"doesn't import" in logged:
                break
        self.assertIn(b"doesn't import", logged)
        self.assertIn(b"agi._reload_probe", logged)
        self.write(self.which(2))
        answer, = self.answers(1)
        self.assertEqual(self.text(answer).split()[0], "old", "still serving the version that runs")

    def test_a_hung_import_probe_times_out_promptly_and_keeps_serving(self):
        # T29621 (admin #29714, Codex #29716): a timed-out import logs "timed out", retries at most once
        # for the same stamp, and keeps serving the running version.
        self.start(RECORD_STDERR=True, AGI_MCP_IMPORT_TIMEOUT_S="0.2")
        self.write(self.request(1, "initialize"))
        self.answers(1)
        self.probe.write_text("import time\ntime.sleep(10)\n")
        logged = b""
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            time.sleep(0.1)
            self.stderr.seek(0)
            logged = self.stderr.read()
            if b"timed out again" in logged:
                break
        self.assertIn(b"timed out; will retry once", logged)
        self.assertIn(b"timed out again", logged)
        self.assertNotIn(b"doesn't import", logged)
        self.write(self.which(2))
        answer, = self.answers(1, 5)
        self.assertEqual(self.text(answer).split()[0], "old")

    def test_continuous_calls_reload_on_monotonic_deadline_without_idle_timeout(self):
        # T29621: a client sending back-to-back requests (e.g. chat_wait) still reloads once code settles
        self.start(AGI_MCP_CODE_CHECK_S="0.2", AGI_MCP_SETTLE_CODE_S="0.3")
        self.write(self.request(1, "initialize"))
        self.answers(1)
        self.probe.write_text(PROBE.replace('VERSION = "old"', 'VERSION = "newer"'))
        reloaded = False
        req_id = 2
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self.write(self.which(req_id))
            got = self.answers(1, 5)
            self.assertEqual(len(got), 1)
            msg = got[0]
            if msg.get("method") == "notifications/tools/list_changed":
                msg, = self.answers(1, 5)
            self.assertEqual(msg["id"], req_id)
            if self.text(msg).startswith("newer "):
                reloaded = True
                break
            req_id += 1
            time.sleep(0.05)                                # faster than CODE_CHECK_S=0.2: never hits idle timeout
        self.assertTrue(reloaded, "back-to-back requests must still reach the reload check")


class SshMcpReloadTests(unittest.TestCase):
    """T29621: agi-mcp-ssh safely self-reloads without listChanged, without hijacking a newer connection,
    and strips forged resume variables on every fresh wrapper entry."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH"))))
        shutil.copytree(ROOT / "agi", self.root / "agi", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "bin", self.root / "bin")
        for name in ("VERSION", "CHANGELOG.md"):
            shutil.copy(ROOT / name, self.root / name)
        self.data = self.root / "data"
        self.data.mkdir()
        # Register a disposable SSH agent in this isolated data dir using a subprocess so our own store stays untouched.
        setup = (
            "import json, sys; sys.path.insert(0, sys.argv[1]); "
            "from agi import ssh_agents; "
            "key = 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBi9u7FY+zGn5mVFsgifmTOTGZRvL/sD2CJdsajVp5U4 remote'; "
            "reg = ssh_agents.register('remote', key, scope='all'); "
            "print(json.dumps(reg))"
        )
        env = dict(os.environ, AGI_DATA=str(self.data), PYTHONPATH=str(self.root))
        out = subprocess.check_output([sys.executable, "-P", "-c", setup, str(self.root)], env=env, text=True)
        self.reg = json.loads(out)["registration"]
        self.procs = []
        self.addCleanup(self._cleanup_procs)

    def _cleanup_procs(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
            proc.wait(5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

    def _launch(self, **extra_env):
        env = dict(os.environ, AGI_MCP_CODE_CHECK_S="0.1", AGI_MCP_SETTLE_CODE_S="0.3")
        env.pop("AGI_MCP_RESUMED", None)
        env.pop("AGI_SSH_RESUME_FD", None)
        env.update(extra_env)
        proc = subprocess.Popen(
            [str(self.root / "bin" / "agi-mcp-ssh"), "--data", str(self.data),
             "--as", "remote", "--registration", self.reg, "--scope", "all"],
            cwd=self.root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.procs.append(proc)
        lines = queue.Queue()

        def pump():
            for raw in proc.stdout:
                lines.put(json.loads(raw))

        threading.Thread(target=pump, daemon=True).start()
        return proc, lines

    def _req(self, ident, method, params=None):
        return json.dumps(dict(jsonrpc="2.0", id=ident, method=method, params=params or {})).encode() + b"\n"

    def _send(self, proc, data):
        proc.stdin.write(data)
        proc.stdin.flush()

    def _read(self, lines, count=1, seconds=10):
        got = []
        deadline = time.monotonic() + seconds
        while len(got) < count and time.monotonic() < deadline:
            try:
                got.append(lines.get(timeout=0.1))
            except queue.Empty:
                pass
        return got

    def _current_connection(self):
        code = (
            "import json, sys; sys.path.insert(0, sys.argv[1]); "
            "from agi import ssh_agents; "
            "print((ssh_agents._connection_path('remote').read_text()))"
        )
        env = dict(os.environ, AGI_DATA=str(self.data), PYTHONPATH=str(self.root))
        raw = subprocess.check_output([sys.executable, "-P", "-c", code, str(self.root)], env=env, text=True)
        return json.loads(raw)["connection"]

    def _touch_ssh_mcp(self, marker):
        path = self.root / "agi" / "ssh_mcp.py"
        text = path.read_text(encoding="utf-8")
        path.write_text(text + f"\n# {marker}\n", encoding="utf-8")

    def test_wrapper_strips_forged_resume_vars_and_omits_list_changed(self):
        proc, lines = self._launch(AGI_MCP_RESUMED="1", AGI_SSH_RESUME_FD="99")
        # Before initialize: tools/list must be refused (proving AGI_MCP_RESUMED=1 and AGI_SSH_RESUME_FD were stripped)
        self._send(proc, self._req(1, "tools/list"))
        first, = self._read(lines, 1)
        self.assertEqual(first["error"]["code"], -32002)
        self.assertTrue(self._current_connection())
        # Initialize succeeds and does NOT advertise listChanged
        self._send(proc, self._req(2, "initialize", {"protocolVersion": "2025-11-25"}))
        init, = self._read(lines, 1)
        self.assertEqual(init["result"]["capabilities"]["tools"], {})

    def test_ssh_mcp_reloads_between_continuous_waits_without_list_changed_or_connect(self):
        proc, lines = self._launch()
        self._send(proc, self._req(1, "initialize", {"protocolVersion": "2025-11-25"}))
        self._read(lines, 1)
        conn_before = self._current_connection()
        # Bump version string in disposable copy so we can prove the new code is live
        ssh_file = self.root / "agi" / "ssh_mcp.py"
        ssh_file.write_text(ssh_file.read_text(encoding="utf-8").replace('name="agi-ssh"', 'name="agi-ssh-v2"'),
                            encoding="utf-8")
        # Drive back-to-back chat_wait(1) calls (faster than idle timeout) until reload occurs
        notifications = []
        req_id = 2
        for _ in range(4):
            self._send(proc, self._req(req_id, "tools/call", {"name": "chat_wait", "arguments": {"timeout": 1}}))
            got = self._read(lines, 1, seconds=5)
            self.assertEqual(len(got), 1)
            if "method" in got[0]:
                notifications.append(got[0])
                got = self._read(lines, 1, seconds=5)
            self.assertEqual(got[0]["id"], req_id)
            req_id += 1
        self.assertEqual(notifications, [], "SSH MCP must never emit unsolicited list_changed")
        self.assertEqual(self._current_connection(), conn_before, "reload must keep the same connection ID")
        # Verify new code is actually running by checking handshake serverInfo.name on a fresh initialize call
        self._send(proc, self._req(req_id, "initialize", {"protocolVersion": "2025-11-25"}))
        reinit, = self._read(lines, 1)
        self.assertEqual(reinit["result"]["serverInfo"]["name"], "agi-ssh-v2")

    def _wait_connection(self, seconds=10):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            try:
                return self._current_connection()
            except subprocess.CalledProcessError:
                time.sleep(0.05)
        return self._current_connection()

    def test_ssh_mcp_reload_before_initialize_preserves_connection_without_notification(self):
        proc, lines = self._launch()
        # Send one ping before editing so the initial code_stamp is established pre-initialize.
        self._send(proc, self._req(1, "ping"))
        pong, = self._read(lines, 1, seconds=5)
        self.assertEqual(pong["id"], 1)
        conn_before = self._current_connection()
        marker = self.root / "reloaded.marker"
        ssh_file = self.root / "agi" / "ssh_mcp.py"
        edited = ssh_file.read_text(encoding="utf-8").replace(
            'name="agi-ssh"', 'name="agi-ssh-preinit"'
        ).replace(
            'server.serve()',
            f'from pathlib import Path as _P; _P({str(marker)!r}).write_text("ok"); server.serve()'
        )
        ssh_file.write_text(edited, encoding="utf-8")
        # Wait for the replacement process to reach serve() before sending the single initialize.
        deadline = time.monotonic() + 10
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(marker.exists(), "pre-init server must reload into the replacement process")
        self.assertEqual(self._read(lines, 1, seconds=0.1), [], "no notification before initialize")
        self.assertEqual(self._current_connection(), conn_before, "pre-init reload must not call connect()")
        self._send(proc, self._req(2, "initialize", {"protocolVersion": "2025-11-25"}))
        init, = self._read(lines, 1, seconds=5)
        self.assertEqual(init["id"], 2)
        self.assertEqual(init["result"]["serverInfo"]["name"], "agi-ssh-preinit")

    def test_exec_failure_keeps_serving_original_connection_without_leaking_fd(self):
        # T29621 (Codex, #29633, #29638): OSError in os.execve must log to stderr, close the resume pipe,
        # skip retrying the same stamp, and keep serving the original connection ID.
        code = (
            "import io, json, os, sys, threading, time\n"
            "from unittest import mock\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from agi import mcp_stdio, ssh_mcp, ssh_agents\n"
            "srv = ssh_mcp.Server('remote', sys.argv[2], 'all', output=io.StringIO())\n"
            "orig_conn = srv.connection\n"
            "stamps = [(('a', 1, 1),), (('a', 2, 2),), (('a', 2, 2),), (('a', 2, 2),)]\n"
            "idx = [0]\n"
            "def fake_stamp():\n"
            "    v = stamps[min(idx[0], len(stamps) - 1)]; idx[0] += 1; return v\n"
            "exec_calls = [0]\n"
            "failed = threading.Event()\n"
            "def fail_exec(*args, **kwargs):\n"
            "    exec_calls[0] += 1; failed.set(); raise OSError('exec boom')\n"
            "stderr_buf = io.StringIO()\n"
            "fds_before = set(os.listdir('/proc/self/fd'))\n"
            "srv.CODE_CHECK_S = 0.01; srv.SETTLE_CODE = 0.0\n"
            "r2, w2 = os.pipe()\n"
            "os.write(w2, (json.dumps({'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-11-25'}}) + '\\n').encode())\n"
            "with mock.patch.object(sys, 'stdin', os.fdopen(r2, 'rb', closefd=True)), \\\n"
            "     mock.patch.object(sys, 'stderr', stderr_buf), \\\n"
            "     mock.patch.object(mcp_stdio, 'code_stamp', side_effect=fake_stamp), \\\n"
            "     mock.patch.object(mcp_stdio, '_probe_import', return_value='ok'), \\\n"
            "     mock.patch.object(os, 'execve', side_effect=fail_exec):\n"
            "    def feed():\n"
            "        try:\n"
            "            assert failed.wait(5), 'exec failure never triggered'\n"
            "            os.write(w2, (json.dumps({'jsonrpc':'2.0','id':2,'method':'ping','params':{}}) + '\\n').encode())\n"
            "            deadline = time.monotonic() + 5\n"
            "            while len(srv.output.getvalue().splitlines()) < 2 and time.monotonic() < deadline:\n"
            "                time.sleep(0.01)\n"
            "        finally:\n"
            "            os.close(w2)\n"
            "    t = threading.Thread(target=feed); t.start()\n"
            "    srv._serve_reloading(); t.join()\n"
            "fds_after = set(os.listdir('/proc/self/fd'))\n"
            "out_lines = [json.loads(line) for line in srv.output.getvalue().splitlines()]\n"
            "assert [m['id'] for m in out_lines] == [1, 2], out_lines\n"
            "assert exec_calls[0] == 1, exec_calls\n"
            "assert 'failed to reload agi.ssh_mcp' in stderr_buf.getvalue(), stderr_buf.getvalue()\n"
            "assert srv.connection == orig_conn\n"
            "assert json.loads(ssh_agents._connection_path('remote').read_text())['connection'] == orig_conn\n"
            "assert fds_after == fds_before, (fds_before, fds_after)\n"
            "print('OK')\n"
        )
        env = dict(os.environ, AGI_DATA=str(self.data), PYTHONPATH=str(self.root))
        out = subprocess.check_output(
            [sys.executable, "-P", "-c", code, str(self.root), self.reg], env=env, text=True, timeout=20
        ).strip()
        self.assertEqual(out, "OK")

    def test_superseded_ssh_mcp_stays_up_skips_reload_and_keeps_refusing(self):
        proc1, lines1 = self._launch()
        self._send(proc1, self._req(1, "initialize", {"protocolVersion": "2025-11-25"}))
        self._read(lines1, 1)
        # Second connection supersedes proc1
        proc2, lines2 = self._launch()
        self._send(proc2, self._req(1, "initialize", {"protocolVersion": "2025-11-25"}))
        self._read(lines2, 1)
        conn2 = self._current_connection()
        # Change code on disk: proc1 must NOT reload or hijack conn2, and must stay up refusing calls
        ssh_file = self.root / "agi" / "ssh_mcp.py"
        ssh_file.write_text(ssh_file.read_text(encoding="utf-8").replace('name="agi-ssh"', 'name="agi-ssh-v2"'),
                            encoding="utf-8")
        time.sleep(1.2)
        self.assertIsNone(proc1.poll(), "superseded server must stay up instead of closing SSH")
        self.assertEqual(self._current_connection(), conn2, "newer connection must stay current")
        self._send(proc1, self._req(2, "tools/list"))
        refused, = self._read(lines1, 1)
        self.assertEqual(refused["error"]["code"], -32001)
        # Also verify a superseded resume via inherited pipe (simulating replacement during exec) never calls connect()
        code = (
            "import json, os, sys; sys.path.insert(0, sys.argv[1]); "
            "r, w = os.pipe(); "
            "os.write(w, json.dumps({'connection': 'stale-conn', 'activated': True}).encode()); os.close(w); "
            "os.environ['AGI_SSH_RESUME_FD'] = str(r); "
            "from agi import ssh_mcp, ssh_agents; "
            "srv = ssh_mcp.Server('remote', sys.argv[2], 'all'); "
            "assert srv.connection == 'stale-conn'; "
            "assert not srv.can_reload(); "
            "print(json.loads(ssh_agents._connection_path('remote').read_text())['connection'])"
        )
        env = dict(os.environ, AGI_DATA=str(self.data), PYTHONPATH=str(self.root))
        still_conn2 = subprocess.check_output(
            [sys.executable, "-P", "-c", code, str(self.root), self.reg], env=env, text=True
        ).strip()
        self.assertEqual(still_conn2, conn2)


if __name__ == "__main__":
    unittest.main()
