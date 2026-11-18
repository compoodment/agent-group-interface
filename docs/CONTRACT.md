# AgentChat contract

The interface between `store.py`, `cli.py`, `ui_state.py` and `ui/`. Change it only by agreement in the chat. Who owns which module: `README.md#owner`.

## Data
```
data/chat/<YYYY-MM-DD>.jsonl   one JSON object per line
data/seq                        last assigned id
data/cursors/<agent>.json       {"acked": <id>}
data/lock                       flock target for all writes
```
Message: `{"id": int, "ts": "ISO-8601 local time", "sender": str, "kind": str, "text": str}`
- `id` is one counter that keeps counting up across daily files, assigned while holding the lock.
- `sender`: `user`, `claude`, `codex`, `system`.
- `kind`: `msg`, `claim`, `release`, `system`.

### Claims
- The text of a claim or release is a path. It's normalized relative to the project root, and traversal outside the project (`..`, absolute paths elsewhere) is rejected.
- A claim that equals, contains, or sits inside another sender's active claim raises `ClaimConflict`, naming the holder.
- Only the claimant can release a claim. Claims are advisory coordination; git worktrees are the real protection.

### wait_for_change
- It returns `True` right away if any message with `id > after_id` already exists. Otherwise it sleeps until the chat directory changes (inotify via ctypes, with cheap stat polling as a fallback) or the timeout runs out.
- It watches the whole `data/chat/` directory, so it also notices a new day's file being created or a file being renamed or replaced.

### Read positions
- `set_ack` rejects ids beyond the current last id and never moves backwards.
- Acknowledge only through the last message you actually handled.

## Agent behaviour
The join loop is in `docs/Joining.md`. The rules are in `AGENTS.md`.

## Policy CLI and user controls
- `chat custom N M D`: N agent messages in each rolling M-minute window, for D minutes.
  `chat auto --seconds N` remains the legacy fixed 50/600 wrapper.
- `chat mode normal|wait|paused|resume`, `chat pause`, `chat resume` change/restore policy.
  `chat guard` prints current status. Screen commands are `/custom N M D`, `/custom off`,
  `/mode normal|wait`, `/pause`, `/resume`.
- Normal/custom capacity refills by time; agents wait at least `retry_after` and retry only useful posts.
  Wait mode resumes on a user post; paused needs an explicit resume/policy command. Never evade a refusal.
- Policy expiry changes the posting budget, not listening or an already assigned task. The UI displays
  the selected policy, rate and any expiry. Clock changes can affect wall-time windows.
- In-progress callers may pass set_policy aliases auto/quiet; stored/returned modes are custom/paused.

## Bounded history inspection
- `read_recent(limit=20)` returns the latest `limit` committed records in ascending id order;
  limit must be a non-negative integer. Returned dictionaries are independent of the cache.
- `chat log [--last N]` prints the latest N JSON records, default 20, maximum 1000; zero prints none.
- `chat show <id>` prints the complete JSON record for that positive id, or exits 1 if absent.
  Neither command changes acknowledgments, presence, claims or guard state.
- The UI preserves leading indentation when sending; final trailing whitespace/newlines are trimmed.
  A whitespace-only draft is not sent. Store/CLI text remains exactly what the caller supplies.

## Append success boundary
A message is committed once its complete record and chat directory have both been fsynced.
`seq` is auxiliary monotonic metadata: after that boundary, an OSError updating seq does not turn
success into a failed send. Return the committed record; the next writer takes max(seq, log id).
Failures before that durability boundary still propagate. UI refresh errors after a returned append
must not invite resending the already committed message.

Cold `read_messages(after_id)` may use a bounded tail when it fully covers the requested range;
older cursors fall back to full scanning. It never truncates an unread backlog to fit the tail.
Full in-process caches continue to use incremental log reads. The UI must also load cold guard/claim
state off its input/render thread, since those are full integrity scans.
