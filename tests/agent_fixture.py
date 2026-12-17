"""Minimal adapter for exercising platform contracts in isolated stores."""


class StubAgent:
    id = 'stub'
    name = 'Test agent'
    available = True
    execution = False
    evolution = False
    task_label = 'Test task'
    harness_id = 'stub'
    evaluator_id = None
    evolution_goal = None

    def catalog(self):
        return []

    def title(self, key):
        return key

    def prepare(self, runtime, task, target):
        return 'task_succeeded', {'slug': task['slug']}
