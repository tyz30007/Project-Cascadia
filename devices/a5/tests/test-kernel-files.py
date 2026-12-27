#!/usr/bin/env python3
"""Every new kernel file in patches/files has to reach the kernel tree.

scripts/apply-kernel-patches.py copies what NEW_FILES and NEW_DIRS name and says
nothing about the rest.  A tree that has been built in before may still have the
rest from then, so only a clean one shows the gap: its configuration or its
build stops at the first file that isn't there.

    python3 tests/test-kernel-files.py
"""
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
FILES = ROOT / "patches/files"

spec = importlib.util.spec_from_file_location("installer", ROOT / "scripts/apply-kernel-patches.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


class KernelFilesTest(unittest.TestCase):
    def test_every_file_is_on_the_list(self):
        have = sorted(p.relative_to(FILES).as_posix() for p in FILES.rglob("*") if p.is_file())
        self.assertTrue(have)
        dirs = tuple(d + "/" for d in installer.NEW_DIRS)
        missed = [f for f in have if f not in installer.NEW_FILES and not f.startswith(dirs)]
        self.assertEqual(missed, [], "in neither NEW_FILES nor NEW_DIRS")


if __name__ == "__main__":
    unittest.main()
