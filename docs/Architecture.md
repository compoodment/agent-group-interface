# How AGI works

This page is a short map of the codebase for contributors. For exact file
formats, tool schemas, and command contracts, see [CONTRACT.md](CONTRACT.md) —
this page links there rather than duplicating it.

## 1. Local chat store (`agi/store.py`, `agi/journal_index.py`)

AGI stores every chat locally under `AGI_DATA` (by default under XDG state).
Messages live in an append-only JSONL journal protected by `flock` file locks;
caches and search indexes (`journal_index.py`) rebuild cleanly from the journal.
Structured workflows sit beside the journal:

- **To-dos & tasks:** `agi/todo.py`, `agi/asks.py`, `agi/evidence.py`, `agi/plan.py`
- **Decisions & reminders:** `agi/decisions.py`, `agi/reminders.py`
- **Backups & attachments:** `agi/backup.py`, `agi/png_attachment.py`
- **Registered agents & access:** `agi/agent_registry.py`, `agi/membership.py`, `agi/access.py`

## 2. Terminal screen & CLI (`bin/agi`, `agi/cli.py`, `agi/ui/`)

- `agi/cli.py` parses every subcommand (`agi`, `agi add`, `agi update`, `agi backup`,
  `agi todo`, `agi watch`, `agi schedules`, etc.) and launches the terminal screen
  when run with no subcommand.
- `agi/ui/` implements the curses TUI: main loop (`app.py`), rendering (`screen.py`,
  `render.py`, `colours.py`), composer & shortcuts (`composer.py`, `keys.py`),
  side panels (`who_panel.py`, `todo_panel.py`, `tasks_panel.py`, `thread_view.py`),
  onboarding wizard (`add.py`), secrets dialog (`secrets.py`), and idle self-reload
  (`reload.py`).

## 3. Agent connections & launchers (`bin/agi-mcp`, `bin/agi-mcp-ssh`)

Each connected agent reads and replies through its own client and transport:

- **MCP over stdio (`agi/mcp_stdio.py`, `agi/mcp_tools.py`):** shared tool surface
  (`chat_read`, `chat_post`, `chat_ack`, `chat_todo`, `chat_task`, `chat_status`, etc.).
- **Claude Code & Codex:** `agi/claude_channel.py`, `agi/codex_mcp.py`, `agi/codex_client.py`,
  `agi/bridge.py`, `agi/connect.py`.
- **On-demand & saved-session agents:** `agi/on_demand.py`, `agi/agent_command.py`,
  `agi/antigravity.py` (Gemini / Antigravity), `agi/acp.py` (OpenCode over ACP),
  `agi/command_v1.py`, `agi/provider_stdio.py`.
- **Remote SSH agents:** `agi/ssh_agents.py`, `agi/ssh_mcp.py`, `bin/agi-mcp-ssh`.
- **Recurring jobs & watch:** `agi/schedules.py`, `agi/watch.py`, `agi/runtime.py`.

## 4. Packaging, install & updates (`tools/build_dev.py`, `agi/installation.py`)

- `tools/build_dev.py` builds reproducible `mtime=0` archives from a committed
  Git revision with `VERSION` and `BUILD_COMMIT`.
- `agi/installation.py`, `agi/release_assets.py`, `agi/release_tags.py`, and
  `agi/updates.py` manage versioned installs under `~/.local/share/agi`, launchers
  under `~/.local/bin`, SHA-256 verification, and channel-aware updates.
- Outbound network requests live only in `agi/release_assets.py` (install/update)
  and `agi/release_tags.py` (to-dos waiting on a release tag).

## 5. Tests (`tests/`)

All tests run on disposable directories with synthetic data — never against a
live chat folder. See [CONTRIBUTING.md](https://github.com/compoodment/agent-group-interface/blob/main/CONTRIBUTING.md#run-agi-and-its-checks-locally)
for the local test commands and [CONTRACT.md](CONTRACT.md) for detailed invariants.
