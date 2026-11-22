""

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import __version__, cli, installation, release_assets


class InstallationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="agi-install-", dir=os.environ.get("AGI_SCRATCH"))
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.prefix = self.root / "app"
        self.commands = self.root / "commands"
        self.data = self.root / "conversation"
        self.env = {**os.environ, "AGI_DATA": str(self.data), "PYTHONDONTWRITEBYTECODE": "1"}
        self.wrapper = installation.SOURCE / "bin/agi"
        self.installed = self.commands / "agi"
        self.installed_root = self.prefix / "versions" / __version__

    def run_agi(self, command, *arguments, expected=0):
        result = subprocess.run([command, *arguments], env=self.env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, expected, result.stderr)
        return result.stdout

    def install(self):
        return self.run_agi(self.wrapper, "install", "--prefix", self.prefix, "--bin-dir", self.commands)

    def test_cli_installs_both_commands_and_is_repeatable_without_data(self):
        self.assertIn(str(self.installed), self.install())
        self.install()
        self.assertEqual((self.prefix / "current").resolve(), self.installed_root)
        self.assertEqual(self.run_agi(self.installed, "--version").strip(), f"AGI {__version__}")
        request = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {}}}
        result = subprocess.run([self.commands / "agi-mcp", "--as", "codex"], input=json.dumps(request) + "\n",
                                env=self.env, text=True, capture_output=True, timeout=15, check=True)
        self.assertEqual(json.loads(result.stdout)["result"]["serverInfo"]["version"], __version__)
        self.assertFalse(self.data.exists())

    def test_conflict_preserves_the_existing_launcher_and_leaves_no_install(self):
        self.commands.mkdir()
        self.installed.write_text("existing command")
        self.run_agi(self.wrapper, "install", "--prefix", self.prefix, "--bin-dir", self.commands, expected=1)
        self.assertEqual(self.installed.read_text(), "existing command")
        self.assertFalse(self.prefix.exists())

    def test_retry_refuses_broken_version_left_before_activation(self):
        self.install()
        (self.prefix / "current").unlink()
        (self.installed_root / "bin/agi").chmod(0o644)
        self.run_agi(self.wrapper, "install", "--prefix", self.prefix, "--bin-dir", self.commands, expected=1)
        self.assertFalse((self.prefix / "current").is_symlink())
        (self.installed_root / "bin/agi").chmod(0o755)
        self.install()
        self.assertEqual((self.prefix / "current").resolve(), self.installed_root)

    def remote(self, version):
        source = self.root / "source"
        source.mkdir()
        installation._copy_runtime(installation.SOURCE, source)
        (source / "VERSION").write_text(version + "\n", encoding="ascii")
        name = f"agent-group-interface-{version}.tar.gz"
        archive = self.root / name
        with tarfile.open(archive, "w:gz") as output:
            output.add(source, arcname=name.removesuffix(".tar.gz"))
        payload = archive.read_bytes()
        asset = {"name": name, "state": "uploaded", "size": len(payload),
                 "digest": "sha256:" + hashlib.sha256(payload).hexdigest(),
                 "browser_download_url": f"{release_assets.DOWNLOADS}/v{version}/{name}"}
        records = [{"tag_name": f"v{version}", "draft": False, "prerelease": True,
                    "published_at": "2026-11-22T12:00:00Z", "assets": [asset], "body": "New release."}]
        return payload, records

    def test_verified_update_preserves_data_and_previous_version(self):
        self.install()
        version = "999.0.0-alpha.1"
        payload, records = self.remote(version)
        def open_url(url):
            return io.BytesIO(json.dumps(records).encode() if url.startswith(release_assets.RELEASES) else payload)

        first = json.loads(self.run_agi(self.installed, "say", "--from", "user", "first"))
        self.run_agi(self.installed, "ack", "--as", "codex", str(first["id"]))
        self.run_agi(self.installed, "say", "--from", "user", "next")
        before = {p.relative_to(self.data): p.read_bytes() for p in self.data.rglob("*") if p.is_file()}
        with mock.patch.object(installation, "SOURCE", self.installed_root), mock.patch.object(
                release_assets, "_open", side_effect=open_url), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["update", "--check"]), 0)
            self.assertEqual((self.prefix / "current").resolve(), self.installed_root)
            with mock.patch.object(sys.stdin, "isatty", return_value=False), redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(["update"]), 1)
            self.assertEqual((self.prefix / "current").resolve(), self.installed_root)
            original = records[0]["assets"][0]["digest"]
            records[0]["assets"][0]["digest"] = "sha256:" + "0" * 64
            with redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(cli.main(["update", "--yes"]), 1)
            self.assertIn("checksum", errors.getvalue())
            self.assertEqual((self.prefix / "current").resolve(), self.installed_root)
            self.assertFalse((self.prefix / "versions" / version).exists())
            records[0]["assets"][0]["digest"] = original
            self.assertEqual(cli.main(["update", "--yes"]), 0)
        after = {p.relative_to(self.data): p.read_bytes() for p in self.data.rglob("*") if p.is_file()}
        self.assertEqual(before, after)
        self.assertEqual((self.prefix / "current").resolve().name, version)
        self.assertEqual(self.run_agi(self.installed, "--version").strip(), f"AGI {version}")
        self.assertEqual(self.run_agi(self.installed_root / "bin/agi", "--version").strip(), f"AGI {__version__}")
        unread = self.run_agi(self.installed, "wait", "--as", "codex", "--timeout", "0")
        self.assertEqual([json.loads(line)["text"] for line in unread.splitlines()], ["next"])


if __name__ == "__main__":
    unittest.main()
