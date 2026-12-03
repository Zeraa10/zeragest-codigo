"""Pruebas de piezas puras del panel de WhatsApp y de los recordatorios."""
import copy
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from apps.whatsapp.templatetags.whatsapp_tags import formato_wa, sin_formato_wa
from apps.usuarios.models import Usuario
from apps.whatsapp_bot import recordatorios
from apps.whatsapp_bot.models import AjusteFranjaDia, Franja


class FormatoWhatsAppTests(SimpleTestCase):
    def test_negrita_cursiva_y_tachado(self):
        self.assertEqual(str(formato_wa("*hola* _ya_ ~no~")), "<strong>hola</strong> <em>ya</em> <s>no</s>")

    def test_no_toca_marcadores_dentro_de_palabras(self):
        for texto in ("hola_mundo", "2*3*4", "a_b@c.com"):
            self.assertEqual(str(formato_wa(texto)), texto)

    def test_escapa_el_html_del_mensaje(self):
        self.assertEqual(str(formato_wa("<b>x</b>")), "&lt;b&gt;x&lt;/b&gt;")

    def test_saltos_de_linea(self):
        self.assertEqual(str(formato_wa("a\nb")), "a<br>b")

    def test_sin_formato_quita_marcadores(self):
        self.assertEqual(sin_formato_wa("pedido *#117* _listo_"), "pedido #117 listo")


class RecordatoriosTests(SimpleTestCase):
    def test_armar_texto_reemplaza_las_llaves_y_pone_el_encabezado(self):
        texto = recordatorios.armar_texto(
            "Hola {nombre}, debes {saldo} en {negocio}. {otra}",
            nombre="Apto 301", saldo=Decimal("115155.00"), negocio="Doña Tere",
        )
        self.assertTrue(texto.startswith(recordatorios.ENCABEZADO + "\n\n"))
        self.assertIn("Hola Apto 301, debes $115.155 en Doña Tere. {otra}", texto)

    def test_el_recordatorio_lleva_los_datos_de_pago_una_sola_vez(self):
        from apps.whatsapp_bot.respuestas import NUMERO_PAGOS

        texto = recordatorios.armar_texto("Debes {saldo}", nombre="A", saldo=1000, negocio="N")
        self.assertEqual(texto.count(NUMERO_PAGOS), 1)
        # Si el cuerpo ya trae el número (aunque con espacios), no se repite.
        texto = recordatorios.armar_texto("Nequi 313 367 9510", nombre="A", saldo=1000, negocio="N")
        self.assertNotIn("Puedes pagar por", texto)

    def test_no_repite_antes_de_los_dias_minimos(self):
        ahora = datetime(2026, 10, 23, 12, 0)
        dias = recordatorios.DIAS_ENTRE_RECORDATORIOS
        self.assertTrue(recordatorios.puede_recordar(None, ahora))
        self.assertFalse(recordatorios.puede_recordar(ahora - timedelta(days=dias) + timedelta(minutes=1), ahora))
        self.assertTrue(recordatorios.puede_recordar(ahora - timedelta(days=dias), ahora))

    def test_cuerpo_por_defecto_usa_las_tres_llaves(self):
        for llave in ("{nombre}", "{saldo}", "{negocio}"):
            self.assertIn(llave, recordatorios.CUERPO_POR_DEFECTO)


class RecordatorioAutomaticoTests(SimpleTestCase):
    def test_tanda_los_dias_1_y_15_desde_las_9(self):
        self.assertIsNone(recordatorios.tanda_vigente(datetime(2026, 11, 1, 8, 59)))
        self.assertEqual(recordatorios.tanda_vigente(datetime(2026, 11, 1, 9, 0)), datetime(2026, 11, 1, 9, 0))
        self.assertEqual(recordatorios.tanda_vigente(datetime(2026, 11, 15, 18, 0)), datetime(2026, 11, 15, 9, 0))
        self.assertIsNone(recordatorios.tanda_vigente(datetime(2026, 11, 10, 9, 0)))

    def test_se_pone_al_dia_si_el_worker_estuvo_apagado(self):
        gracia = recordatorios.DIAS_DE_GRACIA
        self.assertEqual(
            recordatorios.tanda_vigente(datetime(2026, 11, 15 + gracia, 7, 0)), datetime(2026, 11, 15, 9, 0)
        )
        self.assertIsNone(recordatorios.tanda_vigente(datetime(2026, 11, 16 + gracia, 9, 0)))

    def test_proxima_tanda(self):
        self.assertEqual(recordatorios.proxima_tanda(datetime(2026, 10, 26, 10, 0)), datetime(2026, 11, 1, 9, 0))
        self.assertEqual(recordatorios.proxima_tanda(datetime(2026, 11, 1, 8, 0)), datetime(2026, 11, 1, 9, 0))
        self.assertEqual(recordatorios.proxima_tanda(datetime(2026, 11, 1, 9, 0)), datetime(2026, 11, 15, 9, 0))

    def _cliente(self, pk, *, cuenta=True, puede=True, ultimo=None):
        return SimpleNamespace(
            pk=pk, nombre_o_referencia=f"Apto {pk}", saldo_pendiente=Decimal("1000"),
            numero_wa_destino=f"57300000{pk:04d}", cuenta_acumulada_activa=cuenta,
            puede_recordar=puede, ultimo_recordatorio=ultimo,
        )

    def _enviar(self, clientes, *, ahora, activo=True):
        ajuste = SimpleNamespace(cuerpo="", activo=activo) if activo else None
        with mock.patch.object(recordatorios, "candidatos", return_value=clientes),              mock.patch.object(recordatorios.services, "bot_habilitado", return_value=True),              mock.patch.object(recordatorios.services, "nombre_negocio", return_value="Doña Tere"),              mock.patch.object(recordatorios.services, "encolar_envio") as encolar,              mock.patch.object(recordatorios.AjusteRecordatorio, "objects") as objetos:
            objetos.filter.return_value.first.return_value = ajuste
            n = recordatorios.enviar_recordatorios_automaticos(ahora)
        return n, encolar

    def test_solo_cuentas_acumuladas_sin_recordatorio_en_la_tanda(self):
        ahora = datetime(2026, 11, 1, 10, 0)
        clientes = [
            self._cliente(1),
            self._cliente(2, cuenta=False),                          # no es cuenta acumulada
            self._cliente(3, ultimo=datetime(2026, 11, 1, 9, 30)),   # ya se le mandó en esta tanda
            self._cliente(4, puede=False),                           # recordatorio manual reciente
            self._cliente(5, ultimo=datetime(2026, 10, 15, 9, 5)),   # la tanda pasada no cuenta
        ]
        n, encolar = self._enviar(clientes, ahora=ahora)
        self.assertEqual(n, 2)
        numeros = [c.kwargs["numero"] for c in encolar.call_args_list]
        self.assertEqual(numeros, [clientes[0].numero_wa_destino, clientes[4].numero_wa_destino])
        self.assertIn("Apto 1", encolar.call_args_list[0].kwargs["texto"])

    def test_manda_en_lotes_pequenos(self):
        clientes = [self._cliente(i) for i in range(1, 30)]
        n, encolar = self._enviar(clientes, ahora=datetime(2026, 11, 15, 9, 1))
        self.assertEqual(n, recordatorios.LOTE_AUTOMATICO)
        self.assertEqual(encolar.call_count, recordatorios.LOTE_AUTOMATICO)

    def test_apagado_o_fuera_de_fecha_no_envia(self):
        n, encolar = self._enviar([self._cliente(1)], ahora=datetime(2026, 11, 1, 10, 0), activo=False)
        self.assertEqual(n, 0)
        encolar.assert_not_called()
        n, encolar = self._enviar([self._cliente(1)], ahora=datetime(2026, 11, 8, 10, 0))
        self.assertEqual(n, 0)
        encolar.assert_not_called()

    def test_activar_sin_texto_no_se_permite(self):
        from django.core.exceptions import ValidationError

        with self.assertRaises(ValidationError):
            recordatorios.guardar_ajuste_automatico(activo=True, cuerpo="   ")


class CambiosItemTablaTests(SimpleTestCase):
    """Guardar toda la tabla de una franja solo toca las filas que cambiaron."""

    def _item(self, **extra):
        base = dict(pk=7, nombre="Arepa con huevo", precio=Decimal("9000.00"), producto_id=3,
                    activo=True, opcional=False, lleva_salsas=False, lleva_sabores=False)
        return SimpleNamespace(**{**base, **extra})

    def _post(self, **extra):
        base = {"nombre_7": "Arepa con huevo", "precio_7": "9000", "producto_7": "3", "activo_7": "on"}
        return {**base, **extra}

    def test_fila_sin_tocar_no_tiene_cambios(self):
        from apps.whatsapp.views import _cambios_item

        self.assertEqual(_cambios_item(self._item(), self._post(), es_menu=False), {})

    def test_detecta_precio_producto_y_casillas(self):
        from apps.whatsapp.views import _cambios_item

        post = self._post(precio_7="9500", producto_7="4", lleva_salsas_7="on")
        post.pop("activo_7")
        cambios = _cambios_item(self._item(), post, es_menu=False)
        self.assertEqual(cambios, {"precio": "9500", "producto_id": 4,
                                   "lleva_salsas": True, "activo": False})

    def test_sin_enlazar_con_sugerido_o_nuevo(self):
        from apps.whatsapp.views import _cambios_item

        item = self._item(producto_id=None)
        self.assertEqual(_cambios_item(item, self._post(producto_7="3"), es_menu=True),
                         {"producto_id": 3})
        self.assertEqual(_cambios_item(item, self._post(producto_7="nuevo"), es_menu=True),
                         {"crear_producto": True})
        self.assertEqual(_cambios_item(item, self._post(producto_7=""), es_menu=True), {})

    def test_precio_invalido_pasa_al_servicio(self):
        from apps.whatsapp.views import _cambios_item

        cambios = _cambios_item(self._item(), self._post(precio_7="abc"), es_menu=False)
        self.assertEqual(cambios, {"precio": "abc"})


class NombreDelChatTests(SimpleTestCase):
    """Qué cliente se muestra en la lista de chats en vez del número."""

    def _elegir(self, numeros, *, conv=None, mensaje=None, telefonos=()):
        from apps.whatsapp.views import elegir_cliente_ids

        return elegir_cliente_ids(
            numeros, por_conversacion=conv or {}, por_mensaje=mensaje or {}, telefonos=telefonos
        )

    def test_recordatorio_sin_cliente_se_resuelve_por_el_telefono_de_la_ficha(self):
        # Caso real: chats con solo «Recordatorio de saldo» mostraban el número.
        self.assertEqual(
            self._elegir(["573005550581"], telefonos=[(7, "300 555 0581"), (8, "3001112233")]),
            {"573005550581": 7},
        )

    def test_la_conversacion_enlazada_manda_sobre_el_mensaje_y_el_telefono(self):
        elegidos = self._elegir(
            ["573005550581"], conv={"573005550581": 1}, mensaje={"573005550581": 2},
            telefonos=[(3, "3005550581")],
        )
        self.assertEqual(elegidos, {"573005550581": 1})

    def test_el_mensaje_con_cliente_manda_sobre_el_telefono(self):
        elegidos = self._elegir(["573005550581"], mensaje={"573005550581": 2},
                                telefonos=[(3, "3005550581")])
        self.assertEqual(elegidos, {"573005550581": 2})

    def test_telefono_compartido_por_dos_clientes_no_adivina(self):
        self.assertEqual(
            self._elegir(["573005550581"], telefonos=[(3, "3005550581"), (4, "+57 300 555 0581")]),
            {},
        )

    def test_numero_lid_no_se_cruza_por_telefono(self):
        self.assertEqual(self._elegir(["3005550581@lid"], telefonos=[(3, "3005550581")]), {})



class InterruptorFranjaVistaTests(TestCase):
    def setUp(self):
        self.franja = Franja.objects.create(
            nombre="Rápidas", clave="rapidas-v", tipo=Franja.Tipo.IMAGEN, imagen_ruta="img/r.jpg",
            hora_inicio=time(18, 0), hora_fin=time(22, 0),
        )
        self.url = reverse("whatsapp:franja_servicio_hoy", args=[self.franja.pk])
        self.admin = Usuario.objects.create_user(username="admin-franja", password="x", rol="ADMIN")

    def test_apaga_solo_por_hoy_sin_tocar_la_franja(self):
        self.client.force_login(self.admin)
        respuesta = self.client.post(self.url, {"abrir": "0"})
        self.assertRedirects(respuesta, reverse("whatsapp:franja_list"), fetch_redirect_response=False)
        ajuste = AjusteFranjaDia.objects.get(franja=self.franja, fecha=date.today())
        self.assertFalse(ajuste.abierta)
        self.franja.refresh_from_db()
        self.assertTrue(self.franja.activa)
        self.assertEqual(self.franja.dias, "0123456")

    def test_get_no_cambia_nada(self):
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertFalse(AjusteFranjaDia.objects.exists())

    def test_sin_sesion_no_cambia_nada(self):
        self.client.post(self.url, {"abrir": "0"})
        self.assertFalse(AjusteFranjaDia.objects.exists())

    def test_franja_inactiva_no_se_puede_cambiar(self):
        Franja.objects.filter(pk=self.franja.pk).update(activa=False)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(self.url, {"abrir": "0"}).status_code, 404)

    def test_la_lista_muestra_el_interruptor(self):
        self.client.force_login(self.admin)
        # La campana usa tablas de negocio, que no existen en la base de pruebas.
        plantillas = copy.deepcopy(settings.TEMPLATES)
        plantillas[0]["OPTIONS"]["context_processors"].remove(
            "apps.notificaciones.context_processors.notificaciones"
        )
        with override_settings(TEMPLATES=plantillas):
            respuesta = self.client.get(reverse("whatsapp:franja_list"))
        self.assertContains(respuesta, self.url)
        self.assertContains(respuesta, "data-autosubmit")
