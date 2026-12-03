"""
Monitoreo de errores sin servicios externos.

- `AlertaAdminsHandler`: handler de `logging`. Todo ERROR de `django.request`
  (un 500) o de `zeragest` (p. ej. el worker de WhatsApp) se convierte en una
  notificación para los administradores — que con Web Push les llega al
  celular. No repite la misma alerta dentro de `MINUTOS_SIN_REPETIR`.
- `chequeos_salud()`: lo que muestra la pantalla «Salud del sistema» y el
  aviso del panel: envíos atascados (el worker no corre), envíos/eventos con
  error y último mensaje recibido.
- `marcar_alertas_revisadas()`: el administrador da por atendidas las
  alertas; dejan de salir en «Salud del sistema» y el chequeo vuelve a «Bien».
- `alertar_si_worker_detenido()`: lo llama el webhook. Si los mensajes que
  llegan no se están procesando, avisa (el worker no puede avisar de sí mismo).
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.utils import timezone

PREFIJO_ALERTA = "⚠️ "
MINUTOS_SIN_REPETIR = 30
MINUTOS_ATASCO = 5


def alertar_admins(mensaje: str) -> bool:
    """Notifica a los administradores, salvo que la misma alerta ya se haya
    enviado hace menos de `MINUTOS_SIN_REPETIR`. True si notificó."""
    from apps.usuarios.models import Usuario

    from .models import Notificacion
    from .services import _notificar_roles

    mensaje = (PREFIJO_ALERTA + mensaje.strip())[:255]
    hace_poco = timezone.now() - timedelta(minutes=MINUTOS_SIN_REPETIR)
    if Notificacion.objects.filter(mensaje=mensaje, fecha__gte=hace_poco).exists():
        return False
    _notificar_roles(
        roles=[Usuario.Rol.ADMINISTRADOR], mensaje=mensaje, tipo=Notificacion.Tipo.OTRO
    )
    return True


def alertas_pendientes():
    """Alertas sin revisar del SISTEMA (una fila por mensaje, con su fecha más
    reciente). Cada administrador recibe su copia; antes se listaban solo las
    del usuario que mira, y si él ya había leído la suya (p. ej. desde la
    campana) pero otra administradora no, el chequeo seguía en rojo, la lista
    salía vacía y no había botón para marcarla: el aviso del Panel no se
    quitaba nunca. Ahora la lista coincide con lo que cuenta el chequeo."""
    from django.db.models import Max

    from .models import Notificacion

    return (
        Notificacion.objects.filter(mensaje__startswith=PREFIJO_ALERTA, leida=False)
        .values("mensaje")
        .annotate(fecha=Max("fecha"))
        .order_by("-fecha")
    )


def marcar_alertas_revisadas() -> int:
    """Da por atendidas todas las alertas. Cada administrador recibe su
    copia: se marcan las de todos, porque el error es del sistema y ya está
    revisado. Devuelve cuántas filas cambió."""
    from .models import Notificacion

    return Notificacion.objects.filter(
        mensaje__startswith=PREFIJO_ALERTA, leida=False
    ).update(leida=True)


def mensaje_de_registro(record: logging.LogRecord) -> str:
    """Texto corto de la alerta: dónde pasó y qué excepción fue."""
    donde = ""
    request = getattr(record, "request", None)
    if request is not None and getattr(request, "path", None):
        donde = f" en {request.method} {request.path}"
    tipo = record.exc_info[0].__name__ if record.exc_info and record.exc_info[0] else ""
    detalle = f"{tipo}: {record.getMessage()}" if tipo else record.getMessage()
    return f"Error del servidor{donde} — {detalle}"


class AlertaAdminsHandler(logging.Handler):
    """Nunca lanza: si la base no responde, la alerta se pierde pero el error
    original sigue su curso (y queda en el log de la consola)."""

    def emit(self, record):
        from django.db import transaction

        try:
            # Savepoint: si la alerta falla, no deja rota la transacción de
            # quien registró el error.
            with transaction.atomic():
                alertar_admins(mensaje_de_registro(record))
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- #
#  Chequeos de salud
# --------------------------------------------------------------------------- #
def _atascados(ahora):
    """Eventos que llegaron y envíos que debían salir hace más de
    `MINUTOS_ATASCO` y siguen pendientes: señal de que el worker no corre."""
    from django.db.models import Q

    from apps.whatsapp_bot.models import Envio, EventoWhatsApp

    limite = ahora - timedelta(minutes=MINUTOS_ATASCO)
    eventos = EventoWhatsApp.objects.filter(procesado=False, error="", recibido_en__lte=limite).count()
    envios = Envio.objects.filter(
        Q(proximo_intento_en__isnull=True) | Q(proximo_intento_en__lte=limite),
        estado=Envio.Estado.PENDIENTE, creado_en__lte=limite,
    ).count()
    return eventos, envios


MINUTOS_SIN_CONFIRMAR = 5
HORAS_VENTANA_CONFIRMAR = 2


def envios_sin_confirmar(ahora=None) -> int | None:
    """Mensajes que WAHA aceptó hace más de `MINUTOS_SIN_CONFIRMAR` y que
    WhatsApp nunca confirmó (ni siquiera ✓). Es la señal de que la sesión está
    desvinculada «a medias»: WAHA responde OK pero nada sale.

    Devuelve None si las confirmaciones no están llegando del todo (falta el
    evento `message.ack` en `.env.waha`): así no hay falsas alarmas."""
    from django.db.models import Q

    from apps.whatsapp_bot.models import Envio

    ahora = ahora or timezone.now()
    # Lo enviado antes de activar las confirmaciones nunca las va a tener: se
    # cuenta solo desde el primer envío que recibió una (pasó el 19 nov: el
    # día del despliegue alertó por 26 mensajes de la mañana).
    desde = (
        Envio.objects.filter(ack__isnull=False, enviado_en__isnull=False)
        .order_by("enviado_en").values_list("enviado_en", flat=True).first()
    )
    if desde is None:
        return None
    return Envio.objects.filter(
        Q(ack__isnull=True) | Q(ack__lte=Envio.Ack.PENDIENTE),
        estado=Envio.Estado.ENVIADO,
        enviado_en__lte=ahora - timedelta(minutes=MINUTOS_SIN_CONFIRMAR),
        enviado_en__gte=max(desde, ahora - timedelta(hours=HORAS_VENTANA_CONFIRMAR)),
    ).count()


def alertar_si_envios_sin_confirmar(ahora=None) -> bool:
    """Desde el watchdog del worker. True si mandó la alerta (no se repite
    dentro de `MINUTOS_SIN_REPETIR`)."""
    n = envios_sin_confirmar(ahora)
    if not n:
        return False
    return alertar_admins(
        f"WhatsApp no confirma {n} mensaje(s) enviados hace más de {MINUTOS_SIN_CONFIRMAR} min: "
        "puede que no estén llegando. Revisa la sesión en el dashboard de WAHA."
    )


def chequeos_salud(ahora=None):
    """Lista de chequeos: {nombre, nivel ('ok'|'aviso'|'error'), detalle}."""
    from apps.whatsapp_bot import services as bot
    from apps.whatsapp_bot.models import Envio, EventoWhatsApp

    from .models import Notificacion
    from .push import push_configurado

    ahora = ahora or timezone.now()
    ayer = ahora - timedelta(hours=24)
    chequeos = []

    def agregar(nombre, nivel, detalle):
        chequeos.append({"nombre": nombre, "nivel": nivel, "detalle": detalle})

    if bot.bot_habilitado():
        eventos, envios = _atascados(ahora)
        if eventos or envios:
            agregar("Worker de WhatsApp", "error",
                    f"{eventos} mensaje(s) recibidos y {envios} envío(s) llevan más de "
                    f"{MINUTOS_ATASCO} min sin procesarse: el worker parece detenido.")
        else:
            agregar("Worker de WhatsApp", "ok", "Procesando al día.")

        n = Envio.objects.filter(estado=Envio.Estado.ERROR, creado_en__gte=ayer).count()
        agregar("Envíos fallidos (24 h)", "aviso" if n else "ok",
                f"{n} mensaje(s) no se pudieron enviar." if n else "Ninguno.")

        n = envios_sin_confirmar(ahora)
        if n is None:
            agregar("Entrega de mensajes", "aviso",
                    "WhatsApp aún no ha enviado confirmaciones de entrega. "
                    "Revisa que .env.waha incluya el evento message.ack.")
        else:
            agregar("Entrega de mensajes", "error" if n else "ok",
                    f"{n} mensaje(s) sin confirmar hace más de {MINUTOS_SIN_CONFIRMAR} min: "
                    "revisa la sesión de WAHA." if n else "WhatsApp confirma los envíos.")

        n = EventoWhatsApp.objects.filter(recibido_en__gte=ayer).exclude(error="").count()
        agregar("Mensajes con error (24 h)", "aviso" if n else "ok",
                f"{n} mensaje(s) recibidos fallaron al procesarse." if n else "Ninguno.")

        ultimo = EventoWhatsApp.objects.order_by("-recibido_en").values_list("recibido_en", flat=True).first()
        agregar("Último mensaje recibido", "ok",
                ultimo.strftime("%d/%m/%Y %H:%M") if ultimo else "Aún no llega ninguno.")
    else:
        agregar("Bot de WhatsApp", "aviso", "Apagado en este servidor (WAHA ENABLED=False).")

    # Solo los que nadie ha marcado como revisados: un error ya arreglado no
    # debe dejar el chequeo en rojo el resto del día.
    n = Notificacion.objects.filter(
        mensaje__startswith=PREFIJO_ALERTA + "Error", fecha__gte=ayer, leida=False
    ).values("mensaje").distinct().count()
    agregar("Errores del servidor (24 h)", "error" if n else "ok",
            f"{n} error(es) sin revisar. Míralos abajo en «Alertas sin revisar»." if n else "Ninguno sin revisar.")

    agregar("Notificaciones al celular", "ok" if push_configurado() else "aviso",
            "Activas." if push_configurado() else "Faltan las claves VAPID en el .env.")
    return chequeos


def hay_problemas(chequeos) -> bool:
    return any(c["nivel"] == "error" for c in chequeos)


def alertar_si_worker_detenido() -> None:
    """Desde el webhook: si los mensajes se acumulan sin procesar, avisa."""
    try:
        eventos, envios = _atascados(timezone.now())
        if eventos or envios:
            alertar_admins(
                "El bot de WhatsApp no está respondiendo: hay mensajes sin procesar. "
                "Revisa que el worker (wa_worker) esté corriendo."
            )
    except Exception:  # noqa: BLE001  (el webhook nunca debe fallar por esto)
        pass
