"""Extracto simplificado de apps/pedidos/services.py (ZeraGest).

Toda venta pasa por este servicio, venga del mostrador, de la pantalla de
pedidos o del bot de WhatsApp. Reglas que garantiza:

- subtotal = cantidad × precio_unitario, y total = suma de subtotales.
- El precio SIEMPRE sale de la base de datos (nunca del navegador ni de la IA).
- Solo se venden productos activos y disponibles, a clientes activos.
- Todo ocurre en una transacción: o se crea el pedido completo, o nada.
- Las notificaciones salen solo si la transacción hace commit.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction

from apps.clientes.models import Cliente
from apps.notificaciones.services import notificar_nuevo_pedido
from apps.pagos.models import MetodoPago
from apps.productos.models import Producto
from apps.productos.services import validar_producto_vendible

from .models import DetallePedido, Pedido


def _notificar_tras_commit(funcion, *args, **kwargs):
    """Si el pedido se revierte, no se notifica; si la notificación falla,
    no se revierte el pedido."""
    transaction.on_commit(lambda: funcion(*args, **kwargs))


@transaction.atomic
def crear_pedido(*, cliente, usuario=None, items, origen=Pedido.Origen.PRESENCIAL,
                 observaciones="", metodo_pago=None):
    """items: [{"producto_id": int, "cantidad": int, "observaciones": str}, ...]"""
    if not items:
        raise ValidationError("El pedido debe tener al menos un producto.")
    if metodo_pago is not None and metodo_pago.estado != MetodoPago.Estado.ACTIVO:
        raise ValidationError("El medio de pago elegido no está activo.")

    # Bloquea la fila del cliente: dos pedidos simultáneos del mismo cliente
    # no pueden leer y escribir su saldo al mismo tiempo.
    cliente = Cliente.objects.select_for_update().get(pk=cliente.pk)
    if cliente.estado != Cliente.Estado.ACTIVO:
        raise ValidationError("No se puede crear un pedido para un cliente inactivo.")

    # Líneas con el mismo producto y la misma nota se agrupan sumando cantidades.
    agrupados = {}
    for item in items:
        cantidad = item.get("cantidad", 0)
        if cantidad <= 0:
            raise ValidationError("La cantidad de cada producto debe ser mayor a cero.")
        try:
            producto = Producto.objects.select_related("categoria").get(pk=item["producto_id"])
        except Producto.DoesNotExist:
            raise ValidationError(f"El producto con id {item['producto_id']} no existe.")
        validar_producto_vendible(producto)  # activo, disponible y no agotado hoy

        nota = (item.get("observaciones") or "").strip()
        grupo = agrupados.setdefault((producto.id, nota), {"producto": producto, "cantidad": 0, "nota": nota})
        grupo["cantidad"] += cantidad

    pedido = Pedido.objects.create(
        cliente=cliente, usuario=usuario, origen=origen, observaciones=observaciones,
        estado=Pedido.Estado.RECIBIDO, total=Decimal("0"), metodo_pago=metodo_pago,
    )

    # Clientes con acuerdo pagan menos en ciertos productos (regla del negocio,
    # calculada aquí y en ningún otro lugar).
    precios_acuerdo = precios_con_acuerdo(cliente) if cliente.tiene_acuerdo else {}

    total = Decimal("0")
    detalles = []
    for grupo in agrupados.values():
        producto, cantidad = grupo["producto"], grupo["cantidad"]
        precio_unitario = precios_acuerdo.get(producto.id, producto.precio)
        subtotal = precio_unitario * cantidad
        detalles.append(DetallePedido(
            pedido=pedido, producto=producto, cantidad=cantidad,
            precio_unitario=precio_unitario, subtotal=subtotal, observaciones=grupo["nota"],
        ))
        total += subtotal

    DetallePedido.objects.bulk_create(detalles)
    pedido.total = total
    pedido.save(update_fields=["total"])

    _notificar_tras_commit(notificar_nuevo_pedido, pedido)  # cocina + campana + push
    return pedido


def precios_con_acuerdo(cliente) -> dict[int, Decimal]:
    """{producto_id: precio rebajado}. Omitido en el extracto."""
    ...
