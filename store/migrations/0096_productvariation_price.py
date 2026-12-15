from decimal import Decimal

from django.core.validators import MinValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0095_productvariation_capacity'),
    ]

    operations = [
        migrations.AddField(
            model_name='productvariation',
            name='price',
            field=models.DecimalField(
                blank=True,
                decimal_places=2,
                help_text='Precio propio de esta variante. Si está vacío, se usa el precio base del producto.',
                max_digits=10,
                null=True,
                validators=[MinValueValidator(Decimal('0.00'))],
                verbose_name='Precio de venta',
            ),
        ),
    ]
