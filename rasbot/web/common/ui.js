export const uiLanguage = 'zh-CN';

export const $ = (id) => document.getElementById(id);

export async function confirmAction(dialog, action) {
  if (dialog.open) return false;
  dialog.returnValue = '';
  const closed = new Promise((resolve) => dialog.addEventListener('close', resolve, { once: true }));
  dialog.showModal();
  await closed;
  return dialog.returnValue === action;
}

export function option(select, value, label, disabled = false) {
  const o = document.createElement('option');
  o.value = value;
  o.textContent = label;
  o.disabled = disabled;
  select.append(o);
}

export function dialogToast(id) {
  const element = $(id);
  let timer;
  function clear() {
    clearTimeout(timer);
    if (element.matches(':popover-open')) element.hidePopover();
    element.textContent = '';
  }
  function show(text, duration) {
    clear();
    element.textContent = text;
    if (element.hasAttribute('popover')) element.showPopover();
    timer = setTimeout(clear, duration);
  }
  element.closest('dialog').addEventListener('close', clear);
  return { show, clear };
}

let settingsToastTimer;

export function settingsToast(text, duration = 1000) {
  clearTimeout(settingsToastTimer);
  $('settings-toast').textContent = text;
  settingsToastTimer = setTimeout(() => ($('settings-toast').textContent = ''), duration);
}

export function showPageMessage(text) {
  const notice = document.createTextNode(text);
  $('message').replaceChildren(notice);
  setTimeout(() => notice.remove(), 3000);
}

// A pending action blocks duplicate clicks on its own page only.
export function pageActions() {
  let active;
  async function run(fn, controller) {
    if (active) return;
    const action = { controller };
    active = action;
    $('message').textContent = '';
    try {
      await fn(controller?.signal);
    } catch (e) {
      if (!controller?.signal.aborted) showPageMessage('操作未完成：' + e.message);
    } finally {
      if (active === action) active = null;
    }
  }
  return {
    get busy() {
      return !!active;
    },
    run: (fn) => run(fn),
    read: (fn) => run(fn, new AbortController()),
    cancelRead() {
      // Release the page immediately, without interrupting task commands.
      if (!active?.controller) return;
      active.controller.abort();
      active = null;
    },
  };
}

export function node(tag, text, cls) {
  const n = document.createElement(tag);
  n.textContent = text || '';
  if (cls) n.className = cls;
  return n;
}

export function recordTable(labels, extraClass = '') {
  const table = node('table', '', 'evo-reports ' + extraClass);
  const head = table.createTHead().insertRow();
  for (const label of labels) {
    const th = node('th', label);
    th.scope = 'col';
    head.append(th);
  }
  table.createTBody();
  return table;
}

export function recordRow(table, label, values, section = table.tBodies[0]) {
  const row = section.insertRow();
  const th = node('th', label);
  th.scope = 'row';
  row.append(th);
  for (const value of values) {
    const cell = row.insertCell();
    cell.dataset.label = table.tHead.rows[0].cells[cell.cellIndex].textContent;
    cell.append(value);
  }
  return row;
}

export function recordDetails(key, title, cls) {
  const details = node('details', '', cls);
  details.dataset.section = key;
  details.append(node('summary', title));
  return details;
}

export function recordFields(fields) {
  const list = node('dl', '', 'evo-fields');
  for (const [label, value] of fields) list.append(node('dt', label), node('dd', value));
  return list;
}

export function recordLog(events, description) {
  const list = node('div', '', 'evo-log');
  for (const event of events) {
    const item = node('div');
    item.append(
      node('span', description(event)),
      node('small', new Date(event.time).toLocaleString(uiLanguage)),
    );
    list.append(item);
  }
  return list;
}

export function improvementGoal(text) {
  const goal = node('p', '', 'version-goal');
  goal.append(node('strong', '改进目标：'), node('span', text));
  return goal;
}

export function populateAgentFilter(id, agents) {
  const select = $(id),
    value = select.value;
  select.replaceChildren();
  option(select, '', '全部 Agents');
  for (const a of agents)
    option(select, a.id, a.name + (!a.available && a.available !== undefined ? '（未接入）' : ''));
  if ([...select.options].some((o) => o.value === value)) select.value = value;
}

export function operatorName(slug, title) {
  return slug?.startsWith('ops-') ? slug : title || slug || '未记录';
}

export function populateAgentPicker(id, agents) {
  const select = $(id),
    selected = select.value;
  select.replaceChildren();
  for (const agent of agents) {
    option(
      select,
      agent.id,
      agent.name + (!agent.available ? '（未接入）' : ''),
      !agent.available || (id === 'evo-agent' && !agent.evolution),
    );
  }
  if ([...select.options].some((o) => o.value === selected && !o.disabled)) select.value = selected;
}
