"""Vistas del módulo Notificaciones.

Cada usuario ve y gestiona únicamente sus propias notificaciones.
La lógica vive en `services.py`; aquí solo se orquesta.
"""
import json
import re

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.formats import date_format
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.decorators.cache import cache_control
from django.views.decorators.http import require_POST
from django.views.generic import ListView, TemplateView

from apps.usuarios.permisos import RolRequeridoMixin, rol_requerido

from .models import Notificacion, PushSuscripcion
from .monitoreo import PREFIJO_ALERTA, alertas_pendientes, chequeos_salud, marcar_alertas_revisadas
from .push import enviar_a_usuarios, push_configurado
from .services import marcar_leida, marcar_todas_leidas, sonido_de


def _redirigir_seguro(request, por_defecto):
    destino = request.POST.get("next") or request.GET.get("next")
    if destino and url_has_allowed_host_and_scheme(
        destino, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(destino)
    return redirect(por_defecto)


class NotificacionListView(LoginRequiredMixin, ListView):
    template_name = "notificaciones/notificacion_list.html"
    context_object_name = "notificaciones"
    paginate_by = 20

    def get_queryset(self):
        qs = Notificacion.objects.filter(usuario=self.request.user).select_related(
            "pedido"
        )
        self.solo_no_leidas = self.request.GET.get("ver") != "todas"
        if self.solo_no_leidas:
            qs = qs.filter(leida=False)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Notificaciones"
        ctx["solo_no_leidas"] = self.solo_no_leidas
        ctx["push_configurado"] = push_configurado()
        ctx["vapid_publica"] = settings.VAPID_PUBLIC_KEY
        return ctx


def _notif_del_usuario(request, pk):
    return get_object_or_404(Notificacion, pk=pk, usuario=request.user)


@login_required
@require_POST
def notificacion_marcar_leida(request, pk):
    marcar_leida(_notif_del_usuario(request, pk))
    return _redirigir_seguro(request, "notificaciones:lista")


@login_required
@require_POST
def notificacion_marcar_todas(request):
    n = marcar_todas_leidas(request.user)
    messages.success(request, f"{n} notificación{'es' if n != 1 else ''} marcada{'s' if n != 1 else ''} como leída{'s' if n != 1 else ''}.")
    return _redirigir_seguro(request, "notificaciones:lista")


@login_required
def notificacion_nuevas(request):
    """JSON para la campana en vivo: las notificaciones sin leer con id mayor
    que `desde` (la última que ya conoce la página) y el conteo actualizado.
    El navegador lo consulta cada pocos segundos."""
    try:
        desde = max(int(request.GET.get("desde", 0)), 0)
    except ValueError:
        desde = 0
    propias = Notificacion.objects.filter(usuario=request.user)
    nuevas = propias.filter(pk__gt=desde, leida=False).order_by("pk")[:20]
    return JsonResponse({
        "no_leidas": propias.filter(leida=False).count(),
        "nuevas": [
            {
                "id": n.pk,
                "mensaje": n.mensaje,
                "meta": f"{n.get_tipo_display()} · {date_format(n.fecha, 'd/m/Y H:i')}",
                "url": reverse("notificaciones:abrir", args=[n.pk]),
                "sonido": sonido_de(n),
            }
            for n in nuevas
        ],
    })


# El `@lid` es parte del número: sin él, el enlace abría un chat vacío.
_NUMERO_WHATSAPP = re.compile(r"WhatsApp (\d{7,15}(?:@lid)?)")


def destino_notificacion(notif: Notificacion) -> str:
    """A dónde lleva una notificación: su pedido, la pantalla «Pagos
    reportados» o el chat de WhatsApp de ese número.

    La tabla `notificacion` no guarda un enlace, así que los avisos del bot se
    reconocen por su texto (ver `notificar_pago_reportado`,
    `notificar_traspaso_whatsapp` y `notificar_imagen_whatsapp`)."""
    if notif.pedido_id:
        return reverse("pedidos:pedido_detail", args=[notif.pedido_id])
    if notif.mensaje.startswith(PREFIJO_ALERTA):
        return reverse("notificaciones:salud")
    if notif.mensaje.startswith("Pago reportado"):
        return reverse("whatsapp:pagos_reportados")
    coincidencia = _NUMERO_WHATSAPP.search(notif.mensaje)
    if coincidencia:
        return reverse("whatsapp:conversacion_panel", args=[coincidencia.group(1)])
    return reverse("notificaciones:lista")


@login_required
def notificacion_abrir(request, pk):
    """Marca la notificación como leída y lleva a donde se atiende."""
    notif = _notif_del_usuario(request, pk)
    if not notif.leida:
        marcar_leida(notif)
    return redirect(destino_notificacion(notif))


# --------------------------------------------------------------------------- #
#  Notificaciones push en este dispositivo
# --------------------------------------------------------------------------- #
def _json(request):
    try:
        return json.loads(request.body or b"{}")
    except ValueError:
        return {}


@login_required
@require_POST
def push_suscribir(request):
    """El navegador aceptó el permiso: guarda (o pasa a este usuario) su
    suscripción. Un mismo equipo usado por otra persona queda a nombre de
    quien inició sesión ahora."""
    datos = _json(request)
    endpoint = (datos.get("endpoint") or "").strip()
    claves = datos.get("keys") or {}
    if not endpoint.startswith("https://") or not claves.get("p256dh") or not claves.get("auth"):
        return JsonResponse({"error": "Suscripción inválida."}, status=400)
    PushSuscripcion.objects.update_or_create(
        endpoint=endpoint[:1000],
        defaults={
            "usuario": request.user,
            "p256dh": claves["p256dh"][:200],
            "auth": claves["auth"][:100],
            "navegador": request.headers.get("User-Agent", "")[:200],
        },
    )
    return JsonResponse({"ok": True}, status=201)


@login_required
@require_POST
def push_desuscribir(request):
    endpoint = (_json(request).get("endpoint") or "").strip()
    PushSuscripcion.objects.filter(usuario=request.user, endpoint=endpoint).delete()
    return JsonResponse({"ok": True})


@login_required
@require_POST
def push_probar(request):
    """Notificación de prueba a los dispositivos de este usuario."""
    enviados = enviar_a_usuarios([(request.user.pk, {
        "titulo": "ZeraGest",
        "cuerpo": "✅ Las notificaciones llegan a este dispositivo.",
        "url": reverse("notificaciones:lista"),
        "tag": "prueba",
    })])
    return JsonResponse({"enviados": enviados})


@cache_control(no_cache=True, max_age=0)
def service_worker(request):
    """`/sw.js` en la raíz: así su alcance es todo el sitio. Se arma con una
    plantilla para usar las rutas de los íconos con huella de `static`."""
    return render(request, "notificaciones/sw.js", content_type="application/javascript")


# --------------------------------------------------------------------------- #
#  Salud del sistema (solo ADMINISTRADOR)
# --------------------------------------------------------------------------- #
class SaludView(RolRequeridoMixin, TemplateView):
    roles_permitidos = ()
    template_name = "notificaciones/salud.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Salud del sistema"
        ctx["chequeos"] = chequeos_salud()
        ctx["alertas"] = alertas_pendientes()[:15]
        ctx["dispositivos"] = PushSuscripcion.objects.select_related("usuario").order_by("-creada_en")
        return ctx


@require_POST
@rol_requerido()
def alertas_revisadas(request):
    """«Marcar como revisadas» en Salud del sistema (solo ADMINISTRADOR)."""
    n = marcar_alertas_revisadas()
    messages.success(
        request,
        _("Alertas marcadas como revisadas.") if n else _("No había alertas por revisar."),
    )
    return redirect("notificaciones:salud")
