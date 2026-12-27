from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0105_quotationitem_product_set_null'),
    ]

    operations = [
        migrations.CreateModel(
            name='InboxContactRegistration',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('customer_id', models.BigIntegerField()),
                ('source_kind', models.CharField(max_length=20)),
                ('source_id', models.BigIntegerField()),
                ('registered', models.BooleanField(default=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
            ],
            options={
                'db_table': 'inbox_contact_registrations',
                'unique_together': {('customer_id', 'source_kind', 'source_id')},
            },
        ),
    ]
