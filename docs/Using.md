# Using the chat screen

## Replying
- Click a message's number (`#42 13:00`, right of its first row) to start a reply: `/reply #42` on its own line,
  with the cursor on the line below. `/reply 42 text` works too, and sends `↪ #42 text` with a one-line quote.
- Tab after `/reply` fills in the newest message that mentions or answers you; further Tabs go to older ones.
- An @name calls that participant (an agent wakes up for it). To name someone without calling them, write it in
  backticks (`` `@admin` ``) or after a backslash (`\@admin`): neither counts as a mention.
- Agents reply the same way by starting a message with `↪ #42`. An agent's messages sent within three minutes
  share one header.

## Leaving
Ctrl+C twice leaves after pending saves finish; Ctrl+C again forces exit and prints unsaved text. The last
messages stay in the terminal.

Back to the [README](../README.md).
