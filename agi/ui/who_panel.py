"""/who and /model (T22848; the user's 1a, #24262): one line per agent, each agent's settings a press away, and every
agent's model. A mixin of the chat screen, moved out of composer.py unchanged (T23838 point 1, #24670, #24675), with
its commands' help beside it."""
import curses
import time

from agi import delivery_probe, membership, store
from agi.ui import agents, panel_state, panel_style
from agi.ui.text import clean, duration, reason, text_width

HELP = {
    "/who": ("", "who is here: each agent's state, model and access; Enter for its settings"),
    "/model": ("[NAME]", "each agent's model; with a name, choose one between its turns where AGI can"),
}


class WhoPanel:
    def who(self):
        """/who as plain rows (text, style): see who_rows for what each holds."""
        return [(row.text, row.kind) for row in self.who_rows()]

    def style_of(self, agent):
        """The name of the screen style an agent is drawn in: its own colour (`name:ID`, which no screen style
        can be called), else the shared agent one."""
        return f"name:{agent}" if f"name:{agent}" in getattr(self, "attr", ()) else "agent"

    def who_facts(self):
        """Every disk read /who's rows need, in one call that runs off the input thread (`off_thread`): per
        agent its ack, wake timings, connection line and the two switches. A read that fails shows as unknown."""
        facts = {}
        for agent in agents.ids():
            try:
                timing = store.wake_timing(agent)
            except (OSError, ValueError):
                timing = None
            try:
                switches = membership.delivery_settings(agent)
            except (OSError, ValueError):
                switches = {"all_user_messages": None, "delivery_paused": None}
            model = access = brief = None
            if agents.provider(agent) == "on-demand":
                from agi.on_demand import Agent
                try:
                    model = Agent(agent).displayed_model()
                    access = Agent(agent).displayed_access()
                    brief = Agent(agent).displayed_access(brief=True)
                except (ValueError, OSError):
                    pass
            facts[agent] = {"model": model, "access": access, "access_brief": brief, "acked": store.get_ack(agent),
                            "timing": timing, "connection": self.connection_row(agent), "switches": switches}
        return facts

    def colour_word(self, who):
        """What a colour row says: the name or #rrggbb in use, and "(default)" when nothing was chosen."""
        if who == "you":
            return (self.look[1] if self.look else None) or "default"      # what the status pass last read
        colour = agents.profile(who).get("colour", "")
        return colour + (" (default)" if colour == agents.default_colour(who) else "")

    def who_rows(self):
        """/who as one line per agent (T22848, the user's 1a in #24262): its name, its state in the settled words
        (#24292), then its model and access where AGI knows them, and a late wake; the mockup's line, so it fits; Enter opens
        that agent's settings (agent_rows). Your own colour last."""
        rows = []
        facts = self.off_thread(self.who_facts)
        for agent, fact in facts.items():
            parts = [self.state_text(agent) if self.presence else "checking…"]   # unread: in its settings
            parts.append(fact.get("model"))         # a client's own window chooses its model: said in its settings
            parts.append(fact.get("access_brief"))
            # two separate signals (Codex, #24513): a missed wake, from its timing alone, adds "#N unhandled"; a
            # connection problem only colours the line, since the state already says what's wrong
            _, timing_kind = self._timing(agent, fact["timing"])
            missed = timing_kind == "error"
            broken = bool(fact["connection"]) and fact["connection"][1] == "error"
            errored = bool(self.presence) and self.agent_state(agent) == "error"
            kind = "error" if missed or broken or errored else "dim"
            name = f"● {agents.label(agent)}"
            if missed:                              # the short form; its settings say how long and whether queued
                parts.append(f"#{fact['timing']['oldest_unacked']['id']} unhandled")
            text = f"{name}\t" + " · ".join(part for part in parts if part)
            rows.append(panel_state.Row(text, panel_style.spanned(kind, [(0, text_width(name), self.style_of(agent))]),
                                        (agent, "open"), self.who_open))
        you = "● You"
        rows.append(panel_state.Row(f"{you}\tcolour {self.colour_word('you')}",
                                    panel_style.spanned("dim", [(0, text_width(you), "user")]), ("you", "colour"),
                                    self.who_open))
        return rows

    def _unread(self, agent, acked):
        return sum(1 for m in self.messages if m["id"] > acked and m["kind"] == "msg" and m["sender"] != agent)

    def _runner_error(self, agent):
        """Cleaned, single-line, bounded runner error text when the agent is currently in error state, else None."""
        if not self.presence or self.agent_state(agent) != "error":
            return None
        runner = (self.presence.get(agent) or {}).get("runner")
        if not isinstance(runner, dict):
            return None
        text = " ".join(clean(runner.get("error") or "").split())
        if not text:
            return None
        return text if len(text) <= 120 else text[:119].rstrip() + "…"

    def agent_rows(self, agent):
        """One agent's settings, from its /who line (T22848): how it's doing, then what you can change, each a row
        Enter changes, in the settled words (#24292): Notify on, Messages, Model, Access, Colour, Send test."""
        fact = self.off_thread(self.who_facts)[agent]
        state = self.state_text(agent) if self.presence else "checking…"
        spoke = next((m for m in reversed(self.messages) if m["sender"] == agent and m["kind"] == "msg"), None)
        timing, kind = self._timing(agent, fact["timing"])
        rows = [panel_state.Row(f"{state} · {self._unread(agent, fact['acked'])} unread · spoke "
                                + ("not yet" if spoke is None else self._ago(spoke)), "dim")]
        if error_text := self._runner_error(agent):
            rows.append(panel_state.Row(error_text, "error"))
        if timing:                              # its wake times, or the wake it missed, on a line of their own
            rows.append(panel_state.Row(timing.removeprefix(" · "), kind))
        if self.todo_list is not None:
            rows.append(panel_state.Row(self.next_row(agent).strip(), "dim"))
        if fact["connection"]:
            text, style = fact["connection"]
            rows.append(panel_state.Row(text.strip(), style))
        switches = fact["switches"]
        everything, paused = switches["all_user_messages"], switches["delivery_paused"]
        rows.append(panel_state.Row("Notify on\t" + ("can't tell" if everything is None else "all your messages"
                                                    if everything else "mentions and replies"),
                                    "panel", (agent, "messages"), self.who_open))
        rows.append(panel_state.Row("Messages\t" + ("can't tell" if paused is None else "paused" if paused else "on"),
                                    "panel", (agent, "delivery"), self.who_open))
        if fact.get("model"):
            rows.append(panel_state.Row(f"Model\t{fact['model']}", "panel", (agent, "model"), self.who_open))
        elif agents.is_native(agent):
            rows.append(panel_state.Row("Model\tchosen in its own window", "dim"))
        if fact.get("access"):
            rows.append(panel_state.Row(f"Access\t{fact['access']}", "panel", (agent, "access"), self.who_open))
        rows.append(panel_state.Row(f"Colour\t{self.colour_word(agent)}", "panel", (agent, "colour"), self.who_open))
        try:                                    # names only: never a value or a command (T24527, Codex #24503)
            from agi import secret_run
            names = self.off_thread(secret_run.configured_names, agent)
        except (OSError, ValueError):
            rows.append(panel_state.Row("Secrets\tcan't read the grants file", "dim"))
        else:
            if names:
                rows.append(panel_state.Row("Secrets\t" + ", ".join(names), "dim"))
        if agents.has_delivery_test(agent):
            if self.presence and self.agent_state(agent) == "error":
                rows.append(panel_state.Row("Send test\tresolve the error first", "dim"))
            else:
                rows.append(panel_state.Row("Send test\tmay use your quota", "panel",
                                            (agent, "test"), self.who_open))
        return rows

    def who_signature(self):
        """What /who's settings rows show, to notice a change made in another window: from what the status pass
        already read (no disk here, on the input thread)."""
        def agent_key(agent):
            info = self.presence.get(agent) or {}
            member = info.get("member") or {}
            runner = info.get("runner")
            runner_key = ((runner.get("enabled"), runner.get("alive"), runner.get("status"), runner.get("error"))
                          if isinstance(runner, dict) else None)
            return (agent, self.agent_state(agent) if self.presence else None,
                    (member.get("all_user_messages"), member.get("delivery_paused")),
                    runner_key, agents.profile(agent).get("colour"))
        return (tuple(agent_key(agent) for agent in agents.ids()),
                self.look[1] if self.look else None)

    def refresh_who(self):
        """Redraw an open /who when what its rows show has changed: a switch or colour saved in another window, found
        by the status pass, whether or not anything else in that pass moved."""
        panel = getattr(self, "panel_state", None)
        if (panel is not None and panel.kind in ("who", "who-agent") and self.picker is None
                and self.notes == getattr(self, "panel_notes", None)
                and getattr(panel, "signature", None) != self.who_signature()):
            if panel.kind == "who-agent":
                self.show_agent(panel.agent, panel.chosen, fresh=False)
            else:
                self.show_who(panel.chosen, fresh=False)
            return True
        return False

    def show_who(self, chosen=None, fresh=True):
        """/who on the shared panel state (T6712): one line per agent, ↑↓ choose, Enter opens that agent's settings
        (show_agent), c its colour. `chosen` naming one agent's setting reopens that agent's settings on it, so a
        change made there comes back to where it was made."""
        if chosen and chosen[0] != "you" and chosen[1] != "open":
            self.show_agent(chosen[0], chosen, fresh=fresh)
            return
        old = getattr(self, "panel_state", None)
        keep = None if fresh or old is None or old.kind != "who" else old
        panel = self.panel_state = panel_state.Panel("who", "Who's here", self.who_rows())
        panel.choose_first()
        if keep is not None:
            panel.offset = keep.offset
            panel.chosen = keep.chosen if keep.chosen in panel.choices() else panel.chosen
        if chosen in panel.choices():
            panel.chosen = chosen

        def enter():
            field = panel.chosen[1] if panel.chosen else None
            return "Enter picks a colour" if field == "colour" else "Enter opens"
        panel.actions = [panel_state.Action("Esc closes", (), None, 0),
                         panel_state.Action(enter, ("\r", curses.KEY_ENTER), self.who_open, 1),
                         panel_state.Action("", (" ",), self.who_open, 1),
                         panel_state.Action("c to choose a colour", ("c", "C"), self.who_colour, 2),
                         panel_state.Action("↑↓ choose", (), None, 2)]
        panel.signature = self.who_signature()
        self.sync_panel()

    def show_agent(self, agent, chosen=None, fresh=True):
        """One agent's settings from its /who line (T22848): Enter changes the chosen one, Esc goes back to the list
        on that agent's line."""
        if agent not in agents.ids():
            self.show_who()
            return
        old = getattr(self, "panel_state", None)
        keep = None if fresh or old is None or old.kind != "who-agent" or old.agent != agent else old
        panel = self.panel_state = panel_state.Panel("who-agent", agents.label(agent), self.agent_rows(agent))
        panel.agent = agent
        panel.choose_first()
        if keep is not None:
            panel.offset = keep.offset
            panel.chosen = keep.chosen if keep.chosen in panel.choices() else panel.chosen
        if chosen in panel.choices():
            panel.chosen = chosen

        def enter():
            field = panel.chosen[1] if panel.chosen else None
            return {"colour": "Enter picks a colour", "test": "Enter sends it"}.get(field, "Enter changes")
        panel.actions = [panel_state.Action("Esc back", (), None, 0),
                         panel_state.Action(enter, ("\r", curses.KEY_ENTER), self.who_open, 1),
                         panel_state.Action("", (" ",), self.who_open, 1),
                         panel_state.Action("c to choose a colour", ("c", "C"),
                                            lambda item: self.open_picker(agent, "who"), 2),
                         panel_state.Action("↑↓ choose", (), None, 2)]
        panel.signature = self.who_signature()
        self.sync_panel()

    def who_open(self, item):
        """Enter, Space or a click on a /who row: flip the switch there, or open the colour picker."""
        if not item:
            return
        agent, field = item
        if field == "open":
            self.show_agent(agent)
        elif field == "test":
            self.delivery_test(agent)
        elif field == "model":
            from agi.ui.add import open_models
            open_models(self, agent)
        elif field == "access":
            self.choose_access(agent)
        elif field == "colour":
            self.open_picker(agent, "who")
        else:
            self.who_toggle(agent, field)

    def model_facts(self):
        """(agent, model shown, how it changes, whether /model can switch it) for every agent, read off the
        input thread."""
        from agi.on_demand import Agent
        facts = []
        for agent in agents.ids():
            kind, switchable = agents.provider(agent), False
            if kind == "on-demand":
                state = Agent(agent)._state()
                model = state.get("model") or "provider default"
                from agi.on_demand import SWITCHABLE
                if state.get("adapter") in SWITCHABLE and state.get("workspace"):
                    how, switchable = f"/model {agent} chooses from what its session offers", True
                elif state.get("adapter"):
                    how = "set when it was added; it doesn't offer a choice here"
                else:
                    model, how = "not set up yet", f"/add sets it up"
            elif agents.is_native(agent):     # the client's own window chooses it
                model, how = "chosen in its own window", f"switch it in {agents.label(agent)} itself"
            else:
                model, how = "chosen on its own computer", "AGI doesn't see it"
            facts.append((agent, model, how, switchable))
        return facts

    def model_command(self, argument):
        """/model (T22848, settled in #23768): each agent's model in one list; /model NAME opens the model choices
        where AGI can switch it (an ACP session, between turns), and otherwise says where it is chosen."""
        try:
            facts = self.off_thread(self.model_facts)
        except (OSError, ValueError) as error:
            self.note(f"Models · {reason(error)}", "error")
            return False
        if not argument:
            rows = [(f"{agents.label(agent)}\t{model}", "panel") for agent, model, _, _ in facts]
            rows.append(("/model NAME chooses one where AGI can", "dim"))
            self.show_read("models-all", "Models", rows)
            return True
        found = next((fact for fact in facts if fact[0] == argument), None)
        if found is None:
            self.note(f"No agent called {argument} · /model lists them", "error")
            return False
        agent, model, how, switchable = found
        if switchable:
            from agi.ui.add import open_models
            open_models(self, agent)
            return True
        self.note(f"{agents.label(agent)}: {model} · {how}")
        return True

    def choose_access(self, agent):
        """/who → Access (T23777): the available presets; full is asked once in plain words, the others apply from the
        next turn at once. Never during a turn: set_access refuses that."""
        from agi import access
        from agi.on_demand import Agent

        try:
            basis = self.off_thread(Agent(agent).access_basis)    # what this choice is about (#24049)
        except (OSError, ValueError) as error:
            self.note(f"Access · {reason(error)}", "error", sticky=True)
            return

        options = basis["options"]
        if not options:
            self.note("This launcher offers no access levels. Its own settings decide.", "error", sticky=True)
            return

        def apply(preset):
            try:
                result = self.off_thread(Agent(agent).set_access, preset, basis)
            except (OSError, ValueError) as error:
                self.note(f"Access not changed · {reason(error)}", "error", sticky=True)
                return
            self.show_who((agent, "access"), fresh=False)
            self.panel_state.note = f"{agents.label(agent)} · {result['describe']} · from its next turn"
            self.sync_panel()

        def pick(item):
            preset = item[1]
            self.panel_state = None
            if preset != "full":
                apply(preset)
                return
            if basis["binding"]["adapter"] == "command-v1":
                warning = f"From its next turn it can edit files and run commands. {options[preset]}"
            else:
                warning = ("From its next turn it can edit any of your files and run commands as you on this "
                           "computer, within the memory limit. You can set it back here.")
            self.ask(f"Give {agents.label(agent)} full access? {warning}",
                     lambda: apply("full"), lambda: self.show_who((agent, "access")), action="Give full access",
                     danger=True)
        rows = [panel_state.Row(f"  {access.LABELS[preset].capitalize()}\t{words}", "user", ("access", preset), pick)
                for preset, words in options.items()]
        panel = self.panel_state = panel_state.Panel("access", f"Access · {agents.label(agent)}", rows)
        panel.choose_first()
        panel.actions = [panel_state.Action("Esc closes", (), None, 0),
                         panel_state.Action("Enter chooses", ("\r", curses.KEY_ENTER), pick, 1),
                         panel_state.Action("↑↓ choose", (), None, 2)]
        self.sync_panel()

    def who_colour(self, item):
        if item:
            self.open_picker(item[0], "who")

    def who_toggle(self, agent, field):
        """Change one switch of one agent and save it at once (membership's own functions); the other switch
        and the colour are untouched."""
        name = agents.label(agent)
        try:
            now = self.off_thread(membership.delivery_settings, agent)
            if field == "messages":
                status = self.off_thread(membership.set_all_user_messages, agent, not now["all_user_messages"])
                said = (f"{name}: your messages wake it" if status["all_user_messages"]
                        else f"{name}: your messages reach it only when addressed")
            else:
                status = self.off_thread(membership.set_delivery_paused, agent, not now["delivery_paused"])
                said = (f"{name}: messages paused · they wait until you turn them back on" if status["delivery_paused"]
                        else f"{name}: messages on again")
        except (OSError, ValueError) as error:
            self.panel_state.note = f"{name}: not changed · {reason(error)}"
            self.sync_panel()
            return
        self.presence.setdefault(agent, {})["member"] = status
        self.show_who((agent, field))
        self.panel_state.note = said
        self.sync_panel()
        self.request_status()

    def next_row(self, agent):
        """Under an agent's /who row: its explicit Next (`agi todo next`), the one to-do the idle nudge would wake it
        for, or that there is none, so nobody gets woken (T9036; conversation 5 point 6, #9101-#9102)."""
        chosen = next((todo for todo in self.todo_list if todo["owner"] == agent and todo.get("is_next")), None)
        if chosen is None:
            return "  no next set"
        return f"  next: T{chosen['id']} {' '.join(clean(chosen.get('name') or chosen['title']).split())}"   # its name (T6712)

    def connection_row(self, agent):
        """Under an agent's /who row (#6020, #6107): left by choice, a connection that stopped (when it was last in
        touch and the one fix), or whether a delivery test has proven messages reach it."""
        if agents.has_bridge(agent):
            return self.bridge_row(agent)
        member = self.presence.get(agent, {}).get("member") or {}
        if member.get("session") and not member.get("joined"):
            return (f"  left the chat · /join {agent} brings it back", "dim")
        if member.get("joined") and not member.get("reachable"):
            contact = member.get("last_contact")
            since = f" · last contact {duration(time.time() - contact)} ago" if contact else ""
            fix = agents.fix_line(agent)
            try:
                command = membership.resume_command(agent)
            except (OSError, ValueError):
                command = None
            return (f"  connection stopped{since} · {fix}" + (f" · if its window is closed: {command}" if command
                                                               else ""), "error")
        remote = agents.provider(agent) == "ssh"     # no bound session: its registration is checked instead
        if not agents.has_delivery_test(agent) or not (member.get("joined") or remote):
            return None
        try:
            test = delivery_probe.status(agent)
        except (OSError, ValueError):
            return None
        state = test.get("state")
        if state == "confirmed" and (remote or test.get("session") == member.get("session")):
            return (f"  messages arrive · tested {duration(time.time() - test['confirmed_at'])} ago", "dim")
        if state in ("queued", "sent"):
            return (f"  test sent · waiting for {agents.label(agent)} to answer it", "dim")
        if state in ("expired", "failed"):
            return (f"  test {state} · {agents.fix_line(agent)}", "error")
        return (f"  not tested yet · /who test {agent} checks that messages arrive", "dim")

    def delivery_test(self, agent):
        """Show the cost before asking the selected session to answer a test."""
        try:
            member = self.off_thread(membership.status, agent)
        except (OSError, ValueError) as error:
            self.note(f"Not tested · {reason(error)}", "error")
            return False
        remote = agents.provider(agent) == "ssh"     # its own connection is its binding (T23531.8)
        if (not member["joined"] and not remote) or member["delivery_paused"]:
            self.note(f"Join {agent} and turn its messages on in /who before testing.", "error")
            return False

        def send():
            try:
                self.off_thread(delivery_probe.request, agent, expected=member["revision"])
            except (OSError, ValueError) as error:
                self.note(f"Not tested · {reason(error)}", "error")
                return
            self.note(f"Test sent to {agents.label(agent)} · /who shows the result")

        detail = "" if agents.is_native(agent) else " A test message will appear in this chat."
        if remote:
            detail += " It counts once that computer acknowledges it, within 10 minutes."
        self.ask(f"Send a test to {agents.label(agent)}? It asks the agent to respond and may use your quota.{detail}",
                 send, action="Send test", danger=True)
        return True
