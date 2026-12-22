"""Translation key management. The web interface receives metadata only."""
import secrets


_POOLS = {
    'openai': ('openai_keys', 'primary_key', ('sk-',), 'OpenAI API key 格式無效'),
    'gemini': ('gemini_keys', 'primary_gemini_key', ('AIza', 'AQ.'), 'Gemini API key 格式無效'),
}


def _pool_spec(provider):
    if provider not in _POOLS:
        raise ValueError('Invalid key provider')
    return _POOLS[provider]


def config(data):
    value = data.setdefault('translation', {})
    value.setdefault('openai_keys', [])
    value.setdefault('primary_key', '')
    value.setdefault('gemini_keys', [])
    value.setdefault('primary_gemini_key', '')
    return value


def selected(data, provider='openai'):
    pool = config(data)
    keys_field, primary_field, _, _ = _pool_spec(provider)
    ordered = sorted(pool[keys_field], key=lambda item: item['id'] != pool[primary_field])
    return [item['key'] for item in ordered if item.get('enabled') and item.get('key')][:2]


def summary(data, provider='openai'):
    pool = config(data)
    keys_field, primary_field, _, _ = _pool_spec(provider)
    return [{'id': item['id'], 'label': item['label'], 'enabled': item['enabled'],
             'primary': item['id'] == pool[primary_field]} for item in pool[keys_field]]


def by_id(data, provider, key_id):
    pool = config(data)
    keys_field, _, _, _ = _pool_spec(provider)
    item = next((item for item in pool[keys_field] if item['id'] == key_id), None)
    if not item or not item.get('key'):
        raise ValueError('找不到金鑰')
    return {'id': item['id'], 'label': item['label'], 'enabled': item['enabled'], 'key': item['key']}


def _text(request, field, limit):
    value = request.get(field, '')
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError('設定格式無效')
    value = value.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError('設定格式無效')
    return value


def edit(data, request):
    value = config(data)
    provider = _text(request, 'provider', 16) or 'openai'
    keys_field, primary_field, prefix, format_error = _pool_spec(provider)
    items = value[keys_field]
    action = request.get('action')
    key_id = _text(request, 'id', 64)
    item = next((item for item in items if item['id'] == key_id), None)
    if action == 'save':
        label = _text(request, 'label', 60)
        key = _text(request, 'key', 2048)
        if not label or (key_id and item is None):
            raise ValueError('請提供名稱並選擇有效金鑰')
        if key and (not key.startswith(prefix) or any(ch.isspace() for ch in key)):
            raise ValueError(format_error)
        if item is None:
            if not key or len(items) >= 32:
                raise ValueError('新增時須提供 API key；最多 32 組')
            item = {'id': secrets.token_hex(12), 'label': label, 'key': key, 'enabled': True}
            items.append(item)
            if not value[primary_field]:
                value[primary_field] = item['id']
        else:
            item['label'] = label
            if key:
                item['key'] = key
    elif action in ('enable', 'disable', 'delete', 'primary'):
        if item is None:
            raise ValueError('找不到金鑰')
        if action == 'primary':
            if not item['enabled']:
                raise ValueError('請先啟用金鑰')
            value[primary_field] = item['id']
        elif action == 'delete':
            if item['enabled'] or value[primary_field] == item['id']:
                raise ValueError('請先停用並取消主要設定')
            items.remove(item)
        else:
            item['enabled'] = action == 'enable'
            if action == 'disable' and value[primary_field] == item['id']:
                value[primary_field] = ''
    else:
        raise ValueError('Invalid key operation')
    return {'ok': True, 'id': item['id']}
