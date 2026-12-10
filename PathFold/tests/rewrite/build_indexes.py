"""Build one workload's configured NeuG indexes into a database copy.

Executes the setup scripts as the Exp-1 runner does: comment lines are removed
before splitting (they contain semicolons), and a FILL identical to one already
built in this session (BI3 and BI10 share one) is skipped.
"""
import os
import re
import sys

os.environ['NEUG_DISABLE_INDEX_REWRITE'] = '1'
from common import CONFIG, H  # noqa: E402
from neug.database import Database  # noqa: E402


def main(path, workload):
    database = Database(path, mode='w', max_thread_num=int(os.environ.get('VALIDATION_BUILD_THREADS', '16')),
                        checkpoint_on_close=True)
    connection = database.connect()
    built = set()
    try:
        for entry in CONFIG['setup'][workload]:
            text = '\n'.join(line for line in entry['sql'].splitlines()
                             if not line.lstrip().startswith('//'))
            for statement in H.split_cypher_statements(text):
                if not statement.strip():
                    continue
                if re.match(r'(?is)\s*FILL\s+(.+?)\s+FROM\b', statement):
                    key = ' '.join(statement.split())
                    if key in built:
                        print('identical FILL already built; skipped:', key[:80], flush=True)
                        continue
                    built.add(key)
                list(connection.execute(statement))
            print('built', entry['path'], flush=True)
    finally:
        connection.close()
        database.close()


if __name__ == '__main__':
    main(*sys.argv[1:])
