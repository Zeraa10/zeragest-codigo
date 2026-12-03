"""
Páginas legales públicas de ZeraGest.

No tienen modelos ni requieren sesión: cualquiera (un cliente que escribe por
WhatsApp, un visitante del login) debe poder leerlas. Los datos del
responsable salen de `settings.LEGAL`, que se completa desde el .env.
"""
from datetime import date

from django.conf import settings
from django.views.generic import TemplateView


class PaginaLegalView(TemplateView):
    """Renderiza una página legal con los datos del responsable."""

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        legal = dict(settings.LEGAL)
        try:
            legal["VIGENCIA"] = date.fromisoformat(legal["VIGENCIA"])
        except (TypeError, ValueError):
            pass  # si el .env trae un formato raro, se muestra tal cual
        ctx["legal"] = legal
        return ctx
