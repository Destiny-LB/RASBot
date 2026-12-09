"""Domain-neutral source manifests, safe paths, materialization and hashing."""
import hashlib
from pathlib import Path, PurePosixPath


def safe_path(name):
    if not isinstance(name, str) or name in ('', '.', '..') or chr(92) in name or ':' in name:
        return False
    p = PurePosixPath(name)
    return not p.is_absolute() and p.as_posix() == name and all(x not in ('.', '..') for x in p.parts)


def validate_files(files):
    if not isinstance(files, dict):
        raise ValueError('Invalid execution file package')
    for name, content in files.items():
        if not safe_path(name) or not isinstance(content, str) or (not content.strip() and not name.endswith('/__init__.py')):
            raise ValueError('Invalid execution source: ' + str(name))
    return files


def hashes(files):
    return {name: hashlib.sha256(value.encode('utf-8')).hexdigest() for name, value in sorted(files.items())}


def materialize(root, files):
    validate_files(files)
    root = Path(root)
    root.mkdir(parents=True, exist_ok=False)
    for name, content in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding='utf-8', newline='')
    return hashes(files)
