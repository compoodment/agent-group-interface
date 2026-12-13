"""Run a configured agent CLI using an argv vector and a session receipt."""

from contextlib import suppress
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time

from agi.provider_stdio import ProviderError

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
        raise ValueError(f"Agent command is not executable: {executable}")
    return str(Path(found).absolute())


# what a provider says when the model's usage ran out: Antigravity's own words at 04:00 on 13 Dec were "5-hour
# third-party usage limit reached" with RESOURCE_EXHAUSTED (Codex, #25605). Never a bare "quota": "Disk quota
# exceeded" or "Failed to refresh quota" are other failures
USAGE_LIMIT = re.compile(r"usage limit reached|\bRESOURCE_EXHAUSTED\b|rate limit exceeded|too many requests",
                         re.IGNORECASE)


def usage_limited(errors):
    """Whether a failed turn's error output says the model's usage ran out (#25545: a five-hour limit read as
    "exit 3"). A guess from words, so it only names the likely cause; the retry stays a separate step (#25592)."""
    return bool(errors) and USAGE_LIMIT.search(errors) is not None


def turn_receipt(command, workspace, conversation, *, provider, timeout, env=None, model_switch=False):
    """Bound a turn and accept only a successful receipt for its configured conversation."""
    started = time.monotonic()
    with subprocess.Popen(provider_command(command), cwd=workspace, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=True, encoding="utf-8",
                          errors="replace") as process:
        try:
            output, errors = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            if provider == "Antigravity":
                raise ProviderError("timeout", operation="turn", elapsed=time.monotonic() - started) from error
            raise OSError(f"{provider} timed out before confirming this turn") from error
    if process.returncode and usage_limited(errors):
        # read only to name the cause, before the receipt is parsed: a limit often leaves no receipt at all; the
        # provider's own words stay private (on_demand._finish)
        # /model only where it can switch (OpenCode, #25643): another adapter's way out is its own settings
        then = "Choose another model with /model, then retry" if model_switch else "Retry once its limit resets"
        raise OSError(f"{provider}'s model hit its usage limit. {then}")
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


def validate_settings(tools):
    if tools:
        raise ValueError("The command adapter manages its own sandbox and tools. Omit AGI sandbox and tool settings.")


def run_turn(workspace, conversation, prompt, *, executable, model=None, timeout=300, tools=()):
    """A user-supplied executable resumes the given session and registers the scoped AGI MCP."""
    validate_settings(tools)
    # The runner supplies the ID in its own environment, independent of chat text.
    env = dict(os.environ, AGI_DATA=str(store.DATA_DIR.absolute()),
               AGI_MCP_LAUNCHER=str(connect.stable_root() / "bin" / "agi-mcp"))
    return turn_receipt([executable, conversation, prompt, *([model] if model else [])],
                        workspace, conversation, provider="Agent command", timeout=timeout, env=env)
