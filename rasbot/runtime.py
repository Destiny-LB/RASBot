import json
import os
from pathlib import Path


DEFAULT_INSTRUCTIONS = ('You plan AI reliability experiments. State hypotheses, controls, '
    'evidence requirements and stopping conditions. Never claim experiments were run. '
    'Return a Chinese experiment plan. Do not reveal or request secrets.')


class Runtime:
    def __init__(self, store, repo=None, registry=None):
        self.store = store
        self.repo = Path(repo or os.environ.get('RASBOT_PRECISION_REPO', '../PrecisionTesting-main')).resolve()
        from .agents import AgentRegistry, PrecisionAgent, DemoAgent
        self.registry = registry or AgentRegistry([PrecisionAgent(self.repo), DemoAgent()])
        self._baseline = None

    @property
    def baseline(self):
        if self._baseline is None:
            self._baseline = self._precision_baseline()
        return self._baseline

    def _precision_baseline(self):
        with self.store.connect() as c:
            first = c.execute("""SELECT id FROM versions WHERE parent IS NULL
                                 AND json_extract(body,'$.agent_id')='precision'
                                 AND json_type(body,'$.execution_files')='object'
                                 ORDER BY created,id LIMIT 1""").fetchone()
        if first:
            return first[0]
        body = dict(name='baseline', agent_id='precision')
        if (self.repo / '.git').exists():
            import subprocess
            from .precision_package import SCOPE, editable
            names = subprocess.check_output(["git", "-C", str(self.repo), "ls-files", "-co",
                                             "--exclude-standard", "--deduplicate", "-z",
                                             "--", "scripts", "openskill", "docs", "prompts", "tests"])
            files = {}
            for name in names.decode().split("\0"):
                if editable(name):
                    path = self.repo / name
                    if path.is_symlink():
                        raise ValueError("Unsupported execution source link: " + name)
                    if path.is_file():
                        files[name] = path.read_text(encoding="utf8")
            return self.store.version(dict(body, execution_scope=SCOPE, execution_files=files))
        return None  # No saved snapshot or source checkout is available.

    def baseline_for(self, agent_id):
        if agent_id == 'precision': return self.baseline
        return self.store.version({'name': 'baseline', 'agent_id': agent_id, 'instructions': DEFAULT_INSTRUCTIONS})

    def create(self, domain, slug, version=None, *, workflow=None, request_id=None, workflow_model=None, flexible_cases=False, evolution_trial=False, experiment_id=None):
        if domain == 'precision':
            if workflow is False:
                raise ValueError('精度任务必须执行端到端流程')
            from .hardware import require_config
            require_config(self.store)
            if evolution_trial and not (version and experiment_id and workflow_model):
                raise ValueError('精度试验必须绑定演进轮次、执行版本和模型')
            workflow = True
        agent = self.registry.get(domain)
        if agent.execution and (slug not in agent.catalog() or not agent.eligible(slug)):
            raise ValueError('Select a task from this Agent catalog')
        ordinary_precision = domain == 'precision' and not evolution_trial
        if ordinary_precision and version is not None:
            raise ValueError('普通任务自动选择当前采用版本')
        chosen = version or self.adopted(domain)
        with self.store.connect() as c:
            row = c.execute('SELECT body FROM versions WHERE id=?', (chosen,)).fetchone()
        if not row: raise ValueError('Unknown Harness version')
        body = json.loads(row[0])
        if ordinary_precision and 'execution_files' not in body:
            raise ValueError("普通任务需要包含执行文件快照的 Harness")
        if body.get('agent_id') != domain:
            raise ValueError('Harness version belongs to a different Agent')
        if workflow:
            if domain != 'precision':
                raise ValueError('原生精度工作流仅支持 Precision Agent')
            if ordinary_precision:
                return self.store.create(domain, slug, chosen, workflow=True, request_id=request_id)
            return self.store.create(domain,slug,chosen,workflow=True, request_id=request_id, workflow_model=workflow_model, flexible_cases=flexible_cases, evolution_trial=evolution_trial, experiment_id=experiment_id)
        return self.store.create(domain, slug, chosen, request_id=request_id)

    def describe(self, task):
        agent = self.registry.get(task['domain'])
        return {**task, 'agent_id': agent.id, 'agent_name': agent.name, 'title': agent.title(task['slug'])}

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
        if task['domain'] == 'precision':
            raise ValueError('精度任务由端到端工作流自动执行和同步')
        if not self.store.transition(identity, 'queued', 'preparing', {}):
            return self.store.get(identity)
        try:
            target = self.store.root / 'runs' / identity
            target.mkdir(parents=True, exist_ok=True)
            agent = self.registry.get(task['domain'])
            state, result = agent.prepare(self, task, target)
            self.store.transition(identity, 'preparing', state, result)
        except Exception as error:
            self.store.transition(identity, 'preparing', 'failed', {'error': str(error)})
        return self.store.get(identity)
