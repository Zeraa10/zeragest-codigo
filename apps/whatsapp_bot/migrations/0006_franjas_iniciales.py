from django.db import migrations

ENCABEZADO = (
    "Buenos días 🥙 El menú de hoy es el siguiente:\n"
    "(Los domicilios salen a partir de las *12:30 pm*)"
)
ESPECIALES_NOTA = (
    "Acompañados de papa a la francesa, arroz y jugo 🥤 "
    "(los especiales no llevan sopa)."
)
NOTA_PIE = (
    "🟢 *Pagos por Nequi al 3009876543* — envía el comprobante 🧾 con el número "
    "de apartamento.\n"
    "🟣 El jugo 🥤 y la ensalada 🥗 son acompañantes, no tienen cambio."
)

FRANJAS = [
    {
        "clave": "desayuno", "nombre": "Desayunos", "dias": "0123456",
        "hora_inicio": "08:00", "hora_fin": "10:00", "tipo": "imagen",
        "mensaje_imagen": "Este es el menú de desayunos de hoy 🍳", "orden": 1,
    },
    {
        "clave": "almuerzo", "nombre": "Almuerzos", "dias": "012345",
        "hora_inicio": "12:30", "hora_fin": "16:00", "tipo": "menu",
        "encabezado": ENCABEZADO, "especiales_nota": ESPECIALES_NOTA,
        "nota_pie": NOTA_PIE, "orden": 2,
    },
    {
        "clave": "rapida", "nombre": "Comidas rápidas", "dias": "456",
        "hora_inicio": "18:00", "hora_fin": "22:00", "tipo": "imagen",
        "mensaje_imagen": "Este es el menú de comidas rápidas 🍔", "orden": 3,
    },
]


def crear_franjas(apps, schema_editor):
    Franja = apps.get_model("whatsapp_bot", "Franja")
    for datos in FRANJAS:
        Franja.objects.get_or_create(clave=datos["clave"], defaults=datos)


def borrar_franjas(apps, schema_editor):
    Franja = apps.get_model("whatsapp_bot", "Franja")
    Franja.objects.filter(clave__in=[f["clave"] for f in FRANJAS]).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("whatsapp_bot", "0005_franja_menudia"),
    ]

    operations = [
        migrations.RunPython(crear_franjas, borrar_franjas),
    ]
