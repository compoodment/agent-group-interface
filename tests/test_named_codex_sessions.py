"""Two independent native watchers in a disposable room, using real local queue subprocesses."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tests'))
from bridge_native_fixture import NativeFixture, socket_address


class NamedCodexTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory(
            prefix='agi-two-watchers-', dir=os.environ.get('AGI_SCRATCH'))))
        from tests.scratch_chat import native_room
        native_room(self.root / "room")
        self.clients = {}
        for agent, number in [('writer', '1'), ('editor', '2')]:
            folder = self.root / agent
            folder.mkdir()
            thread = number * 8 + '-1111-4111-8111-111111111111'
            addr = stack.enter_context(socket_address(folder, 'native.sock'))
            native = NativeFixture(folder, thread, addr)
            stack.callback(native.close)
            self.clients[agent] = native

    def cli(self, agent, *args, code=0):
        client = self.clients[agent]
        env = dict(os.environ, AGI_DATA=str(self.root/'room'), CODEX_THREAD_ID=client.thread,
                   AGI_CODEX_SOCKET=str(client.path), FAKE_NATIVE_ROOT=str(client.root),
                   PATH=str(client.bin) + os.pathsep + os.environ['PATH'])
        result = subprocess.run([sys.executable, '-m', 'agi.cli', *args], env=env, cwd=ROOT,
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, code, result.stderr)
        if result.stdout.strip():
            return json.loads(result.stdout)

    def watcher(self, agent, action, *args, **kw):
        return self.cli(agent, 'bridge', action, *args, '--as', agent, **kw)

    def wait(self, check):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(.05)
        self.fail('expected watcher event did not arrive')

    def test_wakes_and_leave_are_scoped_to_the_exact_participant(self):
        for agent, client in self.clients.items():
            self.cli(agent, 'participant', 'register', agent, '--label', agent.title(),
                     '--colour', 'blue', '--provider', 'codex')
            self.cli(agent, 'participant', 'bind', agent, client.thread)
        writer, editor = self.clients.values()
        self.cli('writer', 'bridge', 'start', '--as', 'editor', code=1)
        with ExitStack() as stack:
            for agent in self.clients:
                state = self.watcher(agent, 'start')
                stack.callback(self.watcher, agent, 'stop')
                self.assertTrue(state['running'])
                self.assertEqual(state['thread'], self.clients[agent].thread)
            self.cli('writer', 'session', 'pause-delivery', 'writer')
            message = self.cli('editor', 'say', '--from', 'user', '@all check this')
            self.wait(editor.queues)
            self.assertFalse(writer.queues())
            pending = self.watcher('editor', 'status')['pending']['id']
            self.watcher('editor', 'accepts', pending)
            self.cli('writer', 'bridge', 'accepts', pending, '--as', 'editor', code=2)
            self.cli('editor', 'ack', '--as', 'editor', str(message['id']))
            self.watcher('editor', 'accepts', pending, code=2)
            self.cli('writer', 'session', 'resume-delivery', 'writer')
            self.wait(writer.queues)
            other = self.watcher('writer', 'status')['pending']['id']
            self.assertNotEqual(other, pending)
            self.watcher('writer', 'accepts', other)
            self.watcher('writer', 'accepts', pending, code=2)
            self.cli('editor', 'session', 'leave', 'editor')
            self.watcher('writer', 'accepts', other)
            for agent, client in self.clients.items():
                self.assertIn('--as ' + agent, client.queues()[0][4])
                self.assertEqual(client.queues()[0][2], client.thread)
                self.assertFalse(client.errors)


if __name__ == '__main__':
    unittest.main()
