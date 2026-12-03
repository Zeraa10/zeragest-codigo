"""
Categorías de gasto FIJAS del restaurante (las mismas del Excel de cuentas).

No se crean otras: el detalle va en el concepto del gasto (en «Servicios» se
escribe si fue luz, agua o gas; en «Otros», qué fue). Así los reportes del año
agrupan igual lo cargado desde Excel y lo registrado en la app.
"""
import unicodedata

CATEGORIAS_FIJAS = [
    ("Pollo", "Compras de pollo."),
    ("Carne", "Compras de carne de res y cerdo."),
    ("Fruver", "Frutas, verduras y legumbres."),
    ("Desechables", "Cajas, vasos, cubiertos, bolsas y empaques."),
    ("Servicios", "Luz, agua, gas, internet: en el concepto escribe cuál."),
    ("Sueldos", "Pagos al personal."),
    ("Otros", "Todo lo demás: en el concepto escribe qué fue (ej. computador, comida de Koda)."),
]
NOMBRES_FIJOS = [nombre for nombre, _d in CATEGORIAS_FIJAS]

# Palabras del Excel que van a una categoría distinta de su propio nombre.
_SINONIMOS = {
    "otros y desechables": "Desechables",
    "desechable": "Desechables",
    "verduras": "Fruver",
    "frutas": "Fruver",
    "sueldo": "Sueldos",
    "nomina": "Sueldos",
    "luz": "Servicios",
    "agua": "Servicios",
    "luz y agua": "Servicios",
    "gas": "Servicios",
    "internet": "Servicios",
    "servicio": "Servicios",
}


def _normalizar(texto):
    texto = unicodedata.normalize("NFKD", str(texto or ""))
    return " ".join("".join(c for c in texto if not unicodedata.combining(c)).lower().split())


def categoria_fija_para(texto):
    """'POLLO' -> 'Pollo'; 'LUZ Y AGUA' -> 'Servicios'; 'COMPUTADOR' -> 'Otros'."""
    clave = _normalizar(texto)
    for nombre in NOMBRES_FIJOS:
        if clave == _normalizar(nombre):
            return nombre
    return _SINONIMOS.get(clave, "Otros")
