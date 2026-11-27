"""Coding-agent process adapter. Does not bypass runtime tool permissions."""
from .evaluation_policy import QUALITY_POLICY
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import uuid
from .precision_warnings import classify
from .task_contract import render
from .precision_package import snapshot as source_snapshot, materialize, intact, materialize_references, references_intact


def executable():
    override = os.environ.get('RASBOT_OPENCODE_BIN')
    if override:
        path = Path(override)
    elif os.name == 'nt':
        native = shutil.which('opencode.exe')
        path = (Path(native) if native else
                Path(os.environ.get('APPDATA', '')) / 'npm/node_modules/@opencode/cli/bin/opencode.exe')
    else:
        found = shutil.which('opencode')
        if not found:
            raise ValueError('OpenCode executable not found')
        path = Path(found)
    if not path.is_file():
        raise ValueError('OpenCode not found; set RASBOT_OPENCODE_BIN')
    if path.suffix.lower() in ('.cmd', '.ps1', '.bat', '.js'):
        raise ValueError('Configure the native OpenCode executable, not a script wrapper')
    return [str(path)]


def protected_digest(workspace):
    result = {}
    for relative in ('01_generate/src', '01_generate/interfaces',
                     '01_generate/submission/test_suite.template.json',
                     '02_atk_run/atk_runnable', '02_atk_run/atk_run_config.json'):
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


def bundle(runtime, task_id):
    task = runtime.store.get(task_id)
    if task['domain'] != 'precision' or task['state'] != 'prepared':
        raise ValueError('A prepared precision task is required')
    workspace = Path(task['result']['workspace']).resolve()
    root = runtime.store.root / 'runs' / task_id
    if not workspace.is_relative_to(root) or not workspace.is_dir():
        raise ValueError('Workspace is outside the task run directory')
    prompt = runtime.registry.get('precision').task_prompt(task['slug'])
    attempt = root / 'agent' / uuid.uuid4().hex
    attempt.mkdir(parents=True)
    snapshot = json.loads(Path(task['result']['skills_snapshot']).read_text(encoding='utf-8'))
    skill = snapshot['01_generate_test_rules.md']['content']
    with runtime.store.connect() as c:
        harness = json.loads(c.execute('SELECT body FROM versions WHERE id=?', (task['version'],)).fetchone()[0])
    overlay = harness.get('agent_instructions', '')
    files = harness.get('execution_files')
    if files is None:
        files = source_snapshot(runtime.repo)
    execution_root = attempt / 'execution-package'
    package_hashes = materialize(execution_root, files)
    reference_hashes = materialize_references(execution_root, runtime.repo, task['slug'])
    skill = files.get('openskill/01_generate_test_rules.md', skill)
    # Resolve existing Skill commands to the versioned execution scripts.
    skill = skill.replace('$REPO_ROOT/scripts/', '$EXECUTION_ROOT/scripts/')
    skill = skill.replace('${REPO_ROOT}/scripts/', '${EXECUTION_ROOT}/scripts/')
    trusted_scripts = {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                       for p in (runtime.repo / 'scripts').rglob('*.py')}
    text = render(runtime.repo, execution_root, workspace, task['slug'], skill,
                  prompt, overlay)
    if harness.get('execution_scope')=='precision-generation-toolchain':
        from .precision_toolchain import prompt as generate_prompt
        guidance=generate_prompt(runtime,execution_root,task['slug'])
        if not intact(execution_root,package_hashes) or not references_intact(execution_root,reference_hashes):
            raise ValueError('Prompt generator mutated frozen package')
        text += '\n## Candidate task guidance (fixed task facts and platform contract take precedence)\n'+guidance
        text += '\n## Versioned workflow Skills (only Step 1 executed in this harness)\n'
        for name,content in sorted(files.items()):
            if name.startswith('openskill/') and name!='openskill/01_generate_test_rules.md':text+='\n### '+name+'\n'+content
    instruction = attempt / 'task.md'
    instruction.write_text(text, encoding='utf-8')
    manifest = {'engine': 'opencode', 'harness': task['version'],
                'cwd': str(workspace), 'transport': 'http', 'instruction': str(instruction),
                'instruction_sha256': hashlib.sha256(text.encode()).hexdigest(),
                'workspace': str(workspace), 'attempt': str(attempt),
                'execution_root': str(execution_root), 'execution_files': package_hashes,
                'reference_files': reference_hashes,
                'trusted_scripts': trusted_scripts,
                'protected': protected_digest(workspace), 'scope': 'generate-only',
                'execution_scope':harness.get('execution_scope')}
    (attempt / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    return manifest


def validate(runtime, manifest):
    import time
    from .evaluation_budget import remaining
    manifest=dict(manifest)
    manifest.setdefault('validation_deadline',time.monotonic()+manifest.get('validation_timeout',180))
    workspace = Path(manifest['workspace'])
    if manifest.get('execution_root') and 'reference_files' in manifest and not references_intact(manifest['execution_root'], manifest['reference_files']):
        return {'passed': False, 'reason': 'Fixed execution reference files changed'}
    if manifest.get('execution_root') and not intact(manifest['execution_root'], manifest['execution_files']):
        return {'passed': False, 'reason': 'Versioned execution sources changed during trial'}
    if 'trusted_scripts' in manifest:
        current = {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                   for p in (runtime.repo / 'scripts').rglob('*.py')}
        if current != manifest['trusted_scripts']:
            return {'passed': False, 'reason': 'Independent evaluator scripts changed'}
    changes = asset_changes(manifest['protected'], protected_digest(workspace))
    if any(changes.values()):
        return {'passed': False, 'reason': 'Protected task assets changed', 'asset_changes': changes}
    suite = workspace / '01_generate/submission/test_suite.json'
    if not suite.is_file():
        return {'passed': False, 'reason': 'test_suite.json missing; agent text is not evidence'}
    rules = json.loads(suite.read_text(encoding='utf-8'))
    config = json.loads((workspace / '02_atk_run/atk_run_config.json').read_text(encoding='utf-8'))
    expected = config['max_cases']
    if not isinstance(rules, list) or len(rules) != expected:
        return {'passed': False, 'reason': 'Rule count does not match max_cases',
                'expected': expected, 'actual': len(rules) if isinstance(rules, list) else None}
    seen = set()
    duplicates = []
    for index, rule in enumerate(rules):
        if not isinstance(rule, dict) or not isinstance(rule.get('inputs'), (dict, list)):
            return {'passed': False, 'reason': 'Malformed case inputs', 'case_index': index}
        signature = json.dumps(rule['inputs'], sort_keys=True, ensure_ascii=False)
        if signature in seen:
            duplicates.append(rule.get('id', index))
        seen.add(signature)
    from .execution_package import GENERATION_DELIVERABLES
    required = [name for name in GENERATION_DELIVERABLES if name.startswith('01_generate/report/')]
    missing = [name for name in required if not (workspace / name).is_file()
               or not (workspace / name).stat().st_size]
    if missing:
        return {'passed': False, 'reason': 'Required Step 1 deliverables missing', 'missing': missing}
    output = workspace / '02_atk_run/atk_input/test_suite.atk.json'
    # Generate into a fresh directory so an older output cannot satisfy this gate.
    # Keep the old artifact untouched unless this invocation succeeds without warnings.
    output.parent.mkdir(parents=True, exist_ok=True)
    tool_env = dict(os.environ)
    deps = runtime.store.root / 'tool-deps'
    if deps.is_dir():
        tool_env['PYTHONPATH'] = str(deps)
    tool_env['PYTHONUTF8'] = '1'
    with tempfile.TemporaryDirectory(prefix='.rasbot-validation-', dir=output.parent) as temp:
        fresh_output = Path(temp) / output.name
        args = [sys.executable, '-X', 'utf8', str(runtime.repo / 'scripts/prepare_atk_submission.py'),
                'prepare', '--task-dir', str(workspace), '--submission', str(suite), '-o', str(fresh_output)]
        result = subprocess.run(args, cwd=runtime.repo, capture_output=True, timeout=remaining(manifest['validation_deadline'],manifest.get('validation_timeout',180)),
                                encoding='utf-8', errors='replace', env=tool_env)
        log = result.stdout + result.stderr
        (Path(manifest['attempt']) / 'validation.log').write_text(log, encoding='utf-8')
        warning_details = classify(log)
        clean = result.returncode == 0 and not any(w['blocking'] for w in warning_details) and fresh_output.is_file()
        if clean:
            try:
                materialized = json.loads(fresh_output.read_text(encoding='utf-8'))
                clean = isinstance(materialized, list) and len(materialized) == expected
            except (ValueError, UnicodeError):
                clean = False
        if clean:
            os.replace(fresh_output, output)
    contract = None
    if clean and manifest.get('execution_scope')=='precision-generation-toolchain':
        from .toolchain_contracts import check
        contract=check(runtime,manifest,suite)
        clean=contract['passed']
    return {'toolchain_contract':contract, 'passed': clean, 'returncode': result.returncode, 'warnings': bool(warning_details), 'warning_details': warning_details,
            'warning_policy': QUALITY_POLICY,
            'duplicate_count': len(duplicates),
            'expected_count': expected, 'actual_count': len(rules),
            'suite_sha256': hashlib.sha256(suite.read_bytes()).hexdigest(),
            'atk_input_sha256': hashlib.sha256(output.read_bytes()).hexdigest() if clean else None,
            'suite': str(suite), 'atk_input': str(output), 'hardware_executed': False}
