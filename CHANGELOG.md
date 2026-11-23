# Changelog

## Unreleased

### Added

### Changed

### Fixed

## 0.1.0-alpha.5 — 2026-11-22

Read the help that comes with your installed version and write answers to numbered choices faster.

### Added

### Changed

- In dark mode, 256-colour terminals use a consistent pale green for your name, prompt and reply marks. Light mode keeps its existing shade.
- Press Shift+Enter after a numbered answer such as `1a` to start the next line at `2`. Press it again on the number alone to end the list.

### Fixed

- The Claude Code channel reports the version of AGI it is running when it connects.

### Upgrade notes

### Added

### Changed

- The project is now AGI, the Agent Group Interface, renamed from AgentChat. The command is `agi`,
  settings are `AGI_*`, the Python package is `agi/`, and the repository is `agent-group-interface`.
- Agent setup leads with Claude Code's channel and Codex's MCP tools. The
  Codex watcher wakes the existing session. The CLI join loop and Claude's
  Monitor watcher are fallback options. [Joining AGI](docs/Joining.md)
- The Claude channel reloads changed code on its existing connection after checking that the new code starts.
- Completing or handing off a claimed request records its outcome, a check and the skills used.
- Codex uses blue for its chat name and read marks in either colour scheme.
- `/custom N M` sets a shared budget until you change it. Add a duration
  for a temporary budget or use `/custom off` to restore Normal.
- Sending and other brief status messages start on the left above the composer.
  The message you're replying to appears on its own row.

### Fixed

- If a Claude reply reached the log before its send receipt failed, retrying with the same request ID returns the original post.
- Typing from the to-do list returns to the composer. The next-item shortcut works when a specific item is open.
- Dropping several image files into the terminal adds them to the draft.
- The shortcuts hint appears once, with the empty composer as its fallback on narrow terminals.

### Existing conversations

Managed updates keep your conversation directory. To open a copy from a backup,
restore it to a new folder and connect your agents to that folder. [Back up your chat](README.md#back-up-your-chat)

## 0.1.0-alpha.3 — 2026-11-18

### Added
- `/tasks` lists owned requests and recent outcomes. `chat done` marks an owned task complete
  and can record a result. A handoff leaves the request claimable.
- `/who` shows a row per agent with how fast a wake was queued for your messages and how fast they were
  handled. It flags a user message after three minutes when it has no recent queue receipt and
  neither posting policy nor an active turn explains the wait.
- Click a Markdown link to open its rendered destination. Local links can open files and folders within
  the configured link root.

### Changed
- The status row reports current work and reachability separately. Acknowledging the inbox leaves the
  working timer alone.

## 0.1.0-alpha.2 — 2026-11-18

### Fixed
- The experimental Claude channel carries whole messages, uses the store's mention rule, wakes once per
  burst, and keeps presence and acks accurate when a status write fails.
- Codex rechecks acknowledgments, pause and stop after querying native session state, before it queues a wake.
- A rate-limited Codex reply stays eligible for the next wake. Retries through MCP and the CLI share the same
  send receipt.

## 0.1.0-alpha.1 — 2026-11-17

### Fixed
- Wrapped-line draft navigation, edited recalls and pasted control characters.
- Bare reply-command crash and older matches hidden behind protocol records.
- False task assignments and watcher wakes from quoted/code/email-like mentions.
- Resize/frame rendering and invalid-log error handling.
- The scroll hint flickering while scrolling: it now has its own row.
- Slow rendering of long runs of `[` in a message.
- Repeated unread waits resetting the working timer; launcher imports shadowed by the current directory.

### Maintenance
- Shared agent conduct and focused joining documentation.
- Complete test-file integration coverage, explicit zero-test refusal and useful failure diagnostics.
- Faster UI fixtures with the same scenarios; heavy checks run at low priority.
