from datetime import timedelta

from django.core.exceptions import ValidationError
from django.utils import timezone

from apps.pedidos.entrega import separar_destino
from apps.usuarios.models import Usuario

from .models import Notificacion
from .push import programar_push

ROLES_NUEVO_PEDIDO = [Usuario.Rol.ADMINISTRADOR, Usuario.Rol.ENCARGADO_PEDIDOS, Usuario.Rol.COCINERO]
ROLES_PEDIDO_EN_PREPARACION = [Usuario.Rol.COCINERO, Usuario.Rol.ENCARGADO_PEDIDOS, Usuario.Rol.ADMINISTRADOR]
ROLES_PEDIDO_LISTO = [Usuario.Rol.ENCARGADO_PEDIDOS, Usuario.Rol.ADMINISTRADOR]
ROLES_CAMBIO_SALDO = [Usuario.Rol.ADMINISTRADOR, Usuario.Rol.ENCARGADO_PEDIDOS]
ROLES_ERROR_WHATSAPP = [Usuario.Rol.ADMINISTRADOR]
ROLES_TRASPASO_WHATSAPP = [Usuario.Rol.ADMINISTRADOR, Usuario.Rol.ENCARGADO_PEDIDOS]


# Sonido de la campana en vivo, para distinguir de oído qué llegó:
#   «nuevo»    → entró un pedido nuevo.
#   «estado»   → el pedido avanzó o cambió (en preparación, listo, cancelado…).
#   «atencion» → necesita a una persona: pagos y saldos, pide asesor, comprobantes,
#                errores del bot. Todo lo de tipo «otro» es de este grupo.
SONIDO_NUEVO, SONIDO_ESTADO, SONIDO_ATENCION = "nuevo", "estado", "atencion"
_SONIDO_POR_TIPO = {
    Notificacion.Tipo.NUEVO_PEDIDO: SONIDO_NUEVO,
    Notificacion.Tipo.CAMBIO_ESTADO: SONIDO_ESTADO,
    Notificacion.Tipo.SALDO_PENDIENTE: SONIDO_ATENCION,
    Notificacion.Tipo.OTRO: SONIDO_ATENCION,
}


def sonido_de(notificacion) -> str:
    """Grupo de sonido de una notificación (ver arriba). Un tipo desconocido
    suena como atención: es mejor que alguien lo mire."""
    return _SONIDO_POR_TIPO.get(notificacion.tipo, SONIDO_ATENCION)


def _pesos(valor) -> str:
    """$115155.00 → «$115.155» (formato colombiano, sin decimales)."""
    try:
        entero = int(round(float(valor)))
    except (TypeError, ValueError):
        return f"${valor}"
    return "$" + f"{entero:,}".replace(",", ".")


def _recortar(mensaje: str) -> str:
    """`notificacion.mensaje` admite 255 caracteres: un aviso más largo tumbaba
    el guardado (DataError) y el personal se quedaba sin el aviso."""
    limite = Notificacion._meta.get_field("mensaje").max_length
    mensaje = (mensaje or "").strip()
    return mensaje if len(mensaje) <= limite else mensaje[: limite - 1].rstrip() + "…"


def _quien_whatsapp(numero, nombre="") -> str:
    """«1424 · Ana (WhatsApp 57300…)» o, sin nombre, «WhatsApp 57300…». El número
    siempre va: de ahí sale el enlace al chat (ver `destino_notificacion`)."""
    return f"{nombre} (WhatsApp {numero})" if nombre else f"WhatsApp {numero}"


def crear_notificacion(*, usuario, mensaje, tipo, pedido=None):
    mensaje = _recortar(mensaje)
    if not mensaje:
        raise ValidationError("El mensaje de la notificación no puede estar vacío.")
    notificacion = Notificacion.objects.create(
        usuario=usuario,
        pedido=pedido,
        mensaje=mensaje,
        tipo=tipo,
    )
    programar_push([notificacion])
    return notificacion


def marcar_leida(notificacion: Notificacion):
    notificacion.leida = True
    notificacion.save(update_fields=["leida"])
    return notificacion


def marcar_todas_leidas(usuario):
    return Notificacion.objects.filter(usuario=usuario, leida=False).update(leida=True)


def _notificar_roles(*, roles, mensaje, tipo, pedido=None, excluir_usuario=None):
    """Crea una notificación independiente por cada usuario activo de esos roles."""
    mensaje = _recortar(mensaje)
    destinatarios = Usuario.objects.filter(rol__in=roles, is_active=True)
    if excluir_usuario is not None:
        destinatarios = destinatarios.exclude(pk=excluir_usuario.pk)

    notificaciones = [
        Notificacion(usuario=destinatario, pedido=pedido, mensaje=mensaje, tipo=tipo)
        for destinatario in destinatarios.distinct()
    ]
    creadas = Notificacion.objects.bulk_create(notificaciones)
    # Además de la campana de la app, al celular/tablet de cada uno (si activó push).
    programar_push(creadas)
    return creadas


def notificar_nuevo_pedido(pedido):
    mensaje = f"Nuevo pedido #{pedido.pk} de {pedido.cliente}."
    destino = separar_destino(pedido.observaciones)[0]
    if destino:
        mensaje += f" Entregar en: {destino}."
    return _notificar_roles(
        roles=ROLES_NUEVO_PEDIDO,
        mensaje=mensaje,
        tipo=Notificacion.Tipo.NUEVO_PEDIDO,
        pedido=pedido,
        excluir_usuario=pedido.usuario,
    )


def notificar_pedido_en_preparacion(pedido):
    mensaje = f"El pedido #{pedido.pk} pasó a en preparación."
    return _notificar_roles(
        roles=ROLES_PEDIDO_EN_PREPARACION,
        mensaje=mensaje,
        tipo=Notificacion.Tipo.CAMBIO_ESTADO,
        pedido=pedido,
        excluir_usuario=pedido.usuario,
    )


def notificar_pedido_listo(pedido):
    mensaje = f"El pedido #{pedido.pk} está listo."
    return _notificar_roles(
        roles=ROLES_PEDIDO_LISTO,
        mensaje=mensaje,
        tipo=Notificacion.Tipo.CAMBIO_ESTADO,
        pedido=pedido,
        excluir_usuario=pedido.usuario,
    )


def notificar_cliente_ya_aviso(pedido):
    """El pedido esperaba el aviso del cliente y ya lo pueden mandar."""
    return _notificar_roles(
        roles=ROLES_PEDIDO_LISTO,
        mensaje=f"{pedido.cliente.nombre_o_referencia} ya avisó: se puede enviar el pedido #{pedido.pk}.",
        tipo=Notificacion.Tipo.CAMBIO_ESTADO,
        pedido=pedido,
    )


def notificar_pedido_cancelado_por_cliente(pedido, *, tenia_pagos=False):
    """El cliente canceló su pedido por WhatsApp: cocina debe dejar de
    prepararlo y, si ya había pagado, alguien debe revisar la devolución."""
    mensaje = f"El cliente canceló por WhatsApp el pedido #{pedido.pk} ({pedido.cliente})."
    if tenia_pagos:
        mensaje += " Tenía pagos registrados: revisar devolución."
    return _notificar_roles(
        roles=ROLES_PEDIDO_EN_PREPARACION,
        mensaje=mensaje,
        tipo=Notificacion.Tipo.CAMBIO_ESTADO,
        pedido=pedido,
    )


def notificar_correccion_pedido(pedido, texto: str):
    """El cliente pidió un cambio por WhatsApp a un pedido que está en cocina."""
    return _notificar_roles(
        roles=ROLES_PEDIDO_EN_PREPARACION,
        mensaje=f"Cambio en el pedido #{pedido.pk} ({pedido.cliente}): «{texto[:120]}»",
        tipo=Notificacion.Tipo.CAMBIO_ESTADO,
        pedido=pedido,
    )


def notificar_cambio_saldo(cliente, *, pedido=None):
    mensaje = f"Saldo pendiente de {cliente.nombre_o_referencia} ahora es {_pesos(cliente.saldo_pendiente)}."
    return _notificar_roles(
        roles=ROLES_CAMBIO_SALDO,
        mensaje=mensaje,
        tipo=Notificacion.Tipo.SALDO_PENDIENTE,
        pedido=pedido,
    )


def notificar_error_whatsapp(mensaje_whatsapp):
    mensaje = f"Error de WhatsApp con el número {mensaje_whatsapp.numero_telefono}."
    return _notificar_roles(
        roles=ROLES_ERROR_WHATSAPP,
        mensaje=mensaje,
        tipo=Notificacion.Tipo.OTRO,
        pedido=mensaje_whatsapp.pedido,
    )


def notificar_traspaso_whatsapp(*, numero, motivo="", nombre=""):
    """El bot de WhatsApp pasó una conversación a una persona: avisa al personal
    de gestión para que la atienda desde el panel."""
    mensaje = f"{_quien_whatsapp(numero, nombre)} necesita atención."
    if motivo:
        mensaje += f" {motivo}"
    return _notificar_roles(
        roles=ROLES_TRASPASO_WHATSAPP,
        mensaje=mensaje,
        tipo=Notificacion.Tipo.OTRO,
    )


def notificar_pago_reportado(pago_reportado):
    """Un cliente avisó por WhatsApp que ya pagó (Fase 4): avisa al personal de
    gestión para que lo verifique desde «Pagos reportados»."""
    conversacion = pago_reportado.conversacion
    mensaje = f"Pago reportado por {_quien_whatsapp(conversacion.numero, conversacion.etiqueta)}."
    if pago_reportado.valor:
        mensaje += f" {_pesos(pago_reportado.valor)}"
    if pago_reportado.metodo_texto:
        mensaje += f" ({pago_reportado.metodo_texto})"
    if pago_reportado.mensaje_cliente.startswith("[Comprobante enviado como imagen]"):
        mensaje += " Comprobante en imagen."
    elif pago_reportado.mensaje_cliente.startswith("[Comprobante enviado como archivo]"):
        mensaje += " Comprobante en archivo."
    return _notificar_roles(
        roles=ROLES_TRASPASO_WHATSAPP,
        mensaje=mensaje,
        tipo=Notificacion.Tipo.OTRO,
    )


MINUTOS_SIN_REPETIR_AVISO_IMAGEN = 10


def _aviso_sin_repetir(mensaje: str):
    """Si un número manda varios seguidos, no se repite el aviso mientras siga
    uno igual sin leer de los últimos minutos."""
    mensaje = _recortar(mensaje)
    hace_poco = timezone.now() - timedelta(minutes=MINUTOS_SIN_REPETIR_AVISO_IMAGEN)
    if Notificacion.objects.filter(mensaje=mensaje, leida=False, fecha__gte=hace_poco).exists():
        return []
    return _notificar_roles(
        roles=ROLES_TRASPASO_WHATSAPP,
        mensaje=mensaje,
        tipo=Notificacion.Tipo.OTRO,
    )


def notificar_mensaje_bot_apagado(*, numero, nombre=""):
    """El bot está apagado desde Métricas: nadie le responde a este cliente
    hasta que una persona lo atienda en el chat."""
    return _aviso_sin_repetir(
        f"{_quien_whatsapp(numero, nombre)} escribió y el bot está apagado. Atiéndelo en el chat."
    )


def notificar_imagen_whatsapp(*, numero, nombre="", adjunto="imagen"):
    """El cliente mandó una imagen que el bot no pudo tomar como pago reportado
    (la IA no la reconoció, está apagada o falló la descarga). Casi siempre es
    un comprobante: avisa para que una persona la revise en el chat."""
    if adjunto == "archivo":
        detalle = "envió un archivo (¿comprobante?). Revísalo en el chat."
    else:
        detalle = "envió una imagen (¿comprobante?). Revísala en el chat."
    return _aviso_sin_repetir(f"{_quien_whatsapp(numero, nombre)} {detalle}")
