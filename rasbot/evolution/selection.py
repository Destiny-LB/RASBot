"""Deterministic evidence selection from a persisted evaluation pool."""
import json


class Selection:
    def __init__(self, runtime, agent_id='precision'):
        self.runtime = runtime
        self.agent = runtime.registry.get(agent_id)
        if not self.agent.evolution: raise ValueError("Agent does not support evolution")
        self.path = runtime.store.root / ('evaluation-pool-' + agent_id + '.json')

    def pool(self):
        if hasattr(self.agent, 'trial_protocol'):
            return self.agent.trial_protocol.pool(self.runtime, self.agent)
        if not self.path.exists():
            tasks = [s for s in self.agent.catalog() if self.agent.eligible(s)]
            with self.path.open('x', encoding='utf-8') as out:
                json.dump({'slugs': tasks}, out)
        return json.loads(self.path.read_text(encoding='utf-8'))['slugs']

    def start_inputs(self, data):
        for key in ('source_ids', 'slugs'):
            if key in data and not isinstance(data[key], list):
                raise ValueError('任务选择必须是列表')
        if 'source_ids' in data and 'slugs' in data:
            sources, slugs = data['source_ids'], data['slugs']
            available = self.pool()
            protocol = getattr(self.agent, 'trial_protocol', None)
            if protocol:
                available = protocol.start_pool(self.runtime, available)
            else:
                available = [s for s in available if self.agent.eligible(s)]
        else:
            choices = self.recommend(data)
            if not choices.get('benchmark_ready', True):
                raise ValueError(choices['reason'])
            sources, slugs, available = choices['source_ids'], choices['slugs'], choices['pool']
        if any(s not in available for s in slugs):
            raise ValueError('所选评测算子不在可用范围内，请刷新任务列表')
        return sources, slugs

    def recommend(self, requested=None):
        if hasattr(self.agent, 'trial_protocol'):
            return self.agent.trial_protocol.recommend(self.agent, self.pool(), self.runtime, requested)
        return default_choices(self.agent, [s for s in self.pool() if self.agent.eligible(s)], self.runtime, requested)


def default_choices(agent, pool, runtime, requested=None):
    requested = requested or {}
    choices=[]
    for task in runtime.store.snapshot()['tasks']:
        result=task['result']
        if isinstance(result,str): result=json.loads(result)
        if task['domain']==agent.id and task['slug'] in pool and task['state'] in ('task_succeeded','validation_failed','execution_failed') and result.get('session_id'):
            choices.append({k:task[k] for k in ('id','slug','state','created','version')})
    choices.sort(key=lambda t:t['created'],reverse=True)
    source_ids = requested.get('source_ids', [choices[0]['id']] if choices else [])
    diagnosis = list(dict.fromkeys(t['slug'] for t in choices if t['id'] in source_ids))
    independent = next((s for s in pool if s not in diagnosis), None)
    slugs = requested.get('slugs', diagnosis + ([independent] if independent else []))
    return dict(agent_id=agent.id,agent_name=agent.name,goal=agent.evolution_goal,
        task_titles={slug:agent.title(slug) for slug in pool},source_ids=source_ids,
        slugs=slugs,source_choices=choices,pool=pool,ready=bool(source_ids and independent),
        reason='使用已结束任务的实际运行证据；独立评测在候选交付后执行' if source_ids else ('请选择已执行并结束的历史任务进行诊断，并选择不同的独立验证算子' if pool else '未找到算子任务，请检查任务目录'),
        policy='completed-run-evidence')
