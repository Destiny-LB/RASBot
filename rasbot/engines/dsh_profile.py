"""Use the desktop model route when the ACP profile has no overrides of its own."""
import json
import os
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml


@contextmanager
def model_patch(home):
    explicit = os.environ.get('RASBOT_DSH_PATCH')
    if explicit:
        yield Path(explicit)
        return
    acp = home/'profiles/acp/cordis.patch.yml'
    desktop = home/'profiles/desktop/cordis.patch.yml'
    if not desktop.is_file() or (acp.is_file() and yaml.safe_load(acp.read_bytes())):
        yield None
        return
    entries = {entry.get('name'): entry.get('config', {}) for entry in
               (yaml.safe_load(desktop.read_bytes()) or []) if isinstance(entry, dict)}
    selection = entries.get('@deepseek-ai/dsh-agent-default-model', {})
    provider, model = selection.get('provider'), selection.get('model')
    if not provider or not model:
        yield None
        return
    layers = []
    routes = entries.get('@deepseek-ai/dsh-llm-pi-ai', {}).get('providers', {})
    if provider in routes:
        route = routes[provider]
        config = {k: route[k] for k in ('models','apiKeyEnv','baseURL','api','displayName') if k in route}
        layers.append(dict(id='llm-pi-ai',name='@deepseek-ai/dsh-llm-pi-ai',
                           config={'providers': {provider: config}}))
    choice = dict(provider=provider,model=model)
    layers.extend([dict(id='agent-default-model',name='@deepseek-ai/dsh-agent-default-model',config=choice),
                   dict(id='acp',name='@deepseek-ai/dsh-acp',config=choice)])
    with TemporaryDirectory(prefix='rasbot-dsh-settings-') as directory:
        path = Path(directory)/'model.json'
        path.write_text(json.dumps(layers),encoding='utf8')
        yield path
