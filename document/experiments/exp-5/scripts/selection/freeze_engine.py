"""Freeze the successful local BI metadata build and its recorded regressions."""
from datetime import datetime, timezone
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import tarfile

ROOT = Path(__file__).resolve().parents[1]


def sha(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--validation', type=Path, required=True)
    parser.add_argument('--extra-validation-binary', action='append', default=[])
    parser.add_argument('--extra-transaction-validation-binary', action='append', default=[])
    parser.add_argument('--extra-storage-validation-binary', action='append', default=[])
    args = parser.parse_args()
    OUTPUT = args.output.resolve()
    validation = json.loads(args.validation.read_text())
    if validation['status'] != 'passed' or validation.get('pending_regressions'):
        raise ValueError('Complete recorded regressions required before freezing')
    if (validation.get('library_sha256') and
            sha(ROOT / 'build/src/libneug.so') != validation['library_sha256']):
        raise ValueError('Current library differs from the validated build')
    # A prior attempt may have created only the empty destination before
    # discovering a missing build path; never overwrite any archived file.
    if OUTPUT.exists() and any(path.is_file() for path in OUTPUT.rglob('*')):
        raise ValueError('Engine archive already contains files')
    OUTPUT.mkdir(parents=True, exist_ok=True)
    (OUTPUT / 'validation-binaries').mkdir(exist_ok=True)
    binaries = {'libneug.so': ROOT / 'build/src/libneug.so'}
    for name in ('estimate_index_queries', 'check_index_rewrites',
                 'benchmark_index_queries', 'enumerate_bi_history'):
        binaries[name] = ROOT / 'build/examples/cpp' / name
    for name in ('execution_cost_physical_columns_test', 'index_rewrite_fixture_runner'):
        binaries['validation-binaries/' + name] = ROOT / 'build/tests/unittest' / name
    for name in args.extra_validation_binary:
        if Path(name).name != name:
            raise ValueError('Validation binary must be a plain basename')
        binaries['validation-binaries/' + name] = ROOT / 'build/tests/unittest' / name
    for name in args.extra_transaction_validation_binary:
        if Path(name).name != name:
            raise ValueError('Validation binary must be a plain basename')
        target = 'validation-binaries/' + name
        if target in binaries:
            raise ValueError('Duplicate validation binary: ' + name)
        binaries[target] = ROOT / 'build/tests/transaction' / name
    for name in args.extra_storage_validation_binary:
        if Path(name).name != name:
            raise ValueError('Validation binary must be a plain basename')
        target = 'validation-binaries/' + name
        if target in binaries:
            raise ValueError('Duplicate validation binary: ' + name)
        binaries[target] = ROOT / 'build/tests/storage' / name
    for name, source in binaries.items():
        shutil.copy2(source, OUTPUT / name)
        if sha(source) != sha(OUTPUT / name):
            raise ValueError('Build changed while copying: ' + str(source))
    source_paths = {ROOT / 'CMakeLists.txt'}
    for folder in ('include', 'src', 'examples/cpp', 'tests/unittest', 'tests/transaction', 'tests/storage'):
        for path in (ROOT / folder).rglob('*'):
            if path.is_file() and (path.suffix in ('.h', '.hpp', '.cpp', '.cc', '.in')
                                   or path.name == 'CMakeLists.txt'):
                source_paths.add(path)
    source_paths.add(ROOT / 'tests/unittest/test_estimate_index_queries.py')
    source_hashes = {str(path): sha(path) for path in sorted(source_paths)}
    archive = OUTPUT / 'source.tar.gz'
    with tarfile.open(archive, 'w:gz') as target:
        for path in sorted(source_paths):
            target.add(path, arcname=str(path.relative_to(ROOT)), recursive=False)
    if any(sha(Path(path)) != expected for path, expected in source_hashes.items()):
        raise ValueError('C++ source changed during snapshot publication')
    snapshot = dict(
        status='targeted_regressions_passed', pending_regressions=[],
        created_utc=datetime.now(timezone.utc).isoformat(),
        purpose='Frozen engine for independent generated-plan selection, native FILL deployment, and complete original LDBC BI request validation',
        files_sha256={str(OUTPUT / name): sha(OUTPUT / name) for name in binaries},
        source_sha256=source_hashes,
        source_archive=str(archive), source_archive_sha256=sha(archive),
        build=dict(command=validation.get('build_record', {}).get('command'),
                   cmake_cache_sha256=sha(ROOT / 'build/CMakeCache.txt'),
                   compile_commands_sha256=sha(ROOT / 'build/compile_commands.json')),
        validation=validation,
        independent_estimation=dict(implicit_rewrite_disabled=True,
                                    executes_queries=False, executes_fills=False,
                                    scalar_updates_require_explicit_opt_in=True,
                                    unknown_or_dependent_fill_maintenance_rejected=True))
    (OUTPUT / 'snapshot.json').write_text(json.dumps(snapshot, indent=2) + '\n')
    print(json.dumps(dict(engine=str(OUTPUT), snapshot_sha256=sha(OUTPUT / 'snapshot.json'))))


if __name__ == '__main__':
    main()
