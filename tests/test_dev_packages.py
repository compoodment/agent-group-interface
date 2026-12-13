"""Portable install and update checks in a fresh account with synthetic messages."""
import os
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agi import installation, release_assets as assets, updates
from tools import preview
from tools.build_dev import build, preview_base


def release(version):
    name = f"agent-group-interface-{version}.tar.gz"
    return dict(tag_name="v" + version, draft=False, published_at="2026-01-01", prerelease="-" in version or ".dev." in version,
                assets=[dict(name=name, state="uploaded", size=1024, digest="sha256:" + "a" * 64,
                             browser_download_url=f"{assets.DOWNLOADS}/v{version}/{name}")])


class ChannelTests(unittest.TestCase):
    def test_daily_preview_requires_new_green_main(self):
        tag = "v0.2.0-alpha.1.dev.23"
        row = dict(tag_name="v0.2.0-alpha.1.dev.22", draft=False,
                   published_at="2026-03-01T10:00:00Z", target_commitish="previous")

        def allowed(record, candidate=tag, main="tested"):
            return preview.eligible(candidate, "tested", main, [record], "2026-03-02")

        self.assertTrue(allowed(row))
        self.assertFalse(allowed(row, candidate="v0.2.0"))
        self.assertFalse(allowed(row, candidate="v0.2.0-alpha.1"))
        self.assertFalse(allowed(row, main="moved"))
        self.assertFalse(allowed(dict(row, tag_name=tag)))
        self.assertFalse(allowed(dict(row, target_commitish="tested")))
        self.assertFalse(allowed(dict(row, draft=True, published_at=None)))
        self.assertFalse(allowed(dict(row, published_at="2026-03-02T00:01:00Z")))

    def test_numeric_order_and_channel_separation(self):
        ordered = ["1.0.0-alpha.5", "1.0.0-alpha.5.dev.2", "1.0.0-alpha.5.dev.10",
                   "1.0.0-alpha.6", "1.0.0"]
        self.assertEqual(sorted(reversed(ordered), key=assets.version_key), ordered)
        with patch.object(assets, "_records", return_value=list(map(release, ordered))):
            self.assertEqual(assets.find(ordered[0]).version, ordered[3])
            self.assertEqual(assets.find(ordered[1]).version, ordered[2])
            self.assertIsNone(assets.find(ordered[2]))
            self.assertIsNone(assets.find(ordered[4]))
        for bad in ["1.0.0.dev.04", "1.0.0-alpha.1.dev.01", "1.0.0-alpha.1.dev.", "1.0.0-alpha.1.dev.-1"]:
            with self.assertRaises(ValueError):
                assets.version_key(bad)

    def test_stable_preview_and_return(self):
        self.assertEqual(preview_base("1.2.9"), "1.2.10")
        self.assertEqual(preview_base("1.2.9-alpha.2"), "1.2.9-alpha.2")
        with self.assertRaises(ValueError):
            preview_base("1.2.9.dev.3")
        stable, preview, next_stable = "1.2.9", "1.2.10.dev.3", "1.2.10"
        with patch.object(assets, "_records", return_value=[release(preview), release(next_stable)]):
            self.assertEqual(assets.find(stable, target_channel="dev").version, preview)
            self.assertEqual(assets.find(preview, target_channel="stable").version, next_stable)
            self.assertEqual(assets.find(stable).version, next_stable)

    def test_explicit_version_cannot_change_channel(self):
        with patch.object(assets, "_records") as records:
            with self.assertRaisesRegex(ValueError, "channel"):
                assets.find("1.0.0-alpha.1", "1.0.0-alpha.1.dev.2")
            records.assert_not_called()

    def test_switch_needs_a_newer_release_and_confirmation(self):
        alpha, dev = "1.0.0-alpha.5", "1.0.0-alpha.5.dev.42"
        with patch.object(assets, "_records", return_value=[release(dev), release(alpha)]):
            offer = assets.find(alpha, target_channel="dev")
            self.assertEqual(offer.version, dev)
            self.assertIsNone(assets.find(dev, target_channel="alpha"))
            with patch.object(installation, "__version__", alpha), patch.object(installation, "_managed_install"), \
                    patch.object(installation, "apply_update") as apply, patch("sys.stdin.isatty", return_value=True), \
                    patch("builtins.input", return_value="no") as prompt, patch("builtins.print"):
                installation.update(target_channel="dev")
                self.assertIn("from alpha to dev", prompt.call_args.args[0])
                apply.assert_not_called()
                prompt.return_value = "y"
                installation.update(target_channel="dev")
                apply.assert_called_once_with(offer, target_channel="dev")

    def test_second_page_can_contain_the_latest_alpha(self):
        first = [release(f"1.0.0-alpha.2.dev.{i}") for i in range(100)]
        with patch.object(assets, "_records", side_effect=[first, [release("1.0.0-alpha.2")]]) as fetch:
            self.assertEqual(assets.find("1.0.0-alpha.1").version, "1.0.0-alpha.2")
            self.assertIn("page=2", fetch.call_args.args[0])

    def test_checked_in_release_has_one_dated_heading(self):
        self.assertIsNotNone(updates.current_release())
        sections = list(updates._sections((ROOT / "CHANGELOG.md").read_text(encoding="utf-8")))
        if sections[0][0] == ["Unreleased"]:
            sections.pop(0)
        for fields, _ in sections:
            with self.subTest(heading=fields):
                self.assertTrue(fields)
                with patch.object(updates, "__version__", fields[0]):
                    self.assertIsNotNone(updates.current_release())


class PortableInstallTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH"))
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name).resolve()
        self.env = dict(HOME=str(self.home), PATH=os.environ["PATH"], LANG="C.UTF-8",
                        TMPDIR=str(self.home), PYTHONDONTWRITEBYTECODE="1")

    def command(self, *args):
        return subprocess.run(args, cwd=self.home, env=self.env, check=True, timeout=30,
                              stdout=subprocess.PIPE, text=True).stdout.strip()

    def exercise(self, source):
        self.command(source / "bin/agi", "install")
        app = self.home / ".local/bin/agi"
        self.command(app, "agent", "register", "portability", "--label", "Portability", "--colour", "blue")
        self.assertIn("portability", self.command(app, "todo", "add", "--help"))
        self.command(app.parent / "agi-mcp-ssh", "--help")
        self.command(app, "say", "--from", "user", "Portable fixture")
        self.command(app, "say", "--from", "portability", "↪ #1 Portable response")
        self.command(app, "backup", "--output", self.home / "fixture.zip")
        self.command(app, "restore", self.home / "fixture.zip", "--into", self.home / "nested/restore")
        self.env["AGI_DATA"] = str(self.home / "nested/restore")
        self.assertIn("Portable response", self.command(app, "log", "--last", "3"))
        return self.command(app, "--version")

    def test_default_install_without_local_setup(self):
        version = (ROOT / "VERSION").read_text().strip()
        self.assertEqual(self.exercise(ROOT), f"AGI {version}")


    def test_exact_commit_install_ignores_uncommitted_changes(self):
        source = self.home / "source"
        source.mkdir()
        for folder in ("agi", "docs", "bin"):
            shutil.copytree(ROOT / folder, source / folder, ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("VERSION", "CHANGELOG.md", "README.md", "LICENSE"):
            shutil.copy2(ROOT / name, source / name)

        def git(*args):
            return self.command("git", "-C", source, *args)

        git("init", "--quiet")
        git("add", ".")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Fixture")
        revision = git("rev-parse", "HEAD")
        (source / "VERSION").write_text("wrong")
        package = build(source, revision, self.home)
        def fake_gh(*args):
            if args[0] == "api":
                if "--paginate" in args:
                    return "[[]]"
                if "--method" in args:
                    self.assertIn("sha=" + revision, args)
                    return ""
                return revision
            if args[:2] == ("release", "create"):
                self.assertIn("--prerelease", args)
                self.assertIn("--verify-tag", args)
                self.assertIn(revision, args)
                self.assertIn(revision, (self.home / "install.sh").read_text())
                self.assertIn(preview.hashlib.sha256(package.read_bytes()).hexdigest(),
                              (self.home / "install.sh").read_text())
                return "fixture"
            self.assertEqual(args[:2], ("release", "download"))
            for path in (package, self.home / "install.sh", self.home / "SHA256SUMS"):
                shutil.copy(path, args[-1])
            return ""

        with patch.object(preview, "gh", side_effect=fake_gh) as calls:
            preview.publish(package, revision)
            self.assertEqual(calls.call_count, 5)
        other = build(source, revision, source)
        self.assertEqual(package.read_bytes(), other.read_bytes())
        version = preview_base((ROOT / "VERSION").read_text().strip()) + ".dev.1"
        release = assets.Release(version, package.name, "", "", package.stat().st_size, "")
        unpacked = assets.unpack(release, package, self.home)
        self.assertEqual(self.exercise(unpacked), f"AGI {version} ({revision})")
        self.assertFalse((unpacked / "tests").exists())
        (unpacked / "BUILD_COMMIT").unlink()
        with self.assertRaises(ValueError):
            assets.version_display(unpacked, version)


if __name__ == "__main__":
    unittest.main()
