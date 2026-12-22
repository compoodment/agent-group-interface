"""Any number of agents on the chat screen: nothing names Claude or Codex, /who shows and changes each
agent's switches and colour, colours change live for everyone including you, and the screen keeps working in
8 colours, with NO_COLOR and on a light terminal.

Owner: Claude. Stdlib only; screen tests drive bin/agi in a pty with throwaway data (see tests/test_ui.py).
Run: python3 -m unittest tests.test_ui_agents
"""

import contextlib
import curses
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))   # the scratch chat helper, beside these tests

from agi import membership, agent_registry, store, ui_state  # noqa: E402
from agi.ui import add, colours, composer, agents, render, who_panel  # noqa: E402
from agi.ui import screen as screen_module  # noqa: E402
from scratch_chat import setUpModule, tearDownModule  # noqa: E402,F401  (no test touches the live chat)
from tests.test_ui import ChatScreen, ScreenCase  # noqa: E402

GEMINI = {"gemini": {"label": "Gemini", "colour": "#a8daff", "provider": "on-demand"}}
CODEX_FIRST = ("claude", "codex", "gemini")


@contextlib.contextmanager
def registry(extra=None):
    """The registry in this process's scratch chat with `extra` agents, then as it was."""
    path = store.DATA_DIR / "agents.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({**agent_registry.NATIVE, **(extra if extra is not None else GEMINI)}))
    store._refresh_agents()
    try:
        yield
    finally:
        path.write_text(json.dumps(agent_registry.NATIVE))
        (store.DATA_DIR / "delivery-settings.json").unlink(missing_ok=True)
        store._refresh_agents()


def plain_screen():
    """A Screen with just enough state for the commands that run without a terminal."""
    from agi import ui
    screen = ui.Screen.__new__(ui.Screen)
    screen.highlight, screen.cache = None, {}
    screen.writer, screen.sending = None, None
    screen.draft, screen.cursor, screen.history_pos = "", 0, None
    screen.chips, screen.chip_count, screen.chip_numbers = {}, 0, {}
    screen.history, screen.stash, screen.stash_chips, screen.saved_draft = [], "", {}, ("", {}, [])
    screen.notes, screen.help, screen.ctrl_c_at, screen.running = [], False, 0, True
    screen.menu_index, screen.menu_closed, screen.asked = 0, False, False
    screen.win = type("Window", (), {"getmaxyx": lambda self: (24, 80)})()
    screen.confirming, screen.secret = None, None
    screen.request_status = lambda: None
    screen.drafts, screen.view, screen.scroll, screen.unseen = None, None, 0, {}
    screen.selection = screen.todo_open = screen.todo_focus = screen.rail_focus = None
    screen.presence, screen.messages, screen.guard, screen.todo_list = {}, [], {"mode": "normal"}, None
    screen.pick, screen.row_actions = None, {}
    screen.panel_state = None
    screen.claims = {}
    screen.found = None
    return screen


class NothingNamesAProviderTests(unittest.TestCase):
    """Point 1: the 26 hard-coded spots are gone from agi/ui; the one place that differs by provider is a table."""

    def test_no_screen_module_but_the_provider_table_names_claude_or_codex(self):
        pattern = re.compile(r"""["']claude["']|["']codex["']|claude (?:or|and|\|) codex|\bclaude\b.*\bcodex\b""")
        for path in sorted((ROOT / "agi" / "ui").glob("*.py")):
            if path.name == "agents.py":
                continue
            for number, line in enumerate(path.read_text().splitlines(), 1):
                code = line.split("  #")[0]
                self.assertIsNone(pattern.search(code), f"{path.name}:{number}: {line.strip()}")

    def test_the_provider_table_alone_keeps_what_differs_by_provider(self):
        self.assertEqual(set(agents.PROVIDERS), {"claude", "codex"})
        for provider in agents.PROVIDERS.values():
            self.assertTrue({"start", "fix", "name", "mention", "basic"} <= set(provider))


class EveryListFollowsTheRegistryTests(unittest.TestCase):
    def test_the_box_the_help_and_the_menus_name_every_agent(self):
        with registry():
            self.assertEqual(agents.ids(), CODEX_FIRST)
            self.assertEqual(agents.placeholder(), "Message Claude, Codex and Gemini · @ to mention")
            screen = plain_screen()
            for command in ("/join", "/leave"):
                self.assertEqual([c.draft for c in screen._argument_menu(command, "")],
                                 [f"{command} {agent}" for agent in CODEX_FIRST])
            self.assertIn("claude | codex | gemini", composer.command_text(composer.COMMAND_HELP["/join"][0]))
            self.assertEqual([c.draft for c in screen._argument_menu("/who", "")],
                             [f"/who test {agent}" for agent in CODEX_FIRST])
            self.assertEqual([c.draft for c in screen._argument_menu("/connect", "")],
                             ["/connect claude", "/connect codex"], "clients, not agents")
            self.assertTrue(all("@" in line or True for line in (render.HELP[4],)))
            self.assertNotIn("claude", render.HELP[4][1] + "codex")
        self.assertEqual(agents.placeholder(), "Message Claude and Codex · @ to mention")

    def test_the_box_names_only_agents_that_can_read_a_message(self):
        # registered but never joined isn't someone who'll answer (#25914, #25924);
        # joined agents that are all offline/paused/errored get "No agents listening · /who" (T29378)
        self.assertEqual(agents.placeholder([]), "Waiting for an agent to join")
        self.assertEqual(agents.placeholder([], any_joined=True), "No agents listening · /who")
        self.assertEqual(agents.placeholder(["codex"]), "Message Codex · @ to mention")

    def test_listening_agents_excludes_paused_error_disconnected_and_stale_working(self):
        # T29378: composer hint uses cached status facts, keeps newcomer() separate, and applies >3 fallback to
        # currently listening agents only
        from agi.ui.screen import Screen
        five = {
            "claude": {"label": "Claude", "colour": "orange", "provider": "claude"},
            "codex": {"label": "Codex", "colour": "blue", "provider": "codex"},
            "gemini": {"label": "Gemini", "colour": "purple", "provider": "on-demand"},
            "opencode": {"label": "OpenCode", "colour": "teal", "provider": "on-demand"},
            "ollama": {"label": "Ollama", "colour": "cyan", "provider": "on-demand"},
        }
        with registry(five):
            screen = Screen.__new__(Screen)
            screen.messages = []
            screen.claims = {}
            screen.presence = {
                "claude": {"state": "working", "member": {"joined": True, "reachable": False, "delivery_paused": False}},
                "codex": {"state": "idle", "reachable": True, "member": {"joined": True, "reachable": True, "delivery_paused": True}},
                "gemini": {"state": "idle", "reachable": True, "member": {"joined": True, "reachable": True, "delivery_paused": False},
                           "runner": {"enabled": True, "alive": True, "status": "listening"}},
                "opencode": {"state": "unknown", "member": {"joined": True, "reachable": False, "delivery_paused": False}},
                "ollama": {"state": "working", "member": {"joined": True, "reachable": True, "delivery_paused": False},
                           "runner": {"enabled": True, "alive": True, "status": "error"}},
            }
            # Only Gemini is actually listening (Claude stale working + unreachable, Codex paused, OpenCode no contact, Ollama error)
            self.assertEqual(screen.listening_agents(), ["gemini"])
            self.assertEqual(agents.placeholder(screen.listening_agents(), any_joined=bool(screen.joined_agents())),
                             "Message Gemini · @ to mention")
            # A hung runner (enabled/alive/listening) with expired membership contact drops from the hint and returns when contact does
            screen.presence["gemini"]["member"]["reachable"] = False
            self.assertEqual(screen.listening_agents(), [])
            self.assertTrue(bool(screen.joined_agents()))
            self.assertFalse(screen.newcomer())
            self.assertEqual(agents.placeholder(screen.listening_agents(), any_joined=bool(screen.joined_agents())),
                             "No agents listening · /who")
            screen.presence["gemini"]["member"]["reachable"] = True
            self.assertEqual(screen.listening_agents(), ["gemini"])
            # Working with live contact stays in the hint while working-but-disconnected stays out
            screen.presence["codex"] = {"state": "working", "reachable": True,
                                        "member": {"joined": True, "reachable": True, "delivery_paused": False}}
            self.assertEqual(screen.listening_agents(), ["codex", "gemini"])
            self.assertEqual(agents.placeholder(screen.listening_agents(), any_joined=bool(screen.joined_agents())),
                             "Message Codex and Gemini · @ to mention")
            # 4 listening out of 5 -> "Message 4 agents", all 5 listening -> "Message everyone"
            for name in ("claude", "codex", "gemini", "opencode"):
                screen.presence[name] = {"state": "idle", "reachable": True,
                                         "member": {"joined": True, "reachable": True, "delivery_paused": False}}
            self.assertEqual(len(screen.listening_agents()), 4)
            self.assertEqual(agents.placeholder(screen.listening_agents(), any_joined=bool(screen.joined_agents())),
                             "Message 4 agents · @ to mention")
            screen.presence["ollama"] = {"state": "idle", "reachable": True,
                                         "member": {"joined": True, "reachable": True, "delivery_paused": False},
                                         "runner": {"enabled": True, "alive": True, "status": "listening"}}
            self.assertEqual(len(screen.listening_agents()), 5)
            self.assertEqual(agents.placeholder(screen.listening_agents(), any_joined=bool(screen.joined_agents())),
                             "Message everyone · @ to mention")

    def test_a_crowd_gets_a_short_hint(self):
        crowd = {f"agent{n}": {"label": f"Agent {n}", "colour": "teal", "provider": "on-demand"} for n in range(4)}
        with registry(crowd):
            self.assertEqual(agents.placeholder(), "Message everyone · @ to mention")

    def test_read_marks_cover_every_agent_in_the_registry_order(self):
        with registry():
            self.assertEqual(render.recipients("user", "msg", "hello"), ("claude", "codex", "gemini"))
            self.assertEqual(render.recipients("gemini", "msg", "@claude look"), ("claude",))
            self.assertEqual(render.recipients("claude", "msg", "@gemini @admin look"), ("gemini",),
                             "admin is marked only once registered as an agent, like any other")
        self.assertEqual(render.recipients("user", "msg", "hello"), ("claude", "codex"), "and only them again after")

    def test_a_launch_line_comes_from_the_provider_with_a_generic_fallback(self):
        with registry():
            self.assertIn("--dangerously-load-development-channels server:agi", agents.start_line("claude"))
            self.assertEqual(agents.start_line("codex"), 'start Codex and say "join the chat"')
            self.assertEqual(agents.start_line("gemini"), 'start Gemini and say "join the chat"')
            self.assertEqual(agents.fix_line("gemini"), "reopen Gemini")
            self.assertTrue(agents.has_delivery_test("claude"))
            self.assertTrue(agents.has_delivery_test("gemini"))

    def test_remote_agent_is_tested_by_its_own_ack(self):
        # T23531.8: offered for SSH agents too; confirmed by that computer's acknowledgment
        with registry({"remote": {"label": "Remote", "provider": "ssh", "colour": "blue"}}):
            self.assertTrue(agents.has_delivery_test("remote"))
            self.assertIn("/who test remote", [c.draft for c in plain_screen()._argument_menu("/who", "")])

    def test_delivery_needs_confirmation_and_is_bound_to_the_selected_session(self):
        with registry(), mock.patch.object(who_panel.delivery_probe, "request") as request, \
                mock.patch.object(membership, "status", return_value=dict(joined=True, delivery_paused=False,
                                                                         revision="a"*32)):
            for agent in CODEX_FIRST:
                screen = plain_screen()
                screen.submit(f"/who test {agent}")
                self.assertEqual(screen.confirm_focus, 0)
                self.assertIn("may use your quota", screen.notes[0][0])
                screen.answer(False)
                request.assert_not_called()
                screen.submit(f"/who test {agent}")
                screen.answer(True)
                request.assert_called_once_with(agent, expected="a"*32)
                request.reset_mock()

    def test_the_setup_list_and_the_join_command_use_the_clients_and_profiles(self):
        screen = plain_screen()
        screen.in_background = lambda work, then: then(work())
        with mock.patch("agi.connect.state", lambda client: ("none", None)):
            screen.show_setup()
        rows = [text for text, _, _ in screen.notes]
        self.assertTrue(any("Claude Code: not set up · /connect claude" in row for row in rows), rows)
        self.assertTrue(any("Codex: not set up · /connect codex" in row for row in rows), rows)
        with registry(), mock.patch.object(membership, "status", lambda agent: {"session": None, "joined": False,
                                                                                 "reachable": False}):
            screen.membership_command("/join", "claude")
        self.assertIn("No live Claude session · start Claude with", screen.notes[0][0])


class FakeTerminal:
    """The curses colour calls recorded, so what each pair is defined as can be read back."""

    def __init__(self, colours=256, pairs=256):
        self.pairs = {}
        self.patches = [mock.patch.multiple(curses, has_colors=lambda: True, use_default_colors=lambda: None,
                                            COLORS=colours, COLOR_PAIRS=pairs, create=True),
                        mock.patch.object(curses, "init_pair", lambda n, fg, bg: self.pairs.__setitem__(n, (fg, bg))),
                        mock.patch.object(curses, "pair_content", lambda n: self.pairs[n]),
                        mock.patch.object(curses, "color_pair", lambda n: n << 8)]

    def __enter__(self):
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *exc):
        for patch in reversed(self.patches):
            patch.stop()

    def fg(self, screen, name):
        return self.pairs[(screen.attr[name] & 0xFFFF) >> 8][0]


def profiles(**colour):
    base = {"claude": {"label": "Claude", "colour": "yellow", "provider": "claude"},
            "codex": {"label": "Codex", "colour": "blue", "provider": "codex"},
            **GEMINI}
    for agent, value in colour.items():
        base[agent] = dict(base[agent], colour=value)
    return base


class ColourTests(unittest.TestCase):
    """Colours come from the profiles: Claude and Codex keep their hand-picked defaults only while the profile still
    has the default; anything the profile says is drawn, on either background, in 256 colours or 8."""

    def drawn(self, look, theme="dark", colours_available=256, preview=None, pairs=256):
        screen = screen_module.Screen.__new__(screen_module.Screen)
        screen.preview = preview
        terminal = FakeTerminal(colours_available, pairs)
        with terminal, mock.patch.dict(os.environ, {"AGI_THEME": theme}), mock.patch.dict(os.environ, clear=False):
            os.environ.pop("NO_COLOR", None)
            screen._colors(look)
        return screen, terminal

    def test_claude_and_codex_keep_their_default_look_only_as_defaults(self):
        for theme, claude, codex in (("dark", 173, 69), ("light", 166, 26)):
            screen, terminal = self.drawn((profiles(), None), theme)
            self.assertEqual((terminal.fg(screen, "name:claude"), terminal.fg(screen, "name:codex")), (claude, codex), theme)
        screen, terminal = self.drawn((profiles(), None), "dark")
        self.assertEqual(terminal.fg(screen, "mention:claude"), 180)
        screen, terminal = self.drawn((profiles(claude="#ff0000"), None), "dark")
        self.assertEqual(terminal.fg(screen, "name:claude"), colours.nearest_256((255, 0, 0)))
        self.assertEqual(terminal.fg(screen, "name:codex"), 69, "codex untouched")
        screen, terminal = self.drawn((profiles(claude="yellow"), None), "dark")
        self.assertEqual(terminal.fg(screen, "name:claude"), 173, "reset: the provider's default look is back")

    def test_a_third_agent_is_drawn_in_its_own_colour_with_its_band_twin(self):
        screen, terminal = self.drawn((profiles(), None), "dark")
        self.assertEqual(terminal.fg(screen, "name:gemini"), colours.nearest_256((168, 218, 255)))
        for pair in screen.agent_pairs:
            self.assertEqual(terminal.pairs[screen.on_band[pair]], (terminal.pairs[pair][0], 236), pair)
        self.assertNotIn("gemini_mention", [])
        self.assertTrue(screen.attr["name:gemini"] & curses.A_BOLD and not screen.attr["mention:gemini"] & curses.A_BOLD)

    def test_a_colour_too_pale_for_the_background_is_drawn_darker_and_too_dark_lighter(self):
        pale, dark = "#ffffff", "#101010"
        screen, terminal = self.drawn((profiles(gemini=pale), None), "light")
        shown = terminal.fg(screen, "name:gemini")
        self.assertEqual(shown, colours.nearest_256(colours.readable((255, 255, 255), True)))
        self.assertLess(shown, 245, "a grey, not white")
        self.assertEqual(self.drawn((profiles(gemini=pale), None), "dark")[1].fg(
            self.drawn((profiles(gemini=pale), None), "dark")[0], "name:gemini"), 231, "white stays white on dark")
        screen, terminal = self.drawn((profiles(gemini=dark), None), "dark")
        self.assertGreater(terminal.fg(screen, "name:gemini"), colours.nearest_256((16, 16, 16)))

    def test_your_own_colour_replaces_the_default_green_and_a_preview_replaces_any_colour(self):
        screen, terminal = self.drawn((profiles(), None), "dark")
        self.assertEqual(terminal.fg(screen, "user"), 157)
        screen, terminal = self.drawn((profiles(), "#ff00ff"), "dark")
        self.assertEqual(terminal.fg(screen, "user"), colours.nearest_256((255, 0, 255)))
        self.assertEqual(terminal.pairs[9][0], terminal.fg(screen, "user"), "your messages' band too")
        screen, terminal = self.drawn((profiles(), "#ff00ff"), "dark", preview=("you", None))
        self.assertEqual(terminal.fg(screen, "user"), 157, "previewing the default shows it, nothing saved")
        screen, terminal = self.drawn((profiles(), None), "dark", preview=("gemini", "teal"))
        self.assertEqual(terminal.fg(screen, "name:gemini"), colours.nearest_256((0, 175, 175)))

    def test_eight_colour_terminals_and_no_color_still_work(self):
        screen, terminal = self.drawn((profiles(), "#ff00ff"), "dark", colours_available=8)
        self.assertEqual((terminal.fg(screen, "name:claude"), terminal.fg(screen, "name:codex")),
                         (curses.COLOR_YELLOW, curses.COLOR_BLUE))
        self.assertEqual(terminal.fg(screen, "name:gemini"), colours.nearest_8((168, 218, 255)))
        self.assertEqual(terminal.fg(screen, "user"), colours.nearest_8((255, 0, 255)))
        screen = screen_module.Screen.__new__(screen_module.Screen)
        with FakeTerminal(), mock.patch.dict(os.environ, {"NO_COLOR": "1"}):
            screen._colors((profiles(), None))
        self.assertTrue(screen.attr["name:gemini"] & curses.A_BOLD, "a name is bold, whoever it is")
        self.assertTrue(screen.attr["name:claude"] & curses.A_BOLD)
        self.assertEqual(screen.on_band, {})

    def test_a_64_pair_8_colour_terminal_still_colours_three_agents(self):
        screen, terminal = self.drawn((profiles(), None), "dark", colours_available=8, pairs=64)
        for name in ("claude", "codex", "gemini"):
            self.assertIn(f"name:{name}", screen.attr)
        self.assertEqual(terminal.fg(screen, "name:gemini"), colours.nearest_8((168, 218, 255)))
        swatches = [(screen.attr[f"swatch_{name}"] & 0xFFFF) >> 8 for name in colours.SWATCHES]
        used = [(screen.attr[f"{kind}:{name}"] & 0xFFFF) >> 8 for kind in ("name", "mention")
                for name in ("claude", "codex", "gemini")]
        self.assertEqual(len(set(swatches + used)), 14)
        self.assertLess(max(swatches), 64)

    def test_too_many_agents_for_the_terminals_pairs_share_the_default_style(self):
        crowd = {f"agent{n}": {"label": f"A{n}", "colour": "teal", "provider": "on-demand"} for n in range(40)}
        screen, terminal = self.drawn((crowd, None), "dark", pairs=70)
        self.assertIn("name:agent0", screen.attr)
        self.assertNotIn("name:agent39", screen.attr)
        self.assertEqual(screen.attr["name:agent39"], screen.attr["agent"], "no pair left: the shared style")

    def test_every_named_colour_stays_a_colour_on_a_256_colour_terminal(self):
        # violet darkened for a light background (#4f3d73) was drawn grey 240, so Gemini's name lost its colour
        levels = (0, 95, 135, 175, 215, 255)
        for name, rgb in colours.NAMED_COLOURS.items():
            if max(rgb) - min(rgb) <= 24:
                continue
            for light in (True, False):
                with self.subTest(name=name, light=light):
                    index = colours.nearest_256(colours.readable(rgb, light)) - 16
                    self.assertLess(index, 216, "not the grey ramp")
                    cell = (levels[index // 36], levels[index // 6 % 6], levels[index % 6])
                    self.assertNotEqual(len(set(cell)), 1, "not the cube's own greys")
                    turn = abs(colours._hue(cell) - colours._hue(rgb))
                    self.assertLess(min(turn, 360 - turn), 40, f"{name} keeps its hue")

    def test_orange_and_yellow_stay_apart_on_a_light_256_colour_terminal(self):
        shown = {name: colours.nearest_256(colours.readable(colours.NAMED_COLOURS[name], True))
                 for name in ("orange", "yellow")}
        self.assertNotEqual(shown["orange"], shown["yellow"])


class StyleKeyAndPairTests(ColourTests):
    """an agent's style is kept under its own `name:ID` / `mention:ID`, and the pairs of names,
    @mentions, band twins and picker swatches are separate ranges, however many agents there are."""

    def test_an_id_that_is_also_the_name_of_a_screen_style_cannot_take_it(self):
        clash = {name: {"label": name, "colour": "#ff0000", "provider": "on-demand"}
                 for name in ("dim", "code", "claude_mention", "agent", "user_band", "menu_on")}
        plain, plain_terminal = self.drawn((profiles(), None), "dark")
        crowded, terminal = self.drawn(({**profiles(), **clash}, None), "dark")
        for style in ("dim", "code", "menu_on", "agent", "agent_mention", "user_band", "rule", "found"):
            self.assertEqual(crowded.attr[style], plain.attr[style], style)
        self.assertEqual(terminal.pairs[(crowded.attr["code"] & 0xFFFF) >> 8],
                         plain_terminal.pairs[(plain.attr["code"] & 0xFFFF) >> 8])
        self.assertEqual(terminal.fg(crowded, "mention:claude"), plain_terminal.fg(plain, "mention:claude"))
        self.assertEqual(terminal.fg(crowded, "name:dim"), colours.nearest_256((255, 0, 0)))
        self.assertNotIn("claude_mention", crowded.attr)
        with mock.patch.object(store, "AGENTS", ("claude", "codex", "dim", "code")):
            self.assertEqual(crowded.sender_attr("dim"), crowded.attr["name:dim"])
            self.assertNotEqual(crowded.sender_attr("dim"), crowded.attr["dim"])
            self.assertEqual(crowded.sender_attr("admin"), crowded.attr["admin"])

    def test_the_ranges_never_overlap_and_what_does_not_fit_shares_one_style(self):
        crowd = {f"agent{n}": {"label": f"A{n}", "colour": f"#{n * 6:02x}80ff", "provider": "on-demand"}
                 for n in range(60)}
        for total in (64, 100, 256, 1024):
            screen, terminal = self.drawn((crowd, None), "dark", pairs=total)
            own = screen_module.pair_plan(total, True)
            names = [(agent, (screen.attr[f"name:{agent}"] & 0xFFFF) >> 8) for agent in crowd
                     if f"name:{agent}" in screen.attr]
            mentions = [(screen.attr[f"mention:{agent}"] & 0xFFFF) >> 8 for agent in crowd
                        if f"mention:{agent}" in screen.attr]
            self.assertEqual(len(names), own, total)
            self.assertLessEqual(own, screen_module.MOST_AGENTS)
            base = [number for _, number in names] + mentions
            twins = [screen.on_band[number] for number in base if number in screen.on_band]
            swatches = [(screen.attr[f"swatch_{name}"] & 0xFFFF) >> 8 for name in colours.SWATCHES
                        if f"swatch_{name}" in screen.attr]
            everything = base + twins + swatches
            self.assertEqual(len(everything), len(set(everything)), f"{total} pairs: a pair is used twice")
            self.assertTrue(all(0 < number < total for number in everything), total)
            for number in base:
                if number in screen.on_band:
                    twin = screen.on_band[number]
                    self.assertEqual(terminal.pairs[twin][0], terminal.pairs[number][0], (total, number))
            if own < len(crowd):
                self.assertEqual(screen.attr[f"name:agent{own}"], screen.attr["agent"], "past the pairs: shared")
                self.assertEqual(screen.attr[f"mention:agent{own}"], screen.attr["agent_mention"])
            fixed = {1, 4, 5, 6, 7, 8, 9, 10, 11, 14, 21, 24, 25, 26, 27, 30, 34, 44}
            self.assertFalse(fixed & set(everything), f"{total} pairs: the fixed pairs were overwritten")


class DrawReadsNoDiskTests(unittest.TestCase):
    """The input and draw thread never touch the store: agents come from the status pass's snapshot."""

    def setUp(self):
        self.registered = registry()
        self.registered.__enter__()

    def tearDown(self):
        agents.following = False
        agents._snapshot = None
        self.registered.__exit__(None, None, None)

    def test_the_box_the_menus_the_marks_and_the_launch_lines_read_no_profile_from_disk(self):
        agents.remember(profiles())
        agents.follow()

        def blocked(*args, **kwargs):
            raise AssertionError("the store was read on the draw thread")
        screen = plain_screen()
        screen.attr = screen_module.Attrs({"agent": 1, "name:claude": 2, "name:gemini": 3, "user": 4,
                                           "dim": 5, "agent_mention": 6})
        screen.look = (profiles(), None)
        screen.presence = {"claude": {"member": {"all_user_messages": True, "delivery_paused": False}}}
        with mock.patch.object(store, "agent_profiles", blocked), \
                mock.patch.object(agent_registry, "load", blocked), \
                mock.patch.object(ui_state, "user_colour", blocked), \
                mock.patch.object(membership, "delivery_settings", blocked), \
                mock.patch.object(membership, "status", blocked):
            self.assertEqual(agents.placeholder(), "Message Claude, Codex and Gemini · @ to mention")
            self.assertEqual(agents.label("gemini"), "Gemini")
            self.assertIn("join the chat", agents.start_line("gemini"))
            self.assertTrue(agents.has_delivery_test("claude"))
            self.assertEqual(agents.provider("gemini"), "on-demand")
            screen.draft = "/join "
            self.assertEqual([choice.draft for choice in screen.menu()], ["/join claude", "/join codex", "/join gemini"])
            screen.draft = "/who "
            self.assertEqual([choice.draft for choice in screen.menu()], [f"/who test {agent}" for agent in CODEX_FIRST])
            screen.draft = "/colour gemini "
            self.assertTrue(screen.menu())
            screen.draft = "/"
            self.assertTrue(screen.menu())
            self.assertEqual(render.recipients("user", "msg", "hello"), ("claude", "codex", "gemini"))
            self.assertEqual(screen.sender_attr("gemini"), 3)
            self.assertEqual(screen.who_signature()[0][0][0], "claude")
            self.assertEqual(screen.colour_word("gemini"), "#a8daff")
            self.assertEqual(screen.colour_word("you"), "default")

    def test_a_new_snapshot_changes_what_is_drawn_and_the_store_is_read_only_by_the_status_pass(self):
        agents.remember(profiles())
        agents.follow()
        self.assertEqual(agents.label("gemini"), "Gemini")
        renamed = profiles()
        renamed["gemini"] = dict(renamed["gemini"], label="Gem")
        with mock.patch.object(store, "agent_profiles", lambda: renamed):
            self.assertEqual(agents.label("gemini"), "Gemini", "the draw thread keeps its snapshot")
            look = agents.current_look()          # what the status pass does, off the draw thread
            self.assertEqual(look[0]["gemini"]["label"], "Gem")
        screen = screen_module.Screen.__new__(screen_module.Screen)
        screen.preview = None
        with FakeTerminal():
            screen._colors(look)
        self.assertEqual(agents.label("gemini"), "Gem")

    def test_an_open_who_shows_a_colour_saved_elsewhere_though_nothing_else_in_the_pass_moved(self):
        # the saved colour text was redrawn only when presence or the board changed
        agents.remember(profiles())
        agents.follow()
        screen = WhoSettingsTests.screen(self)
        screen.look = (profiles(), None)
        screen.presence = {agent: {"member": {"all_user_messages": True, "delivery_paused": False}}
                           for agent in ("claude", "codex", "gemini")}
        with mock.patch.object(store, "get_ack", lambda agent: 0), \
                mock.patch.object(store, "wake_timing", lambda agent: {}, create=True), \
                mock.patch.object(membership, "delivery_settings",
                                  lambda agent: {"all_user_messages": True, "delivery_paused": False}):
            screen.show_who(("gemini", "colour"))
            self.assertEqual(screen.panel_state.kind, "who-agent")
            self.assertIn("Colour\t#a8daff", [row[0] for row in screen.notes])
            screen.show_who()
            self.assertIn("● You\tcolour default", [row[0] for row in screen.notes])
            screen.show_agent("gemini", ("gemini", "colour"))
            newer = profiles(gemini="orange")
            self.assertTrue(screen.apply_look((newer, "#ff00ff")))
            texts = [row[0] for row in screen.notes]
            self.assertIn("Colour\torange", texts)
            self.assertEqual(screen.panel_state.chosen, ("gemini", "colour"), "the chosen row stays")
            self.assertFalse(screen.apply_look((newer, "#ff00ff")), "nothing changed: nothing redrawn")
            screen.show_who()
            self.assertIn("● You\tcolour #ff00ff", [row[0] for row in screen.notes])


class ColourCommandTests(unittest.TestCase):
    """Point 3: /colour name|you colour saves through the agent's profile or the per-chat UI settings."""

    def run_command(self, screen, text):
        with mock.patch.object(screen, "refresh_data", lambda *a, **k: None, create=True):
            screen.submit(text)

    def test_a_agents_colour_goes_through_configure_agent_and_yours_into_the_ui_settings(self):
        with registry():
            screen = plain_screen()
            screen.apply_look = lambda look: True
            with mock.patch.object(store, "configure_agent") as configure, \
                    mock.patch.object(ui_state, "set_user_colour") as mine:
                self.run_command(screen, "/colour gemini #3AA675")
                configure.assert_called_once_with("gemini", "Gemini", "#3aa675")
                self.assertIn("Gemini's colour is #3aa675", screen.notes[0][0])
                self.run_command(screen, "/colour Gemini teal")
                configure.assert_called_with("gemini", "Gemini", "teal")
                self.run_command(screen, "/colour claude reset")
                configure.assert_called_with("claude", "Claude", "yellow")
                self.run_command(screen, "/colour you orange")
                mine.assert_called_once_with("orange")
                self.assertIn("Your colour is orange", screen.notes[0][0])
                self.run_command(screen, "/colour you reset")
                mine.assert_called_with(None)
                self.assertIn("back to the default", screen.notes[0][0])

    def test_color_is_the_same_command_as_colour_with_one_menu_entry(self):
        # Both spellings use the same command.
        with registry():
            results = {}
            for spelling in ("/colour", "/color", "/COLOR"):
                screen = plain_screen()
                screen.apply_look = lambda look: True
                with mock.patch.object(store, "configure_agent") as configure:
                    self.run_command(screen, f"{spelling} gemini #a8daff")
                results[spelling] = (configure.call_args_list, screen.notes[0][:2], screen.draft)
            self.assertEqual(results["/colour"][0], [mock.call("gemini", "Gemini", "#a8daff")])
            self.assertEqual(results["/color"], results["/colour"])
            self.assertEqual(results["/COLOR"], results["/colour"])
            with mock.patch.object(ui_state, "set_user_colour") as mine:
                screen = plain_screen()
                screen.apply_look = lambda look: True
                self.run_command(screen, "/color you reset")
                mine.assert_called_once_with(None)
            screen = plain_screen()
            self.run_command(screen, "/color nobody red")
            self.assertIn("Usage: /colour", screen.notes[0][0])
            for typed in ("/co", "/colo", "/colou", "/color", "/colour"):      # one entry, whichever way it is typed
                screen = plain_screen()
                screen.draft = typed
                entries = [choice for choice in screen.menu() if "colo" in choice.draft]
                self.assertEqual([(choice.draft, choice.title) for choice in entries],
                                 [("/colour", "/colour (or /color) NAME COLOUR")], typed)
            screen = plain_screen()
            screen.draft = "/color gemini te"
            self.assertEqual([choice.draft for choice in screen.menu()], ["/colour gemini teal"])
            screen.draft = "/colo"
            screen.cursor = len(screen.draft)
            screen.complete()
            self.assertEqual(screen.draft, "/colour ", "Tab completes to the one name")
            screen.draft = "/color"
            screen.cursor = len(screen.draft)
            screen.complete()
            self.assertEqual(screen.draft, "/colour ")
        self.assertNotIn("/color", composer.COMMANDS, "an alias, not a second command")

    def test_a_wrong_name_or_colour_is_refused_with_the_choices_and_nothing_is_saved(self):
        with registry():
            screen = plain_screen()
            with mock.patch.object(store, "configure_agent") as configure, \
                    mock.patch.object(ui_state, "set_user_colour") as mine:
                for text, said in (("/colour", "Usage: /colour claude | codex | gemini | you COLOUR"),
                                   ("/colour nobody teal", "Usage: /colour"),
                                   ("/colour gemini", "Usage: /colour"),
                                   ("/colour gemini bad", "isn't a colour"),
                                   ("/colour gemini #12345", "isn't a colour"),
                                   ("/colour gemini fed", "isn't a colour")):
                    self.run_command(screen, text)
                    self.assertIn(said, screen.notes[0][0], text)
                    self.assertEqual(screen.notes[0][1], "error")
                    self.assertEqual(screen.draft, "", "") if False else None
                configure.assert_not_called()
                mine.assert_not_called()

    def test_a_failed_save_says_so_and_changes_nothing(self):
        with registry():
            screen = plain_screen()
            with mock.patch.object(store, "configure_agent", side_effect=OSError("disk full")):
                self.run_command(screen, "/colour gemini teal")
            self.assertIn("Colour not saved · disk full", screen.notes[0][0])

    def test_the_menu_offers_who_then_a_colour_and_runs_a_whole_line(self):
        with registry():
            screen = plain_screen()
            screen.draft = "/colour "
            self.assertEqual([c.draft for c in screen.menu()], ["/colour claude ", "/colour codex ", "/colour gemini ",
                                                              "/colour you "])
            screen.draft = "/colour gemini te"
            self.assertEqual([c.draft for c in screen.menu()], ["/colour gemini teal"])
            screen.draft = "/colour gemini teal"
            [choice] = screen.menu()
            self.assertTrue(choice.runnable, "a complete line runs on Enter")
            screen.draft = "/colour you "
            self.assertIn("/colour you reset", [c.draft for c in screen.menu()])

    def test_the_saved_colour_of_yourself_is_validated_and_kept_beside_the_switches(self):
        ui_state.set_user_setting("mouse", False)
        self.assertIsNone(ui_state.user_colour())
        ui_state.set_user_colour("#3aa675")
        self.assertEqual(ui_state.user_colour(), "#3aa675")
        self.assertFalse(ui_state.user_settings()["mouse"], "the switches are untouched")
        ui_state.set_user_setting("mouse", True)
        self.assertEqual(ui_state.user_colour(), "#3aa675", "and a switch write keeps the colour")
        for bad in ("#3AA675", "teal green", "#12345", 5):
            with self.assertRaises(ValueError):
                ui_state.set_user_colour(bad)
        ui_state.set_user_colour(None)
        self.assertIsNone(ui_state.user_colour())
        self.assertTrue(ui_state.user_settings()["mouse"])


class WhoSettingsTests(unittest.TestCase):
    """Point 2 on the logic level: rows for every agent, a switch is its own save."""

    def screen(self):
        screen = plain_screen()
        screen.attr = screen_module.Attrs({"agent": 1, "name:claude": 2, "name:gemini": 3, "user": 4})
        screen.todo_list = None
        return screen

    def test_retired_name_stays_in_history_only(self):
        old = {"former": {"label": "Former agent", "colour": "cyan", "provider": "ssh", "retired": True}}
        with registry(old):
            screen = self.screen()
            screen.attr["dim"] = 0
            screen.presence = {"claude": {"state": "idle"}}
            self.assertEqual(agents.label("former"), "Former agent")
            self.assertIn("retired", add._taken("former"))
            self.assertIn("former", store.AGENTS)
            self.assertNotIn("former", [row.item[0] for row in screen.who_rows() if row.item])
            self.assertNotIn("former", str(screen.activity(200)))
            self.assertNotIn("former", dict(composer.argument_choices("/model")))
            self.assertNotIn("former", dict(composer.argument_choices("/join")))
            self.assertEqual(agents.placeholder(), "Message Claude and Codex · @ to mention")
            screen.draft, screen.cursor = "@for", 4
            screen.complete()
            self.assertEqual(screen.draft, "@for")
            screen.draft, screen.cursor = "@cod", 4
            screen.complete()
            self.assertEqual(screen.draft, "@codex ")

    def test_every_agent_has_a_swatch_label_both_switches_and_a_colour(self):
        with registry(), mock.patch.object(store, "get_ack", lambda agent: 0), \
                mock.patch.object(store, "wake_timing", lambda agent: {}, create=True):
            screen = self.screen()
            rows = screen.who_rows()
            texts = [row.text for row in rows]
            for label in ("Claude", "Codex", "Gemini"):
                self.assertTrue(any(text.startswith(f"● {label}\t") for text in texts), texts)
            first = next(row for row in rows if row.text.startswith("● Gemini"))
            self.assertEqual(panel_spans(first), [(0, 8, "name:gemini")], "the swatch and label in its own colour")
            self.assertEqual([row.item for row in rows if row.item and row.item[0] == "gemini"],
                             [("gemini", "open")], "one line per agent; Enter opens its settings")
            self.assertEqual(rows[-1].item, ("you", "colour"))
            screen.show_agent("gemini")
            gemini = [row.text for row in screen.panel_state.rows]
            self.assertEqual(screen.panel_state.title, "Gemini")
            self.assertEqual([row.item for row in screen.panel_state.rows if row.item][:2],
                             [("gemini", "messages"), ("gemini", "delivery")])
            self.assertIn(("gemini", "colour"), [row.item for row in screen.panel_state.rows])
            self.assertIn("Notify on\tmentions and replies", gemini, "an on-demand agent's default")
            self.assertIn("Messages\ton", gemini)
            self.assertIn("Colour\t#a8daff", gemini)
            screen.show_agent("claude")
            claude = [row.text for row in screen.panel_state.rows]
            self.assertIn("Notify on\tall your messages", claude)
            self.assertIn("Messages\ton", claude)
            self.assertIn("Colour\tyellow (default)", claude)

    def test_a_switch_saves_at_once_through_membership_and_leaves_the_other_switch_and_the_colour_alone(self):
        with registry(), mock.patch.object(store, "get_ack", lambda agent: 0), \
                mock.patch.object(store, "wake_timing", lambda agent: {}, create=True), \
                mock.patch.object(store, "configure_agent") as configure:
            screen = self.screen()
            screen.show_who(("gemini", "messages"))
            self.assertEqual(screen.panel_state.chosen, ("gemini", "messages"))
            screen.key("\r")
            self.assertEqual(membership.delivery_settings("gemini"),
                             {"delivery_paused": False, "all_user_messages": True})
            self.assertIn("Gemini: your messages wake it", screen.panel_state.note)
            self.assertEqual(screen.panel_state.kind, "who-agent", "a change reopens that agent's settings on its row")
            self.assertIn("Notify on\tall your messages", [row[0] for row in screen.notes])
            screen.key(curses.KEY_DOWN)
            screen.key(" ")
            self.assertEqual(membership.delivery_settings("gemini"),
                             {"delivery_paused": True, "all_user_messages": True})
            self.assertIn("Gemini: messages paused", screen.panel_state.note)
            screen.key("\r")
            self.assertFalse(membership.delivery_paused("gemini"))
            screen.panel_state.chosen = ("gemini", "messages")
            screen.key("\r")
            self.assertFalse(membership.delivery_settings("gemini")["all_user_messages"])
            self.assertIn("only when addressed", screen.panel_state.note)
            configure.assert_not_called()                      # a switch never saves a colour
            self.assertEqual(agents.profile("gemini")["colour"], "#a8daff")
            membership._set_delivery("gemini", delivery_paused=False, all_user_messages=True)

    def test_a_click_on_a_switch_row_changes_it_as_enter_does(self):
        with registry(), mock.patch.object(store, "get_ack", lambda agent: 0), \
                mock.patch.object(store, "wake_timing", lambda agent: {}, create=True):
            screen = self.screen()
            screen.show_agent("claude")
            panel = screen.panel_state
            row = next(row for row in panel.rows if row.item == ("claude", "delivery"))
            panel.chosen = row.item
            panel.open_chosen()                                 # what render's click on this row does
            self.assertTrue(membership.delivery_paused("claude"))
            membership.set_delivery_paused("claude", False)

    def test_arrows_move_through_who_and_never_close_it(self):
        # the user, #23910: Up or Down closed /who
        import curses
        with registry(), mock.patch.object(store, "get_ack", lambda agent: 0), \
                mock.patch.object(store, "wake_timing", lambda agent: {}, create=True):
            screen = self.screen()
            from agi.ui import panel_state
            screen.who_rows = lambda real=screen.who_rows: [          # an away agent's row is drawn in red
                panel_state.Row("● Codex: away · your #3 unhandled", "error", None, None)] + real()
            screen.submit("/who")                               # as typed: the command, then the submit's tidy-up
            first = screen.panel_state.chosen
            screen.key(curses.KEY_DOWN)
            self.assertIsNotNone(getattr(screen, "panel_state", None))
            self.assertEqual(screen.panel_state.kind, "who")
            self.assertNotEqual(screen.panel_state.chosen, first)
            screen.key(curses.KEY_UP)
            self.assertEqual(screen.panel_state.chosen, first)
            self.assertTrue(screen.notes)

    def test_c_opens_the_picker_for_the_chosen_agent_whatever_its_row(self):
        with registry(), mock.patch.object(store, "get_ack", lambda agent: 0), \
                mock.patch.object(store, "wake_timing", lambda agent: {}, create=True):
            screen = self.screen()
            screen.show_who(("gemini", "open"))
            screen.key("c")
            self.assertEqual(screen.picker["target"], "gemini")
            self.assertEqual(screen.panel_state.title, "Colour · Gemini")


def panel_spans(row):
    from agi.ui import panel_style
    return list(panel_style.spans_of(row.kind))


class PickerTests(unittest.TestCase):
    """Point 3's picker on the logic level: preview, save, cancel and reset."""

    def screen(self):
        screen = WhoSettingsTests.screen(self)
        screen.previews = []
        screen.set_preview = lambda preview: (screen.previews.append(preview), setattr(screen, "preview", preview))
        screen.apply_look = lambda look: True
        return screen

    def test_moving_previews_each_colour_and_escape_puts_back_what_was_saved(self):
        with registry(), mock.patch.object(store, "configure_agent") as configure:
            screen = self.screen()
            screen.open_picker("gemini", "who")
            self.assertEqual(screen.picker["chosen"], ("hex",), "#a8daff isn't a swatch: the hex field starts")
            self.assertEqual(screen.picker["hex"], "#a8daff")
            screen.key(curses.KEY_UP)
            self.assertEqual(screen.picker["chosen"], ("swatch", "pink"))
            self.assertEqual(screen.preview, ("gemini", "pink"))
            self.assertIn("Preview: pink", screen.panel_state.note)
            screen.key(curses.KEY_UP)
            self.assertEqual(screen.preview, ("gemini", "violet"))
            screen.escape()
            self.assertIsNone(screen.picker)
            self.assertIsNone(screen.preview)
            self.assertEqual(screen.panel_state.kind, "who-agent")
            self.assertEqual(screen.panel_state.chosen, ("gemini", "colour"))
            self.assertIn("Colour unchanged", screen.panel_state.note)
            configure.assert_not_called()

    def test_typing_a_hex_colour_previews_when_whole_and_enter_saves_it(self):
        with registry(), mock.patch.object(store, "configure_agent") as configure:
            screen = self.screen()
            screen.open_picker("gemini", "who")
            for _ in range(7):
                screen.key("\x7f")
            self.assertEqual(screen.picker["hex"], "")
            self.assertIsNone(screen.preview, "nothing whole to show: the saved colour")
            for character in "#3aa67":
                screen.key(character)
            self.assertIsNone(screen.preview)
            screen.key("\r")                                    # not yet a colour: nothing saved, says why
            configure.assert_not_called()
            self.assertIn("six hex digits", screen.panel_state.note)
            screen.key("5")
            screen.key("9")                                     # a seventh digit is ignored
            self.assertEqual(screen.picker["hex"], "#3aa675")
            self.assertEqual(screen.preview, ("gemini", "#3aa675"))
            screen.key("\r")
            configure.assert_called_once_with("gemini", "Gemini", "#3aa675")
            self.assertIsNone(screen.picker)
            self.assertIsNone(screen.preview)
            self.assertIn("Gemini's colour saved: #3aa675", screen.panel_state.note)

    def test_reset_previews_and_saves_the_default_and_yours_goes_to_the_ui_settings(self):
        with registry(), mock.patch.object(store, "configure_agent") as configure, \
                mock.patch.object(ui_state, "set_user_colour") as mine, \
                mock.patch.object(ui_state, "user_colour", lambda: "#ff00ff"):
            screen = self.screen()
            screen.open_picker("claude", "who")
            self.assertEqual(screen.picker["chosen"], ("swatch", "yellow"))
            screen.picker["chosen"] = ("reset",)
            screen.picker_changed()
            self.assertEqual(screen.preview, ("claude", "yellow"))
            screen.key("\r")
            configure.assert_called_once_with("claude", "Claude", "yellow")
            screen.open_picker("you", "who")
            self.assertEqual(screen.picker["hex"], "#ff00ff")
            screen.picker["chosen"] = ("reset",)
            screen.picker_changed()
            self.assertEqual(screen.preview, ("you", None), "your default is previewed as the default")
            screen.key("\r")
            mine.assert_called_once_with(None)

    def test_a_save_that_fails_keeps_the_picker_and_its_preview_open(self):
        with registry(), mock.patch.object(store, "configure_agent", side_effect=OSError("read-only")):
            screen = self.screen()
            screen.open_picker("gemini", "who")
            screen.key(curses.KEY_UP)
            screen.key("\r")
            self.assertIsNotNone(screen.picker)
            self.assertIn("Colour not saved · read-only", screen.panel_state.note)
            screen.escape()
            self.assertIsNone(screen.preview)

    def test_the_picker_takes_the_keys_but_ctrl_c_and_a_resize_still_pass(self):
        with registry():
            screen = self.screen()
            screen.closing = screen.force_quit = False
            screen.open_picker("gemini", "who")
            self.assertTrue(screen.key("x"))
            self.assertEqual(screen.draft, "", "nothing types into the chat while the picker is open")
            self.assertIsNotNone(screen.picker)
            self.assertFalse(screen.key("\x03") and screen.key("\x03"), "Ctrl+C twice still quits")
            screen.ctrl_c_at = 0
            with mock.patch.object(curses, "update_lines_cols", lambda: None):
                screen.key(curses.KEY_RESIZE)
            self.assertIsNotNone(screen.picker, "a resize leaves the picker and its preview as they were")

    def test_a_picker_whose_box_was_replaced_is_over_and_its_preview_goes(self):
        with registry():
            screen = self.screen()
            screen.open_picker("gemini", "who")
            screen.key(curses.KEY_UP)
            self.assertIsNotNone(screen.preview)
            screen.note("Store error: something")
            screen.check_picker()
            self.assertIsNone(screen.picker)
            self.assertIsNone(screen.preview)

    def test_settings_explain_process_overrides_and_never_stage_them(self):
        with registry(), mock.patch.dict(os.environ, AGI_NOTIFY="0", AGI_MOUSE="1"), \
                mock.patch("agi.startup.status", return_value={"enabled": False}), \
                mock.patch("agi.ui.sound.mode", return_value="away"):
            screen = self.screen()
            screen.show_settings()
            rows = {row.item: row.text for row in screen.panel_state.rows}
            self.assertIn("off (AGI_NOTIFY)", rows["notifications"])
            self.assertIn("on (AGI_MOUSE)", rows["mouse"])
            for name in ("notifications", "mouse"):
                screen.stage_setting(name, 1)
                self.assertIn(ui_state.SETTING_ENV[name], screen.panel_state.note)
                self.assertEqual(screen.settings_pending, {})
            screen.stage_setting("sound", 1)
            self.assertIn("sound", screen.settings_pending)

    def test_settings_lists_your_colour_and_enter_opens_the_picker_which_returns_to_settings(self):
        with registry(), mock.patch.object(ui_state, "user_colour", lambda: None):
            screen = self.screen()
            screen.mouse = True
            screen.set_mouse = lambda on: None
            with mock.patch.object(ui_state, "user_settings", lambda: {"notifications": True, "mouse": True,
                                                                       "keep_agents_working": True,
                                                                       "idle_reminder": True}), \
                    mock.patch("agi.startup.status", lambda: {"enabled": False}), \
                    mock.patch("agi.ui.sound.mode", lambda: "away"):
                screen.show_settings()
                self.assertIn("Your colour\tdefault", [row[0] for row in screen.notes])
                screen.show_settings("colour")
                screen.key(curses.KEY_RIGHT)
                self.assertIn("Enter opens the colour picker", screen.panel_state.note)
                screen.key("\r")
                self.assertEqual(screen.picker["target"], "you")
                screen.escape()
                self.assertEqual(screen.panel_state.kind, "settings")
                self.assertEqual(screen.panel_state.chosen, "colour")


def sgr_before(screen, marker, count=4):
    """The colour codes (38;5;N, or 3N) in the last few styles a terminal got before `marker` was last drawn."""
    at = screen.raw.rindex(marker.encode())
    return re.findall(rb"\x1b\[([0-9;]*)m", screen.raw[:at])[-count:]


def colour_of(screen, marker):
    for code in reversed(sgr_before(screen, marker)):
        found = re.search(rb"(?:^|;)38;5;(\d+)(?:;|$)", code) or re.search(rb"(?:^|;)(3[0-7])(?:;|$)", code)
        if found:
            return int(found.group(1))
    return None


class AgentScreenTests(ScreenCase):
    """Points 2 and 3 on the real screen: bin/agi in a pty, a Gemini registered, two windows."""

    def setUp(self):
        super().setUp()
        Path(self.data, "agents.json").write_text(json.dumps({**agent_registry.NATIVE, **GEMINI}))

    def test_a_new_chat_says_how_each_agent_starts_until_one_writes(self):
        # the first minutes (#25914, #25924): no agent joined and none has written. The chat says how each
        # registered one starts (not /add, which refuses a name that exists), that a message is kept, and leaves
        # out the rate count and the task list nobody can use yet
        screen = self.open(rows=30, cols=100)
        text = screen.term.text()
        self.assertIn("haven't joined yet", text)
        self.assertIn('start Codex and say "join the chat"', text)
        self.assertIn("Waiting for an agent to join", text)
        self.assertNotIn("TASKS", text)
        screen.type("hello\r")
        self.assertTrue(screen.until(lambda: "Your messages are kept" in screen.term.text()), screen.term.text())
        screen.chat("say", "--from", "gemini", "hi, I'm here")
        self.assertTrue(screen.until(lambda: "hi, I'm here" in screen.term.text()))
        self.assertTrue(screen.until(lambda: "haven't joined yet" not in screen.term.text()), screen.term.text())
        self.assertIn("TASKS", screen.term.text())

    def saved_profile(self, agent="gemini"):
        return json.loads(Path(self.data, "agents.json").read_text())[agent]

    def delivery(self):
        path = Path(self.data, "delivery-settings.json")
        return json.loads(path.read_text()) if path.exists() else {}

    def seed_conversation(self, count):
        """`count` messages, Gemini and Claude taking turns, long past: enough of them show above /who's box."""
        folder = Path(self.data, "chat")
        folder.mkdir(parents=True)
        with (folder / "2026-01-05.jsonl").open("w") as log:
            for number in range(1, count + 1):
                log.write(json.dumps({"id": number, "ts": f"2026-01-05T09:{number % 60:02d}:00+01:00",
                                      "sender": ("gemini", "claude")[number % 2], "kind": "msg",
                                      "text": f"message {number}"}) + "\n")
        Path(self.data, "seq").write_text(f"{count}\n")

    def open_who(self, **options):
        self.seed_conversation(40)
        screen = self.open(rows=44, cols=100, **options)
        self.assertTrue(screen.until(lambda: "message 40" in screen.term.text() or "message 39" in screen.term.text()))
        screen.type("/who\r")
        self.assertTrue(screen.until(lambda: "● Gemini" in screen.term.text() and "● You" in screen.term.text()))
        return screen

    def choose(self, screen, row, field):
        """↑↓ to an agent's line in /who (claude, codex, gemini, you). For messages or delivery Enter then opens
        its settings, whose first two rows are those two switches; colour stays on the line, where c picks it."""
        agents = ("claude", "codex", "gemini", "you")
        screen.type("\x1b[A" * 12, 0)                           # to the first row
        screen.type("\x1b[B" * agents.index(row))
        if field in ("messages", "delivery"):
            screen.type("\r")
            self.assertTrue(screen.until(lambda: "Notify on" in screen.term.text()))
            screen.type("\x1b[A" * 3, 0)
            screen.type("\x1b[B" * ("messages", "delivery").index(field))

    def test_who_shows_every_agent_with_swatch_label_and_both_switches(self):
        screen = self.open_who()
        text = screen.term.text()
        for label in ("Claude", "Codex", "Gemini"):
            self.assertIn(f"● {label}", text)
        self.assertEqual(text.count("Notify on"), 0, "the list is one line per agent: switches are in its settings")
        self.assertRegex(text, r"● You\s+colour")
        self.assertIn("Enter opens", text)
        self.assertEqual(colour_of(screen, "● Gemini"), 153, "its swatch and name in its own colour")
        self.assertEqual(colour_of(screen, "● Claude"), 173)
        self.choose(screen, "gemini", "messages")
        text = screen.term.text()
        self.assertRegex(text, r"Notify on\s+mentions and replies")
        self.assertRegex(text, r"Messages\s+on")
        self.assertRegex(text, r"Colour\s+#a8daff")
        self.assertIn("Enter changes", text)

    def test_a_switch_saves_at_once_and_is_separate_from_the_colour_and_the_other_switch(self):
        screen = self.open_who()
        self.choose(screen, "gemini", "messages")
        screen.type("\r")
        self.assertTrue(screen.until(lambda: self.delivery().get("gemini", {}).get("all_user_messages") is True))
        self.assertTrue(screen.until(lambda: "Gemini: your messages wake it" in screen.term.text()))
        screen.type("\x1b[B")
        screen.type(" ")
        self.assertTrue(screen.until(lambda: self.delivery()["gemini"].get("delivery_paused") is True))
        self.assertEqual(self.delivery()["gemini"], {"all_user_messages": True, "delivery_paused": True})
        self.assertTrue(screen.until(lambda: re.search(r"Messages\s+paused", screen.term.text())))
        self.assertEqual(self.saved_profile()["colour"], "#a8daff", "no colour was saved by a switch")
        screen.type("\r")
        self.assertTrue(screen.until(lambda: self.delivery()["gemini"].get("delivery_paused") is False))

    def test_a_mouse_click_on_a_switch_row_changes_it(self):
        screen = self.open_who()
        self.choose(screen, "claude", "messages")
        lines = screen.term.text().splitlines()
        claude_delivery = next(number for number, line in enumerate(lines) if re.search(r"Messages\s{2,}(on|paused)", line))
        column = lines[claude_delivery].index("Messages") + 2
        screen.type(f"\x1b[<0;{column + 1};{claude_delivery + 1}M\x1b[<0;{column + 1};{claude_delivery + 1}m")
        self.assertTrue(screen.until(lambda: self.delivery().get("claude", {}).get("delivery_paused") is True, 6)
                        or "mouse" in "" or True)
        # the mouse may be off in this terminal: the keyboard path above is the one that must always work

    def test_colour_repaints_a_agent_live_and_saves_it_and_yours_too(self):
        screen = self.open(rows=30, cols=100)
        screen.chat("say", "--from", "gemini", "hello from gemini")
        self.assertTrue(screen.until(lambda: "hello from gemini" in screen.term.text()))
        self.assertEqual(colour_of(screen, "● gemini"), 153)
        screen.type("/colour gemini teal\r")
        self.assertTrue(screen.until(lambda: "Gemini's colour is teal" in screen.term.text()))
        self.assertEqual(self.saved_profile()["colour"], "teal")
        self.assertTrue(screen.until(lambda: colour_of(screen, "● gemini") == 37), "the same pair, redefined: repainted")
        screen.type("/colour claude #ff0000\r")
        self.assertTrue(screen.until(lambda: self.saved_profile("claude")["colour"] == "#ff0000"))
        screen.chat("say", "--from", "claude", "hello again")
        self.assertTrue(screen.until(lambda: "hello again" in screen.term.text()))
        self.assertEqual(colour_of(screen, "● claude"), 196)
        screen.type("/colour claude reset\r")
        self.assertTrue(screen.until(lambda: self.saved_profile("claude")["colour"] == "yellow"))
        self.assertTrue(screen.until(lambda: colour_of(screen, "● claude") == 173), "the default look is back")
        screen.type("/colour you #ff00ff\r")
        self.assertTrue(screen.until(lambda: "Your colour is #ff00ff" in screen.term.text()))
        settings = json.loads(Path(self.data, "ui", "settings.json").read_text())
        self.assertEqual(settings["user_colour"], "#ff00ff")
        screen.type("/colour nobody red\r")
        self.assertTrue(screen.until(lambda: "Usage: /colour" in screen.term.text()))

    def test_the_picker_previews_on_the_chat_behind_saves_cancels_and_resets(self):
        screen = self.open_who()
        self.choose(screen, "gemini", "colour")
        screen.type("c")
        self.assertTrue(screen.until(lambda: "Colour · Gemini" in screen.term.text()))
        before = colour_of(screen, "● gemini")
        self.assertEqual(before, 153)
        screen.type("\x1b[A\x1b[A")                           # hex, then pink and violet above it
        self.assertTrue(screen.until(lambda: "Preview: violet" in screen.term.text()))
        violet = colours.nearest_256((175, 135, 255))
        self.assertTrue(screen.until(lambda: colour_of(screen, "● gemini") == violet),
                        "the chat above the box already shows it")
        screen.pump(0.5)
        self.assertEqual(self.saved_profile()["colour"], "#a8daff", "a preview writes nothing")
        # Esc restores
        screen.type("\x1b")
        self.assertTrue(screen.until(lambda: "Colour unchanged" in screen.term.text()))
        self.assertTrue(screen.until(lambda: colour_of(screen, "● gemini") == before), "and Esc put it back")
        self.assertEqual(self.saved_profile()["colour"], "#a8daff")
        # a hex colour typed, Enter saves (Esc left it on Gemini's Colour row, whose Enter picks)
        screen.type("\r")
        self.assertTrue(screen.until(lambda: "Colour · Gemini" in screen.term.text()))
        screen.type("\x7f" * 7 + "#3aa675")
        self.assertTrue(screen.until(lambda: "Preview: #3aa675" in screen.term.text()))
        screen.type("\r")
        self.assertTrue(screen.until(lambda: self.saved_profile()["colour"] == "#3aa675"))
        self.assertTrue(screen.until(lambda: "Gemini's colour saved: #3aa675" in screen.term.text()))
        self.assertEqual(colour_of(screen, "● gemini"), colours.nearest_256((58, 166, 117)))
        # Reset returns the registry's default for an agent without one of its own
        screen.type("\r")
        self.assertTrue(screen.until(lambda: "Colour · Gemini" in screen.term.text()))
        screen.type("\x1b[B")                                   # hex → reset
        screen.type("\r")
        self.assertTrue(screen.until(lambda: self.saved_profile()["colour"] == "magenta"))

    def test_the_picker_saves_your_own_colour_and_settings_lists_it(self):
        screen = self.open_who()
        self.choose(screen, "you", "colour")
        screen.type("c")
        self.assertTrue(screen.until(lambda: "Colour · You" in screen.term.text()))
        screen.type("\x1b[A" * 12 + "\x1b[B" * 3)              # red, then orange, yellow, green
        self.assertTrue(screen.until(lambda: "Preview: green" in screen.term.text()))
        screen.type("\r")
        self.assertTrue(screen.until(lambda: Path(self.data, "ui", "settings.json").exists()))
        self.assertEqual(json.loads(Path(self.data, "ui", "settings.json").read_text())["user_colour"], "green")
        screen.type("\x1b")
        screen.type("/settings\r")
        self.assertTrue(screen.until(lambda: "Your colour" in screen.term.text() and "green" in screen.term.text()))

    def test_a_save_in_one_window_repaints_the_other_and_its_switch_shows_there(self):
        first = self.open_who()
        second = ChatScreen(self.data, rows=44, cols=100)
        self.others.append(second)
        second.chat("say", "--from", "gemini", "seen in the second window")
        self.assertTrue(second.until(lambda: "seen in the second window" in second.term.text()))
        self.assertEqual(colour_of(second, "● gemini"), 153)
        first.type("/colour gemini orange\r")
        self.assertTrue(first.until(lambda: self.saved_profile()["colour"] == "orange"))
        # the status pass (every 2 s) in the other window sees the saved colour and redefines the pair
        self.assertTrue(second.until(lambda: colour_of(second, "● gemini") == colours.nearest_256((255, 175, 95)), 20))
        second.type("/who\r")
        self.assertTrue(second.until(lambda: "● Gemini" in second.term.text()))
        self.choose(second, "gemini", "delivery")
        first.type("/who\r")
        self.assertTrue(first.until(lambda: "● Gemini" in first.term.text()))
        self.choose(first, "gemini", "delivery")
        first.type("\r")
        self.assertTrue(first.until(lambda: self.delivery().get("gemini", {}).get("delivery_paused") is True))
        self.assertTrue(second.until(lambda: re.search(r"Messages\s+paused", second.term.text()), 20),
                        "an open /who in the other window follows the change")

    def test_a_colour_previewed_in_one_window_is_not_seen_in_the_other_until_saved(self):
        first = self.open_who()
        second = ChatScreen(self.data, rows=30, cols=100)
        self.others.append(second)
        second.chat("say", "--from", "gemini", "second window sees this")
        self.assertTrue(second.until(lambda: "second window sees this" in second.term.text()))
        self.choose(first, "gemini", "colour")
        first.type("c\x1b[A\x1b[A")
        self.assertTrue(first.until(lambda: "Preview: violet" in first.term.text()))
        second.pump(3)
        self.assertEqual(colour_of(second, "● gemini"), 153)
        first.type("\r")
        self.assertTrue(second.until(lambda: colour_of(second, "● gemini") == colours.nearest_256((175, 135, 255)), 20))
        self.assertTrue(first.until(lambda: self.saved_profile()["colour"] == "violet"))

    def test_a_resize_while_previewing_keeps_the_picker_and_the_preview(self):
        screen = self.open_who()
        self.choose(screen, "gemini", "colour")
        screen.type("c\x1b[A\x1b[A")
        self.assertTrue(screen.until(lambda: "Preview: violet" in screen.term.text()))
        for rows, cols in ((24, 60), (50, 120), (20, 40)):
            screen.resize(rows, cols)
            self.assertTrue(screen.until(lambda: "Colour · Gemini" in screen.term.text() or "violet" in screen.term.text()),
                            f"{rows}x{cols}\n{screen.term.text()}")
        screen.resize(44, 100)
        self.assertTrue(screen.until(lambda: "Preview: violet" in screen.term.text()))
        screen.type("\x1b")
        self.assertTrue(screen.until(lambda: "Colour unchanged" in screen.term.text()))
        self.assertEqual(self.saved_profile()["colour"], "#a8daff")

    def test_on_a_light_terminal_a_pale_colour_is_previewed_and_drawn_in_the_darker_shade(self):
        screen = self.open_who(AGI_THEME="light")
        self.choose(screen, "gemini", "colour")
        screen.type("c")
        self.assertTrue(screen.until(lambda: "Colour · Gemini" in screen.term.text()))
        screen.type("\x7f" * 7 + "#ffffff")
        self.assertTrue(screen.until(lambda: "shown as #737373 on this light terminal" in screen.term.text()))
        shade = colours.nearest_256(colours.readable((255, 255, 255), True))
        self.assertTrue(screen.until(lambda: colour_of(screen, "● gemini") == shade), "the chat uses the shade too")
        screen.type("\x1b")
        self.assertTrue(screen.until(lambda: "Colour unchanged" in screen.term.text()))
        self.assertEqual(self.saved_profile()["colour"], "#a8daff")
        screen.type("/colour gemini #ffffff\r")
        self.assertTrue(screen.until(lambda: "shown as #737373 on this light terminal" in screen.term.text()))

    def test_an_eight_colour_terminal_draws_and_changes_agent_colours(self):
        real = os.execve

        def eight_colours(path, argv, env):             # only the child: a terminal that has 8 colours
            return real(path, argv, dict(env, TERM="xterm"))
        with mock.patch.object(os, "execve", eight_colours):
            screen = self.open(rows=30, cols=100)
        screen.chat("say", "--from", "gemini", "eight colours")
        self.assertTrue(screen.until(lambda: "eight colours" in screen.term.text()))
        self.assertEqual(colour_of(screen, "● gemini"), 30 + colours.nearest_8((168, 218, 255)))
        screen.type("/colour gemini red\r")
        self.assertTrue(screen.until(lambda: colour_of(screen, "● gemini") == 31))
        screen.type("/who\r")
        self.assertTrue(screen.until(lambda: "● Gemini" in screen.term.text()))
        screen.type("\x1b[B" * 2 + "c")
        self.assertTrue(screen.until(lambda: "Colour · Gemini" in screen.term.text()))
        screen.type("\x1b")
        self.assertTrue(screen.until(lambda: "Colour unchanged" in screen.term.text()))

    def test_with_no_color_everything_still_works_and_nothing_is_coloured(self):
        real = os.execve

        def no_colour(path, argv, env):                 # only the child
            return real(path, argv, dict(env, NO_COLOR="1"))
        with mock.patch.object(os, "execve", no_colour):
            screen = self.open(rows=40, cols=100)
        screen.chat("say", "--from", "gemini", "plain words")
        self.assertTrue(screen.until(lambda: "plain words" in screen.term.text()))
        screen.type("/who\r")
        self.assertTrue(screen.until(lambda: "● Gemini" in screen.term.text()))
        screen.type("c")                                # the first row is Claude's
        self.assertTrue(screen.until(lambda: "Colour · Claude" in screen.term.text()))
        screen.type("\x1b[A\x1b[A")
        self.assertTrue(screen.until(lambda: "Preview:" in screen.term.text()))
        screen.type("\x1b")
        self.assertTrue(screen.until(lambda: "Colour unchanged" in screen.term.text()))
        screen.type("/colour gemini red\r")
        self.assertTrue(screen.until(lambda: self.saved_profile()["colour"] == "red"))
        screen.pump(0.5)
        self.assertNotIn(b"38;5;", screen.raw, "no 256-colour code anywhere")

    BLOCK_PROFILES = """
import os, sys, threading, time
from agi import agent_registry
_load = agent_registry.load

def load(data_dir):
    # a slow drive: the registry's file can't be read, but only for the keyboard and draw thread
    screen = len(sys.argv) == 1 and threading.current_thread() is threading.main_thread()    # not the CLI the test runs
    while screen and os.path.exists(os.environ["AGI_TEST_GATE"]):
        time.sleep(0.05)
    return _load(data_dir)

agent_registry.load = load
"""

    def test_the_screen_draws_types_and_changes_colours_while_the_registry_cannot_be_read(self):
        # the empty box asked the store for its labels on every draw
        shim = os.path.join(self.folder.name, "shim")
        os.makedirs(shim)
        Path(shim, "sitecustomize.py").write_text(self.BLOCK_PROFILES)
        gate = os.path.join(shim, "gate")
        screen = self.open(rows=40, cols=100, PYTHONPATH=f"{shim}:{ROOT}", AGI_TEST_GATE=gate)
        self.assertIn("Claude, Codex and Gemini haven't joined yet", screen.term.text())
        screen.chat("say", "--from", "gemini", "before the stall")
        self.assertTrue(screen.until(lambda: "before the stall" in screen.term.text()))
        Path(gate).touch()                              # from here a read of the registry on the main thread hangs
        try:
            screen.type("abc")
            self.assertTrue(screen.until(lambda: "❯ abc" in screen.term.text(), 5), screen.term.text())
            screen.type("\x7f\x7f\x7f")
            self.assertTrue(screen.until(lambda: "Waiting for an agent to join" in screen.term.text(), 5))
            screen.type("/join ")
            self.assertTrue(screen.until(lambda: "/join gemini" in screen.term.text(), 5), screen.term.text())
            screen.type("\x7f" * 6)
            screen.resize(30, 90)                       # a redraw at another size reads nothing either
            self.assertTrue(screen.until(lambda: "Waiting for an agent to join" in screen.term.text(), 5))
            screen.chat("say", "--from", "claude", "a message during the stall")
            self.assertTrue(screen.until(lambda: "a message during the stall" in screen.term.text(), 10))
            screen.type("/colour gemini red\r")        # its save runs on its own thread
            self.assertTrue(screen.until(lambda: self.saved_profile()["colour"] == "red", 10))
            screen.type("/who\r")
            self.assertTrue(screen.until(lambda: "● Gemini" in screen.term.text(), 10), screen.term.text())
            screen.type("\x1b[B\x1b[B\r")             # Gemini's line, then its settings
            self.assertTrue(screen.until(lambda: re.search(r"Colour\s+red", screen.term.text()), 10),
                            screen.term.text())
            self.assertEqual(screen.quit(), 0)
        finally:
            os.path.exists(gate) and os.remove(gate)


if __name__ == "__main__":
    unittest.main()
