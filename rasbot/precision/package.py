"""Versioned execution sources, separate from the platform's trusted evaluator."""
import hashlib
import os
import shutil
from pathlib import Path, PurePosixPath
from rasbot import source_package as package


def git_executable():
    executable = shutil.which('git')
    if executable:
        return executable
    if os.name == 'nt':
        import winreg
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
                try:
                    with winreg.OpenKey(hive, r'SOFTWARE\GitForWindows', 0, winreg.KEY_READ | view) as key:
                        location, _ = winreg.QueryValueEx(key, 'InstallPath')
                except OSError:
                    continue
                if isinstance(location, str) and Path(location).is_absolute():
                    git = Path(location) / 'cmd' / 'git.exe'
                    if git.is_file():
                        return str(git)
    raise ValueError('RASBot 找不到 Git，无法读取 PrecisionTesting 仓库。请安装 Git 或将其加入启动 RASBot 的进程 PATH。')


SCOPE = 'precision-generation-toolchain'
CORE = frozenset(['openskill/'+n for n in ('00_prepare_task.md','01_generate_test_rules.md','02_run_atk_verification.md','03_analyze_precision_report.md')] +
    ['scripts/'+n for n in ('create_workspace.py','prepare_atk_submission.py','verify_schema.py','verify_trigger_coverage.py')] +
    ['prompts/prompt_template.md', 'prompts/generate_prompt__repo_version_DS_aclnnName.py',
     'docs/trigger_library.md','docs/simplified_atk_test_rules__json.md','docs/decorated_atk_operator_schema__yaml.md'])
AUXILIARY = {'scripts/generation':{'.py','.json'}, 'scripts/common':{'.py','.json'},
             'prompts/fragments':{'.md','.txt'}, 'docs/generation':{'.md','.json'},
             'tests/generation':{'.py','.json'}}

def editable(name):
    if not package.safe_path(name):return False
    if name in CORE:return True
    p=PurePosixPath(name)
    return any(name.startswith(folder+'/') and p.suffix in extensions and
               not any(part.startswith('.') or part=='__pycache__' for part in p.parts)
               for folder,extensions in AUXILIARY.items())

# These are Harness workspace defaults, not part of the comparative evaluation contract.
WORKSPACE_DEFAULTS = (
    '01_generate/submission/test_suite.template.json',
    '02_atk_run/atk_input/test_suite.template.atk.json',
    '02_atk_run/atk_run_config.json',
)


def protected_digest(workspace):
    result = {}
    paths = ('01_generate/src', '01_generate/interfaces', '02_atk_run/atk_runnable')
    for relative in paths:
        path = workspace / relative
        files = path.rglob('*') if path.is_dir() else [path]
        for file in files:
            if file.is_file():
                result[file.relative_to(workspace).as_posix()] = hashlib.sha256(file.read_bytes()).hexdigest()
    return result


def asset_changes(expected, actual):
    return {'added': sorted(actual.keys() - expected.keys()),
            'deleted': sorted(expected.keys() - actual.keys()),
            'modified': sorted(k for k in expected.keys() & actual.keys() if expected[k] != actual[k])}


def snapshot(repo):
    return {p.relative_to(repo).as_posix(): p.read_bytes().decode('utf-8')
            for folder in ('openskill', 'scripts', 'prompts', 'docs', 'tests') for p in sorted((repo / folder).rglob('*'))
            if p.is_file() and editable(p.relative_to(repo).as_posix()) and not p.is_symlink()}


def validate_files(files):
    package.validate_files(files)
    for name, content in files.items():
        if PurePosixPath(name).parts[0] in ('tasks', '.git'):
            raise ValueError('Reserved runtime/reference directory: ' + name)
        if name.endswith('.py'):
            try:
                compile(content, name, 'exec')
            except (SyntaxError, ValueError) as error:
                raise ValueError('Invalid Python source: ' + name) from error
    return files


hashes = package.hashes


def materialize(root, files):
    validate_files(files)
    return package.materialize(root, files)
