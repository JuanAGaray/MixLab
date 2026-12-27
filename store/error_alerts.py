"""Aviso de errores del sistema al grupo de WhatsApp vía el webhook de n8n.

Usa N8N_WHATSAPP_GROUP_ID de la configuración y el webhook de n8n ya guardado en SiteSettings.
Si el ID está vacío o es un placeholder, no envía.
"""

import logging
import threading
import time

from django.conf import settings

logger = logging.getLogger(__name__)

_PLACEHOLDERS = {'', 'pendiente', 'placeholder', 'tu_group_id', 'changeme'}
_COOLDOWN_SECONDS = 300
_recent = {}
_lock = threading.Lock()
_sending = threading.local()


def _group_id():
    value = (getattr(settings, 'N8N_WHATSAPP_GROUP_ID', '') or '').strip()
    if value.lower() in _PLACEHOLDERS:
        return ''
    return value


def _brief(value, limit=180):
    text = ' '.join(str(value or '').split())
    if len(text) > limit:
        return text[: limit - 1] + '…'
    return text or 'Sin detalle'


def _cooled_down(key):
    now = time.time()
    with _lock:
        last = _recent.get(key, 0)
        if now - last < _COOLDOWN_SECONDS:
            return False
        _recent[key] = now
        if len(_recent) > 200:
            cutoff = now - _COOLDOWN_SECONDS
            for old_key, stamped in list(_recent.items()):
                if stamped < cutoff:
                    _recent.pop(old_key, None)
        return True


def notify_system_error(error_type, where, summary):
    """Arma el aviso y lo envía al grupo configurado en N8N_WHATSAPP_GROUP_ID."""
    if getattr(_sending, 'active', False):
        return False
    error_type = _brief(error_type, 80)
    where = _brief(where, 120)
    summary = _brief(summary)
    group_id = _group_id()
    if not group_id:
        logger.info('[ERROR-WA] Grupo pendiente; no se envía. %s en %s', error_type, where)
        return False
    if not _cooled_down((error_type, where)):
        return False

    message = (
        'Error MixLab\n'
        f'Tipo: {error_type}\n'
        f'Dónde: {where}\n'
        f'Resumen: {summary}'
    )
    _sending.active = True
    try:
        from store.models import SiteSettings

        site = SiteSettings.load()
        webhook = (getattr(site, 'wa_n8n_webhook_url', '') or '').strip()
        if not webhook or not getattr(site, 'wa_n8n_enabled', True):
            logger.warning('[ERROR-WA] Webhook n8n no disponible')
            return False
        headers = {}
        api_key = (getattr(site, 'wa_n8n_api_key', '') or '').strip()
        if api_key:
            headers['x-api-key'] = api_key
        import requests

        response = requests.post(
            webhook,
            json={'phone': group_id, 'message': message},
            headers=headers,
            timeout=12,
        )
        return 200 <= response.status_code < 300
    except Exception:
        logger.exception('[ERROR-WA] No se pudo avisar al grupo')
        return False
    finally:
        _sending.active = False
