"""Check the diagnostic output boundary and review new network dependencies explicitly."""
import ast
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


class Diagnostics(unittest.TestCase):
    def test_static_doctor(self):
        with tempfile.TemporaryDirectory(dir=os.getenv("AGI_SCRATCH")) as directory:
            home = Path(directory) / "private-canary"
            home.mkdir()
            for client in ("claude", "codex", "gemini", "opencode", "ollama", "secret-tool", "ssh"):
                executable = home / client
                executable.write_text('#!/bin/sh\ntouch "$HOME/contacted"\necho secret-canary\n')
                executable.chmod(0o755)
            (home / "messages.jsonl").write_text("chat-canary")
            env = dict(os.environ, HOME=str(home), AGI_DATA=str(home), PATH=f"{home}:{os.defpath}",
                       GEMINI_API_KEY="secret-canary", DBUS_SESSION_BUS_ADDRESS="bus-canary")
            result = subprocess.run([ROOT / "bin/agi", "doctor"], env=env, text=True, capture_output=True,
                                    check=True, timeout=15)
            self.assertIn("gemini on PATH: found", result.stdout)
            self.assertIn("SSH launcher: found", result.stdout)
            self.assertNotIn("canary", result.stdout + result.stderr)
            self.assertIn("Chat folder writable: yes", result.stdout)
            target = home / "future" / "room"
            for folder, expected in ((target, "yes"), (home / "messages.jsonl" / "room", "no")):
                output = subprocess.check_output([ROOT / "bin/agi", "doctor"],
                                                 env=dict(env, AGI_DATA=str(folder)), text=True, timeout=15)
                self.assertIn("Chat folder writable: " + expected, output)
                self.assertNotIn("canary", output)
            self.assertFalse(target.parent.exists())
            self.assertFalse((home / "contacted").exists())

    def test_network_imports_and_local_sockets(self):
        local = {"codex_client.py": "socket.AF_UNIX", "ui/desktop.py": "socket.AF_UNIX",
                 "ui/shiftkey.py": "fileno=os.dup(library.XConnectionNumber(display))"}
        network = {"http", "urllib", "socket", "requests", "httpx", "aiohttp", "urllib3", "ftplib",
                   "smtplib", "websocket", "websockets", "xmlrpc", "telnetlib", "paramiko"}
        for path in (ROOT / "agi").rglob("*.py"):
            name = path.relative_to(ROOT / "agi").as_posix()
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Import):
                    modules = [item.name for item in node.names]
                elif isinstance(node, ast.ImportFrom):
                    modules = [node.module or ""]
                else:
                    modules = []
                for module in modules:
                    if module.split(".")[0] not in network or module == "urllib.parse":
                        continue
                    if module == "socket":
                        self.assertIn(name, local)
                        self.assertEqual(ast.unparse(node), "import socket")
                    else:
                        self.assertIn(module, ("urllib.request", "http.client"), name)
                        self.assertIn(name, ("release_tags.py", "release_assets.py"))
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if isinstance(node.func.value, ast.Name) and node.func.value.id == "socket":
                        self.assertEqual(node.func.attr, "socket")
                        args = [ast.unparse(arg) for arg in node.args + node.keywords]
                        self.assertEqual(args[0], local[name])


if __name__ == "__main__":
    unittest.main()
