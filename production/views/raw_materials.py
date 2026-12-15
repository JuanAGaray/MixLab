from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render

from production.forms import AdjustmentForm, PurchaseEntryForm, PurchaseLineFormSet, RawMaterialForm, SupplierForm
from production.models import InventoryMovement, PurchaseEntry, RawMaterial, Supplier
from production.permissions import production_admin_required, production_operator_required
from production.services.stock import apply_movement, purchase_receive


@production_operator_required
def material_list(request):
    qs = RawMaterial.objects.select_related('consume_uom', 'purchase_uom').all()
    cat = request.GET.get('category')
    if cat:
        qs = qs.filter(category=cat)
    q = request.GET.get('q')
    if q:
        qs = qs.filter(Q(name__icontains=q) | Q(code__icontains=q))
    return render(request, 'production/raw_list.html', {
        'materials': qs,
        'categories': RawMaterial.CATEGORY_CHOICES,
        'q': q or '',
        'category': cat or '',
    })


@production_admin_required
def material_create(request):
    form = RawMaterialForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Insumo creado.')
        return redirect('production:material_list')
    return render(request, 'production/raw_form.html', {'form': form, 'title': 'Nuevo insumo'})


@production_admin_required
def material_edit(request, pk):
    obj = get_object_or_404(RawMaterial, pk=pk)
    form = RawMaterialForm(request.POST or None, instance=obj)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Insumo actualizado.')
        return redirect('production:material_list')
    return render(request, 'production/raw_form.html', {'form': form, 'title': f'Editar {obj.code}'})


@production_operator_required
def material_detail(request, pk):
    obj = get_object_or_404(RawMaterial.objects.select_related('consume_uom'), pk=pk)
    movements = obj.movements.select_related('uom', 'created_by')[:50]
    lots = obj.lots.filter(is_active=True).order_by('expires_at')
    return render(request, 'production/raw_detail.html', {
        'material': obj, 'movements': movements, 'lots': lots,
    })


@production_admin_required
def supplier_list(request):
    return render(request, 'production/supplier_list.html', {
        'suppliers': Supplier.objects.all(),
    })


@production_admin_required
def supplier_create(request):
    form = SupplierForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, 'Proveedor creado.')
        return redirect('production:supplier_list')
    return render(request, 'production/supplier_form.html', {'form': form, 'title': 'Nuevo proveedor'})


@production_admin_required
def purchase_create(request):
    form = PurchaseEntryForm(request.POST or None)
    formset = PurchaseLineFormSet(request.POST or None)
    if request.method == 'POST' and form.is_valid() and formset.is_valid():
        try:
            with transaction.atomic():
                entry = form.save(commit=False)
                entry.created_by = request.user
                entry.save()
                formset.instance = entry
                formset.save()
                purchase_receive(entry, user=request.user)
            messages.success(request, f'Compra registrada y stock actualizado (#{entry.pk}).')
            return redirect('production:material_list')
        except ValidationError as e:
            messages.error(request, str(e))
    return render(request, 'production/purchase_form.html', {
        'form': form, 'formset': formset, 'title': 'Entrada por compra',
    })


@production_admin_required
def adjustment_create(request):
    form = AdjustmentForm(request.POST or None)
    if request.method == 'POST' and form.is_valid():
        try:
            direction = form.cleaned_data['direction']
            mtype = (
                InventoryMovement.TYPE_ADJUSTMENT_IN
                if direction == 'in'
                else InventoryMovement.TYPE_ADJUSTMENT_OUT
            )
            apply_movement(
                material=form.cleaned_data['material'],
                movement_type=mtype,
                quantity=form.cleaned_data['quantity'],
                uom=form.cleaned_data['uom'],
                unit_cost=form.cleaned_data.get('unit_cost'),
                user=request.user,
                reference_type='adjustment',
                notes=form.cleaned_data.get('notes') or '',
            )
            messages.success(request, 'Ajuste registrado.')
            return redirect('production:material_list')
        except ValidationError as e:
            messages.error(request, str(e))
    return render(request, 'production/adjustment_form.html', {'form': form, 'title': 'Ajuste de inventario'})


@production_operator_required
def movement_list(request):
    qs = InventoryMovement.objects.select_related('material', 'uom', 'created_by')[:200]
    return render(request, 'production/movement_list.html', {'movements': qs})
