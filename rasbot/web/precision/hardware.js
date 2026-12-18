import { $, dialogToast, settingsToast } from '../common/ui.js';
import { api } from '../api.js';

let hwSetupActive = false,
  hwBusy = false,
  hwConnected = null,
  hwRefreshId = 0;

function renderHwButtons() {
  $('hw-edit').disabled = hwBusy || hwConnected !== false;
  $('hw-off').disabled = hwBusy || setupStarting || hwSetupActive || hwConnected !== true;
  $('hw-connect').disabled = hwBusy;
  $('hw-save').disabled = hwBusy;
}

const hwRoles = { npu: 'NPU', gpu: 'GPU', jump: '跳板机' };

let setupStarting = false;

export async function hwRefresh() {
  const refreshId = ++hwRefreshId;
  const d = await api('settings/hardware'),
    all = d.all_connected;
  if (refreshId !== hwRefreshId) return d;
  hwConnected = Object.values(d.connected).some(Boolean);
  const r = d.run,
    active = ['configuring', 'cancelling', 'smoke'].includes(r.state);
  hwSetupActive = active;
  renderHwButtons();
  const configurationPassed = r.configuration_passed;
  const configurationState = configurationPassed
    ? '配置已通过'
    : {
        configuring: r.reason || (r.repair_prompt ? '正在修复环境' : '正在配置环境'),
        cancelling: r.reason || '正在确认配置会话停止',
        cancelled: r.reason || '配置已取消',
        inconclusive: r.reason || '配置结果未确认',
        failed: '配置失败',
      }[r.state] || '尚未开始';
  const smokeState =
    {
      configured: '待启动',
      smoke: '正在运行 Expm1',
      ready: '冒烟通过',
      failed: configurationPassed ? '冒烟失败' : '未启动',
    }[r.state] || (all ? '待启动，启动时检查队列' : '等待连接精度测试环境');
  $('hw-configuration-state').textContent =
    configurationPassed && r.queue_role
      ? configurationState + ' · ' + hwRoles[r.queue_role]
      : configurationState;
  $('hw-smoke-state').textContent = smokeState;
  $('hw-configuration-state').dataset.tone = configurationPassed
    ? 'done'
    : r.state === 'failed'
      ? 'error'
      : r.state === 'configuring'
        ? 'active'
        : '';
  $('hw-smoke-state').dataset.tone =
    r.state === 'ready'
      ? 'done'
      : configurationPassed && r.state === 'failed'
        ? 'error'
        : r.state === 'smoke'
          ? 'active'
          : '';
  const cancelling = ['configuring', 'cancelling'].includes(r.state);
  $('hw-run').dataset.action = cancelling ? 'cancel' : 'configure';
  $('hw-run').textContent = cancelling ? '取消配置' : '开始配置';
  $('hw-run').disabled = setupStarting || (cancelling ? r.state === 'cancelling' : !all || active);
  $('hw-smoke').disabled = setupStarting || !all || active;
  $('hw-run').classList.toggle('primary', !configurationPassed && !active && !$('hw-run').disabled);
  $('hw-smoke').classList.toggle('primary', r.state !== 'ready' && !$('hw-smoke').disabled);
  return d;
}

function renderHardwareRows(nodes) {
  $('hw-rows').replaceChildren();
  for (const [role, label] of Object.entries(hwRoles)) {
    const tr = document.createElement('tr'),
      optional = role === 'jump',
      node = nodes[role],
      inputs = {};
    const name = document.createElement(optional ? 'label' : 'span');
    name.className = 'hw-node';
    let toggle;
    if (optional) {
      toggle = document.createElement('input');
      toggle.type = 'checkbox';
      toggle.name = 'use-jump';
      toggle.checked = Boolean(node);
      toggle.setAttribute('aria-label', '使用跳板机');
      name.append(toggle);
    } else {
      const mark = document.createElement('span');
      mark.className = 'hw-required';
      mark.setAttribute('aria-hidden', 'true');
      const hint = document.createElement('span');
      hint.className = 'sr-only';
      hint.textContent = '必选节点 ';
      name.append(mark, hint);
    }
    name.append(label);
    tr.insertCell().append(name);
    for (const key of ['host', 'port', 'user', 'password']) {
      const input = (inputs[key] = document.createElement('input')),
        cell = tr.insertCell();
      input.name = role + '-' + key;
      input.setAttribute('aria-label', label + ' ' + key);
      input.type = key === 'password' ? 'password' : key === 'port' ? 'number' : 'text';
      input.required = key !== 'password';
      input.value = node?.[key] ?? { host: '', port: 22, user: 'root', password: '' }[key];
      if (key !== 'password') {
        cell.append(input);
        continue;
      }
      const wrap = document.createElement('div'),
        eye = document.createElement('button');
      wrap.className = 'hw-password';
      eye.className = 'hw-eye';
      eye.type = 'button';
      eye.innerHTML =
        '<svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12Z"/><circle cx="12" cy="12" r="3"/><path class="slash" d="m3 3 18 18"/></svg>';
      // Keep the display-only value out of both SSH and saved credential payloads.
      let hasFocused = false;
      input.addEventListener('focus', () => {
        hasFocused = true;
        if (input.dataset.savedMask) {
          input.value = '';
          delete input.dataset.savedMask;
        }
        refresh();
      });
      input.addEventListener('input', () => {
        delete input.dataset.savedMask;
      });
      function refresh() {
        const enabled = !optional || toggle.checked;
        for (const field of Object.values(inputs)) field.disabled = !enabled;
        const saved =
          node?.password_saved &&
          inputs.host.value.trim() === node.host &&
          Number(inputs.port.value) === Number(node.port) &&
          inputs.user.value.trim() === node.user;
        if (input.dataset.savedMask && !saved) {
          input.value = '';
          delete input.dataset.savedMask;
        }
        if (saved && !hasFocused && !input.value) {
          input.value = '000000';
          input.dataset.savedMask = '1';
        }
        input.placeholder = '输入密码';
        input.title = saved ? '密码已保存，输入新密码可替换' : '输入 SSH 密码';
        if (!hasFocused) input.type = 'password';
        eye.disabled = !enabled || !hasFocused;
        const visible = input.type === 'text';
        eye.title =
          eye.disabled && saved ? '已保存的密码不可查看' : visible ? '隐藏本次输入' : '显示本次输入';
        eye.setAttribute('aria-label', label + '：' + eye.title);
        eye.setAttribute('aria-pressed', String(visible));
        eye.querySelector('.slash').style.display = visible ? '' : 'none';
      }
      tr.addEventListener('input', refresh);
      eye.onclick = () => {
        input.type = input.type === 'text' ? 'password' : 'text';
        refresh();
      };
      if (optional) toggle.onchange = refresh;
      wrap.append(input, eye);
      cell.append(wrap);
      refresh();
    }
    $('hw-rows').append(tr);
  }
}

const hwSavedToast = dialogToast('hw-saved-toast');

async function runSetupAction(action) {
  if (setupStarting) return;
  setupStarting = true;
  renderHwButtons();
  for (const id of ['hw-run', 'hw-smoke']) {
    const button = $(id);
    button.disabled = true;
    button.classList.remove('primary');
  }
  let error = '';
  try {
    await api('settings/hardware/' + action, {});
  } catch (e) {
    error = e.message;
  } finally {
    setupStarting = false;
    try {
      await hwRefresh();
    } catch (e) {
      error = error || e.message;
    }
    if (error) $(action === 'smoke' ? 'hw-smoke-state' : 'hw-configuration-state').textContent = error;
  }
}

export function initHardware() {
  $('hw-edit').onclick = async () => {
    try {
      const d = await hwRefresh();
      if (Object.values(d.connected).some(Boolean)) return;
      $('hw-error').textContent = '';
      renderHardwareRows(d.nodes);
      $('hw-dialog').showModal();
    } catch (e) {
      settingsToast(e.message);
    }
  };
  $('hw-form').addEventListener('input', hwSavedToast.clear);
  $('hw-cancel').onclick = () => $('hw-dialog').close();
  $('hw-dialog').onclose = () => {
    $('hw-rows').replaceChildren();
  };
  $('hw-form').onsubmit = async (e) => {
    e.preventDefault();
    if (hwBusy) return;
    hwBusy = true;
    renderHwButtons();
    const op = e.submitter === $('hw-save') ? 'save' : 'connect',
      nodes = {};
    for (const r of Object.keys(hwRoles)) {
      if (r === 'jump' && !$('hw-form').elements['use-jump'].checked) continue;
      nodes[r] = {};
      for (const k of ['host', 'port', 'user', 'password']) {
        const field = $('hw-form').elements[r + '-' + k];
        nodes[r][k] = field.dataset.savedMask ? '' : field.value;
      }
    }
    let saved = false;
    try {
      hwSavedToast.clear();
      $('hw-error').textContent = '正在保存配置…';
      const profile = await api('settings/hardware/save', { nodes });
      saved = true;
      if (op === 'save') {
        renderHardwareRows(profile.nodes);
        $('hw-error').textContent = '';
        hwSavedToast.show('配置已保存', 2200);

        return;
      }
      $('hw-error').textContent = '配置已保存，正在连接…';
      await api('settings/hardware/connect', { nodes });
      $('hw-dialog').close();
      await hwRefresh();
      settingsToast('配置已保存，环境已连接');
    } catch (err) {
      $('hw-error').textContent = (saved ? '配置已保存。' : '') + err.message;
    } finally {
      hwBusy = false;
      renderHwButtons();
    }
  };
  $('hw-off').onclick = async () => {
    const dialog = $('hw-disconnect-dialog');
    if ($('hw-off').disabled || dialog.open) return;
    dialog.returnValue = '';
    const closed = new Promise((resolve) => dialog.addEventListener('close', resolve, { once: true }));
    dialog.showModal();
    await closed;
    if (dialog.returnValue !== 'disconnect' || $('hw-off').disabled) return;
    hwBusy = true;
    renderHwButtons();
    try {
      await api('settings/hardware/disconnect', {});
      await hwRefresh();
    } catch (e) {
      settingsToast(e.message);
    } finally {
      hwBusy = false;
      renderHwButtons();
    }
  };
  $('hw-open-setup').onclick = async () => {
    const dialog = $('hw-setup-dialog');
    if (!dialog.open) dialog.showModal();
    try {
      await hwRefresh();
    } catch (e) {
      $('hw-configuration-state').textContent = e.message;
    }
  };
  $('hw-run').onclick = () => runSetupAction($('hw-run').dataset.action);
  $('hw-smoke').onclick = () => runSetupAction('smoke');
}
