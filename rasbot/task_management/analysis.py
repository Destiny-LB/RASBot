"""Read-only, versioned observations. Never rewrite historical evaluation scores."""
import json
from datetime import datetime
from pathlib import Path

TOOL_KINDS = ('read', 'edit', 'delete', 'move', 'search', 'execute', 'think', 'fetch', 'switch_mode')


def context_artifact(task):
    return next((e['payload']['artifact'] for e in reversed(task.get('events', []))
                 if e['kind'] == 'panel.snapshot'), None)


def diagnose(task):
    result = task['result']
    validation = result.get('validation', {})
    events = task.get('events', [])
    durations = {}
    transitions = [e for e in events if e['kind'].startswith('state.') or e['kind'] == 'task.created']
    for left, right in zip(transitions, transitions[1:]):
        seconds = max(0, (datetime.fromisoformat(right['created']) - datetime.fromisoformat(left['created'])).total_seconds())
        state = left['kind'].removeprefix('state.')
        durations[state] = round(durations.get(state, 0) + seconds, 3)
    failures = {}
    artifact = context_artifact(task)
    context_status = 'unavailable'
    if artifact:
        try:
            messages = json.loads(Path(artifact).read_text(encoding='utf-8'))
            for message in messages:
                for part in message.get('content', []):
                    if part.get('type') != 'tool':
                        continue
                    state = part.get('state', {})
                    if state.get('status') in ('error', 'failed'):
                        kind = state.get('kind')
                        if kind not in TOOL_KINDS:
                            kind = 'other'
                        failures[kind] = failures.get(kind, 0) + 1
            context_status = 'available'
        except (OSError, ValueError, TypeError, AttributeError):
            failures = {}
            context_status = 'unreadable'
    category = ('validation_failure' if task['state'] == 'validation_failed' or validation.get('passed') is False else
                'execution_failure' if task['state'] in ('preparation_failed', 'execution_failed') else
                'interrupted' if task['state'] == 'cancelled' else
                'task_succeeded' if task['state'] == 'task_succeeded' else 'in_progress')
    return {'category': category, 'validation_reason': validation.get('reason'),
            'tool_failures': failures, 'context_status': context_status, 'phase_seconds': durations,
            'bottleneck_observation': max(durations, key=durations.get) if durations else None,
            'scope': 'Observed state residence time, not causal attribution; unfinished phases excluded'}


def analyze_task(task, repo=None, *, registry=None, run_root=None):
    report = {'task_id': task['id'], 'agent_id': task['domain'], 'diagnosis': diagnose(task)}
    if registry is None:
        from rasbot.agents import AgentRegistry
        registry = AgentRegistry.builtins(repo)
    adapter = registry.adapters.get(task['domain'])
    analyze = getattr(adapter, 'analyze_evidence', None)
    if analyze:
        return analyze(task, report, run_root)
    return report
