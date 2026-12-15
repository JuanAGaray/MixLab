from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0096_productvariation_price'),
    ]

    operations = [
        migrations.AddField(
            model_name='productvariation',
            name='description',
            field=models.TextField(
                blank=True,
                default='',
                help_text='Detalle comercial de esta variante (capacidad, incluye, etc.).',
                verbose_name='Descripción',
            ),
        ),
    ]
