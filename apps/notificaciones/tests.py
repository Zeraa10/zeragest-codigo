"""La tabla `notificacion` es managed=False y no existe en la base de pruebas,
así que aquí se simulan las consultas en vez de escribir filas."""
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase
from django.urls import reverse

from . import services
from .models import Notificacion
from .views import destino_notificacion


class NotificarImagenWhatsappTests(SimpleTestCase):
    def _notificar(self, *, ya_avisado):
        with mock.patch.object(services.Notificacion, "objects") as objetos, \
             mock.patch.object(services, "_notificar_roles", return_value=["n"]) as roles:
            objetos.filter.return_value.exists.return_value = ya_avisado
            resultado = services.notificar_imagen_whatsapp(numero="573001112233")
        return resultado, roles

    def test_avisa_al_personal_de_whatsapp(self):
        resultado, roles = self._notificar(ya_avisado=False)
        self.assertEqual(resultado, ["n"])
        kwargs = roles.call_args.kwargs
        self.assertEqual(kwargs["roles"], services.ROLES_TRASPASO_WHATSAPP)
        self.assertTrue(kwargs["mensaje"].startswith("WhatsApp 573001112233 "))
        self.assertIn("imagen", kwargs["mensaje"])

    def test_no_repite_mientras_haya_un_aviso_sin_leer(self):
        resultado, roles = self._notificar(ya_avisado=True)
        self.assertEqual(resultado, [])
        roles.assert_not_called()


class NotificarPagoReportadoTests(SimpleTestCase):
    def _mensaje(self, mensaje_cliente):
        pago = mock.Mock(valor=15000, metodo_texto="nequi", mensaje_cliente=mensaje_cliente)
        pago.conversacion.numero = "573001112233"
        with mock.patch.object(services, "_notificar_roles") as roles:
            services.notificar_pago_reportado(pago)
        return roles.call_args.kwargs["mensaje"]

    def test_comprobante_en_imagen_se_indica(self):
        mensaje = self._mensaje("[Comprobante enviado como imagen]")
        self.assertIn("Comprobante en imagen", mensaje)

    def test_pago_por_texto_no_dice_imagen(self):
        self.assertNotIn("imagen", self._mensaje("ya pagué por nequi"))


class DestinoNotificacionTests(SimpleTestCase):
    def test_con_pedido_lleva_al_pedido(self):
        notif = Notificacion(pedido_id=7, mensaje="Nuevo pedido #7 de Ana.")
        self.assertEqual(destino_notificacion(notif), reverse("pedidos:pedido_detail", args=[7]))

    def test_pago_reportado_lleva_a_pagos_reportados(self):
        notif = Notificacion(mensaje="Pago reportado por WhatsApp 573001112233. $15000")
        self.assertEqual(destino_notificacion(notif), reverse("whatsapp:pagos_reportados"))

    def test_imagen_o_traspaso_lleva_al_chat(self):
        chat = reverse("whatsapp:conversacion_panel", args=["573001112233"])
        for mensaje in (
            "WhatsApp 573001112233 envió una imagen (¿comprobante?). Revísala en el chat.",
            "WhatsApp 573001112233 necesita atención. El cliente pidió una persona.",
        ):
            self.assertEqual(destino_notificacion(Notificacion(mensaje=mensaje)), chat)

    def test_otro_aviso_lleva_a_la_lista(self):
        notif = Notificacion(mensaje="Algo sin enlace.")
        self.assertEqual(destino_notificacion(notif), reverse("notificaciones:lista"))


class FormatoPesosTests(SimpleTestCase):
    def test_pesos_colombianos_sin_decimales(self):
        from apps.notificaciones.services import _pesos

        self.assertEqual(_pesos(Decimal("115155.00")), "$115.155")
        self.assertEqual(_pesos(29000), "$29.000")
        self.assertEqual(_pesos(Decimal("999.6")), "$1.000")
        self.assertEqual(_pesos("x"), "$x")


# --------------------------------------------------------------------------- #
#  Monitoreo de errores
# --------------------------------------------------------------------------- #
import json
import logging

from django.test import TestCase, override_settings

from apps.usuarios.models import Usuario

from . import monitoreo, push
from .models import PushSuscripcion


class MonitoreoTests(SimpleTestCase):
    def _registro(self, **extra):
        try:
            raise ValueError("algo falló")
        except ValueError:
            import sys

            exc_info = sys.exc_info()
        registro = logging.LogRecord("django.request", logging.ERROR, __file__, 1,
                                     "Internal Server Error", None, exc_info)
        for clave, valor in extra.items():
            setattr(registro, clave, valor)
        return registro

    def test_mensaje_con_ruta_y_excepcion(self):
        req = mock.Mock(method="POST", path="/pedidos/nuevo/")
        texto = monitoreo.mensaje_de_registro(self._registro(request=req))
        self.assertEqual(texto, "Error del servidor en POST /pedidos/nuevo/ — ValueError: Internal Server Error")

    def test_el_handler_nunca_lanza(self):
        with mock.patch.object(monitoreo, "alertar_admins", side_effect=RuntimeError("bd caída")):
            monitoreo.AlertaAdminsHandler().emit(self._registro())  # no debe lanzar

    def test_alerta_no_se_repite(self):
        with mock.patch.object(Notificacion, "objects") as objetos, \
             mock.patch.object(services, "_notificar_roles") as roles:
            objetos.filter.return_value.exists.return_value = True
            self.assertFalse(monitoreo.alertar_admins("Error del servidor"))
            roles.assert_not_called()
            objetos.filter.return_value.exists.return_value = False
            self.assertTrue(monitoreo.alertar_admins("Error del servidor"))
        self.assertEqual(roles.call_args.kwargs["mensaje"], "⚠️ Error del servidor")

    def test_hay_problemas_solo_con_nivel_error(self):
        self.assertFalse(monitoreo.hay_problemas([{"nivel": "ok"}, {"nivel": "aviso"}]))
        self.assertTrue(monitoreo.hay_problemas([{"nivel": "error"}]))

    def test_alerta_lleva_a_salud(self):
        n = Notificacion(pk=1, mensaje="⚠️ Error del servidor en GET /x/")
        self.assertEqual(destino_notificacion(n), reverse("notificaciones:salud"))


# --------------------------------------------------------------------------- #
#  Notificaciones push
# --------------------------------------------------------------------------- #
CLAVES = {"VAPID_PUBLIC_KEY": "pub", "VAPID_PRIVATE_KEY": "priv", "VAPID_EMAIL": "a@b.co"}


class PushTests(TestCase):
    def setUp(self):
        self.usuario = Usuario.objects.create_user(username="ana", password="x-Clave-123", rol="ADMIN")

    def _suscripcion(self, endpoint="https://fcm.googleapis.com/fcm/send/abc"):
        return PushSuscripcion.objects.create(usuario=self.usuario, endpoint=endpoint, p256dh="k", auth="a")

    @override_settings(VAPID_PUBLIC_KEY="", VAPID_PRIVATE_KEY="")
    def test_sin_claves_no_envia_nada(self):
        self._suscripcion()
        with mock.patch("pywebpush.webpush") as wp:
            self.assertEqual(push.enviar_a_usuarios([(self.usuario.pk, {"cuerpo": "x"})]), 0)
        wp.assert_not_called()

    @override_settings(**CLAVES)
    def test_envia_a_cada_dispositivo_del_usuario(self):
        self._suscripcion("https://push.example/1")
        self._suscripcion("https://push.example/2")
        with mock.patch("pywebpush.webpush") as wp:
            enviados = push.enviar_a_usuarios([(self.usuario.pk, {"cuerpo": "Nuevo pedido #5"})])
        self.assertEqual(enviados, 2)
        self.assertEqual(json.loads(wp.call_args.kwargs["data"])["cuerpo"], "Nuevo pedido #5")

    @override_settings(**CLAVES)
    def test_dispositivo_que_ya_no_existe_se_borra(self):
        from pywebpush import WebPushException

        self._suscripcion()
        error = WebPushException("gone", response=mock.Mock(status_code=410))
        with mock.patch("pywebpush.webpush", side_effect=error):
            push.enviar_a_usuarios([(self.usuario.pk, {"cuerpo": "x"})])
        self.assertFalse(PushSuscripcion.objects.exists())

    def test_carga_util_lleva_a_abrir_la_notificacion(self):
        datos = push.carga_util(Notificacion(pk=7, mensaje="Nuevo pedido #5"))
        self.assertEqual(datos["url"], reverse("notificaciones:abrir", args=[7]))
        self.assertEqual(datos["cuerpo"], "Nuevo pedido #5")

    def test_carga_util_lleva_el_grupo_de_sonido(self):
        # Con la app cerrada el celular no deja elegir el tono: el service worker
        # usa el grupo para vibrar distinto.
        nuevo = push.carga_util(Notificacion(pk=8, mensaje="x", tipo=Notificacion.Tipo.NUEVO_PEDIDO))
        pago = push.carga_util(Notificacion(pk=9, mensaje="x", tipo=Notificacion.Tipo.OTRO))
        self.assertEqual((nuevo["sonido"], pago["sonido"]), ("nuevo", "atencion"))
        self.assertEqual(nuevo["tag"], "notificacion-8")

    def test_el_service_worker_silencia_con_la_app_a_la_vista_y_vibra_por_tipo(self):
        js = self.client.get(reverse("service_worker")).content.decode()
        self.assertIn("silent: aLaVista", js)
        self.assertIn("VIBRACION[datos.sonido]", js)
        # `silent` y `vibrate` juntos son un error del navegador.
        self.assertIn("if (!aLaVista) opciones.vibrate", js)

    def test_claves_vapid_tienen_el_formato_del_navegador(self):
        publica, privada = push.generar_claves_vapid()
        self.assertEqual(len(publica), 87)   # 65 bytes en base64url sin relleno
        self.assertEqual(len(privada), 43)   # 32 bytes

    def test_suscribir_y_desuscribir_desde_el_navegador(self):
        self.client.force_login(self.usuario)
        cuerpo = {"endpoint": "https://push.example/9", "keys": {"p256dh": "k", "auth": "a"}}
        resp = self.client.post(reverse("notificaciones:push_suscribir"), json.dumps(cuerpo),
                                content_type="application/json")
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(PushSuscripcion.objects.get().usuario, self.usuario)
        self.client.post(reverse("notificaciones:push_desuscribir"),
                         json.dumps({"endpoint": "https://push.example/9"}), content_type="application/json")
        self.assertFalse(PushSuscripcion.objects.exists())

    def test_suscripcion_invalida_se_rechaza(self):
        self.client.force_login(self.usuario)
        resp = self.client.post(reverse("notificaciones:push_suscribir"),
                                json.dumps({"endpoint": "http://inseguro"}), content_type="application/json")
        self.assertEqual(resp.status_code, 400)

    def test_service_worker_en_la_raiz(self):
        resp = self.client.get("/sw.js")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/javascript")
        self.assertIn("showNotification", resp.content.decode())

    def test_marcar_alertas_revisadas_solo_administrador(self):
        url = reverse("notificaciones:alertas_revisadas")
        cocinero = Usuario.objects.create_user(username="cocina2", password="x-Clave-123", rol="COCINERO")
        self.client.force_login(cocinero)
        self.assertEqual(self.client.post(url).status_code, 403)
        self.client.force_login(self.usuario)
        with mock.patch("apps.notificaciones.views.marcar_alertas_revisadas", return_value=2) as marcar:
            resp = self.client.post(url)
        marcar.assert_called_once()
        self.assertRedirects(resp, reverse("notificaciones:salud"), fetch_redirect_response=False)

    def test_salud_solo_para_administrador(self):
        cocinero = Usuario.objects.create_user(username="cocina", password="x-Clave-123", rol="COCINERO")
        self.client.force_login(cocinero)
        self.assertEqual(self.client.get(reverse("notificaciones:salud")).status_code, 403)
        self.client.force_login(self.usuario)
        with mock.patch("apps.notificaciones.views.chequeos_salud", return_value=[
            {"nombre": "Worker de WhatsApp", "nivel": "error", "detalle": "detenido"}
        ]), mock.patch.object(Notificacion, "objects"):
            resp = self.client.get(reverse("notificaciones:salud"))
        self.assertContains(resp, "Worker de WhatsApp")


class AlertasRevisadasTests(SimpleTestCase):
    """Un error ya arreglado se da por revisado y deja de salir en Salud."""

    def test_marca_todas_las_alertas_sin_revisar(self):
        with mock.patch.object(Notificacion, "objects") as objetos:
            objetos.filter.return_value.update.return_value = 3
            self.assertEqual(monitoreo.marcar_alertas_revisadas(), 3)
        objetos.filter.assert_called_once_with(mensaje__startswith="⚠️ ", leida=False)
        objetos.filter.return_value.update.assert_called_once_with(leida=True)

    def test_pendientes_son_las_no_leidas_de_todos_los_admins(self):
        """Igual que el chequeo: si otra administradora no leyó su copia, la
        alerta sale en la lista (y con ella el botón para marcarla)."""
        with mock.patch.object(Notificacion, "objects") as objetos:
            monitoreo.alertas_pendientes()
        objetos.filter.assert_called_once_with(mensaje__startswith="⚠️ ", leida=False)
        objetos.filter.return_value.values.assert_called_once_with("mensaje")

    def test_error_revisado_no_deja_el_chequeo_en_rojo(self):
        with mock.patch("apps.whatsapp_bot.services.bot_habilitado", return_value=False), \
             mock.patch.object(Notificacion, "objects") as objetos:
            objetos.filter.return_value.values.return_value.distinct.return_value.count.return_value = 0
            chequeos = monitoreo.chequeos_salud()
        self.assertEqual(objetos.filter.call_args.kwargs["leida"], False)
        errores = next(c for c in chequeos if c["nombre"] == "Errores del servidor (24 h)")
        self.assertEqual(errores["nivel"], "ok")


class AvisosConNombreTests(SimpleTestCase):
    def test_un_aviso_largo_se_recorta_a_lo_que_admite_la_columna(self):
        """Causa del DataError: «El bot no pudo armar este pedido: «200 letras»»."""
        motivo = "El bot no pudo armar este pedido: «" + "x" * 200 + "»"
        with mock.patch.object(services.Usuario, "objects") as usuarios, \
             mock.patch.object(services.Notificacion, "objects") as notificaciones, \
             mock.patch.object(services, "programar_push"):
            usuarios.filter.return_value.distinct.return_value = [services.Usuario(pk=1)]
            services.notificar_traspaso_whatsapp(
                numero="106609762128100@lid", motivo=motivo, nombre="1424 · Ana"
            )
        creada = notificaciones.bulk_create.call_args.args[0][0]
        self.assertEqual(len(creada.mensaje), 255)
        self.assertTrue(creada.mensaje.startswith("1424 · Ana (WhatsApp 106609762128100@lid) necesita"))
        self.assertTrue(creada.mensaje.endswith("…"))

    def test_un_aviso_corto_no_cambia(self):
        self.assertEqual(services._recortar("  hola "), "hola")

    def _mensaje(self, llamar):
        with mock.patch.object(services.Notificacion, "objects") as objetos, \
             mock.patch.object(services, "_notificar_roles") as roles:
            objetos.filter.return_value.exists.return_value = False
            llamar()
        return roles.call_args.kwargs["mensaje"]

    def test_pedir_asesor_dice_quien_es(self):
        mensaje = self._mensaje(lambda: services.notificar_traspaso_whatsapp(
            numero="573001112233", motivo="Pidió una persona.", nombre="1424 · Ana",
        ))
        self.assertEqual(mensaje, "1424 · Ana (WhatsApp 573001112233) necesita atención. Pidió una persona.")

    def test_sin_nombre_queda_el_numero(self):
        mensaje = self._mensaje(lambda: services.notificar_traspaso_whatsapp(numero="573001112233"))
        self.assertEqual(mensaje, "WhatsApp 573001112233 necesita atención.")

    def test_pago_reportado_dice_quien_es(self):
        pago = SimpleNamespace(
            conversacion=SimpleNamespace(numero="573001112233", etiqueta="1424 · Ana"),
            valor=Decimal("15000"), metodo_texto="nequi", mensaje_cliente="ya pagué",
        )
        mensaje = self._mensaje(lambda: services.notificar_pago_reportado(pago))
        self.assertEqual(mensaje, "Pago reportado por 1424 · Ana (WhatsApp 573001112233). $15.000 (nequi)")

    def test_imagen_y_bot_apagado_dicen_quien_es(self):
        imagen = self._mensaje(lambda: services.notificar_imagen_whatsapp(numero="57300", nombre="1424"))
        self.assertTrue(imagen.startswith("1424 (WhatsApp 57300) envió una imagen"))
        apagado = self._mensaje(lambda: services.notificar_mensaje_bot_apagado(numero="57300", nombre="1424"))
        self.assertTrue(apagado.startswith("1424 (WhatsApp 57300) escribió y el bot está apagado"))

    def test_los_avisos_con_nombre_siguen_llevando_al_chat(self):
        for numero, mensaje in (
            ("573001112233", "1424 · Ana (WhatsApp 573001112233) necesita atención."),
            ("106609762128100@lid", "1424 (WhatsApp 106609762128100@lid) necesita atención."),
            ("106609762128100@lid", "WhatsApp 106609762128100@lid envió una imagen."),
        ):
            self.assertEqual(
                destino_notificacion(Notificacion(mensaje=mensaje)),
                reverse("whatsapp:conversacion_panel", args=[numero]),
            )

    def test_el_pago_con_nombre_sigue_llevando_a_pagos_reportados(self):
        notif = Notificacion(mensaje="Pago reportado por 1424 (WhatsApp 573001112233).")
        self.assertEqual(destino_notificacion(notif), reverse("whatsapp:pagos_reportados"))


class AvisoDeArchivoTests(SimpleTestCase):
    def _mensaje(self, llamar):
        with mock.patch.object(services.Notificacion, "objects") as objetos, \
             mock.patch.object(services, "_notificar_roles") as roles:
            objetos.filter.return_value.exists.return_value = False
            llamar()
        return roles.call_args.kwargs["mensaje"]

    def test_el_archivo_se_avisa_como_archivo(self):
        mensaje = self._mensaje(lambda: services.notificar_imagen_whatsapp(numero="57300", nombre="1424", adjunto="archivo"))
        self.assertEqual(mensaje, "1424 (WhatsApp 57300) envió un archivo (¿comprobante?). Revísalo en el chat.")

    def test_el_pago_reportado_dice_que_vino_en_archivo(self):
        pago = SimpleNamespace(
            conversacion=SimpleNamespace(numero="57300", etiqueta="1424"), valor=None, metodo_texto="",
            mensaje_cliente="[Comprobante enviado como archivo]",
        )
        self.assertIn("Comprobante en archivo.", self._mensaje(lambda: services.notificar_pago_reportado(pago)))


class SonidoPorTipoTests(SimpleTestCase):
    """Tres sonidos para distinguir de oído: pedido nuevo, cambio de estado y lo que
    necesita a una persona (pagos, asesor, comprobantes)."""

    def test_cada_tipo_tiene_su_grupo(self):
        casos = {
            Notificacion.Tipo.NUEVO_PEDIDO: services.SONIDO_NUEVO,
            Notificacion.Tipo.CAMBIO_ESTADO: services.SONIDO_ESTADO,
            Notificacion.Tipo.SALDO_PENDIENTE: services.SONIDO_ATENCION,
            Notificacion.Tipo.OTRO: services.SONIDO_ATENCION,
            "desconocido": services.SONIDO_ATENCION,
        }
        for tipo, esperado in casos.items():
            self.assertEqual(services.sonido_de(SimpleNamespace(tipo=tipo)), esperado, tipo)

    def test_pago_reportado_y_asesor_suenan_como_atencion(self):
        with mock.patch.object(services, "_notificar_roles") as notificar:
            services.notificar_traspaso_whatsapp(numero="573001112233", motivo="Pidió asesor.")
        tipo = notificar.call_args.kwargs["tipo"]
        self.assertEqual(services.sonido_de(SimpleNamespace(tipo=tipo)), services.SONIDO_ATENCION)

    def test_la_campana_en_vivo_manda_el_sonido(self):
        from datetime import datetime

        from . import views

        notif = SimpleNamespace(
            pk=5, mensaje="Nuevo pedido #5", tipo=Notificacion.Tipo.NUEVO_PEDIDO,
            fecha=datetime(2026, 11, 10, 12, 0),
            get_tipo_display=lambda: "Nuevo pedido",
        )
        propias = mock.MagicMock()
        propias.filter.return_value.order_by.return_value.__getitem__.return_value = [notif]
        propias.filter.return_value.count.return_value = 1
        request = SimpleNamespace(GET={"desde": "0"}, user=SimpleNamespace(is_authenticated=True))
        with mock.patch.object(views.Notificacion.objects, "filter", return_value=propias):
            respuesta = views.notificacion_nuevas.__wrapped__(request)
        self.assertEqual(json.loads(respuesta.content)["nuevas"][0]["sonido"], "nuevo")
