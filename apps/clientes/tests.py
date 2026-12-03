from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase

from apps.clientes.services import armar_cuenta, texto_cuenta
from apps.pedidos.forms import ClienteChoiceField


class ClienteEnNuevoPedidoTests(SimpleTestCase):
    """En «Nuevo pedido» el cliente se busca por nombre o por teléfono."""

    def test_etiqueta_con_y_sin_telefono(self):
        campo = ClienteChoiceField(queryset=None)
        con = SimpleNamespace(nombre_o_referencia="Torre 2 Apto 502", telefono="3001234567")
        sin = SimpleNamespace(nombre_o_referencia="Mostrador", telefono="")
        self.assertEqual(campo.label_from_instance(con), "Torre 2 Apto 502 · 3001234567")
        self.assertEqual(campo.label_from_instance(sin), "Mostrador")


def _pedido(pk, fecha, *, estado="entregado", productos=(("Almuerzo", 1),)):
    detalles = [
        SimpleNamespace(cantidad=n, producto=SimpleNamespace(nombre=nombre)) for nombre, n in productos
    ]
    return SimpleNamespace(pk=pk, fecha=fecha, estado=estado, detalles=SimpleNamespace(all=lambda: detalles))


def _mov(tipo, valor, fecha, pedido=None, observaciones=""):
    return SimpleNamespace(
        tipo_movimiento=tipo, valor=Decimal(valor), fecha=fecha, pedido=pedido, observaciones=observaciones
    )


class CuentaPorDiasTests(SimpleTestCase):
    """«Días que pidió» de un cliente con cuenta acumulada (sin base de datos)."""

    def test_agrupa_por_dia_del_pedido_y_resta_abonos(self):
        lunes = datetime(2026, 10, 5, 12, 30)
        martes = datetime(2026, 10, 6, 13, 0)
        movs = [
            _mov("cargo", "12000", lunes, _pedido(1, lunes, productos=(("Almuerzo", 1),))),
            _mov("cargo", "3000", lunes, _pedido(2, lunes.replace(hour=16), productos=(("Jugo", 1),))),
            # Pasado a cuenta el miércoles, pero lo pidió el martes.
            _mov("cargo", "24000", martes + timedelta(days=1), _pedido(3, martes, productos=(("Almuerzo", 2),))),
            _mov("abono", "10000", martes + timedelta(days=2)),
        ]
        cuenta = armar_cuenta(movs, saldo=Decimal("29000"))
        self.assertEqual([d["fecha"] for d in cuenta["dias"]], [lunes.date(), martes.date()])
        self.assertEqual(cuenta["dias"][0]["total"], Decimal("15000"))
        self.assertEqual(cuenta["dias"][1]["items"][0]["detalle"], "2 Almuerzo")
        self.assertEqual(cuenta["cargado"], Decimal("39000"))
        self.assertEqual(cuenta["abonado"], Decimal("10000"))

    def test_pedido_cancelado_no_aparece_ni_su_reverso(self):
        dia = datetime(2026, 10, 5, 12, 0)
        cancelado = _pedido(1, dia, estado="cancelado")
        movs = [_mov("cargo", "12000", dia, cancelado), _mov("abono", "12000", dia, cancelado)]
        cuenta = armar_cuenta(movs, saldo=Decimal("0"))
        self.assertEqual(cuenta["dias"], [])
        self.assertEqual(cuenta["abonado"], Decimal("0"))

    def test_saldo_inicial_sin_pedido_usa_su_observacion(self):
        dia = datetime(2026, 9, 30, 8, 0)
        cuenta = armar_cuenta(
            [_mov("cargo", "50000", dia, observaciones="Saldo inicial del Excel al 30/09/2026")],
            saldo=Decimal("50000"),
        )
        self.assertEqual(cuenta["dias"][0]["items"][0]["detalle"], "Saldo inicial del Excel al 30/09/2026")

    def test_texto_para_whatsapp(self):
        lunes = datetime(2026, 10, 5, 12, 30)
        cuenta = armar_cuenta(
            [_mov("cargo", "12000", lunes, _pedido(1, lunes)), _mov("abono", "2000", lunes)],
            saldo=Decimal("10000"),
        )
        texto = texto_cuenta(cuenta, nombre="Apto 502", negocio="Doña Tere")
        self.assertIn("Lun 05/10 — $12.000 (1 Almuerzo)", texto)
        self.assertIn("Abonos: −$2.000", texto)
        self.assertIn("*Saldo pendiente: $10.000*", texto)

    def test_texto_sin_saldo(self):
        cuenta = armar_cuenta([], saldo=Decimal("0"))
        self.assertIn("no tienes saldo pendiente", texto_cuenta(cuenta, nombre="Apto 502", negocio="Doña Tere"))
