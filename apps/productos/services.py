from django.core.exceptions import ValidationError

from .models import Categoria, Producto


def crear_categoria(*, nombre, descripcion=""):
    nombre = nombre.strip()
    if not nombre:
        raise ValidationError("El nombre de la categoría es obligatorio.")
    if Categoria.objects.filter(nombre__iexact=nombre).exists():
        raise ValidationError(f"Ya existe una categoría llamada «{nombre}».")
    return Categoria.objects.create(nombre=nombre, descripcion=descripcion)


def editar_categoria(*, categoria, nombre, descripcion=""):
    nombre = nombre.strip()
    if not nombre:
        raise ValidationError("El nombre de la categoría es obligatorio.")
    if Categoria.objects.filter(nombre__iexact=nombre).exclude(pk=categoria.pk).exists():
        raise ValidationError(f"Ya existe otra categoría llamada «{nombre}».")
    categoria.nombre = nombre
    categoria.descripcion = descripcion
    categoria.save(update_fields=["nombre", "descripcion"])
    return categoria


def desactivar_categoria(categoria):
    if categoria.productos.filter(estado=Producto.Estado.ACTIVO).exists():
        raise ValidationError(
            "No se puede desactivar la categoría: tiene productos activos asociados."
        )
    categoria.estado = Categoria.Estado.INACTIVA
    categoria.save(update_fields=["estado"])
    return categoria


def reactivar_categoria(categoria):
    categoria.estado = Categoria.Estado.ACTIVA
    categoria.save(update_fields=["estado"])
    return categoria


def crear_producto(*, categoria, nombre, precio, descripcion="", disponible=True):
    nombre = nombre.strip()
    if not nombre:
        raise ValidationError("El nombre del producto es obligatorio.")
    if precio is None or precio < 0:
        raise ValidationError("El precio debe ser mayor o igual a cero.")
    if categoria.estado != Categoria.Estado.ACTIVA:
        raise ValidationError("No se puede crear un producto en una categoría inactiva.")
    return Producto.objects.create(
        categoria=categoria,
        nombre=nombre,
        precio=precio,
        descripcion=descripcion,
        disponible=disponible,
    )


def editar_producto(*, producto, categoria, nombre, precio, descripcion="", disponible=True):
    """
    Edita los datos comerciales de un producto ya existente.

    No cambia `estado`: para dar de baja un producto se usa `desactivar_producto`.
    """
    nombre = nombre.strip()
    if not nombre:
        raise ValidationError("El nombre del producto es obligatorio.")
    if precio is None or precio < 0:
        raise ValidationError("El precio debe ser mayor o igual a cero.")
    if categoria.id != producto.categoria_id and categoria.estado != Categoria.Estado.ACTIVA:
        raise ValidationError("No se puede mover el producto a una categoría inactiva.")

    producto.categoria = categoria
    producto.nombre = nombre
    producto.precio = precio
    producto.descripcion = descripcion
    producto.disponible = disponible
    producto.save(
        update_fields=["categoria", "nombre", "precio", "descripcion", "disponible"]
    )
    return producto


def cambiar_disponibilidad(producto, disponible: bool):
    producto.disponible = disponible
    producto.save(update_fields=["disponible"])
    return producto


def desactivar_producto(producto):
    producto.estado = Producto.Estado.INACTIVO
    producto.disponible = False
    producto.save(update_fields=["estado", "disponible"])
    return producto


def reactivar_producto(producto):
    if producto.categoria.estado != Categoria.Estado.ACTIVA:
        raise ValidationError(
            "No se puede reactivar el producto: su categoría está inactiva."
        )
    # Desactivar apaga la disponibilidad; reactivar la vuelve a encender para
    # que el producto aparezca de nuevo en «Nuevo pedido» sin un paso extra.
    producto.estado = Producto.Estado.ACTIVO
    producto.disponible = True
    producto.save(update_fields=["estado", "disponible"])
    return producto


def validar_producto_vendible(producto: Producto):
    """Lanza ValidationError si el producto no puede venderse en un pedido nuevo."""
    if producto.estado != Producto.Estado.ACTIVO:
        raise ValidationError(f"El producto «{producto.nombre}» no está activo.")
    if not producto.disponible:
        raise ValidationError(f"El producto «{producto.nombre}» no está disponible actualmente.")
