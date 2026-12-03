"""
Pruebas del módulo Pedidos.

Las tablas de negocio son managed=False y no existen en la base de pruebas,
así que los servicios se prueban con SimpleTestCase y mocks del ORM (igual
que apps/pagos/tests.py). El flujo completo contra PostgreSQL lo cubre
testeo/sistema.py.
"""
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from django.http import HttpResponse
from django.test import SimpleTestCase, TestCase

from apps.clientes.models import Cliente
from apps.pagos.models import MovimientoCuenta
from apps.pedidos import services, views
from apps.pedidos.entrega import con_destino, con_entrega, separar_destino, separar_entrega
from apps.pedidos.templatetags import pedidos_tags
from apps.pedidos.models import Pedido

E = Pedido.Estado


def _pedido(**kw):
    datos = {"pk": 7, "estado": E.RECIBIDO, "cliente_id": 1, "total": Decimal("30000")}
    datos.update(kw)
    p = SimpleNamespace(**datos)
    p.save = mock.Mock()
    return p


class CambiarEstadoTests(SimpleTestCase):
    """La regla de estados: avanzar de a uno, sin saltos ni retrocesos."""

    def setUp(self):
        p_pedido = mock.patch.object(services, "Pedido")
        self.Pedido = p_pedido.start()
        self.Pedido.Estado = E
        p_notif = mock.patch.object(services, "_notificar_tras_commit")
        self.notificar = p_notif.start()
        self.addCleanup(mock.patch.stopall)

    def cambiar(self, pedido, nuevo):
        self.Pedido.objects.select_for_update.return_value.get.return_value = pedido
        return services.cambiar_estado.__wrapped__(pedido, nuevo)

    def test_avanza_un_paso_y_guarda(self):
        pedido = _pedido(estado=E.RECIBIDO)
        self.cambiar(pedido, E.EN_PREPARACION)
        self.assertEqual(pedido.estado, E.EN_PREPARACION)
        pedido.save.assert_called_once_with(update_fields=["estado"])

    def test_no_salta_estados(self):
        pedido = _pedido(estado=E.RECIBIDO)
        with self.assertRaises(ValidationError):
            self.cambiar(pedido, E.LISTO)
        pedido.save.assert_not_called()

    def test_no_retrocede(self):
        pedido = _pedido(estado=E.LISTO)
        with self.assertRaises(ValidationError):
            self.cambiar(pedido, E.EN_PREPARACION)

    def test_un_cancelado_no_cambia_mas(self):
        pedido = _pedido(estado=E.CANCELADO)
        with self.assertRaises(ValidationError):
            self.cambiar(pedido, E.EN_PREPARACION)

    def test_un_entregado_no_se_cancela_directamente(self):
        pedido = _pedido(estado=E.ENTREGADO)
        with self.assertRaises(ValidationError):
            self.cambiar(pedido, E.CANCELADO)

    def test_estado_inexistente_lanza_error(self):
        with self.assertRaises(ValidationError):
            self.cambiar(_pedido(), "volando")

    def test_al_pasar_a_listo_notifica_y_avisa_por_whatsapp(self):
        pedido = _pedido(estado=E.EN_PREPARACION)
        self.cambiar(pedido, E.LISTO)
        llamadas = [c.args[0] for c in self.notificar.call_args_list]
        self.assertIn(services.notificar_pedido_listo, llamadas)
        self.assertIn(services._avisar_en_camino_por_whatsapp, llamadas)

    def test_desde_igual_al_actual_avanza(self):
        pedido = _pedido(estado=E.RECIBIDO)
        self.Pedido.objects.select_for_update.return_value.get.return_value = pedido
        services.cambiar_estado.__wrapped__(pedido, E.EN_PREPARACION, desde=E.RECIBIDO)
        self.assertEqual(pedido.estado, E.EN_PREPARACION)

    def test_desde_distinto_no_toca_el_pedido(self):
        """Dos pantallas: la segunda vio «Recibido» pero ya está «En preparación»."""
        pedido = _pedido(estado=E.EN_PREPARACION)
        pedido.get_estado_display = lambda: "En preparación"
        self.Pedido.objects.select_for_update.return_value.get.return_value = pedido
        with self.assertRaises(services.EstadoDesactualizado):
            services.cambiar_estado.__wrapped__(pedido, E.EN_PREPARACION, desde=E.RECIBIDO)
        self.assertEqual(pedido.estado, E.EN_PREPARACION)
        pedido.save.assert_not_called()

    def test_al_entregar_no_notifica(self):
        self.cambiar(_pedido(estado=E.LISTO), E.ENTREGADO)
        self.notificar.assert_not_called()


class CrearPedidoTests(SimpleTestCase):
    """subtotal = cantidad × precio, total = Σ subtotales, líneas agrupadas."""

    def setUp(self):
        self.cliente = SimpleNamespace(pk=1, estado=Cliente.Estado.ACTIVO, tiene_acuerdo=False)
        p_cliente = mock.patch.object(services, "Cliente")
        self.Cliente = p_cliente.start()
        self.Cliente.Estado = Cliente.Estado
        self.Cliente.objects.select_for_update.return_value.get.return_value = self.cliente

        self.productos = {
            1: SimpleNamespace(id=1, precio=Decimal("14500")),
            2: SimpleNamespace(id=2, precio=Decimal("4000")),
        }
        p_prod = mock.patch.object(services, "Producto")
        self.Producto = p_prod.start()
        self.Producto.DoesNotExist = type("DoesNotExist", (Exception,), {})

        def _get(pk):
            if pk not in self.productos:
                raise self.Producto.DoesNotExist
            return self.productos[pk]

        self.Producto.objects.select_related.return_value.get.side_effect = _get
        mock.patch.object(services, "validar_producto_vendible").start()

        self.pedido = _pedido()
        p_pedido = mock.patch.object(services, "Pedido")
        self.Pedido = p_pedido.start()
        self.Pedido.Estado = E
        self.Pedido.Origen = Pedido.Origen
        self.Pedido.objects.create.return_value = self.pedido

        p_det = mock.patch.object(services, "DetallePedido")
        self.DetallePedido = p_det.start()
        self.DetallePedido.side_effect = lambda **kw: SimpleNamespace(**kw)
        mock.patch.object(services, "_notificar_tras_commit").start()
        self.addCleanup(mock.patch.stopall)

    def crear(self, items, **kw):
        return services.crear_pedido.__wrapped__(cliente=self.cliente, items=items, **kw)

    def detalles(self):
        return self.DetallePedido.objects.bulk_create.call_args.args[0]

    def test_calcula_subtotales_y_total(self):
        self.crear([{"producto_id": 1, "cantidad": 2}, {"producto_id": 2, "cantidad": 3}])
        subtotales = sorted(d.subtotal for d in self.detalles())
        self.assertEqual(subtotales, [Decimal("12000"), Decimal("29000")])
        self.assertEqual(self.pedido.total, Decimal("41000"))
        self.pedido.save.assert_called_once_with(update_fields=["total"])

    def test_agrupa_el_mismo_producto_con_la_misma_nota(self):
        self.crear([
            {"producto_id": 1, "cantidad": 1, "observaciones": "sin cebolla"},
            {"producto_id": 1, "cantidad": 2, "observaciones": " sin cebolla "},
            {"producto_id": 1, "cantidad": 1},
        ])
        lineas = sorted((d.observaciones, d.cantidad) for d in self.detalles())
        self.assertEqual(lineas, [("", 1), ("sin cebolla", 3)])

    def test_la_adicion_se_suma_en_la_misma_linea_al_precio_de_productos(self):
        self.productos[3] = SimpleNamespace(id=3, precio=Decimal("1000"))
        self.crear([
            {"producto_id": 2, "cantidad": 2, "observaciones": "con huevo", "adicion_id": 3},
            {"producto_id": 2, "cantidad": 1},
        ])
        lineas = [(d.cantidad, d.precio_unitario, d.subtotal) for d in self.detalles()]
        self.assertEqual(lineas, [(2, Decimal("5000"), Decimal("10000")), (1, Decimal("4000"), Decimal("4000"))])
        self.assertEqual(self.pedido.total, Decimal("14000"))

    def test_adicion_inexistente_o_agotada_lanza_error(self):
        item = {"producto_id": 2, "cantidad": 1, "adicion_id": 99}
        with self.assertRaises(ValidationError):
            self.crear([item])
        self.productos[3] = SimpleNamespace(id=3, precio=Decimal("1000"))
        services.validar_producto_vendible.side_effect = [None, ValidationError("agotado")]
        with self.assertRaises(ValidationError):
            self.crear([{**item, "adicion_id": 3}])
        self.Pedido.objects.create.assert_not_called()

    def test_el_precio_es_el_del_catalogo(self):
        self.crear([{"producto_id": 1, "cantidad": 1}])
        self.assertEqual(self.detalles()[0].precio_unitario, Decimal("14500"))

    def test_sin_productos_lanza_error(self):
        with self.assertRaises(ValidationError):
            self.crear([])

    def test_cantidad_cero_o_negativa_lanza_error(self):
        for cantidad in (0, -2):
            with self.subTest(cantidad=cantidad), self.assertRaises(ValidationError):
                self.crear([{"producto_id": 1, "cantidad": cantidad}])

    def test_producto_inexistente_lanza_error(self):
        with self.assertRaises(ValidationError):
            self.crear([{"producto_id": 99, "cantidad": 1}])

    def test_cliente_inactivo_lanza_error(self):
        self.cliente.estado = Cliente.Estado.INACTIVO
        with self.assertRaises(ValidationError):
            self.crear([{"producto_id": 1, "cantidad": 1}])
        self.Pedido.objects.create.assert_not_called()

    def test_medio_de_pago_inactivo_lanza_error(self):
        metodo = SimpleNamespace(estado="inactivo")
        with self.assertRaises(ValidationError):
            self.crear([{"producto_id": 1, "cantidad": 1}], metodo_pago=metodo)


class CuentaDelClienteTests(SimpleTestCase):
    """Cargos y abonos mueven el saldo y dejan el saldo resultante."""

    def setUp(self):
        p_mov = mock.patch.object(services, "MovimientoCuenta")
        self.Mov = p_mov.start()
        self.Mov.TipoMovimiento = MovimientoCuenta.TipoMovimiento
        mock.patch.object(services, "_notificar_tras_commit").start()
        self.addCleanup(mock.patch.stopall)
        self.cliente = SimpleNamespace(saldo_pendiente=Decimal("10000"), save=mock.Mock())

    def test_cargo_suma_al_saldo(self):
        services.crear_cargo(cliente=self.cliente, pedido=None, valor=Decimal("5000"))
        self.assertEqual(self.cliente.saldo_pendiente, Decimal("15000"))
        self.assertEqual(self.Mov.objects.create.call_args.kwargs["saldo_resultante"], Decimal("15000"))

    def test_abono_resta_del_saldo(self):
        services.crear_abono(cliente=self.cliente, valor=Decimal("4000"))
        self.assertEqual(self.cliente.saldo_pendiente, Decimal("6000"))

    def test_abono_mayor_al_saldo_lanza_error(self):
        with self.assertRaises(ValidationError):
            services.crear_abono(cliente=self.cliente, valor=Decimal("10001"))
        self.assertEqual(self.cliente.saldo_pendiente, Decimal("10000"))
        self.Mov.objects.create.assert_not_called()


class PantallaCocinaTests(SimpleTestCase):
    def test_nivel_de_espera_por_minutos(self):
        self.assertEqual(views.nivel_espera(0), "normal")
        self.assertEqual(views.nivel_espera(views.ESPERA_AVISO_MIN - 1), "normal")
        self.assertEqual(views.nivel_espera(views.ESPERA_AVISO_MIN), "aviso")
        self.assertEqual(views.nivel_espera(views.ESPERA_URGENTE_MIN), "urgente")
        self.assertEqual(views.nivel_espera(500), "urgente")

    def test_minutos_desde(self):
        ahora = datetime(2026, 10, 23, 12, 30)
        self.assertEqual(views.minutos_desde(ahora - timedelta(minutes=17, seconds=40), ahora), 17)
        # Un reloj adelantado nunca da minutos negativos.
        self.assertEqual(views.minutos_desde(ahora + timedelta(minutes=3), ahora), 0)

    def test_turnos_solo_en_las_primeras(self):
        self.assertEqual(views.COCINA_TURNOS, 3)

    def test_cada_columna_tiene_su_accion(self):
        self.assertEqual(views.COCINA_COLUMNAS, [E.RECIBIDO, E.EN_PREPARACION, E.LISTO])
        self.assertTrue(all(estado in views.COCINA_ACCION for estado in views.COCINA_COLUMNAS))


class HoraEntregaTests(SimpleTestCase):
    """Hora de entrega que pide el cliente (apps/pedidos/entrega.py)."""

    def test_textos_de_entrega(self):
        from apps.pedidos import entrega

        self.assertEqual(entrega.texto_entrega("pronto"), "Lo más pronto posible")
        self.assertEqual(entrega.texto_entrega("antes", "12:00"), "Antes de las 12:00 p. m.")
        self.assertEqual(entrega.texto_entrega("a_las", "13:30"), "A la 1:30 p. m.")
        self.assertEqual(entrega.texto_entrega("despues", "14:00"), "Después de las 2:00 p. m.")
        self.assertEqual(entrega.texto_entrega("a_las", "07:15"), "A las 7:15 a. m.")

    def test_hora_invalida_o_tipo_desconocido_no_dejan_texto(self):
        from apps.pedidos import entrega

        for tipo, hora in (("antes", ""), ("a_las", "25:00"), ("a_las", "mediodía"), ("otro", "12:00")):
            self.assertEqual(entrega.texto_entrega(tipo, hora), "", (tipo, hora))

    def test_la_entrega_va_de_primera_y_se_separa_de_la_nota(self):
        from apps.pedidos import entrega

        nota = entrega.con_entrega("Sin cebolla", "Antes de las 12:00 p. m.")
        self.assertEqual(nota, "⏰ Entrega: Antes de las 12:00 p. m.\nSin cebolla")
        self.assertEqual(entrega.separar_entrega(nota), ("Antes de las 12:00 p. m.", "Sin cebolla"))
        # Cambiar la hora reemplaza la línea, no la duplica; vacía la quita.
        nota = entrega.con_entrega(nota, "Lo más pronto posible")
        self.assertEqual(nota.count(entrega.PREFIJO), 1)
        self.assertEqual(entrega.con_entrega(nota, ""), "Sin cebolla")
        self.assertEqual(entrega.separar_entrega("Sin cebolla"), ("", "Sin cebolla"))

    def test_filtros_de_plantilla(self):
        from apps.pedidos.templatetags.pedidos_tags import entrega, sin_entrega

        nota = "⏰ Entrega: A las 12:30 p. m.\nTimbre dañado"
        self.assertEqual(entrega(nota), "A las 12:30 p. m.")
        self.assertEqual(sin_entrega(nota), "Timbre dañado")
        self.assertEqual(entrega(None), "")

    def _formulario_dividido(self, **datos):
        from django import forms

        from apps.pedidos.forms import PedidoCabeceraForm

        form = PedidoCabeceraForm(data={"cliente": "1", "origen": "llamada", **datos})
        form.fields["cliente"] = forms.CharField()
        form.fields["metodo_pago"] = forms.CharField(required=False)
        form.fields["otro_metodo_pago"] = forms.CharField(required=False)
        return form

    def test_formulario_de_pago_dividido_pide_sus_datos(self):
        form = self._formulario_dividido(dividir_pago="on")
        self.assertFalse(form.is_valid())
        self.assertEqual(set(form.errors), {"metodo_pago", "otro_metodo_pago", "valor_primer_medio"})

        form = self._formulario_dividido(
            dividir_pago="on", metodo_pago="1", otro_metodo_pago="1", valor_primer_medio="5000",
        )
        self.assertFalse(form.is_valid())
        self.assertIn("otro_metodo_pago", form.errors)

        form = self._formulario_dividido(
            dividir_pago="on", metodo_pago="1", otro_metodo_pago="2", valor_primer_medio="5000",
        )
        self.assertTrue(form.is_valid())
        self.assertEqual(form.pago_dividido(), ("2", 5000))

    def test_sin_la_casilla_el_pago_dividido_no_cuenta(self):
        form = self._formulario_dividido(metodo_pago="1", otro_metodo_pago="1", valor_primer_medio="5000")
        self.assertTrue(form.is_valid())
        self.assertIsNone(form.pago_dividido())

    def test_formulario_pide_la_hora_si_el_tipo_la_necesita(self):
        from django import forms

        from apps.pedidos.forms import PedidoCabeceraForm

        def formulario(**datos):
            form = PedidoCabeceraForm(data={"cliente": "1", "origen": "llamada", **datos})
            # Cliente y medio de pago consultan la base: aquí no importan.
            form.fields["cliente"] = forms.CharField()
            form.fields["metodo_pago"] = forms.CharField(required=False)
            return form

        form = formulario(entrega_tipo="antes")
        self.assertFalse(form.is_valid())
        self.assertIn("entrega_hora", form.errors)
        form = formulario(entrega_tipo="antes", entrega_hora="12:00", observaciones="Timbre dañado")
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(
            form.observaciones_con_entrega(),
            "⏰ Entrega: Antes de las 12:00 p. m.\nTimbre dañado",
        )
        form = formulario(entrega_tipo="pronto")
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.observaciones_con_entrega(), "⏰ Entrega: Lo más pronto posible")


class AsignarMetodoPagoTests(SimpleTestCase):
    def _asignar(self, pedido):
        metodo = SimpleNamespace(pk=2)
        with mock.patch("django.db.transaction.Atomic.__enter__"), \
             mock.patch("django.db.transaction.Atomic.__exit__", return_value=False), \
             mock.patch.object(services.Pedido.objects, "select_for_update") as sfu, \
             mock.patch.object(services, "MetodoPago") as Metodo:
            sfu.return_value.get.return_value = pedido
            Metodo.objects.filter.return_value.first.return_value = metodo
            return services.asignar_metodo_pago(pedido, 2), metodo

    def test_asigna_si_estaba_sin_definir(self):
        pedido = SimpleNamespace(pk=1, metodo_pago_id=None, save=mock.Mock())
        resultado, metodo = self._asignar(pedido)
        self.assertIs(resultado.metodo_pago, metodo)
        pedido.save.assert_called_once_with(update_fields=["metodo_pago"])

    def test_no_cambia_el_medio_ya_elegido(self):
        pedido = SimpleNamespace(pk=1, metodo_pago_id=1, save=mock.Mock())
        self._asignar(pedido)
        pedido.save.assert_not_called()


class BilleteDelPedidoTests(SimpleTestCase):
    """Con qué billete paga el cliente, desde que se crea el pedido."""

    def _crear(self, *, nombre_metodo="Efectivo", billete=None, observaciones="", pago_dividido=None):
        from apps.pagos.models import MetodoPago

        metodo = MetodoPago(pk=1, nombre=nombre_metodo, estado=MetodoPago.Estado.ACTIVO)
        producto = SimpleNamespace(id=1, precio=Decimal("14000"))
        pedido = SimpleNamespace(observaciones=observaciones, save=mock.Mock())
        cliente = SimpleNamespace(pk=1, estado="activo", tiene_acuerdo=False)
        with mock.patch("django.db.transaction.Atomic.__enter__"), \
             mock.patch("django.db.transaction.Atomic.__exit__", return_value=False), \
             mock.patch.object(services, "Cliente") as Cli, \
             mock.patch.object(services, "Producto") as Prod, \
             mock.patch.object(services, "validar_producto_vendible"), \
             mock.patch.object(services, "DetallePedido"), \
             mock.patch.object(services, "_notificar_tras_commit"), \
             mock.patch.object(services.Pedido.objects, "create", return_value=pedido):
            Cli.Estado.ACTIVO = "activo"
            Cli.objects.select_for_update.return_value.get.return_value = cliente
            Prod.objects.select_related.return_value.get.return_value = producto
            services.crear_pedido(
                cliente=cliente, items=[{"producto_id": 1, "cantidad": 1}], metodo_pago=metodo,
                billete=billete, observaciones=observaciones, pago_dividido=pago_dividido,
            )
        return pedido

    def _medio(self, nombre="Nequi", pk=2, estado="activo"):
        from apps.pagos.models import MetodoPago

        return MetodoPago(pk=pk, nombre=nombre, estado=estado)

    def test_pago_dividido_queda_en_la_nota_y_el_medio_es_el_digital(self):
        nequi = self._medio()
        pedido = self._crear(pago_dividido=(nequi, 1000), billete=50000, observaciones="Sin cebolla")
        self.assertEqual(pedido.observaciones, "Sin cebolla\n💳 Paga $1.000 por Efectivo y $13.000 por Nequi.")
        self.assertEqual(pedido.metodo_pago, nequi)

    def test_pago_dividido_con_digital_primero_lo_conserva(self):
        pedido = self._crear(nombre_metodo="Nequi", pago_dividido=(self._medio("Efectivo"), 13000))
        self.assertEqual(pedido.observaciones, "💳 Paga $13.000 por Nequi y $1.000 por Efectivo.")
        self.assertFalse(hasattr(pedido, "metodo_pago"))

    def test_pago_dividido_que_alcanza_al_total_no_crea_el_pedido(self):
        with self.assertRaisesMessage(ValidationError, "debe ser menor que el total de $14.000"):
            self._crear(pago_dividido=(self._medio(), 14000))

    def test_pago_dividido_con_el_mismo_medio_no_crea_el_pedido(self):
        with self.assertRaisesMessage(ValidationError, "dos medios de pago distintos"):
            self._crear(pago_dividido=(self._medio("Efectivo", pk=1), 1000))

    def test_pago_dividido_con_medio_inactivo_no_crea_el_pedido(self):
        with self.assertRaisesMessage(ValidationError, "no está activo"):
            self._crear(pago_dividido=(self._medio(estado="inactivo"), 1000))

    def test_billete_en_efectivo_queda_en_la_nota(self):
        pedido = self._crear(billete=20000, observaciones="⏰ Entrega: Lo más pronto posible")
        self.assertEqual(
            pedido.observaciones,
            "⏰ Entrega: Lo más pronto posible\n💵 Paga con $20.000 → llevar $6.000 de vueltas.",
        )
        pedido.save.assert_called_once_with(update_fields=["total", "observaciones"])

    def test_billete_exacto(self):
        self.assertEqual(self._crear(billete=14000).observaciones, "💵 Paga con $14.000 exacto (sin vueltas).")

    def test_billete_que_no_alcanza_no_crea_el_pedido(self):
        with self.assertRaisesMessage(ValidationError, "El billete de $10.000 no alcanza para el total de $14.000."):
            self._crear(billete=10000)

    def test_billete_con_otro_medio_se_ignora(self):
        pedido = self._crear(nombre_metodo="Nequi", billete=20000)
        self.assertEqual(pedido.observaciones, "")
        pedido.save.assert_called_once_with(update_fields=["total"])

    def test_nota_con_billete_reemplaza_el_anterior_y_lo_precarga_al_cobrar(self):
        from apps.pagos.caja import billete_de_pedido, nota_con_billete

        nota = nota_con_billete(
            "Pedido tomado por el bot de WhatsApp. 💵 Paga con $20.000 → llevar $6.000 de vueltas.\nTimbre dañado",
            Decimal("50000"), Decimal("14000"),
        )
        self.assertEqual(
            nota,
            "Pedido tomado por el bot de WhatsApp.\nTimbre dañado\n💵 Paga con $50.000 → llevar $36.000 de vueltas.",
        )
        self.assertEqual(billete_de_pedido(SimpleNamespace(observaciones=nota)), Decimal("50000"))

    def test_anotar_billete_en_pedido_ya_entregado_lanza_error(self):
        pedido = SimpleNamespace(pk=1, estado=Pedido.Estado.ENTREGADO)
        with mock.patch("django.db.transaction.Atomic.__enter__"), \
             mock.patch("django.db.transaction.Atomic.__exit__", return_value=False), \
             mock.patch.object(services.Pedido.objects, "select_for_update") as sfu:
            sfu.return_value.get.return_value = pedido
            with self.assertRaises(ValidationError):
                services.anotar_billete_pedido(pedido, 20000)


class PrioridadCocinaTests(SimpleTestCase):
    """Orden de cocina por la hora para la que debe estar listo cada pedido."""

    def test_leer_entrega_entiende_el_texto_que_se_guarda(self):
        from datetime import time

        from apps.pedidos import entrega

        for tipo, hora in (("antes", "12:00"), ("a_las", "13:30"), ("despues", "14:05"), ("a_las", "07:15")):
            nota = entrega.con_entrega("Sin cebolla", entrega.texto_entrega(tipo, hora))
            h, m = map(int, hora.split(":"))
            self.assertEqual(entrega.leer_entrega(nota), (tipo, time(h, m)), hora)
        nota = entrega.con_entrega("", entrega.texto_entrega("pronto"))
        self.assertEqual(entrega.leer_entrega(nota), ("pronto", None))
        self.assertEqual(entrega.leer_entrega("Sin cebolla"), ("", None))

    def test_hora_objetivo_ordena_por_lo_mas_urgente(self):
        from apps.pedidos import entrega

        once = datetime(2026, 11, 3, 11, 0)
        pedidos = {
            # llegó primero pero pidió después de la 1 → va de último
            "despues_1pm": (once, entrega.con_entrega("", entrega.texto_entrega("despues", "13:00"))),
            "sin_hora": (once + timedelta(minutes=5), ""),                       # 11:30
            "pronto": (once + timedelta(minutes=10), entrega.con_entrega("", "Lo más pronto posible")),  # 11:25
            "antes_1120": (once + timedelta(minutes=15), entrega.con_entrega("", entrega.texto_entrega("antes", "11:20"))),
        }
        orden = sorted(pedidos, key=lambda k: entrega.hora_objetivo(*pedidos[k]))
        self.assertEqual(orden, ["antes_1120", "pronto", "sin_hora", "despues_1pm"])

    def test_color_segun_lo_que_falta_para_la_hora(self):
        self.assertEqual(views.nivel_hora_pedida(45), "normal")
        self.assertEqual(views.nivel_hora_pedida(30), "aviso")
        self.assertEqual(views.nivel_hora_pedida(10), "urgente")
        self.assertEqual(views.nivel_hora_pedida(-5), "urgente")

    def test_cambiar_entrega_solo_si_no_ha_salido(self):
        def pedido(estado):
            p = SimpleNamespace(pk=7, estado=estado, observaciones="Sin cebolla", save=mock.Mock())
            consulta = mock.Mock()
            consulta.select_for_update.return_value.get.return_value = p
            return p, consulta

        p, consulta = pedido(Pedido.Estado.EN_PREPARACION)
        with mock.patch.object(services.Pedido, "objects", consulta):
            services.cambiar_entrega.__wrapped__(p, "Antes de las 12:00 p. m.")
        self.assertEqual(p.observaciones, "⏰ Entrega: Antes de las 12:00 p. m.\nSin cebolla")
        p.save.assert_called_once_with(update_fields=["observaciones"])

        p, consulta = pedido(Pedido.Estado.LISTO)
        with mock.patch.object(services.Pedido, "objects", consulta), self.assertRaises(ValidationError):
            services.cambiar_entrega.__wrapped__(p, "Antes de las 12:00 p. m.")


class CorreccionPedidoTests(SimpleTestCase):
    """El cliente corrige por chat un pedido ya confirmado."""

    def _pedido(self, estado, observaciones="⏰ Entrega: A las 12:30 p. m."):
        p = SimpleNamespace(pk=24, estado=estado, observaciones=observaciones, save=mock.Mock())
        consulta = mock.Mock()
        consulta.select_for_update.return_value.get.return_value = p
        return p, consulta

    def test_se_agrega_a_la_nota_sin_tocar_la_hora(self):
        p, consulta = self._pedido(Pedido.Estado.RECIBIDO)
        with mock.patch.object(services.Pedido, "objects", consulta):
            services.anotar_correccion.__wrapped__(p, "  los menús   con huevo ambos ")
        self.assertEqual(
            p.observaciones,
            "⏰ Entrega: A las 12:30 p. m.\n📝 El cliente pidió: «los menús con huevo ambos»",
        )
        p.save.assert_called_once_with(update_fields=["observaciones"])

    def test_si_ya_salio_no_se_anota(self):
        p, consulta = self._pedido(Pedido.Estado.LISTO)
        with mock.patch.object(services.Pedido, "objects", consulta), self.assertRaises(ValidationError):
            services.anotar_correccion.__wrapped__(p, "con huevo")
        p.save.assert_not_called()


class VistaCocinaArmaElTableroTests(SimpleTestCase):
    """Regresión: la vista de Cocina usaba `_` como variable y pisaba la
    función de traducción `_()` → error 500 con y sin pedidos (3 nov 2026)."""

    def _contexto(self, pedidos, en_cuenta=()):
        consulta = mock.MagicMock()
        consulta.filter.return_value.select_related.return_value.prefetch_related.return_value \
            .order_by.return_value = pedidos
        consulta.filter.return_value.count.return_value = 0
        vista = views.CocinaView()
        vista.request = mock.Mock(GET={})
        vista.kwargs = {}
        with mock.patch.object(views.Pedido, "objects", consulta), \
             mock.patch.object(views, "pendientes_por_cliente", return_value={}), \
             mock.patch.object(views, "cuenta_de_pedidos", return_value=(set(en_cuenta), set())):
            return vista.get_context_data()

    def test_sin_pedidos(self):
        ctx = self._contexto([])
        self.assertEqual(str(ctx["titulo_seccion"]), "Cocina")
        self.assertEqual([len(c["pedidos"]) for c in ctx["columnas"]], [0, 0, 0])

    def test_con_pedidos_ordena_por_hora_pedida(self):
        ahora = datetime.now()
        normal = SimpleNamespace(pk=1, cliente_id=1, estado="recibido", fecha=ahora - timedelta(minutes=10),
                                 observaciones="", metodo_pago_id=None, total=Decimal("14000"))
        urgente = SimpleNamespace(
            pk=2, cliente_id=2, estado="recibido", fecha=ahora,
            observaciones="⏰ Entrega: Lo más pronto posible", metodo_pago_id=None, total=Decimal("14000"),
        )
        ctx = self._contexto([normal, urgente])
        self.assertEqual(str(ctx["titulo_seccion"]), "Cocina")
        recibidos = ctx["columnas"][0]["pedidos"]
        self.assertEqual([p.pk for p in recibidos], [1, 2])  # llegada+25 vs llegada+15: 1 va antes
        self.assertEqual(recibidos[0].turno, 1)

    def _pedido(self, **kw):
        return SimpleNamespace(**{
            "pk": 1, "cliente_id": 1, "estado": "recibido", "fecha": datetime(2026, 11, 6, 8, 0),
            "observaciones": "", "metodo_pago_id": None, "total": Decimal("14000"), **kw,
        })

    def test_si_cambia_el_total_el_tablero_se_refresca(self):
        ahora = datetime(2026, 11, 6, 8, 10)
        with mock.patch.object(views, "datetime", mock.Mock(now=mock.Mock(return_value=ahora))):
            antes = self._contexto([self._pedido()])["firma"]
            despues = self._contexto([self._pedido(total=Decimal("28000"))])["firma"]
        self.assertNotEqual(antes, despues)

    def test_marca_los_pedidos_en_cuenta(self):
        ctx = self._contexto([self._pedido()], en_cuenta={1})
        self.assertTrue(ctx["columnas"][0]["pedidos"][0].en_cuenta)

    def test_si_cambia_el_medio_de_pago_el_tablero_se_refresca(self):
        ahora = datetime(2026, 11, 6, 8, 10)
        with mock.patch.object(views, "datetime", mock.Mock(now=mock.Mock(return_value=ahora))):
            sin_medio = self._contexto([self._pedido()])["firma"]
            con_medio = self._contexto([self._pedido(metodo_pago_id=2)])["firma"]
            a_cuenta = self._contexto([self._pedido()], en_cuenta={1})["firma"]
            igual = self._contexto([self._pedido()])["firma"]
        self.assertNotEqual(sin_medio, con_medio)
        self.assertNotEqual(sin_medio, a_cuenta)
        self.assertEqual(sin_medio, igual)

    def _tarjeta(self, **kw):
        pedido = SimpleNamespace(**{
            "id": 103, "pk": 103, "turno": 1, "nivel": "normal", "de_otro_dia": False, "minutos": 18,
            "fecha": datetime(2026, 11, 6, 13, 20), "observaciones": "", "restantes": None,
            "espera_aviso": False, "le_debemos": None, "en_cuenta": False, "metodo_pago": None,
            "cliente": SimpleNamespace(nombre_o_referencia="Torre 1 apto 1104"),
            "origen": "whatsapp", "get_origen_display": "WhatsApp",
            "detalles": SimpleNamespace(all=list), "estado": "recibido", "total": Decimal("18000"), **kw,
        })
        columna = {"estado": "recibido", "label": "Recibido", "pedidos": [pedido],
                   "accion": "Marcar como listo", "corto": "Listo"}
        return render_to_string("pedidos/_cocina_tablero.html", {"columnas": [columna]})

    def test_la_tarjeta_muestra_por_donde_paga(self):
        html = self._tarjeta(metodo_pago=SimpleNamespace(nombre="Nequi"))
        self.assertRegex(html, r"13:20 · <span class=\"comanda__pago\"[^>]*>💳 Nequi</span>")

    def test_la_tarjeta_muestra_el_precio_junto_al_medio_de_pago(self):
        html = self._tarjeta(metodo_pago=SimpleNamespace(nombre="Efectivo"))
        self.assertRegex(html, r"💳 Efectivo</span> · <span class=\"comanda__pago\"[^>]*>\$\s?18[.,]000</span>")

    def test_la_tarjeta_muestra_el_pago_dividido(self):
        html = self._tarjeta(
            metodo_pago=SimpleNamespace(nombre="Nequi"),
            observaciones="Bot. 💳 Paga $17.000 por Nequi y $1.000 por Efectivo.",
        )
        self.assertRegex(html, r"💳 \$\s?17[.,]000 Nequi \+ \$\s?1[.,]000 Efectivo</span>")

    def test_la_tarjeta_dice_en_cuenta_aunque_tenga_medio(self):
        html = self._tarjeta(en_cuenta=True, metodo_pago=SimpleNamespace(nombre="Nequi"))
        self.assertIn("💳 En cuenta", html)
        self.assertNotIn("Nequi", html)

    def test_la_tarjeta_avisa_si_no_hay_medio(self):
        self.assertIn("💳 Sin medio acordado", self._tarjeta())


class CuentaDePedidosTests(SimpleTestCase):
    """Qué filas de la lista muestran «En cuenta» y cuáles el botón «A cuenta»."""

    def setUp(self):
        p_mov = mock.patch.object(services, "MovimientoCuenta")
        self.Mov = p_mov.start()
        self.Mov.TipoMovimiento = MovimientoCuenta.TipoMovimiento
        p_pago = mock.patch.object(services, "Pago")
        self.Pago = p_pago.start()
        self.addCleanup(mock.patch.stopall)

    def _clasificar(self, pedidos, *, cargados=(), pagos=()):
        self.Mov.objects.filter.return_value.values_list.return_value = list(cargados)
        consulta = self.Pago.objects.filter.return_value.values_list.return_value
        consulta.annotate.return_value.order_by.return_value = list(pagos)
        return services.cuenta_de_pedidos(pedidos)

    def _fila(self, pk, *, con_cuenta=True, **kw):
        return _pedido(pk=pk, cliente=SimpleNamespace(cuenta_acumulada_activa=con_cuenta), **kw)

    def test_con_cuenta_y_sin_pagar_se_puede_pasar(self):
        self.assertEqual(self._clasificar([self._fila(1)]), (set(), {1}))

    def test_sin_cuenta_acumulada_no_se_puede_pasar(self):
        self.assertEqual(self._clasificar([self._fila(1, con_cuenta=False)]), (set(), set()))

    def test_ya_cargado_sale_en_cuenta_y_no_se_vuelve_a_ofrecer(self):
        self.assertEqual(self._clasificar([self._fila(1)], cargados=[1]), ({1}, set()))

    def test_pagado_completo_no_se_puede_pasar(self):
        fila = self._fila(1)
        self.assertEqual(self._clasificar([fila], pagos=[(1, fila.total)]), (set(), set()))

    def test_pagado_a_medias_se_puede_pasar(self):
        self.assertEqual(
            self._clasificar([self._fila(1)], pagos=[(1, Decimal("10000"))]), (set(), {1})
        )

    def test_cancelado_ni_en_cuenta_ni_pasable(self):
        fila = self._fila(1, estado=E.CANCELADO)
        self.assertEqual(self._clasificar([fila], cargados=[1]), (set(), set()))


class FaltantePedidosAnterioresTests(SimpleTestCase):
    """Lo que debe de otros días un cliente, sin lo que ya está en su cuenta."""

    def _faltante(self, pedidos, pagado):
        with mock.patch.object(services, "MovimientoCuenta") as movimientos, \
             mock.patch.object(services, "Pedido") as modelo, \
             mock.patch.object(services, "Pago") as pagos:
            modelo.Estado = E
            modelo.objects.filter.return_value.exclude.return_value.exclude.return_value \
                .values_list.return_value = pedidos
            pagos.objects.filter.return_value.values_list.return_value.annotate.return_value \
                .order_by.return_value = pagado
            total = services.faltante_pedidos_anteriores(5)
        self.movimientos, self.modelo = movimientos, modelo
        return total

    def test_suma_lo_que_falta_de_cada_pedido(self):
        total = self._faltante(
            [(1, Decimal("14000")), (2, Decimal("24000")), (3, Decimal("10000"))],
            [(2, Decimal("20000")), (3, Decimal("10000"))],
        )
        self.assertEqual(total, Decimal("18000"))

    def test_sin_pedidos_no_debe_nada(self):
        self.assertEqual(self._faltante([], []), Decimal("0"))

    def test_solo_mira_dias_anteriores_y_excluye_cancelados(self):
        self._faltante([], [])
        kwargs = self.modelo.objects.filter.call_args.kwargs
        self.assertIn("fecha__date__lt", kwargs)
        self.assertEqual(kwargs["cliente_id"], 5)
        self.modelo.objects.filter.return_value.exclude.assert_called_once_with(estado=E.CANCELADO)


class PrecioAcordadoTests(SimpleTestCase):
    def test_con_acuerdo_resta_el_descuento(self):
        for normal, con_acuerdo in (("14000", "12000"), ("12000", "10000")):
            self.assertEqual(services.precio_de_venta(Decimal(normal), con_acuerdo=True), Decimal(con_acuerdo))

    def test_si_sube_el_menu_sube_el_precio_con_acuerdo(self):
        self.assertEqual(services.precio_de_venta(Decimal("15000"), con_acuerdo=True), Decimal("13000"))

    def test_sin_acuerdo_vale_el_precio_normal(self):
        self.assertEqual(services.precio_de_venta(Decimal("14000"), con_acuerdo=False), Decimal("14000"))

    def test_precio_especial_baja_el_menu_y_queda_fijo(self):
        for normal in ("14000", "20000"):
            self.assertEqual(
                services.precio_de_venta(Decimal(normal), con_acuerdo=True, precio_especial=Decimal("11000")),
                Decimal("11000"),
            )

    def test_precio_especial_nunca_sale_mas_caro_que_el_descuento(self):
        self.assertEqual(
            services.precio_de_venta(Decimal("14000"), con_acuerdo=True, precio_especial=Decimal("13000")),
            Decimal("12000"),
        )

    def test_precio_especial_sin_acuerdo_no_aplica(self):
        self.assertEqual(
            services.precio_de_venta(Decimal("14000"), con_acuerdo=False, precio_especial=Decimal("11000")),
            Decimal("14000"),
        )

    def test_el_precio_especial_solo_toca_los_menus(self):
        filas = mock.Mock()
        filas.values_list.return_value = [(21, Decimal("14000")), (41, Decimal("12000"))]
        with mock.patch.object(services, "productos_de_menu_numerado", return_value={21}), \
             mock.patch.object(services, "productos_de_bandeja", return_value={41}), \
             mock.patch.object(services.Producto.objects, "filter", return_value=filas):
            precios = services.precios_con_acuerdo(Decimal("11000"))
        self.assertEqual(precios, {21: Decimal("11000"), 41: Decimal("10000")})

    def test_nunca_queda_en_cero_ni_negativo(self):
        for normal in ("2000", "1500"):
            self.assertEqual(services.precio_de_venta(Decimal(normal), con_acuerdo=True), Decimal(normal))

    def test_el_descuento_aplica_a_menus_y_bandejas_nada_mas(self):
        with mock.patch.object(services, "productos_de_menu_numerado", return_value={21, 22}), \
             mock.patch.object(services, "productos_de_bandeja", return_value={41}):
            self.assertEqual(services.productos_con_acuerdo(), {21, 22, 41})

    def test_solo_los_menus_con_numero_cuentan(self):
        for nombre in ["menu 1", "menu 12", "menu no. 2", "menu 3"]:
            self.assertTrue(services._MENU_NUMERADO.match(nombre), nombre)
        for nombre in ["sopa sola", "menu", "menu ejecutivo", "especial 1"]:
            self.assertFalse(services._MENU_NUMERADO.match(nombre), nombre)


class DestinoEnNotaTests(SimpleTestCase):
    def test_se_separa_de_la_nota_y_de_la_hora_de_entrega(self):
        nota = con_entrega(con_destino("Pedido del bot.", "1502"), "Lo más pronto posible")
        self.assertEqual(separar_destino(nota)[0], "1502")
        self.assertEqual(separar_entrega(nota)[0], "Lo más pronto posible")
        self.assertEqual(pedidos_tags.destino(nota), "1502")
        self.assertEqual(pedidos_tags.sin_entrega(nota), "Pedido del bot.")

    def test_reemplaza_el_anterior_y_vacio_lo_quita(self):
        nota = con_destino(con_destino("Nota", "1502"), "802")
        self.assertEqual(separar_destino(nota), ("802", "Nota"))
        self.assertEqual(con_destino(nota, ""), "Nota")
        self.assertEqual(separar_destino(None), ("", ""))

    def test_cambiar_destino_de_un_pedido_que_ya_salio_lanza_error(self):
        pedido = mock.Mock(pk=1, estado=Pedido.Estado.LISTO, observaciones="")
        with mock.patch.object(services.Pedido, "objects") as objetos, \
             mock.patch("django.db.transaction.Atomic.__enter__"), \
             mock.patch("django.db.transaction.Atomic.__exit__", return_value=False):
            objetos.select_for_update.return_value.get.return_value = pedido
            with self.assertRaises(ValidationError):
                services.cambiar_destino(pedido, "1502")
        pedido.save.assert_not_called()


class PrecioAcordadoBandejaTests(SimpleTestCase):
    def test_el_nombre_de_la_bandeja_no_es_un_menu_numerado(self):
        self.assertFalse(services.es_menu_numerado("Bandeja menu 1"))
        self.assertTrue(services.es_menu_numerado("Menú 1"))


class EsperaAvisoTests(SimpleTestCase):
    """«Yo aviso cuando lo manden»: va en la línea de entrega del pedido."""

    def test_se_lee_de_la_nota(self):
        from apps.pedidos import entrega

        nota = entrega.con_entrega("Sin cebolla", entrega.texto_entrega(entrega.AVISA))
        self.assertTrue(entrega.espera_aviso(nota))
        self.assertEqual(entrega.leer_entrega(nota), (entrega.AVISA, None))
        self.assertFalse(entrega.espera_aviso("Sin cebolla"))
        self.assertFalse(entrega.espera_aviso(entrega.con_entrega("", entrega.texto_entrega(entrega.PRONTO))))

    def test_va_al_final_de_la_fila(self):
        from apps.pedidos import entrega

        once = datetime(2026, 11, 3, 11, 0)
        pedidos = {
            "espera": (once, entrega.con_entrega("", entrega.texto_entrega(entrega.AVISA))),
            "tarde": (once, entrega.con_entrega("", entrega.texto_entrega("despues", "20:00"))),
            "normal": (once, ""),
        }
        orden = sorted(pedidos, key=lambda k: entrega.hora_objetivo(*pedidos[k]))
        self.assertEqual(orden, ["normal", "tarde", "espera"])

    def test_el_formulario_no_pide_hora(self):
        from apps.pedidos import entrega
        from apps.pedidos.forms import PedidoCabeceraForm

        self.assertIn(entrega.AVISA, dict(PedidoCabeceraForm.base_fields["entrega_tipo"].choices))


class QuienPuedeCancelarTests(TestCase):
    """El encargado de pedidos puede cancelar; el cocinero no."""

    def _post(self, rol):
        from apps.usuarios.models import Usuario

        usuario = Usuario.objects.create_user(username=f"u-{rol}", password="x", rol=rol)
        self.client.force_login(usuario, backend="django.contrib.auth.backends.ModelBackend")
        with mock.patch("apps.pedidos.views.get_object_or_404", return_value=SimpleNamespace(id=7, pk=7)), \
                mock.patch("apps.pedidos.views.cancelar_pedido") as cancelar, \
                mock.patch("apps.pedidos.views._volver_a", return_value=HttpResponse("ok")):
            respuesta = self.client.post("/pedidos/7/cancelar/")
        return respuesta, cancelar

    def test_el_encargado_cancela(self):
        from apps.usuarios.models import Usuario

        respuesta, cancelar = self._post(Usuario.Rol.ENCARGADO_PEDIDOS)
        self.assertEqual(respuesta.status_code, 200)
        cancelar.assert_called_once()

    def test_el_cocinero_no_cancela(self):
        from apps.usuarios.models import Usuario

        respuesta, cancelar = self._post(Usuario.Rol.COCINERO)
        self.assertEqual(respuesta.status_code, 403)
        cancelar.assert_not_called()


class CancelarEnCualquierPasoTests(TestCase):
    """En preparación o listo se puede cancelar; entregado sigue sin poderse."""

    def _cancelar(self, estado):
        pedido = _pedido(estado=estado)
        with mock.patch("apps.pedidos.services.Pedido.objects") as pedidos, \
                mock.patch("apps.pedidos.services._cancelar_pedido") as cancelar:
            pedidos.select_for_update.return_value.get.return_value = pedido
            services.cancelar_pedido(pedido)
        return cancelar

    def test_en_preparacion_y_listo_si(self):
        for estado in (E.RECIBIDO, E.EN_PREPARACION, E.LISTO):
            with self.subTest(estado=estado):
                self._cancelar(estado).assert_called_once()

    def test_entregado_no(self):
        with self.assertRaises(ValidationError):
            self._cancelar(E.ENTREGADO)


class AvisoDePagoAlCancelarTests(SimpleTestCase):
    def test_el_dialogo_muestra_el_aviso_solo_si_lo_hay(self):
        from django.template.loader import render_to_string

        base = {"dialogo_id": "x", "dialogo_titulo": "t", "dialogo_texto": "d", "dialogo_boton": "b"}
        con = render_to_string("partials/_dialogo_confirmar.html", {**base, "dialogo_aviso": "La devolución se hace aparte."})
        sin = render_to_string("partials/_dialogo_confirmar.html", base)
        self.assertIn("La devolución se hace aparte.", con)
        self.assertNotIn("devolución", sin)



class EditarPedidoTests(SimpleTestCase):
    """Editar un pedido que no ha salido: lo que ya se vendió conserva su precio,
    el total no baja de lo pagado y la cuenta del cliente se ajusta con un
    movimiento nuevo."""

    def setUp(self):
        self.cliente = SimpleNamespace(
            pk=1, tiene_acuerdo=False, precio_menu_acordado=None, saldo_pendiente=Decimal("20000"),
        )
        p_cliente = mock.patch.object(services, "Cliente")
        self.Cliente = p_cliente.start()
        self.Cliente.objects.select_for_update.return_value.get.return_value = self.cliente

        menu = SimpleNamespace(id=1, nombre="Menú 1", precio=Decimal("15000"))  # subió desde que se vendió
        jugo = SimpleNamespace(id=2, nombre="Jugo", precio=Decimal("3000"))
        self.productos = {1: menu, 2: jugo}
        p_prod = mock.patch.object(services, "Producto")
        self.Producto = p_prod.start()
        self.Producto.DoesNotExist = type("DoesNotExist", (Exception,), {})
        self.Producto.objects.select_related.return_value.get.side_effect = lambda pk: self.productos[pk]
        mock.patch.object(services, "validar_producto_vendible").start()

        self.detalle = SimpleNamespace(
            pk=50, producto_id=1, producto=menu, cantidad=2,
            precio_unitario=Decimal("14000"), observaciones="",
        )
        self.pedido = _pedido(total=Decimal("28000"), metodo_pago=None, metodo_pago_id=None, observaciones="")
        self.pedido.get_estado_display = lambda: "Recibido"
        self.pedido.detalles = mock.Mock()
        self.pedido.detalles.select_related.return_value = [self.detalle]
        p_pedido = mock.patch.object(services, "Pedido")
        self.Pedido = p_pedido.start()
        self.Pedido.Estado = E
        self.Pedido.objects.select_for_update.return_value.select_related.return_value.get.return_value = self.pedido

        p_det = mock.patch.object(services, "DetallePedido")
        self.DetallePedido = p_det.start()
        self.DetallePedido.side_effect = lambda **kw: SimpleNamespace(**kw)
        self.pagado = mock.patch.object(services, "monto_pagado_pedido", return_value=Decimal("0")).start()
        self.en_cuenta = mock.patch.object(services, "tiene_conversion_a_cuenta", return_value=False).start()
        self.cargo = mock.patch.object(services, "crear_cargo").start()
        self.abono = mock.patch.object(services, "crear_abono").start()
        self.notificar = mock.patch.object(services, "_notificar_tras_commit").start()
        self.addCleanup(mock.patch.stopall)

    def editar(self, items, **kw):
        return services.editar_pedido.__wrapped__(self.pedido, items=items, **kw)

    def nuevos(self):
        return self.DetallePedido.objects.bulk_create.call_args.args[0]

    def test_bloquea_solo_la_fila_del_pedido(self):
        # Caso real del 10 nov: FOR UPDATE con el medio de pago (nulable) en el JOIN
        # daba error 500 al guardar. Las pruebas con mocks no lo veían.
        self.editar([{"detalle_id": 50, "producto_id": 1, "cantidad": 2}])
        self.Pedido.objects.select_for_update.assert_called_once_with(of=("self",))

    def test_agregar_un_producto_suma_al_total_y_lo_vendido_conserva_su_precio(self):
        pedido = self.editar([
            {"detalle_id": 50, "producto_id": 1, "cantidad": 2},
            {"producto_id": 2, "cantidad": 1},
        ])
        self.assertEqual(pedido.total, Decimal("31000"))  # 2 × 14.000 (precio vendido) + 3.000
        self.assertEqual([(d.producto.id, d.subtotal) for d in self.nuevos()], [(2, Decimal("3000"))])
        self.assertEqual(pedido.cambios, ["+1 Jugo"])
        self.assertIn("✏️ Editado: +1 Jugo", pedido.observaciones)
        self.notificar.assert_called_once()

    def test_la_adicion_se_suma_a_lo_nuevo_y_lo_vendido_conserva_su_precio(self):
        self.productos[3] = SimpleNamespace(id=3, nombre="Adición huevo caldo", precio=Decimal("1000"))
        pedido = self.editar([
            # Ya vendida: aunque llegue con la adición, su precio no cambia.
            {"detalle_id": 50, "producto_id": 1, "cantidad": 2, "adicion_id": 3},
            {"producto_id": 2, "cantidad": 1, "observaciones": "con huevo", "adicion_id": 3},
        ])
        self.assertEqual([(d.precio_unitario, d.subtotal) for d in self.nuevos()], [(Decimal("4000"), Decimal("4000"))])
        self.assertEqual(pedido.total, Decimal("32000"))  # 2 × 14.000 + (3.000 + 1.000)

    def test_quitar_una_linea_la_borra_y_baja_el_total(self):
        pedido = self.editar([{"producto_id": 2, "cantidad": 1}])
        self.DetallePedido.objects.filter.assert_called_once_with(pk__in={50})
        self.DetallePedido.objects.filter.return_value.delete.assert_called_once()
        self.assertEqual(pedido.total, Decimal("3000"))
        self.assertEqual(pedido.cambios, ["−2 Menú 1", "+1 Jugo"])

    def test_cambiar_la_cantidad_actualiza_la_linea(self):
        pedido = self.editar([{"detalle_id": 50, "producto_id": 1, "cantidad": 3}])
        self.assertEqual(self.detalle.cantidad, 3)
        self.assertEqual(self.detalle.subtotal, Decimal("42000"))
        self.DetallePedido.objects.bulk_update.assert_called_once()
        self.assertEqual(pedido.total, Decimal("42000"))

    def test_un_pedido_que_ya_salio_no_se_edita(self):
        for estado in (E.LISTO, E.ENTREGADO, E.CANCELADO):
            self.pedido.estado = estado
            with self.subTest(estado=estado), self.assertRaises(ValidationError):
                self.editar([{"detalle_id": 50, "producto_id": 1, "cantidad": 1}])
        self.pedido.save.assert_not_called()

    def test_sin_productos_lanza_error(self):
        with self.assertRaises(ValidationError):
            self.editar([])

    def test_el_total_no_puede_quedar_por_debajo_de_lo_pagado(self):
        self.pagado.return_value = Decimal("28000")
        with self.assertRaises(ValidationError):
            self.editar([{"detalle_id": 50, "producto_id": 1, "cantidad": 1}])
        self.pedido.save.assert_not_called()

    def test_una_linea_de_otro_pedido_lanza_error(self):
        with self.assertRaises(ValidationError):
            self.editar([{"detalle_id": 999, "producto_id": 1, "cantidad": 1}])

    def test_pedido_en_cuenta_que_sube_carga_la_diferencia(self):
        self.en_cuenta.return_value = True
        self.editar([{"detalle_id": 50, "producto_id": 1, "cantidad": 2}, {"producto_id": 2, "cantidad": 1}])
        self.assertEqual(self.cargo.call_args.kwargs["valor"], Decimal("3000"))
        self.abono.assert_not_called()

    def test_pedido_en_cuenta_que_baja_abona_la_diferencia_sin_pasar_del_saldo(self):
        self.en_cuenta.return_value = True
        self.cliente.saldo_pendiente = Decimal("5000")
        self.editar([{"detalle_id": 50, "producto_id": 1, "cantidad": 1}])  # baja 14.000
        self.assertEqual(self.abono.call_args.kwargs["valor"], Decimal("5000"))
        self.cargo.assert_not_called()

    def test_cambiar_el_medio_de_pago_queda_en_la_nota(self):
        efectivo = SimpleNamespace(pk=1, nombre="Efectivo", estado="activo")
        pedido = self.editar([{"detalle_id": 50, "producto_id": 1, "cantidad": 2}], metodo_pago=efectivo)
        self.assertIs(pedido.metodo_pago, efectivo)
        self.assertEqual(pedido.cambios, ["pago: Efectivo"])

    def test_medio_de_pago_inactivo_lanza_error(self):
        inactivo = SimpleNamespace(pk=9, nombre="Viejo", estado="inactivo")
        with self.assertRaises(ValidationError):
            self.editar([{"detalle_id": 50, "producto_id": 1, "cantidad": 2}], metodo_pago=inactivo)

    def test_el_billete_anotado_se_recalcula_con_el_total_nuevo(self):
        efectivo = SimpleNamespace(pk=1, nombre="Efectivo", estado="activo")
        self.pedido.metodo_pago, self.pedido.metodo_pago_id = efectivo, 1
        self.pedido.observaciones = "Pedido tomado por el bot. 💵 Paga con $50.000 → llevar $22.000 de vueltas."
        pedido = self.editar([{"detalle_id": 50, "producto_id": 1, "cantidad": 2}, {"producto_id": 2, "cantidad": 1}])
        self.assertIn("llevar $19.000 de vueltas", pedido.observaciones)
        self.assertNotIn("$22.000", pedido.observaciones)

    def test_el_pago_dividido_se_reparte_con_el_total_nuevo(self):
        self.pedido.observaciones = "💳 Paga $10.000 por Nequi y $18.000 por Efectivo."
        pedido = self.editar([{"detalle_id": 50, "producto_id": 1, "cantidad": 2}, {"producto_id": 2, "cantidad": 1}])
        self.assertIn("💳 Paga $10.000 por Nequi y $21.000 por Efectivo.", pedido.observaciones)
