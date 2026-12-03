from django.db import migrations, models


class Migration(migrations.Migration):
    """Solo tabla de soporte: lo que se acabó cada día («Se acabó hoy»)."""

    dependencies = [
        ('whatsapp_bot', '0024_contacto_y_ajuste_bot'),
    ]

    operations = [
        migrations.CreateModel(
            name='ProductoAgotadoDia',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('fecha', models.DateField(verbose_name='fecha')),
                ('producto_id', models.BigIntegerField(verbose_name='id del producto')),
                ('marcado_por_id', models.BigIntegerField(blank=True, null=True, verbose_name='id del usuario que lo marcó')),
                ('creado_en', models.DateTimeField(auto_now_add=True, verbose_name='creado en')),
            ],
            options={
                'verbose_name': 'producto agotado por día',
                'verbose_name_plural': 'productos agotados por día',
                'db_table': 'whatsapp_bot_producto_agotado_dia',
                'ordering': ['-fecha', 'producto_id'],
            },
        ),
        migrations.AddConstraint(
            model_name='productoagotadodia',
            constraint=models.UniqueConstraint(fields=('fecha', 'producto_id'), name='whatsapp_bot_agotado_unico_por_dia'),
        ),
    ]
