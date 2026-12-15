from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0094_portfolio_package_machine'),
    ]

    operations = [
        migrations.AlterField(
            model_name='productvariation',
            name='variation_type',
            field=models.CharField(
                choices=[
                    ('capacity', 'Capacidad'),
                    ('size', 'Tamaño'),
                    ('flavor', 'Sabor'),
                    ('presentation', 'Presentación'),
                    ('other', 'Otro'),
                ],
                default='other',
                max_length=20,
                verbose_name='Tipo de Variación',
            ),
        ),
    ]
