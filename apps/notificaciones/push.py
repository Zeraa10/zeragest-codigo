"""
Notificaciones push (Web Push) al celular, tablet o PC.

Llegan a la bandeja del sistema aunque ZeraGest esté cerrado:
- Android / PC: Chrome, Edge o Firefox, con solo aceptar el permiso.
- iPhone / iPad (iOS 16.4+): solo si ZeraGest se agregó a la pantalla de
  inicio y se abre desde ese ícono.

Requiere HTTPS (o localhost) y las claves VAPID en el .env
(`python manage.py generar_claves_push`). Sin claves, todo esto queda
apagado y las notificaciones siguen funcionando solo dentro de la app.

El envío sale en un hilo aparte DESPUÉS del commit: guardar un pedido nunca
espera a Google/Apple ni falla por ellos.
"""
from __future__ import annotations

import json
import logging
import threading

from django.conf import settings
from django.db import connection, transaction
from django.urls import reverse

logger = logging.getLogger(__name__)

TTL_SEGUNDOS = 60 * 60  # si el equipo está apagado, el aviso espera hasta 1 hora


def push_configurado() -> bool:
    return bool(settings.VAPID_PUBLIC_KEY and settings.VAPID_PRIVATE_KEY)


def carga_util(notificacion) -> dict:
    """Lo que recibe el service worker: título, texto, a dónde lleva el toque y el
    grupo de sonido (con la app cerrada el celular no deja elegir el tono, pero sí
    cómo vibra)."""
    from .services import sonido_de  # services importa este módulo

    return {
        "titulo": "ZeraGest",
        "cuerpo": notificacion.mensaje,
        "url": reverse("notificaciones:abrir", args=[notificacion.pk]),
        "tag": f"notificacion-{notificacion.pk}",
        "sonido": sonido_de(notificacion),
    }


def _enviar(suscripcion, datos: dict) -> bool:
    """Envía a un dispositivo. False si el dispositivo ya no existe (se borra)."""
    from pywebpush import WebPushException, webpush

    try:
        webpush(
            subscription_info={
                "endpoint": suscripcion.endpoint,
                "keys": {"p256dh": suscripcion.p256dh, "auth": suscripcion.auth},
            },
            data=json.dumps(datos),
            vapid_private_key=settings.VAPID_PRIVATE_KEY,
            vapid_claims={"sub": f"mailto:{settings.VAPID_EMAIL}"},
            ttl=TTL_SEGUNDOS,
            timeout=10,
        )
        return True
    except WebPushException as exc:
        estado = getattr(exc.response, "status_code", None)
        if estado in (404, 410):  # el usuario quitó el permiso o desinstaló
            suscripcion.delete()
            return False
        # INFO, no ERROR: un fallo de push no debe generar otra alerta (bucle).
        logger.info("No se pudo enviar un push (%s): %s", estado, exc)
        return True


def enviar_a_usuarios(envios: list[tuple[int, dict]]) -> int:
    """`envios` = [(usuario_id, datos)]. Devuelve cuántos push salieron."""
    from .models import PushSuscripcion

    if not push_configurado() or not envios:
        return 0
    por_usuario = {}
    for s in PushSuscripcion.objects.filter(usuario_id__in={u for u, _d in envios}):
        por_usuario.setdefault(s.usuario_id, []).append(s)
    enviados = 0
    for usuario_id, datos in envios:
        for s in por_usuario.get(usuario_id, []):
            enviados += _enviar(s, datos)
    return enviados


def _en_segundo_plano(envios):
    try:
        enviar_a_usuarios(envios)
    except Exception:  # noqa: BLE001
        logger.info("Fallo enviando notificaciones push.", exc_info=True)
    finally:
        connection.close()  # el hilo abrió su propia conexión a la base


def programar_push(notificaciones) -> None:
    """Para las notificaciones recién creadas: al confirmar la transacción,
    las manda en un hilo aparte a los dispositivos de cada usuario."""
    if not push_configurado():
        return
    envios = [(n.usuario_id, carga_util(n)) for n in notificaciones if n.pk]
    if envios:
        transaction.on_commit(
            lambda: threading.Thread(target=_en_segundo_plano, args=(envios,), daemon=True).start()
        )


def generar_claves_vapid() -> tuple[str, str]:
    """(pública, privada) en base64url, el formato que usan el navegador y pywebpush."""
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    def b64(datos: bytes) -> str:
        return base64.urlsafe_b64encode(datos).rstrip(b"=").decode()

    clave = ec.generate_private_key(ec.SECP256R1())
    privada = b64(clave.private_numbers().private_value.to_bytes(32, "big"))
    publica = b64(clave.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    ))
    return publica, privada
