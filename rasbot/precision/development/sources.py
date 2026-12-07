"""Candidate source collection, changes and protected assets."""
from pathlib import Path
from ..package import CORE, asset_changes, validate_files

def collect(root, original):
    root = Path(root)
    if not root.is_dir() or root.is_symlink() or (hasattr(root, 'is_junction') and root.is_junction()):
        raise ValueError('Invalid development source root')
    files = {}
    for p in root.rglob('*'):
        if p.is_symlink() or (hasattr(p, 'is_junction') and p.is_junction()):
            raise ValueError('Linked development source rejected')
        if not p.is_file() or '__pycache__' in p.parts:
            continue
        name = p.relative_to(root).as_posix()
        files[name] = p.read_bytes().decode('utf-8')
    required = {name for name in CORE if name.startswith(('scripts/', 'openskill/'))}
    if any(name in required for name in set(original)-set(files)):
        raise ValueError('Development cannot delete inherited sources')
    return validate_files(files)


def changes(dev):
    import hashlib
    expected = dev.get('evidence_hashes', {})
    actual = {}
    for name in expected:
        path = Path(name)
        if path.is_file(): actual[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return asset_changes(expected, actual)


def observe(dev, current_hashes):
    def difference(field):
        initial = dev.get(field)
        if not isinstance(initial, dict):
            raise ValueError(f'开发记录缺少有效的 {field}')
        diff = asset_changes(initial, current_hashes)
        paths = sorted(set(sum(diff.values(), [])))
        return {'status': 'observed', **diff, 'paths': paths,
                'components': sorted({'skill' if p.startswith('openskill/') else p.split('/')[0] for p in paths})}
    full = difference('parent_file_hashes')
    full['development_delta'] = difference('initial_file_hashes')
    return full
