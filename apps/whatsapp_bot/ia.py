"""Intérprete de mensajes con IA — Fase 4.

Un único llamado a Claude Haiku con salida JSON estructurada (sin bucle de
herramientas: es clasificar + extraer, no un agente). El modelo **nunca**
decide un `producto_id`: solo puede repetir, tal cual, uno de los nombres del
catálogo vigente que se le manda en el prompt. `services.py` es quien resuelve
esos nombres a productos reales y descarta cualquier cosa que no coincida
exactamente — así "solo se aceptan producto_id reales" (decisión bloqueada).

Si la llamada falla (red, clave, límite, JSON inválido), se traduce a
`IAError`: el llamador lo trata igual que "no entendí", nunca tira el bot.
"""
from __future__ import annotations

import json
import logging
import time
from decimal import Decimal

from django.conf import settings

logger = logging.getLogger("apps.whatsapp_bot.ia")


class IAError(Exception):
    """La llamada a la IA no se pudo completar (red, clave, parseo)."""


ESQUEMA_INTERPRETACION = {
    "type": "object",
    "properties": {
        "intencion": {"type": "string", "enum": ["pedido", "corregir_pedido", "consultar_pedido", "reporte_pago", "cancelar_pedido", "otro"]},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "nombre_catalogo": {"type": "string"},
                    "cantidad": {"type": "integer"},
                    "observaciones": {"type": "string"},
                },
                "required": ["nombre_catalogo", "cantidad", "observaciones"],
                "additionalProperties": False,
            },
        },
        "dudas": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "dijo": {"type": "string"},
                    "cantidad": {"type": "integer"},
                    "observaciones": {"type": "string"},
                    "opciones": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["dijo", "cantidad", "observaciones", "opciones"],
                "additionalProperties": False,
            },
        },
        "fuera_de_horario": {"type": "array", "items": {"type": "string"}},
        "no_disponibles": {"type": "array", "items": {"type": "string"}},
        "cambios_no_permitidos": {"type": "array", "items": {"type": "string"}},
        "quitar_items": {"type": "array", "items": {"type": "string"}},
        "entrega_tipo": {"type": "string", "enum": ["", "pronto", "antes", "a_las", "despues", "avisa"]},
        "entrega_hora": {"type": "string"},
        "apartamento": {"type": "string"},
        "pago_metodo": {"type": "string"},
        "pago_valor": {"type": "number"},
        "pago_referencia": {"type": "string"},
    },
    "required": [
        "intencion", "items", "dudas", "fuera_de_horario", "no_disponibles", "cambios_no_permitidos", "quitar_items",
        "entrega_tipo", "entrega_hora", "apartamento",
        "pago_metodo", "pago_valor", "pago_referencia",
    ],
    "additionalProperties": False,
}


# USD por millón de tokens (entrada, salida), para estimar el gasto: no reemplaza la
# factura. Los de Haiku 5.5 valen hasta 100.000 tokens por mensaje; el bot usa muchos
# menos. Un modelo que no esté aquí se estima con el más caro, para no quedarse corto.
PRECIOS_POR_MILLON = {
    "claude-haiku-4-5": (Decimal("1.00"), Decimal("5.00")),
    "claude-haiku-5-5": (Decimal("0.10"), Decimal("0.50")),
}
# Haiku 5.5 piensa antes de responder y eso cuenta en el tope: con uno ajustado, el JSON
# salía cortado. Es un límite, no un gasto: solo se paga lo que responde.
MAX_TOKENS_MENSAJE = 8192
MAX_TOKENS_IMAGEN = 4096


def costo_estimado(*, modelo: str, entrada: int, salida: int) -> Decimal:
    """Costo aproximado en USD de esos tokens con ese modelo."""
    de_entrada, de_salida = PRECIOS_POR_MILLON.get(modelo) or max(PRECIOS_POR_MILLON.values())
    return (Decimal(entrada) * de_entrada + Decimal(salida) * de_salida) / Decimal("1000000")


def _con_esfuerzo(modelo: str, esfuerzo: str | None) -> dict:
    """Cuánto piensa antes de responder. Haiku 4.5 da error si se le manda."""
    if not modelo.startswith("claude-haiku-5"):
        return {}
    return {"effort": esfuerzo or config_ia().get("ESFUERZO") or "low"}


def config_ia() -> dict:
    return getattr(settings, "WHATSAPP_IA", {}) or {}


def ia_habilitada() -> bool:
    return bool(config_ia().get("ENABLED"))


def _cliente_ia():
    """Aparte para poder sustituirlo (mock) en las pruebas sin tocar la red.

    La clave (`ANTHROPIC_API_KEY`) la resuelve el SDK directo del entorno.
    """
    import anthropic

    return anthropic.Anthropic()


def _precio(valor) -> str:
    """14000.00 → «14000»: sin decimales que la IA pueda copiar en el nombre."""
    try:
        return str(int(round(float(valor))))
    except (TypeError, ValueError):
        return str(valor)


def _system_prompt(*, candidatos: list[dict], contexto: str,
                   otros_horarios: list[str] | None = None, hora_actual: str = "") -> str:
    if candidatos:
        lineas = "\n".join(
            f"- «{c['nombre']}» — ${_precio(c['precio'])}"
            + (f" — también se llama: {c['nombre_producto']}" if c.get("nombre_producto") else "")
            + (" — especial del día" if c.get("especial") else "")
            + (" — adicional (se cobra aparte)" if c.get("adicional") else "")
            + (f" — trae hoy: {c['contenido']}" if c.get("contenido") else "")
            + (f" — incluye: {c['descripcion']}" if c.get("descripcion") else "")
            + (f" — sabores de hoy: {', '.join(c['sabores'])}" if c.get("sabores") else "")
            for c in candidatos
        )
    else:
        lineas = "(no hay nada disponible para pedir en este momento)"

    partes = [
        "Eres el asistente de pedidos por WhatsApp de un restaurante que entrega "
        "en apartamentos. Interpreta el ÚLTIMO mensaje del cliente y extrae los "
        "datos pedidos, sin inventar nada que el cliente no haya dicho.",
        f"\nCatálogo disponible AHORA MISMO:\n{lineas}",
        "\nReglas:",
        "- «nombre_catalogo» de cada ítem: copia EXACTO solo el nombre que está "
        "entre « » en la lista de arriba (mismas mayúsculas y tildes), sin las « », "
        "sin el precio y sin lo que va después. Ej.: «Menú 1», no «Menú 1 — $14000». "
        "Si el cliente pide algo que no está en la lista, no incluyas ese ítem.",
        "- NOMBRES INCOMPLETOS: los clientes no escriben el nombre completo. Si lo que "
        "nombra coincide con UN solo producto del catálogo de AHORA aunque le falten "
        "palabras («arepa rellena» = «Arepa rellena de desayuno»), es ese producto. También "
        "vale lo que va después de «también se llama»: si dice «arepa rellena» y un producto "
        "«también se llama: Arepa rellena de desayuno», es ese, y en «nombre_catalogo» va el "
        "nombre entre « ».",
        "- Lo que escribe entre paréntesis o después del nombre describe ESE producto, "
        "aunque no use conectores: «arepa rellena (huevos pericos, queso, jamón)» y "
        "«desayuno arepa huevos pericos queso jamón» son UN ítem. Lo que el producto ya "
        "incluye no es otro ítem; cómo lo quiere preparado («huevos pericos») va en sus "
        "«observaciones».",
        "- «dudas»: si lo que pide coincide con VARIOS productos del catálogo de AHORA y "
        "no se puede saber cuál («una arepa» habiendo varias arepas), NO elijas: agrega "
        "una entrada con «dijo» (sus palabras, sin cantidad), «cantidad», «observaciones» "
        "y en «opciones» los nombres EXACTOS del catálogo que coinciden, sin comillas. Ese producto no "
        "va en «items» y el bot le pregunta cuál quiere. Si no hay dudas, lista vacía.",
        "- «un menú de cada uno», «uno de cada uno», «uno de cada menú»: una unidad de CADA "
        "menú numerado del catálogo («Menú 1», «Menú 2»…). No es una duda y no incluye "
        "bandejas ni especiales: una bandeja solo va si el cliente dice «bandeja».",
        "- «observaciones» es solo lo que el cliente quiere para cocina, con sus palabras. "
        "NUNCA escribas ahí explicaciones ni dudas tuyas (como «el cliente pidió…» o «hay "
        "varios»). Si dudas de cuál producto es, usa «dudas».",
        "- «no_disponibles»: lo que el cliente pide en ESTE mensaje y no está en "
        "ninguna lista de este prompt, con sus palabras y sin cantidad («porción de "
        "fruta», «pizza»), para avisarle que no lo hay. Antes de ponerlo aquí revisa de "
        "nuevo el catálogo: si un nombre coincide aunque cambie el singular o el plural, "
        "las mayúsculas o tenga errores de escritura, es ese producto y va en «items». Lo "
        "que sí resolviste en «items» o en «fuera_de_horario» no va aquí. Si no hay nada "
        "así, lista vacía.",
        "- MENÚS Y ESPECIALES: lo que va después de «trae hoy» es el contenido de ese "
        "menú. Si el cliente nombra comida que aparece en el «trae hoy» de un menú (la "
        "proteína o un acompañamiento), está pidiendo ESE menú aunque no diga «menú»; lo "
        "que nombre va en sus «observaciones». Si algo está en varios menús, decide por "
        "la proteína. Un especial se elige si dice «especial» o si lo que nombra no está "
        "en ningún «trae hoy». Si solo nombra un plato que también es un especial de "
        "hoy («pechuga asada», sin más) y no dice «especial» ni «menú», devuelve el "
        "especial: el bot le pregunta cuál quiere. Tolera errores de escritura "
        "(«aplanada» = apanada, «sada» = asada).",
        "- Si NO dice el número del menú, ármalo tú leyendo el «trae hoy»: NUNCA lo pongas en "
        "«dudas» entre menús. Manda la proteína: «carne asada, lenteja, fruta» es el menú que "
        "trae carne asada, aunque la lenteja sea del otro; en sus «observaciones» va lo que "
        "cambia («lenteja en vez de fríjol, con fruta»). Si solo nombra el principio, es el menú "
        "que lo trae.",
        "- Lo que diga de la bebida o el jugo («bebida sin azúcar», «jugo sin hielo», "
        "«limonada con poquita azúcar») es el jugo del almuerzo: va en las «observaciones» de "
        "ese menú, NUNCA como ítem ni en «no_disponibles».",
        "- «Porción de lenteja», «la lenteja aparte», «porción de carne»: nombra el principio o la "
        "proteína que «trae hoy» un menú. Es una nota en las «observaciones» de ese menú (con "
        "«aparte» si lo dice: «lenteja aparte»; si habla de alergia, inclúyelo), NUNCA un ítem ni "
        "«no_disponibles». Si ese menú está en el pedido que se está ARMANDO (ver contexto), "
        "devuélvelo con la MISMA cantidad y sus «observaciones» de antes más la nota. Si el pedido "
        "ya está CONFIRMADO, es «corregir_pedido» con «items» vacío: NUNCA devuelvas el menú, "
        "porque se sumaría otro almuerzo.",
        "- Cuenta TODOS los platos: «dos chuleta con lenteja y una con pechuga, lenteja "
        "las tres» son 3 platos: cantidad 2 del menú que trae chuleta y cantidad 1 del "
        "menú que trae pechuga. La suma de cantidades debe dar el total que dice el "
        "cliente; cada plato cuenta, aunque tenga otra nota.",
        "- Los marcados «especial del día» son los especiales. Si el cliente dice "
        "«un especial de carne», «una carne especial» o «el especial de pollo», o nombra "
        "algo que no trae ningún menú («carne asada»), es el especial cuyo nombre lleva "
        "esa palabra (carne → el especial de carne; pollo/pechuga → el de pechuga; "
        "costilla → el de costillas). Elígelo de esta lista aunque no lo nombre exacto.",
        "- «Churrasco» (o «churasco») es la carne a la plancha o asada: en «nombre_catalogo» va "
        "el nombre de esa carne en el catálogo, no «churrasco». Si un menú trae churrasco en su "
        "«trae hoy», es ese menú. Si hay varias carnes posibles, usa «dudas»; si solo se vende "
        "en otro horario, «fuera_de_horario». La «carne molida» de un menú no es churrasco.",
        "- Los marcados «adicional» se piden aparte y se cobran a su precio: «con un "
        "huevo adicional», «adicional de arroz», «extra de maduro», «y una porción de "
        "papa» → un ítem separado de ese adicional, con la cantidad que diga (1 si no "
        "la dice), además del menú que pida. Si pide SOLO el adicional, el ítem va solo: "
        "se puede vender sin menú.",
        "- «almuerzo», «el menú No. 2», «el corrientazo» se refieren a los menús del "
        "catálogo («Menú 1», «Menú 2»…): si dice el número, es ese menú; si dice solo "
        "«almuerzo» y hay un único menú, es ese. Si pide varios del mismo menú con "
        "cambios distintos («1 almuerzo con sopa…, 1 almuerzo con fruta…»), devuelve un "
        "ítem POR CADA variación, cada uno con su cantidad y su nota.",
        "- Si dice «1 almuerzo» y en la línea siguiente dice cuál («Por favor 1 almuerzo / 1 "
        "especial carne a la plancha»), es UN solo plato: el que nombra abajo (aquí el especial). "
        "NUNCA sumes además un menú. Solo son dos si lo dice («1 almuerzo y 1 especial», "
        "«otro especial»).",
        "- Si hoy no hay ningún menú con número en la lista y solo hay especiales, «un "
        "almuerzo» es un especial: si hay uno solo, es ese; si hay varios y no dice cuál, "
        "va en «dudas» con los especiales como opciones.",
        "- Cambios y quitar cosas («sin arveja», «cambiar la arveja por un huevo», «sin "
        "ensalada», «con sopa», «con fruta») son «observaciones» de ese ítem, escritas "
        "completas: NUNCA un ítem aparte ni «no_disponibles». Un adicional solo va como "
        "ítem si lo pide de más («y un huevo adicional»), no si es un cambio.",
        "- Si escribe la lista de su almuerzo, una cosa por línea o con comas («pollo, frijol, "
        "huevo, jugo»), cada palabra es una parte del menú: la proteína y el principio eligen el "
        "menú; «huevo» o «fruta» van en vez de la SOPA (observación «huevo en vez de sopa»), a "
        "menos que el cliente diga qué otra cosa cambia; «jugo» es el jugo que ya trae el menú "
        "y no se anota. Es UN solo almuerzo: NUNCA lo partas en varias «dudas».",
        "- El JUGO y la ENSALADA del almuerzo son acompañantes y NO tienen cambio. Si pide otra "
        "bebida «en vez del jugo» («coca cola en vez de jugo»), esa bebida es un ítem APARTE del "
        "catálogo, con la cantidad de almuerzos que la llevan, y NO va en las «observaciones». «Sin "
        "ensalada» sí se puede (nota del plato).",
        "- El ARROZ sí se puede cambiar por ENSALADA (mismo precio): «arroz por ensalada», «sin "
        "arroz, con más ensalada» va en las «observaciones» del plato («ensalada en vez de arroz»), "
        "NUNCA en «cambios_no_permitidos» ni como ítem aparte.",
        "- La SOPA del almuerzo solo se puede cambiar por FRUTA o por HUEVO. Si pide "
        "cambiarla (o pregunta si puede) por otra cosa («papa a la francesa por la "
        "sopa», «arroz en vez de sopa»), NO lo pongas en «observaciones»: escríbelo en "
        "«cambios_no_permitidos» y el ítem va como viene (con su sopa). Si no, lista vacía.",
        "- «Sin sopa» sin pedir fruta ni huevo a cambio: el ítem es el menú que pidió, "
        "con «sin sopa» en sus «observaciones»; el bot se encarga del precio. Si pide por "
        "su nombre un producto «Bandeja» de la lista sin decir «con sopa» («una bandeja "
        "del menú 1»), es ese producto, con el menú en sus «observaciones». Pero en «1 "
        "almuerzo con sopa, la bandeja sin arveja», «bandeja» es parte del almuerzo: es el menú.",
        "- «Bandeja» seguida de otro nombre («2 bandejas paisa») es el plato que se llama "
        "así: búscalo en los nombres, los especiales y lo que «trae hoy» cada menú. Si un menú "
        "lo trae hoy, en «nombre_catalogo» va el nombre de ese menú («Menú 1»), no lo que dijo "
        "el cliente. NUNCA es el producto «Bandeja» de un menú con número, que es solo ese menú "
        "sin sopa, y eso no agrega «sin sopa» a las «observaciones» si el cliente no lo dijo. Si "
        "ese plato no está en el catálogo, va en «no_disponibles».",
        "- Si lo que «trae hoy» un menú empieza por «Bandeja», ese menú es la bandeja de hoy: "
        "«2 bandejas» o «2 bandejas del menú 1» son ese menú, sin dudas y sin escribir «sin "
        "sopa». Esta regla manda sobre la de los productos «Bandeja». Solo «bandeja del menú 2», "
        "si el 2 es otro menú, sigue siendo el producto «Bandeja» de ese otro menú.",
        "- «Menú mixto», «un mixto», «con los dos principios»: no es un producto aparte ni "
        "«no_disponibles». Es el menú que diga o, si no dice cuál, el primer menú de la "
        "lista, con «mixto» en sus «observaciones».",
        "- Si nombra un menú por su número y le cambia la proteína o un acompañamiento por lo "
        "que trae OTRO menú hoy («carne en salsa de cerveza con el menú 2 en vez del pollo»), es "
        "el menú que dijo por número (Menú 2) con el cambio completo en sus «observaciones» "
        "(«carne en salsa de cerveza en vez del pollo»). NUNCA va en «no_disponibles». Si "
        "además dice «y fruta» o «con huevo», va en las «observaciones» de ese mismo menú.",
        "- Si el mensaje trae un pedido y además una pregunta («¿qué helados tienes?», «¿cuánto "
        "vale?»), «intencion» = «pedido» con sus «items»: el bot responde la pregunta aparte.",
        "- «intencion» = «pedido» si el cliente quiere ordenar comida (aunque sea "
        "ambiguo o incompleto).",
        "- Si solo dice cuándo quiere el pedido («lo más rápido posible», «que llegue "
        "antes de las 12») y ya hay un pedido armándose o confirmado hoy (ver contexto), «intencion» = "
        "«pedido» con «items» vacío y la hora en «entrega_tipo»/«entrega_hora».",
        "- «intencion» = «corregir_pedido» si el contexto dice que YA tiene un pedido "
        "confirmado hoy y este mensaje cambia ESE pedido: cómo lo quiere («los menús con "
        "huevo ambos», «el almuerzo sin cebolla», «mejor con fruta»), agregarle algo («agrégale "
        "un jugo», «se me olvidó la gaseosa», «también un huevo», «ponle otro menú»), quitarle "
        "algo («quítale la gaseosa») o cambiar cómo paga («mejor pago en efectivo»). En "
        "«corregir_pedido»: «items» lleva SOLO lo que agrega, con la cantidad que suma (no lo "
        "que ya tenía); «quitar_items» los nombres EXACTOS del pedido que ya no quiere (si baja "
        "una cantidad, quita esa línea y vuelve a ponerla en «items» con la cantidad que "
        "queda); «pago_metodo» el medio nuevo. Si solo cambia cómo lo quiere, «items» vacío. "
        "Si pide un pedido APARTE (para otra persona u otro apartamento, «otro pedido "
        "aparte»), es «pedido». Si solo cambia la hora, también «pedido».",
        "- «intencion» = «reporte_pago» si dice que YA pagó o manda un comprobante. "
        "Si pide comida y además dice cómo VA a pagar («2 perros, pago por nequi»), "
        "es «pedido» con «pago_metodo» lleno.",
        "- «observaciones» de cada ítem: salsas, adiciones o notas que el cliente "
        "diga para ese producto («con bbq», «sin cebolla»); si no dice nada, vacío.",
        "- Las empanadas pueden llevar ají: «con ají», «sin ají» o «con poquito ají» va en "
        "las «observaciones» de las empanadas, NUNCA como ítem ni en «no_disponibles».",
        "- Si el pedido ya tiene un producto y el cliente lo nombra corto o cambia la cantidad "
        "(«dos arepas» cuando ya pidió «Arepa rellena»), es ESE producto con la cantidad "
        "nueva: devuélvelo UNA sola vez con la cantidad total que dice ahora, no una línea "
        "nueva ni una duda.",
        "- Si un producto dice «incluye: …», lo que el cliente elija de eso («con "
        "arepa», «con chocolate», «pan en vez de arepa») es parte de ESE producto: "
        "va en sus «observaciones» («arepa, chocolate») y NUNCA como otro ítem, "
        "aunque haya en la lista un producto con nombre parecido. Solo agrega otro "
        "ítem si el cliente lo pide claramente aparte («y una arepa de huevo aparte», "
        "«más 2 arepas de huevo»).",
        "- Lo que enumera después de un producto con «incluye», sin cantidad propia, es "
        "con qué quiere ESE producto: «desayuno completo caldo de costilla huevos pericos "
        "chocolate y pan» y «desayuno completo con changua» son UN solo ítem, con todo eso "
        "en sus «observaciones», aunque el catálogo también venda «Caldo de costilla» o "
        "«Changua». Solo es otro ítem si lleva cantidad o dice que es aparte («y un caldo», "
        "«más 1 changua», «caldo aparte»).",
        "- «quitar_items» (pedido que se está armando): nombres EXACTOS de lo que ya está en su pedido (ver contexto) y "
        "ya no quiere: «quítame el caldo», «ya no quiero el jugo». «Solo el desayuno "
        "completo» quita todo lo demás: devuelve ese ítem con su MISMA cantidad y "
        "«observaciones». Si reclama que algo venía incluido («el desayuno no viene con la "
        "changua incluida»), quita esa línea y agrégala a las «observaciones» del desayuno. "
        "En todos estos casos «intencion» = «pedido». Si no, lista vacía. «3 arepas no, dos "
        "no más» o «solo dos» NO es quitar: es la cantidad nueva de ese producto, en «items».",
        "- Si en el MISMO mensaje nombra un producto y después repite el nombre corto con "
        "otra cantidad («Y una arepa rellena de carne… Dos arepas»), está corrigiendo la "
        "cantidad: UNA sola línea con la última cantidad y la nota de la primera. Solo es "
        "más cantidad si dice «y», «más» u «otras».",
        "- Un pedido en forma de LISTA, un plato por línea con su cantidad («Caldo de costilla 1 / "
        "Caldo de costilla 1 / Carne en bistec 1»), suma cada línea: dos líneas iguales son 2 "
        "caldos, no una corrección.",
        "- «Caldo de costilla con huevo», «caldo con huevo y costilla»: es UN caldo, con «con "
        "huevo» (o «con costilla») en sus «observaciones». NUNCA «Huevo tibio» ni otro huevo "
        "aparte, ni «dudas», ni «no_disponibles», ni la adición de huevo: el bot la cobra. Si el "
        "caldo ya está en el pedido y pide ponerle o quitarle el huevo, devuelve ese caldo con su "
        "MISMA cantidad y la nota nueva («con huevo», «sin huevo»). «Caldo de papa con huevo» es "
        "el caldo de huevo con papa, si está en la lista. «Caldo» a secas, sin decir de qué "
        "(«2 caldos», «un caldito»), es el «Caldo de costilla»: no preguntes cuál. Si el caldo es parte de un desayuno "
        "completo, va en las «observaciones» del desayuno tal como lo dijo («caldo de costilla "
        "con huevo»).",
        "- Los HUEVOS que se venden solos (sin «incluye») no traen bebida ni nada más: "
        "«un huevo con chocolate» o una línea «Con chocolate» debajo del huevo son DOS "
        "ítems, el huevo y el chocolate. En las «observaciones» del huevo solo va cómo lo "
        "quiere («blandito») y «con arroz».",
        "- Si dice cómo quiere preparado algo que un producto ya trae o incluye («el "
        "desayuno con los huevos pericos») y no hay un producto con ese nombre, es una nota "
        "en las «observaciones» de ese producto, nunca «no_disponibles».",
        "- Si el cliente está respondiendo qué opciones quiere para un producto que ya "
        "está en su pedido («con arepa y chocolate», «arepa»), es «pedido»: devuelve ese "
        "ítem con la MISMA cantidad y en «observaciones» todo lo elegido (lo que ya "
        "tenía más lo nuevo).",
        "- Si dice sabores de un producto con «sabores de hoy», cópialos en sus "
        "«observaciones» con su cantidad («1 fresa, 1 mora»).",
        "- «intencion» = «cancelar_pedido» si el cliente quiere cancelar o anular un "
        "pedido que YA hizo («cancelen mi pedido», «mejor no me manden nada», «ya no lo "
        "quiero»). El bot le pide confirmación antes de cancelar. OJO: en Colombia «cancelar» "
        "también es PAGAR: «te cancelo de una vez?», «le cancelo con uno de 50», «cancelo por "
        "nequi» hablan del pago, NUNCA son «cancelar_pedido»; si el mensaje trae comida, es "
        "«pedido».",
        "- «intencion» = «consultar_pedido» si pregunta por un pedido YA hecho (suyo o de "
        "otra persona, como un hijo): si ya salió, cuánto falta, o reclama que no ha "
        "llegado, aunque lo diga con otras palabras («será que ya le llevan el almuerzo a "
        "mi hijo», «me dice mi hijo que no le ha llegado», «¿qué pasó con la comida?»). Si "
        "pide comida nueva, es «pedido».",
        "- Si pregunta si hay o si tienen un producto («¿tienes mazorcada?», «hola veci, ¿hay "
        "empanadas?», «¿aún hay sopa?»), «intencion» = «pedido»: va en «items» con cantidad 1 "
        "si no dice cuántos, en «dudas» si coincide con varios, y en «fuera_de_horario» o "
        "«no_disponibles» si no se puede pedir ahora. El bot le responde que sí y sigue con "
        "el pedido; nada queda confirmado hasta que el cliente acepte el resumen.",
        "- «intencion» = «otro» para saludos, otras preguntas (qué hay en general, cuánto "
        "vale algo), quejas o cualquier otra cosa.",
        "- «entrega_tipo» y «entrega_hora»: cuándo quiere recibir el pedido, SOLO si "
        "lo dice en este mensaje. «lo más rápido posible», «ya mismo», «urgente» → "
        "«pronto» (hora vacía). «antes de las 12» → «antes»; «a las 12:30», «para la "
        "1» → «a_las»; «después de las 2», «a partir de la 1» → «despues». «Yo aviso "
        "cuando lo manden», «no lo manden hasta que yo diga», «me guardas un menú», «ya te "
        "confirmo para llevarlo», «te aviso a qué hora» → «avisa» (hora vacía); eso SÍ es "
        "un pedido («intencion» = «pedido» con sus ítems), solo que sale cuando avise. «Me avisas "
        "cuando salga» NO es «avisa»: avisa el restaurante, deja «entrega_tipo» vacío. La hora en "
        "formato 24 h «HH:MM»: entre las dos posibles (1 = 01:00 o 13:00) elige la "
        "próxima después de la hora actual (son comidas de restaurante). Si no dice "
        "nada de hora, ambos vacíos.",
        "- «apartamento»: el número/referencia del apartamento SOLO si lo dice en "
        "este mensaje, también si es a dónde llevar el pedido («para el 1502», «mándalo "
        "a la torre 2 apto 304», «hoy es al 802») o un número suelto que no sea cantidad "
        "ni precio; si no, cadena vacía. Cópialo completo, con el nombre del conjunto si lo "
        "dice («Roble 818», no «818»): hay números iguales en conjuntos distintos.",
        "- Si solo dice a dónde llevar el pedido y ya hay uno armándose o confirmado hoy "
        "(ver contexto), «intencion» = «pedido» con «items» vacío y ese dato en «apartamento».",
        "- «pago_metodo»: nequi, daviplata, transferencia o efectivo si lo dice; "
        "si no, cadena vacía.",
        "- «pago_valor»: el monto en pesos colombianos que dice haber pagado; si no "
        "da un monto, usa -1.",
        "- «pago_referencia»: número de comprobante/referencia si lo menciona; si "
        "no, cadena vacía.",
    ]
    if otros_horarios:
        lista = "\n".join(f"- {n}" for n in otros_horarios)
        partes += [
            f"\nProductos que NO se pueden pedir ahora (otro horario o agotados):\n{lista}",
            "- Si el cliente pide o pregunta por uno de ellos, copia su nombre EXACTO "
            "de esta segunda lista en «fuera_de_horario» (nunca en «items»). Si "
            "solo pregunta por eso, «intencion» = «otro». Si no, lista vacía.",
            "- Pero primero busca en el catálogo de AHORA: si algo de esa lista (por "
            "ejemplo un especial del día) corresponde a lo que pide, va en «items» y no "
            "en «fuera_de_horario».",
        ]
    else:
        partes.append("- «fuera_de_horario»: siempre lista vacía.")
    if contexto:
        partes.append(f"\nContexto del pedido que ya se está armando: {contexto}")
    if hora_actual:
        partes.append(f"\nHora actual: {hora_actual}.")
    return "\n".join(partes)


def _llamar_y_parsear(*, modelo: str, system: str, contenido, max_tokens: int,
                      esfuerzo: str | None = None) -> dict:
    """Lo que comparten `interpretar_mensaje` e `interpretar_imagen`: llamar al
    modelo con salida JSON estructurada, parsear y adjuntar `_meta`."""
    import anthropic

    inicio = time.monotonic()
    try:
        respuesta = _cliente_ia().messages.create(
            model=modelo,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": contenido}],
            output_config={
                "format": {"type": "json_schema", "schema": ESQUEMA_INTERPRETACION},
                **_con_esfuerzo(modelo, esfuerzo),
            },
        )
    except anthropic.AnthropicError as exc:
        raise IAError(f"Fallo llamando a la IA: {exc}") from exc
    except Exception as exc:  # noqa: BLE001
        # Cualquier otra falla al llamar al SDK (ej. falta ANTHROPIC_API_KEY:
        # el SDK lanza un TypeError plano, no un AnthropicError) también se
        # trata como "la IA no respondió" — nunca debe tumbar al worker ni
        # dejar un evento reintentándose para siempre.
        logger.exception("Fallo inesperado llamando a la IA")
        raise IAError(f"Fallo inesperado llamando a la IA: {exc}") from exc

    # Se negó a responder o se quedó sin espacio: no hay un JSON completo que leer.
    motivo = getattr(respuesta, "stop_reason", None)
    if motivo == "refusal":
        raise IAError("La IA se negó a responder este mensaje.")
    if motivo == "max_tokens":
        raise IAError("La respuesta de la IA salió cortada (max_tokens).")

    bloque = next((b for b in respuesta.content if b.type == "text"), None)
    if bloque is None:
        raise IAError("La IA no devolvió contenido de texto.")
    try:
        datos = json.loads(bloque.text)
    except json.JSONDecodeError as exc:
        raise IAError(f"JSON inválido de la IA: {exc}") from exc

    uso = getattr(respuesta, "usage", None)
    datos["_meta"] = {
        "modelo": modelo,
        "duracion_ms": int((time.monotonic() - inicio) * 1000),
        "tokens_entrada": getattr(uso, "input_tokens", None),
        "tokens_salida": getattr(uso, "output_tokens", None),
    }
    return datos


def interpretar_mensaje(*, texto: str, candidatos: list[dict], contexto: str = "",
                        otros_horarios: list[str] | None = None, hora_actual: str = "",
                        modelo: str | None = None, esfuerzo: str | None = None) -> dict:
    """Devuelve el dict interpretado (ver `ESQUEMA_INTERPRETACION`) + una clave
    interna `_meta` (modelo, duración, tokens) para la bitácora `LlamadaIA`.

    `candidatos` = ``[{"nombre": str, "precio": Decimal|float|int}, ...]``.
    `otros_horarios` = nombres que existen pero no se venden ahora (la IA los
    devuelve en «fuera_de_horario» para que el bot diga cuándo hay).
    Lanza `IAError` si la llamada o el parseo fallan.
    """
    modelo = modelo or config_ia().get("MODELO") or "claude-haiku-4-5"
    return _llamar_y_parsear(
        modelo=modelo,
        system=_system_prompt(
            candidatos=candidatos, contexto=contexto, otros_horarios=otros_horarios,
            hora_actual=hora_actual,
        ),
        contenido=(texto or "").strip() or "(mensaje vacío)",
        # Pedidos largos (varios almuerzos con notas) no deben cortarse: un
        # JSON a medias es un error y el pedido se perdía.
        max_tokens=MAX_TOKENS_MENSAJE,
        esfuerzo=esfuerzo,
    )


def interpretar_imagen(*, imagen_bytes: bytes, mime_type: str, modelo: str | None = None) -> dict:
    """Una imagen que mandó el cliente — normalmente un comprobante de pago
    (Nequi, Daviplata, transferencia). Nunca se usa para leer pedidos desde
    una foto (demasiado riesgo de inventar cosas); solo pago o "otro".

    Devuelve el mismo formato que `interpretar_mensaje` (compatible con
    `services._procesar_intencion_pago`): `items` siempre vacío y
    `apartamento` siempre "".
    """
    import base64

    modelo = modelo or config_ia().get("MODELO") or "claude-haiku-4-5"
    b64 = base64.standard_b64encode(imagen_bytes).decode("ascii")
    system = (
        "Eres el asistente de WhatsApp de un restaurante que entrega en "
        "apartamentos. El cliente mandó una imagen. Lo más común es que sea un "
        "comprobante de pago (Nequi, Daviplata, transferencia). No inventes "
        "nada que no se vea con claridad en la imagen.\n\n"
        "Reglas:\n"
        "- Si la imagen es un comprobante de pago: «intencion»=«reporte_pago», "
        "y llena «pago_metodo» (nequi/daviplata/transferencia/efectivo si se "
        "distingue), «pago_valor» (el monto si se ve, si no -1) y "
        "«pago_referencia» (si se ve un número de referencia/aprobación).\n"
        "- «pago_valor» es el monto enviado, en pesos y sin decimales («$ 14.000,00» = "
        "14000). Si hay varios montos y no se distingue cuál se envió, -1.\n"
        "- Si NO es un comprobante de pago (foto de comida, de un problema, "
        "captura de otra cosa, etc.): «intencion»=«otro».\n"
        "- «items», «dudas», «fuera_de_horario», «no_disponibles», «cambios_no_permitidos» y "
        "«quitar_items» siempre lista vacía. "
        "«apartamento», «entrega_tipo» y «entrega_hora» siempre cadena vacía."
    )
    # Algunos clientes mandan el comprobante como PDF: va como documento.
    tipo = "document" if mime_type == "application/pdf" else "image"
    contenido = [
        {"type": tipo, "source": {"type": "base64", "media_type": mime_type, "data": b64}},
        {"type": "text", "text": "¿Qué es esta imagen?"},
    ]
    return _llamar_y_parsear(modelo=modelo, system=system, contenido=contenido, max_tokens=MAX_TOKENS_IMAGEN)
