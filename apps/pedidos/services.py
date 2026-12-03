import re
from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import DecimalField, Exists, ExpressionWrapper, F, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce

from apps.clientes.models import Cliente
from apps.notificaciones.services import (
    notificar_cambio_saldo,
    notificar_correccion_pedido,
    notificar_nuevo_pedido,
    notificar_pedido_en_preparacion,
    notificar_pedido_listo,
)
from apps.pagos.caja import (
    _pesos,
    billete_de_pedido,
    es_metodo_efectivo,
    leer_pago_dividido,
    nota_con_billete,
    nota_con_pago_dividido,
    quitar_notas_de_pago,
)
from apps.pagos.models import MetodoPago, MovimientoCuenta, Pago
from apps.productos.models import Producto
from apps.productos.services import validar_producto_vendible

from .entrega import AVISA, PRONTO, con_destino, con_entrega, espera_aviso, texto_entrega
from .models import DetallePedido, Pedido


def _notificar_tras_commit(funcion, *args, **kwargs):
    """Envía una notificación SOLO después de que la transacción haga commit.

    Las notificaciones son secundarias: si la transacción de dinero/estado se
    revierte, la notificación no debe enviarse; y un fallo creando la
    notificación nunca debe revertir un pedido, un pago o un cambio de saldo.
    `transaction.on_commit` cumple ambas cosas (y si no hay transacción activa,
    se ejecuta de inmediato).
    """
    transaction.on_commit(lambda: funcion(*args, **kwargs))


ESTADOS_ORDEN = [
    Pedido.Estado.RECIBIDO,
    Pedido.Estado.EN_PREPARACION,
    Pedido.Estado.LISTO,
    Pedido.Estado.ENTREGADO,
]
ESTADOS_PARA_ANOTAR_BILLETE = (Pedido.Estado.RECIBIDO, Pedido.Estado.EN_PREPARACION, Pedido.Estado.LISTO)


# «Menú 1», «Menú No. 2»; no «Sopa sola», aunque esté en la misma franja.
_MENU_NUMERADO = re.compile(r"^menu\s*(?:no\.?\s*)?\d+$")


def es_menu_numerado(nombre: str) -> bool:
    from apps.whatsapp_bot.texto import normalizar

    return bool(_MENU_NUMERADO.match(normalizar(nombre)))


def productos_de_menu_numerado() -> set[int]:
    """Ids de los productos enlazados a un menú numerado de las franjas de menú:
    los únicos a los que aplica el precio acordado de un cliente."""
    from apps.whatsapp_bot.models import Franja, ItemMenu

    items = ItemMenu.objects.filter(
        franja__tipo=Franja.Tipo.MENU, adicional=False, producto_id__isnull=False
    ).values_list("nombre", "producto_id")
    return {producto_id for nombre, producto_id in items if es_menu_numerado(nombre)}


# Regla del negocio: quien tiene acuerdo paga esto menos en los menús numerados
# y las bandejas. Se resta del precio de Productos, así que al subir el menú el
# precio con acuerdo sube solo. Si cambia, solo se cambia aquí (y el texto de ayuda
# de la ficha del cliente).
DESCUENTO_ACUERDO = Decimal("2000")


def productos_de_bandeja() -> set[int]:
    """Ids de «Bandeja menu 1», «Bandeja menu 2»…: se reconocen por el nombre."""
    return set(Producto.objects.filter(nombre__istartswith="bandeja").values_list("pk", flat=True))


def productos_con_acuerdo() -> set[int]:
    """Los únicos productos a los que aplica el descuento del acuerdo."""
    return productos_de_menu_numerado() | productos_de_bandeja()


def precio_de_venta(precio_normal, *, con_acuerdo: bool, precio_especial=None):
    """El precio normal menos el descuento, si aplica. Siempre debe recibir el
    precio de Productos: sobre un precio ya rebajado descontaría dos veces.
    `precio_especial` solo sirve para bajarlo: nunca sale más caro que el descuento."""
    if not con_acuerdo:
        return precio_normal
    rebajado = precio_normal - DESCUENTO_ACUERDO if precio_normal > DESCUENTO_ACUERDO else precio_normal
    return min(rebajado, precio_especial) if precio_especial else rebajado


def precios_con_acuerdo(precio_especial=None) -> dict[int, Decimal]:
    """{producto_id: precio con acuerdo} de los productos con descuento.
    `precio_especial` (el de la ficha del cliente) solo aplica a los menús numerados."""
    menus = productos_de_menu_numerado()
    return {
        pk: precio_de_venta(precio, con_acuerdo=True, precio_especial=precio_especial if pk in menus else None)
        for pk, precio in Producto.objects.filter(pk__in=menus | productos_de_bandeja()).values_list("pk", "precio")
    }


def _precio_de_adicion(item) -> Decimal:
    """Lo que suma a cada unidad la adición de la línea (`adicion_id`), al precio de
    Productos. 0 si no lleva. El huevo del caldo va así: en la misma línea, para que
    cocina no vea un huevo aparte y lo eche dos veces."""
    if not item.get("adicion_id"):
        return Decimal("0")
    try:
        adicion = Producto.objects.select_related("categoria").get(pk=item["adicion_id"])
    except Producto.DoesNotExist:
        raise ValidationError(f"El producto con id {item['adicion_id']} no existe.")
    validar_producto_vendible(adicion)
    return adicion.precio


@transaction.atomic
def crear_pedido(*, cliente, usuario=None, items, origen=Pedido.Origen.PRESENCIAL, observaciones="",
                 metodo_pago=None, billete=None, pago_dividido=None):
    """
    Crea un pedido con sus líneas de detalle en una sola transacción.

    items: lista de dicts {"producto_id": int, "cantidad": int, "observaciones": str opcional,
        "adicion_id": int opcional (producto cuyo precio se suma a cada unidad de la línea)}.
    Líneas con el mismo producto + observaciones se agrupan sumando cantidades
    (mismo criterio que usa la base de datos para considerarlas "la misma línea").
    metodo_pago: medio de pago acordado (opcional); debe estar activo.
    billete: con cuánto va a pagar en efectivo (opcional); queda en la nota con
    las vueltas. Se ignora con otro medio de pago; si no alcanza, no se crea.
    pago_dividido: `(segundo medio, valor por metodo_pago)` si paga por dos medios;
    va en la nota y el medio del pedido queda en el que pide comprobante.
    """
    if not items:
        raise ValidationError("El pedido debe tener al menos un producto.")
    if metodo_pago is not None and metodo_pago.estado != MetodoPago.Estado.ACTIVO:
        raise ValidationError("El medio de pago elegido no está activo.")

    cliente = Cliente.objects.select_for_update().get(pk=cliente.pk)
    if cliente.estado != Cliente.Estado.ACTIVO:
        raise ValidationError("No se puede crear un pedido para un cliente inactivo.")

    agrupados = {}
    for item in items:
        cantidad = item.get("cantidad", 0)
        if cantidad <= 0:
            raise ValidationError("La cantidad de cada producto debe ser mayor a cero.")
        try:
            producto = Producto.objects.select_related("categoria").get(pk=item["producto_id"])
        except Producto.DoesNotExist:
            raise ValidationError(f"El producto con id {item['producto_id']} no existe.")
        validar_producto_vendible(producto)

        obs = (item.get("observaciones") or "").strip()
        clave = (producto.id, obs, item.get("adicion_id"))
        if clave not in agrupados:
            agrupados[clave] = {"producto": producto, "cantidad": 0, "observaciones": obs,
                                "adicion": _precio_de_adicion(item)}
        agrupados[clave]["cantidad"] += cantidad

    pedido = Pedido.objects.create(
        cliente=cliente,
        usuario=usuario,
        origen=origen,
        observaciones=observaciones,
        estado=Pedido.Estado.RECIBIDO,
        total=Decimal("0"),
        metodo_pago=metodo_pago,
    )

    precios_acuerdo = precios_con_acuerdo(cliente.precio_menu_acordado) if cliente.tiene_acuerdo else {}

    total = Decimal("0")
    detalles = []
    for grupo in agrupados.values():
        producto = grupo["producto"]
        cantidad = grupo["cantidad"]
        precio_unitario = precios_acuerdo.get(producto.id, producto.precio) + grupo["adicion"]
        subtotal = precio_unitario * cantidad
        detalles.append(
            DetallePedido(
                pedido=pedido,
                producto=producto,
                cantidad=cantidad,
                precio_unitario=precio_unitario,
                subtotal=subtotal,
                observaciones=grupo["observaciones"],
            )
        )
        total += subtotal

    DetallePedido.objects.bulk_create(detalles)
    pedido.total = total
    actualizar = ["total"]
    if pago_dividido:
        otro_metodo, valor = pago_dividido
        if metodo_pago is None or otro_metodo is None or otro_metodo == metodo_pago:
            raise ValidationError("Un pago dividido necesita dos medios de pago distintos.")
        if otro_metodo.estado != MetodoPago.Estado.ACTIVO:
            raise ValidationError("El segundo medio de pago no está activo.")
        if not 0 < valor < total:
            raise ValidationError(
                f"Lo que paga por {metodo_pago.nombre} debe ser menor que el total de ${total:,.0f}.".replace(",", ".")
            )
        pedido.observaciones = nota_con_pago_dividido(
            observaciones, [(metodo_pago.nombre, valor), (otro_metodo.nombre, total - valor)]
        )
        actualizar.append("observaciones")
        if es_metodo_efectivo(metodo_pago.nombre) and not es_metodo_efectivo(otro_metodo.nombre):
            pedido.metodo_pago = otro_metodo
            actualizar.append("metodo_pago")
    elif billete and metodo_pago and es_metodo_efectivo(metodo_pago.nombre):
        if billete < total:
            raise ValidationError(
                f"El billete de ${billete:,.0f} no alcanza para el total de ${total:,.0f}.".replace(",", ".")
            )
        pedido.observaciones = nota_con_billete(observaciones, billete, total)
        actualizar.append("observaciones")
    pedido.save(update_fields=actualizar)

    _notificar_tras_commit(notificar_nuevo_pedido, pedido)

    return pedido


# --------------------------------------------------------------------------- #
#  Editar un pedido ya registrado
# --------------------------------------------------------------------------- #
# Mientras no ha salido de cocina se puede cambiar lo que lleva y cómo se paga.
ESTADOS_EDITABLES = (Pedido.Estado.RECIBIDO, Pedido.Estado.EN_PREPARACION)
PREFIJO_EDICION = "✏️ Editado: "
SIN_CAMBIO = object()  # `metodo_pago` que no se toca


def es_editable(pedido) -> bool:
    return pedido.estado in ESTADOS_EDITABLES


def _texto_cambios(antes: dict, despues: dict) -> list[str]:
    """«+1 Jugo», «−1 Gaseosa»: lo que cambió por producto, para cocina."""
    cambios = []
    for nombre in dict.fromkeys([*antes, *despues]):
        diferencia = despues.get(nombre, 0) - antes.get(nombre, 0)
        if diferencia > 0:
            cambios.append(f"+{diferencia} {nombre}")
        elif diferencia < 0:
            cambios.append(f"−{-diferencia} {nombre}")
    return cambios


@transaction.atomic
def editar_pedido(pedido, *, items, metodo_pago=SIN_CAMBIO, observaciones=None, billete=None,
                  pago_dividido=None, partes_pago=None):
    """
    Cambia lo que lleva un pedido que todavía no sale de cocina (Recibido o En
    preparación): agregar, quitar, cambiar cantidades o notas, y el medio de pago.

    items: el pedido COMPLETO como queda, `[{"detalle_id": int | None, "producto_id",
        "cantidad", "observaciones", "adicion_id"}]`. Una línea que ya estaba
        (`detalle_id`) y conserva su producto mantiene el precio con que se vendió; lo
        nuevo se cobra al precio de hoy (con el acuerdo del cliente y la adición, igual
        que `crear_pedido`). Las
        líneas que no vienen se quitan.
    metodo_pago: `SIN_CAMBIO` (por defecto), None («Sin definir») o un MetodoPago activo.
    observaciones: None conserva la nota (el bot); un texto la reemplaza (la pantalla).
        En ambos casos el billete y el pago dividido se vuelven a escribir con el total nuevo.
    billete / pago_dividido: como en `crear_pedido`. partes_pago: `[(nombre, valor), ...]`
        ya repartidas (el bot), en vez de `pago_dividido`.

    Dinero: si ya hay pagos registrados, el total no puede quedar por debajo de lo
    pagado. Si el pedido estaba cargado a la cuenta del cliente, la diferencia se
    carga o se abona con un movimiento nuevo (nunca se borra uno).
    Devuelve el pedido, con `cambios` (lista de textos) para avisar.
    """
    if not items:
        raise ValidationError("El pedido debe tener al menos un producto. Para anularlo, cancélalo.")
    # `of=("self",)`: se bloquea solo la fila del pedido. El medio de pago puede ser
    # nulo y PostgreSQL no deja bloquear el lado nulable de un JOIN (error en
    # producción del 10 nov al guardar «Editar pedido»).
    pedido = Pedido.objects.select_for_update(of=("self",)).select_related("metodo_pago").get(pk=pedido.pk)
    if not es_editable(pedido):
        raise ValidationError(
            f"El pedido #{pedido.pk} ya está «{pedido.get_estado_display()}»: ya no se puede editar."
        )
    cliente = Cliente.objects.select_for_update().get(pk=pedido.cliente_id)

    metodo_anterior = pedido.metodo_pago
    if metodo_pago is SIN_CAMBIO:
        metodo_pago = metodo_anterior
    elif (metodo_pago is not None and metodo_pago.pk != pedido.metodo_pago_id
          and metodo_pago.estado != MetodoPago.Estado.ACTIVO):
        raise ValidationError("El medio de pago elegido no está activo.")

    actuales = {d.pk: d for d in pedido.detalles.select_related("producto")}
    precios_acuerdo = precios_con_acuerdo(cliente.precio_menu_acordado) if cliente.tiene_acuerdo else {}

    # Mismo producto y misma nota = una sola línea (como `crear_pedido`). Si una
    # de ellas ya estaba en el pedido, la línea es esa y conserva su precio.
    grupos = {}
    for item in items:
        cantidad = item.get("cantidad") or 0
        if cantidad <= 0:
            raise ValidationError("La cantidad de cada producto debe ser mayor a cero.")
        detalle_id = item.get("detalle_id")
        if detalle_id and detalle_id not in actuales:
            raise ValidationError("Una de las líneas no pertenece a este pedido.")
        detalle = actuales.get(detalle_id)
        if detalle is not None and detalle.producto_id != item["producto_id"]:
            detalle = None  # cambió el producto: es una línea nueva
        if detalle is not None:
            producto, precio = detalle.producto, detalle.precio_unitario
        else:
            try:
                producto = Producto.objects.select_related("categoria").get(pk=item["producto_id"])
            except Producto.DoesNotExist:
                raise ValidationError(f"El producto con id {item['producto_id']} no existe.")
            validar_producto_vendible(producto)
            precio = precios_acuerdo.get(producto.id, producto.precio) + _precio_de_adicion(item)
        obs = (item.get("observaciones") or "").strip()
        grupo = grupos.setdefault((producto.id, obs), {
            "detalle": None, "producto": producto, "precio": precio, "cantidad": 0, "observaciones": obs,
        })
        grupo["cantidad"] += cantidad
        if detalle is not None and grupo["detalle"] is None:
            grupo["detalle"], grupo["precio"] = detalle, detalle.precio_unitario

    antes = {}
    for d in actuales.values():
        antes[d.producto.nombre] = antes.get(d.producto.nombre, 0) + d.cantidad
    despues = {}
    for g in grupos.values():
        despues[g["producto"].nombre] = despues.get(g["producto"].nombre, 0) + g["cantidad"]

    quedan = {g["detalle"].pk for g in grupos.values() if g["detalle"] is not None}
    DetallePedido.objects.filter(pk__in=set(actuales) - quedan).delete()
    total = Decimal("0")
    nuevos, cambiados = [], []
    for g in grupos.values():
        subtotal = g["precio"] * g["cantidad"]
        total += subtotal
        detalle = g["detalle"]
        if detalle is None:
            nuevos.append(DetallePedido(
                pedido=pedido, producto=g["producto"], cantidad=g["cantidad"],
                precio_unitario=g["precio"], subtotal=subtotal, observaciones=g["observaciones"],
            ))
        elif (detalle.cantidad, detalle.observaciones or "") != (g["cantidad"], g["observaciones"]):
            detalle.cantidad, detalle.subtotal, detalle.observaciones = g["cantidad"], subtotal, g["observaciones"]
            cambiados.append(detalle)
    DetallePedido.objects.bulk_create(nuevos)
    if cambiados:
        DetallePedido.objects.bulk_update(cambiados, ["cantidad", "subtotal", "observaciones"])

    pagado = monto_pagado_pedido(pedido)
    if total < pagado:
        raise ValidationError(
            f"Ya hay pagos registrados por {_pesos(pagado)} y el pedido quedaría en {_pesos(total)}. "
            "Quita menos productos o registra la devolución aparte."
        )

    # La nota: el billete y el pago dividido se reescriben con el total nuevo.
    metodo_cambio = (metodo_pago.pk if metodo_pago else None) != (metodo_anterior.pk if metodo_anterior else None)
    if observaciones is None:
        previo = pedido.observaciones or ""
        if billete is None and not metodo_cambio:
            billete = billete_de_pedido(pedido)
        if partes_pago is None and pago_dividido is None and not metodo_cambio:
            partes_pago = leer_pago_dividido(previo)
            if partes_pago:
                (nombre_a, valor_a), (nombre_b, _resto) = partes_pago
                if valor_a >= total:
                    raise ValidationError(
                        f"El pago dividido decía {_pesos(valor_a)} por {nombre_a} y el total quedaría "
                        f"en {_pesos(total)}: corrígelo en la pantalla del pedido."
                    )
                partes_pago = [(nombre_a, valor_a), (nombre_b, total - valor_a)]
        observaciones = quitar_notas_de_pago(previo)
    else:
        observaciones = quitar_notas_de_pago(observaciones)

    if pago_dividido:
        otro_metodo, valor = pago_dividido
        if metodo_pago is None or otro_metodo is None or otro_metodo == metodo_pago:
            raise ValidationError("Un pago dividido necesita dos medios de pago distintos.")
        if otro_metodo.estado != MetodoPago.Estado.ACTIVO:
            raise ValidationError("El segundo medio de pago no está activo.")
        if not 0 < valor < total:
            raise ValidationError(
                f"Lo que paga por {metodo_pago.nombre} debe ser menor que el total de {_pesos(total)}."
            )
        observaciones = nota_con_pago_dividido(
            observaciones, [(metodo_pago.nombre, valor), (otro_metodo.nombre, total - valor)]
        )
        if es_metodo_efectivo(metodo_pago.nombre) and not es_metodo_efectivo(otro_metodo.nombre):
            metodo_pago = otro_metodo
    elif partes_pago:
        observaciones = nota_con_pago_dividido(observaciones, partes_pago)
    elif billete and metodo_pago and es_metodo_efectivo(metodo_pago.nombre):
        if billete < total:
            raise ValidationError(f"El billete de {_pesos(billete)} no alcanza para el total de {_pesos(total)}.")
        observaciones = nota_con_billete(observaciones, billete, total)

    cambios = _texto_cambios(antes, despues)
    if metodo_cambio:
        cambios.append(f"pago: {metodo_pago.nombre if metodo_pago else 'sin definir'}")
    if cambios:
        linea = PREFIJO_EDICION + " · ".join(cambios)
        observaciones = f"{observaciones}\n{linea}" if observaciones else linea

    # Pedido cargado a la cuenta: la diferencia también va a la cuenta.
    diferencia = total - pedido.total
    if diferencia and tiene_conversion_a_cuenta(pedido):
        nota = f"Ajuste por edición del pedido #{pedido.pk}"
        if diferencia > 0:
            crear_cargo(cliente=cliente, pedido=pedido, valor=diferencia, observaciones=nota)
        else:
            reverso = min(-diferencia, cliente.saldo_pendiente)
            if reverso > 0:
                crear_abono(cliente=cliente, valor=reverso, pedido=pedido, observaciones=nota)

    pedido.total = total
    pedido.metodo_pago = metodo_pago
    pedido.observaciones = observaciones
    pedido.save(update_fields=["total", "metodo_pago", "observaciones"])
    pedido.cambios = cambios
    if cambios:
        _notificar_tras_commit(notificar_correccion_pedido, pedido, "Pedido editado: " + " · ".join(cambios))
    return pedido


def monto_pagado_pedido(pedido) -> Decimal:
    """Suma de los pagos tipo pago_pedido ya recibidos para este pedido."""
    total = Pago.objects.filter(pedido=pedido, tipo=Pago.Tipo.PAGO_PEDIDO).aggregate(
        suma=Sum("valor")
    )["suma"]
    return total or Decimal("0")


def saldo_pedido(pedido) -> Decimal:
    """Monto que aún falta pagar de este pedido en particular."""
    return pedido.total - monto_pagado_pedido(pedido)


def tiene_conversion_a_cuenta(pedido) -> bool:
    """True si el faltante de este pedido ya se trasladó a la cuenta del cliente."""
    return MovimientoCuenta.objects.filter(
        pedido=pedido,
        tipo_movimiento=MovimientoCuenta.TipoMovimiento.CARGO,
    ).exists()


def pedidos_sin_pagar(pedidos):
    """De un queryset de pedidos, los que aún deben plata, con `falta` anotado.
    Misma regla que `faltante_pedidos_anteriores`: sin cancelados y sin los que
    pasaron a la cuenta del cliente (esos ya están en su saldo)."""
    dinero = DecimalField(max_digits=12, decimal_places=2)
    pagado = (
        Pago.objects.filter(pedido=OuterRef("pk"), tipo=Pago.Tipo.PAGO_PEDIDO)
        .order_by().values("pedido").annotate(suma=Sum("valor")).values("suma")
    )
    en_cuenta = MovimientoCuenta.objects.filter(
        pedido=OuterRef("pk"), tipo_movimiento=MovimientoCuenta.TipoMovimiento.CARGO
    )
    return (
        pedidos.exclude(estado=Pedido.Estado.CANCELADO)
        .annotate(
            pagado=Coalesce(Subquery(pagado, output_field=dinero), Value(Decimal("0")), output_field=dinero)
        )
        .annotate(falta=ExpressionWrapper(F("total") - F("pagado"), output_field=dinero))
        .filter(~Exists(en_cuenta), falta__gt=0)
    )


def faltante_pedidos_anteriores(cliente_id) -> Decimal:
    """Lo que falta por pagar de sus pedidos de días anteriores que no pasaron a
    la cuenta (esos ya están en `saldo_pendiente`). Los de hoy no cuentan: el
    personal puede no haber registrado aún el pago."""
    en_cuenta = MovimientoCuenta.objects.filter(
        cliente_id=cliente_id, tipo_movimiento=MovimientoCuenta.TipoMovimiento.CARGO,
        pedido_id__isnull=False,
    ).values("pedido_id")
    pedidos = list(
        Pedido.objects.filter(cliente_id=cliente_id, fecha__date__lt=date.today())
        .exclude(estado=Pedido.Estado.CANCELADO)
        .exclude(pk__in=en_cuenta)
        .values_list("pk", "total")
    )
    pagado = dict(
        Pago.objects.filter(pedido_id__in=[pk for pk, _total in pedidos], tipo=Pago.Tipo.PAGO_PEDIDO)
        .values_list("pedido_id")
        .annotate(suma=Sum("valor"))
        .order_by()
    )
    return sum(
        (max(total - pagado.get(pk, Decimal("0")), Decimal("0")) for pk, total in pedidos),
        Decimal("0"),
    )


def cuenta_de_pedidos(pedidos) -> tuple[set[int], set[int]]:
    """Para una lista de pedidos (con `cliente` cargado): los ids que ya están
    en la cuenta del cliente y los que se pueden pasar a ella (mismas reglas de
    `convertir_faltante_a_cuenta`). Con dos consultas, no una por fila."""
    ids = [p.pk for p in pedidos]
    cargados = set(
        MovimientoCuenta.objects.filter(
            pedido_id__in=ids, tipo_movimiento=MovimientoCuenta.TipoMovimiento.CARGO
        ).values_list("pedido_id", flat=True)
    )
    pagado = dict(
        Pago.objects.filter(pedido_id__in=ids, tipo=Pago.Tipo.PAGO_PEDIDO)
        .values_list("pedido_id")
        .annotate(suma=Sum("valor"))
        .order_by()
    )
    activos = [p for p in pedidos if p.estado != Pedido.Estado.CANCELADO]
    en_cuenta = {p.pk for p in activos if p.pk in cargados}
    pasables = {
        p.pk for p in activos
        if p.cliente.cuenta_acumulada_activa
        and p.pk not in cargados
        and p.total - pagado.get(p.pk, Decimal("0")) > 0
    }
    return en_cuenta, pasables


@transaction.atomic
def convertir_faltante_a_cuenta(pedido, *, observaciones=""):
    """
    El faltante de pago de un pedido pasa a ser saldo pendiente del cliente. Lo
    pide el personal («A cuenta») o el bot, al confirmar un pedido de un cliente
    con cuenta que no eligió medio de pago. Solo aplica a clientes con cuenta
    acumulada activa y solo puede hacerse una vez por pedido.
    """
    pedido = Pedido.objects.select_for_update().get(pk=pedido.pk)
    if pedido.estado == Pedido.Estado.CANCELADO:
        raise ValidationError("No se puede convertir el faltante de un pedido cancelado.")

    cliente = Cliente.objects.select_for_update().get(pk=pedido.cliente_id)
    if not cliente.cuenta_acumulada_activa:
        raise ValidationError("El cliente no tiene una cuenta acumulada activa.")
    if tiene_conversion_a_cuenta(pedido):
        raise ValidationError("El faltante de este pedido ya fue convertido a saldo pendiente.")

    faltante = saldo_pedido(pedido)
    if faltante <= 0:
        raise ValidationError("Este pedido no tiene faltante por convertir.")

    crear_cargo(cliente=cliente, pedido=pedido, valor=faltante, observaciones=observaciones)
    return faltante


class EstadoDesactualizado(ValidationError):
    """El pedido ya no está en el estado que vio quien tocó el botón (otra
    persona u otra pantalla lo cambió antes)."""


@transaction.atomic
def cambiar_estado(pedido, nuevo_estado, *, desde=None):
    """Cambia el estado respetando el orden. `desde` (opcional) es el estado
    que la persona tenía en pantalla: si el pedido ya no está ahí, no se toca
    y se lanza EstadoDesactualizado. Evita que dos toques seguidos (o dos
    tablets) avancen el pedido dos pasos. Se compara con la fila bloqueada,
    así que también vale para dos toques simultáneos."""
    pedido = Pedido.objects.select_for_update().get(pk=pedido.pk)

    if desde is not None and pedido.estado != desde:
        raise EstadoDesactualizado(
            f"El pedido #{pedido.pk} ya está «{pedido.get_estado_display()}»; no se cambió."
        )

    if pedido.estado == Pedido.Estado.CANCELADO:
        raise ValidationError("El pedido ya está cancelado; no admite más cambios de estado.")

    if nuevo_estado == Pedido.Estado.CANCELADO:
        if pedido.estado == Pedido.Estado.ENTREGADO:
            raise ValidationError(
                "Un pedido entregado no se cancela directamente; "
                "requiere un proceso separado de devolución o ajuste."
            )
        return _cancelar_pedido(pedido)

    if nuevo_estado not in ESTADOS_ORDEN:
        raise ValidationError(f"«{nuevo_estado}» no es un estado válido.")

    indice_actual = ESTADOS_ORDEN.index(pedido.estado)
    indice_nuevo = ESTADOS_ORDEN.index(nuevo_estado)
    if indice_nuevo != indice_actual + 1:
        etiquetas = dict(Pedido.Estado.choices)
        raise ValidationError(
            f"No se puede pasar de «{etiquetas[pedido.estado]}» a «{etiquetas[nuevo_estado]}» directamente."
        )

    pedido.estado = nuevo_estado
    pedido.save(update_fields=["estado"])

    if nuevo_estado == Pedido.Estado.EN_PREPARACION:
        _notificar_tras_commit(notificar_pedido_en_preparacion, pedido)
    elif nuevo_estado == Pedido.Estado.LISTO:
        _notificar_tras_commit(notificar_pedido_listo, pedido)
        _notificar_tras_commit(_avisar_en_camino_por_whatsapp, pedido)

    return pedido


@transaction.atomic
def cambiar_entrega(pedido, entrega: str):
    """Cambia la hora de entrega de un pedido que todavía no ha salido (el
    cliente escribió «mejor que llegue antes de la 1»). Va en la nota del
    pedido (ver apps/pedidos/entrega.py); cocina lo ve en el siguiente refresco."""
    pedido = Pedido.objects.select_for_update().get(pk=pedido.pk)
    if pedido.estado not in (Pedido.Estado.RECIBIDO, Pedido.Estado.EN_PREPARACION):
        raise ValidationError("El pedido ya salió de cocina: la hora ya no se puede cambiar.")
    pedido.observaciones = con_entrega(pedido.observaciones, entrega)
    pedido.save(update_fields=["observaciones"])
    return pedido


def _pedido_abierto(pedido):
    pedido = Pedido.objects.select_for_update().get(pk=pedido.pk)
    if pedido.estado in (Pedido.Estado.ENTREGADO, Pedido.Estado.CANCELADO):
        raise ValidationError("Este pedido ya está cerrado.")
    return pedido


@transaction.atomic
def esperar_aviso_del_cliente(pedido):
    """«Yo aviso cuando lo manden»: no sale hasta que el cliente diga. Sirve
    también estando listo, porque puede quedar preparado esperando el aviso."""
    pedido = _pedido_abierto(pedido)
    pedido.observaciones = con_entrega(pedido.observaciones, texto_entrega(AVISA))
    pedido.save(update_fields=["observaciones"])
    return pedido


@transaction.atomic
def cliente_ya_aviso(pedido):
    """El cliente dijo que ya lo pueden mandar: pasa a «lo más pronto posible»."""
    pedido = _pedido_abierto(pedido)
    if espera_aviso(pedido.observaciones):
        pedido.observaciones = con_entrega(pedido.observaciones, texto_entrega(PRONTO))
        pedido.save(update_fields=["observaciones"])
    return pedido


@transaction.atomic
def cambiar_destino(pedido, destino: str):
    """Cambia a dónde se lleva un pedido que todavía no ha salido («mejor
    mándalo al 1502»). Solo este pedido: el cliente sigue siendo el mismo."""
    pedido = Pedido.objects.select_for_update().get(pk=pedido.pk)
    if pedido.estado not in (Pedido.Estado.RECIBIDO, Pedido.Estado.EN_PREPARACION):
        raise ValidationError("El pedido ya salió de cocina: el destino ya no se puede cambiar.")
    pedido.observaciones = con_destino(pedido.observaciones, destino)
    pedido.save(update_fields=["observaciones"])
    return pedido


@transaction.atomic
def anotar_pago_dividido(pedido, *, partes, metodo_pago_id):
    """El cliente dijo después de confirmar que paga una parte por cada medio.
    `partes` = `[(nombre del medio, valor), ...]`; `metodo_pago_id` es el medio del
    pedido, al que se le pide el comprobante."""
    pedido = Pedido.objects.select_for_update().get(pk=pedido.pk)
    if pedido.estado not in ESTADOS_PARA_ANOTAR_BILLETE:
        raise ValidationError("El pedido ya no admite anotar el pago.")
    pedido.observaciones = nota_con_pago_dividido(pedido.observaciones, partes)
    pedido.metodo_pago_id = metodo_pago_id
    pedido.save(update_fields=["observaciones", "metodo_pago"])
    return pedido


@transaction.atomic
def anotar_billete_pedido(pedido, billete):
    """El cliente dijo con qué billete paga después de confirmar. Va en la nota;
    el pedido aún puede ir en camino, porque las vueltas se llevan al entregar."""
    pedido = Pedido.objects.select_for_update().get(pk=pedido.pk)
    if pedido.estado not in ESTADOS_PARA_ANOTAR_BILLETE:
        raise ValidationError("El pedido ya no admite anotar el billete.")
    pedido.observaciones = nota_con_billete(pedido.observaciones, billete, pedido.total)
    pedido.save(update_fields=["observaciones"])
    return pedido


@transaction.atomic
def asignar_metodo_pago(pedido, metodo_pago_id):
    """El cliente dijo cómo paga un pedido que quedó «Sin definir». Si ya tiene
    medio de pago, no se cambia."""
    pedido = Pedido.objects.select_for_update().get(pk=pedido.pk)
    if pedido.metodo_pago_id:
        return pedido
    metodo = MetodoPago.objects.filter(pk=metodo_pago_id, estado=MetodoPago.Estado.ACTIVO).first()
    if metodo is not None:
        pedido.metodo_pago = metodo
        pedido.save(update_fields=["metodo_pago"])
    return pedido


PREFIJO_CORRECCION = "📝 El cliente pidió: "


@transaction.atomic
def anotar_correccion(pedido, texto: str):
    """El cliente corrigió por chat un pedido ya confirmado («los menús con
    huevo ambos»). Se agrega a la nota para cocina; precios y cantidades no se
    tocan (si cambia el valor, lo ajusta una persona). Solo si no ha salido."""
    texto = " ".join((texto or "").split())[:300]
    if not texto:
        raise ValidationError("La corrección está vacía.")
    pedido = Pedido.objects.select_for_update().get(pk=pedido.pk)
    if pedido.estado not in (Pedido.Estado.RECIBIDO, Pedido.Estado.EN_PREPARACION):
        raise ValidationError("El pedido ya salió de cocina: el cambio lo revisa una persona.")
    linea = f"{PREFIJO_CORRECCION}«{texto}»"
    pedido.observaciones = f"{pedido.observaciones}\n{linea}" if pedido.observaciones else linea
    pedido.save(update_fields=["observaciones"])
    return pedido


def _avisar_en_camino_por_whatsapp(pedido):
    # Import diferido: apps.whatsapp_bot.services importa este módulo.
    from apps.whatsapp_bot.services import avisar_pedido_en_camino

    avisar_pedido_en_camino(pedido=pedido)


def cancelar_pedido(pedido):
    return cambiar_estado(pedido, Pedido.Estado.CANCELADO)


def _cancelar_pedido(pedido):
    """
    Nunca borra el pedido, sus detalles, pagos ni movimientos: pedido.total y
    el historial de movimiento_cuenta se conservan tal cual. Si el pedido
    generó un cargo a la cuenta del cliente, se revierte con un movimiento
    inverso (nunca se elimina el movimiento original).

    Decisión de alcance para la v1 de ZeraGest (documentada, no implementada
    todavía): los abonos generales (`abono_cuenta`, sin pedido asociado) se
    aplican al saldo global del cliente sin asignación histórica a pedidos
    específicos — no existe una tabla de asignación FIFO entre abonos y
    cargos. Por eso, si el cliente ya cubrió el cargo de este pedido con un
    abono general (no ligado a él), el reverso se acota al saldo actual del
    cliente (ver `reverso` abajo) para nunca dejarlo negativo; puede quedar
    sub-reversado en ese caso límite.

    Pendiente para una fase posterior:
    - Tabla/lógica de asignación FIFO entre abonos y cargos por pedido, para
      reversos exactos sin depender del saldo global.
    - Advertencia administrativa visible cuando una cancelación afecte un
      saldo que ya tiene abonos generales aplicados (hoy no hay capa de
      vistas/UI para mostrarla; el caso queda identificado aquí mediante
      `remanente > reverso`, ver más abajo).
    """
    cliente = Cliente.objects.select_for_update().get(pk=pedido.cliente_id)

    cargos = MovimientoCuenta.objects.filter(
        pedido=pedido, tipo_movimiento=MovimientoCuenta.TipoMovimiento.CARGO
    ).aggregate(suma=Sum("valor"))["suma"] or Decimal("0")
    abonos = MovimientoCuenta.objects.filter(
        pedido=pedido, tipo_movimiento=MovimientoCuenta.TipoMovimiento.ABONO
    ).aggregate(suma=Sum("valor"))["suma"] or Decimal("0")
    remanente = cargos - abonos

    # Se limita al saldo actual del cliente: si ya pagó ese cargo mediante un
    # abono general (no ligado a este pedido), no hay nada que revertir sin
    # dejar saldo_pendiente en negativo (CHECK de la base de datos).
    # remanente > reverso ⇒ hubo sub-reverso por abonos generales previos
    # (caso a resaltar con la advertencia administrativa pendiente).
    reverso = min(remanente, cliente.saldo_pendiente)

    if reverso > 0:
        crear_abono(
            cliente=cliente,
            valor=reverso,
            pedido=pedido,
            observaciones=f"Reverso por cancelación del pedido #{pedido.pk}",
        )

    pedido.estado = Pedido.Estado.CANCELADO
    pedido.save(update_fields=["estado"])
    return pedido


def crear_cargo(*, cliente, pedido, valor, observaciones=""):
    nuevo_saldo = cliente.saldo_pendiente + valor
    MovimientoCuenta.objects.create(
        cliente=cliente,
        pedido=pedido,
        pago=None,
        tipo_movimiento=MovimientoCuenta.TipoMovimiento.CARGO,
        valor=valor,
        saldo_resultante=nuevo_saldo,
        observaciones=observaciones,
    )
    cliente.saldo_pendiente = nuevo_saldo
    cliente.save(update_fields=["saldo_pendiente"])
    _notificar_tras_commit(notificar_cambio_saldo, cliente, pedido=pedido)


def crear_abono(*, cliente, valor, pedido=None, pago=None, observaciones=""):
    if valor > cliente.saldo_pendiente:
        raise ValidationError("El abono no puede ser mayor al saldo pendiente del cliente.")
    nuevo_saldo = cliente.saldo_pendiente - valor
    MovimientoCuenta.objects.create(
        cliente=cliente,
        pedido=pedido,
        pago=pago,
        tipo_movimiento=MovimientoCuenta.TipoMovimiento.ABONO,
        valor=valor,
        saldo_resultante=nuevo_saldo,
        observaciones=observaciones,
    )
    cliente.saldo_pendiente = nuevo_saldo
    cliente.save(update_fields=["saldo_pendiente"])
    _notificar_tras_commit(notificar_cambio_saldo, cliente, pedido=pedido)
