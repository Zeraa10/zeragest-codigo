from decimal import Decimal

from django.core.exceptions import ValidationError

from .models import Cliente


def _validar_precio_acordado(precio):
    if precio is not None and precio <= 0:
        raise ValidationError("El precio acordado debe ser mayor a cero.")


def crear_cliente(*, nombre_o_referencia, telefono="", cuenta_acumulada_activa=False, observaciones="",
                  tiene_acuerdo=False, precio_menu_acordado=None):
    nombre_o_referencia = nombre_o_referencia.strip()
    if not nombre_o_referencia:
        raise ValidationError("El nombre o referencia del cliente es obligatorio.")
    _validar_precio_acordado(precio_menu_acordado)
    return Cliente.objects.create(
        # Quien tiene un precio acordado es, por eso mismo, un cliente con acuerdo.
        tiene_acuerdo=tiene_acuerdo or precio_menu_acordado is not None,
        precio_menu_acordado=precio_menu_acordado,
        nombre_o_referencia=nombre_o_referencia,
        telefono=telefono,
        cuenta_acumulada_activa=cuenta_acumulada_activa,
        observaciones=observaciones,
    )


def editar_cliente(*, cliente, nombre_o_referencia, telefono="", observaciones="", tiene_acuerdo=False,
                   precio_menu_acordado=None):
    """
    Edita los datos básicos del cliente.

    No cambia `cuenta_acumulada_activa` ni `estado`: esos se gestionan con
    `activar/desactivar_cuenta_acumulada` y `desactivar_cliente`, que aplican
    la validación de saldo pendiente.
    """
    nombre_o_referencia = nombre_o_referencia.strip()
    if not nombre_o_referencia:
        raise ValidationError("El nombre o referencia del cliente es obligatorio.")
    cliente.nombre_o_referencia = nombre_o_referencia
    cliente.telefono = telefono
    cliente.observaciones = observaciones
    _validar_precio_acordado(precio_menu_acordado)
    cliente.tiene_acuerdo = tiene_acuerdo or precio_menu_acordado is not None
    cliente.precio_menu_acordado = precio_menu_acordado
    cliente.save(update_fields=[
        "nombre_o_referencia", "telefono", "observaciones", "tiene_acuerdo", "precio_menu_acordado",
    ])
    return cliente


def desactivar_cliente(cliente: Cliente):
    if cliente.saldo_pendiente > 0:
        raise ValidationError(
            "No se puede desactivar el cliente: tiene saldo pendiente por cobrar."
        )
    cliente.estado = Cliente.Estado.INACTIVO
    cliente.save(update_fields=["estado"])
    return cliente


def reactivar_cliente(cliente: Cliente):
    cliente.estado = Cliente.Estado.ACTIVO
    cliente.save(update_fields=["estado"])
    return cliente


def activar_cuenta_acumulada(cliente: Cliente):
    cliente.cuenta_acumulada_activa = True
    cliente.save(update_fields=["cuenta_acumulada_activa"])
    return cliente


def desactivar_cuenta_acumulada(cliente: Cliente):
    if cliente.saldo_pendiente > 0:
        raise ValidationError(
            "No se puede desactivar la cuenta acumulada mientras el cliente tenga saldo pendiente."
        )
    cliente.cuenta_acumulada_activa = False
    cliente.save(update_fields=["cuenta_acumulada_activa"])
    return cliente


# --------------------------------------------------------------------------- #
#  Cuenta acumulada: qué días pidió lo que debe hoy                            #
# --------------------------------------------------------------------------- #
DIAS_SEMANA = ("Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom")
MAX_DIAS_TEXTO = 40  # más que esto no cabe cómodo en un mensaje de WhatsApp


def _resumen_productos(pedido):
    """«2 Almuerzo, 1 Jugo» a partir de los detalles del pedido."""
    return ", ".join(f"{d.cantidad} {d.producto.nombre}" for d in pedido.detalles.all())


def armar_cuenta(movimientos, *, saldo):
    """Agrupa por día los cargos de `movimientos` (ya en orden y desde la
    última vez que el saldo quedó en cero).

    El día es el del PEDIDO (si se pasó a cuenta otro día, cuenta cuando
    pidió). Lo de pedidos cancelados no se lista: su cargo y su reverso se
    anulan entre sí. Un cargo sin pedido (saldo inicial del Excel) va con su
    observación. Función pura: no consulta la base.
    """
    dias = {}
    cargado = abonado = Decimal("0")
    for m in movimientos:
        pedido = m.pedido
        if pedido is not None and pedido.estado == "cancelado":
            continue
        if m.tipo_movimiento != "cargo":
            abonado += m.valor
            continue
        cargado += m.valor
        dia = (pedido.fecha if pedido is not None else m.fecha).date()
        fila = dias.setdefault(dia, {"fecha": dia, "items": [], "total": Decimal("0")})
        fila["items"].append({
            "pedido_id": pedido.pk if pedido is not None else None,
            "detalle": _resumen_productos(pedido) if pedido is not None else (m.observaciones or "Saldo anterior"),
            "valor": m.valor,
        })
        fila["total"] += m.valor
    return {
        "dias": sorted(dias.values(), key=lambda d: d["fecha"]),
        "cargado": cargado,
        "abonado": abonado,
        "saldo": saldo,
    }


def cuenta_por_dias(cliente):
    """Lo que el cliente debe hoy, día por día (ver `armar_cuenta`). Si nunca
    llegó a cero, se toma todo su historial."""
    from django.db.models import Q

    from apps.pagos.models import MovimientoCuenta

    movs = MovimientoCuenta.objects.filter(cliente=cliente)
    cero = (
        movs.filter(saldo_resultante__lte=0)
        .order_by("-fecha", "-id")
        .values_list("fecha", "id")
        .first()
    )
    if cero:
        movs = movs.filter(Q(fecha__gt=cero[0]) | Q(fecha=cero[0], id__gt=cero[1]))
    movs = (
        movs.select_related("pedido")
        .prefetch_related("pedido__detalles__producto")
        .order_by("fecha", "id")
    )
    cuenta = armar_cuenta(movs, saldo=cliente.saldo_pendiente)
    cuenta["desde"] = cero[0] if cero else None
    return cuenta


def texto_cuenta(cuenta, *, nombre, negocio):
    """El estado de cuenta como mensaje de WhatsApp (el mismo que se copia
    desde la ficha del cliente y el que manda el bot)."""
    from apps.whatsapp_bot.respuestas import _pesos

    if cuenta["saldo"] <= 0:
        return f"Hola {nombre} 👋, no tienes saldo pendiente con {negocio}. ¡Gracias! 🙌"
    lineas = [f"🧾 *Tu cuenta en {negocio}*", f"Hola {nombre}, estos son los días que pediste:", ""]
    dias = cuenta["dias"]
    for d in dias[-MAX_DIAS_TEXTO:]:
        f = d["fecha"]
        detalle = "; ".join(i["detalle"] for i in d["items"] if i["detalle"])
        linea = f"• {DIAS_SEMANA[f.weekday()]} {f:%d/%m} — {_pesos(d['total'])}"
        lineas.append(f"{linea} ({detalle})" if detalle else linea)
    if len(dias) > MAX_DIAS_TEXTO:
        lineas.insert(3, f"(y {len(dias) - MAX_DIAS_TEXTO} días anteriores)")
    lineas.append("")
    if cuenta["abonado"]:
        lineas.append(f"Total pedido: {_pesos(cuenta['cargado'])}")
        lineas.append(f"Abonos: −{_pesos(cuenta['abonado'])}")
    lineas.append(f"*Saldo pendiente: {_pesos(cuenta['saldo'])}*")
    return "\n".join(lineas)
