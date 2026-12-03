"""Da por cuadrado un día antes de empezar el cierre nuevo.

    python manage.py forzar_cuadre_corte --fecha 2026-11-05              # solo muestra
    python manage.py forzar_cuadre_corte --fecha 2026-11-05 --confirmar  # lo aplica

La diferencia queda en cero y la real se conserva en `diferencia_original`. Se
aplica a los cierres guardados de ese día. Si el restaurante no cerró, hay que
indicar `--contado` (y si hace falta `--base` y `--deja-base`).

También muestra las vueltas por devolver, que deben quedarse en la caja: desde el
cierre nuevo, «debe haber» las incluye.
"""
from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from apps.pagos.caja import _vueltas_pendientes, es_cierre_anterior, forzar_cuadre, ids_metodos_efectivo
from apps.pagos.models import CierreCaja
from apps.pagos.negocios import OPCIONES, RESTAURANTE


class Command(BaseCommand):
    help = "Deja en cero la diferencia de un día anterior al cierre nuevo (ver el docstring)."

    def add_arguments(self, parser):
        parser.add_argument("--fecha", type=date.fromisoformat, required=True, help="AAAA-MM-DD")
        parser.add_argument("--contado", type=Decimal, help="Efectivo contado, si el restaurante no cerró.")
        parser.add_argument("--base", type=Decimal, help="Base con la que abrió, si no cerró.")
        parser.add_argument("--deja-base", type=Decimal, help="Base que dejó para mañana, si no cerró.")
        parser.add_argument("--confirmar", action="store_true", help="Aplica el cambio.")

    def handle(self, *args, **op):
        dia = op["fecha"]
        if not es_cierre_anterior(dia):
            raise CommandError("Solo se fuerzan días anteriores al cierre nuevo.")

        ids_efectivo = ids_metodos_efectivo()
        for negocio, nombre in OPCIONES:
            cierre = CierreCaja.objects.filter(fecha=dia, negocio=negocio).first()
            vueltas = _vueltas_pendientes(dia, ids_efectivo, negocio)
            self.stdout.write(f"\n{nombre}: dejar en la caja ${vueltas:,.0f} de vueltas por devolver.")
            if cierre is None and negocio != RESTAURANTE:
                self.stdout.write("  Sin cierre ese día: no se cambia nada.")
                continue
            if cierre is None and op["contado"] is None:
                raise CommandError("El restaurante no tiene cierre ese día: indica --contado.")
            if cierre is not None and cierre.forzado:
                self.stdout.write("  Ya estaba forzado: no se cambia nada.")
                continue
            if cierre is not None:
                self.stdout.write(
                    f"  Contado ${cierre.contado:,.0f}; diferencia ${cierre.diferencia:,.0f} → $0."
                )
            else:
                self.stdout.write(f"  Se crea el cierre con contado ${op['contado']:,.0f}; diferencia $0.")
            if not op["confirmar"]:
                continue
            datos = {}
            if cierre is None:
                datos = {"contado": op["contado"], "base": op["base"], "deja_base": op["deja_base"]}
            try:
                forzar_cuadre(dia=dia, negocio=negocio, **datos)
            except ValidationError as exc:
                raise CommandError(" ".join(exc.messages)) from exc
            self.stdout.write(self.style.SUCCESS("  Hecho."))

        if not op["confirmar"]:
            self.stdout.write(self.style.WARNING("\nVista previa: no se cambió nada. Para aplicarlo: --confirmar"))
