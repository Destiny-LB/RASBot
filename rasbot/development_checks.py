"""Check a Precision candidate before freezing it for paired evaluation."""
import json
import subprocess
import tempfile
import time
from pathlib import Path

from .core import now
from .evaluation_budget import BudgetExhausted, remaining
from .precision_development import collect
from .precision_package import hashes
from .precision_toolchain import prepare
from .toolchain_contracts import check as check_contract


def check(runtime, agent_id, dev, seconds):
    deadline = time.monotonic() + max(0, seconds)
    root = Path(dev['root'])
    workspace = Path(dev['workspace'])
    generation = (root / 'check-generation').is_file()
    result = {'version': 'development-freeze', 'started': now(), 'passed': False,
              'generation_requested': generation}
    try:
        remaining(deadline, 180)
        files = collect(dev['package'], dev['original_files'], dev.get('reference_files'))
        manifest = {'agent_id': agent_id, 'workspace': str(workspace), 'attempt': str(root),
                    'protected': dev['protected'], 'validation_deadline': deadline}

        # Exercise the public interfaces independently of the improver's chosen trial.
        if 'scripts/create_workspace.py' in files:
            with tempfile.TemporaryDirectory(dir=root) as temp:
                _, evidence = prepare(runtime, dev['training_slug'], Path(temp), files, deadline=deadline)
                result['preparation_checked'] = evidence['passed']
        passed = True
        if 'scripts/verify_schema.py' in files:
            contract_manifest = dict(manifest, execution_root=dev['package'], execution_files=hashes(files),
                                     reference_files=dev['reference_files'])
            with tempfile.TemporaryDirectory(dir=root) as temp:
                suite = Path(temp) / 'suite.json'
                suite.write_text(json.dumps([{'id': 1, 'generate_intent': 'Check the schema interface',
                    'trigger_library_ref': ['CODE-smoke-case: Validate one input.'],
                    'inputs': [{'name': 'x', 'type': 'tensor', 'dtype': 'float32', 'shape': [1]}]}]), encoding='utf8')
                contract = check_contract(runtime, contract_manifest, suite)
            result['toolchain_contract'] = contract
            passed = contract['passed']
            if contract.get('reason') == 'budget_exhausted':
                raise BudgetExhausted('budget_exhausted')
            if contract.get('status') == 'error':
                result['reason'] = 'toolchain_evidence_unavailable'
        if passed and generation:
            remaining(deadline, 180)
            verdict = runtime.registry.get(agent_id).validate(runtime, manifest)
            result['validation'] = verdict
            passed = verdict['passed']
            if verdict.get('reason') == 'budget_exhausted':
                raise BudgetExhausted('budget_exhausted')
        remaining(deadline, 180)
        result['passed'] = passed
    except (BudgetExhausted, subprocess.TimeoutExpired):
        result['reason'] = 'budget_exhausted'
    except Exception as error:
        result['error'] = f'{type(error).__name__}: {error}'
    result['finished'] = now()
    result['artifact'] = str(root / 'development-check.json')
    Path(result['artifact']).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf8')
    return result
