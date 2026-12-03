# Escrita a mano: SOLO toca la tabla de soporte `pagos_cierre_caja`.
# No correr `makemigrations pagos` (ver 0001_cierre_caja).
# Lo que hace falta para el cierre desde el 6 de noviembre de 2026: dónde quedó lo
# vendido, los gastos sacados de la base, las vueltas reservadas y el cuadre forzado.
from django.db import migrations, models


def _monto(nombre):
    return models.DecimalField(decimal_places=2, default=0, max_digits=12, verbose_name=nombre)


class Migration(migrations.Migration):

    dependencies = [
        ("pagos", "0004_saldo_a_favor_entregado"),
    ]

    operations = [
        migrations.AddField(
            model_name="cierrecaja",
            name="metodo",
            field=models.CharField(
                choices=[("anterior", "Anterior"), ("nuevo", "Nuevo")],
                default="anterior", max_length=20, verbose_name="método de cálculo",
            ),
        ),
        migrations.AddField("cierrecaja", "vendido", _monto("vendido")),
        migrations.AddField("cierrecaja", "a_cuenta", _monto("a cuenta acumulada")),
        migrations.AddField("cierrecaja", "sin_pagar", _monto("sin pagar")),
        migrations.AddField("cierrecaja", "otros_cobros", _monto("cobros que no son ventas del día")),
        migrations.AddField("cierrecaja", "gastos_base", _monto("gastos sacados de la base")),
        migrations.AddField("cierrecaja", "vueltas_pendientes", _monto("vueltas por devolver")),
        migrations.AddField(
            model_name="cierrecaja",
            name="forzado",
            field=models.BooleanField(default=False, verbose_name="cuadre forzado"),
        ),
        migrations.AddField(
            model_name="cierrecaja",
            name="diferencia_original",
            field=models.DecimalField(
                blank=True, decimal_places=2, max_digits=12, null=True,
                verbose_name="diferencia antes de forzar",
            ),
        ),
    ]
