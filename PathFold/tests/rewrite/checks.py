"""Assertions shared by the worker and its dependency-free regression tests."""
import re


def equal(a, b):
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(equal(x, y) for x, y in zip(a, b))
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        if isinstance(a, int) and isinstance(b, int):
            return a == b
        return abs(a - b) <= 1e-8 + 1e-12 * max(abs(a), abs(b))
    return type(a) is type(b) and a == b


def selected_plan(log):
    if 'Logical Plan:' not in log:
        raise AssertionError('Missing final execution plan')
    text = log.rsplit('Logical Plan:', 1)[1]
    return re.split(r'\n[IEWF]\d{8} ', text, maxsplit=1)[0].strip()


def assert_index_read(log, inventory, query):
    """An explored rewrite is insufficient: its materialization must be read."""
    if not any(marker in log for marker in
               ['Successfully applied', 'FILL rollup', 'Inlined deterministic FILL']):
        raise AssertionError('No automatic rewrite evidence')
    plan = selected_plan(log)
    targets = set()
    for table, name, kind, properties in inventory:
        properties = [p.strip().strip('"\'') for p in str(properties).strip('[]').split(',')
                      if p.strip()]
        targets.update(properties or [table])
    reads = sorted(target for target in targets
                   if re.search(r'(?<!\w)' + re.escape(target) + r'(?!\w)', plan, re.I))
    # A FILL's hidden row-count column (e.g. BI14's counts) exists only in the index.
    reads += sorted(set(re.findall(r'__neug_fill_state_\w+', plan)))
    if not reads:
        raise AssertionError('Rewrite was explored but final plan reads no FILL target')
    if query == 'BI13' and not any(t.lower() == 'bi13messagecount' for t in reads):
        raise AssertionError('BI13 final plan missed its parameter index')
    return reads
