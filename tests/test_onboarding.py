"""Exercise the same first-run choices the screen and command line present."""
from contextlib import redirect_stdout
import importlib
import io
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from agi import cli, onboarding, store
from scratch_chat import clean_env


class OnboardingTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir=os.getenv("AGI_SCRATCH"))))
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.workspace = self.home / "two words"
        self.workspace.mkdir()
        self.addCleanup(importlib.reload, store)
        self.enterContext(patch.dict(os.environ, clean_env(
            HOME=str(self.home), PATH=str(self.bin),
            AGI_DATA=str(self.home / "data"), CODEX_HOME=str(self.home / ".codex"),
        ), clear=True))
        importlib.reload(store)

    def executable(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\nexit 94\n")
        path.chmod(0o700)
        return path

    def test_sign_in_uses_only_the_reviewed_program_and_a_separate_check(self):
        import json
        launcher = self.executable(self.workspace / "sign in")
        calls = launcher.parent / "calls"
        launcher.write_text('#!/bin/sh\necho "${1:-open}" >> calls\ntest ! -t 0 && test ! -t 1 && test ! -t 2\n')
        with patch.dict(os.environ, AGI_SIGN_INS=json.dumps({"Writer": str(launcher)})):
            option, = onboarding.sign_ins()
            self.assertFalse(calls.exists())
            self.assertEqual(option.run(), "Writer")
            self.assertEqual(calls.read_text().splitlines(), ["open", "--check"])
            launcher.write_text("#!/bin/sh\nexit 0\n")
            with self.assertRaisesRegex(ValueError, "changed"):
                option.run()
            launcher.write_text('#!/bin/sh\ntest "$1" != "--check"\n')
            with self.assertRaisesRegex(ValueError, "verified"):
                onboarding.sign_ins()[0].run()
        for value in ("bad json", "[]", '{"Local":"./command"}'):
            with patch.dict(os.environ, AGI_SIGN_INS=value), self.assertRaises(ValueError):
                onboarding.sign_ins()

    def test_passive_scan_and_preview_run_nothing_and_write_nothing(self):
        self.executable(self.bin / "codex")
        self.executable(self.home / ".opencode/bin/opencode")
        (self.bin / "claude").write_text("not executable")
        with patch("subprocess.Popen", side_effect=AssertionError("ran a client before Apply")):
            choices = {item.provider: item for item in onboarding.discover()}
            self.assertEqual(choices["claude"].state, "unsupported")
            self.assertEqual(choices["codex"].state, "found")
            self.assertEqual(choices["opencode"].state, "found")
            plan = onboarding.preview("opencode", workspace=self.workspace)
            self.assertIn("Sign in to OpenCode", onboarding._setup_failure(plan, "signed_out"))
            # an AGI-limited agent says where it starts and where to change it (#26023, #26053)
            self.assertIn("Access · starts read-only (files: read · terminal: off) · change it in /who",
                          plan.describe())
            self.assertEqual(choices["antigravity"].state, "missing")
            with redirect_stdout(io.StringIO()) as out:
                self.assertEqual(cli.main(["add", "codex", "--workspace", str(self.workspace)]), 0)
            for detail in ("config.toml", "AGI_DATA", "AGENTS.md", "codex login",
                           "Access · Codex's own permission settings decide",
                           "Agent · codex", "previous chat", "connection check sends no model request"):
                self.assertIn(detail, out.getvalue())
        self.assertFalse(store.DATA_DIR.exists())
        self.assertFalse(list(self.workspace.iterdir()))

    def test_attachment_error_preserves_command_and_output_channels(self):
        from contextlib import redirect_stderr
        store.configure_agent("writer", "Writer", "cyan")
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as error:
            code = cli.main(["say", "--from", "writer", "--kind", "claim", "--attach", "unused.png", "sample"])
        self.assertEqual(code, 1)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(error.getvalue(), "agi: To attach images, use --kind msg.\n")
        self.assertEqual(store.last_id(), 0)

    def test_path_choice_pinned_and_changed_file_fails_before_writes(self):
        path = self.executable(self.home / "chosen cli")
        plan = onboarding.preview("codex", workspace=self.workspace, executable=str(path))
        self.assertIn(str(path), plan.describe())
        path.rename(self.home / "other")
        self.executable(path)
        with self.assertRaisesRegex(ValueError, "changed"):
            onboarding.apply(plan)
        self.assertFalse(store.DATA_DIR.exists())
        self.assertFalse(list(self.workspace.iterdir()))

    def test_bootstrap_preserves_existing_rules_and_dangling_links(self):
        rules = self.workspace / "AGENTS.md"
        onboarding.bootstrap(self.workspace)
        self.assertIn("agi docs", rules.read_text())
        rules.write_text("owner rules")
        onboarding.bootstrap(self.workspace)
        self.assertEqual(rules.read_text(), "owner rules")
        rules.unlink()
        target = self.home / "absent"
        rules.symlink_to(target)
        onboarding.bootstrap(self.workspace)
        self.assertFalse(target.exists())

    def test_no_registration_with_an_unreviewed_settings_change(self):
        self.executable(self.bin / "codex")
        plan = onboarding.preview("codex", workspace=self.workspace)
        config = self.home / ".codex/config.toml"
        config.parent.mkdir()
        config.write_text('model = "new"\n')
        with self.assertRaisesRegex(ValueError, "changed"):
            onboarding.apply(plan)
        self.assertFalse(store.DATA_DIR.exists())
        self.assertFalse(list(self.workspace.iterdir()))

    def test_apply_registers_and_handshakes_without_joining_or_spending_a_turn(self):
        from test_connect import FAKE
        from agi import membership
        os.environ["PATH"] += ":/usr/bin:/bin"
        os.environ["CALLS"] = str(self.home / "calls")
        for provider in ("codex", "claude"):
            with self.subTest(provider=provider):
                self.executable(self.bin / provider).write_text(FAKE)
                plan = onboarding.preview(provider, workspace=self.workspace)
                result = onboarding.apply(plan)
                self.assertIn(f"Settings saved for {plan.agent}. Connection check passed.", result.message)
                self.assertFalse(membership.status(provider)["joined"])
                self.assertIsNone(membership.status(provider)["session"])
                self.assertTrue((self.workspace / "AGENTS.md").exists())
        import json
        self.assertTrue(all(json.loads(line)[1] == "mcp" for line in (self.home / "calls").read_text().splitlines()))
        self.assertFalse(store.read_messages())

    def test_fails_closed_on_wrong_handshake_identity(self):
        from unittest.mock import MagicMock
        plan = onboarding.preview("codex", executable=self.executable(self.bin / "codex"), workspace=self.workspace)
        fake = MagicMock()
        fake.receive.return_value = {"id": 1, "jsonrpc": "2.0", "result": {"_meta": {"agi/agent": "somebody-else"}}}
        with patch("agi.provider_stdio.channel") as channel:
            channel.return_value.__enter__.return_value = fake
            with self.assertRaisesRegex(ValueError, "identity"):
                onboarding.handshake(plan)

    def test_provider_failure_explains_safe_retry_without_repeating_creation(self):
        from agi import command_v1, on_demand
        from agi.provider_stdio import ProviderError
        program = self.executable(self.bin / "helper")
        for session, kind, expected in ((None, "disconnected", "Use --session ID"),
                                        ("stored", "signed_out", "Sign in to the app"),
                                        ("stored", "invalid_response", "AGI could not read the response. Check the selected program.")):
            plan = onboarding.preview("command-v1", workspace=self.workspace, executable=str(program),
                                      agent="helper", session=session)
            error = ProviderError(kind)
            error.args = ("private provider stderr",)
            with patch.object(onboarding, "handshake"), patch.object(command_v1, "transport_check"), \
                    patch.object(command_v1, "new_session", side_effect=error) as create, \
                    patch.object(command_v1, "list_sessions", side_effect=error), \
                    self.assertRaisesRegex(ValueError, expected) as caught:
                onboarding.apply(plan)
            self.assertIn("name helper is saved", str(caught.exception))
            self.assertNotIn("private provider", str(caught.exception))
            self.assertEqual(create.call_count, int(session is None))
            self.assertFalse(on_demand.Agent("helper").status()["enabled"])

    def test_acp_setup_checks_the_saved_id_and_does_not_prompt_or_start(self):
        from agi import on_demand
        from test_acp import FAKE
        os.environ["PATH"] += ":/usr/bin:/bin"
        self.executable(self.bin / "opencode").write_text(f"#!{sys.executable}\n" + FAKE)
        plan = onboarding.preview("opencode", workspace=self.workspace, session="saved session")
        result = onboarding.apply(plan)
        self.assertIn(f"Settings saved for {plan.agent}. Connection check passed.", result.message)
        state = on_demand.Agent("opencode").status()
        self.assertFalse(state["running"] or state["enabled"])
        self.assertEqual(state["conversation"], "saved session")
        self.assertEqual((self.workspace / "calls").read_text().splitlines(), ["initialize", "session/load"])

    def test_new_room_starts_empty_and_one_choice_adds_only_one_identity(self):
        from agi.ui import agents
        self.assertEqual(store.agent_profiles(), {})
        self.assertIn("/add", agents.placeholder())
        self.assertFalse(store.DATA_DIR.exists())
        store.configure_agent("client_one", "Client One", "cyan", provider="codex")
        self.assertEqual(tuple(store.agent_profiles()), ("client_one",))
        self.assertIn("Client One", agents.placeholder())
        self.assertNotIn("Claude", agents.placeholder())

    def test_existing_or_pending_session_cannot_be_replaced_by_add(self):
        from agi import membership
        agent = "codex"
        saved = "11111111-1111-4111-8111-111111111111"
        other = "22222222-2222-4222-8222-222222222222"
        self.executable(self.bin / agent)
        store.configure_agent(agent, "Writer", "blue", provider=agent)
        membership.bind(agent, saved, workspace=str(self.workspace))
        for session, folder in [(None, self.workspace), (other, self.workspace), (saved, self.home)]:
            with self.assertRaisesRegex(ValueError, "already"):
                onboarding.preview(agent, workspace=folder, session=session)
        membership.observe(agent, saved)
        membership.observe(agent, other)
        membership.request_join(agent, saved)
        membership.request_join(agent, other)
        with self.assertRaisesRegex(ValueError, "pending"):
            onboarding.preview(agent, workspace=self.workspace, session=saved)
        self.assertEqual(membership.status(agent)["pending"], other)
        self.assertEqual(membership.status(agent)["session"], saved)

    def test_named_only_codex_needs_exact_session_even_for_first_client(self):
        from agi import codex_mcp, membership
        saved = "11111111-1111-4111-8111-111111111111"
        self.executable(self.bin / "codex")
        store.configure_agent("writer", "Writer", "blue", provider="codex")
        membership.bind("writer", saved, workspace=str(self.workspace))
        self.assertIn("--session", membership.resume_command("writer"))
        with patch.dict(os.environ):
            os.environ.pop("CODEX_THREAD_ID", None)
            with self.assertRaisesRegex(ValueError, "resume"):
                codex_mcp.Server("writer")

    def test_antigravity_refuses_settings_link_outside_workspace(self):
        (self.workspace / ".agents").symlink_to(self.home, target_is_directory=True)
        self.executable(self.bin / "agy")
        with self.assertRaisesRegex(ValueError, "link"):
            onboarding.preview("antigravity", workspace=self.workspace,
                               session="11111111-1111-4111-8111-111111111111")

    def test_native_defaults_require_explicit_registration_and_keep_their_order(self):
        from agi import agent_registry
        store.configure_agent("reviewer", "Reviewer", "cyan")
        self.assertEqual(list(store.agent_profiles()), ["reviewer"])
        for name in ("codex", "claude"):
            store.configure_agent(name, **agent_registry.NATIVE[name])
        self.assertEqual(list(store.agent_profiles()), ["claude", "codex", "reviewer"])
        with patch("agi.ui.main", return_value=1) as launch:
            store.AGENTS = ()
            cli.main([])
            launch.assert_called_once()
            self.assertEqual(store.AGENTS, ("claude", "codex", "reviewer"))

    def test_unknown_saved_membership_refuses_room_and_restore_before_any_write(self):
        import json
        from agi import membership, backup
        store.DATA_DIR.mkdir()
        path = store.DATA_DIR / "membership.json"
        original = json.dumps({"version": 1, "agents": {"codex": dict(membership.EMPTY, revision="a"*32)}})
        path.write_text(original)
        for check in (membership._read, lambda: backup._restore_bindings(store.DATA_DIR, {})):
            with self.assertRaisesRegex(ValueError, "explicit.*codex.*register"):
                check()
            self.assertEqual(path.read_text(), original)
            self.assertEqual(store.agent_profiles(), {})

    def test_setup_refuses_an_alias_if_the_default_has_no_binding(self):
        from agi import agent_registry
        for key in ("claude", "codex"):
            self.executable(self.bin / key)
            store.configure_agent(key, **agent_registry.NATIVE[key])
            with self.assertRaisesRegex(ValueError, f"bind {key}"):
                onboarding.preview(key, workspace=self.workspace, agent="reviewer",
                                   session="11111111-1111-4111-8111-111111111111")
            self.assertNotIn("reviewer", store.agent_profiles())

    def test_provider_name_cannot_be_taken_by_another_provider(self):
        self.executable(self.bin / "opencode")
        with self.assertRaisesRegex(ValueError, "provider"):
            onboarding.preview("opencode", workspace=self.workspace, agent="claude")

    def test_failed_handshake_explains_what_was_saved(self):
        from test_connect import FAKE
        os.environ["PATH"] += ":/usr/bin:/bin"
        os.environ["CALLS"] = str(self.home / "calls")
        self.executable(self.bin / "codex").write_text(FAKE)
        plan = onboarding.preview("codex", workspace=self.workspace)
        with patch.object(onboarding, "handshake", side_effect=ValueError("identity mismatch")):
            with self.assertRaisesRegex(ValueError, "saved.*codex.*identity mismatch"):
                onboarding.apply(plan)
        self.assertIn("codex", store.agent_profiles())
        self.assertFalse((self.workspace / "AGENTS.md").exists())

    def test_delivery_status_is_free_even_before_joining_in_a_custom_room(self):
        from contextlib import redirect_stderr, redirect_stdout
        store.configure_agent("reviewer", "Reviewer", "cyan")
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(cli.main(["delivery-test", "reviewer", "--status"]), 0)
        self.assertIn('"state": "idle"', output.getvalue())
        with redirect_stderr(io.StringIO()) as error:
            self.assertEqual(cli.main(["delivery-test", "reviewer"]), 1)
        self.assertIn("Join reviewer", error.getvalue())

    def test_ssh_delivery_needs_a_registration_that_has_connected(self):
        # T23531.8 replaced "unavailable for SSH": a test goes to an active registration only
        from agi import delivery_probe
        store.configure_agent("remote", "Remote", "blue", provider="ssh")
        with self.assertRaisesRegex(ValueError, "no SSH registration"):
            delivery_probe.request("remote")
        self.assertEqual(delivery_probe.status("remote"), {"state": "idle"})

    def test_task_errors_in_custom_only_room(self):
        from agi import todo
        store.configure_agent("reviewer", "Reviewer", "cyan")
        for field in ("actor", "owner", "next_actor"):
            event = dict(actor="reviewer", id=2, revision=2, request_id=None,
                         changes=dict(owner="reviewer", next_actor="reviewer"))
            todo.validate_event(event)
            (event if field == "actor" else event["changes"])[field] = "unknown"
            with self.assertRaisesRegex(ValueError, "registered agent"):
                todo.validate_event(event)

    def test_invalid_scope_never_runs_the_provider(self):
        from agi.agent_command import provider_command
        for invalid in ("", "0", "800M", "12 34", "-1"):
            with self.subTest(invalid=invalid), patch.dict(os.environ, AGI_PROVIDER_MEMORY_MIB=invalid):
                with self.assertRaisesRegex(ValueError, "positive"):
                    provider_command(["client"])

    def test_memory_scope_wraps_setup_and_catalog_without_changing_provider_arguments(self):
        from agi import on_demand
        from test_acp import FAKE
        os.environ["PATH"] += ":/usr/bin:/bin"
        os.environ.update(TEST_MODE="catalog", AGI_PROVIDER_MEMORY_MIB="768")
        self.executable(self.bin / "systemd-run").write_text(
            "#!/bin/sh\n"
            'test "$1 $2 $3" = "--user --scope -q" || exit 46\n'
            'test "$4 $5 $6" = "-p MemoryMax=768M --" || exit 47\n'
            'shift 6\necho "$@" >> scopes\nexec "$@"\n')
        program = self.executable(self.bin / "opencode")
        program.write_text(f"#!{sys.executable}\n" + FAKE)
        plan = onboarding.preview("opencode", workspace=self.workspace)
        onboarding.apply(plan)
        self.assertEqual(on_demand.Agent(plan.agent).models().choices, ("one", "vendor/two"))
        # the scope adds nothing; `opencode acp` refuses --standalone (Codex, #24145)
        self.assertEqual((self.workspace / "scopes").read_text().splitlines(), [f"{program} acp"] * 2)

    def test_select_session_model_and_reject_stale_picker_without_a_turn(self):
        from agi import on_demand
        from test_acp import FAKE
        os.environ["PATH"] += ":/usr/bin:/bin"
        os.environ["TEST_MODE"] = "catalog"
        self.executable(self.bin / "opencode").write_text(f"#!{sys.executable}\n" + FAKE)
        plan = onboarding.preview("opencode", workspace=self.workspace)
        result = onboarding.apply(plan)
        self.assertIn(f"Settings saved for {plan.agent}. Connection check passed.", result.message)
        options = result.models
        self.assertEqual(options.choices, ("one", "vendor/two"))
        runner = on_demand.Agent(plan.agent)
        self.assertIsNone(runner.status()["model"])
        with self.assertRaisesRegex(ValueError, "offered"):
            options.choose("missing")
        options.choose("vendor/two")
        self.assertEqual(runner.status()["model"], "vendor/two")
        with self.assertRaisesRegex(ValueError, "changed"):
            options.choose("one")
        current = runner.models()
        self.assertEqual(current.selected, "vendor/two")
        runner._save(dict(runner._state(), status="working"))
        with self.assertRaisesRegex(ValueError, "turn"):
            current.choose("one")
        runner._save(dict(runner._state(), status="stopped", conversation="another"))
        with self.assertRaisesRegex(ValueError, "changed"):
            current.choose("one")
        self.assertEqual(runner.status()["model"], "vendor/two")
        self.assertEqual((self.workspace / "calls").read_text().splitlines(),
                         ["initialize", "session/new", "initialize", "session/load"])

    def test_effort_selection_follows_the_model_and_refuses_stale_or_busy_windows(self):
        from agi import on_demand
        from test_acp import FAKE
        os.environ["PATH"] += ":/usr/bin:/bin"
        os.environ["TEST_MODE"] = "effort"
        self.executable(self.bin / "opencode").write_text(f"#!{sys.executable}\n" + FAKE)
        plan = onboarding.preview("opencode", workspace=self.workspace)
        first = onboarding.apply(plan).models
        agent = on_demand.Agent(plan.agent)
        self.assertEqual(first.efforts, ("low", "mid"))
        first.choose("demo")
        pending = agent.models()
        self.assertTrue(pending.pending_model)
        self.assertFalse(pending.efforts)
        self.assertNotIn("session/set_config_option", (self.workspace / "calls").read_text())
        options = agent.models(apply=pending)
        self.assertEqual(options.efforts, ("low", "high"))
        with self.assertRaisesRegex(ValueError, "offered"):
            options.choose_effort("mid")
        options.choose_effort("high")
        self.assertEqual(agent.status()["effort"], "high")
        with self.assertRaisesRegex(ValueError, "changed"):
            options.choose_effort("low")
        current = agent.models()
        agent._save(dict(agent._state(), status="working"))
        with self.assertRaisesRegex(ValueError, "turn"):
            current.choose_effort(None)
        agent._save(dict(agent._state(), status="stopped"))
        current.choose("small")
        self.assertIsNone(agent.status()["effort"])
        with self.assertRaisesRegex(ValueError, "changed"):
            agent.models(apply=pending)
        self.assertNotIn("session/prompt", (self.workspace / "calls").read_text())

    def test_cli_application_picks_from_the_provider_list_without_a_prompt_to_the_model(self):
        from agi import on_demand
        from test_acp import FAKE
        os.environ["PATH"] += ":/usr/bin:/bin"
        os.environ["TEST_MODE"] = "catalog"
        self.executable(self.bin / "opencode").write_text(f"#!{sys.executable}\n" + FAKE)
        with patch("builtins.input", side_effect=["yes", "2"]), redirect_stdout(io.StringIO()) as out:
            code = cli.main(["add", "opencode", "--name", "writer", "--workspace", str(self.workspace), "--apply"])
        self.assertEqual(code, 0)
        self.assertIn("2. vendor/two", out.getvalue())
        self.assertEqual(on_demand.Agent("writer").displayed_model(), "vendor/two")
        self.assertEqual((self.workspace / "calls").read_text().splitlines(), ["initialize", "session/new"])


if __name__ == "__main__":
    unittest.main()
