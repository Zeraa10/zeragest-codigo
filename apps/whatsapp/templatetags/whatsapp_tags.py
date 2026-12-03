"""Filtros de plantilla del panel de WhatsApp."""
import re

from django import template
from django.utils.html import escape
from django.utils.safestring import mark_safe

register = template.Library()

# Mismas reglas que WhatsApp: el marcador abre y cierra sin espacio por dentro
# y no va pegado a una letra por fuera (así «hola_mundo» o «2*3*4» no cambian).
_FORMATOS = [
    (re.compile(r"(?<![\w*])\*(?=\S)([^*\n]+?)(?<=\S)\*(?![\w*])"), r"<strong>\1</strong>"),
    (re.compile(r"(?<![\w_])_(?=\S)([^_\n]+?)(?<=\S)_(?![\w_])"), r"<em>\1</em>"),
    (re.compile(r"(?<![\w~])~(?=\S)([^~\n]+?)(?<=\S)~(?![\w~])"), r"<s>\1</s>"),
]


@register.filter
def formato_wa(texto):
    """Texto de un mensaje → HTML seguro con *negrita*, _cursiva_ y ~tachado~
    como se ven en WhatsApp. Primero se escapa todo; solo se añaden etiquetas
    propias, nunca HTML del mensaje."""
    html = escape(texto or "")
    for patron, reemplazo in _FORMATOS:
        html = patron.sub(reemplazo, html)
    return mark_safe(html.replace("\n", "<br>"))


@register.filter
def sin_formato_wa(texto):
    """Quita los marcadores de formato (para extractos de una línea)."""
    texto = texto or ""
    for patron, _ in _FORMATOS:
        texto = patron.sub(r"\1", texto)
    return texto
