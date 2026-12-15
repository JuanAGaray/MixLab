"""Formulación y Producción — insumos, fórmulas, órdenes y kardex."""
from __future__ import annotations

from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone


class UnitOfMeasure(models.Model):
    DIMENSION_MASS = 'mass'
    DIMENSION_VOLUME = 'volume'
    DIMENSION_COUNT = 'count'
    DIMENSION_CHOICES = [
        (DIMENSION_MASS, 'Masa'),
        (DIMENSION_VOLUME, 'Volumen'),
        (DIMENSION_COUNT, 'Unidades'),
    ]

    code = models.CharField(max_length=16, unique=True)
    name = models.CharField(max_length=64)
    dimension = models.CharField(max_length=16, choices=DIMENSION_CHOICES)
    to_base_factor = models.DecimalField(
        max_digits=18,
        decimal_places=8,
        validators=[MinValueValidator(Decimal('0.00000001'))],
        help_text='Factor hacia la unidad base de la dimensión (g, ml o unit).',
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['dimension', 'code']
        verbose_name = 'Unidad de medida'
        verbose_name_plural = 'Unidades de medida'

    def __str__(self):
        return f'{self.code} ({self.name})'


class Supplier(models.Model):
    name = models.CharField(max_length=200)
    nit = models.CharField(max_length=40, blank=True, default='')
    contact_email = models.EmailField(blank=True, default='')
    contact_phone = models.CharField(max_length=40, blank=True, default='')
    notes = models.TextField(blank=True, default='')
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'Proveedor'
        verbose_name_plural = 'Proveedores'

    def __str__(self):
        return self.name


class RawMaterial(models.Model):
    CATEGORY_CHOICES = [
        ('frutas_pulpas', 'Frutas y pulpas'),
        ('azucares', 'Azúcares y endulzantes'),
        ('bases_esencias', 'Bases y esencias'),
        ('bebidas_alcoholes', 'Bebidas y alcoholes'),
        ('liquidos', 'Líquidos'),
        ('empaques', 'Empaques'),
        ('desechables', 'Desechables'),
        ('toppings', 'Toppings'),
        ('otros', 'Otros ingredientes'),
    ]

    code = models.CharField(max_length=40, unique=True)
    name = models.CharField(max_length=200)
    category = models.CharField(max_length=40, choices=CATEGORY_CHOICES, default='otros')
    purchase_uom = models.ForeignKey(
        UnitOfMeasure, on_delete=models.PROTECT, related_name='purchase_materials'
    )
    consume_uom = models.ForeignKey(
        UnitOfMeasure, on_delete=models.PROTECT, related_name='consume_materials'
    )
    conversion_factor = models.DecimalField(
        max_digits=18,
        decimal_places=8,
        default=Decimal('1'),
        validators=[MinValueValidator(Decimal('0.00000001'))],
        help_text='Cuántas unidades de consumo equivalen a 1 unidad de compra.',
    )
    qty_on_hand = models.DecimalField(
        max_digits=18, decimal_places=6, default=Decimal('0'),
        validators=[MinValueValidator(Decimal('0'))],
    )
    min_stock = models.DecimalField(
        max_digits=18, decimal_places=6, default=Decimal('0'),
        validators=[MinValueValidator(Decimal('0'))],
    )
    avg_unit_cost = models.DecimalField(
        max_digits=18, decimal_places=6, default=Decimal('0'),
        validators=[MinValueValidator(Decimal('0'))],
        help_text='Costo promedio ponderado por unidad de consumo.',
    )
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'Insumo'
        verbose_name_plural = 'Insumos'
        indexes = [
            models.Index(fields=['category', 'is_active']),
            models.Index(fields=['qty_on_hand', 'min_stock']),
        ]

    def __str__(self):
        return f'{self.code} — {self.name}'

    @property
    def is_low_stock(self) -> bool:
        return self.qty_on_hand <= self.min_stock

    def clean(self):
        if self.purchase_uom_id and self.consume_uom_id:
            if self.purchase_uom.dimension != self.consume_uom.dimension:
                raise ValidationError('Unidad de compra y consumo deben ser de la misma dimensión.')


class RawMaterialLot(models.Model):
    material = models.ForeignKey(RawMaterial, on_delete=models.CASCADE, related_name='lots')
    lot_code = models.CharField(max_length=64)
    expires_at = models.DateField(blank=True, null=True)
    qty_remaining = models.DecimalField(
        max_digits=18, decimal_places=6, default=Decimal('0'),
        validators=[MinValueValidator(Decimal('0'))],
    )
    unit_cost = models.DecimalField(
        max_digits=18, decimal_places=6, default=Decimal('0'),
        validators=[MinValueValidator(Decimal('0'))],
    )
    received_at = models.DateTimeField(default=timezone.now)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['expires_at', 'received_at']
        unique_together = [('material', 'lot_code')]
        verbose_name = 'Lote de insumo'
        verbose_name_plural = 'Lotes de insumos'

    def __str__(self):
        return f'{self.material.code}/{self.lot_code}'


class InventoryMovement(models.Model):
    TYPE_PURCHASE_IN = 'purchase_in'
    TYPE_PRODUCTION_OUT = 'production_out'
    TYPE_ADJUSTMENT_IN = 'adjustment_in'
    TYPE_ADJUSTMENT_OUT = 'adjustment_out'
    TYPE_WASTE = 'waste'
    TYPE_RETURN_IN = 'return_in'
    TYPE_CHOICES = [
        (TYPE_PURCHASE_IN, 'Entrada por compra'),
        (TYPE_PRODUCTION_OUT, 'Consumo por producción'),
        (TYPE_ADJUSTMENT_IN, 'Ajuste entrada'),
        (TYPE_ADJUSTMENT_OUT, 'Ajuste salida'),
        (TYPE_WASTE, 'Merma'),
        (TYPE_RETURN_IN, 'Devolución'),
    ]

    material = models.ForeignKey(RawMaterial, on_delete=models.PROTECT, related_name='movements')
    lot = models.ForeignKey(
        RawMaterialLot, on_delete=models.SET_NULL, null=True, blank=True, related_name='movements'
    )
    movement_type = models.CharField(max_length=32, choices=TYPE_CHOICES)
    quantity = models.DecimalField(max_digits=18, decimal_places=6)  # signed: + in / - out
    uom = models.ForeignKey(UnitOfMeasure, on_delete=models.PROTECT)
    unit_cost = models.DecimalField(max_digits=18, decimal_places=6, default=Decimal('0'))
    total_cost = models.DecimalField(max_digits=18, decimal_places=6, default=Decimal('0'))
    reference_type = models.CharField(max_length=64, blank=True, default='')
    reference_id = models.PositiveIntegerField(blank=True, null=True)
    notes = models.TextField(blank=True, default='')
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='inventory_movements',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-id']
        verbose_name = 'Movimiento de inventario'
        verbose_name_plural = 'Movimientos de inventario'
        indexes = [
            models.Index(fields=['material', '-created_at']),
            models.Index(fields=['movement_type', '-created_at']),
            models.Index(fields=['reference_type', 'reference_id']),
        ]

    def __str__(self):
        return f'{self.movement_type} {self.quantity} {self.material.code}'

    def delete(self, *args, **kwargs):
        raise ValidationError('Los movimientos históricos no se pueden eliminar. Use un ajuste.')


class PurchaseEntry(models.Model):
    supplier = models.ForeignKey(
        Supplier, on_delete=models.PROTECT, related_name='purchases', null=True, blank=True
    )
    reference = models.CharField(max_length=64, blank=True, default='')
    purchased_at = models.DateField(default=timezone.localdate)
    notes = models.TextField(blank=True, default='')
    total_cost = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'))
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)
    inventory_applied = models.BooleanField(default=False)

    class Meta:
        ordering = ['-purchased_at', '-id']
        verbose_name = 'Entrada de compra'
        verbose_name_plural = 'Entradas de compra'

    def __str__(self):
        return f'OC-{self.pk} {self.purchased_at}'


class PurchaseEntryLine(models.Model):
    entry = models.ForeignKey(PurchaseEntry, on_delete=models.CASCADE, related_name='lines')
    material = models.ForeignKey(RawMaterial, on_delete=models.PROTECT)
    quantity = models.DecimalField(
        max_digits=18, decimal_places=6, validators=[MinValueValidator(Decimal('0.000001'))]
    )
    uom = models.ForeignKey(UnitOfMeasure, on_delete=models.PROTECT)
    unit_cost = models.DecimalField(
        max_digits=18, decimal_places=6, validators=[MinValueValidator(Decimal('0'))]
    )
    lot_code = models.CharField(max_length=64, blank=True, default='')
    expires_at = models.DateField(blank=True, null=True)

    class Meta:
        verbose_name = 'Línea de compra'
        verbose_name_plural = 'Líneas de compra'

    @property
    def line_total(self) -> Decimal:
        return (self.quantity * self.unit_cost).quantize(Decimal('0.01'))


class Formula(models.Model):
    STATUS_DRAFT = 'draft'
    STATUS_ACTIVE = 'active'
    STATUS_INACTIVE = 'inactive'
    STATUS_CHOICES = [
        (STATUS_DRAFT, 'Borrador'),
        (STATUS_ACTIVE, 'Activa'),
        (STATUS_INACTIVE, 'Inactiva'),
    ]

    code = models.CharField(max_length=40, unique=True)
    name = models.CharField(max_length=200)
    description = models.TextField(blank=True, default='')
    category = models.CharField(max_length=80, blank=True, default='')
    product_kind = models.CharField(
        max_length=80, blank=True, default='',
        help_text='Tipo de producto (concentrado, premezcla, etc.)',
    )
    base_uom = models.ForeignKey(UnitOfMeasure, on_delete=models.PROTECT, related_name='formulas')
    base_qty = models.DecimalField(
        max_digits=18, decimal_places=6, default=Decimal('1'),
        validators=[MinValueValidator(Decimal('0.000001'))],
    )
    expected_yield_pct = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal('100'),
        validators=[MinValueValidator(Decimal('0.01'))],
    )
    prep_time_minutes = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default=STATUS_DRAFT)
    output_product = models.ForeignKey(
        'store.Product', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='production_formulas',
    )
    estimated_cost = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'))
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='formulas_created',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']
        verbose_name = 'Formulación'
        verbose_name_plural = 'Formulaciones'

    def __str__(self):
        return f'{self.code} — {self.name}'

    @property
    def current_version(self):
        return self.versions.order_by('-version').first()


class FormulaVersion(models.Model):
    formula = models.ForeignKey(Formula, on_delete=models.CASCADE, related_name='versions')
    version = models.PositiveIntegerField()
    base_qty = models.DecimalField(max_digits=18, decimal_places=6)
    base_uom = models.ForeignKey(UnitOfMeasure, on_delete=models.PROTECT)
    expected_yield_pct = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('100'))
    prep_time_minutes = models.PositiveIntegerField(default=0)
    estimated_cost = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'))
    notes = models.TextField(blank=True, default='')
    frozen_at = models.DateTimeField(default=timezone.now)
    frozen_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )

    class Meta:
        ordering = ['-version']
        unique_together = [('formula', 'version')]
        verbose_name = 'Versión de fórmula'
        verbose_name_plural = 'Versiones de fórmula'

    def __str__(self):
        return f'{self.formula.code} v{self.version}'


class FormulaIngredient(models.Model):
    """Línea de fórmula. En draft vive en formula+version null; al publicar se clona a version."""
    formula = models.ForeignKey(
        Formula, on_delete=models.CASCADE, related_name='draft_ingredients', null=True, blank=True
    )
    version = models.ForeignKey(
        FormulaVersion, on_delete=models.CASCADE, related_name='ingredients', null=True, blank=True
    )
    raw_material = models.ForeignKey(
        RawMaterial, on_delete=models.PROTECT, null=True, blank=True, related_name='formula_lines'
    )
    component_product = models.ForeignKey(
        'store.Product', on_delete=models.PROTECT, null=True, blank=True,
        related_name='as_formula_component',
    )
    quantity = models.DecimalField(
        max_digits=18, decimal_places=6, validators=[MinValueValidator(Decimal('0.000001'))]
    )
    uom = models.ForeignKey(UnitOfMeasure, on_delete=models.PROTECT)
    notes = models.CharField(max_length=255, blank=True, default='')
    sort_order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['sort_order', 'id']
        verbose_name = 'Ingrediente de fórmula'
        verbose_name_plural = 'Ingredientes de fórmula'
        constraints = [
            models.CheckConstraint(
                condition=(
                    (Q(raw_material__isnull=False) & Q(component_product__isnull=True))
                    | (Q(raw_material__isnull=True) & Q(component_product__isnull=False))
                ),
                name='formula_ingredient_xor_source',
            ),
        ]

    def clean(self):
        has_raw = self.raw_material_id is not None
        has_prod = self.component_product_id is not None
        if has_raw == has_prod:
            raise ValidationError('Debe indicar exactamente un insumo o un producto semi-elaborado.')
        if not self.version_id and not self.formula_id:
            raise ValidationError('La línea debe pertenecer a una fórmula o a una versión.')

    def __str__(self):
        src = self.raw_material or self.component_product
        return f'{src} × {self.quantity}'


class ProductionOrder(models.Model):
    STATUS_PENDING = 'pending'
    STATUS_IN_PROGRESS = 'in_progress'
    STATUS_FINISHED = 'finished'
    STATUS_CANCELLED = 'cancelled'
    STATUS_WITH_ISSUES = 'with_issues'
    STATUS_CHOICES = [
        (STATUS_PENDING, 'Pendiente'),
        (STATUS_IN_PROGRESS, 'En preparación'),
        (STATUS_FINISHED, 'Finalizada'),
        (STATUS_CANCELLED, 'Cancelada'),
        (STATUS_WITH_ISSUES, 'Con novedades'),
    ]

    order_number = models.CharField(max_length=32, unique=True)
    formula_version = models.ForeignKey(
        FormulaVersion, on_delete=models.PROTECT, related_name='orders'
    )
    operator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='production_orders'
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    planned_qty = models.DecimalField(
        max_digits=18, decimal_places=6, validators=[MinValueValidator(Decimal('0.000001'))]
    )
    actual_qty = models.DecimalField(
        max_digits=18, decimal_places=6, null=True, blank=True,
        validators=[MinValueValidator(Decimal('0'))],
    )
    uom = models.ForeignKey(UnitOfMeasure, on_delete=models.PROTECT)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    materials_cost = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'))
    labor_cost = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'))
    energy_cost = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'))
    overhead_cost = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'))
    total_cost = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'))
    unit_cost = models.DecimalField(max_digits=18, decimal_places=6, default=Decimal('0'))
    observations = models.TextField(blank=True, default='')
    inventory_applied = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Orden de producción'
        verbose_name_plural = 'Órdenes de producción'
        indexes = [
            models.Index(fields=['status', '-created_at']),
        ]

    def __str__(self):
        return self.order_number


class ProductionConsumption(models.Model):
    order = models.ForeignKey(ProductionOrder, on_delete=models.CASCADE, related_name='consumptions')
    raw_material = models.ForeignKey(
        RawMaterial, on_delete=models.PROTECT, null=True, blank=True
    )
    component_product = models.ForeignKey(
        'store.Product', on_delete=models.PROTECT, null=True, blank=True
    )
    planned_qty = models.DecimalField(max_digits=18, decimal_places=6)
    actual_qty = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    uom = models.ForeignKey(UnitOfMeasure, on_delete=models.PROTECT)
    unit_cost = models.DecimalField(max_digits=18, decimal_places=6, default=Decimal('0'))
    total_cost = models.DecimalField(max_digits=18, decimal_places=6, default=Decimal('0'))
    lot = models.ForeignKey(RawMaterialLot, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        verbose_name = 'Consumo de producción'
        verbose_name_plural = 'Consumos de producción'


class ProductionBatch(models.Model):
    code = models.CharField(max_length=40, unique=True)
    order = models.OneToOneField(
        ProductionOrder, on_delete=models.PROTECT, related_name='batch'
    )
    product = models.ForeignKey(
        'store.Product', on_delete=models.PROTECT, related_name='production_batches'
    )
    quantity = models.DecimalField(
        max_digits=18, decimal_places=6, validators=[MinValueValidator(Decimal('0.000001'))]
    )
    total_cost = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal('0'))
    unit_cost = models.DecimalField(max_digits=18, decimal_places=6, default=Decimal('0'))
    produced_at = models.DateTimeField(default=timezone.now)
    notes = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-produced_at']
        verbose_name = 'Lote de producción'
        verbose_name_plural = 'Lotes de producción'

    def __str__(self):
        return self.code


class WasteRecord(models.Model):
    order = models.ForeignKey(
        ProductionOrder, on_delete=models.CASCADE, related_name='waste_records'
    )
    material = models.ForeignKey(RawMaterial, on_delete=models.PROTECT)
    quantity = models.DecimalField(
        max_digits=18, decimal_places=6, validators=[MinValueValidator(Decimal('0.000001'))]
    )
    uom = models.ForeignKey(UnitOfMeasure, on_delete=models.PROTECT)
    reason = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True
    )

    class Meta:
        verbose_name = 'Registro de merma'
        verbose_name_plural = 'Registros de merma'
