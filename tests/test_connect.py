""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agi import connect


FAKE = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["CALLS"], "a") as calls:
    calls.write(json.dumps(sys.argv[1:]) + "\\n")
if os.environ.get("REFUSE") and sys.argv[1:3] == ["mcp", "add"]:
    print("no thanks", file=sys.stderr)
    sys.exit(1)
"""


class ConnectTest(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="agi-connect-", dir=os.environ.get("AGI_SCRATCH")))
        self.addCleanup(shutil.rmtree, self.folder)
        self.bin = self.folder / "bin"
        self.bin.mkdir()
        self.home = self.folder / "home"
        self.home.mkdir()
        self.data = self.folder / "data"
        self.calls = self.folder / "calls"

    def client(self, name, where=None):
        path = (where or self.bin) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(FAKE)
        path.chmod(0o755)

    def run_connect(self, *args, code=ROOT, **env):
        environment = dict(os.environ, PATH=f"{self.bin}:/usr/bin:/bin", HOME=str(self.home),
                           AGI_DATA=str(self.data), CALLS=str(self.calls), PYTHONPATH=str(code), **env)
        return subprocess.run([sys.executable, "-P", "-m", "agi.connect", *args], env=environment, cwd=self.folder,
                              capture_output=True, text=True, timeout=30)

    def recorded(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()] if self.calls.exists() else []

    def test_claude_is_registered_for_every_folder_with_the_channel_and_the_data(self):
        self.client("claude")
        done = self.run_connect("claude")
        self.assertEqual(done.returncode, 0, done.stderr)
        remove, add = self.recorded()
        self.assertEqual(remove, ["mcp", "remove", "--scope", "user", "agi"])
        self.assertEqual(add[:5], ["mcp", "add-json", "--scope", "user", "agi"])
        self.assertEqual(json.loads(add[5]), {
            "type": "stdio", "command": "python3", "args": ["-P", "-m", "agi.claude_channel"],
            "env": {"PYTHONPATH": str(ROOT), "AGI_DATA": str(self.data), "MCP_PROTOCOL_NEGOTIATION": "legacy"}})
        self.assertIn(connect.START_CLAUDE, done.stdout)
        self.assertIn("I am using this for local development", done.stdout)

    def test_codex_is_registered_with_the_adapter_and_the_data(self):
        self.client("codex")
        done = self.run_connect("codex")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.recorded(), [
            ["mcp", "remove", "agi"],
            ["mcp", "add", "agi", "--env", f"AGI_DATA={self.data}", "--", str(ROOT / "bin" / "agi-mcp"),
             "--as", "codex"]])
        self.assertIn("reopen Codex", done.stdout)

    def test_an_install_registers_its_current_link_never_a_version_folder(self):


        prefix = self.folder / "share" / "agi"
        version = prefix / "versions" / "0.1.0-alpha.9"
        shutil.copytree(ROOT / "agi", version / "agi", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "bin", version / "bin")
        for name in ("VERSION", "CHANGELOG.md"):
            shutil.copy(ROOT / name, version / name)
        (prefix / "current").symlink_to("versions/0.1.0-alpha.9")
        self.client("claude")
        self.client("codex")
        self.assertEqual(self.run_connect("claude", code=prefix / "current").returncode, 0)
        self.assertEqual(self.run_connect("codex", code=version).returncode, 0)
        claude, codex = self.recorded()[1], self.recorded()[3]
        self.assertEqual(json.loads(claude[5])["env"]["PYTHONPATH"], str(prefix / "current"))
        self.assertIn(str(prefix / "current" / "bin" / "agi-mcp"), codex)
        self.assertNotIn("0.1.0-alpha.9", " ".join(claude + codex))

    def test_a_plain_checkout_registers_itself(self):
        self.assertEqual(connect.stable_root(ROOT / "agi"), ROOT)

    def test_claude_installed_in_local_bin_is_found_off_the_path(self):
        self.client("claude", where=self.home / ".local" / "bin")
        done = self.run_connect("claude")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(len(self.recorded()), 2)

    def test_a_missing_client_says_what_to_do_and_changes_nothing(self):
        done = self.run_connect("codex")
        self.assertEqual(done.returncode, 1)
        self.assertIn("Codex isn't installed here", done.stdout)
        self.assertEqual(self.recorded(), [])

    def test_a_refused_registration_reports_the_clients_reason(self):
        self.client("codex")
        done = self.run_connect("codex", REFUSE="1")
        self.assertEqual(done.returncode, 1)
        self.assertIn("Codex refused the registration: no thanks", done.stdout)
        self.assertNotIn("reopen Codex", done.stdout)

    def test_a_dry_run_prints_the_commands_and_runs_nothing(self):
        self.client("claude")
        done = self.run_connect("claude", "--dry-run")
        self.assertEqual(done.returncode, 0)
        self.assertEqual(self.recorded(), [])
        lines = done.stdout.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("mcp add-json --scope user agi", lines[1])


if __name__ == "__main__":
    unittest.main()
