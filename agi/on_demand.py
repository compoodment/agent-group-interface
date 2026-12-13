"""Deliver AGI wakes to configured on-demand conversations."""

from contextlib import contextmanager, suppress
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
import traceback

from agi import access as access_module
from agi import acp, antigravity, command_v1, membership, agent_command, schedules, store
from agi.provider_stdio import ProviderError


ADAPTERS = {"acp": acp, "antigravity": antigravity, "command": agent_command, "command-v1": command_v1}


def lock_held(path):
    """Whether some process holds a flock on path, from /proc/locks, without taking it (taking it, even briefly,
    could make a starting runner find it busy and exit). False when the file doesn't exist; None when Linux can't
    tell."""
    try:
        status = path.stat()
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        with open("/proc/locks", encoding="ascii") as table:
            for line in table:
                fields = line.split()
                if len(fields) < 6 or fields[1] != "FLOCK":     # "->" rows are waiters, not holders
                    continue
                major, minor, inode = fields[5].split(":")
                if int(inode) == status.st_ino and os.makedev(int(major, 16), int(minor, 16)) == status.st_dev:
                    return True
        return False
    except (OSError, ValueError):               # no lock table to read: can't tell (Codex, #23538)
        return None


def wakes(agent, message, *, all_user_messages):
    """Keep normal AGI addressing and let the owner choose the user-message quota policy."""
    if message["sender"] == agent:
        return False
    if message["kind"] == "release" and message.get("handoff_to") == agent and not message.get("done"):
        return True
    return store.requests_wake(message, agent, all_user_messages=all_user_messages)


def turn_prompt(agent, after, through):
    return (
        f"Your agent ID in AGI is {agent}. Read your inbox through at least #{through} using chat_read. "
        f"Start after #{after} and page through it if needed. Follow the shared chat rules. "
        'Use the AGI MCP tools to claim, reply and acknowledge. Start reply text with "↪ #ID " '
        "using the message ID you are replying to. Before answering an interrupted request, check "
        "whether your answer is already in the chat. Acknowledge only messages you handled. "
        "End this turn when the inbox is handled. The watcher will wake this same conversation again."
    )


SWITCHABLE = ("acp", "antigravity")     # adapters whose model AGI chooses between turns (T25595), one list for all


@dataclass(frozen=True)
class ModelChoices:
    agent: str
    conversation: str
    executable: str
    workspace: str
    selected: str | None
    choices: tuple
    effort: str | None
    efforts: tuple
    pending_model: bool

    @classmethod
    def from_state(cls, agent, state, choices, efforts=(), pending_model=False):
        if state.get("adapter") not in SWITCHABLE or not state.get("workspace"):
            raise ValueError("This session does not offer model selection in AGI.")
        if state.get("status") == "working":
            raise ValueError("Wait for the current turn to finish.")
        return cls(agent, state["conversation"], state["executable"], state["workspace"], state["model"],
                   choices, state.get("effort"), efforts, pending_model)

    @classmethod
    def from_catalog(cls, agent, state, result):
        pending = state["model"] is not None and state["model"] != result.get("current_model")
        return cls.from_state(agent, state, result["models"], () if pending else result["efforts"], pending)

    def choose_effort(self, effort):
        if effort is not None and effort not in self.efforts:
            raise ValueError("Select an effort offered by this model.")
        self._save(self.selected, effort)

    def choose(self, model):
        if model is not None and model not in self.choices:
            raise ValueError("Select a model offered by this session.")
        self._save(model, self.effort if model == self.selected else None)

    def _save(self, model, effort):
        runner = Agent(self.agent)
        with store._file_lock(runner._path("-manager.lock")), store._file_lock(runner._path("-state.lock")):
            current = runner._state()
            if self.from_state(self.agent, current, self.choices, self.efforts, self.pending_model) != self:
                raise ValueError("Session settings changed. Open the model list again.")
            runner._save(dict(current, model=model, effort=effort))


class Agent:
    """One configured identity, its saved conversation, and its watcher."""

    def __init__(self, agent):
        profile = store.agent_profiles().get(agent)
        if profile is None or profile["provider"] != "on-demand":
            raise ValueError(f"{agent} is not a registered on-demand agent")
        self.agent = agent

    def _path(self, suffix):
        return store.bridge_directory() / f"agent-{self.agent}{suffix}"

    def view(self):
        """What a screen may show about this runner, read without creating, locking or writing anything: enabled,
        its last saved status and error, and whether a runner process holds its lock (None when that can't be told)."""
        folder = store.DATA_DIR / "bridge"
        try:
            state = json.loads((folder / f"agent-{self.agent}.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            state = {}
        return dict(enabled=bool(state.get("enabled")), status=state.get("status", "stopped"),
                    error=state.get("error", ""), alive=lock_held(folder / f"agent-{self.agent}-runner.lock"))

    @staticmethod
    def _checked_state(path):
        state = json.loads(path.read_text(encoding="utf-8"))
        for key in ("access", "access_verified"):
            if key in state:
                access_module.check(state[key])
        return state

    def _state(self):
        try:
            return self._checked_state(self._path(".json"))
        except FileNotFoundError:
            return {"enabled": False, "conversation": None, "status": "stopped", "error": ""}

    def _save(self, state):
        store._atomic_json(self._path(".json"), state)

    def status(self):
        state = self._state()
        try:
            with store._file_lock(self._path("-runner.lock"), nonblocking=True):
                running = False
        except BlockingIOError:
            running = True
        if state.get("adapter") == "acp":
            state.update(isolation="provider_managed", permission_requests="cancelled")
        return dict(state, running=running)

    def displayed_model(self):
        """Return a model row only for a session whose model AGI chooses, with a local workspace."""
        path = store.DATA_DIR / "bridge" / f"agent-{self.agent}.json"
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if state.get("adapter") in SWITCHABLE and state.get("workspace"):
            return state.get("model") or "provider default"
        return None

    def displayed_access(self, brief=False):
        """The /who line for its access preset (`brief`: the few words of its one-line row), or None before it has
        a session (a read, never a write)."""
        path = store.DATA_DIR / "bridge" / f"agent-{self.agent}.json"
        try:
            state = self._checked_state(path)
        except FileNotFoundError:
            return None
        if not state.get("adapter"):
            return None
        args = (state.get("access", access_module.DEFAULT), state["adapter"], state.get("executable"),
                state.get("access_verified"), state.get("access_by_adapter", False))
        if brief:
            return access_module.short(*args)
        return access_module.describe(*args, label=state.get("access_label"))

    def models(self, *, apply=None):
        state = self._state()
        query = ModelChoices.from_state(self.agent, state, ())
        if state.get("adapter") == "antigravity":
            # its own list; a choice is saved and used from the next turn, never mid-turn (#25599)
            from agi import antigravity
            return ModelChoices.from_state(self.agent, state, antigravity.models(query.workspace, query.executable))
        if apply is not None and (not apply.pending_model or
                                  ModelChoices.from_state(self.agent, state, apply.choices, (), True) != apply):
            raise ValueError("Session settings changed. Open the model list again.")
        result = acp._run(query.workspace, self.agent, query.executable, 60, conversation=query.conversation,
                          model=query.selected if apply else None, access=state.get("access"))
        return ModelChoices.from_catalog(self.agent, state, result)

    def _diagnose(self, error):
        """Keep the last eight classified failures locally. Never retain provider output."""
        path = self._path("-failures.json")
        with suppress(OSError):
            try:
                entries = json.loads(path.read_bytes())
            except (FileNotFoundError, ValueError):
                entries = []
            if not isinstance(entries, list):
                entries = []
            entry = dict(operation=error.operation, kind=error.kind, exit_status=error.exit_status)
            if error.elapsed is not None:
                entry["elapsed_ms"] = round(error.elapsed * 1000)
            entries.append(entry)
            store._atomic_json(path, entries[-8:])

    def start(self, workspace, conversation, *, adapter, executable=None, model=None,
              timeout=300, access=None, tools=(), prepare_only=False):
        workspace = Path(workspace).resolve(strict=True)
        if not workspace.is_dir():
            raise ValueError("Give an existing agent workspace")
        if adapter not in ADAPTERS:
            raise ValueError("Choose a supported agent adapter")
        if type(timeout) is not int or not 1 <= timeout <= 3600:
            raise ValueError("Agent timeout must be between 1 and 3600 seconds")
        if not isinstance(tools, (list, tuple)) or any(
                not isinstance(tool, str) or not tool.strip() or not tool.isprintable() for tool in tools):
            raise ValueError("Give valid agent tool settings")
        access_preset = access_module.check(access_module.DEFAULT if access is None else access)
        provider = ADAPTERS[adapter]
        if adapter != "antigravity":
            provider.validate_settings(tools)
        executable = provider.resolve_executable(executable)
        conversation = provider.conversation_id(conversation)
        configuration = dict(conversation=conversation, workspace=str(workspace), adapter=adapter,
                             executable=executable, model=model, timeout=timeout, access=access_preset,
                             tools=list(tools))
        with store._file_lock(self._path("-manager.lock")):
            previous = self.status()
            if prepare_only and (previous["running"] or previous["enabled"] or previous["conversation"]):
                raise ValueError("This agent already has a session. Choose a new name or use /who.")
            if previous["running"]:
                if previous["enabled"] and all(previous.get(key) == value for key, value in configuration.items()):
                    return previous
                raise ValueError("Leave the running agent before changing its settings")
            carried = self._carried_access(previous, configuration, explicit=access is not None)
            if adapter == "acp" and all(previous.get(k) == configuration[k]
                                        for k in ("conversation", "workspace", "adapter", "executable", "model")):
                carried["effort"] = previous.get("effort")
            if adapter == "antigravity":
                provider.configure_tools(workspace, self.agent)
            elif adapter == "command-v1":
                provider.configure_tools(workspace, self.agent, executable=executable, timeout=timeout)
            floor = previous["floor"] if "floor" in previous else store.last_id()
            attempted = previous.get("attempted", floor)
            error = ""
            if attempted > max(floor, store.get_ack(self.agent)):
                error = previous["error"] or f"The last agent wake through #{attempted} remains unacknowledged"
            with store._file_lock(self._path("-state.lock")):
                self._save(dict(configuration, **carried, enabled=not prepare_only,
                           floor=floor, attempted=attempted, status="stopped" if prepare_only else "starting", error=error,
                           reported_error=previous.get("reported_error", False)))
            if prepare_only:
                return self.status()
            with self._path(".log").open("ab") as log:
                process = subprocess.Popen(
                    [sys.executable, "-P", "-m", "agi.on_demand", self.agent], cwd=store.CHECKOUT_ROOT,
                    env=dict(os.environ, PYTHONPATH=str(store.CHECKOUT_ROOT), AGI_DATA=str(store.DATA_DIR.absolute()),
                             AGI_RUNNER_AGENT=self.agent), stdin=subprocess.DEVNULL,
                    stdout=log, stderr=log, start_new_session=True,
                )
            threading.Thread(target=process.wait, daemon=True).start()
            return self.status()

    @staticmethod
    def _chosen_access(state):
        """The preset someone chose, or None. A command-v1 runner's saved access is a choice only with the adapter's
        flag: start writes read-only for every runner, and that default isn't one (Codex, #24102)."""
        if state.get("adapter") == "command-v1" and not state.get("access_by_adapter"):
            return None
        return state.get("access")

    def _carried_access(self, previous, configuration, *, explicit):
        """What a (re)start keeps of the access record (Codex, #24094). The same binding keeps its adapter flag and
        its check, after asking the adapter again: a command-v1 adapter that no longer applies the saved preset
        stops the start, never running looser. A different binding inherits nothing; a preset given for it is
        checked with its adapter as a save would be."""
        same = all(previous.get(key) == configuration[key]
                   for key in ("conversation", "workspace", "adapter", "executable"))
        carried = {}
        if same and previous.get("access", access_module.DEFAULT) == configuration["access"]:
            if previous.get("access_verified") == configuration["access"]:
                carried["access_verified"] = configuration["access"]
            if previous.get("access_by_adapter"):
                carried["access_by_adapter"] = True
        wanted = carried.get("access_by_adapter") or (explicit and configuration["adapter"] == "command-v1")
        if configuration["adapter"] == "command-v1" and wanted:
            offered = self._access_options(configuration)
            if configuration["access"] not in offered:
                raise ValueError(f"{self.agent}'s adapter no longer applies {configuration['access']}. "
                                 "Choose its access again before starting it.")
            carried.update(access_by_adapter=True, access_label=offered[configuration["access"]])
        return carried

    @staticmethod
    def _access_options(state):
        if state.get("adapter") != "command-v1":
            return access_module.WORDS
        offer = command_v1.transport_check(state["workspace"], executable=state["executable"])
        labels = offer.get("access_labels", {})
        return {key: access_module.scope(labels.get(key)) for key in offer.get("access", ())}

    # The ordered fields used by secret_run when binding a grant to an agent.
    ACCESS_BASIS = ("conversation", "workspace", "adapter", "executable", "access")

    @classmethod
    def _access_basis(cls, state):
        """Compare local state without querying the launcher or treating its words as evidence."""
        keys = cls.ACCESS_BASIS + ("model", "effort", "access_by_adapter")
        return {key: state.get(key) for key in keys}

    def access_basis(self):
        """The binding and the options shown when someone opens Access."""
        state = self._state()
        return dict(binding=self._access_basis(state), options=self._access_options(state))

    def set_access(self, preset, expected=None):
        """The preset for this agent's next turn, never the running one (T23777): saved between turns under
        the same locks a wake takes, refused while a turn runs, and refused when `expected` (what was on screen)
        no longer matches, as another window may have replaced the session meanwhile (Codex, #24049). A change
        clears an earlier verification."""
        access_module.check(preset)
        with store._file_lock(self._path("-manager.lock")), store._file_lock(self._path("-state.lock")):
            state = self._state()
            if not state.get("adapter"):
                raise ValueError("Set this agent up first: it has no saved session.")
            if state.get("status") == "working":
                raise ValueError("Wait for the current turn to finish.")
            if expected is not None and self._access_basis(state) != expected["binding"]:
                raise ValueError("Its session changed since you looked. Open Access again.")
            if state["adapter"] == "command-v1":
                offered = self._access_options(state)
                if expected is not None and offered != expected["options"]:
                    raise ValueError("Its access options changed. Open Access again.")
                if preset not in offered:
                    raise ValueError(f"{self.agent}'s adapter doesn't apply {preset}"
                                     + (f"; it offers {', '.join(offered)}." if offered else "; it applies no presets."))
            if self._chosen_access(state) != preset:
                state.pop("access_verified", None)
            state["access"] = preset
            if state["adapter"] == "command-v1":
                state.update(access_by_adapter=True, access_label=offered[preset])
            self._save(state)
        by_adapter = state.get("access_by_adapter", False)
        return dict(access=preset, enforced=access_module.enforced(state["adapter"], state.get("executable"), by_adapter),
                    describe=access_module.describe(preset, state["adapter"], state.get("executable"),
                                                    state.get("access_verified"), by_adapter, state.get("access_label")))

    def check_access(self, preset=None):
        """T23777.3: one opt-in check turn, outside its conversation, of the saved preset or of `preset` before it
        is granted (Codex, #24059). Only a check of the saved preset records access_verified, and only if the
        session and preset are still what was checked."""
        from agi import access_check
        state = self._state()
        basis = self._access_basis(state)
        if state.get("status") == "working":
            raise ValueError("Wait for the current turn to finish.")
        chosen = self._chosen_access(state)
        if chosen is None and preset is None and state.get("adapter") == "command-v1":
            raise ValueError("No saved access level, so there is nothing to check. Include a level to try it.")
        trial = preset is not None and preset != chosen
        result = access_check.run(self.agent, dict(state, access=preset) if trial else state)
        result["recorded"] = False
        if not trial:
            with store._file_lock(self._path("-manager.lock")), store._file_lock(self._path("-state.lock")):
                current = self._state()
                if self._access_basis(current) != basis:
                    raise ValueError("Its session or preset changed during the check. Run it again.")
                kept = {key: value for key, value in current.items() if key != "access_verified"}
                # a check that doesn't verify takes back an earlier "checked" (Codex, #24064)
                self._save(dict(kept, access_verified=result["preset"]) if result["verified"] else kept)
                result["recorded"] = result["verified"]
        return result

    def resume(self):
        state = self.status()
        if state["conversation"] is None:
            raise ValueError("Configure this agent with an existing conversation first")
        if "workspace" not in state:
            raise ValueError("Use agi agent start to reconnect this recovered binding from a local workspace.")
        return self.start(state["workspace"], state["conversation"], adapter=state["adapter"],
                          executable=state["executable"], model=state["model"], timeout=state["timeout"],
                          access=self._chosen_access(state), tools=state["tools"])

    def stop(self):
        with store._file_lock(self._path("-manager.lock")):
            with store._file_lock(self._path("-state.lock")):
                self._save(dict(self._state(), enabled=False, status="stopped"))
            membership.leave(self.agent)
        return self.status()

    def _test_state(self, state):
        test = state.get("delivery_test")
        if not test:
            return {"state": "idle"}
        if (not state["enabled"] or state["conversation"] != test["session"]
                or not membership.can_deliver(self.agent, test["session"], revision=test["revision"])):
            return dict(test, state="cancelled")
        if test["state"] in ("queued", "sent") and time.time() >= test["expires_at"]:
            return dict(test, state="expired")
        return test

    def delivery_status(self):
        try:
            path = store.DATA_DIR / "bridge" / f"agent-{self.agent}.json"
            return self._test_state(json.loads(path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return {"state": "idle"}

    def request_test(self, expected=None):
        """One neutral marker. Only this runner's exact selection and marker can schedule the test."""
        with store._locked(exclusive=True), store._file_lock(self._path("-state.lock")):
            current = membership.status(self.agent)
            state = self._state()
            if expected is not None and current["revision"] != expected:
                raise ValueError("The selected session changed. Check /who again.")
            if (not current["joined"] or not current["reachable"] or not state["enabled"]
                    or current["session"] != state["conversation"]):
                raise ValueError(f"Join {self.agent} before testing delivery.")
            if current["delivery_paused"] or store._projection(store._guard_state)[0]["blocked"]:
                raise ValueError("Delivery is paused or posting is blocked. Try again after it resumes.")
            if not state.get("can_test_delivery"):
                raise ValueError(f"Restart {self.agent}'s runner to enable delivery tests.")
            if self._test_state(state)["state"] in ("queued", "sent"):
                raise ValueError("A delivery test is already pending.")
            if state["status"] != "listening":
                raise ValueError(f"Wait for {self.agent} to be listening before testing delivery.")
            marker = store._write_record("system", f"Delivery test for {self.agent}. Acknowledge when handled. "
                                         "No reply needed.", "msg", store._records())
            test = dict(state="queued", through=marker["id"], session=current["session"],
                        revision=current["revision"], expires_at=time.time() + 60)
            self._save(dict(state, delivery_test=test))
            return test

    def _claim_wake(self):
        """Record the wake before launching a model. A failed wake needs new input or an explicit retry."""
        state = self._state()
        delivery = membership.delivery_settings(self.agent)
        if not state["enabled"] or delivery["delivery_paused"]:
            return None
        after = max(state["floor"], store.get_ack(self.agent))
        test = self._test_state(state)
        target = test["through"] if test["state"] == "queued" else None
        incoming = [message for message in store.read_messages(after)
                    if message["id"] == target or wakes(self.agent, message, all_user_messages=delivery["all_user_messages"])]
        if not incoming:
            return None
        through = incoming[-1]["id"]
        with store._locked(exclusive=True), store._file_lock(self._path("-state.lock")):
            current = self._state()
            if (not current["enabled"] or current["conversation"] != state["conversation"]
                    or not membership.can_deliver(self.agent, current["conversation"])
                    or membership.delivery_settings(self.agent) != delivery
                    or through <= current["attempted"] or max(current["floor"], store._ack(self.agent)) != after
                    or store._projection(store._guard_state)[0]["blocked"]):
                return None
            # A request can arrive between reading the runner and reading the inbox.
            # Recompute the batch before advancing past its marker.
            if self._test_state(current) != test:
                return None
            if target is not None and after < target <= through:
                # the first send sets the deadline; a busy retry keeps it, so a test can't stay pending (Codex, #24347)
                deadline = test.get("sent_deadline") or time.time() + current["timeout"] + 35
                current["delivery_test"] = dict(test, state="sent", expires_at=deadline, sent_deadline=deadline)
            self._save(dict(current, attempted=through, status="working", error=""))
        return current, after, through, incoming[0]["id"]

    def _finish(self, status_, error="", *, recovered=False, requeue=False, **changes):
        with store._locked(exclusive=True), store._file_lock(self._path("-state.lock")):
            state = self._state()
            if not state["enabled"]:
                return
            test = self._test_state(state)
            if test["state"] == "sent":
                if recovered and store._ack(self.agent) >= test["through"]:
                    state["delivery_test"] = dict(test, state="confirmed", confirmed_at=time.time())
                elif requeue:        # busy: no model started, so the test waits for the next try, same expiry
                    state["delivery_test"] = dict(test, state="queued")
                elif status_ in ("error", "listening"):
                    state["delivery_test"] = dict(test, state="failed")
            previously_reported = state.get("reported_error", False)
            if status_ == "error" and not previously_reported:
                # The underlying provider output stays private. Publish only one transition while it is failing.
                label = store.agent_profiles()[self.agent]["label"]
                detail = " ".join(error.split())[:260]
                store._write_record("system", f"{label} could not finish its turn: {detail}",
                                    "system", store._records())
                changes["reported_error"] = True
            elif recovered and previously_reported:
                label = store.agent_profiles()[self.agent]["label"]
                store._write_record("system", f"{label} resumed the saved conversation and handled its wake.",
                                    "system", store._records())
                changes["reported_error"] = False
            self._save(dict(state, status=status_, error=error, **changes))

    def retry(self):
        after = store.get_ack(self.agent)
        with store._file_lock(self._path("-state.lock")):
            state = self._state()
            if state["enabled"] and state["status"] == "error":
                self._save(dict(state, attempted=max(after, state["floor"]), status="listening", error=""))
        return self.status()

    BUSY_WAITS = (15, 30, 60, 120)      # seconds before trying a busy wake again: longer each time, never a tight loop

    def _back_off(self, seconds):
        """Wait out a busy adapter, ending early only when the runner is switched off or changed. New messages
        don't end it: they join the same wake when it's tried again."""
        deadline = time.monotonic() + seconds
        state = self._state()
        if not state["enabled"] or not membership.can_deliver(self.agent, state["conversation"]):
            return                          # already off or detached: nothing to wait for (Codex, #24334)
        while (remaining := deadline - time.monotonic()) > 0 and self._state() == state:
            store.wait_for_change(store.last_id(), timeout=remaining, wake_when=lambda: self._state() != state)

    HEARTBEAT_S = 30

    @contextmanager
    def _still_working(self, conversation, quiet):
        """Renew the agent's working presence and its membership lease while a turn runs: a turn may now run as long
        as it shows progress (#26334), and both leases were sized for one turn of at most `quiet` seconds, so a long
        one would have looked gone mid-work. Stops the moment the turn ends, however it ends."""
        done, writing = threading.Event(), threading.Lock()

        def renew():
            while not done.wait(self.HEARTBEAT_S):
                with writing:               # the end of the turn waits for this write, then no other starts
                    if done.is_set():       # (Codex, #26360): never "working" again after the turn cleared it
                        return
                    with suppress(OSError, ValueError):
                        if not membership.can_deliver(self.agent, conversation):
                            return          # replaced or detached: an old turn never marks a new session
                        store.set_presence(self.agent, "working", ttl=quiet + 35)
                        membership.observe(self.agent, conversation, ttl=quiet + 50)
        beat = threading.Thread(target=renew, name=f"agi-{self.agent}-working", daemon=True)
        beat.start()
        try:
            yield
        finally:
            with writing:
                done.set()

    def watch(self, *, listener=None, refresh_revision=None):
        path = self._path("-runner.lock")
        with (listener.acquire(path) if listener else store._file_lock(path, nonblocking=True)):
            state = self._state()
            if not state["enabled"]:
                return
            conversation = state["conversation"]
            if refresh_revision is not None:
                # A replacement may continue its selected session, never select one itself.
                if not membership.can_deliver(self.agent, conversation, revision=refresh_revision):
                    return
            else:
                membership.observe(self.agent, conversation, ttl=state["timeout"] + 50)
                selected = membership.request_join(self.agent, conversation, workspace=state["workspace"])
                if selected["pending"] == conversation:
                    membership.resume(self.agent, conversation)
                self._finish("error" if state["error"] else "listening", state["error"], can_test_delivery=True)
            busy = 0                            # busy answers in a row (T24319)
            try:
                while (state := self._state())["enabled"] and membership.can_deliver(self.agent, conversation):
                    membership.observe(self.agent, conversation, ttl=state["timeout"] + 50)
                    latest = store.last_id()
                    delivery = membership.delivery_settings(self.agent)
                    with suppress(OSError, ValueError):
                        schedules.dispatch()        # a room with only runners still keeps its schedules (T23684)
                    wake = self._claim_wake()
                    if wake is None:
                        if listener and not busy:
                            listener.refresh(store.bridge_directory(), self._state, conversation,
                                             prefix=f"agent-{self.agent}-")
                        store.wait_for_change(latest, timeout=20, wake_when=lambda: (
                            self._state() != state or membership.delivery_settings(self.agent) != delivery))
                        continue
                    settings, after, through, first = wake
                    if membership.delivery_paused(self.agent):
                        self._finish("listening", attempted=after)
                        continue
                    with suppress(OSError):
                        store.set_presence(self.agent, "working", ttl=settings["timeout"] + 35)
                        store.woke(self.agent, through, first_id=first, queued_at=time.time())
                    try:
                        keep_going = lambda: (self._state()["enabled"]           # a turn with no fixed end stops
                                              and membership.can_deliver(self.agent, conversation))   # at once
                        if settings["adapter"] == "command-v1":     # its adapter applies a preset it named (T23777.2)
                            extra = {"agent": self.agent, "keep_going": keep_going}
                            if settings.get("access_by_adapter"):
                                extra["access"] = settings.get("access", access_module.DEFAULT)
                        elif settings["adapter"] in ("antigravity", "acp"):
                            extra = {"access": settings.get("access", access_module.DEFAULT)}
                            if settings["adapter"] == "acp":
                                extra["effort"] = settings.get("effort")
                                extra["keep_going"] = keep_going
                        else:
                            extra = {}
                        with self._still_working(conversation, settings["timeout"]):
                            ADAPTERS[settings["adapter"]].run_turn(
                                settings["workspace"], conversation, turn_prompt(self.agent, after, through),
                                executable=settings["executable"], model=settings["model"],
                                timeout=settings["timeout"], tools=settings["tools"], **extra,
                            )
                        if store.get_ack(self.agent) < through:
                            raise OSError(f"{self.agent} ended before acknowledging message #{through}")
                    except Exception as error:
                        if isinstance(error, ProviderError):
                            self._diagnose(error)
                        if isinstance(error, ProviderError) and error.kind == "busy":
                            # the adapter is waiting for another job on this machine (T24319): the same messages
                            # stay unread and are tried again later, without an error on screen
                            self._finish("listening", requeue=True, attempted=after)
                            store.clear_presence(self.agent)
                            self._back_off(self.BUSY_WAITS[min(busy, len(self.BUSY_WAITS) - 1)])
                            busy += 1
                            continue
                        busy = 0
                        if membership.delivery_paused(self.agent):
                            self._finish("listening", attempted=after)
                        elif isinstance(error, (OSError, ValueError)):
                            detail = (f"Reasoning effort unavailable. Open /model {self.agent} and change or clear it."
                                      if isinstance(error, ProviderError) and error.kind == "effort_unavailable"
                                      else str(error))
                            self._finish("error", detail)
                        else:
                            traceback.print_exc()
                            self._finish("error", f"Agent wake raised {type(error).__name__}. See the watcher log.")
                    else:
                        busy = 0
                        self._finish("listening", recovered=True)
                    finally:
                        store.clear_presence(self.agent)
            finally:
                store.clear_presence(self.agent)


def login_start():
    """Start enabled on-demand agents. One failed provider must not stop the rest."""
    results = {}
    for agent, profile in store.agent_profiles().items():
        if profile["provider"] != "on-demand":
            continue
        runner = Agent(agent)
        try:
            if runner._state()["enabled"]:
                results[agent] = runner.resume()
        except (OSError, ValueError) as error:
            with suppress(OSError, ValueError):
                runner._finish("error", str(error))
            results[agent] = {"status": "error", "error": str(error)}
    return results


if __name__ == "__main__":
    from agi.runtime import Listener
    Agent(sys.argv[1]).watch(listener=Listener("runner", sys.argv[1], *sys.argv[3:]),
                                   refresh_revision=sys.argv[2] if len(sys.argv) > 2 else None)
