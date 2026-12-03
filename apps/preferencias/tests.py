from decimal import Decimal

from django.test import SimpleTestCase

from apps.preferencias.widgets import DineroInput


class DineroInputTests(SimpleTestCase):
    def test_quita_los_decimales_en_cero(self):
        w = DineroInput()
        self.assertEqual(w.format_value(Decimal("16000.00")), "16000")
        self.assertEqual(w.format_value("5000.00"), "5000")

    def test_conserva_decimales_reales_y_vacios(self):
        w = DineroInput()
        self.assertEqual(w.format_value(Decimal("1500.50")), "1500.50")
        self.assertIsNone(w.format_value(None))
        self.assertIsNone(w.format_value(""))

    def test_atributos_por_defecto_y_extra(self):
        w = DineroInput(attrs={"min": "0"})
        self.assertEqual(w.attrs["step"], "any")
        self.assertEqual(w.attrs["inputmode"], "decimal")
        self.assertEqual(w.attrs["min"], "0")
