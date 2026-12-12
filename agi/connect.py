"""Connect an agent client to this chat: `agi connect claude` or `agi connect codex`.

It registers AGI with the client through the client's own command (`claude mcp add-json`, `codex mcp add`), so a
change in the client's config format can't break it, with the paths filled in. A registration that already matches
is left alone. Codex replaces its entry with a single config write. Claude Code's add command requires a free name,
so a failed replacement checks and restores the earlier registration. An install made by the installer lives in
`<prefix>/versions/<version>/` with `<prefix>/current`
pointing at one of them; the registration names `current`, never a version folder, so an update reaches the next
start of every client, and Claude's channel follows the link while it runs. A plain checkout registers itself.
"""

import argparse
from dataclasses import dataclass
import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

from agi import store

CLIENTS = {"claude": "Claude Code", "codex": "Codex"}
NAME = "agi"                                    # the server's name in each client; Claude's channel is server:agi
START_CLAUDE = "claude --dangerously-load-development-channels server:agi"
QUIET = dict(stdin=subprocess.DEVNULL, capture_output=True, text=True)


@dataclass(frozen=True)
class Registration:
    transport: dict
    customized: bool = False

    @property
    def env(self):
        return self.transport.get("env") or {}


def stable_root(package=None):
    """The folder to register: `<prefix>/current` when this code runs from the version that link points at, else
    the checkout itself."""
    root = Path(package or Path(__file__).absolute().parent).parent
    real = root.resolve()
    link = real.parent.parent / "current"
    if real.parent.name == "versions" and link.is_symlink() and link.resolve() == real:
        return link
    return root


def find(client):
    """The client's command: on PATH, or where its own installer puts it (Claude's is ~/.local/bin, which a
    login shell doesn't always have on PATH)."""
    found = shutil.which(client)
    if found:
        return found
    local = Path.home() / ".local" / "bin" / client
    return str(local) if local.is_file() else None


def wanted(client, root, data):
    """The registration this install needs: the command a client starts, its arguments and environment."""
    if client == "claude":
        return {"command": "python3", "args": ["-P", "-m", "agi.claude_channel"],
                # Claude Code's v2 runtime registers a channel only on the older handshake (docs/Claude-channel.md)
                "env": {"PYTHONPATH": str(root), "AGI_DATA": str(data), "MCP_PROTOCOL_NEGOTIATION": "legacy"}}
    return {"command": str(root / "bin" / "agi-mcp"), "args": ["--as", "codex"], "env": {"AGI_DATA": str(data)}}


def claude_settings():
    """Claude Code's user settings file, where `--scope user` servers live."""
    folder = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(folder) / ".claude.json" if folder else Path.home() / ".claude.json"


def registered(client, command, run):
    """Read the registration. Return None only when the name is known to be absent."""
    try:
        if client == "claude":
            try:
                settings = json.loads(claude_settings().read_text())
            except FileNotFoundError:
                return None
            servers = settings.get("mcpServers", {})
            if not isinstance(servers, dict):
                raise ValueError("Expected a server mapping")
            if NAME not in servers:
                return None
            found = servers[NAME]
            customized = False
        else:
            shown = run([command, "mcp", "get", NAME, "--json"], **QUIET)
            if shown.returncode != 0:
                # Unlike get, list probes the authentication status of other configured servers.
                if (shown.returncode == 1 and not shown.stdout.strip()
                        and shown.stderr.strip() == f"Error: No MCP server named '{NAME}' found."):
                    return None
                raise ValueError("Could not confirm whether the name exists")
            entry = json.loads(shown.stdout)
            if entry.get("name") != NAME:
                raise ValueError("Unexpected server name")
            found = entry.get("transport")
            customized = entry.get("enabled", True) is not True or any(
                value is not None for key, value in entry.items() if key not in {"name", "transport", "enabled"}
            )
    except (OSError, AttributeError, ValueError) as error:
        raise ValueError(f"Couldn't read {CLIENTS[client]}'s AGI registration") from error

    if not isinstance(found, dict) or found.get("type", "stdio") != "stdio":
        raise ValueError(f"{CLIENTS[client]}'s AGI registration uses an unsupported connection type")
    args, env = found.get("args"), found.get("env")
    if not isinstance(found.get("command"), str) or not found["command"] or (
        args is not None and (not isinstance(args, list) or not all(isinstance(arg, str) for arg in args))
    ) or (env is not None and (not isinstance(env, dict) or not all(isinstance(value, str) for value in env.values()))):
        raise ValueError(f"Couldn't read {CLIENTS[client]}'s AGI registration")
    transport_options = {key: value for key, value in found.items() if key not in {"type", "command", "args", "env"}}
    if client == "codex":
        # Codex also spells out the default cwd and inherited environment in JSON.
        customized |= any(value is not None and (key != "env_vars" or value != [])
                          for key, value in transport_options.items())
    else:
        customized = bool(transport_options)
    return Registration(found, customized)


def matches(current, config):
    """The same command and arguments, with at least the environment AGI needs (other variables may stay)."""
    return (current is not None and current.transport["command"] == config["command"]
            and (current.transport.get("args") or []) == config["args"]
            and all(current.env.get(key) == value for key, value in config["env"].items()))


def remove(client, command):
    return [command, "mcp", "remove", *(["--scope", "user"] if client == "claude" else []), NAME]


def add(client, command, config):
    if client == "claude":
        # add-json, not add: add's --env takes every word after it, the server's name included (Claude Code
        # 2.1.323: "Invalid environment variable format: agi"); add-json won't overwrite, so remove comes first
        return [command, "mcp", "add-json", "--scope", "user", NAME, json.dumps({"type": "stdio", **config})]
    env = [part for key, value in config["env"].items() for part in ("--env", f"{key}={value}")]
    return [command, "mcp", "add", NAME, *env, "--", config["command"], *config["args"]]


def after(client, data, already=False):
    """What the person does next, in plain words."""
    connected = "Already connected" if already else "Connected"
    if client == "claude":
        return (f"{connected}: Claude Code and the chat in {data}.\n"
                "Start Claude with:\n\n"
                f"    {START_CLAUDE}\n\n"
                "Claude Code warns about development channels: AGI's channel isn't on Anthropic's approved list, "
                "and this flag is how your messages reach Claude while it works. Choose \"I am using this for local "
                "development\". Then ask Claude to join the chat.")
    return (f"{connected}: Codex and the chat in {data}.\n"
            "Start or reopen Codex to load AGI's tools, then ask it to join the chat.")


def earlier_registration(client, command, run, previous):
    if previous is None:
        return "Nothing was registered before."
    try:
        observed = registered(client, command, run)
        if observed == previous:
            return "Your earlier registration is unchanged."
        if client == "claude" and observed is None:
            run(add(client, command, previous.transport), **QUIET)
            if registered(client, command, run) == previous:
                return "Your earlier registration is back as it was."
    except (ValueError, OSError):
        pass
    return "Couldn't verify that your earlier registration was preserved."


def custom_options(client, registration, config):
    if registration and (registration.customized or registration.env.keys() - config["env"].keys()):
        return (f"{CLIENTS[client]}'s AGI registration has custom options. "
                f"Review it in {CLIENTS[client]} before connecting this chat.")
    return None


def connect(client, dry_run=False, run=subprocess.run, out=print, *, command=None):
    command = command or find(client)
    if command is None:
        out(f"{CLIENTS[client]} isn't installed here, or `{client}` isn't on your PATH. Install it, sign in once, "
            f"then run `agi connect {client}` again.")
        return 1
    root, data = stable_root(), store.DATA_DIR.absolute()
    config = wanted(client, root, data)
    if dry_run:
        if client == "claude":
            out(shlex.join(remove(client, command)))
        out(shlex.join(add(client, command, config)))
        return 0
    try:
        current = registered(client, command, run)
    except ValueError as error:
        out(str(error) + ".")
        return 1
    if matches(current, config):
        out(after(client, data, already=True))
        return 0
    if reason := custom_options(client, current, config):
        out(reason)
        return 1
    try:
        # Claude Code's add-json rejects duplicates. Codex's add updates the name itself.
        result = run(remove(client, command), **QUIET) if client == "claude" and current is not None else None
        if result is None or result.returncode == 0:
            result = run(add(client, command, config), **QUIET)
            if result.returncode == 0:
                out(after(client, data))
                return 0
        detail = (result.stderr or result.stdout).strip()
    except KeyboardInterrupt:
        if current is not None:
            out(earlier_registration(client, command, run, current))
        raise
    except OSError as error:
        detail = error.strerror or "could not run the client"
    out(f"{CLIENTS[client]} refused the registration" + (f": {detail}" if detail else "") + ". " +
        earlier_registration(client, command, run, current))
    return 1


def state(client, run=subprocess.run):
    """What the chat screen shows before connecting (#6027): "missing" (client not installed), "none" (no AGI
    registration), "this" (registered to this install and chat), or "other" with the chat folder it names.
    "unreadable" and "custom" include a reason the screen can show without offering a replacement."""
    command = find(client)
    if command is None:
        return "missing", None
    try:
        current = registered(client, command, run)
    except ValueError as error:
        return "unreadable", str(error)
    if current is None:
        return "none", None
    config = wanted(client, stable_root(), store.DATA_DIR.absolute())
    if matches(current, config):
        return "this", None
    if reason := custom_options(client, current, config):
        return "custom", reason
    return "other", current.env.get("AGI_DATA")


def disconnect(client, root=None, run=subprocess.run):
    """Remove AGI from a client, for uninstalling: only when its registration points at this install (`root`), so
    removing one copy of AGI never disconnects another. Returns a sentence saying what happened."""
    command = find(client)
    if command is None:
        return f"{CLIENTS[client]} isn't installed: nothing to remove."
    try:
        current = registered(client, command, run)
    except ValueError as error:
        return str(error) + "."
    if current is None:
        return f"{CLIENTS[client]} had no AGI registration."
    root = str(root or stable_root())
    ours = (current.env.get("PYTHONPATH") == root if client == "claude"
            else current.transport["command"].startswith(root.rstrip("/") + "/"))
    if not ours:
        return f"{CLIENTS[client]}'s AGI registration belongs to another install; left as it is."
    removed = run(remove(client, command), stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if removed.returncode != 0:
        return f"{CLIENTS[client]} refused to remove AGI: {(removed.stderr or removed.stdout).strip()}"
    return f"Removed AGI from {CLIENTS[client]}."


def connect_default(client, dry_run=False, *, out=print):
    """The direct connect command registers just the named client after its config succeeds."""
    from agi import participant_registry
    profile = store.agent_profiles().get(client)
    if profile and profile["provider"] != client:
        raise ValueError(f"{client} is already in use. Choose another name with agi add.")
    code = connect(client, dry_run=True, out=out) if dry_run else connect(client, out=out)
    if not code and not dry_run and not profile:
        store.configure_agent(client, **participant_registry.NATIVE[client])
    return code


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agi connect", description="Connect Claude Code or Codex to this chat.")
    parser.add_argument("client", choices=sorted(CLIENTS))
    parser.add_argument("--dry-run", action="store_true", help="print the client commands instead of running them")
    args = parser.parse_args(argv)
    return connect_default(args.client, args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
