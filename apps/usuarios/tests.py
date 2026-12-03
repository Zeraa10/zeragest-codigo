from django.contrib.auth import get_user_model
from django.test import Client, RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from .seguridad import ip_cliente


class IpClienteTests(SimpleTestCase):
    """IP que usa django-axes para contar intentos fallidos de login."""

    def setUp(self):
        self.rf = RequestFactory()

    @override_settings(SEGURIDAD_DETRAS_DE_PROXY=False)
    def test_sin_proxy_usa_remote_addr_e_ignora_la_cabecera(self):
        req = self.rf.get("/", REMOTE_ADDR="10.0.0.5", HTTP_X_FORWARDED_FOR="1.2.3.4")
        self.assertEqual(ip_cliente(req), "10.0.0.5")

    @override_settings(SEGURIDAD_DETRAS_DE_PROXY=True)
    def test_detras_de_caddy_usa_la_ip_que_agrego_el_proxy(self):
        # "6.6.6.6" la inventó el cliente; "200.1.2.3" la añadió Caddy (la última).
        req = self.rf.get(
            "/", REMOTE_ADDR="172.18.0.3", HTTP_X_FORWARDED_FOR="6.6.6.6, 200.1.2.3"
        )
        self.assertEqual(ip_cliente(req), "200.1.2.3")

    @override_settings(SEGURIDAD_DETRAS_DE_PROXY=True)
    def test_detras_de_proxy_sin_cabecera_cae_a_remote_addr(self):
        req = self.rf.get("/", REMOTE_ADDR="172.18.0.3")
        self.assertEqual(ip_cliente(req), "172.18.0.3")


@override_settings(AXES_FAILURE_LIMIT=3, SEGURIDAD_DETRAS_DE_PROXY=False)
class BloqueoFuerzaBrutaTests(TestCase):
    """django-axes bloquea usuario + IP tras N contraseñas erradas."""

    CLAVE = "Clave-Muy-Segura-2026"

    def setUp(self):
        self.usuario = get_user_model().objects.create_user(
            username="cajera_prueba", password=self.CLAVE
        )
        self.url = reverse("login")

    def _intentar(self, clave, ip="190.0.0.1"):
        return self.client.post(
            self.url, {"username": "cajera_prueba", "password": clave}, REMOTE_ADDR=ip
        )

    def test_tras_el_limite_de_fallos_queda_bloqueado_aunque_la_clave_sea_correcta(self):
        for _ in range(3):
            self._intentar("mala")
        resp = self._intentar(self.CLAVE)
        self.assertEqual(resp.status_code, 429)
        self.assertContains(resp, "Acceso bloqueado temporalmente", status_code=429)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_el_bloqueo_no_afecta_al_mismo_usuario_desde_otra_ip(self):
        for _ in range(3):
            self._intentar("mala", ip="190.0.0.1")
        resp = self._intentar(self.CLAVE, ip="181.0.0.9")
        self.assertEqual(resp.status_code, 302)

    def test_login_correcto_antes_del_limite_reinicia_el_contador(self):
        self._intentar("mala")
        self._intentar("mala")
        self.assertEqual(self._intentar(self.CLAVE).status_code, 302)
        self.client.logout()
        self._intentar("mala")
        self._intentar("mala")
        self.assertEqual(self._intentar(self.CLAVE).status_code, 302)

    def test_la_pantalla_de_login_enlaza_las_paginas_legales(self):
        resp = self.client.get(self.url)
        self.assertContains(resp, reverse("legal:privacidad"))
        self.assertContains(resp, reverse("legal:terminos"))
        self.assertContains(resp, reverse("legal:cookies"))


@override_settings(AXES_FAILURE_LIMIT=3, SEGURIDAD_DETRAS_DE_PROXY=False)
class DesbloquearUsuarioTests(TestCase):
    """Botón «Desbloquear» del módulo Usuarios."""

    CLAVE = "Clave-Muy-Segura-2026"

    def setUp(self):
        from .models import Usuario

        User = get_user_model()
        self.bloqueado = User.objects.create_user(username="mesero_b", password=self.CLAVE)
        self.admin = User.objects.create_user(
            username="admin_b", password=self.CLAVE, rol=Usuario.Rol.ADMINISTRADOR
        )
        for _ in range(3):
            self.client.post(
                reverse("login"),
                {"username": "mesero_b", "password": "mala"},
                REMOTE_ADDR="190.0.0.1",
            )

    def test_el_servicio_detecta_quien_esta_bloqueado(self):
        from .services import usuarios_bloqueados

        self.assertEqual(
            usuarios_bloqueados(usernames=["mesero_b", "admin_b"]), {"mesero_b"}
        )

    def test_el_admin_desbloquea_y_el_usuario_puede_entrar(self):
        from .services import usuarios_bloqueados

        admin = Client()
        admin.force_login(self.admin)
        resp = admin.post(reverse("usuarios:desbloquear", args=[self.bloqueado.pk]))
        self.assertRedirects(resp, reverse("usuarios:lista"), fetch_redirect_response=False)
        self.assertEqual(usuarios_bloqueados(usernames=["mesero_b"]), set())

        resp = Client().post(
            reverse("login"),
            {"username": "mesero_b", "password": self.CLAVE},
            REMOTE_ADDR="190.0.0.1",
        )
        self.assertEqual(resp.status_code, 302)

    def test_un_usuario_sin_rol_admin_no_puede_desbloquear(self):
        otro = Client()
        otro.force_login(self.bloqueado)
        otro.post(reverse("usuarios:desbloquear", args=[self.bloqueado.pk]))
        from .services import usuarios_bloqueados

        self.assertEqual(usuarios_bloqueados(usernames=["mesero_b"]), {"mesero_b"})

    def test_desbloquear_solo_acepta_post(self):
        admin = Client()
        admin.force_login(self.admin)
        resp = admin.get(reverse("usuarios:desbloquear", args=[self.bloqueado.pk]))
        self.assertEqual(resp.status_code, 405)
