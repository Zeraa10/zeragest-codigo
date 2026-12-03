# Escrita a mano: SOLO crea la tabla de soporte `pagos_saldo_a_favor`.
# No correr `makemigrations pagos` (ver 0001_cierre_caja).
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("pagos", "0002_cierre_por_negocio"),
    ]

    operations = [
        migrations.CreateModel(
            name="SaldoAFavor",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("pedido_id", models.BigIntegerField(db_index=True)),
                ("cliente_id", models.BigIntegerField(db_index=True)),
                ("metodo_pago_id", models.BigIntegerField()),
                ("tipo", models.CharField(choices=[("vueltas", "Vueltas"), ("a_favor", "Saldo a favor")], default="vueltas", max_length=20)),
                ("valor", models.DecimalField(decimal_places=2, max_digits=12)),
                ("usado", models.DecimalField(decimal_places=2, default=0, max_digits=12)),
                ("estado", models.CharField(choices=[("pendiente", "Pendiente"), ("saldado", "Saldado"), ("anulado", "Anulado")], db_index=True, default="pendiente", max_length=20)),
                ("nota", models.CharField(blank=True, max_length=200)),
                ("historial", models.TextField(blank=True)),
                ("fecha", models.DateTimeField(auto_now_add=True)),
                ("creado_por", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
            ],
            options={
                "verbose_name": "saldo a favor",
                "verbose_name_plural": "saldos a favor",
                "db_table": "pagos_saldo_a_favor",
                "ordering": ["-fecha"],
            },
        ),
    ]
