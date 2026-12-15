"""Publicación de fórmulas, escalado y detección de ciclos."""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from production.models import Formula, FormulaIngredient, FormulaVersion
from production.services.uom import convert

Q6 = Decimal('0.000001')
Q2 = Decimal('0.01')


def estimate_draft_cost(formula: Formula) -> Decimal:
    total = Decimal('0')
    for line in formula.draft_ingredients.select_related('raw_material', 'uom', 'component_product'):
        if line.raw_material_id:
            qty = convert(line.quantity, line.uom, line.raw_material.consume_uom)
            total += qty * line.raw_material.avg_unit_cost
        elif line.component_product_id:
            total += line.quantity * (line.component_product.purchase_cost or Decimal('0'))
    return total.quantize(Q2, rounding=ROUND_HALF_UP)


def scale_ingredients(version: FormulaVersion, target_qty: Decimal) -> list[dict[str, Any]]:
    if version.base_qty <= 0:
        raise ValidationError('Cantidad base inválida.')
    factor = Decimal(target_qty) / version.base_qty
    rows = []
    for line in version.ingredients.select_related(
        'raw_material', 'raw_material__consume_uom', 'component_product', 'uom'
    ):
        scaled = (line.quantity * factor).quantize(Q6, rounding=ROUND_HALF_UP)
        if line.raw_material_id:
            name = line.raw_material.name
            need = convert(scaled, line.uom, line.raw_material.consume_uom)
            available = line.raw_material.qty_on_hand
            enough = available >= need
            unit_cost = line.raw_material.avg_unit_cost
            scaled_consume = need
            consume_uom = line.raw_material.consume_uom
        else:
            name = line.component_product.name
            available = Decimal(str(line.component_product.stock))
            enough = available >= scaled
            unit_cost = line.component_product.purchase_cost or Decimal('0')
            scaled_consume = scaled
            consume_uom = line.uom
        rows.append({
            'ingredient': line,
            'name': name,
            'scaled_qty': scaled,
            'scaled_consume_qty': scaled_consume,
            'uom': line.uom,
            'consume_uom': consume_uom,
            'available': available,
            'enough': enough,
            'unit_cost': unit_cost,
            'line_cost': (scaled_consume * unit_cost).quantize(Q2),
            'raw_material': line.raw_material,
            'component_product': line.component_product,
        })
    return rows


def _component_lines_for_formula(f: Formula):
    ver = f.current_version
    q = Q(formula=f, version__isnull=True, component_product__isnull=False)
    if ver:
        q = q | Q(version=ver, component_product__isnull=False)
    return FormulaIngredient.objects.filter(q)


def assert_no_formula_cycles(formula: Formula, component_product_id: int | None) -> None:
    if not component_product_id:
        return
    visited: set[int] = set()

    def walk(product_id: int):
        if product_id in visited:
            return
        visited.add(product_id)
        for f in Formula.objects.filter(output_product_id=product_id).exclude(
            status=Formula.STATUS_INACTIVE
        ):
            if f.pk == formula.pk:
                raise ValidationError('Ciclo de dependencia detectado entre formulaciones.')
            for ing in _component_lines_for_formula(f):
                if formula.output_product_id and ing.component_product_id == formula.output_product_id:
                    raise ValidationError('Ciclo de dependencia detectado entre formulaciones.')
                walk(ing.component_product_id)

    walk(component_product_id)


@transaction.atomic
def publish_formula(formula: Formula, user=None) -> FormulaVersion:
    formula = Formula.objects.select_for_update().get(pk=formula.pk)
    lines = list(formula.draft_ingredients.select_related('raw_material', 'component_product', 'uom'))
    if not lines:
        raise ValidationError('La fórmula no tiene ingredientes.')
    for line in lines:
        if line.component_product_id:
            assert_no_formula_cycles(formula, line.component_product_id)

    last = formula.versions.order_by('-version').first()
    next_ver = (last.version + 1) if last else 1
    cost = estimate_draft_cost(formula)

    version = FormulaVersion.objects.create(
        formula=formula,
        version=next_ver,
        base_qty=formula.base_qty,
        base_uom=formula.base_uom,
        expected_yield_pct=formula.expected_yield_pct,
        prep_time_minutes=formula.prep_time_minutes,
        estimated_cost=cost,
        frozen_at=timezone.now(),
        frozen_by=user,
    )
    for i, line in enumerate(lines):
        FormulaIngredient.objects.create(
            version=version,
            formula=None,
            raw_material=line.raw_material,
            component_product=line.component_product,
            quantity=line.quantity,
            uom=line.uom,
            notes=line.notes,
            sort_order=line.sort_order or i,
        )

    formula.estimated_cost = cost
    formula.status = Formula.STATUS_ACTIVE
    formula.save(update_fields=['estimated_cost', 'status', 'updated_at'])
    return version
