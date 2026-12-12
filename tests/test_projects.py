"""Projects and runners from one machine-local setting (T23801, T23802; T23838 point 2, #24390, #24392): a third
project, two runners, a project with none, two projects sharing one runner, a linked worktree, and settings refused
whole. Every repository here is disposable."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agi import gate_reminders, gates, projects


SCRATCH = os.environ.get("AGI_SCRATCH")


def git(*args):
    subprocess.run(["git", *map(str, args)], check=True, capture_output=True, text=True)


class ProjectsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="agi-projects-", dir=SCRATCH)
        self.root = Path(self.temporary.name)
        for name in ("one", "two", "three"):
            repo = self.root / name
            git("init", "-q", "-b", "main", repo)
            git("-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q",
                "--allow-empty", "-m", name)
        git("-C", self.root / "two", "worktree", "add", "-q", "-b", "side", self.root / "two-linked")
        self.status = {name: self.root / f"status-{name}" for name in ("north", "south")}
        for path in self.status.values():
            path.mkdir()
        self.setting = {
            "projects": [
                {"id": "One", "label": "First", "repo": str(self.root / "one"), "runners": ["north"]},
                {"id": "Two", "label": "Second", "repo": str(self.root / "two-linked"), "runners": ["north", "south"]},
                {"id": "Three", "label": "Third", "repo": str(self.root / "three")},     # no runner at all
            ],
            "runners": [{"id": "north", "label": "North", "status": str(self.status["north"])},
                        {"id": "south", "label": "South", "status": str(self.status["south"])}],
        }
        self.use(self.setting)

    def tearDown(self):
        projects._load.cache_clear()
        self.temporary.cleanup()

    def use(self, setting):
        patcher = mock.patch.dict(os.environ, AGI_PROJECTS=json.dumps(setting) if setting is not None else "")
        patcher.start()
        self.addCleanup(patcher.stop)
        projects._load.cache_clear()

    def record(self, runner, state, project=None, **more):
        run_id = os.urandom(16).hex()
        record = dict(version=1, run_id=run_id, pid=os.getpid(), boot_id=gates._boot_id(),
                      process_started=gates._process_start(os.getpid()), state=state, branch=f"branch-{run_id[:4]}",
                      started_at=time.time() - 5, updated_at=time.time(), **more)
        if project is not None:
            record["project"] = project
        (self.status[runner] / f"{run_id}.json").write_text(json.dumps(record))
        return record

    def test_ids_and_labels_find_the_same_project_and_stored_ids_never_change(self):
        self.assertEqual(gate_reminders.project_id("second"), "Two")
        self.assertEqual(gate_reminders.project_id("TWO"), "Two")
        self.assertEqual(gate_reminders.display_name("Two"), "Second")
        self.assertEqual(gate_reminders.display_name("Gone"), "Gone")           # an id no longer set up reads as itself
        with self.assertRaisesRegex(ValueError, "First, Second or Third"):
            gate_reminders.project_id("Fourth")

    def test_a_linked_worktree_reads_its_main_through_the_common_git_directory(self):
        head = subprocess.run(["git", "-C", self.root / "two", "rev-parse", "main"], capture_output=True,
                              text=True, check=True).stdout.strip()
        self.assertEqual(projects.find("Two").common(), (self.root / "two" / ".git").resolve())
        self.assertEqual(gate_reminders.main_head("Two"), head)

    def test_a_runner_shared_by_two_projects_shows_its_check_only_under_the_project_it_names(self):
        # Codex, #24392: one runner's pass must not appear under two projects
        self.record("north", "running", project="Two", running_at=time.time())
        self.record("north", "waiting", project="One")
        self.record("north", "waiting")                                     # names no project: shared, so nobody's
        rows = {row.label: row for row in gates.snapshot()}
        self.assertEqual(set(rows), {"First", "Second", "Third", "North", "South"})
        north = rows["North"]
        self.assertTrue(north.runner)
        self.assertEqual((north.stage, north.project), ("Running", "Two"))
        self.assertEqual(sorted(wanted or "" for _, wanted in north.waiting), ["", "One"])
        self.assertEqual((rows["South"].stage, rows["South"].project), ("Idle", None))
        self.assertFalse(rows["Third"].runner)

    def test_a_project_may_use_its_id_as_its_label(self):
        self.setting["projects"][0]["label"] = "one"
        self.use(self.setting)
        self.assertEqual(gate_reminders.project_id("ONE"), "One")

    def test_two_waiting_checks_on_one_branch_sort_whether_or_not_they_name_a_project(self):
        # Codex, #24468: ("main", None) beside ("main", "One") raised TypeError
        self.record("north", "waiting", project="One", branch_name="main")
        for record in self.status["north"].glob("*.json"):
            data = json.loads(record.read_text())
            data["branch"] = "main"
            record.write_text(json.dumps(data))
        second = self.record("north", "waiting")
        path = self.status["north"] / f"{second['run_id']}.json"
        path.write_text(json.dumps(dict(second, branch="main")))
        north = next(row for row in gates.snapshot() if row.label == "North")
        self.assertEqual(north.waiting, (("main", None), ("main", "One")))

    def test_a_runner_with_one_project_owns_records_that_name_none(self):
        self.setting["projects"][1]["runners"] = ["south"]                  # north now serves only First
        self.use(self.setting)
        self.record("north", "running", running_at=time.time())
        self.assertEqual(next(row for row in gates.snapshot() if row.label == "North").project, "One")

    def test_a_runner_naming_a_project_it_doesnt_serve_is_nobodys(self):
        self.record("south", "running", project="One", running_at=time.time())   # south serves only Second
        self.assertIsNone(next(row for row in gates.snapshot() if row.label == "South").project)

    def test_each_runners_last_check_is_filed_under_the_runner(self):
        self.record("south", "finished", project="Two", outcome="passed")
        self.assertEqual([(run["project"], run["outcome"]) for run in gates.receipts()], [("South", "passed")])

    def test_a_configured_project_whose_repository_is_missing_still_has_a_row(self):
        # Codex, #24548: an empty board read as "no projects set up" though one was configured
        self.use({"projects": [{"id": "Gone", "label": "Gone", "repo": str(self.root / "missing")}]})
        self.assertEqual([(row.label, row.stage) for row in gates.snapshot()], [("Gone", "Status unavailable")])

    def test_unset_means_no_projects_no_board_and_a_plain_refusal(self):
        self.use(None)
        self.assertEqual((projects.all_projects(), projects.runners(), gates.snapshot(), gates.receipts()),
                         ((), (), (), []))
        with self.assertRaisesRegex(ValueError, "AGI_PROJECTS is unset"):
            gate_reminders.project_id("AGI")

    def test_a_bad_setting_is_refused_whole(self):
        good = json.loads(json.dumps(self.setting))
        bad = [
            ("not json", "{"),
            ("unknown key", dict(good, extra=1)),
            ("unknown runner", dict(good, projects=[dict(good["projects"][0], runners=["west"])])),
            ("runner twice", dict(good, projects=[dict(good["projects"][0], runners=["north", "north"])])),
            ("relative repo", dict(good, projects=[dict(good["projects"][0], repo="one")])),
            ("repeated id", dict(good, projects=[good["projects"][0], dict(good["projects"][1], id="one")])),
            ("shared label", dict(good, runners=[dict(good["runners"][0], label="First"), good["runners"][1]])),
            ("lock path", dict(good, projects=[dict(good["projects"][0], lock="../x.lock")])),
            # Codex, #24468: a label that is another project's id; shapes that aren't lists of objects
            ("label is another id", dict(good, projects=[dict(good["projects"][0], label="two"), good["projects"][1]])),
            ("projects not a list", dict(good, projects={})),
            ("runners not a list", dict(good, runners="")),
            ("null runner", dict(good, runners=[None])),
            ("number runner", dict(good, runners=[3])),
            ("runner name not text", dict(good, projects=[dict(good["projects"][0], runners=[{"id": "north"}])])),
        ]
        for name, setting in bad:
            with self.subTest(name):
                projects._load.cache_clear()
                with mock.patch.dict(os.environ, AGI_PROJECTS=setting if isinstance(setting, str) else json.dumps(setting)):
                    with self.assertRaises(ValueError):
                        projects.load()

    def test_no_project_runner_or_machine_name_is_written_into_the_code(self):
        # T23838 point 4: what used to be AGI, Artlab and the laptop lives in the setting now
        import ast
        for module in (projects, gates, gate_reminders):
            tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
            docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                          if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)) and node.body
                          and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)}
            values = [node.value for node in ast.walk(tree) if isinstance(node, ast.Constant)
                      and isinstance(node.value, str) and id(node) not in docstrings]
            for name in ("artlab", "laptop", "mini", "agi"):
                self.assertFalse([value for value in values if value.casefold() == name], f"{module.__name__}: {name}")


if __name__ == "__main__":
    unittest.main()
