"""A restart an agent makes never adds a second chat window (#25168): with AGI_ONLY_WINDOW=1 the screen refuses when a
window already runs on the chat; a person opening another window on purpose still can (Codex, #25184)."""

import io
import os
import unittest
from contextlib import redirect_stderr
from unittest import mock

import sys

sys.path.insert(0, os.path.dirname(__file__))
from scratch_chat import setUpModule, tearDownModule  # noqa: E402,F401  (no test touches the live chat; Codex #25199)

from agi import runtime  # noqa: E402
from agi.ui import app  # noqa: E402


class OneWindowTests(unittest.TestCase):
    def launch(self, environment, running, records=True):
        opened = []
        rows = [dict(pid=pid, role="screen", agent=None, version="x", revision="y") for pid in running]
        errors = io.StringIO()
        with mock.patch.dict(os.environ, environment), \
                mock.patch.object(app.sys.stdin, "isatty", return_value=True), \
                mock.patch.object(app.sys.stdout, "isatty", return_value=True), \
                mock.patch.object(runtime, "processes", side_effect=lambda: list(rows)), \
                mock.patch.object(runtime, "record", side_effect=lambda role, agent: rows.append(
                    dict(pid=os.getpid(), role=role, agent=agent, version="x", revision="y")) if records else None), \
                mock.patch.object(app, "detect_theme", return_value="dark"), \
                mock.patch.object(app.ui_state, "user_settings", return_value={"theme": "auto"}), \
                mock.patch.object(app.curses, "wrapper", side_effect=lambda *args: opened.append(True)), \
                mock.patch.object(app, "_goodbye"), mock.patch.object(app.signal, "signal"), \
                redirect_stderr(errors):
            status = app.main()
        return status, bool(opened), errors.getvalue()

    def test_an_agents_launch_is_refused_while_a_window_is_open(self):
        status, opened, said = self.launch({"AGI_ONLY_WINDOW": "1"}, running=[4242])
        self.assertEqual((status, opened), (1, False))
        self.assertIn("already open in a window (process 4242)", said)

    def test_an_agents_launch_opens_when_no_window_is_open(self):
        status, opened, _ = self.launch({"AGI_ONLY_WINDOW": "1"}, running=[])
        self.assertEqual((status, opened), (0, True))

    def test_a_person_can_open_a_second_window(self):
        environment = {key: value for key, value in os.environ.items() if key != "AGI_ONLY_WINDOW"}
        with mock.patch.dict(os.environ, environment, clear=True):
            status, opened, _ = self.launch({}, running=[4242])
        self.assertEqual((status, opened), (0, True))

    def test_an_agents_launch_that_cant_register_does_not_open(self):
        # Codex, #25190: recording is best effort; an unrecorded window would be invisible to the next launch
        status, opened, said = self.launch({"AGI_ONLY_WINDOW": "1"}, running=[], records=False)
        self.assertEqual((status, opened), (1, False))
        self.assertIn("couldn't register itself", said)

    def test_two_agent_launches_at_once_open_one_window(self):
        # Codex, #25190: the check and the record were separate; two launches could both pass. Real processes,
        # real records, real lock, in a scratch chat: the second waits for the first's record and refuses
        import subprocess
        import sys
        import tempfile
        import textwrap
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH")) as data:
            from tests.scratch_chat import native_room
            native_room(data)
            script = textwrap.dedent("""
                import os, sys, time
                from unittest import mock
                from agi.ui import app
                from agi import runtime
                real = runtime.processes
                def slow():                          # widen the window between the check and the record
                    found = real(); time.sleep(0.5); return found
                with mock.patch.object(app.sys.stdin, "isatty", return_value=True), \\
                        mock.patch.object(app.sys.stdout, "isatty", return_value=True), \\
                        mock.patch.object(runtime, "processes", side_effect=slow), \\
                        mock.patch.object(app, "detect_theme", return_value="dark"), \\
                        mock.patch.object(app.curses, "wrapper", side_effect=lambda *a: time.sleep(3)), \\
                        mock.patch.object(app, "_goodbye"):
                    sys.exit(app.main())
                """)
            environment = dict(os.environ, AGI_DATA=data, AGI_ONLY_WINDOW="1", PYTHONPATH=str(root))
            launches = [subprocess.Popen([sys.executable, "-c", script], env=environment, cwd=root,
                                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
                        for _ in range(2)]
            results = sorted((launch.wait(30), launch.stderr.read()) for launch in launches)
            for launch in launches:
                launch.stderr.close()
        self.assertEqual([status for status, _ in results], [0, 1], results)
        self.assertIn("already open in a window", results[1][1])


if __name__ == "__main__":
    unittest.main()
