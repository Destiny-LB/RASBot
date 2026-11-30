"""Read-only view of version lineage and its actual evaluation evidence."""
import difflib
import json


def audit_versions(store, adopted_by_agent, runs):
    snapshot = store.snapshot()
    versions = snapshot['versions']
    bodies = {v['id']: json.loads(v['body']) for v in versions}
    result = []
    for version in versions:
        identity = version['id']
        body = bodies[identity]
        if not body.get('agent_id'):
            continue
        parent = bodies.get(version['parent'], {})
        file_based = body['agent_id'] == 'precision' or 'execution_files' in body
        old_files, new_files = parent.get('execution_files', {}), body.get('execution_files', {})
        is_snapshot = 'execution_files' in body and (version['parent'] is None or
            (body.get('name') == 'frozen-execution-baseline' and 'execution_files' not in parent))
        file_diffs = [{'path': name, 'status': 'snapshot' if is_snapshot else ('removed' if name not in new_files else 'modified' if name in old_files else 'added'),
                       'content': new_files.get(name, '') if is_snapshot else None,
                       'diff': '' if is_snapshot else '\n'.join(difflib.unified_diff(
                           old_files.get(name, '').splitlines(), new_files.get(name, '').splitlines(),
                           fromfile='parent/' + name, tofile='current/' + name, lineterm=''))}
                      for name in sorted(set(old_files) | set(new_files))
                      if old_files.get(name) != new_files.get(name)]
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
                       'adopted': identity == adopted_by_agent.get(body['agent_id']), 'body': body, 'evaluations': evaluations,
                       'file_diffs': file_diffs, 'source_snapshot': is_snapshot}
        if not file_based:
            record['instruction_diff'] = '\n'.join(difflib.unified_diff(
                parent.get('agent_instructions', '').splitlines(), body.get('agent_instructions', '').splitlines(),
                fromfile='parent overlay', tofile='current overlay', lineterm=''))
        result.append(record)
    return result
