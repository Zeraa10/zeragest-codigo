from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("whatsapp_bot", "0003_envio_tipo_mensaje"),
    ]

    operations = [
        migrations.CreateModel(
            name="Franja",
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
                ("nombre", models.CharField(max_length=60, verbose_name="nombre")),
                (
                    "dias",
                    models.CharField(
                        default="0123456",
                        help_text="Dígitos 0-6 (0 = lunes). Por defecto, todos los días.",
                        max_length=7,
                        verbose_name="días",
                    ),
                ),
                ("hora_inicio", models.TimeField(verbose_name="hora de inicio")),
                ("hora_fin", models.TimeField(verbose_name="hora de fin")),
                (
                    "categoria_ids",
                    models.JSONField(
                        blank=True,
                        default=list,
                        help_text="Ids de categorías. Vacío = todas.",
                        verbose_name="categorías incluidas",
                    ),
                ),
                (
                    "mensaje_extra",
                    models.TextField(
                        blank=True,
                        help_text="Texto opcional que se añade al final del menú (ej. costo de domicilio).",
                        verbose_name="mensaje extra",
                    ),
                ),
                ("activa", models.BooleanField(default=True, verbose_name="activa")),
                (
                    "orden",
                    models.PositiveSmallIntegerField(
                        default=0,
                        help_text="Si dos franjas se solapan, gana la de menor orden.",
                        verbose_name="orden",
                    ),
                ),
            ],
            options={
                "verbose_name": "franja de menú",
                "verbose_name_plural": "franjas de menú",
                "db_table": "whatsapp_bot_franja",
                "ordering": ["orden", "hora_inicio"],
            },
        ),
    ]
