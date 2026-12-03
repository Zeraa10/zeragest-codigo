"""
Consultas de solo lectura para el panel principal y la sección Reportes.

Agregaciones simples con el ORM (SELECT parametrizado) y, para la cartera por
cobrar, la vista PostgreSQL `vista_clientes_saldo_pendiente`. No escribe nada.
"""
from datetime import date, time, timedelta
from decimal import Decimal

from django.db import connection
from django.db.models import Count, Q, Sum
from django.utils.translation import gettext_lazy as _

from apps.clientes.models import Cliente
from apps.gastos.models import GastoPorDia
from apps.pagos.caja import (
    _pedidos_por_cobrar,
    agrupar_por_metodo,
    marcar_cuenta_nequi,
    repartir_gastos,
)
from apps.pagos.models import CierreCaja, MovimientoCuenta, Pago
from apps.pagos.negocios import (
    CLAVE_FRANJA_RAPIDAS,
    RAPIDAS,
    RESTAURANTE,
    de_negocio,
    periodo_fin_de_semana,
)
from apps.pedidos.models import DetallePedido, Pedido

from . import historico

CERO = Decimal("0")


def resumen_panel():
    hoy = date.today()

    ventas_hoy = Pago.objects.filter(
        tipo=Pago.Tipo.PAGO_PEDIDO, fecha__date=hoy
    ).aggregate(s=Sum("valor"))["s"] or CERO
    ventas_hoy += historico.total_ventas(hoy, hoy)

    # Por día: de una compra repartida solo cuenta la parte que le toca a hoy.
    gastos_hoy = GastoPorDia.objects.filter(dia=hoy).aggregate(s=Sum("valor"))["s"] or CERO
    gastos_hoy += historico.total_gastos(hoy, hoy)

    saldo_total = Cliente.objects.aggregate(s=Sum("saldo_pendiente"))["s"] or CERO

    # Serie de ventas de los últimos 7 días (incluido hoy)
    inicio = hoy - timedelta(days=6)
    por_dia = {
        row["fecha__date"]: row["total"]
        for row in (
            Pago.objects.filter(tipo=Pago.Tipo.PAGO_PEDIDO, fecha__date__gte=inicio)
            .values("fecha__date")
            .annotate(total=Sum("valor"))
        )
    }
    hist = historico.ventas_por_dia(inicio, hoy)
    serie = [
        {"fecha": f, "total": por_dia.get(f, CERO) + hist.get(f, CERO)}
        for f in (inicio + timedelta(days=i) for i in range(7))
    ]

    conteo_estados = {
        row["estado"]: row["n"]
        for row in Pedido.objects.values("estado").annotate(n=Count("id"))
    }
    estados_pedido = [
        {"clave": valor, "etiqueta": etiqueta, "n": conteo_estados.get(valor, 0)}
        for valor, etiqueta in Pedido.Estado.choices
    ]

    return {
        "pedidos_hoy": Pedido.objects.filter(fecha__date=hoy).count(),
        "vendidos_hoy": vendidos_por_franja(desde=hoy, hasta=hoy),
        "ventas_hoy": ventas_hoy,
        "gastos_hoy": gastos_hoy,
        "saldo_total": saldo_total,
        "clientes_con_saldo": Cliente.objects.filter(saldo_pendiente__gt=0).count(),
        "estados_pedido": estados_pedido,
        "ultimos_pedidos": list(
            Pedido.objects.select_related("cliente").order_by("-fecha")[:6]
        ),
        "grafico_ventas": {
            "labels": [d["fecha"].strftime("%d/%m") for d in serie],
            "valores": [float(d["total"]) for d in serie],
        },
    }


# --------------------------------------------------------------------------- #
#  Franjas (desayuno, almuerzo, comidas rápidas) — por la HORA del pedido      #
# --------------------------------------------------------------------------- #
# Un pedido pertenece a la franja en cuyo horario se hizo, con las mismas
# franjas que usa el bot de WhatsApp. Las «complementarias» (helados, que se
# venden todo el día) no cuentan: se superponen a las demás. Si dos franjas se
# solapan gana la de menor `orden`, igual que en el bot. Lo que cae fuera de
# todo horario va a FUERA_DE_HORARIO.
FUERA_DE_HORARIO = "fuera"


def franjas_reporte():
    """Las franjas con horario propio. Las complementarias (helados) no cuentan, salvo
    comidas rápidas: es un plato principal aunque se venda junto con lo demás."""
    from apps.whatsapp_bot.models import Franja

    return list(
        Franja.objects.filter(Q(complementaria=False) | Q(clave=CLAVE_FRANJA_RAPIDAS), activa=True)
        .order_by("orden", "hora_inicio")
    )


def _fin(franja):
    """Hora de cierre para los reportes: si algunos días cierra más tarde
    (comidas rápidas vie–dom), la más tardía, para no dejar ventas afuera."""
    return getattr(franja, "hora_fin_mas_tarde", None) or franja.hora_fin


def _en_horario(hora, franja):
    """¿`hora` cae en [inicio, fin) de la franja? Contempla cruzar medianoche."""
    fin = _fin(franja)
    if franja.hora_inicio > fin:
        return hora >= franja.hora_inicio or hora < fin
    return franja.hora_inicio <= hora < fin


def franja_de_hora(hora, franjas):
    """Clave de la primera franja (ya ordenada) que contiene la hora."""
    for f in franjas:
        if _en_horario(hora, f):
            return f.clave
    return FUERA_DE_HORARIO


def _q_horario(franja, campo):
    """El mismo `_en_horario`, pero como filtro de la base sobre `campo`."""
    hora = f"{campo}__time"
    fin = _fin(franja)
    if franja.hora_inicio > fin:
        return Q(**{f"{hora}__gte": franja.hora_inicio}) | Q(**{f"{hora}__lt": fin})
    return Q(**{f"{hora}__gte": franja.hora_inicio, f"{hora}__lt": fin})


def q_franja(clave, franjas, campo="fecha"):
    """Filtro para quedarse con lo hecho en la franja `clave` (según la hora de
    `campo`). Sin clave devuelve un Q vacío (no filtra)."""
    if not clave:
        return Q()
    anteriores = Q(pk__in=[])  # nada
    for f in franjas:
        actual = _q_horario(f, campo)
        if f.clave == clave:
            return actual & ~anteriores
        anteriores |= actual
    if clave == FUERA_DE_HORARIO:
        return ~anteriores
    return Q(pk__in=[])  # clave desconocida: nada


def opciones_franja(franjas):
    """[(clave, nombre)] para los filtros, con «Fuera de horario» al final."""
    return [(f.clave, f.nombre) for f in franjas] + [(FUERA_DE_HORARIO, _("Fuera de horario"))]


def _del_restaurante(consulta, campo="pedido_id"):
    """Esta sección es del restaurante: las comidas rápidas de viernes a domingo
    y festivos tienen su propio reporte (`reporte_comidas_rapidas`)."""
    return de_negocio(consulta, RESTAURANTE, campo)


def _gastos_restaurante(**filtro):
    """Por día: una compra repartida cuenta en los días que cubre, no el de la compra."""
    return GastoPorDia.objects.filter(negocio=RESTAURANTE, **filtro)


def ventas_por_franja(*, desde, hasta, franjas):
    """Ventas (pagos de pedido), pedidos entregados y ticket por franja.

    Clasifica en Python con `franja_de_hora` (una consulta por tabla): son
    pocas filas por período y así la regla vive en un solo sitio probado.
    """
    filas = {
        clave: {"clave": clave, "nombre": nombre, "ventas": CERO, "pedidos": 0, "total_pedidos": CERO}
        for clave, nombre in opciones_franja(franjas)
    }
    for fecha, valor in _del_restaurante(Pago.objects.filter(
        tipo=Pago.Tipo.PAGO_PEDIDO, fecha__date__range=(desde, hasta), pedido__isnull=False
    )).values_list("pedido__fecha", "valor"):
        filas[franja_de_hora(fecha.time(), franjas)]["ventas"] += valor
    for fecha, total in _del_restaurante(Pedido.objects.filter(
        estado=Pedido.Estado.ENTREGADO, fecha__date__range=(desde, hasta)
    ), "pk").values_list("fecha", "total"):
        fila = filas[franja_de_hora(fecha.time(), franjas)]
        fila["pedidos"] += 1
        fila["total_pedidos"] += total

    datos = []
    for f in filas.values():
        # «Fuera de horario» solo aparece si de verdad hubo algo.
        if f["clave"] == FUERA_DE_HORARIO and not (f["ventas"] or f["pedidos"]):
            continue
        f["ticket"] = (f["total_pedidos"] / f["pedidos"]) if f["pedidos"] else CERO
        datos.append(f)
    return _con_porcentaje(datos, "ventas")


def agrupar_vendidos(filas, franjas, *, de_toda_franja=frozenset(), por_franja=None, sopas=None):
    """Unidades y pedidos por franja; `filas` = (pedido_id, fecha_pedido,
    producto_id, cantidad). No cuentan los productos de `de_toda_franja` (helados)
    ni los de `por_franja[clave]` (adicionales de esa franja, que en otra pueden ser
    el plato principal). Los de `sopas[clave]` se suman aparte: una sopa sola no es
    un almuerzo. «Fuera de horario» solo sale si hubo algo. Función pura."""
    por_franja = por_franja or {}
    sopas = sopas or {}
    datos = {
        clave: {"clave": clave, "nombre": nombre, "unidades": 0, "sopas": 0, "pedidos": set()}
        for clave, nombre in opciones_franja(franjas)
    }
    for pedido_id, fecha, producto_id, cantidad in filas:
        clave = franja_de_hora(fecha.time(), franjas)
        if producto_id in de_toda_franja or producto_id in por_franja.get(clave, ()):
            continue
        if producto_id in sopas.get(clave, ()):
            datos[clave]["sopas"] += cantidad
            continue
        datos[clave]["unidades"] += cantidad
        datos[clave]["pedidos"].add(pedido_id)
    return [
        {**f, "pedidos": len(f["pedidos"])}
        for f in datos.values()
        if f["clave"] != FUERA_DE_HORARIO or f["unidades"]
    ]


def _productos_especiales(desde, hasta):
    """Los de la categoría «Especiales» y los que salieron de especial en el período."""
    from apps.productos.models import Producto
    from apps.whatsapp_bot.models import MenuDia
    from apps.whatsapp_bot.services import CATEGORIA_ESPECIALES

    ids = set(
        Producto.objects.filter(categoria__nombre__iexact=CATEGORIA_ESPECIALES)
        .values_list("pk", flat=True)
    )
    for menu in MenuDia.objects.filter(fecha__range=(desde, hasta)):
        ids |= {e["producto_id"] for e in menu.especiales_limpios if e.get("producto_id")}
    return ids


def _reglas_de_conteo(franjas, desde, hasta):
    """`(por_franja, sopas)` de `agrupar_vendidos`, por clave de franja. En una franja
    de menú, las bandejas y los especiales son almuerzos aunque estén marcados como
    adicionales, y las sopas van aparte. El resto de adicionales no cuenta."""
    from apps.whatsapp_bot.models import Franja, ItemMenu
    from apps.whatsapp_bot.services import _es_sopa
    from apps.whatsapp_bot.texto import normalizar

    por_franja, sopas, de_menu = {}, {}, set()
    for clave, tipo, nombre, producto_id, adicional in ItemMenu.objects.filter(
        producto_id__isnull=False, franja__in=franjas
    ).values_list("franja__clave", "franja__tipo", "nombre", "producto_id", "adicional"):
        es_de_menu = tipo == Franja.Tipo.MENU
        if es_de_menu and _es_sopa(nombre):
            sopas.setdefault(clave, set()).add(producto_id)
        elif adicional and not (es_de_menu and "bandeja" in normalizar(nombre)):
            por_franja.setdefault(clave, set()).add(producto_id)
            if es_de_menu:
                de_menu.add(clave)
    if de_menu:
        especiales = _productos_especiales(desde, hasta)
        for clave in de_menu:
            por_franja[clave] -= especiales
    return por_franja, sopas


def vendidos_por_franja(*, desde, hasta, franjas=None):
    """Cuántos almuerzos, desayunos o comidas rápidas se vendieron. Incluye las
    comidas rápidas de viernes a domingo: es un conteo de platos, sin dinero, así
    que no se mezcla con los totales de cada negocio. El histórico de Excel no
    trae productos ni hora, por eso no cuenta."""
    from apps.whatsapp_bot.models import ItemMenu

    franjas = franjas_reporte() if franjas is None else franjas
    de_toda_franja = set(
        ItemMenu.objects.filter(franja__complementaria=True, producto_id__isnull=False)
        .exclude(franja__clave=CLAVE_FRANJA_RAPIDAS)
        .values_list("producto_id", flat=True)
    )
    por_franja, sopas = _reglas_de_conteo(franjas, desde, hasta)
    filas = DetallePedido.objects.filter(
        pedido__fecha__date__range=(desde, hasta)
    ).exclude(pedido__estado=Pedido.Estado.CANCELADO).values_list(
        "pedido_id", "pedido__fecha", "producto_id", "cantidad"
    )
    return agrupar_vendidos(filas, franjas, de_toda_franja=de_toda_franja, por_franja=por_franja, sopas=sopas)


def agrupar_top_por_franja(filas, franjas, *, limite=5):
    """`filas` = (fecha_pedido, producto, cantidad, subtotal). Devuelve, por
    franja (en el orden de las opciones), sus `limite` productos con más
    unidades. Las franjas sin ventas no se incluyen. Función pura."""
    por_franja = {clave: {} for clave, _n in opciones_franja(franjas)}
    for fecha, nombre, cantidad, subtotal in filas:
        productos = por_franja[franja_de_hora(fecha.time(), franjas)]
        p = productos.setdefault(nombre, {"nombre": nombre, "unidades": 0, "total": CERO})
        p["unidades"] += cantidad
        p["total"] += subtotal
    bloques = []
    for clave, nombre in opciones_franja(franjas):
        top = sorted(por_franja[clave].values(), key=lambda p: (-p["unidades"], p["nombre"]))[:limite]
        if top:
            bloques.append({"clave": clave, "nombre": nombre, "productos": _con_porcentaje(top, "unidades")})
    return bloques


def top_por_franja(*, desde, hasta, franjas, limite=5):
    """Productos más vendidos en cada franja (pedidos entregados del período)."""
    filas = _del_restaurante(DetallePedido.objects.filter(
        pedido__estado=Pedido.Estado.ENTREGADO, pedido__fecha__date__range=(desde, hasta)
    )).values_list("pedido__fecha", "producto__nombre", "cantidad", "subtotal")
    return agrupar_top_por_franja(filas, franjas, limite=limite)


# --------------------------------------------------------------------------- #
#  Sección Reportes — todo por rango de fechas [desde, hasta] (fechas date)    #
#  `filtro` (opcional) = q_franja(...) sobre la fecha del PEDIDO: se aplica   #
#  solo a lo que viene de pedidos; gastos y abonos no tienen franja.          #
# --------------------------------------------------------------------------- #
def _con_porcentaje(filas, clave):
    """Añade `pct` a cada fila: su valor relativo al mayor de la lista (0-100).

    Sirve para dibujar las barras de los desgloses sin calcular nada en la
    plantilla.
    """
    tope = max((f[clave] for f in filas), default=0) or 0
    for f in filas:
        f["pct"] = round(float(f[clave]) / float(tope) * 100, 1) if tope else 0
    return filas


def filtro_franja(clave, franjas):
    """Lo que reciben las consultas en `filtro`: una función campo → Q, para
    que cada una lo aplique sobre su propia fecha de pedido (`fecha` en
    Pedido, `pedido__fecha` en Pago y DetallePedido). None = sin filtro."""
    if not clave:
        return None
    return lambda campo: q_franja(clave, franjas, campo=campo)


def _q(filtro, campo):
    return filtro(campo) if filtro else Q()


def reporte_financiero(*, desde, hasta, filtro=None):
    """KPIs del período: ingresos, gastos, utilidad y pedidos entregados."""
    rango = (desde, hasta)
    pagos = _del_restaurante(Pago.objects.filter(fecha__date__range=rango))
    ventas = (
        pagos.filter(_q(filtro, "pedido__fecha"), tipo=Pago.Tipo.PAGO_PEDIDO)
        .aggregate(s=Sum("valor"))["s"] or CERO
    )
    abonos = pagos.filter(tipo=Pago.Tipo.ABONO_CUENTA).aggregate(s=Sum("valor"))["s"] or CERO
    gastos = (
        _gastos_restaurante(dia__range=rango).aggregate(s=Sum("valor"))["s"]
        or CERO
    )
    # Histórico cargado desde Excel: no tiene hora, así que con franja no cuenta.
    ventas_hist = historico.total_ventas(desde, hasta) if not filtro else CERO
    gastos_hist = historico.total_gastos(desde, hasta)
    ventas += ventas_hist
    gastos += gastos_hist

    entregados = _del_restaurante(Pedido.objects.filter(
        _q(filtro, "fecha"), estado=Pedido.Estado.ENTREGADO, fecha__date__range=rango
    ), "pk")
    num_entregados = entregados.count()
    total_entregados = entregados.aggregate(s=Sum("total"))["s"] or CERO
    ticket = (total_entregados / num_entregados) if num_entregados else CERO

    return {
        "ventas": ventas,
        "abonos": abonos,
        "ingresos_total": ventas + abonos,
        "gastos": gastos,
        "utilidad": ventas - gastos,
        "num_entregados": num_entregados,
        "total_entregados": total_entregados,
        "ticket_promedio": ticket,
        "ventas_historicas": ventas_hist,
        "gastos_historicos": gastos_hist,
    }


def serie_ventas_diarias(*, desde, hasta):
    """Datos para el gráfico: total de pagos de pedido por día del período."""
    por_dia = {
        row["fecha__date"]: row["total"]
        for row in (
            _del_restaurante(Pago.objects.filter(
                tipo=Pago.Tipo.PAGO_PEDIDO, fecha__date__range=(desde, hasta)
            ))
            .values("fecha__date")
            .annotate(total=Sum("valor"))
        )
    }
    hist = historico.ventas_por_dia(desde, hasta)
    dias = max((hasta - desde).days + 1, 1)
    serie = [
        {"fecha": f, "total": por_dia.get(f, CERO) + hist.get(f, CERO)}
        for f in (desde + timedelta(days=i) for i in range(dias))
    ]
    return {
        "labels": [d["fecha"].strftime("%d/%m") for d in serie],
        "valores": [float(d["total"]) for d in serie],
    }


def _ventas_gastos_por_dia(desde, hasta, filtro=None):
    """Lista por día del rango: ventas (pagos de pedido), gastos, utilidad y margen %."""
    rango = (desde, hasta)
    ventas_dia = {
        r["fecha__date"]: (r["t"] or CERO)
        for r in (
            _del_restaurante(Pago.objects.filter(
                _q(filtro, "pedido__fecha"), tipo=Pago.Tipo.PAGO_PEDIDO, fecha__date__range=rango
            ))
            .values("fecha__date")
            .annotate(t=Sum("valor"))
        )
    }
    gastos_dia = {
        r["dia"]: (r["t"] or CERO)
        for r in (
            _gastos_restaurante(dia__range=rango)
            .values("dia")
            .annotate(t=Sum("valor"))
        )
    }
    hist_v = historico.ventas_por_dia(desde, hasta) if not filtro else {}
    hist_g = historico.gastos_por_dia(desde, hasta)
    dias = max((hasta - desde).days + 1, 1)
    filas = []
    for i in range(dias):
        f = desde + timedelta(days=i)
        v = ventas_dia.get(f, CERO) + hist_v.get(f, CERO)
        g = gastos_dia.get(f, CERO) + hist_g.get(f, CERO)
        util = v - g
        filas.append(
            {
                "fecha": f,
                "ventas": v,
                "gastos": g,
                "utilidad": util,
                "margen": round(float(util / v * 100), 1) if v else 0.0,
            }
        )
    return filas


def serie_ventas_vs_gastos(*, desde, hasta, filtro=None):
    """Datos para el gráfico de barras agrupadas ventas vs gastos por día."""
    filas = _ventas_gastos_por_dia(desde, hasta, filtro)
    return {
        "labels": [f["fecha"].strftime("%d/%m") for f in filas],
        "ventas": [float(f["ventas"]) for f in filas],
        "gastos": [float(f["gastos"]) for f in filas],
    }


def detalle_diario(*, desde, hasta, filtro=None):
    """Tabla "Detalle día a día" con totales del período."""
    filas = _ventas_gastos_por_dia(desde, hasta, filtro)
    tot_v = sum((f["ventas"] for f in filas), CERO)
    tot_g = sum((f["gastos"] for f in filas), CERO)
    return {
        "filas": filas,
        "total_ventas": tot_v,
        "total_gastos": tot_g,
        "total_utilidad": tot_v - tot_g,
        "margen_total": round(float((tot_v - tot_g) / tot_v * 100), 1) if tot_v else 0.0,
    }


def resumen_barras(fin):
    """Anchos 0-100 para las barras del panel "Resumen del período".

    Relativas a la mayor magnitud (normalmente las ventas) para que la
    lectura visual sea comparable.
    """
    base = max(fin["ventas"], fin["gastos"], fin["utilidad"], CERO) or CERO
    pct = lambda x: round(float(max(x, CERO) / base * 100), 1) if base else 0.0
    return {
        "ventas": pct(fin["ventas"]),
        "gastos": pct(fin["gastos"]),
        "utilidad": pct(fin["utilidad"]),
    }


def ventas_por_origen(*, desde, hasta, filtro=None):
    etiquetas = dict(Pedido.Origen.choices)
    filas = (
        _del_restaurante(Pago.objects.filter(
            _q(filtro, "pedido__fecha"),
            tipo=Pago.Tipo.PAGO_PEDIDO,
            fecha__date__range=(desde, hasta),
            pedido__isnull=False,
        ))
        .values("pedido__origen")
        .annotate(total=Sum("valor"), n=Count("id"))
        .order_by("-total")
    )
    datos = [
        {
            "clave": f["pedido__origen"],
            "nombre": etiquetas.get(f["pedido__origen"], f["pedido__origen"]),
            "total": f["total"] or CERO,
            "n": f["n"],
        }
        for f in filas
    ]
    hist = historico.total_ventas(desde, hasta) if not filtro else CERO
    if hist:
        datos.append({"clave": "historico", "nombre": _("Histórico (Excel)"), "total": hist, "n": 0})
        datos.sort(key=lambda d: -d["total"])
    return _con_porcentaje(datos, "total")


def ingresos_por_metodo(*, desde, hasta, filtro=None):
    pagos = _del_restaurante(Pago.objects.filter(fecha__date__range=(desde, hasta)))
    if filtro:
        # Con franja solo cuentan los pagos de pedido: un abono a cuenta no
        # tiene hora de pedido.
        pagos = pagos.filter(filtro("pedido__fecha"), tipo=Pago.Tipo.PAGO_PEDIDO)
    filas = (
        pagos.values("metodo_pago__nombre")
        .annotate(total=Sum("valor"), n=Count("id"))
        .order_by("-total")
    )
    datos = [
        {"nombre": f["metodo_pago__nombre"], "total": f["total"] or CERO, "n": f["n"]}
        for f in filas
    ]
    if not filtro:
        datos = _sumar_historico(datos, historico.ventas_por_metodo(desde, hasta))
    marcar_cuenta_nequi(datos)
    return _con_porcentaje(datos, "total")


def gastos_por_categoria(*, desde, hasta):
    filas = (
        _gastos_restaurante(dia__range=(desde, hasta))
        .values("categoria_gasto__nombre")
        .annotate(total=Sum("valor"), n=Count("gasto_id", distinct=True))
        .order_by("-total")
    )
    datos = [
        {"nombre": f["categoria_gasto__nombre"], "total": f["total"] or CERO, "n": f["n"]}
        for f in filas
    ]
    datos = _sumar_historico(datos, historico.gastos_por_categoria(desde, hasta))
    return _con_porcentaje(datos, "total")


def filas_por_dia(*, desde, hasta, pedidos, recibido, gastos, cierres):
    """Tabla «Día a día»: solo los días con movimiento o con cierre. Función pura."""
    filas = []
    for i in range((hasta - desde).days + 1):
        dia = desde + timedelta(days=i)
        fila = {
            "fecha": dia, "pedidos": pedidos.get(dia, 0), "recibido": recibido.get(dia, CERO),
            "gastos": gastos.get(dia, CERO), "cierre": cierres.get(dia),
        }
        if fila["pedidos"] or fila["recibido"] or fila["gastos"] or fila["cierre"]:
            fila["queda"] = fila["recibido"] - fila["gastos"]
            filas.append(fila)
    return filas


def agrupar_por_hora(filas):
    """`filas` = (hora 0-23, pedidos). En orden de servicio: el día arranca a las
    6 a. m., para que lo de pasada la medianoche quede al final. Función pura."""
    ordenadas = sorted(filas, key=lambda f: (f[0] - 6) % 24)
    return _con_porcentaje([{"hora": time(h), "pedidos": n} for h, n in ordenadas], "pedidos")


def comparar_con_anterior(*, recibido, anterior, terminado):
    """Frente al fin de semana anterior. Sin datos de ese fin de semana no hay con
    qué comparar; y si este sigue en curso no se saca la diferencia, porque un
    viernes contra un fin de semana completo siempre daría pérdida."""
    if not anterior:
        return None
    diferencia = recibido - anterior if terminado else None
    return {
        "recibido": anterior,
        "diferencia": diferencia,
        "diferencia_abs": abs(diferencia) if terminado else None,
    }


def _frente_al_fin_de_semana_anterior(desde, hasta, recibido):
    """Solo si se está viendo un fin de semana exacto: con otras fechas no hay un
    período equivalente. Se busca por `hasta` porque `desde` puede ser un jueves
    festivo, que `periodo_fin_de_semana` tomaría como del fin de semana pasado."""
    if periodo_fin_de_semana(hasta) != (desde, hasta):
        return None
    rango = periodo_fin_de_semana(desde - timedelta(days=1))
    anterior = de_negocio(Pago.objects.filter(fecha__date__range=rango), RAPIDAS).aggregate(s=Sum("valor"))["s"]
    return comparar_con_anterior(recibido=recibido, anterior=anterior, terminado=hasta < date.today())


def reporte_comidas_rapidas(*, desde, hasta):
    """Lo que dejaron las comidas rápidas en el período: lo recibido menos los
    gastos marcados como comidas rápidas, por medio de pago y por día, más las
    estadísticas de venta. Productos, horas y origen cuentan los pedidos no
    cancelados, igual que «vendido», para que los números cuadren entre sí."""
    rango = (desde, hasta)
    pagos = de_negocio(Pago.objects.filter(fecha__date__range=rango), RAPIDAS)
    gastos = GastoPorDia.objects.filter(dia__range=rango, negocio=RAPIDAS)
    pedidos = de_negocio(Pedido.objects.filter(fecha__date__range=rango), RAPIDAS, "pk")
    activos = pedidos.exclude(estado=Pedido.Estado.CANCELADO)

    metodos = agrupar_por_metodo(
        pagos.values("metodo_pago_id", "metodo_pago__nombre", "tipo").annotate(n=Count("pk"), total=Sum("valor"))
    )
    sin_medio, _sin_medio_n = repartir_gastos(
        metodos,
        gastos.values("metodo_pago_id", "metodo_pago__nombre").annotate(n=Count("pk"), total=Sum("valor")),
    )
    marcar_cuenta_nequi(metodos)
    recibido = sum((m["total"] for m in metodos), CERO)
    total_gastos = gastos.aggregate(s=Sum("valor"))["s"] or CERO
    a_cuenta = de_negocio(MovimientoCuenta.objects.filter(
        pedido__fecha__date__range=rango,
        tipo_movimiento=MovimientoCuenta.TipoMovimiento.CARGO,
    ), RAPIDAS).aggregate(s=Sum("valor"))["s"] or CERO
    vendido = activos.aggregate(s=Sum("total"))["s"] or CERO
    pedidos_n = activos.count()
    queda = recibido - total_gastos

    etiquetas_origen = dict(Pedido.Origen.choices)
    productos = (
        DetallePedido.objects.filter(pedido__in=activos)
        .values("producto__nombre")
        .annotate(unidades=Sum("cantidad"), total=Sum("subtotal"))
        .order_by("-unidades", "producto__nombre")  # todos: se quiere ver lo vendido completo
    )
    por_hora = agrupar_por_hora(activos.values_list("fecha__hour").annotate(n=Count("pk")).order_by())
    dias = filas_por_dia(
        desde=desde, hasta=hasta,
        pedidos=dict(activos.values_list("fecha__date").annotate(n=Count("pk")).order_by()),
        recibido=dict(pagos.values_list("fecha__date").annotate(s=Sum("valor")).order_by()),
        gastos=dict(gastos.values_list("dia").annotate(s=Sum("valor")).order_by()),
        cierres={c.fecha: c for c in CierreCaja.objects.filter(fecha__range=rango, negocio=RAPIDAS)},
    )
    mejor_dia = max(dias, key=lambda d: d["recibido"], default=None)

    return {
        "recibido": recibido,
        "gastos": total_gastos,
        "gastos_n": gastos.values("gasto_id").distinct().count(),
        "queda": queda,
        "vendido": vendido,
        "pedidos_n": pedidos_n,
        "cancelados_n": pedidos.filter(estado=Pedido.Estado.CANCELADO).count(),
        "ticket_promedio": vendido / pedidos_n if pedidos_n else CERO,
        "margen": round(float(queda / recibido * 100), 1) if recibido else None,
        "anterior": _frente_al_fin_de_semana_anterior(desde, hasta, recibido),
        "mejor_dia": mejor_dia if mejor_dia and mejor_dia["recibido"] else None,
        "hora_pico": max(por_hora, key=lambda h: h["pedidos"], default=None),
        "por_hora": por_hora,
        "top_productos": _con_porcentaje(
            [
                {"nombre": f["producto__nombre"], "unidades": f["unidades"] or 0, "total": f["total"] or CERO}
                for f in productos
            ],
            "unidades",
        ),
        "por_origen": _con_porcentaje(
            [
                {"nombre": etiquetas_origen.get(f["origen"], f["origen"]), "n": f["n"], "total": f["total"] or CERO}
                for f in activos.values("origen").annotate(n=Count("pk"), total=Sum("total")).order_by("-total")
            ],
            "total",
        ),
        "por_cobrar": sum((p.saldo for p in _pedidos_por_cobrar(pedidos)), CERO),
        "a_cuenta": a_cuenta,
        "metodos": metodos,
        "gastos_sin_medio": sin_medio,
        "categorias": _con_porcentaje(
            [
                {"nombre": f["categoria_gasto__nombre"], "n": f["n"], "total": f["total"] or CERO}
                for f in gastos.values("categoria_gasto__nombre")
                .annotate(n=Count("gasto_id", distinct=True), total=Sum("valor"))
                .order_by("-total")
            ],
            "total",
        ),
        "dias": dias,
        "grafico": {
            "labels": [d["fecha"].strftime("%d/%m") for d in dias],
            "recibido": [float(d["recibido"]) for d in dias],
            "gastos": [float(d["gastos"]) for d in dias],
        },
    }


def _sumar_historico(datos, hist):
    """Une {nombre: total} del histórico a las filas reales, por nombre."""
    if not hist:
        return datos
    por_nombre = {d["nombre"]: d for d in datos}
    for nombre, total in hist.items():
        if nombre in por_nombre:
            por_nombre[nombre]["total"] += total
        else:
            por_nombre[nombre] = {"nombre": nombre, "total": total, "n": 0}
    return sorted(por_nombre.values(), key=lambda d: -d["total"])


def top_productos(*, desde, hasta, limite=8, filtro=None):
    """Productos más vendidos (unidades) en pedidos entregados del período."""
    filas = (
        _del_restaurante(DetallePedido.objects.filter(
            _q(filtro, "pedido__fecha"),
            pedido__estado=Pedido.Estado.ENTREGADO,
            pedido__fecha__date__range=(desde, hasta),
        ))
        .values("producto__nombre")
        .annotate(unidades=Sum("cantidad"), total=Sum("subtotal"))
        .order_by("-unidades")[:limite]
    )
    datos = [
        {
            "nombre": f["producto__nombre"],
            "unidades": f["unidades"] or 0,
            "total": f["total"] or CERO,
        }
        for f in filas
    ]
    return _con_porcentaje(datos, "unidades")


def clientes_con_saldo():
    """Cartera por cobrar (estado actual, sin rango de fechas).

    Consume la vista PostgreSQL `vista_clientes_saldo_pendiente` con un cursor
    parametrizado, tal como indica la arquitectura de `reportes`.
    """
    with connection.cursor() as cur:
        cur.execute(
            "SELECT cliente_id, nombre_o_referencia, telefono, saldo_pendiente, "
            "cuenta_acumulada_activa "
            "FROM vista_clientes_saldo_pendiente "
            "ORDER BY saldo_pendiente DESC, nombre_o_referencia"
        )
        columnas = [c[0] for c in cur.description]
        filas = [dict(zip(columnas, fila)) for fila in cur.fetchall()]

    total = sum((f["saldo_pendiente"] for f in filas), CERO)
    return {"filas": filas, "total": total}
