"""Pruebas del escritor de Excel y de la clasificación por franja (sin base de datos)."""
import io
import zipfile
from datetime import date, datetime, time
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.db.models import Q
from django.test import SimpleTestCase, TestCase

from apps.reportes import services
from apps.usuarios.models import Usuario
from apps.reportes.exportar import CONTENT_TYPE, fecha_celda, libro_xlsx, respuesta_xlsx
from apps.reportes.services import (
    FUERA_DE_HORARIO,
    agrupar_top_por_franja,
    agrupar_vendidos,
    filtro_franja,
    franja_de_hora,
    opciones_franja,
    q_franja,
)


class ExportarExcelTests(SimpleTestCase):
    def test_libro_es_un_xlsx_valido_con_sus_hojas(self):
        contenido = libro_xlsx([("Clientes", [["Nombre", "Saldo"], ["Apto <301> & co", Decimal("1500")]]),
                                ("Otra", [["x"]])])
        with zipfile.ZipFile(io.BytesIO(contenido)) as z:
            nombres = z.namelist()
            self.assertIn("xl/worksheets/sheet2.xml", nombres)
            hoja = z.read("xl/worksheets/sheet1.xml").decode()
        self.assertIn("Apto &lt;301&gt; &amp; co", hoja)
        self.assertIn("<v>1500</v>", hoja)

    def test_fecha_celda(self):
        self.assertEqual(fecha_celda(datetime(2026, 10, 23, 7, 5)), "23/10/2026 07:05")
        self.assertEqual(fecha_celda(None), "")

    def test_respuesta_de_descarga(self):
        resp = respuesta_xlsx("pagos", [("Pagos", [["a"]])])
        self.assertEqual(resp["Content-Type"], CONTENT_TYPE)
        self.assertIn('attachment; filename="pagos-', resp["Content-Disposition"])


def _franja(clave, ini, fin):
    return SimpleNamespace(clave=clave, nombre=clave.title(), hora_inicio=time(*ini), hora_fin=time(*fin))


class FranjaDeHoraTests(SimpleTestCase):
    """Clasificación de un pedido por la hora en que se hizo."""

    franjas = [
        _franja("desayuno", (6, 0), (10, 30)),
        _franja("almuerzo", (10, 0), (15, 0)),       # se solapa con el desayuno
        _franja("rapidas", (18, 0), (1, 0)),         # cruza medianoche
    ]

    def test_cada_hora_en_su_franja(self):
        self.assertEqual(franja_de_hora(time(7, 15), self.franjas), "desayuno")
        self.assertEqual(franja_de_hora(time(12, 0), self.franjas), "almuerzo")
        self.assertEqual(franja_de_hora(time(20, 0), self.franjas), "rapidas")
        self.assertEqual(franja_de_hora(time(0, 30), self.franjas), "rapidas")

    def test_en_el_solape_gana_la_primera(self):
        self.assertEqual(franja_de_hora(time(10, 15), self.franjas), "desayuno")

    def test_fin_exclusivo_y_fuera_de_horario(self):
        self.assertEqual(franja_de_hora(time(15, 0), self.franjas), FUERA_DE_HORARIO)
        self.assertEqual(franja_de_hora(time(16, 30), self.franjas), FUERA_DE_HORARIO)
        self.assertEqual(franja_de_hora(time(9, 0), []), FUERA_DE_HORARIO)

    def test_sin_clave_no_filtra(self):
        self.assertIsNone(filtro_franja("", self.franjas))
        self.assertEqual(q_franja("", self.franjas), Q())

    def test_opciones_terminan_en_fuera_de_horario(self):
        claves = [c for c, _n in opciones_franja(self.franjas)]
        self.assertEqual(claves, ["desayuno", "almuerzo", "rapidas", FUERA_DE_HORARIO])


class TopPorFranjaTests(SimpleTestCase):
    franjas = FranjaDeHoraTests.franjas

    def test_agrupa_y_ordena_por_unidades_en_cada_franja(self):
        filas = [
            (datetime(2026, 10, 5, 7, 0), "Calentado", 2, Decimal("16000")),
            (datetime(2026, 10, 5, 7, 30), "Tinto", 5, Decimal("10000")),
            (datetime(2026, 10, 5, 12, 0), "Menú 1", 3, Decimal("42000")),
            (datetime(2026, 10, 6, 8, 0), "Calentado", 1, Decimal("8000")),
        ]
        bloques = agrupar_top_por_franja(filas, self.franjas, limite=5)
        self.assertEqual([b["clave"] for b in bloques], ["desayuno", "almuerzo"])
        desayuno = bloques[0]["productos"]
        self.assertEqual([p["nombre"] for p in desayuno], ["Tinto", "Calentado"])
        self.assertEqual(desayuno[1]["unidades"], 3)
        self.assertEqual(desayuno[1]["total"], Decimal("24000"))

    def test_respeta_el_limite(self):
        filas = [(datetime(2026, 10, 5, 12, 0), f"P{i}", i, Decimal("1")) for i in range(1, 9)]
        self.assertEqual(len(agrupar_top_por_franja(filas, self.franjas, limite=3)[0]["productos"]), 3)


# --------------------------------------------------------------------------- #
#  Histórico desde Excel                                                       #
# --------------------------------------------------------------------------- #
from datetime import date  # noqa: E402
from unittest import mock  # noqa: E402

from django.core.exceptions import ValidationError  # noqa: E402
from django.test import TestCase  # noqa: E402

from apps.reportes import historico  # noqa: E402
from apps.reportes.models import LoteHistorico, VentaHistorica  # noqa: E402
from apps.reportes.services import _sumar_historico  # noqa: E402


def _metodo(pk, nombre):
    return SimpleNamespace(pk=pk, nombre=nombre)


class _Lista(list):
    def all(self):
        return self


_NS_XLSX = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'


def _libro_con_compartidos():
    """xlsx escrito «como Excel»: textos en sharedStrings y una fórmula con su valor."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "xl/workbook.xml",
            f"<workbook {_NS_XLSX} "
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<sheets><sheet name="Ventas enero" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        z.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
        )
        z.writestr(
            "xl/sharedStrings.xml",
            f"<sst {_NS_XLSX}><si><t>Fecha</t></si><si><r><t>Ne</t></r><r><t>qui</t></r></si>"
            "<si><t>Total</t></si></sst>",
        )
        z.writestr(
            "xl/worksheets/sheet1.xml",
            f"<worksheet {_NS_XLSX}><sheetData>"
            '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
            '<row r="2"><c r="A2"><v>46023</v></c><c r="B2"><f>10000+5000</f><v>15000</v></c></row>'
            '<row r="3"><c r="A3" t="s"><v>2</v></c><c r="B3"><v>15000</v></c></row>'
            "</sheetData></worksheet>",
        )
    return buf.getvalue()


class LectorXlsxTests(SimpleTestCase):
    def test_lee_textos_compartidos_formulas_y_fechas_de_excel(self):
        nombre, filas = historico.leer_xlsx(_libro_con_compartidos())[0]
        self.assertEqual(nombre, "Ventas enero")
        self.assertEqual(filas[0][1], ["Fecha", "Nequi"])
        self.assertEqual(filas[1][1][1], Decimal("15000"))
        self.assertEqual(historico.parse_fecha(filas[1][1][0]), date(2026, 1, 1))

    def test_archivo_que_no_es_xlsx(self):
        with self.assertRaises(ValidationError):
            historico.leer_xlsx(b"no soy un zip")

    def test_parse_valor(self):
        self.assertEqual(historico.parse_valor("$ 45.000"), Decimal("45000.00"))
        self.assertEqual(historico.parse_valor("1.234.567,50"), Decimal("1234567.50"))
        self.assertEqual(historico.parse_valor("12,000"), Decimal("12000.00"))
        self.assertEqual(historico.parse_valor(None), Decimal("0"))
        self.assertEqual(historico.parse_valor("-"), Decimal("0"))
        self.assertIsNone(historico.parse_valor("abc"))

    def test_parse_fecha_texto(self):
        self.assertEqual(historico.parse_fecha("05/03/2026"), date(2026, 3, 5))
        self.assertEqual(historico.parse_fecha("2026-03-05"), date(2026, 3, 5))
        self.assertIsNone(historico.parse_fecha("ayer"))


@mock.patch.object(historico, "_cruces", return_value=[])
@mock.patch.object(
    historico.CategoriaGasto.objects, "all",
    return_value=_Lista([SimpleNamespace(pk=3, nombre="Pollo"), SimpleNamespace(pk=6, nombre="Otros")]),
)
@mock.patch.object(
    historico.MetodoPago.objects, "all",
    return_value=_Lista([_metodo(1, "Nequi"), _metodo(2, "Efectivo")]),
)
class LeerLibroTests(SimpleTestCase):
    def _libro(self, ventas, gastos=None):
        hojas = [("Ventas", ventas)]
        if gastos is not None:
            hojas.append(("Gastos", gastos))
        return libro_xlsx(hojas)

    def test_lee_ventas_por_medio_y_gastos(self, *_):
        previa = historico.leer_libro(self._libro(
            [["Fecha", "Nequi", "Efectivo", "Total"],
             ["01/10/2026", Decimal("20000"), Decimal("35000"), Decimal("55000")],
             ["02/10/2026", None, Decimal("10000"), Decimal("10000")],
             ["Total octubre", Decimal("20000"), Decimal("45000"), Decimal("65000")]],
            [["Fecha", "Concepto", "Valor", "Categoría"],
             ["01/10/2026", "Plaza", Decimal("40000"), "pollo"],
             ["02/10/2026", "Gas", "$ 15.000", ""],
             ["03/10/2026", "Mercado", Decimal("5000"), "Mercado"]],
        ), nombre_archivo="octubre.xlsx")
        self.assertEqual(previa["errores"], [])
        self.assertEqual(previa["ventas"], [
            ["2026-10-01", 1, "Nequi", "20000.00"],
            ["2026-10-01", 2, "Efectivo", "35000.00"],
            ["2026-10-02", 2, "Efectivo", "10000.00"],
        ])
        self.assertEqual(previa["gastos"][0], ["2026-10-01", "Plaza", 3, "Pollo", "40000.00"])
        # Sin categoría: se deduce del concepto. Servicios aún no existe -> sin id.
        self.assertEqual(previa["gastos"][1], ["2026-10-02", "Gas", None, "Servicios", "15000.00"])
        # Categoría que no es fija -> Otros.
        self.assertEqual(previa["gastos"][2], ["2026-10-03", "Mercado", 6, "Otros", "5000.00"])

        resumen = historico.resumen_previa(previa)
        self.assertEqual(resumen["total_ventas"], Decimal("65000"))
        self.assertEqual(resumen["total_gastos"], Decimal("60000"))
        self.assertEqual(resumen["utilidad"], Decimal("5000"))
        self.assertEqual(resumen["dias_venta"], 2)

    def test_columna_que_no_es_medio_de_pago_es_error(self, *_):
        previa = historico.leer_libro(self._libro([["Fecha", "Bancolombia"], ["01/10/2026", Decimal("1")]]))
        self.assertTrue(any("bancolombia" in e for e in previa["errores"]))

    def test_fecha_invalida_y_dia_repetido_son_errores(self, *_):
        previa = historico.leer_libro(self._libro(
            [["Fecha", "Nequi"], ["ayer", Decimal("1")],
             ["01/10/2026", Decimal("1")], ["01/10/2026", Decimal("2")]]
        ))
        self.assertEqual(len(previa["errores"]), 2)
        self.assertIn("fila 2", previa["errores"][0])
        self.assertIn("fila 4", previa["errores"][1])

    def test_sin_hojas_ventas_ni_gastos(self, *_):
        with self.assertRaises(ValidationError):
            historico.leer_libro(libro_xlsx([("Hoja1", [["x"]])]))


def _hoja_dia(ventas, gastos, *, total_gastos=None, totales=None):
    """Hoja de un día como la del restaurante: ventas en B-F, gastos en I-J."""
    filas = [[], [], [None, "TIPO", "APTO", "CANTIDAD", "MEDIO DE PAGO", "TOTAL",
                      None, None, "GASTOS", "VALOR"]]
    for i in range(max(len(ventas), len(gastos) + 2, 14)):
        fila = [None] * 10
        if i < len(ventas):
            fila[1:6] = ["ALMUERZO", "101", 1, ventas[i][0], Decimal(ventas[i][1])]
        if i < len(gastos):
            fila[8:10] = [gastos[i][0], Decimal(gastos[i][1])]
        elif i == len(gastos):
            suma = sum(Decimal(v) for _c, v in gastos)
            fila[8:10] = ["TOTAL GASTOS", Decimal(total_gastos if total_gastos is not None else suma)]
        filas.append(fila)
    for j, (etiqueta, valor) in enumerate((totales or {}).items()):
        filas[12 + j] = (filas[12 + j] + [None] * 10)[:8] + [etiqueta, Decimal(valor)]
    return filas


@mock.patch.object(historico, "_cruces", return_value=[])
@mock.patch.object(historico.CategoriaGasto.objects, "all", return_value=_Lista([]))
@mock.patch.object(
    historico.MetodoPago.objects, "all",
    return_value=_Lista([_metodo(1, "Nequi"), _metodo(2, "Efectivo"), _metodo(3, "Daviplata")]),
)
class LibroDelMesTests(SimpleTestCase):
    def _libro(self, **kw):
        dia1 = _hoja_dia(
            [("N", 15000), ("E", 20000), ("N", 5000), ("D", 7000)],
            [("POLLO", 30000), ("CARNE", 0), ("SUELDOS", 10000)],
            totales={"TOTAL NEQUI": 20000, "TOTAL EFECTIVO": 20000},
            **kw,
        )
        dia2 = _hoja_dia([("E", 9000)], [("FRUVER", 4000)])
        total_mes = [
            [],
            [None, None, None, "TOTAL NEQUI MES", Decimal("20000"), None, None, "TOTAL GASTOS MES", Decimal("94000"), None, "LUZ Y AGUA", Decimal("50000")],
            [None, None, None, "TOTAL EFECTIVO MES", Decimal("29000"), None, None, None, None, None, "GAS"],
        ]
        return libro_xlsx([
            ("01-10-2026", dia1), ("2-10-2026", dia2), ("BLANCO", [["TIPO"]]), ("TOTAL MES", total_mes),
        ])

    def test_lee_dias_por_codigo_gastos_y_gastos_del_mes(self, *_):
        previa = historico.leer_libro(self._libro())
        self.assertEqual(previa["errores"], [])
        self.assertEqual(previa["ventas"], [
            ["2026-10-01", 3, "Daviplata", "7000.00"],
            ["2026-10-01", 2, "Efectivo", "20000.00"],
            ["2026-10-01", 1, "Nequi", "20000.00"],
            ["2026-10-02", 2, "Efectivo", "9000.00"],
        ])
        self.assertEqual(
            [(g[0], g[1], g[4]) for g in previa["gastos"]],
            [("2026-10-01", "Pollo", "30000.00"), ("2026-10-01", "Sueldos", "10000.00"),
             ("2026-10-02", "Fruver", "4000.00"),
             # Gasto fijo del mes (sin fecha): al último día del libro. «GAS» sin valor no cuenta.
             ("2026-10-02", "Luz y agua", "50000.00")],
        )
        self.assertEqual([g[3] for g in previa["gastos"]], ["Pollo", "Sueldos", "Fruver", "Servicios"])
        self.assertEqual(previa["avisos"], [])
        self.assertIn(["TOTAL NEQUI MES", "20000.00", "20000.00"], previa["cuadre"])
        self.assertIn(["TOTAL GASTOS MES", "94000.00", "94000.00"], previa["cuadre"])

    def test_avisa_cuando_el_total_del_dia_no_cuadra(self, *_):
        previa = historico.leer_libro(self._libro(total_gastos=80000))
        self.assertEqual(previa["errores"], [])
        self.assertTrue(any("01-10-2026" in a and "80.000" in a and "40.000" in a for a in previa["avisos"]))

    def test_dia_repetido_es_error(self, *_):
        hoja = _hoja_dia([("N", 1000)], [])
        previa = historico.leer_libro(libro_xlsx([("01-10-2026", hoja), ("1-10-2026", hoja)]))
        self.assertTrue(any("mismo día" in e for e in previa["errores"]))

    def test_venta_sin_codigo_se_avisa_y_no_se_cuenta(self, *_):
        previa = historico.leer_libro(libro_xlsx([("01-10-2026", _hoja_dia([("N", 1000), ("X", 500)], []))]))
        self.assertEqual(previa["ventas"], [["2026-10-01", 1, "Nequi", "1000.00"]])
        self.assertTrue(any("500" in a for a in previa["avisos"]))

    def test_fecha_de_hoja(self, *_):
        self.assertEqual(historico.fecha_de_hoja("02-10-2026"), date(2026, 10, 2))
        self.assertEqual(historico.fecha_de_hoja("2/10/2026"), date(2026, 10, 2))
        self.assertIsNone(historico.fecha_de_hoja("31-02-2026"))
        self.assertIsNone(historico.fecha_de_hoja("TOTAL MES"))


class SumarHistoricoTests(SimpleTestCase):
    def test_une_por_nombre_y_agrega_los_nuevos(self):
        datos = [{"nombre": "Nequi", "total": Decimal("100"), "n": 2}]
        r = _sumar_historico(datos, {"Nequi": Decimal("50"), "Efectivo": Decimal("500")})
        self.assertEqual(
            [(d["nombre"], d["total"]) for d in r],
            [("Efectivo", Decimal("500")), ("Nequi", Decimal("150"))],
        )


@mock.patch.object(historico, "_cruces", return_value=[])
class LoteHistoricoTests(TestCase):
    previa = {
        "archivo": "anio.xlsx",
        "ventas": [["2026-01-02", 1, "Nequi", "1000.00"], ["2026-03-04", 2, "Efectivo", "500.00"]],
        "gastos": [["2026-02-01", "Gas", None, "Servicios", "300.00"]],
        "errores": [],
    }

    def test_carga_y_suma_solo_lotes_activos(self, _c):
        lote = historico.cargar_lote(previa=self.previa)
        self.assertEqual((lote.desde, lote.hasta), (date(2026, 1, 2), date(2026, 3, 4)))
        self.assertEqual(lote.total_ventas, Decimal("1500"))
        self.assertEqual(VentaHistorica.objects.count(), 2)
        rango = (date(2026, 1, 1), date(2026, 12, 31))
        self.assertEqual(historico.total_ventas(*rango), Decimal("1500"))
        self.assertEqual(
            historico.ventas_por_metodo(*rango), {"Nequi": Decimal("1000"), "Efectivo": Decimal("500")}
        )
        self.assertEqual(historico.gastos_por_dia(*rango), {date(2026, 2, 1): Decimal("300")})

        historico.anular_lote(lote_id=lote.pk)
        lote.refresh_from_db()
        self.assertEqual(lote.estado, LoteHistorico.Estado.ANULADO)
        self.assertEqual(historico.total_ventas(*rango), Decimal("0"))
        with self.assertRaises(ValidationError):
            historico.anular_lote(lote_id=lote.pk)

    def test_no_carga_con_errores_ni_vacio(self, _c):
        with self.assertRaises(ValidationError):
            historico.cargar_lote(previa={**self.previa, "errores": ["x"]})
        with self.assertRaises(ValidationError):
            historico.cargar_lote(previa={**self.previa, "ventas": [], "gastos": []})

    def test_vuelve_a_validar_cruces_al_confirmar(self, cruces):
        cruces.return_value = ["Estas ventas ya están en otro lote cargado: 02/01/2026."]
        with self.assertRaises(ValidationError):
            historico.cargar_lote(previa=self.previa)
        self.assertFalse(LoteHistorico.objects.exists())


@mock.patch.object(historico, "_cruces", return_value=[])
@mock.patch.object(historico.CategoriaGasto.objects, "all", return_value=_Lista([]))
@mock.patch.object(
    historico.MetodoPago.objects, "all",
    return_value=_Lista([_metodo(1, "Nequi"), _metodo(3, "Daviplata")]),
)
class CuadreEnCeroTests(SimpleTestCase):
    def test_un_total_en_cero_cuadra(self, *_):
        total_mes = [
            [],
            [None, None, None, "TOTAL NEQUI MES", Decimal("1000")],
            [None, None, None, "TOTAL DAVIPLATA MES", Decimal("0")],
        ]
        previa = historico.leer_libro(libro_xlsx([
            ("01-10-2026", _hoja_dia([("N", 1000)], [])), ("TOTAL MES", total_mes),
        ]))
        # La plantilla compara como texto: los dos lados deben tener el mismo formato.
        self.assertIn(["TOTAL DAVIPLATA MES", "0.00", "0.00"], previa["cuadre"])
        self.assertIn(["TOTAL NEQUI MES", "1000.00", "1000.00"], previa["cuadre"])


class ComidasRapidasTests(TestCase):
    """Reporte de comidas rápidas: lo que queda, día a día (consultas simuladas)."""

    def test_el_dia_a_dia_salta_los_dias_sin_movimiento(self):
        filas = services.filas_por_dia(
            desde=date(2026, 11, 6), hasta=date(2026, 11, 8),
            pedidos={date(2026, 11, 6): 4},
            recibido={date(2026, 11, 6): Decimal("90000")},
            gastos={date(2026, 11, 6): Decimal("30000"), date(2026, 11, 8): Decimal("5000")},
            cierres={},
        )
        self.assertEqual([f["fecha"].day for f in filas], [6, 8])
        self.assertEqual(filas[0]["queda"], Decimal("60000"))
        self.assertEqual(filas[1]["queda"], Decimal("-5000"))

    def _pagina(self, usuario, **params):
        from django.urls import reverse

        from apps.notificaciones.models import Notificacion

        reporte = {
            "recibido": Decimal("90000"), "gastos": Decimal("30000"), "gastos_n": 1, "queda": Decimal("60000"),
            "vendido": Decimal("100000"), "pedidos_n": 4, "por_cobrar": Decimal("10000"),
            "a_cuenta": Decimal("12000"), "metodos": [], "gastos_sin_medio": Decimal("0"),
            "categorias": [{"nombre": "Pollo", "n": 1, "total": Decimal("30000"), "pct": 100.0}], "dias": [],
            "cancelados_n": 1, "ticket_promedio": Decimal("25000"), "margen": 66.7,
            "anterior": {"recibido": Decimal("80000"), "diferencia": Decimal("10000"), "diferencia_abs": Decimal("10000")},
            "mejor_dia": {"fecha": date(2026, 11, 7), "recibido": Decimal("50000")},
            "hora_pico": {"hora": time(19), "pedidos": 3, "pct": 100.0},
            "por_hora": [{"hora": time(19), "pedidos": 3, "pct": 100.0}],
            "top_productos": [{"nombre": "Mazorcada", "unidades": 5, "total": Decimal("90000"), "pct": 100.0}],
            "por_origen": [{"nombre": "WhatsApp", "n": 4, "total": Decimal("100000"), "pct": 100.0}],
            "grafico": {"labels": [], "recibido": [], "gastos": []},
        }
        self.client.force_login(usuario)
        with mock.patch.object(services, "reporte_comidas_rapidas", return_value=reporte) as consulta, \
             mock.patch.object(Notificacion, "objects"):
            return self.client.get(reverse("reportes:comidas_rapidas"), params), consulta

    def _admin(self):
        return Usuario.objects.create_user(username="rep", password="x-Clave-123", rol=Usuario.Rol.ADMINISTRADOR)

    def test_muestra_lo_que_queda_y_por_defecto_el_ultimo_fin_de_semana(self):
        from apps.pagos.negocios import periodo_fin_de_semana

        resp, consulta = self._pagina(self._admin())
        self.assertContains(resp, "Te queda")
        self.assertContains(resp, "cuentas de clientes")
        self.assertContains(resp, "Producto más vendido")
        self.assertContains(resp, "Mazorcada")
        self.assertContains(resp, "Hora pico")
        self.assertContains(resp, "Pedidos por hora")
        self.assertContains(resp, "Ventas por origen")
        desde, hasta = periodo_fin_de_semana(date.today())
        self.assertEqual(consulta.call_args.kwargs, {"desde": desde, "hasta": hasta})

    def test_acepta_otras_fechas(self):
        _resp, consulta = self._pagina(self._admin(), desde="2026-10-01", hasta="2026-10-31")
        self.assertEqual(consulta.call_args.kwargs["desde"], date(2026, 10, 1))
        self.assertEqual(consulta.call_args.kwargs["hasta"], date(2026, 10, 31))

    def test_solo_el_administrador_lo_ve(self):
        cajero = Usuario.objects.create_user(
            username="enc", password="x-Clave-123", rol=Usuario.Rol.ENCARGADO_PEDIDOS
        )
        resp, consulta = self._pagina(cajero)
        self.assertNotEqual(resp.status_code, 200)
        consulta.assert_not_called()


class EstadisticasComidasRapidasTests(SimpleTestCase):
    def test_las_horas_van_en_orden_de_servicio_y_la_madrugada_al_final(self):
        filas = services.agrupar_por_hora([(0, 1), (19, 4), (21, 2)])
        self.assertEqual([f["hora"] for f in filas], [time(19), time(21), time(0)])
        self.assertEqual([f["pct"] for f in filas], [100.0, 50.0, 25.0])

    def test_sin_datos_del_fin_de_semana_anterior_no_hay_comparacion(self):
        self.assertIsNone(services.comparar_con_anterior(recibido=Decimal("100"), anterior=None, terminado=True))
        self.assertIsNone(services.comparar_con_anterior(recibido=Decimal("100"), anterior=Decimal("0"), terminado=True))

    def test_compara_con_el_fin_de_semana_anterior_cuando_ya_termino(self):
        datos = services.comparar_con_anterior(recibido=Decimal("80"), anterior=Decimal("100"), terminado=True)
        self.assertEqual(datos["diferencia"], Decimal("-20"))
        self.assertEqual(datos["diferencia_abs"], Decimal("20"))

    def test_si_sigue_en_curso_no_saca_la_diferencia(self):
        datos = services.comparar_con_anterior(recibido=Decimal("10"), anterior=Decimal("100"), terminado=False)
        self.assertEqual(datos["recibido"], Decimal("100"))
        self.assertIsNone(datos["diferencia"])


class ComidasRapidasEnVendidosTests(TestCase):
    """Comidas rápidas marcada «se vende junto con las demás» no salía en el Panel y sus
    productos se descartaban como si fueran helados."""

    def setUp(self):
        from apps.whatsapp_bot.models import Franja, ItemMenu

        Franja.objects.all().delete()
        self.almuerzo = Franja.objects.create(
            nombre="Almuerzos", clave="almuerzo", hora_inicio=time(11), hora_fin=time(16), orden=1,
        )
        self.rapidas = Franja.objects.create(
            nombre="Comidas rápidas", clave="rapida", tipo=Franja.Tipo.IMAGEN, hora_inicio=time(18),
            hora_fin=time(22), orden=2, complementaria=True,
        )
        self.helados = Franja.objects.create(
            nombre="Helados", clave="helados", hora_inicio=time(8), hora_fin=time(22), orden=3,
            complementaria=True,
        )
        ItemMenu.objects.create(franja=self.rapidas, nombre="Mazorcada", producto_id=31, precio=18000)
        ItemMenu.objects.create(franja=self.helados, nombre="Helado", producto_id=41, precio=1500)

    def _vendidos(self, filas):
        with mock.patch("apps.reportes.services.DetallePedido.objects") as detalles:
            detalles.filter.return_value.exclude.return_value.values_list.return_value = filas
            hoy = date(2026, 11, 6)
            return {v["clave"]: v for v in services.vendidos_por_franja(desde=hoy, hasta=hoy)}

    def test_la_franja_sale_aunque_se_venda_junto_con_las_demas(self):
        claves = [f.clave for f in services.franjas_reporte()]
        self.assertEqual(claves, ["almuerzo", "rapida"])

    def test_cuenta_sus_productos_y_no_los_helados(self):
        noche = datetime(2026, 11, 6, 19, 0)
        vendidos = self._vendidos([(1, noche, 31, 2), (1, noche, 41, 3)])
        self.assertEqual(vendidos["rapida"]["unidades"], 2)
        self.assertEqual(vendidos["rapida"]["pedidos"], 1)
        self.assertNotIn("helados", vendidos)
        self.assertNotIn(services.FUERA_DE_HORARIO, vendidos)

    def test_sin_ventas_sale_en_cero(self):
        self.assertEqual(self._vendidos([])["rapida"]["unidades"], 0)

    def test_inactiva_no_sale(self):
        self.rapidas.activa = False
        self.rapidas.save()
        self.assertNotIn("rapida", [f.clave for f in services.franjas_reporte()])


class GastosDeHoyEnElPanelTests(SimpleTestCase):
    """La tarjeta del Panel muestra los gastos de hoy, no los del mes."""

    def test_suma_solo_lo_de_hoy_y_el_historico_de_hoy(self):
        with mock.patch.object(services, "GastoPorDia") as gastos, \
                mock.patch.object(services, "historico") as historico, \
                mock.patch.object(services, "Pago") as pago, \
                mock.patch.object(services, "Cliente") as cliente, \
                mock.patch.object(services, "Pedido") as pedido, \
                mock.patch.object(services, "vendidos_por_franja", return_value=[]):
            gastos.objects.filter.return_value.aggregate.return_value = {"s": Decimal("50000")}
            historico.total_gastos.return_value = Decimal("2000")
            historico.total_ventas.return_value = Decimal("0")
            historico.ventas_por_dia.return_value = {}
            pago.objects.filter.return_value.aggregate.return_value = {"s": None}
            pago.objects.filter.return_value.values.return_value.annotate.return_value = []
            cliente.objects.aggregate.return_value = {"s": None}
            cliente.objects.filter.return_value.count.return_value = 0
            pedido.objects.values.return_value.annotate.return_value = []
            pedido.objects.filter.return_value.count.return_value = 0
            pedido.objects.select_related.return_value.order_by.return_value = []
            pedido.Estado.choices = []
            resumen = services.resumen_panel()

        hoy = date.today()
        gastos.objects.filter.assert_called_once_with(dia=hoy)
        historico.total_gastos.assert_called_once_with(hoy, hoy)
        self.assertEqual(resumen["gastos_hoy"], Decimal("52000"))
        self.assertNotIn("gastos_mes", resumen)


class AlmuerzosVendidosTests(TestCase):
    """Almuerzos = menús, bandejas y especiales; las sopas van aparte."""

    MENU_1, MENU_2, SOPA, BANDEJA_1, BANDEJA_2, CARNE, PIERNA, HUEVO, MAZORCADA = 16, 17, 18, 58, 59, 20, 63, 40, 32

    def setUp(self):
        from apps.whatsapp_bot.models import Franja, ItemMenu

        Franja.objects.all().delete()
        self.almuerzo = Franja.objects.create(
            nombre="Almuerzos", clave="almuerzo", tipo=Franja.Tipo.MENU,
            hora_inicio=time(11), hora_fin=time(16), orden=1,
        )
        self.rapidas = Franja.objects.create(
            nombre="Comidas rápidas", clave="rapida", tipo=Franja.Tipo.IMAGEN,
            hora_inicio=time(18), hora_fin=time(22), orden=2,
        )
        for nombre, producto, adicional in (
            ("Menú 1", self.MENU_1, False), ("Menú 2", self.MENU_2, False), ("Sopa sola", self.SOPA, False),
            ("Bandeja menú 1", self.BANDEJA_1, True), ("Bandeja menú 2", self.BANDEJA_2, True),
            ("Carne a la plancha", self.CARNE, True), ("Huevo", self.HUEVO, True),
            ("Mazorcada", self.MAZORCADA, True),
        ):
            ItemMenu.objects.create(
                franja=self.almuerzo, nombre=nombre, producto_id=producto, precio=1000, adicional=adicional,
            )
        ItemMenu.objects.create(franja=self.rapidas, nombre="Mazorcada", producto_id=self.MAZORCADA, precio=18000)

    def _vendidos(self, filas, especiales=()):
        with mock.patch("apps.reportes.services.DetallePedido.objects") as detalles, \
                mock.patch("apps.productos.models.Producto.objects") as productos:
            detalles.filter.return_value.exclude.return_value.values_list.return_value = filas
            productos.filter.return_value.values_list.return_value = list(especiales)
            hoy = date(2026, 11, 7)
            return {v["clave"]: v for v in services.vendidos_por_franja(desde=hoy, hasta=hoy)}

    def _a_mediodia(self, *lineas):
        return [(pedido, datetime(2026, 11, 7, 12, 0), producto, cantidad) for pedido, producto, cantidad in lineas]

    def test_menus_bandejas_y_especiales_son_almuerzos(self):
        filas = self._a_mediodia(
            (1, self.MENU_1, 2), (2, self.MENU_2, 1), (3, self.BANDEJA_1, 1), (4, self.BANDEJA_2, 1), (5, self.CARNE, 1),
        )
        almuerzo = self._vendidos(filas, especiales=[self.CARNE])["almuerzo"]
        self.assertEqual((almuerzo["unidades"], almuerzo["pedidos"], almuerzo["sopas"]), (6, 5, 0))

    def test_las_sopas_van_aparte_y_no_suman_pedidos(self):
        filas = self._a_mediodia((1, self.MENU_1, 1), (1, self.SOPA, 2), (2, self.SOPA, 3))
        almuerzo = self._vendidos(filas)["almuerzo"]
        self.assertEqual((almuerzo["unidades"], almuerzo["pedidos"], almuerzo["sopas"]), (1, 1, 5))

    def test_los_demas_adicionales_no_cuentan(self):
        filas = self._a_mediodia((1, self.MENU_1, 1), (1, self.HUEVO, 2), (1, self.MAZORCADA, 1))
        self.assertEqual(self._vendidos(filas)["almuerzo"]["unidades"], 1)

    def test_el_especial_de_hoy_cuenta_aunque_no_sea_de_la_categoria(self):
        from apps.whatsapp_bot.models import MenuDia

        MenuDia.objects.create(
            fecha=date(2026, 11, 7), franja=self.almuerzo,
            especiales=[{"nombre": "Carne a la plancha", "precio": 24000, "producto_id": str(self.CARNE)}],
        )
        self.assertEqual(self._vendidos(self._a_mediodia((1, self.CARNE, 1)))["almuerzo"]["unidades"], 1)

    def test_un_adicional_que_no_es_especial_no_cuenta_por_otro_dia(self):
        self.assertEqual(self._vendidos(self._a_mediodia((1, self.CARNE, 1)))["almuerzo"]["unidades"], 0)

    def test_en_otra_franja_nada_cambia(self):
        noche = [(1, datetime(2026, 11, 7, 19, 0), self.MAZORCADA, 2)]
        rapida = self._vendidos(noche)["rapida"]
        self.assertEqual((rapida["unidades"], rapida["sopas"]), (2, 0))

    def test_la_tarjeta_muestra_las_sopas_aparte(self):
        from django.template.loader import render_to_string

        html = render_to_string("reportes/_vendidos_franja.html", {
            "titulo": "Vendidos hoy",
            "vendidos": [{"clave": "almuerzo", "nombre": "Almuerzos", "unidades": 7, "pedidos": 3, "sopas": 5}],
        })
        self.assertIn("+ 5 sopas aparte", html)
        html = render_to_string("reportes/_vendidos_franja.html", {
            "titulo": "Vendidos hoy",
            "vendidos": [{"clave": "almuerzo", "nombre": "Almuerzos", "unidades": 7, "pedidos": 3, "sopas": 0}],
        })
        self.assertNotIn("aparte</div>", html)


class VendidosPorFranjaTests(SimpleTestCase):
    FRANJAS = [
        SimpleNamespace(clave="desayuno", nombre="Desayunos", hora_inicio=time(8), hora_fin=time(10, 30)),
        SimpleNamespace(clave="almuerzo", nombre="Almuerzos", hora_inicio=time(11), hora_fin=time(16)),
        SimpleNamespace(clave="rapida", nombre="Comidas rápidas", hora_inicio=time(18), hora_fin=time(22)),
    ]

    def _vendidos(self, filas, **kw):
        return {v["clave"]: v for v in agrupar_vendidos(filas, self.FRANJAS, **kw)}

    def test_suma_unidades_y_cuenta_cada_pedido_una_vez(self):
        filas = [
            (1, datetime(2026, 11, 4, 12, 0), 10, 2),
            (1, datetime(2026, 11, 4, 12, 0), 11, 1),
            (2, datetime(2026, 11, 4, 13, 0), 10, 1),
        ]
        almuerzo = self._vendidos(filas)["almuerzo"]
        self.assertEqual((almuerzo["unidades"], almuerzo["pedidos"]), (4, 2))

    def test_las_franjas_sin_ventas_salen_en_cero(self):
        vendidos = self._vendidos([])
        self.assertEqual(vendidos["desayuno"]["unidades"], 0)
        self.assertEqual(vendidos["rapida"]["pedidos"], 0)

    def test_helados_no_cuentan_y_el_pedido_solo_de_helados_tampoco(self):
        filas = [(1, datetime(2026, 11, 4, 12, 0), 50, 3), (2, datetime(2026, 11, 4, 12, 0), 10, 1),
                 (2, datetime(2026, 11, 4, 12, 0), 50, 1)]
        almuerzo = self._vendidos(filas, de_toda_franja={50})["almuerzo"]
        self.assertEqual((almuerzo["unidades"], almuerzo["pedidos"]), (1, 1))

    def test_un_adicional_del_almuerzo_cuenta_en_la_franja_donde_es_principal(self):
        filas = [(1, datetime(2026, 11, 4, 12, 0), 20, 1), (2, datetime(2026, 11, 6, 19, 0), 20, 1)]
        vendidos = self._vendidos(filas, por_franja={"almuerzo": {20}})
        self.assertEqual(vendidos["almuerzo"]["unidades"], 0)
        self.assertEqual(vendidos["rapida"]["unidades"], 1)

    def test_fuera_de_horario_solo_sale_si_hubo_algo(self):
        self.assertNotIn(FUERA_DE_HORARIO, self._vendidos([]))
        vendidos = self._vendidos([(1, datetime(2026, 11, 4, 17, 0), 10, 1)])
        self.assertEqual(vendidos[FUERA_DE_HORARIO]["unidades"], 1)
