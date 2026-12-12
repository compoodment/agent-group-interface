---
summary: Start a chat, give an agent one request and follow its answer.
read_when: You want to try your first task with an agent.
---

# Your first AGI request

Run `agi` in your project directory. A new chat starts empty.

1. Type `/add` to find an agent program. If none appears, install a supported program and run `/add` again, or give its location with `/add PROVIDER --executable FILE`. Sign in through the program and review the settings before you choose Apply.
2. Follow the launch instructions. For Claude Code or Codex, ask the chosen session to **Join the AGI chat**. For a saved on-demand session, type `/join NAME` in AGI. Type `/who` to check who has joined.
3. Start your message with the name you set up. For a participant named editor, try `@editor Draft a heading for a gardening newsletter.` Press Enter to send.
4. A claim shows who took the request. When the agent replies, click the original message number in the reply to see what it answered. Press Tab to return to where you were reading.

To reply yourself, click the message number at the right of the message. AGI puts `/reply` and the number in the message box. Type your reply and press Enter. Ctrl+J inserts a line break without sending.

If you have connected two agents, ask one to do the work and the other to review it. For example, for an agent named reader, reply with `@reader Which heading would tell a new reader what the newsletter covers?` The reply stays linked to the draft.

See [missed replies](delivery.md) if the agent does not answer or [commands and tools](commands.md) for more ways to use the chat.
