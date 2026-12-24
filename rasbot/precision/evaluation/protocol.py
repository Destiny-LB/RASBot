"""Freeze precision experiment inputs and evaluate evidence from shared execution."""

import hashlib
import json
import time
from pathlib import Path
from rasbot.core import now
from rasbot.evolution import evaluation
from .. import decision
from ..hardware.atk_queue import hardware_ready
from ..benchmark import scoring
from . import review, verification
from ..selection import pool, recommend

from ..execution.inputs import PrecisionExecutionInputs
from ..execution.workflow import execution_result


def freeze_trial_inputs(repo, root, slug):
    from rasbot.core import _io_path
    from ..execution.driver import copy_fixed_files
    folder = root / "fixed" / slug
    folder.mkdir(parents=True)
    folder = _io_path(folder)
    copy_fixed_files(repo, folder, slug, include_defaults=False)
    manifest = folder.parent / (slug + ".json")
    files = {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in sorted(folder.rglob("*")) if p.is_file()}
    manifest.write_text(json.dumps(files, sort_keys=True), encoding="utf8")
    return root / "fixed" / manifest.name


def enqueue(evo, run):
    from rasbot.evolution.evaluation import launch_trial

    if not hardware_ready(evo.runtime.store):
        return run

    def inputs_for(slug, request_id):
        return PrecisionExecutionInputs(
            fixed_inputs=str(Path(run["root"]) / "fixed" / slug),
            remote_workspace_suffix=f".runs/rasbot-{request_id}",
        )

    # A queued workflow must never be visible before its owner can cancel it.
    pending = dict(run, state="native_cell", trials=list(run["trials"]), timeline=list(run["timeline"]))
    with evo.runtime.store.connect() as db:
        trial = launch_trial(evo, pending, inputs_for, db=db)
        evo.save(pending, "Native " + trial["role"] + " task started: " + trial["slug"], db=db)
    run.update(pending)
    return run


def cancel_review(client, run):
    return review.cancel(client, run)


def advance(evo, run):
    if run["state"] == "native_review":
        return review.advance(evo, run, finish)
    if any("verification_error" in t for t in run["trials"]):
        return finish(evo, run)
    trial = run["trials"][-1]
    execution = execution_result(evo.store, trial["task_id"])
    if execution is None:
        return finish(evo, run, trial, "找不到试验对应的精度工作流")
    if not execution.finished:
        return run
    task = execution.task
    if not task:
        return finish(evo, run, trial, execution.reason or "精度工作流未完成")
    intervention = verification.intervention_reason(task)
    if intervention:
        if trial.get("evaluation", {}).get("state") == "running":
            trial["evaluation"].update(state="cancelled", finished=now())
        return finish(evo, run, trial, intervention)
    if task["version"] != run[trial["role"]]:
        return finish(evo, run, trial, "实际执行版本与冻结版本不符")
    if run["state"] != "native_evaluation":
        trial["terminal_state"] = task["state"]
        trial["evaluation"] = dict(id="evaluation-" + trial["task_id"], started=now(), state="running")
        run["state"] = "native_evaluation"
        return evo.save(run, "Precision evaluation started after execution completed")
    if trial["evaluation"]["state"] == "completed":
        return enqueue(evo, run)
    started = time.monotonic()
    try:
        result = verification.load_cell(evo.store, trial, task)
        trial["evaluation_result"] = result
        verification.verify_cell(evo, run, trial)
        collect_cell(trial, dict(task, result={**task["result"], **result}))
        trial["evaluation"].update(state="completed", finished=now(), seconds=round(time.monotonic()-started, 3))
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, FileNotFoundError, NotADirectoryError) as exc:
        return finish(evo, run, trial, exc)
    except OSError as exc:
        event = evaluation.read_retry_event(run, exc)
        if event:
            return evo.save(run, event)
        return finish(evo, run, trial, exc)
    if len(run["trials"]) < 2 * len(run["slugs"]):
        if not hardware_ready(evo.runtime.store):
            return evo.save(run, "证据核验完成，等待恢复精度测试环境连接")
        return enqueue(evo, run)
    for cell in run["trials"]:
        cell.pop("review", None)
    run["state"] = "native_review"
    return evo.save(run, "全部配对任务完成，开始独立盲评")


def score(run):
    return scoring.evaluate(run['trials'], run['benchmark'])


def finish(evo, run, trial=None, error=None):
    if trial is not None:
        trial['verification_error'] = str(error)
        if trial.get("evaluation", {}).get("state") == "running":
            trial["evaluation"].update(state="failed", finished=now())

    def decide(card):
        limit = run.get('policy', {}).get('max_q_drop', decision.DEFAULT_MAX_Q_DROP)
        return decision.decide(card, max_drop=limit)

    return evaluation.finish(evo, run, verify=verification.verify_cell, score=score, decide=decide)


def collect_cell(trial, task):
    from rasbot.evolution.runner import trajectory

    trial.update(
        terminal_state=task["state"],
        task_timing=task["result"].get("task_timing") or {},
        observed_job_ids=task["result"].get("jobs", []),
        trajectory=trajectory(task),
    )


# Protocol owned by the Precision adapter. The controller supplies a frozen
# experiment and consumes the resulting tasks and independent decision.
states = {'native_cell', 'native_evaluation', 'native_review'}
evaluator_modules = ('task_management/analysis.py',) + tuple(
    f'precision/{name}.py' for name in (
        '__init__', 'agent', 'analysis', 'package', 'decision',
        'benchmark/__init__', 'benchmark/catalog', 'benchmark/capability', 'benchmark/scatter_defects',
        'benchmark/efficiency', 'benchmark/rubric', 'benchmark/structural', 'benchmark/design', 'benchmark/independent', 'benchmark/judgment', 'benchmark/scoring',
        'evaluation/__init__', 'evaluation/protocol', 'evaluation/verification', 'evaluation/review',
        'execution/native_metrics', 'execution/tensor_outputs', 'execution/reports',
        'execution/provenance', 'execution/archive', 'benchmark/observations',
        'development/__init__', 'development/sources', 'development/implementation', 'development/workspace',
        'execution/__init__', 'execution/driver', 'execution/evidence', 'execution/inputs',
        'execution/workflow',
        'hardware/__init__', 'hardware/atk_queue', 'hardware/atk_log_summary', 'hardware/environment', 'hardware/queue_probe',
        'hardware/ssh_command', 'hardware/submit_job', 'hardware/submit_snapshot', 'hardware/workspace_receipts',
    )
)

def check_ready(store):
    from ..hardware.atk_queue import require_config
    require_config(store)

def configured(run):
    return run['policy'].get('hardware', {}).get('protocol') == 'native-cycle'

def decision_valid(run):
    card = run.get('decision') or {}
    return (run.get('policy', {}).get('decision_policy') == decision.POLICY
            and card.get('decision_policy') == decision.POLICY and card.get('basis') == decision.BASIS
            and card.get('state') == 'succeeded' and not decision.paired_evidence_issue(run))

def initialize(evo, run):
    run['policy']['max_q_drop'] = decision.configured_max_q_drop()
    root = Path(run['root'])
    paths = [freeze_trial_inputs(evo.runtime.repo, root, slug) for slug in run['slugs']]
    from ..benchmark.catalog import independent_rubric
    from rasbot.core import _io_path
    for task in run['benchmark']['tasks']:
        if not task['mandatory']:
            slug = task['slug']
            rubric = independent_rubric(_io_path(root / 'fixed' / slug / 'tasks' / slug))
            if not rubric:
                raise ValueError(f'冻结接口与独立题评分规则不匹配：{slug}')
            task.update(rubric)
    paths.append(evo.store.root / 'hardware.json')
    for path in paths:
        run['assets'][str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    run['policy']['hardware'] = {'protocol': 'native-cycle'}
    run.update(state='planned', stage='development')

def validate_selection(slugs, source_ids):
    if (not isinstance(source_ids, list) or not source_ids or not all(isinstance(s, str) for s in source_ids)
            or len(set(source_ids)) != len(source_ids)):
        raise ValueError('请选择要诊断的已结束历史任务')

def plan_benchmark(evo, independent, diagnosis):
    from ..benchmark.catalog import select
    agent = evo.runtime.registry.get('precision')
    return select(independent, diagnosis, agent.catalog(), evo.runtime.repo)
