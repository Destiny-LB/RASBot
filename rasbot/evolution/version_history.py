"""Read-only view of version lineage and its actual evaluation evidence."""
import difflib
import json


def compare_sources(previous, current, snapshot):
    if snapshot:
        return [dict(path=name, status='snapshot', content=current[name], diff='') for name in sorted(current)]
    changes = []
    for name in sorted(previous.keys() | current.keys()):
        if previous.get(name) == current.get(name):
            continue
        status = 'added' if name not in previous else 'removed' if name not in current else 'modified'
        diff = difflib.unified_diff(previous.get(name, '').splitlines(), current.get(name, '').splitlines(),
                                    fromfile='parent/' + name, tofile='current/' + name, lineterm='')
        changes.append(dict(path=name, status=status, content=None, diff='\n'.join(diff)))
    return changes


def version_history(store, adopted_by_agent, runs):
    versions = store.snapshot()['versions']
    bodies = {v['id']: json.loads(v['body']) for v in versions}
    result = []
    for version in versions:
        identity = version['id']
        body = bodies[identity]
        if not body.get('agent_id'):
            continue
        parent = bodies.get(version['parent'], {})
        evaluations = []
        for run in runs:
            roles = [role for role in ('baseline', 'candidate') if run.get(role) == identity]
            if roles:
                evaluations.append({'id': run['id'], 'roles': roles, 'state': run['state'],
                                    'scores': run.get('scores'), 'decision': run.get('decision'), 'evaluator_id': run['evaluator_id'],
                                    'created': run['created'],
                                    'trials': [t for t in run['trials'] if t['role'] in roles]})
        record = {'id': identity, 'parent': version['parent'], 'created': version['created'],
                       'agent_id': body['agent_id'],
                       'adopted': identity == adopted_by_agent.get(body['agent_id']), 'body': body, 'evaluations': evaluations}
        if 'execution_files' in body:
            snapshot = 'execution_files' not in parent
            record['source_snapshot'] = snapshot
            record['file_diffs'] = compare_sources(parent.get('execution_files', {}), body['execution_files'], snapshot)
        elif 'agent_instructions' in body:
            record['instruction_diff'] = '\n'.join(difflib.unified_diff(
                parent.get('agent_instructions', '').splitlines(), body.get('agent_instructions', '').splitlines(),
                fromfile='parent overlay', tofile='current overlay', lineterm=''))
        result.append(record)
    return result
