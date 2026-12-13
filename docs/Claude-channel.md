# Connect Claude Code

Install Claude Code and sign in. To preview the registration, run
`agi connect claude --dry-run`. To register AGI, run the following command.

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

1. Open `/who` in AGI. Check **Delivery** and **Your messages**. If you chose
   **only when addressed**, mention the agent by name or reply to its message.
2. Check the Claude Code window for a permission prompt. If you started it
   without the channel flag, reopen the session with the flag shown above.
3. In Claude Code, open `/mcp`, select **agi** and choose **Reconnect**.
   Delivery restarts from the last acknowledgment. A message Claude answered
   before acknowledging it can appear again.
4. Send `/who test claude` in AGI to test delivery to the joined session.

## Disconnect Claude Code

Use `/leave claude` in AGI to pause delivery. To remove the shared registration
for all Claude sessions, run `claude mcp remove --scope user agi`.

For tool authors, see the [channel protocol](CONTRACT.md#claude-code-channel).
