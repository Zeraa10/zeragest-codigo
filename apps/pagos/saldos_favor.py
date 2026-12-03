"""
Lo que le debemos a un cliente: vueltas que se nos olvidó llevar o plata que
pagó de más. Cada registro queda atado al pedido donde nació.

Se salda de dos formas: entregándole la plata, o descontándola de otro pedido
suyo. Descontar crea un pago normal en ese pedido, con el mismo medio por el que
entró la plata; así el pedido queda pagado y los reportes siguen cuadrando. Un
registro hecho por error se anula; no se borra.
"""
from datetime import datetime
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import DecimalField, ExpressionWrapper, F, Sum

from apps.pedidos.models import Pedido
from apps.pedidos.services import saldo_pedido

from .caja import NOTA_PAGO_CON_SALDO, billete_de_pedido, leer_recibido
from .models import MetodoPago, SaldoAFavor
from .services import registrar_pago_pedido

_PENDIENTE = ExpressionWrapper(
    F("valor") - F("usado"), output_field=DecimalField(max_digits=12, decimal_places=2)
)


def _pesos(valor) -> str:
    return "$" + f"{int(valor):,}".replace(",", ".")


def _anotar_historial(saldo, texto, usuario):
    quien = f" · {usuario.get_username()}" if usuario else ""
    linea = f"{datetime.now():%d/%m/%Y %H:%M} · {texto}{quien}"
    saldo.historial = f"{saldo.historial}\n{linea}".strip()


def _bloquear_pendiente(saldo):
    saldo = SaldoAFavor.objects.select_for_update().get(pk=saldo.pk)
    if saldo.estado != SaldoAFavor.Estado.PENDIENTE:
        raise ValidationError("Este registro ya está cerrado.")
    return saldo


@transaction.atomic
def anotar_saldo(*, pedido, tipo, valor, metodo_pago, nota="", usuario=None):
    if valor <= 0:
        raise ValidationError("El valor debe ser mayor a cero.")
    if tipo not in SaldoAFavor.Tipo.values:
        raise ValidationError("Indica si son vueltas o saldo a favor.")
    return SaldoAFavor.objects.create(
        pedido_id=pedido.pk,
        cliente_id=pedido.cliente_id,
        metodo_pago_id=metodo_pago.pk,
        tipo=tipo,
        valor=valor,
        nota=nota,
        creado_por=usuario,
    )


@transaction.atomic
def entregar_saldo(*, saldo, usuario=None):
    """Ya se le entregó al cliente todo lo que faltaba."""
    saldo = _bloquear_pendiente(saldo)
    _anotar_historial(saldo, f"Entregado al cliente: {_pesos(saldo.pendiente)}", usuario)
    saldo.entregado = saldo.pendiente
    saldo.entregado_en = datetime.now()
    saldo.usado = saldo.valor
    saldo.estado = SaldoAFavor.Estado.SALDADO
    saldo.save(update_fields=["usado", "entregado", "entregado_en", "estado", "historial"])
    return saldo


@transaction.atomic
def usar_saldo_en_pedido(*, saldo, pedido, usuario=None):
    """Descuenta lo pendiente de otro pedido del mismo cliente. Si el pedido
    vale menos, el resto sigue pendiente. Devuelve el pago creado."""
    saldo = _bloquear_pendiente(saldo)
    if pedido.cliente_id != saldo.cliente_id:
        raise ValidationError("Ese pedido es de otro cliente.")
    if pedido.pk == saldo.pedido_id:
        raise ValidationError("El saldo no se puede usar en el mismo pedido donde nació.")
    pedido = Pedido.objects.select_for_update().get(pk=pedido.pk)
    valor = min(saldo.pendiente, saldo_pedido(pedido))
    if valor <= 0:
        raise ValidationError("Ese pedido no tiene nada por pagar.")
    pago = registrar_pago_pedido(
        pedido=pedido,
        metodo_pago=MetodoPago.objects.get(pk=saldo.metodo_pago_id),
        valor=valor,
        observaciones=f"{NOTA_PAGO_CON_SALDO}{saldo.pedido_id}",
    )
    _anotar_historial(saldo, f"Descontado del pedido #{pedido.pk}: {_pesos(valor)}", usuario)
    saldo.usado += valor
    if saldo.pendiente <= 0:
        saldo.estado = SaldoAFavor.Estado.SALDADO
    saldo.save(update_fields=["usado", "estado", "historial"])
    return pago


@transaction.atomic
def anular_saldo(*, saldo, usuario=None):
    """Se anotó por error. Si ya se descontó una parte, no se puede anular."""
    saldo = _bloquear_pendiente(saldo)
    if saldo.usado > 0:
        raise ValidationError("Ya se descontó una parte de este saldo: no se puede anular.")
    _anotar_historial(saldo, "Anulado", usuario)
    saldo.estado = SaldoAFavor.Estado.ANULADO
    saldo.save(update_fields=["estado", "historial"])
    return saldo


def saldos_pendientes():
    return SaldoAFavor.objects.filter(estado=SaldoAFavor.Estado.PENDIENTE)


def total_pendiente(saldos=None) -> Decimal:
    saldos = saldos_pendientes() if saldos is None else saldos
    return saldos.aggregate(suma=Sum(_PENDIENTE))["suma"] or Decimal("0")


def pendientes_por_cliente(cliente_ids) -> dict:
    """{cliente_id: lo que le debemos}, solo de quienes tienen algo pendiente."""
    filas = (
        saldos_pendientes().filter(cliente_id__in=set(cliente_ids))
        .values("cliente_id").annotate(suma=Sum(_PENDIENTE)).order_by()
    )
    return {f["cliente_id"]: f["suma"] for f in filas}


def adjuntar_datos(saldos):
    """Pone `cliente` y `metodo` en cada registro (son referencias sin FK)."""
    from apps.clientes.models import Cliente

    saldos = list(saldos)
    clientes = Cliente.objects.in_bulk({s.cliente_id for s in saldos})
    metodos = MetodoPago.objects.in_bulk({s.metodo_pago_id for s in saldos})
    for s in saldos:
        s.cliente = clientes.get(s.cliente_id)
        s.metodo = metodos.get(s.metodo_pago_id)
    return saldos


def sugerencia_para_pedido(pedido) -> dict:
    """Lo que ya se sabe del pedido, para no volver a digitarlo: las vueltas
    anotadas al cobrar o el billete que dijo el cliente, y el medio de pago."""
    pago = pedido.pagos.order_by("-fecha").first()
    leido = leer_recibido(pago.observaciones) if pago else None
    billete = billete_de_pedido(pedido)
    valor = None
    if leido and leido[1] > 0:
        valor = leido[1]
    elif billete and billete > pedido.total:
        valor = billete - pedido.total
    return {
        "tipo": SaldoAFavor.Tipo.VUELTAS,
        "valor": valor,
        "metodo_pago": pago.metodo_pago_id if pago else pedido.metodo_pago_id,
    }
