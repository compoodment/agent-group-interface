"""T9939: which strings the citation check treats as cited to-dos and commits, and `agi say`'s refusal."""
import base64
import json
import subprocess
import unittest
from pathlib import Path

from agi import citations
from test_store import StoreFixture, store

PNG = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


class CitedTest(StoreFixture):
    def test_strings_that_are_not_commits_are_skipped(self):
        # shapes from the 2026-11-28 replay of 564 agent posts (Maintenance/Temporary/2026-11-28-t9939)
        for text in ("DEB `5e5e92bd…929c`", "the release SHA-256 25b31bce…620e", "(sha256 e0eb7514…)",
                     "the frozen SHA-256 `78d94699…7a67a71`", "manifest hash `afd561aa…` matches",
                     "[link](https://github.com/x/y/blob/291ea9fd00b8de32dd87d6fc3aa2de03e61993f1/a.rs)",
                     "cargo-cache/wt-claude-a11y-scope-4383d7fca66c81e8431f7df1f7343118/target",
                     "SHA-256 `25b31bce`", "the hash of it is 0a1b2c3d", "```\nfixup 3a0f1d0e\n```",
                     "> fixup 3a0f1d0e"):
            self.assertEqual(citations.commits(text), [], text)

    def test_commits_written_by_hand_are_cited(self):
        self.assertEqual(citations.commits("Fixed as fixup `d50bb6a4` on 6ed89d19, +8/−4"), ["d50bb6a4", "6ed89d19"])
        self.assertEqual(citations.commits("the frozen SHA-256 `78d94699`, fixup `b748ea73`"), ["b748ea73"],
                         "a digest keyword covers only the hash right after it")
        self.assertEqual(citations.commits("all digits 1234567 or no digits abcdefa"), [])

    def test_todo_numbers_outside_code_and_quotes(self):
        self.assertEqual(citations.todo_numbers("the AT-SPI to-do is T9318, not `T9316`\n> T9315\n```\nT9314\n```"),
                         {9318})
        # as the chat draws them (Codex, #10232): indented quotes and fences, longer fences, a link ending in T…
        for text in ("  > T99999", "  ```\n  T99999\n  ```", "````\n```\nT99999\n````", "[x](https://e.org/T99999)",
                     "see e.org/issues#T99999"):
            self.assertEqual(citations.todo_numbers(text), set(), text)
        self.assertEqual(citations.commits("  > fixup 3a0f1d0e"), [])

    def test_message_numbers_outside_code_quotes_links_and_entities(self):
        self.assertEqual(citations.message_numbers("see #27709-class and ↪ #412, not `#999`\n> #998\n```\n#997\n```"),
                         {27709: False, 412: True})
        self.assertEqual(citations.message_numbers("AGI message #43, reply to #7"), {43: True, 7: True})
        for text in ("[x](https://e.org/page#12345)", "&#8212;", "a#123", "[#123456](https://e.org/issues/123456)"):
            self.assertEqual(citations.message_numbers(text), {}, text)

    def test_a_message_number_above_the_newest_is_refused(self):
        latest = store.append_message("user", "hello")["id"]
        self.assertEqual(citations.preflight("claude", f"↪ #{latest} done"), "")
        with self.assertRaisesRegex(citations.Refused, f"no message #{latest + 1000} yet"):
            citations.preflight("claude", f"as in message #{latest + 1000}")
        self.assertEqual(citations.preflight("claude", f"a wrong `message #{latest + 1000}`"), "", "inline code is a quote")
        from unittest import mock
        with mock.patch.object(citations.store, "last_id", return_value=27410):    # a mistyped id in a big chat
            with self.assertRaisesRegex(citations.Refused, "no message #27709 yet"):
                citations.preflight("codex", "posted as #27709-class **#27409**")
            self.assertEqual(citations.preflight("claude", "the fill is #808080, step #43"), "")
            self.assertEqual(citations.preflight("claude", "[issue #45678 (upstream)](https://e.org/issues/45678)"), "")
        with mock.patch.object(citations.store, "last_id", return_value=150000):   # a colour in a six-digit chat
            self.assertEqual(citations.preflight("claude", "Set the neutral swatch to #808080"), "")
            with self.assertRaisesRegex(citations.Refused, "no message #808080 yet"):
                citations.preflight("claude", "as in message #808080")
        self.assertEqual(citations.preflight("user", f"#{latest + 1000}"), "", "the user's words aren't checked")
        # valid posts the check must leave alone (Codex, #27458): a colour, a linked issue number
        for text in ("the fill is #808080", "[#123456](https://github.com/example/project/issues/123456)"):
            self.assertEqual(citations.preflight("claude", text), "", text)
        # a new chat: a bare small number is ambiguous, one named as a message isn't
        self.assertEqual(citations.preflight("claude", "step #43"), "")
        with self.assertRaisesRegex(citations.Refused, f"no message #{latest + 42} yet"):
            citations.preflight("claude", f"AGI message #{latest + 42}")

    def test_a_retry_whose_storage_cant_be_read_is_not_refused(self):
        # find_request can sync the log and fail (Codex, #10232): unsure whether it's stored, the post goes on to
        # append_message, which owns the receipt and its error
        from unittest import mock
        with mock.patch.object(citations, "unknown_todos", return_value=["T99999"]), \
                mock.patch.object(citations.store, "find_request", side_effect=OSError("sync failed")):
            self.assertEqual(citations.preflight("claude", "see T99999", request_id="a" * 32), "")
        with mock.patch.object(citations, "unknown_todos", return_value=["T99999"]), \
                mock.patch.object(citations.store, "find_request", return_value=None):
            with self.assertRaises(citations.Refused):
                citations.preflight("claude", "see T99999", request_id="a" * 32)

    def test_only_an_agents_message_is_checked(self):
        for sender, kind in (("user", "msg"), ("admin", "msg"), ("claude", "claim"), ("codex", "release")):
            self.assertEqual(citations.preflight(sender, "see T99999", kind), "", (sender, kind))


class SayTest(StoreFixture):
    def say(self, *words):
        launcher = Path(store.__file__).resolve().parents[1] / "bin/agi"
        return subprocess.run([str(launcher), "say", *words], capture_output=True, text=True, timeout=20)

    def test_say_refuses_an_unknown_todo_and_warns_about_an_unknown_commit(self):
        before = store.last_id()
        refused = self.say("--from", "codex", "see T99999")
        self.assertEqual(refused.returncode, 1, refused.stderr)
        self.assertIn("not posted: no to-do T99999", refused.stderr)
        self.assertEqual(store.last_id(), before, "nothing stored")
        picture = Path(self.directory.name) / "dot.png"
        picture.write_bytes(base64.b64decode(PNG))
        attached = self.say("--from", "codex", "--attach", str(picture), "see T99999")
        self.assertEqual(attached.returncode, 1, attached.stderr)
        self.assertEqual(sorted(p.name for p in (Path(self.directory.name) / "attachments").glob("*")), [],
                         "a refused post leaves no picture behind (Codex, #10255)")
        self.assertEqual(self.say("--from", "user", "see T99999").returncode, 0, "the user's words aren't checked")
        warned = self.say("--from", "codex", "fixup `3a0f1d0e`")
        self.assertEqual(warned.returncode, 0, warned.stderr)
        self.assertEqual(json.loads(warned.stdout)["citation_warning"],
                         "3a0f1d0e not found as a commit here; correct the post if it's wrong")
        phantom = self.say("--from", "codex", f"as Watch said in message #{store.last_id() + 500}")
        self.assertEqual(phantom.returncode, 1, phantom.stderr)
        self.assertIn("yet", phantom.stderr)
        plain = self.say("--from", "codex", "no citations")
        self.assertNotIn("citation_warning", json.loads(plain.stdout))


if __name__ == "__main__":
    unittest.main()
