from django.test import TestCase, override_settings
from django.urls import reverse

LEGAL_PRUEBA = {
    "RESPONSABLE": "Restaurante de Prueba",
    "DOCUMENTO": "NIT 900.123.456-7",
    "DIRECCION": "Calle 1 No. 2-3",
    "CIUDAD": "Bogotá",
    "CORREO": "datos@prueba.co",
    "TELEFONO": "+57 300 000 0000",
    "VIGENCIA": "2026-09-29",
}


@override_settings(LEGAL=LEGAL_PRUEBA)
class PaginasLegalesTests(TestCase):
    def test_las_paginas_legales_son_publicas(self):
        for nombre in ("privacidad", "terminos", "cookies"):
            with self.subTest(pagina=nombre):
                resp = self.client.get(reverse(f"legal:{nombre}"))
                self.assertEqual(resp.status_code, 200)

    def test_la_politica_muestra_los_datos_del_responsable(self):
        resp = self.client.get(reverse("legal:privacidad"))
        self.assertContains(resp, "Restaurante de Prueba")
        self.assertContains(resp, "NIT 900.123.456-7")
        self.assertContains(resp, "datos@prueba.co")
        self.assertContains(resp, "Ley Estatutaria 1581 de 2012")

    def test_la_vigencia_se_muestra_como_fecha_legible(self):
        resp = self.client.get(reverse("legal:terminos"))
        self.assertContains(resp, "29 de septiembre de 2026")

    @override_settings(LEGAL={**LEGAL_PRUEBA, "VIGENCIA": "no-es-fecha"})
    def test_una_vigencia_invalida_no_rompe_la_pagina(self):
        resp = self.client.get(reverse("legal:cookies"))
        self.assertEqual(resp.status_code, 200)
