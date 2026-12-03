"""Operator-independent paired benchmark for executed input domains and report fidelity."""
import json
from pathlib import Path
from ..quality import signature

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


def score_pairs(trials, evaluation_slugs):
    """Measure independent scenarios and retain the source of any evidence failure."""
    pairs = []
    failure = {}
    try:
        for slug in evaluation_slugs:
            op = operator_name(slug)
            pair = {}
            for role in ("baseline", "candidate"):
                failure = dict(slug=slug, role=role)
                trial, = (t for t in trials if t["slug"] == slug and t["role"] == role)
                failure.update(task_id=trial.get("task_id"), report=trial.get("report_path"))
                pair[role] = measure(op, trial)
            base, candidate = pair["baseline"], pair["candidate"]
            pairs.append(dict(slug=slug, **pair,
                cases_saved=base["case_count"]-candidate["case_count"], baseline_score=base["score"],
                candidate_score=candidate["score"], gain=candidate["score"]-base["score"],
                gained=sorted(set(candidate["domains"])-set(base["domains"])),
                lost=sorted(set(base["domains"])-set(candidate["domains"])),
                retained_specs=set(base["specifications"]) <= set(candidate["specifications"]),
                retained_failures=set(base["failed_specs"]) <= set(candidate["failed_specs"])))
        if not pairs:
            raise ValueError("缺少配对评测")
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, FileNotFoundError, NotADirectoryError) as exc:
        return dict(pairs=pairs, error=str(exc), evidence_failure=failure)
    return dict(pairs=pairs)
