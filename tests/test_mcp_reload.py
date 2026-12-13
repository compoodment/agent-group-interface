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


if __name__ == "__main__":
    unittest.main()
