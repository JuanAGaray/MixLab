from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0088_inbox_alert'),
    ]

    operations = [
        migrations.CreateModel(
            name='N8nOpportunity',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('conversation_id', models.BigIntegerField(blank=True, null=True)),
                ('external_id', models.CharField(blank=True, max_length=255, null=True)),
                ('current_stage', models.CharField(max_length=100)),
                ('status', models.CharField(max_length=50)),
                ('first_contact_at', models.DateTimeField(blank=True, null=True)),
                ('metadata', models.JSONField(default=dict)),
                ('updated_at', models.DateTimeField()),
            ],
            options={
                'db_table': 'n8n_opportunities',
                'managed': False,
            },
        ),
    ]
