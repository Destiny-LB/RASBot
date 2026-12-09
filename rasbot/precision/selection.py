"""Precision task choices for the evolution form and start request."""
from secrets import choice
from rasbot.evolution.selection import default_choices


def pool(runtime, agent):
    return agent.catalog()


def eligible_after_diagnosis(options, sources, source_ids):
    excluded = {s for c in sources if c['id'] in source_ids for s in c.get('independent_exclusions', [c['slug']])}
    return [s for s in options if s not in excluded]


def recommend(agent, pool, runtime, requested=None):
    result = default_choices(agent, pool, runtime, requested)
    from .benchmark.catalog import FIXED_TASKS, independent_pool, operator_key
    try:
        result['benchmark_ready'] = True
        result['benchmark_fixed'] = [task['slug'] for task in FIXED_TASKS]
        result['pool'] = independent_pool(pool, runtime.repo)
        for source in result['source_choices']:
            source['independent_exclusions'] = [s for s in result['pool'] if operator_key(s) == operator_key(source['slug'])]
        eligible = eligible_after_diagnosis(result['pool'], result['source_choices'], result['source_ids'])
        if requested is None or 'slugs' not in requested:
            result['slugs'] = [choice(eligible)] if eligible else []
        result['ready'] = bool(result['source_ids'] and 1 <= len(result['slugs']) <= 2 and
                               set(result['slugs']).issubset(eligible))
        result['reason'] = '每轮评测包含两个固定验证算子和 1～2 个独立验证算子。选择独立验证算子时，排除固定验证算子及所选历史任务涉及的算子。'
        if not result['pool']:
            result.update(benchmark_ready=False, reason='当前仓库没有与独立题评分规则匹配的可用算子')
    except ValueError as error:
        result.update(pool=[], slugs=[], ready=False, benchmark_ready=False, reason=str(error))
    return result
