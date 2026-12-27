"""Inbox CRM sobre n8n_customers, n8n_conversations y n8n_messages."""

import csv
import hashlib
import hmac
import json
import ssl
import time
import urllib.request
import zipfile
from io import BytesIO, StringIO
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.db import DatabaseError, connection
from django.db.models import F, Q
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.utils.html import escape
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.formats import date_format
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST
from django.conf import settings

from store.models import ComboBooking, EventLandingLead, Quotation, SiteSettings

from .gowa_history import (
    download_message_media,
    fetch_chat_messages,
    fetch_chats,
    fetch_latest_message,
    hydrate_messages,
    prefetch_chat_messages,
)
from .gowa_history import _headers as gowa_headers
from .gowa_send import inspect_ogg_opus, send_audio, send_file, send_image, send_text, send_video
from .inbox_commands import expand_slash_command, slash_commands
from .inbox_presets import delete_preset, list_presets, preset_payload, preview_text, save_preset, send_preset
from .inbox_models import (
    InboxAlert,
    InboxContactRegistration,
    InboxPreset,
    InboxPresetImage,
    N8nConversation,
    N8nConversationAnalysis,
    N8nCustomer,
    N8nMessage,
    N8nOpportunity,
)

SALES_STAGES = (
    ('new_lead', 'Nuevo'),
    ('qualification', 'Calificación'),
    ('availability', 'Disponibilidad'),
    ('offer_sent', 'Oferta enviada'),
    ('negotiation', 'Negociación'),
    ('proposal_sent', 'Propuesta'),
    ('awaiting_payment', 'Por cobrar'),
    ('won', 'Ganada'),
    ('preparation', 'Preparación'),
    ('confirmed_service', 'Confirmado'),
    ('completed', 'Hecho'),
    ('post_service', 'Post servicio'),
    ('loyal', 'Fiel'),
)
STAGE_LABELS = dict(SALES_STAGES)
WORKFLOW_NAME = 'Embudo comercial'
STATUS_LABELS = {
    'open': 'Abierta',
    'won': 'Ganada',
    'lost': 'Perdida',
    'inactive': 'Inactiva',
    'cancelled': 'Cancelada',
}
ANALYSIS_FLAGS = (
    ('needs_identified', 'Necesidad identificada'),
    ('information_delivered', 'Información entregada'),
    ('availability_confirmed', 'Disponibilidad'),
    ('portfolio_sent', 'Portafolio'),
    ('quote_delivered', 'Cotización'),
    ('negotiation_detected', 'Negociación'),
    ('sale_confirmed', 'Venta'),
    ('lost', 'Perdida'),
)


def _tables_ready():
    try:
        N8nConversation.objects.exists()
        return True, ''
    except DatabaseError:
        return False, (
            'Las tablas de conversaciones todavía no están en la base. '
            'Falta aplicar la migración 0085_n8n_sales_intelligence.'
        )


def _clean_name(value):
    return ' '.join((value or '').replace('\t', ' ').split())


def _when_label(dt):
    if not dt:
        return ''
    return date_format(timezone.localtime(dt), 'd M, H:i')


def _list_when(dt):
    if not dt:
        return ''
    local = timezone.localtime(dt)
    if local.date() == timezone.localtime(timezone.now()).date():
        return date_format(local, 'H:i')
    return date_format(local, 'd/m/Y')


def _is_group(conversation):
    return (conversation.external_id or '').endswith('@g.us')


def _saved_group_name(conversation):
    meta = conversation.metadata if isinstance(conversation.metadata, dict) else {}
    for key in ('group_name', 'group_subject', 'subject', 'chat_name', 'title'):
        value = meta.get(key)
        if isinstance(value, str) and _clean_name(value):
            return _clean_name(value)
    return ''


def _apply_display(conversation):
    customer = conversation.customer
    phone = (customer.phone or '').strip() if customer else ''
    contact_name = _clean_name(customer.name) if customer else ''
    gowa_name = _clean_name(getattr(conversation, 'gowa_name', ''))
    conversation.is_group = _is_group(conversation) or str(
        getattr(conversation, 'chat_jid', '') or ''
    ).endswith('@g.us')
    if conversation.is_group:
        conversation.saved_group_name = _saved_group_name(conversation) or gowa_name
        label = conversation.saved_group_name or 'Grupo'
        conversation.display_phone = ''
    else:
        label = contact_name or gowa_name or phone or 'Sin contacto'
        conversation.display_phone = phone
    conversation.display_name = label
    conversation.contact_name = contact_name
    conversation.display_initial = label[:1].upper() or '?'
    when = conversation.last_message_at or conversation.started_at
    conversation.when_label = _when_label(when) or 'Sin fecha'
    conversation.list_when = _list_when(when)


_MEDIA_ORIGIN = 'https://automations-gowa.8rktet.easypanel.host'


def _as_dict(value):
    return value if isinstance(value, dict) else {}


def _absolute_media_url(raw):
    raw = (raw or '').strip()
    if not raw or raw.startswith('data:'):
        return ''
    if raw.startswith(('http://', 'https://')):
        return raw
    return _MEDIA_ORIGIN.rstrip('/') + '/' + raw.lstrip('/')


def _media_of(msg):
    meta = _as_dict(msg.metadata)
    info = _as_dict(meta.get('media_info'))
    payload = _as_dict(meta.get('original_payload'))
    pinfo = _as_dict(payload.get('media_info'))
    kind = (msg.message_type or '').strip().lower()
    raw = meta.get('media_url') or meta.get('media_path') or ''
    if not raw:
        raw = payload.get(kind) or payload.get('image') or payload.get('video') or payload.get('audio') or payload.get('document') or payload.get('sticker') or ''
    if not isinstance(raw, str):
        raw = ''
    url = _absolute_media_url(raw)
    mime = (meta.get('mime_type') or info.get('mime_type') or pinfo.get('mime_type') or '')
    mime = mime.split(';', 1)[0].strip().lower()
    name = (meta.get('file_name') or info.get('file_name') or pinfo.get('file_name') or '').strip()
    if kind in ('image', 'sticker') or mime.startswith('image/'):
        view = 'image'
    elif kind == 'video' or mime.startswith('video/'):
        view = 'video'
    elif kind in ('audio', 'ptt', 'voice') or mime.startswith('audio/'):
        view = 'audio'
    elif url:
        view = 'file'
    else:
        view = ''
    return url, view, name or kind


def _doc_kind(name, mime):
    ext = ''
    if isinstance(name, str) and '.' in name:
        ext = name.rsplit('.', 1)[-1].lower()
    mime = (mime or '').split(';', 1)[0].strip().lower()
    if ext == 'pdf' or mime == 'application/pdf':
        return 'pdf'
    if ext in ('xlsx', 'xlsm', 'csv') or mime in (
        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        'application/vnd.ms-excel.sheet.macroenabled.12',
        'text/csv',
    ):
        return 'sheet'
    if ext == 'docx' or 'wordprocessingml' in mime:
        return 'docx'
    if ext in ('txt', 'text') or mime.startswith('text/'):
        return 'text'
    return ''


def _gowa_media_host():
    configured = urlparse(getattr(settings, 'GOWA_BASE_URL', '') or _MEDIA_ORIGIN).netloc
    return configured or urlparse(_MEDIA_ORIGIN).netloc


def _fetch_media(url, limit=20 * 1024 * 1024):
    host = _gowa_media_host()
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https') or parsed.netloc != host:
        return None, 'Este archivo no se puede abrir desde aquí.'
    # El certificado del servidor de medios está vencido; solo se omite para ese host.
    context = ssl._create_unverified_context()
    headers = gowa_headers()
    headers['Accept'] = '*/*'
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=40, context=context) as response:
            chunks = []
            total = 0
            while True:
                part = response.read(65536)
                if not part:
                    break
                total += len(part)
                if total > limit:
                    return None, 'El archivo es demasiado grande para verlo aquí.'
                chunks.append(part)
            return b''.join(chunks), ''
    except Exception:
        return None, 'No se pudo abrir el archivo.'


_XLSX_NS = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'


def _xlsx_rows(data, limit=200):
    book = zipfile.ZipFile(BytesIO(data))
    strings = []
    if 'xl/sharedStrings.xml' in book.namelist():
        root = ET.fromstring(book.read('xl/sharedStrings.xml'))
        for item in root.findall(f'{{{_XLSX_NS}}}si'):
            strings.append(''.join(node.text or '' for node in item.iter(f'{{{_XLSX_NS}}}t')))
    sheet = next((name for name in book.namelist() if name.startswith('xl/worksheets/sheet')), '')
    if not sheet:
        return []
    root = ET.fromstring(book.read(sheet))
    rows = []
    for row in root.findall(f'{{{_XLSX_NS}}}sheetData/{{{_XLSX_NS}}}row'):
        cells = []
        for cell in row.findall(f'{{{_XLSX_NS}}}c'):
            ref = cell.get('r') or ''
            col = ''.join(ch for ch in ref if ch.isalpha())
            index = 0
            for ch in col:
                index = index * 26 + (ord(ch.upper()) - 64)
            index = max(index - 1, len(cells))
            value = cell.find(f'{{{_XLSX_NS}}}v')
            text = ''
            if value is not None and value.text:
                if cell.get('t') == 's':
                    try:
                        text = strings[int(value.text)]
                    except (ValueError, IndexError):
                        text = value.text
                else:
                    text = value.text
            inline = cell.find(f'{{{_XLSX_NS}}}is')
            if inline is not None:
                text = ''.join(node.text or '' for node in inline.iter(f'{{{_XLSX_NS}}}t'))
            while len(cells) < index:
                cells.append('')
            cells.append(text)
        rows.append(cells)
        if len(rows) >= limit:
            break
    return rows


def _csv_rows(data, limit=200):
    text = data.decode('utf-8-sig', errors='replace')
    rows = []
    for row in csv.reader(StringIO(text)):
        rows.append(row)
        if len(rows) >= limit:
            break
    return rows


def _table_html(title, rows):
    body = []
    for row in rows:
        cells = ''.join(f'<td>{escape(cell)}</td>' for cell in row)
        body.append(f'<tr>{cells}</tr>')
    table = ''.join(body) or '<tr><td>La hoja está vacía.</td></tr>'
    note = '<p class="note">Se muestran las primeras 200 filas.</p>' if len(rows) >= 200 else ''
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        f'<title>{escape(title)}</title>'
        '<style>body{font-family:sans-serif;margin:0;color:#142033}'
        'table{border-collapse:collapse;width:100%}td{border:1px solid #e4e0d6;padding:.35rem .5rem;font-size:.85rem;vertical-align:top}'
        'tr:first-child td{font-weight:700;background:#f7f3ea}'
        '.note{color:#5c6b80;font-size:.8rem;padding:.6rem .8rem}</style></head><body>'
        f'{note}<table>{table}</table></body></html>'
    )


def _docx_html(title, data):
    book = zipfile.ZipFile(BytesIO(data))
    root = ET.fromstring(book.read('word/document.xml'))
    texts = []
    for node in root.iter('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t'):
        if node.text:
            texts.append(node.text)
    body = escape(' '.join(texts)) or 'El documento no tiene texto.'
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        f'<title>{escape(title)}</title>'
        '<style>body{font-family:sans-serif;margin:1.2rem;line-height:1.5;color:#142033;white-space:pre-wrap}</style>'
        f'</head><body>{body}</body></html>'
    )


def _message_html(title, text):
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        f'<title>{escape(title)}</title></head>'
        f'<body style="font-family:sans-serif;margin:1.2rem;color:#142033">{escape(text)}</body></html>'
    )


def _http_url(value):
    value = (value or '').strip() if isinstance(value, str) else ''
    if value.startswith(('http://', 'https://')):
        return value
    return ''


def _short_host(url):
    host = urlparse(url).netloc.lower()
    if host.startswith('www.'):
        host = host[4:]
    return host


def _ad_of(msg):
    meta = _as_dict(msg.metadata)
    referral = _as_dict(meta.get('referral')) or _as_dict(_as_dict(meta.get('original_payload')).get('referral'))
    source_app = str(referral.get('source_app') or meta.get('source_app') or '').strip().lower()
    if source_app != 'facebook':
        return None
    title = str(referral.get('ad_title') or meta.get('ad_title') or '').strip()
    body = str(referral.get('ad_body') or meta.get('ad_body') or '').strip()
    thumb = _http_url(referral.get('thumbnail_url'))
    source_url = _http_url(referral.get('source_url') or meta.get('source_url'))
    media_url = _http_url(referral.get('media_url') or meta.get('referral_media_url'))
    if not (title or body or thumb):
        return None
    source_type = str(referral.get('source_type') or meta.get('source_type') or '').strip().lower()
    media_type = str(referral.get('media_type') or meta.get('referral_media_type') or '').strip().upper()
    return {
        'title': title,
        'body': body,
        'thumb': thumb,
        'video': media_type == 'VIDEO',
        'href': source_url or media_url,
        'source_label': _short_host(source_url) or 'facebook',
        'is_ad': source_type in ('ad', 'post') or bool(title),
    }


def _reply_stub(msg):
    meta = _as_dict(msg.metadata)
    payload = _as_dict(meta.get('original_payload'))
    replied_id = str(payload.get('replied_to_id') or meta.get('replied_to_id') or '').strip()
    quoted = payload.get('quoted_body')
    if quoted is None:
        quoted = meta.get('quoted_body')
    quoted = ' '.join(quoted.split()) if isinstance(quoted, str) else ''
    sender = str(payload.get('replied_to_sender') or meta.get('replied_to_sender') or '').strip()
    if not replied_id and not quoted:
        return None
    return {'id': replied_id, 'body': quoted, 'sender': sender}


def _chat_preview(chat):
    """GOWA no manda el texto en GET /chats. El preview llega con el historial."""
    if not isinstance(chat, dict):
        return ''
    for key in ('last_message', 'last_message_content', 'preview', 'snippet'):
        value = chat.get(key)
        if isinstance(value, dict):
            value = value.get('content') or value.get('text') or value.get('body')
        if isinstance(value, str) and value.strip():
            return ' '.join(value.split())[:140]
    return ''


def _thread_preview(thread):
    if not thread:
        return ''
    # El historial de GOWA llega del más nuevo al más viejo; el hilo ya queda ordenado.
    return _quote_preview(thread[-1])[:140]


def _thread_stamp(thread):
    if not thread:
        return ''
    last = thread[-1]
    return str(getattr(last, 'external_id', '') or getattr(last, 'id', '') or '')


def _latest_stamp(row):
    if not isinstance(row, dict):
        return ''
    return str(row.get('id') or '').strip()


def _quote_preview(message):
    content = ' '.join((message.content or '').split())
    if content:
        return content
    _, _, name = _media_of(message)
    labels = {
        'image': 'Imagen',
        'video': 'Video',
        'audio': 'Audio',
        'ptt': 'Audio',
        'voice': 'Audio',
        'document': 'Documento',
        'sticker': 'Sticker',
    }
    kind = (message.message_type or '').strip().lower()
    label = labels.get(kind, 'Mensaje')
    if name and name != kind:
        return f'{label} · {name}'
    return label


def _business_digits():
    number = SiteSettings.load().whatsapp_number or ''
    return ''.join(ch for ch in number if ch.isdigit())


def _is_business_jid(value, business_digits):
    digits = ''.join(ch for ch in (value or '') if ch.isdigit())
    if not digits or not business_digits:
        return False
    return digits == business_digits or digits.endswith(business_digits) or business_digits.endswith(digits)


def _attach_replies(thread):
    stubs = {}
    for msg in thread:
        msg.reply = None
        stub = _reply_stub(msg)
        if stub:
            stubs[msg.id] = stub
    if not stubs:
        return
    ids = [stub['id'] for stub in stubs.values() if stub['id']]
    found = {}
    if ids:
        for item in N8nMessage.objects.filter(external_id__in=ids):
            found[item.external_id] = item
    business_digits = _business_digits()
    for msg in thread:
        stub = stubs.get(msg.id)
        if not stub:
            continue
        original = found.get(stub['id'])
        body = stub['body']
        if original:
            if not original.is_incoming:
                name = 'MixLab'
            else:
                name = _clean_name(original.sender_name) or 'Cliente'
            body = body or _quote_preview(original)
        elif _is_business_jid(stub['sender'], business_digits):
            name = 'MixLab'
        else:
            name = 'Mensaje'
        if not body:
            continue
        msg.reply = {'name': name, 'body': body[:220]}


def _sender_label(msg):
    incoming = bool(getattr(msg, 'is_incoming', False))
    sender = _clean_name(getattr(msg, 'sender_name', ''))
    kind = str(getattr(msg, 'sender_type', '') or '').strip().lower()
    meta = _as_dict(getattr(msg, 'metadata', None))
    source = str(meta.get('sent_from') or '').strip().lower()
    if incoming:
        return sender or 'Cliente'
    if kind in ('ai', 'ia', 'bot') or source in ('ai', 'ia', 'bot'):
        return 'IA'
    if getattr(msg, 'is_automated', False) or kind in ('automation', 'n8n', 'automated') or source in ('n8n', 'automation'):
        return 'Automatización'
    if kind in ('staff', 'inbox') or source == 'inbox':
        return sender or 'Usuario'
    return 'Otro dispositivo'


def _staff_label(user):
    name = ''
    if user is not None:
        name = (user.get_full_name() or '').strip() or (user.get_username() or '').strip()
    return name[:255] or 'Usuario'


def _remember_inbox_send(conversation, user, message_id, kind, caption):
    message_id = str(message_id or '').strip()
    if not message_id or conversation is None:
        return
    name = _staff_label(user)
    now = timezone.now()
    message = N8nMessage.objects.filter(external_id=message_id).first()
    if message:
        meta = dict(_as_dict(message.metadata))
        meta['sent_from'] = 'inbox'
        message.sender_type = 'staff'
        message.sender_name = name
        message.is_automated = False
        message.metadata = meta
        message.save(update_fields=['sender_type', 'sender_name', 'is_automated', 'metadata'])
        return
    try:
        N8nMessage.objects.create(
            external_id=message_id[:255],
            conversation=conversation,
            customer=conversation.customer,
            sender_type='staff',
            sender_name=name,
            content=(caption or None),
            message_type=(kind or 'text')[:50],
            is_incoming=False,
            is_automated=False,
            timestamp=now,
            metadata={'sent_from': 'inbox', 'chat_jid': _chat_jid(conversation)},
            created_at=now,
        )
    except DatabaseError:
        return


def _decorate_thread(thread):
    last_day = None
    last_key = None
    for msg in thread:
        when = msg.timestamp or msg.created_at
        local = timezone.localtime(when) if when else None
        day = local.date() if local else None
        incoming = bool(msg.is_incoming)
        msg.sender_label = _sender_label(msg)
        msg.show_day = day != last_day
        key = (incoming, msg.sender_label)
        msg.show_sender = (not incoming) or msg.show_day or key != last_key
        last_day = day
        last_key = key
        msg.media_url, msg.media_view, msg.media_name = _media_of(msg)
        meta = _as_dict(msg.metadata)
        msg.media_kind = _doc_kind(msg.media_name, meta.get('mime_type')) if msg.media_view == 'file' else ''
        msg.caption = _visible_caption(msg)
        msg.media_src = ''
        msg.ad = _ad_of(msg)
        msg.is_automated = bool(msg.is_automated)
        if msg.is_automated:
            msg.show_sender = True
    _attach_replies(thread)
    return thread


def _jid_phone(jid):
    user = str(jid or '').split('@', 1)[0]
    digits = ''.join(ch for ch in user if ch.isdigit())
    return digits or user[:50]


def _parse_gowa_time(value):
    if not value:
        return None
    parsed = parse_datetime(str(value))
    if parsed is None:
        return None
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.utc)
    return parsed


def _conversation_for_chat(chat):
    """Ubica o crea la conversación local para poder abrir el chat del inbox."""
    jid = str(chat.get('jid') or '').strip()
    name = _clean_name(chat.get('name'))
    phone = _jid_phone(jid)
    conversation = (
        N8nConversation.objects.select_related('customer')
        .filter(external_id=jid)
        .first()
    )
    if conversation is None and phone:
        customer = N8nCustomer.objects.filter(phone=phone).first()
        if customer:
            conversation = (
                N8nConversation.objects.select_related('customer')
                .filter(customer=customer)
                .order_by('-last_message_at', '-id')
                .first()
            )
    if conversation is None:
        now = timezone.now()
        customer = None
        if phone:
            customer = N8nCustomer.objects.filter(phone=phone).first()
            if customer is None:
                customer = N8nCustomer.objects.create(
                    phone=phone[:50],
                    name=name or None,
                    metadata={},
                    created_at=now,
                    updated_at=now,
                )
        conversation = N8nConversation.objects.create(
            external_id=jid,
            customer=customer,
            channel='whatsapp',
            started_at=_parse_gowa_time(chat.get('created_at')) or now,
            last_message_at=_parse_gowa_time(chat.get('last_message_time')),
            status='active',
            source='gowa',
            metadata={'chat_jid': jid},
            created_at=now,
            updated_at=now,
        )
        conversation.customer = customer
    meta = conversation.metadata if isinstance(conversation.metadata, dict) else {}
    if meta.get('chat_jid') != jid:
        meta = dict(meta)
        meta['chat_jid'] = jid
        conversation.metadata = meta
        conversation.save(update_fields=['metadata'])
    conversation.chat_jid = jid
    conversation.gowa_name = name
    conversation.last_preview = _chat_preview(chat)
    gowa_when = _parse_gowa_time(chat.get('last_message_time') or chat.get('updated_at'))
    if gowa_when:
        conversation.last_message_at = gowa_when
    return conversation


def _chat_matches(conversation, q, status, role):
    if status and (conversation.status or '').lower() != status.lower():
        return False
    customer = conversation.customer
    if role == 'cliente' and not (customer and customer.is_customer):
        return False
    if role == 'proveedor' and not (customer and customer.is_supplier):
        return False
    if role == 'equipo' and not (customer and customer.is_team_member):
        return False
    if role == 'sin_rol' and customer and (
        customer.is_customer or customer.is_supplier or customer.is_team_member
    ):
        return False
    if not q:
        return True
    needle = q.lower()
    haystacks = [
        conversation.external_id or '',
        getattr(conversation, 'chat_jid', '') or '',
        getattr(conversation, 'gowa_name', '') or '',
        conversation.status or '',
        conversation.source or '',
    ]
    if customer:
        haystacks.extend([customer.name or '', customer.phone or ''])
    return any(needle in str(value).lower() for value in haystacks)


INBOX_PAGE_SIZE = 25


def _request_offset(request):
    try:
        return max(0, int(request.GET.get('offset') or 0))
    except (TypeError, ValueError):
        return 0


def _gowa_page(request):
    """Carga una página de chats desde GOWA. None si GOWA no responde."""
    q = (request.GET.get('q') or '').strip()
    status = (request.GET.get('estado') or '').strip()
    role = (request.GET.get('rol') or '').strip()
    offset = _request_offset(request)
    search = q if q and not q.isdigit() else ''
    rows, page, ok = fetch_chats(limit=INBOX_PAGE_SIZE, offset=offset, search=search)
    if not ok:
        return None
    conversations = []
    seen = set()
    for chat in rows:
        conversation = _conversation_for_chat(chat)
        if conversation.id in seen or not _chat_matches(conversation, q, status, role):
            continue
        seen.add(conversation.id)
        conversations.append(conversation)
    returned = int(page.get('returned') or 0)
    total = int(page.get('total') or 0)
    page_offset = int(page.get('offset') or offset)
    # GOWA avanza por los ítems que devolvió, no por un cursor.
    next_offset = page_offset + returned
    if total:
        has_more = returned > 0 and next_offset < total
    else:
        has_more = returned >= INBOX_PAGE_SIZE
    return {
        'conversations': conversations,
        'total': total or len(conversations),
        'next_offset': next_offset,
        'has_more': has_more,
        'q': q,
        'estado': status,
        'rol': role,
    }


class _GowaThreadMessage:
    def __init__(self, row, local=None):
        self.id = local.id if local else 0
        self.external_id = str(row.get('id') or '')
        self.content = row.get('content') if isinstance(row.get('content'), str) else ''
        self.message_type = str(row.get('media_type') or 'text')
        self.is_incoming = not bool(row.get('is_from_me'))
        self.sender_name = str(getattr(local, 'sender_name', '') or row.get('sender_display_name') or '')
        self.sender_type = str(getattr(local, 'sender_type', '') or ('customer' if self.is_incoming else 'team'))
        self.timestamp = _parse_gowa_time(row.get('timestamp') or row.get('created_at'))
        self.created_at = self.timestamp
        self.metadata = dict(local.metadata) if local and isinstance(local.metadata, dict) else {}
        self.is_automated = bool(local.is_automated) if local else False
        media_url = row.get('url') if isinstance(row.get('url'), str) else ''
        if media_url:
            self.metadata['media_url'] = media_url
        filename = row.get('filename')
        if isinstance(filename, str) and filename.strip():
            self.metadata['file_name'] = filename.strip()


def _chat_jid(conversation):
    meta = conversation.metadata if isinstance(conversation.metadata, dict) else {}
    chat_jid = meta.get('chat_jid') or getattr(conversation, 'chat_jid', '') or conversation.external_id
    conversation.chat_jid = chat_jid
    return chat_jid


def _thread_from_gowa(conversation, rows=None):
    chat_jid = _chat_jid(conversation)
    if rows is None:
        rows = fetch_chat_messages(chat_jid)
    if not rows:
        return []
    local_by_id = {
        item.external_id: item
        for item in N8nMessage.objects.filter(external_id__in=list(rows))
    }
    thread = [
        _GowaThreadMessage(row, local_by_id.get(message_id))
        for message_id, row in rows.items()
    ]
    thread.sort(key=lambda item: (item.timestamp or timezone.now(), item.external_id))
    return thread


def _build_thread(conversation, rows_by_jid=None):
    chat_jid = _chat_jid(conversation)
    rows = None if rows_by_jid is None else (rows_by_jid.get(chat_jid) or {})
    local = list(
        N8nMessage.objects.filter(conversation_id=conversation.id).order_by('timestamp', 'id')
    )
    if rows:
        thread = _thread_from_gowa(conversation, rows=rows)
        seen = {item.external_id for item in thread if item.external_id}
        for message in local:
            if message.external_id and message.external_id not in seen:
                hydrate_messages(chat_jid, [message], rows=rows)
                thread.append(message)
        thread.sort(key=lambda item: (item.timestamp or item.created_at or timezone.now(), str(item.id)))
    elif local:
        hydrate_messages(chat_jid, local, rows=rows)
        thread = local
    else:
        thread = _thread_from_gowa(conversation, rows=rows)
    thread = _decorate_thread(thread)
    _attach_media_sources(conversation, thread)
    return thread


def _visible_caption(msg):
    caption = (msg.content or '').strip()
    if not caption or not getattr(msg, 'media_url', ''):
        return caption
    plain = caption.replace('🖼️', '').replace('📷', '').replace('🎥', '').strip().lower()
    name = str(getattr(msg, 'media_name', '') or '').strip().lower()
    placeholders = {'image', 'imagen', 'video', 'audio', 'sticker', 'document', 'documento', name}
    if plain in placeholders or caption.lower() == name:
        return ''
    return caption


def _attach_media_sources(conversation, thread):
    for msg in thread or []:
        external_id = str(getattr(msg, 'external_id', '') or '').strip()
        if getattr(msg, 'media_url', '') and external_id and getattr(msg, 'media_view', '') in ('image', 'video', 'audio'):
            msg.media_src = reverse('store:inbox_media', args=[conversation.id, external_id])
        else:
            msg.media_src = ''


def _pane_payload(request, conversation, thread):
    context = {
        'selected': conversation,
        'thread': thread,
        'last_message_id': thread[-1].id if thread else 0,
    }
    return {
        'id': conversation.id,
        'name': conversation.display_name,
        'last_label': conversation.when_label,
        'last_message_id': context['last_message_id'],
        'stamp': _thread_stamp(thread),
        'when': conversation.list_when,
        'stage': getattr(conversation, 'stage_label', '') or '',
        'chat': render_to_string('store/inbox/_chat.html', context, request),
        'funnel': render_to_string('store/inbox/_funnel.html', context, request),
        'contact': render_to_string('store/inbox/_contact.html', context, request),
        'analysis': render_to_string('store/inbox/_analysis.html', context, request),
        'message_count': len(thread),
        'preview': _thread_preview(thread),
    }


def _preload_threads(request, conversations, selected=None):
    """Arma el hilo de cada chat de la página para abrirlo sin otra petición."""
    targets = list(conversations or [])
    if selected and all(item.id != selected.id for item in targets):
        targets.append(selected)
    rows_by_jid = prefetch_chat_messages([_chat_jid(item) for item in targets])
    threads = {}
    built = {}
    for item in targets:
        _apply_display(item)
        built[item.id] = _build_thread(item, rows_by_jid)
    _attach_opportunities(targets)
    for item in targets:
        _attach_analysis(item)
        _attach_registration(item)
        threads[str(item.id)] = _pane_payload(request, item, built[item.id])
    return threads, built


def _filtered_conversations(request):
    qs = N8nConversation.objects.select_related('customer')
    q = (request.GET.get('q') or '').strip()
    status = (request.GET.get('estado') or '').strip()
    role = (request.GET.get('rol') or '').strip()
    if q:
        qs = qs.filter(
            Q(customer__name__icontains=q)
            | Q(customer__phone__icontains=q)
            | Q(status__icontains=q)
            | Q(external_id__icontains=q)
            | Q(source__icontains=q)
        )
    if status:
        qs = qs.filter(status__iexact=status)
    if role == 'cliente':
        qs = qs.filter(customer__is_customer=True)
    elif role == 'proveedor':
        qs = qs.filter(customer__is_supplier=True)
    elif role == 'equipo':
        qs = qs.filter(customer__is_team_member=True)
    elif role == 'sin_rol':
        qs = qs.filter(
            Q(customer__isnull=True)
            | Q(
                customer__is_customer=False,
                customer__is_supplier=False,
                customer__is_team_member=False,
            )
        )
    return qs.order_by('-last_message_at', '-started_at', '-id'), q, status, role


def _load_inbox(request, conversation_id=None):
    page = _gowa_page(request)
    if page is None:
        qs, q, status, role = _filtered_conversations(request)
        conversations = list(qs[:INBOX_PAGE_SIZE])
        total = qs.count()
        next_offset = 0
        has_more = False
    else:
        conversations = page['conversations']
        q = page['q']
        status = page['estado']
        role = page['rol']
        total = page['total']
        next_offset = page['next_offset']
        has_more = page['has_more']
    for item in conversations:
        _apply_display(item)

    selected = None
    if conversation_id:
        selected = get_object_or_404(
            N8nConversation.objects.select_related('customer'),
            id=conversation_id,
        )
        _apply_display(selected)
    elif conversations:
        selected = conversations[0]

    targets = list(conversations)
    if selected and all(item.id != selected.id for item in targets):
        targets.append(selected)
    _attach_opportunities(targets)
    _attach_analysis(selected)
    _attach_registration(selected)
    # Solo el chat abierto: el resto de hilos se pide cuando la fila está visible.
    threads, built = ({}, {})
    if selected:
        threads, built = _preload_threads(request, [selected], selected)
    thread = built.get(selected.id, []) if selected else []
    if selected:
        selected.last_preview = _thread_preview(thread)

    return {
        'conversations': conversations,
        'selected': selected,
        'thread': thread,
        'threads': threads,
        'q': q,
        'estado': status,
        'rol': role,
        'total': total,
        'next_offset': next_offset,
        'has_more': has_more,
        'last_message_id': thread[-1].id if thread else 0,
        'thread_stamp': _thread_stamp(thread),
    }


def _mark_read(conversation_id, message_id):
    message_id = int(message_id or 0)
    if message_id <= 0:
        return
    alert, created = InboxAlert.objects.get_or_create(
        conversation_id=conversation_id,
        defaults={
            'last_message_id': message_id,
            'last_read_message_id': message_id,
        },
    )
    if created:
        return
    changed = []
    if message_id > alert.last_read_message_id:
        alert.last_read_message_id = message_id
        changed.append('last_read_message_id')
    if message_id > alert.last_message_id:
        alert.last_message_id = message_id
        changed.append('last_message_id')
    if changed:
        changed.append('updated_at')
        alert.save(update_fields=changed)


def _stamp_unread(conversations):
    ids = [item.id for item in conversations]
    alerts = {
        alert.conversation_id: alert
        for alert in InboxAlert.objects.filter(conversation_id__in=ids)
    } if ids else {}
    for item in conversations:
        alert = alerts.get(item.id)
        item.is_unread = bool(alert and alert.is_unread)


def _workflow_steps(stage):
    keys = [key for key, _label in SALES_STAGES]
    known = stage in keys
    index = keys.index(stage) if known else -1
    steps = []
    for position, (key, label) in enumerate(SALES_STAGES):
        if known and position < index:
            state = 'done'
        elif known and position == index:
            state = 'current'
        else:
            state = 'todo'
        steps.append({'key': key, 'label': label, 'state': state})
    if stage and not known:
        steps.append({
            'key': stage,
            'label': STAGE_LABELS.get(stage, stage),
            'state': 'current',
        })
    return steps


def _stamp_opportunity(conversation, opportunity):
    conversation.opportunity = opportunity
    conversation.workflow_name = ''
    conversation.workflow_steps = []
    if not opportunity:
        conversation.stage_label = ''
        conversation.status_label = ''
        conversation.opp_first = ''
        conversation.opp_last = ''
        return
    conversation.workflow_name = WORKFLOW_NAME
    conversation.workflow_steps = _workflow_steps(opportunity.current_stage or '')
    conversation.stage_label = STAGE_LABELS.get(opportunity.current_stage, opportunity.current_stage or '')
    conversation.status_label = STATUS_LABELS.get(opportunity.status, opportunity.status or '')
    conversation.opp_first = _when_label(opportunity.first_contact_at)
    meta = opportunity.metadata if isinstance(opportunity.metadata, dict) else {}
    last = meta.get('last_message_at')
    parsed = parse_datetime(str(last)) if last else None
    if parsed and timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.utc)
    conversation.opp_last = _when_label(parsed) if parsed else _when_label(opportunity.updated_at)


def _analysis_lines(value):
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, dict):
        for key in ('text', 'label', 'name', 'question', 'objection', 'item', 'value'):
            item = value.get(key)
            if isinstance(item, str) and item.strip():
                return [item.strip()]
        return []
    if isinstance(value, list):
        lines = []
        for item in value:
            lines.extend(_analysis_lines(item))
        return lines
    return []


def _attach_analysis(conversation):
    if not conversation:
        return
    conversation.analysis = None
    try:
        row = (
            N8nConversationAnalysis.objects
            .filter(conversation_id=conversation.id)
            .order_by('-analyzed_at', '-id')
            .first()
        )
    except DatabaseError:
        return
    if not row:
        return
    conversation.analysis = {
        'summary': (row.summary or '').strip(),
        'intent': (row.customer_intent or '').strip(),
        'interest': (row.product_interest or '').strip(),
        'next_action': (row.next_action or '').strip(),
        'objections': _analysis_lines(row.objections),
        'missing': _analysis_lines(row.missing_information),
        'questions': _analysis_lines(row.customer_questions),
        'flags': [label for field, label in ANALYSIS_FLAGS if getattr(row, field)],
        'when': _when_label(row.analyzed_at),
    }


def _attach_opportunities(conversations):
    ids = [item.id for item in conversations]
    for item in conversations:
        _stamp_opportunity(item, None)
    if not ids:
        return
    chosen = {}
    for opportunity in N8nOpportunity.objects.filter(conversation_id__in=ids).order_by('id'):
        key = f'wf02-conversation-{opportunity.conversation_id}'
        current = chosen.get(opportunity.conversation_id)
        if current is None or opportunity.external_id == key:
            chosen[opportunity.conversation_id] = opportunity
    for item in conversations:
        _stamp_opportunity(item, chosen.get(item.id))
    _stamp_facebook(conversations)


def _meta_is_facebook(value):
    if isinstance(value, dict):
        app = value.get('source_app')
        if isinstance(app, str) and app.strip().lower() == 'facebook':
            return True
        return any(
            _meta_is_facebook(child)
            for child in value.values()
            if isinstance(child, (dict, list))
        )
    if isinstance(value, list):
        return any(_meta_is_facebook(child) for child in value[:20])
    return False


def _stamp_facebook(conversations):
    for item in conversations:
        opportunity = getattr(item, 'opportunity', None)
        item.from_facebook = _meta_is_facebook(item.metadata) or _meta_is_facebook(
            getattr(opportunity, 'metadata', None)
        )
    pending = [item.id for item in conversations if not item.from_facebook]
    if not pending:
        return
    found = set(
        N8nMessage.objects.filter(conversation_id__in=pending).filter(
            Q(metadata__source_app__iexact='facebook')
            | Q(metadata__referral__source_app__iexact='facebook')
            | Q(metadata__original_payload__referral__source_app__iexact='facebook')
        ).values_list('conversation_id', flat=True).distinct()
    )
    for item in conversations:
        if item.id in found:
            item.from_facebook = True


def _alert_payload(conversation, alert):
    _apply_display(conversation)
    subtitle = 'Grupo' if conversation.is_group else (conversation.display_phone or 'Sin celular')
    return {
        'id': conversation.id,
        'name': conversation.display_name,
        'when': conversation.when_label,
        'subtitle': subtitle,
        'stage': getattr(conversation, 'stage_label', '') or '',
        'facebook': bool(getattr(conversation, 'from_facebook', False)),
        'unread': alert.is_unread,
        'last_message_id': alert.last_message_id,
        'href': reverse('store:inbox_conversation', args=[conversation.id]),
    }


def _api_key_ok(request):
    expected = (SiteSettings.load().wa_n8n_api_key or '').strip()
    provided = (request.headers.get('x-api-key') or '').strip()
    if not expected or not provided:
        return False
    return hmac.compare_digest(provided, expected)


def _ajax_payload(request, context):
    selected = context['selected']
    return {
        'id': selected.id if selected else None,
        'name': selected.display_name if selected else '',
        'last_label': selected.when_label if selected else '',
        'last_message_id': context['last_message_id'],
        'stamp': context.get('thread_stamp') or '',
        'when': selected.list_when if selected else '',
        'preview': _thread_preview(context.get('thread') or []),
        'stage': getattr(selected, 'stage_label', '') if selected else '',
        'chat': render_to_string('store/inbox/_chat.html', context, request),
        'funnel': render_to_string('store/inbox/_funnel.html', context, request),
        'contact': render_to_string('store/inbox/_contact.html', context, request),
        'analysis': render_to_string('store/inbox/_analysis.html', context, request),
    }


@staff_member_required
def inbox(request, conversation_id=None):
    ready, error = _tables_ready()
    if not ready:
        return render(request, 'store/inbox.html', {
            'ready': False,
            'schema_error': error,
        })

    ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    # La página completa sale sin esperar a GOWA. El hilo se pide después.
    if not ajax and request.GET.get('leer') != '1':
        return render(request, 'store/inbox.html', {
            'ready': True,
            'shell': True,
            'conversations': [],
            'selected': None,
            'thread': [],
            'threads': {},
            'q': (request.GET.get('q') or '').strip(),
            'estado': (request.GET.get('estado') or '').strip(),
            'rol': (request.GET.get('rol') or '').strip(),
            'total': 0,
            'next_offset': 0,
            'has_more': False,
            'last_message_id': 0,
            'boot_id': conversation_id or '',
            'slash_commands': slash_commands(),
        })

    context = _load_inbox(request, conversation_id)
    selected = context['selected']
    opened = request.GET.get('leer') == '1' or (conversation_id and not ajax)
    if selected and opened:
        _mark_read(selected.id, context['last_message_id'])
    _stamp_unread(context['conversations'])
    context['ready'] = True
    context['slash_commands'] = slash_commands()
    if ajax:
        return JsonResponse(_ajax_payload(request, context))
    return render(request, 'store/inbox.html', context)


@staff_member_required
@require_GET
def inbox_chats(request):
    """Devuelve la siguiente página de chats de GOWA para la lista lateral."""
    ready, error = _tables_ready()
    if not ready:
        return JsonResponse({'ok': False, 'error': error}, status=400)
    page = _gowa_page(request)
    if page is None:
        return JsonResponse({
            'ok': False,
            'html': '',
            'count': 0,
            'has_more': False,
            'next_offset': _request_offset(request),
        }, status=502)
    conversations = page['conversations']
    for item in conversations:
        _apply_display(item)
    _attach_opportunities(conversations)
    _stamp_unread(conversations)
    selected = None
    try:
        selected_id = int(request.GET.get('selected') or 0)
    except (TypeError, ValueError):
        selected_id = 0
    if selected_id:
        selected = type('SelectedChat', (), {'id': selected_id})()
    html = render_to_string('store/inbox/_rows.html', {
        'conversations': conversations,
        'selected': selected,
    }, request)
    return JsonResponse({
        'ok': True,
        'html': html,
        'count': len(conversations),
        'total': page['total'],
        'next_offset': page['next_offset'],
        'has_more': page['has_more'],
    })


@staff_member_required
@require_GET
def inbox_threads(request):
    """Precarga los hilos de los chats visibles, no de toda la página."""
    ready, error = _tables_ready()
    if not ready:
        return JsonResponse({'ok': False, 'error': error}, status=400)
    ids = []
    for part in (request.GET.get('ids') or '').split(','):
        try:
            conversation_id = int(part)
        except (TypeError, ValueError):
            continue
        if conversation_id > 0 and conversation_id not in ids:
            ids.append(conversation_id)
        if len(ids) >= 10:
            break
    found = {
        item.id: item
        for item in N8nConversation.objects.select_related('customer').filter(id__in=ids)
    }
    conversations = [found[conversation_id] for conversation_id in ids if conversation_id in found]
    threads, _built = _preload_threads(request, conversations)
    return JsonResponse({'ok': True, 'threads': threads})


@csrf_exempt
@require_POST
def inbox_notify(request):
    """n8n llama esto después de guardar un mensaje."""
    if not _api_key_ok(request):
        return JsonResponse({'ok': False}, status=403)
    try:
        body = json.loads(request.body.decode() or '{}')
    except (UnicodeDecodeError, json.JSONDecodeError):
        body = request.POST
    if not isinstance(body, dict):
        body = {}
    try:
        conversation_id = int(body.get('conversation_id') or 0)
    except (TypeError, ValueError):
        conversation_id = 0
    if conversation_id <= 0 or not N8nConversation.objects.filter(id=conversation_id).exists():
        return JsonResponse({'ok': False, 'error': 'conversation_id'}, status=400)
    try:
        message_id = int(body.get('message_id') or 0)
    except (TypeError, ValueError):
        message_id = 0
    if message_id <= 0:
        message_id = (
            N8nMessage.objects.filter(conversation_id=conversation_id)
            .order_by('-id')
            .values_list('id', flat=True)
            .first()
            or 0
        )
    if message_id <= 0:
        return JsonResponse({'ok': True, 'pending': True})
    alert, created = InboxAlert.objects.get_or_create(
        conversation_id=conversation_id,
        defaults={'last_message_id': message_id, 'last_read_message_id': 0},
    )
    if not created and message_id > alert.last_message_id:
        alert.last_message_id = message_id
        alert.save(update_fields=['last_message_id', 'updated_at'])
    return JsonResponse({'ok': True, 'unread': alert.is_unread})


@staff_member_required
@require_GET
@xframe_options_sameorigin
def inbox_file(request, message_id):
    """Muestra un documento del chat dentro del inbox, sin forzar descarga."""
    message = get_object_or_404(
        N8nMessage.objects.select_related('conversation'),
        id=message_id,
    )
    if message.conversation_id:
        hydrate_messages(message.conversation.external_id, [message])
    url, view, name = _media_of(message)
    title = name or 'Documento'
    if view != 'file' or not url:
        return HttpResponse(_message_html(title, 'Este mensaje no tiene un archivo para ver.'), content_type='text/html')
    data, error = _fetch_media(url)
    if error and message.conversation_id and message.external_id:
        downloaded, _media = _downloaded_media_url(message.conversation, message.external_id)
        if downloaded:
            data, error = _fetch_media(downloaded, limit=50 * 1024 * 1024)
    if error:
        return HttpResponse(_message_html(title, error), content_type='text/html')
    kind = _doc_kind(name, _as_dict(message.metadata).get('mime_type'))
    ext = name.rsplit('.', 1)[-1].lower() if isinstance(name, str) and '.' in name else ''
    try:
        if kind == 'pdf':
            response = HttpResponse(data, content_type='application/pdf')
            response['Content-Disposition'] = 'inline'
            return response
        if kind == 'sheet' and ext == 'csv':
            return HttpResponse(_table_html(title, _csv_rows(data)), content_type='text/html')
        if kind == 'sheet':
            return HttpResponse(_table_html(title, _xlsx_rows(data)), content_type='text/html')
        if kind == 'docx':
            return HttpResponse(_docx_html(title, data), content_type='text/html')
        if kind == 'text':
            text = data.decode('utf-8', errors='replace')
            return HttpResponse(_message_html(title, text[:20000]), content_type='text/html')
    except (zipfile.BadZipFile, ET.ParseError, UnicodeError, KeyError, ValueError):
        return HttpResponse(_message_html(title, 'No se pudo leer este archivo.'), content_type='text/html')
    return HttpResponse(
        _message_html(title, 'Este tipo de archivo no se puede ver aquí.'),
        content_type='text/html',
    )


def _downloaded_media_url(conversation, message_id):
    media = download_message_media(_chat_jid(conversation), message_id)
    file_url = str(media.get('file_url') or '').strip()
    if file_url:
        return _absolute_media_url(file_url), media
    file_path = str(media.get('file_path') or '').strip()
    if file_path:
        return _absolute_media_url(file_path), media
    return '', media


def _media_content_type(data, filename, media_type):
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data.startswith(b'GIF87a') or data.startswith(b'GIF89a'):
        return 'image/gif'
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'image/webp'
    name = str(filename or '').lower()
    kind = str(media_type or '').lower()
    if kind in ('audio', 'ptt', 'voice') or name.endswith(('.ogg', '.opus', '.mp3', '.m4a', '.wav', '.webm')):
        if name.endswith('.mp3'):
            return 'audio/mpeg'
        if name.endswith('.wav'):
            return 'audio/wav'
        if name.endswith('.m4a'):
            return 'audio/mp4'
        return 'audio/ogg'
    if kind == 'video' or name.endswith(('.mp4', '.mov', '.webm', '.3gp')):
        return 'video/mp4'
    return 'application/octet-stream'


@staff_member_required
@require_GET
def inbox_media(request, conversation_id, message_id):
    """Sirve la imagen, el video o el audio ya descifrado por GOWA."""
    conversation = get_object_or_404(N8nConversation, id=conversation_id)
    url, media = _downloaded_media_url(conversation, message_id)
    if not url:
        return HttpResponse('No se pudo abrir el archivo.', status=404, content_type='text/plain')
    limit = 50 * 1024 * 1024
    if str(media.get('media_type') or '').lower() == 'video':
        limit = 100 * 1024 * 1024
    data, error = _fetch_media(url, limit=limit)
    if error or not data:
        return HttpResponse(error or 'No se pudo abrir el archivo.', status=502, content_type='text/plain')
    response = HttpResponse(
        data,
        content_type=_media_content_type(data, media.get('filename'), media.get('media_type')),
    )
    response['Cache-Control'] = 'private, max-age=300'
    response['Content-Disposition'] = 'inline'
    return response


def _live_chats(request):
    """Primera página de GOWA, solo para saber qué filas cambiaron."""
    q = (request.GET.get('q') or '').strip()
    status = (request.GET.get('estado') or '').strip()
    role = (request.GET.get('rol') or '').strip()
    search = q if q and not q.isdigit() else ''
    rows, _page, ok = fetch_chats(limit=INBOX_PAGE_SIZE, offset=0, search=search)
    if not ok:
        return []
    live = []
    seen = set()
    for chat in rows:
        conversation = _conversation_for_chat(chat)
        if conversation.id in seen or not _chat_matches(conversation, q, status, role):
            continue
        seen.add(conversation.id)
        _apply_display(conversation)
        live.append({
            'id': conversation.id,
            'name': conversation.display_name,
            'when': conversation.list_when or conversation.when_label,
            'last_message_time': str(chat.get('last_message_time') or chat.get('updated_at') or ''),
            'href': reverse('store:inbox_conversation', args=[conversation.id]),
        })
    return live


def _live_open_chat(request):
    """Si el último mensaje del chat abierto cambió, devuelve el hilo nuevo."""
    try:
        selected_id = int(request.GET.get('selected') or 0)
    except (TypeError, ValueError):
        selected_id = 0
    if selected_id <= 0:
        return None
    selected = (
        N8nConversation.objects.select_related('customer')
        .filter(id=selected_id)
        .first()
    )
    if selected is None:
        return None
    _apply_display(selected)
    latest = fetch_latest_message(_chat_jid(selected))
    stamp = _latest_stamp(latest)
    client_stamp = (request.GET.get('stamp') or '').strip()
    payload = {
        'id': selected.id,
        'stamp': stamp or client_stamp,
        'changed': bool(stamp) and stamp != client_stamp,
        'when': selected.list_when or selected.when_label,
        'name': selected.display_name,
    }
    if not payload['changed']:
        return payload
    _attach_opportunities([selected])
    thread = _build_thread(selected)
    stamp = _thread_stamp(thread) or stamp
    selected.last_preview = _thread_preview(thread)
    payload.update({
        'stamp': stamp,
        'changed': stamp != client_stamp,
        'when': selected.list_when or selected.when_label,
        'preview': selected.last_preview,
        'last_message_id': thread[-1].id if thread else 0,
    })
    if payload['changed']:
        payload['chat'] = render_to_string('store/inbox/_chat.html', {
            'selected': selected,
            'thread': thread,
            'last_message_id': payload['last_message_id'],
        }, request)
        if thread and thread[-1].id:
            _mark_read(selected.id, thread[-1].id)
    return payload


@staff_member_required
@require_GET
def inbox_updates(request):
    alerts = list(
        InboxAlert.objects.filter(last_message_id__gt=F('last_read_message_id'))
        .order_by('-updated_at')[:40]
    )
    conversations = {
        item.id: item
        for item in N8nConversation.objects.select_related('customer').filter(
            id__in=[alert.conversation_id for alert in alerts]
        )
    }
    _attach_opportunities(list(conversations.values()))
    items = []
    for alert in alerts:
        conversation = conversations.get(alert.conversation_id)
        if conversation is None:
            continue
        items.append(_alert_payload(conversation, alert))
    return JsonResponse({
        'items': items,
        'chats': _live_chats(request),
        'open': _live_open_chat(request),
        'revision': _inbox_revision(),
    })


def _inbox_revision():
    stamp = (
        InboxAlert.objects.order_by('-updated_at')
        .values_list('updated_at', flat=True)
        .first()
    )
    return stamp.isoformat() if stamp else ''


def _webhook_signature_ok(request):
    secret = (getattr(settings, 'GOWA_WEBHOOK_SECRET', '') or '').strip()
    if not secret:
        return True
    received = (request.headers.get('X-Hub-Signature-256') or '').strip()
    expected = 'sha256=' + hmac.new(secret.encode('utf-8'), request.body, hashlib.sha256).hexdigest()
    if not received or len(received) != len(expected):
        return False
    return hmac.compare_digest(received, expected)


def _webhook_kind(payload):
    for key, kind in (
        ('image', 'image'),
        ('video', 'video'),
        ('audio', 'audio'),
        ('ptt', 'audio'),
        ('document', 'document'),
        ('sticker', 'sticker'),
    ):
        if payload.get(key):
            return kind
    return 'text'


def _webhook_media(payload):
    for key in ('image', 'video', 'audio', 'ptt', 'document', 'sticker'):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip(), ''
        if isinstance(value, dict):
            path = value.get('path') or value.get('url') or ''
            caption = value.get('caption') or ''
            if isinstance(path, str) and path.strip():
                return path.strip(), caption if isinstance(caption, str) else ''
    return '', ''


def _store_gowa_message(envelope):
    """Guarda el mensaje del webhook y marca el inbox para refrescar."""
    event = str(envelope.get('event') or '').strip().lower()
    if event not in ('message', 'message.edited'):
        return None
    payload = envelope.get('payload') if isinstance(envelope.get('payload'), dict) else envelope
    message_id = str(payload.get('id') or '').strip()
    chat_id = str(payload.get('chat_id') or payload.get('chat_jid') or '').strip()
    if not message_id or not chat_id or chat_id.endswith('@broadcast'):
        return None
    when = _parse_gowa_time(payload.get('timestamp') or envelope.get('timestamp')) or timezone.now()
    sender_name = _clean_name(payload.get('sender_display_name') or payload.get('from_name'))
    conversation = _conversation_for_chat({
        'jid': chat_id,
        'name': sender_name,
        'last_message_time': payload.get('timestamp') or envelope.get('timestamp'),
    })
    incoming = not bool(payload.get('is_from_me'))
    body = payload.get('body') if isinstance(payload.get('body'), str) else ''
    media_path, caption = _webhook_media(payload)
    if not body and caption:
        body = caption
    metadata = {
        'chat_jid': chat_id,
        'from': payload.get('from') or '',
        'source': 'gowa_webhook',
    }
    if media_path:
        metadata['media_url'] = media_path
    if payload.get('filename'):
        metadata['file_name'] = str(payload.get('filename'))
    message = N8nMessage.objects.filter(external_id=message_id).first()
    created = False
    if message is None:
        message = N8nMessage.objects.create(
            external_id=message_id[:255],
            conversation=conversation,
            customer=conversation.customer,
            sender_type='customer' if incoming else 'team',
            sender_name=sender_name or None,
            content=body or None,
            message_type=_webhook_kind(payload),
            is_incoming=incoming,
            is_automated=False,
            timestamp=when,
            metadata=metadata,
            created_at=timezone.now(),
        )
        created = True
    elif event == 'message.edited' and body:
        message.content = body
        message.save(update_fields=['content'])
    if conversation.last_message_at is None or when >= conversation.last_message_at:
        conversation.last_message_at = when
        conversation.updated_at = timezone.now()
        conversation.save(update_fields=['last_message_at', 'updated_at'])
    alert, alert_created = InboxAlert.objects.get_or_create(
        conversation_id=conversation.id,
        defaults={
            'last_message_id': message.id,
            'last_read_message_id': 0 if incoming else message.id,
        },
    )
    if not alert_created and message.id > alert.last_message_id:
        alert.last_message_id = message.id
        if not incoming:
            alert.last_read_message_id = message.id
        alert.save(update_fields=['last_message_id', 'last_read_message_id', 'updated_at'])
    elif not alert_created:
        alert.save(update_fields=['updated_at'])
    return {
        'created': created,
        'conversation_id': conversation.id,
        'message_id': message.id,
    }


@csrf_exempt
@require_POST
def inbox_gowa_webhook(request):
    """Recibe los eventos de GOWA. No expone el cuerpo del mensaje."""
    if not _webhook_signature_ok(request):
        return JsonResponse({'ok': False}, status=403)
    try:
        envelope = json.loads(request.body.decode('utf-8') or '{}')
    except (UnicodeDecodeError, json.JSONDecodeError):
        return JsonResponse({'ok': False, 'error': 'json'}, status=400)
    if not isinstance(envelope, dict):
        return JsonResponse({'ok': False, 'error': 'json'}, status=400)
    device_id = str(envelope.get('device_id') or '').strip()
    expected_device = (getattr(settings, 'GOWA_DEVICE_ID', '') or '').strip()
    if device_id and expected_device and device_id != expected_device:
        return JsonResponse({'ok': False, 'error': 'device'}, status=403)
    stored = _store_gowa_message(envelope)
    return JsonResponse({'ok': True, 'stored': bool(stored)})


@staff_member_required
@require_GET
def inbox_events(request):
    """Avisa al inbox abierto cuando el webhook guarda un mensaje nuevo."""
    def stream():
        last = None
        for _ in range(90):
            revision = _inbox_revision()
            if revision != last:
                yield 'data: ' + json.dumps({'revision': revision}) + '\n\n'
                last = revision
            else:
                yield ': keepalive\n\n'
            time.sleep(1)
    response = StreamingHttpResponse(stream(), content_type='text/event-stream')
    response['Cache-Control'] = 'no-cache'
    response['X-Accel-Buffering'] = 'no'
    return response


def _digits(value):
    return ''.join(ch for ch in str(value or '') if ch.isdigit())


def _phone_key(value):
    digits = _digits(value)
    if len(digits) > 10:
        return digits[-10:]
    return digits


def _same_phone(left, right):
    a = _phone_key(left)
    b = _phone_key(right)
    return bool(a and b and a == b)


def _profile_phone(user):
    if not user:
        return ''
    try:
        return (getattr(user.profile, 'phone', '') or '').strip()
    except Exception:
        return ''


def _contact_meta(customer):
    meta = customer.metadata if customer and isinstance(customer.metadata, dict) else {}
    return dict(meta)


def _attach_registration(conversation):
    if not conversation:
        return
    customer = getattr(conversation, 'customer', None)
    meta = _contact_meta(customer)
    conversation.contact_email = str(meta.get('email') or '').strip()
    conversation.contact_address = str(meta.get('address') or '').strip()
    conversation.registered = False
    conversation.registration_label = ''
    if not customer:
        return
    try:
        row = (
            InboxContactRegistration.objects
            .filter(customer_id=customer.id, registered=True)
            .order_by('-id')
            .first()
        )
    except DatabaseError:
        return
    if not row:
        return
    conversation.registered = True
    if row.source_kind == 'quotation':
        conversation.registration_label = f'COT-{row.source_id}'
    elif row.source_kind == 'booking':
        conversation.registration_label = f'Evento {row.source_id}'
    else:
        conversation.registration_label = f'Lead {row.source_id}'


def _name_hit(contact_name, other_name):
    contact_name = _clean_name(contact_name).lower()
    other_name = _clean_name(other_name).lower()
    if len(contact_name) < 4 or len(other_name) < 4:
        return False
    return contact_name == other_name


def _related_for(conversation):
    customer = conversation.customer
    phone = (customer.phone or '').strip() if customer else ''
    name = _clean_name(customer.name) if customer else ''
    email = ''
    if customer and isinstance(customer.metadata, dict):
        email = str(customer.metadata.get('email') or '').strip().lower()
    results = []
    quotations = Quotation.objects.select_related('existing_client').order_by('-created_at')[:400]
    for quote in quotations:
        phones = [quote.client_phone, quote.display_client_phone, _profile_phone(quote.existing_client)]
        quote_email = (quote.display_client_email or '').strip().lower()
        if not (
            any(_same_phone(phone, item) for item in phones)
            or (email and quote_email and email == quote_email)
            or _name_hit(name, quote.display_client_name)
        ):
            continue
        results.append({
            'kind': 'quotation',
            'id': quote.id,
            'title': f'COT-{quote.id}',
            'detail': quote.display_client_name or 'Cotización',
            'when': date_format(timezone.localtime(quote.created_at), 'd/m/Y') if quote.created_at else '',
        })
    for booking in ComboBooking.objects.select_related('combo', 'existing_client').order_by('-event_date', '-id')[:400]:
        phones = [booking.client_phone, _profile_phone(booking.existing_client)]
        booking_email = (booking.client_email or '').strip().lower()
        if not (
            any(_same_phone(phone, item) for item in phones)
            or (email and booking_email and email == booking_email)
            or _name_hit(name, booking.display_client_name)
        ):
            continue
        combo_name = booking.combo.name if booking.combo_id else 'Paquete'
        results.append({
            'kind': 'booking',
            'id': booking.id,
            'title': combo_name,
            'detail': booking.display_client_name or 'Evento',
            'when': booking.event_date.strftime('%d/%m/%Y') if booking.event_date else '',
        })
    for lead in EventLandingLead.objects.order_by('-id')[:200]:
        lead_email = (lead.email or '').strip().lower()
        if not (
            _same_phone(phone, lead.phone)
            or (email and lead_email and email == lead_email)
            or _name_hit(name, lead.organizer_name)
        ):
            continue
        results.append({
            'kind': 'lead',
            'id': lead.id,
            'title': 'Lead de evento',
            'detail': lead.organizer_name or 'Evento',
            'when': lead.event_date.strftime('%d/%m/%Y') if lead.event_date else '',
        })
    return results[:30]


def _source_contact(kind, source_id):
    if kind == 'quotation':
        quote = Quotation.objects.select_related('existing_client').filter(id=source_id).first()
        if not quote:
            return None
        return {
            'name': quote.display_client_name,
            'email': quote.display_client_email,
            'address': quote.display_client_address,
            'phones': [quote.client_phone, quote.display_client_phone, _profile_phone(quote.existing_client)],
        }
    if kind == 'booking':
        booking = ComboBooking.objects.select_related('existing_client').filter(id=source_id).first()
        if not booking:
            return None
        address = (booking.location_text or '').strip()
        if not address:
            address = ', '.join(part for part in [(booking.client_city or '').strip(), (booking.client_departamento or '').strip()] if part)
        return {
            'name': booking.display_client_name if booking.display_client_name != '—' else (booking.client_name or ''),
            'email': booking.client_email or '',
            'address': address,
            'phones': [booking.client_phone, _profile_phone(booking.existing_client)],
        }
    if kind == 'lead':
        lead = EventLandingLead.objects.filter(id=source_id).first()
        if not lead:
            return None
        address = (lead.event_place or '').strip() or (lead.city or '').strip()
        return {
            'name': lead.organizer_name or '',
            'email': lead.email or '',
            'address': address,
            'phones': [lead.phone],
        }
    return None


def _fill_empty_contact(customer, source):
    changed = []
    name = _clean_name(source.get('name'))
    if name and name != '—' and not _clean_name(customer.name):
        customer.name = name[:255]
        changed.append('name')
    meta = _contact_meta(customer)
    email = (source.get('email') or '').strip()
    address = (source.get('address') or '').strip()
    meta_changed = False
    if email and not str(meta.get('email') or '').strip():
        meta['email'] = email[:254]
        meta_changed = True
    if address and not str(meta.get('address') or '').strip():
        meta['address'] = address[:500]
        meta_changed = True
    if meta_changed:
        customer.metadata = meta
        changed.append('metadata')
    if changed:
        customer.updated_at = timezone.now()
        changed.append('updated_at')
        customer.save(update_fields=changed)


def _related_html(conversation, results):
    if not results:
        return '<p class="ib-help">No hay cotizaciones ni eventos relacionados.</p>'
    associate = reverse('store:inbox_associate', args=[conversation.id])
    parts = []
    for item in results:
        parts.append(
            '<div class="ib-related-item">'
            f'<strong>{escape(item["title"])}</strong>'
            f'<span>{escape(item["detail"])} · {escape(item["when"])}</span>'
            f'<button type="button" class="ib-save" data-ib-link data-kind="{escape(item["kind"])}" '
            f'data-id="{item["id"]}" data-url="{escape(associate)}">Asociar</button>'
            '</div>'
        )
    return ''.join(parts)


@staff_member_required
@require_GET
def inbox_related(request, conversation_id):
    conversation = get_object_or_404(
        N8nConversation.objects.select_related('customer'),
        id=conversation_id,
    )
    if not conversation.customer_id:
        return JsonResponse({'ok': False, 'html': '<p class="ib-help">Esta conversación no tiene contacto.</p>'})
    results = _related_for(conversation)
    return JsonResponse({'ok': True, 'html': _related_html(conversation, results), 'count': len(results)})


@staff_member_required
@require_POST
def inbox_associate(request, conversation_id):
    conversation = get_object_or_404(
        N8nConversation.objects.select_related('customer'),
        id=conversation_id,
    )
    customer = conversation.customer
    if customer is None:
        return JsonResponse({'ok': False, 'error': 'Esta conversación no tiene contacto.'}, status=400)
    kind = (request.POST.get('kind') or '').strip()
    try:
        source_id = int(request.POST.get('source_id') or 0)
    except (TypeError, ValueError):
        source_id = 0
    source = _source_contact(kind, source_id)
    if not source:
        return JsonResponse({'ok': False, 'error': 'No se encontró esa cotización o evento.'}, status=404)
    allowed = { (item['kind'], item['id']) for item in _related_for(conversation) }
    if (kind, source_id) not in allowed:
        return JsonResponse({'ok': False, 'error': 'Ese registro no coincide con este contacto.'}, status=400)
    InboxContactRegistration.objects.update_or_create(
        customer_id=customer.id,
        source_kind=kind,
        source_id=source_id,
        defaults={'registered': True},
    )
    _fill_empty_contact(customer, source)
    context = _load_inbox(request, conversation.id)
    payload = _ajax_payload(request, context)
    payload['ok'] = True
    return JsonResponse(payload)


@staff_member_required
@require_POST
def inbox_save_customer(request, conversation_id):
    ready, error = _tables_ready()
    if not ready:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': error}, status=400)
        messages.error(request, error)
        return redirect('store:inbox')

    conversation = get_object_or_404(
        N8nConversation.objects.select_related('customer'),
        id=conversation_id,
    )
    customer = conversation.customer
    if customer is None:
        error = 'Esta conversación no tiene un contacto asociado.'
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': error}, status=400)
        messages.error(request, error)
        return redirect('store:inbox_conversation', conversation_id=conversation.id)

    customer.name = _clean_name(request.POST.get('name')) or None
    customer.is_customer = request.POST.get('is_customer') == '1'
    customer.is_supplier = request.POST.get('is_supplier') == '1'
    customer.is_team_member = request.POST.get('is_team_member') == '1'
    customer.customer_type = (request.POST.get('customer_type') or '').strip() or None
    customer.contact_category = (request.POST.get('contact_category') or '').strip() or None
    customer.updated_at = timezone.now()
    customer.save(update_fields=[
        'name', 'is_customer', 'is_supplier', 'is_team_member',
        'customer_type', 'contact_category', 'updated_at',
    ])

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        context = _load_inbox(request, conversation.id)
        payload = _ajax_payload(request, context)
        payload['ok'] = True
        return JsonResponse(payload)

    messages.success(request, 'Contacto actualizado.')
    return redirect('store:inbox_conversation', conversation_id=conversation.id)


@staff_member_required
@require_POST
def inbox_save_group(request, conversation_id):
    ready, error = _tables_ready()
    if not ready:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': error}, status=400)
        messages.error(request, error)
        return redirect('store:inbox')

    conversation = get_object_or_404(N8nConversation, id=conversation_id)
    if not _is_group(conversation):
        error = 'Esta conversación no es un grupo.'
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': error}, status=400)
        messages.error(request, error)
        return redirect('store:inbox_conversation', conversation_id=conversation.id)

    meta = dict(conversation.metadata) if isinstance(conversation.metadata, dict) else {}
    meta['group_name'] = _clean_name(request.POST.get('group_name'))
    conversation.metadata = meta
    conversation.updated_at = timezone.now()
    conversation.save(update_fields=['metadata', 'updated_at'])

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        context = _load_inbox(request, conversation.id)
        payload = _ajax_payload(request, context)
        payload['ok'] = True
        return JsonResponse(payload)

    return redirect('store:inbox_conversation', conversation_id=conversation.id)


def _assign_sales_workflow(conversation, username):
    """Abre el embudo comercial si la conversación todavía no tiene oportunidad."""
    external_id = f'wf02-conversation-{conversation.id}'
    chosen = None
    for opportunity in N8nOpportunity.objects.filter(conversation_id=conversation.id).order_by('id'):
        if chosen is None or opportunity.external_id == external_id:
            chosen = opportunity
    if chosen is not None:
        return chosen
    if not conversation.customer_id:
        return None

    now = timezone.now()
    actor = (username or 'inbox')[:255]
    meta = json.dumps({'assigned_from': 'inbox', 'assigned_by': actor})
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO public.n8n_opportunities (
                customer_id, conversation_id, external_id,
                current_stage, status, currency,
                first_contact_at, metadata, created_at, updated_at
            )
            VALUES (%s, %s, %s, 'new_lead', 'open', 'COP', %s, %s::jsonb, %s, %s)
            ON CONFLICT (external_id) DO NOTHING
            RETURNING id
            """,
            [
                conversation.customer_id,
                conversation.id,
                external_id,
                conversation.started_at or now,
                meta,
                now,
                now,
            ],
        )
        created = cursor.fetchone()
        if created:
            cursor.execute(
                """
                INSERT INTO public.n8n_funnel_events (
                    opportunity_id, conversation_id, previous_stage, new_stage,
                    change_source, changed_by, changed_at
                )
                VALUES (%s, %s, NULL, 'new_lead', 'staff', %s, %s)
                """,
                [created[0], conversation.id, actor, now],
            )
    return N8nOpportunity.objects.filter(external_id=external_id).order_by('id').first()


@staff_member_required
@require_POST
def inbox_assign_workflow(request, conversation_id):
    ready, error = _tables_ready()
    if not ready:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': error}, status=400)
        messages.error(request, error)
        return redirect('store:inbox')

    conversation = get_object_or_404(
        N8nConversation.objects.select_related('customer'),
        id=conversation_id,
    )
    if not conversation.customer_id:
        error = 'Esta conversación no tiene un contacto, así que no se puede asignar el embudo.'
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': error}, status=400)
        messages.error(request, error)
        return redirect('store:inbox_conversation', conversation_id=conversation.id)

    try:
        opportunity = _assign_sales_workflow(
            conversation,
            request.user.get_username(),
        )
    except DatabaseError:
        opportunity = None
    if opportunity is None:
        error = 'No se pudo asignar el embudo.'
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': error}, status=400)
        messages.error(request, error)
        return redirect('store:inbox_conversation', conversation_id=conversation.id)

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        context = _load_inbox(request, conversation.id)
        payload = _ajax_payload(request, context)
        payload['ok'] = True
        return JsonResponse(payload)

    return redirect('store:inbox_conversation', conversation_id=conversation.id)


def _assign_sales_workflow(conversation, username):
    """Abre el embudo comercial si la conversación todavía no tiene oportunidad."""
    external_id = f'wf02-conversation-{conversation.id}'
    chosen = None
    for opportunity in N8nOpportunity.objects.filter(conversation_id=conversation.id).order_by('id'):
        if chosen is None or opportunity.external_id == external_id:
            chosen = opportunity
    if chosen is not None:
        return chosen
    if not conversation.customer_id:
        return None

    now = timezone.now()
    actor = (username or 'inbox')[:255]
    meta = json.dumps({'assigned_from': 'inbox', 'assigned_by': actor})
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO public.n8n_opportunities (
                customer_id, conversation_id, external_id,
                current_stage, status, currency,
                first_contact_at, metadata, created_at, updated_at
            )
            VALUES (%s, %s, %s, 'new_lead', 'open', 'COP', %s, %s::jsonb, %s, %s)
            ON CONFLICT (external_id) DO NOTHING
            RETURNING id
            """,
            [
                conversation.customer_id,
                conversation.id,
                external_id,
                conversation.started_at or now,
                meta,
                now,
                now,
            ],
        )
        created = cursor.fetchone()
        if created:
            cursor.execute(
                """
                INSERT INTO public.n8n_funnel_events (
                    opportunity_id, conversation_id, previous_stage, new_stage,
                    change_source, changed_by, changed_at
                )
                VALUES (%s, %s, NULL, 'new_lead', 'staff', %s, %s)
                """,
                [created[0], conversation.id, actor, now],
            )
    return N8nOpportunity.objects.filter(external_id=external_id).order_by('id').first()


@staff_member_required
@require_POST
def inbox_assign_workflow(request, conversation_id):
    ready, error = _tables_ready()
    if not ready:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': error}, status=400)
        messages.error(request, error)
        return redirect('store:inbox')

    conversation = get_object_or_404(
        N8nConversation.objects.select_related('customer'),
        id=conversation_id,
    )
    if not conversation.customer_id:
        error = 'Esta conversación no tiene un contacto, así que no se puede asignar el embudo.'
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': error}, status=400)
        messages.error(request, error)
        return redirect('store:inbox_conversation', conversation_id=conversation.id)

    try:
        opportunity = _assign_sales_workflow(
            conversation,
            request.user.get_username(),
        )
    except DatabaseError:
        opportunity = None
    if opportunity is None:
        error = 'No se pudo asignar el embudo.'
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'ok': False, 'error': error}, status=400)
        messages.error(request, error)
        return redirect('store:inbox_conversation', conversation_id=conversation.id)

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        context = _load_inbox(request, conversation.id)
        payload = _ajax_payload(request, context)
        payload['ok'] = True
        return JsonResponse(payload)

    return redirect('store:inbox_conversation', conversation_id=conversation.id)


def _send_chat_jid(conversation):
    jid = str(_chat_jid(conversation) or '').strip()
    if not jid:
        return ''
    if '@' not in jid and jid.replace('+', '').isdigit():
        return jid.lstrip('+')
    return jid


@staff_member_required
@require_POST
def inbox_send(request, conversation_id):
    """Envía texto, audio o un documento al JID del chat abierto."""
    ready, error = _tables_ready()
    if not ready:
        return JsonResponse({'ok': False, 'error': error}, status=400)

    conversation = get_object_or_404(
        N8nConversation.objects.select_related('customer'),
        id=conversation_id,
    )
    phone = _send_chat_jid(conversation)
    if not phone:
        return JsonResponse({'ok': False, 'error': 'Este chat no tiene un JID para enviar.'}, status=400)

    kind = (request.POST.get('kind') or 'text').strip().lower()
    caption = expand_slash_command(request.POST.get('message') or '')
    if len(caption) > 4000:
        return JsonResponse({'ok': False, 'error': 'El texto es demasiado largo.'}, status=400)

    if kind == 'text':
        if not caption:
            return JsonResponse({'ok': False, 'error': 'Escribe un mensaje.'}, status=400)
        ok, detail, message_id = send_text(phone, caption)
    elif kind == 'audio':
        uploaded = request.FILES.get('audio')
        ptt = (request.POST.get('ptt') or '') == '1'
        if ptt and uploaded is not None:
            info = inspect_ogg_opus(uploaded)
            if not info or info['channels'] != 1 or info['sample_rate'] != 16000:
                return JsonResponse({
                    'ok': False,
                    'error': 'La nota de voz debe ser OGG Opus mono a 16 kHz.',
                }, status=400)
        ok, detail, message_id = send_audio(phone, uploaded, ptt=ptt)
    elif kind == 'file':
        uploaded = request.FILES.get('file')
        ok, detail, message_id = send_file(phone, uploaded, caption=caption)
    elif kind == 'image':
        uploaded = request.FILES.get('file')
        ok, detail, message_id = send_image(phone, uploaded, caption=caption)
    elif kind == 'video':
        uploaded = request.FILES.get('file')
        ok, detail, message_id = send_video(phone, uploaded, caption=caption)
    else:
        return JsonResponse({'ok': False, 'error': 'Tipo de envío no válido.'}, status=400)

    if not ok:
        return JsonResponse({'ok': False, 'error': detail or 'No se pudo enviar.'}, status=502)
    _remember_inbox_send(conversation, request.user, message_id, kind, caption)
    return JsonResponse({
        'ok': True,
        'message_id': message_id,
        'kind': kind,
        'sender': _staff_label(request.user),
    })


def _preset_file(field):
    if not field:
        return HttpResponse('No se pudo abrir la imagen.', status=404, content_type='text/plain')
    try:
        field.open('rb')
        data = field.read()
    except OSError:
        return HttpResponse('No se pudo abrir la imagen.', status=404, content_type='text/plain')
    finally:
        field.close()
    content_type = 'image/jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        content_type = 'image/png'
    elif data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        content_type = 'image/webp'
    response = HttpResponse(data, content_type=content_type)
    response['Cache-Control'] = 'private, max-age=120'
    response['Content-Disposition'] = 'inline'
    return response


@staff_member_required
@require_GET
def inbox_presets(request):
    return JsonResponse({'ok': True, 'items': list_presets()})


@staff_member_required
@require_POST
def inbox_preset_save(request):
    preset = None
    raw_id = (request.POST.get('id') or '').strip()
    if raw_id:
        preset = get_object_or_404(InboxPreset, id=raw_id)
    saved, error = save_preset(request, preset)
    if error:
        return JsonResponse({'ok': False, 'error': error}, status=400)
    saved = InboxPreset.objects.prefetch_related('card_images').get(id=saved.id)
    return JsonResponse({'ok': True, 'item': preset_payload(saved), 'items': list_presets()})


@staff_member_required
@require_POST
def inbox_preset_delete(request, preset_id):
    preset = get_object_or_404(InboxPreset, id=preset_id)
    delete_preset(preset)
    return JsonResponse({'ok': True, 'items': list_presets()})


@staff_member_required
@require_GET
def inbox_preset_image(request, preset_id):
    preset = get_object_or_404(InboxPreset, id=preset_id)
    return _preset_file(preset.image)


@staff_member_required
@require_GET
def inbox_preset_card_image(request, image_id):
    image = get_object_or_404(InboxPresetImage, id=image_id)
    return _preset_file(image.image)


@staff_member_required
@require_POST
def inbox_preset_send(request, conversation_id, preset_id):
    ready, error = _tables_ready()
    if not ready:
        return JsonResponse({'ok': False, 'error': error}, status=400)
    conversation = get_object_or_404(
        N8nConversation.objects.select_related('customer'),
        id=conversation_id,
    )
    phone = _send_chat_jid(conversation)
    if not phone:
        return JsonResponse({'ok': False, 'error': 'Este chat no tiene un JID para enviar.'}, status=400)
    preset = get_object_or_404(InboxPreset.objects.prefetch_related('card_images'), id=preset_id)
    ok, detail, message_id = send_preset(phone, preset)
    if not ok:
        return JsonResponse({'ok': False, 'error': detail or 'No se pudo enviar.'}, status=502)
    kind = 'image' if preset.kind in ('image', 'image_text') else 'text'
    _remember_inbox_send(conversation, request.user, message_id, kind, preview_text(preset))
    return JsonResponse({
        'ok': True,
        'message_id': message_id,
        'kind': kind,
        'sender': _staff_label(request.user),
    })

