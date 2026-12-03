"""
Cierre de caja diario. Tiene dos cuadres que no se mezclan:

Ventas: dónde quedó lo vendido en el día.
    vendido = lo que entró por cada medio + a cuenta acumulada + sin pagar
Lo que «debió llegar» a un medio sale de los pedidos y los pagos, nunca del saldo
de la app: a Nequi también puede entrar plata ajena. `cuadrar_ventas` lo calcula.

Efectivo: lo único que se cuenta con la mano, y donde aparece una diferencia real.
    debe haber = base − gastos sacados de la base + efectivo cobrado + vueltas por devolver
Los gastos de utilidad se pagan por fuera de la caja, así que no entran en la
cuenta. El efectivo cobrado incluye abonos y pedidos de otros días: esa plata sí
está en la caja aunque no sea venta de hoy. Las vueltas por devolver se quedan en
la caja de un día para otro, separadas de la base (`_vueltas_pendientes`).

Una compra repartida sale de la caja completa el día de la compra si fue de la
base; sus porciones solo cambian el gasto de cada día (ver `GastoPorDia`). Con eso:
    quedó libre = ventas − gastos del día
y el origen del gasto no cambia ese resultado.

Vueltas entregadas al cobrar: al cobrar en efectivo se puede anotar con qué billete
pagó el cliente; queda en las observaciones del pago como «Recibió $50.000 · vueltas
$18.000» (`nota_recibido`). El pago se registra por su valor neto.

Cada negocio (restaurante y comidas rápidas, ver `negocios.py`) tiene su propio
cierre y su efectivo. Un cierre se puede actualizar cuando se quiera, por ejemplo
si alguien pidió después de cerrar. En los días antes de `INICIO_CIERRE_NUEVO` no
existía el origen del gasto: todo gasto en efectivo cuenta como salido de la caja.
"""
import re
import unicodedata
from datetime import date
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, DecimalField, Exists, F, OuterRef, Q, Sum, Value
from django.db.models.functions import Coalesce

from apps.gastos.models import Gasto, GastoPorDia
from apps.pedidos.models import Pedido

from .models import CierreCaja, MetodoPago, MovimientoCuenta, Pago, SaldoAFavor
from .negocios import RESTAURANTE, de_negocio

CERO = Decimal("0")
# Primer día con el cierre nuevo. Los anteriores quedan como se guardaron.
INICIO_CIERRE_NUEVO = date(2026, 11, 6)
NOMBRES_EFECTIVO = {"efectivo", "cash", "contado"}


def _normalizar(texto: str) -> str:
    sin_tildes = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode()
    return " ".join(sin_tildes.lower().split())


def es_metodo_efectivo(nombre: str) -> bool:
    """¿Este método de pago es plata en mano (la que se cuenta en la caja)?"""
    return _normalizar(nombre) in NOMBRES_EFECTIVO


NOMBRES_TRANSFERENCIA = {"transferencia", "transferencias", "transferencia bancaria"}
# Las transferencias de otros bancos llegan a la cuenta Nequi del restaurante:
# lo que debe verse en la app de Nequi es Nequi + Transferencia.
CUENTA_DE_TRANSFERENCIAS = "nequi"


def es_metodo_transferencia(nombre: str) -> bool:
    return _normalizar(nombre) in NOMBRES_TRANSFERENCIA


def marcar_cuenta_nequi(metodos):
    """Filas `{nombre, total, ...}` por medio (cierre o reportes): marca la de
    Transferencia con `llega_a_nequi` y pone en la de Nequi `transferencias`
    y `en_cuenta` (Nequi + Transferencia). Devuelve `en_cuenta`, o None si no
    hay un medio Nequi (ahí las transferencias se quedan como están).
    En el cierre cada fila trae `neto` (lo recibido menos los gastos pagados
    por ese medio): `en_cuenta` usa ese neto, que es lo que queda en la app."""
    nequi = [m for m in metodos if _normalizar(m["nombre"]) == CUENTA_DE_TRANSFERENCIAS]
    transferencias = sum(
        (m["total"] for m in metodos if es_metodo_transferencia(m["nombre"])), CERO
    )
    for m in metodos:
        m["llega_a_nequi"] = bool(nequi) and es_metodo_transferencia(m["nombre"])
    if not nequi:
        return None
    en_cuenta = sum(
        (m.get("neto", m["total"]) for m in metodos
         if m in nequi or es_metodo_transferencia(m["nombre"])),
        CERO,
    )
    for m in nequi:
        m["transferencias"] = transferencias
        m["en_cuenta"] = en_cuenta
    return en_cuenta


def repartir_gastos(metodos, filas_gastos):
    """Resta a cada medio los gastos que se pagaron por él.

    `filas_gastos` = `{metodo_pago_id, metodo_pago__nombre, n, total}` (id None
    = gasto de antes de guardar el medio). Pone en cada fila de `metodos`
    `gastos` y `neto` (= recibido − gastos), agrega la fila de un medio que
    solo tuvo gastos, y devuelve `(sin_medio_total, sin_medio_n)`."""
    por_id = {m["id"]: m for m in metodos}
    for m in metodos:
        m["gastos"] = CERO
    sin_medio, sin_medio_n = CERO, 0
    for f in filas_gastos:
        valor = f["total"] or CERO
        if f["metodo_pago_id"] is None:
            sin_medio += valor
            sin_medio_n += f["n"]
            continue
        m = por_id.get(f["metodo_pago_id"])
        if m is None:
            m = {
                "id": f["metodo_pago_id"], "nombre": f["metodo_pago__nombre"], "pedidos": CERO,
                "abonos": CERO, "n": 0, "total": CERO, "gastos": CERO,
                "es_efectivo": es_metodo_efectivo(f["metodo_pago__nombre"]),
            }
            metodos.append(m)
            por_id[m["id"]] = m
        m["gastos"] += valor
    for m in metodos:
        m["neto"] = m["total"] - m["gastos"]
    return sin_medio, sin_medio_n


def _fila_medio(filas, medio_id, nombre):
    return filas.setdefault(medio_id, {
        "nombre": nombre or "",
        "sin_medio": medio_id is None,
        "es_efectivo": es_metodo_efectivo(nombre or ""),
        "entro": CERO,
        "sin_pagar": CERO,
        "transferencias": CERO,
    })


def cuadrar_ventas(*, pedidos, pagos, cargos):
    """Dónde quedó lo vendido en el día. Función pura.

    `pedidos`: `{pk, total, metodo_pago_id, metodo_pago__nombre}` sin cancelados.
    `pagos`: `{pedido_id, metodo_pago_id, metodo_pago__nombre, total}`, los que
    entraron ese día por esos pedidos. `cargos`: `{pedido_id: valor}` pasado a
    cuenta ese día. Lo que falta se le anota al medio acordado en el pedido.
    Si el pedido trae `partes` (pago dividido), lo que falta se reparte entre ellas.
    Devuelve `(filas, a_cuenta, sin_pagar)`, con una fila por medio."""
    filas, pagado, pagado_por_medio = {}, {}, {}
    for f in pagos:
        valor = f["total"] or CERO
        _fila_medio(filas, f["metodo_pago_id"], f["metodo_pago__nombre"])["entro"] += valor
        pagado[f["pedido_id"]] = pagado.get(f["pedido_id"], CERO) + valor
        clave = (f["pedido_id"], f["metodo_pago_id"])
        pagado_por_medio[clave] = pagado_por_medio.get(clave, CERO) + valor
    a_cuenta = sin_pagar = CERO
    for p in pedidos:
        cargo = cargos.get(p["pk"], CERO)
        a_cuenta += cargo
        falta = max(p["total"] - pagado.get(p["pk"], CERO) - cargo, CERO)
        if falta:
            sin_pagar += falta
            for medio_id, nombre, parte in _reparto_de_lo_que_falta(p, falta, pagado_por_medio):
                _fila_medio(filas, medio_id, nombre)["sin_pagar"] += parte
    return _juntar_en_nequi(list(filas.values())), a_cuenta, sin_pagar


def _reparto_de_lo_que_falta(pedido, falta, pagado_por_medio):
    """A cada parte le toca lo acordado menos lo que ya entró por ese medio. Si sobra
    (pagó de más por otro medio, por ejemplo), va al medio del pedido."""
    reparto, resta = [], falta
    for medio_id, nombre, acordado in pedido.get("partes") or []:
        ya_entro = pagado_por_medio.get((pedido["pk"], medio_id), CERO)
        valor = min(max(acordado - ya_entro, CERO), resta)
        if valor:
            reparto.append((medio_id, nombre, valor))
            resta -= valor
    if resta:
        reparto.append((pedido["metodo_pago_id"], pedido["metodo_pago__nombre"], resta))
    return reparto


def _juntar_en_nequi(filas):
    """Toda transferencia llega a la cuenta Nequi: van en la misma fila, con
    `transferencias` para ver cuánto fue. Agrega `debio` a cada fila."""
    transferencias = [f for f in filas if es_metodo_transferencia(f["nombre"])]
    resto = [f for f in filas if not es_metodo_transferencia(f["nombre"])]
    if transferencias:
        nequi = next((f for f in resto if _normalizar(f["nombre"]) == CUENTA_DE_TRANSFERENCIAS), None)
        if nequi is None:
            nequi = {
                "nombre": "Nequi", "sin_medio": False, "es_efectivo": False,
                "entro": CERO, "sin_pagar": CERO, "transferencias": CERO,
            }
            resto.append(nequi)
        for f in transferencias:
            nequi["entro"] += f["entro"]
            nequi["sin_pagar"] += f["sin_pagar"]
            nequi["transferencias"] += f["entro"] + f["sin_pagar"]
    for f in resto:
        f["debio"] = f["entro"] + f["sin_pagar"]
    resto.sort(key=lambda f: (-f["debio"], f["nombre"]))
    return resto


def ids_metodos_efectivo():
    """Ids de los métodos activos que son efectivo (para mostrar «Recibió»)."""
    return [
        m.pk
        for m in MetodoPago.objects.filter(estado=MetodoPago.Estado.ACTIVO)
        if es_metodo_efectivo(m.nombre)
    ]


def agrupar_por_metodo(filas):
    """Filas `{metodo_pago_id, metodo_pago__nombre, tipo, n, total}` (una por
    método y tipo de pago) → una fila por método con lo cobrado por pedidos,
    los abonos a cuenta y el total, de mayor a menor."""
    por_metodo = {}
    for f in filas:
        m = por_metodo.setdefault(f["metodo_pago_id"], {
            "id": f["metodo_pago_id"],
            "nombre": f["metodo_pago__nombre"],
            "pedidos": CERO,
            "abonos": CERO,
            "n": 0,
        })
        valor = f["total"] or CERO
        if f["tipo"] == Pago.Tipo.PAGO_PEDIDO:
            m["pedidos"] += valor
        else:
            m["abonos"] += valor
        m["n"] += f["n"]
    metodos = list(por_metodo.values())
    for m in metodos:
        m["total"] = m["pedidos"] + m["abonos"]
        m["es_efectivo"] = es_metodo_efectivo(m["nombre"])
    metodos.sort(key=lambda m: (-m["total"], m["nombre"]))
    return metodos


def _pedidos_por_cobrar(pedidos_dia):
    """Pedidos del día con saldo pendiente cuyo faltante NO se pasó a la
    cuenta del cliente (o sea, plata que todavía hay que recibir)."""
    pagado = Coalesce(
        Sum("pagos__valor", filter=Q(pagos__tipo=Pago.Tipo.PAGO_PEDIDO)),
        Value(CERO),
        output_field=DecimalField(max_digits=12, decimal_places=2),
    )
    pasado_a_cuenta = MovimientoCuenta.objects.filter(
        pedido=OuterRef("pk"), tipo_movimiento=MovimientoCuenta.TipoMovimiento.CARGO
    )
    qs = (
        pedidos_dia.exclude(estado=Pedido.Estado.CANCELADO)
        .annotate(pagado=pagado, a_cuenta=Exists(pasado_a_cuenta))
        .filter(a_cuenta=False, total__gt=F("pagado"))
        .select_related("cliente", "metodo_pago")
        .order_by("fecha")
    )
    pedidos = list(qs)
    for p in pedidos:
        p.saldo = p.total - p.pagado
    return pedidos


def _pesos(valor) -> str:
    return "$" + f"{int(Decimal(valor)):,}".replace(",", ".")


def _a_decimal(texto):
    try:
        return Decimal(texto.replace(".", ""))
    except (InvalidOperation, AttributeError):
        return None


_RE_RECIBIDO = re.compile(r"Recibió \$([\d.]+) · vueltas \$([\d.]+)")
_RE_PAGA_CON = re.compile(r"Paga con \$([\d.]+)")
_RE_NOTA_BILLETE = re.compile(r" ?💵[^\n]*")


def nota_recibido(*, recibido, valor) -> str:
    """Texto que se guarda en las observaciones del pago en efectivo."""
    return f"Recibió {_pesos(recibido)} · vueltas {_pesos(recibido - valor)}"


def leer_recibido(observaciones):
    """(recibido, vueltas) anotados en las observaciones de un pago, o None."""
    m = _RE_RECIBIDO.search(observaciones or "")
    if not m:
        return None
    recibido, vueltas = _a_decimal(m.group(1)), _a_decimal(m.group(2))
    if recibido is None or vueltas is None:
        return None
    return recibido, vueltas


def billete_de_pedido(pedido):
    """Billete que el cliente dijo que tiene («Paga con $50.000», lo anota el
    bot en la nota del pedido) para precargar el campo «Recibió»."""
    m = _RE_PAGA_CON.search(getattr(pedido, "observaciones", "") or "")
    return _a_decimal(m.group(1)) if m else None


def nota_billete_pedido(billete, total) -> str:
    """Línea de la nota del pedido, que ven la cocina y el domicilio."""
    if billete < total:
        return f"💵 Dijo que paga con {_pesos(billete)}, pero el total es {_pesos(total)}: confirmar."
    if billete == total:
        return f"💵 Paga con {_pesos(billete)} exacto (sin vueltas)."
    return f"💵 Paga con {_pesos(billete)} → llevar {_pesos(billete - total)} de vueltas."


def nota_con_billete(observaciones, billete, total) -> str:
    """La nota del pedido con la línea del billete (reemplaza la anterior)."""
    resto = _RE_NOTA_BILLETE.sub("", observaciones or "").strip()
    nota = nota_billete_pedido(billete, total)
    return f"{resto}\n{nota}" if resto else nota


# Pago dividido («💳 Paga $17.000 por Nequi y $1.000 por Efectivo.»): va en la nota,
# como el billete. El pago real sigue siendo cada `Pago` que se registre.
_RE_PAGO_DIVIDIDO = re.compile(r"\s*💳 Paga (\$[\d.]+) por (.+?) y (\$[\d.]+) por (.+?)\.(?=\s|$)")


def nota_pago_dividido(partes) -> str:
    """`partes` = `[(nombre del medio, valor), ...]`."""
    (nombre_a, valor_a), (nombre_b, valor_b) = partes
    return f"💳 Paga {_pesos(valor_a)} por {nombre_a} y {_pesos(valor_b)} por {nombre_b}."


def leer_pago_dividido(observaciones):
    """`[(nombre del medio, valor), ...]` si el pedido se paga por dos medios; si no, None."""
    m = _RE_PAGO_DIVIDIDO.search(observaciones or "")
    if not m:
        return None
    entero = lambda texto: Decimal(re.sub(r"\D", "", texto))
    return [(m[2], entero(m[1])), (m[4], entero(m[3]))]


def quitar_notas_de_pago(observaciones) -> str:
    """La nota sin las líneas del billete ni del pago dividido: al editar un pedido
    se vuelven a escribir con el total nuevo."""
    return _RE_NOTA_BILLETE.sub("", _RE_PAGO_DIVIDIDO.sub("", observaciones or "")).strip()


def nota_con_pago_dividido(observaciones, partes) -> str:
    """La nota con el pago dividido: reemplaza el anterior y el billete, que ya no aplica."""
    resto = _RE_NOTA_BILLETE.sub("", _RE_PAGO_DIVIDIDO.sub("", observaciones or "")).strip()
    nota = nota_pago_dividido(partes)
    return f"{resto}\n{nota}" if resto else nota


def observaciones_con_recibido(observaciones, *, metodo_pago, recibido, valor):
    """Añade «Recibió … · vueltas …» a las observaciones si el pago es en
    efectivo y se anotó el billete. Lanza ValidationError si el billete es
    menor que el valor cobrado."""
    observaciones = (observaciones or "").strip()
    if not recibido or not metodo_pago or not es_metodo_efectivo(metodo_pago.nombre):
        return observaciones
    if recibido < valor:
        raise ValidationError(
            "El billete recibido no puede ser menor que el valor del pago."
        )
    nota = nota_recibido(recibido=recibido, valor=valor)
    return f"{nota}. {observaciones}" if observaciones else nota


def debe_haber(*, base, gastos_base, efectivo, vueltas_pendientes):
    """Lo que debe haber en la caja al cerrar."""
    return base - gastos_base + efectivo + vueltas_pendientes


def calcular_cuadre(*, base, gastos_base, efectivo, vueltas_pendientes, contado):
    """Debe haber en caja y diferencia (positiva = sobra, negativa = falta)."""
    esperado = debe_haber(
        base=base, gastos_base=gastos_base, efectivo=efectivo, vueltas_pendientes=vueltas_pendientes
    )
    return esperado, contado - esperado


def es_cierre_anterior(dia) -> bool:
    """¿Este día es de antes del cierre nuevo? Sus gastos en efectivo salían de la caja."""
    return dia < INICIO_CIERRE_NUEVO


def _vueltas_del_dia(dia, ids_efectivo, negocio=RESTAURANTE):
    total, n = CERO, 0
    if not ids_efectivo:
        return total, n
    pagos = de_negocio(Pago.objects.filter(
        fecha__date=dia, metodo_pago_id__in=ids_efectivo, observaciones__contains="Recibió $"
    ), negocio).values_list("observaciones", flat=True)
    for obs in pagos:
        leido = leer_recibido(obs)
        if leido:
            total += leido[1]
            n += 1
    return total, n


# Nota del pago que se crea al descontar de un pedido lo que le debíamos al cliente.
NOTA_PAGO_CON_SALDO = "Saldo a favor del pedido #"


def _le_debemos_en_efectivo(dia, ids_efectivo, negocio=RESTAURANTE):
    """El movimiento de las vueltas en el día, para explicarlo en la pantalla:
    (lo que quedamos debiendo ese día, lo que se le pagó ese día). El cuadre usa
    `_vueltas_pendientes`, que ya lo incluye."""
    if not ids_efectivo:
        return CERO, CERO
    en_efectivo = SaldoAFavor.objects.filter(metodo_pago_id__in=ids_efectivo).exclude(
        estado=SaldoAFavor.Estado.ANULADO
    )
    debidas = de_negocio(en_efectivo.filter(fecha__date=dia), negocio).aggregate(
        total=Sum("valor")
    )["total"] or CERO
    entregadas = de_negocio(en_efectivo.filter(entregado_en__date=dia), negocio).aggregate(
        total=Sum("entregado")
    )["total"] or CERO
    descontadas = de_negocio(Pago.objects.filter(
        fecha__date=dia, metodo_pago_id__in=ids_efectivo,
        observaciones__startswith=NOTA_PAGO_CON_SALDO,
    ), negocio).aggregate(total=Sum("valor"))["total"] or CERO
    return debidas, entregadas + descontadas


def _vueltas_pendientes(dia, ids_efectivo, negocio=RESTAURANTE):
    """Lo que debíamos en efectivo al terminar `dia`: sigue en la caja y no es
    ganancia. Se calcula por fechas para que un día pasado dé lo mismo de entonces.
    Descontarlo de otro pedido crea un pago en efectivo sin plata nueva: ese pago
    suma al cobrado y resta aquí, así que la cuenta de la caja no cambia."""
    if not ids_efectivo:
        return CERO
    en_efectivo = SaldoAFavor.objects.filter(metodo_pago_id__in=ids_efectivo).exclude(
        estado=SaldoAFavor.Estado.ANULADO
    )
    nacieron = de_negocio(en_efectivo.filter(fecha__date__lte=dia), negocio).aggregate(
        total=Sum("valor")
    )["total"] or CERO
    entregadas = de_negocio(en_efectivo.filter(entregado_en__date__lte=dia), negocio).aggregate(
        total=Sum("entregado")
    )["total"] or CERO
    descontadas = de_negocio(Pago.objects.filter(
        fecha__date__lte=dia, metodo_pago_id__in=ids_efectivo,
        observaciones__startswith=NOTA_PAGO_CON_SALDO,
    ), negocio).aggregate(total=Sum("valor"))["total"] or CERO
    return max(nacieron - entregadas - descontadas, CERO)


def _anotar_partes_de_pago(pedidos):
    """Pone las `partes` del pago dividido. Si cambiaron el nombre del medio, ese
    pedido queda con su medio de siempre."""
    leidas = {p["pk"]: leer_pago_dividido(p["observaciones"]) for p in pedidos}
    if not any(leidas.values()):
        return
    ids = {_normalizar(nombre): pk for pk, nombre in MetodoPago.objects.values_list("id", "nombre")}
    for p in pedidos:
        partes = [
            (ids[_normalizar(nombre)], nombre, valor)
            for nombre, valor in leidas[p["pk"]] or []
            if _normalizar(nombre) in ids
        ]
        if len(partes) == 2:
            p["partes"] = partes


def _ventas_del_dia(pedidos_dia, dia):
    """Consultas de `cuadrar_ventas`."""
    pedidos = list(
        pedidos_dia.exclude(estado=Pedido.Estado.CANCELADO).order_by()
        .values("pk", "total", "metodo_pago_id", "metodo_pago__nombre", "observaciones")
    )
    _anotar_partes_de_pago(pedidos)
    ids = [p["pk"] for p in pedidos]
    pagos = (
        Pago.objects.filter(fecha__date=dia, tipo=Pago.Tipo.PAGO_PEDIDO, pedido_id__in=ids)
        .order_by()
        .values("pedido_id", "metodo_pago_id", "metodo_pago__nombre")
        .annotate(total=Sum("valor"))
    )
    cargos = dict(
        MovimientoCuenta.objects.filter(
            fecha__date=dia, tipo_movimiento=MovimientoCuenta.TipoMovimiento.CARGO, pedido_id__in=ids,
        ).order_by().values_list("pedido_id").annotate(total=Sum("valor"))
    )
    return cuadrar_ventas(pedidos=pedidos, pagos=pagos, cargos=cargos)


def resumen_caja(dia, negocio=RESTAURANTE):
    """Todo lo que la pantalla de cierre necesita para ese negocio en el día `dia`."""
    pagos_dia = de_negocio(Pago.objects.filter(fecha__date=dia), negocio)
    metodos = agrupar_por_metodo(
        pagos_dia.values("metodo_pago_id", "metodo_pago__nombre", "tipo")
        .annotate(n=Count("pk"), total=Sum("valor"))
    )
    # También los medios de efectivo inactivos que tuvieron pagos ese día.
    ids_efectivo = sorted(
        {m["id"] for m in metodos if m["es_efectivo"]} | set(ids_metodos_efectivo())
    )
    marcar_cuenta_nequi(metodos)
    vueltas, n_vueltas = _vueltas_del_dia(dia, ids_efectivo, negocio)
    debidas_hoy, pagadas_hoy = _le_debemos_en_efectivo(dia, ids_efectivo, negocio)

    pedidos_dia = de_negocio(Pedido.objects.filter(fecha__date=dia), negocio, "pk")
    conteo = pedidos_dia.aggregate(
        n=Count("pk", filter=~Q(estado=Pedido.Estado.CANCELADO)),
        entregados=Count("pk", filter=Q(estado=Pedido.Estado.ENTREGADO)),
        cancelados=Count("pk", filter=Q(estado=Pedido.Estado.CANCELADO)),
        vendido=Sum("total", filter=~Q(estado=Pedido.Estado.CANCELADO)),
    )
    por_cobrar = _pedidos_por_cobrar(pedidos_dia)
    filas_ventas, a_cuenta, sin_pagar = _ventas_del_dia(pedidos_dia, dia)
    fila_efectivo = next(
        (f for f in filas_ventas if f["es_efectivo"]),
        {"entro": CERO, "sin_pagar": CERO, "debio": CERO},
    )
    entro_ventas = sum((f["entro"] for f in filas_ventas), CERO)

    # El gasto del día, con las porciones de las compras repartidas.
    gastos = GastoPorDia.objects.filter(dia=dia, negocio=negocio).aggregate(
        n=Count("gasto_id", distinct=True),
        total=Sum("valor"),
        repartidos=Sum("valor", filter=Q(gasto__cubre_desde__isnull=False)),
    )
    # Lo que salió de la caja: la compra completa, el día en que se hizo.
    sale_de_la_caja = Q(origen=Gasto.Origen.BASE)
    if es_cierre_anterior(dia):
        sale_de_la_caja = Q(metodo_pago_id__in=ids_efectivo) | Q(metodo_pago__isnull=True)
    de_la_base = list(
        Gasto.objects.filter(sale_de_la_caja, fecha__date=dia, negocio=negocio)
        .order_by("fecha").values("pk", "concepto", "valor")
    )

    total_ingresos = sum((m["total"] for m in metodos), CERO)
    total_pedidos = sum((m["pedidos"] for m in metodos), CERO)
    efectivo = sum((m["total"] for m in metodos if m["es_efectivo"]), CERO)
    gastos_total = gastos["total"] or CERO
    return {
        "metodos": metodos,
        "total_ingresos": total_ingresos,
        "total_pedidos": total_pedidos,
        "total_abonos": sum((m["abonos"] for m in metodos), CERO),
        "efectivo": efectivo,
        "vueltas": vueltas,
        "vueltas_n": n_vueltas,
        "billetes": efectivo + vueltas,
        "debidas_hoy": debidas_hoy,
        "pagadas_hoy": pagadas_hoy,
        "pedidos_n": conteo["n"],
        "pedidos_entregados": conteo["entregados"],
        "pedidos_cancelados": conteo["cancelados"],
        "vendido": conteo["vendido"] or CERO,
        "por_cobrar": por_cobrar,
        "por_cobrar_total": sum((p.saldo for p in por_cobrar), CERO),
        # Cuadre de ventas.
        "medio_efectivo": fila_efectivo,
        "medios": [f for f in filas_ventas if not f["es_efectivo"] and not f["sin_medio"]],
        # Pedidos sin medio: se sabe con qué pagaron cuando se registra el pago.
        "sin_medio": next((f for f in filas_ventas if f["sin_medio"]), None),
        "filas_ventas": filas_ventas,
        "entro_ventas": entro_ventas,
        "a_cuenta": a_cuenta,
        "sin_pagar": sin_pagar,
        # Plata que entró hoy y no es venta de hoy (abonos, pedidos de otros días).
        "otros_cobros": total_ingresos - entro_ventas,
        "efectivo_otros": efectivo - fila_efectivo["entro"],
        "pagos_digitales": list(
            pagos_dia.exclude(metodo_pago_id__in=ids_efectivo)
            .select_related("cliente", "metodo_pago").order_by("metodo_pago__nombre", "fecha")
        ),
        # Cuadre del efectivo.
        "gastos_base": sum((g["valor"] for g in de_la_base), CERO),
        "gastos_base_lista": de_la_base,
        "vueltas_pendientes": _vueltas_pendientes(dia, ids_efectivo, negocio),
        # Gastos y lo que quedó libre: ventas − gastos, como en Reportes.
        "gastos_n": gastos["n"],
        "gastos_total": gastos_total,
        "gastos_repartidos": gastos["repartidos"] or CERO,
        "quedo_libre": total_pedidos - gastos_total,
    }


# --------------------------------------------------------------------------- #
#  Cierre guardado                                                             #
# --------------------------------------------------------------------------- #
def detalle_ventas(filas):
    """Dónde quedó lo vendido por medio, en forma guardable (JSON)."""
    return [
        {"nombre": f["nombre"] or "Sin medio acordado", "es_efectivo": f["es_efectivo"],
         "debio": str(f["debio"]), "entro": str(f["entro"]), "sin_pagar": str(f["sin_pagar"]),
         "transferencias": str(f["transferencias"])}
        for f in filas
    ]


def cierre_desactualizado(cierre, caja) -> bool:
    """¿Cambió algo que afecta el cuadre después de guardar el cierre? Los
    cierres de antes del corte no guardaron gastos de la base ni vueltas, así que
    en ellos solo se comparan los cobros."""
    if cierre.efectivo != caja["efectivo"] or cierre.total_ingresos != caja["total_ingresos"]:
        return True
    if cierre.metodo == CierreCaja.Metodo.ANTERIOR:
        return False
    return (
        cierre.gastos_base != caja["gastos_base"]
        or cierre.vueltas_pendientes != caja["vueltas_pendientes"]
    )


def base_sugerida(dia, negocio=RESTAURANTE):
    """Base inicial propuesta: la que dejó este negocio en su último cierre."""
    anterior = CierreCaja.objects.filter(fecha__lt=dia, negocio=negocio).order_by("-fecha").first()
    return anterior.deja_base if anterior else None


def resumen_mes(dia, negocio=RESTAURANTE):
    """Cierres guardados del mes de `dia`: cuántos y la suma de faltantes/sobrantes."""
    qs = CierreCaja.objects.filter(fecha__year=dia.year, fecha__month=dia.month, negocio=negocio)
    r = qs.aggregate(
        n=Count("pk"),
        faltantes=Sum("diferencia", filter=Q(diferencia__lt=0)),
        sobrantes=Sum("diferencia", filter=Q(diferencia__gt=0)),
        ingresos=Sum("total_ingresos"),
    )
    faltantes = r["faltantes"] or CERO
    sobrantes = r["sobrantes"] or CERO
    return {
        "n": r["n"],
        "faltantes": -faltantes,
        "sobrantes": sobrantes,
        "neto": faltantes + sobrantes,
        "ingresos": r["ingresos"] or CERO,
    }


@transaction.atomic
def guardar_cierre(*, dia, base, contado, deja_base=CERO, observaciones="", usuario=None,
                   negocio=RESTAURANTE):
    """Guarda (o actualiza) el cierre de caja de ese negocio en `dia`.

    Lo cobrado, los gastos y las vueltas se recalculan aquí desde los pagos y
    gastos del día: no se confía en lo que muestre la página.
    """
    if dia > date.today():
        raise ValidationError("No se puede cerrar la caja de un día que no ha llegado.")
    for nombre, valor in (
        ("Base inicial", base),
        ("Efectivo contado", contado),
        ("Base para mañana", deja_base),
    ):
        if valor is None or valor < 0:
            raise ValidationError(f"{nombre}: no puede ser un valor negativo.")
    if deja_base > contado:
        raise ValidationError("La base para mañana no puede ser mayor que el efectivo contado.")

    caja = resumen_caja(dia, negocio)
    esperado, diferencia = calcular_cuadre(
        base=base, gastos_base=caja["gastos_base"], efectivo=caja["efectivo"],
        vueltas_pendientes=caja["vueltas_pendientes"], contado=contado,
    )
    # Bloquea el cierre del día si ya existe (dos personas guardando a la vez).
    previo = CierreCaja.objects.select_for_update().filter(fecha=dia, negocio=negocio).first()
    forzado = {}
    if previo is not None and previo.forzado:
        # El corte sigue cuadrado; la diferencia real se conserva aparte.
        forzado = {"diferencia_original": diferencia}
        esperado, diferencia = contado, CERO
    anterior = es_cierre_anterior(dia)
    cierre, _ = CierreCaja.objects.update_or_create(
        fecha=dia,
        negocio=negocio,
        defaults={
            **forzado,
            "metodo": CierreCaja.Metodo.ANTERIOR if anterior else CierreCaja.Metodo.NUEVO,
            "gastos_efectivo": caja["gastos_base"] if anterior else CERO,
            "base": base,
            "efectivo": caja["efectivo"],
            "vueltas": caja["vueltas"],
            "vendido": caja["vendido"],
            "a_cuenta": caja["a_cuenta"],
            "sin_pagar": caja["sin_pagar"],
            "otros_cobros": caja["otros_cobros"],
            "gastos_base": caja["gastos_base"],
            "vueltas_pendientes": caja["vueltas_pendientes"],
            "esperado": esperado,
            "contado": contado,
            "diferencia": diferencia,
            "deja_base": deja_base,
            "total_ingresos": caja["total_ingresos"],
            "detalle": detalle_ventas(caja["filas_ventas"]),
            "observaciones": (observaciones or "").strip(),
            "usuario": usuario,
        },
    )
    return cierre


NOTA_CUADRE_FORZADO = "Cuadre forzado para empezar el cierre nuevo."


@transaction.atomic
def forzar_cuadre(*, dia, negocio=RESTAURANTE, contado=None, base=None, deja_base=None):
    """Da por cuadrado un día anterior al cierre nuevo. La diferencia queda en
    cero y la real se conserva en `diferencia_original`: no se pierde.

    Si ese día se cerró, se conserva lo contado. Si no, hay que indicar `contado`.
    Volver a correrlo no cambia un cierre ya forzado. Devuelve `(cierre, cambio)`."""
    if not es_cierre_anterior(dia):
        raise ValidationError("Solo se fuerzan días anteriores al cierre nuevo.")
    cierre = CierreCaja.objects.select_for_update().filter(fecha=dia, negocio=negocio).first()
    if cierre is not None and cierre.forzado:
        return cierre, False
    if cierre is None:
        if contado is None:
            raise ValidationError("Ese día no tiene cierre: indica cuánto efectivo se contó.")
        cierre = CierreCaja(fecha=dia, negocio=negocio, contado=contado, diferencia=CERO)
        cierre.base = (base_sugerida(dia, negocio) or CERO) if base is None else base
        cierre.deja_base = cierre.base if deja_base is None else deja_base
        caja = resumen_caja(dia, negocio)
        cierre.efectivo = caja["efectivo"]
        cierre.total_ingresos = caja["total_ingresos"]
    nota = cierre.observaciones.strip()
    cierre.metodo = CierreCaja.Metodo.ANTERIOR
    cierre.forzado = True
    cierre.diferencia_original = cierre.diferencia
    cierre.diferencia = CERO
    cierre.esperado = cierre.contado
    cierre.observaciones = f"{nota} {NOTA_CUADRE_FORZADO}".strip()
    cierre.save()
    return cierre, True
