"""Exercise backup safety checks without newer optional pathlib methods."""

import os
from pathlib import Path
import unittest
from unittest.mock import patch

import backup

from tests import test_backup


@unittest.skipUnless(os.name == "nt", "Windows junction compatibility test")
class BackupCompatibilityTests(unittest.TestCase):
    def test_junction_protection_without_python_312_path_is_junction(self):
        # Python 3.10/3.11 do not provide Path.is_junction. Run the same safety
        # assertions with that attribute absent on newer Python too. Only the
        # junction itself is simulated; this is not a real junction test.
        junction_identity = None
        real_is_reparse = backup._is_reparse

        def create_simulated_junction(target, link):
            nonlocal junction_identity
            path = Path(link)
            path.mkdir()
            info = path.lstat()
            junction_identity = (info.st_dev, info.st_ino)

        def simulated_is_reparse(info):
            return ((info.st_dev, info.st_ino) == junction_identity or
                    real_is_reparse(info))

        missing = object()
        method = vars(Path).get("is_junction", missing)
        if method is not missing:
            delattr(Path, "is_junction")
        result = unittest.TestResult()
        try:
            self.assertFalse(hasattr(Path, "is_junction"))
            with patch("_winapi.CreateJunction", side_effect=create_simulated_junction), \
                    patch("backup._is_reparse", side_effect=simulated_is_reparse):
                test_backup.BackupTests(
                    "test_junction_management_directory_is_refused_without_touching_target"
                ).run(result)
        finally:
            if method is not missing:
                setattr(Path, "is_junction", method)
        self.assertEqual(result.testsRun, 1)
        self.assertEqual(result.skipped, [])
        self.assertTrue(result.wasSuccessful(), "\n".join(
            details for _, details in result.failures + result.errors))


if __name__ == "__main__":
    unittest.main()
