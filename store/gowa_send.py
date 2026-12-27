"""Envía texto, audio y documentos por GOWA. No guarda el contenido en Supabase."""

import logging
import os

import requests
from django.conf import settings

from .gowa_history import _configured, _headers

logger = logging.getLogger(__name__)

MAX_SEND_BYTES = 50_000_000
MAX_IMAGE_BYTES = 20_000_000
MAX_VIDEO_BYTES = 100_000_000
OGG_OPUS_MIME = 'audio/ogg'
_TIMEOUT = 60


def inspect_ogg_opus(uploaded):
    """Lee el encabezado Ogg Opus. Devuelve canales y frecuencia, o None."""
    if uploaded is None:
        return None
    uploaded.seek(0)
    data = uploaded.read(65536)
    uploaded.seek(0)
    if not data.startswith(b'OggS'):
        return None
    index = data.find(b'OpusHead')
    if index < 0 or len(data) < index + 16:
        return None
    return {
        'channels': data[index + 9],
        'sample_rate': int.from_bytes(data[index + 12:index + 16], 'little'),
    }


def _base():
    return (getattr(settings, 'GOWA_BASE_URL', '') or '').rstrip('/')


def _clean_name(name, fallback):
    base = os.path.basename(str(name or '').strip()) or fallback
    return base[:180]


def _result(response):
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    code = str(payload.get('code') or '').upper()
    if response.ok and (not code or code == 'SUCCESS'):
        results = payload.get('results') if isinstance(payload.get('results'), dict) else {}
        message_id = results.get('message_id') or results.get('id') or payload.get('message_id') or ''
        return True, '', str(message_id or '')
    detail = str(payload.get('message') or payload.get('error') or '').strip()
    if not detail:
        detail = 'GOWA no pudo enviar el mensaje.'
    logger.warning('[INBOX-SEND] GOWA %s %s', response.status_code, detail[:180])
    return False, detail[:180], ''


def _post(path, **kwargs):
    if not _configured() or not _base():
        return False, 'GOWA no está configurado.', ''
    headers = _headers()
    try:
        response = requests.post(
            _base() + path,
            headers=headers,
            timeout=_TIMEOUT,
            verify=False,
            **kwargs
        )
    except requests.RequestException:
        logger.warning('[INBOX-SEND] No se pudo conectar con GOWA')
        return False, 'No se pudo conectar con GOWA.', ''
    return _result(response)


def send_link(phone, link, caption=''):
    phone = str(phone or '').strip()
    link = str(link or '').strip()
    caption = str(caption or '').strip()
    if not phone or not link:
        return False, 'Falta el chat o el link.', ''
    payload = {'phone': phone, 'link': link}
    if caption:
        payload['caption'] = caption[:1000]
    return _post('/send/link', json=payload)


def send_interactive(phone, body, buttons=None, cards=None, footer=''):
    phone = str(phone or '').strip()
    body = str(body or '').strip()
    if not phone or not body:
        return False, 'Falta el chat o el texto.', ''
    payload = {'phone': phone, 'body': body[:4096]}
    footer = str(footer or '').strip()
    if footer:
        payload['footer'] = footer[:60]
    if cards:
        payload['cards'] = cards
    elif buttons:
        payload['buttons'] = buttons
    else:
        return False, 'Falta el botón o el carrusel.', ''
    return _post('/send/interactive', json=payload)


def send_text(phone, message):
    phone = str(phone or '').strip()
    message = str(message or '').strip()
    if not phone or not message:
        return False, 'Falta el chat o el texto.', ''
    return _post('/send/message', json={'phone': phone, 'message': message})


def send_audio(phone, uploaded, ptt=False):
    phone = str(phone or '').strip()
    if not phone or uploaded is None:
        return False, 'Falta el chat o el audio.', ''
    size = getattr(uploaded, 'size', 0) or 0
    if size <= 0:
        return False, 'El audio está vacío.', ''
    if size > MAX_SEND_BYTES:
        return False, 'El audio supera el límite de 50 MB.', ''
    filename = _clean_name(getattr(uploaded, 'name', ''), 'audio.ogg')
    content_type = str(getattr(uploaded, 'content_type', '') or 'application/octet-stream').split(';', 1)[0].strip().lower()
    if filename.lower().endswith(('.ogg', '.opus')) or content_type.startswith('audio/ogg'):
        if not filename.lower().endswith('.ogg'):
            stem = filename.rsplit('.', 1)[0] if '.' in filename else filename
            filename = (stem or 'audio') + '.ogg'
        content_type = OGG_OPUS_MIME
    uploaded.seek(0)
    files = {'audio': (filename, uploaded, content_type)}
    data = {'phone': phone, 'ptt': 'true' if ptt else 'false'}
    return _post('/send/audio', data=data, files=files)


def _send_media(phone, uploaded, field, path, fallback, limit, limit_label, caption=''):
    phone = str(phone or '').strip()
    if not phone or uploaded is None:
        return False, 'Falta el chat o el archivo.', ''
    size = getattr(uploaded, 'size', 0) or 0
    if size <= 0:
        return False, 'El archivo está vacío.', ''
    if size > limit:
        return False, f'El archivo supera el límite de {limit_label}.', ''
    filename = _clean_name(getattr(uploaded, 'name', ''), fallback)
    content_type = getattr(uploaded, 'content_type', '') or 'application/octet-stream'
    uploaded.seek(0)
    files = {field: (filename, uploaded, content_type)}
    data = {'phone': phone}
    caption = str(caption or '').strip()
    if caption:
        data['caption'] = caption[:1000]
    return _post(path, data=data, files=files)


def send_image(phone, uploaded, caption=''):
    return _send_media(phone, uploaded, 'image', '/send/image', 'imagen.jpg', MAX_IMAGE_BYTES, '20 MB', caption)


def send_video(phone, uploaded, caption=''):
    return _send_media(phone, uploaded, 'video', '/send/video', 'video.mp4', MAX_VIDEO_BYTES, '100 MB', caption)


def send_file(phone, uploaded, caption=''):
    phone = str(phone or '').strip()
    if not phone or uploaded is None:
        return False, 'Falta el chat o el archivo.', ''
    size = getattr(uploaded, 'size', 0) or 0
    if size <= 0:
        return False, 'El archivo está vacío.', ''
    if size > MAX_SEND_BYTES:
        return False, 'El archivo supera el límite de 50 MB.', ''
    filename = _clean_name(getattr(uploaded, 'name', ''), 'documento')
    content_type = getattr(uploaded, 'content_type', '') or 'application/octet-stream'
    uploaded.seek(0)
    files = {'file': (filename, uploaded, content_type)}
    data = {'phone': phone}
    caption = str(caption or '').strip()
    if caption:
        data['caption'] = caption[:1000]
    return _post('/send/file', data=data, files=files)
