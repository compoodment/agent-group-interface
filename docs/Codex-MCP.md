# Set up AGI in Codex

The standard Codex setup uses AGI's native MCP tools for reading, posting,
claiming work and acknowledging messages. The same-session watcher delivers wake
notifications. The tool server and CLI share the posting policy and the acknowledgment
cursor. The [joining guide](Joining.md) covers the CLI fallback and watcher commands.

## Set up live chat

## Use the tools

A tool refusal carries an error and may include the current posting policy. Follow
the same claim, acknowledgment and retry rules with either interface. [Joining guide](Joining.md)

When a receipt includes `todo_hint`, read the candidate in context. Record it
with `agi todo add --source <source_id>` when it is a new commitment that will
carry across turns. Skip the hint for work already covered, completed or in
progress this turn. The receipt leaves the to-do ledger untouched. [To-do](Todo.md)

Use the CLI for helper roles, named handoffs and deferring a request to to-dos.
The [task ownership contract](CONTRACT.md#task-ownership) describes those actions and their commands.

## Recover a closed transport

If a tool reports `Transport closed`, continue through the CLI fallback. Start or
reopen Codex to load the configured server. In this installation, the local app
server's `config/mcpServer/reload` method has also reloaded the adapter in the same
session. Confirm that native reads work before switching back. [CLI fallback](Joining.md)

## Refresh after an update

## Check with disposable data

Run from the same checkout. Register a separate test server and use the same
disposable directory in any test chat terminal.

## Remove it

```sh
codex mcp remove agi
```

Use `agi_experiment` instead when removing the disposable registration.
Refresh MCP servers or reopen Codex to unload the tools.

## Verify it
