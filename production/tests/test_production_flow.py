from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase

from store.models import Category, Product
from production.models import Formula, FormulaIngredient, RawMaterial, UnitOfMeasure
from production.services.formulas import publish_formula, scale_ingredients
from production.services.orders import create_order, finish_order, start_and_consume
from production.services.stock import apply_movement
from production.models import InventoryMovement


class ProductionFlowTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user('admin', password='x', is_staff=True, is_superuser=True)
        self.l = UnitOfMeasure.objects.create(
            code='l', name='Litro', dimension='volume', to_base_factor=Decimal('1000')
        )
        self.ml = UnitOfMeasure.objects.create(
            code='ml', name='ml', dimension='volume', to_base_factor=Decimal('1')
        )
        self.g = UnitOfMeasure.objects.create(
            code='g', name='g', dimension='mass', to_base_factor=Decimal('1')
        )
        self.pulpa = RawMaterial.objects.create(
            code='PUL', name='Pulpa lulo', purchase_uom=self.g, consume_uom=self.g,
        )
        self.azucar = RawMaterial.objects.create(
            code='AZ', name='Azúcar', purchase_uom=self.g, consume_uom=self.g,
        )
        apply_movement(
            material=self.pulpa, movement_type=InventoryMovement.TYPE_ADJUSTMENT_IN,
            quantity=Decimal('5000'), uom=self.g, unit_cost=Decimal('2'), user=self.user,
        )
        apply_movement(
            material=self.azucar, movement_type=InventoryMovement.TYPE_ADJUSTMENT_IN,
            quantity=Decimal('2000'), uom=self.g, unit_cost=Decimal('1'), user=self.user,
        )
        cat = Category.objects.create(name='Concentrados', slug='concentrados-test')
        self.product = Product.objects.create(
            name='Concentrado Lulo Test', slug='concentrado-lulo-test',
            description='x', category=cat, price=Decimal('10000'), stock=Decimal('0'),
            unit_measure='l', is_produced=True,
        )
        self.formula = Formula.objects.create(
            code='F-LULO', name='Concentrado de Lulo',
            base_uom=self.l, base_qty=Decimal('3'),
            output_product=self.product, created_by=self.user,
        )
        FormulaIngredient.objects.create(
            formula=self.formula, raw_material=self.pulpa,
            quantity=Decimal('1000'), uom=self.g, sort_order=1,
        )
        FormulaIngredient.objects.create(
            formula=self.formula, raw_material=self.azucar,
            quantity=Decimal('200'), uom=self.g, sort_order=2,
        )

    def test_publish_and_scale_x10(self):
        ver = publish_formula(self.formula, user=self.user)
        self.formula.refresh_from_db()
        self.assertEqual(self.formula.status, Formula.STATUS_ACTIVE)
        rows = scale_ingredients(ver, Decimal('30'))
        by_name = {r['name']: r for r in rows}
        self.assertEqual(by_name['Pulpa lulo']['scaled_consume_qty'], Decimal('10000.000000'))
        self.assertEqual(by_name['Azúcar']['scaled_consume_qty'], Decimal('2000.000000'))

    def test_full_order_consumes_and_batches(self):
        ver = publish_formula(self.formula, user=self.user)
        order = create_order(version=ver, planned_qty=Decimal('3'), operator=self.user)
        order = start_and_consume(order, user=self.user)
        self.assertTrue(order.inventory_applied)
        self.pulpa.refresh_from_db()
        self.azucar.refresh_from_db()
        self.assertEqual(self.pulpa.qty_on_hand, Decimal('4000.000000'))
        self.assertEqual(self.azucar.qty_on_hand, Decimal('1800.000000'))

        # idempotent
        order2 = start_and_consume(order, user=self.user)
        self.assertEqual(order2.pk, order.pk)

        batch = finish_order(order, actual_qty=Decimal('3'), user=self.user)
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, Decimal('3.000000'))
        self.assertGreater(batch.unit_cost, 0)
        # historical cost frozen
        frozen = batch.unit_cost
        apply_movement(
            material=self.pulpa, movement_type=InventoryMovement.TYPE_ADJUSTMENT_IN,
            quantity=Decimal('100'), uom=self.g, unit_cost=Decimal('999'), user=self.user,
        )
        batch.refresh_from_db()
        self.assertEqual(batch.unit_cost, frozen)

    def test_reject_insufficient_stock(self):
        ver = publish_formula(self.formula, user=self.user)
        with self.assertRaises(ValidationError):
            create_order(version=ver, planned_qty=Decimal('300'), operator=self.user)
