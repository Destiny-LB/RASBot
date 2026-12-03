"""Precision task choices shown before an evolution task starts."""


def pool(runtime, agent):
    return agent.catalog()


def recommend(agent, pool):
    return dict(
        agent_id=agent.id, agent_name=agent.name, goal=agent.evolution_goal,
        task_titles={slug: agent.title(slug) for slug in pool},
        source_ids=[], slugs=[], source_choices=[], pool=pool, ready=False,
        reason='请选择诊断算子和评测任务' if pool else '未找到算子任务，请检查任务目录',
        alternative_count=0, policy='full-cycle',
    )
