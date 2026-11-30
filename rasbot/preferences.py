"""Model selection preferences for engine sessions."""
import json
from .engines.catalog import ENGINES


def model_selection(store, engine_id):
    if not engine_id:
        return None
    path = store.root / ENGINES[engine_id].preferences_file
    return json.loads(path.read_text(encoding='utf-8')).get('model') if path.exists() else None


def evolution_model(store, client, requested=None):
    """Resolve the selected model once for this evolution run."""
    selected = requested if requested is not None else model_selection(store, client.engine_id)
    if selected is not None:
        if (not isinstance(selected, dict) or set(selected) != {'id', 'providerID'}
                or not all(isinstance(v, str) and v.strip() for v in selected.values())):
            raise ValueError('模型设置无效，请在平台设置中重新选择模型。')
        return dict(selected)
    try:
        resolved = client.current_model()
        provider, identity = resolved['providerID'], resolved['id']
        if not any(m['providerID'] == provider and m['id'] == identity for m in models(client)):
            raise ValueError('执行引擎当前使用的模型不可用，请检查供应商连接，或在平台设置中选择其他模型。')
        return {'providerID': provider, 'id': identity}
    except RuntimeError as error:
        raise ValueError('无法读取执行引擎当前使用的模型，请在平台设置中检查连接后重试。') from error


def models(client):
    return client.models()


def save_model(store, client, model):
    if model is not None:
        if not isinstance(model, dict) or set(model) != {'id', 'providerID'}:
            raise ValueError('Invalid model selection')
        if not any(m['id'] == model['id'] and m['providerID'] == model['providerID']
                   for m in models(client)):
            raise ValueError('Selected model is unavailable')
    path = store.root / ENGINES[client.engine_id].preferences_file
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps({'model': model}), encoding='utf-8')
    temp.replace(path)
    return {'model': model}


def apply_model(store, client, session_id):
    model = model_selection(store, client.engine_id)
    if model:
        client.set_model(session_id, model)
    return model
