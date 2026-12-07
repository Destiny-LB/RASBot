"""Prepare candidate sources and scratch space; historical tasks stay in place."""
from ..package import hashes, materialize
from .sources import collect


def prepare(root, body):
    package = root / 'execution-package'
    materialize(package, body['execution_files'])
    scratch = root / 'scratch'
    scratch.mkdir()
    from .version_tool import install
    tool = install(root)
    return {'root':str(root),'package':str(package),'scratch':str(scratch),
            'version_tool':str(tool),'original_files':list(body['execution_files']),
            'initial_file_hashes':hashes(collect(package, body['execution_files'])),
            'status':'ready'}
