"""Candidate source collection, changes and protected assets."""
from pathlib import Path
from ..package import CORE, asset_changes, editable, protected_digest, references_intact, validate_files

def collect(root, original, references):
    if any(not editable(name) for name in original):
        raise ValueError("Unsupported source in development parent")
    root = Path(root)
    if not root.is_dir() or root.is_symlink() or (hasattr(root, 'is_junction') and root.is_junction()):
        raise ValueError('Invalid development source root')
    files = {}
    if not isinstance(references, dict):
        raise ValueError('开发记录缺少有效的 reference_files')
    if not references_intact(root, references):
        raise ValueError('Development changed fixed script references')
    for p in root.rglob('*'):
        if p.is_symlink() or (hasattr(p, 'is_junction') and p.is_junction()):
            raise ValueError('Linked development source rejected')
        if not p.is_file() or '__pycache__' in p.parts:
            continue
        name = p.relative_to(root).as_posix()
        if name in references:
            continue
        if not editable(name):
            raise ValueError('Unapproved development source: ' + name)
        files[name] = p.read_bytes().decode('utf-8')
    if any(name in CORE for name in set(original)-set(files)):
        raise ValueError('Development cannot delete inherited sources')
    return validate_files(files)


def changes(dev):
    return asset_changes(dev['protected'], protected_digest(Path(dev['workspace'])))


def observe(dev):
    # Read only allowed candidate sources, even when artifact acceptance failed.
    current = {}
    root = Path(dev['package'])
    for folder in ('openskill', 'scripts', 'prompts', 'docs', 'tests'):
        for p in (root / folder).rglob('*'):
            if p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(root.resolve()) and editable(p.relative_to(root).as_posix()):
                import hashlib
                current[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    def difference(field):
        initial = dev.get(field)
        if not isinstance(initial, dict):
            raise ValueError(f'开发记录缺少有效的 {field}')
        diff = asset_changes(initial, current)
        paths = sorted(set(sum(diff.values(), [])))
        return {'status': 'observed', **diff, 'paths': paths,
                'components': sorted({'skill' if p.startswith('openskill/') else p.split('/')[0] for p in paths})}
    full = difference('parent_file_hashes')
    full['development_delta'] = difference('initial_file_hashes')
    return full
