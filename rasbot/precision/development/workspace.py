"""Prepare private candidate and diagnostic workspaces."""
import shutil
from pathlib import Path
from ..package import editable, hashes, materialize, materialize_references, protected_digest
from .sources import collect
from .check_budget import PREPARATION_TIMEOUT

def prepare(adapter, runtime, source, root, body):
    from .toolchain import prepare as prepare_workspace
    package = root / 'execution-package'
    materialize(package, body['execution_files'])
    references = materialize_references(package, adapter.repo, source['slug'])
    smoke = root / 'smoke'; smoke.mkdir()
    workspace, _ = prepare_workspace(runtime, source['slug'], smoke, body['execution_files'], timeout=PREPARATION_TIMEOUT)
    workspace = Path(workspace)
    reference = root / 'reference'
    reference.mkdir()
    # Expose documentation only, not the repository-wide task/holdout directories.
    docs = adapter.repo / 'docs'
    if docs.is_dir():
        for file in docs.rglob('*'):
            if editable(file.relative_to(adapter.repo).as_posix()):
                continue
            if file.is_file() and not file.is_symlink() and file.suffix in ('.md', '.json', '.yaml', '.yml'):
                out = reference / 'docs' / file.relative_to(docs)
                out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(file, out)
    return {'root': str(root), 'package': str(package), 'workspace': str(workspace),
                          'training_slug': source['slug'], 'protected': protected_digest(workspace),
                          'initial_file_hashes': hashes(collect(package, list(body['execution_files']), references)),
                          'original_files': list(body['execution_files']), 'reference_files': references,
                          'reference': str(reference), 'status': 'ready'}
