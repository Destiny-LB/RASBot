"""Authoritative ATK queue discovery, submission-time suite checks, and log/xlsx summary."""
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sys
import xml.etree.ElementTree as ET
import zipfile


RECEIPT_FIELDS = (
    "job_id", "status", "device_id", "started_at", "submitted_at", "finished_at",
    "cancel_reason", "result_reason", "test_suite_json", "workspace",
    "output_index", "result_exit_code", "focused",
)


def _io_path(path):
    if os.name != "nt":
        return path
    name = os.path.abspath(path)
    if name.startswith("\\\\?\\"):
        return Path(name)
    if name.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + name[2:])
    return Path("\\\\?\\" + name)


def input_key(row):
    """Input specification independent of job-local IDs and generation annotations."""
    return json.dumps([row.get("aclnn_name"), row.get("inputs")], sort_keys=True, separators=(",", ":"))


def _safe_relative(suite):
    if not isinstance(suite, str) or not suite:
        return None
    relative = PurePosixPath(suite)
    if (relative.is_absolute() or relative.as_posix() != suite or ".." in relative.parts
            or not relative.parts or any(ord(c) < 32 for c in suite) or "\\" in suite or ":" in suite):
        return None
    return relative


def read_suite_at_submission(workspace, relative, submitted, job_id=None):
    """Verify the digest in the receipt path. Legacy jobs only have timestamps."""
    if not isinstance(submitted, str) or not submitted.strip():
        return None, "回执缺少提交时间 submitted_at"
    try:
        cutoff = datetime.fromisoformat(submitted.replace("Z", "+00:00")).timestamp()
    except (ValueError, OverflowError):
        return None, "回执提交时间格式无效"
    relative = _safe_relative(str(relative))
    if relative is None:
        return None, "提交的用例路径无效"
    parts = relative.parts
    snapshot = parts[:3] == ("02_atk_run", "atk_input", ".rasbot-submissions")
    if snapshot and (len(parts) != 6 or parts[3] != job_id or not re.fullmatch("[0-9a-f]{64}", parts[4])):
        return None, "提交的用例快照与作业回执不符"
    workspace = Path(workspace).resolve()
    path = workspace / relative
    try:
        if not path.is_relative_to(workspace) or path.resolve(strict=True) != path:
            return None, "提交的用例路径无效"
        io_target = _io_path(path)
        with io_target.open("rb") as stream:
            before = os.fstat(stream.fileno())
            if not snapshot and max(before.st_ctime, before.st_mtime) >= cutoff:
                return None, "用例文件在作业提交后已被修改，无法核实提交时的用例"
            raw = stream.read()
            after = os.fstat(stream.fileno())
            if (not os.path.samestat(after, io_target.stat())
                    or before.st_ctime_ns != after.st_ctime_ns
                    or before.st_mtime_ns != after.st_mtime_ns
                    or before.st_size != after.st_size):
                return None, "用例文件在读取期间发生变化"
            if snapshot and hashlib.sha256(raw).hexdigest() != parts[4]:
                return None, "提交的用例快照 SHA-256 校验失败"
            return raw, None
    except (FileNotFoundError, NotADirectoryError, OSError, ValueError, OverflowError) as exc:
        return None, f"提交的用例无法读取：{exc}"


def read_at_submission(workspace, relative, submitted, job_id=None):
    """Return the verified bytes or an empty result for unverifiable submissions."""
    raw, _ = read_suite_at_submission(workspace, relative, submitted, job_id)
    return raw or b""


def _workspace_owned(ws, expected_workspace, local_workspace):
    if expected_workspace:
        try:
            return ws == Path(expected_workspace).resolve()
        except OSError:
            return False
    if local_workspace:
        origin_path = ws / ".workspace_origin.json"
        try:
            if origin_path.resolve(strict=True) == origin_path and origin_path.is_relative_to(ws):
                origin = json.loads(_io_path(origin_path).read_bytes())
                return isinstance(origin, dict) and origin.get("workspace_root") == local_workspace
        except (OSError, ValueError, UnicodeError):
            return False
    return False


def discover_workspace_receipts(queue_dir, *, expected_workspace="", local_workspace=""):
    """Scan .atk_queue for every receipt belonging to this task's remote workspace."""
    root = Path(queue_dir)
    jobs = {}
    for state in ("jobs", "running", "completed", "failed"):
        folder = root / state
        if not folder.is_dir():
            continue
        for path in sorted(folder.iterdir()):
            if path.suffix != ".json":
                continue
            try:
                receipt = json.loads(_io_path(path).read_bytes())
            except (FileNotFoundError, OSError, ValueError, UnicodeError):
                continue
            if not isinstance(receipt, dict):
                continue
            raw_ws = receipt.get("workspace")
            if not isinstance(raw_ws, str) or not raw_ws:
                continue
            try:
                ws = Path(raw_ws).resolve(strict=True)
            except OSError:
                continue
            if not _workspace_owned(ws, expected_workspace, local_workspace):
                continue
            job = receipt.get("job_id")
            if not isinstance(job, str) or job != path.stem:
                raise ValueError("ATK receipt filename and job ID differ")
            entry = {k: receipt[k] for k in RECEIPT_FIELDS if k in receipt}
            jobs[job] = entry
    return [jobs[key] for key in sorted(jobs)]


def parse_atk_log(log, ids, *, error_label="execution_error"):
    """Parse per-case ATK outcomes, with optional explicit timeout/execution/opp-failure detection."""
    observed = dict.fromkeys(ids, "missing")
    zero_verdicts = set()
    for block in re.split(r"(?=\|\s*id_\d+\s*\|)", log)[1:]:
        identity = int(re.match(r"\|\s*id_(\d+)", block)[1])
        if identity not in observed:
            continue
        table = block.split("\n[", 1)[0]
        verdicts = re.findall(
            r"^\|\s*(?:gpu|cpu)_[^|]+\|[^\n]+\|\s*(True|False)\s*\|\s*$", table, re.M
        )
        if observed[identity] != "missing" or len(verdicts) != 1:
            if observed[identity] == "missing" and len(verdicts) == 0:
                zero_verdicts.add(identity)
            else:
                zero_verdicts.discard(identity)
            observed[identity] = "ambiguous"
        else:
            observed[identity] = verdicts[0] == "True"
    if error_label is not None:
        error_cases = set(map(int, re.findall(
            r"(?im)^case\s+id_(\d+)\s*:\s*(?:timeout|execution_error)\s*$", log
        )))
        error_cases.update(map(int, re.findall(
            r"(?im)\bcase\s+(\d+)\s+run\s+opp\s+failed\b", log
        )))
        for identity in error_cases:
            if observed.get(identity) == "missing" or identity in zero_verdicts:
                observed[identity] = error_label
    return observed


def _parse_xlsx_case_statuses(output_dir, ws):
    """Read ATK's per-case xlsx report for invalid (NaN/Inf) and failed/timeout execution markers."""
    invalid = set()
    failed = set()
    try:
        candidates = sorted(p for p in output_dir.rglob("*.xlsx") if p.is_file() and p.resolve().is_relative_to(ws))
    except OSError:
        return invalid, failed
    for path in candidates:
        try:
            with zipfile.ZipFile(_io_path(path)) as archive:
                names = archive.namelist()
                sheet = next((n for n in names if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")), None)
                if not sheet:
                    continue
                shared = []
                if "xl/sharedStrings.xml" in names:
                    sroot = ET.fromstring(archive.read("xl/sharedStrings.xml"))
                    sns = {"s": sroot.tag.split("}")[0].strip("{")}
                    for si in sroot.findall("s:si", sns):
                        shared.append("".join(si.itertext()))
                root = ET.fromstring(archive.read(sheet))
                ns = {"s": root.tag.split("}")[0].strip("{")}
                rows = root.findall(".//s:sheetData/s:row", ns)
                if not rows:
                    continue
                id_col = detail_col = run_col = None
                for idx, row in enumerate(rows):
                    cells = {}
                    for cell in row.findall("s:c", ns):
                        ref = "".join(ch for ch in cell.attrib.get("r", "") if ch.isalpha())
                        ctype = cell.attrib.get("t")
                        if ctype == "s":
                            val_el = cell.find("s:v", ns)
                            text = shared[int(val_el.text)] if val_el is not None and val_el.text else ""
                        elif ctype == "inlineStr":
                            text = "".join(cell.itertext())
                        else:
                            val_el = cell.find("s:v", ns)
                            text = val_el.text if val_el is not None and val_el.text else ""
                        cells[ref] = text
                    if idx == 0:
                        by_name = {v.strip(): k for k, v in cells.items()}
                        id_col = by_name.get("编号")
                        detail_col = by_name.get("精度详情")
                        run_col = by_name.get("运行结果")
                        if not id_col or (not detail_col and not run_col):
                            break
                        continue
                    raw_id = cells.get(id_col, "").strip()
                    if not raw_id.isdecimal():
                        continue
                    case_id = int(raw_id)
                    if run_col and cells.get(run_col, "").strip().upper() in ("FAILED", "TIMEOUT", "ERROR"):
                        failed.add(case_id)
                    if detail_col and "this test case is invalid" in cells.get(detail_col, "").lower():
                        invalid.add(case_id)
        except (OSError, zipfile.BadZipFile, ET.ParseError, ValueError, KeyError, IndexError):
            continue
    return invalid, failed


def _job_rows(spec, *, expected_workspace="", local_workspace=""):
    job_id = spec.get("job_id") or ""
    exit_code = spec.get("result_exit_code")
    if spec.get("status") != "failed" and exit_code is not None and exit_code != 0:
        return None, f"作业 {job_id} 退出码异常（{exit_code}）"
    raw_ws = spec.get("workspace")
    relative = _safe_relative(spec.get("test_suite_json"))
    output_index = spec.get("output_index")
    if not isinstance(raw_ws, str) or not raw_ws or relative is None or type(output_index) is not int or output_index < 0:
        return None, f"作业 {job_id} 回执缺少工作区、用例路径或输出序号"
    try:
        ws = Path(raw_ws).resolve(strict=True)
        if not ws.is_dir():
            return None, f"作业 {job_id} 远端工作区不存在"
    except OSError as exc:
        return None, f"作业 {job_id} 远端工作区无法访问：{exc}"
    if not _workspace_owned(ws, expected_workspace, local_workspace):
        return None, f"作业 {job_id} 的远端工作区不属于当前任务"
    raw_suite, err = read_suite_at_submission(ws, relative, spec.get("submitted_at"), job_id)
    if err:
        return None, f"作业 {job_id} {err}"
    try:
        rows = json.loads(raw_suite)
    except (ValueError, UnicodeError) as exc:
        return None, f"作业 {job_id} 提交的用例无法解析：{exc}"
    if not isinstance(rows, list) or not rows:
        return None, f"作业 {job_id} 提交的用例集为空"
    ids = []
    for row in rows:
        if not isinstance(row, dict) or type(row.get("id")) is not int:
            return None, f"作业 {job_id} 提交的用例缺少整数 id"
        ids.append(row["id"])
    if len(set(ids)) != len(ids):
        return None, f"作业 {job_id} 提交的用例存在重复 id"
    return rows, None


def _read_job(spec, *, expected_workspace="", local_workspace=""):
    rows, error = _job_rows(spec, expected_workspace=expected_workspace, local_workspace=local_workspace)
    if error:
        return None, error
    job_id = spec["job_id"]
    ws = Path(spec["workspace"]).resolve()
    output_index = spec["output_index"]
    ids = [row["id"] for row in rows]
    output_dir = ws / "02_atk_run/atk_output" / f"job-{output_index}"
    try:
        content, invalid_ids, failed_ids = read_output(output_dir, ws)
    except OSError as exc:
        return None, f"作业 {job_id} 的 atk.log 无法读取：{exc}"
    if not content:
        return None, f"作业 {job_id} 缺少 atk.log"
    parsed = comparisons(content, ids, invalid_ids, failed_ids)
    return {(row["id"], input_key(row)): parsed[row["id"]] for row in rows}, None


def read_output(output_dir, ws):
    if not output_dir.is_dir() or not output_dir.resolve(strict=True).is_relative_to(ws):
        return b"", set(), set()
    logs = sorted(p for p in output_dir.rglob("atk.log") if p.is_file() and p.resolve().is_relative_to(ws))
    content = b"\n".join(_io_path(p).read_bytes() for p in logs)
    return content, *_parse_xlsx_case_statuses(output_dir, ws)


def comparisons(content, ids, invalid_ids=(), failed_ids=()):
    parsed = parse_atk_log(content.decode("utf-8", errors="replace"), ids)
    for case_id in failed_ids:
        if type(parsed.get(case_id)) is not bool:
            parsed[case_id] = "execution_error"
    for case_id in invalid_ids:
        if parsed.get(case_id) is True:
            parsed[case_id] = "accuracy_unavailable"
    return parsed


def summarize_jobs(specs, *, expected_workspace="", local_workspace=""):
    """Keep valid comparisons even if another attempt failed or disagreed."""
    ordered = sorted(
        specs,
        key=lambda item: (
            str(item.get("finished_at") or ""),
            str(item.get("submitted_at") or ""),
            str(item.get("job_id") or ""),
        ),
    )
    cases = {}
    non_deterministic = set()
    jobs = []
    job_errors = []
    for spec in ordered:
        job_id = str(spec.get("job_id") or "")
        observed, error = _read_job(
            spec,
            expected_workspace=expected_workspace,
            local_workspace=local_workspace,
        )
        if error:
            job_errors.append(error)
            continue
        jobs.append(job_id)
        for key, outcome in observed.items():
            current = cases.get(key)
            if type(outcome) is bool:
                if type(current) is bool and current != outcome:
                    non_deterministic.add(key)
                    cases[key] = False
                elif key not in non_deterministic:
                    cases[key] = outcome
            elif outcome == "accuracy_unavailable":
                if type(current) is not bool:
                    cases[key] = "accuracy_unavailable"
            elif current is None or (current == "missing" and outcome in ("execution_error", "ambiguous")):
                cases[key] = outcome

    total_cases = len(cases)
    accuracy_pass = sum(v is True for v in cases.values())
    accuracy_false = sum(v is False for v in cases.values())
    accuracy_unavailable = sum(v == "accuracy_unavailable" for v in cases.values())
    execution_success = accuracy_pass + accuracy_false + accuracy_unavailable
    execution_error = sum(v == "execution_error" for v in cases.values())
    missing_log = sum(v == "missing" for v in cases.values())
    ambiguous = sum(v == "ambiguous" for v in cases.values())
    comparison_count = accuracy_pass + accuracy_false
    all_compared = (
        not job_errors
        and total_cases > 0
        and execution_success == total_cases
        and execution_error == 0
        and missing_log == 0
        and ambiguous == 0
        and comparison_count > 0
    )
    return {
        "status": "verified",
        "jobs": jobs,
        "job_errors": job_errors,
        "total_cases": total_cases,
        "execution_success": execution_success,
        "accuracy_pass": accuracy_pass,
        "accuracy_false": accuracy_false,
        "accuracy_unavailable": accuracy_unavailable,
        "execution_error": execution_error,
        "missing_log": missing_log,
        "ambiguous": ambiguous,
        "non_deterministic": len(non_deterministic),
        "comparison_count": comparison_count,
        "all_cases_compared": all_compared,
    }


def inspect_workspace(queue_dir, *, expected_workspace="", local_workspace=""):
    binding = dict(expected_workspace=expected_workspace, local_workspace=local_workspace)
    receipts = discover_workspace_receipts(queue_dir, **binding)
    finished = [r for r in receipts if r.get("status") in ("completed", "failed")]
    return dict(status="verified", discovery="workspace", receipts=receipts,
                summary=summarize_jobs(finished, **binding) if finished else None)


if __name__ == "__main__" and len(sys.argv) > 1:
    if len(sys.argv) == 4 and sys.argv[1] == "output":
        ws = Path(sys.argv[2]).resolve()
        output = ws / "02_atk_run/atk_output" / f"job-{int(sys.argv[3])}"
        content, invalid, failed = read_output(output, ws)
        header = json.dumps(dict(invalid=sorted(invalid), failed=sorted(failed)))
        sys.stdout.buffer.write(header.encode() + b"\n" + content)
    elif len(sys.argv) in (4, 5):
        raw = read_at_submission(*sys.argv[1:])
        if raw:
            sys.stdout.buffer.write(raw)
    else:
        payload = json.loads(sys.argv[1])
        if isinstance(payload, dict) and payload.get("mode") == "workspace":
            result = inspect_workspace(
                Path(".atk_queue"),
                expected_workspace=payload.get("expected_workspace") or "",
                local_workspace=payload.get("local_workspace") or "",
            )
        elif isinstance(payload, dict):
            result = summarize_jobs(
                payload.get("specs") or [],
                expected_workspace=payload.get("expected_workspace") or "",
                local_workspace=payload.get("local_workspace") or "",
            )
        else:
            result = summarize_jobs(payload)
        print(json.dumps(result, ensure_ascii=False))
