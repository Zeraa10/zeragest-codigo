"""
Carga masiva de productos desde Excel (Productos → Cargar desde Excel).

Hoja «Productos» (o la primera hoja) con las columnas Categoría, Producto,
Precio y, opcional, Descripción. Igual que el histórico: primero una *previa*
que se revisa y luego `cargar_productos` la guarda en una transacción:

- crea las categorías que falten;
- crea los productos nuevos y actualiza los que ya existen (mismo nombre):
  nunca se duplican ni se borran;
- enlaza los ítems del menú del bot (WhatsApp → Franjas → Productos) que aún
  no tienen producto y se llaman igual que uno cargado.
"""
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils.translation import gettext as _

from apps.reportes.historico import leer_xlsx, normalizar, parse_valor

from .models import Categoria, Producto
from .services import crear_categoria, crear_producto, editar_producto, reactivar_producto

COLUMNAS = ["Categoría", "Producto", "Precio", "Descripción"]
MAX_ERRORES = 30


def leer_productos(contenido, *, nombre_archivo=""):
    """Previa serializable: {"archivo", "filas": [[categoria, nombre, precio, descripcion, accion]], "errores"}."""
    hojas = leer_xlsx(contenido)
    if not hojas:
        raise ValidationError(_("El Excel no tiene hojas."))
    nombre_hoja, filas = next(((n, f) for n, f in hojas if normalizar(n) == "productos"), hojas[0])

    encabezado = None
    for idx, (_n, fila) in enumerate(filas):
        cols = {normalizar(v): j for j, v in enumerate(fila) if isinstance(v, str)}
        if "producto" in cols and "precio" in cols:
            encabezado = idx, cols
            break
    if encabezado is None:
        raise ValidationError(_("No encontré las columnas «Producto» y «Precio». Usa la plantilla."))
    idx, cols = encabezado
    c_cat, c_nom, c_pre = cols.get("categoria"), cols["producto"], cols["precio"]
    c_des = cols.get("descripcion")
    if c_cat is None:
        raise ValidationError(_("Falta la columna «Categoría». Usa la plantilla."))

    existentes = {normalizar(p.nombre): p for p in Producto.objects.all()}
    celda = lambda fila, j: fila[j] if j is not None and j < len(fila) else None  # noqa: E731
    salida, errores, vistos = [], [], {}
    for numero, fila in filas[idx + 1:]:
        nombre = str(celda(fila, c_nom) or "").strip()
        categoria = str(celda(fila, c_cat) or "").strip()
        bruto = celda(fila, c_pre)
        if not nombre and bruto is None:
            continue
        if not nombre:
            errores.append(_("Fila %(f)s: falta el nombre del producto.") % {"f": numero})
            continue
        if not categoria:
            errores.append(_("Fila %(f)s (%(p)s): falta la categoría.") % {"f": numero, "p": nombre})
            continue
        precio = parse_valor(bruto)
        if precio is None or precio < 0:
            errores.append(_("Fila %(f)s (%(p)s): «%(v)s» no es un precio válido.") % {"f": numero, "p": nombre, "v": bruto})
            continue
        clave = normalizar(nombre)
        if clave in vistos:
            errores.append(
                _("Fila %(f)s: «%(p)s» ya está en la fila %(o)s (los nombres no se repiten).")
                % {"f": numero, "p": nombre, "o": vistos[clave]}
            )
            continue
        vistos[clave] = numero
        accion = "actualizar" if clave in existentes else "nuevo"
        salida.append([categoria[:60], nombre[:120], str(precio), str(celda(fila, c_des) or "").strip(), accion])

    if not salida and not errores:
        errores.append(_("El Excel no tiene productos."))
    return {
        "archivo": (nombre_archivo or "productos.xlsx")[:255],
        "hoja": nombre_hoja,
        "filas": salida,
        "errores": errores[:MAX_ERRORES] + (
            [_("… y %(n)s errores más.") % {"n": len(errores) - MAX_ERRORES}] if len(errores) > MAX_ERRORES else []
        ),
    }


def resumen(previa):
    nuevos = sum(1 for f in previa["filas"] if f[4] == "nuevo")
    categorias = {}
    for cat, *_resto in previa["filas"]:
        categorias[cat] = categorias.get(cat, 0) + 1
    existentes = {normalizar(c.nombre) for c in Categoria.objects.all()}
    return {
        "total": len(previa["filas"]),
        "nuevos": nuevos,
        "actualizados": len(previa["filas"]) - nuevos,
        "categorias": sorted(categorias.items()),
        "categorias_nuevas": sorted(c for c in categorias if normalizar(c) not in existentes),
    }


def cargar_productos(*, previa):
    """Crea/actualiza categorías y productos y enlaza los ítems del menú del bot."""
    if previa.get("errores"):
        raise ValidationError(_("Corrige los errores del Excel antes de cargarlo."))
    if not previa["filas"]:
        raise ValidationError(_("No hay productos para cargar."))
    return _guardar(previa)


@transaction.atomic
def _guardar(previa):
    categorias = {normalizar(c.nombre): c for c in Categoria.objects.select_for_update()}
    productos = {normalizar(p.nombre): p for p in Producto.objects.select_for_update()}
    creados = actualizados = 0
    cargados = []
    for nombre_cat, nombre, precio, descripcion, _accion in previa["filas"]:
        categoria = categorias.get(normalizar(nombre_cat))
        if categoria is None:
            categoria = crear_categoria(nombre=nombre_cat)
            categorias[normalizar(nombre_cat)] = categoria
        elif categoria.estado != Categoria.Estado.ACTIVA:
            categoria.estado = Categoria.Estado.ACTIVA
            categoria.save(update_fields=["estado"])
        existente = productos.get(normalizar(nombre))
        if existente:
            producto = editar_producto(
                producto=existente, categoria=categoria, nombre=nombre, precio=Decimal(precio),
                descripcion=descripcion or (existente.descripcion or ""), disponible=existente.disponible,
            )
            if producto.estado != Producto.Estado.ACTIVO:
                reactivar_producto(producto)
            actualizados += 1
        else:
            producto = crear_producto(
                categoria=categoria, nombre=nombre, precio=Decimal(precio), descripcion=descripcion
            )
            productos[normalizar(nombre)] = producto
            creados += 1
        cargados.append(producto)

    enlazados, sin_enlace = _enlazar_items_menu(cargados)
    return {"creados": creados, "actualizados": actualizados, "enlazados": enlazados, "sin_enlace": sin_enlace}


def _enlazar_items_menu(productos):
    """Ítems del menú del bot sin producto que se llaman igual que un producto
    cargado: se enlazan y toman su precio (una sola fuente de precio)."""
    from apps.whatsapp_bot.models import ItemMenu

    por_nombre = {normalizar(p.nombre): p for p in productos}
    enlazados = 0
    sin_enlace = []
    for item in ItemMenu.objects.select_related("franja").filter(producto_id=None):
        producto = por_nombre.get(normalizar(item.nombre))
        if producto:
            item.producto_id = producto.pk
            item.precio = producto.precio
            item.save(update_fields=["producto_id", "precio"])
            enlazados += 1
        else:
            sin_enlace.append(f"{item.franja.nombre} · {item.nombre}")
    return enlazados, sin_enlace
