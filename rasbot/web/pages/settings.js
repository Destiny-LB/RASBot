import { api } from '../api.js';
import { $, node, option, settingsToast } from '../common/ui.js';
import { readPreference } from '../common/preferences.js';
import { hwRefresh, initHardware } from '../precision/hardware.js';

let modelSettings,
  settingsRequest = 0;

async function loadSettings(probe = true) {
  const request = ++settingsRequest;
  const config = probe ? await api('settings/probe', {}) : await api('settings?models=1');
  if (request !== settingsRequest) return;
  refreshExecutionEngineSelector(config);
  loadModels(config);
  $('display-theme').value = readPreference('rasbot.theme', 'system');
  $('task-notifications').value = readPreference('rasbot.notifications', 'off');
  await hwRefresh();
}

function refreshExecutionEngineSelector(config) {
  const selector = $('execution-engine-select');
  const available = config.engines.some((engine) => engine.available);
  selector.replaceChildren();
  if (!config.engine_id) option(selector, '', available ? '请选择执行引擎' : '无可用执行引擎', true);
  for (const engine of config.engines) {
    const label = engine.label + (engine.available ? '（可用）' : '（不可用）');
    option(selector, engine.id, label, !engine.available);
  }
  selector.value = config.engine_id;
  selector.disabled = !!config.blocked;
  selector.title = config.blocked || '';
  $('execution-engine-selection-state').textContent =
    config.blocked || selector.selectedOptions[0]?.textContent || '';
}

function closeModelMenu() {
  $('model-menu').hidden = true;
  $('model-toggle').setAttribute('aria-expanded', 'false');
  $('model-search').removeAttribute('aria-activedescendant');
}

function syncModelPicker() {
  const select = $('model-selection'),
    toggle = $('model-toggle');
  closeModelMenu();
  toggle.disabled = select.disabled;
  toggle.textContent = select.selectedOptions[0]?.textContent || '跟随当前执行引擎';
  toggle.title = toggle.textContent;
}

function activeModel(item) {
  const list = $('model-results'),
    search = $('model-search');
  list.querySelector('.active')?.classList.remove('active');
  if (item) {
    item.classList.add('active');
    search.setAttribute('aria-activedescendant', item.id);
    item.scrollIntoView({ block: 'nearest' });
  } else search.removeAttribute('aria-activedescendant');
}

function renderModelResults() {
  const select = $('model-selection'),
    list = $('model-results'),
    query = $('model-search').value.trim().toLowerCase();
  list.replaceChildren();
  for (const o of select.options) {
    const model = o.value ? JSON.parse(o.value) : {};
    if (![o.text, model.id, model.providerID].some((v) => v?.toLowerCase().includes(query))) continue;
    const item = node('div', o.text);
    item.id = 'model-option-' + o.index;
    item.setAttribute('role', 'option');
    item.setAttribute('aria-selected', String(o.selected));
    item.setAttribute('aria-disabled', String(o.disabled));
    item.onclick = () => {
      if (o.disabled || select.disabled) return;
      const changed = select.value !== o.value;
      select.value = o.value;
      syncModelPicker();
      $('model-toggle').focus();
      if (changed) select.dispatchEvent(new Event('change'));
    };
    list.append(item);
  }
  $('model-empty').hidden = !!list.childElementCount;
  activeModel(
    list.querySelector('[aria-selected=true]:not([aria-disabled=true])') ||
      list.querySelector('[aria-disabled=false]'),
  );
}

function openModelMenu() {
  $('model-menu').hidden = false;
  $('model-toggle').setAttribute('aria-expanded', 'true');
  $('model-search').value = '';
  $('model-search').focus();
  renderModelResults();
}

function loadModels(config) {
  modelSettings = config;
  const select = $('model-selection');
  select.replaceChildren();
  option(select, '', '跟随当前执行引擎');
  select.disabled = !config.models.length;
  for (const model of config.models) {
    const name = model.name || model.id;
    const qualified =
      name.includes(' / ') || name.toLowerCase().startsWith(model.providerID.toLowerCase() + '/');
    const label = qualified ? name : model.providerID + ' / ' + name;
    option(select, JSON.stringify({ id: model.id, providerID: model.providerID }), label);
  }
  const saved = config.model
    ? JSON.stringify({ id: config.model.id, providerID: config.model.providerID })
    : '';
  if (saved && ![...select.options].some((item) => item.value === saved)) {
    option(select, saved, config.model.providerID + ' / ' + config.model.id + ' （模型不可用）', true);
  }
  select.value = saved;
  syncModelPicker();
  const effort = $('reasoning-effort');
  const levels = config.reasoning_options.filter((level) => level.value !== '');
  effort.replaceChildren();
  let hint = config.models.length ? '当前模型未提供可选档位' : '无可用模型';
  if (config.reasoning_error) hint = '推理强度读取失败';
  option(effort, '', levels.length ? '跟随执行引擎' : hint);
  for (const level of levels) option(effort, level.value, level.name);
  if (config.reasoning_effort && !levels.some((level) => level.value === config.reasoning_effort)) {
    option(effort, config.reasoning_effort, config.reasoning_effort + '（不可用）', true);
  }
  effort.value = config.reasoning_effort || '';
  effort.disabled = !levels.length && !config.reasoning_effort;
  effort.title = config.reasoning_error || '';
}

async function saveModelSettings(event) {
  const request = ++settingsRequest,
    previous = modelSettings;
  const model = $('model-selection'),
    effort = $('reasoning-effort');
  model.disabled = effort.disabled = true;
  syncModelPicker();
  try {
    const config = await api('settings/model', {
      engine_id: previous.engine_id,
      model: model.value ? JSON.parse(model.value) : null,
      reasoning_effort: event.target === model ? null : effort.value || null,
    });
    if (request === settingsRequest) loadModels(config);
  } catch (error) {
    if (request === settingsRequest) {
      loadModels(previous);
      settingsToast(error.message);
    }
  }
}

export function enter() {
  return loadSettings().catch((e) => settingsToast(e.message));
}
export async function poll() {
  await hwRefresh().catch(() => {});
  if (document.activeElement !== $('execution-engine-select'))
    await api('settings')
      .then(refreshExecutionEngineSelector)
      .catch(() => {});
}

export function init(refreshEngineStatus) {
  $('execution-engine-select').onchange = async function () {
    ++settingsRequest;
    this.disabled = true;
    $('model-selection').disabled = $('reasoning-effort').disabled = true;
    syncModelPicker();
    try {
      await api('settings/engine', { engine_id: this.value });
    } catch (e) {
      settingsToast(e.message);
    } finally {
      await loadSettings(false);
      await refreshEngineStatus();
    }
  };
  $('model-toggle').onclick = () => {
    if ($('model-menu').hidden) openModelMenu();
    else closeModelMenu();
  };
  $('model-results').onmousedown = (e) => e.preventDefault();
  $('model-search').oninput = renderModelResults;
  $('model-search').onkeydown = (e) => {
    if (e.isComposing) return;
    const list = $('model-results'),
      items = [...list.querySelectorAll('[aria-disabled=false]')],
      i = items.indexOf(list.querySelector('.active'));
    if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
      e.preventDefault();
      activeModel(items[Math.max(0, Math.min(items.length - 1, i + (e.key === 'ArrowDown' ? 1 : -1)))]);
    }
    if (e.key === 'Enter') {
      e.preventDefault();
      items[i]?.click();
    }
    if (e.key === 'Escape') {
      e.preventDefault();
      closeModelMenu();
      $('model-toggle').focus();
    }
  };
  document.addEventListener('pointerdown', (e) => {
    if (!$('model-picker').contains(e.target)) closeModelMenu();
  });
  $('model-picker').addEventListener('focusout', (e) => {
    if (!$('model-picker').contains(e.relatedTarget)) closeModelMenu();
  });
  $('model-selection').onchange = $('reasoning-effort').onchange = saveModelSettings;
  initHardware();
}
