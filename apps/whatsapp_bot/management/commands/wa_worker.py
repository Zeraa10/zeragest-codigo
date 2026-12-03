"""Worker del bot de WhatsApp.

Patrón "bandeja + worker" (sin Celery ni Redis): el webhook solo guarda; este
proceso, en bucle, orquesta los eventos entrantes y despacha la cola de envíos.

Uso:
    python manage.py wa_worker                 # bucle infinito, cada 2 s
    python manage.py wa_worker --intervalo 5   # cada 5 s
    python manage.py wa_worker --una-vez       # una pasada y termina (pruebas)

Se detiene limpio con Ctrl+C (SIGINT) o SIGTERM.
"""
import logging
import signal
import time

from django.core.management.base import BaseCommand

from apps.notificaciones.monitoreo import alertar_si_envios_sin_confirmar
from apps.whatsapp_bot import recordatorios, services

# Un fallo de la pasada llega a los administradores como notificación
# (handler `alerta_admins` del logger «apps», ver settings.LOGGING).
logger = logging.getLogger("apps.whatsapp_bot.worker")


class Command(BaseCommand):
    help = "Procesa en bucle los eventos entrantes y la cola de envíos de WhatsApp."

    def add_arguments(self, parser):
        parser.add_argument(
            "--intervalo",
            type=float,
            default=2.0,
            help="Segundos de espera entre pasadas (por defecto 2).",
        )
        parser.add_argument(
            "--una-vez",
            action="store_true",
            help="Hace una sola pasada y termina (útil para pruebas o cron).",
        )
        parser.add_argument(
            "--lote-eventos",
            type=int,
            default=20,
            help="Máximo de eventos entrantes por pasada.",
        )
        parser.add_argument(
            "--lote-envios",
            type=int,
            default=10,
            help="Máximo de envíos salientes por pasada.",
        )
        parser.add_argument(
            "--intervalo-watchdog",
            type=float,
            default=60.0,
            help="Cada cuántos segundos se revisan los pedidos abandonados (por defecto 60).",
        )
        parser.add_argument(
            "--minutos-expira-borrador",
            type=int,
            default=30,
            help="Minutos sin respuesta para dar por abandonado un pedido a medias (por defecto 30).",
        )
        parser.add_argument(
            "--minutos-seguir-pedido",
            type=int,
            default=5,
            help="Minutos sin respuesta para preguntarle al cliente si sigue con su pedido a medias (por defecto 5).",
        )
        parser.add_argument(
            "--minutos-recordatorio",
            type=int,
            default=15,
            help="Minutos tras confirmar (Nequi/Daviplata/transferencia) para pedir el comprobante (por defecto 15).",
        )
        parser.add_argument(
            "--horas-reactivar",
            type=int,
            default=2,
            help="Horas sin actividad para devolver al bot una conversación en espera de una persona (por defecto 2).",
        )

    def handle(self, *args, **opciones):
        self._seguir = True

        def _parar(signo, frame):
            self.stdout.write(self.style.WARNING("\nDeteniendo el worker…"))
            self._seguir = False

        signal.signal(signal.SIGINT, _parar)
        signal.signal(signal.SIGTERM, _parar)

        if not services.bot_habilitado():
            self.stdout.write(
                self.style.WARNING(
                    "WHATSAPP_WAHA_ENABLED=False: el worker igual orquesta eventos "
                    "y encola, pero los envíos a WAHA fallarán hasta activarlo."
                )
            )

        intervalo = max(opciones["intervalo"], 0.2)
        una_vez = opciones["una_vez"]
        lote_eventos = opciones["lote_eventos"]
        lote_envios = opciones["lote_envios"]
        intervalo_watchdog = max(opciones["intervalo_watchdog"], 0.0)
        minutos_expira_borrador = opciones["minutos_expira_borrador"]
        self._minutos_seguir_pedido = opciones["minutos_seguir_pedido"]
        self._minutos_recordatorio = opciones["minutos_recordatorio"]
        self._horas_reactivar = opciones["horas_reactivar"]
        self._siguiente_watchdog = 0.0

        self.stdout.write(
            self.style.SUCCESS(
                f"wa_worker en marcha (intervalo {intervalo}s). Ctrl+C para salir."
            )
        )

        while self._seguir:
            self._una_pasada(lote_eventos, lote_envios, intervalo_watchdog, minutos_expira_borrador)
            if una_vez:
                break
            # Espera troceada para responder rápido a Ctrl+C.
            esperado = 0.0
            while self._seguir and esperado < intervalo:
                time.sleep(min(0.2, intervalo - esperado))
                esperado += 0.2

        self.stdout.write(self.style.SUCCESS("wa_worker detenido."))

    def _una_pasada(self, lote_eventos, lote_envios, intervalo_watchdog, minutos_expira_borrador):
        try:
            agrupar = services.config_agrupar()
            ev = services.procesar_eventos_pendientes(
                limite=lote_eventos,
                espera=agrupar.get("ESPERA_SEGUNDOS", 0),
                espera_max=agrupar.get("MAX_SEGUNDOS"),
                espera_paso=agrupar.get("ESPERA_PASO_SEGUNDOS", 0),
            )
            en = services.procesar_envios_pendientes(limite=lote_envios)

            liberados = seguir = recordados = reactivadas = saldos = 0
            ahora = time.monotonic()
            if ahora >= self._siguiente_watchdog:
                # Con el bot apagado desde «Métricas» no sale nada automático.
                if services.bot_encendido():
                    liberados = services.expirar_borradores_estancados(minutos=minutos_expira_borrador)
                    seguir = services.recordar_borradores_estancados(
                        minutos=getattr(self, "_minutos_seguir_pedido", 5)
                    )
                    recordados = services.recordar_comprobantes_pendientes(
                        minutos=getattr(self, "_minutos_recordatorio", 15)
                    )
                    reactivadas = services.reactivar_conversaciones_olvidadas(
                        horas=getattr(self, "_horas_reactivar", 2)
                    )
                    # Días 1 y 15: recordatorio de saldo a cuentas acumuladas (si está encendido).
                    saldos = recordatorios.enviar_recordatorios_automaticos()
                # También con el bot apagado: los mensajes que escribe una
                # persona desde el panel salen por la misma sesión. Si la
                # alerta falla, el resto del worker sigue igual.
                try:
                    alertar_si_envios_sin_confirmar()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("No se pudo revisar los envíos sin confirmar: %s", exc)
                # Sesión caída de verdad (no el parpadeo del reinicio de las 4:30).
                try:
                    services.vigilar_sesion_waha(self.__dict__.setdefault("_sesion_caida", {}))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("No se pudo revisar la sesión de WAHA: %s", exc)
                self._siguiente_watchdog = ahora + intervalo_watchdog
        except Exception as exc:  # noqa: BLE001  (el bucle no debe morir)
            self.stderr.write(self.style.ERROR(f"Fallo en la pasada: {exc}"))
            logger.error("Fallo en la pasada del worker de WhatsApp: %s", exc)
            return

        if any(ev.values()) or any(en.values()) or liberados or seguir or recordados or reactivadas or saldos:
            self.stdout.write(
                f"eventos={ev}  envios={en}  borradores_liberados={liberados}"
                f"  borradores_recordados={seguir}"
                f"  recordatorios_comprobante={recordados}"
                f"  conversaciones_reactivadas={reactivadas}"
                f"  recordatorios_saldo={saldos}"
            )
