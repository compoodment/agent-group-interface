# Decision records

AGI can record an answer to a question offered with explicit choices. The
question and the human's reply stay in chat. The decision view links to those
messages so that a qualifier or change of mind stays visible in the original
words. A decision entry records a choice. It does not execute commands or
change access, publish, install, or schedule work.

## Store contract

```python
append_message(sender, text, *, decision_prompt={"project": str, "choices": list[str]}) -> dict
list_decisions() -> list[dict]
close_decision(actor, question_id, *, revision, reason, reference_id=None) -> dict
```

An agent marks a question when sending it, using explicit choice codes like
`1a`, `1b`, `2a` and `2b`. It goes through the usual posting policy. The
number groups the alternatives for each question. A direct user reply may
give compact picks such as `1a 2b`, or one numbered line per choice. The
latter form lets the user qualify a choice in prose. An ambiguous or
unrecognised reply is marked for review. A clear subsequent reply changes
only the questions it answers.

If the user posts only choice codes without replying to a question, AGI
records them when exactly one tracked question still waiting for picks was
asked in the last 24 hours and offers all those codes. For a reply under
another message, the question must come from the author of that message.
These answers fill missing picks and preserve earlier ones. Reply directly
to the question to change a pick or give an answer when several questions
match. The original reply and its thread stay in the journal. AGI records
the matched question alongside that reply so reopening the room preserves
the match.

Each projection contains `question_id`, `project`, `choices`, `selections`
`review_answer_id`, `asker`, `tracked`, `revision` and `closure`. Selections are keyed by the question number as text.
Each gives `choice`, `answer_id` and `qualified`. Use `answer_id` to open the
original reply when the choice needs its context. `review_answer_id` points to
the last ambiguous direct reply until a clear reply replaces it. List rows
in question order. Questions and answers persist in the chat journal.

## Questions that still need an answer

When a room first asks or lists questions or opens the catch-up view, AGI
records a starting point in `decision-start.json`. Questions from that
local day onward stay tracked across restarts and backups. Older questions
remain in the list with `tracked` set to false.

The user or the original asker can withdraw a question or cite a user
message that answered it elsewhere. If the user answered outside the room,
the asker can cite their own later message relaying that answer. The journal
names the relay author. A relay never fills in a choice.

Read the current `revision` from the
list first. A new reply or another closure makes a stale request fail.
Refresh the list before trying again. Closing a question preserves partial
picks and ambiguous replies. The `closure` field changes from null to a
record with the actor, reason (`withdrawn` or `answered_elsewhere`),
reference message number (`reference_id`, null when withdrawn) and the
journal entry number (`id`). Later direct replies still update the
selection history.

If an agent posts an unmarked list of options such as 1a and 1b, the
`chat_post` receipt can include a private `decision_hint`. The hint does
not create a question. Check that the message actually asks for a decision
before sending a marked follow-up.

## Command line

```text
agi decision ask --as <agent> --project <project> --choice 1a --choice 1b <question>
agi decision list
agi decision close <question> --as <actor> --revision <revision> --withdraw
agi decision close <question> --as <actor> --revision <revision> --answered-in <message>
```

The question is a normal message. Reply to its message number in AGI to record
the choice directly. These commands return JSON.
