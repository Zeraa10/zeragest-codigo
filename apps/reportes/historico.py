"""
Histórico de ventas y gastos cargado desde Excel.

Tres partes:

1. Lector mínimo de .xlsx con la biblioteca estándar (igual que `exportar`:
   un .xlsx es un ZIP de XML). Lee el valor guardado de cada celda, también
   el resultado de las fórmulas.
2. `leer_libro` interpreta las hojas «Ventas…» y «Gastos…» y devuelve una
   *previa* (datos + errores por fila) que se muestra antes de guardar.
3. Servicios: `cargar_lote`, `anular_lote` y las sumas que usa
   `apps.reportes.services` para incluir el histórico en los reportes.
"""
import io
import re
import unicodedata
import zipfile
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.gastos.categorias import categoria_fija_para
from apps.gastos.models import CategoriaGasto, Gasto
from apps.pagos.models import MetodoPago, Pago

from .models import GastoHistorico, LoteHistorico, VentaHistorica

CERO = Decimal("0")
MAX_ERRORES = 30

_NS = {
    "m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "rel": "http://schemas.openxmlformats.org/package/2006/relationships",
}
# Excel cuenta los días desde el 30/12/1899 (con su famoso 29/02/1900).
_EPOCA_EXCEL = date(1899, 12, 30)


# --------------------------------------------------------------------------- #
#  1. Lector de .xlsx                                                          #
# --------------------------------------------------------------------------- #
def _columna(ref):
    """'B12' -> 1 (índice 0 de la columna)."""
    n = 0
    for ch in ref:
        if not ch.isalpha():
            break
        n = n * 26 + (ord(ch.upper()) - 64)
    return n - 1


def _texto_si(nodo):
    """Concatena todos los <t> de un string compartido o en línea (texto con formato)."""
    return "".join(t.text or "" for t in nodo.iter(f"{{{_NS['m']}}}t"))


def leer_xlsx(contenido):
    """
    Devuelve [(nombre_hoja, filas)], con `filas` = [(numero_fila, [valores])].

    Los valores son `str` (texto) o `Decimal` (números, incluidas fechas que
    Excel guarda como número de serie). Las celdas vacías son `None`.
    """
    try:
        z = zipfile.ZipFile(io.BytesIO(contenido))
    except zipfile.BadZipFile:
        raise ValidationError(_("El archivo no es un Excel .xlsx válido."))

    with z:
        nombres = set(z.namelist())
        compartidos = []
        if "xl/sharedStrings.xml" in nombres:
            raiz = ElementTree.fromstring(z.read("xl/sharedStrings.xml"))
            compartidos = [_texto_si(si) for si in raiz.findall("m:si", _NS)]

        rels = ElementTree.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        destino = {r.get("Id"): r.get("Target") for r in rels.findall("rel:Relationship", _NS)}
        libro = ElementTree.fromstring(z.read("xl/workbook.xml"))

        hojas = []
        for hoja in libro.findall("m:sheets/m:sheet", _NS):
            ruta = destino.get(hoja.get(f"{{{_NS['r']}}}id"), "")
            ruta = ruta.lstrip("/")
            if not ruta.startswith("xl/"):
                ruta = f"xl/{ruta}"
            if ruta not in nombres:
                continue
            hojas.append((hoja.get("name", ""), _filas_hoja(z.read(ruta), compartidos)))
    return hojas


def _filas_hoja(xml, compartidos):
    filas = []
    raiz = ElementTree.fromstring(xml)
    for i, row in enumerate(raiz.iter(f"{{{_NS['m']}}}row"), start=1):
        numero = int(row.get("r") or i)
        valores = {}
        for c in row.findall("m:c", _NS):
            tipo = c.get("t", "n")
            v = c.find("m:v", _NS)
            if tipo == "inlineStr":
                valor = _texto_si(c)
            elif v is None or v.text is None:
                continue
            elif tipo == "s":
                valor = compartidos[int(v.text)]
            elif tipo in ("str", "e"):
                valor = v.text
            elif tipo == "b":
                valor = v.text
            else:
                try:
                    valor = Decimal(v.text)
                except InvalidOperation:
                    valor = v.text
            if isinstance(valor, str):
                valor = valor.strip()
                if not valor:
                    continue
            valores[_columna(c.get("r", "A"))] = valor
        if valores:
            ancho = max(valores) + 1
            filas.append((numero, [valores.get(j) for j in range(ancho)]))
    return filas


# --------------------------------------------------------------------------- #
#  2. Interpretar el libro                                                     #
# --------------------------------------------------------------------------- #
def normalizar(texto):
    """'  Daviplata ' -> 'daviplata'; 'Categoría' -> 'categoria'."""
    texto = unicodedata.normalize("NFKD", str(texto or ""))
    texto = "".join(ch for ch in texto if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", texto).strip().lower()


def parse_fecha(valor):
    """Número de serie de Excel, 'dd/mm/aaaa', 'dd-mm-aaaa' o 'aaaa-mm-dd'."""
    if isinstance(valor, Decimal):
        if 1 <= valor < 100000:
            return _EPOCA_EXCEL + timedelta(days=int(valor))
        return None
    texto = str(valor).strip().split(" ")[0]
    for formato in ("%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d/%m/%y"):
        try:
            return datetime.strptime(texto, formato).date()
        except ValueError:
            pass
    return None


def parse_valor(valor):
    """Número o texto tipo '$ 45.000' / '45000,50' -> Decimal (None si no es un número)."""
    if valor is None:
        return CERO
    if isinstance(valor, Decimal):
        return valor.quantize(Decimal("0.01"))
    if str(valor).strip() in ("-", "$", "$ -"):
        return CERO
    texto = re.sub(r"[^\d,.\-]", "", str(valor))
    if not re.search(r"\d", texto):
        return None
    if re.fullmatch(r"-?\d{1,3}(\.\d{3})+(,\d+)?", texto):
        texto = texto.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"-?\d{1,3}(,\d{3})+(\.\d+)?", texto):
        texto = texto.replace(",", "")
    else:
        texto = texto.replace(",", ".")
    try:
        return Decimal(texto).quantize(Decimal("0.01"))
    except InvalidOperation:
        return None


def _es_fila_de_total(fila):
    """Las filas de suma del mes ('Total enero', 'TOTAL') se ignoran."""
    return any(isinstance(v, str) and normalizar(v).startswith("total") for v in fila[:2])


def _encabezado(filas, requerido="fecha"):
    """Primera fila que tenga una celda «Fecha»: devuelve (índice, {col: nombre_normalizado})."""
    for idx, (_n, fila) in enumerate(filas):
        cols = {j: normalizar(v) for j, v in enumerate(fila) if isinstance(v, str)}
        if requerido in cols.values():
            return idx, cols
    return None, None


def leer_libro(contenido, *, nombre_archivo=""):
    """
    Interpreta el Excel y devuelve la *previa* (serializable a JSON, se guarda
    en la sesión hasta que el administrador confirma):

        {"archivo", "ventas": [[fecha_iso, metodo_id, metodo_nombre, valor]],
         "gastos": [[fecha_iso, concepto, categoria_id, categoria_nombre, valor]],
         "errores": [str], "avisos": [str], "cuadre": [[etiqueta, excel, leido]]}

    Acepta dos formatos: el **libro del mes** del restaurante (una hoja por
    día con nombre «dd-mm-aaaa» + hoja «TOTAL MES») y la **plantilla** de
    ZeraGest (hojas «Ventas…» y «Gastos…»).
    """
    hojas = leer_xlsx(contenido)
    metodos = {normalizar(m.nombre): m for m in MetodoPago.objects.all()}
    categorias = {normalizar(c.nombre): c for c in CategoriaGasto.objects.all()}

    avisos, cuadre = [], []
    if any(fecha_de_hoja(n) or normalizar(n) == "total mes" for n, _f in hojas):
        ventas, gastos, errores, avisos, cuadre = _leer_libro_mes(hojas, metodos, categorias)
    else:
        ventas, gastos, errores = _leer_plantilla(hojas, metodos, categorias)

    if not ventas and not gastos and not errores:
        errores.append(_("El Excel no tiene ventas ni gastos con valor."))
    errores.extend(_cruces(ventas, gastos))

    return {
        "archivo": (nombre_archivo or "historico.xlsx")[:255],
        "ventas": ventas,
        "gastos": gastos,
        "errores": errores[:MAX_ERRORES] + (
            [_("… y %(n)s errores más.") % {"n": len(errores) - MAX_ERRORES}] if len(errores) > MAX_ERRORES else []
        ),
        "avisos": avisos,
        "cuadre": cuadre,
    }


def _categoria(texto, categorias):
    """(id, nombre) de la categoría FIJA que corresponde a la etiqueta del Excel
    ('POLLO' -> Pollo, 'LUZ Y AGUA' -> Servicios, 'COMPUTADOR' -> Otros). El id
    queda vacío si esa categoría aún no está creada en ZeraGest."""
    nombre = categoria_fija_para(texto)
    categoria = categorias.get(normalizar(nombre))
    return (categoria.pk if categoria else None), nombre


# --- Formato del restaurante: un libro por mes, una hoja por día ----------- #
def fecha_de_hoja(nombre):
    """'02-10-2026' / '2-10-2026' / '02/10/2026' -> date; None si no es una fecha."""
    m = re.fullmatch(r"\s*(\d{1,2})[-/.](\d{1,2})[-/.](\d{4})\s*", nombre or "")
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


def _mapa_codigos(metodos):
    """Letra -> método: N = Nequi, D = Daviplata, E = Efectivo… (solo letras sin ambigüedad)."""
    por_letra = defaultdict(list)
    for nombre, m in metodos.items():
        por_letra[nombre[:1].upper()].append(m)
    mapa = {letra: ms[0] for letra, ms in por_letra.items() if len(ms) == 1}
    mapa.update({nombre.upper(): m for nombre, m in metodos.items()})
    return mapa


def _rejilla(filas):
    """{(fila, col): valor} para buscar celdas por etiqueta."""
    return {(numero, j): v for numero, fila in filas for j, v in enumerate(fila) if v is not None}


def _buscar(rejilla, etiqueta):
    """Primera celda cuyo texto normalizado sea `etiqueta`: (fila, col) o None."""
    for (numero, j), v in sorted(rejilla.items()):
        if isinstance(v, str) and normalizar(v) == etiqueta:
            return numero, j
    return None


def _miles(valor):
    """45000 -> '45.000' (punto de miles, como se escribe en Colombia)."""
    return f"{Decimal(valor):,.0f}".replace(",", ".")


def _monto(valor):
    """Decimal -> '1234.00'. Mismo formato a ambos lados del cuadre: la
    plantilla los compara como texto ('0' y '0.00' parecían distintos)."""
    return str(Decimal(valor).quantize(Decimal("0.01")))


def _numero(v):
    valor = parse_valor(v)
    return valor if valor is not None else CERO


def _leer_libro_mes(hojas, metodos, categorias):
    ventas, gastos, errores, avisos = [], [], [], []
    codigos = _mapa_codigos(metodos)
    total_mes = None
    ultimo_dia = None
    dias_vistos = {}

    for nombre_hoja, filas in hojas:
        if normalizar(nombre_hoja) == "total mes":
            total_mes = filas
            continue
        fecha = fecha_de_hoja(nombre_hoja)
        if not fecha:
            continue  # BLANCO u otras hojas de apoyo
        if fecha in dias_vistos:
            errores.append(
                _("Las hojas «%(a)s» y «%(b)s» son el mismo día.") % {"a": dias_vistos[fecha], "b": nombre_hoja}
            )
            continue
        dias_vistos[fecha] = nombre_hoja
        ultimo_dia = max(ultimo_dia or fecha, fecha)
        rejilla = _rejilla(filas)

        # Ventas: filas bajo el encabezado «MEDIO DE PAGO» / «TOTAL».
        pos = _buscar(rejilla, "medio de pago")
        por_metodo = defaultdict(lambda: CERO)
        if pos:
            fila_enc, col_codigo = pos
            col_total = next(
                (j for (n, j), v in rejilla.items()
                 if n == fila_enc and j > col_codigo and isinstance(v, str) and normalizar(v) == "total"),
                None,
            )
            if col_total is None:
                errores.append(_("Hoja «%(h)s»: no encontré la columna «TOTAL» de las ventas.") % {"h": nombre_hoja})
                continue
            for numero, fila in filas:
                if numero <= fila_enc:
                    continue
                bruto = fila[col_total] if col_total < len(fila) else None
                codigo = fila[col_codigo] if col_codigo < len(fila) else None
                if bruto is None:
                    continue
                valor = parse_valor(bruto)
                if valor is None or valor < 0:
                    errores.append(
                        _("%(h)s, fila %(f)s: «%(v)s» no es un valor válido.") % {"h": nombre_hoja, "f": numero, "v": bruto}
                    )
                    continue
                if valor == 0:
                    continue
                metodo = codigos.get(str(codigo or "").strip().upper())
                if not metodo:
                    # El Excel tampoco la suma (SUMIF por N/D/E): se avisa y no se cuenta.
                    avisos.append(
                        _("%(h)s, fila %(f)s: %(v)s sin medio de pago reconocido («%(c)s»), no se contó.")
                        % {"h": nombre_hoja, "f": numero, "v": _miles(valor), "c": codigo or ""}
                    )
                    continue
                por_metodo[metodo.pk] += valor
        for metodo in sorted(metodos.values(), key=lambda m: m.nombre):
            if por_metodo.get(metodo.pk):
                ventas.append([fecha.isoformat(), metodo.pk, metodo.nombre, str(por_metodo[metodo.pk])])

        # Comprobación con las celdas «TOTAL NEQUI», «TOTAL EFECTIVO»… del día.
        for metodo in metodos.values():
            pos_t = _buscar(rejilla, f"total {normalizar(metodo.nombre)}")
            if pos_t:
                en_hoja = _numero(rejilla.get((pos_t[0], pos_t[1] + 1)))
                leido = por_metodo.get(metodo.pk, CERO)
                if en_hoja != leido:
                    avisos.append(
                        _("%(h)s: «TOTAL %(m)s» dice %(a)s y las filas suman %(b)s.")
                        % {"h": nombre_hoja, "m": metodo.nombre.upper(), "a": _miles(en_hoja), "b": _miles(leido)}
                    )

        # Gastos del día: bloque bajo «GASTOS» hasta «TOTAL GASTOS».
        pos = _buscar(rejilla, "gastos")
        if pos:
            fila_g, col_g = pos
            gastos_dia = CERO
            for numero, fila in filas:
                if numero <= fila_g:
                    continue
                concepto = fila[col_g] if col_g < len(fila) else None
                if isinstance(concepto, str) and normalizar(concepto).startswith("total"):
                    en_hoja = _numero(fila[col_g + 1] if col_g + 1 < len(fila) else None)
                    if en_hoja != gastos_dia:
                        avisos.append(
                            _("%(h)s: «TOTAL GASTOS» dice %(a)s y las filas de gastos suman %(b)s. Se cargan las filas.")
                            % {"h": nombre_hoja, "a": _miles(en_hoja), "b": _miles(gastos_dia)}
                        )
                    break
                bruto = fila[col_g + 1] if col_g + 1 < len(fila) else None
                if concepto is None and bruto is None:
                    break
                valor = parse_valor(bruto)
                if valor is None or valor < 0:
                    errores.append(
                        _("%(h)s, fila %(f)s: «%(v)s» no es un valor válido.") % {"h": nombre_hoja, "f": numero, "v": bruto}
                    )
                    continue
                if valor == 0:
                    continue
                gastos_dia += valor
                cat_id, cat_nombre = _categoria(concepto, categorias)
                gastos.append([fecha.isoformat(), str(concepto or _("Gasto")).strip().capitalize()[:150], cat_id, cat_nombre, str(valor)])

    if not dias_vistos:
        errores.append(_("El libro no tiene hojas de días (con nombre «dd-mm-aaaa»): no hay nada que cargar."))
    cuadre = []
    if total_mes is not None and ultimo_dia:
        rejilla = _rejilla(total_mes)
        # Gastos fijos del mes (luz y agua, gas…): texto con un valor a la
        # derecha que no sea un total. Van al último día del libro.
        etiquetas_total = ("total", "libre")
        for (numero, j), v in sorted(rejilla.items()):
            if not isinstance(v, str) or normalizar(v).startswith(etiquetas_total):
                continue
            bruto = rejilla.get((numero, j + 1))
            if bruto is None or isinstance(bruto, str) and parse_valor(bruto) is None:
                continue
            valor = parse_valor(bruto)
            if valor and valor > 0:
                cat_id, cat_nombre = _categoria(v, categorias)
                gastos.append([ultimo_dia.isoformat(), v.strip().capitalize()[:150], cat_id, cat_nombre, str(valor)])

        # Cuadre con los totales del mes que calcula el propio Excel.
        leido_metodo = defaultdict(lambda: CERO)
        for f, _mid, nombre, v in ventas:
            leido_metodo[normalizar(nombre)] += Decimal(v)
        for metodo_n in metodos:
            pos_t = _buscar(rejilla, f"total {metodo_n} mes")
            if pos_t:
                cuadre.append([
                    f"TOTAL {metodo_n.upper()} MES",
                    _monto(_numero(rejilla.get((pos_t[0], pos_t[1] + 1)))),
                    _monto(leido_metodo.get(metodo_n, CERO)),
                ])
        pos_t = _buscar(rejilla, "total gastos mes")
        if pos_t:
            cuadre.append([
                "TOTAL GASTOS MES",
                _monto(_numero(rejilla.get((pos_t[0], pos_t[1] + 1)))),
                _monto(sum((Decimal(g[4]) for g in gastos), CERO)),
            ])
        for etiqueta, excel, leido in cuadre:
            if Decimal(excel) != Decimal(leido):
                avisos.append(
                    _("«%(e)s» del Excel dice %(a)s y ZeraGest leyó %(b)s. Revisa los avisos de cada día.")
                    % {"e": etiqueta, "a": _miles(Decimal(excel)), "b": _miles(Decimal(leido))}
                )
    elif ultimo_dia:
        avisos.append(_("El libro no tiene hoja «TOTAL MES»: no pude comparar los totales."))

    return ventas, gastos, errores, avisos, cuadre


# --- Plantilla de ZeraGest: hojas «Ventas…» y «Gastos…» --------------------- #
def _leer_plantilla(hojas, metodos, categorias):
    ventas, gastos, errores = [], [], []
    vistas_ventas = {}
    hojas_ventas = [(n, f) for n, f in hojas if normalizar(n).startswith("venta")]
    hojas_gastos = [(n, f) for n, f in hojas if normalizar(n).startswith("gasto")]
    if not hojas_ventas and not hojas_gastos:
        raise ValidationError(
            _("El Excel no tiene hojas llamadas «Ventas» o «Gastos». Usa la plantilla.")
        )

    for nombre_hoja, filas in hojas_ventas:
        idx, cols = _encabezado(filas)
        if idx is None:
            errores.append(_("Hoja «%(h)s»: no encontré la columna «Fecha».") % {"h": nombre_hoja})
            continue
        col_fecha = next(j for j, n in cols.items() if n == "fecha")
        col_metodo = {}
        for j, n in cols.items():
            if j == col_fecha or not n or n.startswith("total") or n in ("dia", "observaciones", "notas"):
                continue
            if n in metodos:
                col_metodo[j] = metodos[n]
            else:
                errores.append(
                    _("Hoja «%(h)s»: la columna «%(c)s» no es un medio de pago de ZeraGest (%(m)s).")
                    % {"h": nombre_hoja, "c": n, "m": ", ".join(m.nombre for m in metodos.values())}
                )
        for numero, fila in filas[idx + 1:]:
            if _es_fila_de_total(fila):
                continue
            celda_fecha = fila[col_fecha] if col_fecha < len(fila) else None
            valores = {j: (fila[j] if j < len(fila) else None) for j in col_metodo}
            if celda_fecha is None:
                if any(v not in (None, "") for v in valores.values()):
                    errores.append(_("%(h)s, fila %(f)s: falta la fecha.") % {"h": nombre_hoja, "f": numero})
                continue
            fecha = parse_fecha(celda_fecha)
            if not fecha:
                errores.append(
                    _("%(h)s, fila %(f)s: «%(v)s» no es una fecha.") % {"h": nombre_hoja, "f": numero, "v": celda_fecha}
                )
                continue
            for j, metodo in col_metodo.items():
                valor = parse_valor(valores[j])
                if valor is None or valor < 0:
                    errores.append(
                        _("%(h)s, fila %(f)s, %(m)s: «%(v)s» no es un valor válido.")
                        % {"h": nombre_hoja, "f": numero, "m": metodo.nombre, "v": valores[j]}
                    )
                    continue
                if valor == 0:
                    continue
                clave = (fecha, metodo.pk)
                if clave in vistas_ventas:
                    errores.append(
                        _("%(h)s, fila %(f)s: el %(d)s de %(m)s ya aparece en la fila %(o)s.")
                        % {"h": nombre_hoja, "f": numero, "d": fecha.strftime("%d/%m/%Y"),
                           "m": metodo.nombre, "o": vistas_ventas[clave]}
                    )
                    continue
                vistas_ventas[clave] = numero
                ventas.append([fecha.isoformat(), metodo.pk, metodo.nombre, str(valor)])

    for nombre_hoja, filas in hojas_gastos:
        idx, cols = _encabezado(filas)
        if idx is None:
            errores.append(_("Hoja «%(h)s»: no encontré la columna «Fecha».") % {"h": nombre_hoja})
            continue
        por_nombre = {n: j for j, n in cols.items()}
        col_fecha = por_nombre["fecha"]
        col_valor = por_nombre.get("valor")
        col_concepto = por_nombre.get("concepto")
        col_categoria = por_nombre.get("categoria")
        if col_valor is None or col_concepto is None:
            errores.append(
                _("Hoja «%(h)s»: faltan las columnas «Concepto» y «Valor».") % {"h": nombre_hoja}
            )
            continue
        celda = lambda fila, j: fila[j] if j is not None and j < len(fila) else None
        for numero, fila in filas[idx + 1:]:
            if _es_fila_de_total(fila):
                continue
            celda_fecha, concepto = celda(fila, col_fecha), celda(fila, col_concepto)
            bruto = celda(fila, col_valor)
            if celda_fecha is None and bruto is None:
                continue
            fecha = parse_fecha(celda_fecha) if celda_fecha is not None else None
            if not fecha:
                errores.append(
                    _("%(h)s, fila %(f)s: «%(v)s» no es una fecha.") % {"h": nombre_hoja, "f": numero, "v": celda_fecha or ""}
                )
                continue
            valor = parse_valor(bruto)
            if valor is None or valor < 0:
                errores.append(
                    _("%(h)s, fila %(f)s: «%(v)s» no es un valor válido.") % {"h": nombre_hoja, "f": numero, "v": bruto}
                )
                continue
            if valor == 0:
                continue
            # Sin columna «Categoría», se deduce del concepto (ej. «Gas» -> Servicios).
            texto_cat = str(celda(fila, col_categoria) or "").strip() or concepto
            cat_id, cat_nombre = _categoria(texto_cat, categorias)
            gastos.append([
                fecha.isoformat(),
                (str(concepto or "").strip() or _("Gasto"))[:150],
                cat_id,
                cat_nombre,
                str(valor),
            ])

    return ventas, gastos, errores


def _dias(texto_fechas):
    return ", ".join(d.strftime("%d/%m/%Y") for d in sorted(texto_fechas)[:5]) + (
        "…" if len(texto_fechas) > 5 else ""
    )


def _cruces(ventas, gastos):
    """Fechas futuras o que ya están contadas (otro lote activo o datos reales de la app)."""
    errores = []
    hoy = date.today()
    f_ventas = {date.fromisoformat(v[0]) for v in ventas}
    f_gastos = {date.fromisoformat(g[0]) for g in gastos}

    futuras = {f for f in f_ventas | f_gastos if f > hoy}
    if futuras:
        errores.append(_("Hay fechas futuras: %(d)s.") % {"d": _dias(futuras)})

    if f_ventas:
        ya = set(
            VentaHistorica.objects.filter(
                lote__estado=LoteHistorico.Estado.ACTIVO, fecha__in=f_ventas
            ).values_list("fecha", flat=True)
        )
        if ya:
            errores.append(_("Estas ventas ya están en otro lote cargado: %(d)s. Anula ese lote primero.") % {"d": _dias(ya)})
        reales = {
            p.date() for p in Pago.objects.filter(fecha__date__in=f_ventas).values_list("fecha", flat=True)
        }
        if reales:
            errores.append(
                _("ZeraGest ya tiene pagos registrados esos días: %(d)s. El histórico es solo para antes de usar la app.")
                % {"d": _dias(reales)}
            )
    if f_gastos:
        ya = set(
            GastoHistorico.objects.filter(
                lote__estado=LoteHistorico.Estado.ACTIVO, fecha__in=f_gastos
            ).values_list("fecha", flat=True)
        )
        if ya:
            errores.append(_("Estos gastos ya están en otro lote cargado: %(d)s. Anula ese lote primero.") % {"d": _dias(ya)})
        reales = {
            g.date() for g in Gasto.objects.filter(fecha__date__in=f_gastos).values_list("fecha", flat=True)
        }
        if reales:
            errores.append(
                _("ZeraGest ya tiene gastos registrados esos días: %(d)s. El histórico es solo para antes de usar la app.")
                % {"d": _dias(reales)}
            )
    return errores


def resumen_previa(previa):
    """Totales para mostrar antes de confirmar: por medio de pago, por categoría y por mes."""
    por_metodo, por_categoria = defaultdict(lambda: CERO), defaultdict(lambda: CERO)
    por_mes = defaultdict(lambda: {"ventas": CERO, "gastos": CERO})
    fechas = []
    for fecha, _id, nombre, valor in previa["ventas"]:
        v = Decimal(valor)
        por_metodo[nombre] += v
        por_mes[fecha[:7]]["ventas"] += v
        fechas.append(fecha)
    for fecha, _c, _id, categoria, valor in previa["gastos"]:
        v = Decimal(valor)
        por_categoria[categoria] += v
        por_mes[fecha[:7]]["gastos"] += v
        fechas.append(fecha)
    meses = [
        {"mes": date.fromisoformat(f"{m}-01"), **d, "utilidad": d["ventas"] - d["gastos"]}
        for m, d in sorted(por_mes.items())
    ]
    total_v = sum(por_metodo.values(), CERO)
    total_g = sum(por_categoria.values(), CERO)
    return {
        "desde": date.fromisoformat(min(fechas)) if fechas else None,
        "hasta": date.fromisoformat(max(fechas)) if fechas else None,
        "dias_venta": len({v[0] for v in previa["ventas"]}),
        "n_gastos": len(previa["gastos"]),
        "por_metodo": sorted(por_metodo.items(), key=lambda x: -x[1]),
        "por_categoria": sorted(por_categoria.items(), key=lambda x: -x[1]),
        "meses": meses,
        "total_ventas": total_v,
        "total_gastos": total_g,
        "utilidad": total_v - total_g,
    }


# --------------------------------------------------------------------------- #
#  3. Servicios                                                                #
# --------------------------------------------------------------------------- #
@transaction.atomic
def cargar_lote(*, previa, usuario=None):
    """Guarda la previa como un lote activo. Vuelve a validar los cruces de fechas."""
    if previa.get("errores"):
        raise ValidationError(_("Corrige los errores del Excel antes de cargarlo."))
    if not previa["ventas"] and not previa["gastos"]:
        raise ValidationError(_("No hay datos para cargar."))
    # Bloquea los lotes activos para que dos cargas a la vez no se crucen.
    list(LoteHistorico.objects.select_for_update().filter(estado=LoteHistorico.Estado.ACTIVO))
    errores = _cruces(previa["ventas"], previa["gastos"])
    if errores:
        raise ValidationError(errores)

    resumen = resumen_previa(previa)
    lote = LoteHistorico.objects.create(
        archivo=previa["archivo"],
        desde=resumen["desde"],
        hasta=resumen["hasta"],
        total_ventas=resumen["total_ventas"],
        total_gastos=resumen["total_gastos"],
        usuario=usuario,
    )
    VentaHistorica.objects.bulk_create(
        VentaHistorica(
            lote=lote, fecha=date.fromisoformat(f), metodo_pago_id=mid, metodo_nombre=nombre, valor=Decimal(v)
        )
        for f, mid, nombre, v in previa["ventas"]
    )
    GastoHistorico.objects.bulk_create(
        GastoHistorico(
            lote=lote, fecha=date.fromisoformat(f), concepto=concepto,
            categoria_gasto_id=cid, categoria_nombre=categoria, valor=Decimal(v),
        )
        for f, concepto, cid, categoria, v in previa["gastos"]
    )
    return lote


@transaction.atomic
def anular_lote(*, lote_id):
    """Deja de contar un lote en los reportes. No se borra: queda como anulado."""
    lote = LoteHistorico.objects.select_for_update().get(pk=lote_id)
    if lote.estado == LoteHistorico.Estado.ANULADO:
        raise ValidationError(_("Ese lote ya estaba anulado."))
    lote.estado = LoteHistorico.Estado.ANULADO
    lote.anulado_en = timezone.now()
    lote.save(update_fields=["estado", "anulado_en"])
    return lote


# --- Sumas para los reportes (solo lotes activos) -------------------------- #
def _ventas(desde, hasta):
    return VentaHistorica.objects.filter(
        lote__estado=LoteHistorico.Estado.ACTIVO, fecha__range=(desde, hasta)
    )


def _gastos(desde, hasta):
    return GastoHistorico.objects.filter(
        lote__estado=LoteHistorico.Estado.ACTIVO, fecha__range=(desde, hasta)
    )


def total_ventas(desde, hasta):
    return _ventas(desde, hasta).aggregate(s=Sum("valor"))["s"] or CERO


def total_gastos(desde, hasta):
    return _gastos(desde, hasta).aggregate(s=Sum("valor"))["s"] or CERO


def ventas_por_dia(desde, hasta):
    return {r["fecha"]: r["t"] for r in _ventas(desde, hasta).values("fecha").annotate(t=Sum("valor"))}


def gastos_por_dia(desde, hasta):
    return {r["fecha"]: r["t"] for r in _gastos(desde, hasta).values("fecha").annotate(t=Sum("valor"))}


def ventas_por_metodo(desde, hasta):
    """{nombre_metodo: total}. Agrupa por nombre para unirse con los pagos reales."""
    return {
        r["metodo_nombre"]: r["t"]
        for r in _ventas(desde, hasta).values("metodo_nombre").annotate(t=Sum("valor"))
    }


def acumulado_anio(anio):
    """Lo cargado en el año (lotes activos), para cuadrar con el Excel del total del año."""
    desde, hasta = date(anio, 1, 1), date(anio, 12, 31)
    total_v, total_g = total_ventas(desde, hasta), total_gastos(desde, hasta)
    return {
        "anio": anio,
        "por_metodo": sorted(ventas_por_metodo(desde, hasta).items(), key=lambda x: -x[1]),
        "total_ventas": total_v,
        "total_gastos": total_g,
        "libre": total_v - total_g,
    }


def gastos_por_categoria(desde, hasta):
    return {
        r["categoria_nombre"]: r["t"]
        for r in _gastos(desde, hasta).values("categoria_nombre").annotate(t=Sum("valor"))
    }
