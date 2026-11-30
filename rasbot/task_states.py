"""Translate platform task records to their shared public API states."""

TASK_STATES = {
    'queued': 'pending',
    'preparing': 'pending',
    'prepared': 'pending',
    'panel_ready': 'pending',
    'engine_starting': 'running',
    'engine_running': 'running',
    'waiting_permission': 'running',
    'engine_unknown': 'running',
    'validating': 'running',
    'stopping': 'cancelling',
    'task_succeeded': 'succeeded',
    'preparation_failed': 'failed',
    'execution_failed': 'failed',
    'validation_failed': 'failed',
    'cancelled': 'cancelled',
}


def public_task_state(state):
    try:
        return TASK_STATES[state]
    except KeyError:
        raise ValueError(f'Unregistered task state: {state!r}') from None


def public_task_record(task):
    record = dict(task, state=public_task_state(task['state']))
    for key in ('events', 'transitions'):
        if key in task:
            record[key] = [
                dict(event, kind='state.' + public_task_state(event['kind'][6:]))
                if event['kind'].startswith('state.') else event for event in task[key]
            ]
    return record


def public_trial(trial):
    record = trial.copy()
    if trial.get('terminal_state'):
        record['terminal_state'] = public_task_state(trial['terminal_state'])
    if trial.get('trajectory'):
        record['trajectory'] = public_task_record(trial['trajectory'])
    return record


def public_run(run):
    return dict(run, trials=[public_trial(t) for t in run['trials']],
                evidence=[public_task_record(t) for t in run['evidence']])
