def summary(run):
    """Aggregate paired evaluation evidence without disclosing held-out operators."""
    decision = run.get("decision") or {}
    pairs = decision.get("pairs", [])
    if not pairs or not all("gain" in pair for pair in pairs):
        return None
    return dict(basis=decision.get("basis"), outcome=decision.get("state", run.get("state")),
                promotion_policy=decision.get("promotion_policy"), evaluator_id=run.get("evaluator_id"),
                mean_gain=sum(pair["gain"] for pair in pairs) / len(pairs),
                regression_count=sum(len(pair.get("lost", [])) for pair in pairs),
                cases_saved=sum(pair.get("cases_saved", 0) for pair in pairs),
                efficiency_win=decision.get("efficiency_win", False), reason=decision.get("reason"))
