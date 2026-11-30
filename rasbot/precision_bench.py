"""Operator-independent paired benchmark for executed input domains and report fidelity."""
import json
from pathlib import Path
from .quality import signature

POLICY = "precision-suite"
BASIS = "paired_native_suite"


def operator_name(slug):
    return slug.split("-")[-1].removeprefix("aclnn")


def input_domain(inputs):
    """Group executed signatures by input order, dtype, rank and singleton dimensions."""
    if not isinstance(inputs, list) or not inputs or not all(isinstance(i, dict) for i in inputs):
        raise ValueError("缺少可解释的输入规格")
    profile = []
    for entry in inputs:
        shape = entry.get("shape")
        shape_class = [("unit" if n == 1 else "empty" if n == 0 else "other") for n in shape] if isinstance(shape, list) else None
        profile.append([entry.get("type"), entry.get("dtype"), shape_class])
    return json.dumps(profile, ensure_ascii=False, separators=(",", ":"))


def measure(op, trial):
    path = Path(trial["report_path"])
    verified_input = trial.get("verified_input")
    if not isinstance(verified_input, str) or not verified_input.strip():
        raise ValueError("缺少已核验的评分输入 verified_input")
    suite = Path(verified_input)
    rows = json.loads(suite.read_bytes())
    report = json.loads(path.read_bytes())
    flags = {int(i) for g in report["s3_analysis"]["failure_groups"] for i in g["case_ids"]}
    observed = {int(k): v for k,v in trial["comparisons"].items()}
    ids = {r["id"] for r in rows}
    if (not rows or len(rows) != len(ids) or ids != set(observed) or not flags <= ids
            or any(type(v) is not bool for v in observed.values())):
        raise ValueError("报告、用例和真机比较不能逐例对应")
    if report.get("verdict", {}).get("status") == "fault" and not flags:
        raise ValueError("故障报告缺少逐例归属")
    domains = set()
    specifications = set()
    failed_specs = set()
    for row in rows:
        if row.get("aclnn_name", "").removeprefix("aclnn") != op:
            raise ValueError("用例算子与任务不一致")
        domains.add(input_domain(row["inputs"]))
        spec = signature(row["inputs"])
        specifications.add(spec)
        if not observed[row["id"]]:
            failed_specs.add(spec)
    failed = {i for i in ids if not observed[i]}
    extra, missed = flags-failed, failed-flags
    # Jaccard credits agreement on actual alerts without rewarding abundant true negatives.
    agreement = 1 - len(extra | missed) / max(1, len(flags | failed))
    return dict(score=100*agreement, domains=sorted(domains), failed_specs=sorted(failed_specs),
                specifications=sorted(specifications), case_count=len(rows), false_alerts=sorted(extra),
                missed_alerts=sorted(missed), atk_failed=len(failed), agreement=agreement)


def decide(trials, slugs):
    decision = dict(promotion_policy=POLICY, basis=BASIS,
                    pairs=[], scope="precision")
    try:
        for slug in slugs[1:]:
            op = operator_name(slug)
            pair = {}
            limits = []
            for role in ("baseline", "candidate"):
                trial, = (t for t in trials if t["slug"] == slug and t["role"] == role)
                try:
                    pair[role] = measure(op, trial)
                    limit = trial.get("case_limit")
                    if type(limit) is not int or not 0 < pair[role]["case_count"] <= limit:
                        raise ValueError("套件缺少有效上限或超过冻结预算")
                    limits.append(limit)
                except (AttributeError, KeyError, TypeError, ValueError, OverflowError, FileNotFoundError, NotADirectoryError):
                    decision["evidence_failure"] = dict(slug=slug, role=role, task_id=trial.get("task_id"),
                                                        report=trial.get("report_path"))
                    raise
            base, candidate = pair["baseline"], pair["candidate"]
            if limits[0] != limits[1]:
                raise ValueError("两版测试预算不一致")
            decision["pairs"].append(dict(slug=slug, **pair, case_limit=limits[0],
                cases_saved=base["case_count"]-candidate["case_count"], baseline_score=base["score"],
                candidate_score=candidate["score"], gain=candidate["score"]-base["score"],
                gained=sorted(set(candidate["domains"])-set(base["domains"])),
                lost=sorted(set(base["domains"])-set(candidate["domains"])),
                retained_specs=set(base["specifications"]) <= set(candidate["specifications"]),
                retained_failures=set(base["failed_specs"]) <= set(candidate["failed_specs"])))
        if not decision["pairs"]:
            raise ValueError("缺少配对评测")
        pairs = decision["pairs"]
        preserved = all(not p["lost"] and p["retained_specs"] and p["retained_failures"]
                        and p["gain"] >= 0 for p in pairs)
        quality_win = preserved and any(p["gain"] > 0 or p["gained"] for p in pairs)
        efficiency_win = (preserved and not quality_win and all(p["cases_saved"] >= 0 for p in pairs)
                          and any(p["cases_saved"] > 0 for p in pairs))
        passed = quality_win or efficiency_win
        reason = ("报告一致性或输入域覆盖改善" if quality_win else
                  "保持观测指标并减少用例" if efficiency_win else "未满足逐任务保留和改善条件")
        decision.update(mean_gains=[sum(p["gain"] for p in pairs)/len(pairs)], efficiency_win=efficiency_win,
                        state="promoted" if passed else "rejected", reason=reason)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, FileNotFoundError, NotADirectoryError, ZeroDivisionError) as exc:
        decision.update(state="inconclusive", reason=str(exc))
    return decision
