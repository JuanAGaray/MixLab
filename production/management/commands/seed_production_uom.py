from decimal import Decimal

from django.core.management.base import BaseCommand

from production.models import UnitOfMeasure
from production.permissions import ensure_production_groups


DEFAULT_UOMS = [
    ('g', 'Gramo', UnitOfMeasure.DIMENSION_MASS, '1'),
    ('kg', 'Kilogramo', UnitOfMeasure.DIMENSION_MASS, '1000'),
    ('ml', 'Mililitro', UnitOfMeasure.DIMENSION_VOLUME, '1'),
    ('l', 'Litro', UnitOfMeasure.DIMENSION_VOLUME, '1000'),
    ('unit', 'Unidad', UnitOfMeasure.DIMENSION_COUNT, '1'),
]


class Command(BaseCommand):
    help = 'Crea unidades de medida base y grupos de producción.'

    def handle(self, *args, **options):
        ensure_production_groups()
        for code, name, dim, factor in DEFAULT_UOMS:
            obj, created = UnitOfMeasure.objects.update_or_create(
                code=code,
                defaults={
                    'name': name,
                    'dimension': dim,
                    'to_base_factor': Decimal(factor),
                    'is_active': True,
                },
            )
            self.stdout.write(f'{"+ " if created else "= "}{obj.code}')
        self.stdout.write(self.style.SUCCESS('UoM y grupos listos.'))
