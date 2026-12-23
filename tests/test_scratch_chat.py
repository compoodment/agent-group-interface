"""Verify that test harnesses scrub host-inherited AGI_* env vars and import-time store globals (T29800)."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TESTS))
import scratch_chat


class ScratchChatIsolationTests(unittest.TestCase):
    def test_clean_env_keeps_only_agi_scratch_and_applies_overrides_last(self):
        source = {
            "PATH": "/usr/bin",
            "AGI_SCRATCH": "/tmp/scratch",
            "AGI_SIGN_INS": '{"Ollama Cloud": "/bin/true"}',
            "AGI_THEME": "light",
            "AGI_PROJECTS": '{"projects": []}',
        }
        cleaned = scratch_chat.clean_env(source, AGI_DATA="/tmp/data", AGI_THEME="dark", PATH="/bin")
        self.assertEqual(cleaned, {
            "PATH": "/bin",
            "AGI_SCRATCH": "/tmp/scratch",
            "AGI_DATA": "/tmp/data",
            "AGI_THEME": "dark",
        })
        removed = scratch_chat.clean_env(source, AGI_SCRATCH=None)
        self.assertNotIn("AGI_SCRATCH", removed)

    def test_setup_resets_and_restores_env_and_import_time_store_globals(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH")) as scratch:
            env = {
                **os.environ,
                "AGI_SCRATCH": scratch,
                "AGI_DATA": str(Path(scratch) / "host-data"),
                "AGI_DATA_MOUNT": "/x",
                "AGI_DATA_MOUNT_UUID": "ab",
                "AGI_USER_ALIASES": "zed",
                "AGI_SIGN_INS": json.dumps({"Host": "/bin/true"}),
                "AGI_THEME": "light",
            }
            script = """
import json, os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
from agi import store
import scratch_chat

before = {
    "mount": store.DATA_MOUNT,
    "uuid": store.DATA_MOUNT_UUID,
    "aliases": list(store.USER_ALIASES),
}
scratch_chat.setUpModule()
os.environ["AGI_LEAKED_BY_TEST"] = "1"
during = {
    "agi_keys": sorted(k for k in os.environ if k.startswith("AGI_")),
    "scratch": os.environ.get("AGI_SCRATCH"),
    "data_dir": str(store.DATA_DIR),
    "agi_data": os.environ.get("AGI_DATA"),
    "mount": store.DATA_MOUNT,
    "uuid": store.DATA_MOUNT_UUID,
    "aliases": list(store.USER_ALIASES),
}
scratch_chat.tearDownModule()
after = {
    "agi_keys": sorted(k for k in os.environ if k.startswith("AGI_")),
    "sign_ins": os.environ.get("AGI_SIGN_INS"),
    "theme": os.environ.get("AGI_THEME"),
    "mount": store.DATA_MOUNT,
    "uuid": store.DATA_MOUNT_UUID,
    "aliases": list(store.USER_ALIASES),
    "folder_exists": Path(during["data_dir"]).exists(),
}
print(json.dumps({"before": before, "during": during, "after": after}))
"""
            run = subprocess.run([sys.executable, "-c", script, str(ROOT), str(TESTS)],
                                 env=env, capture_output=True, text=True, check=True, timeout=30)
            data = json.loads(run.stdout)
            self.assertEqual(data["before"], {"mount": "/x", "uuid": "ab", "aliases": ["user", "you", "all", "zed"]})
            self.assertEqual(data["during"]["agi_keys"], ["AGI_DATA", "AGI_LEAKED_BY_TEST", "AGI_SCRATCH"])
            self.assertEqual(data["during"]["scratch"], scratch)
            self.assertEqual(data["during"]["data_dir"], data["during"]["agi_data"])
            self.assertIsNone(data["during"]["mount"])
            self.assertIsNone(data["during"]["uuid"])
            self.assertEqual(data["during"]["aliases"], ["user", "you", "all"])
            self.assertNotIn("AGI_LEAKED_BY_TEST", data["after"]["agi_keys"])
            self.assertEqual(data["after"]["sign_ins"], json.dumps({"Host": "/bin/true"}))
            self.assertEqual(data["after"]["theme"], "light")
            self.assertEqual(data["after"]["mount"], "/x")
            self.assertEqual(data["after"]["uuid"], "ab")
            self.assertEqual(data["after"]["aliases"], ["user", "you", "all", "zed"])
            self.assertFalse(data["after"]["folder_exists"])

    def test_setup_exception_restores_env_store_and_removes_scratch_folder(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH")) as scratch:
            env = {
                **os.environ,
                "AGI_SCRATCH": scratch,
                "AGI_DATA_MOUNT": "/x",
                "AGI_DATA_MOUNT_UUID": "ab",
                "AGI_USER_ALIASES": "zed",
                "AGI_SIGN_INS": json.dumps({"Host": "/bin/true"}),
            }
            script = """
import json, os, sys
from pathlib import Path
from unittest import mock
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
from agi import store
import scratch_chat

before_dirs = set(Path(os.environ["AGI_SCRATCH"]).iterdir())
raised = False
with mock.patch.object(store, "_refresh_agents", side_effect=RuntimeError("boom")):
    try:
        scratch_chat.setUpModule()
    except RuntimeError:
        raised = True
after_dirs = set(Path(os.environ["AGI_SCRATCH"]).iterdir())
print(json.dumps({
    "raised": raised,
    "sign_ins": os.environ.get("AGI_SIGN_INS"),
    "mount": store.DATA_MOUNT,
    "uuid": store.DATA_MOUNT_UUID,
    "aliases": list(store.USER_ALIASES),
    "leaked_dirs": len(after_dirs - before_dirs),
    "saved_empty": not scratch_chat._SAVED,
}))
"""
            run = subprocess.run([sys.executable, "-c", script, str(ROOT), str(TESTS)],
                                 env=env, capture_output=True, text=True, check=True, timeout=30)
            data = json.loads(run.stdout)
            self.assertTrue(data["raised"])
            self.assertEqual(data["sign_ins"], json.dumps({"Host": "/bin/true"}))
            self.assertEqual(data["mount"], "/x")
            self.assertEqual(data["uuid"], "ab")
            self.assertEqual(data["aliases"], ["user", "you", "all", "zed"])
            self.assertEqual(data["leaked_dirs"], 0)
            self.assertTrue(data["saved_empty"])

    def test_onboarding_setup_scrubs_host_agi_env_and_restores_before_reload(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH")) as scratch:
            env = {
                **os.environ,
                "AGI_SCRATCH": scratch,
                "AGI_SIGN_INS": json.dumps({"Host": "/bin/true"}),
                "AGI_USER_ALIASES": "zed",
            }
            script = """
import json, os, sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
from agi import onboarding, store
import test_onboarding

case = test_onboarding.OnboardingTests("test_sign_in_uses_only_the_reviewed_program_and_a_separate_check")
case.setUp()
during = {
    "sign_ins": len(onboarding.sign_ins()),
    "aliases": list(store.USER_ALIASES),
    "has_host_sign_ins": "AGI_SIGN_INS" in os.environ,
}
case.doCleanups()
after = {
    "sign_ins_env": os.environ.get("AGI_SIGN_INS"),
    "aliases": list(store.USER_ALIASES),
}
print(json.dumps({"during": during, "after": after}))
"""
            run = subprocess.run([sys.executable, "-c", script, str(ROOT), str(TESTS)],
                                 env=env, capture_output=True, text=True, check=True, timeout=30)
            data = json.loads(run.stdout)
            self.assertEqual(data["during"], {"sign_ins": 0, "aliases": ["user", "you", "all"], "has_host_sign_ins": False})
            self.assertEqual(data["after"]["sign_ins_env"], json.dumps({"Host": "/bin/true"}))
            self.assertEqual(data["after"]["aliases"], ["user", "you", "all", "zed"])


if __name__ == "__main__":
    unittest.main()
