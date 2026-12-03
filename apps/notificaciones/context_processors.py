"""Deja la campana del topbar con datos reales en todas las páginas."""
from django.db.models import Max

from .models import Notificacion

RECIENTES = 8


def notificaciones(request):
    usuario = getattr(request, "user", None)
    if usuario is None or not usuario.is_authenticated:
        return {}

    propias = Notificacion.objects.filter(usuario=usuario).select_related("pedido")
    return {
        "notificaciones_no_leidas": propias.filter(leida=False).count(),
        "notificaciones_recientes": list(propias[:RECIENTES]),
        # Desde dónde la campana en vivo pregunta por notificaciones nuevas.
        "notificaciones_ultimo_id": propias.aggregate(m=Max("pk"))["m"] or 0,
    }
