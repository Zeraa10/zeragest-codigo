"""
Exportación del reporte a un archivo .xlsx real usando solo la biblioteca
estándar: un .xlsx es un ZIP de partes XML (Office Open XML). No requiere
`openpyxl` ni ninguna dependencia externa.

Uso:
    contenido = reporte_xlsx(desde=date(...), hasta=date(...))
    HttpResponse(contenido, content_type=CONTENT_TYPE)
"""
import io
import zipfile
from decimal import Decimal

from . import services

CONTENT_TYPE = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
)


# --------------------------------------------------------------------------- #
#  Escritor mínimo de .xlsx                                                    #
# --------------------------------------------------------------------------- #
def _col(n):
    """0 -> 'A', 25 -> 'Z', 26 -> 'AA'..."""
    s = ""
    n += 1
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _esc(v):
    return (
        str(v)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _celda(ref, valor):
    if isinstance(valor, bool):
        valor = "Sí" if valor else "No"
    if isinstance(valor, (int, float, Decimal)):
        return f'<c r="{ref}"><v>{valor}</v></c>'
    return (
        f'<c r="{ref}" t="inlineStr"><is>'
        f'<t xml:space="preserve">{_esc(valor)}</t></is></c>'
    )


def _hoja_xml(filas):
    partes = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        '<worksheet xmlns="http://schemas.openxmlformats.org/'
        'spreadsheetml/2006/main"><sheetData>',
    ]
    for i, fila in enumerate(filas, start=1):
        celdas = "".join(
            _celda(f"{_col(j)}{i}", v) for j, v in enumerate(fila) if v is not None
        )
        partes.append(f'<row r="{i}">{celdas}</row>')
    partes.append("</sheetData></worksheet>")
    return "".join(partes)


def libro_xlsx(hojas):
    """`hojas`: lista de (nombre, filas); `filas`: lista de listas de valores."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        n = len(hojas)
        overrides = "".join(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.'
            'spreadsheetml.worksheet+xml"/>'
            for i in range(1, n + 1)
        )
        z.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/'
            'content-types">'
            '<Default Extension="rels" ContentType="application/vnd.'
            'openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.'
            'openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            f"{overrides}</Types>",
        )
        z.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
            '2006/relationships"><Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>",
        )
        sheets = "".join(
            f'<sheet name="{_esc(nombre[:31])}" sheetId="{i}" r:id="rId{i}"/>'
            for i, (nombre, _) in enumerate(hojas, start=1)
        )
        z.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/'
            '2006/main" xmlns:r="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships">'
            f"<sheets>{sheets}</sheets></workbook>",
        )
        rels = "".join(
            f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/'
            'officeDocument/2006/relationships/worksheet" '
            f'Target="worksheets/sheet{i}.xml"/>'
            for i in range(1, n + 1)
        )
        z.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
            f'2006/relationships">{rels}</Relationships>',
        )
        for i, (_, filas) in enumerate(hojas, start=1):
            z.writestr(f"xl/worksheets/sheet{i}.xml", _hoja_xml(filas))
    return buf.getvalue()


def fecha_celda(valor, formato="%d/%m/%Y %H:%M"):
    """Fecha/hora → texto legible para una celda (vacío si no hay)."""
    return valor.strftime(formato) if valor else ""


def respuesta_xlsx(nombre_archivo, hojas):
    """HttpResponse de descarga con el libro .xlsx. `nombre_archivo` sin
    extensión; se le agrega la fecha de hoy."""
    from datetime import date

    from django.http import HttpResponse

    resp = HttpResponse(libro_xlsx(hojas), content_type=CONTENT_TYPE)
    resp["Content-Disposition"] = (
        f'attachment; filename="{nombre_archivo}-{date.today():%Y%m%d}.xlsx"'
    )
    return resp


# --------------------------------------------------------------------------- #
#  Armado del reporte                                                          #
# --------------------------------------------------------------------------- #
def reporte_xlsx(*, desde, hasta, moneda="COP"):
    fin = services.reporte_financiero(desde=desde, hasta=hasta)
    dd = services.detalle_diario(desde=desde, hasta=hasta)
    metodos = services.ingresos_por_metodo(desde=desde, hasta=hasta)
    categorias = services.gastos_por_categoria(desde=desde, hasta=hasta)
    origen = services.ventas_por_origen(desde=desde, hasta=hasta)
    productos = services.top_productos(desde=desde, hasta=hasta)
    cartera = services.clientes_con_saldo()
    lista_franjas = services.franjas_reporte()
    franjas = services.ventas_por_franja(desde=desde, hasta=hasta, franjas=lista_franjas)
    top_franjas = services.top_por_franja(desde=desde, hasta=hasta, franjas=lista_franjas)

    d = lambda x: x.strftime("%d/%m/%Y")

    resumen = [
        ["Reporte ZeraGest"],
        ["Período", f"{d(desde)} a {d(hasta)}"],
        ["Moneda", moneda],
        ["Nota", "Los importes se muestran sin símbolo; la moneda es solo informativa."],
        [],
        ["Indicador", "Valor"],
        ["Ventas del período", fin["ventas"]],
        ["Gastos del período", fin["gastos"]],
        ["Utilidad del período", fin["utilidad"]],
        ["Abonos a cuenta", fin["abonos"]],
        ["Pedidos entregados", fin["num_entregados"]],
        ["Ticket promedio", fin["ticket_promedio"]],
    ]

    detalle = [["Día", "Ventas brutas", "Gastos", "Utilidad", "% Margen"]]
    for r in dd["filas"]:
        detalle.append(
            [d(r["fecha"]), r["ventas"], r["gastos"], r["utilidad"], r["margen"]]
        )
    detalle.append(
        [
            "Total",
            dd["total_ventas"],
            dd["total_gastos"],
            dd["total_utilidad"],
            dd["margen_total"],
        ]
    )

    metodos_h = [["Método de pago", "N.º pagos", "Total"]] + [
        [m["nombre"], m["n"], m["total"]] for m in metodos
    ]
    categorias_h = [["Categoría de gasto", "N.º gastos", "Total"]] + [
        [c["nombre"], c["n"], c["total"]] for c in categorias
    ]
    origen_h = [["Origen del pedido", "N.º pedidos", "Total"]] + [
        [o["nombre"], o["n"], o["total"]] for o in origen
    ]
    productos_h = [["Producto", "Unidades", "Total"]] + [
        [p["nombre"], p["unidades"], p["total"]] for p in productos
    ]
    franjas_h = [["Franja (por hora del pedido)", "Ventas", "Pedidos entregados", "Ticket promedio"]] + [
        [str(f["nombre"]), f["ventas"], f["pedidos"], f["ticket"]] for f in franjas
    ]
    top_franjas_h = [["Franja", "Producto", "Unidades", "Total"]] + [
        [str(b["nombre"]), p["nombre"], p["unidades"], p["total"]]
        for b in top_franjas
        for p in b["productos"]
    ]
    cartera_h = [["Cliente", "Teléfono", "Saldo pendiente"]] + [
        [c["nombre_o_referencia"], c["telefono"] or "", c["saldo_pendiente"]]
        for c in cartera["filas"]
    ]
    cartera_h.append(["Total", "", cartera["total"]])

    return libro_xlsx(
        [
            ("Resumen", resumen),
            ("Detalle dia a dia", detalle),
            ("Ingresos por metodo", metodos_h),
            ("Gastos por categoria", categorias_h),
            ("Ventas por franja", franjas_h),
            ("Ventas por origen", origen_h),
            ("Top productos", productos_h),
            ("Top por franja", top_franjas_h),
            ("Cartera por cobrar", cartera_h),
        ]
    )
