"""Model selection preferences for engine sessions."""
import json
from .catalog import ENGINES


def model_preferences(store, engine_id):
    if not engine_id:
        return {}
    path = store.root / ENGINES[engine_id].preferences_file
    return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}


def model_selection(store, engine_id):
    return model_preferences(store, engine_id).get('model')


def evolution_model(store, client, requested=None):
    """Resolve the selected model once for this evolution run."""
    prefs = model_preferences(store, client.engine_id) if requested is None else {}
    selected = prefs.get('model') if requested is None else requested
    if selected is None:
        try:
            selected = client.current_model()
            if not any(m['providerID'] == selected['providerID'] and m['id'] == selected['id'] for m in client.models()):
                raise ValueError('执行引擎当前使用的模型不可用，请检查供应商连接，或在平台设置中选择其他模型。')
        except RuntimeError as error:
            raise ValueError('无法读取执行引擎当前使用的模型，请在平台设置中检查连接后重试。') from error
    if prefs.get('reasoning_effort') is not None:
        selected = {**selected, 'reasoning_effort': prefs['reasoning_effort']}
    if (not isinstance(selected, dict) or set(selected) not in ({'id', 'providerID'}, {'id', 'providerID', 'reasoning_effort'})
            or not all(isinstance(v, str) and v.strip() for v in selected.values())):
        raise ValueError('模型设置无效，请在平台设置中重新选择模型。')
    return dict(selected)


def save_model(store, client, model, reasoning_effort=None):
    if model is not None:
        if not isinstance(model, dict) or set(model) != {'id', 'providerID'}:
            raise ValueError('Invalid model selection')
        if not any(m['id'] == model['id'] and m['providerID'] == model['providerID']
                   for m in client.models()):
            raise ValueError('Selected model is unavailable')
    if reasoning_effort is not None and (not isinstance(reasoning_effort, str) or not reasoning_effort
            or reasoning_effort not in [v['value'] for v in client.reasoning_options(model)]):
        raise ValueError('当前模型不支持所选推理强度')
    preferences = {'model': model, 'reasoning_effort': reasoning_effort}
    path = store.root / ENGINES[client.engine_id].preferences_file
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(preferences), encoding='utf-8')
    temp.replace(path)
    return preferences


def apply_model(store, client, session_id):
    prefs = model_preferences(store, client.engine_id)
    model = prefs.get('model')
    if prefs.get('reasoning_effort') is not None:
        model = {**(model or client.current_model()), 'reasoning_effort': prefs['reasoning_effort']}
    if model:
        client.set_model(session_id, model)
    return model
