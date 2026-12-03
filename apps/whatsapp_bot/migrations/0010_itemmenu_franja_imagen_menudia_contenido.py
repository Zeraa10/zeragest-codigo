from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("whatsapp_bot", "0009_franja_clave_slug"),
    ]

    operations = [
        migrations.AddField(
            model_name="franja",
            name="imagen",
            field=models.ImageField(
                blank=True,
                null=True,
                upload_to="whatsapp/franjas/",
                help_text="Súbela desde aquí (sirve desde la tablet o el celular). Tiene prioridad sobre la ruta de abajo.",
                verbose_name="imagen",
            ),
        ),
        migrations.AlterField(
            model_name="franja",
            name="imagen_ruta",
            field=models.CharField(
                blank=True,
                max_length=200,
                help_text="Alternativa a subir el archivo: ruta bajo static/, ej: img/menu/desayunos.jpg",
                verbose_name="ruta de la imagen (avanzado)",
            ),
        ),
        migrations.AddField(
            model_name="menudia",
            name="contenido",
            field=models.JSONField(
                blank=True, default=dict, verbose_name="contenido por ítem"
            ),
        ),
        migrations.CreateModel(
            name="ItemMenu",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("nombre", models.CharField(help_text="Ej: «Menú 1», «Sopa sola».", max_length=40, verbose_name="nombre")),
                ("precio", models.DecimalField(decimal_places=2, default=0, help_text="Se guarda también en el producto del catálogo.", max_digits=10, verbose_name="precio")),
                ("producto_id", models.BigIntegerField(blank=True, null=True, verbose_name="id del producto")),
                ("opcional", models.BooleanField(default=False, help_text="Si se marca, por defecto NO se incluye cada día (ej. la sopa sola).", verbose_name="opcional")),
                ("orden", models.PositiveSmallIntegerField(default=0, verbose_name="orden")),
                ("activo", models.BooleanField(default=True, verbose_name="activo")),
                ("creado_en", models.DateTimeField(auto_now_add=True, verbose_name="creado en")),
                ("franja", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="items_menu", to="whatsapp_bot.franja", verbose_name="franja")),
            ],
            options={
                "verbose_name": "ítem del menú",
                "verbose_name_plural": "ítems del menú",
                "db_table": "whatsapp_bot_item_menu",
                "ordering": ["orden", "id"],
            },
        ),
        migrations.AddConstraint(
            model_name="itemmenu",
            constraint=models.UniqueConstraint(
                fields=("franja", "nombre"), name="whatsapp_bot_item_menu_unico"
            ),
        ),
    ]
