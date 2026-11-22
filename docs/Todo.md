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
