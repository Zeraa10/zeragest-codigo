"""
Etiqueta {% dinero valor %} para mostrar importes según la moneda elegida.

Reemplaza al viejo patrón  ${{ valor|floatformat:0|intcomma }}.
Es solo presentación: no cambia el valor ni aplica tasa de cambio.
"""
from django import template

from apps.preferencias.constantes import MONEDA_DEFECTO, formatear_dinero

register = template.Library()


@register.simple_tag(takes_context=True)
def dinero(context, valor, codigo=None):
    if codigo is None:
        datos = context.get("pref_moneda")
        codigo = datos["codigo"] if datos else MONEDA_DEFECTO
    return formatear_dinero(valor, codigo)


@register.filter(name="dinero")
def dinero_filtro(valor, codigo=MONEDA_DEFECTO):
    """Variante como filtro para casos sueltos: {{ valor|dinero:pref_moneda_codigo }}."""
    return formatear_dinero(valor, codigo or MONEDA_DEFECTO)
