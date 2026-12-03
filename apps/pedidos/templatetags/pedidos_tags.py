from django import template

from apps.pagos.caja import leer_pago_dividido
from apps.preferencias.constantes import MONEDA_DEFECTO, formatear_dinero
from apps.pedidos.entrega import separar_destino, separar_entrega

register = template.Library()

# Mapea el estado de un pedido a un sufijo de clase CSS (badge--X, punto--X).
_CLASES_ESTADO = {
    "recibido": "info",
    "en_preparacion": "aviso",
    "listo": "acento",
    "entregado": "exito",
    "cancelado": "error",
}


@register.filter
def clase_estado_pedido(estado):
    return _CLASES_ESTADO.get(estado, "neutro")


@register.filter
def entrega(observaciones):
    """«Antes de las 12:00 p. m.» si el pedido trae hora de entrega; si no, ""."""
    return separar_entrega(observaciones)[0]


@register.filter
def sin_entrega(observaciones):
    """La nota del pedido sin las líneas de entrega y destino (se muestran aparte)."""
    return separar_destino(separar_entrega(observaciones)[1])[1]


@register.filter
def pago_dividido(observaciones, codigo=MONEDA_DEFECTO):
    """«$17.000 Nequi + $1.000 Efectivo» si se paga por dos medios; si no, ""."""
    partes = leer_pago_dividido(observaciones)
    if not partes:
        return ""
    return " + ".join(f"{formatear_dinero(valor, codigo)} {nombre}" for nombre, valor in partes)


@register.filter
def destino(observaciones):
    """«1502» si el pedido va a otro apartamento distinto al del cliente; si no, ""."""
    return separar_destino(observaciones)[0]
