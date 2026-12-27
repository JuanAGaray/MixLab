from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0103_quotation_written_off_db_defaults'),
    ]

    operations = [
        migrations.AddField(
            model_name='combobooking',
            name='event_end_date',
            field=models.DateField(
                blank=True,
                help_text='Vacío si el evento es de un solo día.',
                null=True,
                verbose_name='Fecha final del evento',
            ),
        ),
    ]
