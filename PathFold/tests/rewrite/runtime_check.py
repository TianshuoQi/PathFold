"""Reject an installed binding or an engine from a different checkout."""
import json
import os
from pathlib import Path


def verify_runtime():
    import neug
    import neug_py_bind

    source = Path(os.environ['REWRITE_SOURCE']).resolve()
    build = Path(os.environ['REWRITE_BUILD']).resolve()
    binding = Path(neug_py_bind.__file__).resolve()
    package = Path(neug.__file__).resolve()
    if not binding.is_relative_to(build / 'tools/python_bind'):
        raise RuntimeError(f'Loaded wrong binding: {binding}')
    if not package.is_relative_to(source / 'tools/python_bind'):
        raise RuntimeError(f'Loaded wrong Python package: {package}')
    libraries = {Path(line.split()[-1]).resolve()
                 for line in Path('/proc/self/maps').read_text().splitlines()
                 if '/libneug.so' in line}
    if libraries != {(build / 'src/libneug.so').resolve()}:
        raise RuntimeError(f'Loaded wrong engine libraries: {libraries}')
    record = dict(binding=str(binding), package=str(package),
                  libraries=sorted(map(str, libraries)))
    print(json.dumps(record), flush=True)
    return record


if __name__ == '__main__':
    verify_runtime()
