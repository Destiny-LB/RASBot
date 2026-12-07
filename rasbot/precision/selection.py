"""Precision task choices for the evolution form and start request."""
from secrets import choice
from rasbot.evolution.selection import default_choices


def pool(runtime, agent):
    return agent.catalog()


def start_pool(runtime, available):
    from .benchmark.catalog import independent_pool, load
    return independent_pool(load(runtime.store), available)


def sample_independent(options, sources, source_ids):
    excluded = {c['slug'] for c in sources if c['id'] in source_ids}
    eligible = [s for s in options if s not in excluded]
    return [choice(eligible)] if eligible else []


def recommend(agent, pool, runtime, requested=None):
    result = default_choices(agent, pool, runtime, requested)
    from .benchmark.catalog import independent_pool, load
    try:
        data = load(runtime.store)
        result['benchmark_ready'] = True
        result['benchmark_fixed'] = data['fixed']
        result['pool'] = independent_pool(data, pool)
        if requested is None or 'slugs' not in requested:
            result['slugs'] = sample_independent(result['pool'], result['source_choices'], result['source_ids'])
        result['ready'] = bool(result['source_ids'] and result['slugs'])
        result['reason'] = '评测运行两个固定基础任务及所选 1～2 个独立算子；独立算子排除固定算子和所选历史任务涉及的算子'
    except ValueError as error:
        result.update(pool=[], slugs=[], ready=False, benchmark_ready=False, reason=str(error))
    return result
