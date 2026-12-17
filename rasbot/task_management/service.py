"""Creation, version binding and idempotent task registration."""



def resolve_task(runtime, agent, slug, version):
    if agent.execution and (slug not in agent.catalog() or not agent.eligible(slug)):
        raise ValueError('Select a task from this Agent catalog')
    chosen = version or runtime.adopted(agent.id)
    body = runtime.store.versions.load(chosen)
    if body.get('agent_id') != agent.id:
        raise ValueError('Harness version belongs to a different Agent')
    return chosen, body


def create(runtime, domain, slug, version=None, *, request_id=None, **agent_options):
    agent = runtime.registry.get(domain)
    if hasattr(agent, 'create_task'):
        return agent.create_task(runtime, slug, version, request_id=request_id, **agent_options)
    if agent_options:
        raise ValueError('Agent does not provide a workflow')
    chosen, _ = runtime.resolve_task(agent, slug, version)
    return runtime.store.create(domain, slug, chosen, request_id=request_id)
