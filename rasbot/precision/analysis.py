"""Analyze precision evidence and case traceability."""
import hashlib
import json
from pathlib import Path
from .quality import diversity
from .execution.evidence import task_evidence

from .development.traceability import VERSION, traceability


def analyze(task, report, repo, dependencies):
    if task['state'] in ('validation_failed', 'execution_failed'):
        result = task['result']
        reason = result.get('delivery_reason') or result.get('error')
        if reason:
            report['diagnosis']['validation_reason'] = reason
    report['evidence'] = task_evidence(task)
    from .development.diagnostics import diagnose
    report['meta_evaluation'] = diagnose(task, repo, dependencies)
    workspace = task['result'].get('workspace')
    if not workspace:
        report['quality'] = {'status': 'unavailable'}; return report
    root = Path(workspace)
    paths = [root / '01_generate/submission/test_suite.json', root / '01_generate/report/trigger_coverage.json']
    try:
        raw = [p.read_bytes() for p in paths]
        report['quality'] = traceability(*[json.loads(b) for b in raw])
        report['input_diversity'] = diversity(json.loads(raw[0]))
        report['quality']['artifact_sha256'] = [hashlib.sha256(b).hexdigest() for b in raw]
    except (OSError, ValueError, TypeError):
        report['quality'] = {'version': VERSION, 'status': 'unavailable_or_invalid'}
    return report
