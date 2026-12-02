"""Extracto simplificado de apps/whatsapp_bot/ia.py y services.py.

Principio: la IA INTERPRETA, la base de datos DECIDE.

1. Al modelo se le pasa el catálogo vigente (solo lo que se vende a esta hora).
2. El modelo responde con JSON validado por un esquema estricto: intención,
   productos por su nombre exacto en el catálogo, cantidades y notas. Sin precios.
3. El código cruza cada nombre contra el catálogo. Lo que no coincide no se
   vende: se le pregunta al cliente («¿cuál de estas opciones?»).
4. El pedido se arma con `crear_pedido`, que toma los precios de PostgreSQL.
5. El cliente ve el resumen con el total y confirma antes de que llegue a cocina.

Resultado: un error de la IA, en el peor caso, genera una pregunta de más,
nunca un precio inventado ni un producto que no existe.
"""

# Esquema de salida (structured outputs): el modelo no puede responder otra cosa.
ESQUEMA_INTERPRETACION = {
    "type": "object",
    "properties": {
        "intencion": {
            "type": "string",
            "enum": ["pedido", "corregir_pedido", "consultar_pedido",
                     "reporte_pago", "cancelar_pedido", "otro"],
        },
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "nombre_catalogo": {"type": "string"},  # nombre EXACTO del catálogo
                    "cantidad": {"type": "integer"},
                    "observaciones": {"type": "string"},    # «sin cebolla», «jugo sin azúcar»
                },
                "required": ["nombre_catalogo", "cantidad", "observaciones"],
                "additionalProperties": False,
            },
        },
        # Cuando el cliente dice algo que encaja con varios productos
        # («una hamburguesa» y hay tres), la IA no adivina: lo pone aquí.
        "dudas": {"type": "array", "items": {"type": "object"}},  # {dijo, cantidad, opciones}
        # Lo que pidió pero no se vende a esta hora o se acabó hoy: el bot
        # responde cuándo hay o qué otra opción ofrecer.
        "fuera_de_horario": {"type": "array", "items": {"type": "string"}},
        "no_disponibles": {"type": "array", "items": {"type": "string"}},
        "apartamento": {"type": "string"},
        "pago_metodo": {"type": "string"},   # el medio se valida contra la tabla metodo_pago
        # ... (entrega, quitar ítems, referencia de pago: omitidos en el extracto)
    },
    "required": ["intencion", "items", "dudas"],  # (simplificado)
    "additionalProperties": False,
}


def resolver_items(items_ia, candidatos):
    """Cruza lo que devolvió la IA contra el catálogo vigente.

    Solo pasan los ítems cuyo nombre corresponde a un candidato. Así nunca se
    vende algo con un producto_id que no venga de nuestra propia base de datos.
    """
    por_nombre = {c["nombre"]: c for c in candidatos}
    resueltos, no_reconocidos = [], []
    for item in items_ia or []:
        nombre = (item.get("nombre_catalogo") or "").strip()
        # Exacto primero; después tolerancias controladas (acentos, mayúsculas,
        # «Menú 1 ($14.000)» → «Menú 1»). Nunca se inventa un producto.
        candidato = por_nombre.get(nombre) or buscar_por_clave_normalizada(nombre, candidatos)
        if candidato is None:
            if nombre:
                no_reconocidos.append(nombre)
            continue
        cantidad = int(item.get("cantidad") or 0)
        if cantidad <= 0:
            continue
        resueltos.append({
            "producto_id": candidato["producto_id"],  # sale del catálogo, no de la IA
            "cantidad": cantidad,
            "observaciones": (item.get("observaciones") or "").strip(),
        })
    return resueltos, no_reconocidos


def buscar_por_clave_normalizada(nombre, candidatos):
    """Omitido en el extracto."""
    ...


# Costo: el menú, los horarios y las preguntas frecuentes se responden con
# reglas, sin IA. El modelo solo se llama para interpretar pedidos escritos en
# lenguaje libre. Cada llamada queda registrada (modelo, tokens, duración) en
# la tabla LlamadaIA y se resume en la pantalla «Métricas de WhatsApp».
