"""Contacto WhatsApp: número de celular o usuario (@usuario) + plantillas comerciales."""

from __future__ import annotations

import re
from decimal import Decimal
from urllib.parse import quote

_USERNAME_RE = re.compile(r'^[a-z][a-z0-9._]{2,34}$')


# ---------------------------------------------------------------------------
# Plantillas comerciales de cotización (centralizadas)
# ---------------------------------------------------------------------------

WA_QUOTE_WITHOUT_BOOKING = """\
¡Hola, {nombre}! 👋

¡Gracias por considerar a MixLab para tu evento! 🥳

Te compartimos tu cotización *{numero_cotizacion}* por un valor de *{valor_total}*.

📎 Encontrarás todos los detalles de nuestra propuesta en el PDF adjunto.

¿Te gustaría avanzar con esta propuesta y consultar la disponibilidad de tu fecha?

¡Estamos listos para llevar una experiencia refrescante a tu evento! 🍹

*Equipo MixLab*"""

WA_QUOTE_WITH_BOOKING = """\
¡Hola, {nombre}! 👋

¡Nos alegra ser parte de tu próximo evento! 🥳

Te compartimos la cotización *{numero_cotizacion}*, correspondiente a tu evento programado para el *{fecha_evento}*.

💰 Valor total: *{valor_total}*

📎 Adjuntamos el PDF con el detalle de los productos y servicios contratados.

Si tienes alguna inquietud o deseas realizar algún ajuste en tu propuesta, estamos aquí para ayudarte.

¡En MixLab nos encargamos de ponerle sabor a tu celebración! 🍹

*Equipo MixLab*"""


def format_wa_money(amount) -> str:
    """Pesos colombianos para WhatsApp: $307.000 COP (sin decimales innecesarios)."""
    try:
        value = Decimal(str(amount or 0))
    except Exception:
        return f'${amount} COP'
    # Sin centavos si es entero; si no, 2 decimales con formato CO
    if value == value.to_integral_value():
        whole = f'{int(value):,}'.replace(',', '.')
        return f'${whole} COP'
    # 1.234.567,89
    quantized = value.quantize(Decimal('0.01'))
    sign = '-' if quantized < 0 else ''
    quantized = abs(quantized)
    pesos, cents = f'{quantized:.2f}'.split('.')
    pesos = f'{int(pesos):,}'.replace(',', '.')
    return f'{sign}${pesos},{cents} COP'


def format_wa_event_date(event_date, event_time=None, event_end_date=None) -> str:
    """Fecha legible para el mensaje (ej: 25/12/2026 a las 16:00)."""
    if not event_date:
        return ''
    try:
        date_txt = event_date.strftime('%d/%m/%Y')
    except Exception:
        date_txt = str(event_date)
    if event_end_date and event_date and event_end_date > event_date:
        try:
            date_txt = f"{date_txt} al {event_end_date.strftime('%d/%m/%Y')}"
        except Exception:
            pass
    if event_time:
        try:
            date_txt = f"{date_txt} a las {event_time.strftime('%H:%M')}"
        except Exception:
            pass
    return date_txt


def build_quotation_share_message(
    *,
    client_name: str,
    quotation_id,
    total,
    event_date=None,
    event_time=None,
    has_booking: bool = False,
    event_end_date=None,
) -> str:
    """
    Elige plantilla según exista reserva/agenda real (fecha de evento en booking).
    No asume reserva solo por notas o menciones en texto.
    """
    nombre = (client_name or '').strip() or 'cliente'
    # Primer nombre para tono más cercano
    first = nombre.split()[0] if nombre else 'cliente'
    numero = f'COT-{quotation_id}'
    valor = format_wa_money(total)
    if has_booking and event_date:
        fecha = format_wa_event_date(event_date, event_time, event_end_date)
        return WA_QUOTE_WITH_BOOKING.format(
            nombre=first,
            numero_cotizacion=numero,
            valor_total=valor,
            fecha_evento=fecha,
        ).strip()
    return WA_QUOTE_WITHOUT_BOOKING.format(
        nombre=first,
        numero_cotizacion=numero,
        valor_total=valor,
    ).strip()


def is_wa_username(raw: str) -> bool:
    value = (raw or '').strip()
    if not value:
        return False
    if '@' in value and not value.startswith('@'):
        return False
    candidate = value[1:] if value.startswith('@') else value
    candidate = candidate.strip().lower()
    return bool(_USERNAME_RE.match(candidate)) and any(ch.isalpha() for ch in candidate)


def normalize_wa_phone(phone: str) -> str:
    """Teléfono a dígitos con indicativo Colombia (57) si aplica."""
    digits = ''.join(ch for ch in str(phone or '') if ch.isdigit())
    if not digits:
        return ''
    if digits.startswith('57') and len(digits) >= 12:
        return digits
    if len(digits) == 10:
        return f'57{digits}'
    if digits.startswith('0') and len(digits) == 11:
        return f'57{digits.lstrip("0")}'
    return digits


def normalize_wa_contact(raw: str) -> str:
    """
    Devuelve el destino para wa.me / n8n.
    - Usuario: mixlab.eventos (sin @)
    - Celular: 573001234567
    - JID / grupo (57300@s.whatsapp.net, ...@g.us): se conserva
    """
    value = (raw or '').strip()
    if not value:
        return ''
    if '@' in value and not value.startswith('@'):
        return value
    if is_wa_username(value):
        candidate = value[1:] if value.startswith('@') else value
        return candidate.strip().lower()
    return normalize_wa_phone(value)


def wa_me_url(contact: str, message: str = '') -> str:
    """URL wa.me para celular o usuario, con mensaje opcional."""
    target = normalize_wa_contact(contact)
    if not target:
        return ''
    url = f'https://wa.me/{target}'
    text = (message or '').strip()
    if text:
        url += f'?text={quote(text)}'
    return url


def apply_phone_indicative(value: str, indicative: str = '+57') -> str:
    """Prefija +57 solo si es un celular, no un usuario de WhatsApp."""
    value = (value or '').strip()
    if not value or is_wa_username(value):
        return value.lstrip('@').strip().lower() if is_wa_username(value) else value
    if value.startswith('+'):
        return value
    return f'{indicative} {value}'
