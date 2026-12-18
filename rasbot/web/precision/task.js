import { shortFailureReason, taskStateLabel, terminalTaskStates } from '../common/status.js';
import { $, node, operatorName } from '../common/ui.js';

export function taskTimeline(t) {
  const precision = t.agent_id === 'precision' && t.workflow;
  const taskEvents = precision
    ? t.events.filter((e) => ['task.created', 'state.running', 'state.cancelling'].includes(e.kind))
    : t.events;
  const events = [...taskEvents, ...(t.workflow?.workspace_trace || [])];
  // All timestamped entries use UTC ISO dates. Keep fractional seconds for ordering.
  events.sort((a, b) => {
    if (!a.created || !b.created) return Number(!a.created) - Number(!b.created);
    return a.created < b.created ? -1 : a.created > b.created ? 1 : 0;
  });
  if (precision && terminalTaskStates.has(t.state)) {
    const terminal = t.events.findLast((e) => e.kind === 'state.' + t.state);
    if (terminal) events.push({ ...terminal, label: precisionTerminalLabel(t.state, t.result) });
  }
  return events;
}

function precisionTerminalLabel(state, payload) {
  if (state !== 'failed') return taskStateLabel(state);
  const category = payload?.delivery_issue || payload?.failure_category;
  let reason;
  if (payload?.session_outcome && payload.session_outcome !== 'succeeded') reason = '执行引擎会话异常结束';
  else if (payload?.collection === '未发现报告' || category === '缺少测试报告') reason = '缺少测试报告';
  else if (category === '缺少可核验的 ATK 作业完成回执') reason = '缺少作业完成回执';
  else if (category === '无有效精度比较')
    reason = payload?.delivery_reason || payload?.error || '缺少有效比较记录';
  else if (category === '精度比较受阻') reason = payload?.delivery_reason || payload?.error || '测试流程受阻';
  else reason = shortFailureReason(payload);
  return taskStateLabel(state) + ' · ' + reason;
}

export function reportCell(t, url) {
  const cell = node('span', '', 'report-cell');
  if (!url) {
    cell.textContent = '无报告';
    return cell;
  }
  const button = node('button', '查看测试报告');
  button.setAttribute('aria-label', operatorName(t.slug, t.title) + ' · 查看测试报告');
  button.onclick = () => {
    $('report-title').textContent = operatorName(t.slug, t.title) + ' · 测试报告';
    $('report-content').src = url;
    $('report-dialog').showModal();
  };
  cell.append(button);
  return cell;
}

export function appendEvidence(output, evidence) {
  if (evidence) {
    const integrity = evidence.generation_integrity;
    const status = { verified: '哈希一致', invalid: '缺失或已改变', not_recorded: '未记录摘要，尚未核验' };
    output.append(
      node(
        'p',
        '真机工作流：' +
          (evidence.hardware_status === 'workflow_completed'
            ? '已完成，逐例精度结果见 ATK 报告'
            : '暂无完成回执'),
      ),
      node('p', '输入证据完整性：' + (status[integrity.status] || integrity.status)),
    );
    for (const issue of integrity.issues) output.append(node('p', issue));
  }
}
