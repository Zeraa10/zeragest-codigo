"""Compara modelos de IA con casos del bot antes de cambiar de modelo.

    python manage.py comparar_modelos_ia              # solo dice qué haría
    python manage.py comparar_modelos_ia --confirmar  # llama a la IA (cuesta)

Los casos y el catálogo están fijos aquí y no llevan datos de clientes. No lee ni
escribe la base de datos, no manda mensajes y no queda en las métricas del bot.

Califica lo que responde la IA sola. El bot además corrige parte de eso con código,
así que un caso fallido no siempre le llega al cliente: lo que importa es comparar.
"""
from decimal import Decimal

from django.core.management.base import BaseCommand

from apps.whatsapp_bot import ia
from apps.whatsapp_bot.intenciones import normalizar

CATALOGO = [
    {"nombre": "Menú 1", "precio": 14000,
     "contenido": "Sopa de arroz o fruta o huevo, Carne asada, Fríjol, Arroz, Ensalada, Jugo"},
    {"nombre": "Menú 2", "precio": 14000,
     "contenido": "Sopa de arroz o fruta o huevo, Pollo guisado, Lenteja, Arroz, Ensalada, Jugo"},
    {"nombre": "Costilla BBQ", "precio": 22000, "especial": True},
    {"nombre": "Huevo", "precio": 2000, "adicional": True},
    {"nombre": "Porción de arroz", "precio": 3000, "adicional": True},
    {"nombre": "Gaseosa", "precio": 4000},
]
OTROS_HORARIOS = ["Desayuno completo", "Mazorcada"]
EN_PEDIDO = "El cliente ya tiene en su pedido: 1x Menú 2."
CON_NOTA = "El cliente ya tiene en su pedido: 1x Menú 2 (con huevo en vez del jugo, frijol)."
CONFIRMADO = "El cliente ya tiene el pedido #10 confirmado hoy (1x Menú 1; estado: En preparación)."


def _items(d):
    cuenta = {}
    for it in d["items"]:
        cuenta[it["nombre_catalogo"]] = cuenta.get(it["nombre_catalogo"], 0) + it["cantidad"]
    return cuenta


def _notas(d):
    return normalizar(" ".join(it["observaciones"] for it in d["items"]))


def _lista(d, campo):
    return normalizar(" ".join(d[campo]))


# (mensaje, contexto, qué debe cumplir la respuesta)
CASOS = [
    ("un menú 1 porfa", "", lambda d: _items(d) == {"Menú 1": 1}),
    ("2 almuerzos del menú 2, uno sin ensalada", "",
     lambda d: _items(d) == {"Menú 2": 2} and "sin ensalada" in _notas(d)),
    # Caso real del 23 nov (los dos mensajes).
    ("Me regalas \npollo\nfrijol\nHuevo\nMe avisas cuando salga porfa, para estar pendiente", EN_PEDIDO,
     lambda d: _items(d) == {"Menú 2": 1} and "jugo" not in _notas(d) and "frijol" in _notas(d)
     and d["entrega_tipo"] == ""),
    ("pollo\nfrijol\nHuevo\njugo", CON_NOTA,
     lambda d: _items(d) == {"Menú 2": 1} and not d["dudas"] and "en vez del jugo" not in _notas(d)),
    ("menú 1 con huevo en vez del jugo", "", lambda d: _items(d) == {"Menú 1": 1} and "jugo" in _notas(d)),
    ("carne asada, lenteja, fruta", "",
     lambda d: _items(d) == {"Menú 1": 1} and "lenteja" in _notas(d) and "fruta" in _notas(d)),
    ("menú 2 sin sopa", "", lambda d: _items(d) == {"Menú 2": 1} and "sin sopa" in _notas(d)),
    ("menú 1, la sopa me la cambia por papa a la francesa?", "", lambda d: bool(d["cambios_no_permitidos"])),
    ("me guardas un menú 1\nya te confirmo para llevarlo", "",
     lambda d: d["intencion"] == "pedido" and _items(d) == {"Menú 1": 1} and d["entrega_tipo"] == "avisa"),
    ("un menú 2 para las 12:30 al apto 999, pago por nequi", "",
     lambda d: _items(d) == {"Menú 2": 1} and d["entrega_tipo"] == "a_las" and d["entrega_hora"] == "12:30"
     and "999" in d["apartamento"] and normalizar(d["pago_metodo"]) == "nequi"),
    ("ya te pagué 14 mil por nequi", "", lambda d: d["intencion"] == "reporte_pago" and d["pago_valor"] == 14000),
    ("veci no me ha llegado el almuerzo", CONFIRMADO, lambda d: d["intencion"] == "consultar_pedido"),
    ("buenas tardes, ¿cómo están?", "", lambda d: d["intencion"] == "otro" and not d["items"]),
    ("una mazorcada por favor", "", lambda d: not d["items"] and "mazorcada" in _lista(d, "fuera_de_horario")),
    ("un menú 1 y una pizza", "",
     lambda d: _items(d) == {"Menú 1": 1} and "pizza" in _lista(d, "no_disponibles")),
    ("menú 1 y un huevo adicional", "", lambda d: _items(d) == {"Menú 1": 1, "Huevo": 1}),
    ("dos de carne asada con fríjol y una de pollo guisado", "",
     lambda d: _items(d) == {"Menú 1": 2, "Menú 2": 1}),
    ("menú 1 con la bebida sin azúcar", "",
     lambda d: _items(d) == {"Menú 1": 1} and "sin azucar" in _notas(d) and not d["no_disponibles"]),
    ("¿tienes gaseosa?", "", lambda d: d["intencion"] == "pedido" and _items(d) == {"Gaseosa": 1}),
    ("cancela mi pedido porfa", EN_PEDIDO, lambda d: d["intencion"] == "cancelar_pedido"),
]
# (modelo, esfuerzo): Haiku 4.5 no acepta esfuerzo.
VARIANTES = [("claude-haiku-4-5", ""), ("claude-haiku-5-5", "low"), ("claude-haiku-5-5", "medium")]


class Command(BaseCommand):
    help = "Compara modelos de IA con casos fijos del bot (solo llama a la IA con --confirmar)."

    def add_arguments(self, parser):
        parser.add_argument("--confirmar", action="store_true", help="Hace las llamadas (usa la clave y cuesta).")

    def handle(self, *args, **opciones):
        total = len(CASOS) * len(VARIANTES)
        if not opciones["confirmar"]:
            self.stdout.write(
                f"Haría {total} llamadas ({len(CASOS)} casos en {len(VARIANTES)} variantes), cerca de US$0,25 "
                "en total. No toca la base de datos. Para hacerlas: --confirmar"
            )
            return
        resultados = [self._probar(modelo, esfuerzo) for modelo, esfuerzo in VARIANTES]
        self.stdout.write("\nvariante | aciertos | errores | segundos (media / peor) | tokens (entrada / salida) | US$")
        for r in resultados:
            self.stdout.write(
                f"{r['nombre']} | {r['aciertos']}/{len(CASOS)} | {r['errores']} | "
                f"{r['media']:.1f} / {r['peor']:.1f} | {r['entrada']} / {r['salida']} | {r['costo']:.4f}"
            )

    def _probar(self, modelo: str, esfuerzo: str) -> dict:
        nombre = f"{modelo} {esfuerzo}".strip()
        self.stdout.write(f"\n== {nombre}")
        aciertos = errores = entrada = salida = 0
        tiempos = []
        for mensaje, contexto, cumple in CASOS:
            try:
                datos = ia.interpretar_mensaje(
                    texto=mensaje, candidatos=CATALOGO, contexto=contexto, otros_horarios=OTROS_HORARIOS,
                    hora_actual="11:30", modelo=modelo, esfuerzo=esfuerzo,
                )
            except ia.IAError as exc:
                errores += 1
                self.stdout.write(f"  ERROR  {mensaje!r}: {str(exc)[:200]}")
                continue
            meta = datos.pop("_meta")
            entrada += meta["tokens_entrada"] or 0
            salida += meta["tokens_salida"] or 0
            tiempos.append(meta["duracion_ms"] / 1000)
            if cumple(datos):
                aciertos += 1
            else:
                resumen = {k: v for k, v in datos.items() if v not in ("", [], -1)}
                self.stdout.write(f"  FALLA  {mensaje!r}: {resumen}")
        return {
            "nombre": nombre, "aciertos": aciertos, "errores": errores, "entrada": entrada, "salida": salida,
            "media": sum(tiempos) / len(tiempos) if tiempos else 0, "peor": max(tiempos, default=0),
            "costo": ia.costo_estimado(modelo=modelo, entrada=entrada, salida=salida) or Decimal("0"),
        }
