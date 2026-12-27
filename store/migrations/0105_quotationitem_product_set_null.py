from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0104_combobooking_event_end_date'),
    ]

    operations = [
        migrations.AlterField(
            model_name='quotationitem',
            name='product',
            field=models.ForeignKey(
                blank=True,
                help_text='Vacío si es un extra / línea personalizada, o si el producto se eliminó del inventario.',
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='quotation_items',
                to='store.product',
                verbose_name='Producto',
            ),
        ),
    ]
