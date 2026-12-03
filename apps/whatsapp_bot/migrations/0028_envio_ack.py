# Escrita a mano el 2026-11-19: confirmaciones de entrega (✓/✓✓) de WAHA.
# Solo toca la tabla de soporte whatsapp_bot_envio (columnas nuevas, nulas, e
# índice en wamid para buscar el envío cuando llega el evento message.ack).

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('whatsapp_bot', '0027_ingrediente_agotado_por_franja'),
    ]

    operations = [
        migrations.AddField(
            model_name='envio',
            name='ack',
            field=models.SmallIntegerField(blank=True, choices=[(-1, 'Error'), (0, 'Sin confirmar'), (1, 'Enviado ✓'), (2, 'Entregado ✓✓'), (3, 'Leído'), (4, 'Reproducido')], null=True, verbose_name='confirmación de entrega'),
        ),
        migrations.AddField(
            model_name='envio',
            name='ack_en',
            field=models.DateTimeField(blank=True, null=True, verbose_name='confirmado en'),
        ),
        migrations.AlterField(
            model_name='envio',
            name='wamid',
            field=models.CharField(blank=True, db_index=True, max_length=200, verbose_name='ID de mensaje de Meta'),
        ),
    ]
