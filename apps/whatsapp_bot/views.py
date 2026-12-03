"""Webhook de WAHA.

Este endpoint solo **recibe y guarda**. No llama a la IA, no envía respuestas.
Así un evento lento nunca hace perder mensajes si el procesamiento posterior
falla.
"""
import logging

from django.http import HttpResponseForbidden, HttpResponseNotFound, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.notificaciones.monitoreo import alertar_si_worker_detenido

from . import services

logger = logging.getLogger("apps.whatsapp_bot")


@csrf_exempt
@require_POST
def webhook(request):
    """Recibe los eventos que manda WAHA (webhook saliente configurado en la
    sesión). `@csrf_exempt` porque es un POST externo sin sesión; la
    autenticidad se comprueba con la firma HMAC-SHA512 (`X-Webhook-Hmac`) que
    WAHA calcula con la clave configurada. Ningún otro endpoint del proyecto
    pierde CSRF.
    """
    if not services.bot_habilitado():
        # Con el feature flag apagado el webhook no existe para el exterior.
        return HttpResponseNotFound()

    try:
        resumen = services.procesar_webhook(
            cuerpo=request.body,
            cabecera_firma=request.headers.get("X-Webhook-Hmac"),
        )
    except services.FirmaInvalida:
        logger.warning("Webhook de WhatsApp con firma inválida; se rechaza (403).")
        return HttpResponseForbidden("Firma inválida")
    except Exception:  # noqa: BLE001
        # Nunca devolvemos 500: WAHA reintentaría en bucle. Se registra y se
        # responde 200; el evento queda sin procesar para revisión manual.
        logger.exception("Fallo inesperado en el webhook de WhatsApp.")
        return JsonResponse({"status": "recibido"}, status=200)

    logger.info("Webhook de WhatsApp procesado: %s", resumen)
    # El worker no puede avisar si él mismo está caído: lo detecta el webhook
    # al ver que lo que llega se acumula sin procesar.
    alertar_si_worker_detenido()
    return JsonResponse({"status": "ok", **resumen}, status=200)
