import {
  $,
  confirmAction,
  dialogToast,
  node,
  operatorName,
  option,
  populateAgentPicker,
  pageActions,
  showPageMessage,
  uiLanguage,
} from '../common/ui.js';
import { api, loadState } from '../api.js';
import {
  activeTaskStates,
  shortFailureReason,
  statusBadge,
  taskStateLabel,
  terminalTaskStates,
} from '../common/status.js';
import { navigate } from '../router.js';
import { reportCell, taskTimeline } from '../precision/task.js';

const operations = pageActions();
const createToast = dialogToast('create-toast');
let state, selected, onDelete;

function taskTypeLabel(t) {
  if (!t.evolution_trial) return '普通任务';
  const role = t.evolution_links[0]?.role;
  return role === 'candidate' ? '演进候选' : role === 'baseline' ? '演进基线' : '演进任务';
}

async function refresh(signal) {
  state = await loadState(signal);
  $('tasks').replaceChildren();
  for (const t of state.tasks) {
    const li = node('li'),
      b = node('button'),
      name = operatorName(t.slug, t.title);
    const label = node('span', name, 'task-name'),
      type = taskTypeLabel(t);
    label.append(
      node(
        'span',
        t.agent_name +
          ' · ' +
          type +
          ' · ' +
          t.id.slice(0, 8) +
          ' · 版本 ' +
          (t.version || '未记录').slice(0, 8),
        'task-id',
      ),
    );
    b.dataset.taskId = t.id;
    b.append(label, statusBadge(t.state));
    li.dataset.search = [name, t.agent_name, t.id, t.version, type].join(' ').toLowerCase();
    b.onclick = () => operations.read((signal) => show(t.id, signal));
    li.append(b);
    $('tasks').append(li);
  }
  renderOverview();
  populateAgentPicker('task-agent', state.agents);
  renderAgentCards();
  loadAgentCatalog().catch((e) => showPageMessage('Agent 配置加载失败：' + e.message));
}

let activeWorkflow = null,
  pollingDetail = false,
  detailRequest = 0;

async function pollTaskDetail() {
  if (
    $('dashboard').hidden ||
    document.hidden ||
    !activeWorkflow ||
    selected !== activeWorkflow ||
    operations.busy ||
    pollingDetail
  )
    return;
  pollingDetail = true;
  try {
    await show(selected);
  } catch {
  } finally {
    pollingDetail = false;
  }
}

async function show(id, signal) {
  selected = id;
  const request = ++detailRequest,
    t = await api('tasks/' + id, undefined, signal);
  if (request !== detailRequest || selected !== id || (dashboardAgent && dashboardAgent !== t.agent_id))
    return;
  $('detail').textContent = JSON.stringify(t, null, 2);
  renderDetail(t);
  activeWorkflow = t.workflow && !['inconclusive', 'task_succeeded'].includes(t.workflow.state) ? id : null;
}

let dashboardType = 'all';

function inTaskScope(t) {
  return (
    (!dashboardAgent || t.agent_id === dashboardAgent) &&
    (dashboardType === 'all' || !!t.evolution_trial === (dashboardType === 'evolution'))
  );
}

function clearTaskDetail() {
  selected = null;
  activeWorkflow = null;
  for (const key of ['detail-status', 'timeline', 'detail']) $(key).replaceChildren();
  $('summary').replaceChildren(node('p', '选择左侧任务，查看执行轨迹。', 'empty'));
}

function renderOverview() {
  for (const button of $('task-types').children)
    button.setAttribute('aria-pressed', String(button.dataset.type === dashboardType));
  if (!state) return;
  const tasks = state.tasks.filter(inTaskScope);
  $('stat-total').textContent = tasks.length;
  $('stat-active').textContent = tasks.filter((t) => activeTaskStates.has(t.state)).length;
  $('stat-success').textContent = tasks.filter((t) => t.state === 'succeeded').length;
  $('stat-failed').textContent = tasks.filter((t) => t.state === 'failed').length;
  filterTasks();
}

function filterTasks() {
  if (!state) return;
  const q = $('search').value.trim().toLowerCase();
  let visible = false,
    selectedVisible = false;
  for (const [i, li] of Array.from($('tasks').children).entries()) {
    const t = state.tasks[i];
    li.hidden = !inTaskScope(t) || !li.dataset.search.includes(q);
    if (!li.hidden) visible = true;
    if (!li.hidden && t.id === selected) selectedVisible = true;
    li.firstChild.setAttribute('aria-current', String(t.id === selected && !li.hidden));
  }
  if (selected && !selectedVisible) clearTaskDetail();
  let empty = $('task-empty');
  if (!empty) {
    empty = node('p', '', 'empty');
    empty.id = 'task-empty';
    $('tasks').after(empty);
  }
  const agent = state.agents.find((a) => a.id === dashboardAgent);
  empty.textContent = agent && !agent.available ? '该 Agent 尚未接入，暂无任务' : '当前范围没有匹配的任务';
  empty.hidden = visible;
}

function renderDetail(t) {
  const task = state.tasks.find((item) => item.id === t.id);
  if (!task) return;
  task.state = t.state;
  renderOverview();
  if (selected !== t.id) return;
  const badge = statusBadge(t.state);
  $('detail-status').replaceChildren(badge);
  $('tasks')
    .querySelector('button[data-task-id="' + CSS.escape(t.id) + '"] .status')
    ?.replaceWith(badge.cloneNode(true));
  $('summary').replaceChildren(node('div', operatorName(t.slug, t.title), 'detail-title'));
  const meta = node('div', '', 'meta');
  [
    ['所属 Agent', t.agent_name],
    ['版本 ID', t.version],
    ['创建时间', new Date(t.created).toLocaleString(uiLanguage)],
    ['任务 ID', t.id],
  ].forEach(([label, value]) => {
    const cell = node('div'),
      field = node(label === '版本 ID' ? 'a' : 'span', value);
    if (label === '版本 ID') field.href = '#version-panel?version=' + encodeURIComponent(value);
    cell.append(node('small', label), field);
    meta.append(cell);
  });
  $('summary').append(meta);
  const actions = node('div', undefined, 'task-report-actions');
  if (t.workflow && !t.workflow.evolution_trial && ['pending', 'running', 'cancelling'].includes(t.state)) {
    const stopping = t.state === 'cancelling';
    const stop = node('button', stopping ? '正在停止…' : '停止任务', 'stop-task');
    stop.disabled = stopping;
    stop.onclick = () =>
      operations.run(async () => {
        stop.disabled = true;
        stop.textContent = '正在停止…';
        try {
          await api('tasks/stop', { id: t.id });
          await refresh();
          await show(t.id);
        } catch (error) {
          stop.disabled = false;
          stop.textContent = '停止任务';
          throw error;
        }
      });
    actions.append(stop);
    if (t.workflow.stop_error) stop.title = t.workflow.stop_error;
  }
  if (t.result.session_id) {
    const button = node('button', '在执行引擎查看会话');
    button.onclick = () => {
      navigate('#execution-engine', t.id);
    };
    actions.append(button);
  }
  if (t.agent_id === 'precision') {
    const url = t.workflow?.report_url;
    actions.append(reportCell(t, url));
  }
  const links = task.evolution_links || [];
  for (const link of links) {
    const suffix =
      links.length > 1
        ? ' · ' + link.run_id.slice(0, 8) + '（' + (link.role === 'candidate' ? '候选' : '基线') + '）'
        : '';
    const button = node('button', '查看所属演进记录' + suffix);
    button.onclick = () => {
      location.hash = '#evaluation-panel?run=' + encodeURIComponent(link.run_id);
    };
    actions.append(button);
  }
  if (terminalTaskStates.has(t.state)) {
    const remove = node('button', '删除任务', 'delete-task');
    remove.disabled = task.evolution_trial || !!t.workflow?.evolution_trial;
    if (remove.disabled) remove.title = '此任务属于演进任务';
    remove.onclick = () =>
      operations.run(async () => {
        const dialog = $('delete-dialog');
        $('delete-name').textContent = operatorName(t.slug, t.title);
        $('delete-id').textContent = '任务 ID：' + t.id;
        if (!(await confirmAction(dialog, 'delete'))) return;
        remove.disabled = true;
        remove.textContent = '正在删除…';
        try {
          await api('tasks/delete', { id: t.id });
        } catch (error) {
          remove.disabled = false;
          remove.textContent = '删除任务';
          throw error;
        }
        clearTaskDetail();
        onDelete(t.id);
        await refresh();
      });
    actions.append(remove);
  }
  if (actions.childElementCount) $('summary').append(actions);
  if (t.result?.report_notice) $('summary').append(node('p', t.result.report_notice, 'notice'));
  $('summary').append(node('hr', undefined, 'task-detail-divider'));
  const timelineEvents = taskTimeline(t);

  $('timeline').replaceChildren(
    node('div', '执行时间线 · ' + timelineEvents.length + ' 个事件', 'timeline-label'),
  );
  timelineEvents.forEach((e) => {
    const n = node('div', '', 'event');
    if (e.stage_status === 'unavailable') n.classList.add('unavailable');
    if (e.stage_status === 'failure' || e.kind === 'state.failed') n.classList.add('failure');
    if (e.kind === 'state.succeeded') n.classList.add('success');
    if (e.artifact) n.title = e.artifact + ' · 文件创建时间';
    n.append(
      node(
        'strong',
        e.label ||
          (e.kind === 'task.created'
            ? '任务已创建'
            : e.kind === 'state.failed'
              ? taskStateLabel('failed') + ' · ' + shortFailureReason(e.payload)
              : e.kind.startsWith('state.')
                ? taskStateLabel(e.kind.slice(6))
                : e.kind),
      ),
      node('small', e.created ? new Date(e.created).toLocaleString(uiLanguage) : '创建时间未知'),
    );
    $('timeline').append(n);
  });
}

let creatingTask = false;

async function createOrdinaryTask() {
  if (creatingTask || $('create').disabled) return;
  const agent = $('task-agent').value,
    slug = $('slug').value,
    dialog = $('create-dialog');
  const key = 'rasbot.create.' + JSON.stringify([agent, slug]);
  creatingTask = true;
  updateFullEntry();

  createToast.clear();
  let created;
  try {
    const requestId = sessionStorage.getItem(key) || crypto.randomUUID().replaceAll('-', '');
    sessionStorage.setItem(key, requestId);
    created = await api('tasks', { agent_id: agent, task_key: slug, request_id: requestId });
    sessionStorage.removeItem(key);
    dialog.close();
    showPageMessage('任务已创建 · ' + created.id.slice(0, 8));
    if (dashboardType === 'evolution') dashboardType = 'ordinary';
    $('search').value = '';
    await refresh();
    selectDashboardAgent(agent);
    await show(created.id);
  } catch (e) {
    if (created) showPageMessage('任务已创建，详情加载失败：' + e.message);
    else if (dialog.open) createToast.show('创建失败：' + e.message, 3000);
  } finally {
    creatingTask = false;
    updateFullEntry();
  }
}

function updateFullEntry() {
  const precision = $('task-agent').value === 'precision',
    button = $('create');
  $('cancel-create').disabled = creatingTask;
  button.textContent = creatingTask ? '创建中…' : precision ? '创建精度测试任务' : '创建任务';
  button.disabled = creatingTask || !$('slug').value;
}

function closeOperatorMenu() {
  $('operator-menu').hidden = true;
  $('operator-toggle').setAttribute('aria-expanded', 'false');
  $('create-dialog').classList.remove('operator-expanded');
}

function renderOperatorResults() {
  const query = $('operator-search').value.trim().toLowerCase(),
    results = $('operator-results');
  results.replaceChildren();
  for (const o of $('slug').options) {
    if (!(o.text + ' ' + o.value).toLowerCase().includes(query)) continue;
    const b = node('button', o.text);
    b.type = 'button';
    b.onclick = () => {
      $('slug').value = o.value;
      $('operator-toggle').textContent = o.text;
      $('slug').dispatchEvent(new Event('change'));
      closeOperatorMenu();
      $('operator-toggle').focus();
    };
    results.append(b);
  }
  if (!results.childElementCount) results.append(node('p', '没有匹配的算子'));
}

let dashboardAgent = '';

function renderAgentCards() {
  const cards = $('agent-cards');
  cards.replaceChildren();
  for (const a of [{ id: '', name: '全部 Agents', available: true }, ...state.agents]) {
    const card = node('button'),
      title = node('span', a.name, 'task-name');
    card.type = 'button';
    card.setAttribute('aria-pressed', String(dashboardAgent === a.id));
    card.append(
      title,
      node(
        'span',
        a.id ? (a.available ? '已接入' : '未接入') : '全部任务',
        'status ' + (a.available ? 'good' : ''),
      ),
    );
    card.onclick = () => selectDashboardAgent(a.id);
    cards.append(card);
  }
}

function selectDashboardAgent(id) {
  dashboardAgent = id;
  renderAgentCards();
  renderOverview();
  if (id && state.agents.some((a) => a.id === id && a.available)) {
    $('task-agent').value = id;
    loadAgentCatalog().catch((e) => showPageMessage(e.message));
  }
}

let agentCatalogRequest = 0;

async function loadAgentCatalog() {
  const previous = $('slug').value,
    id = $('task-agent').value,
    seq = ++agentCatalogRequest,
    a = (state.agents || []).find((a) => a.id === id);
  $('create').disabled = true;
  $('slug').replaceChildren();
  $('operator-toggle').disabled = true;
  $('operator-toggle').textContent = '选择算子';
  $('task-domain-config').hidden = !a || !a.execution;
  if (!a?.available || !a.execution) return;
  try {
    const d = await api('agents/' + encodeURIComponent(id) + '/tasks');
    if (seq !== agentCatalogRequest) return;
    $('task-kind-label').textContent = id === 'precision' ? '测试算子' : d.task_label;
    for (const t of d.tasks) option($('slug'), t.id, operatorName(t.id, t.title));
    if (d.tasks.some((t) => t.id === previous)) $('slug').value = previous;
    $('operator-toggle').disabled = !d.tasks.length;
    $('operator-toggle').textContent = $('slug').selectedOptions[0]?.text || '选择算子';
    if (!$('operator-menu').hidden) renderOperatorResults();
    $('create').disabled = creatingTask || !d.tasks.length;
    if (id === 'precision' && !d.tasks.length) $('operator-toggle').textContent = '本机没有可用算子';
  } catch (e) {
    if (seq !== agentCatalogRequest) return;
    $('operator-toggle').textContent = '算子列表加载失败';
    if ($('create-dialog').open) createToast.show('算子列表加载失败：' + e.message, 3000);
  }
}

export function enter(taskId) {
  return operations.read(async (signal) => {
    const first = !state;
    await refresh(signal);
    const id =
      taskId || selected || (first && (state.tasks.find((t) => t.state === 'pending') || state.tasks[0])?.id);
    if (id) await show(id, signal);
  });
}
export function leave() {
  operations.cancelRead();
  ++detailRequest;
}
export const poll = pollTaskDetail;

export function init(forgetTask) {
  for (const button of $('task-types').children)
    button.onclick = () => {
      dashboardType = button.dataset.type;
      renderOverview();
    };
  $('search').oninput = filterTasks;
  $('create').onclick = createOrdinaryTask;
  $('operator-toggle').onclick = () => {
    if (!$('operator-menu').hidden) {
      closeOperatorMenu();
      return;
    }
    const dialog = $('create-dialog');
    dialog.style.setProperty('--operator-dialog-top', dialog.getBoundingClientRect().top + 'px');
    dialog.classList.add('operator-expanded');
    $('operator-menu').hidden = false;
    $('operator-toggle').setAttribute('aria-expanded', 'true');
    $('operator-search').value = '';
    renderOperatorResults();
    $('operator-search').focus();
  };
  $('operator-search').oninput = renderOperatorResults;
  $('operator-picker').addEventListener('keydown', (e) => {
    if (e.isComposing || $('operator-menu').hidden) return;
    if (e.key === 'Escape') {
      e.preventDefault();
      closeOperatorMenu();
      $('operator-toggle').focus();
    }
    if (e.target === $('operator-search') && e.key === 'ArrowDown') {
      e.preventDefault();
      $('operator-results').querySelector('button')?.focus();
    }
    if (e.target === $('operator-search') && e.key === 'Enter') {
      e.preventDefault();
      $('operator-results').querySelector('button')?.click();
    }
  });
  document.addEventListener('click', (e) => {
    if (!$('operator-picker').contains(e.target)) closeOperatorMenu();
  });
  $('create-dialog').addEventListener('close', closeOperatorMenu);
  $('slug').addEventListener('change', updateFullEntry);
  $('refresh').onclick = () => enter();
  $('task-agent').onchange = () => {
    closeOperatorMenu();
    return loadAgentCatalog();
  };
  onDelete = forgetTask;
  $('create-task').onclick = () => $('create-dialog').showModal();
  document.addEventListener('visibilitychange', pollTaskDetail);
}
