from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse_lazy
from django.views.decorators.http import require_POST
from django.views.generic import DetailView, ListView, UpdateView
from django.views.generic.edit import CreateView

from apps.pagos.models import MovimientoCuenta, SaldoAFavor
from apps.pagos.saldos_favor import pendientes_por_cliente
from apps.reportes.exportar import fecha_celda, respuesta_xlsx
from apps.usuarios.models import Usuario
from apps.usuarios.permisos import RolRequeridoMixin, rol_requerido
from apps.usuarios.vistas import FiltroEstadoMixin

from .forms import ClienteCrearForm, ClienteEditarForm
from .models import Cliente
from .services import (
    activar_cuenta_acumulada,
    crear_cliente,
    cuenta_por_dias,
    desactivar_cliente,
    desactivar_cuenta_acumulada,
    editar_cliente,
    reactivar_cliente,
    texto_cuenta,
)

GESTION = (Usuario.Rol.ENCARGADO_PEDIDOS,)
# Con cuenta acumulada pero sin celular: no pueden pedir su cuenta por
# WhatsApp ni les llega el recordatorio de saldo.
_Q_CUENTA_SIN_TELEFONO = Q(cuenta_acumulada_activa=True) & (Q(telefono__isnull=True) | Q(telefono=""))


class ClienteListView(RolRequeridoMixin, FiltroEstadoMixin, ListView):
    roles_permitidos = GESTION
    model = Cliente
    paginate_by = 20
    template_name = "clientes/cliente_list.html"
    context_object_name = "clientes"
    valor_activo = Cliente.Estado.ACTIVO

    def get_queryset(self):
        qs = super().get_queryset()
        self.q = self.request.GET.get("q", "").strip()
        if self.q:
            qs = qs.filter(
                Q(nombre_o_referencia__icontains=self.q) | Q(telefono__icontains=self.q)
            )
        self.saldo = self.request.GET.get("saldo") == "si"
        if self.saldo:
            qs = qs.filter(saldo_pendiente__gt=0)
        self.sin_telefono = self.request.GET.get("sin_tel") == "si"
        if self.sin_telefono:
            qs = qs.filter(_Q_CUENTA_SIN_TELEFONO)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Clientes"
        ctx["q"] = self.q
        ctx["saldo"] = self.saldo
        ctx["sin_telefono"] = self.sin_telefono
        ctx["n_sin_telefono"] = Cliente.objects.filter(
            _Q_CUENTA_SIN_TELEFONO, estado=Cliente.Estado.ACTIVO
        ).count()
        return ctx


class ClienteExportarView(ClienteListView):
    """Descarga en Excel la misma lista que se ve (búsqueda, «con saldo»,
    activos/todos), sin paginar."""

    def get(self, request, *args, **kwargs):
        filas = [[
            "Referencia", "Nombre o referencia", "Teléfono", "Saldo pendiente",
            "Cuenta acumulada", "Estado", "Registrado", "Observaciones",
        ]]
        for c in self.get_queryset():
            filas.append([
                c.codigo, c.nombre_o_referencia, c.telefono or "", c.saldo_pendiente,
                c.cuenta_acumulada_activa, c.get_estado_display(),
                fecha_celda(c.fecha_registro, "%d/%m/%Y"), c.observaciones or "",
            ])
        return respuesta_xlsx("clientes-zeragest", [("Clientes", filas)])


class ClienteDetailView(RolRequeridoMixin, DetailView):
    roles_permitidos = GESTION
    model = Cliente
    template_name = "clientes/cliente_detail.html"
    context_object_name = "cliente"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        cliente = self.object
        ctx["titulo_seccion"] = cliente.nombre_o_referencia
        ctx["movimientos"] = (
            MovimientoCuenta.objects.filter(cliente=cliente)
            .select_related("pedido", "pago")
            .order_by("-fecha")[:50]
        )
        ctx["pedidos"] = cliente.pedidos.order_by("-fecha")[:20]
        ctx["le_debemos"] = pendientes_por_cliente([cliente.pk]).get(cliente.pk)
        ctx["saldos_favor"] = SaldoAFavor.objects.filter(
            cliente_id=cliente.pk, estado=SaldoAFavor.Estado.PENDIENTE
        )
        if cliente.cuenta_acumulada_activa or cliente.saldo_pendiente > 0:
            from apps.whatsapp_bot.services import nombre_negocio

            cuenta = cuenta_por_dias(cliente)
            ctx["cuenta"] = cuenta
            ctx["cuenta_texto"] = texto_cuenta(
                cuenta, nombre=cliente.nombre_o_referencia, negocio=nombre_negocio()
            )
        return ctx


class ClienteCreateView(RolRequeridoMixin, CreateView):
    roles_permitidos = GESTION
    model = Cliente
    form_class = ClienteCrearForm
    template_name = "clientes/cliente_form.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Nuevo cliente"
        ctx["modo"] = "crear"
        return ctx

    def form_valid(self, form):
        datos = form.cleaned_data
        try:
            cliente = crear_cliente(
                nombre_o_referencia=datos["nombre_o_referencia"],
                telefono=datos["telefono"] or "",
                cuenta_acumulada_activa=datos["cuenta_acumulada_activa"],
                observaciones=datos["observaciones"] or "",
                tiene_acuerdo=datos["tiene_acuerdo"],
                precio_menu_acordado=datos["precio_menu_acordado"],
            )
        except ValidationError as exc:
            form.add_error(None, exc)
            return self.form_invalid(form)
        messages.success(self.request, f"Cliente «{cliente.nombre_o_referencia}» creado.")
        return redirect("clientes:cliente_detail", pk=cliente.pk)


class ClienteUpdateView(RolRequeridoMixin, UpdateView):
    roles_permitidos = GESTION
    model = Cliente
    form_class = ClienteEditarForm
    template_name = "clientes/cliente_form.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = f"Editar: {self.object.nombre_o_referencia}"
        ctx["modo"] = "editar"
        return ctx

    def form_valid(self, form):
        datos = form.cleaned_data
        try:
            cliente = editar_cliente(
                cliente=self.object,
                nombre_o_referencia=datos["nombre_o_referencia"],
                telefono=datos["telefono"] or "",
                observaciones=datos["observaciones"] or "",
                tiene_acuerdo=datos["tiene_acuerdo"],
                precio_menu_acordado=datos["precio_menu_acordado"],
            )
        except ValidationError as exc:
            form.add_error(None, exc)
            return self.form_invalid(form)
        messages.success(self.request, f"Cliente «{cliente.nombre_o_referencia}» actualizado.")
        return redirect("clientes:cliente_detail", pk=cliente.pk)


@require_POST
@rol_requerido(*GESTION)
def cliente_rapido(request):
    """Alta rápida desde «Nuevo pedido» (fetch): crea el cliente y devuelve
    JSON con su id y la etiqueta para agregarlo al selector sin recargar.
    Con error devuelve 400 y la lista de mensajes."""
    form = ClienteCrearForm(request.POST)
    if not form.is_valid():
        errores = [e for lista in form.errors.values() for e in lista]
        return JsonResponse({"errores": errores}, status=400)
    datos = form.cleaned_data
    try:
        cliente = crear_cliente(
            nombre_o_referencia=datos["nombre_o_referencia"],
            telefono=datos["telefono"] or "",
            cuenta_acumulada_activa=datos["cuenta_acumulada_activa"],
            observaciones=datos["observaciones"] or "",
        )
    except ValidationError as exc:
        return JsonResponse({"errores": exc.messages}, status=400)
    etiqueta = cliente.nombre_o_referencia
    if cliente.telefono:
        etiqueta = f"{etiqueta} · {cliente.telefono}"
    return JsonResponse({"id": cliente.pk, "texto": etiqueta}, status=201)


@require_POST
@rol_requerido(*GESTION)
def cliente_cuenta(request, pk):
    cliente = get_object_or_404(Cliente, pk=pk)
    try:
        if cliente.cuenta_acumulada_activa:
            desactivar_cuenta_acumulada(cliente)
            accion = "desactivada"
        else:
            activar_cuenta_acumulada(cliente)
            accion = "activada"
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(
            request, f"«{cliente.nombre_o_referencia}»: cuenta acumulada {accion}."
        )
    return redirect(request.POST.get("next") or "clientes:cliente_list")


@require_POST
@rol_requerido()  # solo ADMINISTRADOR
def cliente_desactivar(request, pk):
    cliente = get_object_or_404(Cliente, pk=pk, estado=Cliente.Estado.ACTIVO)
    try:
        desactivar_cliente(cliente)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(
            request, f"Cliente «{cliente.nombre_o_referencia}» desactivado."
        )
    return redirect("clientes:cliente_list")


@require_POST
@rol_requerido(*GESTION)
def cliente_reactivar(request, pk):
    cliente = get_object_or_404(Cliente, pk=pk, estado=Cliente.Estado.INACTIVO)
    reactivar_cliente(cliente)
    messages.success(
        request, f"Cliente «{cliente.nombre_o_referencia}» reactivado."
    )
    return redirect("clientes:cliente_detail", pk=pk)
