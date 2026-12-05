from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0090_n8n_conversation_analysis_state'),
    ]

    operations = [
        migrations.CreateModel(
            name='MachineCityStock',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('city', models.CharField(max_length=120, verbose_name='Ciudad')),
                ('city_key', models.CharField(max_length=120, unique=True, verbose_name='Ciudad normalizada')),
                ('quantity', models.PositiveIntegerField(default=0, verbose_name='Máquinas')),
                ('notes', models.CharField(blank=True, default='', max_length=255, verbose_name='Notas')),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'verbose_name': 'Inventario de máquinas por ciudad',
                'verbose_name_plural': 'Inventario de máquinas por ciudad',
                'ordering': ['city', 'id'],
            },
        ),
    ]
