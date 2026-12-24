"""Read-only view of version lineage and linked evolution runs."""
import difflib
import json

from .adoption import latest_adoption, switch_blocker
from .evaluation import eligible_versions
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
                       json_extract(body, '$.baseline') AS baseline, json_extract(body, '$.candidate') AS candidate,
                       created, 0 AS archived
                FROM evolution_runs
                UNION ALL
                SELECT run_id, state, baseline, candidate, created, 1
                FROM version_evaluations e
                WHERE NOT EXISTS (SELECT 1 FROM evolution_runs r WHERE r.id=e.run_id)
                ORDER BY created DESC, id DESC"""):
            for role in ('baseline', 'candidate'):
                if row[role]:
                    link = dict(id=row['id'], role=role, state=row['state'])
                    if row['archived']:
                        link['archived'] = True
                    linked_runs.setdefault(row[role], []).append(link)
        eligible = eligible_versions(store.versions, connection, adopted_by_agent)
        blockers = {agent: switch_blocker(connection, agent) for agent in adopted_by_agent}
        rollback = {}
        for agent, current in adopted_by_agent.items():
            entry = latest_adoption(connection, agent)
            if entry and entry['version'] == current:
                rollback[current] = dict(target=entry['previous'], adoption_id=entry['seq'],
                                         blocker=blockers[agent])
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
        evaluation = eligible.get(identity)
        current = adopted_by_agent.get(body['agent_id'])
        if evaluation and current and identity not in errors:
            record['adopt'] = dict(current=current, run_id=evaluation['run_id'], blocker=blockers[body['agent_id']])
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
