""

import argparse
import json
import shlex
import shutil
import subprocess
from pathlib import Path

from agi import store

CLIENTS = {"claude": "Claude Code", "codex": "Codex"}
NAME = "agi"
START_CLAUDE = "claude --dangerously-load-development-channels server:agi"


def stable_root(package=None):
    ""
    root = Path(package or Path(__file__).absolute().parent).parent
    real = root.resolve()
    link = real.parent.parent / "current"
    if real.parent.name == "versions" and link.is_symlink() and link.resolve() == real:
        return link
    return root


def find(client):
    ""
    found = shutil.which(client)
    if found:
        return found
    local = Path.home() / ".local" / "bin" / client
    return str(local) if local.is_file() else None


def commands(client, command, root, data):
    ""
    if client == "claude":
        return [
            [command, "mcp", "remove", "--scope", "user", NAME],


            [command, "mcp", "add-json", "--scope", "user", NAME, json.dumps({
                "type": "stdio", "command": "python3", "args": ["-P", "-m", "agi.claude_channel"],

                "env": {"PYTHONPATH": str(root), "AGI_DATA": str(data), "MCP_PROTOCOL_NEGOTIATION": "legacy"}})],
        ]
    return [
        [command, "mcp", "remove", NAME],
        [command, "mcp", "add", NAME, "--env", f"AGI_DATA={data}", "--", str(root / "bin" / "agi-mcp"),
         "--as", "codex"],
    ]


def after(client, data):
    ""
    if client == "claude":
        return (f"Connected Claude Code to the chat in {data}.\n"
                "Start Claude with:\n\n"
                f"    {START_CLAUDE}\n\n"
                "Claude Code warns about development channels: AGI's channel isn't on Anthropic's approved list, "
                "and this flag is how your messages reach Claude while it works. Choose \"I am using this for local "
                "development\". Then ask Claude to join the chat.")
    return (f"Connected Codex to the chat in {data}.\n"
            "Start or reopen Codex to load AGI's tools, then ask it to join the chat.")


def connect(client, dry_run=False, run=subprocess.run, out=print):
    command = find(client)
    if command is None:
        out(f"{CLIENTS[client]} isn't installed here, or `{client}` isn't on your PATH. Install it, sign in once, "
            f"then run `agi connect {client}` again.")
        return 1
    root, data = stable_root(), store.DATA_DIR.absolute()
    steps = commands(client, command, root, data)
    if dry_run:
        for step in steps:
            out(shlex.join(step))
        return 0
    removing, adding = steps
    run(removing, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    added = run(adding, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if added.returncode != 0:
        detail = (added.stderr or added.stdout).strip()
        out(f"{CLIENTS[client]} refused the registration" + (f": {detail}" if detail else "."))
        return 1
    out(after(client, data))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agi connect", description="Link a client to this conversation.")
    parser.add_argument("client", choices=sorted(CLIENTS))
    parser.add_argument("--dry-run", action="store_true", help="print the client commands instead of running them")
    args = parser.parse_args(argv)
    return connect(args.client, args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
