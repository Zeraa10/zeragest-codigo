"""Extracto de apps/pedidos/services.py (ZeraGest).

Problema real en hora pico: dos tablets de cocina (o un doble toque) marcaban
«Listo» casi al mismo tiempo y el pedido saltaba a «Entregado» sin haber salido.

Solución: la pantalla envía el estado que estaba VIENDO (`desde`). El servicio
bloquea la fila con SELECT ... FOR UPDATE y compara contra ese estado; si otra
persona ya lo cambió, no hace nada y avisa. Además, solo se puede avanzar un
paso a la vez.
"""
from django.core.exceptions import ValidationError
from django.db import transaction

from .models import Pedido

ESTADOS_ORDEN = [
    Pedido.Estado.RECIBIDO,
    Pedido.Estado.EN_PREPARACION,
    Pedido.Estado.LISTO,
    Pedido.Estado.ENTREGADO,
]


class EstadoDesactualizado(ValidationError):
    """El pedido ya no está en el estado que vio quien tocó el botón."""


@transaction.atomic
def cambiar_estado(pedido, nuevo_estado, *, desde=None):
    pedido = Pedido.objects.select_for_update().get(pk=pedido.pk)

    if desde is not None and pedido.estado != desde:
        raise EstadoDesactualizado(
            f"El pedido #{pedido.pk} ya está «{pedido.get_estado_display()}»; no se cambió."
        )

    if pedido.estado == Pedido.Estado.CANCELADO:
        raise ValidationError("El pedido ya está cancelado; no admite más cambios de estado.")

    if nuevo_estado == Pedido.Estado.CANCELADO:
        if pedido.estado == Pedido.Estado.ENTREGADO:
            raise ValidationError("Un pedido entregado no se cancela; requiere un ajuste aparte.")
        return _cancelar_pedido(pedido)  # revierte cargos a cuenta en la misma transacción

    indice_actual = ESTADOS_ORDEN.index(pedido.estado)
    if nuevo_estado not in ESTADOS_ORDEN or ESTADOS_ORDEN.index(nuevo_estado) != indice_actual + 1:
        raise ValidationError("Solo se puede avanzar un paso a la vez.")

    pedido.estado = nuevo_estado
    pedido.save(update_fields=["estado"])

    if nuevo_estado == Pedido.Estado.LISTO:
        # Aviso al cliente por WhatsApp, solo si el cambio quedó guardado.
        transaction.on_commit(lambda: avisar_en_camino_por_whatsapp(pedido))

    return pedido


# --- Prueba que lo respalda (extracto de apps/pedidos/tests.py) ---
#
# def test_desde_distinto_no_toca_el_pedido(self):
#     """Dos pantallas: la segunda vio «Recibido» pero ya está «En preparación»."""
#     pedido = _pedido(estado=E.EN_PREPARACION)
#     ...
#     with self.assertRaises(services.EstadoDesactualizado):
#         services.cambiar_estado(pedido, E.EN_PREPARACION, desde=E.RECIBIDO)
#     self.assertEqual(pedido.estado, E.EN_PREPARACION)
#     pedido.save.assert_not_called()                  # no se tocó
