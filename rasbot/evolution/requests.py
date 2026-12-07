"""Track uncertain prompt submissions without replaying them."""
import uuid


def submit(evo, run, prompt):
    text = prompt + '\n[RASBot request ' + uuid.uuid4().hex + ']'
    run['state'] = 'development_unknown'
    run['pending_prompt'] = text
    run['pending_session_id'] = run['session_id']
    evo.save(run)
    evo.engine.client.send_prompt(run['session_id'], text)


def confirmed(evo, run):
    if run.get('pending_session_id') != run.get('session_id') or not run.get('pending_prompt'):
        return False
    status = evo.engine.client.prompt_status(run['session_id'], run['pending_prompt'])
    return status in ('running', 'succeeded', 'failed', 'interrupted')
