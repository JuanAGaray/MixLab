"""Conversiones de unidades de medida."""
from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError

from production.models import UnitOfMeasure

Q6 = Decimal('0.000001')


def convert(quantity: Decimal, from_uom: UnitOfMeasure, to_uom: UnitOfMeasure) -> Decimal:
    if from_uom.id == to_uom.id:
        return Decimal(quantity).quantize(Q6)
    if from_uom.dimension != to_uom.dimension:
        raise ValidationError(
            f'No se puede convertir {from_uom.code} → {to_uom.code} (dimensiones distintas).'
        )
    base = Decimal(quantity) * from_uom.to_base_factor
    result = base / to_uom.to_base_factor
    return result.quantize(Q6, rounding=ROUND_HALF_UP)


def to_consume_qty(quantity: Decimal, from_uom: UnitOfMeasure, material) -> Decimal:
    """Convierte qty a la unidad de consumo del insumo."""
    return convert(quantity, from_uom, material.consume_uom)
