"""Two databases for oracle checks: the oracle never registers a FILL.

Shared by the FILL EXISTS tests in this directory. A positive case also
requires the engine log line of an applied rewrite, so declining every
rewrite cannot make a test pass (run with DEBUG=ON to see the log).
"""

from collections import Counter
import json

from neug import Database


def row_bag(rows):
    return Counter(json.dumps(row, sort_keys=True) for row in rows)


class GraphPair:
    def __init__(self, tmp_path):
        self.paths = [str(tmp_path / name) for name in ("oracle", "indexed")]
        self.databases = [Database(db_path=path, mode="w") for path in self.paths]
        self.connections = [database.connect() for database in self.databases]

    def close(self):
        for connection in self.connections:
            connection.close()
        for database in self.databases:
            database.close()

    def reopen(self):
        self.close()
        self.databases = [Database(db_path=path, mode="w") for path in self.paths]
        self.connections = [database.connect() for database in self.databases]

    def execute(self, side, statement, *, update=False):
        result = self.connections[side].execute(
            statement, access_mode="u" if update else ""
        )
        return tuple(result.column_names()), list(result)

    def both(self, statement):
        for side in (0, 1):
            self.execute(side, statement, update=True)

    def fill(self, statement):
        self.execute(1, statement, update=True)

    def assert_query(self, capfd, statement, expected=None, *, rewrites):
        oracle_columns, oracle_rows = self.execute(0, statement)
        if expected is not None:
            assert row_bag(oracle_rows) == row_bag(expected), statement
        capfd.readouterr()
        actual_columns, actual_rows = self.execute(1, statement)
        output = capfd.readouterr()
        assert actual_columns == oracle_columns, statement
        assert row_bag(actual_rows) == row_bag(oracle_rows), statement
        applied = "Successfully applied index rewrite" in output.err
        assert applied is rewrites, (statement, output.err)
        return actual_rows

    def assert_stored(self, source, stored):
        oracle_columns, oracle_rows = self.execute(0, source)
        actual_columns, actual_rows = self.execute(1, stored)
        assert actual_columns == oracle_columns
        assert row_bag(actual_rows) == row_bag(oracle_rows)
