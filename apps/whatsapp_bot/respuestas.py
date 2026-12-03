"""Constructores de los textos automáticos del bot (Fase 3).

Funciones puras: reciben datos ya resueltos y devuelven el string a enviar.
Tono cercano, en español, con *negrita* estilo WhatsApp.
"""
from __future__ import annotations

from datetime import date

from apps.pedidos.entrega import TEXTO_AVISA, espera_aviso

from .models import subtotal_item
from .texto import normalizar


def _pesos(valor) -> str:
    try:
        entero = int(round(float(valor)))
    except (TypeError, ValueError):
        return f"${valor}"
    return "$" + f"{entero:,}".replace(",", ".")


def _hora(t) -> str:
    hora12 = t.hour % 12 or 12
    sufijo = "am" if t.hour < 12 else "pm"
    if t.minute:
        return f"{hora12}:{t.minute:02d} {sufijo}"
    return f"{hora12} {sufijo}"


def _horario_franja(f) -> str:
    """«todos los días, 4 pm–8 pm (viernes, sábado, domingo hasta las 10 pm),
    no festivos»: el horario normal más la otra hora de cierre y los festivos."""
    texto = f"{f.dias_texto}, {_hora(f.hora_inicio)}–{_hora(f.hora_fin)}"
    alterna = getattr(f, "hora_fin_alterna", None)
    dias_alterna = getattr(f, "dias_alterna_texto", "")
    if alterna and dias_alterna:
        # El festivo cierra como el domingo (`Franja.hora_fin_dia`).
        festivos = ""
        if getattr(f, "cierra_festivos", False) is not True:
            if "6" in str(getattr(f, "dias_hora_fin_alterna", "") or ""):
                dias_alterna += " y festivos"
            else:
                festivos = ", menos festivos"
        texto += f" ({dias_alterna} hasta las {_hora(alterna)}{festivos})"
    if getattr(f, "cierra_festivos", False) is True:
        texto += ", no festivos"
    return texto


def _fin_hoy(f):
    """Hora de cierre de HOY (algunas franjas cierran a otra hora ciertos días)."""
    fin_dia = getattr(f, "hora_fin_dia", None)
    return fin_dia(date.today()) if callable(fin_dia) else f.hora_fin


def texto_saludo(nombre_negocio: str) -> str:
    return (
        f"¡Hola! 👋 Bienvenido a {nombre_negocio}.\n"
        "Escribe *menú* o cuéntame tu pedido y tu apartamento."
    )


def texto_aviso_privacidad(nombre_negocio: str, url_politica: str = "") -> str:
    """Aviso de privacidad (Ley 1581 de 2012) que recibe cada número la
    primera vez que escribe. Seguir escribiendo = autorizar el tratamiento."""
    donde = f": {url_politica}" if url_politica else "."
    return (
        f"🔒 *Aviso de privacidad*: {nombre_negocio} usa tus datos y mensajes solo para atender tus "
        "pedidos y pagos, con ayuda de un asistente con IA. Al seguir escribiendo "
        "lo autorizas; puedes consultarlos, corregirlos o pedir que los borremos. "
        f"Política{donde}"
    )


def _bloque_menu(titulo: str, texto: str, precio) -> str:
    lineas = [f"*{titulo}*"]
    if texto and texto.strip():
        lineas.append(texto.strip())
    lineas.append(f"*{_pesos(precio)}*")
    return "\n".join(lineas)


def texto_menu_del_dia(franja, menu_dia, *, bloques=None, especiales=None, aviso: str = "") -> str:
    """Arma el mensaje del menú del día a partir de la franja (textos fijos) y
    el `MenuDia` (lo del día). Estilo del mensaje que el restaurante envía al grupo.

    `bloques` = lista de `{titulo, texto, precio}` de los ítems que van hoy; si
    no se pasa, se toma de `menu_dia.bloques()`. `especiales`: igual, si no son
    todos los del día. `aviso`: lo que se acabó hoy (ver `services.texto_menu_vigente`).
    """
    items = bloques if bloques is not None else menu_dia.bloques()
    partes = []

    encabezado = (getattr(franja, "encabezado", "") or "").strip()
    hora_dom = getattr(menu_dia, "hora_domicilios_efectiva", None)
    if hora_dom:
        linea_dom = f"(Los domicilios salen a partir de las {_hora(hora_dom)})"
        encabezado = f"{encabezado}\n{linea_dom}".strip()
    if encabezado:
        partes.append(encabezado)

    for b in items:
        titulo, texto, precio = b["titulo"], (b.get("texto") or "").strip(), b.get("precio")
        if texto:
            partes.append(_bloque_menu(titulo, texto, precio))
        else:  # ítem de una línea (ej. «Sopa sola *$4.000*»)
            partes.append(f"{titulo} *{_pesos(precio)}*")

    if especiales is None:
        especiales = menu_dia.especiales_limpios
    if especiales:
        lineas = ["*Especiales*"]
        for e in especiales:
            lineas.append(f"{e['nombre'].strip()} *{_pesos(e.get('precio'))}*")
        nota_esp = (getattr(franja, "especiales_nota", "") or "").strip()
        if nota_esp:
            lineas.append(nota_esp)
        partes.append("\n".join(lineas))

    if aviso:
        partes.append(aviso)

    # Los adicionales (huevo, porción de arroz…) NO se listan: alargaban
    # mucho el menú. El bot igual los vende si los piden (están en el
    # catálogo de la IA, ver `services._catalogo_principal`).

    nota_dia = (menu_dia.nota_dia or "").strip()
    if nota_dia:
        partes.append(f"*NOTA:* {nota_dia}")

    pie = (getattr(franja, "nota_pie", "") or "").strip()
    if pie:
        partes.append(pie)

    return "\n\n".join(partes)


def texto_menu_en_preparacion() -> str:
    return (
        "Estamos terminando de definir el menú de hoy 🙌\n"
        "Escríbeme en un ratico y te cuento, o *menú* de nuevo más tarde."
    )


def texto_menu_agotado(nombre_franja: str = "El menú de hoy") -> str:
    return f"{nombre_franja} ya se agotó por hoy 😔 ¡Te esperamos mañana!"


def texto_imagen_no_disponible(nombre_franja: str) -> str:
    return (
        f"El menú de {nombre_franja.lower()} lo tengo en imagen pero no pude "
        "enviártelo ahora. Escribe *asesor* y te lo comparten enseguida. 🙏"
    )


def texto_horarios(franjas) -> str:
    if not franjas:
        return (
            "Todavía no tengo los horarios cargados. Escríbeme *asesor* y una "
            "persona te ayuda."
        )
    lineas = ["🕒 *Nuestros horarios:*"]
    for f in franjas:
        lineas.append(
            f"• {f.nombre}: {_horario_franja(f)}"
        )
    return "\n".join(lineas)


def texto_si_hay_franja(franja) -> str:
    """«¿Aún tiene almuerzo?» con la franja abierta: va antes del menú."""
    return f"¡Sí! ✅ Aún tenemos *{franja.nombre}* hasta las {_hora(_fin_hoy(franja))}. Este es el menú de hoy 👇"


def texto_hay_servicio(franja) -> str:
    """«¿Aún hay servicio?» dentro de una franja abierta."""
    return (
        f"¡Sí! ✅ Estamos atendiendo: *{franja.nombre}* hasta las {_hora(_fin_hoy(franja))}.\n"
        "Cuéntame tu pedido y el número del apartamento. 😋"
    )


def texto_acompanantes_sin_cambio(bebidas_agregadas: list[str], *, gaseosa_aparte: bool = False) -> str:
    """Pidió cambiar el jugo o la ensalada del almuerzo: son acompañantes.
    `gaseosa_aparte`: dijo «gaseosa» a secas; enseguida se le pregunta cuál."""
    texto = "🥗 El jugo y la ensalada son acompañantes del almuerzo y no tienen cambio 🙏"
    if bebidas_agregadas:
        texto += f"\nTe agregué {_lista_con_y(bebidas_agregadas)} aparte, una por almuerzo."
    elif gaseosa_aparte:
        texto += "\nLa gaseosa va aparte, una por almuerzo."
    return texto


def texto_cambio_no_permitido() -> str:
    """Pidió cambiar la sopa por algo que no se puede (papa a la francesa…)."""
    return (
        "🥣 La sopa solo se puede cambiar por *fruta* o por *huevo* 🙏 "
        "Si quieres alguno de los dos, dime y lo anoto."
    )


def texto_sin_servicio(franjas) -> str:
    base = "En este momento no tenemos servicio. 😴"
    if franjas:
        return base + "\n\n" + texto_horarios(franjas)
    return base + " Escríbeme *asesor* y una persona te contacta apenas pueda."


def texto_gracias() -> str:
    return "¡Con gusto! 🙌 Si necesitas algo más, aquí estoy."


def texto_con_gusto() -> str:
    """«Me avisas cuando salga»: el aviso de «va en camino» ya sale solo al despacharlo."""
    return "¡Con gusto! 🙌"


def texto_no_entendido() -> str:
    return (
        "Mmm, no estoy seguro de haberte entendido. 🤔\n"
        "Puedes escribirme *menú* para ver lo de hoy, *horarios*, o *asesor* "
        "para hablar con una persona."
    )


def texto_no_texto(*, con_audio: bool = True) -> str:
    """Video, sticker, ubicación… `con_audio`: si las notas de voz están encendidas
    (`WHATSAPP_AUDIO_ENABLED`); apagadas, no se ofrecen."""
    if not con_audio:
        return (
            "Recibí tu mensaje, pero por ahora no puedo escuchar audios ni ver videos. 🙏\n"
            "¿Me escribes tu pedido en texto? O escribe *asesor* para que te "
            "atienda una persona."
        )
    return (
        "Recibí tu mensaje, pero por aquí no puedo ver videos, ubicaciones ni stickers. 🙏\n"
        "¿Me escribes tu pedido o me mandas una nota de voz? O escribe *asesor* para "
        "que te atienda una persona."
    )


# --------------------------------------------------------------------------- #
#  Fase 4 — pedidos y pagos reportados (con IA)
# --------------------------------------------------------------------------- #
def texto_pedir_apartamento(*, reintento: bool = False) -> str:
    if reintento:
        return "Necesito el número del apartamento 🙏 (ej: Torre 2, apto 304)"
    return "¿Cuál es tu apartamento? (ej: Torre 2, apto 304)"


def texto_preguntar_conjunto(apartamento: str) -> str:
    """El número existe en otro conjunto. No se nombran otros clientes: son
    datos personales (Ley 1581)."""
    return (
        f"Tenemos el *{apartamento}* en más de un conjunto 🏢 ¿De cuál eres? "
        "Escríbeme el conjunto y el apartamento (ej: Roble 818).\n"
        f"Si tu apartamento no tiene conjunto, respóndeme otra vez *{apartamento}*."
    )


def texto_arepa_de_maiz() -> str:
    """«¿De qué es la arepa?» (regla del negocio, 18 nov)."""
    return "La arepa es de maíz peto 🌽"


def texto_pedir_opciones(items: list[dict], *, reintento: bool = False) -> str:
    """«Desayuno completo» sin decir con qué: las opciones que faltan por escoger."""
    bloques = []
    for it in items:
        opciones = [o.strip() for o in (it.get("falta_elegir") or "").split(";") if o.strip()]
        lista = "\n".join(f"• {o}" for o in opciones)
        bloques.append(f"Para tu *{it.get('nombre', '')}* escoge:\n{lista}")
    inicio = "No te entendí 🙏 " if reintento else ""
    return inicio + "\n\n".join(bloques) + "\n\n¿Con cuáles lo quieres? 🙂"


def texto_aclarar_menu_o_especial(item: dict, *, reintento: bool = False) -> str:
    """El plato que pidió está hoy en un menú y también de especial."""
    menu = item["aclarar_menu"]
    inicio = "No te entendí 🙏 " if reintento else ""
    return (
        f"{inicio}Hoy la *{item.get('nombre', '')}* la tenemos de dos formas:\n"
        f"1️⃣ En el *{menu['nombre']}* — {_pesos(menu['precio'])}\n"
        f"2️⃣ Como *especial* — {_pesos(item.get('precio_unitario'))}\n\n"
        "¿Cuál quieres?"
    )


def texto_pedido_para_mas_tarde(nombres: list[str], franja: str, apertura, *, hora_pedida=None) -> str:
    """Pide algo de una franja que abre más tarde hoy, sin hora o para antes de abrir."""
    lista = ", ".join(f"*{n}*" for n in nombres)
    hora = _hora(apertura)
    antes = f" A las {_hora(hora_pedida)} todavía no podemos entregarlo." if hora_pedida else ""
    return (
        f"🕒 {lista} es de *{franja}*, que empieza hoy a las *{hora}*.{antes}\n"
        f"Si quieres, te lo dejo pedido desde ya para las {hora} o más tarde: "
        f"escríbeme tu pedido con la hora (ej: «para las {hora}»). 🙂"
    )


def texto_arroz_por_ensalada() -> str:
    return "¡Sí! 🙌 Se puede cambiar el arroz por ensalada y vale lo mismo."


def texto_combos(combos: list[tuple]) -> str:
    """«¿Tienes combos?»: (nombre, descripción, precio) de cada combo."""
    lineas = ["🍔 Estos son nuestros combos:"]
    for nombre, descripcion, precio in combos:
        detalle = f" ({descripcion})" if descripcion else ""
        lineas.append(f"• *{nombre}*{detalle} — {_pesos(precio)}")
    lineas.append("\nCuéntame cuál quieres y el número del apartamento. 🙌")
    return "\n".join(lineas)


def texto_sin_combos() -> str:
    return "Por ahora no tenemos combos. 🙏 Escribe *menú* para ver lo que hay hoy."


def texto_comprobante_por_enviar() -> str:
    """«Ya lo envío»: queda atento a la foto."""
    return "¡Listo! 🙌 Quedo atento al comprobante."


def texto_comprobante_ya_enviado() -> str:
    """«Ya te lo había enviado»: se le cree; una persona lo busca y lo confirma."""
    return "¡Gracias! 🙏 Lo revisamos y en un momento confirmamos tu pago."


def texto_que_trae(nombre: str, detalle: str) -> str:
    """«¿La bandeja paisa trae sopa?»: lo que trae hoy ese plato."""
    return f"*{nombre}* trae hoy:\n{detalle.strip()}\n\nSi lo quieres, cuéntame y te lo anoto. 🙂"


def texto_aclarar_producto(item: dict, *, reintento: bool = False) -> str:
    """Lo que pidió coincide con varios productos que se venden ahora."""
    inicio = "No te entendí 🙏 " if reintento else ""
    if any(o.get("detalle") for o in item["aclarar_opciones"]):
        # Menús: lo que trae cada uno debajo de su nombre, y la pregunta al final.
        bloques = []
        for numero, opcion in enumerate(item["aclarar_opciones"], start=1):
            cabeza = f"{numero}. *{opcion['nombre']}* — {_pesos(opcion['precio'])}"
            detalle = (opcion.get("detalle") or opcion.get("descripcion") or "").strip()
            bloques.append(f"{cabeza}\n{detalle}" if detalle else cabeza)
        return f"{inicio}Hoy tenemos:\n\n" + "\n\n".join(bloques) + "\n\n¿Cuál quieres?"
    lineas = [f"{inicio}¿Cuál quieres?"]
    for numero, opcion in enumerate(item["aclarar_opciones"], start=1):
        detalle = f" ({opcion['descripcion']})" if opcion.get("descripcion") else ""
        lineas.append(f"{numero}. *{opcion['nombre']}*{detalle} — {_pesos(opcion['precio'])}")
    return "\n".join(lineas)


def _lista_con_y(nombres: list[str], union: str = "y") -> str:
    marcados = [f"*{n}*" for n in nombres]
    if len(marcados) < 2:
        return "".join(marcados)
    return f"{', '.join(marcados[:-1])} {union} {marcados[-1]}"


def texto_se_acabo_del_menu(platos: list[str]) -> str:
    """Aviso en el menú del día: se acabó la proteína o el principio de un menú."""
    platos = [p.strip() for p in platos if p.strip()]
    return f"⚠️ Ya se acabó: {_lista_con_y([p[0].lower() + p[1:] for p in platos], 'y')}." if platos else ""


def texto_menu_va_sin(menu: str, proteinas: list[str]) -> str:
    """Aviso en el menú del día: un plato con varias proteínas va sin la que se acabó."""
    sin = [p[:1].lower() + p[1:] for p in proteinas if p.strip()]
    return f"⚠️ Hoy el *{menu}* va sin {_lista_con_y(sin, 'ni')}." if sin else ""


def texto_no_hay_sopa(menus: list[str]) -> str:
    """Aviso en el menú del día cuando se acabó la sopa."""
    if not menus:
        return "⚠️ Hoy ya no hay sopa."
    if len(menus) == 1:
        return f"⚠️ Hoy ya no hay sopa en el *{menus[0]}*."
    return f"⚠️ Hoy ya no hay sopa en el {_lista_con_y(menus, 'ni en el')}."


def texto_solo_quedan(agotados: list[str], quedan: list[str]) -> str:
    """Pidió un menú que se acabó: cuál sí queda."""
    if not quedan:
        return "😔 Hoy ya se nos agotaron los menús."
    articulo = "el " if len(agotados) == 1 else "los "
    verbo = "Solo queda el" if len(quedan) == 1 else "Quedan los"
    return (
        f"😔 Hoy se nos agotó {articulo}{_lista_con_y(agotados)}. "
        f"{verbo} {_lista_con_y(quedan)}."
    )


def texto_agotados_hoy(nombres: list[str]) -> str:
    """Va después de la imagen del menú, que no se puede cambiar."""
    return f"⚠️ Hoy se nos agotó: {_lista_con_y(nombres)}."


def texto_agotados_del_pedido(nombres: list[str]) -> str:
    """Lo que tenía en su pedido se acabó mientras lo armaba."""
    return f"😔 Se nos agotó por hoy: {_lista_con_y(nombres)}. Ya lo quité de tu pedido."


def texto_cambiar_sopa(menus: list[str], *, con_bandeja: bool, reintento: bool = False) -> str:
    """Pidió un menú y ya no hay sopa. El resumen le muestra el precio antes de confirmar."""
    inicio = "No te entendí 🙏 " if reintento else ""
    opciones = "¿La cambiamos por *fruta* o *huevo* al mismo precio"
    opciones += ", o te lo dejo como *bandeja sin sopa*?" if con_bandeja else "?"
    return f"{inicio}🥣 Ya no hay sopa para tu {_lista_con_y(menus)}.\n{opciones}"


def texto_pedir_salsas(salsas: list[str], *, reintento: bool = False,
                       nombres: list[str] | None = None, faltan: bool = False) -> str:
    """`nombres`: los productos que aún no tienen salsas. Con varios, se le dice que
    puede pedir distintas para cada uno. `faltan`: ya dijo las de otro producto."""
    nombres = [n for n in nombres or [] if n]
    inicio = "No te entendí las salsas 🙏 " if reintento else ""
    lista = ", ".join(salsas)
    if faltan and nombres:
        return f"{inicio}¿Y qué salsas para {_lista_con_y(nombres)}? Tenemos: {lista}"
    texto = f"{inicio}¿Con qué salsas? Tenemos: {lista}"
    if len(nombres) >= 2:
        a, b = (n.split()[0].lower() for n in nombres[:2])
        texto += f"\nSi cada uno lleva distintas, dime así: *{a} rosada, {b} tomate*"
    return texto


def texto_ingrediente_agotado(nombre: str, tipo: str, ingrediente: str, queda: str) -> str:
    """Una opción del producto se acabó hoy. `tipo`: «solo_queda» (no dijo de qué),
    «se_cambio» (la pidió y se le dejó la que queda) o «escoge_otra» (se le pregunta)."""
    falta = ingrediente.lower()
    if tipo == "se_cambio":
        return (
            f"😔 Hoy no hay {falta}, pero aún me queda de *{queda}*: te dejé *{nombre}* de {queda}. "
            "Si no la quieres así, dime y la quito."
        )
    if tipo == "escoge_otra":
        return f"😔 Hoy no hay {falta} para *{nombre}*."
    return f"😔 Hoy no hay {falta}: de *{nombre}* solo me queda de *{queda}*."


def texto_minimo_empanadas(cuantas: int, minimo: int) -> str:
    """Pidió solo empanadas y no llega al mínimo."""
    return (
        f"🥟 Las empanadas solas son desde *{minimo}* (llevas {cuantas}). "
        "¿Cuántas quieres, o le agregas algo más?"
    )


def texto_pedir_metodo_pago(metodos: list[str], *, reintento: bool = False) -> str:
    opciones = "\n".join(f"{i}. {nombre}" for i, nombre in enumerate(metodos, start=1))
    inicio = "No te entendí 🙏 " if reintento else ""
    return f"{inicio}💳 ¿Cómo pagas?\n{opciones}"


def es_efectivo(metodo_pago: str) -> bool:
    return "efectivo" in normalizar(metodo_pago or "")


def _linea_vueltas(billete, total) -> str:
    """Lo que se le dice al cliente sobre las vueltas, según su billete."""
    if billete is None:
        return "💵 ¿Necesitas vueltas? Dime con qué billete pagas."
    if billete < total:
        return f"⚠️ Con {_pesos(billete)} no alcanza para el total. ¿Con cuánto vas a pagar?"
    if billete == total:
        return f"💵 Pagas con {_pesos(billete)}: justo el total, sin vueltas."
    return f"💵 Pagas con {_pesos(billete)} → te llevamos *{_pesos(billete - total)}* de vueltas."


def texto_billete_anotado(pedido, billete) -> str:
    """Dijo el billete después de confirmar: ya quedó en su pedido."""
    return f"📝 Tu pedido: {_linea_vueltas(billete, pedido.total)}"


def texto_sin_vueltas() -> str:
    """Respondió «no» al resumen en efectivo: se toma como que no necesita vueltas."""
    return "👌 Listo, sin vueltas. Si quieres *cancelar* el pedido, escríbeme *cancelar*."


def texto_efectivo_anotado() -> str:
    """Dijo después de confirmar que paga en efectivo, sin decir el billete."""
    return "👌 Listo, pagas en efectivo al recibir."


def texto_partes_pago(partes: list[tuple[str, int]]) -> str:
    """«$17.000 por Nequi y $1.000 por Efectivo»."""
    return " y ".join(f"{_pesos(valor)} por {nombre}" for nombre, valor in partes)


def texto_pedir_montos_pago() -> str:
    return (
        "💳 ¿Cuánto pagas por cada medio? Escríbeme, por ejemplo: "
        "*10 mil por Nequi y el resto en efectivo*."
    )


def texto_pago_dividido_anotado(partes: list[tuple[str, int]], *, datos_pago: bool = False) -> str:
    texto = f"👌 Listo, lo anoté: {texto_partes_pago(partes)}."
    return texto + "\n\n" + texto_datos_pago() if datos_pago else texto


def texto_resumen_pedido(borrador, *, metodo_pago: str = "", billete=None, entrega: str = "",
                         a_cuenta: bool = False, saldo_pendiente=0, destino: str = "",
                         pago_dividido=None, modifica: bool = False) -> str:
    """`modifica`: es el cambio a un pedido que ya estaba confirmado."""
    lineas = ["🧾 *Así quedaría tu pedido con el cambio:*" if modifica else "🧾 *Tu pedido:*"]
    for it in borrador.items:
        cantidad = it.get("cantidad", 0)
        obs = f" _({it['observaciones']})_" if (it.get("observaciones") or "").strip() else ""
        lineas.append(
            f"• {cantidad}x {it.get('nombre', '')}{obs} — {_pesos(subtotal_item(it))}"
        )
    lineas.append(f"\n*Total: {_pesos(borrador.total)}*")
    if pago_dividido:
        lineas.append(f"💳 Pago: {texto_partes_pago(pago_dividido)}")
    elif metodo_pago:
        lineas.append(f"💳 Pago: {metodo_pago}")
        if es_efectivo(metodo_pago):
            lineas.append(_linea_vueltas(billete, borrador.total))
    elif a_cuenta:
        lineas.append("📒 Se carga a tu cuenta.")
    if entrega == TEXTO_AVISA:
        lineas.append("⏸ Entrega: cuando nos avises")
    elif entrega:
        lineas.append(f"⏰ Entrega: {entrega}")
    if destino:
        lineas.append(f"🏠 Entregar en: *{destino}*")
    if saldo_pendiente > 0:
        lineas.append(
            f"\n⚠️ Tienes un saldo pendiente de *{_pesos(saldo_pendiente)}*. "
            "Si ya lo pagaste, mándanos el comprobante 🙏"
        )
    if modifica:
        lineas.append("\n¿Confirmas el cambio? Responde *sí* o *no*.")
    else:
        lineas.append("\n¿Confirmas? Responde *sí* o *no*.")
    return "\n".join(lineas)


def texto_pedido_modificado(pedido, *, diferencia=0, datos_pago: bool = False) -> str:
    """El cliente confirmó el cambio a su pedido. `diferencia`: cuánto subió (o bajó)
    el total; si paga por transferencia y subió, se le dice cuánto falta."""
    texto = f"✅ ¡Listo! Cambié tu pedido. Nuevo total: *{_pesos(pedido.total)}*.\nYa le avisé a cocina. 🙌"
    if diferencia > 0 and datos_pago:
        texto += (
            f"\n\nSi ya habías pagado, solo transfiere la diferencia: *{_pesos(diferencia)}*.\n\n"
            + texto_datos_pago()
        )
    elif diferencia > 0:
        texto += f"\nSon *{_pesos(diferencia)}* más."
    elif diferencia < 0:
        texto += f"\nSon *{_pesos(-diferencia)}* menos."
    return texto


def texto_medio_pago_cambiado(pedido, metodo: str, *, billete=None, sin_vueltas: bool = False,
                              datos_pago: bool = False) -> str:
    """Solo cambió cómo paga un pedido ya confirmado (27 nov): se cambia sin pedirle
    «sí». En efectivo se le dicen las vueltas o, si no las dijo, se le pregunta sin
    detener nada; con Nequi y compañía, a dónde pagar."""
    texto = f"✅ Listo, cambié tu pago a *{metodo}*. Total: *{_pesos(pedido.total)}*."
    if es_efectivo(metodo):
        if billete and billete > pedido.total:
            texto += f"\n💵 Te llevamos las vueltas de *{_pesos(billete - pedido.total)}*."
        elif sin_vueltas:
            texto += "\n💵 Pagas justo, sin vueltas. 👍"
        elif not billete:
            texto += "\n💵 Si necesitas vueltas, dime con qué billete pagas."
    elif datos_pago:
        texto += "\n\n" + texto_datos_pago()
    return texto


def texto_modificacion_descartada() -> str:
    return "👍 Listo, tu pedido sigue como estaba."


def texto_modificacion_expirada() -> str:
    return "Como no confirmaste el cambio, tu pedido sigue como estaba. Si aún lo quieres cambiar, escríbeme. 🙌"


def texto_modificacion_no_posible(motivo: str) -> str:
    return f"No pude cambiar tu pedido: {motivo} En un momento te ayuda una persona. 🙏"


def texto_confirmar_o_cancelar() -> str:
    return "¿Confirmas tu pedido? Responde *sí* o *no*. 🙏"


def texto_confirmar_o_corregir() -> str:
    """Respuesta a «sí, pero falta…» en la confirmación: no se cancela nada."""
    return (
        "Si te falta algo, escríbeme qué quieres agregar o cambiar "
        "(por ejemplo: «agrega un jugo de naranja»). 📝\n"
        + texto_confirmar_o_cancelar()
        + "\nO escribe *asesor* y una persona te ayuda."
    )


def texto_destino_actualizado(pedido, destino: str) -> str:
    """Cambió a dónde se lleva el pedido. Vacío: vuelve a su propio apartamento."""
    if destino:
        return (
            f"🏠 ¡Listo! Tu pedido se entrega en *{destino}*. "
            "Tus datos no cambian: el próximo pedido va a tu apartamento de siempre. 🙌"
        )
    return "🏠 ¡Listo! Tu pedido se entrega en tu apartamento. 🙌"


def texto_pedido_confirmado(pedido, *, vueltas=None, datos_pago=False, destino: str = "",
                            pago_dividido=None, pago_recibido=False) -> str:
    """`datos_pago`: el cliente eligió Nequi/Daviplata/transferencia; se le
    dice a dónde pagar sin que tenga que preguntarlo. `pago_recibido`: ya pagó
    antes de confirmar, así que no se le vuelve a pedir."""
    texto = f"✅ ¡Listo! Pedido confirmado por *{_pesos(pedido.total)}*.\n"
    if destino:
        texto += f"🏠 Se entrega en *{destino}*.\n"
    if pago_dividido:
        texto += f"💳 Pago: {texto_partes_pago(pago_dividido)}.\n"
    if vueltas:
        texto += f"💵 Te llevamos {_pesos(vueltas)} de vueltas.\n"
    if espera_aviso(getattr(pedido, "observaciones", "")):
        texto += "⏸ Lo enviamos cuando nos avises. 🙌"
    else:
        texto += "Te avisamos cuando vaya en camino. 🙌"
    if pago_recibido:
        texto += "\n🧾 Ya tengo tu pago; en un momento lo confirmamos."
    elif datos_pago:
        texto += "\n\n" + texto_datos_pago()
    return texto


def texto_pedido_pagado_confirmado(resumen: str, pedido) -> str:
    """Pidió y pagó el total de una vez: el pedido queda hecho sin su «sí». Se le
    muestra para que corrija si algo quedó mal."""
    lineas = [l for l in resumen.splitlines() if not l.startswith("¿Confirmas")]
    if lineas and lineas[0].startswith("🧾"):
        lineas[0] = "✅ ¡Listo! Recibí tu pedido y tu pago. Ya quedó confirmado:"
    cuerpo = "\n".join(lineas).rstrip()
    final = ("⏸ Lo enviamos cuando nos avises. 🙌" if espera_aviso(getattr(pedido, "observaciones", ""))
             else "Te avisamos cuando vaya en camino. 🙌")
    return (
        f"{cuerpo}\n\n🧾 En un momento verificamos tu pago.\n"
        f"Si algo no está bien, escríbeme y lo corregimos. {final}"
    )


def texto_pago_sin_confirmar() -> str:
    """Mandó el comprobante, pero el pedido sigue esperando su «sí»."""
    return "🙌 Ya tengo tu pago, pero falta que confirmes el pedido. Responde *sí* o *no*."


def texto_pago_con_pedido_a_medias() -> str:
    """Pagó, pero al pedido todavía le falta un dato: va antes de la pregunta."""
    return "🙌 Recibí tu pago. Para dejar listo tu pedido me falta esto:"


def texto_pedido_ya_registrado(pedido, *, metodo="", datos_pago=False) -> str:
    """Respondió lo que se le preguntó, pero una persona ya tomó su pedido."""
    texto = (
        f"✅ Tu pedido ya quedó registrado por *{_pesos(pedido.total)}*, "
        "no tienes que pedirlo otra vez. 🙌"
    )
    if metodo:
        texto += f"\n💳 Pago: {metodo}"
    if datos_pago:
        texto += "\n\n" + texto_datos_pago()
    return texto + "\n\nSi necesitas cambiar algo, escribe *asesor*."


def texto_correccion_anotada(pedido) -> str:
    return (
        "📝 ¡Listo! Le pasé a cocina el cambio para tu pedido. "
        "Si eso cambia el valor, te avisamos. 🙌"
    )


def texto_espera_aviso() -> str:
    return "👍 ¡Listo! Lo enviamos cuando nos avises. Solo escríbeme *ya lo pueden mandar*. 🙌"


def texto_ya_aviso() -> str:
    return "👍 ¡Listo! Ya le avisé al equipo para enviarte tu pedido. 🙌"


def texto_entrega_actualizada(pedido, entrega: str) -> str:
    if entrega == TEXTO_AVISA:
        return texto_espera_aviso()
    return f"👍 Listo, anoté tu pedido para entregar: *{entrega.lower()}*. ¡Gracias!"


def texto_pedido_en_camino(pedido) -> str:
    return "🛵 ¡Tu pedido ya va en camino! En unos minutos llega. ¡Buen provecho! 😋"


# Tiempo habitual entre que se confirma un pedido y llega (preparación + envío).
MINUTOS_ESTIMADOS = 25


def texto_tiempo_estimado() -> str:
    """«¿Cuánto se demoran?» de alguien que aún no ha pedido."""
    return (
        f"⏱️ Normalmente nos demoramos alrededor de *{MINUTOS_ESTIMADOS} minutos* "
        "entre la preparación y el envío. ¡Cuéntame qué se te antoja! 😋"
    )


def _texto_tiempo_restante(pedido, ahora) -> str:
    """Cuánto le falta a un pedido en preparación, contando desde que se hizo:
    no se repite «25 minutos» a quien ya lleva 20 esperando."""
    fecha = getattr(pedido, "fecha", None)
    if fecha is None or ahora is None:
        return f"Normalmente tarda alrededor de {MINUTOS_ESTIMADOS} minutos. 🙏"
    restantes = MINUTOS_ESTIMADOS - int((ahora - fecha).total_seconds() // 60)
    if restantes > 5:
        return f"Te estará llegando en unos *{restantes} minutos* aprox. 🙏"
    if restantes >= -10:
        return "Ya casi sale, en pocos minutos te llega. 🙏"
    return (
        "Se está demorando un poco más de lo normal, disculpa la espera. 🙏 "
        "Si quieres, escribe *asesor* y lo revisamos."
    )


def texto_estado_pedido(pedido, ahora=None) -> str:
    """Respuesta a «¿se demora?» según el estado real del último pedido."""
    estado = getattr(pedido, "estado", "")
    if estado in ("recibido", "en_preparacion"):
        return (
            "👨‍🍳 Tu pedido está en preparación. "
            + _texto_tiempo_restante(pedido, ahora)
        )
    if estado == "listo":
        return "🛵 Tu pedido ya va en camino. ¡Ya casi llega!"
    if estado == "entregado":
        return (
            "Tu pedido figura como entregado. ✅ "
            "Si no te ha llegado, escribe *asesor* y lo revisamos."
        )
    return texto_sin_pedido_activo()


def texto_cuenta_no_disponible() -> str:
    """Quien pregunta por su saldo desde un número que no es el registrado
    del cliente (o sin cliente): no se le muestra la deuda de nadie."""
    return (
        "Por seguridad, el detalle de la cuenta solo lo envío al número "
        "registrado del cliente. 🔒 Escribe *asesor* y una persona te ayuda."
    )


def texto_sin_pedido_activo() -> str:
    return (
        "No veo un pedido tuyo pendiente hoy. 🤔 "
        "Si ya pediste, escribe *asesor* y una persona lo revisa."
    )


def texto_confirmar_cancelacion(pedido) -> str:
    """«¿Seguro?» antes de cancelar un pedido ya confirmado."""
    aviso = ""
    if getattr(pedido, "estado", "") in ("en_preparacion", "listo"):
        aviso = "\n⚠️ Ya lo estamos preparando."
    return (
        f"¿Seguro que quieres cancelar tu pedido por *{_pesos(pedido.total)}*?{aviso}\n"
        "Responde *sí* para cancelarlo o *no* para mantenerlo."
    )


def texto_pedido_confirmado_cancelado(pedido) -> str:
    return (
        "❌ Listo, tu pedido quedó cancelado.\n"
        "Si quieres pedir algo más, escríbeme *menú*. 🙌"
    )


def texto_cancelacion_desistida(pedido) -> str:
    return "👍 Perfecto, tu pedido sigue en curso."


def texto_sin_pedido_para_cancelar() -> str:
    return (
        "No encuentro un pedido tuyo de hoy para cancelar. 🤔\n"
        "Si crees que es un error, escribe *asesor* y una persona te ayuda."
    )


def texto_pedido_ya_entregado(pedido) -> str:
    return (
        "Tu pedido ya fue entregado, así que no puedo cancelarlo por aquí. 🙏\n"
        "Te paso con una persona para ayudarte."
    )


def texto_pedido_cancelado() -> str:
    return (
        "Sin problema, cancelé ese pedido. 👍\n"
        "Escríbeme *menú* si quieres ver las opciones de nuevo."
    )


def texto_si_hay(productos: list) -> str:
    """Preguntó si hay algo y sí hay: el siguiente paso del pedido va después.
    `productos`: (nombre, precio) de lo que preguntó; el precio va al lado para
    que sepa cuánto vale sin esperar el resumen. Acepta solo el nombre."""
    if not productos:
        return "¡Sí, tenemos! 🙌"
    partes = []
    for producto in productos:
        nombre, precio = producto if isinstance(producto, tuple) else (producto, None)
        partes.append(f"*{nombre}* a {_pesos(precio)}" if precio else f"*{nombre}*")
    lista = partes[0] if len(partes) == 1 else f"{', '.join(partes[:-1])} y {partes[-1]}"
    return f"¡Sí, tenemos {lista}! 🙌 Te voy tomando el pedido."


def texto_items_no_encontrados(nombres: list[str]) -> str:
    lista = ", ".join(f"«{n}»" for n in nombres)
    return f"No tengo {lista} en el menú de ahora mismo. Escríbeme *menú* para ver las opciones."


def texto_intro_lo_de_siempre() -> str:
    return "👌 Te armé tu pedido de siempre. Si hoy quieres cambiar algo, escríbemelo antes de confirmar."


def texto_sin_pedido_de_siempre() -> str:
    return "Todavía no tengo un pedido tuyo para repetir. 🤔 Mira lo que hay y dime qué te provoca:"


def texto_pedir_sabores(*, nombre: str, cantidad: int, sabores: list[str],
                        agotados: list[str] | None = None, reintento: bool = False) -> str:
    if agotados:
        inicio = f"😔 Hoy se nos agotó: {', '.join(agotados)}.\n"
    elif reintento:
        inicio = "No te entendí los sabores 🙏\n"
    else:
        inicio = ""
    lista = ", ".join(sabores)
    if cantidad == 1:
        return f"{inicio}¿De qué sabor el *{nombre}*? Hoy tenemos: {lista}"
    return (
        f"{inicio}¿De qué sabores los *{cantidad} {nombre}*? Es uno por cada uno. "
        f"Hoy tenemos: {lista}\n"
        f"Ej: «todos de {sabores[0]}» o «1 {sabores[0]} y 1 {sabores[-1]}»."
    )


def texto_sin_sabores(nombre: str) -> str:
    return f"😔 Se nos acabaron los sabores de *{nombre}* por hoy, así que lo quité del pedido."


def inicio_tambien_tenemos(franja) -> str:
    """Cómo empieza ese aviso: sirve para no repetirlo el mismo día."""
    return f"🍦 También tenemos *{franja.nombre}*"


def _con_precios(productos) -> str:
    """«Coco, Mora y Oreo a $1.500 c/u» o, con precios distintos, «Coco $1.500, …»."""
    productos = [(n, p) for n, p in productos or [] if n]
    if not productos:
        return ""
    precios = {_pesos(p) for _, p in productos if p is not None}
    if len(precios) == 1:
        nombres = [n for n, _ in productos]
        lista = nombres[0] if len(nombres) == 1 else f"{', '.join(nombres[:-1])} y {nombres[-1]}"
        return f"{lista} a {precios.pop()}" + (" c/u" if len(nombres) > 1 else "")
    return ", ".join(f"{n} {_pesos(p)}" if p is not None else n for n, p in productos)


def texto_tambien_tenemos(franja, sabores: list[str], productos=None) -> str:
    """`productos`: (nombre, precio) de lo que se vende hoy (28-30 nov: sin precio)."""
    texto = f"{inicio_tambien_tenemos(franja)} hasta las {_hora(_fin_hoy(franja))}"
    lista = _con_precios(productos)
    texto += f": {lista}." if lista else "."
    if sabores:
        texto += f" Sabores de hoy: {', '.join(sabores)}."
    return texto


def texto_sabores_de_hoy(sabores: list[str]) -> str:
    """Va después de la imagen, que no dice qué sabores hay hoy."""
    return f"Sabores de hoy: {', '.join(sabores)}\n\nCuéntame qué quieres y el número del apartamento. 🙌"


def texto_complementaria(franja, *, productos: list[str], sabores: list[str]) -> str:
    if not productos:
        return f"Ahora mismo no tenemos *{franja.nombre}* disponible. 😔"
    lineas = [f"🍦 Ahora tenemos *{franja.nombre}* (hasta las {_hora(_fin_hoy(franja))}):"]
    # (nombre, precio) o, por compatibilidad, solo el nombre.
    for p in productos:
        nombre, precio = p if isinstance(p, tuple) else (p, None)
        lineas.append(f"• {nombre} — {_pesos(precio)}" if precio is not None else f"• {nombre}")
    if sabores:
        lineas.append(f"Sabores de hoy: {', '.join(sabores)}")
    lineas.append("\nCuéntame qué quieres y el número del apartamento. 🙌")
    return "\n".join(lineas)


_DIAS_SEMANA =["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


def _cuando_vuelve(momento, proxima) -> str:
    if proxima is None:
        return "Por ahora no tenemos fecha para volver a ofrecerlo. 🙏"
    if proxima.date() == momento.date():
        return f"Hoy sí hay: te esperamos desde las *{_hora(proxima.time())}*. 🙌"
    if (proxima.date() - momento.date()).days == 1:
        dia = "mañana"
    else:
        dia = f"el {_DIAS_SEMANA[proxima.weekday()]}"
    return f"Hoy ya no hay; vuelve {dia} desde las *{_hora(proxima.time())}*."


def texto_franja_cerrada(franja, *, momento, proxima) -> str:
    """Preguntan por una franja complementaria (helados) que ahora no está abierta."""
    horario = _horario_franja(franja)
    return f"🍦 *{franja.nombre}*: los vendemos {horario}.\n" + _cuando_vuelve(momento, proxima)


def texto_franja_imagen_cerrada(franja, *, momento, proxima, cerro_a=None) -> str:
    """Preguntan por desayunos o comidas rápidas cuando no están abiertos: sin el
    menú, para no invitar a pedir lo que ahora no se puede atender. `cerro_a`: hoy
    sí atendió y cerró a esa hora."""
    if cerro_a is not None:
        inicio = f"🕒 *{franja.nombre}*: por hoy ya cerramos (atendimos hasta las {_hora(cerro_a)})"
        if proxima is None:
            return f"{inicio}. 🙏"
        dias = (proxima.date() - momento.date()).days
        dia = "mañana" if dias == 1 else f"el {_DIAS_SEMANA[proxima.weekday()]}"
        return f"{inicio}. Volvemos {dia} desde las *{_hora(proxima.time())}*. 🙌"
    inicio = f"🕒 *{franja.nombre}*: hoy no hay servicio"
    if proxima is None:
        return f"{inicio}. Por ahora no tenemos fecha para volver a ofrecerlo. 🙏"
    hora = _hora(proxima.time())
    if proxima.date() == momento.date():
        return f"{inicio} todavía. Te esperamos desde las *{hora}*. 🙌"
    if (proxima.date() - momento.date()).days == 1:
        dia = "mañana"
    else:
        dia = f"el {_DIAS_SEMANA[proxima.weekday()]}"
    return f"{inicio}. Volvemos {dia} desde las *{hora}*."


def texto_fuera_de_horario(avisos: list[dict], momento) -> str:
    """`avisos` = [{"nombres": [str], "franja": Franja, "agotado": bool,
    "proxima": datetime | None}] — un aviso por franja."""
    bloques = []
    for aviso in avisos:
        nombres = ", ".join(f"*{n}*" for n in aviso["nombres"])
        if aviso["agotado"]:
            bloques.append(f"😔 {nombres}: se nos agotó por hoy.")
            continue
        franja = aviso["franja"]
        horario = _horario_franja(franja)
        bloques.append(
            f"🕒 {nombres} lo vendemos en *{franja.nombre}* ({horario}).\n"
            + _cuando_vuelve(momento, aviso["proxima"])
        )
    return "\n\n".join(bloques)


# Número del restaurante para Nequi, Daviplata y la llave Bre-B (es el mismo
# para los tres). Si cambia, se cambia aquí.
NUMERO_PAGOS = "3009876543"


def texto_datos_pago() -> str:
    return (
        f"💳 Nequi, Daviplata o llave Bre-B (es el mismo número): *{NUMERO_PAGOS}*\n"
        "Mándanos el comprobante por aquí 📸"
    )


def texto_respuesta_recordatorio() -> str:
    """Respuesta a un recordatorio de saldo que el bot no sabe contestar
    («el viernes le pago»): la toma una persona, no se le manda el menú."""
    return "¡Gracias por responder! 🙏 Ya le aviso al equipo y en seguida te escriben."


def texto_pago_reportado_recibido() -> str:
    return "¡Gracias! 🙏 En un momento confirmamos tu pago."


def _linea_saldo(saldo) -> str:
    if not saldo or saldo <= 0:
        return "🎉 Tu cuenta quedó al día."
    return f"📒 Tu saldo pendiente ahora es *{_pesos(saldo)}*."


def texto_pago_confirmado(*, valor, pedido_id=None, sobrante=None, saldo=None) -> str:
    """Cuando el personal verifica en «Pagos reportados» el pago que el cliente
    reportó. `saldo`: lo que le queda en la cuenta, si parte fue abono."""
    destino = " de tu pedido" if pedido_id else " a tu cuenta"
    texto = f"✅ Pago confirmado: *{_pesos(valor)}*{destino}. ¡Gracias! 🙌"
    if sobrante:
        texto += f"\nNos sobraron {_pesos(sobrante)}; ya te escribimos para resolverlo."
    if saldo is not None:
        texto += "\n" + _linea_saldo(saldo)
    return texto


def texto_abono_registrado(*, valor, saldo) -> str:
    """Abono a la cuenta registrado por el personal (Pagos → Abonar a cuenta)."""
    return f"✅ Recibimos tu abono de *{_pesos(valor)}*. ¡Gracias! 🙌\n" + _linea_saldo(saldo)


def texto_audio_no_entendido() -> str:
    return (
        "No te entendí bien el audio. 🙏 ¿Me lo escribes, porfa?\n"
        "O escribe *asesor* para que te atienda una persona."
    )


def texto_audio_muy_largo() -> str:
    return (
        "Ese audio es muy largo para mí. 🙏 ¿Me escribes tu pedido en texto?\n"
        "O escribe *asesor* para que te atienda una persona."
    )


def texto_comprobante_imagen_recibido(pedido, *, adjunto: str = "imagen") -> str:
    """`adjunto`: «imagen» o «archivo» (algunos mandan el comprobante como archivo)."""
    return f"Recibí tu {adjunto} 🙏 Si es el comprobante, en un momento lo confirmamos."


# Con esta frase se reconocen en la cola los recordatorios ya enviados.
MARCA_RECORDATORIO_COMPROBANTE = "captura del comprobante"


def texto_recordatorio_comprobante(pedido, metodo: str) -> str:
    return (
        "Hola 👋 Para terminar de confirmar el pago de tu pedido "
        f"por {metodo}, ¿me regalas una foto o captura del comprobante? 🙏\n"
        "Si ya lo enviaste, ignora este mensaje."
    )


def texto_imagen_recibida(*, adjunto: str = "imagen") -> str:
    pronombre = "lo" if adjunto == "archivo" else "la"
    return (
        f"Recibí tu {adjunto}. 🙏 Una persona {pronombre} va a revisar en un momento.\n"
        "Si quieres hacer un pedido, escríbelo o mándame una nota de voz y te atiendo de una."
    )


# --------------------------------------------------------------------------- #
#  Fase 5 — límite de mensajes, pedidos abandonados
# --------------------------------------------------------------------------- #
def texto_limite_mensajes() -> str:
    return (
        "Vas muy rápido 🙂 Dame un momento y sigo leyendo tus mensajes en un ratico. "
        "Si es urgente, escribe *asesor*."
    )


# Con este inicio se reconoce en la cola de envíos que ya se le recordó el pedido.
ENCABEZADO_SEGUIR_PEDIDO = "🙂 ¿Seguimos con tu pedido?"


def texto_seguir_pedido(items: list[dict], *, con_detalle: bool = True,
                        pago_recibido: bool = False) -> str:
    """Va antes de la pregunta que le falta responder. `con_detalle`: sin la lista
    cuando lo que sigue es el resumen, que ya la trae."""
    lineas = [ENCABEZADO_SEGUIR_PEDIDO]
    if pago_recibido:
        lineas.append("Ya recibí tu pago 🙌 pero el pedido no queda hecho hasta que me lo confirmes.")
    if con_detalle:
        lineas.append("Esto es lo que llevas:")
        for item in items:
            nota = f" ({item['observaciones']})" if item.get("observaciones") else ""
            lineas.append(f"• {item.get('cantidad', 1)} × {item.get('nombre', '')}{nota}")
    lineas.append("Si ya no lo quieres, escribe *cancelar*.")
    return "\n".join(lineas) + "\n\n"


def texto_pedido_expirado() -> str:
    return (
        "Como no supe más de ti, dejé pendiente ese pedido. 🙂\n"
        "Escríbeme *menú* o cuéntame qué quieres pedir cuando estés listo."
    )
