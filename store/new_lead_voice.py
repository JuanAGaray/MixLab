"""Nota de voz para un contacto nuevo que aún no contrató el servicio."""

import io
import logging
import re

from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from store.elevenlabs_api import ElevenLabsError, analyze_conversation, configured, synthesize_speech, voice_id
from store.gowa_send import send_audio
from store.inbox_models import N8nConversation, N8nCustomer, N8nMessage
from store.inbox_views import _api_key_ok
from store.models import ComboBooking, RentalCombo
from store.ogg_opus import VoiceNoteError, convert_to_voice_note

logger = logging.getLogger(__name__)

CONTRACTED_STATUSES = ('agendado', 'confirmado')


def _digits(value):
    return re.sub(r'\D', '', str(value or ''))


def _same_phone(left, right):
    a = _digits(left)
    b = _digits(right)
    if len(a) < 10 or len(b) < 10:
        return bool(a) and a == b
    return a[-10:] == b[-10:]


def has_contracted_service(phone):
    digits = _digits(phone)
    if len(digits) < 10:
        return False
    tail = digits[-10:]
    bookings = ComboBooking.objects.filter(status__in=CONTRACTED_STATUSES).exclude(client_phone='')
    for booking in bookings.only('client_phone'):
        if _same_phone(booking.client_phone, tail):
            return True
    return False


def _customer_for(phone, customer_id):
    if customer_id:
        customer = N8nCustomer.objects.filter(id=customer_id).first()
        if customer:
            return customer
    digits = _digits(phone)
    if not digits:
        return None
    for customer in N8nCustomer.objects.all().only('id', 'phone', 'name', 'is_supplier', 'is_team_member'):
        if _same_phone(customer.phone, digits):
            return customer
    return None


def _conversation_for(conversation_id, customer):
    if conversation_id:
        conversation = N8nConversation.objects.filter(id=conversation_id).select_related('customer').first()
        if conversation:
            return conversation
    if customer:
        return (
            N8nConversation.objects
            .filter(customer=customer)
            .order_by('-last_message_at', '-id')
            .first()
        )
    return None


def _package_lines():
    combos = (
        RentalCombo.objects
        .filter(available=True, for_events=True)
        .prefetch_related('items__product', 'items__category')
        .order_by('name', 'id')
    )
    lines = []
    for combo in combos:
        includes = ', '.join(
            item.display_name for item in combo.items.all() if item.display_name
        )
        price = combo.selling_price
        lines.append(
            f"- {combo.name}: {combo.description or 'Sin descripción'}. "
            f"Precio: {price} COP. Incluye: {includes or 'por confirmar'}."
        )
    return lines


def _history_lines(conversation, payload_messages):
    lines = []
    if isinstance(payload_messages, list):
        for item in payload_messages[-16:]:
            if not isinstance(item, dict):
                continue
            sender = str(item.get('sender_type') or item.get('sender') or item.get('role') or '').lower()
            who = 'Cliente' if 'customer' in sender or 'client' in sender or sender == 'user' else 'MixLab'
            content = str(item.get('content') or item.get('message_content') or item.get('text') or '').strip()
            if content:
                lines.append(f'{who}: {content}')
    if lines or conversation is None:
        return lines
    rows = (
        N8nMessage.objects
        .filter(conversation=conversation)
        .order_by('-timestamp', '-id')[:16]
    )
    for message in reversed(list(rows)):
        content = str(message.content or '').strip()
        if not content:
            continue
        who = 'Cliente' if message.is_incoming else 'MixLab'
        lines.append(f'{who}: {content}')
    return lines


def build_context(payload, customer, conversation):
    packages = _package_lines()
    history = _history_lines(conversation, payload.get('conversation_messages') or payload.get('messages'))
    latest = str(payload.get('message') or payload.get('message_content') or '').strip()
    if latest and (not history or not history[-1].endswith(latest)):
        history.append('Cliente: ' + latest)
    analysis = payload.get('analysis') if isinstance(payload.get('analysis'), dict) else {}
    missing = analysis.get('missing_information') or payload.get('missing_information') or []
    if not isinstance(missing, list):
        missing = [missing]
    name = ''
    if customer:
        name = (customer.name or '').strip()
    parts = [
        'Contacto nuevo sin servicio contratado.',
        f'Nombre: {name or "desconocido"}.',
        'Datos que el análisis previo marcó como faltantes: ' + (', '.join(str(item) for item in missing if item) or 'ninguno indicado') + '.',
        'Catálogo vigente de paquetes:',
        '\n'.join(packages) if packages else 'No hay paquetes publicados.',
        'Conversación:',
        '\n'.join(history) if history else 'El contacto acaba de escribir y todavía no hay historial útil.',
        'Responde con la nota de voz que debe escuchar ahora.',
    ]
    return '\n'.join(parts)


def _remember_voice(conversation, message_id, spoken):
    message_id = str(message_id or '').strip()
    if not message_id or conversation is None:
        return
    now = timezone.now()
    existing = N8nMessage.objects.filter(external_id=message_id).first()
    metadata = {
        'sent_from': 'new_lead_voice',
        'chat_jid': conversation.external_id,
    }
    if existing:
        existing.sender_type = 'automation'
        existing.sender_name = 'Asistente'
        existing.is_automated = True
        existing.is_incoming = False
        existing.message_type = 'audio'
        existing.content = spoken
        existing.metadata = metadata
        existing.save(update_fields=[
            'sender_type', 'sender_name', 'is_automated', 'is_incoming',
            'message_type', 'content', 'metadata',
        ])
        return
    try:
        N8nMessage.objects.create(
            external_id=message_id[:255],
            conversation=conversation,
            customer=conversation.customer,
            sender_type='automation',
            sender_name='Asistente',
            content=spoken,
            message_type='audio',
            is_incoming=False,
            is_automated=True,
            timestamp=now,
            metadata=metadata,
            created_at=now,
        )
    except Exception:
        logger.warning('[NEW-LEAD-VOICE] No se pudo registrar la nota de voz')


class _VoiceUpload(io.BytesIO):
    def __init__(self, data, name='nota-de-voz.ogg'):
        super().__init__(data)
        self.name = name
        self.content_type = 'audio/ogg'
        self.size = len(data)


def reply_with_voice(payload, send=True):
    phone = str(payload.get('phone') or '').strip()
    customer = _customer_for(phone, payload.get('customer_id'))
    if customer and (customer.is_supplier or customer.is_team_member):
        return {'ok': True, 'skipped': True, 'reason': 'El contacto no es un cliente nuevo.'}
    if not phone and customer:
        phone = customer.phone
    if not phone:
        return {'ok': False, 'error': 'Falta el teléfono del contacto.'}
    explicit_script = str(payload.get('voice_script') or payload.get('spoken') or '').strip()
    if has_contracted_service(phone) and not explicit_script:
        return {'ok': True, 'skipped': True, 'reason': 'El contacto ya tiene un servicio contratado.'}
    if not configured():
        return {'ok': False, 'error': 'Falta la clave de ElevenLabs.'}

    conversation = _conversation_for(payload.get('conversation_id'), customer)
    spoken = str(
        payload.get('voice_script')
        or payload.get('spoken')
        or payload.get('message')
        or ''
    ).strip()
    if not spoken:
        context = build_context(payload, customer, conversation)
        spoken = analyze_conversation(context)
    audio = synthesize_speech(spoken, voice=voice_id())
    ogg = convert_to_voice_note(audio, suffix='.mp3')
    result = {
        'ok': True,
        'skipped': False,
        'spoken': spoken,
        'mime': 'audio/ogg',
        'bytes': len(ogg),
    }
    if not send:
        return result
    upload = _VoiceUpload(ogg)
    sent, detail, message_id = send_audio(phone, upload, ptt=True)
    if not sent:
        return {'ok': False, 'error': detail or 'No se pudo enviar la nota de voz.'}
    _remember_voice(conversation, message_id, spoken)
    result['message_id'] = message_id
    return result


@csrf_exempt
@require_POST
def n8n_new_lead_voice(request):
    """n8n pide la nota de voz cuando un contacto nuevo solicita información."""
    if not _api_key_ok(request):
        return JsonResponse({'ok': False}, status=403)
    try:
        import json
        payload = json.loads(request.body.decode('utf-8') or '{}')
    except (UnicodeDecodeError, ValueError):
        return JsonResponse({'ok': False, 'error': 'json'}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({'ok': False, 'error': 'json'}, status=400)
    dry_run = payload.get('dry_run') is True
    try:
        result = reply_with_voice(payload, send=not dry_run)
    except (ElevenLabsError, VoiceNoteError) as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=502)
    status = 200 if result.get('ok') else 400
    if not dry_run:
        result.pop('spoken', None)
    return JsonResponse(result, status=status)
