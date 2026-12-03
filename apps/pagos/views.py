from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from xml.etree import ElementTree

from django.contrib import messages
from django.utils.translation import gettext_lazy as _
from django.core.exceptions import ValidationError
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse, reverse_lazy
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from django.views.generic import FormView, ListView, TemplateView

from apps.clientes.models import Cliente
from apps.pedidos.models import Pedido
from apps.preferencias.constantes import formatear_dinero
from apps.reportes.exportar import fecha_celda, respuesta_xlsx
from apps.reportes.forms import HistoricoExcelForm
from apps.usuarios.models import Usuario
from apps.usuarios.permisos import RolRequeridoMixin, rol_requerido

from . import saldos_excel
from . import saldos_favor
from . import negocios
from .caja import (
    base_sugerida,
    billete_de_pedido,
    cierre_desactualizado,
    debe_haber,
    es_cierre_anterior,
    guardar_cierre,
    ids_metodos_efectivo,
    resumen_caja,
    resumen_mes,
)
from .forms import (
    CierreCajaForm,
    MetodoPagoForm,
    RegistrarPagoForm,
    SaldoAFavorForm,
    SaldoInicialForm,
)
from .models import CierreCaja, MetodoPago, Pago, SaldoAFavor
from .services import (
    crear_metodo_pago,
    desactivar_metodo_pago,
    reactivar_metodo_pago,
    registrar_abono_cuenta,
    registrar_pago_pedido,
    registrar_saldo_inicial,
    saldos_iniciales,
)

GESTION = (Usuario.Rol.ENCARGADO_PEDIDOS,)


class PagoListView(RolRequeridoMixin, ListView):
    roles_permitidos = GESTION
    model = Pago
    paginate_by = 25
    template_name = "pagos/pago_list.html"
    context_object_name = "pagos"

    def get_queryset(self):
        qs = Pago.objects.select_related("cliente", "metodo_pago", "pedido").order_by("-fecha")
        self.q = self.request.GET.get("q", "").strip()
        self.tipo = self.request.GET.get("tipo", "")
        if self.q:
            qs = qs.filter(cliente__nombre_o_referencia__icontains=self.q)
        if self.tipo in Pago.Tipo.values:
            qs = qs.filter(tipo=self.tipo)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Pagos"
        ctx["q"] = self.q
        ctx["tipo_sel"] = self.tipo
        ctx["tipos"] = Pago.Tipo.choices
        ctx["le_debemos_n"] = saldos_favor.saldos_pendientes().count()
        return ctx


class PagoExportarView(PagoListView):
    """Descarga en Excel los pagos de la lista (búsqueda y tipo), sin paginar."""

    def get(self, request, *args, **kwargs):
        filas = [["Fecha", "Cliente", "Tipo", "Método", "Valor", "Pedido", "Observaciones"]]
        for pago in self.get_queryset():
            filas.append([
                fecha_celda(pago.fecha), pago.cliente.nombre_o_referencia, pago.get_tipo_display(),
                pago.metodo_pago.nombre, pago.valor,
                f"#{pago.pedido_id}" if pago.pedido_id else "", pago.observaciones or "",
            ])
        return respuesta_xlsx("pagos-zeragest", [("Pagos", filas)])


class RegistrarPagoView(RolRequeridoMixin, FormView):
    roles_permitidos = GESTION
    template_name = "pagos/pago_form.html"
    form_class = RegistrarPagoForm
    success_url = reverse_lazy("pagos:pago_list")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Registrar pago"
        ctx["recientes"] = (
            Pago.objects.select_related("cliente", "metodo_pago").order_by("-fecha")[:8]
        )
        ctx["pedido_cliente"] = {
            str(p.id): p.cliente_id
            for p in Pedido.objects.exclude(estado=Pedido.Estado.CANCELADO)
        }
        # Billete que el cliente dijo tener (pedidos del bot) → precarga «Recibió».
        ctx["pedido_billete"] = {
            str(p.id): float(b)
            for p in Pedido.objects.exclude(estado=Pedido.Estado.CANCELADO).filter(
                observaciones__contains="Paga con $"
            ).only("id", "observaciones")
            if (b := billete_de_pedido(p))
        }
        ctx["ids_efectivo"] = ids_metodos_efectivo()
        # En «Abono a cuenta» solo se ofrecen los clientes con cuenta activa.
        ctx["clientes_con_cuenta"] = list(
            Cliente.objects.filter(
                estado=Cliente.Estado.ACTIVO, cuenta_acumulada_activa=True
            ).values_list("id", flat=True)
        )
        return ctx

    def form_valid(self, form):
        datos = form.cleaned_data
        try:
            if datos["tipo"] == Pago.Tipo.PAGO_PEDIDO:
                registrar_pago_pedido(
                    pedido=datos["pedido"],
                    metodo_pago=datos["metodo_pago"],
                    valor=datos["valor"],
                    observaciones=datos["observaciones"] or "",
                )
            else:
                registrar_abono_cuenta(
                    cliente=datos["cliente"],
                    metodo_pago=datos["metodo_pago"],
                    valor=datos["valor"],
                    observaciones=datos["observaciones"] or "",
                )
        except ValidationError as exc:
            form.add_error(None, exc)
            return self.form_invalid(form)
        messages.success(self.request, _("Pago registrado."))
        return redirect(self.success_url)


# --------------------------------------------------------------------------- #
#  Cierre de caja                                                              #
# --------------------------------------------------------------------------- #
def _dia_de(valor):
    """`AAAA-MM-DD` → fecha; una fecha futura o mal escrita vuelve a hoy."""
    hoy = date.today()
    try:
        dia = date.fromisoformat(valor or "")
    except ValueError:
        return hoy
    return min(dia, hoy)


def _sin_centavos(valor):
    """Para que un campo muestre 100000 y no 100000,00."""
    if valor is not None and valor == valor.to_integral_value():
        return valor.to_integral_value()
    return valor


class CierreCajaView(RolRequeridoMixin, TemplateView):
    """Resumen del día para cuadrar la caja: cuánto debe haber en cada medio
    de pago, el cuadre del efectivo (con vueltas), vendido, por cobrar y
    gastos. `?fecha=AAAA-MM-DD` (por defecto hoy) y `?negocio=rapidas` para el
    cierre aparte de comidas rápidas. El POST guarda el cierre del día con
    `guardar_cierre`."""

    roles_permitidos = GESTION
    template_name = "pagos/cierre_caja.html"

    def get_context_data(self, form=None, **kwargs):
        ctx = super().get_context_data(**kwargs)
        hoy = date.today()
        dia = kwargs.get("dia") or _dia_de(self.request.GET.get("fecha"))
        negocio = kwargs.get("negocio") or negocios.negocio_valido(self.request.GET.get("negocio"))
        caja = resumen_caja(dia, negocio)
        cierre = CierreCaja.objects.select_related("usuario").filter(fecha=dia, negocio=negocio).first()
        if form is None:
            if cierre:
                inicial = {
                    "base": _sin_centavos(cierre.base),
                    "contado": _sin_centavos(cierre.contado),
                    "deja_base": _sin_centavos(cierre.deja_base),
                    "observaciones": cierre.observaciones,
                }
            else:
                # La base se mantiene igual día a día, salvo que se cambie.
                sugerida = _sin_centavos(base_sugerida(dia, negocio))
                inicial = {"base": sugerida, "deja_base": sugerida}
            form = CierreCajaForm(initial=inicial)
        ctx["titulo_seccion"] = _("Cierre de caja")
        ctx["negocio"] = negocio
        ctx["es_rapidas"] = negocio == negocios.RAPIDAS
        ctx["metodo_anterior"] = es_cierre_anterior(dia)
        ctx["dia_de_rapidas"] = negocios.es_dia_de_rapidas(dia)
        ctx["dia"] = dia
        ctx["hoy"] = hoy
        ctx["dia_anterior"] = dia - timedelta(days=1)
        ctx["dia_siguiente"] = dia + timedelta(days=1) if dia < hoy else None
        ctx["caja"] = caja
        ctx["cierre"] = cierre
        ctx["cierre_desactualizado"] = bool(cierre and cierre_desactualizado(cierre, caja))
        ctx["form"] = form
        try:
            base = Decimal(str(form["base"].value() or 0))
        except InvalidOperation:
            base = Decimal("0")
        ctx["base"] = base
        ctx["esperado_efectivo"] = debe_haber(
            base=base, gastos_base=caja["gastos_base"], efectivo=caja["efectivo"],
            vueltas_pendientes=caja["vueltas_pendientes"],
        )
        ctx["historial"] = CierreCaja.objects.select_related("usuario").filter(negocio=negocio)[:15]
        ctx["mes"] = resumen_mes(dia, negocio)
        return ctx

    def post(self, request, *args, **kwargs):
        dia = _dia_de(request.POST.get("fecha"))
        negocio = negocios.negocio_valido(request.POST.get("negocio"))
        form = CierreCajaForm(request.POST)
        if form.is_valid():
            d = form.cleaned_data
            try:
                cierre = guardar_cierre(
                    dia=dia,
                    base=d["base"],
                    contado=d["contado"],
                    deja_base=d["deja_base"],
                    observaciones=d["observaciones"],
                    usuario=request.user,
                    negocio=negocio,
                )
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                if cierre.diferencia == 0:
                    messages.success(request, _("Cierre guardado. La caja cuadra."))
                else:
                    messages.warning(request, _("Cierre guardado con diferencia en el efectivo."))
                return redirect(f"{reverse('pagos:cierre_caja')}?fecha={dia.isoformat()}&negocio={negocio}")
        return self.render_to_response(self.get_context_data(form=form, dia=dia, negocio=negocio))


# --------------------------------------------------------------------------- #
#  Saldo inicial (deudas que venían del Excel)                                 #
# --------------------------------------------------------------------------- #
class SaldoInicialView(RolRequeridoMixin, FormView):
    roles_permitidos = ()  # solo ADMINISTRADOR
    template_name = "pagos/saldo_inicial.html"
    form_class = SaldoInicialForm
    success_url = reverse_lazy("pagos:saldo_inicial")

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["clientes"] = (
            Cliente.objects.filter(estado=Cliente.Estado.ACTIVO, cuenta_acumulada_activa=True)
            .exclude(pk__in=saldos_iniciales().values("cliente_id"))
            .order_by("nombre_o_referencia")
        )
        return kwargs

    def get_initial(self):
        return {"fecha_corte": date.today()}

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        cargados = saldos_iniciales().select_related("cliente").order_by("cliente__nombre_o_referencia")
        ctx["titulo_seccion"] = "Saldo inicial"
        ctx["cargados"] = cargados
        ctx["total_cargado"] = cargados.aggregate(total=Sum("valor"))["total"] or 0
        return ctx

    def form_valid(self, form):
        datos = form.cleaned_data
        try:
            registrar_saldo_inicial(
                cliente=datos["cliente"],
                valor=datos["valor"],
                fecha_corte=datos["fecha_corte"],
                observaciones=datos["observaciones"] or "",
            )
        except ValidationError as exc:
            form.add_error(None, exc)
            return self.form_invalid(form)
        messages.success(
            self.request,
            f"Saldo inicial cargado a «{datos['cliente'].nombre_o_referencia}».",
        )
        return redirect(self.success_url)


SESION_SALDOS = "saldos_excel_previa"


class SaldosExcelForm(HistoricoExcelForm):
    """Mismo archivo .xlsx (máx. 5 MB) que el histórico, con otro texto de ayuda."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["archivo"].label = _("Excel de cuentas de clientes (.xlsx)")
        self.fields["archivo"].help_text = _("Una hoja por cliente, con columnas FECHA, VALOR y TOTAL. Máximo 5 MB.")


class SaldosExcelView(RolRequeridoMixin, TemplateView):
    """Saldos iniciales de todos los clientes desde el Excel de cuentas (una
    hoja por cliente). Paso 1: subir y revisar. Paso 2: marcar y cargar."""

    roles_permitidos = ()  # solo ADMINISTRADOR
    template_name = "pagos/saldos_excel.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        previa = self.request.session.get(SESION_SALDOS)
        ctx["titulo_seccion"] = _("Saldos desde Excel")
        ctx.setdefault("form", SaldosExcelForm())
        ctx["previa"] = previa
        ctx["resumen"] = saldos_excel.resumen(previa) if previa else None
        ctx["hoy"] = date.today()
        return ctx

    def post(self, request, *args, **kwargs):
        accion = request.POST.get("accion")
        if accion == "descartar":
            request.session.pop(SESION_SALDOS, None)
            return redirect("pagos:saldos_excel")
        if accion == "confirmar":
            previa = request.session.get(SESION_SALDOS)
            if not previa:
                messages.error(request, _("No hay un Excel pendiente por cargar."))
                return redirect("pagos:saldos_excel")
            try:
                fecha_corte = date.fromisoformat(request.POST.get("fecha_corte", ""))
            except ValueError:
                messages.error(request, _("Escribe una fecha de corte válida."))
                return redirect("pagos:saldos_excel")
            try:
                r = saldos_excel.cargar_saldos(
                    previa=previa, hojas=request.POST.getlist("hojas"), fecha_corte=fecha_corte
                )
            except ValidationError as e:
                for m in e.messages:
                    messages.error(request, m)
                return redirect("pagos:saldos_excel")
            request.session.pop(SESION_SALDOS, None)
            messages.success(
                request,
                _("Listo: %(s)s saldos cargados por %(t)s, %(c)s clientes nuevos y %(z)s cuentas en cero.")
                % {"s": r["saldos"], "t": formatear_dinero(r["total"]),
                   "c": r["clientes_nuevos"], "z": r["en_cero"]},
            )
            return redirect("pagos:saldo_inicial")

        form = SaldosExcelForm(request.POST, request.FILES)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))
        archivo = form.cleaned_data["archivo"]
        try:
            previa = saldos_excel.leer_saldos(archivo.read(), nombre_archivo=archivo.name)
        except (ValidationError, ElementTree.ParseError, KeyError) as e:
            form.add_error(
                "archivo", e.messages[0] if isinstance(e, ValidationError) else _("No pude leer el Excel.")
            )
            return self.render_to_response(self.get_context_data(form=form))
        request.session[SESION_SALDOS] = previa
        return redirect("pagos:saldos_excel")


# --------------------------------------------------------------------------- #
#  Métodos de pago                                                             #
# --------------------------------------------------------------------------- #
class SaldoAFavorListView(RolRequeridoMixin, ListView):
    """Lo que le debemos a los clientes, cada registro con su pedido."""

    roles_permitidos = GESTION
    paginate_by = 25
    template_name = "pagos/saldo_favor_list.html"
    context_object_name = "saldos"

    def get_queryset(self):
        self.q = self.request.GET.get("q", "").strip()
        self.ver = self.request.GET.get("ver", "")
        if self.ver == "cerrados":
            qs = SaldoAFavor.objects.exclude(estado=SaldoAFavor.Estado.PENDIENTE)
        else:
            qs = saldos_favor.saldos_pendientes()
        if self.q:
            ids = Cliente.objects.filter(nombre_o_referencia__icontains=self.q).values_list("pk", flat=True)
            qs = qs.filter(cliente_id__in=list(ids))
        self.filtrados = qs
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = _("Le debemos a clientes")
        ctx["q"] = self.q
        ctx["ver"] = self.ver
        ctx["saldos"] = saldos_favor.adjuntar_datos(ctx["saldos"])
        if self.ver != "cerrados":
            ctx["total"] = saldos_favor.total_pendiente(self.filtrados)
        return ctx


def _volver_a_saldos(request):
    destino = request.POST.get("next", "")
    if destino and url_has_allowed_host_and_scheme(
        destino, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(destino)
    return redirect("pagos:saldo_favor_list")


@require_POST
@rol_requerido(*GESTION)
def saldo_anotar(request, pedido_pk):
    pedido = get_object_or_404(Pedido, pk=pedido_pk)
    form = SaldoAFavorForm(request.POST)
    if not form.is_valid():
        errores = [e for lista in form.errors.values() for e in lista]
        messages.error(request, "; ".join(errores))
        return redirect("pedidos:pedido_detail", pk=pedido.pk)
    try:
        saldos_favor.anotar_saldo(
            pedido=pedido,
            tipo=form.cleaned_data["tipo"],
            valor=form.cleaned_data["valor"],
            metodo_pago=form.cleaned_data["metodo_pago"],
            nota=form.cleaned_data["nota"],
            usuario=request.user,
        )
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(request, _("Quedó anotado lo que le debemos al cliente."))
    return redirect("pedidos:pedido_detail", pk=pedido.pk)


@require_POST
@rol_requerido(*GESTION)
def saldo_entregar(request, pk):
    saldo = get_object_or_404(SaldoAFavor, pk=pk)
    try:
        saldos_favor.entregar_saldo(saldo=saldo, usuario=request.user)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(request, _("Quedó como entregado al cliente."))
    return _volver_a_saldos(request)


@require_POST
@rol_requerido(*GESTION)
def saldo_usar(request, pk):
    saldo = get_object_or_404(SaldoAFavor, pk=pk)
    pedido = get_object_or_404(Pedido, pk=request.POST.get("pedido") or 0)
    try:
        saldos_favor.usar_saldo_en_pedido(saldo=saldo, pedido=pedido, usuario=request.user)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(request, _("Se descontó de este pedido."))
    return redirect("pedidos:pedido_detail", pk=pedido.pk)


@require_POST
@rol_requerido(*GESTION)
def saldo_anular(request, pk):
    saldo = get_object_or_404(SaldoAFavor, pk=pk)
    try:
        saldos_favor.anular_saldo(saldo=saldo, usuario=request.user)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(request, _("Registro anulado."))
    return _volver_a_saldos(request)


class MetodoPagoListView(RolRequeridoMixin, ListView):
    roles_permitidos = ()  # solo ADMINISTRADOR
    model = MetodoPago
    template_name = "pagos/metodo_list.html"
    context_object_name = "metodos"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Métodos de pago"
        ctx["form"] = kwargs.get("form") or MetodoPagoForm()
        return ctx


@require_POST
@rol_requerido()  # solo ADMINISTRADOR
def metodo_crear(request):
    form = MetodoPagoForm(request.POST)
    if form.is_valid():
        try:
            metodo = crear_metodo_pago(nombre=form.cleaned_data["nombre"])
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        else:
            messages.success(request, f"Método «{metodo.nombre}» creado.")
    else:
        messages.error(request, _("Escribe un nombre para el método."))
    return redirect("pagos:metodo_list")


@require_POST
@rol_requerido()  # solo ADMINISTRADOR
def metodo_alternar(request, pk):
    metodo = get_object_or_404(MetodoPago, pk=pk)
    if metodo.estado == MetodoPago.Estado.ACTIVO:
        desactivar_metodo_pago(metodo)
        messages.success(request, f"«{metodo.nombre}» desactivado.")
    else:
        reactivar_metodo_pago(metodo)
        messages.success(request, f"«{metodo.nombre}» reactivado.")
    return redirect("pagos:metodo_list")
