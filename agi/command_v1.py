"""Versioned JSON operations for an explicitly selected agent executable."""

import os
import subprocess
import time
import uuid

from agi import access as access_module
from agi import connect, store
from agi.agent_command import conversation_id, find_executable, provider_command
from agi.provider_stdio import ProviderError, channel


VERSION = 1
TOOL_QUIET = 30 * 60        # as for ACP: a tool its adapter says is running may be silent this long
PROVIDER_ERRORS = ("signed_out", "quota", "missing_session", "unsupported", "busy", "timeout")


def resolve_executable(executable):
    if isinstance(executable, os.PathLike):
        executable = os.fspath(executable)
    if not isinstance(executable, str) or not executable.strip():
        raise ValueError("The command-v1 adapter requires --executable")
    try:
        return find_executable(executable)
    except (OSError, ValueError):
        raise ProviderError("unavailable") from None


def validate_settings(tools):
    if tools:
        raise ValueError("The command-v1 adapter manages its own sandbox and tools. Omit AGI sandbox and tool settings.")


def _mcp_server(agent):
    if not isinstance(agent, str) or store.agent_profiles().get(agent, {}).get("provider") != "on-demand":
        raise ValueError("Command-v1 needs a registered on-demand agent")
    return {
        "name": "agi",
        "command": str(connect.stable_root() / "bin" / "agi-mcp"),
        "args": ["--as", agent],
        "env": {"AGI_DATA": str(store.DATA_DIR.absolute())},
    }


def _wait_for_exit(io):
    try:
        status = io.process.wait(timeout=max(0, io.deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        raise ProviderError("timeout") from None
    if status:
        raise ProviderError("exit")


def _progress(frame, request):
    """A progress line before a turn's receipt: the request's own version and id and nothing else but
    `progress`, an object that may say whether a tool is still running. Anything else stays an error."""
    if request["verb"] != "turn" or frame.keys() != {"version", "id", "progress"}:
        return False
    progress = frame["progress"]
    if (frame["version"] != VERSION or frame["id"] != request["id"] or not isinstance(progress, dict)
            or not progress.keys() <= {"tool_running"}
            or ("tool_running" in progress and type(progress["tool_running"]) is not bool)):
        raise ProviderError("invalid_response")
    return True


def _exchange(io, request):
    sent = True
    try:
        io.send(request)
    except BrokenPipeError:
        sent = False
    io.process.stdin.close()

    receipt = None
    while True:
        try:
            frame = io.receive()
        except ProviderError as error:
            if error.kind != "disconnected":
                raise
            break
        if receipt is None and _progress(frame, request):
            # the adapter showed the turn is moving (#26334): its deadline measures silence from here
            io.tools_open = frame["progress"].get("tool_running", io.tools_open)
            io.heard()
            continue
        if receipt is not None:
            raise ProviderError("invalid_response")
        receipt = frame

    _wait_for_exit(io)
    if io.buffer:  # EOF with an unterminated line.
        raise ProviderError("invalid_response")
    if not sent or receipt is None:
        raise ProviderError("disconnected")
    return receipt


def _request(cwd, executable, timeout, verb, result_fields=(), *, quiet=None, keep_going=None, **params):
    executable = resolve_executable(executable)
    request = dict(version=VERSION, id=uuid.uuid4().hex, verb=verb, params=params)
    # a turn measures silence once its adapter reports progress; one that never does keeps the single deadline,
    # since nothing moves it
    limits = dict(quiet=quiet, tool_quiet=max(quiet, TOOL_QUIET), keep_going=keep_going) if quiet else {}
    try:
        with channel(provider_command([executable]), cwd, timeout, **limits) as io:
            io.operation = verb
            return _validate(_exchange(io, request), request, result_fields)
    except ProviderError:
        raise
    except UnicodeEncodeError:
        raise ProviderError("invalid_request") from None
    except OSError:
        raise ProviderError("unavailable") from None


def _validate(frame, request, result_fields):
    version = frame.get("version")
    if type(version) is not int:
        raise ProviderError("invalid_response")
    if version != VERSION:
        raise ProviderError("unsupported")
    if frame.get("id") != request["id"]:
        raise ProviderError("wrong_request")
    if frame.keys() == {"version", "id", "error"}:
        error = frame["error"]
        if isinstance(error, dict) and error.keys() == {"kind"} and error["kind"] in PROVIDER_ERRORS:
            raise ProviderError(error["kind"])
    elif frame.keys() == {"version", "id", "result"}:
        result = frame["result"]
        # presets it supports (T23777.2), and whether it runs access trials (T23777.3, Codex #24184)
        optional = {"access", "access_labels", "access_trial"} if request["verb"] == "transport_check" else set()
        if isinstance(result, dict) and set(result_fields) <= result.keys() <= set(result_fields) | optional:
            if "access" in result and request["verb"] == "transport_check" and (
                    not isinstance(result["access"], list)
                    or any(value not in access_module.PRESETS for value in result["access"])
                    or len(set(result["access"])) != len(result["access"])):
                raise ProviderError("invalid_response")
            if "access_labels" in result:
                labels = result["access_labels"]
                if not isinstance(labels, dict) or any(
                        key not in result.get("access", ()) or not access_module.valid_label(value)
                        for key, value in labels.items()):
                    raise ProviderError("invalid_response")
            if "access_trial" in result and result["access_trial"] is not True:
                raise ProviderError("invalid_response")
            if request["verb"] == "access_trial" and not _valid_events(result.get("events")):
                raise ProviderError("invalid_response")
            if request["verb"] == "turn":
                if _reported_conversation(result["conversation_id"]) != request["params"]["conversation_id"]:
                    raise ProviderError("wrong_session")
                if result["status"] != "SUCCESS":
                    raise ProviderError("invalid_response")
                # a preset sent must come back as the one applied, or the turn doesn't count (Codex, #24046)
                if "access" in request["params"] and result.get("access") != request["params"]["access"]:
                    raise ProviderError("invalid_response")
            return result
    raise ProviderError("invalid_response")


def _reported_conversation(value):
    try:
        return conversation_id(value)
    except ValueError:
        raise ProviderError("invalid_response") from None


def transport_check(workspace, *, executable, timeout=15):
    return _request(workspace, executable, timeout, "transport_check")


TRIAL_KINDS = ("edit", "execute", "read", "other")


def _valid_events(events):
    """The adapter's evidence for operations it actually attempted: kind, status, exact paths, its words, and
    whether it was refused by policy. access_check alone turns them into a verdict."""
    if not isinstance(events, list) or len(events) > 50:
        return False
    ids = [event.get("id") if isinstance(event, dict) else None for event in events]
    if any(not isinstance(key, str) or not key.strip() for key in ids):     # strings first: a list or object as
        return False                                                         # an ID can't reach set() (#24210)
    if len(set(ids)) != len(ids):           # complete records: one per attempt, never merged (Codex, #24192)
        return False
    for event in events:
        if (not isinstance(event, dict) or set(event) != {"id", "kind", "status", "paths", "text", "denied"}
                or not isinstance(event["id"], str) or not event["id"].strip() or event["kind"] not in TRIAL_KINDS
                or not isinstance(event["status"], str) or type(event["denied"]) is not bool
                or not isinstance(event["text"], str) or len(event["text"]) > 2000
                or not isinstance(event["paths"], list) or len(event["paths"]) > 10
                or any(not isinstance(path, str) or not path.startswith("/") for path in event["paths"])):
            return False
    return True


def access_trial(workspace, prompt, *, executable, agent, model, access, timeout=300):
    """One trial turn for the access check (T23777.3): the adapter starts a fresh session with no room tools, works
    only in `workspace`, applies `access`, and returns evidence for operations it attempted."""
    result = _request(workspace, executable, timeout, "access_trial", ("status", "events"),
                      workspace=str(workspace), prompt=prompt, agent=agent, model=model,
                      access=access_module.check(access))
    if result["status"] != "SUCCESS":
        raise ProviderError("invalid_response")
    return result["events"]


def configure_tools(workspace, agent, *, executable, timeout=15):
    return _request(workspace, executable, timeout, "configure_tools", mcp_server=_mcp_server(agent))


def new_session(workspace, agent, *, executable, timeout=60):
    result = _request(workspace, executable, timeout, "new_session", ("conversation_id",),
                      mcp_server=_mcp_server(agent))
    _reported_conversation(result["conversation_id"])
    return result


def list_sessions(workspace, *, executable, timeout=15):
    result = _request(workspace, executable, timeout, "list_sessions", ("conversation_ids",))
    if not isinstance(result["conversation_ids"], list):
        raise ProviderError("invalid_response")
    conversations = [_reported_conversation(value) for value in result["conversation_ids"]]
    if len(conversations) != len(set(conversations)):
        raise ProviderError("invalid_response")
    return result


def run_turn(workspace, conversation, prompt, *, executable, agent, model=None, timeout=300, tools=(), access=None,
             keep_going=None):
    """One turn. `access` is sent only for a runner whose adapter said it applies presets, and the receipt must
    name the preset it applied (T23777.2); without it the request is exactly as before."""
    validate_settings(tools)
    conversation = conversation_id(conversation)
    if not isinstance(prompt, str) or (model is not None and not isinstance(model, str)):
        raise ValueError("Give valid command-v1 prompt and model settings")
    extra = {} if access is None else {"access": access_module.check(access)}
    return _request(workspace, executable, timeout, "turn", ("conversation_id", "status", *extra),
                    quiet=timeout, keep_going=keep_going,
                    conversation_id=conversation, prompt=prompt, model=model, mcp_server=_mcp_server(agent), **extra)
