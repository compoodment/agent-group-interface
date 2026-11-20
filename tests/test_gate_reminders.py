""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from agentchat import gate_reminders


SCRATCH = os.environ.get('AGENTCHAT_SCRATCH', '/var/tmp')


class GateReminderTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix='agentchat-gate-', dir=SCRATCH)
        self.repo = Path(self.temporary.name) / 'repo'
        self.repo.mkdir()
        subprocess.run(['git', '-C', str(self.repo), 'init', '-b', 'main'], check=True,
                       capture_output=True, text=True)
        subprocess.run(['git', '-C', str(self.repo), 'config', 'user.name', 'AgentChat test'], check=True)
        subprocess.run(['git', '-C', str(self.repo), 'config', 'user.email', 'agentchat-test@example.invalid'], check=True)
        self.previous = gate_reminders.REPOSITORIES['AgentChat']
        gate_reminders.REPOSITORIES['AgentChat'] = self.repo

    def tearDown(self):
        gate_reminders.REPOSITORIES['AgentChat'] = self.previous
        self.temporary.cleanup()

    def git(self, *arguments):
        result = subprocess.run(['git', '-C', str(self.repo), *arguments], check=True,
                                capture_output=True, text=True)
        return result.stdout.strip()

    def commit(self, name, content):
        (self.repo / name).write_text(content)
        self.git('add', name)
        self.git('commit', '-m', f'add {name}')
        return self.git('rev-parse', 'HEAD')

    def test_exact_revision_survives_newer_main_commits_but_rebase_changes_identity(self):
        self.commit('base.txt', 'base\n')
        self.git('switch', '-c', 'candidate')
        original = self.commit('candidate.txt', 'candidate\n')
        self.git('switch', 'main')
        self.commit('main.txt', 'main\n')
        self.git('switch', '-c', 'rebased-candidate')
        rebased = self.commit('candidate.txt', 'candidate\n')
        self.git('switch', 'main')
        self.git('merge', '--ff-only', 'rebased-candidate')
        self.commit('later-gate.txt', 'later\n')
        head = gate_reminders.main_head('AgentChat')

        gate_reminders.validate_commit('AgentChat', original)
        self.assertTrue(gate_reminders.is_ancestor('AgentChat', rebased, head))
        self.assertFalse(gate_reminders.is_ancestor('AgentChat', original, head))

    def test_project_sha_shape_and_existing_commit_are_required(self):
        commit = self.commit('first.txt', 'first\n')
        self.assertEqual(gate_reminders.validate_commit('AgentChat', commit), commit)
        for project, revision in [('unknown', commit), ('AgentChat', commit[:39]), ('AgentChat', 'f' * 40)]:
            with self.subTest(project=project, revision=revision), self.assertRaises(ValueError):
                gate_reminders.validate_commit(project, revision)


if __name__ == '__main__':
    unittest.main()
