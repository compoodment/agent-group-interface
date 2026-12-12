"""What an on-demand agent may do on this machine (T23777; settled in #23768, the user's picks in #23782).

Three presets, one per agent, saved in its runner state and applied from its next turn:

    read-only   reads files; no edits, no terminal (the default)
    workspace   edits inside its own workspace only; no terminal
    full        the same reach as you: edits anywhere and a terminal

Each adapter enforces them its own way, and a screen says plainly where AGI can't:

    antigravity   --sandbox (terminal restrictions) for read-only and workspace, edits accepted for workspace; full runs
                  without the sandbox and approves its own tool requests
    acp/opencode  OpenCode's permissions, passed inline (OPENCODE_CONFIG_CONTENT) to `opencode acp`, which serves
                  in its own process: edit, shell, web fetch and directories outside the workspace each allowed or
                  denied. Any request it still sends is cancelled. Only the access check shows they hold.
    other ACP     the agent's own settings: AGI can't enforce a preset
    command-v1    passed only after its adapter's transport check names the preset; each turn's receipt must name the
                  preset it applied (T23777.2)

What the screen shows is the preset *requested*. Whether the agent is really held to it is a separate fact, "verified",
recorded only by a check that tries an edit inside and outside its workspace and a terminal command (T23777;
Codex, #24046): a sandbox flag or a resolved configuration is a setting, not an outcome.

Nothing here starts a process or changes a running turn. The memory limit a launcher sets (AGI_PROVIDER_MEMORY_MIB) applies
whatever the preset, and full doesn't make a shell tamper-proof: it is your access, given to an agent.
"""

import json
import os

PRESETS = ("read-only", "workspace", "full")
DEFAULT = "read-only"
WORDS = {"read-only": "files: read · terminal: off",
         "workspace": "files: its workspace · terminal: off",
         "full": "files: all · terminal: on"}
OPENCODE = {
    "read-only": {"edit": "deny", "bash": "deny", "webfetch": "deny", "external_directory": "deny"},
    "workspace": {"edit": "allow", "bash": "deny", "webfetch": "allow", "external_directory": "deny"},
    "full": {"edit": "allow", "bash": "allow", "webfetch": "allow", "external_directory": "allow"},
}


def check(preset):
    if preset not in PRESETS:
        raise ValueError("Choose read-only, workspace or full.")
    return preset


def is_opencode(executable):
    return bool(executable) and os.path.basename(str(executable)) == "opencode"


def enforced(adapter, executable=None, by_adapter=False):
    """Whether this runner's preset is applied (else the screen says the agent's own settings decide). A command-v1
    adapter applies one only after saying it supports it, recorded when the preset was saved (by_adapter)."""
    return (adapter == "antigravity" or (adapter == "acp" and is_opencode(executable))
            or (adapter == "command-v1" and by_adapter))


def antigravity_flags(preset):
    """(sandbox, extra arguments) for agy."""
    check(preset)
    if preset == "full":
        return False, ["--dangerously-skip-permissions"]
    return True, (["--mode", "accept-edits"] if preset == "workspace" else ["--mode", "auto"])


def acp_environment(preset, executable):
    """The environment for an ACP provider process: OpenCode gets its permissions inline; others are unchanged."""
    check(preset)
    if not is_opencode(executable):
        return None
    return dict(os.environ, OPENCODE_CONFIG_CONTENT=json.dumps({"permission": OPENCODE[preset]}))


LABELS = {"read-only": "read only", "workspace": "edits its workspace", "full": "full"}


def valid_label(value):
    return isinstance(value, str) and 1 <= len(value) <= 48 and value == value.strip() and value.isprintable()


def scope(label):
    return label if valid_label(label) else "Launcher sets the limits"


def describe(preset, adapter, executable=None, verified=None, by_adapter=False, label=None):
    """One line for /who: what the preset allows, plainly, and a warning only when AGI couldn't confirm it (#24291).
    `verified` is the preset a check last confirmed, or None."""
    if not enforced(adapter, executable, by_adapter):
        return f"{LABELS[preset]} · not enforced: its own settings decide"
    words = scope(label) if adapter == "command-v1" else WORDS[preset]
    return f"{LABELS[preset]} ({words})" + ("" if verified == check(preset) else " · not confirmed yet")


def short(preset, adapter, executable=None, verified=None, by_adapter=False):
    """The few words /who's one-line row shows (T22848): the preset, and "not confirmed" when it isn't."""
    confirmed = enforced(adapter, executable, by_adapter) and verified == check(preset)
    return LABELS[preset] + ("" if confirmed else " · not confirmed")
