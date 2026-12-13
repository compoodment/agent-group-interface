"""Claiming keeps the others out (#25215: three agents answered a request one of them had claimed). An agent's reply
straight to a user's request that another agent holds, has answered or held until it finished it is refused; a fact
for the owner goes as a reply to the owner's answer, and a helper who joined the task may still reply."""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from test_store import StoreFixture  # noqa: E402

from agi import store  # noqa: E402


class ClaimedReplyTests(StoreFixture):
    def request(self):
        asked = store.append_message("user", "@claude @codex why are there two windows?")
        store.take_task("codex", asked["id"])
        return asked["id"]

    def test_a_reply_to_a_request_another_agent_holds_is_refused_even_naming_it(self):
        asked = self.request()
        with self.assertRaisesRegex(store.ClaimConflict, "codex's request"):
            store.append_message("claude", "Both came from restarts.", reply_to=asked)
        with self.assertRaisesRegex(store.ClaimConflict, "codex's request"):   # @codex mid-text (Codex, #25220)
            store.append_message("claude", f"↪ #{asked} Two restarts; @codex please close the extra one.")

    def test_after_the_owner_answers_and_finishes_a_correction_goes_to_its_answer(self):
        asked = self.request()
        answer = store.append_message("codex", "Two restarts overlapped; one is closed now.", primary_answer=asked)
        store.release_task("codex", asked, done=True, result="answered", check="one window left",
                           skills="none, because it was a status answer")
        with self.assertRaisesRegex(store.ClaimConflict, f"was finished by codex. To add something, reply to codex's answer #{answer['id']}"):
            store.append_message("claude", "Also: mine was the first.", reply_to=asked)
        added = store.append_message("claude", "Also: mine was the first.", reply_to=answer["id"])
        self.assertEqual(added["reply_to"], answer["id"])

    def test_after_a_handoff_the_finisher_and_the_answers_author_are_named_apart(self):
        # Codex, #25238: Codex answered, handed off, Claude finished; Codex is pointed at no one's request but
        # Claude's, and to Codex's own answer only as the author
        asked = self.request()
        answer = store.append_message("codex", "First result", primary_answer=asked)
        store.release_task("codex", asked, handoff_to="claude", result="r", check="c", skills="none, because test")
        store.take_task("claude", asked)
        store.release_task("claude", asked, done=True, result="r", check="c", skills="none, because test")
        self.assertTrue(answer["id"])
        with self.assertRaisesRegex(store.ClaimConflict, "was finished by claude.*post to claude"):
            store.append_message("codex", "More.", reply_to=asked)        # its own answer: nothing to reply to

    def test_finished_without_an_answer_points_to_the_finisher_not_a_join(self):
        asked = self.request()
        store.release_task("codex", asked, done=True, result="r", check="c", skills="none, because test")
        with self.assertRaisesRegex(store.ClaimConflict, "post to codex without replying"):
            store.append_message("claude", "More.", reply_to=asked)

    def test_the_owner_a_helper_and_an_unclaimed_request_are_free(self):
        asked = self.request()
        store.append_message("codex", "Checking.", reply_to=asked)                  # the owner
        store.join_task("claude", asked)
        store.append_message("claude", "I closed mine.", reply_to=asked)            # a joined helper
        open_request = store.append_message("user", "@claude anything else?")
        store.append_message("claude", "No.", reply_to=open_request["id"])          # nobody holds it


if __name__ == "__main__":
    unittest.main()
