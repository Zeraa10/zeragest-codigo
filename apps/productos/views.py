from xml.etree import ElementTree

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse_lazy
from django.views.decorators.http import require_POST
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import DetailView, ListView, TemplateView, UpdateView
from django.views.generic.edit import CreateView

from apps.reportes.exportar import respuesta_xlsx
from apps.reportes.forms import HistoricoExcelForm as _ExcelForm
from apps.usuarios.models import Usuario
from apps.usuarios.permisos import RolRequeridoMixin, rol_requerido
from apps.usuarios.vistas import FiltroEstadoMixin

from . import carga
from .forms import CategoriaForm, ProductoForm
from .models import Categoria, Producto
from .services import (
    cambiar_disponibilidad,
    crear_categoria,
    crear_producto,
    desactivar_categoria,
    desactivar_producto,
    editar_categoria,
    editar_producto,
    reactivar_categoria,
    reactivar_producto,
)

GESTION = (Usuario.Rol.ENCARGADO_PEDIDOS,)


# --------------------------------------------------------------------------- #
#  Productos                                                                   #
# --------------------------------------------------------------------------- #
class ProductoListView(RolRequeridoMixin, FiltroEstadoMixin, ListView):
    roles_permitidos = GESTION
    model = Producto
    paginate_by = 15
    template_name = "productos/producto_list.html"
    context_object_name = "productos"
    valor_activo = Producto.Estado.ACTIVO

    def get_queryset(self):
        qs = super().get_queryset().select_related("categoria")
        self.q = self.request.GET.get("q", "").strip()
        self.categoria_sel = self.request.GET.get("categoria", "").strip()
        if self.q:
            qs = qs.filter(
                Q(nombre__icontains=self.q) | Q(categoria__nombre__icontains=self.q)
            )
        if self.categoria_sel.isdigit():
            qs = qs.filter(categoria_id=int(self.categoria_sel))
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Productos"
        ctx["q"] = self.q
        # Solo las categorías activas (y la elegida, si se llegó con un enlace a una inactiva).
        filtro = Q(estado=Categoria.Estado.ACTIVA)
        if self.categoria_sel.isdigit():
            filtro |= Q(pk=int(self.categoria_sel))
        ctx["categorias"] = Categoria.objects.filter(filtro).order_by("nombre")
        ctx["categoria_sel"] = self.categoria_sel
        return ctx


class ProductoDetailView(RolRequeridoMixin, DetailView):
    roles_permitidos = GESTION
    model = Producto
    template_name = "productos/producto_detail.html"
    context_object_name = "producto"
    queryset = Producto.objects.select_related("categoria")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = self.object.nombre
        return ctx


class ProductoCreateView(RolRequeridoMixin, CreateView):
    roles_permitidos = GESTION
    model = Producto
    form_class = ProductoForm
    template_name = "productos/producto_form.html"
    success_url = reverse_lazy("productos:producto_list")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Nuevo producto"
        ctx["modo"] = "crear"
        return ctx

    def form_valid(self, form):
        datos = form.cleaned_data
        try:
            producto = crear_producto(
                categoria=datos["categoria"],
                nombre=datos["nombre"],
                precio=datos["precio"],
                descripcion=datos["descripcion"],
                disponible=datos["disponible"],
            )
        except ValidationError as exc:
            form.add_error(None, exc)
            return self.form_invalid(form)
        messages.success(self.request, f"Producto «{producto.nombre}» creado.")
        return redirect("productos:producto_detail", pk=producto.pk)


class ProductoUpdateView(RolRequeridoMixin, UpdateView):
    roles_permitidos = GESTION
    model = Producto
    form_class = ProductoForm
    template_name = "productos/producto_form.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = f"Editar: {self.object.nombre}"
        ctx["modo"] = "editar"
        return ctx

    def form_valid(self, form):
        datos = form.cleaned_data
        try:
            producto = editar_producto(
                producto=self.object,
                categoria=datos["categoria"],
                nombre=datos["nombre"],
                precio=datos["precio"],
                descripcion=datos["descripcion"],
                disponible=datos["disponible"],
            )
        except ValidationError as exc:
            form.add_error(None, exc)
            return self.form_invalid(form)
        messages.success(self.request, f"Producto «{producto.nombre}» actualizado.")
        return redirect("productos:producto_detail", pk=producto.pk)


@require_POST
@rol_requerido(*GESTION)
def producto_alternar_disponibilidad(request, pk):
    producto = get_object_or_404(Producto, pk=pk)
    try:
        cambiar_disponibilidad(producto, not producto.disponible)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        estado = "disponible" if producto.disponible else "no disponible"
        messages.success(request, f"«{producto.nombre}» ahora está {estado}.")
    return redirect(request.POST.get("next") or "productos:producto_list")


@require_POST
@rol_requerido()  # solo ADMINISTRADOR
def producto_desactivar(request, pk):
    producto = get_object_or_404(Producto, pk=pk, estado=Producto.Estado.ACTIVO)
    try:
        desactivar_producto(producto)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(request, f"Producto «{producto.nombre}» desactivado.")
    return redirect("productos:producto_list")


@require_POST
@rol_requerido(*GESTION)
def producto_reactivar(request, pk):
    producto = get_object_or_404(Producto, pk=pk, estado=Producto.Estado.INACTIVO)
    try:
        reactivar_producto(producto)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(request, f"Producto «{producto.nombre}» reactivado.")
    return redirect("productos:producto_detail", pk=pk)


# --------------------------------------------------------------------------- #
#  Categorías                                                                  #
# --------------------------------------------------------------------------- #
class CategoriaListView(RolRequeridoMixin, FiltroEstadoMixin, ListView):
    roles_permitidos = GESTION
    model = Categoria
    paginate_by = 15
    template_name = "productos/categoria_list.html"
    context_object_name = "categorias"
    valor_activo = Categoria.Estado.ACTIVA

    def get_queryset(self):
        return (
            super()
            .get_queryset()
            .annotate(
                num_productos=Count(
                    "productos",
                    filter=Q(productos__estado=Producto.Estado.ACTIVO),
                )
            )
            .order_by("nombre")
        )

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Categorías"
        return ctx


class CategoriaCreateView(RolRequeridoMixin, CreateView):
    roles_permitidos = GESTION
    model = Categoria
    form_class = CategoriaForm
    template_name = "productos/categoria_form.html"
    success_url = reverse_lazy("productos:categoria_list")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Nueva categoría"
        ctx["modo"] = "crear"
        return ctx

    def form_valid(self, form):
        datos = form.cleaned_data
        try:
            categoria = crear_categoria(
                nombre=datos["nombre"], descripcion=datos["descripcion"] or ""
            )
        except ValidationError as exc:
            form.add_error(None, exc)
            return self.form_invalid(form)
        messages.success(self.request, f"Categoría «{categoria.nombre}» creada.")
        return redirect(self.success_url)


class CategoriaUpdateView(RolRequeridoMixin, UpdateView):
    roles_permitidos = GESTION
    model = Categoria
    form_class = CategoriaForm
    template_name = "productos/categoria_form.html"
    success_url = reverse_lazy("productos:categoria_list")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = f"Editar: {self.object.nombre}"
        ctx["modo"] = "editar"
        return ctx

    def form_valid(self, form):
        datos = form.cleaned_data
        try:
            categoria = editar_categoria(
                categoria=self.object,
                nombre=datos["nombre"],
                descripcion=datos["descripcion"] or "",
            )
        except ValidationError as exc:
            form.add_error(None, exc)
            return self.form_invalid(form)
        messages.success(self.request, f"Categoría «{categoria.nombre}» actualizada.")
        return redirect(self.success_url)


@require_POST
@rol_requerido()  # solo ADMINISTRADOR
def categoria_desactivar(request, pk):
    categoria = get_object_or_404(Categoria, pk=pk, estado=Categoria.Estado.ACTIVA)
    try:
        desactivar_categoria(categoria)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(request, f"Categoría «{categoria.nombre}» desactivada.")
    return redirect("productos:categoria_list")


@require_POST
@rol_requerido(*GESTION)
def categoria_reactivar(request, pk):
    categoria = get_object_or_404(Categoria, pk=pk, estado=Categoria.Estado.INACTIVA)
    reactivar_categoria(categoria)
    messages.success(request, f"Categoría «{categoria.nombre}» reactivada.")
    return redirect("productos:categoria_list")


# --------------------------------------------------------------------------- #
#  Carga masiva desde Excel (solo ADMINISTRADOR)                               #
# --------------------------------------------------------------------------- #
SESION_PRODUCTOS = "productos_previa"


class ProductosCargarView(RolRequeridoMixin, TemplateView):
    """Paso 1: subir el Excel (la previa queda en la sesión). Paso 2: revisar y confirmar."""

    roles_permitidos = ()
    template_name = "productos/producto_cargar.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        previa = self.request.session.get(SESION_PRODUCTOS)
        ctx["titulo_seccion"] = _("Cargar productos")
        ctx.setdefault("form", ProductosExcelForm())
        ctx["previa"] = previa
        ctx["resumen"] = carga.resumen(previa) if previa else None
        return ctx

    def post(self, request, *args, **kwargs):
        accion = request.POST.get("accion")
        if accion == "descartar":
            request.session.pop(SESION_PRODUCTOS, None)
            return redirect("productos:producto_cargar")
        if accion == "confirmar":
            previa = request.session.get(SESION_PRODUCTOS)
            if not previa:
                messages.error(request, _("No hay un Excel pendiente por cargar."))
                return redirect("productos:producto_cargar")
            try:
                r = carga.cargar_productos(previa=previa)
            except ValidationError as e:
                for m in e.messages:
                    messages.error(request, m)
                return redirect("productos:producto_cargar")
            request.session.pop(SESION_PRODUCTOS, None)
            messages.success(
                request,
                _("Productos cargados: %(c)s nuevos y %(a)s actualizados. Ítems del menú del bot enlazados: %(e)s.")
                % {"c": r["creados"], "a": r["actualizados"], "e": r["enlazados"]},
            )
            if r["sin_enlace"]:
                messages.warning(
                    request,
                    _("Enlaza a mano en WhatsApp → Franjas → Productos: %(i)s.") % {"i": ", ".join(r["sin_enlace"])},
                )
            return redirect("productos:producto_list")

        form = ProductosExcelForm(request.POST, request.FILES)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))
        archivo = form.cleaned_data["archivo"]
        try:
            previa = carga.leer_productos(archivo.read(), nombre_archivo=archivo.name)
        except (ValidationError, ElementTree.ParseError, KeyError) as e:
            form.add_error(
                "archivo", e.messages[0] if isinstance(e, ValidationError) else _("No pude leer el Excel. Usa la plantilla.")
            )
            return self.render_to_response(self.get_context_data(form=form))
        request.session[SESION_PRODUCTOS] = previa
        return redirect("productos:producto_cargar")


class ProductosPlantillaView(RolRequeridoMixin, View):
    roles_permitidos = ()

    def get(self, request, *args, **kwargs):
        filas = [carga.COLUMNAS] + [
            [p.categoria.nombre, p.nombre, p.precio, p.descripcion or ""]
            for p in Producto.objects.select_related("categoria").filter(estado=Producto.Estado.ACTIVO)
            .order_by("categoria__nombre", "nombre")
        ]
        return respuesta_xlsx("productos", [("Productos", filas)])


class ProductosExcelForm(_ExcelForm):
    """Mismo archivo .xlsx (máx. 5 MB) que el histórico, con otro texto de ayuda."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["archivo"].label = _("Excel de productos (.xlsx)")
        self.fields["archivo"].help_text = _("Columnas: Categoría, Producto, Precio y Descripción (opcional). Máximo 5 MB.")
