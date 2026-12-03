"""
Lectura y escritura de las preferencias del usuario (idioma, tema, moneda).

Orden de prioridad al leer:  sesión  >  cookie  >  valor por defecto.
Todo vive en el navegador del usuario; no se guarda nada en la base de datos.
"""
from django.conf import settings
from django.utils import translation

from .constantes import (
    CLAVES_TEMA,
    IDIOMA_DEFECTO,
    MONEDA_DEFECTO,
    TEMA_DEFECTO,
    moneda_valida,
)

CLAVE_TEMA = "zg_tema"
CLAVE_MONEDA = "zg_moneda"

# Un año de vida para las cookies (en segundos).
VIDA_COOKIE = 60 * 60 * 24 * 365

IDIOMAS_VALIDOS = {codigo for codigo, _ in settings.LANGUAGES}


def _leer(request, clave):
    if clave in request.session:
        return request.session.get(clave)
    return request.COOKIES.get(clave)


def tema_actual(request):
    valor = _leer(request, CLAVE_TEMA)
    return valor if valor in CLAVES_TEMA else TEMA_DEFECTO


def moneda_actual(request):
    valor = _leer(request, CLAVE_MONEDA)
    return valor if moneda_valida(valor) else MONEDA_DEFECTO


def idioma_actual(request):
    actual = translation.get_language()
    if actual:
        base = actual.split("-")[0]
        if base in IDIOMAS_VALIDOS:
            return base
    return IDIOMA_DEFECTO


def aplicar(response, request, *, idioma=None, tema=None, moneda=None):
    """Guarda en sesión + cookie las preferencias indicadas (las que no son None)."""
    if idioma in IDIOMAS_VALIDOS:
        # En Django 4+ el idioma se recuerda por cookie; LocaleMiddleware la lee.
        translation.activate(idioma)
        response.set_cookie(
            settings.LANGUAGE_COOKIE_NAME,
            idioma,
            max_age=VIDA_COOKIE,
            samesite="Lax",
        )

    if tema in CLAVES_TEMA:
        request.session[CLAVE_TEMA] = tema
        response.set_cookie(CLAVE_TEMA, tema, max_age=VIDA_COOKIE, samesite="Lax")

    if moneda_valida(moneda):
        request.session[CLAVE_MONEDA] = moneda
        response.set_cookie(CLAVE_MONEDA, moneda, max_age=VIDA_COOKIE, samesite="Lax")

    return response


def restablecer(response, request):
    """Borra las preferencias: vuelve a español / tema índigo / peso colombiano."""
    for clave in (CLAVE_TEMA, CLAVE_MONEDA):
        request.session.pop(clave, None)
        response.delete_cookie(clave)
    response.delete_cookie(settings.LANGUAGE_COOKIE_NAME)
    translation.activate(IDIOMA_DEFECTO)
    return response
