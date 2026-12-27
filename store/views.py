import os
import logging
import json
import uuid
from datetime import timedelta
from pathlib import Path

from django.shortcuts import render, get_object_or_404, redirect
from django.urls import reverse
from django.utils.text import slugify
from django.utils import timezone
from django.contrib import messages
import base64
import colorsys
import re
from django.contrib.auth.decorators import login_required
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth.models import User
from django.contrib.auth import authenticate, login as auth_login
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.http import JsonResponse, HttpResponse
from django.db.models import Q, Count, Min, Max, Sum, Prefetch
from django.core.cache import cache
from django.core.paginator import Paginator
from django.core.files.base import ContentFile
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from decimal import Decimal, ROUND_HALF_UP

from .models import (
    Product, Category, Cart, CartItem, Order, OrderItem,
    ProductImage, ProductVariation, ProductVariationImage, ProductTechnicalSpec, ProductAttribute,
    ProductRentalPrice, RentalCombo, RentalComboItem,
    ComboBooking, ComboBookingExtra, ComboBookingMachine, FieldOperator, QuotationPayment,
    DilutionBaseProduct, SiteSettings, PaymentMethod,
    RentalContractRequirements, RentalDeliveryActa, RentalMachinePart,
    FinanceRecord,
    DrinzzContractConfig,
    EventLandingLead,
    PortfolioPackage,
    PortfolioGalleryImage,
    PortfolioAddon,
    PrepStage,
    AdvisorClientInvite,
)
from .forms import (
    ProductForm,
    ProductImageForm,
    ProductVariationForm,
    ProductVariationImageForm,
    ProductTechnicalSpecForm,
    CategoryForm,
    ProductAttributeForm,
    QuotationForm,
    GuestCheckoutForm,
    DilutionBaseProductForm,
    SiteSettingsForm,
    PaymentMethodForm,
    DrinzzContractConfigForm,
    EventLandingLeadForm,
)
from .models import Quotation, QuotationItem, QuotationItemImage, QuotationServiceReview, ServiceBonusCoupon
from .cart_utils import (
    iter_session_cart,
    parse_session_cart_key,
    resolve_variation,
    session_cart_key,
)

# IVA en Colombia (19%). El valor cotizado es el servicio; el IVA se agrega encima.
IVA_RATE = Decimal('0.19')

logger = logging.getLogger(__name__)


def _stock_commit_statuses():
    """Estados de pedido que comprometen inventario (descuentan stock una sola vez)."""
    return {
        'aceptado',
        'esperando_pago',
        'pago_parcial',
        'saldo_perdido',
        'pago_recibido',
        'enviado',
        'recibido',
        'modificado_y_enviado',
    }


def _post_payment_statuses():
    """Estados que implican comprobante / pago (o posteriores)."""
    return {
        'pago_parcial',
        'pago_recibido',
        'enviado',
        'recibido',
        'modificado_y_enviado',
    }


def _fully_paid_statuses():
    """Estados con pago total (cotización cerrada / factura disponible)."""
    return {
        'pago_recibido',
        'enviado',
        'recibido',
        'modificado_y_enviado',
    }


# Combo operativo único: agenda del Portafolio de eventos (hoy combo #1).
EVENT_PORTFOLIO_COMBO_ID = 1


def get_event_portfolio_combo():
    """Devuelve el RentalCombo que concentra la agenda del portafolio de eventos."""
    combo = RentalCombo.objects.filter(pk=EVENT_PORTFOLIO_COMBO_ID).first()
    if combo:
        return combo
    return (
        RentalCombo.objects.filter(for_events=True, available=True).order_by('id').first()
        or RentalCombo.objects.order_by('id').first()
    )


MAX_COMBO_EVENT_DAYS = 31
_FECHA_EVENTO_NOTE_RE = re.compile(
    r'Fecha evento:\s*(\d{1,2}/\d{1,2}/\d{4})(?:\s+(\d{1,2}:\d{2}))?(?:\s+hasta\s+(\d{1,2}/\d{1,2}/\d{4}))?',
    flags=re.IGNORECASE,
)


def _parse_event_end_date(raw, start):
    """Fecha final opcional. Vacía o igual al inicio = evento de un día (None)."""
    from datetime import datetime as _dt

    raw = (raw or '').strip()
    if not raw:
        return None
    try:
        end = _dt.strptime(raw, '%Y-%m-%d').date()
    except ValueError:
        raise ValidationError('Fecha final del evento inválida.')
    if end < start:
        raise ValidationError('La fecha final no puede ser anterior al inicio del evento.')
    if (end - start).days + 1 > MAX_COMBO_EVENT_DAYS:
        raise ValidationError(f'Un evento puede durar máximo {MAX_COMBO_EVENT_DAYS} días.')
    if end == start:
        return None
    return end


def _format_event_when(event_date, event_end_date=None, event_time=None) -> str:
    if not event_date:
        return ''
    text = event_date.strftime('%d/%m/%Y')
    if event_end_date and event_end_date > event_date:
        text = f'{text} – {event_end_date.strftime("%d/%m/%Y")}'
    if event_time:
        text = f'{text} {event_time.strftime("%H:%M")}'
    return text


def _combo_booking_covers_q(start, end=None):
    """Eventos cuyo rango de fechas toca algún día entre start y end, inclusive."""
    if end is None:
        end = start
    return Q(event_date__lte=end) & (
        Q(event_end_date__isnull=True, event_date__gte=start)
        | Q(event_end_date__gte=start)
    )


class _BookingOnDay:
    """Evento visto en un día concreto de un rango de varios días."""

    def __init__(self, booking, day):
        self._booking = booking
        self.agenda_day = day
        self.span_label = booking.span_label_for(day)
        self.span_continues = bool(booking.spans_multiple_days and day > booking.event_date)

    def __getattr__(self, name):
        return getattr(self._booking, name)


def _parse_quote_schedule_fields(post) -> dict:
    """Lee fecha/hora/ubicación desde el builder de cotización. Lanza ValidationError."""
    from datetime import datetime as _dt

    event_date_raw = (post.get('event_date') or '').strip()
    if not event_date_raw:
        raise ValidationError('Para agendar debes indicar la fecha del evento.')
    try:
        event_date = _dt.strptime(event_date_raw, '%Y-%m-%d').date()
    except ValueError:
        raise ValidationError('Fecha del evento inválida.')
    event_end_date = _parse_event_end_date(post.get('event_end_date'), event_date)

    event_time = None
    event_time_raw = (post.get('event_time') or '').strip()
    if event_time_raw:
        try:
            event_time = _dt.strptime(event_time_raw, '%H:%M').time()
        except ValueError:
            try:
                event_time = _dt.strptime(event_time_raw, '%H:%M:%S').time()
            except ValueError:
                raise ValidationError('Hora de inicio inválida.')

    location_text = (post.get('location_text') or '').strip()
    if not location_text:
        raise ValidationError('Para agendar debes indicar la ubicación del evento.')

    maps_url = (post.get('maps_url') or '').strip()
    schedule_notes = (post.get('schedule_notes') or '').strip()
    return {
        'event_date': event_date,
        'event_end_date': event_end_date,
        'event_time': event_time,
        'location_text': location_text[:500],
        'maps_url': maps_url[:500],
        'notes': schedule_notes,
    }


def _sync_quotation_event_date_note(
    quote: Quotation, event_date, event_time=None, location_text='', event_end_date=None,
) -> None:
    date_txt = event_date.strftime('%d/%m/%Y')
    if event_time:
        date_txt = f'{date_txt} {event_time.strftime("%H:%M")}'
    if event_end_date and event_end_date > event_date:
        date_txt = f'{date_txt} hasta {event_end_date.strftime("%d/%m/%Y")}'
    new_line = f'Fecha evento: {date_txt}'
    notes_q = quote.notes or ''
    if re.search(r'^Fecha evento:.*$', notes_q, flags=re.MULTILINE):
        notes_q = re.sub(r'^Fecha evento:.*$', new_line, notes_q, count=1, flags=re.MULTILINE)
    else:
        notes_q = (notes_q.rstrip() + '\n' + new_line).strip() if notes_q.strip() else new_line

    location_text = (location_text or '').strip()
    if location_text:
        loc_line = f'Dirección evento: {location_text[:500]}'
        if re.search(r'^Dirección evento:.*$', notes_q, flags=re.MULTILINE | re.IGNORECASE):
            notes_q = re.sub(
                r'^Dirección evento:.*$',
                loc_line,
                notes_q,
                count=1,
                flags=re.MULTILINE | re.IGNORECASE,
            )
        else:
            notes_q = (notes_q.rstrip() + '\n' + loc_line).strip()

    quote.notes = notes_q
    quote.save(update_fields=['notes', 'updated_at'])


def _create_or_update_quotation_booking(request, quote: Quotation, schedule: dict):
    """Crea o actualiza ComboBooking del portafolio de eventos para la cotización."""
    combo = get_event_portfolio_combo()
    if not combo:
        raise ValidationError('No hay Portafolio de eventos configurado para agendar.')

    client_name = (
        (getattr(quote, 'display_client_name', None) or quote.client_name or 'Cliente')
    ).strip()[:200]
    client_phone = (getattr(quote, 'display_client_phone', None) or quote.client_phone or '').strip()[:64]
    client_email = (quote.client_email or '').strip()
    client_document = (
        getattr(quote, 'display_client_document', None) or quote.client_document or ''
    ).strip()[:30]
    client_departamento = (
        getattr(quote, 'display_client_departamento', None) or quote.client_departamento or ''
    ).strip()
    client_city = (
        getattr(quote, 'display_client_city', None) or quote.client_city or ''
    ).strip()
    if not client_departamento:
        client_departamento = _combo_dept_from_city(client_city)
    client_kind = (quote.client_kind or 'natural').strip() or 'natural'
    if client_kind not in dict(ComboBooking.CLIENT_KIND_CHOICES):
        client_kind = 'natural'

    try:
        booking = quote.combo_booking
    except ComboBooking.DoesNotExist:
        booking = None

    created = False
    if booking is None:
        booking = ComboBooking(
            combo=combo,
            quotation=quote,
            created_by=request.user if request.user.is_authenticated else None,
            existing_client=quote.existing_client,
            client_kind=client_kind,
            client_name=client_name,
            client_email=client_email,
            client_phone=client_phone,
            client_document=client_document,
            client_departamento=client_departamento[:100],
            client_city=client_city[:100],
            event_date=schedule['event_date'],
            event_end_date=schedule.get('event_end_date'),
            event_time=schedule.get('event_time'),
            location_text=schedule.get('location_text') or '',
            maps_url=schedule.get('maps_url') or '',
            package_price=Decimal(str(quote.total or 0)),
            notes=schedule.get('notes') or '',
            status='agendado',
        )
        booking.save()
        created = True
    else:
        booking.event_date = schedule['event_date']
        booking.event_end_date = schedule.get('event_end_date')
        booking.event_time = schedule.get('event_time')
        booking.location_text = schedule.get('location_text') or ''
        booking.maps_url = schedule.get('maps_url') or ''
        if schedule.get('notes') is not None:
            booking.notes = schedule.get('notes') or booking.notes
        booking.package_price = Decimal(str(quote.total or 0))
        booking.client_name = client_name
        booking.client_phone = client_phone
        booking.client_email = client_email
        booking.client_departamento = client_departamento[:100]
        booking.client_city = client_city[:100]
        booking.save()

    _sync_quotation_event_date_note(
        quote,
        schedule['event_date'],
        schedule.get('event_time'),
        schedule.get('location_text') or '',
        schedule.get('event_end_date'),
    )

    # Copiar sabores de la cotización a notas del booking
    flavor_match = re.search(
        r'^Sabores granizado:\s*(.+)$', quote.notes or '', flags=re.MULTILINE,
    )
    if flavor_match:
        flavor_line = 'Sabores granizado: ' + flavor_match.group(1).strip()
        notes_b = booking.notes or ''
        if re.search(r'^Sabores granizado:.*$', notes_b, flags=re.MULTILINE):
            notes_b = re.sub(
                r'^Sabores granizado:.*$', flavor_line, notes_b, count=1, flags=re.MULTILINE,
            )
        else:
            notes_b = (
                (notes_b.rstrip() + '\n' + flavor_line).strip() if notes_b.strip() else flavor_line
            )
        booking.notes = notes_b
        booking.save(update_fields=['notes', 'updated_at'])

    return booking, created


def event_portfolio_agenda_url():
    """URL de la agenda única del portafolio de eventos."""
    combo = get_event_portfolio_combo()
    if not combo:
        return reverse('store:inventory_dashboard')
    return reverse('store:inventory_combo_detail', kwargs={'combo_id': combo.id})


def _close_quotation_on_full_payment(quote: Quotation) -> bool:
    """Marca la cotización como cerrada cuando el pago es total. Devuelve True si cambió."""
    changed = False
    if quote.quotation_status != 'cerrada':
        quote.quotation_status = 'cerrada'
        changed = True
    return changed


def _quotation_is_fully_paid(quote: Quotation) -> bool:
    return quote.order_status in _fully_paid_statuses() and _quotation_has_payment_record(quote)


def _quotation_has_payment_record(quote: Quotation) -> bool:
    """True si hay al menos un abono registrado (con o sin foto) o comprobante legado."""
    try:
        if quote.payments.exists():
            return True
    except Exception:
        pass
    return bool(getattr(quote, 'payment_proof', None))


def _quotation_can_edit(quote: Quotation) -> bool:
    """Permite reabrir cotizaciones no canceladas / no pagadas / no cerradas."""
    if not quote:
        return False
    if quote.quotation_status in ('cancelada', 'cerrada'):
        return False
    if quote.order_status in _fully_paid_statuses():
        return False
    return True


def _restore_stock_for_quotation(quotation: Quotation) -> bool:
    """
    Devuelve al inventario el stock previamente descontado de una cotización.
    No toca productos de alquiler. Limpia el flag stock_deducted.
    """
    if not getattr(quotation, 'stock_deducted', False):
        return False

    items = quotation.items.select_related('product')
    changed_any = False
    for it in items:
        product = it.product
        if not product:
            continue
        if getattr(product, 'is_rental', False) or getattr(product, 'product_type', '') == 'rental':
            continue
        try:
            qty = Decimal(str(it.quantity or 0))
        except Exception:
            qty = Decimal('0')
        if qty <= 0:
            continue
        current_stock = Decimal(str(product.stock or 0))
        new_stock = current_stock + qty
        if new_stock != current_stock:
            product.stock = new_stock
            product.save(update_fields=['stock'])
            changed_any = True

    quotation.stock_deducted = False
    quotation.save(update_fields=['stock_deducted', 'updated_at'])
    return changed_any


def _quote_discount_from_saved_item(item) -> tuple[str, float]:
    """Reconstruye descuento de línea (tipo/valor) a partir de precios guardados."""
    try:
        unit = Decimal(str(item.unit_price or 0))
    except Exception:
        unit = Decimal('0.00')
    try:
        list_unit = item.list_unit_price
        if list_unit is None:
            list_unit = unit
        else:
            list_unit = Decimal(str(list_unit))
    except Exception:
        list_unit = unit
    if list_unit <= 0 or unit >= list_unit:
        return 'percent', 0.0
    amount = (list_unit - unit).quantize(Decimal('0.01'))
    return 'amount', float(amount)


def _load_quotation_into_session(request, quote: Quotation) -> dict:
    """Carga ítems de una cotización guardada en la sesión del builder."""
    session_quote: dict = {}
    for item in quote.items.select_related('product', 'rental_price').all():
        dtype, dval = _quote_discount_from_saved_item(item)
        if not item.product_id:
            # Línea personalizada (extra)
            key = f'custom:qi{item.id}'
            list_price = item.list_unit_price if item.list_unit_price is not None else item.unit_price
            session_quote[key] = {
                'kind': 'custom',
                'name': (item.custom_name or item.display_name or 'Extra').strip(),
                'qty': int(item.quantity or 1),
                'unit_price': float(list_price or 0),
                'discount_type': dtype,
                'discount_value': dval,
                'discount_percent': dval if dtype == 'percent' else 0.0,
                'image_item_id': item.id,
            }
            continue
        rental_price_id = item.rental_price_id
        if rental_price_id:
            line_key = f'{item.product_id}:{rental_price_id}'
        else:
            line_key = str(item.product_id)
        session_quote[line_key] = {
            'qty': int(item.quantity or 1),
            'discount_type': dtype,
            'discount_value': dval,
            'discount_percent': dval if dtype == 'percent' else 0.0,
            'rental_price_id': rental_price_id,
            'image_item_id': item.id,
        }
    request.session['quotation'] = session_quote
    request.session['editing_quotation_id'] = quote.id
    request.session.modified = True
    return session_quote


def _clear_quotation_edit_session(request):
    request.session.pop('editing_quotation_id', None)
    request.session['quotation'] = {}
    request.session.modified = True


def _deduct_stock_for_quotation(quotation: Quotation):
    """
    Descontar stock de los productos de una cotización.
    Se ejecuta una sola vez (flag stock_deducted), al aceptar el pedido o al
    pasar a un estado posterior que también compromete inventario.
    No descuenta productos de alquiler.
    """
    if getattr(quotation, 'stock_deducted', False):
        return False

    items = quotation.items.select_related('product')
    changed_any = False
    for it in items:
        product = it.product
        if not product:
            continue
        # Alquiler no reduce stock de inventario de venta
        if getattr(product, 'is_rental', False) or getattr(product, 'product_type', '') == 'rental':
            continue
        try:
            qty = Decimal(str(it.quantity or 0))
        except Exception:
            qty = Decimal('0')
        if qty <= 0:
            continue
        current_stock = Decimal(str(product.stock or 0))
        new_stock = current_stock - qty
        if new_stock < 0:
            new_stock = Decimal('0')
        if new_stock != current_stock:
            product.stock = new_stock
            product.save(update_fields=['stock'])
            changed_any = True

    quotation.stock_deducted = True
    quotation.save(update_fields=['stock_deducted', 'updated_at'])
    return changed_any


def _ensure_stock_deducted_for_committed_quotations():
    """Sincroniza stock pendiente de cotizaciones ya aceptadas/pagadas sin descuento."""
    pending = Quotation.objects.filter(
        stock_deducted=False,
        order_status__in=_stock_commit_statuses(),
    ).prefetch_related('items__product')
    for quote in pending:
        _deduct_stock_for_quotation(quote)


def home(request):
    """Home page with featured products"""
    from django.utils import timezone
    from datetime import timedelta

    featured_products = list(
        Product.objects.filter(available=True).select_related('category').order_by('-created_at')[:8]
    )
    total_products = cache.get('home_total_products')
    if total_products is None:
        total_products = Product.objects.filter(available=True).count()
        cache.set('home_total_products', total_products, 120)
    now = timezone.now()
    recent_cutoff = now - timedelta(days=30)

    cart_quantities = {}
    if request.user.is_authenticated:
        try:
            cart_obj = Cart.objects.get(user=request.user)
            for item in cart_obj.items.only('product_id', 'quantity'):
                cart_quantities[item.product_id] = cart_quantities.get(item.product_id, 0) + item.quantity
        except Cart.DoesNotExist:
            pass
    else:
        session_cart = request.session.get('cart', {})
        for product_id_str, quantity in session_cart.items():
            try:
                product_id, _vid = parse_session_cart_key(product_id_str)
                cart_quantities[product_id] = cart_quantities.get(product_id, 0) + int(quantity)
            except (ValueError, TypeError):
                continue

    for i, product in enumerate(featured_products):
        product.cart_quantity = cart_quantities.get(product.id, 0)
        if product.has_discount:
            product.display_badge = 'Oferta'
            product.display_badge_class = 'badge-offer'
        elif product.created_at >= recent_cutoff:
            product.display_badge = 'Nuevo'
            product.display_badge_class = 'badge-new'
        elif i < 2:
            product.display_badge = 'Más vendido'
            product.display_badge_class = 'badge-bestseller'
        else:
            product.display_badge = ''
            product.display_badge_class = ''

    product_prefetch = Prefetch(
        'products',
        queryset=(
            Product.objects.filter(available=True)
            .select_related('category')
            .order_by('-created_at')[:8]
        ),
        to_attr='preview_products',
    )
    category_showcases = cache.get('home_category_showcases')
    if category_showcases is None:
        category_showcases = [
            c for c in Category.objects.prefetch_related(product_prefetch).order_by('name')[:8]
            if getattr(c, 'preview_products', None)
        ]
        cache.set('home_category_showcases', category_showcases, 90)

    context = {
        'featured_products': featured_products,
        'total_products': total_products,
        'total_clients': 100,
        'category_showcases': category_showcases,
    }
    return render(request, 'store/home.html', context)


def about(request):
    """Página 'Quiénes somos'."""
    return render(request, 'store/about.html')


def privacy_policy(request):
    """Página de políticas de privacidad."""
    return render(request, 'store/privacy_policy.html')


def normatividad(request):
    """Página de normatividad y cumplimiento legal."""
    return render(request, 'store/normatividad.html')


def alianza_biztra(request):
    """Detalle de alianza MixLab × Biztra."""
    return render(request, 'store/alianza_biztra.html')


def alianza_drinzz(request):
    """Detalle de alianza / modelo Drinzz (punto de granizados)."""
    contract = DrinzzContractConfig.load()
    return render(request, 'store/alianza_drinzz.html', {
        'drinzz_contract': contract,
    })


def _event_landing_included_items(combo: RentalCombo) -> list[dict]:
    """Ítems del combo con iconos amigables para la landing."""
    icon_map = {
        'maquina': 'bi-snow2',
        'granizadora': 'bi-snow2',
        'operario': 'bi-person-badge',
        'vaso': 'bi-cup-straw',
        'topping': 'bi-stars',
        'base': 'bi-droplet-half',
        'sabor': 'bi-palette',
        'stand': 'bi-shop-window',
        'azucar': 'bi-basket2',
        'sal': 'bi-basket2',
        'pasaboca': 'bi-egg-fried',
        'frapp': 'bi-cup-straw',
        'desechable': 'bi-cup',
    }
    rows = []
    for item in combo.items.all():
        name = item.display_name
        # Quitar prefijo "Categoría: " en copy comercial
        if name.lower().startswith('categoría:'):
            name = name.split(':', 1)[1].strip()
        low = name.lower()
        icon = 'bi-check-circle-fill'
        for key, bi in icon_map.items():
            if key in low:
                icon = bi
                break
        rows.append({
            'name': name,
            'quantity': item.quantity,
            'icon': icon,
            'notes': (item.notes or '').strip(),
        })
    return rows


def _event_landing_context(request, combo: RentalCombo, *, form=None, lead_ok=False):
    settings_obj = SiteSettings.load()
    form = form or EventLandingLeadForm()
    included = _event_landing_included_items(combo)
    comparison = [
        {
            'feature': 'Precio del paquete',
            'mixlab': '$390.000',
            'others': '$500.000',
            'is_price': True,
        },
        {
            'feature': 'Granizadora profesional instalada',
            'mixlab': True,
            'others': 'A veces',
        },
        {
            'feature': 'Insumos y sabores incluidos',
            'mixlab': True,
            'others': False,
        },
        {
            'feature': 'Operario durante el evento',
            'mixlab': True,
            'others': 'Extra',
        },
        {
            'feature': 'Stand / presentación lista',
            'mixlab': True,
            'others': False,
        },
        {
            'feature': 'Vasos + toppings + escarchado',
            'mixlab': True,
            'others': 'Extra',
        },
        {
            'feature': 'Productos con registro sanitario / INVIMA',
            'mixlab': True,
            'others': 'No siempre',
        },
        {
            'feature': 'Probar sabores antes de pagar (Drinzz)',
            'mixlab': True,
            'others': False,
        },
    ]
    steps = [
        {
            'n': '1',
            'title': 'Cuéntanos tu evento',
            'text': 'Tipo, fecha e invitados. 30 segundos.',
        },
        {
            'n': '2',
            'title': 'Te confirmamos cupo',
            'text': 'Un asesor te escribe por WhatsApp.',
        },
        {
            'n': '3',
            'title': 'Prueba sabores',
            'text': 'Visita Drinzz antes de pagar (opcional).',
        },
        {
            'n': '4',
            'title': 'Disfruta',
            'text': 'Llegamos, instalamos y atendemos.',
        },
    ]
    faqs = [
        {
            'q': '¿El precio de $390.000 incluye qué?',
            'a': 'Granizadora, insumos/sabores, operario, stand, vasos y toppings. El transporte no está incluido y se cotiza según la ubicación del evento.',
        },
        {
            'q': '¿Puedo probar los sabores antes de pagar?',
            'a': 'Sí. Te esperamos en Drinzz (Blaz de Lezo) para degustar y ver la máquina en acción, sin compromiso.',
        },
        {
            'q': '¿Los insumos son seguros / tienen INVIMA?',
            'a': 'Trabajamos con bases y concentrados con respaldo sanitario. MixLab opera formalmente como persona natural (con NIT registrado) y con buenas prácticas en evento.',
        },
        {
            'q': '¿Con cuánta anticipación debo reservar?',
            'a': 'Lo ideal es con al menos 7–15 días. Fechas de temporada (fines de semana, bodas, graduaciones) se agotan rápido.',
        },
        {
            'q': '¿Esto es un pago ahora?',
            'a': 'No. El formulario solo solicita tu cotización. Un asesor te confirma disponibilidad y te envía la propuesta por WhatsApp.',
        },
    ]
    value_bullets = [
        'Granizadora profesional lista',
        'Insumos + sabores incluidos',
        'Operario durante el evento',
        'Stand + vasos + toppings',
    ]
    return {
        'combo': combo,
        'form': form,
        'lead_ok': lead_ok,
        'included_items': included,
        'comparison_rows': comparison,
        'steps': steps,
        'faqs': faqs,
        'value_bullets': value_bullets,
        'site_settings': settings_obj,
        'drinzz_maps_url': 'https://share.google/i8HGnsSFpw8nS8q2A',
        'whatsapp_url': settings_obj.whatsapp_url,
        'whatsapp_prefill': 'Hola MixLab, quiero el combo de granizadora para eventos ($390.000). ¿Tienen cupo para mi fecha?',
        'min_event_date': timezone.localdate().isoformat(),
    }


def _process_event_landing_lead(request, combo: RentalCombo, *, source='landing_eventos'):
    """Valida el form, crea solo el lead de eventos y notifica por WhatsApp."""
    form = EventLandingLeadForm(request.POST)
    if not form.is_valid():
        return form, False, False

    lead = form.save(commit=False)
    lead.combo = combo
    lead.quotation = None
    lead.city = 'Cartagena'
    lead.status = 'nuevo'
    lead.source = source or 'landing_eventos'
    lead.save()

    wa_ok = False
    try:
        wa_ok = bool(_notify_wa_event_landing_lead(lead, request=request))
        if not wa_ok:
            logger.warning(
                '[WA-N8N] Lead eventos #%s: webhook no confirmó envío',
                lead.pk,
            )
    except Exception:
        logger.exception('[WA-N8N] Error notificando lead de eventos #%s', getattr(lead, 'pk', None))

    return form, True, wa_ok


def _notify_wa_event_landing_lead(lead: EventLandingLead, *, request=None) -> bool:
    """WhatsApp: nuevo lead desde la landing de eventos (sin cotización)."""
    combo_name = lead.combo.name if lead.combo_id else 'Combo eventos'
    price = ''
    try:
        if lead.combo_id:
            price = f'${lead.combo.selling_price:,.0f}'.replace(',', '.')
    except Exception:
        price = ''

    lines = [
        f'Lead #{lead.pk}',
        f'Organizador: {lead.organizer_name}',
        f'WhatsApp cliente: +{_wa_normalize_phone(lead.phone) or (lead.phone or "—")}',
        f'Tipo: {lead.get_event_type_display()}',
        f'Fecha: {lead.event_date.strftime("%d/%m/%Y")}',
        f'Invitados: {lead.guests_count}',
        f'Lugar: {lead.event_place} · Cartagena',
        f'Combo: {combo_name}',
    ]
    if price:
        lines.append(f'Precio ref.: {price}')
    if lead.email:
        lines.append(f'Correo: {lead.email}')
    if lead.notes:
        lines.append(f'Notas: {lead.notes}')
    lines.append('Sin cotización aún — el asesor la crea si se cuadra.')

    link = ''
    if request is not None:
        try:
            link = request.build_absolute_uri(reverse('store:event_leads_list'))
        except Exception:
            link = '/manager/leads-eventos/'
    else:
        link = '/manager/leads-eventos/'

    message = _wa_build_message(
        '🎉 *Nuevo lead · Eventos*',
        lines,
        link=_absolute_url(link, request=request) if link else '',
    )
    return _notify_whatsapp_n8n(message=message, link='', request=request)


PAQUETE_MESA_SLUG = 'paquete-de-mesa'


def event_landing(request):
    """Landing pública del combo principal para eventos."""
    combo = (
        RentalCombo.objects.filter(available=True, for_events=True)
        .exclude(slug=PAQUETE_MESA_SLUG)
        .prefetch_related('items__product', 'items__category', 'items__rental_price')
        .order_by('-updated_at', '-id')
        .first()
    )
    if not combo:
        combo = (
            RentalCombo.objects.filter(available=True, for_events=True, slug=PAQUETE_MESA_SLUG)
            .first()
        )
    if not combo:
        messages.info(request, 'Pronto publicaremos nuestros combos para eventos.')
        return redirect('store:home')
    return redirect('store:event_landing_combo', slug=combo.slug)


def event_landing_combo(request, slug):
    """Landing de conversión para un combo de eventos (por slug)."""
    combo = get_object_or_404(
        RentalCombo.objects.prefetch_related(
            'items__product', 'items__category', 'items__rental_price'
        ),
        slug=slug,
        available=True,
        for_events=True,
    )

    if combo.slug == PAQUETE_MESA_SLUG:
        return redirect('store:paquete_mesa_landing')

    if request.method == 'POST':
        form, ok, wa_ok = _process_event_landing_lead(request, combo)
        if ok:
            if wa_ok:
                messages.success(
                    request,
                    '¡Listo! Recibimos tu evento y avisamos al equipo por WhatsApp. Pronto te contactamos.',
                )
            else:
                messages.success(
                    request,
                    '¡Listo! Recibimos los datos de tu evento. Un asesor de MixLab te contactará pronto por WhatsApp.',
                )
            return redirect(f"{reverse('store:event_landing_combo', kwargs={'slug': combo.slug})}?ok=1#cotizar")
        ctx = _event_landing_context(request, combo, form=form, lead_ok=False)
        return render(request, 'store/event_landing.html', ctx)

    lead_ok = (request.GET.get('ok') or '') == '1'
    ctx = _event_landing_context(request, combo, lead_ok=lead_ok)
    return render(request, 'store/event_landing.html', ctx)


def _ensure_paquete_mesa_combo() -> RentalCombo:
    """Crea o actualiza el combo comercial Paquete de Mesa."""
    from django.conf import settings as dj_settings
    from django.core.files import File

    combo, created = RentalCombo.objects.get_or_create(
        slug=PAQUETE_MESA_SLUG,
        defaults={
            'name': 'Paquete de Mesa',
            'description': (
                '200 pasabocas + 14 L de frappé en 4 sabores diferentes. '
                'Operario y desechables incluidos. Todo listo para tu evento.'
            ),
            'for_events': True,
            'period_type': 'event',
            'package_price': Decimal('840000.00'),
            'available': True,
        },
    )
    if created or not combo.items.exists():
        wanted = [
            (0, '200 pasabocas', 'Surtido de pasabocas para mesa'),
            (1, '14 L de frappé', 'Frappé listo para servir'),
            (2, '4 sabores diferentes', 'Sabores a elección del cliente'),
            (3, 'Operario por el evento', 'Personal MixLab durante el evento'),
            (4, 'Desechables incluidos', 'Vasos, pajitas y servilletas'),
        ]
        existing = {item.custom_name.strip().lower() for item in combo.items.all()}
        for order, name, notes in wanted:
            if name.lower() in existing:
                continue
            RentalComboItem.objects.create(
                combo=combo,
                custom_name=name,
                quantity=1,
                unit_cost=Decimal('0.00'),
                notes=notes,
                order=order,
                is_modifiable=False,
            )

    if not combo.image:
        img_path = Path(dj_settings.BASE_DIR) / 'static' / 'img' / 'paquete-mesa.jpg'
        if img_path.exists():
            with img_path.open('rb') as fh:
                combo.image.save('paquete-mesa.jpg', File(fh), save=True)

    return combo


def _paquete_mesa_context(request, combo: RentalCombo):
    settings_obj = SiteSettings.load()
    highlights = [
        {'icon': 'bi-egg-fried', 'title': '200 pasabocas', 'text': 'Elige 4 de 6 fritos caribeños'},
        {'icon': 'bi-cup-straw', 'title': '14 L de frappé', 'text': 'Elige 2 de 4 sabores'},
        {'icon': 'bi-person-badge', 'title': 'Operario', 'text': 'Atención durante el evento'},
        {'icon': 'bi-cup', 'title': 'Desechables', 'text': 'Vasos y pajitas incluidos'},
    ]
    flavors = [
        {'id': 'cafe', 'name': 'Café'},
        {'id': 'milo', 'name': 'Milo'},
        {'id': 'frutos-rojos', 'name': 'Frutos rojos'},
        {'id': 'limonada', 'name': 'Limonada'},
    ]
    snacks = [
        {'id': 'deditos', 'name': 'Deditos de queso'},
        {'id': 'arepas', 'name': 'Arepas de huevo con carne'},
        {'id': 'empanadas-harina', 'name': 'Empanadas de harina', 'fillings': ['Queso', 'Pollo', 'Carne']},
        {'id': 'carimanolas', 'name': 'Carimañolas', 'fillings': ['Queso', 'Carne']},
        {'id': 'kibbeh', 'name': 'Kibbeh'},
        {'id': 'empanadas-maiz', 'name': 'Empanadas de maíz', 'fillings': ['Queso', 'Pollo', 'Carne']},
    ]
    faqs = [
        {
            'q': '¿Qué incluye el Paquete de Mesa de $840.000?',
            'a': '200 pasabocas (4 tipos a tu elección), 14 litros de frappé (2 sabores), operario MixLab y desechables. El transporte se cotiza según la ubicación.',
        },
        {
            'q': '¿Cuántos sabores y pasabocas puedo elegir?',
            'a': 'Eliges 2 sabores de 4 (café, Milo, frutos rojos o limonada) y 4 pasabocas de 6 opciones. La reserva se confirma solo por WhatsApp.',
        },
        {
            'q': '¿Para cuántas personas alcanza?',
            'a': 'Está pensado para mesas de evento de ~80 a 120 invitados, según el consumo. Si tu lista es más grande, armamos un extra de pasabocas o litros.',
        },
        {
            'q': '¿El operario viene incluido?',
            'a': 'Sí. Un operario MixLab instala la máquina, sirve el frappé y apoya la mesa durante el evento.',
        },
    ]
    granizadora_url = ''
    other = (
        RentalCombo.objects.filter(available=True, for_events=True)
        .exclude(slug=PAQUETE_MESA_SLUG)
        .order_by('-updated_at', '-id')
        .first()
    )
    if other:
        granizadora_url = reverse('store:event_landing_combo', kwargs={'slug': other.slug})
    return {
        'combo': combo,
        'highlights': highlights,
        'flavors': flavors,
        'snacks': snacks,
        'faqs': faqs,
        'site_settings': settings_obj,
        'hero_image_url': combo.image.url if combo.image else '/static/img/paquete-mesa.jpg',
        'flavors_image_url': '/static/img/paquete-mesa-sabores.jpg',
        'snacks_image_url': '/static/img/paquete-mesa-pasabocas.jpg',
        'package_price_label': '$840.000',
        'whatsapp_url': settings_obj.whatsapp_url,
        'whatsapp_prefill': (
            'Hola MixLab, quiero el Paquete de Mesa ($840.000): '
            '200 pasabocas + 14 L de frappé.'
        ),
        'granizadora_url': granizadora_url,
    }


def paquete_mesa_landing(request):
    """Landing pública del Paquete de Mesa (pasabocas + frappé)."""
    combo = _ensure_paquete_mesa_combo()
    return render(request, 'store/paquete_mesa_landing.html', _paquete_mesa_context(request, combo))


@staff_member_required
def event_leads_list(request):
    """Listado de leads capturados desde la landing de eventos."""
    status = (request.GET.get('status') or '').strip()
    q = (request.GET.get('q') or '').strip()

    leads = (
        EventLandingLead.objects.select_related('combo', 'quotation')
        .order_by('-created_at')
    )
    if status in dict(EventLandingLead.STATUS_CHOICES):
        leads = leads.filter(status=status)
    if q:
        leads = leads.filter(
            Q(organizer_name__icontains=q)
            | Q(phone__icontains=q)
            | Q(event_place__icontains=q)
            | Q(email__icontains=q)
            | Q(notes__icontains=q)
        )

    if request.method == 'POST':
        lead_id = request.POST.get('lead_id')
        new_status = (request.POST.get('status') or '').strip()
        staff_notes = (request.POST.get('staff_notes') or '').strip()
        lead = get_object_or_404(EventLandingLead, pk=lead_id)
        update_fields = ['updated_at']
        if new_status in dict(EventLandingLead.STATUS_CHOICES):
            lead.status = new_status
            update_fields.append('status')
        if 'staff_notes' in request.POST:
            lead.staff_notes = staff_notes
            update_fields.append('staff_notes')
        lead.save(update_fields=update_fields)
        messages.success(request, f'Lead #{lead.id} actualizado.')
        redirect_url = reverse('store:event_leads_list')
        params = []
        if status:
            params.append(f'status={status}')
        if q:
            from urllib.parse import quote
            params.append(f'q={quote(q)}')
        if params:
            redirect_url += '?' + '&'.join(params)
        return redirect(redirect_url)

    counts = {
        key: EventLandingLead.objects.filter(status=key).count()
        for key, _ in EventLandingLead.STATUS_CHOICES
    }
    counts['todos'] = EventLandingLead.objects.count()

    return render(request, 'store/manager/event_leads_list.html', {
        'leads': leads[:200],
        'status_filter': status,
        'q': q,
        'status_choices': EventLandingLead.STATUS_CHOICES,
        'counts': counts,
    })


def alianzas(request):
    """Listado de alianzas estratégicas de MixLab."""
    alliances = [
        {
            'slug': 'biztra',
            'name': 'Biztra',
            'tagline': 'Sistema integral para el control y crecimiento de tu negocio',
            'badge': 'Nueva alianza',
            'benefit': '1 mes gratis por compras acumuladas > $490.000',
            'icon': 'bi-graph-up-arrow',
            'logo': 'img/logo-biztra-clear.png',
            'url_name': 'store:alianza_biztra',
            'active': True,
        },
        {
            'slug': 'drinzz',
            'name': 'Drinzz',
            'tagline': 'Toda la infraestructura para un punto de granizados en tu local',
            'badge': 'Modelo de negocio',
            'benefit': 'Desde 20/80 · sube a 30/70 + bono 10% · $500.000 a $3.500.000',
            'icon': 'bi-cup-straw',
            'logo': 'img/logo-drinzz-clear.png',
            'url_name': 'store:alianza_drinzz',
            'active': True,
        },
    ]
    return render(request, 'store/alianzas.html', {'alliances': alliances})


def product_list(request):
    """Catálogo de productos (tienda) con filtros y ordenamiento."""
    products = Product.objects.filter(available=True).select_related('category')

    # --- Filtros básicos ---
    category_slug = request.GET.get('category', '').strip()
    search_query = request.GET.get('q', '').strip()

    if category_slug:
        products = products.filter(category__slug=category_slug)

    if search_query:
        products = products.filter(
            Q(name__icontains=search_query)
            | Q(description__icontains=search_query)
            | Q(keywords__icontains=search_query)
        )

    # --- Filtro por precio ---
    min_price_param = request.GET.get('min_price', '').strip()
    max_price_param = request.GET.get('max_price', '').strip()

    try:
        min_price = Decimal(min_price_param) if min_price_param else None
    except (ArithmeticError, ValueError):
        min_price = None

    try:
        max_price = Decimal(max_price_param) if max_price_param else None
    except (ArithmeticError, ValueError):
        max_price = None

    # Solo aplicar filtro de precio si es mayor que 0 (0 = sin filtro)
    if min_price is not None and min_price > 0:
        products = products.filter(price__gte=min_price)
    if max_price is not None and max_price > 0:
        products = products.filter(price__lte=max_price)

    # --- Filtro por atributo ---
    attr_key_param = request.GET.get('attr_key', '').strip()
    attr_value_param = request.GET.get('attr_value', '').strip()
    if attr_key_param and attr_value_param:
        products = products.filter(
            attributes__key=attr_key_param,
            attributes__value=attr_value_param
        ).distinct()

    # --- Ordenamiento ---
    order = request.GET.get('order', '').strip()
    if order == 'price_asc':
        products = products.order_by('price')
    elif order == 'price_desc':
        products = products.order_by('-price')
    elif order == 'name_asc':
        products = products.order_by('name')
    elif order == 'name_desc':
        products = products.order_by('-name')
    else:
        products = products.order_by('-created_at')

    # --- Cantidades en carrito (igual que en home) ---
    cart_quantities: dict[int, int] = {}
    if request.user.is_authenticated:
        try:
            cart_obj = Cart.objects.get(user=request.user)
            for item in cart_obj.items.only('product_id', 'quantity'):
                cart_quantities[item.product_id] = cart_quantities.get(item.product_id, 0) + item.quantity
        except Cart.DoesNotExist:
            pass
    else:
        session_cart = request.session.get('cart', {})
        for product_id_str, quantity in session_cart.items():
            try:
                product_id, _vid = parse_session_cart_key(product_id_str)
                cart_quantities[product_id] = cart_quantities.get(product_id, 0) + int(quantity)
            except (ValueError, TypeError):
                continue

    paginator = Paginator(products, 12)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    # Presentaciones (variaciones tipo 'presentation') para productos de la página
    product_ids = [p.id for p in page_obj]
    presentations_map: dict[int, str] = {}
    if product_ids:
        for var in ProductVariation.objects.filter(
            product_id__in=product_ids, variation_type='presentation', available=True
        ).order_by('product_id'):
            if var.product_id not in presentations_map:
                presentations_map[var.product_id] = var.value

    for product in page_obj:
        product.cart_quantity = cart_quantities.get(product.id, 0)
        product.presentation_value = presentations_map.get(product.id)

    category_qs = cache.get('catalog_category_counts')
    if category_qs is None:
        category_qs = list(
            Category.objects.annotate(
                product_count=Count('products', filter=Q(products__available=True))
            )
        )
        cache.set('catalog_category_counts', category_qs, 180)

    price_range = cache.get('catalog_price_range')
    if price_range is None:
        price_range = Product.objects.filter(available=True).aggregate(
            min_price_global=Min('price'), max_price_global=Max('price')
        )
        cache.set('catalog_price_range', price_range, 180)

    attr_cache_key = f'catalog_attrs:{category_slug}'
    attr_options = []
    if not search_query and min_price in (None, Decimal('0')) and max_price in (None, Decimal('0')):
        attr_options = cache.get(attr_cache_key)
    if attr_options is None:
        attr_qs = ProductAttribute.objects.filter(product__available=True)
        if category_slug:
            attr_qs = attr_qs.filter(product__category__slug=category_slug)
        attr_options = list(
            attr_qs.values('key', 'value')
            .annotate(count=Count('product', distinct=True))
            .order_by('key', 'value')[:40]
        )
        if not search_query:
            cache.set(attr_cache_key, attr_options, 180)

    top_products = list(Product.objects.filter(available=True).order_by('-created_at')[:3])

    context = {
        'products': page_obj,
        'categories': category_qs,
        'current_category': category_slug,
        'search_query': search_query,
        'min_price': min_price_param,
        'max_price': max_price_param,
        'attr_key': attr_key_param,
        'attr_value': attr_value_param,
        'attr_options': attr_options,
        'order': order,
        'price_range': price_range,
        'top_products': top_products,
    }

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return render(request, 'store/product_list_partial.html', context)
    return render(request, 'store/product_list.html', context)


def product_detail(request, slug):
    """Product detail page"""
    product = get_object_or_404(
        Product.objects.select_related('category').prefetch_related(
            Prefetch('images', queryset=ProductImage.objects.order_by('-is_primary', 'created_at')),
            Prefetch('attributes', queryset=ProductAttribute.objects.order_by('order', 'key')),
            Prefetch(
                'variations',
                queryset=ProductVariation.objects.order_by('variation_type', 'value'),
                to_attr='available_variations',
            ),
        ),
        slug=slug,
        available=True,
    )

    images = list(product.images.all())
    primary_image = product.image or None
    if not primary_image:
        for img in images:
            if img.is_primary:
                primary_image = img
                break
        if not primary_image and images:
            primary_image = images[0]

    attributes = list(product.attributes.all())
    variations = list(getattr(product, 'available_variations', []))

    cart_quantity = 0
    if request.user.is_authenticated:
        try:
            cart_obj = Cart.objects.get(user=request.user)
            cart_quantity = sum(
                item.quantity for item in cart_obj.items.filter(product=product).only('quantity')
            )
        except Cart.DoesNotExist:
            pass
    else:
        session_cart = request.session.get('cart', {})
        if isinstance(session_cart, dict):
            for key, qty in session_cart.items():
                try:
                    pid, _vid = parse_session_cart_key(key)
                    if pid == product.id:
                        cart_quantity += int(qty)
                except (TypeError, ValueError):
                    continue

    related_products = list(product.related_products.filter(available=True)[:8])
    if not related_products and product.category_id:
        related_products = list(
            Product.objects.filter(category_id=product.category_id, available=True)
            .exclude(id=product.id)[:8]
        )

    is_favorited = False
    if request.user.is_authenticated:
        try:
            from .models import FavoriteProduct
            is_favorited = FavoriteProduct.objects.filter(user=request.user, product=product).exists()
        except Exception:
            is_favorited = False

    context = {
        'product': product,
        'images': images,
        'primary_image': primary_image,
        'attributes': attributes,
        'variations': variations,
        'cart_quantity': cart_quantity,
        'related_products': related_products,
        'is_favorited': is_favorited,
    }
    return render(request, 'store/product_detail.html', context)


def cart(request):
    """Shopping cart page"""
    if request.user.is_authenticated:
        cart_obj, created = Cart.objects.get_or_create(user=request.user)
        cart_items = list(cart_obj.items.select_related('product', 'variation'))
        cart_total = sum((item.subtotal for item in cart_items), Decimal('0.00'))
        cart_item_count = sum(item.quantity for item in cart_items)
    else:
        cart_items, cart_total, cart_item_count = iter_session_cart(request.session.get('cart', {}))
    
    context = {
        'cart_items': cart_items,
        'cart_total': cart_total,
        'cart_item_count': cart_item_count,
    }
    return render(request, 'store/cart.html', context)


def add_to_cart(request, product_id):
    """Add product to cart"""
    product = get_object_or_404(Product, id=product_id, available=True)
    quantity = int(request.POST.get('quantity', 1))
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    variation = resolve_variation(product, request.POST.get('variation_id'))
    available_stock = variation.stock if variation else product.stock
    display_name = f'{product.name} · {variation.value}' if variation else product.name

    if available_stock <= 0:
        error_message = 'Este producto no tiene stock disponible.'
        if is_ajax:
            return JsonResponse({
                'success': False,
                'error': error_message,
                'available_stock': 0,
            }, status=400)
        messages.error(request, error_message)
        return redirect('store:product_detail', slug=product.slug)
    if quantity < 1:
        quantity = 1
    if quantity > available_stock:
        error_message = f'No hay suficiente stock. Solo hay {available_stock} unidades disponibles.'
        if is_ajax:
            return JsonResponse({
                'success': False,
                'error': error_message,
                'available_stock': available_stock,
            }, status=400)
        messages.error(request, error_message)
        return redirect('store:product_detail', slug=product.slug)

    if request.user.is_authenticated:
        cart_obj, created = Cart.objects.get_or_create(user=request.user)
        cart_item, created = CartItem.objects.get_or_create(
            cart=cart_obj,
            product=product,
            variation=variation,
            defaults={'quantity': quantity}
        )
        if not created:
            if cart_item.quantity + quantity > available_stock:
                error_message = f'No hay suficiente stock. Solo hay {available_stock} unidades disponibles.'
                if is_ajax:
                    return JsonResponse({
                        'success': False,
                        'error': error_message,
                        'available_stock': available_stock,
                        'product_id': product.id,
                        'cart_quantity': cart_item.quantity,
                    }, status=400)
                messages.error(request, error_message)
                return redirect('store:product_detail', slug=product.slug)
            cart_item.quantity += quantity
            cart_item.save()

        cart_item_count = sum(item.quantity for item in cart_obj.items.only('quantity'))
        line_qty = cart_item.quantity
    else:
        cart = request.session.get('cart', {})
        product_id_str = session_cart_key(product_id, variation.id if variation else None)
        current_quantity = int(cart.get(product_id_str, 0) or 0)

        if current_quantity + quantity > available_stock:
            error_message = f'No hay suficiente stock. Solo hay {available_stock} unidades disponibles.'
            if is_ajax:
                return JsonResponse({
                    'success': False,
                    'error': error_message,
                    'available_stock': available_stock,
                    'product_id': product.id,
                    'cart_quantity': current_quantity,
                }, status=400)
            messages.error(request, error_message)
            return redirect('store:product_detail', slug=product.slug)

        cart[product_id_str] = current_quantity + quantity
        request.session['cart'] = cart
        request.session.modified = True
        cart_item_count = sum(int(v) for v in cart.values())
        line_qty = cart[product_id_str]

    if is_ajax:
        return JsonResponse({
            'success': True,
            'product_name': display_name,
            'cart_item_count': cart_item_count,
            'product_id': product.id,
            'product_stock': available_stock,
            'cart_quantity': line_qty,
            'variation_id': variation.id if variation else None,
        })

    messages.success(request, f'{display_name} agregado al carrito')
    return redirect('store:cart')


def update_cart_item(request, item_id):
    """Update cart item quantity"""
    if request.method != 'POST':
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'error': 'Método no permitido'}, status=405)
        return redirect('store:cart')
    
    quantity = int(request.POST.get('quantity', 1))
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    
    if request.user.is_authenticated:
        try:
            cart_item = CartItem.objects.select_related('product', 'variation').get(
                id=int(item_id), cart__user=request.user
            )
            product = cart_item.product
            available_stock = cart_item.variation.stock if cart_item.variation_id else product.stock

            if quantity > available_stock:
                error_message = f'No hay suficiente stock. Solo hay {available_stock} unidades disponibles.'
                if is_ajax:
                    return JsonResponse({
                        'success': False,
                        'error': error_message,
                        'available_stock': available_stock,
                        'product_id': product.id,
                        'product_stock': available_stock,
                    }, status=400)
                messages.error(request, error_message)
                return redirect('store:cart')
            
            if quantity > 0:
                cart_item.quantity = quantity
                cart_item.save()
                cart_obj = cart_item.cart
                item_subtotal = cart_item.subtotal
                final_quantity = quantity
            else:
                cart_obj = cart_item.cart
                item_subtotal = Decimal('0.00')
                final_quantity = 0
                product_id = product.id
                product_stock = product.stock
                cart_item.delete()
            
            cart_item_count = sum(i.quantity for i in cart_obj.items.only('quantity'))
            cart_total = cart_obj.total
            product_id = product.id
            product_stock = available_stock
        except (CartItem.DoesNotExist, ValueError, TypeError):
            if is_ajax:
                return JsonResponse({
                    'success': False,
                    'error': 'Item no encontrado',
                }, status=404)
            messages.error(request, 'Item no encontrado')
            return redirect('store:cart')
    else:
        cart = request.session.get('cart', {})
        product_id_str = str(item_id)
        try:
            pid, vid = parse_session_cart_key(product_id_str)
            product = Product.objects.get(id=pid, available=True)
            variation = ProductVariation.objects.filter(id=vid, product=product).first() if vid else None
            available_stock = variation.stock if variation else product.stock

            if quantity > available_stock:
                error_message = f'No hay suficiente stock. Solo hay {available_stock} unidades disponibles.'
                if is_ajax:
                    return JsonResponse({
                        'success': False,
                        'error': error_message,
                        'available_stock': available_stock,
                        'product_id': product.id,
                        'product_stock': available_stock,
                    }, status=400)
                messages.error(request, error_message)
                return redirect('store:cart')
        except (Product.DoesNotExist, ValueError, TypeError):
            if is_ajax:
                return JsonResponse({
                    'success': False,
                    'error': 'Producto no encontrado',
                }, status=404)
            messages.error(request, 'Producto no encontrado')
            return redirect('store:cart')

        if quantity > 0:
            cart[product_id_str] = quantity
        else:
            cart.pop(product_id_str, None)

        request.session['cart'] = cart
        request.session.modified = True

        items, cart_total, cart_item_count = iter_session_cart(cart)
        item_subtotal = Decimal('0.00')
        for it in items:
            if str(it.id) == product_id_str:
                item_subtotal = it.subtotal
                break

        product_id = product.id
        product_stock = available_stock
        final_quantity = quantity
    
    # Handle AJAX requests
    if is_ajax:
        return JsonResponse({
            'success': True,
            'cart_item_count': cart_item_count,
            'cart_total': str(cart_total),
            'item_subtotal': str(item_subtotal),
            'product_id': product_id,
            'product_stock': product_stock,
            'cart_quantity': final_quantity,
        })
    
    messages.success(request, 'Carrito actualizado')
    return redirect('store:cart')


def remove_from_cart(request, item_id):
    """Remove item from cart"""
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    
    if request.user.is_authenticated:
        try:
            cart_item = CartItem.objects.select_related('product', 'variation').get(
                id=int(item_id), cart__user=request.user
            )
            product_id = cart_item.product.id
            product_stock = cart_item.variation.stock if cart_item.variation_id else cart_item.product.stock
            cart_item.delete()
            cart_obj = Cart.objects.get(user=request.user)
            cart_item_count = sum(i.quantity for i in cart_obj.items.only('quantity'))
            cart_total = cart_obj.total
        except (CartItem.DoesNotExist, ValueError, TypeError):
            if is_ajax:
                return JsonResponse({
                    'success': False,
                    'error': 'Item no encontrado',
                }, status=404)
            messages.error(request, 'Item no encontrado')
            return redirect('store:cart')
    else:
        cart = request.session.get('cart', {})
        product_id_str = str(item_id)
        try:
            pid, vid = parse_session_cart_key(product_id_str)
            product = Product.objects.get(id=pid, available=True)
            variation = ProductVariation.objects.filter(id=vid, product=product).first() if vid else None
            product_id = product.id
            product_stock = variation.stock if variation else product.stock
        except (Product.DoesNotExist, ValueError, TypeError):
            product_id = None
            product_stock = 0

        cart.pop(product_id_str, None)
        request.session['cart'] = cart
        request.session.modified = True
        _items, cart_total, cart_item_count = iter_session_cart(cart)
    
    # Handle AJAX requests
    if is_ajax:
        return JsonResponse({
            'success': True,
            'cart_item_count': cart_item_count,
            'cart_total': str(cart_total),
            'product_id': product_id if product_id else None,
            'product_stock': product_stock if product_id else 0,
            'cart_quantity': 0,
        })
    
    messages.success(request, 'Item eliminado del carrito')
    return redirect('store:cart')


@login_required
def checkout(request):
    """Checkout page"""
    if not request.user.is_authenticated:
        messages.error(request, 'Debes iniciar sesión para realizar el checkout')
        return redirect('accounts:login')

    cart_obj, created = Cart.objects.get_or_create(user=request.user)
    cart_items = list(cart_obj.items.select_related('product', 'variation'))

    if not cart_items:
        messages.warning(request, 'Tu carrito está vacío')
        return redirect('store:cart')

    # Direcciones de envío guardadas
    default_address = None
    addresses = []
    if hasattr(request.user, 'shipping_addresses'):
        addresses = list(request.user.shipping_addresses.all())
        if hasattr(request.user, 'profile') and request.user.profile.default_shipping_address_id:
            default_address = request.user.profile.default_shipping_address

    # Si el usuario confirma el pedido, generar una cotización como en guest_checkout
    if request.method == 'POST':
        from decimal import Decimal

        # Si el usuario eligió una dirección guardada, tomamos los datos desde ahí
        saved_address_id = (request.POST.get('saved_address') or '').strip()
        departamento = city = address = ref = maps_url = phone = ''
        from_saved_address = False
        notes_extra = request.POST.get('shipping_notes', '').strip()

        if saved_address_id:
            from accounts.models import ShippingAddress
            try:
                addr_obj = ShippingAddress.objects.get(id=saved_address_id, user=request.user)
                departamento = addr_obj.departamento or ''
                city = addr_obj.city or ''
                address = addr_obj.address or ''
                ref = addr_obj.punto_referencia or ''
                maps_url = addr_obj.google_maps_ubicacion or ''
                phone = addr_obj.phone or ''
                from_saved_address = True
            except ShippingAddress.DoesNotExist:
                saved_address_id = ''

        # Si NO hay dirección guardada seleccionada, usamos lo que viene del formulario (nueva ubicación)
        if not saved_address_id:
            departamento = request.POST.get('shipping_departamento', '').strip()
            city = request.POST.get('shipping_city', '').strip()
            address = request.POST.get('shipping_address', '').strip()
            ref = request.POST.get('shipping_punto_referencia', '').strip()
            maps_url = request.POST.get('shipping_google_maps', '').strip()
            phone = request.POST.get('shipping_phone', '').strip()

        # Validaciones mínimas con detalle de qué falta
        missing = []
        # Si viene de una dirección guardada, asumimos que es válida
        if not from_saved_address:
            if not departamento:
                missing.append('Departamento')
            if not city:
                missing.append('Ciudad')
            if not address:
                missing.append('Dirección exacta')
            if not phone:
                missing.append('Teléfono')

        if missing:
            messages.error(
                request,
                'Por favor completa los siguientes campos obligatorios: ' + ', '.join(missing)
            )
        else:
            extra_notes_parts = [address]
            if ref:
                extra_notes_parts.append(f"Punto de referencia: {ref}")
            if maps_url:
                extra_notes_parts.append(f"Ubicación (mapa): {maps_url}")
            if notes_extra:
                extra_notes_parts.append(f"Notas adicionales: {notes_extra}")
            notes = " | ".join(extra_notes_parts)

            user = request.user
            full_name = user.get_full_name() or user.username
            email = user.email or ''
            profile = getattr(user, 'profile', None)
            kind = 'natural'
            if profile and (profile.client_type or '') in ('natural', 'empresa'):
                kind = profile.client_type
            if not phone and profile:
                phone = (profile.phone or '').strip()

            quotation_obj = Quotation.objects.create(
                created_by=user,
                existing_client=user,
                client_kind=kind,
                client_name=full_name,
                client_email=email,
                client_phone=phone,
                client_departamento=departamento,
                client_city=city,
                notes=notes,
                total=Decimal('0.00'),
            )

            running_total = Decimal('0.00')
            for item in cart_items:
                price = getattr(item, 'unit_price', None) or item.product.selling_price
                custom_name = ''
                if getattr(item, 'variation_id', None) or getattr(item, 'variation', None):
                    custom_name = getattr(item, 'display_name', '') or ''
                qitem = QuotationItem.objects.create(
                    quotation=quotation_obj,
                    product=item.product,
                    custom_name=custom_name,
                    quantity=item.quantity,
                    unit_price=price,
                    subtotal=price * item.quantity,
                )
                running_total += qitem.subtotal

            quotation_obj.total = running_total
            quotation_obj.save(update_fields=['total', 'updated_at'])

            # Vaciar carrito del usuario
            cart_obj.items.all().delete()

            # Enviar aviso a Telegram como pedido de cliente registrado
            logger.info(
                "[CHECKOUT] Enviando notificación a Telegram para cotización %s (cliente registrado)",
                quotation_obj.id,
            )
            _notify_telegram_new_quotation(quotation_obj, is_registered=True)
            _notify_wa_new_quotation(quotation_obj, source='Checkout cliente registrado', request=request)

            # Mostrar la misma página de "pasarela deshabilitada" / pedido registrado
            return render(request, 'store/guest_checkout_success.html', {
                'quote': quotation_obj,
                'cart_items': cart_items,
            })

    from accounts.forms import DEPARTAMENTOS_COLOMBIA
    context = {
        'cart_items': cart_items,
        'cart_total': cart_obj.total,
        'default_address': default_address,
        'addresses': addresses,
        'departamentos': [c for c in DEPARTAMENTOS_COLOMBIA if c[0]],
    }
    return render(request, 'store/checkout.html', context)


def guest_checkout(request):
    """Checkout como invitado: usa carrito de sesión, no crea usuario, genera cotización."""
    if request.user.is_authenticated:
        # Usuarios logueados deben usar el checkout normal
        return redirect('store:checkout')

    from decimal import Decimal

    session_cart = request.session.get('cart', {})
    if not isinstance(session_cart, dict) or not session_cart:
        messages.warning(request, 'Tu carrito está vacío')
        return redirect('store:cart')

    cart_items, cart_total, _count = iter_session_cart(session_cart)

    if not cart_items:
        messages.warning(request, 'Tu carrito está vacío')
        return redirect('store:cart')

    if request.method == 'POST':
        form = GuestCheckoutForm(request.POST)
        if form.is_valid():
            # Crear cotización a partir del carrito de sesión
            full_name = form.cleaned_data['full_name']
            email = form.cleaned_data['email']
            client_type = form.cleaned_data['client_type']
            departamento = form.cleaned_data['departamento']
            city = form.cleaned_data['city']
            address = form.cleaned_data['address']
            lat = form.cleaned_data.get('map_lat') or ''
            lng = form.cleaned_data.get('map_lng') or ''
            ref = form.cleaned_data.get('punto_referencia') or ''
            phone = form.cleaned_data['phone']

            extra_notes_parts = [address]
            if ref:
                extra_notes_parts.append(f"Punto de referencia: {ref}")
            if lat and lng:
                maps_url = f"https://www.google.com/maps?q={lat},{lng}"
                extra_notes_parts.append(f"Ubicación (mapa): {maps_url}")
            notes = " | ".join(extra_notes_parts)

            quotation_obj = Quotation.objects.create(
                created_by=None,
                existing_client=None,
                client_kind=client_type or 'natural',
                client_name=full_name,
                client_email=email,
                client_phone=phone,
                client_departamento=departamento,
                client_city=city,
                notes=notes,
                total=Decimal('0.00'),
            )

            running_total = Decimal('0.00')
            for item in cart_items:
                price = getattr(item, 'unit_price', None) or item.product.selling_price
                custom_name = ''
                if getattr(item, 'variation_id', None) or getattr(item, 'variation', None):
                    custom_name = getattr(item, 'display_name', '') or ''
                qitem = QuotationItem.objects.create(
                    quotation=quotation_obj,
                    product=item.product,
                    custom_name=custom_name,
                    quantity=item.quantity,
                    unit_price=price,
                    subtotal=price * item.quantity,
                )
                running_total += qitem.subtotal

            quotation_obj.total = running_total
            quotation_obj.save(update_fields=['total', 'updated_at'])

            # Limpiar carrito de sesión
            request.session['cart'] = {}
            request.session.modified = True

            # Enviar aviso a Telegram (si está configurado)
            logger.info(
                "[GUEST_CHECKOUT] Enviando notificación a Telegram para cotización %s (cliente invitado)",
                quotation_obj.id,
            )
            _notify_telegram_new_quotation(quotation_obj, is_registered=False)
            _notify_wa_new_quotation(quotation_obj, source='Checkout invitado / cliente', request=request)

            return render(request, 'store/guest_checkout_success.html', {
                'quote': quotation_obj,
                'cart_items': cart_items,
            })
    else:
        form = GuestCheckoutForm()

    return render(request, 'store/guest_checkout.html', {
        'form': form,
        'cart_items': cart_items,
        'cart_total': cart_total,
    })


def guest_checkout_login(request):
    """
    Login desde la pestaña 'Ya he comprado / Tengo cuenta' en guest_checkout.
    - Autentica al usuario.
    - Pasa el carrito de sesión al carrito del usuario.
    - Redirige a /checkout/ para continuar el flujo normal.
    """
    if request.method != 'POST':
        return redirect('store:guest_checkout')

    username = (request.POST.get('username') or '').strip()
    password = (request.POST.get('password') or '').strip()

    # Guardamos el carrito de sesión ANTES de hacer login
    session_cart = request.session.get('cart', {}) or {}

    user = authenticate(request, username=username, password=password)
    if not user:
        messages.error(request, 'Usuario o contraseña incorrectos.')
        return redirect('store:guest_checkout')

    if isinstance(session_cart, dict) and session_cart:
        cart_obj, _ = Cart.objects.get_or_create(user=user)
        session_items, _total, _count = iter_session_cart(session_cart)
        for sitem in session_items:
            item, created = CartItem.objects.get_or_create(
                cart=cart_obj,
                product=sitem.product,
                variation=sitem.variation,
                defaults={'quantity': sitem.quantity},
            )
            if not created:
                item.quantity += sitem.quantity
                item.save()

    # Hacemos login (rota la sesión pero ya tenemos el carrito en DB)
    auth_login(request, user)

    # Limpiamos carrito de sesión (opcional)
    request.session['cart'] = {}
    request.session.modified = True

    return redirect('store:checkout')


@login_required
def order_list(request):
    """Mis pedidos: compras (Orders), cotizaciones (Quotations), más comprados y favoritos."""
    from .models import FavoriteProduct

    # Solo pedidos ya pagados (el usuario ve estado: Pagado, En preparación, Enviado, Entregado)
    orders = (
        Order.objects
        .filter(user=request.user, status__in=['paid', 'preparing', 'shipped', 'delivered'])
        .prefetch_related('items__product')
        .order_by('-created_at')
    )

    quotations = (
        Quotation.objects
        .filter(existing_client=request.user)
        .prefetch_related('items__product')
        .order_by('-created_at')
    )

    favorites = (
        FavoriteProduct.objects
        .filter(user=request.user)
        .select_related('product', 'product__category')
        .order_by('-created_at')
    )

    # Top productos más comprados por este usuario
    top_products = []
    top = (
        OrderItem.objects
        .filter(order__user=request.user)
        .values('product_id')
        .annotate(total_qty=Sum('quantity'))
        .order_by('-total_qty')[:8]
    )
    top_ids = [row['product_id'] for row in top]
    products_by_id = Product.objects.filter(id__in=top_ids, available=True).in_bulk()
    for row in top:
        p = products_by_id.get(row['product_id'])
        if not p:
            continue
        top_products.append({'product': p, 'qty': row['total_qty']})

    context = {
        'orders': orders,
        'quotations': quotations,
        'favorites': favorites,
        'top_products': top_products,
    }
    return render(request, 'store/order_list.html', context)


@login_required
def favorite_toggle(request, product_id: int):
    """Guardar / quitar producto de favoritos (solo usuarios logueados)."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)

    from .models import FavoriteProduct
    product = get_object_or_404(Product, id=product_id, available=True)

    obj = FavoriteProduct.objects.filter(user=request.user, product=product).first()
    if obj:
        obj.delete()
        return JsonResponse({'ok': True, 'favorited': False})
    FavoriteProduct.objects.create(user=request.user, product=product)
    return JsonResponse({'ok': True, 'favorited': True})


@login_required
def order_detail(request, order_id):
    """Order detail page"""
    order = get_object_or_404(Order, id=order_id, user=request.user)
    
    context = {
        'order': order,
    }
    return render(request, 'store/order_detail.html', context)


def about(request):
    """About page"""
    return render(request, 'store/about.html')


def privacy_policy(request):
    """Privacy policy page"""
    return render(request, 'store/privacy_policy.html')


def normatividad(request):
    """Normatividad page"""
    return render(request, 'store/normatividad.html')


def requisitos(request):
    """Landing pública de requisitos de la granizadora y política de cumplimiento."""
    settings_obj = SiteSettings.load()
    wa_cta = _wa_me_url(
        settings_obj.whatsapp_number or '',
        'Hola MixLab, quiero confirmar los requisitos del servicio para mi evento.',
    )
    from django.templatetags.static import static as static_url
    hero_video_static = ''
    if not settings_obj.portfolio_hero_video:
        try:
            hero_video_static = static_url('img/portfolio-hero.mp4')
        except Exception:
            hero_video_static = ''
    return render(request, 'store/requisitos.html', {
        'settings_obj': settings_obj,
        'wa_cta': wa_cta,
        'hero_video_static': hero_video_static,
    })


# Manager - Clientes (staff only)
@staff_member_required
def client_list(request):
    """List all clients (non-staff users) with filters by search, type, email and phone."""
    from accounts.models import UserProfile
    clients = User.objects.filter(is_staff=False).select_related('profile').order_by('-date_joined')
    # Filtro por búsqueda (usuario, nombre, apellido)
    search = (request.GET.get('q') or '').strip()
    if search:
        clients = clients.filter(
            Q(username__icontains=search)
            | Q(first_name__icontains=search)
            | Q(last_name__icontains=search)
        )
    # Filtro por correo
    filter_correo = (request.GET.get('correo') or '').strip()
    if filter_correo:
        clients = clients.filter(email__icontains=filter_correo)
    # Filtro por teléfono (perfil)
    filter_telefono = (request.GET.get('telefono') or '').strip()
    if filter_telefono:
        clients = clients.filter(profile__phone__icontains=filter_telefono)
    # Filtro por tipo de cliente (perfil)
    client_type = request.GET.get('tipo')
    if client_type and client_type in dict(UserProfile.CLIENT_TYPE_CHOICES):
        clients = clients.filter(profile__client_type=client_type)
    paginator = Paginator(clients, 20)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    context = {
        'page_obj': page_obj,
        'filter_q': search,
        'filter_correo': filter_correo,
        'filter_telefono': filter_telefono,
        'filter_tipo': client_type,
        'client_type_choices': UserProfile.CLIENT_TYPE_CHOICES,
    }
    return render(request, 'store/manager/client_list.html', context)


@staff_member_required
def client_create(request):
    """Create a new client (user with is_staff=False) with teléfono, tipo de cliente y dirección."""
    from store.forms import ClientCreateForm
    if request.method == 'POST':
        form = ClientCreateForm(request.POST)
        if form.is_valid():
            user = form.save(commit=False)
            user.is_staff = False
            user.save()
            # ClientCreateForm.save() already updates profile when commit=True; we saved user manually
            if hasattr(user, 'profile'):
                user.profile.phone = form.cleaned_data.get('phone', '')
                user.profile.client_type = form.cleaned_data.get('client_type', 'natural')
                user.profile.departamento = form.cleaned_data.get('departamento', '')
                user.profile.city = form.cleaned_data.get('city', '')
                user.profile.address = form.cleaned_data.get('address', '')
                user.profile.save()
            messages.success(request, f'Cliente "{user.get_full_name() or user.username}" creado correctamente.')
            # Guardar contraseña en sesión para mostrarla una sola vez en la página de detalle
            request.session['new_client_password'] = form.cleaned_data.get('password1', '')
            return redirect('store:client_detail', client_id=user.id)
    else:
        form = ClientCreateForm()
    for field in form.fields.values():
        current = field.widget.attrs.get('class', '')
        if 'form-control' not in current and 'form-select' not in current:
            field.widget.attrs['class'] = f'{current} form-control'.strip()
    context = {'form': form}
    return render(request, 'store/manager/client_form.html', context)


@staff_member_required
def client_detail(request, client_id):
    """View client details. Pass new_password if just created (from session, shown once)."""
    from .models import Quotation
    from decimal import Decimal
    client = get_object_or_404(User, id=client_id, is_staff=False)
    new_password = request.session.pop('new_client_password', None)
    # Cotizaciones del cliente (como existing_client)
    quotations = Quotation.objects.filter(existing_client=client).order_by('-created_at')
    quotations_active = quotations.exclude(quotation_status__in=['vencida', 'cancelada'])
    total_quotations = quotations.count()
    active_count = quotations_active.count()
    total_quoted = quotations.aggregate(s=Sum('total'))['s'] or Decimal('0')
    # Pedidos del cliente
    orders = client.orders.all().order_by('-created_at')
    total_orders = orders.count()
    total_ordered = orders.aggregate(s=Sum('total'))['s'] or Decimal('0')
    context = {
        'client': client,
        'new_password': new_password,
        'quotations_active': quotations_active[:10],
        'quotations': quotations,
        'total_quotations': total_quotations,
        'active_quotations_count': active_count,
        'total_quoted': total_quoted,
        'orders': orders[:10],
        'total_orders': total_orders,
        'total_ordered': total_ordered,
    }
    return render(request, 'store/manager/client_detail.html', context)


@staff_member_required
def client_edit(request, client_id):
    """Edit a client"""
    from store.forms import ClientEditForm
    client = get_object_or_404(User, id=client_id, is_staff=False)
    if request.method == 'POST':
        form = ClientEditForm(request.POST)
        if form.is_valid():
            client.email = form.cleaned_data['email']
            client.first_name = form.cleaned_data['first_name']
            client.last_name = form.cleaned_data['last_name']
            client.save()
            if hasattr(client, 'profile'):
                client.profile.phone = form.cleaned_data.get('phone', '')
                client.profile.client_type = form.cleaned_data.get('client_type', 'natural')
                client.profile.departamento = form.cleaned_data.get('departamento', '')
                client.profile.city = form.cleaned_data.get('city', '')
                client.profile.address = form.cleaned_data.get('address', '')
                client.profile.save()

            # Actualizar cotizaciones vinculadas con el nombre/datos actuales
            linked_quotes = Quotation.objects.filter(existing_client=client)
            updated_quotes = 0
            for quote in linked_quotes.iterator():
                if quote.sync_client_snapshot_from_profile(save=True):
                    updated_quotes += 1

            msg = f'Cliente "{client.get_full_name() or client.username}" actualizado.'
            if updated_quotes:
                msg += f' Se sincronizaron {updated_quotes} cotización(es).'
            messages.success(request, msg)
            return redirect('store:client_detail', client_id=client.id)
    else:
        profile = getattr(client, 'profile', None)
        phone = (getattr(profile, 'phone', None) or '').replace('+57 ', '').replace('+57', '').strip() if profile else ''
        form = ClientEditForm(initial={
            'email': client.email,
            'first_name': client.first_name,
            'last_name': client.last_name,
            'phone': phone or '',
            'client_type': getattr(profile, 'client_type', 'natural') if profile else 'natural',
            'departamento': getattr(profile, 'departamento', '') or '' if profile else '',
            'city': getattr(profile, 'city', '') or '' if profile else '',
            'address': getattr(profile, 'address', '') or '' if profile else '',
        })
    context = {'form': form, 'client': client}
    return render(request, 'store/manager/client_edit.html', context)


@staff_member_required
def client_delete(request, client_id):
    """Delete a client (with confirmation)"""
    client = get_object_or_404(User, id=client_id, is_staff=False)
    if request.method == 'POST':
        name = client.get_full_name() or client.username
        client.delete()
        messages.success(request, f'Cliente "{name}" eliminado.')
        return redirect('store:client_list')
    return render(request, 'store/manager/client_confirm_delete.html', {'client': client})


@staff_member_required
def client_generate_password(request, client_id):
    """Generate a new random password for the client. POST only. Returns JSON."""
    import random
    import string
    if request.method != 'POST':
        return JsonResponse({'error': 'Método no permitido'}, status=405)
    client = get_object_or_404(User, id=client_id, is_staff=False)
    chars = string.ascii_letters + string.digits
    chars = chars.replace('o', '').replace('O', '').replace('0', '').replace('l', '').replace('I', '')
    pwd = ''.join(random.choice(chars) for _ in range(12))
    client.set_password(pwd)
    client.save()
    return JsonResponse({'password': pwd})


def _staff_role_label(user: User) -> str:
    if user.is_superuser:
        return 'Administrador'
    if user.is_staff:
        return 'Vendedor'
    return 'Cliente'


@staff_member_required
def staff_user_list(request):
    """Listado de personal (vendedores / admins) + edición de nombre de empresa."""
    from .forms import CompanyNameForm

    settings_obj = SiteSettings.load()
    company_form = CompanyNameForm(initial={'company_legal_name': settings_obj.company_legal_name})

    if request.method == 'POST' and request.POST.get('action') == 'update_company':
        company_form = CompanyNameForm(request.POST)
        if company_form.is_valid():
            settings_obj.company_legal_name = company_form.cleaned_data['company_legal_name'].strip()
            settings_obj.save(update_fields=['company_legal_name', 'updated_at'])
            messages.success(request, 'Nombre de la empresa actualizado.')
            return redirect('store:staff_user_list')

    q = (request.GET.get('q') or '').strip()
    role = (request.GET.get('role') or '').strip()
    users = User.objects.filter(is_staff=True).select_related('profile').order_by('-is_superuser', 'first_name', 'username')
    if q:
        users = users.filter(
            Q(username__icontains=q)
            | Q(email__icontains=q)
            | Q(first_name__icontains=q)
            | Q(last_name__icontains=q)
        )
    if role == 'admin':
        users = users.filter(is_superuser=True)
    elif role == 'vendedor':
        users = users.filter(is_superuser=False)

    return render(request, 'store/manager/staff_user_list.html', {
        'users': users,
        'filter_q': q,
        'filter_role': role,
        'company_form': company_form,
        'settings_obj': settings_obj,
        'can_manage_admins': request.user.is_superuser,
    })


@staff_member_required
def staff_user_create(request):
    """Crear vendedor o administrador."""
    from .forms import StaffUserCreateForm

    allow_admin = request.user.is_superuser
    if request.method == 'POST':
        form = StaffUserCreateForm(request.POST, request.FILES, allow_admin_role=allow_admin)
        if form.is_valid():
            user = form.save()
            role = 'Administrador' if user.is_superuser else 'Vendedor'
            messages.success(request, f'{role} “{user.get_full_name() or user.username}” creado correctamente.')
            request.session['new_staff_password'] = form.cleaned_data.get('password1', '')
            return redirect('store:staff_user_edit', user_id=user.id)
    else:
        form = StaffUserCreateForm(allow_admin_role=allow_admin)

    return render(request, 'store/manager/staff_user_form.html', {
        'form': form,
        'title': 'Nuevo usuario del equipo',
        'is_create': True,
        'can_manage_admins': allow_admin,
    })


@staff_member_required
def staff_user_edit(request, user_id):
    """Editar datos, rol y foto de perfil de un usuario staff."""
    from .forms import StaffUserEditForm

    target = get_object_or_404(User.objects.select_related('profile'), id=user_id, is_staff=True)
    allow_admin = request.user.is_superuser

    # Un vendedor no puede editar administradores ni a sí mismo promoverse
    if target.is_superuser and not allow_admin:
        messages.error(request, 'No tienes permiso para editar administradores.')
        return redirect('store:staff_user_list')

    profile = getattr(target, 'profile', None)
    new_password = request.session.pop('new_staff_password', None)

    if request.method == 'POST':
        form = StaffUserEditForm(request.POST, request.FILES, allow_admin_role=allow_admin)
        if form.is_valid():
            # Evitar que un admin se quite a sí mismo el rol admin y se bloquee
            new_role = form.cleaned_data['role']
            if target.id == request.user.id and new_role != 'admin' and target.is_superuser:
                messages.error(request, 'No puedes quitarte el rol de administrador a ti mismo.')
                return redirect('store:staff_user_edit', user_id=target.id)

            target.email = form.cleaned_data['email']
            target.first_name = form.cleaned_data['first_name']
            target.last_name = form.cleaned_data['last_name'] or ''
            target.is_staff = True
            if allow_admin:
                target.is_superuser = (new_role == 'admin')
            # No permitir desactivar la propia cuenta
            if target.id == request.user.id:
                target.is_active = True
            else:
                target.is_active = bool(form.cleaned_data.get('is_active'))

            new_pwd = (form.cleaned_data.get('new_password') or '').strip()
            if new_pwd:
                target.set_password(new_pwd)

            target.save()

            if profile is None:
                from accounts.models import UserProfile
                profile = UserProfile.objects.create(user=target)
            profile.phone = form.cleaned_data.get('phone', '') or ''
            if form.cleaned_data.get('clear_avatar') and profile.avatar:
                profile.avatar.delete(save=False)
                profile.avatar = None
            avatar = form.cleaned_data.get('avatar')
            if avatar:
                profile.avatar = avatar
            profile.save()

            messages.success(request, f'Usuario “{target.get_full_name() or target.username}” actualizado.')
            return redirect('store:staff_user_list')
    else:
        phone = ''
        if profile and profile.phone:
            phone = profile.phone.replace('+57 ', '').replace('+57', '').strip()
        form = StaffUserEditForm(
            initial={
                'email': target.email,
                'first_name': target.first_name,
                'last_name': target.last_name,
                'phone': phone,
                'role': 'admin' if target.is_superuser else 'vendedor',
                'is_active': target.is_active,
            },
            allow_admin_role=allow_admin,
        )

    return render(request, 'store/manager/staff_user_form.html', {
        'form': form,
        'title': f'Editar · {target.get_full_name() or target.username}',
        'is_create': False,
        'staff_user': target,
        'profile': profile,
        'new_password': new_password,
        'role_label': _staff_role_label(target),
        'can_manage_admins': allow_admin,
    })


@staff_member_required
def staff_user_toggle_active(request, user_id):
    """Activar/desactivar usuario staff (POST)."""
    if request.method != 'POST':
        return redirect('store:staff_user_list')
    target = get_object_or_404(User, id=user_id, is_staff=True)
    if target.id == request.user.id:
        messages.error(request, 'No puedes desactivar tu propia cuenta.')
        return redirect('store:staff_user_list')
    if target.is_superuser and not request.user.is_superuser:
        messages.error(request, 'No tienes permiso para modificar administradores.')
        return redirect('store:staff_user_list')
    target.is_active = not target.is_active
    target.save(update_fields=['is_active'])
    estado = 'activado' if target.is_active else 'desactivado'
    messages.success(request, f'Usuario “{target.get_full_name() or target.username}” {estado}.')
    return redirect('store:staff_user_list')


# Inventory views (staff only)
def _inventory_sale_stats(qs):
    total = qs.count()
    available = qs.filter(available=True).count()
    low_stock = qs.filter(stock__lt=5, stock__gt=0).count()
    out_of_stock = qs.filter(stock=0).count()
    sale_value = Decimal('0.00')
    cost_value = Decimal('0.00')
    margins = []
    for p in qs.only('price', 'promotional_price', 'purchase_cost', 'stock'):
        stock = int(p.stock or 0)
        if stock <= 0:
            continue
        sell = Decimal(str(p.selling_price or 0))
        cost = Decimal(str(p.purchase_cost or 0))
        sale_value += sell * stock
        cost_value += cost * stock
        if cost > 0:
            margins.append(((sell - cost) / cost) * Decimal('100'))
    profit = sale_value - cost_value
    margin_pct = (profit / cost_value * Decimal('100')) if cost_value > 0 else Decimal('0.00')
    avg_margin = (sum(margins) / Decimal(len(margins))) if margins else Decimal('0.00')
    return {
        'total': total,
        'available': available,
        'low_stock': low_stock,
        'out_of_stock': out_of_stock,
        'sale_value': sale_value,
        'cost_value': cost_value,
        'profit': profit,
        'margin_pct': margin_pct,
        'avg_margin_pct': avg_margin,
    }


def _inventory_rental_stats(qs):
    total = qs.count()
    available = qs.filter(available=True).count()
    unavailable = qs.filter(available=False).count()
    units = qs.aggregate(s=Sum('stock'))['s'] or 0
    commercial_value = Decimal('0.00')
    cost_value = Decimal('0.00')
    margins = []
    for p in qs.only('rental_commercial_value', 'purchase_cost', 'stock'):
        stock = int(p.stock or 0)
        units_count = stock if stock > 0 else 1
        commercial = Decimal(str(p.rental_commercial_value or 0))
        cost = Decimal(str(p.purchase_cost or 0))
        commercial_value += commercial * units_count
        cost_value += cost * units_count
        if cost > 0 and commercial > 0:
            margins.append(((commercial - cost) / cost) * Decimal('100'))
    difference = commercial_value - cost_value
    margin_pct = (
        (difference / cost_value * Decimal('100')) if cost_value > 0 else Decimal('0.00')
    )
    avg_margin = (sum(margins) / Decimal(len(margins))) if margins else Decimal('0.00')
    return {
        'total': total,
        'available': available,
        'unavailable': unavailable,
        'units': units,
        'commercial_value': commercial_value,
        'cost_value': cost_value,
        'difference': difference,
        'margin_pct': margin_pct,
        'avg_margin_pct': avg_margin,
    }


@staff_member_required
def inventory_dashboard(request):
    """Inventario de productos de venta (equipos y paquetes viven aparte en Operación)."""
    _ensure_stock_deducted_for_committed_quotations()
    Product.objects.filter(product_type__in=('supply', 'disposable')).update(product_type='sale')

    sale_qs = Product.objects.exclude(product_type='rental')
    rental_qs = Product.objects.filter(product_type='rental')
    combos_qs = RentalCombo.objects.all()

    sale_stats = _inventory_sale_stats(sale_qs)
    rental_stats = _inventory_rental_stats(rental_qs)
    combo_stats = {
        'total': combos_qs.count(),
        'available': combos_qs.filter(available=True).count(),
        'for_events': combos_qs.filter(for_events=True).count(),
    }

    sale_products = list(
        sale_qs.select_related('category')
        .prefetch_related('variations')
        .order_by('category__name', 'name')
    )
    products_by_cat_id = {}
    uncategorized = []
    for product in sale_products:
        if product.category_id:
            products_by_cat_id.setdefault(product.category_id, []).append(product)
        else:
            uncategorized.append(product)

    def _split_products(items):
        active = [p for p in items if p.available]
        inactive = [p for p in items if not p.available]
        return active, inactive, items

    sale_by_category = []
    for cat in Category.objects.order_by('name'):
        items = products_by_cat_id.get(cat.id, [])
        active, inactive, all_items = _split_products(items)
        sale_by_category.append({
            'id': cat.id,
            'name': cat.name,
            'products': all_items,
            'active_products': active,
            'inactive_products': inactive,
        })
    if uncategorized:
        active, inactive, all_items = _split_products(uncategorized)
        sale_by_category.append({
            'id': None,
            'name': 'Sin categoría',
            'products': all_items,
            'active_products': active,
            'inactive_products': inactive,
        })

    return render(
        request,
        'store/inventory/dashboard.html',
        {
            'sale_stats': sale_stats,
            'rental_stats': rental_stats,
            'combo_stats': combo_stats,
            'sale_by_category': sale_by_category,
            'sale_products_count': len(sale_products),
            'inv_categories': Category.objects.order_by('name'),
            'variation_type_choices': ProductVariation.VARIATION_TYPE_CHOICES,
        },
    )


@staff_member_required
def inventory_equipment(request):
    """Equipos individuales de alquiler (piezas / stock)."""
    Product.objects.filter(product_type__in=('supply', 'disposable')).update(product_type='sale')
    rental_qs = Product.objects.filter(product_type='rental')
    rental_stats = _inventory_rental_stats(rental_qs)
    rental_page_obj = Paginator(
        rental_qs.select_related('category').prefetch_related('rental_prices').order_by('-created_at'),
        15,
    ).get_page(request.GET.get('rental_page'))
    return render(
        request,
        'store/inventory/equipment.html',
        {
            'rental_stats': rental_stats,
            'rental_page_obj': rental_page_obj,
        },
    )


@staff_member_required
def inventory_packages(request):
    """Compat: redirige a la agenda del Portafolio de eventos."""
    return redirect(event_portfolio_agenda_url())


@staff_member_required
def event_portfolio_agenda(request):
    """Agenda única: Portafolio de eventos (combo operativo)."""
    combo = get_event_portfolio_combo()
    if not combo:
        messages.error(
            request,
            'No hay un combo operativo configurado para el Portafolio de eventos.',
        )
        return redirect('store:inventory_dashboard')
    return redirect('store:inventory_combo_detail', combo_id=combo.id)


@staff_member_required
def inventory_list(request):
    """List all products for inventory management (cards por categoría)."""
    products = list(
        Product.objects.select_related('category')
        .prefetch_related('rental_prices', 'variations')
        .order_by('category__name', 'name')
    )
    products_by_cat_id = {}
    uncategorized = []
    for product in products:
        if product.category_id:
            products_by_cat_id.setdefault(product.category_id, []).append(product)
        else:
            uncategorized.append(product)

    def _split_products(items):
        active = [p for p in items if p.available]
        inactive = [p for p in items if not p.available]
        return active, inactive, items

    products_by_category = []
    for cat in Category.objects.order_by('name'):
        items = products_by_cat_id.get(cat.id, [])
        active, inactive, all_items = _split_products(items)
        products_by_category.append({
            'id': cat.id,
            'name': cat.name,
            'products': all_items,
            'active_products': active,
            'inactive_products': inactive,
        })
    if uncategorized:
        active, inactive, all_items = _split_products(uncategorized)
        products_by_category.append({
            'id': None,
            'name': 'Sin categoría',
            'products': all_items,
            'active_products': active,
            'inactive_products': inactive,
        })

    context = {
        'products_by_category': products_by_category,
        'products_count': len(products),
        'inv_categories': Category.objects.order_by('name'),
        'variation_type_choices': ProductVariation.VARIATION_TYPE_CHOICES,
    }
    return render(request, 'store/inventory/product_list.html', context)


@staff_member_required
def inventory_detail(request, product_id):
    """Product detail for inventory"""
    product = get_object_or_404(Product, id=product_id)
    images = product.images.all().order_by('-is_primary', 'created_at')
    variations = product.variations.all()
    technical_specs = product.technical_specs.all()
    attributes = product.attributes.all()
    
    context = {
        'product': product,
        'images': images,
        'variations': variations,
        'technical_specs': technical_specs,
        'attributes': attributes,
    }
    return render(request, 'store/inventory/product_detail.html', context)


@staff_member_required
def inventory_create(request):
    """Create a new product"""
    if request.method == 'POST':
        form = ProductForm(request.POST, request.FILES)
        if form.is_valid():
            product = form.save()
            _process_rental_prices(request, product)
            
            # Process new attributes
            new_attr_index = 0
            while True:
                new_key = request.POST.get(f'new_attribute_key_{new_attr_index}', '').strip()
                new_value = request.POST.get(f'new_attribute_value_{new_attr_index}', '').strip()
                new_order = request.POST.get(f'new_attribute_order_{new_attr_index}', '0')
                
                if not new_key or not new_value:
                    break
                
                try:
                    order = int(new_order)
                except (ValueError, TypeError):
                    order = 0
                
                ProductAttribute.objects.create(
                    product=product,
                    key=new_key,
                    value=new_value,
                    order=order
                )
                new_attr_index += 1
            
            messages.success(request, f'Producto {product.name} creado exitosamente')
            if product.product_type == 'rental':
                return redirect('store:inventory_equipment')
            return redirect('store:inventory_detail', product_id=product.id)
    else:
        initial = {}
        tipo = (request.GET.get('tipo') or '').strip().lower()
        if tipo in ('rental', 'alquiler', 'equipo'):
            initial['product_type'] = 'rental'
        form = ProductForm(initial=initial)
    
    context = {
        'form': form,
        'rental_period_choices': ProductRentalPrice.PERIOD_CHOICES,
    }
    return render(request, 'store/inventory/product_form.html', context)


RENTAL_PERIOD_ORDER = ('hourly', 'daily', 'weekly', 'monthly')


def _process_rental_prices(request, product):
    """Guardar tarifas de alquiler desde el formulario de inventario."""
    if product.product_type != 'rental':
        ProductRentalPrice.objects.filter(product=product).delete()
        return

    delete_ids = {int(x) for x in request.POST.getlist('delete_rental_price') if str(x).isdigit()}
    ProductRentalPrice.objects.filter(product=product, id__in=delete_ids).delete()

    for rental_price in ProductRentalPrice.objects.filter(product=product):
        price_key = f'rental_price_{rental_price.id}_price'
        if price_key not in request.POST:
            continue
        price_val = (request.POST.get(price_key) or '').strip()
        period_type = (request.POST.get(f'rental_price_{rental_price.id}_period') or rental_price.period_type).strip()
        if not price_val:
            rental_price.delete()
            continue
        try:
            rental_price.period_type = period_type
            rental_price.price = Decimal(price_val)
            rental_price.is_active = request.POST.get(f'rental_price_{rental_price.id}_active') == 'on'
            rental_price.order = int(request.POST.get(f'rental_price_{rental_price.id}_order', rental_price.order) or 0)
            rental_price.save()
        except (ValueError, TypeError):
            rental_price.delete()

    new_index = 0
    while True:
        period_type = (request.POST.get(f'new_rental_price_period_{new_index}') or '').strip()
        price_val = (request.POST.get(f'new_rental_price_price_{new_index}') or '').strip()
        if not period_type and not price_val:
            break
        if period_type and price_val:
            try:
                order = int(request.POST.get(f'new_rental_price_order_{new_index}', new_index) or new_index)
            except (ValueError, TypeError):
                order = new_index
            ProductRentalPrice.objects.update_or_create(
                product=product,
                period_type=period_type,
                defaults={
                    'price': Decimal(price_val),
                    'is_active': request.POST.get(f'new_rental_price_active_{new_index}') == 'on',
                    'order': order,
                },
            )
        new_index += 1

    product.sync_rental_catalog_price()


def _process_attributes(request, product):
    """Process attribute create/update/delete from POST data"""
    # Delete attributes marked for deletion
    for attr_id in request.POST.getlist('delete_attribute'):
        try:
            attr = ProductAttribute.objects.get(id=int(attr_id), product=product)
            attr.delete()
        except (ValueError, ProductAttribute.DoesNotExist):
            pass

    # Update existing attributes
    existing_attr_ids = set()
    for key in request.POST.keys():
        if key.startswith('attribute_') and key.endswith('_key'):
            attr_id = key.replace('attribute_', '').replace('_key', '')
            try:
                attr_id_int = int(attr_id)
                existing_attr_ids.add(attr_id_int)
                attr_key = request.POST.get(f'attribute_{attr_id}_key', '').strip()
                attr_value = request.POST.get(f'attribute_{attr_id}_value', '').strip()
                attr_order = request.POST.get(f'attribute_{attr_id}_order', '0')

                try:
                    attr = ProductAttribute.objects.get(id=attr_id_int, product=product)
                    if attr_key and attr_value:
                        attr.key = attr_key
                        attr.value = attr_value
                        try:
                            attr.order = int(attr_order)
                        except (ValueError, TypeError):
                            attr.order = 0
                        attr.save()
                    else:
                        attr.delete()
                except ProductAttribute.DoesNotExist:
                    pass
            except (ValueError, TypeError):
                pass

    # Create new attributes (use get_or_create to avoid unique_together violation)
    new_attr_index = 0
    created_ids = set()
    while True:
        new_key = request.POST.get(f'new_attribute_key_{new_attr_index}', '').strip()
        new_value = request.POST.get(f'new_attribute_value_{new_attr_index}', '').strip()
        new_order = request.POST.get(f'new_attribute_order_{new_attr_index}', '0')

        if not new_key or not new_value:
            break

        try:
            order = int(new_order)
        except (ValueError, TypeError):
            order = 0

        attr, created = ProductAttribute.objects.update_or_create(
            product=product,
            key=new_key,
            defaults={'value': new_value, 'order': order}
        )
        created_ids.add(attr.id)
        new_attr_index += 1

    # Delete attributes not in form (removed via JS) - but NOT newly created ones
    keep_ids = existing_attr_ids | created_ids
    for attr in ProductAttribute.objects.filter(product=product):
        if attr.id not in keep_ids:
            attr.delete()


@staff_member_required
def inventory_edit(request, product_id):
    """Edit a product - supports partial saves per section"""
    product = get_object_or_404(Product, id=product_id)
    save_section = request.POST.get('save_section') if request.method == 'POST' else None

    if request.method == 'POST':
        # Partial save: only process the requested section
        if save_section == 'basic':
            product.name = request.POST.get('name', product.name).strip()
            if request.POST.get('slug'):
                product.slug = request.POST.get('slug').strip()
            if request.POST.get('category'):
                product.category_id = request.POST.get('category')
            product.product_type = request.POST.get('product_type', product.product_type)
            product.description = request.POST.get('description', product.description)
            product.keywords = request.POST.get('keywords', product.keywords)
            if request.POST.get('accent_color_clear') == 'on':
                product.accent_color = ''
            else:
                color = (request.POST.get('accent_color') or '').strip()
                import re
                if color and re.fullmatch(r'#[0-9A-Fa-f]{6}', color):
                    product.accent_color = color.upper()
                elif not color:
                    product.accent_color = ''
            product.unit_price_enabled = request.POST.get('unit_price_enabled') == 'on'
            unit_qty_raw = (request.POST.get('unit_quantity') or '').strip()
            unit_measure = (request.POST.get('unit_measure') or 'l').strip()
            valid_measures = {c[0] for c in Product.UNIT_MEASURE_CHOICES}
            if unit_measure not in valid_measures:
                unit_measure = 'l'
            product.unit_measure = unit_measure
            if product.unit_price_enabled and unit_qty_raw:
                try:
                    qty = Decimal(unit_qty_raw)
                    if qty > 0:
                        product.unit_quantity = qty
                    else:
                        product.unit_quantity = None
                        product.unit_price_enabled = False
                except Exception:
                    product.unit_quantity = None
                    product.unit_price_enabled = False
            else:
                product.unit_quantity = None
            product.save(update_fields=[
                'name', 'slug', 'category_id', 'product_type', 'description', 'keywords',
                'accent_color', 'unit_price_enabled', 'unit_quantity', 'unit_measure',
            ])
            messages.success(request, 'Información básica guardada')
            return redirect('store:inventory_edit', product_id=product.id)

        elif save_section == 'image':
            if request.FILES.get('image'):
                product.image = request.FILES['image']
                product.save(update_fields=['image'])
                messages.success(request, 'Imagen principal guardada')
            else:
                messages.info(request, 'Selecciona una imagen para guardar')
            return redirect('store:inventory_edit', product_id=product.id)

        elif save_section == 'pricing':
            try:
                if product.product_type == 'rental':
                    _process_rental_prices(request, product)
                    product.stock = Decimal(str(request.POST.get('stock', product.stock) or 0).replace(',', '.'))
                    product.available = request.POST.get('available') == 'on'
                    product.rental_brand = (request.POST.get('rental_brand') or '').strip()
                    product.rental_model = (request.POST.get('rental_model') or '').strip()
                    product.rental_serial = (request.POST.get('rental_serial') or '').strip()
                    product.rental_condition = (request.POST.get('rental_condition') or '').strip() or 'Buen estado de funcionamiento'
                    product.rental_accessories = (request.POST.get('rental_accessories') or '').strip()
                    cv = (request.POST.get('rental_commercial_value') or '').strip()
                    dep = (request.POST.get('rental_deposit') or '').strip()
                    try:
                        product.rental_commercial_value = Decimal(cv) if cv else None
                    except Exception:
                        product.rental_commercial_value = None
                    try:
                        product.rental_deposit = Decimal(dep) if dep else None
                    except Exception:
                        product.rental_deposit = None
                    product.save(update_fields=[
                        'stock', 'available',
                        'rental_brand', 'rental_model', 'rental_serial', 'rental_condition',
                        'rental_accessories', 'rental_commercial_value', 'rental_deposit',
                    ])
                    messages.success(request, 'Tarifas de alquiler, datos de contrato y disponibilidad guardados')
                else:
                    product.purchase_cost = Decimal(str(request.POST.get('purchase_cost', product.purchase_cost) or 0))
                    product.price = Decimal(str(request.POST.get('price', product.price) or 0))
                    pr = request.POST.get('promotional_price')
                    product.promotional_price = Decimal(pr) if pr else None
                    product.stock = Decimal(str(request.POST.get('stock', product.stock) or 0).replace(',', '.'))
                    product.available = request.POST.get('available') == 'on'
                    product.save(update_fields=['purchase_cost', 'price', 'promotional_price', 'stock', 'available'])
                    ProductRentalPrice.objects.filter(product=product).delete()
                    messages.success(request, 'Precio y stock guardados')
            except (ValueError, TypeError) as e:
                messages.error(request, f'Error en precio/stock: {e}')
            return redirect('store:inventory_edit', product_id=product.id)

        elif save_section == 'attributes':
            _process_attributes(request, product)
            messages.success(request, 'Atributos guardados')
            return redirect('store:inventory_edit', product_id=product.id)

        elif save_section == 'related':
            related_ids = request.POST.getlist('related_products')
            product.related_products.set(Product.objects.filter(id__in=[int(x) for x in related_ids if x]))
            messages.success(request, 'Productos relacionados guardados')
            return redirect('store:inventory_edit', product_id=product.id)

        # Full save (no save_section)
        form = ProductForm(request.POST, request.FILES, instance=product)
        if form.is_valid():
            product = form.save()
            _process_rental_prices(request, product)
            _process_attributes(request, product)
            messages.success(request, f'Producto {product.name} actualizado')
            return redirect('store:inventory_detail', product_id=product.id)
    else:
        form = ProductForm(instance=product)

    # Productos que se pueden elegir como relacionados (todos menos el actual)
    products_for_related = Product.objects.exclude(id=product.id).order_by('name')

    context = {
        'form': form,
        'product': product,
        'products_for_related': products_for_related,
        'rental_period_choices': ProductRentalPrice.PERIOD_CHOICES,
    }
    return render(request, 'store/inventory/product_form.html', context)


def _detach_product_from_quotations(product):
    """Deja el nombre y el precio en las cotizaciones antes de borrar el producto."""
    items = list(product.quotation_items.select_related('product', 'rental_price'))
    for item in items:
        label = (item.display_name or product.name or 'Producto').strip()
        evidence = f'{label} (eliminado del inventario)'
        item.custom_name = evidence[:200]
        item.product = None
        item.rental_price = None
        item.save(update_fields=['custom_name', 'product', 'rental_price'])
    return len(items)


@staff_member_required
def inventory_delete(request, product_id):
    """Eliminar producto (POST; AJAX o redirect)."""
    from django.db.models.deletion import ProtectedError

    product = get_object_or_404(Product, id=product_id)
    if request.method != 'POST':
        return redirect('store:inventory_dashboard')

    product_name = product.name
    product_id_val = product.id
    category_id = product.category_id
    was_rental = product.product_type == 'rental'
    wants_json = (
        request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or 'application/json' in (request.headers.get('Accept') or '')
    )

    def _redirect_after():
        next_to = (request.POST.get('next') or '').strip().lower()
        if next_to in ('equipos', 'equipment') or was_rental:
            return redirect('store:inventory_equipment')
        if next_to in ('list', 'products'):
            return redirect('store:inventory_list')
        return redirect('store:inventory_dashboard')

    quote_n = product.quotation_items.count()
    try:
        from django.db import transaction
        with transaction.atomic():
            _detach_product_from_quotations(product)
            product.delete()
    except ProtectedError:
        error = (
            f'No se puede eliminar “{product_name}”: está en uso en otros registros. '
            f'Desactívalo en su lugar.'
        )
        if wants_json:
            return JsonResponse({'success': False, 'error': error}, status=400)
        messages.error(request, error)
        return _redirect_after()

    success_msg = f'Producto {product_name} eliminado exitosamente'
    if quote_n:
        success_msg = (
            f'Producto {product_name} eliminado del inventario. '
            f'Quedó registrado en {quote_n} cotización{"es" if quote_n != 1 else ""}.'
        )

    if wants_json:
        return JsonResponse({
            'success': True,
            'product_id': product_id_val,
            'product_name': product_name,
            'category_id': category_id,
            'message': success_msg,
            'quotation_count': quote_n,
        })

    messages.success(request, success_msg)
    return _redirect_after()


@staff_member_required
def inventory_duplicate(request, product_id):
    """Duplicate a product and redirect to edit the new one"""
    product = get_object_or_404(Product, id=product_id)
    base_name = f"{product.name} (Copia)"
    base_slug = slugify(base_name)
    slug = base_slug
    counter = 1
    while Product.objects.filter(slug=slug).exists():
        counter += 1
        slug = f"{base_slug}-{counter}"

    new_product = Product.objects.create(
        name=base_name,
        slug=slug,
        description=product.description,
        category=product.category,
        product_type=product.product_type,
        price=product.price,
        promotional_price=product.promotional_price,
        purchase_cost=product.purchase_cost,
        stock=0,
        available=False,
        image=product.image,
        keywords=product.keywords,
        accent_color=product.accent_color,
        unit_price_enabled=product.unit_price_enabled,
        unit_quantity=product.unit_quantity,
        unit_measure=product.unit_measure,
    )

    for attr in product.attributes.all():
        ProductAttribute.objects.create(
            product=new_product,
            key=attr.key,
            value=attr.value,
            order=attr.order,
        )
    for rental_price in product.rental_prices.all():
        ProductRentalPrice.objects.create(
            product=new_product,
            period_type=rental_price.period_type,
            price=rental_price.price,
            is_active=rental_price.is_active,
            order=rental_price.order,
        )
    for spec in product.technical_specs.all():
        ProductTechnicalSpec.objects.create(
            product=new_product,
            name=spec.name,
            description=spec.description,
            order=spec.order,
        )
    for img in product.images.all():
        ProductImage.objects.create(
            product=new_product,
            image=img.image,
            alt_text=img.alt_text,
            is_primary=img.is_primary,
        )
    for var in product.variations.all():
        new_sku = None
        src_sku = (var.sku or '').strip()
        if src_sku:
            suffix = '-copy'
            base = src_sku[: max(1, 50 - len(suffix))]
            candidate = f'{base}{suffix}'[:50]
            n = 2
            while ProductVariation.objects.filter(sku=candidate).exists():
                suffix = f'-copy{n}'
                base = src_sku[: max(1, 50 - len(suffix))]
                candidate = f'{base}{suffix}'[:50]
                n += 1
            new_sku = candidate
        new_var = ProductVariation.objects.create(
            product=new_product,
            variation_type=var.variation_type,
            name=var.name,
            value=var.value,
            description=var.description,
            price=var.price,
            price_modifier=var.price_modifier,
            stock=0,
            available=var.available,
            sku=new_sku,
            image=var.image,
        )
        for vimg in var.images.all():
            ProductVariationImage.objects.create(
                variation=new_var,
                image=vimg.image,
                alt_text=vimg.alt_text,
                is_primary=vimg.is_primary,
            )
    new_product.related_products.set(product.related_products.all())

    new_product = (
        Product.objects.select_related('category')
        .prefetch_related('variations', 'rental_prices')
        .get(pk=new_product.pk)
    )
    message = f'Producto duplicado como "{new_product.name}". Quedó inactivo en el inventario.'
    wants_json = (
        request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or 'application/json' in (request.headers.get('Accept') or '')
    )
    if wants_json:
        from django.template.loader import render_to_string

        show_type = (request.POST.get('show_type') or request.GET.get('show_type') or '') == '1'
        payload = {
            'success': True,
            'message': message,
            'product': _inventory_product_card_payload(new_product),
            'card_html': render_to_string(
                'store/inventory/_inv_prod_card.html',
                {'product': new_product, 'show_type': show_type},
                request=request,
            ),
        }
        if new_product.is_rental:
            payload['row_html'] = render_to_string(
                'store/inventory/_inv_equipment_row.html',
                {'product': new_product},
                request=request,
            )
        return JsonResponse(payload)

    messages.success(request, message)
    if new_product.is_rental:
        return redirect(f"{reverse('store:inventory_equipment')}?highlight={new_product.id}")
    return redirect(f"{reverse('store:inventory_list')}?highlight={new_product.id}")


@staff_member_required
def inventory_toggle_available(request, product_id):
    """Toggle product availability"""
    product = get_object_or_404(Product, id=product_id)
    product.available = not product.available
    product.save()
    
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return JsonResponse({
            'success': True,
            'available': product.available,
            'product_id': product.id,
            'product_name': product.name,
        })
    
    messages.success(request, f'Disponibilidad de {product.name} actualizada')
    page = request.GET.get('page')
    next_target = (request.GET.get('next') or '').strip()
    if next_target == 'equipos':
        url = reverse('store:inventory_equipment')
        rental_page = request.GET.get('rental_page')
        if rental_page and rental_page != '1':
            url += f'?rental_page={rental_page}'
        return redirect(url)
    if next_target == 'dashboard':
        url = reverse('store:inventory_dashboard')
        sale_page = request.GET.get('sale_page')
        if sale_page and sale_page != '1':
            url += f'?sale_page={sale_page}'
        return redirect(url)

    url = reverse('store:inventory_list')
    if page and page != '1':
        url += f'?page={page}'
    return redirect(url)


# Product images
@staff_member_required
def inventory_add_image(request, product_id):
    """Add image to product"""
    product = get_object_or_404(Product, id=product_id)
    
    if request.method == 'POST':
        form = ProductImageForm(request.POST, request.FILES)
        if form.is_valid():
            image = form.save(commit=False)
            image.product = product
            image.save()
            messages.success(request, 'Imagen agregada exitosamente')
            if request.POST.get('next') == 'edit':
                return redirect('store:inventory_edit', product_id=product.id)
            return redirect('store:inventory_detail', product_id=product.id)
    else:
        form = ProductImageForm()
    
    context = {
        'form': form,
        'product': product,
    }
    return render(request, 'store/inventory/add_image.html', context)


@staff_member_required
def inventory_delete_image(request, product_id, image_id):
    """Delete product image"""
    image = get_object_or_404(ProductImage, id=image_id, product_id=product_id)
    
    if request.method == 'POST':
        image.delete()
        messages.success(request, 'Imagen eliminada exitosamente')
        if request.POST.get('next') == 'edit':
            return redirect('store:inventory_edit', product_id=product_id)
        return redirect('store:inventory_detail', product_id=product_id)
    
    context = {
        'image': image,
        'product': image.product,
    }
    return render(request, 'store/inventory/delete_image.html', context)


# Product variations
@staff_member_required
def inventory_add_variation(request, product_id):
    """Add variation to product"""
    product = get_object_or_404(Product, id=product_id)
    
    if request.method == 'POST':
        form = ProductVariationForm(request.POST, request.FILES)
        if form.is_valid():
            variation = form.save(commit=False)
            variation.product = product
            variation.save()
            messages.success(request, 'Variación agregada exitosamente')
            return redirect('store:inventory_detail', product_id=product.id)
    else:
        form = ProductVariationForm()
    
    context = {
        'form': form,
        'product': product,
    }
    return render(request, 'store/inventory/add_variation.html', context)


@staff_member_required
def inventory_edit_variation(request, product_id, variation_id):
    """Edit product variation"""
    variation = get_object_or_404(ProductVariation, id=variation_id, product_id=product_id)
    
    if request.method == 'POST':
        form = ProductVariationForm(request.POST, request.FILES, instance=variation)
        if form.is_valid():
            form.save()
            messages.success(request, 'Variación actualizada exitosamente')
            return redirect('store:inventory_detail', product_id=product_id)
    else:
        form = ProductVariationForm(instance=variation)
    
    context = {
        'form': form,
        'variation': variation,
        'product': variation.product,
    }
    return render(request, 'store/inventory/edit_variation.html', context)


@staff_member_required
def inventory_delete_variation(request, product_id, variation_id):
    """Delete product variation"""
    variation = get_object_or_404(ProductVariation, id=variation_id, product_id=product_id)
    
    if request.method == 'POST':
        variation.delete()
        messages.success(request, 'Variación eliminada exitosamente')
        return redirect('store:inventory_detail', product_id=product_id)
    
    context = {
        'variation': variation,
        'product': variation.product,
    }
    return render(request, 'store/inventory/delete_variation.html', context)


# Variation images
@staff_member_required
def inventory_add_variation_image(request, product_id, variation_id):
    """Add image to variation"""
    variation = get_object_or_404(ProductVariation, id=variation_id, product_id=product_id)
    
    if request.method == 'POST':
        form = ProductVariationImageForm(request.POST, request.FILES)
        if form.is_valid():
            image = form.save(commit=False)
            image.variation = variation
            image.save()
            messages.success(request, 'Imagen agregada exitosamente')
            return redirect('store:inventory_detail', product_id=product_id)
    else:
        form = ProductVariationImageForm()
    
    context = {
        'form': form,
        'variation': variation,
        'product': variation.product,
    }
    return render(request, 'store/inventory/add_variation_image.html', context)


@staff_member_required
def inventory_delete_variation_image(request, product_id, variation_id, image_id):
    """Delete variation image"""
    image = get_object_or_404(ProductVariationImage, id=image_id, variation_id=variation_id)
    
    if request.method == 'POST':
        image.delete()
        messages.success(request, 'Imagen eliminada exitosamente')
        return redirect('store:inventory_detail', product_id=product_id)
    
    context = {
        'image': image,
        'variation': image.variation,
        'product': image.variation.product,
    }
    return render(request, 'store/inventory/delete_variation_image.html', context)


# Technical specs
@staff_member_required
def inventory_add_technical_spec(request, product_id):
    """Add technical spec to product"""
    product = get_object_or_404(Product, id=product_id)
    
    if request.method == 'POST':
        form = ProductTechnicalSpecForm(request.POST)
        if form.is_valid():
            spec = form.save(commit=False)
            spec.product = product
            spec.save()
            messages.success(request, 'Especificación técnica agregada exitosamente')
            return redirect('store:inventory_detail', product_id=product.id)
    else:
        form = ProductTechnicalSpecForm()
    
    context = {
        'form': form,
        'product': product,
    }
    return render(request, 'store/inventory/add_technical_spec.html', context)


@staff_member_required
def inventory_edit_technical_spec(request, product_id, spec_id):
    """Edit technical spec"""
    spec = get_object_or_404(ProductTechnicalSpec, id=spec_id, product_id=product_id)
    
    if request.method == 'POST':
        form = ProductTechnicalSpecForm(request.POST, instance=spec)
        if form.is_valid():
            form.save()
            messages.success(request, 'Especificación técnica actualizada exitosamente')
            return redirect('store:inventory_detail', product_id=product_id)
    else:
        form = ProductTechnicalSpecForm(instance=spec)
    
    context = {
        'form': form,
        'spec': spec,
        'product': spec.product,
    }
    return render(request, 'store/inventory/edit_technical_spec.html', context)


@staff_member_required
def inventory_delete_technical_spec(request, product_id, spec_id):
    """Delete technical spec"""
    spec = get_object_or_404(ProductTechnicalSpec, id=spec_id, product_id=product_id)
    
    if request.method == 'POST':
        spec.delete()
        messages.success(request, 'Especificación técnica eliminada exitosamente')
        return redirect('store:inventory_detail', product_id=product_id)
    
    context = {
        'spec': spec,
        'product': spec.product,
    }
    return render(request, 'store/inventory/delete_technical_spec.html', context)


# Product attributes
@staff_member_required
def inventory_add_attribute(request, product_id):
    """Add attribute to product"""
    product = get_object_or_404(Product, id=product_id)
    
    if request.method == 'POST':
        form = ProductAttributeForm(request.POST)
        if form.is_valid():
            attribute = form.save(commit=False)
            attribute.product = product
            attribute.save()
            messages.success(request, 'Atributo agregado exitosamente')
            return redirect('store:inventory_detail', product_id=product.id)
    else:
        form = ProductAttributeForm()
    
    context = {
        'form': form,
        'product': product,
    }
    return render(request, 'store/inventory/add_attribute.html', context)


@staff_member_required
def inventory_edit_attribute(request, product_id, attribute_id):
    """Edit product attribute"""
    attribute = get_object_or_404(ProductAttribute, id=attribute_id, product_id=product_id)
    
    if request.method == 'POST':
        form = ProductAttributeForm(request.POST, instance=attribute)
        if form.is_valid():
            form.save()
            messages.success(request, 'Atributo actualizado exitosamente')
            return redirect('store:inventory_detail', product_id=product_id)
    else:
        form = ProductAttributeForm(instance=attribute)
    
    context = {
        'form': form,
        'attribute': attribute,
        'product': attribute.product,
    }
    return render(request, 'store/inventory/edit_attribute.html', context)


@staff_member_required
def inventory_delete_attribute(request, product_id, attribute_id):
    """Delete product attribute"""
    attribute = get_object_or_404(ProductAttribute, id=attribute_id, product_id=product_id)
    
    if request.method == 'POST':
        attribute.delete()
        messages.success(request, 'Atributo eliminado exitosamente')
        return redirect('store:inventory_detail', product_id=product_id)
    
    context = {
        'attribute': attribute,
        'product': attribute.product,
    }
    return render(request, 'store/inventory/delete_attribute.html', context)


# Categories
@staff_member_required
def inventory_create_category(request):
    """Create a new category (AJAX modal)."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Método no permitido'}, status=405)

    form = CategoryForm(request.POST, request.FILES)
    if not form.is_valid():
        return JsonResponse({'success': False, 'errors': form.errors}, status=400)

    category = form.save(commit=False)
    base = slugify(category.name) or 'categoria'
    slug = base
    n = 2
    while Category.objects.filter(slug=slug).exists():
        slug = f'{base}-{n}'
        n += 1
    category.slug = slug
    category.save()
    return JsonResponse({
        'success': True,
        'category_id': category.id,
        'category_name': category.name,
    })


@staff_member_required
def inventory_delete_category(request, category_id):
    """Eliminar categoría (solo superusuario; confirmación por modal / AJAX)."""
    from django.db.models.deletion import ProtectedError

    wants_json = (
        request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or 'application/json' in (request.headers.get('Accept') or '')
    )
    if not request.user.is_superuser:
        if wants_json:
            return JsonResponse(
                {'success': False, 'error': 'Solo el super administrador puede eliminar categorías.'},
                status=403,
            )
        messages.error(request, 'Solo el super administrador puede eliminar categorías.')
        return redirect('store:inventory_dashboard')

    category = get_object_or_404(Category, id=category_id)
    if request.method != 'POST':
        return redirect('store:inventory_dashboard')

    category_name = category.name
    category_id_val = category.id
    products_count = category.products.count()

    def _redirect_after():
        next_to = (request.POST.get('next') or '').strip().lower()
        if next_to in ('list', 'products'):
            return redirect('store:inventory_list')
        return redirect('store:inventory_dashboard')

    try:
        category.delete()
    except ProtectedError:
        error = (
            f'No se puede eliminar “{category_name}”: uno o más productos están en cotizaciones '
            f'u otros registros. Desactiva esos productos o quítalos de las cotizaciones primero.'
        )
        if wants_json:
            return JsonResponse({'success': False, 'error': error}, status=400)
        messages.error(request, error)
        return _redirect_after()

    if wants_json:
        return JsonResponse({
            'success': True,
            'category_id': category_id_val,
            'category_name': category_name,
            'products_count': products_count,
        })

    if products_count:
        messages.success(
            request,
            f'Categoría “{category_name}” eliminada junto con {products_count} producto'
            f'{"s" if products_count != 1 else ""}.',
        )
    else:
        messages.success(request, f'Categoría “{category_name}” eliminada.')
    return _redirect_after()


@staff_member_required
def inventory_quick_create_product(request):
    """Crear producto de venta rápido desde modal (AJAX)."""
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Método no permitido'}, status=405)

    name = (request.POST.get('name') or '').strip()
    category_id = (request.POST.get('category') or '').strip()
    if not name:
        return JsonResponse({'success': False, 'error': 'El nombre es obligatorio.'}, status=400)
    if not category_id.isdigit():
        return JsonResponse({'success': False, 'error': 'Selecciona una categoría.'}, status=400)

    category = Category.objects.filter(id=int(category_id)).first()
    if not category:
        return JsonResponse({'success': False, 'error': 'Categoría no encontrada.'}, status=400)

    def _money(raw, default='0'):
        text = (raw or '').strip().replace(',', '.')
        if not text:
            text = default
        try:
            return Decimal(text)
        except Exception:
            return None

    purchase_cost = _money(request.POST.get('purchase_cost'), '0')
    price = _money(request.POST.get('price'), '')
    if purchase_cost is None:
        return JsonResponse({'success': False, 'error': 'Costo de compra inválido.'}, status=400)
    if price is None or price < Decimal('0.01'):
        return JsonResponse({'success': False, 'error': 'El precio de venta es obligatorio.'}, status=400)

    stock_raw = (request.POST.get('stock') or '0').strip()
    try:
        stock = max(0, int(stock_raw))
    except (TypeError, ValueError):
        return JsonResponse({'success': False, 'error': 'Stock inválido.'}, status=400)

    product = Product(
        name=name,
        description=name,
        category=category,
        product_type='sale',
        purchase_cost=purchase_cost,
        price=price,
        stock=stock,
        available=request.POST.get('available') == 'on',
    )
    image = request.FILES.get('image')
    if image:
        product.image = image
    try:
        product.save()
        _sync_product_variations_from_post(request, product)
    except Exception as exc:
        return JsonResponse({'success': False, 'error': str(exc)}, status=400)

    return JsonResponse({
        'success': True,
        'product_id': product.id,
        'product_name': product.name,
        'category_id': category.id,
        'category_name': category.name,
    })


def _inventory_variation_payload(variation, base_price=None):
    from store.templatetags.store_tags import pesos_colombianos

    if base_price is None:
        try:
            base_price = Decimal(str(variation.product.price or 0))
        except Exception:
            base_price = Decimal('0')
    own_price = variation.price
    if own_price is not None:
        final_price = Decimal(str(own_price))
    else:
        final_price = base_price + Decimal(str(variation.price_modifier or 0))
    return {
        'id': variation.id,
        'variation_type': variation.variation_type,
        'variation_type_display': variation.get_variation_type_display(),
        'name': variation.name or variation.get_variation_type_display(),
        'value': variation.value,
        'description': variation.description or '',
        'price': str(final_price),
        'price_display': pesos_colombianos(final_price),
        'stock': variation.stock,
        'available': variation.available,
        'sku': variation.sku or '',
    }


def _sync_product_variations_from_post(request, product):
    """Crea/actualiza/elimina variaciones enviadas desde el modal rápido."""
    keep_ids = set()
    index = 0
    type_map = dict(ProductVariation.VARIATION_TYPE_CHOICES)

    while index < 80:
        raw_id = (request.POST.get(f'var_id_{index}') or '').strip()
        value = (request.POST.get(f'var_value_{index}') or '').strip()
        var_type = (request.POST.get(f'var_type_{index}') or '').strip()
        if not raw_id and not value and not var_type:
            index += 1
            continue
        if not var_type:
            var_type = 'capacity'

        if var_type not in type_map:
            var_type = 'other'
        type_label = type_map.get(var_type, 'Variante')
        name = (request.POST.get(f'var_name_{index}') or '').strip() or type_label
        if not value:
            index += 1
            continue

        price_raw = (request.POST.get(f'var_price_{index}') or '').strip().replace(',', '.')
        own_price = None
        if price_raw:
            try:
                own_price = Decimal(price_raw)
                if own_price < 0:
                    own_price = Decimal('0')
            except Exception:
                own_price = None

        stock_raw = (request.POST.get(f'var_stock_{index}') or '0').strip()
        try:
            var_stock = max(0, int(stock_raw or 0))
        except (TypeError, ValueError):
            var_stock = 0

        available = request.POST.get(f'var_available_{index}') == 'on'
        sku = (request.POST.get(f'var_sku_{index}') or '').strip()

        variation = None
        if raw_id.isdigit():
            variation = ProductVariation.objects.filter(id=int(raw_id), product=product).first()
        if variation is None:
            variation = ProductVariation(product=product)

        variation.variation_type = var_type
        variation.name = name[:100]
        variation.value = value[:100]
        variation.description = (request.POST.get(f'var_description_{index}') or '').strip()
        variation.price = own_price
        if own_price is not None:
            try:
                base = Decimal(str(product.price or 0))
            except Exception:
                base = Decimal('0')
            variation.price_modifier = own_price - base
        else:
            variation.price_modifier = Decimal('0')
        variation.stock = var_stock
        variation.available = available
        if sku:
            variation.sku = sku[:50]
        elif not variation.sku:
            variation.sku = f'{product.id}-{var_type}-{slugify(value) or index}'[:50]
        try:
            variation.save()
        except Exception:
            index += 1
            continue
        keep_ids.add(variation.id)
        index += 1

    ProductVariation.objects.filter(product=product).exclude(id__in=keep_ids).delete()


def _inventory_product_card_payload(product):
    from store.templatetags.store_tags import pesos_colombianos

    if product.is_rental:
        tariff = product.rental_prices.filter(is_active=True).order_by('order', 'id').first()
        sale_display = pesos_colombianos(tariff.price) if tariff else 'Sin tarifas'
        cost_display = '—'
    elif product.has_discount:
        sale_display = pesos_colombianos(product.promotional_price)
        cost_display = pesos_colombianos(product.purchase_cost)
    else:
        sale_display = pesos_colombianos(product.price)
        cost_display = pesos_colombianos(product.purchase_cost)

    variations = [
        _inventory_variation_payload(v, Decimal(str(product.price or 0)))
        for v in product.variations.all()
    ]
    variation_labels = [f'{v["value"]}' for v in variations[:4]]
    if len(variations) > 4:
        variation_labels.append(f'+{len(variations) - 4}')

    return {
        'id': product.id,
        'name': product.name,
        'slug': product.slug or '',
        'accent_color': (product.accent_color or '').strip().upper(),
        'stock': product.stock,
        'available': product.available,
        'is_rental': product.is_rental,
        'product_type_display': product.get_product_type_display(),
        'category_id': product.category_id,
        'category_name': product.category.name if product.category_id else '',
        'purchase_cost': str(product.purchase_cost or '0'),
        'price': str(product.price or '0'),
        'purchase_cost_display': cost_display,
        'price_display': sale_display,
        'image_url': product.image.url if product.image else '',
        'public_url': reverse('store:product_detail', args=[product.slug]) if product.slug else '',
        'detail_url': reverse('store:inventory_detail', args=[product.id]),
        'edit_url': reverse('store:inventory_edit', args=[product.id]),
        'quick_edit_url': reverse('store:inventory_quick_edit_product', args=[product.id]),
        'delete_url': reverse('store:inventory_delete', args=[product.id]),
        'toggle_url': reverse('store:inventory_toggle_available', args=[product.id]),
        'duplicate_url': reverse('store:inventory_duplicate', args=[product.id]),
        'variations': variations,
        'variations_count': len(variations),
        'variations_label': ' · '.join(variation_labels),
    }


@staff_member_required
def inventory_variation_sources(request):
    """Lista productos con variantes, o devuelve las variantes de uno para copiarlas."""
    source_id = (request.GET.get('product_id') or '').strip()
    exclude_id = (request.GET.get('exclude') or '').strip()

    if source_id.isdigit():
        product = get_object_or_404(Product.objects.prefetch_related('variations'), id=int(source_id))
        variations = []
        for v in product.variations.all():
            payload = _inventory_variation_payload(v, Decimal(str(product.price or 0)))
            payload['id'] = ''
            payload['sku'] = ''
            variations.append(payload)
        return JsonResponse({
            'success': True,
            'product_id': product.id,
            'product_name': product.name,
            'variations': variations,
        })

    qs = Product.objects.annotate(vcount=Count('variations')).filter(vcount__gt=0).order_by('name')
    if exclude_id.isdigit():
        qs = qs.exclude(id=int(exclude_id))

    products = [
        {'id': p.id, 'name': p.name, 'count': p.vcount}
        for p in qs[:200]
    ]
    return JsonResponse({'success': True, 'products': products})


@staff_member_required
def inventory_quick_edit_product(request, product_id):
    """Editar producto rápido desde modal (AJAX GET/POST)."""
    product = get_object_or_404(
        Product.objects.select_related('category').prefetch_related('rental_prices', 'variations'),
        id=product_id,
    )

    if request.method == 'GET':
        return JsonResponse({
            'success': True,
            'product': _inventory_product_card_payload(product),
        })

    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Método no permitido'}, status=405)

    name = (request.POST.get('name') or '').strip()
    if not name:
        return JsonResponse({'success': False, 'error': 'El nombre es obligatorio.'}, status=400)

    slug_raw = (request.POST.get('slug') or '').strip()
    new_slug = slugify(slug_raw) if slug_raw else slugify(name)
    if not new_slug:
        return JsonResponse({'success': False, 'error': 'La URL (slug) no es válida.'}, status=400)
    if Product.objects.filter(slug=new_slug).exclude(pk=product.pk).exists():
        return JsonResponse(
            {'success': False, 'error': f'Ya existe otro producto con la URL “{new_slug}”.'},
            status=400,
        )

    category_id = (request.POST.get('category') or '').strip()
    if category_id.isdigit():
        category = Category.objects.filter(id=int(category_id)).first()
        if not category:
            return JsonResponse({'success': False, 'error': 'Categoría no encontrada.'}, status=400)
        product.category = category

    def _money(raw, default='0'):
        text = (raw or '').strip().replace(',', '.')
        if not text:
            text = default
        try:
            return Decimal(text)
        except Exception:
            return None

    stock_raw = (request.POST.get('stock') or '0').strip()
    try:
        stock = Decimal(stock_raw.replace(',', '.'))
        if stock < 0:
            stock = Decimal('0')
    except Exception:
        return JsonResponse({'success': False, 'error': 'Stock inválido.'}, status=400)

    product.name = name
    product.slug = new_slug
    product.stock = stock
    product.available = request.POST.get('available') == 'on'

    if request.POST.get('accent_color_clear') == 'on':
        product.accent_color = ''
    else:
        color = (request.POST.get('accent_color') or '').strip()
        if color and re.fullmatch(r'#[0-9A-Fa-f]{6}', color):
            product.accent_color = color.upper()
        elif not color:
            product.accent_color = ''

    if not product.is_rental:
        purchase_cost = _money(request.POST.get('purchase_cost'), '0')
        price = _money(request.POST.get('price'), '')
        if purchase_cost is None:
            return JsonResponse({'success': False, 'error': 'Costo de compra inválido.'}, status=400)
        if price is None or price < Decimal('0.01'):
            return JsonResponse({'success': False, 'error': 'El precio de venta es obligatorio.'}, status=400)
        product.purchase_cost = purchase_cost
        product.price = price

    image = request.FILES.get('image')
    if image:
        product.image = image

    try:
        product.save()
        _sync_product_variations_from_post(request, product)
    except Exception as exc:
        return JsonResponse({'success': False, 'error': str(exc)}, status=400)

    product = Product.objects.select_related('category').prefetch_related('rental_prices', 'variations').get(id=product.id)
    return JsonResponse({
        'success': True,
        'product': _inventory_product_card_payload(product),
    })


def _unique_combo_slug(name: str, exclude_id=None) -> str:
    base = (slugify(name) or 'combo')[:180]
    slug = base
    n = 2
    qs = RentalCombo.objects.all()
    if exclude_id:
        qs = qs.exclude(pk=exclude_id)
    while qs.filter(slug=slug).exists():
        suffix = f'-{n}'
        slug = f'{base[:200 - len(suffix)]}{suffix}'
        n += 1
    return slug


def _default_unit_cost_for_product(product, rental_price_id=None) -> Decimal:
    """Costo de compra del producto (NO el precio de venta ni la tarifa)."""
    try:
        return Decimal(str(getattr(product, 'purchase_cost', 0) or 0))
    except Exception:
        return Decimal('0.00')


def _default_unit_cost_for_category(category) -> Decimal:
    """Costo sugerido de una categoría: promedio de costos de compra de sus productos."""
    products = Product.objects.filter(category=category).only('purchase_cost')
    costs = []
    for p in products:
        try:
            c = Decimal(str(p.purchase_cost or 0))
        except Exception:
            c = Decimal('0.00')
        if c > 0:
            costs.append(c)
    if not costs:
        return Decimal('0.00')
    return (sum(costs) / Decimal(len(costs))).quantize(Decimal('0.01'))


def _parse_combo_items_from_post(request) -> list:
    """Lee filas item_type_N / item_*_N del POST y devuelve dicts listos para crear."""
    items = []
    indices = set()
    for key in request.POST:
        if key.startswith('item_type_'):
            try:
                indices.add(int(key.split('_')[-1]))
            except (TypeError, ValueError):
                pass
    for idx in sorted(indices):
        item_type = (request.POST.get(f'item_type_{idx}') or '').strip()
        qty_raw = (request.POST.get(f'item_qty_{idx}') or '1').strip()
        cost_raw = (request.POST.get(f'item_cost_{idx}') or '0').strip().replace(',', '.')
        notes = (request.POST.get(f'item_notes_{idx}') or '').strip()
        is_modifiable = request.POST.get(f'item_modifiable_{idx}') == 'on'
        try:
            quantity = max(1, int(qty_raw))
        except (TypeError, ValueError):
            quantity = 1
        try:
            unit_cost = Decimal(cost_raw)
            if unit_cost < 0:
                unit_cost = Decimal('0.00')
        except Exception:
            unit_cost = Decimal('0.00')

        if item_type == 'inventory':
            product_id = (request.POST.get(f'item_product_{idx}') or '').strip()
            if not product_id:
                continue
            product = Product.objects.filter(id=product_id).first()
            if not product:
                continue
            items.append({
                'product': product,
                'category': None,
                'rental_price': None,
                'custom_name': '',
                'quantity': quantity,
                'unit_cost': unit_cost,
                'is_modifiable': is_modifiable,
                'notes': notes,
            })
        elif item_type == 'category':
            category_id = (request.POST.get(f'item_category_{idx}') or '').strip()
            if not category_id:
                continue
            category = Category.objects.filter(id=category_id).first()
            if not category:
                continue
            items.append({
                'product': None,
                'category': category,
                'rental_price': None,
                'custom_name': '',
                'quantity': quantity,
                'unit_cost': unit_cost,
                'is_modifiable': is_modifiable,
                'notes': notes,
            })
        else:
            custom_name = (request.POST.get(f'item_custom_name_{idx}') or '').strip()
            if not custom_name:
                continue
            items.append({
                'product': None,
                'category': None,
                'rental_price': None,
                'custom_name': custom_name,
                'quantity': quantity,
                'unit_cost': unit_cost,
                'is_modifiable': is_modifiable,
                'notes': notes,
            })
    return items


def _save_combo_from_request(request, combo=None):
    """Crea o actualiza un RentalCombo + sus items a partir del POST."""
    name = (request.POST.get('name') or '').strip()
    if not name:
        raise ValidationError('El nombre del combo es obligatorio.')

    description = (request.POST.get('description') or '').strip()
    notes = (request.POST.get('notes') or '').strip()
    period_type = (request.POST.get('period_type') or 'event').strip()
    if period_type not in dict(RentalCombo.PERIOD_CHOICES):
        period_type = 'event'
    for_events = request.POST.get('for_events') == 'on'
    available = request.POST.get('available') == 'on'

    package_raw = (request.POST.get('package_price') or '').strip().replace(',', '.')
    package_price = None
    if package_raw:
        try:
            package_price = Decimal(package_raw)
            if package_price < 0:
                package_price = Decimal('0.00')
        except Exception:
            package_price = None

    items_data = _parse_combo_items_from_post(request)
    if not items_data:
        raise ValidationError('Agrega al menos un elemento al combo (producto, categoría o extra).')

    creating = combo is None
    if creating:
        combo = RentalCombo(slug=_unique_combo_slug(name))
    else:
        if combo.name != name:
            combo.slug = _unique_combo_slug(name, exclude_id=combo.id)

    combo.name = name
    combo.description = description
    combo.notes = notes
    combo.period_type = period_type
    combo.for_events = for_events
    combo.available = available
    combo.package_price = package_price

    if request.FILES.get('image'):
        combo.image = request.FILES['image']
    elif request.POST.get('clear_image') == '1':
        combo.image = None

    combo.save()

    combo.items.all().delete()
    for order, data in enumerate(items_data):
        RentalComboItem.objects.create(
            combo=combo,
            product=data['product'],
            category=data.get('category'),
            rental_price=data.get('rental_price'),
            custom_name=data['custom_name'],
            quantity=data['quantity'],
            unit_cost=data['unit_cost'],
            is_modifiable=bool(data.get('is_modifiable')),
            notes=data['notes'],
            order=order,
        )
    return combo


def _combo_form_context(combo=None):
    inventory_products = (
        Product.objects.filter(available=True)
        .select_related('category')
        .order_by('product_type', 'name')
    )
    products_payload = []
    for p in inventory_products:
        products_payload.append({
            'id': p.id,
            'name': p.name,
            'type': p.product_type,
            'type_label': p.get_product_type_display(),
            'category_id': p.category_id,
            'default_cost': float(_default_unit_cost_for_product(p)),
        })

    categories_payload = []
    for cat in Category.objects.order_by('name'):
        count = Product.objects.filter(category=cat, available=True).count()
        categories_payload.append({
            'id': cat.id,
            'name': cat.name,
            'product_count': count,
            'default_cost': float(_default_unit_cost_for_category(cat)),
        })

    existing_items = []
    if combo:
        for item in combo.items.select_related('product', 'category', 'rental_price').all():
            if item.category_id and not item.product_id:
                item_type = 'category'
            elif item.product_id:
                item_type = 'inventory'
            else:
                item_type = 'custom'
            existing_items.append({
                'type': item_type,
                'product_id': item.product_id or '',
                'category_id': item.category_id or '',
                'custom_name': item.custom_name or '',
                'quantity': item.quantity,
                'unit_cost': float(item.unit_cost),
                'is_modifiable': bool(item.is_modifiable),
                'notes': item.notes or '',
            })

    return {
        'combo': combo,
        'period_choices': RentalCombo.PERIOD_CHOICES,
        'inventory_products_json': json.dumps(products_payload, ensure_ascii=False),
        'categories_json': json.dumps(categories_payload, ensure_ascii=False),
        'existing_items_json': json.dumps(existing_items, ensure_ascii=False),
        'is_edit': combo is not None,
    }


@staff_member_required
def inventory_combo_create(request):
    """Crear combo de alquiler (eventos) con elementos de inventario y extras."""
    if request.method == 'POST':
        try:
            combo = _save_combo_from_request(request)
            messages.success(request, f'Combo «{combo.name}» creado correctamente.')
            return redirect('store:inventory_combo_detail', combo_id=combo.id)
        except ValidationError as e:
            messages.error(request, str(getattr(e, 'message', e)))
        except Exception:
            logger.exception('Error creando combo de alquiler')
            messages.error(request, 'No se pudo guardar el combo. Revisa los datos.')

    return render(request, 'store/inventory/combo_form.html', _combo_form_context())


@staff_member_required
def inventory_combo_edit(request, combo_id):
    combo = get_object_or_404(RentalCombo, id=combo_id)
    if request.method == 'POST':
        try:
            combo = _save_combo_from_request(request, combo=combo)
            messages.success(request, f'Combo «{combo.name}» actualizado.')
            return redirect('store:inventory_combo_detail', combo_id=combo.id)
        except ValidationError as e:
            messages.error(request, str(getattr(e, 'message', e)))
        except Exception:
            logger.exception('Error editando combo de alquiler')
            messages.error(request, 'No se pudo guardar el combo. Revisa los datos.')

    return render(request, 'store/inventory/combo_form.html', _combo_form_context(combo))


def _parse_cal_year_month(cal_raw, today):
    """Parsea ?cal=YYYY-MM; fallback al mes actual."""
    cal_year, cal_month = today.year, today.month
    if cal_raw:
        try:
            parts = cal_raw.split('-')
            cal_year, cal_month = int(parts[0]), int(parts[1])
            if not (1 <= cal_month <= 12):
                raise ValueError
        except (ValueError, IndexError, TypeError):
            cal_year, cal_month = today.year, today.month
    return cal_year, cal_month


# Paleta estable para colorear eventos por departamento (contraste sobre texto blanco)
_COMBO_DEPT_COLORS = (
    '#047857', '#0369a1', '#7c3aed', '#c2410c', '#be185d',
    '#0f766e', '#1d4ed8', '#a21caf', '#b45309', '#9f1239',
    '#15803d', '#075985', '#6d28d9', '#ea580c', '#db2777',
    '#115e59', '#1e40af', '#86198f', '#92400e', '#881337',
    '#166534', '#0c4a6e', '#5b21b6', '#9a3412', '#9d174d',
    '#14532d', '#082f49', '#4c1d95', '#7c2d12', '#831843',
    '#3f6212', '#155e75', '#701a75',
)


# Ciudades frecuentes → departamento (corrige snapshots viejos / defaults erróneos)
_COMBO_CITY_TO_DEPT = {
    'barranquilla': 'Atlántico',
    'soledad': 'Atlántico',
    'malambo': 'Atlántico',
    'puerto colombia': 'Atlántico',
    'galapa': 'Atlántico',
    'sabanalarga': 'Atlántico',
    'cartagena': 'Bolívar',
    'turbaco': 'Bolívar',
    'arjona': 'Bolívar',
    'magangue': 'Bolívar',
    'magangué': 'Bolívar',
}


def _combo_dept_from_city(city: str) -> str:
    key = (city or '').strip().casefold()
    if not key:
        return ''
    if key in _COMBO_CITY_TO_DEPT:
        return _COMBO_CITY_TO_DEPT[key]
    for city_name, dept in _COMBO_CITY_TO_DEPT.items():
        if city_name in key or key in city_name:
            return dept
    return ''


def _combo_booking_departamento(booking) -> str:
    """
    Departamento del evento para color/agenda.
    Prioriza la cotización (fuente de verdad) sobre el snapshot del booking,
    que a veces quedó en Bolívar por default aunque la COT esté en Barranquilla.
    """
    quote = getattr(booking, 'quotation', None)
    quote_dept = ''
    quote_city = ''
    if quote is not None:
        quote_dept = (getattr(quote, 'client_departamento', None) or '').strip()
        if not quote_dept:
            try:
                quote_dept = (quote.display_client_departamento or '').strip()
            except Exception:
                quote_dept = ''
        quote_city = (getattr(quote, 'client_city', None) or '').strip()
        if not quote_city:
            try:
                quote_city = (quote.display_client_city or '').strip()
            except Exception:
                quote_city = ''
        if quote_dept:
            return quote_dept
        inferred = _combo_dept_from_city(quote_city)
        if inferred:
            return inferred

    book_dept = (getattr(booking, 'client_departamento', None) or '').strip()
    book_city = (getattr(booking, 'client_city', None) or '').strip()
    inferred_book = _combo_dept_from_city(book_city)
    # Si el booking dice Bolívar pero la ciudad es Barranquilla (u otra del mapa), corregir
    if inferred_book and book_dept and inferred_book != book_dept:
        return inferred_book
    if book_dept:
        return book_dept
    if inferred_book:
        return inferred_book
    return ''


def _combo_dept_color(departamento: str) -> str:
    """Color hex estable según departamento."""
    key = (departamento or '').strip()
    if not key:
        return '#64748b'
    try:
        from accounts.forms import DEPARTAMENTOS_COLOMBIA
        names = [d[0] for d in DEPARTAMENTOS_COLOMBIA if d[0]]
        idx = names.index(key) if key in names else (
            sum(ord(c) for c in key.casefold()) % len(_COMBO_DEPT_COLORS)
        )
    except Exception:
        idx = sum(ord(c) for c in key.casefold()) % len(_COMBO_DEPT_COLORS)
    return _COMBO_DEPT_COLORS[idx % len(_COMBO_DEPT_COLORS)]


def _combo_annotate_booking_dept(booking):
    """Adjunta dept + color en el booking para plantillas del calendario."""
    dept = _combo_booking_departamento(booking)
    booking.dept_name = dept or 'Sin departamento'
    booking.dept_color = _combo_dept_color(dept)
    return booking


def _mark_unconfirmed(booking):
    """Marca eventos sin abono y los que todavía tienen saldo por cobrar."""
    snap = _combo_booking_payment_snapshot(booking)
    booking.needs_confirm = snap['amount_paid'] <= 0
    booking.has_balance = snap['remaining_balance'] > 0
    booking.remaining_balance = snap['remaining_balance']
    return booking


def _machine_tank_count(name) -> int:
    """'Maquina Granizadora de 3 Tanques' → 3."""
    match = re.search(r'(\d+)\s*tanques?', (name or ''), re.IGNORECASE)
    if not match:
        return 0
    try:
        return max(0, int(match.group(1)))
    except (TypeError, ValueError):
        return 0


def _machine_short_name(name):
    """'Maquina Granizadora de 3 Tanques' → '3 tanques'."""
    text = (name or '').strip()
    count = _machine_tank_count(text)
    if count:
        return '1 tanque' if count == 1 else f'{count} tanques'
    return text[:32] or 'Máquina'


def _portfolio_base_flavor_products():
    """Bases de granizado (sabores) disponibles para cotizar/agendar."""
    return list(
        Product.objects.filter(available=True, category__name__icontains='base de granizado')
        .select_related('category')
        .order_by('category__name', 'name')
    )


_PORTFOLIO_EVENT_FLAVOR_ROWS = (
    {
        'key': 'pulpa',
        'name': 'Pulpa natural',
        'note': '',
    },
    {
        'key': 'sin_pulpa',
        'name': 'Sin pulpa',
        'note': '',
    },
    {
        'key': 'cremoso_sin_alcohol',
        'name': 'Cremosos sin alcohol',
        'note': 'Costo adicional de $7.000 x litro',
    },
    {
        'key': 'cremoso_con_alcohol',
        'name': 'Cremosos con alcohol',
        'note': 'Costo adicional de $5.000 x litro',
    },
    {
        'key': 'con_alcohol',
        'name': 'Con alcohol',
        'note': 'Costo adicional de $3.000 x litro',
    },
)


def _portfolio_event_flavor_products():
    """Sabores para eventos en portafolio (bases de granizado disponibles)."""
    return list(
        Product.objects.filter(available=True)
        .filter(
            Q(category__name__icontains='pulpa natural')
            | Q(category__name__icontains='sin alcohol')
            | Q(category__name__icontains='cremoso')
            | Q(category__name__icontains='con alcohol')
        )
        .select_related('category')
        .order_by('category__name', 'name')
    )


def _portfolio_event_flavor_group_key(category_name: str) -> str:
    cat = (category_name or '').casefold()
    if 'pulpa' in cat:
        return 'pulpa'
    if 'cremoso' in cat and 'sin alcohol' in cat:
        return 'cremoso_sin_alcohol'
    if 'cremoso' in cat and 'alcohol' in cat:
        return 'cremoso_con_alcohol'
    if 'sin alcohol' in cat:
        return 'sin_pulpa'
    if 'alcohol' in cat:
        return 'con_alcohol'
    return 'otro'


def _flavor_color_sort_key(hex_color):
    """Orden visual por tono: rojos, amarillos, verdes, azules; grises al final."""
    raw = (hex_color or '').strip().lstrip('#')
    if len(raw) == 3:
        raw = ''.join(ch * 2 for ch in raw)
    try:
        red = int(raw[0:2], 16) / 255
        green = int(raw[2:4], 16) / 255
        blue = int(raw[4:6], 16) / 255
    except (TypeError, ValueError, IndexError):
        return (1, 0, 0, 0)
    hue, sat, val = colorsys.rgb_to_hsv(red, green, blue)
    if sat < 0.18:
        return (1, val, 0, 0)
    if hue >= 0.94:
        hue -= 1
    return (0, hue, -sat, -val)


def _portfolio_event_flavor_item(product):
    cat = (product.category.name if product.category_id else '') or ''
    group_key = _portfolio_event_flavor_group_key(cat)
    group_meta = next(
        (row for row in _PORTFOLIO_EVENT_FLAVOR_ROWS if row['key'] == group_key),
        None,
    )
    group = group_meta['name'] if group_meta else (cat or 'Sabor')
    image_url = ''
    try:
        if product.image:
            image_url = product.image.url
    except Exception:
        image_url = ''
    return {
        'id': product.id,
        'name': product.name,
        'group': group,
        'group_key': group_key,
        'image_url': image_url,
        'accent_color': (getattr(product, 'accent_color', None) or '').strip() or '#0F6FFF',
    }


def _portfolio_event_flavor_payload(products=None):
    """Lista plana de sabores (compat)."""
    return [
        _portfolio_event_flavor_item(p)
        for p in (products if products is not None else _portfolio_event_flavor_products())
    ]


def _portfolio_event_flavor_rows(products=None):
    """Líneas fijas de sabores para el portafolio (pulpa, sin pulpa, cremosos, alcohol)."""
    buckets = {
        row['key']: {
            'key': row['key'],
            'name': row['name'],
            'note': row['note'],
            'products': [],
        }
        for row in _PORTFOLIO_EVENT_FLAVOR_ROWS
    }
    for product in products if products is not None else _portfolio_event_flavor_products():
        item = _portfolio_event_flavor_item(product)
        key = item['group_key']
        if key in buckets:
            buckets[key]['products'].append(item)
    for bucket in buckets.values():
        bucket['products'].sort(
            key=lambda item: (_flavor_color_sort_key(item.get('accent_color')), (item.get('name') or '').casefold())
        )
    return [buckets[row['key']] for row in _PORTFOLIO_EVENT_FLAVOR_ROWS]


def _portfolio_base_flavor_groups():
    groups = []
    current = None
    bucket = None
    for product in _portfolio_base_flavor_products():
        name = product.category.name if product.category_id else 'Sabores'
        if name != current:
            bucket = {'name': name, 'products': []}
            groups.append(bucket)
            current = name
        image_url = ''
        try:
            if product.image:
                image_url = product.image.url
        except Exception:
            image_url = ''
        bucket['products'].append({
            'id': product.id,
            'name': product.name,
            'image_url': image_url,
        })
    return groups


def _sync_quotation_flavor_notes(quote: Quotation, flavor_names: list) -> None:
    """Escribe/actualiza la línea de sabores en notas de la cotización."""
    names = [str(n).strip() for n in (flavor_names or []) if str(n).strip()]
    if not names:
        return
    new_line = 'Sabores granizado: ' + ', '.join(names)
    notes_q = quote.notes or ''
    if re.search(r'^Sabores granizado:.*$', notes_q, flags=re.MULTILINE):
        notes_q = re.sub(
            r'^Sabores granizado:.*$', new_line, notes_q, count=1, flags=re.MULTILINE,
        )
    else:
        notes_q = (notes_q.rstrip() + '\n' + new_line).strip() if notes_q.strip() else new_line
    quote.notes = notes_q
    quote.save(update_fields=['notes', 'updated_at'])


def _granizado_machine_options():
    return list(
        Product.objects.filter(available=True)
        .filter(Q(category__name__icontains='granizadora') | Q(name__icontains='granizadora'))
        .order_by('name')
    )


def _combo_default_machines(combo):
    """Máquinas fijas del paquete, antes de personalizar el evento."""
    lines = []
    for item in combo.items.select_related('product').all():
        product = item.product if item.product_id else None
        if product is None:
            continue
        name = product.name or ''
        folded = name.casefold()
        if 'graniz' not in folded and 'tanque' not in folded:
            continue
        lines.append({
            'product_id': product.id,
            'name': name,
            'quantity': item.quantity or 1,
            'label': _machine_short_name(name),
        })
    return lines


def _booking_machine_lines(booking, defaults):
    """Máquinas guardadas en el evento, o las del combo multiplicadas por cuántos combos lleva."""
    saved = list(booking.machines.all()) if booking.pk else []
    if saved:
        return [
            {
                'product_id': row.product_id,
                'name': row.name,
                'quantity': row.quantity or 1,
                'label': _machine_short_name(row.name),
            }
            for row in saved
        ]
    multiplier = 1
    quote = booking.quotation if booking.quotation_id else None
    if quote is not None:
        for item in quote.items.all():
            if (item.custom_name or '').lower().startswith('combo'):
                multiplier = max(int(item.quantity or 1), 1)
                break
    return [
        {
            'product_id': line['product_id'],
            'name': line['name'],
            'quantity': line['quantity'] * multiplier,
            'label': line['label'],
        }
        for line in defaults
    ]


def _attach_booking_machines(booking, defaults):
    booking.machine_lines = _booking_machine_lines(booking, defaults)
    return booking


def _combo_calendar_payload(combo, bookings_qs, cal_year, cal_month, today, machine_defaults=None):
    """Construye datos del calendario mensual del combo."""
    from calendar import monthrange
    from datetime import date as _date

    def _group_rows(bookings, *, only_visible=None):
        """
        only_visible:
          None = todos
          True = hoy/futuro o pasados con saldo
          False = solo pasados ya cobrados (realizados)
        """
        by_date = {}
        for b in bookings:
            snap = _combo_booking_payment_snapshot(b)
            event_over = (b.last_event_date or b.event_date) < today
            has_debt = snap['remaining_balance'] > 0
            is_active = (not event_over) or has_debt
            if only_visible is True and not is_active:
                continue
            if only_visible is False and is_active:
                continue
            for day in b.iter_event_dates(month_start, month_end):
                by_date.setdefault(day, []).append({
                    'booking': _BookingOnDay(b, day),
                    'snap': snap,
                    'is_past': day < today,
                    'has_debt': has_debt,
                })
        rows = []
        for d in sorted(by_date.keys()):
            day_items = by_date[d]
            day_total = Decimal('0.00')
            day_paid = Decimal('0.00')
            day_remaining = Decimal('0.00')
            bookings_out = []
            for item in day_items:
                day_total += item['snap']['grand_total']
                day_paid += item['snap']['amount_paid']
                day_remaining += item['snap']['remaining_balance']
                b = item['booking']
                bookings_out.append({
                    'booking': b,
                    'pay_total': item['snap']['grand_total'],
                    'pay_paid': item['snap']['amount_paid'],
                    'pay_remaining': item['snap']['remaining_balance'],
                    'is_past': item['is_past'],
                    'has_debt': item['has_debt'],
                })
            rows.append({
                'date': d,
                'bookings': bookings_out,
                'day_total': day_total,
                'day_paid': day_paid,
                'day_remaining': day_remaining,
                'is_past_day': d < today,
                'has_open_debt': day_remaining > 0,
            })
        return rows

    if machine_defaults is None:
        machine_defaults = _combo_default_machines(combo)

    month_start = _date(cal_year, cal_month, 1)
    days_in_month = monthrange(cal_year, cal_month)[1]
    month_end = _date(cal_year, cal_month, days_in_month)
    grid_start = month_start - timedelta(days=month_start.weekday())
    grid_end = month_end + timedelta(days=(6 - month_end.weekday()))

    month_bookings = list(
        bookings_qs.filter(_combo_booking_covers_q(grid_start, grid_end))
    )
    bookings_by_date = {}
    dept_legend = {}
    for b in month_bookings:
        _combo_annotate_booking_dept(b)
        _attach_booking_machines(b, machine_defaults)
        _mark_unconfirmed(b)
        for day in b.iter_event_dates(grid_start, grid_end):
            bookings_by_date.setdefault(day, []).append(_BookingOnDay(b, day))
        dept_legend[b.dept_name] = b.dept_color

    calendar_weeks = []
    cursor = grid_start
    while cursor <= grid_end:
        week = []
        for _ in range(7):
            week.append({
                'date': cursor,
                'in_month': cursor.month == cal_month,
                'is_today': cursor == today,
                'bookings': bookings_by_date.get(cursor, []),
            })
            cursor += timedelta(days=1)
        calendar_weeks.append(week)

    if cal_month == 1:
        prev_cal = f'{cal_year - 1}-12'
    else:
        prev_cal = f'{cal_year}-{cal_month - 1:02d}'
    if cal_month == 12:
        next_cal = f'{cal_year + 1}-01'
    else:
        next_cal = f'{cal_year}-{cal_month + 1:02d}'

    month_names = (
        '', 'Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio',
        'Julio', 'Agosto', 'Septiembre', 'Octubre', 'Noviembre', 'Diciembre',
    )
    month_qs = bookings_qs.filter(_combo_booking_covers_q(month_start, month_end))
    month_list = list(month_qs)
    for b in month_list:
        _combo_annotate_booking_dept(b)
        _attach_booking_machines(b, machine_defaults)
        dept_legend[b.dept_name] = b.dept_color
    month_event_rows = _group_rows(month_list, only_visible=True)
    month_past_done_rows = _group_rows(month_list, only_visible=False)
    dept_legend_items = [
        {'name': name, 'color': color}
        for name, color in sorted(dept_legend.items(), key=lambda x: x[0].casefold())
    ]
    return {
        'combo': combo,
        'today': today,
        'calendar_weeks': calendar_weeks,
        'cal_month_label': f'{month_names[cal_month]} {cal_year}',
        'cal_year': cal_year,
        'cal_month': cal_month,
        'prev_cal': prev_cal,
        'next_cal': next_cal,
        'month_event_rows': month_event_rows,
        'month_past_done_rows': month_past_done_rows,
        'month_past_done_count': sum(len(r['bookings']) for r in month_past_done_rows),
        'dept_legend_items': dept_legend_items,
    }

def _combo_booking_payment_snapshot(booking: ComboBooking) -> dict:
    """Total / abonado / por pagar de un evento (cotización o precio del booking)."""
    quote = booking.quotation
    grand = Decimal(str(booking.grand_total or 0))
    if quote is not None:
        quote_total = Decimal(str(quote.total or 0))
        if quote_total > 0:
            grand = quote_total
        paid = Decimal(str(quote.amount_paid or 0))
        remaining = Decimal(str(quote.remaining_balance or 0))
        if quote_total <= 0:
            remaining = grand - paid
            if remaining < 0:
                remaining = Decimal('0.00')
    else:
        paid = Decimal('0.00')
        remaining = grand
    return {
        'grand_total': grand,
        'amount_paid': paid,
        'remaining_balance': remaining,
    }


def _field_operator_choices(include_id=None):
    qs = FieldOperator.objects.all()
    if include_id:
        qs = qs.filter(Q(is_active=True) | Q(pk=include_id))
    else:
        qs = qs.filter(is_active=True)
    return [
        {'id': op.id, 'name': op.name, 'phone': op.phone or ''}
        for op in qs.order_by('name', 'id')
    ]


def _combo_booking_detail_payload(booking: ComboBooking, agenda_day=None) -> dict:
    """JSON con detalle de un evento agendado para modal."""
    quote = booking.quotation
    edit_url = reverse('store:inventory_combo_booking_edit', kwargs={'booking_id': booking.id})
    quote_url = (
        reverse('store:quotation_detail', kwargs={'quotation_id': quote.id})
        if quote else ''
    )
    review_url = (
        reverse('store:quotation_review_manage', kwargs={'quotation_id': quote.id})
        if quote else ''
    )
    review_submitted = False
    if quote is not None:
        try:
            review_submitted = bool(
                getattr(quote, 'service_review', None)
                and quote.service_review.is_submitted
            )
        except Exception:
            review_submitted = QuotationServiceReview.objects.filter(
                quotation_id=quote.id,
                submitted_at__isnull=False,
            ).exists()
    combo_url = reverse('store:inventory_combo_detail', kwargs={'combo_id': booking.combo_id})
    delete_url = reverse('store:inventory_combo_booking_delete', kwargs={'booking_id': booking.id})
    try:
        notes_url = reverse('store:inventory_combo_booking_notes', kwargs={'booking_id': booking.id})
    except Exception:
        # Fallback si el proceso aún no recargó urls.py
        notes_url = f'/inventory/combos/bookings/{booking.id}/notas/'

    pay = _combo_booking_payment_snapshot(booking)

    # Totales del mismo día (todos los eventos activos del combo)
    day_total = Decimal('0.00')
    day_paid = Decimal('0.00')
    day_remaining = Decimal('0.00')
    day_events = []
    agenda_day = agenda_day if booking.covers_date(agenda_day) else booking.event_date
    siblings = (
        ComboBooking.objects
        .filter(combo_id=booking.combo_id)
        .filter(_combo_booking_covers_q(agenda_day))
        .exclude(status='cancelado')
        .select_related('quotation', 'operator')
        .prefetch_related('quotation__payments')
        .order_by('event_time', 'created_at', 'id')
    )
    for sib in siblings:
        snap = _combo_booking_payment_snapshot(sib)
        day_total += snap['grand_total']
        day_paid += snap['amount_paid']
        day_remaining += snap['remaining_balance']
        sib_quote = sib.quotation if sib.quotation_id else None
        sib_quote_url = (
            reverse('store:quotation_detail', kwargs={'quotation_id': sib_quote.id})
            if sib_quote else ''
        )
        day_events.append({
            'id': sib.id,
            'client_name': sib.display_client_name,
            'event_time': sib.event_time.strftime('%H:%M') if sib.event_time else '',
            'grand_total': float(snap['grand_total']),
            'amount_paid': float(snap['amount_paid']),
            'remaining_balance': float(snap['remaining_balance']),
            'operator_name': sib.operator.name if sib.operator_id else '',
            'operator_arrival': _combo_default_arrival_label(sib),
            'is_current': sib.id == booking.id,
            'quotation_id': sib_quote.id if sib_quote else None,
            'quotation_url': sib_quote_url,
        })

    quotation_preview = None
    if quote is not None:
        quotation_preview = {
            'id': quote.id,
            'status': quote.get_quotation_status_display(),
            'order_status': quote.get_order_status_display(),
            'created_at': timezone.localtime(quote.created_at).strftime('%d/%m/%Y'),
            'total': float(quote.total or 0),
            'amount_paid': float(quote.amount_paid),
            'remaining_balance': float(quote.remaining_balance),
            'notes': quote.notes or '',
            'items': [
                {
                    'name': item.display_name,
                    'quantity': item.quantity,
                    'unit_price': float(item.unit_price or 0),
                    'subtotal': float(item.subtotal or 0),
                }
                for item in quote.items.all()
            ],
        }

    return {
        'ok': True,
        'id': booking.id,
        'combo_name': booking.combo.name if booking.combo_id else '',
        'combo_url': combo_url,
        'client_name': booking.client_name or (quote.display_client_name if quote else '') or 'Cliente',
        'client_phone': booking.client_phone or (quote.display_client_phone if quote else '') or '',
        'client_email': booking.client_email or '',
        'event_date': booking.event_date_label(),
        'event_date_iso': booking.event_date.isoformat(),
        'event_end_date_iso': booking.last_event_date.isoformat() if booking.last_event_date else '',
        'agenda_day': agenda_day.isoformat() if agenda_day else '',
        'event_time': booking.event_time.strftime('%H:%M') if booking.event_time else '',
        'location_text': booking.location_text or '',
        'maps_url': booking.maps_url or '',
        'status': booking.status,
        'status_display': booking.get_status_display(),
        'notes': booking.notes or '',
        'operator_id': booking.operator_id,
        'operator_name': booking.operator.name if booking.operator_id else '',
            'operator_arrival': booking.operator_arrival.strftime('%H:%M') if booking.operator_arrival else '',
        'default_arrival': _combo_default_arrival_label(booking),
        'operators': _field_operator_choices(booking.operator_id),
        'operator_url': reverse('store:inventory_combo_booking_operator', kwargs={'booking_id': booking.id}),
        'machines': _booking_machine_lines(booking, _combo_default_machines(booking.combo)),
        'machine_options': [
            {'id': product.id, 'name': product.name, 'label': _machine_short_name(product.name)}
            for product in _granizado_machine_options()
        ],
        'machines_url': reverse('store:inventory_combo_booking_machines', kwargs={'booking_id': booking.id}),
        'package_price': float(booking.package_price or 0),
        'grand_total': float(pay['grand_total']),
        'amount_paid': float(pay['amount_paid']),
        'written_off_amount': float(getattr(quote, 'written_off_amount', 0) or 0) if quote else 0,
        'remaining_balance': float(pay['remaining_balance']),
        'quotation_id': quote.id if quote else None,
        'quotation_url': quote_url,
        'quotation_preview': quotation_preview,
        'review_url': review_url,
        'review_submitted': review_submitted,
        'order_status': quote.get_order_status_display() if quote else '',
        'edit_url': edit_url,
        'delete_url': delete_url,
        'notes_url': notes_url,
        'day_events_count': len(day_events),
        'day_total': float(day_total),
        'day_paid': float(day_paid),
        'day_remaining': float(day_remaining),
        'day_events': day_events,
    }


def _combo_agenda_week_payload(bookings_qs, today, machine_defaults=None):
    """Filas esta / próxima semana / futuros (+ anotación de depto)."""
    week_start = today - timedelta(days=today.weekday())  # lunes
    this_week_end = week_start + timedelta(days=6)
    next_week_start = week_start + timedelta(days=7)
    next_week_end = next_week_start + timedelta(days=6)

    def _group_rows(bookings, range_start, range_end=None):
        by_date = {}
        for b in bookings:
            _combo_annotate_booking_dept(b)
            _attach_booking_machines(b, machine_defaults or [])
            _mark_unconfirmed(b)
            for day in b.iter_event_dates(range_start, range_end):
                by_date.setdefault(day, []).append(_BookingOnDay(b, day))
        return [
            {'date': d, 'bookings': by_date[d]}
            for d in sorted(by_date.keys())
        ]

    this_week_rows = _group_rows(
        list(bookings_qs.filter(_combo_booking_covers_q(week_start, this_week_end))),
        week_start,
        this_week_end,
    )
    next_week_rows = _group_rows(
        list(bookings_qs.filter(_combo_booking_covers_q(next_week_start, next_week_end))),
        next_week_start,
        next_week_end,
    )
    future_start = next_week_end + timedelta(days=1)
    future_rows = _group_rows(
        list(bookings_qs.filter(_combo_booking_covers_q(future_start, future_start + timedelta(days=365 * 5)))),
        future_start,
        None,
    )
    next_week_total = sum(len(r['bookings']) for r in next_week_rows)
    future_total = sum(len(r['bookings']) for r in future_rows)
    return {
        'this_week_rows': this_week_rows,
        'next_week_rows': next_week_rows,
        'next_week_has_events': bool(next_week_rows),
        'next_week_total': next_week_total,
        'future_rows': future_rows,
        'future_has_events': bool(future_rows),
        'future_total': future_total,
    }


def _event_metric_years():
    years = {timezone.localdate().year}
    for day in ComboBooking.objects.dates('event_date', 'year'):
        years.add(day.year)
    for moment in ComboBooking.objects.dates('created_at', 'year'):
        years.add(moment.year)
    return sorted(years, reverse=True)


def _event_metrics(year, combo_id=None):
    """Ventas, fechas de evento, caja, anticipación y ritmo de cobro de un año."""
    today = timezone.localdate()
    month_labels = (
        'Ene', 'Feb', 'Mar', 'Abr', 'May', 'Jun',
        'Jul', 'Ago', 'Sep', 'Oct', 'Nov', 'Dic',
    )
    month_names = (
        'Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio',
        'Julio', 'Agosto', 'Septiembre', 'Octubre', 'Noviembre', 'Diciembre',
    )
    month_short = (
        'ene', 'feb', 'mar', 'abr', 'may', 'jun',
        'jul', 'ago', 'sep', 'oct', 'nov', 'dic',
    )

    def _day_label(day):
        return f'{day.day} {month_short[day.month - 1]}'
    bookings = (
        ComboBooking.objects
        .select_related('combo', 'quotation', 'operator', 'existing_client')
        .prefetch_related('extras', 'quotation__payments')
        .filter(Q(event_date__year=year) | Q(created_at__year=year))
        .order_by('-event_date', '-created_at', '-id')
    )
    if combo_id:
        bookings = bookings.filter(combo_id=combo_id)

    months = [
        {
            'month': index,
            'label': month_labels[index - 1],
            'sold_count': 0,
            'sold_billed': Decimal('0.00'),
            'event_count': 0,
            'event_billed': Decimal('0.00'),
            'event_paid': Decimal('0.00'),
            'event_remaining': Decimal('0.00'),
        }
        for index in range(1, 13)
    ]
    from datetime import date as date_cls

    def _monday(day):
        return day - timedelta(days=day.weekday())

    jan1 = date_cls(year, 1, 1)
    dec31 = date_cls(year, 12, 31)
    week_rows = []
    week_index = {}
    cursor = _monday(jan1)
    while cursor <= dec31:
        end = cursor + timedelta(days=6)
        row = {
            'start': cursor,
            'end': end,
            'label': f'{cursor.day}/{cursor.month}',
            'range': f'{_day_label(cursor)} – {_day_label(end)}',
            'sold_count': 0,
            'event_count': 0,
            'event_billed': Decimal('0.00'),
            'event_paid': Decimal('0.00'),
            'event_remaining': Decimal('0.00'),
            'due': [],
        }
        week_rows.append(row)
        week_index[cursor] = row
        cursor += timedelta(days=7)

    sold_count = cancelled_count = done_count = upcoming_count = cartera_count = 0
    cartera_items = []
    confirmed_count = quote_count = pending_count = 0
    billed = paid = remaining = cartera_amount = upcoming_value = quote_billed = Decimal('0.00')
    pending_billed = Decimal('0.00')
    lead_days = []
    lead_short = lead_mid = lead_long = 0
    by_combo = {}
    by_dept = {}
    events = []

    def _add_cut(bucket, key, label, amount):
        row = bucket.setdefault(key, {'label': label, 'count': 0, 'billed': Decimal('0.00')})
        row['count'] += 1
        row['billed'] += amount

    for booking in bookings:
        snap = _combo_booking_payment_snapshot(booking)
        created = timezone.localtime(booking.created_at).date()
        cancelled = booking.status == 'cancelado'
        total = snap['grand_total']
        paid_amount = snap['amount_paid']
        due = snap['remaining_balance']
        no_deposit = (not cancelled) and paid_amount <= 0
        _combo_annotate_booking_dept(booking)

        if created.year == year:
            if cancelled:
                cancelled_count += 1
            elif no_deposit:
                pending_count += 1
                pending_billed += total
            else:
                sold_count += 1
                billed += total
                paid += paid_amount
                remaining += due
                if booking.status == 'confirmado':
                    confirmed_count += 1
                if booking.quotation_id:
                    quote_count += 1
                    quote_billed += total
                months[created.month - 1]['sold_count'] += 1
                months[created.month - 1]['sold_billed'] += total
                sold_week = week_index.get(_monday(created))
                if sold_week is not None:
                    sold_week['sold_count'] += 1
                days = (booking.event_date - created).days
                lead_days.append(days)
                if days < 7:
                    lead_short += 1
                elif days <= 30:
                    lead_mid += 1
                else:
                    lead_long += 1

        if booking.event_date.year == year and not cancelled and not no_deposit:
            month = months[booking.event_date.month - 1]
            month['event_count'] += 1
            month['event_billed'] += total
            month['event_paid'] += paid_amount
            month['event_remaining'] += due
            if booking.event_date < today:
                done_count += 1
                if due > 0:
                    cartera_count += 1
                    cartera_amount += due
                    cartera_items.append({
                        'client_name': booking.display_client_name,
                        'event_date': booking.event_date,
                        'department': booking.dept_name,
                        'quotation_id': booking.quotation_id,
                        'total': total,
                        'paid': paid_amount,
                        'remaining': due,
                    })
            else:
                upcoming_count += 1
                upcoming_value += total
            _add_cut(by_combo, booking.combo_id, booking.combo.name if booking.combo_id else 'Sin combo', total)
            _add_cut(by_dept, booking.dept_name, booking.dept_name, total)
            event_week = week_index.get(_monday(booking.event_date))
            if event_week is not None:
                event_week['event_count'] += 1
                event_week['event_billed'] += total
                event_week['event_paid'] += paid_amount
                event_week['event_remaining'] += due
                if due > 0:
                    event_week['due'].append({
                        'client_name': booking.display_client_name,
                        'event_date': _day_label(booking.event_date),
                        'department': booking.dept_name,
                        'total': total,
                        'paid': paid_amount,
                        'remaining': due,
                    })

        if booking.event_date.year == year:
            events.append({
                'id': booking.id,
                'combo_id': booking.combo_id,
                'combo_name': booking.combo.name if booking.combo_id else '',
                'client_name': booking.display_client_name,
                'event_date': booking.event_date,
                'sold_on': created,
                'department': booking.dept_name,
                'operator': booking.operator.name if booking.operator_id else '',
                'status': booking.status,
                'status_label': booking.get_status_display(),
                'total': total,
                'paid': paid_amount,
                'remaining': due,
                'cancelled': cancelled,
                'no_deposit': no_deposit,
            })

    def _share(amount, whole):
        if not whole:
            return 0
        return int((Decimal(amount) / Decimal(whole) * Decimal('100')).quantize(Decimal('1')))

    def _ranked(bucket):
        rows = sorted(bucket.values(), key=lambda row: (-row['billed'], row['label'].casefold()))
        top_billed = rows[0]['billed'] if rows else Decimal('0.00')
        for row in rows:
            row['share'] = _share(row['billed'], sum((item['billed'] for item in rows), Decimal('0.00')))
            row['bar'] = _share(row['billed'], top_billed) if top_billed else 0
        return rows[:8]

    sold_max = max((month['sold_count'] for month in months), default=0)
    event_max = max((month['event_count'] for month in months), default=0)
    for month in months:
        month['sold_bar'] = _share(month['sold_count'], sold_max) if sold_max else 0
        month['event_bar'] = _share(month['event_count'], event_max) if event_max else 0

    lead_count = len(lead_days)
    sales_base = sold_count + cancelled_count + pending_count
    event_count = sum(month['event_count'] for month in months)
    peak = max(months, key=lambda month: (month['event_count'], month['event_billed']))
    active_weeks = [row for row in week_rows if row['sold_count'] or row['event_count']]
    for row in active_weeks:
        anchor = row['start'] + timedelta(days=3)
        if anchor.year == year:
            row['month'] = anchor.month
        elif anchor < jan1:
            row['month'] = 1
        else:
            row['month'] = 12
        row['due'].sort(key=lambda item: (-item['remaining'], item['event_date'], item['client_name'].casefold()))
    weeks_by_month = {index: [] for index in range(1, 13)}
    for row in active_weeks:
        weeks_by_month[row['month']].append(row)
    month_groups = []
    for month in months:
        weeks = weeks_by_month[month['month']]
        if not weeks and not month['sold_count'] and not month['event_count']:
            continue
        month_groups.append({
            'label': month_names[month['month'] - 1],
            'sold_count': month['sold_count'],
            'event_count': month['event_count'],
            'event_billed': month['event_billed'],
            'event_paid': month['event_paid'],
            'event_remaining': month['event_remaining'],
            'weeks': weeks,
        })
    cartera_items.sort(key=lambda item: (-item['remaining'], item['event_date']))
    this_week = week_index.get(_monday(today)) if today.year == year else None
    dept_rows = _ranked(by_dept)
    return {
        'year': year,
        'sold_count': sold_count,
        'pending_count': pending_count,
        'pending_billed': pending_billed,
        'cancelled_count': cancelled_count,
        'cancel_rate': _share(cancelled_count, sales_base),
        'billed': billed,
        'paid': paid,
        'remaining': remaining,
        'ticket': (billed / sold_count) if sold_count else Decimal('0.00'),
        'quote_count': quote_count,
        'quote_avg': (quote_billed / quote_count) if quote_count else Decimal('0.00'),
        'collection_rate': _share(paid, billed),
        'confirm_rate': _share(confirmed_count, sold_count),
        'confirmed_count': confirmed_count,
        'event_count': event_count,
        'done_count': done_count,
        'upcoming_count': upcoming_count,
        'upcoming_value': upcoming_value,
        'cartera_count': cartera_count,
        'cartera_amount': cartera_amount,
        'cartera_items': cartera_items,
        'peak_month': peak['label'] if peak['event_count'] else '—',
        'peak_count': peak['event_count'],
        'lead_avg': (sum(lead_days) / lead_count) if lead_count else 0,
        'lead_short': lead_short,
        'lead_mid': lead_mid,
        'lead_long': lead_long,
        'lead_count': lead_count,
        'months': months,
        'by_combo': _ranked(by_combo),
        'by_dept': dept_rows,
        'events': events,
        'weeks': active_weeks,
        'month_groups': month_groups,
        'this_week': this_week,
        'show_this_week': today.year == year,
        'chart': {
            'months': [month['label'] for month in months],
            'sold': [month['sold_count'] for month in months],
            'events': [month['event_count'] for month in months],
            'depts': [row['label'] for row in dept_rows],
            'dept_billed': [float(row['billed']) for row in dept_rows],
            'weeks': [row['label'] for row in week_rows],
            'week_events': [row['event_count'] for row in week_rows],
        },
    }


def _metrics_request_filters(request, combo_id=None):
    today = timezone.localdate()
    try:
        year = int(request.GET.get('anio') or today.year)
    except (TypeError, ValueError):
        year = today.year
    if combo_id is None:
        combo_raw = (request.GET.get('combo') or '').strip()
        combo_id = int(combo_raw) if combo_raw.isdigit() else None
    embedded = request.GET.get('embedded') == '1' or request.GET.get('vista') == 'metricas'
    return year, combo_id, embedded


@staff_member_required
def inventory_combo_metrics(request):
    """Página de métricas. Los números llegan por AJAX."""
    year, combo_id, _embedded = _metrics_request_filters(request)
    return render(request, 'store/inventory/combo_metrics.html', {
        'year': year,
        'combo_id': combo_id or '',
        'embedded': False,
    })


@staff_member_required
def inventory_combo_metrics_ajax(request):
    """HTML de las métricas para cargarlo sin recargar la página."""
    year, combo_id, embedded = _metrics_request_filters(request)
    return render(request, 'store/inventory/partials/combo_metrics_panel.html', {
        'metrics': _event_metrics(year, combo_id),
        'year': year,
        'years': _event_metric_years(),
        'combos': RentalCombo.objects.order_by('name'),
        'combo_id': combo_id,
        'embedded': embedded,
    })


@staff_member_required
def inventory_combo_detail(request, combo_id):
    """Shell rápido del combo: la agenda/calendario se carga por AJAX."""
    combo = get_object_or_404(
        RentalCombo.objects.prefetch_related(
            Prefetch(
                'items',
                queryset=RentalComboItem.objects.select_related('product', 'category', 'rental_price'),
            )
        ),
        id=combo_id,
    )
    today = timezone.localdate()
    cal_year, cal_month = _parse_cal_year_month((request.GET.get('cal') or '').strip(), today)
    if cal_month == 1:
        prev_cal = f'{cal_year - 1}-12'
    else:
        prev_cal = f'{cal_year}-{cal_month - 1:02d}'
    if cal_month == 12:
        next_cal = f'{cal_year + 1}-01'
    else:
        next_cal = f'{cal_year}-{cal_month + 1:02d}'
    month_names = (
        '', 'Enero', 'Febrero', 'Marzo', 'Abril', 'Mayo', 'Junio',
        'Julio', 'Agosto', 'Septiembre', 'Octubre', 'Noviembre', 'Diciembre',
    )
    show_metrics = request.GET.get('vista') == 'metricas'
    try:
        metrics_year = int(request.GET.get('anio') or today.year)
    except (TypeError, ValueError):
        metrics_year = today.year

    portfolio_combo = get_event_portfolio_combo()
    is_event_portfolio = bool(portfolio_combo and portfolio_combo.id == combo.id)
    portfolio_packages = []
    if is_event_portfolio:
        portfolio_packages = list(
            PortfolioPackage.objects.filter(is_active=True)
            .select_related('machine')
            .order_by('sort_order', 'id')
        )
    return render(request, 'store/inventory/combo_detail.html', {
        'combo': combo,
        'is_event_portfolio': is_event_portfolio,
        'portfolio_packages': portfolio_packages,
        'year': metrics_year,
        'combo_id': combo.id,
        'embedded': True,
        'show_metrics': show_metrics,
        'today': today,
        'lazy_load_agenda': True,
        'this_week_rows': [],
        'next_week_rows': [],
        'next_week_has_events': False,
        'next_week_total': 0,
        'future_rows': [],
        'future_has_events': False,
        'future_total': 0,
        'calendar_weeks': [],
        'cal_month_label': f'{month_names[cal_month]} {cal_year}',
        'cal_year': cal_year,
        'cal_month': cal_month,
        'prev_cal': prev_cal,
        'next_cal': next_cal,
        'month_event_rows': [],
        'month_past_done_rows': [],
        'month_past_done_count': 0,
        'dept_legend_items': [],
    })


@staff_member_required
def inventory_combo_calendar_ajax(request, combo_id):
    """AJAX: calendario del mes + detalle + columnas de semanas (con overlay)."""
    combo = get_object_or_404(RentalCombo, id=combo_id)
    today = timezone.localdate()
    cal_year, cal_month = _parse_cal_year_month((request.GET.get('cal') or '').strip(), today)
    bookings_qs = (
        ComboBooking.objects
        .filter(combo=combo)
        .exclude(status='cancelado')
        .select_related('quotation', 'operator')
        .prefetch_related('quotation__payments', 'quotation__items', 'machines')
        .order_by('event_date', 'event_time', 'created_at')
    )
    machine_defaults = _combo_default_machines(combo)
    cal_data = _combo_calendar_payload(
        combo, bookings_qs, cal_year, cal_month, today, machine_defaults=machine_defaults,
    )
    weeks_data = _combo_agenda_week_payload(bookings_qs, today, machine_defaults=machine_defaults)
    calendar_html = render(
        request,
        'store/inventory/partials/combo_calendar_grid.html',
        cal_data,
    ).content.decode('utf-8')
    detail_html = render(
        request,
        'store/inventory/partials/combo_calendar_detail.html',
        cal_data,
    ).content.decode('utf-8')
    weeks_html = render(
        request,
        'store/inventory/partials/combo_agenda_weeks.html',
        {**weeks_data, 'combo': combo, 'today': today},
    ).content.decode('utf-8')
    legend_html = render(
        request,
        'store/inventory/partials/combo_dept_legend.html',
        {'dept_legend_items': cal_data.get('dept_legend_items') or []},
    ).content.decode('utf-8')
    return JsonResponse({
        'ok': True,
        'cal': f'{cal_year}-{cal_month:02d}',
        'cal_year': cal_year,
        'cal_month': cal_month,
        'cal_month_label': cal_data['cal_month_label'],
        'prev_cal': cal_data['prev_cal'],
        'next_cal': cal_data['next_cal'],
        'calendar_html': calendar_html,
        'detail_html': detail_html,
        'weeks_html': weeks_html,
        'legend_html': legend_html,
        'next_week_has_events': weeks_data['next_week_has_events'],
        'next_week_total': weeks_data['next_week_total'],
        'future_has_events': weeks_data['future_has_events'],
        'future_total': weeks_data['future_total'],
    })

def _combo_booking_agenda_lines(booking: ComboBooking) -> list:
    """Ítems operativos del evento: cotización, o paquete del combo + extras."""
    lines = []
    quote = booking.quotation
    if quote is not None:
        for qi in quote.items.select_related('product', 'rental_price').all():
            lines.append({
                'name': qi.display_name,
                'quantity': qi.quantity,
                'unit_price': qi.unit_price,
                'line_total': qi.subtotal,
                'notes': '',
                'source': 'cotizacion',
            })
        return lines

    combo = booking.combo
    if combo is not None:
        for ci in combo.items.select_related('product', 'category', 'rental_price').all():
            qty = ci.quantity or 0
            unit = Decimal(str(ci.unit_cost or 0))
            lines.append({
                'name': ci.display_name,
                'quantity': qty,
                'unit_price': unit,
                'line_total': unit * Decimal(qty),
                'notes': (ci.notes or '').strip(),
                'source': 'paquete',
            })
    for ex in booking.extras.select_related('product', 'category').all():
        lines.append({
            'name': ex.display_name,
            'quantity': ex.quantity or 0,
            'unit_price': ex.unit_price,
            'line_total': ex.line_total,
            'notes': (ex.notes or '').strip(),
            'source': 'extra',
        })
    return lines


@staff_member_required
def inventory_combo_day_summary_pdf(request, combo_id):
    """PDF descargable con el resumen operativo de todos los eventos de un día."""
    from datetime import datetime as _dt
    from io import BytesIO

    from django.template.loader import get_template

    combo = get_object_or_404(RentalCombo, id=combo_id)
    date_raw = (request.GET.get('date') or '').strip()
    try:
        event_date = _dt.strptime(date_raw, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return HttpResponse(
            'Fecha inválida. Use ?date=YYYY-MM-DD',
            content_type='text/plain; charset=utf-8',
            status=400,
        )

    bookings = list(
        ComboBooking.objects
        .filter(combo=combo)
        .filter(_combo_booking_covers_q(event_date))
        .exclude(status='cancelado')
        .select_related('quotation', 'existing_client', 'combo', 'created_by')
        .prefetch_related(
            Prefetch(
                'extras',
                queryset=ComboBookingExtra.objects.select_related('product', 'category').order_by('order', 'id'),
            ),
            Prefetch(
                'quotation__items',
                queryset=QuotationItem.objects.select_related('product', 'rental_price'),
            ),
            Prefetch(
                'quotation__payments',
                queryset=QuotationPayment.objects.order_by('created_at', 'id'),
            ),
            Prefetch(
                'combo__items',
                queryset=RentalComboItem.objects.select_related('product', 'category', 'rental_price').order_by('order', 'id'),
            ),
        )
        .order_by('event_time', 'created_at', 'id')
    )

    weekday_names = (
        'Lunes', 'Martes', 'Miércoles', 'Jueves', 'Viernes', 'Sábado', 'Domingo',
    )
    month_names = (
        '', 'enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio',
        'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre',
    )
    date_label = (
        f'{weekday_names[event_date.weekday()]} '
        f'{event_date.day} de {month_names[event_date.month]} de {event_date.year}'
    )

    events = []
    day_total = Decimal('0.00')
    day_paid = Decimal('0.00')
    day_remaining = Decimal('0.00')
    for b in bookings:
        lines = _combo_booking_agenda_lines(b)
        extras_total = b.extras_total
        grand = Decimal(str(b.grand_total or 0))
        quote = b.quotation
        if quote is not None:
            quote_total = Decimal(str(quote.total or 0))
            if quote_total > 0:
                grand = quote_total
            paid = Decimal(str(quote.amount_paid or 0))
            remaining = Decimal(str(quote.remaining_balance or 0))
            # Si no hay total en cotización, calcular saldo sobre el booking.
            if quote_total <= 0:
                remaining = grand - paid
                if remaining < 0:
                    remaining = Decimal('0.00')
        else:
            paid = Decimal('0.00')
            remaining = grand

        day_total += grand
        day_paid += paid
        day_remaining += remaining
        events.append({
            'booking': b,
            'client_name': b.display_client_name,
            'client_phone': (b.client_phone or '').strip(),
            'client_email': (b.client_email or '').strip(),
            'event_time': b.event_time,
            'span_label': b.span_label_for(event_date),
            'location_text': (b.location_text or '').strip(),
            'maps_url': (b.maps_url or '').strip(),
            'notes': (b.notes or '').strip(),
            'status_display': b.get_status_display(),
            'package_price': b.package_price,
            'extras_total': extras_total,
            'grand_total': grand,
            'amount_paid': paid,
            'remaining_balance': remaining,
            'lines': lines,
            'quotation_id': b.quotation_id,
        })

    settings_obj = SiteSettings.load()
    try:
        from xhtml2pdf import pisa
    except Exception:
        return HttpResponse(
            'Generador PDF no disponible (xhtml2pdf).',
            content_type='text/plain; charset=utf-8',
            status=500,
        )

    html = get_template('store/inventory/combo_day_summary_pdf.html').render({
        'combo': combo,
        'event_date': event_date,
        'date_label': date_label,
        'events': events,
        'events_count': len(events),
        'day_total': day_total,
        'day_paid': day_paid,
        'day_remaining': day_remaining,
        'settings': settings_obj,
        'generated_at': timezone.now(),
        'for_pdf_engine': True,
    })
    result = BytesIO()
    pdf = pisa.pisaDocument(
        BytesIO(html.encode('utf-8')),
        result,
        encoding='utf-8',
        link_callback=_pdf_link_callback,
    )
    if pdf.err:
        return HttpResponse(
            'Error al generar el PDF del resumen del día.',
            content_type='text/plain; charset=utf-8',
            status=500,
        )

    safe_combo = slugify(combo.name or 'combo')[:40] or 'combo'
    filename = f'resumen-{safe_combo}-{event_date.isoformat()}.pdf'
    as_download = str(request.GET.get('download') or '1') in ('1', 'true', 'yes')
    response = HttpResponse(result.getvalue(), content_type='application/pdf')
    disposition = 'attachment' if as_download else 'inline'
    response['Content-Disposition'] = f'{disposition}; filename="{filename}"'
    response['Content-Length'] = str(len(result.getvalue()))
    response['Cache-Control'] = 'private, max-age=60'
    return response


def _combo_excel_cell(value, style=''):
    from xml.sax.saxutils import escape
    text = escape('' if value is None else str(value))
    style_attr = f' ss:StyleID="{style}"' if style else ''
    return f'<Cell{style_attr}><Data ss:Type="String">{text}</Data></Cell>'


def _combo_default_arrival_time(booking):
    """Hora de llegada: la asignada, o 90 minutos antes del evento."""
    if getattr(booking, 'operator_arrival', None):
        return booking.operator_arrival
    event_time = getattr(booking, 'event_time', None)
    if not event_time:
        return None
    from datetime import datetime as _dt, timedelta as _td
    event_dt = _dt.combine(booking.event_date, event_time)
    return (event_dt - _td(minutes=90)).time()


def _combo_default_arrival_label(booking) -> str:
    arrival = _combo_default_arrival_time(booking)
    return arrival.strftime('%H:%M') if arrival else ''


def _combo_booking_maps_url(booking) -> str:
    maps = (getattr(booking, 'maps_url', None) or '').strip()
    if maps:
        return maps
    location = (getattr(booking, 'location_text', None) or '').strip()
    if not location:
        return ''
    from urllib.parse import quote
    return 'https://www.google.com/maps/search/?api=1&query=' + quote(location)


def _combo_transporter_wa_url(phone, message):
    url = _wa_me_url(phone or '', message or '')
    if url:
        return url
    from urllib.parse import quote
    return 'https://wa.me/?text=' + quote(message or '')


_EVENT_REQUIREMENTS_URL = 'https://www.mixlab.com.co/requisitos/'


def _combo_client_conditions_message(booking) -> str:
    """Recordatorio de condiciones al cliente el día del evento."""
    name = (getattr(booking, 'display_client_name', None) or booking.client_name or 'cliente').strip()
    if name in ('', '—'):
        name = 'cliente'
    first = name.split()[0]
    location = (booking.location_text or '').strip()
    lines = [
        f'Hola {first},',
        '',
        'Nuestro equipo ya está preparando la salida hacia el lugar de tu evento.',
    ]
    if location:
        lines.append(f'Ubicación: {location}')
    lines.extend([
        '',
        'Te recordamos algunas condiciones del servicio:',
        _EVENT_REQUIREMENTS_URL,
        '',
        'Equipo MixLab',
    ])
    return '\n'.join(lines)


def _combo_booking_client_phone(booking) -> str:
    phone = (getattr(booking, 'client_phone', None) or '').strip()
    if phone:
        return phone
    quote = getattr(booking, 'quotation', None)
    if quote is not None:
        return (
            getattr(quote, 'display_client_phone', None)
            or getattr(quote, 'client_phone', None)
            or ''
        ).strip()
    return ''


def _combo_transporter_message(date_label, events, transporter_name='', dept_name=''):
    """Mensaje para el transportista: cliente, llegada y ubicación."""
    name = (transporter_name or '').strip()
    dept = (dept_name or '').strip()
    lines = [
        f'Hola {name},' if name else 'Hola,',
        '*MixLab · Ruta del día*',
        date_label,
    ]
    if dept:
        lines.append(f'Departamento: {dept}')
    lines.extend([
        'Llegada: 90 min antes del evento',
        '',
    ])
    if not events:
        lines.append('No hay eventos este día.')
        return '\n'.join(lines)
    for idx, ev in enumerate(events, start=1):
        lines.append(f"*{idx}. {ev.get('client_name') or 'Cliente'}*")
        lines.append(f"Llegada: {ev.get('arrival') or '—'}")
        location = (ev.get('location') or '').strip() or 'Sin ubicación'
        lines.append(f"Ubicación: {location}")
        maps = (ev.get('maps_url') or '').strip()
        if maps:
            lines.append(maps)
        lines.append('')
    return '\n'.join(lines).strip()


def _combo_day_sheet_data(combo, event_date):
    """Hoja operativa del día: llegada, cliente y ubicación."""
    bookings = (
        ComboBooking.objects
        .filter(combo=combo)
        .filter(_combo_booking_covers_q(event_date))
        .exclude(status='cancelado')
        .select_related('quotation', 'existing_client', 'operator')
        .prefetch_related('quotation__payments', 'extras')
        .order_by('event_time', 'created_at', 'id')
    )

    def _dept_sort(name):
        return (name == 'Sin departamento', name.casefold())

    weekday_names = (
        'Lunes', 'Martes', 'Miércoles', 'Jueves', 'Viernes', 'Sábado', 'Domingo',
    )
    month_names = (
        '', 'enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio',
        'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre',
    )
    date_label = (
        f'{weekday_names[event_date.weekday()]} '
        f'{event_date.day} de {month_names[event_date.month]} de {event_date.year}'
    )
    headers = [
        'Llegada',
        'Cliente',
        'Ubicación',
        'Maps',
        'Saldo',
        'Teléfono',
        'Notas',
    ]
    grouped = {}
    events_flat = []
    for booking in bookings:
        _combo_annotate_booking_dept(booking)
        snap = _combo_booking_payment_snapshot(booking)
        remaining = int(Decimal(str(snap['remaining_balance'] or 0)).quantize(Decimal('1')))
        arrival = _combo_default_arrival_label(booking)
        location = (booking.location_text or '').strip()
        maps_url = _combo_booking_maps_url(booking)
        client_phone = _combo_booking_client_phone(booking)
        conditions_message = _combo_client_conditions_message(booking)
        event = {
            'id': booking.id,
            'dept_name': booking.dept_name,
            'dept_color': getattr(booking, 'dept_color', '') or '',
            'client_name': booking.display_client_name,
            'span_label': booking.span_label_for(event_date),
            'phone': client_phone,
            'operator': booking.operator.name if booking.operator_id else '',
            'remaining': f'${remaining:,}'.replace(',', '.'),
            'location': location,
            'maps_url': maps_url,
            'event_time': booking.event_time.strftime('%H:%M') if booking.event_time else '',
            'arrival': arrival,
            'arrival_is_default': not bool(booking.operator_arrival),
            'notes': (booking.notes or '').strip(),
            'conditions_wa_url': _combo_transporter_wa_url(client_phone, conditions_message),
        }
        events_flat.append(event)
        grouped.setdefault(booking.dept_name, []).append(event)

    settings_obj = SiteSettings.load()
    transporter_name = (settings_obj.transporter_name or '').strip()
    transporter_phone = (settings_obj.transporter_whatsapp or '').strip()

    departments = []
    for dept in sorted(grouped, key=_dept_sort):
        table_rows = []
        events = grouped[dept]
        for event in events:
            table_rows.append([
                event['arrival'] or '',
                event['client_name'],
                event['location'],
                event['maps_url'],
                event['remaining'],
                event['phone'],
                event['notes'],
            ])
        dept_message = _combo_transporter_message(
            date_label, events, transporter_name=transporter_name, dept_name=dept,
        )
        departments.append({
            'name': dept,
            'rows': table_rows,
            'events': events,
            'transporter_message': dept_message,
            'transporter_wa_url': _combo_transporter_wa_url(transporter_phone, dept_message),
        })

    transporter_message = _combo_transporter_message(
        date_label, events_flat, transporter_name=transporter_name,
    )
    transporter_wa_url = _combo_transporter_wa_url(transporter_phone, transporter_message)
    return {
        'title': f'{combo.name} · {date_label}',
        'date_label': date_label,
        'headers': headers,
        'departments': departments,
        'events': events_flat,
        'transporter_name': transporter_name,
        'transporter_whatsapp': transporter_phone,
        'transporter_message': transporter_message,
        'transporter_wa_url': transporter_wa_url,
    }


@staff_member_required
def inventory_combo_day_sheet(request, combo_id):
    """Hoja del día: vista JSON, PDF o Excel, con una tabla por departamento."""
    from datetime import datetime as _dt
    from io import BytesIO

    from django.template.loader import get_template

    combo = get_object_or_404(RentalCombo, id=combo_id)
    date_raw = (request.GET.get('date') or '').strip()
    try:
        event_date = _dt.strptime(date_raw, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return HttpResponse(
            'Fecha inválida. Use ?date=YYYY-MM-DD',
            content_type='text/plain; charset=utf-8',
            status=400,
        )

    sheet = _combo_day_sheet_data(combo, event_date)
    fmt = (request.GET.get('format') or 'json').strip().lower()
    safe_combo = slugify(combo.name or 'combo')[:40] or 'combo'
    if fmt == 'json':
        return JsonResponse({'ok': True, 'date': event_date.isoformat(), **sheet})

    if fmt == 'pdf':
        try:
            from xhtml2pdf import pisa
        except Exception:
            return HttpResponse(
                'Generador PDF no disponible (xhtml2pdf).',
                content_type='text/plain; charset=utf-8',
                status=500,
            )
        html = get_template('store/inventory/combo_day_sheet_pdf.html').render({
            'combo': combo,
            'event_date': event_date,
            **sheet,
        })
        result = BytesIO()
        pdf = pisa.pisaDocument(BytesIO(html.encode('utf-8')), result, encoding='utf-8')
        if pdf.err:
            return HttpResponse(
                'Error al generar el PDF de la hoja.',
                content_type='text/plain; charset=utf-8',
                status=500,
            )
        filename = f'hoja-{safe_combo}-{event_date.isoformat()}.pdf'
        payload = result.getvalue()
        response = HttpResponse(payload, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        response['Content-Length'] = str(len(payload))
        return response

    rows = [
        '<Row>' + _combo_excel_cell(sheet['title'], 'title') + '</Row>',
        '<Row></Row>',
    ]
    if not sheet['departments']:
        rows.append('<Row>' + _combo_excel_cell('No hay eventos este día.') + '</Row>')
    for dept in sheet['departments']:
        rows.append('<Row>' + _combo_excel_cell(dept['name'], 'dept') + '</Row>')
        rows.append('<Row>' + ''.join(_combo_excel_cell(h, 'head') for h in sheet['headers']) + '</Row>')
        for values in dept['rows']:
            rows.append('<Row>' + ''.join(_combo_excel_cell(value) for value in values) + '</Row>')
        rows.append('<Row></Row>')

    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<?mso-application progid="Excel.Sheet"?>\n'
        '<Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet" '
        'xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet">\n'
        '<Styles>'
        '<Style ss:ID="title"><Font ss:Bold="1" ss:Size="14"/></Style>'
        '<Style ss:ID="dept"><Font ss:Bold="1" ss:Size="12"/></Style>'
        '<Style ss:ID="head"><Font ss:Bold="1"/>'
        '<Interior ss:Color="#E8EEF6" ss:Pattern="Solid"/></Style>'
        '</Styles>'
        '<Worksheet ss:Name="Dia">'
        '<Table>'
        '<Column ss:Width="160"/>'
        '<Column ss:Width="120"/>'
        '<Column ss:Width="120"/>'
        '<Column ss:Width="110"/>'
        '<Column ss:Width="220"/>'
        '<Column ss:Width="150"/>'
        '<Column ss:Width="220"/>'
        + ''.join(rows) +
        '</Table></Worksheet></Workbook>'
    )
    safe_combo = slugify(combo.name or 'combo')[:40] or 'combo'
    filename = f'hoja-{safe_combo}-{event_date.isoformat()}.xls'
    payload = xml.encode('utf-8')
    response = HttpResponse(payload, content_type='application/vnd.ms-excel; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response['Content-Length'] = str(len(payload))
    response['Cache-Control'] = 'private, max-age=60'
    return response


@staff_member_required
def inventory_combo_booking_detail_ajax(request, booking_id):
    """AJAX: detalle de un evento para el modal."""
    booking = get_object_or_404(
        ComboBooking.objects.select_related(
            'combo', 'quotation', 'quotation__service_review', 'existing_client', 'operator',
        ).prefetch_related(
            'quotation__payments',
            'quotation__items__product',
            'quotation__items__rental_price',
            'machines',
        ),
        id=booking_id,
    )
    agenda_day = None
    raw_day = (request.GET.get('date') or '').strip()
    if raw_day:
        try:
            from datetime import datetime as _dt
            agenda_day = _dt.strptime(raw_day, '%Y-%m-%d').date()
        except ValueError:
            agenda_day = None
    return JsonResponse(_combo_booking_detail_payload(booking, agenda_day))


@staff_member_required
def inventory_combo_booking_notes(request, booking_id):
    """AJAX: actualizar notas del agendamiento desde el modal de detalle."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Método no permitido'}, status=405)

    booking = get_object_or_404(
        ComboBooking.objects.select_related('combo', 'quotation'),
        id=booking_id,
    )
    notes = (request.POST.get('notes') or '').strip()
    booking.notes = notes
    booking.save(update_fields=['notes', 'updated_at'])
    return JsonResponse({
        'ok': True,
        'id': booking.id,
        'notes': booking.notes or '',
        'message': 'Notas guardadas.',
    })


@staff_member_required
def inventory_field_operator_create(request):
    """Crea un operario desde el modal del evento."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Método no permitido'}, status=405)
    name = (request.POST.get('name') or '').strip()
    phone = (request.POST.get('phone') or '').strip()
    if not name:
        return JsonResponse({'ok': False, 'error': 'Escribe el nombre del operario.'}, status=400)
    operator = FieldOperator.objects.create(name=name[:120], phone=phone[:40])
    return JsonResponse({
        'ok': True,
        'operator': {'id': operator.id, 'name': operator.name, 'phone': operator.phone or ''},
    })


@staff_member_required
def inventory_combo_booking_operator(request, booking_id):
    """Asigna operario y hora de llegada desde el modal."""
    from datetime import datetime as _dt

    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Método no permitido'}, status=405)
    booking = get_object_or_404(
        ComboBooking.objects.select_related('operator'),
        id=booking_id,
    )
    raw_id = (request.POST.get('operator_id') or '').strip()
    operator = None
    if raw_id:
        operator = FieldOperator.objects.filter(pk=raw_id, is_active=True).first()
        if operator is None and str(booking.operator_id or '') == raw_id:
            operator = booking.operator
        if operator is None:
            return JsonResponse({'ok': False, 'error': 'Ese operario no está disponible.'}, status=400)

    arrival = None
    arrival_raw = (request.POST.get('operator_arrival') or '').strip()
    if arrival_raw:
        parsed = None
        for fmt in ('%H:%M', '%H:%M:%S'):
            try:
                parsed = _dt.strptime(arrival_raw, fmt).time()
                break
            except ValueError:
                continue
        if parsed is None:
            return JsonResponse({'ok': False, 'error': 'La hora de llegada no es válida.'}, status=400)
        arrival = parsed

    booking.operator = operator
    booking.operator_arrival = arrival
    booking.save(update_fields=['operator', 'operator_arrival', 'updated_at'])
    same_day = 0
    if operator is not None:
        same_day = (
            ComboBooking.objects
            .filter(combo_id=booking.combo_id, operator=operator)
            .filter(_combo_booking_covers_q(booking.event_date, booking.last_event_date))
            .exclude(status='cancelado')
            .exclude(pk=booking.pk)
            .count()
        )
    return JsonResponse({
        'ok': True,
        'operator_id': operator.id if operator else None,
        'operator_name': operator.name if operator else '',
        'operator_arrival': arrival.strftime('%H:%M') if arrival else '',
        'same_day': same_day,
        'message': 'Operario asignado.' if operator else 'Operario quitado.',
    })


@staff_member_required
def inventory_combo_booking_machines(request, booking_id):
    """Guarda los tipos de máquina de granizados que van dentro del evento."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Método no permitido'}, status=405)
    booking = get_object_or_404(
        ComboBooking.objects.select_related('combo', 'quotation'),
        id=booking_id,
    )
    options = {product.id: product for product in _granizado_machine_options()}
    product_ids = request.POST.getlist('product_id')
    quantities = request.POST.getlist('quantity')
    rows = []
    for index, raw_id in enumerate(product_ids):
        try:
            product_id = int(raw_id)
        except (TypeError, ValueError):
            continue
        product = options.get(product_id)
        if product is None:
            return JsonResponse({'ok': False, 'error': 'Ese tipo de máquina no está disponible.'}, status=400)
        raw_qty = quantities[index] if index < len(quantities) else '1'
        try:
            quantity = int(raw_qty)
        except (TypeError, ValueError):
            quantity = 1
        if quantity < 1:
            continue
        rows.append((product, min(quantity, 20)))
    booking.machines.all().delete()
    ComboBookingMachine.objects.bulk_create([
        ComboBookingMachine(
            booking=booking,
            product=product,
            name=product.name,
            quantity=quantity,
            order=order,
        )
        for order, (product, quantity) in enumerate(rows)
    ])
    lines = _booking_machine_lines(booking, _combo_default_machines(booking.combo))
    return JsonResponse({
        'ok': True,
        'machines': lines,
        'message': 'Máquinas guardadas.',
    })


@staff_member_required
def inventory_combo_booking_delete(request, booking_id):
    """Elimina (o cancela) un agendamiento de combo."""
    booking = get_object_or_404(
        ComboBooking.objects.select_related('combo', 'quotation', 'existing_client'),
        id=booking_id,
    )
    combo = booking.combo
    quote = booking.quotation
    next_url = (request.GET.get('next') or request.POST.get('next') or '').strip()
    if not next_url or not next_url.startswith('/'):
        next_url = reverse('store:inventory_combo_detail', kwargs={'combo_id': combo.id})

    if request.method == 'POST':
        client_label = (booking.client_name or '').strip() or 'Cliente'
        date_label = booking.event_date_label()
        cancel_quote = (request.POST.get('cancel_quotation') or '') == '1'
        quote_id = quote.id if quote else None

        # Desvincular cotización antes de borrar (OneToOne SET_NULL)
        if quote:
            booking.quotation = None
            booking.save(update_fields=['quotation', 'updated_at'])
            if cancel_quote and quote.quotation_status not in ('cancelada', 'cerrada'):
                if quote.order_status not in _fully_paid_statuses():
                    quote.quotation_status = 'cancelada'
                    quote.save(update_fields=['quotation_status', 'updated_at'])

        booking.delete()
        messages.success(
            request,
            f'Agendamiento eliminado: {client_label}'
            + (f' · {date_label}' if date_label else '')
            + (f' (COT-{quote_id}{" cancelada" if cancel_quote else ""}).' if quote_id else '.'),
        )
        return redirect(next_url)

    return render(request, 'store/inventory/combo_booking_confirm_delete.html', {
        'booking': booking,
        'combo': combo,
        'quote': quote,
        'next_url': next_url,
        'can_cancel_quote': bool(
            quote
            and quote.quotation_status not in ('cancelada', 'cerrada')
            and quote.order_status not in _fully_paid_statuses()
        ),
    })


@staff_member_required
@xframe_options_sameorigin
def inventory_combo_booking_edit(request, booking_id):
    """Permite corregir fecha/hora/estado de un evento agendado (combo)."""
    booking = get_object_or_404(
        ComboBooking.objects.select_related('combo', 'quotation', 'existing_client'),
        id=booking_id,
    )
    next_url = (request.GET.get('next') or request.POST.get('next') or '').strip()

    if request.method == 'POST':
        try:
            event_date_raw = (request.POST.get('event_date') or '').strip()
            if not event_date_raw:
                raise ValidationError('La fecha del evento es obligatoria.')
            from datetime import datetime as _dt
            try:
                event_date = _dt.strptime(event_date_raw, '%Y-%m-%d').date()
            except ValueError:
                raise ValidationError('Fecha del evento inválida.')
            event_end_date = _parse_event_end_date(request.POST.get('event_end_date'), event_date)

            event_time = None
            event_time_raw = (request.POST.get('event_time') or '').strip()
            if event_time_raw:
                try:
                    event_time = _dt.strptime(event_time_raw, '%H:%M').time()
                except ValueError:
                    try:
                        event_time = _dt.strptime(event_time_raw, '%H:%M:%S').time()
                    except ValueError:
                        raise ValidationError('Hora del evento inválida.')

            status = (request.POST.get('status') or booking.status or 'agendado').strip()
            valid_statuses = {c[0] for c in ComboBooking.STATUS_CHOICES}
            if status not in valid_statuses:
                status = booking.status or 'agendado'

            notes = (request.POST.get('notes') or '').strip()

            old_date = booking.event_date
            old_end = booking.event_end_date
            old_time = booking.event_time
            booking.event_date = event_date
            booking.event_end_date = event_end_date
            booking.event_time = event_time
            booking.status = status
            booking.notes = notes
            booking.save(update_fields=[
                'event_date', 'event_end_date', 'event_time', 'status', 'notes', 'updated_at',
            ])

            quote = booking.quotation
            if quote:
                _sync_quotation_event_date_note(
                    quote,
                    event_date,
                    event_time,
                    booking.location_text or '',
                    event_end_date,
                )

            messages.success(
                request,
                'Evento actualizado: '
                + _format_event_when(old_date, old_end, old_time)
                + ' → '
                + _format_event_when(event_date, event_end_date, event_time)
                + '.',
            )

            try:
                wa_ok = bool(_notify_wa_combo_booking(booking, request=request, event='actualizado'))
                if not wa_ok:
                    messages.warning(
                        request,
                        'La fecha se guardó, pero no se pudo notificar a WhatsApp.',
                    )
            except Exception:
                logger.exception('Error notificando WA al actualizar agenda de combo')
                messages.warning(
                    request,
                    'La fecha se guardó, pero no se pudo notificar a WhatsApp.',
                )

            if next_url and next_url.startswith('/'):
                return redirect(next_url)
            if quote:
                return redirect('store:quotation_detail', quotation_id=quote.id)
            return redirect('store:inventory_combo_detail', combo_id=booking.combo_id)
        except ValidationError as e:
            messages.error(request, str(getattr(e, 'message', e)))
        except Exception:
            logger.exception('Error editando agenda de combo')
            messages.error(request, 'No se pudo guardar la fecha del evento.')

    portfolio_combo = get_event_portfolio_combo()
    return render(request, 'store/inventory/combo_booking_edit.html', {
        'booking': booking,
        'combo': booking.combo,
        'is_event_portfolio': bool(
            portfolio_combo and booking.combo_id == portfolio_combo.id
        ),
        'quote': booking.quotation,
        'next_url': next_url,
        'status_choices': ComboBooking.STATUS_CHOICES,
    })


@staff_member_required
def inventory_combo_delete(request, combo_id):
    combo = get_object_or_404(RentalCombo, id=combo_id)
    if request.method == 'POST':
        name = combo.name
        combo.delete()
        messages.success(request, f'Combo «{name}» eliminado.')
        return redirect('store:inventory_dashboard')
    return render(request, 'store/inventory/combo_confirm_delete.html', {'combo': combo})


@staff_member_required
def inventory_combo_toggle_available(request, combo_id):
    combo = get_object_or_404(RentalCombo, id=combo_id)
    combo.available = not combo.available
    combo.save(update_fields=['available', 'updated_at'])
    messages.success(
        request,
        f'Combo «{combo.name}» ahora {"disponible" if combo.available else "no disponible"}.',
    )
    next_url = request.GET.get('next') or reverse('store:inventory_packages')
    if next_url == 'dashboard':
        next_url = reverse('store:inventory_packages')
    elif next_url == 'paquetes':
        next_url = reverse('store:inventory_packages')
    return redirect(next_url)


@staff_member_required
def inventory_combo_product_price(request):
    """AJAX: costo de compra sugerido al elegir producto o categoría."""
    product_id = request.GET.get('product_id')
    category_id = request.GET.get('category_id')
    if category_id:
        category = get_object_or_404(Category, id=category_id)
        cost = _default_unit_cost_for_category(category)
        count = Product.objects.filter(category=category, available=True).count()
        return JsonResponse({
            'ok': True,
            'unit_cost': float(cost),
            'category_name': category.name,
            'product_count': count,
        })
    product = get_object_or_404(Product, id=product_id)
    cost = _default_unit_cost_for_product(product)
    return JsonResponse({
        'ok': True,
        'unit_cost': float(cost),
        'unit_price': float(product.price or 0),
        'product_name': product.name,
        'product_type': product.product_type,
        'purchase_cost': float(product.purchase_cost or 0),
    })


def _parse_booking_extras_from_post(request) -> list:
    """Extras / variantes adicionales en el formulario de agendar combo."""
    types = request.POST.getlist('extra_type')
    product_ids = request.POST.getlist('extra_product_id')
    category_ids = request.POST.getlist('extra_category_id')
    custom_names = request.POST.getlist('extra_custom_name')
    quantities = request.POST.getlist('extra_quantity')
    unit_prices = request.POST.getlist('extra_unit_price')
    notes_list = request.POST.getlist('extra_notes')

    n = max(len(types), len(product_ids), len(category_ids), len(custom_names), len(quantities), len(unit_prices))
    extras = []
    for i in range(n):
        etype = (types[i] if i < len(types) else 'custom') or 'custom'
        try:
            qty = max(1, int(quantities[i] if i < len(quantities) else 1 or 1))
        except (TypeError, ValueError):
            qty = 1
        try:
            price = Decimal(str(unit_prices[i] if i < len(unit_prices) else '0').replace(',', '.') or '0')
        except Exception:
            price = Decimal('0.00')
        if price < 0:
            price = Decimal('0.00')
        note = (notes_list[i] if i < len(notes_list) else '') or ''
        product = None
        category = None
        custom_name = ''
        if etype == 'inventory':
            pid = product_ids[i] if i < len(product_ids) else ''
            if not pid:
                continue
            product = Product.objects.filter(id=pid).first()
            if not product:
                continue
        elif etype == 'category':
            cid = category_ids[i] if i < len(category_ids) else ''
            if not cid:
                continue
            category = Category.objects.filter(id=cid).first()
            if not category:
                continue
        else:
            custom_name = (custom_names[i] if i < len(custom_names) else '') or ''
            custom_name = custom_name.strip()
            if not custom_name:
                continue
        extras.append({
            'type': etype,
            'product': product,
            'category': category,
            'custom_name': custom_name,
            'quantity': qty,
            'unit_price': price,
            'notes': note.strip()[:255],
            'order': i,
        })
    return extras


def _default_schedule_unit_price(item: RentalComboItem) -> Decimal:
    """Referencia de costo (compra), no precio de venta. Solo informativo."""
    return Decimal(str(item.unit_cost or 0))


def _resolve_combo_lines_for_schedule(request, combo: RentalCombo) -> list:
    """
    Resuelve cada elemento del combo para la agenda.
    Si is_modifiable: permite cambiar tipo/producto/cantidad.
    El cobro NO usa valor unitario por ítem: va en el precio del paquete.
    Retorna lista de dicts con product/qty para inventario (unit_price siempre 0).
    """
    lines = []
    for item in combo.items.all():
        modifiable = bool(item.is_modifiable)
        prefix = f'item_{item.id}_'

        # Cantidad
        if modifiable:
            try:
                qty = max(1, int((request.POST.get(prefix + 'qty') or item.quantity or 1)))
            except (TypeError, ValueError):
                qty = item.quantity or 1
        else:
            qty = item.quantity or 1

        # Tipo / producto
        if modifiable:
            etype = (request.POST.get(prefix + 'type') or '').strip()
            if etype not in ('inventory', 'category', 'custom'):
                if item.is_inventory_item:
                    etype = 'inventory'
                elif item.is_category_item:
                    etype = 'category'
                else:
                    etype = 'custom'
        else:
            if item.is_inventory_item:
                etype = 'inventory'
            elif item.is_category_item:
                etype = 'category'
            else:
                etype = 'custom'

        product = None
        category = None
        custom_name = ''
        rental_price = item.rental_price if item.rental_price_id else None
        # Incluidos en el paquete: sin cobro por línea
        unit_price = Decimal('0.00')

        if etype == 'inventory':
            if modifiable:
                pid = (request.POST.get(prefix + 'product') or '').strip()
                product = Product.objects.filter(id=pid).first() if pid else None
                if not product:
                    product = item.product
            else:
                product = item.product
            if not product:
                raise ValidationError(f'Falta producto en «{item.display_name}».')
        elif etype == 'category':
            if modifiable:
                cid = (request.POST.get(prefix + 'category') or '').strip()
                category = Category.objects.filter(id=cid).first() if cid else item.category
            else:
                category = item.category
            if not category:
                raise ValidationError(f'Falta categoría en «{item.display_name}».')

            # Una selección por unidad: item_{id}_slot_product repetido N veces
            pick_ids = [
                (pid or '').strip()
                for pid in request.POST.getlist(prefix + 'slot_product')
            ]
            if not pick_ids:
                legacy = (request.POST.get(f'slot_{item.id}_product') or '').strip()
                if legacy:
                    pick_ids = [legacy]

            while len(pick_ids) < qty:
                pick_ids.append('')
            pick_ids = pick_ids[:qty]

            candidates = list(
                Product.objects.filter(category_id=category.id, available=True)
                .order_by('-stock', 'name')
            )
            if not candidates:
                raise ValidationError(
                    f'No hay producto disponible para «{category.name}».'
                )

            used: dict[int, int] = {}
            resolved_products: list = []

            def _next_auto():
                ranked = sorted(
                    candidates,
                    key=lambda p: (
                        0 if getattr(p, 'product_type', '') == 'rental' else 1,
                        -max(0, int(p.stock or 0) - used.get(p.id, 0)),
                        p.name,
                    ),
                )
                for p in ranked:
                    free = max(0, int(p.stock or 0) - used.get(p.id, 0))
                    if free > 0 or used.get(p.id, 0) == 0:
                        return p
                return ranked[0] if ranked else None

            for pid in pick_ids:
                product = None
                if pid:
                    product = next((p for p in candidates if str(p.id) == str(pid)), None)
                    if product is None:
                        product = Product.objects.filter(id=pid, category_id=category.id).first()
                if not product:
                    product = _next_auto()
                if not product:
                    raise ValidationError(
                        f'No hay suficientes productos en «{category.name}» para la cantidad {qty}.'
                    )
                used[product.id] = used.get(product.id, 0) + 1
                resolved_products.append(product)

            from collections import Counter
            counts = Counter(p.id for p in resolved_products)
            product_by_id = {p.id: p for p in resolved_products}
            for pid, count in counts.items():
                lines.append({
                    'item': item,
                    'type': etype,
                    'product': product_by_id[pid],
                    'category': category,
                    'custom_name': '',
                    'quantity': count,
                    'unit_price': unit_price,
                    'rental_price': None,
                })
            continue
        else:
            if modifiable:
                custom_name = (request.POST.get(prefix + 'custom_name') or '').strip() or (item.custom_name or 'Extra')
            else:
                custom_name = (item.custom_name or '').strip() or 'Extra'

        lines.append({
            'item': item,
            'type': etype,
            'product': product,
            'category': category,
            'custom_name': custom_name,
            'quantity': qty,
            'unit_price': unit_price,
            'rental_price': rental_price,
        })
    return lines


@staff_member_required
def inventory_combo_schedule(request, combo_id):
    """El formulario de agendar evento ya no se usa."""
    return redirect('store:inventory_combo_detail', combo_id=combo_id)


def quotation(request):
    """Vista de cotización - permite seleccionar productos y generar cotización"""
    # Iniciar cotización limpia (sale del modo edición)
    if request.method == 'GET' and request.GET.get('nueva') == '1':
        _clear_quotation_edit_session(request)
        return redirect('store:quotation')

    quotation_items = []
    total = Decimal('0.00')
    editing_quote = None
    editing_id = request.session.get('editing_quotation_id')
    if editing_id:
        try:
            editing_quote = Quotation.objects.filter(id=int(editing_id)).first()
        except (TypeError, ValueError):
            editing_quote = None
        if not editing_quote or not _quotation_can_edit(editing_quote):
            request.session.pop('editing_quotation_id', None)
            editing_quote = None
            editing_id = None
    
    # Si hay sesión de cotización, úsala como base (AJAX)
    session_quote = _get_quote_session(request)
    line_image_urls = _quote_line_image_urls(session_quote)
    if session_quote:
        for line_key, entry in session_quote.items():
            try:
                if _is_custom_quote_key(line_key):
                    custom = _normalize_custom_quote_entry(entry)
                    qty = custom['qty']
                    list_unit = Decimal(str(custom['unit_price']))
                    price = _custom_unit_after_discount(
                        list_unit,
                        discount_type=custom['discount_type'],
                        discount_value=custom['discount_value'],
                    )
                    subtotal = price * qty
                    total += subtotal
                    custom_urls = line_image_urls.get(custom.get('image_item_id')) or []
                    if not custom_urls and custom.get('source_image'):
                        src_url = _storage_file_url(custom.get('source_image'))
                        custom_urls = [src_url] if src_url else []
                    quotation_items.append({
                        'product': None,
                        'is_custom': True,
                        'line_key': line_key,
                        'display_name': custom['name'],
                        'period_label': '',
                        'quantity': qty,
                        'discount_type': custom['discount_type'],
                        'discount_value': custom['discount_value'],
                        'discount_percent': custom['discount_percent'],
                        'rental_price_id': None,
                        'list_unit_price': list_unit,
                        'unit_price': price,
                        'subtotal': subtotal,
                        'line_image_urls': custom_urls,
                        'flavor_names': custom.get('flavor_names') or [],
                        'flavor_images': custom.get('flavor_images') or [],
                        'flavors': custom.get('flavors') or [],
                    })
                    continue

                product_id, rental_from_key = _parse_quote_line_key(line_key)
                # En edición permitir productos aunque ya no estén "available"
                product_qs = Product.objects.select_related('category')
                if editing_quote:
                    product = product_qs.get(id=product_id)
                else:
                    product = product_qs.get(id=product_id, available=True)
                entry = _normalize_quote_entry(entry)
                qty = entry['qty']
                rental_price_id = entry.get('rental_price_id') or rental_from_key
                list_unit = _quote_base_unit_price(product, rental_price_id=rental_price_id)
                price = _quote_unit_price(
                    product,
                    discount_value=entry.get('discount_value', entry.get('discount_percent', 0)),
                    discount_type=entry.get('discount_type', 'percent'),
                    rental_price_id=rental_price_id,
                )
                subtotal = price * qty
                total += subtotal
                period_label = ''
                display_name = product.name
                if rental_price_id:
                    tariff = ProductRentalPrice.objects.filter(
                        id=rental_price_id, product_id=product.id, is_active=True
                    ).first()
                    if tariff:
                        period_label = tariff.get_period_type_display()
                        display_name = f'{product.name} · {period_label}'
                quotation_items.append({
                    'product': product,
                    'is_custom': False,
                    'line_key': line_key,
                    'display_name': display_name,
                    'period_label': period_label,
                    'quantity': qty,
                    'discount_type': entry.get('discount_type', 'percent'),
                    'discount_value': entry.get('discount_value', entry.get('discount_percent', 0)),
                    'discount_percent': entry.get('discount_percent', 0),
                    'rental_price_id': rental_price_id,
                    'list_unit_price': list_unit,
                    'unit_price': price,
                    'subtotal': subtotal,
                    'line_image_urls': line_image_urls.get(entry.get('image_item_id')) or [],
                })
            except (Product.DoesNotExist, ValueError, TypeError):
                continue

    # Obtener productos seleccionados desde GET o POST (fallback/compat)
    if request.method == 'POST':
        form = QuotationForm(request.POST)
        # Para "Generar", la fuente de verdad es la sesión (AJAX).
        session_quote = _get_quote_session(request)
        product_ids = list(session_quote.keys())
        
        valid_client = True
        if form.is_valid() and product_ids:
            # Resolver cliente: existente o no registrado
            selected_client = form.cleaned_data.get('existing_client')
            unregistered = bool(form.cleaned_data.get('unregistered_client'))

            client_document = ''
            if selected_client and not unregistered:
                client_name = selected_client.get_full_name() or selected_client.username
                client_email = selected_client.email or ''
                client_phone = ''
                client_kind = 'natural'
                client_departamento = ''
                client_city = ''
                try:
                    profile = getattr(selected_client, 'profile', None)
                    if profile:
                        client_phone = (profile.phone or '').strip()
                        client_document = (getattr(profile, 'document_number', '') or '').strip()
                        if (profile.client_type or '') in ('natural', 'empresa'):
                            client_kind = profile.client_type
                        client_departamento = (profile.departamento or '').strip()
                        client_city = (profile.city or '').strip()
                        if (not client_departamento or not client_city) and profile.default_shipping_address_id:
                            addr = profile.default_shipping_address
                            if addr:
                                client_departamento = client_departamento or (addr.departamento or '').strip()
                                client_city = client_city or (addr.city or '').strip()
                except Exception:
                    pass
                if client_kind == 'empresa' and not client_document:
                    messages.error(
                        request,
                        'Este cliente es empresa y no tiene NIT en su ficha. Agrégalo en Clientes o cotiza como no registrado.',
                    )
                    valid_client = False
            else:
                client_name = (form.cleaned_data.get('client_name') or '').strip()
                client_email = (form.cleaned_data.get('client_email') or '').strip()
                client_phone = (form.cleaned_data.get('client_phone') or '').strip()
                client_kind = (form.cleaned_data.get('client_kind') or '').strip()
                client_document = (form.cleaned_data.get('client_document') or '').strip()
                client_departamento = (form.cleaned_data.get('client_departamento') or '').strip()
                client_city = (form.cleaned_data.get('client_city') or '').strip()
                if not client_kind:
                    messages.error(request, 'Selecciona Persona natural o Empresa.')
                    valid_client = False
                if not client_name:
                    messages.error(request, 'Para cliente no registrado debes llenar el nombre.')
                    valid_client = False
                if client_kind == 'empresa' and not client_document:
                    messages.error(request, 'Para empresa el NIT es obligatorio.')
                    valid_client = False
                if not client_email:
                    messages.error(request, 'Para cliente no registrado el correo es obligatorio.')
                    valid_client = False
                if not client_phone:
                    messages.error(request, 'Para cliente no registrado el teléfono es obligatorio.')
                    valid_client = False
                if not client_departamento or not client_city:
                    messages.error(request, 'Para cliente no registrado selecciona Departamento y Ciudad.')
                    valid_client = False

        if form.is_valid() and product_ids and valid_client:
            image_errors = _quote_line_image_errors(request, session_quote)
            if image_errors:
                for err in dict.fromkeys(image_errors):
                    messages.error(request, err)
                valid_client = False

        schedule_now = (request.POST.get('schedule_now') or '').strip().lower() in (
            '1', 'on', 'true', 'yes',
        )
        schedule_data = None
        if form.is_valid() and product_ids and valid_client and schedule_now:
            try:
                schedule_data = _parse_quote_schedule_fields(request.POST)
            except ValidationError as e:
                messages.error(request, str(getattr(e, 'message', e)))
                valid_client = False

        if form.is_valid() and product_ids and valid_client:
            is_update = bool(editing_quote and _quotation_can_edit(editing_quote))
            if is_update and editing_quote.stock_deducted:
                _restore_stock_for_quotation(editing_quote)

            if is_update:
                quotation_obj = editing_quote
                quotation_obj.existing_client = selected_client if (selected_client and not unregistered) else None
                quotation_obj.client_kind = client_kind or 'existing'
                quotation_obj.client_name = client_name or ''
                quotation_obj.client_email = client_email or ''
                quotation_obj.client_phone = client_phone or ''
                quotation_obj.client_document = client_document or ''
                quotation_obj.client_departamento = client_departamento or ''
                quotation_obj.client_city = client_city or ''
                quotation_obj.notes = form.cleaned_data.get('notes', '') or ''
                quotation_obj.total = Decimal('0.00')
                quotation_obj.save()
                previous_line_images = {}
                for row in QuotationItemImage.objects.filter(
                    item__quotation=quotation_obj
                ).order_by('sort_order', 'id'):
                    if row.image:
                        previous_line_images.setdefault(row.item_id, []).append(row.image.name)
                quotation_obj.items.all().delete()
            else:
                previous_line_images = {}
                # Crear cotización en BD (registro)
                quotation_obj = Quotation.objects.create(
                    created_by=request.user if request.user.is_authenticated else None,
                    existing_client=selected_client if (selected_client and not unregistered) else None,
                    client_kind=client_kind or 'existing',
                    client_name=client_name or '',
                    client_email=client_email or '',
                    client_phone=client_phone or '',
                    client_document=client_document or '',
                    client_departamento=client_departamento or '',
                    client_city=client_city or '',
                    notes=form.cleaned_data.get('notes', '') or '',
                    total=Decimal('0.00'),
                )

            running_total = Decimal('0.00')
            for line_key, entry in session_quote.items():
                if _is_custom_quote_key(line_key):
                    custom = _normalize_custom_quote_entry(entry)
                    qty = custom['qty']
                    list_unit = Decimal(str(custom['unit_price']))
                    price = _custom_unit_after_discount(
                        list_unit,
                        discount_type=custom['discount_type'],
                        discount_value=custom['discount_value'],
                    )
                    item = QuotationItem.objects.create(
                        quotation=quotation_obj,
                        product=None,
                        custom_name=custom['name'],
                        quantity=qty,
                        unit_price=price,
                        list_unit_price=list_unit,
                        subtotal=price * qty,
                    )
                    _attach_quotation_line_images(
                        request,
                        item,
                        line_key,
                        custom.get('image_item_id'),
                        previous_line_images,
                        source_image=custom.get('source_image') or '',
                    )
                    running_total += item.subtotal
                    continue
                try:
                    product_id, rental_from_key = _parse_quote_line_key(line_key)
                    if is_update:
                        product = Product.objects.get(id=product_id)
                    else:
                        product = Product.objects.get(id=product_id, available=True)
                except (Product.DoesNotExist, ValueError, TypeError):
                    continue
                entry = _normalize_quote_entry(entry)
                qty = entry['qty']
                rental_price_id = entry.get('rental_price_id') or rental_from_key
                list_unit = _quote_base_unit_price(product, rental_price_id=rental_price_id)
                price = _quote_unit_price(
                    product,
                    discount_value=entry.get('discount_value', entry.get('discount_percent', 0)),
                    discount_type=entry.get('discount_type', 'percent'),
                    rental_price_id=rental_price_id,
                )
                rental_obj = None
                if rental_price_id:
                    rental_obj = ProductRentalPrice.objects.filter(
                        id=rental_price_id, product_id=product.id
                    ).first()
                item = QuotationItem.objects.create(
                    quotation=quotation_obj,
                    product=product,
                    quantity=qty,
                    unit_price=price,
                    list_unit_price=list_unit,
                    rental_price=rental_obj,
                    subtotal=price * qty,
                )
                _attach_quotation_line_images(
                    request, item, line_key, entry.get('image_item_id'), previous_line_images,
                )
                running_total += item.subtotal

            quotation_obj.total = running_total
            quotation_obj.save(update_fields=['total', 'updated_at'])

            # Sabores elegidos en paquetes del portafolio → notas
            collected_flavors = []
            for _lk, _entry in session_quote.items():
                if not _is_custom_quote_key(_lk):
                    continue
                custom_flavors = _normalize_custom_quote_entry(_entry).get('flavor_names') or []
                for fname in custom_flavors:
                    if fname not in collected_flavors:
                        collected_flavors.append(fname)
            if collected_flavors:
                _sync_quotation_flavor_notes(quotation_obj, collected_flavors)

            if is_update and quotation_obj.order_status in _stock_commit_statuses():
                _deduct_stock_for_quotation(quotation_obj)

            scheduled_ok = False
            if schedule_data is not None:
                try:
                    booking, created_booking = _create_or_update_quotation_booking(
                        request, quotation_obj, schedule_data,
                    )
                    scheduled_ok = True
                    when = _format_event_when(
                        schedule_data['event_date'],
                        schedule_data.get('event_end_date'),
                        schedule_data.get('event_time'),
                    )
                    messages.success(
                        request,
                        ('Evento agendado' if created_booking else 'Agenda actualizada')
                        + f' el {when} en el Portafolio de eventos.',
                    )
                    try:
                        wa_ok = bool(
                            _notify_wa_combo_booking(
                                booking,
                                request=request,
                                event='nuevo' if created_booking else 'actualizado',
                            )
                        )
                        if not wa_ok:
                            messages.warning(
                                request,
                                'La cotización quedó lista, pero no se pudo notificar la agenda a WhatsApp.',
                            )
                    except Exception:
                        logger.exception(
                            'Error notificando WA al agendar desde builder COT-%s',
                            quotation_obj.id,
                        )
                        messages.warning(
                            request,
                            'La cotización quedó lista, pero no se pudo notificar la agenda a WhatsApp.',
                        )
                except ValidationError as e:
                    messages.warning(
                        request,
                        f'Cotización guardada, pero no se pudo agendar: {getattr(e, "message", e)}',
                    )
                except Exception:
                    logger.exception('Error agendando desde builder COT-%s', quotation_obj.id)
                    messages.warning(
                        request,
                        'Cotización guardada, pero no se pudo agendar el evento. Revisa el checklist de agenda e intenta de nuevo.',
                    )

            # Limpiar sesión de cotización / edición
            _clear_quotation_edit_session(request)

            if is_update:
                messages.success(request, f'Cotización #{quotation_obj.id} actualizada correctamente.')
                return redirect('store:quotation_detail', quotation_id=quotation_obj.id)
            _notify_wa_new_quotation(
                quotation_obj,
                source=f'Staff · {(request.user.get_full_name() or request.user.username) if request.user.is_authenticated else "Manager"}',
                request=request,
            )
            messages.success(
                request,
                f'Cotización #{quotation_obj.id} generada'
                + (' y agendada.' if scheduled_ok else ' exitosamente.'),
            )
            return redirect(
                reverse('store:quotation_detail', kwargs={'quotation_id': quotation_obj.id}) + '?enviar_wa=1'
            )
    else:
        initial = {}
        if editing_quote:
            has_existing = bool(editing_quote.existing_client_id)
            initial = {
                'existing_client': editing_quote.existing_client_id,
                'unregistered_client': not has_existing,
                'client_kind': editing_quote.client_kind if editing_quote.client_kind in ('natural', 'empresa') else 'natural',
                'client_name': editing_quote.client_name or '',
                'client_document': editing_quote.client_document or '',
                'client_email': editing_quote.client_email or '',
                'client_phone': editing_quote.client_phone or '',
                'client_departamento': editing_quote.client_departamento or '',
                'client_city': editing_quote.client_city or '',
                'notes': editing_quote.notes or '',
            }
        form = QuotationForm(initial=initial)
        # Obtener productos desde GET (pueden venir desde la lista de productos)
        # Soporta "productId" o "productId:rentalPriceId"
        product_ids = request.GET.getlist('products')
        session_quote = _get_quote_session(request)

        seen = set()
        unique_line_keys = []
        for raw in product_ids:
            product_id, rental_price_id = _parse_quote_line_key(raw)
            if product_id is None:
                continue
            if rental_price_id:
                key = f'{product_id}:{rental_price_id}'
            else:
                # Producto alquiler sin tarifa: no agregar precio catálogo solo;
                # el usuario elige tarifas en el panel.
                try:
                    prod = Product.objects.only('id', 'product_type').get(id=product_id, available=True)
                    if prod.is_rental:
                        continue
                except Product.DoesNotExist:
                    continue
                key = str(product_id)
            if key not in seen:
                seen.add(key)
                unique_line_keys.append((key, product_id, rental_price_id))

        for key, product_id, rental_price_id in unique_line_keys:
            try:
                product = Product.objects.get(id=product_id, available=True)
                if rental_price_id and not ProductRentalPrice.objects.filter(
                    id=rental_price_id, product_id=product_id, is_active=True
                ).exists():
                    continue
                already = any(it.get('line_key') == key for it in quotation_items)
                if already or key in session_quote:
                    continue
                list_unit = _quote_base_unit_price(product, rental_price_id=rental_price_id)
                period_label = ''
                display_name = product.name
                if rental_price_id:
                    tariff = ProductRentalPrice.objects.filter(id=rental_price_id).first()
                    if tariff:
                        period_label = tariff.get_period_type_display()
                        display_name = f'{product.name} · {period_label}'
                quotation_items.append({
                    'product': product,
                    'line_key': key,
                    'display_name': display_name,
                    'period_label': period_label,
                    'quantity': 1,
                    'discount_type': 'percent',
                    'discount_value': 0.0,
                    'discount_percent': 0.0,
                    'rental_price_id': rental_price_id,
                    'list_unit_price': list_unit,
                    'unit_price': list_unit,
                    'subtotal': list_unit,
                    'line_image_urls': [],
                })
                total += list_unit
                session_quote[key] = {
                    'qty': 1,
                    'discount_type': 'percent',
                    'discount_value': 0.0,
                    'discount_percent': 0.0,
                    'rental_price_id': rental_price_id,
                }
            except (Product.DoesNotExist, ValueError, TypeError):
                continue
        request.session['quotation'] = session_quote
        request.session.modified = True
 
    # Excluir solo productos NO alquiler ya agregados (alquiler permite varias tarifas)
    selected_product_ids = []
    selected_line_keys = set(session_quote.keys()) if session_quote else set()
    for item in quotation_items:
        product = item.get('product')
        if not product or item.get('is_custom'):
            continue
        if item.get('rental_price_id'):
            continue
        selected_product_ids.append(product.id)
    if selected_product_ids:
        all_products = (
            Product.objects.filter(available=True)
            .exclude(id__in=selected_product_ids)
            .select_related('category')
            .prefetch_related(
                Prefetch(
                    'rental_prices',
                    queryset=ProductRentalPrice.objects.filter(is_active=True).order_by('order', 'period_type'),
                )
            )
            .order_by('category__name', 'name')
        )
    else:
        all_products = (
            Product.objects.filter(available=True)
            .select_related('category')
            .prefetch_related(
                Prefetch(
                    'rental_prices',
                    queryset=ProductRentalPrice.objects.filter(is_active=True).order_by('order', 'period_type'),
                )
            )
            .order_by('category__name', 'name')
        )
    products_by_category = {}
    for product in all_products:
        category_name = product.category.name
        if category_name not in products_by_category:
            products_by_category[category_name] = []
        products_by_category[category_name].append(product)
    
    # Obtener todas las categorías para el selector
    categories = Category.objects.filter(products__available=True).distinct().order_by('name')
    
    clients = User.objects.filter(is_staff=False).order_by('first_name', 'last_name', 'username')

    # Prefill agenda (checkbox) — POST fallido, booking existente o nota "Fecha evento"
    schedule_defaults = {
        'enabled': False,
        'event_date': '',
        'event_end_date': '',
        'event_time': '',
        'location_text': '',
        'maps_url': '',
        'notes': '',
        'has_booking': False,
    }
    if request.method == 'POST':
        schedule_defaults['enabled'] = (request.POST.get('schedule_now') or '').strip().lower() in (
            '1', 'on', 'true', 'yes',
        )
        schedule_defaults['event_date'] = (request.POST.get('event_date') or '').strip()
        schedule_defaults['event_end_date'] = (request.POST.get('event_end_date') or '').strip()
        schedule_defaults['event_time'] = (request.POST.get('event_time') or '').strip()
        schedule_defaults['location_text'] = (request.POST.get('location_text') or '').strip()
        schedule_defaults['maps_url'] = (request.POST.get('maps_url') or '').strip()
        schedule_defaults['notes'] = (request.POST.get('schedule_notes') or '').strip()
    elif editing_quote:
        existing_booking = None
        try:
            existing_booking = editing_quote.combo_booking
        except ComboBooking.DoesNotExist:
            existing_booking = None
        if existing_booking:
            schedule_defaults['enabled'] = True
            schedule_defaults['has_booking'] = True
            schedule_defaults['event_date'] = (
                existing_booking.event_date.isoformat() if existing_booking.event_date else ''
            )
            schedule_defaults['event_end_date'] = (
                existing_booking.event_end_date.isoformat()
                if existing_booking.spans_multiple_days and existing_booking.event_end_date
                else ''
            )
            schedule_defaults['event_time'] = (
                existing_booking.event_time.strftime('%H:%M') if existing_booking.event_time else ''
            )
            schedule_defaults['location_text'] = existing_booking.location_text or ''
            schedule_defaults['maps_url'] = existing_booking.maps_url or ''
            schedule_defaults['notes'] = existing_booking.notes or ''
        else:
            from datetime import datetime as _dt_sched
            notes_src = editing_quote.notes or ''
            m_sched = _FECHA_EVENTO_NOTE_RE.search(notes_src)
            if m_sched:
                try:
                    schedule_defaults['event_date'] = _dt_sched.strptime(
                        m_sched.group(1), '%d/%m/%Y'
                    ).date().isoformat()
                except ValueError:
                    pass
                if m_sched.group(2):
                    schedule_defaults['event_time'] = m_sched.group(2)
                if m_sched.group(3):
                    try:
                        schedule_defaults['event_end_date'] = _dt_sched.strptime(
                            m_sched.group(3), '%d/%m/%Y'
                        ).date().isoformat()
                    except ValueError:
                        pass

    context = {
        'form': form,
        'quotation_items': quotation_items,
        'selected_line_keys': selected_line_keys,
        'selected_line_keys_json': json.dumps(sorted(selected_line_keys)),
        'total': total,
        'all_products': all_products,
        'products_by_category': products_by_category,
        'categories': categories,
        'clients': clients,
        'editing_quote': editing_quote,
        'schedule_defaults': schedule_defaults,
        'can_schedule_portfolio': bool(get_event_portfolio_combo()),
        'portfolio_packages': [
            {
                'id': obj.id,
                'title': obj.title,
                'description': obj.description,
                'machine_name': obj.machine.name if obj.machine_id else '',
                'tank_count': _machine_tank_count(obj.machine.name if obj.machine_id else ''),
                'price_label': obj.price_label or _format_portfolio_price_label(obj.price_total),
                'price': _portfolio_unit_price(obj),
                'image_url': obj.image.url if obj.image else '',
            }
            for obj in PortfolioPackage.objects.filter(is_active=True).select_related('machine')
        ],
        'portfolio_addons': [
            {
                'id': obj.id,
                'title': obj.title,
                'description': obj.description,
                'price_label': obj.price_label or _format_portfolio_price_label(obj.price_total),
                'price': _portfolio_unit_price(obj),
                'image_url': obj.image.url if obj.image else '',
            }
            for obj in PortfolioAddon.objects.filter(is_active=True)
        ],
        'portfolio_flavor_groups': _portfolio_base_flavor_groups(),
    }
    return render(request, 'store/quotation.html', context)


@staff_member_required
@xframe_options_sameorigin
def quotation_edit(request, quotation_id):
    """Carga una cotización existente en el builder para modificarla."""
    quote = get_object_or_404(
        Quotation.objects.prefetch_related('items__product', 'items__rental_price'),
        id=quotation_id,
    )
    if not _quotation_can_edit(quote):
        messages.error(
            request,
            'Esta cotización no se puede modificar (cerrada, cancelada o ya pagada).',
        )
        return redirect('store:quotation_detail', quotation_id=quote.id)

    _load_quotation_into_session(request, quote)
    messages.info(
        request,
        f'Editando cotización #{quote.id}. Guarda los cambios cuando termines.',
    )
    return redirect('store:quotation')


@staff_member_required
def quotation_edit_cancel(request, quotation_id):
    """Cancela la edición en curso y vuelve al detalle."""
    editing_id = request.session.get('editing_quotation_id')
    try:
        editing_id = int(editing_id) if editing_id is not None else None
    except (TypeError, ValueError):
        editing_id = None
    if editing_id == quotation_id:
        _clear_quotation_edit_session(request)
    return redirect('store:quotation_detail', quotation_id=quotation_id)


def _quotation_list_base_qs(request):
    """Queryset filtrado + anotaciones ligeras para el registro de cotizaciones."""
    from django.db.models import Exists, OuterRef, Subquery, Value, DecimalField
    from django.db.models.functions import Coalesce

    quotes = Quotation.objects.select_related('existing_client', 'created_by').order_by('-created_at')
    rental_lines = QuotationItem.objects.filter(
        quotation_id=OuterRef('pk'),
        product__product_type='rental',
    )
    payment_rows = QuotationPayment.objects.filter(quotation_id=OuterRef('pk'))
    payments_sum_sq = (
        QuotationPayment.objects.filter(quotation_id=OuterRef('pk'))
        .values('quotation_id')
        .annotate(s=Sum('amount'))
        .values('s')[:1]
    )
    quotes = quotes.annotate(
        includes_rental=Exists(rental_lines),
        has_payment_record=Exists(payment_rows),
        payments_sum=Coalesce(
            Subquery(payments_sum_sq),
            Value(Decimal('0.00')),
            output_field=DecimalField(max_digits=14, decimal_places=2),
        ),
    )

    client_search = (request.GET.get('cliente') or '').strip()
    if client_search:
        quotes = quotes.filter(
            Q(client_name__icontains=client_search) | Q(client_email__icontains=client_search)
        )

    manager_id = request.GET.get('manager')
    if manager_id:
        try:
            quotes = quotes.filter(created_by_id=int(manager_id))
        except ValueError:
            pass

    order_filter = (request.GET.get('pedido') or '').strip()
    if order_filter and order_filter in dict(Quotation.ORDER_STATUS_CHOICES):
        quotes = quotes.filter(order_status=order_filter)

    return quotes, client_search, manager_id, order_filter


def _quotation_list_attach_payment_totals(items, *, paid_statuses):
    """Evita N+1 de amount_paid/remaining_balance usando payments_sum anotado."""
    paid_set = set(paid_statuses)
    for q in items:
        total = Decimal(str(q.total or 0))
        if q.order_status in paid_set:
            paid = total
        else:
            paid = Decimal(str(getattr(q, 'payments_sum', None) or 0))
            if paid <= 0 and q.partial_payment_amount is not None:
                paid = Decimal(str(q.partial_payment_amount))
        written = Decimal(str(getattr(q, 'written_off_amount', 0) or 0))
        rem = total - paid - written
        q.list_amount_paid = paid
        q.list_written_off_amount = written
        q.list_remaining_balance = rem if rem > 0 else Decimal('0.00')
    return items


def _quotation_list_build_sections(quotes, *, limit=80):
    """Arma las 4 secciones del registro (con tope por sección para respuesta rápida)."""
    paid_statuses = list(_fully_paid_statuses())
    pending_statuses = ('aceptado', 'esperando_pago')
    other_statuses = ('sin_respuesta', 'rechazado', 'saldo_perdido')

    pending_qs = quotes.filter(order_status__in=pending_statuses)
    partial_qs = quotes.filter(order_status='pago_parcial')
    paid_qs = quotes.filter(order_status__in=paid_statuses)
    other_qs = quotes.filter(order_status__in=other_statuses)

    def _section(qs, *, is_partial=False):
        count = qs.count()
        # Aggregate totals in DB (no need to materialize all rows)
        total = qs.aggregate(s=Sum('total'))['s'] or Decimal('0.00')
        items = list(qs[:limit])
        _quotation_list_attach_payment_totals(items, paid_statuses=paid_statuses)
        data = {
            'items': items,
            'total': Decimal(str(total)),
            'count': count,
            'truncated': count > limit,
            'limit': limit,
        }
        if is_partial:
            paid_sum = sum((getattr(q, 'list_amount_paid', Decimal('0')) for q in items), Decimal('0.00'))
            remaining_sum = sum(
                (getattr(q, 'list_remaining_balance', Decimal('0')) for q in items),
                Decimal('0.00'),
            )
            # If truncated, fall back to DB-friendly estimate from partial_payment_amount
            if count > limit:
                agg = qs.aggregate(
                    paid_agg=Sum('partial_payment_amount'),
                    total_agg=Sum('total'),
                )
                paid_sum = Decimal(str(agg['paid_agg'] or 0))
                total_all = Decimal(str(agg['total_agg'] or 0))
                remaining_sum = total_all - paid_sum
                if remaining_sum < 0:
                    remaining_sum = Decimal('0.00')
            data['paid_total'] = paid_sum
            data['remaining_total'] = remaining_sum
        return data

    return {
        'pending': _section(pending_qs),
        'partial': _section(partial_qs, is_partial=True),
        'paid': _section(paid_qs),
        'other': _section(other_qs),
        'paid_statuses': paid_statuses,
        'pending_statuses': list(pending_statuses),
    }


@staff_member_required
def quotation_list(request):
    """
    Shell rápido del registro: filtros + skeletons.
    Las tablas se cargan por AJAX (quotation_ajax_list_sections).
    """
    client_search = (request.GET.get('cliente') or '').strip()
    manager_id = request.GET.get('manager')
    order_filter = (request.GET.get('pedido') or '').strip()

    manager_ids = (
        Quotation.objects.exclude(created_by_id__isnull=True)
        .values_list('created_by_id', flat=True)
        .distinct()
    )
    managers = User.objects.filter(id__in=manager_ids).order_by('username')

    empty = {'items': [], 'total': Decimal('0.00'), 'count': 0, 'truncated': False, 'limit': 80}

    return render(request, 'store/quotation_list.html', {
        'pending': empty,
        'partial': {**empty, 'paid_total': Decimal('0.00'), 'remaining_total': Decimal('0.00')},
        'paid': empty,
        'other': empty,
        'managers': managers,
        'filter_cliente': client_search,
        'filter_manager': manager_id,
        'filter_pedido': order_filter,
        'order_status_choices': Quotation.ORDER_STATUS_CHOICES,
        'paid_statuses': list(_fully_paid_statuses()),
        'pending_statuses': ['aceptado', 'esperando_pago'],
        'lazy_load_sections': True,
    })


@staff_member_required
def quotation_ajax_list_sections(request):
    """Devuelve HTML de las 4 secciones del registro + totales (carga diferida)."""
    from django.template.loader import render_to_string
    from store.templatetags.store_tags import pesos_colombianos

    quotes, client_search, manager_id, order_filter = _quotation_list_base_qs(request)
    built = _quotation_list_build_sections(quotes)
    ctx_common = {
        'order_status_choices': Quotation.ORDER_STATUS_CHOICES,
        'paid_statuses': built['paid_statuses'],
        'pending_statuses': built['pending_statuses'],
        'request': request,
    }

    def _money(value):
        return pesos_colombianos(value)

    sections_payload = {}
    for key in ('pending', 'partial', 'paid', 'other'):
        section = built[key]
        rows_html = render_to_string(
            'store/partials/quotation_list_section_rows.html',
            {
                **ctx_common,
                'section_key': key,
                'section': section,
                'empty_message': {
                    'pending': 'No hay cotizaciones confirmadas pendientes de pago.',
                    'partial': 'No hay cotizaciones con pago parcial.',
                    'paid': 'No hay cotizaciones con pago recibido.',
                    'other': 'No hay cotizaciones sin respuesta o rechazadas.',
                }.get(key, 'Sin registros.'),
            },
            request=request,
        )
        payload = {
            'html': rows_html,
            'count': section['count'],
            'total': _money(section['total']),
            'truncated': section.get('truncated', False),
            'limit': section.get('limit', 80),
        }
        if key == 'partial':
            payload['paid_total'] = _money(section.get('paid_total', 0))
            payload['remaining_total'] = _money(section.get('remaining_total', 0))
        if key == 'other':
            payload['show'] = section['count'] > 0
        sections_payload[key] = payload

    return JsonResponse({'ok': True, 'sections': sections_payload})

@staff_member_required
def quotation_wa_share(request, quotation_id):
    """Envía la cotización al cliente por la API WhatsApp (webhook n8n)."""
    q = get_object_or_404(Quotation.objects.select_related('existing_client'), id=quotation_id)
    next_url = request.POST.get('next') or request.GET.get('next') or reverse(
        'store:quotation_detail', kwargs={'quotation_id': q.id}
    )
    wants_json = (
        request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or 'application/json' in (request.headers.get('Accept') or '')
    )

    if request.method != 'POST':
        if wants_json:
            return JsonResponse({'ok': False, 'error': 'Método no permitido'}, status=405)
        return redirect(next_url)

    phone = _wa_normalize_phone(q.display_client_phone or q.client_phone or '')
    if not phone:
        err = 'Esta cotización no tiene un celular o usuario de WhatsApp válido.'
        if wants_json:
            return JsonResponse({'ok': False, 'error': err}, status=400)
        messages.error(request, err)
        return redirect(next_url)

    raw_iva = (request.POST.get('iva') or '').strip().lower()
    if raw_iva not in ('0', '1', 'no_iva', 'with_iva', 'sin', 'con', 'sin-iva', 'con-iva'):
        err = 'Elige si envías el PDF con IVA o sin IVA.'
        if wants_json:
            return JsonResponse({'ok': False, 'error': err}, status=400)
        messages.error(request, err)
        return redirect(next_url)
    iva_mode = _normalize_pdf_iva_mode('0' if raw_iva in ('0', 'no_iva', 'sin', 'sin-iva') else '1')

    message = _quotation_wa_share_message(q, request=request, iva_mode=iva_mode)
    pdf_bytes, pdf_err = _build_quotation_pdf_bytes(q, iva_mode=iva_mode, doc_type='cotizacion')
    if not pdf_bytes:
        err = pdf_err or 'No se pudo generar el PDF de la cotización.'
        if wants_json:
            return JsonResponse({'ok': False, 'error': err}, status=400)
        messages.error(request, err)
        return redirect(next_url)
    ok = _notify_whatsapp_n8n(
        message=message,
        phone=phone,
        request=request,
        pdf_bytes=pdf_bytes,
        pdf_filename=f'COT-{q.id}-{"con-iva" if iva_mode == "with_iva" else "sin-iva"}.pdf',
    )
    if ok:
        modo = 'con IVA' if iva_mode == 'with_iva' else 'sin IVA'
        msg = f'Cotización COT-{q.id} enviada por WhatsApp a {phone} ({modo}).'
        if wants_json:
            return JsonResponse({'ok': True, 'message': msg, 'phone': phone})
        messages.success(request, msg)
    else:
        err = 'No se pudo enviar por WhatsApp. Revisa que n8n esté activo y el webhook configurado.'
        if wants_json:
            return JsonResponse({'ok': False, 'error': err}, status=502)
        messages.error(request, err)
    return redirect(next_url)


@staff_member_required
def quotation_wa_payment_reminder(request, quotation_id):
    """Envía recordatorio de pago al cliente por la API WhatsApp (webhook n8n)."""
    q = get_object_or_404(Quotation.objects.select_related('existing_client'), id=quotation_id)
    next_url = request.POST.get('next') or request.GET.get('next') or reverse(
        'store:quotation_detail', kwargs={'quotation_id': q.id}
    )
    wants_json = (
        request.headers.get('X-Requested-With') == 'XMLHttpRequest'
        or 'application/json' in (request.headers.get('Accept') or '')
    )

    if request.method != 'POST':
        if wants_json:
            return JsonResponse({'ok': False, 'error': 'Método no permitido'}, status=405)
        return redirect(next_url)

    urls = _quotation_client_wa_urls(q, request=request)
    if urls['is_fully_paid']:
        msg = 'Esta cotización ya está pagada; no hace falta recordatorio.'
        if wants_json:
            return JsonResponse({'ok': True, 'message': msg, 'skipped': True})
        messages.info(request, msg)
        return redirect(next_url)

    phone = _wa_normalize_phone(q.display_client_phone or q.client_phone or '')
    if not phone:
        err = 'Esta cotización no tiene un celular o usuario de WhatsApp válido.'
        if wants_json:
            return JsonResponse({'ok': False, 'error': err}, status=400)
        messages.error(request, err)
        return redirect(next_url)

    message = _quotation_wa_payment_reminder_message(q, request=request)
    ok = _notify_whatsapp_n8n(message=message, phone=phone, request=request)
    if ok:
        msg = f'Recordatorio de pago COT-{q.id} enviado por WhatsApp a {phone}.'
        if wants_json:
            return JsonResponse({'ok': True, 'message': msg, 'phone': phone})
        messages.success(request, msg)
    else:
        err = 'No se pudo enviar el recordatorio. Revisa que n8n esté activo y el webhook configurado.'
        if wants_json:
            return JsonResponse({'ok': False, 'error': err}, status=502)
        messages.error(request, err)
    return redirect(next_url)


def _receipt_money(amount) -> str:
    """Formato $1.234.567 para comprobante imagen."""
    try:
        value = Decimal(str(amount or 0))
        formatted = f'{value:,.0f}'.replace(',', '.')
        return f'${formatted}'
    except Exception:
        return f'${amount}'


def _receipt_pct(part, whole) -> float:
    try:
        total = Decimal(str(whole or 0))
        paid = Decimal(str(part or 0))
        if total <= 0:
            return 100.0 if paid > 0 else 0.0
        pct = float((paid / total) * Decimal('100'))
        return max(0.0, min(100.0, pct))
    except Exception:
        return 0.0


def _receipt_load_font(size: int, bold: bool = False):
    from PIL import ImageFont
    from django.conf import settings
    from django.contrib.staticfiles import finders

    bundled = 'Inter-Bold.ttf' if bold else 'Inter-Regular.ttf'
    candidates = []
    found = finders.find(f'fonts/inter/{bundled}')
    if found:
        candidates.append(found)
    base = Path(settings.BASE_DIR)
    candidates.extend([
        str(base / 'static' / 'fonts' / 'inter' / bundled),
        str(base / 'staticfiles' / 'fonts' / 'inter' / bundled),
    ])

    names = (
        ['segoeuib.ttf', 'arialbd.ttf', 'Arial Bold.ttf', 'DejaVuSans-Bold.ttf', 'LiberationSans-Bold.ttf']
        if bold
        else ['segoeui.ttf', 'arial.ttf', 'Arial.ttf', 'DejaVuSans.ttf', 'LiberationSans-Regular.ttf']
    )
    search_dirs = [
        os.path.join(os.environ.get('WINDIR', r'C:\Windows'), 'Fonts'),
        '/usr/share/fonts/truetype/dejavu',
        '/usr/share/fonts/truetype/liberation',
        '/usr/share/fonts/truetype/msttcorefonts',
        '/System/Library/Fonts/Supplemental',
    ]
    for folder in search_dirs:
        if not folder or not os.path.isdir(folder):
            continue
        for name in names:
            candidates.append(os.path.join(folder, name))

    for path in candidates:
        if path and os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _receipt_wrap_text(draw, text: str, font, max_width: int) -> list[str]:
    words = (text or '').split()
    if not words:
        return ['']
    lines = []
    current = words[0]
    for word in words[1:]:
        trial = f'{current} {word}'
        if draw.textlength(trial, font=font) <= max_width:
            current = trial
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def _build_payment_receipt_image_bytes(quote: Quotation, payment=None):
    """Genera imagen PNG MixLab (pieza gráfica WhatsApp) de pago recibido."""
    try:
        from io import BytesIO
        from PIL import Image, ImageDraw
        from django.contrib.staticfiles import finders
        from .numero_letras import numero_a_letras_pesos
    except ImportError:
        return None, None, 'Pillow no está instalado'

    quote.sync_client_snapshot_from_profile(save=True)
    settings_obj = SiteSettings.load()
    issued_at = timezone.now()

    if payment is None:
        payment = quote.payments.order_by('-created_at', '-id').first()

    if payment is not None:
        payment_amount = Decimal(str(payment.amount or 0))
        method_label = payment.get_method_display()
        paid_at = payment.created_at
        is_full_payment = (getattr(payment, 'payment_type', '') == 'total') or (
            quote.remaining_balance <= 0
        )
        receipt_suffix = str(payment.id)
    else:
        payment_amount = Decimal(str(quote.amount_paid or quote.partial_payment_amount or quote.total or 0))
        method_label = 'Pago registrado'
        paid_at = quote.updated_at
        is_full_payment = quote.remaining_balance <= 0 or quote.order_status in _fully_paid_statuses()
        receipt_suffix = 'LEG'

    if payment_amount <= 0:
        return None, None, 'No hay un monto de pago para generar el comprobante MixLab.'

    document_number = f'RCP-{quote.id}-{receipt_suffix}'
    company = (getattr(settings_obj, 'company_legal_name', None) or 'MIXLAB').strip()
    nit = (getattr(settings_obj, 'company_nit', None) or '902031074-1').strip()
    city = (getattr(settings_obj, 'address_city', None) or 'Cartagena').strip()
    client_name = (quote.display_client_name or '—').strip()
    client_phone = (quote.display_client_phone or '—').strip()
    paid_label = paid_at.strftime('%d/%m/%Y %H:%M') if paid_at else issued_at.strftime('%d/%m/%Y %H:%M')
    status_label = 'PAGO COMPLETO' if is_full_payment else 'ABONO PARCIAL'
    words = numero_a_letras_pesos(payment_amount)

    total_quote = Decimal(str(quote.total or 0))
    amount_paid = Decimal(str(quote.amount_paid or 0))
    remaining = Decimal(str(quote.remaining_balance or 0))
    paid_pct = _receipt_pct(amount_paid, total_quote)
    pending_pct = max(0.0, 100.0 - paid_pct)

    payment_history = list(quote.payments.order_by('created_at', 'id'))
    # Compacto: últimos 4 + mención si hay más
    history_limit = 4
    history_extra = max(0, len(payment_history) - history_limit)
    history_rows = payment_history[-history_limit:] if payment_history else []

    # Canvas WhatsApp — vertical, tipografía grande para leerse en el celular
    width, height = 1080, 1920
    margin = 56
    content_w = width - margin * 2

    # Paleta MixLab fintech
    navy = (7, 21, 38)          # azul oscuro marca
    ink = (15, 23, 42)
    muted = (100, 116, 139)
    soft_muted = (148, 163, 184)
    line = (226, 232, 240)
    soft = (248, 250, 252)
    soft_blue = (241, 245, 249)
    gold = (196, 165, 116)      # amarillo/oro MixLab
    gold_soft = (255, 248, 235)
    gold_deep = (146, 112, 58)
    green = (5, 150, 105)
    green_soft = (236, 253, 245)
    white = (255, 255, 255)

    img = Image.new('RGB', (width, height), white)
    draw = ImageDraw.Draw(img)

    font_xs = _receipt_load_font(30)
    font_sm = _receipt_load_font(34)
    font_md = _receipt_load_font(38)
    font_md_b = _receipt_load_font(38, bold=True)
    font_lg = _receipt_load_font(42)
    font_lg_b = _receipt_load_font(44, bold=True)
    font_title = _receipt_load_font(64, bold=True)
    font_amount = _receipt_load_font(96, bold=True)
    font_badge = _receipt_load_font(30, bold=True)

    # Barra superior oro + franja navy sutil
    draw.rectangle([0, 0, width, 10], fill=gold)
    draw.rectangle([0, 10, width, 14], fill=navy)

    y = 44

    # ── Encabezado: isotipo + marca (evita duplicar wordmark del TotalLogo) ──
    logo_h = 0
    logo_w = 0
    used_wordmark = False
    iso_path = finders.find('img/IsoLogo.png')
    wordmark_path = finders.find('img/TotalLogo.png') or finders.find('img/LetterLogo.png')
    logo_path = iso_path or wordmark_path
    if logo_path and os.path.isfile(logo_path):
        try:
            with Image.open(logo_path) as logo:
                logo = logo.convert('RGBA')
                # Iso: marca compacta; TotalLogo ya trae "MIXLAB"
                used_wordmark = bool(iso_path) is False
                max_box = (260, 108) if used_wordmark else (112, 112)
                logo.thumbnail(max_box, Image.Resampling.LANCZOS)
                img.paste(logo, (margin, y), logo if logo.mode == 'RGBA' else None)
                logo_h = logo.size[1]
                logo_w = logo.size[0]
        except Exception:
            logo_h = 0
            logo_w = 0
            used_wordmark = False

    brand_x = margin + (logo_w + 22 if logo_w else 0)
    brand_y = y + max(0, (logo_h - 78) // 2) if logo_h else y
    if used_wordmark:
        # Wordmark ya dice MIXLAB → solo NIT/ciudad a la derecha
        draw.text(
            (brand_x, brand_y + 18),
            f'{company.upper()}  ·  NIT {nit}',
            fill=navy,
            font=font_md_b,
        )
        draw.text((brand_x, brand_y + 62), city, fill=muted, font=font_sm)
    else:
        draw.text((brand_x, brand_y), company.upper(), fill=navy, font=font_lg_b)
        draw.text(
            (brand_x, brand_y + 52),
            f'NIT {nit}  ·  {city}',
            fill=muted,
            font=font_sm,
        )
    y = max(y + logo_h, brand_y + 96) + 28

    draw.line([(margin, y), (width - margin, y)], fill=line, width=3)
    y += 36

    # ── Estado del pago ──
    draw.text((margin, y), 'COMPROBANTE DE PAGO', fill=gold_deep, font=font_xs)
    y += 40
    draw.text((margin, y), 'PAGO RECIBIDO', fill=navy, font=font_title)
    y += 82

    badge_fill = green if is_full_payment else gold_deep
    badge_pad_x = 24
    badge_h = 54
    badge_w = int(draw.textlength(status_label, font=font_badge)) + badge_pad_x * 2
    draw.rounded_rectangle(
        [margin, y, margin + badge_w, y + badge_h],
        radius=27,
        fill=badge_fill,
    )
    draw.text(
        (margin + badge_pad_x, y + 10),
        status_label,
        fill=white,
        font=font_badge,
    )

    meta_txt = f'{document_number}  ·  COT-{quote.id}'
    meta_w = draw.textlength(meta_txt, font=font_sm)
    draw.text((width - margin - meta_w, y + 12), meta_txt, fill=muted, font=font_sm)
    y += badge_h + 32

    # ── Monto recibido (héroe visual) ──
    amount_card_h = 248
    amount_bg = green_soft if is_full_payment else gold_soft
    amount_accent = green if is_full_payment else gold
    draw.rounded_rectangle(
        [margin, y, width - margin, y + amount_card_h],
        radius=24,
        fill=amount_bg,
    )
    # Acento lateral
    draw.rounded_rectangle(
        [margin, y, margin + 12, y + amount_card_h],
        radius=6,
        fill=amount_accent,
    )
    draw.text((margin + 36, y + 28), 'MONTO RECIBIDO', fill=muted, font=font_xs)
    amount_txt = _receipt_money(payment_amount)
    draw.text((margin + 36, y + 68), amount_txt, fill=navy, font=font_amount)
    word_lines = _receipt_wrap_text(draw, words, font_sm, content_w - 80)
    wy = y + 180
    for line_txt in word_lines[:2]:
        draw.text((margin + 36, wy), line_txt, fill=muted, font=font_sm)
        wy += 36
    y += amount_card_h + 32

    # ── Datos del cliente (2 columnas) ──
    def field_block(label, value, x, top, box_w):
        draw.text((x, top), label.upper(), fill=soft_muted, font=font_xs)
        lines = _receipt_wrap_text(draw, str(value), font_md_b, box_w - 4)
        ty = top + 38
        for line_txt in lines[:2]:
            draw.text((x, ty), line_txt, fill=ink, font=font_md_b)
            ty += 44
        return ty

    left_x = margin
    right_x = margin + content_w // 2 + 12
    col_w = content_w // 2 - 20
    y1 = field_block('Cliente', client_name, left_x, y, col_w)
    y2 = field_block('WhatsApp', client_phone, right_x, y, col_w)
    y = max(y1, y2) + 22
    y1 = field_block('Medio de pago', method_label, left_x, y, col_w)
    y2 = field_block('Fecha del pago', paid_label, right_x, y, col_w)
    y = max(y1, y2) + 30

    # ── Resumen financiero + progreso ──
    summary_top = y
    summary_pad = 24
    # Estimar alto: título + 3 filas + barra + % + padding
    summary_h = 310
    draw.rounded_rectangle(
        [margin, summary_top, width - margin, summary_top + summary_h],
        radius=20,
        fill=soft_blue,
    )
    sy = summary_top + summary_pad
    draw.text((margin + summary_pad, sy), 'RESUMEN FINANCIERO', fill=muted, font=font_xs)
    sy += 46

    summary_rows = [
        (f'Total cotización COT-{quote.id}', _receipt_money(total_quote), ink, False),
        ('Total abonado acumulado', _receipt_money(amount_paid), green if is_full_payment else ink, False),
        (
            'Saldo pendiente',
            _receipt_money(remaining),
            green if remaining <= 0 else (180, 83, 9),
            True,
        ),
    ]
    row_right = width - margin - summary_pad
    for label, value, color, emphasize in summary_rows:
        label_font = font_md_b if emphasize else font_sm
        value_font = font_lg_b if emphasize else font_md_b
        draw.text((margin + summary_pad, sy), label, fill=muted if not emphasize else ink, font=label_font)
        vw = draw.textlength(value, font=value_font)
        draw.text((row_right - vw, sy - (4 if emphasize else 0)), value, fill=color, font=value_font)
        sy += 52 if emphasize else 46

    # Barra de progreso
    bar_x = margin + summary_pad
    bar_w = content_w - summary_pad * 2
    bar_y = sy + 8
    bar_h = 20
    draw.rounded_rectangle([bar_x, bar_y, bar_x + bar_w, bar_y + bar_h], radius=8, fill=line)
    fill_w = int(bar_w * (paid_pct / 100.0))
    if fill_w > 0:
        draw.rounded_rectangle(
            [bar_x, bar_y, bar_x + max(fill_w, 16 if paid_pct > 0 else 0), bar_y + bar_h],
            radius=8,
            fill=green if is_full_payment else gold,
        )
    pct_paid_txt = f'{paid_pct:.2f} % PAGADO'.replace('.', ',')
    pct_pend_txt = f'{pending_pct:.2f} % PENDIENTE'.replace('.', ',')
    draw.text((bar_x, bar_y + 32), pct_paid_txt, fill=green if is_full_payment else gold_deep, font=font_xs)
    pend_w = draw.textlength(pct_pend_txt, font=font_xs)
    draw.text((bar_x + bar_w - pend_w, bar_y + 32), pct_pend_txt, fill=muted, font=font_xs)
    y = summary_top + summary_h + 28

    # ── Historial de abonos (compacto) ──
    if history_rows:
        draw.text((margin, y), 'HISTORIAL DE ABONOS', fill=muted, font=font_xs)
        y += 40
        for pay in history_rows:
            when = pay.created_at.strftime('%d/%m/%Y') if pay.created_at else '—'
            method = pay.get_method_display()
            left = f'{when}  ·  {method}'
            right = _receipt_money(pay.amount)
            # Resaltar el pago actual
            is_current = payment is not None and getattr(payment, 'id', None) == pay.id
            left_color = navy if is_current else muted
            right_color = navy if is_current else ink
            left_font = font_md_b if is_current else font_sm
            rw = draw.textlength(right, font=font_md_b)
            max_left = width - (margin * 2) - rw - 28
            draw.text((width - margin - rw, y), right, fill=right_color, font=font_md_b)
            if draw.textlength(left, font=left_font) <= max_left:
                draw.text((margin, y), left, fill=left_color, font=left_font)
                y += 46
            else:
                draw.text((margin, y), when, fill=left_color, font=left_font)
                y += 42
                draw.text((margin, y), method, fill=left_color, font=left_font)
                y += 46
        if history_extra:
            more = f'+ {history_extra} abono(s) anterior(es)'
            draw.text((margin, y), more, fill=soft_muted, font=font_xs)
            y += 36
        y += 10

    # ── Pie (compacto; recorta canvas si sobra espacio vacío) ──
    y += 12
    draw.line([(margin, y), (width - margin, y)], fill=line, width=3)
    y += 22
    foot = f'{company}  ·  NIT {nit}'
    fw = draw.textlength(foot, font=font_sm)
    draw.text(((width - fw) / 2, y), foot, fill=muted, font=font_sm)
    y += 44
    note = (
        'Documento interno MixLab que confirma la recepción del pago. '
        'No reemplaza la factura electrónica DIAN cuando aplique.'
    )
    for line_txt in _receipt_wrap_text(draw, note, font_xs, content_w):
        tw = draw.textlength(line_txt, font=font_xs)
        draw.text(((width - tw) / 2, y), line_txt, fill=soft_muted, font=font_xs)
        y += 34
    y += 40

    # Recortar alto final para WhatsApp (mín. 1400, máx. canvas)
    final_h = min(height, max(1400, y))
    if final_h < height:
        img = img.crop((0, 0, width, final_h))

    out = BytesIO()
    img.save(out, format='PNG', optimize=True)
    filename = f'{document_number}.png'
    return out.getvalue(), {
        'amount': payment_amount,
        'method_label': method_label,
        'paid_at': paid_at,
        'is_full_payment': is_full_payment,
        'document_number': document_number,
        'filename': filename,
        'content_type': 'image/png',
    }, None


def _quotation_wa_payment_proof_message(quote: Quotation, *, amount=None, method_label: str = '', paid_at=None, document_number: str = '') -> str:
    lines = [
        f'COT-{quote.id}',
        f'Cliente: {quote.display_client_name or "—"}',
    ]
    if document_number:
        lines.append(f'Comprobante: {document_number}')
    if amount is not None:
        lines.append(f'Monto recibido: {_wa_money(amount)}')
    if method_label:
        lines.append(f'Medio: {method_label}')
    if paid_at:
        try:
            lines.append(f'Fecha: {paid_at.strftime("%d/%m/%Y %H:%M")}')
        except Exception:
            pass
    remaining = getattr(quote, 'remaining_balance', None)
    if remaining is not None:
        lines.append(f'Saldo pendiente: {_wa_money(remaining)}')
    lines.append('Adjuntamos la imagen del comprobante MixLab de pago recibido.')
    return _wa_build_message('✅ *Comprobante MixLab · Pago recibido*', lines)


@staff_member_required
def quotation_wa_payment_proof(request, quotation_id):
    """Remite al cliente por WhatsApp el comprobante MixLab de pago recibido (imagen)."""
    q = get_object_or_404(Quotation.objects.select_related('existing_client'), id=quotation_id)
    next_url = request.POST.get('next') or request.GET.get('next') or reverse(
        'store:quotation_detail', kwargs={'quotation_id': q.id}
    )
    if request.method != 'POST':
        return redirect(next_url)

    phone = _wa_normalize_phone(q.display_client_phone or q.client_phone or '')
    if not phone:
        messages.error(request, 'Esta cotización no tiene un celular o usuario de WhatsApp válido.')
        return redirect(next_url)

    payment_id = (request.POST.get('payment_id') or '').strip()
    pay = None
    if payment_id.isdigit():
        pay = q.payments.filter(id=int(payment_id)).first()
        if not pay:
            messages.error(request, 'No se encontró ese registro de pago.')
            return redirect(next_url)
    elif not q.payments.exists() and not (q.amount_paid or q.partial_payment_amount or q.payment_proof):
        messages.error(request, 'Registra un pago antes de enviar el comprobante MixLab.')
        return redirect(next_url)

    image_bytes, meta, err = _build_payment_receipt_image_bytes(q, payment=pay)
    if not image_bytes or not meta:
        messages.error(request, err or 'No se pudo generar el comprobante MixLab.')
        return redirect(next_url)

    message = _quotation_wa_payment_proof_message(
        q,
        amount=meta['amount'],
        method_label=meta['method_label'],
        paid_at=meta['paid_at'],
        document_number=meta['document_number'],
    )
    ok = _notify_whatsapp_n8n(
        message=message,
        phone=phone,
        request=request,
        image_bytes=image_bytes,
        image_filename=meta['filename'],
        image_content_type=meta.get('content_type') or 'image/png',
    )
    if ok:
        messages.success(
            request,
            f'Comprobante MixLab {meta["document_number"]} (imagen) enviado por WhatsApp a {phone}.',
        )
    else:
        messages.error(
            request,
            'No se pudo enviar el comprobante MixLab. Revisa que n8n esté activo y acepte imagen.',
        )
    return redirect(next_url)


@staff_member_required
def sales_list(request):
    """
    Vista de ventas con 3 tablas:
    - Cotizaciones pagadas
    - Cotizaciones por falta de pago (vencidas esperando pago)
    - Cotizaciones sin pagar (aceptadas / esperando pago vigentes)
    Cada una muestra las últimas 10 y un total (de todo el conjunto filtrado).
    """
    from django.utils import timezone

    base = Quotation.objects.select_related('existing_client', 'created_by').order_by('-created_at')

    client_search = (request.GET.get('cliente') or '').strip()
    manager_id = (request.GET.get('manager') or '').strip()
    date_from = (request.GET.get('desde') or '').strip()
    date_to = (request.GET.get('hasta') or '').strip()

    if client_search:
        base = base.filter(
            Q(client_name__icontains=client_search) | Q(client_email__icontains=client_search)
        )
    if manager_id:
        try:
            base = base.filter(created_by_id=int(manager_id))
        except ValueError:
            pass
    if date_from:
        try:
            base = base.filter(created_at__date__gte=date_from)
        except Exception:
            pass
    if date_to:
        try:
            base = base.filter(created_at__date__lte=date_to)
        except Exception:
            pass

    paid_statuses = ['pago_recibido', 'enviado', 'recibido', 'modificado_y_enviado']

    now = timezone.now()
    expiry_cutoff = now - timedelta(days=1)

    paid_qs = base.filter(order_status__in=paid_statuses)
    # Por falta de pago: esperando pago y ya venció la vigencia (1 día)
    overdue_qs = base.filter(order_status='esperando_pago', created_at__lt=expiry_cutoff)
    # Sin pagar: aceptado, o esperando pago todavía vigente
    unpaid_qs = base.filter(
        Q(order_status='aceptado') |
        Q(order_status='esperando_pago', created_at__gte=expiry_cutoff)
    )

    def _section(qs):
        total = qs.aggregate(s=Sum('total'))['s'] or Decimal('0.00')
        count = qs.count()
        items = list(qs[:10])
        return {
            'items': items,
            'total': total,
            'count': count,
            'showing': len(items),
        }

    manager_ids = Quotation.objects.exclude(created_by_id__isnull=True).values_list('created_by_id', flat=True).distinct()
    managers = User.objects.filter(id__in=manager_ids).order_by('username')

    return render(request, 'store/manager/sales_list.html', {
        'paid': _section(paid_qs),
        'overdue': _section(overdue_qs),
        'unpaid': _section(unpaid_qs),
        'managers': managers,
        'filter_cliente': client_search,
        'filter_manager': manager_id,
        'filter_desde': date_from,
        'filter_hasta': date_to,
    })


def _finance_totals(include_quotes=True, accounting_only=False):
    """Caja. Contabilidad Mixlab solo suma su propio libro (empieza en cero)."""
    records = FinanceRecord.objects.all()
    if accounting_only:
        records = records.filter(accounting_book=True)
        include_quotes = False
    total_pagos_cotizacion = (
        QuotationPayment.objects.aggregate(s=Sum('amount'))['s'] or Decimal('0.00')
    ) if include_quotes else Decimal('0.00')
    total_gastos = (
        records.filter(record_type='gasto').aggregate(s=Sum('amount'))['s']
        or Decimal('0.00')
    )
    total_pagos_manuales = (
        records.filter(record_type='pago').aggregate(s=Sum('amount'))['s']
        or Decimal('0.00')
    )
    total_pagos = total_pagos_cotizacion if include_quotes else total_pagos_manuales
    total_ingresos = (total_pagos_cotizacion + total_pagos_manuales) if include_quotes else total_pagos_manuales
    return {
        'total_pagos': total_pagos,
        'total_gastos': total_gastos,
        'total_pagos_manuales': total_pagos_manuales if include_quotes else Decimal('0.00'),
        'total_ingresos': total_ingresos,
        'balance': total_ingresos - total_gastos,
        'quotation_payments_count': QuotationPayment.objects.count() if include_quotes else 0,
    }


def _finance_movements(tipo='', q='', include_quotes=True, accounting_only=False):
    """Movimientos unificados: abonos de cotización + caja manual."""
    from datetime import date as date_cls

    movements = []
    tipo = (tipo or '').strip()
    q = (q or '').strip()

    if accounting_only:
        include_quotes = False
        fr_base = FinanceRecord.objects.filter(accounting_book=True)
    else:
        fr_base = FinanceRecord.objects.all()

    if include_quotes and tipo in ('', 'pago'):
        qp_qs = (
            QuotationPayment.objects
            .select_related('quotation', 'created_by')
            .order_by('-created_at', '-id')
        )
        if q:
            qp_filter = (
                Q(notes__icontains=q)
                | Q(quotation__client_name__icontains=q)
            )
            q_digits = ''.join(ch for ch in q if ch.isdigit())
            if q_digits:
                try:
                    qp_filter = qp_filter | Q(quotation_id=int(q_digits))
                except (TypeError, ValueError):
                    pass
            qp_qs = qp_qs.filter(qp_filter)
        for pay in qp_qs[:200]:
            client = ''
            if pay.quotation_id:
                client = pay.quotation.display_client_name or ''
            movements.append({
                'source': 'cotizacion',
                'record_type': 'pago',
                'recorded_at': pay.created_at.date() if pay.created_at else None,
                'created_at': pay.created_at,
                'amount': pay.amount,
                'description': (
                    f'Abono COT-{pay.quotation_id}'
                    + (f' · {client}' if client else '')
                ),
                'category_label': pay.get_payment_type_display(),
                'payee': client,
                'method_label': pay.get_method_display() if hasattr(pay, 'get_method_display') else '',
                'quotation_id': pay.quotation_id,
                'receipt_url': pay.proof.url if pay.proof else '',
                'can_delete': False,
                'delete_id': None,
                'notes': pay.notes or '',
            })

    if tipo in ('', 'gasto', 'pago', 'nomina'):
        fr_qs = (
            fr_base
            .select_related('created_by', 'related_quotation')
            .order_by('-recorded_at', '-id')
        )
        if tipo == 'gasto':
            fr_qs = fr_qs.filter(record_type='gasto')
        elif tipo == 'nomina':
            fr_qs = fr_qs.filter(category='nomina')
        elif tipo == 'pago':
            fr_qs = fr_qs.filter(record_type='pago')
        if q:
            fr_qs = fr_qs.filter(
                Q(description__icontains=q)
                | Q(notes__icontains=q)
                | Q(category__icontains=q)
                | Q(payee__icontains=q)
            )
        for r in fr_qs[:200]:
            movements.append({
                'source': 'manual',
                'record_type': r.record_type,
                'recorded_at': r.recorded_at,
                'created_at': r.created_at,
                'amount': r.amount,
                'description': r.description,
                'category_label': r.get_category_display(),
                'payee': r.payee or '',
                'method_label': r.get_payment_method_display() if r.payment_method else '',
                'quotation_id': r.related_quotation_id,
                'receipt_url': r.receipt.url if r.receipt else '',
                'can_delete': True,
                'delete_id': r.id,
                'notes': r.notes or '',
            })

    movements.sort(
        key=lambda m: (
            m['recorded_at'] or date_cls.min,
            m['created_at'] or timezone.now(),
        ),
        reverse=True,
    )
    return movements


@staff_member_required
def finance_list(request):
    """
    Gastos y pagos (caja).

    Fórmula de ingresos:
      Total pagos = suma de abonos registrados en cotizaciones (QuotationPayment)
    Gastos:
      se registran manualmente en FinanceRecord (tipo=gasto)
    Balance = pagos (cotizaciones) − gastos
    """
    from .forms import FinanceRecordForm
    from datetime import date as date_cls

    tipo = (request.GET.get('tipo') or '').strip()
    q = (request.GET.get('q') or '').strip()

    form = FinanceRecordForm(initial={'recorded_at': date_cls.today(), 'record_type': 'gasto'})
    if request.method == 'POST':
        form = FinanceRecordForm(request.POST, request.FILES)
        if form.is_valid():
            record = form.save(commit=False)
            record.created_by = request.user
            # Los pagos de clientes ya vienen de cotizaciones; este formulario
            # queda orientado a gastos / otros movimientos manuales.
            if not record.record_type:
                record.record_type = 'gasto'
            record.save()
            _notify_wa_finance_record(record, request=request)
            messages.success(
                request,
                f'{record.get_record_type_display()} de ${record.amount} registrado y notificado a WhatsApp.',
            )
            return redirect('store:finance_list')

    totals = _finance_totals()
    movements = _finance_movements(tipo, q)

    paginator = Paginator(movements, 25)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'store/manager/finance_list.html', {
        'page_obj': page_obj,
        'form': form,
        'filter_tipo': tipo,
        'filter_q': q,
        **totals,
    })


@staff_member_required
def finance_delete(request, record_id):
    """Eliminar un gasto/pago."""
    record = get_object_or_404(FinanceRecord, id=record_id)
    if request.method == 'POST':
        label = f'{record.get_record_type_display()} ${record.amount}'
        record.delete()
        messages.success(request, f'{label} eliminado.')
        return redirect('store:finance_list')
    return render(request, 'store/manager/finance_confirm_delete.html', {'record': record})


def _contabilidad_staff(request):
    user = getattr(request, 'user', None)
    return user if user and user.is_authenticated and user.is_staff else None


def _contabilidad_modal_state(request):
    return {
        'open_modal': bool(request.session.pop('cm_open', False)),
        'modal_error': request.session.pop('cm_error', ''),
        'modal_tipo': request.session.pop('cm_tipo', ''),
        'modal_data': request.session.pop('cm_data', {}) or {},
    }


CONTABILIDAD_TIPOS = {
    'salio': {
        'title': 'Salió dinero',
        'help': 'Una compra, un servicio o cualquier pago del negocio.',
        'record_type': 'gasto',
        'category': '',
    },
    'equipo': {
        'title': 'Pago al equipo',
        'help': 'Lo que le pagaste a una persona que trabaja contigo.',
        'record_type': 'gasto',
        'category': 'nomina',
    },
    'entro': {
        'title': 'Entró dinero',
        'help': 'Un ingreso que no viene de una cotización.',
        'record_type': 'pago',
        'category': 'otro',
    },
}


def contabilidad_app(request):
    """Inicio: movimientos de hoy."""
    from datetime import date as date_cls

    if request.method == 'POST' and request.POST.get('action') == 'login':
        user = authenticate(
            request,
            username=(request.POST.get('username') or '').strip(),
            password=request.POST.get('password') or '',
        )
        if user is not None and user.is_active and user.is_staff:
            auth_login(request, user)
            return redirect('store:contabilidad_app')
        return render(request, 'store/contabilidad_app.html', {
            'needs_login': True,
            'login_error': 'Usuario o clave incorrectos, o la cuenta no es de staff.',
        })

    if not _contabilidad_staff(request):
        return render(request, 'store/contabilidad_app.html', {'needs_login': True})

    if request.method == 'POST' and request.POST.get('action') == 'logout':
        from django.contrib.auth import logout
        logout(request)
        return redirect('store:contabilidad_app')

    today = date_cls.today()
    totals = _finance_totals(accounting_only=True)
    movements = [
        row for row in _finance_movements('', accounting_only=True)
        if row.get('recorded_at') == today
    ]
    return render(request, 'store/contabilidad_app.html', {
        'needs_login': False,
        'today': today,
        'movements': movements,
        **totals,
        **_contabilidad_modal_state(request),
    })


def contabilidad_historial(request):
    """Todos los movimientos del libro, sin mezclar cotizaciones."""
    if not _contabilidad_staff(request):
        return redirect('store:contabilidad_app')
    tipo = (request.GET.get('tipo') or '').strip()
    return render(request, 'store/contabilidad_historial.html', {
        'movements': _finance_movements(tipo, accounting_only=True)[:80],
        'filter_tipo': tipo,
        **_contabilidad_modal_state(request),
    })


def contabilidad_tipo(request):
    """Elegir qué clase de movimiento se va a anotar."""
    if not _contabilidad_staff(request):
        return redirect('store:contabilidad_app')
    return render(request, 'store/contabilidad_tipo.html', {
        'tipos': [
            {'key': key, **meta} for key, meta in CONTABILIDAD_TIPOS.items()
        ],
    })


def contabilidad_nuevo(request, tipo):
    """Formulario del movimiento ya elegido."""
    from datetime import date as date_cls

    if not _contabilidad_staff(request):
        return redirect('store:contabilidad_app')
    meta = CONTABILIDAD_TIPOS.get(tipo)
    if not meta:
        return redirect('store:contabilidad_tipo')

    form_error = ''
    if request.method == 'POST':
        description = (request.POST.get('description') or '').strip()
        payee = (request.POST.get('payee') or '').strip()
        method = (request.POST.get('payment_method') or '').strip()
        notes = (request.POST.get('notes') or '').strip()
        category = meta['category'] or (request.POST.get('category') or '').strip() or 'otro'
        valid_categories = {key for key, _label in FinanceRecord.CATEGORY_CHOICES}
        if category not in valid_categories:
            category = 'otro'
        try:
            amount = Decimal(str(request.POST.get('amount') or '0').replace(',', '.'))
        except Exception:
            amount = Decimal('0')
        recorded_raw = (request.POST.get('recorded_at') or '').strip()
        try:
            recorded_at = date_cls.fromisoformat(recorded_raw) if recorded_raw else date_cls.today()
        except ValueError:
            recorded_at = date_cls.today()
        sin_soporte = request.POST.get('sin_soporte') == '1'
        receipt = None if sin_soporte else request.FILES.get('receipt')
        receipt_error = _portfolio_valid_image(receipt) if receipt else ''
        if method not in ('efectivo', 'transferencia'):
            method = ''
        if amount <= 0:
            form_error = 'El monto debe ser mayor a cero.'
        elif not description:
            form_error = 'Escribe para qué fue el dinero.'
        elif category == 'nomina' and not payee:
            form_error = 'Escribe el nombre de la persona.'
        elif not method:
            form_error = 'Elige si fue transferencia o efectivo.'
        elif not receipt and not sin_soporte:
            form_error = 'Sube el soporte o marca que no hay soporte.'
        elif receipt_error:
            form_error = receipt_error
        else:
            record = FinanceRecord(
                record_type=meta['record_type'],
                amount=amount,
                description=description[:255],
                category=category,
                payee=payee[:160],
                payment_method=method,
                notes=notes,
                recorded_at=recorded_at,
                created_by=request.user,
                accounting_book=True,
            )
            if receipt:
                record.receipt = receipt
            record.save()
            _notify_wa_finance_record(record, request=request)
            messages.success(request, 'Movimiento guardado.')
            nxt = (request.POST.get('next') or '').strip()
            if not nxt.startswith('/contabilidad'):
                nxt = ''
            return redirect(nxt or 'store:contabilidad_app')

        request.session['cm_open'] = True
        request.session['cm_error'] = form_error
        request.session['cm_tipo'] = tipo
        request.session['cm_data'] = {
            key: request.POST.get(key, '')
            for key in ('description', 'payee', 'payment_method', 'notes', 'category', 'amount', 'recorded_at', 'sin_soporte')
        }
        nxt = (request.POST.get('next') or '').strip()
        if nxt.startswith('/contabilidad'):
            return redirect(nxt)
        return redirect('store:contabilidad_app')

    return render(request, 'store/contabilidad_nuevo.html', {
        'tipo': tipo,
        'meta': meta,
        'form_error': form_error,
        'today': date_cls.today().isoformat(),
        'categories': [
            choice for choice in FinanceRecord.CATEGORY_CHOICES
            if choice[0] not in ('nomina', 'cliente')
        ],
        'methods': FinanceRecord.METHOD_CHOICES,
    })


@staff_member_required
def quotation_ajax_set_status(request):
    """AJAX: actualizar estado de cotización y/o estado del pedido inline (solo staff)."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    qid = request.POST.get('quotation_id')
    qs = (request.POST.get('quotation_status') or '').strip()
    os_ = (request.POST.get('order_status') or '').strip()
    allowed_qs = {c[0] for c in getattr(Quotation, 'QUOTATION_STATUS_CHOICES', [])}
    allowed_os = {c[0] for c in getattr(Quotation, 'ORDER_STATUS_CHOICES', [])}
    try:
        qobj = Quotation.objects.get(id=int(qid))
    except Exception:
        return JsonResponse({'error': 'Invalid quotation_id'}, status=400)
    update_fields = []
    notify_pago = False
    if qs and qs in allowed_qs and qs != qobj.quotation_status:
        qobj.quotation_status = qs
        update_fields.extend(['quotation_status'])
    if os_ and os_ in allowed_os and os_ != qobj.order_status:
        # Estados que requieren comprobante de pago antes de avanzar
        post_payment_statuses = _post_payment_statuses()
        if os_ in post_payment_statuses and not _quotation_has_payment_record(qobj):
            return JsonResponse({
                'error': 'Debes registrar un pago (transferencia o efectivo) en el detalle de la cotización antes de marcar este estado.',
            }, status=400)
        # No permitir bajar de un estado post‑pago a uno previo
        if qobj.order_status in post_payment_statuses and os_ not in post_payment_statuses:
            return JsonResponse({
                'error': 'No es posible regresar el estado del pedido una vez que ha sido marcado como pagado/enviado/recibido.',
            }, status=400)
        # Descontar stock al aceptar (o al primer estado que compromete inventario)
        previous_status = qobj.order_status
        commit_statuses = _stock_commit_statuses()
        qobj.order_status = os_
        update_fields.extend(['order_status'])
        if os_ in commit_statuses and (
            previous_status not in commit_statuses or not qobj.stock_deducted
        ):
            _deduct_stock_for_quotation(qobj)
        notify_pago = (os_ == 'pago_recibido' and previous_status != 'pago_recibido')
        if os_ in _fully_paid_statuses() and _close_quotation_on_full_payment(qobj):
            update_fields.append('quotation_status')
    if update_fields:
        update_fields.append('updated_at')
        qobj.save(update_fields=list(dict.fromkeys(update_fields)))
    # Si ya estaba aceptada sin descontar (legado), sincronizar
    if qobj.order_status in _stock_commit_statuses() and not qobj.stock_deducted:
        _deduct_stock_for_quotation(qobj)
    if notify_pago:
        _notify_wa_quotation_payment(qobj, event='pago_recibido', request=request)
    return JsonResponse({
        'ok': True,
        'quotation_id': qobj.id,
        'quotation_status': qobj.quotation_status,
        'order_status': qobj.order_status,
    })


def _quotation_wants_embed(request) -> bool:
    """True si la cotización se está viendo dentro de un iframe/modal."""
    if str(request.GET.get('embed') or request.POST.get('embed') or '') == '1':
        return True
    dest = (request.headers.get('Sec-Fetch-Dest') or '').lower()
    if dest == 'iframe':
        return True
    referer = request.META.get('HTTP_REFERER') or ''
    return 'embed=1' in referer


def _quotation_detail_redirect(request, quotation_id, query=None, fragment=''):
    """Redirect a la ficha conservando el modo embebido del modal."""
    from urllib.parse import urlencode

    url = reverse('store:quotation_detail', kwargs={'quotation_id': quotation_id})
    params = {}
    if query:
        params.update({k: v for k, v in query.items() if v is not None})
    if _quotation_wants_embed(request):
        params['embed'] = '1'
    if params:
        url = f'{url}?{urlencode(params)}'
    if fragment:
        frag = str(fragment)
        url += frag if frag.startswith('#') else f'#{frag}'
    return redirect(url)


@xframe_options_sameorigin
def quotation_detail(request, quotation_id):
    """Vista HTML final de una cotización"""
    q = get_object_or_404(
        Quotation.objects.select_related(
            'existing_client', 'created_by', 'combo_booking', 'combo_booking__combo',
        ),
        id=quotation_id,
    )
    items = q.items.select_related('product', 'product__category').prefetch_related('line_images').all()
    expires_at = q.created_at + timedelta(days=1)
    try:
        combo_booking = q.combo_booking
    except ComboBooking.DoesNotExist:
        combo_booking = None


    # Marcar / revertir saldo perdido (solo staff)
    if (
        request.method == 'POST'
        and request.user.is_authenticated
        and request.user.is_staff
        and request.POST.get('write_off_balance') == '1'
    ):
        action = (request.POST.get('write_off_action') or 'mark').strip().lower()
        if action == 'clear':
            q.clear_balance_lost()
            messages.success(request, 'Se revirtió el saldo perdido. El saldo vuelve a estar pendiente.')
            return _quotation_detail_redirect(request, q.id)

        remaining = Decimal(str(q.remaining_balance or 0))
        if remaining <= 0:
            messages.warning(request, 'Esta cotización no tiene saldo pendiente para marcar como perdido.')
            return _quotation_detail_redirect(request, q.id)

        raw_amount = (request.POST.get('write_off_amount') or '').strip().replace(',', '.')
        try:
            amount = Decimal(raw_amount) if raw_amount else remaining
        except Exception:
            amount = None
        if amount is None or amount <= 0:
            messages.error(request, 'Indica un monto válido para el saldo perdido.')
            return _quotation_detail_redirect(request, q.id)
        if amount > remaining:
            messages.error(request, f'El monto no puede superar el saldo pendiente ({remaining}).')
            return _quotation_detail_redirect(request, q.id)

        reason = (request.POST.get('write_off_reason') or '').strip()
        written = q.mark_balance_lost(amount=amount, reason=reason, user=request.user)
        messages.success(
            request,
            f'Se marcó como perdido {_wa_money(written)}. Ese valor no cuenta como cobrado.',
        )
        return _quotation_detail_redirect(request, q.id, fragment='payment-proof-section')

    # Registrar pago / referencia (solo staff) — transferencia (con foto) o efectivo (sin foto)
    if (
        request.method == 'POST'
        and request.user.is_authenticated
        and request.user.is_staff
        and (request.POST.get('register_payment') == '1' or request.FILES.get('payment_proof') or request.POST.get('payment_method'))
    ):
        payment_type = (request.POST.get('payment_type') or 'total').strip().lower()
        if payment_type not in ('parcial', 'total'):
            payment_type = 'total'

        payment_method = (request.POST.get('payment_method') or 'transferencia').strip().lower()
        if payment_method not in ('transferencia', 'efectivo'):
            payment_method = 'transferencia'

        previous_status = q.order_status
        quote_total = Decimal(str(q.total or 0))
        already_paid = q.amount_paid
        if q.order_status in ('pago_recibido', 'enviado', 'recibido', 'modificado_y_enviado'):
            messages.warning(request, 'Esta cotización ya está pagada por completo.')
            return _quotation_detail_redirect(request, q.id)

        remaining = Decimal(str(q.remaining_balance or 0))
        if remaining < 0:
            remaining = Decimal('0.00')
        if remaining <= 0:
            messages.warning(request, 'No hay saldo pendiente por cobrar en esta cotización.')
            return _quotation_detail_redirect(request, q.id)

        proof_file = request.FILES.get('payment_proof')
        if payment_method == 'transferencia' and not proof_file:
            messages.error(request, 'Para transferencia debes adjuntar el comprobante (foto o PDF).')
            return _quotation_detail_redirect(request, q.id)

        payment_amount = None

        if payment_type == 'parcial':
            raw_amount = (request.POST.get('partial_payment_amount') or '').strip().replace(',', '.')
            try:
                payment_amount = Decimal(raw_amount)
            except Exception:
                payment_amount = None
            if payment_amount is None or payment_amount <= 0:
                messages.error(request, 'Indica el valor del pago parcial (mayor a 0).')
                return _quotation_detail_redirect(request, q.id)
            if remaining > 0 and payment_amount > remaining:
                messages.error(
                    request,
                    f'El abono ({payment_amount}) supera el saldo pendiente ({remaining}). '
                    'Ajusta el monto o registra pago Total.',
                )
                return _quotation_detail_redirect(request, q.id)
            if quote_total > 0 and payment_amount >= quote_total and already_paid <= 0:
                messages.error(
                    request,
                    f'El abono debe ser menor al total ({quote_total}). '
                    'Si ya pagó todo, elige pago Total.',
                )
                return _quotation_detail_redirect(request, q.id)
            # Si con este abono se completa el total, tratarlo como cierre
            if remaining > 0 and payment_amount >= remaining:
                payment_type = 'total'
                payment_amount = remaining
        else:
            # Pago total: registra el saldo pendiente (o el total si no hay abonos)
            payment_amount = remaining if remaining > 0 else quote_total
            if payment_amount <= 0:
                payment_amount = quote_total if quote_total > 0 else Decimal('0.01')

        method_note = 'Pago en efectivo' if payment_method == 'efectivo' else ''
        extra_notes = (request.POST.get('payment_notes') or '').strip()
        notes = ' · '.join(p for p in [method_note, extra_notes] if p)

        pay = QuotationPayment(
            quotation=q,
            payment_type='total' if payment_type == 'total' else 'parcial',
            method=payment_method,
            amount=payment_amount,
            notes=notes[:255],
            created_by=request.user,
        )
        if proof_file:
            pay.proof = proof_file
        try:
            pay.save()
        except OSError as exc:
            messages.error(
                request,
                'No se pudo guardar el comprobante. Supabase Storage está restringido '
                f'(cuota o plan). Detalle: {exc}',
            )
            return _quotation_detail_redirect(request, q.id)

        # Campo legado: apunta al último comprobante con foto (si existe)
        last_pay_with_proof = (
            q.payments.exclude(proof='').exclude(proof=None).order_by('-created_at', '-id').first()
        )
        if last_pay_with_proof and last_pay_with_proof.proof:
            q.payment_proof = last_pay_with_proof.proof.name
            q.save(update_fields=['payment_proof', 'updated_at'])
        paid_now = q.sync_payment_totals(save=True)

        new_status = q.order_status
        commit_statuses = _stock_commit_statuses()
        if new_status in commit_statuses and (
            previous_status not in commit_statuses or not q.stock_deducted
        ):
            _deduct_stock_for_quotation(q)

        if new_status == 'pago_recibido' and previous_status != 'pago_recibido':
            _notify_wa_quotation_payment(q, event='pago_recibido', request=request)
            from django.db import transaction as db_transaction
            from store.dian.services.emit import maybe_auto_emit_on_payment

            def _auto_emit_fe():
                maybe_auto_emit_on_payment(q, emitted_by=request.user)

            db_transaction.on_commit(_auto_emit_fe)
        else:
            _notify_wa_quotation_payment(
                q,
                event='pago_parcial' if new_status == 'pago_parcial' else 'referencia',
                request=request,
            )

        method_label = 'efectivo' if payment_method == 'efectivo' else 'transferencia'
        if new_status == 'pago_parcial':
            messages.success(
                request,
                f'Abono de {_wa_money(payment_amount)} en {method_label} registrado. '
                f'Total abonado: {_wa_money(paid_now)}. '
                f'Saldo pendiente: {_wa_money(q.remaining_balance)}. '
                'Puedes seguir agregando pagos.',
            )
        else:
            messages.success(
                request,
                f'Pago completo en {method_label} registrado. Cotización cerrada como «Pagada».',
            )
        return _quotation_detail_redirect(
            request,
            q.id,
            query={'enviar_recibo': '1', 'payment_id': pay.id},
            fragment='payment-proof-section',
        )

    # Actualizar estados (solo staff)
    if request.method == 'POST' and request.user.is_authenticated and request.user.is_staff:
        qs = (request.POST.get('quotation_status') or '').strip()
        os_ = (request.POST.get('order_status') or '').strip()
        allowed_qs = {c[0] for c in getattr(Quotation, 'QUOTATION_STATUS_CHOICES', [])}
        allowed_os = {c[0] for c in getattr(Quotation, 'ORDER_STATUS_CHOICES', [])}
        changed = False
        if qs and qs in allowed_qs and qs != q.quotation_status:
            q.quotation_status = qs
            changed = True
        if os_ and os_ in allowed_os and os_ != q.order_status:
            post_payment_statuses = _post_payment_statuses()
            if os_ in post_payment_statuses and not _quotation_has_payment_record(q):
                messages.warning(request, 'Debes registrar un pago (transferencia o efectivo) antes de marcar este estado de pedido.')
            else:
                if q.order_status in post_payment_statuses and os_ not in post_payment_statuses:
                    messages.warning(request, 'No es posible regresar el estado del pedido una vez que ha sido marcado como pagado/enviado/recibido.')
                else:
                    previous_status = q.order_status
                    commit_statuses = _stock_commit_statuses()
                    q.order_status = os_
                    changed = True
                    if os_ in commit_statuses and (
                        previous_status not in commit_statuses or not q.stock_deducted
                    ):
                        _deduct_stock_for_quotation(q)
                    if os_ == 'pago_recibido' and previous_status != 'pago_recibido':
                        _notify_wa_quotation_payment(q, event='pago_recibido', request=request)
                    if os_ in _fully_paid_statuses():
                        if _close_quotation_on_full_payment(q):
                            changed = True
        if changed:
            q.save(update_fields=['quotation_status', 'order_status', 'updated_at'])
            messages.success(request, 'Estados actualizados.')
        # Sincronizar stock si la cotización ya estaba aceptada sin descontar
        if q.order_status in _stock_commit_statuses() and not q.stock_deducted:
            _deduct_stock_for_quotation(q)
            messages.info(request, 'Inventario actualizado según productos aceptados.')
        return _quotation_detail_redirect(request, q.id)

    def split_iva(amount: Decimal):
        if amount is None:
            amount = Decimal('0.00')
        base = (amount / (Decimal('1.00') + IVA_RATE))
        iva = amount - base
        return base, iva

    total_base = Decimal('0.00')
    total_iva = Decimal('0.00')
    for it in items:
        it.base_unit, it.iva_unit = split_iva(it.unit_price)
        it.base_subtotal, it.iva_subtotal = split_iva(it.subtotal)
        # descuento si aplica (precio original - precio actual)
        try:
            it.original_unit_price = it.product.price
            it.discount_unit = (it.original_unit_price - it.unit_price) if it.product.has_discount else Decimal('0.00')
        except Exception:
            it.original_unit_price = it.unit_price
            it.discount_unit = Decimal('0.00')

        total_base += it.base_subtotal
        total_iva += it.iva_subtotal

    # Prefetch pagos una sola vez (evita N+1 de amount_paid / has_payment_record)
    payment_records = list(q.payments.select_related('created_by').all())
    payments_total = sum((Decimal(str(p.amount or 0)) for p in payment_records), Decimal('0.00'))
    has_payment_proof_image = bool(getattr(q, 'payment_proof', None)) or any(
        bool(getattr(p, 'proof', None)) for p in payment_records
    )
    fully_paid_statuses = _fully_paid_statuses()
    if q.order_status in fully_paid_statuses:
        amount_paid = Decimal(str(q.total or 0))
    elif payments_total > 0:
        amount_paid = payments_total
    elif q.partial_payment_amount is not None:
        amount_paid = Decimal(str(q.partial_payment_amount))
    else:
        amount_paid = Decimal('0.00')
    written_off_amount = Decimal(str(q.written_off_amount or 0))
    remaining_balance = Decimal(str(q.total or 0)) - amount_paid - written_off_amount
    if remaining_balance < 0:
        remaining_balance = Decimal('0.00')
    has_payment_record = bool(payment_records) or bool(getattr(q, 'payment_proof', None))

    # has_rental sin query extra: mirar ítems ya cargados
    has_rental_items = any(
        getattr(getattr(it, 'product', None), 'product_type', None) == 'rental'
        for it in items
    )

    # Snapshot: solo si faltan datos (evita WRITE en cada GET)
    needs_snapshot = (
        q.existing_client_id
        and (
            not (q.client_name or '').strip()
            or not (q.client_email or '').strip()
            or not (q.client_departamento or '').strip()
            or not (q.client_city or '').strip()
            or q.client_kind in ('', 'existing')
        )
    )
    if needs_snapshot:
        q.sync_client_snapshot_from_profile(save=True)

    # Cierre legado solo si hace falta
    if q.order_status in fully_paid_statuses and q.quotation_status != 'cerrada':
        _close_quotation_on_full_payment(q)
        q.save(update_fields=['quotation_status', 'updated_at'])

    # Secciones secundarias (DIAN / alquiler / reseña) se cargan por AJAX
    embed = _quotation_wants_embed(request)
    return render(
        request,
        'store/quotation_detail.html',
        {
            'quote': q,
            'items': items,
            'expires_at': expires_at,
            'total_base': total_base,
            'total_iva': total_iva,
            'rental_requirements': None,
            'delivery_acta': None,
            'service_review': None,
            'redeemed_bonus': None,
            'has_rental_items': has_rental_items,
            'is_fully_paid': (q.order_status in fully_paid_statuses and has_payment_record)
            or q.order_status in fully_paid_statuses,
            'is_quote_closed': q.quotation_status == 'cerrada' or q.order_status in fully_paid_statuses,
            'can_edit_quote': _quotation_can_edit(q),
            'client_wa': _quotation_client_wa_urls(q, request=request),
            'ask_send_client_wa': bool(
                request.user.is_staff and request.GET.get('enviar_wa') == '1'
            ),
            'ask_send_payment_receipt': bool(
                request.user.is_staff and request.GET.get('enviar_recibo') == '1'
            ),
            'ask_payment': (
                q.payments.filter(id=int(request.GET.get('payment_id'))).first()
                if str(request.GET.get('payment_id') or '').isdigit()
                else None
            ),
            'payment_records': payment_records,
            'amount_paid': amount_paid,
            'written_off_amount': written_off_amount,
            'remaining_balance': remaining_balance,
            'has_payment_proof_image': has_payment_proof_image,
            'has_payment_record': has_payment_record,
            'combo_booking': combo_booking,
            'dian_invoice': None,
            'lazy_load_extras': True,
            'embed': embed,
        },
    )


def quotation_ajax_detail_extras(request, quotation_id):
    """HTML diferido: menú DIAN/alquiler + tarjeta de bono + badge reseña."""
    from django.template.loader import render_to_string
    from store.dian.models import DianElectronicInvoice

    q = get_object_or_404(
        Quotation.objects.select_related('existing_client', 'created_by'),
        id=quotation_id,
    )
    items = list(q.items.select_related('product').all())
    has_rental_items = any(
        getattr(getattr(it, 'product', None), 'product_type', None) == 'rental'
        for it in items
    )

    rental_requirements = None
    delivery_acta = None
    if has_rental_items:
        rental_requirements = RentalContractRequirements.objects.filter(quotation=q).first()
        delivery_acta = RentalDeliveryActa.objects.filter(quotation=q).first()

    service_review = QuotationServiceReview.objects.filter(quotation=q).first()
    redeemed_bonus = ServiceBonusCoupon.objects.filter(
        redeemed_on_quotation=q, status='redeemed',
    ).first()
    dian_invoice = DianElectronicInvoice.objects.filter(quotation=q).first()

    fully_paid = q.order_status in _fully_paid_statuses()
    ctx = {
        'quote': q,
        'has_rental_items': has_rental_items,
        'rental_requirements': rental_requirements,
        'delivery_acta': delivery_acta,
        'service_review': service_review,
        'redeemed_bonus': redeemed_bonus,
        'dian_invoice': dian_invoice,
        'is_fully_paid': fully_paid,
        'can_edit_quote': _quotation_can_edit(q),
    }
    actions_html = render_to_string(
        'store/partials/quotation_detail_extras_actions.html', ctx, request=request,
    )
    bonus_html = render_to_string(
        'store/partials/quotation_detail_extras_bonus.html', ctx, request=request,
    )
    review_ok = bool(service_review and getattr(service_review, 'is_submitted', False))
    dian_label = 'Ver FE DIAN' if dian_invoice else 'Emitir FE DIAN'
    return JsonResponse({
        'ok': True,
        'actions_html': actions_html,
        'bonus_html': bonus_html,
        'review_ok': review_ok,
        'dian_label': dian_label,
    })


@staff_member_required
def quotation_schedule(request, quotation_id):
    """Agendar un evento en el calendario a partir de una cotización ya generada."""
    from datetime import datetime as _dt

    q = get_object_or_404(
        Quotation.objects.select_related('existing_client', 'created_by'),
        id=quotation_id,
    )
    try:
        existing = q.combo_booking
    except ComboBooking.DoesNotExist:
        existing = None
    if existing:
        messages.info(request, f'Esta cotización ya está agendada (#{existing.id}).')
        return redirect(
            reverse('store:inventory_combo_booking_edit', kwargs={'booking_id': existing.id})
            + f'?next={reverse("store:quotation_detail", kwargs={"quotation_id": q.id})}'
        )

    combo = get_event_portfolio_combo()
    if not combo:
        messages.error(
            request,
            'No hay Portafolio de eventos configurado para agendar. Revisa el combo operativo.',
        )
        return redirect('store:quotation_detail', quotation_id=q.id)

    # Prefill fecha desde notas "Fecha evento: DD/MM/YYYY [HH:MM]"
    prefill_date = ''
    prefill_end = ''
    prefill_time = ''
    notes_src = q.notes or ''
    m = _FECHA_EVENTO_NOTE_RE.search(notes_src)
    if m:
        try:
            prefill_date = _dt.strptime(m.group(1), '%d/%m/%Y').date().isoformat()
        except ValueError:
            prefill_date = ''
        if m.group(2):
            prefill_time = m.group(2)
        if m.group(3):
            try:
                prefill_end = _dt.strptime(m.group(3), '%d/%m/%Y').date().isoformat()
            except ValueError:
                prefill_end = ''

    form_error = ''
    if request.method == 'POST':
        try:
            event_date_raw = (request.POST.get('event_date') or '').strip()
            if not event_date_raw:
                raise ValidationError('La fecha del evento es obligatoria.')
            try:
                event_date = _dt.strptime(event_date_raw, '%Y-%m-%d').date()
            except ValueError:
                raise ValidationError('Fecha del evento inválida.')
            event_end_date = _parse_event_end_date(request.POST.get('event_end_date'), event_date)

            event_time = None
            event_time_raw = (request.POST.get('event_time') or '').strip()
            if event_time_raw:
                try:
                    event_time = _dt.strptime(event_time_raw, '%H:%M').time()
                except ValueError:
                    try:
                        event_time = _dt.strptime(event_time_raw, '%H:%M:%S').time()
                    except ValueError:
                        raise ValidationError('Hora del evento inválida.')

            location_text = (request.POST.get('location_text') or '').strip()
            maps_url = (request.POST.get('maps_url') or '').strip()
            notes = (request.POST.get('notes') or '').strip()
            status = (request.POST.get('status') or 'agendado').strip()
            valid_statuses = {c[0] for c in ComboBooking.STATUS_CHOICES}
            if status not in valid_statuses:
                status = 'agendado'

            client_name = (
                (q.display_client_name if hasattr(q, 'display_client_name') else '')
                or (q.client_name or '')
                or 'Cliente'
            ).strip()
            client_phone = (
                (getattr(q, 'display_client_phone', None) or q.client_phone or '')
            ).strip()
            client_email = (q.client_email or '').strip()
            client_document = (
                (getattr(q, 'display_client_document', None) or q.client_document or '')
            ).strip()
            client_departamento = (
                (getattr(q, 'display_client_departamento', None) or q.client_departamento or '')
            ).strip()
            client_city = (
                (getattr(q, 'display_client_city', None) or q.client_city or '')
            ).strip()
            if not client_departamento:
                client_departamento = _combo_dept_from_city(client_city)
            client_kind = (q.client_kind or 'natural').strip() or 'natural'

            booking = ComboBooking(
                combo=combo,
                quotation=q,
                created_by=request.user if request.user.is_authenticated else None,
                existing_client=q.existing_client,
                client_kind=client_kind if client_kind in dict(ComboBooking.CLIENT_KIND_CHOICES) else 'natural',
                client_name=client_name[:200],
                client_email=client_email,
                client_phone=client_phone[:64],
                client_document=client_document[:30],
                client_departamento=client_departamento[:100],
                client_city=client_city[:100],
                event_date=event_date,
                event_end_date=event_end_date,
                event_time=event_time,
                location_text=location_text[:500],
                maps_url=maps_url[:500],
                package_price=Decimal(str(q.total or 0)),
                notes=notes,
                status=status,
            )
            booking.save()

            _sync_quotation_event_date_note(q, event_date, event_time, location_text, event_end_date)

            messages.success(
                request,
                f'Evento agendado el {_format_event_when(event_date, event_end_date, event_time)}'
                + ' en el Portafolio de eventos.',
            )
            try:
                wa_ok = bool(_notify_wa_combo_booking(booking, request=request, event='nuevo'))
                if not wa_ok:
                    messages.warning(request, 'Quedó agendado, pero no se pudo notificar a WhatsApp.')
            except Exception:
                logger.exception('Error notificando WA al agendar desde cotización #%s', q.id)
                messages.warning(request, 'Quedó agendado, pero no se pudo notificar a WhatsApp.')

            return redirect('store:quotation_detail', quotation_id=q.id)
        except ValidationError as e:
            form_error = str(getattr(e, 'message', e))
            messages.error(request, form_error)
        except Exception:
            logger.exception('Error agendando cotización #%s', q.id)
            form_error = 'No se pudo agendar. Revisa los datos e intenta de nuevo.'
            messages.error(request, form_error)

    return render(request, 'store/quotation_schedule.html', {
        'quote': q,
        'portfolio_combo': combo,
        'prefill_date': request.POST.get('event_date') or prefill_date,
        'prefill_end': request.POST.get('event_end_date') or prefill_end,
        'prefill_time': request.POST.get('event_time') or prefill_time,
        'prefill_location': request.POST.get('location_text') or '',
        'prefill_maps': request.POST.get('maps_url') or '',
        'prefill_notes': request.POST.get('notes') or '',
        'prefill_status': request.POST.get('status') or 'agendado',
        'status_choices': ComboBooking.STATUS_CHOICES,
        'form_error': form_error,
        'client_name': getattr(q, 'display_client_name', None) or q.client_name or 'Cliente',
        'client_phone': q.client_phone or '',
    })



def _infer_quotation_list_unit_price(product, unit_price) -> Decimal:
    """Infer catalog/tariff list price for a saved quotation line (legacy items)."""
    unit = unit_price if unit_price is not None else Decimal('0.00')
    if not product:
        return unit
    if getattr(product, 'is_rental', False) or getattr(product, 'product_type', '') == 'rental':
        tariffs = [
            rp.price
            for rp in product.rental_prices.filter(is_active=True)
            if rp.price is not None
        ]
        if tariffs:
            above = [t for t in tariffs if t >= unit]
            return min(above) if above else max(tariffs)
    catalog = getattr(product, 'price', None) or getattr(product, 'selling_price', None)
    if catalog is None:
        return unit
    return catalog if catalog >= unit else unit


def _normalize_pdf_iva_mode(raw) -> str:
    """Return 'with_iva' or 'no_iva' from request/query values."""
    value = str(raw or '').strip().lower()
    if value in ('0', 'false', 'no', 'sin', 'sin-iva', 'sin_iva', 'no_iva', 'no-iva'):
        return 'no_iva'
    return 'with_iva'


def _quotation_added_iva(amount) -> tuple:
    """IVA agregado al valor del servicio. Devuelve (base, iva, total con IVA)."""
    base = Decimal(str(amount or 0))
    iva = (base * IVA_RATE).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return base, iva, base + iva


def _quotation_event_location_payload(quote: Quotation) -> dict:
    """Fecha y dirección del evento asociadas a la cotización (agenda, requisitos o notas)."""
    event_date = None
    event_end_date = None
    event_time = None
    location_text = ''
    maps_url = ''

    booking = None
    try:
        booking = quote.combo_booking
    except Exception:
        booking = None
    if booking:
        event_date = booking.event_date
        event_end_date = booking.event_end_date if booking.spans_multiple_days else None
        event_time = booking.event_time
        location_text = (booking.location_text or '').strip()
        maps_url = (booking.maps_url or '').strip()

    if not location_text:
        try:
            reqs = quote.rental_requirements
        except Exception:
            reqs = None
        if reqs:
            location_text = (reqs.location_text or '').strip() or location_text
            maps_url = (reqs.maps_url or '').strip() or maps_url

    notes = quote.notes or ''
    if not event_date:
        m = _FECHA_EVENTO_NOTE_RE.search(notes)
        if m:
            try:
                from datetime import datetime as _dt
                event_date = _dt.strptime(m.group(1), '%d/%m/%Y').date()
                if m.group(2):
                    event_time = _dt.strptime(m.group(2), '%H:%M').time()
                if m.group(3):
                    parsed_end = _dt.strptime(m.group(3), '%d/%m/%Y').date()
                    if parsed_end > event_date:
                        event_end_date = parsed_end
            except ValueError:
                pass

    if not location_text:
        loc_m = re.search(r'^Dirección evento:\s*(.+)$', notes, flags=re.MULTILINE | re.IGNORECASE)
        if loc_m:
            location_text = loc_m.group(1).strip()[:500]

    if not location_text and notes.strip():
        # Checkout guarda "dirección | Punto de referencia: … | Ubicación (mapa): …"
        first = notes.split('|')[0].strip()
        low = first.lower()
        if first and not low.startswith('fecha evento') and not low.startswith('sabores granizado') and not low.startswith('dirección evento'):
            location_text = first[:500]
        map_m = re.search(r'Ubicación \(mapa\):\s*(\S+)', notes, flags=re.IGNORECASE)
        if map_m and not maps_url:
            maps_url = map_m.group(1).strip()

    quote_city = (getattr(quote, 'display_client_city', None) or quote.client_city or '').strip()
    quote_depto = (
        getattr(quote, 'display_client_departamento', None) or quote.client_departamento or ''
    ).strip()
    event_city = ''
    event_depto = ''
    if booking:
        event_city = (booking.client_city or '').strip()
        event_depto = (booking.client_departamento or '').strip()

    client_is_registered = bool(getattr(quote, 'existing_client_id', None))
    if client_is_registered:
        bill_city = quote_city
        bill_departamento = quote_depto
    else:
        # Cliente no registrado: ciudad/depto del evento (agenda) o de la cotización
        bill_city = event_city or quote_city
        bill_departamento = event_depto or quote_depto

    return {
        'event_date': event_date,
        'event_end_date': event_end_date,
        'event_time': event_time,
        'event_location': location_text,
        'event_maps_url': maps_url,
        'client_street_address': '',
        'client_is_registered': client_is_registered,
        'bill_city': bill_city,
        'bill_departamento': bill_departamento,
        'has_event': bool(event_date or location_text),
    }


def _quotation_pdf_context(quote: Quotation, iva_mode: str = 'with_iva', doc_type: str = 'cotizacion') -> dict:
    """Shared context for quotation PDF HTML / xhtml2pdf."""
    quote.sync_client_snapshot_from_profile(save=True)
    show_iva = _normalize_pdf_iva_mode(iva_mode) == 'with_iva'
    is_factura = (doc_type or 'cotizacion') == 'factura'
    is_paid = _quotation_is_fully_paid(quote) or quote.order_status in _fully_paid_statuses()
    items = quote.items.select_related('product', 'product__category').prefetch_related(
        'product__rental_prices',
        'line_images',
    ).all()
    expires_at = quote.created_at + timedelta(days=1)
    event_info = _quotation_event_location_payload(quote)

    total_base = Decimal('0.00')
    total_iva = Decimal('0.00')
    for it in items:
        if show_iva:
            it.base_unit, it.iva_unit, _unit_with_iva = _quotation_added_iva(it.unit_price)
            it.base_subtotal, it.iva_subtotal, _line_with_iva = _quotation_added_iva(it.subtotal)
        else:
            it.base_unit = Decimal(str(it.unit_price or 0))
            it.iva_unit = Decimal('0.00')
            it.base_subtotal = Decimal(str(it.subtotal or 0))
            it.iva_subtotal = Decimal('0.00')
        try:
            list_price = it.list_unit_price
            if list_price is None:
                list_price = _infer_quotation_list_unit_price(it.product, it.unit_price)
            it.original_unit_price = list_price
            diff = list_price - it.unit_price
            it.discount_unit = diff if diff > 0 else Decimal('0.00')
            if list_price and list_price > 0 and diff > 0:
                it.discount_percent = (diff / list_price * Decimal('100')).quantize(
                    Decimal('0.01'), rounding=ROUND_HALF_UP
                )
            else:
                it.discount_percent = Decimal('0.00')
        except Exception:
            it.original_unit_price = it.unit_price
            it.discount_unit = Decimal('0.00')
            it.discount_percent = Decimal('0.00')
        name = (getattr(it, 'display_name', None) or '').strip() or 'P'
        it.thumb_initial = name[:1].upper()
        total_base += it.base_subtotal
        total_iva += it.iva_subtotal

    if show_iva:
        total_base, total_iva, pdf_total = _quotation_added_iva(quote.total)
    else:
        total_base = Decimal(str(quote.total or 0))
        total_iva = Decimal('0.00')
        pdf_total = total_base

    notes_raw = (quote.notes or '').strip()
    notes_lines = []
    for line in notes_raw.splitlines():
        low = line.strip().lower()
        if not low:
            continue
        if low.startswith('fecha evento:') or low.startswith('dirección evento:') or low.startswith('direccion evento:'):
            continue
        notes_lines.append(line.strip())
    notes_display = '\n'.join(notes_lines).strip()

    return {
        'quote': quote,
        'items': items,
        'expires_at': expires_at,
        'total_base': total_base,
        'total_iva': total_iva,
        'pdf_total': pdf_total,
        'show_iva': show_iva,
        'iva_mode': 'with_iva' if show_iva else 'no_iva',
        'payment_methods': [],
        'site_settings': SiteSettings.load(),
        'for_pdf_engine': True,
        'doc_type': 'factura' if is_factura else 'cotizacion',
        'is_factura': is_factura,
        'is_paid': is_paid,
        'show_paid_watermark': is_paid or is_factura,
        'notes_display': notes_display,
        **event_info,
    }


def _pdf_img_cache_dir() -> str:
    import tempfile
    from django.conf import settings

    folder = os.path.join(
        str(getattr(settings, 'PDF_CACHE_ROOT', None) or os.path.join(settings.MEDIA_ROOT, 'quotations', 'pdf_cache')),
        'img',
    )
    try:
        os.makedirs(folder, exist_ok=True)
        return folder
    except OSError:
        folder = os.path.join(tempfile.gettempdir(), 'frozz_pdf_img')
        os.makedirs(folder, exist_ok=True)
        return folder


def _pdf_cached_image(cache_key: str) -> str:
    if not cache_key:
        return ''
    folder = _pdf_img_cache_dir()
    for ext in ('.jpg', '.png'):
        path = os.path.join(folder, cache_key + ext)
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            return path
    return ''


def _pdf_shrink_image(src_path: str, cache_key: str = '') -> str:
    """Reduce fotos grandes antes de incrustarlas en el PDF."""
    import hashlib

    ext = os.path.splitext(src_path or '')[1].lower()
    if ext not in {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.bmp'}:
        return src_path
    if not cache_key:
        try:
            st = os.stat(src_path)
            cache_key = hashlib.md5(f'{src_path}:{st.st_size}:{int(st.st_mtime)}'.encode()).hexdigest()
        except OSError:
            return src_path
    cached = _pdf_cached_image(cache_key)
    if cached:
        return cached
    try:
        from PIL import Image
    except Exception:
        return src_path
    try:
        with Image.open(src_path) as im:
            has_alpha = im.mode in ('RGBA', 'LA') or (im.mode == 'P' and 'transparency' in im.info)
            if has_alpha:
                im = im.convert('RGBA')
            else:
                im = im.convert('RGB')
            max_side = 640
            width, height = im.size
            if max(width, height) > max_side:
                scale = max_side / float(max(width, height))
                im = im.resize(
                    (max(1, int(width * scale)), max(1, int(height * scale))),
                    Image.Resampling.LANCZOS,
                )
            out_ext = '.png' if has_alpha else '.jpg'
            out_path = os.path.join(_pdf_img_cache_dir(), cache_key + out_ext)
            if has_alpha:
                im.save(out_path, 'PNG', optimize=True)
            else:
                im.save(out_path, 'JPEG', quality=72, optimize=True)
        return out_path
    except Exception:
        return src_path


def _pdf_link_callback(uri, rel):
    """Resolve static/media URIs for xhtml2pdf (incluye URLs públicas de Supabase)."""
    from django.conf import settings
    from django.contrib.staticfiles import finders
    from urllib.parse import unquote, urlparse
    import hashlib
    import tempfile

    raw = unquote(uri or '')
    parsed = urlparse(raw)

    def _local_media_if_exists(rel_name: str) -> str:
        rel_name = (rel_name or '').lstrip('/').replace('\\', '/')
        if not rel_name:
            return ''
        local_path = os.path.join(settings.MEDIA_ROOT, rel_name)
        return local_path if os.path.isfile(local_path) else ''

    # URL absoluta (Supabase Storage u otra CDN)
    if parsed.scheme in ('http', 'https'):
        cache_key = hashlib.md5(raw.encode('utf-8')).hexdigest()
        cached = _pdf_cached_image(cache_key)
        if cached:
            return cached
        bucket = getattr(settings, 'SUPABASE_STORAGE_BUCKET', '') or ''
        marker = f'/storage/v1/object/public/{bucket}/' if bucket else ''
        if marker and marker in (parsed.path or ''):
            local_copy = _local_media_if_exists(unquote(parsed.path.split(marker, 1)[1]))
            if local_copy:
                return _pdf_shrink_image(local_copy, cache_key=cache_key)
        try:
            import requests
            resp = requests.get(raw, timeout=20)
            resp.raise_for_status()
            suffix = os.path.splitext(parsed.path)[1] or '.bin'
            fd, tmp_path = tempfile.mkstemp(prefix='pdfimg_', suffix=suffix)
            with os.fdopen(fd, 'wb') as fh:
                fh.write(resp.content)
            shrunk = _pdf_shrink_image(tmp_path, cache_key=cache_key)
            if shrunk != tmp_path:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            return shrunk
        except Exception:
            # No devolver la URL remota: xhtml2pdf reintenta y puede colgar/fallar el visor.
            return ''

    path_only = parsed.path or raw

    if path_only.startswith(settings.MEDIA_URL):
        rel_name = path_only.replace(settings.MEDIA_URL, '', 1).lstrip('/')
        local_copy = _local_media_if_exists(rel_name)
        if local_copy:
            path = local_copy
        else:
            supabase_url = getattr(settings, 'SUPABASE_URL', '') or ''
            bucket = getattr(settings, 'SUPABASE_STORAGE_BUCKET', '') or ''
            if supabase_url and bucket and getattr(settings, 'USE_SUPABASE_MEDIA', False):
                return _pdf_link_callback(
                    f'{supabase_url.rstrip("/")}/storage/v1/object/public/{bucket}/{rel_name}',
                    rel,
                )
            path = os.path.join(settings.MEDIA_ROOT, rel_name)
    elif path_only.startswith(settings.STATIC_URL):
        path = finders.find(path_only.replace(settings.STATIC_URL, '', 1))
    elif path_only.startswith('/static/'):
        path = finders.find(path_only.replace('/static/', '', 1))
    elif path_only.startswith('/media/'):
        path = os.path.join(settings.MEDIA_ROOT, path_only.replace('/media/', '', 1))
    else:
        path = path_only
    if not path:
        return uri
    if isinstance(path, (list, tuple)):
        path = path[0]
    if os.path.isfile(path):
        lower = str(path).lower()
        if lower.endswith(('.ttf', '.otf', '.ttc', '.woff', '.woff2')):
            return path
        return _pdf_shrink_image(path)
    return path


def _xhtml2pdf_windows_font_patch():
    """xhtml2pdf copia fuentes a NamedTemporaryFile; en Windows el handle
    queda abierto y reportlab no puede reabrir la ruta (PermissionError)."""
    from contextlib import contextmanager, nullcontext
    import tempfile

    if os.name != 'nt':
        return nullcontext()

    @contextmanager
    def _patch():
        orig = tempfile.NamedTemporaryFile
        leftovers: list[str] = []

        def _named(*args, **kwargs):
            kwargs['delete'] = False
            tmp = orig(*args, **kwargs)
            try:
                leftovers.append(tmp.name)
            except Exception:
                pass
            return tmp

        tempfile.NamedTemporaryFile = _named  # type: ignore[assignment]
        try:
            yield
        finally:
            tempfile.NamedTemporaryFile = orig  # type: ignore[assignment]
            for name in leftovers:
                try:
                    os.remove(name)
                except OSError:
                    pass

    return _patch()


# Bump cuando cambie el diseño del HTML de cotización (invalida caché PDF).
_QUOTATION_PDF_TEMPLATE_VERSION = 'v5-iva-agregado'


def _quotation_pdf_cache_path(quote: Quotation, iva_mode: str = 'with_iva', doc_type: str = 'cotizacion') -> str:
    """Disk cache path for generated quotation PDF (local media o /tmp en serverless)."""
    from django.conf import settings

    mode = _normalize_pdf_iva_mode(iva_mode)
    kind = 'fac' if doc_type == 'factura' else 'cot'
    paid = 'pagado' if _quotation_is_fully_paid(quote) or quote.order_status in _fully_paid_statuses() else 'abierto'
    stamp = quote.updated_at.strftime('%Y%m%d%H%M%S') if quote.updated_at else '0'
    folder = str(getattr(settings, 'PDF_CACHE_ROOT', None) or os.path.join(settings.MEDIA_ROOT, 'quotations', 'pdf_cache'))
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        # Último recurso en entornos read-only
        folder = os.path.join('/tmp', 'frozz_pdf_cache')
        os.makedirs(folder, exist_ok=True)
    return os.path.join(
        folder,
        f'COT{quote.id}-{stamp}-{mode}-{kind}-{paid}-{_QUOTATION_PDF_TEMPLATE_VERSION}.pdf',
    )


def _build_quotation_pdf_bytes(quote: Quotation, iva_mode: str = 'with_iva', doc_type: str = 'cotizacion'):
    """Generate PDF bytes with xhtml2pdf (cached by quote.updated_at + iva mode). Returns (bytes|None, error)."""
    mode = _normalize_pdf_iva_mode(iva_mode)
    kind = 'factura' if doc_type == 'factura' else 'cotizacion'
    cache_path = _quotation_pdf_cache_path(quote, mode, kind)
    try:
        if os.path.isfile(cache_path):
            with open(cache_path, 'rb') as fh:
                data = fh.read()
            if data.startswith(b'%PDF'):
                return data, None
    except OSError:
        pass

    try:
        from django.template.loader import get_template
        from xhtml2pdf import pisa
        from io import BytesIO
    except ImportError:
        return None, 'xhtml2pdf no está instalado'

    template = get_template('store/quotation_pdf.html')
    html = template.render(_quotation_pdf_context(quote, iva_mode=mode, doc_type=kind))
    result = BytesIO()
    with _xhtml2pdf_windows_font_patch():
        pdf = pisa.pisaDocument(
            BytesIO(html.encode('utf-8')),
            result,
            encoding='utf-8',
            link_callback=_pdf_link_callback,
        )
    if pdf.err:
        return None, f'Error generando PDF: {pdf.err}'
    data = result.getvalue()
    try:
        # Limpia caches viejos de esta cotización (ambos modos)
        folder = os.path.dirname(cache_path)
        for name in os.listdir(folder):
            if name.startswith(f'COT{quote.id}-') and name.endswith('.pdf'):
                old = os.path.join(folder, name)
                if old != cache_path:
                    try:
                        os.remove(old)
                    except OSError:
                        pass
        with open(cache_path, 'wb') as fh:
            fh.write(data)
    except OSError:
        logger.exception('No se pudo cachear PDF de cotización %s', quote.id)
    return data, None


@xframe_options_sameorigin
def quotation_pdf(request, quotation_id):
    """Visor PDF de cotización (iframe) con descarga rápida."""
    q = get_object_or_404(Quotation.objects.select_related('existing_client', 'created_by'), id=quotation_id)
    iva_mode = _normalize_pdf_iva_mode(request.GET.get('iva'))
    iva_qs = '1' if iva_mode == 'with_iva' else '0'
    doc_type = 'factura' if str(request.GET.get('tipo') or '').lower() in ('factura', 'invoice', 'fac') else 'cotizacion'
    safe_client = slugify(q.client_name or 'sin-cliente')[:40]
    mode_label = 'con-iva' if iva_mode == 'with_iva' else 'sin-iva'
    prefix = 'FAC' if doc_type == 'factura' else 'COT'
    filename = f"{prefix}{q.id}-{q.created_at.strftime('%Y-%m-%d')}-{safe_client}-{mode_label}.pdf"
    file_url = (
        reverse('store:quotation_pdf_file', kwargs={'quotation_id': q.id})
        + f'?iva={iva_qs}&tipo={"factura" if doc_type == "factura" else "cotizacion"}'
    )
    return render(request, 'store/quotation_pdf_viewer.html', {
        'quote': q,
        'filename': filename,
        'iva_mode': iva_mode,
        'show_iva': iva_mode == 'with_iva',
        'is_factura': doc_type == 'factura',
        'is_paid': _quotation_is_fully_paid(q) or q.order_status in _fully_paid_statuses(),
        'pdf_file_url': file_url,
        'pdf_download_url': file_url + '&download=1',
        'pdf_total': _quotation_added_iva(q.total)[2] if iva_mode == 'with_iva' else Decimal(str(q.total or 0)),
        'pdf_with_iva_url': reverse('store:quotation_pdf', kwargs={'quotation_id': q.id})
            + f'?iva=1&tipo={"factura" if doc_type == "factura" else "cotizacion"}',
        'pdf_no_iva_url': reverse('store:quotation_pdf', kwargs={'quotation_id': q.id})
            + f'?iva=0&tipo={"factura" if doc_type == "factura" else "cotizacion"}',
    })


@xframe_options_sameorigin
def quotation_pdf_file(request, quotation_id):
    """Sirve el PDF binario (inline para el visor, attachment para descargar)."""
    q = get_object_or_404(Quotation.objects.select_related('existing_client', 'created_by'), id=quotation_id)
    iva_mode = _normalize_pdf_iva_mode(request.GET.get('iva'))
    iva_qs = '1' if iva_mode == 'with_iva' else '0'
    doc_type = 'factura' if str(request.GET.get('tipo') or '').lower() in ('factura', 'invoice', 'fac') else 'cotizacion'
    if doc_type == 'factura' and not (
        _quotation_is_fully_paid(q) or q.order_status in _fully_paid_statuses()
    ):
        return HttpResponse(
            'La factura solo está disponible cuando el pago es total.',
            content_type='text/plain; charset=utf-8',
            status=403,
        )
    pdf_bytes, err = _build_quotation_pdf_bytes(q, iva_mode=iva_mode, doc_type=doc_type)
    if not pdf_bytes:
        # Evitar HTML (con X-Frame-Options deny / redirects) dentro del iframe del visor.
        msg = err or 'No se pudo generar el PDF'
        return HttpResponse(
            f'<html><body style="font-family:sans-serif;padding:2rem;background:#111;color:#eee;">'
            f'<h3>No se pudo mostrar el PDF</h3><p>{msg}</p>'
            f'<p><a style="color:#93c5fd;" href="{reverse("store:quotation_pdf_file", kwargs={"quotation_id": q.id})}?iva={iva_qs}&tipo={doc_type}&download=1">'
            f'Descargar de nuevo</a></p></body></html>',
            content_type='text/html; charset=utf-8',
            status=500,
        )

    safe_client = slugify(q.client_name or 'sin-cliente')[:40]
    mode_label = 'con-iva' if iva_mode == 'with_iva' else 'sin-iva'
    prefix = 'FAC' if doc_type == 'factura' else 'COT'
    filename = f"{prefix}{q.id}-{q.created_at.strftime('%Y-%m-%d')}-{safe_client}-{mode_label}.pdf"
    as_download = str(request.GET.get('download') or '') in ('1', 'true', 'yes')
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    disposition = 'attachment' if as_download else 'inline'
    response['Content-Disposition'] = f'{disposition}; filename="{filename}"'
    response['Content-Length'] = str(len(pdf_bytes))
    response['Cache-Control'] = 'private, max-age=60'
    response['X-Frame-Options'] = 'SAMEORIGIN'
    return response


@staff_member_required
def quotation_invoice_download(request, quotation_id):
    """Descarga directa de factura (solo con pago total)."""
    q = get_object_or_404(Quotation.objects.select_related('existing_client', 'created_by'), id=quotation_id)
    if not (_quotation_is_fully_paid(q) or q.order_status in _fully_paid_statuses()):
        messages.warning(request, 'La factura solo está disponible cuando el pago es total.')
        return redirect('store:quotation_detail', quotation_id=q.id)
    iva_mode = _normalize_pdf_iva_mode(request.GET.get('iva', '1'))
    return redirect(
        reverse('store:quotation_pdf_file', kwargs={'quotation_id': q.id})
        + f'?iva={"1" if iva_mode == "with_iva" else "0"}&tipo=factura&download=1'
    )


_MESES_ES = (
    'enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio',
    'julio', 'agosto', 'septiembre', 'octubre', 'noviembre', 'diciembre',
)


def _format_fecha_larga(dt) -> str:
    if not dt:
        return ''
    return f'{dt.day} de {_MESES_ES[dt.month - 1]} de {dt.year}'


_FREIGHT_KEYWORDS = ('transporte', 'flete', 'carromoto', 'envío', 'envio', 'domicilio', 'logística', 'logistica')


def _cuenta_cobro_operation_type(item) -> str:
    if not item.product_id:
        return 'Servicio'
    ptype = getattr(item.product, 'product_type', '') or ''
    if ptype == 'rental':
        return 'Arrendamiento'
    return 'Venta'


def _cuenta_cobro_is_freight(item) -> bool:
    name = (item.display_name or '').lower()
    return any(k in name for k in _FREIGHT_KEYWORDS)


def _cuenta_cobro_context(quote: Quotation) -> dict:
    """Contexto para cuenta de cobro (Colombia) vinculada a una cotización.

    MixLab opera como persona natural: esta cuenta de cobro NO desglosa ni cobra IVA.
    """
    from .numero_letras import numero_a_letras_pesos

    quote.sync_client_snapshot_from_profile(save=True)
    settings_obj = SiteSettings.load()
    items = list(
        quote.items.select_related('product', 'product__category', 'rental_price').order_by('id')
    )
    issue_date = timezone.now()

    # PN: valores van sin IVA (base = total de línea; IVA = 0)
    charges_iva = False

    total_base = Decimal('0.00')
    total_iva = Decimal('0.00')
    total_discount = Decimal('0.00')
    freight_subtotal = Decimal('0.00')
    other_costs_subtotal = Decimal('0.00')
    service_days = 0

    for it in items:
        it.operation_type = _cuenta_cobro_operation_type(it)
        amount = Decimal(str(it.subtotal or 0)).quantize(Decimal('0.01'))
        if charges_iva:
            base = (amount / (Decimal('1.00') + IVA_RATE)).quantize(Decimal('0.01'))
            iva = (amount - base).quantize(Decimal('0.01'))
            it.iva_rate_label = '19%'
        else:
            base = amount
            iva = Decimal('0.00')
            it.iva_rate_label = '0%'
        it.base_subtotal = base
        it.iva_subtotal = iva
        total_base += base
        total_iva += iva

        list_unit = it.list_unit_price if it.list_unit_price is not None else it.unit_price
        try:
            line_discount = (Decimal(str(list_unit or 0)) - Decimal(str(it.unit_price or 0))) * Decimal(it.quantity or 1)
        except Exception:
            line_discount = Decimal('0.00')
        if line_discount > 0:
            it.line_discount = line_discount.quantize(Decimal('0.01'))
            total_discount += it.line_discount
        else:
            it.line_discount = Decimal('0.00')

        if _cuenta_cobro_is_freight(it):
            freight_subtotal += Decimal(str(it.subtotal or 0))
        elif not it.product_id and it.operation_type == 'Servicio':
            other_costs_subtotal += Decimal(str(it.subtotal or 0))

        if it.product_id and getattr(it.product, 'product_type', '') == 'rental':
            try:
                if it.rental_price_id and it.rental_price and it.rental_price.period_type == 'day':
                    service_days += int(it.quantity or 0)
            except Exception:
                pass

    amount_paid = quote.amount_paid
    quote_total = Decimal(str(quote.total or 0))
    charge_amount = quote.remaining_balance if quote.remaining_balance > 0 else quote_total
    if charge_amount <= 0:
        charge_amount = quote_total

    if quote_total > 0 and charge_amount < quote_total:
        ratio = charge_amount / quote_total
        charge_base = (total_base * ratio).quantize(Decimal('0.01'))
        charge_iva = (total_iva * ratio).quantize(Decimal('0.01'))
        charge_discount = (total_discount * ratio).quantize(Decimal('0.01'))
        charge_freight = (freight_subtotal * ratio).quantize(Decimal('0.01'))
        charge_other = (other_costs_subtotal * ratio).quantize(Decimal('0.01'))
    else:
        charge_base = total_base
        charge_iva = total_iva
        charge_discount = total_discount
        charge_freight = freight_subtotal
        charge_other = other_costs_subtotal

    # Retenciones de referencia — sin reteIVA porque no se cobra IVA
    is_grand_contributor = bool(getattr(settings_obj, 'company_is_grand_contributor', False))
    taxpayer_category_label = 'Gran Contribuyente' if is_grand_contributor else 'Persona natural — no responsable de IVA'

    retefuente_rate = Decimal('0.035')
    reteiva_rate = Decimal('0.15') if charges_iva else Decimal('0')
    ica_per_mille = Decimal(str(getattr(settings_obj, 'cuenta_cobro_ica_per_mille', None) or '9.66'))
    retefuente = (charge_base * retefuente_rate).quantize(Decimal('0.01'))
    reteiva = (charge_iva * reteiva_rate).quantize(Decimal('0.01')) if charges_iva else Decimal('0.00')
    reteica = (charge_base * ica_per_mille / Decimal('1000')).quantize(Decimal('0.01'))

    withholdings_without_reteiva = retefuente + reteica
    total_withholdings = withholdings_without_reteiva + reteiva

    net_after_withholdings = (charge_amount - withholdings_without_reteiva).quantize(Decimal('0.01'))
    net_if_debtor_is_gc = (charge_amount - total_withholdings).quantize(Decimal('0.01'))
    if net_after_withholdings < 0:
        net_after_withholdings = Decimal('0.00')
    if net_if_debtor_is_gc < 0:
        net_if_debtor_is_gc = Decimal('0.00')

    payment_days = int(getattr(settings_obj, 'cuenta_cobro_payment_days', 0) or 0)
    if payment_days <= 0:
        payment_term_label = 'Contado'
    elif payment_days == 1:
        payment_term_label = '1 día'
    else:
        payment_term_label = f'{payment_days} días'
    due_date = issue_date.date() + timedelta(days=payment_days)

    service_location = ''
    try:
        req = getattr(quote, 'rental_requirements', None)
        if req and (req.location_text or '').strip():
            service_location = req.location_text.strip()
    except Exception:
        pass
    if not service_location:
        service_location = quote.display_client_address or ''

    client_vat_regime = 'Responsable de IVA' if quote.is_empresa_client else 'No responsable de IVA'
    company_tax_regime = (getattr(settings_obj, 'company_tax_regime', '') or '').strip()
    if not company_tax_regime or 'común' in company_tax_regime.lower() or 'comun' in company_tax_regime.lower():
        company_tax_regime = 'Persona natural — no responsable de IVA'

    document_number = f'CC-{quote.id}-{issue_date.strftime("%Y%m%d")}'
    dian_resolution = (getattr(settings_obj, 'dian_invoice_resolution', '') or '').strip() or '—'

    return {
        'quote': quote,
        'settings': settings_obj,
        'items': items,
        'issue_date': issue_date,
        'issue_date_text': _format_fecha_larga(issue_date.date()),
        'document_number': document_number,
        'company_tax_regime': company_tax_regime,
        'charges_iva': charges_iva,
        'is_grand_contributor': is_grand_contributor,
        'taxpayer_category_label': taxpayer_category_label,
        'dian_resolution': dian_resolution,
        'client_vat_regime': client_vat_regime,
        'total_base': total_base,
        'total_iva': total_iva,
        'total_discount': total_discount,
        'freight_subtotal': charge_freight,
        'other_costs_subtotal': charge_other,
        'gross_total': quote_total,
        'charge_amount': charge_amount,
        'charge_base': charge_base,
        'charge_iva': charge_iva,
        'charge_discount': charge_discount,
        'amount_paid': amount_paid,
        'amount_in_words': numero_a_letras_pesos(charge_amount),
        'net_after_withholdings': net_after_withholdings,
        'retefuente': retefuente,
        'reteiva': reteiva,
        'reteica': reteica,
        'retefuente_rate_pct': (retefuente_rate * 100).quantize(Decimal('0.01')),
        'reteiva_rate_pct': (reteiva_rate * 100).quantize(Decimal('0.01')),
        'ica_per_mille': ica_per_mille,
        'total_withholdings': total_withholdings,
        'withholdings_without_reteiva': withholdings_without_reteiva,
        'net_if_debtor_is_gc': net_if_debtor_is_gc,
        'payment_term_label': payment_term_label,
        'payment_due_date': due_date,
        'payment_due_date_text': _format_fecha_larga(due_date),
        'service_days': service_days or '—',
        'service_location': service_location or '—',
        'payment_methods': PaymentMethod.objects.filter(is_active=True).order_by('sort_order', 'id'),
        'for_pdf_engine': True,
    }


def _build_cuenta_cobro_pdf_bytes(quote: Quotation):
    """Genera PDF de cuenta de cobro para una cotización."""
    try:
        from django.template.loader import get_template
        from xhtml2pdf import pisa
        from io import BytesIO
    except ImportError:
        return None, 'xhtml2pdf no está instalado'

    template = get_template('store/cuenta_cobro_pdf.html')
    html = template.render(_cuenta_cobro_context(quote))
    result = BytesIO()
    pdf = pisa.pisaDocument(
        BytesIO(html.encode('utf-8')),
        result,
        encoding='utf-8',
        link_callback=_pdf_link_callback,
    )
    if pdf.err:
        return None, f'Error generando cuenta de cobro: {pdf.err}'
    return result.getvalue(), None


@xframe_options_sameorigin
def quotation_cuenta_cobro(request, quotation_id):
    """Visor / descarga de cuenta de cobro asociada a la cotización."""
    q = get_object_or_404(Quotation.objects.select_related('existing_client', 'created_by'), id=quotation_id)
    as_download = str(request.GET.get('download') or '') in ('1', 'true', 'yes')
    pdf_bytes, err = _build_cuenta_cobro_pdf_bytes(q)
    if not pdf_bytes:
        messages.error(request, err or 'No se pudo generar la cuenta de cobro.')
        return redirect('store:quotation_detail', quotation_id=q.id)

    safe_client = slugify(q.client_name or 'sin-cliente')[:40]
    filename = f"CUENTA-COBRO-COT{q.id}-{timezone.now().strftime('%Y-%m-%d')}-{safe_client}.pdf"
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    disposition = 'attachment' if as_download else 'inline'
    response['Content-Disposition'] = f'{disposition}; filename="{filename}"'
    response['Content-Length'] = str(len(pdf_bytes))
    response['Cache-Control'] = 'private, max-age=60'
    response['X-Frame-Options'] = 'SAMEORIGIN'
    return response


def _quotation_rental_items(quote: Quotation):
    return list(
        quote.items.select_related('product', 'product__category', 'rental_price')
        .filter(product__product_type='rental')
        .order_by('id')
    )


def _rental_contract_context(quote: Quotation) -> dict:
    """Context for rental equipment contract PDF."""
    quote.sync_client_snapshot_from_profile(save=True)
    settings_obj = SiteSettings.load()
    rental_items = _quotation_rental_items(quote)
    equipment = []
    deposit_examples = []
    for it in rental_items:
        p = it.product
        tariffs = list(p.rental_prices.filter(is_active=True).order_by('order', 'period_type'))
        commercial = p.rental_commercial_value
        deposit_8pct = None
        if commercial is not None and commercial > 0:
            deposit_8pct = (commercial * Decimal('0.08')).quantize(Decimal('0.01'))
        entry = {
            'item': it,
            'product': p,
            'period_label': it.rental_price.get_period_type_display() if it.rental_price_id else 'Alquiler',
            'tariffs': tariffs,
            'commercial_value': commercial,
            'deposit_8pct': deposit_8pct,
        }
        equipment.append(entry)
        if deposit_8pct is not None:
            deposit_examples.append(entry)
    req = RentalContractRequirements.objects.filter(quotation=quote).first()
    return {
        'quote': quote,
        'settings': settings_obj,
        'equipment': equipment,
        'deposit_examples': deposit_examples,
        'req': req,
        'today': timezone.now() if req and req.client_submitted_at else quote.created_at,
        'for_pdf_engine': True,
        'for_client_download': False,
    }


def _build_rental_contract_pdf_bytes(quote: Quotation):
    """Generate rental contract PDF for quotation rental lines."""
    if not _quotation_rental_items(quote):
        return None, 'Esta cotización no incluye máquinas de alquiler.'

    try:
        from django.template.loader import get_template
        from xhtml2pdf import pisa
        from io import BytesIO
    except ImportError:
        return None, 'xhtml2pdf no está instalado'

    template = get_template('store/rental_contract_pdf.html')
    html = template.render(_rental_contract_context(quote))
    result = BytesIO()
    pdf = pisa.pisaDocument(
        BytesIO(html.encode('utf-8')),
        result,
        encoding='utf-8',
        link_callback=_pdf_link_callback,
    )
    if pdf.err:
        return None, f'Error generando contrato: {pdf.err}'
    return result.getvalue(), None


@xframe_options_sameorigin
def quotation_rental_contract(request, quotation_id):
    """Visor / descarga del contrato de alquiler asociado a la cotización."""
    q = get_object_or_404(Quotation.objects.select_related('existing_client', 'created_by'), id=quotation_id)
    if not q.has_rental_items:
        messages.warning(request, 'Esta cotización no tiene máquinas de alquiler para generar contrato.')
        return redirect('store:quotation_detail', quotation_id=q.id)

    as_download = str(request.GET.get('download') or '') in ('1', 'true', 'yes')
    pdf_bytes, err = _build_rental_contract_pdf_bytes(q)
    if not pdf_bytes:
        messages.error(request, err or 'No se pudo generar el contrato.')
        return redirect('store:quotation_detail', quotation_id=q.id)

    safe_client = slugify(q.client_name or 'sin-cliente')[:40]
    filename = f"CONTRATO-ALQUILER-COT{q.id}-{q.created_at.strftime('%Y-%m-%d')}-{safe_client}.pdf"
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    disposition = 'attachment' if as_download else 'inline'
    response['Content-Disposition'] = f'{disposition}; filename="{filename}"'
    response['Content-Length'] = str(len(pdf_bytes))
    response['Cache-Control'] = 'private, max-age=60'
    response['X-Frame-Options'] = 'SAMEORIGIN'
    return response


def _save_data_url_image(field, data_url, filename_prefix):
    """Persist a canvas signature (data:image/png;base64,...) into an ImageField."""
    if not data_url or not str(data_url).startswith('data:image'):
        return False
    match = re.match(r'^data:image/(png|jpeg|jpg);base64,(.+)$', str(data_url).strip(), re.IGNORECASE | re.DOTALL)
    if not match:
        return False
    ext = match.group(1).lower()
    if ext == 'jpeg':
        ext = 'jpg'
    raw = base64.b64decode(match.group(2))
    field.save(f'{filename_prefix}.{ext}', ContentFile(raw), save=False)
    return True


@staff_member_required
def quotation_rental_requirements(request, quotation_id):
    """Captura datos del cliente, firmas digitales y fotos de cédula."""
    q = get_object_or_404(Quotation.objects.select_related('existing_client', 'created_by'), id=quotation_id)
    if not q.has_rental_items:
        messages.warning(request, 'Esta cotización no tiene máquinas de alquiler.')
        return redirect('store:quotation_detail', quotation_id=q.id)

    req, _ = _get_or_create_rental_requirements(q)
    if not req.tenant_name:
        req.tenant_name = q.client_name or ''
    if not req.representative_name:
        settings_obj = SiteSettings.load()
        req.representative_name = settings_obj.company_rep_name or settings_obj.company_legal_name or 'MIXLAB'

    if request.method == 'POST':
        client_document = (request.POST.get('client_document') or '').strip()
        client_email = (request.POST.get('client_email') or '').strip()
        client_phone = (request.POST.get('client_phone') or '').strip()

        errors = []
        if not client_document:
            errors.append('El número de cédula / documento es obligatorio.')
        if not client_email:
            errors.append('El correo del cliente es obligatorio.')
        else:
            try:
                validate_email(client_email)
            except ValidationError:
                errors.append('Ingresa un correo electrónico válido.')
        if not client_phone:
            errors.append('El celular o usuario de WhatsApp es obligatorio.')
        if q.existing_client_id and len(client_phone) > 64:
            errors.append('El celular o usuario de WhatsApp debe tener máximo 64 caracteres.')

        if errors:
            for error in errors:
                messages.error(request, error)
            return render(request, 'store/quotation_rental_requirements.html', {
                'quote': q,
                'req': req,
                'posted_client_document': client_document,
                'posted_client_email': client_email,
                'posted_client_phone': client_phone,
            })

        # La cotización conserva una copia y, si hay cliente vinculado,
        # actualizamos también su usuario/perfil para que ningún PDF la sobrescriba.
        q.client_document = client_document
        q.client_email = client_email
        q.client_phone = client_phone
        q.save(update_fields=[
            'client_document',
            'client_email',
            'client_phone',
            'updated_at',
        ])
        if q.existing_client_id:
            client = q.existing_client
            if (client.email or '').strip() != client_email:
                client.email = client_email
                client.save(update_fields=['email'])
            profile = q._linked_client_profile()
            if profile:
                profile_fields = []
                if (profile.phone or '').strip() != client_phone:
                    profile.phone = client_phone
                    profile_fields.append('phone')
                if (getattr(profile, 'document_number', '') or '').strip() != client_document:
                    profile.document_number = client_document
                    profile_fields.append('document_number')
                if profile_fields:
                    profile_fields.append('updated_at')
                    profile.save(update_fields=profile_fields)

        req.representative_name = (request.POST.get('representative_name') or '').strip()
        req.tenant_name = (request.POST.get('tenant_name') or '').strip() or (q.client_name or '')
        req.notes = (request.POST.get('notes') or '').strip()

        _save_data_url_image(
            req.representative_signature,
            request.POST.get('representative_signature_data'),
            f'cot{q.id}-req-rep',
        )
        _save_data_url_image(
            req.tenant_signature,
            request.POST.get('tenant_signature_data'),
            f'cot{q.id}-req-tenant',
        )
        if request.FILES.get('id_front'):
            req.id_front = request.FILES['id_front']
        if request.FILES.get('id_back'):
            req.id_back = request.FILES['id_back']

        if req.is_complete and not req.completed_at:
            req.completed_at = timezone.now()
        elif not req.is_complete:
            req.completed_at = None
        req.save()
        messages.success(request, 'Requisitos del contrato guardados.')
        return redirect('store:quotation_rental_requirements', quotation_id=q.id)

    return render(request, 'store/quotation_rental_requirements.html', {
        'quote': q,
        'req': req,
    })


def _generate_client_access_password(length: int = 8) -> str:
    """Contraseña corta y legible para enviar al cliente por WhatsApp."""
    import secrets
    import string
    alphabet = string.ascii_uppercase + string.digits
    # Evitar caracteres confusos
    alphabet = alphabet.replace('O', '').replace('0', '').replace('I', '').replace('1', '')
    return ''.join(secrets.choice(alphabet) for _ in range(length))


_DEFAULT_MACHINE_PARTS = [
    ('Motor / compresor', Decimal('2500000')),
    ('Cilindro / tanque de enfriamiento', Decimal('1800000')),
    ('Panel de control y botonera', Decimal('450000')),
    ('Sistema de iluminación LED', Decimal('280000')),
    ('Radiador / intercambiador', Decimal('620000')),
    ('Tapa superior y carcasa', Decimal('380000')),
    ('Bandeja recolectora', Decimal('150000')),
    ('Válvulas y mangueras', Decimal('220000')),
    ('Ruedas y base', Decimal('180000')),
    ('Cableado eléctrico completo', Decimal('320000')),
]


def _ensure_default_machine_parts(product: Product):
    """Crea partes de referencia si la máquina aún no tiene catálogo."""
    if RentalMachinePart.objects.filter(product=product, is_active=True).exists():
        return
    for idx, (name, cost) in enumerate(_DEFAULT_MACHINE_PARTS):
        RentalMachinePart.objects.create(
            product=product,
            name=name,
            replacement_cost=cost,
            sort_order=idx,
            is_active=True,
        )


def _quotation_machine_parts_context(quote: Quotation) -> dict:
    """Agrupa partes y costos de reposición por máquina en la cotización."""
    machines = []
    grand_parts_total = Decimal('0.00')
    grand_commercial_total = Decimal('0.00')
    for it in _quotation_rental_items(quote):
        product = it.product
        if not product:
            continue
        _ensure_default_machine_parts(product)
        parts = list(
            RentalMachinePart.objects.filter(product=product, is_active=True).order_by('sort_order', 'name')
        )
        parts_total = sum((p.replacement_cost or Decimal('0.00')) for p in parts)
        commercial = product.rental_commercial_value or Decimal('0.00')
        grand_parts_total += parts_total
        if commercial > 0:
            grand_commercial_total += commercial
        machines.append({
            'item': it,
            'product': product,
            'parts': parts,
            'parts_total': parts_total,
            'commercial_value': commercial,
            'quantity': it.quantity,
        })
    return {
        'machines': machines,
        'grand_parts_total': grand_parts_total,
        'grand_commercial_total': grand_commercial_total,
    }


@staff_member_required
def quotation_machine_parts(request, quotation_id):
    """Catálogo de partes y costos de daño/pérdida por máquina de la cotización."""
    q = get_object_or_404(Quotation.objects.select_related('existing_client', 'created_by'), id=quotation_id)
    if not q.has_rental_items:
        messages.warning(request, 'Esta cotización no tiene máquinas de alquiler.')
        return redirect('store:quotation_detail', quotation_id=q.id)

    rental_items = _quotation_rental_items(q)
    products = []
    seen = set()
    for it in rental_items:
        if it.product_id and it.product_id not in seen:
            seen.add(it.product_id)
            products.append(it.product)
            _ensure_default_machine_parts(it.product)

    if request.method == 'POST':
        action = (request.POST.get('action') or '').strip()
        if action == 'add_part':
            try:
                product_id = int(request.POST.get('product_id') or 0)
            except (TypeError, ValueError):
                product_id = 0
            name = (request.POST.get('name') or '').strip()
            try:
                cost = Decimal(str(request.POST.get('replacement_cost') or '0').replace(',', '.'))
            except Exception:
                cost = Decimal('0.00')
            product = next((p for p in products if p.id == product_id), None)
            if product and name and cost >= 0:
                RentalMachinePart.objects.create(
                    product=product,
                    name=name[:200],
                    replacement_cost=cost,
                    sort_order=RentalMachinePart.objects.filter(product=product).count(),
                )
                messages.success(request, f'Parte "{name}" agregada.')
            else:
                messages.error(request, 'Completa máquina, nombre y costo válido.')
            return redirect('store:quotation_machine_parts', quotation_id=q.id)

        if action == 'delete_part':
            try:
                part_id = int(request.POST.get('part_id') or 0)
            except (TypeError, ValueError):
                part_id = 0
            part = RentalMachinePart.objects.filter(
                id=part_id, product_id__in=[p.id for p in products]
            ).first()
            if part:
                part.delete()
                messages.info(request, 'Parte eliminada.')
            return redirect('store:quotation_machine_parts', quotation_id=q.id)

        if action == 'load_defaults':
            for product in products:
                if not RentalMachinePart.objects.filter(product=product).exists():
                    _ensure_default_machine_parts(product)
            messages.success(request, 'Se cargaron las partes de referencia donde faltaban.')
            return redirect('store:quotation_machine_parts', quotation_id=q.id)

    parts_ctx = _quotation_machine_parts_context(q)
    return render(request, 'store/quotation_machine_parts.html', {
        'quote': q,
        'products': products,
        **parts_ctx,
    })


def _client_req_session_key(token) -> str:
    return f'rental_req_auth_{token}'


def _get_or_create_rental_requirements(quotation):
    """Crea requisitos de alquiler con valores vacíos (evita NULL en Postgres)."""
    return RentalContractRequirements.objects.get_or_create(
        quotation=quotation,
        defaults={
            'company_nit': '',
            'company_legal_rep_name': '',
            'company_legal_rep_document': '',
            'conditions_signer_name': '',
            'conditions_signer_document': '',
            'representative_name': '',
            'tenant_name': quotation.client_name or '',
            'location_text': '',
            'maps_url': '',
            'notes': '',
            'codeudor_name': '',
            'codeudor_document': '',
            'access_password_hash': '',
            'access_password': '',
            'codeudor_required': False,
            'damage_terms_acknowledged': False,
        },
    )


def _get_req_by_token(token):
    return get_object_or_404(
        RentalContractRequirements.objects.select_related('quotation'),
        access_token=token,
    )


@staff_member_required
def quotation_client_onboarding_manage(request, quotation_id):
    """
    Staff: generar enlace + contraseña para que el cliente remita
    cédula, selfie, ubicación y codeudor (si aplica) desde el celular.
    """
    from django.contrib.auth.hashers import make_password
    import uuid

    q = get_object_or_404(Quotation.objects.select_related('existing_client', 'created_by'), id=quotation_id)
    if not q.has_rental_items:
        messages.warning(request, 'Esta cotización no tiene máquinas de alquiler.')
        return redirect('store:quotation_detail', quotation_id=q.id)

    req, _ = _get_or_create_rental_requirements(q)
    if not req.tenant_name:
        req.tenant_name = q.client_name or ''
        req.save(update_fields=['tenant_name', 'updated_at'])

    plain_password = (req.access_password or '').strip()

    if request.method == 'POST':
        action = (request.POST.get('action') or '').strip()

        if action == 'toggle_codeudor':
            req.codeudor_required = not req.codeudor_required
            req.save(update_fields=['codeudor_required', 'updated_at'])
            messages.success(
                request,
                'Codeudor obligatorio activado.' if req.codeudor_required else 'Codeudor desactivado.',
            )
            return redirect('store:quotation_client_onboarding_manage', quotation_id=q.id)

        if action == 'generate_link':
            password = _generate_client_access_password()
            days = 14
            try:
                days = max(1, min(60, int(request.POST.get('expire_days') or 14)))
            except (TypeError, ValueError):
                days = 14
            if not req.access_token:
                req.access_token = uuid.uuid4()
            req.access_password_hash = make_password(password)
            req.access_password = password
            req.link_expires_at = timezone.now() + timedelta(days=days)
            req.save(update_fields=[
                'access_token', 'access_password_hash', 'access_password',
                'link_expires_at', 'updated_at',
            ])
            messages.success(request, 'Enlace y contraseña generados. Ya puedes copiarlos o enviar el mensaje al cliente.')
            return redirect('store:quotation_client_onboarding_manage', quotation_id=q.id)

        if action == 'revoke_link':
            req.access_password_hash = ''
            req.access_password = ''
            req.link_expires_at = timezone.now()
            req.save(update_fields=[
                'access_password_hash', 'access_password', 'link_expires_at', 'updated_at',
            ])
            messages.info(request, 'El enlace quedó deshabilitado. Genera uno nuevo para volver a compartirlo.')
            return redirect('store:quotation_client_onboarding_manage', quotation_id=q.id)

    # Refrescar después de posibles cambios (por si no hubo redirect)
    plain_password = (req.access_password or '').strip()

    client_link = ''
    if req.access_token:
        client_link = request.build_absolute_uri(
            reverse('store:client_rental_requirements_unlock', kwargs={'token': str(req.access_token)})
        )

    share_message = ''
    wa_url = ''
    if client_link and req.link_is_active:
        share_message = (
            f'Hola {q.display_client_name or ""},\n\n'
            f'Te compartimos el enlace para completar los datos del contrato de alquiler '
            f'(COT-{q.id}).\n\n'
            f'Enlace: {client_link}\n'
        )
        if plain_password:
            share_message += f'Contraseña: {plain_password}\n'
        share_message += (
            '\nÁbrelo desde tu celular para tomar las fotos de la cédula, '
            'la selfie y marcar la ubicación de operación.'
        )

        phone = (q.display_client_phone or '').strip()
        if phone:
            wa_url = _wa_me_url(phone, share_message)

    return render(request, 'store/quotation_client_onboarding_manage.html', {
        'quote': q,
        'req': req,
        'client_link': client_link,
        'plain_password': plain_password,
        'share_message': share_message,
        'wa_url': wa_url,
        'is_empresa': q.is_empresa_client,
        'is_natural': q.is_natural_client,
        **_quotation_machine_parts_context(q),
    })


def client_rental_requirements_unlock(request, token):
    """Cliente: desbloquear formulario con la contraseña enviada por MixLab."""
    from django.contrib.auth.hashers import check_password

    req = _get_req_by_token(token)
    q = req.quotation

    if not req.link_is_active:
        return render(request, 'store/client_rental_requirements_locked.html', {
            'quote': q,
            'req': req,
            'reason': 'expired',
        }, status=403)

    session_key = _client_req_session_key(token)
    if request.session.get(session_key):
        if req.client_submitted_at:
            return redirect('store:client_rental_requirements_done', token=token)
        return redirect('store:client_rental_requirements_form', token=token)

    error = ''
    if request.method == 'POST':
        password = (request.POST.get('password') or '').strip()
        if password and check_password(password, req.access_password_hash):
            request.session[session_key] = True
            request.session.modified = True
            if req.client_submitted_at:
                return redirect('store:client_rental_requirements_done', token=token)
            return redirect('store:client_rental_requirements_form', token=token)
        error = 'Contraseña incorrecta. Verifica el mensaje que te enviamos.'

    return render(request, 'store/client_rental_requirements_unlock.html', {
        'quote': q,
        'req': req,
        'token': token,
        'error': error,
    })


def client_rental_requirements_form(request, token):
    """Formulario móvil del cliente: cédula, selfie, ubicación y codeudor."""
    req = _get_req_by_token(token)
    q = req.quotation
    session_key = _client_req_session_key(token)

    if not req.link_is_active:
        return render(request, 'store/client_rental_requirements_locked.html', {
            'quote': q,
            'req': req,
            'reason': 'expired',
        }, status=403)

    if not request.session.get(session_key):
        return redirect('store:client_rental_requirements_unlock', token=token)

    if request.method == 'POST':
        tenant_name = (request.POST.get('tenant_name') or '').strip()
        client_document = (request.POST.get('client_document') or '').strip()
        location_text = (request.POST.get('location_text') or '').strip()
        maps_url = (request.POST.get('maps_url') or '').strip()
        codeudor_name = (request.POST.get('codeudor_name') or '').strip()
        codeudor_document = (request.POST.get('codeudor_document') or '').strip()

        lat_raw = (request.POST.get('latitude') or '').strip()
        lng_raw = (request.POST.get('longitude') or '').strip()
        try:
            latitude = Decimal(lat_raw) if lat_raw else None
        except Exception:
            latitude = None
        try:
            longitude = Decimal(lng_raw) if lng_raw else None
        except Exception:
            longitude = None

        errors = []
        if not tenant_name:
            errors.append('El nombre completo es obligatorio.')
        if not q.is_empresa_client and not client_document:
            errors.append('El número de cédula es obligatorio.')
        if not request.FILES.get('id_front') and not req.id_front:
            errors.append('Toma o sube la foto del frente de tu cédula.')
        if not request.FILES.get('id_back') and not req.id_back:
            errors.append('Toma o sube la foto del reverso de tu cédula.')
        if not request.FILES.get('selfie_with_id') and not req.selfie_with_id:
            errors.append('Toma una foto de tu rostro con la cédula al lado.')
        if latitude is None or longitude is None:
            errors.append('Marca en el mapa el lugar donde operará la máquina (arrastra o toca el pin).')
        if not location_text:
            errors.append('Escribe la dirección / descripción del lugar de operación.')
        if req.codeudor_required:
            if not codeudor_name:
                errors.append('El nombre completo del codeudor es obligatorio.')
            if not codeudor_document:
                errors.append('La cédula del codeudor es obligatoria.')
            if not request.FILES.get('codeudor_id_front') and not req.codeudor_id_front:
                errors.append('Sube la foto del frente de la cédula del codeudor.')
            if not request.FILES.get('codeudor_id_back') and not req.codeudor_id_back:
                errors.append('Sube la foto del reverso de la cédula del codeudor.')

        company_nit = (request.POST.get('company_nit') or '').strip()
        company_legal_rep_name = (request.POST.get('company_legal_rep_name') or '').strip()
        company_legal_rep_document = (request.POST.get('company_legal_rep_document') or '').strip()
        conditions_signer_name = (request.POST.get('conditions_signer_name') or '').strip()
        conditions_signer_document = (request.POST.get('conditions_signer_document') or '').strip()
        damage_terms_acknowledged = request.POST.get('damage_terms_acknowledged') in ('1', 'on', 'true', 'yes')

        if q.is_empresa_client:
            if not company_nit:
                errors.append('El NIT de la empresa es obligatorio.')
            if not company_legal_rep_name:
                errors.append('El nombre del representante legal es obligatorio.')
            if not company_legal_rep_document:
                errors.append('La cédula del representante legal es obligatoria.')
        if not conditions_signer_name:
            errors.append('Escribe tu nombre completo en la aceptación de condiciones.')
        if not conditions_signer_document:
            errors.append('Escribe tu número de documento en la aceptación de condiciones.')
        if not damage_terms_acknowledged:
            errors.append('Debes aceptar las condiciones de daños, pérdidas y tabla de partes.')
        sig_data = request.POST.get('conditions_signature_data') or ''
        if not sig_data and not req.conditions_signature:
            errors.append('Firma en el recuadro de aceptación de condiciones.')

        if errors:
            for err in errors:
                messages.error(request, err)
        else:
            if not maps_url and latitude is not None and longitude is not None:
                maps_url = f'https://www.google.com/maps?q={latitude},{longitude}'
            req.tenant_name = tenant_name
            req.location_text = location_text
            req.maps_url = maps_url
            req.latitude = latitude
            req.longitude = longitude
            if req.codeudor_required:
                req.codeudor_name = codeudor_name
                req.codeudor_document = codeudor_document

            req.company_nit = company_nit
            req.company_legal_rep_name = company_legal_rep_name
            req.company_legal_rep_document = company_legal_rep_document
            req.conditions_signer_name = conditions_signer_name
            req.conditions_signer_document = conditions_signer_document
            req.damage_terms_acknowledged = damage_terms_acknowledged
            _save_data_url_image(
                req.conditions_signature,
                sig_data,
                f'cot{q.id}-conditions',
            )
            if damage_terms_acknowledged and not req.conditions_accepted_at:
                req.conditions_accepted_at = timezone.now()

            if request.FILES.get('id_front'):
                req.id_front = request.FILES['id_front']
            if request.FILES.get('id_back'):
                req.id_back = request.FILES['id_back']
            if request.FILES.get('selfie_with_id'):
                req.selfie_with_id = request.FILES['selfie_with_id']
            if request.FILES.get('codeudor_id_front'):
                req.codeudor_id_front = request.FILES['codeudor_id_front']
            if request.FILES.get('codeudor_id_back'):
                req.codeudor_id_back = request.FILES['codeudor_id_back']

            q.client_document = client_document or company_nit
            if tenant_name:
                q.client_name = tenant_name
            q.save(update_fields=['client_document', 'client_name', 'updated_at'])

            req.client_submitted_at = timezone.now()
            req.save()

            # Aviso a staff
            try:
                detail_url = reverse('store:quotation_client_onboarding_manage', kwargs={'quotation_id': q.id})
                _notify_whatsapp_n8n(
                    message=_wa_build_message(
                        f'📋 Cliente completó requisitos COT-{q.id}',
                        [
                            f'Cliente: {tenant_name}',
                            f'Documento: {client_document}',
                            'Revisa fotos de cédula, selfie y ubicación.',
                        ],
                        link=detail_url,
                    ),
                    link=detail_url,
                    request=request,
                )
            except Exception:
                logger.exception('No se pudo notificar onboarding cliente')

            messages.success(request, '¡Datos enviados correctamente! Ya puedes descargar el contrato para firma en notaría.')
            return redirect('store:client_rental_requirements_done', token=token)

    parts_ctx = _quotation_machine_parts_context(q)
    return render(request, 'store/client_rental_requirements_form.html', {
        'quote': q,
        'req': req,
        'token': token,
        'client_document': q.display_client_document or '',
        'already_submitted': bool(req.client_submitted_at),
        'progress': _client_req_progress(req),
        'is_empresa': q.is_empresa_client,
        'is_natural': q.is_natural_client,
        **parts_ctx,
    })


# Campos de texto que el cliente puede guardar por AJAX
_CLIENT_REQ_TEXT_FIELDS = {
    'tenant_name', 'location_text', 'maps_url',
    'codeudor_name', 'codeudor_document',
    'company_nit', 'company_legal_rep_name', 'company_legal_rep_document',
    'conditions_signer_name', 'conditions_signer_document',
}
# Campos de imagen que el cliente puede subir por AJAX
_CLIENT_REQ_FILE_FIELDS = {
    'id_front', 'id_back', 'selfie_with_id',
    'codeudor_id_front', 'codeudor_id_back',
}
# Etiquetas legibles para el cliente
_CLIENT_REQ_LABELS = {
    'tenant_name': 'Nombre completo',
    'client_document': 'Número de cédula',
    'id_front': 'Cédula (frente)',
    'id_back': 'Cédula (reverso)',
    'selfie_with_id': 'Selfie con cédula',
    'location': 'Ubicación en el mapa',
    'location_text': 'Dirección del sitio',
    'codeudor_name': 'Nombre del codeudor',
    'codeudor_document': 'Cédula del codeudor',
    'codeudor_id_front': 'Cédula codeudor (frente)',
    'codeudor_id_back': 'Cédula codeudor (reverso)',
    'company_nit': 'NIT de la empresa',
    'company_legal_rep_name': 'Representante legal',
    'company_legal_rep_document': 'Cédula representante legal',
    'conditions_signer_name': 'Nombre en aceptación',
    'conditions_signer_document': 'Documento en aceptación',
    'conditions_signature': 'Firma de aceptación',
    'damage_terms': 'Aceptación tabla de daños',
}


def _client_req_required_keys(req) -> list:
    """Claves obligatorias según tipo de cliente y codeudor."""
    q = req.quotation
    keys = [
        'tenant_name',
        'id_front', 'id_back', 'selfie_with_id',
        'location', 'location_text',
        'conditions_signer_name', 'conditions_signer_document',
        'conditions_signature', 'damage_terms',
    ]
    if q.is_empresa_client:
        keys += ['company_nit', 'company_legal_rep_name', 'company_legal_rep_document']
    else:
        keys.append('client_document')
    if req.codeudor_required:
        keys += [
            'codeudor_name', 'codeudor_document',
            'codeudor_id_front', 'codeudor_id_back',
        ]
    return keys


def _client_req_progress(req) -> dict:
    """Progreso de diligenciamiento para mostrar al cliente."""
    missing = _client_req_missing(req)
    total = len(_client_req_required_keys(req))
    return {
        'missing': missing,
        'missing_labels': [_CLIENT_REQ_LABELS.get(m, m) for m in missing],
        'total': total,
        'done': total - len(missing),
        'complete': not missing,
    }


def _client_req_missing(req) -> list:
    """Lista de campos que aún faltan para poder finalizar."""
    q = req.quotation
    missing = []
    if not (req.tenant_name or '').strip():
        missing.append('tenant_name')
    if q.is_empresa_client:
        if not (req.company_nit or '').strip():
            missing.append('company_nit')
        if not (req.company_legal_rep_name or '').strip():
            missing.append('company_legal_rep_name')
        if not (req.company_legal_rep_document or '').strip():
            missing.append('company_legal_rep_document')
    elif not (q.display_client_document or '').strip():
        missing.append('client_document')
    if not req.id_front:
        missing.append('id_front')
    if not req.id_back:
        missing.append('id_back')
    if not req.selfie_with_id:
        missing.append('selfie_with_id')
    if req.latitude is None or req.longitude is None:
        missing.append('location')
    if not (req.location_text or '').strip():
        missing.append('location_text')
    if req.codeudor_required:
        if not (req.codeudor_name or '').strip():
            missing.append('codeudor_name')
        if not (req.codeudor_document or '').strip():
            missing.append('codeudor_document')
        if not req.codeudor_id_front:
            missing.append('codeudor_id_front')
        if not req.codeudor_id_back:
            missing.append('codeudor_id_back')
    if not (req.conditions_signer_name or '').strip():
        missing.append('conditions_signer_name')
    if not (req.conditions_signer_document or '').strip():
        missing.append('conditions_signer_document')
    if not req.conditions_signature:
        missing.append('conditions_signature')
    if not req.damage_terms_acknowledged:
        missing.append('damage_terms')
    return missing


def client_rental_requirements_save(request, token):
    """Guarda un campo (texto o imagen) de forma incremental vía AJAX."""
    req = _get_req_by_token(token)
    session_key = _client_req_session_key(token)

    if not req.link_is_active:
        return JsonResponse({'ok': False, 'error': 'El enlace expiró.'}, status=403)
    if not request.session.get(session_key):
        return JsonResponse({'ok': False, 'error': 'Sesión no autorizada.'}, status=403)
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Método no permitido.'}, status=405)

    q = req.quotation
    saved = []
    update_fields = []
    preview_url = ''

    # Guardado de coordenadas (par lat/lng)
    if 'latitude' in request.POST or 'longitude' in request.POST:
        lat_raw = (request.POST.get('latitude') or '').strip()
        lng_raw = (request.POST.get('longitude') or '').strip()
        try:
            req.latitude = Decimal(lat_raw) if lat_raw else None
        except Exception:
            req.latitude = None
        try:
            req.longitude = Decimal(lng_raw) if lng_raw else None
        except Exception:
            req.longitude = None
        if req.latitude is not None and req.longitude is not None and not (request.POST.get('maps_url') or '').strip():
            req.maps_url = f'https://www.google.com/maps?q={req.latitude},{req.longitude}'
            update_fields.append('maps_url')
        update_fields.extend(['latitude', 'longitude'])
        saved.append('location')

    # Campos de texto
    for field in _CLIENT_REQ_TEXT_FIELDS:
        if field in request.POST:
            value = (request.POST.get(field) or '').strip()
            setattr(req, field, value)
            update_fields.append(field)
            saved.append(field)

    # Documento y nombre también viajan a la cotización
    if 'client_document' in request.POST:
        q.client_document = (request.POST.get('client_document') or '').strip()
        q.save(update_fields=['client_document', 'updated_at'])
        saved.append('client_document')
    if 'tenant_name' in request.POST:
        name = (request.POST.get('tenant_name') or '').strip()
        if name:
            q.client_name = name
            q.save(update_fields=['client_name', 'updated_at'])

    if 'company_nit' in request.POST:
        nit = (request.POST.get('company_nit') or '').strip()
        q.client_document = nit
        q.save(update_fields=['client_document', 'updated_at'])
        saved.append('company_nit')

    if 'damage_terms_acknowledged' in request.POST:
        req.damage_terms_acknowledged = request.POST.get('damage_terms_acknowledged') in ('1', 'on', 'true', 'yes')
        update_fields.append('damage_terms_acknowledged')
        saved.append('damage_terms')
        if req.damage_terms_acknowledged and not req.conditions_accepted_at:
            req.conditions_accepted_at = timezone.now()
            update_fields.append('conditions_accepted_at')

    sig_data = request.POST.get('conditions_signature_data') or ''
    if sig_data:
        if _save_data_url_image(req.conditions_signature, sig_data, f'cot{q.id}-conditions'):
            update_fields.append('conditions_signature')
            saved.append('conditions_signature')

    # Archivos (imágenes)
    for field in _CLIENT_REQ_FILE_FIELDS:
        if request.FILES.get(field):
            getattr(req, field).save(
                request.FILES[field].name,
                request.FILES[field],
                save=False,
            )
            update_fields.append(field)
            saved.append(field)
            try:
                preview_url = getattr(req, field).url
            except Exception:
                preview_url = ''

    if not saved:
        return JsonResponse({'ok': False, 'error': 'Sin datos para guardar.'}, status=400)

    if 'updated_at' not in update_fields:
        update_fields.append('updated_at')
    # Deduplicar
    req.save(update_fields=list(dict.fromkeys(update_fields)))

    payload = {
        'ok': True,
        'saved': saved,
        'preview_url': preview_url,
    }
    payload.update(_client_req_progress(req))
    return JsonResponse(payload)


def client_rental_requirements_finalize(request, token):
    """Valida que todo esté completo y marca el envío del cliente."""
    req = _get_req_by_token(token)
    session_key = _client_req_session_key(token)

    if not req.link_is_active:
        return JsonResponse({'ok': False, 'error': 'El enlace expiró.'}, status=403)
    if not request.session.get(session_key):
        return JsonResponse({'ok': False, 'error': 'Sesión no autorizada.'}, status=403)
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'error': 'Método no permitido.'}, status=405)

    progress = _client_req_progress(req)
    if not progress['complete']:
        payload = {'ok': False, 'error': 'Faltan: ' + ', '.join(progress['missing_labels'])}
        payload.update(progress)
        return JsonResponse(payload, status=400)

    q = req.quotation
    req.client_submitted_at = timezone.now()
    req.save(update_fields=['client_submitted_at', 'updated_at'])

    try:
        detail_url = reverse('store:quotation_client_onboarding_manage', kwargs={'quotation_id': q.id})
        _notify_whatsapp_n8n(
            message=_wa_build_message(
                f'📋 Cliente completó requisitos COT-{q.id}',
                [
                    f'Cliente: {req.tenant_name}',
                    f'Documento: {q.display_client_document}',
                    'Revisa fotos de cédula, selfie y ubicación.',
                ],
                link=detail_url,
            ),
            link=detail_url,
            request=request,
        )
    except Exception:
        logger.exception('No se pudo notificar onboarding cliente')

    return JsonResponse({
        'ok': True,
        'redirect_url': reverse('store:client_rental_requirements_done', kwargs={'token': str(token)}),
    })


def client_rental_requirements_done(request, token):
    """Pantalla de confirmación: descargar contrato o modificar datos."""
    req = _get_req_by_token(token)
    session_key = _client_req_session_key(token)
    if not request.session.get(session_key):
        return redirect('store:client_rental_requirements_unlock', token=token)
    if not req.client_submitted_at:
        return redirect('store:client_rental_requirements_form', token=token)
    return render(request, 'store/client_rental_requirements_done.html', {
        'quote': req.quotation,
        'req': req,
        'token': token,
        'can_download_contract': req.client_onboarding_complete or bool(req.client_submitted_at),
    })


def client_rental_contract_pdf(request, token):
    """PDF del contrato para el cliente (sin imágenes de cédula), listo para notaría."""
    req = _get_req_by_token(token)
    session_key = _client_req_session_key(token)
    if not req.link_is_active:
        return render(request, 'store/client_rental_requirements_locked.html', {
            'quote': req.quotation,
            'req': req,
            'reason': 'expired',
        }, status=403)
    if not request.session.get(session_key):
        return redirect('store:client_rental_requirements_unlock', token=token)
    if not req.client_submitted_at:
        messages.warning(request, 'Primero completa y envía tus datos para descargar el contrato.')
        return redirect('store:client_rental_requirements_form', token=token)

    q = req.quotation
    pdf_bytes, err = _build_rental_contract_pdf_bytes(q)
    if not pdf_bytes:
        messages.error(request, err or 'No se pudo generar el contrato.')
        return redirect('store:client_rental_requirements_done', token=token)

    safe_client = slugify(req.tenant_name or q.client_name or 'cliente')[:40]
    filename = f"CONTRATO-ALQUILER-COT{q.id}-{safe_client}.pdf"
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    as_download = str(request.GET.get('download') or '1') in ('1', 'true', 'yes')
    disposition = 'attachment' if as_download else 'inline'
    response['Content-Disposition'] = f'{disposition}; filename="{filename}"'
    return response


def client_rental_requirements_geocode(request, token):
    """Reverse geocode para el formulario cliente (requiere sesión desbloqueada)."""
    req = _get_req_by_token(token)
    session_key = _client_req_session_key(token)
    if not request.session.get(session_key) or not req.link_is_active:
        return JsonResponse({'ok': False, 'error': 'No autorizado'}, status=403)
    if request.method != 'GET':
        return JsonResponse({'ok': False, 'error': 'Método no permitido'}, status=405)

    lat = (request.GET.get('lat') or '').strip()
    lng = (request.GET.get('lng') or '').strip()
    try:
        lat_f = float(lat)
        lng_f = float(lng)
    except (TypeError, ValueError):
        return JsonResponse({'ok': False, 'error': 'Coordenadas inválidas'}, status=400)

    address = ''
    try:
        import urllib.parse
        import urllib.request

        params = urllib.parse.urlencode({
            'format': 'jsonv2',
            'lat': f'{lat_f:.6f}',
            'lon': f'{lng_f:.6f}',
            'zoom': 18,
            'addressdetails': 1,
            'accept-language': 'es',
        })
        url = f'https://nominatim.openstreetmap.org/reverse?{params}'
        req_http = urllib.request.Request(
            url,
            headers={
                'User-Agent': 'MixLab-Frozz/1.0 (client-onboarding)',
                'Accept': 'application/json',
            },
        )
        with urllib.request.urlopen(req_http, timeout=8) as resp:
            data = json.loads(resp.read().decode('utf-8'))
        address = (data.get('display_name') or '').strip()
    except Exception as exc:
        logger.warning('Client reverse geocode failed: %s', exc)
        return JsonResponse({'ok': False, 'error': 'No se pudo obtener la dirección aproximada'}, status=502)

    return JsonResponse({
        'ok': True,
        'address': address,
        'maps_url': f'https://www.google.com/maps?q={lat_f:.6f},{lng_f:.6f}',
    })


@staff_member_required
def ajax_reverse_geocode(request):
    """Devuelve una dirección aproximada a partir de lat/lng (Nominatim)."""
    if request.method != 'GET':
        return JsonResponse({'ok': False, 'error': 'Método no permitido'}, status=405)

    lat = (request.GET.get('lat') or '').strip()
    lng = (request.GET.get('lng') or '').strip()
    try:
        lat_f = float(lat)
        lng_f = float(lng)
    except (TypeError, ValueError):
        return JsonResponse({'ok': False, 'error': 'Coordenadas inválidas'}, status=400)

    address = ''
    try:
        import json as _json
        import urllib.parse
        import urllib.request

        params = urllib.parse.urlencode({
            'format': 'jsonv2',
            'lat': f'{lat_f:.6f}',
            'lon': f'{lng_f:.6f}',
            'zoom': 18,
            'addressdetails': 1,
            'accept-language': 'es',
        })
        url = f'https://nominatim.openstreetmap.org/reverse?{params}'
        req = urllib.request.Request(
            url,
            headers={
                'User-Agent': 'MixLab-Frozz/1.0 (acta-recepcion)',
                'Accept': 'application/json',
            },
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = _json.loads(resp.read().decode('utf-8'))
        address = (data.get('display_name') or '').strip()
    except Exception as exc:
        logger.warning('Reverse geocode failed: %s', exc)
        return JsonResponse({'ok': False, 'error': 'No se pudo obtener la dirección aproximada'}, status=502)

    return JsonResponse({
        'ok': True,
        'address': address,
        'maps_url': f'https://www.google.com/maps?q={lat_f:.6f},{lng_f:.6f}',
    })


@staff_member_required
def quotation_delivery_acta(request, quotation_id):
    """Acta de recepción: firmas + fotos + video + lugar al momento de la entrega."""
    q = get_object_or_404(Quotation.objects.select_related('existing_client', 'created_by'), id=quotation_id)
    if not q.has_rental_items:
        messages.warning(request, 'Esta cotización no tiene máquinas de alquiler.')
        return redirect('store:quotation_detail', quotation_id=q.id)

    acta, _ = RentalDeliveryActa.objects.get_or_create(quotation=q)
    if not acta.tenant_name:
        acta.tenant_name = q.client_name or ''
    if not acta.representative_name:
        settings_obj = SiteSettings.load()
        acta.representative_name = settings_obj.company_rep_name or settings_obj.company_legal_name or 'MIXLAB'
    if not acta.delivered_at:
        acta.delivered_at = timezone.now()

    photo_fields = (
        ('photo_covers', 'Tapas y plásticos'),
        ('photo_lighting', 'Iluminación'),
        ('photo_buttons', 'Botones'),
        ('photo_radiator', 'Radiador'),
        ('photo_rear', 'Parte trasera'),
        ('photo_front', 'Parte delantera'),
    )

    if request.method == 'POST':
        acta.representative_name = (request.POST.get('representative_name') or '').strip()
        acta.tenant_name = (request.POST.get('tenant_name') or '').strip() or (q.client_name or '')
        acta.reception_location = (request.POST.get('reception_location') or '').strip()
        acta.reception_maps_url = (request.POST.get('reception_maps_url') or '').strip()
        acta.delivery_notes = (request.POST.get('delivery_notes') or '').strip()

        lat_raw = (request.POST.get('reception_latitude') or '').strip()
        lng_raw = (request.POST.get('reception_longitude') or '').strip()
        try:
            acta.reception_latitude = Decimal(lat_raw) if lat_raw else None
        except Exception:
            acta.reception_latitude = None
        try:
            acta.reception_longitude = Decimal(lng_raw) if lng_raw else None
        except Exception:
            acta.reception_longitude = None

        delivered_raw = (request.POST.get('delivered_at') or '').strip()
        if delivered_raw:
            try:
                from django.utils.dateparse import parse_datetime
                parsed = parse_datetime(delivered_raw)
                if parsed is None:
                    # datetime-local: 2026-07-15T16:00
                    parsed = parse_datetime(delivered_raw.replace('T', ' ') + ':00' if len(delivered_raw) == 16 else delivered_raw.replace('T', ' '))
                if parsed is not None:
                    if timezone.is_naive(parsed):
                        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
                    acta.delivered_at = parsed
            except Exception:
                pass

        _save_data_url_image(
            acta.representative_signature,
            request.POST.get('representative_signature_data'),
            f'cot{q.id}-acta-rep',
        )
        _save_data_url_image(
            acta.tenant_signature,
            request.POST.get('tenant_signature_data'),
            f'cot{q.id}-acta-tenant',
        )
        for field_name, _label in photo_fields:
            uploaded = request.FILES.get(field_name)
            if uploaded:
                setattr(acta, field_name, uploaded)

        video_uploaded = request.FILES.get('delivery_video')
        if video_uploaded:
            acta.delivery_video = video_uploaded

        if acta.is_complete and not acta.completed_at:
            acta.completed_at = timezone.now()
        elif not acta.is_complete:
            acta.completed_at = None
        acta.save()
        messages.success(request, 'Acta de recepción guardada.')
        if acta.is_complete:
            return redirect('store:quotation_detail', quotation_id=q.id)
        return redirect('store:quotation_delivery_acta', quotation_id=q.id)

    return render(request, 'store/quotation_delivery_acta.html', {
        'quote': q,
        'acta': acta,
        'photo_fields': [
            {
                'name': name,
                'label': label,
                'current': getattr(acta, name),
            }
            for name, label in photo_fields
        ],
    })


def _delivery_acta_pdf_context(quote: Quotation, acta: RentalDeliveryActa) -> dict:
    settings_obj = SiteSettings.load()
    return {
        'quote': quote,
        'acta': acta,
        'settings': settings_obj,
        'equipment': _quotation_rental_items(quote),
        'photos': [
            {'label': label, 'image': image}
            for _name, label, image in acta.photo_items()
            if image
        ],
        'for_pdf_engine': True,
    }


def _build_delivery_acta_pdf_bytes(quote: Quotation, acta: RentalDeliveryActa):
    """Generate delivery reception acta PDF with photos and signatures."""
    try:
        from django.template.loader import get_template
        from xhtml2pdf import pisa
        from io import BytesIO
    except ImportError:
        return None, 'xhtml2pdf no está instalado'

    template = get_template('store/delivery_acta_pdf.html')
    html = template.render(_delivery_acta_pdf_context(quote, acta))
    result = BytesIO()
    pdf = pisa.pisaDocument(
        BytesIO(html.encode('utf-8')),
        result,
        encoding='utf-8',
        link_callback=_pdf_link_callback,
    )
    if pdf.err:
        return None, f'Error generando acta: {pdf.err}'
    return result.getvalue(), None


@staff_member_required
@xframe_options_sameorigin
def quotation_delivery_acta_pdf(request, quotation_id):
    """Visor / descarga del acta de recepción completa."""
    q = get_object_or_404(Quotation.objects.select_related('existing_client', 'created_by'), id=quotation_id)
    acta = RentalDeliveryActa.objects.filter(quotation=q).first()
    if not acta or not acta.is_complete:
        messages.warning(request, 'El acta de recepción aún no está completa.')
        return redirect('store:quotation_delivery_acta', quotation_id=q.id)

    as_download = str(request.GET.get('download') or '') in ('1', 'true', 'yes')
    pdf_bytes, err = _build_delivery_acta_pdf_bytes(q, acta)
    if not pdf_bytes:
        messages.error(request, err or 'No se pudo generar el acta.')
        return redirect('store:quotation_detail', quotation_id=q.id)

    safe_client = slugify(q.client_name or 'sin-cliente')[:40]
    stamp = (acta.completed_at or acta.updated_at or timezone.now()).strftime('%Y-%m-%d')
    filename = f"ACTA-RECEPCION-COT{q.id}-{stamp}-{safe_client}.pdf"
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    disposition = 'attachment' if as_download else 'inline'
    response['Content-Disposition'] = f'{disposition}; filename="{filename}"'
    response['Content-Length'] = str(len(pdf_bytes))
    response['Cache-Control'] = 'private, max-age=60'
    response['X-Frame-Options'] = 'SAMEORIGIN'
    return response


@staff_member_required
def quotation_delete(request, quotation_id):
    """Eliminar una cotización (solo staff) con confirmación."""
    q = get_object_or_404(Quotation, id=quotation_id)
    # No permitir eliminar mientras espera pago
    if q.order_status == 'esperando_pago':
        messages.error(
            request,
            'No se puede eliminar una cotización que está en estado "Esperando pago".'
        )
        return redirect('store:quotation_list')
    # No permitir eliminar cotizaciones que ya tengan un estado de pedido post‑pago,
    # excepto si el usuario es superusuario (administrador total).
    post_payment_statuses = {'pago_recibido', 'enviado', 'recibido', 'modificado_y_enviado'}
    if q.order_status in post_payment_statuses and not request.user.is_superuser:
        messages.error(
            request,
            'Solo un administrador puede eliminar una cotización que ya ha sido marcada como pagada/enviada/recibida.'
        )
        return redirect('store:quotation_detail', quotation_id=q.id)
    if request.method == 'POST':
        qid = q.id
        name = q.client_name or f'COT{qid}'
        q.delete()
        messages.success(request, f'Cotización {qid} ({name}) eliminada correctamente.')
        return redirect('store:quotation_list')
    return render(request, 'store/quotation_confirm_delete.html', {'quote': q})


def _absolute_url(path_or_url: str, request=None) -> str:
    """Build absolute URL from relative path when possible."""
    value = (path_or_url or '').strip()
    if not value:
        return ''
    if value.startswith('http://') or value.startswith('https://'):
        return value
    if request is not None:
        try:
            return request.build_absolute_uri(value)
        except Exception:
            pass
    from django.conf import settings
    base = getattr(settings, 'SITE_URL', '') or ''
    if base:
        return base.rstrip('/') + '/' + value.lstrip('/')
    return value


def _wa_money(amount) -> str:
    """Pesos colombianos para WhatsApp: $307.000 COP."""
    from .whatsapp import format_wa_money
    return format_wa_money(amount)


def _wa_normalize_phone(phone: str) -> str:
    """Celular (dígitos) o usuario de WhatsApp, listo para wa.me / n8n."""
    from .whatsapp import normalize_wa_contact
    return normalize_wa_contact(phone)


def _wa_me_url(phone: str, message: str = '') -> str:
    """URL wa.me para celular o usuario, con mensaje opcional."""
    from .whatsapp import wa_me_url
    return wa_me_url(phone, message)


def _quotation_public_link(quote: Quotation, request=None, iva_mode: str = 'no_iva') -> str:
    """Enlace absoluto a la cotización para compartir con el cliente."""
    iva_qs = '1' if _normalize_pdf_iva_mode(iva_mode) == 'with_iva' else '0'
    path = reverse('store:quotation_pdf', kwargs={'quotation_id': quote.id}) + f'?iva={iva_qs}'
    return _absolute_url(path, request=request)


def _quotation_event_booking(quote: Quotation):
    """
    Reserva real vinculada a la cotización (ComboBooking con fecha).
    No cuenta notas ni menciones sueltas de fecha.
    """
    try:
        booking = quote.combo_booking
    except ComboBooking.DoesNotExist:
        return None
    except Exception:
        return None
    if not booking or not booking.event_date:
        return None
    if (getattr(booking, 'status', '') or '').strip() == 'cancelado':
        return None
    return booking


def _quotation_wa_share_message(quote: Quotation, request=None, iva_mode: str = 'no_iva') -> str:
    """
    Mensaje comercial al cliente. El PDF va adjunto por n8n.
    Con agenda → plantilla con fecha; sin agenda → plantilla de propuesta.
    """
    from .whatsapp import build_quotation_share_message

    quote.sync_client_snapshot_from_profile(save=False)
    booking = _quotation_event_booking(quote)
    if _normalize_pdf_iva_mode(iva_mode) == 'with_iva':
        share_total = _quotation_added_iva(quote.total)[2]
    else:
        share_total = quote.total
    return build_quotation_share_message(
        client_name=quote.display_client_name or quote.client_name or '',
        quotation_id=quote.id,
        total=share_total,
        event_date=booking.event_date if booking else None,
        event_end_date=(
            booking.event_end_date if booking and booking.spans_multiple_days else None
        ),
        event_time=booking.event_time if booking else None,
        has_booking=bool(booking),
    )


def _quotation_wa_payment_reminder_message(quote: Quotation, request=None) -> str:
    """Mensaje de recordatorio de pago al cliente por WhatsApp."""
    quote.sync_client_snapshot_from_profile(save=False)
    name = (quote.display_client_name or '').strip() or 'cliente'
    paid = quote.amount_paid
    remaining = quote.remaining_balance
    total = Decimal(str(quote.total or 0))

    lines = [
        f"Hola {name} 👋",
        "",
        f"Te recordamos el pago pendiente de la cotización *COT-{quote.id}*:",
        f"Total: {_wa_money(total)}",
    ]
    if paid > 0:
        lines.append(f"Abonado: {_wa_money(paid)}")
        lines.append(f"*Saldo pendiente: {_wa_money(remaining)}*")
    else:
        lines.append(f"*Pendiente por pagar: {_wa_money(remaining or total)}*")

    try:
        methods = list(PaymentMethod.objects.filter(is_active=True).order_by('sort_order', 'id')[:4])
    except Exception:
        methods = []
    if methods:
        lines.append("")
        lines.append("Puedes pagar a:")
        for m in methods:
            bank = (m.bank_name or m.get_account_type_display() or '').strip()
            holder = (m.holder_name or '').strip()
            acct = (m.account_number or '').strip()
            bit = f"• {bank}"
            if acct:
                bit += f" · {acct}"
            if holder:
                bit += f" (a nombre de {holder})"
            lines.append(bit)
            if (m.breb_key or '').strip():
                lines.append(f"  Llave BREB: {m.breb_key.strip()}")

    link = _quotation_public_link(quote, request=request)
    if link:
        lines.append("")
        lines.append("Cotización:")
        lines.append(link)

    lines.append("")
    lines.append("Cuando realices el pago, envíanos el comprobante por este chat. ¡Gracias!")
    return "\n".join(lines)


def _quotation_client_wa_urls(quote: Quotation, request=None) -> dict:
    """URLs wa.me al teléfono del cliente (cotización + recordatorio de pago)."""
    phone = quote.display_client_phone or quote.client_phone or ''
    share_msg = _quotation_wa_share_message(quote, request=request)
    share_link = _quotation_public_link(quote, request=request)
    if share_link:
        share_msg = f"{share_msg}\n\n{share_link}"
    reminder_msg = _quotation_wa_payment_reminder_message(quote, request=request)
    fully_paid = _quotation_is_fully_paid(quote) or quote.order_status in (
        'pago_recibido', 'enviado', 'recibido', 'modificado_y_enviado',
    )
    return {
        'phone': phone,
        'has_phone': bool(_wa_normalize_phone(phone)),
        'wa_share_url': _wa_me_url(phone, share_msg),
        'wa_payment_reminder_url': _wa_me_url(phone, reminder_msg),
        'is_fully_paid': fully_paid,
        'needs_payment': not fully_paid and quote.quotation_status not in ('cancelada',),
    }


def _wa_build_message(title: str, lines: list[str], link: str = '') -> str:
    """
    Mensaje WhatsApp ordenado y minimalista.
    El enlace va dentro del texto (no como campo link separado).
    """
    parts = [title.strip()] if title else []
    for line in lines:
        text = (line or '').strip()
        if text:
            parts.append(text)
    url = (link or '').strip()
    if url:
        parts.append(url)
    return "\n".join(parts)


def _notify_whatsapp_n8n(
    *,
    message: str,
    link: str = '',
    phone: str = '',
    request=None,
    pdf_bytes: bytes | None = None,
    pdf_filename: str = '',
    image_bytes: bytes | None = None,
    image_filename: str = '',
    image_content_type: str = 'image/jpeg',
) -> bool:
    """
    Envía notificación a WhatsApp vía webhook n8n.
    Si hay PDF, va como archivo binario (multipart, campo pdf).
    Si hay imagen, va como archivo binario (multipart, campo image).
    El enlace, cuando existe, va en `link` y no se pega al texto.
    """
    try:
        settings_obj = SiteSettings.load()
    except Exception:
        logger.exception('[WA-N8N] No se pudo cargar SiteSettings')
        return False

    if not getattr(settings_obj, 'wa_n8n_enabled', True):
        logger.info('[WA-N8N] Notificaciones desactivadas')
        return False

    webhook = (getattr(settings_obj, 'wa_n8n_webhook_url', '') or '').strip()
    target = (phone or getattr(settings_obj, 'wa_n8n_phone', '') or '').strip()
    if not webhook:
        logger.warning('[WA-N8N] Falta wa_n8n_webhook_url')
        return False
    if not target:
        logger.warning('[WA-N8N] Falta teléfono / Group ID destino')
        return False

    absolute_link = _absolute_url(link, request=request) if link else ''
    final_message = (message or '').strip()
    pdf_name = (pdf_filename or 'cotizacion.pdf').strip()
    image_name = (image_filename or 'comprobante.jpg').strip()
    image_mime = (image_content_type or 'image/jpeg').strip() or 'image/jpeg'
    headers = {}
    api_key = (getattr(settings_obj, 'wa_n8n_api_key', '') or '').strip()
    if api_key:
        headers['x-api-key'] = api_key

    try:
        import requests
        from io import BytesIO
        if pdf_bytes or image_bytes:
            data = {
                'phone': target,
                'message': final_message,
            }
            files = {}
            if pdf_bytes:
                data['filename'] = pdf_name
                files['pdf'] = (pdf_name, BytesIO(pdf_bytes), 'application/pdf')
            if image_bytes:
                data['image_filename'] = image_name
                data['filename'] = data.get('filename') or image_name
                files['image'] = (image_name, BytesIO(image_bytes), image_mime)
            resp = requests.post(
                webhook,
                data=data,
                files=files,
                headers=headers,
                timeout=25,
            )
        else:
            payload = {
                'phone': target,
                'message': final_message,
            }
            if absolute_link:
                payload['link'] = absolute_link
            resp = requests.post(webhook, json=payload, headers=headers, timeout=12)
        logger.info(
            '[WA-N8N] POST %s status=%s phone=%s has_pdf=%s has_image=%s has_link=%s',
            webhook,
            resp.status_code,
            target,
            bool(pdf_bytes),
            bool(image_bytes),
            bool(absolute_link and not pdf_bytes and not image_bytes),
        )
        return 200 <= resp.status_code < 300
    except Exception:
        logger.exception('[WA-N8N] Error enviando webhook')
        return False


def _notify_wa_new_quotation(quote: Quotation, *, source: str = '', request=None) -> None:
    """WhatsApp: nueva cotización (formato minimalista)."""
    quote.sync_client_snapshot_from_profile(save=True)
    items = list(quote.items.select_related('product')[:6])
    lines_items = []
    for it in items:
        name = getattr(it, 'display_name', None) or getattr(it.product, 'name', None) or 'Producto'
        lines_items.append(f"• {name} x{it.quantity}")
    more = quote.items.count() - len(items)
    if more > 0:
        lines_items.append(f"• … y {more} más")

    source_label = source or ('Cliente registrado' if quote.existing_client_id else 'Cotización')
    lines = [
        f"COT-{quote.id}",
        f"Origen: {source_label}",
        f"Cliente: {quote.display_client_name or '—'}",
        f"Tel: {quote.display_client_phone or '—'}",
        f"Correo: {quote.display_client_email or '—'}",
        f"Total: {_wa_money(quote.total)}",
    ]
    if lines_items:
        lines.append("Productos:")
        lines.extend(lines_items)

    link = ''
    if request is not None:
        try:
            link = request.build_absolute_uri(reverse('store:quotation_detail', kwargs={'quotation_id': quote.id}))
        except Exception:
            link = f"/cotizaciones/{quote.id}/"
    else:
        link = f"/cotizaciones/{quote.id}/"

    message = _wa_build_message('🧊 *Nueva cotización*', lines, link=_absolute_url(link, request=request))
    _notify_whatsapp_n8n(message=message, link='', request=request)


def _notify_wa_quotation_payment(quote: Quotation, *, event: str = 'referencia', request=None) -> None:
    """WhatsApp: pago / referencia de cotización (formato minimalista)."""
    quote.sync_client_snapshot_from_profile(save=True)
    if event == 'pago_recibido':
        title = '💳 *Pago total de cotización*'
    elif event == 'pago_parcial':
        title = '💵 *Pago parcial de cotización*'
    else:
        title = '📎 *Referencia de pago subida*'

    lines = [
        f"COT-{quote.id}",
        f"Cliente: {quote.display_client_name or '—'}",
        f"Tel: {quote.display_client_phone or '—'}",
        f"Estado pedido: {quote.get_order_status_display()}",
        f"Total: {_wa_money(quote.total)}",
    ]
    if event == 'pago_parcial' and quote.partial_payment_amount:
        lines.append(f"Abono: {_wa_money(quote.partial_payment_amount)}")
        lines.append(f"Saldo: {_wa_money(quote.remaining_balance)}")
    elif event == 'pago_recibido':
        lines.append('Pago: Total')

    try:
        last_pay = quote.payments.order_by('-created_at', '-id').first()
        if last_pay:
            lines.append(f"Medio: {last_pay.get_method_display()}")
            if last_pay.notes:
                lines.append(f"Nota: {last_pay.notes}")
    except Exception:
        pass

    link = ''
    if request is not None:
        try:
            link = request.build_absolute_uri(reverse('store:quotation_detail', kwargs={'quotation_id': quote.id}))
        except Exception:
            link = f"/cotizaciones/{quote.id}/"
        if quote.payment_proof:
            try:
                link = request.build_absolute_uri(quote.payment_proof.url)
            except Exception:
                link = getattr(quote.payment_proof, 'url', link) or link
    else:
        link = f"/cotizaciones/{quote.id}/"

    message = _wa_build_message(title, lines, link=_absolute_url(link, request=request))
    _notify_whatsapp_n8n(message=message, link='', request=request)


def _notify_wa_combo_booking(booking: ComboBooking, *, request=None, event: str = 'nuevo') -> bool:
    """WhatsApp: agenda de combo (nuevo o fecha actualizada)."""
    quote = booking.quotation
    if quote:
        try:
            quote.sync_client_snapshot_from_profile(save=True)
        except Exception:
            pass

    if event == 'actualizado':
        title = '📅 *Agenda de combo actualizada*'
    else:
        title = '📅 *Nuevo agendamiento de combo*'

    date_txt = _format_event_when(booking.event_date, booking.event_end_date, booking.event_time) or '—'

    client = (
        booking.client_name
        or (quote.display_client_name if quote else '')
        or '—'
    )
    phone = (
        booking.client_phone
        or (quote.display_client_phone if quote else '')
        or '—'
    )
    combo_name = booking.combo.name if booking.combo_id else 'Combo'
    lines = [
        f"Combo: {combo_name}",
        f"Estado: {booking.get_status_display()}",
        f"Evento: {date_txt}",
        f"Cliente: {client}",
        f"Tel: {phone}",
        f"Lugar: {booking.location_text or '—'}",
        f"Paquete: {_wa_money(booking.package_price)}",
    ]
    if quote:
        lines.insert(1, f"COT-{quote.id}")
        lines.append(f"Total COT: {_wa_money(quote.total)}")
    if booking.maps_url:
        lines.append(f"Maps: {booking.maps_url}")
    if booking.notes:
        lines.append(f"Notas: {booking.notes}")
    if booking.created_by_id:
        lines.append(
            f"Agendó: {booking.created_by.get_full_name() or booking.created_by.username}"
        )

    link = ''
    if quote:
        if request is not None:
            try:
                link = request.build_absolute_uri(
                    reverse('store:quotation_detail', kwargs={'quotation_id': quote.id})
                )
            except Exception:
                link = f"/cotizaciones/{quote.id}/"
        else:
            link = f"/cotizaciones/{quote.id}/"
    else:
        if request is not None:
            try:
                link = request.build_absolute_uri(
                    reverse('store:inventory_combo_detail', kwargs={'combo_id': booking.combo_id})
                )
            except Exception:
                link = f"/inventory/combos/{booking.combo_id}/"
        else:
            link = f"/inventory/combos/{booking.combo_id}/"

    message = _wa_build_message(title, lines, link=_absolute_url(link, request=request))
    return _notify_whatsapp_n8n(message=message, link='', request=request)


def _notify_wa_finance_record(record: FinanceRecord, request=None) -> None:
    """WhatsApp: gasto o pago registrado en caja (formato minimalista)."""
    emoji = '📉' if record.record_type == 'gasto' else '📈'
    title = f"{emoji} *{record.get_record_type_display()} registrado*"
    lines = [
        f"Monto: {_wa_money(record.amount)}",
        f"Categoría: {record.get_category_display()}",
        f"Descripción: {record.description}",
        f"Fecha: {record.recorded_at}",
    ]
    if record.payee:
        lines.append(f"Beneficiario: {record.payee}")
    if record.payment_method:
        lines.append(f"Medio: {record.get_payment_method_display()}")
    if record.related_quotation_id:
        lines.append(f"Cotización: COT-{record.related_quotation_id}")
    if record.notes:
        lines.append(f"Notas: {record.notes}")
    if record.created_by_id:
        lines.append(f"Por: {record.created_by.get_full_name() or record.created_by.username}")

    link = ''
    if request is not None:
        try:
            link = request.build_absolute_uri(reverse('store:finance_list'))
        except Exception:
            link = '/manager/finanzas/'
        if record.receipt:
            try:
                link = request.build_absolute_uri(record.receipt.url)
            except Exception:
                link = getattr(record.receipt, 'url', link) or link
    else:
        link = '/manager/finanzas/'

    message = _wa_build_message(title, lines, link=_absolute_url(link, request=request))
    _notify_whatsapp_n8n(message=message, link='', request=request)


def _notify_telegram_new_quotation(quote: Quotation, is_registered: bool) -> None:
    """Envía alerta a Telegram con datos de la cotización y el PDF adjunto. Requiere TELEGRAM_BOT_TOKEN y TELEGRAM_CHAT_ID en settings."""
    from django.conf import settings
    token = getattr(settings, 'TELEGRAM_BOT_TOKEN', None)
    chat_id = getattr(settings, 'TELEGRAM_CHAT_ID', None)
    logger.info(
        "[TELEGRAM] Preparando envío. token_set=%s chat_id=%r quote_id=%s",
        bool(token),
        chat_id,
        getattr(quote, "id", None),
    )
    if not token or not chat_id:
        logger.warning("[TELEGRAM] Falta TELEGRAM_BOT_TOKEN o TELEGRAM_CHAT_ID; no se enviará mensaje")
        return
    try:
        import requests
    except Exception:
        logger.exception("[TELEGRAM] No se pudo importar requests; omitiendo notificación")
        return

    tipo = 'Registrado' if is_registered and quote.existing_client_id else 'Invitado / Anónimo'
    lineas = [
        f"🧊 Nueva cotización / pedido #{quote.id}",
        f"Tipo de cliente: {tipo}",
        f"Nombre: {quote.client_name or '—'}",
        f"Correo: {quote.client_email or '—'}",
        f"Teléfono (WhatsApp): {quote.client_phone or '—'}",
        f"Ubicación: {quote.display_client_departamento or '—'} - {quote.display_client_city or '—'}",
        f"Total: {quote.total} COP",
    ]
    if quote.notes:
        lineas.append(f"Notas: {quote.notes}")

    text = "\n".join(lineas)
    
    # Enviar mensaje de texto primero
    try:
        logger.info("[TELEGRAM] Enviando mensaje a chat_id=%r", chat_id)
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={
                'chat_id': chat_id,
                'text': text,
                'parse_mode': 'HTML',
            },
            timeout=5,
        )
        logger.info(
            "[TELEGRAM] Mensaje texto status=%s body=%s",
            resp.status_code,
            (resp.text or "")[:300],
        )
    except Exception:
        logger.exception("[TELEGRAM] Error al enviar mensaje de texto")
        # Continuar intentando enviar PDF aunque falle el texto

    # Generar y enviar PDF
    try:
        from io import BytesIO

        pdf_bytes, err = _build_quotation_pdf_bytes(quote)
        if not pdf_bytes:
            logger.warning("[TELEGRAM] No se pudo generar PDF: %s", err)
            return

        safe_client = slugify(quote.client_name or 'sin-cliente')[:40]
        safe_date = quote.created_at.strftime('%Y-%m-%d')
        filename = f"COT{quote.id}-{safe_date}-{safe_client}.pdf"

        # Enviar PDF como documento
        logger.info("[TELEGRAM] Enviando PDF (%d bytes) a chat_id=%r", len(pdf_bytes), chat_id)
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendDocument",
            data={
                'chat_id': chat_id,
                'caption': f'📄 PDF de la cotización COT{quote.id}',
            },
            files={
                'document': (filename, BytesIO(pdf_bytes), 'application/pdf'),
            },
            timeout=10,
        )
        logger.info(
            "[TELEGRAM] PDF status=%s body=%s",
            resp.status_code,
            (resp.text or "")[:300],
        )
    except ImportError:
        logger.warning("[TELEGRAM] xhtml2pdf no está instalado; no se enviará PDF")
    except Exception:
        logger.exception("[TELEGRAM] Error al generar o enviar PDF")


def _parse_quote_line_key(key):
    """Parse session key 'productId' or 'productId:rentalPriceId'."""
    parts = str(key).split(':')
    try:
        product_id = int(parts[0])
    except (TypeError, ValueError):
        return None, None
    rental_price_id = None
    if len(parts) >= 2 and parts[1]:
        try:
            rental_price_id = int(parts[1])
        except (TypeError, ValueError):
            rental_price_id = None
    return product_id, rental_price_id


def _is_custom_quote_key(key) -> bool:
    return str(key or '').startswith('custom:')


def _normalize_custom_quote_entry(raw) -> dict:
    """Normalize custom extra line in quotation session."""
    name = 'Extra'
    qty = 1
    unit_price = Decimal('0.00')
    discount_value = Decimal('0.00')
    discount_type = 'percent'
    if isinstance(raw, dict):
        name = (str(raw.get('name') or '')).strip() or 'Extra'
        try:
            qty = int(raw.get('qty', 1))
        except (TypeError, ValueError):
            qty = 1
        try:
            unit_price = Decimal(str(raw.get('unit_price', 0)).replace(',', '.'))
        except Exception:
            unit_price = Decimal('0.00')
        raw_type = str(raw.get('discount_type') or 'percent').strip().lower()
        discount_type = 'amount' if raw_type in ('amount', 'value', 'fixed', '$', 'cop') else 'percent'
        raw_disc = raw.get('discount_value', None)
        if raw_disc is None:
            raw_disc = raw.get('discount_percent', 0)
        try:
            discount_value = Decimal(str(raw_disc).replace(',', '.'))
        except Exception:
            discount_value = Decimal('0.00')
    if qty < 1:
        qty = 1
    if unit_price < 0:
        unit_price = Decimal('0.00')
    if discount_value < 0:
        discount_value = Decimal('0.00')
    if discount_type == 'percent' and discount_value > 100:
        discount_value = Decimal('100.00')
    if discount_type == 'amount' and discount_value > unit_price:
        discount_value = unit_price
    discount_value = discount_value.quantize(Decimal('0.01'))
    unit_price = unit_price.quantize(Decimal('0.01'))
    image_item_id = None
    source_image = ''
    flavor_ids = []
    flavor_names = []
    flavor_images = []
    if isinstance(raw, dict):
        try:
            iid = raw.get('image_item_id')
            image_item_id = int(iid) if iid not in (None, '', 'null') else None
        except (TypeError, ValueError):
            image_item_id = None
        source_image = str(raw.get('source_image') or '').strip()[:300]
        for raw_fid in (raw.get('flavor_ids') or []):
            try:
                flavor_ids.append(int(raw_fid))
            except (TypeError, ValueError):
                continue
        for raw_name in (raw.get('flavor_names') or []):
            txt = str(raw_name or '').strip()
            if txt:
                flavor_names.append(txt[:120])
        for raw_img in (raw.get('flavor_images') or []):
            url = str(raw_img or '').strip()
            if url:
                flavor_images.append(url[:500])
        if not flavor_names and 'Sabores:' in name:
            tail = name.split('Sabores:', 1)[1].strip()
            flavor_names = [p.strip() for p in tail.split(',') if p.strip()]
        # Si hay IDs pero faltan imágenes (p.ej. sesión vieja), resolver desde catálogo
        if flavor_ids and len(flavor_images) < len(flavor_ids):
            try:
                by_id = {
                    p.id: p
                    for p in Product.objects.filter(pk__in=flavor_ids).only('id', 'image', 'name')
                }
                resolved_imgs = []
                resolved_names = []
                for fid in flavor_ids:
                    p = by_id.get(fid)
                    if not p:
                        continue
                    resolved_names.append(p.name)
                    try:
                        resolved_imgs.append(p.image.url if p.image else '')
                    except Exception:
                        resolved_imgs.append('')
                if resolved_names and not flavor_names:
                    flavor_names = resolved_names
                if any(resolved_imgs):
                    flavor_images = resolved_imgs
            except Exception:
                pass
    flavors = [
        {
            'name': flavor_names[i] if i < len(flavor_names) else '',
            'image_url': flavor_images[i] if i < len(flavor_images) else '',
        }
        for i in range(len(flavor_names))
        if (flavor_names[i] if i < len(flavor_names) else '')
    ]
    return {
        'kind': 'custom',
        'name': name[:200],
        'qty': qty,
        'unit_price': float(unit_price),
        'discount_type': discount_type,
        'discount_value': float(discount_value),
        'discount_percent': float(discount_value) if discount_type == 'percent' else 0.0,
        'image_item_id': image_item_id,
        'source_image': source_image,
        'flavor_ids': flavor_ids,
        'flavor_names': flavor_names,
        'flavor_images': flavor_images,
        'flavors': flavors,
    }


def _custom_unit_after_discount(list_price, discount_type='percent', discount_value=0) -> Decimal:
    base = list_price if isinstance(list_price, Decimal) else Decimal(str(list_price or 0))
    try:
        disc = Decimal(str(discount_value or 0))
    except Exception:
        disc = Decimal('0.00')
    if disc <= 0:
        return base.quantize(Decimal('0.01'))
    dtype = str(discount_type or 'percent').strip().lower()
    if dtype == 'amount':
        final = base - disc
    else:
        final = base * (Decimal('1') - (disc / Decimal('100')))
    if final < 0:
        final = Decimal('0.00')
    return final.quantize(Decimal('0.01'))


def _normalize_quote_entry(raw) -> dict:
    """Normalize session line to {qty, discount_type, discount_value, rental_price_id}."""
    qty = 1
    discount_value = Decimal('0.00')
    discount_type = 'percent'
    rental_price_id = None
    if isinstance(raw, dict):
        try:
            qty = int(raw.get('qty', 1))
        except (TypeError, ValueError):
            qty = 1
        raw_type = str(raw.get('discount_type') or 'percent').strip().lower()
        discount_type = 'amount' if raw_type in ('amount', 'value', 'fixed', '$', 'cop') else 'percent'
        # Compat: discount_value nuevo; si no, discount_percent legado
        raw_disc = raw.get('discount_value', None)
        if raw_disc is None:
            raw_disc = raw.get('discount_percent', 0)
        try:
            discount_value = Decimal(str(raw_disc).replace(',', '.'))
        except Exception:
            discount_value = Decimal('0.00')
        try:
            rid = raw.get('rental_price_id')
            rental_price_id = int(rid) if rid not in (None, '', 'null') else None
        except (TypeError, ValueError):
            rental_price_id = None
    else:
        try:
            qty = int(raw)
        except (TypeError, ValueError):
            qty = 1
    if qty < 1:
        qty = 1
    if discount_value < 0:
        discount_value = Decimal('0.00')
    if discount_type == 'percent' and discount_value > 100:
        discount_value = Decimal('100.00')
    discount_value = discount_value.quantize(Decimal('0.01'))
    image_item_id = None
    if isinstance(raw, dict):
        try:
            iid = raw.get('image_item_id')
            image_item_id = int(iid) if iid not in (None, '', 'null') else None
        except (TypeError, ValueError):
            image_item_id = None
    return {
        'qty': qty,
        'discount_type': discount_type,
        'discount_value': float(discount_value),
        # Compat lectura templates/JS antiguos
        'discount_percent': float(discount_value) if discount_type == 'percent' else 0.0,
        'rental_price_id': rental_price_id,
        'image_item_id': image_item_id,
    }


def _quote_line_image_urls(session_quote) -> dict:
    """Mapa item_id -> URLs de fotos ya guardadas en líneas de cotización."""
    ids = []
    for entry in (session_quote or {}).values():
        if not isinstance(entry, dict):
            continue
        iid = entry.get('image_item_id')
        try:
            if iid not in (None, '', 'null'):
                ids.append(int(iid))
        except (TypeError, ValueError):
            continue
    grouped = {}
    if not ids:
        return grouped
    for img in QuotationItemImage.objects.filter(item_id__in=ids).order_by('sort_order', 'id'):
        if not img.image:
            continue
        try:
            url = img.image.url
        except Exception:
            continue
        grouped.setdefault(img.item_id, []).append(url)
    return grouped


def _quote_line_image_errors(request, session_quote) -> list:
    errors = []
    for line_key in (session_quote or {}):
        files = request.FILES.getlist(f'line_images_{line_key}')
        if len(files) > 4:
            errors.append('Máximo 4 imágenes por producto.')
        for f in files[:4]:
            err = _portfolio_valid_image(f)
            if err:
                errors.append(err)
    return errors


def _parse_portfolio_price(label) -> Decimal:
    """Extrae un monto COP de etiquetas como 'Desde $390.000'."""
    text = str(label or '')
    match = re.search(r'(\d{1,3}(?:\.\d{3})+|\d+)', text)
    if not match:
        return Decimal('0.00')
    raw = match.group(1).replace('.', '')
    try:
        return Decimal(raw).quantize(Decimal('0.01'))
    except Exception:
        return Decimal('0.00')


def _format_portfolio_price_label(amount) -> str:
    """Formato corto '$390.000' para etiqueta pública."""
    try:
        value = Decimal(str(amount or 0)).quantize(Decimal('1'), rounding=ROUND_HALF_UP)
    except Exception:
        return ''
    if value <= 0:
        return ''
    return f"${value:,.0f}".replace(',', '.')


def _portfolio_unit_price(obj) -> Decimal:
    """Precio de cotización: price_total numérico, si no parsea price_label."""
    total = getattr(obj, 'price_total', None)
    if total is not None:
        try:
            amount = Decimal(str(total))
            if amount > 0:
                return amount.quantize(Decimal('0.01'))
        except Exception:
            pass
    return _parse_portfolio_price(getattr(obj, 'price_label', ''))


def _read_portfolio_price_total(raw) -> Decimal | None:
    """Lee precio total del POST; vacío → None."""
    text = str(raw or '').strip().replace('$', '').replace(' ', '')
    if not text:
        return None
    # Acepta 390000, 390.000 o 390000.00
    if re.fullmatch(r'\d{1,3}(?:\.\d{3})+', text):
        text = text.replace('.', '')
    else:
        text = text.replace(',', '.')
    try:
        amount = Decimal(text)
    except Exception:
        return None
    if amount < 0:
        return None
    return amount.quantize(Decimal('0.01'))


def _read_portfolio_machine(raw):
    """Resuelve tipo de máquina (Product) desde el POST del portafolio."""
    try:
        machine_id = int(raw or 0)
    except (TypeError, ValueError):
        return None
    if machine_id <= 0:
        return None
    options = {p.id: p for p in _granizado_machine_options()}
    return options.get(machine_id)


def _storage_file_url(name) -> str:
    if not name:
        return ''
    try:
        from django.core.files.storage import default_storage
        return default_storage.url(name)
    except Exception:
        return ''


def _attach_quotation_line_images(request, item, line_key, source_item_id, previous_names, source_image=''):
    files = [f for f in request.FILES.getlist(f'line_images_{line_key}') if f][:4]
    valid = []
    for f in files:
        if _portfolio_valid_image(f):
            continue
        valid.append(f)
    if valid:
        for i, f in enumerate(valid):
            QuotationItemImage.objects.create(item=item, image=f, sort_order=i)
        return
    names = []
    try:
        names = previous_names.get(int(source_item_id)) or []
    except (TypeError, ValueError):
        names = []
    for i, name in enumerate(names[:4]):
        if not name:
            continue
        obj = QuotationItemImage(item=item, sort_order=i)
        obj.image.name = name
        obj.save()
    if names:
        return
    source_image = str(source_image or '').strip()
    if source_image:
        obj = QuotationItemImage(item=item, sort_order=0)
        obj.image.name = source_image
        obj.save()


def _quote_base_unit_price(product, rental_price_id=None) -> Decimal:
    """Catalog/list unit price before line discount (supports rental tariffs)."""
    if rental_price_id:
        tariff = ProductRentalPrice.objects.filter(
            id=rental_price_id,
            product_id=product.id,
            is_active=True,
        ).first()
        if tariff:
            return tariff.price
    return product.selling_price or Decimal('0.00')


def _quote_unit_price(
    product,
    discount_value=0,
    rental_price_id=None,
    discount_type='percent',
    discount_percent=None,
) -> Decimal:
    """Unit price after optional line discount (% or fixed amount)."""
    base = _quote_base_unit_price(product, rental_price_id=rental_price_id)
    # Compat: callers antiguos solo pasan discount_percent
    if discount_percent is not None and (discount_value is None or discount_value == 0):
        discount_value = discount_percent
        discount_type = 'percent'
    try:
        disc = Decimal(str(discount_value or 0))
    except Exception:
        disc = Decimal('0.00')
    if disc <= 0:
        return base

    dtype = str(discount_type or 'percent').strip().lower()
    if dtype in ('amount', 'value', 'fixed', '$', 'cop'):
        if disc > base:
            disc = base
        return (base - disc).quantize(Decimal('0.01'))

    if disc > 100:
        disc = Decimal('100.00')
    factor = (Decimal('100') - disc) / Decimal('100')
    return (base * factor).quantize(Decimal('0.01'))


def _get_quote_session(request) -> dict:
    """Return quotation session: product lines + custom extras."""
    data = request.session.get('quotation', {})
    if not isinstance(data, dict):
        data = {}
    clean: dict[str, dict] = {}
    for k, v in data.items():
        key = str(k)
        if _is_custom_quote_key(key):
            clean[key] = _normalize_custom_quote_entry(v)
            continue
        product_id, rental_from_key = _parse_quote_line_key(key)
        if product_id is None:
            continue
        entry = _normalize_quote_entry(v)
        if rental_from_key and not entry.get('rental_price_id'):
            entry['rental_price_id'] = rental_from_key
        if entry.get('rental_price_id'):
            line_key = f"{product_id}:{entry['rental_price_id']}"
        else:
            line_key = str(product_id)
        clean[line_key] = entry
    request.session['quotation'] = clean
    request.session.modified = True
    return clean


def _quote_payload(request) -> dict:
    """Build JSON payload for current quotation session."""
    q = _get_quote_session(request)
    line_image_urls = _quote_line_image_urls(q)
    product_ids = set()
    rental_ids = set()
    for key, entry in q.items():
        if _is_custom_quote_key(key):
            continue
        pid, rid = _parse_quote_line_key(key)
        if pid is None:
            continue
        product_ids.add(pid)
        rid = entry.get('rental_price_id') or rid
        if rid:
            rental_ids.add(rid)

    products = Product.objects.filter(id__in=product_ids).select_related('category')
    by_id = {p.id: p for p in products}
    tariffs = {
        t.id: t
        for t in ProductRentalPrice.objects.filter(id__in=rental_ids, is_active=True).select_related('product')
    }

    items = []
    total = Decimal('0.00')
    total_base = Decimal('0.00')
    total_iva = Decimal('0.00')

    def split_iva(amount: Decimal):
        if amount is None:
            amount = Decimal('0.00')
        base = (amount / (Decimal('1.00') + IVA_RATE))
        iva = amount - base
        return base, iva

    for line_key, entry in q.items():
        if _is_custom_quote_key(line_key):
            custom = _normalize_custom_quote_entry(entry)
            qty = custom['qty']
            list_unit = Decimal(str(custom['unit_price']))
            unit = _custom_unit_after_discount(
                list_unit,
                discount_type=custom['discount_type'],
                discount_value=custom['discount_value'],
            )
            subtotal = unit * qty
            total += subtotal
            base_subtotal, iva_subtotal = split_iva(subtotal)
            base_unit, iva_unit = split_iva(unit)
            total_base += base_subtotal
            total_iva += iva_subtotal
            discount_unit = (list_unit - unit) if unit < list_unit else Decimal('0.00')
            custom_urls = line_image_urls.get(custom.get('image_item_id')) or []
            if not custom_urls and custom.get('source_image'):
                src_url = _storage_file_url(custom.get('source_image'))
                custom_urls = [src_url] if src_url else []
            items.append({
                'id': None,
                'line_key': line_key,
                'is_custom': True,
                'name': custom['name'],
                'category': 'Extra personalizado',
                'image_url': custom_urls[0] if custom_urls else '',
                'line_image_urls': custom_urls,
                'qty': qty,
                'discount_type': custom['discount_type'],
                'discount_value': float(custom['discount_value']),
                'discount_percent': float(custom['discount_percent']),
                'rental_price_id': None,
                'period_label': '',
                'list_unit_price': float(list_unit),
                'unit_price': float(unit),
                'unit_base': float(base_unit),
                'unit_iva': float(iva_unit),
                'original_unit_price': float(list_unit),
                'discount_unit': float(discount_unit),
                'discount_total': float(discount_unit * qty),
                'subtotal': float(subtotal),
                'subtotal_base': float(base_subtotal),
                'subtotal_iva': float(iva_subtotal),
                'flavor_names': custom.get('flavor_names') or [],
                'flavor_images': custom.get('flavor_images') or [],
                'flavors': custom.get('flavors') or [],
            })
            continue

        pid, rid_from_key = _parse_quote_line_key(line_key)
        p = by_id.get(pid)
        if not p:
            continue
        qty = entry['qty']
        discount_type = entry.get('discount_type') or 'percent'
        discount_value = entry.get('discount_value', entry.get('discount_percent', 0))
        rental_price_id = entry.get('rental_price_id') or rid_from_key
        tariff = tariffs.get(rental_price_id) if rental_price_id else None

        list_unit = _quote_base_unit_price(p, rental_price_id=rental_price_id)
        unit = _quote_unit_price(
            p,
            discount_value=discount_value,
            discount_type=discount_type,
            rental_price_id=rental_price_id,
        )
        subtotal = unit * qty
        total += subtotal
        base_subtotal, iva_subtotal = split_iva(subtotal)
        base_unit, iva_unit = split_iva(unit)
        total_base += base_subtotal
        total_iva += iva_subtotal

        discount_unit = (list_unit - unit) if unit < list_unit else Decimal('0.00')
        discount_total = discount_unit * qty
        display_name = p.name
        period_label = ''
        if tariff:
            period_label = tariff.get_period_type_display()
            display_name = f'{p.name} · {period_label}'

        extra_urls = line_image_urls.get(entry.get('image_item_id') if isinstance(entry, dict) else None) or []
        items.append({
            'id': p.id,
            'line_key': line_key,
            'is_custom': False,
            'name': display_name,
            'category': p.category.name,
            'image_url': (extra_urls[0] if extra_urls else (p.image.url if p.image else '')),
            'line_image_urls': extra_urls,
            'qty': qty,
            'discount_type': discount_type,
            'discount_value': float(discount_value),
            'discount_percent': float(discount_value) if discount_type == 'percent' else 0.0,
            'rental_price_id': rental_price_id,
            'period_label': period_label,
            'list_unit_price': float(list_unit),
            'unit_price': float(unit),
            'unit_base': float(base_unit),
            'unit_iva': float(iva_unit),
            'original_unit_price': float(p.price),
            'discount_unit': float(discount_unit),
            'discount_total': float(discount_total),
            'subtotal': float(subtotal),
            'subtotal_base': float(base_subtotal),
            'subtotal_iva': float(iva_subtotal),
        })
    return {
        'items': items,
        'total': float(total),
        'total_base': float(total_base),
        'total_iva': float(total_iva),
    }


def quotation_ajax_add(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    q = _get_quote_session(request)
    ids = request.POST.getlist('products[]') or request.POST.getlist('products') or []
    added = 0
    for raw in ids:
        raw = str(raw).strip()
        if not raw:
            continue
        product_id, rental_price_id = _parse_quote_line_key(raw)
        if product_id is None:
            continue
        if not Product.objects.filter(id=product_id, available=True).exists():
            continue
        if rental_price_id:
            if not ProductRentalPrice.objects.filter(
                id=rental_price_id, product_id=product_id, is_active=True
            ).exists():
                continue
            key = f'{product_id}:{rental_price_id}'
        else:
            # Alquileres deben agregarse por tarifa (hora/día/semana/mes)
            prod = Product.objects.filter(id=product_id, available=True).only('id', 'product_type').first()
            if not prod:
                continue
            if prod.is_rental:
                continue
            key = str(product_id)
            rental_price_id = None
        if key not in q:
            q[key] = {
                'qty': 1,
                'discount_type': 'percent',
                'discount_value': 0.0,
                'discount_percent': 0.0,
                'rental_price_id': rental_price_id,
            }
            added += 1
    request.session['quotation'] = q
    request.session.modified = True
    payload = _quote_payload(request)
    payload['added'] = added
    return JsonResponse(payload)


def quotation_ajax_add_custom(request):
    """Agregar un ítem extra personalizado (nombre + precio + cantidad)."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    name = (request.POST.get('name') or '').strip()
    if not name:
        return JsonResponse({'error': 'El nombre del extra es obligatorio'}, status=400)
    try:
        qty = int(request.POST.get('qty') or 1)
    except (TypeError, ValueError):
        qty = 1
    if qty < 1:
        qty = 1
    try:
        unit_price = Decimal(str(request.POST.get('unit_price') or '0').replace(',', '.'))
    except Exception:
        return JsonResponse({'error': 'Precio inválido'}, status=400)
    if unit_price < 0:
        unit_price = Decimal('0.00')

    q = _get_quote_session(request)
    key = f'custom:{uuid.uuid4().hex[:12]}'
    q[key] = _normalize_custom_quote_entry({
        'name': name,
        'qty': qty,
        'unit_price': float(unit_price),
        'discount_type': 'percent',
        'discount_value': 0.0,
    })
    request.session['quotation'] = q
    request.session.modified = True
    payload = _quote_payload(request)
    payload['added'] = 1
    payload['line_key'] = key
    return JsonResponse(payload)


def quotation_ajax_add_portfolio(request):
    """Agrega un paquete o adicional del portafolio como línea de la cotización."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    kind = (request.POST.get('kind') or '').strip().lower()
    try:
        obj_id = int(request.POST.get('id') or 0)
    except (TypeError, ValueError):
        obj_id = 0
    if kind == 'package':
        obj = (
            PortfolioPackage.objects.filter(pk=obj_id, is_active=True)
            .select_related('machine')
            .first()
        )
        label = 'Paquete'
    elif kind == 'addon':
        obj = PortfolioAddon.objects.filter(pk=obj_id, is_active=True).first()
        label = 'Adicional'
    else:
        return JsonResponse({'error': 'Tipo no válido'}, status=400)
    if not obj:
        return JsonResponse({'error': 'No se encontró en el portafolio'}, status=404)

    try:
        qty = int(request.POST.get('qty') or 1)
    except (TypeError, ValueError):
        qty = 1
    if qty < 1:
        qty = 1
    raw_price = (request.POST.get('unit_price') or '').strip()
    if raw_price:
        try:
            unit_price = Decimal(str(raw_price).replace(',', '.'))
        except Exception:
            return JsonResponse({'error': 'Precio inválido'}, status=400)
    else:
        unit_price = _portfolio_unit_price(obj)
    if unit_price < 0:
        unit_price = Decimal('0.00')

    source_image = ''
    if getattr(obj, 'image', None):
        source_image = obj.image.name or ''

    flavor_ids = []
    flavor_names = []
    flavor_images = []
    tank_count = 0
    if kind == 'package':
        machine_name = obj.machine.name if getattr(obj, 'machine_id', None) and obj.machine else ''
        tank_count = _machine_tank_count(machine_name)
        raw_flavor_ids = request.POST.getlist('flavor_ids')
        if not raw_flavor_ids:
            # Compat: "12,19" en un solo campo
            joined = (request.POST.get('flavor_ids') or '').strip()
            if joined:
                raw_flavor_ids = [p.strip() for p in joined.split(',') if p.strip()]
        parsed_ids = []
        for raw in raw_flavor_ids:
            try:
                parsed_ids.append(int(raw))
            except (TypeError, ValueError):
                continue
        # Quitar duplicados preservando orden
        seen = set()
        unique_ids = []
        for fid in parsed_ids:
            if fid in seen:
                continue
            seen.add(fid)
            unique_ids.append(fid)
        if tank_count > 0:
            if len(unique_ids) != tank_count:
                return JsonResponse({
                    'error': (
                        f'Este combo es de {tank_count} tanque'
                        f'{"s" if tank_count != 1 else ""}: elige exactamente '
                        f'{tank_count} sabor{"es" if tank_count != 1 else ""}.'
                    ),
                    'tank_count': tank_count,
                }, status=400)
            flavors = list(
                Product.objects.filter(
                    pk__in=unique_ids,
                    available=True,
                    category__name__icontains='base de granizado',
                )
            )
            by_id = {p.id: p for p in flavors}
            ordered = [by_id[i] for i in unique_ids if i in by_id]
            if len(ordered) != tank_count:
                return JsonResponse({
                    'error': 'Hay sabores inválidos o no disponibles. Elige de nuevo.',
                    'tank_count': tank_count,
                }, status=400)
            flavor_ids = [p.id for p in ordered]
            flavor_names = [p.name for p in ordered]
            flavor_images = []
            for p in ordered:
                try:
                    flavor_images.append(p.image.url if p.image else '')
                except Exception:
                    flavor_images.append('')

    # Nombre limpio; los sabores van aparte (con fotos) en la línea
    line_name = f'{label}: {obj.title}'

    q = _get_quote_session(request)
    key = f'custom:{uuid.uuid4().hex[:12]}'
    q[key] = _normalize_custom_quote_entry({
        'name': line_name[:200],
        'qty': qty,
        'unit_price': float(unit_price),
        'discount_type': 'percent',
        'discount_value': 0.0,
        'source_image': source_image,
        'flavor_ids': flavor_ids,
        'flavor_names': flavor_names,
        'flavor_images': flavor_images,
    })
    request.session['quotation'] = q
    request.session.modified = True
    payload = _quote_payload(request)
    payload['added'] = 1
    payload['line_key'] = key
    payload['tank_count'] = tank_count
    payload['flavor_names'] = flavor_names
    payload['flavor_images'] = flavor_images
    return JsonResponse(payload)


def quotation_ajax_remove(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    q = _get_quote_session(request)
    line_key = (request.POST.get('line_key') or request.POST.get('product_id') or '').strip()
    if not line_key:
        return JsonResponse({'error': 'Invalid product_id'}, status=400)
    # Compat: si llega solo product_id numérico, borra esa clave
    q.pop(line_key, None)
    # También limpia claves legacy del producto sin tarifa
    if not _is_custom_quote_key(line_key):
        pid, _ = _parse_quote_line_key(line_key)
        if pid is not None and ':' not in line_key:
            q.pop(str(pid), None)
    request.session['quotation'] = q
    request.session.modified = True
    return JsonResponse(_quote_payload(request))


def quotation_ajax_update_qty(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    q = _get_quote_session(request)
    line_key = (request.POST.get('line_key') or request.POST.get('product_id') or '').strip()
    qty = request.POST.get('qty')
    try:
        qty_int = int(qty)
        if qty_int < 1:
            qty_int = 1
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid data'}, status=400)
    if line_key in q:
        if _is_custom_quote_key(line_key):
            entry = _normalize_custom_quote_entry(q[line_key])
            entry['qty'] = qty_int
        else:
            entry = _normalize_quote_entry(q[line_key])
            entry['qty'] = qty_int
        q[line_key] = entry
        request.session['quotation'] = q
        request.session.modified = True
    return JsonResponse(_quote_payload(request))


def quotation_ajax_update_discount(request):
    """Set line discount as percent (0-100) or fixed amount (COP per unit)."""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    q = _get_quote_session(request)
    line_key = (request.POST.get('line_key') or request.POST.get('product_id') or '').strip()
    raw_type = str(request.POST.get('discount_type') or 'percent').strip().lower()
    discount_type = 'amount' if raw_type in ('amount', 'value', 'fixed', '$', 'cop') else 'percent'
    discount_raw = request.POST.get('discount_value', request.POST.get('discount_percent', '0'))
    try:
        discount = Decimal(str(discount_raw).replace(',', '.'))
    except (ValueError, TypeError, Exception):
        return JsonResponse({'error': 'Invalid data'}, status=400)
    if discount < 0:
        discount = Decimal('0.00')
    if discount_type == 'percent' and discount > 100:
        discount = Decimal('100.00')
    if line_key in q:
        if _is_custom_quote_key(line_key):
            entry = _normalize_custom_quote_entry(q[line_key])
            if discount_type == 'amount':
                max_amount = Decimal(str(entry.get('unit_price') or 0))
                if discount > max_amount:
                    discount = max_amount
            entry['discount_type'] = discount_type
            entry['discount_value'] = float(discount.quantize(Decimal('0.01')))
            entry['discount_percent'] = entry['discount_value'] if discount_type == 'percent' else 0.0
            q[line_key] = _normalize_custom_quote_entry(entry)
        else:
            entry = _normalize_quote_entry(q[line_key])
            # Cap amount to list price when possible
            if discount_type == 'amount':
                pid, rid = _parse_quote_line_key(line_key)
                rid = entry.get('rental_price_id') or rid
                try:
                    product = Product.objects.get(id=pid, available=True)
                    max_amount = _quote_base_unit_price(product, rental_price_id=rid)
                    if discount > max_amount:
                        discount = max_amount
                except Product.DoesNotExist:
                    pass
            entry['discount_type'] = discount_type
            entry['discount_value'] = float(discount.quantize(Decimal('0.01')))
            entry['discount_percent'] = entry['discount_value'] if discount_type == 'percent' else 0.0
            q[line_key] = entry
        request.session['quotation'] = q
        request.session.modified = True
    return JsonResponse(_quote_payload(request))


# --- Calculadora de dilución con agua ---

def water_calculator(request):
    """Hub de calculadoras: dilución (ML) y costos (cálculo en cliente)."""
    products = DilutionBaseProduct.objects.filter(is_active=True).order_by('sort_order', 'name')
    return render(request, 'store/water_calculator.html', {'products': products})


@staff_member_required
def dilution_product_list(request):
    """Listado admin de productos base para la calculadora."""
    items = DilutionBaseProduct.objects.all().order_by('sort_order', 'name')
    return render(request, 'store/inventory/dilution_product_list.html', {'items': items})


@staff_member_required
def dilution_product_create(request):
    """Crear producto base para la calculadora."""
    if request.method == 'POST':
        form = DilutionBaseProductForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Producto base agregado a la calculadora.')
            return redirect('store:dilution_product_list')
    else:
        form = DilutionBaseProductForm()
    return render(request, 'store/inventory/dilution_product_form.html', {
        'form': form,
        'title': 'Nuevo producto base',
    })


@staff_member_required
def dilution_product_edit(request, item_id):
    """Editar producto base de la calculadora."""
    item = get_object_or_404(DilutionBaseProduct, id=item_id)
    if request.method == 'POST':
        form = DilutionBaseProductForm(request.POST, instance=item)
        if form.is_valid():
            form.save()
            messages.success(request, 'Producto base actualizado.')
            return redirect('store:dilution_product_list')
    else:
        form = DilutionBaseProductForm(instance=item)
    return render(request, 'store/inventory/dilution_product_form.html', {
        'form': form,
        'title': 'Editar producto base',
        'item': item,
    })


@staff_member_required
def dilution_product_delete(request, item_id):
    """Eliminar producto base de la calculadora."""
    item = get_object_or_404(DilutionBaseProduct, id=item_id)
    if request.method == 'POST':
        name = item.name
        item.delete()
        messages.success(request, f'"{name}" eliminado de la calculadora.')
        return redirect('store:dilution_product_list')
    return render(request, 'store/inventory/dilution_product_confirm_delete.html', {'item': item})


@staff_member_required
def site_views_hub(request):
    """Panel de configuración: landings / views públicas editables."""
    settings_obj = SiteSettings.load()
    try:
        pkg_count = PortfolioPackage.objects.filter(is_active=True).count()
    except Exception:
        pkg_count = 0
    try:
        addon_count = PortfolioAddon.objects.filter(is_active=True).count()
    except Exception:
        addon_count = 0
    try:
        stage_count = PrepStage.objects.filter(is_active=True).count()
    except Exception:
        stage_count = 0
    try:
        from .models import FlowDiagram
        flow_count = FlowDiagram.objects.count()
    except Exception:
        flow_count = 0

    def abs_url(name):
        try:
            path = reverse(f'store:{name}')
            return request.build_absolute_uri(path)
        except Exception:
            return ''

    views_catalog = [
        {
            'id': 'portfolio',
            'group': 'Eventos',
            'title': 'Portafolio',
            'subtitle': 'Landing comercial de paquetes y adicionales',
            'icon': 'bi-collection',
            'accent': 'gold',
            'public_name': 'portfolio_public',
            'public_path': '/portafolio/',
            'manage_name': 'portfolio_manage',
            'manage_label': 'Editar contenido',
            'meta': [
                f'{pkg_count} paquete(s)',
                f'{addon_count} adicional(es)',
            ],
            'updated_at': getattr(settings_obj, 'portfolio_updated_at', None),
            'note': 'Fuente comercial de la cotización y agenda del Paquete de Eventos.',
        },
        {
            'id': 'requisitos',
            'group': 'Eventos',
            'title': 'Requisitos del portafolio',
            'subtitle': 'Requisitos del servicio / política de cumplimiento',
            'icon': 'bi-clipboard-check',
            'accent': 'navy',
            'public_name': 'requisitos',
            'public_path': '/requisitos/',
            'manage_name': None,
            'manage_label': None,
            'meta': ['Landing pública'],
            'updated_at': None,
            'note': 'Página pública que el cliente ve antes o junto al portafolio.',
        },
        {
            'id': 'prep',
            'group': 'Eventos',
            'title': 'Preparación de eventos',
            'subtitle': 'Guía de preparación y etapas del evento',
            'icon': 'bi-stars',
            'accent': 'green',
            'public_name': 'prep_public',
            'public_path': '/preparacion/',
            'manage_name': 'prep_manage',
            'manage_label': 'Editar preparación',
            'meta': [f'{stage_count} etapa(s)'],
            'updated_at': None,
            'note': 'Contenido educativo para el cliente previo al evento.',
        },
        {
            'id': 'eventos',
            'group': 'Eventos',
            'title': 'Landing de eventos',
            'subtitle': 'Página principal de captura de leads de eventos',
            'icon': 'bi-calendar-heart',
            'accent': 'blue',
            'public_name': 'event_landing',
            'public_path': '/eventos/',
            'manage_name': 'event_leads_list',
            'manage_label': 'Ver leads',
            'meta': ['Captura de leads'],
            'updated_at': None,
            'note': 'Landing operativa de eventos y seguimiento en Leads.',
        },
        {
            'id': 'paquete_mesa',
            'group': 'Eventos',
            'title': 'Paquete de mesa',
            'subtitle': 'Landing específica del paquete de mesa',
            'icon': 'bi-cup-straw',
            'accent': 'blue',
            'public_name': 'paquete_mesa_landing',
            'public_path': '/eventos/paquete-de-mesa/',
            'manage_name': None,
            'manage_label': None,
            'meta': ['Landing pública'],
            'updated_at': None,
            'note': '',
        },
        {
            'id': 'advisor',
            'group': 'Comercial',
            'title': 'Asesor al cliente',
            'subtitle': 'Invitaciones y formulario guiado de asesoría',
            'icon': 'bi-person-lines-fill',
            'accent': 'navy',
            'public_name': None,
            'public_path': '/asesor/<token>/',
            'manage_name': 'advisor_invite_list',
            'manage_label': 'Gestionar invitaciones',
            'meta': ['Por enlace único'],
            'updated_at': None,
            'note': 'Cada cliente entra con su token personal.',
        },
        {
            'id': 'flujos',
            'group': 'Comercial',
            'title': 'Flujos',
            'subtitle': 'Diagramas / flujos públicos y editor manager',
            'icon': 'bi-diagram-3',
            'accent': 'blue',
            'public_name': 'flow_diagram_public_list',
            'public_path': '/flujos/',
            'manage_name': 'flow_diagram_list',
            'manage_label': 'Editar flujos',
            'meta': [f'{flow_count} flujo(s)'],
            'updated_at': None,
            'note': '',
        },
        {
            'id': 'alianza_biztra',
            'group': 'Alianzas',
            'title': 'Alianza Biztra',
            'subtitle': 'Landing de alianza comercial Biztra',
            'icon': 'bi-handshake',
            'accent': 'gold',
            'public_name': 'alianza_biztra',
            'public_path': '/alianza/biztra/',
            'manage_name': None,
            'manage_label': None,
            'meta': ['Landing pública'],
            'updated_at': None,
            'note': '',
        },
        {
            'id': 'alianza_drinzz',
            'group': 'Alianzas',
            'title': 'Alianza Drinzz',
            'subtitle': 'Landing de alianza + contrato Drinzz',
            'icon': 'bi-shop',
            'accent': 'green',
            'public_name': 'alianza_drinzz',
            'public_path': '/alianza/drinzz/',
            'manage_name': 'drinzz_contract_edit',
            'manage_label': 'Editar contrato',
            'meta': ['Landing + contrato'],
            'updated_at': None,
            'note': '',
        },
        {
            'id': 'site',
            'group': 'Sistema',
            'title': 'Configuración del sitio',
            'subtitle': 'Contacto, WhatsApp, redes y métodos de pago',
            'icon': 'bi-gear',
            'accent': 'navy',
            'public_name': 'home',
            'public_path': '/',
            'manage_name': 'site_settings_edit',
            'manage_label': 'Abrir configuración',
            'meta': ['Global'],
            'updated_at': getattr(settings_obj, 'updated_at', None),
            'note': 'Datos transversales que alimentan landings y cotizaciones.',
        },
    ]

    for item in views_catalog:
        item['public_url'] = (
            abs_url(item['public_name']) if item.get('public_name') else ''
        )
        item['manage_url'] = (
            reverse(f"store:{item['manage_name']}") if item.get('manage_name') else ''
        )

    groups = []
    seen = {}
    for item in views_catalog:
        g = item['group']
        if g not in seen:
            seen[g] = {'name': g, 'items': []}
            groups.append(seen[g])
        seen[g]['items'].append(item)

    return render(request, 'store/inventory/site_views_hub.html', {
        'groups': groups,
        'views_count': len(views_catalog),
        'settings_obj': settings_obj,
    })


@staff_member_required
def site_settings_edit(request):
    """Editar contacto, redes sociales, WhatsApp y métodos de pago del sitio."""
    settings_obj = SiteSettings.load()
    payment_methods = PaymentMethod.objects.all().order_by('sort_order', 'id')
    editing_payment = None
    payment_form = PaymentMethodForm()

    if request.method == 'GET' and request.GET.get('edit_payment'):
        try:
            editing_payment = PaymentMethod.objects.get(id=int(request.GET.get('edit_payment')))
            payment_form = PaymentMethodForm(instance=editing_payment)
        except (PaymentMethod.DoesNotExist, ValueError, TypeError):
            messages.error(request, 'Método de pago no encontrado.')
            return redirect('store:site_settings_edit')

    if request.method == 'POST':
        action = (request.POST.get('action') or 'save_settings').strip()

        if action == 'add_payment':
            payment_form = PaymentMethodForm(request.POST, request.FILES)
            if payment_form.is_valid():
                payment_form.save()
                messages.success(request, 'Método de pago agregado.')
                return redirect('store:site_settings_edit')
            messages.error(request, 'Revisa los datos del método de pago.')
            form = SiteSettingsForm(instance=settings_obj)
            return render(request, 'store/inventory/site_settings_form.html', {
                'form': form,
                'settings_obj': settings_obj,
                'payment_methods': payment_methods,
                'payment_form': payment_form,
                'editing_payment': None,
            })

        if action == 'edit_payment':
            try:
                editing_payment = PaymentMethod.objects.get(id=int(request.POST.get('payment_id') or 0))
            except (PaymentMethod.DoesNotExist, ValueError, TypeError):
                messages.error(request, 'No se pudo actualizar el método de pago.')
                return redirect('store:site_settings_edit')
            payment_form = PaymentMethodForm(request.POST, request.FILES, instance=editing_payment)
            if payment_form.is_valid():
                payment_form.save()
                messages.success(request, 'Método de pago actualizado.')
                return redirect('store:site_settings_edit')
            messages.error(request, 'Revisa los datos del método de pago.')
            form = SiteSettingsForm(instance=settings_obj)
            return render(request, 'store/inventory/site_settings_form.html', {
                'form': form,
                'settings_obj': settings_obj,
                'payment_methods': payment_methods,
                'payment_form': payment_form,
                'editing_payment': editing_payment,
            })

        if action == 'delete_payment':
            try:
                item_id = int(request.POST.get('payment_id') or 0)
                item = PaymentMethod.objects.get(id=item_id)
                item.delete()
                messages.success(request, 'Método de pago eliminado.')
            except (PaymentMethod.DoesNotExist, ValueError, TypeError):
                messages.error(request, 'No se pudo eliminar el método de pago.')
            return redirect('store:site_settings_edit')

        if action == 'toggle_payment':
            try:
                item_id = int(request.POST.get('payment_id') or 0)
                item = PaymentMethod.objects.get(id=item_id)
                item.is_active = not item.is_active
                item.save(update_fields=['is_active', 'updated_at'])
                messages.success(request, 'Estado del método de pago actualizado.')
            except (PaymentMethod.DoesNotExist, ValueError, TypeError):
                messages.error(request, 'No se pudo actualizar el método de pago.')
            return redirect('store:site_settings_edit')

        form = SiteSettingsForm(request.POST, instance=settings_obj)
        if form.is_valid():
            form.save()
            messages.success(request, 'Configuración del sitio actualizada.')
            return redirect('store:site_settings_edit')
    else:
        form = SiteSettingsForm(instance=settings_obj)

    return render(request, 'store/inventory/site_settings_form.html', {
        'form': form,
        'settings_obj': settings_obj,
        'payment_methods': payment_methods,
        'payment_form': payment_form,
        'editing_payment': editing_payment,
    })


def _portfolio_valid_image(file_obj, *, max_mb: int = 8) -> str:
    """Devuelve mensaje de error o '' si la imagen es válida."""
    if not file_obj:
        return ''
    name = (file_obj.name or '').lower()
    if not name.endswith(('.jpg', '.jpeg', '.png', '.webp')):
        return 'La imagen debe ser JPG, PNG o WEBP.'
    if file_obj.size and file_obj.size > max_mb * 1024 * 1024:
        return f'La imagen no puede superar {max_mb} MB.'
    return ''


def _portfolio_manage_respond(request, ok: bool, message: str, *, reload: bool = False, level: str = 'success'):
    """Respuesta unificada para POST del editor de portafolio (AJAX o redirect)."""
    is_ajax = request.headers.get('X-Requested-With') == 'XMLHttpRequest'
    if is_ajax:
        return JsonResponse({'ok': bool(ok), 'message': message or '', 'reload': bool(reload)})
    if ok:
        if level == 'warning':
            messages.warning(request, message)
        else:
            messages.success(request, message)
    elif message:
        messages.error(request, message)
    return redirect('store:portfolio_manage')


@staff_member_required
def portfolio_manage(request):
    """Staff: editar landing web de portafolio (hero, paquetes, galería). PDF solo interno."""
    settings_obj = SiteSettings.load()

    if request.method == 'POST':
        action = (request.POST.get('action') or 'save_content').strip()

        if action == 'remove_pdf':
            if settings_obj.portfolio_pdf:
                settings_obj.portfolio_pdf.delete(save=False)
                settings_obj.portfolio_pdf = None
                settings_obj.portfolio_updated_at = None
                settings_obj.save(update_fields=['portfolio_pdf', 'portfolio_updated_at', 'updated_at'])
                return _portfolio_manage_respond(request, True, 'PDF interno eliminado.', reload=True)
            return _portfolio_manage_respond(request, True, 'No había PDF para eliminar.', reload=True)

        if action == 'remove_cover':
            if settings_obj.portfolio_cover:
                settings_obj.portfolio_cover.delete(save=False)
                settings_obj.portfolio_cover = None
                settings_obj.save(update_fields=['portfolio_cover', 'updated_at'])
                return _portfolio_manage_respond(request, True, 'Miniatura OG eliminada.', reload=True)
            return _portfolio_manage_respond(request, True, 'No había miniatura para eliminar.', reload=True)

        if action == 'remove_hero':
            if settings_obj.portfolio_hero_image:
                settings_obj.portfolio_hero_image.delete(save=False)
                settings_obj.portfolio_hero_image = None
                settings_obj.save(update_fields=['portfolio_hero_image', 'updated_at'])
                return _portfolio_manage_respond(request, True, 'Imagen hero eliminada.', reload=True)
            return _portfolio_manage_respond(request, True, 'No había imagen hero.', reload=True)

        if action == 'remove_hero_video':
            if settings_obj.portfolio_hero_video:
                settings_obj.portfolio_hero_video.delete(save=False)
                settings_obj.portfolio_hero_video = None
                settings_obj.save(update_fields=['portfolio_hero_video', 'updated_at'])
                return _portfolio_manage_respond(request, True, 'Video hero eliminado.', reload=True)
            return _portfolio_manage_respond(request, True, 'No había video hero.', reload=True)

        if action == 'remove_about':
            if settings_obj.portfolio_about_image:
                settings_obj.portfolio_about_image.delete(save=False)
                settings_obj.portfolio_about_image = None
                settings_obj.save(update_fields=['portfolio_about_image', 'updated_at'])
                return _portfolio_manage_respond(request, True, 'Imagen de experiencia eliminada.', reload=True)
            return _portfolio_manage_respond(request, True, 'No había imagen de experiencia.', reload=True)

        if action == 'add_package':
            title = (request.POST.get('pkg_title') or '').strip()
            if not title:
                return _portfolio_manage_respond(request, False, 'El título del paquete es obligatorio.')
            img = request.FILES.get('pkg_image')
            err = _portfolio_valid_image(img)
            if err:
                return _portfolio_manage_respond(request, False, err)
            try:
                sort_order = max(0, int(request.POST.get('pkg_sort_order') or 0))
            except (TypeError, ValueError):
                sort_order = 0
            price_total = _read_portfolio_price_total(request.POST.get('pkg_price_total'))
            price_label = (request.POST.get('pkg_price_label') or '').strip()[:80]
            if not price_label and price_total is not None:
                price_label = _format_portfolio_price_label(price_total)[:80]
            machine = _read_portfolio_machine(request.POST.get('pkg_machine_id'))
            pkg = PortfolioPackage(
                title=title[:160],
                description=(request.POST.get('pkg_description') or '').strip(),
                machine=machine,
                price_total=price_total,
                price_label=price_label,
                link_url=(request.POST.get('pkg_link_url') or '').strip()[:300],
                sort_order=sort_order,
                is_active=bool(request.POST.get('pkg_is_active')),
            )
            if img:
                pkg.image = img
            pkg.save()
            return _portfolio_manage_respond(request, True, f'Paquete “{pkg.title}” creado.', reload=True)

        if action == 'update_package':
            pkg = get_object_or_404(PortfolioPackage, pk=request.POST.get('pkg_id'))
            title = (request.POST.get('pkg_title') or '').strip()
            if not title:
                return _portfolio_manage_respond(request, False, 'El título del paquete es obligatorio.')
            img = request.FILES.get('pkg_image')
            err = _portfolio_valid_image(img)
            if err:
                return _portfolio_manage_respond(request, False, err)
            try:
                sort_order = max(0, int(request.POST.get('pkg_sort_order') or 0))
            except (TypeError, ValueError):
                sort_order = pkg.sort_order
            price_total = _read_portfolio_price_total(request.POST.get('pkg_price_total'))
            price_label = (request.POST.get('pkg_price_label') or '').strip()[:80]
            if not price_label and price_total is not None:
                price_label = _format_portfolio_price_label(price_total)[:80]
            pkg.title = title[:160]
            pkg.description = (request.POST.get('pkg_description') or '').strip()
            pkg.machine = _read_portfolio_machine(request.POST.get('pkg_machine_id'))
            pkg.price_total = price_total
            pkg.price_label = price_label
            pkg.link_url = (request.POST.get('pkg_link_url') or '').strip()[:300]
            pkg.sort_order = sort_order
            pkg.is_active = bool(request.POST.get('pkg_is_active'))
            if img:
                if pkg.image:
                    pkg.image.delete(save=False)
                pkg.image = img
            pkg.save()
            return _portfolio_manage_respond(request, True, f'Paquete “{pkg.title}” actualizado.')

        if action == 'delete_package':
            pkg = get_object_or_404(PortfolioPackage, pk=request.POST.get('pkg_id'))
            title = pkg.title
            if pkg.image:
                pkg.image.delete(save=False)
            pkg.delete()
            return _portfolio_manage_respond(request, True, f'Paquete “{title}” eliminado.', reload=True, level='warning')

        if action == 'add_gallery':
            img = request.FILES.get('gallery_image')
            if not img:
                return _portfolio_manage_respond(request, False, 'Selecciona una imagen para la galería.')
            err = _portfolio_valid_image(img, max_mb=10)
            if err:
                return _portfolio_manage_respond(request, False, err)
            try:
                sort_order = max(0, int(request.POST.get('gallery_sort_order') or 0))
            except (TypeError, ValueError):
                sort_order = 0
            event_date = None
            raw_date = (request.POST.get('gallery_event_date') or '').strip()
            if raw_date:
                try:
                    from datetime import date as _date
                    event_date = _date.fromisoformat(raw_date)
                except ValueError:
                    return _portfolio_manage_respond(request, False, 'Fecha de galería inválida.')
            PortfolioGalleryImage.objects.create(
                image=img,
                caption=(request.POST.get('gallery_caption') or '').strip()[:200],
                location=(request.POST.get('gallery_location') or '').strip()[:160],
                event_date=event_date or timezone.now().date(),
                sort_order=sort_order,
                is_active=True,
            )
            return _portfolio_manage_respond(request, True, 'Foto agregada a la galería.', reload=True)

        if action == 'update_gallery':
            item = get_object_or_404(PortfolioGalleryImage, pk=request.POST.get('gallery_id'))
            try:
                sort_order = max(0, int(request.POST.get('gallery_sort_order') or 0))
            except (TypeError, ValueError):
                sort_order = item.sort_order
            item.caption = (request.POST.get('gallery_caption') or '').strip()[:200]
            item.location = (request.POST.get('gallery_location') or '').strip()[:160]
            raw_date = (request.POST.get('gallery_event_date') or '').strip()
            if raw_date:
                try:
                    from datetime import date as _date
                    item.event_date = _date.fromisoformat(raw_date)
                except ValueError:
                    return _portfolio_manage_respond(request, False, 'Fecha de galería inválida.')
            item.sort_order = sort_order
            item.is_active = bool(request.POST.get('gallery_is_active'))
            item.save(update_fields=['caption', 'location', 'event_date', 'sort_order', 'is_active'])
            return _portfolio_manage_respond(request, True, 'Foto de galería actualizada.')

        if action == 'delete_gallery':
            item = get_object_or_404(PortfolioGalleryImage, pk=request.POST.get('gallery_id'))
            if item.image:
                item.image.delete(save=False)
            item.delete()
            return _portfolio_manage_respond(request, True, 'Foto de galería eliminada.', reload=True, level='warning')

        if action == 'add_addon':
            title = (request.POST.get('addon_title') or '').strip()
            if not title:
                return _portfolio_manage_respond(request, False, 'El título del adicional es obligatorio.')
            img = request.FILES.get('addon_image')
            err = _portfolio_valid_image(img)
            if err:
                return _portfolio_manage_respond(request, False, err)
            try:
                sort_order = max(0, int(request.POST.get('addon_sort_order') or 0))
            except (TypeError, ValueError):
                sort_order = 0
            price_total = _read_portfolio_price_total(request.POST.get('addon_price_total'))
            price_label = (request.POST.get('addon_price_label') or '').strip()[:80]
            if not price_label and price_total is not None:
                price_label = _format_portfolio_price_label(price_total)[:80]
            addon = PortfolioAddon(
                title=title[:160],
                description=(request.POST.get('addon_description') or '').strip(),
                price_total=price_total,
                price_label=price_label,
                sort_order=sort_order,
                is_active=bool(request.POST.get('addon_is_active')),
            )
            if img:
                addon.image = img
            addon.save()
            return _portfolio_manage_respond(request, True, f'Adicional “{addon.title}” creado.', reload=True)

        if action == 'update_addon':
            addon = get_object_or_404(PortfolioAddon, pk=request.POST.get('addon_id'))
            title = (request.POST.get('addon_title') or '').strip()
            if not title:
                return _portfolio_manage_respond(request, False, 'El título del adicional es obligatorio.')
            img = request.FILES.get('addon_image')
            err = _portfolio_valid_image(img)
            if err:
                return _portfolio_manage_respond(request, False, err)
            try:
                sort_order = max(0, int(request.POST.get('addon_sort_order') or 0))
            except (TypeError, ValueError):
                sort_order = addon.sort_order
            price_total = _read_portfolio_price_total(request.POST.get('addon_price_total'))
            price_label = (request.POST.get('addon_price_label') or '').strip()[:80]
            if not price_label and price_total is not None:
                price_label = _format_portfolio_price_label(price_total)[:80]
            addon.title = title[:160]
            addon.description = (request.POST.get('addon_description') or '').strip()
            addon.price_total = price_total
            addon.price_label = price_label
            addon.sort_order = sort_order
            addon.is_active = bool(request.POST.get('addon_is_active'))
            if img:
                if addon.image:
                    addon.image.delete(save=False)
                addon.image = img
            addon.save()
            return _portfolio_manage_respond(request, True, f'Adicional “{addon.title}” actualizado.')

        if action == 'delete_addon':
            addon = get_object_or_404(PortfolioAddon, pk=request.POST.get('addon_id'))
            title = addon.title
            if addon.image:
                addon.image.delete(save=False)
            addon.delete()
            return _portfolio_manage_respond(request, True, f'Adicional “{title}” eliminado.', reload=True, level='warning')

        # save_content (default)
        error = ''
        settings_obj.portfolio_title = (
            (request.POST.get('portfolio_title') or '').strip() or 'Portafolio MixLab Eventos'
        )[:200]
        settings_obj.portfolio_hero_kicker = (request.POST.get('portfolio_hero_kicker') or '').strip()[:120]
        settings_obj.portfolio_hero_title = (request.POST.get('portfolio_hero_title') or '').strip()[:220]
        settings_obj.portfolio_hero_subtitle = (request.POST.get('portfolio_hero_subtitle') or '').strip()
        settings_obj.portfolio_about_title = (request.POST.get('portfolio_about_title') or '').strip()[:200]
        settings_obj.portfolio_about_text = (request.POST.get('portfolio_about_text') or '').strip()
        settings_obj.portfolio_cta_label = (
            (request.POST.get('portfolio_cta_label') or '').strip() or 'Ver paquetes'
        )[:80]
        settings_obj.portfolio_cta_message = (request.POST.get('portfolio_cta_message') or '').strip()

        update_fields = [
            'portfolio_title',
            'portfolio_hero_kicker',
            'portfolio_hero_title',
            'portfolio_hero_subtitle',
            'portfolio_about_title',
            'portfolio_about_text',
            'portfolio_cta_label',
            'portfolio_cta_message',
            'portfolio_updated_at',
            'updated_at',
        ]
        settings_obj.portfolio_updated_at = timezone.now()

        for field_name, file_key in (
            ('portfolio_hero_image', 'portfolio_hero_image'),
            ('portfolio_about_image', 'portfolio_about_image'),
            ('portfolio_cover', 'portfolio_cover'),
        ):
            f = request.FILES.get(file_key)
            if not f:
                continue
            err = _portfolio_valid_image(f)
            if err:
                error = err
                break
            current = getattr(settings_obj, field_name)
            if current:
                current.delete(save=False)
            setattr(settings_obj, field_name, f)
            update_fields.append(field_name)

        video = request.FILES.get('portfolio_hero_video')
        if not error and video:
            vname = (video.name or '').lower()
            if not vname.endswith(('.mp4', '.webm', '.mov')):
                error = 'El video hero debe ser MP4, WEBM o MOV.'
            elif video.size and video.size > 40 * 1024 * 1024:
                error = 'El video hero no puede superar 40 MB.'
            else:
                if settings_obj.portfolio_hero_video:
                    settings_obj.portfolio_hero_video.delete(save=False)
                settings_obj.portfolio_hero_video = video
                update_fields.append('portfolio_hero_video')

        pdf = request.FILES.get('portfolio_pdf')
        if not error and pdf:
            name = (pdf.name or '').lower()
            content_type = (getattr(pdf, 'content_type', '') or '').lower()
            if not name.endswith('.pdf') and 'pdf' not in content_type:
                error = 'Solo se permiten archivos PDF.'
            elif pdf.size and pdf.size > 40 * 1024 * 1024:
                error = 'El PDF no puede superar 40 MB.'
            else:
                if settings_obj.portfolio_pdf:
                    settings_obj.portfolio_pdf.delete(save=False)
                settings_obj.portfolio_pdf = pdf
                update_fields.extend(['portfolio_pdf', 'portfolio_updated_at'])

        if error:
            return _portfolio_manage_respond(request, False, error)
        settings_obj.save(update_fields=list(dict.fromkeys(update_fields)))
        return _portfolio_manage_respond(request, True, 'Contenido del portafolio guardado.')

    public_url = ''
    try:
        public_url = request.build_absolute_uri(reverse('store:portfolio_public'))
    except Exception:
        public_url = '/portafolio/'

    return render(request, 'store/portfolio_manage.html', {
        'settings_obj': settings_obj,
        'public_url': public_url,
        'has_pdf': bool(settings_obj.portfolio_pdf),
        'has_cover': bool(settings_obj.portfolio_cover),
        'packages': PortfolioPackage.objects.select_related('machine').all(),
        'machine_options': _granizado_machine_options(),
        'gallery': PortfolioGalleryImage.objects.all().order_by('-event_date', '-created_at', 'id'),
        'addons': PortfolioAddon.objects.all(),
    })


def portfolio_event_flavors(request):
    """Atajo público a la sección de sabores del portafolio de eventos."""
    return redirect(reverse('store:portfolio_public') + '#sabores')


def portfolio_public(request):
    """Landing pública de portafolio de eventos (sin PDF)."""
    settings_obj = SiteSettings.load()
    share_url = request.build_absolute_uri(reverse('store:portfolio_public'))
    title = (settings_obj.portfolio_title or 'Portafolio MixLab Eventos').strip()

    og_image_url = ''
    for img_field in (
        settings_obj.portfolio_cover,
        settings_obj.portfolio_hero_image,
        settings_obj.portfolio_about_image,
    ):
        if img_field:
            try:
                og_image_url = request.build_absolute_uri(img_field.url)
            except Exception:
                og_image_url = img_field.url
            break

    cta_message = (settings_obj.portfolio_cta_message or '').strip() or (
        'Hola MixLab, quiero cotizar un servicio para mi evento.'
    )
    wa_cta = _wa_me_url(settings_obj.whatsapp_number or '', cta_message)

    from urllib.parse import quote
    wa_share = 'https://wa.me/?text=' + quote(f'Revisa el portafolio MixLab Eventos:\n{share_url}')

    packages = PortfolioPackage.objects.filter(is_active=True).select_related('machine')
    gallery = PortfolioGalleryImage.objects.filter(is_active=True).order_by(
        '-event_date', '-created_at', 'id'
    )
    addons = PortfolioAddon.objects.filter(is_active=True)
    event_flavor_rows = _portfolio_event_flavor_rows()

    from django.templatetags.static import static as static_url
    hero_video_static = ''
    if not settings_obj.portfolio_hero_video:
        try:
            hero_video_static = static_url('img/portfolio-hero.mp4')
        except Exception:
            hero_video_static = ''

    return render(request, 'store/portfolio_public.html', {
        'settings_obj': settings_obj,
        'packages': packages,
        'gallery': gallery,
        'addons': addons,
        'event_flavor_rows': event_flavor_rows,
        'event_flavors': [
            item for row in event_flavor_rows for item in row['products']
        ],
        'share_url': share_url,
        'og_image_url': og_image_url,
        'wa_cta': wa_cta,
        'wa_share': wa_share,
        'title': title,
        'cta_label': (settings_obj.portfolio_cta_label or 'Ver paquetes').strip(),
        'hero_video_static': hero_video_static,
    })


def _advisor_flavor_products():
    return (
        Product.objects.filter(available=True, category__name__icontains='granizado')
        .select_related('category')
        .order_by('category__name', 'name')
    )


def _advisor_flavor_groups():
    groups = []
    current = None
    bucket = None
    for product in _advisor_flavor_products():
        name = product.category.name
        if name != current:
            bucket = {'name': name, 'products': []}
            groups.append(bucket)
            current = name
        bucket['products'].append(product)
    return groups


ADVISOR_CITY_GROUPS = (
    ('Barranquilla y alrededores', (
        'Barranquilla', 'Soledad', 'Malambo', 'Galapa', 'Puerto Colombia',
        'Sabanagrande', 'Santo Tomás', 'Palmar de Varela', 'Baranoa',
        'Juan de Acosta', 'Tubará', 'Piojó',
    )),
    ('Cartagena y alrededores', (
        'Cartagena', 'Turbaco', 'Arjona', 'Turbaná', 'Santa Rosa',
        'Clemencia', 'Santa Catalina', 'Villanueva', 'San Estanislao',
        'Pasacaballos', 'Bocachica', 'Barú',
    )),
)
ADVISOR_CITIES = {city for _group, cities in ADVISOR_CITY_GROUPS for city in cities}

ADVISOR_INVITE_MESSAGE = (
    'Hola, tienes 12 horas para dejar listo tu evento. '
    'Elige el paquete, los adicionales y los sabores. '
    'Al enviar, tu asesor recibe la selección.'
)


@staff_member_required
def advisor_invite_list(request):
    """El asesor arma el enlace. Cierra solo a las 12 horas."""
    packages = PortfolioPackage.objects.filter(is_active=True)
    addons = PortfolioAddon.objects.filter(is_active=True)
    error = ''
    if request.method == 'POST':
        try:
            flavor_limit = int(request.POST.get('flavor_limit') or 3)
        except (TypeError, ValueError):
            flavor_limit = 3
        flavor_limit = min(max(flavor_limit, 1), 8)
        package = None
        raw_package = (request.POST.get('package') or '').strip()
        if raw_package:
            package = packages.filter(pk=raw_package).first()
        import secrets
        invite = AdvisorClientInvite.objects.create(
            token=secrets.token_urlsafe(18),
            created_by=request.user,
            label='',
            advisor_message=ADVISOR_INVITE_MESSAGE,
            expires_at=timezone.now() + timedelta(hours=12),
            flavor_limit=flavor_limit,
            package=package,
        )
        addon_ids = request.POST.getlist('addons')
        if addon_ids:
            invite.advisor_addons.set(addons.filter(pk__in=addon_ids))
        messages.success(request, 'Enlace listo. Compártelo con el cliente antes de que venza.')
        return redirect('store:advisor_invite_list')

    invites = list(
        AdvisorClientInvite.objects
        .select_related('package', 'chosen_package', 'created_by')
        .prefetch_related('advisor_addons', 'chosen_addons', 'chosen_flavors')
        .order_by('-created_at')[:40]
    )
    for invite in invites:
        invite.public_url = request.build_absolute_uri(
            reverse('store:advisor_client_form', kwargs={'token': invite.token})
        )
    return render(request, 'store/advisor_invites.html', {
        'packages': packages,
        'addons': addons,
        'invites': invites,
        'error': error,
    })


def advisor_client_form(request, token):
    """Página pública, con el mismo tono del portafolio, para que el cliente complete lo que falta."""
    from datetime import datetime as _dt

    invite = get_object_or_404(
        AdvisorClientInvite.objects.select_related('package', 'chosen_package').prefetch_related(
            'advisor_addons', 'chosen_addons', 'chosen_flavors',
        ),
        token=token,
    )
    settings_obj = SiteSettings.load()
    packages = list(PortfolioPackage.objects.filter(is_active=True))
    addons = list(PortfolioAddon.objects.filter(is_active=True))
    flavor_groups = _advisor_flavor_groups()
    error = ''

    if request.method == 'POST' and invite.is_open:
        name = (request.POST.get('client_name') or '').strip()[:200]
        phone = (request.POST.get('client_phone') or '').strip()[:40]
        email = (request.POST.get('client_email') or '').strip()
        city = (request.POST.get('city') or '').strip()[:120]
        address = (request.POST.get('address') or '').strip()[:200]
        note = (request.POST.get('client_note') or '').strip()
        raw_date = (request.POST.get('event_date') or '').strip()
        event_date = None
        if raw_date:
            try:
                event_date = _dt.strptime(raw_date, '%Y-%m-%d').date()
            except ValueError:
                error = 'La fecha del evento no es válida.'
        if not name or not phone or not address:
            error = error or 'Escribe tu nombre, teléfono y dirección.'
        elif city not in ADVISOR_CITIES:
            error = error or 'Elige la ciudad: Barranquilla y alrededores, o Cartagena y alrededores.'

        chosen_package = invite.package
        if chosen_package is None and not error:
            raw_pkg = (request.POST.get('package') or '').strip()
            chosen_package = next((pkg for pkg in packages if str(pkg.id) == raw_pkg), None)
            if chosen_package is None:
                error = 'Elige un paquete.'

        chosen_addon_ids = []
        if not invite.advisor_addons.all() and not error:
            chosen_addon_ids = [
                addon.id for addon in addons if str(addon.id) in request.POST.getlist('addons')
            ]

        flavor_ids = []
        if not error:
            allowed = {product.id for group in flavor_groups for product in group['products']}
            for raw in request.POST.getlist('flavors'):
                try:
                    flavor_id = int(raw)
                except (TypeError, ValueError):
                    continue
                if flavor_id in allowed and flavor_id not in flavor_ids:
                    flavor_ids.append(flavor_id)
            if not flavor_ids:
                error = 'Elige al menos un sabor.'
            elif len(flavor_ids) > invite.flavor_limit:
                error = f'Puedes elegir hasta {invite.flavor_limit} sabores.'

        if not error and invite.is_open:
            invite.client_name = name
            invite.client_phone = phone
            invite.client_email = email
            invite.address = address
            invite.city = city
            invite.client_note = note
            invite.event_date = event_date
            invite.chosen_package = chosen_package if invite.package_id is None else None
            invite.submitted_at = timezone.now()
            invite.save()
            if not list(invite.advisor_addons.all()):
                invite.chosen_addons.set(chosen_addon_ids)
            invite.chosen_flavors.set(flavor_ids)
            invite = get_object_or_404(
                AdvisorClientInvite.objects.select_related('package', 'chosen_package').prefetch_related(
                    'advisor_addons', 'chosen_addons', 'chosen_flavors',
                ),
                pk=invite.pk,
            )

    locked_package = invite.package
    locked_addons = list(invite.advisor_addons.all())
    return render(request, 'store/advisor_client.html', {
        'invite': invite,
        'settings_obj': settings_obj,
        'packages': packages,
        'addons': addons,
        'flavor_groups': flavor_groups,
        'locked_package': locked_package,
        'locked_addons': locked_addons,
        'ask_package': locked_package is None and invite.submitted_at is None,
        'ask_addons': not locked_addons and invite.submitted_at is None,
        'error': error,
        'expires_iso': invite.expires_at.isoformat(),
        'city_groups': ADVISOR_CITY_GROUPS,
    })


@staff_member_required
def prep_manage(request):
    """Staff: editar página de preparación del evento + etapas."""
    settings_obj = SiteSettings.load()

    if request.method == 'POST':
        action = (request.POST.get('action') or 'save_content').strip()

        if action == 'remove_prep_hero':
            if settings_obj.prep_hero_image:
                settings_obj.prep_hero_image.delete(save=False)
                settings_obj.prep_hero_image = None
                settings_obj.save(update_fields=['prep_hero_image', 'updated_at'])
                messages.success(request, 'Imagen hero de preparación eliminada.')
            return redirect('store:prep_manage')

        if action == 'remove_prep_hero_video':
            if settings_obj.prep_hero_video:
                settings_obj.prep_hero_video.delete(save=False)
                settings_obj.prep_hero_video = None
                settings_obj.save(update_fields=['prep_hero_video', 'updated_at'])
                messages.success(request, 'Video hero de preparación eliminado.')
            return redirect('store:prep_manage')

        if action == 'remove_prep_watch_video':
            if settings_obj.prep_watch_video:
                settings_obj.prep_watch_video.delete(save=False)
                settings_obj.prep_watch_video = None
                settings_obj.save(update_fields=['prep_watch_video', 'updated_at'])
                messages.success(request, 'Video “Ver preparación” eliminado.')
            return redirect('store:prep_manage')

        if action == 'remove_prep_product':
            if settings_obj.prep_product_image:
                settings_obj.prep_product_image.delete(save=False)
                settings_obj.prep_product_image = None
                settings_obj.save(update_fields=['prep_product_image', 'updated_at'])
                messages.success(request, 'Imagen de presentación eliminada.')
            return redirect('store:prep_manage')

        if action == 'add_stage':
            title = (request.POST.get('stage_title') or '').strip()
            if not title:
                messages.error(request, 'El título de la etapa es obligatorio.')
                return redirect('store:prep_manage')
            img = request.FILES.get('stage_image')
            err = _portfolio_valid_image(img)
            if err:
                messages.error(request, err)
                return redirect('store:prep_manage')
            try:
                sort_order = max(0, int(request.POST.get('stage_sort_order') or 0))
            except (TypeError, ValueError):
                sort_order = 0
            stage = PrepStage(
                title=title[:160],
                description=(request.POST.get('stage_description') or '').strip(),
                sort_order=sort_order,
                is_active=bool(request.POST.get('stage_is_active')),
            )
            if img:
                stage.image = img
            stage.save()
            messages.success(request, f'Etapa “{stage.title}” creada.')
            return redirect('store:prep_manage')

        if action == 'update_stage':
            stage = get_object_or_404(PrepStage, pk=request.POST.get('stage_id'))
            title = (request.POST.get('stage_title') or '').strip()
            if not title:
                messages.error(request, 'El título de la etapa es obligatorio.')
                return redirect('store:prep_manage')
            img = request.FILES.get('stage_image')
            err = _portfolio_valid_image(img)
            if err:
                messages.error(request, err)
                return redirect('store:prep_manage')
            try:
                sort_order = max(0, int(request.POST.get('stage_sort_order') or 0))
            except (TypeError, ValueError):
                sort_order = stage.sort_order
            stage.title = title[:160]
            stage.description = (request.POST.get('stage_description') or '').strip()
            stage.sort_order = sort_order
            stage.is_active = bool(request.POST.get('stage_is_active'))
            if img:
                if stage.image:
                    stage.image.delete(save=False)
                stage.image = img
            stage.save()
            messages.success(request, f'Etapa “{stage.title}” actualizada.')
            return redirect('store:prep_manage')

        if action == 'delete_stage':
            stage = get_object_or_404(PrepStage, pk=request.POST.get('stage_id'))
            title = stage.title
            if stage.image:
                stage.image.delete(save=False)
            stage.delete()
            messages.warning(request, f'Etapa “{title}” eliminada.')
            return redirect('store:prep_manage')

        error = ''
        settings_obj.prep_title = (
            (request.POST.get('prep_title') or '').strip() or 'Preparación del evento'
        )[:200]
        settings_obj.prep_hero_kicker = (request.POST.get('prep_hero_kicker') or '').strip()[:120]
        settings_obj.prep_hero_title = (request.POST.get('prep_hero_title') or '').strip()[:220]
        settings_obj.prep_hero_subtitle = (request.POST.get('prep_hero_subtitle') or '').strip()
        settings_obj.prep_product_title = (request.POST.get('prep_product_title') or '').strip()[:200]
        settings_obj.prep_product_text = (request.POST.get('prep_product_text') or '').strip()
        update_fields = [
            'prep_title', 'prep_hero_kicker', 'prep_hero_title', 'prep_hero_subtitle',
            'prep_product_title', 'prep_product_text', 'updated_at',
        ]
        for field_name, file_key in (
            ('prep_hero_image', 'prep_hero_image'),
            ('prep_product_image', 'prep_product_image'),
        ):
            f = request.FILES.get(file_key)
            if not f:
                continue
            err = _portfolio_valid_image(f)
            if err:
                error = err
                break
            current = getattr(settings_obj, field_name)
            if current:
                current.delete(save=False)
            setattr(settings_obj, field_name, f)
            update_fields.append(field_name)

        video = request.FILES.get('prep_hero_video')
        if not error and video:
            vname = (video.name or '').lower()
            if not vname.endswith(('.mp4', '.webm', '.mov')):
                error = 'El video hero debe ser MP4, WEBM o MOV.'
            elif video.size and video.size > 40 * 1024 * 1024:
                error = 'El video hero no puede superar 40 MB.'
            else:
                if settings_obj.prep_hero_video:
                    settings_obj.prep_hero_video.delete(save=False)
                settings_obj.prep_hero_video = video
                update_fields.append('prep_hero_video')

        watch = request.FILES.get('prep_watch_video')
        if not error and watch:
            wname = (watch.name or '').lower()
            if not wname.endswith(('.mp4', '.webm', '.mov')):
                error = 'El video “Ver preparación” debe ser MP4, WEBM o MOV.'
            elif watch.size and watch.size > 80 * 1024 * 1024:
                error = 'El video “Ver preparación” no puede superar 80 MB.'
            else:
                if settings_obj.prep_watch_video:
                    settings_obj.prep_watch_video.delete(save=False)
                settings_obj.prep_watch_video = watch
                update_fields.append('prep_watch_video')

        if error:
            messages.error(request, error)
        else:
            settings_obj.save(update_fields=list(dict.fromkeys(update_fields)))
            messages.success(request, 'Preparación guardada.')
        return redirect('store:prep_manage')

    public_url = ''
    try:
        public_url = request.build_absolute_uri(reverse('store:prep_public'))
    except Exception:
        public_url = '/preparacion/'

    return render(request, 'store/prep_manage.html', {
        'settings_obj': settings_obj,
        'public_url': public_url,
        'stages': PrepStage.objects.all(),
        'addons': PortfolioAddon.objects.filter(is_active=True),
    })


def prep_public(request):
    """Landing pública: preparación del evento (etapas + producto + adicionales)."""
    settings_obj = SiteSettings.load()
    title = (settings_obj.prep_title or 'Preparación del evento').strip()
    share_url = request.build_absolute_uri(reverse('store:prep_public'))
    og_image_url = ''
    for img_field in (
        settings_obj.prep_hero_image,
        settings_obj.prep_product_image,
        settings_obj.portfolio_cover,
    ):
        if img_field:
            try:
                og_image_url = request.build_absolute_uri(img_field.url)
            except Exception:
                og_image_url = img_field.url
            break

    cta_message = (settings_obj.portfolio_cta_message or '').strip() or (
        'Hola MixLab, quiero conocer la preparación de mi evento.'
    )
    wa_cta = _wa_me_url(settings_obj.whatsapp_number or '', cta_message)

    from django.templatetags.static import static as static_url
    hero_video_static = ''
    if not settings_obj.prep_hero_video:
        try:
            hero_video_static = static_url('img/portfolio-hero.mp4')
        except Exception:
            hero_video_static = ''

    watch_video_url = ''
    if settings_obj.prep_watch_video:
        watch_video_url = settings_obj.prep_watch_video.url
    elif settings_obj.prep_hero_video:
        watch_video_url = settings_obj.prep_hero_video.url
    elif hero_video_static:
        watch_video_url = hero_video_static

    return render(request, 'store/prep_public.html', {
        'settings_obj': settings_obj,
        'stages': PrepStage.objects.filter(is_active=True),
        'addons': PortfolioAddon.objects.filter(is_active=True),
        'share_url': share_url,
        'og_image_url': og_image_url,
        'wa_cta': wa_cta,
        'title': title,
        'hero_video_static': hero_video_static,
        'watch_video_url': watch_video_url,
    })


def _drinzz_contract_additional_paragraphs(contract: DrinzzContractConfig):
    raw = (contract.additional_clauses or '').strip()
    if not raw:
        return []
    parts = []
    for block in raw.replace('\r\n', '\n').split('\n'):
        line = block.strip()
        if line:
            parts.append(line)
    return parts


def _build_drinzz_contract_pdf_bytes(contract=None):
    """Genera PDF del contrato marco Drinzz."""
    try:
        from django.template.loader import get_template
        from xhtml2pdf import pisa
        from io import BytesIO
    except ImportError:
        return None, 'xhtml2pdf no está instalado'

    contract = contract or DrinzzContractConfig.load()
    site = SiteSettings.load()
    # Completar datos legales vacíos desde SiteSettings
    if not (contract.operator_legal_name or '').strip():
        contract.operator_legal_name = site.company_legal_name
    if not (contract.operator_nit or '').strip():
        contract.operator_nit = site.company_nit
    if not (contract.operator_address or '').strip():
        contract.operator_address = site.company_address
    if not (contract.operator_rep_name or '').strip():
        contract.operator_rep_name = site.company_rep_name
    if not (contract.operator_city or '').strip():
        contract.operator_city = site.address_city or site.jurisdiction_city

    template = get_template('store/drinzz_contract_pdf.html')
    html = template.render({
        'contract': contract,
        'settings': site,
        'additional_paragraphs': _drinzz_contract_additional_paragraphs(contract),
        'today': timezone.now(),
        'for_pdf_engine': True,
    })
    result = BytesIO()
    pdf = pisa.pisaDocument(
        BytesIO(html.encode('utf-8')),
        result,
        encoding='utf-8',
        link_callback=_pdf_link_callback,
    )
    if pdf.err:
        return None, 'Error al generar el PDF del contrato Drinzz'
    return result.getvalue(), None


@staff_member_required
def drinzz_contract_edit(request):
    """Admin: editar términos del contrato marco Drinzz."""
    contract = DrinzzContractConfig.load()
    if request.method == 'POST':
        form = DrinzzContractConfigForm(request.POST, instance=contract)
        if form.is_valid():
            form.save()
            messages.success(request, 'Contrato Drinzz actualizado.')
            return redirect('store:drinzz_contract_edit')
    else:
        form = DrinzzContractConfigForm(instance=contract)
    return render(request, 'store/inventory/drinzz_contract_form.html', {
        'form': form,
        'contract': contract,
    })


def drinzz_contract_pdf(request):
    """PDF público del contrato marco Drinzz (si está publicado) o staff siempre."""
    contract = DrinzzContractConfig.load()
    if not contract.is_published and not (request.user.is_authenticated and request.user.is_staff):
        return HttpResponse('El contrato no está publicado.', status=404, content_type='text/plain; charset=utf-8')

    pdf_bytes, err = _build_drinzz_contract_pdf_bytes(contract)
    if not pdf_bytes:
        return HttpResponse(err or 'No se pudo generar el PDF', status=500, content_type='text/plain; charset=utf-8')

    filename = f"contrato-drinzz-{slugify(contract.version_label) or 'v1'}.pdf"
    as_download = str(request.GET.get('download') or '') in ('1', 'true', 'yes')
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    disposition = 'attachment' if as_download else 'inline'
    response['Content-Disposition'] = f'{disposition}; filename="{filename}"'
    response['Content-Length'] = str(len(pdf_bytes))
    return response
