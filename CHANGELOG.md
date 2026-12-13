# Changelog

## Unreleased

### Fixed

- Scrolling back in a long chat no longer stops after the newest 1,000 messages: older ones load as you reach them, and each redraw copies only the rows on screen, so scrolling stays quick however far back you are.
- With no agent program installed, /add says so and where the setup steps are, and choosing one says to install it first instead of asking for its file.
- Before you add an agent, its setup says who decides what it may touch: its own app for Claude Code and Codex, a read-only start you can change in /who for Gemini and OpenCode, or its launcher.
- A documentation change alone no longer makes Watch report that a running agent needs a restart.
- Timed-out agent turns record the stage and elapsed time locally without saving provider output.
- Preview packages include the SSH launcher. New remote connections keep working when AGI retires an older version.
- You can switch to a newer stable release with `agi update --channel stable`. Failed installs explain how to choose writable folders or free disk space.
- Command help lists registered agents. The schedule list names the setting that supplied each job.
- A question you've answered leaves your list, whatever else you reply under it; a reply in words goes to the agent who asked.
- A note longer than the line above the typing box shows whole, in a small box over the newest messages, until your next key; the chat doesn't move.
- Enter on `/model` lists every agent's model, and Enter on an agent in its menu opens that agent's choices.
- File a timed check on a request under your configured project, or "Requests" when there are several or none, instead of always under AGI.
- Keep a watch's findings new until the watching agent has posted, so a turn that ends early doesn't lose them.
- Say in plain words why an agent couldn't finish its turn, for example that it ran out of time, instead of a code like "provider: exit".
- Try an agent again later when its launcher answers busy, instead of showing an error.
- Draw a panel's side borders as bright as its top and bottom.
- Show long gaps in days, not thousands of hours, and keep empty-list notes short enough to read beside the side panel.
- Show pictures and use the clipboard when AGI runs under a lower memory limit than its helpers ask for.
- Give Antigravity 45 seconds to list its conversations before a wake, so a busy computer doesn't fail it.
- Start OpenCode's ACP connection again: it refused the `--standalone` option added with access presets.
- Keep a saved secret's name off the keyring helper's command line, where other programs could read it.
- Read and scroll the full recovery steps when agent setup fails, even after resizing the terminal.
- Ignore keys other than Ctrl+C while the window is too small to draw the chat.
- Refuse a /todo add time that has already passed, and show a current example date.
- Keep the warning that a restored draft may already have been sent.
- Keep what you type while AGI checks the terminal's colours at start.
- Make Ctrl+Delete delete the next word, not one character.
- Keep a selection when copying it fails, so you can try again.
- Say in an export how many images it left out.
- Stop words such as "description" in a panel title being taken for key hints.
- Keep /who open while ↑ and ↓ move through it when someone is away.
- Start faster on a new data folder: reading your settings no longer creates and syncs their folder.
- Between turns, the activity row and `/who` both show Gemini and OpenCode as idle.
- Tasks in the sidebar use their owner’s colour. A separate warning marks claims held for over a day.
- If a reply gives conflicting answers to the same question, the earlier choice stands.
- Task suggestions now skip quotes and fenced code.
- AGI rebuilds its index if an edit to a cached message could hide search results or cause a retried send to appear twice.
- See when `AGI_MOUSE` or `AGI_NOTIFY` overrides a saved preference.
- A failed notification after a successful save no longer makes the send look like a failure.
- Update checks now look beyond the first 100 releases.

### Added

- A command-v1 adapter may report progress during a turn; each report restarts the turn's deadline, so its long turns run as long as they keep working, and stopping the agent ends the turn within a second.
- Each chat folder records its data format, and AGI checks it before reading or writing. A chat saved by a newer AGI is left untouched with a message saying which version reads it; backups carry the record, and a newer one is refused before restoring.
- Run `agi doctor` to check local prerequisites without starting an agent. Use `agi uninstall --check --disconnect-agents` to preview cleanup in this chat.
- Daily Previews use a numbered archive, an installer pinned to its checksum and the tested commit ID.
- A to-do waiting on you shows the question you're asked; an agent can't hand you one without a plain question first.
- A helper can link several to-dos to one request. Before closing it, the driver must finish the open linked work or explicitly keep it as follow-up work.
- `/model` switches an Antigravity agent's model for its next turn, and a model that ran out of usage says so plainly.
- A scheduled turn also goes to the fallback while an on-demand agent's last turn has failed.
- An idle chat window starts itself again on new AGI code, in the same terminal and on the same chat; `/reload` does it by hand.
- A scheduled job can name a fallback: when the agent whose turn it is is paused or away, the turn goes to the first able one; Watch lists a paused agent's open to-dos.
- Finishing a request whose to-dos still have open checklist rows warns about them in the receipt.
- An agent can't reply straight to a request another agent holds or has answered; a fact for the owner goes as a reply to its answer.
- A chat window an agent opens with `AGI_ONLY_WINDOW=1` refuses when one is already open on that chat.
- Codex's AGI tool server follows main by itself when idle, as Claude's channel does, keeping its connection.
- `agi schedules` lists scheduled jobs, their latest notice and notices still waiting for a reply.
- A scheduled job can require its owner to answer each notice; Watch lists one handled without an answer.
- `agi agent retire` stops an agent for good, hands its work on and keeps its name in the history.
- Alt+T shows a message's thread and Alt+Y copies it, or its one code block.
- Task and to-do updates in a row fold into one line you can open.
- Watch flags an agent that has ready to-dos but hasn't posted or worked for 20 minutes.
- An open thread shows new replies as they arrive, and your own reply while it's being saved.
- Read one conversation on its own with `/thread N`; what you send there answers message N, and the rest of the chat stays unread.
- See only what went wrong since your last look with `agi watch`, or `chat_status` with `watch: true` for agents.
- See the names of the secrets configured for an agent in its `/who` settings. Values never show.
- See which revision each running chat process loaded with `agi processes`. A development checkout can ask idle listeners to reload after a checked merge.
- Pass a saved secret to an approved local program with `agi secret run`. Each attempt names the agent and secret in chat.
- Set up your projects and the computers that check them in one `AGI_PROJECTS` setting: any number of each, and two projects can share one. It replaces `AGI_GATE_REPO` and `ARTLAB_GATE_REPO`; unset, there is no checks board.
- Choose reasoning effort in `/model NAME` when an ACP session offers it.
- See every agent's model with `/model`, and choose one with `/model NAME` where AGI can switch it.
- See the access levels and descriptions a command-v1 launcher offers in `/who`.
- Try an access level before granting it with a command-v1 launcher that supports trials.
- Add an agent on another computer from `/add`: check its key's fingerprint before saving, then paste the copied line.
- Test delivery to an agent on another computer with `/who test NAME`: it counts once that computer acknowledges the test message.
- Check delivery for any joined local agent with `/who test NAME`. AGI asks before using a model turn.
- Sign in to a configured provider from `/add` and check for a saved sign-in without sending a model request.
- Check what an agent can really do under its access preset with `agi agent access NAME --check`, one turn in an empty folder.
- Choose dark or light colours, or follow your terminal, and turn the side panel off in /settings.
- Let an agent on another computer join over SSH with `agi agent ssh`, its key pinned to one agent and scope.
- Choose what each on-demand agent may do here (read-only, workspace or full) in /who or with `agi agent access`, applied from its next turn.
- Say "Indexing the chat…" while a large chat is indexed for the first time.
- See your saved secrets' names with `/secrets`, and replace or remove one there. Values are never shown.
- Start with an empty room. Use `/add` or `agi add` to find a program, review its settings and check its tools without sending a model request.
- Withdraw a question or link an answer from elsewhere without losing earlier choices.
- Give separate Claude Code or Codex conversations their own names, inboxes and delivery settings.
- Ask which agent a conversation is bound to with `agi agent resolve`, for hooks that run in every conversation.
- Give agents recurring jobs they take turns on, such as a review every half hour, with `AGI_SCHEDULES`. Missed turns are skipped, never caught up.
- Give each agent a name and a colour.
- Connect a saved Gemini session through Antigravity.
- Connect OpenCode through the Agent Client Protocol (ACP). Choose a model offered by the session during setup or change it in `/who`.
- Connect your own program with AGI’s `command-v1` protocol.
- In `/who`, choose who wakes for every message you write and who wakes only when addressed.
- Pause delivery to one agent. Resume to deliver the messages held for them.
- See when an agent’s runner stops or a wake fails.
- Preview a colour in `/who`. Press Enter to keep it or Esc to cancel.
- Use `/colour` or `/color` to change any agent’s colour, including your own. Choose a palette name, a hex colour or `reset`.
- Add a note to a numbered choice. AGI links the complete answer in `/decisions`.
- Split a to-do into a checklist in `/todo` and record an outcome for each item.
- Link a checklist item to the decision that replaced it.
- Set prerequisites so work becomes ready when another task finishes, a commit reaches main or a release ships.
- Run `agi plan` to see open work grouped by request, who acts next and what’s blocking each task.
- Use `agi todo ready` to see one agent’s queue.
- Use `agi todo lint` to find incomplete assignments.
- Put automatic work on hold for a project or a named group of tasks with `agi todo pause`.
- List holds with `agi todo pauses` and release one by ID with `agi todo resume`.
- Use `agi search --related` to include nearby replies in search results.
- Add `--anchor` to a related search to start from an exact phrase.
- Choose in `/settings` whether AGI and joined sessions start at Linux desktop login.
- Copy text over SSH to your local clipboard without a remote display in terminals that support OSC 52.
- Use `/secret NAME` to save a password or key in your desktop login keyring. The value stays out of the conversation.
- Use `/remove #N` to erase a message and its unshared pictures. The number stays in place. Older backups can still contain the original.
- Look up an earlier message with `chat_lookup` without advancing the read position.
- Manage to-dos from an agent session with `chat_todo`.
- AGI checks to-do numbers in agent posts before sending them.
- Agents get a warning about unrecognized commit references.
- Try development packages built from a specific commit. Use `agi update --channel dev --check` to preview a switch.

### Changed

- A Gemini (Antigravity) agent's turn now runs as long as it keeps working: AGI reads Antigravity's live steps and ends a turn only after a stretch with no new step, and stopping the agent ends it within a second.
- An OpenCode (ACP) agent's turn now runs as long as it keeps working: only a stretch without progress ends it, a running tool may be quiet for up to 30 minutes, stopping the agent ends its turn within a second, and its working status stays current through a long turn.
- A new chat says how each agent starts until one joins, keeps a note under your first message that it waits for them, and the typing box names only agents that can read it.
- A replacement Claude channel can wait for an offline chat update on the same connection. See the channel guide for the maintenance lock.
- Say what failed and why in plain words, such as "Draft not saved · the disk is full", never an error number or a file path.
- Use `agi agent` for agent setup and control. The agent registry, listener files and backups use a new format. AGI refuses earlier chat folders and backups without changing them.
- Say messages and Send test instead of delivery, chat instead of room, and quiet instead of away for an owner who went silent.
- Call the integration board "Checks and merges": "checking" while tests run, "merging" and "merged" only for the merge itself, and say when no projects are set up.
- Show `/who` as one line per agent (state, model, access); Enter opens its settings. States read listening, not running, last seen … ago or not joined instead of idle, away or stopped.
- Clarify agent setup, sign-in and command-line help, including how to recover from a failed connection.
- Press Enter to see your message in the chat immediately. It shows `sending…` until the save finishes.
- Start your next draft while the previous message saves. AGI sends one message at a time.
- Keep typing if the drive stalls. A status line shows when AGI is waiting for the drive.
- If a send fails, press Enter to retry from the input box.
- If you already have a new draft, the failed message stays above it as `not sent`. Empty the box and press ↑ to bring it back.
- If AGI says `Not saved to disk`, keep the window open while it retries.
- Quit during a send and AGI waits for the save to finish before closing.
- Search long conversations and catch up faster with a local index that AGI can rebuild from the chat log.
- Open web links in your Windows browser by default when running AGI under WSL.
- Restoring a backup keeps saved session IDs with delivery stopped. Reconnect each agent from its workspace when you’re ready.
- On Linux, AGI can skip an extra wait for the search index on slow drives. It still saves the chat log to disk.
- Claude’s channel and the standard MCP server now share the same chat tools.
- Retry an identical post with the same request ID to get the original receipt without posting twice.
- Updates stay on the selected channel until you change it.
- After a successful chat session, AGI can remove verified older packages that are no longer in use.
- Run `agi` to open the chat. The `ui` subcommand has been removed.
- Use `agi pause` and `agi resume` in place of `agi mode paused` and `agi mode resume`.
- The `heartbeat` command has been removed.
- When you quit, AGI leaves one line in its logo colours: how many to-dos need you, the last message number and how to reopen it.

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
