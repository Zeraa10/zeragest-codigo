"""Expone las preferencias activas a todas las plantillas."""
from django.conf import settings

from .constantes import MONEDAS, TEMAS, datos_moneda
from .seleccion import idioma_actual, moneda_actual, tema_actual


def preferencias(request):
    moneda_cod = moneda_actual(request)
    tema = tema_actual(request)
    return {
        "pref_idioma": idioma_actual(request),
        "pref_idiomas": settings.LANGUAGES,
        "pref_tema": tema,
        "pref_temas": TEMAS,
        "pref_tema_oscuro": any(t["clave"] == tema and t["oscuro"] for t in TEMAS),
        "pref_moneda_codigo": moneda_cod,
        "pref_moneda": datos_moneda(moneda_cod),
        "pref_monedas": MONEDAS,
    }
