from decimal import Decimal
from types import SimpleNamespace

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase

from apps.productos.models import Producto
from apps.productos.services import validar_producto_vendible


class ProductoVendibleTests(SimpleTestCase):
    """Solo se vende lo que está activo y disponible."""

    def producto(self, **kw):
        datos = {"nombre": "Bandeja", "estado": Producto.Estado.ACTIVO, "disponible": True}
        datos.update(kw)
        return SimpleNamespace(**datos)

    def test_activo_y_disponible_se_puede_vender(self):
        validar_producto_vendible(self.producto())

    def test_inactivo_no_se_vende(self):
        with self.assertRaises(ValidationError):
            validar_producto_vendible(self.producto(estado=Producto.Estado.INACTIVO))

    def test_agotado_no_se_vende(self):
        with self.assertRaises(ValidationError):
            validar_producto_vendible(self.producto(disponible=False))


class CargaProductosExcelTests(SimpleTestCase):
    """Lectura del Excel de productos (Productos → Cargar desde Excel)."""

    def _leer(self, filas, existentes=()):
        from types import SimpleNamespace
        from unittest import mock

        from apps.productos import carga
        from apps.reportes.exportar import libro_xlsx

        lista = [SimpleNamespace(nombre=n) for n in existentes]
        with mock.patch.object(carga.Producto.objects, "all", return_value=lista):
            return carga.leer_productos(libro_xlsx([("Productos", [carga.COLUMNAS] + filas)]))

    def test_lee_productos_y_marca_los_que_ya_existen(self):
        previa = self._leer(
            [["Almuerzos", "Menú 1", Decimal("14000"), ""], ["Bebidas", "Gaseosa 1.5 L", "$ 7.000", "Coca-Cola"]],
            existentes=["menú 1"],
        )
        self.assertEqual(previa["errores"], [])
        self.assertEqual(previa["filas"], [
            ["Almuerzos", "Menú 1", "14000.00", "", "actualizar"],
            ["Bebidas", "Gaseosa 1.5 L", "7000.00", "Coca-Cola", "nuevo"],
        ])

    def test_nombre_repetido_precio_invalido_y_sin_categoria_son_errores(self):
        previa = self._leer([
            ["Almuerzos", "Menú 1", Decimal("14000"), ""],
            ["Almuerzos", "MENÚ 1", Decimal("15000"), ""],
            ["Almuerzos", "Sopa", "gratis", ""],
            ["", "Jugo", Decimal("1000"), ""],
        ])
        self.assertEqual(len(previa["errores"]), 3)

    def test_no_carga_con_errores(self):
        from apps.productos import carga

        with self.assertRaises(ValidationError):
            carga.cargar_productos(previa={"filas": [], "errores": ["x"]})
