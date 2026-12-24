"""One engine-owned development task; RASBot validates delivery, not quality."""
import json
from pathlib import Path
from rasbot.core import now
from rasbot.engines.contract import turn_receipt
from rasbot.source_package import hashes
from rasbot.version_management.registry import validate_improvements
from .requests import submit, confirmed
from .development_workspace import prepare
from .roles import goal_prompt


def start(evo, run):
    try:
        body = evo.store.versions.load(run['baseline'])
        return prepare(evo, run, body)
    except (OSError, ValueError, RuntimeError) as error:
        return fail(evo, run, '工作区准备失败：' + str(error))


def prompt(evo, run):
    dev = run['development']
    adapter = evo.runtime.registry.get(run['agent_id'])
    history = dev.get('history_index') or '本轮工作区未记录'
    return (goal_prompt(run, '候选开发任务协调者') +
        '在执行引擎内部使用原生委派能力创建独立开发器和检查器。由你管理上下文、对话、修复和反驳往返，平台不调度角色。'
        '禁止以单会话角色扮演代替独立智能体。无法委派或无法取得执行记录时返回 blocked，不宣称完成。'
        '开发器和检查器围绕本轮改进目标，自主决定参考哪些历史任务证据和演进经验、如何诊断、为何修改、如何实施与验证。'
        '开发器实施并自测；检查器只读候选，自主选择检查、寻找反例，反馈可复现证据。'
        '开发器可修复或举证反驳，检查器复核；无需固定轮数。检查通过后停止所有写入再交付。'
        '平台不运行业务测试，检查充分性由检查器负责。交付版本一致性校验只核对声明版本与交付源码，不证明实际审查或测试充分性。保持修改范围和保护资产约束。'
        '材料导航：下方诊断材料列表中，每项 evidence_index 是该历史任务的证据入口。先读取索引，再按需读取其 record、raw_session_records 和 artifacts 指向的文件或目录；历史资料保持只读。'
        '任务版本及 matches_development_baseline 在下方诊断材料列表中查看，不要到源码快照或平台运行记录中猜测这些字段。'
        '本次开发目录中的 context.json 是平台持续写入的会话观察记录，不属于所选历史任务的执行证据，也不是任务配置，不需要读取；索引明确引用的历史会话记录仍可用于诊断。'
        f'历史演进经验索引：{history}。按需查阅以往尝试的目标、改动、结果和开发目录。'
        '有正式 Benchmark 评分的历史条目通过 scorecard_path 指向只读成绩单。开发器和检查器均可按需读取，'
        '对照当轮基线与候选的分题得失、效率、红线和缺失证据，自主判断与本轮目标的关系。'
        '创建开发器和检查器时，向两者传递本轮改进目标、历史任务证据索引及历史演进经验索引的确切路径。'
        '诊断来自选定的历史运行，version 是当时的实际版本；matches_development_baseline 为 false 时须对照当前源码核实问题是否仍存在，不能将历史失败直接归因于当前版本。\n' +
        adapter.development_prompt(dev) + '\n诊断材料：' + json.dumps(run['evidence'], ensure_ascii=False) +
        '\n交付反馈：' + json.dumps(dev.get('delivery_feedback'), ensure_ascii=False) +
        '\n按实际改动归纳 improvements，每项描述相对基线的变化。数量按需，不预测评测效果。'
        '最终只返回 JSON：{"status":"completed|blocked","improvements":[{"title":"改进项","before":"改进前","after":"改进后"}],"review":{"status":"passed|blocked","findings":"检查依据、结果及未验证项","version":"版本工具输出"}}。受阻时可只返回 status=blocked 和 findings。')



def version_from_hashes(file_hashes):
    import hashlib
    manifest = json.dumps(file_hashes, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(manifest.encode('utf8')).hexdigest()


def validate_delivery(report, expected_version):
    """Validate delivery version consistency, not review execution or test sufficiency."""
    result = json.loads(report.strip())
    if not isinstance(result, dict): raise ValueError('交付必须是 JSON 对象')
    if result.get('status') == 'blocked':
        raise ValueError(str(result.get('findings') or '引擎协作受阻'))
    if result.get('status') != 'completed': raise ValueError('引擎尚未明确完成')
    review = result.get('review')
    if not isinstance(review, dict) or review.get('status') != 'passed' or not isinstance(review.get('findings'), str) or not review['findings'].strip():
        raise ValueError('缺少检查通过结论和依据')
    if review.get('version') != expected_version:
        raise ValueError('检查版本与交付源码不一致')
    return result


def update_activity(dev, context):
    """Keep only display metadata, never conversation or tool payloads."""
    previous = {e['id']: e for e in dev.get('activities', [])}
    events = []
    for message in context:
        for i, part in enumerate(message.get('content', [])):
            if part.get('type') != 'tool':
                continue
            state = part.get('state', {})
            title = ' '.join(str(part.get('name') or '工具活动').split())[:120]
            identity = str(part.get('toolCallId') or f"{message.get('id', '')}:{i}")
            status = str(state.get('status') or 'pending')
            old = previous.get(identity, {})
            stamp = part.get('time', {}).get('updated')
            if stamp is None:
                stamp = old.get('time') if old.get('title') == title and old.get('status') == status else now()
            events.append(dict(id=identity, title=title, status=status, time=stamp))
        if message.get('type') == 'idle':
            identity = 'idle:' + str(message.get('id', len(events)))
            old = previous.get(identity, {})
            events.append(dict(id=identity, title='引擎本次响应结束',
                               status=message.get('outcome', 'unknown'),
                               time=message.get('time', {}).get('created') or old.get('time') or now()))
    # ISO timestamps and engine millisecond timestamps are both supported.
    def order(event):
        from datetime import datetime
        stamp = event['time']
        return stamp / 1000 if isinstance(stamp, (int, float)) else datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp()
    events.sort(key=order)
    events = events[-30:]
    if events == dev.get('activities', []):
        return False
    dev['activities'] = events
    return True


def context_digest(context):
    import hashlib
    return hashlib.sha256(json.dumps(context, sort_keys=True, ensure_ascii=False).encode('utf8')).hexdigest()


def cancel_pending(client, run):
    sid = run['session_id']
    outcome, _ = client.observe_turn(sid)
    if outcome in ('succeeded', 'failed', 'interrupted'):
        return False
    reconnect = getattr(client, 'connect', None)
    if callable(reconnect):
        reconnect()
    if outcome == 'pending':
        client.interrupt_session(sid)
        return True
    if run.get('development_close_requested'):
        # Closing is idempotent, including a late acknowledgement after a timeout.
        client.close_session(sid)
        return False
    receipt = turn_receipt(client.session_context(sid))
    if receipt and receipt.get('outcome') in ('succeeded', 'failed', 'interrupted'):
        return False
    # No outstanding prompt can supply a final reply. Persist intent before closing.
    run['development_close_requested'] = True
    return True


def fail(evo, run, reason):
    run.update(reason=reason, stop_outcome='failed')
    run.setdefault('development', {})['status'] = 'failed'
    evo.save(run, reason)
    try:
        return evo.cancel(run['id'])
    except (RuntimeError, OSError, ValueError) as error:
        current = evo.get(run['id'])
        current['last_error'] = str(error)
        return evo.save(current)


def tick(evo, run):
    import time
    clock = time.time()
    recovery = run.get('connection_recovery')
    if recovery:
        if clock >= recovery['started'] + 300:
            return fail(evo, run, '连接恢复超过 5 分钟，原任务停止待确认')
        if clock < recovery['next_attempt']:
            return run
        run['state'] = recovery['state']
    try:
        if recovery:
            reconnect = getattr(evo.engine.client, 'connect', None)
            if callable(reconnect): reconnect()
        result = advance(evo, run)
        if result['state'] in ('development_unknown', 'development_starting'):
            raise RuntimeError('原会话或请求状态尚未确认')
        if recovery:
            result.pop('connection_recovery', None)
            result.pop('last_error', None)
            evo.save(result)
        return result
    except (RuntimeError, ConnectionError, TimeoutError) as error:
        recovery = recovery or {'started': clock, 'attempts': 0}
        recovery['state'] = run['state']
        delays = (0, 2, 5, 10)
        recovery['next_attempt'] = time.time() + (delays[recovery['attempts']] if recovery['attempts'] < len(delays) else 15)
        recovery['attempts'] += 1
        run.update(state='development_reconnecting', connection_recovery=recovery, last_error=str(error))
        return evo.save(run)
    except (OSError, ValueError) as error:
        return fail(evo, run, '候选开发失败：' + str(error))


def advance(evo, run):
    dev = run.setdefault('development', {})
    client = evo.engine.client
    adapter = evo.runtime.registry.get(run['agent_id'])
    if run['state'] == 'development_preparing':
        return fail(evo, run, '工作区准备中断')
    if run['state'] == 'development_unknown':
        if confirmed(evo, run):
            run['state'] = 'developing'
            return evo.save(run)
        return run
    if run['state'] == 'development_starting':
        sid = dev.get('opening_session_id') or client.recover_session(dev['root'], [])
        if isinstance(sid, str) and sid:
            dev['session_id'] = sid
            run['state'] = 'development_ready'
            return evo.save(run)
        return run
    if run['state'] in ('development_ready', 'development_feedback_ready'):
        run['state'] = 'development_starting'
        evo.save(run)
        sid = dev.get('session_id') or client.open_session(dev['root'])
        dev['session_id'] = dev['opening_session_id'] = run['session_id'] = sid
        evo.save(run)
        client.set_model(sid, run['model'])
        if dev.get('delivery_feedback'):
            text = ('平台基础验收未通过，请在当前会话中组织开发器修复、检查器复核并重新交付。'
                    '继续使用已有智能体和本轮目标；具体分工由你安排。'
                    '受保护材料必须恢复原样，不能更改验收标准或更新保护指纹。'
                    '平台未运行业务测试。仍按原 JSON 契约返回 improvements、检查依据、未验证项和版本工具输出。'
                    '\n具体问题：' + dev['delivery_feedback'])
        else:
            text = prompt(evo, run)
        (Path(dev['root'])/'instructions.md').write_text(text, encoding='utf8')
        submit(evo, run, text)
        run['state'] = 'developing'
        return evo.save(run)
    if run['state'] != 'developing': return run
    context = client.session_context(run['session_id'])
    (Path(dev['root'])/'context.json').write_text(json.dumps(context, ensure_ascii=False), encoding='utf8')
    if update_activity(dev, context):
        evo.save(run)
    receipt = turn_receipt(context)
    if not receipt:
        return run
    # Keep the full transcript for display, but only accept this turn up to its receipt.
    end = next(i for i, message in enumerate(context) if message is receipt)
    start = next((i for i in range(end, -1, -1) if context[i]['type'] == 'user'), 0)
    context = context[start:end + 1]
    if context_digest(context) == dev.get('rejected_context_digest'):
        return run
    if receipt.get('outcome') == 'unknown':
        run['state'] = 'development_unknown'
        return evo.save(run)
    if receipt.get('outcome') != 'succeeded': return fail(evo, run, '引擎开发任务未成功结束')
    reports = [p.get('text', '') for m in context if m.get('type') == 'assistant' for p in m.get('content', []) if p.get('type') == 'text']
    dev['last_report'] = reports[-1] if reports else ''
    try:
        files = adapter.collect_development(dev)
        changes = adapter.development_asset_changes(dev)
        if any(changes.values()): raise ValueError('受保护资产发生变化：' + json.dumps(changes, ensure_ascii=False))
        if not evo.unchanged(run): raise ValueError('固定的评价器或任务资产发生变化，必须恢复原样')
        file_hashes = hashes(files)
        dev['source_changes'] = adapter.observe_development(dev, file_hashes)
        delivery = validate_delivery(dev['last_report'], version_from_hashes(file_hashes))
        if dev['source_changes']['paths']:
            delivery['improvements'] = validate_improvements(delivery.get('improvements'))
    except (ValueError, OSError, TypeError) as error:
        dev['delivery_feedback'] = str(error)
        dev['rejected_context_digest'] = context_digest(context)
        dev['status'] = 'ready'
        run['state'] = 'development_feedback_ready'
        return evo.save(run, '平台基础验收未通过，自动反馈原引擎：' + str(error))
    parent = evo.store.versions.load(run['baseline'])
    if files == parent['execution_files']:
        run.update(state='not_qualified', reason='未形成新候选', finished=now())
        return evo.save(run)
    dev.pop('rejected_context_digest', None)
    dev.pop('delivery_feedback', None)
    dev.update(delivery=delivery, status='frozen', frozen=now(), file_hashes=file_hashes)
    candidate = dict(parent, execution_files=files)
    run.update(state='evaluating', stage='evaluation')
    return evo.save(run, 'candidate frozen and registered', candidate_body=candidate)
