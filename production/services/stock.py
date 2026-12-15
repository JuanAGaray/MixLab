"""Kardex de insumos: movimientos, WAC, compras. Append-only."""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from production.models import (
    InventoryMovement,
    PurchaseEntry,
    PurchaseEntryLine,
    RawMaterial,
    RawMaterialLot,
    UnitOfMeasure,
)
from production.services.uom import convert, to_consume_qty

Q6 = Decimal('0.000001')
Q2 = Decimal('0.01')


def _signed_qty(movement_type: str, qty: Decimal) -> Decimal:
    qty = abs(Decimal(qty))
    if movement_type in (
        InventoryMovement.TYPE_PURCHASE_IN,
        InventoryMovement.TYPE_ADJUSTMENT_IN,
        InventoryMovement.TYPE_RETURN_IN,
    ):
        return qty
    return -qty


@transaction.atomic
def apply_movement(
    *,
    material: RawMaterial,
    movement_type: str,
    quantity: Decimal,
    uom: UnitOfMeasure,
    unit_cost: Optional[Decimal] = None,
    lot: Optional[RawMaterialLot] = None,
    user=None,
    reference_type: str = '',
    reference_id: Optional[int] = None,
    notes: str = '',
    allow_negative: bool = False,
) -> InventoryMovement:
    material = RawMaterial.objects.select_for_update().get(pk=material.pk)
    qty_consume = to_consume_qty(Decimal(quantity), uom, material)
    signed = _signed_qty(movement_type, qty_consume)

    if unit_cost is None:
        unit_cost = material.avg_unit_cost
    unit_cost = Decimal(unit_cost)

    new_qty = material.qty_on_hand + signed
    if new_qty < 0 and not allow_negative:
        raise ValidationError(
            f'Stock insuficiente de {material.name}: hay {material.qty_on_hand} {material.consume_uom.code}, '
            f'se requieren {abs(signed)}.'
        )

    # WAC only on inbound with cost
    if signed > 0 and unit_cost >= 0:
        on_hand = material.qty_on_hand
        if on_hand + signed > 0:
            material.avg_unit_cost = (
                (on_hand * material.avg_unit_cost) + (signed * unit_cost)
            ) / (on_hand + signed)
            material.avg_unit_cost = material.avg_unit_cost.quantize(Q6, rounding=ROUND_HALF_UP)

    material.qty_on_hand = new_qty.quantize(Q6)
    material.save(update_fields=['qty_on_hand', 'avg_unit_cost', 'updated_at'])

    if lot is not None:
        lot = RawMaterialLot.objects.select_for_update().get(pk=lot.pk)
        lot.qty_remaining = (lot.qty_remaining + signed).quantize(Q6)
        if lot.qty_remaining < 0 and not allow_negative:
            raise ValidationError(f'Lote {lot.lot_code} sin cantidad suficiente.')
        lot.save(update_fields=['qty_remaining'])

    total = (abs(signed) * unit_cost).quantize(Q6)
    return InventoryMovement.objects.create(
        material=material,
        lot=lot,
        movement_type=movement_type,
        quantity=signed,
        uom=material.consume_uom,
        unit_cost=unit_cost,
        total_cost=total if signed >= 0 else -total,
        reference_type=reference_type,
        reference_id=reference_id,
        notes=notes or '',
        created_by=user,
    )


@transaction.atomic
def purchase_receive(entry: PurchaseEntry, user=None) -> PurchaseEntry:
    entry = PurchaseEntry.objects.select_for_update().get(pk=entry.pk)
    if entry.inventory_applied:
        return entry

    total = Decimal('0')
    for line in entry.lines.select_related('material', 'uom'):
        qty_consume = to_consume_qty(line.quantity, line.uom, line.material)
        # unit_cost is per purchase uom line — convert to consume cost
        # cost per consume unit = (line.unit_cost * purchase_qty) / consume_qty
        if qty_consume <= 0:
            raise ValidationError('Cantidad de línea inválida.')
        line_total = line.quantity * line.unit_cost
        consume_unit_cost = (line_total / qty_consume).quantize(Q6, rounding=ROUND_HALF_UP)

        lot = None
        lot_code = (line.lot_code or '').strip() or f'PO{entry.pk}-{line.pk}'
        lot, _ = RawMaterialLot.objects.get_or_create(
            material=line.material,
            lot_code=lot_code,
            defaults={
                'expires_at': line.expires_at,
                'qty_remaining': Decimal('0'),
                'unit_cost': consume_unit_cost,
                'received_at': timezone.now(),
            },
        )
        if line.expires_at and not lot.expires_at:
            lot.expires_at = line.expires_at
            lot.save(update_fields=['expires_at'])

        apply_movement(
            material=line.material,
            movement_type=InventoryMovement.TYPE_PURCHASE_IN,
            quantity=line.quantity,
            uom=line.uom,
            unit_cost=consume_unit_cost,
            lot=lot,
            user=user,
            reference_type='purchase_entry',
            reference_id=entry.pk,
            notes=f'Compra {entry.reference or entry.pk}',
        )
        total += line_total

    entry.total_cost = total.quantize(Q2)
    entry.inventory_applied = True
    if user and not entry.created_by_id:
        entry.created_by = user
    entry.save(update_fields=['total_cost', 'inventory_applied', 'created_by'])
    return entry


@transaction.atomic
def consume_fefo(
    *,
    material: RawMaterial,
    quantity_consume: Decimal,
    user=None,
    reference_type: str = '',
    reference_id: Optional[int] = None,
    notes: str = '',
) -> list[InventoryMovement]:
    """Descuenta por FEFO (vence primero). Devuelve movimientos por lote."""
    material = RawMaterial.objects.select_for_update().get(pk=material.pk)
    need = Decimal(quantity_consume).quantize(Q6)
    if need <= 0:
        return []
    if material.qty_on_hand < need:
        raise ValidationError(
            f'Stock insuficiente de {material.name}: {material.qty_on_hand} < {need} {material.consume_uom.code}'
        )

    lots = list(
        RawMaterialLot.objects.select_for_update()
        .filter(material=material, is_active=True, qty_remaining__gt=0)
        .order_by(F('expires_at').asc(nulls_last=True), 'received_at')
    )
    movements = []
    remaining = need

    for lot in lots:
        if remaining <= 0:
            break
        take = min(lot.qty_remaining, remaining)
        mov = apply_movement(
            material=material,
            movement_type=InventoryMovement.TYPE_PRODUCTION_OUT,
            quantity=take,
            uom=material.consume_uom,
            unit_cost=lot.unit_cost or material.avg_unit_cost,
            lot=lot,
            user=user,
            reference_type=reference_type,
            reference_id=reference_id,
            notes=notes,
        )
        movements.append(mov)
        remaining -= take

    if remaining > 0:
        # Sin lotes suficientes: descontar del saldo general al WAC
        mov = apply_movement(
            material=material,
            movement_type=InventoryMovement.TYPE_PRODUCTION_OUT,
            quantity=remaining,
            uom=material.consume_uom,
            unit_cost=material.avg_unit_cost,
            user=user,
            reference_type=reference_type,
            reference_id=reference_id,
            notes=notes or 'Consumo sin lote',
        )
        movements.append(mov)

    return movements
