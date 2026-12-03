from datetime import date, datetime, time, timedelta
from decimal import ROUND_DOWN

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.pagos import negocios
from apps.pagos.caja import es_metodo_efectivo

from .categorias import CATEGORIAS_FIJAS, NOMBRES_FIJOS
from .models import CategoriaGasto, Gasto, GastoPorcion

# Evita que un error al escribir la fecha genere cientos de porciones.
MAX_DIAS_REPARTO = 62
_ORIGENES = frozenset(Gasto.Origen.values)
_ORIGEN_BASE = Gasto.Origen.BASE


def asegurar_categorias_fijas():
    """Crea las categorías fijas que falten (ver `categorias.py`). Devuelve cuántas creó."""
    creadas = 0
    for nombre, descripcion in CATEGORIAS_FIJAS:
        _cat, nueva = CategoriaGasto.objects.get_or_create(
            nombre=nombre, defaults={"descripcion": descripcion}
        )
        creadas += int(nueva)
    return creadas


def crear_categoria_gasto(*, nombre, descripcion=""):
    nombre = nombre.strip()
    if not nombre:
        raise ValidationError("El nombre de la categoría de gasto es obligatorio.")
    if nombre.lower() not in {n.lower() for n in NOMBRES_FIJOS}:
        raise ValidationError(
            "Las categorías de gasto son fijas (%s). Usa «Otros» y escribe el detalle en el concepto."
            % ", ".join(NOMBRES_FIJOS)
        )
    if CategoriaGasto.objects.filter(nombre__iexact=nombre).exists():
        raise ValidationError(f"Ya existe una categoría de gasto llamada «{nombre}».")
    return CategoriaGasto.objects.create(nombre=nombre, descripcion=descripcion)


def editar_categoria_gasto(*, categoria_gasto, nombre, descripcion=""):
    nombre = nombre.strip()
    if not nombre:
        raise ValidationError("El nombre de la categoría de gasto es obligatorio.")
    if categoria_gasto.nombre in NOMBRES_FIJOS and nombre != categoria_gasto.nombre:
        raise ValidationError("Las categorías fijas no se renombran; solo se edita su descripción.")
    if (
        CategoriaGasto.objects.filter(nombre__iexact=nombre)
        .exclude(pk=categoria_gasto.pk)
        .exists()
    ):
        raise ValidationError(f"Ya existe otra categoría de gasto llamada «{nombre}».")
    categoria_gasto.nombre = nombre
    categoria_gasto.descripcion = descripcion
    categoria_gasto.save(update_fields=["nombre", "descripcion"])
    return categoria_gasto


def _a_datetime(fecha):
    """Convierte un `date` del formulario en un datetime al mediodía local
    (evita saltos de día por zona horaria)."""
    if fecha is None:
        return None
    dt = datetime.combine(fecha, time(12, 0))
    if settings.USE_TZ:
        return timezone.make_aware(dt, timezone.get_current_timezone())
    return dt


def _validar_negocio(negocio):
    if negocio not in {clave for clave, _nombre in negocios.OPCIONES}:
        raise ValidationError("Elige de qué negocio es el gasto.")


def _validar_origen(origen, metodo_pago):
    """Lo que sale de la base es efectivo de la caja: no puede pagarse por Nequi."""
    if origen not in _ORIGENES:
        raise ValidationError("Indica de dónde salió la plata del gasto.")
    if origen == _ORIGEN_BASE and not (metodo_pago and es_metodo_efectivo(metodo_pago.nombre)):
        raise ValidationError("Un gasto sacado de la base tiene que estar pagado en efectivo.")


def _validar_rango(cubre_desde, cubre_hasta, fecha):
    """El rango es opcional, pero va completo. Puede incluir días anteriores a
    la compra (por ejemplo, un gasto que se registra o se paga después)."""
    if (cubre_desde is None) != (cubre_hasta is None):
        raise ValidationError("Indica desde y hasta qué día cubre la compra.")


def repartir_valor(valor, desde, hasta):
    """[(día, valor)] de una compra repartida, en pesos enteros. El último día
    se lleva lo que sobra de la división, para que la suma dé exacto."""
    if hasta < desde:
        raise ValidationError("La fecha final no puede ser anterior a la inicial.")
    dias = (hasta - desde).days + 1
    if dias > MAX_DIAS_REPARTO:
        raise ValidationError(f"Una compra puede cubrir máximo {MAX_DIAS_REPARTO} días.")
    parte = (valor / dias).to_integral_value(rounding=ROUND_DOWN)
    if parte < 1:
        raise ValidationError("El valor es muy pequeño para repartirlo entre tantos días.")
    porciones = [(desde + timedelta(days=i), parte) for i in range(dias - 1)]
    porciones.append((hasta, valor - parte * (dias - 1)))
    return porciones


def _regenerar_porciones(gasto):
    """Deja las porciones iguales a la compra. Una compra que se cruza con otra
    no se toca: ese día suma las dos porciones."""
    GastoPorcion.objects.filter(gasto=gasto).delete()
    if gasto.es_repartido:
        GastoPorcion.objects.bulk_create([
            GastoPorcion(gasto=gasto, fecha=dia, valor=parte)
            for dia, parte in repartir_valor(gasto.valor, gasto.cubre_desde, gasto.cubre_hasta)
        ])


def registrar_gasto(
    *, categoria_gasto, usuario, concepto, valor, fecha=None, observaciones="",
    metodo_pago=None, negocio=negocios.RESTAURANTE, origen=Gasto.Origen.UTILIDAD,
    cubre_desde=None, cubre_hasta=None,
):
    """`metodo_pago`: por dónde se pagó (efectivo, Nequi…). `negocio`: de quién
    es el gasto, para llevar aparte las cuentas de comidas rápidas. `origen`: de
    dónde salió la plata; solo lo que sale de la base cambia el conteo de la caja.
    Con `cubre_desde` y `cubre_hasta`, el valor se reparte entre esos días."""
    _validar_negocio(negocio)
    concepto = concepto.strip()
    if not concepto:
        raise ValidationError("El concepto del gasto es obligatorio.")
    if valor is None or valor <= 0:
        raise ValidationError("El valor del gasto debe ser mayor a cero.")
    _validar_origen(origen, metodo_pago)
    _validar_rango(cubre_desde, cubre_hasta, fecha or date.today())

    datos = dict(
        categoria_gasto=categoria_gasto,
        usuario=usuario,
        concepto=concepto,
        valor=valor,
        observaciones=observaciones,
        metodo_pago=metodo_pago,
        negocio=negocio,
        origen=origen,
        cubre_desde=cubre_desde,
        cubre_hasta=cubre_hasta,
    )
    fecha_dt = _a_datetime(fecha)
    if fecha_dt is not None:
        datos["fecha"] = fecha_dt
    if cubre_desde is None:
        return Gasto.objects.create(**datos)
    with transaction.atomic():
        gasto = Gasto.objects.create(**datos)
        _regenerar_porciones(gasto)
    return gasto


def editar_gasto(
    *, gasto, categoria_gasto, concepto, valor, fecha=None, observaciones="",
    metodo_pago=None, negocio=negocios.RESTAURANTE, origen=Gasto.Origen.UTILIDAD,
    cubre_desde=None, cubre_hasta=None,
):
    _validar_negocio(negocio)
    concepto = concepto.strip()
    if not concepto:
        raise ValidationError("El concepto del gasto es obligatorio.")
    if valor is None or valor <= 0:
        raise ValidationError("El valor del gasto debe ser mayor a cero.")
    _validar_origen(origen, metodo_pago)
    _validar_rango(cubre_desde, cubre_hasta, fecha or gasto.fecha.date())

    tenia_porciones = gasto.cubre_desde is not None
    gasto.categoria_gasto = categoria_gasto
    gasto.concepto = concepto
    gasto.valor = valor
    gasto.observaciones = observaciones
    gasto.metodo_pago = metodo_pago
    gasto.negocio = negocio
    gasto.origen = origen
    gasto.cubre_desde = cubre_desde
    gasto.cubre_hasta = cubre_hasta
    campos = [
        "categoria_gasto", "concepto", "valor", "observaciones", "metodo_pago", "negocio",
        "origen", "cubre_desde", "cubre_hasta",
    ]
    fecha_dt = _a_datetime(fecha)
    if fecha_dt is not None:
        gasto.fecha = fecha_dt
        campos.append("fecha")
    if not tenia_porciones and cubre_desde is None:
        gasto.save(update_fields=campos)
        return gasto
    with transaction.atomic():
        gasto.save(update_fields=campos)
        _regenerar_porciones(gasto)
    return gasto
