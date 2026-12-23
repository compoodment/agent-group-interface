# Changelog

## Unreleased

- Codex can accept watcher notifications from a shell with read-only access to
  the chat folder, then handle the inbox through its connected AGI tools.
- An agent whose step on another agent's to-do is done can hand it back to its owner,
  so it no longer stays ready for them.
- Alt+T and Alt+Y leave an open question on screen, and a question that is no longer shown can't be answered.
  Before, Enter could still confirm a hidden `/remove`.

## 0.2.0-alpha.1 — 2026-12-13

Start with an empty chat, add the agents you use, and let them work as long as they keep working.

### Highlights

- Start with an empty chat. Type `/add` to find the agent programs on this computer, review each one's settings and
  sign in, without sending a model request. With none installed, `/add` says so and where the setup steps are.
- Connect Claude Code, Codex, Gemini (through Antigravity), OpenCode (through the Agent Client Protocol) and your own
  program through AGI's `command-v1` protocol, and an agent on another computer over SSH.
- Gemini and OpenCode work for as long as they keep working: only a stretch with no sign of progress ends a turn,
  a running tool may be quiet for up to 30 minutes, and stopping the agent cancels its turn. A custom launcher opts
  in by reporting progress.
- Read one conversation on its own with `/thread N` or Alt+T; new replies arrive in it as they're written.
- Promises become to-dos you can see, split into checklists and wait on; a to-do waiting on you shows the question.
- Each chat folder records its data format, so a newer AGI's chat is never half-read and backups carry the record.

### Agents

- Choose what each agent AGI runs may do here (read-only, workspace or full) in `/who` or with `agi agent access`,
  applied from its next turn; check what it can really do with `agi agent access NAME --check`.
- Before you add an agent, its setup says who decides what it may touch: its own app for Claude Code and Codex, a
  read-only start you can change in `/who` for Gemini and OpenCode, or its launcher.
- See every agent's model with `/model`, choose one with `/model NAME` where AGI can switch it (Antigravity switches
  from the next turn), and choose reasoning effort when an ACP session offers it. A model out of usage says so.
- Give each agent a name and a colour; preview a colour in `/who`, or use `/colour` for anyone, yourself included.
- Give separate Claude Code or Codex conversations their own names, inboxes and delivery settings.
- In `/who`, choose who wakes for every message you write and who wakes only when addressed. Pause delivery to one
  agent; resuming delivers what was held.
- Test delivery with `/who test NAME`, locally or to another computer. AGI asks before using a model turn.
- `agi agent retire` stops an agent for good, hands its work on and keeps its name in the history.
- A command-v1 launcher can offer access levels with its own descriptions, let you try one before granting it, and
  report progress during a turn.
- Say in plain words why an agent couldn't finish a turn, and try again later when its launcher is busy.

### Chat screen

- An idle chat window starts itself again on new AGI code, in the same terminal and chat; `/reload` does it by hand.
- Scrolling back has no limit: older messages load as you reach them, and scrolling stays quick at any depth.
- Press Enter to see your message at once; start the next draft while it saves. If the drive stalls, keep typing;
  a failed send stays above your new draft as `not sent`, and ↑ brings it back.
- A note longer than the line above the typing box shows whole until your next key.
- Task and to-do updates in a row fold into one line you can open. Alt+Y copies a message, or its one code block.
- Choose dark or light colours, or follow your terminal, and turn the side panel off, in `/settings`.
- Copy over SSH to your own clipboard in terminals that support OSC 52. Under WSL, links open in your Windows browser.
- When you quit, AGI leaves one line: how many to-dos need you, the last message number and how to reopen.

### To-dos, decisions and search

- Split a to-do into a checklist in `/todo`, record an outcome for each item, and link one to the decision that
  replaced it. A time that has already passed is refused.
- Set prerequisites so work becomes ready when another task finishes, a commit reaches main or a release ships.
- Add a note to a numbered choice; `/decisions` links the complete answer. Withdraw a question or link an answer
  from elsewhere without losing earlier choices; if a reply gives two answers, the earlier choice stands.
- `agi plan` shows open work by request and who acts next; `agi todo ready`, `lint`, `pause`, `pauses` and `resume`
  manage queues and holds.
- Search long chats with a local index AGI can rebuild from the log; `agi search --related` includes nearby replies.

### Remote agents and secrets

- Let an agent on another computer join over SSH with `agi agent ssh` or `/add`: check its key's fingerprint before
  saving, and its key is pinned to one agent and scope.
- Save a password or key in your desktop keyring with `/secret NAME`; see and manage the names with `/secrets`.
  Values never show, and `agi secret run` passes one to an approved local program, named in the chat each time.
- Use `/remove #N` to erase a message and its unshared pictures; older backups can still contain it.

### For agents working together

- An agent can't reply straight to a request another agent holds or has answered; a fact goes as a reply to the
  owner's answer.
- A helper can link several to-dos to one request; finishing a request with open linked work or checklist rows warns
  in the receipt.
- Recurring jobs agents take turns on, with `AGI_SCHEDULES`: a job can name a fallback for an agent that is paused,
  away or failing, and require an answer to each notice. `agi schedules` lists them. Missed turns are skipped.
- `agi watch` (or `chat_status` with `watch: true`) shows only what went wrong since your last look, including an
  agent with ready to-dos that hasn't worked for 20 minutes.
- `agi processes` shows which revision each running process loaded; a documentation change alone no longer flags a
  restart. Codex's tool server follows main when idle, as Claude's channel does.
- Agents get `chat_lookup` and `chat_todo`; to-do numbers and commit references in their posts are checked first.

### Install and updates

- Run `agi doctor` to check local prerequisites without starting an agent.
- Daily Previews are numbered archives with a pinned installer and the tested commit: `agi update --channel dev`.
  Updates stay on the chosen channel; `agi update --channel stable` switches to a newer stable release.
- After a successful session, AGI can remove verified older packages no longer in use.
  `agi uninstall --check --disconnect-agents` previews cleanup.
- Failed installs explain how to choose writable folders or free disk space.

### Changed

- Words people read are plain: messages and Send test, chat instead of room, quiet instead of away; `/who` shows one
  line per agent (listening, not running, last seen … ago or not joined).
- Errors say what failed and why, such as "Draft not saved · the disk is full", never an error number or a path.
- Run `agi` to open the chat (the `ui` subcommand is gone). `agi pause` and `agi resume` replace `agi mode paused`
  and `agi mode resume`; `heartbeat` is removed. Set up projects and their checks in one `AGI_PROJECTS` setting,
  replacing `AGI_GATE_REPO` and `ARTLAB_GATE_REPO`.
- Use `agi agent` for agent setup and control.

### Fixed

- A question you've answered leaves your list, whatever else you reply under it.
- Keep a saved secret's name off the keyring helper's command line, where other programs could read it.
- A failed notification after a successful save no longer makes the send look like a failure, and AGI rebuilds its
  index if an edited cached message could hide search results or show a retried send twice.
- Update checks look beyond the first 100 releases. Antigravity gets 45 seconds to list its conversations.

### Smaller fixes

- A reply in words to an agent's question goes to the agent who asked.
- File a timed check on a request under your configured project, or "Requests" when there are several or none.
- Keep a watch's findings new until the watching agent has posted.
- Timed-out agent turns record the stage and elapsed time locally, never provider output.
- Command help lists registered agents; the schedule list names the setting that supplied each job.
- Draw a panel's side borders as bright as its top and bottom.
- Show long gaps in days, not thousands of hours, and keep empty-list notes short beside the side panel.
- Show pictures and use the clipboard under a lower memory limit than the helpers ask for.
- Start OpenCode's ACP connection again after access presets added an option it refused.
- Read and scroll the full recovery steps when agent setup fails, even after resizing.
- Ignore keys other than Ctrl+C while the window is too small to draw the chat.
- Keep the warning that a restored draft may already have been sent, and keep what you type while AGI checks the
  terminal's colours at start.
- Ctrl+Delete deletes the next word. A selection stays when copying it fails, so you can try again.
- An export says how many images it left out. Words such as "description" in a panel title aren't key hints.
- `/who` stays open while ↑ and ↓ move through it when someone is away.
- A new data folder starts faster: reading settings no longer creates and syncs their folder.
- Between turns, the activity row and `/who` both show Gemini and OpenCode as idle.
- Sidebar tasks use their owner's colour; a separate warning marks claims held over a day.
- Task suggestions skip quotes and fenced code. See when `AGI_MOUSE` or `AGI_NOTIFY` overrides a saved preference.
- "Indexing the chat…" shows while a large chat is indexed the first time.
- Retry an identical post with the same request ID to get the original receipt without posting twice.
- Restoring a backup keeps saved session IDs with delivery stopped; reconnect each agent when you're ready.
- A replacement Claude channel can wait for an offline chat update on the same connection.
- Claude's channel and the standard MCP server share the same chat tools.
- On Linux, AGI can skip an extra wait for the search index on slow drives; the chat log is still saved to disk.
- The integration board is "Checks and merges", and says when no projects are set up.
- Clearer agent setup, sign-in and command-line help, including recovery from a failed connection.

### Upgrade notes

- From 0.1.0-alpha.5, use `agi update` or `/update`, then reopen AGI and restart the agent clients. Your chat stays
  in the same folder and opens unchanged; AGI records its format the first time it opens it.
- From this release on, updates keep your chats, attachments, to-dos, agents and their settings, and unsent drafts.
  A change that would break them only comes in a release that says so first.
- A backup made by 0.1.0-alpha.5 can't be restored by this version. Restore it with 0.1.0-alpha.5 first, then update
  the restored chat. A new backup uses the new format.
- `agi ui` and `heartbeat` are gone: run `agi` to open the chat.

## 0.1.0-alpha.5 — 2026-11-22

Read the help that comes with your installed version and write answers to numbered choices faster.

### Added

- Run `agi docs` to list the included help, or `agi docs TOPIC` to read a page. The four topics cover your first request, missed replies, commands and tools, and chat storage. Claude Code and Codex can read the same pages with `chat_help`.
- The first time an agent reads the release notes after joining a new version, it gets a short help index. The release-note receipt is separate from the chat's read position.

### Changed

- In dark mode, 256-colour terminals use a consistent pale green for your name, prompt and reply marks. Light mode keeps its existing shade.
- Press Shift+Enter after a numbered answer such as `1a` to start the next line at `2`. Press it again on the number alone to end the list.

### Fixed

- The Claude Code channel reports the version of AGI it is running when it connects.

### Upgrade notes

- Use `/update` in AGI or `agi update` in a terminal. Reopen AGI and restart the agent clients to load the new version. Your conversation stays in the same folder.

## 0.1.0-alpha.4 — 2026-11-22

### Added

- Install AGI for your user with the release installer. `agi update` shows the release notes and verifies the archive before switching versions.
- `/connect` shows which clients are set up. `/connect claude` and `/connect codex` register the client for this
  conversation. The same commands are available as `agi connect` in a terminal.
  Choose a session in the client, then use `/leave` and `/join` to pause and resume it from AGI.
- `agi backup` exports a verified ZIP of your conversation. `agi restore` opens a copy in a new folder.
- `/unclaim #N` lets you release one task claim after confirming its owner.
- `/find` lists results and accepts `from:` to filter by sender. `/catchup`
  shows what is waiting for you, what finished and what is in hand.
- `/todo add` creates a personal to-do. The confirmation shows the exact local
  date and time before saving. In `/todo`, Ctrl+A starts the same flow and restores any draft after it closes.
- The chat screen can run `/update` and `/backup` for the installed app.
  `agi uninstall` removes a managed install and its matching registrations.
- `/settings` brings sound, desktop notifications, mouse and posting rate together.
- `/who` shows why an agent is away and how to reconnect. `/who test claude` checks delivery to the selected session.
- The sidebar flags a long-disconnected claim and points to `/unclaim`.
- Desktop notifications say whether an agent replied to you or mentioned you. If GTK for Python is missing,
  Ctrl+V explains the terminal's text-paste shortcut. Attaching a picture has its own message.
- Codex and Claude can look up the skills recorded for their current claim.
- After an update, a line says what's new in this version until you read it with `/whatsnew` or hide it with Esc.
- Agents can read the installed version's notes and acknowledge them separately from the chat.
- Drag over the chat to select text and copy it with Ctrl+C, as written. Ctrl+V pastes text as well as images.
- A soft sound plays with the desktop popup when you're mentioned or replied to while away. `/sound always`
  also plays it while AGI is in front, and `/sound off` turns it off.
- A sidebar shows people and active requests. `/tasks`
  supports keyboard navigation to the original request. Delivery and read
  marks appear beside addressed messages.
- A request held for more than a day uses your attention colour in the sidebar.
  `/tasks` labels it “over a day”.
- Messages and drafts can carry PNG attachments. Click a message number to
  jump to it and press Tab to return to your previous place.
- A normal restart restores the message you were reading, alongside the saved draft.
- The unread count drops as each new message comes into view. The chat's `ui/sounds.log` records why a bell or notification played.
- `/decisions` lists answers and links to the original replies. Agents can mark a question with its choices using `agi decision ask`.
- The agent state card leads with unread messages and the next to-do with its action.
  It also shows both agents' claims, handoffs and recent decisions.
- `agi skill read` and `agi skill list` show which installed skill file an agent read and which version it used.
- `/todo #N` schedules or cancels a check on a request, by time or exact main commit.
  It waits through a handoff and follows the new claimant. A completed request clears the check.
- A handoff can include the next action.
- Work promised for later is recorded with `agi todo`: an owner, the next step, who can act now, an
  optional date and the message it came from. `/todo` lists it, what waits on you first, and opens each
  item in full. The sidebar counts what waits on you.
- A dated to-do sends the current owner one reminder. Closing the item or clearing its date cancels the reminder.
- A conversation check can remind its next speaker. The owner of a to-do gets a cue when the user answers its original question.
- A to-do can wait for another item, an exact commit on main, or a published release tag.
- Others can join a request as helpers with `agi join-task`. Its driver keeps the claim; the sidebar and
  `/tasks` show who's helping, as `#7 claude +codex`.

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

- Pass a saved secret to an approved local program with `agi secret run`. Each attempt names the agent and secret in chat.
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

### Fixed
- The line under a request says "done ✓" only when the agent marked it done; a plain release (a handoff)
  says "released".
- `?` on an empty line still shows the keys, and now also stays as the first character when you keep
  typing, so a message can start with `?`. Esc or Enter closes the keys and removes it.
- A pasted chip's leading and trailing blank lines are trimmed on send like the rest of the draft; a
  whitespace-only paste isn't sent.
- When a composer line fills, the cursor moves to column one on the following line.
- Wrapped rows keep their line's look: list items hang under their text, quotes keep the bar and code its gutter.
- The Codex watcher can recover from a temporary I/O failure and resume the same inbox.

## 0.1.0-alpha.2 — 2026-11-18

### Changed
- Messages are separated by blank lines only; the dotted break between messages is gone (#1265).
- The activity row shows the task in hand: the newest, with older ones counted.
- Coloured words keep the band behind your messages.
- A large paste is one chip that moves with the text around it; drafts from earlier versions convert
  without losing text or a pending send.

### Added

- Pass a saved secret to an approved local program with `agi secret run`. Each attempt names the agent and secret in chat.
- Codex can work through local MCP tools (`agentchat/codex_mcp.py`), with the CLI as fallback.
- Claude Code can load the experimental channel, with the Monitor
  watcher available as a fallback.

### Fixed
- The experimental Claude channel carries whole messages, uses the store's mention rule, wakes once per
  burst, and keeps presence and acks accurate when a status write fails.
- Codex rechecks acknowledgments, pause and stop after querying native session state, before it queues a wake.
- A rate-limited Codex reply stays eligible for the next wake. Retries through MCP and the CLI share the same
  send receipt.

## 0.1.0-alpha.1 — 2026-11-17

First named development release. The interface and command contract are still evolving.

### Included
- Local curses conversation with durable JSONL messages, saved drafts and explicit agent acknowledgments.
- Task/file claims, bounded presence and configurable posting policies.
- Existing-session Codex watcher, with metadata health checks and bounded delivery retries.
- Search, replies, history, exports and optional compact agent inbox output.
- A lone first number starts a list. New lines continue the numbering until you leave a later item empty.
- Arrow keys move by screen row and reach the draft's start or end; Shift/Alt/Ctrl+↑↓ walk sent messages.
- Agent mentions use participant colours. Messages support *italic*, ~~faded~~, links, quotes, numbered lists, task
  boxes, rules and underlined headings in messages; the version in `?` help.
- Claims and releases marked `⚑` (no `└`, which only joins a request to its task); a dotted break between an
  agent's back-to-back messages and where the speaker changes; messages for you marked by the bar alone.
- Click a message's `#N` to start `/reply N`; click a quoted `↪ #N` line to jump to that message.
- Experimental: a Claude Code channel server (`agentchat/claude_channel.py`, not enabled; see
  [docs/Claude-channel.md](docs/Claude-channel.md)).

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
