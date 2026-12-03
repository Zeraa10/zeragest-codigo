# Escrita a mano: SOLO crea la tabla de soporte `pagos_cierre_caja`.
# Los modelos de negocio de esta app (MetodoPago, Pago, MovimientoCuenta) son
# managed=False y no se declaran aquí a propósito (apuntan a apps sin
# migraciones). No correr `makemigrations pagos`.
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
            name="CierreCaja",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("fecha", models.DateField(unique=True, verbose_name="fecha")),
                ("base", models.DecimalField(decimal_places=2, default=0, max_digits=12, verbose_name="base inicial")),
                ("efectivo", models.DecimalField(decimal_places=2, default=0, max_digits=12, verbose_name="efectivo recibido")),
                ("vueltas", models.DecimalField(decimal_places=2, default=0, max_digits=12, verbose_name="vueltas entregadas")),
                ("gastos_efectivo", models.DecimalField(decimal_places=2, default=0, max_digits=12, verbose_name="gastos en efectivo")),
                ("esperado", models.DecimalField(decimal_places=2, default=0, max_digits=12, verbose_name="debe haber")),
                ("contado", models.DecimalField(decimal_places=2, default=0, max_digits=12, verbose_name="efectivo contado")),
                ("diferencia", models.DecimalField(decimal_places=2, default=0, max_digits=12, verbose_name="diferencia")),
                ("deja_base", models.DecimalField(decimal_places=2, default=0, max_digits=12, verbose_name="base para el día siguiente")),
                ("total_ingresos", models.DecimalField(decimal_places=2, default=0, max_digits=12, verbose_name="ingresos del día")),
                ("detalle", models.JSONField(blank=True, default=list, verbose_name="por medio de pago")),
                ("observaciones", models.TextField(blank=True, verbose_name="observaciones")),
                ("creado_en", models.DateTimeField(auto_now_add=True, verbose_name="creado en")),
                ("actualizado_en", models.DateTimeField(auto_now=True, verbose_name="actualizado en")),
                ("usuario", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="cierres_caja", to=settings.AUTH_USER_MODEL, verbose_name="cerrado por")),
            ],
            options={
                "verbose_name": "cierre de caja",
                "verbose_name_plural": "cierres de caja",
                "db_table": "pagos_cierre_caja",
                "ordering": ["-fecha"],
            },
        ),
    ]
