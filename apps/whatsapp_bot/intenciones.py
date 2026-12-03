"""Detección de intenciones simples del cliente — determinística, sin IA.

Solo cubre lo repetitivo (saludo, menú, horarios, agradecimiento). Todo lo
demás devuelve "" y lo resuelve el orquestador (reintento / traspaso), o más
adelante la IA (Fase 4).
"""
import re

from .texto import normalizar, palabras

ELIGE_MENU = "menu"
ELIGE_ESPECIAL = "especial"
_OPCION_MENU = {"1", "uno", "primero", "primera"}
_OPCION_ESPECIAL = {"2", "dos", "segundo", "segunda"}
_PALABRAS_RELLENO_OPCION = {"el", "la", "de", "del", "opcion", "numero", "por", "favor"}


def detectar_menu_o_especial(texto: str, *, precio_menu, precio_especial) -> str:
    """Respuesta a «¿menú o especial?»: por la palabra («el especial», «del
    menú 2»), por la opción («1», «la segunda») o por el precio («el de 24»,
    «14.000»). Cadena vacía si no se entiende."""
    dichas = palabras(texto)
    if dichas & {"especial", "especiales"}:
        return ELIGE_ESPECIAL
    if dichas & {"menu", "menus", "almuerzo", "almuerzos", "corrientazo"}:
        return ELIGE_MENU
    resto = dichas - _PALABRAS_RELLENO_OPCION
    if resto and resto <= _OPCION_MENU:
        return ELIGE_MENU
    if resto and resto <= _OPCION_ESPECIAL:
        return ELIGE_ESPECIAL
    for cifra in re.findall(r"\d+", normalizar(texto).replace(".", "")):
        valor = int(cifra) * (1000 if int(cifra) < 1000 else 1)
        if valor == int(float(precio_especial)):
            return ELIGE_ESPECIAL
        if valor == int(float(precio_menu)):
            return ELIGE_MENU
    return ""

# Lo que puede acompañar el nombre de una franja sin volverlo un pedido:
# «hola, me pasas el menú de comidas rápidas por favor».
_RELLENO_PREGUNTA_FRANJA = {
    "hola", "buenas", "buenos", "buen", "dia", "dias", "tarde", "tardes", "noche", "noches",
    "veci", "vecina", "vecino", "gracias", "por", "favor", "porfa", "porfavor",
    "que", "q", "cual", "cuales", "son", "hay", "ay", "tienen", "tiene", "tienes", "tendran",
    "venden", "vende", "ofrecen", "hoy", "ahora", "menu", "carta", "lista", "precios",
    "foto", "imagen", "quiero", "quisiera", "ver", "me", "manda", "mandas", "mandame",
    "envia", "envias", "enviame", "pasa", "pasas", "pasame", "regala", "regalas", "regalame",
    "muestra", "muestrame", "el", "la", "los", "las", "de", "del", "para", "pa", "a", "y", "si",
    # «¿Tienen servicio de comidas rápidas?», «¿aún están atendiendo comidas rápidas?»
    "servicio", "atienden", "atiende", "atendiendo", "abierto", "abiertos", "aun", "todavia",
    "estan", "esta", "domicilio", "domicilios",
}


def solo_nombra_franja(texto: str, raices_franja: set[str]) -> bool:
    """¿El mensaje solo pide ver esa franja? («menú de comidas rápidas».) Con
    cualquier otra palabra («desayuno con huevos») puede ser un pedido."""
    return all(
        p[:5] in raices_franja or p in _RELLENO_PREGUNTA_FRANJA
        for p in palabras(texto)
    )


# «¿Tienes mazorcada?», «hola veci, ¿hay empanadas?», «será que aún hay sopa»: pregunta
# por un producto. El verbo abre la frase, así que «¿qué hay?», «hay que pagar» o «mi
# hijo tiene hambre» no cuentan.
_VERBOS_SI_HAY = {
    "hay", "ay", "habra", "tienes", "tiene", "tienen", "tendras", "tendra", "tendran",
    "vendes", "vende", "venden", "manejas", "maneja", "manejan", "queda", "quedan",
}
_ANTES_DE_SI_HAY = {
    "hola", "ola", "holi", "holis", "hey", "ey", "oye", "oe", "buenas", "buenos", "buena", "buen",
    "dia", "dias", "tarde", "tardes", "noche", "noches", "veci", "vecina", "vecino", "vecinita",
    "vecinito", "senora", "senor", "don", "dona", "amiga", "amigo", "y", "tu", "usted", "ustedes",
    "hoy", "ahora", "aun", "todavia", "sera", "si", "de", "pronto", "quiero", "queria", "quisiera",
    "saber", "preguntar", "por", "favor", "porfa",
}
_NO_ES_PRODUCTO = {"que", "q", "para", "algo", "como", "cuanto", "cuantos", "cuantas"}
# Lo que deja «¿aún hay servicio?» como una pregunta por el servicio, no por un producto.
_PALABRAS_DE_SERVICIO = {
    "aun", "todavia", "servicio", "abierto", "abiertos", "atendiendo", "atienden", "siguen", "estan",
}


def pregunta_si_hay(texto: str) -> bool:
    """¿Alguna frase del mensaje pregunta si hay o tienen algo?"""
    limpio = re.sub(r"\bsera (?:que|q)\b", "sera", normalizar(texto))
    for frase in re.split(r"[\n,.;:!?¿¡]+", limpio):
        tokens = frase.split()
        inicio = 0
        while inicio < len(tokens) and tokens[inicio] in _ANTES_DE_SI_HAY:
            inicio += 1
        resto = tokens[inicio:]
        if len(resto) >= 2 and resto[0] in _VERBOS_SI_HAY and resto[1] not in _NO_ES_PRODUCTO:
            return True
    return False


def pregunta_por_producto(texto: str) -> bool:
    """«¿Aún hay sopa?» pregunta por la sopa; «¿aún hay servicio?», si atienden."""
    return pregunta_si_hay(texto) and bool(
        palabras(texto) - _SOLO_PIDE_MENU - _PALABRAS_DE_SERVICIO
    )


# «¿De qué es la arepa?», «¿Cómo es la arepa?», «¿la arepa es de maíz?»: pregunta de
# qué está hecha. La respuesta es fija (regla del negocio, 18 nov): de maíz peto.
# «¿Qué arepas tienen?» no es esta pregunta, y la arepa rellena tiene su descripción.
_PREGUNTA_ARMA = re.compile(
    r"\b(como es|como son|de que es|de que son|de que|que tipo|que clase|es de|son de|maiz|harina)\b"
)
_PARTES_MENSAJE = re.compile(r"(?<=\?)|\n")


def _es_pregunta_de_arepa(frase: str) -> bool:
    tokens = _tokens_en_orden(frase)
    if not ({"arepa", "arepas"} & set(tokens)) or "rellena" in tokens or "rellenas" in tokens:
        return False
    limpio = " ".join(tokens)
    es_pregunta = "?" in frase or "¿" in frase or limpio.startswith(("como ", "de que ", "que "))
    return es_pregunta and bool(_PREGUNTA_ARMA.search(limpio))


def pregunta_de_que_es_la_arepa(texto: str) -> bool:
    """¿Alguna parte del mensaje pregunta de qué es la arepa?"""
    return any(_es_pregunta_de_arepa(p) for p in _PARTES_MENSAJE.split(texto or ""))


def sin_pregunta_de_arepa(texto: str) -> str:
    """El mensaje sin esa pregunta, para seguir con lo demás que diga
    («Huevos rancheros / Cómo es la arepa?» → «Huevos rancheros»)."""
    quedan = [p.strip() for p in _PARTES_MENSAJE.split(texto or "") if not _es_pregunta_de_arepa(p)]
    return "\n".join(p for p in quedan if p)


SALUDO = "saludo"
MENU = "menu"
HORARIO = "horario"
AGRADECIMIENTO = "agradecimiento"
ESTADO_PEDIDO = "estado_pedido"
SALDO = "saldo"
SERVICIO = "servicio"
AVISO_SALIDA = "aviso_salida"

_SALUDOS = {
    "hola", "holi", "holaa", "ola", "hello", "hey", "buenas", "buenos dias",
    "buen dia", "buenas tardes", "buenas noches", "que mas", "q mas", "quiubo",
    "qubo", "saludos", "buenas!", "como estas",
}
_MENU = {
    "menu", "carta", "que hay", "que hay hoy", "que tienen", "que venden",
    "que hay de comer", "que hay pa hoy", "que ay", "platos", "opciones",
    "almuerzo", "almuerzos", "desayuno", "desayunos", "comida", "comidas",
    "domicilio", "domicilios", "pedido", "que ofrecen", "precios", "lista",
}
_HORARIO = {
    "horario", "horarios", "hora", "a que hora", "a que horas", "abren",
    "cierran", "atienden", "hasta que hora", "desde que hora", "trabajan hoy",
    "atienden hoy", "estan abiertos hoy",
}
# «¿Aún hay servicio?», «¿están abiertos?»: si están atendiendo AHORA (se
# responde según la franja vigente, no con la lista de horarios).
_SERVICIO = {
    "servicio", "hay servicio", "tienen servicio", "aun hay", "todavia hay",
    "estan abiertos", "abierto", "abiertos", "estan atendiendo", "siguen atendiendo",
    "aun atienden", "todavia atienden",
    "ya cerraron", "ya cerro",
}
# «¿Se demora?», «¿cuánto falta?»: el cliente pregunta por su pedido en curso.
_ESTADO_PEDIDO = {
    "demora", "demoran", "demorado", "demorada", "se demora", "tarda", "tardan",
    "cuanto falta", "falta mucho", "ya viene", "ya casi", "donde va", "por donde va",
    "mi pedido", "mi orden", "mi domicilio", "ya salio", "va en camino", "no ha llegado",
    "no llega", "todavia no llega", "aun no llega", "demoras", "demorar", "tardas",
    "tardar", "cuanto tiempo", "tiempo de entrega", "en cuanto llega", "en cuanto me llega",
}
# Dentro de lo anterior, lo que pregunta por *tiempo* (no por un pedido): a
# quien aún no ha pedido se le responde el tiempo habitual de entrega.
_PREGUNTA_TIEMPO = {
    "demora", "demoran", "demoras", "demorar", "se demora", "tarda", "tardan",
    "tardas", "tardar", "cuanto tiempo", "tiempo de entrega", "en cuanto llega",
    "en cuanto me llega",
}
# «¿Cuánto debo?», «¿qué días pedí?»: el cliente de cuenta acumulada pregunta
# por su saldo. «a mi cuenta» a secas NO está: es como se fía un pedido.
_SALDO = {
    "debo", "debemos", "cuanto debo", "cuanto le debo", "cuanto les debo",
    "cuanto te debo", "quedo debiendo", "mi saldo", "saldo", "mi deuda", "deuda",
    "estado de cuenta", "como va mi cuenta", "cuanto va mi cuenta", "cuanto llevo",
    "que dias pedi", "dias que pedi", "que dias he pedido", "cuanto tengo en la cuenta",
}
_GRACIAS = {
    "gracias", "muchas gracias", "mil gracias", "grcias", "ok gracias",
    "vale gracias", "listo gracias", "gracias!", "muy amable",
}

# Confirmación de un pedido (Fase 4) — sin IA, es más rápido y barato que
# mandarle un "sí"/"no" al modelo.
_CONFIRMA_SI = {
    "si", "sii", "siii", "s", "dale", "listo", "confirmo", "de una", "claro",
    "correcto", "ok", "okay", "vale", "perfecto", "asi es", "eso es", "exacto",
    "afirmativo", "confirmado",
}
_CONFIRMA_NO = {"no", "nel", "noo", "nop", "mejor no", "negativo"}
# Estas cancelan aunque vengan con más texto («cancela eso por favor»).
_CONFIRMA_CANCELA = {"cancelar", "cancela", "cancelalo", "anula", "anular", "anulalo"}
# Un «no» solo cancela si el mensaje no dice nada más que esto: «no, me faltó
# la fruta» o «sí… pero no está todo» son objeciones, no un «no» (caso 1424).
_SOLO_NEGATIVA = {"no", "nel", "noo", "nop", "negativo", "mejor", "gracias", "muchas", "ya", "pues"}
# «Sí, pero falta…»: tampoco confirma; el bot pregunta qué falta.
_OBJECION = {
    "pero", "falta", "faltan", "falto", "faltaron", "faltaria", "agrega", "agregar",
    "agregale", "agregue", "tambien", "olvido", "olvidaste", "olvidaron",
}


# «Graciasssss», «Gracis», «grax», «grasias» (casos reales 29-30 nov: el bot dijo
# «no te entendí» dos veces y pasó la conversación a una persona).
_VARIANTE_GRACIAS = re.compile(r"^gr+a*(?:c+i+a*s*|s+i+a*s+|x+(?:ias)?)$")


def _con_gracias(tokens: set[str]) -> set[str]:
    """Los tokens con cualquier forma de escribir «gracias» cambiada por esa."""
    return {"gracias" if _VARIANTE_GRACIAS.match(t) else t for t in tokens}


def _coincide(limpio: str, tokens: set[str], claves: set[str]) -> bool:
    for clave in claves:
        if " " in clave:
            if clave in limpio:
                return True
        elif clave in tokens:
            return True
    return False


def detectar_intencion(texto: str) -> str:
    """Devuelve una de las constantes de intención, o "" si no reconoce nada."""
    limpio = normalizar(texto)
    if not limpio:
        return ""
    tokens = palabras(texto)

    # Antes que todo: «me avisan cuando salga el pedido» no es preguntar por el
    # pedido ni pedir el menú (traía «pedido»).
    if pide_aviso_de_salida(texto):
        return AVISO_SALIDA

    # El orden importa: el saldo y preguntar por su pedido ganan al menú («mi
    # pedido» contiene «pedido»), y una acción concreta (menú/horario) gana al
    # saludo.
    if _coincide(limpio, tokens, _SALDO):
        return SALDO
    if _coincide(limpio, tokens, _ESTADO_PEDIDO) or consulta_por_entrega(texto):
        return ESTADO_PEDIDO
    # Antes que el menú: «¿aún hay servicio de almuerzo?» pregunta si atienden.
    if _coincide(limpio, tokens, _SERVICIO):
        return SERVICIO
    if _coincide(limpio, tokens, _MENU):
        return MENU
    if _coincide(limpio, tokens, _HORARIO):
        return HORARIO
    if _coincide(limpio, tokens, _SALUDOS):
        return SALUDO
    if _coincide(limpio, _con_gracias(tokens), _GRACIAS) or _devuelve_cortesia(tokens) or _da_por_recibido(texto):
        return AGRADECIMIENTO
    return ""


# «Ok», «listo», «👍»: el cliente da por recibido lo que le dijo el bot. Solo
# cuenta si el mensaje no dice nada más: «ok, con arepa» trae un dato. Los pasos
# del pedido se atienden antes, así que un «ok» sigue confirmando un resumen.
_DA_POR_RECIBIDO = {
    "ok", "okk", "oka", "okay", "okey", "oki", "okis", "vale", "listo", "lista", "listos", "perfecto",
    "perfecta", "bueno", "buenisimo", "dale", "super", "excelente", "genial", "entendido", "entendida",
    "claro", "acuerdo", "bien",
}
# Con su tono de piel (👍🏽) o variación, que llegan como caracteres aparte.
_EMOJIS_DE_RECIBIDO = re.compile("[👍👌🙏🙌🤝😊🙂☺\U0001F3FB-\U0001F3FF️]")


def _da_por_recibido(texto: str) -> bool:
    sin_emojis = _EMOJIS_DE_RECIBIDO.sub(" ", texto or "")
    tokens = _con_gracias(palabras(sin_emojis))
    if not tokens:
        return sin_emojis != (texto or "")  # solo traía estos emojis
    # «Está bien» sí cuenta; «¿cómo está?» es una pregunta.
    if "bien" in tokens:
        tokens = tokens - {"esta"}
    return bool(
        tokens & _DA_POR_RECIBIDO
        and tokens <= _DA_POR_RECIBIDO | _CORTESIA | {"de"}
        and not tokens & _PREGUNTA_DE_CORTESIA
    )


# «A ustedes», «igualmente»: le devuelve las gracias al bot. Solo cuenta si el
# mensaje no dice nada más: «le pago a usted mañana» no es una cortesía.
_DEVUELVE_CORTESIA = {"ustedes", "usted", "ti", "igualmente"}
# «a usted» sí; «usted» o «ti» a secas (o «¿cómo está usted?») no.
_DEVUELVE_SOLO_CON_A = {"ustedes", "usted", "ti"}


def _devuelve_cortesia(tokens: set[str]) -> bool:
    marcas = tokens & _DEVUELVE_CORTESIA
    if not marcas or not tokens <= _CORTESIA or tokens & _PREGUNTA_DE_CORTESIA:
        return False
    return "a" in tokens or not marcas & _DEVUELVE_SOLO_CON_A


# Lo que puede ir en un saludo o un agradecimiento sin que sea nada más.
_CORTESIA = {
    "a", "ustedes", "usted", "ti", "igualmente",
    "hola", "ola", "holi", "holis", "hey", "ey", "buenas", "buenos", "buena", "buen", "dia", "dias",
    "tarde", "tardes", "noche", "noches", "saludos", "bendiciones", "feliz", "veci", "vecina", "vecino",
    "vecinita", "vecinito", "senora", "senor", "señora", "señor", "don", "dona", "doña", "amiga", "amigo",
    "que", "tal", "como", "esta", "estas", "estan", "va", "gracias", "muchas", "muchisimas", "mil", "muy",
    "amable", "por", "favor", "porfa", "porfis", "te", "le", "lo", "agradezco", "y", "mi", "mis",
}


# «¿Cómo le va a usted?»: pregunta, no devuelve las gracias.
_PREGUNTA_DE_CORTESIA = {"como", "que", "tal", "esta", "estas", "estan", "va"}


def solo_cortesia(texto: str) -> bool:
    """«Buenas tardes veci», «mil gracias»: no trae nada más. «Buenas tardes,
    pechuga con lenteja, mil gracias» sí: los clientes ven el menú en el grupo y
    piden de una vez, sin cantidades."""
    return _con_gracias(palabras(texto)) <= _CORTESIA or _da_por_recibido(texto)


# Lo que puede acompañar la palabra «menú» o «almuerzo» cuando solo se pide ver
# el menú. Con cualquier otra palabra el mensaje puede decir otra cosa («no le ha
# llegado el almuerzo a mi hijo») y lo lee la IA.
_SOLO_PIDE_MENU = _RELLENO_PREGUNTA_FRANJA | _CORTESIA | {
    "es", "almuerzo", "almuerzos", "desayuno", "desayunos", "comida", "comidas", "domicilio",
    "domicilios", "pedido", "platos", "opciones", "puedes", "puede", "podrias", "podria",
    "mandar", "enviar", "pasar", "dia", "semana", "tienen", "traes", "trae",
}


def solo_pide_menu(texto: str) -> bool:
    return palabras(texto) <= _SOLO_PIDE_MENU


# «Para un desayuno por favor», «para un domicilio», «quiero pedir un almuerzo»:
# quiere pedir pero no dice qué. Se le manda el menú de esa franja (casos reales
# 28 y 30 nov: uno terminó con una persona y otro con el Menú 1 sin escogerlo).
_PIDE_SIN_DECIR_QUE = {
    "desayuno": "desayuno", "desayunar": "desayuno", "desayunito": "desayuno",
    "almuerzo": "almuerzo", "almorzar": "almuerzo", "almuercito": "almuerzo",
    "domicilio": "domicilio",
}
_RELLENO_PIDE_SIN_DECIR_QUE = _CORTESIA | {
    "para", "pa", "quiero", "quisiera", "queria", "me", "nos", "regalas", "regala", "regalame",
    "vendes", "vende", "vendas", "das", "da", "dame", "hacer", "hago", "un", "una", "uno", "1",
    "porfavor", "el", "de", "necesito", "puedes", "puede", "podria", "podrias", "seria",
    "favorcito", "pedir", "pido", "ordenar",
}


# «¿Se podría cambiar el arroz por ensalada?» (30 nov). Regla del negocio: sí, y
# vale lo mismo.
_ARROZ_POR_ENSALADA = re.compile(
    r"\barroz\b.*\b(?:por|x)\s+(?:una\s+|mas\s+|la\s+)?ensalada\b"
    r"|\bensalada\s+(?:en\s+vez|en\s+lugar)\s+del?\s+arroz\b"
    r"|\bsin\s+arroz\b.*\bensalada\b"
)


def pide_arroz_por_ensalada(texto: str) -> bool:
    return bool(_ARROZ_POR_ENSALADA.search(" ".join(_tokens_en_orden(texto))))


# «Solo bandeja porfa» con Menú 1 y Menú 2 en el pedido (30 nov): las dos, en bandeja
# (sin sopa). El bot dejaba una sola bandeja sin saber cuál.
_EN_BANDEJA_RELLENO = _CORTESIA | {
    "solo", "solamente", "sola", "solas", "nomas", "en", "las", "la", "los", "el", "dos", "ambas",
    "ambos", "sin", "sopa", "nada", "mas", "mejor", "que", "sean", "sea", "de", "una", "si", "todo",
    "todas", "porfavor", "bandeja", "bandejas", "seria", "serian", "quiero", "me", "regala", "regalas",
}


def pide_en_bandeja(texto: str) -> bool:
    tokens = palabras(texto)
    if not tokens & {"bandeja", "bandejas"} or re.search(r"\d", texto or ""):
        return False
    limpio = " ".join(_tokens_en_orden(texto))
    marca = tokens & {"solo", "solamente", "sola", "solas", "nomas", "mejor"} or "en bandeja" in limpio \
        or "sin sopa" in limpio or "nada mas" in limpio
    return bool(marca) and tokens <= _EN_BANDEJA_RELLENO


# «Una bandeja 1 u una bandeja 2», «la 1 y la 2», «las dos», «ambas»: escoge varias.
_TODAS_LAS_OPCIONES = {"ambas", "ambos", "todas", "todos"}


def opciones_por_numero(texto: str, opciones: list[dict]) -> list[str]:
    """Nombres de las opciones que escoge por su número (dos o más), o []."""
    limpio = " ".join(_tokens_en_orden(texto))
    tokens = set(limpio.split())
    if tokens & _TODAS_LAS_OPCIONES or re.search(r"\b(?:las|los)\s+(?:dos|2)\b", limpio):
        return [o["nombre"] for o in opciones] if len(opciones) == 2 else []
    numeros = [int(n) for n in re.findall(r"\b\d{1,2}\b", limpio)]
    if not numeros or any(n < 1 or n > len(opciones) for n in numeros):
        return []

    def opcion(n: int) -> str:
        # «Bandeja 1» es la que lleva ese número en el nombre; si no, la de esa posición.
        por_nombre = [o for o in opciones if re.findall(r"\d+", o["nombre"]) == [str(n)]]
        return (por_nombre[0] if len(por_nombre) == 1 else opciones[n - 1])["nombre"]

    elegidas = list(dict.fromkeys(opcion(n) for n in numeros))
    return elegidas if len(elegidas) >= 2 else []


def sin_frase_de_apertura(texto: str) -> str:
    """«Para un almuerzo / Menú 2 con fruta»: la primera línea solo abre el chat, no
    es otro plato. Quita las líneas que son solo eso si lo demás trae algo más que
    cortesía; si no, devuelve el texto igual."""
    lineas = [l for l in (texto or "").splitlines() if l.strip()]
    quedan = [l for l in lineas if not pide_sin_decir_que(l)]
    if len(quedan) == len(lineas) or not quedan or all(solo_cortesia(l) for l in quedan):
        return texto
    return "\n".join(quedan)


# «Y otro», «otro más», «que sean dos», «son 2» justo después de «para un almuerzo»:
# son dos, sin decir cuáles.
_OTRO_MAS = _CORTESIA | {
    "y", "otro", "otra", "mas", "son", "sean", "serian", "que", "dos", "2", "tambien", "porfavor",
    "almuerzo", "almuerzos", "desayuno", "desayunos", "pa", "para", "mi", "esposo", "esposa", "hijo", "hija",
}


def pide_otro_sin_decir_cual(texto: str) -> bool:
    tokens = palabras(texto)
    return bool(tokens & {"otro", "otra", "dos", "2"}) and tokens <= _OTRO_MAS


def pregunta_por_combos(texto: str) -> bool:
    """«¿Tienes combos?», «qué combos hay» (28 nov: «no te entendí»). «Un combo de
    hamburguesa» ya es un pedido y lo lee la IA."""
    tokens = palabras(texto)
    if not tokens & {"combo", "combos"} or menciona_cantidad(texto):
        return False
    resto = tokens - {"combo", "combos"} - _RELLENO_PREGUNTA_FRANJA - _CORTESIA - {"manejas", "manejan", "tiene", "hay"}
    return not resto


# «Para un almuerzo para el 727», «para un almuerzo, torre 2 apto 304» (26 nov): el
# apartamento no vuelve la frase un pedido.
_APARTAMENTO_EN_APERTURA = {"apto", "apartamento", "apt", "ap", "torre", "interior", "int", "casa", "t"}


def pide_sin_decir_que(texto: str) -> str:
    """«desayuno», «almuerzo» o «domicilio» si el mensaje solo dice que quiere pedir
    eso, sin decir qué ni cuántos (más de uno lo resuelve la IA). Vacío si no. Es como
    los clientes abren el chat: se les responde con el menú."""
    tokens = _con_gracias(palabras(texto))
    dichos = {_PIDE_SIN_DECIR_QUE[t] for t in tokens if t in _PIDE_SIN_DECIR_QUE}
    # Con «torre» o «apto», sus números son del apartamento; sin eso, solo un número
    # largo («para el 727»), para que «para 2 almuerzos» no cuente.
    con_marca = bool(tokens & _APARTAMENTO_EN_APERTURA)
    del_apartamento = {
        t for t in tokens
        if t in _APARTAMENTO_EN_APERTURA or t == "jola" or (t.isdigit() and (con_marca or len(t) >= 3))
    }
    if len(dichos) != 1 or not tokens - del_apartamento <= _RELLENO_PIDE_SIN_DECIR_QUE | set(_PIDE_SIN_DECIR_QUE):
        return ""
    # «Mi domicilio» pregunta por el suyo; «¿tienes desayuno?» ya tiene su respuesta.
    if tokens & {"mi", "mis"} or pregunta_si_hay(texto):
        return ""
    return next(iter(dichos))


# A media pregunta del bot («¿Cuál quieres? 1. Menú 1  2. Menú 2») el cliente
# pregunta por el menú en vez de escoger: «¿dónde veo el menú?», «no sé cuál es
# el menú 1 ni el 2», «¿qué trae el menú 2?». Antes se leía como respuesta y el
# bot repetía «No te entendí» sin mandar nunca el menú (26 nov).
_PREGUNTA_POR_EL_MENU = re.compile(
    r"\b(?:donde|como)\s+(?:\w+\s+){0,3}?(?:veo|ver|miro|mirar|encuentro|esta|estan)\b.*\b(?:menus?|carta)\b"
    r"|\bno\s+(?:\w+\s+){0,1}?(?:se|sabemos|conozco|entiendo|veo|vi|aparece|llego|ha\s+llegado|tengo)\b"
    r".*\b(?:menus?|carta)\b"
    r"|\b(?:cual|cuales|que)\s+(?:es|son|seria|serian|trae|traen|tiene|tienen|lleva|llevan|incluye)\s+"
    r"(?:\w+\s+){0,2}?(?:menus?|carta)\b"
    r"|\b(?:menus?|carta)\b.*\bque\s+(?:es|son|trae|traen|tiene|tienen|lleva|llevan)\b"
)


# «El menú» solo es una respuesta («¿menú o especial?»); «mándame el menú» no.
_VERBOS_VER_MENU = {
    "ver", "manda", "mandas", "mandame", "mandar", "envia", "envias", "enviame", "enviar",
    "pasa", "pasas", "pasame", "pasar", "regala", "regalas", "regalame", "muestra", "muestrame",
    "cual", "cuales", "que", "hay", "puedes", "puede", "podrias", "podria",
}


def pregunta_por_el_menu(texto: str) -> bool:
    """¿Pide ver el menú o pregunta qué trae, en vez de escoger una opción? «El
    menú 1» o «menú 2» son una respuesta y no cuentan."""
    dichas = palabras(texto)
    if (solo_pide_menu(texto) and dichas & {"menu", "carta"} and dichas & _VERBOS_VER_MENU
            and not re.search(r"\d", texto)):
        return True
    return bool(_PREGUNTA_POR_EL_MENU.search(normalizar(texto)))


# «¿La bandeja paisa trae sopa?», «¿con qué viene la carne a la plancha?», «¿la sopa
# es con criolla?» (28-30 nov): pregunta qué trae un plato. Antes: «no te entendí».
_PREGUNTA_QUE_TRAE = re.compile(
    r"\b(?:con\s+que|que)\s+(?:viene|vienen|trae|traen|lleva|llevan|incluye)\b"
    r"|\b(?:trae|traen|lleva|llevan|incluye|incluyen)\b"
    r"|\b(?:viene|vienen|es|son)\s+con\b"
)


def pregunta_que_trae(texto: str) -> bool:
    limpio = " ".join(_tokens_en_orden(texto))
    return bool(_PREGUNTA_QUE_TRAE.search(limpio)) and ("?" in (texto or "") or len(limpio.split()) <= 10)


# «No le ha llegado el almuerzo», «no me han traído nada», «todavía no llega».
_RECLAMA_NO_LLEGO = re.compile(
    r"\b(?:no|nunca)\s+(?:\w+\s+){0,3}?"
    r"(?:llegado|llega|llegan|llego|llegaron|traido|traida|trajeron|recibido|recibi|recibimos)\b"
)
# «Será que ya le llevan el almuerzo», «ya me lo traen», «cuándo le traen».
_PREGUNTA_ENTREGA = re.compile(
    r"\b(?:ya|cuando)\s+(?:\w+\s+){0,2}?"
    r"(?:llevan|lleva|traen|trae|mandan|manda|envian|envia|viene|vienen|sale|salen|salio|"
    r"llega|llegan|despachan|despacharon|mandaron|enviaron)\b"
    r"|\bsera\s+que\s+(?:\w+\s+){0,4}?(?:llevan|lleva|traen|trae|mandan|manda|llega|llegan)\b"
    # «Hay va el domicilio?» (30 nov, recién confirmado): pregunta si ya va.
    r"|\b(?:ya|hay|ahi|ay)\s+va\s+(?:el|mi|la)\s+(?:domicilio|pedido|almuerzo|desayuno|comida)\b"
)
# «¿Ya me mandan el menú?» o «ya me traen otro almuerzo» no preguntan por un pedido hecho.
_NO_ES_ENTREGA = {"menu", "carta", "lista", "precios", "nequi", "daviplata", "otro", "otra", "mas"}


def reclama_no_llego(texto: str) -> bool:
    return bool(_RECLAMA_NO_LLEGO.search(normalizar(texto)))


def consulta_por_entrega(texto: str) -> bool:
    """¿Pregunta o reclama por un pedido que ya hizo, con sus palabras?"""
    if palabras(texto) & _NO_ES_ENTREGA:
        return False
    limpio = normalizar(texto)
    return bool(_RECLAMA_NO_LLEGO.search(limpio) or _PREGUNTA_ENTREGA.search(limpio))


# «Ya te pagué el saldo por Nequi»: reporta un pago (lo interpreta la IA),
# no pregunta cuánto debe.
_REPORTA_PAGO = {
    "pague", "pagado", "pagamos", "pago", "transferi", "consigne", "consignado",
    "abone", "abono", "comprobante",
}


def reporta_pago(texto: str) -> bool:
    return bool(palabras(texto) & _REPORTA_PAGO)


# «Ya lo envío», «ya te lo había enviado», «ya te mando el comprobante» (28 nov):
# habla del comprobante. Antes: «no estoy seguro de haberte entendido».
_AVISA_COMPROBANTE = re.compile(
    r"\bya\s+(?:te\s+|le\s+|se\s+)?(?:lo|la|el\s+comprobante|la\s+foto|el\s+pantallazo)?\s*"
    r"(?:(?:te|le|se)\s+)?(?:(?:lo|la)\s+)?"
    r"(?P<verbo>envio|mando|paso|envie|mande|pase|habia\s+enviado|habia\s+mandado|he\s+enviado|"
    r"envi|mandamos|enviamos)\b"
)
_YA_LO_HIZO = ("envie", "mande", "pase", "habia", "he ")


def avisa_comprobante(texto: str) -> str:
    """«ya_enviado» si dice que ya lo mandó, «por_enviar» si lo va a mandar, o vacío.
    Solo en mensajes cortos: «ya te mando 2 almuerzos» es un pedido."""
    tokens = _tokens_en_orden(texto)
    if len(tokens) > 8 or menciona_cantidad(texto):
        return ""
    m = _AVISA_COMPROBANTE.search(" ".join(tokens))
    if not m:
        return ""
    return "ya_enviado" if m.group("verbo").startswith(_YA_LO_HIZO) else "por_enviar"


_LETRAS_O_NUMEROS = re.compile(r"[^\W_]")


def solo_emojis(texto: str) -> bool:
    """«😔», «😢🙏»: nada que leer (los de «recibido» ya los atiende `_da_por_recibido`)."""
    return bool((texto or "").strip()) and not _LETRAS_O_NUMEROS.search(texto)


# «Pago de 02 empanadas» junto al comprobante (29 nov): dice qué pagó, no pide
# otra vez. La IA lo tomó como pedido y el bot empezó uno nuevo.
_DESCRIBE_UN_PAGO = re.compile(
    r"^\s*(?:el\s+|este\s+(?:es\s+el\s+)?)?(?:pago|comprobante|transferencia|abono|consignacion)\s+(?:de|del|por)\b",
    re.MULTILINE,
)


def describe_un_pago(texto: str) -> bool:
    return bool(_DESCRIBE_UN_PAGO.search(normalizar(texto)))


# «Yo aviso cuando lo manden»: el pedido no sale hasta que el cliente diga.
# «Le aviso cuando pague» habla del pago, no del envío.
_DICE_QUE_AVISA = re.compile(
    r"\b(?:yo\s+)?(?:te|le|les)\s+(?:aviso|digo)\s+cuando\b"
    r"|\byo\s+(?:te\s+|le\s+|les\s+)?aviso\b"
    r"|\bcuando\s+yo\s+(?:avise|diga)\b"
    r"|\bhasta\s+que\s+yo\s+(?:avise|diga)\b"
    r"|\bno\s+(?:me\s+)?(?:lo|la|los|las)\s+(?:mande|manden|envie|envien|traiga|traigan|suba|suban)\s+(?:todavia|aun|hasta)\b"
    # «Te aviso a qué hora», «ya te confirmo para llevarlo», «te digo la hora».
    r"|\b(?:te|le|les)\s+(?:aviso|digo|confirmo)\s+(?:a\s+que\s+hora|la\s+hora"
    r"|para\s+(?:que\s+)?(?:me\s+)?(?:lo|la|los|las)?\s*(?:llev|mand|envi|sub|tra)\w*)"
    # «Ya te confirmo» al final: confirma después (no es «sí» al pedido).
    r"|\bya\s+(?:te|le|les)\s+confirmo\s*[.!]*\s*$"
    # «Me guardas un menú 1»: lo separa y avisa cuándo mandarlo.
    r"|\b(?:me|nos)\s+(?:guardas|guarda|guardan|separas|separa|separan|apartas|aparta|apartan)\b",
    re.MULTILINE,
)
_SOBRE_EL_PAGO = {"nequi", "daviplata", "transferencia", "transfiero", "plata", "consigno", "pague", "pago", "comprobante"}

# «Ya lo pueden mandar»: solo cuenta si su pedido estaba esperando el aviso.
_YA_PUEDEN_ENVIAR = re.compile(
    r"\bya\s+(?:(?:me|nos)\s+)?(?:(?:lo|la|los|las)\s+)?pued\w+\s+(?:mandar|enviar|traer|subir|llevar)"
    r"|\bya\s+(?:mandenlo|mandalo|envienlo|envialo|traiganlo|traelo|subanlo|manden|envien|traigan|suban)\b"
    r"|\b(?:mandenlo|mandalo|envienlo|envialo|traiganlo|traelo|subanlo)\s+ya\b"
)


# «Me avisas cuando salga por favor» (regla del negocio, 18 nov): el cliente pide
# que le avisen cuando el pedido salga. El bot ya avisa «va en camino» al
# despacharlo, así que solo se responde «¡Con gusto!». No confundir con «yo te
# aviso cuando lo manden» (`dice_que_avisa`), que deja el pedido esperando.
_PIDE_AVISO_SALIDA = re.compile(
    r"\b(?:(?:me|nos)\s+(?:(?:puedes|puede|pueden|podrias|podria|podrian)\s+)?"
    r"(?:avisas|avisan|avisa|avise|avisen|avisar|dices|dicen|decir|confirmas|confirman|confirmar)"
    r"|avisame|avisenme|avisanos|avisennos|me\s+avisas?)\s+"
    r"(?:cuando|apenas|en\s+cuanto|una\s+vez)\s+"
    r"(?:(?:lo|la|los|las|me\s+lo|me\s+la)\s+)?"
    r"(?:salga|salgan|sale|mandes|manden|mande|envies|envien|envie|despachen|despache|saquen|"
    r"vaya|vayan|suban|suba|este\s+listo|este\s+lista|este\s+en\s+camino|vaya\s+en\s+camino)\b"
)
# Lo que puede acompañar el pedido de aviso sin que el mensaje diga nada más.
_RELLENO_AVISO_SALIDA = {
    "el", "la", "los", "las", "mi", "pedido", "pedidos", "almuerzo", "almuerzos", "domicilio",
    "comida", "desayuno", "porfavor", "plis", "pls", "si", "ya", "ok", "listo", "vale", "va", "para", "aca",
}


def pide_aviso_de_salida(texto: str) -> bool:
    """«Me avisas cuando salga», «avísame cuando lo manden porfa», sin nada más."""
    limpio = normalizar(texto)
    for signo in "¿?¡!.,;:()\"'":
        limpio = limpio.replace(signo, " ")
    limpio = " ".join(limpio.split())
    encontrado = _PIDE_AVISO_SALIDA.search(limpio)
    if not encontrado:
        return False
    resto = palabras(limpio[:encontrado.start()] + " " + limpio[encontrado.end():])
    resto = palabras(_EMOJIS_DE_RECIBIDO.sub(" ", " ".join(resto)))
    return resto <= _CORTESIA | _RELLENO_AVISO_SALIDA


def menciona_aviso_de_salida(texto: str) -> bool:
    """«…me avisas cuando salga porfa» dentro de un mensaje que dice algo más."""
    return bool(_PIDE_AVISO_SALIDA.search(normalizar(texto)))


def dice_que_avisa(texto: str) -> bool:
    return bool(_DICE_QUE_AVISA.search(normalizar(texto))) and not (palabras(texto) & _SOBRE_EL_PAGO)


def sin_frase_de_aviso(texto: str) -> str:
    """«Me guardas un menú 1 / Ya te confirmo para llevarlo» → «un menú 1 / ya»:
    lo que queda del pedido sin la parte de «yo aviso» (para volver a
    preguntarle a la IA cuando la frase la confundió)."""
    return " ".join(_DICE_QUE_AVISA.sub(" ", normalizar(texto)).split())


def ya_pueden_enviar(texto: str) -> bool:
    return bool(_YA_PUEDEN_ENVIAR.search(normalizar(texto))) and not (palabras(texto) & _SOBRE_EL_PAGO)


# «Dame el Nequi», «¿a qué Daviplata?», «¿cómo pago?», «quiero pagar»: pide
# los datos para pagar. Antes caía en «no te entendí» con el menú.
_DATOS_PAGO = {
    "nequi", "daviplata", "llave", "bre b", "breb", "bre-b", "consignar", "consigno",
    "transferir", "transfiero", "numero de cuenta", "datos de pago", "datos para pagar",
    "quiero pagar", "voy a pagar", "para pagar", "como pago", "como le pago", "como les pago",
    "como te pago", "donde pago", "donde le pago", "donde consigno", "donde transfiero",
    "a que numero", "medios de pago", "medio de pago",
    # «¿A este mismo número envío?», «¿a cuál número le mando?»
    "este mismo numero", "a este numero", "al mismo numero", "a cual numero", "cual numero",
    "que numero", "donde envio", "a donde envio", "donde le envio", "donde mando", "a donde mando",
    "numero para pagar",
}
# Ya lo hizo: eso es un pago reportado (lo verifica una persona), no una pregunta.
_YA_PAGO = {
    "pague", "pagado", "pagamos", "transferi", "consigne", "consignado", "abone", "comprobante",
    "envie", "mande",
}


_NUMERO_DICHO = r"(\d{1,2}|una|uno|un|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez)"
_CANTIDAD_CORREGIDA = re.compile(
    rf"\b{_NUMERO_DICHO}\s+(?:no\s+mas|nada\s+mas|nomas)\b|\b(?:solo|solamente|son|mejor)\s+{_NUMERO_DICHO}\b"
)


def _a_numero(palabra: str) -> int:
    return int(palabra) if palabra.isdigit() else {"una": 1, "uno": 1, "un": 1}.get(palabra) or _NUMEROS[palabra]


def cantidad_corregida(texto: str) -> int | None:
    """«3 arepas no, dos no más», «solo dos», «son 2»: la cantidad que corrige.
    None si no dice una."""
    encontrada = None
    for m in _CANTIDAD_CORREGIDA.finditer(normalizar(texto)):
        encontrada = _a_numero(m.group(1) or m.group(2))
    return encontrada or None


# «¿Tienen arepitas con queso?» → «Me regalas 3 apto 1401» (30 nov): la cantidad
# sola, sin repetir el producto. El número no puede ser plata («con 20», «20 mil»).
_CANTIDAD_SIN_PRODUCTO = re.compile(
    r"\b(?:regalas|regala|regalame|regalan|das|da|dame|mandas|manda|mandame|envias|envia|enviame|"
    r"vendes|vende|vendame|quiero|quisiera|necesito|pon|ponme|ponle|serian|seria)\s+"
    rf"{_NUMERO_DICHO}\b(?!\s*(?:mil|k|lucas|pesos|\d|[.,]\d))"
)


def cantidad_sin_producto(texto: str) -> int | None:
    """«Me regalas 3», «dame dos»: cuántos quiere de lo que ya está hablando."""
    m = _CANTIDAD_SIN_PRODUCTO.search(normalizar(texto))
    return _a_numero(m.group(1)) if m else None


_LINEA_CANTIDAD_Y_NOMBRE = re.compile(rf"^{_NUMERO_DICHO}\s+([a-zñ]+)$")


def lineas_de_cantidad(texto: str) -> list[tuple[int, str]]:
    """Las líneas que solo dicen cantidad y nombre corto («Dos arepas»), en orden.
    Sin «y» ni «más» adelante: así no se confunden con un producto más."""
    salida = []
    for linea in (texto or "").splitlines():
        limpio = normalizar(linea).strip(" .,!¡?¿")
        m = _LINEA_CANTIDAD_Y_NOMBRE.match(limpio)
        if m:
            salida.append((_a_numero(m.group(1)), m.group(2)))
    return salida


_LINEA_NOMBRE_Y_CANTIDAD = re.compile(r"^([a-zñ][a-zñ ]*?)[\s.:,x-]*(\d{1,2})$")


def lineas_nombre_cantidad(texto: str) -> list[tuple[str, int]]:
    """Las líneas en forma de lista «Caldo de costilla 1», «Carne en bistec .1»:
    `[(nombre sin tildes, cantidad)]`, en orden."""
    salida = []
    for linea in (texto or "").splitlines():
        limpio = normalizar(linea).strip(" !¡?¿")
        m = _LINEA_NOMBRE_Y_CANTIDAD.match(limpio)
        if m and int(m.group(2)) > 0:
            salida.append((" ".join(m.group(1).split()), int(m.group(2))))
    return salida


def pide_datos_pago(texto: str) -> bool:
    limpio, tokens = normalizar(texto), palabras(texto)
    if tokens & _YA_PAGO:
        return False
    return _coincide(limpio, tokens, _DATOS_PAGO) or quiere_pagar_ya(texto)


# «¿Te cancelo de una vez?» (30 nov): quiere pagar ya; se le dicen los datos de pago.
# En efectivo o con billete no: eso es el billete de su pedido.
_PAGA_EN_EFECTIVO = {"efectivo", "billete", "mil", "cash", "contraentrega", "sencillo"}


# «El viernes te cancelo todo» es pagar después: eso no pide los datos ya.
_PAGA_DESPUES = {
    "lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo", "manana", "quincena",
    "despues", "luego", "semana", "mes", "fin", "tarde", "noche", "llegue", "llegar",
}
_PAGA_AHORA = {"una", "ya", "ahora", "ahorita", "inmediato", "adelantado", "anticipado"}


def quiere_pagar_ya(texto: str) -> bool:
    tokens = palabras(texto)
    return (cancelar_es_pagar(texto) and not tokens & _PAGA_EN_EFECTIVO and not tokens & _PAGA_DESPUES
            and bool(tokens & _PAGA_AHORA or "?" in (texto or ""))
            and not re.search(r"\$|\d\s*(?:mil|k)\b|\d{4,}", normalizar(texto)))


_PIDE_EL_NUMERO = {
    "cual", "cuales", "numero", "donde", "como", "pasa", "pasas", "pasame", "regala", "regalas",
    "regalame", "dame", "das", "manda", "mandas", "mandame", "envia", "envias", "enviame",
}


def pregunta_datos_pago(texto: str) -> bool:
    """«¿Cuál es la llave?», «¿a qué número?», «pásame el Nequi»: pide el número. «Nequi»
    solo, en el paso del medio de pago, es la respuesta y no una pregunta."""
    return pide_datos_pago(texto) and ("?" in (texto or "") or bool(palabras(texto) & _PIDE_EL_NUMERO))


def pregunta_tiempo(texto: str) -> bool:
    """«¿Cuánto se demoran?», «¿cuánto tiempo tarda el domicilio?»."""
    return _coincide(normalizar(texto), palabras(texto), _PREGUNTA_TIEMPO)


# Palabras que dicen cuántos pide, para `menciona_cantidad`. «Otro» y «unos» también
# («me mandas otro almuerzo», «unas empanadas»). «Un par» ya cuenta por el «un».
_CANTIDADES = {
    "un", "una", "uno", "unos", "unas", "dos", "tres", "cuatro", "cinco", "seis", "siete",
    "ocho", "nueve", "diez", "media", "otro", "otra",
}


# «Veci, una pregunta…», «un favor», «otra pregunta», «otra vez», «hace media hora»:
# ahí no hay cantidad (caso real: se tomó como pedido y no se le mandaron los helados).
_NO_ES_CANTIDAD = re.compile(
    r"\b(?:un|una|otro|otra)\s+(?:pregunt\w*|duda\w*|consulta\w*|favor\w*|inquietud|cosa\w*|pregunton|vez)\b"
    r"|\bmedia\s+hora\b"
)


# «¿Aún tiene almuerzo?», «¿hay desayunos?», «todavía quedan almuerzos»: pregunta si
# hay servicio de esa franja (caso real del 10 nov: terminaba en «no te entendí»).
_PREGUNTA_FRANJA = re.compile(
    r"\b(?:hay|ay|tiene|tienen|tienes|queda|quedan|habra|vende|venden|dan)\s+"
    r"(?:(?:el|la|los|las|de|del|algo|todavia|aun)\s+)*"
    r"(almuerzos?|desayunos?|comidas?\s+rapidas?|comidas?|helados?|corrientazos?|servicio)\b"
)


def franja_preguntada(texto: str) -> str:
    """Lo que pregunta si hay («almuerzo», «comidas rapidas»), o "". Con cantidad es
    un pedido («hay 2 almuerzos para el 301?»): eso no."""
    if menciona_cantidad(texto):
        return ""
    limpio = normalizar(texto)
    # «¿Qué hay de almuerzo hoy?» pide el menú, no si hay servicio.
    if _PREGUNTA_QUE_HAY.search(limpio):
        return ""
    m = _PREGUNTA_FRANJA.search(limpio)
    return m.group(1) if m else ""


_PREGUNTA_QUE_HAY = re.compile(r"\b(?:que|q|cual|cuales)\s+(?:hay|ay|tiene|tienen|tienes|venden|vende|dan)\b")


def menciona_cantidad(texto: str) -> bool:
    """True si el texto trae una cantidad («quiero 2 almuerzos», «me mandas un
    almuerzo»). Sirve para distinguir un pedido de una pregunta por el menú
    cuando ambos usan las mismas palabras (almuerzo, pedido, domicilio…)."""
    texto = _NO_ES_CANTIDAD.sub(" ", normalizar(texto))
    return any(p.isdigit() or p in _CANTIDADES for p in palabras(texto))


# «Mejor pago en efectivo», «cambio el pago a nequi»: cambia el medio de un pedido ya hecho.
_CAMBIA_PAGO = {
    "mejor", "cambio", "cambia", "cambiar", "cambiame", "cambien", "prefiero", "en vez",
    "ya no", "mas bien", "al final",
}


_NOMBRES_MEDIO = {"nequi", "daviplata", "efectivo", "transferencia", "cash", "contraentrega", "bancolombia"}


def cambia_medio_pago(texto: str) -> bool:
    """¿Dice que paga de otra forma («mejor pago en efectivo»)? Debe nombrar un medio:
    «mejor no me manden nada» no es esto. El medio lo saca `detectar_metodo_pago`."""
    tokens = palabras(texto)
    return (
        bool(tokens & _NOMBRES_MEDIO)
        and _coincide(normalizar(texto), tokens, _CAMBIA_PAGO)
        and not tokens & _YA_PAGO  # «ya pagué por nequi» es otra cosa
    )


# Lo que puede ir en una respuesta de apartamento («Torre 2, apto 304»,
# «es el 1424»). Cualquier otra palabra («con fruta») no es un apartamento.
_PALABRAS_APARTAMENTO = {
    "torre", "t", "bloque", "blq", "interior", "int", "apto", "apartamento", "apartamentos",
    "apt", "ap", "casa", "piso", "no", "numero", "num", "#", "es", "el", "la", "en", "de",
    "mi", "al", "para", "y", "edificio", "conjunto", "porteria", "local", "oficina",
}


def parece_apartamento(texto: str) -> bool:
    """¿La respuesta a «¿cuál es tu apartamento?» es de verdad un apartamento?
    Debe traer un número y nada más que palabras de dirección. Caso real: el
    cliente respondió «Con fruta» y se creó un cliente llamado «Con fruta»."""
    tokens = _tokens_en_orden(texto)
    if not tokens or not any(any(c.isdigit() for c in t) for t in tokens):
        return False
    return all(
        any(c.isdigit() for c in t) or t in _PALABRAS_APARTAMENTO or not any(c.isalnum() for c in t)
        for t in tokens
    )


def palabras_de_lugar(texto: str) -> set[str]:
    """Lo que distingue un apartamento además del número: «Roble 818» → {roble}.
    «Torre 2, apto 304» → vacío (son palabras de dirección, no un conjunto)."""
    return {
        t for t in _tokens_en_orden(texto)
        if t not in _PALABRAS_APARTAMENTO and t.isalpha()
    }


# «sin sopa», «no quiero sopa», «quítale la sopa», «la sopa no». «No me cambien
# la sopa» no cuenta: ahí sí la quiere.
_SIN_SOPA = re.compile(
    r"\bsin\s+(?:la\s+)?sopa\b"
    r"|\bno\b(?:\s+(?!cambi)\w+){0,3}?\s+sopa\b"
    r"|\b(?:quit|sac)\w*\s+(?:la\s+)?sopa\b"
    r"|\bsopa\s+no\b"
)
_CAMBIO_DE_SOPA = re.compile(r"\b(?:frutas?|huevos?)\b")


_CANTIDADES_DE_CADA = {"un": 1, "una": 1, "uno": 1, "dos": 2, "tres": 3, "cuatro": 4}
# «Un menú de cada uno», «uno de cada menú», «2 almuerzos de cada uno». «Un jugo de
# cada uno» o «una bandeja de cada una» no: ahí no habla de los menús.
_DE_CADA_MENU = re.compile(
    r"\b(?P<n>\d{1,2}|un|una|uno|dos|tres|cuatro)\s+(?:(?P<menu>menus?|almuerzos?)\s+)?de\s+cada\s+"
    r"(?P<cual>uno|una|menu|almuerzo|tipo)\b"
)


def pide_de_cada_menu(texto: str) -> int:
    """Cuántos pide de cada menú, o 0 si no pide «de cada uno»."""
    encontrado = _DE_CADA_MENU.search(normalizar(texto))
    if not encontrado:
        return 0
    n = encontrado["n"]
    return int(n) if n.isdigit() else _CANTIDADES_DE_CADA[n]


# El número va en la misma línea: en «1 almuerzo⏎1 especial…» el «1» de abajo es
# la cantidad del especial, no el menú 1 (27 nov).
_MENU_CON_NUMERO = re.compile(
    r"\b(?:menus?|almuerzos?)[ \t]*(?:no\.?[ \t]*|n[°º][ \t]*|numero[ \t]*|#[ \t]*)?(\d{1,2})\b"
)


def numeros_de_menu(texto: str) -> set[str]:
    """«El menú 2», «almuerzo No. 1» → los números de menú que nombra."""
    return set(_MENU_CON_NUMERO.findall(normalizar(texto)))


# «1 almuerzo», «dos almuerzos»: cuántos almuerzos pide sin decir todavía cuál.
_ALMUERZOS_SIN_CUAL = re.compile(
    r"\b(\d{1,2}|un|una|uno|dos|tres|cuatro|cinco)\s+(?:almuerzos?|almuercitos?|corrientazos?)\b"
)
# Palabras que suman otro plato: «1 almuerzo y 1 especial», «otro especial».
_SUMA_OTRO_PLATO = {"y", "mas", "otro", "otra", "otros", "otras", "tambien", "ademas", "aparte"}


def almuerzos_sin_decir_cual(texto: str) -> int:
    """«Por favor 1 almuerzo / 1 especial carne a la plancha» (27 nov): pide un
    almuerzo y en la línea de abajo dice cuál. Devuelve cuántos almuerzos pidió así,
    o 0 si nombra un menú por número o algo suma otro plato («y», «otro»…)."""
    if numeros_de_menu(texto) or _SUMA_OTRO_PLATO & palabras(texto):
        return 0
    return sum(int(n) if n.isdigit() else _NUMEROS[n] for n in _ALMUERZOS_SIN_CUAL.findall(normalizar(texto)))


# La nota es lo que el cliente quiere para cocina. La IA a veces escribe ahí lo
# que está pensando («cliente pidió… pero hay múltiples menús»).
_COMENTARIO_DE_LA_IA = re.compile(
    r"\bcliente\s+(?:pidio|dijo|quiere|solicito|menciono)\b|\bhay\s+(?:multiples|varios|varias)\b|\bambiguo\b"
)


def parece_comentario_de_la_ia(nota: str) -> bool:
    return bool(_COMENTARIO_DE_LA_IA.search(normalizar(nota)))


def sopa_resuelta(nota: str) -> bool:
    """¿La nota ya dice qué hacer con la sopa? (sin sopa, o fruta o huevo a cambio)."""
    limpio = normalizar(nota)
    return bool(_SIN_SOPA.search(limpio) or _CAMBIO_DE_SOPA.search(limpio))


# El huevo o la fruta de un almuerzo van por la SOPA, a menos que el cliente diga qué
# cambia (regla del negocio, 25 nov). Caso real, 23 nov: «pollo / frijol / Huevo» y la
# IA anotó «con huevo en vez del jugo» sin que el cliente hablara del jugo.
_BEBIDA = r"(?:(?:el|la|del|de)\s+)*(?:jugo|bebida|limonada|fresco|refresco)"
_FRUTA_O_HUEVO = r"(frutas?|huevos?)"
_CAMBIO_POR_BEBIDA = re.compile(
    rf"\b{_FRUTA_O_HUEVO}\s+(?:en\s+vez|en\s+lugar|a\s+cambio)\s+{_BEBIDA}\b"
    rf"|\b{_FRUTA_O_HUEVO}\s+por\s+{_BEBIDA}\b"
    rf"|\bcambi\w*\s+{_BEBIDA}\s+por\s+(?:un\s+|una\s+|la\s+|el\s+)?{_FRUTA_O_HUEVO}\b",
    re.IGNORECASE,
)
# El cliente sí habló de cambiar o quitar la bebida: su cambio se respeta.
_CLIENTE_CAMBIA_BEBIDA = re.compile(
    rf"\b(?:en\s+vez|en\s+lugar|a\s+cambio|por|sin)\s+{_BEBIDA}\b"
    rf"|\b(?:cambi|quit|reemplaz)\w*\s+(?:me\s+)?{_BEBIDA}\b"
    rf"|\bno\s+(?:\w+\s+){{0,2}}?{_BEBIDA}\b"
)


def cambia_por_bebida(nota: str) -> bool:
    """¿La nota dice que el huevo o la fruta van en vez del jugo?"""
    return bool(_CAMBIO_POR_BEBIDA.search(nota or ""))


def cliente_cambia_bebida(texto: str) -> bool:
    """«Huevo en vez del jugo», «sin jugo», «cámbiame el jugo»: lo dijo el cliente."""
    return bool(_CLIENTE_CAMBIA_BEBIDA.search(normalizar(texto)))


def huevo_o_fruta_por_la_sopa(nota: str, texto: str) -> str:
    """Corrige el huevo o la fruta que la IA puso en vez del jugo cuando el cliente
    (`texto`) no dijo eso: va en vez de la sopa. Lo demás de la nota queda igual."""
    if not nota or cliente_cambia_bebida(texto):
        return nota
    return _CAMBIO_POR_BEBIDA.sub(lambda m: f"{next(g for g in m.groups() if g)} en vez de sopa", nota)


# «Huevos pericos», «huevo tibio»: es el huevo que se vende solo, no el del caldo.
_HUEVO_PREPARADO = r"(?!\s+(?:peric|ranch|tibi|revuel|frit|batid|cacer|cocin|al\s+gusto))"
# «Caldo de costilla con huevo», «caldo de huevo y costilla». «Caldo de costilla y un
# huevo» no: ahí el huevo es otro producto.
_CALDO_Y_LO_QUE_LLEVA = re.compile(
    rf"\bcaldos?(?:\s+(?:de|con(?:\s+un)?|y|papas?|costillas?|huevos?\b{_HUEVO_PREPARADO}))+"
)
_HUEVO_DEL_CALDO = re.compile(r"\b(?:de|con(?:\s+un)?|y)\s+huevos?\b")


def caldo_con_costilla_y_huevo(texto: str) -> bool:
    return any(
        "costilla" in m.group() and _HUEVO_DEL_CALDO.search(m.group())
        for m in _CALDO_Y_LO_QUE_LLEVA.finditer(normalizar(texto))
    )


_ADICION_DE_HUEVO = re.compile(r"\badicion(?:al)?\s+(?:de\s+)?huevo\b|\bhuevo\s+adicional\b")
_SIN_ADICION = re.compile(r"\b(?:sin|no|quit\w*)\s+(?:la\s+|el\s+|una\s+|un\s+)?(?:adicion|huevo)")


def caldo_del_desayuno_con_huevo(texto: str) -> bool:
    """En un desayuno completo, que ya trae huevos, la adición solo cuenta si es clara:
    «caldo de costilla con huevo» o «adición de huevo». «Caldo de costilla y huevos
    pericos» o «caldo de papa con huevo» son lo que el desayuno ya incluye."""
    limpio = re.sub(r"[()]", " ", normalizar(texto))
    if _SIN_ADICION.search(limpio):
        return False
    return bool(_ADICION_DE_HUEVO.search(limpio)) or any(
        "costilla" in m.group() and re.search(r"\b(?:de|con(?:\s+un)?)\s+huevo\b", m.group())
        for m in _CALDO_Y_LO_QUE_LLEVA.finditer(limpio)
    )


def sin_huevo_del_caldo(nota: str) -> str:
    """La nota sin la adición: «caldo de costilla con huevo, pan» → «caldo de costilla, pan».
    Los huevos del desayuno («huevos pericos») siguen."""
    quitada = re.sub(
        r"\s*\(?\b(?:(?:con|y|m[aá]s)\s+)?(?:una?\s+)?(?:adici[oó]n(?:al)?\s+(?:de\s+)?)?huevo\b(?:\s+adicional)?\)?",
        "", nota or "", flags=re.IGNORECASE,
    )
    return ", ".join(p.strip() for p in quitada.split(",") if p.strip())


def sin_costilla_ni_huevo(nota: str) -> str:
    """Lo que queda de la nota cuando el producto ya dice qué lleva el caldo."""
    quitada = re.sub(r"\b(?:(?:con|y|de|en)\s+)*(?:una?\s+)?(?:costillas?|huevos?)\b", "", nota or "", flags=re.IGNORECASE)
    return ", ".join(p.strip() for p in quitada.split(",") if p.strip())


def lleva_ingrediente(nombre: str, nota: str, ingrediente: str) -> bool:
    """¿El plato lleva «huevo» o «costilla», por su nombre o por la nota? Si la nota
    dice «sin huevo» o «en vez de costilla», no. El huevo preparado («pericos») no
    cuenta: es otro plato."""
    limpio = normalizar(nota)
    palabra = rf"{ingrediente}s?\b" + (_HUEVO_PREPARADO if ingrediente == "huevo" else "")
    if re.search(rf"\b(?:sin|no|en\s+vez|en\s+lugar|por)\s+(?:(?:de|del|el|la|los|las)\s+)*{palabra}", limpio):
        return False
    return bool(re.search(rf"\b{palabra}", f"{normalizar(nombre)} , {limpio}"))


# Lo que puede acompañar la lista de partes del almuerzo sin cambiar el pedido.
_RELLENO_ALMUERZO = {
    "me", "nos", "regalas", "regala", "regalame", "das", "da", "dame", "quiero", "quisiera", "con", "de", "del",
    "el", "la", "un", "una", "uno", "almuerzo", "almuercito", "para", "estar", "pendiente", "si", "ok", "listo",
}


def palabras_del_almuerzo(texto: str) -> set[str]:
    """Las palabras que quedan sin la cortesía ni el «me avisas cuando salga»."""
    limpio = _PIDE_AVISO_SALIDA.sub(" ", normalizar(texto))
    return {p for p in re.findall(r"\w+", limpio) if p not in _CORTESIA | _RELLENO_ALMUERZO}


CAMBIA_SOPA = "cambia"
BANDEJA = "bandeja"
_PIDE_BANDEJA = re.compile(r"\bbandejas?\b|\bsin\s+(?:la\s+)?sopa\b|\bsin\s+nada\b|^nada$")
_PALABRAS_CAMBIO_SOPA = {
    "fruta", "frutas", "huevo", "huevos", "bandeja", "bandejas", "sopa", "sin", "nada", "con", "por", "la",
    "el", "de", "un", "una", "uno", "otro", "otra", "y", "mejor", "si", "porfa", "favor", "gracias", "veci",
    "vecina", "vecino", "cambiala", "cambiar", "dejala", "dejalo", "asi", "ambos", "los", "dos", "1", "2", "3",
    "como", "solo", "sola", "esa", "ese", "quiero", "me", "lo", "dame",
}


def detectar_cambio_de_sopa(texto: str) -> str:
    """Respuesta a «ya no hay sopa»: `CAMBIA_SOPA`, `BANDEJA` o "" si no queda claro.
    La fruta o el huevo mandan, como en `es_bandeja_sin_sopa`: «sin sopa, con fruta»
    sigue siendo el menú."""
    limpio = normalizar(texto)
    if _CAMBIO_DE_SOPA.search(limpio):
        return CAMBIA_SOPA
    return BANDEJA if _PIDE_BANDEJA.search(limpio.strip(" .!")) else ""


def pide_fruta_y_huevo(texto: str) -> bool:
    tokens = palabras(texto)
    return bool(tokens & {"fruta", "frutas"} and tokens & {"huevo", "huevos"})


def nota_cambio_de_sopa(texto: str) -> str:
    """La nota para cocina: «Sopa por fruta». Si reparte («1 fruta y 1 huevo»), lo
    que escribió el cliente."""
    if pide_fruta_y_huevo(texto):
        return f"Sopa por: {texto.strip()[:80]}"
    return "Sopa por fruta" if palabras(texto) & {"fruta", "frutas"} else "Sopa por huevo"


def trae_mas_que_cambio_de_sopa(texto: str) -> bool:
    """«Con fruta y un jugo»: dice algo más, y eso lo lee la IA."""
    return bool(palabras(texto) - _PALABRAS_CAMBIO_SOPA)


def es_bandeja_sin_sopa(nota: str) -> bool:
    """¿Quita la sopa sin pedir a cambio fruta ni huevo (los únicos cambios que
    se permiten)? Entonces no es el menú: es solo la bandeja, y vale distinto."""
    limpio = normalizar(nota)
    return bool(_SIN_SOPA.search(limpio)) and not _CAMBIO_DE_SOPA.search(limpio)


def vuelve_a_llevar_sopa(nota: str) -> bool:
    """«Mejor con sopa», «mejor con fruta»: ya no es solo la bandeja."""
    limpio = normalizar(nota)
    return not _SIN_SOPA.search(limpio) and bool(
        re.search(r"\bsopa\b", limpio) or _CAMBIO_DE_SOPA.search(limpio)
    )


# «Menú mixto», «un mixto», «con los dos principios»: no es otro producto, es una
# nota para cocina.
_MIXTO = re.compile(r"\bmixt[oa]s?\b|\b(?:los\s+)?dos\s+principios\b")
_MIXTO_EN_NOTA = re.compile(r"\b(?:men[uú]s?\s+)?mixt[oa]s?\b|\b(?:con\s+)?(?:los\s+)?dos\s+principios\b", re.IGNORECASE)
NOTA_MIXTO = "Mixto: los dos principios"


def pide_mixto(texto: str) -> bool:
    return bool(_MIXTO.search(normalizar(texto)))


def nota_con_mixto(nota: str) -> str:
    """La nota del ítem con el mixto dicho una sola vez y claro para cocina."""
    resto = _MIXTO_EN_NOTA.sub("", nota or "").strip(" ,;.-")
    return f"{NOTA_MIXTO}, {resto}" if resto else NOTA_MIXTO


PALABRAS_PEDIDO_CLARO = 8


# Palabras que no distinguen una opción de otra al responder «¿cuál quieres?».
_VACIAS_OPCION = {
    "de", "del", "la", "el", "los", "las", "un", "una", "uno", "con", "al", "a", "en", "y", "o",
    "que", "sea", "esa", "ese", "quiero", "por", "favor", "porfa", "si", "mejor", "dame", "me",
    "regalas", "gracias", "veci", "vecina", "vecino",
}


def _raices_opcion(texto: str) -> set[str]:
    return {p[:5] for p in palabras(texto) if p not in _VACIAS_OPCION}


def elegir_opcion(texto: str, opciones: list[dict]) -> str:
    """El nombre de la opción que escogió el cliente, o "" si no queda claro.
    Vale el número de la lista («2»), una palabra del nombre («la rellena») o de
    lo que trae («la de huevo»). Sin adivinar: un empate no elige ninguna, y lo
    que comparten todas (la palabra «arepa») no distingue."""
    tokens = palabras(texto)
    if len(tokens) == 1 and next(iter(tokens)).isdigit():
        posicion = int(next(iter(tokens)))
        return opciones[posicion - 1]["nombre"] if 1 <= posicion <= len(opciones) else ""
    dichas = _raices_opcion(texto)
    nombres = {o["nombre"]: _raices_opcion(o["nombre"]) for o in opciones}
    comunes = set.intersection(*nombres.values()) if nombres else set()

    por_nombre = {}
    for nombre, raices in nombres.items():
        propias = raices - comunes
        if propias & dichas:
            # A igual coincidencia gana la que no tiene palabras de más: «con
            # queso» es «Arepa con queso», no «Arepa con queso y jamón».
            por_nombre[nombre] = (len(propias & dichas), -len(propias - dichas))
    elegida = _unica_mejor(por_nombre)
    if elegida or por_nombre:
        return elegida
    por_contenido = {}
    for opcion in opciones:
        coinciden = _raices_opcion(opcion.get("descripcion") or "") & dichas
        if coinciden:
            por_contenido[opcion["nombre"]] = (len(coinciden),)
    return _unica_mejor(por_contenido)


def _unica_mejor(puntajes: dict) -> str:
    if not puntajes:
        return ""
    mejor = max(puntajes.values())
    ganadoras = [nombre for nombre, puntaje in puntajes.items() if puntaje == mejor]
    return ganadoras[0] if len(ganadoras) == 1 else ""


def trae_mas_que_la_opcion(texto: str, opciones: list[dict]) -> bool:
    """«La rellena con huevos pericos», «la rellena y un jugo»: dice algo más que
    cuál quiere, y eso lo lee la IA."""
    tokens = palabras(texto)
    if len(tokens) == 1 and next(iter(tokens)).isdigit():
        return False
    conocidas = set()
    for opcion in opciones:
        conocidas |= _raices_opcion(opcion["nombre"]) | _raices_opcion(opcion.get("descripcion") or "")
    return bool(_raices_opcion(texto) - conocidas)


_QUIERE_SEGUIR = {"seguir", "seguimos", "sigamos", "sigo", "continuar", "continuemos", "continuo"}
_RELLENO_SEGUIR = {
    "quiero", "lo", "el", "pedido", "con", "por", "favor", "porfa", "gracias", "veci", "vecina",
    "vecino", "de", "una", "asi", "es", "eso", "ese", "voy", "a",
}


def quiere_seguir(texto: str) -> bool:
    """«Sí», «sí quiero seguir», «sigamos con el pedido»: solo dice que sigue.
    «Sí, con arepa» trae un dato y sigue su camino normal."""
    tokens = palabras(texto)
    claves = _CONFIRMA_SI | _QUIERE_SEGUIR
    return (
        _coincide(normalizar(texto), tokens, claves)
        and tokens <= claves | _RELLENO_SEGUIR
    )


def parece_pedido_claro(texto: str) -> bool:
    """Mensaje con cantidades y de cierta longitud («Me regalas el menú 2 así:
    1 almuerzo con sopa, 1 con fruta…»): casi seguro es un pedido. Si la IA no
    lo logra armar, no se le responde el menú: lo toma una persona."""
    return menciona_cantidad(texto) and len(_tokens_en_orden(texto)) >= PALABRAS_PEDIDO_CLARO


_SIN_VUELTAS = {
    "sin vueltas", "sin vuelta", "sin devuelta", "no necesito vueltas", "no necesito vuelta",
    "no necesito devuelta", "no necesito cambio", "no necesita vueltas", "no hay que dar vueltas",
    "pago exacto", "pago justo", "tengo exacto", "tengo justo", "tengo el exacto", "tengo lo justo",
    "lo exacto", "lo justo", "exacto", "justo",
}


# «Pago en efectivo sencillo», «tengo sencillo» (27 nov): lleva el valor justo.
# Solo «sencillo»: «sencilla» es de productos («Salchipapa sencilla»).
_CON_SENCILLO = re.compile(r"\bsencillo\b")
_SIN_SENCILLO = re.compile(r"\b(?:no\s+(?:tengo\s+|hay\s+|tenemos\s+)?|sin\s+)sencillo\b")


def no_necesita_vueltas(texto: str) -> bool:
    """«No necesito vueltas», «pago exacto», «en sencillo». «No tengo sencillo» es lo
    contrario."""
    limpio = normalizar(texto)
    if _SIN_SENCILLO.search(limpio):
        return False
    return _coincide(limpio, palabras(texto), _SIN_VUELTAS) or bool(_CON_SENCILLO.search(limpio))


def es_no_sin_cancelar(texto: str) -> bool:
    """Un «no» suelto, sin «cancelar» ni «ya no lo quiero»: puede responder a otra
    pregunta del mismo mensaje (las vueltas), no necesariamente al pedido."""
    return (
        detectar_confirmacion(texto) == "no"
        and not _coincide(normalizar(texto), palabras(texto), _CONFIRMA_CANCELA)
        and not pide_cancelar_pedido(texto)
    )


def detectar_confirmacion(texto: str) -> str:
    """"si" / "no" / "" (ni una cosa ni otra) — para el paso de confirmar un
    pedido. Determinístico: no hace falta gastar en IA para un sí/no."""
    limpio = normalizar(texto)
    if not limpio:
        return ""
    tokens = palabras(texto)
    if _coincide(limpio, tokens, _CONFIRMA_CANCELA):
        return "no"
    dice_no = _coincide(limpio, tokens, _CONFIRMA_NO)
    dice_si = _coincide(limpio, tokens, _CONFIRMA_SI)
    if dice_no and dice_si:
        return ""
    if dice_no:
        return "no" if tokens <= _SOLO_NEGATIVA else ""
    if dice_si:
        return "" if tokens & _OBJECION else "si"
    return ""


# --------------------------------------------------------------------------- #
#  Salsas y medio de pago — respuestas a preguntas directas del bot, sin IA
# --------------------------------------------------------------------------- #
_SIN_SALSAS = {
    "no", "ninguna", "ninguno", "nada", "sin salsa", "sin salsas", "sin nada",
    "asi", "sola", "solo", "solas", "solos", "natural", "seca",
}
_TODAS_SALSAS = {"todas", "de todo", "con todo", "todo", "todas las salsas"}
_CANCELAR = {"cancelar", "cancela", "cancelalo", "anula", "anular", "ya no"}

# Formas comunes de nombrar un medio de pago, por nombre normalizado del método.
_ALIAS_METODO = {
    # La llave Bre-B del restaurante es el mismo número de Nequi.
    "nequi": {"nequi", "llave", "bre b", "breb", "bre-b"},
    "efectivo": {"efectivo", "cash", "contraentrega", "billete", "contado"},
    "transferencia": {"transferencia", "transfiero", "transferir", "bancolombia", "transfer"},
}


def _menciona(nombre: str, limpio: str, tokens: set[str]) -> bool:
    n = normalizar(nombre)
    if not n:
        return False
    if " " in n:
        return n in limpio
    return n in tokens or f"{n}s" in tokens


def detectar_cancelacion(texto: str) -> bool:
    """True si el cliente pide cancelar el pedido que se está armando."""
    return _coincide(normalizar(texto), palabras(texto), _CANCELAR)


def detectar_salsas(texto: str, salsas: list[str]) -> list[str] | None:
    """Salsas de `salsas` que menciona el texto, en el orden del catálogo.

    `[]` si dijo que sin salsas; `None` si no se entendió (ni salsas ni «sin»).
    """
    limpio = normalizar(texto)
    if not limpio:
        return None
    tokens = palabras(texto)
    if _coincide(limpio, tokens, _TODAS_SALSAS):
        return list(salsas)
    encontradas = [
        s for s in salsas
        if _menciona(s, limpio, tokens) and f"sin {normalizar(s)}" not in limpio
    ]
    if encontradas:
        return encontradas
    if _coincide(limpio, tokens, _SIN_SALSAS):
        return []
    return None


_NUMEROS = {
    "un": 1, "una": 1, "uno": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5,
    "seis": 6, "siete": 7, "ocho": 8, "nueve": 9, "diez": 10,
}
_ENTRE_NUMERO_Y_SABOR = {"de", "del", "sabor", "sabores", "helado", "helados", "x"}


def _tokens_en_orden(texto: str) -> list[str]:
    limpio = normalizar(texto)
    for signo in "¿?¡!.,;:()\"'":
        limpio = limpio.replace(signo, " ")
    return limpio.split()


# «Lo de siempre», «el mismo de siempre», «mi pedido de siempre», «lo mismo q siempre».
_LO_DE_SIEMPRE = re.compile(
    r"\b(?:lo|el|la|los|las|mi|mis)(?: mism[oa]s?| pedidos?)? (?:de|d|que|q) siempre\b"
)
# Lo que puede acompañar a la frase sin cambiar el pedido. Cualquier otra
# palabra («sin sopa», «¿qué es…?», «no quiero…») la lee la IA.
_RELLENO_LO_DE_SIEMPRE = {
    "hola", "buenas", "buenos", "buen", "dia", "dias", "tarde", "tardes", "noche", "noches",
    "por", "favor", "porfa", "porfavor", "gracias", "vecino", "vecina", "si", "ok", "listo",
    "me", "te", "dame", "deme", "das", "da", "regala", "regalas", "regalame", "regaleme",
    "manda", "mandas", "mandame", "mandeme", "manden", "envia", "enviame", "envieme",
    "quiero", "quisiera", "pido", "para", "hoy",
}


def pide_lo_de_siempre(texto: str) -> bool:
    return bool(_LO_DE_SIEMPRE.search(" ".join(_tokens_en_orden(texto))))


def es_solo_lo_de_siempre(texto: str) -> bool:
    """True si el mensaje no pide nada más que «lo de siempre» (no hace falta la IA)."""
    limpio = " ".join(_tokens_en_orden(texto))
    if not _LO_DE_SIEMPRE.search(limpio):
        return False
    return set(_LO_DE_SIEMPRE.sub(" ", limpio).split()) <= _RELLENO_LO_DE_SIEMPRE


def detectar_sabores(texto: str, sabores: list[str]) -> list[tuple[str, int | None]]:
    """Sabores de `sabores` que menciona el texto, en el orden en que los dice,
    con la cantidad que pone antes («2 de fresa», «dos mora», «una de limón»).
    La cantidad es `None` si no la dice. Lista vacía si no menciona ninguno."""
    tokens = _tokens_en_orden(texto)
    encontrados = []
    for sabor in sabores:
        partes = normalizar(sabor).split()
        if not partes:
            continue
        for i in range(len(tokens) - len(partes) + 1):
            ventana = tokens[i:i + len(partes)]
            if ventana == partes or (len(partes) == 1 and ventana[0] == f"{partes[0]}s"):
                break
        else:
            continue
        j = i - 1
        while j >= 0 and tokens[j] in _ENTRE_NUMERO_Y_SABOR:
            j -= 1
        cantidad = None
        if j >= 0:
            previo = tokens[j]
            cantidad = int(previo) if previo.isdigit() else _NUMEROS.get(previo)
        encontrados.append((i, sabor, cantidad or None))
    return [(sabor, cantidad) for _, sabor, cantidad in sorted(encontrados, key=lambda e: e[0])]


def repartir_sabores(menciones: list[tuple[str, int | None]], cantidad: int) -> list[tuple[str, int]] | None:
    """Un sabor por unidad: reparte las `menciones` entre `cantidad` helados.

    - Un solo sabor sin número («de fresa») → todos de ese sabor.
    - Si no, cada sabor cuenta lo que diga su número (1 si no dice) y la suma
      debe dar exacto la cantidad. `None` si no cuadra o no dijo ninguno.
    """
    if not menciones or cantidad <= 0:
        return None
    if len(menciones) == 1 and menciones[0][1] is None:
        return [(menciones[0][0], cantidad)]
    reparto = [(sabor, n or 1) for sabor, n in menciones]
    return reparto if sum(n for _, n in reparto) == cantidad else None


# --------------------------------------------------------------------------- #
#  Billete con el que paga en efectivo — para llevarle las vueltas
# --------------------------------------------------------------------------- #
# Solo cuenta un monto que viene justo después de algo que dice "pago con
# esto": «pago con 50 mil», «con un billete de cincuenta», «efectivo, 100.000»,
# «llevo 20k», «devuelta de 50». Así un precio o una cantidad del pedido
# («2 almuerzos de 15 mil», «con 2 huevos») no se confunde con el billete.
_NUMEROS_BILLETE = {
    "dos": "2", "cinco": "5", "diez": "10", "veinte": "20", "cincuenta": "50", "cien": "100",
}
_BILLETES_MIL = {2, 5, 10, 20, 50, 100}  # «billete de 50» = $50.000
_CONTEXTO_PAGO = {
    "efectivo", "billete", "billetes", "vueltas", "vuelta", "devuelta", "devueltas",
    "cambio", "sencillo", "pago", "pagar", "pagamos", "pagaria", "pagare", "cancelo",
}
_RE_BILLETE = re.compile(
    r"(?P<pre>\b(?:con|(?:llevo|tengo|traigo)(?: de)?|efectivo|devuelven? de|devuelves de|"
    r"devueltas? (?:de|para)|vueltas? (?:de|para)|cambio (?:de|para))[,:]?\s+"
    r"(?:(?:un|uno|una)\s+(?:de\s+)?)?)?"  # «con un 50», «con uno de 50»
    r"(?P<billete>\bbilletes?\s+(?:de\s+)?)?"
    r"\$?\s?(?P<num>\d{1,3}(?:[.,]\d{3})+|\d+)"
    r"\s?(?P<mil>mil\b|k\b|lucas\b|barras\b)?"
)


def detectar_billete(texto: str) -> int | None:
    """Con cuánto dice que paga en efectivo, en pesos, o None si no lo dice."""
    limpio = normalizar(texto)
    if not limpio:
        return None
    for palabra, digitos in _NUMEROS_BILLETE.items():
        limpio = re.sub(rf"\b{palabra}\b", digitos, limpio)
    habla_de_pago = bool(palabras(texto) & _CONTEXTO_PAGO)

    # «2 billetes de 50»: varios del mismo.
    varios = re.search(r"\b(\d)\s+billetes\s+de\s+(\d+)\s?(mil\b|k\b)?", limpio)
    if varios:
        cantidad, n = int(varios[1]), int(varios[2])
        valor = cantidad * (n * 1000 if varios[3] or n in _BILLETES_MIL else n)
        if 1000 <= valor <= 1_000_000:
            return valor

    montos = []
    for m in _RE_BILLETE.finditer(limpio):
        if not (m["pre"] or m["billete"]):
            continue
        crudo = m["num"]
        n = int(re.sub(r"[.,]", "", crudo))
        if m["mil"]:
            valor = n * 1000                      # «50 mil», «20k»
        elif crudo != str(n) or n >= 1000:
            valor = n                             # «50.000», «50000»
        elif n in _BILLETES_MIL and (m["billete"] or habla_de_pago or " de " in (m["pre"] or "")):
            valor = n * 1000                      # «billete de 50», «pago con 50», «tengo de 20»
        else:
            continue
        if 1000 <= valor <= 1_000_000:
            montos.append(valor)
    return max(montos) if montos else None


# Lo único que puede acompañar a un monto suelto: «si, de 20 mil por favor».
_RELLENO_MONTO = {
    "si", "de", "el", "un", "una", "son", "es", "por", "favor", "porfa", "gracias",
    "veci", "vecina", "vecino", "ok", "listo", "dale",
}
_RE_MONTO_SUELTO = re.compile(r"\$?\s?(\d{1,3}(?:[.,]\d{3})+|\d+)\s?(mil|k|lucas|barras)?")
_BILLETES_SIN_MIL = {10, 20, 50, 100}  # «2» o «5» solos pueden ser otra cosa


def detectar_monto_suelto(texto: str) -> int | None:
    """Mensaje que no trae más que un monto: «20 mil», «20.000», «de 50». Solo
    significa el billete si se acaba de hablar de cómo paga: lo decide quien
    llama, según el paso de la conversación."""
    limpio = normalizar(texto).strip(" .!¡")
    for palabra, digitos in _NUMEROS_BILLETE.items():
        limpio = re.sub(rf"\b{palabra}\b", digitos, limpio)
    tokens = [t.strip(",;") for t in limpio.split()]
    m = _RE_MONTO_SUELTO.fullmatch(" ".join(t for t in tokens if t and t not in _RELLENO_MONTO))
    if not m:
        return None
    n = int(re.sub(r"[.,]", "", m[1]))
    if m[2]:
        valor = n * 1000
    elif m[1] != str(n) or n >= 1000:
        valor = n
    elif n in _BILLETES_SIN_MIL:
        valor = n * 1000
    else:
        return None
    # Ningún billete da 1424: ese número suelto es un apartamento.
    return valor if 1000 <= valor <= 1_000_000 and valor % 1000 == 0 else None


_SOLO_BILLETE = _RELLENO_MONTO | set(_NUMEROS_BILLETE) | _CONTEXTO_PAGO | {
    "voy", "a", "con", "en", "me", "te", "le", "mejor", "ya", "no", "tengo", "llevo", "traigo",
    "devuelven", "devuelves", "para", "mil", "lucas", "barras", "k", "uno",
}


def solo_habla_del_billete(texto: str) -> bool:
    """«Voy a pagar con un billete de 50»: no trae nada más. «Otro almuerzo, pago
    con 50 mil» sí: es un pedido nuevo y su billete no es del pedido anterior."""
    return all(any(c.isdigit() for c in p) or p in _SOLO_BILLETE for p in palabras(texto))


# «Le puedo enviar 17 mil y aquí le doy los mil»: paga una parte por un medio y otra
# por otro. Cada cláusula dice un medio; lo demás que traiga debe ser de esta lista,
# para que «3 almuerzos por nequi y 1 perro en efectivo» no parezca un pago.
_FRASES_EFECTIVO = (
    "efectivo", "cash", "billete", "le doy", "te doy", "les doy", "le entrego", "te entrego",
    "en mano", "al recibir", "al entregar",
)
_VERBOS_ENVIO = {
    "enviar", "envio", "envie", "transfiero", "transferir", "consigno", "consignar", "mando", "mandar",
}
_MEDIOS_DIGITALES_COMUNES = {"nequi", "daviplata", "transferencia"}
_DICE_LO_QUE_FALTA = {"resto", "demas", "otro", "otra", "falta", "faltante", "restante"}
_SOLO_PAGO_DIVIDIDO = _VERBOS_ENVIO | _DICE_LO_QUE_FALTA | _MEDIOS_DIGITALES_COMUNES | {
    "le", "te", "les", "lo", "la", "los", "las", "el", "un", "una", "de", "del", "en", "por", "con", "a",
    "aqui", "ahi", "puedo", "puede", "voy", "quiero", "prefiero", "pago", "pagar", "pagare", "doy", "dar",
    "dare", "entrego", "entregar", "mano", "recibir", "billete", "efectivo", "cash", "mil", "lucas", "barras",
    "k", "pesos", "parte", "mitad", "si", "ok", "listo", "veci", "vecina", "vecino", "bueno", "entonces",
    "yo", "mejor", "me", "que", "sea", "hago", "hacer", "seria", "como", "gracias", "porfa", "favor",
    "dos", "cinco", "diez", "veinte", "cincuenta", "cien", "uno",
}
_RE_MONTO_PARTE = re.compile(r"(\d{1,3}(?:[.,]\d{3})+|\d+)\s?(mil|k|lucas|barras)?\b")
MITAD = "mitad"


def _clausulas_de_pago(texto: str) -> list[str]:
    limpio = re.sub(r"[!?¿¡]", " ", normalizar(texto)).strip(" .")
    for palabra, digitos in _NUMEROS_BILLETE.items():
        limpio = re.sub(rf"\b{palabra}\b", digitos, limpio)
    # «parte nequi parte efectivo», «17 nequi el resto efectivo»: sin «y» de por medio.
    limpio = re.sub(r"\b(parte|mitad|el resto|lo demas|lo otro)\b", r", \1", limpio)
    return [c.strip() for c in re.split(r"\s+y\s+|\s+pero\s+|[,;+\n]+", limpio) if c.strip()]


def _monto_de_parte(clausula: str) -> int | str | None:
    """17000, `MITAD` o None si no da un valor («el resto», «parte en nequi»)."""
    if MITAD in clausula:
        return MITAD
    m = _RE_MONTO_PARTE.search(clausula)
    if m:
        n = int(re.sub(r"[.,]", "", m[1]))
        if m[2]:
            valor = n * 1000
        elif m[1] != str(n) or n >= 1000:
            valor = n
        else:  # «17 por nequi»: nadie paga 17 pesos
            valor = n * 1000 if n <= 200 else 0
        return valor if 1000 <= valor <= 1_000_000 else None
    return 1000 if "mil" in clausula.split() else None  # «le doy los mil»


def _medio_de_parte(clausula: str, tokens: set[str], metodos: list[tuple[int, str]],
                    monto) -> int | None:
    efectivo = next((i for i, n in metodos if "efectivo" in normalizar(n)), None)
    digitales = [(i, normalizar(n)) for i, n in metodos if i != efectivo]
    for i, nombre in digitales:
        if nombre in clausula:
            return i
    if any(frase in clausula for frase in _FRASES_EFECTIVO):
        return efectivo
    # «Le envío 17 mil» sin decir por dónde: Nequi, y el resumen se lo muestra.
    if monto is not None and tokens & _VERBOS_ENVIO and digitales:
        return next((i for i, nombre in digitales if "nequi" in nombre), digitales[0][0])
    return None


def podria_ser_pago_dividido(texto: str) -> bool:
    """Filtro sin consultar la base: ¿dos cláusulas hablan de un medio de pago?"""
    claves = _MEDIOS_DIGITALES_COMUNES | set(_FRASES_EFECTIVO) | _VERBOS_ENVIO
    con_medio = [c for c in _clausulas_de_pago(texto) if any(clave in c for clave in claves)]
    return len(con_medio) >= 2


def detectar_pago_dividido(texto: str, metodos: list[tuple[int, str]], *,
                           solo_pago: bool = False) -> list[tuple] | None:
    """`[(medio, valor), (medio, valor)]` si paga por dos medios; `valor` es un número,
    `MITAD` o None si no lo dijo. `None` si no es un pago dividido.
    `solo_pago`: el mensaje no puede traer nada más («otro perro, 17 nequi y 1 efectivo»
    es un pedido nuevo, y ese pago no es del pedido anterior)."""
    partes = []
    for clausula in _clausulas_de_pago(texto):
        tokens = {t for t in palabras(clausula) if not any(c.isdigit() for c in t)}
        monto = _monto_de_parte(clausula)
        medio = _medio_de_parte(clausula, tokens, metodos, monto)
        nombres_medios = {p for _, n in metodos for p in palabras(n)}
        ajenas = tokens - _SOLO_PAGO_DIVIDIDO - nombres_medios
        if medio is None:
            if solo_pago and ajenas:
                return None
            continue
        if ajenas:
            return None
        partes.append((medio, monto))
    if len(partes) != 2 or partes[0][0] == partes[1][0]:
        return None
    return partes


def repartir_pago(partes: list[tuple], total: int) -> list[tuple[int, int]] | None:
    """Reparte `total` entre las dos partes. Manda el primer valor que dijo y la otra
    parte es lo que falta. `None` si no alcanza para las dos o no dijo ningún valor."""
    (medio_a, valor_a), (medio_b, valor_b) = partes
    if MITAD in (valor_a, valor_b):
        mitad = total // 2
        return [(medio_a, total - mitad), (medio_b, mitad)] if mitad else None
    if valor_a is None and valor_b is None:
        return None
    if valor_a is not None:
        return [(medio_a, valor_a), (medio_b, total - valor_a)] if valor_a < total else None
    return [(medio_b, valor_b), (medio_a, total - valor_b)] if valor_b < total else None


def detectar_metodo_pago(texto: str, metodos: list[tuple[int, str]]) -> int | None:
    """Id del medio de pago elegido de `metodos` = `[(id, nombre), ...]`, en el
    orden en que se le mostraron al cliente. Acepta el número de la lista
    («2») o el nombre («nequi»). `None` si no se entendió."""
    limpio = normalizar(texto)
    if not limpio:
        return None
    tokens = palabras(texto)
    # «efectivo, billete de 2 mil»: ese 2 es el billete, no la opción 2.
    if detectar_billete(texto) is not None or detectar_monto_suelto(texto) is not None:
        tokens = {t for t in tokens if not t.isdigit()}
    numeros = [int(t) for t in tokens if t.isdigit()]
    if len(numeros) == 1 and 1 <= numeros[0] <= len(metodos):
        return metodos[numeros[0] - 1][0]
    for metodo_id, nombre in metodos:
        alias = _ALIAS_METODO.get(normalizar(nombre), set()) | {normalizar(nombre)}
        if any(_menciona(a, limpio, tokens) for a in alias):
            return metodo_id
    return None


# --------------------------------------------------------------------------- #
#  Opciones de un producto según su descripción — sin IA
# --------------------------------------------------------------------------- #
_SEPARADORES_DESCRIPCION = re.compile(r"[,;.\n]|\by\b|\be\b|\bmas\b|\+")
_SEPARADOR_OPCION = re.compile(r"\bo\b|/")
_ENTRE_PARENTESIS = re.compile(r"\(([^()]*)\)")
_SEPARADOR_DENTRO_PARENTESIS = re.compile(r"[,;/]|\bo\b|\by\b|\be\b")
_PALABRAS_VACIAS = {"de", "del", "con", "la", "el", "los", "las", "en", "al", "un", "una", "su"}


def opciones_de_descripcion(descripcion: str) -> list[list[str]]:
    """Grupos de opciones a escoger que trae la descripción de un producto.

    «Incluye caldo, huevos, chocolate o jugo de naranja, pan o arepa» →
    ``[["chocolate", "jugo de naranja"], ["pan", "arepa"]]``. Lo que va sin «o»
    (caldo, huevos) ya viene incluido y no se pregunta. Lo que va entre paréntesis
    es un solo grupo: «Huevo(rancheros, pericos, revueltos o batidos)» son cuatro
    formas de preparar el huevo; con solo partir por comas, «rancheros» se perdía."""
    limpio = normalizar(descripcion)
    limpio = re.sub(r"^\s*(incluye|trae|viene con)\s*:?\s*", "", limpio)
    grupos = []
    for dentro in _ENTRE_PARENTESIS.findall(limpio):
        alternativas = [a.strip(" :-") for a in _SEPARADOR_DENTRO_PARENTESIS.split(dentro)]
        alternativas = [a for a in alternativas if a]
        if len(alternativas) >= 2:
            grupos.append(alternativas)
    limpio = _ENTRE_PARENTESIS.sub(" ", limpio)
    for parte in _SEPARADORES_DESCRIPCION.split(limpio):
        alternativas = [a.strip(" :-") for a in _SEPARADOR_OPCION.split(parte)]
        alternativas = [a for a in alternativas if a]
        if len(alternativas) >= 2:
            grupos.append(alternativas)
    return grupos


def _menciona_alternativa(alternativa: str, limpio: str, tokens: set[str]) -> bool:
    if f" {alternativa} " in f" {limpio} ":
        return True
    claves = [p for p in alternativa.split() if p not in _PALABRAS_VACIAS]
    return any(c in tokens or f"{c}s" in tokens for c in claves)


# Palabras que dicen que un producto va APARTE de otro, no como parte de él.
_MARCAN_APARTE = {"aparte", "adicional", "adicionales", "extra", "extras"}
_ANTES_DE_APARTE = _MARCAN_APARTE | {"mas", "ademas", "tambien"}
# Para `pedido_aparte`: la palabra justo antes del producto. Lista propia: antes se
# llamaba igual que `_CANTIDADES` y la reemplazaba en todo el módulo (desde d7739fd,
# «seis empanadas» dejó de contar como cantidad en `menciona_cantidad`).
_CANTIDAD_PREVIA = {"un", "una", "uno", "unos", "unas", "dos", "tres", "cuatro", "cinco", "otro", "otra"}
_PORCIONES = {"porcion", "porciones"}
# Con estas el cliente está sumando al pedido, no dejando solo lo que nombra.
_SUMAN_AL_PEDIDO = {
    "agrega", "agregame", "agregar", "agregue", "agreguen", "adiciona", "adicioname",
    "suma", "sumale", "tambien", "ademas", "aparte", "otro", "otra",
}
_DICE_SOLO = {"solo", "solamente", "unicamente"}
_VIENE_INCLUIDO = re.compile(r"\b(incluid[oa]s?|viene con|ya trae|no (es|era|va|iba) aparte)\b")


def dice_aparte(texto: str) -> bool:
    """«Aparte», «adicional», «otro jugo», «también un jugo»: suma algo nuevo."""
    return bool(palabras(texto) & (_ANTES_DE_APARTE | {"otro", "otra", "otros", "otras"}))


def posicion_palabra(raiz: str, texto: str) -> int:
    """Dónde nombra el mensaje esa palabra (por sus 5 primeras letras); -1 si no."""
    return next((i for i, t in enumerate(_tokens_en_orden(texto)) if t[:5] == raiz), -1)


def pedido_aparte(raiz: str, texto: str) -> bool:
    """¿Pide ese producto como algo más? «y un caldo», «más 2 arepas», «caldo
    aparte», «una porción de caldo». «Con un caldo» o «caldo» a secas, enumerado
    después de otro plato, no: es con qué quiere ese plato."""
    tokens = _tokens_en_orden(texto)
    for i, token in enumerate(tokens):
        if token[:5] != raiz:
            continue
        previa = tokens[i - 1] if i >= 1 else ""
        anterior = tokens[i - 2] if i >= 2 else ""
        if previa in _ANTES_DE_APARTE:
            return True
        if (previa in _CANTIDAD_PREVIA or previa.isdigit()) and anterior != "con":
            return True
        if previa == "de" and anterior in _PORCIONES:
            return True
        for siguiente in tokens[i + 1:i + 5]:
            if siguiente in ("y", "con"):
                break
            if siguiente in _MARCAN_APARTE:
                return True
    return False


def raices_que_siguen(raices: set[str], texto: str) -> set[str]:
    """Lo que va justo después de esas palabras: en «huevos rancheros», «ranch»
    dice cómo quiere los huevos, no qué producto pide."""
    tokens = _tokens_en_orden(texto)
    return {siguiente[:5] for token, siguiente in zip(tokens, tokens[1:]) if token[:5] in raices}


# «Solo son 3 jugos de naranja» (29 nov): corrige cuántos de ESE producto, no
# deja solo los jugos. Antes el bot borró el resto del pedido.
_SOLO_SON_CANTIDAD = re.compile(
    r"\b(?:(?:solo|solamente|unicamente)\s+(?:son|eran|serian|era)|(?:son|eran)\s+(?:solo|solamente|unicamente))"
    r"\s+(?:\d+|uno|una|dos|tres|cuatro|cinco|seis|siete|ocho|nueve|diez)\b"
)


def pide_solo_esto(texto: str) -> bool:
    """«Solo el desayuno completo», «únicamente el jugo», «el menú y nada más»:
    deja en el pedido lo que nombra. «Agrégame solo un jugo» suma, no deja solo,
    y «solo son 3 jugos» corrige la cantidad."""
    tokens = palabras(texto)
    if tokens & _SUMAN_AL_PEDIDO:
        return False
    limpio = " ".join(_tokens_en_orden(texto))
    if _SOLO_SON_CANTIDAD.search(limpio):
        return False
    return bool(tokens & _DICE_SOLO) or "nada mas" in limpio or "nomas" in tokens


def dice_que_viene_incluido(texto: str) -> bool:
    """«El desayuno no viene con la changua incluida», «la changua no es aparte»."""
    return bool(_VIENE_INCLUIDO.search(" ".join(_tokens_en_orden(texto))))


def opciones_pendientes(grupos: list[list[str]], observaciones: str) -> list[list[str]]:
    """Los grupos de los que el cliente todavía no escogió nada en su nota."""
    limpio = " ".join(re.split(r"[^\w]+", normalizar(observaciones)))
    tokens = palabras(observaciones)
    return [
        g for g in grupos
        if not any(_menciona_alternativa(a, limpio, tokens) for a in g)
    ]


def opciones_elegidas(grupos: list[list[str]], texto: str) -> list[str]:
    """Lo que el cliente escogió de cada grupo, leído del mensaje sin IA.

    «Huevos rancheros / Caldo de papa con huevo / Pan» con los grupos del Desayuno
    completo → ``["rancheros", "caldo de papa con huevo", "pan"]``. Gana la opción
    más completa («caldo de papa con huevo» y no «caldo»). Más estricto que
    `opciones_pendientes`: la opción se dice entera, y las líneas que preguntan
    («¿Cómo es la arepa?») no escogen nada."""
    afirmaciones = [
        s for s in re.split(r"[\n.]+", texto or "")
        if s.strip() and "?" not in s and "¿" not in s
    ]
    frase = " ".join(" ".join(_tokens_en_orden(s)) for s in afirmaciones)
    tokens = set(frase.split())
    elegidas = []
    for grupo in grupos:
        dichas = []
        for alternativa in grupo:
            limpia = " ".join(_tokens_en_orden(alternativa))
            claves = [p for p in limpia.split() if p not in _PALABRAS_VACIAS]
            if not claves:
                continue
            if f" {limpia} " in f" {frase} " or all(c in tokens or f"{c}s" in tokens for c in claves):
                dichas.append(alternativa)
        if dichas:
            elegidas.append(max(dichas, key=len))
    return elegidas


# --------------------------------------------------------------------------- #
#  Cancelar un pedido ya confirmado — sin IA (el bot siempre pide confirmación)
# --------------------------------------------------------------------------- #
# Cualquier forma de «cancelar» / «anular» (cancelan, cancélenlo, anulan…)
# cuenta por su raíz; aparte, frases sin esas palabras.
_RAICES_CANCELAR = ("cancel", "anul")
_CANCELAR_PEDIDO = {
    "ya no lo quiero", "ya no quiero el pedido", "ya no quiero mi pedido",
    "no me lo manden", "no lo manden", "no lo envien", "no me lo envien", "no me lo traigan",
}
_MANTENER_PEDIDO = {
    "no", "nel", "noo", "mejor no", "no lo canceles", "no cancelar", "no cancele",
    "dejalo", "dejelo", "mantener", "mantenlo", "sigue", "siga", "que siga", "olvidalo",
}


# En Colombia «cancelar» también es PAGAR: «te cancelo de una vez?», «le cancelo
# con uno de 50», «cancelo por nequi». Caso real (30 nov): «El menú 1 por favor /
# Te cancelo de una vez?» se leyó como cancelar y el pedido se perdió.
_CANCELAR_ES_PAGAR = re.compile(
    r"\b(?:te|le|les|se\s+lo|se\s+la)\s+cancel\w*"
    r"|\bcancel(?:o|amos|aria|are)\s+(?:con|en|por|de\s+una|ya|ahora|apenas|cuando|contra|al\s+recibir"
    r"|el\s+total|lo\s+que|la\s+cuenta|el\s+saldo|el\s+valor|nequi|daviplata|efectivo|transferencia)\b"
    r"|\b(?:para|como|donde|a\s+que\s+numero)\s+(?:te\s+|le\s+|les\s+)?cancel(?:o|ar|arte|arle)\b"
)


def cancelar_es_pagar(texto: str) -> bool:
    """¿«Cancelar» quiere decir pagar? («te cancelo», «cancelo con 20 mil»)."""
    return bool(_CANCELAR_ES_PAGAR.search(" ".join(_tokens_en_orden(texto))))


def pide_cancelar_pedido(texto: str) -> bool:
    """True si el cliente pide cancelar su pedido («cancelen mi pedido», «ya
    no lo quiero»). Puede dar falsos positivos: por eso el bot confirma antes.
    «Te cancelo de una vez» es pagar, no cancelar."""
    tokens = palabras(texto)
    if cancelar_es_pagar(texto):
        return False
    if any(t.startswith(_RAICES_CANCELAR) for t in tokens):
        return True
    return _coincide(normalizar(texto), tokens, _CANCELAR_PEDIDO)


def respuesta_cancelacion(texto: str) -> str:
    """Respuesta a «¿seguro que quieres cancelar?»: "si" / "no" / "".

    Aquí «cancélalo» es un SÍ (en la confirmación de un pedido nuevo sería un
    no), y gana el «no» si lo dice («no, no lo canceles»)."""
    limpio = normalizar(texto)
    if not limpio:
        return ""
    tokens = palabras(texto)
    if _coincide(limpio, tokens, _MANTENER_PEDIDO):
        return "no"
    if pide_cancelar_pedido(texto) or _coincide(limpio, tokens, _CONFIRMA_SI):
        return "si"
    return ""
