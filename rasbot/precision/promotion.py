"""Precision policy for adopting a candidate from its paired scorecard."""

POLICY = "precision-suite"
BASIS = "paired_native_suite"


def decide(scorecard):
    pairs = scorecard["pairs"]
    decision = dict(promotion_policy=POLICY, basis=BASIS, pairs=pairs, scope="precision")
    if "error" in scorecard:
        return dict(decision, state="inconclusive", reason=scorecard["error"],
                    evidence_failure=scorecard["evidence_failure"])
    preserved = all(not p["lost"] and p["retained_specs"] and p["retained_failures"]
                    and p["gain"] >= 0 for p in pairs)
    quality_win = preserved and any(p["gain"] > 0 or p["gained"] for p in pairs)
    efficiency_win = (preserved and not quality_win and all(p["cases_saved"] >= 0 for p in pairs)
                      and any(p["cases_saved"] > 0 for p in pairs))
    passed = quality_win or efficiency_win
    reason = ("报告一致性或输入域覆盖改善" if quality_win else
              "保持观测指标并减少用例" if efficiency_win else "未满足逐任务保留和改善条件")
    decision.update(efficiency_win=efficiency_win,
                    state="promoted" if passed else "rejected", reason=reason)
    return decision
