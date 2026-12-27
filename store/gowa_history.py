"""Lee chats e historial de WhatsApp desde GOWA. No guarda el cuerpo en Supabase."""

import base64
import json
import ssl
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote

from django.conf import settings

_PAGE_SIZE = 100
_MAX_PAGES = 5


def _configured():
    return bool(
        (getattr(settings, 'GOWA_BASE_URL', '') or '').strip()
        and (getattr(settings, 'GOWA_BASIC_USER', '') or '').strip()
        and (getattr(settings, 'GOWA_BASIC_PASSWORD', '') or '')
    )


def _headers():
    user = settings.GOWA_BASIC_USER
    password = settings.GOWA_BASIC_PASSWORD
    token = base64.b64encode(f'{user}:{password}'.encode('utf-8')).decode('ascii')
    headers = {
        'Authorization': f'Basic {token}',
        'Accept': 'application/json',
        'User-Agent': 'MixLabInbox',
    }
    device_id = (getattr(settings, 'GOWA_DEVICE_ID', '') or '').strip()
    if device_id:
        headers['X-Device-Id'] = device_id
    return headers


def _get_json(path):
    base = settings.GOWA_BASE_URL.rstrip('/')
    request = urllib.request.Request(base + path, headers=_headers())
    # El certificado de GOWA está vencido; solo se omite para este host.
    context = ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(request, timeout=25, context=context) as response:
            return json.loads(response.read().decode('utf-8') or '{}')
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError) as exc:
        from store.error_alerts import notify_system_error

        route = (path or '').split('?', 1)[0]
        notify_system_error(type(exc).__name__, 'store.gowa_history', route)
        return {}


def _chat_rows(payload):
    results = payload.get('results') if isinstance(payload, dict) else None
    if isinstance(results, dict):
        rows = results.get('data') or []
        pagination = results.get('pagination') if isinstance(results.get('pagination'), dict) else {}
    elif isinstance(results, list):
        rows = results
        pagination = {}
    else:
        rows = []
        pagination = {}
    if not isinstance(rows, list):
        rows = []
    return rows, pagination


def _page_int(value, fallback):
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def fetch_chats(limit=25, offset=0, search=''):
    """Lista una página de conversaciones de GOWA. limit: 1 a 100. Sin cursor."""
    empty = {'total': 0, 'returned': 0, 'limit': 25, 'offset': 0}
    if not _configured():
        return [], empty, False
    limit = max(1, min(int(limit or 25), 100))
    offset = max(0, int(offset or 0))
    empty = {'total': 0, 'returned': 0, 'limit': limit, 'offset': offset}
    path = f'/chats?limit={limit}&offset={offset}'
    search = (search or '').strip()
    if search:
        path += '&search=' + quote(search)
    payload = _get_json(path)
    if not payload:
        return [], empty, False
    rows, pagination = _chat_rows(payload)
    chats = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        jid = str(row.get('jid') or '').strip()
        if not jid or jid == 'status@broadcast' or jid.endswith('@broadcast'):
            continue
        chats.append(row)
    page = {
        'total': _page_int(pagination.get('total'), 0),
        'returned': len(rows),
        'limit': _page_int(pagination.get('limit'), limit),
        'offset': _page_int(pagination.get('offset'), offset),
    }
    return chats, page, True


def fetch_latest_message(chat_jid):
    """Devuelve el mensaje más reciente de un chat, o None. No guarda el cuerpo."""
    chat_jid = (chat_jid or '').strip()
    if not chat_jid or not _configured():
        return None
    path = f'/chat/{quote(chat_jid, safe="")}/messages?limit=1&offset=0'
    payload = _get_json(path)
    results = payload.get('results') if isinstance(payload, dict) else None
    rows = []
    if isinstance(results, dict):
        rows = results.get('data') or []
    elif isinstance(results, list):
        rows = results
    if not isinstance(rows, list):
        return None
    for row in rows:
        if isinstance(row, dict) and str(row.get('id') or '').strip():
            return row
    return None


def fetch_chat_messages(chat_jid, needed_ids=None):
    """Devuelve mensajes de GOWA indexados por id. No persiste el contenido."""
    chat_jid = (chat_jid or '').strip()
    if not chat_jid or not _configured():
        return {}
    needed = {str(item) for item in (needed_ids or []) if item}
    found = {}
    offset = 0
    for _ in range(_MAX_PAGES):
        path = (
            f'/chat/{quote(chat_jid, safe="")}/messages'
            f'?limit={_PAGE_SIZE}&offset={offset}'
        )
        payload = _get_json(path)
        results = payload.get('results') if isinstance(payload, dict) else None
        rows = []
        if isinstance(results, dict):
            rows = results.get('data') or []
        elif isinstance(results, list):
            rows = results
        if not isinstance(rows, list) or not rows:
            break
        for row in rows:
            if not isinstance(row, dict):
                continue
            message_id = str(row.get('id') or '').strip()
            if message_id:
                found[message_id] = row
        if needed and needed.issubset(found):
            break
        if len(rows) < _PAGE_SIZE:
            break
        offset += _PAGE_SIZE
    return found


def prefetch_chat_messages(chat_jids):
    """Trae en paralelo el historial reciente de varios chats. No guarda el cuerpo."""
    unique = []
    seen = set()
    for chat_jid in chat_jids or []:
        chat_jid = (chat_jid or '').strip()
        if chat_jid and chat_jid not in seen:
            seen.add(chat_jid)
            unique.append(chat_jid)
    found = {}
    if not unique or not _configured():
        return found
    workers = min(8, len(unique))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = {pool.submit(fetch_chat_messages, chat_jid): chat_jid for chat_jid in unique}
        for future in as_completed(pending):
            chat_jid = pending[future]
            try:
                found[chat_jid] = future.result() or {}
            except Exception:
                found[chat_jid] = {}
    return found


def _absolute_url(raw):
    raw = (raw or '').strip() if isinstance(raw, str) else ''
    if not raw:
        return ''
    if raw.startswith(('http://', 'https://')):
        return raw
    base = (getattr(settings, 'GOWA_BASE_URL', '') or '').rstrip('/')
    return f'{base}/{raw.lstrip("/")}' if base else ''


def apply_gowa_row(message, row):
    """Copia a memoria el texto y el medio. No escribe en la base."""
    if not isinstance(row, dict):
        return message
    content = row.get('content')
    if isinstance(content, str) and content.strip():
        message.content = content
    media_type = str(row.get('media_type') or '').strip().lower()
    if media_type and (not message.message_type or message.message_type == 'unknown'):
        message.message_type = media_type
    meta = message.metadata if isinstance(message.metadata, dict) else {}
    meta = dict(meta)
    media_url = _absolute_url(row.get('url'))
    if media_url:
        meta['media_url'] = media_url
    filename = row.get('filename')
    if isinstance(filename, str) and filename.strip():
        meta['file_name'] = filename.strip()
    if row.get('file_length') not in (None, ''):
        meta['file_length'] = row.get('file_length')
    message.metadata = meta
    return message


def download_message_media(chat_jid, message_id):
    """Pide a GOWA el archivo ya descifrado de un mensaje. No notifica errores generales."""
    chat_jid = (chat_jid or '').strip()
    message_id = (message_id or '').strip()
    if not chat_jid or not message_id or not _configured():
        return {}
    path = (
        f'/message/{quote(message_id, safe="")}/download'
        f'?phone={quote(chat_jid, safe="")}'
    )
    base = settings.GOWA_BASE_URL.rstrip('/')
    request = urllib.request.Request(base + path, headers=_headers())
    context = ssl._create_unverified_context()
    try:
        with urllib.request.urlopen(request, timeout=40, context=context) as response:
            payload = json.loads(response.read().decode('utf-8') or '{}')
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, ValueError):
        return {}
    results = payload.get('results') if isinstance(payload, dict) else None
    return results if isinstance(results, dict) else {}


def hydrate_messages(chat_jid, messages, rows=None):
    """Completa en memoria los mensajes cuyo cuerpo ya no está en Supabase."""
    messages = list(messages or [])
    if not messages:
        return messages
    if rows is None:
        needed = [msg.external_id for msg in messages if getattr(msg, 'external_id', None)]
        rows = fetch_chat_messages(chat_jid, needed)
    if not rows:
        return messages
    for message in messages:
        row = rows.get(str(message.external_id or ''))
        if row:
            apply_gowa_row(message, row)
    return messages
