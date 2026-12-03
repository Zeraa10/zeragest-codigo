from django.db import migrations, models


class Migration(migrations.Migration):
    """Solo tablas de soporte: quién escribe desde cada número e interruptor del bot."""

    dependencies = [
        ('whatsapp_bot', '0023_franja_festivos_y_otra_hora_fin'),
    ]

    operations = [
        migrations.AddField(
            model_name='conversacion',
            name='nombre_contacto',
            field=models.CharField(blank=True, max_length=80, verbose_name='nombre del contacto'),
        ),
        migrations.AddField(
            model_name='conversacion',
            name='nombre_perfil',
            field=models.CharField(blank=True, max_length=80, verbose_name='nombre de perfil de WhatsApp'),
        ),
        migrations.CreateModel(
            name='AjusteBot',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('activo', models.BooleanField(default=True, verbose_name='bot encendido')),
                ('cambiado_por_id', models.BigIntegerField(blank=True, null=True, verbose_name='id del usuario que lo cambió')),
                ('actualizado_en', models.DateTimeField(auto_now=True, verbose_name='actualizado en')),
            ],
            options={
                'verbose_name': 'ajuste del bot',
                'verbose_name_plural': 'ajustes del bot',
                'db_table': 'whatsapp_bot_ajuste_bot',
            },
        ),
    ]
