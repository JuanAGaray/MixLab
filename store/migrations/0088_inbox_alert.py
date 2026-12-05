from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0087_n8n_message_state'),
    ]

    operations = [
        migrations.CreateModel(
            name='InboxAlert',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('conversation_id', models.BigIntegerField(unique=True)),
                ('last_message_id', models.BigIntegerField(default=0)),
                ('last_read_message_id', models.BigIntegerField(default=0)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'db_table': 'inbox_alerts',
            },
        ),
    ]
