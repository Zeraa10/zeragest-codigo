"""Pruebas del bot de WhatsApp (Fases 1 a 5).

Las piezas puras (firma, parseo, normalización, intenciones, textos…) y las de
red / worker / orquestador se prueban con `SimpleTestCase` y mocks, sin tocar la
base. Las tablas de soporte propias (`Franja`, `MenuDia`, `BorradorPedido`,
`PagoReportado`, `LlamadaIA`…) sí tienen tabla de test, así que esa lógica se
prueba con `TestCase`. Los modelos de negocio (`managed = False`, `Cliente`/
`Pedido`/`Pago`/`Producto`…) nunca se tocan aquí: se hacen `mock.patch` de las
funciones/managers que los llaman (igual que ya se hacía con
`crear_producto_catalogo`). La IA (Fases 4 y 5) nunca se llama de verdad:
siempre se sustituye `ia._cliente_ia`. `waha_api` se sustituye por su nombre
calificado (`apps.whatsapp_bot.waha_api.X`), nunca vía `services.waha_api`:
el import dentro de `services` es local (evita un ciclo), así que no queda
como atributo del módulo hasta que la función corre.
"""
import copy
import hashlib
import hmac
import json
import urllib.error
from pathlib import Path
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace

from django.core.exceptions import ValidationError

from django.conf import settings
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from unittest import mock

from apps.pedidos.models import Pedido
from apps.usuarios.models import Usuario

from . import ia, intenciones, menu, respuestas, services, transcripcion, waha_api
from .dtos import MensajeEntrante
from .menu import franja_para
from .models import (
    ProductoAgotadoDia,
    AjusteBot,
    BorradorPedido,
    Conversacion,
    Envio,
    EventoWhatsApp,
    Franja,
    ItemMenu,
    LlamadaIA,
    MenuDia,
    PagoReportado,
)

CONF_ACTIVA = {
    "ENABLED": True,
    "BASE_URL": "https://waha.example.test",
    "API_KEY": "clave-de-prueba",
    "SESSION": "default",
    "WEBHOOK_HMAC_KEY": "secreto-de-prueba",
    "VERIFY_SIGNATURE": True,
}


def firmar(cuerpo: bytes, secreto: str) -> str:
    return hmac.new(secreto.encode(), cuerpo, hashlib.sha512).hexdigest()


def evento_texto(id_mensaje="true_573001112233@c.us_ABC", numero="573001112233@c.us", texto="Hola"):
    return {
        "id": "evt_1",
        "timestamp": 1757520000000,
        "event": "message",
        "session": "default",
        "payload": {
            "id": id_mensaje,
            "timestamp": 1757520000,
            "from": numero,
            "fromMe": False,
            "to": "573000000000@c.us",
            "body": texto,
            "hasMedia": False,
        },
    }


class FirmaTests(SimpleTestCase):
    def test_firma_valida_reconoce_una_firma_correcta(self):
        cuerpo = b'{"hola": "mundo"}'
        cabecera = firmar(cuerpo, "secreto-de-prueba")
        self.assertTrue(
            services.firma_valida(
                cuerpo=cuerpo, cabecera_firma=cabecera, clave_hmac="secreto-de-prueba"
            )
        )

    def test_firma_invalida_si_cambia_el_cuerpo(self):
        cabecera = firmar(b"original", "secreto-de-prueba")
        self.assertFalse(
            services.firma_valida(
                cuerpo=b"alterado", cabecera_firma=cabecera, clave_hmac="secreto-de-prueba"
            )
        )

    def test_firma_invalida_sin_cabecera_o_sin_clave(self):
        self.assertFalse(
            services.firma_valida(cuerpo=b"x", cabecera_firma=None, clave_hmac="s")
        )
        self.assertFalse(
            services.firma_valida(cuerpo=b"x", cabecera_firma="abc", clave_hmac="")
        )


class NormalizarNumeroTests(SimpleTestCase):
    def test_antepone_57_a_celular_de_10_digitos(self):
        self.assertEqual(services.normalizar_numero("300 111 2233"), "573001112233")

    def test_deja_igual_un_numero_ya_internacional(self):
        self.assertEqual(services.normalizar_numero("+57 300 111 2233"), "573001112233")

    def test_solo_conserva_digitos(self):
        self.assertEqual(services.normalizar_numero("(315)-555-00-11"), "573155550011")

    def test_vacio_o_none(self):
        self.assertEqual(services.normalizar_numero(None), "")
        self.assertEqual(services.normalizar_numero(""), "")

    def test_conserva_el_sufijo_lid(self):
        self.assertEqual(services.normalizar_numero("31873136877805@lid"), "31873136877805@lid")


class NumeroRemitenteLidTests(SimpleTestCase):
    def _evento_lid(self):
        evento = evento_texto(id_mensaje="false_31873136877805@lid_ABC")
        evento["payload"]["from"] = "31873136877805@lid"
        return evento

    def test_lid_se_resuelve_al_telefono_real(self):
        with mock.patch(
            "apps.whatsapp_bot.waha_api.resolver_lid", return_value="573001112233"
        ) as resolver:
            msgs = services.extraer_mensajes(self._evento_lid())
        resolver.assert_called_once_with("31873136877805@lid")
        self.assertEqual(msgs[0].numero, "573001112233")

    def test_lid_sin_resolver_se_conserva_para_responder(self):
        with mock.patch("apps.whatsapp_bot.waha_api.resolver_lid", return_value=""):
            msgs = services.extraer_mensajes(self._evento_lid())
        self.assertEqual(msgs[0].numero, "31873136877805@lid")

    def test_c_us_no_consulta_a_waha(self):
        with mock.patch("apps.whatsapp_bot.waha_api.resolver_lid") as resolver:
            services.extraer_mensajes(evento_texto())
        resolver.assert_not_called()

    def test_lid_no_empareja_cliente(self):
        self.assertIsNone(services.emparejar_cliente(numero="31873136877805@lid"))


class DifusionIgnoradaTests(SimpleTestCase):
    def test_estado_de_whatsapp_se_ignora(self):
        evento = evento_texto(
            id_mensaje="false_status@broadcast_A5FC18F9AA4F_6210640195599@lid"
        )
        evento["payload"]["from"] = "status@broadcast"
        with mock.patch("apps.whatsapp_bot.waha_api.resolver_lid") as resolver:
            self.assertEqual(services.extraer_mensajes(evento), [])
        resolver.assert_not_called()

    def test_canal_se_ignora(self):
        evento = evento_texto()
        evento["payload"]["from"] = "120363000000000000@newsletter"
        self.assertEqual(services.extraer_mensajes(evento), [])

    def test_grupo_se_ignora(self):
        evento = evento_texto(id_mensaje="false_120363111111111111@g.us_ABC_573001112233@c.us")
        evento["payload"]["from"] = "120363111111111111@g.us"
        self.assertEqual(services.extraer_mensajes(evento), [])


class ExtraerMensajesTests(SimpleTestCase):
    def test_extrae_un_mensaje_de_texto(self):
        msgs = services.extraer_mensajes(evento_texto(texto="2 almuerzos"))
        self.assertEqual(len(msgs), 1)
        m = msgs[0]
        self.assertIsInstance(m, MensajeEntrante)
        self.assertEqual(m.id_mensaje, "true_573001112233@c.us_ABC")
        self.assertEqual(m.numero, "573001112233")
        self.assertEqual(m.tipo, "text")
        self.assertEqual(m.texto, "2 almuerzos")
        self.assertIsNotNone(m.timestamp_meta)

    def test_mensaje_de_imagen_se_extrae_sin_texto(self):
        evento = evento_texto()
        evento["payload"] = {
            "id": "true_573001112233@c.us_IMG",
            "timestamp": 1757520000,
            "from": "573001112233@c.us",
            "fromMe": False,
            "body": "",
            "hasMedia": True,
            "media": {"url": "https://waha.example.test/api/files/img.jpg", "mimetype": "image/jpeg"},
        }
        msgs = services.extraer_mensajes(evento)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0].tipo, "image")
        self.assertEqual(msgs[0].texto, "")
        self.assertFalse(msgs[0].es_texto)

    def test_evento_que_no_es_message_no_devuelve_mensajes(self):
        evento = {"event": "state.change", "session": "default", "payload": {}}
        self.assertEqual(services.extraer_mensajes(evento), [])

    def test_mensaje_propio_fromme_se_ignora(self):
        evento = evento_texto()
        evento["payload"]["fromMe"] = True
        self.assertEqual(services.extraer_mensajes(evento), [])

    def test_payload_basura_no_revienta(self):
        self.assertEqual(services.extraer_mensajes({}), [])
        self.assertEqual(services.extraer_mensajes(None), [])
        self.assertEqual(services.extraer_mensajes({"event": "message"}), [])

    def test_mensaje_sin_id_se_ignora(self):
        evento = evento_texto()
        del evento["payload"]["id"]
        self.assertEqual(services.extraer_mensajes(evento), [])


@override_settings(WHATSAPP_WAHA=CONF_ACTIVA)
class ProcesarWebhookTests(SimpleTestCase):
    def test_firma_invalida_lanza_excepcion(self):
        with self.assertRaises(services.FirmaInvalida):
            services.procesar_webhook(cuerpo=b"{}", cabecera_firma="malo")

    def test_evento_sin_mensaje_no_toca_la_base(self):
        cuerpo = json.dumps({"event": "state.change", "session": "default"}).encode()
        cabecera = firmar(cuerpo, "secreto-de-prueba")
        resumen = services.procesar_webhook(cuerpo=cuerpo, cabecera_firma=cabecera)
        self.assertEqual(resumen["recibidos"], 0)
        self.assertEqual(resumen["guardados"], 0)

    def test_cuerpo_no_json_se_ignora_sin_error(self):
        cuerpo = b"esto no es json"
        cabecera = firmar(cuerpo, "secreto-de-prueba")
        resumen = services.procesar_webhook(cuerpo=cuerpo, cabecera_firma=cabecera)
        self.assertEqual(resumen["recibidos"], 0)


@override_settings(WHATSAPP_WAHA=CONF_ACTIVA)
class WebhookViewTests(SimpleTestCase):
    URL = "/integraciones/whatsapp/webhook/"

    def test_post_con_firma_invalida_da_403(self):
        r = self.client.post(
            self.URL,
            data=b"{}",
            content_type="application/json",
            HTTP_X_WEBHOOK_HMAC="malo",
        )
        self.assertEqual(r.status_code, 403)

    def test_post_valido_responde_200_y_llama_al_servicio(self):
        cuerpo = json.dumps(evento_texto()).encode()
        cabecera = firmar(cuerpo, "secreto-de-prueba")
        falso = {"recibidos": 1, "guardados": 1, "duplicados": 0, "errores": 0}
        with mock.patch(
            "apps.whatsapp_bot.views.services.procesar_webhook", return_value=falso
        ) as pw:
            r = self.client.post(
                self.URL,
                data=cuerpo,
                content_type="application/json",
                HTTP_X_WEBHOOK_HMAC=cabecera,
            )
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "ok")
        self.assertEqual(r.json()["guardados"], 1)
        pw.assert_called_once()

    @override_settings(
        WHATSAPP_WAHA={**CONF_ACTIVA, "ENABLED": False}
    )
    def test_flag_apagado_da_404(self):
        r = self.client.post(self.URL, data=b"{}", content_type="application/json")
        self.assertEqual(r.status_code, 404)

    def test_metodo_no_permitido_da_405(self):
        r = self.client.get(self.URL)
        self.assertEqual(r.status_code, 405)


# =========================================================================== #
#  FASE 2
# =========================================================================== #

# Medios de pago simulados (la tabla `metodo_pago` no existe en la base de pruebas).
METODOS = [(1, "Efectivo"), (2, "Nequi"), (3, "Daviplata"), (4, "Transferencia")]

# Referencia a la función real antes de que el parche de módulo la reemplace.
_CONTEXTO_PEDIDO_ORIGINAL = services._contexto_pedido_del_dia
_APLICAR_PRECIO_ORIGINAL = services._aplicar_precio_acordado
_NO_VENDIBLES_ORIGINAL = services._productos_no_vendibles

# `cliente` y `pedido` tampoco existen en la base de pruebas: por defecto el
# cliente NO tiene cuenta acumulada y no tiene pedido hoy. La prueba que
# necesite otra cosa lo vuelve a parchear dentro de su `with`.
_PARCHES_MODULO = [
    mock.patch("apps.whatsapp_bot.services.carga_a_cuenta", return_value=False),
    mock.patch("apps.whatsapp_bot.services._contexto_pedido_del_dia", return_value=""),
    mock.patch("apps.whatsapp_bot.services._aplicar_precio_acordado"),
    # `producto` tampoco: por defecto lo del menú está disponible.
    mock.patch("apps.whatsapp_bot.services._productos_no_vendibles", return_value=set()),
    # Ni los ingredientes agotados: por defecto no se acabó nada.
    mock.patch("apps.whatsapp_bot.services.ingredientes_agotados", return_value={}),
]
# La de verdad, para las pruebas de «se acabó la carne».
_INGREDIENTES_AGOTADOS_REAL = services.ingredientes_agotados


def setUpModule():
    for parche in _PARCHES_MODULO:
        parche.start()


def tearDownModule():
    for parche in _PARCHES_MODULO:
        parche.stop()

CONF_ENVIO = {
    **CONF_ACTIVA,
    "BASE_URL": "https://waha.example.test",
    "API_KEY": "tok-123",
    "SESSION": "default",
    "MAX_INTENTOS_ENVIO": 3,
}


class PideHumanoTests(SimpleTestCase):
    def test_detecta_palabra_clave(self):
        self.assertTrue(services.pide_humano("necesito un asesor"))
        self.assertTrue(services.pide_humano("quiero hablar con una PERSONA"))
        self.assertTrue(services.pide_humano("tengo un reclamo"))

    def test_frase_con_espacios(self):
        self.assertTrue(services.pide_humano("puedo hablar con alguien?"))

    def test_ignora_mayusculas_y_tildes(self):
        self.assertTrue(services.pide_humano("ASESOR por favor"))

    def test_mensaje_normal_no_dispara(self):
        self.assertFalse(services.pide_humano("hola, quiero 2 almuerzos sin ensalada"))
        self.assertFalse(services.pide_humano(""))

    def test_no_confunde_subcadenas(self):
        # "personalizado" contiene "persona" pero no debe disparar (match por palabra).
        self.assertFalse(services.pide_humano("quiero algo personalizado"))


class BackoffTests(SimpleTestCase):
    def test_crece_y_tiene_tope(self):
        from django.utils import timezone

        base = timezone.now()
        d1 = (services._backoff(1) - base).total_seconds()
        d3 = (services._backoff(3) - base).total_seconds()
        d99 = (services._backoff(99) - base).total_seconds()
        self.assertAlmostEqual(d1, 120, delta=5)
        self.assertAlmostEqual(d3, 480, delta=5)
        self.assertAlmostEqual(d99, 3600, delta=5)  # tope 60 min

    @override_settings(WHATSAPP_WAHA=CONF_ENVIO)
    def test_max_intentos_desde_config(self):
        self.assertEqual(services.max_intentos_envio(), 3)


class RespuestaFalsa:
    def __init__(self, data: bytes):
        self._data = data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        return self._data


@override_settings(WHATSAPP_WAHA=CONF_ENVIO)
class WahaApiTests(SimpleTestCase):
    def test_envia_y_devuelve_id_mensaje(self):
        respuesta = RespuestaFalsa(json.dumps({"id": "true_573..._OUT1"}).encode())
        with mock.patch(
            "apps.whatsapp_bot.waha_api.urllib.request.urlopen", return_value=respuesta
        ) as urlopen:
            id_mensaje = waha_api.enviar_texto(numero="573001112233", texto="Hola")
        self.assertEqual(id_mensaje, "true_573..._OUT1")
        peticion = urlopen.call_args[0][0]
        self.assertEqual(peticion.full_url, "https://waha.example.test/api/sendText")
        self.assertEqual(peticion.headers["X-api-key"], "tok-123")
        cuerpo = json.loads(peticion.data)
        self.assertEqual(cuerpo["chatId"], "573001112233@c.us")
        self.assertEqual(cuerpo["text"], "Hola")
        self.assertEqual(cuerpo["session"], "default")

    def test_descargar_media_usa_la_direccion_interna_de_waha(self):
        # WAHA arma la URL con localhost, que desde el worker no existe.
        respuesta = RespuestaFalsa(b"OggS...")
        respuesta.headers = mock.Mock(get_content_type=mock.Mock(return_value="audio/ogg"))
        with mock.patch(
            "apps.whatsapp_bot.waha_api.urllib.request.urlopen", return_value=respuesta
        ) as urlopen:
            contenido, mime = waha_api.descargar_media(
                "http://localhost:3000/api/files/default/true_57300_AUD1.oga?x=1"
            )
        self.assertEqual((contenido, mime), (b"OggS...", "audio/ogg"))
        peticion = urlopen.call_args[0][0]
        self.assertEqual(
            peticion.full_url,
            "https://waha.example.test/api/files/default/true_57300_AUD1.oga?x=1",
        )
        self.assertEqual(peticion.headers["X-api-key"], "tok-123")

    @override_settings(WHATSAPP_WAHA={**CONF_ENVIO, "ENABLED": False})
    def test_rechaza_si_el_bot_esta_apagado(self):
        with self.assertRaises(waha_api.EnvioRechazado):
            waha_api.enviar_texto(numero="573001112233", texto="Hola")

    @override_settings(WHATSAPP_WAHA={**CONF_ENVIO, "API_KEY": ""})
    def test_rechaza_si_falta_api_key(self):
        with self.assertRaises(waha_api.EnvioRechazado):
            waha_api.enviar_texto(numero="573001112233", texto="Hola")

    def test_error_http_se_convierte_en_envio_rechazado(self):
        err = urllib.error.HTTPError(
            "https://waha.example.test", 400, "Bad Request", {}, None
        )
        with mock.patch(
            "apps.whatsapp_bot.waha_api.urllib.request.urlopen", side_effect=err
        ):
            with self.assertRaises(waha_api.EnvioRechazado):
                waha_api.enviar_texto(numero="573001112233", texto="Hola")

    def test_id_como_objeto_usa_serialized(self):
        respuesta = RespuestaFalsa(json.dumps({"id": {
            "fromMe": True, "remote": "573001112233@c.us", "id": "3EB0ABC",
            "_serialized": "true_573001112233@c.us_3EB0ABC",
        }, "_data": {"body": "x" * 500}}).encode())
        with mock.patch(
            "apps.whatsapp_bot.waha_api.urllib.request.urlopen", return_value=respuesta
        ):
            self.assertEqual(
                waha_api.enviar_texto(numero="573001112233", texto="Hola"),
                "true_573001112233@c.us_3EB0ABC",
            )

    def test_envia_a_un_lid_tal_cual(self):
        respuesta = RespuestaFalsa(json.dumps({"id": "OUT"}).encode())
        with mock.patch(
            "apps.whatsapp_bot.waha_api.urllib.request.urlopen", return_value=respuesta
        ) as urlopen:
            waha_api.enviar_texto(numero="31873136877805@lid", texto="Hola")
        cuerpo = json.loads(urlopen.call_args[0][0].data)
        self.assertEqual(cuerpo["chatId"], "31873136877805@lid")

    def test_resolver_lid_devuelve_digitos_del_pn(self):
        respuesta = RespuestaFalsa(json.dumps(
            {"lid": "31873136877805@lid", "pn": "573001112233@c.us"}
        ).encode())
        with mock.patch(
            "apps.whatsapp_bot.waha_api.urllib.request.urlopen", return_value=respuesta
        ) as urlopen:
            self.assertEqual(waha_api.resolver_lid("31873136877805@lid"), "573001112233")
        self.assertEqual(
            urlopen.call_args[0][0].full_url,
            "https://waha.example.test/api/default/lids/31873136877805%40lid",
        )

    def test_resolver_lid_desconocido_o_error_devuelve_vacio(self):
        sin_pn = RespuestaFalsa(json.dumps({"lid": "1@lid", "pn": None}).encode())
        with mock.patch(
            "apps.whatsapp_bot.waha_api.urllib.request.urlopen", return_value=sin_pn
        ):
            self.assertEqual(waha_api.resolver_lid("1@lid"), "")
        err = urllib.error.HTTPError("https://waha.example.test", 404, "Not Found", {}, None)
        with mock.patch(
            "apps.whatsapp_bot.waha_api.urllib.request.urlopen", side_effect=err
        ):
            self.assertEqual(waha_api.resolver_lid("1@lid"), "")

    def test_respuesta_sin_id_devuelve_cadena_vacia(self):
        respuesta = RespuestaFalsa(json.dumps({}).encode())
        with mock.patch(
            "apps.whatsapp_bot.waha_api.urllib.request.urlopen", return_value=respuesta
        ):
            self.assertEqual(
                waha_api.enviar_texto(numero="573001112233", texto="Hola"), ""
            )


@override_settings(WHATSAPP_WAHA=CONF_ENVIO)
class WaWorkerCommandTests(SimpleTestCase):
    def setUp(self):
        parche = mock.patch("apps.whatsapp_bot.services.bot_encendido", return_value=True)
        parche.start()
        self.addCleanup(parche.stop)
        parche = mock.patch(
            "apps.whatsapp_bot.management.commands.wa_worker.alertar_si_envios_sin_confirmar"
        )
        self.alertar_sin_confirmar = parche.start()
        self.addCleanup(parche.stop)

    def test_el_watchdog_revisa_los_envios_sin_confirmar(self):
        with mock.patch("apps.whatsapp_bot.services.procesar_eventos_pendientes", return_value={}), \
             mock.patch("apps.whatsapp_bot.services.procesar_envios_pendientes", return_value={}), \
             mock.patch("apps.whatsapp_bot.services.expirar_borradores_estancados", return_value=0), \
             mock.patch("apps.whatsapp_bot.services.recordar_borradores_estancados", return_value=0), \
             mock.patch("apps.whatsapp_bot.services.recordar_comprobantes_pendientes", return_value=0), \
             mock.patch("apps.whatsapp_bot.services.reactivar_conversaciones_olvidadas", return_value=0), \
             mock.patch("apps.whatsapp_bot.recordatorios.enviar_recordatorios_automaticos", return_value=0):
            call_command("wa_worker", "--una-vez")
        self.alertar_sin_confirmar.assert_called_once()

    def test_una_vez_ejecuta_una_pasada_y_termina(self):
        with mock.patch(
            "apps.whatsapp_bot.services.procesar_eventos_pendientes",
            return_value={"procesados": 0, "traspasos": 0, "errores": 0},
        ) as ev, mock.patch(
            "apps.whatsapp_bot.services.procesar_envios_pendientes",
            return_value={"enviados": 0, "reintentos": 0, "fallidos": 0},
        ) as en, mock.patch(
            "apps.whatsapp_bot.services.expirar_borradores_estancados", return_value=0
        ) as wd, mock.patch(
            "apps.whatsapp_bot.services.recordar_borradores_estancados", return_value=0
        ) as seguir, mock.patch(
            "apps.whatsapp_bot.services.recordar_comprobantes_pendientes", return_value=0
        ) as rec, mock.patch(
            "apps.whatsapp_bot.services.reactivar_conversaciones_olvidadas", return_value=0
        ) as react:
            call_command("wa_worker", "--una-vez")
        ev.assert_called_once()
        en.assert_called_once()
        wd.assert_called_once()
        seguir.assert_called_once_with(minutos=5)
        rec.assert_called_once_with(minutos=15)
        react.assert_called_once_with(horas=2)

    def test_una_pasada_no_muere_si_un_servicio_falla(self):
        with mock.patch(
            "apps.whatsapp_bot.services.procesar_eventos_pendientes",
            side_effect=RuntimeError("boom"),
        ), mock.patch(
            "apps.whatsapp_bot.services.procesar_envios_pendientes"
        ) as en:
            call_command("wa_worker", "--una-vez")  # no debe propagar
        en.assert_not_called()  # la pasada se abortó tras el fallo, sin romper

    def test_watchdog_no_se_llama_antes_de_su_intervalo(self):
        with mock.patch(
            "apps.whatsapp_bot.services.procesar_eventos_pendientes",
            return_value={"procesados": 0, "traspasos": 0, "errores": 0},
        ), mock.patch(
            "apps.whatsapp_bot.services.procesar_envios_pendientes",
            return_value={"enviados": 0, "reintentos": 0, "fallidos": 0},
        ), mock.patch(
            "apps.whatsapp_bot.services.expirar_borradores_estancados", return_value=0
        ) as wd, mock.patch(
            "apps.whatsapp_bot.services.recordar_borradores_estancados", return_value=0
        ) as seguir, mock.patch(
            "apps.whatsapp_bot.services.recordar_comprobantes_pendientes", return_value=0
        ) as rec, mock.patch(
            "apps.whatsapp_bot.services.reactivar_conversaciones_olvidadas", return_value=0
        ) as react:
            # --una-vez solo hace una pasada, así que con un intervalo largo el
            # watchdog igual corre en esa primera pasada (arranca en 0).
            call_command("wa_worker", "--una-vez", "--intervalo-watchdog", "9999")
        wd.assert_called_once()


# =========================================================================== #
#  FASE 3 — intenciones simples, motor de menú, textos automáticos
# =========================================================================== #

class DetectarIntencionTests(SimpleTestCase):
    def test_saludo(self):
        self.assertEqual(intenciones.detectar_intencion("Hola buenas!"), intenciones.SALUDO)
        self.assertEqual(intenciones.detectar_intencion("buenos días"), intenciones.SALUDO)

    def test_menu(self):
        for t in ["menú", "¿qué hay hoy?", "que tienen de almuerzo", "pásame la carta"]:
            self.assertEqual(intenciones.detectar_intencion(t), intenciones.MENU, t)

    def test_horario(self):
        for t in ["¿a qué hora abren?", "cuál es el horario", "atienden hoy?"]:
            self.assertEqual(intenciones.detectar_intencion(t), intenciones.HORARIO, t)

    def test_agradecimiento(self):
        self.assertEqual(
            intenciones.detectar_intencion("muchas gracias"), intenciones.AGRADECIMIENTO
        )

    def test_menu_gana_al_saludo(self):
        self.assertEqual(
            intenciones.detectar_intencion("hola, ¿qué hay hoy de almuerzo?"),
            intenciones.MENU,
        )

    def test_sin_intencion(self):
        self.assertEqual(intenciones.detectar_intencion("quiero 2 bandejas para el 502"), "")
        self.assertEqual(intenciones.detectar_intencion(""), "")

    def test_saldo(self):
        for t in ["¿cuánto debo?", "cuanto le debo veci", "¿qué días pedí?", "mi saldo", "¿le debo algo?"]:
            self.assertEqual(intenciones.detectar_intencion(t), intenciones.SALDO, t)

    def test_fiar_a_mi_cuenta_no_es_saldo(self):
        self.assertNotEqual(
            intenciones.detectar_intencion("me lo anotas a mi cuenta"), intenciones.SALDO
        )

    def test_detectar_billete(self):
        casos = {
            "pago con 50 mil": 50000,
            "con un billete de cincuenta": 50000,
            "efectivo, 100.000": 100000,
            "llevo 20k": 20000,
            "no tengo sencillo, pago con 50": 50000,
            "te pago con cien mil": 100000,
            "pago con 2 billetes de 50": 100000,
        }
        for texto, esperado in casos.items():
            self.assertEqual(intenciones.detectar_billete(texto), esperado, texto)

    def test_precios_y_cantidades_no_son_billete(self):
        for texto in ["quiero 2 almuerzos", "almuerzo con 2 huevos", "con 20 alitas",
                      "2 almuerzos de 15 mil, pago en efectivo", "efectivo", "dos mil"]:
            self.assertIsNone(intenciones.detectar_billete(texto), texto)

    def test_billete_no_se_lee_como_numero_de_opcion(self):
        self.assertEqual(intenciones.detectar_metodo_pago("efectivo, billete de 2 mil", METODOS), 1)

    def test_formas_de_decir_el_billete_con_frase(self):
        for texto, esperado in {
            "tengo de 20": 20000, "me devuelven de 50 mil": 50000, "traigo 100 mil": 100000,
            "vueltas para 50": 50000,
        }.items():
            self.assertEqual(intenciones.detectar_billete(texto), esperado, texto)

    def test_monto_suelto(self):
        for texto, esperado in {
            "20 mil": 20000, "20mil": 20000, "20.000": 20000, "$20.000": 20000, "20000": 20000,
            "20k": 20000, "de 20": 20000, "Veinte mil": 20000, "cien": 100000, "2 mil": 2000,
            "de 50 mil por favor": 50000, "sí, 20 mil": 20000, "20 mil.": 20000,
        }.items():
            self.assertEqual(intenciones.detectar_monto_suelto(texto), esperado, texto)

    def test_no_es_monto_suelto(self):
        for texto in ["2", "5", "dos", "200", "", "hola", "2 almuerzos", "20 mil por nequi",
                      "menú 1", "no, 20 mil", "torre 2 apto 304"]:
            self.assertIsNone(intenciones.detectar_monto_suelto(texto), texto)

    def test_monto_suelto_no_se_lee_como_opcion_de_pago(self):
        self.assertIsNone(intenciones.detectar_metodo_pago("2 mil", METODOS))
        self.assertEqual(intenciones.detectar_metodo_pago("2", METODOS), 2)

    def test_solo_habla_del_billete(self):
        for texto in ["20 mil", "pago con 20 mil", "voy a pagar con un billete de 50", "mejor con 50.000"]:
            self.assertTrue(intenciones.solo_habla_del_billete(texto), texto)
        for texto in ["otro almuerzo, pago con 50 mil", "2 menús con 20 mil"]:
            self.assertFalse(intenciones.solo_habla_del_billete(texto), texto)
        self.assertEqual(intenciones.detectar_metodo_pago("2", METODOS), 2)

    def test_reporta_pago(self):
        self.assertTrue(intenciones.reporta_pago("ya te pagué el saldo por nequi"))
        self.assertFalse(intenciones.reporta_pago("¿cuánto debo?"))

    def test_menciona_cantidad(self):
        for t in ["quiero 2 almuerzos", "me mandas un almuerzo", "dos domicilios al 301"]:
            self.assertTrue(intenciones.menciona_cantidad(t), t)
        for t in ["¿qué hay de almuerzo hoy?", "menú", "hola", ""]:
            self.assertFalse(intenciones.menciona_cantidad(t), t)


def _franja(dias="0123456", ini=(11, 0), fin=(15, 0), orden=0, nombre="Almuerzo"):
    return Franja(
        nombre=nombre, dias=dias,
        hora_inicio=time(*ini), hora_fin=time(*fin), orden=orden, activa=True,
    )


class MotorMenuTests(SimpleTestCase):
    LUNES_12 = datetime(2026, 9, 7, 12, 30)   # 2026-09-07 es lunes
    LUNES_18 = datetime(2026, 9, 7, 18, 0)
    DOMINGO_12 = datetime(2026, 9, 6, 12, 0)  # domingo

    def test_dentro_de_la_ventana(self):
        self.assertIsNotNone(franja_para(self.LUNES_12, [_franja()]))

    def test_fuera_de_la_ventana(self):
        self.assertIsNone(franja_para(self.LUNES_18, [_franja()]))

    def test_dia_no_incluido(self):
        self.assertIsNone(franja_para(self.DOMINGO_12, [_franja(dias="01234")]))

    def test_ventana_que_cruza_medianoche(self):
        f = _franja(ini=(21, 0), fin=(1, 0), nombre="Comida")
        self.assertIsNotNone(franja_para(datetime(2026, 9, 7, 23, 30), [f]))
        self.assertIsNotNone(franja_para(datetime(2026, 9, 8, 0, 30), [f]))
        self.assertIsNone(franja_para(datetime(2026, 9, 7, 15, 0), [f]))

    def test_orden_desempata_solapes(self):
        a = _franja(nombre="A", orden=5)
        b = _franja(nombre="B", orden=1)
        self.assertEqual(franja_para(self.LUNES_12, [a, b]).nombre, "B")

    def test_sin_franjas(self):
        self.assertIsNone(franja_para(self.LUNES_12, []))

    def test_ajuste_cierra_una_franja_abierta(self):
        f = _franja(dias="0123456")
        f.pk = 7
        self.assertIsNotNone(franja_para(self.LUNES_12, [f]))
        self.assertIsNone(franja_para(self.LUNES_12, [f], ajustes={7: False}))

    def test_ajuste_abre_una_franja_cerrada(self):
        f = _franja(dias="01234")  # L-V
        f.pk = 9
        self.assertIsNone(franja_para(self.DOMINGO_12, [f]))
        self.assertIsNotNone(franja_para(self.DOMINGO_12, [f], ajustes={9: True}))


def _franja_ns(**kw):
    base = dict(nombre="Almuerzos", encabezado="Buenos días 🥙", especiales_nota="Con papa y jugo.",
                nota_pie="Paga por Nequi 3009876543.")
    base.update(kw)
    return SimpleNamespace(**base)


def _bloques(sopa=True):
    b = [
        {"titulo": "Menú 1", "texto": "Sopa\nPasta con carne\nJugo", "precio": 14000},
        {"titulo": "Menú 2", "texto": "Sopa\nPechuga asada\nJugo", "precio": 14000},
    ]
    if sopa:
        b.append({"titulo": "Sopa sola", "texto": "", "precio": 4000})
    return b


def _menu_ns(**kw):
    base = dict(nota_dia="", especiales_limpios=[], hora_domicilios_efectiva=None, fecha=None)
    base.setdefault("bloques", _bloques)
    base.update(kw)
    return SimpleNamespace(**base)


class RespuestasTests(SimpleTestCase):
    def test_formato_pesos(self):
        self.assertEqual(respuestas._pesos(18000), "$18.000")
        self.assertEqual(respuestas._pesos(1500000), "$1.500.000")
        self.assertEqual(respuestas._pesos(0), "$0")

    def test_formato_hora(self):
        self.assertEqual(respuestas._hora(time(15, 0)), "3 pm")
        self.assertEqual(respuestas._hora(time(6, 30)), "6:30 am")
        self.assertEqual(respuestas._hora(time(0, 0)), "12 am")
        self.assertEqual(respuestas._hora(time(12, 0)), "12 pm")

    def test_menu_del_dia_arma_el_mensaje(self):
        txt = respuestas.texto_menu_del_dia(_franja_ns(), _menu_ns(), bloques=_bloques())
        self.assertIn("Buenos días 🥙", txt)          # encabezado de la franja
        self.assertIn("*Menú 1*", txt)
        self.assertIn("Pasta con carne", txt)
        self.assertIn("*$14.000*", txt)
        self.assertIn("Sopa sola *$4.000*", txt)
        self.assertIn("Nequi", txt)                    # nota al pie de la franja

    def test_menu_del_dia_con_especiales(self):
        m = _menu_ns(especiales_limpios=[
            {"nombre": "Pechuga asada", "precio": 24000},
            {"nombre": "Pescado", "precio": 26000},
        ])
        txt = respuestas.texto_menu_del_dia(_franja_ns(), m, bloques=_bloques())
        self.assertIn("*Especiales*", txt)
        self.assertIn("Pechuga asada *$24.000*", txt)
        self.assertIn("Pescado *$26.000*", txt)
        self.assertIn("Con papa y jugo.", txt)

    def test_menu_del_dia_sin_sopa(self):
        txt = respuestas.texto_menu_del_dia(_franja_ns(), _menu_ns(), bloques=_bloques(sopa=False))
        self.assertNotIn("Sopa sola *", txt)

    def test_menu_del_dia_con_hora_domicilios(self):
        m = _menu_ns(hora_domicilios_efectiva=time(12, 30))
        txt = respuestas.texto_menu_del_dia(_franja_ns(), m, bloques=_bloques())
        self.assertIn("Los domicilios salen a partir de las 12:30 pm", txt)

    def test_menu_del_dia_sin_hora_domicilios_no_menciona(self):
        txt = respuestas.texto_menu_del_dia(_franja_ns(), _menu_ns(), bloques=_bloques())
        self.assertNotIn("domicilios", txt.lower())

    def test_textos_de_estado(self):
        self.assertIn("terminando", respuestas.texto_menu_en_preparacion().lower())
        self.assertIn("agotó", respuestas.texto_menu_agotado("El almuerzo"))
        self.assertIn("asesor", respuestas.texto_imagen_no_disponible("Desayunos").lower())

    def test_horarios(self):
        f = SimpleNamespace(
            nombre="Almuerzo", dias_texto="todos los días",
            hora_inicio=time(11, 30), hora_fin=time(15, 0),
        )
        txt = respuestas.texto_horarios([f])
        self.assertIn("Almuerzo", txt)
        self.assertIn("11:30 am", txt)
        self.assertIn("3 pm", txt)

    def test_horarios_vacios(self):
        self.assertIn("asesor", respuestas.texto_horarios([]).lower())

    def test_sin_servicio_incluye_horarios(self):
        f = SimpleNamespace(
            nombre="Almuerzo", dias_texto="L-V",
            hora_inicio=time(11, 0), hora_fin=time(15, 0),
        )
        self.assertIn("Almuerzo", respuestas.texto_sin_servicio([f]))

    def test_saludo_usa_el_nombre(self):
        self.assertIn("Doña Tere", respuestas.texto_saludo("Doña Tere"))


class _ConvFake:
    """Conversación de mentira: solo lo que toca el orquestador."""

    def __init__(self, contador=0):
        self.pk = 1
        self.numero = "573001112233"
        self.contador_baja_confianza = contador
        self.guardados = []

    def save(self, update_fields=None):
        self.guardados.append(update_fields)


@override_settings(WHATSAPP_WAHA={
    "ENABLED": True, "NOMBRE_NEGOCIO": "Doña Tere", "UMBRAL_BAJA_CONFIANZA": 2,
})
class ResponderAutomaticoTests(SimpleTestCase):
    def setUp(self):
        # Sin franjas complementarias (helados): eso tiene sus propias pruebas.
        parche = mock.patch.object(services, "complementarias_vigentes", return_value=[])
        parche.start()
        self.addCleanup(parche.stop)
        parche = mock.patch.object(services, "franja_complementaria_mencionada", return_value=None)
        parche.start()
        self.addCleanup(parche.stop)
        parche = mock.patch.object(services, "franja_de_imagen_mencionada", return_value=None)
        parche.start()
        self.addCleanup(parche.stop)
        # Sin recordatorio de saldo reciente salvo que la prueba diga otra cosa.
        self.recordatorio = mock.patch.object(services, "respondio_recordatorio", return_value=False)
        self.recordatorio.start()
        self.addCleanup(self.recordatorio.stop)
        # Sin pedido tomado a mano: eso tiene sus propias pruebas.
        self.ya_tomado = mock.patch.object(services, "_responder_pedido_ya_tomado", return_value=False)
        self.pedido_tomado = self.ya_tomado.start()
        self.addCleanup(self.ya_tomado.stop)

    def test_pedido_tomado_a_mano_responde_antes_que_lo_demas(self):
        self.pedido_tomado.return_value = True
        with mock.patch.object(services.ia, "ia_habilitada", return_value=False),              mock.patch.object(services.intenciones, "detectar_intencion") as intencion:
            self.assertEqual(services._responder_automatico(conversacion=_ConvFake(), texto="sí"), "respuesta")
        intencion.assert_not_called()

    def _con_recordatorio(self):
        self.recordatorio.stop()
        parche = mock.patch.object(services, "respondio_recordatorio", return_value=True)
        parche.start()
        self.addCleanup(parche.stop)

    def test_pide_nequi_o_daviplata_responde_los_datos_de_pago(self):
        for texto in ["dame el nequi", "¿a qué daviplata le consigno?", "cuál es la llave bre b",
                      "como le pago?", "quiero pagar"]:
            conv = _ConvFake(contador=1)
            with mock.patch("apps.whatsapp_bot.services.encolar_envio") as enc:
                r = services._responder_automatico(conversacion=conv, texto=texto)
            self.assertEqual(r, "respuesta", texto)
            self.assertIn(respuestas.NUMERO_PAGOS, enc.call_args.kwargs["texto"], texto)
            self.assertEqual(conv.contador_baja_confianza, 0, texto)

    def test_ya_pague_por_nequi_no_es_pedir_datos(self):
        self.assertFalse(intenciones.pide_datos_pago("ya te pagué por nequi"))
        self.assertFalse(intenciones.pide_datos_pago("te mandé el comprobante de nequi"))
        self.assertFalse(intenciones.pide_datos_pago("hola, qué hay de almuerzo"))

    def test_pedido_con_medio_de_pago_sigue_siendo_pedido(self):
        conv = _ConvFake()
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch("apps.whatsapp_bot.services.obtener_borrador_abierto", return_value=None), \
             mock.patch("apps.whatsapp_bot.services._responder_con_ia", return_value="respuesta") as con_ia:
            services._responder_automatico(conversacion=conv, texto="2 almuerzos, pago por nequi")
        con_ia.assert_called_once()

    def test_tras_recordatorio_respuesta_suelta_la_atiende_una_persona(self):
        self._con_recordatorio()
        conv = _ConvFake()
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch("apps.whatsapp_bot.services.obtener_borrador_abierto", return_value=None), \
             mock.patch("apps.whatsapp_bot.services._responder_con_ia") as con_ia, \
             mock.patch("apps.whatsapp_bot.services.traspasar_a_humano") as tr, \
             mock.patch("apps.whatsapp_bot.services.encolar_envio") as enc:
            r = services._responder_automatico(conversacion=conv, texto="el viernes te cancelo todo")
        self.assertEqual(r, "traspaso")
        con_ia.assert_not_called()
        self.assertIn("recordatorio de saldo", tr.call_args.kwargs["motivo"])
        self.assertNotIn("menú", enc.call_args.kwargs["texto"].lower())

    def test_tras_recordatorio_por_nequi_manda_los_datos_aunque_traiga_numero(self):
        self._con_recordatorio()
        conv = _ConvFake()
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch("apps.whatsapp_bot.services.obtener_borrador_abierto", return_value=None), \
             mock.patch("apps.whatsapp_bot.services.encolar_envio") as enc:
            services._responder_automatico(conversacion=conv, texto="listo, le pago 20 mil por nequi")
        self.assertIn(respuestas.NUMERO_PAGOS, enc.call_args.kwargs["texto"])

    def test_tras_recordatorio_ya_pague_va_a_la_ia_como_pago_reportado(self):
        self._con_recordatorio()
        conv = _ConvFake()
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch("apps.whatsapp_bot.services.obtener_borrador_abierto", return_value=None), \
             mock.patch("apps.whatsapp_bot.services._responder_con_ia", return_value="respuesta") as con_ia, \
             mock.patch("apps.whatsapp_bot.services.traspasar_a_humano") as tr:
            services._responder_automatico(conversacion=conv, texto="listo, ya le transferí")
        con_ia.assert_called_once()
        tr.assert_not_called()

    def test_saludo_encola_bienvenida_y_resetea(self):
        conv = _ConvFake(contador=1)
        with mock.patch("apps.whatsapp_bot.services.encolar_envio") as enc:
            r = services._responder_automatico(conversacion=conv, texto="hola buenas")
        self.assertEqual(r, "respuesta")
        self.assertIn("Doña Tere", enc.call_args.kwargs["texto"])
        self.assertEqual(conv.contador_baja_confianza, 0)

    @mock.patch.object(services, "productos_agotados", new=lambda **k: set())
    def test_menu_con_menu_publicado(self):
        conv = _ConvFake()
        franja = _franja_ns(nombre="Almuerzos", es_menu=True)
        menu_dia = _menu_ns(estado="publicado")
        with mock.patch("apps.whatsapp_bot.services.contenido_vigente",
                        return_value=(franja, menu_dia)), \
             mock.patch("apps.whatsapp_bot.services.encolar_envio") as enc:
            services._responder_automatico(conversacion=conv, texto="¿qué hay hoy?")
        enc.assert_called_once()
        self.assertIn("*Menú 1*", enc.call_args.kwargs["texto"])

    def test_menu_en_borrador_avisa_en_preparacion(self):
        conv = _ConvFake()
        franja = _franja_ns(es_menu=True)
        menu_dia = _menu_ns(estado="borrador")
        with mock.patch("apps.whatsapp_bot.services.contenido_vigente",
                        return_value=(franja, menu_dia)), \
             mock.patch("apps.whatsapp_bot.services.encolar_envio") as enc:
            services._responder_automatico(conversacion=conv, texto="menú")
        self.assertIn("terminando", enc.call_args.kwargs["texto"].lower())

    def test_menu_agotado(self):
        conv = _ConvFake()
        franja = _franja_ns(nombre="El almuerzo", es_menu=True)
        menu_dia = _menu_ns(estado="agotado")
        with mock.patch("apps.whatsapp_bot.services.contenido_vigente",
                        return_value=(franja, menu_dia)), \
             mock.patch("apps.whatsapp_bot.services.encolar_envio") as enc:
            services._responder_automatico(conversacion=conv, texto="menú")
        self.assertIn("agotó", enc.call_args.kwargs["texto"])

    def test_menu_sin_franja_responde_sin_servicio(self):
        conv = _ConvFake()
        with mock.patch("apps.whatsapp_bot.services.contenido_vigente", return_value=(None, None)), \
             mock.patch("apps.whatsapp_bot.services.franjas_activas", return_value=[]), \
             mock.patch("apps.whatsapp_bot.services.encolar_envio") as enc:
            services._responder_automatico(conversacion=conv, texto="menú")
        self.assertIn("no tenemos servicio", enc.call_args.kwargs["texto"].lower())

    def test_cuanto_debo_responde_estado_de_cuenta(self):
        conv = _ConvFake()
        with mock.patch("apps.whatsapp_bot.services.texto_cuenta_por_chat", return_value="CUENTA") as tc, \
             mock.patch("apps.whatsapp_bot.services.encolar_envio") as enc:
            r = services._responder_automatico(conversacion=conv, texto="¿cuánto debo?")
        self.assertEqual(r, "respuesta")
        tc.assert_called_once_with(conv)
        self.assertTrue(enc.call_args.kwargs["texto"].startswith("CUENTA"))
        self.assertIn(respuestas.NUMERO_PAGOS, enc.call_args.kwargs["texto"])

    def test_saldo_con_pago_reportado_va_a_la_ia(self):
        conv = _ConvFake()
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch("apps.whatsapp_bot.services.obtener_borrador_abierto", return_value=None), \
             mock.patch("apps.whatsapp_bot.services._responder_con_ia", return_value="respuesta") as con_ia, \
             mock.patch("apps.whatsapp_bot.services.texto_cuenta_por_chat") as tc:
            services._responder_automatico(conversacion=conv, texto="ya pagué el saldo por nequi")
        con_ia.assert_called_once()
        tc.assert_not_called()

    def test_no_entendido_reintenta_una_vez(self):
        conv = _ConvFake(contador=0)
        with mock.patch("apps.whatsapp_bot.services.encolar_envio") as enc:
            r = services._responder_automatico(conversacion=conv, texto="xyzzy plugh")
        self.assertEqual(r, "respuesta")
        self.assertEqual(conv.contador_baja_confianza, 1)
        self.assertIn("no estoy seguro", enc.call_args.kwargs["texto"].lower())

    def test_segundo_no_entendido_traspasa(self):
        conv = _ConvFake(contador=1)
        with mock.patch("apps.whatsapp_bot.services.encolar_envio"), \
             mock.patch("apps.whatsapp_bot.services.traspasar_a_humano") as tr:
            r = services._responder_automatico(conversacion=conv, texto="asdfgh qwerty")
        self.assertEqual(r, "traspaso")
        tr.assert_called_once()
        self.assertEqual(conv.contador_baja_confianza, 2)


# =========================================================================== #
#  FASE 3 — parte 1: motor de franjas + menú del día (con base de datos)
# =========================================================================== #

@override_settings(WHATSAPP_WAHA=CONF_ENVIO)
class ColaEnviosNoRepiteTests(TestCase):
    def test_si_falla_el_registro_tras_enviar_no_se_reenvia(self):
        envio = Envio.objects.create(numero="573001112233", texto="Hola")
        with mock.patch("apps.whatsapp_bot.waha_api.enviar_texto", return_value="OUT") as enviar,              mock.patch("apps.whatsapp_bot.services.registrar_mensaje",
                        side_effect=RuntimeError("bandeja caída")):
            services.procesar_envios_pendientes()
            services.procesar_envios_pendientes()
        enviar.assert_called_once()
        envio.refresh_from_db()
        self.assertEqual(envio.estado, Envio.Estado.ENVIADO)


class ContenidoVigenteDBTests(TestCase):
    """Usa las 3 franjas por defecto que crea la migración 0006."""

    def setUp(self):
        self.almuerzo = Franja.objects.get(clave="almuerzo")

    def test_almuerzo_sin_menu_cargado(self):
        franja, md = menu.contenido_vigente(momento=datetime(2026, 9, 7, 13, 0))
        self.assertEqual(franja, self.almuerzo)
        self.assertIsNone(md)

    def test_almuerzo_con_menu_publicado(self):
        MenuDia.objects.create(
            fecha=date(2026, 9, 7), franja=self.almuerzo, estado=MenuDia.Estado.PUBLICADO,
        )
        franja, md = menu.contenido_vigente(momento=datetime(2026, 9, 7, 13, 0))
        self.assertEqual(md.estado, "publicado")

    def test_desayuno_es_franja_de_imagen(self):
        franja, md = menu.contenido_vigente(momento=datetime(2026, 9, 7, 9, 0))
        self.assertEqual(franja.clave, "desayuno")
        self.assertFalse(franja.es_menu)
        self.assertIsNone(md)

    def test_fuera_de_todo_horario(self):
        franja, md = menu.contenido_vigente(momento=datetime(2026, 9, 7, 4, 0))
        self.assertIsNone(franja)
        self.assertIsNone(md)


class GuardarMenuDiaTests(TestCase):
    def setUp(self):
        self.almuerzo = Franja.objects.get(clave="almuerzo")
        # Los ítems (Menú 1, Menú 2, Sopa sola) los crea la migración 0011.
        self.items = {i.nombre: i for i in self.almuerzo.items_menu.all()}
        self.m1, self.m2 = self.items["Menú 1"], self.items["Menú 2"]

    def _contenido(self, **texto):
        base = {
            self.m1.pk: {"texto": texto.get("m1", "Pasta con carne"), "incluir": True},
            self.m2.pk: {"texto": texto.get("m2", "Pechuga asada"), "incluir": True},
        }
        return base

    def test_guarda_y_publica(self):
        md = services.guardar_menu_dia(
            fecha=date(2026, 9, 7), franja=self.almuerzo, contenido=self._contenido(),
            precios={self.m1.pk: "14000", self.m2.pk: "14000"},
            especiales=[{"nombre": "Pechuga", "precio": 24000}],
            estado=MenuDia.Estado.PUBLICADO,
        )
        self.assertEqual(md.estado, "publicado")
        self.m1.refresh_from_db()
        self.assertEqual(self.m1.precio, Decimal("14000"))
        self.assertEqual(md.especiales[0]["nombre"], "Pechuga")
        self.assertEqual(md.especiales[0]["precio"], 24000)

    def test_actualiza_el_mismo_dia_sin_duplicar(self):
        services.guardar_menu_dia(fecha=date(2026, 9, 7), franja=self.almuerzo,
                                  contenido=self._contenido(), especiales=[])
        services.guardar_menu_dia(fecha=date(2026, 9, 7), franja=self.almuerzo,
                                  contenido=self._contenido(m1="Otra cosa"), especiales=[])
        self.assertEqual(MenuDia.objects.filter(fecha=date(2026, 9, 7)).count(), 1)

    def test_publicar_solo_especiales(self):
        """Hay días sin menús numerados: solo especiales."""
        md = services.guardar_menu_dia(
            fecha=date(2026, 9, 10), franja=self.almuerzo,
            contenido={self.m1.pk: {"texto": "", "incluir": False},
                       self.m2.pk: {"texto": "", "incluir": False}},
            especiales=[{"nombre": "Pechuga", "precio": 24000}], estado=MenuDia.Estado.PUBLICADO,
        )
        self.assertEqual(md.estado, MenuDia.Estado.PUBLICADO)
        texto = respuestas.texto_menu_del_dia(self.almuerzo, md)
        self.assertIn("*Especiales*", texto)
        self.assertNotIn("Menú 1", texto)

    def test_publicar_sin_menus_ni_especiales_falla(self):
        with self.assertRaisesMessage(ValidationError, "al menos un menú o agregar un especial"):
            services.guardar_menu_dia(
                fecha=date(2026, 9, 11), franja=self.almuerzo,
                contenido={self.m1.pk: {"texto": "", "incluir": False},
                           self.m2.pk: {"texto": "", "incluir": False}},
                especiales=[], estado=MenuDia.Estado.PUBLICADO,
            )

    def test_publicar_sin_datos_falla(self):
        with self.assertRaises(ValidationError):
            services.guardar_menu_dia(
                fecha=date(2026, 9, 8), franja=self.almuerzo,
                contenido={self.m1.pk: {"texto": "", "incluir": True},
                           self.m2.pk: {"texto": "", "incluir": True}},
                especiales=[], estado=MenuDia.Estado.PUBLICADO,
            )

    def test_precio_negativo_falla(self):
        with self.assertRaises(ValidationError):
            services.guardar_menu_dia(
                fecha=date(2026, 9, 9), franja=self.almuerzo,
                contenido=self._contenido(), precios={self.m1.pk: "-5"}, especiales=[],
            )

    def test_limpiar_especiales_descarta_filas_vacias(self):
        filas = [("Pechuga", "24000"), ("", "999"), ("   ", ""), ("Pescado", "26000")]
        out = services.limpiar_especiales(filas)
        self.assertEqual([e["nombre"] for e in out], ["Pechuga", "Pescado"])

    def test_menu_dia_anterior(self):
        services.guardar_menu_dia(fecha=date(2026, 9, 5), franja=self.almuerzo,
                                  contenido=self._contenido(), especiales=[])
        prev = services.menu_dia_anterior(fecha=date(2026, 9, 7), franja=self.almuerzo)
        self.assertEqual(prev.fecha, date(2026, 9, 5))

    def test_anadir_item_menu_crea_renglon(self):
        item = services.crear_item_menu(franja=self.almuerzo, nombre="Menú 3", precio="15000")
        self.assertEqual(item.orden, 4)
        self.assertEqual(item.precio, Decimal("15000"))
        self.assertIn("Menú 3", {i.nombre for i in self.almuerzo.items_menu.all()})

    def test_editar_item_menu_cambia_precio(self):
        services.editar_item_menu(item=self.m1, precio="16000")
        self.m1.refresh_from_db()
        self.assertEqual(self.m1.precio, Decimal("16000"))


# =========================================================================== #
#  FASE 3 — parte 2: hora de domicilios, imágenes, ajustes de franja por día
# =========================================================================== #

@override_settings(WHATSAPP_WAHA=CONF_ENVIO)
class WahaApiImagenTests(SimpleTestCase):
    def test_envia_imagen_con_caption(self):
        resp = RespuestaFalsa(json.dumps({"id": "true_573..._IMG9"}).encode())
        with mock.patch(
            "apps.whatsapp_bot.waha_api.urllib.request.urlopen", return_value=resp
        ) as urlopen:
            id_mensaje = waha_api.enviar_imagen(
                numero="573001112233", url="https://x.test/m.jpg", caption="Menú de hoy"
            )
        self.assertEqual(id_mensaje, "true_573..._IMG9")
        cuerpo = json.loads(urlopen.call_args[0][0].data)
        self.assertEqual(cuerpo["chatId"], "573001112233@c.us")
        self.assertEqual(cuerpo["file"]["url"], "https://x.test/m.jpg")
        self.assertEqual(cuerpo["caption"], "Menú de hoy")

    def test_rechaza_sin_url(self):
        with self.assertRaises(waha_api.EnvioRechazado):
            waha_api.enviar_imagen(numero="573001112233", url="")


class UrlImagenFranjaTests(SimpleTestCase):
    def _franja(self, ruta="img/menu/desayunos.jpg"):
        return SimpleNamespace(imagen_ruta=ruta)

    @override_settings(WHATSAPP_WAHA={**CONF_ENVIO, "PUBLIC_BASE_URL": "https://zeragest.test/"})
    def test_arma_la_url_publica(self):
        self.assertEqual(
            menu.url_imagen_franja(self._franja()),
            "https://zeragest.test/static/img/menu/desayunos.jpg",
        )

    @override_settings(WHATSAPP_WAHA={**CONF_ENVIO, "PUBLIC_BASE_URL": ""})
    def test_sin_base_publica_devuelve_vacio(self):
        self.assertEqual(menu.url_imagen_franja(self._franja()), "")

    @override_settings(WHATSAPP_WAHA={**CONF_ENVIO, "PUBLIC_BASE_URL": "https://z.test"})
    def test_sin_ruta_devuelve_vacio(self):
        self.assertEqual(menu.url_imagen_franja(self._franja(ruta="")), "")


@override_settings(WHATSAPP_WAHA={
    "ENABLED": True, "NOMBRE_NEGOCIO": "Doña Tere", "UMBRAL_BAJA_CONFIANZA": 2,
    "PUBLIC_BASE_URL": "https://z.test",
})
class ResponderMenuImagenTests(SimpleTestCase):
    def setUp(self):
        # Sin franjas complementarias (helados): eso tiene sus propias pruebas.
        parche = mock.patch.object(services, "complementarias_vigentes", return_value=[])
        parche.start()
        self.addCleanup(parche.stop)

    @mock.patch.object(services, "productos_agotados", new=lambda **k: set())
    def test_franja_imagen_con_url_encola_imagen(self):
        conv = _ConvFake()
        franja = SimpleNamespace(nombre="Desayunos", es_menu=False,
                                 mensaje_imagen="Menú de desayunos")
        with mock.patch("apps.whatsapp_bot.services.contenido_vigente",
                        return_value=(franja, None)), \
             mock.patch("apps.whatsapp_bot.menu.url_imagen_franja",
                        return_value="https://z.test/static/d.jpg"), \
             mock.patch("apps.whatsapp_bot.services.encolar_envio_imagen") as enc_img, \
             mock.patch("apps.whatsapp_bot.services.encolar_envio") as enc_txt:
            services._responder_menu(conversacion=conv)
        enc_img.assert_called_once()
        enc_txt.assert_not_called()

    @mock.patch.object(services, "productos_agotados", new=lambda **k: set())
    def test_franja_imagen_sin_url_cae_a_texto(self):
        conv = _ConvFake()
        franja = SimpleNamespace(nombre="Desayunos", es_menu=False, mensaje_imagen="")
        with mock.patch("apps.whatsapp_bot.services.contenido_vigente",
                        return_value=(franja, None)), \
             mock.patch("apps.whatsapp_bot.menu.url_imagen_franja", return_value=""), \
             mock.patch("apps.whatsapp_bot.services.encolar_envio_imagen") as enc_img, \
             mock.patch("apps.whatsapp_bot.services.encolar_envio") as enc_txt:
            services._responder_menu(conversacion=conv)
        enc_img.assert_not_called()
        enc_txt.assert_called_once()


class AjusteFranjaDiaTests(TestCase):
    def setUp(self):
        self.desayuno = Franja.objects.get(clave="desayuno")

    def test_abrir_cerrar_auto(self):
        d = date(2026, 9, 7)
        self.assertEqual(services.modo_franja_dia(fecha=d, franja=self.desayuno), "auto")
        services.ajustar_franja_dia(fecha=d, franja=self.desayuno, modo="cerrar")
        self.assertEqual(services.modo_franja_dia(fecha=d, franja=self.desayuno), "cerrar")
        services.ajustar_franja_dia(fecha=d, franja=self.desayuno, modo="abrir")
        self.assertEqual(services.modo_franja_dia(fecha=d, franja=self.desayuno), "abrir")
        services.ajustar_franja_dia(fecha=d, franja=self.desayuno, modo="auto")
        self.assertEqual(services.modo_franja_dia(fecha=d, franja=self.desayuno), "auto")

    def test_contenido_vigente_respeta_el_cierre(self):
        # domingo a las 9:00 → normalmente desayuno abre (dias 0-6)
        dom_9 = datetime(2026, 9, 6, 9, 0)
        franja, _ = menu.contenido_vigente(momento=dom_9)
        self.assertEqual(franja.clave, "desayuno")
        services.ajustar_franja_dia(fecha=date(2026, 9, 6), franja=self.desayuno, modo="cerrar")
        franja, _ = menu.contenido_vigente(momento=dom_9)
        self.assertIsNone(franja)

    def test_contenido_vigente_respeta_la_apertura_extra(self):
        rapida = Franja.objects.get(clave="rapida")  # V-D 18-22
        lun_19 = datetime(2026, 9, 7, 19, 0)  # lunes: normalmente cerrada
        self.assertIsNone(menu.contenido_vigente(momento=lun_19)[0])
        services.ajustar_franja_dia(fecha=date(2026, 9, 7), franja=rapida, modo="abrir")
        self.assertEqual(menu.contenido_vigente(momento=lun_19)[0].clave, "rapida")


class CrearEditarFranjaTests(TestCase):
    def _datos(self, **kw):
        base = dict(
            nombre="Cena", tipo="menu", dias="0123456",
            hora_inicio=time(19, 0), hora_fin=time(22, 0), hora_domicilios=None,
            imagen_ruta="", mensaje_imagen="", encabezado="Buenas noches",
            especiales_nota="", nota_pie="Paga por Nequi", activa=True, orden=9,
        )
        base.update(kw)
        return base

    def test_crea_franja_con_slug_automatico(self):
        f = services.crear_franja(datos=self._datos(nombre="Menú especial fin de semana"))
        self.assertEqual(f.clave, "menu-especial-fin-de-semana")
        self.assertIn(f, services.franjas_menu())

    def test_slug_se_desambigua(self):
        services.crear_franja(datos=self._datos(nombre="Cena"))
        f2 = services.crear_franja(datos=self._datos(nombre="Cena", hora_inicio=time(20, 0)))
        self.assertEqual(f2.clave, "cena-2")

    def test_no_crea_sin_dias(self):
        with self.assertRaises(ValidationError):
            services.crear_franja(datos=self._datos(dias=""))

    def test_imagen_exige_ruta(self):
        with self.assertRaises(ValidationError):
            services.crear_franja(datos=self._datos(tipo="imagen", imagen_ruta=""))

    def test_imagen_subida_basta_sin_ruta(self):
        f = services.crear_franja(datos=self._datos(tipo="imagen", imagen_ruta="", imagen="x.jpg"))
        self.assertEqual(f.tipo, "imagen")

    def test_editar_horas_de_franja_con_imagen_subida_y_sin_ruta(self):
        # El caso del desayuno: imagen subida desde el navegador, sin ruta.
        f = services.crear_franja(datos=self._datos(nombre="Desayuno", tipo="imagen", imagen_ruta="x.jpg"))
        Franja.objects.filter(pk=f.pk).update(imagen="whatsapp/franjas/d.jpg", imagen_ruta="")
        f.refresh_from_db()
        services.editar_franja(franja=f, datos={"hora_inicio": time(6, 30), "imagen_ruta": ""})
        f.refresh_from_db()
        self.assertEqual(f.hora_inicio, time(6, 30))

    def test_editar_quitando_la_imagen_sin_ruta_falla(self):
        f = services.crear_franja(datos=self._datos(nombre="Desayuno", tipo="imagen", imagen_ruta="x.jpg"))
        Franja.objects.filter(pk=f.pk).update(imagen="whatsapp/franjas/d.jpg", imagen_ruta="")
        f.refresh_from_db()
        with self.assertRaises(ValidationError):
            services.editar_franja(franja=f, datos={"imagen": False, "imagen_ruta": ""})

    def test_editar_solo_los_textos_no_pisa_lo_demas(self):
        almuerzo = Franja.objects.get(clave="almuerzo")
        antes_horas = (almuerzo.hora_inicio, almuerzo.hora_fin)
        services.editar_franja(franja=almuerzo, datos={"nota_pie": "Nuevo Nequi 3001234567"})
        almuerzo.refresh_from_db()
        self.assertEqual(almuerzo.nota_pie, "Nuevo Nequi 3001234567")
        self.assertEqual((almuerzo.hora_inicio, almuerzo.hora_fin), antes_horas)

    def test_franjas_menu_devuelve_solo_tipo_menu_activas(self):
        services.crear_franja(datos=self._datos(nombre="Cena", tipo="menu"))
        services.crear_franja(datos=self._datos(nombre="Onces", tipo="imagen", imagen_ruta="x.jpg"))
        claves = {f.clave for f in services.franjas_menu()}
        self.assertIn("almuerzo", claves)
        self.assertIn("cena", claves)
        self.assertNotIn("onces", claves)


# =========================================================================== #
#  FASE 4 — intérprete de IA, borrador de pedido, pagos reportados
# =========================================================================== #
class InterpretarMensajeTests(SimpleTestCase):
    """`ia.interpretar_mensaje` nunca llama a la red de verdad: se sustituye
    `_cliente_ia`."""

    def _respuesta_falsa(self, datos: dict, tokens_in=12, tokens_out=8):
        bloque = SimpleNamespace(type="text", text=json.dumps(datos))
        uso = SimpleNamespace(input_tokens=tokens_in, output_tokens=tokens_out)
        return SimpleNamespace(content=[bloque], usage=uso)

    def test_interpreta_pedido(self):
        datos = {
            "intencion": "pedido",
            "items": [{"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": ""}],
            "apartamento": "", "pago_metodo": "", "pago_valor": -1, "pago_referencia": "",
        }
        cliente_falso = mock.Mock()
        cliente_falso.messages.create.return_value = self._respuesta_falsa(datos)
        with mock.patch("apps.whatsapp_bot.ia._cliente_ia", return_value=cliente_falso):
            resultado = ia.interpretar_mensaje(
                texto="quiero un menu 1", candidatos=[{"nombre": "Menú 1", "precio": 14000}]
            )
        self.assertEqual(resultado["intencion"], "pedido")
        self.assertEqual(resultado["_meta"]["tokens_entrada"], 12)
        self.assertEqual(resultado["_meta"]["tokens_salida"], 8)

    def test_prompt_muestra_lo_que_incluye_el_producto(self):
        prompt = ia._system_prompt(candidatos=[
            {"nombre": "Desayuno completo", "precio": 12000,
             "descripcion": "pan o arepa, chocolate o jugo de naranja"},
            {"nombre": "Arepa de huevo", "precio": 5000},
        ], contexto="")
        self.assertIn(
            "- «Desayuno completo» — $12000 — incluye: pan o arepa, chocolate o jugo de naranja",
            prompt,
        )
        self.assertIn("- «Arepa de huevo» — $5000\n", prompt)
        self.assertIn("NUNCA como otro ítem", prompt)

    def test_error_de_red_se_traduce_a_iaerror(self):
        import anthropic

        cliente_falso = mock.Mock()
        cliente_falso.messages.create.side_effect = anthropic.AnthropicError("sin conexión")
        with mock.patch("apps.whatsapp_bot.ia._cliente_ia", return_value=cliente_falso):
            with self.assertRaises(ia.IAError):
                ia.interpretar_mensaje(texto="hola", candidatos=[])

    def test_json_invalido_se_traduce_a_iaerror(self):
        cliente_falso = mock.Mock()
        cliente_falso.messages.create.return_value = SimpleNamespace(
            content=[SimpleNamespace(type="text", text="esto no es json")], usage=None
        )
        with mock.patch("apps.whatsapp_bot.ia._cliente_ia", return_value=cliente_falso):
            with self.assertRaises(ia.IAError):
                ia.interpretar_mensaje(texto="hola", candidatos=[])

    def test_sin_bloque_de_texto_falla(self):
        cliente_falso = mock.Mock()
        cliente_falso.messages.create.return_value = SimpleNamespace(content=[], usage=None)
        with mock.patch("apps.whatsapp_bot.ia._cliente_ia", return_value=cliente_falso):
            with self.assertRaises(ia.IAError):
                ia.interpretar_mensaje(texto="hola", candidatos=[])

    def _llamar(self, modelo, stop_reason="end_turn", imagen=False, **respuesta):
        cliente = mock.Mock()
        cliente.messages.create.return_value = SimpleNamespace(
            stop_reason=stop_reason, usage=None,
            content=[SimpleNamespace(type="thinking", thinking=""),
                     SimpleNamespace(type="text", text='{"intencion": "otro"}')],
        )
        with mock.patch("apps.whatsapp_bot.ia._cliente_ia", return_value=cliente):
            if imagen:
                datos = ia.interpretar_imagen(imagen_bytes=b"x", mime_type="image/png", modelo=modelo)
            else:
                datos = ia.interpretar_mensaje(texto="hola", candidatos=[], modelo=modelo)
        return datos, cliente.messages.create.call_args.kwargs

    def test_el_esfuerzo_solo_se_manda_a_haiku_5_5(self):
        with override_settings(WHATSAPP_IA={"ENABLED": True}):
            self.assertNotIn("effort", self._llamar("claude-haiku-4-5")[1]["output_config"])
            self.assertEqual(self._llamar("claude-haiku-5-5")[1]["output_config"]["effort"], "low")
            self.assertEqual(self._llamar("claude-haiku-5-5", imagen=True)[1]["output_config"]["effort"], "low")
        with override_settings(WHATSAPP_IA={"ENABLED": True, "ESFUERZO": "medium"}):
            self.assertEqual(self._llamar("claude-haiku-5-5")[1]["output_config"]["effort"], "medium")

    def test_haiku_5_5_responde_despues_de_pensar(self):
        datos, pedido = self._llamar("claude-haiku-5-5")
        self.assertEqual(datos["intencion"], "otro")
        self.assertNotIn("temperature", pedido)
        self.assertNotIn("thinking", pedido)

    def test_si_se_niega_o_sale_cortada_es_iaerror(self):
        for motivo in ("refusal", "max_tokens"):
            with self.subTest(motivo=motivo), self.assertRaises(ia.IAError):
                self._llamar("claude-haiku-5-5", stop_reason=motivo)

    def test_comparar_modelos_no_gasta_sin_confirmar(self):
        from io import StringIO

        from django.core.management import call_command

        from .management.commands import comparar_modelos_ia as comparar

        with mock.patch("apps.whatsapp_bot.ia._cliente_ia") as cliente:
            call_command("comparar_modelos_ia", stdout=StringIO())
            cliente.assert_not_called()
            datos = {k: [] for k in ia.ESQUEMA_INTERPRETACION["required"]}
            datos.update(intencion="otro", entrega_tipo="", entrega_hora="", apartamento="", pago_metodo="",
                         pago_valor=-1, pago_referencia="")
            cliente.return_value.messages.create.return_value = self._respuesta_falsa(datos)
            salida = StringIO()
            call_command("comparar_modelos_ia", "--confirmar", stdout=salida)
        self.assertEqual(cliente.return_value.messages.create.call_count,
                         len(comparar.CASOS) * len(comparar.VARIANTES))
        self.assertIn("claude-haiku-5-5 low | 1/", salida.getvalue())  # solo el saludo es «otro» sin ítems

    def test_ia_habilitada_lee_el_flag(self):
        with override_settings(WHATSAPP_IA={"ENABLED": True, "MODELO": "claude-haiku-4-5"}):
            self.assertTrue(ia.ia_habilitada())
        with override_settings(WHATSAPP_IA={"ENABLED": False, "MODELO": "claude-haiku-4-5"}):
            self.assertFalse(ia.ia_habilitada())


class DetectarConfirmacionTests(SimpleTestCase):
    def test_si(self):
        for t in ["si", "Sí!", "dale", "confirmo", "de una", "vale"]:
            self.assertEqual(intenciones.detectar_confirmacion(t), "si", t)

    def test_no(self):
        for t in ["no", "mejor no", "No gracias", "no, mejor no", "cancelalo", "cancela eso por favor"]:
            self.assertEqual(intenciones.detectar_confirmacion(t), "no", t)

    def test_ambiguo_no_es_ni_si_ni_no(self):
        self.assertEqual(intenciones.detectar_confirmacion("quiero agregar una gaseosa"), "")
        self.assertEqual(intenciones.detectar_confirmacion("espera"), "")
        self.assertEqual(intenciones.detectar_confirmacion(""), "")

    def test_objecion_no_cancela_ni_confirma(self):
        # Caso real del apartamento 1424: el «no» dentro de la frase canceló el pedido.
        for t in [
            "Sí... Pero no sé está teniendo en cuenta el resto del pedido",
            "no, me faltó la fruta",
            "si pero falta el huevo",
            "sí, agrega también una arepa",
        ]:
            self.assertEqual(intenciones.detectar_confirmacion(t), "", t)

    def test_si_con_detalles_sigue_confirmando(self):
        for t in ["sí, con un billete de 20", "si dale", "Sí señor, listo"]:
            self.assertEqual(intenciones.detectar_confirmacion(t), "si", t)


class RespuestasFase4Tests(SimpleTestCase):
    def test_resumen_pedido(self):
        borrador = SimpleNamespace(
            items=[{
                "nombre": "Menú 1", "cantidad": 2,
                "precio_unitario": "14000", "observaciones": "sin cebolla",
            }],
            total=Decimal("28000"),
        )
        txt = respuestas.texto_resumen_pedido(borrador)
        self.assertIn("2x Menú 1", txt)
        self.assertIn("sin cebolla", txt)
        self.assertIn("$28.000", txt)
        self.assertIn("confirmas", txt.lower())

    def test_pedido_confirmado_incluye_el_total_y_no_el_numero(self):
        pedido = SimpleNamespace(pk=42, total=Decimal("28000"))
        txt = respuestas.texto_pedido_confirmado(pedido)
        self.assertNotIn("#", txt)
        self.assertIn("$28.000", txt)

    def test_items_no_encontrados_lista_los_nombres(self):
        txt = respuestas.texto_items_no_encontrados(["Pizza", "Sushi"])
        self.assertIn("Pizza", txt)
        self.assertIn("Sushi", txt)


class ResolverItemsTests(SimpleTestCase):
    def setUp(self):
        self.candidatos = [
            {"nombre": "Menú 1", "precio": Decimal("14000"), "producto_id": 21},
            {"nombre": "Menú 2", "precio": Decimal("14000"), "producto_id": 22},
        ]

    def test_tolera_el_precio_pegado_al_nombre(self):
        # Caso real: la IA devolvió «Menú 1 ($14000.00)» y el bot no lo reconocía.
        for nombre in ("Menú 1 ($14000.00)", "menu 1", "«Menú 1»", "Menú 1 — $14000", "MENÚ 1"):
            resueltos, no_reconocidos = services._resolver_items(
                [{"nombre_catalogo": nombre, "cantidad": 1, "observaciones": ""}], self.candidatos
            )
            self.assertEqual([r["producto_id"] for r in resueltos], [21], nombre)
            self.assertEqual(no_reconocidos, [], nombre)

    ESPECIALES = [
        {"nombre": "Menú 1", "precio": Decimal("14000"), "producto_id": 21},
        {"nombre": "Pechuga asada", "precio": Decimal("24000"), "producto_id": 61, "especial": True},
        {"nombre": "Carne a la plancha", "precio": Decimal("24000"), "producto_id": 62, "especial": True},
        {"nombre": "Costillitas BBQ", "precio": Decimal("24000"), "producto_id": 63, "especial": True},
    ]

    def test_especial_por_palabras(self):
        casos = {
            "especial de carne": 62, "una carne especial": 62, "carne asada": 62,
            "el especial de pollo": 61, "especial de pechuga": 61,
            "costillas": 63, "unas costillas bbq": 63,
        }
        for nombre, producto_id in casos.items():
            items = [{"nombre_catalogo": nombre, "cantidad": 1, "observaciones": ""}]
            resueltos, no_reconocidos = services._resolver_items(items, self.ESPECIALES)
            self.assertEqual([r["producto_id"] for r in resueltos], [producto_id], nombre)
            self.assertEqual(no_reconocidos, [], nombre)

    def test_especial_ambiguo_o_inexistente_no_adivina(self):
        for nombre in ("especial", "especial asado", "hamburguesa", "un especial de pescado"):
            items = [{"nombre_catalogo": nombre, "cantidad": 1, "observaciones": ""}]
            resueltos, no_reconocidos = services._resolver_items(items, self.ESPECIALES)
            self.assertEqual(resueltos, [], nombre)
            self.assertEqual(no_reconocidos, [nombre], nombre)

    def test_las_palabras_solo_buscan_entre_especiales(self):
        # «carne» no debe caer en un producto normal que no sea especial.
        candidatos = [{"nombre": "Hamburguesa de carne", "precio": Decimal("15000"), "producto_id": 31}]
        items = [{"nombre_catalogo": "especial de carne", "cantidad": 1, "observaciones": ""}]
        resueltos, _ = services._resolver_items(items, candidatos)
        self.assertEqual(resueltos, [])

    def test_prompt_marca_los_especiales(self):
        prompt = ia._system_prompt(candidatos=self.ESPECIALES, contexto="")
        self.assertIn("- «Carne a la plancha» — $24000 — especial del día", prompt)
        self.assertIn("- «Menú 1» — $14000\n", prompt)
        self.assertIn("«un especial de carne»", prompt)

    DESAYUNOS = [
        {"nombre": "Jugo de naranja", "precio": Decimal("3000"), "producto_id": 61},
        {"nombre": "Porcion de Fruta", "precio": Decimal("4000"), "producto_id": 62},
        {"nombre": "Huevo tibio", "precio": Decimal("5000"), "producto_id": 63},
        {"nombre": "Chocolate", "precio": Decimal("3000"), "producto_id": 64},
        {"nombre": "Porción de arroz desayuno", "precio": Decimal("1000"), "producto_id": 65},
        {"nombre": "Desayuno completo", "precio": Decimal("12000"), "producto_id": 66,
         "descripcion": "Caldo, huevos, chocolate o jugo, pan o arepa"},
    ]

    def test_huevo_solo_con_chocolate_son_dos_productos(self):
        """Caso real (17 nov): «Un huevo tibio blandito / Con chocolate» quedó como
        nota del huevo y el chocolate no se cobró."""
        items = [{"nombre_catalogo": "Huevo tibio", "cantidad": 1, "observaciones": "blandito, con chocolate"}]
        resueltos, _ = services._resolver_items(items, self.DESAYUNOS)
        self.assertEqual([(i["nombre"], i["cantidad"], i["observaciones"]) for i in resueltos],
                         [("Huevo tibio", 1, "blandito"), ("Chocolate", 1, "")])

    def test_huevo_con_arroz_suma_mil(self):
        items = [{"nombre_catalogo": "Huevo tibio", "cantidad": 2, "observaciones": "con arroz"}]
        resueltos, _ = services._resolver_items(items, self.DESAYUNOS)
        self.assertEqual([(i["nombre"], i["cantidad"], i["observaciones"]) for i in resueltos],
                         [("Huevo tibio", 2, "con arroz"), ("Porción de arroz desayuno", 2, "")])
        # Sin el producto del arroz creado, queda la nota para cocina.
        sin_arroz = [c for c in self.DESAYUNOS if c["producto_id"] != 65]
        resueltos, _ = services._resolver_items(items, sin_arroz)
        self.assertEqual([(i["nombre"], i["observaciones"]) for i in resueltos], [("Huevo tibio", "con arroz")])

    def test_desayuno_con_huevo_sigue_con_sus_opciones(self):
        items = [{"nombre_catalogo": "Desayuno completo", "cantidad": 1, "observaciones": "con chocolate"}]
        resueltos, _ = services._resolver_items(items, self.DESAYUNOS)
        self.assertEqual([(i["nombre"], i["observaciones"]) for i in resueltos],
                         [("Desayuno completo", "con chocolate")])

    def test_nombres_ambiguos_solo_por_nombre_exacto(self):
        candidatos = [
            {"nombre": "Jugo (mora)", "precio": Decimal("4000"), "producto_id": 51},
            {"nombre": "Jugo (lulo)", "precio": Decimal("4000"), "producto_id": 52},
        ]
        items = [{"nombre_catalogo": "jugo", "cantidad": 1, "observaciones": ""}]
        resueltos, no_reconocidos = services._resolver_items(items, candidatos)
        self.assertEqual(resueltos, [])
        self.assertEqual(no_reconocidos, ["jugo"])
        items = [{"nombre_catalogo": "Jugo (lulo)", "cantidad": 1, "observaciones": ""}]
        resueltos, _ = services._resolver_items(items, candidatos)
        self.assertEqual(resueltos[0]["producto_id"], 52)

    def test_lo_que_no_esta_en_el_catalogo_sigue_sin_pasar(self):
        items = [{"nombre_catalogo": "Menú 3 ($14000.00)", "cantidad": 1, "observaciones": ""}]
        resueltos, no_reconocidos = services._resolver_items(items, self.candidatos)
        self.assertEqual(resueltos, [])
        self.assertEqual(no_reconocidos, ["Menú 3 ($14000.00)"])

    def test_prompt_lista_el_nombre_sin_decimales_en_el_precio(self):
        prompt = ia._system_prompt(candidatos=self.candidatos, contexto="")
        self.assertIn("- «Menú 1» — $14000\n", prompt)
        self.assertNotIn("14000.00", prompt)

    def test_resuelve_items_validos(self):
        items_ia = [{"nombre_catalogo": "Menú 1", "cantidad": 2, "observaciones": "sin cebolla"}]
        resueltos, no_reconocidos = services._resolver_items(items_ia, self.candidatos)
        self.assertEqual(len(resueltos), 1)
        self.assertEqual(resueltos[0]["producto_id"], 21)
        self.assertEqual(resueltos[0]["cantidad"], 2)
        self.assertEqual(resueltos[0]["observaciones"], "sin cebolla")
        self.assertEqual(no_reconocidos, [])

    def test_descarta_nombres_que_no_coinciden_exacto(self):
        items_ia = [{"nombre_catalogo": "Pizza", "cantidad": 1, "observaciones": ""}]
        resueltos, no_reconocidos = services._resolver_items(items_ia, self.candidatos)
        self.assertEqual(resueltos, [])
        self.assertEqual(no_reconocidos, ["Pizza"])

    def test_mismo_producto_dos_veces_en_un_mensaje_suma_y_conserva_las_notas(self):
        items_ia = [
            {"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": "con chocolate"},
            {"nombre_catalogo": "Menú 2", "cantidad": 1, "observaciones": ""},
            {"nombre_catalogo": "Menú 1", "cantidad": 2, "observaciones": "con jugo"},
        ]
        resueltos, _ = services._resolver_items(items_ia, self.candidatos)
        self.assertEqual([(r["nombre"], r["cantidad"]) for r in resueltos], [("Menú 1", 3), ("Menú 2", 1)])
        self.assertEqual(resueltos[0]["observaciones"], "1 con chocolate / 2 con jugo")

    def test_repetido_sin_notas_solo_suma(self):
        items_ia = [{"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": ""}] * 2
        resueltos, _ = services._resolver_items(items_ia, self.candidatos)
        self.assertEqual(resueltos[0]["cantidad"], 2)
        self.assertEqual(resueltos[0]["observaciones"], "")

    def test_repetido_con_una_sola_nota_marca_el_otro_sin_nota(self):
        items_ia = [
            {"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": "sin cebolla"},
            {"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": ""},
        ]
        resueltos, _ = services._resolver_items(items_ia, self.candidatos)
        self.assertEqual(resueltos[0]["observaciones"], "1 sin cebolla / 1 sin nota")

    def test_descarta_cantidad_cero_o_negativa(self):
        items_ia = [{"nombre_catalogo": "Menú 1", "cantidad": 0, "observaciones": ""}]
        resueltos, no_reconocidos = services._resolver_items(items_ia, self.candidatos)
        self.assertEqual(resueltos, [])
        self.assertEqual(no_reconocidos, [])  # cantidad 0 no cuenta como "no reconocido"


class MenuEnVezDeEspecialTests(SimpleTestCase):
    """Caso real (4 nov): pidió lo que traen los menús y la IA eligió el especial
    con el mismo nombre, que cuesta más."""

    M1 = {"nombre": "Menú 1", "precio": 14000, "producto_id": 1,
          "contenido": "Chuleta apanada, Lenteja, Arroz"}
    M2 = {"nombre": "Menú 2", "precio": 14000, "producto_id": 2,
          "contenido": "Pechuga asada, Lenteja, Arroz"}
    CHULETA = {"nombre": "Chuleta", "precio": 24000, "producto_id": 8, "especial": True}
    PLANCHA = {"nombre": "Carne a la plancha", "precio": 24000, "producto_id": 9, "especial": True}
    PECHUGA = {"nombre": "Pechuga asada", "precio": 24000, "producto_id": 10, "especial": True}
    MENSAJE = "Veci dos chuleta aplanada con lenteja y una con pechuga sada lenteja las tres"

    def _candidatos(self):
        return [self.M1, self.M2, self.CHULETA, self.PLANCHA]

    def _resolver(self, nombre, texto):
        items, _ = services._resolver_items(
            [{"nombre_catalogo": nombre, "cantidad": 2, "observaciones": ""}],
            self._candidatos(), texto=texto,
        )
        return items[0]

    def test_con_acompanamiento_del_menu_no_se_cobra_como_especial(self):
        item = self._resolver("Chuleta", self.MENSAJE)
        self.assertEqual(item["nombre"], "Menú 1")
        self.assertEqual(item["precio_unitario"], "14000")
        self.assertEqual(item["cantidad"], 2)

    def test_nombre_aproximado_de_la_ia_tampoco_cae_en_el_especial(self):
        self.assertEqual(self._resolver("Chuleta aplanada", self.MENSAJE)["nombre"], "Menú 1")

    def test_si_dice_especial_es_el_especial(self):
        self.assertEqual(self._resolver("Chuleta", "dos chuletas especiales")["nombre"], "Chuleta")

    def test_especial_que_ningun_menu_trae_sigue_siendo_especial(self):
        self.assertEqual(
            self._resolver("Carne a la plancha", "una carne a la plancha")["nombre"],
            "Carne a la plancha",
        )

    def test_si_dos_menus_lo_traen_no_adivina(self):
        candidatos = [self.M1, {**self.M2, "contenido": "Chuleta asada"}, self.CHULETA]
        self.assertEqual(
            services._menu_o_especial(self.CHULETA, "una chuleta", candidatos),
            (self.CHULETA, None),
        )

    def test_solo_el_nombre_del_plato_queda_por_aclarar(self):
        """Hoy la pechuga asada está en el Menú 2 y de especial."""
        for nombre_ia in ("Pechuga asada", "Menú 2"):
            items, _ = services._resolver_items(
                [{"nombre_catalogo": nombre_ia, "cantidad": 1, "observaciones": ""}],
                [self.M1, self.M2, self.PECHUGA], texto="pechuga asada",
            )
            self.assertEqual(items[0]["nombre"], "Pechuga asada", nombre_ia)
            self.assertEqual(items[0]["aclarar_menu"]["nombre"], "Menú 2", nombre_ia)

    def test_dice_especial_no_se_pregunta(self):
        items, _ = services._resolver_items(
            [{"nombre_catalogo": "Pechuga asada", "cantidad": 1, "observaciones": ""}],
            [self.M1, self.M2, self.PECHUGA], texto="una pechuga asada especial",
        )
        self.assertEqual(items[0]["nombre"], "Pechuga asada")
        self.assertNotIn("aclarar_menu", items[0])

    def test_dice_menu_no_se_pregunta(self):
        items, _ = services._resolver_items(
            [{"nombre_catalogo": "Menú 2", "cantidad": 1, "observaciones": ""}],
            [self.M1, self.M2, self.PECHUGA], texto="un almuerzo con pechuga asada",
        )
        self.assertEqual(items[0]["nombre"], "Menú 2")
        self.assertNotIn("aclarar_menu", items[0])

    def test_dice_menu_pero_la_ia_eligio_especial_se_pregunta(self):
        items, _ = services._resolver_items(
            [{"nombre_catalogo": "Pechuga asada", "cantidad": 1, "observaciones": ""}],
            [self.M1, self.M2, self.PECHUGA], texto="un menu 1 y una pechuga asada",
        )
        self.assertEqual(items[0]["aclarar_menu"]["nombre"], "Menú 2")

    def test_elige_menu_cambia_producto_y_precio(self):
        borrador = SimpleNamespace(items=services._resolver_items(
            [{"nombre_catalogo": "Pechuga asada", "cantidad": 2, "observaciones": "sin sal"}],
            [self.M1, self.M2, self.PECHUGA], texto="dos pechuga asada",
        )[0])
        services._aplicar_aclaracion(borrador, intenciones.ELIGE_MENU)
        item = borrador.items[0]
        self.assertEqual((item["nombre"], item["producto_id"], item["precio_unitario"]), ("Menú 2", 2, "14000"))
        self.assertEqual((item["cantidad"], item["observaciones"]), (2, "sin sal"))
        self.assertNotIn("aclarar_menu", item)

    def test_elige_especial_conserva_producto_y_precio(self):
        borrador = SimpleNamespace(items=services._resolver_items(
            [{"nombre_catalogo": "Pechuga asada", "cantidad": 1, "observaciones": ""}],
            [self.M1, self.M2, self.PECHUGA], texto="pechuga asada",
        )[0])
        services._aplicar_aclaracion(borrador, intenciones.ELIGE_ESPECIAL)
        self.assertEqual(borrador.items[0]["producto_id"], 10)
        self.assertEqual(borrador.items[0]["precio_unitario"], "24000")
        self.assertNotIn("aclarar_menu", borrador.items[0])

    def test_elige_menu_que_ya_pidio_queda_en_una_linea(self):
        items, _ = services._resolver_items(
            [{"nombre_catalogo": "Menú 2", "cantidad": 1, "observaciones": ""},
             {"nombre_catalogo": "Pechuga asada", "cantidad": 1, "observaciones": ""}],
            [self.M1, self.M2, self.PECHUGA], texto="pechuga asada",
        )
        por_aclarar = [it for it in items if it.get("aclarar_menu")]
        self.assertTrue(por_aclarar)
        borrador = SimpleNamespace(items=items)
        while services._items_por_aclarar(borrador):
            services._aplicar_aclaracion(borrador, intenciones.ELIGE_MENU)
        self.assertEqual(len(borrador.items), 1)
        self.assertEqual(borrador.items[0]["cantidad"], 2)

    def test_la_pregunta_muestra_las_dos_opciones_con_precio(self):
        items, _ = services._resolver_items(
            [{"nombre_catalogo": "Pechuga asada", "cantidad": 1, "observaciones": ""}],
            [self.M1, self.M2, self.PECHUGA], texto="pechuga asada",
        )
        texto = respuestas.texto_aclarar_menu_o_especial(items[0])
        self.assertIn("*Menú 2* — $14.000", texto)
        self.assertIn("*especial* — $24.000", texto)

    def test_lee_la_respuesta_a_menu_o_especial(self):
        casos = {
            "el especial": intenciones.ELIGE_ESPECIAL,
            "del menú 2": intenciones.ELIGE_MENU,
            "almuerzo": intenciones.ELIGE_MENU,
            "1": intenciones.ELIGE_MENU,
            "2": intenciones.ELIGE_ESPECIAL,
            "la segunda": intenciones.ELIGE_ESPECIAL,
            "el de 24": intenciones.ELIGE_ESPECIAL,
            "14.000": intenciones.ELIGE_MENU,
            "24 mil": intenciones.ELIGE_ESPECIAL,
            "qué trae cada uno?": "",
        }
        for texto, esperado in casos.items():
            self.assertEqual(
                intenciones.detectar_menu_o_especial(texto, precio_menu="14000", precio_especial="24000"),
                esperado, texto,
            )

    def test_el_menu_pedido_no_se_toca(self):
        self.assertEqual(self._resolver("Menú 2", "un menu 2")["nombre"], "Menú 2")

    def test_las_reglas_estan_en_el_prompt(self):
        prompt = ia._system_prompt(candidatos=self._candidatos(), contexto="")
        self.assertIn("MENÚS Y ESPECIALES", prompt)
        self.assertIn("Cuenta TODOS los platos", prompt)


@override_settings(WHATSAPP_IA={"ENABLED": True})
class AclararMenuOEspecialFlowTests(TestCase):
    """Escribe solo «pechuga asada» y hoy está en el Menú 2 y de especial."""

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001114444", cliente_id=5)
        candidatos = [
            {"nombre": "Menú 2", "precio": Decimal("14000"), "producto_id": 2,
             "contenido": "Pechuga asada, Lenteja"},
            {"nombre": "Pechuga asada", "precio": Decimal("24000"), "producto_id": 10, "especial": True},
        ]
        for nombre, valor in (
            ("catalogo_vigente", candidatos),
            ("metodos_pago_bot", METODOS),
            ("saldo_por_recordar", Decimal("0")),
            ("carga_a_cuenta", False),
            ("_aplicar_precio_acordado", None),
        ):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)

    def _pedir(self, *, cantidad=2):
        datos = {
            "intencion": "pedido",
            "items": [{"nombre_catalogo": "Pechuga asada", "cantidad": cantidad, "observaciones": ""}],
            "apartamento": "", "pago_metodo": "", "pago_valor": -1, "pago_referencia": "",
        }
        with mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_intencion_pedido(
                conversacion=self.conv, datos=datos, borrador=None, texto="dos pechuga asada",
            )
        return enc.call_args.kwargs["texto"]

    def _responder(self, texto):
        with mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto=texto)
        return enc.call_args.kwargs["texto"] if enc.called else ""

    def test_pregunta_antes_de_seguir_con_el_pedido(self):
        texto = self._pedir()
        self.assertIn("*Menú 2* — $14.000", texto)
        self.assertIn("*especial* — $24.000", texto)
        self.assertEqual(BorradorPedido.objects.get().estado, BorradorPedido.Estado.ARMANDO)

    def test_responde_la_opcion_del_menu(self):
        self._pedir()
        siguiente = self._responder("1")
        item = BorradorPedido.objects.get().items[0]
        self.assertEqual((item["nombre"], item["cantidad"], item["precio_unitario"]), ("Menú 2", 2, "14000"))
        self.assertNotIn("de dos formas", siguiente)

    def test_responde_que_es_el_especial(self):
        self._pedir()
        self._responder("el especial")
        item = BorradorPedido.objects.get().items[0]
        self.assertEqual((item["nombre"], item["precio_unitario"]), ("Pechuga asada", "24000"))
        self.assertNotIn("aclarar_menu", item)

    def test_si_trae_algo_mas_tambien_va_a_la_ia(self):
        self._pedir()
        with mock.patch.object(services, "_responder_con_ia", return_value="respuesta") as con_ia:
            self._responder("el especial y un jugo")
        con_ia.assert_called_once()
        self.assertNotIn("aclarar_menu", BorradorPedido.objects.get().items[0])

    def test_si_no_entiende_va_a_la_ia_y_sigue_sin_aclarar(self):
        self._pedir()
        with mock.patch.object(services, "_responder_con_ia", return_value="respuesta") as con_ia:
            self._responder("qué trae cada uno?")
        con_ia.assert_called_once()
        self.assertIn("de dos formas", con_ia.call_args.kwargs["texto_reintento"])
        self.assertIn("aclarar_menu", BorradorPedido.objects.get().items[0])

    def test_puede_cancelar_en_vez_de_responder(self):
        self._pedir()
        self.assertIn("cancel", self._responder("cancelar").lower())
        self.assertEqual(BorradorPedido.objects.get().estado, BorradorPedido.Estado.CANCELADO)


@override_settings(WHATSAPP_IA={"ENABLED": True})
class PideDeUnaVezTests(TestCase):
    """Ven el menú en el grupo y piden de una vez, con saludo y sin cantidades
    (caso real 4 nov: recibió el saludo en vez de tomarle el pedido)."""

    CATALOGO = [
        {"nombre": "Menú 2", "precio": 14000, "producto_id": 2, "contenido": "Pechuga asada, Lenteja"},
        {"nombre": "Costillas", "precio": 24000, "producto_id": 9, "especial": True},
    ]

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001115555")
        parche = mock.patch.object(services, "catalogo_vigente", return_value=self.CATALOGO)
        parche.start()
        self.addCleanup(parche.stop)

    def _responder(self, texto):
        with mock.patch.object(services, "_responder_con_ia", return_value="respuesta") as con_ia, \
             mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto=texto)
        return con_ia, enc

    def test_saludo_con_el_pedido_va_a_la_ia(self):
        for texto in (
            "Buenas tardes veci me regalas por favor pechuga lenteja.mil gracias",
            "hola pechuga con lenteja",
            "pechuga lenteja, gracias",
        ):
            con_ia, enc = self._responder(texto)
            con_ia.assert_called_once()
            enc.assert_not_called()

    def test_si_la_ia_no_ve_un_pedido_responde_el_saludo(self):
        con_ia, _ = self._responder("Buenas tardes veci me regalas por favor pechuga lenteja.mil gracias")
        self.assertEqual(con_ia.call_args.kwargs["respaldo"], intenciones.SALUDO)

    def test_solo_cortesia_responde_sin_gastar_ia(self):
        for texto in ("hola", "Buenas tardes veci", "buenos días señora, cómo está?", "mil gracias veci", "gracias"):
            con_ia, enc = self._responder(texto)
            con_ia.assert_not_called()
            enc.assert_called_once()

    def test_menu_con_un_plato_de_hoy_va_a_la_ia(self):
        for texto in ("el menú con pechuga", "menu de costillas"):
            con_ia, _ = self._responder(texto)
            con_ia.assert_called_once()
            self.assertEqual(con_ia.call_args.kwargs["respaldo"], intenciones.MENU)

    def test_preguntar_por_el_menu_sigue_respondiendo_el_menu(self):
        for texto in ("menú", "cuál es el menú de hoy?", "me pasas el menu"):
            with mock.patch.object(services, "_responder_menu") as menu, \
                 mock.patch.object(services, "_responder_con_ia") as con_ia:
                services._responder_automatico(conversacion=self.conv, texto=texto)
            con_ia.assert_not_called()
            menu.assert_called_once()


class SaldoAlPedirTests(SimpleTestCase):
    """Cliente sin cuenta acumulada que debe: se le recuerda en el resumen."""

    def _saldo(self, *, cuenta=False, saldo="0", anteriores="0", existe=True):
        cliente = SimpleNamespace(
            pk=5, cuenta_acumulada_activa=cuenta, saldo_pendiente=Decimal(saldo)
        ) if existe else None
        with mock.patch.object(services, "Cliente") as modelo, \
             mock.patch.object(services, "faltante_pedidos_anteriores", return_value=Decimal(anteriores)):
            modelo.objects.filter.return_value.first.return_value = cliente
            return services.saldo_por_recordar(5)

    def test_suma_saldo_y_pedidos_anteriores(self):
        self.assertEqual(self._saldo(saldo="10000", anteriores="14000"), Decimal("24000"))

    def test_con_cuenta_acumulada_no_se_recuerda_aqui(self):
        self.assertEqual(self._saldo(cuenta=True, saldo="50000", anteriores="14000"), Decimal("0"))

    def test_saldo_a_favor_no_resta(self):
        self.assertEqual(self._saldo(saldo="-5000", anteriores="14000"), Decimal("14000"))

    def test_sin_cliente_no_hay_saldo(self):
        self.assertEqual(self._saldo(existe=False), Decimal("0"))
        self.assertEqual(services.saldo_por_recordar(None), Decimal("0"))

    def _borrador(self):
        return SimpleNamespace(items=[
            {"nombre": "Menú 1", "cantidad": 1, "precio_unitario": "14000", "observaciones": ""}
        ], total=Decimal("14000"))

    def test_el_resumen_recuerda_lo_que_debe_antes_de_confirmar(self):
        texto = respuestas.texto_resumen_pedido(self._borrador(), saldo_pendiente=Decimal("24000"))
        self.assertIn("saldo pendiente de *$24.000*", texto)
        self.assertLess(texto.index("saldo pendiente"), texto.index("¿Confirmas"))

    @mock.patch.object(services, "productos_agotados", new=lambda **k: set())
    def test_el_paso_de_confirmar_le_pasa_el_saldo_al_resumen(self):
        conv = SimpleNamespace(cliente_id=5, numero="57300")
        borrador = mock.Mock(items=[], metodo_pago_id=3, cliente_id=5, observaciones="", total=Decimal("0"))
        with mock.patch.object(services, "metodos_pago_bot", return_value=[(3, "Nequi")]), \
             mock.patch.object(services, "_aplicar_precio_acordado"), \
             mock.patch.object(services, "carga_a_cuenta", return_value=False), \
             mock.patch.object(services, "saldo_por_recordar", return_value=Decimal("24000")), \
             mock.patch.object(services, "_cambiar_estado_conversacion"), \
             mock.patch.object(services, "_resetear_confianza"), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._siguiente_paso_pedido(conversacion=conv, borrador=borrador)
        self.assertIn("saldo pendiente de *$24.000*", enc.call_args.kwargs["texto"])

    def test_sin_saldo_el_resumen_no_lo_menciona(self):
        self.assertNotIn("saldo pendiente", respuestas.texto_resumen_pedido(self._borrador()))


class CatalogoVigenteFase4Tests(TestCase):
    def setUp(self):
        self.almuerzo = Franja.objects.get(clave="almuerzo")
        self.m1 = ItemMenu.objects.get(franja=self.almuerzo, nombre="Menú 1")
        self.m2 = ItemMenu.objects.get(franja=self.almuerzo, nombre="Menú 2")
        ItemMenu.objects.filter(pk=self.m1.pk).update(producto_id=101)
        ItemMenu.objects.filter(pk=self.m2.pk).update(producto_id=102)
        self.m1.refresh_from_db()
        self.m2.refresh_from_db()

    def test_sin_menu_publicado_catalogo_vacio(self):
        self.assertEqual(services.catalogo_vigente(momento=datetime(2026, 9, 7, 13, 0)), [])

    def test_el_catalogo_dice_lo_que_trae_hoy_cada_menu(self):
        MenuDia.objects.create(
            fecha=date(2026, 9, 7), franja=self.almuerzo, estado=MenuDia.Estado.PUBLICADO,
            contenido={
                str(self.m1.pk): {"texto": "Chuleta apanada\nLenteja", "incluir": True},
                str(self.m2.pk): {"texto": "Pechuga asada", "incluir": True},
            },
            especiales=[{"nombre": "Chuleta", "precio": 24000, "producto_id": 55}],
        )
        catalogo = services.catalogo_vigente(momento=datetime(2026, 9, 7, 13, 0))
        m1 = next(c for c in catalogo if c["nombre"] == "Menú 1")
        self.assertEqual(m1["contenido"], "Chuleta apanada, Lenteja")
        prompt = ia._system_prompt(candidatos=catalogo, contexto="")
        self.assertIn("trae hoy: Chuleta apanada, Lenteja", prompt)
        self.assertIn("«Chuleta» — $24000 — especial del día", prompt)

    def test_menu_publicado_devuelve_items_con_producto_id(self):
        MenuDia.objects.create(
            fecha=date(2026, 9, 7), franja=self.almuerzo, estado=MenuDia.Estado.PUBLICADO,
            contenido={
                str(self.m1.pk): {"texto": "Frijoles", "incluir": True},
                str(self.m2.pk): {"texto": "Pollo", "incluir": True},
            },
            especiales=[{"nombre": "Costillitas BBQ", "precio": 26000, "producto_id": 55}],
        )
        catalogo = services.catalogo_vigente(momento=datetime(2026, 9, 7, 13, 0))
        nombres = {c["nombre"] for c in catalogo}
        self.assertEqual(nombres, {"Menú 1", "Menú 2", "Costillitas BBQ"})
        m1 = next(c for c in catalogo if c["nombre"] == "Menú 1")
        self.assertEqual(m1["producto_id"], 101)

    def test_item_sin_producto_enlazado_no_aparece(self):
        ItemMenu.objects.filter(pk=self.m2.pk).update(producto_id=None)
        MenuDia.objects.create(
            fecha=date(2026, 9, 7), franja=self.almuerzo, estado=MenuDia.Estado.PUBLICADO,
            contenido={
                str(self.m1.pk): {"texto": "Frijoles", "incluir": True},
                str(self.m2.pk): {"texto": "Pollo", "incluir": True},
            },
        )
        catalogo = services.catalogo_vigente(momento=datetime(2026, 9, 7, 13, 0))
        self.assertEqual({c["nombre"] for c in catalogo}, {"Menú 1"})

    def _adicional(self, nombre="Huevo", producto_id=301, activo=True):
        return ItemMenu.objects.create(
            franja=self.almuerzo, nombre=nombre, producto_id=producto_id, adicional=True,
            activo=activo, orden=50,
        )

    def _publicar(self):
        return MenuDia.objects.create(
            fecha=date(2026, 9, 7), franja=self.almuerzo, estado=MenuDia.Estado.PUBLICADO,
            contenido={str(self.m1.pk): {"texto": "Frijoles", "incluir": True}},
        )

    def test_adicionales_entran_al_catalogo_con_el_precio_de_productos(self):
        self._adicional("Huevo", 301)
        self._adicional("Porción de arroz", 302)  # agotado en Productos
        self._publicar()
        vendibles = [SimpleNamespace(pk=301, precio=Decimal("2000"), descripcion="")]
        with mock.patch("apps.productos.models.Producto.objects") as productos:
            productos.filter.return_value = vendibles
            catalogo = services.catalogo_vigente(momento=datetime(2026, 9, 7, 13, 0))
        huevo = next(c for c in catalogo if c["nombre"] == "Huevo")
        self.assertTrue(huevo["adicional"])
        self.assertEqual(huevo["precio"], Decimal("2000"))
        self.assertNotIn("Porción de arroz", {c["nombre"] for c in catalogo})
        self.assertIn("Menú 1", {c["nombre"] for c in catalogo})

    def test_adicionales_no_van_en_el_menu_del_dia(self):
        huevo = self._adicional()
        menu_dia = self._publicar()
        self.assertNotIn("Huevo", [b["titulo"] for b in menu_dia.bloques()])
        self.assertNotIn(huevo, services.items_menu(franja=self.almuerzo))
        self.assertEqual(services.items_menu(franja=self.almuerzo, adicionales=True), [huevo])

    def test_un_adicional_sin_texto_no_impide_publicar(self):
        self._adicional()
        menu_dia = self._publicar()
        ItemMenu.objects.filter(pk=self.m1.pk).update(precio=14000)
        ItemMenu.objects.filter(pk=self.m2.pk).update(opcional=True)
        menu_dia.contenido[str(self.m2.pk)] = {"texto": "", "incluir": False}
        services._validar_publicable(menu_dia)  # no lanza ValidationError

    def test_enlazar_producto_al_almuerzo_lo_deja_como_adicional(self):
        producto = SimpleNamespace(pk=303, nombre="Jugo extra", precio=Decimal("3000"))
        item = services.agregar_producto_franja(franja=self.almuerzo, producto=producto)
        self.assertTrue(item.adicional)

    def test_el_menu_no_lista_los_adicionales_pero_se_pueden_pedir(self):
        # Pedido de la dueña: la lista de adicionales alargaba mucho el menú.
        self._adicional()
        menu_dia = self._publicar()
        texto = respuestas.texto_menu_del_dia(self.almuerzo, menu_dia)
        self.assertNotIn("Adicionales", texto)
        self.assertNotIn("Huevo", texto)
        vendibles = [SimpleNamespace(pk=301, precio=Decimal("2000"), descripcion="")]
        with mock.patch("apps.productos.models.Producto.objects") as productos:
            productos.filter.return_value = vendibles
            catalogo = services.catalogo_vigente(momento=datetime(2026, 9, 7, 13, 0))
        self.assertIn("Huevo", [c["nombre"] for c in catalogo])

    def test_prompt_marca_los_adicionales(self):
        prompt = ia._system_prompt(candidatos=[
            {"nombre": "Huevo", "precio": Decimal("2000"), "adicional": True},
        ], contexto="")
        self.assertIn("- «Huevo» — $2000 — adicional (se cobra aparte)", prompt)
        self.assertIn("«con un huevo adicional»", prompt)

    def test_menu_en_borrador_no_es_catalogo_vigente(self):
        MenuDia.objects.create(
            fecha=date(2026, 9, 7), franja=self.almuerzo, estado=MenuDia.Estado.BORRADOR,
            contenido={str(self.m1.pk): {"texto": "Frijoles", "incluir": True}},
        )
        self.assertEqual(services.catalogo_vigente(momento=datetime(2026, 9, 7, 13, 0)), [])


class BorradorPedidoFlowTests(TestCase):
    """El catálogo vigente se sustituye por uno fijo: no depende de la hora
    real ni de franjas/menús en la base (eso ya lo cubre
    `CatalogoVigenteFase4Tests`)."""

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001112233")
        self.candidatos = [{"nombre": "Menú 1", "precio": Decimal("14000"), "producto_id": 21}]
        for nombre, valor in (
            ("catalogo_vigente", self.candidatos),
            ("metodos_pago_bot", METODOS),
            ("saldo_por_recordar", Decimal("0")),
        ):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)

    def _datos_pedido(self, **kw):
        base = {
            "intencion": "pedido",
            "items": [{"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": ""}],
            "apartamento": "", "pago_metodo": "", "pago_valor": -1, "pago_referencia": "",
        }
        base.update(kw)
        return base

    def test_pedido_sin_cliente_pide_apartamento(self):
        with mock.patch.object(services, "encolar_envio") as enc:
            accion = services._procesar_intencion_pedido(
                conversacion=self.conv, datos=self._datos_pedido(), borrador=None
            )
        self.assertEqual(accion, "respuesta")
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_APARTAMENTO)
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(borrador.estado, BorradorPedido.Estado.ESPERANDO_APARTAMENTO)
        self.assertIn("apartamento", enc.call_args.kwargs["texto"].lower())

    def test_pedido_con_cliente_ya_conocido_pregunta_medio_de_pago(self):
        self.conv.cliente_id = 999
        self.conv.save()
        with mock.patch.object(services, "encolar_envio") as enc:
            accion = services._procesar_intencion_pedido(
                conversacion=self.conv, datos=self._datos_pedido(), borrador=None
            )
        self.assertEqual(accion, "respuesta")
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_METODO_PAGO)
        texto = enc.call_args.kwargs["texto"]
        self.assertIn("¿Cómo pagas?", texto)
        self.assertIn("2. Nequi", texto)

    def test_pedido_que_ya_dice_el_medio_de_pago_pasa_a_confirmar(self):
        self.conv.cliente_id = 999
        self.conv.save()
        with mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_intencion_pedido(
                conversacion=self.conv, datos=self._datos_pedido(pago_metodo="nequi"), borrador=None
            )
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.ESPERANDO_CONFIRMACION)
        texto = enc.call_args.kwargs["texto"]
        self.assertIn("confirmas", texto.lower())
        self.assertIn("Pago: Nequi", texto)

    def test_pedido_sin_items_reconocidos_no_crea_borrador(self):
        datos = self._datos_pedido(
            items=[{"nombre_catalogo": "Pizza", "cantidad": 1, "observaciones": ""}]
        )
        with mock.patch.object(services, "encolar_envio"):
            services._procesar_intencion_pedido(conversacion=self.conv, datos=datos, borrador=None)
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))

    def test_hora_de_entrega_queda_en_el_borrador_y_sale_en_el_resumen(self):
        self.conv.cliente_id = 999
        self.conv.save()
        datos = self._datos_pedido(pago_metodo="efectivo", entrega_tipo="antes", entrega_hora="12:00")
        with mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_intencion_pedido(
                conversacion=self.conv, datos=datos, borrador=None,
                texto="un menú 1 antes de las 12, pago con 50 mil",
            )
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(services.entrega_del_borrador(borrador), "Antes de las 12:00 p. m.")
        self.assertEqual(services.billete_del_borrador(borrador), 50000)  # no se pisan
        self.assertIn("⏰ Entrega: Antes de las 12:00 p. m.", enc.call_args.kwargs["texto"])

    def test_cliente_con_cuenta_acumulada_no_le_pregunta_el_medio_de_pago(self):
        self.conv.cliente_id = 999
        self.conv.save()
        with mock.patch.object(services, "carga_a_cuenta", return_value=True), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_intencion_pedido(
                conversacion=self.conv, datos=self._datos_pedido(), borrador=None
            )
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.ESPERANDO_CONFIRMACION)
        texto = enc.call_args.kwargs["texto"]
        self.assertNotIn("¿Cómo pagas?", texto)
        self.assertIn("Se carga a tu cuenta", texto)
        self.assertIsNone(services.obtener_borrador_abierto(self.conv).metodo_pago_id)

    def test_cuenta_acumulada_que_dice_como_paga_se_respeta(self):
        self.conv.cliente_id = 999
        self.conv.save()
        with mock.patch.object(services, "carga_a_cuenta", return_value=True), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_intencion_pedido(
                conversacion=self.conv, datos=self._datos_pedido(pago_metodo="nequi"), borrador=None
            )
        texto = enc.call_args.kwargs["texto"]
        self.assertIn("Pago: Nequi", texto)
        self.assertNotIn("Se carga a tu cuenta", texto)

    def test_hora_despues_de_confirmar_cambia_el_pedido_de_hoy(self):
        self.conv.cliente_id = 999
        self.conv.save()
        pedido = SimpleNamespace(pk=50, estado="recibido")
        datos = self._datos_pedido(items=[], entrega_tipo="a_las", entrega_hora="13:00")
        with mock.patch.object(services, "pedido_del_dia", return_value=pedido), \
             mock.patch.object(services, "cambiar_entrega") as ce, \
             mock.patch.object(services, "encolar_envio") as enc:
            accion = services._procesar_intencion_pedido(conversacion=self.conv, datos=datos, borrador=None)
        self.assertEqual(accion, "respuesta")
        ce.assert_called_once_with(pedido, "A la 1:00 p. m.")
        self.assertNotIn("#", enc.call_args.kwargs["texto"])
        self.assertIn("a la 1:00 p. m.", enc.call_args.kwargs["texto"])
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))

    def test_hora_cuando_el_pedido_ya_salio_le_dice_como_va(self):
        self.conv.cliente_id = 999
        self.conv.save()
        pedido = SimpleNamespace(pk=51, estado="listo")
        datos = self._datos_pedido(items=[], entrega_tipo="pronto", entrega_hora="")
        with mock.patch.object(services, "pedido_del_dia", return_value=pedido), \
             mock.patch.object(services, "cambiar_entrega", side_effect=ValidationError("ya salió")), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_intencion_pedido(conversacion=self.conv, datos=datos, borrador=None)
        self.assertIn("ya va en camino", enc.call_args.kwargs["texto"])

    def test_solo_la_hora_actualiza_el_pedido_que_se_esta_armando(self):
        self.conv.cliente_id = 999
        self.conv.save()
        with mock.patch.object(services, "encolar_envio"):
            services._procesar_intencion_pedido(
                conversacion=self.conv, datos=self._datos_pedido(pago_metodo="nequi"), borrador=None
            )
            borrador = services.obtener_borrador_abierto(self.conv)
            services._procesar_intencion_pedido(
                conversacion=self.conv, borrador=borrador,
                datos=self._datos_pedido(items=[], entrega_tipo="pronto", entrega_hora=""),
            )
        borrador.refresh_from_db()
        self.assertEqual(services.entrega_del_borrador(borrador), "Lo más pronto posible")
        self.assertEqual(len(borrador.items), 1)

    def test_lo_que_no_esta_en_el_catalogo_se_avisa_y_sigue_el_pedido(self):
        self.conv.cliente_id = 999
        self.conv.save()
        datos = self._datos_pedido(no_disponibles=["porción de fruta", "huevo tibio", "Menú 1"])
        with mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_intencion_pedido(conversacion=self.conv, datos=datos, borrador=None)
        texto = enc.call_args.kwargs["texto"]
        self.assertIn("«porción de fruta», «huevo tibio»", texto)
        self.assertNotIn("«Menú 1»", texto)  # sí se resolvió: no se avisa como faltante
        self.assertIn("¿Cómo pagas?", texto)
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual([it["nombre"] for it in borrador.items], ["Menú 1"])

    def test_pedido_sin_servicio_vigente(self):
        with mock.patch.object(services, "catalogo_vigente", return_value=[]), \
             mock.patch.object(services, "franja_abierta_sin_productos", return_value=None), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_intencion_pedido(
                conversacion=self.conv, datos=self._datos_pedido(), borrador=None
            )
        self.assertIn("servicio", enc.call_args.kwargs["texto"].lower())

    def test_apartamento_crea_cliente_y_pregunta_medio_de_pago(self):
        BorradorPedido.objects.create(
            conversacion=self.conv,
            items=[{
                "producto_id": 21, "nombre": "Menú 1", "cantidad": 1,
                "precio_unitario": "14000", "observaciones": "",
            }],
            estado=BorradorPedido.Estado.ESPERANDO_APARTAMENTO,
        )
        self.conv.estado = Conversacion.Estado.PIDIENDO_APARTAMENTO
        self.conv.save()
        cliente_falso = SimpleNamespace(pk=555)
        with mock.patch.object(services, "identificar_o_crear_cliente", return_value=cliente_falso), \
             mock.patch.object(services, "_debe_aclarar_conjunto", return_value=False), \
             mock.patch.object(services, "encolar_envio") as enc:
            accion = services._procesar_respuesta_apartamento(
                conversacion=self.conv, texto="Torre 2, apto 304"
            )
        self.assertEqual(accion, "respuesta")
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.cliente_id, 555)
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_METODO_PAGO)
        self.assertIn("¿Cómo pagas?", enc.call_args.kwargs["texto"])

    def test_respuesta_que_no_es_apartamento_no_crea_cliente(self):
        # Caso real: «Con fruta» como respuesta creó el cliente «Con fruta».
        BorradorPedido.objects.create(
            conversacion=self.conv,
            items=[{"producto_id": 21, "nombre": "Menú 1", "cantidad": 1,
                    "precio_unitario": "14000", "observaciones": ""}],
            estado=BorradorPedido.Estado.ESPERANDO_APARTAMENTO,
        )
        self.conv.estado = Conversacion.Estado.PIDIENDO_APARTAMENTO
        self.conv.save()
        datos = self._datos_pedido(
            items=[{"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": "con fruta"}],
            no_disponibles=[], entrega_tipo="", entrega_hora="", _meta={},
        )
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(ia, "interpretar_mensaje", return_value=datos), \
             mock.patch.object(services, "opciones_otro_horario", return_value=[]), \
             mock.patch.object(services, "identificar_o_crear_cliente") as crear, \
             mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_respuesta_apartamento(conversacion=self.conv, texto="Con fruta")
        crear.assert_not_called()
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(borrador.items[0]["observaciones"], "con fruta")
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_APARTAMENTO)
        self.assertIn("apartamento", enc.call_args.kwargs["texto"])

    def test_respuesta_rara_sin_ia_vuelve_a_pedir_el_apartamento(self):
        BorradorPedido.objects.create(
            conversacion=self.conv, estado=BorradorPedido.Estado.ESPERANDO_APARTAMENTO,
            items=[{"producto_id": 21, "nombre": "Menú 1", "cantidad": 1,
                    "precio_unitario": "14000", "observaciones": ""}],
        )
        self.conv.estado = Conversacion.Estado.PIDIENDO_APARTAMENTO
        self.conv.save()
        with mock.patch.object(ia, "ia_habilitada", return_value=False), \
             mock.patch.object(services, "identificar_o_crear_cliente") as crear, \
             mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_respuesta_apartamento(conversacion=self.conv, texto="Con fruta")
        crear.assert_not_called()
        self.assertIn("Necesito el número del apartamento", enc.call_args.kwargs["texto"])

    def test_parece_apartamento(self):
        for texto in ("1424", "Torre 2, apto 304", "torre 3 apartamento 128", "es el 1424",
                      "T2 - 304", "Bloque 4 interior 2 apto 501", "casa 12"):
            self.assertTrue(intenciones.parece_apartamento(texto), texto)
        for texto in ("Con fruta", "sí", "con sopa por favor", "1424 con fruta", "torre", ""):
            self.assertFalse(intenciones.parece_apartamento(texto), texto)

    def test_confirmacion_si_crea_pedido(self):
        BorradorPedido.objects.create(
            conversacion=self.conv, cliente_id=555,
            items=[{
                "producto_id": 21, "nombre": "Menú 1", "cantidad": 1,
                "precio_unitario": "14000", "observaciones": "",
            }],
            estado=BorradorPedido.Estado.ESPERANDO_CONFIRMACION,
        )
        self.conv.estado = Conversacion.Estado.ESPERANDO_CONFIRMACION
        self.conv.cliente_id = 555
        self.conv.save()
        pedido_falso = SimpleNamespace(pk=900, total=Decimal("14000"))
        with mock.patch.object(services, "confirmar_borrador", return_value=pedido_falso) as cb, \
             mock.patch.object(services, "encolar_envio") as enc:
            accion = services._procesar_confirmacion(conversacion=self.conv, texto="si dale")
        self.assertEqual(accion, "respuesta")
        cb.assert_called_once()
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.BOT_ACTIVO)
        self.assertNotIn("#", enc.call_args.kwargs["texto"])

    def test_confirmacion_no_cancela(self):
        borrador = BorradorPedido.objects.create(
            conversacion=self.conv, cliente_id=555,
            items=[{
                "producto_id": 21, "nombre": "Menú 1", "cantidad": 1,
                "precio_unitario": "14000", "observaciones": "",
            }],
            estado=BorradorPedido.Estado.ESPERANDO_CONFIRMACION,
        )
        self.conv.estado = Conversacion.Estado.ESPERANDO_CONFIRMACION
        self.conv.save()
        with mock.patch.object(services, "encolar_envio"):
            accion = services._procesar_confirmacion(conversacion=self.conv, texto="no, mejor no")
        self.assertEqual(accion, "respuesta")
        borrador.refresh_from_db()
        self.assertEqual(borrador.estado, BorradorPedido.Estado.CANCELADO)
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.BOT_ACTIVO)

    def test_confirmacion_ambigua_sin_ia_pide_de_nuevo(self):
        BorradorPedido.objects.create(
            conversacion=self.conv, cliente_id=555,
            items=[{"producto_id": 21, "nombre": "Menú 1", "cantidad": 1,
                    "precio_unitario": "14000", "observaciones": ""}],
            estado=BorradorPedido.Estado.ESPERANDO_CONFIRMACION,
        )
        self.conv.estado = Conversacion.Estado.ESPERANDO_CONFIRMACION
        self.conv.save()
        with mock.patch.object(services, "encolar_envio") as enc:
            accion = services._procesar_confirmacion(conversacion=self.conv, texto="¿me demoro mucho?")
        self.assertEqual(accion, "respuesta")
        self.assertIn("confirmas", enc.call_args.kwargs["texto"].lower())
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.ESPERANDO_CONFIRMACION)

    def test_si_pero_falta_no_cancela_y_pregunta_que_falta(self):
        borrador = self._borrador_en_confirmacion()
        with mock.patch.object(services.ia, "ia_habilitada", return_value=False), \
             mock.patch.object(services, "encolar_envio") as enc:
            accion = services._procesar_confirmacion(
                conversacion=self.conv,
                texto="Sí... Pero no sé está teniendo en cuenta el resto del pedido",
            )
        self.assertEqual(accion, "respuesta")
        borrador.refresh_from_db()
        self.assertEqual(borrador.estado, BorradorPedido.Estado.ESPERANDO_CONFIRMACION)
        self.assertIn("Si te falta algo", enc.call_args.kwargs["texto"])

    def test_objecion_con_ia_que_no_entiende_pregunta_que_falta(self):
        borrador = self._borrador_en_confirmacion()
        otro = {"intencion": "otro", "items": [], "fuera_de_horario": [], "no_disponibles": [],
                "apartamento": "", "pago_metodo": "", "pago_valor": -1, "pago_referencia": ""}
        with mock.patch.object(services.ia, "ia_habilitada", return_value=True), \
             mock.patch.object(services.ia, "interpretar_mensaje", return_value=otro), \
             mock.patch.object(services, "opciones_otro_horario", return_value=[]), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_confirmacion(conversacion=self.conv, texto="no, me faltó la fruta")
        borrador.refresh_from_db()
        self.assertEqual(borrador.estado, BorradorPedido.Estado.ESPERANDO_CONFIRMACION)
        self.assertIn("Si te falta algo", enc.call_args.kwargs["texto"])

    def _borrador_en_confirmacion(self, metodo_pago_id=1):
        self.conv.estado = Conversacion.Estado.ESPERANDO_CONFIRMACION
        self.conv.cliente_id = 555
        self.conv.save()
        return BorradorPedido.objects.create(
            conversacion=self.conv, cliente_id=555, metodo_pago_id=metodo_pago_id,
            items=[{"producto_id": 21, "nombre": "Menú 1", "cantidad": 1,
                    "precio_unitario": "14000", "observaciones": ""}],
            estado=BorradorPedido.Estado.ESPERANDO_CONFIRMACION,
        )

    def test_billete_con_no_no_cancela_y_repite_resumen_con_vueltas(self):
        borrador = self._borrador_en_confirmacion()
        with mock.patch.object(services, "metodos_pago_bot", return_value=METODOS), \
             mock.patch.object(services, "encolar_envio") as enc:
            accion = services._procesar_confirmacion(
                conversacion=self.conv, texto="no tengo sencillo, pago con 50 mil"
            )
        self.assertEqual(accion, "respuesta")
        borrador.refresh_from_db()
        self.assertEqual(borrador.estado, BorradorPedido.Estado.ESPERANDO_CONFIRMACION)
        self.assertEqual(services.billete_del_borrador(borrador), 50000)
        self.assertIn("te llevamos *$36.000* de vueltas", enc.call_args.kwargs["texto"])

    def _confirmar(self, texto):
        with mock.patch.object(services, "metodos_pago_bot", return_value=METODOS), \
             mock.patch.object(services.ia, "ia_habilitada", return_value=False), \
             mock.patch.object(services, "encolar_envio") as enc:
            accion = services._procesar_confirmacion(conversacion=self.conv, texto=texto)
        return accion, enc

    def test_no_a_las_vueltas_no_cancela_el_pedido(self):
        """Caso real: el resumen pregunta «¿Necesitas vueltas?» y «¿Confirmas?»; el
        cliente respondía «no» a lo primero y se le cancelaba el pedido."""
        for texto in ("no", "no gracias"):
            with self.subTest(texto=texto):
                BorradorPedido.objects.all().delete()
                borrador = self._borrador_en_confirmacion()
                _, enc = self._confirmar(texto)
                borrador.refresh_from_db()
                self.assertEqual(borrador.estado, BorradorPedido.Estado.ESPERANDO_CONFIRMACION)
                self.assertEqual(services.billete_del_borrador(borrador), 14000)
                enviado = enc.call_args.kwargs["texto"]
                self.assertIn("sin vueltas", enviado)
                self.assertIn("¿Confirmas?", enviado)

    def test_no_necesito_vueltas_confirma_de_una(self):
        """La dueña pidió que la toma de pedidos sea corta: «no necesito vueltas» ya
        dice que sigue con el pedido, no se le vuelve a pedir el sí."""
        for texto in ("No necesito vueltas", "sin vueltas", "no necesito cambio"):
            with self.subTest(texto=texto):
                BorradorPedido.objects.all().delete()
                self._borrador_en_confirmacion()
                pedido = SimpleNamespace(total=Decimal("14000"))
                with mock.patch.object(services, "confirmar_borrador", return_value=pedido) as conf, \
                     mock.patch.object(services, "_se_acabo_algo_del_pedido", return_value=False), \
                     mock.patch.object(services, "_pago_sin_confirmar", return_value=None), \
                     mock.patch.object(services.respuestas, "texto_pedido_confirmado", return_value="ok"):
                    self._confirmar(texto)
                conf.assert_called_once()
                self.assertEqual(services.billete_del_borrador(conf.call_args.kwargs["borrador"]), 14000)

    def test_no_otra_vez_ya_cancela(self):
        borrador = self._borrador_en_confirmacion()
        self._confirmar("no")
        self._confirmar("no")
        borrador.refresh_from_db()
        self.assertEqual(borrador.estado, BorradorPedido.Estado.CANCELADO)

    def test_cancelar_o_por_nequi_cancela_de_una(self):
        for texto, metodo in (("cancelar", 1), ("anula", 1), ("no", 2)):
            with self.subTest(texto=texto, metodo=metodo):
                BorradorPedido.objects.all().delete()
                borrador = self._borrador_en_confirmacion(metodo_pago_id=metodo)
                self._confirmar(texto)
                borrador.refresh_from_db()
                self.assertEqual(borrador.estado, BorradorPedido.Estado.CANCELADO)

    def test_solo_el_monto_en_efectivo_anota_el_billete(self):
        # El caso real: «20 mil» recibía «Si te falta algo…» y no quedaba en el pedido.
        for texto in ["20 mil", "20.000", "de 20"]:
            with self.subTest(texto=texto):
                BorradorPedido.objects.all().delete()
                borrador = self._borrador_en_confirmacion()
                with mock.patch.object(services, "metodos_pago_bot", return_value=METODOS), \
                     mock.patch.object(services, "encolar_envio") as enc:
                    services._procesar_confirmacion(conversacion=self.conv, texto=texto)
                borrador.refresh_from_db()
                self.assertEqual(services.billete_del_borrador(borrador), 20000)
                self.assertEqual(borrador.estado, BorradorPedido.Estado.ESPERANDO_CONFIRMACION)
                self.assertIn("te llevamos *$6.000* de vueltas", enc.call_args.kwargs["texto"])

    def test_solo_el_monto_con_nequi_no_es_billete(self):
        borrador = self._borrador_en_confirmacion(metodo_pago_id=2)
        with mock.patch.object(services, "metodos_pago_bot", return_value=METODOS), \
             mock.patch.object(services.ia, "ia_habilitada", return_value=False), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_confirmacion(conversacion=self.conv, texto="20 mil")
        borrador.refresh_from_db()
        self.assertIsNone(services.billete_del_borrador(borrador))
        self.assertIn("Si te falta algo", enc.call_args.kwargs["texto"])

    def test_si_con_solo_el_monto_confirma_y_avisa_las_vueltas(self):
        self._borrador_en_confirmacion()
        pedido_falso = SimpleNamespace(pk=901, total=Decimal("14000"))
        with mock.patch.object(services, "metodos_pago_bot", return_value=METODOS), \
             mock.patch.object(services, "confirmar_borrador", return_value=pedido_falso), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_confirmacion(conversacion=self.conv, texto="sí, 20 mil")
        self.assertIn("Te llevamos $6.000 de vueltas", enc.call_args.kwargs["texto"])

    def test_metodo_pago_con_solo_el_monto_queda_en_efectivo(self):
        borrador = self._borrador_en_confirmacion(metodo_pago_id=None)
        borrador.estado = BorradorPedido.Estado.ESPERANDO_METODO_PAGO
        borrador.save()
        self.conv.estado = Conversacion.Estado.PIDIENDO_METODO_PAGO
        self.conv.save()
        with mock.patch.object(services, "metodos_pago_bot", return_value=METODOS), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_respuesta_metodo_pago(conversacion=self.conv, texto="20 mil")
        borrador.refresh_from_db()
        self.assertEqual(borrador.metodo_pago_id, 1)
        self.assertIn("te llevamos *$6.000* de vueltas", enc.call_args.kwargs["texto"])

    def _responder_billete(self, texto, *, pedido, saldo=Decimal("14000")):
        self.conv.cliente_id = 555
        self.conv.save()
        with mock.patch.object(services, "pedido_del_dia", return_value=pedido), \
             mock.patch.object(services, "saldo_pedido", return_value=saldo), \
             mock.patch.object(services, "anotar_billete_pedido") as anotar, \
             mock.patch.object(services, "encolar_envio") as enc:
            respondio = services._responder_billete_tras_confirmar(conversacion=self.conv, texto=texto)
        return respondio, anotar, enc

    def _pedido_efectivo(self, observaciones="", metodo="Efectivo"):
        return SimpleNamespace(
            pk=901, total=Decimal("14000"), estado=Pedido.Estado.RECIBIDO,
            metodo_pago=SimpleNamespace(nombre=metodo), observaciones=observaciones,
        )

    def test_billete_tras_confirmar_queda_en_el_pedido(self):
        pedido = self._pedido_efectivo()
        respondio, anotar, enc = self._responder_billete("20 mil", pedido=pedido)
        self.assertTrue(respondio)
        anotar.assert_called_once_with(pedido, 20000)
        self.assertIn("te llevamos *$6.000* de vueltas", enc.call_args.kwargs["texto"])

    def test_billete_que_no_alcanza_tras_confirmar_no_se_anota(self):
        respondio, anotar, enc = self._responder_billete("con 10 mil", pedido=self._pedido_efectivo())
        self.assertTrue(respondio)
        anotar.assert_not_called()
        self.assertIn("no alcanza", enc.call_args.kwargs["texto"])

    def test_monto_tras_confirmar_que_no_es_billete(self):
        casos = {
            "nequi": dict(texto="20 mil", pedido=self._pedido_efectivo(metodo="Nequi")),
            "ya pagado": dict(texto="20 mil", pedido=self._pedido_efectivo(), saldo=Decimal("0")),
            "sin pedido": dict(texto="20 mil", pedido=None),
            "ya dijo uno": dict(texto="20 mil", pedido=self._pedido_efectivo("💵 Paga con $50.000 → llevar")),
            "pedido nuevo": dict(texto="otro almuerzo, pago con 20 mil", pedido=self._pedido_efectivo()),
        }
        for nombre, caso in casos.items():
            with self.subTest(nombre):
                respondio, anotar, _ = self._responder_billete(caso.pop("texto"), **caso)
                self.assertFalse(respondio)
                anotar.assert_not_called()

    def test_cambiar_el_billete_con_frase_tras_confirmar(self):
        pedido = self._pedido_efectivo("💵 Paga con $20.000 → llevar $6.000 de vueltas.")
        respondio, anotar, _ = self._responder_billete("mejor con 50 mil", pedido=pedido)
        self.assertTrue(respondio)
        anotar.assert_called_once_with(pedido, 50000)

    def test_pago_con_uno_de_50_es_el_billete(self):
        # El caso real: «Pago con uno de 50» quedó como pago por verificar.
        for texto, valor in [("Pago con uno de 50", 50000), ("con una de 20", 20000),
                             ("pago con uno de 50 mil", 50000)]:
            with self.subTest(texto=texto):
                self.assertEqual(intenciones.detectar_billete(texto), valor)
                self.assertTrue(intenciones.solo_habla_del_billete(texto))
        pedido = self._pedido_efectivo()
        respondio, anotar, enc = self._responder_billete("Pago con uno de 50", pedido=pedido)
        self.assertTrue(respondio)
        anotar.assert_called_once_with(pedido, 50000)
        self.assertIn("te llevamos *$36.000* de vueltas", enc.call_args.kwargs["texto"])

    def _efectivo_tras_confirmar(self, texto, *, pedido):
        self.conv.cliente_id = 555
        self.conv.save()
        with mock.patch.object(services, "metodos_pago_bot", return_value=METODOS), \
             mock.patch.object(services, "pedido_del_dia", return_value=pedido), \
             mock.patch.object(services, "saldo_pedido", return_value=Decimal("14000")), \
             mock.patch.object(services, "asignar_metodo_pago", return_value=pedido) as asignar, \
             mock.patch.object(services, "anotar_billete_pedido") as anotar, \
             mock.patch.object(services, "encolar_envio") as enc:
            accion = services._procesar_intencion_pago(conversacion=self.conv, texto=texto, datos={})
        return accion, asignar, anotar, enc

    def test_efectivo_tras_confirmar_no_es_un_pago_por_verificar(self):
        pedido = self._pedido_efectivo()
        pedido.metodo_pago_id = 1
        accion, asignar, anotar, enc = self._efectivo_tras_confirmar("Pago con uno de 50", pedido=pedido)
        self.assertEqual(accion, "respuesta")
        self.assertFalse(PagoReportado.objects.exists())
        asignar.assert_not_called()
        anotar.assert_called_once_with(pedido, 50000)
        self.assertNotIn("confirmamos tu pago", enc.call_args.kwargs["texto"])

    def test_efectivo_con_pedido_sin_definir_queda_en_efectivo(self):
        pedido = self._pedido_efectivo()
        pedido.metodo_pago_id = None
        accion, asignar, anotar, enc = self._efectivo_tras_confirmar("pago en efectivo", pedido=pedido)
        self.assertFalse(PagoReportado.objects.exists())
        asignar.assert_called_once_with(pedido, 1)
        anotar.assert_not_called()
        self.assertEqual(enc.call_args.kwargs["texto"], "👌 Listo, pagas en efectivo al recibir.")

    def test_pedido_por_nequi_sigue_como_pago_por_verificar(self):
        pedido = self._pedido_efectivo(metodo="Nequi")
        pedido.metodo_pago_id = 2
        with mock.patch.object(services, "notificar_pago_reportado"), \
             mock.patch.object(services, "_pedido_con_saldo", return_value=None):
            _, _, anotar, enc = self._efectivo_tras_confirmar("Pago con uno de 50", pedido=pedido)
        anotar.assert_not_called()
        self.assertTrue(PagoReportado.objects.exists())

    def test_si_con_billete_confirma_y_avisa_las_vueltas(self):
        self._borrador_en_confirmacion()
        pedido_falso = SimpleNamespace(pk=901, total=Decimal("14000"))
        with mock.patch.object(services, "metodos_pago_bot", return_value=METODOS), \
             mock.patch.object(services, "confirmar_borrador", return_value=pedido_falso) as cb, \
             mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_confirmacion(conversacion=self.conv, texto="sí, con un billete de 20")
        self.assertEqual(services.billete_del_borrador(cb.call_args.kwargs["borrador"]), 20000)
        self.assertIn("Te llevamos $6.000 de vueltas", enc.call_args.kwargs["texto"])

    def test_metodo_pago_solo_con_billete_queda_en_efectivo(self):
        borrador = self._borrador_en_confirmacion(metodo_pago_id=None)
        borrador.estado = BorradorPedido.Estado.ESPERANDO_METODO_PAGO
        borrador.save()
        self.conv.estado = Conversacion.Estado.PIDIENDO_METODO_PAGO
        self.conv.save()
        with mock.patch.object(services, "metodos_pago_bot", return_value=METODOS), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_respuesta_metodo_pago(conversacion=self.conv, texto="con un billete de 2 mil")
        borrador.refresh_from_db()
        self.assertEqual(borrador.metodo_pago_id, 1)  # Efectivo, no la opción 2
        self.assertIn("no alcanza", enc.call_args.kwargs["texto"])


class ConfirmarBorradorTests(TestCase):
    def test_confirmar_con_billete_deja_nota_de_vueltas(self):
        conv = Conversacion.objects.create(numero="573000000009")
        borrador = BorradorPedido.objects.create(
            conversacion=conv, cliente_id=42, metodo_pago_id=1, observaciones="Paga con: 50000",
            items=[{"producto_id": 21, "nombre": "Menú 1", "cantidad": 2,
                    "precio_unitario": "14000", "observaciones": ""}],
        )
        efectivo = SimpleNamespace(pk=1, nombre="Efectivo")
        with mock.patch.object(services.Cliente.objects, "get", return_value=SimpleNamespace(pk=42)), \
             mock.patch.object(services.MetodoPago.objects, "filter") as filtro, \
             mock.patch.object(services, "crear_pedido", return_value=SimpleNamespace(pk=78)) as cp:
            filtro.return_value.first.return_value = efectivo
            services.confirmar_borrador(borrador=borrador)
        self.assertEqual(
            cp.call_args.kwargs["observaciones"],
            "Pedido tomado por el bot de WhatsApp. 💵 Paga con $50.000 → llevar $22.000 de vueltas.",
        )

    def test_confirmar_con_hora_de_entrega_la_pone_de_primera_en_la_nota(self):
        conv = Conversacion.objects.create(numero="573000000010")
        borrador = BorradorPedido.objects.create(
            conversacion=conv, cliente_id=42, metodo_pago_id=1,
            observaciones="⏰ Entrega: Antes de las 12:00 p. m.\nPaga con: 50000",
            items=[{"producto_id": 21, "nombre": "Menú 1", "cantidad": 2,
                    "precio_unitario": "14000", "observaciones": ""}],
        )
        efectivo = SimpleNamespace(pk=1, nombre="Efectivo")
        with mock.patch.object(services.Cliente.objects, "get", return_value=SimpleNamespace(pk=42)), \
             mock.patch.object(services.MetodoPago.objects, "filter") as filtro, \
             mock.patch.object(services, "crear_pedido", return_value=SimpleNamespace(pk=79)) as cp:
            filtro.return_value.first.return_value = efectivo
            services.confirmar_borrador(borrador=borrador)
        self.assertEqual(
            cp.call_args.kwargs["observaciones"],
            "⏰ Entrega: Antes de las 12:00 p. m.\nPedido tomado por el bot de WhatsApp. "
            "💵 Paga con $50.000 → llevar $22.000 de vueltas.",
        )

    def test_confirmar_borrador_llama_crear_pedido(self):
        conv = Conversacion.objects.create(numero="573000000001")
        borrador = BorradorPedido.objects.create(
            conversacion=conv, cliente_id=42,
            items=[{
                "producto_id": 21, "nombre": "Menú 1", "cantidad": 2,
                "precio_unitario": "14000", "observaciones": "sin cebolla",
            }],
        )
        cliente_falso = SimpleNamespace(pk=42)
        pedido_falso = SimpleNamespace(pk=77, total=Decimal("28000"))
        with mock.patch.object(services.Cliente.objects, "get", return_value=cliente_falso), \
             mock.patch.object(services, "crear_pedido", return_value=pedido_falso) as cp:
            pedido = services.confirmar_borrador(borrador=borrador)
        self.assertEqual(pedido.pk, 77)
        cp.assert_called_once()
        kwargs = cp.call_args.kwargs
        self.assertEqual(kwargs["items"][0]["producto_id"], 21)
        self.assertEqual(kwargs["items"][0]["cantidad"], 2)
        self.assertEqual(kwargs["origen"], "whatsapp")
        borrador.refresh_from_db()
        self.assertEqual(borrador.estado, BorradorPedido.Estado.CONFIRMADO)
        self.assertEqual(borrador.pedido_id, 77)

    def test_confirmar_sin_items_falla(self):
        conv = Conversacion.objects.create(numero="573000000002")
        borrador = BorradorPedido.objects.create(conversacion=conv, cliente_id=1, items=[])
        with self.assertRaises(ValidationError):
            services.confirmar_borrador(borrador=borrador)

    def test_confirmar_sin_cliente_falla(self):
        conv = Conversacion.objects.create(numero="573000000003")
        borrador = BorradorPedido.objects.create(
            conversacion=conv, cliente_id=None,
            items=[{"producto_id": 1, "nombre": "x", "cantidad": 1,
                    "precio_unitario": "1000", "observaciones": ""}],
        )
        with self.assertRaises(ValidationError):
            services.confirmar_borrador(borrador=borrador)


class PagoReportadoFlowTests(TestCase):
    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001112244")

    def _datos_pago(self, **kw):
        base = {
            "intencion": "reporte_pago", "items": [], "apartamento": "",
            "pago_metodo": "", "pago_valor": 15000, "pago_referencia": "ABC123",
        }
        base.update(kw)
        return base

    def test_reporta_pago_queda_pendiente(self):
        with mock.patch.object(services, "encolar_envio") as enc, \
             mock.patch.object(services, "notificar_pago_reportado"):
            accion = services._procesar_intencion_pago(
                conversacion=self.conv, texto="ya pague 15000", datos=self._datos_pago()
            )
        self.assertEqual(accion, "respuesta")
        pago = PagoReportado.objects.get(conversacion=self.conv)
        self.assertEqual(pago.valor, 15000)
        self.assertEqual(pago.estado, PagoReportado.Estado.PENDIENTE)
        self.assertIn("gracias", enc.call_args.kwargs["texto"].lower())

    def test_valor_no_informado_se_guarda_como_nulo(self):
        # "nequi" dispara la búsqueda por nombre en MetodoPago (tabla de
        # negocio, sin tabla de prueba): se sustituye por "no hubo match".
        sin_match = mock.Mock()
        sin_match.filter.return_value.first.return_value = None
        with mock.patch.object(services, "encolar_envio"), \
             mock.patch.object(services, "notificar_pago_reportado"), \
             mock.patch.object(services.MetodoPago, "objects", sin_match):
            services._procesar_intencion_pago(
                conversacion=self.conv, texto="ya pague por nequi",
                datos=self._datos_pago(pago_valor=-1, pago_metodo="nequi"),
            )
        pago = PagoReportado.objects.get(conversacion=self.conv)
        self.assertIsNone(pago.valor)
        self.assertEqual(pago.metodo_texto, "nequi")


class VerificarPagoReportadoTests(TestCase):
    """Reparto del valor: pedido → cuenta acumulada → sobrante. Las tablas de
    negocio no existen en la base de pruebas: se sustituyen por objetos falsos
    y se espían los servicios de `apps.pagos` (que ya tienen sus reglas)."""

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001112255")
        self.pago_reportado = PagoReportado.objects.create(
            conversacion=self.conv, cliente_id=10, metodo_texto="nequi", valor=15000,
        )
        self.pedido = SimpleNamespace(pk=90, cliente_id=10)

    def _verificar(self, *, valor, pedido=None, saldo_pedido=Decimal("0"),
                   cuenta_activa=False, saldo_cuenta=Decimal("0"), conversion=False):
        cliente = SimpleNamespace(
            pk=10, cuenta_acumulada_activa=cuenta_activa, saldo_pendiente=saldo_cuenta
        )
        pedidos = mock.Mock()
        pedidos.select_for_update.return_value.get.return_value = pedido
        clientes = mock.Mock()
        clientes.select_for_update.return_value.get.return_value = cliente
        with mock.patch.object(services.Pedido, "objects", pedidos), \
             mock.patch.object(services.Cliente, "objects", clientes), \
             mock.patch.object(services, "saldo_pedido", return_value=saldo_pedido), \
             mock.patch.object(services, "tiene_conversion_a_cuenta", return_value=conversion), \
             mock.patch.object(services, "registrar_pago_pedido",
                               return_value=SimpleNamespace(pk=201)) as rpp, \
             mock.patch.object(services, "registrar_abono_cuenta",
                               return_value=SimpleNamespace(pk=202)) as rac:
            services.verificar_pago_reportado(
                pago_reportado=self.pago_reportado, metodo_pago=SimpleNamespace(pk=2),
                valor=valor, usuario=SimpleNamespace(pk=1), pedido=pedido,
            )
        self.pago_reportado.refresh_from_db()
        return rpp, rac

    def test_pago_exacto_del_pedido(self):
        rpp, rac = self._verificar(valor=14000, pedido=self.pedido, saldo_pedido=Decimal("14000"))
        self.assertEqual(rpp.call_args.kwargs["valor"], Decimal("14000"))
        rac.assert_not_called()
        self.assertEqual(self.pago_reportado.estado, PagoReportado.Estado.VERIFICADO)
        self.assertEqual(self.pago_reportado.pago_id, 201)
        self.assertIsNone(self.pago_reportado.sobrante)

    def test_pago_de_mas_abona_el_sobrante_a_la_cuenta_acumulada(self):
        rpp, rac = self._verificar(
            valor=20000, pedido=self.pedido, saldo_pedido=Decimal("14000"),
            cuenta_activa=True, saldo_cuenta=Decimal("30000"),
        )
        self.assertEqual(rpp.call_args.kwargs["valor"], Decimal("14000"))
        self.assertEqual(rac.call_args.kwargs["valor"], Decimal("6000"))
        self.assertIsNone(self.pago_reportado.sobrante)

    def test_sobrante_mayor_a_la_deuda_queda_sin_aplicar(self):
        rpp, rac = self._verificar(
            valor=20000, pedido=self.pedido, saldo_pedido=Decimal("14000"),
            cuenta_activa=True, saldo_cuenta=Decimal("2000"),
        )
        self.assertEqual(rac.call_args.kwargs["valor"], Decimal("2000"))
        self.assertEqual(self.pago_reportado.sobrante, Decimal("4000"))

    def test_pago_de_mas_sin_cuenta_acumulada_deja_sobrante(self):
        rpp, rac = self._verificar(valor=20000, pedido=self.pedido, saldo_pedido=Decimal("14000"))
        rac.assert_not_called()
        self.assertEqual(self.pago_reportado.sobrante, Decimal("6000"))
        self.assertEqual(self.pago_reportado.estado, PagoReportado.Estado.VERIFICADO)

    def test_sin_pedido_va_como_abono_a_cuenta(self):
        rpp, rac = self._verificar(valor=15000, cuenta_activa=True, saldo_cuenta=Decimal("50000"))
        rpp.assert_not_called()
        self.assertEqual(rac.call_args.kwargs["valor"], Decimal("15000"))
        self.assertEqual(self.pago_reportado.pago_id, 202)

    def test_pedido_trasladado_a_cuenta_entra_como_abono(self):
        rpp, rac = self._verificar(
            valor=10000, pedido=self.pedido, conversion=True,
            cuenta_activa=True, saldo_cuenta=Decimal("10000"),
        )
        rpp.assert_not_called()
        rac.assert_called_once()

    def _verificar_y_avisar(self, *, habilitado=True, **kw):
        with mock.patch.object(services, "bot_habilitado", return_value=habilitado), \
             mock.patch.object(services, "encolar_envio") as enc, \
             self.captureOnCommitCallbacks(execute=True):
            self._verificar(**kw)
        return enc

    def test_al_verificar_el_bot_avisa_al_cliente_que_se_confirmo(self):
        enc = self._verificar_y_avisar(valor=14000, pedido=self.pedido, saldo_pedido=Decimal("14000"))
        enc.assert_called_once()
        self.assertEqual(enc.call_args.kwargs["numero"], "573001112255")
        texto = enc.call_args.kwargs["texto"]
        self.assertIn("Pago confirmado", texto)
        self.assertIn("$14.000", texto)
        self.assertNotIn("#", texto)

    def test_aviso_de_abono_a_cuenta_y_sobrante(self):
        enc = self._verificar_y_avisar(valor=20000, cuenta_activa=True, saldo_cuenta=Decimal("15000"))
        texto = enc.call_args.kwargs["texto"]
        self.assertIn("$15.000* a tu cuenta", texto)
        self.assertIn("sobraron $5.000", texto)

    def test_abono_reportado_dice_el_saldo_que_queda_en_un_solo_mensaje(self):
        enc = self._verificar_y_avisar(valor=10000, cuenta_activa=True, saldo_cuenta=Decimal("45000"))
        enc.assert_called_once()  # no llega aparte el aviso del abono
        self.assertIn("Tu saldo pendiente ahora es *$35.000*", enc.call_args.kwargs["texto"])

    def test_abono_reportado_que_salda_la_cuenta(self):
        enc = self._verificar_y_avisar(valor=15000, cuenta_activa=True, saldo_cuenta=Decimal("15000"))
        self.assertIn("Tu cuenta quedó al día", enc.call_args.kwargs["texto"])

    def test_la_verificacion_no_pide_el_aviso_propio_del_abono(self):
        _, rac = self._verificar(valor=10000, cuenta_activa=True, saldo_cuenta=Decimal("45000"))
        self.assertIs(rac.call_args.kwargs["avisar_cliente"], False)

    def test_con_el_bot_apagado_no_avisa(self):
        enc = self._verificar_y_avisar(
            habilitado=False, valor=14000, pedido=self.pedido, saldo_pedido=Decimal("14000"),
        )
        enc.assert_not_called()

    def test_si_la_verificacion_falla_no_avisa(self):
        with mock.patch.object(services, "bot_habilitado", return_value=True), \
             mock.patch.object(services, "encolar_envio") as enc, \
             self.captureOnCommitCallbacks(execute=True), \
             self.assertRaises(ValidationError):
            self._verificar(valor=5000, pedido=self.pedido, saldo_pedido=Decimal("0"))
        enc.assert_not_called()

    def test_sin_donde_aplicar_el_pago_falla_y_no_verifica(self):
        with self.assertRaises(ValidationError):
            self._verificar(valor=5000, pedido=self.pedido, saldo_pedido=Decimal("0"))
        self.pago_reportado.refresh_from_db()
        self.assertEqual(self.pago_reportado.estado, PagoReportado.Estado.PENDIENTE)

    def test_pedido_de_otro_cliente_falla(self):
        with self.assertRaises(ValidationError):
            self._verificar(valor=5000, pedido=SimpleNamespace(pk=91, cliente_id=99))

    def test_verificar_dos_veces_falla(self):
        self.pago_reportado.estado = PagoReportado.Estado.VERIFICADO
        self.pago_reportado.save()
        with self.assertRaises(ValidationError):
            services.verificar_pago_reportado(
                pago_reportado=self.pago_reportado, metodo_pago=SimpleNamespace(pk=1),
                valor=1000, usuario=None,
            )

    def test_verificar_sin_cliente_falla(self):
        self.pago_reportado.cliente_id = None
        self.pago_reportado.save()
        with self.assertRaises(ValidationError):
            services.verificar_pago_reportado(
                pago_reportado=self.pago_reportado, metodo_pago=SimpleNamespace(pk=1),
                valor=1000, usuario=None,
            )

    def test_rechazar_guarda_la_nota(self):
        services.rechazar_pago_reportado(
            pago_reportado=self.pago_reportado, usuario=None, nota="No llegó comprobante"
        )
        self.pago_reportado.refresh_from_db()
        self.assertEqual(self.pago_reportado.estado, PagoReportado.Estado.RECHAZADO)
        self.assertEqual(self.pago_reportado.nota_verificacion, "No llegó comprobante")


class RegistrarLlamadaIATests(TestCase):
    def test_registra_con_metadatos(self):
        conv = Conversacion.objects.create(numero="573001112266")
        datos = {
            "intencion": "pedido", "items": [],
            "_meta": {"modelo": "claude-haiku-4-5", "duracion_ms": 120,
                      "tokens_entrada": 5, "tokens_salida": 3},
        }
        services._registrar_llamada_ia(conversacion=conv, texto="hola", datos=datos)
        llamada = LlamadaIA.objects.get(conversacion=conv)
        self.assertEqual(llamada.intencion, "pedido")
        self.assertEqual(llamada.modelo, "claude-haiku-4-5")
        self.assertEqual(llamada.tokens_entrada, 5)
        self.assertNotIn("_meta", llamada.respuesta_cruda)

    def test_registra_error(self):
        conv = Conversacion.objects.create(numero="573001112277")
        services._registrar_llamada_ia(
            conversacion=conv, texto="hola", exito=False, error="fallo de red"
        )
        llamada = LlamadaIA.objects.get(conversacion=conv)
        self.assertFalse(llamada.exito)
        self.assertEqual(llamada.error, "fallo de red")


@override_settings(WHATSAPP_IA={"ENABLED": True, "MODELO": "claude-haiku-4-5"})
class ProcesarEventoConIATests(TestCase):
    """Extremo a extremo: webhook → `procesar_evento` → IA (sustituida) →
    borrador de pedido, con la IA habilitada."""

    def _evento(self, texto, numero="573009998877", wamid="wamid.IA1"):
        from .models import EventoWhatsApp

        return EventoWhatsApp.objects.create(
            wamid=wamid, numero=numero, tipo_mensaje=EventoWhatsApp.TipoMensaje.TEXT, texto=texto
        )

    def test_pedido_reconocido_por_ia_pide_apartamento(self):
        evento = self._evento("Échame uno de esos, porfa")
        datos_ia = {
            "intencion": "pedido",
            "items": [{"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": ""}],
            "apartamento": "", "pago_metodo": "", "pago_valor": -1, "pago_referencia": "",
            "_meta": {"modelo": "claude-haiku-4-5"},
        }
        with mock.patch.object(services, "emparejar_cliente", return_value=None), \
             mock.patch.object(services, "metodos_pago_bot", return_value=METODOS), \
             mock.patch.object(ia, "interpretar_mensaje", return_value=datos_ia), \
             mock.patch.object(services, "catalogo_vigente",
                               return_value=[{"nombre": "Menú 1", "precio": Decimal("14000"), "producto_id": 21}]), \
             mock.patch.object(services, "encolar_envio") as enc:
            accion = services.procesar_evento(evento=evento)
        self.assertEqual(accion, "respuesta")
        conv = services.obtener_conversacion(numero="573009998877")
        self.assertEqual(conv.estado, Conversacion.Estado.PIDIENDO_APARTAMENTO)
        self.assertIn("apartamento", enc.call_args.kwargs["texto"].lower())
        self.assertTrue(LlamadaIA.objects.filter(conversacion=conv).exists())

    def test_fallo_de_ia_cae_a_confianza_baja_sin_tumbar_el_bot(self):
        evento = self._evento("Échame uno de esos, porfa", numero="573005554433", wamid="wamid.IA2")
        with mock.patch.object(services, "emparejar_cliente", return_value=None), \
             mock.patch.object(ia, "interpretar_mensaje", side_effect=ia.IAError("sin red")), \
             mock.patch.object(services, "encolar_envio") as enc:
            accion = services.procesar_evento(evento=evento)
        self.assertEqual(accion, "respuesta")
        conv = services.obtener_conversacion(numero="573005554433")
        self.assertEqual(conv.contador_baja_confianza, 1)
        self.assertIn("no estoy seguro", enc.call_args.kwargs["texto"].lower())


class PedidoConPalabrasDeMenuTests(TestCase):
    """«quiero 2 almuerzos» usa palabras de menú pero es un pedido: con la IA
    encendida va primero al intérprete; si la IA no ve pedido ni pago, se
    responde el menú (nunca cuenta como mensaje no entendido)."""

    CANDIDATOS = [{"nombre": "Menú 1", "precio": Decimal("14000"), "producto_id": 21}]

    def _evento(self, texto, numero, wamid):
        from .models import EventoWhatsApp

        return EventoWhatsApp.objects.create(
            wamid=wamid, numero=numero, tipo_mensaje=EventoWhatsApp.TipoMensaje.TEXT, texto=texto
        )

    def _datos(self, intencion, items=None):
        return {
            "intencion": intencion, "items": items or [], "apartamento": "", "pago_metodo": "",
            "pago_valor": -1, "pago_referencia": "", "_meta": {"modelo": "claude-haiku-4-5"},
        }

    def _procesar(self, evento, *, ia_activa=True, datos_ia=None, error_ia=None):
        interpretar = mock.Mock(return_value=datos_ia, side_effect=error_ia)
        with mock.patch.object(services, "emparejar_cliente", return_value=None),              mock.patch.object(ia, "ia_habilitada", return_value=ia_activa),              mock.patch.object(ia, "interpretar_mensaje", interpretar),              mock.patch.object(services, "catalogo_vigente", return_value=self.CANDIDATOS), mock.patch.object(services, "metodos_pago_bot", return_value=METODOS),              mock.patch.object(services, "_responder_menu") as menu,              mock.patch.object(services, "encolar_envio"):
            accion = services.procesar_evento(evento=evento)
        return accion, interpretar, menu

    def test_con_cantidad_e_ia_activa_se_toma_como_pedido(self):
        evento = self._evento("quiero 2 almuerzos", "573001230001", "wamid.PM1")
        datos = self._datos("pedido", [{"nombre_catalogo": "Menú 1", "cantidad": 2, "observaciones": ""}])
        accion, interpretar, menu = self._procesar(evento, datos_ia=datos)
        self.assertEqual(accion, "respuesta")
        interpretar.assert_called_once()
        menu.assert_not_called()
        conv = services.obtener_conversacion(numero="573001230001")
        self.assertEqual(conv.estado, Conversacion.Estado.PIDIENDO_APARTAMENTO)

    def test_si_la_ia_no_ve_pedido_responde_el_menu(self):
        evento = self._evento("quiero 2 almuerzos", "573001230002", "wamid.PM2")
        accion, _, menu = self._procesar(evento, datos_ia=self._datos("otro"))
        self.assertEqual(accion, "respuesta")
        menu.assert_called_once()
        conv = services.obtener_conversacion(numero="573001230002")
        self.assertEqual(conv.contador_baja_confianza, 0)

    def test_si_la_ia_falla_responde_el_menu(self):
        evento = self._evento("quiero 2 almuerzos", "573001230003", "wamid.PM3")
        accion, _, menu = self._procesar(evento, error_ia=ia.IAError("sin red"))
        self.assertEqual(accion, "respuesta")
        menu.assert_called_once()
        conv = services.obtener_conversacion(numero="573001230003")
        self.assertEqual(conv.contador_baja_confianza, 0)

    def test_sin_ia_se_responde_el_menu_como_antes(self):
        evento = self._evento("quiero 2 almuerzos", "573001230004", "wamid.PM4")
        _, interpretar, menu = self._procesar(evento, ia_activa=False)
        interpretar.assert_not_called()
        menu.assert_called_once()

    def test_pregunta_por_el_menu_sin_cantidad_no_gasta_ia(self):
        evento = self._evento("¿qué hay de almuerzo hoy?", "573001230005", "wamid.PM5")
        _, interpretar, menu = self._procesar(evento)
        interpretar.assert_not_called()
        menu.assert_called_once()


# =========================================================================== #
#  FASE 5 — límite de mensajes, imagen del cliente, watchdog, métricas
# =========================================================================== #
@override_settings(WHATSAPP_LIMITES={"MENSAJES_POR_VENTANA": 3, "VENTANA_MINUTOS": 10})
class LimiteMensajesTests(TestCase):
    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573007778899")

    def test_no_supera_el_limite_dentro_del_rango(self):
        for _ in range(3):
            self.assertFalse(services._registrar_mensaje_para_limite(self.conv))

    def test_supera_el_limite(self):
        for _ in range(3):
            services._registrar_mensaje_para_limite(self.conv)
        self.assertTrue(services._registrar_mensaje_para_limite(self.conv))

    def test_ventana_se_reinicia_pasado_el_tiempo(self):
        self.conv.ventana_iniciada_en = timezone.now() - timedelta(minutes=11)
        self.conv.mensajes_en_ventana = 5
        self.conv.aviso_limite_enviado = True
        self.conv.save()
        self.assertFalse(services._registrar_mensaje_para_limite(self.conv))
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.mensajes_en_ventana, 1)
        self.assertFalse(self.conv.aviso_limite_enviado)

    def test_avisar_limite_solo_una_vez_por_ventana(self):
        with mock.patch.object(services, "encolar_envio") as enc:
            accion1 = services._avisar_limite(self.conv)
            self.conv.refresh_from_db()
            accion2 = services._avisar_limite(self.conv)
        self.assertEqual(accion1, "respuesta")
        self.assertEqual(accion2, "nada")
        enc.assert_called_once()


class ArepaDeMaizPetoTests(TestCase):
    """Regla del negocio (18 nov): «¿de qué es la arepa?» → de maíz peto, sin IA y
    en cualquier paso del pedido."""

    def _evento(self, wamid, texto):
        from .models import EventoWhatsApp

        return EventoWhatsApp.objects.create(
            wamid=wamid, numero="573001112211",
            tipo_mensaje=EventoWhatsApp.TipoMensaje.TEXT, texto=texto,
        )

    def test_detecta_la_pregunta(self):
        for texto in ("¿De qué es la arepa?", "Cómo es la arepa?", "la arepa es de maíz?",
                      "de que son las arepas", "Qué tipo de arepa es?"):
            with self.subTest(texto=texto):
                self.assertTrue(intenciones.pregunta_de_que_es_la_arepa(texto))
        for texto in ("con arepa", "¿Qué arepas tienen?", "¿De qué es la arepa rellena?",
                      "una arepa de huevo", "¿tienes arepa?"):
            with self.subTest(texto=texto):
                self.assertFalse(intenciones.pregunta_de_que_es_la_arepa(texto))

    def test_quita_solo_la_pregunta(self):
        self.assertEqual(
            intenciones.sin_pregunta_de_arepa("Huevos rancheros y caldo de papa con huevo\nCómo es la arepa?"),
            "Huevos rancheros y caldo de papa con huevo",
        )
        self.assertEqual(intenciones.sin_pregunta_de_arepa("¿De qué es la arepa?"), "")

    def test_solo_la_pregunta_responde_maiz_peto(self):
        with mock.patch.object(services, "emparejar_cliente", return_value=None), \
             mock.patch.object(services, "_responder_automatico") as auto, \
             mock.patch.object(services, "encolar_envio") as enc:
            accion = services.procesar_evento(evento=self._evento("ar1", "¿De qué es la arepa?"))
        self.assertEqual(accion, "respuesta")
        self.assertEqual(enc.call_args.kwargs["texto"], respuestas.texto_arepa_de_maiz())
        auto.assert_not_called()

    def test_lo_demas_del_mensaje_sigue_su_camino(self):
        with mock.patch.object(services, "emparejar_cliente", return_value=None), \
             mock.patch.object(services, "_responder_automatico", return_value="respuesta") as auto, \
             mock.patch.object(services, "encolar_envio") as enc:
            services.procesar_evento(evento=self._evento(
                "ar2", "Huevos rancheros y caldo de papa con huevo\nCómo es la arepa?"))
        self.assertIn("maíz peto", enc.call_args_list[0].kwargs["texto"])
        self.assertEqual(auto.call_args.kwargs["texto"], "Huevos rancheros y caldo de papa con huevo")


@override_settings(WHATSAPP_LIMITES={"MENSAJES_POR_VENTANA": 1, "VENTANA_MINUTOS": 10})
class ProcesarEventoConLimiteTests(TestCase):
    def _evento(self, wamid, texto):
        from .models import EventoWhatsApp

        return EventoWhatsApp.objects.create(
            wamid=wamid, numero="573001112200",
            tipo_mensaje=EventoWhatsApp.TipoMensaje.TEXT, texto=texto,
        )

    def test_al_superar_el_limite_avisa_una_vez_y_luego_calla(self):
        with mock.patch.object(services, "emparejar_cliente", return_value=None), \
             mock.patch.object(services, "encolar_envio") as enc:
            services.procesar_evento(evento=self._evento("wl1", "hola"))
            accion2 = services.procesar_evento(evento=self._evento("wl2", "hola de nuevo"))
            accion3 = services.procesar_evento(evento=self._evento("wl3", "otra vez"))
        self.assertEqual(accion2, "respuesta")
        self.assertIn("rápido", enc.call_args_list[-1].kwargs["texto"].lower())
        self.assertEqual(accion3, "nada")

    def test_pedir_humano_funciona_aunque_se_supere_el_limite(self):
        with mock.patch.object(services, "emparejar_cliente", return_value=None), \
             mock.patch.object(services, "encolar_envio"):
            services.procesar_evento(evento=self._evento("wl4", "hola"))
            services.procesar_evento(evento=self._evento("wl5", "hola otra vez"))
            accion = services.procesar_evento(evento=self._evento("wl6", "quiero hablar con un asesor"))
        self.assertEqual(accion, "traspaso")


_CONF_IMAGEN = {
    "ENABLED": True, "API_KEY": "tok-de-prueba", "BASE_URL": "https://waha.example.test",
    "SESSION": "default",
}


class ProcesarImagenEntranteTests(TestCase):
    """Las imágenes ya no pasan por la IA: o quedan como comprobante del
    pedido con saldo, o se avisa al personal para que las revise."""

    def setUp(self):
        parche_etiqueta = mock.patch.object(
            Conversacion, "etiqueta", new_callable=mock.PropertyMock, return_value=""
        )
        parche_etiqueta.start()
        self.addCleanup(parche_etiqueta.stop)
        self.conv = Conversacion.objects.create(numero="573007778800", cliente_id=10)
        self.pedido = SimpleNamespace(pk=77, metodo_pago_id=3)

    def _evento_imagen(self):
        from .models import EventoWhatsApp

        return EventoWhatsApp.objects.create(
            wamid=f"IMG-{EventoWhatsApp.objects.count()}", numero=self.conv.numero,
            tipo_mensaje=EventoWhatsApp.TipoMensaje.IMAGE,
            payload={"media": {"url": "https://waha.example.test/f.jpg", "mimetype": "image/jpeg"}},
        )

    def _procesar(self, pedido):
        with mock.patch.object(services, "_pedido_con_saldo", return_value=pedido), \
             mock.patch.object(ia, "interpretar_imagen") as ia_imagen, \
             mock.patch.object(services, "encolar_envio") as enc, \
             mock.patch.object(services, "notificar_pago_reportado") as notif_pago, \
             mock.patch.object(services, "notificar_imagen_whatsapp") as notif_imagen, \
             self.captureOnCommitCallbacks(execute=True):
            accion = services._procesar_imagen_entrante(
                conversacion=self.conv, evento=self._evento_imagen()
            )
        ia_imagen.assert_not_called()  # nunca gasta créditos de IA
        return accion, enc, notif_pago, notif_imagen

    def test_imagen_con_pedido_con_saldo_crea_pago_reportado_sin_valor(self):
        accion, enc, notif_pago, notif_imagen = self._procesar(self.pedido)
        self.assertEqual(accion, "respuesta")
        pago = PagoReportado.objects.get(conversacion=self.conv)
        self.assertIsNone(pago.valor)
        self.assertEqual(pago.pedido_id, 77)
        self.assertEqual(pago.metodo_pago_id, 3)
        self.assertTrue(pago.es_comprobante_imagen)
        notif_pago.assert_called_once()
        notif_imagen.assert_not_called()
        self.assertNotIn("#", enc.call_args.kwargs["texto"])

    def test_segunda_imagen_no_duplica_el_pago_reportado(self):
        self._procesar(self.pedido)
        _, enc, notif_pago, notif_imagen = self._procesar(self.pedido)
        self.assertEqual(PagoReportado.objects.filter(conversacion=self.conv).count(), 1)
        notif_pago.assert_not_called()
        notif_imagen.assert_called_once_with(numero=self.conv.numero, nombre="", adjunto="imagen")

    def test_imagen_sin_pedido_con_saldo_avisa_al_personal(self):
        accion, enc, notif_pago, notif_imagen = self._procesar(None)
        self.assertEqual(accion, "respuesta")
        self.assertFalse(PagoReportado.objects.exists())
        notif_imagen.assert_called_once_with(numero=self.conv.numero, nombre="", adjunto="imagen")
        self.assertIn("recibí tu imagen", enc.call_args.kwargs["texto"].lower())
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.contador_baja_confianza, 0)


_IA_COMPROBANTES = {"ENABLED": True, "MODELO": "claude-haiku-5-5", "ESFUERZO": "low", "COMPROBANTES": True}
_LECTURA_NEQUI = {
    "intencion": "reporte_pago", "pago_metodo": "nequi", "pago_valor": 14000, "pago_referencia": "M123456",
    "_meta": {"modelo": "claude-haiku-5-5", "duracion_ms": 900, "tokens_entrada": 1800, "tokens_salida": 60},
}


@override_settings(WHATSAPP_IA=_IA_COMPROBANTES)
class LeerComprobanteTests(TestCase):
    """27 nov: con Haiku 5.5 la IA lee el valor y el medio del comprobante y los deja
    prellenados en «Pagos reportados». Una persona SIEMPRE verifica."""

    setUp = ProcesarImagenEntranteTests.setUp
    _evento_imagen = ProcesarImagenEntranteTests._evento_imagen

    def _leer(self, evento, lectura=None, mime="image/jpeg", error=None):
        with mock.patch("apps.whatsapp_bot.waha_api.descargar_media", return_value=(b"x", mime)),              mock.patch.object(ia, "interpretar_imagen", return_value=lectura, side_effect=error) as llamada:
            services._leer_comprobante_si_es_adjunto(evento)
        return llamada

    def _procesar_leido(self, pedido, lectura=None, **kwargs):
        evento = self._evento_imagen()
        self._leer(evento, lectura or _LECTURA_NEQUI, **kwargs)
        evento.refresh_from_db()
        with mock.patch.object(services, "_pedido_con_saldo", return_value=pedido),              mock.patch.object(services, "encolar_envio"),              mock.patch.object(services, "notificar_pago_reportado"),              mock.patch.object(services, "notificar_imagen_whatsapp") as notif_imagen,              self.captureOnCommitCallbacks(execute=True):
            services._procesar_imagen_entrante(conversacion=self.conv, evento=evento)
        return notif_imagen

    def test_el_pago_reportado_queda_con_el_valor_y_el_medio_leidos(self):
        self._procesar_leido(self.pedido)
        pago = PagoReportado.objects.get(conversacion=self.conv)
        self.assertEqual(pago.valor, Decimal("14000"))
        self.assertEqual(pago.metodo_texto, "Nequi · ref. M123456 (leído)")
        self.assertEqual(pago.estado, PagoReportado.Estado.PENDIENTE)  # nunca se verifica solo
        self.assertEqual(pago.metodo_pago_id, 3)
        llamada = LlamadaIA.objects.get(conversacion=self.conv)
        self.assertEqual((llamada.tokens_entrada, llamada.intencion), (1800, "reporte_pago"))

    def test_sin_valor_claro_queda_para_que_lo_escriban(self):
        self._procesar_leido(self.pedido, {**_LECTURA_NEQUI, "pago_valor": -1, "pago_referencia": ""})
        pago = PagoReportado.objects.get(conversacion=self.conv)
        self.assertIsNone(pago.valor)
        self.assertEqual(pago.metodo_texto, "Nequi (leído)")

    def test_si_no_es_un_comprobante_no_crea_pago(self):
        notif_imagen = self._procesar_leido(self.pedido, {"intencion": "otro", "_meta": {}})
        self.assertFalse(PagoReportado.objects.exists())
        notif_imagen.assert_called_once()

    def test_si_la_ia_falla_sigue_como_siempre(self):
        notif_imagen = self._procesar_leido(self.pedido, error=ia.IAError("caída"))
        pago = PagoReportado.objects.get(conversacion=self.conv)
        self.assertIsNone(pago.valor)
        notif_imagen.assert_not_called()
        self.assertFalse(LlamadaIA.objects.get(conversacion=self.conv).exito)

    def test_el_pdf_tambien_se_lee(self):
        evento = self._evento_imagen()
        evento.tipo_mensaje = EventoWhatsApp.TipoMensaje.DOCUMENT
        evento.save()
        llamada = self._leer(evento, _LECTURA_NEQUI, mime="application/pdf")
        self.assertEqual(llamada.call_args.kwargs["mime_type"], "application/pdf")

    def test_no_se_lee_dos_veces_ni_con_la_funcion_apagada(self):
        evento = self._evento_imagen()
        self._leer(evento, _LECTURA_NEQUI)
        self.assertEqual(self._leer(evento, _LECTURA_NEQUI).call_count, 0)
        otro = self._evento_imagen()
        with override_settings(WHATSAPP_IA={**_IA_COMPROBANTES, "COMPROBANTES": False}):
            self.assertEqual(self._leer(otro, _LECTURA_NEQUI).call_count, 0)
        with override_settings(WHATSAPP_IA={**_IA_COMPROBANTES, "ENABLED": False}):
            self.assertEqual(self._leer(otro, _LECTURA_NEQUI).call_count, 0)

    def test_un_audio_no_se_manda_a_leer(self):
        evento = self._evento_imagen()
        evento.tipo_mensaje = EventoWhatsApp.TipoMensaje.AUDIO
        evento.save()
        self.assertEqual(self._leer(evento, _LECTURA_NEQUI).call_count, 0)


class EsConfiableTests(SimpleTestCase):
    def _seg(self, logprob=-0.2, sin_voz=0.0):
        return SimpleNamespace(avg_logprob=logprob, no_speech_prob=sin_voz)

    def test_texto_claro_es_confiable(self):
        self.assertTrue(transcripcion.es_confiable("Quiero dos almuerzos", [self._seg()]))

    def test_vacio_o_sin_segmentos_no_es_confiable(self):
        self.assertFalse(transcripcion.es_confiable("", []))
        self.assertFalse(transcripcion.es_confiable("a", [self._seg()]))

    def test_baja_confianza_no_es_confiable(self):
        self.assertFalse(transcripcion.es_confiable("algo raro", [self._seg(logprob=-1.4)]))

    def test_todo_ruido_no_es_confiable(self):
        self.assertFalse(transcripcion.es_confiable("hola", [self._seg(sin_voz=0.9)]))

    def test_frase_fantasma_de_whisper_no_es_confiable(self):
        texto = "Subtítulos realizados por la comunidad de Amara.org"
        self.assertFalse(transcripcion.es_confiable(texto, [self._seg()]))


@override_settings(WHATSAPP_AUDIO={"ENABLED": True, "MODELO": "base", "MAX_SEGUNDOS": 120, "HILOS": 2})
class TranscribirTests(SimpleTestCase):
    def _modelo(self, duracion, segmentos=()):
        modelo = mock.Mock()
        modelo.transcribe.return_value = (iter(segmentos), SimpleNamespace(duration=duracion))
        return modelo

    def test_audio_muy_largo_no_se_transcribe(self):
        modelo = self._modelo(300)
        with mock.patch.object(transcripcion, "_cargar_modelo", return_value=modelo):
            resultado = transcripcion.transcribir(b"audio")
        self.assertTrue(resultado.muy_largo)
        self.assertFalse(resultado.confiable)

    def test_une_los_segmentos(self):
        segmentos = [
            SimpleNamespace(text=" Quiero dos", avg_logprob=-0.2, no_speech_prob=0.0),
            SimpleNamespace(text=" almuerzos.", avg_logprob=-0.3, no_speech_prob=0.0),
        ]
        modelo = self._modelo(5, segmentos)
        with mock.patch.object(transcripcion, "_cargar_modelo", return_value=modelo):
            resultado = transcripcion.transcribir(b"audio", pista="Menú: almuerzo")
        self.assertEqual(resultado.texto, "Quiero dos almuerzos.")
        self.assertTrue(resultado.confiable)
        self.assertEqual(modelo.transcribe.call_args.kwargs["language"], "es")

    def test_falla_del_modelo_se_vuelve_transcripcion_error(self):
        with mock.patch.object(transcripcion, "_cargar_modelo", side_effect=ImportError("sin faster_whisper")):
            with self.assertRaises(transcripcion.TranscripcionError):
                transcripcion.transcribir(b"audio")


@override_settings(WHATSAPP_WAHA=_CONF_IMAGEN,
                   WHATSAPP_AUDIO={"ENABLED": True, "MODELO": "base", "MAX_SEGUNDOS": 120, "HILOS": 2})
class NotaDeVozTests(TestCase):
    NUMERO = "573007778899"

    def setUp(self):
        Conversacion.objects.create(numero=self.NUMERO)

    def _evento_audio(self, wamid="true_..._AUD1"):
        from .models import EventoWhatsApp

        return EventoWhatsApp.objects.create(
            wamid=wamid, numero=self.NUMERO,
            tipo_mensaje=EventoWhatsApp.TipoMensaje.AUDIO,
            payload={"media": {"url": "https://waha.example.test/api/files/a.oga",
                               "mimetype": "audio/ogg; codecs=opus"}},
        )

    def _procesar(self, resultado=None, error=None):
        efecto = {"side_effect": error} if error else {"return_value": resultado}
        with mock.patch.object(services, "emparejar_cliente", return_value=None), \
             mock.patch("apps.whatsapp_bot.waha_api.descargar_media",
                        return_value=(b"ogg", "audio/ogg")), \
             mock.patch.object(services.transcripcion, "transcribir", **efecto) as transcribir, \
             mock.patch.object(services, "_pista_transcripcion", return_value=""), \
             mock.patch.object(services, "encolar_envio") as enc, \
             mock.patch.object(services, "notificar_traspaso_whatsapp"):
            resumen = services.procesar_eventos_pendientes()
        return resumen, enc, transcribir

    def test_audio_transcrito_sigue_el_flujo_del_texto(self):
        evento = self._evento_audio()
        resultado = transcripcion.Transcripcion(
            texto="Quiero hablar con un asesor", duracion=3.0, confiable=True
        )
        resumen, _, _ = self._procesar(resultado)
        self.assertEqual(resumen["traspasos"], 1)
        evento.refresh_from_db()
        self.assertTrue(evento.procesado)
        self.assertEqual(evento.texto, "Quiero hablar con un asesor")
        conv = Conversacion.objects.get(numero=self.NUMERO)
        self.assertEqual(conv.estado, Conversacion.Estado.ESPERA_HUMANO)

    def test_audio_poco_claro_pide_que_lo_escriba(self):
        evento = self._evento_audio()
        resultado = transcripcion.Transcripcion(texto="eh", duracion=2.0, confiable=False)
        resumen, enc, _ = self._procesar(resultado)
        self.assertEqual(resumen["respuestas"], 1)
        self.assertIn("no te entendí bien el audio", enc.call_args.kwargs["texto"].lower())
        evento.refresh_from_db()
        self.assertEqual(evento.texto, "")

    def test_audio_muy_largo_pide_texto(self):
        self._evento_audio()
        resultado = transcripcion.Transcripcion(texto="", duracion=300, confiable=False, muy_largo=True)
        _, enc, _ = self._procesar(resultado)
        self.assertIn("muy largo", enc.call_args.kwargs["texto"].lower())

    def test_falla_al_transcribir_nunca_deja_callado_al_bot(self):
        self._evento_audio()
        resumen, enc, _ = self._procesar(error=transcripcion.TranscripcionError("roto"))
        self.assertEqual(resumen["errores"], 0)
        self.assertIn("no te entendí bien el audio", enc.call_args.kwargs["texto"].lower())

    def test_con_audio_apagado_no_transcribe(self):
        self._evento_audio()
        with override_settings(WHATSAPP_AUDIO={"ENABLED": False}):
            _, enc, transcribir = self._procesar()
        transcribir.assert_not_called()
        self.assertIn("no puedo escuchar audios", enc.call_args.kwargs["texto"].lower())


class RecordarComprobantesPendientesTests(TestCase):
    """A los 15 min de confirmar con Nequi/Daviplata/transferencia, sin imagen,
    el bot pide el comprobante y lo repite cada 15 min, con tope y de día."""

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573007779900", cliente_id=10)
        self.borrador = BorradorPedido.objects.create(
            conversacion=self.conv, estado=BorradorPedido.Estado.CONFIRMADO,
            pedido_id=55, metodo_pago_id=3,
        )
        self._envejecer(minutos=20)

    def _envejecer(self, *, minutos):
        BorradorPedido.objects.filter(pk=self.borrador.pk).update(
            actualizado_en=timezone.now() - timedelta(minutes=minutos)
        )

    def _recordar(self, *, metodo="Nequi", saldo=Decimal("14000"), estado="recibido", de_dia=True):
        metodos = mock.Mock()
        metodos.values_list.return_value = [(3, metodo), (4, "Efectivo")]
        pedidos = mock.Mock()
        pedidos.filter.return_value.first.return_value = SimpleNamespace(
            pk=55, estado=estado, fecha=timezone.now() - timedelta(days=1),
        )
        with mock.patch.object(services.MetodoPago, "objects", metodos), \
             mock.patch.object(services.Pedido, "objects", pedidos), \
             mock.patch.object(services, "saldo_pedido", return_value=saldo), \
             mock.patch.object(services, "tiene_conversion_a_cuenta", return_value=False), \
             mock.patch.object(services, "_pedidos_manuales_por_recordar", return_value=[]), \
             mock.patch.object(services, "_en_horario_de_recordar", return_value=de_dia), \
             mock.patch.object(services, "encolar_envio", wraps=services.encolar_envio) as enc:
            enviados = services.recordar_comprobantes_pendientes(minutos=15)
        return enviados, enc

    def _pasan_minutos(self, minutos):
        """Corre hacia atrás la marca y los envíos, como si hubieran pasado."""
        hace = timezone.now() - timedelta(minutes=minutos)
        BorradorPedido.objects.filter(pk=self.borrador.pk).update(recordatorio_comprobante_en=hace)
        Envio.objects.update(creado_en=hace)

    def test_no_repite_antes_de_15_minutos(self):
        enviados, enc = self._recordar()
        self.assertEqual(enviados, 1)
        self.assertIn("comprobante", enc.call_args.kwargs["texto"])
        self.assertIn("Nequi", enc.call_args.kwargs["texto"])
        self.borrador.refresh_from_db()
        self.assertIsNotNone(self.borrador.recordatorio_comprobante_en)
        self._pasan_minutos(14)
        enviados, enc = self._recordar()
        self.assertEqual(enviados, 0)
        enc.assert_not_called()

    def test_repite_cada_15_minutos_si_sigue_sin_pagar(self):
        self._recordar()
        self._pasan_minutos(15)
        enviados, _ = self._recordar()
        self.assertEqual(enviados, 1)
        self.assertEqual(Envio.objects.count(), 2)

    def test_se_detiene_al_llegar_al_tope(self):
        for vuelta in range(services.MAX_RECORDATORIOS_COMPROBANTE):
            enviados, _ = self._recordar()
            self.assertEqual(enviados, 1, vuelta)
            self._pasan_minutos(15)
        enviados, _ = self._recordar()
        self.assertEqual(enviados, 0)

    def test_se_detiene_cuando_paga(self):
        self._recordar()
        self._pasan_minutos(15)
        enviados, _ = self._recordar(saldo=Decimal("0"))
        self.assertEqual(enviados, 0)

    def test_se_detiene_cuando_llega_la_imagen(self):
        from .models import EventoWhatsApp

        self._recordar()
        self._pasan_minutos(15)
        EventoWhatsApp.objects.create(
            wamid="IMG-REPITE", numero=self.conv.numero,
            tipo_mensaje=EventoWhatsApp.TipoMensaje.IMAGE,
        )
        enviados, _ = self._recordar()
        self.assertEqual(enviados, 0)

    def test_de_noche_no_escribe(self):
        enviados, enc = self._recordar(de_dia=False)
        self.assertEqual(enviados, 0)
        enc.assert_not_called()

    def test_horario_de_recordar(self):
        self.assertFalse(services._en_horario_de_recordar(datetime(2026, 11, 4, 6, 59)))
        self.assertTrue(services._en_horario_de_recordar(datetime(2026, 11, 4, 7, 0)))
        self.assertTrue(services._en_horario_de_recordar(datetime(2026, 11, 4, 21, 59)))
        self.assertFalse(services._en_horario_de_recordar(datetime(2026, 11, 4, 22, 0)))

    def test_el_comprobante_se_recuerda_hasta_las_11_y_lo_demas_hasta_las_10(self):
        hora_fin = services.HORA_FIN_RECORDATORIO_COMPROBANTE
        self.assertEqual(hora_fin, 23)
        self.assertEqual(services.HORA_FIN_RECORDATORIOS, 22)
        self.assertTrue(services._en_horario_de_recordar(datetime(2026, 11, 4, 22, 9), hora_fin=hora_fin))
        self.assertTrue(services._en_horario_de_recordar(datetime(2026, 11, 4, 22, 59), hora_fin=hora_fin))
        self.assertFalse(services._en_horario_de_recordar(datetime(2026, 11, 4, 23, 0), hora_fin=hora_fin))
        self.assertFalse(services._en_horario_de_recordar(datetime(2026, 11, 4, 6, 59), hora_fin=hora_fin))

    def test_el_recordatorio_de_comprobante_usa_su_propio_limite(self):
        with mock.patch.object(services, "_en_horario_de_recordar", return_value=False) as horario:
            self.assertEqual(services.recordar_comprobantes_pendientes(minutos=15), 0)
        self.assertEqual(horario.call_args.kwargs, {"hora_fin": services.HORA_FIN_RECORDATORIO_COMPROBANTE})

    def test_reconoce_daviplata_y_transferencia_sin_importar_mayusculas(self):
        for metodo in ("DaviPlata", "Transferencia bancaria"):
            BorradorPedido.objects.filter(pk=self.borrador.pk).update(
                recordatorio_comprobante_en=None
            )
            Envio.objects.all().delete()
            enviados, _ = self._recordar(metodo=metodo)
            self.assertEqual(enviados, 1, metodo)

    def test_efectivo_no_recibe_recordatorio(self):
        enviados, enc = self._recordar(metodo="Efectivo")
        self.assertEqual(enviados, 0)
        enc.assert_not_called()

    def test_antes_de_los_15_minutos_no_recuerda(self):
        self._envejecer(minutos=5)
        enviados, _ = self._recordar()
        self.assertEqual(enviados, 0)

    def test_pedido_viejo_no_recibe_recordatorio(self):
        self._envejecer(minutos=60 * 13)
        enviados, _ = self._recordar()
        self.assertEqual(enviados, 0)

    def test_imagen_recibida_cancela_el_recordatorio(self):
        from .models import EventoWhatsApp

        EventoWhatsApp.objects.create(
            wamid="IMG-RECORD", numero=self.conv.numero,
            tipo_mensaje=EventoWhatsApp.TipoMensaje.IMAGE,
        )
        enviados, enc = self._recordar()
        self.assertEqual(enviados, 0)
        enc.assert_not_called()

    def test_pedido_ya_pagado_no_recibe_recordatorio(self):
        enviados, _ = self._recordar(saldo=Decimal("0"))
        self.assertEqual(enviados, 0)

    def test_pedido_cancelado_no_recibe_recordatorio(self):
        enviados, _ = self._recordar(estado="cancelado")
        self.assertEqual(enviados, 0)

    def test_aunque_atienda_una_persona_el_bot_pide_el_comprobante(self):
        self.conv.estado = Conversacion.Estado.ESPERA_HUMANO
        self.conv.save()
        enviados, enc = self._recordar()
        self.assertEqual(enviados, 1)
        self.assertEqual(enc.call_args.kwargs["numero"], self.conv.numero)


class RecordarComprobantesManualesTests(TestCase):
    """Pedidos hechos en la app (presencial, llamada) por Nequi/Daviplata/
    transferencia: si el cliente tiene número, el bot le pide el comprobante
    y lo repite cada 15 min (la marca es el mensaje en la cola)."""

    metodos = {3: "Nequi"}

    def _pedido(self, **kw):
        datos = dict(
            pk=77, estado="recibido", metodo_pago_id=3,
            fecha=timezone.now() - timedelta(minutes=20), cliente=SimpleNamespace(pk=5),
        )
        datos.update(kw)
        return SimpleNamespace(**datos)

    def _recordar(self, pedido, *, numero="573001112233", saldo=Decimal("12000"), a_cuenta=False):
        ahora = timezone.now()
        with mock.patch.object(services, "_pedidos_manuales_por_recordar", return_value=[pedido]), \
             mock.patch.object(services, "numero_whatsapp_cliente", return_value=numero), \
             mock.patch.object(services, "saldo_pedido", return_value=saldo), \
             mock.patch.object(services, "tiene_conversion_a_cuenta", return_value=a_cuenta):
            return services._recordar_comprobantes_manuales(
                self.metodos, desde=ahora - timedelta(hours=12), hasta=ahora
            )

    def test_pide_el_comprobante_y_repite_a_los_15_minutos(self):
        pedido = self._pedido()
        self.assertEqual(self._recordar(pedido), 1)
        envio = Envio.objects.get()
        self.assertEqual(envio.numero, "573001112233")
        self.assertNotIn("#", envio.texto)
        self.assertIn("Nequi", envio.texto)
        # La siguiente vuelta del watchdog ya encuentra el mensaje en la cola.
        self.assertEqual(self._recordar(pedido), 0)
        self.assertEqual(Envio.objects.count(), 1)
        Envio.objects.update(creado_en=timezone.now() - timedelta(minutes=15))
        self.assertEqual(self._recordar(pedido), 1)
        self.assertEqual(Envio.objects.count(), 2)

    def test_aunque_la_conversacion_este_tomada(self):
        Conversacion.objects.create(
            numero="573001112233", cliente_id=5,
            estado=Conversacion.Estado.ESPERA_HUMANO, tomada_por_id=1,
        )
        self.assertEqual(self._recordar(self._pedido()), 1)

    def test_sin_numero_registrado_no_escribe(self):
        self.assertEqual(self._recordar(self._pedido(), numero=""), 0)
        self.assertFalse(Envio.objects.exists())

    def test_pagado_o_pasado_a_cuenta_no_escribe(self):
        self.assertEqual(self._recordar(self._pedido(), saldo=Decimal("0")), 0)
        self.assertEqual(self._recordar(self._pedido(), a_cuenta=True), 0)
        self.assertFalse(Envio.objects.exists())

    def test_si_ya_mando_una_imagen_no_escribe(self):
        from .models import EventoWhatsApp

        EventoWhatsApp.objects.create(
            wamid="IMG-MANUAL", numero="573001112233",
            tipo_mensaje=EventoWhatsApp.TipoMensaje.IMAGE,
        )
        self.assertEqual(self._recordar(self._pedido()), 0)


class ReactivarConversacionesOlvidadasTests(TestCase):
    """Una conversación en espera de una persona, sin actividad por 2 horas,
    vuelve al bot (nadie se queda sin respuesta por olvidar «Reactivar bot»)."""

    def _conv(self, *, horas_quieta):
        conv = Conversacion.objects.create(
            numero=f"57300{Conversacion.objects.count():07d}",
            estado=Conversacion.Estado.ESPERA_HUMANO, tomada_por_id=1,
        )
        Conversacion.objects.filter(pk=conv.pk).update(
            actualizada_en=timezone.now() - timedelta(hours=horas_quieta)
        )
        return conv

    def _reactivar(self, *, mensajes_recientes=False):
        # `mensaje_whatsapp` es tabla de negocio (sin tabla en pruebas).
        mensajes = mock.Mock()
        mensajes.filter.return_value.exists.return_value = mensajes_recientes
        with mock.patch.object(services.MensajeWhatsApp, "objects", mensajes):
            return services.reactivar_conversaciones_olvidadas(horas=2)

    def test_conversacion_quieta_vuelve_al_bot(self):
        conv = self._conv(horas_quieta=3)
        self.assertEqual(self._reactivar(), 1)
        conv.refresh_from_db()
        self.assertEqual(conv.estado, Conversacion.Estado.BOT_ACTIVO)
        self.assertIsNone(conv.tomada_por_id)

    def test_conversacion_reciente_sigue_en_espera(self):
        conv = self._conv(horas_quieta=1)
        self.assertEqual(self._reactivar(), 0)
        conv.refresh_from_db()
        self.assertEqual(conv.estado, Conversacion.Estado.ESPERA_HUMANO)

    def test_si_el_personal_escribio_hace_poco_sigue_en_espera(self):
        conv = self._conv(horas_quieta=3)
        self.assertEqual(self._reactivar(mensajes_recientes=True), 0)
        conv.refresh_from_db()
        self.assertEqual(conv.estado, Conversacion.Estado.ESPERA_HUMANO)


class ExpirarBorradoresEstancadosTests(TestCase):
    def _pedido_manual(self, *, telefono="", cliente_id=42):
        return SimpleNamespace(
            pk=700, cliente=SimpleNamespace(pk=cliente_id, telefono=telefono), total=Decimal("14000"),
        )

    def _borrador_abierto(self, numero, *, cliente_id=None, metodo_pago_id=None):
        conv = Conversacion.objects.create(
            numero=numero, estado=Conversacion.Estado.PIDIENDO_METODO_PAGO, cliente_id=cliente_id,
        )
        borrador = BorradorPedido.objects.create(
            conversacion=conv, estado=BorradorPedido.Estado.ESPERANDO_METODO_PAGO,
            cliente_id=cliente_id, metodo_pago_id=metodo_pago_id,
            items=[{"producto_id": 1, "nombre": "x", "cantidad": 1,
                    "precio_unitario": "14000", "observaciones": ""}],
        )
        return conv, borrador

    def test_pedido_manual_cierra_el_borrador_sin_escribirle(self):
        conv, borrador = self._borrador_abierto("573007778814", cliente_id=42, metodo_pago_id=2)
        with mock.patch.object(services, "encolar_envio") as enc:
            self.assertEqual(services.cerrar_borrador_por_pedido_manual(pedido=self._pedido_manual()), 1)
            # Ni al expirar: ya no está abierto.
            self.assertEqual(services.expirar_borradores_estancados(minutos=0), 0)
        borrador.refresh_from_db()
        conv.refresh_from_db()
        self.assertEqual(borrador.estado, BorradorPedido.Estado.CANCELADO)
        self.assertEqual(borrador.pedido_id, 700)
        self.assertEqual(conv.estado, Conversacion.Estado.BOT_ACTIVO)
        enc.assert_not_called()

    def test_pedido_manual_encuentra_el_borrador_por_telefono(self):
        _, borrador = self._borrador_abierto("573007778815")
        pedido = self._pedido_manual(telefono="300 777 8815")
        self.assertEqual(services.cerrar_borrador_por_pedido_manual(pedido=pedido), 1)
        borrador.refresh_from_db()
        self.assertEqual(borrador.pedido_id, 700)

    def test_pedido_manual_no_toca_el_borrador_de_otro_cliente(self):
        _, borrador = self._borrador_abierto("573007778816", cliente_id=43)
        self.assertEqual(services.cerrar_borrador_por_pedido_manual(pedido=self._pedido_manual()), 0)
        borrador.refresh_from_db()
        self.assertEqual(borrador.estado, BorradorPedido.Estado.ESPERANDO_METODO_PAGO)

    def _responder_tras_pedido_manual(self, numero, texto, *, metodo=None):
        conv, _ = self._borrador_abierto(numero, cliente_id=42)
        services.cerrar_borrador_por_pedido_manual(pedido=self._pedido_manual())
        conv.refresh_from_db()
        pedido = SimpleNamespace(
            pk=700, total=Decimal("14000"), metodo_pago_id=1 if metodo else None,
            metodo_pago=SimpleNamespace(nombre=metodo) if metodo else None,
        )
        asignado = SimpleNamespace(
            pk=700, total=Decimal("14000"), metodo_pago_id=2, metodo_pago=SimpleNamespace(nombre="Nequi"),
        )
        with mock.patch.object(services, "metodos_pago_bot", return_value=METODOS), \
             mock.patch.object(services, "Pedido") as Ped, \
             mock.patch.object(services, "asignar_metodo_pago", return_value=asignado) as asignar, \
             mock.patch.object(services, "encolar_envio") as enc:
            Ped.objects.filter.return_value.exclude.return_value.select_related.return_value.first.return_value = pedido
            respondio = services._responder_pedido_ya_tomado(conversacion=conv, texto=texto)
            otra_vez = services._responder_pedido_ya_tomado(conversacion=conv, texto=texto)
        return respondio, otra_vez, asignar, enc

    def test_responde_una_vez_que_el_pedido_ya_esta_registrado(self):
        for i, texto in enumerate(["sí", "20 mil", "1"]):
            with self.subTest(texto=texto):
                respondio, otra_vez, _, enc = self._responder_tras_pedido_manual(
                    f"57300777882{i}", texto, metodo="Efectivo"
                )
                self.assertTrue(respondio)
                self.assertFalse(otra_vez)
                self.assertEqual(enc.call_count, 1)
                self.assertIn("no tienes que pedirlo otra vez", enc.call_args.kwargs["texto"])

    def test_nequi_asigna_el_medio_al_pedido_sin_definir_y_da_los_datos(self):
        respondio, _, asignar, enc = self._responder_tras_pedido_manual("573007778830", "nequi")
        self.assertTrue(respondio)
        asignar.assert_called_once()
        self.assertEqual(asignar.call_args.args[1], 2)
        self.assertIn("Pago: Nequi", enc.call_args.kwargs["texto"])
        self.assertIn("Nequi, Daviplata o llave Bre-B", enc.call_args.kwargs["texto"])

    def test_medio_ya_elegido_no_se_cambia(self):
        _, _, asignar, enc = self._responder_tras_pedido_manual("573007778831", "nequi", metodo="Efectivo")
        asignar.assert_not_called()
        self.assertIn("Pago: Efectivo", enc.call_args.kwargs["texto"])

    def test_pedido_nuevo_o_cancelar_siguen_su_camino(self):
        for i, texto in enumerate(["2 almuerzos", "cancelen mi pedido", "qué hay de almuerzo hoy para mañana temprano"]):
            with self.subTest(texto=texto):
                respondio, _, _, enc = self._responder_tras_pedido_manual(f"57300777884{i}", texto)
                self.assertFalse(respondio)
                enc.assert_not_called()

    def test_sin_pedido_manual_no_cambia_la_respuesta(self):
        conv, borrador = self._borrador_abierto("573007778850", cliente_id=42)
        services.cancelar_borrador(borrador=borrador)
        with mock.patch.object(services, "encolar_envio") as enc:
            self.assertFalse(services._responder_pedido_ya_tomado(conversacion=conv, texto="sí"))
        enc.assert_not_called()

    def _borrador_viejo(self, numero, metodo_pago_id=None):
        conv = Conversacion.objects.create(
            numero=numero, estado=Conversacion.Estado.ESPERANDO_CONFIRMACION
        )
        borrador = BorradorPedido.objects.create(
            conversacion=conv, estado=BorradorPedido.Estado.ESPERANDO_CONFIRMACION,
            metodo_pago_id=metodo_pago_id,
            items=[{"producto_id": 1, "nombre": "x", "cantidad": 1,
                    "precio_unitario": "1000", "observaciones": ""}],
        )
        BorradorPedido.objects.filter(pk=borrador.pk).update(
            actualizado_en=timezone.now() - timedelta(minutes=45)
        )
        return conv, borrador

    def test_sin_medio_de_pago_libera_el_borrador_sin_escribirle(self):
        conv, borrador = self._borrador_viejo("573007778811")
        with mock.patch.object(services, "encolar_envio") as enc:
            liberados = services.expirar_borradores_estancados(minutos=30)
        self.assertEqual(liberados, 1)
        borrador.refresh_from_db()
        conv.refresh_from_db()
        self.assertEqual(borrador.estado, BorradorPedido.Estado.CANCELADO)
        self.assertEqual(conv.estado, Conversacion.Estado.BOT_ACTIVO)
        enc.assert_not_called()

    def test_con_medio_de_pago_avisa_que_dejo_pendiente_el_pedido(self):
        conv, borrador = self._borrador_viejo("573007778812", metodo_pago_id=2)
        with mock.patch.object(services, "encolar_envio") as enc:
            services.expirar_borradores_estancados(minutos=30)
        borrador.refresh_from_db()
        self.assertEqual(borrador.estado, BorradorPedido.Estado.CANCELADO)
        self.assertIn("pendiente", enc.call_args.kwargs["texto"].lower())

    def test_sin_confirmar_no_recibe_recordatorio_de_comprobante(self):
        self._borrador_viejo("573007778813", metodo_pago_id=2)
        with mock.patch.object(services, "MetodoPago") as Metodo, \
             mock.patch.object(services, "_en_horario_de_recordar", return_value=True), \
             mock.patch.object(services, "_recordar_comprobantes_manuales", return_value=0), \
             mock.patch.object(services, "encolar_envio") as enc:
            Metodo.objects.values_list.return_value = [(2, "Nequi")]
            enviados = services.recordar_comprobantes_pendientes(minutos=15)
        self.assertEqual(enviados, 0)
        enc.assert_not_called()

    def test_no_toca_borradores_recientes(self):
        conv = Conversacion.objects.create(
            numero="573007778822", estado=Conversacion.Estado.ESPERANDO_CONFIRMACION
        )
        BorradorPedido.objects.create(
            conversacion=conv, estado=BorradorPedido.Estado.ESPERANDO_CONFIRMACION,
            items=[{"producto_id": 1, "nombre": "x", "cantidad": 1,
                    "precio_unitario": "1000", "observaciones": ""}],
        )
        liberados = services.expirar_borradores_estancados(minutos=30)
        self.assertEqual(liberados, 0)
        conv.refresh_from_db()
        self.assertEqual(conv.estado, Conversacion.Estado.ESPERANDO_CONFIRMACION)


def _pedidos_falsos(total=0, valor=Decimal("0")):
    """Sustituto de `Pedido.objects` (tabla de negocio, sin tabla de prueba)."""
    falso = mock.Mock()
    falso.filter.return_value.exclude.return_value.aggregate.return_value = {"s": valor}
    falso.filter.return_value.exclude.return_value.count.return_value = total
    return falso


class MetricasPeriodoTests(TestCase):
    def test_metricas_vacias(self):
        with mock.patch.object(services.Pedido, "objects", _pedidos_falsos()):
            m = services.metricas_periodo(desde=date(2020, 1, 1), hasta=date(2020, 1, 31))
        self.assertEqual(m["pedidos_total"], 0)
        self.assertEqual(m["ia_llamadas"], 0)
        self.assertEqual(m["ia_costo_estimado_usd"], Decimal("0"))

    def test_cuenta_pedidos_de_whatsapp(self):
        with mock.patch.object(services.Pedido, "objects", _pedidos_falsos(total=3, valor=Decimal("84000"))):
            m = services.metricas_periodo(desde=date.today(), hasta=date.today())
        self.assertEqual(m["pedidos_total"], 3)
        self.assertEqual(m["pedidos_valor"], Decimal("84000"))

    def test_cuenta_llamadas_ia_y_estima_costo(self):
        conv = Conversacion.objects.create(numero="573007778833")
        LlamadaIA.objects.create(
            conversacion=conv, numero=conv.numero, modelo="claude-haiku-4-5",
            intencion="pedido", tokens_entrada=1_000_000, tokens_salida=500_000, exito=True,
        )
        LlamadaIA.objects.create(conversacion=conv, numero=conv.numero, exito=False, error="boom")
        hoy = date.today()
        with mock.patch.object(services.Pedido, "objects", _pedidos_falsos()):
            m = services.metricas_periodo(desde=hoy, hasta=hoy)
        self.assertEqual(m["ia_llamadas"], 2)
        self.assertEqual(m["ia_fallidas"], 1)
        self.assertEqual(m["ia_tokens_entrada"], 1_000_000)
        # 1M entrada * $1/M + 0.5M salida * $5/M = $1 + $2.5 = $3.5
        self.assertEqual(m["ia_costo_estimado_usd"], Decimal("3.50"))

    def test_cada_modelo_se_cobra_a_su_precio(self):
        for modelo in ("claude-haiku-4-5", "claude-haiku-5-5", "claude-haiku-5-5", ""):
            LlamadaIA.objects.create(numero="573007778855", modelo=modelo, exito=True,
                                     tokens_entrada=1_000_000, tokens_salida=1_000_000)
        with mock.patch.object(services.Pedido, "objects", _pedidos_falsos()):
            m = services.metricas_periodo(desde=date.today(), hasta=date.today())
        # 4.5: 1 + 5 = 6. 5.5: 0,10 + 0,50 = 0,60 dos veces. Sin modelo: el más caro, 6.
        self.assertEqual(m["ia_costo_estimado_usd"], Decimal("13.20"))

    def test_cuenta_pagos_reportados_por_estado(self):
        conv = Conversacion.objects.create(numero="573007778844")
        PagoReportado.objects.create(conversacion=conv, estado=PagoReportado.Estado.PENDIENTE)
        PagoReportado.objects.create(conversacion=conv, estado=PagoReportado.Estado.VERIFICADO)
        hoy = date.today()
        with mock.patch.object(services.Pedido, "objects", _pedidos_falsos()):
            m = services.metricas_periodo(desde=hoy, hasta=hoy)
        self.assertEqual(m["pagos_reportados_total"], 2)
        self.assertEqual(m["pagos_reportados_pendientes"], 1)
        self.assertEqual(m["pagos_reportados_verificados"], 1)


# --------------------------------------------------------------------------- #
#  Aviso de privacidad (Ley 1581 de 2012)
# --------------------------------------------------------------------------- #
class AvisoPrivacidadTests(TestCase):
    """La primera vez que un número escribe recibe el aviso de privacidad
    (una sola vez) y queda guardada la fecha como prueba."""

    def _evento(self, wamid, numero="573001112233", texto="hola"):
        from .models import EventoWhatsApp

        return EventoWhatsApp.objects.create(
            wamid=wamid, numero=numero, tipo_mensaje=EventoWhatsApp.TipoMensaje.TEXT, texto=texto
        )

    def _avisos(self, numero="573001112233"):
        from .models import Envio

        return Envio.objects.filter(numero=numero, texto__contains="Aviso de privacidad")

    @override_settings(WHATSAPP_WAHA={"PUBLIC_BASE_URL": "https://zeragest.ejemplo.co/"})
    def test_primer_mensaje_recibe_aviso_con_enlace_y_queda_la_fecha(self):
        with mock.patch.object(services, "emparejar_cliente", return_value=None), \
             mock.patch.object(services, "encolar_envio"):
            services.procesar_evento(evento=self._evento("wamid.PRIV1"))
        aviso = self._avisos().get()
        self.assertIn("https://zeragest.ejemplo.co/legal/privacidad/", aviso.texto)
        conv = services.obtener_conversacion(numero="573001112233")
        self.assertIsNotNone(conv.aviso_privacidad_en)

    def test_el_aviso_no_se_repite_en_mensajes_siguientes(self):
        with mock.patch.object(services, "emparejar_cliente", return_value=None), \
             mock.patch.object(services, "encolar_envio"):
            services.procesar_evento(evento=self._evento("wamid.PRIV2"))
            services.procesar_evento(evento=self._evento("wamid.PRIV3", texto="menú"))
        self.assertEqual(self._avisos().count(), 1)

    def test_si_una_persona_atiende_el_bot_no_envia_el_aviso(self):
        conv = services.obtener_conversacion(numero="573001112233")
        conv.estado = Conversacion.Estado.ESPERA_HUMANO
        conv.save(update_fields=["estado"])
        with mock.patch.object(services, "emparejar_cliente", return_value=None), \
             mock.patch.object(services, "encolar_envio"):
            services.procesar_evento(evento=self._evento("wamid.PRIV4"))
        self.assertFalse(self._avisos().exists())

    def test_sin_dominio_el_aviso_sale_sin_enlace(self):
        texto = respuestas.texto_aviso_privacidad("Doña Tere", "")
        self.assertIn("Doña Tere", texto)
        self.assertNotIn("http", texto)


# =========================================================================== #
#  Salsas (comidas rápidas) y medio de pago — pasos del pedido sin IA
# =========================================================================== #
SALSAS = ["Tomate", "Mayonesa", "Rosada", "Mostaza", "BBQ", "Piña", "Tártara"]


class DetectarSalsasYMetodoTests(SimpleTestCase):
    def test_salsas_mencionadas_en_orden_del_catalogo(self):
        self.assertEqual(intenciones.detectar_salsas("bbq y tomate porfa", SALSAS), ["Tomate", "BBQ"])

    def test_salsas_sin_tildes_ni_mayusculas(self):
        self.assertEqual(intenciones.detectar_salsas("PINA y tartara", SALSAS), ["Piña", "Tártara"])

    def test_sin_salsas(self):
        for t in ["no", "sin salsas", "ninguna", "así sola"]:
            self.assertEqual(intenciones.detectar_salsas(t, SALSAS), [], t)

    def test_todas(self):
        self.assertEqual(intenciones.detectar_salsas("todas", SALSAS), SALSAS)

    def test_sin_una_salsa_no_la_cuenta(self):
        self.assertEqual(intenciones.detectar_salsas("mayonesa, sin tomate", SALSAS), ["Mayonesa"])

    def test_texto_sin_salsas_no_se_entiende(self):
        self.assertIsNone(intenciones.detectar_salsas("¿a qué hora llega?", SALSAS))

    def test_metodo_por_numero_o_nombre(self):
        self.assertEqual(intenciones.detectar_metodo_pago("2", METODOS), 2)
        self.assertEqual(intenciones.detectar_metodo_pago("por nequi", METODOS), 2)
        self.assertEqual(intenciones.detectar_metodo_pago("en efectivo", METODOS), 1)
        self.assertEqual(intenciones.detectar_metodo_pago("te transfiero", METODOS), 4)

    def test_metodo_no_entendido(self):
        self.assertIsNone(intenciones.detectar_metodo_pago("9", METODOS))
        self.assertIsNone(intenciones.detectar_metodo_pago("ya voy", METODOS))

    def test_cancelacion(self):
        self.assertTrue(intenciones.detectar_cancelacion("cancela todo"))
        self.assertFalse(intenciones.detectar_cancelacion("no"))


class SalsasYMedioPagoFlowTests(TestCase):
    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001119999")
        self.candidatos = [
            {"nombre": "Hamburguesa", "precio": Decimal("15000"), "producto_id": 31, "lleva_salsas": True},
            {"nombre": "Gaseosa", "precio": Decimal("3000"), "producto_id": 32, "lleva_salsas": False},
        ]
        for nombre, valor in (
            ("catalogo_vigente", self.candidatos),
            ("metodos_pago_bot", METODOS),
            ("saldo_por_recordar", Decimal("0")),
            ("salsas_vigentes", SALSAS),
        ):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)

    def _pedir(self, items, **datos):
        base = {"intencion": "pedido", "items": items, "apartamento": "", "pago_metodo": "",
                "pago_valor": -1, "pago_referencia": ""}
        base.update(datos)
        with mock.patch.object(services, "encolar_envio") as enc:
            accion = services._procesar_intencion_pedido(conversacion=self.conv, datos=base, borrador=None)
        self.conv.refresh_from_db()
        return accion, enc.call_args.kwargs["texto"]

    def _responder(self, funcion, texto):
        with mock.patch.object(services, "encolar_envio") as enc:
            accion = funcion(conversacion=self.conv, texto=texto)
        self.conv.refresh_from_db()
        return accion, enc.call_args.kwargs["texto"]

    def _hamburguesa(self, observaciones=""):
        return [{"nombre_catalogo": "Hamburguesa", "cantidad": 1, "observaciones": observaciones}]

    def test_producto_con_salsas_pregunta_con_el_mensaje_fijo(self):
        _, texto = self._pedir(self._hamburguesa())
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_SALSAS)
        self.assertEqual(texto, f"¿Con qué salsas? Tenemos: {', '.join(SALSAS)}")

    def test_producto_sin_salsas_no_pregunta(self):
        self._pedir([{"nombre_catalogo": "Gaseosa", "cantidad": 1, "observaciones": ""}])
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_APARTAMENTO)

    def test_si_ya_dijo_las_salsas_al_pedir_no_se_pregunta(self):
        self._pedir(self._hamburguesa("con bbq"))
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_APARTAMENTO)

    def test_un_no_suelto_en_la_nota_no_cuenta_como_sin_salsas(self):
        self._pedir(self._hamburguesa("no cebolla"))
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_SALSAS)

    def test_respuesta_de_salsas_queda_como_nota_y_sigue(self):
        self._pedir(self._hamburguesa("sin cebolla"))
        accion, texto = self._responder(services._procesar_respuesta_salsas, "tomate y bbq")
        self.assertEqual(accion, "respuesta")
        borrador = services.obtener_borrador_abierto(self.conv)
        item = borrador.items[0]
        self.assertEqual(item["observaciones"], "sin cebolla; Salsas: tomate y bbq")
        self.assertTrue(item["salsas_ok"])
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_APARTAMENTO)
        self.assertIn("apartamento", texto.lower())

    def test_respuesta_sin_salsas(self):
        self._pedir(self._hamburguesa())
        self._responder(services._procesar_respuesta_salsas, "no")
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(borrador.items[0]["observaciones"], "Sin salsas")

    def test_salsas_no_entendidas_repregunta_y_cuenta(self):
        self._pedir(self._hamburguesa())
        _, texto = self._responder(services._procesar_respuesta_salsas, "¿cuánto se demora?")
        self.assertIn("No te entendí las salsas", texto)
        self.assertEqual(self.conv.contador_baja_confianza, 1)
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_SALSAS)

    def test_cancelar_mientras_pregunta_salsas(self):
        self._pedir(self._hamburguesa())
        self._responder(services._procesar_respuesta_salsas, "cancelar")
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))
        self.assertEqual(self.conv.estado, Conversacion.Estado.BOT_ACTIVO)

    def test_corregir_cantidad_no_vuelve_a_preguntar_salsas(self):
        self.conv.cliente_id = 999
        self.conv.save()
        self._pedir(self._hamburguesa())
        self._responder(services._procesar_respuesta_salsas, "rosada")
        borrador = services.obtener_borrador_abierto(self.conv)
        with mock.patch.object(services, "encolar_envio"):
            services._procesar_intencion_pedido(
                conversacion=self.conv, borrador=borrador,
                datos={"intencion": "pedido", "items": [
                    {"nombre_catalogo": "Hamburguesa", "cantidad": 2, "observaciones": ""}
                ], "apartamento": "", "pago_metodo": "", "pago_valor": -1, "pago_referencia": ""},
            )
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_METODO_PAGO)
        borrador.refresh_from_db()
        self.assertEqual(borrador.items[0]["cantidad"], 2)
        self.assertIn("rosada", borrador.items[0]["observaciones"])

    def test_medio_de_pago_por_numero_pasa_al_resumen(self):
        self.conv.cliente_id = 999
        self.conv.save()
        self._pedir([{"nombre_catalogo": "Gaseosa", "cantidad": 1, "observaciones": ""}])
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_METODO_PAGO)
        _, texto = self._responder(services._procesar_respuesta_metodo_pago, "2")
        self.assertEqual(self.conv.estado, Conversacion.Estado.ESPERANDO_CONFIRMACION)
        self.assertEqual(services.obtener_borrador_abierto(self.conv).metodo_pago_id, 2)
        self.assertIn("Pago: Nequi", texto)
        self.assertIn("confirmas", texto.lower())

    def test_medio_de_pago_no_entendido_repregunta(self):
        self.conv.cliente_id = 999
        self.conv.save()
        self._pedir([{"nombre_catalogo": "Gaseosa", "cantidad": 1, "observaciones": ""}])
        _, texto = self._responder(services._procesar_respuesta_metodo_pago, "ahorita miro")
        self.assertIn("No te entendí", texto)
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_METODO_PAGO)

    def test_procesar_evento_enruta_la_respuesta_de_salsas_sin_ia(self):
        from .models import EventoWhatsApp

        self._pedir(self._hamburguesa())
        evento = EventoWhatsApp.objects.create(
            wamid="wamid.SALSA1", numero=self.conv.numero,
            tipo_mensaje=EventoWhatsApp.TipoMensaje.TEXT, texto="mayonesa",
        )
        with mock.patch.object(services, "emparejar_cliente", return_value=None), \
             mock.patch.object(ia, "interpretar_mensaje") as interpretar, \
             mock.patch.object(services, "encolar_envio"):
            services.procesar_evento(evento=evento)
        interpretar.assert_not_called()
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_APARTAMENTO)


class ConfirmarBorradorConMedioPagoTests(TestCase):
    def test_pasa_el_medio_de_pago_activo_a_crear_pedido(self):
        conv = Conversacion.objects.create(numero="573000000002")
        borrador = BorradorPedido.objects.create(
            conversacion=conv, cliente_id=42, metodo_pago_id=2,
            items=[{"producto_id": 21, "nombre": "Menú 1", "cantidad": 1,
                    "precio_unitario": "14000", "observaciones": ""}],
        )
        metodo = SimpleNamespace(pk=2, nombre="Nequi")
        filtro = mock.Mock()
        filtro.first.return_value = metodo
        with mock.patch.object(services.Cliente.objects, "get", return_value=SimpleNamespace(pk=42)), \
             mock.patch.object(services.MetodoPago.objects, "filter", return_value=filtro), \
             mock.patch.object(services, "crear_pedido",
                               return_value=SimpleNamespace(pk=78, total=Decimal("14000"))) as cp:
            services.confirmar_borrador(borrador=borrador)
        self.assertIs(cp.call_args.kwargs["metodo_pago"], metodo)


class OpcionesDelProductoTests(TestCase):
    """«Desayuno completo» sin decir con qué: el bot pide escoger entre las
    opciones de la descripción antes de seguir con el pedido."""

    OPCIONES = "pan o arepa; chocolate o jugo de naranja"

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001118888")
        self.candidatos = [{
            "nombre": "Desayuno completo", "precio": Decimal("12000"), "producto_id": 41,
            "descripcion": "Incluye pan o arepa, y chocolate o jugo de naranja",
        }]
        for nombre, valor in (("catalogo_vigente", self.candidatos), ("metodos_pago_bot", METODOS)):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)

    def _datos(self, observaciones=""):
        return {
            "intencion": "pedido",
            "items": [{"nombre_catalogo": "Desayuno completo", "cantidad": 1,
                       "observaciones": observaciones}],
            "fuera_de_horario": [], "apartamento": "", "pago_metodo": "", "pago_valor": -1,
            "pago_referencia": "", "_meta": {"modelo": "claude-haiku-4-5"},
        }

    def test_resolver_marca_las_opciones_pendientes(self):
        items, _ = services._resolver_items(self._datos()["items"], self.candidatos)
        self.assertFalse(items[0]["opciones_ok"])
        self.assertEqual(items[0]["falta_elegir"], self.OPCIONES)

    def test_dos_desayunos_distintos_en_un_mensaje_no_se_pierde_ninguno(self):
        datos = self._datos()
        datos["items"] = [
            {"nombre_catalogo": "Desayuno completo", "cantidad": 1, "observaciones": "arepa, chocolate"},
            {"nombre_catalogo": "Desayuno completo", "cantidad": 1, "observaciones": "pan, jugo de naranja"},
        ]
        self.conv.cliente_id = 999
        self.conv.save()
        with mock.patch.object(services, "encolar_envio"):
            services._procesar_intencion_pedido(conversacion=self.conv, datos=datos, borrador=None)
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(len(borrador.items), 1)
        self.assertEqual(borrador.items[0]["cantidad"], 2)
        self.assertEqual(borrador.items[0]["observaciones"], "1 arepa, chocolate / 1 pan, jugo de naranja")
        self.assertTrue(borrador.items[0]["opciones_ok"])

    def test_sin_descripcion_no_se_preguntan_opciones(self):
        candidatos = [{**self.candidatos[0], "descripcion": ""}]
        items, _ = services._resolver_items(self._datos()["items"], candidatos)
        self.assertTrue(items[0]["opciones_ok"])

    def test_texto_pedir_opciones(self):
        texto = respuestas.texto_pedir_opciones(
            [{"nombre": "Desayuno completo", "falta_elegir": self.OPCIONES}]
        )
        self.assertIn("*Desayuno completo* escoge:", texto)
        self.assertIn("• pan o arepa\n• chocolate o jugo de naranja", texto)

    def test_pedido_sin_opciones_las_pregunta_primero(self):
        with mock.patch.object(services, "encolar_envio") as enc:
            accion = services._procesar_intencion_pedido(
                conversacion=self.conv, datos=self._datos(), borrador=None
            )
        self.assertEqual(accion, "respuesta")
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.BOT_ACTIVO)
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(borrador.estado, BorradorPedido.Estado.ARMANDO)
        self.assertIn("pan o arepa", enc.call_args.kwargs["texto"])
        self.assertIn("falta elegir: " + self.OPCIONES, services._contexto_borrador(borrador))

    def test_respuesta_con_palabra_de_menu_va_a_la_ia_y_sigue_el_pedido(self):
        with mock.patch.object(services, "encolar_envio"):
            services._procesar_intencion_pedido(
                conversacion=self.conv, datos=self._datos(), borrador=None
            )
        interpretar = mock.Mock(return_value=self._datos(observaciones="arepa, chocolate"))
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(ia, "interpretar_mensaje", interpretar), \
             mock.patch.object(services, "_responder_menu") as menu, \
             mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(
                conversacion=self.conv, texto="el desayuno con arepa y chocolate"
            )
        menu.assert_not_called()
        interpretar.assert_called_once()
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_APARTAMENTO)
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(len(borrador.items), 1)
        self.assertEqual(borrador.items[0]["observaciones"], "arepa, chocolate")
        self.assertIn("apartamento", enc.call_args.kwargs["texto"].lower())

    def test_si_la_ia_no_entiende_vuelve_a_mostrar_las_opciones(self):
        with mock.patch.object(services, "encolar_envio"):
            services._procesar_intencion_pedido(
                conversacion=self.conv, datos=self._datos(), borrador=None
            )
        otro = {**self._datos(), "intencion": "otro", "items": []}
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(ia, "interpretar_mensaje", return_value=otro), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto="mmm")
        self.assertIn("No te entendí", enc.call_args.kwargs["texto"])
        self.assertIn("pan o arepa", enc.call_args.kwargs["texto"])

    def test_cancelar_mientras_escoge(self):
        with mock.patch.object(services, "encolar_envio"):
            services._procesar_intencion_pedido(
                conversacion=self.conv, datos=self._datos(), borrador=None
            )
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(ia, "interpretar_mensaje") as interpretar, \
             mock.patch.object(services, "encolar_envio"):
            services._responder_automatico(conversacion=self.conv, texto="cancelar")
        interpretar.assert_not_called()
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))

    def test_lee_las_opciones_de_la_descripcion_sin_ia(self):
        # Lo que va sin «o» (caldo, huevos) ya viene incluido: no se pregunta.
        self.assertEqual(
            intenciones.opciones_de_descripcion("caldo, huevos, chocolate o jugo, pan o arepa"),
            [["chocolate", "jugo"], ["pan", "arepa"]],
        )
        self.assertEqual(intenciones.opciones_de_descripcion("Hamburguesa con papas y gaseosa"), [])

    def test_opciones_pendientes_segun_la_nota(self):
        grupos = [["chocolate", "jugo de naranja"], ["pan", "arepa"]]
        self.assertEqual(intenciones.opciones_pendientes(grupos, "con arepa"), [["chocolate", "jugo de naranja"]])
        self.assertEqual(intenciones.opciones_pendientes(grupos, "naranja y pan"), [])
        self.assertEqual(intenciones.opciones_pendientes(grupos, ""), grupos)

    DESAYUNO_18_NOV = ("Caldo o changua o caldo de Papa con huevo , huevos(pericos, rancheros, batidos), "
                       "chocolate o jugo, arepa o pan")

    def _desayuno_esperando(self, texto, observaciones="con jugo"):
        """Caso real (18 nov): el desayuno espera sus opciones y la IA responde
        «pedido» sin ítems. Devuelve (borrador, texto enviado)."""
        candidatos = [{**self.candidatos[0], "descripcion": self.DESAYUNO_18_NOV}]
        vacio = {**self._datos(), "items": []}
        with mock.patch.object(services, "catalogo_vigente", return_value=candidatos), \
             mock.patch.object(services, "encolar_envio"):
            services._procesar_intencion_pedido(
                conversacion=self.conv, datos=self._datos(observaciones), borrador=None
            )
            with mock.patch.object(ia, "ia_habilitada", return_value=True), \
                 mock.patch.object(ia, "interpretar_mensaje", return_value=vacio), \
                 mock.patch.object(services, "encolar_envio") as enc:
                services._responder_automatico(conversacion=self.conv, texto=texto)
        return services.obtener_borrador_abierto(self.conv), enc.call_args.kwargs["texto"]

    def test_la_ia_no_devuelve_el_desayuno_y_el_codigo_lee_las_opciones(self):
        borrador, texto = self._desayuno_esperando("Huevos Rancheros \nCaldo de papa con huevo \nPan")
        item = borrador.items[0]
        self.assertTrue(item["opciones_ok"])
        self.assertEqual(item["observaciones"], "con jugo, rancheros, caldo de papa con huevo, pan")
        self.assertIn("apartamento", texto.lower())

    def test_una_pregunta_no_escoge_y_solo_pregunta_lo_que_falta(self):
        borrador, texto = self._desayuno_esperando("Huevos rancheros y caldo de papa con huevo\nCómo es la arepa?")
        self.assertEqual(borrador.items[0]["falta_elegir"], "arepa o pan")
        self.assertIn("• arepa o pan", texto)
        self.assertNotIn("rancheros", texto)

    def test_opciones_elegidas(self):
        grupos = intenciones.opciones_de_descripcion(self.DESAYUNO_18_NOV)
        self.assertEqual(
            intenciones.opciones_elegidas(grupos, "Rancheros\nCaldo de papa con huevo \nPan"),
            ["rancheros", "caldo de papa con huevo", "pan"],
        )
        self.assertEqual(intenciones.opciones_elegidas(grupos, "¿Cómo es la arepa?"), [])
        self.assertEqual(intenciones.opciones_elegidas(grupos, "Ya dije"), [])

    def test_con_la_descripcion_real_solo_pregunta_las_dos_opciones(self):
        candidatos = [{**self.candidatos[0], "descripcion": "caldo, huevos, chocolate o jugo, pan o arepa"}]
        with mock.patch.object(services, "catalogo_vigente", return_value=candidatos), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_intencion_pedido(conversacion=self.conv, datos=self._datos(), borrador=None)
        texto = enc.call_args.kwargs["texto"]
        self.assertIn("• chocolate o jugo\n• pan o arepa", texto)
        self.assertNotIn("caldo", texto)
        self.assertNotIn("huevos", texto)

    def test_responde_por_partes_y_se_suman(self):
        with mock.patch.object(services, "encolar_envio"):
            services._procesar_intencion_pedido(
                conversacion=self.conv, datos=self._datos("chocolate"), borrador=None
            )
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(borrador.items[0]["falta_elegir"], "pan o arepa")
        # La IA solo devuelve lo nuevo («arepa»); el bot no pierde el «chocolate».
        with mock.patch.object(services, "encolar_envio"):
            services._procesar_intencion_pedido(
                conversacion=self.conv, datos=self._datos("arepa"), borrador=borrador
            )
        borrador.refresh_from_db()
        self.assertTrue(borrador.items[0]["opciones_ok"])
        self.assertEqual(borrador.items[0]["observaciones"], "chocolate, arepa")


class CatalogoComidasRapidasTests(TestCase):
    def test_franja_imagen_vende_sus_productos_disponibles(self):
        franja = Franja.objects.create(
            nombre="Rápidas prueba", clave="rapidas-prueba", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(17, 0), hora_fin=time(22, 0),
        )
        ItemMenu.objects.create(franja=franja, nombre="Hamburguesa", producto_id=31, lleva_salsas=True)
        ItemMenu.objects.create(franja=franja, nombre="Perro", producto_id=33, lleva_salsas=True)
        disponibles = [SimpleNamespace(pk=31, precio=Decimal("15000"), descripcion="")]  # el 33 está agotado
        with mock.patch("apps.productos.models.Producto.objects") as productos:
            productos.filter.return_value = disponibles
            catalogo = services._catalogo_franja_productos(franja)
        self.assertEqual(catalogo, [{
            "nombre": "Hamburguesa", "precio": Decimal("15000"),
            "producto_id": 31, "lleva_salsas": True, "franja_id": franja.pk,
        }])

    def test_descripcion_del_producto_va_al_catalogo(self):
        franja = Franja.objects.create(
            nombre="Desayunos desc", clave="desayunos-desc", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(7, 0), hora_fin=time(10, 0),
        )
        ItemMenu.objects.create(franja=franja, nombre="Desayuno completo", producto_id=41)
        disponibles = [SimpleNamespace(
            pk=41, precio=Decimal("12000"), descripcion=" Pan o arepa, chocolate o jugo de naranja "
        )]
        with mock.patch("apps.productos.models.Producto.objects") as productos:
            productos.filter.return_value = disponibles
            catalogo = services._catalogo_franja_productos(franja)
        self.assertEqual(catalogo[0]["descripcion"], "Pan o arepa, chocolate o jugo de naranja")

    def test_lista_de_salsas_de_la_franja(self):
        franja = Franja(salsas="Tomate, BBQ ,, Piña")
        self.assertEqual(franja.lista_salsas, ["Tomate", "BBQ", "Piña"])


class FranjaAbiertaSinProductosTests(TestCase):
    """Desayunos abiertos pero sin productos enlazados: antes el bot decía
    «no hay servicio» o repetía el menú; ahora pasa el pedido a una persona."""

    def setUp(self):
        self.franja = Franja.objects.create(
            nombre="Desayunos prueba", clave="desayunos-prueba", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(7, 0), hora_fin=time(10, 0),
        )
        self.conv = Conversacion.objects.create(numero="573001119999")
        parche = mock.patch.object(services, "contenido_vigente", return_value=(self.franja, None))
        parche.start()
        self.addCleanup(parche.stop)

    def _datos(self, intencion):
        return {
            "intencion": intencion,
            "items": [{"nombre_catalogo": "Calentado", "cantidad": 2, "observaciones": ""}],
            "fuera_de_horario": [], "apartamento": "", "pago_metodo": "", "pago_valor": -1,
            "pago_referencia": "", "_meta": {"modelo": "claude-haiku-4-5"},
        }

    def test_detecta_la_franja_imagen_sin_productos(self):
        self.assertEqual(services.franja_abierta_sin_productos(), self.franja)

    def test_franja_con_productos_vendibles_no_cuenta(self):
        catalogo = [{"nombre": "Calentado", "producto_id": 5}]
        with mock.patch.object(services, "_catalogo_franja_productos", return_value=catalogo):
            self.assertIsNone(services.franja_abierta_sin_productos())

    def test_franja_de_menu_no_cuenta(self):
        self.franja.tipo = Franja.Tipo.MENU
        self.assertIsNone(services.franja_abierta_sin_productos())

    def test_pedido_pasa_a_humano_en_vez_de_sin_servicio(self):
        with mock.patch.object(services, "encolar_envio") as enc:
            accion = services._procesar_intencion_pedido(
                conversacion=self.conv, datos=self._datos("pedido"), borrador=None
            )
        self.assertEqual(accion, "traspaso")
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.ESPERA_HUMANO)
        self.assertNotIn("servicio", enc.call_args.kwargs["texto"].lower())

    def test_quiero_desayunos_no_repite_el_menu(self):
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(ia, "interpretar_mensaje", return_value=self._datos("otro")), \
             mock.patch.object(services, "_responder_menu") as menu, \
             mock.patch.object(services, "encolar_envio"):
            accion = services._responder_automatico(
                conversacion=self.conv, texto="quiero 2 desayunos"
            )
        self.assertEqual(accion, "traspaso")
        menu.assert_not_called()


# =========================================================================== #
#  Aviso «va en camino» y respuesta a «¿se demora?»
# =========================================================================== #
class DetectarEstadoPedidoTests(SimpleTestCase):
    def test_preguntas_por_el_pedido(self):
        for t in ["¿se demora mucho?", "cuánto falta", "y mi pedido?", "ya viene?", "no ha llegado"]:
            self.assertEqual(intenciones.detectar_intencion(t), intenciones.ESTADO_PEDIDO, t)

    def test_pedir_el_menu_sigue_siendo_menu(self):
        self.assertEqual(intenciones.detectar_intencion("qué hay de almuerzo"), intenciones.MENU)


class TextosEstadoPedidoTests(SimpleTestCase):
    def test_en_preparacion(self):
        for estado in ("recibido", "en_preparacion"):
            txt = respuestas.texto_estado_pedido(SimpleNamespace(pk=7, estado=estado))
            self.assertIn("en preparación", txt)
            self.assertNotIn("#", txt)

    def _en_preparacion_hace(self, minutos):
        ahora = datetime(2026, 10, 19, 12, 0)
        pedido = SimpleNamespace(pk=7, estado="en_preparacion", fecha=ahora - timedelta(minutes=minutos))
        return respuestas.texto_estado_pedido(pedido, ahora=ahora)

    def test_cuenta_el_tiempo_restante_desde_el_pedido(self):
        self.assertIn("25 minutos", self._en_preparacion_hace(0))
        self.assertIn("15 minutos", self._en_preparacion_hace(10))

    def test_ya_casi_y_demorado(self):
        self.assertIn("Ya casi sale", self._en_preparacion_hace(22))
        self.assertIn("Ya casi sale", self._en_preparacion_hace(33))
        demorado = self._en_preparacion_hace(40)
        self.assertIn("más de lo normal", demorado)
        self.assertIn("asesor", demorado)

    def test_sin_fecha_da_el_tiempo_habitual(self):
        txt = respuestas.texto_estado_pedido(SimpleNamespace(pk=7, estado="recibido"))
        self.assertIn("25 minutos", txt)

    def test_listo_va_en_camino(self):
        self.assertIn("en camino", respuestas.texto_estado_pedido(SimpleNamespace(pk=7, estado="listo")))

    def test_entregado_ofrece_asesor(self):
        self.assertIn("asesor", respuestas.texto_estado_pedido(SimpleNamespace(pk=7, estado="entregado")))


class EstadoPedidoFlowTests(TestCase):
    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001114444", cliente_id=55)

    def _preguntar(self, texto, pedido):
        with mock.patch.object(services, "pedido_del_dia", return_value=pedido), \
             mock.patch.object(ia, "interpretar_mensaje") as interpretar, \
             mock.patch.object(services, "encolar_envio") as enc:
            accion = services._responder_automatico(conversacion=self.conv, texto=texto)
        return accion, enc, interpretar

    def test_se_demora_responde_en_preparacion_sin_ia(self):
        accion, enc, interpretar = self._preguntar("¿se demora?", SimpleNamespace(pk=12, estado="en_preparacion"))
        self.assertEqual(accion, "respuesta")
        self.assertIn("en preparación", enc.call_args.kwargs["texto"])
        interpretar.assert_not_called()

    def test_sin_pedido_del_dia(self):
        _, enc, _ = self._preguntar("y mi pedido?", None)
        self.assertIn("No veo un pedido", enc.call_args.kwargs["texto"])

    def test_sin_pedido_pregunta_cuanto_se_demoran(self):
        for texto in ("¿cuánto se demoran?", "cuanto tiempo tarda el domicilio", "en cuánto llega?"):
            accion, enc, interpretar = self._preguntar(texto, None)
            self.assertEqual(accion, "respuesta", texto)
            self.assertIn("25 minutos", enc.call_args.kwargs["texto"], texto)
            interpretar.assert_not_called()

    def test_pedido_nuevo_que_pregunta_demora_va_a_la_ia(self):
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(services, "_responder_con_ia", return_value="respuesta") as con_ia:
            self._preguntar("quiero 2 perros, se demora?", None)
        con_ia.assert_called_once()


class DetectarCancelacionPedidoTests(SimpleTestCase):
    def test_pide_cancelar(self):
        for texto in ("quiero cancelar mi pedido", "cancelen el pedido porfa", "ya no lo quiero",
                      "me anulan el pedido?", "no me lo manden"):
            self.assertTrue(intenciones.pide_cancelar_pedido(texto), texto)
        for texto in ("hola", "2 menú 1", "¿se demora?"):
            self.assertFalse(intenciones.pide_cancelar_pedido(texto), texto)

    def test_respuesta_a_la_confirmacion(self):
        for texto in ("sí", "si, cancélalo", "dale", "cancelalo"):
            self.assertEqual(intenciones.respuesta_cancelacion(texto), "si", texto)
        for texto in ("no", "no, no lo canceles", "mejor déjalo", "que siga"):
            self.assertEqual(intenciones.respuesta_cancelacion(texto), "no", texto)
        self.assertEqual(intenciones.respuesta_cancelacion("mmm"), "")


class CancelarPedidoFlowTests(TestCase):
    """El cliente cancela por chat un pedido ya confirmado: el bot confirma,
    lo cancela con el servicio de pedidos, le avisa y notifica al personal."""

    def setUp(self):
        parche_etiqueta = mock.patch.object(
            Conversacion, "etiqueta", new_callable=mock.PropertyMock, return_value=""
        )
        parche_etiqueta.start()
        self.addCleanup(parche_etiqueta.stop)
        self.conv = Conversacion.objects.create(numero="573001115555", cliente_id=55)

    def _pedido(self, estado="recibido"):
        return SimpleNamespace(pk=67, estado=estado, total=Decimal("28000"), cliente="Torre 1 apto 107")

    def _decir(self, texto, pedido, **parches):
        with mock.patch.object(services, "pedido_del_dia", return_value=pedido), \
             mock.patch.object(services, "encolar_envio") as enc:
            accion = services._responder_automatico(conversacion=self.conv, texto=texto)
        self.conv.refresh_from_db()
        return accion, enc

    def _confirmar(self, texto, pedido, *, cancelar=None):
        cancelar = cancelar or mock.Mock(side_effect=lambda p: SimpleNamespace(**{**vars(p), "estado": "cancelado"}))
        with mock.patch.object(services, "pedido_del_dia", return_value=pedido), \
             mock.patch.object(services, "cancelar_pedido", cancelar), \
             mock.patch.object(services, "monto_pagado_pedido", return_value=Decimal("28000")), \
             mock.patch.object(services, "notificar_pedido_cancelado_por_cliente") as notificar, \
             mock.patch.object(services, "encolar_envio") as enc, \
             self.captureOnCommitCallbacks(execute=True):
            accion = services._procesar_confirmacion_cancelacion(conversacion=self.conv, texto=texto)
        self.conv.refresh_from_db()
        return accion, enc, cancelar, notificar

    def test_pedir_cancelar_pide_confirmacion(self):
        accion, enc = self._decir("quiero cancelar mi pedido", self._pedido())
        self.assertEqual(accion, "respuesta")
        self.assertEqual(self.conv.estado, Conversacion.Estado.CONFIRMANDO_CANCELACION)
        texto = enc.call_args.kwargs["texto"]
        self.assertNotIn("#", texto)
        self.assertIn("$28.000", texto)
        self.assertIn("*sí*", texto)

    def test_en_preparacion_avisa_que_ya_se_esta_preparando(self):
        _, enc = self._decir("cancelen el pedido", self._pedido("en_preparacion"))
        self.assertIn("Ya lo estamos preparando", enc.call_args.kwargs["texto"])

    def test_sin_pedido_de_hoy(self):
        accion, enc = self._decir("cancelar pedido", None)
        self.assertEqual(self.conv.estado, Conversacion.Estado.BOT_ACTIVO)
        self.assertIn("No encuentro un pedido", enc.call_args.kwargs["texto"])

    def test_entregado_no_se_cancela_y_pasa_a_una_persona(self):
        accion, enc = self._decir("cancelar mi pedido", self._pedido("entregado"))
        self.assertEqual(accion, "traspaso")
        self.assertEqual(self.conv.estado, Conversacion.Estado.ESPERA_HUMANO)
        enc.assert_called_once()  # solo el aviso, sin el «Un momento» repetido
        self.assertIn("ya fue entregado", enc.call_args.kwargs["texto"])

    def test_si_cancela_avisa_al_cliente_y_al_personal(self):
        self.conv.estado = Conversacion.Estado.CONFIRMANDO_CANCELACION
        self.conv.save()
        accion, enc, cancelar, notificar = self._confirmar("sí, cancélalo", self._pedido())
        self.assertEqual(accion, "respuesta")
        cancelar.assert_called_once()
        notificar.assert_called_once()
        self.assertTrue(notificar.call_args.kwargs["tenia_pagos"])
        self.assertEqual(self.conv.estado, Conversacion.Estado.BOT_ACTIVO)
        self.assertIn("quedó cancelado", enc.call_args.kwargs["texto"])

    def test_no_lo_mantiene(self):
        self.conv.estado = Conversacion.Estado.CONFIRMANDO_CANCELACION
        self.conv.save()
        accion, enc, cancelar, notificar = self._confirmar("no, mejor no", self._pedido())
        cancelar.assert_not_called()
        notificar.assert_not_called()
        self.assertEqual(self.conv.estado, Conversacion.Estado.BOT_ACTIVO)
        self.assertIn("sigue en curso", enc.call_args.kwargs["texto"])

    def test_otra_cosa_se_atiende_normal(self):
        self.conv.estado = Conversacion.Estado.CONFIRMANDO_CANCELACION
        self.conv.save()
        with mock.patch.object(services, "pedido_del_dia", return_value=self._pedido()), \
             mock.patch.object(services, "cancelar_pedido") as cancelar, \
             mock.patch.object(services, "_responder_automatico", return_value="respuesta") as normal:
            services._procesar_confirmacion_cancelacion(conversacion=self.conv, texto="¿qué hay de menú?")
        cancelar.assert_not_called()
        normal.assert_called_once()
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.BOT_ACTIVO)

    def test_si_no_se_puede_cancelar_pasa_a_una_persona(self):
        self.conv.estado = Conversacion.Estado.CONFIRMANDO_CANCELACION
        self.conv.save()
        falla = mock.Mock(side_effect=ValidationError("Un pedido entregado no se cancela directamente."))
        accion, _, _, notificar = self._confirmar("si", self._pedido(), cancelar=falla)
        self.assertEqual(accion, "traspaso")
        notificar.assert_not_called()
        self.assertEqual(self.conv.estado, Conversacion.Estado.ESPERA_HUMANO)

    def test_procesar_evento_enruta_la_confirmacion(self):
        from .models import EventoWhatsApp

        self.conv.estado = Conversacion.Estado.CONFIRMANDO_CANCELACION
        self.conv.save()
        evento = EventoWhatsApp.objects.create(
            wamid="wamid.CANC1", numero=self.conv.numero,
            tipo_mensaje=EventoWhatsApp.TipoMensaje.TEXT, texto="si",
        )
        with mock.patch.object(services, "_procesar_confirmacion_cancelacion", return_value="respuesta") as conf, \
             mock.patch.object(services, "emparejar_cliente", return_value=None), \
             mock.patch.object(services, "encolar_envio"):
            services.procesar_evento(evento=evento)
        conf.assert_called_once()

    def test_la_ia_tambien_puede_pedir_cancelar(self):
        datos = {"intencion": "cancelar_pedido", "items": [], "fuera_de_horario": [], "apartamento": "",
                 "pago_metodo": "", "pago_valor": -1, "pago_referencia": "", "_meta": {"modelo": "x"}}
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(ia, "interpretar_mensaje", return_value=datos), \
             mock.patch.object(services, "catalogo_vigente", return_value=[]), \
             mock.patch.object(services, "opciones_otro_horario", return_value=[]), \
             mock.patch.object(services, "pedido_del_dia", return_value=self._pedido()), \
             mock.patch.object(services, "encolar_envio"):
            services._responder_automatico(conversacion=self.conv, texto="mejor no me manden nada")
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.CONFIRMANDO_CANCELACION)


@override_settings(WHATSAPP_WAHA=CONF_ENVIO)
class AvisoEnCaminoTests(TestCase):
    def _pedido(self, origen="whatsapp"):
        return SimpleNamespace(pk=33, cliente_id=55, origen=origen, observaciones="")

    def test_avisa_por_la_conversacion_del_cliente(self):
        Conversacion.objects.create(numero="573001115555", cliente_id=55)
        with mock.patch.object(services, "encolar_envio") as enc:
            self.assertTrue(services.avisar_pedido_en_camino(pedido=self._pedido()))
        self.assertEqual(enc.call_args.kwargs["numero"], "573001115555")
        self.assertNotIn("#", enc.call_args.kwargs["texto"])
        self.assertIn("en camino", enc.call_args.kwargs["texto"])

    def test_pedido_presencial_no_avisa(self):
        Conversacion.objects.create(numero="573001115556", cliente_id=55)
        with mock.patch.object(services, "encolar_envio") as enc:
            self.assertFalse(services.avisar_pedido_en_camino(pedido=self._pedido("presencial")))
        enc.assert_not_called()

    def test_cliente_sin_conversacion_no_avisa(self):
        with mock.patch.object(services, "encolar_envio") as enc:
            self.assertFalse(services.avisar_pedido_en_camino(pedido=self._pedido()))
        enc.assert_not_called()

    @override_settings(WHATSAPP_WAHA={**CONF_ENVIO, "ENABLED": False})
    def test_bot_apagado_no_avisa(self):
        Conversacion.objects.create(numero="573001115557", cliente_id=55)
        with mock.patch.object(services, "encolar_envio") as enc:
            self.assertFalse(services.avisar_pedido_en_camino(pedido=self._pedido()))
        enc.assert_not_called()

    def test_un_fallo_no_se_propaga(self):
        Conversacion.objects.create(numero="573001115558", cliente_id=55)
        with mock.patch.object(services, "encolar_envio", side_effect=RuntimeError("boom")):
            self.assertFalse(services.avisar_pedido_en_camino(pedido=self._pedido()))


class PedidoDelDiaTests(SimpleTestCase):
    """Ejecuta la consulta de verdad (solo se simula el manager): con
    USE_TZ=False no puede usar `timezone.localdate()`."""

    def test_filtra_por_la_fecha_local_de_hoy(self):
        with mock.patch.object(services.Pedido, "objects") as objetos:
            services.pedido_del_dia(cliente_id=55)
        objetos.filter.assert_called_once_with(cliente_id=55, fecha__date=date.today())

    def test_sin_cliente_no_consulta(self):
        with mock.patch.object(services.Pedido, "objects") as objetos:
            self.assertIsNone(services.pedido_del_dia(cliente_id=None))
        objetos.filter.assert_not_called()


# =========================================================================== #
#  Horarios por categoría: «¿hay hamburguesas?» fuera de su franja
# =========================================================================== #
class ProximaAperturaTests(SimpleTestCase):
    LUNES_12 = datetime(2026, 9, 7, 12, 0)  # 2026-09-07 es lunes

    def _rapidas(self, dias="0123456"):
        return _franja(dias=dias, ini=(17, 0), fin=(22, 0), nombre="Comidas rápidas")

    def test_abierta_ahora_devuelve_el_mismo_momento(self):
        self.assertEqual(menu.proxima_apertura(_franja(), self.LUNES_12), self.LUNES_12)

    def test_abre_mas_tarde_hoy(self):
        self.assertEqual(
            menu.proxima_apertura(self._rapidas(), self.LUNES_12), datetime(2026, 9, 7, 17, 0)
        )

    def test_ya_cerro_hoy_abre_manana(self):
        self.assertEqual(
            menu.proxima_apertura(self._rapidas(), datetime(2026, 9, 7, 23, 0)),
            datetime(2026, 9, 8, 17, 0),
        )

    def test_salta_los_dias_sin_servicio(self):
        # Solo viernes (4): desde el lunes, el próximo es el viernes 11.
        self.assertEqual(
            menu.proxima_apertura(self._rapidas(dias="4"), self.LUNES_12),
            datetime(2026, 9, 11, 17, 0),
        )

    def test_ajuste_cierra_hoy(self):
        ajustes = {date(2026, 9, 7): False}
        self.assertEqual(
            menu.proxima_apertura(self._rapidas(), self.LUNES_12, ajustes),
            datetime(2026, 9, 8, 17, 0),
        )

    def test_sin_dias_no_hay_proxima(self):
        self.assertIsNone(menu.proxima_apertura(self._rapidas(dias=""), self.LUNES_12))


class TextoFueraDeHorarioTests(SimpleTestCase):
    LUNES_12 = datetime(2026, 9, 7, 12, 0)

    def _aviso(self, proxima, agotado=False):
        franja = _franja(ini=(17, 0), fin=(22, 0), nombre="Comidas rápidas")
        return {"nombres": ["Hamburguesa"], "franja": franja, "agotado": agotado, "proxima": proxima}

    def test_hoy_mas_tarde(self):
        texto = respuestas.texto_fuera_de_horario(
            [self._aviso(datetime(2026, 9, 7, 17, 0))], self.LUNES_12
        )
        self.assertIn("*Comidas rápidas*", texto)
        self.assertIn("5 pm–10 pm", texto)
        self.assertIn("Hoy sí hay", texto)

    def test_manana(self):
        texto = respuestas.texto_fuera_de_horario(
            [self._aviso(datetime(2026, 9, 8, 17, 0))], self.LUNES_12
        )
        self.assertIn("vuelve mañana desde las *5 pm*", texto)

    def test_otro_dia_de_la_semana(self):
        texto = respuestas.texto_fuera_de_horario(
            [self._aviso(datetime(2026, 9, 11, 17, 0))], self.LUNES_12
        )
        self.assertIn("vuelve el viernes", texto)

    def test_agotado(self):
        texto = respuestas.texto_fuera_de_horario(
            [self._aviso(None, agotado=True)], self.LUNES_12
        )
        self.assertIn("se nos agotó por hoy", texto)


class OpcionesOtroHorarioTests(TestCase):
    LUNES_12 = datetime(2026, 9, 7, 12, 0)

    def setUp(self):
        self.almuerzo = Franja.objects.create(
            nombre="Almuerzo prueba", clave="almuerzo-prueba",
            hora_inicio=time(11, 0), hora_fin=time(15, 0),
        )
        self.rapidas = Franja.objects.create(
            nombre="Rápidas prueba", clave="rapidas-prueba", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(17, 0), hora_fin=time(22, 0), orden=1,
        )
        ItemMenu.objects.create(franja=self.almuerzo, nombre="Menú 1", producto_id=21)
        ItemMenu.objects.create(franja=self.rapidas, nombre="Hamburguesa", producto_id=31)
        ItemMenu.objects.create(franja=self.rapidas, nombre="Perro", producto_id=33)
        parche = mock.patch("apps.productos.models.Producto.objects")
        self.productos = parche.start()
        self.addCleanup(parche.stop)
        self.productos.filter.return_value = [SimpleNamespace(pk=31)]  # el perro está agotado

    def _opciones(self):
        catalogo = [{"nombre": "Menú 1", "precio": 14000, "producto_id": 21, "lleva_salsas": False}]
        return services.opciones_otro_horario(momento=self.LUNES_12, catalogo=catalogo)

    def test_lista_lo_de_otras_franjas_y_no_lo_vigente(self):
        nombres = [o["nombre"] for o in self._opciones()]
        self.assertIn("Hamburguesa", nombres)
        self.assertIn("Rápidas prueba", nombres)
        self.assertNotIn("Menú 1", nombres)
        self.assertNotIn("Almuerzo prueba", nombres)  # es la franja vigente

    def test_marca_agotado_el_producto_no_disponible(self):
        por_nombre = {o["nombre"]: o for o in self._opciones()}
        self.assertFalse(por_nombre["Hamburguesa"]["agotado"])
        self.assertTrue(por_nombre["Perro"]["agotado"])

    def test_aviso_dice_el_horario_y_que_hoy_si_hay(self):
        texto = services.aviso_fuera_de_horario(
            nombres=["Hamburguesa"], opciones=self._opciones(), momento=self.LUNES_12
        )
        self.assertIn("*Hamburguesa* lo vendemos en *Rápidas prueba*", texto)
        self.assertIn("Hoy sí hay: te esperamos desde las *5 pm*", texto)

    def test_aviso_respeta_el_cierre_de_hoy(self):
        services.ajustar_franja_dia(fecha=self.LUNES_12.date(), franja=self.rapidas, modo="cerrar")
        texto = services.aviso_fuera_de_horario(
            nombres=["Hamburguesa"], opciones=self._opciones(), momento=self.LUNES_12
        )
        self.assertIn("vuelve mañana", texto)

    def test_aviso_ignora_nombres_inventados(self):
        self.assertEqual(
            services.aviso_fuera_de_horario(
                nombres=["Pizza"], opciones=self._opciones(), momento=self.LUNES_12
            ),
            "",
        )


class PedidoFueraDeHorarioFlowTests(TestCase):
    AVISO = "🕒 *Hamburguesa* lo vendemos en *Comidas rápidas*."

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001112244", cliente_id=999)
        candidatos = [{"nombre": "Menú 1", "precio": Decimal("14000"), "producto_id": 21}]
        for nombre, valor in (("catalogo_vigente", candidatos), ("metodos_pago_bot", METODOS)):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)

    def _datos(self, items):
        return {
            "intencion": "pedido", "items": items, "fuera_de_horario": ["Hamburguesa"],
            "apartamento": "", "pago_metodo": "", "pago_valor": -1, "pago_referencia": "",
        }

    def test_solo_pide_algo_de_otro_horario_responde_el_horario(self):
        with mock.patch.object(services, "encolar_envio") as enc:
            accion = services._procesar_intencion_pedido(
                conversacion=self.conv, datos=self._datos([]), borrador=None,
                aviso_horario=self.AVISO,
            )
        self.assertEqual(accion, "respuesta")
        self.assertEqual(enc.call_args.kwargs["texto"], self.AVISO)
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.contador_baja_confianza, 0)

    def test_mezcla_sigue_el_pedido_y_avisa_el_horario(self):
        items = [{"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": ""}]
        with mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_intencion_pedido(
                conversacion=self.conv, datos=self._datos(items), borrador=None,
                aviso_horario=self.AVISO,
            )
        texto = enc.call_args.kwargs["texto"]
        self.assertTrue(texto.startswith(self.AVISO))
        self.assertIn("¿Cómo pagas?", texto)
        self.assertEqual(len(services.obtener_borrador_abierto(self.conv).items), 1)

    def test_pregunta_por_horario_via_ia_responde_aviso(self):
        datos = {**self._datos([]), "intencion": "otro"}
        with mock.patch.object(services, "opciones_otro_horario", return_value=[]), \
             mock.patch.object(services, "aviso_fuera_de_horario", return_value=self.AVISO), \
             mock.patch.object(ia, "interpretar_mensaje", return_value=datos) as interpretar, \
             mock.patch.object(services, "encolar_envio") as enc:
            accion = services._responder_con_ia(
                conversacion=self.conv, texto="¿a qué hora hay hamburguesas?"
            )
        self.assertEqual(accion, "respuesta")
        self.assertEqual(enc.call_args.kwargs["texto"], self.AVISO)
        self.assertIn("otros_horarios", interpretar.call_args.kwargs)


# =========================================================================== #
#  Helados: franjas complementarias (todo el día) y sabores
# =========================================================================== #
class DetectarSaboresTests(SimpleTestCase):
    SABORES = ["Fresa", "Mora", "Chocolate blanco"]

    def _reparto(self, texto, cantidad):
        return intenciones.repartir_sabores(
            intenciones.detectar_sabores(texto, self.SABORES), cantidad
        )

    def test_un_sabor_sin_numero_cubre_todos(self):
        self.assertEqual(self._reparto("de fresa", 2), [("Fresa", 2)])

    def test_uno_de_cada_uno(self):
        self.assertEqual(
            self._reparto("uno de mora y otro de fresa", 2), [("Mora", 1), ("Fresa", 1)]
        )

    def test_cantidades_que_suman_bien(self):
        self.assertEqual(
            self._reparto("2 de fresa y una mora", 3), [("Fresa", 2), ("Mora", 1)]
        )

    def test_cantidades_que_no_cuadran(self):
        self.assertIsNone(self._reparto("2 de fresa y una mora", 2))

    def test_sabor_de_dos_palabras_con_numero_en_letras(self):
        self.assertEqual(self._reparto("dos de chocolate blanco", 2), [("Chocolate blanco", 2)])

    def test_sin_sabores_no_se_entiende(self):
        self.assertIsNone(self._reparto("el que sea", 1))


class FranjaComplementariaMotorTests(SimpleTestCase):
    LUNES_12 = datetime(2026, 9, 7, 12, 30)

    def test_la_complementaria_no_reemplaza_a_la_principal(self):
        helados = _franja(ini=(8, 0), fin=(22, 0), nombre="Helados")
        helados.complementaria = True
        almuerzo = _franja(nombre="Almuerzo", orden=5)
        self.assertEqual(franja_para(self.LUNES_12, [helados, almuerzo]).nombre, "Almuerzo")
        self.assertEqual(
            [f.nombre for f in menu.complementarias_para(self.LUNES_12, [helados, almuerzo])],
            ["Helados"],
        )

    def test_sola_no_es_franja_principal(self):
        helados = _franja(ini=(8, 0), fin=(22, 0), nombre="Helados")
        helados.complementaria = True
        self.assertIsNone(franja_para(self.LUNES_12, [helados]))


class CatalogoConHeladosTests(TestCase):
    LUNES_18 = datetime(2026, 9, 7, 18, 0)

    def setUp(self):
        self.rapidas = Franja.objects.create(
            nombre="Rápidas prueba", clave="rapidas-prueba", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(17, 0), hora_fin=time(22, 0),
        )
        self.helados = Franja.objects.create(
            nombre="Helados prueba", clave="helados-prueba", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(8, 0), hora_fin=time(22, 0), complementaria=True,
        )
        ItemMenu.objects.create(franja=self.rapidas, nombre="Hamburguesa", producto_id=31)
        ItemMenu.objects.create(franja=self.helados, nombre="Helado", producto_id=40, lleva_sabores=True)
        services.crear_sabor(franja=self.helados, nombre="Fresa")
        mora = services.crear_sabor(franja=self.helados, nombre="Mora")
        services.editar_sabor(sabor=mora, disponible=False)
        parche = mock.patch("apps.productos.models.Producto.objects")
        productos = parche.start()
        self.addCleanup(parche.stop)
        productos.filter.return_value = [
            SimpleNamespace(pk=31, precio=Decimal("15000"), descripcion=""),
            SimpleNamespace(pk=40, precio=Decimal("3000"), descripcion=""),
        ]

    def test_suma_los_helados_a_la_franja_vigente_con_sabores_disponibles(self):
        catalogo = {c["nombre"]: c for c in services.catalogo_vigente(momento=self.LUNES_18)}
        self.assertIn("Hamburguesa", catalogo)
        self.assertTrue(catalogo["Helado"]["lleva_sabores"])
        self.assertEqual(catalogo["Helado"]["sabores"], ["Fresa"])
        self.assertEqual(catalogo["Helado"]["franja_id"], self.helados.pk)

    def test_a_media_tarde_solo_hay_helados(self):
        catalogo = services.catalogo_vigente(momento=datetime(2026, 9, 7, 15, 0))
        self.assertEqual([c["nombre"] for c in catalogo], ["Helado"])

    def test_sin_sabores_disponibles_no_se_vende_el_helado(self):
        self.helados.sabores.update(disponible=False)
        catalogo = services.catalogo_vigente(momento=self.LUNES_18)
        self.assertNotIn("Helado", [c["nombre"] for c in catalogo])

    def test_no_se_avisa_fuera_de_horario_lo_que_esta_abierto(self):
        opciones = services.opciones_otro_horario(momento=self.LUNES_18)
        self.assertNotIn("Helados prueba", [o["nombre"] for o in opciones])

    def test_sabor_repetido_lanza_error(self):
        with self.assertRaises(ValidationError):
            services.crear_sabor(franja=self.helados, nombre="fresa")


class PreguntaPorHeladosTests(TestCase):
    """«¿qué helados tienes?» / «menú de helados» responde la franja de helados
    (antes caía en «no estoy seguro de haberte entendido»)."""

    def setUp(self):
        self.helados = Franja.objects.create(
            nombre="Helados", clave="helados-p", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(8, 0), hora_fin=time(22, 0), complementaria=True,
        )
        self.conv = Conversacion.objects.create(numero="573001110000")

    def test_reconoce_la_franja_por_su_nombre_en_singular_o_plural(self):
        for texto in ("que helados tienes", "menú de helados", "tienen helado?", "HELADOS"):
            self.assertEqual(services.franja_complementaria_mencionada(texto), self.helados, texto)
        self.assertIsNone(services.franja_complementaria_mencionada("que almuerzos hay"))

    def test_franja_no_complementaria_no_cuenta(self):
        self.helados.complementaria = False
        self.helados.save()
        self.assertIsNone(services.franja_complementaria_mencionada("que helados tienes"))

    def _responder(self, texto, *, abierta):
        vigentes = [self.helados] if abierta else []
        with mock.patch.object(services, "complementarias_vigentes", return_value=vigentes), \
             mock.patch.object(services, "proxima_apertura", return_value=None), \
             mock.patch.object(services, "_enviar_contenido_complementaria") as contenido, \
             mock.patch.object(services, "encolar_envio") as enc, \
             mock.patch.object(services.ia, "ia_habilitada", return_value=False):
            accion = services._responder_automatico(conversacion=self.conv, texto=texto)
        return accion, contenido, enc

    def test_abierta_muestra_productos_y_sabores(self):
        accion, contenido, enc = self._responder("que helados tienes", abierta=True)
        self.assertEqual(accion, "respuesta")
        contenido.assert_called_once()
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.contador_baja_confianza, 0)

    def test_cerrada_responde_su_horario(self):
        accion, contenido, enc = self._responder("menu de helados", abierta=False)
        self.assertEqual(accion, "respuesta")
        contenido.assert_not_called()
        self.assertIn("Helados", enc.call_args.kwargs["texto"])
        self.assertIn("8 am", enc.call_args.kwargs["texto"])

    def test_con_cantidad_e_ia_encendida_es_un_pedido(self):
        with mock.patch.object(services.ia, "ia_habilitada", return_value=True), \
             mock.patch.object(services, "obtener_borrador_abierto", return_value=None), \
             mock.patch.object(services, "_responder_con_ia", return_value="respuesta") as con_ia, \
             mock.patch.object(services, "_responder_franja_complementaria") as franja:
            services._responder_automatico(conversacion=self.conv, texto="quiero 2 helados de fresa")
        con_ia.assert_called_once()
        franja.assert_not_called()


class SaboresFlowTests(TestCase):
    def setUp(self):
        self.helados = Franja.objects.create(
            nombre="Helados prueba", clave="helados-prueba", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(8, 0), hora_fin=time(22, 0), complementaria=True,
        )
        # El producto que se pide por sabor: sin él, los sabores no cuentan.
        ItemMenu.objects.create(franja=self.helados, nombre="Helado", producto_id=40, lleva_sabores=True)
        for nombre in ("Fresa", "Vainilla", "Mora"):
            services.crear_sabor(franja=self.helados, nombre=nombre)
        services.editar_sabor(sabor=self.helados.sabores.get(nombre="Mora"), disponible=False)
        self.conv = Conversacion.objects.create(numero="573001112255", cliente_id=999)
        candidatos = [{
            "nombre": "Helado", "precio": Decimal("3000"), "producto_id": 40,
            "lleva_salsas": False, "lleva_sabores": True, "franja_id": self.helados.pk,
            "sabores": ["Fresa", "Vainilla"],
        }]
        for nombre, valor in (("catalogo_vigente", candidatos), ("metodos_pago_bot", METODOS)):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)

    def _pedir(self, cantidad=2, observaciones=""):
        datos = {
            "intencion": "pedido",
            "items": [{"nombre_catalogo": "Helado", "cantidad": cantidad, "observaciones": observaciones}],
            "fuera_de_horario": [], "apartamento": "", "pago_metodo": "",
            "pago_valor": -1, "pago_referencia": "",
        }
        with mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_intencion_pedido(conversacion=self.conv, datos=datos, borrador=None)
        self.conv.refresh_from_db()
        return enc.call_args.kwargs["texto"]

    def _responder(self, texto):
        with mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_respuesta_sabores(conversacion=self.conv, texto=texto)
        self.conv.refresh_from_db()
        return enc.call_args.kwargs["texto"]

    def test_pide_un_sabor_por_helado_con_los_disponibles(self):
        texto = self._pedir()
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_SABORES)
        self.assertIn("2 Helado", texto)
        self.assertIn("Fresa, Vainilla", texto)
        self.assertNotIn("Mora", texto)

    def test_respuesta_valida_anota_los_sabores_y_sigue(self):
        self._pedir()
        texto = self._responder("uno de fresa y otro de vainilla")
        self.assertIn("¿Cómo pagas?", texto)
        item = services.obtener_borrador_abierto(self.conv).items[0]
        self.assertTrue(item["sabores_ok"])
        self.assertIn("Sabores: 1 Fresa, 1 Vainilla", item["observaciones"])

    def test_sabor_agotado_avisa_y_vuelve_a_preguntar(self):
        self._pedir()
        texto = self._responder("de mora")
        self.assertIn("se nos agotó: Mora", texto)
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_SABORES)

    def test_si_ya_dijo_el_sabor_no_se_pregunta(self):
        texto = self._pedir(observaciones="de fresa")
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_METODO_PAGO)
        self.assertIn("¿Cómo pagas?", texto)

    def test_si_se_agotan_todos_se_quita_el_helado(self):
        self._pedir()
        self.helados.sabores.update(disponible=False)
        texto = self._responder("de fresa")
        self.assertIn("Se nos acabaron los sabores", texto)
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))
        self.assertEqual(self.conv.estado, Conversacion.Estado.BOT_ACTIVO)


class ResponderMenuConHeladosTests(SimpleTestCase):
    def _responder(self, principal):
        conv = _ConvFake()
        helados = SimpleNamespace(nombre="Helados", hora_fin=time(22, 0), mensaje_imagen="")
        with mock.patch.object(services, "contenido_vigente", return_value=(principal, None)), \
             mock.patch.object(services, "complementarias_vigentes", return_value=[helados]), \
             mock.patch.object(services, "_catalogo_franja_productos",
                               return_value=[{"nombre": "Helado"}]), \
             mock.patch.object(services, "sabores_disponibles", return_value=["Fresa"]), \
             mock.patch("apps.whatsapp_bot.menu.url_imagen_franja", return_value=""), \
             mock.patch.object(services, "encolar_envio_imagen"), \
             mock.patch.object(services, "_ya_se_aviso_hoy", return_value=False), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._responder_menu(conversacion=conv)
        return [c.kwargs["texto"] for c in enc.call_args_list]

    @mock.patch.object(services, "productos_agotados", new=lambda **k: set())
    def test_sin_franja_principal_ofrece_los_helados(self):
        textos = self._responder(None)
        self.assertEqual(len(textos), 1)
        self.assertIn("Ahora tenemos *Helados*", textos[0])
        self.assertIn("Sabores de hoy: Fresa", textos[0])

    @mock.patch.object(services, "productos_agotados", new=lambda **k: set())
    def test_con_franja_principal_menciona_los_helados_al_final(self):
        desayunos = SimpleNamespace(nombre="Desayunos", es_menu=False, mensaje_imagen="")
        textos = self._responder(desayunos)
        self.assertIn("También tenemos *Helados*", textos[-1])


class FranjaItemsSaboresViewTests(TestCase):
    def setUp(self):
        from apps.usuarios.models import Usuario

        self.helados = Franja.objects.create(
            nombre="Helados prueba", clave="helados-prueba", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(8, 0), hora_fin=time(22, 0), complementaria=True,
        )
        admin = Usuario.objects.create_user(
            username="admin_sabores", password="x-Clave-123", rol=Usuario.Rol.ADMINISTRADOR
        )
        self.client.force_login(admin)
        self.url = reverse("whatsapp:franja_items", args=[self.helados.pk])

    # Solo POST: el GET pinta base.html, que consulta tablas de negocio que la
    # base de pruebas no tiene (managed=False).
    def test_crear_agotar_y_quitar_un_sabor_desde_la_pantalla(self):
        self.client.post(self.url, {"accion": "sabor_crear", "nombre_sabor": "Fresa"})
        sabor = self.helados.sabores.get()
        self.assertTrue(sabor.disponible)

        respuesta = self.client.post(self.url, {
            "accion": f"sabor_editar_{sabor.pk}", f"nombre_sabor_{sabor.pk}": "Fresa",
        })  # sin «disponible_<pk>» = casilla desmarcada
        self.assertRedirects(respuesta, self.url, fetch_redirect_response=False)
        sabor.refresh_from_db()
        self.assertFalse(sabor.disponible)

        self.client.post(self.url, {"accion": f"sabor_eliminar_{sabor.pk}"})
        self.assertFalse(self.helados.sabores.exists())


class CuentaPorChatTests(SimpleTestCase):
    """El detalle de la deuda solo se manda al número registrado del cliente."""

    def test_es_telefono_del_cliente(self):
        cliente = SimpleNamespace(telefono="300 111 2233")
        self.assertTrue(services.es_telefono_del_cliente(cliente, "573001112233"))
        self.assertFalse(services.es_telefono_del_cliente(cliente, "573009998877"))
        self.assertFalse(services.es_telefono_del_cliente(cliente, "12345@lid"))
        self.assertFalse(services.es_telefono_del_cliente(SimpleNamespace(telefono=""), "573001112233"))

    def test_numero_ajeno_no_ve_la_deuda(self):
        conv = SimpleNamespace(cliente_id=7, numero="573009998877", cliente_confirmado=False)
        cliente = SimpleNamespace(pk=7, telefono="3001112233", nombre_o_referencia="Apto 502")
        with mock.patch.object(services.Cliente.objects, "filter") as filtro, \
             mock.patch("apps.clientes.services.cuenta_por_dias") as cpd:
            filtro.return_value.first.return_value = cliente
            texto = services.texto_cuenta_por_chat(conv)
        cpd.assert_not_called()
        self.assertEqual(texto, respuestas.texto_cuenta_no_disponible())

    def test_chat_con_arroba_enlazado_por_el_personal_ve_su_cuenta(self):
        cliente = SimpleNamespace(pk=7, telefono="", nombre_o_referencia="Apto 502")
        for confirmado, ve in ((True, True), (False, False)):
            conv = SimpleNamespace(cliente_id=7, numero="12345@lid", cliente_confirmado=confirmado)
            with mock.patch.object(services.Cliente.objects, "filter") as filtro, \
                 mock.patch("apps.clientes.services.cuenta_por_dias") as cpd, \
                 mock.patch("apps.clientes.services.texto_cuenta", return_value="DEBE $45.000"):
                filtro.return_value.first.return_value = cliente
                texto = services.texto_cuenta_por_chat(conv)
            self.assertEqual(cpd.called, ve)
            self.assertEqual(
                texto, "DEBE $45.000" if ve else respuestas.texto_cuenta_no_disponible()
            )

    def test_sin_cliente_no_consulta(self):
        conv = SimpleNamespace(cliente_id=None, numero="573001112233")
        self.assertEqual(services.texto_cuenta_por_chat(conv), respuestas.texto_cuenta_no_disponible())


class EnlazarClienteTests(TestCase):
    """El personal enlaza a mano un chat con @ (sin número) a su cliente."""

    def _cliente(self, pk=7, estado=services.Cliente.Estado.ACTIVO):
        return SimpleNamespace(pk=pk, estado=estado)

    def test_enlaza_conversacion_borrador_abierto_y_mensajes(self):
        conv = Conversacion.objects.create(numero="31873136877805@lid")
        abierto = BorradorPedido.objects.create(conversacion=conv)
        cerrado = BorradorPedido.objects.create(
            conversacion=conv, estado=BorradorPedido.Estado.CONFIRMADO, cliente_id=3
        )
        with mock.patch.object(services.MensajeWhatsApp, "objects") as mensajes:
            services.enlazar_cliente(numero="31873136877805@lid", cliente=self._cliente())
        mensajes.filter.assert_called_once_with(numero_telefono="31873136877805@lid")
        mensajes.filter.return_value.update.assert_called_once_with(cliente_id=7)
        conv.refresh_from_db(); abierto.refresh_from_db(); cerrado.refresh_from_db()
        self.assertEqual(conv.cliente_id, 7)
        self.assertTrue(conv.cliente_confirmado)
        self.assertEqual(abierto.cliente_id, 7)
        self.assertEqual(cerrado.cliente_id, 3)  # un pedido ya confirmado no cambia

    def test_crea_la_conversacion_si_no_existe_y_se_puede_cambiar(self):
        with mock.patch.object(services.MensajeWhatsApp, "objects"):
            services.enlazar_cliente(numero="99@lid", cliente=self._cliente(pk=1))
            services.enlazar_cliente(numero="99@lid", cliente=self._cliente(pk=2))
        self.assertEqual(Conversacion.objects.get(numero="99@lid").cliente_id, 2)

    def test_rechaza_cliente_inactivo_o_numero_vacio(self):
        with self.assertRaises(ValidationError):
            services.enlazar_cliente(
                numero="99@lid", cliente=self._cliente(estado=services.Cliente.Estado.INACTIVO)
            )
        with self.assertRaises(ValidationError):
            services.enlazar_cliente(numero="", cliente=self._cliente())
        self.assertFalse(Conversacion.objects.exists())


class RespondioRecordatorioTests(TestCase):
    """Ventana en la que lo que escribe el cliente se lee como respuesta al
    recordatorio de saldo."""

    def setUp(self):
        from apps.whatsapp_bot.recordatorios import ENCABEZADO

        self.conv = Conversacion.objects.create(numero="573005550581")
        self.encabezado = ENCABEZADO

    def _envio(self, *, horas, texto=None, estado=Envio.Estado.ENVIADO):
        Envio.objects.create(
            numero=self.conv.numero, texto=texto or f"{self.encabezado}\n\nDebes $10.000",
            estado=estado, enviado_en=timezone.now() - timedelta(hours=horas),
        )

    def test_recordatorio_de_hace_un_dia_cuenta(self):
        self._envio(horas=24)
        self.assertTrue(services.respondio_recordatorio(self.conv))

    def test_recordatorio_viejo_no_cuenta(self):
        self._envio(horas=services.HORAS_CONTEXTO_RECORDATORIO + 1)
        self.assertFalse(services.respondio_recordatorio(self.conv))

    def test_otro_mensaje_del_bot_o_no_enviado_no_cuenta(self):
        self._envio(horas=1, texto="¡Hola! Bienvenido")
        self._envio(horas=1, estado=Envio.Estado.PENDIENTE)
        self.assertFalse(services.respondio_recordatorio(self.conv))


MENSAJE_MENU_2 = (
    "Me regalas el Menu No. 2 asi:\n"
    "1 almuerzo con sopa, la bandeja sin arveja cambiarla por un huevo\n"
    "1 almuerzo con fruta y la bandeja como viene sin ensalada"
)


class PedidoEnUnSoloMensajeTests(TestCase):
    """Pedidos completos en un mensaje (o en una nota de voz transcrita): no
    se les responde el menú ni «gracias»; si la IA no los arma, una persona."""

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001119999")
        for nombre, valor in (
            ("catalogo_vigente", [{"nombre": "Menú 2", "precio": Decimal("14000"), "producto_id": 22}]),
            ("opciones_otro_horario", []),
            ("respondio_recordatorio", False),
            ("complementarias_vigentes", []),
            ("franja_complementaria_mencionada", None),
            ("franja_de_imagen_mencionada", None),
            ("metodos_pago_bot", METODOS),
        ):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)
        parche = mock.patch.object(ia, "ia_habilitada", return_value=True)
        parche.start()
        self.addCleanup(parche.stop)

    def _ia(self, intencion="otro", items=()):
        return {
            "intencion": intencion, "items": list(items), "fuera_de_horario": [],
            "no_disponibles": [], "entrega_tipo": "", "entrega_hora": "", "apartamento": "",
            "pago_metodo": "", "pago_valor": -1, "pago_referencia": "", "_meta": {},
        }

    def test_el_pedido_de_la_captura_va_a_la_ia_y_no_al_menu(self):
        self.assertTrue(intenciones.parece_pedido_claro(MENSAJE_MENU_2))
        self.assertEqual(intenciones.detectar_intencion(MENSAJE_MENU_2), intenciones.MENU)
        datos = self._ia("pedido", [
            {"nombre_catalogo": "Menú 2", "cantidad": 1,
             "observaciones": "con sopa; bandeja sin arveja, cambiarla por un huevo"},
            {"nombre_catalogo": "Menú 2", "cantidad": 1,
             "observaciones": "con fruta; bandeja como viene, sin ensalada"},
        ])
        with mock.patch.object(ia, "interpretar_mensaje", return_value=datos), \
             mock.patch.object(services, "_responder_menu") as menu, \
             mock.patch.object(services, "encolar_envio"):
            services._responder_automatico(conversacion=self.conv, texto=MENSAJE_MENU_2)
        menu.assert_not_called()
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(borrador.items[0]["cantidad"], 2)
        self.assertIn("sin ensalada", borrador.items[0]["observaciones"])

    def test_pedido_claro_que_la_ia_no_arma_lo_toma_una_persona(self):
        with mock.patch.object(ia, "interpretar_mensaje", return_value=self._ia("otro")), \
             mock.patch.object(services, "_responder_menu") as menu, \
             mock.patch.object(services, "traspasar_a_humano") as tr, \
             mock.patch.object(services, "encolar_envio"):
            accion = services._responder_automatico(conversacion=self.conv, texto=MENSAJE_MENU_2)
        self.assertEqual(accion, "traspaso")
        menu.assert_not_called()
        self.assertIn("no pudo armar este pedido", tr.call_args.kwargs["motivo"])

    def test_si_la_ia_falla_con_un_pedido_claro_tambien_lo_toma_una_persona(self):
        with mock.patch.object(ia, "interpretar_mensaje", side_effect=ia.IAError("sin red")), \
             mock.patch.object(services, "traspasar_a_humano") as tr, \
             mock.patch.object(services, "encolar_envio"):
            accion = services._responder_automatico(conversacion=self.conv, texto=MENSAJE_MENU_2)
        self.assertEqual(accion, "traspaso")
        tr.assert_called_once()

    def test_audio_con_gracias_al_final_no_se_despide(self):
        # Caso real: la nota de voz terminaba en «gracias» y el bot se despedía.
        texto = "hola buenas me manda dos almuerzos del menú dos para el 1424 muchas gracias"
        with mock.patch.object(ia, "interpretar_mensaje", return_value=self._ia("pedido", [
            {"nombre_catalogo": "Menú 2", "cantidad": 2, "observaciones": ""}])), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto=texto)
        textos = " ".join(c.kwargs["texto"] for c in enc.call_args_list)
        self.assertNotIn(respuestas.texto_gracias(), textos)
        self.assertIsNotNone(services.obtener_borrador_abierto(self.conv))

    def test_nota_de_voz_real_de_la_especial_de_pechuga(self):
        # Transcripción real (13:15): el bot vio «muchas gracias» y se despidió.
        texto = ("Ves y regalíme por favor una especial de Pechuga. Por favor. Muchas gracias. "
                 "Para la torre 3 apartamentos 128.")
        self.assertEqual(intenciones.detectar_intencion(texto), intenciones.AGRADECIMIENTO)
        self.assertTrue(intenciones.parece_pedido_claro(texto))
        datos = self._ia("pedido", [{"nombre_catalogo": "Menú 2", "cantidad": 1, "observaciones": ""}])
        with mock.patch.object(ia, "interpretar_mensaje", return_value=datos) as llamada, \
             mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto=texto)
        llamada.assert_called_once()
        textos = " ".join(c.kwargs["texto"] for c in enc.call_args_list)
        self.assertNotIn(respuestas.texto_gracias(), textos)

    def test_saludo_corto_con_un_sigue_siendo_saludo_si_no_es_pedido(self):
        with mock.patch.object(ia, "interpretar_mensaje", return_value=self._ia("otro")), \
             mock.patch.object(services, "traspasar_a_humano") as tr, \
             mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto="hola, una pregunta")
        tr.assert_not_called()
        self.assertIn("Bienvenido", enc.call_args.kwargs["texto"])

    def test_gracias_solo_no_gasta_ia(self):
        with mock.patch.object(ia, "interpretar_mensaje") as ia_llamada, \
             mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto="muchas gracias")
        ia_llamada.assert_not_called()
        self.assertEqual(enc.call_args.kwargs["texto"], respuestas.texto_gracias())


class PistaTranscripcionTests(SimpleTestCase):
    def test_lleva_el_vocabulario_y_el_menu_de_hoy(self):
        menu_dia = mock.Mock()
        menu_dia.bloques.return_value = [{"titulo": "Menú 2", "texto": "Sopa de arracacha", "precio": 14000}]
        with mock.patch.object(services, "catalogo_vigente",
                               return_value=[{"nombre": "Menú 2"}, {"nombre": "Huevo"}]), \
             mock.patch.object(services, "contenido_vigente", return_value=(None, menu_dia)):
            pista = services._pista_transcripcion()
        self.assertTrue(pista.startswith("Pedido a domicilio: almuerzo"))
        self.assertIn("arveja", pista)
        self.assertIn("Menú 2, Huevo, Sopa de arracacha", pista)

    def test_si_falla_el_menu_queda_el_vocabulario(self):
        with mock.patch.object(services, "catalogo_vigente", side_effect=RuntimeError("boom")):
            pista = services._pista_transcripcion()
        self.assertIn("Daviplata", pista)


class AgruparMensajesTests(TestCase):
    """Clientes que escriben por partes: se espera a que terminen y se lee
    todo junto como un solo mensaje."""

    NUMERO = "573001117777"

    def setUp(self):
        from .models import EventoWhatsApp

        self.Evento = EventoWhatsApp
        self.conv = Conversacion.objects.create(numero=self.NUMERO)
        self.n = 0

    def _evento(self, texto, *, hace_segundos, error=""):
        self.n += 1
        evento = self.Evento.objects.create(
            wamid=f"true_agrupar_{self.n}", numero=self.NUMERO, texto=texto, error=error,
            tipo_mensaje=self.Evento.TipoMensaje.TEXT,
        )
        # recibido_en es auto_now_add: se mueve al pasado con update.
        self.Evento.objects.filter(pk=evento.pk).update(
            recibido_en=timezone.now() - timedelta(seconds=hace_segundos)
        )
        return evento

    def _procesar(self, **kw):
        with mock.patch.object(services, "emparejar_cliente", return_value=None), \
             mock.patch.object(services, "encolar_envio"), \
             mock.patch.object(services, "_responder_automatico", return_value="respuesta") as resp:
            resumen = services.procesar_eventos_pendientes(**kw)
        return resumen, [c.kwargs["texto"] for c in resp.call_args_list]

    def test_mensajes_por_partes_se_leen_como_uno_solo(self):
        primero = self._evento("menú 1", hace_segundos=40)
        segundo = self._evento("y un menú 2 por favor", hace_segundos=30)
        resumen, textos = self._procesar(espera=20)
        self.assertEqual(textos, ["menú 1\ny un menú 2 por favor"])
        self.assertEqual(resumen["respuestas"], 1)
        for evento in (primero, segundo):
            evento.refresh_from_db()
            self.assertTrue(evento.procesado)

    def test_mientras_sigue_escribiendo_no_se_responde(self):
        evento = self._evento("menú 1", hace_segundos=5)
        resumen, textos = self._procesar(espera=20)
        self.assertEqual(textos, [])
        evento.refresh_from_db()
        self.assertFalse(evento.procesado)

    def test_si_escribe_sin_parar_al_tope_se_responde_igual(self):
        self._evento("menú 1", hace_segundos=100)
        self._evento("y otro", hace_segundos=2)
        _, textos = self._procesar(espera=20, espera_max=90)
        self.assertEqual(textos, ["menú 1\ny otro"])

    def test_en_un_paso_del_pedido_no_se_espera(self):
        self.conv.estado = Conversacion.Estado.ESPERANDO_CONFIRMACION
        self.conv.save()
        self._evento("sí", hace_segundos=1)
        with mock.patch.object(services, "emparejar_cliente", return_value=None), \
             mock.patch.object(services, "_procesar_confirmacion", return_value="respuesta") as conf:
            services.procesar_eventos_pendientes(espera=20)
        self.assertEqual(conf.call_args.kwargs["texto"], "sí")

    def _en_paso_de_pago(self, *, hace_segundos):
        self.conv.estado = Conversacion.Estado.PIDIENDO_METODO_PAGO
        self.conv.save()
        self._evento("nequi", hace_segundos=hace_segundos + 1)
        self._evento("ah y una gaseosa", hace_segundos=hace_segundos)
        with mock.patch.object(services, "emparejar_cliente", return_value=None), \
             mock.patch.object(services, "_procesar_respuesta_metodo_pago", return_value="respuesta") as pago:
            services.procesar_eventos_pendientes(espera=30, espera_paso=8)
        return pago

    def test_en_un_paso_se_espera_poco_para_juntar_lo_que_sigue(self):
        self._en_paso_de_pago(hace_segundos=3).assert_not_called()

    def test_en_un_paso_pasada_la_espera_corta_se_lee_todo_junto(self):
        pago = self._en_paso_de_pago(hace_segundos=10)
        self.assertEqual(pago.call_args.kwargs["texto"], "nequi\nah y una gaseosa")

    def test_con_una_persona_atendiendo_no_se_espera(self):
        self.conv.estado = Conversacion.Estado.ESPERA_HUMANO
        self.conv.save()
        evento = self._evento("hola", hace_segundos=1)
        with mock.patch.object(services, "emparejar_cliente", return_value=None):
            services.procesar_eventos_pendientes(espera=30, espera_paso=8)
        evento.refresh_from_db()
        self.assertTrue(evento.procesado)

    def test_un_mensaje_viejo_con_error_no_se_mezcla_con_lo_nuevo(self):
        self._evento("hola de ayer", hace_segundos=86400, error="Error en el worker; ver logs.")
        self._evento("2 almuerzos", hace_segundos=30)
        _, textos = self._procesar(espera=20)
        self.assertEqual(sorted(textos), ["2 almuerzos", "hola de ayer"])

    def test_sin_espera_responde_de_inmediato(self):
        self._evento("hola", hace_segundos=0)
        _, textos = self._procesar()
        self.assertEqual(textos, ["hola"])

    def _fallar(self):
        with mock.patch.object(services, "procesar_evento", side_effect=ValueError("boom")), \
             mock.patch.object(services, "notificar_traspaso_whatsapp") as aviso, \
             self.assertLogs("apps.whatsapp_bot", level="ERROR"):
            services.procesar_eventos_pendientes()
        return aviso

    def test_mensaje_que_falla_se_reintenta_con_tope(self):
        """Antes se reintentaba para siempre y la alerta volvía al Panel."""
        evento = self._evento("hola", hace_segundos=0)
        for intento in range(1, services.MAX_INTENTOS_EVENTO):
            aviso = self._fallar()
            evento.refresh_from_db()
            self.assertFalse(evento.procesado)
            self.assertIn(f"(intento {intento})", evento.error)
            aviso.assert_not_called()
        aviso = self._fallar()
        evento.refresh_from_db()
        self.assertTrue(evento.procesado)
        self.assertIn("Se dejó de reintentar", evento.error)
        aviso.assert_called_once()
        # Ya no se vuelve a intentar (ni a registrar el error).
        with mock.patch.object(services, "procesar_evento") as procesar:
            services.procesar_eventos_pendientes()
        procesar.assert_not_called()

    def test_error_viejo_sin_numero_cuenta_como_un_intento(self):
        self.assertEqual(services._intentos_fallidos(""), 0)
        self.assertEqual(services._intentos_fallidos("Error en el worker; ver logs."), 1)
        self.assertEqual(services._intentos_fallidos("Error en el worker; ver logs. (intento 2)"), 2)


class ServicioYCambiosTests(TestCase):
    """«¿Aún hay servicio?», la sopa solo se cambia por fruta o huevo, y el
    pedido que viene con saludo (casos reales del 3 nov)."""

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001116666")
        for nombre, valor in (
            ("catalogo_vigente", [{"nombre": "Carne a la plancha", "precio": Decimal("24000"),
                                   "producto_id": 62, "especial": True},
                                  {"nombre": "Menú 1", "precio": Decimal("14000"), "producto_id": 21}]),
            ("opciones_otro_horario", []),
            ("respondio_recordatorio", False),
            ("complementarias_vigentes", []),
            ("franja_complementaria_mencionada", None),
            ("franja_de_imagen_mencionada", None),
            ("metodos_pago_bot", METODOS),
        ):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)

    def _ia(self, intencion="otro", items=(), cambios=()):
        return {
            "intencion": intencion, "items": list(items), "fuera_de_horario": [],
            "no_disponibles": [], "cambios_no_permitidos": list(cambios), "entrega_tipo": "",
            "entrega_hora": "", "apartamento": "", "pago_metodo": "", "pago_valor": -1,
            "pago_referencia": "", "_meta": {},
        }

    def test_intencion_servicio(self):
        for texto in ("¿aún hay servicio?", "todavía atienden?", "están abiertos?",
                      "veci ya cerraron?", "hay servicio de almuerzo?"):
            self.assertEqual(intenciones.detectar_intencion(texto), intenciones.SERVICIO, texto)
        self.assertEqual(intenciones.detectar_intencion("¿a qué hora abren?"), intenciones.HORARIO)

    def test_hay_servicio_segun_la_franja_abierta(self):
        franja = SimpleNamespace(nombre="Almuerzos", hora_fin=time(15, 0))
        with mock.patch.object(services, "contenido_vigente", return_value=(franja, None)), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto="¿aún hay servicio?")
        self.assertIn("¡Sí!", enc.call_args.kwargs["texto"])
        self.assertIn("Almuerzos", enc.call_args.kwargs["texto"])
        with mock.patch.object(services, "contenido_vigente", return_value=(None, None)), \
             mock.patch.object(services, "franjas_activas", return_value=[]), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto="¿aún hay servicio?")
        self.assertIn("no tenemos servicio", enc.call_args.kwargs["texto"])

    def test_pedido_con_saludo_de_la_captura_va_a_la_ia(self):
        texto = "buenas tardes veci, veci me puede regalar una carne a la plancha"
        datos = self._ia("pedido", [{"nombre_catalogo": "Carne a la plancha", "cantidad": 1,
                                     "observaciones": ""}])
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(ia, "interpretar_mensaje", return_value=datos), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto=texto)
        self.assertNotIn("Bienvenido", enc.call_args.kwargs["texto"])
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(borrador.items[0]["nombre"], "Carne a la plancha")

    def test_pregunta_por_cambiar_la_sopa_por_papa_responde_la_regla(self):
        datos = self._ia("otro", cambios=["papa a la francesa por sopa"])
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(ia, "interpretar_mensaje", return_value=datos), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(
                conversacion=self.conv, texto="me puede cambiar la sopa por papa a la francesa?"
            )
        self.assertIn("solo se puede cambiar por *fruta* o por *huevo*", enc.call_args.kwargs["texto"])

    def test_pedido_con_cambio_no_permitido_avisa_y_sigue(self):
        datos = self._ia("pedido", [{"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": ""}],
                         cambios=["papa a la francesa en vez de sopa"])
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(ia, "interpretar_mensaje", return_value=datos), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(
                conversacion=self.conv, texto="un menú 1 con papa a la francesa en vez de sopa"
            )
        texto = enc.call_args.kwargs["texto"]
        self.assertTrue(texto.startswith("🥣 La sopa solo se puede cambiar"))
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(borrador.items[0]["observaciones"], "")

    def test_huevo_o_fruta_va_por_la_sopa_si_el_cliente_no_dijo_que_cambia(self):
        corregir = intenciones.huevo_o_fruta_por_la_sopa
        self.assertEqual(corregir("con huevo en vez del jugo, frijol", "pollo frijol huevo"),
                         "con huevo en vez de sopa, frijol")
        self.assertEqual(corregir("fruta en lugar de la limonada", "con fruta"), "fruta en vez de sopa")
        for nota in ("huevo en vez de sopa", "jugo sin azúcar", "con fruta", "lenteja en vez de fríjol", ""):
            self.assertEqual(corregir(nota, "pollo"), nota)

    def test_si_el_cliente_dice_que_cambia_el_jugo_se_respeta(self):
        nota = "huevo en vez del jugo"
        for texto in ("menú 1 con huevo en vez del jugo", "menú 1, me cambias el jugo por un huevo",
                      "menú 1 con huevo y sin jugo", "en lugar de jugo me das huevo", "huevo por el jugo",
                      "no quiero jugo, mejor huevo"):
            self.assertEqual(intenciones.huevo_o_fruta_por_la_sopa(nota, texto), nota, texto)

    def test_el_cambio_del_jugo_ya_dicho_no_se_pierde_en_otro_mensaje(self):
        for texto, nota in (("menú 1 con huevo en vez del jugo", "huevo en vez del jugo"),
                            ("sin ensalada porfa", "huevo en vez del jugo, sin ensalada")):
            datos = self._ia("pedido", [{"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": nota}])
            with mock.patch.object(ia, "ia_habilitada", return_value=True), \
                 mock.patch.object(ia, "interpretar_mensaje", return_value=datos), \
                 mock.patch.object(services, "encolar_envio"):
                services._responder_automatico(conversacion=self.conv, texto=texto)
        self.assertEqual(services.obtener_borrador_abierto(self.conv).items[0]["observaciones"],
                         "huevo en vez del jugo, sin ensalada")

    # --- Corrección de un pedido ya confirmado (caso real: pedido #24) ---

    def _corregir(self, *, pedido, efecto=None, datos=None):
        datos = datos or self._ia("corregir_pedido")
        anotar = {"side_effect": efecto} if efecto else {}
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(ia, "interpretar_mensaje", return_value=datos), \
             mock.patch.object(services, "pedido_del_dia", return_value=pedido), \
             mock.patch.object(services, "anotar_correccion", **anotar) as anota, \
             mock.patch.object(services, "notificar_correccion_pedido") as notifica, \
             mock.patch.object(services, "traspasar_a_humano") as tr, \
             mock.patch.object(services, "encolar_envio") as enc, \
             self.captureOnCommitCallbacks(execute=True):
            accion = services._responder_automatico(
                conversacion=self.conv, texto="Por favor los menus con huevo ambos"
            )
        return accion, anota, notifica, tr, enc

    def test_correccion_se_anota_en_el_pedido_de_hoy_y_no_crea_otro(self):
        pedido = SimpleNamespace(pk=24, estado="recibido", cliente="Apto 301")
        accion, anota, notifica, tr, enc = self._corregir(pedido=pedido)
        self.assertEqual(accion, "respuesta")
        anota.assert_called_once_with(pedido, "Por favor los menus con huevo ambos")
        notifica.assert_called_once()
        tr.assert_not_called()
        self.assertNotIn("#", enc.call_args.kwargs["texto"])
        self.assertNotIn("¿Cómo pagas?", enc.call_args.kwargs["texto"])
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))

    def test_correccion_de_un_pedido_que_ya_salio_la_toma_una_persona(self):
        pedido = SimpleNamespace(pk=24, estado="listo", cliente="Apto 301")
        accion, _, notifica, tr, enc = self._corregir(pedido=pedido, efecto=ValidationError("salió"))
        self.assertEqual(accion, "traspaso")
        notifica.assert_not_called()
        self.assertIn("#24", tr.call_args.kwargs["motivo"])
        self.assertIn("ya va en camino", enc.call_args.kwargs["texto"])

    def test_correccion_sin_pedido_hoy_se_toma_como_pedido(self):
        datos = self._ia("corregir_pedido", [{"nombre_catalogo": "Menú 1", "cantidad": 2,
                                              "observaciones": "con huevo"}])
        accion, anota, _, _, _ = self._corregir(pedido=None, datos=datos)
        anota.assert_not_called()
        self.assertEqual(services.obtener_borrador_abierto(self.conv).items[0]["cantidad"], 2)

    def test_la_ia_ve_lo_que_trae_el_pedido_de_hoy(self):
        self.conv.cliente_id = 7
        detalle = SimpleNamespace(cantidad=2, producto=SimpleNamespace(nombre="Menú 1"))
        pedido = SimpleNamespace(
            pk=24, get_estado_display=lambda: "Recibido",
            detalles=mock.Mock(select_related=mock.Mock(return_value=[detalle])),
        )
        with mock.patch.object(services, "pedido_del_dia", return_value=pedido):
            # El parche de módulo lo reemplaza; se llama a la función original.
            contexto = _CONTEXTO_PEDIDO_ORIGINAL(self.conv)
        self.assertIn("pedido #24", contexto)
        self.assertIn("2x Menú 1", contexto)
        self.assertIn("Recibido", contexto)


@override_settings(WHATSAPP_WAHA={"ENABLED": True})
class AvisoAbonoTests(TestCase):
    """Abono registrado a mano (Pagos → Abonar a cuenta): el bot le dice al
    cliente cuánto abonó y cuánto le queda."""

    def _avisar(self, *, cliente, conversacion_numero=None):
        if conversacion_numero:
            Conversacion.objects.create(numero=conversacion_numero, cliente_id=cliente.pk)
        clientes = mock.Mock()
        clientes.filter.return_value.first.return_value = cliente
        with mock.patch.object(services.Cliente, "objects", clientes), \
             mock.patch.object(services, "encolar_envio") as enc:
            enviado = services.avisar_abono_registrado(cliente_id=cliente.pk, valor=Decimal("20000"))
        return enviado, enc

    def test_va_al_chat_del_cliente_con_el_saldo(self):
        cliente = SimpleNamespace(pk=31, telefono="3001112233", saldo_pendiente=Decimal("35000"))
        enviado, enc = self._avisar(cliente=cliente, conversacion_numero="573009998877")
        self.assertTrue(enviado)
        self.assertEqual(enc.call_args.kwargs["numero"], "573009998877")
        texto = enc.call_args.kwargs["texto"]
        self.assertIn("Recibimos tu abono de *$20.000*", texto)
        self.assertIn("Tu saldo pendiente ahora es *$35.000*", texto)

    def test_sin_chat_usa_el_telefono_registrado(self):
        cliente = SimpleNamespace(pk=32, telefono="300 111 2233", saldo_pendiente=Decimal("0"))
        _, enc = self._avisar(cliente=cliente)
        self.assertEqual(enc.call_args.kwargs["numero"], "573001112233")
        self.assertIn("Tu cuenta quedó al día", enc.call_args.kwargs["texto"])

    def test_sin_numero_no_envia(self):
        cliente = SimpleNamespace(pk=33, telefono="", saldo_pendiente=Decimal("1000"))
        enviado, enc = self._avisar(cliente=cliente)
        self.assertFalse(enviado)
        enc.assert_not_called()

    @override_settings(WHATSAPP_WAHA={"ENABLED": False})
    def test_con_el_bot_apagado_no_envia(self):
        cliente = SimpleNamespace(pk=34, telefono="3001112233", saldo_pendiente=Decimal("1000"))
        enviado, enc = self._avisar(cliente=cliente)
        self.assertFalse(enviado)
        enc.assert_not_called()


class FestivosYOtraHoraDeFinTests(SimpleTestCase):
    """Comidas rápidas: lun–jue hasta las 8 pm, vie–dom hasta las 10 pm, y no
    atiende festivos (los de Colombia, calculados)."""

    def _rapidas(self, **kw):
        datos = dict(
            pk=9, nombre="Comidas rápidas", clave="rapidas", dias="0123456",
            hora_inicio=time(16, 0), hora_fin=time(20, 0), hora_fin_alterna=time(22, 0),
            dias_hora_fin_alterna="456", cierra_festivos=True, orden=1, activa=True,
            tipo=Franja.Tipo.IMAGEN,
        )
        datos.update(kw)
        return Franja(**datos)

    def test_festivos_de_colombia_2026(self):
        from apps.whatsapp_bot import festivos

        esperados = {
            date(2026, 1, 1), date(2026, 1, 12), date(2026, 3, 23), date(2026, 4, 2),
            date(2026, 4, 3), date(2026, 5, 1), date(2026, 5, 18), date(2026, 6, 8),
            date(2026, 6, 15), date(2026, 6, 29), date(2026, 7, 20), date(2026, 8, 7),
            date(2026, 8, 17), date(2026, 10, 12), date(2026, 11, 2), date(2026, 11, 16),
            date(2026, 12, 8), date(2026, 12, 25),
        }
        self.assertEqual(festivos.festivos_de(2026), esperados)
        self.assertEqual(festivos.domingo_de_pascua(2027), date(2027, 3, 28))
        self.assertTrue(festivos.es_festivo(date(2027, 1, 11)))   # Reyes 2027 pasa al lunes
        self.assertFalse(festivos.es_festivo(date(2026, 11, 11)))  # se pasó al 16

    def test_lunes_festivo_no_abre_y_el_siguiente_si(self):
        franja = self._rapidas()
        festivo = datetime(2026, 11, 16, 18, 0)   # lunes festivo
        normal = datetime(2026, 11, 23, 18, 0)    # lunes normal
        self.assertIsNone(menu.franja_para(festivo, [franja]))
        self.assertEqual(menu.franja_para(normal, [franja]), franja)

    def test_franja_sin_la_casilla_abre_en_festivo(self):
        franja = self._rapidas(cierra_festivos=False)
        self.assertEqual(menu.franja_para(datetime(2026, 11, 16, 18, 0), [franja]), franja)

    def test_lunes_festivo_cierra_como_el_domingo(self):
        """Pedido de la dueña (19 nov): el lunes festivo no se cierra a las 8."""
        franja = self._rapidas(cierra_festivos=False)
        festivo, normal = datetime(2026, 11, 16, 21, 0), datetime(2026, 11, 23, 21, 0)
        self.assertEqual(menu.franja_para(festivo, [franja]), franja)
        self.assertIsNone(menu.franja_para(normal, [franja]))
        self.assertEqual(franja.hora_fin_dia(festivo.date()), time(22, 0))
        self.assertEqual(franja.hora_fin_dia(normal.date()), time(20, 0))
        texto = respuestas.texto_horarios([franja]).lower()
        self.assertIn("domingo y festivos hasta las 10 pm", texto)

    def test_horario_como_en_produccion_lun_a_jue_hasta_las_8_menos_festivos(self):
        franja = self._rapidas(cierra_festivos=False, hora_fin=time(22, 0),
                               hora_fin_alterna=time(20, 0), dias_hora_fin_alterna="0123", dias="0123456")
        self.assertEqual(franja.hora_fin_dia(date(2026, 11, 16)), time(22, 0))  # lunes festivo
        self.assertEqual(franja.hora_fin_dia(date(2026, 11, 23)), time(20, 0))  # lunes normal
        texto = respuestas.texto_horarios([franja]).lower()
        self.assertIn("jueves hasta las 8 pm, menos festivos", texto)

    def test_abrir_a_mano_un_festivo_manda(self):
        franja = self._rapidas()
        self.assertEqual(menu.franja_para(datetime(2026, 11, 16, 18, 0), [franja], {9: True}), franja)

    def test_cierra_a_las_8_entre_semana_y_a_las_10_el_fin_de_semana(self):
        franja = self._rapidas()
        jueves, viernes = datetime(2026, 11, 26, 21, 0), datetime(2026, 11, 27, 21, 0)
        self.assertIsNone(menu.franja_para(jueves, [franja]))
        self.assertEqual(menu.franja_para(viernes, [franja]), franja)
        self.assertEqual(franja.hora_fin_dia(3), time(20, 0))
        self.assertEqual(franja.hora_fin_dia(4), time(22, 0))
        self.assertEqual(franja.hora_fin_mas_tarde, time(22, 0))

    def test_hora_mas_tarde_contando_la_medianoche(self):
        franja = self._rapidas(hora_inicio=time(18, 0), hora_fin=time(23, 0), hora_fin_alterna=time(1, 0))
        self.assertEqual(franja.hora_fin_mas_tarde, time(1, 0))

    def test_proxima_apertura_salta_el_festivo(self):
        franja = self._rapidas()
        proxima = menu.proxima_apertura(franja, datetime(2026, 11, 16, 10, 0))
        self.assertEqual(proxima, datetime(2026, 11, 17, 16, 0))

    def test_texto_de_horarios_dice_la_otra_hora_y_los_festivos(self):
        texto = respuestas.texto_horarios([self._rapidas()])
        self.assertIn("viernes, sábado, domingo hasta las 10 pm", texto.lower())
        self.assertIn("no festivos", texto)

    def test_validacion_de_la_otra_hora_de_fin(self):
        base = {"nombre": "Rápidas", "hora_inicio": time(16, 0), "hora_fin": time(20, 0),
                "dias": "0123456", "tipo": Franja.Tipo.IMAGEN, "imagen_ruta": "img/r.jpg"}
        with self.assertRaises(ValidationError):
            services._validar_franja({**base, "hora_fin_alterna": time(22, 0)})
        with self.assertRaises(ValidationError):
            services._validar_franja({**base, "dias_hora_fin_alterna": "456"})
        services._validar_franja({**base, "hora_fin_alterna": time(22, 0), "dias_hora_fin_alterna": "456"})


def _pedido_fake(*lineas):
    """Pedido de mentira: `lineas` = (producto_id, cantidad, observaciones)."""
    detalles = [
        SimpleNamespace(producto_id=pid, cantidad=cantidad, observaciones=obs,
                        producto=SimpleNamespace(nombre=f"Producto {pid}"))
        for pid, cantidad, obs in lineas
    ]
    return SimpleNamespace(detalles=SimpleNamespace(all=lambda: detalles))


class DetectarLoDeSiempreTests(SimpleTestCase):
    def test_reconoce_las_formas_de_decirlo(self):
        for texto in ["lo de siempre", "Lo mismo de siempre!", "el mismo de siempre",
                      "mi pedido de siempre", "lo mismo q siempre"]:
            self.assertTrue(intenciones.pide_lo_de_siempre(texto), texto)

    def test_no_confunde_otros_mensajes(self):
        for texto in ["siempre pido almuerzo", "como siempre muy rico", "dame el menú"]:
            self.assertFalse(intenciones.pide_lo_de_siempre(texto), texto)

    def test_solo_la_frase_con_saludo_no_necesita_ia(self):
        for texto in ["hola, buenas tardes. Me regalas lo de siempre por favor",
                      "lo mismo de siempre, gracias"]:
            self.assertTrue(intenciones.es_solo_lo_de_siempre(texto), texto)

    def test_con_algo_mas_necesita_ia(self):
        for texto in ["lo de siempre pero sin sopa", "no quiero lo de siempre",
                      "¿qué es lo de siempre?", "lo de siempre, pago por nequi"]:
            self.assertFalse(intenciones.es_solo_lo_de_siempre(texto), texto)


class PedidoDeSiempreTests(SimpleTestCase):
    def _elegir(self, pedidos, vendibles=frozenset()):
        with mock.patch.object(services, "_ultimos_pedidos_cliente", return_value=pedidos):
            return services.pedido_de_siempre(cliente_id=999, vendibles=vendibles)

    def test_gana_la_combinacion_mas_repetida_aunque_cambien_cantidades_y_notas(self):
        ultimo = _pedido_fake((30, 1, ""))
        reciente = _pedido_fake((22, 2, "sin sopa"), (30, 1, ""))
        viejo = _pedido_fake((30, 1, ""), (22, 1, ""))
        self.assertIs(self._elegir([ultimo, reciente, viejo]), reciente)

    def test_si_ninguna_se_repite_gana_el_ultimo(self):
        ultimo = _pedido_fake((30, 1, ""))
        self.assertIs(self._elegir([ultimo, _pedido_fake((22, 1, ""))]), ultimo)

    def test_en_un_empate_gana_el_mas_reciente(self):
        a1, b1 = _pedido_fake((22, 1, "")), _pedido_fake((30, 1, ""))
        a2, b2 = _pedido_fake((22, 1, "")), _pedido_fake((30, 1, ""))
        self.assertIs(self._elegir([a1, b1, a2, b2]), a1)

    def test_prefiere_lo_que_se_vende_ahora(self):
        desayuno = [_pedido_fake((40, 1, "")) for _ in range(3)]
        almuerzo = _pedido_fake((22, 1, ""))
        self.assertIs(self._elegir(desayuno + [almuerzo], vendibles={22}), almuerzo)

    def test_sin_cliente_o_sin_pedidos_no_hay(self):
        self.assertIsNone(services.pedido_de_siempre(cliente_id=None))
        self.assertIsNone(self._elegir([]))


class LoDeSiempreFlowTests(TestCase):
    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001118888", cliente_id=999)
        self.catalogo = [
            {"nombre": "Menú 2", "precio": Decimal("15000"), "producto_id": 22},
            {"nombre": "Jugo", "precio": Decimal("5000"), "producto_id": 30},
        ]
        self.otros = [{"nombre": "Desayuno", "franja": None, "agotado": False, "producto_id": 40}]
        for nombre, valor in (
            ("catalogo_vigente", self.catalogo),
            ("opciones_otro_horario", self.otros),
            ("respondio_recordatorio", False),
            ("complementarias_vigentes", []),
            ("franja_complementaria_mencionada", None),
            ("franja_de_imagen_mencionada", None),
            ("metodos_pago_bot", METODOS),
            ("carga_a_cuenta", False),
            ("_contexto_pedido_del_dia", ""),
        ):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)
        parche = mock.patch.object(ia, "ia_habilitada", return_value=True)
        parche.start()
        self.addCleanup(parche.stop)

    def _con_pedidos(self, *pedidos):
        parche = mock.patch.object(services, "_ultimos_pedidos_cliente", return_value=list(pedidos))
        parche.start()
        self.addCleanup(parche.stop)

    def _responder(self, texto):
        with mock.patch.object(services, "encolar_envio") as enc:
            accion = services._responder_automatico(conversacion=self.conv, texto=texto)
        return accion, enc

    def test_arma_el_borrador_sin_ia_y_con_el_precio_de_hoy(self):
        self._con_pedidos(_pedido_fake((22, 2, "sin sopa"), (30, 1, "")))
        with mock.patch.object(ia, "interpretar_mensaje") as interpretar:
            accion, enc = self._responder("lo mismo de siempre por favor")
        self.assertEqual(accion, "respuesta")
        interpretar.assert_not_called()
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(
            [(i["producto_id"], i["cantidad"], i["observaciones"], i["precio_unitario"])
             for i in borrador.items],
            [(22, 2, "sin sopa", "15000"), (30, 1, "", "5000")],
        )
        self.assertIn("pedido de siempre", enc.call_args.kwargs["texto"])
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_METODO_PAGO)

    def test_nunca_crea_el_pedido_sin_confirmacion(self):
        self._con_pedidos(_pedido_fake((22, 1, "")))
        with mock.patch.object(services, "crear_pedido") as crear:
            self._responder("lo de siempre")
        crear.assert_not_called()

    def test_sin_historial_muestra_el_menu(self):
        self._con_pedidos()
        with mock.patch.object(services, "_responder_menu") as menu_:
            _, enc = self._responder("lo de siempre")
        menu_.assert_called_once()
        self.assertIn("Todavía no tengo", enc.call_args.kwargs["texto"])
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))

    def test_avisa_lo_agotado_y_arma_el_resto(self):
        self._con_pedidos(_pedido_fake((22, 1, ""), (77, 1, "")))
        _, enc = self._responder("lo de siempre")
        self.assertIn("Producto 77", enc.call_args.kwargs["texto"])
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual([i["producto_id"] for i in borrador.items], [22])

    def test_de_otro_horario_dice_cuando_hay_y_no_arma_borrador(self):
        self._con_pedidos(_pedido_fake((40, 1, "")))
        with mock.patch.object(services, "aviso_fuera_de_horario",
                               return_value="Desayuno desde las 7") as aviso:
            _, enc = self._responder("lo de siempre")
        self.assertEqual(aviso.call_args.kwargs["nombres"], ["Desayuno"])
        self.assertEqual(enc.call_args.kwargs["texto"], "Desayuno desde las 7")
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))

    def test_con_cambios_va_a_la_ia_con_el_pedido_en_contexto(self):
        self._con_pedidos(_pedido_fake((22, 2, ""), (77, 1, "")))
        datos = {
            "intencion": "pedido", "fuera_de_horario": [], "no_disponibles": [],
            "items": [{"nombre_catalogo": "Menú 2", "cantidad": 2, "observaciones": "sin sopa"}],
            "entrega_tipo": "", "entrega_hora": "", "apartamento": "", "pago_metodo": "",
            "pago_valor": -1, "pago_referencia": "", "_meta": {},
        }
        with mock.patch.object(ia, "interpretar_mensaje", return_value=datos) as interpretar:
            self._responder("lo de siempre pero sin sopa")
        contexto = interpretar.call_args.kwargs["contexto"]
        self.assertIn("2x Menú 2", contexto)
        self.assertIn("Producto 77", contexto)
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(borrador.items[0]["observaciones"], "sin sopa")

    def test_con_la_ia_apagada_no_toma_pedidos(self):
        with mock.patch.object(ia, "ia_habilitada", return_value=False), \
                mock.patch.object(services, "pedido_de_siempre") as elegir, \
                mock.patch.object(services, "encolar_envio"):
            services._responder_automatico(conversacion=self.conv, texto="lo de siempre")
        elegir.assert_not_called()
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))


class CargoAutomaticoEnCuentaTests(TestCase):
    """Al confirmar por WhatsApp, un cliente con cuenta que no eligió medio de
    pago queda con el pedido cargado (es lo que le dijo el resumen)."""

    def _confirmar(self, *, con_cuenta=True, metodo_pago_id=None, total="28000"):
        conv = Conversacion.objects.create(numero="573000000002")
        borrador = BorradorPedido.objects.create(
            conversacion=conv, cliente_id=42, metodo_pago_id=metodo_pago_id,
            items=[{"producto_id": 21, "nombre": "Menú 1", "cantidad": 2,
                    "precio_unitario": "14000", "observaciones": ""}],
        )
        pedido = SimpleNamespace(pk=77, total=Decimal(total))
        with mock.patch.object(services.Cliente.objects, "get", return_value=SimpleNamespace(pk=42)), \
             mock.patch.object(services.MetodoPago.objects, "filter"), \
             mock.patch.object(services, "crear_pedido", return_value=pedido), \
             mock.patch.object(services, "carga_a_cuenta", return_value=con_cuenta), \
             mock.patch.object(services, "convertir_faltante_a_cuenta") as convertir:
            services.confirmar_borrador(borrador=borrador)
        return pedido, convertir

    def test_con_cuenta_y_sin_medio_se_carga(self):
        pedido, convertir = self._confirmar()
        convertir.assert_called_once()
        self.assertIs(convertir.call_args.args[0], pedido)

    def test_si_eligio_medio_de_pago_no_se_carga(self):
        _, convertir = self._confirmar(metodo_pago_id=2)
        convertir.assert_not_called()

    def test_sin_cuenta_no_se_carga(self):
        _, convertir = self._confirmar(con_cuenta=False)
        convertir.assert_not_called()

    def test_si_falla_el_cargo_no_queda_confirmado(self):
        conv = Conversacion.objects.create(numero="573000000003")
        borrador = BorradorPedido.objects.create(
            conversacion=conv, cliente_id=42,
            items=[{"producto_id": 21, "nombre": "Menú 1", "cantidad": 1,
                    "precio_unitario": "14000", "observaciones": ""}],
        )
        with mock.patch.object(services.Cliente.objects, "get", return_value=SimpleNamespace(pk=42)), \
             mock.patch.object(services, "crear_pedido",
                               return_value=SimpleNamespace(pk=78, total=Decimal("14000"))), \
             mock.patch.object(services, "carga_a_cuenta", return_value=True), \
             mock.patch.object(services, "convertir_faltante_a_cuenta",
                               side_effect=ValidationError("sin cuenta")):
            with self.assertRaises(ValidationError):
                services.confirmar_borrador(borrador=borrador)
        borrador.refresh_from_db()
        self.assertNotEqual(borrador.estado, BorradorPedido.Estado.CONFIRMADO)


class PrecioAcordadoEnBorradorTests(SimpleTestCase):
    PRECIOS = {21: Decimal("12000")}

    def _aplicar(self, tiene_acuerdo, borrador=None):
        borrador = borrador or SimpleNamespace(items=[
            {"producto_id": 21, "precio_unitario": "14000"},
            {"producto_id": 50, "precio_unitario": "20000"},
        ])
        cliente = SimpleNamespace(tiene_acuerdo=tiene_acuerdo, precio_menu_acordado=None)
        with mock.patch.object(services.Cliente.objects, "filter") as filtrar, \
             mock.patch.object(services, "precios_con_acuerdo", return_value=self.PRECIOS):
            filtrar.return_value.first.return_value = cliente
            _APLICAR_PRECIO_ORIGINAL(borrador, 42)
        return borrador

    def test_con_acuerdo_baja_solo_lo_que_tiene_descuento(self):
        precios = [i["precio_unitario"] for i in self._aplicar(True).items]
        self.assertEqual(Decimal(precios[0]), Decimal("12000"))
        self.assertEqual(precios[1], "20000")

    def test_aplicarlo_varias_veces_no_descuenta_dos_veces(self):
        borrador = self._aplicar(True)
        for _vez in range(3):
            self._aplicar(True, borrador)
        self.assertEqual(Decimal(borrador.items[0]["precio_unitario"]), Decimal("12000"))

    def test_sin_acuerdo_no_cambia_nada(self):
        self.assertEqual([i["precio_unitario"] for i in self._aplicar(False).items], ["14000", "20000"])

    def test_sin_cliente_conocido_no_consulta(self):
        borrador = SimpleNamespace(items=[{"producto_id": 21, "precio_unitario": "14000"}])
        _APLICAR_PRECIO_ORIGINAL(borrador, None)
        self.assertEqual(borrador.items[0]["precio_unitario"], "14000")



class FranjaDeImagenCerradaTests(TestCase):
    """Un cliente pide comidas rápidas cuando están cerradas: le dice que no hay
    servicio y cuándo vuelven, sin el menú; abiertas, recibe la imagen."""

    MIERCOLES = datetime(2026, 11, 4, 18, 34)
    VIERNES_TEMPRANO = datetime(2026, 11, 6, 15, 0)
    JUEVES = datetime(2026, 11, 5, 18, 34)
    VIERNES = datetime(2026, 11, 6, 18, 34)
    URL = "https://zeragest.test/rapidas.jpg"

    def setUp(self):
        self.rapidas = Franja.objects.create(
            nombre="Comidas rápidas", clave="rapidas-p", tipo=Franja.Tipo.IMAGEN,
            imagen_ruta="img/r.jpg", mensaje_imagen="¡Pide ya!", dias="456",
            hora_inicio=time(18, 0), hora_fin=time(22, 0),
        )
        self.conv = Conversacion.objects.create(numero="573001110001")

    def test_reconoce_cuando_solo_piden_ver_la_franja(self):
        for texto in ("comidas rápidas", "menú de comidas rapidas", "Hola, tienen comidas rápidas hoy?"):
            self.assertEqual(services.franja_de_imagen_mencionada(texto), self.rapidas, texto)

    def test_con_algo_mas_puede_ser_un_pedido(self):
        for texto in ("comidas rapidas con gaseosa", "2 comidas rapidas", "comidas", "que almuerzos hay"):
            self.assertIsNone(services.franja_de_imagen_mencionada(texto), texto)

    def _responder(self, momento):
        with mock.patch.object(services.timezone, "now", return_value=momento), \
             mock.patch("apps.whatsapp_bot.menu.url_imagen_franja", return_value=self.URL), \
             mock.patch.object(services, "encolar_envio_imagen") as imagen, \
             mock.patch.object(services, "encolar_envio") as texto:
            services._responder_franja_de_imagen(conversacion=self.conv, franja=self.rapidas)
        return imagen, texto

    def test_cerrada_no_manda_la_imagen_y_dice_cuando_vuelve(self):
        imagen, texto = self._responder(self.MIERCOLES)
        imagen.assert_not_called()
        self.assertEqual(
            texto.call_args.kwargs["texto"],
            "🕒 *Comidas rápidas*: hoy no hay servicio. Volvemos el viernes desde las *6 pm*.",
        )

    def test_cerrada_y_abre_mas_tarde_hoy(self):
        imagen, texto = self._responder(self.VIERNES_TEMPRANO)
        imagen.assert_not_called()
        self.assertEqual(
            texto.call_args.kwargs["texto"],
            "🕒 *Comidas rápidas*: hoy no hay servicio todavía. Te esperamos desde las *6 pm*. 🙌",
        )

    def test_cerrada_y_abre_manana(self):
        _, texto = self._responder(self.JUEVES)
        self.assertIn("Volvemos mañana desde las *6 pm*.", texto.call_args.kwargs["texto"])

    def test_abierta_manda_la_imagen_con_su_texto(self):
        imagen, texto = self._responder(self.VIERNES)
        imagen.assert_called_once_with(numero=self.conv.numero, url=self.URL, caption="¡Pide ya!")
        texto.assert_not_called()


class OtraHoraEnDiasSinServicioTests(TestCase):
    def setUp(self):
        self.franja = Franja.objects.create(
            nombre="Rápidas", clave="rapidas-q", tipo=Franja.Tipo.IMAGEN, imagen_ruta="img/r.jpg",
            dias="456", hora_inicio=time(18, 0), hora_fin=time(22, 0),
            hora_fin_alterna=time(20, 0), dias_hora_fin_alterna="0123",
        )

    def test_al_cliente_no_se_le_anuncia_un_dia_sin_servicio(self):
        self.assertNotIn("Lunes", respuestas.texto_horarios([self.franja]))

    def test_no_deja_guardar_la_otra_hora_en_un_dia_sin_servicio(self):
        with self.assertRaisesMessage(ValidationError, "Lunes, Martes, Miércoles, Jueves"):
            services.editar_franja(franja=self.franja, datos={"nombre": "Rápidas", "dias": "456"})

    def test_quitar_la_otra_hora_deja_guardar(self):
        services.editar_franja(franja=self.franja, datos={
            "dias": "456", "hora_fin_alterna": None, "dias_hora_fin_alterna": "",
        })
        self.franja.refresh_from_db()
        self.assertIsNone(self.franja.hora_fin_alterna)
        self.assertEqual(self.franja.dias_hora_fin_alterna, "")

    def test_marcar_los_dias_deja_guardar(self):
        services.editar_franja(franja=self.franja, datos={"dias": "0123456"})

    def test_guardar_solo_textos_no_se_traba_por_la_configuracion_vieja(self):
        services.editar_franja(franja=self.franja, datos={"encabezado": "Hola"})


class InterruptorServicioHoyTests(TestCase):
    JUEVES = date(2026, 11, 5)
    VIERNES = date(2026, 11, 6)

    def setUp(self):
        self.franja = Franja.objects.create(
            nombre="Rápidas", clave="rapidas-r", tipo=Franja.Tipo.IMAGEN, imagen_ruta="img/r.jpg",
            dias="456", hora_inicio=time(18, 0), hora_fin=time(22, 0),
        )

    def _servicio(self, fecha):
        return services.servicio_dia(fecha=fecha, franjas=[self.franja])[self.franja.pk]

    def test_sin_ajuste_sigue_el_horario(self):
        self.assertEqual(self._servicio(self.VIERNES), {"abierta": True, "a_mano": False})
        self.assertEqual(self._servicio(self.JUEVES), {"abierta": False, "a_mano": False})

    def test_apagar_un_dia_que_le_toca_solo_afecta_ese_dia(self):
        services.cambiar_servicio_dia(fecha=self.VIERNES, franja=self.franja, abrir=False)
        self.assertEqual(self._servicio(self.VIERNES), {"abierta": False, "a_mano": True})
        self.assertEqual(self._servicio(self.VIERNES + timedelta(days=1)), {"abierta": True, "a_mano": False})
        self.assertIsNone(franja_para(datetime(2026, 11, 6, 19, 0), [self.franja], {self.franja.pk: False}))

    def test_volver_a_encender_borra_el_ajuste(self):
        services.cambiar_servicio_dia(fecha=self.VIERNES, franja=self.franja, abrir=False)
        services.cambiar_servicio_dia(fecha=self.VIERNES, franja=self.franja, abrir=True)
        self.assertEqual(self._servicio(self.VIERNES), {"abierta": True, "a_mano": False})

    def test_encender_un_dia_que_no_le_toca(self):
        services.cambiar_servicio_dia(fecha=self.JUEVES, franja=self.franja, abrir=True)
        self.assertEqual(self._servicio(self.JUEVES), {"abierta": True, "a_mano": True})
        self.assertEqual(menu.franja_vigente(momento=datetime(2026, 11, 5, 19, 0)), self.franja)


class DestinoDelPedidoTests(TestCase):
    """Otro apartamento es el destino de ESE pedido: el cliente no cambia."""

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001112233", cliente_id=5)
        self.cliente = SimpleNamespace(pk=5, nombre_o_referencia="1424", tiene_acuerdo=False)
        cliente_mock = mock.MagicMock()
        cliente_mock.objects.filter.return_value.first.return_value = self.cliente
        cliente_mock.objects.get.return_value = self.cliente
        for nombre, valor in (
            ("catalogo_vigente", [{"nombre": "Menú 1", "precio": Decimal("14000"), "producto_id": 21}]),
            ("metodos_pago_bot", METODOS),
            ("saldo_por_recordar", Decimal("0")),
            ("carga_a_cuenta", False),
        ):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)
        parche = mock.patch.object(services, "Cliente", cliente_mock)
        parche.start()
        self.addCleanup(parche.stop)

    def _pedir(self, *, apartamento="", items=None, borrador=None):
        datos = {
            "intencion": "pedido",
            "items": [{"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": ""}] if items is None else items,
            "apartamento": apartamento, "pago_metodo": "nequi", "pago_valor": -1, "pago_referencia": "",
        }
        with mock.patch.object(services, "encolar_envio") as enc, \
             mock.patch.object(services, "identificar_o_crear_cliente") as identificar:
            accion = services._procesar_intencion_pedido(conversacion=self.conv, datos=datos, borrador=borrador)
        self.identificar = identificar
        return accion, enc.call_args.kwargs["texto"] if enc.called else ""

    def test_otro_apartamento_es_el_destino_y_el_cliente_no_cambia(self):
        _, texto = self._pedir(apartamento="1502")
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(services.destino_del_borrador(borrador), "1502")
        self.assertIn("Entregar en: *1502*", texto)
        self.identificar.assert_not_called()
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.cliente_id, 5)

    def test_decir_su_propio_apartamento_no_es_un_destino(self):
        _, texto = self._pedir(apartamento="apto 1424")
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(services.destino_del_borrador(borrador), "")
        self.assertNotIn("Entregar en", texto)

    def test_puede_corregir_el_destino_y_volver_a_su_apartamento(self):
        self._pedir(apartamento="1502")
        borrador = services.obtener_borrador_abierto(self.conv)
        self._pedir(apartamento="802", items=[], borrador=borrador)
        self.assertEqual(services.destino_del_borrador(borrador), "802")
        self.assertEqual(len(borrador.items), 1)
        self._pedir(apartamento="1424", items=[], borrador=borrador)
        self.assertEqual(services.destino_del_borrador(borrador), "")

    def test_el_siguiente_pedido_vuelve_a_su_apartamento(self):
        self._pedir(apartamento="1502")
        services.cancelar_borrador(borrador=services.obtener_borrador_abierto(self.conv))
        self._pedir()
        self.assertEqual(services.destino_del_borrador(services.obtener_borrador_abierto(self.conv)), "")

    def test_el_mismo_numero_en_otro_conjunto_es_otro_lugar(self):
        for cliente, dicho, destino in (
            ("818", "Roble 818", "Roble 818"),
            ("Roble 818", "Bosque 818", "Bosque 818"),
            ("Roble 818", "roble 818", ""),
            ("Roble 818", "apto 818", ""),
            ("818", "apto 818", ""),
            ("Torre 2 apto 304", "torre 2, apto 304", ""),
            ("Torre 2 apto 304", "torre 3 apto 304", "torre 3 apto 304"),
        ):
            self.cliente.nombre_o_referencia = cliente
            self.assertEqual(services._destino_para(5, dicho), destino, (cliente, dicho))

    def test_sin_numero_no_cambia_nada(self):
        self._pedir(apartamento="donde mi mamá")
        self.assertEqual(services.destino_del_borrador(services.obtener_borrador_abierto(self.conv)), "")

    def test_el_destino_llega_a_la_nota_del_pedido_con_quien_pidio(self):
        self._pedir(apartamento="1502")
        borrador = services.obtener_borrador_abierto(self.conv)
        borrador.metodo_pago_id = None
        borrador.save()
        self.conv.nombre_perfil = "Ana"
        self.conv.save()
        borrador = BorradorPedido.objects.get(pk=borrador.pk)
        pedido = SimpleNamespace(pk=1, total=Decimal("0"))
        with mock.patch.object(services, "crear_pedido", return_value=pedido) as crear:
            services.confirmar_borrador(borrador=borrador)
        nota = crear.call_args.kwargs["observaciones"]
        self.assertIn("🏠 Entregar en: 1502", nota)
        self.assertIn("Pidió: Ana.", nota)
        self.assertEqual(crear.call_args.kwargs["cliente"], self.cliente)

    def test_solo_el_destino_cambia_el_pedido_de_hoy(self):
        pedido = SimpleNamespace(pk=8)
        with mock.patch.object(services, "pedido_del_dia", return_value=pedido), \
             mock.patch.object(services, "cambiar_destino") as cambiar:
            accion, texto = self._pedir(apartamento="1502", items=[])
        cambiar.assert_called_once_with(pedido, "1502")
        self.assertEqual(accion, "respuesta")
        self.assertIn("*1502*", texto)
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))

    def test_si_el_pedido_ya_salio_lo_toma_una_persona(self):
        pedido = SimpleNamespace(pk=8)
        with mock.patch.object(services, "pedido_del_dia", return_value=pedido), \
             mock.patch.object(services, "cambiar_destino", side_effect=ValidationError("ya salió")), \
             mock.patch.object(respuestas, "texto_estado_pedido", return_value="En camino"):
            accion, _ = self._pedir(apartamento="1502", items=[])
        self.assertEqual(accion, "traspaso")
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.ESPERA_HUMANO)

    def test_un_apartamento_suelto_no_es_un_billete(self):
        self.assertIsNone(intenciones.detectar_monto_suelto("1424"))
        self.assertEqual(intenciones.detectar_monto_suelto("20 mil"), 20000)
        self.assertEqual(intenciones.detectar_monto_suelto("50.000"), 50000)


class RescatarDelCatalogoTests(SimpleTestCase):
    CATALOGO = [
        {"nombre": "Menú 1", "precio": Decimal("14000"), "producto_id": 21},
        {"nombre": "Huevo tibio", "precio": Decimal("3000"), "producto_id": 30, "adicional": True},
    ]

    def test_lo_que_la_ia_descarto_y_si_hay_pasa_a_ser_un_item(self):
        for dicho, texto, cantidad in (
            ("huevo tibio", "un huevo tibio", 1),
            ("Huevos Tibios", "me regalas 2 huevos tibios", 2),
            ("huevos tibios", "huevos tibios porfa", 1),
        ):
            items, faltantes = services._rescatar_del_catalogo(
                {"items": [], "no_disponibles": [dicho]}, self.CATALOGO, texto
            )
            self.assertEqual(
                items, [{"nombre_catalogo": "Huevo tibio", "cantidad": cantidad, "observaciones": ""}]
            )
            self.assertEqual(faltantes, [])

    def test_lo_que_no_esta_se_sigue_avisando(self):
        items, faltantes = services._rescatar_del_catalogo(
            {"items": [], "no_disponibles": ["huevo frito", "pizza"]}, self.CATALOGO, "huevo frito y pizza"
        )
        self.assertEqual(items, [])
        self.assertEqual(faltantes, ["huevo frito", "pizza"])

    def test_no_duplica_lo_que_la_ia_ya_resolvio(self):
        ya = {"nombre_catalogo": "Huevo tibio", "cantidad": 2, "observaciones": ""}
        items, _ = services._rescatar_del_catalogo(
            {"items": [ya], "no_disponibles": ["huevo tibio"]}, self.CATALOGO, "2 huevos tibios"
        )
        self.assertEqual(items, [ya])

    def test_el_prompt_ya_no_pone_el_huevo_tibio_de_ejemplo_de_lo_que_no_hay(self):
        prompt = ia._system_prompt(candidatos=self.CATALOGO, contexto="")
        self.assertNotIn("huevo tibio", prompt)
        self.assertIn("Si pide SOLO el adicional", prompt)
        self.assertIn("a dónde llevar el pedido", prompt)


class QuienEscribeTests(TestCase):
    def test_el_nombre_de_perfil_sale_del_webhook(self):
        for datos in ({"notifyName": " Ana  María "}, {"pushName": "Ana María"}, {"Info": {"PushName": "Ana María"}}):
            self.assertEqual(services._nombre_perfil({"_data": datos}), "Ana María")
        self.assertEqual(services._nombre_perfil({}), "")

    def test_el_nombre_del_personal_manda_sobre_el_perfil(self):
        Conversacion.objects.create(numero="573001112233", nombre_perfil="🌸 Anita")
        conv = services.nombrar_contacto(numero="3001112233", nombre="  Ana  (hija) ")
        self.assertEqual(conv.nombre_quien_escribe, "Ana (hija)")
        conv = services.nombrar_contacto(numero="3001112233", nombre="")
        self.assertEqual(conv.nombre_quien_escribe, "🌸 Anita")

    def test_etiqueta_junta_cliente_y_contacto(self):
        cliente = SimpleNamespace(nombre_o_referencia="1424")
        with mock.patch.object(Conversacion, "cliente", new_callable=mock.PropertyMock, return_value=cliente):
            self.assertEqual(Conversacion(nombre_perfil="Ana").etiqueta, "1424 · Ana")
            self.assertEqual(Conversacion(nombre_perfil="1424").etiqueta, "1424")
            self.assertEqual(Conversacion().etiqueta, "1424")
        self.assertEqual(Conversacion(nombre_perfil="Ana").etiqueta, "Ana")
        self.assertEqual(Conversacion().etiqueta, "")

    def test_el_traspaso_avisa_con_el_nombre(self):
        conv = Conversacion.objects.create(numero="573001112233", nombre_perfil="Ana")
        with mock.patch.object(services, "notificar_traspaso_whatsapp") as notificar, \
             mock.patch.object(services, "encolar_envio"), \
             self.captureOnCommitCallbacks(execute=True):
            services.traspasar_a_humano(conversacion=conv, motivo="Pidió asesor.")
        self.assertEqual(notificar.call_args.kwargs["nombre"], "Ana")


class BotApagadoTests(TestCase):
    def _evento(self, wamid="w1"):
        return EventoWhatsApp.objects.create(
            wamid=wamid, numero="573001112233", tipo_mensaje=EventoWhatsApp.TipoMensaje.TEXT,
            texto="quiero un almuerzo",
        )

    def _procesar(self, evento):
        with mock.patch.object(services, "emparejar_cliente", return_value=None), \
             mock.patch.object(services, "encolar_envio") as enc, \
             mock.patch.object(services, "_responder_automatico", return_value="respuesta") as responder, \
             mock.patch.object(services, "notificar_mensaje_bot_apagado") as notificar, \
             self.captureOnCommitCallbacks(execute=True):
            accion = services.procesar_evento(evento=evento)
        return accion, enc, responder, notificar

    def test_sin_ajuste_guardado_esta_encendido(self):
        self.assertTrue(services.bot_encendido())
        self.assertTrue(AjusteBot.actual().activo)
        self.assertFalse(AjusteBot.objects.exists())

    def test_encendido_responde_como_siempre(self):
        accion, _, responder, notificar = self._procesar(self._evento())
        self.assertEqual(accion, "respuesta")
        responder.assert_called_once()
        notificar.assert_not_called()

    def test_apagado_no_responde_y_avisa_al_personal(self):
        services.cambiar_estado_bot(activo=False, usuario_id=3)
        evento = self._evento()
        accion, enc, responder, notificar = self._procesar(evento)
        self.assertEqual(accion, "nada")
        enc.assert_not_called()
        responder.assert_not_called()
        notificar.assert_called_once_with(numero="573001112233", nombre="")
        evento.refresh_from_db()
        self.assertTrue(evento.procesado)  # al encender no se responde lo viejo

    def test_apagado_con_una_persona_atendiendo_no_repite_el_aviso(self):
        services.cambiar_estado_bot(activo=False)
        Conversacion.objects.create(numero="573001112233", estado=Conversacion.Estado.ESPERA_HUMANO)
        _, _, _, notificar = self._procesar(self._evento())
        notificar.assert_not_called()

    def test_al_encender_vuelve_a_responder(self):
        services.cambiar_estado_bot(activo=False)
        services.cambiar_estado_bot(activo=True)
        accion, _, responder, _ = self._procesar(self._evento())
        self.assertEqual(accion, "respuesta")
        responder.assert_called_once()

    def test_apagado_el_worker_no_manda_nada_automatico(self):
        services.cambiar_estado_bot(activo=False)
        with mock.patch.object(services, "expirar_borradores_estancados") as expirar, \
             mock.patch.object(services, "recordar_borradores_estancados") as seguir, \
             mock.patch.object(services, "recordar_comprobantes_pendientes") as comprobantes, \
             mock.patch.object(services, "reactivar_conversaciones_olvidadas") as reactivar, \
             mock.patch("apps.whatsapp_bot.recordatorios.enviar_recordatorios_automaticos") as saldos, \
             mock.patch.object(services, "procesar_envios_pendientes", return_value={"enviados": 0}) as envios:
            call_command("wa_worker", "--una-vez")
        for automatico in (expirar, seguir, comprobantes, reactivar, saldos):
            automatico.assert_not_called()
        envios.assert_called_once()  # las respuestas del personal sí salen


class InterruptorBotVistaTests(TestCase):
    def _usuario(self, rol):
        return Usuario.objects.create_user(username=f"u{rol}", password="x", rol=rol)

    def test_gestion_apaga_y_enciende(self):
        admin = self._usuario(Usuario.Rol.ADMINISTRADOR)
        self.client.force_login(admin)
        url = reverse("whatsapp:bot_interruptor")
        respuesta = self.client.post(url, {"activo": "0"})
        self.assertRedirects(respuesta, reverse("whatsapp:metricas"), fetch_redirect_response=False)
        self.assertFalse(services.bot_encendido())
        self.assertEqual(AjusteBot.actual().cambiado_por, admin)
        self.client.post(url, {"activo": "1"})
        self.assertTrue(services.bot_encendido())

    def test_cocina_no_puede_apagarlo(self):
        self.client.force_login(self._usuario(Usuario.Rol.COCINERO))
        self.client.post(reverse("whatsapp:bot_interruptor"), {"activo": "0"})
        self.assertTrue(services.bot_encendido())

    def test_solo_por_post(self):
        self.client.force_login(self._usuario(Usuario.Rol.ADMINISTRADOR))
        self.assertEqual(self.client.get(reverse("whatsapp:bot_interruptor")).status_code, 405)

    def test_guardar_el_nombre_del_contacto(self):
        self.client.force_login(self._usuario(Usuario.Rol.ADMINISTRADOR))
        self.client.post(reverse("whatsapp:conversacion_contacto"), {"numero": "573001112233", "nombre": "Ana"})
        self.assertEqual(Conversacion.objects.get(numero="573001112233").nombre_contacto, "Ana")

    def test_el_interruptor_se_ve_en_metricas(self):
        self.client.force_login(self._usuario(Usuario.Rol.ADMINISTRADOR))
        with mock.patch.object(services, "metricas_periodo", return_value={}), \
             mock.patch.object(services, "pedidos_bot_por_medio_pago", return_value=[]), \
             mock.patch("apps.notificaciones.context_processors.Notificacion.objects"):
            self.assertContains(self.client.get(reverse("whatsapp:metricas")), "Apagar el bot")
            services.cambiar_estado_bot(activo=False)
            self.assertContains(self.client.get(reverse("whatsapp:metricas")), "Encender el bot")


class BandejaSinSopaTests(TestCase):
    """«Menú 1 sin sopa», sin fruta ni huevo a cambio, se cobra como bandeja."""

    MENU_1 = {"nombre": "Menú 1", "precio": Decimal("14000"), "producto_id": 21, "contenido": "pechuga, arroz"}
    MENU_2 = {"nombre": "Menú 2", "precio": Decimal("14000"), "producto_id": 22, "contenido": "carne, arroz"}
    BANDEJA = {"nombre": "Bandeja", "precio": Decimal("11000"), "producto_id": 40, "adicional": True}

    def _resolver(self, *items, texto="", catalogo=None):
        catalogo = [self.MENU_1, self.MENU_2, self.BANDEJA] if catalogo is None else catalogo
        ia_items = [{"nombre_catalogo": n, "cantidad": c, "observaciones": o} for n, c, o in items]
        return services._resolver_items(ia_items, catalogo, texto=texto)[0]

    def test_sin_sopa_es_bandeja_y_se_cobra_a_su_precio(self):
        for nota in ("sin sopa", "Sin la sopa", "no quiero sopa", "quítale la sopa", "la sopa no"):
            item = self._resolver(("Menú 1", 1, nota), texto=f"me regalas un menú 1 {nota}")[0]
            self.assertEqual(
                (item["nombre"], item["producto_id"], item["precio_unitario"]),
                ("Bandeja", 40, "11000"), nota,
            )
            self.assertEqual(item["observaciones"], f"Menú 1: {nota}")
            self.assertEqual(item["bandeja_de"], "Menú 1")

    def test_con_fruta_o_huevo_a_cambio_sigue_siendo_el_menu(self):
        for nota in ("sin sopa con fruta", "cambiar la sopa por huevo", "sin sopa, con un huevo", "con sopa", ""):
            item = self._resolver(("Menú 1", 1, nota), texto=f"un menú 1 {nota}")[0]
            self.assertEqual((item["nombre"], item["precio_unitario"]), ("Menú 1", "14000"), nota)

    def test_no_me_cambien_la_sopa_sigue_siendo_el_menu(self):
        item = self._resolver(("Menú 1", 1, "no me cambien la sopa"))[0]
        self.assertEqual(item["nombre"], "Menú 1")

    def test_si_la_ia_no_anoto_la_sopa_se_lee_el_mensaje(self):
        item = self._resolver(("Menú 1", 2, ""), texto="me regalas 2 menú 1 pero sin sopa")[0]
        self.assertEqual((item["nombre"], item["cantidad"]), ("Bandeja", 2))
        self.assertEqual(item["observaciones"], "Menú 1: sin sopa")

    def test_cada_item_se_lee_por_su_nota(self):
        items = self._resolver(
            ("Menú 1", 1, "con sopa"), ("Menú 2", 1, "sin sopa"),
            texto="un menú 1 con sopa y un menú 2 sin sopa",
        )
        self.assertEqual([i["nombre"] for i in items], ["Menú 1", "Bandeja"])
        self.assertEqual(items[1]["observaciones"], "Menú 2: sin sopa")

    def test_la_bandeja_del_mismo_numero_gana_a_la_general(self):
        bandeja_2 = {"nombre": "Bandeja 2", "precio": Decimal("12000"), "producto_id": 42}
        catalogo = [self.MENU_1, self.MENU_2, self.BANDEJA, bandeja_2]
        self.assertEqual(self._resolver(("Menú 2", 1, "sin sopa"), catalogo=catalogo)[0]["nombre"], "Bandeja 2")
        self.assertEqual(self._resolver(("Menú 1", 1, "sin sopa"), catalogo=catalogo)[0]["nombre"], "Bandeja")

    def test_sin_bandeja_a_la_venta_o_con_varias_no_se_inventa(self):
        solo_menu = [self.MENU_1]
        self.assertEqual(self._resolver(("Menú 1", 1, "sin sopa"), catalogo=solo_menu)[0]["nombre"], "Menú 1")
        dos = [self.MENU_1, self.BANDEJA, {**self.BANDEJA, "nombre": "Bandeja grande", "producto_id": 41}]
        self.assertEqual(self._resolver(("Menú 1", 1, "sin sopa"), catalogo=dos)[0]["nombre"], "Menú 1")

    def test_otros_productos_sin_sopa_no_cambian(self):
        especial = {"nombre": "Pechuga asada", "precio": Decimal("18000"), "producto_id": 50, "especial": True}
        catalogo = [especial, self.BANDEJA]
        self.assertEqual(self._resolver(("Pechuga asada", 1, "sin sopa"), catalogo=catalogo)[0]["nombre"], "Pechuga asada")

    def _flujo(self, *pasos):
        conv = Conversacion.objects.create(numero="573001112233", cliente_id=5)
        catalogo = [self.MENU_1, self.BANDEJA]
        borrador = None
        for items, texto in pasos:
            datos = {
                "intencion": "pedido", "apartamento": "", "pago_metodo": "nequi",
                "pago_valor": -1, "pago_referencia": "",
                "items": [{"nombre_catalogo": n, "cantidad": c, "observaciones": o} for n, c, o in items],
            }
            with mock.patch.object(services, "catalogo_vigente", return_value=catalogo), \
                 mock.patch.object(services, "metodos_pago_bot", return_value=METODOS), \
                 mock.patch.object(services, "saldo_por_recordar", return_value=Decimal("0")), \
                 mock.patch.object(services, "carga_a_cuenta", return_value=False), \
                 mock.patch.object(services, "_aplicar_precio_acordado"), \
                 mock.patch.object(services, "encolar_envio"):
                services._procesar_intencion_pedido(conversacion=conv, datos=datos, borrador=borrador, texto=texto)
            borrador = services.obtener_borrador_abierto(conv)
        return {i["nombre"]: i["cantidad"] for i in borrador.items}, borrador

    def test_mejor_sin_sopa_reemplaza_el_menu_y_no_cobra_los_dos(self):
        items, borrador = self._flujo(
            ([("Menú 1", 1, "")], "un menú 1"),
            ([("Menú 1", 1, "sin sopa")], "mejor sin sopa"),
        )
        self.assertEqual(items, {"Bandeja": 1})
        self.assertEqual(borrador.total, Decimal("11000"))

    def test_mejor_con_sopa_vuelve_al_menu(self):
        items, _ = self._flujo(
            ([("Menú 1", 1, "sin sopa")], "un menú 1 sin sopa"),
            ([("Menú 1", 1, "con sopa")], "mejor con sopa"),
        )
        self.assertEqual(items, {"Menú 1": 1})

    def test_uno_de_dos_sin_sopa_descuenta_solo_ese(self):
        items, _ = self._flujo(
            ([("Menú 1", 2, "")], "dos menú 1"),
            ([("Menú 1", 1, "sin sopa")], "uno sin sopa"),
        )
        self.assertEqual(items, {"Menú 1": 1, "Bandeja": 1})


class AclararConjuntoTests(TestCase):
    """«818» y «Roble 818» son clientes distintos: si un número nuevo escribe
    solo «818», se le pregunta de cuál es para no cargarlo a la cuenta de otro."""

    def setUp(self):
        self.conv = Conversacion.objects.create(
            numero="573001112233", estado=Conversacion.Estado.PIDIENDO_APARTAMENTO
        )
        self.borrador = BorradorPedido.objects.create(
            conversacion=self.conv, estado=BorradorPedido.Estado.ESPERANDO_APARTAMENTO,
            items=[{"producto_id": 21, "nombre": "Menú 1", "cantidad": 1, "precio_unitario": "14000", "observaciones": ""}],
        )
        self.clientes = [SimpleNamespace(pk=1, nombre_o_referencia="818"), SimpleNamespace(pk=2, nombre_o_referencia="Roble 818")]
        for nombre, valor in (
            ("metodos_pago_bot", METODOS), ("saldo_por_recordar", Decimal("0")),
            ("carga_a_cuenta", False), ("emparejar_cliente", None), ("_aplicar_precio_acordado", None),
        ):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)
        parche = mock.patch.object(services, "_clientes_mismo_numero", side_effect=lambda r: self.clientes)
        parche.start()
        self.addCleanup(parche.stop)

    def _responder(self, texto):
        cliente = SimpleNamespace(pk=99)
        with mock.patch.object(services, "encolar_envio") as enc, \
             mock.patch.object(services, "identificar_o_crear_cliente", return_value=cliente) as identificar:
            services._procesar_respuesta_apartamento(conversacion=self.conv, texto=texto)
        self.borrador = BorradorPedido.objects.get(pk=self.borrador.pk)
        return enc.call_args.kwargs["texto"], identificar

    def test_el_numero_solo_pregunta_sin_mostrar_otros_clientes(self):
        texto, identificar = self._responder("818")
        identificar.assert_not_called()
        self.assertIn("en más de un conjunto", texto)
        self.assertNotIn("Roble 818»", texto.replace("(ej: Roble 818)", ""))
        self.assertIsNone(self.borrador.cliente_id)

    def test_responder_el_conjunto_elige_ese_cliente(self):
        for respuesta in ("roble", "Roble 818"):
            self.borrador.observaciones = f"{services.PREFIJO_APTO_POR_ACLARAR}818"
            self.borrador.save()
            _, identificar = self._responder(respuesta)
            self.assertEqual(identificar.call_args.kwargs["referencia"], "Roble 818")

    def test_repetir_el_numero_se_le_cree_y_no_vuelve_a_preguntar(self):
        self._responder("818")
        _, identificar = self._responder("818")
        self.assertEqual(identificar.call_args.kwargs["referencia"], "818")
        self.assertEqual(services._apto_por_aclarar(self.borrador), "")

    def test_sin_otro_conjunto_no_pregunta(self):
        self.clientes = [SimpleNamespace(pk=1, nombre_o_referencia="818")]
        _, identificar = self._responder("818")
        identificar.assert_called_once()

    def test_numero_que_nadie_tiene_no_pregunta(self):
        self.clientes = []
        _, identificar = self._responder("1502")
        identificar.assert_called_once()

    def test_escribir_el_conjunto_de_una_no_pregunta(self):
        self.assertFalse(services._debe_aclarar_conjunto(self.conv, self.borrador, "Roble 818"))

    def test_telefono_registrado_no_pregunta(self):
        with mock.patch.object(services, "emparejar_cliente", return_value=SimpleNamespace(pk=1)):
            self.assertFalse(services._debe_aclarar_conjunto(self.conv, self.borrador, "818"))


class BandejaMenuNumeradaTests(TestCase):
    """Los productos reales: «Bandeja menu 1» y «Bandeja menu 2»."""

    MENU_1 = {"nombre": "Menú 1", "precio": Decimal("14000"), "producto_id": 21}
    MENU_2 = {"nombre": "Menú 2", "precio": Decimal("14000"), "producto_id": 22}
    BANDEJA_1 = {"nombre": "Bandeja menu 1", "precio": Decimal("11000"), "producto_id": 41}
    BANDEJA_2 = {"nombre": "Bandeja menu 2", "precio": Decimal("11000"), "producto_id": 42}
    CATALOGO = [MENU_1, MENU_2, BANDEJA_1, BANDEJA_2]

    def _resolver(self, *items, texto=""):
        ia_items = [{"nombre_catalogo": n, "cantidad": c, "observaciones": o} for n, c, o in items]
        return services._resolver_items(ia_items, self.CATALOGO, texto=texto)[0]

    def test_cada_menu_pasa_a_su_bandeja(self):
        for menu, bandeja, producto in (("Menú 1", "Bandeja menu 1", 41), ("Menú 2", "Bandeja menu 2", 42)):
            item = self._resolver((menu, 1, "sin sopa"), texto=f"me regalas un {menu} pero sin sopa")[0]
            self.assertEqual((item["nombre"], item["producto_id"]), (bandeja, producto))
            self.assertEqual(item["observaciones"], "sin sopa")
            self.assertEqual(item["bandeja_de"], menu)

    def test_con_fruta_sigue_siendo_el_menu(self):
        self.assertEqual(self._resolver(("Menú 1", 1, "sin sopa, con fruta"))[0]["nombre"], "Menú 1")

    def test_si_la_ia_elige_la_bandeja_igual_reemplaza_el_menu(self):
        item = self._resolver(("Bandeja menu 1", 1, ""), texto="mejor la bandeja del menú 1")[0]
        self.assertEqual(item["bandeja_de"], "Menú 1")
        actuales = {"Menú 1": {"nombre": "Menú 1", "cantidad": 1}}
        services._quitar_lo_reemplazado(actuales, [item])
        self.assertEqual(actuales, {})

    def _precio_con_acuerdo(self, producto_id, precio):
        cliente = SimpleNamespace(pk=5, tiene_acuerdo=True, precio_menu_acordado=None)
        borrador = SimpleNamespace(items=[{"producto_id": producto_id, "precio_unitario": precio}])
        vigentes = {21: Decimal("12000"), 41: Decimal("10000")}
        with mock.patch.object(services, "Cliente") as clientes, \
             mock.patch.object(services, "precios_con_acuerdo", return_value=vigentes):
            clientes.objects.filter.return_value.first.return_value = cliente
            _APLICAR_PRECIO_ORIGINAL(borrador, 5)
        return Decimal(borrador.items[0]["precio_unitario"])

    def test_con_acuerdo_menu_y_bandeja_valen_el_precio_rebajado(self):
        self.assertEqual(self._precio_con_acuerdo(41, "12000"), Decimal("10000"))
        self.assertEqual(self._precio_con_acuerdo(21, "14000"), Decimal("12000"))


class ConsultaPorPedidoTests(TestCase):
    """Casos reales: preguntaban por el almuerzo del hijo y el bot mandaba el menú."""

    REALES = (
        "Me dice mi hijo que no le ha llegado el almuerzo",
        "hola sera que depronto ya le llevan el almuerzo a mi hijo, gracias",
    )

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001112233", cliente_id=5)
        for nombre, valor in (
            ("respondio_recordatorio", False), ("franja_complementaria_mencionada", None),
            ("franja_de_imagen_mencionada", None), ("_responder_billete_tras_confirmar", False),
            ("_responder_pedido_ya_tomado", False),
        ):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)

    def _responder(self, texto, pedido=None, *, con_ia=False):
        with mock.patch.object(services, "pedido_del_dia", return_value=pedido), \
             mock.patch.object(services, "encolar_envio") as enc, \
             mock.patch.object(services, "_responder_menu") as menu, \
             mock.patch.object(services, "traspasar_a_humano") as traspaso, \
             mock.patch.object(services, "_responder_con_ia", return_value="ia") as con_la_ia, \
             mock.patch.object(ia, "ia_habilitada", return_value=con_ia):
            accion = services._responder_automatico(conversacion=self.conv, texto=texto)
        return SimpleNamespace(accion=accion, enc=enc, menu=menu, traspaso=traspaso, ia=con_la_ia)

    def test_se_reconocen_las_formas_de_preguntar(self):
        for texto in (*self.REALES,
                      "todavía no me llega el pedido", "no nos han traído nada",
                      "cuándo le traen el desayuno", "ya me lo traen?", "será que ya viene"):
            self.assertTrue(intenciones.consulta_por_entrega(texto), texto)
            self.assertEqual(intenciones.detectar_intencion(texto), intenciones.ESTADO_PEDIDO, texto)

    def test_no_se_confunde_con_otras_cosas(self):
        for texto in ("quiero un almuerzo", "menú de hoy", "no quiero sopa", "ya me mandan el menú",
                      "ya me mandan otro almuerzo", "a qué hora abren", "no tengo sencillo"):
            self.assertFalse(intenciones.consulta_por_entrega(texto), texto)

    def test_con_pedido_de_hoy_dice_como_va_y_no_manda_el_menu(self):
        pedido = SimpleNamespace(pk=8, estado=Pedido.Estado.EN_PREPARACION)
        with mock.patch.object(respuestas, "texto_estado_pedido", return_value="Va en preparación"):
            for texto in self.REALES:
                r = self._responder(texto, pedido)
                self.assertEqual(r.accion, "respuesta", texto)
                r.menu.assert_not_called()
                self.assertEqual(r.enc.call_args.kwargs["texto"], "Va en preparación")

    def test_sin_pedido_lo_toma_una_persona_con_el_mensaje(self):
        for texto in self.REALES:
            r = self._responder(texto, None)
            self.assertEqual(r.accion, "traspaso", texto)
            r.menu.assert_not_called()
            self.assertIn(texto[:40], r.traspaso.call_args.kwargs["motivo"])

    def test_dice_que_no_llego_y_figura_entregado_lo_toma_una_persona(self):
        r = self._responder(self.REALES[0], SimpleNamespace(pk=8, estado=Pedido.Estado.ENTREGADO))
        self.assertEqual(r.accion, "traspaso")
        self.assertIn("#8", r.traspaso.call_args.kwargs["motivo"])

    def test_preguntar_si_ya_viene_con_pedido_entregado_solo_informa(self):
        with mock.patch.object(respuestas, "texto_estado_pedido", return_value="Figura entregado"):
            r = self._responder("ya viene mi almuerzo?", SimpleNamespace(pk=8, estado=Pedido.Estado.ENTREGADO))
        self.assertEqual(r.accion, "respuesta")
        r.traspaso.assert_not_called()

    def test_con_cantidad_y_sin_reclamo_puede_ser_un_pedido(self):
        r = self._responder("ya me traen 2 almuerzos", None, con_ia=True)
        self.assertEqual(r.accion, "ia")
        r.traspaso.assert_not_called()

    def test_el_menu_a_secas_sigue_llegando_sin_gastar_ia(self):
        for texto in ("menú", "hola, me pasas el menú por favor", "qué hay de almuerzo hoy", "almuerzo"):
            self.assertTrue(intenciones.solo_pide_menu(texto), texto)
            self.assertFalse(services._trae_algo_mas(intenciones.MENU, texto), texto)

    def test_pregunta_por_el_menu_a_media_pregunta(self):
        for texto in ("Donde veo el menú?", "Discúlpeme es que no sé cuál es el menú 1 ni el 2",
                      "Cuál es el menú ???", "No sé cuál es el menú 1 ni cuál es menú 2",
                      "¿qué trae el menú 2?", "cuál es el menú", "me pasas el menú", "el menú 1 qué tiene",
                      "no me ha llegado el menú"):
            self.assertTrue(intenciones.pregunta_por_el_menu(texto), texto)
        # Son respuestas a «¿cuál quieres?» o «¿menú o especial?», no preguntas.
        for texto in ("el menú 1", "menú 2", "el menú", "menu", "el especial", "la rellena",
                      "el 1 por favor", "2"):
            self.assertFalse(intenciones.pregunta_por_el_menu(texto), texto)

    def test_otras_frases_con_almuerzo_las_lee_la_ia(self):
        with mock.patch.object(services, "ia") as modulo_ia:
            modulo_ia.ia_habilitada.return_value = True
            self.assertTrue(services._trae_algo_mas(intenciones.MENU, "qué pasó con la comida de mi mamá"))

    def test_si_la_ia_dice_que_es_consulta_no_manda_el_menu(self):
        datos = {"intencion": "consultar_pedido", "items": [], "fuera_de_horario": [], "cambios_no_permitidos": []}
        texto = "qué pasó con la comida de mi mamá"
        with mock.patch.object(services, "catalogo_vigente", return_value=[]), \
             mock.patch.object(services, "opciones_otro_horario", return_value=[]), \
             mock.patch.object(services, "franja_abierta_sin_productos", return_value=None), \
             mock.patch.object(services, "pedido_del_dia", return_value=None), \
             mock.patch.object(ia, "interpretar_mensaje", return_value=datos), \
             mock.patch.object(services, "_registrar_llamada_ia"), \
             mock.patch.object(services, "_responder_menu") as menu, \
             mock.patch.object(services, "traspasar_a_humano") as traspaso:
            accion = services._responder_con_ia(
                conversacion=self.conv, texto=texto, respaldo=intenciones.MENU,
            )
        self.assertEqual(accion, "traspaso")
        menu.assert_not_called()
        traspaso.assert_called_once()

    def test_el_esquema_de_la_ia_permite_la_consulta(self):
        self.assertIn("consultar_pedido", ia.ESQUEMA_INTERPRETACION["properties"]["intencion"]["enum"])
        self.assertIn("consultar_pedido", ia._system_prompt(candidatos=[], contexto=""))


class MenuMixtoTests(SimpleTestCase):
    """«Menú mixto» = los dos principios: solo una nota, al precio del menú."""

    CATALOGO = [
        {"nombre": "Menú 1", "precio": Decimal("14000"), "producto_id": 21},
        {"nombre": "Menú 2", "precio": Decimal("14000"), "producto_id": 22},
        {"nombre": "Bandeja menu 1", "precio": Decimal("12000"), "producto_id": 41},
    ]
    NOTA = intenciones.NOTA_MIXTO

    def _resolver(self, *items, texto=""):
        ia_items = [{"nombre_catalogo": n, "cantidad": c, "observaciones": o} for n, c, o in items]
        return services._resolver_items(ia_items, self.CATALOGO, texto=texto)[0]

    def test_formas_de_decirlo(self):
        for texto in ("un menú mixto", "MIXTO", "quiero mixta", "2 menus mixtos", "con los dos principios"):
            self.assertTrue(intenciones.pide_mixto(texto), texto)
        for texto in ("un menú 1", "sin sopa", "dos almuerzos"):
            self.assertFalse(intenciones.pide_mixto(texto), texto)

    def test_queda_en_la_nota_y_al_precio_del_menu(self):
        item = self._resolver(("Menú 1", 1, "mixto"), texto="un menú mixto")[0]
        self.assertEqual((item["nombre"], item["precio_unitario"]), ("Menú 1", "14000"))
        self.assertEqual(item["observaciones"], self.NOTA)

    def test_conserva_lo_demas_de_la_nota(self):
        item = self._resolver(("Menú 2", 1, "menú mixto, sin cebolla"), texto="un menú 2 mixto sin cebolla")[0]
        self.assertEqual((item["nombre"], item["observaciones"]), ("Menú 2", f"{self.NOTA}, sin cebolla"))

    def test_si_la_ia_no_lo_anoto_se_lee_del_mensaje(self):
        item = self._resolver(("Menú 1", 2, ""), texto="me regalas 2 menús mixtos")[0]
        self.assertEqual((item["cantidad"], item["observaciones"]), (2, self.NOTA))

    def test_si_la_ia_lo_pone_como_producto_va_al_primer_menu(self):
        item = self._resolver(("Menú mixto", 1, ""), texto="un menú mixto")[0]
        self.assertEqual((item["nombre"], item["observaciones"]), ("Menú 1", self.NOTA))

    def test_si_la_ia_dice_que_no_lo_hay_igual_se_toma(self):
        items, faltantes = services._rescatar_del_catalogo(
            {"items": [], "no_disponibles": ["menú mixto"]}, self.CATALOGO, "me regalas 2 menús mixtos"
        )
        self.assertEqual(faltantes, [])
        self.assertEqual((items[0]["nombre_catalogo"], items[0]["cantidad"]), ("Menú 1", 2))

    def test_con_dos_menus_solo_al_que_le_toca(self):
        items = self._resolver(("Menú 1", 1, "mixto"), ("Menú 2", 1, ""), texto="un mixto y un menú 2")
        self.assertEqual([i["observaciones"] for i in items], [self.NOTA, ""])

    def test_mixto_sin_sopa_es_bandeja_con_la_nota(self):
        item = self._resolver(("Menú 1", 1, "mixto sin sopa"), texto="un menú 1 mixto sin sopa")[0]
        self.assertEqual(item["nombre"], "Bandeja menu 1")
        self.assertEqual(item["observaciones"], f"{self.NOTA}, sin sopa")

    def test_sin_menus_a_la_venta_no_se_inventa(self):
        items, faltantes = services._resolver_items(
            [{"nombre_catalogo": "Menú mixto", "cantidad": 1, "observaciones": ""}],
            [{"nombre": "Hamburguesa", "precio": Decimal("15000"), "producto_id": 9}], texto="un mixto",
        )
        self.assertEqual((items, faltantes), ([], ["Menú mixto"]))


class ComprobanteEnArchivoTests(TestCase):
    """Algunos clientes pagan y mandan el comprobante como archivo (PDF)."""

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001112233", cliente_id=5)
        parche = mock.patch.object(Conversacion, "etiqueta", new_callable=mock.PropertyMock, return_value="1424")
        parche.start()
        self.addCleanup(parche.stop)
        self.pedido = SimpleNamespace(pk=8, metodo_pago_id=2)

    def _evento(self, wamid="d1"):
        return EventoWhatsApp.objects.create(
            wamid=wamid, numero=self.conv.numero, tipo_mensaje=EventoWhatsApp.TipoMensaje.DOCUMENT,
        )

    def _procesar(self, pedido, evento=None):
        with mock.patch.object(services, "emparejar_cliente", return_value=None), \
             mock.patch.object(services, "_pedido_con_saldo", return_value=pedido), \
             mock.patch.object(services, "encolar_envio") as enc, \
             mock.patch.object(services, "_avisar_privacidad_si_falta"), \
             mock.patch.object(services, "_registrar_mensaje_para_limite", return_value=False), \
             mock.patch.object(services, "notificar_pago_reportado") as pago, \
             mock.patch.object(services, "notificar_imagen_whatsapp") as aviso, \
             self.captureOnCommitCallbacks(execute=True):
            accion = services.procesar_evento(evento=evento or self._evento())
        return SimpleNamespace(accion=accion, texto=enc.call_args.kwargs["texto"], pago=pago, aviso=aviso)

    def test_con_pedido_por_pagar_queda_como_pago_reportado(self):
        r = self._procesar(self.pedido)
        reportado = PagoReportado.objects.get()
        self.assertEqual((reportado.pedido_id, reportado.mensaje_cliente), (8, services.TEXTO_COMPROBANTE_ARCHIVO))
        self.assertTrue(reportado.es_comprobante_imagen)
        r.pago.assert_called_once()
        self.assertIn("Recibí tu archivo", r.texto)
        self.assertNotIn("#", r.texto)
        self.assertNotIn("no puedo", r.texto)

    def test_un_segundo_archivo_no_duplica_el_pago(self):
        self._procesar(self.pedido)
        r = self._procesar(self.pedido, self._evento("d2"))
        self.assertEqual(PagoReportado.objects.count(), 1)
        r.aviso.assert_called_once_with(numero=self.conv.numero, nombre="1424", adjunto="archivo")

    def test_sin_pedido_por_pagar_lo_revisa_una_persona(self):
        r = self._procesar(None)
        self.assertEqual(PagoReportado.objects.count(), 0)
        r.aviso.assert_called_once_with(numero=self.conv.numero, nombre="1424", adjunto="archivo")
        self.assertIn("Una persona lo va a revisar", r.texto)
        self.assertNotIn("no puedo", r.texto)

    def test_video_recibe_el_mensaje_nuevo_que_ofrece_la_nota_de_voz(self):
        texto = respuestas.texto_no_texto()
        self.assertIn("nota de voz", texto)
        self.assertNotIn("audios", texto)


class SinNumeroDePedidoTests(SimpleTestCase):
    """El número interno confundía: «#66» parecía que hubiera 66 pedidos en el día."""

    def _mensajes(self):
        p = SimpleNamespace(pk=66, total=Decimal("42000"))
        en_cocina = SimpleNamespace(pk=66, estado="recibido", fecha=datetime(2026, 11, 5, 12, 0))
        return [
            respuestas.texto_pedido_confirmado(p, destino="1502"),
            respuestas.texto_pedido_ya_registrado(p),
            respuestas.texto_correccion_anotada(p),
            respuestas.texto_destino_actualizado(p, "1502"),
            respuestas.texto_destino_actualizado(p, ""),
            respuestas.texto_entrega_actualizada(p, "A las 12:00 p. m."),
            respuestas.texto_pedido_en_camino(p),
            respuestas.texto_estado_pedido(SimpleNamespace(pk=66, estado="listo")),
            respuestas.texto_estado_pedido(SimpleNamespace(pk=66, estado="entregado")),
            respuestas.texto_estado_pedido(en_cocina, ahora=datetime(2026, 11, 5, 12, 5)),
            respuestas.texto_confirmar_cancelacion(p),
            respuestas.texto_pedido_confirmado_cancelado(p),
            respuestas.texto_cancelacion_desistida(p),
            respuestas.texto_pedido_ya_entregado(p),
            respuestas.texto_pago_confirmado(valor=Decimal("42000"), pedido_id=66),
            respuestas.texto_comprobante_imagen_recibido(p),
            respuestas.texto_recordatorio_comprobante(p, "Nequi"),
        ]

    def test_ningun_mensaje_al_cliente_trae_el_numero(self):
        for texto in self._mensajes():
            self.assertNotIn("#", texto, texto)
            self.assertNotIn("66", texto, texto)

    def test_el_codigo_de_respuestas_no_usa_el_numero(self):
        fuente = Path(respuestas.__file__).read_text(encoding="utf-8")
        self.assertNotIn("#{", fuente)


class TopeDeRecordatorioTests(TestCase):
    """Sin número en el texto, el tope y la espera se cuentan por fecha del pedido."""

    NUMERO = "573001112233"

    def _recordatorio(self, hace_minutos, numero=None):
        envio = Envio.objects.create(
            numero=numero or self.NUMERO,
            texto=respuestas.texto_recordatorio_comprobante(SimpleNamespace(pk=1), "Nequi"),
        )
        Envio.objects.filter(pk=envio.pk).update(creado_en=self.ahora - timedelta(minutes=hace_minutos))

    def setUp(self):
        self.ahora = timezone.now()
        self.desde = self.ahora - timedelta(hours=5)

    def _toca(self):
        return services._toca_recordar_comprobante(self.NUMERO, self.desde, self.ahora)

    def test_sin_recordatorios_toca(self):
        self.assertTrue(self._toca())

    def test_respeta_la_espera_entre_recordatorios(self):
        self._recordatorio(5)
        self.assertFalse(self._toca())

    def test_pasada_la_espera_toca_otra_vez(self):
        self._recordatorio(services.MINUTOS_ENTRE_RECORDATORIOS + 1)
        self.assertTrue(self._toca())

    def test_llega_al_tope_y_no_insiste_mas(self):
        for vuelta in range(services.MAX_RECORDATORIOS_COMPROBANTE):
            self._recordatorio(20 + vuelta)
        self.assertFalse(self._toca())

    def test_lo_de_antes_del_pedido_no_cuenta(self):
        for vuelta in range(services.MAX_RECORDATORIOS_COMPROBANTE):
            self._recordatorio(60 * 6 + vuelta)
        self.assertTrue(self._toca())

    def test_otro_numero_no_cuenta(self):
        for vuelta in range(services.MAX_RECORDATORIOS_COMPROBANTE):
            self._recordatorio(20 + vuelta, numero="573009998877")
        self.assertTrue(self._toca())

    def test_otros_mensajes_no_cuentan(self):
        Envio.objects.create(numero=self.NUMERO, texto="Tu pedido quedó confirmado")
        self.assertTrue(self._toca())

    def test_los_recordatorios_viejos_con_numero_tambien_cuentan(self):
        Envio.objects.create(
            numero=self.NUMERO,
            texto=f"Hola 👋 de tu pedido *#66*, ¿me regalas una foto o {respuestas.MARCA_RECORDATORIO_COMPROBANTE}?",
        )
        self.assertFalse(self._toca())


class AvisoDeEnvioTests(TestCase):
    """«Yo aviso cuando lo manden» y luego «ya lo pueden mandar»."""

    NUMERO = "573001112233"

    def setUp(self):
        self.conv = Conversacion.objects.create(numero=self.NUMERO, cliente_id=555)

    def _responder(self, texto, *, pedido=None, borrador=None):
        with mock.patch.object(services, "pedido_del_dia", return_value=pedido), \
             mock.patch.object(services, "obtener_borrador_abierto", return_value=borrador), \
             mock.patch.object(services, "esperar_aviso_del_cliente") as esperar, \
             mock.patch.object(services, "cliente_ya_aviso", return_value=pedido) as ya, \
             mock.patch.object(services, "encolar_envio") as enc:
            respondio = services._responder_aviso_de_envio(conversacion=self.conv, texto=texto)
        return respondio, esperar, ya, enc

    def _pedido(self, observaciones=""):
        return SimpleNamespace(pk=901, observaciones=observaciones, estado=Pedido.Estado.RECIBIDO)

    def test_frases_que_dejan_el_pedido_en_espera(self):
        for texto in ["yo aviso cuando lo manden", "Yo le aviso", "les aviso cuando me lo puedan traer",
                      "no me lo manden todavía", "no lo manden hasta que yo diga", "cuando yo avise lo mandan",
                      "Ya te confirmo para llevarlo", "Me guardas un menú 1\nYa te confirmo para llevarlo",
                      "me guardas un almuerzo", "te aviso a qué hora", "ya te confirmo",
                      "le confirmo para que me lo suban"]:
            self.assertTrue(intenciones.dice_que_avisa(texto), texto)

    def test_ya_te_confirmo_no_es_esperar_si_sigue_el_mensaje(self):
        for texto in ["ya te confirmo el pago", "te confirmo: 2 menús", "ya te confirmo el apartamento"]:
            self.assertFalse(intenciones.dice_que_avisa(texto), texto)

    def test_la_ia_no_marco_la_entrega_la_marca_el_codigo(self):
        """Caso real (19 nov): «Me guardas un menú 1 / Ya te confirmo para
        llevarlo» terminó en «En seguida te atiende una persona»."""
        texto = "Me guardas un menú 1\nYa te confirmo para llevarlo"
        item = {"nombre_catalogo": "Menú 1", "cantidad": 1}
        datos = services._entrega_cuando_avise({"intencion": "otro", "items": [item]}, texto)
        self.assertEqual(datos["intencion"], "pedido")
        self.assertEqual(datos["entrega_tipo"], services.AVISA)
        # Si la IA ya dijo otra hora, manda la IA.
        datos = services._entrega_cuando_avise({"intencion": "pedido", "entrega_tipo": "a_las",
                                                "entrega_hora": "13:00"}, texto)
        self.assertEqual(datos["entrega_tipo"], "a_las")
        # Sin frase de aviso, no se toca.
        datos = services._entrega_cuando_avise({"intencion": "otro", "items": [item]}, "un menú 1")
        self.assertEqual(datos["intencion"], "otro")

    def test_la_ia_devolvio_otro_sin_items_se_le_pregunta_solo_el_pedido(self):
        """Respuesta real de la IA en producción (LlamadaIA 789): «otro», items []."""
        texto = "Me guardas un menú 1\nYa te confirmo para llevarlo"
        vacio = {"intencion": "otro", "items": [], "dudas": [], "entrega_tipo": "", "entrega_hora": ""}
        pedido = {"intencion": "pedido", "items": [{"nombre_catalogo": "Menú 1", "cantidad": 1}],
                  "dudas": [], "entrega_tipo": "", "entrega_hora": ""}
        with mock.patch.object(ia, "interpretar_mensaje", side_effect=[vacio, pedido]) as interpretar, \
             mock.patch.object(services, "catalogo_vigente", return_value=[{"nombre": "Menú 1", "producto_id": 1}]), \
             mock.patch.object(services, "opciones_otro_horario", return_value=[]), \
             mock.patch.object(services, "obtener_borrador_abierto", return_value=None), \
             mock.patch.object(services, "_contexto_pedido_del_dia", return_value=""), \
             mock.patch.object(services, "franjas_sin_sopa", return_value=[]), \
             mock.patch.object(services, "_procesar_intencion_pedido", return_value="respuesta") as procesar, \
             mock.patch.object(services, "traspasar_a_humano") as traspaso:
            services._responder_con_ia(conversacion=self.conv, texto=texto, pedido_claro=True)
        traspaso.assert_not_called()
        self.assertEqual(interpretar.call_count, 2)
        self.assertNotIn("confirmo", interpretar.call_args_list[1].kwargs["texto"])
        datos = procesar.call_args.kwargs["datos"]
        self.assertEqual(datos["entrega_tipo"], services.AVISA)
        self.assertEqual(datos["items"][0]["nombre_catalogo"], "Menú 1")

    def test_frases_que_no_son_esperar_el_envio(self):
        for texto in ["le aviso cuando pague", "yo aviso cuando haga la transferencia",
                      "me avisan cuando llegue", "ya te aviso qué menú quiero", "un menú 1"]:
            self.assertFalse(intenciones.dice_que_avisa(texto), texto)

    def test_frases_que_liberan_el_pedido(self):
        for texto in ["ya lo pueden mandar", "ya me lo pueden traer", "ya pueden enviarlo", "mándenlo ya", "ya manden"]:
            self.assertTrue(intenciones.ya_pueden_enviar(texto), texto)
        for texto in ["ya mandé el comprobante", "ya me llegó", "hola"]:
            self.assertFalse(intenciones.ya_pueden_enviar(texto), texto)

    def test_pone_en_espera_el_pedido_de_hoy(self):
        pedido = self._pedido()
        respondio, esperar, _, enc = self._responder("yo aviso cuando lo manden", pedido=pedido)
        self.assertTrue(respondio)
        esperar.assert_called_once_with(pedido)
        self.assertIn("cuando nos avises", enc.call_args.kwargs["texto"])

    def test_sin_pedido_sigue_el_camino_normal(self):
        respondio, esperar, _, enc = self._responder("yo aviso cuando lo manden")
        self.assertFalse(respondio)
        esperar.assert_not_called()
        enc.assert_not_called()

    def test_ya_entregado_le_dice_como_va(self):
        pedido = self._pedido()
        with mock.patch.object(services, "pedido_del_dia", return_value=pedido), \
             mock.patch.object(services, "obtener_borrador_abierto", return_value=None), \
             mock.patch.object(services, "esperar_aviso_del_cliente", side_effect=ValidationError("cerrado")), \
             mock.patch.object(services.respuestas, "texto_estado_pedido", return_value="estado"), \
             mock.patch.object(services, "encolar_envio") as enc:
            self.assertTrue(services._responder_aviso_de_envio(conversacion=self.conv, texto="yo aviso"))
        self.assertEqual(enc.call_args.kwargs["texto"], "estado")

    def test_en_el_borrador_queda_para_cuando_se_cree_el_pedido(self):
        borrador = BorradorPedido.objects.create(conversacion=self.conv)
        respondio, esperar, _, _ = self._responder("yo aviso cuando lo manden", borrador=borrador)
        self.assertTrue(respondio)
        esperar.assert_not_called()
        borrador.refresh_from_db()
        self.assertTrue(services.espera_aviso(borrador.observaciones))

    def test_ya_lo_pueden_mandar_libera_y_avisa_al_personal(self):
        pedido = self._pedido("⏰ Entrega: Cuando el cliente avise")
        with mock.patch.object(services, "notificar_cliente_ya_aviso") as notificar, \
             self.captureOnCommitCallbacks(execute=True):
            respondio, _, ya, enc = self._responder("ya lo pueden mandar", pedido=pedido)
        self.assertTrue(respondio)
        ya.assert_called_once_with(pedido)
        notificar.assert_called_once_with(pedido)
        self.assertIn("Ya le avisé al equipo", enc.call_args.kwargs["texto"])

    def test_ya_lo_pueden_mandar_sin_espera_no_se_toca(self):
        respondio, _, ya, _ = self._responder("ya lo pueden mandar", pedido=self._pedido())
        self.assertFalse(respondio)
        ya.assert_not_called()

    def test_no_dice_que_va_en_camino_si_espera_el_aviso(self):
        pedido = SimpleNamespace(
            pk=901, origen=Pedido.Origen.WHATSAPP, cliente_id=555,
            observaciones="⏰ Entrega: Cuando el cliente avise",
        )
        with mock.patch.object(services, "bot_habilitado", return_value=True), \
             mock.patch.object(services, "encolar_envio") as enc:
            self.assertFalse(services.avisar_pedido_en_camino(pedido=pedido))
        enc.assert_not_called()

    def test_textos_para_el_cliente(self):
        pedido = SimpleNamespace(total=Decimal("14000"), observaciones="⏰ Entrega: Cuando el cliente avise")
        texto = respuestas.texto_pedido_confirmado(pedido)
        self.assertIn("cuando nos avises", texto)
        self.assertNotIn("en camino", texto)
        borrador = SimpleNamespace(items=[], total=Decimal("14000"))
        self.assertIn("cuando nos avises", respuestas.texto_resumen_pedido(borrador, entrega="Cuando el cliente avise"))


class CortesiaDeVueltaTests(TestCase):
    """Caso real: «¡Gracias!» del bot, «A ustedes» del cliente, «no te entendí»."""

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001119900")

    def test_devolver_las_gracias_es_agradecimiento(self):
        for texto in ("A ustedes", "a usted", "a ti", "Gracias a ustedes", "a ustedes veci",
                      "igualmente", "Igualmente gracias", "a ustedes muchas gracias!"):
            self.assertEqual(intenciones.detectar_intencion(texto), intenciones.AGRADECIMIENTO, texto)

    def test_lo_que_no_es_devolver_las_gracias(self):
        for texto in ("como esta usted", "le pago a usted mañana", "usted", "ti",
                      "a usted como le va"):
            self.assertNotEqual(intenciones.detectar_intencion(texto), intenciones.AGRADECIMIENTO, texto)

    @override_settings(WHATSAPP_IA={"ENABLED": True})
    def test_responde_con_gusto_sin_gastar_ia(self):
        with mock.patch.object(ia, "interpretar_mensaje") as interpretar, \
                mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto="A ustedes")
        interpretar.assert_not_called()
        self.assertEqual(enc.call_args.kwargs["texto"], respuestas.texto_gracias())


class ProductoDeLaFranjaAbiertaTests(TestCase):
    """Caso real: a las 8 am «arepa rellena» recibía el horario de la de la noche."""

    RELLENA = {"nombre": "Arepa rellena de desayuno", "precio": Decimal("9000"), "producto_id": 13,
               "descripcion": "Huevo, queso y jamón"}
    CON_QUESO = {"nombre": "Arepa con queso", "precio": Decimal("2500"), "producto_id": 11}
    QUESO_JAMON = {"nombre": "Arepa con queso y jamón", "precio": Decimal("3500"), "producto_id": 12}
    DE_LA_NOCHE = {"nombre": "Arepa rellena", "franja": SimpleNamespace(pk=3), "agotado": False,
                   "producto_id": 30, "descripcion": "Carne o pollo desmechado, jamón, queso, tocineta"}

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001119911", cliente_id=999)
        self.candidatos = [self.CON_QUESO, self.QUESO_JAMON, self.RELLENA]
        for nombre, valor in (("catalogo_vigente", self.candidatos), ("metodos_pago_bot", METODOS),
                              ("opciones_otro_horario", [self.DE_LA_NOCHE])):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)
        parche = mock.patch.object(services, "carga_a_cuenta", return_value=False)
        parche.start()
        self.addCleanup(parche.stop)

    def _datos(self, **kw):
        return {
            "intencion": "pedido", "items": [], "dudas": [], "fuera_de_horario": [],
            "no_disponibles": [], "cambios_no_permitidos": [], "entrega_tipo": "", "entrega_hora": "",
            "apartamento": "", "pago_metodo": "", "pago_valor": -1, "pago_referencia": "",
            "_meta": {"modelo": "claude-haiku-4-5"}, **kw,
        }

    def _responder(self, texto, datos=None):
        with override_settings(WHATSAPP_IA={"ENABLED": True}), \
                mock.patch.object(ia, "interpretar_mensaje", return_value=datos or self._datos()) as interpretar, \
                mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto=texto)
        return interpretar, " ".join(c.kwargs["texto"] for c in enc.call_args_list)

    def test_no_se_le_ofrece_a_la_ia_la_de_otro_horario(self):
        for texto in ("Me das por favor 1 arepa rellena con huevos pericos",
                      "Arepa rellena ( huevos pericos , queso, jamon)",
                      "Desayuno arepa huevos pericos queso jamón"):
            self.assertEqual(services._sin_confundibles([self.DE_LA_NOCHE], self.candidatos, texto), [], texto)

    def test_si_nombra_lo_que_solo_trae_la_otra_sigue_el_aviso(self):
        for texto in ("arepa rellena de pollo", "una arepa rellena con carne desmechada"):
            self.assertEqual(
                services._sin_confundibles([self.DE_LA_NOCHE], self.candidatos, texto),
                [self.DE_LA_NOCHE], texto,
            )

    def test_otro_producto_de_otro_horario_no_se_toca(self):
        hamburguesa = {"nombre": "Hamburguesa", "franja": SimpleNamespace(pk=3), "agotado": False,
                       "producto_id": 31, "descripcion": ""}
        self.assertEqual(services._sin_confundibles([hamburguesa], self.candidatos, "una hamburguesa"), [hamburguesa])

    def test_el_nombre_de_una_franja_no_se_quita(self):
        franja = {"nombre": "Arepa", "franja": SimpleNamespace(pk=3), "agotado": False}
        self.assertEqual(services._sin_confundibles([franja], self.candidatos, "arepa"), [franja])

    def test_pedido_real_queda_con_la_de_desayuno_y_la_nota(self):
        datos = self._datos(items=[{"nombre_catalogo": "Arepa rellena de desayuno", "cantidad": 1,
                                    "observaciones": "huevos pericos"}])
        interpretar, _ = self._responder("Me das por favor 1 arepa rellena con huevos pericos", datos)
        self.assertEqual(interpretar.call_args.kwargs["otros_horarios"], [])
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(borrador.items[0]["nombre"], "Arepa rellena de desayuno")
        self.assertEqual(borrador.items[0]["observaciones"], "huevos pericos")
        self.assertEqual(borrador.items[0]["precio_unitario"], "9000")

    def test_si_la_ia_la_deja_como_no_disponible_se_rescata(self):
        self._responder("arepa rellena", self._datos(no_disponibles=["arepa rellena"]))
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual([it["nombre"] for it in borrador.items], ["Arepa rellena de desayuno"])

    HAMBURGUESAS = [
        {"nombre": "Combo de hamburguesa doble carne", "precio": Decimal("29000"), "producto_id": 74},
        {"nombre": "Hamburguesa clásica", "precio": Decimal("17000"), "producto_id": 25},
        {"nombre": "hamburguesa doble carne sencilla", "precio": Decimal("24000"), "producto_id": 73},
        {"nombre": "Hamburguesa en combo", "precio": Decimal("22000"), "producto_id": 26},
    ]

    def _separar_hamburguesa(self, dijo):
        datos = {"items": [], "dudas": [], "no_disponibles": [dijo]}
        return services._separar_dudas(datos, self.HAMBURGUESAS, f"me vendes una {dijo} por favor")

    def test_hamburguesa_sencilla_no_adivina_la_doble_carne(self):
        """27 nov: «hamburguesa sencilla» quedó como «hamburguesa doble carne sencilla»."""
        datos, en_duda = self._separar_hamburguesa("hamburguesa sencilla")
        self.assertEqual(datos["items"], [])
        opciones = [o["nombre"] for o in en_duda[0]["aclarar_opciones"]]
        self.assertEqual(opciones, ["Hamburguesa clásica", "Hamburguesa en combo",
                                    "hamburguesa doble carne sencilla"])

    def test_doble_carne_pregunta_solo_entre_las_dobles(self):
        datos, en_duda = self._separar_hamburguesa("hamburguesa doble carne")
        self.assertEqual(datos["items"], [])
        self.assertEqual(sorted(o["nombre"] for o in en_duda[0]["aclarar_opciones"]),
                         ["Combo de hamburguesa doble carne", "hamburguesa doble carne sencilla"])

    def test_con_varias_opciones_pregunta_cual_con_precios(self):
        duda = {"dijo": "arepa", "cantidad": 2, "observaciones": "bien tostada",
                "opciones": ["Arepa con queso", "Arepa rellena de desayuno", "Inventada"]}
        _, enviado = self._responder("2 arepas bien tostadas", self._datos(dudas=[duda]))
        self.assertIn("¿Cuál quieres?", enviado)
        self.assertIn("1. *Arepa con queso* — $2.500", enviado)
        self.assertIn("2. *Arepa rellena de desayuno* (Huevo, queso y jamón) — $9.000", enviado)
        self.assertNotIn("Inventada", enviado)
        self.assertNotIn("confirm", enviado.lower())

    def test_una_sola_opcion_valida_no_pregunta(self):
        duda = {"dijo": "arepa", "cantidad": 1, "observaciones": "",
                "opciones": ["Arepa rellena de desayuno", "Inventada"]}
        _, enviado = self._responder("una arepa", self._datos(dudas=[duda]))
        self.assertNotIn("¿Cuál quieres?", enviado)
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(borrador.items[0]["nombre"], "Arepa rellena de desayuno")

    def test_no_disponible_con_varios_parecidos_pregunta_en_vez_de_no_hay(self):
        _, enviado = self._responder("una arepa", self._datos(no_disponibles=["arepa"]))
        self.assertIn("¿Cuál quieres?", enviado)
        self.assertIn("Arepa con queso y jamón", enviado)

    def _con_duda(self):
        duda = {"dijo": "arepa", "cantidad": 2, "observaciones": "bien tostada",
                "opciones": ["Arepa con queso", "Arepa con queso y jamón", "Arepa rellena de desayuno"]}
        self._responder("2 arepas bien tostadas", self._datos(dudas=[duda]))

    def test_la_respuesta_elige_sin_ia_y_conserva_cantidad_y_nota(self):
        for texto, esperado in (("la rellena", "Arepa rellena de desayuno"),
                                ("la de huevo", "Arepa rellena de desayuno"),
                                ("2", "Arepa con queso y jamón"),
                                ("con queso y jamón", "Arepa con queso y jamón")):
            BorradorPedido.objects.filter(conversacion=self.conv).delete()
            self._con_duda()
            interpretar, enviado = self._responder(texto)
            interpretar.assert_not_called()
            borrador = services.obtener_borrador_abierto(self.conv)
            self.assertEqual([it["nombre"] for it in borrador.items], [esperado], texto)
            self.assertEqual(borrador.items[0]["cantidad"], 2)
            self.assertEqual(borrador.items[0]["observaciones"], "bien tostada")
            self.assertNotIn("¿Cuál quieres?", enviado)

    def test_respuesta_con_mas_datos_la_lee_la_ia_sin_duplicar(self):
        self._con_duda()
        datos = self._datos(items=[{"nombre_catalogo": "Arepa rellena de desayuno", "cantidad": 2,
                                    "observaciones": "bien tostada, huevos pericos"}])
        interpretar, _ = self._responder("la rellena con huevos pericos", datos)
        interpretar.assert_called_once()
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(len(borrador.items), 1)
        self.assertEqual(borrador.items[0]["observaciones"], "bien tostada, huevos pericos")

    def test_respuesta_confusa_vuelve_a_preguntar_y_el_pedido_no_avanza(self):
        self._con_duda()
        _, enviado = self._responder("arepa", self._datos(intencion="otro"))
        self.assertIn("No te entendí", enviado)
        self.assertIn("¿Cuál quieres?", enviado)
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertTrue(services._items_en_duda(borrador))

    def test_si_pregunta_por_el_menu_se_lo_manda_y_repite_la_pregunta(self):
        for texto in ("Donde veo el menú?",
                      "Discúlpeme es que no sé cuál es el menú 1 ni el 2",
                      "¿qué trae el menú 2?", "mándame el menú porfa"):
            BorradorPedido.objects.filter(conversacion=self.conv).delete()
            self._con_duda()
            with mock.patch.object(services, "_responder_menu") as menu:
                interpretar, enviado = self._responder(texto)
            menu.assert_called_once()
            interpretar.assert_not_called()
            self.assertIn("¿Cuál quieres?", enviado, texto)
            self.assertNotIn("No te entendí", enviado, texto)
            self.assertTrue(services._items_en_duda(services.obtener_borrador_abierto(self.conv)))

    def test_la_pregunta_trae_lo_que_lleva_cada_menu_de_hoy(self):
        textos = {self.CON_QUESO["producto_id"]: "Sopa de pasta\nPechuga asada"}
        with mock.patch.object(services, "textos_de_menus_de_hoy", return_value=textos):
            duda = {"dijo": "almuerzo", "cantidad": 2, "observaciones": "",
                    "opciones": ["Arepa con queso", "Arepa con queso y jamón"]}
            _, enviado = self._responder("Requiero dos almuerzos", self._datos(dudas=[duda]))
            self.assertIn("Hoy tenemos:", enviado)
            self.assertIn("1. *Arepa con queso* — $2.500\nSopa de pasta\nPechuga asada", enviado)
            self.assertTrue(enviado.rstrip().endswith("¿Cuál quieres?"))
            # Si pide el menú, se le manda completo y la pregunta va sin repetirlo.
            with mock.patch.object(services, "_responder_menu"):
                _, enviado = self._responder("cuál es el menú???")
            self.assertIn("¿Cuál quieres?", enviado)
            self.assertNotIn("Sopa de pasta", enviado)

    def test_cancelar_mientras_pregunta_descarta_el_borrador(self):
        self._con_duda()
        self._responder("cancelar")
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))

    def test_si_se_agota_mientras_responde_no_queda_pedido_vacio(self):
        self._con_duda()
        services.catalogo_vigente.return_value = [self.CON_QUESO]
        try:
            self._responder("la rellena")
        finally:
            services.catalogo_vigente.return_value = self.candidatos
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))

    def test_prompt_lleva_las_reglas_nuevas_y_el_esquema_las_dudas(self):
        prompt = ia._system_prompt(candidatos=[self.RELLENA], contexto="")
        self.assertIn("NOMBRES INCOMPLETOS", prompt)
        self.assertIn("huevos pericos", prompt)
        self.assertIn("«dudas»", prompt)
        self.assertIn("dudas", ia.ESQUEMA_INTERPRETACION["required"])


class SeguirConElPedidoTests(TestCase):
    """El cliente deja el pedido a medias: a los pocos minutos se le pregunta si sigue."""

    ARROZ = {"producto_id": 1, "nombre": "Menú 1", "cantidad": 2, "precio_unitario": "14000",
             "observaciones": "con fruta", "lleva_salsas": False, "salsas_ok": True,
             "lleva_sabores": False, "sabores_ok": True, "opciones_ok": True}

    def setUp(self):
        for nombre, valor in (
            ("catalogo_vigente", [{"nombre": "Menú 1", "precio": Decimal("14000"), "producto_id": 1}]),
            ("metodos_pago_bot", METODOS),
            ("carga_a_cuenta", False),
            ("saldo_por_recordar", Decimal("0")),
            ("_en_horario_de_recordar", True),
        ):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)

    def _dejado(self, *, numero="573007779900", estado_conv=Conversacion.Estado.PIDIENDO_METODO_PAGO,
                estado=BorradorPedido.Estado.ESPERANDO_METODO_PAGO, minutos=20, items=None, metodo=None):
        conv = Conversacion.objects.create(numero=numero, estado=estado_conv, cliente_id=999)
        borrador = BorradorPedido.objects.create(
            conversacion=conv, estado=estado, cliente_id=999, metodo_pago_id=metodo,
            items=[self.ARROZ] if items is None else items,
        )
        hace = timezone.now() - timedelta(minutes=minutos)
        BorradorPedido.objects.filter(pk=borrador.pk).update(actualizado_en=hace, creado_en=hace)
        borrador.refresh_from_db()
        return conv, borrador

    def _enviados(self, numero="573007779900"):
        return list(Envio.objects.filter(numero=numero).values_list("texto", flat=True))

    def test_pregunta_si_sigue_con_lo_que_lleva_y_lo_que_falta(self):
        self._dejado()
        self.assertEqual(services.recordar_borradores_estancados(minutos=15), 1)
        texto = self._enviados()[0]
        self.assertTrue(texto.startswith(respuestas.ENCABEZADO_SEGUIR_PEDIDO))
        self.assertIn("2 × Menú 1 (con fruta)", texto)
        self.assertIn("*cancelar*", texto)
        self.assertIn("Nequi", texto)  # la pregunta del medio de pago

    def test_solo_una_vez_por_pedido(self):
        _, borrador = self._dejado()
        services.recordar_borradores_estancados(minutos=15)
        BorradorPedido.objects.filter(pk=borrador.pk).update(
            actualizado_en=timezone.now() - timedelta(minutes=20)
        )
        self.assertEqual(services.recordar_borradores_estancados(minutos=15), 0)
        self.assertEqual(len(self._enviados()), 1)

    def test_el_recordatorio_le_da_otro_plazo_antes_de_cancelar(self):
        _, borrador = self._dejado(minutos=29)
        services.recordar_borradores_estancados(minutos=15)
        with mock.patch.object(timezone, "now", return_value=timezone.now() + timedelta(minutes=5)):
            self.assertEqual(services.expirar_borradores_estancados(minutos=30), 0)
        borrador.refresh_from_db()
        self.assertTrue(borrador.esta_abierto)

    def test_sin_respuesta_se_cancela_despues_del_recordatorio(self):
        _, borrador = self._dejado()
        services.recordar_borradores_estancados(minutos=15)
        BorradorPedido.objects.filter(pk=borrador.pk).update(
            actualizado_en=timezone.now() - timedelta(minutes=31)
        )
        self.assertEqual(services.expirar_borradores_estancados(minutos=30), 1)
        borrador.refresh_from_db()
        self.assertEqual(borrador.estado, BorradorPedido.Estado.CANCELADO)

    def test_antes_de_tiempo_no_le_escribe(self):
        self._dejado(minutos=10)
        self.assertEqual(services.recordar_borradores_estancados(minutos=15), 0)
        self.assertEqual(self._enviados(), [])

    def test_si_lo_atiende_una_persona_no_le_escribe(self):
        self._dejado(estado_conv=Conversacion.Estado.ESPERA_HUMANO)
        self.assertEqual(services.recordar_borradores_estancados(minutos=15), 0)

    def test_si_el_producto_ya_no_se_vende_a_esta_hora_no_le_escribe(self):
        self._dejado(items=[{**self.ARROZ, "producto_id": 77}])
        self.assertEqual(services.recordar_borradores_estancados(minutos=15), 0)

    def test_de_noche_no_le_escribe(self):
        self._dejado()
        services._en_horario_de_recordar.return_value = False
        self.assertEqual(services.recordar_borradores_estancados(minutos=15), 0)

    def test_si_escribio_hace_poco_no_le_escribe(self):
        conv, _ = self._dejado()
        conv.ultimo_mensaje_en = timezone.now() - timedelta(minutes=2)
        conv.save()
        self.assertEqual(services.recordar_borradores_estancados(minutos=15), 0)

    def test_al_confirmar_manda_el_resumen_sin_repetir_la_lista(self):
        self._dejado(estado_conv=Conversacion.Estado.ESPERANDO_CONFIRMACION,
                     estado=BorradorPedido.Estado.ESPERANDO_CONFIRMACION, metodo=2)
        self.assertEqual(services.recordar_borradores_estancados(minutos=15), 1)
        texto = self._enviados()[0]
        self.assertNotIn("Esto es lo que llevas", texto)
        self.assertEqual(texto.count("Menú 1"), 1)

    def _responder(self, conv, texto):
        return services._responder_si_retoma_pedido(conversacion=conv, texto=texto)

    def test_si_quiere_seguir_le_repite_lo_que_falta(self):
        conv, _ = self._dejado()
        services.recordar_borradores_estancados(minutos=15)
        for texto in ("sí", "Si quiero seguir", "sigamos con el pedido", "ok"):
            self.assertEqual(self._responder(conv, texto), "respuesta", texto)
        self.assertIn("Nequi", self._enviados()[-1])
        self.assertFalse(self._enviados()[-1].startswith(respuestas.ENCABEZADO_SEGUIR_PEDIDO))

    def test_si_dice_no_se_cancela(self):
        conv, borrador = self._dejado()
        services.recordar_borradores_estancados(minutos=15)
        self.assertEqual(self._responder(conv, "no gracias"), "respuesta")
        borrador.refresh_from_db()
        conv.refresh_from_db()
        self.assertEqual(borrador.estado, BorradorPedido.Estado.CANCELADO)
        self.assertEqual(conv.estado, Conversacion.Estado.BOT_ACTIVO)
        self.assertEqual(self._enviados()[-1], respuestas.texto_pedido_cancelado())

    def test_en_las_salsas_el_no_sigue_siendo_sin_salsas(self):
        conv, borrador = self._dejado(estado_conv=Conversacion.Estado.PIDIENDO_SALSAS,
                                      estado=BorradorPedido.Estado.ESPERANDO_SALSAS,
                                      items=[{**self.ARROZ, "lleva_salsas": True, "salsas_ok": False}])
        services.recordar_borradores_estancados(minutos=15)
        self.assertEqual(self._responder(conv, "no"), "")
        borrador.refresh_from_db()
        self.assertTrue(borrador.esta_abierto)

    def test_una_respuesta_con_datos_sigue_su_paso(self):
        conv, _ = self._dejado()
        services.recordar_borradores_estancados(minutos=15)
        self.assertEqual(self._responder(conv, "Nequi"), "")
        self.assertEqual(self._responder(conv, "sí, con arepa"), "")

    def test_al_confirmar_el_si_no_se_intercepta(self):
        conv, _ = self._dejado(estado_conv=Conversacion.Estado.ESPERANDO_CONFIRMACION,
                               estado=BorradorPedido.Estado.ESPERANDO_CONFIRMACION, metodo=2)
        services.recordar_borradores_estancados(minutos=15)
        self.assertEqual(self._responder(conv, "sí"), "")

    def test_sin_recordatorio_un_si_no_se_intercepta(self):
        conv, _ = self._dejado()
        self.assertEqual(self._responder(conv, "sí"), "")
        self.assertEqual(self._responder(conv, "no"), "")

    def test_de_punta_a_punta_el_si_y_luego_el_medio_de_pago(self):
        conv, borrador = self._dejado()
        services.recordar_borradores_estancados(minutos=15)
        for wamid, texto in (("wamid.S1", "sí"), ("wamid.S2", "Nequi")):
            evento = EventoWhatsApp.objects.create(
                wamid=wamid, numero=conv.numero, tipo_mensaje=EventoWhatsApp.TipoMensaje.TEXT, texto=texto
            )
            self.assertEqual(services.procesar_evento(evento=evento), "respuesta")
        borrador.refresh_from_db()
        self.assertEqual(borrador.metodo_pago_id, 2)
        self.assertEqual(borrador.estado, BorradorPedido.Estado.ESPERANDO_CONFIRMACION)

    def test_otro_pedido_nuevo_si_puede_recibir_su_recordatorio(self):
        conv, viejo = self._dejado()
        services.recordar_borradores_estancados(minutos=15)
        services.cancelar_borrador(borrador=viejo)
        # En Windows el reloj puede dar la misma hora exacta al envío y al borrador nuevo.
        Envio.objects.filter(numero=conv.numero).update(creado_en=timezone.now() - timedelta(minutes=1))
        nuevo = BorradorPedido.objects.create(
            conversacion=conv, cliente_id=999, estado=BorradorPedido.Estado.ESPERANDO_METODO_PAGO,
            items=[self.ARROZ],
        )
        self.assertFalse(services._ya_se_le_recordo(nuevo))


class DaPorRecibidoTests(TestCase):
    """Casos reales: «Ok» y 👍 tras confirmar recibían «no te entendí»."""

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001119922")

    def test_cuentan_como_agradecimiento(self):
        for texto in ("Ok", "ok", "OK!", "okey", "listo", "Listo veci", "perfecto", "vale", "dale",
                      "bueno", "está bien", "de acuerdo", "ok gracias", "listo muchas gracias",
                      "\U0001F44D", "\U0001F44D\U0001F3FD", "\U0001F44C", "\U0001F64F",
                      "ok \U0001F44D", "\u263A\uFE0F"):
            self.assertEqual(intenciones.detectar_intencion(texto), intenciones.AGRADECIMIENTO, texto)

    def test_no_cuentan_si_dicen_algo_mas(self):
        for texto in ("ok con arepa", "listo el almuerzo para el 1424", "bueno me manda 2 almuerzos",
                      "como esta", "\U0001F621", "ok pero falta la fruta", "dale 2 perros"):
            self.assertNotEqual(intenciones.detectar_intencion(texto), intenciones.AGRADECIMIENTO, texto)

    @override_settings(WHATSAPP_IA={"ENABLED": True})
    def test_responde_con_gusto_sin_gastar_ia(self):
        for texto in ("Ok", "\U0001F44D\U0001F3FD"):
            with mock.patch.object(ia, "interpretar_mensaje") as interpretar, \
                    mock.patch.object(services, "encolar_envio") as enc:
                services._responder_automatico(conversacion=self.conv, texto=texto)
            interpretar.assert_not_called()
            self.assertEqual(enc.call_args.kwargs["texto"], respuestas.texto_gracias())

    def test_ok_sigue_confirmando_un_resumen(self):
        self.conv.cliente_id = 999
        self.conv.estado = Conversacion.Estado.ESPERANDO_CONFIRMACION
        self.conv.save()
        evento = EventoWhatsApp.objects.create(
            wamid="wamid.OK1", numero=self.conv.numero, tipo_mensaje=EventoWhatsApp.TipoMensaje.TEXT, texto="Ok"
        )
        with mock.patch.object(services, "_procesar_confirmacion", return_value="respuesta") as confirmar:
            services.procesar_evento(evento=evento)
        confirmar.assert_called_once()


class SeAcaboHoyBase(TestCase):
    """Un almuerzo real en la base de pruebas; solo Productos va simulado (no se crea
    esa tabla) y la franja abierta es este almuerzo."""

    def setUp(self):
        self.almuerzo = Franja.objects.create(
            nombre="Almuerzos", clave="almuerzo-agotados", hora_inicio=time(11, 0), hora_fin=time(16, 0),
        )
        crear = lambda **kw: ItemMenu.objects.create(franja=self.almuerzo, **kw)
        self.menu1 = crear(nombre="Menú 1", producto_id=21, precio=14000, orden=1)
        self.menu2 = crear(nombre="Menú 2", producto_id=22, precio=14000, orden=2)
        self.sopa = crear(nombre="Sopa sola", producto_id=23, precio=4000, opcional=True, orden=3)
        crear(nombre="Bandeja menu 1", producto_id=24, precio=12000, adicional=True, orden=4)
        crear(nombre="Bandeja menu 2", producto_id=26, precio=12000, adicional=True, orden=5)
        self.menu_dia = MenuDia.objects.create(
            fecha=date.today(), franja=self.almuerzo, estado=MenuDia.Estado.PUBLICADO,
            contenido={
                str(self.menu1.pk): {"texto": "Sopa de pasta\nChuleta\nLenteja", "incluir": True},
                str(self.menu2.pk): {"texto": "Sopa de pasta\nPechuga\nFrijol", "incluir": True},
                str(self.sopa.pk): {"texto": "", "incluir": True},
            },
            especiales=[{"nombre": "Pechuga asada", "precio": 24000, "producto_id": 25}],
        )
        vendibles = [
            SimpleNamespace(pk=pk, precio=Decimal(precio), descripcion="", nombre=nombre)
            for pk, precio, nombre in (
                (21, 14000, "Menú 1"), (22, 14000, "Menú 2"), (23, 4000, "Sopa sola"),
                (24, 12000, "Bandeja menu 1"), (25, 24000, "Pechuga asada"), (26, 12000, "Bandeja menu 2"),
            )
        ]
        # Cada parche se detiene por su lado: `mock.patch.stopall` también apagaría
        # los de `setUpModule`, de los que dependen las demás pruebas.
        parche = mock.patch("apps.productos.models.Producto.objects")
        parche.start().filter.return_value = vendibles
        self.addCleanup(parche.stop)
        for nombre, valor in (
            ("contenido_vigente", (self.almuerzo, self.menu_dia)), ("complementarias_vigentes", []),
            ("metodos_pago_bot", METODOS), ("carga_a_cuenta", False), ("saldo_por_recordar", Decimal("0")),
        ):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)
        self.conv = Conversacion.objects.create(numero="573001119933", cliente_id=999)

    def _agotar(self, *ids):
        for producto_id in ids:
            services.cambiar_agotado(producto_id=producto_id, agotado=True)


class ProductosAgotadosTests(SeAcaboHoyBase):
    def test_es_solo_por_ese_dia(self):
        self._agotar(23)
        self.assertEqual(services.productos_agotados(), {23})
        self.assertEqual(services.productos_agotados(fecha=date.today() + timedelta(days=1)), set())

    def test_marcar_dos_veces_y_desmarcar(self):
        self._agotar(23, 23)
        self.assertEqual(ProductoAgotadoDia.objects.count(), 1)
        services.cambiar_agotado(producto_id=23, agotado=False)
        services.cambiar_agotado(producto_id=23, agotado=False)
        self.assertEqual(services.productos_agotados(), set())

    def test_lo_agotado_sale_del_catalogo_del_bot(self):
        self._agotar(21, 25)
        nombres = [c["nombre"] for c in services.catalogo_vigente()]
        self.assertNotIn("Menú 1", nombres)
        self.assertNotIn("Pechuga asada", nombres)
        self.assertIn("Menú 2", nombres)

    def test_si_lo_piden_el_bot_sabe_que_se_agoto(self):
        self._agotar(21, 25)
        opciones = {o["nombre"]: o for o in services.opciones_otro_horario()}
        self.assertTrue(opciones["Menú 1"]["agotado"])
        self.assertTrue(opciones["Pechuga asada"]["agotado"])
        aviso = services.aviso_fuera_de_horario(
            nombres=["Menú 1", "Pechuga asada"], opciones=list(opciones.values())
        )
        self.assertIn("*Menú 1*, *Pechuga asada*: se nos agotó por hoy", aviso)

    def test_todo_agotado_no_dice_sin_servicio_si_lo_piden(self):
        self._agotar(21, 22, 23, 24, 25, 26)
        self.assertEqual(services.catalogo_vigente(), [])
        self.assertTrue(next(o for o in services.opciones_otro_horario() if o["nombre"] == "Menú 2")["agotado"])

    def test_la_sopa_solo_cuenta_en_franjas_de_menu(self):
        rapidas = Franja.objects.create(
            nombre="Rápidas", clave="rapidas-agotados", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(18, 0), hora_fin=time(22, 0),
        )
        ItemMenu.objects.create(franja=rapidas, nombre="Sopa de la casa", producto_id=99, precio=1)
        self._agotar(99)
        self.assertEqual(services.franjas_sin_sopa(), set())
        self._agotar(23)
        self.assertEqual(services.franjas_sin_sopa(), {self.almuerzo.pk})


class BandejaDelMenuAgotadoTests(SeAcaboHoyBase):
    def test_si_se_acaba_el_menu_su_bandeja_tambien(self):
        self._agotar(21)
        self.assertEqual(services.productos_agotados(), {21, 24})
        nombres = [c["nombre"] for c in services.catalogo_vigente()]
        self.assertNotIn("Bandeja menu 1", nombres)
        self.assertIn("Bandeja menu 2", nombres)

    def test_cada_menu_con_su_bandeja(self):
        self._agotar(22)
        self.assertEqual(services.productos_agotados(), {22, 26})

    def test_al_volver_el_menu_vuelve_la_bandeja(self):
        self._agotar(21)
        services.cambiar_agotado(producto_id=21, agotado=False)
        self.assertEqual(services.productos_agotados(), set())

    def test_agotar_la_bandeja_no_agota_el_menu(self):
        self._agotar(24)
        self.assertEqual(services.productos_agotados(), {24})

    def test_el_mismo_numero_en_otra_franja_no_cuenta(self):
        cena = Franja.objects.create(
            nombre="Cena", clave="cena-agotados", hora_inicio=time(18, 0), hora_fin=time(21, 0),
        )
        ItemMenu.objects.create(franja=cena, nombre="Bandeja menu 1", producto_id=88, precio=1)
        self._agotar(21)
        self.assertNotIn(88, services.productos_agotados())

    def test_quien_la_pide_recibe_se_nos_agoto(self):
        self._agotar(21)
        opciones = services.opciones_otro_horario()
        self.assertTrue(next(o for o in opciones if o["nombre"] == "Bandeja menu 1")["agotado"])
        aviso = services.aviso_fuera_de_horario(nombres=["Bandeja menu 1"], opciones=opciones)
        self.assertIn("*Bandeja menu 1*: se nos agotó por hoy", aviso)

    def test_en_la_pantalla_sale_agotada_y_atada_al_menu(self):
        self._agotar(21)
        filas = {f["nombre"]: f for f in services.grupos_agotados()[0]["filas"]}
        bandeja = filas["Bandeja menu 1"]
        self.assertEqual((bandeja["agotado"], bandeja["se_acabo_con"]), (True, "Menú 1"))
        self.assertEqual(filas["Menú 1"]["se_acabo_con"], "")
        self.assertEqual(filas["Bandeja menu 2"]["agotado"], False)

    def test_su_interruptor_queda_bloqueado(self):
        self._agotar(21)
        parche = mock.patch("apps.notificaciones.context_processors.Notificacion.objects")
        parche.start().filter.return_value.select_related.return_value.__getitem__.return_value = []
        self.addCleanup(parche.stop)
        self.client.force_login(Usuario.objects.create_user(username="ucocina", password="x", rol=Usuario.Rol.COCINERO))
        html = self.client.get(reverse("whatsapp:agotados")).content.decode()
        self.assertIn("Se acabó con el Menú 1", html)
        self.assertRegex(html, r'name="hay" value="1" disabled\s+aria-label="Hay Bandeja menu 1 hoy"')
        self.assertNotRegex(html, r'disabled\s+aria-label="Hay Bandeja menu 2 hoy"')

    def test_todos_los_menus_agotados_quitan_la_bandeja_del_cambio_de_sopa(self):
        self._agotar(21, 23)
        catalogo = services.catalogo_vigente()
        self.assertNotIn("Bandeja menu 1", [c["nombre"] for c in catalogo])
        self.assertIn("Bandeja menu 2", [c["nombre"] for c in catalogo])


class MenuSinLoAgotadoTests(SeAcaboHoyBase):
    def _menu(self):
        return services.texto_menu_vigente(self.almuerzo, self.menu_dia)

    def test_sin_agotados_el_menu_no_cambia(self):
        self.assertEqual(self._menu(), respuestas.texto_menu_del_dia(self.almuerzo, self.menu_dia))
        self.assertIn("Sopa de pasta", self._menu())

    def test_sin_sopa_avisa_y_quita_la_sopa_de_los_menus(self):
        self._agotar(23)
        texto = self._menu()
        self.assertIn("Hoy ya no hay sopa en el *Menú 1* ni en el *Menú 2*", texto)
        self.assertNotIn("Sopa de pasta", texto)
        self.assertNotIn("Sopa sola", texto)
        self.assertIn("Chuleta", texto)
        self.assertIn("*$14.000*", texto)

    def test_producto_agotado_no_sale_en_el_menu(self):
        self._agotar(21, 25)
        texto = self._menu()
        self.assertNotIn("*Menú 1*", texto)
        self.assertNotIn("Pechuga asada", texto)
        self.assertIn("*Menú 2*", texto)
        self.assertNotIn("Especiales", texto)

    def test_sin_sopa_y_sin_menu_1_el_aviso_solo_nombra_el_que_queda(self):
        self._agotar(21, 23)
        self.assertIn("Hoy ya no hay sopa en el *Menú 2*.", self._menu())

    def test_si_todo_se_agoto_lo_dice(self):
        self._agotar(21, 22, 23, 25)
        self.assertEqual(self._menu(), respuestas.texto_menu_agotado("Almuerzos"))

    def test_quien_vuelve_a_preguntar_recibe_el_menu_de_ahora(self):
        with mock.patch.object(services, "encolar_envio") as enc:
            services._responder_menu(conversacion=self.conv)
        self.assertIn("Sopa de pasta", enc.call_args.kwargs["texto"])
        self._agotar(23)  # 20 minutos después
        with mock.patch.object(services, "encolar_envio") as enc:
            services._responder_menu(conversacion=self.conv)
        self.assertIn("Hoy ya no hay sopa", enc.call_args.kwargs["texto"])

    def test_franja_de_imagen_avisa_despues_de_la_imagen(self):
        desayunos = Franja.objects.create(
            nombre="Desayunos", clave="desayunos-agotados", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(7, 0), hora_fin=time(10, 0), mensaje_imagen="Desayunos",
        )
        ItemMenu.objects.create(franja=desayunos, nombre="Arepa rellena de desayuno", producto_id=13, precio=9000)
        ItemMenu.objects.create(franja=desayunos, nombre="Changua", producto_id=14, precio=7000)
        self._agotar(13)
        with mock.patch("apps.whatsapp_bot.menu.url_imagen_franja", return_value="https://z.test/d.jpg"), \
                mock.patch.object(services, "encolar_envio_imagen") as imagen, \
                mock.patch.object(services, "encolar_envio") as enc:
            services._enviar_contenido_franja(conversacion=self.conv, franja=desayunos, menu_dia=None)
        imagen.assert_called_once()
        self.assertEqual(enc.call_args.kwargs["texto"], "⚠️ Hoy se nos agotó: *Arepa rellena de desayuno*.")

    def test_franja_de_imagen_sin_agotados_no_agrega_nada(self):
        desayunos = Franja.objects.create(
            nombre="Desayunos", clave="desayunos-agotados", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(7, 0), hora_fin=time(10, 0),
        )
        with mock.patch("apps.whatsapp_bot.menu.url_imagen_franja", return_value="https://z.test/d.jpg"), \
                mock.patch.object(services, "encolar_envio_imagen"), \
                mock.patch.object(services, "encolar_envio") as enc:
            services._enviar_contenido_franja(conversacion=self.conv, franja=desayunos, menu_dia=None)
        enc.assert_not_called()

    def _rapidas_junto_con_las_demas(self):
        rapidas = Franja.objects.create(
            nombre="Comidas rápidas", clave="rapidas-imagen", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(18, 0), hora_fin=time(22, 0), complementaria=True,
        )
        ItemMenu.objects.create(franja=rapidas, nombre="Mazorcada", producto_id=31, precio=18000)
        ItemMenu.objects.create(franja=rapidas, nombre="Hamburguesa", producto_id=32, precio=16000)
        return rapidas

    def _enviar_complementaria(self, franja, *, url="https://z.test/r.jpg", sabores=()):
        with mock.patch("apps.whatsapp_bot.menu.url_imagen_franja", return_value=url), \
                mock.patch.object(services, "sabores_disponibles", return_value=list(sabores)), \
                mock.patch.object(services, "_catalogo_franja_productos", return_value=[
                    {"producto_id": 31, "nombre": "Mazorcada"}, {"producto_id": 32, "nombre": "Hamburguesa"},
                ]), \
                mock.patch.object(services, "encolar_envio_imagen") as imagen, \
                mock.patch.object(services, "encolar_envio") as enc:
            services._enviar_contenido_complementaria(conversacion=self.conv, franja=franja)
        return imagen, [c.kwargs["texto"] for c in enc.call_args_list]

    def test_con_imagen_no_manda_la_lista_de_productos(self):
        imagen, textos = self._enviar_complementaria(self._rapidas_junto_con_las_demas())
        imagen.assert_called_once()
        self.assertEqual(textos, [])

    def test_con_imagen_solo_avisa_lo_agotado_y_los_sabores(self):
        self._agotar(31)
        _, textos = self._enviar_complementaria(self._rapidas_junto_con_las_demas(), sabores=["Fresa"])
        self.assertEqual(textos[0], "⚠️ Hoy se nos agotó: *Mazorcada*.")
        self.assertIn("Sabores de hoy: Fresa", textos[1])
        self.assertNotIn("Hamburguesa", "".join(textos))

    def test_sin_imagen_si_manda_la_lista(self):
        imagen, textos = self._enviar_complementaria(self._rapidas_junto_con_las_demas(), url="")
        imagen.assert_not_called()
        self.assertIn("• Mazorcada\n• Hamburguesa", textos[0])


class PedidoSinSopaTests(SeAcaboHoyBase):
    def _datos(self, nombre="Menú 1", cantidad=1, observaciones="", **kw):
        return {
            "intencion": "pedido", "dudas": [], "fuera_de_horario": [], "no_disponibles": [],
            "cambios_no_permitidos": [], "entrega_tipo": "", "entrega_hora": "", "apartamento": "",
            "pago_metodo": "", "pago_valor": -1, "pago_referencia": "", "_meta": {"modelo": "h"},
            "items": [{"nombre_catalogo": nombre, "cantidad": cantidad, "observaciones": observaciones}], **kw,
        }

    def _pedir(self, datos=None, texto="menú 1"):
        with mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_intencion_pedido(
                conversacion=self.conv, datos=datos or self._datos(), borrador=None, texto=texto,
            )
        return enc.call_args.kwargs["texto"]

    def _responder(self, texto, datos=None):
        with override_settings(WHATSAPP_IA={"ENABLED": True}), \
                mock.patch.object(ia, "interpretar_mensaje", return_value=datos or self._datos_otro()) as interpretar, \
                mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto=texto)
        return interpretar, enc.call_args.kwargs["texto"]

    def _datos_otro(self):
        return {**self._datos(), "intencion": "otro", "items": []}

    def _borrador(self):
        return services.obtener_borrador_abierto(self.conv)

    def test_pregunta_fruta_huevo_o_bandeja(self):
        self._agotar(23)
        texto = self._pedir()
        self.assertIn("Ya no hay sopa para tu *Menú 1*", texto)
        self.assertIn("*fruta* o *huevo* al mismo precio", texto)
        self.assertIn("*bandeja sin sopa*", texto)

    def test_con_sopa_disponible_no_pregunta(self):
        self.assertNotIn("Ya no hay sopa", self._pedir())

    def test_fruta_o_huevo_quedan_como_nota_y_al_mismo_precio(self):
        for respuesta, nota in (("con fruta", "Sopa por fruta"), ("Huevo porfa", "Sopa por huevo")):
            BorradorPedido.objects.filter(conversacion=self.conv).delete()
            ProductoAgotadoDia.objects.all().delete()
            self._agotar(23)
            self._pedir()
            interpretar, siguiente = self._responder(respuesta)
            interpretar.assert_not_called()
            item = self._borrador().items[0]
            self.assertEqual((item["nombre"], item["observaciones"]), ("Menú 1", nota))
            self.assertEqual(Decimal(item["precio_unitario"]), Decimal("14000"))
            self.assertNotIn("Ya no hay sopa", siguiente)

    def test_bandeja_cambia_el_producto_y_el_precio(self):
        for respuesta in ("bandeja", "Sin sopa", "déjalo como bandeja"):
            BorradorPedido.objects.filter(conversacion=self.conv).delete()
            self._agotar(23)
            self._pedir()
            interpretar, _ = self._responder(respuesta)
            interpretar.assert_not_called()
            items = self._borrador().items
            self.assertEqual([it["nombre"] for it in items], ["Bandeja menu 1"], respuesta)
            self.assertEqual(Decimal(items[0]["precio_unitario"]), Decimal("12000"))

    def test_si_ya_dijo_con_fruta_o_sin_sopa_no_pregunta(self):
        self._agotar(23)
        self.assertNotIn("Ya no hay sopa", self._pedir(self._datos(observaciones="con fruta")))
        BorradorPedido.objects.filter(conversacion=self.conv).delete()
        self.assertNotIn("Ya no hay sopa", self._pedir(self._datos(observaciones="sin sopa")))
        self.assertEqual(self._borrador().items[0]["nombre"], "Bandeja menu 1")

    def test_si_pidio_con_sopa_igual_pregunta(self):
        self._agotar(23)
        self.assertIn("Ya no hay sopa", self._pedir(self._datos(observaciones="con sopa")))
        self._responder("fruta")
        self.assertEqual(self._borrador().items[0]["observaciones"], "Sopa por fruta")

    def test_varios_menus_se_preguntan_juntos(self):
        self._agotar(23)
        datos = self._datos()
        datos["items"].append({"nombre_catalogo": "Menú 2", "cantidad": 1, "observaciones": ""})
        self.assertIn("*Menú 1* y *Menú 2*", self._pedir(datos))
        self._responder("huevo")
        self.assertEqual({it["observaciones"] for it in self._borrador().items}, {"Sopa por huevo"})

    def test_bandeja_con_varios_menus(self):
        self._agotar(23)
        datos = self._datos()
        datos["items"].append({"nombre_catalogo": "Menú 2", "cantidad": 2, "observaciones": ""})
        self._pedir(datos)
        self._responder("bandeja")
        cantidades = {it["nombre"]: it["cantidad"] for it in self._borrador().items}
        self.assertEqual(cantidades, {"Bandeja menu 1": 1, "Bandeja menu 2": 2})

    def test_sin_bandeja_a_la_venta_no_la_ofrece_ni_la_acepta(self):
        self._agotar(23, 24)
        texto = self._pedir()
        self.assertNotIn("bandeja", texto.lower())
        _, siguiente = self._responder("bandeja")
        self.assertIn("No te entendí", siguiente)
        self.assertEqual(self._borrador().items[0]["nombre"], "Menú 1")

    def test_respuesta_confusa_vuelve_a_preguntar(self):
        self._agotar(23)
        self._pedir()
        interpretar, siguiente = self._responder("como asi")
        interpretar.assert_called_once()
        self.assertIn("No te entendí", siguiente)
        self.assertIn("Ya no hay sopa", siguiente)

    def test_con_mas_datos_tambien_lo_lee_la_ia(self):
        self._agotar(23)
        self._pedir()
        interpretar, _ = self._responder("con fruta y un jugo")
        interpretar.assert_called_once()
        self.assertEqual(self._borrador().items[0]["observaciones"], "Sopa por fruta")

    def test_cancelar_mientras_pregunta(self):
        self._agotar(23)
        self._pedir()
        self._responder("cancelar")
        self.assertIsNone(self._borrador())

    def test_la_ia_se_entera_de_que_no_hay_sopa(self):
        self._agotar(23)
        interpretar, _ = self._responder("un corrientazo")
        self.assertIn("Hoy se acabó la sopa", interpretar.call_args.kwargs["contexto"])


class SeAcaboMientrasPedianTests(PedidoSinSopaTests):
    """El caso de los 20 minutos: lo vio o lo pidió antes y ya se acabó."""

    def _en_resumen(self, datos=None):
        self.conv.save()
        self._pedir(datos or self._datos(observaciones="con fruta"))
        self._pedir_medio()

    def _pedir_medio(self):
        borrador = self._borrador()
        borrador.metodo_pago_id = 2
        with mock.patch.object(services, "encolar_envio"):
            services._siguiente_paso_pedido(conversacion=self.conv, borrador=borrador)
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.ESPERANDO_CONFIRMACION)

    def _confirmar(self, texto="sí"):
        with mock.patch.object(services, "confirmar_borrador") as confirmar, \
                mock.patch.object(services, "encolar_envio") as enc:
            confirmar.return_value = SimpleNamespace(pk=1, total=Decimal("14000"))
            services._procesar_confirmacion(conversacion=self.conv, texto=texto)
        return confirmar, [c.kwargs["texto"] for c in enc.call_args_list]

    def test_el_menu_viejo_con_sopa_no_engana(self):
        # Vio el menú con sopa; 20 minutos después pide y ya no hay.
        with mock.patch.object(services, "encolar_envio"):
            services._responder_menu(conversacion=self.conv)
        self._agotar(23)
        self.assertIn("Ya no hay sopa", self._pedir())

    def test_lo_que_vio_y_se_acabo_recibe_se_nos_agoto(self):
        self._agotar(21)
        opciones = services.opciones_otro_horario()
        datos = {**self._datos_otro(), "fuera_de_horario": ["Menú 1"]}
        _, texto = self._responder("quiero el menú 1", datos)
        self.assertTrue(any(o["nombre"] == "Menú 1" and o["agotado"] for o in opciones))
        self.assertIn("Hoy se nos agotó el *Menú 1*. Solo queda el *Menú 2*.", texto)

    def test_un_menu_agotado_no_se_vuelve_su_bandeja(self):
        self._agotar(21)
        # Con otra bandeja a la venta, para que el parecido por el número se pueda dar.
        catalogo = [{"nombre": "Bandeja menu 1", "precio": Decimal("12000"), "producto_id": 24}]
        opciones = services._sin_confundibles(services.opciones_otro_horario(), catalogo, "menú 1")
        self.assertIn("Menú 1", [o["nombre"] for o in opciones])
        datos, en_duda = services._separar_dudas(
            {"items": [], "no_disponibles": ["menú 1"]}, catalogo, "menú 1"
        )
        self.assertEqual((datos["items"], en_duda, datos["no_disponibles"]), ([], [], ["menú 1"]))

    def test_si_se_acaba_la_sopa_antes_de_confirmar_pregunta_y_no_crea_el_pedido(self):
        self._en_resumen(self._datos())
        self._agotar(23)
        confirmar, textos = self._confirmar()
        confirmar.assert_not_called()
        self.assertIn("Ya no hay sopa", textos[-1])
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.BOT_ACTIVO)
        # Elige, vuelve el resumen y ahora sí se puede confirmar.
        self._responder("fruta")
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.ESPERANDO_CONFIRMACION)
        confirmar, _ = self._confirmar()
        confirmar.assert_called_once()

    def test_si_se_acaba_un_producto_antes_de_confirmar_lo_quita_y_avisa(self):
        datos = self._datos(observaciones="con fruta")
        datos["items"].append({"nombre_catalogo": "Menú 2", "cantidad": 1, "observaciones": "con huevo"})
        self._en_resumen(datos)
        self._agotar(21)
        confirmar, textos = self._confirmar()
        confirmar.assert_not_called()
        self.assertIn("Se nos agotó por hoy: *Menú 1*", textos[-1])
        self.assertEqual([it["nombre"] for it in self._borrador().items], ["Menú 2"])

    def test_si_se_acaba_todo_cancela_y_lo_dice(self):
        self._en_resumen()
        self._agotar(21)
        confirmar, textos = self._confirmar()
        confirmar.assert_not_called()
        self.assertIsNone(self._borrador())
        self.assertIn("Se nos agotó por hoy: *Menú 1*", textos[-1])
        self.assertIn("*menú*", textos[-1])
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.BOT_ACTIVO)

    def test_sin_cambios_confirma_normal(self):
        self._en_resumen()
        confirmar, _ = self._confirmar()
        confirmar.assert_called_once()

    def test_duda_pierde_una_opcion_y_queda_la_otra(self):
        duda = {"dijo": "menú", "cantidad": 2, "observaciones": "con fruta", "opciones": ["Menú 1", "Menú 2"]}
        self._pedir({**self._datos_otro(), "intencion": "pedido", "dudas": [duda]})
        self._agotar(21)
        with mock.patch.object(services, "encolar_envio"):
            services._siguiente_paso_pedido(conversacion=self.conv, borrador=self._borrador())
        items = self._borrador().items
        self.assertEqual([(it["nombre"], it["cantidad"]) for it in items], [("Menú 2", 2)])


class PantallaSeAcaboHoyTests(SeAcaboHoyBase):
    def _usuario(self, rol):
        return Usuario.objects.create_user(username=f"u{rol}", password="x", rol=rol)

    def test_arma_los_grupos_con_la_sopa_primero(self):
        self._agotar(25)
        grupo = services.grupos_agotados()[0]
        self.assertEqual(grupo["franja"], self.almuerzo)
        nombres = [f["nombre"] for f in grupo["filas"]]
        self.assertEqual(nombres[0], "Sopa sola")
        self.assertTrue(grupo["filas"][0]["es_sopa"])
        self.assertEqual(nombres[-2:], ["Bandeja menu 1", "Bandeja menu 2"])
        especial = next(f for f in grupo["filas"] if f["nombre"] == "Pechuga asada")
        self.assertEqual((especial["etiqueta"], especial["agotado"]), ("especial", True))
        self.assertEqual(grupo["agotados"], 1)

    def test_lo_desactivado_en_productos_no_aparece(self):
        from apps.productos.models import Producto

        Producto.objects.filter.return_value = [
            p for p in Producto.objects.filter.return_value if p.pk != 22
        ]
        nombres = [f["nombre"] for f in services.grupos_agotados()[0]["filas"]]
        self.assertNotIn("Menú 2", nombres)

    def test_lo_no_incluido_hoy_no_aparece_pero_la_sopa_si(self):
        self.menu_dia.contenido[str(self.menu2.pk)]["incluir"] = False
        self.menu_dia.contenido[str(self.sopa.pk)]["incluir"] = False
        self.menu_dia.save()
        nombres = [f["nombre"] for f in services.grupos_agotados()[0]["filas"]]
        self.assertNotIn("Menú 2", nombres)
        self.assertIn("Sopa sola", nombres)

    def _sin_campana(self):
        parche = mock.patch("apps.notificaciones.context_processors.Notificacion.objects")
        parche.start().filter.return_value.select_related.return_value.__getitem__.return_value = []
        self.addCleanup(parche.stop)

    def test_cocina_y_gestion_entran_y_cliente_no(self):
        self._sin_campana()
        url = reverse("whatsapp:agotados")
        for rol, esperado in ((Usuario.Rol.COCINERO, 200), (Usuario.Rol.ENCARGADO_PEDIDOS, 200),
                              (Usuario.Rol.ADMINISTRADOR, 200), (Usuario.Rol.CLIENTE, 403)):
            self.client.force_login(self._usuario(rol))
            self.assertEqual(self.client.get(url).status_code, esperado, rol)

    def test_la_pantalla_muestra_el_interruptor_de_cada_producto(self):
        self._sin_campana()
        self._agotar(23)
        self.client.force_login(self._usuario(Usuario.Rol.COCINERO))
        html = self.client.get(reverse("whatsapp:agotados")).content.decode()
        self.assertIn("Se acabó hoy", html)
        self.assertIn("Sopa sola", html)
        self.assertIn("agotado-fila--off", html)
        self.assertIn(reverse("pedidos:cocina"), html)
        self.assertRegex(html, r'name="hay" value="1" data-autosubmit\s+aria-label="Hay Sopa sola hoy"')

    def test_apagar_y_prender_y_volver_a_la_misma_fila(self):
        from apps.productos.models import Producto

        self.client.force_login(self._usuario(Usuario.Rol.COCINERO))
        producto = SimpleNamespace(pk=23, nombre="Sopa sola")
        with mock.patch("apps.whatsapp.views.get_object_or_404", return_value=producto) as buscar:
            url = reverse("whatsapp:agotados")
            respuesta = self.client.post(url, {"producto": "23", "franja": str(self.almuerzo.pk)})
            self.assertEqual(respuesta.status_code, 302)
            self.assertEqual(
                respuesta["Location"], f"{url}?franja={self.almuerzo.pk}#p-{self.almuerzo.pk}-23"
            )
            self.assertEqual(services.productos_agotados(), {23})
            self.assertEqual(ProductoAgotadoDia.objects.get().marcado_por_id, Usuario.objects.get(rol=Usuario.Rol.COCINERO).pk)
            self.client.post(url, {"producto": "23", "hay": "1", "franja": "x"})
            self.assertEqual(services.productos_agotados(), set())
        buscar.assert_called_with(Producto, pk="23")


class FiltroSeAcaboHoyTests(SeAcaboHoyBase):
    """Una franja a la vez: la elegida o, sin elegir, la que atiende ahora."""

    def setUp(self):
        super().setUp()
        parche = mock.patch("apps.notificaciones.context_processors.Notificacion.objects")
        parche.start().filter.return_value.select_related.return_value.__getitem__.return_value = []
        self.addCleanup(parche.stop)
        self.rapidas = Franja.objects.create(
            nombre="Comidas rápidas", clave="rapidas-filtro", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(18, 0), hora_fin=time(22, 0),
        )
        ItemMenu.objects.create(franja=self.rapidas, nombre="Pechuga asada", producto_id=25, precio=1)
        self.client.force_login(Usuario.objects.create_user(
            username="cocina-filtro", password="x", rol=Usuario.Rol.COCINERO,
        ))
        self.url = reverse("whatsapp:agotados")

    def test_sin_elegir_abre_la_franja_que_atiende_ahora(self):
        html = self.client.get(self.url).content.decode()
        self.assertIn("Sopa sola", html)
        self.assertIn(f'?franja={self.rapidas.pk}"', html)
        self.assertNotIn(f'id="p-{self.rapidas.pk}-25"', html)

    def test_el_filtro_muestra_solo_esa_franja(self):
        html = self.client.get(self.url, {"franja": self.rapidas.pk}).content.decode()
        self.assertIn(f'id="p-{self.rapidas.pk}-25"', html)
        self.assertNotIn("Sopa sola", html)

    def test_filtro_invalido_cae_en_la_franja_vigente(self):
        html = self.client.get(self.url, {"franja": "abc"}).content.decode()
        self.assertIn("Sopa sola", html)


class PreguntaSiHayDeteccionTests(SimpleTestCase):
    def test_reconoce_la_pregunta(self):
        for texto in (
            "Tienes mazorcada?", "Hola veci\nTienes mazorcada?", "hola veci, ¿hay empanadas?",
            "será que aún hay sopa", "buenas tardes tienen perros?", "quisiera saber si hay jugo",
        ):
            self.assertTrue(intenciones.pregunta_si_hay(texto), texto)

    def test_no_confunde_otras_frases(self):
        for texto in (
            "¿qué hay hoy?", "que tienes", "hay que pagar", "mi hijo tiene hambre", "hay?",
            "2 almuerzos", "tiene que ser antes de las 12", "hola veci",
        ):
            self.assertFalse(intenciones.pregunta_si_hay(texto), texto)

    def test_distingue_el_servicio_del_producto(self):
        self.assertTrue(intenciones.pregunta_por_producto("¿aún hay sopa?"))
        self.assertFalse(intenciones.pregunta_por_producto("¿aún hay servicio?"))
        self.assertFalse(intenciones.pregunta_por_producto("¿aún hay servicio de almuerzo?"))


class PreguntaSiHayTests(TestCase):
    """«Hola veci / Tienes mazorcada?»: sí hay, y sigue el pedido."""

    CATALOGO = [
        {"producto_id": 31, "nombre": "Mazorcada", "precio": Decimal("18000")},
        {"producto_id": 32, "nombre": "Menú 1", "precio": Decimal("14000")},
    ]

    def setUp(self):
        for nombre, valor in (
            ("catalogo_vigente", self.CATALOGO), ("opciones_otro_horario", []),
            ("franjas_sin_sopa", set()), ("productos_agotados", set()),
            ("metodos_pago_bot", METODOS), ("carga_a_cuenta", False),
            ("saldo_por_recordar", Decimal("0")), ("franja_abierta_sin_productos", None),
        ):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)
        parche = mock.patch.object(services.ia, "ia_habilitada", return_value=True)
        parche.start()
        self.addCleanup(parche.stop)
        self.conv = Conversacion.objects.create(numero="573001119944")

    def _responder(self, texto, **datos_ia):
        datos = {
            "intencion": "otro", "items": [], "dudas": [], "fuera_de_horario": [],
            "no_disponibles": [], "cambios_no_permitidos": [], "entrega_tipo": "",
            "entrega_hora": "", "apartamento": "", "pago_metodo": "", "pago_valor": -1,
            "pago_referencia": "", **datos_ia,
        }
        with mock.patch.object(services.ia, "interpretar_mensaje", return_value=datos):
            services._responder_automatico(conversacion=self.conv, texto=texto)
        return Envio.objects.filter(numero=self.conv.numero).order_by("-pk").first().texto

    def test_saludo_y_pregunta_responde_que_si_y_sigue_el_pedido(self):
        texto = self._responder("Hola veci\nTienes mazorcada?")
        self.assertIn("¡Sí, tenemos *Mazorcada* a $18.000!", texto)
        self.assertNotIn("Bienvenido", texto)
        borrador = BorradorPedido.objects.get(conversacion=self.conv)
        self.assertEqual([(i["nombre"], i["cantidad"]) for i in borrador.items], [("Mazorcada", 1)])

    def test_si_la_ia_entiende_el_pedido_tambien_dice_que_si(self):
        texto = self._responder(
            "tienes mazorcada?", intencion="pedido",
            items=[{"nombre_catalogo": "Mazorcada", "cantidad": 1, "observaciones": ""}],
        )
        self.assertIn("¡Sí, tenemos *Mazorcada* a $18.000!", texto)

    def test_un_pedido_normal_no_lleva_el_si(self):
        texto = self._responder(
            "una mazorcada", intencion="pedido",
            items=[{"nombre_catalogo": "Mazorcada", "cantidad": 1, "observaciones": ""}],
        )
        self.assertNotIn("Sí, tenemos", texto)

    def test_lo_que_no_esta_se_dice_en_vez_del_saludo(self):
        texto = self._responder("Hola veci\ntienes pizza?", no_disponibles=["pizza"])
        self.assertIn("No tengo «pizza»", texto)
        self.assertNotIn("Bienvenido", texto)
        self.assertFalse(BorradorPedido.objects.filter(conversacion=self.conv).exists())

    def test_sin_producto_reconocido_conserva_el_saludo(self):
        self.assertIn("Bienvenido", self._responder("Hola veci\ntienes cambio de 50?"))
        self.assertFalse(BorradorPedido.objects.filter(conversacion=self.conv).exists())

    def test_menu_con_numero_no_se_confunde_con_la_cantidad(self):
        self.assertIsNone(services._producto_preguntado("tienes 1 almuerzo?", self.CATALOGO))


    def test_el_si_lleva_el_precio_de_cada_producto(self):
        self.assertEqual(
            respuestas.texto_si_hay([("Gaseosa", "3000"), ("Jugo", Decimal("4500"))]),
            "¡Sí, tenemos *Gaseosa* a $3.000 y *Jugo* a $4.500! 🙌 Te voy tomando el pedido.",
        )
        self.assertIn("*Gaseosa*!", respuestas.texto_si_hay(["Gaseosa"]))


class AgregarMientrasPideTests(TestCase):
    """«¿Cómo pagas?» y el cliente responde «y una gaseosa» o «¿tienes gaseosa?»:
    antes se le repetía la pregunta del pago y la gaseosa se perdía."""

    CATALOGO = [
        {"producto_id": 31, "nombre": "Mazorcada", "precio": Decimal("18000")},
        {"producto_id": 33, "nombre": "Gaseosa", "precio": Decimal("3000")},
    ]

    def setUp(self):
        for nombre, valor in (
            ("catalogo_vigente", self.CATALOGO), ("opciones_otro_horario", []),
            ("franjas_sin_sopa", set()), ("productos_agotados", set()),
            ("metodos_pago_bot", METODOS), ("carga_a_cuenta", False),
            ("saldo_por_recordar", Decimal("0")), ("franja_abierta_sin_productos", None),
            ("pedido_del_dia", None),
        ):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)
        parche = mock.patch.object(services.ia, "ia_habilitada", return_value=True)
        parche.start()
        self.addCleanup(parche.stop)
        self.conv = Conversacion.objects.create(numero="573001119955", cliente_id=7)

    def _ia(self, **datos_ia):
        return {
            "intencion": "pedido", "items": [], "dudas": [], "fuera_de_horario": [],
            "no_disponibles": [], "cambios_no_permitidos": [], "entrega_tipo": "",
            "entrega_hora": "", "apartamento": "", "pago_metodo": "", "pago_valor": -1,
            "pago_referencia": "", **datos_ia,
        }

    def _item(self, nombre):
        return [{"nombre_catalogo": nombre, "cantidad": 1, "observaciones": ""}]

    def _ultimo_envio(self):
        return Envio.objects.filter(numero=self.conv.numero).order_by("-pk").first().texto

    def _pedir_mazorcada(self):
        datos = self._ia(items=self._item("Mazorcada"))
        with mock.patch.object(services.ia, "interpretar_mensaje", return_value=datos):
            services._responder_automatico(conversacion=self.conv, texto="una mazorcada")
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_METODO_PAGO)

    def _responder_pago(self, texto, datos):
        with mock.patch.object(services.ia, "interpretar_mensaje", return_value=datos) as ia_mock:
            services._procesar_respuesta_metodo_pago(conversacion=self.conv, texto=texto)
        self.conv.refresh_from_db()
        return ia_mock

    def _nombres(self):
        borrador = services.obtener_borrador_abierto(self.conv)
        return [(it["nombre"], it["cantidad"]) for it in borrador.items], borrador

    def test_y_una_gaseosa_se_agrega_y_vuelve_a_preguntar_el_pago(self):
        self._pedir_mazorcada()
        ia_mock = self._responder_pago("y una gaseosa", self._ia(items=self._item("Gaseosa")))
        ia_mock.assert_called_once()
        nombres, _ = self._nombres()
        self.assertEqual(nombres, [("Mazorcada", 1), ("Gaseosa", 1)])
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_METODO_PAGO)
        self.assertIn("¿Cómo pagas?", self._ultimo_envio())
        self.assertNotIn("No te entendí", self._ultimo_envio())

    def test_medio_y_producto_juntos_anota_los_dos_y_muestra_el_resumen(self):
        self._pedir_mazorcada()
        self._responder_pago("nequi, y una gaseosa porfa", self._ia(items=self._item("Gaseosa")))
        nombres, borrador = self._nombres()
        self.assertEqual(nombres, [("Mazorcada", 1), ("Gaseosa", 1)])
        self.assertEqual(borrador.metodo_pago_id, 2)
        self.assertEqual(self.conv.estado, Conversacion.Estado.ESPERANDO_CONFIRMACION)
        texto = self._ultimo_envio()
        self.assertIn("1x Gaseosa", texto)
        self.assertIn("$21.000", texto)

    def test_pregunta_si_hay_responde_con_precio_y_lo_agrega(self):
        self._pedir_mazorcada()
        self._responder_pago("tienes gaseosa?", self._ia(intencion="otro"))
        texto = self._ultimo_envio()
        self.assertIn("¡Sí, tenemos *Gaseosa* a $3.000!", texto)
        self.assertIn("¿Cómo pagas?", texto)
        nombres, _ = self._nombres()
        self.assertEqual(nombres, [("Mazorcada", 1), ("Gaseosa", 1)])

    def test_solo_el_medio_no_pasa_por_la_ia(self):
        self._pedir_mazorcada()
        ia_mock = self._responder_pago("nequi", self._ia())
        ia_mock.assert_not_called()
        self.assertEqual(self.conv.estado, Conversacion.Estado.ESPERANDO_CONFIRMACION)

    def test_preguntas_del_pago_siguen_siendo_del_pago(self):
        """«¿Tienes Nequi?» anota el medio y «¿tienes cambio de 50?», el billete."""
        for texto, metodo, billete in (("tienes nequi?", 2, None), ("tienes cambio de 50?", 1, 50000)):
            with self.subTest(texto=texto):
                BorradorPedido.objects.all().delete()
                self.conv.estado = Conversacion.Estado.BOT_ACTIVO
                self.conv.save()
                self._pedir_mazorcada()
                ia_mock = self._responder_pago(texto, self._ia())
                ia_mock.assert_not_called()
                _, borrador = self._nombres()
                self.assertEqual(borrador.metodo_pago_id, metodo)
                self.assertEqual(services.billete_del_borrador(borrador), billete)

    def test_pedido_en_lista_suma_las_lineas_iguales(self):
        """Caso real (15 nov): «Caldo de costilla .1 / Caldo de costilla 1 / Carne en
        bistec 1» eran dos caldos; la IA devolvía uno solo."""
        texto = "Caldo de costilla .1\nCaldo de costilla 1\nCarne en bistec 1"
        self.assertEqual(
            intenciones.lineas_nombre_cantidad(texto),
            [("caldo de costilla", 1), ("caldo de costilla", 1), ("carne en bistec", 1)],
        )
        items = [{"nombre": "Caldo de costilla", "cantidad": 1, "observaciones": ""},
                 {"nombre": "Carne en bistec", "cantidad": 1, "observaciones": ""}]
        salida = services._lineas_repetidas_suman(items, texto)
        self.assertEqual([(i["nombre"], i["cantidad"]) for i in salida],
                         [("Caldo de costilla", 2), ("Carne en bistec", 1)])
        # Si la IA ya devolvió los dos, no se duplica.
        items[0]["cantidad"] = 2
        self.assertEqual(services._lineas_repetidas_suman(items, texto)[0]["cantidad"], 2)
        # Una sola línea por producto no cambia nada.
        self.assertEqual(services._lineas_repetidas_suman(items, "Caldo de costilla 1"), items)

    def test_bebida_escogida_va_en_el_plato_no_aparte(self):
        """Caso real (15 nov): «Para tu Carne en bistec escoge: chocolate o jugo» y
        el cliente responde «jugo de mora»: es la bebida del plato, no otro jugo."""
        carne = services._marcar_opciones({
            "nombre": "Carne en bistec", "cantidad": 1, "observaciones": "",
            "opciones": [["chocolate", "jugo"], ["pan", "arepa"]],
        })
        self.assertFalse(carne["opciones_ok"])
        jugo = {"nombre": "Jugo de mora", "cantidad": 1, "observaciones": "", "opciones": []}
        salida = services._plegar_opcion_escogida({"Carne en bistec": carne}, [jugo], "jugo de mora", [])
        self.assertEqual(salida, [])
        self.assertIn("jugo de mora", carne["observaciones"])
        self.assertIn("pan o arepa", carne["falta_elegir"])
        # «Y otro jugo aparte» sí es un producto más.
        carne = services._marcar_opciones({**carne, "observaciones": ""})
        salida = services._plegar_opcion_escogida({"Carne en bistec": carne}, [dict(jugo)], "y otro jugo de mora", [])
        self.assertEqual([i["nombre"] for i in salida], ["Jugo de mora"])
        # Si el plato ya tiene su bebida, el jugo es aparte.
        carne = services._marcar_opciones({**carne, "observaciones": "chocolate, pan"})
        salida = services._plegar_opcion_escogida({"Carne en bistec": carne}, [dict(jugo)], "jugo de mora", [])
        self.assertEqual([i["nombre"] for i in salida], ["Jugo de mora"])

    def test_cual_es_la_llave_da_el_numero_y_sigue_con_nequi(self):
        self._pedir_mazorcada()
        ia_mock = self._responder_pago("¿cuál es la llave?", self._ia())
        ia_mock.assert_not_called()
        _, borrador = self._nombres()
        self.assertEqual(borrador.metodo_pago_id, 2)
        self.assertEqual(self.conv.estado, Conversacion.Estado.ESPERANDO_CONFIRMACION)
        texto = self._ultimo_envio()
        self.assertIn(respuestas.NUMERO_PAGOS, texto)
        self.assertIn("1x Mazorcada", texto)

    def test_a_que_numero_da_el_numero_y_vuelve_a_preguntar(self):
        self._pedir_mazorcada()
        self._responder_pago("a que numero le pago?", self._ia())
        self.assertEqual(self.conv.estado, Conversacion.Estado.PIDIENDO_METODO_PAGO)
        texto = self._ultimo_envio()
        self.assertIn(respuestas.NUMERO_PAGOS, texto)
        self.assertIn("¿Cómo pagas?", texto)

    def test_la_llave_es_nequi(self):
        for texto in ("por la llave", "llave bre b", "pago por bre-b", "Llave"):
            with self.subTest(texto=texto):
                self.assertEqual(intenciones.detectar_metodo_pago(texto, METODOS), 2)
        self.assertTrue(intenciones.pregunta_datos_pago("cual es la llave"))
        self.assertFalse(intenciones.pregunta_datos_pago("nequi"))

    def test_menciona_producto(self):
        self.assertTrue(services._menciona_producto("ah y una gaseosa", self.CATALOGO))
        self.assertTrue(services._menciona_producto("2 MAZORCADAS", self.CATALOGO))
        for texto in ("nequi", "efectivo, con un billete de 50", "transferencia porfa", "1"):
            with self.subTest(texto=texto):
                self.assertFalse(services._menciona_producto(texto, self.CATALOGO))

class PagoDivididoDeteccionTests(SimpleTestCase):
    def _detectar(self, texto, **kw):
        return intenciones.detectar_pago_dividido(texto, METODOS, **kw)

    def test_el_mensaje_real_sin_nombrar_el_medio_asume_nequi(self):
        self.assertEqual(
            self._detectar("Le puedo enviar 17 mil y aquí le doy los mil"), [(2, 17000), (1, 1000)],
        )

    def test_otras_formas_de_decirlo(self):
        for texto, esperado in (
            ("17 mil por nequi y 1 mil en efectivo", [(2, 17000), (1, 1000)]),
            ("10.000 por daviplata y el resto en efectivo", [(3, 10000), (1, None)]),
            ("5 mil en efectivo y lo demás por nequi", [(1, 5000), (2, None)]),
            ("17 nequi el resto efectivo", [(2, 17000), (1, None)]),
            ("mitad nequi y mitad efectivo", [(2, "mitad"), (1, "mitad")]),
            ("parte nequi parte efectivo", [(2, None), (1, None)]),
            ("Le transfiero 8 mil, y le doy 2 mil", [(2, 8000), (1, 2000)]),
        ):
            self.assertEqual(self._detectar(texto), esperado, texto)

    def test_no_confunde_otras_frases(self):
        for texto in (
            "por nequi", "efectivo", "pago con 50 mil", "3 almuerzos por nequi y 1 perro en efectivo",
            "pago por nequi y le doy las gracias a la señora", "nequi o efectivo", "20 mil",
            "me mandan 2 perros y pago en efectivo",
        ):
            self.assertIsNone(self._detectar(texto), texto)

    def test_con_solo_pago_no_acepta_un_pedido_en_el_mismo_mensaje(self):
        texto = "otro perro, 17 nequi y 1 efectivo"
        self.assertEqual(self._detectar(texto), [(2, 17000), (1, 1000)])
        self.assertIsNone(self._detectar(texto, solo_pago=True))

    def test_reparte_contra_el_total(self):
        repartir = intenciones.repartir_pago
        self.assertEqual(repartir([(2, 17000), (1, 1000)], 18000), [(2, 17000), (1, 1000)])
        self.assertEqual(repartir([(2, 17000), (1, 1000)], 20000), [(2, 17000), (1, 3000)])
        self.assertEqual(repartir([(1, None), (2, 5000)], 18000), [(2, 5000), (1, 13000)])
        self.assertEqual(repartir([(2, "mitad"), (1, "mitad")], 18000), [(2, 9000), (1, 9000)])
        self.assertIsNone(repartir([(2, 18000), (1, None)], 18000))
        self.assertIsNone(repartir([(2, None), (1, None)], 18000))


class PagoDivididoEnElPedidoTests(SeAcaboHoyBase):
    MENSAJE = "Le puedo enviar 7 mil y aquí le doy los mil"

    def _borrador_pidiendo_pago(self, **kw):
        borrador = BorradorPedido.objects.create(
            conversacion=self.conv, cliente_id=999, items=[{
                "nombre": "Bandeja menu 1", "producto_id": 24, "cantidad": 2, "precio_unitario": "4000",
                "observaciones": "", "salsas_ok": True, "sabores_ok": True, "opciones_ok": True,
            }], **kw,
        )
        return borrador

    def _enviado(self, funcion, **kw):
        with mock.patch.object(services, "encolar_envio") as enc:
            funcion(conversacion=self.conv, **kw)
        return enc.call_args.kwargs["texto"]

    def test_al_preguntar_como_paga_lo_muestra_en_el_resumen(self):
        borrador = self._borrador_pidiendo_pago()
        texto = self._enviado(services._procesar_respuesta_metodo_pago, texto=self.MENSAJE)
        self.assertIn("💳 Pago: $7.000 por Nequi y $1.000 por Efectivo", texto)
        self.assertIn("¿Confirmas?", texto)
        borrador.refresh_from_db()
        self.assertEqual(borrador.metodo_pago_id, 2)

    def test_si_no_da_valores_pregunta_cuanto(self):
        self._borrador_pidiendo_pago()
        texto = self._enviado(services._procesar_respuesta_metodo_pago, texto="parte nequi parte efectivo")
        self.assertIn("¿Cuánto pagas por cada medio?", texto)

    def test_el_resumen_se_puede_corregir_con_un_pago_dividido(self):
        self._borrador_pidiendo_pago(metodo_pago_id=1, observaciones="Paga con: 50000")
        texto = self._enviado(services._procesar_confirmacion, texto=self.MENSAJE)
        self.assertIn("$7.000 por Nequi y $1.000 por Efectivo", texto)
        self.assertNotIn("vueltas", texto)
        self.assertIsNone(services.billete_del_borrador(services.obtener_borrador_abierto(self.conv)))

    def test_si_el_total_cambia_se_ajusta_lo_que_falta(self):
        borrador = self._borrador_pidiendo_pago(observaciones="Pago dividido: 2:7000|1")
        self.assertEqual(services.partes_del_borrador(borrador), [("Nequi", 7000), ("Efectivo", 1000)])
        borrador.items[0]["cantidad"] = 3
        self.assertEqual(services.partes_del_borrador(borrador), [("Nequi", 7000), ("Efectivo", 5000)])
        borrador.items[0]["cantidad"] = 1
        self.assertIsNone(services.partes_del_borrador(borrador))

    def test_al_confirmar_queda_en_la_nota_y_el_medio_es_el_digital(self):
        self._borrador_pidiendo_pago(metodo_pago_id=2, observaciones="Pago dividido: 2:7000|1")
        pedido = SimpleNamespace(pk=70, total=Decimal("8000"), observaciones="")
        with mock.patch.object(services, "crear_pedido", return_value=pedido) as crear, \
                mock.patch.object(services, "_se_acabo_algo_del_pedido", return_value=False), \
                mock.patch("apps.whatsapp_bot.services.Cliente.objects") as clientes, \
                mock.patch("apps.whatsapp_bot.services.MetodoPago.objects") as medios, \
                mock.patch.object(services, "encolar_envio") as enc:
            clientes.filter.return_value.first.return_value = SimpleNamespace(pk=999)
            medios.filter.return_value.first.return_value = SimpleNamespace(pk=2, nombre="Nequi")
            services._procesar_confirmacion(conversacion=self.conv, texto="si")
        self.assertIn("💳 Paga $7.000 por Nequi y $1.000 por Efectivo.", crear.call_args.kwargs["observaciones"])
        self.assertIn("💳 Pago: $7.000 por Nequi y $1.000 por Efectivo.", enc.call_args.kwargs["texto"])

    def test_despues_de_confirmar_se_anota_en_el_pedido_de_hoy(self):
        pedido = SimpleNamespace(pk=70, estado="recibido", total=Decimal("8000"))
        with mock.patch.object(services, "pedido_del_dia", return_value=pedido), \
                mock.patch.object(services, "saldo_pedido", return_value=Decimal("8000")), \
                mock.patch.object(services, "tiene_conversion_a_cuenta", return_value=False), \
                mock.patch.object(services, "anotar_pago_dividido") as anotar, \
                mock.patch.object(services, "encolar_envio") as enc:
            respondio = services._responder_pago_dividido(conversacion=self.conv, texto=self.MENSAJE)
        self.assertTrue(respondio)
        anotar.assert_called_once_with(
            pedido, partes=[("Nequi", 7000), ("Efectivo", 1000)], metodo_pago_id=2,
        )
        self.assertIn("Listo, lo anoté: $7.000 por Nequi y $1.000 por Efectivo", enc.call_args.kwargs["texto"])

    def test_sin_pedido_no_responde(self):
        with mock.patch.object(services, "pedido_del_dia", return_value=None):
            self.assertFalse(services._responder_pago_dividido(conversacion=self.conv, texto=self.MENSAJE))

    def test_comprobante_solo_mientras_falte_la_parte_digital(self):
        pedido = SimpleNamespace(
            estado="recibido", observaciones="Bot. 💳 Paga $7.000 por Nequi y $1.000 por Efectivo.",
        )
        with mock.patch.object(services, "tiene_conversion_a_cuenta", return_value=False), \
                mock.patch.object(services, "saldo_pedido") as saldo:
            saldo.return_value = Decimal("8000")
            self.assertTrue(services._debe_pedir_comprobante(pedido))
            saldo.return_value = Decimal("1000")
            self.assertFalse(services._debe_pedir_comprobante(pedido))


class UnMenuDeCadaUnoTests(SeAcaboHoyBase):
    """Caso real: «un menú de cada uno» salió como 2 Menú 2 y las 2 bandejas, con un
    comentario de la IA en la nota, y con un menú apagado en Productos."""

    def _datos(self, items=(), **kw):
        return {
            "intencion": "pedido", "dudas": [], "fuera_de_horario": [], "no_disponibles": [],
            "cambios_no_permitidos": [], "entrega_tipo": "", "entrega_hora": "", "apartamento": "",
            "pago_metodo": "", "pago_valor": -1, "pago_referencia": "", "_meta": {"modelo": "h"},
            "items": [{"nombre_catalogo": n, "cantidad": c, "observaciones": o} for n, c, o in items], **kw,
        }

    IA_CONFUNDIDA = (
        ("Menú 2", 1, ""),
        ("Menú 2", 1, "cliente pidió 'un menú de cada uno' pero hay múltiples menús disponibles"),
        ("Bandeja menu 1", 1, ""),
        ("Bandeja menu 2", 1, ""),
    )

    def _responder(self, texto, datos=None):
        with override_settings(WHATSAPP_IA={"ENABLED": True}), \
                mock.patch.object(ia, "interpretar_mensaje", return_value=datos or self._datos(self.IA_CONFUNDIDA)), \
                mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto=texto)
        return enc.call_args.kwargs["texto"]

    def _items(self):
        borrador = services.obtener_borrador_abierto(self.conv)
        return {it["nombre"]: it["cantidad"] for it in borrador.items} if borrador else {}

    def test_detecta_de_cada_uno(self):
        for texto, n in (("un menú de cada uno", 1), ("Me das uno de cada uno", 1), ("uno de cada menú", 1),
                         ("2 almuerzos de cada uno", 2), ("dos de cada uno", 2)):
            self.assertEqual(intenciones.pide_de_cada_menu(texto), n, texto)
        for texto in ("un jugo de cada uno", "una bandeja de cada una", "menú 1", "de cada cosa un poco"):
            self.assertEqual(intenciones.pide_de_cada_menu(texto), 0, texto)

    def test_es_una_unidad_de_cada_menu_sin_bandejas(self):
        self._responder("me regalas un menú de cada uno")
        self.assertEqual(self._items(), {"Menú 1": 1, "Menú 2": 1})

    def test_dos_de_cada_uno(self):
        self._responder("dos de cada uno", self._datos((("Menú 1", 2, ""), ("Menú 2", 2, ""))))
        self.assertEqual(self._items(), {"Menú 1": 2, "Menú 2": 2})

    def test_conserva_lo_demas_que_pidio(self):
        datos = self._datos((("Menú 1", 1, "sin cebolla"), ("Sopa sola", 1, "")))
        self._responder("un menú de cada uno y una sopa sola", datos)
        self.assertEqual(self._items(), {"Sopa sola": 1, "Menú 1": 1, "Menú 2": 1})
        borrador = services.obtener_borrador_abierto(self.conv)
        notas = {it["nombre"]: it["observaciones"] for it in borrador.items}
        self.assertEqual(notas["Menú 1"], "sin cebolla")

    def test_si_dice_bandeja_no_se_toca(self):
        datos = self._datos((("Bandeja menu 1", 1, ""), ("Bandeja menu 2", 1, "")))
        self._responder("una bandeja de cada una", datos)
        self.assertEqual(self._items(), {"Bandeja menu 1": 1, "Bandeja menu 2": 1})

    def test_otro_producto_de_cada_uno_no_se_vuelve_menu(self):
        datos = self._datos((("Sopa sola", 2, ""),))
        self._responder("dos sopas, una de cada una", datos)
        self.assertEqual(self._items(), {"Sopa sola": 2})

    def test_con_un_menu_agotado_avisa_y_sigue_con_el_que_queda(self):
        self._agotar(21)
        texto = self._responder("un menú de cada uno")
        self.assertIn("Hoy se nos agotó el *Menú 1*. Solo queda el *Menú 2*.", texto)
        self.assertEqual(self._items(), {"Menú 2": 1})

    def test_si_no_queda_ninguno_lo_dice_y_no_arma_pedido(self):
        self._agotar(21, 22)
        self.assertIn("Hoy ya se nos agotaron los menús", self._responder("un menú de cada uno"))
        self.assertEqual(self._items(), {})

    def test_si_pide_el_agotado_le_dice_cual_queda(self):
        self._agotar(21)
        texto = self._responder("quiero el menú 1", self._datos(fuera_de_horario=["Menú 1"]))
        self.assertIn("Hoy se nos agotó el *Menú 1*. Solo queda el *Menú 2*.", texto)
        self.assertEqual(texto.count("Menú 1"), 1)
        self.assertEqual(self._items(), {})

    def test_aunque_la_ia_no_lo_marque_le_dice_cual_queda(self):
        self._agotar(21)
        datos = self._datos(no_disponibles=["menú 1"])
        texto = self._responder("me manda un menú 1", datos)
        self.assertIn("Solo queda el *Menú 2*", texto)
        self.assertNotIn("menú 1", texto)

    def test_pide_el_otro_menu_y_no_molesta_con_el_agotado(self):
        self._agotar(21)
        texto = self._responder("un menú 2", self._datos((("Menú 2", 1, ""),)))
        self.assertNotIn("agotó", texto)
        self.assertEqual(self._items(), {"Menú 2": 1})

    def test_un_menu_que_hoy_no_se_ofrece_no_es_agotado(self):
        self.menu_dia.contenido[str(self.menu1.pk)]["incluir"] = False
        self.menu_dia.save()
        self._agotar(21)
        self.assertEqual(services._menus_agotados_hoy(), [])

    def test_la_nota_nunca_lleva_comentarios_de_la_ia(self):
        for nota in ("1 cliente pidió 'un menú de cada uno'", "hay múltiples menús disponibles", "El cliente dijo algo ambiguo"):
            self.assertTrue(intenciones.parece_comentario_de_la_ia(nota), nota)
        for nota in ("sin cebolla", "con fruta", "para mi hijo, poca sal", "el arroz aparte"):
            self.assertFalse(intenciones.parece_comentario_de_la_ia(nota), nota)
        items, _ = services._resolver_items(
            [{"nombre_catalogo": "Menú 2", "cantidad": 1,
              "observaciones": "cliente pidió 'un menú de cada uno' pero hay múltiples menús"}],
            services.catalogo_vigente(),
        )
        self.assertEqual(items[0]["observaciones"], "")

    def test_el_prompt_lleva_las_reglas(self):
        prompt = ia._system_prompt(candidatos=[], contexto="")
        self.assertIn("un menú de cada uno", prompt)
        self.assertIn("NUNCA escribas ahí explicaciones", prompt)


class ApagadoEnProductosTests(SeAcaboHoyBase):
    """Lo apagado en Productos no se vende, aunque esté marcado en «Menú de hoy»."""

    def setUp(self):
        super().setUp()
        parche = mock.patch.object(services, "_productos_no_vendibles", _NO_VENDIBLES_ORIGINAL)
        parche.start()
        self.addCleanup(parche.stop)

    def _apagar(self, *ids):
        from apps.productos.models import Producto

        Producto.objects.filter.return_value = [
            p for p in Producto.objects.filter.return_value if p.pk not in ids
        ]

    def test_el_menu_apagado_no_se_vende_y_su_bandeja_tampoco(self):
        self._apagar(22)
        self.assertEqual(services.productos_agotados(), {22, 26})
        nombres = [c["nombre"] for c in services.catalogo_vigente()]
        self.assertNotIn("Menú 2", nombres)
        self.assertNotIn("Bandeja menu 2", nombres)
        self.assertIn("Menú 1", nombres)

    def test_el_menu_del_dia_no_lo_muestra(self):
        self._apagar(22)
        texto = services.texto_menu_vigente(self.almuerzo, self.menu_dia)
        self.assertNotIn("*Menú 2*", texto)
        self.assertIn("*Menú 1*", texto)

    def test_la_sopa_apagada_cuenta_como_sin_sopa(self):
        self._apagar(23)
        self.assertEqual(services.franjas_sin_sopa(), {self.almuerzo.pk})
        self.assertIn("Hoy ya no hay sopa", services.texto_menu_vigente(self.almuerzo, self.menu_dia))

    def test_el_especial_apagado_no_se_vende(self):
        self._apagar(25)
        self.assertNotIn("Pechuga asada", [c["nombre"] for c in services.catalogo_vigente()])

    def test_todo_prendido_no_marca_nada(self):
        self.assertEqual(services.productos_agotados(), set())

    def test_el_pedido_real_dice_cual_queda(self):
        self._apagar(22)
        datos = {
            "intencion": "pedido", "dudas": [], "fuera_de_horario": [], "no_disponibles": [],
            "cambios_no_permitidos": [], "entrega_tipo": "", "entrega_hora": "", "apartamento": "",
            "pago_metodo": "", "pago_valor": -1, "pago_referencia": "", "_meta": {"modelo": "h"},
            "items": [{"nombre_catalogo": "Menú 2", "cantidad": 2, "observaciones": ""},
                      {"nombre_catalogo": "Bandeja menu 1", "cantidad": 1, "observaciones": ""},
                      {"nombre_catalogo": "Bandeja menu 2", "cantidad": 1, "observaciones": ""}],
        }
        with override_settings(WHATSAPP_IA={"ENABLED": True}), \
                mock.patch.object(ia, "interpretar_mensaje", return_value=datos), \
                mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto="me regalas un menú de cada uno")
        self.assertIn("Hoy se nos agotó el *Menú 2*. Solo queda el *Menú 1*.", enc.call_args.kwargs["texto"])
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual({it["nombre"]: it["cantidad"] for it in borrador.items}, {"Menú 1": 1})


class DesayunoConLoQueIncluyeTests(TestCase):
    """«Desayuno completo con caldo o changua»: es con qué lo quiere, no otro
    producto. «Solo el desayuno completo» borra del resumen lo que sobra."""

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001117777", cliente_id=999)
        self.candidatos = [
            {"nombre": "Desayuno completo", "precio": Decimal("17000"), "producto_id": 41,
             "descripcion": "Incluye caldo o changua, huevos, chocolate o jugo, pan o arepa"},
            {"nombre": "Caldo de costilla", "precio": Decimal("7000"), "producto_id": 42},
            {"nombre": "Changua", "precio": Decimal("7000"), "producto_id": 43},
            {"nombre": "Arepa de huevo", "precio": Decimal("5000"), "producto_id": 44},
            {"nombre": "Huevo adicional", "precio": Decimal("2000"), "producto_id": 45, "adicional": True},
        ]
        for nombre, valor in (
            ("catalogo_vigente", self.candidatos),
            ("metodos_pago_bot", METODOS),
            ("saldo_por_recordar", Decimal("0")),
        ):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)

    def _item(self, nombre, observaciones="", cantidad=1):
        return {"nombre_catalogo": nombre, "cantidad": cantidad, "observaciones": observaciones}

    def _resolver(self, texto, *items):
        resueltos, _ = services._resolver_items(list(items), self.candidatos, texto=texto)
        return {it["nombre"]: it for it in resueltos}

    def test_caldo_enumerado_es_parte_del_desayuno(self):
        items = self._resolver(
            "Regalas un desayuno completo caldo de costilla huevos pericos chocolate y pan",
            self._item("Desayuno completo", "huevos pericos, chocolate, pan"),
            self._item("Caldo de costilla"),
        )
        self.assertEqual(list(items), ["Desayuno completo"])
        self.assertIn("caldo de costilla", items["Desayuno completo"]["observaciones"])
        self.assertTrue(items["Desayuno completo"]["opciones_ok"])

    def test_con_changua_es_parte_del_desayuno(self):
        items = self._resolver(
            "un desayuno completo con changua, huevos revueltos, chocolate y pan",
            self._item("Desayuno completo", "huevos revueltos, chocolate y pan"),
            self._item("Changua"),
        )
        self.assertEqual(list(items), ["Desayuno completo"])
        self.assertIn("changua", items["Desayuno completo"]["observaciones"])

    def test_con_un_caldo_tambien_es_parte(self):
        items = self._resolver(
            "un desayuno completo con un caldo",
            self._item("Desayuno completo"), self._item("Caldo de costilla"),
        )
        self.assertEqual(list(items), ["Desayuno completo"])

    def test_lo_pedido_aparte_se_sigue_cobrando(self):
        for texto in (
            "un desayuno completo y un caldo de costilla",
            "un desayuno completo más 2 caldos",
            "un desayuno completo y caldo aparte",
            "un caldo de costilla y un desayuno completo",
            "caldo de costilla y desayuno completo",
        ):
            with self.subTest(texto=texto):
                items = self._resolver(
                    texto, self._item("Desayuno completo"), self._item("Caldo de costilla"),
                )
                self.assertEqual(set(items), {"Desayuno completo", "Caldo de costilla"})

    def test_arepa_incluida_y_otra_aparte(self):
        items = self._resolver(
            "un desayuno completo con arepa y una arepa de huevo aparte",
            self._item("Desayuno completo", "arepa"), self._item("Arepa de huevo"),
        )
        self.assertEqual(set(items), {"Desayuno completo", "Arepa de huevo"})

    def test_adicional_nunca_se_vuelve_nota(self):
        items = self._resolver(
            "un desayuno completo con huevo adicional",
            self._item("Desayuno completo"), self._item("Huevo adicional"),
        )
        self.assertEqual(set(items), {"Desayuno completo", "Huevo adicional"})

    def test_producto_sin_descripcion_no_absorbe_nada(self):
        items = self._resolver(
            "changua con arepa de huevo", self._item("Changua"), self._item("Arepa de huevo"),
        )
        self.assertEqual(set(items), {"Changua", "Arepa de huevo"})

    def _borrador(self):
        items, _ = services._resolver_items([
            self._item("Desayuno completo", "huevos pericos, chocolate, pan"),
            self._item("Caldo de costilla"),
        ], self.candidatos)
        return BorradorPedido.objects.create(
            conversacion=self.conv, cliente_id=999, items=items, metodo_pago_id=METODOS[0][0],
        )

    def _corregir(self, texto, **datos):
        borrador = self._borrador()
        with mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_intencion_pedido(
                conversacion=self.conv, borrador=borrador, texto=texto,
                datos={"intencion": "pedido", "items": [], "fuera_de_horario": [], "apartamento": "",
                       "pago_metodo": "", "pago_valor": -1, "pago_referencia": "", **datos},
            )
        return services.obtener_borrador_abierto(self.conv), enc

    def test_solo_el_desayuno_borra_lo_que_sobra_y_conserva_la_nota(self):
        borrador, enc = self._corregir(
            "Solo el desayuno completo", items=[self._item("Desayuno completo")],
        )
        self.assertEqual([it["nombre"] for it in borrador.items], ["Desayuno completo"])
        nota = borrador.items[0]["observaciones"]
        self.assertIn("huevos pericos", nota)
        self.assertIn("caldo de costilla", nota)
        self.assertNotIn("$7.000", enc.call_args.kwargs["texto"])
        self.assertNotIn("Caldo de costilla", enc.call_args.kwargs["texto"])

    def test_solo_el_desayuno_aunque_la_ia_repita_el_caldo(self):
        borrador, _ = self._corregir(
            "Solo quiero el desayuno completo",
            items=[self._item("Desayuno completo"), self._item("Caldo de costilla")],
        )
        self.assertEqual([it["nombre"] for it in borrador.items], ["Desayuno completo"])

    def test_solo_el_desayuno_aunque_la_ia_no_devuelva_items(self):
        borrador, _ = self._corregir("Solo el desayuno completo", items=[])
        self.assertEqual([it["nombre"] for it in borrador.items], ["Desayuno completo"])

    def test_viene_incluida_une_las_dos_lineas(self):
        borrador, _ = self._corregir("El desayuno completo no viene con el caldo incluido")
        self.assertEqual([it["nombre"] for it in borrador.items], ["Desayuno completo"])
        self.assertIn("caldo de costilla", borrador.items[0]["observaciones"])

    def test_quitar_items_no_anota_lo_que_ya_no_quiere(self):
        borrador, _ = self._corregir("quítame el caldo", quitar_items=["Caldo de costilla"])
        self.assertEqual([it["nombre"] for it in borrador.items], ["Desayuno completo"])
        self.assertNotIn("caldo", borrador.items[0]["observaciones"])

    def test_quitar_items_ignora_lo_que_no_esta_en_el_pedido(self):
        borrador, _ = self._corregir("quítame la changua", quitar_items=["Changua", "Pizza"])
        self.assertEqual(len(borrador.items), 2)

    def test_quitar_lo_unico_cancela_el_borrador(self):
        borrador = self._borrador()
        borrador.items = borrador.items[1:]
        borrador.save()
        with mock.patch.object(services, "encolar_envio") as enc:
            services._procesar_intencion_pedido(
                conversacion=self.conv, borrador=borrador, texto="quítame el caldo",
                datos={"intencion": "pedido", "items": [], "quitar_items": ["Caldo de costilla"],
                       "fuera_de_horario": [], "apartamento": "", "pago_metodo": "",
                       "pago_valor": -1, "pago_referencia": ""},
            )
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))
        self.assertEqual(enc.call_args.kwargs["texto"], respuestas.texto_pedido_cancelado())

    def test_agregar_solo_un_jugo_no_borra_el_pedido(self):
        self.assertFalse(intenciones.pide_solo_esto("agrégame solo un caldo"))
        self.assertFalse(intenciones.pide_solo_esto("y otro solo con jugo"))
        self.assertTrue(intenciones.pide_solo_esto("únicamente el desayuno"))
        self.assertTrue(intenciones.pide_solo_esto("el desayuno y nada más"))

    def test_solo_sin_nombrar_nada_no_toca_el_pedido(self):
        borrador, _ = self._corregir("solo quería saber si ya abrieron")
        self.assertEqual(len(borrador.items), 2)

    def test_el_mensaje_de_correccion_llega_al_borrador_aunque_la_ia_diga_otro(self):
        borrador = self._borrador()
        self.assertTrue(services._corrige_el_borrador(borrador, {}, "Solo el desayuno completo"))
        self.assertFalse(services._corrige_el_borrador(borrador, {}, "solo quería saludar"))
        self.assertFalse(services._corrige_el_borrador(None, {}, "Solo el desayuno completo"))

    def test_esquema_y_prompt_piden_quitar_items(self):
        self.assertIn("quitar_items", ia.ESQUEMA_INTERPRETACION["required"])
        self.assertIn("«quitar_items»", ia._system_prompt(candidatos=self.candidatos, contexto=""))


class ArepaDeLaFranjaAbiertaTests(SimpleTestCase):
    """A las 9:30 «arepa rellena con huevos rancheros» es la de desayuno."""

    FRANJA_DESAYUNO = 1
    RELLENA = {"nombre": "Arepa rellena de desayuno", "precio": Decimal("9000"), "producto_id": 13,
               "franja_id": FRANJA_DESAYUNO, "descripcion": "Huevo, queso y jamón"}
    NOCHE = {"nombre": "Arepa rellena", "franja": SimpleNamespace(pk=3), "agotado": False, "producto_id": 30,
             "descripcion": "Carne o pollo desmechado, salchicha ranchera, jamón, queso"}
    TEXTO = "Me das 1 arepa rellena con huevos rancheros"

    def test_huevos_rancheros_no_la_confunde_con_la_de_ranchera(self):
        self.assertEqual(services._sin_confundibles([self.NOCHE], [self.RELLENA], self.TEXTO), [])

    def test_ranchera_sin_huevos_si_es_la_otra(self):
        self.assertEqual(
            services._sin_confundibles([self.NOCHE], [self.RELLENA], "una arepa rellena con ranchera"),
            [self.NOCHE],
        )

    def test_con_pollo_sigue_siendo_la_otra(self):
        self.assertEqual(
            services._sin_confundibles([self.NOCHE], [self.RELLENA], "arepa rellena de pollo"),
            [self.NOCHE],
        )

    def test_si_la_de_desayuno_se_acabo_avisa_eso_y_no_el_horario_de_la_noche(self):
        agotada = {**self.RELLENA, "franja": SimpleNamespace(pk=self.FRANJA_DESAYUNO), "agotado": True}
        otro = {"nombre": "Changua", "precio": Decimal("7000"), "producto_id": 14,
                "franja_id": self.FRANJA_DESAYUNO}
        self.assertEqual(services._sin_confundibles([self.NOCHE, agotada], [otro], self.TEXTO), [agotada])

    def test_agotada_de_otra_franja_no_le_quita_el_aviso(self):
        agotada = {**self.RELLENA, "franja": SimpleNamespace(pk=9), "agotado": True}
        otro = {"nombre": "Changua", "precio": Decimal("7000"), "producto_id": 14,
                "franja_id": self.FRANJA_DESAYUNO}
        self.assertIn(self.NOCHE, services._sin_confundibles([self.NOCHE, agotada], [otro], self.TEXTO))


class PagoSinConfirmarTests(TestCase):
    """Pidió y pagó, pero no respondió «sí» al resumen."""

    ITEM = {"producto_id": 41, "nombre": "Desayuno completo", "cantidad": 1, "precio_unitario": "17000",
            "observaciones": "chocolate, pan", "lleva_salsas": False, "salsas_ok": True,
            "lleva_sabores": False, "sabores_ok": True, "opciones_ok": True}
    NEQUI = 2
    EFECTIVO = 1

    def setUp(self):
        for nombre, valor in (
            ("catalogo_vigente", [{"nombre": "Desayuno completo", "precio": Decimal("17000"), "producto_id": 41}]),
            ("metodos_pago_bot", METODOS),
            ("carga_a_cuenta", False),
            ("saldo_por_recordar", Decimal("0")),
            ("_en_horario_de_recordar", True),
            ("notificar_imagen_whatsapp", None),
            ("notificar_pago_reportado", None),
            ("notificar_traspaso_whatsapp", None),
        ):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)
        self.conv = Conversacion.objects.create(
            numero="573001116666", estado=Conversacion.Estado.ESPERANDO_CONFIRMACION,
        )

    def _borrador(self, metodo=NEQUI, estado=BorradorPedido.Estado.ESPERANDO_CONFIRMACION):
        return BorradorPedido.objects.create(
            conversacion=self.conv, cliente_id=999, items=[self.ITEM], metodo_pago_id=metodo, estado=estado,
        )

    def _imagen(self, wamid="IMG-PAGO"):
        return EventoWhatsApp.objects.create(
            wamid=wamid, numero=self.conv.numero, tipo_mensaje=EventoWhatsApp.TipoMensaje.IMAGE,
            procesado=True,
        )

    def _envejecer(self, borrador, minutos):
        hace = timezone.now() - timedelta(minutes=minutos)
        BorradorPedido.objects.filter(pk=borrador.pk).update(actualizado_en=hace)
        Conversacion.objects.filter(pk=self.conv.pk).update(ultimo_mensaje_en=hace)
        borrador.refresh_from_db()
        self.conv.refresh_from_db()

    def _textos(self):
        return list(Envio.objects.filter(numero=self.conv.numero).values_list("texto", flat=True))

    def test_comprobante_sin_confirmar_le_pide_el_si(self):
        self._borrador()
        accion = services._procesar_imagen_entrante(conversacion=self.conv, evento=self._imagen())
        self.assertEqual(accion, "respuesta")
        self.assertEqual(self._textos(), [respuestas.texto_pago_sin_confirmar()])
        self.assertIn("*sí*", self._textos()[0])
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.ESPERANDO_CONFIRMACION)

    def test_avisa_al_personal_de_la_imagen(self):
        self._borrador()
        with self.captureOnCommitCallbacks(execute=True):
            services._procesar_imagen_entrante(conversacion=self.conv, evento=self._imagen())
        services.notificar_imagen_whatsapp.assert_called_once()

    def test_con_el_pedido_a_medias_le_pregunta_lo_que_falta(self):
        self.conv.estado = Conversacion.Estado.PIDIENDO_METODO_PAGO
        self.conv.save()
        self._borrador(metodo=None, estado=BorradorPedido.Estado.ESPERANDO_METODO_PAGO)
        services._procesar_imagen_entrante(conversacion=self.conv, evento=self._imagen())
        self.assertIn(respuestas.texto_pago_con_pedido_a_medias(), self._textos()[0])
        self.assertIn("Nequi", self._textos()[0])

    def test_en_efectivo_una_foto_no_es_un_pago(self):
        self._borrador(metodo=self.EFECTIVO)
        with mock.patch.object(services, "_pedido_con_saldo", return_value=None):
            services._procesar_imagen_entrante(conversacion=self.conv, evento=self._imagen())
        self.assertNotIn(respuestas.texto_pago_sin_confirmar(), self._textos())

    def test_ya_pague_por_texto_tambien_le_pide_el_si(self):
        self._borrador()
        with mock.patch.object(services, "_pedido_con_saldo") as con_saldo:
            services._procesar_intencion_pago(
                conversacion=self.conv, texto="ya te pagué",
                datos={"pago_valor": -1, "pago_metodo": ""},
            )
        con_saldo.assert_not_called()
        self.assertEqual(self._textos(), [respuestas.texto_pago_sin_confirmar()])
        self.assertIsNone(PagoReportado.objects.get(conversacion=self.conv).pedido_id)

    def _confirmar(self):
        pedido = SimpleNamespace(pk=77, total=Decimal("17000"), cliente_id=999, observaciones="")
        with mock.patch.object(services, "crear_pedido", return_value=pedido), \
                mock.patch.object(services, "Cliente") as Cliente, \
                mock.patch.object(services, "MetodoPago") as Metodo, \
                self.captureOnCommitCallbacks(execute=True):
            Cliente.objects.get.return_value = SimpleNamespace(pk=999)
            Metodo.Estado.ACTIVO = "activo"
            Metodo.objects.filter.return_value.first.return_value = SimpleNamespace(nombre="Nequi")
            services._procesar_confirmacion(conversacion=self.conv, texto="sí")

    def test_al_confirmar_el_comprobante_queda_con_su_pedido_y_no_le_cobra_otra_vez(self):
        self._borrador()
        services._procesar_imagen_entrante(conversacion=self.conv, evento=self._imagen())
        self._confirmar()
        pago = PagoReportado.objects.get(conversacion=self.conv)
        self.assertEqual(pago.pedido_id, 77)
        self.assertTrue(pago.es_comprobante_imagen)
        services.notificar_pago_reportado.assert_called_once()
        self.assertIn("Ya tengo tu pago", self._textos()[-1])
        self.assertNotIn(respuestas.texto_datos_pago(), self._textos()[-1])

    def test_al_confirmar_el_ya_pague_se_enlaza_sin_duplicar(self):
        self._borrador()
        services._procesar_intencion_pago(
            conversacion=self.conv, texto="ya te pagué", datos={"pago_valor": 17000, "pago_metodo": ""},
        )
        self._imagen()
        self._confirmar()
        pago = PagoReportado.objects.get(conversacion=self.conv)
        self.assertEqual(pago.pedido_id, 77)

    def test_sin_pago_al_confirmar_le_da_los_datos_como_siempre(self):
        self._borrador()
        self._confirmar()
        self.assertFalse(PagoReportado.objects.filter(conversacion=self.conv).exists())
        self.assertIn(respuestas.texto_datos_pago(), self._textos()[-1])

    def test_el_recordatorio_dice_que_ya_recibio_el_pago(self):
        borrador = self._borrador()
        self._imagen()
        self._envejecer(borrador, 10)
        self.assertEqual(services.recordar_borradores_estancados(minutos=5), 1)
        self.assertIn("Ya recibí tu pago", self._textos()[-1])
        self.assertTrue(self._textos()[-1].startswith(respuestas.ENCABEZADO_SEGUIR_PEDIDO))

    def test_el_recordatorio_sin_pago_no_lo_menciona(self):
        borrador = self._borrador()
        self._envejecer(borrador, 10)
        services.recordar_borradores_estancados(minutos=5)
        self.assertNotIn("Ya recibí tu pago", self._textos()[-1])

    def test_si_pago_y_vence_lo_toma_una_persona(self):
        borrador = self._borrador()
        self._imagen()
        self._envejecer(borrador, 45)
        with self.captureOnCommitCallbacks(execute=True):
            services.expirar_borradores_estancados(minutos=30)
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.ESPERA_HUMANO)
        motivo = services.notificar_traspaso_whatsapp.call_args.kwargs["motivo"]
        self.assertIn("1 × Desayuno completo", motivo)
        self.assertNotIn(respuestas.texto_pedido_expirado(), self._textos())

    def test_sin_pago_vence_como_siempre(self):
        borrador = self._borrador()
        self._envejecer(borrador, 45)
        services.expirar_borradores_estancados(minutos=30)
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.BOT_ACTIVO)
        self.assertIn(respuestas.texto_pedido_expirado(), self._textos())


class OpcionesEntreParentesisTests(SimpleTestCase):
    """La descripción real de la arepa de desayuno lleva opciones entre paréntesis."""

    AREPA = "Huevo(rancheros, pericos, revueltos o batidos), queso y jamón"

    def test_el_parentesis_es_un_solo_grupo(self):
        self.assertEqual(
            intenciones.opciones_de_descripcion(self.AREPA),
            [["rancheros", "pericos", "revueltos", "batidos"]],
        )

    def test_huevos_rancheros_ya_cumple_y_no_pregunta(self):
        grupos = intenciones.opciones_de_descripcion(self.AREPA)
        self.assertEqual(intenciones.opciones_pendientes(grupos, "huevos rancheros"), [])

    def test_sin_decir_cual_pregunta_las_cuatro(self):
        grupos = intenciones.opciones_de_descripcion(self.AREPA)
        self.assertEqual(intenciones.opciones_pendientes(grupos, ""), grupos)

    def test_parentesis_con_una_sola_cosa_no_es_una_opcion(self):
        self.assertEqual(intenciones.opciones_de_descripcion("Caldo (de costilla), huevos"), [])

    def test_sigue_leyendo_lo_que_va_fuera_del_parentesis(self):
        self.assertEqual(
            intenciones.opciones_de_descripcion("Huevo(pericos o batidos), chocolate o jugo"),
            [["pericos", "batidos"], ["chocolate", "jugo"]],
        )

    def test_la_descripcion_real_del_desayuno_no_cambia(self):
        self.assertEqual(
            intenciones.opciones_de_descripcion("Caldo, huevos, chocolate o jugo, arepa o pan"),
            [["chocolate", "jugo"], ["arepa", "pan"]],
        )


class ProductoConOtroNombreEnElBotTests(SimpleTestCase):
    """En Desayunos, la «Arepa rellena de desayuno» se llama «Arepa con huevo»."""

    AREPA = {"nombre": "Arepa con huevo", "nombre_producto": "Arepa rellena de desayuno",
             "precio": Decimal("9000"), "producto_id": 13, "franja_id": 2,
             "descripcion": "Huevo(rancheros, pericos, revueltos o batidos), queso y jamón"}
    NOCHE = {"nombre": "Arepa rellena", "franja": SimpleNamespace(pk=4), "agotado": False, "producto_id": 31,
             "nombre_producto": "Arepa rellena",
             "descripcion": "Carne o pollo desmechado, jamón, queso, tocineta"}
    TEXTO = "Me das 1 arepa rellena con huevos rancheros"

    def test_el_mensaje_real_no_recibe_el_horario_de_la_noche(self):
        self.assertEqual(services._sin_confundibles([self.NOCHE], [self.AREPA], self.TEXTO), [])

    def test_con_pollo_sigue_siendo_la_de_la_noche(self):
        self.assertEqual(
            services._sin_confundibles([self.NOCHE], [self.AREPA], "arepa rellena de pollo"), [self.NOCHE],
        )

    def test_la_ia_ve_los_dos_nombres(self):
        prompt = ia._system_prompt(candidatos=[self.AREPA], contexto="")
        self.assertIn("- «Arepa con huevo» — $9000 — también se llama: Arepa rellena de desayuno", prompt)

    def test_si_la_ia_lo_deja_como_no_disponible_se_rescata_por_el_otro_nombre(self):
        datos, en_duda = services._separar_dudas(
            {"items": [], "no_disponibles": ["arepa rellena"]}, [self.AREPA], self.TEXTO,
        )
        self.assertEqual(en_duda, [])
        self.assertEqual(datos["no_disponibles"], [])
        self.assertEqual(datos["items"][0]["nombre_catalogo"], "Arepa con huevo")

    def test_el_pedido_se_guarda_con_el_nombre_del_bot_y_sin_preguntar_el_huevo(self):
        items, faltan = services._resolver_items(
            [{"nombre_catalogo": "Arepa con huevo", "cantidad": 1, "observaciones": "huevos rancheros"}],
            [self.AREPA], texto=self.TEXTO,
        )
        self.assertEqual(faltan, [])
        self.assertEqual(items[0]["producto_id"], 13)
        self.assertTrue(items[0]["opciones_ok"])


class DescripcionRealDelDesayunoTests(SimpleTestCase):
    """El texto que queda en Productos para «Desayuno completo»."""

    DESCRIPCION = "Caldo o changua, huevos, chocolate o jugo, arepa o pan"
    CATALOGO = [
        {"nombre": "Desayuno completo", "precio": Decimal("17000"), "producto_id": 14, "descripcion": DESCRIPCION},
        {"nombre": "Caldo de costilla", "precio": Decimal("7000"), "producto_id": 1},
        {"nombre": "Changua", "precio": Decimal("7000"), "producto_id": 2},
    ]

    def _resolver(self, texto, nota, otro):
        items, _ = services._resolver_items(
            [{"nombre_catalogo": "Desayuno completo", "cantidad": 1, "observaciones": nota},
             {"nombre_catalogo": otro, "cantidad": 1, "observaciones": ""}],
            self.CATALOGO, texto=texto,
        )
        return items

    def test_con_changua_queda_una_linea_y_no_pregunta_nada(self):
        items = self._resolver("un desayuno completo con changua, chocolate y pan", "chocolate, pan", "Changua")
        self.assertEqual([it["nombre"] for it in items], ["Desayuno completo"])
        self.assertTrue(items[0]["opciones_ok"])

    def test_caldo_de_costilla_tambien_cuenta_como_la_eleccion(self):
        items = self._resolver(
            "desayuno completo caldo de costilla huevos pericos chocolate y pan",
            "huevos pericos, chocolate, pan", "Caldo de costilla",
        )
        self.assertEqual([it["nombre"] for it in items], ["Desayuno completo"])
        self.assertTrue(items[0]["opciones_ok"])

    def test_sin_decir_cual_pregunta_caldo_o_changua(self):
        items, _ = services._resolver_items(
            [{"nombre_catalogo": "Desayuno completo", "cantidad": 1, "observaciones": "chocolate, pan"}],
            self.CATALOGO, texto="un desayuno completo con chocolate y pan",
        )
        self.assertEqual(items[0]["falta_elegir"], "caldo o changua")

    def test_y_una_changua_aparte_se_cobra(self):
        items = self._resolver("un desayuno completo con caldo y una changua", "caldo", "Changua")
        self.assertEqual({it["nombre"] for it in items}, {"Desayuno completo", "Changua"})


class EspecialesConIdDeTextoTests(TestCase):
    """El formulario guardaba `producto_id` como texto («51»): los especiales salían
    del menú y del catálogo como si estuvieran agotados."""

    FECHA = date(2026, 11, 7)

    def setUp(self):
        self.franja = Franja.objects.create(
            nombre="Almuerzos prueba", clave="almuerzos-ids", tipo=Franja.Tipo.MENU,
            hora_inicio=time(11, 0), hora_fin=time(16, 0),
        )
        self.menu = MenuDia.objects.create(
            fecha=self.FECHA, franja=self.franja, estado=MenuDia.Estado.PUBLICADO,
            especiales=[{"nombre": "Pechuga asada", "precio": 24000.0, "producto_id": "51"},
                        {"nombre": "Pierna pernil", "precio": 24000.0, "producto_id": "63"}],
        )
        parche = mock.patch.object(services, "_productos_no_vendibles", _NO_VENDIBLES_ORIGINAL)
        parche.start()
        self.addCleanup(parche.stop)
        parche = mock.patch("apps.productos.models.Producto.objects.filter")
        self.filtro = parche.start()
        self.addCleanup(parche.stop)
        self.filtro.return_value = [SimpleNamespace(pk=51), SimpleNamespace(pk=63)]

    def test_lee_el_id_como_numero(self):
        self.assertEqual([e["producto_id"] for e in self.menu.especiales_limpios], [51, 63])

    def test_id_vacio_o_invalido_queda_en_none(self):
        menu = MenuDia(especiales=[{"nombre": "A", "producto_id": ""}, {"nombre": "B", "producto_id": "x"}])
        self.assertEqual([e["producto_id"] for e in menu.especiales_limpios], [None, None])

    def test_un_especial_disponible_no_cuenta_como_agotado(self):
        self.assertEqual(services._productos_no_vendibles(self.FECHA), set())

    def test_los_especiales_salen_en_el_menu(self):
        texto = services.texto_menu_vigente(self.franja, self.menu)
        self.assertIn("*Especiales*", texto)
        self.assertIn("Pechuga asada *$24.000*", texto)
        self.assertIn("Pierna pernil *$24.000*", texto)

    def test_el_apagado_en_productos_si_sale_del_menu(self):
        self.filtro.return_value = [SimpleNamespace(pk=63)]
        texto = services.texto_menu_vigente(self.franja, self.menu)
        self.assertNotIn("Pechuga asada", texto)
        self.assertIn("Pierna pernil *$24.000*", texto)

    def test_el_agotado_hoy_si_sale_del_menu(self):
        ProductoAgotadoDia.objects.create(fecha=self.FECHA, producto_id=51)
        texto = services.texto_menu_vigente(self.franja, self.menu)
        self.assertNotIn("Pechuga asada", texto)
        self.assertIn("Pierna pernil", texto)

    def test_al_guardar_queda_como_numero(self):
        with mock.patch.object(services, "sincronizar_precio_catalogo"), \
             mock.patch.object(services, "_activar_producto_catalogo"):
            filas = services._guardar_especiales([{"nombre": "Carne", "precio": "24000", "producto_id": "20"}])
        self.assertEqual(filas[0]["producto_id"], 20)

    def test_el_especial_nuevo_se_activa_en_productos(self):
        """Agregar «Pierna pernil» hoy es para venderlo: si estaba apagado, se prende."""
        with mock.patch.object(services, "sincronizar_precio_catalogo"), \
             mock.patch.object(services, "_activar_producto_catalogo") as activar:
            services._guardar_especiales(
                [{"nombre": "Carne", "precio": "24000", "producto_id": "20"},
                 {"nombre": "Pierna pernil", "precio": "24000", "producto_id": "30"}],
                previos={20},
            )
        activar.assert_called_once_with(30)

    def test_avisa_el_especial_que_no_sale(self):
        ProductoAgotadoDia.objects.create(fecha=self.FECHA, producto_id=51)
        self.assertEqual(services.especiales_fuera_del_menu(self.menu), ["Pechuga asada"])


class BandejaConNombrePropioTests(TestCase):
    """«2 bandejas paisa»: el plato de hoy con ese nombre, no «Bandeja menu 1»."""

    MENU_1 = {"nombre": "Menú 1", "precio": Decimal("14000"), "producto_id": 21, "contenido": "pechuga, arroz"}
    MENU_2 = {"nombre": "Menú 2", "precio": Decimal("14000"), "producto_id": 22, "contenido": "carne, arroz"}
    BANDEJA_1 = {"nombre": "Bandeja menu 1", "precio": Decimal("11000"), "producto_id": 41, "adicional": True}
    BANDEJA_2 = {"nombre": "Bandeja menu 2", "precio": Decimal("11000"), "producto_id": 42, "adicional": True}
    PAISA = {"nombre": "Bandeja paisa", "precio": Decimal("15000"), "producto_id": 50, "especial": True}

    def _resolver(self, *items, texto, catalogo=None):
        catalogo = [self.MENU_1, self.MENU_2, self.BANDEJA_1, self.BANDEJA_2, self.PAISA] if catalogo is None else catalogo
        ia_items = [{"nombre_catalogo": n, "cantidad": c, "observaciones": o} for n, c, o in items]
        return services._resolver_items(ia_items, catalogo, texto=texto)[0]

    def test_la_ia_elige_la_bandeja_del_menu_y_se_cobra_el_especial(self):
        item = self._resolver(("Bandeja menu 1", 2, ""), texto="me regalas 2 bandejas paisa")[0]
        self.assertEqual((item["nombre"], item["cantidad"], item["producto_id"]), ("Bandeja paisa", 2, 50))
        self.assertEqual(item["precio_unitario"], "15000")
        self.assertNotIn("bandeja_de", item)

    def test_tambien_si_la_ia_elige_la_del_otro_menu_o_con_mayusculas(self):
        item = self._resolver(("Bandeja menu 2", 1, ""), texto="Una BANDEJA PAISA porfa")[0]
        self.assertEqual(item["nombre"], "Bandeja paisa")

    def test_si_el_plato_es_un_menu_que_trae_hoy_bandeja_paisa(self):
        menu = {**self.MENU_1, "precio": Decimal("15000"), "contenido": "Bandeja paisa, jugo"}
        catalogo = [menu, self.MENU_2, self.BANDEJA_1, self.BANDEJA_2]
        item = self._resolver(("Bandeja menu 1", 2, ""), texto="2 bandejas paisa", catalogo=catalogo)[0]
        self.assertEqual((item["nombre"], item["precio_unitario"]), ("Menú 1", "15000"))

    def test_si_ya_eligio_el_especial_no_cambia(self):
        item = self._resolver(("Bandeja paisa", 2, ""), texto="2 bandejas paisa")[0]
        self.assertEqual((item["nombre"], item["cantidad"]), ("Bandeja paisa", 2))

    def test_bandeja_de_un_menu_sigue_siendo_esa_bandeja(self):
        for texto in ("una bandeja del menú 1", "una bandeja", "bandeja 1", "una bandeja de pechuga"):
            with self.subTest(texto=texto):
                item = self._resolver(("Bandeja menu 1", 1, ""), texto=texto)[0]
                self.assertEqual(item["nombre"], "Bandeja menu 1")

    def test_menu_sin_sopa_sigue_siendo_la_bandeja_del_menu(self):
        item = self._resolver(("Menú 1", 1, "sin sopa"), texto="un menú 1 sin sopa")[0]
        self.assertEqual((item["nombre"], item["precio_unitario"]), ("Bandeja menu 1", "11000"))

    def test_las_dos_bandejas_en_el_mismo_mensaje_no_se_juntan(self):
        items = self._resolver(
            ("Bandeja paisa", 1, ""), ("Bandeja menu 1", 1, ""),
            texto="una bandeja paisa y una bandeja del menú 1",
        )
        self.assertEqual({i["nombre"] for i in items}, {"Bandeja paisa", "Bandeja menu 1"})

    def test_con_dos_platos_posibles_no_adivina(self):
        otra = {**self.PAISA, "nombre": "Bandeja paisa grande", "producto_id": 51}
        catalogo = [self.MENU_1, self.BANDEJA_1, self.PAISA, otra]
        item = self._resolver(("Bandeja menu 1", 1, ""), texto="una bandeja paisa", catalogo=catalogo)[0]
        self.assertEqual(item["nombre"], "Bandeja menu 1")

    def test_el_prompt_explica_que_no_es_la_bandeja_del_menu(self):
        prompt = ia._system_prompt(candidatos=[self.PAISA], contexto="")
        self.assertIn("2 bandejas paisa", prompt)


class BandejaQueTraeElMenuDeHoyTests(TestCase):
    """Los mensajes reales del 7 nov: «Bandeja paisa» está dentro del Menú 1."""

    MENU_1 = {
        "nombre": "Menú 1", "precio": Decimal("15000"), "producto_id": 16,
        "contenido": "Bandeja paisa(chorizo, carne molida, chicharrón, huevo, frijol, arroz, arepa, plátano, aguacate)\r, Jugo",
    }
    MENU_2 = {
        "nombre": "Menú 2", "precio": Decimal("14000"), "producto_id": 17,
        "contenido": "Ajiaco completo(sopa de ajiaco,arroz, pollo, aguacate, mazorca)\r, Jugo",
    }
    BANDEJA_1 = {"nombre": "Bandeja menú 1", "precio": Decimal("12000"), "producto_id": 58, "adicional": True}
    BANDEJA_2 = {"nombre": "Bandeja menú 2", "precio": Decimal("12000"), "producto_id": 59, "adicional": True}
    CATALOGO = [MENU_1, MENU_2, BANDEJA_1, BANDEJA_2]

    def _resolver(self, nombre, cantidad, texto):
        return services._resolver_items(
            [{"nombre_catalogo": nombre, "cantidad": cantidad, "observaciones": ""}], self.CATALOGO, texto=texto,
        )

    def test_la_ia_inventa_el_nombre_y_es_el_menu_que_lo_trae(self):
        items, no_reconocidos = self._resolver("Bandeja paisa", 2, "Me regalas 2 bandejas paisas porfa")
        self.assertEqual(no_reconocidos, [])
        self.assertEqual([(i["nombre"], i["cantidad"], i["precio_unitario"]) for i in items], [("Menú 1", 2, "15000")])

    def test_la_ia_elige_la_bandeja_del_menu(self):
        items, _ = self._resolver("Bandeja menú 1", 3, "Veci me puede enviar 3 bandejas Paisas por favor\nMenú #1")
        self.assertEqual([(i["nombre"], i["cantidad"], i["precio_unitario"]) for i in items], [("Menú 1", 3, "15000")])

    def test_bandejas_a_secas_o_del_menu_1_son_el_menu_1(self):
        for texto in ("2 bandejas", "Buenos dias me regalas 2 bandejas menu 1", "2 bandejas del menú 1", "bandeja 1"):
            with self.subTest(texto=texto):
                items, _ = self._resolver("Bandeja menú 1", 2, texto)
                self.assertEqual((items[0]["nombre"], items[0]["precio_unitario"]), ("Menú 1", "15000"))

    def test_si_la_ia_elige_la_del_otro_menu_sin_que_digan_numero(self):
        items, _ = self._resolver("Bandeja menú 2", 2, "2 bandejas porfa")
        self.assertEqual(items[0]["nombre"], "Menú 1")

    def test_la_bandeja_del_otro_menu_sigue_siendo_esa(self):
        for texto in ("una bandeja del menú 2", "una bandeja 2"):
            with self.subTest(texto=texto):
                items, _ = self._resolver("Bandeja menú 2", 1, texto)
                self.assertEqual((items[0]["nombre"], items[0]["precio_unitario"]), ("Bandeja menú 2", "12000"))

    def test_sin_sopa_no_baja_el_precio_del_menu_que_es_bandeja(self):
        items, _ = services._resolver_items(
            [{"nombre_catalogo": "Menú 1", "cantidad": 2, "observaciones": "sin sopa"}],
            self.CATALOGO, texto="2 almuerzos bandeja paisa sin sopa",
        )
        self.assertEqual((items[0]["nombre"], items[0]["precio_unitario"]), ("Menú 1", "15000"))

    def test_el_otro_menu_sin_sopa_sigue_siendo_su_bandeja(self):
        items, _ = services._resolver_items(
            [{"nombre_catalogo": "Menú 2", "cantidad": 1, "observaciones": "sin sopa"}],
            self.CATALOGO, texto="un menú 2 sin sopa",
        )
        self.assertEqual((items[0]["nombre"], items[0]["precio_unitario"]), ("Bandeja menú 2", "12000"))

    def test_un_dia_normal_la_bandeja_sigue_siendo_la_del_menu(self):
        catalogo = [{**self.MENU_1, "contenido": "pechuga, arroz"}, self.MENU_2, self.BANDEJA_1, self.BANDEJA_2]
        items, _ = services._resolver_items(
            [{"nombre_catalogo": "Bandeja menú 1", "cantidad": 2, "observaciones": ""}],
            catalogo, texto="2 bandejas",
        )
        self.assertEqual((items[0]["nombre"], items[0]["precio_unitario"]), ("Bandeja menú 1", "12000"))

    def test_si_la_ia_lo_deja_como_no_disponible_se_rescata(self):
        datos = {"items": [], "no_disponibles": ["Bandeja paisa"]}
        items, faltan = services._rescatar_del_catalogo(datos, self.CATALOGO, "2 bandejas paisas")
        self.assertEqual(faltan, [])
        self.assertEqual((items[0]["nombre_catalogo"], items[0]["cantidad"]), ("Menú 1", 2))

    def test_lo_que_no_trae_ningun_menu_sigue_sin_estar(self):
        for nombre, texto in (("Bandeja valluna", "2 bandejas vallunas"), ("Aguacate", "un menú 2 y un aguacate")):
            with self.subTest(texto=texto):
                datos = {"items": [], "no_disponibles": [nombre]}
                items, faltan = services._rescatar_del_catalogo(datos, self.CATALOGO, texto)
                self.assertEqual((items, faltan), ([], [nombre]))

    def test_no_se_usa_si_el_cliente_no_lo_dijo(self):
        items, no_reconocidos = self._resolver("Bandeja paisa", 1, "quiero algo rico")
        self.assertEqual((items, no_reconocidos), ([], ["Bandeja paisa"]))

    def test_si_lo_traen_dos_menus_no_adivina(self):
        items, no_reconocidos = self._resolver("Aguacate arroz", 1, "aguacate con arroz")
        self.assertEqual((items, no_reconocidos), ([], ["Aguacate arroz"]))

    def test_el_prompt_pide_el_nombre_del_menu(self):
        prompt = ia._system_prompt(candidatos=self.CATALOGO, contexto="")
        self.assertIn("va el nombre de ese menú", prompt)


class ChurrascoEsLaCarneTests(TestCase):
    """«Churrasco» es la carne a la plancha o asada del catálogo."""

    CARNE = {"nombre": "Carne a la plancha", "precio": Decimal("24000"), "producto_id": 20}
    ESPECIAL = {**CARNE, "especial": True}
    MENU = {"nombre": "Menú 1", "precio": Decimal("14000"), "producto_id": 16, "contenido": "carne molida, arroz"}
    PECHUGA = {"nombre": "Pechuga asada", "precio": Decimal("24000"), "producto_id": 51, "especial": True}

    def _resolver(self, nombre, catalogo, texto="", cantidad=1):
        return services._resolver_items(
            [{"nombre_catalogo": nombre, "cantidad": cantidad, "observaciones": ""}], catalogo, texto=texto,
        )

    def test_es_el_especial_de_carne(self):
        for nombre in ("Churrasco", "churrascos", "Churasco"):
            with self.subTest(nombre=nombre):
                items, faltan = self._resolver(nombre, [self.MENU, self.ESPECIAL, self.PECHUGA], texto=f"un {nombre}")
                self.assertEqual(faltan, [])
                self.assertEqual((items[0]["producto_id"], items[0]["precio_unitario"]), (20, "24000"))

    def test_tambien_si_la_carne_es_adicional_hoy(self):
        items, faltan = self._resolver("Churrasco", [self.MENU, self.CARNE], texto="2 churrascos", cantidad=2)
        self.assertEqual(faltan, [])
        self.assertEqual((items[0]["nombre"], items[0]["cantidad"]), ("Carne a la plancha", 2))

    def test_si_la_ia_lo_deja_como_no_disponible_se_rescata(self):
        datos = {"items": [], "no_disponibles": ["churrasco"]}
        items, faltan = services._rescatar_del_catalogo(datos, [self.MENU, self.ESPECIAL], "un churrasco")
        self.assertEqual(faltan, [])
        self.assertEqual(items[0]["nombre_catalogo"], "Carne a la plancha")

    def test_si_preguntan_si_hay(self):
        datos = services._pregunta_como_pedido(
            {"intencion": "otro", "items": []}, [self.MENU, self.ESPECIAL], "¿tienes churrasco?",
        )
        self.assertEqual(datos["items"][0]["nombre_catalogo"], "Carne a la plancha")

    def test_con_dos_carnes_no_adivina(self):
        asada = {"nombre": "Carne asada", "precio": Decimal("26000"), "producto_id": 70, "especial": True}
        items, faltan = self._resolver("Churrasco", [self.ESPECIAL, asada], texto="un churrasco")
        self.assertEqual((items, faltan), ([], ["Churrasco"]))

    def test_sin_carne_hoy_no_se_inventa(self):
        items, faltan = self._resolver("Churrasco", [self.MENU, self.PECHUGA], texto="un churrasco")
        self.assertEqual((items, faltan), ([], ["Churrasco"]))

    def test_el_prompt_lo_explica(self):
        self.assertIn("Churrasco", ia._system_prompt(candidatos=[self.ESPECIAL], contexto=""))


class ComidasRapidasDel7NovTests(TestCase):
    """Caso real del 7 nov: salchipapa y arepas, empanadas, ají y salsas."""

    SALCHIPAPA = {"nombre": "Salchipapa especial", "precio": Decimal("18000"), "producto_id": 30, "lleva_salsas": True}
    RELLENA = {"nombre": "Arepa rellena", "precio": Decimal("14000"), "producto_id": 31, "lleva_salsas": True}
    SOLA = {"nombre": "Arepa sola", "precio": Decimal("1000"), "producto_id": 60}
    QUESO = {"nombre": "Arepa con queso", "precio": Decimal("2500"), "producto_id": 61}
    EMPANADA = {"nombre": "Empanada", "precio": Decimal("3000"), "producto_id": 35}
    CATALOGO = [SALCHIPAPA, RELLENA, SOLA, QUESO, EMPANADA]
    SALSAS = ["Tomate", "Mayonesa", "Rosada", "Mostaza", "BBQ"]

    def _dudas(self, datos, en_pedido=()):
        return services._separar_dudas(datos, self.CATALOGO, "Es la Salchipapa y dos arepas", en_pedido=en_pedido)

    def test_dos_arepas_es_la_arepa_rellena_del_pedido(self):
        datos = {"items": [], "dudas": [{"dijo": "arepas", "cantidad": 2, "observaciones": "",
                                          "opciones": ["Arepa sola", "Arepa con queso"]}]}
        datos, en_duda = self._dudas(datos, en_pedido=["Salchipapa especial", "Arepa rellena"])
        self.assertEqual(en_duda, [])
        self.assertEqual([(i["nombre_catalogo"], i["cantidad"]) for i in datos["items"]], [("Arepa rellena", 2)])

    def test_sin_pedido_sigue_preguntando(self):
        datos = {"items": [], "dudas": [{"dijo": "arepas", "cantidad": 2, "observaciones": "",
                                          "opciones": ["Arepa sola", "Arepa con queso"]}]}
        _datos, en_duda = self._dudas(datos)
        self.assertEqual(len(en_duda), 1)

    def test_lo_que_no_dijo_la_ia_tambien_se_resuelve_con_el_pedido(self):
        datos = {"items": [], "dudas": [], "no_disponibles": ["arepas"]}
        datos, en_duda = self._dudas(datos, en_pedido=["Arepa rellena"])
        self.assertEqual((en_duda, datos["no_disponibles"]), ([], []))
        self.assertEqual(datos["items"][0]["nombre_catalogo"], "Arepa rellena")

    def test_con_dos_del_pedido_que_encajan_no_adivina(self):
        datos = {"items": [], "dudas": [{"dijo": "arepas", "cantidad": 2, "observaciones": "",
                                          "opciones": ["Arepa sola", "Arepa con queso"]}]}
        _datos, en_duda = self._dudas(datos, en_pedido=["Arepa rellena", "Arepa con queso"])
        self.assertEqual(len(en_duda), 1)

    def test_el_aji_es_nota_de_las_empanadas(self):
        for dicho, nota in (("ají", "con ají"), ("con aji", "con ají"), ("sin ají", "sin ají")):
            with self.subTest(dicho=dicho):
                datos = services._aji_es_nota({
                    "items": [{"nombre_catalogo": "Empanada", "cantidad": 4, "observaciones": ""}],
                    "no_disponibles": [dicho],
                })
                self.assertEqual(datos["no_disponibles"], [])
                self.assertEqual(datos["items"][0]["observaciones"], nota)

    def test_el_aji_sin_empanadas_sigue_igual(self):
        datos = {"items": [{"nombre_catalogo": "Arepa rellena", "cantidad": 1}], "no_disponibles": ["ají"]}
        self.assertEqual(services._aji_es_nota(datos), datos)

    def _borrador(self, *items, franja):
        return SimpleNamespace(items=[{"nombre": n, "cantidad": c, "franja_id": franja.pk} for n, c in items])

    def test_empanadas_solas_desde_cuatro(self):
        rapidas = Franja.objects.filter(clave="rapida").first() or Franja.objects.create(
            nombre="Comidas rápidas", clave="rapida", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(18), hora_fin=time(22), orden=2,
        )
        almuerzo = Franja.objects.exclude(clave="rapida").first() or Franja.objects.create(
            nombre="Almuerzos", clave="almuerzo", hora_inicio=time(11), hora_fin=time(16),
        )
        self.assertEqual(services._empanadas_solas_sin_minimo(self._borrador(("Empanada", 2), franja=rapidas)), 2)
        self.assertEqual(services._empanadas_solas_sin_minimo(self._borrador(("Empanada", 4), franja=rapidas)), 0)
        self.assertEqual(services._empanadas_solas_sin_minimo(
            self._borrador(("Empanada", 1), ("Salchipapa especial", 1), franja=rapidas)), 0)
        self.assertEqual(services._empanadas_solas_sin_minimo(self._borrador(("Empanada", 1), franja=almuerzo)), 0)

    def test_el_mensaje_del_minimo(self):
        texto = respuestas.texto_minimo_empanadas(2, 4)
        self.assertIn("*4*", texto)
        self.assertIn("llevas 2", texto)

    def _pendientes(self):
        return [{"nombre": "Salchipapa especial"}, {"nombre": "Arepa rellena"}]

    def test_salsas_distintas_para_cada_producto(self):
        notas = services._salsas_por_producto(
            "salchipapa rosada y roja pero poquita, las arepas con tomate", self._pendientes(), self.SALSAS,
        )
        self.assertEqual(notas, {
            "Salchipapa especial": "Salsas: rosada y roja pero poquita",
            "Arepa rellena": "Salsas: tomate",
        })

    def test_si_nombra_solo_uno_el_otro_queda_por_preguntar(self):
        notas = services._salsas_por_producto("la salchipapa con bbq", self._pendientes(), self.SALSAS)
        self.assertEqual(notas, {"Salchipapa especial": "Salsas: bbq"})

    def test_sin_nombrar_productos_son_las_mismas_para_todos(self):
        self.assertIsNone(services._salsas_por_producto("rosada y tomate", self._pendientes(), self.SALSAS))

    def test_un_producto_sin_salsas(self):
        notas = services._salsas_por_producto("salchipapa rosada, arepas sin salsa", self._pendientes(), self.SALSAS)
        self.assertEqual(notas["Arepa rellena"], "Sin salsas")

    def test_con_un_solo_producto_no_se_reparte(self):
        self.assertIsNone(services._salsas_por_producto("salchipapa rosada", self._pendientes()[:1], self.SALSAS))

    def test_la_pregunta_dice_que_pueden_ser_distintas(self):
        texto = respuestas.texto_pedir_salsas(self.SALSAS, nombres=["Salchipapa especial", "Arepa rellena"])
        self.assertIn("*salchipapa rosada, arepa tomate*", texto)
        faltan = respuestas.texto_pedir_salsas(self.SALSAS, nombres=["Arepa rellena"], faltan=True)
        self.assertIn("¿Y qué salsas para *Arepa rellena*?", faltan)
        self.assertNotIn("distintas", respuestas.texto_pedir_salsas(self.SALSAS, nombres=["Arepa rellena"]))

    def test_el_prompt_explica_el_aji_y_la_cantidad_nueva(self):
        prompt = ia._system_prompt(candidatos=self.CATALOGO, contexto="")
        self.assertIn("ají", prompt)
        self.assertIn("cantidad total que dice ahora", prompt)


class MensajesCortosTests(SimpleTestCase):
    """Los mensajes del pedido y del pago, con lo esencial."""

    def test_bienvenida_y_aviso_cortos(self):
        self.assertLess(len(respuestas.texto_saludo("ZeraGest")), 90)
        aviso = respuestas.texto_aviso_privacidad("ZeraGest", "https://x.org/privacidad")
        self.assertLess(len(aviso), 280)
        for imprescindible in ("Aviso de privacidad", "IA", "autorizas", "borremos", "https://x.org/privacidad"):
            self.assertIn(imprescindible, aviso)

    def test_datos_de_pago_con_el_numero(self):
        texto = respuestas.texto_datos_pago()
        self.assertIn(respuestas.NUMERO_PAGOS, texto)
        self.assertLess(len(texto), 110)



class PreguntaANumeroPagaTests(SimpleTestCase):
    """«¿A este mismo número envío?»: se le da el número de Nequi y Daviplata."""

    def test_preguntas_por_el_numero(self):
        for texto in (
            "a este mismo número envío?", "¿a qué número envío?", "a cual numero le mando",
            "y la llave bre b?", "donde envio la plata", "me pasas el nequi",
        ):
            with self.subTest(texto=texto):
                self.assertTrue(intenciones.pide_datos_pago(texto))

    def test_si_ya_lo_envio_no_es_pregunta(self):
        for texto in ("ya le envié al nequi", "ya mandé la plata al mismo número"):
            with self.subTest(texto=texto):
                self.assertFalse(intenciones.pide_datos_pago(texto))

    def test_el_mensaje_dice_que_la_llave_es_el_mismo_numero(self):
        texto = respuestas.texto_datos_pago()
        self.assertIn("Bre-B (es el mismo número)", texto)
        self.assertIn(respuestas.NUMERO_PAGOS, texto)


class ArepasDeComidasRapidasTests(SimpleTestCase):
    """En comidas rápidas también hay arepas con queso y jamón: «arepas» solo se
    vuelve la del pedido cuando no dice cuál otra quiere."""

    RELLENA = {"nombre": "Arepa rellena", "precio": Decimal("14000"), "producto_id": 31}
    QUESO_JAMON = {"nombre": "Arepa con queso y jamón", "precio": Decimal("3500"), "producto_id": 62}
    QUESO = {"nombre": "Arepa con queso", "precio": Decimal("2500"), "producto_id": 61}
    CATALOGO = [RELLENA, QUESO_JAMON, QUESO]

    def _duda(self, dijo, en_pedido):
        datos = {"items": [], "dudas": [{"dijo": dijo, "cantidad": 2, "observaciones": "",
                                          "opciones": ["Arepa con queso y jamón", "Arepa con queso"]}]}
        return services._separar_dudas(datos, self.CATALOGO, dijo, en_pedido=en_pedido)

    def test_con_queso_y_jamon_no_se_vuelve_la_rellena(self):
        _datos, en_duda = self._duda("arepas con queso y jamón", ["Arepa rellena"])
        self.assertEqual(len(en_duda), 1)

    def test_si_ya_pidio_la_de_queso_y_jamon_es_esa(self):
        datos, en_duda = self._duda("arepas", ["Arepa con queso y jamón"])
        self.assertEqual(en_duda, [])
        self.assertEqual(datos["items"][0]["nombre_catalogo"], "Arepa con queso y jamón")


class CantidadCorregidaDel7NovTests(TestCase):
    """Los mensajes reales: «Dos arepas» en el mismo mensaje y «3 arepas no, dos no más»."""

    RELLENA = {"nombre": "Arepa rellena", "precio": Decimal("14000"), "producto_id": 31, "lleva_salsas": True}
    SALCHIPAPA = {"nombre": "Salchipapa especial", "precio": Decimal("18000"), "producto_id": 30, "lleva_salsas": True}
    CATALOGO = [RELLENA, SALCHIPAPA]

    def _resolver(self, items, texto):
        ia_items = [{"nombre_catalogo": n, "cantidad": c, "observaciones": o} for n, c, o in items]
        return services._resolver_items(ia_items, self.CATALOGO, texto=texto)[0]

    def test_dos_arepas_en_el_mismo_mensaje_corrige_la_cantidad(self):
        items = self._resolver(
            [("Arepa rellena", 1, "de carne"), ("Salchipapa especial", 1, "pollo"), ("Arepa rellena", 2, "")],
            "Y una arepa rellena de carne\nDos\nPollo\nDos arepas",
        )
        arepa = next(i for i in items if i["nombre"] == "Arepa rellena")
        self.assertEqual((arepa["cantidad"], arepa["observaciones"]), (2, "de carne"))
        self.assertEqual(len(items), 2)

    def test_con_y_si_son_mas(self):
        items = self._resolver(
            [("Arepa rellena", 1, "de carne"), ("Arepa rellena", 2, "")],
            "una arepa rellena de carne\ny dos arepas de pollo",
        )
        self.assertEqual(items[0]["cantidad"], 3)

    def test_dos_formas_distintas_se_siguen_sumando(self):
        items = self._resolver(
            [("Arepa rellena", 1, "de carne"), ("Arepa rellena", 1, "de pollo")],
            "una arepa rellena de carne y otra de pollo",
        )
        self.assertEqual(items[0]["cantidad"], 2)

    def _quitar(self, texto, quitar=("Arepa rellena",)):
        actuales = {
            "Arepa rellena": {"nombre": "Arepa rellena", "cantidad": 3, "observaciones": "de carne"},
            "Salchipapa especial": {"nombre": "Salchipapa especial", "cantidad": 1, "observaciones": "pollo"},
        }
        services._quitar_lo_que_sobra(
            actuales, datos={"quitar_items": list(quitar)}, texto=texto, candidatos=self.CATALOGO, pedidos=set(),
        )
        return actuales

    def test_dos_no_mas_cambia_la_cantidad_y_no_la_quita(self):
        actuales = self._quitar("3 arepas no, dos no más por favor")
        self.assertEqual(actuales["Arepa rellena"]["cantidad"], 2)
        self.assertIn("Salchipapa especial", actuales)

    def test_quitar_de_verdad_sigue_quitando(self):
        self.assertNotIn("Arepa rellena", self._quitar("ya no quiero las arepas"))

    def test_lee_la_cantidad_corregida(self):
        for texto, n in (("3 arepas no, dos no más", 2), ("solo 2", 2), ("son tres", 3), ("mejor una", 1)):
            with self.subTest(texto=texto):
                self.assertEqual(intenciones.cantidad_corregida(texto), n)
        self.assertIsNone(intenciones.cantidad_corregida("ya no quiero las arepas"))

    def test_el_prompt_lo_explica(self):
        prompt = ia._system_prompt(candidatos=self.CATALOGO, contexto="")
        self.assertIn("dos no más", prompt)
        self.assertIn("está corrigiendo la cantidad", prompt)


class IngredientesAgotadosTests(TestCase):
    """«Se acabó la carne», por franja: la desmechada de comidas rápidas no es la de
    los almuerzos. El bot no vende lo de esa franja que la lleva ni la ofrece."""

    def setUp(self):
        parche = mock.patch.object(services, "ingredientes_agotados", _INGREDIENTES_AGOTADOS_REAL)
        parche.start()
        self.addCleanup(parche.stop)
        self.rapidas = Franja.objects.filter(clave="rapida").first() or Franja.objects.create(
            nombre="Comidas rápidas", clave="rapida", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(18), hora_fin=time(22), orden=2,
        )
        self.almuerzo = Franja.objects.exclude(pk=self.rapidas.pk).first() or Franja.objects.create(
            nombre="Almuerzos", clave="almuerzo", hora_inicio=time(11), hora_fin=time(16),
        )
        self.RELLENA = {"nombre": "Arepa rellena", "precio": Decimal("14000"), "producto_id": 31,
                        "franja_id": self.rapidas.pk}
        self.SALCHIPAPA = {"nombre": "Salchipapa especial", "precio": Decimal("18000"), "producto_id": 30,
                           "descripcion": "pollo o carne desmechada", "franja_id": self.rapidas.pk}
        self.CARNE = {"nombre": "Carne a la plancha", "precio": Decimal("24000"), "producto_id": 20,
                      "franja_id": self.almuerzo.pk}

    def _agotar(self, nombre, franja=None, agotado=True, **kw):
        return services.cambiar_ingrediente_agotado(
            nombre=nombre, agotado=agotado, franja=franja or self.rapidas, **kw,
        )

    def test_marcar_y_desmarcar_sin_repetir(self):
        self._agotar("carne")
        self._agotar("Carne ")
        self.assertEqual(services.ingredientes_agotados(), {self.rapidas.pk: ["Carne"]})
        self._agotar("CARNE", agotado=False)
        self.assertEqual(services.ingredientes_agotados(), {})

    def test_cada_franja_tiene_lo_suyo(self):
        self._agotar("Carne")
        self.assertEqual(services.ingredientes_agotados(), {self.rapidas.pk: ["Carne"]})
        self._agotar("Carne", franja=self.almuerzo)
        self._agotar("Carne", agotado=False)
        self.assertEqual(services.ingredientes_agotados(), {self.almuerzo.pk: ["Carne"]})

    def test_vacio_no_se_guarda(self):
        with self.assertRaises(ValidationError):
            self._agotar("  ")

    def test_mañana_vuelve_solo(self):
        self._agotar("Pollo", fecha=date(2026, 11, 7))
        self.assertEqual(services.ingredientes_agotados(fecha=date(2026, 11, 8)), {})

    def test_que_lleva_el_ingrediente(self):
        casos = (
            ("Arepa rellena de carne", "Carne"), ("Churrasco", "Carne"), ("Carne a la plancha", "Carne"),
            ("Salchipapa especial pollo", "Pollo"), ("Pechuga asada", "Pollo"),
            ("Arepa rellena sin carne", ""), ("Arepa rellena de queso", ""),
        )
        for texto, esperado in casos:
            with self.subTest(texto=texto):
                self.assertEqual(services._ingrediente_que_lleva(texto, ["Carne", "Pollo"]), esperado)

    def _borrador(self, *items):
        return SimpleNamespace(items=[
            {"nombre": n, "observaciones": o, "producto_id": pid, "cantidad": 1, "franja_id": f.pk}
            for n, o, pid, f in items
        ])

    def test_la_carne_de_comidas_rapidas_no_toca_la_de_los_almuerzos(self):
        self._agotar("Carne")
        borrador = self._borrador(
            ("Arepa rellena", "de carne", 31, self.rapidas), ("Salchipapa especial", "pollo", 30, self.rapidas),
            ("Carne a la plancha", "", 20, self.almuerzo),
        )
        quitados = services._revisar_agotados(borrador)
        self.assertEqual(quitados, ["Arepa rellena de carne"])
        self.assertEqual([i["nombre"] for i in borrador.items], ["Salchipapa especial", "Carne a la plancha"])
        self.assertTrue(services._se_acabo_algo_del_pedido(
            self._borrador(("Arepa rellena", "de carne", 31, self.rapidas))))
        self.assertFalse(services._se_acabo_algo_del_pedido(
            self._borrador(("Carne a la plancha", "", 20, self.almuerzo))))

    def test_tambien_la_arepa_del_desayuno(self):
        desayuno = Franja.objects.exclude(pk__in=[self.rapidas.pk, self.almuerzo.pk]).filter(
            tipo=Franja.Tipo.IMAGEN).first() or Franja.objects.create(
            nombre="Desayunos", clave="desayuno-ing", tipo=Franja.Tipo.IMAGEN, hora_inicio=time(8), hora_fin=time(10),
        )
        self._agotar("Carne")
        borrador = self._borrador(("Arepa rellena de desayuno", "de carne", 13, desayuno))
        self.assertEqual(services._revisar_agotados(borrador), ["Arepa rellena de desayuno de carne"])

    def test_un_menu_de_almuerzo_no_se_toca_por_su_nota(self):
        self.almuerzo.tipo = Franja.Tipo.MENU
        self.almuerzo.save()
        self._agotar("Pollo")
        borrador = self._borrador(("Menú 1", "con pollo", 16, self.almuerzo), ("Pechuga asada", "", 51, self.almuerzo))
        self.assertEqual(services._revisar_agotados(borrador), [])
        self.assertEqual(len(borrador.items), 2)

    def test_sin_ingredientes_agotados_no_cambia_nada(self):
        borrador = self._borrador(("Arepa rellena", "de carne", 31, self.rapidas))
        self.assertEqual(services._revisar_agotados(borrador), [])
        self.assertEqual(len(borrador.items), 1)

    def test_la_opcion_agotada_no_se_ofrece_y_la_que_queda_va_en_la_nota(self):
        opciones = [["pollo", "carne desmechada"], ["papa", "yuca"]]
        quedan, nota, solo = services._sin_opciones_agotadas(opciones, "", ["Carne"])
        self.assertEqual((quedan, nota, solo), ([["papa", "yuca"]], "pollo", [("solo_queda", "Carne", "pollo")]))

    def test_si_ya_lo_pidio_de_pollo_no_hay_nada_que_decirle(self):
        _quedan, nota, solo = services._sin_opciones_agotadas([["pollo", "carne desmechada"]], "pollo", ["Carne"])
        self.assertEqual((nota, solo), ("pollo", []))

    def test_le_dice_que_solo_queda_de_pollo(self):
        texto = respuestas.texto_ingrediente_agotado("Salchipapa especial", "solo_queda", "Carne", "pollo")
        self.assertEqual(texto, "😔 Hoy no hay carne: de *Salchipapa especial* solo me queda de *pollo*.")

    def test_pidio_de_carne_se_le_deja_de_pollo(self):
        _quedan, nota, avisos = services._sin_opciones_agotadas(
            [["pollo", "carne desmechada"]], "de carne", ["Carne"],
        )
        self.assertEqual((nota, avisos), ("de pollo", [("se_cambio", "Carne", "pollo")]))
        texto = respuestas.texto_ingrediente_agotado("Arepa rellena", "se_cambio", "Carne", "pollo")
        self.assertIn("aún me queda de *pollo*", texto)
        self.assertIn("Si no la quieres así", texto)

    def test_al_reves_sin_pollo_se_ofrece_la_carne(self):
        _quedan, nota, avisos = services._sin_opciones_agotadas(
            [["pollo", "carne desmechada"]], "con pollo y salsa rosada", ["Pollo"],
        )
        self.assertEqual(nota, "con carne desmechada y salsa rosada")
        self.assertEqual(avisos, [("se_cambio", "Pollo", "carne desmechada")])

    def test_si_quedan_varias_se_le_pregunta(self):
        quedan, nota, avisos = services._sin_opciones_agotadas(
            [["pollo", "carne", "mixta"]], "de carne", ["Carne"],
        )
        self.assertEqual((quedan, nota, avisos), ([["pollo", "mixta"]], "", [("escoge_otra", "Carne", "")]))

    def test_si_ya_estaba_en_el_pedido_se_cambia_y_no_se_quita(self):
        self._agotar("Carne")
        borrador = SimpleNamespace(items=[{
            "nombre": "Arepa rellena", "observaciones": "de carne", "producto_id": 31, "cantidad": 2,
            "franja_id": self.rapidas.pk, "opciones": [["pollo", "carne desmechada"]],
        }])
        avisos = []
        self.assertEqual(services._revisar_agotados(borrador, avisos), [])
        self.assertEqual((borrador.items[0]["observaciones"], borrador.items[0]["cantidad"]), ("de pollo", 2))
        self.assertEqual(len(avisos), 1)
        self.assertIn("aún me queda de *pollo*", avisos[0])

    def _salchipapa(self):
        with mock.patch.object(services, "_menciona_salsas", return_value=True):
            return services._resolver_items(
                [{"nombre_catalogo": "Salchipapa especial", "cantidad": 1, "observaciones": ""}],
                [self.RELLENA, self.SALCHIPAPA, self.CARNE], texto="una salchipapa especial",
            )[0][0]

    def test_al_pedir_la_salchipapa_no_pregunta_pollo_o_carne(self):
        self._agotar("Carne")
        item = self._salchipapa()
        self.assertTrue(item["opciones_ok"])
        self.assertEqual(item["observaciones"], "pollo")
        self.assertEqual(item["avisos_ingrediente"], [("solo_queda", "Carne", "pollo")])

    def test_sin_ingredientes_la_salchipapa_pregunta_como_siempre(self):
        self.assertFalse(self._salchipapa()["opciones_ok"])

    def test_la_pantalla_marca_el_ingrediente_en_la_franja(self):
        from apps.usuarios.models import Usuario

        usuario = Usuario.objects.create_user(username="cocina-ing", password="x", rol=Usuario.Rol.COCINERO)
        self.client.force_login(usuario, backend="django.contrib.auth.backends.ModelBackend")
        respuesta = self.client.post("/whatsapp/se-acabo-hoy/", {"ingrediente": "carne", "franja": self.rapidas.pk})
        self.assertEqual(respuesta.status_code, 302)
        self.assertEqual(services.ingredientes_agotados(), {self.rapidas.pk: ["Carne"]})
        # La campana usa tablas de negocio, que no existen en la base de pruebas.
        plantillas = copy.deepcopy(settings.TEMPLATES)
        plantillas[0]["OPTIONS"]["context_processors"].remove(
            "apps.notificaciones.context_processors.notificaciones"
        )
        with override_settings(TEMPLATES=plantillas):
            pagina = self.client.get(f"/whatsapp/se-acabo-hoy/?franja={self.rapidas.pk}").content.decode()
        if "ingredientes-agotados" in pagina:
            self.assertIn("Se acabó: Pollo", pagina)
            self.assertNotIn("Se acabó: Carne", pagina)
        self.client.post("/whatsapp/se-acabo-hoy/", {"ingrediente": "Carne", "accion": "hay", "franja": self.rapidas.pk})
        self.assertEqual(services.ingredientes_agotados(), {})

    def test_en_almuerzos_tambien_se_marca_y_solo_cuenta_alla(self):
        # Antes solo se podía en comidas rápidas; desde el 10 nov, en todas las franjas.
        from apps.usuarios.models import Usuario

        usuario = Usuario.objects.create_user(username="cocina-ing3", password="x", rol=Usuario.Rol.COCINERO)
        self.client.force_login(usuario, backend="django.contrib.auth.backends.ModelBackend")
        respuesta = self.client.post("/whatsapp/se-acabo-hoy/", {"ingrediente": "carne", "franja": self.almuerzo.pk})
        self.assertEqual(respuesta.status_code, 302)
        self.assertEqual(services.ingredientes_agotados(), {self.almuerzo.pk: ["Carne"]})
        mapa = services._ingredientes_de_hoy()
        self.assertEqual(services._ingredientes_para(mapa, self.almuerzo.pk), ["Carne"])
        self.assertEqual(services._ingredientes_para(mapa, self.rapidas.pk), [])

    def test_sin_franja_no_se_marca(self):
        from apps.usuarios.models import Usuario

        usuario = Usuario.objects.create_user(username="cocina-ing2", password="x", rol=Usuario.Rol.COCINERO)
        self.client.force_login(usuario, backend="django.contrib.auth.backends.ModelBackend")
        self.assertEqual(self.client.post("/whatsapp/se-acabo-hoy/", {"ingrediente": "carne"}).status_code, 404)


class HeladosEnMensajesSeguidosTests(TestCase):
    """Casos reales del 10 nov: «Veci una pregunta los helados de que son?» y un
    pedido seguido de «Que helados tienes?» terminaban en «Un momento, por favor»."""

    def setUp(self):
        self.helados = Franja.objects.create(
            nombre="helados", clave="helados-10n", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(8, 0), hora_fin=time(22, 0), complementaria=True,
        )
        self.conv = Conversacion.objects.create(numero="573001110010")
        for nombre, valor in (
            ("catalogo_vigente", [{"nombre": "Menú 2", "precio": Decimal("14000"), "producto_id": 17,
                                   "franja_id": 3}]),
            ("opciones_otro_horario", []),
            ("respondio_recordatorio", False),
            ("franja_de_imagen_mencionada", None),
            ("metodos_pago_bot", METODOS),
        ):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)

    def _ia(self, intencion, items=(), no_disponibles=()):
        return {
            "intencion": intencion, "items": list(items), "fuera_de_horario": [],
            "no_disponibles": list(no_disponibles), "cambios_no_permitidos": [], "entrega_tipo": "",
            "entrega_hora": "", "apartamento": "", "pago_metodo": "", "pago_valor": -1,
            "pago_referencia": "", "quitar_items": [], "dudas": [], "_meta": {},
        }

    def test_una_pregunta_no_es_una_cantidad(self):
        for texto in ("Veci una pregunta los helados de que son?", "un favor, ¿tienen helados?",
                      "tengo una duda"):
            self.assertFalse(intenciones.menciona_cantidad(texto), texto)
            self.assertFalse(intenciones.parece_pedido_claro(texto), texto)
        self.assertTrue(intenciones.menciona_cantidad("una bandeja y un jugo"))

    def test_la_pregunta_por_los_helados_manda_los_helados_sin_ia(self):
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(ia, "interpretar_mensaje") as interpretar, \
             mock.patch.object(services, "_responder_franja_complementaria") as franja, \
             mock.patch.object(services, "traspasar_a_humano") as tr:
            accion = services._responder_automatico(
                conversacion=self.conv, texto="Veci una pregunta los helados de que son?"
            )
        self.assertEqual(accion, "respuesta")
        franja.assert_called_once()
        interpretar.assert_not_called()
        tr.assert_not_called()

    def test_pedido_y_pregunta_por_helados_manda_los_helados_y_arma_el_pedido(self):
        texto = ("Me regalas porfa\nCarne en salsa de cerveza con el menú 2 en vez del pollo porfis\n\n"
                 "Y fruta\nQue helados tienes?")
        datos = self._ia("pedido", [{"nombre_catalogo": "Menú 2", "cantidad": 1,
                                     "observaciones": "carne en salsa de cerveza en vez del pollo, con fruta"}])
        llamadas = []
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(ia, "interpretar_mensaje", return_value=datos), \
             mock.patch.object(services, "_responder_franja_complementaria",
                               side_effect=lambda **kw: llamadas.append("helados")), \
             mock.patch.object(services, "encolar_envio",
                               side_effect=lambda **kw: llamadas.append("pedido")), \
             mock.patch.object(services, "traspasar_a_humano") as tr:
            services._responder_automatico(conversacion=self.conv, texto=texto)
        tr.assert_not_called()
        self.assertEqual(llamadas[0], "helados")  # el resumen del pedido queda de último
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(borrador.items[0]["nombre"], "Menú 2")
        self.assertIn("carne en salsa de cerveza", borrador.items[0]["observaciones"])

    def test_si_la_ia_no_arma_el_pedido_manda_los_helados_y_lo_toma_una_persona(self):
        texto = ("Me regalas porfa\nCarne en salsa de cerveza con el menú 2 en vez del pollo porfis\n\n"
                 "Y fruta\nQue helados tienes?")
        datos = self._ia("otro", no_disponibles=["Carne en salsa de cerveza"])
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(ia, "interpretar_mensaje", return_value=datos), \
             mock.patch.object(services, "_responder_franja_complementaria") as franja, \
             mock.patch.object(services, "traspasar_a_humano") as tr:
            accion = services._responder_automatico(conversacion=self.conv, texto=texto)
        franja.assert_called_once()
        self.assertEqual(accion, "traspaso")
        self.assertIn("no pudo armar este pedido", tr.call_args.kwargs["motivo"])

    def test_si_pide_helados_no_se_le_manda_el_menu_de_helados(self):
        catalogo = [{"nombre": "Helado", "precio": Decimal("3000"), "producto_id": 40,
                     "franja_id": self.helados.pk}]
        datos = self._ia("pedido", [{"nombre_catalogo": "Helado", "cantidad": 2, "observaciones": ""}])
        self.assertTrue(services._pide_de_la_franja(datos, catalogo, self.helados))
        self.assertFalse(services._pide_de_la_franja(self._ia("pedido"), catalogo, self.helados))


class ModificarPedidoPorChatTests(TestCase):
    """«Agrégale un jugo», «mejor pago en efectivo»: el bot muestra cómo quedaría
    el pedido de hoy y lo cambia con el «sí» del cliente (`editar_pedido`)."""

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001110011", cliente_id=7)
        for nombre, valor in (
            ("catalogo_vigente", [{"nombre": "Menú 1", "precio": Decimal("14000"), "producto_id": 16,
                                   "franja_id": 3},
                                  {"nombre": "Jugo adicional", "precio": Decimal("1000"), "producto_id": 19,
                                   "franja_id": 3}]),
            ("opciones_otro_horario", []),
            ("respondio_recordatorio", False),
            ("complementarias_vigentes", []),
            ("franja_complementaria_mencionada", None),
            ("franja_de_imagen_mencionada", None),
            ("metodos_pago_bot", METODOS),
        ):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)

    def _pedido(self, estado="recibido", metodo_pago_id=2):
        detalle = SimpleNamespace(pk=80, producto_id=16, producto=SimpleNamespace(nombre="Menú 1"),
                                  cantidad=1, precio_unitario=Decimal("14000"), observaciones="con fruta")
        detalles = mock.Mock()
        detalles.select_related.return_value.order_by.return_value = [detalle]
        return SimpleNamespace(pk=24, estado=estado, cliente_id=7, metodo_pago_id=metodo_pago_id,
                               total=Decimal("14000"), detalles=detalles, observaciones="",
                               cliente="Apto 301")

    def _ia(self, items=(), quitar=(), pago=""):
        return {
            "intencion": "corregir_pedido", "items": list(items), "fuera_de_horario": [],
            "no_disponibles": [], "cambios_no_permitidos": [], "entrega_tipo": "", "entrega_hora": "",
            "apartamento": "", "pago_metodo": pago, "pago_valor": -1, "pago_referencia": "",
            "quitar_items": list(quitar), "dudas": [], "_meta": {},
        }

    def _escribir(self, texto, *, datos=None, pedido=None):
        pedido = pedido or self._pedido()
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(ia, "interpretar_mensaje", return_value=datos or self._ia()), \
             mock.patch.object(services, "pedido_del_dia", return_value=pedido), \
             mock.patch.object(services, "traspasar_a_humano") as tr, \
             mock.patch.object(services, "encolar_envio") as enc:
            accion = services._responder_automatico(conversacion=self.conv, texto=texto)
        return accion, enc, tr

    def _jugo(self):
        return self._ia(items=[{"nombre_catalogo": "Jugo adicional", "cantidad": 1, "observaciones": ""}])

    def test_agregar_algo_muestra_como_quedaria_y_espera_el_si(self):
        accion, enc, tr = self._escribir("agrégale un jugo porfa", datos=self._jugo())
        self.assertEqual(accion, "respuesta")
        tr.assert_not_called()
        texto = enc.call_args.kwargs["texto"]
        self.assertIn("Así quedaría tu pedido", texto)
        self.assertIn("1x Menú 1", texto)
        self.assertIn("1x Jugo adicional", texto)
        self.assertIn("$15.000", texto)
        self.assertIn("¿Confirmas el cambio?", texto)
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(services.pedido_que_modifica(borrador), 24)
        self.assertEqual(borrador.items[0]["detalle_id"], 80)
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.estado, Conversacion.Estado.ESPERANDO_CONFIRMACION)

    def test_pregunta_si_hay_con_pedido_confirmado_se_agrega_a_ese_pedido(self):
        """Antes «¿tienes jugo?» abría un pedido nuevo (apartamento, pago…)."""
        datos = {**self._jugo(), "intencion": "pedido"}
        accion, enc, tr = self._escribir("tienes jugo?", datos=datos)
        self.assertEqual(accion, "respuesta")
        tr.assert_not_called()
        texto = enc.call_args.kwargs["texto"]
        self.assertIn("¡Sí, tenemos *Jugo adicional* a $1.000!", texto)
        self.assertIn("Así quedaría tu pedido", texto)
        self.assertIn("$15.000", texto)
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(services.pedido_que_modifica(borrador), 24)

    def test_pregunta_si_hay_con_pedido_que_ya_salio_es_un_pedido_nuevo(self):
        datos = {**self._jugo(), "intencion": "pedido"}
        with mock.patch.object(services, "carga_a_cuenta", return_value=False), \
             mock.patch.object(services, "saldo_por_recordar", return_value=Decimal("0")):
            accion, enc, tr = self._escribir("tienes jugo?", datos=datos, pedido=self._pedido(estado="listo"))
        self.assertEqual(accion, "respuesta")
        tr.assert_not_called()
        texto = enc.call_args.kwargs["texto"]
        self.assertNotIn("Así quedaría", texto)
        self.assertIn("¡Sí, tenemos *Jugo adicional* a $1.000!", texto)
        self.assertIsNone(services.pedido_que_modifica(services.obtener_borrador_abierto(self.conv)))

    def test_agregar_algo_con_varias_opciones_pregunta_cual(self):
        datos = self._ia()
        datos["dudas"] = [{"dijo": "gaseosa", "cantidad": 1, "observaciones": "",
                           "opciones": ["Coca-Cola", "Postobón"]}]
        catalogo = services.catalogo_vigente() + [
            {"nombre": "Coca-Cola", "precio": Decimal("3500"), "producto_id": 40, "franja_id": 3},
            {"nombre": "Postobón", "precio": Decimal("3000"), "producto_id": 41, "franja_id": 3},
        ]
        with mock.patch.object(services, "catalogo_vigente", return_value=catalogo):
            accion, enc, tr = self._escribir("agrégale una gaseosa", datos=datos)
        self.assertEqual(accion, "respuesta")
        tr.assert_not_called()
        texto = enc.call_args.kwargs["texto"]
        self.assertIn("¿Cuál quieres?", texto)
        self.assertIn("*Coca-Cola* — $3.500", texto)
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(services.pedido_que_modifica(borrador), 24)

    def test_agregar_del_mismo_producto_suma_a_su_linea(self):
        datos = self._ia(items=[{"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": "con fruta"}])
        self._escribir("y otro menú 1 con fruta", datos=datos)
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual([(it.get("detalle_id"), it["cantidad"]) for it in borrador.items], [(80, 2)])

    def _confirmar(self, texto, *, efecto=None):
        pedidos = mock.Mock()
        pedidos.filter.return_value.first.return_value = self._pedido()
        editar = {"side_effect": efecto} if efecto else {
            "return_value": SimpleNamespace(pk=24, total=Decimal("15000"), metodo_pago=None, cambios=["+1 Jugo"]),
        }
        with mock.patch.object(services.Pedido, "objects", pedidos), \
             mock.patch.object(services, "editar_pedido", **editar) as editar_pedido, \
             mock.patch.object(services, "traspasar_a_humano") as tr, \
             mock.patch.object(services, "encolar_envio") as enc:
            accion = services._procesar_confirmacion(conversacion=self.conv, texto=texto)
        return accion, editar_pedido, enc, tr

    def test_con_el_si_se_cambia_el_pedido(self):
        self._escribir("agrégale un jugo", datos=self._jugo())
        accion, editar_pedido, enc, tr = self._confirmar("sí")
        self.assertEqual(accion, "respuesta")
        items = editar_pedido.call_args.kwargs["items"]
        self.assertEqual([(it["detalle_id"], it["producto_id"], it["cantidad"]) for it in items],
                         [(80, 16, 1), (None, 19, 1)])
        self.assertIs(editar_pedido.call_args.kwargs["metodo_pago"], services.SIN_CAMBIO)
        self.assertIn("Cambié tu pedido", enc.call_args.kwargs["texto"])
        self.assertIn("$1.000", enc.call_args.kwargs["texto"])
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))
        tr.assert_not_called()

    def test_con_el_no_el_pedido_sigue_igual(self):
        self._escribir("agrégale un jugo", datos=self._jugo())
        _, editar_pedido, enc, _ = self._confirmar("no")
        editar_pedido.assert_not_called()
        self.assertIn("sigue como estaba", enc.call_args.kwargs["texto"])

    def test_si_ya_no_se_puede_cambiar_lo_toma_una_persona(self):
        self._escribir("agrégale un jugo", datos=self._jugo())
        accion, _, enc, tr = self._confirmar("sí", efecto=ValidationError("Ya hay pagos registrados."))
        self.assertEqual(accion, "traspaso")
        self.assertIn("No pude cambiar tu pedido", enc.call_args.kwargs["texto"])
        self.assertIn("#24", tr.call_args.kwargs["motivo"])
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))

    def test_un_pedido_que_ya_salio_lo_toma_una_persona(self):
        accion, enc, tr = self._escribir("agrégale un jugo", datos=self._jugo(),
                                         pedido=self._pedido(estado="listo"))
        self.assertEqual(accion, "traspaso")
        self.assertIn("ya salió", tr.call_args.kwargs["motivo"])
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))

    def test_solo_cambiar_como_lo_quiere_sigue_siendo_una_nota(self):
        with mock.patch.object(services, "anotar_correccion") as anota, \
             mock.patch.object(services, "notificar_correccion_pedido"):
            self._escribir("los menús con huevo")
        anota.assert_called_once()
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))

    def _cambiar_pago(self, texto, *, datos=None, saldo=Decimal("14000"), metodo="Efectivo"):
        """27 nov: solo cambiar cómo paga se aplica de una vez, sin pedir «sí»."""
        pedido = self._pedido(metodo_pago_id=4)
        pedido.metodo_pago = SimpleNamespace(nombre="Transferencia")
        editado = SimpleNamespace(**{**vars(pedido), "metodo_pago_id": 1})
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(ia, "interpretar_mensaje", return_value=datos or self._ia()) as interpretar, \
             mock.patch.object(services, "pedido_del_dia", return_value=pedido), \
             mock.patch.object(services, "saldo_pedido", return_value=saldo), \
             mock.patch.object(services, "MetodoPago") as Metodo, \
             mock.patch.object(services, "editar_pedido", return_value=editado) as editar, \
             mock.patch.object(services, "encolar_envio") as enc:
            Metodo.Estado.ACTIVO = "activo"
            Metodo.objects.filter.return_value.first.return_value = SimpleNamespace(nombre=metodo)
            accion = services._responder_automatico(conversacion=self.conv, texto=texto)
        return accion, editar, enc.call_args.kwargs["texto"], interpretar

    def test_mejor_pago_en_efectivo_cambia_el_medio_sin_ia_y_sin_pedir_si(self):
        accion, editar, enviado, interpretar = self._cambiar_pago("mejor pago en efectivo")
        interpretar.assert_not_called()
        self.assertEqual(accion, "respuesta")
        self.assertIsNone(editar.call_args.kwargs["billete"])
        self.assertEqual(editar.call_args.kwargs["items"][0]["detalle_id"], 80)  # conserva su precio
        self.assertIn("cambié tu pago a *Efectivo*", enviado)
        self.assertIn("dime con qué billete pagas", enviado)
        self.assertNotIn("Confirmas", enviado)
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))

    def test_el_caso_real_pago_en_efectivo_sencillo(self):
        accion, editar, enviado, _ = self._cambiar_pago(
            "Pago en efectivo sencillo", datos=self._ia(pago="efectivo"))
        self.assertEqual(accion, "respuesta")
        self.assertEqual(editar.call_args.kwargs["billete"], 14000)  # paga justo
        self.assertIn("Pagas justo, sin vueltas", enviado)
        self.assertNotIn("billete", enviado)
        self.assertIsNone(services.obtener_borrador_abierto(self.conv))

    def test_con_billete_le_dice_las_vueltas(self):
        _, editar, enviado, _ = self._cambiar_pago("mejor pago en efectivo con uno de 50",
                                                   datos=self._ia(pago="efectivo"))
        self.assertEqual(editar.call_args.kwargs["billete"], 50000)
        self.assertIn("vueltas de *$36.000*", enviado)

    def test_a_nequi_le_manda_a_donde_pagar(self):
        _, _, enviado, _ = self._cambiar_pago("mejor pago por nequi", metodo="Nequi")
        self.assertIn("cambié tu pago a *Nequi*", enviado)
        self.assertIn(respuestas.texto_datos_pago(), enviado)

    def test_si_ya_hay_pagos_registrados_pide_confirmar_como_antes(self):
        accion, editar, enviado, _ = self._cambiar_pago("mejor pago en efectivo", saldo=Decimal("4000"))
        editar.assert_not_called()
        self.assertIn("¿Confirmas el cambio?", enviado)
        self.assertEqual(services.obtener_borrador_abierto(self.conv).metodo_pago_id, 1)

    def test_sencillo_es_sin_vueltas(self):
        for texto in ("Pago en efectivo sencillo", "Sencillo", "tengo sencillo", "no necesito vueltas"):
            self.assertTrue(intenciones.no_necesita_vueltas(texto), texto)
        for texto in ("no tengo sencillo", "sin sencillo", "una salchipapa sencilla", "mejor en efectivo"):
            self.assertFalse(intenciones.no_necesita_vueltas(texto), texto)

    def test_cambia_medio_pago_necesita_un_medio(self):
        self.assertTrue(intenciones.cambia_medio_pago("mejor pago por nequi"))
        self.assertTrue(intenciones.cambia_medio_pago("ya no pago en efectivo, por daviplata"))
        self.assertFalse(intenciones.cambia_medio_pago("mejor no me manden nada"))
        self.assertFalse(intenciones.cambia_medio_pago("ya pagué por nequi"))


class CantidadesEnPalabrasTests(SimpleTestCase):
    """`_CANTIDADES` estaba definida dos veces y la segunda (de `pedido_aparte`)
    reemplazaba a la primera: «seis empanadas» no contaba como cantidad."""

    def test_numeros_en_palabras_cuentan(self):
        for texto in ("me mandas seis empanadas", "siete almuerzos", "diez empanadas",
                      "otro almuerzo porfa", "unas empanadas", "media docena de empanadas"):
            self.assertTrue(intenciones.menciona_cantidad(texto), texto)

    def test_frases_que_no_son_cantidad(self):
        for texto in ("otra pregunta, ¿hay helados?", "otra vez yo, ¿ya viene el almuerzo?",
                      "hace media hora pedí el almuerzo", "una consulta", "un favorcito"):
            self.assertFalse(intenciones.menciona_cantidad(texto), texto)

    def test_pedido_aparte_sigue_con_su_lista(self):
        self.assertTrue(intenciones.pedido_aparte("caldo", "un desayuno y un caldo"))
        self.assertTrue(intenciones.pedido_aparte("caldo", "y otro caldo"))
        self.assertFalse(intenciones.pedido_aparte("caldo", "desayuno con un caldo"))
        self.assertFalse(intenciones.pedido_aparte("caldo", "desayuno seis caldo"))


class SeAcaboComponenteDelMenuTests(SeAcaboHoyBase):
    """Almuerzos (10 nov): si se acaba la proteína o el principio de un menú, ese menú
    sale y el que queda se ofrece con las dos opciones. Menú 1 = Chuleta / Lenteja,
    Menú 2 = Pechuga / Frijol."""

    def setUp(self):
        super().setUp()
        parche = mock.patch.object(services, "ingredientes_agotados", _INGREDIENTES_AGOTADOS_REAL)
        parche.start()
        self.addCleanup(parche.stop)

    def _agotar(self, nombre, franja=None):
        services.cambiar_ingrediente_agotado(nombre=nombre, agotado=True, franja=franja or self.almuerzo)

    def test_lee_proteina_y_principio_por_orden(self):
        self.assertEqual(
            services.componentes_de_menu("Sopa de pasta\nChuleta\nLenteja\nArroz\nJugo"),
            {"proteina": "Chuleta", "principio": "Lenteja"},
        )
        self.assertEqual(services.componentes_de_menu("Pechuga"), {"proteina": "Pechuga"})

    def test_sin_nada_agotado_no_cambia_nada(self):
        reorganizado = services.menus_reorganizados(self.almuerzo, self.menu_dia)
        self.assertEqual(reorganizado["agotados"], {})
        self.assertEqual(reorganizado["opciones"], {})
        self.assertEqual([c["nombre"] for c in reorganizado["componentes"]], ["Menú 1", "Menú 2"])

    def test_sin_la_proteina_del_menu_2_el_menu_1_va_con_los_dos_principios(self):
        self._agotar("Pechuga")
        reorganizado = services.menus_reorganizados(self.almuerzo, self.menu_dia)
        self.assertEqual(reorganizado["agotados"], {22: "Pechuga"})
        self.assertEqual(reorganizado["opciones"], {self.menu1.pk: {"principio": ["Lenteja", "Frijol"]}})
        # El Menú 2 y su bandeja ya no se venden.
        self.assertTrue({22, 26} <= services.productos_agotados())
        self.assertNotIn(21, services.productos_agotados())

    def test_sin_el_principio_del_menu_1_el_menu_2_va_con_las_dos_proteinas(self):
        self._agotar("Lenteja")
        reorganizado = services.menus_reorganizados(self.almuerzo, self.menu_dia)
        self.assertEqual(reorganizado["agotados"], {21: "Lenteja"})
        self.assertEqual(reorganizado["opciones"], {self.menu2.pk: {"proteina": ["Pechuga", "Chuleta"]}})

    def test_el_mensaje_del_menu_se_actualiza(self):
        self._agotar("Pechuga")
        texto = services.texto_menu_vigente(self.almuerzo, self.menu_dia)
        self.assertIn("Lenteja o Frijol", texto)
        self.assertNotIn("Menú 2", texto)
        self.assertIn("Ya se acabó: *pechuga*", texto)

    def test_el_bot_pregunta_cual_principio_quiere(self):
        self._agotar("Pechuga")
        catalogo = services.catalogo_vigente()
        nombres = [c["nombre"] for c in catalogo]
        self.assertNotIn("Menú 2", nombres)
        menu1 = next(c for c in catalogo if c["nombre"] == "Menú 1")
        self.assertEqual(menu1["descripcion"], "Lenteja o Frijol")
        self.assertIn("Lenteja o Frijol", menu1["contenido"])
        items, _ = services._resolver_items(
            [{"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": ""}], catalogo,
        )
        self.assertEqual(items[0]["opciones"], [["lenteja", "frijol"]])
        self.assertFalse(items[0]["opciones_ok"])

    def test_con_el_principio_dicho_no_se_pregunta(self):
        self._agotar("Pechuga")
        items, _ = services._resolver_items(
            [{"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": "con frijol"}],
            services.catalogo_vigente(),
        )
        self.assertTrue(items[0]["opciones_ok"])

    def test_ya_hay_lo_devuelve(self):
        self._agotar("Pechuga")
        services.cambiar_ingrediente_agotado(nombre="pechuga", agotado=False, franja=self.almuerzo)
        self.assertNotIn(22, services.productos_agotados())

    def test_lo_de_comidas_rapidas_no_toca_los_menus(self):
        rapidas = Franja.objects.filter(clave="rapida").first() or Franja.objects.create(
            nombre="Comidas rápidas", clave="rapida", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(18), hora_fin=time(22),
        )
        self._agotar("Pechuga", franja=rapidas)
        self.assertEqual(services.menus_reorganizados(self.almuerzo, self.menu_dia)["agotados"], {})
        self.assertNotIn(22, services.productos_agotados())

    def test_un_plato_largo_marcado_con_su_boton_se_reconoce(self):
        linea = "Pechuga a la plancha con salsa de champiñones y finas hierbas"
        self.menu_dia.contenido[str(self.menu2.pk)]["texto"] = f"Sopa de pasta\n{linea}\nFrijol"
        self.menu_dia.save()
        self._agotar(linea[:40])
        self.assertEqual(list(services.menus_reorganizados(self.almuerzo, self.menu_dia)["agotados"]), [22])

    def test_la_pantalla_muestra_proteina_principio_y_lo_que_ofrece(self):
        parche = mock.patch("apps.notificaciones.context_processors.Notificacion.objects")
        parche.start().filter.return_value.select_related.return_value.__getitem__.return_value = []
        self.addCleanup(parche.stop)
        self.client.force_login(Usuario.objects.create_user(
            username="cocina-comp", password="x", rol=Usuario.Rol.COCINERO,
        ))
        self._agotar("Pechuga")
        html = self.client.get(reverse("whatsapp:agotados"), {"franja": self.almuerzo.pk}).content.decode()
        self.assertIn("Proteína", html)
        self.assertIn("El bot lo ofrece con: Lenteja o Frijol", html)
        self.assertIn("No sale hoy", html)
        self.assertIn("Se acabó: Pechuga", html)


class SeAcaboEnDesayunosYHeladosTests(TestCase):
    """«Se acabó hoy» en todas las franjas: botones según lo que vende cada una."""

    def setUp(self):
        parche = mock.patch.object(services, "ingredientes_agotados", _INGREDIENTES_AGOTADOS_REAL)
        parche.start()
        self.addCleanup(parche.stop)
        self.helados = Franja.objects.create(
            nombre="Helados", clave="helados-se-acabo", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(8), hora_fin=time(22), complementaria=True,
        )
        ItemMenu.objects.create(franja=self.helados, nombre="Helado", producto_id=40, lleva_sabores=True)
        for nombre in ("Fresa", "Mora"):
            services.crear_sabor(franja=self.helados, nombre=nombre)
        self.desayunos = Franja.objects.create(
            nombre="Desayunos", clave="desayunos-se-acabo", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(6), hora_fin=time(10),
        )
        ItemMenu.objects.create(franja=self.desayunos, nombre="Desayuno completo", producto_id=60, precio=1)

    def test_un_sabor_que_se_acabo_sale_solo_por_hoy(self):
        services.cambiar_ingrediente_agotado(nombre="fresa", agotado=True, franja=self.helados)
        self.assertEqual(services.sabores_disponibles(franja=self.helados), ["Mora"])
        self.assertIn("Fresa", services.sabores_agotados(franja=self.helados))
        self.assertIn("Fresa", services.sabores_agotados(franja=self.helados.pk))
        mañana = date.today() + timedelta(days=1)
        with mock.patch.object(services, "ingredientes_agotados",
                               lambda **kw: _INGREDIENTES_AGOTADOS_REAL(fecha=mañana)):
            self.assertEqual(services.sabores_disponibles(franja=self.helados), ["Fresa", "Mora"])

    def test_botones_por_franja(self):
        self.assertEqual(services.sugerencias_se_acabo(self.helados), ["Fresa", "Mora"])
        rapidas = SimpleNamespace(clave="rapida", es_menu=False)
        self.assertEqual(services.sugerencias_se_acabo(rapidas), ["Carne", "Pollo"])
        productos = [SimpleNamespace(descripcion="Incluye caldo, chocolate o jugo de naranja, pan o arepa")]
        with mock.patch("apps.productos.models.Producto.objects") as objetos:
            objetos.filter.return_value = productos
            self.assertEqual(
                services.sugerencias_se_acabo(self.desayunos), ["Chocolate", "Jugo de naranja", "Pan", "Arepa"],
            )

    def test_la_arepa_del_desayuno_no_toca_otras_franjas(self):
        services.cambiar_ingrediente_agotado(nombre="Arepa", agotado=True, franja=self.desayunos)
        mapa = services._ingredientes_de_hoy()
        self.assertEqual(services._ingredientes_para(mapa, self.desayunos.pk), ["Arepa"])
        self.assertEqual(services._ingredientes_para(mapa, self.helados.pk), [])
        quedan, nota, avisos = services._sin_opciones_agotadas(
            [["pan", "arepa"]], "", services._ingredientes_para(mapa, self.desayunos.pk),
        )
        self.assertEqual(nota, "pan")
        self.assertEqual(avisos[0][0], services.SOLO_QUEDA)


class MenuPorCamposTests(SeAcaboHoyBase):
    """«Menú de hoy» por campos (10 nov): sopa, proteína, principio y acompañamientos.
    El mensaje sale igual que antes y «Se acabó hoy» ya no adivina por el orden."""

    def setUp(self):
        super().setUp()
        parche = mock.patch.object(services, "ingredientes_agotados", _INGREDIENTES_AGOTADOS_REAL)
        parche.start()
        self.addCleanup(parche.stop)

    def test_el_texto_se_arma_con_los_campos(self):
        campos = {"sopa": "Sopa de pasta", "proteina": "Pollo guisado", "principio": "Frijoles",
                  "acompanamientos": "Arroz\n Papa \n\nJugo"}
        self.assertEqual(services.texto_desde_campos(campos), "Sopa de pasta\nPollo guisado\nFrijoles\nArroz\nPapa\nJugo")

    def test_una_sopa_sin_la_palabra_sopa_se_marca(self):
        texto = services.texto_desde_campos({"sopa": "Puchero", "proteina": "Chuleta"})
        self.assertEqual(texto, "Sopa: Puchero\nChuleta")

    def test_un_menu_viejo_de_texto_libre_se_reparte(self):
        self.assertEqual(
            services.campos_desde_texto("Sopa de pasta o huevo\nChuleta\nLenteja\nArroz\nJugo"),
            {"plato": "", "sopa": "Sopa de pasta o huevo", "proteina": "Chuleta", "principio": "Lenteja",
             "acompanamientos": "Arroz\nJugo"},
        )

    def _guardar(self, **campos_menu1):
        return services.guardar_menu_dia(
            fecha=self.menu_dia.fecha, franja=self.almuerzo, especiales=[],
            contenido={
                self.menu1.pk: {"incluir": True, **campos_menu1},
                self.menu2.pk: {"incluir": True, "texto": "Sopa de pasta\nPechuga\nFrijol"},
                self.sopa.pk: {"incluir": True, "texto": ""},
            },
        )

    def test_guardar_por_campos_guarda_los_campos_y_el_texto(self):
        menu = self._guardar(sopa="Sopa de pasta", proteina="Chuleta", principio="Lenteja",
                             acompanamientos="Arroz\nJugo")
        guardado = menu.contenido[str(self.menu1.pk)]
        self.assertEqual(guardado["proteina"], "Chuleta")
        self.assertEqual(guardado["texto"], "Sopa de pasta\nChuleta\nLenteja\nArroz\nJugo")
        # El de texto libre sigue como antes.
        self.assertNotIn("proteina", menu.contenido[str(self.menu2.pk)])

    def test_se_acabo_hoy_lee_los_campos_aunque_el_orden_engane(self):
        # Sin sopa y con el principio escrito en la proteína, el orden no sirve: los campos sí.
        menu = self._guardar(proteina="Chuleta", principio="Lenteja", acompanamientos="Arroz")
        services.cambiar_ingrediente_agotado(nombre="Lenteja", agotado=True, franja=self.almuerzo)
        reorganizado = services.menus_reorganizados(self.almuerzo, menu)
        self.assertEqual(reorganizado["agotados"], {21: "Lenteja"})
        self.assertEqual(reorganizado["opciones"], {self.menu2.pk: {"proteina": ["Pechuga", "Chuleta"]}})
        self.assertIn("Pechuga o Chuleta", services.texto_menu_vigente(self.almuerzo, menu))

    def test_la_pantalla_muestra_los_campos_y_los_guarda(self):
        parche = mock.patch("apps.notificaciones.context_processors.Notificacion.objects")
        parche.start().filter.return_value.select_related.return_value.__getitem__.return_value = []
        self.addCleanup(parche.stop)
        self.client.force_login(Usuario.objects.create_user(
            username="admin-campos", password="x", rol=Usuario.Rol.ADMINISTRADOR,
        ))
        url = reverse("whatsapp:menu_dia")
        with mock.patch.object(services, "refrescar_precios_desde_catalogo"):
            html = self.client.get(url, {"franja": self.almuerzo.clave}).content.decode()
        self.assertIn(f'name="item_{self.menu1.pk}_proteina"', html)
        self.assertIn('>Chuleta</textarea>', html)  # el menú viejo ya repartido en campos
        self.assertIn(f'name="item_{self.sopa.pk}_texto"', html)  # la sopa sola sigue en texto
        datos = {
            "franja": self.almuerzo.clave, "fecha": self.menu_dia.fecha.isoformat(), "accion": "borrador",
            f"item_{self.menu1.pk}_incluir": "on", f"item_{self.menu1.pk}_sopa": "Sopa de arroz",
            f"item_{self.menu1.pk}_proteina": "Cerdo", f"item_{self.menu1.pk}_principio": "Garbanzos",
            f"item_{self.menu1.pk}_acompanamientos": "Arroz", f"item_{self.menu1.pk}_precio": "14000",
            f"item_{self.menu2.pk}_incluir": "on", f"item_{self.menu2.pk}_sopa": "",
            f"item_{self.menu2.pk}_proteina": "Pechuga", f"item_{self.menu2.pk}_principio": "Frijol",
            f"item_{self.menu2.pk}_acompanamientos": "", f"item_{self.menu2.pk}_precio": "14000",
        }
        with mock.patch.object(services, "sincronizar_precio_catalogo"):
            self.client.post(url, datos)
        self.menu_dia.refresh_from_db()
        self.assertEqual(self.menu_dia.contenido[str(self.menu1.pk)]["texto"], "Sopa de arroz\nCerdo\nGarbanzos\nArroz")
        self.assertEqual(self.menu_dia.contenido[str(self.menu2.pk)]["principio"], "Frijol")

    BANDEJA = {"sopa": "Sopa de arroz", "proteina": "Chicharrón\nCarne molida\nChorizo\nHuevo",
               "principio": "Frijoles", "acompanamientos": "Arroz\nTajada"}

    def test_varias_proteinas_salen_en_una_linea(self):
        self.assertEqual(
            services.texto_desde_campos(self.BANDEJA),
            "Sopa de arroz\nChicharrón, carne molida, chorizo y huevo\nFrijoles\nArroz\nTajada",
        )

    def test_el_nombre_del_plato_va_de_primero_y_no_es_proteina(self):
        menu = self._guardar(plato="Bandeja paisa", proteina="Chicharrón\nChorizo", principio="Frijoles")
        guardado = menu.contenido[str(self.menu1.pk)]
        self.assertEqual(guardado["texto"], "Bandeja paisa\nChicharrón y chorizo\nFrijoles")
        componente = services.menus_reorganizados(self.almuerzo, menu)["componentes"][0]
        self.assertEqual(componente["proteinas"], ["Chicharrón", "Chorizo"])
        # El bot sabe que ese menú es una bandeja: «2 bandejas» es él y no lleva sopa.
        self.assertTrue(services._trae_bandeja({"contenido": guardado["texto"]}))

    def test_arroz_con_pollo_sin_principio(self):
        menu = self._guardar(proteina="Arroz con pollo", acompanamientos="Papa a la francesa")
        self.assertEqual(menu.contenido[str(self.menu1.pk)]["texto"], "Arroz con pollo\nPapa a la francesa")
        componente = services.menus_reorganizados(self.almuerzo, menu)["componentes"][0]
        self.assertEqual(componente["principio"], "")

    def test_se_acaba_una_proteina_de_la_bandeja_y_el_menu_sigue(self):
        menu = self._guardar(**self.BANDEJA)
        services.cambiar_ingrediente_agotado(nombre="Chorizo", agotado=True, franja=self.almuerzo)
        reorganizado = services.menus_reorganizados(self.almuerzo, menu)
        self.assertEqual(reorganizado["agotados"], {})
        self.assertEqual(reorganizado["componentes"][0]["va_sin"], ["Chorizo"])
        self.assertNotIn(21, services.productos_agotados(fecha=menu.fecha))
        texto = services.texto_menu_vigente(self.almuerzo, menu)
        self.assertIn("Chicharrón, carne molida y huevo", texto)
        self.assertNotIn("chorizo y huevo", texto)
        self.assertIn("Hoy el *Menú 1* va sin *chorizo*.", texto)

    def test_se_acaban_todas_las_proteinas_y_el_menu_no_sale(self):
        menu = self._guardar(**self.BANDEJA)
        for nombre in ("Chicharrón", "Carne molida", "Chorizo", "Huevo"):
            services.cambiar_ingrediente_agotado(nombre=nombre, agotado=True, franja=self.almuerzo)
        reorganizado = services.menus_reorganizados(self.almuerzo, menu)
        self.assertIn(21, reorganizado["agotados"])
        self.assertEqual(reorganizado["componentes"][0]["va_sin"], [])

    def test_se_acabo_hoy_tiene_un_boton_por_proteina(self):
        self._guardar(**self.BANDEJA)
        services.cambiar_ingrediente_agotado(nombre="Chorizo", agotado=True, franja=self.almuerzo)
        parche = mock.patch("apps.notificaciones.context_processors.Notificacion.objects")
        parche.start().filter.return_value.select_related.return_value.__getitem__.return_value = []
        self.addCleanup(parche.stop)
        self.client.force_login(Usuario.objects.create_user(
            username="cocina-bandeja", password="x", rol=Usuario.Rol.COCINERO,
        ))
        html = self.client.get(reverse("whatsapp:agotados"), {"franja": self.almuerzo.pk}).content.decode()
        for proteina in ("Chicharrón", "Carne molida", "Huevo"):
            self.assertIn(f'name="ingrediente" value="{proteina}"', html)
        self.assertNotIn("No sale hoy", html)


class SeAcaboHeladosDeTipoMenuTests(SeAcaboHoyBase):
    """Caso real (10 nov): la franja de helados es de tipo «menú» y complementaria,
    y «oreo» y «Queso con Bocadillo» están enlazados al mismo producto. La tarjeta
    mostraba el texto de los almuerzos y el segundo helado no aparecía."""

    def setUp(self):
        super().setUp()
        self.helados = Franja.objects.create(
            nombre="helados", clave="helados-menu", tipo=Franja.Tipo.MENU, complementaria=True,
            hora_inicio=time(8), hora_fin=time(22), orden=9,
        )
        ItemMenu.objects.create(franja=self.helados, nombre="oreo", producto_id=25, precio=1500, orden=1)
        ItemMenu.objects.create(franja=self.helados, nombre="Queso con Bocadillo", producto_id=25, precio=1500, orden=2)
        parche = mock.patch("apps.notificaciones.context_processors.Notificacion.objects")
        parche.start().filter.return_value.select_related.return_value.__getitem__.return_value = []
        self.addCleanup(parche.stop)
        self.client.force_login(Usuario.objects.create_user(
            username="cocina-helados", password="x", rol=Usuario.Rol.COCINERO,
        ))

    def test_helados_no_es_una_franja_de_almuerzo(self):
        self.assertFalse(services.es_franja_de_almuerzo(self.helados))
        self.assertTrue(services.es_franja_de_almuerzo(self.almuerzo))
        self.assertEqual(services.menus_reorganizados(self.helados, self.menu_dia)["componentes"], [])

    def test_los_dos_helados_aparecen_juntos_porque_comparten_producto(self):
        grupo = next(g for g in services.grupos_agotados() if g["franja"].pk == self.helados.pk)
        self.assertEqual(len(grupo["filas"]), 1)
        fila = grupo["filas"][0]
        self.assertEqual(fila["nombre"], "oreo · Queso con Bocadillo")
        self.assertTrue(fila["compartido"])

    def test_la_tarjeta_de_helados_no_habla_de_proteina(self):
        html = self.client.get(reverse("whatsapp:agotados"), {"franja": self.helados.pk}).content.decode()
        self.assertNotIn("Marca la proteína", html)
        self.assertNotIn("El menú de hoy todavía no está publicado", html)
        self.assertIn("Queso con Bocadillo", html)
        self.assertIn("Comparten producto", html)
        self.assertIn("Otro: chorizo", html)


class FranjaItemsProductoCompartidoTests(TestCase):
    """Caso real (10 nov): «oreo», «maracuyá» y «Queso con Bocadillo» venden el mismo
    producto. En pedidos y cocina todo salía como «oreo»; la pantalla ahora lo avisa."""

    def setUp(self):
        self.helados = Franja.objects.create(
            nombre="helados", clave="helados-items", tipo=Franja.Tipo.IMAGEN, complementaria=True,
            hora_inicio=time(8), hora_fin=time(22),
        )
        for orden, nombre in enumerate(("oreo", "maracuya", "Queso con Bocadillo")):
            ItemMenu.objects.create(franja=self.helados, nombre=nombre, producto_id=49, precio=1500, orden=orden)
        oreo = SimpleNamespace(pk=49, nombre="oreo", precio=Decimal("1500"), categoria=SimpleNamespace(nombre="Helados"))
        productos = mock.patch("apps.whatsapp.views.Producto.objects")
        productos.start().filter.return_value.select_related.return_value.order_by.return_value = [oreo]
        self.addCleanup(productos.stop)
        for ruta in ("apps.notificaciones.context_processors.Notificacion.objects",):
            parche = mock.patch(ruta)
            parche.start().filter.return_value.select_related.return_value.__getitem__.return_value = []
            self.addCleanup(parche.stop)
        for parche in (
            mock.patch.object(services, "refrescar_precios_desde_catalogo"),
            mock.patch("apps.whatsapp.views._categoria_para_nuevos", return_value="Helados"),
        ):
            parche.start()
            self.addCleanup(parche.stop)
        self.client.force_login(Usuario.objects.create_user(
            username="admin-items", password="x", rol=Usuario.Rol.ADMINISTRADOR,
        ))

    def test_avisa_que_comparten_producto(self):
        html = self.client.get(reverse("whatsapp:franja_items", args=[self.helados.pk])).content.decode()
        self.assertIn("Hay renglones que venden el mismo producto", html)
        self.assertIn("Mismo producto que «oreo, maracuya»: en pedidos y cocina sale como «oreo».", html)
        self.assertIn("Si cambias un precio aquí, también cambia en Productos.", html)
        self.assertNotIn("se manejan en Productos", html)
        # Ningún renglón tiene «Sabores» marcado: el apartado de sabores no sale.
        self.assertNotIn('id="sabores"', html)


class SaboresSoloSiSeUsanTests(TestCase):
    """Desde el 10 nov cada sabor de helado es su propio producto: los sabores que
    quedaron guardados no cuentan si ningún producto tiene «Sabores» marcado."""

    def setUp(self):
        self.helados = Franja.objects.create(
            nombre="Helados", clave="helados-sin-sabores", tipo=Franja.Tipo.IMAGEN, complementaria=True,
            hora_inicio=time(8), hora_fin=time(22),
        )
        services.crear_sabor(franja=self.helados, nombre="Fresa")
        self.oreo = ItemMenu.objects.create(franja=self.helados, nombre="oreo", producto_id=49)

    def test_sin_producto_con_sabores_el_bot_no_los_nombra(self):
        self.assertFalse(services.usa_sabores(self.helados))
        self.assertEqual(services.sabores_disponibles(franja=self.helados), [])
        self.assertEqual(services.sabores_agotados(franja=self.helados.pk), [])

    def test_con_un_producto_por_sabor_vuelven(self):
        self.oreo.lleva_sabores = True
        self.oreo.save()
        self.assertTrue(services.usa_sabores(self.helados))
        self.assertEqual(services.sabores_disponibles(franja=self.helados), ["Fresa"])

    def test_un_producto_inactivo_con_sabores_no_cuenta(self):
        ItemMenu.objects.create(franja=self.helados, nombre="Helado viejo", producto_id=40,
                                lleva_sabores=True, activo=False)
        self.assertFalse(services.usa_sabores(self.helados))


class PreguntaSiHayFranjaTests(TestCase):
    """Caso real (10 nov, 3:41 p. m.): «Buenas veci tiene q pena una pregunta aún tiene
    almuerzo» terminó en «no estoy seguro de haberte entendido»."""

    TEXTO = "Buenas veci tiene q pena una pregunta aún tiene almuerzo"

    def setUp(self):
        self.almuerzo = Franja.objects.create(
            nombre="Almuerzos", clave="almuerzo-si-hay", hora_inicio=time(11), hora_fin=time(16),
        )
        self.conv = Conversacion.objects.create(numero="573001110077")
        for nombre, valor in (("respondio_recordatorio", False), ("franjas_activas", [self.almuerzo])):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)

    def test_detecta_la_pregunta(self):
        for texto, dicho in (
            (self.TEXTO, "almuerzo"), ("¿hay desayunos?", "desayunos"), ("todavía quedan almuerzos?", "almuerzos"),
            ("¿tienen comidas rápidas hoy?", "comidas rapidas"), ("aún hay servicio?", "servicio"),
        ):
            self.assertEqual(intenciones.franja_preguntada(texto), dicho, texto)
        for texto in ("me regalas 2 almuerzos", "no le ha llegado el almuerzo a mi hijo", "el menú 1 con fruta",
                      "¿qué hay de almuerzo hoy?", "que tienen de desayuno"):
            self.assertEqual(intenciones.franja_preguntada(texto), "", texto)

    def test_servicio_de_comidas_rapidas_responde_por_esa_franja(self):
        """Caso real (14 nov): «¿Tienen servicio de comidas rápidas?» a las 6:57 p. m.
        recibió «no tenemos servicio» con la franja abierta: se iba por el camino general."""
        rapidas = Franja.objects.create(
            nombre="Comidas rápidas", clave="rapidas-servicio", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(18), hora_fin=time(22),
        )
        with mock.patch.object(services, "franjas_activas", return_value=[self.almuerzo, rapidas]):
            for texto in ("Tienen servicio de comidas rápidas?", "aún están atendiendo comidas rapidas?"):
                with self.subTest(texto=texto):
                    self.assertEqual(services.franja_de_imagen_mencionada(texto), rapidas)
            self.assertIsNone(services.franja_de_imagen_mencionada("2 hamburguesas de comidas rápidas"))
            for texto in ("Tienen servicio de comidas rápidas?", "aún hay servicio de comidas rapidas?"):
                with self.subTest(texto=texto), \
                     mock.patch.object(services, "_responder_franja_de_imagen") as responder, \
                     mock.patch.object(services, "_responder_intencion_fija") as general, \
                     mock.patch.object(services.ia, "interpretar_mensaje") as ia_llamada:
                    accion = services._responder_automatico(conversacion=self.conv, texto=texto)
                    self.assertEqual(accion, "respuesta")
                    ia_llamada.assert_not_called()
                    general.assert_not_called()
                    self.assertEqual(responder.call_args.kwargs["franja"], rapidas)

    def test_reconoce_la_franja_por_su_nombre(self):
        self.assertEqual(services.franja_por_nombre("almuerzo"), self.almuerzo)
        self.assertIsNone(services.franja_por_nombre("comida"))

    def _responder(self, *, abierta):
        momento = timezone.now()
        with mock.patch.object(services, "proxima_apertura",
                               return_value=momento if abierta else momento + timedelta(hours=20)), \
             mock.patch.object(services.timezone, "now", return_value=momento), \
             mock.patch.object(services, "_responder_menu") as menu, \
             mock.patch.object(services.ia, "interpretar_mensaje") as ia_llamada, \
             mock.patch.object(services.ia, "ia_habilitada", return_value=True), \
             mock.patch.object(services, "encolar_envio") as enc:
            accion = services._responder_automatico(conversacion=self.conv, texto=self.TEXTO)
        ia_llamada.assert_not_called()
        return accion, menu, enc

    def test_abierta_dice_que_si_y_manda_el_menu(self):
        accion, menu, enc = self._responder(abierta=True)
        self.assertEqual(accion, "respuesta")
        self.assertIn("¡Sí! ✅ Aún tenemos *Almuerzos*", enc.call_args.kwargs["texto"])
        menu.assert_called_once()

    def test_cerrada_dice_cuando_vuelve_sin_el_menu(self):
        accion, menu, enc = self._responder(abierta=False)
        self.assertEqual(accion, "respuesta")
        self.assertIn("*Almuerzos*", enc.call_args.kwargs["texto"])
        self.assertNotIn("¡Sí!", enc.call_args.kwargs["texto"])
        menu.assert_not_called()


class MenuPorContenidoTests(SimpleTestCase):
    """18 nov: «carne asada, lenteja fruta» sin número arma el menú de la carne; la
    «bebida sin azúcar» es nota del jugo del almuerzo, no «No tengo…»."""

    CATALOGO = [
        {"nombre": "Menú 1", "precio": Decimal("14000"), "producto_id": 21,
         "contenido": "Sopa de arroz, Carne asada, Fríjol, Jugo", "proteina": "Carne asada", "principio": "Fríjol"},
        {"nombre": "Menú 2", "precio": Decimal("14000"), "producto_id": 22,
         "contenido": "Sopa de arroz, Pollo guisado, Lenteja, Jugo", "proteina": "Pollo guisado", "principio": "Lenteja"},
    ]

    def _separar(self, dudas=(), items=(), no_disponibles=(), texto=""):
        datos = {"items": list(items), "dudas": list(dudas), "no_disponibles": list(no_disponibles)}
        return services._separar_dudas(datos, self.CATALOGO, texto)

    def test_la_proteina_decide_el_menu_y_el_principio_ajeno_va_de_nota(self):
        duda = {"dijo": "carne asada, lenteja", "cantidad": 1, "observaciones": "con fruta",
                "opciones": ["Menú 1", "Menú 2"]}
        datos, en_duda = self._separar(dudas=[duda])
        self.assertEqual(en_duda, [])
        self.assertEqual(len(datos["items"]), 1)
        item = datos["items"][0]
        self.assertEqual(item["nombre_catalogo"], "Menú 1")
        self.assertIn("con fruta", item["observaciones"])
        self.assertIn("Lenteja en vez de fríjol", item["observaciones"])

    def test_solo_el_principio_elige_el_menu_que_lo_trae(self):
        duda = {"dijo": "almuerzo con lenteja", "cantidad": 2, "observaciones": "", "opciones": ["Menú 1", "Menú 2"]}
        datos, en_duda = self._separar(dudas=[duda])
        self.assertEqual(en_duda, [])
        self.assertEqual((datos["items"][0]["nombre_catalogo"], datos["items"][0]["cantidad"]), ("Menú 2", 2))
        self.assertEqual(datos["items"][0]["observaciones"], "")

    def test_sin_nada_del_contenido_sigue_preguntando(self):
        duda = {"dijo": "un almuerzo", "cantidad": 1, "observaciones": "", "opciones": ["Menú 1", "Menú 2"]}
        datos, en_duda = self._separar(dudas=[duda])
        self.assertEqual(datos["items"], [])
        self.assertEqual(len(en_duda), 1)

    def test_bebida_sin_azucar_es_nota_del_almuerzo(self):
        datos, en_duda = self._separar(
            items=[{"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": "lenteja, fruta"}],
            no_disponibles=["bebida sin azúcar"],
        )
        self.assertEqual(datos["no_disponibles"], [])
        self.assertEqual(datos["items"][0]["observaciones"], "lenteja, fruta, bebida sin azúcar")

    def test_bebida_sin_almuerzo_sigue_sin_estar(self):
        datos, _ = self._separar(no_disponibles=["bebida sin azúcar"])
        self.assertEqual(datos["no_disponibles"], ["bebida sin azúcar"])

    def test_el_caso_completo_del_chat(self):
        duda = {"dijo": "carne asada, lenteja", "cantidad": 1, "observaciones": "fruta",
                "opciones": ["Menú 1", "Menú 2"]}
        datos, en_duda = self._separar(dudas=[duda], no_disponibles=["bebida sin azúcar"])
        self.assertEqual(en_duda, [])
        self.assertEqual(datos["no_disponibles"], [])
        self.assertEqual(datos["items"][0]["nombre_catalogo"], "Menú 1")
        self.assertEqual(datos["items"][0]["observaciones"],
                         "fruta, Lenteja en vez de fríjol, bebida sin azúcar")

    def test_el_prompt_lleva_las_reglas(self):
        prompt = ia._system_prompt(candidatos=self.CATALOGO, contexto="")
        self.assertIn("NUNCA lo pongas en «dudas» entre menús", prompt)
        self.assertIn("bebida sin azúcar", prompt)


class CaldoConHuevoTests(TestCase):
    """25 nov: papa $4.000, huevo con papa $6.000, costilla $7.000. Con costilla y huevo,
    $8.000 en UNA línea: el de costilla más la adición ($1.000), que también se suma en el
    desayuno completo. Con la adición aparte, cocina podía echar dos huevos. El catálogo es el real de
    la franja de desayunos (25 nov), menos el precio del desayuno completo."""

    CATALOGO = [
        {"nombre": "Caldo de costilla", "precio": Decimal("7000"), "producto_id": 1, "franja_id": 2},
        {"nombre": "Caldo de papa con huevos", "nombre_producto": "Caldo de papa con huevo",
         "precio": Decimal("6000"), "producto_id": 3, "franja_id": 2},
        {"nombre": "Caldo de Papa", "precio": Decimal("4000"), "producto_id": 61, "franja_id": 2,
         "descripcion": "Caldo con papa"},
        {"nombre": "Adición huevo caldo", "precio": Decimal("1000"), "producto_id": 62, "franja_id": 2},
        {"nombre": "Huevo tibio", "precio": Decimal("5000"), "producto_id": 60, "franja_id": 2},
        {"nombre": "Huevo cocinado", "precio": Decimal("5000"), "producto_id": 53, "franja_id": 2},
        {"nombre": "Huevos al gusto", "precio": Decimal("8000"), "producto_id": 4, "franja_id": 2,
         "descripcion": "rancheros o pericos o fritos"},
        {"nombre": "Huevos al gusto con arroz", "precio": Decimal("9000"), "producto_id": 54, "franja_id": 2,
         "descripcion": "rancheros o pericos o fritos"},
        {"nombre": "Arepa con huevo", "nombre_producto": "Arepa rellena de desayuno", "precio": Decimal("9000"),
         "producto_id": 13, "franja_id": 2,
         "descripcion": "Huevo(rancheros, pericos, revueltos o batidos), queso y jamón"},
        {"nombre": "Huevo", "precio": Decimal("1000"), "producto_id": 40, "franja_id": 3, "adicional": True},
        {"nombre": "Desayuno completo", "precio": Decimal("17000"), "producto_id": 8, "franja_id": 2,
         "descripcion": "Caldo o changua o caldo de Papa con huevo , huevos(pericos, rancheros, batidos), "
                        "chocolate o jugo, arepa o pan"},
    ]
    CALDO, ADICION = "Caldo de costilla", "Adición huevo caldo"

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001119977")

    def _it(self, nombre, nota="", cantidad=1):
        return {"nombre_catalogo": nombre, "cantidad": cantidad, "observaciones": nota}

    def _decir(self, texto, *items, catalogo=None, **datos):
        base = {"intencion": "pedido", "items": list(items), "dudas": [], "fuera_de_horario": [],
                "no_disponibles": [], "cambios_no_permitidos": [], "quitar_items": [], "apartamento": "",
                "entrega_tipo": "", "entrega_hora": "", "pago_metodo": "", "pago_valor": -1,
                "pago_referencia": "", "_meta": {}}
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(services, "catalogo_vigente", return_value=catalogo or self.CATALOGO), \
             mock.patch.object(services, "metodos_pago_bot", return_value=METODOS), \
             mock.patch.object(ia, "interpretar_mensaje", return_value={**base, **datos}), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto=texto)
        self.conv.refresh_from_db()
        self.enviado = " ".join(c.kwargs["texto"] for c in enc.call_args_list)
        borrador = services.obtener_borrador_abierto(self.conv)
        return [(i["nombre"], i["cantidad"]) for i in borrador.items], borrador.total

    def test_caldo_de_costilla_con_huevo_vale_ocho_mil(self):
        # El mensaje del chat de prueba (25 nov): salió a $7.000 porque la adición se llama «… caldo».
        lineas, total = self._decir("mregalas un caldo de costilla con huevo", self._it(self.CALDO, "con huevo"))
        self.assertEqual((lineas, total), ([(self.CALDO, 1)], Decimal("8000")))

    def test_caldo_a_secas_es_el_de_costilla(self):
        # Chat real (2 dic): «Me regalas 2 caldo por favor» salió como 2 caldos de papa.
        for texto in ("Me regalas 2 caldo por favor", "dos calditos porfa"):
            BorradorPedido.objects.all().delete()
            lineas, total = self._decir(texto, self._it("Caldo de Papa", "", 2))
            self.assertEqual((lineas, total), ([(self.CALDO, 2)], Decimal("14000")), texto)

    def test_caldo_de_papa_dicho_se_respeta(self):
        lineas, total = self._decir("2 caldos de papa", self._it("Caldo de Papa", "", 2))
        self.assertEqual((lineas, total), ([("Caldo de Papa", 2)], Decimal("8000")))

    def test_al_caldo_con_huevo_le_ponen_costilla(self):
        # El de huevo ($6.000) o el de papa ($4.000) con costilla es el de costilla.
        for nombre, nota in (("Caldo de papa con huevos", "con costilla"), ("Caldo de Papa", "con huevo y costilla"),
                             ("Caldo de Papa", "")):
            BorradorPedido.objects.all().delete()
            lineas, total = self._decir("un caldo con huevo y costilla", self._it(nombre, nota))
            self.assertEqual((lineas, total), ([(self.CALDO, 1)], Decimal("8000")), (nombre, nota))

    def test_los_demas_caldos_a_su_precio(self):
        for texto, nombre, nota, queda, precio in (
            ("un caldo de papa", "Caldo de Papa", "", "Caldo de Papa", "4000"),
            ("un caldo de huevo con papa", "Caldo de papa con huevos", "", "Caldo de papa con huevos", "6000"),
            ("un caldo de papa con huevo", "Caldo de Papa", "con huevo, sin cilantro", "Caldo de papa con huevos", "6000"),
            ("un caldo de costilla", self.CALDO, "", self.CALDO, "7000"),
            ("caldo de papa con costilla", "Caldo de Papa", "con costilla", self.CALDO, "7000"),
            ("caldo de papa sin huevo", "Caldo de Papa", "sin huevo", "Caldo de Papa", "4000"),
            ("caldo de costilla sin huevo", self.CALDO, "sin huevo", self.CALDO, "7000"),
            ("caldo de costilla sin cilantro", self.CALDO, "sin cilantro", self.CALDO, "7000"),
        ):
            with self.subTest(texto=texto):
                BorradorPedido.objects.all().delete()
                lineas, total = self._decir(texto, self._it(nombre, nota))
                self.assertEqual((lineas, total), ([(queda, 1)], Decimal(precio)))

    def test_el_de_papa_con_huevo_no_cobra_ademas_la_adicion(self):
        lineas, total = self._decir("un caldo de papa con huevo", self._it("Caldo de Papa", "con huevo"),
                                    self._it(self.ADICION))
        self.assertEqual((lineas, total), ([("Caldo de papa con huevos", 1)], Decimal("6000")))

    def test_le_ponen_huevo_al_de_papa_en_otro_mensaje(self):
        self._decir("un caldo de papa", self._it("Caldo de Papa"))
        lineas, total = self._decir("con huevo porfa", self._it("Caldo de Papa", "con huevo"))
        self.assertEqual((lineas, total), ([("Caldo de papa con huevos", 1)], Decimal("6000")))

    def test_la_ia_devuelve_dos_caldos_por_uno(self):
        lineas, total = self._decir("un caldo de costilla con huevo",
                                    self._it(self.CALDO), self._it("Caldo de papa con huevos"))
        self.assertEqual((lineas, total), ([(self.CALDO, 1)], Decimal("8000")))
        BorradorPedido.objects.all().delete()
        _, total = self._decir("un caldo de costilla y un caldo de huevo con papa",
                               self._it(self.CALDO), self._it("Caldo de papa con huevos"))
        self.assertEqual(total, Decimal("13000"))

    def test_dos_caldos_dos_adiciones_y_uno_de_cada_uno(self):
        _, total = self._decir("dos caldos de costilla con huevo", self._it(self.CALDO, "con huevo", 2))
        self.assertEqual(total, Decimal("16000"))
        linea = {"nombre": self.CALDO, "cantidad": 2, "observaciones": "1 con huevo / 1 sin nota"}
        self.assertEqual(services._caldos_con_huevo(linea, self.CATALOGO), 1)

    def test_si_la_ia_ya_puso_la_adicion_no_se_cobra_dos_veces(self):
        for nota in ("con huevo", ""):
            _, total = self._decir("un caldo de costilla con huevo", self._it(self.CALDO, nota),
                                   self._it(self.ADICION))
            self.assertEqual(total, Decimal("8000"))

    def test_la_ia_lo_deja_como_huevo_tibio_duda_o_no_lo_hay(self):
        for items, datos in (
            ([self._it(self.CALDO), self._it("Huevo tibio")], {}),
            ([self._it(self.CALDO), self._it("Huevo cocinado")], {}),
            ([self._it(self.CALDO), self._it("Huevos al gusto")], {}),
            ([self._it(self.CALDO)], {"no_disponibles": ["huevo"]}),
            ([self._it(self.CALDO)], {"fuera_de_horario": ["Huevo"]}),
            ([self._it(self.CALDO)], {"dudas": [{"dijo": "huevo", "cantidad": 1, "observaciones": "",
                                                 "opciones": ["Huevo tibio", "Huevos al gusto"]}]}),
            ([], {"no_disponibles": ["caldo de costilla con huevo"]}),
            ([], {"dudas": [{"dijo": "caldo de costilla con huevo", "cantidad": 1, "observaciones": "",
                             "opciones": ["Caldo de costilla", "Caldo de papa con huevos"]}]}),
        ):
            with self.subTest(items=items, datos=datos):
                BorradorPedido.objects.all().delete()
                lineas, total = self._decir("un caldo de costilla con huevo", *items, **datos)
                self.assertEqual((lineas, total), ([(self.CALDO, 1)], Decimal("8000")))
                self.assertNotIn("No tengo", self.enviado)

    def test_otro_huevo_pedido_aparte_se_cobra_aparte(self):
        lineas, total = self._decir("un caldo de costilla con huevo y unos huevos pericos",
                                    self._it(self.CALDO, "con huevo"), self._it("Huevos al gusto", "pericos"))
        self.assertEqual(lineas, [(self.CALDO, 1), ("Huevos al gusto", 1)])
        self.assertEqual(total, Decimal("16000"))
        for texto in ("caldo de costilla y un huevo tibio", "caldo de costilla y huevos pericos",
                      "caldo de costilla sin huevo", "caldo de costilla", "huevos pericos y caldo de costilla",
                      "caldo de costilla y huevo cocinado", "caldo de costilla y huevos al gusto"):
            self.assertFalse(intenciones.caldo_con_costilla_y_huevo(texto), texto)

    def test_la_adicion_sigue_al_caldo_entre_mensajes(self):
        self._decir("un caldo de costilla", self._it(self.CALDO))
        self.assertEqual(self._decir("ponle huevo", self._it(self.CALDO, "con huevo"))[1], Decimal("8000"))
        self.assertEqual(self._decir("que sean dos caldos", self._it(self.CALDO, "", 2))[1], Decimal("16000"))
        lineas, total = self._decir("mejor sin huevo", self._it(self.CALDO, "sin huevo", 2))
        self.assertEqual((lineas, total), ([(self.CALDO, 2)], Decimal("14000")))

    def test_quitar_la_adicion_o_el_caldo(self):
        self._decir("un caldo de costilla con huevo", self._it(self.CALDO, "con huevo, poca sal"))
        lineas, _ = self._decir("quítame la adición de huevo", quitar_items=[self.ADICION])
        self.assertEqual(lineas, [(self.CALDO, 1)])
        self.assertEqual(services.obtener_borrador_abierto(self.conv).items[0]["observaciones"], "poca sal")
        self._decir("caldo de costilla con huevo y huevo tibio", self._it(self.CALDO, "con huevo"),
                    self._it("Huevo tibio"))
        lineas, _ = self._decir("quítame el caldo", quitar_items=[self.CALDO])
        self.assertEqual(lineas, [("Huevo tibio", 1)])

    def _cambiar_confirmado(self, *lineas, **datos):
        pedido = SimpleNamespace(pk=1, metodo_pago_id=1)
        lineas = [{"detalle_id": i, "producto_id": 1 if "Caldo" in n else 62, "nombre": n, "cantidad": c,
                   "precio_unitario": "0", "observaciones": nota, "franja_id": 2, "ya_vendido": True}
                  for i, (n, c, nota) in enumerate(lineas, 1)]
        base = {"intencion": "corregir_pedido", "items": [], "dudas": [], "no_disponibles": [], "quitar_items": []}
        with mock.patch.object(services, "catalogo_vigente", return_value=self.CATALOGO + [
                {"nombre": "Gaseosa", "precio": Decimal("4000"), "producto_id": 9, "franja_id": 2}]), \
             mock.patch.object(services, "pedido_del_dia", return_value=pedido), \
             mock.patch.object(services, "es_editable", return_value=True), \
             mock.patch.object(services, "metodos_pago_bot", return_value=METODOS), \
             mock.patch.object(services, "_lineas_del_pedido", return_value=lineas), \
             mock.patch.object(services, "_iniciar_modificacion", return_value="respuesta") as inicia:
            services._modificar_pedido_del_dia(conversacion=self.conv, datos={**base, **datos}, texto="un cambio")
        self.items = inicia.call_args.kwargs["items"]
        return [(i["nombre"], i["cantidad"]) for i in self.items]

    def test_en_un_pedido_confirmado_solo_si_el_cambio_es_del_caldo(self):
        viejo = (self.CALDO, 1, "con huevo")
        self.assertEqual(self._cambiar_confirmado(viejo, items=[self._it("Gaseosa")]),
                         [(self.CALDO, 1), ("Gaseosa", 1)])
        # Otro caldo igual: la línea ya vendida sube de cantidad y conserva su precio.
        self.assertEqual(self._cambiar_confirmado(viejo, items=[self._it(self.CALDO, "con huevo")]), [(self.CALDO, 2)])
        # Uno nuevo con huevo, aparte del que ya tenía: ese sí lleva la adición.
        self.assertEqual(
            self._cambiar_confirmado((self.CALDO, 1, ""), items=[self._it(self.CALDO, "con huevo")]),
            [(self.CALDO, 1), (self.CALDO, 1)])
        self.assertEqual([i.get("adicion_id") for i in self.items], [None, 62])

    def test_la_linea_confirmada_que_vuelve_a_pedir_se_cobra_de_nuevo(self):
        def linea(nota, precio_vendido):
            return {"detalle_id": 5, "producto_id": 1, "nombre": self.CALDO, "cantidad": 1, "franja_id": 2,
                    "precio_unitario": "7000", "observaciones": nota, "precio_vendido": precio_vendido}
        for nota, vendido, adicion, conserva in (("con huevo", "7000", 62, False), ("sin huevo", "8000", None, False),
                                                 ("poca sal", "7000", None, True)):
            listas = services._cuadrar_huevo_del_caldo([linea(nota, vendido)], self.CATALOGO)
            self.assertEqual(listas[0].get("adicion_id"), adicion, nota)
            item = services._items_de_pedido(listas, con_detalle=True)[0]
            self.assertEqual(item["detalle_id"], 5 if conserva else None, nota)
        # La que nadie volvió a pedir no cambia, aunque diga «con huevo».
        vendida = {**linea("con huevo", None), "ya_vendido": True}
        self.assertEqual(services._cuadrar_huevo_del_caldo([vendida], self.CATALOGO), [vendida])

    def test_el_resumen_trae_una_sola_linea_con_el_precio_sumado(self):
        self._decir("un caldo de costilla con huevo", self._it(self.CALDO, "con huevo"))
        texto = respuestas.texto_resumen_pedido(services.obtener_borrador_abierto(self.conv))
        self.assertIn("• 1x Caldo de costilla _(con huevo)_ — $8.000", texto)
        self.assertIn("*Total: $8.000*", texto)
        self.assertNotIn("Adición", texto)

    def test_al_confirmar_va_una_linea_por_caldo_con_su_precio(self):
        self._decir("dos caldos de costilla, uno con huevo",
                    self._it(self.CALDO, "con huevo, poca sal"), self._it(self.CALDO))
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(borrador.total, Decimal("15000"))
        self.assertEqual(services._items_de_pedido(borrador.items), [
            {"producto_id": 1, "cantidad": 1, "observaciones": "con huevo, poca sal", "adicion_id": 62},
            {"producto_id": 1, "cantidad": 1, "observaciones": ""},
        ])
        borrador.cliente_id = 999
        with mock.patch.object(services.Cliente.objects, "get"), \
             mock.patch.object(services, "crear_pedido") as crear, \
             mock.patch.object(services, "carga_a_cuenta", return_value=False), \
             mock.patch.object(services, "_traer_pago_previo"):
            crear.return_value = SimpleNamespace(pk=1, total=Decimal("15000"))
            services.confirmar_borrador(borrador=borrador)
        self.assertEqual(crear.call_args.kwargs["items"], services._items_de_pedido(borrador.items))

    def test_adicion_pedida_como_producto_se_funde_en_el_caldo(self):
        lineas, total = self._decir("caldo de costilla con adición de huevo", self._it(self.CALDO), self._it(self.ADICION))
        self.assertEqual((lineas, total), ([(self.CALDO, 1)], Decimal("8000")))
        self.assertIn("con huevo", services.obtener_borrador_abierto(self.conv).items[0]["observaciones"])
        BorradorPedido.objects.all().delete()
        lineas, total = self._decir("desayuno completo con adición de huevo", self._it("Desayuno completo", "pan"),
                                    self._it(self.ADICION))
        self.assertEqual((lineas, total), ([("Desayuno completo", 1)], Decimal("18000")))
        # La de más, o la de un caldo de papa, sigue en su línea.
        BorradorPedido.objects.all().delete()
        lineas, total = self._decir("caldo de costilla con huevo y dos adiciones más", self._it(self.CALDO, "con huevo"),
                                    self._it(self.ADICION, cantidad=3))
        self.assertEqual((lineas, total), ([(self.CALDO, 1), (self.ADICION, 2)], Decimal("10000")))

    def test_un_borrador_de_antes_se_pasa_a_una_linea(self):
        viejas = [{"producto_id": 1, "nombre": self.CALDO, "cantidad": 1, "precio_unitario": "7000", "franja_id": 2,
                   "observaciones": "con huevo"},
                  {"producto_id": 62, "nombre": self.ADICION, "cantidad": 1, "precio_unitario": "1000", "franja_id": 2,
                   "observaciones": "para el caldo", "por_caldo": 1}]
        listas = services._cuadrar_huevo_del_caldo(viejas, self.CATALOGO)
        self.assertEqual([(l["nombre"], l.get("adicion_id")) for l in listas], [(self.CALDO, 62)])

    def test_sin_la_adicion_creada_queda_la_nota(self):
        catalogo = [c for c in self.CATALOGO if c["producto_id"] != 62]
        lineas, total = self._decir("caldo de costilla con huevo", self._it(self.CALDO, "con huevo"), catalogo=catalogo)
        self.assertEqual((lineas, total), ([(self.CALDO, 1)], Decimal("7000")))

    def test_la_adicion_de_huevo_en_el_desayuno_completo(self):
        desayuno = "Desayuno completo"
        for nota, adiciones in (
            ("caldo de costilla con huevo, huevos pericos, chocolate, pan", 1),
            ("caldo de costilla (con huevo), rancheros, jugo, arepa", 1),
            ("caldo de huevo y costilla, pericos, jugo, pan", 1),
            ("caldo de costilla, adición de huevo, pericos, jugo, pan", 1),
            ("caldo de costilla, huevos pericos, chocolate, pan", 0),
            ("caldo de costilla y huevos pericos, chocolate, pan", 0),
            ("caldo de costilla con huevos pericos, chocolate, pan", 0),
            ("caldo de papa con huevo, pericos, jugo, pan", 0),
            ("caldo de costilla sin huevo, pericos, jugo, pan", 0),
            ("changua, huevos rancheros, jugo, pan", 0),
        ):
            with self.subTest(nota=nota):
                BorradorPedido.objects.all().delete()
                lineas, total = self._decir(f"desayuno completo, {nota}", self._it(desayuno, nota))
                self.assertEqual(lineas, [(desayuno, 1)])
                self.assertEqual(total, Decimal("17000") + 1000 * adiciones)

    def test_desayuno_si_la_ia_parte_el_caldo(self):
        texto = "un desayuno completo con caldo de costilla con huevo, pericos, jugo y pan"
        for items in ([self._it("Desayuno completo", "caldo de costilla, pericos, jugo, pan")],
                      [self._it("Desayuno completo", "pericos, jugo, pan"), self._it(self.CALDO, "con huevo")],
                      [self._it("Desayuno completo", "caldo de costilla con huevo, pericos, jugo, pan"),
                       self._it(self.ADICION)]):
            with self.subTest(items=items):
                BorradorPedido.objects.all().delete()
                lineas, total = self._decir(texto, *items)
                self.assertEqual((lineas, total), ([("Desayuno completo", 1)], Decimal("18000")))

    def test_quitar_la_adicion_del_desayuno_conserva_sus_huevos(self):
        self._decir("desayuno completo", self._it("Desayuno completo",
                                                  "caldo de costilla con huevo, huevos pericos, jugo, pan"))
        lineas, total = self._decir("quítame la adición de huevo", quitar_items=[self.ADICION])
        self.assertEqual((lineas, total), ([("Desayuno completo", 1)], Decimal("17000")))
        self.assertEqual(services.obtener_borrador_abierto(self.conv).items[0]["observaciones"],
                         "caldo de costilla, huevos pericos, jugo, pan")


class AlmuerzoPorPartesTests(SimpleTestCase):
    """23 nov: «pollo / frijol / Huevo / jugo» son las partes de UN almuerzo. Los mensajes y
    las respuestas de la IA son los guardados en producción; el catálogo es de prueba."""

    CATALOGO = MenuPorContenidoTests.CATALOGO + [
        {"nombre": "Pechuga asada", "precio": Decimal("18000"), "producto_id": 23, "especial": True},
        {"nombre": "Gaseosa", "precio": Decimal("4000"), "producto_id": 24},
    ]
    PRIMERO = "Me regalas \npollo\nfrijol\nHuevo\nMe avisas cuando salga porfa, para estar pendiente"
    SEGUNDO = "pollo\nfrijol\nHuevo\njugo"
    NOTA = "Fríjol en vez de lenteja, huevo en vez de sopa"

    def _partes(self, texto, lineas=(), catalogo=None, **datos):
        base = {"intencion": "pedido", "items": [], "dudas": [], "no_disponibles": [], "fuera_de_horario": []}
        return services._almuerzo_por_partes({**base, **datos}, catalogo or self.CATALOGO, texto, lineas)

    def _linea(self, nombre="Menú 2", cantidad=1, nota=""):
        return {"nombre": nombre, "cantidad": cantidad, "observaciones": nota}

    def test_el_primer_mensaje_real(self):
        datos = self._partes(
            self.PRIMERO, [self._linea()], no_disponibles=["frijol"],
            items=[{"nombre_catalogo": "Menú 2", "cantidad": 1, "observaciones": "con huevo en vez del jugo"}],
        )
        self.assertEqual(datos["items"], [{"nombre_catalogo": "Menú 2", "cantidad": 1, "observaciones": self.NOTA}])
        self.assertEqual(datos["no_disponibles"], [])

    def test_la_correccion_real_es_un_solo_almuerzo(self):
        dudas = [{"dijo": d, "cantidad": 1, "opciones": o, "observaciones": ""} for d, o in (
            ("pollo", ["Menú 2", "Pechuga asada"]), ("frijol", ["Menú 1"]), ("Huevo", []), ("jugo", []))]
        datos = self._partes(self.SEGUNDO, [self._linea(nota="con huevo en vez del jugo, frijol")],
                             dudas=dudas, fuera_de_horario=["Huevo"])
        self.assertEqual(datos["items"], [{"nombre_catalogo": "Menú 2", "cantidad": 1, "observaciones": self.NOTA}])
        self.assertEqual((datos["dudas"], datos["fuera_de_horario"]), ([], []))

    def test_conserva_lo_que_la_lista_no_repite(self):
        datos = self._partes(self.SEGUNDO, [self._linea(nota="sin ensalada, con fruta")])
        self.assertEqual(datos["items"][0]["observaciones"], "sin ensalada, " + self.NOTA)

    def test_su_propio_principio_y_la_sopa(self):
        self.assertEqual(self._partes("pollo, lenteja, jugo")["items"][0]["observaciones"], "")
        self.assertEqual(self._partes("pollo con sopa")["items"][0]["observaciones"], "con sopa")

    def test_si_dice_algo_mas_sigue_el_camino_de_siempre(self):
        for texto in ("pollo, frijol y una gaseosa", "dos de pollo con frijol", "2 pollo frijol", "pollo",
                      "pollo frijol y huevo adicional", "pollo con huevo en vez del jugo", "¿hay pollo con frijol?",
                      "pollo y carne con frijol", "pollo con frijol y lenteja", "pollo sin jugo", "menú 1 con pollo",
                      "pollo con huevo por el jugo", "pollo con huevo y fruta"):
            self.assertEqual(self._partes(texto)["items"], [], texto)

    def test_si_tambien_es_un_especial_se_sigue_preguntando(self):
        catalogo = self.CATALOGO + [{"nombre": "Pollo asado", "precio": 1, "producto_id": 25, "especial": True}]
        self.assertEqual(self._partes(self.SEGUNDO, catalogo=catalogo)["items"], [])

    def test_con_otro_almuerzo_en_el_pedido_no_se_adivina(self):
        for lineas in ([self._linea("Menú 1")], [self._linea(cantidad=2)], [self._linea(), self._linea("Menú 1")]):
            self.assertEqual(self._partes(self.SEGUNDO, lineas)["items"], [])

    def test_me_avisas_cuando_salga_no_deja_el_pedido_esperando(self):
        avisa = {"entrega_tipo": "avisa", "entrega_hora": ""}
        self.assertEqual(services._entrega_cuando_avise(avisa, self.PRIMERO)["entrega_tipo"], "")
        self.assertEqual(
            services._entrega_cuando_avise(avisa, "un menú 1, yo te aviso cuando lo manden")["entrega_tipo"], "avisa")


class AlmuerzoQueEsEspecialTests(SimpleTestCase):
    """27 nov: «Por favor 1 almuerzo / 1 especial carne a la plancha» es UN plato. La
    IA devolvió Menú 1 + Carne a la plancha y cobró $38.000."""

    CATALOGO = MenuPorContenidoTests.CATALOGO + [
        {"nombre": "Carne a la plancha", "precio": Decimal("24000"), "producto_id": 30, "especial": True},
        {"nombre": "Gaseosa", "precio": Decimal("4000"), "producto_id": 24},
    ]
    REAL = "Buen día,\n\nPor favor 1 almuerzo\n\n1 especial carne a la plancha\n\nApt 347"

    def _it(self, nombre, cantidad=1, nota=""):
        return {"nombre_catalogo": nombre, "cantidad": cantidad, "observaciones": nota}

    def _items(self, texto, *items):
        datos = {"intencion": "pedido", "items": list(items)}
        return services._almuerzo_que_es_especial(datos, self.CATALOGO, texto)["items"]

    def test_el_mensaje_real_es_solo_el_especial(self):
        items = self._items(self.REAL, self._it("Menú 1"), self._it("Carne a la plancha"))
        self.assertEqual(items, [self._it("Carne a la plancha")])

    def test_las_notas_del_menu_pasan_al_especial_y_lo_demas_queda(self):
        items = self._items("2 almuerzos\n2 especiales de carne a la plancha sin ensalada, una gaseosa",
                            self._it("Menú 1", 2, "sin ensalada"), self._it("Carne a la plancha", 2),
                            self._it("Gaseosa"))
        self.assertEqual(items, [self._it("Carne a la plancha", 2, "sin ensalada"), self._it("Gaseosa")])

    def test_si_son_dos_platos_no_se_toca(self):
        casos = (
            ("1 almuerzo y 1 especial de carne a la plancha", "Menú 1"),
            ("1 almuerzo, otro especial de carne", "Menú 1"),
            ("1 almuerzo No. 1\n1 especial carne a la plancha", "Menú 1"),
            ("1 almuerzo de pollo\n1 especial carne a la plancha", "Menú 2"),  # el Menú 2 trae pollo
            ("2 almuerzos\n1 especial carne a la plancha", "Menú 1"),
        )
        for texto, menu in casos:
            items = self._items(texto, self._it(menu), self._it("Carne a la plancha"))
            self.assertEqual(len(items), 2, texto)

    def test_cuenta_los_almuerzos_sin_decir_cual(self):
        self.assertEqual(intenciones.almuerzos_sin_decir_cual(self.REAL), 1)
        self.assertEqual(intenciones.almuerzos_sin_decir_cual("dos almuerzos"), 2)
        self.assertEqual(intenciones.almuerzos_sin_decir_cual("el menú 2"), 0)
        self.assertEqual(intenciones.almuerzos_sin_decir_cual("1 almuerzo y 1 especial"), 0)


class AlmuerzoPorPartesChatTests(TestCase):
    """El mismo caso, de punta a punta: el borrador que queda y lo que recibe el cliente."""

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001119966")

    def _decir(self, texto, **datos):
        base = {"intencion": "pedido", "items": [], "dudas": [], "fuera_de_horario": [], "no_disponibles": [],
                "cambios_no_permitidos": [], "quitar_items": [], "apartamento": "", "entrega_tipo": "",
                "entrega_hora": "", "pago_metodo": "", "pago_valor": -1, "pago_referencia": "", "_meta": {}}
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(services, "catalogo_vigente", return_value=AlmuerzoPorPartesTests.CATALOGO), \
             mock.patch.object(services, "metodos_pago_bot", return_value=[(1, "Nequi")]), \
             mock.patch.object(ia, "interpretar_mensaje", return_value={**base, **datos}), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto=texto)
        self.conv.refresh_from_db()
        return services.obtener_borrador_abierto(self.conv), " ".join(c.kwargs["texto"] for c in enc.call_args_list)

    def test_los_tres_mensajes_dejan_un_solo_almuerzo(self):
        menu = {"nombre_catalogo": "Menú 2", "cantidad": 1, "observaciones": ""}
        self._decir("Menú 2", items=[menu])
        borrador, _ = self._decir(
            AlmuerzoPorPartesTests.PRIMERO, no_disponibles=["frijol"], entrega_tipo="avisa",
            items=[{**menu, "observaciones": "con huevo en vez del jugo"}])
        self.assertFalse(services.espera_aviso(borrador.observaciones))
        dudas = [{"dijo": d, "cantidad": 1, "opciones": o, "observaciones": ""} for d, o in (
            ("pollo", ["Menú 2", "Pechuga asada"]), ("frijol", ["Menú 1"]), ("Huevo", []), ("jugo", []))]
        borrador, enviado = self._decir(AlmuerzoPorPartesTests.SEGUNDO, dudas=dudas, fuera_de_horario=["Huevo"])
        self.assertEqual([(i["nombre"], i["cantidad"], i["observaciones"]) for i in borrador.items],
                         [("Menú 2", 1, AlmuerzoPorPartesTests.NOTA)])
        self.assertNotIn("No tengo", enviado)


class PideAvisoDeSalidaTests(TestCase):
    """18 nov: «me avisas cuando salga por favor» → «¡Con gusto! 🙌», sin IA."""

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001119955")

    def test_frases_que_piden_el_aviso(self):
        for texto in ("me avisas cuando salga por favor", "Me avisas cuando salga", "avísame cuando salga",
                      "me avisan cuando salga el pedido porfa", "me avisas cuando lo manden 🙏",
                      "veci me avisa cuando salga el almuerzo gracias", "me puedes avisar cuando salga?",
                      "avisame apenas lo despachen"):
            self.assertEqual(intenciones.detectar_intencion(texto), intenciones.AVISO_SALIDA, texto)

    def test_no_cuenta_si_dice_algo_mas_o_si_es_el_cliente_quien_avisa(self):
        for texto in ("me avisas cuando salga y agrégale un jugo", "yo te aviso cuando lo manden",
                      "le aviso cuando pague", "me avisas cuando salga, son 2 almuerzos",
                      "ya salió mi pedido?"):
            self.assertNotEqual(intenciones.detectar_intencion(texto), intenciones.AVISO_SALIDA, texto)

    @override_settings(WHATSAPP_IA={"ENABLED": True})
    def test_responde_con_gusto_sin_gastar_ia(self):
        with mock.patch.object(ia, "interpretar_mensaje") as interpretar, \
                mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto="me avisas cuando salga por favor")
        interpretar.assert_not_called()
        self.assertEqual(enc.call_args.kwargs["texto"], "¡Con gusto! 🙌")


class ComponenteComoNotaTests(SimpleTestCase):
    """18 nov (audio): «es todo completo, pero la lenteja aparte… una de mis hijas es
    alérgica» → nota «lenteja aparte (alergia)» del almuerzo, no «No tengo…»."""

    CATALOGO = MenuPorContenidoTests.CATALOGO
    AUDIO = ("De si es con lenteja, pero la lenteja va aparte, o sea, es todo completo, pero la lenteja "
             "aparte, es decir, la bandeja no puede tocar la lenteja porque una de mis hijas es alérgica esa.")

    def test_audio_con_el_almuerzo_ya_en_el_borrador(self):
        lineas = [{"nombre": "Menú 2", "cantidad": 2, "observaciones": "con fruta"}]
        datos = services._componentes_como_nota(
            {"items": [], "no_disponibles": ["Porción de lenteja"]}, self.CATALOGO, self.AUDIO, lineas_pedido=lineas,
        )
        self.assertEqual(datos["no_disponibles"], [])
        self.assertEqual(datos["items"], [{"nombre_catalogo": "Menú 2", "cantidad": 2,
                                           "observaciones": "con fruta, lenteja aparte (alergia)"}])

    def test_en_el_mismo_mensaje_va_al_menu_que_trae_ese_principio(self):
        datos = services._componentes_como_nota(
            {"items": [{"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": ""},
                       {"nombre_catalogo": "Menú 2", "cantidad": 1, "observaciones": ""}],
             "no_disponibles": ["porción de lenteja"]},
            self.CATALOGO, "un menú 1 y un menú 2 con porción de lenteja",
        )
        self.assertEqual([it["observaciones"] for it in datos["items"]], ["", "porción de lenteja"])
        self.assertEqual(datos["no_disponibles"], [])

    def test_porcion_de_carne_es_la_proteina(self):
        datos = services._componentes_como_nota(
            {"items": [{"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": ""}],
             "no_disponibles": ["porción de carne"]},
            self.CATALOGO, "menú 1 con la porción de carne aparte",
        )
        self.assertEqual(datos["items"][0]["observaciones"], "carne asada aparte")

    def test_sin_almuerzo_en_el_pedido_sigue_sin_estar(self):
        datos = services._componentes_como_nota(
            {"items": [], "no_disponibles": ["porción de lenteja"]}, self.CATALOGO, "porción de lenteja",
        )
        self.assertEqual(datos["no_disponibles"], ["porción de lenteja"])

    def test_lo_que_no_es_del_menu_sigue_sin_estar(self):
        datos = services._componentes_como_nota(
            {"items": [{"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": ""}],
             "no_disponibles": ["pizza"]},
            self.CATALOGO, "menú 1 y una pizza",
        )
        self.assertEqual(datos["no_disponibles"], ["pizza"])
        self.assertEqual(datos["items"][0]["observaciones"], "")

    def test_el_prompt_lleva_la_regla(self):
        self.assertIn("Porción de lenteja", ia._system_prompt(candidatos=self.CATALOGO, contexto=""))


class NotaDeAlmuerzoConfirmadoTests(TestCase):
    """18 nov: con el almuerzo ya confirmado, «la lenteja aparte» se anota para
    cocina aunque la IA lo tome como pedido o devuelva el mismo menú (no suma otro
    almuerzo ni dice «No tengo»)."""

    CATALOGO = MenuPorContenidoTests.CATALOGO

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001110077", cliente_id=7)
        for nombre, valor in (
            ("catalogo_vigente", self.CATALOGO),
            ("opciones_otro_horario", []),
            ("respondio_recordatorio", False),
            ("complementarias_vigentes", []),
            ("franja_complementaria_mencionada", None),
            ("franja_de_imagen_mencionada", None),
            ("metodos_pago_bot", METODOS),
        ):
            parche = mock.patch.object(services, nombre, return_value=valor)
            parche.start()
            self.addCleanup(parche.stop)

    def _pedido(self, estado="recibido"):
        detalle = SimpleNamespace(pk=81, producto_id=22, producto=SimpleNamespace(nombre="Menú 2"),
                                  cantidad=1, precio_unitario=Decimal("14000"), observaciones="")
        detalles = mock.Mock()
        detalles.select_related.return_value.order_by.return_value = [detalle]
        return SimpleNamespace(pk=25, estado=estado, cliente_id=7, metodo_pago_id=2,
                               total=Decimal("14000"), detalles=detalles, observaciones="", cliente="Apto 301")

    def _ia(self, intencion, items=(), no_disponibles=()):
        return {
            "intencion": intencion, "items": list(items), "fuera_de_horario": [],
            "no_disponibles": list(no_disponibles), "cambios_no_permitidos": [], "entrega_tipo": "",
            "entrega_hora": "", "apartamento": "", "pago_metodo": "", "pago_valor": -1,
            "pago_referencia": "", "quitar_items": [], "dudas": [], "_meta": {},
        }

    def _escribir(self, texto, datos):
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(ia, "interpretar_mensaje", return_value=datos), \
             mock.patch.object(services, "pedido_del_dia", return_value=self._pedido()), \
             mock.patch.object(services, "anotar_correccion") as anotar, \
             mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto=texto)
        return anotar, enc

    def test_la_ia_lo_toma_como_pedido_con_porcion_no_disponible(self):
        texto = "la lenteja aparte porfa, mi hija es alérgica"
        anotar, enc = self._escribir(texto, self._ia("pedido", no_disponibles=["Porción de lenteja"]))
        anotar.assert_called_once()
        self.assertEqual(anotar.call_args.args[1], texto)
        self.assertIn("Le pasé a cocina", enc.call_args.kwargs["texto"])
        self.assertNotIn("No tengo", enc.call_args.kwargs["texto"])
        self.assertFalse(BorradorPedido.objects.filter(conversacion=self.conv).exists())

    def test_la_ia_devuelve_el_mismo_menu_no_suma_otro_almuerzo(self):
        datos = self._ia("corregir_pedido",
                         items=[{"nombre_catalogo": "Menú 2", "cantidad": 1, "observaciones": "lenteja aparte"}])
        anotar, enc = self._escribir("la lenteja aparte", datos)
        anotar.assert_called_once()
        self.assertFalse(BorradorPedido.objects.filter(conversacion=self.conv).exists())

    def test_agregar_otro_almuerzo_con_la_nota_si_es_agregar(self):
        datos = self._ia("corregir_pedido",
                         items=[{"nombre_catalogo": "Menú 2", "cantidad": 1, "observaciones": "lenteja aparte"}])
        anotar, enc = self._escribir("agrégale otro menú 2 con la lenteja aparte", datos)
        anotar.assert_not_called()
        self.assertTrue(BorradorPedido.objects.filter(conversacion=self.conv).exists())

    def test_algo_que_no_es_del_menu_no_se_vuelve_nota(self):
        anotar, enc = self._escribir("la lenteja aparte y una pizza",
                                     self._ia("pedido", no_disponibles=["Porción de lenteja", "pizza"]))
        anotar.assert_not_called()


# =========================================================================== #
#  Confirmaciones de entrega (message.ack) y estado de la sesión — 19 nov 2026
# =========================================================================== #
def _evento_waha(evento: str, payload: dict) -> tuple[bytes, str]:
    cuerpo = json.dumps({"event": evento, "session": "default", "payload": payload}).encode()
    return cuerpo, firmar(cuerpo, "secreto-de-prueba")


@override_settings(WHATSAPP_WAHA=CONF_ACTIVA)
class AckEntregaTests(TestCase):
    WAMID = "true_573001112233@c.us_3EB0AAAABBBBCCCC"

    def setUp(self):
        self.envio = Envio.objects.create(
            numero="573001112233", texto="Hola", estado=Envio.Estado.ENVIADO,
            wamid=self.WAMID, enviado_en=timezone.now(),
        )

    def _ack(self, ack, id_mensaje=None, from_me=True):
        cuerpo, firma = _evento_waha("message.ack", {
            "id": id_mensaje or self.WAMID, "fromMe": from_me, "ack": ack, "ackName": "x",
        })
        return services.procesar_webhook(cuerpo=cuerpo, cabecera_firma=firma)

    def test_el_ack_queda_en_el_envio(self):
        self.assertEqual(self._ack(2), {"acks": 1})
        self.envio.refresh_from_db()
        self.assertEqual(self.envio.ack, Envio.Ack.ENTREGADO)
        self.assertIsNotNone(self.envio.ack_en)

    def test_un_ack_tardio_no_baja_el_nivel(self):
        self._ack(3)
        self.assertEqual(self._ack(1), {"acks": 0})
        self.envio.refresh_from_db()
        self.assertEqual(self.envio.ack, Envio.Ack.LEIDO)

    def test_el_error_se_guarda_siempre(self):
        self._ack(1)
        self._ack(-1)
        self.envio.refresh_from_db()
        self.assertEqual(self.envio.ack, Envio.Ack.ERROR)

    def test_encuentra_el_envio_aunque_whatsapp_reporte_el_chat_como_lid(self):
        self._ack(2, id_mensaje="true_99887766@lid_3EB0AAAABBBBCCCC")
        self.envio.refresh_from_db()
        self.assertEqual(self.envio.ack, Envio.Ack.ENTREGADO)

    def test_id_como_objeto(self):
        self._ack(1, id_mensaje={"fromMe": True, "_serialized": self.WAMID})
        self.envio.refresh_from_db()
        self.assertEqual(self.envio.ack, Envio.Ack.SERVIDOR)

    def test_ack_de_mensaje_del_cliente_o_desconocido_se_ignora(self):
        self.assertEqual(self._ack(3, from_me=False), {"acks": 0})
        self.assertEqual(self._ack(2, id_mensaje="true_x@c.us_OTRO123456789"), {"acks": 0})
        self.envio.refresh_from_db()
        self.assertIsNone(self.envio.ack)

    def test_el_ack_no_crea_eventos_en_la_bandeja(self):
        self._ack(2)
        self.assertFalse(EventoWhatsApp.objects.exists())


@override_settings(WHATSAPP_WAHA=CONF_ACTIVA)
class EstadoSesionTests(SimpleTestCase):
    def _estado(self, status):
        cuerpo, firma = _evento_waha("session.status", {"name": "default", "status": status})
        with mock.patch("apps.notificaciones.monitoreo.alertar_admins") as alertar:
            resumen = services.procesar_webhook(cuerpo=cuerpo, cabecera_firma=firma)
        return resumen, alertar

    def test_pide_qr_avisa_a_los_admins_de_una_vez(self):
        resumen, alertar = self._estado("SCAN_QR_CODE")
        self.assertEqual(resumen, {"sesion": "SCAN_QR_CODE"})
        alertar.assert_called_once()
        self.assertIn("WhatsApp se desconectó", alertar.call_args.args[0])

    def test_falla_pasajera_no_avisa_desde_el_webhook(self):
        # 28 nov, 4:30 am: el reinicio programado da «FAILED» unos segundos.
        for status in ("FAILED", "STOPPED"):
            resumen, alertar = self._estado(status)
            self.assertEqual(resumen, {"sesion": status})
            alertar.assert_not_called()

    def _vigilar(self, estados, minutos):
        memoria, avisos, inicio = {}, [], timezone.now()
        with mock.patch("apps.notificaciones.monitoreo.alertar_admins") as alertar:
            for estado, minuto in zip(estados, minutos):
                with mock.patch.object(waha_api, "estado_sesion", return_value=estado):
                    avisos.append(services.vigilar_sesion_waha(memoria, ahora=inicio + timedelta(minutes=minuto)))
        return avisos, alertar

    def test_el_worker_avisa_si_sigue_caida(self):
        avisos, alertar = self._vigilar(["FAILED", "FAILED", "FAILED", "FAILED"], [0, 1, 3, 4])
        self.assertEqual(avisos, [False, False, True, False])
        alertar.assert_called_once()

    def test_el_worker_no_avisa_si_se_recupera(self):
        avisos, alertar = self._vigilar(["FAILED", "WORKING", "FAILED", "FAILED"], [0, 1, 2, 4])
        self.assertEqual(avisos, [False, False, False, False])
        alertar.assert_not_called()

    def test_sesion_sana_no_avisa(self):
        for status in ("WORKING", "STARTING"):
            _, alertar = self._estado(status)
            alertar.assert_not_called()


class EnviosSinConfirmarTests(TestCase):
    def _envio(self, *, minutos, ack=None):
        return Envio.objects.create(
            numero="573001112233", texto="Hola", estado=Envio.Estado.ENVIADO,
            enviado_en=timezone.now() - timedelta(minutes=minutos), ack=ack,
        )

    def test_sin_ninguna_confirmacion_no_hay_alarma(self):
        """Si .env.waha no tiene message.ack, nunca llega ninguno: no se alerta."""
        from apps.notificaciones import monitoreo

        self._envio(minutos=20)
        self.assertIsNone(monitoreo.envios_sin_confirmar())
        with mock.patch.object(monitoreo, "alertar_admins") as alertar:
            self.assertFalse(monitoreo.alertar_si_envios_sin_confirmar())
        alertar.assert_not_called()

    def test_cuenta_los_viejos_sin_confirmar_y_alerta(self):
        from apps.notificaciones import monitoreo

        self._envio(minutos=40)                           # antes de activar los acks: no cuenta
        self._envio(minutos=30, ack=Envio.Ack.ENTREGADO)  # este sí llegó
        self._envio(minutos=20)                           # sin chulito
        self._envio(minutos=10, ack=Envio.Ack.PENDIENTE)  # 🕓
        self._envio(minutos=2)                            # aún es pronto
        self._envio(minutos=300)                          # fuera de la ventana
        self.assertEqual(monitoreo.envios_sin_confirmar(), 2)
        with mock.patch.object(monitoreo, "alertar_admins", return_value=True) as alertar:
            self.assertTrue(monitoreo.alertar_si_envios_sin_confirmar())
        self.assertIn("no confirma 2 mensaje(s)", alertar.call_args.args[0])

    def test_todo_confirmado_no_alerta(self):
        from apps.notificaciones import monitoreo

        self._envio(minutos=20, ack=Envio.Ack.SERVIDOR)
        self.assertEqual(monitoreo.envios_sin_confirmar(), 0)


class ChulitosEnElPanelTests(SimpleTestCase):
    def test_muestra_el_chulito_segun_la_confirmacion(self):
        from django.template.loader import render_to_string

        def msg(pk, ack, tipo="automatico"):
            return SimpleNamespace(pk=pk, mensaje=f"m{pk}", tipo=tipo, ack=ack,
                                   fecha=datetime(2026, 11, 19, 9, pk))

        html = render_to_string("whatsapp/_panel_conversacion.html", {
            "numero": "573001112233",
            "mensajes": [msg(1, None, "entrante"), msg(2, 0), msg(3, 2), msg(4, 3), msg(5, -1)],
        })
        self.assertIn("🕓", html)
        self.assertIn('title="Entregado">✓✓', html)
        self.assertIn("chat__ack--leido", html)
        self.assertIn("chat__ack--error", html)
        self.assertEqual(html.count("chat__ack\""), 2)  # 🕓 y ✓✓ entregado


# --------------------------------------------------------------------------- #
#  Casos reales del 28 al 30 de nov (revisión de conversaciones en producción)
# --------------------------------------------------------------------------- #
class Casos28a30NovIntencionesTests(SimpleTestCase):
    """Frases reales que el bot no entendió entre el 28 y el 30 de noviembre."""

    def test_gracias_mal_escrito_es_agradecimiento(self):
        # «Graciasssss» y «Gracis» terminaron dos veces en «En seguida te atiende una persona».
        for texto in ("Graciasssss", "Gracis", "grax", "Muchas grasias veci", "graciaaas"):
            self.assertEqual(intenciones.detectar_intencion(texto), intenciones.AGRADECIMIENTO, texto)
            self.assertTrue(intenciones.solo_cortesia(texto), texto)
        self.assertNotEqual(intenciones.detectar_intencion("el pollo sin grasa"), intenciones.AGRADECIMIENTO)

    def test_te_cancelo_es_pagar(self):
        # «El menú 1 por favor con sopa de pasta / Te cancelo de una vez?» (30 nov).
        for texto in ("Te cancelo de una vez?", "le cancelo con uno de 50", "Cancelo con uno de 5 mil",
                      "cancelo por nequi", "a qué número te cancelo"):
            self.assertTrue(intenciones.cancelar_es_pagar(texto), texto)
            self.assertFalse(intenciones.pide_cancelar_pedido(texto), texto)
        for texto in ("cancelen mi pedido", "quiero cancelar el pedido", "cancélalo"):
            self.assertTrue(intenciones.pide_cancelar_pedido(texto), texto)

    def test_solo_son_tres_corrige_la_cantidad(self):
        # Borró la arepa, el chocolate, el sándwich y el tinto (29 nov).
        self.assertFalse(intenciones.pide_solo_esto("Solo son 3 jugos de naranja"))
        self.assertFalse(intenciones.pide_solo_esto("son solo 2 arepas"))
        self.assertTrue(intenciones.pide_solo_esto("solo el desayuno completo"))

    def test_pide_sin_decir_que(self):
        casos = {
            "Buenos Dias\nPara un desayuno porfavor": "desayuno",
            "Hola buenas noches\nPara un domicilio por favor": "domicilio",
            "Hola buen dia\nPara un almuerzo": "almuerzo",
            "me regalas un desayuno": "desayuno",
            "un desayuno completo": "",
            "dos almuerzos": "",
            "mi domicilio": "",
            "¿Tienes desayunos veci?": "",
            "Hay va el domicilio": "",
        }
        for texto, esperado in casos.items():
            self.assertEqual(intenciones.pide_sin_decir_que(texto), esperado, texto)

    def test_hay_va_el_domicilio_pregunta_por_su_pedido(self):
        self.assertTrue(intenciones.consulta_por_entrega("Hay va el domicilio"))

    def test_cantidad_sin_producto(self):
        self.assertEqual(intenciones.cantidad_sin_producto("Me regalas 3 apto 1401\nPago por nequi"), 3)
        self.assertEqual(intenciones.cantidad_sin_producto("dame dos"), 2)
        self.assertIsNone(intenciones.cantidad_sin_producto("me regalas 20 mil de vueltas"))
        self.assertIsNone(intenciones.cantidad_sin_producto("pago con 20"))

    def test_avisa_del_comprobante(self):
        self.assertEqual(intenciones.avisa_comprobante("Ya lo envio"), "por_enviar")
        self.assertEqual(intenciones.avisa_comprobante("Ya te lo había enviado"), "ya_enviado")
        self.assertEqual(intenciones.avisa_comprobante("ya te mando el comprobante"), "por_enviar")
        self.assertEqual(intenciones.avisa_comprobante("ya te mando 2 almuerzos"), "")

    def test_solo_emojis(self):
        self.assertTrue(intenciones.solo_emojis("😔"))
        self.assertTrue(intenciones.solo_emojis("😢🙏"))
        self.assertFalse(intenciones.solo_emojis("ok 😔"))
        self.assertEqual(intenciones.detectar_intencion("👍"), intenciones.AGRADECIMIENTO)

    def test_pregunta_que_trae(self):
        for texto in ("La bandeja paisa trae sopa", "Menu 1 trae sopa?", "La carne a la plancha con que viene",
                      "La sopa es con criolla?"):
            self.assertTrue(intenciones.pregunta_que_trae(texto), texto)
        self.assertFalse(intenciones.pregunta_que_trae("Menú 1 con sopa"))

    def test_pago_de_algo_no_es_pedido(self):
        self.assertTrue(intenciones.describe_un_pago("Gracias\nPago de 02 empanadas"))
        self.assertFalse(intenciones.describe_un_pago("me regalas 2 empanadas, pago por nequi"))

    def test_whisper_no_agrega_arroz(self):
        pista = "Pedido a domicilio: almuerzo, menú, sopa, fruta, ensalada, arroz, huevo, Nequi. Hoy: Menú 1."
        casos = {
            "arroz. Hola, para el conjunto los pinos": "Hola, para el conjunto los pinos",
            "arroz, por favor, para la torre 4": "Por favor, para la torre 4",
            "arroz. Realice pago de 15 mil pesos": "Realice pago de 15 mil pesos",
            "Nequi, ya te pagué": "Nequi, ya te pagué",
            "Fruta, por favor": "Fruta, por favor",
            "Arroz con huevo por favor": "Arroz con huevo por favor",
            "Hola, buenos días": "Hola, buenos días",
        }
        for texto, esperado in casos.items():
            self.assertEqual(transcripcion.sin_eco_de_pista(texto, pista), esperado, texto)


class Casos28a30NovTests(TestCase):
    CATALOGO = CaldoConHuevoTests.CATALOGO + [
        {"nombre": "Jugo de naranja", "precio": Decimal("3000"), "producto_id": 70, "franja_id": 2},
    ]

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001119944")

    def test_opciones_de_la_ia_entre_comillas(self):
        # «Para un desayuno porfavor» (30 nov): las 4 opciones venían con « » y se perdían.
        datos = {"dudas": [{"dijo": "desayuno", "cantidad": 1, "observaciones": "",
                            "opciones": ["«Arepa con huevo»", "«Desayuno completo»", "«Huevos al gusto»"]}]}
        _, en_duda = services._separar_dudas(datos, self.CATALOGO, "Para un desayuno porfavor")
        self.assertEqual([o["nombre"] for o in en_duda[0]["aclarar_opciones"]],
                         ["Arepa con huevo", "Desayuno completo", "Huevos al gusto"])

    def test_los_no_entendi_de_ayer_no_cuentan(self):
        Conversacion.objects.filter(pk=self.conv.pk).update(
            contador_baja_confianza=1, ultimo_mensaje_en=timezone.now() - timedelta(hours=16))
        evento = EventoWhatsApp.objects.create(
            wamid="wamid.desayuno", numero=self.conv.numero, tipo_mensaje=EventoWhatsApp.TipoMensaje.TEXT,
            texto="Para un desayuno porfavor")
        with mock.patch.object(services, "_responder_automatico", return_value="respuesta"), \
             mock.patch.object(services, "emparejar_cliente", return_value=None), \
             mock.patch.object(services, "bot_encendido", return_value=True), \
             mock.patch.object(services, "_avisar_privacidad_si_falta"):
            services.procesar_evento(evento=evento)
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.contador_baja_confianza, 0)

    def test_para_un_desayuno_manda_el_menu_sin_ia(self):
        franja = SimpleNamespace(nombre="Desayunos")
        with mock.patch.object(services, "franja_por_nombre", return_value=franja) as por_nombre, \
             mock.patch.object(services, "_responder_por_franja", return_value="respuesta") as responder, \
             mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(ia, "interpretar_mensaje") as interpretar:
            accion = services._responder_automatico(conversacion=self.conv, texto="Buenos Dias\nPara un desayuno porfavor")
        self.assertEqual(accion, "respuesta")
        por_nombre.assert_called_once_with("desayuno")
        responder.assert_called_once_with(conversacion=self.conv, franja=franja)
        interpretar.assert_not_called()

    def test_para_un_domicilio_manda_el_menu_vigente(self):
        with mock.patch.object(services, "_responder_menu") as menu, \
             mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(ia, "interpretar_mensaje") as interpretar:
            services._responder_automatico(conversacion=self.conv, texto="Hola buenas noches\nPara un domicilio por favor")
        menu.assert_called_once()
        interpretar.assert_not_called()

    def test_jugo_adicional_del_desayuno(self):
        # «Dos desayunos completos con jugo y pan / Y adicional dos jugos» (30 nov).
        texto = "Me vendes por favor dos desayunos completos con jugo y pan\nY adicional dos jugos por favor"
        datos = services._otro_horario_que_si_hay(
            {"intencion": "pedido", "items": [], "fuera_de_horario": ["jugo adicional"]}, self.CATALOGO, texto)
        self.assertEqual(datos["fuera_de_horario"], [])
        self.assertEqual([(i["nombre_catalogo"], i["cantidad"]) for i in datos["items"]], [("Jugo de naranja", 2)])
        # Lo que distingue al de otra hora («de pollo») no se cambia por el de ahora.
        datos = services._otro_horario_que_si_hay(
            {"intencion": "pedido", "items": [], "fuera_de_horario": ["Caldo de pollo"]},
            self.CATALOGO, "un caldo de pollo")
        self.assertEqual(datos["fuera_de_horario"], ["Caldo de pollo"])

    def _borrador_vencido(self, ultimo_texto):
        BorradorPedido.objects.create(
            conversacion=self.conv, estado=BorradorPedido.Estado.CANCELADO,
            items=[{"nombre": "Arepa con queso", "producto_id": 70, "cantidad": 1, "precio_unitario": 2500}],
        )
        Envio.objects.create(numero=self.conv.numero, texto=ultimo_texto)

    def _decir_si(self):
        with mock.patch.object(services, "catalogo_vigente", return_value=self.CATALOGO), \
             mock.patch.object(services, "_procesar_confirmacion", return_value="respuesta") as confirmar, \
             mock.patch.object(ia, "ia_habilitada", return_value=False):
            services._responder_automatico(conversacion=self.conv, texto="Si")
        return confirmar

    def test_si_tras_el_resumen_vencido_retoma_el_pedido(self):
        # «Si» 38 minutos después del resumen (30 nov) recibió «no te entendí».
        self._borrador_vencido("🧾 *Tu pedido:*\n• 1x Arepa con queso — $2.500\n\n¿Confirmas? Responde *sí* o *no*.")
        self._decir_si().assert_called_once()
        borrador = BorradorPedido.objects.get(conversacion=self.conv)
        self.assertEqual(borrador.estado, BorradorPedido.Estado.ESPERANDO_CONFIRMACION)

    def test_si_tras_cancelar_no_revive_nada(self):
        self._borrador_vencido("Listo, cancelé tu pedido. 🙌")
        self._decir_si().assert_not_called()
        self.assertEqual(BorradorPedido.objects.get(conversacion=self.conv).estado, BorradorPedido.Estado.CANCELADO)

    def test_pago_en_efectivo_detiene_el_recordatorio(self):
        pedido = SimpleNamespace(pk=901, cliente_id=None)
        desde = timezone.now() - timedelta(minutes=5)
        self.assertFalse(services._dijo_que_pago_en_efectivo(pedido, desde=desde))
        PagoReportado.objects.create(conversacion=self.conv, pedido_id=901, metodo_texto="efectivo",
                                     mensaje_cliente="Pagué en efectivo")
        self.assertTrue(services._dijo_que_pago_en_efectivo(pedido, desde=desde))

    def _que_trae(self, texto):
        catalogo = [
            {"nombre": "Menú 1", "precio": Decimal("15000"), "producto_id": 21},
            {"nombre": "Menú 2", "precio": Decimal("14000"), "producto_id": 22},
        ]
        textos = {21: "Bandeja paisa\n(Chicharrón, carne molida, chorizo y huevo)", 22: "Ajiaco completo"}
        with mock.patch.object(services, "catalogo_vigente", return_value=catalogo), \
             mock.patch.object(services, "textos_de_menus_de_hoy", return_value=textos), \
             mock.patch.object(services, "traspasar_a_humano") as traspasar, \
             mock.patch.object(services, "encolar_envio") as enc:
            accion = services._responder_que_trae(conversacion=self.conv, texto=texto)
        return accion, " ".join(c.kwargs["texto"] for c in enc.call_args_list), traspasar

    def test_la_bandeja_paisa_trae_sopa(self):
        accion, enviado, _ = self._que_trae("La bandeja paisa trae sopa")
        self.assertEqual(accion, "respuesta")
        self.assertIn("*Menú 1* trae hoy:\nBandeja paisa", enviado)
        _, enviado, _ = self._que_trae("Menu 1 trae sopa?")
        self.assertIn("*Menú 1* trae hoy", enviado)

    def test_lo_que_no_sabe_va_directo_a_una_persona(self):
        accion, enviado, traspasar = self._que_trae("La sopa es con criolla?")
        self.assertEqual((accion, enviado), ("traspaso", ""))
        traspasar.assert_called_once()


class SoloBandejaTests(SeAcaboHoyBase):
    """30 nov: «dos bandejas una de frijol y una de pollo» → Menú 1 + Menú 2; «Solo
    bandeja porfa» dejó UNA bandeja sin saber cuál y el bot repitió «¿Cuál quieres?»."""

    def _armar(self):
        datos = {"intencion": "pedido", "dudas": [], "fuera_de_horario": [], "no_disponibles": [],
                 "cambios_no_permitidos": [], "quitar_items": [], "apartamento": "", "entrega_tipo": "",
                 "entrega_hora": "", "pago_metodo": "", "pago_valor": -1, "pago_referencia": "", "_meta": {},
                 "items": [{"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones": ""},
                           {"nombre_catalogo": "Menú 2", "cantidad": 1, "observaciones": ""}]}
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(ia, "interpretar_mensaje", return_value=datos), \
             mock.patch.object(services, "pedido_del_dia", return_value=None), \
             mock.patch.object(services, "encolar_envio"):
            services._responder_automatico(
                conversacion=self.conv, texto="me regala dos bandejas una de frijol y una de pollo")
        return services.obtener_borrador_abierto(self.conv)

    def test_solo_bandeja_pasa_cada_menu_a_su_bandeja(self):
        borrador = self._armar()
        self.assertEqual(sorted(it["nombre"] for it in borrador.items), ["Menú 1", "Menú 2"])
        with mock.patch.object(services, "encolar_envio"):
            accion = services._menus_a_bandeja(conversacion=self.conv, borrador=borrador, texto="Solo bandeja porfa")
        self.assertTrue(accion)
        borrador = services.obtener_borrador_abierto(self.conv)
        self.assertEqual(sorted((it["nombre"], it["cantidad"]) for it in borrador.items),
                         [("Bandeja menu 1", 1), ("Bandeja menu 2", 1)])
        self.assertEqual(borrador.total, Decimal("24000"))

    def test_una_bandeja_1_u_una_bandeja_2(self):
        opciones = [{"nombre": "Bandeja menú 1"}, {"nombre": "Bandeja menú 2"}]
        for texto in ("Una bandeja 1 u una bandeja 2", "la 1 y la 2", "las dos", "ambas"):
            self.assertEqual(intenciones.opciones_por_numero(texto, opciones),
                             ["Bandeja menú 1", "Bandeja menú 2"], texto)
        self.assertEqual(intenciones.opciones_por_numero("la 1", opciones), [])
        self.assertEqual(intenciones.opciones_por_numero("la 3 y la 1", opciones), [])

    def test_frases_de_solo_bandeja(self):
        for texto in ("Solo bandeja porfa", "en bandeja", "mejor las dos en bandeja", "solo bandejas sin sopa"):
            self.assertTrue(intenciones.pide_en_bandeja(texto), texto)
        for texto in ("una bandeja paisa", "bandeja 1", "2 bandejas"):
            self.assertFalse(intenciones.pide_en_bandeja(texto), texto)


class AcompanantesSinCambioTests(SimpleTestCase):
    """1 dic: «gaseosa en vez de jugo» quedó como nota y no se cobró; «dos almuerzos» quedó
    en 2× Menú 1 sin que la clienta escogiera."""

    CATALOGO = [
        {"nombre": "Menú 1", "precio": Decimal("14000"), "producto_id": 21},
        {"nombre": "Menú 2", "precio": Decimal("14000"), "producto_id": 22},
        {"nombre": "Carne a la plancha", "precio": Decimal("24000"), "producto_id": 20, "especial": True},
        {"nombre": "Coca-Cola personal 400 ml", "precio": Decimal("3500"), "producto_id": 30},
        {"nombre": "Gaseosa 1.5 L", "precio": Decimal("7000"), "producto_id": 31, "descripcion": "Coca-Cola"},
    ]

    def _acomp(self, *items):
        datos = {"intencion": "pedido", "items": [
            {"nombre_catalogo": n, "cantidad": c, "observaciones": o} for n, c, o in items]}
        datos, aviso = services._acompanantes_sin_cambio(datos, self.CATALOGO)
        return [(i["nombre_catalogo"], i["cantidad"], i["observaciones"]) for i in datos["items"]], aviso

    def test_gaseosa_en_vez_de_jugo_va_aparte_y_pregunta_cual(self):
        datos = {"intencion": "pedido", "items": [{"nombre_catalogo": "Menú 1", "cantidad": 1, "observaciones":
                 "fruta en vez de sopa, carne de cerdo bien asada, garbanzos, plátano, arroz sin ensalada, "
                 "gaseosa en vez de jugo"}]}
        datos, aviso = services._acompanantes_sin_cambio(datos, self.CATALOGO)
        self.assertEqual([(i["nombre_catalogo"], i["observaciones"]) for i in datos["items"]], [
            ("Menú 1", "fruta en vez de sopa, carne de cerdo bien asada, garbanzos, plátano, arroz sin ensalada")])
        self.assertEqual((datos["dudas"][0]["cantidad"], datos["dudas"][0]["opciones"]),
                         (1, ["Coca-Cola personal 400 ml", "Gaseosa 1.5 L"]))
        self.assertIn("no tienen cambio", aviso)
        self.assertIn("La gaseosa va aparte", aviso)

    def test_gaseosa_a_secas_pregunta_cual(self):
        datos = {"intencion": "pedido", "dudas": [], "items": [
            {"nombre_catalogo": "Menú 2", "cantidad": 1, "observaciones": ""},
            {"nombre_catalogo": "Gaseosa 1.5 L", "cantidad": 1, "observaciones": ""}]}
        nuevos = services._gaseosa_sin_decir_cual(datos, self.CATALOGO, "un menú 2 y una gaseosa")
        self.assertEqual([i["nombre_catalogo"] for i in nuevos["items"]], ["Menú 2"])
        self.assertEqual(nuevos["dudas"][0]["opciones"], ["Coca-Cola personal 400 ml", "Gaseosa 1.5 L"])
        for texto in ("una gaseosa de 1.5", "una gaseosa grande", "una coca cola"):
            self.assertEqual(services._gaseosa_sin_decir_cual(datos, self.CATALOGO, texto), datos, texto)

    def test_dos_almuerzos_con_coca_cola_llevan_dos(self):
        items, _ = self._acomp(("Menú 1", 2, "con sopa, sin ensalada, Coca-Cola en vez de jugo"))
        self.assertEqual(items, [("Menú 1", 2, "con sopa, sin ensalada"), ("Coca-Cola personal 400 ml", 2, "")])

    def test_ensalada_no_se_cambia_pero_sin_ensalada_y_arroz_por_ensalada_si(self):
        items, aviso = self._acomp(("Menú 1", 1, "papa en vez de ensalada"))
        self.assertEqual((items, bool(aviso)), ([("Menú 1", 1, "")], True))
        for nota in ("sin ensalada", "ensalada en vez de arroz", "con fruta"):
            items, aviso = self._acomp(("Menú 1", 1, nota))
            self.assertEqual((items, aviso), ([("Menú 1", 1, nota)], ""), nota)

    def test_dos_almuerzos_sin_decir_cual_pregunta(self):
        datos = {"intencion": "pedido", "dudas": [],
                 "items": [{"nombre_catalogo": "Menú 1", "cantidad": 2, "observaciones": ""}]}
        datos = services._almuerzos_sin_escoger(datos, self.CATALOGO, "Buenas Tardes, por favor me ayudas con dos almuerzos")
        self.assertEqual(datos["items"], [])
        self.assertEqual((datos["dudas"][0]["cantidad"], datos["dudas"][0]["opciones"]), (2, ["Menú 1", "Menú 2"]))
        # Si dice el número, es ese.
        datos = {"intencion": "pedido", "dudas": [],
                 "items": [{"nombre_catalogo": "Menú 1", "cantidad": 2, "observaciones": ""}]}
        self.assertEqual(services._almuerzos_sin_escoger(datos, self.CATALOGO, "dos almuerzos del menú 1"), datos)


class PedidoConComprobanteTests(TestCase):
    """1 dic: comprobante de Nequi por $17.000 con «Menú 1 y 2 helados» escrito debajo. El
    texto de la imagen no se leía y la clienta tuvo que volver a pedir."""

    LECTURA = {"intencion": "reporte_pago", "pago_valor": 17000, "pago_metodo": "nequi",
               "pago_referencia": "M00000000", "items": [], "dudas": []}

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001119900", cliente_id=999)
        parche = mock.patch.object(services, "metodos_pago_bot", return_value=METODOS)
        parche.start()
        self.addCleanup(parche.stop)

    def _evento(self, leyenda="Menú 1 y 2 helados", lectura=None):
        return EventoWhatsApp.objects.create(
            wamid=f"wamid.comprobante.{EventoWhatsApp.objects.count()}", numero=self.conv.numero,
            tipo_mensaje=EventoWhatsApp.TipoMensaje.IMAGE,
            texto=leyenda, payload={services.CLAVE_COMPROBANTE_IA: lectura or self.LECTURA})

    def test_el_texto_de_la_imagen_es_el_pedido(self):
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(services, "notificar_pago_reportado"), \
             mock.patch.object(services, "_responder_automatico", return_value="respuesta") as responder:
            accion = services._pedido_con_comprobante(conversacion=self.conv, evento=self._evento())
        self.assertEqual(accion, "respuesta")
        self.assertEqual(responder.call_args.kwargs["texto"], "Menú 1 y 2 helados\nPago por nequi")
        pago = PagoReportado.objects.get(conversacion=self.conv)
        self.assertEqual((pago.valor, pago.pedido_id), (Decimal("17000"), None))

    def test_sin_pedido_en_el_texto_sigue_como_imagen(self):
        with mock.patch.object(ia, "ia_habilitada", return_value=True):
            for leyenda in ("", "Gracias", "Pago de 02 empanadas"):
                self.assertEqual(services._pedido_con_comprobante(
                    conversacion=self.conv, evento=self._evento(leyenda)), "", leyenda)
        self.assertFalse(PagoReportado.objects.exists())

    def _borrador(self, total_menu=14000):
        return BorradorPedido.objects.create(
            conversacion=self.conv, cliente_id=999, metodo_pago_id=2,
            items=[{"nombre": "Menú 1", "producto_id": 21, "cantidad": 1, "precio_unitario": total_menu},
                   {"nombre": "oreo", "producto_id": 40, "cantidad": 2, "precio_unitario": 1500}])

    def _pago(self, valor):
        return PagoReportado.objects.create(conversacion=self.conv, valor=Decimal(valor),
                                            mensaje_cliente=services.TEXTO_COMPROBANTE_IMAGEN)

    def test_pago_que_cubre_el_total(self):
        borrador = self._borrador()
        self.assertIsNone(services._pago_que_cubre(borrador))
        self._pago(15000)
        self.assertIsNone(services._pago_que_cubre(borrador))  # no alcanza: se pide el «sí»
        pago = self._pago(17000)
        self.assertEqual(services._pago_que_cubre(borrador), pago)
        borrador.metodo_pago_id = 1  # efectivo: no hay comprobante que valga
        self.assertIsNone(services._pago_que_cubre(borrador))

    def test_queda_confirmado_sin_pedir_el_si(self):
        borrador = self._borrador()
        pago = self._pago(17000)
        pedido = SimpleNamespace(pk=901, total=Decimal("17000"), observaciones="")
        with mock.patch.object(services, "confirmar_borrador", return_value=pedido), \
             mock.patch.object(services, "encolar_envio") as enc:
            accion = services._confirmar_pedido_pagado(conversacion=self.conv, borrador=borrador, pago=pago)
        self.assertEqual(accion, "respuesta")
        pago.refresh_from_db()
        self.assertEqual(pago.pedido_id, 901)
        texto = enc.call_args.kwargs["texto"]
        self.assertTrue(texto.startswith("✅ ¡Listo! Recibí tu pedido y tu pago. Ya quedó confirmado:"))
        self.assertIn("*Total: $17.000*", texto)
        self.assertIn("Si algo no está bien, escríbeme y lo corregimos.", texto)
        self.assertNotIn("¿Confirmas?", texto)


class AperturaParaUnAlmuerzoTests(TestCase):
    """«Para un almuerzo» abre el chat: no es un plato (28 nov: quedó Menú 1 y, con «Un
    menú 2», dos almuerzos)."""

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001119911")

    def test_con_el_apartamento_tambien_es_apertura(self):
        for texto in ("Jola\nPara un almuerzo para el 727", "para un almuerzo, torre 2 apto 304"):
            self.assertEqual(intenciones.pide_sin_decir_que(texto), "almuerzo", texto)
        self.assertEqual(intenciones.pide_sin_decir_que("para 2 almuerzos"), "")

    def test_la_apertura_con_el_pedido_no_suma_un_plato(self):
        self.assertEqual(intenciones.sin_frase_de_apertura("Buenas tardes\nPara un almuerzo\nMenú 2 con fruta"),
                         "Buenas tardes\nMenú 2 con fruta")
        self.assertEqual(intenciones.sin_frase_de_apertura("Hola\nPara un almuerzo"), "Hola\nPara un almuerzo")
        self.assertEqual(intenciones.sin_frase_de_apertura("2 almuerzos\nmenú 1"), "2 almuerzos\nmenú 1")
        # P-65: «1 almuerzo» y abajo cuál sigue siendo un solo plato.
        self.assertEqual(intenciones.sin_frase_de_apertura("Por favor 1 almuerzo\n1 especial carne a la plancha"),
                         "1 especial carne a la plancha")

    def test_la_ia_no_recibe_la_frase_de_apertura(self):
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(services, "_responder_con_ia", return_value="respuesta") as con_ia:
            services._responder_automatico(conversacion=self.conv, texto="Hola buen dia\nPara un almuerzo\nUn menú 2")
        self.assertEqual(con_ia.call_args.kwargs["texto"], "Hola buen dia\nUn menú 2")

    def _escribio(self, *textos):
        """Lo último que escribió el cliente, del más nuevo al más viejo."""
        parche = mock.patch.object(services.MensajeWhatsApp, "objects")
        objetos = parche.start()
        self.addCleanup(parche.stop)
        objetos.filter.return_value.order_by.return_value.values_list.return_value = list(reversed(textos))

    def test_y_otro_despues_de_la_apertura_son_dos(self):
        self._escribio("Buenas tardes", "Para un almuerzo", "y otro")
        with mock.patch.object(ia, "ia_habilitada", return_value=True), \
             mock.patch.object(services, "_responder_con_ia", return_value="respuesta") as con_ia:
            services._responder_automatico(conversacion=self.conv, texto="y otro")
        self.assertEqual(con_ia.call_args.kwargs["texto"], "dos almuerzos")

    def test_y_otro_sin_apertura_sigue_igual(self):
        self._escribio("me regalas un caldo", "y otro")
        self.assertEqual(services._apertura_reciente(self.conv, "y otro"), "")
        self.assertTrue(intenciones.pide_otro_sin_decir_cual("y otro"))
        self.assertFalse(intenciones.pide_otro_sin_decir_cual("y otro con fruta"))


class Casos30NovSegundaParteTests(TestCase):
    """Lo que pidió la usuaria tras revisar los casos del 28 al 30 nov."""

    def setUp(self):
        self.conv = Conversacion.objects.create(numero="573001119922")

    def test_te_cancelo_de_una_vez_pide_los_datos_de_pago(self):
        self.assertTrue(intenciones.quiere_pagar_ya("Te cancelo de una vez?"))
        self.assertTrue(intenciones.pide_datos_pago("Te cancelo de una vez?"))
        for texto in ("el viernes te cancelo todo", "te cancelo en efectivo", "le cancelo con 50 mil"):
            self.assertFalse(intenciones.quiere_pagar_ya(texto), texto)

    def test_arroz_por_ensalada(self):
        for texto in ("Y se podría cambiar el arroz por ensalada?? 🥺", "sin arroz y más ensalada",
                      "ensalada en vez del arroz"):
            self.assertTrue(intenciones.pide_arroz_por_ensalada(texto), texto)
        self.assertFalse(intenciones.pide_arroz_por_ensalada("arroz con huevo"))
        with mock.patch.object(services, "encolar_envio") as enc, \
             mock.patch.object(ia, "ia_habilitada", return_value=True):
            services._responder_automatico(conversacion=self.conv, texto="Y se podría cambiar el arroz por ensalada??")
        self.assertIn("vale lo mismo", enc.call_args.kwargs["texto"])

    def test_con_que_viene_el_especial(self):
        almuerzos = Franja.objects.create(
            nombre="Almuerzos", clave="almuerzos-30nov", hora_inicio=time(11, 0), hora_fin=time(16, 0),
            especiales_nota="Acompañados de papa a la francesa, arroz y jugo 🥤 (los especiales no llevan sopa).",
        )
        catalogo = [{"nombre": "Carne a la plancha", "precio": Decimal("24000"), "producto_id": 20,
                     "especial": True, "franja_id": almuerzos.pk}]
        with mock.patch.object(services, "catalogo_vigente", return_value=catalogo), \
             mock.patch.object(services, "textos_de_menus_de_hoy", return_value={}), \
             mock.patch.object(services, "encolar_envio") as enc:
            accion = services._responder_que_trae(conversacion=self.conv, texto="La carne a la plancha con que viene")
        self.assertEqual(accion, "respuesta")
        self.assertIn("*Carne a la plancha* trae hoy:\nAcompañados de papa a la francesa", enc.call_args.kwargs["texto"])

    def test_empanadas_con_gaseosa_siguen_con_el_minimo(self):
        from apps.pagos.negocios import CLAVE_FRANJA_RAPIDAS

        rapidas, _ = Franja.objects.get_or_create(
            clave=CLAVE_FRANJA_RAPIDAS,
            defaults={"nombre": "Comidas rápidas", "hora_inicio": time(18, 0), "hora_fin": time(22, 0)},
        )

        def borrador(*nombres):
            return SimpleNamespace(items=[{"nombre": n, "cantidad": c, "franja_id": rapidas.pk} for n, c in nombres])

        # 29 nov: «dos empanadas de carne y una coca cola personal» pasó sin el mínimo.
        self.assertEqual(services._empanadas_solas_sin_minimo(
            borrador(("Empanada", 2), ("Coca-Cola personal 400 ml", 1))), 2)
        self.assertEqual(services._empanadas_solas_sin_minimo(borrador(("Empanada", 2), ("Gaseosa 1.5 L", 1))), 2)
        self.assertEqual(services._empanadas_solas_sin_minimo(
            borrador(("Empanada", 2), ("Perro caliente clásico", 1))), 0)
        self.assertEqual(services._empanadas_solas_sin_minimo(borrador(("Empanada", 4))), 0)

    def test_combos(self):
        self.assertTrue(intenciones.pregunta_por_combos("Tienes combos ?"))
        self.assertTrue(intenciones.pregunta_por_combos("qué combos hay veci"))
        self.assertFalse(intenciones.pregunta_por_combos("me regalas un combo de hamburguesa"))
        catalogo = [
            {"nombre": "Hamburguesa en combo", "descripcion": "Hamburguesa clásica con papas a la francesa y gaseosa",
             "precio": Decimal("22000"), "producto_id": 26},
            {"nombre": "Combo de quesadilla", "precio": Decimal("20000"), "producto_id": 76},
            {"nombre": "Empanada", "precio": Decimal("3000"), "producto_id": 30},
        ]
        with mock.patch.object(services, "catalogo_vigente", return_value=catalogo), \
             mock.patch.object(services, "encolar_envio") as enc:
            services._responder_automatico(conversacion=self.conv, texto="Tienes combos ?")
        enviado = enc.call_args.kwargs["texto"]
        self.assertIn("• *Hamburguesa en combo* (Hamburguesa clásica con papas a la francesa y gaseosa) — $22.000", enviado)
        self.assertIn("• *Combo de quesadilla* — $20.000", enviado)
        self.assertNotIn("Empanada", enviado)

    def test_helados_con_precio(self):
        helados = SimpleNamespace(nombre="helados", hora_fin=time(22, 0), hora_fin_alterna=None)
        with mock.patch.object(respuestas, "_fin_hoy", return_value=time(22, 0)):
            texto = respuestas.texto_tambien_tenemos(
                helados, [], productos=[("Coco", Decimal("1500")), ("Mora", Decimal("1500")), ("oreo", Decimal("1500"))])
        self.assertEqual(texto, "🍦 También tenemos *helados* hasta las 10 pm: Coco, Mora y oreo a $1.500 c/u.")

    def test_helados_una_vez_al_dia(self):
        Envio.objects.create(numero=self.conv.numero, texto="🍦 También tenemos *helados* hasta las 10 pm.")
        self.assertTrue(services._ya_se_aviso_hoy(self.conv.numero, "🍦 También tenemos *helados*"))
        self.assertFalse(services._ya_se_aviso_hoy("573000000000", "🍦 También tenemos *helados*"))

    def test_helado_del_almuerzo_cuenta_como_pedido_de_helados(self):
        helados = SimpleNamespace(pk=10, nombre="helados")
        datos = {"items": [{"nombre_catalogo": "Menú 1"}, {"nombre_catalogo": "Helado de coco"}]}
        self.assertTrue(services._pide_de_la_franja(datos, [], helados))

    def test_ya_cerro_hoy(self):
        franja = SimpleNamespace(nombre="Desayunos")
        momento = datetime(2026, 11, 28, 11, 58)
        texto = respuestas.texto_franja_imagen_cerrada(
            franja, momento=momento, proxima=datetime(2026, 11, 30, 8, 0), cerro_a=time(11, 0))
        self.assertEqual(texto, "🕒 *Desayunos*: por hoy ya cerramos (atendimos hasta las 11 am). "
                                "Volvemos el lunes desde las *8 am*. 🙌")

    def _mas_tarde(self, **datos):
        franja = SimpleNamespace(pk=2, nombre="Desayunos")
        hoy = date.today()
        otros = [{"nombre": "Caldo de costilla", "producto_id": 1, "franja": franja, "agotado": False}]
        base = {"intencion": "pedido", "items": [], "fuera_de_horario": ["Caldo de costilla"]}
        with mock.patch.object(services, "ajustes_por_fecha", return_value={}), \
             mock.patch.object(services, "proxima_apertura", return_value=datetime.combine(hoy, time(9, 0))), \
             mock.patch.object(services, "catalogo_vigente",
                               return_value=[{"nombre": "Caldo de costilla", "producto_id": 1, "precio": 7000}]):
            return services._pedido_para_mas_tarde(
                {**base, **datos}, otros, datetime.combine(hoy, time(8, 15)),
                "me vendes un caldo de costilla entonces a las 9 lo espero")

    def test_pedido_para_la_hora_de_apertura(self):
        # 28 nov, 8:15 am: «un caldo de costilla, a las 9 lo espero» (abre a las 9).
        datos, aviso, catalogo = self._mas_tarde(entrega_tipo="a_las", entrega_hora="09:00")
        self.assertEqual((aviso, datos["fuera_de_horario"]), ("", []))
        self.assertEqual(datos["items"], [{"nombre_catalogo": "Caldo de costilla", "cantidad": 1, "observaciones": ""}])
        self.assertEqual(len(catalogo), 1)

    def test_pedido_sin_hora_o_antes_de_abrir(self):
        for extra in ({}, {"entrega_tipo": "a_las", "entrega_hora": "08:30"}):
            datos, aviso, catalogo = self._mas_tarde(**extra)
            self.assertEqual((datos["items"], catalogo), ([], []))
            self.assertIn("empieza hoy a las *9 am*", aviso)
            self.assertIn("te lo dejo pedido desde ya para las 9 am o más tarde", aviso)
