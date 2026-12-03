# Escrita a mano: SOLO crea las tablas de soporte del histórico cargado desde
# Excel (reportes_lote_historico, reportes_venta_historica,
# reportes_gasto_historico). No toca tablas de negocio ni vistas PostgreSQL.
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    initial = True

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="LoteHistorico",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("archivo", models.CharField(max_length=255, verbose_name="archivo")),
                ("desde", models.DateField(verbose_name="desde")),
                ("hasta", models.DateField(verbose_name="hasta")),
                ("total_ventas", models.DecimalField(decimal_places=2, default=0, max_digits=14, verbose_name="total ventas")),
                ("total_gastos", models.DecimalField(decimal_places=2, default=0, max_digits=14, verbose_name="total gastos")),
                ("estado", models.CharField(choices=[("activo", "Activo"), ("anulado", "Anulado")], default="activo", max_length=10, verbose_name="estado")),
                ("creado_en", models.DateTimeField(auto_now_add=True, verbose_name="cargado en")),
                ("anulado_en", models.DateTimeField(blank=True, null=True, verbose_name="anulado en")),
                ("usuario", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="lotes_historicos", to=settings.AUTH_USER_MODEL, verbose_name="cargado por")),
            ],
            options={
                "verbose_name": "lote histórico",
                "verbose_name_plural": "lotes históricos",
                "db_table": "reportes_lote_historico",
                "ordering": ["-creado_en"],
            },
        ),
        migrations.CreateModel(
            name="VentaHistorica",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("fecha", models.DateField(verbose_name="fecha")),
                ("metodo_pago_id", models.BigIntegerField(verbose_name="id del método de pago")),
                ("metodo_nombre", models.CharField(max_length=60, verbose_name="medio de pago")),
                ("valor", models.DecimalField(decimal_places=2, max_digits=12, verbose_name="valor")),
                ("lote", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="ventas", to="reportes.lotehistorico", verbose_name="lote")),
            ],
            options={
                "verbose_name": "venta histórica",
                "verbose_name_plural": "ventas históricas",
                "db_table": "reportes_venta_historica",
                "ordering": ["fecha", "metodo_nombre"],
                "indexes": [models.Index(fields=["fecha"], name="reportes_vh_fecha_idx")],
            },
        ),
        migrations.CreateModel(
            name="GastoHistorico",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("fecha", models.DateField(verbose_name="fecha")),
                ("concepto", models.CharField(max_length=150, verbose_name="concepto")),
                ("categoria_gasto_id", models.BigIntegerField(blank=True, null=True, verbose_name="id de la categoría")),
                ("categoria_nombre", models.CharField(blank=True, max_length=60, verbose_name="categoría")),
                ("valor", models.DecimalField(decimal_places=2, max_digits=12, verbose_name="valor")),
                ("lote", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="gastos", to="reportes.lotehistorico", verbose_name="lote")),
            ],
            options={
                "verbose_name": "gasto histórico",
                "verbose_name_plural": "gastos históricos",
                "db_table": "reportes_gasto_historico",
                "ordering": ["fecha", "id"],
                "indexes": [models.Index(fields=["fecha"], name="reportes_gh_fecha_idx")],
            },
        ),
    ]
