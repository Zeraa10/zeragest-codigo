from calendar import monthrange
from datetime import date
from decimal import Decimal
from itertools import groupby

from django.contrib import messages
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from django.core.exceptions import ValidationError
from django.shortcuts import redirect
from django.urls import reverse_lazy
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import FormView, ListView, TemplateView

from apps.pagos import negocios
from apps.reportes.exportar import fecha_celda, respuesta_xlsx
from apps.usuarios.models import Usuario
from apps.usuarios.permisos import RolRequeridoMixin, rol_requerido

from .categorias import CATEGORIAS_FIJAS, NOMBRES_FIJOS
from .forms import CategoriaGastoForm, EditarGastoForm, RegistrarGastoForm
from .models import CategoriaGasto, Gasto
from .services import (
    asegurar_categorias_fijas,
    editar_categoria_gasto,
    editar_gasto,
    registrar_gasto,
)

GESTION = (Usuario.Rol.ENCARGADO_PEDIDOS,)


def _mes_seleccionado(request):
    """Devuelve (año, mes) a partir de ?mes=YYYY-MM, o el mes actual."""
    hoy = date.today()
    valor = request.GET.get("mes", "")
    try:
        anio, mes = valor.split("-")
        return date(int(anio), int(mes), 1)
    except (ValueError, AttributeError):
        return date(hoy.year, hoy.month, 1)


def _dia_seleccionado(request):
    """Día concreto a partir de ?dia=AAAA-MM-DD, o None si no hay/está mal."""
    valor = request.GET.get("dia", "").strip()
    if not valor:
        return None
    try:
        return date.fromisoformat(valor)
    except ValueError:
        return None


def _valor_en_periodo(gasto, desde, hasta):
    """Lo que le cuesta este gasto al período: completo si es diario; si es una
    compra repartida, solo las porciones de esos días."""
    if not gasto.es_repartido:
        return gasto.valor
    return sum((p.valor for p in gasto.porciones.all() if desde <= p.fecha <= hasta), Decimal("0"))


class GastoListView(RolRequeridoMixin, TemplateView):
    roles_permitidos = GESTION
    template_name = "gastos/gasto_list.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        dia = _dia_seleccionado(self.request)
        # Botón «Comidas rápidas»: ?negocio=rapidas deja solo los de ese negocio.
        solo_rapidas = self.request.GET.get("negocio") == negocios.RAPIDAS

        if dia:
            # Filtro por día concreto: manda sobre el mes.
            primero = date(dia.year, dia.month, 1)
            desde = hasta = dia
        else:
            primero = _mes_seleccionado(self.request)
            desde = primero
            hasta = date(
                primero.year, primero.month, monthrange(primero.year, primero.month)[1]
            )

        siguiente_mes = (primero.month % 12) + 1
        siguiente_anio = primero.year + (1 if primero.month == 12 else 0)

        # Los gastos del período y las compras repartidas que le tocan, aunque
        # se hayan hecho antes. Se ven siempre como una sola compra.
        gastos = list(
            Gasto.objects.filter(
                Q(fecha__date__range=(desde, hasta))
                | Q(cubre_desde__lte=hasta, cubre_hasta__gte=desde)
            )
            .filter(**({"negocio": negocios.RAPIDAS} if solo_rapidas else {}))
            .select_related("categoria_gasto", "usuario", "metodo_pago")
            .prefetch_related("porciones")
            .order_by("categoria_gasto__nombre", "-fecha")
        )
        for g in gastos:
            g.en_periodo = _valor_en_periodo(g, desde, hasta)
        grupos = []
        for categoria, items in groupby(gastos, key=lambda g: g.categoria_gasto):
            items = list(items)
            grupos.append(
                {
                    "categoria": categoria,
                    "gastos": items,
                    "total": sum(g.en_periodo for g in items),
                }
            )

        ctx["titulo_seccion"] = "Gastos"
        ctx["dia"] = dia
        ctx["solo_rapidas"] = solo_rapidas
        ctx["hoy_iso"] = date.today().isoformat()
        ctx["mes"] = primero
        ctx["mes_valor"] = primero.strftime("%Y-%m")
        ctx["mes_anterior"] = (
            date(primero.year - 1, 12, 1)
            if primero.month == 1
            else date(primero.year, primero.month - 1, 1)
        ).strftime("%Y-%m")
        ctx["mes_siguiente"] = date(siguiente_anio, siguiente_mes, 1).strftime("%Y-%m")
        ctx["grupos"] = grupos
        ctx["total_periodo"] = sum(g["total"] for g in grupos)
        ctx["num_gastos"] = len(gastos)
        return ctx


class GastoExportarView(GastoListView):
    """Descarga en Excel los gastos del mes (o del día) que se están viendo."""

    def get(self, request, *args, **kwargs):
        ctx = self.get_context_data()
        filas = [[
            "Fecha", "Categoría", "Concepto", "Valor de la compra", "En este período", "Cubre",
            "Origen", "Pagado con", "Negocio", "Registrado por", "Observaciones",
        ]]
        for grupo in ctx["grupos"]:
            for g in grupo["gastos"]:
                cubre = f"{g.cubre_desde:%d/%m/%Y} a {g.cubre_hasta:%d/%m/%Y}" if g.es_repartido else ""
                filas.append([
                    fecha_celda(g.fecha, "%d/%m/%Y"), grupo["categoria"].nombre, g.concepto, g.valor,
                    g.en_periodo, cubre, g.get_origen_display(),
                    g.metodo_pago.nombre if g.metodo_pago else "",
                    g.get_negocio_display(),
                    (g.usuario.get_full_name() or g.usuario.username) if g.usuario else "",
                    g.observaciones or "",
                ])
        filas.append(["", "", "Total", "", ctx["total_periodo"], "", "", "", "", "", ""])
        periodo = ctx["dia"].strftime("%Y%m%d") if ctx["dia"] else ctx["mes_valor"]
        if ctx["solo_rapidas"]:
            periodo += "-comidas-rapidas"
        return respuesta_xlsx(f"gastos-zeragest-{periodo}", [("Gastos", filas)])


class RegistrarGastoView(RolRequeridoMixin, FormView):
    roles_permitidos = ()  # solo ADMINISTRADOR
    template_name = "gastos/gasto_form.html"
    form_class = RegistrarGastoForm
    success_url = reverse_lazy("gastos:gasto_list")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Registrar gasto"
        ctx["modo"] = "crear"
        ctx["recientes"] = (
            Gasto.objects.select_related("categoria_gasto").order_by("-fecha")[:8]
        )
        return ctx

    def form_valid(self, form):
        datos = form.cleaned_data
        try:
            gasto = registrar_gasto(
                categoria_gasto=datos["categoria_gasto"],
                usuario=self.request.user,
                concepto=datos["concepto"],
                valor=datos["valor"],
                fecha=datos["fecha"],
                observaciones=datos["observaciones"] or "",
                metodo_pago=datos["metodo_pago"],
                negocio=datos["negocio"],
                origen=datos["origen"],
                cubre_desde=datos["cubre_desde"],
                cubre_hasta=datos["cubre_hasta"],
            )
        except ValidationError as exc:
            form.add_error(None, exc)
            return self.form_invalid(form)
        messages.success(self.request, f"Gasto «{gasto.concepto}» registrado.")
        return redirect(self.success_url)


class GastoUpdateView(RolRequeridoMixin, FormView):
    # Quien registra un gasto puede corregir una equivocación (valor, medio…).
    roles_permitidos = ()  # solo ADMINISTRADOR
    template_name = "gastos/gasto_form.html"
    form_class = EditarGastoForm

    def dispatch(self, request, *args, **kwargs):
        self.gasto = Gasto.objects.select_related("categoria_gasto").filter(
            pk=kwargs["pk"]
        ).first()
        if self.gasto is None:
            messages.error(request, _("El gasto no existe."))
            return redirect("gastos:gasto_list")
        return super().dispatch(request, *args, **kwargs)

    def get_initial(self):
        # La columna `fecha` es TIMESTAMP sin zona: puede venir naive o aware.
        fecha = self.gasto.fecha
        if timezone.is_aware(fecha):
            fecha = timezone.localtime(fecha)
        return {
            "categoria_gasto": self.gasto.categoria_gasto_id,
            "concepto": self.gasto.concepto,
            "valor": self.gasto.valor,
            "fecha": fecha.date(),
            "observaciones": self.gasto.observaciones,
            "metodo_pago": self.gasto.metodo_pago_id,
            "negocio": self.gasto.negocio,
            "de_la_base": self.gasto.sale_de_la_base,
            "reparte": self.gasto.es_repartido,
            "cubre_desde": self.gasto.cubre_desde,
            "cubre_hasta": self.gasto.cubre_hasta,
        }

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Editar gasto"
        ctx["modo"] = "editar"
        ctx["gasto"] = self.gasto
        return ctx

    def form_valid(self, form):
        datos = form.cleaned_data
        try:
            editar_gasto(
                gasto=self.gasto,
                categoria_gasto=datos["categoria_gasto"],
                concepto=datos["concepto"],
                valor=datos["valor"],
                fecha=datos["fecha"],
                observaciones=datos["observaciones"] or "",
                metodo_pago=datos["metodo_pago"],
                negocio=datos["negocio"],
                origen=datos["origen"],
                cubre_desde=datos["cubre_desde"],
                cubre_hasta=datos["cubre_hasta"],
            )
        except ValidationError as exc:
            form.add_error(None, exc)
            return self.form_invalid(form)
        messages.success(self.request, _("Gasto actualizado."))
        return redirect("gastos:gasto_list")


# --------------------------------------------------------------------------- #
#  Categorías de gasto (solo ADMINISTRADOR)                                    #
# --------------------------------------------------------------------------- #
class CategoriaGastoListView(RolRequeridoMixin, ListView):
    roles_permitidos = ()
    model = CategoriaGasto
    template_name = "gastos/categoria_list.html"
    context_object_name = "categorias"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Categorías de gasto"
        existentes = {c.nombre for c in ctx["categorias"]}
        ctx["fijas"] = CATEGORIAS_FIJAS
        ctx["nombres_fijos"] = NOMBRES_FIJOS
        ctx["faltan"] = [n for n in NOMBRES_FIJOS if n not in existentes]
        return ctx


@require_POST
@rol_requerido()
def categoria_gasto_crear(request):
    """Crea las categorías fijas que falten (no se crean categorías libres)."""
    creadas = asegurar_categorias_fijas()
    if creadas:
        messages.success(request, _("Se crearon %(n)s categorías fijas.") % {"n": creadas})
    else:
        messages.info(request, _("Ya estaban todas las categorías fijas."))
    return redirect("gastos:categoria_list")


class CategoriaGastoUpdateView(RolRequeridoMixin, FormView):
    roles_permitidos = ()
    template_name = "gastos/categoria_form.html"
    form_class = CategoriaGastoForm
    success_url = reverse_lazy("gastos:categoria_list")

    def dispatch(self, request, *args, **kwargs):
        self.categoria = CategoriaGasto.objects.filter(pk=kwargs["pk"]).first()
        if self.categoria is None:
            messages.error(request, _("La categoría no existe."))
            return redirect("gastos:categoria_list")
        return super().dispatch(request, *args, **kwargs)

    def get_initial(self):
        return {
            "nombre": self.categoria.nombre,
            "descripcion": self.categoria.descripcion,
        }

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = f"Editar: {self.categoria.nombre}"
        return ctx

    def form_valid(self, form):
        try:
            editar_categoria_gasto(
                categoria_gasto=self.categoria,
                nombre=form.cleaned_data["nombre"],
                descripcion=form.cleaned_data["descripcion"] or "",
            )
        except ValidationError as exc:
            form.add_error(None, exc)
            return self.form_invalid(form)
        messages.success(self.request, _("Categoría actualizada."))
        return redirect(self.success_url)
