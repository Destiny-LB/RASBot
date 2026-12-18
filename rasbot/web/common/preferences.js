import { $ } from './ui.js';

export function readPreference(key, fallback) {
  try {
    return localStorage.getItem(key) || fallback;
  } catch {
    return fallback;
  }
}

export function savePreference(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {}
}

const colorScheme = matchMedia('(prefers-color-scheme: dark)');

function applyTheme() {
  const choice = readPreference('rasbot.theme', 'system');
  document.documentElement.dataset.theme =
    choice === 'system' ? (colorScheme.matches ? 'dark' : 'light') : choice;
}

export function initPreferences() {
  colorScheme.addEventListener('change', applyTheme);
  $('display-theme').onchange = (e) => {
    savePreference('rasbot.theme', e.target.value);
    applyTheme();
  };
}
