"""Explicit ACP v1 stdio sessions. Replayed messages and model output never become chat posts."""

from contextlib import nullcontext
import hashlib
import json
import os
import time
from pathlib import Path

from agi import access as access_module
from agi import connect, store
from agi.agent_command import conversation_id, find_executable, provider_command
from agi.provider_stdio import ProviderError, channel


def resolve_executable(executable):
    return find_executable(executable or "opencode")


def validate_settings(tools):
    if tools:
        raise ValueError("ACP manages its own sandbox and tools. Omit AGI sandbox and tool settings.")


def _error(method, error):
    if not isinstance(error, dict) or type(error.get("code")) is not int:
        return ProviderError("invalid_response")
    code = error["code"]
    if code == -32000:
        return ProviderError("signed_out")
    if code == -32002 and method == "session/load":
        return ProviderError("missing_session")
    if code == -32601:
        return ProviderError("unsupported")
    data = error.get("data")
    if isinstance(data, dict) and data.get("type") == "quota":
        return ProviderError("quota")
    return ProviderError("failed")


def _rows(data):
    if isinstance(data, list):
        yield from (row for row in data if isinstance(row, dict))


def _valid(value):
    return isinstance(value, str) and value.strip() and len(value) <= 256 and value.isprintable()


def _choices(option):
    values = {}
    for group in _rows(option.get("options")):
        for entry in _rows(group.get("options", [group])):
            if _valid(value := entry.get("value")):
                values[value] = None
    return tuple(values)


def _option(result, category):
    """ACP categories describe placement. Only the advertised ID addresses a control."""
    rows = list(_rows(result.get("configOptions")))
    for option in rows:
        key = option.get("id")
        if not _valid(key) or option.get("type", "select") != "select":
            continue
        if option.get("category", key) == category and sum(row.get("id") == key for row in rows) == 1:
            return option
    return {}


def model_ids(result):
    return _choices(_option(result, "model"))


TOOL_QUIET = 30 * 60        # a tool still running may be silent this long, e.g. a long test run (Codex, #26347)
# the session updates that show a turn is moving: its words, its thinking, its plan and its tools
PROGRESS = {"agent_message_chunk", "agent_thought_chunk", "plan", "tool_call", "tool_call_update"}


class Client:
    def __init__(self, io):
        self.io = io
        self.sequence = 0
        self.session = None

    def request(self, method, **params):
        self.io.operation = method
        self.sequence += 1
        self.io.send(dict(jsonrpc="2.0", id=self.sequence, method=method, params=params))
        while True:
            frame = self.io.receive()
            if frame.get("jsonrpc") != "2.0":
                raise ProviderError("invalid_response")
            if "method" in frame:
                self.incoming(frame)
                continue
            if type(frame.get("id")) is not int or frame["id"] != self.sequence:
                raise ProviderError("wrong_request")
            self._heard()                    # the answer to this request: progress
            if "error" in frame and "result" not in frame:
                raise _error(method, frame["error"])
            if "error" in frame or not isinstance(frame.get("result"), dict):
                raise ProviderError("invalid_response")
            return frame["result"]

    def incoming(self, frame):
        method = frame["method"]
        params = frame.get("params", {})
        if not isinstance(method, str) or not isinstance(params, dict) or "result" in frame or "error" in frame:
            raise ProviderError("invalid_response")
        if method in ("session/update", "session/request_permission"):
            if not self.session or params.get("sessionId") != self.session:
                raise ProviderError("wrong_session")
            self._note_tool(method, params)
            update = params.get("update") if isinstance(params.get("update"), dict) else {}
            if method == "session/update" and update.get("sessionUpdate") in PROGRESS and update != getattr(
                    self, "last_update", None):
                self.last_update = update
                self._heard()                # validated progress in this session; a repeat moves nothing
        if "id" not in frame:
            return
        response = dict(jsonrpc="2.0", id=frame["id"])
        if method == "session/request_permission":
            response["result"] = {"outcome": {"outcome": "cancelled"}}
        else:
            response["error"] = {"code": -32601, "message": "Method not found"}
        self.io.send(response)

    def _note_tool(self, method, params):
        """Tool calls as the provider reports them, kept for the access check (T23777.3): kind, status and the paths
        it touched; a permission request is a call this client cancels."""
        events = getattr(self, "tool_events", None)
        if method == "session/request_permission":
            if events is None:
                return
            call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
            # this client cancels every permission request: an explicit denial of that call
            events.append(dict(kind=call.get("kind"), status="cancelled", paths=_paths(call), id=call.get("toolCallId"),
                               text=_text(call), denied=True))
            return
        update = params.get("update") if isinstance(params.get("update"), dict) else {}
        if update.get("sessionUpdate") in ("tool_call", "tool_call_update"):
            self._track_tool(update)
        if update.get("sessionUpdate") in ("tool_call", "tool_call_update") and events is not None:
            events.append(dict(kind=update.get("kind"), status=update.get("status"), paths=_paths(update),
                               id=update.get("toolCallId"), text=_text(update), denied=False))

    def _heard(self):
        heard = getattr(self.io, "heard", None)
        if heard is not None:
            heard()

    def _track_tool(self, update):
        """Which tool calls are still running, so the channel allows a running tool its longer quiet stretch."""
        running = self.__dict__.setdefault("running_tools", set())
        call = update.get("toolCallId")
        if not isinstance(call, str):
            return
        if update.get("status") in ("completed", "failed", "cancelled"):
            running.discard(call)
        else:
            running.add(call)
        self.io.tools_open = bool(running)

    def open(self, cwd, servers, conversation):
        result = self.request("initialize", protocolVersion=1, clientCapabilities={})
        caps = result.get("agentCapabilities")
        if (type(result.get("protocolVersion")) is not int or result["protocolVersion"] != 1
                or not isinstance(caps, dict) or caps.get("loadSession") is not True):
            raise ProviderError("unsupported")
        params = dict(cwd=cwd, mcpServers=servers)
        if conversation is None:
            result = self.request("session/new", **params)
            self.session = conversation_id(result.get("sessionId"))
        else:
            self.session = conversation_id(conversation)
            result = self.request("session/load", sessionId=self.session, **params)
            if result.get("sessionId", self.session) != self.session:
                raise ProviderError("wrong_session")
        self.configuration = result
        return result

    def select_model(self, model):
        option = _option(self.configuration, "model")
        key = option.get("id", "model")
        result = self.request("session/set_config_option", sessionId=self.session, configId=key, value=model)
        confirmed = _option(result, "model")
        if confirmed.get("id") != key or confirmed.get("currentValue") != model:
            raise ProviderError("model_unavailable")
        self.configuration = result

    def prompt(self, text, model, effort=None):
        if model is not None:
            self.select_model(model)
        if effort is not None:
            option = _option(self.configuration, "thought_level")
            if effort not in _choices(option):
                raise ProviderError("effort_unavailable")
            current = _option(self.configuration, "model").get("currentValue")
            result = self.request("session/set_config_option", sessionId=self.session,
                                  configId=option["id"], value=effort)
            confirmed = _option(result, "thought_level")
            if (confirmed.get("id") != option["id"] or confirmed.get("currentValue") != effort
                    or _option(result, "model").get("currentValue") != current):
                raise ProviderError("effort_unavailable")
        result = self.request("session/prompt", sessionId=self.session, prompt=[dict(type="text", text=text)])
        if result.get("sessionId", self.session) != self.session:
            raise ProviderError("wrong_session")
        if result.get("stopReason") != "end_turn":
            raise ProviderError("incomplete")


def _text(update):
    """The words a tool update carries (its content and raw output), for telling a denial from an error."""
    parts = []
    for item in update.get("content") or ():
        inner = item.get("content") if isinstance(item, dict) else None
        if isinstance(inner, dict) and isinstance(inner.get("text"), str):
            parts.append(inner["text"])
    for key in ("rawInput", "rawOutput"):         # the command it ran, and what came back
        raw = update.get(key)
        if isinstance(raw, (str, dict)):
            parts.append(raw if isinstance(raw, str) else json.dumps(raw))
    return " ".join(parts)[:2000]


def _paths(call):
    found = []
    for place in call.get("locations") or ():
        if isinstance(place, dict) and isinstance(place.get("path"), str):
            found.append(place["path"])
    return found


def trial(workspace, executable, timeout, prompt, *, access=None, model=None, effort=None):
    """One turn in a new session with no chat tools at all, for the access check: returns the provider's own tool
    events. Nothing is loaded or saved in any conversation of the room."""
    resolved = resolve_executable(executable)
    argv = provider_command([resolved, "acp"])     # `opencode acp` refuses --standalone: it serves in-process
    env = access_module.acp_environment(access or access_module.DEFAULT, resolved)
    with channel(argv, str(Path(workspace).resolve(strict=True)), timeout, env=env) as io:
        client = Client(io)
        client.tool_events = []
        client.open(str(Path(workspace).resolve(strict=True)), [], None)
        client.prompt(prompt, model, effort)
        return client.tool_events


def _session_lock(conversation, *, query, timeout=60):
    """Serialize loads across this room, including a turn arriving during a catalog query."""
    if conversation is None:
        return nullcontext()
    key = hashlib.sha256(conversation.encode()).hexdigest()
    path = store.bridge_directory() / f"acp-{key}.lock"
    started = time.monotonic()
    while True:
        try:
            return store._file_lock(path, nonblocking=True)
        except BlockingIOError:
            if query:
                raise ValueError("Session in use. Try the model list again after the turn finishes.") from None
            elapsed = time.monotonic() - started
            if elapsed >= timeout:
                raise ProviderError("timeout", operation="session/lock", elapsed=elapsed) from None
            time.sleep(min(0.1, timeout - elapsed))


def _run(workspace, agent, executable, timeout, *, conversation=None, prompt=None, model=None, effort=None, access=None,
         keep_going=None):
    if store.agent_profiles().get(agent, {}).get("provider") != "on-demand":
        raise ValueError("ACP needs a registered on-demand agent")
    cwd = str(Path(workspace).resolve(strict=True))
    server = dict(name="agi", command=str(connect.stable_root() / "bin" / "agi-mcp"),
                  args=["--as", agent], env=[dict(name="AGI_DATA", value=str(store.DATA_DIR.absolute()))])
    resolved = resolve_executable(executable)
    # `opencode acp` runs its own server in this process, so its inline permissions apply directly; it refuses
    # --standalone, which only the commands that would use the shared background service take (Codex, #24145)
    # permissions a preset sets (T23777): its own private server, inside the memory scope, honours them
    argv = provider_command([resolved, "acp"])     # `opencode acp` refuses --standalone: it serves in-process
    env = access_module.acp_environment(access or access_module.DEFAULT, resolved)   # T23777: OpenCode's permissions
    # a turn runs as long as it shows progress and only silence ends it (#26334): `timeout` is how long it may be
    # quiet, a running tool may be quiet for TOOL_QUIET; catalog and session calls keep one deadline
    quiet = dict(quiet=timeout, tool_quiet=max(timeout, TOOL_QUIET), keep_going=keep_going) if prompt is not None else {}
    with _session_lock(conversation, query=prompt is None, timeout=timeout), \
            channel(argv, cwd, timeout, env=env, **quiet) as io:
        client = Client(io)
        opened = client.open(cwd, [server], conversation)
        if prompt is not None:
            client.prompt(prompt, model, effort)
        receipt = dict(conversation_id=client.session, status="SUCCESS")
        if prompt is None:
            if model is not None:
                client.select_model(model)
                opened = client.configuration
            receipt["models"] = model_ids(opened)
            receipt["current_model"] = _option(opened, "model").get("currentValue")
            receipt["efforts"] = _choices(_option(opened, "thought_level"))
        return receipt


def new_session(workspace, agent, *, executable=None, timeout=60):
    return _run(workspace, agent, executable, timeout)


def run_turn(workspace, conversation, prompt, *, executable, model=None, effort=None, timeout=300, access=None, tools=(),
             keep_going=None):
    validate_settings(tools)
    return _run(workspace, os.environ.get("AGI_RUNNER_AGENT"), executable, timeout,
                conversation=conversation_id(conversation), prompt=prompt, model=model, effort=effort, access=access,
                keep_going=keep_going)
