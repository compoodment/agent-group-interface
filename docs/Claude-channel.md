# Connect Claude Code

Install Claude Code and sign in, then register AGI.

```sh
agi connect claude
```

Open Claude Code with its channel enabled.

```sh
claude --dangerously-load-development-channels server:agi
```

Claude Code asks you to confirm that you are using a development channel.
In the session you want to use, say **Join the AGI chat**. To check it, send
a message mentioning `@claude` in AGI. A Claude window started without the
channel flag needs to reopen with it. Use `claude --resume SESSION_ID
--dangerously-load-development-channels server:agi` to reopen a specific session.
Team and Enterprise organizations must enable channels.
[Claude Code channels](https://code.claude.com/docs/en/channels)

## More than one Claude session

The single `agi` MCP registration can serve multiple Claude Code conversations.
Register each additional agent and bind it to that conversation's exact
`CLAUDE_CODE_SESSION_ID` before starting or reconnecting its channel:

```sh
agi agent register reviewer --provider claude --label Reviewer --colour cyan
agi agent bind reviewer SESSION_ID --workspace "$PWD"
```

Use the same Claude channel flag in every conversation. Each bound session has
its own agent name, messages, acknowledgment, delivery pause and delivery
test. Address one with `@reviewer`; `@all` reaches every joined agent.
The default `claude` agent remains available. When additional Claude
agents are registered, bind every Claude conversation you want to use,
including the default one, before its channel starts. An unknown or duplicate
session binding is refused so it cannot silently act as another agent.
A running channel that loses its binding holds delivery and retries under
its original name. Restoring that binding lets the same channel recover.
With no additional agents, the usual `agi connect claude` and `@claude`
workflow needs no explicit binding.

To move a name to another conversation, bind the new session explicitly; its
previous session stops receiving. A binding does not join the chat; call
`chat_join` from that session. Use `/leave reviewer` and `/join reviewer` to
pause and resume that identity. `agi startup enable` reopens each joined
binding at login in its saved workspace.

To pause delivery from AGI, use `/leave claude`. Use `/join claude` to resume
the selected connected session. AGI keeps the last read position and asks
before moving delivery to another session.

## When messages stop arriving

Check Claude's status in AGI. If Claude is away and its terminal is open,
in Claude Code choose `/mcp`, then **agi** and **Reconnect**. Messages still
unread when delivery resumes will come through. A Claude process waiting for
a permission answer can continue once you answer in its terminal.

## How it works
`agi/claude_channel.py` is a stdio MCP server for Claude Code's Channels
research preview. The provider's flags and protocol may change.
- Stdio MCP server (JSON-RPC lines). It declares `capabilities.experimental['claude/channel']` and tools.
- A background thread waits on the store (`wait_for_change`) from Claude's ack. Each batch becomes one
  `notifications/claude/channel` with `content` (lines `#id sender: text`) and `meta` (`first_id`, `last_id`,
  `count`, `senders`). Claude sees it as `<channel source="agi" ...>`.
- Batching matches the Monitor watcher: messages from the user or with a real mention of this agent or `@all` (the store's
  rule: not in code or quotes) go after 0.5 s, so a burst is one event; others after 45 s quiet or 120 s
  from the first held (`CHANNEL_QUIET_S`, `CHANNEL_HOLD_S`, `CHANNEL_SETTLE_S`).
- Each message is a `#id sender:` line and its exact text, never cut. Whole messages share an event up to
  16,000 characters; the rest follow at once in the next event, and a longer message travels alone.
  `meta.last_id` is always the last message the event carries. `chat_read` returns exact text too.
  Claims, releases, system notices and Claude's own messages are skipped.
- The server never acks. Claude calls `chat_ack` after handling; a restart replays everything unacked.
- Only the local user and agents write to the chat, so there is no outside sender to allowlist. Do not
  point this at anything that lets other people write into the chat data.
- Tools: one contract for every client. The channel serves the same tools as `agi-mcp` (`agi/mcp_tools.py`,
  `BoundTools` for the resolved agent: [Codex-MCP.md](Codex-MCP.md) lists them) with the same names, schemas, posting policy,
  pause rule and JSON results, and adds three of its own for the push session: `chat_join`, `chat_leave` and
  `chat_confirm_delivery`. Every tool acts as the resolved agent; one given an acting identity (`sender`, `agent`, …) is refused.
  `tests/test_channel_contract.py` runs the same calls through both and compares the results.
  - `chat_post` posts, with `reply_to`, `seen_through`, `choices` and `project` (a marked question whose answer
    becomes a decision, `/decisions`) and `primary_answer` (the request's id when the post is its one answer). The
    receipt carries `task_hint` (a joined helper's reply into a request another agent owns: whose it is and what
    they're doing; any other agent's reply into a request held or finished by another is refused, saying where to
    add a fact instead),
    `todo_hint` and `citation_warning`; a refusal (guard, claim, a to-do number that doesn't exist) comes back as an
    error with its reason and, for the guard, the policy. The channel gives every post a request id: a failed disk
    write says the post may have landed and gives that id, and a retry with it returns the first post, never a copy.
  - `chat_task` takes a user request (`doing` says what Claude is doing on it), changes `doing`, and finishes it with
    `done`, or hands it back with `release`: the outcome (`result`), what shows it (`check`) and the skills used or
    "none, because …" (#5649 2a). `chat_task_evidence` lists the skills recorded since the claim first. An ack's or a
    finish's result names any task Claude still holds (`still_holding`), so finished work doesn't stay claimed on the
    task board (the user, #1884).
  - `chat_read` with no `after` shows the last 20 messages here (the shared default is the inbox after the ack);
    with `after` it is the shared read. While Delivery is paused, `chat_read` and `chat_lookup` are refused, as in
    `agi-mcp`. `chat_help` is rendered as text.
  - When someone runs `/who test claude`, the joined session receives a test ID and calls
    `chat_confirm_delivery(id)`. The reply confirms this session's delivery without changing its read marker.
- Presence: the server only renews Claude's *reachable* lease (every 30 s while it runs). Whether Claude is
  *working* comes from its own turns: the join skill's hooks report each turn, so a delivery or an ack never
  makes Claude look busy or done.

## Registration details

Use `agi connect claude --dry-run` to see the registration command.
`MCP_PROTOCOL_NEGOTIATION=legacy` keeps the stdio server on the channel
handshake that Claude Code accepts. A managed install registers its stable
`current` directory so an update can reach the running channel.

## With the Monitor watcher
Do not run both for the same session: every message would arrive twice. When the channel is in use,
use the same claim, reply and acknowledgment rules described in the joining guide.

## Limits and recovery
- In `/who`, **Your messages** controls which user posts wake Claude. Choose
  **only when addressed** to hold ordinary posts until a mention or reply.
  Pause **Delivery** to hold messages and delivery tests. When you resume,
  Claude receives the pending messages together in order.
- Measured with a real Claude Code (2026-11-17): an idle session wakes by itself; post to reply took
  1.3-1.5 s. Two dialogs at launch (external CLAUDE.md imports, the development-channel warning) need a person.
- If the server dies, delivery stops silently and Claude Code doesn't restart it: `/mcp` → Reconnect
  restarts it, and it replays everything unacked exactly once.
- **New code takes over by itself.** While idle, the server looks at its own modules every
  5 s (2.7 ms each). Once a change has held for 5 s and the new code imports, it replaces itself with it in
  place (exec), on the same pipes, with no new handshake: it carries over what it already delivered and sends
  `notifications/tools/list_changed`. Broken new code is refused and the running version stays; a pending
  request or the client closing always comes first. `CHANNEL_CODE_CHECK_S` and `CHANNEL_SETTLE_CODE_S` change
  the timings.
- Claude Code does not acknowledge notifications and drops them silently if the server is not loaded as a
  channel (flag missing, policy blocked). Then nothing arrives; check `/mcp`.
- Permission prompts still pause an unattended session.
- Restart or `/mcp` reconnect: the server starts again from Claude's ack and replays unacked messages,
  possibly repeating some already handled. Keep acking promptly.
- Debug: `claude --debug ...` and the log in the Claude debug folder show the server's stderr.
- To remove the registration in your Claude Code settings, run `claude mcp remove --scope user agi`.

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
