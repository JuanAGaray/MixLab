from django.db import migrations, models


NEW_WEBHOOK = 'https://automations-n8n.8rktet.easypanel.host/webhook/730e80df-f9fd-4b26-bbbe-8d380d45a14c'
NEW_API_KEY = 'KPtH3o9scJQJWB4GvDJPtOAGu82l2WeZYtcLRKHyaJA1EQjT6IUXau7vzxYtLUaZ'
OLD_WEBHOOK = 'https://n8n.kodeuniverse.com/webhook/3348dc35-81fc-40cf-aae1-47f29e1caeb7'


def set_n8n_credentials(apps, schema_editor):
    SiteSettings = apps.get_model('store', 'SiteSettings')
    for row in SiteSettings.objects.all():
        update = []
        current = (row.wa_n8n_webhook_url or '').strip()
        if not current or current == OLD_WEBHOOK:
            row.wa_n8n_webhook_url = NEW_WEBHOOK
            update.append('wa_n8n_webhook_url')
        if not (row.wa_n8n_api_key or '').strip():
            row.wa_n8n_api_key = NEW_API_KEY
            update.append('wa_n8n_api_key')
        if update:
            row.save(update_fields=update)


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0083_advisor_invite_address'),
    ]

    operations = [
        migrations.AddField(
            model_name='sitesettings',
            name='wa_n8n_api_key',
            field=models.CharField(
                blank=True,
                default='',
                help_text='Se envía en el encabezado x-api-key de cada solicitud al webhook.',
                max_length=200,
                verbose_name='Clave API n8n',
            ),
        ),
        migrations.AlterField(
            model_name='sitesettings',
            name='wa_n8n_webhook_url',
            field=models.URLField(
                blank=True,
                default=NEW_WEBHOOK,
                help_text='URL de producción del webhook n8n que envía mensajes a WhatsApp.',
                verbose_name='Webhook n8n (WhatsApp)',
            ),
        ),
        migrations.RunPython(set_n8n_credentials, migrations.RunPython.noop),
    ]
