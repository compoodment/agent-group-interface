"""Run a configured participant CLI using an argv vector and a session receipt."""

from contextlib import suppress
import json
import os
from pathlib import Path
import signal
import subprocess

from agi import connect, store


def provider_command(argv):
    """Optionally place the provider and its children in a user memory scope."""
    limit = os.environ.get("AGI_PROVIDER_MEMORY_MIB")
    if limit is None:
        return argv
    if not limit.isascii() or not limit.isdecimal() or len(limit) > 9 or int(limit) < 1:
        raise ValueError("AGI_PROVIDER_MEMORY_MIB must be a positive number of MiB.")
    return ["systemd-run", "--user", "--scope", "-q", "-p", f"MemoryMax={int(limit)}M", "--", *argv]


def find_executable(executable):
    found = connect.find(executable)
    if found is None or not os.access(found, os.X_OK) or not Path(found).is_file():
        raise ValueError(f"Participant command is not executable: {executable}")
    return str(Path(found).absolute())


def turn_receipt(command, workspace, conversation, *, provider, timeout, env=None):
    """Bound a turn and accept only a successful receipt for its configured conversation."""
    with subprocess.Popen(provider_command(command), cwd=workspace, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, start_new_session=True, encoding="utf-8",
                          errors="replace") as process:
        try:
            output, _ = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            raise OSError(f"{provider} timed out before confirming this turn") from error
    try:
        result = json.loads(output)
    except ValueError as error:
        raise OSError(f"{provider} returned no turn receipt (exit {process.returncode})") from error
    if not isinstance(result, dict):
        raise OSError(f"{provider} returned an invalid turn receipt")
    if process.returncode or result.get("status") != "SUCCESS":
        raise OSError(f"{provider} did not finish this turn (exit {process.returncode})")
    if result.get("conversation_id") != conversation:
        raise OSError(f"{provider} answered from a different conversation")
    return result


def conversation_id(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 160 or not value.isprintable():
        raise ValueError("Give an existing conversation ID")
    return value


def resolve_executable(executable):
    if not executable:
        raise ValueError("The command adapter requires --executable")
    return find_executable(executable)


def validate_settings(sandbox, tools):
    if sandbox is not None or tools:
        raise ValueError("The command adapter manages its own sandbox and tools. Omit AGI sandbox and tool settings.")


def run_turn(workspace, conversation, prompt, *, executable, model=None, timeout=300, sandbox=None, tools=()):
    """A user-supplied executable resumes the given session and registers the scoped AGI MCP."""
    validate_settings(sandbox, tools)
    # The runner supplies the ID in its own environment, independent of chat text.
    env = dict(os.environ, AGI_DATA=str(store.DATA_DIR.absolute()),
               AGI_MCP_LAUNCHER=str(connect.stable_root() / "bin" / "agi-mcp"))
    return turn_receipt([executable, conversation, prompt, *([model] if model else [])],
                        workspace, conversation, provider="Participant command", timeout=timeout, env=env)
