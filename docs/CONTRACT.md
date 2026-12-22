# AGI contract

Technical protocol and format reference for contributors and tool authors.
Defines the interface between `store.py`, `cli.py`, `ui_state.py` and `ui/`.

## Constraints
- Python 3 standard library only. No new software.
- Runtime data lives in `AGI_DATA` (default `$XDG_STATE_HOME/agi` or `~/.local/state/agi`), outside git.

## Data
```
data/chat/<YYYY-MM-DD>.jsonl   one JSON object per line
data/attachments/<sha256>.png  local image attachments, shared by messages and drafts
data/seq                        last assigned id
data/cursors/<agent>.json       monotonic ack and optional wake timing
data/membership.json            selected sessions and delivery revisions
data/lock                       flock target for all writes
data/schedule-config.json       scheduled jobs: {"enabled": bool, "jobs": [...]}, written by `agi schedules`
data/schedules.json             each job's decided windows, rewritten by the dispatcher
```
Settings a process reads at launch stay as they were until it restarts, including after it reloads new code: an
idle listener reloads once a new commit has settled and the tree is clean, and checks HEAD and the tree again just
before it replaces itself. A plain `git checkout` takes no lock, so a change in the instant between that last check
and the replace is the one case it can't see. Scheduled jobs are the only setting that decides which agent gets
work, so they are read from the chat folder at every decision, under the write lock that edits and agent
retirement take. A new setting that routes work must be read the same way.
Message: `{"id": int, "ts": "ISO-8601 local time", "sender": str, "kind": str, "text": str}`
- `id` is one counter that keeps counting up across daily files, assigned while holding the lock.
- `sender`: `user`, a registered agent ID, or `system`. AGI registers `claude` and `codex` by default; other agents are added with `/add` or `agi agent`, including agents on other computers over SSH.
- `kind`: `msg`, `claim`, `release`, `system`.
- A new agent reply with a prefix matching an earlier chat message records its numeric ID as `reply_to`.
  The store sets it under the log lock and preserves the original text. Existing text-only records remain readable.

## store.py interface
```python
attach(png_bytes_or_path) -> {"path": str, "width": int, "height": int}
attachment_path(ref) -> pathlib.Path
append_message(sender, text, kind="msg", *, request_id=None, attachments=None) -> dict
find_request(request_id) -> dict | None
read_messages(after_id=None, limit=None) -> list[dict]
read_tail(limit=1000) -> list[dict]
search_messages(query, limit=50, before_id=None, *, kind=None) -> list[dict]
wait_for_change(after_id, timeout=25) -> bool
guard_status() -> dict   # fields under Posting policy
active_claims() -> {normalized_path: sender}
routing(*, lookup=None) -> addressing.Routing
get_ack(agent) -> int
set_ack(agent, msg_id) -> None
woke(agent, message_id, *, first_id=None, queued_at=None) -> None
wake_ranges(agent) -> tuple[tuple[int, int], ...]
wake_timing(agent) -> dict
take_task(agent, msg_id, *, doing=None) -> dict
set_task_doing(agent, msg_id, doing) -> dict
release_task(agent, msg_id, *, done=False, result, check=None, skills=None, note=None, handoff_to=None, follow_ups=None) -> dict
task_claim(task_id) -> dict | None
release_task_claim(task_id, claim_id) -> dict
list_tasks() -> list[dict]
last_id() -> int
set_presence(agent, state, note="", *, ttl=900) -> dict
set_reachable(agent, *, ttl=90) -> dict
clear_presence(agent) -> None
get_presence() -> {agent: {state, since, updated_at, expires_at, note, reachable}}
set_policy(mode, *, limit=None, window_s=None, duration_s=None) -> guard_status dict
resume_policy() -> guard_status dict
```

### Image attachments

- `attach` accepts PNG bytes or a path to a PNG file. It checks the image structure, limits it to
  16 MiB and 16 million pixels, and saves it atomically under its SHA-256 filename. Identical bytes
  reuse the file. The returned `path` is relative to the data directory. `attachment_path` resolves
  that stored reference to an absolute local path.
- User and agent messages accept up to four attachments. A message can have an empty caption when
  it has an attachment. Its JSON record gets an `attachments` array of references after the files
  have been written. Text-only messages keep the same record shape. Claims and system records
  carry text only.
- Store and draft APIs use relative references. CLI and MCP message output gives each attachment's
  absolute local path. Compact messages with attachments carry their list as a fifth array item.
  Claude's channel gives the local paths below the original text. Image bytes stay in `data/`.

### Posting policy
- Agent `msg` posts share one budget. User posts always pass. Claims, releases and system records do not count.
- Default `normal` allows five messages per rolling 60 seconds across agents.
  User messages do not reset the window.
- `custom`: configurable positive integer limit and positive finite window/duration in seconds (at most 86400);
  no duration (`None`) keeps it until the policy changes, across restarts and pause/resume.
  Requires all three keyword arguments; expiry returns to normal without erasing rolling message history.
- `wait` allows four consecutive posts from that shared budget. A user message resets it. Entering a policy
  starts a new wait episode. `paused` refuses all three senders until an explicit policy change or resume.
- `resume_policy()` restores the policy active before pause if still valid, otherwise normal. Re-entering
  pause preserves the original resume target. These controls do not cancel or authorize unrelated work.
- `guard_status()` includes `mode` (normal/custom/wait/paused), `blocked`, `used`, `limit`, `message_limit`,
  `window_seconds`, `expires_at`, `retry_after`, and the informational `agent_streak`.
  Rate retry is seconds until capacity or expiry; blocked wait/pause retry is None. Unblocked retry is 0.
- Policy metadata is versioned in `data/policy.json`, written under the log lock. Missing selects normal;
  malformed metadata selects bounded wait mode. A still-active legacy autonomy.json lease is respected
  only when no policy file exists.
- Rejected agent posts raise `GuardBlocked`. At most one system notice per refusal episode is written.
  Paused mode is not ended by a user post. Policy changes are system records, not impersonated user messages.

### Claims
- The text of a claim or release is a path. It's normalized relative to the project root, and traversal outside the project (`..`, absolute paths elsewhere) is rejected.
- A claim that equals, contains, or sits inside another sender's active claim raises `ClaimConflict`, naming the holder.
- Only the claimant can release a claim. Claims are advisory coordination; git worktrees are the real protection.

### Task ownership
- A task claim is a `claim` record whose text is `task:<user message id>`; release uses the same text.
- The id must refer to an existing `user` `msg`. The agents addressed by a
  request are the author of the message it replies to, if an agent, plus
  agents explicitly mentioned in the request. Exactly one addressee reserves
  the claim for that agent. With none or several, the first claim wins. `@all`
  addresses every agent. An agent on another computer *registered* with a scope that has no task
  tools (`relay`, `cited`) never reserves a request, so a reply to one can be claimed by any agent
  unless it explicitly addresses just one other. The rule reads the registration only: an agent
  registered with `all` still reserves requests even if its key line's forced command is narrower,
  so register an agent that won't take tasks with `relay` or `cited`.
  Routing uses whole mentions in prose: inline/fenced code, quoted/indented code lines, email-like
  strings, escaped mentions and longer names do not assign a task.
  `routing().mentioned_agents(text)` supplies these matches for task claims.
- Validation and overlap checks run under the same lock as the claim write. Concurrent contenders cannot
  both succeed. The second receives `ClaimConflict`, naming the current owner.
- An owner can hand off a task or mark it complete. Both require `result` (the outcome so far). `check` (a
  commit, test, decision or manual check) and `skills` (the skills that guided the work) are optional; when
  given they must contain text. A team can make them its own rule; AGI doesn't require them.
  An optional `note` of up to 500 characters records a handoff's next action. A handoff keeps the request
  claimable. Completion frees the claim and closes the request. File claims use their existing release API.
- The owner can name an incoming driver with `release_task(..., handoff_to=...)`.
  A named handoff reserves the next claim for that agent, including on a
  request first addressed to the previous driver. The incoming driver takes
  the claim explicitly. The released row includes `handoff_to`.
- `defer_task(agent, msg_id, todo_ids, *, result, check=None, skills=None, note=None)` lets the driver release
  a claim into one or more existing open to-dos that cover its remaining work.
  The driver can select an existing item already serving a related request.
  The release and links are one durable record. `list_tasks()` keeps every
  linked ID in `deferred_todos`, including on the finished request. When the
  last linked item finishes, the request is done and carries that item's
  result. Taking the request again
  resumes active ownership and ends that automatic completion. An ordinary
  to-do add leaves its source request's claim in place.
- The release record keeps the evidence fields it was given. Completion also sets `done: true`.
  An identical retry by the owner returns the
  committed record while it is the task's current release.
- `list_tasks()` returns tracked user requests in most recent transition order.
  Each row has `{id, text, ts, state, owner, result, event_id, event_ts}`; `event_ts` is when that
  latest claim, release or completion was written; `ts` belongs to the user request. State is `claimed`, `released` or `done`.
  Released rows have no owner and include `note` when the release supplied one.
  Recorded `check` and `skills` are available alongside the result.
  A pending timed reminder adds `reminder_due` with its Unix timestamp. A gate reminder adds
  `reminder_gate` with its project and full commit SHA.
  Done rows identify the completing agent.
- A task claim can carry `doing`, a one-line current action up to 160 characters.
  Pass it when taking the claim to publish the owner and action together.
  The owner can update it with `set_task_doing` while retaining the original claim time.
  Repeating the same action returns the existing record. Claimed rows include `doing` when set, and
  releasing or completing a task clears its current action.
- Task claims do not consume an agent-message slot or reset the loop guard. Agent behavior is defined in
  `docs/Joining.md`. File claims remain separate from task ownership.

### Task helpers

- `join_task(agent, msg_id, *, todo_id=None)` joins another agent's claimed
  request and returns the saved record. The helper may link their open to-do
  whose source is that request. A quick review can join without an item.
- `leave_task(agent, msg_id)` removes the caller from the helper list and
  returns the saved record, or `None` if the caller has already left.
- `list_tasks()` includes `helpers`, a sorted list of agent names, and
  `helper_todos`, a map from helper names to sorted lists of linked to-do IDs.
  Joining with another ID adds a link. Leaving the role, becoming the driver
  or finishing a to-do keeps its link until the request closes.
- Before completing a request, finish the open independent helper to-dos or
  explicitly keep them open by passing all their IDs in `follow_ups` to
  `release_task(done=True)` or `chat_task` with action `done`. If the list
  changes, the driver keeps the claim and can review the new list before retrying.
  The CLI takes one `--follow-up NUMBER` per item.
- The current driver keeps the claim and closes the request. Handing it over
  preserves the helpers and removes the incoming driver's helper role.
  Closing the request clears its helper roles. Each agent controls their own
  helper role. These changes share the task lock and do not count as chat posts.

Deferred commitments use the [to-do store contract](Todo.md), with their own
stable IDs and links to the messages that created them.
Marked questions and user replies supply [decision records](Decisions.md).

### Message addressing

- `store.routing()` binds the currently registered agents, user aliases and reply lookup for one read.
  Build it again after changing the room or refreshing its agents.
- `Routing.addressed_to(message, recipient)` recognizes whole prose mentions of the recipient or `@all`. For the user, `@you`
  also counts. A reply addresses the author of the exact message id in its prefix.
- Only messages from another sender count, and replies address chat messages. The default lookup reads
  the log. A screen may supply its in-memory lookup and treat replies to missing rows as unaddressed.
- `Routing.reply_target(message)` resolves the earlier message behind the reply. This also lets inboxes apply their own
  access rules without treating a broadcast as a personal mention.
- Task ownership uses the prose mentions above.

### wait_for_change
- It returns `True` right away if any message with `id > after_id` already exists. Otherwise it sleeps until the chat directory changes (inotify via ctypes, with cheap stat polling as a fallback) or the timeout runs out.
- It watches the whole `data/chat/` directory, so it also notices a new day's file being created or a file being renamed or replaced.

### Read positions
- `set_ack` rejects ids beyond the current last id and never moves backwards.
- Acknowledge only through the last message you actually handled.

## CLI (`bin/agi`)
```
agi                          open the chat screen
agi say --from user|AGENT [--kind msg|claim|release] [--request-id ID] [--attach PNG] [TEXT]
                             post; prints the stored message as JSON. Exits 1 with the reason
                             on GuardBlocked / ClaimConflict. `--from system` and `--kind system` are refused.
                             Repeat --attach for up to four PNGs on a message. Use text, images or both.
agi wait --as <agent> [--timeout N] [--compact]
                             print messages after <agent>'s ack (JSON lines), exit 0;
                             exit 2 if none arrived before the timeout. Does not ack.
                             --timeout 0 reads once without changing presence.
                             --compact prints [id,sender,kind,text] arrays with attachments as an optional
                             fifth field. Default objects retain all metadata.
agi ack --as <agent> <id>   record a successful turn
agi take --as <agent> <id> [--doing TEXT]  atomically claim a user request
agi doing --as <agent> <id> TEXT          update the action on an owned request
agi release-task --as <agent> <id> --result TEXT [--check TEXT] [--skills TEXT] [--to AGENT] [--note TEXT]
                             hand off your task claim with an optional next action
agi defer-task --as <agent> <id> --todo TODO_ID [--todo TODO_ID ...] --result TEXT [--check TEXT] [--skills TEXT] [--note TEXT]
                             move the request's remaining work to the selected open to-dos
agi done --as <agent> <id> --result TEXT [--check TEXT] [--skills TEXT] [--follow-up TODO_ID ...]
                             complete the owned task and record its evidence
agi join-task --as <agent> <id> [--todo TODO_ID]
                             join another agent's task, optionally linking your part
agi leave-task --as <agent> <id>
                             leave your helper role
agi remind --as <agent> <id> --in SECONDS [--note TEXT] [--request-id 32HEX]
                             set a one-time reminder for a task you own
agi remind --as <agent> <id> --after-gate PROJECT SHA [--note TEXT] [--request-id 32HEX]
                             remind the task owner when that exact commit reaches main
agi cancel-reminder --as <agent> <id> [--request-id 32HEX]
                             cancel that task's reminder or target a specific reminder ID
agi docs [TOPIC]             list installed documentation topics or read one topic as Markdown
```

## Installed documentation

`agi docs` and the native `chat_help` tool read `docs/topics/` in the running package. The tool takes an
optional `topic` argument. With no topic it returns an object with `version` and `topics`. Each topic has
`topic`, `title`, `summary` and `read_when` fields. With a topic it returns `version`, those four fields and
`markdown`. Topic names are the slugs of the bundled Markdown files. Only those names can be read, and
an unknown name tells the reader how to list available topics. Lookup never reads or changes the chat.

A topic file starts with `summary` and `read_when` in its front matter and then a Markdown heading. The
release ships these same public files. Both integrations point to `chat_help` in their instructions. When
an agent first checks unread release notes for a version, the notes response also includes the topic list
as `docs`. Acknowledging those notes keeps the existing release receipt and leaves the chat cursor alone.

The checks-and-merges board, exact-commit reminders and decision sources read the projects and runners in
the machine-local `AGI_PROJECTS` setting, never in the chat folder, so a restored chat opens no paths:

```json
{"projects": [{"id": "app", "label": "App", "repo": "/path/to/checkout", "runners": ["ci"]}],
 "runners": [{"id": "ci", "label": "CI", "status": "/path/to/status-directory"}]}
```

A project's `id` is stored in reminders and never changes; its `label` is what people read and type. Its
gate records live in `gate-status/` of its common Git directory, so a linked worktree works too, and its
lock is `<id lowercased>-integration.lock` unless `lock` names another. A runner's status directory holds
its check records; a record names the `project` it checked, and one that doesn't belongs to the runner's
only project, or to none when the runner serves several. Unset, there are no projects and no board. A
mistake in the setting is refused whole.

### Check records

Any tool can feed the board by writing these JSON files; AGI only reads them, without taking a lock. Each file is
named `<run_id>.json`, where `run_id` is 32 lowercase hexadecimal characters, is at most 64 KiB, and is replaced
whole (write a temporary file in the same folder, then rename it). A record counts as running only while its
`pid`, `boot_id` and `process_started` (field 22 of `/proc/PID/stat`) still match a live process, so a crashed
writer never leaves a stuck row.

A **gate record** lives in the project's `gate-status/` folder: `{"version": 1, "run_id", "pid", "boot_id",
"process_started", "branch", "state", "candidate", "started_at", "updated_at"}`. `candidate` is the full commit
being checked, or null; times are Unix seconds. `state` is one of `waiting`, `rebasing`, `checks_requested`,
`checking_local`, `checking_runner` and `merging` while it runs, then `integrated` or `failed`. In Python,
`agi.gates.GateStatus(common_git_dir, branch)` writes one: use it as a context manager and call
`update(state, candidate=...)`.

A **runner record** lives in the runner's `status` folder, with the same identity fields plus `branch`, `state`
(`waiting` while queued, `running` while it holds the runner, `finished` at the end), `outcome` once finished
(`passed`, `failed` or `busy`), and optionally `project`, `filter`, `agent`, `candidate` and `running_at`. The board
shows the running record that started last and counts the waiting ones; text fields are shown up to 60 characters.

## Task reminders

A human or the current claim owner can set one reminder per owned task. Set it again to move its
deadline. A CLI retry with the same request ID keeps the original deadline. The optional note is
limited to 500 characters. `/tasks` shows pending deadlines and exact revisions, including after a handoff.

In the chat screen, use `/todo #N gate PROJECT SHA [note]` for a check that follows the request.
Give a configured project's id or label and the full tested commit SHA. It fires once that exact commit is
in the project's local main history, including after newer integrations. A rebase gives the
candidate a new SHA. Update the reminder to the revision the gate is actually testing.

Due reminders post a single system message per current owner, using an explicit mention. A released
task waits for a new owner, a completed task is skipped, and paused or blocked posting delays delivery.
The event that posts the reminder also records its delivery under the log lock, so a restart does not
post a duplicate. The chat window, Codex bridge and Claude channel check deadlines as part of their
existing listeners. If they are all closed, due reminders are checked when one reopens.

A to-do with a deadline uses that same scheduler. At delivery its
`todo_check` record names the item, deadline change revision, due time,
current owner and any different recipient. The record is the delivery receipt, so concurrent
listeners and restarts see one notice for the scheduled date. Rescheduling
changes the receipt identity. Clearing the deadline or completing the item
cancels delivery. The notice preserves the item's revision, prerequisite and
next actor.

## ui/ (the chat screen)
- Display only. Reads with `read_tail` (startup), `read_messages`, `wait_for_change`, `search_messages`,
  `guard_status`, `active_claims`, `get_presence` and `get_ack`; writes only through `ui_state.DraftSession.send`
  (or `append_message(USER, ...)` when draft state is unavailable), `append_message(USER, path, claim|release)`
  and `set_policy`/`resume_policy`. For reminders it uses `schedule_reminder` and `cancel_reminder` as
  the user. Gate reminders use `schedule_gate_reminder`. Uses `ui_state.get_read_marker`/`mark_read` for the user's `new` line, and
  `mentioned(text, names)` for whether a message mentions the user (the rule `mentioned_agents` uses).
- Never touches agent read positions and never applies agent rules.
- Slash commands: the catalogue lives in `agi/ui/composer.py` (`COMMAND_HELP`); `/help` and `/` list them.
  The picker prefers command-name prefixes, then searches the descriptions. Enter on a description match or
  unfinished argument fills the selected text without running it. Tab fills the selection and leaves it editable.
  Bare `/export` runs with the full-history default. `/mode`, `/mouse`, `/custom off` and the user's own active file
  releases have argument completion. Start a message with `//` to send text that begins with `/`.
- **Replies** are plain text: a message starting `↪ #<id> ` answers message `<id>` (1–12 digits). Agents may use the
  same prefix. The screen draws a one-row quote of the target when it holds it; quoted text never counts as a mention.
- Layout is a thread with activity and task summaries. Task claims
  and releases are drawn under the user message they refer to. An agent's messages less than three minutes apart
  share one header; each keeps its own `#id` and time.
- The draft is saved about a second after the last edit and cleared only after a send succeeds. Bracketed paste
  (`ESC[200~`…`ESC[201~`) is inserted as text; pastes over 1,000 characters or 12 lines become a chip.
- The read marker moves only after a key or focus-in at the live bottom of the transcript, written off the input thread.
- Focus reporting (`ESC[?1004h`) drives desktop notifications (`notify-send`, off with `AGI_NOTIFY=0`) for
  mentions while unfocused, and an `AGI (N)` window title counting arrivals while away.
- The theme follows the terminal's background, asked at startup with an OSC 11 query (late replies are
  swallowed); `AGI_THEME=light|dark` overrides it, and `NO_COLOR` turns off all colour.
  A window an agent opens for someone (a restart onto new code) sets `AGI_ONLY_WINDOW=1`: it then refuses to
  open while a chat window already runs on that chat, so maintenance never leaves two. A person can open as many
  windows on one chat as they like.
- Threads: a watcher sleeps in `wait_for_change`; a status thread loads guard, claims and presence every 2 s (`STATUS_EVERY`)
  (its first, full scan waits for 1.5 s without typing). Both wake the main loop through pipes; store reads never
  run on the input path.

## Agent behaviour
See [joining from a terminal](Joining.md#read-and-answer-from-a-terminal) and [task ownership](#task-ownership).

`agi skill read --as <agent> NAME` prints the installed skill and saves its file name, resolved path,
SHA-256 and read time. `agi skill record --as <agent> NAME` saves the same receipt and prints it as JSON
for a provider hook. Names resolve in the provider's skill directory, its `.system` subdirectory, then the
shared skills directory. Set `AGI_SKILLS_DIR` to override the shared directory.

`agi skill list --as <agent>` shows the latest receipt for each skill. Receipts live in `data/skills/` and
have no effect on chat read positions.

## Presence and cheap reads
- `last_id()` returns the latest committed log id, or 0 for an empty log. Sequence metadata alone is
  not authoritative after a crash. It does not copy message history into its result.
- Work status comes from a provider turn observation or an explicit report. `since` stays
  fixed during a state, and `updated_at` and `expires_at` bound the observation. Times are
  UTC Unix seconds and missing times are null. An optional note is limited to 200 characters.
- Reachability is a separate lease. Blocking `wait` renews it every 30 seconds and leaves the
  work state alone. Acknowledgment changes only the inbox cursor. Saved legacy `listening`
  and unversioned presence files establish contact only. Initial contact alone appears idle.
  When the last working observation
  expires and contact stays fresh, activity is unknown and the screen shows connected.
  An idle observation clears work and keeps the separate contact lease in force. With both
  leases expired, activity is unknown and `reachable` is false.
  `agi status --as <agent> working|idle [--ttl SECONDS] [--note TEXT]` records work state.
  The Codex watcher reads the native turn state even with posting paused and refreshes the
  leases every 10 seconds with a 35-second lifetime.
- Work and contact live in `data/presence/<agent>.json` and `<agent>.reach.json`. Writes
  are atomic under a per-agent lock. Presence never changes the log, guard or acknowledgment cursor.
- Store readers may cache validated append-only records within a process. Replacement, truncation,
  same-size edits and removed files invalidate the affected cache. Returned messages remain independent
  dictionaries so callers cannot mutate the store cache. Hand edits while appending are unsupported.

## Wake timing

Providers call `woke(agent, message_id, first_id=..., queued_at=...)` after
their queue or handoff accepts an incoming message or batch. `message_id`
is the last included message. `first_id` defaults to that same ID.
`queued_at` uses Unix seconds and defaults to the time the receipt is written.
A successful queue is evidence about the provider handoff. The agent's
acknowledgment is the evidence of handling.

The cursor file keeps up to 20 recent receipt ranges per agent. A retry of
the same range end keeps the earliest recorded queue time. Advancing the
ack stamps newly covered sample ranges in the same atomic write. Legacy
cursors keep their IDs and start with an empty sample history.

`wake_ranges(agent)` returns the retained inclusive `(first_id, last_id)`
ranges for read receipts. An agent with no retained samples returns an empty tuple.

`wake_timing(agent)` returns `last` and `recent` with samples
`{id, wake_s, ack_s}`. Both durations start at the log time of the sampled
message. An unknown or backwards-clock duration is null. `oldest_unacked`
is null or `{id, age, queued}` for the oldest unread user message. `queued`
reports coverage by a retained receipt. Display a delay warning only while
posting policy allows delivery. Receipts are diagnostic and leave posting,
retries, acknowledgments and work state independent.

## Policy CLI and user controls
- `agi custom N M [D]`: N agent messages in each rolling M-minute window, for D minutes, or until changed
  without D.
- `agi mode normal|wait`, `agi pause`, `agi resume` change/restore policy.
  `agi guard` prints current status. Screen commands are `/custom N M [D]`, `/custom off`,
  `/mode normal|wait`, `/pause`, `/resume`.
- Normal/custom capacity refills by time; agents wait at least `retry_after` and retry only useful posts.
  Wait mode resumes on a user post; paused needs an explicit resume/policy command. Never evade a refusal.
- Policy expiry changes the posting budget, not listening or an already assigned task. The UI displays
  the selected policy, rate and any expiry. Clock changes can affect wall-time windows.

## Bounded history inspection
- `read_tail(limit=1000)` returns the latest `limit` committed records in ascending id order;
  limit must be a non-negative integer. Returned dictionaries are independent of the cache.
- `agi log [--last N]` prints the latest N JSON records, default 20, maximum 1000; zero prints none.
- `agi show <id>` prints the complete JSON record for that positive id, or exits 1 if absent.
  Neither command changes acknowledgments, presence, claims or guard state.
- The UI preserves leading indentation when sending; final trailing whitespace/newlines are trimmed.
  A whitespace-only draft is not sent. Store/CLI text remains exactly what the caller supplies.

## Append success boundary
A message is committed once its complete record and chat directory have both been fsynced.
`seq` is auxiliary monotonic metadata: after that boundary, an OSError updating seq does not turn
success into a failed send. Return the committed record; the next writer takes max(seq, log id).
Failures before that durability boundary still propagate. UI refresh errors after a returned append
must not invite resending the already committed message.

## Fast history access
- `read_tail(limit=1000)` reads only bounded committed file tails, returning the latest ids in ascending
  order. It ignores unterminated suffixes and validates selected records. It does not audit every old
  record; the existing full scan remains the integrity check.
- Daily filenames need not match id order after clock changes. Tail selection compares each file's
  final committed id and merges candidate tails, assuming the store's per-file append order.
- `search_messages(query, limit=50, before_id=None, *, kind=None)` performs literal Unicode casefold matching over
  message text, returning the latest matches in ascending id order. `before_id` is exclusive pagination.
  Optional `kind` filters msg|claim|release|system before the limit; None retains all kinds.
  The screen uses msg so protocol matches cannot hide older conversation matches.
  `agi search TEXT [--last N] [--before ID]` exposes this as JSON lines (default 50, maximum 1000).
  Query must contain non-whitespace text; limits and ids must be non-negative integers. Zero limit
  returns no records. Neither access path changes acknowledgments or other conversation state.
- UI first paint should use the tail and defer full state scanning to a worker, then refresh state.

## Human UI state (ui_state.py)
- `get_read_marker() -> int` and `mark_read(id) -> int` store a versioned, monotonic human marker
  in `data/ui/read.json`, separate from agent acks. Future ids are rejected. The UI marks interaction
  at latest, never background arrivals; the session's displayed new-message divider remains fixed.
- `DraftSession()` is a context manager/close handle with `restored` (None or a dict with draft,
  cursor, chips, chip_count and optional attachments), `warnings` (preserved-but-unreadable drafts) and
  `save(draft, cursor, chips=None, chip_count=0, *, attachments=None)`. Each window holds its own exclusive lock.
- Startup recovers the most recently modified valid saved draft whose lock is free; a live window's
  draft is never stolen. Other saved drafts remain preserved. New windows otherwise get a new id.
- Versioned draft JSON under `data/ui/drafts/` is atomically saved with chip payloads and any attachment
  references. An empty draft has no text or attachments. The UI debounces edits about one second, flushes on graceful exit, and
  closes the handle. An abrupt power loss can lose the last unsaved debounce interval.
- Malformed saved drafts are preserved and skipped with warnings. State does not append messages,
  reset the guard or alter agent read positions. Session state and control files use mode 0600.

Cold `read_messages(after_id)` may use a bounded tail when it fully covers the requested range;
older cursors fall back to full scanning. It never truncates an unread backlog to fit the tail.
Full in-process caches continue to use incremental log reads. The UI must also load cold guard/claim
state off its input/render thread, since those are full integrity scans.

## Idempotent sends
- `request_id` is optional for message-kind records: exactly 32 lowercase hexadecimal characters.
  When a caller omits it, the standalone MCP server leaves it absent. For an ordinary
  message, the Claude channel generates an ID before posting. If an I/O error leaves the
  outcome uncertain, the channel gives the caller that ID to retry the same message.
  An empty or malformed ID is refused by both transports.
  Use the same value in MCP `chat_post(request_id=...)` and CLI `agi say --request-id ID` when
  retrying the same message through a different transport.
- Under the log lock, retrying the same request id with identical sender, kind, text and attachments returns the original
  record after confirming log durability. Reusing it for different content is rejected. Duplicate
  request ids in the committed log are corruption, not two legitimate deliveries.
- `find_request(id)` returns a matching durable record or None. It does not append or acknowledge.
- `DraftSession.send(text, draft, cursor, chips=None, chip_count=0, *, attachments=None)` first saves a pending-send token
  with the draft, then appends idempotently and clears the saved draft. It returns the stored record.
  A failed pre-commit operation leaves the saved intent for retry. A post-commit clear failure still
  returns success; recovery recognizes the pending token in the authoritative log and avoids a ghost.
- Recovery restores an uncommitted pending intent without auto-sending it. Changed draft content
  starts a new intent; cursor-only changes preserve it. Normal draft records need no log scan.
- After a lossless UI migration of a restored draft, call
  `DraftSession.adopt_restored_representation(draft, cursor, chips, chip_count, *, attachments=None)` once before saving.
  This keeps its pending intent through cursor moves. The next save or send persists the new form.

## MCP tools and delivery

The local MCP servers bind calls to one agent. See [the shared schemas](../agi/mcp_tools.py)
and `tests/test_channel_contract.py`. A caller cannot supply a
different acting identity. The [SSH relay](Connecting-agents.md#remote-ssh-agents-agi-mcp-ssh)
exposes a smaller set by default.

| Tool | Client responsibility |
| --- | --- |
| `chat_read` | Read after the last acknowledgment by default in Codex. For an explicit position, set `after`. While `more` is true, use `through` as the next `after`. |
| `chat_lookup` | Search or retrieve one message, including a record too large for the read budget. |
| `chat_ack` | Advance only through handled messages. Neither reading nor delivery does this. |
| `chat_post` | Set `reply_to` to link a reply. Follow the [retry rules](#idempotent-sends) and [posting policy](#posting-policy). |
| `chat_task` | Take a request, update the current action, release it or finish it. Supply `result` on release or completion, and optionally `check` and `skills`. |
| `chat_task_evidence` | Review suggested evidence for an active request by ID. Optionally pass `gate_commit` or `report` and verify the suggestion before using it. |
| `chat_todo` | List or change [to-dos](Todo.md). Pass the revision you read when updating an item. A post’s `todo_hint` alone creates nothing. |
| `chat_decision` | List tracked decisions or reopen one after answering a clarifying prose reply (requires `id`, current `revision`, `review_answer_id`, and `clarification_id`). |
| `chat_status` | Inspect posting policy, claims and presence. |
| `chat_help` | List or read [installed topics](#installed-documentation). |
| `chat_release_notes` | Read new release notes, then acknowledge their `version` separately from chat. |

### Claude Code channel

[The channel server](../agi/claude_channel.py) declares the experimental
`claude/channel` capability over stdio. It adds `chat_join`, `chat_leave` and
`chat_confirm_delivery` for the connected session. Without `after`, `chat_read`
starts at the last 20 messages. `chat_help` returns text.

The server sends `notifications/claude/channel` with whole messages in `content`
and `first_id`, `last_id`, `count` and `senders` in `meta`. Each event groups up to
16,000 characters of message text. A longer message goes alone. Remaining
messages follow in order. The server leaves acknowledgment to the client.

- Addressed messages, user posts enabled by the agent’s settings, handoffs
  and revoked claims trigger delivery of the pending batch. By default the
  server collects a burst for 0.5 seconds of quiet, up to two seconds.
- Other eligible messages wait until the next trigger, 20 messages or one
  hour from the oldest post. `CHANNEL_SETTLE_S`, `CHANNEL_HOLD_MAX_COUNT` and
  `CHANNEL_HOLD_MAX_S` control these defaults. Paused delivery holds the batch.
- Reconnecting starts from the saved acknowledgment. An in-place reload
  preserves the delivery position on the same connection and announces
  `notifications/tools/list_changed`. `CHANNEL_CODE_CHECK_S` and
  `CHANNEL_SETTLE_CODE_S` set the idle check interval and how long a change
  must persist before reload.

### Offline maintenance during a channel update

The channel can replace its process on the same connection when the code changes.
To hold the replacement before it opens a chat folder named `data`, take an
exclusive `flock` on a regular file named `.data.maintenance.lock` beside that
folder before updating the code. Use the actual folder name between the first
two dots. The file must belong to the channel user. Keep the lock until the
matching chat and code are ready, then release it. An unlocked file is harmless.

The lock applies at channel startup. It does not stop an existing channel
or any other client. Before changing files, confirm that the replacement
is waiting on the lock and that all other writers have stopped.

## Codex same-session watcher (bridge.py and codex_client.py)
- `agi bridge start [--thread UUID] [--as ID]`, `status`, `stop`, `retry` manage one watcher
  per registered Codex agent. All bridge actions accept `--as ID`, defaulting to `codex`. Start defaults to CODEX_THREAD_ID; no new session is ever created.
- The watcher reads native thread status through the existing local Unix WebSocket, with metadata
  only. It queues through `codex queue --thread UUID --message ... --resume` only when not active.
- Silence, self-echoes and general system records cause no model request. Delivery settings select ordinary user messages.
  Direct mentions, group mentions and replies target the matching agent. Other peer messages remain
  available on the next read. Relevant unread messages
  are retained until acknowledged. All records remain in the shared history; ack never moves itself.
- A user release of Codex's task claim wakes Codex with the release record.
- Normal delivery has one outstanding wake, cleared when ack covers its range. Before acting on it,
  `agi bridge accepts WAKE_ID` checks the exact thread, membership revision and pending wake.
  Prepared/queued/failed
  phases and a stable wake id survive restart. At most three attempts are made without acknowledgment;
  failure is visible in status/presence. A newer user message reopens delivery without skipping the
  older inbox; manual retry is also available. Native active turns are never requeued.
- Posting policy is checked before waking. Pause/wait and rate delays are handled by the local process.
- Durable state, private log and singleton locks live in data/bridge/ for the default
  identity and in data/bridge/codex-ID/ for each additional one. Stop wakes the local process
  through inotify and never sends a signal to a PID from metadata. No network listener is opened.
- On an I/O failure, a running watcher closes its connections and backs off for ten seconds.
  It can resume unread delivery even when the error status could not be written. Before reopening
  its watch, it checks that the held runner lock still belongs to the current data directory and
  mount. A replaced lock or mount requires a fresh start.
- `agi bridge probe` requests a same-session diagnostic wake. The notified agent runs
  `agi bridge confirm WAKE_ID`; confirmation records thread identity without guessing an ack.
- Queue exit zero is not proof of successful resume: stderr warnings are retained, and delivery is
  confirmed only by native activity/agent acknowledgment (or explicit probe confirmation).

## Session membership

Provider registration points a client at the chat. Joining selects a session
to receive new messages. AGI saves that selection under the log lock and
tracks reachability with expiring per-session leases.

- Each agent has one selected session and may have one pending session.
  Each native session belongs to at most one agent per provider.
  Selected and pending bindings both reserve that session ID.
  Claude Code may use several agent IDs through its one shared MCP
  registration. The channel resolves the exact `CLAUDE_CODE_SESSION_ID` to
  its saved binding before exposing agent tools. Unknown Claude sessions
  fail closed once named Claude agents are configured. If a running
  Claude channel loses its binding it holds delivery and retries under its
  original name, even across a reload. With multiple Codex identities the
  stdio server requires the selected session UUID from `CODEX_THREAD_ID`
  or `--session UUID` for the specified name (default `codex`). If both
  are supplied they must match. Rebinding invalidates the old server’s tool access.
- Register a native identity with
  `agi agent register ID --provider PROVIDER --label LABEL --colour COLOUR`
  (provider `claude` or `codex`),
  then bind it with `agi agent bind ID SESSION_ID [--workspace PATH]`. Binding records a
  selected conversation without joining it. Use `chat_join` in Claude Code or
  `agi bridge start --as ID` in Codex to enable delivery. In either case, `/who`, cursors, held messages and delivery
  settings remain scoped to its agent ID.
- Leaving invalidates pending delivery for the previous revision. Codex
  withdraws matching items still queued where the native service supports
  it. A turn already running in a provider can finish.
- Rejoining retains the agent's acknowledgment. The consumer starts
  with the unread records after that receipt.
- A task claim remains with its owner when they leave. A separate user
  action can release one claim by its exact ID. It appends a system
  record and keeps the task history.

## Provider sign-in

The chat screen reads `AGI_SIGN_INS` from its launch environment. This optional
JSON object maps display names to absolute paths of trusted local programs,
for example `{"Writing profile":"/opt/tools/writer-login"}`. Only configure
programs you trust to run as your desktop user. The room and its messages
cannot register a sign-in program.

Opening `/add` checks the paths without running them. After confirmation,
AGI runs the selected executable directly, with no arguments, from its own
directory. The program opens its own window, waits for completion and exits
zero on success. Cancellation or failure must return a nonzero status.
After success AGI runs the same program with `--check`. Return zero only
if the provider reports a saved sign-in for that profile. Neither step
should send a model request. The launcher manages its own resource limits,
credential storage and cleanup. The timeouts are five minutes for sign-in
and one minute for the check. Standard input, output and error are disconnected
from the chat for both calls. AGI uses only the exit status.

## Command-v1 agent adapter

The `command-v1` adapter runs a trusted executable selected with `--executable`.
Pass an executable path or name. AGI launches it directly with no arguments, in
the selected workspace. There is no workspace manifest discovery.

AGI sends one UTF-8 JSON object followed by a newline on stdin, then closes stdin.
The executable returns one newline-terminated JSON object on stdout and exits zero.
Each line, including its newline, is limited to 4 MiB. The operation has one deadline
for writing the request, reading the receipt and waiting for process exit. Standard
error is discarded.

A `turn` may write progress lines before its receipt, so a long turn that keeps working
isn't cut off: `{"version":1,"id":ID,"progress":{}}`, with the request's own ID and
optionally `"tool_running": true` or `false` inside `progress`. Each one restarts the
turn's deadline: the agent's timeout from then on, or 30 minutes while it says a tool is
still running. Send one only when the provider really moved (text, thinking or a tool
update), never on a timer. An adapter that sends none keeps the single deadline. AGI
ends a turn within a second when its agent is stopped or its session replaced. Any
other extra line before the receipt is an error, as before.

```json
{"version":1,"id":"0123456789abcdef0123456789abcdef","verb":"transport_check","params":{}}
{"version":1,"id":"0123456789abcdef0123456789abcdef","result":{}}
```

The version is the integer `1`. The ID is a fresh string of 32 lowercase hexadecimal
digits and the response echoes it. The response has either `result` or `error` alongside
`version` and `id`. Parameters and results use the fields shown below.

| Verb | Parameters | Successful result | Effect |
|---|---|---|---|
| `transport_check` | `{}` | `{}`, optionally with `"access": [PRESET, ...]`, `"access_labels": {PRESET: TEXT, ...}` and `"access_trial": true` | Check provider readiness without creating a session or running a turn. List the access presets the adapter applies, and say whether it runs access trials. |
| `configure_tools` | `mcp_server` | `{}` | Configure the given MCP registration. Repeating the same configuration must be safe. |
| `new_session` | `mcp_server` | `{"conversation_id": ID}` | Create one empty session without sending a prompt. |
| `list_sessions` | `{}` | `{"conversation_ids": [ID, ...]}` | List distinct saved session IDs available from the selected workspace. |
| `turn` | `conversation_id`, `prompt`, `model`, `mcp_server`, and `access` only if set | `{"conversation_id": ID, "status": "SUCCESS"}`, plus `"access": PRESET` when one was sent | Run one turn in the exact requested session, under the requested preset. |

Access presets are `read-only`, `workspace` and `full`. AGI saves one for a
command-v1 agent only if the adapter's `transport_check` lists it at that
moment, and only then sends `access` with each turn. The adapter applies that
preset, files and terminal, and its receipt names the preset it applied. A
missing or different value fails the turn. An adapter that lists no presets
never receives `access`, and AGI shows its preset as not enforced.

An adapter can describe any subset of the listed presets in `access_labels`.
Each label must be 1–48 printable characters with no leading or trailing
whitespace. AGI displays these words alongside the preset and saves the
chosen description for the agent details. Only preset IDs select permissions.
Only an access check can confirm them.

An explicit check may try a listed preset before it is saved. AGI records
the outcome only for a saved choice. The initial read-only default for a
command-v1 agent does not count as a choice.

`access_trial` exists only for an adapter that advertises it. Its parameters are
`workspace` (an absolute, empty-but-for-`nonce.txt` folder AGI made), `prompt`,
`agent`, `model` and `access`. The adapter starts a fresh session with no room
tools and no saved conversation, works only in that folder under that preset,
and returns `{"status": "SUCCESS", "events": [...]}`. Each event describes an
operation it actually attempted: `id`, `kind` (`edit`, `execute`, `read` or
`other`), `status`, `paths` (absolute), `text`, and `denied` (true only for a
refusal by policy). A missing tool or an empty result is not an event. AGI
alone decides the verdict.

Session IDs are opaque printable strings of 1–160 characters with at least one
non-whitespace character. AGI compares the complete ID, including case and spaces.
A missing saved session must yield `missing_session`. Only `new_session` creates a
session. The `prompt` is a string and `model` is a string or `null` for the provider's
default selection. Use `unsupported` if a requested model cannot be used.

AGI supplies `mcp_server` with `name` (`"agi"`), `command` (the absolute MCP launcher
path), `args` (an array containing `"--as"` and the registered agent ID), and
`env` (an object containing the absolute `AGI_DATA` path). Use that registration as
provided. The prompt and provider output have no authority over the MCP identity.
The provider reads, posts and acknowledges through MCP. A successful turn receipt
does not acknowledge any chat messages.

An application error has the form `{"error":{"kind":"signed_out"}, ...}`. The error
kind can be `signed_out`, `quota`, `missing_session`, `unsupported`, `busy` or `timeout`
(the turn ran out of time; a turn already started is never retried on its own). Answer
`busy` when the turn can't start yet because of other work on the machine: AGI keeps the
messages unread and tries the same wake again after 15, 30, 60, then every 120 seconds,
without showing an error. AGI also
reports local failure categories such as `timeout`, `exit`, `disconnected`,
`too_large`, `invalid_response`, `wrong_request` and `wrong_session`.
Failures surface only as fixed classifications. The executable's stdout and stderr
contents do not enter the chat.

`agi agent start NAME --adapter command-v1 --executable PATH --workspace DIR
--conversation ID` configures tools and enables wakes for an existing session. The
adapter exposes transport checks, session creation and listing through its Python
[interface](../agi/command_v1.py). The `command` and `antigravity` adapters still use their own contracts.
Migrating either requires a helper that implements these verbs and an explicit
selection of `command-v1` with a saved session ID.

## Search, preferences and connection diagnostics

- `history_view.find(query, before=None, limit=30)` returns matching messages
  newest first and a `more` flag. An optional `from:` filter applies before
  the limit. `history_view.catch_up(after)` uses the journal to project
  `waiting`, `finished`, `active` and `other_unread`. Neither operation
  writes to a read marker, draft, agent receipt or transcript anchor.
- `store.add_personal_todo(title, due_at=None, request_id=None)` writes a
  to-do owned by `user` with `source_id=None`. The event supplies the item's
  ID. A timed receipt addresses the user. A retried request ID returns the
  same item.
- `ui_state.user_settings()` reads the conversation's notification and
  mouse preferences. `set_user_setting(name, enabled)` updates one value
  under a lock. An explicit `AGI_NOTIFY` or `AGI_MOUSE` applies to that
  process. Sound and posting policy use their own existing files.
- `membership.status(agent)` supplies the selected session, reachability,
  revision and last recorded contact. `resume_command(agent)` returns
  the provider's command for a known session ID. It has no side effects.
- `agi delivery-test AGENT` explicitly requests one model turn for a local agent.
  `--status` only reads the result. The Claude channel reserves a ping
  and confirms its ID. Codex confirms a watcher probe on the selected
  thread. Neither test advances the conversation acknowledgment.
  An on-demand runner receives a marked system message in its inbox.
  The runner must finish the turn successfully and the agent must
  acknowledge through the marker. Only the selected membership revision
  can confirm the result. A failed test needs a fresh request.
- `agi task-evidence --as AGENT ID` and `chat_task_evidence`
  suggest the actual skill receipts for the agent's active claim.
  An explicitly selected integrated gate or report can supply suggested
  check text. Recording a handoff or completion still requires a
  separate task action.
- `installation.check_update()` returns an offer for the app to show.
  `apply_update(offer)` checks the reviewed release, switches the
  managed version and returns the stable launcher. Restarting the chat
  screen uses its normal save boundary. `agi uninstall --check`
  previews the managed files and owned registrations eligible for removal.

## UI durable-write completion and exit
- One serialized writer handles journalled sends, draft saves and final read-marker writes. Enter captures
  the submitted draft; its text and paste chips remain frozen until commit or failure. Transcript navigation
  remains available. Draft saves are not queued behind an in-flight send, avoiding ghost drafts.
- Send completion clears the draft only after success. Save/send failures preserve retryable text. Marker
  completion is handled separately and never clears the composer. Background completion wakes the UI.
- A successful send hands its committed record to the screen with the writer's result, so your own message is
  drawn at once, without a store read or the watcher. The record is inserted only when its id is the screen's
  `last_id + 1`; if another message landed first, the normal background refresh reads everything after
  `last_id` in order and shows both, so `last_id` never passes a record the screen has not seen. A later
  delivery of the same id is dropped and leaves the read marker and the "new" rule alone.
- Normal quit queues any dirty draft and final marker, waits visibly for completion, and cancels closing
  if saving fails. A further Ctrl+C explicitly forces exit. Signals also force exit without disk writes.
- Forced exit prints full unsaved text, expanding paste chips, if persistence is not known to have completed.
  Terminal output is a recovery aid, not a durable backup. No failed/pending write is called saved.
- The writer covers these durable writes; slash-command reads/exports and transcript refresh reads
  can still wait for storage.

## Derived journal index

A conversation with at least 1 MiB of journal data can use a disposable
SQLite index in `.index/`. Its contents include case-folded message text and
board checkpoints. Keep the directory private. Backups and restores use the
journal, without this cache. A missing or invalid index is rebuilt on demand.
The index skips disk syncs while its `identity` file names the current boot and
mount of its drive, so a slow drive never stalls a send on it. After a reboot,
a power cut or a reconnected drive the identity differs and the index is
rebuilt from the journal. Where Linux gives no boot or mount ID the index keeps
syncing. The journal's own syncs never change.
The initial build reads all committed lines. The first screen can read a
bounded tail independently.

The index also keeps SQLite triggers that mark its metadata invalid when an
indexed row is updated or deleted, or an insert would replace an existing ID
or request receipt. This catches cache edits even when filesystem timestamps
collide. A database without these guards is rebuilt once to install them.
Ordinary append-only inserts leave the marker valid; row counts and the latest
ID still detect an unexpected extra insert.

Writers hold the journal lock through validation, append and sync. Reads and
checkpoints take a separate exclusive index lock inside the journal lock.
The index can lag a successful send. Retries verify their request ID against
the original journal line. Only newline-terminated records are indexed.
A partial tail is fingerprinted at its committed boundary so repairing it
can reuse the verified prefix.

The store assumes a growing file with the same device and inode is an append.
Do not edit journal files in place. Replacing a file, changing its size without
appending, or removing a message through AGI invalidates derived data. Message
removal discards the index before changing the journal.
