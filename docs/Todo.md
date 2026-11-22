# AGI to-do

## Store contract

## Command line

Use one of these options on `todo add` or `todo update` to set a wait.

- `--after-todo <id>` waits for a to-do's completed result.
- `--after-main <project> <full-sha>` waits for local main to contain that commit.
- `--after-release <project> <tag>` waits for the exact published release.
- `todo update --clear-wait` removes the prerequisite. Include
  `--next-actor <name>` if someone can act immediately.

Commands return JSON. For an item waiting on a prerequisite, omit
`--next-actor` on add or use `--clear-next-actor` on update. Run
`agi todo add --help` or `agi todo update --help` for the optional deadline,
reference and retry arguments.

## Choosing what is next

## Edits and durability

Mutations use the existing chat lock and journal. The timed notice uses
the existing reminder scheduler and respects the posting policy. Changing
the deadline schedules the new time. Clearing the deadline or completing the
item cancels delivery. A timed notice leaves the item and its prerequisites
as recorded. See [task reminders](CONTRACT.md#task-reminders) for which
programs drive delivery.
