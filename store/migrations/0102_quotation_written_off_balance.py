from decimal import Decimal

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('store', '0101_sitesettings_transporter'),
    ]

    operations = [
        migrations.AddField(
            model_name='quotation',
            name='written_off_amount',
            field=models.DecimalField(
                decimal_places=2,
                default=Decimal('0.00'),
                help_text='Saldo que no se va a cobrar (cliente no pagó). No cuenta como ingreso.',
                max_digits=12,
                verbose_name='Saldo perdido',
            ),
        ),
        migrations.AddField(
            model_name='quotation',
            name='written_off_reason',
            field=models.CharField(
                blank=True,
                default='',
                max_length=255,
                verbose_name='Motivo del saldo perdido',
            ),
        ),
        migrations.AddField(
            model_name='quotation',
            name='written_off_at',
            field=models.DateTimeField(blank=True, null=True, verbose_name='Fecha saldo perdido'),
        ),
        migrations.AddField(
            model_name='quotation',
            name='written_off_by',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='quotations_written_off',
                to=settings.AUTH_USER_MODEL,
                verbose_name='Saldo perdido por',
            ),
        ),
        migrations.AlterField(
            model_name='quotation',
            name='order_status',
            field=models.CharField(
                choices=[
                    ('sin_respuesta', 'Sin respuesta'),
                    ('aceptado', 'Aceptado'),
                    ('esperando_pago', 'Esperando pago'),
                    ('pago_parcial', 'Pago parcial'),
                    ('saldo_perdido', 'Saldo perdido'),
                    ('pago_recibido', 'Pago recibido'),
                    ('enviado', 'Enviado'),
                    ('recibido', 'Recibido'),
                    ('rechazado', 'Rechazado'),
                    ('modificado_y_enviado', 'Modificado y enviado'),
                ],
                default='sin_respuesta',
                max_length=30,
                verbose_name='Estado del pedido',
            ),
        ),
    ]
