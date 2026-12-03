"""
Saldos iniciales desde el Excel de cuentas: un libro con una hoja por cliente
(«719», «123 MADELENA»…). Cada hoja tiene uno o varios bloques de columnas
FECHA · VALOR · TOTAL (o SALDO), uno por mes; los abonos ya están restados en
el TOTAL. La deuda es el último TOTAL del bloque con la fecha más reciente.

Paso 1 `leer_saldos` arma la vista previa (va en la sesión). Paso 2
`cargar_saldos` crea los clientes que falten, activa su cuenta acumulada y
registra el saldo inicial de las hojas que la persona dejó marcadas.
"""
from datetime import date
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction

from apps.clientes.models import Cliente
from apps.clientes.services import activar_cuenta_acumulada, crear_cliente
from apps.reportes.historico import leer_xlsx, normalizar, parse_fecha

from .services import registrar_saldo_inicial, saldos_iniciales

TITULOS_SALDO = ("total", "saldo")


def _bloques(filas):
    """[(fila_encabezado, columna_fecha)] de cada bloque FECHA · VALOR · TOTAL."""
    bloques = []
    for n, valores in filas:
        for i, celda in enumerate(valores):
            if (normalizar(celda) == "fecha" and i + 2 < len(valores)
                    and normalizar(valores[i + 2]) in TITULOS_SALDO):
                bloques.append((n, i))
    return bloques


def saldo_de_hoja(filas):
    """(saldo, última fecha) de una hoja, o (None, None) si no tiene el formato."""
    mejor = None
    for encabezado, col in _bloques(filas):
        ultimo, ultima_fecha = None, None
        for n, valores in filas:
            if n <= encabezado:
                continue
            celda_fecha = valores[col] if col < len(valores) else None
            fecha = parse_fecha(celda_fecha) if isinstance(celda_fecha, Decimal) else None
            if fecha and fecha.year >= 2000:
                ultima_fecha = max(ultima_fecha or fecha, fecha)
            total = valores[col + 2] if col + 2 < len(valores) else None
            if isinstance(total, Decimal):
                ultimo = total
        clave = (ultima_fecha or date.min, col)
        if mejor is None or clave > mejor[0]:
            mejor = (clave, ultimo, ultima_fecha)
    if mejor is None:
        return None, None
    return (mejor[1] or Decimal("0")).quantize(Decimal("0.01")), mejor[2]


def _clientes_por_nombre():
    return {normalizar(c.nombre_o_referencia): c for c in Cliente.objects.all()}


def leer_saldos(contenido, *, nombre_archivo=""):
    """Vista previa: una fila por hoja con su saldo y qué pasará al cargarla."""
    hojas = leer_xlsx(contenido)
    if not hojas:
        raise ValidationError("El Excel no tiene hojas.")
    clientes = _clientes_por_nombre()
    con_saldo = set(saldos_iniciales().values_list("cliente_id", flat=True))
    filas = []
    for nombre, celdas in hojas:
        nombre = str(nombre).strip()
        saldo, ultima = saldo_de_hoja(celdas)
        cliente = clientes.get(normalizar(nombre))
        if saldo is None:
            estado = "sin_formato"
        elif saldo < 0:
            estado = "negativo"
        elif cliente and cliente.pk in con_saldo:
            estado = "ya_cargado"
        elif cliente:
            estado = "existe"
        else:
            estado = "nuevo"
        filas.append({
            "hoja": nombre,
            "saldo": str(saldo) if saldo is not None else None,
            "ultima_fecha": ultima.isoformat() if ultima else None,
            "estado": estado,
            "cargable": estado in ("nuevo", "existe"),
        })
    if not any(f["cargable"] for f in filas):
        raise ValidationError(
            "No encontré hojas de clientes con columnas FECHA, VALOR y TOTAL (o SALDO)."
        )
    return {"archivo": nombre_archivo, "filas": filas}


def resumen(previa):
    cargables = [f for f in previa["filas"] if f["cargable"]]
    return {
        "cargables": len(cargables),
        "total": sum((Decimal(f["saldo"]) for f in cargables), Decimal("0")),
    }


@transaction.atomic
def cargar_saldos(*, previa, hojas, fecha_corte):
    """Carga las `hojas` elegidas de la previa. Todo o nada."""
    elegidas = [f for f in previa["filas"] if f["hoja"] in set(hojas) and f["cargable"]]
    if not elegidas:
        raise ValidationError("Marca al menos un cliente para cargar.")
    clientes = _clientes_por_nombre()
    r = {"clientes_nuevos": 0, "saldos": 0, "total": Decimal("0"), "en_cero": 0}
    for fila in elegidas:
        cliente = clientes.get(normalizar(fila["hoja"]))
        if cliente is None:
            cliente = crear_cliente(nombre_o_referencia=fila["hoja"], cuenta_acumulada_activa=True)
            r["clientes_nuevos"] += 1
        elif cliente.estado != Cliente.Estado.ACTIVO:
            raise ValidationError(f"El cliente «{cliente.nombre_o_referencia}» está inactivo: reactívalo primero.")
        elif not cliente.cuenta_acumulada_activa:
            activar_cuenta_acumulada(cliente)
        saldo = Decimal(fila["saldo"])
        if saldo > 0:
            registrar_saldo_inicial(cliente=cliente, valor=saldo, fecha_corte=fecha_corte)
            r["saldos"] += 1
            r["total"] += saldo
        else:
            r["en_cero"] += 1
    return r
