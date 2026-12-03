from django.db import migrations, models


class Migration(migrations.Migration):

    initial = True

    dependencies = []

    operations = [
        migrations.CreateModel(
            name="EventoWhatsApp",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "wamid",
                    models.CharField(
                        max_length=200, unique=True, verbose_name="ID de mensaje de Meta"
                    ),
                ),
                ("numero", models.CharField(blank=True, max_length=30, verbose_name="número")),
                (
                    "tipo_mensaje",
                    models.CharField(
                        choices=[
                            ("text", "Texto"),
                            ("image", "Imagen"),
                            ("audio", "Audio"),
                            ("video", "Video"),
                            ("document", "Documento"),
                            ("sticker", "Sticker"),
                            ("location", "Ubicación"),
                            ("contacts", "Contactos"),
                            ("button", "Botón"),
                            ("interactive", "Interactivo"),
                            ("order", "Pedido"),
                            ("system", "Sistema"),
                            ("unknown", "Desconocido"),
                            ("otro", "Otro"),
                        ],
                        default="otro",
                        max_length=20,
                        verbose_name="tipo de mensaje",
                    ),
                ),
                ("texto", models.TextField(blank=True, verbose_name="texto")),
                ("payload", models.JSONField(default=dict, verbose_name="payload crudo")),
                (
                    "timestamp_meta",
                    models.DateTimeField(
                        blank=True, null=True, verbose_name="marca de tiempo de Meta"
                    ),
                ),
                ("procesado", models.BooleanField(default=False, verbose_name="procesado")),
                ("error", models.TextField(blank=True, verbose_name="error")),
                ("recibido_en", models.DateTimeField(auto_now_add=True, verbose_name="recibido en")),
                (
                    "mensaje_id",
                    models.BigIntegerField(
                        blank=True, null=True, verbose_name="id del mensaje en bandeja"
                    ),
                ),
            ],
            options={
                "verbose_name": "evento de WhatsApp",
                "verbose_name_plural": "eventos de WhatsApp",
                "db_table": "whatsapp_bot_evento",
                "ordering": ["-recibido_en"],
            },
        ),
    ]
