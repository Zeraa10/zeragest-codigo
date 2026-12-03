import datetime

from django.db import migrations

# El encabezado sembrado en 0006 llevaba la línea de domicilios pegada. Ahora la
# hora es un campo, así que el encabezado queda solo con el saludo.
ENCABEZADO_NUEVO = "Buenos días 🥙 El menú de hoy es el siguiente:"
ENCABEZADO_VIEJO = (
    "Buenos días 🥙 El menú de hoy es el siguiente:\n"
    "(Los domicilios salen a partir de las *12:30 pm*)"
)


def ajustar(apps, schema_editor):
    Franja = apps.get_model("whatsapp_bot", "Franja")
    try:
        almuerzo = Franja.objects.get(clave="almuerzo")
    except Franja.DoesNotExist:
        return
    if almuerzo.hora_domicilios is None:
        almuerzo.hora_domicilios = datetime.time(12, 30)
    # Solo limpio el encabezado si nadie lo ha personalizado.
    if almuerzo.encabezado.strip() == ENCABEZADO_VIEJO:
        almuerzo.encabezado = ENCABEZADO_NUEVO
    almuerzo.save(update_fields=["hora_domicilios", "encabezado"])


def revertir(apps, schema_editor):
    Franja = apps.get_model("whatsapp_bot", "Franja")
    Franja.objects.filter(clave="almuerzo", encabezado=ENCABEZADO_NUEVO).update(
        encabezado=ENCABEZADO_VIEJO, hora_domicilios=None
    )


class Migration(migrations.Migration):

    dependencies = [
        ("whatsapp_bot", "0007_domicilios_imagen_ajuste"),
    ]

    operations = [
        migrations.RunPython(ajustar, revertir),
    ]
