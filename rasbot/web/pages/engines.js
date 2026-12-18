import { $, node, operatorName, pageActions, populateAgentFilter } from '../common/ui.js';
import { api, loadState } from '../api.js';
import { statusBadge } from '../common/status.js';

const operations = pageActions();

export function forgetTask(id) {
  panelDrafts.delete(id);
  if (panelTask === id) {
    ++panelRequest;
    panelTask = '';
    panelData = null;
    panelConnecting = false;
    for (const key of ['panel-messages', 'panel-context', 'panel-feedback']) $(key).replaceChildren();
    $('panel-input').value = '';
    for (const key of ['panel-input', 'panel-send', 'panel-stop']) $(key).disabled = true;
  }
}

let panelTask = '',
  panelData = null,
  panelPolling = false,
  panelConnecting = false,
  panelRequest = 0;

const panelDrafts = new Map();

function filterPanelTasks() {
  const q = $('panel-search').value.trim().toLowerCase(),
    agent = $('panel-agent').value;
  const rows = [...$('panel-tasks').children];
  rows.forEach(
    (li) => (li.hidden = !!(agent && li.dataset.agent !== agent) || !li.dataset.search.includes(q)),
  );
  $('panel-task-empty').hidden = rows.some((li) => !li.hidden);
  const meta = panelAgents.find((a) => a.id === agent);
  $('panel-task-empty').textContent =
    meta && !meta.available ? '该 Agent 尚未接入执行引擎' : '当前范围没有匹配的任务';
}

function markPanelTask() {
  document.querySelectorAll('#panel-tasks button').forEach((b) => {
    const active = b.dataset.id === panelTask;
    b.classList.toggle('selected', active);
    b.setAttribute('aria-pressed', String(active));
  });
}

async function loadPanelTasks() {
  const snapshot = await loadState();
  panelAgents = snapshot.agents;
  populateAgentFilter('panel-agent', snapshot.agents);
  $('panel-tasks').replaceChildren();
  snapshot.tasks
    .filter((t) => snapshot.agents.some((a) => a.id === t.agent_id && a.execution))
    .forEach((t) => {
      const li = node('li'),
        b = node('button'),
        label = node('span', operatorName(t.slug, t.title), 'task-name');
      label.append(node('span', t.id.slice(0, 8), 'task-id'));
      b.dataset.id = t.id;
      b.append(label, statusBadge(t.state));
      b.onclick = () => connectPanel(t.id);
      li.dataset.agent = t.agent_id;
      li.dataset.search = (operatorName(t.slug, t.title) + ' ' + t.agent_name + ' ' + t.id).toLowerCase();
      li.append(b);
      $('panel-tasks').append(li);
    });
  markPanelTask();
  filterPanelTasks();
}

async function connectPanel(id) {
  if (!id) return;
  if (panelTask) panelDrafts.set(panelTask, $('panel-input').value);
  const request = ++panelRequest;
  panelTask = id;
  panelData = null;
  $('panel-engine-title').textContent = '执行引擎';
  panelConnecting = true;
  markPanelTask();
  $('panel-input').value = panelDrafts.get(id) || '';
  ['panel-input', 'panel-send', 'panel-stop'].forEach((x) => ($(x).disabled = true));
  $('panel-messages').replaceChildren(node('p', '正在加载任务会话…', 'empty'));
  $('panel-context').textContent = '任务：' + id;
  $('panel-feedback').textContent = '';
  try {
    const task = await api('tasks/' + id);
    if (request !== panelRequest) return;
    const agent = task.agent_id;
    if ($('panel-agent').value && $('panel-agent').value !== agent) {
      $('panel-agent').value = '';
      filterPanelTasks();
    }
    if (!task.result.session_id) {
      $('panel-messages').replaceChildren(node('p', '此任务尚无执行引擎会话。', 'empty'));
      return;
    }
    const data = await api('panel/view', { id });
    if (request === panelRequest) renderPanel(data);
  } catch (e) {
    if (request === panelRequest) {
      $('panel-messages').replaceChildren(node('p', e.message, 'empty'));
    }
  } finally {
    if (request === panelRequest) panelConnecting = false;
  }
}

function renderPanel(d) {
  if (d.task_id !== panelTask) return;
  panelData = d;
  const name = d.engine_label;
  $('panel-engine-title').textContent = '执行引擎（' + name + '）';
  $('panel-context').textContent = '会话：' + d.session.id;
  const canSend = d.can_send;
  $('panel-input').disabled = !canSend;
  $('panel-send').disabled = !canSend;
  $('panel-stop').disabled = !d.can_interrupt;
  const box = $('panel-messages'),
    bottom = box.scrollHeight - box.scrollTop - box.clientHeight < 70;
  box.replaceChildren();
  if (!d.messages.length)
    box.append(node('p', d.can_send ? '暂无会话消息。' : '暂无已归档的对话内容。', 'empty'));
  d.messages.forEach((m) => {
    const article = node('article', '', 'chat-message ' + (m.type === 'user' ? 'user' : ''));
    article.append(node('strong', m.type === 'user' ? '你' : m.type === 'assistant' ? name : m.type));
    if (m.text) article.append(node('pre', m.text));
    for (const part of Array.isArray(m.content) ? m.content : []) {
      if (part.type === 'text') article.append(node('pre', part.text));
      else if (part.type === 'tool') {
        const detail = node('details');
        detail.append(
          node('summary', '工具 · ' + (part.name || '执行记录')),
          node('pre', JSON.stringify(part, null, 2)),
        );
        article.append(detail);
      }
    }
    if (m.error) article.append(node('div', JSON.stringify(m.error, null, 2), 'chat-error'));
    if (m.outcome) article.append(node('p', '执行结果：' + m.outcome));
    box.append(article);
  });
  if (bottom) box.scrollTop = box.scrollHeight;
}

async function pollPanel() {
  if (!panelTask || !panelData || panelConnecting || panelPolling) return;
  panelPolling = true;
  const id = panelTask,
    request = panelRequest;
  try {
    const d = await api('panel/view', { id });
    if (id === panelTask && request === panelRequest) renderPanel(d);
  } catch (e) {
    if (id === panelTask) $('panel-feedback').textContent = e.message;
  } finally {
    panelPolling = false;
  }
}

let panelAgents = [];
export function updateTitle(info) {
  if (!panelData && info.engine_id)
    $('panel-engine-title').textContent = '执行引擎（' + info.engine_label + '）';
}
export function enter(id) {
  if (id) connectPanel(id);
  return loadPanelTasks().catch((e) => ($('panel-feedback').textContent = e.message));
}
export function poll() {
  if (!operations.busy) return pollPanel();
}

export function init() {
  $('panel-search').oninput = filterPanelTasks;
  $('panel-refresh').onclick = () =>
    operations.run(async () => {
      await loadPanelTasks();
      await pollPanel();
    });
  $('panel-stop').onclick = () =>
    operations.run(async () => {
      await api('tasks/stop', { id: panelTask });
      await pollPanel();
    });
  $('panel-send').onclick = () =>
    operations.run(async () => {
      const id = panelTask,
        input = $('panel-input'),
        text = input.value;
      if (!text.trim()) throw Error('请输入消息');
      $('panel-send').disabled = true;
      try {
        await api('panel/send', { id, text });
        if (panelDrafts.get(id) === text) panelDrafts.delete(id);
        if (panelTask !== id) return;
        if (input.value === text) input.value = '';
        $('panel-feedback').textContent = '消息已提交，正在等待引擎反馈。';
      } finally {
        if (panelTask === id) await pollPanel();
      }
    });
  $('panel-input').onkeydown = (e) => {
    if (e.ctrlKey && e.key === 'Enter' && !$('panel-send').disabled) $('panel-send').click();
  };
  $('panel-agent').onchange = () => {
    filterPanelTasks();
    const row = [...$('panel-tasks').children].find(
      (li) => li.querySelector('button').dataset.id === panelTask,
    );
    if (panelTask && $('panel-agent').value && (!row || row.dataset.agent !== $('panel-agent').value)) {
      panelDrafts.set(panelTask, $('panel-input').value);
      panelTask = '';
      panelData = null;
      panelConnecting = false;
      ++panelRequest;
      ['panel-input', 'panel-send', 'panel-stop'].forEach((id) => ($(id).disabled = true));
      $('panel-input').value = '';
      $('panel-feedback').textContent = '';
      $('panel-context').textContent = '';
      $('panel-messages').replaceChildren(node('p', '请选择当前 Agent 的任务', 'empty'));
      markPanelTask();
    }
  };
}
