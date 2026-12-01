"""Local experiment storage contract: fail closed before creating artifacts."""
import os
from pathlib import Path
import tempfile


def work_root():
    """PATHFOLD_WORK_DIR, when set, is the only place experiment output may go."""
    value = os.environ.get('PATHFOLD_WORK_DIR')
    return Path(value).expanduser().resolve() if value else None


def validate_destination(path):
    target = Path(path).expanduser().resolve()
    root = work_root()
    if root is not None and (not target.is_relative_to(root) or target == root):
        raise ValueError('Experiment output must resolve beneath PATHFOLD_WORK_DIR=' + str(root))
    return target


def configure_environment(output):
    """Validate every resolved directory before writing; configure child processes too."""
    root = validate_destination(output)
    paths = {name: validate_destination(root / name) for name in ('tmp', 'cache')}
    for path in paths.values():
        path.mkdir(parents=True, exist_ok=True)
    for name in ('TMPDIR', 'TMP', 'TEMP'):
        os.environ[name] = str(paths['tmp'])
    os.environ['XDG_CACHE_HOME'] = str(paths['cache'])
    os.environ['PYTHONPYCACHEPREFIX'] = str(paths['cache'] / 'python')
    # tempfile may have cached a system directory before this function ran.
    tempfile.tempdir = str(paths['tmp'])
    return root
