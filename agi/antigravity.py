"""Resume an existing conversation through the Antigravity CLI."""

import json
import subprocess
import uuid
import time

from agi.provider_stdio import ProviderError

from agi import access as access_module
from agi import connect, agent_command, store


def conversation_id(value):
    try:
        canonical = str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError) as error:
        raise ValueError("An existing Antigravity conversation UUID is required") from error
    if value != canonical:
        raise ValueError("Use the canonical lowercase Antigravity conversation UUID")
    return canonical


def _check_saved_conversation(executable, workspace, conversation):
    started = time.monotonic()
    try:
        listing = subprocess.run(
            agent_command.provider_command([executable, "conversations", "list", "--limit", "0"]),
            cwd=workspace, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=45,     # a fresh memory scope alone took 3.6 s here; under
        )                                                   # load the listing passed 15 s and failed a wake (#24147)
    except subprocess.TimeoutExpired as error:
        raise ProviderError("timeout", operation="conversations/list", elapsed=time.monotonic() - started) from error
    if listing.returncode:
        raise OSError("Antigravity could not list its saved conversations")
    if not any(line.split(maxsplit=1)[0] == conversation for line in listing.stdout.splitlines() if line.strip()):
        raise OSError("The configured Antigravity conversation is missing. Select an existing conversation to rejoin.")


def models(workspace, executable):
    """The models `agy models` offers, by id, in its order (T25595: /model for an Antigravity agent). Each turn passes
    the saved one with --model, so a choice takes effect on the next turn with no restart."""
    started = time.monotonic()
    try:
        listing = subprocess.run(agent_command.provider_command([executable, "models"]), cwd=workspace,
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=45)
    except subprocess.TimeoutExpired as error:
        raise ProviderError("timeout", operation="models", elapsed=time.monotonic() - started) from error
    if listing.returncode:
        raise OSError("Antigravity could not list its models")
    found = tuple(line.split("\t", 1)[0].strip() for line in listing.stdout.splitlines() if "\t" in line)
    if not found:
        raise OSError("Antigravity listed no models")
    return found


def run_turn(workspace, conversation, prompt, *, executable=None, model=None,
             timeout=300, access=None, tools=(), keep_going=None):
    """Resume one conversation and check its result. Only the MCP acknowledgment handles inbox records."""
    conversation = conversation_id(conversation)
    executable = executable or connect.find("agy")
    if executable is None:
        raise OSError("Antigravity CLI (agy) is not installed")
    _check_saved_conversation(executable, workspace, conversation)
    settings = json.dumps({"permissions": {"allow": list(dict.fromkeys(("mcp(agi/*)", *tools)))}})
    sandbox, extra = access_module.antigravity_flags(access or access_module.DEFAULT)   # T23777's preset
    command = [
        executable, "-p", prompt, "--conversation", conversation, *extra,
        "--disable-slash-commands", "--settings", settings,
        # streamed, with no total limit: AGI ends the turn after `timeout` seconds without a new event (#26334)
        "--output-format", "stream-json", "--print-timeout", "0s",
    ]
    if sandbox:
        command.append("--sandbox")
    if model:
        command.extend(("--model", model))
    return agent_command.stream_receipt(command, workspace, conversation, provider="Antigravity", timeout=timeout,
                                        keep_going=keep_going, model_switch=True)


def wanted(agent):
    return {
        "command": str(connect.stable_root() / "bin" / "agi-mcp"),
        "args": ["--as", agent],
        "env": {"AGI_DATA": str(store.DATA_DIR.absolute())},
        "tools": {name: {"eager": True} for name in ("chat_read", "chat_post", "chat_ack")},
    }


def settings_path(workspace):
    path = workspace / ".agents" / "mcp_config.json"
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("Choose a workspace without a link in .agents/mcp_config.json")
    return path


def configure_tools(workspace, agent):
    path = settings_path(workspace)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    expected = wanted(agent)
    try:
        config = json.loads(path.read_text())
    except FileNotFoundError:
        config = {}
    if not isinstance(config, dict) or not isinstance(config.setdefault("mcpServers", {}), dict):
        raise ValueError("Invalid Antigravity MCP settings")
    servers = config["mcpServers"]
    if "agi" in servers and servers["agi"] != expected:
        raise ValueError("This workspace already has a different AGI MCP configuration")
    if "agi" not in servers:
        servers["agi"] = expected
        store._atomic_json(path, config)


def resolve_executable(executable):
    return agent_command.find_executable(executable or "agy")
