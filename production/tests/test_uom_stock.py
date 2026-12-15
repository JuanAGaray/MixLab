from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import TestCase

from production.models import RawMaterial, UnitOfMeasure
from production.services.stock import apply_movement, purchase_receive
from production.services.uom import convert
from production.models import PurchaseEntry, PurchaseEntryLine, InventoryMovement


class UomTests(TestCase):
    def setUp(self):
        self.g = UnitOfMeasure.objects.create(
            code='g', name='Gramo', dimension='mass', to_base_factor=Decimal('1')
        )
        self.kg = UnitOfMeasure.objects.create(
            code='kg', name='Kg', dimension='mass', to_base_factor=Decimal('1000')
        )
        self.ml = UnitOfMeasure.objects.create(
            code='ml', name='ml', dimension='volume', to_base_factor=Decimal('1')
        )
        self.l = UnitOfMeasure.objects.create(
            code='l', name='Litro', dimension='volume', to_base_factor=Decimal('1000')
        )

    def test_convert_kg_to_g(self):
        self.assertEqual(convert(Decimal('2'), self.kg, self.g), Decimal('2000.000000'))

    def test_convert_l_to_ml(self):
        self.assertEqual(convert(Decimal('3'), self.l, self.ml), Decimal('3000.000000'))

    def test_reject_cross_dimension(self):
        with self.assertRaises(ValidationError):
            convert(Decimal('1'), self.kg, self.l)


class StockWacTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('op', password='x', is_staff=True)
        self.kg = UnitOfMeasure.objects.create(
            code='kg', name='Kg', dimension='mass', to_base_factor=Decimal('1000')
        )
        self.g = UnitOfMeasure.objects.create(
            code='g', name='g', dimension='mass', to_base_factor=Decimal('1')
        )
        self.mat = RawMaterial.objects.create(
            code='AZU', name='Azúcar',
            purchase_uom=self.kg, consume_uom=self.g,
            conversion_factor=Decimal('1000'),
        )

    def test_purchase_updates_wac_and_stock(self):
        entry = PurchaseEntry.objects.create(created_by=self.user)
        PurchaseEntryLine.objects.create(
            entry=entry, material=self.mat, quantity=Decimal('1'),
            uom=self.kg, unit_cost=Decimal('5000'), lot_code='L1',
        )
        purchase_receive(entry, user=self.user)
        self.mat.refresh_from_db()
        self.assertEqual(self.mat.qty_on_hand, Decimal('1000.000000'))  # 1kg -> 1000g via convert
        # unit cost per consume (g): 5000/1000 = 5
        self.assertEqual(self.mat.avg_unit_cost, Decimal('5.000000'))
        self.assertTrue(entry.inventory_applied)

    def test_no_negative_stock(self):
        with self.assertRaises(ValidationError):
            apply_movement(
                material=self.mat,
                movement_type=InventoryMovement.TYPE_ADJUSTMENT_OUT,
                quantity=Decimal('10'),
                uom=self.g,
                user=self.user,
            )

    def test_movement_not_deletable(self):
        apply_movement(
            material=self.mat,
            movement_type=InventoryMovement.TYPE_ADJUSTMENT_IN,
            quantity=Decimal('10'),
            uom=self.g,
            unit_cost=Decimal('1'),
            user=self.user,
        )
        mv = InventoryMovement.objects.first()
        with self.assertRaises(ValidationError):
            mv.delete()
