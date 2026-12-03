"""
Páginas de error propias (solo se usan con DEBUG=False).

Se dibujan SIN los context processors de la app (notificaciones, WhatsApp),
que consultan la base de datos en cada página: una página de error no debe
depender de la BD, porque a veces el error es justamente que la BD no responde.
Solo se pasan las preferencias (tema de color), que vienen de la cookie.
"""
from django.http import HttpResponseForbidden, HttpResponseNotFound, HttpResponseServerError
from django.template.loader import render_to_string

from apps.preferencias.context_processors import preferencias


def _contexto(request):
    try:
        return preferencias(request)
    except Exception:  # noqa: BLE001  (sin preferencias: tema por defecto)
        return {}


def no_encontrado(request, exception=None):
    return HttpResponseNotFound(render_to_string("404.html", _contexto(request)))


def permiso_denegado(request, exception=None):
    return HttpResponseForbidden(render_to_string("403.html", _contexto(request)))


def error_servidor(request):
    # Sin request ni preferencias: en un 500 no se confía en nada externo.
    return HttpResponseServerError(render_to_string("500.html"))
