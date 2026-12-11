"""Freeze precision experiment inputs and evaluate evidence from shared execution."""

import hashlib
import json
from pathlib import Path
from rasbot.core import now
from rasbot.evolution import evaluation
from .. import promotion
from ..benchmark import scoring
from . import verification
from ..selection import pool, recommend

from ..execution.inputs import PrecisionExecutionInputs
from ..execution.workflow import execution_result
from .worker import evaluation_directory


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

    def inputs_for(slug, request_id):
        return PrecisionExecutionInputs(
            fixed_inputs=str(Path(run["root"]) / "fixed" / slug),
            remote_workspace_suffix=f".runs/rasbot-{request_id}",
        )

    trial = launch_trial(evo, run, inputs_for)
    run["state"] = "native_cell"
    return evo.save(run, "Native " + trial["role"] + " task started: " + trial["slug"])


def advance(evo, run):
    if any("verification_error" in t for t in run["trials"]):
        return finish(evo, run)
    trial = run["trials"][-1]
    execution = execution_result(evo.store, trial["task_id"])
    if execution is None:
        return finish(evo, run, trial, "找不到试验对应的精度工作流")
    if not execution.finished:
        return run
    task = execution.task
    intervention = verification.intervention_reason(task)
    if intervention:
        if trial.get("evaluation", {}).get("state") == "running":
            if stop_evaluation(evo, trial):
                return run
            trial["evaluation"].update(state="cancelled", finished=now())
        return finish(evo, run, trial, intervention)
    if not execution.evidence or task["version"] != run[trial["role"]]:
        reason = execution.reason or ("实际执行版本与冻结版本不符" if task["version"] != run[trial["role"]]
                                         else "精度工作流未完成")
        return finish(evo, run, trial, reason)
    from .worker import poll
    if run["state"] != "native_evaluation":
        trial["terminal_state"] = task["state"]
        trial["evaluation"] = dict(id="evaluation-" + trial["task_id"], started=now(), state="running")
        run["state"] = "native_evaluation"
        return evo.save(run, "Precision evaluation started after execution completed")
    try:
        outcome = poll(evo, dict(execution.evidence, collect_tensors=True), trial)
        if outcome is None:
            return run
        trial["evaluation"].update(state=outcome["state"], finished=outcome["finished"],
                                   seconds=outcome["seconds"])
        trial["provenance"] = outcome["provenance"]
        if "error" in outcome:
            return finish(evo, run, trial, outcome["error"])
        trial["evaluation_result"] = outcome["result"]
        task["result"].update(outcome["result"])
        collect_cell(evo, trial, outcome["trial"], task)
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, FileNotFoundError, NotADirectoryError) as exc:
        return finish(evo, run, trial, exc)
    except OSError as exc:
        event = evaluation.read_retry_event(run, exc)
        if event:
            return evo.save(run, event)
        return finish(evo, run, trial, exc)
    if len(run["trials"]) < 2 * len(run["slugs"]):
        return enqueue(evo, run)
    return finish(evo, run)


def score(run):
    return scoring.evaluate(run['trials'], run['benchmark'])


def finish(evo, run, trial=None, error=None):
    if trial is not None:
        trial['verification_error'] = str(error)
    return evaluation.finish(evo, run, verify=verification.verify_cell, score=score, decide=promotion.decide)


def collect_cell(evo, trial, t, task):
    from rasbot.evolution.runner import trajectory
    from ..development.diagnostics import diagnose

    shared = evaluation_directory(evo.store, trial["task_id"]) / "shared-inputs.sha256"
    trial["shared_inputs_sha256"] = hashlib.sha256(shared.read_bytes()).hexdigest()
    trial.update(
        {
            k: t[k]
            for k in (
                "report_path",
                "report_sha256",
                "report_status",
                "jobs",
                "evaluation_hashes",
                "verified_input",
                "suite_jobs",
                "evidence_hashes",
            )
        }
    )
    trial.update(
        terminal_state=task["state"],
        task_timing=task["result"].get("task_timing") or {},
        observed_job_ids=task["result"].get("jobs", []),
        trajectory=trajectory(task),
    )
    metrics = diagnose(task, evo.runtime.repo, evo.store.root / "tool-deps")
    trial["meta_evaluation"] = metrics

# Protocol owned by the Precision adapter. The controller supplies a frozen
# experiment and consumes the resulting tasks and independent decision.
states = {'native_cell', 'native_evaluation'}
evaluator_modules = ('task_management/analysis.py',) + tuple(
    f'precision/{name}.py' for name in (
        '__init__', 'agent', 'analysis', 'evaluation_policy', 'package',
        'promotion', 'quality',
        'benchmark/__init__', 'benchmark/catalog', 'benchmark/capability',
        'benchmark/efficiency', 'benchmark/rubric', 'benchmark/structural', 'benchmark/design', 'benchmark/report_claims', 'benchmark/scoring',
        'evaluation/__init__', 'evaluation/protocol', 'evaluation/verification',
        'evaluation/native_metrics', 'evaluation/tensor_outputs', 'evaluation/submitted_input', 'evaluation/provenance', 'evaluation/worker', 'evaluation/evidence', 'benchmark/observations',
        'development/__init__', 'development/diagnostics', 'development/risk_profile',
        'development/traceability', 'development/sources',
        'development/implementation', 'development/command_timeouts',
        'development/workspace',
        'execution/__init__', 'execution/driver', 'execution/evidence', 'execution/inputs',
        'execution/workflow',
        'hardware/__init__', 'hardware/atk_queue', 'hardware/atk_log_summary', 'hardware/environment', 'hardware/queue_probe',
        'hardware/ssh_command', 'hardware/workspace_receipts',
    )
)

def check_ready(store):
    from ..hardware.atk_queue import require_config
    require_config(store)

def configured(run):
    return run['policy'].get('hardware', {}).get('protocol') == 'native-cycle'

def promotion_valid(run):
    from ..promotion import POLICY, BASIS
    return (run.get('policy', {}).get('promotion_policy') == POLICY
            and run.get('decision', {}).get('basis') == BASIS)

def initialize(evo, run):
    root = Path(run['root'])
    paths = [freeze_trial_inputs(evo.runtime.repo, root, slug) for slug in run['slugs']]
    from ..benchmark.catalog import independent_points
    from rasbot.core import _io_path
    for task in run['benchmark']['tasks']:
        if not task['mandatory']:
            slug = task['slug']
            task['semantic_points'] = independent_points(_io_path(root / 'fixed' / slug / 'tasks' / slug))
            if not task['semantic_points']:
                raise ValueError(f'冻结接口与独立题评分规则不匹配：{slug}')
    paths.append(evo.store.root / 'hardware.json')
    for path in paths:
        run['assets'][str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    run['policy']['hardware'] = {'protocol': 'native-cycle'}
    run.update(state='planned', stage='development')

def validate_selection(slugs, source_ids):
    if (not isinstance(source_ids, list) or not source_ids or not all(isinstance(s, str) for s in source_ids)
            or len(set(source_ids)) != len(source_ids)):
        raise ValueError('请选择要诊断的已结束历史任务')

def stop_evaluation(evo, trial):
    from .worker import stop
    return stop(evo, trial)


def plan_benchmark(evo, independent, diagnosis):
    from ..benchmark.catalog import select
    agent = evo.runtime.registry.get('precision')
    return select(independent, diagnosis, agent.catalog(), evo.runtime.repo)
