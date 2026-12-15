from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render

from production.forms import PrepFinishForm, PrepStartForm
from production.models import Formula, FormulaVersion, ProductionOrder
from production.permissions import (
    production_admin_required,
    production_operator_required,
    user_is_production_admin,
)
from production.services.formulas import scale_ingredients
from production.services.orders import cancel_order, create_order, finish_order, start_and_consume


@production_operator_required
def prep_home(request):
    formulas = Formula.objects.filter(status=Formula.STATUS_ACTIVE).select_related('base_uom')
    open_orders = ProductionOrder.objects.filter(
        status__in=[ProductionOrder.STATUS_PENDING, ProductionOrder.STATUS_IN_PROGRESS]
    ).select_related('formula_version__formula')[:20]
    return render(request, 'production/prep_home.html', {
        'formulas': formulas,
        'open_orders': open_orders,
        'is_admin': user_is_production_admin(request.user),
    })


@production_operator_required
def prep_wizard(request, formula_id):
    formula = get_object_or_404(Formula, pk=formula_id, status=Formula.STATUS_ACTIVE)
    version = formula.current_version
    if not version:
        messages.error(request, 'La fórmula no tiene versión publicada.')
        return redirect('production:prep_home')

    form = PrepStartForm(request.POST or None, initial={
        'version_id': version.pk,
        'planned_qty': version.base_qty,
    })
    rows = None
    preview_qty = version.base_qty

    if request.method == 'POST':
        action = request.POST.get('action', 'preview')
        if form.is_valid():
            preview_qty = form.cleaned_data['planned_qty']
            rows = scale_ingredients(version, preview_qty)
            if action == 'confirm' and all(r['enough'] for r in rows):
                try:
                    order = create_order(
                        version=version,
                        planned_qty=preview_qty,
                        operator=request.user,
                        observations=form.cleaned_data.get('observations') or '',
                    )
                    order = start_and_consume(order, user=request.user)
                    messages.success(request, f'Orden {order.order_number} en preparación. Insumos descontados.')
                    return redirect('production:prep_finish', pk=order.pk)
                except ValidationError as e:
                    messages.error(request, str(e))
    else:
        rows = scale_ingredients(version, preview_qty)

    return render(request, 'production/prep_wizard.html', {
        'formula': formula,
        'version': version,
        'form': form,
        'rows': rows,
        'all_enough': all(r['enough'] for r in rows) if rows else False,
        'total_cost': sum((r['line_cost'] for r in rows), Decimal('0')) if rows else Decimal('0'),
    })


@production_operator_required
def prep_finish(request, pk):
    order = get_object_or_404(
        ProductionOrder.objects.select_related('formula_version__formula__output_product', 'uom'),
        pk=pk,
    )
    form = PrepFinishForm(request.POST or None, initial={'actual_qty': order.planned_qty})
    if request.method == 'POST' and form.is_valid():
        try:
            batch = finish_order(
                order,
                actual_qty=form.cleaned_data['actual_qty'],
                observations=form.cleaned_data.get('observations') or '',
                user=request.user,
            )
            messages.success(
                request,
                f'Producción finalizada. Lote {batch.code}: +{batch.quantity} a {batch.product.name}.',
            )
            return redirect('production:order_detail', pk=order.pk)
        except ValidationError as e:
            messages.error(request, str(e))
    return render(request, 'production/prep_finish.html', {'order': order, 'form': form})


@production_operator_required
def order_list(request):
    qs = ProductionOrder.objects.select_related(
        'formula_version__formula', 'operator', 'uom'
    )
    status = request.GET.get('status')
    if status:
        qs = qs.filter(status=status)
    return render(request, 'production/order_list.html', {'orders': qs[:100], 'status': status or ''})


@production_operator_required
def order_detail(request, pk):
    order = get_object_or_404(
        ProductionOrder.objects.select_related(
            'formula_version__formula__output_product', 'operator', 'uom'
        ),
        pk=pk,
    )
    consumptions = order.consumptions.select_related('raw_material', 'component_product', 'uom')
    batch = getattr(order, 'batch', None)
    return render(request, 'production/order_detail.html', {
        'order': order, 'consumptions': consumptions, 'batch': batch,
        'is_admin': user_is_production_admin(request.user),
    })


@production_admin_required
def order_cancel(request, pk):
    order = get_object_or_404(ProductionOrder, pk=pk)
    if request.method == 'POST':
        try:
            cancel_order(order, user=request.user, reason=request.POST.get('reason', ''))
            messages.success(request, 'Orden cancelada.')
        except ValidationError as e:
            messages.error(request, str(e))
    return redirect('production:order_detail', pk=pk)
