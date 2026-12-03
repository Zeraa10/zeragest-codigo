"""Deja el ítem de WhatsApp del menú con un contador real en todas las páginas."""
from apps.usuarios.models import Usuario
from apps.whatsapp_bot.models import Conversacion

ROLES_WHATSAPP = {Usuario.Rol.ADMINISTRADOR, Usuario.Rol.ENCARGADO_PEDIDOS}


def whatsapp(request):
    usuario = getattr(request, "user", None)
    if usuario is None or not usuario.is_authenticated:
        return {}
    if not (usuario.is_superuser or usuario.rol in ROLES_WHATSAPP):
        return {}

    return {
        "whatsapp_espera_humano": Conversacion.objects.filter(
            estado=Conversacion.Estado.ESPERA_HUMANO
        ).count(),
    }
