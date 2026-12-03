"""
Catálogos de las preferencias configurables de ZeraGest.

Nada de esto toca la base de datos: son opciones fijas que el usuario elige
desde Configuración → Preferencias y se guardan en su sesión / cookie.
"""
from django.utils.translation import gettext_lazy as _

# --------------------------------------------------------------------------
# Idiomas (los valores reales viven en settings.LANGUAGES)
# --------------------------------------------------------------------------
IDIOMA_DEFECTO = "es"

# --------------------------------------------------------------------------
# Temas de color. La paleta real (variables CSS) está en static/css/tokens.css
# bajo el selector :root[data-tema="<clave>"]. Aquí solo va lo que necesita la
# pantalla de preferencias para dibujar el muestrario.
# --------------------------------------------------------------------------
TEMA_DEFECTO = "indigo"

TEMAS = [
    {
        "clave": "indigo",
        "nombre": _("Índigo (original)"),
        "muestras": ["#2f2e83", "#33b3c4", "#f4f5fb"],
        "oscuro": False,
    },
    {
        "clave": "esmeralda",
        "nombre": _("Esmeralda"),
        "muestras": ["#0f766e", "#f59e0b", "#f2f7f5"],
        "oscuro": False,
    },
    {
        "clave": "vino",
        "nombre": _("Vino"),
        "muestras": ["#9d174d", "#fb7185", "#faf3f5"],
        "oscuro": False,
    },
    {
        "clave": "atardecer",
        "nombre": _("Atardecer"),
        "muestras": ["#c2410c", "#0ea5e9", "#fbf5f0"],
        "oscuro": False,
    },
    {
        "clave": "grafito",
        "nombre": _("Grafito"),
        "muestras": ["#334155", "#38bdf8", "#f1f5f9"],
        "oscuro": False,
    },
    {
        "clave": "oscuro",
        "nombre": _("Oscuro"),
        "muestras": ["#818cf8", "#22d3ee", "#151521"],
        "oscuro": True,
    },
]

CLAVES_TEMA = {t["clave"] for t in TEMAS}

# --------------------------------------------------------------------------
# Monedas. Solo cambian el símbolo y el formato de los importes que se
# muestran; NO se aplica ninguna tasa de cambio y los valores guardados en la
# base no se modifican.
# --------------------------------------------------------------------------
MONEDA_DEFECTO = "COP"

MONEDAS = {
    "COP": {
        "codigo": "COP",
        "nombre": _("Peso colombiano"),
        "simbolo": "$",
        "decimales": 0,
        "sep_miles": ".",
        "sep_decimal": ",",
        "simbolo_antes": True,
    },
    "USD": {
        "codigo": "USD",
        "nombre": _("Dólar estadounidense"),
        "simbolo": "US$",
        "decimales": 2,
        "sep_miles": ",",
        "sep_decimal": ".",
        "simbolo_antes": True,
    },
    "EUR": {
        "codigo": "EUR",
        "nombre": _("Euro"),
        "simbolo": "€",
        "decimales": 2,
        "sep_miles": ".",
        "sep_decimal": ",",
        "simbolo_antes": False,
    },
}


def moneda_valida(codigo):
    return codigo in MONEDAS


def datos_moneda(codigo):
    return MONEDAS.get(codigo, MONEDAS[MONEDA_DEFECTO])


def formatear_dinero(valor, codigo=MONEDA_DEFECTO):
    """
    Devuelve el importe como texto según la moneda: símbolo + separador de
    miles + decimales. Es puramente de presentación.

    Ej. formatear_dinero(1234567, "COP") -> "$1.234.567"
        formatear_dinero(1234.5,  "USD") -> "US$1,234.50"
        formatear_dinero(1234.5,  "EUR") -> "1.234,50 €"
    """
    m = datos_moneda(codigo)
    try:
        numero = float(valor or 0)
    except (TypeError, ValueError):
        numero = 0.0

    negativo = numero < 0
    numero = abs(numero)
    entero = int(numero)
    entero_txt = f"{entero:,}".replace(",", m["sep_miles"])

    if m["decimales"]:
        decimal = round(numero - entero, m["decimales"])
        dec_txt = f"{decimal:.{m['decimales']}f}"[2:]
        cuerpo = f"{entero_txt}{m['sep_decimal']}{dec_txt}"
    else:
        cuerpo = entero_txt

    if m["simbolo_antes"]:
        texto = f"{m['simbolo']}{cuerpo}"
    else:
        texto = f"{cuerpo} {m['simbolo']}"

    return f"-{texto}" if negativo else texto
