"""Data-disk small-graph fixture shared by BI and weighted regressions."""

from contextlib import contextmanager
import gc
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


def verify_data_path(path):
    resolved = Path(path).resolve(strict=True)
    # With PATHFOLD_WORK_DIR set, fixtures must stay beneath it.
    root = os.environ.get('PATHFOLD_WORK_DIR')
    if not resolved.is_dir() or (root and not resolved.is_relative_to(Path(root).expanduser().resolve())):
        raise RuntimeError(f'Fixture directory must be a directory under PATHFOLD_WORK_DIR: {resolved}')
    return resolved


class BIIndexFixture(unittest.TestCase):
    def setUp(self):
        root = os.environ.get('TMPDIR') or tempfile.gettempdir()
        root = verify_data_path(root)
        self.out = verify_data_path(tempfile.mkdtemp(prefix='bi-rewrite-', dir=root))
        self.serial = 0
        self.db = None
        self.connection = None
        directories = {name: self.out / name for name in ('tmp', 'cache', 'logs', 'db')}
        for path in directories.values():
            path.mkdir()
            verify_data_path(path)
        self.saved_env = dict(os.environ)
        self.saved_cwd = Path.cwd()
        self.saved_bytecode = sys.dont_write_bytecode
        self.saved_tempdir = tempfile.tempdir
        self.addCleanup(self.restore_environment)
        self.addCleanup(self.close_database)
        os.environ.update({
            'TMPDIR': str(directories['tmp']),
            'TMP': str(directories['tmp']),
            'TEMP': str(directories['tmp']),
            'XDG_CACHE_HOME': str(directories['cache']),
            'PYTHONPYCACHEPREFIX': str(directories['cache']),
            'GLOG_log_dir': str(directories['logs']),
            'GLOG_logtostderr': '1',
        })
        sys.dont_write_bytecode = True
        tempfile.tempdir = str(directories['tmp'])
        os.chdir(self.out)
        with self.capture_output('open'):
            from neug.database import Database

            self.db = Database(
                db_path=str(directories['db']), mode='w', max_thread_num=1,
                checkpoint_on_close=False,
            )
            self.connection = self.db.connect()

    def close_database(self):
        with self.capture_output('close'):
            try:
                if self.connection is not None:
                    self.connection.close()
            finally:
                self.connection = None
                if self.db is not None:
                    self.db._connections.clear()
                    gc.collect()
                    self.db.close()
                    self.db = None

    def restore_environment(self):
        os.chdir(self.saved_cwd)
        os.environ.clear()
        os.environ.update(self.saved_env)
        sys.dont_write_bytecode = self.saved_bytecode
        tempfile.tempdir = self.saved_tempdir

    @contextmanager
    def capture_output(self, stem):
        log_path = self.out / 'logs' / f'{stem}.log'
        sys.stdout.flush()
        sys.stderr.flush()
        with log_path.open('w') as log:
            saved = [os.dup(fd) for fd in (1, 2)]
            try:
                for fd in (1, 2):
                    os.dup2(log.fileno(), fd)
                yield log_path
            finally:
                sys.stdout.flush()
                sys.stderr.flush()
                for fd, original in zip((1, 2), saved):
                    os.dup2(original, fd)
                    os.close(original)

    def execute(self, query, rewrite=False):
        self.serial += 1
        stem = f'{self.serial:03d}-{"on" if rewrite else "off"}'
        query = f'// {self.id()} {stem}\n{query}'
        (self.out / f'{stem}.cypher').write_text(query)
        os.environ['NEUG_DISABLE_INDEX_REWRITE'] = '0' if rewrite else '1'
        with self.capture_output(stem) as log_path:
            try:
                rows = list(self.connection.execute(query))
            except Exception as error:
                raise RuntimeError(f'Query failed; artifacts: {self.out}; query: {query}') from error
        return rows, log_path.read_text(errors='replace')

    def compare(self, query, expected, hit):
        baseline, _ = self.execute(query)
        actual, evidence = self.execute(query, rewrite=True)
        message = f'{query}\nArtifacts: {self.out}\n{evidence[-4000:]}'
        self.assertEqual(baseline, expected, message)
        self.assertEqual(actual, expected, message)
        if hit is not None:
            substitutions = [line for line in evidence.splitlines()
                             if 'Successfully applied' in line
                             and 'multiplicity-preserving node index guard:' not in line]
            self.assertEqual(bool(substitutions), hit, message)
        return evidence
