export async function api(path, data, signal) {
  const r = await fetch(
    '/api/' + path,
    data
      ? {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-RASBot-Token': document.querySelector('meta[name=rasbot-token]').content,
          },
          body: JSON.stringify(data),
        }
      : { signal },
  );
  const b = await r.json();
  if (!r.ok) throw Error(b.error || r.status);
  return b;
}

let agents;

export async function loadState(signal) {
  const snapshot = await api('state', undefined, signal);
  agents = snapshot.agents;
  return snapshot;
}

export async function loadAgents() {
  return agents ?? (await loadState()).agents;
}
