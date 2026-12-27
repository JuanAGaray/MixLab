"""Mensajes predeterminados del inbox: validación, guardado y envío."""

import base64
import json
import re
from io import BytesIO
from urllib.parse import urlparse

from django.urls import reverse
from PIL import Image

from .gowa_send import send_image, send_interactive, send_link, send_text
from .inbox_models import InboxPreset, InboxPresetImage

KIND_LABELS = dict(InboxPreset.KIND_CHOICES)
IMAGE_TYPES = {'image/jpeg', 'image/png', 'image/webp'}
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_CARD_BYTES = 2 * 1024 * 1024
MAX_BUTTONS = 3
MAX_CARDS = 10


def _text(value, limit):
    return str(value or '').strip()[:limit]


def _http_url(value):
    url = _text(value, 500)
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc:
        return ''
    return url


def _phone(value):
    digits = re.sub(r'\D+', '', str(value or ''))
    if len(digits) < 7 or len(digits) > 15:
        return ''
    return digits


def _button_id(label, index):
    slug = re.sub(r'[^a-z0-9]+', '-', label.lower()).strip('-')[:40]
    return slug or f'opcion-{index + 1}'


def parse_buttons(raw, limit=MAX_BUTTONS):
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or '[]')
        except ValueError:
            return None, 'Los botones no se pudieron leer.'
    if not isinstance(raw, list):
        return None, 'Los botones no se pudieron leer.'
    buttons = []
    for index, item in enumerate(raw[:limit]):
        if not isinstance(item, dict):
            continue
        label = _text(item.get('label'), 20)
        action = _text(item.get('action'), 12) or 'reply'
        if not label:
            continue
        if action == 'url':
            value = _http_url(item.get('value'))
            if not value:
                return None, 'Cada botón de enlace necesita una URL http o https.'
        elif action == 'call':
            value = _phone(item.get('value'))
            if not value:
                return None, 'Cada botón de llamada necesita un teléfono.'
        elif action == 'reply':
            value = _text(item.get('value'), 40) or _button_id(label, index)
        else:
            return None, 'Hay un tipo de botón que no se reconoce.'
        buttons.append({'label': label, 'action': action, 'value': value})
    return buttons, ''


def _image_error(uploaded, limit, label):
    if uploaded is None:
        return f'Falta la {label}.'
    size = getattr(uploaded, 'size', 0) or 0
    if size <= 0:
        return f'La {label} está vacía.'
    if size > limit:
        mb = max(1, limit // (1024 * 1024))
        return f'La {label} supera {mb} MB.'
    content_type = str(getattr(uploaded, 'content_type', '') or '').lower()
    name = str(getattr(uploaded, 'name', '') or '').lower()
    if content_type not in IMAGE_TYPES and not name.endswith(('.jpg', '.jpeg', '.png', '.webp')):
        return f'La {label} debe ser JPG, PNG o WebP.'
    try:
        uploaded.seek(0)
        with Image.open(uploaded) as image:
            image.verify()
        uploaded.seek(0)
    except Exception:
        return f'No se pudo leer la {label}.'
    return ''


def _flow_button(button):
    if button['action'] == 'url':
        return {'name': 'cta_url', 'params': {'display_text': button['label'], 'url': button['value']}}
    if button['action'] == 'call':
        return {'name': 'cta_call', 'params': {'display_text': button['label'], 'phone_number': button['value']}}
    return {'name': 'quick_reply', 'params': {'display_text': button['label'], 'id': button['value']}}


def _jpeg_base64(field):
    field.open('rb')
    try:
        raw = field.read()
    finally:
        field.close()
    with Image.open(BytesIO(raw)) as image:
        image = image.convert('RGB')
        image.thumbnail((1600, 1600))
        out = BytesIO()
        image.save(out, format='JPEG', quality=82, optimize=True)
    data = out.getvalue()
    if len(data) > MAX_CARD_BYTES:
        out = BytesIO()
        with Image.open(BytesIO(raw)) as image:
            image = image.convert('RGB')
            image.thumbnail((1280, 1280))
            image.save(out, format='JPEG', quality=70, optimize=True)
        data = out.getvalue()
    if len(data) > MAX_CARD_BYTES:
        return ''
    return base64.b64encode(data).decode('ascii')


def preset_payload(preset):
    cards = []
    images = {item.id: item for item in preset.card_images.all()}
    for card in preset.cards or []:
        if not isinstance(card, dict):
            continue
        image_id = card.get('image_id')
        image = images.get(image_id)
        cards.append({
            'title': card.get('title') or '',
            'body': card.get('body') or '',
            'button': card.get('button') or {},
            'image_id': image.id if image else None,
            'image_url': reverse('store:inbox_preset_card_image', args=[image.id]) if image else '',
        })
    return {
        'id': preset.id,
        'title': preset.title,
        'kind': preset.kind,
        'kind_label': KIND_LABELS.get(preset.kind, preset.kind),
        'body': preset.body,
        'link_url': preset.link_url,
        'footer': preset.footer,
        'buttons': preset.buttons or [],
        'cards': cards,
        'image_url': reverse('store:inbox_preset_image', args=[preset.id]) if preset.image else '',
    }


def list_presets():
    presets = InboxPreset.objects.prefetch_related('card_images')
    return [preset_payload(item) for item in presets]


def save_preset(request, preset=None):
    title = _text(request.POST.get('title'), 80)
    kind = _text(request.POST.get('kind'), 20)
    body = _text(request.POST.get('body'), 4000)
    link_url = _text(request.POST.get('link_url'), 500)
    footer = _text(request.POST.get('footer'), 60)
    if not title:
        return None, 'Ponle un nombre al mensaje.'
    if kind not in KIND_LABELS:
        return None, 'Elige un tipo de mensaje.'

    buttons = []
    cards = []
    uploaded = request.FILES.get('image')
    if kind == InboxPreset.KIND_TEXT and not body:
        return None, 'Escribe el texto.'
    if kind == InboxPreset.KIND_LINK:
        link_url = _http_url(link_url)
        if not body or not link_url:
            return None, 'El link necesita un texto y una URL http o https.'
    if kind in (InboxPreset.KIND_IMAGE, InboxPreset.KIND_IMAGE_TEXT):
        if uploaded is not None:
            error = _image_error(uploaded, MAX_IMAGE_BYTES, 'imagen')
            if error:
                return None, error
        elif not (preset and preset.image):
            return None, 'Sube una imagen.'
        if kind == InboxPreset.KIND_IMAGE_TEXT and not body:
            return None, 'Escribe el texto de la imagen.'
    if kind == InboxPreset.KIND_BUTTONS:
        if not body:
            return None, 'Escribe el texto de los botones.'
        buttons, error = parse_buttons(request.POST.get('buttons'))
        if error:
            return None, error
        if not buttons:
            return None, 'Agrega al menos un botón.'
    if kind == InboxPreset.KIND_CAROUSEL:
        if not body:
            return None, 'Escribe el texto del carrusel.'
        cards, error = _read_cards(request, preset)
        if error:
            return None, error

    if preset is None:
        preset = InboxPreset(kind=kind)
    preset.title = title
    preset.kind = kind
    preset.body = body if kind != InboxPreset.KIND_IMAGE else ''
    preset.link_url = link_url if kind == InboxPreset.KIND_LINK else ''
    preset.footer = footer if kind in (InboxPreset.KIND_BUTTONS, InboxPreset.KIND_CAROUSEL) else ''
    preset.buttons = buttons
    preset.cards = []
    if kind not in (InboxPreset.KIND_IMAGE, InboxPreset.KIND_IMAGE_TEXT) and preset.image:
        preset.image.delete(save=False)
        preset.image = ''
    preset.save()
    if uploaded is not None and kind in (InboxPreset.KIND_IMAGE, InboxPreset.KIND_IMAGE_TEXT):
        preset.image.save(uploaded.name, uploaded, save=True)
    if kind == InboxPreset.KIND_CAROUSEL:
        preset.cards = _store_cards(preset, cards)
        preset.save(update_fields=['cards', 'updated_at'])
    elif preset.card_images.exists():
        for image in preset.card_images.all():
            image.image.delete(save=False)
        preset.card_images.all().delete()
    return preset, ''


def _read_cards(request, preset):
    try:
        raw = json.loads(request.POST.get('cards') or '[]')
    except ValueError:
        return None, 'Las tarjetas del carrusel no se pudieron leer.'
    if not isinstance(raw, list) or len(raw) < 2:
        return None, 'El carrusel necesita al menos 2 imágenes.'
    if len(raw) > MAX_CARDS:
        return None, 'El carrusel admite máximo 10 imágenes.'
    existing = {}
    if preset is not None:
        existing = {item.id: item for item in preset.card_images.all()}
    cards = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            return None, 'Hay una tarjeta incompleta.'
        body = _text(item.get('body'), 1024)
        title = _text(item.get('title'), 60)
        if not body:
            return None, 'Cada imagen del carrusel necesita un texto.'
        buttons, error = parse_buttons([item.get('button') or {}], limit=1)
        if error:
            return None, error
        if not buttons:
            return None, 'Cada imagen del carrusel necesita un botón.'
        uploaded = request.FILES.get(f'card_image_{index}')
        image_id = item.get('image_id')
        try:
            image_id = int(image_id) if image_id else None
        except (TypeError, ValueError):
            image_id = None
        if uploaded is not None:
            error = _image_error(uploaded, MAX_CARD_BYTES, 'imagen del carrusel')
            if error:
                return None, error
        elif image_id not in existing:
            return None, 'Cada tarjeta del carrusel necesita una imagen.'
        cards.append({
            'title': title,
            'body': body,
            'button': buttons[0],
            'image_id': image_id,
            'upload': uploaded,
        })
    return cards, ''


def _store_cards(preset, cards):
    keep = set()
    stored = []
    for index, card in enumerate(cards):
        uploaded = card.get('upload')
        image = None
        if uploaded is not None:
            image = InboxPresetImage(preset=preset, position=index)
            image.image.save(uploaded.name, uploaded, save=True)
        else:
            image = preset.card_images.filter(id=card.get('image_id')).first()
            if image:
                image.position = index
                image.save(update_fields=['position'])
        if image is None:
            continue
        keep.add(image.id)
        stored.append({
            'title': card['title'],
            'body': card['body'],
            'button': card['button'],
            'image_id': image.id,
        })
    for image in preset.card_images.exclude(id__in=keep):
        image.image.delete(save=False)
        image.delete()
    return stored


def delete_preset(preset):
    if preset.image:
        preset.image.delete(save=False)
    for image in preset.card_images.all():
        image.image.delete(save=False)
    preset.delete()


def send_preset(phone, preset):
    kind = preset.kind
    if kind == InboxPreset.KIND_TEXT:
        return send_text(phone, preset.body)
    if kind == InboxPreset.KIND_LINK:
        return send_link(phone, preset.link_url, preset.body)
    if kind in (InboxPreset.KIND_IMAGE, InboxPreset.KIND_IMAGE_TEXT):
        if not preset.image:
            return False, 'Este mensaje no tiene imagen.', ''
        preset.image.open('rb')
        try:
            caption = preset.body if kind == InboxPreset.KIND_IMAGE_TEXT else ''
            return send_image(phone, preset.image, caption=caption)
        finally:
            preset.image.close()
    if kind == InboxPreset.KIND_BUTTONS:
        buttons = [_flow_button(item) for item in (preset.buttons or []) if isinstance(item, dict)]
        return send_interactive(phone, preset.body, buttons=buttons, footer=preset.footer)
    if kind == InboxPreset.KIND_CAROUSEL:
        images = {item.id: item for item in preset.card_images.all()}
        cards = []
        for card in preset.cards or []:
            image = images.get(card.get('image_id'))
            button = card.get('button') if isinstance(card.get('button'), dict) else None
            if not image or not button:
                return False, 'El carrusel está incompleto.', ''
            encoded = _jpeg_base64(image.image)
            if not encoded:
                return False, 'Una imagen del carrusel es demasiado pesada.', ''
            cards.append({
                'title': card.get('title') or '',
                'body': card.get('body') or '',
                'image_base64': encoded,
                'buttons': [_flow_button(button)],
            })
        if len(cards) < 2:
            return False, 'El carrusel necesita al menos 2 imágenes.', ''
        return send_interactive(phone, preset.body, cards=cards, footer=preset.footer)
    return False, 'Tipo de mensaje no válido.', ''


def preview_text(preset):
    if preset.kind == InboxPreset.KIND_LINK:
        return preset.body or preset.link_url
    if preset.kind == InboxPreset.KIND_IMAGE:
        return preset.title
    return preset.body or preset.title
