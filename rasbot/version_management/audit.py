"""Read-only view of version lineage and linked evolution runs."""
import difflib
import json

from .adoption import latest_promotion, rollback_blocker
from .registry import checked_file, read_body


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


def version_history(store, adopted_by_agent):
    with store.connect() as connection:
        connection.execute('BEGIN')
        versions = connection.execute('SELECT id, parent, created, body FROM versions ORDER BY created DESC').fetchall()
        history = [dict(r) for r in connection.execute('SELECT * FROM version_adoptions ORDER BY seq DESC')]
        linked_runs = {}
        for row in connection.execute("""
                SELECT id, json_extract(body, '$.state') AS state,
                       json_extract(body, '$.baseline') AS baseline, json_extract(body, '$.candidate') AS candidate
                FROM evolution_runs
                ORDER BY created DESC, id DESC"""):
            for role in ('baseline', 'candidate'):
                if row[role]:
                    linked_runs.setdefault(row[role], []).append(dict(id=row['id'], role=role, state=row['state']))
        rollback = {}
        for agent, current in adopted_by_agent.items():
            promotion = latest_promotion(connection, agent)
            if promotion and promotion['version'] == current:
                rollback[current] = dict(target=promotion['previous'], promotion_id=promotion['seq'],
                                         blocker=rollback_blocker(connection, agent))
    bodies, errors = {}, {}
    for version in versions:
        identity = version['id']
        try:
            bodies[identity] = read_body(store.versions.root, version)
        except (OSError, ValueError) as exc:
            bodies[identity] = json.loads(version['body'])
            errors[identity] = str(exc)
    result = []
    for version in versions:
        identity = version['id']
        body = bodies[identity]
        if not body.get('agent_id'):
            continue
        parent = bodies.get(version['parent'], {})
        record = {'id': identity, 'parent': version['parent'], 'created': version['created'],
                  'agent_id': body['agent_id'], 'adopted': identity == adopted_by_agent.get(body['agent_id']),
                  'evaluations': linked_runs.get(identity, [])}
        if version['parent'] is not None:
            try:
                summary = checked_file(store.versions.root / identity, 'improvements.json')
                record['summary'] = json.loads(summary.read_bytes())
            except (OSError, ValueError) as exc:
                record['summary_error'] = str(exc)
        record['adoptions'] = [event for event in history if event['version'] == identity]
        if identity in rollback:
            record['rollback'] = rollback[identity]
        if identity in errors or version['parent'] in errors:
            record['source_error'] = errors.get(identity) or errors[version['parent']]
        elif 'execution_files' in body:
            snapshot = 'execution_files' not in parent
            record['source_snapshot'] = snapshot
            record['file_diffs'] = compare_sources(parent.get('execution_files', {}), body['execution_files'], snapshot)
        result.append(record)
    return result
