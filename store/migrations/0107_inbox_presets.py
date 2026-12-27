from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0106_inbox_contact_registration'),
    ]

    operations = [
        migrations.CreateModel(
            name='InboxPreset',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('title', models.CharField(max_length=80)),
                ('kind', models.CharField(choices=[('text', 'Solo texto'), ('link', 'Link + texto'), ('image', 'Solo imagen'), ('image_text', 'Imagen + texto'), ('buttons', 'Botones'), ('carousel', 'Carrusel de imágenes')], max_length=20)),
                ('body', models.TextField(blank=True)),
                ('link_url', models.CharField(blank=True, max_length=500)),
                ('footer', models.CharField(blank=True, max_length=60)),
                ('buttons', models.JSONField(blank=True, default=list)),
                ('cards', models.JSONField(blank=True, default=list)),
                ('image', models.ImageField(blank=True, upload_to='inbox/presets/')),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
            ],
            options={
                'db_table': 'inbox_presets',
                'ordering': ['title', 'id'],
            },
        ),
        migrations.CreateModel(
            name='InboxPresetImage',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('image', models.ImageField(upload_to='inbox/presets/cards/')),
                ('position', models.PositiveSmallIntegerField(default=0)),
                ('preset', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='card_images', to='store.inboxpreset')),
            ],
            options={
                'db_table': 'inbox_preset_images',
                'ordering': ['position', 'id'],
            },
        ),
    ]
