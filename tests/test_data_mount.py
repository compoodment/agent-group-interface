"""The removable-drive check finds the drive's UUID with or without /dev/disk (#27372, #27383)."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from agi import store

UUID = "0123abcd-4567-89ef-0123-456789abcdef"


class MountUuidTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(dir=os.environ.get("AGI_SCRATCH"))
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.mount = self.root / "mount"
        self.mount.mkdir()
        device = self.mount.stat().st_dev
        self.record = f"b{os.major(device)}:{os.minor(device)}"
        self.udev = self.root / "udev"
        self.udev.mkdir()
        self.no_disk = self.root / "no-disk"          # a sandbox has no /dev/disk at all
        for name, value in (("DISK_BY_UUID", self.no_disk), ("UDEV_DATA", self.udev)):
            patcher = mock.patch.object(store, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_udev_record_names_the_drive_when_dev_disk_is_missing(self):
        (self.udev / self.record).write_text(f"S:disk/by-uuid/{UUID}\nE:ID_FS_TYPE=ext4\nE:ID_FS_UUID={UUID.upper()}\n")
        self.assertTrue(store._mount_has_uuid(self.mount, UUID))

    def test_another_drive_is_refused(self):
        (self.udev / self.record).write_text("E:ID_FS_UUID=ffffffff-0000-0000-0000-000000000000\n")
        self.assertFalse(store._mount_has_uuid(self.mount, UUID))

    def test_no_record_anywhere_is_refused(self):
        self.assertFalse(store._mount_has_uuid(self.mount, UUID))
        self.assertFalse(store._mount_has_uuid(self.root / "missing", UUID))

    def test_dev_disk_link_still_decides_when_present(self):
        disk = self.root / "disk"
        disk.mkdir()
        fake = mock.Mock(st_rdev=self.mount.stat().st_dev)
        real_stat = Path.stat
        with mock.patch.object(store, "DISK_BY_UUID", disk), \
                mock.patch.object(Path, "stat", lambda path, *a, **k: fake if path == disk / UUID else real_stat(path, *a, **k)):
            self.assertTrue(store._mount_has_uuid(self.mount, UUID))   # no udev record needed


if __name__ == "__main__":
    unittest.main()
