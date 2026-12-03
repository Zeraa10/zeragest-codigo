from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("whatsapp_bot", "0002_conversacion_envio"),
    ]

    operations = [
        migrations.AddField(
            model_name="envio",
            name="tipo_mensaje",
            field=models.CharField(
                choices=[
                    ("automatico", "Automático (bot)"),
                    ("saliente", "Saliente (persona)"),
                ],
                default="automatico",
                max_length=20,
                verbose_name="origen del mensaje",
            ),
        ),
    ]
