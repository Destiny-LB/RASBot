import json
import os
from pathlib import Path

from .task_states import public_task_record


DEFAULT_INSTRUCTIONS = ('You plan AI reliability experiments. State hypotheses, controls, '
    'evidence requirements and stopping conditions. Never claim experiments were run. '
    'Return a Chinese experiment plan. Do not reveal or request secrets.')


class Runtime:
    def __init__(self, store, repo=None, registry=None):
        self.store = store
        self.repo = Path(repo or os.environ.get('RASBOT_PRECISION_REPO', '../PrecisionTesting-main')).resolve()
        from .agents import AgentRegistry, PrecisionAgent, DemoAgent
        self.registry = registry or AgentRegistry([PrecisionAgent(self.repo), DemoAgent()])
        self._baselines = {}

    @property
    def baseline(self):
        return self.baseline_for('precision')

    def baseline_for(self, agent_id):
        agent = self.registry.get(agent_id)
        if hasattr(agent, 'initial_version'):
            if not self._baselines.get(agent_id):
                self._baselines[agent_id] = agent.initial_version(self)
            return self._baselines[agent_id]
        return self.store.version({'name': 'baseline', 'agent_id': agent_id, 'instructions': DEFAULT_INSTRUCTIONS})

    def resolve_task(self, agent, slug, version):
        if agent.execution and (slug not in agent.catalog() or not agent.eligible(slug)):
            raise ValueError('Select a task from this Agent catalog')
        chosen = version or self.adopted(agent.id)
        with self.store.connect() as c:
            row = c.execute('SELECT body FROM versions WHERE id=?', (chosen,)).fetchone()
        if not row:
            raise ValueError('Unknown Harness version')
        body = json.loads(row[0])
        if body.get('agent_id') != agent.id:
            raise ValueError('Harness version belongs to a different Agent')
        return chosen, body

    def create(self, domain, slug, version=None, *, workflow=None, request_id=None, **agent_options):
        agent = self.registry.get(domain)
        if hasattr(agent, 'create_task'):
            return agent.create_task(self, slug, version, workflow=workflow, request_id=request_id,
                                     **agent_options)
        if workflow or agent_options:
            raise ValueError('Agent does not provide a workflow')
        chosen, _ = self.resolve_task(agent, slug, version)
        return self.store.create(domain, slug, chosen, request_id=request_id)

    def describe(self, task):
        agent = self.registry.get(task['domain'])
        record = public_task_record(task)
        return {**record, 'agent_id': agent.id, 'agent_name': agent.name, 'title': agent.title(task['slug'])}

    def champion(self, domain):
        with self.store.connect() as c:
            row = c.execute('SELECT version FROM champions WHERE domain=?', (domain,)).fetchone()
        return row[0] if row else None

    def adopted(self, domain='precision'):
        """Execution starts from the original baseline until a champion is promoted."""
        return self.champion(domain) or self.baseline_for(domain)

    def advance(self, identity):
        task = self.store.get(identity)
        if task['state'] != 'queued':
            return task
        if hasattr(self.registry.get(task['domain']), 'workflow_driver'):
            raise ValueError('任务由 Agent 端到端工作流自动执行和同步')
        if not self.store.transition(identity, 'queued', 'preparing', {}):
            return self.store.get(identity)
        try:
            target = self.store.root / 'runs' / identity
            target.mkdir(parents=True, exist_ok=True)
            agent = self.registry.get(task['domain'])
            state, result = agent.prepare(self, task, target)
            self.store.transition(identity, 'preparing', state, result)
        except Exception as error:
            self.store.transition(identity, 'preparing', 'preparation_failed', {'error': str(error)})
        return self.store.get(identity)
