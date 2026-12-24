import { node } from './ui.js';

const stateNames = {
  pending: '待执行',
  running: '运行中',
  cancelling: '取消中',
  succeeded: '任务成功',
  failed: '任务失败',
  cancelled: '已取消',
};

export const activeTaskStates = new Set(['running', 'cancelling']);

export const terminalTaskStates = new Set(['succeeded', 'failed', 'cancelled']);

export function shortFailureReason(payload) {
  const reason = String(
    payload?.error ||
      payload?.delivery_reason ||
      payload?.validation?.reason ||
      payload?.reason ||
      payload?.failure_category ||
      '原因未记录',
  ).trim();
  return reason || '原因未记录';
}

export function taskStateLabel(state) {
  return stateNames[state] || state;
}

export function statusBadge(state) {
  const style =
    state === 'failed'
      ? 'bad'
      : state === 'succeeded'
        ? 'good'
        : activeTaskStates.has(state)
          ? 'active'
          : 'wait';
  return node('span', taskStateLabel(state), 'status ' + style);
}

export const evolutionStages = { development: '候选开发', evaluation: '评测验收' };

export const evolutionLabels = {
  development_reconnecting: '连接恢复中',
  development_preparing: '正在准备开发工作区',
  native_cell: '对照任务执行中',
  native_evaluation: '证据核验中',
  native_review: '报告独立盲评中',
  planned: '待执行',
  development_ready: '候选开发就绪',
  development_feedback_ready: '正在自动反馈验收问题',
  development_starting: '连接开发会话',
  development_unknown: '开发请求待核实',
  developing: '候选开发中',
  evaluating: '准备对照任务',
  succeeded: '演进成功',
  not_qualified: '演进未达标',
  inconclusive: '无结论',
  failed: '执行失败',
  cancelled: '已停止',
  cancelling: '取消中',
};
