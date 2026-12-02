"""Extracto simplificado de apps/whatsapp_bot/management/commands/wa_worker.py.

Patrón «bandeja + worker» sin Celery ni Redis:

    WhatsApp ──► WAHA ──► webhook Django ──► tabla EventoWhatsApp (solo guarda)
                                                   │
                         wa_worker (este proceso) ◄┘  cada 2 s
                           ├─ procesa eventos (máquina de estados + IA)
                           ├─ despacha la cola EnvioWhatsApp (con reintentos)
                           └─ watchdog: abandonados, recordatorios, salud de la sesión

Ventajas para un restaurante pequeño:
- Un solo servicio más en Docker Compose, sin infraestructura extra.
- El webhook responde en milisegundos aunque la IA tarde.
- Si un mensaje falla, queda marcado con su error y se reintenta solo,
  sin bloquear los de otros clientes.
- La base de datos es la cola: todo queda auditado y se puede consultar.
"""
import logging
import signal
import time

from django.core.management.base import BaseCommand

from apps.whatsapp_bot import recordatorios, services

logger = logging.getLogger("apps.whatsapp_bot.worker")  # los errores llegan a los administradores


class Command(BaseCommand):
    help = "Procesa en bucle los eventos entrantes y la cola de envíos de WhatsApp."

    def add_arguments(self, parser):
        parser.add_argument("--intervalo", type=float, default=2.0)
        parser.add_argument("--una-vez", action="store_true", help="Una pasada y termina (pruebas).")

    def handle(self, *args, intervalo, una_vez, **opciones):
        self._seguir = True
        self._siguiente_watchdog = 0.0

        def _parar(signo, frame):  # docker stop / Ctrl+C: termina la pasada actual y sale limpio
            self._seguir = False

        signal.signal(signal.SIGINT, _parar)
        signal.signal(signal.SIGTERM, _parar)

        while self._seguir:
            self._una_pasada()
            if una_vez:
                break
            time.sleep(intervalo)

    def _una_pasada(self):
        try:
            # 1) Mensajes entrantes. Lo que el cliente manda por partes
            #    («menú 1» … «y un jugo») se espera unos segundos y se lee junto.
            eventos = services.procesar_eventos_pendientes(limite=20, espera=8)

            # 2) Mensajes salientes, con reintentos y confirmación de entrega.
            envios = services.procesar_envios_pendientes(limite=20)

            # 3) Tareas periódicas (cada minuto).
            ahora = time.monotonic()
            if ahora >= self._siguiente_watchdog:
                if services.bot_encendido():
                    services.expirar_borradores_estancados(minutos=30)
                    services.recordar_borradores_estancados(minutos=5)   # «¿Seguimos con tu pedido?»
                    services.recordar_comprobantes_pendientes(minutos=15)
                    recordatorios.enviar_recordatorios_automaticos()     # saldos los días 1 y 15
                services.vigilar_sesion_waha()                           # alerta si WhatsApp se desconecta
                self._siguiente_watchdog = ahora + 60
        except Exception as exc:  # el bucle nunca debe morir
            logger.error("Fallo en la pasada del worker de WhatsApp: %s", exc)
            return

        if any(eventos.values()) or any(envios.values()):
            self.stdout.write(f"eventos={eventos}  envios={envios}")
