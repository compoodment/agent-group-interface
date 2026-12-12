import contextlib
import json
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import membership, startup, store


CLAUDE = "11111111-1111-4111-8111-111111111111"
CODEX = "22222222-2222-4222-8222-222222222222"


class StartupTests(unittest.TestCase):
    def setUp(self):
        scratch = os.environ.get("AGI_SCRATCH")
        temporary = self.enterContext(tempfile.TemporaryDirectory(dir=scratch))
        self.root = Path(temporary)
        self.repo = Path(__file__).resolve().parents[1]
        self.launcher = self.repo / "bin/agi"
        self.data = self.root / "chat with spaces"
        self.config = self.root / "config"
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(self.config), AGI_DATA=str(self.data)))
        self.enterContext(patch.multiple(store, DATA_DIR=self.data, CHAT_DIR=self.data / "chat",
                                         CURSOR_DIR=self.data / "cursors"))
        self.enterContext(patch.object(startup, "_launcher", return_value=self.launcher))
        self.enterContext(patch.object(startup, "_terminal", return_value=("/fake/terminal", ("--title", "{title}", "-e"))))
        self.path = self.config / "autostart/agi-startup.desktop"

    def membership(self, *, claude=True, codex=True, workspaces=True):
        from tests.scratch_chat import native_room
        native_room(self.data)
        store._refresh_participants()
        store._atomic_json(self.data / "membership.json", {
            "version": 1,
            "agents": {
                "claude": {"session": CLAUDE, "joined": claude, "pending": None, "revision": "1" * 32},
                "codex": {"session": CODEX, "joined": codex, "pending": None, "revision": "2" * 32},
            },
        })
        self.projects = {agent: self.root / f"{agent} project" for agent in store.AGENTS}
        for path in self.projects.values():
            path.mkdir()
        if workspaces:
            store._atomic_json(self.data / "session-workspaces.json", {
                "claude": {CLAUDE: str(self.projects["claude"])},
                "codex": {CODEX: str(self.projects["codex"])},
            })

    def test_opt_in_and_disable_are_idempotent_and_keep_other_entries(self):
        self.assertEqual(startup.status(), {"enabled": False, "path": str(self.path)})
        self.assertFalse(self.path.parent.exists())
        with patch.object(startup.subprocess, "Popen") as spawn:
            startup.launch()
        spawn.assert_not_called()
        self.assertTrue(startup.enable()["enabled"])
        original = self.path.read_bytes()
        other = self.path.with_name("unrelated.desktop")
        other.write_text("existing\n")
        self.assertIn(f'"AGI_DATA={self.data}" "PYTHONPATH={self.repo}" "{sys.executable}" '
                      '"-P" "-m" "agi.cli" "startup" "launch"', original.decode())
        self.assertTrue(startup.enable()["enabled"])
        self.assertEqual(self.path.read_bytes(), original)
        self.assertFalse(startup.disable()["enabled"])
        self.assertFalse(startup.disable()["enabled"])
        self.assertEqual(other.read_text(), "existing\n")

    def test_refuses_an_entry_owned_by_another_install_or_chat(self):
        startup.enable()
        original = self.path.read_bytes()
        with patch.object(store, "DATA_DIR", self.root / "another chat"):
            for action in (startup.enable, startup.disable):
                with self.assertRaisesRegex(ValueError, "Another installation or chat"):
                    action()
        startup.remove_install_entry(self.root / "other/bin/agi")
        self.assertEqual(self.path.read_bytes(), original)
        startup.remove_install_entry(self.launcher)
        self.assertFalse(self.path.exists())

    def test_symlink_never_overwrites_or_removes_its_target(self):
        self.path.parent.mkdir(parents=True)
        outside = self.root / "untouched"
        outside.write_text("keep\n")
        self.path.symlink_to(outside)
        for action in (startup.enable, startup.disable):
            with self.assertRaisesRegex(ValueError, "symbolic link"):
                action()
        self.assertEqual(outside.read_text(), "keep\n")
        self.assertTrue(self.path.is_symlink())

    def test_login_opens_the_saved_sessions_without_running_a_shell(self):
        startup.enable()
        self.membership()
        with (patch.object(startup, "_processes", return_value=[]),
              patch.object(startup.connect, "find", side_effect=lambda agent: f"/clients/{agent}"),
              patch.object(startup.subprocess, "Popen") as spawn):
            startup.launch()
        commands = [call.args[0] for call in spawn.call_args_list]
        self.assertEqual(commands[0], ["/fake/terminal", "--title", "AGI", "-e", sys.executable, "-P", "-m", "agi.cli"])
        self.assertEqual(commands[1][4:], ["/clients/claude", "--resume", CLAUDE,
                                          "--dangerously-load-development-channels", "server:agi"])
        self.assertEqual(commands[2][4:7], ["/clients/codex", "resume", CODEX])
        self.assertEqual(commands[2][7:9], ["-C", str(self.projects["codex"])])
        self.assertIn("bridge start", commands[2][9])
        self.assertNotIn("--dangerously-skip-permissions", commands[1])
        self.assertEqual(spawn.call_args.kwargs["env"]["PYTHONPATH"], str(self.repo))
        self.assertEqual(spawn.call_args.kwargs["env"]["AGI_DATA"], str(self.data))
        self.assertEqual([Path(call.kwargs["cwd"]) for call in spawn.call_args_list],
                         [Path.home(), self.projects["claude"], self.projects["codex"]])

    def test_named_codex_login_scopes_the_tools_and_watcher_to_each_selected_session(self):
        self.membership(claude=False)
        session = "44444444-1111-4111-8111-111111111111"
        store.configure_agent("editor", "Editor", "green", provider="codex")
        membership.bind("editor", session, workspace=str(self.root))
        membership.observe("editor", session)
        membership.request_join("editor", session, workspace=str(self.root))
        with patch.object(startup.connect, "find", return_value="/clients/codex"):
            plans = list(startup._launch_plan([]))[1:]
            self.assertEqual(len(plans), 2)
            for (_, args, cwd), (agent, selected, project) in zip(
                    plans, [("codex", CODEX, self.projects["codex"]), ("editor", session, self.root)]):
                self.assertEqual(Path(cwd), project)
                self.assertEqual(args[:4], ["/clients/codex", "resume", selected, "-c"])
                self.assertEqual(args[4], "mcp_servers.agi.args=" +
                                 json.dumps(["--as", agent, "--session", selected]))
                self.assertIn("bridge start --as " + agent, args[-1])
            membership.leave("editor")
            self.assertEqual(list(startup._launch_plan([]))[1:], plans[:1])

    def test_left_and_already_open_sessions_keep_their_existing_state(self):
        self.membership(claude=False)
        processes = [(["/usr/bin/python3", "-P", "-m", "agi.cli"],
                      {"PYTHONPATH": str(self.repo), "AGI_DATA": str(self.data)}, None),
                     (["/clients/codex", "-C", "/workspace", "resume", CODEX], {}, None)]
        with patch.object(startup.connect, "find") as find:
            self.assertEqual(list(startup._launch_plan(processes)), [])
        find.assert_not_called()

    def test_absent_provider_does_not_prevent_other_windows(self):
        self.membership()
        with (patch.object(startup.connect, "find", side_effect=lambda agent: "/clients/codex" if agent == "codex" else None),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            plan = list(startup._launch_plan([]))
        self.assertEqual([title for title, _, _ in plan], ["AGI", "Codex (AGI)"])
        self.assertIn("could not reopen the saved claude", errors.getvalue())

    def test_enable_backfills_live_session_directories_and_requires_missing_ones(self):
        self.membership(workspaces=False)
        with patch.object(startup, "_processes", return_value=[]):
            with self.assertRaisesRegex(ValueError, "Reopen the joined claude session"):
                startup.enable()
        self.assertFalse(self.path.exists())
        processes = [(["python3", "-m", "agi.claude_channel"], {"CLAUDE_CODE_SESSION_ID": CLAUDE}, str(self.projects["claude"])),
                     (["/clients/codex", "resume", CODEX], {}, str(self.projects["codex"]))]
        with patch.object(startup, "_processes", return_value=processes):
            startup.enable()
        self.assertEqual(membership.workspace("claude", CLAUDE), str(self.projects["claude"]))
        self.assertEqual(membership.workspace("codex", CODEX), str(self.projects["codex"]))

    def test_missing_project_directory_still_allows_chat_and_the_other_agent(self):
        self.membership()
        self.projects["claude"].rmdir()
        with (patch.object(startup.connect, "find", return_value="/clients/codex"),
              contextlib.redirect_stderr(io.StringIO()) as errors):
            plan = list(startup._launch_plan([]))
        self.assertEqual([title for title, _, _ in plan], ["AGI", "Codex (AGI)"])
        self.assertIn("its saved project folder is unavailable", errors.getvalue())

    def test_cli_status_reads_the_same_entry(self):
        startup.enable()
        call = subprocess.run([self.launcher, "startup", "status"], text=True, capture_output=True, check=True)
        self.assertIn('"enabled": true', call.stdout)


if __name__ == "__main__":
    unittest.main()
