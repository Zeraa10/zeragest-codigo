"""
Pruebas del módulo Pagos.

Las tablas de negocio son managed=False y no existen en la base de pruebas,
así que el servicio se prueba con SimpleTestCase y mocks del ORM. El flujo
completo contra la base real lo cubre testeo/sistema.py.
"""
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase

from apps.clientes.models import Cliente
from apps.pagos import services


def _cliente(**kw):
    datos = {
        "pk": 1,
        "estado": Cliente.Estado.ACTIVO,
        "cuenta_acumulada_activa": True,
        "saldo_pendiente": Decimal("0"),
    }
    datos.update(kw)
    return SimpleNamespace(**datos)


class RegistrarSaldoInicialTests(SimpleTestCase):
    def setUp(self):
        self.hoy = date.today()
        self.cliente = _cliente()

        p_cliente = mock.patch.object(services, "Cliente")
        self.Cliente = p_cliente.start()
        self.Cliente.Estado = Cliente.Estado
        self.Cliente.objects.select_for_update.return_value.get.return_value = self.cliente

        p_saldos = mock.patch.object(services, "saldos_iniciales")
        self.saldos = p_saldos.start()
        self.saldos.return_value.filter.return_value.exists.return_value = False

        p_cargo = mock.patch.object(services, "crear_cargo")
        self.crear_cargo = p_cargo.start()

        self.addCleanup(mock.patch.stopall)

    def registrar(self, **kw):
        datos = {"cliente": self.cliente, "valor": Decimal("85000"), "fecha_corte": self.hoy}
        datos.update(kw)
        return services.registrar_saldo_inicial.__wrapped__(**datos)

    def test_crea_un_cargo_sin_pedido_con_el_texto_de_saldo_inicial(self):
        self.registrar(observaciones="apto 301")
        self.crear_cargo.assert_called_once()
        kwargs = self.crear_cargo.call_args.kwargs
        self.assertIsNone(kwargs["pedido"])
        self.assertEqual(kwargs["valor"], Decimal("85000"))
        self.assertTrue(kwargs["observaciones"].startswith(services.PREFIJO_SALDO_INICIAL))
        self.assertIn(self.hoy.strftime("%d/%m/%Y"), kwargs["observaciones"])
        self.assertIn("apto 301", kwargs["observaciones"])

    def test_valor_cero_lanza_error(self):
        with self.assertRaises(ValidationError):
            self.registrar(valor=Decimal("0"))
        self.crear_cargo.assert_not_called()

    def test_fecha_de_corte_futura_lanza_error(self):
        with self.assertRaises(ValidationError):
            self.registrar(fecha_corte=self.hoy + timedelta(days=1))
        self.crear_cargo.assert_not_called()

    def test_cliente_sin_cuenta_acumulada_lanza_error(self):
        self.cliente.cuenta_acumulada_activa = False
        with self.assertRaises(ValidationError):
            self.registrar()
        self.crear_cargo.assert_not_called()

    def test_cliente_inactivo_lanza_error(self):
        self.cliente.estado = Cliente.Estado.INACTIVO
        with self.assertRaises(ValidationError):
            self.registrar()
        self.crear_cargo.assert_not_called()

    def test_no_se_carga_dos_veces_al_mismo_cliente(self):
        self.saldos.return_value.filter.return_value.exists.return_value = True
        with self.assertRaises(ValidationError):
            self.registrar()
        self.crear_cargo.assert_not_called()


class RegistrarPagoPedidoTests(SimpleTestCase):
    """Un pago nunca supera el saldo del pedido ni va a un pedido cancelado."""

    def setUp(self):
        from apps.pedidos.models import Pedido

        self.pedido = SimpleNamespace(pk=5, estado=Pedido.Estado.RECIBIDO, cliente_id=1)
        p_pedido = mock.patch.object(services, "Pedido")
        self.Pedido = p_pedido.start()
        self.Pedido.Estado = Pedido.Estado
        self.Pedido.objects.select_for_update.return_value.get.return_value = self.pedido
        self.saldo = mock.patch.object(services, "saldo_pedido", return_value=Decimal("20000")).start()
        self.convertido = mock.patch.object(services, "tiene_conversion_a_cuenta", return_value=False).start()
        mock.patch.object(services, "Cliente").start()
        self.Pago = mock.patch.object(services, "Pago").start()
        self.addCleanup(mock.patch.stopall)

    def pagar(self, valor):
        return services.registrar_pago_pedido.__wrapped__(
            pedido=self.pedido, metodo_pago=object(), valor=Decimal(valor)
        )

    def test_pago_parcial_y_exacto_se_registran(self):
        self.pagar("5000")
        self.pagar("20000")
        self.assertEqual(self.Pago.objects.create.call_count, 2)

    def test_sobrepago_lanza_error(self):
        with self.assertRaises(ValidationError):
            self.pagar("20001")
        self.Pago.objects.create.assert_not_called()

    def test_valor_cero_lanza_error(self):
        with self.assertRaises(ValidationError):
            self.pagar("0")

    def test_pedido_cancelado_no_recibe_pagos(self):
        self.pedido.estado = services.Pedido.Estado.CANCELADO
        with self.assertRaises(ValidationError):
            self.pagar("1000")

    def test_si_el_faltante_ya_paso_a_cuenta_se_rechaza(self):
        self.convertido.return_value = True
        with self.assertRaises(ValidationError):
            self.pagar("1000")


class RegistrarAbonoCuentaTests(SimpleTestCase):
    def setUp(self):
        self.cliente = _cliente(saldo_pendiente=Decimal("30000"))
        p_cliente = mock.patch.object(services, "Cliente")
        self.Cliente = p_cliente.start()
        self.Cliente.objects.select_for_update.return_value.get.return_value = self.cliente
        self.Pago = mock.patch.object(services, "Pago").start()
        self.crear_abono = mock.patch.object(services, "crear_abono").start()
        # Sin base de datos: el aviso por WhatsApp (on_commit) se ejecuta al momento.
        self.on_commit = mock.patch.object(
            services.transaction, "on_commit", side_effect=lambda funcion: funcion()
        ).start()
        self.avisar = mock.patch.object(services, "_avisar_abono_por_whatsapp").start()
        self.addCleanup(mock.patch.stopall)

    def abonar(self, valor, **kw):
        return services.registrar_abono_cuenta.__wrapped__(
            cliente=self.cliente, metodo_pago=object(), valor=Decimal(valor), **kw
        )

    def test_abono_crea_pago_sin_pedido_y_movimiento(self):
        self.abonar("10000")
        self.assertIsNone(self.Pago.objects.create.call_args.kwargs["pedido"])
        self.crear_abono.assert_called_once()

    def test_abono_le_avisa_al_cliente_su_saldo(self):
        self.abonar("10000")
        self.avisar.assert_called_once_with(self.cliente.pk, Decimal("10000"))

    def test_abono_sin_aviso_cuando_quien_llama_ya_avisa(self):
        self.abonar("10000", avisar_cliente=False)
        self.avisar.assert_not_called()

    def test_abono_mayor_al_saldo_lanza_error(self):
        with self.assertRaises(ValidationError):
            self.abonar("30001")
        self.Pago.objects.create.assert_not_called()

    def test_cliente_sin_cuenta_acumulada_lanza_error(self):
        self.cliente.cuenta_acumulada_activa = False
        with self.assertRaises(ValidationError):
            self.abonar("1000")


class CierreCajaTests(SimpleTestCase):
    """Funciones puras del cierre de caja (apps/pagos/caja.py)."""

    def test_reconoce_el_efectivo_sin_importar_mayusculas_ni_tildes(self):
        from apps.pagos.caja import es_metodo_efectivo

        for nombre in ("Efectivo", "EFECTIVO", " efectivo ", "Éfectivo"):
            self.assertTrue(es_metodo_efectivo(nombre), nombre)
        for nombre in ("Nequi", "Transferencia", ""):
            self.assertFalse(es_metodo_efectivo(nombre), nombre)

    def test_agrupa_por_metodo_y_ordena_de_mayor_a_menor(self):
        from apps.pagos.caja import agrupar_por_metodo
        from apps.pagos.models import Pago

        filas = [
            {"metodo_pago_id": 1, "metodo_pago__nombre": "Nequi", "tipo": Pago.Tipo.PAGO_PEDIDO, "n": 2, "total": Decimal("20000")},
            {"metodo_pago_id": 2, "metodo_pago__nombre": "Efectivo", "tipo": Pago.Tipo.PAGO_PEDIDO, "n": 3, "total": Decimal("30000")},
            {"metodo_pago_id": 2, "metodo_pago__nombre": "Efectivo", "tipo": Pago.Tipo.ABONO_CUENTA, "n": 1, "total": Decimal("5000")},
        ]
        metodos = agrupar_por_metodo(filas)
        self.assertEqual([m["nombre"] for m in metodos], ["Efectivo", "Nequi"])
        efectivo = metodos[0]
        self.assertEqual((efectivo["pedidos"], efectivo["abonos"], efectivo["total"], efectivo["n"]),
                         (Decimal("30000"), Decimal("5000"), Decimal("35000"), 4))
        self.assertTrue(efectivo["es_efectivo"])
        self.assertFalse(metodos[1]["es_efectivo"])

    def test_sin_pagos_no_hay_metodos(self):
        from apps.pagos.caja import agrupar_por_metodo

        self.assertEqual(agrupar_por_metodo([]), [])

    def test_las_transferencias_se_suman_a_la_cuenta_nequi(self):
        from apps.pagos.caja import marcar_cuenta_nequi

        metodos = [
            {"nombre": "Efectivo", "total": Decimal("30000")},
            {"nombre": "Nequi", "total": Decimal("20000")},
            {"nombre": "Transferencia", "total": Decimal("14000")},
        ]
        self.assertEqual(marcar_cuenta_nequi(metodos), Decimal("34000"))
        efectivo, nequi, transferencia = metodos
        self.assertEqual(nequi["en_cuenta"], Decimal("34000"))
        self.assertEqual(nequi["transferencias"], Decimal("14000"))
        self.assertEqual(nequi["total"], Decimal("20000"))  # lo pagado por Nequi no cambia
        self.assertTrue(transferencia["llega_a_nequi"])
        self.assertFalse(efectivo["llega_a_nequi"])
        self.assertNotIn("en_cuenta", efectivo)

    def test_sin_transferencias_nequi_queda_igual(self):
        from apps.pagos.caja import marcar_cuenta_nequi

        metodos = [{"nombre": "nequi", "total": Decimal("20000")}]
        self.assertEqual(marcar_cuenta_nequi(metodos), Decimal("20000"))
        self.assertEqual(metodos[0]["transferencias"], Decimal("0"))

    def test_los_gastos_se_restan_del_medio_con_que_se_pagaron(self):
        from apps.pagos.caja import marcar_cuenta_nequi, repartir_gastos

        metodos = [
            {"id": 1, "nombre": "Efectivo", "total": Decimal("80000"), "es_efectivo": True},
            {"id": 2, "nombre": "Nequi", "total": Decimal("50000"), "es_efectivo": False},
            {"id": 4, "nombre": "Transferencia", "total": Decimal("14000"), "es_efectivo": False},
        ]
        filas_gastos = [
            {"metodo_pago_id": 1, "metodo_pago__nombre": "Efectivo", "n": 2, "total": Decimal("30000")},
            {"metodo_pago_id": 2, "metodo_pago__nombre": "Nequi", "n": 1, "total": Decimal("20000")},
            # Medio que ese día no tuvo ingresos: se agrega su fila.
            {"metodo_pago_id": 3, "metodo_pago__nombre": "Daviplata", "n": 1, "total": Decimal("5000")},
            # Gastos de antes de guardar el medio.
            {"metodo_pago_id": None, "metodo_pago__nombre": None, "n": 3, "total": Decimal("9000")},
        ]
        sin_medio, sin_medio_n = repartir_gastos(metodos, filas_gastos)
        self.assertEqual((sin_medio, sin_medio_n), (Decimal("9000"), 3))
        netos = {m["nombre"]: (m["gastos"], m["neto"]) for m in metodos}
        self.assertEqual(netos["Efectivo"], (Decimal("30000"), Decimal("50000")))
        self.assertEqual(netos["Nequi"], (Decimal("20000"), Decimal("30000")))
        self.assertEqual(netos["Transferencia"], (Decimal("0"), Decimal("14000")))
        self.assertEqual(netos["Daviplata"], (Decimal("5000"), Decimal("-5000")))
        # En la app de Nequi: lo que queda de Nequi + las transferencias.
        self.assertEqual(marcar_cuenta_nequi(metodos), Decimal("44000"))

    def test_sin_medio_nequi_las_transferencias_no_se_marcan(self):
        from apps.pagos.caja import marcar_cuenta_nequi

        metodos = [{"nombre": "Transferencia", "total": Decimal("14000")}]
        self.assertIsNone(marcar_cuenta_nequi(metodos))
        self.assertFalse(metodos[0]["llega_a_nequi"])


class VueltasTests(SimpleTestCase):
    """Billete recibido y vueltas en los pagos en efectivo."""

    efectivo = SimpleNamespace(nombre="Efectivo")
    nequi = SimpleNamespace(nombre="Nequi")

    def test_nota_y_lectura_de_vueltas(self):
        from apps.pagos.caja import leer_recibido, nota_recibido

        nota = nota_recibido(recibido=Decimal("50000"), valor=Decimal("32000"))
        self.assertEqual(nota, "Recibió $50.000 · vueltas $18.000")
        self.assertEqual(leer_recibido(f"{nota}. Domicilio torre 2"), (Decimal("50000"), Decimal("18000")))
        self.assertIsNone(leer_recibido("pagó por Nequi"))
        self.assertIsNone(leer_recibido(None))

    def test_observaciones_con_recibido_solo_en_efectivo(self):
        from apps.pagos.caja import observaciones_con_recibido

        obs = observaciones_con_recibido(
            "Torre 2", metodo_pago=self.efectivo, recibido=Decimal("20000"), valor=Decimal("15000")
        )
        self.assertEqual(obs, "Recibió $20.000 · vueltas $5.000. Torre 2")
        # En Nequi o sin billete no se anota nada.
        self.assertEqual(observaciones_con_recibido(
            "x", metodo_pago=self.nequi, recibido=Decimal("20000"), valor=Decimal("15000")
        ), "x")
        self.assertEqual(observaciones_con_recibido(
            "", metodo_pago=self.efectivo, recibido=None, valor=Decimal("15000")
        ), "")

    def test_billete_menor_que_el_valor_lanza_error(self):
        from apps.pagos.caja import observaciones_con_recibido

        with self.assertRaises(ValidationError):
            observaciones_con_recibido(
                "", metodo_pago=self.efectivo, recibido=Decimal("10000"), valor=Decimal("15000")
            )

    def test_billete_del_pedido_del_bot(self):
        from apps.pagos.caja import billete_de_pedido

        pedido = SimpleNamespace(
            observaciones="Pedido tomado por el bot de WhatsApp. 💵 Paga con $50.000 → llevar $18.000 de vueltas."
        )
        self.assertEqual(billete_de_pedido(pedido), Decimal("50000"))
        self.assertIsNone(billete_de_pedido(SimpleNamespace(observaciones="")))

    def test_cuadrar_reparte_lo_que_falta_de_un_pago_dividido(self):
        from apps.pagos.caja import cuadrar_ventas

        pedido = {
            "pk": 1, "total": Decimal("18000"), "metodo_pago_id": 2, "metodo_pago__nombre": "Daviplata",
            "partes": [(2, "Daviplata", Decimal("17000")), (1, "Efectivo", Decimal("1000"))],
        }
        filas, _, sin_pagar = cuadrar_ventas(pedidos=[pedido], pagos=[], cargos={})
        por_medio = {f["nombre"]: f["sin_pagar"] for f in filas}
        self.assertEqual(sin_pagar, Decimal("18000"))
        self.assertEqual(por_medio, {"Daviplata": Decimal("17000"), "Efectivo": Decimal("1000")})

        pagos = [{"pedido_id": 1, "metodo_pago_id": 2, "metodo_pago__nombre": "Daviplata", "total": Decimal("17000")}]
        filas, _, sin_pagar = cuadrar_ventas(pedidos=[pedido], pagos=pagos, cargos={})
        por_medio = {f["nombre"]: f["sin_pagar"] for f in filas}
        self.assertEqual(sin_pagar, Decimal("1000"))
        self.assertEqual(por_medio["Efectivo"], Decimal("1000"))
        self.assertEqual(por_medio["Daviplata"], Decimal("0"))

    def test_lee_y_reemplaza_la_nota_de_pago_dividido(self):
        from apps.pagos.caja import leer_pago_dividido, nota_con_pago_dividido

        nota = nota_con_pago_dividido(
            "Bot. 💵 Paga con $50.000 → llevar $32.000 de vueltas.",
            [("Nequi", Decimal("17000")), ("Efectivo", Decimal("1000"))],
        )
        self.assertNotIn("vueltas", nota)
        self.assertEqual(leer_pago_dividido(nota), [("Nequi", Decimal("17000")), ("Efectivo", Decimal("1000"))])
        otra = nota_con_pago_dividido(nota, [("Nequi", Decimal("10000")), ("Efectivo", Decimal("8000"))])
        self.assertEqual(otra.count("💳"), 1)
        self.assertIsNone(leer_pago_dividido("Pedido tomado por el bot."))

    def test_calcular_cuadre(self):
        from apps.pagos.caja import calcular_cuadre

        esperado, diferencia = calcular_cuadre(
            base=Decimal("50000"), gastos_base=Decimal("20000"), efectivo=Decimal("120000"),
            vueltas_pendientes=Decimal("0"), contado=Decimal("145000"),
        )
        self.assertEqual(esperado, Decimal("150000"))
        self.assertEqual(diferencia, Decimal("-5000"))


class CuadreDelCierreNuevoTests(SimpleTestCase):
    """El ejemplo con el que se validó el método: vendido $300.000, base
    $100.000, $5.000 sacados de la base, abono viejo de $20.000 y $10.000 de vueltas."""

    def _pedido(self, pk, total, medio=None, nombre=None):
        return {"pk": pk, "total": Decimal(total), "metodo_pago_id": medio, "metodo_pago__nombre": nombre}

    def _pago(self, pedido, medio, nombre, total):
        return {"pedido_id": pedido, "metodo_pago_id": medio, "metodo_pago__nombre": nombre, "total": Decimal(total)}

    def _ventas(self):
        from apps.pagos.caja import cuadrar_ventas

        return cuadrar_ventas(
            pedidos=[
                self._pedido(1, "120000", 1, "Efectivo"),
                self._pedido(2, "25000", 1, "Efectivo"),
                self._pedido(3, "70000", 2, "Nequi"),
                self._pedido(4, "35000", 3, "Transferencia"),
                self._pedido(5, "50000", 2, "Nequi"),
            ],
            pagos=[
                self._pago(1, 1, "Efectivo", "120000"),
                self._pago(3, 2, "Nequi", "70000"),
                self._pago(4, 3, "Transferencia", "20000"),
            ],
            cargos={5: Decimal("50000")},
        )

    def test_lo_vendido_queda_explicado_por_medio(self):
        filas, a_cuenta, sin_pagar = self._ventas()
        por_nombre = {f["nombre"]: f for f in filas}
        self.assertEqual(
            (por_nombre["Efectivo"]["debio"], por_nombre["Efectivo"]["entro"], por_nombre["Efectivo"]["sin_pagar"]),
            (Decimal("145000"), Decimal("120000"), Decimal("25000")),
        )
        # Las transferencias van dentro de Nequi.
        self.assertNotIn("Transferencia", por_nombre)
        self.assertEqual(
            (por_nombre["Nequi"]["debio"], por_nombre["Nequi"]["entro"], por_nombre["Nequi"]["sin_pagar"],
             por_nombre["Nequi"]["transferencias"]),
            (Decimal("105000"), Decimal("90000"), Decimal("15000"), Decimal("35000")),
        )
        self.assertEqual((a_cuenta, sin_pagar), (Decimal("50000"), Decimal("40000")))

    def test_vendido_es_lo_que_entro_mas_cuenta_mas_lo_que_no_pagaron(self):
        filas, a_cuenta, sin_pagar = self._ventas()
        self.assertEqual(sum(f["entro"] for f in filas) + a_cuenta + sin_pagar, Decimal("300000"))

    def test_la_caja_da_cero_con_el_conteo_correcto(self):
        from apps.pagos.caja import calcular_cuadre

        esperado, diferencia = calcular_cuadre(
            base=Decimal("100000"), gastos_base=Decimal("5000"),
            efectivo=Decimal("140000"),  # 120.000 de ventas + 20.000 del abono
            vueltas_pendientes=Decimal("10000"), contado=Decimal("245000"),
        )
        self.assertEqual(esperado, Decimal("245000"))
        self.assertEqual(diferencia, Decimal("0"))

    def test_un_faltante_real_queda_a_la_vista(self):
        from apps.pagos.caja import calcular_cuadre

        _esperado, diferencia = calcular_cuadre(
            base=Decimal("100000"), gastos_base=Decimal("0"), efectivo=Decimal("140000"),
            vueltas_pendientes=Decimal("0"), contado=Decimal("230000"),
        )
        self.assertEqual(diferencia, Decimal("-10000"))

    def test_para_retirar_deja_la_base_y_las_vueltas(self):
        from apps.pagos.models import CierreCaja

        cierre = CierreCaja(contado=Decimal("245000"), deja_base=Decimal("100000"), vueltas_pendientes=Decimal("10000"))
        self.assertEqual(cierre.retirar, Decimal("135000"))
        cierre.contado = Decimal("105000")
        self.assertEqual(cierre.retirar, Decimal("0"))

    def test_lo_que_no_tiene_medio_acordado_tiene_su_fila(self):
        from apps.pagos.caja import cuadrar_ventas

        filas, _cuenta, sin_pagar = cuadrar_ventas(
            pedidos=[self._pedido(1, "20000")], pagos=[], cargos={},
        )
        self.assertTrue(filas[0]["sin_medio"])
        self.assertEqual(sin_pagar, Decimal("20000"))

    def test_si_acordo_nequi_y_pago_en_efectivo_cuenta_donde_entro(self):
        from apps.pagos.caja import cuadrar_ventas

        filas, _cuenta, sin_pagar = cuadrar_ventas(
            pedidos=[self._pedido(1, "20000", 2, "Nequi")],
            pagos=[self._pago(1, 1, "Efectivo", "20000")], cargos={},
        )
        self.assertEqual([f["nombre"] for f in filas], ["Efectivo"])
        self.assertEqual(sin_pagar, Decimal("0"))

    def test_los_dias_antes_del_corte_son_del_metodo_anterior(self):
        from apps.pagos.caja import es_cierre_anterior

        self.assertTrue(es_cierre_anterior(date(2026, 11, 5)))
        self.assertFalse(es_cierre_anterior(date(2026, 11, 6)))


class GuardarCierreTests(TestCase):
    """`guardar_cierre` sobre la tabla de soporte pagos_cierre_caja; el
    resumen del día (tablas de negocio) va simulado."""

    def setUp(self):
        corte = mock.patch("apps.pagos.caja.INICIO_CIERRE_NUEVO", date(2020, 1, 1))
        corte.start()
        self.addCleanup(corte.stop)
        self.resumen = mock.patch("apps.pagos.caja.resumen_caja", return_value={
            "efectivo": Decimal("120000"),
            "vueltas": Decimal("18000"),
            "total_ingresos": Decimal("200000"),
            "vendido": Decimal("230000"),
            "a_cuenta": Decimal("10000"),
            "sin_pagar": Decimal("20000"),
            "otros_cobros": Decimal("0"),
            "gastos_base": Decimal("20000"),
            "vueltas_pendientes": Decimal("0"),
            "filas_ventas": [
                {"nombre": "Efectivo", "es_efectivo": True, "debio": Decimal("120000"), "entro": Decimal("120000"),
                 "sin_pagar": Decimal("0"), "transferencias": Decimal("0")},
                {"nombre": "Nequi", "es_efectivo": False, "debio": Decimal("100000"), "entro": Decimal("80000"),
                 "sin_pagar": Decimal("20000"), "transferencias": Decimal("0")},
            ],
        })
        self.resumen.start()
        self.addCleanup(self.resumen.stop)

    def guardar(self, **kw):
        from apps.pagos.caja import guardar_cierre

        datos = {
            "dia": date.today(), "base": Decimal("50000"),
            "contado": Decimal("150000"), "deja_base": Decimal("50000"),
        }
        datos.update(kw)
        return guardar_cierre(**datos)

    def test_guarda_el_cuadre_y_lo_de_cada_medio(self):
        cierre = self.guardar()
        self.assertEqual(cierre.esperado, Decimal("150000"))
        self.assertEqual(cierre.diferencia, Decimal("0"))
        self.assertEqual(cierre.retirar, Decimal("100000"))
        self.assertEqual(cierre.vueltas, Decimal("18000"))
        self.assertEqual([m["nombre"] for m in cierre.detalle], ["Efectivo", "Nequi"])
        self.assertEqual(cierre.detalle[1]["debio"], "100000")
        self.assertEqual(cierre.detalle[1]["sin_pagar"], "20000")
        self.assertEqual(cierre.metodo, "nuevo")
        self.assertEqual((cierre.vendido, cierre.a_cuenta, cierre.sin_pagar),
                         (Decimal("230000"), Decimal("10000"), Decimal("20000")))

    def test_la_base_puede_ser_distinta_a_la_que_quedo_ayer(self):
        from apps.pagos.models import CierreCaja

        ayer = date.today() - timedelta(days=1)
        CierreCaja.objects.create(fecha=ayer, base=Decimal("100000"), deja_base=Decimal("100000"))
        cierre = self.guardar(base=Decimal("150000"), contado=Decimal("250000"), deja_base=Decimal("150000"))
        self.assertEqual(cierre.base, Decimal("150000"))
        # 150.000 de base - 20.000 de la base + 120.000 cobrados.
        self.assertEqual(cierre.esperado, Decimal("250000"))
        self.assertEqual(cierre.diferencia, Decimal("0"))

    def test_volver_a_guardar_actualiza_el_mismo_dia(self):
        from apps.pagos.models import CierreCaja

        self.guardar()
        cierre = self.guardar(contado=Decimal("140000"))
        self.assertEqual(CierreCaja.objects.count(), 1)
        self.assertEqual(cierre.diferencia, Decimal("-10000"))

    def test_cada_negocio_guarda_su_propio_cierre_el_mismo_dia(self):
        from apps.pagos.models import CierreCaja
        from apps.pagos.negocios import RAPIDAS, RESTAURANTE

        self.guardar(contado=Decimal("150000"))
        self.guardar(contado=Decimal("40000"), base=Decimal("10000"), deja_base=Decimal("10000"), negocio=RAPIDAS)
        self.assertEqual(CierreCaja.objects.count(), 2)
        self.assertEqual(CierreCaja.objects.get(negocio=RESTAURANTE).contado, Decimal("150000"))
        self.assertEqual(CierreCaja.objects.get(negocio=RAPIDAS).contado, Decimal("40000"))
        # Guardar otra vez actualiza el de ese negocio, no crea otro.
        self.guardar(contado=Decimal("41000"), base=Decimal("10000"), deja_base=Decimal("10000"), negocio=RAPIDAS)
        self.assertEqual(CierreCaja.objects.count(), 2)
        self.assertEqual(CierreCaja.objects.get(negocio=RAPIDAS).contado, Decimal("41000"))

    def test_la_base_y_el_mes_son_de_cada_negocio(self):
        from apps.pagos.caja import base_sugerida, resumen_mes
        from apps.pagos.negocios import RAPIDAS, RESTAURANTE

        ayer = date.today() - timedelta(days=1)
        self.guardar(dia=ayer, deja_base=Decimal("50000"))
        self.guardar(dia=ayer, base=Decimal("10000"), contado=Decimal("20000"), deja_base=Decimal("15000"), negocio=RAPIDAS)
        self.assertEqual(base_sugerida(date.today(), RESTAURANTE), Decimal("50000"))
        self.assertEqual(base_sugerida(date.today(), RAPIDAS), Decimal("15000"))
        self.assertEqual(resumen_mes(ayer, RAPIDAS)["n"], 1)
        self.assertEqual(resumen_mes(ayer, RESTAURANTE)["n"], 1)

    def test_base_sugerida_es_la_que_quedo_el_dia_anterior(self):
        from apps.pagos.caja import base_sugerida

        ayer = date.today() - timedelta(days=1)
        self.guardar(dia=ayer, deja_base=Decimal("30000"))
        self.assertEqual(base_sugerida(date.today()), Decimal("30000"))
        self.assertIsNone(base_sugerida(ayer))

    def test_resumen_del_mes_suma_faltantes_y_sobrantes(self):
        from apps.pagos.caja import resumen_mes

        hoy = date.today()
        self.guardar(dia=hoy, contado=Decimal("145000"))  # faltan 5.000
        if hoy.day > 1:
            self.guardar(dia=hoy - timedelta(days=1), contado=Decimal("152000"))  # sobran 2.000
        mes = resumen_mes(hoy)
        self.assertEqual(mes["faltantes"], Decimal("5000"))
        if hoy.day > 1:
            self.assertEqual(mes["sobrantes"], Decimal("2000"))

    def test_errores_de_validacion(self):
        with self.assertRaises(ValidationError):
            self.guardar(dia=date.today() + timedelta(days=1))
        with self.assertRaises(ValidationError):
            self.guardar(contado=Decimal("-1"))
        with self.assertRaises(ValidationError):
            self.guardar(deja_base=Decimal("200000"))

    def test_cierre_desactualizado_si_entran_pagos(self):
        from apps.pagos.caja import cierre_desactualizado

        cierre = self.guardar()
        igual = {
            "efectivo": Decimal("120000"), "total_ingresos": Decimal("200000"),
            "gastos_base": Decimal("20000"), "vueltas_pendientes": Decimal("0"),
        }
        self.assertFalse(cierre_desactualizado(cierre, igual))
        self.assertTrue(cierre_desactualizado(cierre, {**igual, "efectivo": Decimal("130000"), "total_ingresos": Decimal("210000")}))
        # Un gasto de la base registrado después también cambia el cuadre.
        self.assertTrue(cierre_desactualizado(cierre, {**igual, "gastos_base": Decimal("25000")}))
        self.assertTrue(cierre_desactualizado(cierre, {**igual, "vueltas_pendientes": Decimal("5000")}))

    def test_los_gastos_de_utilidad_no_tocan_la_caja(self):
        from apps.pagos.caja import resumen_caja

        resumen_caja.return_value = {**resumen_caja.return_value, "gastos_base": Decimal("0")}
        cierre = self.guardar(contado=Decimal("170000"))
        self.assertEqual(cierre.esperado, Decimal("170000"))
        self.assertEqual(cierre.diferencia, Decimal("0"))

    def test_las_vueltas_se_reservan_y_no_se_retiran(self):
        from apps.pagos.caja import resumen_caja

        resumen_caja.return_value = {**resumen_caja.return_value, "vueltas_pendientes": Decimal("10000")}
        cierre = self.guardar(contado=Decimal("160000"))
        self.assertEqual(cierre.esperado, Decimal("160000"))
        self.assertEqual(cierre.diferencia, Decimal("0"))
        self.assertEqual(cierre.retirar, Decimal("100000"))


class CorteAlCierreNuevoTests(TestCase):
    """El día del corte queda en cero sin perder la diferencia real."""

    dia = date(2026, 11, 5)

    def _cierre_anterior(self, **kw):
        from apps.pagos.models import CierreCaja

        datos = {
            "fecha": self.dia, "base": Decimal("100000"), "esperado": Decimal("240000"),
            "contado": Decimal("235000"), "diferencia": Decimal("-5000"), "deja_base": Decimal("100000"),
            "observaciones": "Faltó un billete",
        }
        datos.update(kw)
        return CierreCaja.objects.create(**datos)

    def test_deja_la_diferencia_en_cero_y_conserva_la_real(self):
        from apps.pagos.caja import forzar_cuadre

        self._cierre_anterior()
        cierre, cambio = forzar_cuadre(dia=self.dia)
        cierre.refresh_from_db()
        self.assertTrue(cambio)
        self.assertTrue(cierre.forzado)
        self.assertEqual(cierre.diferencia, Decimal("0"))
        self.assertEqual(cierre.diferencia_original, Decimal("-5000"))
        self.assertEqual((cierre.contado, cierre.esperado), (Decimal("235000"), Decimal("235000")))
        self.assertIn("Faltó un billete", cierre.observaciones)
        self.assertIn("Cuadre forzado", cierre.observaciones)

    def test_correrlo_dos_veces_no_pierde_la_diferencia_real(self):
        from apps.pagos.caja import forzar_cuadre

        self._cierre_anterior()
        forzar_cuadre(dia=self.dia)
        cierre, cambio = forzar_cuadre(dia=self.dia)
        self.assertFalse(cambio)
        self.assertEqual(cierre.diferencia_original, Decimal("-5000"))

    def test_sin_cierre_hay_que_indicar_lo_contado(self):
        from apps.pagos.caja import forzar_cuadre

        with self.assertRaises(ValidationError):
            forzar_cuadre(dia=self.dia)
        caja = {"efectivo": Decimal("50000"), "total_ingresos": Decimal("70000")}
        with mock.patch("apps.pagos.caja.resumen_caja", return_value=caja):
            cierre, _cambio = forzar_cuadre(
                dia=self.dia, contado=Decimal("150000"), base=Decimal("100000"), deja_base=Decimal("100000"),
            )
        self.assertEqual(cierre.efectivo, Decimal("50000"))
        self.assertEqual(cierre.total_ingresos, Decimal("70000"))
        self.assertEqual(cierre.diferencia, Decimal("0"))
        self.assertEqual(cierre.diferencia_original, Decimal("0"))
        self.assertEqual(cierre.retirar, Decimal("50000"))

    def test_solo_se_fuerzan_dias_antes_del_corte(self):
        from apps.pagos.caja import forzar_cuadre

        with self.assertRaises(ValidationError):
            forzar_cuadre(dia=date(2026, 11, 6), contado=Decimal("1"))

    def test_un_cierre_forzado_se_puede_actualizar_y_sigue_cuadrado(self):
        from apps.pagos.caja import forzar_cuadre, guardar_cierre
        from apps.pagos.models import CierreCaja

        previo = self._cierre_anterior()
        forzar_cuadre(dia=self.dia)
        caja = {
            "efectivo": Decimal("150000"), "vueltas": Decimal("0"),
            "total_ingresos": Decimal("150000"), "vendido": Decimal("150000"),
            "a_cuenta": Decimal("0"), "sin_pagar": Decimal("0"), "otros_cobros": Decimal("0"),
            "gastos_base": Decimal("20000"), "vueltas_pendientes": Decimal("0"), "filas_ventas": [],
        }
        with mock.patch("apps.pagos.caja.resumen_caja", return_value=caja):
            cierre = guardar_cierre(
                dia=self.dia, base=Decimal("100000"), contado=Decimal("225000"), deja_base=Decimal("100000"),
            )
        self.assertEqual(cierre.pk, previo.pk)
        self.assertTrue(cierre.forzado)
        self.assertEqual(cierre.metodo, CierreCaja.Metodo.ANTERIOR)
        self.assertEqual(cierre.diferencia, Decimal("0"))
        self.assertEqual(cierre.esperado, Decimal("225000"))
        self.assertEqual(cierre.diferencia_original, Decimal("-5000"))
        self.assertEqual(cierre.gastos_efectivo, Decimal("20000"))

    def test_un_cierre_forzado_avisa_si_entran_pagos_despues(self):
        from apps.pagos.caja import cierre_desactualizado, forzar_cuadre

        self._cierre_anterior(efectivo=Decimal("100"), total_ingresos=Decimal("100"))
        cierre, _cambio = forzar_cuadre(dia=self.dia)
        igual = {"efectivo": Decimal("100"), "total_ingresos": Decimal("100")}
        self.assertFalse(cierre_desactualizado(cierre, igual))
        self.assertTrue(cierre_desactualizado(cierre, {**igual, "efectivo": Decimal("200")}))

    def test_el_comando_sin_confirmar_no_cambia_nada(self):
        from apps.pagos.models import CierreCaja

        self._cierre_anterior()
        salida = StringIO()
        with mock.patch("apps.pagos.management.commands.forzar_cuadre_corte.ids_metodos_efectivo", return_value=[]):
            call_command("forzar_cuadre_corte", "--fecha", "2026-11-05", stdout=salida)
        self.assertIn("Vista previa", salida.getvalue())
        self.assertFalse(CierreCaja.objects.get(fecha=self.dia).forzado)

    def test_el_comando_con_confirmar_lo_aplica(self):
        from apps.pagos.models import CierreCaja

        self._cierre_anterior()
        with mock.patch("apps.pagos.management.commands.forzar_cuadre_corte.ids_metodos_efectivo", return_value=[]):
            call_command("forzar_cuadre_corte", "--fecha", "2026-11-05", "--confirmar", stdout=StringIO())
        self.assertTrue(CierreCaja.objects.get(fecha=self.dia).forzado)

    def test_el_comando_avisa_si_el_restaurante_no_cerro(self):
        with mock.patch("apps.pagos.management.commands.forzar_cuadre_corte.ids_metodos_efectivo", return_value=[]), \
             self.assertRaises(CommandError):
            call_command("forzar_cuadre_corte", "--fecha", "2026-11-05", stdout=StringIO())


class NegociosTests(SimpleTestCase):
    """Comidas rápidas de viernes a domingo y festivos: cuentas aparte."""

    def test_dias_de_comidas_rapidas(self):
        from apps.pagos.negocios import es_dia_de_rapidas

        self.assertFalse(es_dia_de_rapidas(date(2026, 11, 5)))  # jueves
        self.assertTrue(es_dia_de_rapidas(date(2026, 11, 6)))  # viernes
        self.assertTrue(es_dia_de_rapidas(date(2026, 11, 8)))  # domingo
        self.assertTrue(es_dia_de_rapidas(date(2026, 11, 16)))  # lunes festivo
        self.assertFalse(es_dia_de_rapidas(date(2026, 11, 9)))  # lunes normal

    def test_fin_de_semana_incluye_el_festivo_pegado(self):
        from apps.pagos.negocios import periodo_fin_de_semana

        # Miércoles: el último que pasó, con el lunes 2 de noviembre festivo.
        self.assertEqual(periodo_fin_de_semana(date(2026, 11, 4)), (date(2026, 10, 30), date(2026, 11, 2)))
        # Sin festivo: viernes a domingo, también estando en medio de él.
        self.assertEqual(periodo_fin_de_semana(date(2026, 11, 7)), (date(2026, 11, 6), date(2026, 11, 8)))

    def test_negocio_invalido_es_el_restaurante(self):
        from apps.pagos.negocios import RAPIDAS, RESTAURANTE, negocio_valido, otro_negocio

        self.assertEqual(negocio_valido("rapidas"), RAPIDAS)
        self.assertEqual(negocio_valido("otra cosa"), RESTAURANTE)
        self.assertEqual(negocio_valido(None), RESTAURANTE)
        self.assertEqual(otro_negocio(RAPIDAS), RESTAURANTE)


class ReglaDeNegocioEnLaConsultaTests(TestCase):
    """El SQL que arma la regla (la franja sí existe en la base de pruebas; las
    tablas de negocio no, así que se revisa la consulta sin ejecutarla)."""

    def test_comidas_rapidas_filtra_dias_y_horario(self):
        from apps.pagos.negocios import RAPIDAS, de_negocio
        from apps.pedidos.models import Pedido

        sql = str(de_negocio(Pedido.objects.all(), RAPIDAS, "pk").query)
        self.assertIn(" IN ", sql)
        self.assertIn("18:00", sql)

    def test_el_restaurante_conserva_los_abonos_sin_pedido(self):
        """`pedido_id` NULL (un abono) no debe perderse en el NOT IN."""
        from apps.pagos.models import Pago
        from apps.pagos.negocios import RESTAURANTE, de_negocio

        sql = str(de_negocio(Pago.objects.all(), RESTAURANTE).query)
        self.assertIn("NOT (", sql)
        self.assertIn("IS NOT NULL", sql)

    def test_sin_la_franja_todo_es_del_restaurante(self):
        from apps.pagos.negocios import q_pedido_rapidas
        from apps.whatsapp_bot.models import Franja

        Franja.objects.filter(clave="rapida").delete()
        self.assertEqual(q_pedido_rapidas().children, [("pk__in", [])])


class PantallaCierreCajaTests(TestCase):
    """La página del cierre: lo que debió llegar y el conteo del efectivo (el
    resumen del día va simulado)."""

    CAJA = {
        "metodos": [], "efectivo": Decimal("140000"), "gastos_base": Decimal("5000"),
        "gastos_base_lista": [{"pk": 1, "concepto": "Pan", "valor": Decimal("5000")}],
        "vueltas_pendientes": Decimal("10000"), "gastos_total": Decimal("35000"), "gastos_n": 2,
        "gastos_repartidos": Decimal("30000"), "quedo_libre": Decimal("175000"),
        "total_ingresos": Decimal("230000"), "total_pedidos": Decimal("210000"), "vendido": Decimal("300000"),
        "entro_ventas": Decimal("210000"), "a_cuenta": Decimal("50000"), "sin_pagar": Decimal("40000"),
        "otros_cobros": Decimal("20000"), "efectivo_otros": Decimal("20000"),
        "pedidos_n": 9, "por_cobrar": [], "por_cobrar_total": Decimal("0"), "pagos_digitales": [],
        "vueltas": Decimal("0"), "vueltas_n": 0, "debidas_hoy": Decimal("0"), "pagadas_hoy": Decimal("0"),
        "medio_efectivo": {"debio": Decimal("145000"), "entro": Decimal("120000"), "sin_pagar": Decimal("25000")},
        "medios": [{"nombre": "Nequi", "sin_medio": False, "debio": Decimal("105000"), "entro": Decimal("90000"),
                    "sin_pagar": Decimal("15000"), "transferencias": Decimal("35000")}],
    }

    def _pantalla(self, dia=None, **params):
        from django.urls import reverse

        from apps.notificaciones.models import Notificacion

        self.client.force_login(Usuario.objects.create_user(
            username="caja", password="x-Clave-123", rol=Usuario.Rol.ADMINISTRADOR
        ))
        corte = date.today() if dia is None else dia
        with mock.patch("apps.pagos.caja.INICIO_CIERRE_NUEVO", corte), \
             mock.patch("apps.pagos.views.resumen_caja", return_value=self.CAJA) as resumen, \
             mock.patch("apps.pagos.views.base_sugerida", return_value=Decimal("100000")) as base, \
             mock.patch.object(Notificacion, "objects"):
            resp = self.client.get(reverse("pagos:cierre_caja"), params)
        return resp, resumen, base

    def test_muestra_lo_que_debio_llegar_y_el_conteo(self):
        resp, _resumen, _base = self._pantalla()
        self.assertContains(resp, "Cuánto debe haber")
        self.assertContains(resp, "Cuenta el efectivo")
        self.assertContains(resp, "A cuenta acumulada")
        self.assertContains(resp, "No pagaron")
        self.assertContains(resp, "Vueltas por devolver")
        # Base 100.000 − 5.000 de la base + 140.000 cobrado + 10.000 de vueltas.
        self.assertEqual(resp.context["esperado_efectivo"], Decimal("245000"))
        self.assertNotContains(resp, 'name="gastos_efectivo"')

    def test_ya_no_pide_comparar_con_el_saldo_de_la_app(self):
        resp, _resumen, _base = self._pantalla()
        self.assertNotContains(resp, "Revisa que en cada app se vea ese valor")

    def test_la_base_de_manana_arranca_igual_a_la_de_hoy(self):
        resp, _resumen, _base = self._pantalla()
        self.assertEqual(resp.context["form"].initial["deja_base"], Decimal("100000"))

    def test_muestra_lo_que_quedo_libre(self):
        resp, _resumen, _base = self._pantalla()
        self.assertContains(resp, "Quedó libre")

    def test_la_pestana_de_comidas_rapidas_usa_su_propia_caja(self):
        resp, resumen, base = self._pantalla(negocio="rapidas")
        self.assertEqual(resumen.call_args.args[1], "rapidas")
        self.assertEqual(base.call_args.args[1], "rapidas")
        self.assertContains(resp, "Tu efectivo de comidas rápidas")
        self.assertContains(resp, 'name="negocio" value="rapidas"')

    def test_un_dia_anterior_al_corte_tambien_se_puede_actualizar(self):
        resp, _resumen, _base = self._pantalla(dia=date.today() + timedelta(days=1))
        self.assertTrue(resp.context["metodo_anterior"])
        self.assertContains(resp, "caja-cuadre__guardar")
        self.assertContains(resp, 'name="contado"')

    def test_la_base_se_puede_cambiar_y_se_avisa(self):
        resp, _resumen, _base = self._pantalla()
        self.assertContains(resp, 'name="base"')
        self.assertContains(resp, "cambia este valor")

    def test_sin_medio_acordado_es_una_linea_y_no_una_tarjeta(self):
        fila = {"nombre": "", "sin_medio": True, "entro": Decimal("0"), "sin_pagar": Decimal("18000")}
        with mock.patch.dict(self.CAJA, {"sin_medio": fila}):
            resp, _resumen, _base = self._pantalla()
        self.assertContains(resp, "caja-sin-medio")
        self.assertContains(resp, "Sin medio acordado")
        self.assertNotContains(resp, "❔")

    def test_sin_pedidos_sin_medio_no_aparece_la_linea(self):
        resp, _resumen, _base = self._pantalla()
        self.assertNotContains(resp, "Sin medio acordado")

    def test_las_tablas_de_abajo_van_en_pestanas(self):
        resp, _resumen, _base = self._pantalla()
        self.assertContains(resp, 'data-pestana="historial"')
        self.assertContains(resp, 'data-pestana="detalle"')


# --------------------------------------------------------------------------- #
#  Comando limpiar_datos_prueba (el TRUNCATE real se simula)                   #
# --------------------------------------------------------------------------- #
from io import StringIO  # noqa: E402

from django.core.management import call_command  # noqa: E402
from django.core.management.base import CommandError  # noqa: E402

from apps.pagos.management.commands import limpiar_datos_prueba as limpieza  # noqa: E402
from apps.usuarios.models import Usuario  # noqa: E402


@mock.patch.object(limpieza, "conteos", return_value=[("pedido", 5)])
@mock.patch.object(limpieza, "limpiar", return_value={"items_menu": 0, "menus_dia": 0, "usuarios": 1, "categorias_creadas": 0})
class LimpiarDatosPruebaTests(TestCase):
    def setUp(self):
        Usuario.objects.create_user("jefa", password="x", rol=Usuario.Rol.ADMINISTRADOR)
        Usuario.objects.create_user("cocina1", password="x", rol=Usuario.Rol.COCINERO)

    def test_sin_confirmar_solo_muestra(self, limpiar, _c):
        salida = StringIO()
        call_command("limpiar_datos_prueba", stdout=salida)
        limpiar.assert_not_called()
        self.assertIn("no se borró nada", salida.getvalue())
        self.assertIn("jefa", salida.getvalue())

    def test_frase_incorrecta_no_borra(self, limpiar, _c):
        with mock.patch("builtins.input", return_value="si"), self.assertRaises(CommandError):
            call_command("limpiar_datos_prueba", "--confirmar", stdout=StringIO())
        limpiar.assert_not_called()

    def test_frase_correcta_borra(self, limpiar, _c):
        with mock.patch("builtins.input", return_value=limpieza.FRASE):
            call_command("limpiar_datos_prueba", "--confirmar", stdout=StringIO())
        limpiar.assert_called_once()

    def test_sin_administradores_no_borra(self, limpiar, _c):
        Usuario.objects.filter(username="jefa").update(rol=Usuario.Rol.COCINERO)
        with mock.patch("builtins.input", return_value=limpieza.FRASE), self.assertRaises(CommandError):
            call_command("limpiar_datos_prueba", "--confirmar", stdout=StringIO())
        limpiar.assert_not_called()

    def test_conserva_administradores_y_superusuarios(self, *_):
        Usuario.objects.create_superuser("root", password="x", rol=Usuario.Rol.COCINERO)
        self.assertEqual(list(limpieza.usuarios_a_borrar().values_list("username", flat=True)), ["cocina1"])


class SaldosExcelTests(SimpleTestCase):
    """Saldos iniciales desde el Excel de cuentas (una hoja por cliente)."""

    def test_toma_el_ultimo_total_del_bloque_mas_reciente(self):
        from apps.pagos.saldos_excel import saldo_de_hoja

        filas = [
            (5, [None, "FECHA", "VALOR", "TOTAL", None, "FECHA", "VALOR", "SALDO"]),
            (6, [None, Decimal("45550"), Decimal("10000"), Decimal("10000"),
                 None, Decimal("46280"), Decimal("20000"), Decimal("50000")]),
            (7, [None, None, None, Decimal("10000"), None, Decimal("46290"), Decimal("14000"), Decimal("64000")]),
            (8, [None, None, None, Decimal("10000"), None, None, None, Decimal("64000")]),
        ]
        saldo, ultima = saldo_de_hoja(filas)
        self.assertEqual(saldo, Decimal("64000.00"))
        self.assertEqual(ultima, date(2026, 9, 25))

    def test_hoja_sin_formato_y_hoja_en_cero(self):
        from apps.pagos.saldos_excel import saldo_de_hoja

        self.assertEqual(saldo_de_hoja([(3, [None, Decimal("506"), Decimal("45567")])]), (None, None))
        vacia = [(5, [None, "FECHA", "VALOR", "TOTAL"]), (6, [None, None, None, Decimal("0")])]
        self.assertEqual(saldo_de_hoja(vacia), (Decimal("0.00"), None))

    def test_carga_solo_las_hojas_marcadas(self):
        from apps.pagos import saldos_excel

        previa = {"filas": [
            {"hoja": "719", "saldo": "213000.00", "cargable": True},
            {"hoja": "ROBLE 818", "saldo": "1603000.00", "cargable": True},
            {"hoja": "828", "saldo": "0.00", "cargable": True},
            {"hoja": "PENDIENTES", "saldo": None, "cargable": False},
        ]}
        nuevo = mock.Mock()
        with mock.patch.object(saldos_excel, "_clientes_por_nombre", return_value={}), \
             mock.patch.object(saldos_excel, "crear_cliente", return_value=nuevo) as crear, \
             mock.patch.object(saldos_excel, "registrar_saldo_inicial") as registrar:
            r =saldos_excel.cargar_saldos.__wrapped__(
                previa=previa, hojas=["719", "828", "PENDIENTES"], fecha_corte=date(2026, 11, 2)
            )
        self.assertEqual([c.kwargs["nombre_o_referencia"] for c in crear.call_args_list], ["719", "828"])
        registrar.assert_called_once_with(cliente=nuevo, valor=Decimal("213000.00"), fecha_corte=date(2026, 11, 2))
        self.assertEqual(r, {"clientes_nuevos": 2, "saldos": 1, "total": Decimal("213000.00"), "en_cero": 1})

    def test_sin_hojas_marcadas_es_error(self):
        from apps.pagos import saldos_excel

        with self.assertRaises(ValidationError):
            saldos_excel.cargar_saldos.__wrapped__(previa={"filas": []}, hojas=[], fecha_corte=date(2026, 11, 2))


class SaldoAFavorTests(TestCase):
    """La tabla de saldos sí existe en pruebas; pedidos y pagos van simulados."""

    def _saldo(self, **kw):
        from apps.pagos.models import SaldoAFavor

        datos = {"pedido_id": 10, "cliente_id": 1, "metodo_pago_id": 2, "valor": Decimal("6000")}
        datos.update(kw)
        return SaldoAFavor.objects.create(**datos)

    def _usar(self, saldo, *, pedido_pk=20, cliente_id=1, falta="14000"):
        from apps.pagos import saldos_favor

        pedido = SimpleNamespace(pk=pedido_pk, cliente_id=cliente_id)
        with mock.patch.object(saldos_favor, "Pedido") as Pedido, \
             mock.patch.object(saldos_favor, "MetodoPago") as Metodo, \
             mock.patch.object(saldos_favor, "saldo_pedido", return_value=Decimal(falta)), \
             mock.patch.object(saldos_favor, "registrar_pago_pedido") as pagar:
            Pedido.objects.select_for_update.return_value.get.return_value = pedido
            Metodo.objects.get.return_value = "Efectivo"
            saldos_favor.usar_saldo_en_pedido(saldo=saldo, pedido=pedido)
        return pagar

    def test_anotar_queda_atado_al_pedido_y_al_cliente(self):
        from apps.pagos.models import SaldoAFavor
        from apps.pagos.saldos_favor import anotar_saldo

        saldo = anotar_saldo(
            pedido=SimpleNamespace(pk=10, cliente_id=1), tipo=SaldoAFavor.Tipo.VUELTAS,
            valor=Decimal("6000"), metodo_pago=SimpleNamespace(pk=2),
        )
        self.assertEqual((saldo.pedido_id, saldo.cliente_id, saldo.pendiente), (10, 1, Decimal("6000")))
        self.assertEqual(saldo.estado, SaldoAFavor.Estado.PENDIENTE)

    def test_anotar_cero_lanza_error(self):
        from apps.pagos.saldos_favor import anotar_saldo

        with self.assertRaises(ValidationError):
            anotar_saldo(pedido=SimpleNamespace(pk=10, cliente_id=1), tipo="vueltas",
                         valor=Decimal("0"), metodo_pago=SimpleNamespace(pk=2))

    def test_entregar_salda_y_deja_historial(self):
        from apps.pagos.saldos_favor import entregar_saldo

        saldo = entregar_saldo(saldo=self._saldo())
        self.assertEqual((saldo.estado, saldo.pendiente), ("saldado", Decimal("0")))
        self.assertIn("Entregado al cliente: $6.000", saldo.historial)

    def test_entregar_dos_veces_lanza_error(self):
        from apps.pagos.saldos_favor import entregar_saldo

        saldo = self._saldo()
        entregar_saldo(saldo=saldo)
        with self.assertRaises(ValidationError):
            entregar_saldo(saldo=saldo)

    def test_usar_paga_el_pedido_con_el_mismo_medio_y_salda(self):
        saldo = self._saldo()
        pagar = self._usar(saldo)
        kwargs = pagar.call_args.kwargs
        self.assertEqual((kwargs["valor"], kwargs["metodo_pago"]), (Decimal("6000"), "Efectivo"))
        self.assertIn("pedido #10", kwargs["observaciones"])
        saldo.refresh_from_db()
        self.assertEqual((saldo.estado, saldo.pendiente), ("saldado", Decimal("0")))

    def test_usar_en_pedido_mas_barato_deja_el_resto_pendiente(self):
        saldo = self._saldo()
        pagar = self._usar(saldo, falta="4000")
        self.assertEqual(pagar.call_args.kwargs["valor"], Decimal("4000"))
        saldo.refresh_from_db()
        self.assertEqual((saldo.estado, saldo.pendiente), ("pendiente", Decimal("2000")))

    def test_usar_en_pedido_ya_pagado_lanza_error(self):
        with self.assertRaises(ValidationError):
            self._usar(self._saldo(), falta="0")

    def test_no_se_usa_en_pedido_de_otro_cliente_ni_en_el_mismo(self):
        with self.assertRaises(ValidationError):
            self._usar(self._saldo(), cliente_id=99)
        with self.assertRaises(ValidationError):
            self._usar(self._saldo(), pedido_pk=10)

    def test_anular_no_se_permite_si_ya_se_uso_una_parte(self):
        from apps.pagos.saldos_favor import anular_saldo

        self.assertEqual(anular_saldo(saldo=self._saldo()).estado, "anulado")
        with self.assertRaises(ValidationError):
            anular_saldo(saldo=self._saldo(usado=Decimal("1000")))

    def test_pendientes_suma_por_cliente_sin_lo_cerrado(self):
        from apps.pagos.saldos_favor import pendientes_por_cliente, total_pendiente

        self._saldo()
        self._saldo(valor=Decimal("3000"), usado=Decimal("1000"))
        self._saldo(cliente_id=2, valor=Decimal("500"), estado="saldado")
        self.assertEqual(pendientes_por_cliente([1, 2]), {1: Decimal("8000")})
        self.assertEqual(total_pendiente(), Decimal("8000"))

    def test_sugerencia_toma_las_vueltas_del_pago_o_el_billete(self):
        from apps.pagos.saldos_favor import sugerencia_para_pedido

        def pedido(pago, observaciones=""):
            pagos = mock.Mock()
            pagos.order_by.return_value.first.return_value = pago
            return SimpleNamespace(pagos=pagos, total=Decimal("14000"), observaciones=observaciones, metodo_pago_id=3)

        con_pago = SimpleNamespace(observaciones="Recibió $20.000 · vueltas $6.000", metodo_pago_id=2)
        self.assertEqual(sugerencia_para_pedido(pedido(con_pago))["valor"], Decimal("6000"))
        self.assertEqual(sugerencia_para_pedido(pedido(con_pago))["metodo_pago"], 2)
        sin_pago = sugerencia_para_pedido(pedido(None, "💵 Paga con $50.000 → llevar $36.000 de vueltas."))
        self.assertEqual((sin_pago["valor"], sin_pago["metodo_pago"]), (Decimal("36000"), 3))
        self.assertIsNone(sugerencia_para_pedido(pedido(None))["valor"])
