"""Routing through task assignment, prose mentions and reply lookups."""
import unittest

from agi import store
from test_store import StoreFixture, TASK_CHECK, TASK_RESULT, TASK_SKILLS


class AddressingTests(StoreFixture):
    def test_quoted_and_partial_mentions_do_not_assign_a_task(self):
        examples = ['what does `@claude` mean?', '``@claude`` is code',
                    '```text\n@claude\n```', '~~~\n@claude\n~~~~',
                    '> @claude old quotation', '    @claude code', '\t@claude code',
                    ' \t@claude code', '  \t@claude code', '   \t@claude code',
                    'mail@claude.example', 'team-@claude.example', 'ops+@ClAuDe.example.org',
                    '@claude-old', r'\@claude literal']
        for text in examples:
            with self.subTest(text=text):
                self.assertEqual(store.routing().mentioned_agents(text), set())
                request = store.append_message('user', text)
                claim = store.take_task('codex', request['id'])
                self.assertEqual(claim['sender'], 'codex')
                store.release_task('codex', request['id'], result=TASK_RESULT, check=TASK_CHECK, skills=TASK_SKILLS)
        self.assertEqual(store.routing().mentioned_agents('@ClAuDe please act'), {'claude'})
        self.assertEqual(store.routing().mentioned_agents('@all please act'), {'claude', 'codex'})
        store.configure_agent('gemini', 'Gemini', 'violet')
        self.assertEqual(store.routing().mentioned_agents('@all please act'), {'claude', 'codex', 'gemini'})
        self.assertEqual(store.routing().mentioned_agents('@gemini please act'), {'gemini'})
        self.assertEqual(store.routing().mentioned_agents('`@claude` example; @codex act'), {'codex'})
        self.assertEqual(store.routing().mentioned_agents('```\n@codex unclosed'), set())
        for text in ('(@claude), please act', '+@claude please act', 'again-@claude.', '   @claude please act'):
            with self.subTest(text=text):
                self.assertEqual(store.routing().mentioned_agents(text), {'claude'})

    def test_inline_code_uses_whole_backtick_runs(self):
        self.assertEqual(store.routing().mentioned_agents('prefix `` @codex ` text ``'), set())
        self.assertEqual(store.routing().mentioned_agents('@co`example`dex'), set())
        # One long unmatched run must remain prose without regex backtracking.
        self.assertEqual(store.routing().mentioned_agents('prefix '+ '`'*16000 + ' @codex'), {'codex'})
        self.assertEqual(store.routing().mentioned_agents('prefix ` example @claude'), {'claude'})

    def test_addressed_to_recognizes_mentions_and_exact_reply_targets(self):
        user = self.user('question')
        codex = store.append_message('codex', 'answer')
        claim = store.append_message('codex', 'review.py', 'claim')
        message = dict(sender='claude', kind='msg')
        for text, recipient, expected in (
            ('@CoDeX please check', 'codex', True),
            ('@all please check', 'claude', False),
            ('`@codex` is an example', 'codex', False),
            ('Contact ops+@codex.example; (@claude), please check', 'codex', False),
            ('@you this is ready', store.USER, True),
            ('Contact ops+@user.example.', store.USER, False),
            (f"↪ #{codex['id']} response", 'codex', True),
            (f"↪ #{user['id']} response", 'codex', False),
            (f"↪ #{claim['id']} response", 'codex', False),
            ('↪ #0 response', 'codex', False),
            (f"↪ #{codex['id']}suffix", 'codex', False),
            ('↪ #1234567890123 response', 'codex', False),
        ):
            with self.subTest(text=text, recipient=recipient):
                self.assertIs(store.routing().addressed_to(dict(message, text=text), recipient), expected)
        reply = dict(message, text=f"↪ #{user['id']} response")
        self.assertTrue(store.routing(lookup={user['id']: user}.get).addressed_to(reply, store.USER))
        self.assertFalse(store.routing(lookup={}.get).addressed_to(reply, store.USER))
        self.assertFalse(store.routing().addressed_to(dict(reply, kind='claim'), store.USER))

    def test_room_names_and_lookup_are_bound_for_one_read(self):
        message = dict(id=3, kind="msg", sender="claude", text="↪ #1 reply")
        target = dict(id=1, kind="msg", sender="codex")
        original = store.routing(lookup={1: target}.get)
        store.configure_agent("gemini", "Gemini", "violet")
        current = store.routing(lookup={}.get)
        self.assertEqual(original.mentioned_agents("@all"), {"claude", "codex"})
        self.assertEqual(current.mentioned_agents("@all"), {"claude", "codex", "gemini"})
        self.assertTrue(original.addressed_to(message, "codex"))
        self.assertFalse(current.addressed_to(message, "codex"))


if __name__ == "__main__":
    unittest.main()
