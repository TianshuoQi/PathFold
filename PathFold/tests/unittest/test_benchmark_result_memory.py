"""Signature-only result batches must release temporary row encodings."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from myscripts.index_runtime_batches import runner_environment


ROOT = Path(__file__).resolve().parents[2]
RUNNER = Path(os.environ.get('NEUG_INDEX_BENCHMARK_RUNNER',
                            ROOT / 'build/examples/cpp/benchmark_index_queries'))

# Each supervisor has exactly one child, so ru_maxrss belongs to this runner
# rather than to the largest earlier subprocess in the unittest process.
SUPERVISOR = """
import json, resource, subprocess, sys
result = subprocess.run(sys.argv[1:], stdout=sys.stderr, stderr=sys.stderr)
print(json.dumps(dict(exit_code=result.returncode,
                     peak_rss_kib=resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss)))
sys.exit(result.returncode)
"""


@unittest.skipUnless(sys.platform.startswith('linux') and RUNNER.is_file(),
                     'Requires Linux ru_maxrss units and benchmark_index_queries')
class BenchmarkResultMemoryTests(unittest.TestCase):
    def test_repeated_signature_only_rows_do_not_accumulate_and_export_survives(self):
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            database = folder / 'database'
            database.mkdir()
            (database / '.index-runtime-sandbox').write_text('owned memory regression fixture')

            def execute(name, queries, commands=()):
                source, target = folder / (name + '-input.json'), folder / (name + '-output.json')
                source.write_text(json.dumps(dict(database=str(database), commands=list(commands),
                    queries=queries, runs=3, warmup=1, max_rows=2048)))
                process = subprocess.run([sys.executable, '-c', SUPERVISOR, str(RUNNER),
                    str(source), str(target)], capture_output=True, text=True,
                    timeout=90, env=runner_environment())
                self.assertEqual(process.returncode, 0, process.stderr)
                measured = json.loads(process.stdout)
                output = json.loads(target.read_text())
                self.assertTrue(output['complete'], output)
                self.assertTrue(all(row['ok'] for row in output['queries']), output)
                return output['queries'], measured['peak_rss_kib']

            execute('setup', [], ['CREATE NODE TABLE Item(id INT64, PRIMARY KEY(id))'])
            payload = 'long-row-' + 'x' * 8192  # Exceeds the scratch buffer.
            literal = json.dumps(payload)
            values = '[' + ','.join(map(str, range(32))) + ']'
            query = (f'UNWIND {values} AS a UNWIND {values} AS b '
                     f'RETURN a AS a,b AS b,{literal} AS payload')
            retained = dict(id='retained', cypher=f'RETURN {literal} AS payload', export_rows=True)

            def requests(count):
                return [retained] + [dict(id=str(i), cypher=query) for i in range(count)]

            short, short_peak = execute('short', requests(1))
            long, long_peak = execute('long', requests(12))
            signature = lambda sample: tuple(sample[key] for key in
                ('row_count', 'result_sha256', 'schema_sha256'))
            expected = signature(short[1]['samples'][0])
            self.assertEqual(expected[0], 1024)
            for output in (short, long):
                self.assertEqual(output[0]['rows'], [[payload]])
                for row in output[1:]:
                    self.assertNotIn('rows', row)
                    self.assertEqual(len(row['samples']), 4)
                    self.assertEqual({signature(sample) for sample in row['samples']}, {expected})
            # The longer job encodes over 350 MiB more temporary strings. It
            # retains only signatures and the same single exported row. Allow
            # allocator/engine headroom without allowing cumulative row data.
            self.assertLess(long_peak - short_peak, 128 * 1024,
                            dict(short_peak_rss_kib=short_peak, long_peak_rss_kib=long_peak))


if __name__ == '__main__':
    unittest.main()
