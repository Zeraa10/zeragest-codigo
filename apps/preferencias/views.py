"""
Pantalla de preferencias del usuario: idioma, tema y moneda.

Todo se guarda en sesión + cookie (sin base de datos). Funciona sin JavaScript:
es un formulario normal que hace POST y recarga.
"""
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.shortcuts import redirect
from django.urls import reverse_lazy
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.generic import TemplateView

from . import seleccion
from .constantes import CLAVES_TEMA, MONEDAS


class PreferenciasView(LoginRequiredMixin, TemplateView):
    template_name = "preferencias/preferencias.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = _("Preferencias")
        return ctx


def _destino_seguro(request, por_defecto):
    candidato = request.POST.get("next") or request.GET.get("next") or ""
    if candidato and url_has_allowed_host_and_scheme(
        candidato,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return candidato
    return por_defecto


def guardar_preferencias(request):
    """POST: guarda idioma / tema / moneda, o los restablece si accion=restablecer."""
    if request.method != "POST":
        return redirect("preferencias:preferencias")

    destino = _destino_seguro(request, reverse_lazy("preferencias:preferencias"))
    resp = redirect(destino)

    if request.POST.get("accion") == "restablecer":
        seleccion.restablecer(resp, request)
        messages.success(request, _("Se restablecieron las preferencias por defecto."))
        return resp

    idioma = request.POST.get("idioma")
    tema = request.POST.get("tema")
    moneda = request.POST.get("moneda")

    seleccion.aplicar(
        resp,
        request,
        idioma=idioma if idioma in seleccion.IDIOMAS_VALIDOS else None,
        tema=tema if tema in CLAVES_TEMA else None,
        moneda=moneda if moneda in MONEDAS else None,
    )
    messages.success(request, _("Preferencias actualizadas."))
    return resp
