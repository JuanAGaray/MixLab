from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0100_productvariation_sku_nullable'),
    ]

    operations = [
        migrations.AddField(
            model_name='sitesettings',
            name='transporter_name',
            field=models.CharField(
                blank=True,
                default='',
                help_text='Se usa al enviar la ruta del día por WhatsApp.',
                max_length=120,
                verbose_name='Nombre del transportista',
            ),
        ),
        migrations.AddField(
            model_name='sitesettings',
            name='transporter_whatsapp',
            field=models.CharField(
                blank=True,
                default='',
                help_text='Celular con código de país (573001112233) o usuario (@usuario).',
                max_length=64,
                verbose_name='WhatsApp del transportista',
            ),
        ),
    ]
