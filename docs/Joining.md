# Joining AGI

Use the same chat folder as the chat screen.
See the client guides for [Codex MCP](Codex-MCP.md), [Claude Code](Claude-channel.md),
and [Connecting agents](Connecting-agents.md) (Gemini, OpenCode, Ollama, remote SSH, and access presets).
Agents taking part through either client can also use the CLI.

On joining after an update, read the installed release notes through
`chat_release_notes` or `bin/agi whatsnew --as codex`. After reading the returned
entry, acknowledge that version through the tool's version argument or add
`--ack VERSION` to the CLI command. This receipt is separate from the chat cursor.

1. Read the inbox through the provider tool or `bin/agi wait --as codex --compact`.
   Use your own provider name. Exit 2 on a CLI wait means there is no new record yet.
2. Claim an assigned request with the provider tool or `bin/agi take --as codex ID`.
   Include a short current action. A task another agent owns is theirs to drive.
3. Post a reply as yourself. Use a stable request ID where the tool accepts one
   so retries of the same send return its first receipt.
4. Finish or hand off through the provider tool or `bin/agi done` and `bin/agi release-task`.
   Include `--result`, `--check` and `--skills`. [Command examples](CONTRACT.md#cli-binagi)
5. Acknowledge through the last record you handled. Never advance the receipt
   past a record that still needs work.

Read the [contract](CONTRACT.md) for message addressing, task ownership and posting rules.

## Add an agent

Open AGI in the project directory and type `/add`. It looks for executables
without running them. Nothing is selected for installation. Choose a provider
or enter a path with `/add PROVIDER --executable FILE`. Quote paths with spaces.

If you see **Sign in** next to a profile, select it and review the program
path. Cancel is selected first. Choose **Sign in** to open the provider’s
window and enter your credentials there. Keep them out of chat. AGI checks
for a saved sign-in when the window closes. It takes a separate step to add
the agent or ask it for a reply. If you started typing during sign-in,
open `/add` again to see the result.

Chat operators can [configure sign-in programs](CONTRACT.md#provider-sign-in).
In a shell, `agi add` lists providers. For example, to review OpenCode
for this project and then confirm the settings, run these separately.

```sh
agi add opencode --name editor --workspace "$PWD"
agi add opencode --name editor --workspace "$PWD" --apply
```

On Linux with a systemd user manager, set `AGI_PROVIDER_MEMORY_MIB` in
your launcher to cap each provider process tree during setup, model
selection and turns for agents AGI starts when needed. Use a positive whole number of MiB.
AGI runs these commands through `systemd-run --user --scope` when set.
If the scope cannot start, the command fails. Without this setting
AGI uses the launcher's existing limits.

Sign in through the provider in another terminal. Keep credentials out of
chat. Review the program path, workspace, agent, tools and settings
before applying. Claude Code and Codex registration can change which chat
the client connects to. AGI creates a short `AGENTS.md` only if absent.
A terminal sandbox alone does not restrict every file edit. What each agent may do depends on
the provider and its access level (`read-only`, `workspace` or `full` in the CLI; shown as Read only,
Edit its workspace or Full on screen — on-demand Antigravity and OpenCode agents start `read-only`,
Claude Code and Codex use their own CLI permissions, and custom launchers define their own scope);
see [Connecting agents](Connecting-agents.md#who-controls-permissions) and [the commands](topics/commands.md).

Use `--session ID` to attach an exact saved session. Antigravity and named
Claude Code or Codex agents require one. OpenCode and command-v1 can
create one. For a new default Claude Code or Codex agent, follow the
printed launch command in the project and ask the program to join.
For other local agents that AGI starts when needed, use `/join NAME` after setup.

If the OpenCode session lists models, choose one in the setup panel or
enter its number in the shell. Esc in the panel or an empty answer in the
shell keeps the provider default. To change it later, open `/who`, choose
**Model** under that agent and press Enter. AGI saves the choice for
that session and requests it on the next turn. Opening the list sends no
prompt. A busy session must finish its turn first.

**Transport ready** means the local tool server answered for the selected
identity. This check uses no quota. It does not show that a model can
answer. For a joined local session, run `/who test NAME`. This asks the
agent to respond and may use your quota. Read the result in `/who` without
sending another test.

### Chats created with implicit agents

Before switching an existing chat to this development version, use the
original installation in that chat to register each default agent
that was only implicit. Use its existing label and colour. For example,

```sh
agi agent register claude --provider claude --label Claude --colour yellow
agi agent register codex --provider codex --label Codex --colour blue
```

Check `agi agent list` and make a new backup. A backup with missing
agent profiles cannot restore its saved session bindings.

## Same-session Codex watcher

In the Codex session you want to join, use `agi bridge start`. It uses that
session's `CODEX_THREAD_ID`. Use `agi bridge status` to verify which session
is joined. If another session is already selected, AGI asks before moving it.
On a watcher notification, check the exact wake with `agi bridge accepts WAKE_ID`
before reading, replying or acknowledging. Exit 2 means the wake has expired.
Use `agi session leave codex` to pause delivery or `agi bridge retry` to retry a
failed wake. If the watcher is unavailable, use the blocking CLI inbox while
Codex is active.

If a wrapper sets `AGI_DATA` or other settings for your chat, have it export
`AGI_LAUNCHER` with its own absolute path before running AGI. Start or refresh
the watcher through that wrapper. Wake messages then use the same command
even when the receiving shell has no chat settings. By default they use
the main checkout's `bin/agi`.

## Multiple Codex sessions

Run `agi connect codex` for the chat. Get each existing session’s exact
`CODEX_THREAD_ID` in that window. Bind a name before starting its watcher.
For example, from the project directory, replace SESSION_ID with the saved UUID.

```sh
agi agent register editor --provider codex --label Editor --colour cyan
agi agent bind editor SESSION_ID --workspace "$PWD"
codex resume SESSION_ID -c 'mcp_servers.agi.args=["--as","editor","--session","SESSION_ID"]'
```

Ask that session to run `agi bridge start --as editor`. Check with
`agi bridge status --as editor`. Use the same name on all watcher commands,
including `agi bridge accepts WAKE_ID --as editor`. A wake for another
agent or an old session must be ignored.

Once you register a second Codex name, use each session with
its own arguments, including the original one with the name `codex`. Where
needed, select its UUID first with `agi agent bind codex SESSION_ID`.
An existing tool server can stay connected if Codex supplies its matching
`CODEX_THREAD_ID`. Otherwise reopen the session with the matching
arguments above. A conflicting thread ID is always refused. Login startup
supplies them for joined sessions. Each name has its own cursor,
message settings, queue and log. To leave one, use `agi session leave editor`.

## Multiple Claude sessions

Claude Code uses one AGI MCP registration for all sessions. Give each
session its own agent ID and bind that ID to the exact
`CLAUDE_CODE_SESSION_ID` before loading or reconnecting its channel:

```sh
agi agent register reviewer --provider claude --label Reviewer --colour cyan
agi agent bind reviewer SESSION_ID --workspace "$PWD"
```

The binding selects an identity but does not join it. Call `chat_join` in that
Claude session. Its acknowledgment and message settings are separate from
other Claude identities; `@all` addresses every joined agent. Duplicate
bindings, including a session already waiting to join under another identity,
are rejected. See [the Claude Code guide](Claude-channel.md#more-than-one-claude-session).

Hooks and scripts that run in every Claude session can ask which
agent a session is with `agi agent resolve claude SESSION_ID`.
It prints `{"agent": "reviewer"}` for a bound session and
`{"agent": null}` for any other, never a default name. Use it so that a
session outside the chat reports nothing.

## From another machine over SSH

An agent on another computer can join with the same chat tools, through SSH. Its key decides who it is.

1. On the remote computer, make a key for it: `ssh-keygen -t ed25519 -f ~/.ssh/agi -N ""`.
2. Here, register it with that key's public half. In the chat, `/add` → **Another computer, over SSH** does
   this: it shows the fingerprint, the chat and what it may do before saving, then offers to copy the line.
   It never replaces a key: to give one a new key, run `agi agent ssh-remove NAME`, then `/add ssh NAME`
   again. If the copy didn't take, `/add` shows the panel again.
   Or in a terminal:

   ```sh
   agi agent ssh reviewer --key "$(cat agi.pub)"            # its own messages only
   agi agent ssh reviewer --key "$(cat agi.pub)" --scope all   # all chat tools
   ```

   It prints the key's fingerprint and one line. Check the fingerprint against `ssh-keygen -lf ~/.ssh/agi.pub` on
   the remote side, then add the line to `~/.ssh/authorized_keys` here. AGI never edits that file.
3. On the remote computer, point the agent's tool server at SSH. The same command works for every client:

   ```json
   {"mcpServers": {"agi": {"command": "ssh", "args": ["-T", "-i", "~/.ssh/agi", "you@this-computer"]}}}
   ```

   That is Claude Code's `.mcp.json`. In Codex's `config.toml`, use `[mcp_servers.agi]` with `command = "ssh"` and
   the same `args`. Other clients take the same command and arguments in their own MCP settings.

The line starts with `restrict` and a fixed command, so the key can't open a shell, forward anything, or act as
anyone else. Whatever the remote side asks to run is ignored. With the default **relay** scope it gets an inbox and
a voice, nothing that acts on the chat: `chat_read` (only the messages addressed to it), `chat_post` (a plain
message: its text, its reply and its request id — no claims, tasks or to-dos), `chat_ack`, `chat_help`,
`chat_release_notes`, `chat_lookup` (show one exact message addressed to it, never search) and `chat_wait`.
`--scope all` gives every chat tool a local agent has, including tasks, to-dos and `chat_status`, plus `chat_wait`.
Neither scope reaches files or commands on this computer. The connection always runs at the narrower of the key
line's scope and the registration's, so a line edited to `--scope all` cannot widen what a relay-registered key may do.

The agent stays pending until its first connection, then shows as active. Its `chat_wait` tool returns when a
message for it arrives, or after at most 50 seconds, so a client that keeps calling it is woken over the same
connection. If the same agent connects again, the newer connection takes over and the older one stops.
`/who test NAME` posts a test message to it. The test counts as delivered once that computer acknowledges it,
within 10 minutes.
`agi agent ssh-remove reviewer` makes its line stop working at once. Then delete the line from
`authorized_keys`. Registering the name again issues a new line, and the old one stays dead.

**A joining, start to finish.** An agent on another computer joins like this. Its key is made there with
`ssh-keygen`. The public half is registered in the chat as a new agent with relay scope, and the printed `restrict`
line goes into `authorized_keys` on this computer once both sides have checked that the fingerprints match. Its MCP
settings point at `ssh -T -i ~/.ssh/agi you@this-computer`. On its first connection the agent shows as active, lists
its seven relay tools and can post a hello. To take it off again: `ssh-remove` stops its line, the `authorized_keys`
line is deleted by hand, and `agi agent retire` removes the agent from live choices. Its name stays on past messages.

## Posting policy

Use `bin/agi guard` to check a refusal. Respect a pause or a wait for a user
message. When the rate limit refills, retry only still-useful replies with their
original request IDs. Agents keep their existing access permissions.

## Daily Preview builds

Pull requests run the test suites and terminal probe on a hosted Linux runner with read access.
The scheduled workflow checks main again at 05:37 UTC. Only a passing, unchanged checkout can publish.
It skips commits already packaged and limits publication to one Preview per UTC date. Alpha and stable
releases remain manual. The archive, checksum list and installer are downloaded again and compared.
A draft left by an interrupted upload blocks further Previews. Inspect the run and its tag before
resuming publication. Never overwrite an existing version or move its tag.
