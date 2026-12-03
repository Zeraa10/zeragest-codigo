import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """Rehace `whatsapp_bot_franja` (tabla de soporte, vacía) y crea
    `whatsapp_bot_menu_dia`. Sin riesgo de datos: nadie había configurado franjas."""

    dependencies = [
        ("whatsapp_bot", "0004_franja"),
    ]

    operations = [
        migrations.RemoveField(model_name="franja", name="categoria_ids"),
        migrations.RemoveField(model_name="franja", name="mensaje_extra"),
        migrations.AddField(
            model_name="franja",
            name="clave",
            field=models.CharField(
                choices=[
                    ("desayuno", "Desayuno"),
                    ("almuerzo", "Almuerzo"),
                    ("rapida", "Comida rápida"),
                    ("otra", "Otra"),
                ],
                default="otra",
                help_text="Identifica la franja en la lógica del bot.",
                max_length=20,
                unique=True,
                verbose_name="clave",
            ),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="franja",
            name="tipo",
            field=models.CharField(
                choices=[
                    ("menu", "Menú por campos (el bot arma el mensaje)"),
                    ("imagen", "Imagen fija"),
                ],
                default="menu",
                max_length=10,
                verbose_name="tipo de contenido",
            ),
        ),
        migrations.AddField(
            model_name="franja",
            name="imagen_ruta",
            field=models.CharField(
                blank=True,
                help_text="Solo para tipo «imagen». Ruta bajo static/, ej: img/menu/desayunos.jpg",
                max_length=200,
                verbose_name="ruta de la imagen",
            ),
        ),
        migrations.AddField(
            model_name="franja",
            name="mensaje_imagen",
            field=models.CharField(
                blank=True, max_length=300, verbose_name="texto que acompaña la imagen"
            ),
        ),
        migrations.AddField(
            model_name="franja",
            name="encabezado",
            field=models.TextField(
                blank=True,
                help_text="Saludo y línea de domicilios. Va antes de los menús.",
                verbose_name="encabezado del mensaje",
            ),
        ),
        migrations.AddField(
            model_name="franja",
            name="especiales_nota",
            field=models.TextField(
                blank=True,
                help_text="Ej: «Acompañados de papa a la francesa, arroz y jugo».",
                verbose_name="nota de los especiales",
            ),
        ),
        migrations.AddField(
            model_name="franja",
            name="nota_pie",
            field=models.TextField(
                blank=True,
                help_text="Ej: datos de pago por Nequi. Va al final del mensaje.",
                verbose_name="nota al pie",
            ),
        ),
        migrations.AlterModelOptions(
            name="franja",
            options={
                "ordering": ["orden", "hora_inicio"],
                "verbose_name": "franja de servicio",
                "verbose_name_plural": "franjas de servicio",
            },
        ),
        migrations.CreateModel(
            name="MenuDia",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("fecha", models.DateField(verbose_name="fecha")),
                (
                    "menu_1_titulo",
                    models.CharField(default="Menú 1", max_length=40, verbose_name="título del menú 1"),
                ),
                ("menu_1_texto", models.TextField(blank=True, verbose_name="contenido del menú 1")),
                (
                    "menu_1_precio",
                    models.DecimalField(decimal_places=2, default=0, max_digits=10, verbose_name="precio del menú 1"),
                ),
                (
                    "menu_2_titulo",
                    models.CharField(default="Menú 2", max_length=40, verbose_name="título del menú 2"),
                ),
                ("menu_2_texto", models.TextField(blank=True, verbose_name="contenido del menú 2")),
                (
                    "menu_2_precio",
                    models.DecimalField(decimal_places=2, default=0, max_digits=10, verbose_name="precio del menú 2"),
                ),
                (
                    "sopa_titulo",
                    models.CharField(default="Sopa sola", max_length=40, verbose_name="título de la sopa sola"),
                ),
                (
                    "sopa_precio",
                    models.DecimalField(
                        blank=True, decimal_places=2, max_digits=10, null=True,
                        help_text="Vacío = no se ofrece sopa sola ese día.",
                        verbose_name="precio de la sopa sola",
                    ),
                ),
                ("especiales", models.JSONField(blank=True, default=list, verbose_name="especiales")),
                (
                    "nota_dia",
                    models.TextField(
                        blank=True, help_text="Aviso puntual, ej: «Hoy sin plátano».",
                        verbose_name="nota del día",
                    ),
                ),
                (
                    "estado",
                    models.CharField(
                        choices=[
                            ("borrador", "Borrador"),
                            ("publicado", "Publicado"),
                            ("agotado", "Agotado"),
                        ],
                        default="borrador",
                        max_length=15,
                        verbose_name="estado",
                    ),
                ),
                ("creado_en", models.DateTimeField(auto_now_add=True, verbose_name="creado en")),
                ("actualizado_en", models.DateTimeField(auto_now=True, verbose_name="actualizado en")),
                (
                    "franja",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="menus_dia",
                        to="whatsapp_bot.franja",
                        verbose_name="franja",
                    ),
                ),
            ],
            options={
                "verbose_name": "menú del día",
                "verbose_name_plural": "menús del día",
                "db_table": "whatsapp_bot_menu_dia",
                "ordering": ["-fecha"],
            },
        ),
        migrations.AddConstraint(
            model_name="menudia",
            constraint=models.UniqueConstraint(
                fields=["fecha", "franja"], name="whatsapp_bot_menu_dia_unico_por_franja"
            ),
        ),
    ]
