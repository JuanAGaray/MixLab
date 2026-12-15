from django.db import migrations, models


def empty_sku_to_null(apps, schema_editor):
    ProductVariation = apps.get_model('store', 'ProductVariation')
    ProductVariation.objects.filter(sku='').update(sku=None)


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0099_production_module'),
    ]

    operations = [
        migrations.AlterField(
            model_name='productvariation',
            name='sku',
            field=models.CharField(
                blank=True,
                default=None,
                help_text='Código único del producto. Vacío = sin SKU (permitido en varias variantes).',
                max_length=50,
                null=True,
                unique=True,
                verbose_name='SKU',
            ),
        ),
        migrations.RunPython(empty_sku_to_null, migrations.RunPython.noop),
    ]
