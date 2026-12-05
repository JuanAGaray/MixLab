"""Inbox CRM sobre n8n_customers, n8n_conversations y n8n_messages."""

import csv
import hmac
import json
import ssl
import urllib.request
import zipfile
from io import BytesIO, StringIO
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.db import DatabaseError, connection
from django.db.models import F, Q
from django.http import HttpResponse, JsonResponse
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

from store.models import SiteSettings

from .inbox_models import (
    InboxAlert,
    N8nConversation,
    N8nConversationAnalysis,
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
    conversation.is_group = _is_group(conversation)
    if conversation.is_group:
        conversation.saved_group_name = _saved_group_name(conversation)
        label = conversation.saved_group_name or 'Grupo'
        conversation.display_phone = ''
    else:
        label = contact_name or phone or 'Sin contacto'
        conversation.display_phone = phone
    conversation.display_name = label
    conversation.contact_name = contact_name
    conversation.display_initial = label[:1].upper() or '?'
    when = conversation.last_message_at or conversation.started_at
    conversation.when_label = _when_label(when) or 'Sin fecha'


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


def _fetch_media(url):
    host = urlparse(_MEDIA_ORIGIN).netloc
    parsed = urlparse(url)
    if parsed.scheme not in ('http', 'https') or parsed.netloc != host:
        return None, 'Este archivo no se puede abrir desde aquí.'
    # El certificado del servidor de medios está vencido; solo se omite para ese host.
    context = ssl._create_unverified_context()
    request = urllib.request.Request(url, headers={'User-Agent': 'MixLabInbox'})
    try:
        with urllib.request.urlopen(request, timeout=25, context=context) as response:
            chunks = []
            total = 0
            limit = 20 * 1024 * 1024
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


def _decorate_thread(thread):
    last_day = None
    last_key = None
    for msg in thread:
        when = msg.timestamp or msg.created_at
        local = timezone.localtime(when) if when else None
        day = local.date() if local else None
        incoming = bool(msg.is_incoming)
        sender = _clean_name(msg.sender_name) or (msg.sender_type or '').strip()
        msg.sender_label = sender or ('Cliente' if incoming else 'MixLab')
        msg.show_day = day != last_day
        key = (incoming, msg.sender_label)
        msg.show_sender = msg.show_day or key != last_key
        last_day = day
        last_key = key
        msg.media_url, msg.media_view, msg.media_name = _media_of(msg)
        meta = _as_dict(msg.metadata)
        msg.media_kind = _doc_kind(msg.media_name, meta.get('mime_type')) if msg.media_view == 'file' else ''
        msg.caption = (msg.content or '').strip()
        msg.ad = _ad_of(msg)
    _attach_replies(thread)
    return thread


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
    qs, q, status, role = _filtered_conversations(request)
    conversations = list(qs[:200])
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

    thread = []
    if selected:
        thread = _decorate_thread(list(
            N8nMessage.objects.filter(conversation_id=selected.id).order_by('timestamp', 'id')
        ))

    targets = list(conversations)
    if selected and all(item.id != selected.id for item in targets):
        targets.append(selected)
    _attach_opportunities(targets)
    _attach_analysis(selected)

    return {
        'conversations': conversations,
        'selected': selected,
        'thread': thread,
        'q': q,
        'estado': status,
        'rol': role,
        'total': qs.count(),
        'last_message_id': thread[-1].id if thread else 0,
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
        'stage': getattr(selected, 'stage_label', '') if selected else '',
        'chat': render_to_string('store/inbox/_chat.html', context, request),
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

    context = _load_inbox(request, conversation_id)
    selected = context['selected']
    opened = request.GET.get('leer') == '1' or (
        conversation_id and request.headers.get('X-Requested-With') != 'XMLHttpRequest'
    )
    if selected and opened:
        _mark_read(selected.id, context['last_message_id'])
    _stamp_unread(context['conversations'])
    context['ready'] = True
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse(_ajax_payload(request, context))
    return render(request, 'store/inbox.html', context)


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
    message = get_object_or_404(N8nMessage, id=message_id)
    url, view, name = _media_of(message)
    title = name or 'Documento'
    if view != 'file' or not url:
        return HttpResponse(_message_html(title, 'Este mensaje no tiene un archivo para ver.'), content_type='text/html')
    data, error = _fetch_media(url)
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
    return JsonResponse({'items': items})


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
