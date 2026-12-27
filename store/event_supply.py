"""Paquetes de evento y disponibilidad de máquinas para n8n."""

import unicodedata
from datetime import datetime

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods

from django.db.models import Q

from store.inbox_views import _api_key_ok
from store.models import ComboBooking, MachineCityStock, RentalCombo

BUSY_BOOKING_STATUSES = ('agendado', 'confirmado')
DEPARTMENTS = (
    ('bolivar', 'Bolívar'),
    ('atlantico', 'Atlántico'),
)
DEPARTMENT_LABELS = dict(DEPARTMENTS)


def place_key(value):
    text = ' '.join((value or '').strip().split()).casefold()
    normalized = unicodedata.normalize('NFD', text)
    return ''.join(char for char in normalized if unicodedata.category(char) != 'Mn')


def _package_payload(combo, request):
    image = ''
    if combo.image:
        image = request.build_absolute_uri(combo.image.url)
    return {
        'id': combo.id,
        'nombre': combo.name,
        'slug': combo.slug,
        'descripcion': (combo.description or '').strip(),
        'precio': str(combo.selling_price),
        'moneda': 'COP',
        'periodo': combo.get_period_type_display(),
        'incluye': [
            {'nombre': item.display_name, 'cantidad': item.quantity}
            for item in combo.items.all()
        ],
        'imagen': image,
    }


def _ensure_departments():
    rows = []
    for key, label in DEPARTMENTS:
        row, _created = MachineCityStock.objects.get_or_create(
            department_key=key,
            defaults={'department': label, 'quantity': 0},
        )
        if row.department != label:
            row.department = label
            row.save(update_fields=['department', 'updated_at'])
        rows.append(row)
    return rows


def machine_availability(department, event_date, needed=1):
    from store.views import _combo_booking_departamento

    key = place_key(department)
    label = DEPARTMENT_LABELS.get(key, '')
    stock = MachineCityStock.objects.filter(department_key=key).first() if label else None
    total = int(stock.quantity or 0) if stock else 0
    used = 0
    if label:
        bookings = (
            ComboBooking.objects
            .filter(status__in=BUSY_BOOKING_STATUSES)
            .filter(event_date__lte=event_date)
            .filter(
                Q(event_end_date__isnull=True, event_date=event_date)
                | Q(event_end_date__gte=event_date)
            )
            .select_related('quotation')
            .prefetch_related('machines')
        )
        for booking in bookings:
            if place_key(_combo_booking_departamento(booking)) != key:
                continue
            assigned = sum(int(machine.quantity or 0) for machine in booking.machines.all())
            used += assigned or 1
    free = max(0, total - used)
    if not label:
        message = 'Solo trabajamos en Bolívar y Atlántico.'
        available = False
    elif free >= needed:
        message = 'Hay máquina disponible.'
        available = True
    else:
        message = 'No hay suficientes máquinas libres en ese departamento para esa fecha.'
        available = False
    return {
        'ok': True,
        'disponible': available,
        'departamento': label or ' '.join((department or '').split()),
        'fecha': event_date.isoformat(),
        'maquinas': total,
        'ocupadas': used,
        'libres': free,
        'solicitadas': needed,
        'mensaje': message,
    }


@csrf_exempt
@require_GET
def n8n_event_packages(request):
    """Lista los combos de evento que están disponibles."""
    if not _api_key_ok(request):
        return JsonResponse({'ok': False}, status=403)
    combos = (
        RentalCombo.objects
        .filter(available=True, for_events=True)
        .prefetch_related('items__product', 'items__category', 'items__rental_price')
        .order_by('name', 'id')
    )
    return JsonResponse({
        'ok': True,
        'paquetes': [_package_payload(combo, request) for combo in combos],
    })


@csrf_exempt
@require_GET
def n8n_machine_availability(request):
    """Disponibilidad de máquinas para una fecha y un departamento."""
    if not _api_key_ok(request):
        return JsonResponse({'ok': False}, status=403)
    raw_date = (request.GET.get('fecha') or '').strip()
    department = (request.GET.get('departamento') or '').strip()
    try:
        event_date = datetime.strptime(raw_date, '%Y-%m-%d').date()
    except ValueError:
        return JsonResponse({'ok': False, 'error': 'La fecha debe ir como AAAA-MM-DD.'}, status=400)
    if not place_key(department):
        return JsonResponse({'ok': False, 'error': 'Falta el departamento.'}, status=400)
    if place_key(department) not in DEPARTMENT_LABELS:
        return JsonResponse({
            'ok': False,
            'disponible': False,
            'error': 'Solo trabajamos en Bolívar y Atlántico.',
        }, status=400)
    try:
        needed = int(request.GET.get('cantidad') or 1)
    except (TypeError, ValueError):
        needed = 1
    needed = min(max(needed, 1), 50)
    return JsonResponse(machine_availability(department, event_date, needed))


@staff_member_required
@require_http_methods(['GET', 'POST'])
def machine_city_stock(request):
    """Carga el inventario de máquinas de Bolívar y Atlántico."""
    if request.method == 'POST':
        key = place_key(request.POST.get('department'))
        if key not in DEPARTMENT_LABELS:
            messages.error(request, 'Solo se cargan máquinas en Bolívar y Atlántico.')
            return redirect('store:machine_city_stock')
        try:
            quantity = int(request.POST.get('quantity') or 0)
        except (TypeError, ValueError):
            quantity = -1
        if quantity < 0 or quantity > 999:
            messages.error(request, 'La cantidad debe estar entre 0 y 999.')
            return redirect('store:machine_city_stock')
        notes = (request.POST.get('notes') or '').strip()[:255]
        row, _created = MachineCityStock.objects.get_or_create(
            department_key=key,
            defaults={'department': DEPARTMENT_LABELS[key], 'quantity': 0},
        )
        row.department = DEPARTMENT_LABELS[key]
        row.quantity = quantity
        row.notes = notes
        row.save()
        messages.success(request, f'{row.department}: {row.quantity} máquina{"s" if row.quantity != 1 else ""}.')
        return redirect('store:machine_city_stock')

    return render(request, 'store/inventory/machine_city_stock.html', {
        'rows': _ensure_departments(),
    })
