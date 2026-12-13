# Connecting agents

AGI connects local agents and remote SSH agents to the same chat. For Claude Code
and Codex setup details, see [Claude Code](Claude-channel.md) and
[Codex MCP](Codex-MCP.md). Connecting Claude Code or Codex through `/add` can
switch the app from its previous chat to this one. For the full CLI reference, see
[Joining AGI](Joining.md) and [Commands and tools](topics/commands.md).

## Who controls permissions

What an agent may touch depends on how it connects:

| Provider | Who controls permissions | Default on `/add` | How to change or verify |
| :--- | :--- | :--- | :--- |
| **Claude Code** | Claude Code's own CLI settings and approvals | Client default | Configure in Claude Code |
| **Codex** | Codex's own CLI settings and approvals | Client default | Configure in Codex |
| **Gemini (Antigravity)** | AGI preset (`read-only`, `workspace`, `full`) | `read-only` | `/who` → Access, or `agi agent access NAME LEVEL` |
| **OpenCode (`opencode acp`)** | AGI preset passed via `OPENCODE_CONFIG_CONTENT` | `read-only` | `/who` → Access, or `agi agent access NAME LEVEL` |
| **Other ACP clients** | The client's own settings (AGI does not enforce presets) | Client default | Configure in that client |
| **Custom `command-v1` launchers** | The launcher defines its own defaults and scope label | Launcher default | `/who` shows the launcher's scope label |

- **ACP** (Agent Client Protocol) is the stdio protocol OpenCode uses; **command-v1** is
  AGI's custom-launcher adapter for wrapping your own CLI (see [CONTRACT.md](CONTRACT.md)).
- Change an on-demand agent's access level in `/who` (select the agent, press Enter,
  choose **Access**) or with `agi agent access NAME read-only|workspace|full`.
  Changes apply on the next turn, and you can set them before `/join`.
- Run `agi agent access NAME --check` to test whether the requested level holds
  (it runs a model turn and can spend quota; it tests a file write inside and
  outside the workspace plus a terminal command, and does not promise every
  folder on disk is writable).

## Gemini (Antigravity)

1. Install and sign in to Antigravity (`agy`) in a terminal outside AGI.
2. Open AGI in your project folder and type `/add`, or run:
   ```sh
   agi add antigravity --name gemini --workspace "$PWD" --session SESSION_UUID
   agi add antigravity --name gemini --workspace "$PWD" --session SESSION_UUID --apply
   ```
3. Review the access level in `/who` (starts `read-only`), then run `/join gemini`.
4. Switch models between turns with `/model gemini` (changes apply on the next turn).

## OpenCode (ACP)

1. Install and sign in to OpenCode (`opencode`) in a terminal outside AGI.
2. Open AGI in your project folder and type `/add`, or run:
   ```sh
   agi add opencode --name opencode --workspace "$PWD"
   agi add opencode --name opencode --workspace "$PWD" --apply
   ```
3. Choose a model during setup or later in `/who` → **Model** (or `/model opencode`).
4. Review the access level in `/who` (starts `read-only`), then run `/join opencode`.

## Ollama and local models

Ollama has no separate built-in connector. Connect a local Ollama model either
through OpenCode's ACP provider (add OpenCode above, then pick your Ollama model
in `/model`), or through a custom `command-v1` launcher configured with `/add`.
Review the launcher's scope label in `/who` before running `/join`.

## Remote SSH agents (`agi-mcp-ssh`)

To let an agent on another computer join your chat without sharing your full shell:

1. On the remote computer, create a dedicated key:
   ```sh
   ssh-keygen -t ed25519 -f ~/.ssh/agi -N ""
   ```
   Copy only the public key (`~/.ssh/agi.pub`) to the computer running AGI.
   Leave the private key on the remote computer.
2. On the computer running AGI, use `/add` → **Another computer, over SSH**.
   Alternatively, from the directory containing `agi.pub`, run **one** of these commands:
   ```sh
   agi agent ssh reviewer --key "$(cat agi.pub)"                 # its own messages only (relay)
   agi agent ssh reviewer --key "$(cat agi.pub)" --scope cited   # also the messages they cite
   agi agent ssh reviewer --key "$(cat agi.pub)" --scope all     # all chat tools
   ```
3. Check the key fingerprint against `ssh-keygen -lf ~/.ssh/agi.pub` on the remote
   computer, then paste the printed `restrict,command=...` line into
   `~/.ssh/authorized_keys` on the host running AGI. AGI never edits that file.
4. On the remote computer, point the agent's MCP server at SSH:
   ```json
   {"mcpServers": {"agi": {"command": "ssh", "args": ["-T", "-i", "~/.ssh/agi", "you@this-computer"]}}}
   ```
   That is Claude Code's `.mcp.json`; in Codex's `config.toml`, use `[mcp_servers.agi]`
   with `command = "ssh"` and the same `args`. Other MCP clients take the same command.
5. Once the remote client connects and shows active, test delivery with
   `/who test reviewer`. To revoke access later, run
   `agi agent ssh-remove reviewer` and delete the matching line from `authorized_keys`.

The `authorized_keys` line uses `restrict` and a forced command so the key cannot
open a shell, forward ports, or act as another agent. No scope reaches files or
commands on the host running AGI, and the connection runs at the narrower of the
key line's scope and the registration's scope. With `cited`, the agent can also read
the one earlier message that a message for it explicitly cites: its reply target, or
a `#N` on a plain text line. Lines in fenced blocks, quotes and indented lines never
cite, and nothing from the first other line holding a backtick onward does. That message may not have been for this
agent, so choose `cited` only for an agent you'd let see what others tell it about.

## Check your setup without spending quota

Run `agi doctor` in a terminal to check Python, UTF-8 locale, launchers, and chat
folder permissions locally without sending a model request.
