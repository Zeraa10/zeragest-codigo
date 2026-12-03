# Escrita a mano: SOLO toca la tabla de soporte `pagos_saldo_a_favor`.
# No correr `makemigrations pagos` (ver 0001_cierre_caja).
# Cuánto se entregó y cuándo: el cierre de caja de ese día lo explica.
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("pagos", "0003_saldo_a_favor"),
    ]

    operations = [
        migrations.AddField(
            model_name="saldoafavor",
            name="entregado",
            field=models.DecimalField(decimal_places=2, default=0, max_digits=12),
        ),
        migrations.AddField(
            model_name="saldoafavor",
            name="entregado_en",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
