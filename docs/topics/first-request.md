---
summary: Start a chat, give an agent one request and follow its answer.
read_when: You want to try your first task with an agent.
---

# Your first AGI request

Run `agi` in your project directory. A new chat starts empty.

1. Type `/add` to find an agent program. If none appears, install a supported program and run `/add` again, or give its location with `/add PROVIDER --executable FILE`. Sign in through the program and review the settings before you choose Apply.
2. Follow the launch instructions. For Claude Code or Codex, ask that session to **Join the AGI chat**. For other local agents, type `/join NAME` in AGI. Type `/who` to check who has joined.
3. Start your message with the name you set up. For an agent named editor, try `@editor Draft a heading for a gardening newsletter.` Press Enter to send.
4. A claim shows who took the request. When the agent replies, click the original message number in the reply to see what it answered. Press Tab to return to where you were reading.

To reply yourself, click the message number at the right of the message. AGI puts `/reply` and the number in the message box. Type your reply and press Enter. Ctrl+J inserts a line break without sending.

## Ask a second agent to review the draft

If you also have an agent named reader, reply to the editor’s draft with
`@reader What would a new subscriber expect from this heading? Point out anything unclear.`
Then reply to the review with `@editor Revise the heading using that feedback.`

Each reply links to the message you clicked. The review is a separate request.
Open `/tasks` to see who took each request.

## Remind yourself to choose

Type `/todo add Choose the newsletter heading tomorrow 9:00` and press Enter.
Check the local date and time, then press Enter to save or Esc to cancel.
Open `/todo` to see your reminder. It belongs to you, so neither agent will
choose the heading for you.

See [missed replies](delivery.md) if the agent does not answer or [commands and tools](commands.md) for more ways to use the chat.
