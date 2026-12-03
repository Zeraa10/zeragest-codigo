"""Convierte los `MenuDia` con campos fijos (menu_1_*, menu_2_*, sopa_*) al
modelo nuevo: renglones `ItemMenu` por franja + `MenuDia.contenido` por ítem.

No toca la tabla de negocio `producto`: el enlace (`producto_id`) lo hace luego
el comando `wa_menu_bootstrap`.
"""
from decimal import Decimal

from django.db import migrations

DEFECTOS = {"Menú 1": Decimal("14000"), "Menú 2": Decimal("14000"), "Sopa sola": Decimal("4000")}


def _ultimo_menudia(MenuDia, franja):
    return MenuDia.objects.filter(franja=franja).order_by("-fecha").first()


def adelante(apps, schema_editor):
    Franja = apps.get_model("whatsapp_bot", "Franja")
    ItemMenu = apps.get_model("whatsapp_bot", "ItemMenu")
    MenuDia = apps.get_model("whatsapp_bot", "MenuDia")

    for franja in Franja.objects.filter(tipo="menu"):
        ref = _ultimo_menudia(MenuDia, franja)
        precios = {
            "Menú 1": (ref.menu_1_precio if ref and ref.menu_1_precio else DEFECTOS["Menú 1"]),
            "Menú 2": (ref.menu_2_precio if ref and ref.menu_2_precio else DEFECTOS["Menú 2"]),
            "Sopa sola": (ref.sopa_precio if ref and ref.sopa_precio else DEFECTOS["Sopa sola"]),
        }
        items = {}
        for i, nombre in enumerate(["Menú 1", "Menú 2", "Sopa sola"], start=1):
            items[nombre], _ = ItemMenu.objects.get_or_create(
                franja=franja,
                nombre=nombre,
                defaults={
                    "precio": precios[nombre],
                    "opcional": nombre == "Sopa sola",
                    "orden": i,
                    "activo": True,
                },
            )

        for md in MenuDia.objects.filter(franja=franja):
            contenido = {
                str(items["Menú 1"].pk): {"texto": md.menu_1_texto or "", "incluir": True},
                str(items["Menú 2"].pk): {"texto": md.menu_2_texto or "", "incluir": True},
            }
            if md.sopa_precio:
                contenido[str(items["Sopa sola"].pk)] = {"texto": "", "incluir": True}
            md.contenido = contenido
            md.especiales = [
                {
                    "nombre": (e.get("nombre") or "").strip(),
                    "precio": e.get("precio") or 0,
                    "producto_id": e.get("producto_id"),
                }
                for e in (md.especiales or [])
                if (e.get("nombre") or "").strip()
            ]
            md.save(update_fields=["contenido", "especiales"])


def atras(apps, schema_editor):
    # La vuelta atrás recupera los textos; los precios quedan en los ItemMenu.
    ItemMenu = apps.get_model("whatsapp_bot", "ItemMenu")
    MenuDia = apps.get_model("whatsapp_bot", "MenuDia")
    for md in MenuDia.objects.all():
        cont = md.contenido or {}
        por_nombre = {i.nombre: i for i in ItemMenu.objects.filter(franja=md.franja)}
        for nombre, campo in (("Menú 1", "menu_1_texto"), ("Menú 2", "menu_2_texto")):
            item = por_nombre.get(nombre)
            if item and str(item.pk) in cont:
                setattr(md, campo, cont[str(item.pk)].get("texto", ""))
        md.save()


class Migration(migrations.Migration):

    dependencies = [
        ("whatsapp_bot", "0010_itemmenu_franja_imagen_menudia_contenido"),
    ]

    operations = [migrations.RunPython(adelante, atras)]
