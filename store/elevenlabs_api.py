"""ElevenLabs: análisis de la conversación y voz colombiana."""

import json
import logging
import os

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

API_BASE = 'https://api.elevenlabs.io'
# Sofía: voz femenina colombiana, calmada y natural.
DEFAULT_VOICE_ID = 'qIvdA6Hd1V5csJbzlVbN'
AGENT_NAME = 'MixLab nuevos contactos'
_TIMEOUT = 60

ANALYSIS_PROMPT = """Eres la asesora comercial de MixLab. Hablas en español colombiano, cercana y clara.
Atiendes solo a contactos nuevos que todavía no han contratado el servicio.

Tu trabajo:
1. Entender qué necesita el contacto.
2. Pedir únicamente los datos que falten para orientar el evento: nombre, fecha, ciudad o departamento (Bolívar o Atlántico), cantidad de personas o máquinas, y qué tipo de celebración es.
3. Ofrecer información de paquetes solo con el catálogo recibido. No inventes nombres, precios ni incluidos.
4. Si el contacto pregunta por paquetes, precios o qué incluye, resume las opciones del catálogo que mejor encajen con lo que ya contó.
5. Si todavía no pidió paquetes, primero pide el dato faltante y ofrece contarle las opciones según lo que necesite.

Responde en un solo mensaje corto, pensado para una nota de voz. Sin markdown, sin listas numeradas y sin emojis. No prometas descuentos ni confirmes disponibilidad."""


class ElevenLabsError(Exception):
    pass


def _api_key():
    return (getattr(settings, 'ELEVENLABS_API_KEY', '') or '').strip()


def voice_id():
    return (getattr(settings, 'ELEVENLABS_VOICE_ID', '') or DEFAULT_VOICE_ID).strip()


def configured():
    return bool(_api_key())


def _headers():
    key = _api_key()
    if not key:
        raise ElevenLabsError('Falta la clave de ElevenLabs.')
    return {'xi-api-key': key, 'Content-Type': 'application/json'}


def _agent_cache_path():
    return os.path.join(str(settings.BASE_DIR), '.elevenlabs_agent_id')


def _cached_agent_id():
    configured_id = (getattr(settings, 'ELEVENLABS_AGENT_ID', '') or '').strip()
    if configured_id:
        return configured_id
    path = _agent_cache_path()
    try:
        with open(path, encoding='utf-8') as handle:
            return handle.read().strip()
    except OSError:
        return ''


def _store_agent_id(agent_id):
    try:
        with open(_agent_cache_path(), 'w', encoding='utf-8') as handle:
            handle.write(agent_id)
    except OSError:
        logger.warning('[ELEVENLABS] No se pudo guardar el agente')


def ensure_agent():
    """Devuelve el agente de análisis. Lo crea una sola vez si aún no existe."""
    existing = _cached_agent_id()
    if existing:
        return existing
    payload = {
        'name': AGENT_NAME,
        'conversation_config': {
            'agent': {
                'language': 'es',
                'first_message': '',
                'prompt': {'prompt': ANALYSIS_PROMPT},
            },
            'tts': {'voice_id': voice_id()},
            'conversation': {'text_only': True},
        },
    }
    try:
        response = requests.post(
            API_BASE + '/v1/convai/agents/create',
            headers=_headers(),
            json=payload,
            timeout=_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise ElevenLabsError('No se pudo crear el agente de ElevenLabs.') from exc
    if not response.ok:
        logger.warning('[ELEVENLABS] Crear agente %s', response.status_code)
        raise ElevenLabsError('ElevenLabs no pudo crear el agente de análisis.')
    agent_id = str((response.json() or {}).get('agent_id') or '').strip()
    if not agent_id:
        raise ElevenLabsError('ElevenLabs no devolvió el agente.')
    _store_agent_id(agent_id)
    return agent_id


def _signed_url(agent_id):
    try:
        response = requests.get(
            API_BASE + '/v1/convai/conversation/get-signed-url',
            headers={'xi-api-key': _api_key()},
            params={'agent_id': agent_id},
            timeout=_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise ElevenLabsError('No se pudo abrir la conversación con ElevenLabs.') from exc
    if not response.ok:
        logger.warning('[ELEVENLABS] URL firmada %s', response.status_code)
        raise ElevenLabsError('ElevenLabs no autorizó la conversación.')
    signed = str((response.json() or {}).get('signed_url') or '').strip()
    if not signed:
        raise ElevenLabsError('ElevenLabs no devolvió la conversación.')
    return signed


def analyze_conversation(context_text):
    """Pide a ElevenLabs qué responderle al contacto nuevo."""
    text = str(context_text or '').strip()
    if not text:
        raise ElevenLabsError('No hay conversación para analizar.')
    try:
        from websockets.sync.client import connect
    except ImportError as exc:
        raise ElevenLabsError('Falta el cliente de conversación de ElevenLabs.') from exc

    signed = _signed_url(ensure_agent())
    reply = ''
    try:
        with connect(signed, open_timeout=20, close_timeout=5) as socket:
            socket.send(json.dumps({
                'type': 'conversation_initiation_client_data',
                'conversation_config_override': {
                    'conversation': {'text_only': True},
                    'agent': {'language': 'es'},
                },
            }))
            socket.send(json.dumps({'type': 'user_message', 'text': text[:6000]}))
            for _ in range(80):
                raw = socket.recv(timeout=45)
                if isinstance(raw, bytes):
                    continue
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                kind = event.get('type')
                if kind == 'ping':
                    ping = event.get('ping_event') or {}
                    socket.send(json.dumps({
                        'type': 'pong',
                        'event_id': ping.get('event_id'),
                    }))
                    continue
                if kind == 'agent_response':
                    reply = str(
                        ((event.get('agent_response_event') or {}).get('agent_response')) or ''
                    ).strip()
                    if reply:
                        break
    except ElevenLabsError:
        raise
    except Exception as exc:
        logger.warning('[ELEVENLABS] Análisis interrumpido')
        raise ElevenLabsError('ElevenLabs no pudo analizar la conversación.') from exc
    if not reply:
        raise ElevenLabsError('ElevenLabs no devolvió una respuesta.')
    return reply


def synthesize_speech(text, voice=None):
    """Genera el audio de la respuesta con la voz colombiana."""
    spoken = ' '.join(str(text or '').split())
    if not spoken:
        raise ElevenLabsError('No hay texto para convertir en voz.')
    chosen = (voice or voice_id()).strip()
    try:
        response = requests.post(
            API_BASE + '/v1/text-to-speech/' + chosen,
            headers={**_headers(), 'Accept': 'audio/mpeg'},
            params={'output_format': 'mp3_44100_128'},
            json={
                'text': spoken[:1200],
                'model_id': 'eleven_multilingual_v2',
                'voice_settings': {
                    'stability': 0.45,
                    'similarity_boost': 0.8,
                },
            },
            timeout=_TIMEOUT,
        )
    except requests.RequestException as exc:
        raise ElevenLabsError('No se pudo generar la voz.') from exc
    if not response.ok or not response.content:
        logger.warning('[ELEVENLABS] Voz %s', response.status_code)
        raise ElevenLabsError('ElevenLabs no pudo generar la voz.')
    return response.content
