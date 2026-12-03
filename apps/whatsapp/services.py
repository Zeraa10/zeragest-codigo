from django.core.exceptions import ValidationError

from .models import MensajeWhatsApp


def registrar_mensaje(*, numero_telefono, mensaje, tipo, cliente=None, pedido=None):
    numero_telefono = numero_telefono.strip()
    mensaje = mensaje.strip()
    if not numero_telefono:
        raise ValidationError("El número de teléfono es obligatorio.")
    if not mensaje:
        raise ValidationError("El mensaje no puede estar vacío.")

    estado_atencion = (
        MensajeWhatsApp.EstadoAtencion.ATENDIDO
        if tipo in (MensajeWhatsApp.Tipo.SALIENTE, MensajeWhatsApp.Tipo.AUTOMATICO)
        else MensajeWhatsApp.EstadoAtencion.PENDIENTE
    )

    registro = MensajeWhatsApp.objects.create(
        cliente=cliente,
        numero_telefono=numero_telefono,
        mensaje=mensaje,
        tipo=tipo,
        estado_atencion=estado_atencion,
        pedido=pedido,
    )
    # Se le respondió (el bot o una persona): lo que había escrito antes ya
    # quedó atendido.
    if estado_atencion == MensajeWhatsApp.EstadoAtencion.ATENDIDO:
        marcar_atendidos(numero_telefono=numero_telefono, hasta=registro.fecha)
    return registro


def marcar_atendidos(*, numero_telefono=None, hasta=None):
    """Pasa a «atendido» los mensajes entrantes pendientes (de un número, o de
    todos si no se indica) hasta la fecha dada. Devuelve cuántos cambiaron.

    Se usa al responder, al abrir el chat en el panel (como «leído») y con el
    botón «Marcar todo como atendido»."""
    pendientes = MensajeWhatsApp.objects.filter(
        tipo=MensajeWhatsApp.Tipo.ENTRANTE,
        estado_atencion=MensajeWhatsApp.EstadoAtencion.PENDIENTE,
    )
    if numero_telefono:
        pendientes = pendientes.filter(numero_telefono=numero_telefono)
    if hasta is not None:
        pendientes = pendientes.filter(fecha__lte=hasta)
    return pendientes.update(estado_atencion=MensajeWhatsApp.EstadoAtencion.ATENDIDO)


