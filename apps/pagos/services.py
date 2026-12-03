from datetime import date

from django.core.exceptions import ValidationError
from django.db import transaction

from apps.clientes.models import Cliente
from apps.pedidos.models import Pedido
from apps.pedidos.services import (
    crear_abono,
    crear_cargo,
    saldo_pedido,
    tiene_conversion_a_cuenta,
)

from .models import MetodoPago, MovimientoCuenta, Pago


@transaction.atomic
def registrar_pago_pedido(*, pedido, metodo_pago, valor, observaciones=""):
    """
    Admite varios pagos parciales con distinto método sobre el mismo pedido.
    La suma de pagos nunca puede superar pedido.total (sin regla explícita de
    devolución/cambio, eso queda fuera de alcance de este servicio).
    """
    if valor <= 0:
        raise ValidationError("El valor del pago debe ser mayor a cero.")

    pedido = Pedido.objects.select_for_update().get(pk=pedido.pk)
    if pedido.estado == Pedido.Estado.CANCELADO:
        raise ValidationError("No se puede registrar un pago para un pedido cancelado.")

    if tiene_conversion_a_cuenta(pedido):
        raise ValidationError(
            "El faltante de este pedido ya se trasladó a la cuenta del cliente; "
            "registra el pago como abono a cuenta, no como pago de pedido."
        )

    pendiente = saldo_pedido(pedido)
    if valor > pendiente:
        raise ValidationError(
            f"El pago (${valor}) supera el saldo pendiente del pedido (${pendiente})."
        )

    cliente = Cliente.objects.select_for_update().get(pk=pedido.cliente_id)

    return Pago.objects.create(
        pedido=pedido,
        cliente=cliente,
        metodo_pago=metodo_pago,
        valor=valor,
        tipo=Pago.Tipo.PAGO_PEDIDO,
        observaciones=observaciones,
    )


@transaction.atomic
def registrar_abono_cuenta(*, cliente, metodo_pago, valor, observaciones="", avisar_cliente=True):
    """`avisar_cliente`: al quedar guardado, el bot le escribe al cliente
    cuánto abonó y cuánto saldo le queda. False cuando quien llama ya le
    avisa con su propio mensaje (pagos reportados por WhatsApp)."""
    if valor <= 0:
        raise ValidationError("El valor del abono debe ser mayor a cero.")

    cliente = Cliente.objects.select_for_update().get(pk=cliente.pk)
    if not cliente.cuenta_acumulada_activa:
        raise ValidationError("El cliente no tiene una cuenta acumulada activa.")
    if valor > cliente.saldo_pendiente:
        raise ValidationError(
            f"El abono (${valor}) supera el saldo pendiente del cliente (${cliente.saldo_pendiente})."
        )

    pago = Pago.objects.create(
        pedido=None,
        cliente=cliente,
        metodo_pago=metodo_pago,
        valor=valor,
        tipo=Pago.Tipo.ABONO_CUENTA,
        observaciones=observaciones,
    )

    crear_abono(cliente=cliente, valor=valor, pedido=None, pago=pago, observaciones=observaciones)

    if avisar_cliente:
        cliente_id = cliente.pk
        transaction.on_commit(lambda: _avisar_abono_por_whatsapp(cliente_id, valor))
    return pago


def _avisar_abono_por_whatsapp(cliente_id, valor):
    # Import diferido: apps.whatsapp_bot.services importa este módulo.
    from apps.whatsapp_bot.services import avisar_abono_registrado

    avisar_abono_registrado(cliente_id=cliente_id, valor=valor)


# El saldo inicial es un cargo sin pedido ni pago; se reconoce por este prefijo
# en las observaciones del movimiento.
PREFIJO_SALDO_INICIAL = "Saldo inicial"


def saldos_iniciales():
    """Cargos de saldo inicial ya registrados (para listarlos y no repetirlos)."""
    return MovimientoCuenta.objects.filter(
        tipo_movimiento=MovimientoCuenta.TipoMovimiento.CARGO,
        pedido__isnull=True,
        pago__isnull=True,
        observaciones__startswith=PREFIJO_SALDO_INICIAL,
    )


@transaction.atomic
def registrar_saldo_inicial(*, cliente, valor, fecha_corte, observaciones=""):
    """
    Pasa a ZeraGest lo que un cliente ya debía antes de usar el sistema (la
    cuenta que se llevaba en Excel). Se registra como un único CARGO sin pedido,
    así saldo_pendiente y movimiento_cuenta siguen cuadrando. Un error se
    corrige con un abono de ajuste, nunca borrando el cargo.
    """
    if valor <= 0:
        raise ValidationError("El saldo inicial debe ser mayor a cero.")
    if fecha_corte > date.today():
        raise ValidationError("La fecha de corte no puede ser futura.")

    cliente = Cliente.objects.select_for_update().get(pk=cliente.pk)
    if cliente.estado != Cliente.Estado.ACTIVO:
        raise ValidationError("El cliente no está activo.")
    if not cliente.cuenta_acumulada_activa:
        raise ValidationError("El cliente no tiene una cuenta acumulada activa.")
    if saldos_iniciales().filter(cliente=cliente).exists():
        raise ValidationError(
            "Este cliente ya tiene un saldo inicial cargado. "
            "Si quedó mal, corrígelo con un abono de ajuste."
        )

    texto = f"{PREFIJO_SALDO_INICIAL} del Excel al {fecha_corte:%d/%m/%Y}"
    if observaciones:
        texto = f"{texto} · {observaciones}"
    crear_cargo(cliente=cliente, pedido=None, valor=valor, observaciones=texto)
    return saldos_iniciales().filter(cliente=cliente).latest("fecha")


def crear_metodo_pago(*, nombre):
    nombre = nombre.strip()
    if not nombre:
        raise ValidationError("El nombre del método de pago es obligatorio.")
    if MetodoPago.objects.filter(nombre__iexact=nombre).exists():
        raise ValidationError(f"Ya existe un método de pago llamado «{nombre}».")
    return MetodoPago.objects.create(nombre=nombre)


def desactivar_metodo_pago(metodo_pago: MetodoPago):
    metodo_pago.estado = MetodoPago.Estado.INACTIVO
    metodo_pago.save(update_fields=["estado"])
    return metodo_pago


def reactivar_metodo_pago(metodo_pago: MetodoPago):
    metodo_pago.estado = MetodoPago.Estado.ACTIVO
    metodo_pago.save(update_fields=["estado"])
    return metodo_pago
