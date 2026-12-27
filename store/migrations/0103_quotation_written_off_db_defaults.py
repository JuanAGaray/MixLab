from decimal import Decimal

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0102_quotation_written_off_balance'),
    ]

    operations = [
        migrations.RunSQL(
            sql="""
            UPDATE store_quotation
               SET written_off_amount = COALESCE(written_off_amount, 0),
                   written_off_reason = COALESCE(written_off_reason, '');

            ALTER TABLE store_quotation
                ALTER COLUMN written_off_amount SET DEFAULT 0,
                ALTER COLUMN written_off_reason SET DEFAULT '';
            """,
            reverse_sql="""
            ALTER TABLE store_quotation
                ALTER COLUMN written_off_amount DROP DEFAULT,
                ALTER COLUMN written_off_reason DROP DEFAULT;
            """,
        ),
        migrations.AlterField(
            model_name='quotation',
            name='written_off_amount',
            field=models.DecimalField(
                db_default=Decimal('0.00'),
                decimal_places=2,
                default=Decimal('0.00'),
                help_text='Saldo que no se va a cobrar (cliente no pagó). No cuenta como ingreso.',
                max_digits=12,
                verbose_name='Saldo perdido',
            ),
        ),
        migrations.AlterField(
            model_name='quotation',
            name='written_off_reason',
            field=models.CharField(
                blank=True,
                db_default='',
                default='',
                max_length=255,
                verbose_name='Motivo del saldo perdido',
            ),
        ),
    ]
