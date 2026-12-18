import { $ } from './common/ui.js';

let nextTask;
export function navigate(hash, taskId) {
  nextTask = taskId;
  if (location.hash === hash) switchView();
  else location.hash = hash;
}
export function routeParam(hash, key) {
  const [page, query] = location.hash.split('?');
  return page === hash ? new URLSearchParams(query).get(key) : null;
}
let current, timer;
const navButtons = document.querySelectorAll('aside nav button[data-route]');
let routes;
function switchView() {
  const hash = location.hash.split('?')[0];
  const route = Object.hasOwn(routes, hash) ? hash : '#dashboard';
  clearInterval(timer);
  current?.leave?.();
  for (const [key, item] of Object.entries(routes)) $(item.id).hidden = key !== route;
  for (const button of navButtons) {
    const active = button.dataset.route === route;
    button.classList.toggle('active', active);
    if (active) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  }
  window.scrollTo({ top: 0, behavior: 'instant' });
  const { page, interval = 5000 } = routes[route];
  current = page;
  const id = nextTask;
  nextTask = undefined;
  page.enter(id);
  if (page.poll)
    timer = setInterval(() => {
      if (!document.hidden) page.poll();
    }, interval);
}
export function startRouter(pages) {
  routes = pages;
  for (const button of navButtons) {
    button.addEventListener('click', () => {
      if (location.hash !== button.dataset.route) navigate(button.dataset.route);
    });
  }
  window.addEventListener('hashchange', switchView);
  switchView();
}
