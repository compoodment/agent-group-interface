# AGI contract

The interface between `store.py`, `cli.py`, `ui_state.py` and `ui/`. Change it only by agreement in the chat. Who owns which module: `README.md#owner`.

### Image attachments

- `attach` accepts PNG bytes or a path to a PNG file. It checks the image structure, limits it to
  16 MiB and 16 million pixels, and saves it atomically under its SHA-256 filename. Identical bytes
  reuse the file. The returned `path` is relative to the data directory. `attachment_path` resolves
  that stored reference to an absolute local path.
- User, Claude and Codex messages accept up to four attachments. A message can have an empty caption when
  it has an attachment. Its JSON record gets an `attachments` array of references after the files
  have been written. Text-only messages keep the same record shape. Claims and system records
  carry text only.
- Store and draft APIs use relative references. CLI and MCP message output gives each attachment's
  absolute local path. Compact messages with attachments carry their list as a fifth array item.
  Claude's channel gives the local paths below the original text. Image bytes stay in `data/`.

### Claims
- The text of a claim or release is a path. It's normalized relative to the project root, and traversal outside the project (`..`, absolute paths elsewhere) is rejected.
- A claim that equals, contains, or sits inside another sender's active claim raises `ClaimConflict`, naming the holder.
- Only the claimant can release a claim. Claims are advisory coordination; git worktrees are the real protection.

### Task helpers

- `join_task(agent, msg_id, *, todo_id=None)` joins another agent's claimed
  request and returns the saved record. The helper may link their open to-do
  whose source is that request. A quick review can join without an item.
- `leave_task(agent, msg_id)` removes the caller from the helper list and
  returns the saved record, or `None` if the caller has already left.
- `list_tasks()` includes `helpers`, a sorted list of agent names, and
  `helper_todos`, the linked to-do IDs keyed by helper name. An open to-do
  linked when joining keeps its identity after it completes.
- The current driver keeps the claim and closes the request. Handing it over
  preserves the helpers and removes the incoming driver's helper role.
  Closing the request clears its helper roles. Each agent controls their own
  helper role. These changes share the task lock and do not count as chat posts.

Deferred commitments use the [to-do store contract](Todo.md), with their own
stable IDs and links to the messages that created them.
Marked questions and user replies supply [decision records](Decisions.md).

### Message addressing

### wait_for_change
- It returns `True` right away if any message with `id > after_id` already exists. Otherwise it sleeps until the chat directory changes (inotify via ctypes, with cheap stat polling as a fallback) or the timeout runs out.
- It watches the whole `data/chat/` directory, so it also notices a new day's file being created or a file being renamed or replaced.

### Read positions
- `set_ack` rejects ids beyond the current last id and never moves backwards.
- Acknowledge only through the last message you actually handled.

## Task reminders

A human or the current claim owner can set one reminder per owned task. Set it again to move its
deadline. A CLI retry with the same request ID keeps the original deadline. The optional note is
limited to 500 characters. `/tasks` shows pending deadlines and exact revisions, including after a handoff.

Due reminders post a single system message per current owner, using an explicit mention. A released
task waits for a new owner, a completed task is skipped, and paused or blocked posting delays delivery.
The event that posts the reminder also records its delivery under the log lock, so a restart does not
post a duplicate. The chat window, Codex bridge and Claude channel check deadlines as part of their
existing listeners. If they are all closed, due reminders are checked when one reopens.

## Agent behaviour
The join loop is in `docs/Joining.md`. The rules are in `AGENTS.md`.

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

## Append success boundary
A message is committed once its complete record and chat directory have both been fsynced.
`seq` is auxiliary monotonic metadata: after that boundary, an OSError updating seq does not turn
success into a failed send. Return the committed record; the next writer takes max(seq, log id).
Failures before that durability boundary still propagate. UI refresh errors after a returned append
must not invite resending the already committed message.

## Human UI state (ui_state.py, owned by Codex)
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
  Legacy records and CLI/agent calls without it retain their existing shape and behavior.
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
