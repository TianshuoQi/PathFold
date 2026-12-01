"""Experiment output stays beneath PATHFOLD_WORK_DIR when it is set."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from selection.run_storage import configure_environment, validate_destination


class RunStorageTests(unittest.TestCase):
    def test_outside_work_dir_rejected(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, PATHFOLD_WORK_DIR=directory):
            for path in ('/tmp/selection-output', directory):
                with self.subTest(path=path), self.assertRaises(ValueError):
                    validate_destination(path)

    def test_inside_work_dir_accepted_without_writing(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, PATHFOLD_WORK_DIR=directory):
            target = Path(directory) / 'validation/new-output'
            self.assertEqual(validate_destination(target), target.resolve())
            self.assertFalse(target.exists())

    def test_without_work_dir_any_destination_is_allowed(self):
        with patch.dict(os.environ):
            os.environ.pop('PATHFOLD_WORK_DIR', None)
            self.assertEqual(validate_destination('/tmp/selection-output'),
                             Path('/tmp/selection-output').resolve())

    def test_symlink_escape_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, PATHFOLD_WORK_DIR=directory):
            link = Path(directory) / 'escape'
            link.symlink_to('/tmp', target_is_directory=True)
            with self.assertRaises(ValueError):
                validate_destination(link / 'new-output')

    def test_temp_and_cache_are_run_local(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, PATHFOLD_WORK_DIR=directory):
            previous = tempfile.tempdir
            self.addCleanup(setattr, tempfile, 'tempdir', previous)
            root = configure_environment(Path(directory) / 'run')
            for name in ('TMPDIR', 'TMP', 'TEMP'):
                self.assertEqual(os.environ[name], str(root / 'tmp'))
            self.assertEqual(tempfile.gettempdir(), str(root / 'tmp'))
            self.assertEqual(os.environ['XDG_CACHE_HOME'], str(root / 'cache'))

    def test_temp_symlink_escape_rejected_before_cache_creation(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, PATHFOLD_WORK_DIR=directory):
            root = Path(directory) / 'run'
            root.mkdir()
            (root / 'tmp').symlink_to('/tmp', target_is_directory=True)
            with self.assertRaises(ValueError):
                configure_environment(root)
            self.assertFalse((root / 'cache').exists())


if __name__ == '__main__':
    unittest.main()
