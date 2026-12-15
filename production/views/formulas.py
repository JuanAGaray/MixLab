from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render

from production.forms import FormulaForm, FormulaIngredientFormSet
from production.models import Formula
from production.permissions import production_admin_required, production_operator_required
from production.services.formulas import estimate_draft_cost, publish_formula, scale_ingredients


@production_operator_required
def formula_list(request):
    qs = Formula.objects.select_related('base_uom', 'output_product').all()
    status = request.GET.get('status')
    if status:
        qs = qs.filter(status=status)
    return render(request, 'production/formula_list.html', {
        'formulas': qs,
        'status': status or '',
    })


@production_admin_required
def formula_create(request):
    form = FormulaForm(request.POST or None)
    formset = FormulaIngredientFormSet(request.POST or None)
    if request.method == 'POST' and form.is_valid() and formset.is_valid():
        formula = form.save(commit=False)
        formula.created_by = request.user
        formula.save()
        formset.instance = formula
        formset.save()
        formula.estimated_cost = estimate_draft_cost(formula)
        formula.save(update_fields=['estimated_cost'])
        messages.success(request, 'Formulación creada (borrador).')
        return redirect('production:formula_detail', pk=formula.pk)
    return render(request, 'production/formula_form.html', {
        'form': form, 'formset': formset, 'title': 'Nueva formulación',
    })


@production_admin_required
def formula_edit(request, pk):
    formula = get_object_or_404(Formula, pk=pk)
    form = FormulaForm(request.POST or None, instance=formula)
    formset = FormulaIngredientFormSet(request.POST or None, instance=formula)
    if request.method == 'POST' and form.is_valid() and formset.is_valid():
        form.save()
        formset.save()
        formula.estimated_cost = estimate_draft_cost(formula)
        formula.save(update_fields=['estimated_cost', 'updated_at'])
        messages.success(request, 'Formulación actualizada (no altera versiones publicadas).')
        return redirect('production:formula_detail', pk=formula.pk)
    return render(request, 'production/formula_form.html', {
        'form': form, 'formset': formset, 'title': f'Editar {formula.code}', 'formula': formula,
    })


@production_operator_required
def formula_detail(request, pk):
    formula = get_object_or_404(
        Formula.objects.select_related('base_uom', 'output_product'), pk=pk
    )
    draft = formula.draft_ingredients.select_related('raw_material', 'component_product', 'uom')
    versions = formula.versions.prefetch_related('ingredients')[:10]
    return render(request, 'production/formula_detail.html', {
        'formula': formula, 'draft': draft, 'versions': versions,
    })


@production_admin_required
def formula_publish(request, pk):
    formula = get_object_or_404(Formula, pk=pk)
    if request.method != 'POST':
        return redirect('production:formula_detail', pk=pk)
    try:
        ver = publish_formula(formula, user=request.user)
        messages.success(request, f'Publicada versión v{ver.version}.')
    except ValidationError as e:
        messages.error(request, str(e))
    return redirect('production:formula_detail', pk=pk)


@production_operator_required
def formula_scale_preview(request, pk):
    formula = get_object_or_404(Formula, pk=pk)
    version = formula.current_version
    if not version:
        messages.error(request, 'No hay versión publicada.')
        return redirect('production:formula_detail', pk=pk)
    qty = request.GET.get('qty') or str(version.base_qty)
    try:
        target = Decimal(qty)
    except InvalidOperation:
        target = version.base_qty
    rows = scale_ingredients(version, target)
    return render(request, 'production/formula_scale.html', {
        'formula': formula, 'version': version, 'qty': target, 'rows': rows,
        'all_enough': all(r['enough'] for r in rows),
        'total_cost': sum((r['line_cost'] for r in rows), Decimal('0')),
    })
