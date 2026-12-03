from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("whatsapp_bot", "0001_initial"),
    ]

    operations = [
        migrations.CreateModel(
            name="Conversacion",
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
                ("numero", models.CharField(max_length=30, unique=True, verbose_name="número")),
                (
                    "estado",
                    models.CharField(
                        choices=[
                            ("bot_activo", "Bot activo"),
                            ("pidiendo_apartamento", "Pidiendo apartamento"),
                            ("esperando_confirmacion", "Esperando confirmación"),
                            ("espera_humano", "En espera de una persona"),
                        ],
                        default="bot_activo",
                        max_length=30,
                        verbose_name="estado",
                    ),
                ),
                (
                    "cliente_id",
                    models.BigIntegerField(blank=True, null=True, verbose_name="id de cliente"),
                ),
                (
                    "tomada_por_id",
                    models.BigIntegerField(
                        blank=True, null=True, verbose_name="id del usuario que la tomó"
                    ),
                ),
                (
                    "contador_baja_confianza",
                    models.PositiveSmallIntegerField(
                        default=0, verbose_name="veces seguidas con baja confianza"
                    ),
                ),
                (
                    "ultimo_mensaje_en",
                    models.DateTimeField(
                        blank=True, null=True, verbose_name="último mensaje del cliente"
                    ),
                ),
                ("creada_en", models.DateTimeField(auto_now_add=True, verbose_name="creada en")),
                (
                    "actualizada_en",
                    models.DateTimeField(auto_now=True, verbose_name="actualizada en"),
                ),
            ],
            options={
                "verbose_name": "conversación de WhatsApp",
                "verbose_name_plural": "conversaciones de WhatsApp",
                "db_table": "whatsapp_bot_conversacion",
                "ordering": ["-actualizada_en"],
            },
        ),
        migrations.CreateModel(
            name="Envio",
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
                ("numero", models.CharField(max_length=30, verbose_name="número")),
                ("texto", models.TextField(verbose_name="texto")),
                (
                    "estado",
                    models.CharField(
                        choices=[
                            ("pendiente", "Pendiente"),
                            ("enviado", "Enviado"),
                            ("error", "Error"),
                        ],
                        default="pendiente",
                        max_length=20,
                        verbose_name="estado",
                    ),
                ),
                ("intentos", models.PositiveSmallIntegerField(default=0, verbose_name="intentos")),
                ("error", models.TextField(blank=True, verbose_name="último error")),
                (
                    "wamid",
                    models.CharField(blank=True, max_length=200, verbose_name="ID de mensaje de Meta"),
                ),
                (
                    "mensaje_id",
                    models.BigIntegerField(
                        blank=True, null=True, verbose_name="id del mensaje en bandeja"
                    ),
                ),
                (
                    "proximo_intento_en",
                    models.DateTimeField(
                        blank=True, null=True, verbose_name="próximo intento en"
                    ),
                ),
                ("creado_en", models.DateTimeField(auto_now_add=True, verbose_name="creado en")),
                (
                    "enviado_en",
                    models.DateTimeField(blank=True, null=True, verbose_name="enviado en"),
                ),
            ],
            options={
                "verbose_name": "envío de WhatsApp",
                "verbose_name_plural": "envíos de WhatsApp",
                "db_table": "whatsapp_bot_envio",
                "ordering": ["creado_en"],
            },
        ),
        migrations.AddIndex(
            model_name="envio",
            index=models.Index(
                fields=["estado", "proximo_intento_en"],
                name="whatsapp_bo_estado_4cd249_idx",
            ),
        ),
    ]
