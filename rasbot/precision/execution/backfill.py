"""Offline repair of pre-nonfinite ScatterAdd archives using independently pinned ATK workbooks."""
import hashlib
import io
import json
import tempfile
import zipfile
from pathlib import Path

from rasbot.core import _io_path
from rasbot.evolution.states import TERMINAL
from ..benchmark.observations import comparisons_for
from ..evaluation import verification
from . import archive, native_metrics, reports


def workbook_cases(folder, trial, job, expected, failures):
    receipt = json.loads((folder / f"receipt-{job}.json").read_bytes())
    index = receipt["output_index"]
    if (receipt["job_id"] != job or type(index) is not int or index < 0
            or receipt["status"] != "completed" or receipt.get("result_exit_code") not in (None, 0)):
        raise ValueError(f"作业回执不符：{job}")
    workspace = _io_path(Path(trial["evaluation_result"]["workspace"]))
    output = workspace / "02_atk_run" / "atk_output" / f"job-{index}" / "atk_output"
    books = list(output.glob("*/report/*.xlsx"))
    if len(books) != 1 or books[0].resolve() != books[0]:
        raise ValueError(f"无法唯一定位原始工作簿：{job}")
    log = books[0].parent.parent / "log" / "atk.log"
    if log.resolve() != log or archive.digest(log) != trial["evaluation_hashes"][f"log-{job}.txt"]:
        raise ValueError(f"工作簿对应的日志与作业不符：{job}")
    raw = books[0].read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError(f"原始工作簿指纹不符：{job}")
    cases = {}
    seen = set()
    with zipfile.ZipFile(io.BytesIO(raw)) as book:
        for case, detail in native_metrics.statistic_rows(book):
            if not case.isdecimal():
                continue
            if case in seen:
                raise ValueError(f"工作簿用例编号重复：{job}/{case}")
            seen.add(case)
            if (job, case) not in failures:
                continue
            archived = failures[job, case]
            readings = list(native_metrics.violations(detail))
            if not any(item["metric"] == "nonfinite_mismatch" for item in readings):
                continue
            # Do not explain away an unarchived numeric violation as just a NaN/Inf mismatch.
            if any(item["metric"] != "nonfinite_mismatch" and item not in archived for item in readings):
                raise ValueError(f"工作簿存在未归档的其他超阈指标：{job}/{case}")
            for item in readings:
                if item["metric"] == "nonfinite_mismatch" and item not in archived:
                    bucket = cases.setdefault(case, [])
                    if item not in bucket:
                        bucket.append(item)
    if not seen:
        raise ValueError(f"工作簿缺少可读取的精度明细：{job}")
    return cases


def backfill_nonfinite(store, task_id, workbook_hashes):
    """Pass job_id -> SHA-256 from the original queue, never a self-certified workspace hash."""
    task = store.get(task_id)
    if task["slug"] != reports.SLUG or task["state"] != "task_succeeded":
        raise ValueError("仅支持已成功交付的 ScatterAdd 任务")
    trial = dict(task_id=task_id, slug=task["slug"])
    trial["evaluation_result"] = verification.load_cell(store, trial, task)
    verification.verify_evidence(store, task, trial)
    if not workbook_hashes or not workbook_hashes.keys() <= set(trial["jobs"]):
        raise ValueError("缺少工作簿指纹或作业不属于该任务")
    samples, _, _ = comparisons_for("scatteradd", trial)
    failures = {(a["job"], str(case)): a["metrics"] for (case, _), group in samples.items()
                for a in group if not a["passed"]}
    folder = archive.evidence_directory(store, task_id)
    stamp = task["result"]["evidence_archive"]
    jobs = archive.nonfinite_evidence(trial) if "nonfinite_sha256" in trial else {}
    for job, expected in workbook_hashes.items():
        if job in jobs:
            if jobs[job]["workbook_sha256"] != expected:
                raise ValueError(f"与已补采的工作簿指纹不符：{job}")
            continue
        cases = workbook_cases(folder, trial, job, expected, failures)
        if cases:
            jobs[job] = dict(workbook_sha256=expected, cases=cases)
    if not jobs:
        return None
    data = dict(task_id=task_id, manifest_sha256=stamp["sha256"], jobs=jobs)
    raw = json.dumps(data, sort_keys=True).encode()
    sha = hashlib.sha256(raw).hexdigest()
    if sha == stamp.get("nonfinite_sha256"):
        return sha

    # Pin all references in one transaction. An unreferenced file is never used by scoring.
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT result,state FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row or row["state"] != task["state"] or json.loads(row["result"]) != task["result"]:
            raise ValueError("补采期间任务已变化")
        runs = db.execute("""SELECT id,body FROM evolution_runs WHERE EXISTS (
            SELECT 1 FROM json_each(body,'$.trials') WHERE json_extract(value,'$.task_id')=?)""",
                          (task_id,)).fetchall()
        for row in runs:
            run = json.loads(row["body"])
            if run["state"] not in TERMINAL:
                raise ValueError("任务正在参与演进，不能补采")
            for cell in run["trials"]:
                if cell.get("task_id") == task_id:
                    if (cell.get("evaluation_hashes") != trial["evaluation_hashes"]
                            or cell.get("nonfinite_sha256") != stamp.get("nonfinite_sha256")):
                        raise ValueError("历史试验与任务证据指纹不符")
                    cell["nonfinite_sha256"] = sha
            db.execute("UPDATE evolution_runs SET body=? WHERE id=?", (json.dumps(run, ensure_ascii=False), row["id"]))
        path = folder / f"nonfinite-{sha}.json"
        if not path.exists():
            with tempfile.TemporaryDirectory(dir=folder) as tmp:
                staged = Path(tmp) / path.name
                staged.write_bytes(raw)
                staged.rename(path)
        archive.nonfinite_evidence(dict(trial, nonfinite_sha256=sha))
        db.execute("UPDATE tasks SET result=json_set(result, '$.evidence_archive.nonfinite_sha256', ?) WHERE id=?",
                   (sha, task_id))
    return sha
