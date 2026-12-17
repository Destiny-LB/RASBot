"""Read execution evidence without re-evaluating the Harness generation strategy."""
from .execution.archive import read_manifest
from .execution.evidence import generation_integrity, input_integrity, task_evidence


def analyze(task, report, run_root=None):
    result = task['result']
    if task['state'] in ('validation_failed', 'execution_failed'):
        reason = result.get('delivery_reason') or result.get('error')
        if reason:
            report['diagnosis']['validation_reason'] = reason
    evidence = report['evidence'] = task_evidence(task)
    stamp = result.get('evidence_archive') or {}
    if stamp.get('status') == 'complete':
        evidence['input_source'] = 'task_evidence'
        try:
            if run_root is None:
                raise ValueError('缺少任务证据目录')
            record = read_manifest(run_root, task)
            if record['status'] != 'complete':
                raise ValueError('任务证据归档不完整')
            executed = run_root / 'evidence' / 'executed-suite.json'
            expected = record['files'][executed.name]
            integrity = input_integrity(executed, expected)
            evidence['input_hashes'] = dict(atk_input=expected, suite=record.get('suite_sha256'))
        except (OSError, TypeError, KeyError, ValueError) as exc:
            integrity = dict(status='invalid', verified=False, issues=[str(exc)])
    else:
        evidence['input_source'] = 'task_evidence' if result.get('verified_input') else 'workspace'
        integrity = generation_integrity(result, run_root)
        evidence['input_hashes'] = dict(atk_input=result.get('validation', {}).get('atk_input_sha256'))
    evidence['generation_integrity'] = integrity
    return report
