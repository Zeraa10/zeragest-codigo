"""Pruebas de las reglas de Gastos (con mocks: la tabla es managed=False)."""
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase

from apps.gastos import services


class RegistrarGastoTests(SimpleTestCase):
    def setUp(self):
        self.Gasto = mock.patch.object(services, "Gasto").start()
        self.addCleanup(mock.patch.stopall)

    def registrar(self, **kw):
        datos = {"categoria_gasto": object(), "usuario": None, "concepto": "Papa", "valor": Decimal("28000")}
        datos.update(kw)
        return services.registrar_gasto(**datos)

    def test_registra_con_concepto_limpio(self):
        self.registrar(concepto="  Papa criolla  ")
        self.assertEqual(self.Gasto.objects.create.call_args.kwargs["concepto"], "Papa criolla")

    def test_concepto_vacio_lanza_error(self):
        with self.assertRaises(ValidationError):
            self.registrar(concepto="   ")

    def test_valor_cero_o_vacio_lanza_error(self):
        for valor in (Decimal("0"), Decimal("-1"), None):
            with self.subTest(valor=valor), self.assertRaises(ValidationError):
                self.registrar(valor=valor)
        self.Gasto.objects.create.assert_not_called()

    def test_fecha_pasada_se_guarda_a_mediodia(self):
        self.registrar(fecha=date(2026, 10, 1))
        fecha = self.Gasto.objects.create.call_args.kwargs["fecha"]
        self.assertEqual((fecha.date(), fecha.hour), (date(2026, 10, 1), 12))

    def test_guarda_el_medio_de_pago(self):
        nequi = object()
        self.registrar(metodo_pago=nequi)
        self.assertIs(self.Gasto.objects.create.call_args.kwargs["metodo_pago"], nequi)

    def test_guarda_de_que_negocio_es(self):
        self.registrar(negocio="rapidas")
        self.assertEqual(self.Gasto.objects.create.call_args.kwargs["negocio"], "rapidas")

    def test_por_defecto_es_del_restaurante(self):
        self.registrar()
        self.assertEqual(self.Gasto.objects.create.call_args.kwargs["negocio"], "restaurante")

    def test_negocio_invalido_se_rechaza(self):
        with self.assertRaises(ValidationError):
            self.registrar(negocio="otro")

    def test_editar_cambia_el_negocio(self):
        gasto = mock.Mock(cubre_desde=None)
        services.editar_gasto(
            gasto=gasto, categoria_gasto=object(), concepto="Pan", valor=Decimal("5000"), negocio="rapidas",
        )
        self.assertEqual(gasto.negocio, "rapidas")
        self.assertIn("negocio", gasto.save.call_args.kwargs["update_fields"])

    def test_editar_cambia_el_medio_de_pago(self):
        gasto = mock.Mock(cubre_desde=None)
        nequi = object()
        services.editar_gasto(
            gasto=gasto, categoria_gasto=object(), concepto="Gas", valor=Decimal("50000"),
            metodo_pago=nequi,
        )
        self.assertIs(gasto.metodo_pago, nequi)
        self.assertIn("metodo_pago", gasto.save.call_args.kwargs["update_fields"])


class OrigenDelGastoTests(SimpleTestCase):
    """Por defecto se paga por fuera de la caja; «base» es la excepción."""

    efectivo = SimpleNamespace(nombre="Efectivo")
    nequi = SimpleNamespace(nombre="Nequi")

    def setUp(self):
        self.Gasto = mock.patch.object(services.Gasto, "objects").start()
        self.addCleanup(mock.patch.stopall)

    def registrar(self, **kw):
        datos = {"categoria_gasto": object(), "usuario": None, "concepto": "Pan", "valor": Decimal("5000")}
        datos.update(kw)
        return services.registrar_gasto(**datos)

    def test_por_defecto_sale_de_la_utilidad(self):
        self.registrar()
        self.assertEqual(self.Gasto.create.call_args.kwargs["origen"], "utilidad")

    def test_sale_de_la_base_si_se_marca_y_es_efectivo(self):
        self.registrar(origen="base", metodo_pago=self.efectivo)
        self.assertEqual(self.Gasto.create.call_args.kwargs["origen"], "base")

    def test_lo_de_la_base_tiene_que_ser_efectivo(self):
        for metodo in (self.nequi, None):
            with self.subTest(metodo=metodo), self.assertRaises(ValidationError):
                self.registrar(origen="base", metodo_pago=metodo)
        self.Gasto.create.assert_not_called()

    def test_origen_invalido_se_rechaza(self):
        with self.assertRaises(ValidationError):
            self.registrar(origen="otro")


class RepartoDeGastoTests(SimpleTestCase):
    """Una compra que cubre varios días se divide sin perder ni un peso."""

    jue, vie, sab = date(2026, 11, 5), date(2026, 11, 6), date(2026, 11, 7)

    def test_jueves_compra_y_cubre_viernes_y_sabado(self):
        self.assertEqual(
            services.repartir_valor(Decimal("120000"), self.vie, self.sab),
            [(self.vie, Decimal("60000")), (self.sab, Decimal("60000"))],
        )

    def test_el_ultimo_dia_se_lleva_lo_que_sobra(self):
        porciones = services.repartir_valor(Decimal("100000"), self.jue, self.sab)
        self.assertEqual([v for _d, v in porciones], [Decimal("33333"), Decimal("33333"), Decimal("33334")])
        self.assertEqual(sum(v for _d, v in porciones), Decimal("100000"))

    def test_un_solo_dia_lleva_todo_el_valor(self):
        self.assertEqual(services.repartir_valor(Decimal("5000"), self.vie, self.vie), [(self.vie, Decimal("5000"))])

    def test_rechaza_rangos_que_no_sirven(self):
        with self.assertRaises(ValidationError):
            services.repartir_valor(Decimal("5000"), self.sab, self.vie)
        with self.assertRaises(ValidationError):
            services.repartir_valor(Decimal("5000"), self.vie, self.vie + timedelta(days=services.MAX_DIAS_REPARTO))
        with self.assertRaises(ValidationError):
            services.repartir_valor(Decimal("2"), self.jue, self.sab)

    def _registrar(self, **kw):
        datos = {
            "categoria_gasto": object(), "usuario": None, "concepto": "Carne", "valor": Decimal("120000"),
            "fecha": self.jue, "cubre_desde": self.vie, "cubre_hasta": self.sab,
        }
        datos.update(kw)
        with mock.patch.object(services.transaction, "atomic"), \
             mock.patch.object(services.Gasto, "objects") as gastos, \
             mock.patch.object(services, "GastoPorcion") as porcion:
            gastos.create.return_value = SimpleNamespace(
                es_repartido=True, valor=datos["valor"], cubre_desde=datos["cubre_desde"], cubre_hasta=datos["cubre_hasta"],
            )
            services.registrar_gasto(**datos)
        return gastos, porcion

    def test_registra_una_sola_compra_con_sus_porciones(self):
        gastos, porcion = self._registrar()
        self.assertEqual(gastos.create.call_count, 1)
        self.assertEqual(gastos.create.call_args.kwargs["valor"], Decimal("120000"))
        self.assertEqual(len(porcion.objects.bulk_create.call_args.args[0]), 2)
        fechas = [c.kwargs["fecha"] for c in porcion.call_args_list]
        self.assertEqual(fechas, [self.vie, self.sab])

    def test_puede_cubrir_dias_antes_de_la_compra(self):
        gastos, porcion = self._registrar(fecha=self.sab)
        self.assertEqual(gastos.create.call_count, 1)
        self.assertEqual([c.kwargs["fecha"] for c in porcion.call_args_list], [self.vie, self.sab])

    def test_el_rango_va_completo(self):
        with self.assertRaises(ValidationError):
            self._registrar(cubre_hasta=None)

    def test_editar_regenera_las_porciones(self):
        gasto = SimpleNamespace(
            cubre_desde=self.vie, cubre_hasta=self.sab, fecha=datetime(2026, 11, 5, 12), valor=Decimal("120000"),
            es_repartido=True, save=mock.Mock(),
        )
        with mock.patch.object(services.transaction, "atomic"), \
             mock.patch.object(services, "GastoPorcion") as porcion:
            services.editar_gasto(
                gasto=gasto, categoria_gasto=object(), concepto="Carne", valor=Decimal("90000"),
                cubre_desde=self.vie, cubre_hasta=self.sab,
            )
        porcion.objects.filter.return_value.delete.assert_called_once()
        self.assertEqual([c.kwargs["valor"] for c in porcion.call_args_list], [Decimal("45000"), Decimal("45000")])

    def test_volver_a_diario_quita_las_porciones(self):
        gasto = SimpleNamespace(
            cubre_desde=self.vie, cubre_hasta=self.sab, fecha=datetime(2026, 11, 5, 12), valor=Decimal("120000"),
            es_repartido=False, save=mock.Mock(),
        )
        with mock.patch.object(services.transaction, "atomic"), \
             mock.patch.object(services, "GastoPorcion") as porcion:
            services.editar_gasto(gasto=gasto, categoria_gasto=object(), concepto="Carne", valor=Decimal("120000"))
        porcion.objects.filter.return_value.delete.assert_called_once()
        porcion.objects.bulk_create.assert_not_called()

    def test_valor_del_periodo_solo_cuenta_las_porciones_de_esos_dias(self):
        from apps.gastos.views import _valor_en_periodo

        compra = SimpleNamespace(es_repartido=True, porciones=SimpleNamespace(all=lambda: [
            SimpleNamespace(fecha=self.vie, valor=Decimal("60000")),
            SimpleNamespace(fecha=self.sab, valor=Decimal("60000")),
        ]))
        self.assertEqual(_valor_en_periodo(compra, self.vie, self.vie), Decimal("60000"))
        self.assertEqual(_valor_en_periodo(compra, self.jue, self.sab), Decimal("120000"))
        self.assertEqual(_valor_en_periodo(compra, self.jue, self.jue), Decimal("0"))
        diario = SimpleNamespace(es_repartido=False, valor=Decimal("5000"))
        self.assertEqual(_valor_en_periodo(diario, self.jue, self.jue), Decimal("5000"))


class CategoriasFijasTests(SimpleTestCase):
    def test_etiquetas_del_excel_van_a_su_categoria_fija(self):
        from apps.gastos.categorias import categoria_fija_para

        self.assertEqual(categoria_fija_para("POLLO"), "Pollo")
        self.assertEqual(categoria_fija_para("Fruver"), "Fruver")
        self.assertEqual(categoria_fija_para("OTROS Y DESECHABLES"), "Desechables")
        self.assertEqual(categoria_fija_para("LUZ Y AGUA"), "Servicios")
        self.assertEqual(categoria_fija_para("gas"), "Servicios")
        self.assertEqual(categoria_fija_para("COMPUTADOR"), "Otros")
        self.assertEqual(categoria_fija_para("COMIDA KODA"), "Otros")
        self.assertEqual(categoria_fija_para(""), "Otros")

    def test_no_se_crean_categorias_libres(self):
        from apps.gastos.services import crear_categoria_gasto

        with self.assertRaises(ValidationError):
            crear_categoria_gasto(nombre="Insumos")

    def test_las_fijas_no_se_renombran(self):
        from types import SimpleNamespace

        from apps.gastos.services import editar_categoria_gasto

        with self.assertRaises(ValidationError):
            editar_categoria_gasto(categoria_gasto=SimpleNamespace(pk=1, nombre="Pollo"), nombre="Aves")


class PermisoEditarGastoTests(SimpleTestCase):
    """Solo el administrador registra y corrige gastos: el encargado de pedidos
    y el cocinero no."""

    def test_registrar_y_editar_son_solo_del_administrador(self):
        from apps.gastos.views import GastoUpdateView, RegistrarGastoView

        self.assertEqual(GastoUpdateView.roles_permitidos, ())
        self.assertEqual(RegistrarGastoView.roles_permitidos, ())

    def test_el_encargado_sigue_viendo_la_lista(self):
        from apps.gastos.views import GastoListView
        from apps.usuarios.models import Usuario

        self.assertIn(Usuario.Rol.ENCARGADO_PEDIDOS, GastoListView.roles_permitidos)

    def test_quien_puede_registrar(self):
        from apps.usuarios.models import Usuario

        for rol, puede in (
            (Usuario.Rol.ADMINISTRADOR, True), (Usuario.Rol.ENCARGADO_PEDIDOS, False), (Usuario.Rol.COCINERO, False),
        ):
            with self.subTest(rol=rol):
                self.assertEqual(Usuario(rol=rol).puede_registrar_gastos, puede)
        self.assertTrue(Usuario(rol=Usuario.Rol.COCINERO, is_superuser=True).puede_registrar_gastos)
