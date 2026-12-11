"""Read-only view of version lineage and its actual evaluation evidence."""
import difflib
import json

from rasbot.precision.benchmark.catalog import SCHEMA as PRECISION_BENCHMARK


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
    with store.connect() as connection:
        versions = connection.execute('SELECT id, parent, created, body FROM versions ORDER BY created DESC').fetchall()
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
            if not roles:
                continue
            decision = run.get('decision') or {}
            evaluation = dict(id=run['id'], roles=roles, state=run['state'], evaluator_id=run['evaluator_id'],
                              created=run['created'], trials=[
                                  {k: t[k] for k in ('task_id', 'role', 'slug', 'terminal_state') if k in t}
                                  for t in run['trials'] if t['role'] in roles])
            if decision.get('schema') == PRECISION_BENCHMARK:
                evaluation['decision'] = {key: decision[key] for key in ('q', 'e', 'g', 'efficiency_metric', 'g_bounds') if key in decision}
            elif run.get('scores'):
                evaluation['scores'] = run['scores']
            evaluations.append(evaluation)
        record = {'id': identity, 'parent': version['parent'], 'created': version['created'],
                       'agent_id': body['agent_id'],
                       'adopted': identity == adopted_by_agent.get(body['agent_id']), 'evaluations': evaluations}
        if 'execution_files' in body:
            snapshot = 'execution_files' not in parent
            record['source_snapshot'] = snapshot
            record['file_diffs'] = compare_sources(parent.get('execution_files', {}), body['execution_files'], snapshot)
        result.append(record)
    return result
