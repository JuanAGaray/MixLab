from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0097_productvariation_description'),
    ]

    operations = [
        migrations.AddField(
            model_name='cartitem',
            name='variation',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='cart_items',
                to='store.productvariation',
                verbose_name='Variante',
            ),
        ),
        migrations.AlterUniqueTogether(
            name='cartitem',
            unique_together=set(),
        ),
        migrations.AddConstraint(
            model_name='cartitem',
            constraint=models.UniqueConstraint(
                condition=models.Q(('variation__isnull', True)),
                fields=('cart', 'product'),
                name='uniq_cart_product_novar',
            ),
        ),
        migrations.AddConstraint(
            model_name='cartitem',
            constraint=models.UniqueConstraint(
                condition=models.Q(('variation__isnull', False)),
                fields=('cart', 'product', 'variation'),
                name='uniq_cart_product_variation',
            ),
        ),
    ]
