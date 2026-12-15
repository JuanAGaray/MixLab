"""Órdenes de producción: crear, confirmar consumo, finalizar lote."""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from production.models import (
    FormulaVersion,
    InventoryMovement,
    ProductionBatch,
    ProductionConsumption,
    ProductionOrder,
    WasteRecord,
)
from production.services.formulas import scale_ingredients
from production.services.stock import apply_movement, consume_fefo

Q6 = Decimal('0.000001')
Q2 = Decimal('0.01')


def _next_order_number() -> str:
    today = timezone.localdate().strftime('%Y%m%d')
    prefix = f'OP-{today}-'
    last = (
        ProductionOrder.objects.filter(order_number__startswith=prefix)
        .order_by('-order_number')
        .values_list('order_number', flat=True)
        .first()
    )
    seq = 1
    if last:
        try:
            seq = int(last.rsplit('-', 1)[-1]) + 1
        except ValueError:
            seq = ProductionOrder.objects.filter(order_number__startswith=prefix).count() + 1
    return f'{prefix}{seq:04d}'


def _next_batch_code(order: ProductionOrder) -> str:
    return f'LOT-{order.order_number}'


@transaction.atomic
def create_order(
    *,
    version: FormulaVersion,
    planned_qty: Decimal,
    operator,
    observations: str = '',
) -> ProductionOrder:
    version = FormulaVersion.objects.select_related('formula', 'base_uom').get(pk=version.pk)
    if version.formula.status != version.formula.STATUS_ACTIVE:
        raise ValidationError('Solo se pueden producir fórmulas activas.')
    planned_qty = Decimal(planned_qty)
    if planned_qty <= 0:
        raise ValidationError('La cantidad planificada debe ser mayor a cero.')

    rows = scale_ingredients(version, planned_qty)
    missing = [r for r in rows if not r['enough']]
    if missing:
        detail = ', '.join(f"{r['name']} (faltan {r['scaled_consume_qty'] - r['available']})" for r in missing)
        raise ValidationError(f'Inventario insuficiente: {detail}')

    order = ProductionOrder.objects.create(
        order_number=_next_order_number(),
        formula_version=version,
        operator=operator,
        status=ProductionOrder.STATUS_PENDING,
        planned_qty=planned_qty,
        uom=version.base_uom,
        observations=observations or '',
    )
    for r in rows:
        ProductionConsumption.objects.create(
            order=order,
            raw_material=r['raw_material'],
            component_product=r['component_product'],
            planned_qty=r['scaled_consume_qty'],
            uom=r['consume_uom'],
            unit_cost=r['unit_cost'],
            total_cost=r['line_cost'],
        )
    return order


@transaction.atomic
def start_and_consume(order: ProductionOrder, user=None) -> ProductionOrder:
    """Pasa a en preparación y aplica consumo de insumos (idempotente)."""
    order = ProductionOrder.objects.select_for_update().get(pk=order.pk)
    if order.status == ProductionOrder.STATUS_CANCELLED:
        raise ValidationError('Orden cancelada.')
    if order.inventory_applied:
        return order

    # Revalidar stock
    for cons in order.consumptions.select_related('raw_material', 'component_product', 'uom'):
        if cons.raw_material_id:
            mat = cons.raw_material.__class__.objects.select_for_update().get(pk=cons.raw_material_id)
            if mat.qty_on_hand < cons.planned_qty:
                raise ValidationError(f'Stock insuficiente de {mat.name}.')
        elif cons.component_product_id:
            from store.models import Product
            prod = Product.objects.select_for_update().get(pk=cons.component_product_id)
            if Decimal(str(prod.stock)) < cons.planned_qty:
                raise ValidationError(f'Stock insuficiente de {prod.name}.')

    materials_cost = Decimal('0')
    for cons in order.consumptions.select_related('raw_material', 'component_product', 'uom'):
        if cons.raw_material_id:
            movs = consume_fefo(
                material=cons.raw_material,
                quantity_consume=cons.planned_qty,
                user=user or order.operator,
                reference_type='production_order',
                reference_id=order.pk,
                notes=f'Consumo {order.order_number}',
            )
            line_cost = sum((abs(m.quantity) * m.unit_cost for m in movs), Decimal('0'))
            cons.actual_qty = cons.planned_qty
            cons.unit_cost = (line_cost / cons.planned_qty).quantize(Q6) if cons.planned_qty else Decimal('0')
            cons.total_cost = line_cost.quantize(Q6)
            if movs and movs[0].lot_id:
                cons.lot = movs[0].lot
            cons.save(update_fields=['actual_qty', 'unit_cost', 'total_cost', 'lot'])
            materials_cost += cons.total_cost
        elif cons.component_product_id:
            from store.models import Product
            prod = Product.objects.select_for_update().get(pk=cons.component_product_id)
            new_stock = Decimal(str(prod.stock)) - cons.planned_qty
            if new_stock < 0:
                raise ValidationError(f'Stock insuficiente de {prod.name}.')
            prod.stock = new_stock.quantize(Q6)
            prod.save(update_fields=['stock'])
            cons.actual_qty = cons.planned_qty
            cons.unit_cost = prod.purchase_cost or Decimal('0')
            cons.total_cost = (cons.actual_qty * cons.unit_cost).quantize(Q6)
            cons.save(update_fields=['actual_qty', 'unit_cost', 'total_cost'])
            materials_cost += cons.total_cost

    order.materials_cost = materials_cost.quantize(Q2)
    order.total_cost = (
        order.materials_cost + order.labor_cost + order.energy_cost + order.overhead_cost
    ).quantize(Q2)
    order.inventory_applied = True
    order.status = ProductionOrder.STATUS_IN_PROGRESS
    order.started_at = timezone.now()
    order.save(update_fields=[
        'materials_cost', 'total_cost', 'inventory_applied', 'status', 'started_at', 'updated_at',
    ])
    return order


@transaction.atomic
def finish_order(
    order: ProductionOrder,
    *,
    actual_qty: Decimal,
    observations: str = '',
    waste_items: list[dict] | None = None,
    user=None,
) -> ProductionBatch:
    order = ProductionOrder.objects.select_for_update().get(pk=order.pk)
    if order.status == ProductionOrder.STATUS_FINISHED:
        if hasattr(order, 'batch'):
            return order.batch
        raise ValidationError('Orden finalizada sin lote.')
    if not order.inventory_applied:
        order = start_and_consume(order, user=user)

    actual_qty = Decimal(actual_qty)
    if actual_qty <= 0:
        raise ValidationError('La cantidad producida debe ser mayor a cero.')

    formula = order.formula_version.formula
    product = formula.output_product
    if not product:
        raise ValidationError('La fórmula no tiene producto terminado asociado.')

    from production.models import RawMaterial, UnitOfMeasure

    for w in waste_items or []:
        mat = RawMaterial.objects.get(pk=w['material_id'])
        uom = UnitOfMeasure.objects.get(pk=w['uom_id'])
        WasteRecord.objects.create(
            order=order,
            material=mat,
            quantity=w['quantity'],
            uom=uom,
            reason=w.get('reason', ''),
            created_by=user,
        )
        apply_movement(
            material=mat,
            movement_type=InventoryMovement.TYPE_WASTE,
            quantity=w['quantity'],
            uom=uom,
            user=user,
            reference_type='production_order',
            reference_id=order.pk,
            notes=w.get('reason', 'Merma'),
        )

    unit_cost = (order.total_cost / actual_qty).quantize(Q6) if actual_qty else Decimal('0')
    order.actual_qty = actual_qty
    order.unit_cost = unit_cost
    order.status = ProductionOrder.STATUS_FINISHED
    order.finished_at = timezone.now()
    if observations:
        order.observations = (order.observations + '\n' + observations).strip()
    order.save(update_fields=[
        'actual_qty', 'unit_cost', 'status', 'finished_at', 'observations', 'updated_at',
    ])

    batch = ProductionBatch.objects.create(
        code=_next_batch_code(order),
        order=order,
        product=product,
        quantity=actual_qty,
        total_cost=order.total_cost,
        unit_cost=unit_cost,
        produced_at=timezone.now(),
    )

    from store.models import Product
    prod = Product.objects.select_for_update().get(pk=product.pk)
    prod.stock = (Decimal(str(prod.stock)) + actual_qty).quantize(Q6)
    prod.purchase_cost = unit_cost.quantize(Q2)
    prod.is_produced = True
    prod.save(update_fields=['stock', 'purchase_cost', 'is_produced'])
    return batch


@transaction.atomic
def cancel_order(order: ProductionOrder, user=None, reason: str = '') -> ProductionOrder:
    order = ProductionOrder.objects.select_for_update().get(pk=order.pk)
    if order.status == ProductionOrder.STATUS_FINISHED:
        raise ValidationError('No se puede cancelar una orden finalizada.')
    if order.inventory_applied:
        raise ValidationError(
            'La orden ya consumió inventario. Use ajustes auditables; no se revierte automáticamente en v1.'
        )
    order.status = ProductionOrder.STATUS_CANCELLED
    if reason:
        order.observations = (order.observations + f'\nCancelada: {reason}').strip()
    order.save(update_fields=['status', 'observations', 'updated_at'])
    return order
