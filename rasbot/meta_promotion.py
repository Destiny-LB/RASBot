import math

from .precision_bench import BASIS, POLICY


def paired_evidence_issue(run):
    decision = run.get('decision') or {}
    if decision.get('basis') != BASIS and decision.get('promotion_policy') != POLICY:
        return None
    if run.get('state') not in ('promoted', 'rejected') and not decision.get('pairs'):
        return None
    pairs = decision.get('pairs')
    if not isinstance(pairs, list) or not pairs:
        return '配对评价证据不完整：pairs'
    for index, pair in enumerate(pairs, 1):
        if not isinstance(pair, dict):
            return f'第 {index} 组配对评价证据不完整'
        gain = pair.get('gain')
        if type(gain) not in (float, int) or not math.isfinite(gain):
            return f'第 {index} 组配对评价证据不完整：gain'
        for field in ('lost', 'gained'):
            if not isinstance(pair.get(field), list):
                return f'第 {index} 组配对评价证据不完整：{field}'
        if type(pair.get('cases_saved')) is not int:
            return f'第 {index} 组配对评价证据不完整：cases_saved'
    if type(decision.get('efficiency_win')) is not bool:
        return '配对评价证据不完整：efficiency_win'
    return None


def summary(run):
    """Aggregate paired evaluation evidence without disclosing held-out operators."""
    decision = run.get("decision") or {}
    pairs = decision.get("pairs", [])
    if paired_evidence_issue(run) or not pairs or not all("gain" in pair for pair in pairs):
        return None
    return dict(basis=decision.get("basis"), outcome=decision.get("state", run.get("state")),
                promotion_policy=decision.get("promotion_policy"), evaluator_id=run.get("evaluator_id"),
                mean_gain=sum(pair["gain"] for pair in pairs) / len(pairs),
                regression_count=sum(len(pair.get("lost", [])) for pair in pairs),
                cases_saved=sum(pair.get("cases_saved", 0) for pair in pairs),
                efficiency_win=decision.get("efficiency_win", False), reason=decision.get("reason"))
