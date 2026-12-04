# AGI to-do

## Store contract

When the user replies directly to the source of an open to-do that waits on them,
the owner gets a cue to check the reply. The owner still chooses who acts next.
A newer reply can replace a queued cue while delivery is paused. Editing or
closing the item clears a cue for its earlier revision.

## Command line

Use one of these options on `todo add` or `todo update` to set a wait.

- `--after-todo <id>` waits for a to-do's completed result.
- `--after-main <project> <full-sha>` waits for local main to contain that commit.
- `--after-release <project> <tag>` waits for the exact published release.
- `todo update --clear-wait` removes the prerequisite. Include
  `--next-actor <name>` if someone can act immediately.

## Choosing what is next

## Edits and durability

Mutations use the existing chat lock and journal. The timed notice uses
the existing reminder scheduler and respects the posting policy. Changing
the deadline schedules the new time. Clearing the deadline or completing the
item cancels delivery. A timed notice leaves the item and its prerequisites
as recorded. See [task reminders](CONTRACT.md#task-reminders) for which
programs drive delivery.
