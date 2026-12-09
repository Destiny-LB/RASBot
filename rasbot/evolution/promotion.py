"""Atomic adoption and rollback of evaluated Harness versions."""
import json
from rasbot.core import now


def adopt(c, run, fallback):
    agent = run['agent_id']
    current = c.execute('SELECT version FROM champions WHERE domain=?', (agent,)).fetchone()
    actual = current[0] if current else fallback
    intervened = any(
        c.execute("SELECT 1 FROM events WHERE task_id=? AND kind='panel.user_message' LIMIT 1",
                  (trial['task_id'],)).fetchone() for trial in run.get('trials', [])
    )
    if intervened:
        run.update(state='inconclusive', reason='演进试验存在人工会话干预')
        run.setdefault('decision', {}).update(state=run['state'], reason=run['reason'])
    elif actual != run['baseline']:
        run.update(state='inconclusive', reason='Adopted version changed during experiment; promotion requires fresh comparison')
        run.setdefault('decision', {}).update(state=run['state'], reason=run['reason'])
    else:
        run['previous_champion'] = current[0] if current else None
        c.execute('INSERT INTO champions VALUES(?,?) ON CONFLICT(domain) DO UPDATE SET version=excluded.version', (agent, run['candidate']))


def rollback(store, run):
    agent = run['agent_id']
    with store.connect() as c:
        c.execute("BEGIN IMMEDIATE")
        current = c.execute("SELECT version FROM champions WHERE domain=?", (agent,)).fetchone()
        if not current or current[0] != run['candidate']:
            raise ValueError('Champion changed since this promotion')
        if "previous_champion" not in run:
            raise ValueError("晋升记录缺少 previous_champion，无法回滚")
        previous = run["previous_champion"]
        if previous is None:
            c.execute("DELETE FROM champions WHERE domain=?", (agent,))
        else:
            c.execute("UPDATE champions SET version=? WHERE domain=?", (previous, agent))
        run['timeline'].append({'time': now(), 'event': 'rolled back to ' + (previous or 'initial Harness')})
        c.execute('UPDATE evolution_runs SET body=? WHERE id=?',
                  (json.dumps(run, ensure_ascii=False), run['id']))
