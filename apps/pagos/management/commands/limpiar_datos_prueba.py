"""Deja la base en cero antes de arrancar con datos reales.

    python manage.py limpiar_datos_prueba              # solo muestra qué borraría
    python manage.py limpiar_datos_prueba --confirmar  # borra (pide escribir la frase)

Borra los MOVIMIENTOS de prueba (pedidos, pagos, cuentas, clientes, productos,
gastos, chats del bot, notificaciones, cierres de caja, histórico) y reinicia
la numeración para que el primer pedido real sea el #1. Borra los usuarios que
no son administradores.

Conserva la CONFIGURACIÓN: franjas, ítems del menú (sin su producto), menús
del día, sabores, ajustes del bot, métodos de pago, categorías de productos y
los administradores. Las categorías de gasto quedan en las fijas
(`apps/gastos/categorias.py`): borra las demás y crea las que falten.

Es irreversible: hacer antes un backup (`./deploy/backup.sh` en la VM).
"""
from axes.models import AccessAttempt, AccessAttemptExpiration, AccessFailureLog, AccessLog
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import Q

from apps.clientes.models import Cliente
from apps.gastos.categorias import NOMBRES_FIJOS
from apps.gastos.models import CategoriaGasto, Gasto, GastoPorcion
from apps.gastos.services import asegurar_categorias_fijas
from apps.notificaciones.models import Notificacion
from apps.pagos.models import CierreCaja, MovimientoCuenta, Pago, SaldoAFavor
from apps.pedidos.models import DetallePedido, Pedido
from apps.productos.models import Producto
from apps.reportes.models import GastoHistorico, LoteHistorico, VentaHistorica
from apps.usuarios.models import Usuario
from apps.whatsapp.models import MensajeWhatsApp
from apps.whatsapp_bot.models import (
    BorradorPedido,
    Conversacion,
    Envio,
    EventoWhatsApp,
    ItemMenu,
    LlamadaIA,
    MenuDia,
    PagoReportado,
)

FRASE = "BORRAR DATOS DE PRUEBA"

# Se vacían en un solo TRUNCATE (sin CASCADE: si alguna otra tabla los
# referenciara, PostgreSQL se niega y no se borra nada).
MODELOS_A_VACIAR = [
    DetallePedido,
    MovimientoCuenta,
    Pago,
    MensajeWhatsApp,
    Notificacion,
    Pedido,
    Cliente,
    Producto,
    GastoPorcion,
    Gasto,
    CierreCaja,
    SaldoAFavor,
    PagoReportado,
    BorradorPedido,
    LlamadaIA,
    Envio,
    EventoWhatsApp,
    Conversacion,
    VentaHistorica,
    GastoHistorico,
    LoteHistorico,
    AccessAttemptExpiration,
    AccessAttempt,
    AccessFailureLog,
    AccessLog,
]


def usuarios_a_borrar():
    return Usuario.objects.exclude(Q(is_superuser=True) | Q(rol=Usuario.Rol.ADMINISTRADOR))


def conteos():
    """[(tabla, filas)] de lo que se vaciaría. Solo lectura."""
    filas = [(m._meta.db_table, m.objects.count()) for m in MODELOS_A_VACIAR]
    filas.append(("usuarios_usuario (no administradores)", usuarios_a_borrar().count()))
    filas.append(("whatsapp_bot_item_menu (se quita el producto)", ItemMenu.objects.exclude(producto_id=None).count()))
    filas.append(("categoria_gasto (no fijas)", CategoriaGasto.objects.exclude(nombre__in=NOMBRES_FIJOS).count()))
    return filas


def _quitar_productos_de_especiales():
    """Los especiales guardados en los menús del día copian el `producto_id`;
    con la numeración reiniciada apuntarían a otro producto."""
    n = 0
    for menu in MenuDia.objects.exclude(especiales=[]):
        menu.especiales = [{**e, "producto_id": None} for e in menu.especiales]
        menu.save(update_fields=["especiales"])
        n += 1
    return n


@transaction.atomic
def limpiar():
    tablas = ", ".join(connection.ops.quote_name(m._meta.db_table) for m in MODELOS_A_VACIAR)
    with connection.cursor() as cur:
        cur.execute(f"TRUNCATE {tablas} RESTART IDENTITY")
    items = ItemMenu.objects.exclude(producto_id=None).update(producto_id=None)
    menus = _quitar_productos_de_especiales()
    usuarios, _detalle = usuarios_a_borrar().delete()
    # Gastos ya vacíos: quedan solo las categorías fijas (apps/gastos/categorias.py).
    CategoriaGasto.objects.exclude(nombre__in=NOMBRES_FIJOS).delete()
    categorias = asegurar_categorias_fijas()
    return {"items_menu": items, "menus_dia": menus, "usuarios": usuarios, "categorias_creadas": categorias}


class Command(BaseCommand):
    help = "Borra los datos de prueba y deja la configuración (ver el docstring)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--confirmar", action="store_true", help="Borra de verdad (pide escribir la frase)."
        )

    def handle(self, *args, **opciones):
        self.stdout.write("Se vaciará (y la numeración vuelve a empezar en 1):\n")
        total = 0
        for tabla, n in conteos():
            total += n
            self.stdout.write(f"  {n:>7}  {tabla}")
        admins = Usuario.objects.filter(Q(is_superuser=True) | Q(rol=Usuario.Rol.ADMINISTRADOR))
        self.stdout.write(
            "\nSe conservan los administradores: "
            + (", ".join(admins.values_list("username", flat=True)) or "(ninguno)")
        )

        if not opciones["confirmar"]:
            self.stdout.write(self.style.WARNING("\nVista previa: no se borró nada. Para borrar: --confirmar"))
            return
        if not admins.exists():
            raise CommandError("No hay ningún administrador: no podrías volver a entrar. No se borró nada.")

        self.stdout.write(self.style.WARNING(f"\nEsto NO se puede deshacer. ¿Hiciste el backup?\nEscribe «{FRASE}»:"))
        if input("> ").strip() != FRASE:
            raise CommandError("La frase no coincide. No se borró nada.")

        resultado = limpiar()
        self.stdout.write(self.style.SUCCESS(
            f"Listo. Ítems del menú sin producto: {resultado['items_menu']}; "
            f"menús del día ajustados: {resultado['menus_dia']}; "
            f"usuarios borrados: {resultado['usuarios']}; "
            f"categorías de gasto fijas creadas: {resultado['categorias_creadas']}."
        ))
        self.stdout.write(
            "Siguiente: subir los productos reales y enlazarlos en WhatsApp → Franjas → Productos."
        )
