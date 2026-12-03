"""
Rutas raíz de ZeraGest.

Cada app expone su propio `urls.py` con `app_name`; aquí solo se incluyen.
La autenticación usa las vistas integradas de Django con plantillas propias.
"""
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path
from django.views.generic import TemplateView

from apps.notificaciones.views import service_worker
from apps.usuarios.forms import CambiarPasswordForm, LoginForm, RestablecerPasswordOlvidadaForm
from apps.usuarios.views import ConfiguracionView, DashboardView

urlpatterns = [
    # Ruta configurable (ADMIN_URL en el .env): en producción no debe ser la
    # obvia "/admin/", que es la primera que prueban los robots.
    path(settings.ADMIN_URL, admin.site.urls),

    # Manifiesto web: nombre, colores e íconos al «Agregar a pantalla de inicio».
    path(
        "manifest.webmanifest",
        TemplateView.as_view(
            template_name="manifest.webmanifest", content_type="application/manifest+json"
        ),
        name="manifest",
    ),
    # Service worker de las notificaciones push: debe vivir en la raíz para
    # que su alcance sea todo el sitio.
    path("sw.js", service_worker, name="service_worker"),

    # Páginas legales públicas (no requieren sesión)
    path("legal/", include("apps.legal.urls")),

    # Autenticación
    path(
        "ingresar/",
        auth_views.LoginView.as_view(
            form_class=LoginForm, redirect_authenticated_user=True
        ),
        name="login",
    ),
    path("salir/", auth_views.LogoutView.as_view(), name="logout"),

    # Cambiar mi contraseña (usuario con sesión iniciada)
    path(
        "cuenta/clave/",
        auth_views.PasswordChangeView.as_view(form_class=CambiarPasswordForm),
        name="password_change",
    ),
    path(
        "cuenta/clave/hecho/",
        auth_views.PasswordChangeDoneView.as_view(),
        name="password_change_done",
    ),

    # Recuperar contraseña olvidada (sin sesión iniciada)
    path(
        "cuenta/recuperar/",
        auth_views.PasswordResetView.as_view(),
        name="password_reset",
    ),
    path(
        "cuenta/recuperar/enviado/",
        auth_views.PasswordResetDoneView.as_view(),
        name="password_reset_done",
    ),
    path(
        "cuenta/recuperar/<uidb64>/<token>/",
        auth_views.PasswordResetConfirmView.as_view(
            form_class=RestablecerPasswordOlvidadaForm
        ),
        name="password_reset_confirm",
    ),
    path(
        "cuenta/recuperar/hecho/",
        auth_views.PasswordResetCompleteView.as_view(),
        name="password_reset_complete",
    ),

    # Aplicación
    path("", DashboardView.as_view(), name="dashboard"),
    path("configuracion/", ConfiguracionView.as_view(), name="configuracion"),
    path("preferencias/", include("apps.preferencias.urls")),
    path("pedidos/", include("apps.pedidos.urls")),
    path("clientes/", include("apps.clientes.urls")),
    path("productos/", include("apps.productos.urls")),
    path("pagos/", include("apps.pagos.urls")),
    path("gastos/", include("apps.gastos.urls")),
    path("reportes/", include("apps.reportes.urls")),
    path("whatsapp/", include("apps.whatsapp.urls")),
    path("notificaciones/", include("apps.notificaciones.urls")),

    # Integraciones externas (webhooks). El webhook de WhatsApp no lleva sesión
    # ni CSRF: se autentica con la firma HMAC de Meta.
    path("integraciones/whatsapp/", include("apps.whatsapp_bot.urls")),
    path("usuarios/", include("apps.usuarios.urls")),
]

# Páginas de error con el diseño de ZeraGest (activas con DEBUG=False).
handler403 = "config.errores.permiso_denegado"
handler404 = "config.errores.no_encontrado"
handler500 = "config.errores.error_servidor"

# En desarrollo, Django sirve los archivos subidos (MEDIA). En producción lo
# hace el servidor web y esta línea no añade nada.
if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
