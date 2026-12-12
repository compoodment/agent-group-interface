"""Exercise installed skill reads and receipts through the normal launcher."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRATCH = os.environ.get("AGI_SCRATCH")


class SkillReceiptsTests(unittest.TestCase):
    def test_read_records_exact_bytes_and_latest_version_by_agent(self):
        with tempfile.TemporaryDirectory(prefix='agi-skill-', dir=SCRATCH) as scratch:
            folder = Path(scratch)
            data = folder / 'data'
            from tests.scratch_chat import native_room
            native_room(data)
            source = folder / 'workspace' / 'receipt-fixture' / 'SKILL.md'
            source.parent.mkdir(parents=True)
            env = dict(os.environ, AGI_DATA=str(data), AGI_SKILLS_DIR=str(source.parents[1]))

            def skill(*args):
                return subprocess.run([str(ROOT / 'bin/agi'), 'skill', *args], env=env, check=True,
                                      capture_output=True, timeout=10).stdout

            self.assertEqual(json.loads(skill('list', '--as', 'codex')), [])
            self.assertEqual([p.name for p in data.iterdir()], ["participants.json"])
            first = b'# Initial skill\r\n\r\nRead the selected file.\r\n'
            source.write_bytes(first)
            (folder / 'AGENTS.md').write_text('Workspace rules', encoding='utf-8')
            index = source.parents[1] / 'README.md'
            index.write_text('Skill index', encoding='utf-8')
            rules = json.loads(skill('status', '--as', 'codex'))['rules_sha256']
            self.assertRegex(rules, r'^[0-9a-f]{64}$')
            self.assertEqual([p.name for p in data.iterdir()], ["participants.json"])
            self.assertEqual(skill('read', '--as', 'codex', 'receipt-fixture'), first)
            before, = json.loads(skill('list', '--as', 'codex'))
            self.assertEqual(before['sha256'], hashlib.sha256(first).hexdigest())
            self.assertEqual(before['path'], str(source.resolve()))
            self.assertEqual(json.loads(skill('list', '--as', 'claude')), [])

            second = b'# Updated skill\n\nCheck the result.\n'
            source.write_bytes(second)
            changed = json.loads(skill('status', '--as', 'codex', '--expected-rules', rules))
            self.assertFalse(changed['rules_changed'])
            self.assertEqual(changed['stale_skills'], [
                {'name': 'receipt-fixture', 'read_sha256': before['sha256'],
                 'current_sha256': hashlib.sha256(second).hexdigest()},
            ])
            index.write_text('Updated skill index', encoding='utf-8')
            replacement = json.loads(skill('record', '--as', 'codex', 'receipt-fixture'))
            self.assertGreater(replacement['read_at'], before['read_at'])
            self.assertEqual(replacement['sha256'], hashlib.sha256(second).hexdigest())
            self.assertEqual(json.loads(skill('list', '--as', 'codex')), [replacement])
            changed = json.loads(skill('status', '--as', 'codex', '--expected-rules', rules))
            self.assertTrue(changed['rules_changed'])
            self.assertEqual(changed['stale_skills'], [])
            self.assertEqual(list((data / 'cursors').iterdir()), [])
            self.assertEqual(list((data / 'chat').iterdir()), [])

            rejected = subprocess.run([str(ROOT / 'bin/agi'), 'skill', 'record', '--as', 'codex', '../receipt-fixture'],
                                      env=env, capture_output=True, timeout=10)
            self.assertNotEqual(rejected.returncode, 0)
            self.assertIn(b'without a path', rejected.stderr)


if __name__ == '__main__':
    unittest.main()
