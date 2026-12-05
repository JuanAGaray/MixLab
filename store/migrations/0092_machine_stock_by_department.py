from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('store', '0091_machine_city_stock'),
    ]

    operations = [
        migrations.RenameField(
            model_name='machinecitystock',
            old_name='city',
            new_name='department',
        ),
        migrations.RenameField(
            model_name='machinecitystock',
            old_name='city_key',
            new_name='department_key',
        ),
        migrations.AlterField(
            model_name='machinecitystock',
            name='department',
            field=models.CharField(max_length=120, verbose_name='Departamento'),
        ),
        migrations.AlterField(
            model_name='machinecitystock',
            name='department_key',
            field=models.CharField(max_length=120, unique=True, verbose_name='Departamento normalizado'),
        ),
        migrations.AlterModelOptions(
            name='machinecitystock',
            options={
                'ordering': ['department', 'id'],
                'verbose_name': 'Inventario de máquinas por departamento',
                'verbose_name_plural': 'Inventario de máquinas por departamento',
            },
        ),
    ]
