"""Domain registration and dispatch."""
from copy import deepcopy
import re


class AgentRegistry:
    @classmethod
    def builtins(cls, repo):
        from .precision.agent import PrecisionAgent
        return cls([PrecisionAgent(repo)])

    def __init__(self, agents):
        self.adapters = {}
        for agent in agents: self.register(agent)
    def register(self, agent):
        if not re.fullmatch(r'[a-z][a-z0-9_-]*', agent.id): raise ValueError('Invalid Agent identifier')
        if agent.id in self.adapters: raise ValueError('Agent already registered')
        self.adapters[agent.id] = agent
    def get(self, identity):
        agent = self.adapters.get(identity)
        if not agent or not agent.available: raise ValueError('Agent is not connected: ' + str(identity))
        return agent
    def public(self):
        result = [{k: getattr(a, k) for k in ('id','name','available','execution','evolution','task_label','harness_id','evaluator_id','evolution_goal')}
                  for a in self.adapters.values()]
        for item in result:
            scope = getattr(self.adapters[item['id']], 'public_evolution_scope', None)
            if scope is not None:
                item['evolution_scope'] = deepcopy(scope)
        result += [{'id': 'sdc', 'name': 'SDC 检测 Agent', 'available': False, 'execution': False, 'evolution': False},
                   {'id': 'resilience', 'name': '弹性容错 Agent', 'available': False, 'execution': False, 'evolution': False}]
        return [a for a in result if a['available'] or a['id'] not in self.adapters]
