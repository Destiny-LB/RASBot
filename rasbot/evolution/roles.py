"""Role contracts for separate engine sessions in candidate development."""
import json


def goal_prompt(run, role):
    goal = run.get('evolution_goal', '')
    return (f'你是{role}。方向约束、方法开放。\n'
            '改进目标：' + json.dumps(goal or '根据诊断证据自主确定改进方向', ensure_ascii=False) + '\n'
            '围绕目标工作，不得换方向获取更好分数；必要配套改动须说明关系。'
            '目标不改变文件范围、保护资产及本地资源限制。证据不足须说明，不编造问题。\n')


