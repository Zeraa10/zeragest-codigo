"""Enlaza los renglones del menú (`ItemMenu`) y los especiales con productos del
catálogo. Se ejecuta una vez, después de migrar. Es idempotente.

    python manage.py wa_menu_bootstrap
"""
from django.core.management.base import BaseCommand
from django.db import transaction

from apps.whatsapp_bot import services
from apps.whatsapp_bot.models import Franja, MenuDia


class Command(BaseCommand):
    help = "Crea/enlaza los productos de los menús del día y sus especiales."

    def handle(self, *args, **options):
        creados = enlazados = 0

        with transaction.atomic():
            for franja in Franja.objects.filter(tipo=Franja.Tipo.MENU):
                for item in franja.items_menu.all():
                    if item.producto_id:
                        continue
                    pid = services.crear_producto_catalogo(
                        nombre=item.nombre,
                        precio=item.precio,
                        categoria=services.CATEGORIA_CASEROS,
                    )
                    if pid:
                        item.producto_id = pid
                        item.save(update_fields=["producto_id"])
                        enlazados += 1
                        self.stdout.write(f"  {franja.nombre} · {item.nombre} → producto {pid}")

            for md in MenuDia.objects.all():
                nuevos = []
                cambio = False
                for e in md.especiales or []:
                    if e.get("producto_id"):
                        nuevos.append(e)
                        continue
                    pid = services.crear_producto_catalogo(
                        nombre=e.get("nombre", ""),
                        precio=e.get("precio") or 0,
                        categoria=services.CATEGORIA_ESPECIALES,
                    )
                    nuevos.append({**e, "producto_id": pid})
                    cambio = cambio or bool(pid)
                    if pid:
                        creados += 1
                if cambio:
                    md.especiales = nuevos
                    md.save(update_fields=["especiales"])

        self.stdout.write(
            self.style.SUCCESS(
                f"Listo. Ítems enlazados: {enlazados}. Especiales enlazados: {creados}."
            )
        )
