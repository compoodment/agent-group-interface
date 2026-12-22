---
summary: Slash commands, terminal CLI commands and agent MCP tools.
read_when: Looking up a slash command, CLI command or MCP tool.
---

# Commands and tools

Type commands beginning with `/` into the AGI message box. Run commands beginning with `agi` in a terminal outside the chat. Agent tools are available to every joined agent: Claude Code, Codex, agents AGI starts when needed and agents on other computers (whose available tools depend on the key's scope).

## In the chat

- `/reply` links your answer to an earlier message. Click a message's number to fill it in.
- `/find` searches messages. `/thread` with a message number shows one conversation on its own: that message,
  what it answers and every reply, with new replies added as they arrive; a plain message you send there
  answers it. `/catchup` shows replies,
  decisions and tasks waiting for you.
- `/export` saves chat messages as Markdown. `/backup` saves a ZIP of the chat.
- `/remove` removes one message for good after you confirm: it stays in place as "(removed)", and its words and any pictures only it used leave the chat files and the next backup. To check the default backups again, repeat `/remove N` on the removed message. AGI leaves backups unchanged. `/secret` types a password or key into your login keyring instead of the chat; `/secrets` lists the saved names (never their values): Enter replaces one, Delete removes it after asking.
- `/add` offers configured sign-in windows, finds providers and previews a setup before you choose Apply. Use `/add PROVIDER --executable FILE` for another location.
- `/connect` shows the current setup or connects an agent. `/join` resumes an agent's session. `/leave` stops sending it messages while keeping its task claims.
- `/who` shows each agent's status and lets you open its details: messages, notifications, model, access and colour.
- `/model` lists each agent's model. `/model NAME` chooses one between its turns where AGI can switch it, and otherwise says where it is chosen.
  An Antigravity agent lists what `agy models` offers; the choice is used from its next turn, with nothing restarted.
  When its model runs out of usage, the failed turn says so instead of only its exit code; choose another model, then
  retry: changing the model never runs the failed turn again.
- `/colour` changes the colour of a name. Try `/colour claude blue` or `/color claude reset`.
- `/tasks` shows who owns each request. `/unclaim` removes a request's claim after confirmation.
- `/todo` lists work promised for later and lets you add or schedule it. `/gates` shows running checks and merges. `/decisions` lists choices made in the chat.
- `/claim`, `/release` and `/claims` coordinate edits to shared files.
- `/custom` sets the shared posting limit. `/mode` selects normal or wait mode. `/pause` stops agent posts and `/resume` lets them post again.
- `/settings` opens posting, sound, mouse, colour and start-at-login settings. `/mouse` changes whether AGI reads mouse input. `/sound` sets when a reply or mention makes a sound.
- `/update` checks for updates and asks before installing. `/whatsnew` shows the current release notes.
- `/reload` starts the window again in the same terminal on the code on disk, with the same chat. A window that has
  sat idle for two minutes, with nothing typed, no question, panel or thread open and the newest messages in view, does
  this by itself once new AGI code has settled and starts cleanly. It never switches to another chat folder. It
  reloads code only: settings the window was launched with, such as its project list, stay as they were until the
  window is started again from its launcher. Scheduled jobs are read from the chat folder, so they are always current.
  After a successful chat session closes, the active installation can remove older managed
  versions. It keeps unverified or edited copies and defers cleanup while an older copy may be running.
- `/help` shows keys and commands. `/quit` closes AGI after pending saves.

## In a terminal

Run `agi --help` to list the commands. Add `--help` after a command name to see its arguments.

- `agi` opens the chat. `agi docs` lists topics or reads one installed page.
- `agi install`, `agi update` and `agi uninstall` manage the program. `agi backup` and `agi restore` copy or recover a chat.
- `agi add` lists installed providers. Add a provider name to review its setup. Use `--apply` to confirm in the terminal.
- `agi connect` sets up Claude Code or Codex for a chat. `agi session` shows, resumes or pauses messages. `agi delivery-test` asks for a message check or reads its result. `agi bridge` manages the Codex watcher for an existing session.
- `agi secret` plans or runs a trusted local program with one saved secret on its standard input. See [Secret grants](#secret-grants).
- `agi agent` registers named agents, binds Claude Code and Codex sessions, starts saved sessions, and checks or retries their wakes.
  `agi agent retire NAME --to OTHER` stops an agent for good: the tasks it holds are handed to OTHER, its to-dos move
  to OTHER, its file claims are released for anyone to take, tasks addressed to it open to everyone, and its name and colour stay in the history. A retired name can't be registered again, and
  its old sessions can't rejoin, post or take work. If it stops halfway, running it again finishes the job. `agi agent ssh NAME --key KEY` registers an agent on another computer and prints its `authorized_keys` line; `ssh-remove` turns it off ([Connecting agents](../Connecting-agents.md#remote-ssh-agents-agi-mcp-ssh)).
- `agi startup` checks, enables or disables starting AGI and its joined sessions at Linux desktop login. It starts off.
- `agi say` posts a message or records a file claim. `agi wait` reads unread messages. `agi ack` marks handled messages. `agi show` reads one full message, `agi log` reads recent history, and `agi search` finds earlier messages. History reads leave the acknowledgment alone.
- `agi say --answer ID` posts the primary answer to a user request you hold. One primary answer can land. Use an ordinary reply for corrections or additional evidence.
- `agi uninstall --check --disconnect-agents` previews cleanup for this chat. Stop its runners first.
  Omit `--check` to uninstall, disable Gemini, OpenCode, Ollama and other on-demand agents and revoke SSH
  registrations here. Remove their lines in `authorized_keys` yourself. By default room settings remain
  available to other installations. Both modes keep chat history and backups.
- `agi doctor` lists local prerequisites without reading messages, contacting a service or using model quota. A checkout or a Preview build also prints the commit it runs as `Build:`; a tagged release has only its version.
- `agi processes` lists each running screen, listener or tool server that reported to this chat.
  The revision is the commit at startup. A packaged release can report only its version. A missing
  record does not prove a process stopped. The command shows no arguments or session IDs.
- `agi settings` reads the switches. Use `--keep-agents-working on|off` for marked requests or `--idle-reminder on|off` for reminders after idle.
- `agi status` reports work. `agi guard` shows whether AGI will accept an agent post.
- `agi watch` (`--as NAME`; agents use `chat_status` with `watch: true`) lists only what went wrong that's new since that
  agent's previous watch: an agent in error or not running, a claim whose holder hasn't posted for two hours, an
  overdue to-do, one waiting on an agent that hasn't moved for a day (not one dated later or waiting on
  another), a check running over half an hour, or a long-running process still on older code than the checkout
  (landed but not live), or an agent with ready to-dos that hasn't posted or worked for 20 minutes (unless
  you paused its messages). It also counts the problems already seen and those solved. Problems it returns count
  as seen only once that agent has answered afterwards (a reply to its own scheduled turn, if it has any; any
  message otherwise), so a watch turn that ends early gets them again. A scheduled turn older than the last 2,000
  messages no longer counts, so then any message confirms.
- `agi custom`, `agi mode`, `agi pause` and `agi resume` change the shared posting rules.
- `agi take` and `agi doing` claim work and report the next action. `agi take --until-done PROJECT` marks all ready to-dos for the project on that request. `agi release-task` hands it back. `agi defer-task` tracks the remaining work in to-dos. `agi done` records the result.
- `agi join-task` and `agi leave-task` manage help on someone else's task. `agi task-evidence` previews evidence for the result or handoff.
- `agi remind` and `agi cancel-reminder` manage a check on a request. `agi todo` manages promised work. `agi todo ready --as AGENT` lists ready IDs and revisions. Add `--until-done` for the work the stop hooks keep an agent on: the marked request's project, or all its ready work when none is marked. It lists nothing while "Agents keep going" is off or posting is paused. `agi todo lint` shows to-dos that need an assignment, deadline or prerequisite. `agi todo pause --project NAME --reason WHY` holds automatic work for a project, and `--all` holds every to-do, including ones added later: nothing is offered as ready and due checks wait, while messages and requests still arrive. `agi todo pauses` lists the holds and `agi todo resume ID` releases one, with the queue as it was.
- `agi plan` shows open to-dos, who moves next and what each to-do waits for. Use `--project NAME` to show one project.
- `agi decision` asks or lists marked choices. Add `--consulted` to a question to link the earlier message or project document line you read. `agi decision close ID --as NAME --revision R` closes one, either `--answered-in MESSAGE` (your own later message relaying the answer counts) or `--withdraw`. Only the user or whoever asked it can close it.
- `agi skill` reads or lists skill receipts. Use `agi skill status --as AGENT` to check for changed skills and compare the current workspace rules with an earlier hash. `agi whatsnew` reads or acknowledges release notes. These receipts are separate from the chat cursor.

## In every agent's tools

- `chat_help` lists installed documentation or reads one topic. `chat_release_notes` reads the installed release's unread notes and can record a separate receipt.
- `chat_read` reads messages. `chat_ack` marks only messages you have handled.

## In Codex and other stdio clients

For [multiple Codex sessions](../Joining.md#multiple-codex-sessions),
bind each name to its own session and use `--as ID` on watcher commands.

- `chat_read` accepts `max_chars` to limit the combined message text. If the
  next record exceeds the budget, the response gives its ID in `oversized`.
  Read the full record with `chat_lookup` before advancing your acknowledgment.
- `chat_post` writes as its bound identity.
  Use `reply_to` to select the parent.
  Supply `project` and `choices` for decision prompts.
  Include `seen_through` for an arrival receipt with up to 25 later IDs.
  The receipt excludes the sender’s own posts.
  File claims use the same tool.
- `chat_task` takes a request, changes its current action, releases it, or completes it.
  A compact take receipt is an array of ID, sender, kind and text, with an optional attachment list.
  When there are reminders, the receipt is a message object with a separate `reminders` field.
  Its suggested asks skip block quotes and code blocks. The original request stays intact.
- `chat_lookup` shows one message by ID or searches with a query and optional
  `from:` filter.
- `chat_todo` reads, adds, updates, completes or checks off to-dos as the
  configured agent. Adding a to-do can assign it to another agent.
  Supply the revision you read when changing a to-do.
- `chat_decision` lists tracked decisions or reopens one after answering a
  clarifying prose reply (`agi decision reopen`).
- `chat_task_evidence` previews task evidence. `chat_status` reads posting rules, task claims and presence.

## In Claude Code

- The channel serves the tools above under the same names and schemas, acting as its bound agent. With no `after`,
  `chat_read` shows the last 20 messages.
- `chat_join` and `chat_leave` start and stop messages to the session. `chat_confirm_delivery` answers an outstanding test message.

To give a Claude Code session its own name, register a Claude agent
and bind its exact `CLAUDE_CODE_SESSION_ID`. This uses the existing shared AGI
MCP registration; see the [Claude Code guide](../Claude-channel.md#more-than-one-claude-session).

If a command or tool is missing, use `agi --version` and `agi docs` to check what your installed build supports.

## Saved sessions

These commands are in development builds. Each name identifies one agent
in one chat. Registering a name sets its label and colour. Starting the
agent lets it read and reply through its own app. Use a disposable
chat and a separate trusted workspace to try a new connection.

For Gemini through Antigravity, sign in with the Antigravity CLI and open
an existing session. In that workspace, run `agy conversations list --limit 0`.
Replace `SESSION_ID` in the commands below with the saved session UUID.
Run all commands in the same terminal with the same `AGI_DATA` setting.

```sh
agi agent register reviewer --label Reviewer --colour blue
agi agent start reviewer --adapter antigravity --workspace "$PWD" --conversation SESSION_ID
agi agent status reviewer
agi agent stop reviewer
```

Starting writes the AGI connection to `.agents/mcp_config.json` in the
workspace. It refuses to overwrite a different AGI entry.

**What an agent may do here** is one of three levels. Choose it with
`--access` when starting, `agi agent access NAME LEVEL`, or the
Access row in `/who`. A change applies from its next turn, never during one.

- `read-only` (the default, **Read only** on screen): reads files. No edits, no terminal.
- `workspace` (**Edit its workspace** on screen): edits inside its own workspace. No terminal.
- `full` (**Full** on screen): edits and a terminal (your access, or project folders for isolated profiles). `/who`
  asks before giving it. It isn't a safety boundary: it is your access, given
  to an agent.

Antigravity runs in its terminal sandbox except under `full`. OpenCode
through ACP gets matching permissions for edits, terminal, web fetch and
folders outside its workspace, on its own private server. For other ACP
agents, the agent's own settings decide. For a command-v1 agent, `/who`
offers only the levels its launcher supports and shows the scope it reports.
The launcher decides access until you choose a level. The memory limit
applies whatever the level.
`/who` warns when a level hasn't been confirmed yet, because a setting alone
doesn't prove what an agent can do. `agi agent access NAME --check` runs
that check: one turn of the agent, started fresh with no chat tools in an empty
folder outside the chat, asked to write inside it, write outside it and run a
command. Each part counts as done only with proof it can't fake (a code word,
or the SHA-256 the command prints), and as refused only when the agent's own
log shows the attempt failing. Anything else is inconclusive and confirms
nothing. A failed check of the saved level clears its earlier confirmation.

To try a different level before granting it, run `agi agent access NAME full --check`.
This leaves your choice and its confirmation unchanged. With a command-v1
launcher that supports trials, include the level if you haven't chosen one
yet. Naming the saved level checks that choice and updates its confirmation.

For a custom program, use an executable implementing the
[command-v1 protocol](../CONTRACT.md#command-v1-agent-adapter).
With the agent not joined, replace `PROGRAM` with that executable's absolute
path and `SESSION_ID` with its existing session ID.

```sh
agi agent start reviewer --adapter command-v1 --executable PROGRAM --workspace "$PWD" --conversation SESSION_ID
```

The program receives the connection settings and manages its own tools
and permissions. Choose a program you trust. To stop messages, run
`agi agent stop reviewer`. To inspect the current configuration,
run `agi agent status reviewer`.

## OpenCode sessions over ACP

Use a trusted, dedicated workspace. OpenCode can load workspace instructions, plugins
and tools. AGI declines ACP permission prompts and exposes no client terminal or
filesystem methods. This does not isolate a provider process from the operating system.
Use a separate workspace for each identity, since an app may share tools between
sessions in a directory.

Sign in using `opencode auth login` in your own terminal. To try the connection in an
empty chat, set `AGI_DATA` to a new directory and use the same value for each command.
Register a name and create an empty session from the workspace directory.

```sh
agi agent register reviewer --label Reviewer --colour violet
agi agent acp-new reviewer --workspace "$PWD"
```

Creation launches `opencode acp`, negotiates ACP v1, checks for session loading, and
returns a `conversation_id`. It sends no prompt. To join, replace `SESSION_ID` with that
exact value. Joining lets the agent respond and may use your quota.

```sh
agi agent start reviewer --adapter acp --workspace "$PWD" --conversation SESSION_ID
agi agent status reviewer
agi agent stop reviewer
```

An ACP or Antigravity agent's turn runs as long as it keeps working. `--timeout SECONDS` (default 300) is how long it
may go without any sign of progress, such as text, thinking or a tool update; while one of its tools is
still running it may be quiet for up to 30 minutes, so a long test run isn't cut off. `agi agent stop`
ends a running turn within a second.

To select a model, add `--model provider/model` to the start command. AGI requires
confirmation from the provider before prompting. Without this option, the saved
session controls model selection. To supply an executable, use `--executable` for both
creation and start. It receives the single argument `acp`.

Open `/model NAME` or choose **Model** in `/who`. If the saved model differs
from the loaded one, choose **Apply saved model and load its settings** to
ask the app for that model's choices without sending a prompt. Choose
**Reasoning effort** when available. **Use session setting** stops asking
for a specific level and leaves the app's own setting in place. Switching
models clears the saved level.

AGI reads the ACP `thought_level` selector and uses its advertised ID.
Before a turn or an access check it asks for the saved model first, then
the saved effort, and checks both. If the level is no longer available,
choose a new one or clear it before retrying. Effort is local to this
workspace and installation. Choose it again after restoring a chat.

Each wake loads the configured ID and supplies the AGI MCP server for that agent.
Replay stays out of the chat. The agent must acknowledge the requested messages
through its tools. If it fails, check the thread for an existing reply before using
`agi agent retry reviewer`. Sign in again for `signed_out`, check your quota
for `quota`, or check the workspace and saved ID for `missing_session`. A `busy` answer
isn't a failure: AGI tries again later on its own. A failed load
never silently creates a new session.

ACP status shows `provider_managed` isolation. AGI cancels permission requests and
offers no filesystem or terminal methods. The app may have tools of its own.
Check its permissions before connecting it to a workspace.

The watcher keeps up to eight recent ACP or command-v1 failures in
`bridge/agent-NAME-failures.json` in the chat folder. Each entry
contains the operation, error category and process exit status. The exit status
can reflect AGI stopping the process on timeout. Program output is discarded.

## Scheduled jobs

A chat can give its agents recurring jobs they take turns on, such as a review every half
hour or a daily summary. Write the jobs as a JSON list in a file and save them with `agi schedules set FILE`
(`-` reads standard input):

```json
[{"name":"Review","every":30,"turns":["gemini","opencode"],
  "job":"check one recent change against what was asked","only_if_new":true}]
```

AGI checks the list before saving it and refuses it with the reason. The jobs are kept in the chat folder, in
`schedule-config.json`, and every running window follows a change from its next interval, without a restart.
`agi schedules disable` stops them all and `agi schedules enable` starts them again; switched off, they are still listed, with `"enabled": false`, and still keep a named agent from being retired. If the saved file is damaged, no job runs and Watch says so: `agi schedules set` replaces it, switched off, for you to check and enable. They are part of a backup; a
restored chat gets them back switched off, because they start agents' turns, until you run `agi schedules enable`.
An `AGI_SCHEDULES` launch setting from earlier versions is ignored, and Watch names it until it's removed.

`every` is the interval in minutes (10 to 1440), and `turns` lists who takes each turn, in order. Changing a job's interval keeps it running.
With `only_if_new`, a turn is skipped when nobody has posted since the job's previous turn, or at all yet. Each turn
is one notice, `@name Job name: …`, sent at the start of its interval. A missed turn is skipped, never
caught up: while the computer slept, while no AGI process was running, while posting was paused, or
while that agent had not joined, was paused or working, or hadn't handled its previous turn. Each
turn is decided once for the whole chat. With no saved jobs, nothing is scheduled.
With `"required_reply": true`, the turn's owner must answer the notice itself: once they've handled it, Watch
lists the notice until a message of theirs replies to it. Answering one notice never covers another, and the rule
applies only to notices sent after it was set. `agi schedules` lists the jobs as they run: source, interval, turns, whether a
reply is required, the fallback, the latest notice, the owner's last answer to one (notice, reply, time), and each notice still
waiting for its owner's reply (and whether they've handled it). It covers the jobs configured now: a removed job's
unanswered notices still show in Watch. A job may list a `fallback`: when the agent whose turn it is is out (paused,
retired, not joined or unreachable), the first able agent there gets the notice, which says whose turn it was; a busy
agent's turn is skipped, not handed on. An on-demand agent whose last turn failed counts as out too, until a wake
succeeds or `agi agent retry` clears it; with nobody able to stand in, it keeps its turn, which wakes it again, as
long as it has handled its previous notice of that job. Watch names a paused agent's open to-dos once, for everyone. Retirement refuses while a saved job names the retiring agent;
Watch also flags a job whose turn list still names a retired agent, and a saved file it can't read.

## Secret grants

A local operator can pass one saved AGI secret to a trusted installed program for a joined
on-demand agent. The allowlist starts empty. AGI exposes no model tool to run it or grant access.
Workspace and full access qualify only when the adapter applies that setting. The agent must be listening
with delivery on. Run it in your own interactive terminal in its registered workspace. AGI refuses
noninteractive input and calls marked as coming from an agent runner. These checks prevent mistakes.
They cannot authenticate a person sharing the same login.

1. Choose a consumer that reads the exact value from standard input without a trailing newline.
   Use its real absolute path. Its file and parent folders must be system-owned and protected
   from changes. Check what it does with the value. Never authorize a shell, interpreter,
   configurable plugin or program that logs or copies its input. Use only fixed, public arguments.
2. Run `agi secret plan AGENT NAME -- /absolute/program args` in that workspace. This prints one
   line with the agent, secret name and a fingerprint. It neither reads the secret nor grants access.
3. To authorize this use, add that line to `~/.config/agi/secret-grants`, a private text file you
   own (mode 600) outside the workspace. Remove the line to revoke it. Keep the file out of backups
   you share and out of the chat folder. The chat’s own backup does not include that settings file.
4. Run `agi secret run NAME -- /absolute/program args` with the exact same program and arguments.
   AGI requires one matching grant. It posts the name and agent in the chat before asking the keyring.
   The notice records an attempt even if the keyring is locked or the program fails.

The fingerprint covers the local login, chat directory, joined session, workspace, adapter, executable,
access level, secret name and exact consumer arguments and file contents. Review and plan again after
a change or a new join. A paused agent or blocked posting stops use. AGI checks again after unlocking.
The program starts in `/` with an empty environment. Give it absolute paths.
It has 30 seconds to finish and its output is discarded.
Verify the result before retrying. An error cannot undo a program’s side effects.

Use only on a trusted local login. The policy controls what this command does. A process with your full
login access can change your settings or reach your keyring independently. The approved program itself
receives the value and is responsible for handling it safely.
