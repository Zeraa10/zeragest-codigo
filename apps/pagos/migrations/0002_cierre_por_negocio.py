# Escrita a mano: SOLO toca la tabla de soporte `pagos_cierre_caja`.
# No correr `makemigrations pagos` (ver 0001_cierre_caja).
# Un cierre por día y por negocio; los que ya existen quedan del restaurante.
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("pagos", "0001_cierre_caja"),
    ]

    operations = [
        migrations.AddField(
            model_name="cierrecaja",
            name="negocio",
            field=models.CharField(
                choices=[("restaurante", "Restaurante"), ("rapidas", "Comidas rápidas")],
                default="restaurante", max_length=20, verbose_name="negocio",
            ),
        ),
        migrations.AlterField(
            model_name="cierrecaja",
            name="fecha",
            field=models.DateField(verbose_name="fecha"),
        ),
        migrations.AddConstraint(
            model_name="cierrecaja",
            constraint=models.UniqueConstraint(
                fields=("fecha", "negocio"), name="pagos_cierre_una_vez_por_dia_y_negocio"
            ),
        ),
    ]
