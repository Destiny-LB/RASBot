import * as dashboard from './pages/dashboard.js';
import * as evolution from './pages/evolution.js';
import * as versions from './pages/versions.js';
import * as engines from './pages/engines.js';
import * as settings from './pages/settings.js';
import { api, loadState } from './api.js';
import { initPreferences, readPreference, savePreference } from './common/preferences.js';
import { $, node, operatorName, settingsToast } from './common/ui.js';
import { taskStateLabel } from './common/status.js';
import { navigate, startRouter } from './router.js';

async function refreshEngineStatus() {
  let info;
  try {
    info = await api('engine');
  } catch (e) {
    info = { connected: false };
  }
  engines.updateTitle(info);
  document.querySelectorAll('.execution-engine-status').forEach((el) => {
    el.textContent = info.connected ? '执行引擎已连接' : '执行引擎未连接';
    el.removeAttribute('title');
  });
}

let notificationStates = null,
  notificationBusy = false;

const noticeStates = new Set(['succeeded', 'failed']);

function taskNotice(task) {
  if (readPreference('rasbot.notifications', 'off') === 'off') return;
  const text = operatorName(task.slug, task.title) + ' · ' + taskStateLabel(task.state);
  const open = () => {
    navigate('#dashboard', task.id);
  };
  const card = document.createElement('div');
  card.append(document.createTextNode(text));
  const view = node('button', '查看');
  view.onclick = open;
  const close = node('button', '×');
  close.setAttribute('aria-label', '关闭');
  close.onclick = () => card.remove();
  card.append(view, close);
  $('task-alerts').append(card);
  while ($('task-alerts').children.length > 4) $('task-alerts').firstChild.remove();
  if (
    readPreference('rasbot.notifications', 'off') === 'desktop' &&
    'Notification' in window &&
    Notification.permission === 'granted'
  ) {
    try {
      const n = new Notification('RASBot · ' + '任务更新', { body: text, tag: task.id });
      n.onclick = () => {
        window.focus();
        open();
        n.close();
      };
    } catch {}
  }
}

async function checkNotifications() {
  if (notificationBusy || readPreference('rasbot.notifications', 'off') === 'off') return;
  notificationBusy = true;
  try {
    const snapshot = await loadState();
    if (notificationStates === null) {
      notificationStates = new Map(snapshot.tasks.map((t) => [t.id, t.state]));
      return;
    }
    for (const task of snapshot.tasks) {
      if (notificationStates.get(task.id) !== task.state && noticeStates.has(task.state)) taskNotice(task);
      notificationStates.set(task.id, task.state);
    }
  } catch {
  } finally {
    notificationBusy = false;
  }
}

$('task-notifications').onchange = async (e) => {
  const select = e.target;
  const previous = readPreference('rasbot.notifications', 'off');
  select.disabled = true;
  try {
    if (
      select.value === 'desktop' &&
      (!('Notification' in window) || (await Notification.requestPermission()) !== 'granted')
    ) {
      select.value = previous;
      settingsToast('浏览器未允许桌面通知，请选择页面内通知。');
      return;
    }
    savePreference('rasbot.notifications', select.value);
    notificationStates = null;
    await checkNotifications();
  } finally {
    select.disabled = false;
  }
};

function boot() {
  initPreferences();
  refreshEngineStatus();
  setInterval(() => {
    if (!document.hidden) refreshEngineStatus();
  }, 5000);
  dashboard.init(engines.forgetTask);
  engines.init();
  settings.init(refreshEngineStatus);
  versions.init();
  evolution.init();
  startRouter({
    '#dashboard': { id: 'dashboard', page: dashboard },
    '#evaluation-panel': { id: 'evaluation-panel', page: evolution },
    '#version-panel': { id: 'version-panel', page: versions },
    '#execution-engine': { id: 'execution-engine-page', page: engines, interval: 4000 },
    '#settings': { id: 'settings-page', page: settings },
  });
  setInterval(checkNotifications, 8000);
  checkNotifications();
}
boot();
