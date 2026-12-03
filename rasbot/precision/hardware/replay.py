"""Replay one observed mismatch with the frozen task runner and original case ID."""

import hashlib
import json
import shlex
from pathlib import PurePosixPath

from .atk_queue import QUEUE_PATH, verify


def replay(queue, folder, task_id, remote, slug, receipt, case_id, expected_case=None):
    job = "rasbot-replay-" + task_id
    result = dict(job=job, original_job=receipt["job_id"], case_id=case_id,
                  status="unverified", root_cause_confirmed=False)
    folder.mkdir(exist_ok=True)
    quote = shlex.quote
    try:
        suite_path = PurePosixPath(receipt["test_suite_json"])
        if suite_path.is_absolute() or ".." in suite_path.parts or not suite_path.parts:
            raise ValueError("Unexpected source suite path")
        source = receipt["workspace"] + "/" + str(suite_path)
        rows = json.loads(queue.execute("cat " + quote(source)))
        selected = [row for row in rows if row.get("id") == case_id]
        if len(selected) != 1:
            raise ValueError("Original case is missing or ambiguous")
        if expected_case is not None and selected[0] != expected_case:
            raise ValueError("Replay source differs from verified input")
        raw = json.dumps(selected, ensure_ascii=False).encode()
        (folder / "case.json").write_bytes(raw)
        result["suite_sha256"] = hashlib.sha256(raw).hexdigest()
        workspace = queue.cfg["root"].rstrip("/") + "/.runs/" + job
        stage = workspace + "/02_atk_run"
        suite = stage + "/atk_input/test_suite.atk.json"
        trusted = remote + "/tasks/" + slug + "/02_atk_run"
        original = receipt["workspace"] + "/02_atk_run"
        # A new queue job executes the exact case specification against the frozen reference runner.
        result["runner_matches"] = queue.execute(
            "if diff -qr --exclude=__pycache__ " + quote(original + "/atk_runnable") + " " +
            quote(trusted + "/atk_runnable") + " >/dev/null; then echo yes; else echo no; fi"
        ).strip() == b"yes"
        cli = QUEUE_PATH + " ATK_QUEUE_CONFIG=$PWD/atk_queue/atk_queue.toml atk-queue "
        # mkdir is the submission reservation. An uncertain submit never triggers a duplicate.
        queue.execute("if test -d " + quote(workspace) + "; then true; else mkdir " + quote(workspace) + " && mkdir -p " + quote(stage + "/atk_input") +
                      " && cp -r " + quote(trusted + "/atk_runnable") + " " +
                      quote(trusted + "/atk_run_config.json") + " " + quote(stage) +
                      " && cat > " + quote(suite) + " && " + cli + "submit --queue-dir .atk_queue " +
                      quote(workspace) + " " + quote(suite) + " --server " + quote(receipt["server"]) +
                      " --retries 0 --job-id " + quote(job) + "; fi", raw)
        queue.execute(cli + "wait --queue-dir .atk_queue " + quote(job), timeout=900)
        fresh = json.loads(queue.execute("cat " + quote(".atk_queue/completed/" + job + ".json")))
        (folder / "receipt.json").write_text(json.dumps(fresh), encoding="utf8")
        if (fresh["workspace"] != workspace or fresh["job_id"] != job or fresh["status"] != "completed"
                or fresh["result_exit_code"] != 0 or fresh["test_suite_json"] != "02_atk_run/atk_input/test_suite.atk.json"
                or any(fresh[k] != receipt[k] for k in ("image", "server", "benchmark_mode"))
                or queue.execute("sha256sum " + quote(suite)).decode().split()[0] != result["suite_sha256"]):
            raise ValueError("Replay evidence does not match request")
        output = stage + "/atk_output/job-" + str(int(fresh["output_index"]))
        log = queue.execute("find -L " + quote(output) + " -name atk.log -exec cat {} +")
        (folder / "atk.log").write_bytes(log)
        compared = verify(log.decode(errors="replace"), [case_id])
        result.update(started_at=fresh.get("started_at"), finished_at=fresh.get("finished_at"),
                      status="not_reproduced" if compared[case_id] else "reproduced_with_reference_runner",
                      device=fresh.get("device_id"), original_device=receipt.get("device_id"))
    except (ValueError, KeyError, OSError, RuntimeError, EOFError) as exc:
        result["reason"] = str(exc)
    (folder / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8")
    return result
