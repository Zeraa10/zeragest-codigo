import hashlib
from datetime import date, datetime, timedelta
from types import SimpleNamespace

from django.contrib import messages
from django.db.models import Count, Prefetch, Q, Sum
from django.utils.translation import gettext_lazy as _
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from django.views.generic import DetailView, ListView, TemplateView

from apps.clientes.forms import ClienteCrearForm
from apps.clientes.models import Cliente
from apps.pagos.caja import billete_de_pedido, ids_metodos_efectivo, leer_pago_dividido, quitar_notas_de_pago
from apps.pagos.forms import SaldoAFavorForm
from apps.pagos.models import MetodoPago
from apps.pagos.saldos_favor import (
    pendientes_por_cliente,
    saldos_pendientes,
    sugerencia_para_pedido,
)
from apps.pagos.models import SaldoAFavor
from apps.pagos.services import registrar_pago_pedido
from apps.productos.models import Producto
from apps.usuarios.models import Usuario
from apps.usuarios.permisos import RolRequeridoMixin, rol_requerido
from apps.whatsapp_bot.services import cerrar_borrador_por_pedido_manual

from .entrega import AVISA, PREFIJO, espera_aviso, hora_objetivo, leer_entrega, separar_entrega, texto_entrega
from .forms import LineaEdicionFormSet, LineaPedidoFormSet, PagoPedidoForm, PedidoCabeceraForm, PedidoEdicionForm
from .models import DetallePedido, Pedido
from .services import (
    ESTADOS_ORDEN,
    EstadoDesactualizado,
    cambiar_estado,
    cancelar_pedido,
    cliente_ya_aviso,
    convertir_faltante_a_cuenta,
    crear_pedido,
    cuenta_de_pedidos,
    editar_pedido,
    es_editable,
    esperar_aviso_del_cliente,
    pedidos_sin_pagar,
    monto_pagado_pedido,
    DESCUENTO_ACUERDO,
    productos_con_acuerdo,
    productos_de_menu_numerado,
    tiene_conversion_a_cuenta,
)

GESTION = (Usuario.Rol.ENCARGADO_PEDIDOS,)
COCINA = (Usuario.Rol.ENCARGADO_PEDIDOS, Usuario.Rol.COCINERO)


def _siguiente_estado(pedido):
    """Estado al que puede avanzar el pedido, o None si ya no aplica."""
    try:
        return ESTADOS_ORDEN[ESTADOS_ORDEN.index(pedido.estado) + 1]
    except (ValueError, IndexError):
        return None


def _volver_a(request, pk):
    """Redirige al `next` seguro del POST, o al detalle del pedido si no hay."""
    destino = request.POST.get("next", "")
    if destino and url_has_allowed_host_and_scheme(
        destino, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(destino)
    return redirect("pedidos:pedido_detail", pk=pk)


def _productos_vendibles():
    return Producto.objects.filter(
        estado=Producto.Estado.ACTIVO, disponible=True
    ).select_related("categoria")


# --------------------------------------------------------------------------- #
#  Pantalla de cocina                                                          #
# --------------------------------------------------------------------------- #
# Columnas del tablero, en el orden en que avanza un pedido.
COCINA_COLUMNAS = [Pedido.Estado.RECIBIDO, Pedido.Estado.EN_PREPARACION, Pedido.Estado.LISTO]
# Texto del botón de cada columna: la acción que lleva a la siguiente.
COCINA_ACCION = {
    Pedido.Estado.RECIBIDO: _("Empezar a preparar"),
    Pedido.Estado.EN_PREPARACION: _("Marcar como listo"),
    Pedido.Estado.LISTO: _("Marcar como entregado"),
}
# Nombre corto de cada pestaña en el celular (no cabe «En preparación»).
COCINA_CORTO = {
    Pedido.Estado.RECIBIDO: _("Recibido"),
    Pedido.Estado.EN_PREPARACION: _("Preparando"),
    Pedido.Estado.LISTO: _("Listo"),
}
# Minutos desde que llegó el pedido para pintarlo en amarillo y en rojo.
# Cuántas comandas por columna llevan su turno (1º, 2º, 3º).
COCINA_TURNOS = 3
ESPERA_AVISO_MIN = 15
ESPERA_URGENTE_MIN = 30


def nivel_espera(minutos: int) -> str:
    """Color de la comanda según cuánto lleva esperando el pedido."""
    if minutos >= ESPERA_URGENTE_MIN:
        return "urgente"
    if minutos >= ESPERA_AVISO_MIN:
        return "aviso"
    return "normal"


# Pedidos con hora pedida: el color sale de cuánto falta para esa hora, no de
# cuánto lleva esperando («después de las 2» pedido a las 11 no es urgente).
ENTREGA_AVISO_MIN = 30
ENTREGA_URGENTE_MIN = 15


def nivel_hora_pedida(restantes: int) -> str:
    if restantes <= ENTREGA_URGENTE_MIN:
        return "urgente"
    if restantes <= ENTREGA_AVISO_MIN:
        return "aviso"
    return "normal"


def minutos_desde(fecha, ahora=None) -> int:
    """Minutos enteros transcurridos (nunca negativos). Las fechas del esquema
    son naive (USE_TZ=False); si llegara una con zona, se pasa a hora local."""
    from django.utils import timezone

    if timezone.is_aware(fecha):
        fecha = timezone.localtime(fecha).replace(tzinfo=None)
    ahora = ahora or datetime.now()
    return max(0, int((ahora - fecha).total_seconds() // 60))


class CocinaView(RolRequeridoMixin, TemplateView):
    """Tablero de cocina: los pedidos abiertos en tres columnas (Recibido → En
    preparación → Listo), del más antiguo al más nuevo, con un botón grande
    para pasar cada uno al siguiente paso. Incluye los de días anteriores que
    quedaron sin entregar. `?parcial=1` devuelve solo el tablero (la página lo
    pide cada pocos segundos para actualizarse sola)."""

    roles_permitidos = COCINA
    template_name = "pedidos/cocina.html"

    def get_template_names(self):
        if self.request.GET.get("parcial"):
            return ["pedidos/_cocina_tablero.html"]
        return [self.template_name]

    def render_to_response(self, context, **kwargs):
        # La pantalla manda la firma del tablero que ya tiene: si nada cambió,
        # 204 sin contenido (en hora pico el tablero pesa >100 KB y se pide
        # cada 15 s desde cada tablet).
        if self.request.GET.get("parcial") and self.request.GET.get("firma") == context["firma"]:
            return HttpResponse(status=204)
        return super().render_to_response(context, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ahora = datetime.now()
        pedidos = list(
            Pedido.objects.filter(estado__in=COCINA_COLUMNAS)
            .select_related("cliente", "metodo_pago")
            .prefetch_related(
                Prefetch("detalles", queryset=DetallePedido.objects.select_related("producto"))
            )
            .order_by("fecha", "pk")
        )
        firma = []
        columnas = []
        # Si le debemos a quien volvió a pedir, se le lleva con este pedido.
        le_debemos = pendientes_por_cliente(p.cliente_id for p in pedidos)
        en_cuenta, _pasables = cuenta_de_pedidos(pedidos)
        for p in pedidos:
            p.le_debemos = le_debemos.get(p.cliente_id)
            p.en_cuenta = p.pk in en_cuenta
            p.espera_aviso = espera_aviso(p.observaciones)
            # Prioridad: la hora para la que debe estar listo (la que pidió el
            # cliente, o la llegada + el tiempo normal). Ver apps/pedidos/entrega.py.
            p.objetivo = hora_objetivo(p.fecha, p.observaciones)
            hora_pedida = leer_entrega(p.observaciones)[1]
            p.restantes = (
                int((p.objetivo - ahora).total_seconds() // 60) if hora_pedida else None
            )
        pedidos.sort(key=lambda p: (p.objetivo, p.fecha, p.pk))
        for estado in COCINA_COLUMNAS:
            del_estado = [p for p in pedidos if p.estado == estado]
            for i, p in enumerate(del_estado):
                # Turno visible en las 3 primeras por atender: en hora pico
                # casi todo queda en rojo y el color deja de decir cuál va primero.
                p.turno = (
                    i + 1
                    if estado != Pedido.Estado.LISTO and i < COCINA_TURNOS and not p.espera_aviso
                    else None
                )
                p.minutos = minutos_desde(p.fecha, ahora)
                if p.espera_aviso:
                    # No se atrasa: sale cuando el cliente diga.
                    p.nivel = "normal"
                elif p.restantes is None:
                    p.nivel = nivel_espera(p.minutos)
                else:
                    p.nivel = nivel_hora_pedida(p.restantes)
                    p.atraso = -p.restantes
                p.de_otro_dia = p.fecha.date() < ahora.date()
                firma.append(
                    f"{p.pk}:{p.estado}:{p.minutos}:{p.restantes}:{len(p.observaciones or '')}:{p.le_debemos}"
                    f":{p.metodo_pago_id}:{p.en_cuenta}:{p.total}"
                )
            columnas.append({
                "estado": estado,
                "label": Pedido.Estado(estado).label,
                "accion": COCINA_ACCION[estado],
                "corto": COCINA_CORTO[estado],
                "pedidos": del_estado,
            })
        ctx["titulo_seccion"] = _("Cocina")
        ctx["columnas"] = columnas
        # Cambia solo si cambió algo visible: la página no repinta en vano.
        ctx["firma"] = hashlib.md5("|".join(firma).encode()).hexdigest()[:16]
        ctx["entregados_hoy"] = Pedido.objects.filter(
            estado=Pedido.Estado.ENTREGADO, fecha__date=ahora.date()
        ).count()
        ctx["espera_aviso"] = ESPERA_AVISO_MIN
        ctx["espera_urgente"] = ESPERA_URGENTE_MIN
        return ctx


class PedidoListView(RolRequeridoMixin, ListView):
    roles_permitidos = COCINA
    model = Pedido
    paginate_by = 20
    template_name = "pedidos/pedido_list.html"
    context_object_name = "pedidos"

    def _fecha_filtro(self):
        """Día que se muestra: `?fecha=AAAA-MM-DD`, `?fecha=todas` (None, sin filtro) o, por
        defecto, hoy. Con `?sel=<id>` y sin fecha (al volver de avanzar un
        pedido) se abre el día de ese pedido, para que siga visible."""
        valor = self.request.GET.get("fecha", "").strip()
        # «todas», o el campo de fecha enviado vacío (buscar estando en «todas»).
        if valor == "todas" or ("fecha" in self.request.GET and not valor):
            return None
        try:
            return date.fromisoformat(valor)
        except ValueError:
            pass
        if self.sel.isdigit():
            pedido = Pedido.objects.filter(pk=self.sel).only("fecha").first()
            if pedido:
                return pedido.fecha.date()
        return date.today()

    def get_queryset(self):
        qs = Pedido.objects.select_related("cliente", "metodo_pago").order_by("-fecha")
        self.q = self.request.GET.get("q", "").strip()
        self.sel = self.request.GET.get("sel", "")
        self.estado = self.request.GET.get("estado", "")
        self.origen = self.request.GET.get("origen", "")
        self.fecha = self._fecha_filtro()
        if self.fecha is not None:
            qs = qs.filter(fecha__date=self.fecha)
        if self.q:
            qs = qs.filter(cliente__nombre_o_referencia__icontains=self.q)
        if self.estado in Pedido.Estado.values:
            qs = qs.filter(estado=self.estado)
        if self.origen in Pedido.Origen.values:
            qs = qs.filter(origen=self.origen)
        # «Sin pagar» respeta la fecha y los demás filtros. Es un dato de gestión.
        self.solo_gestion = self.request.user.es_gestion
        self.sin_pagar_base = pedidos_sin_pagar(qs) if self.solo_gestion else None
        self.pago = self.request.GET.get("pago", "") if self.solo_gestion else ""
        if self.pago == "sin_pagar":
            qs = self.sin_pagar_base
        # «Esperan aviso»: siguen abiertos hasta que el cliente diga cuándo.
        self.esperan_base = qs.filter(
            observaciones__contains=PREFIJO + texto_entrega(AVISA)
        ).exclude(estado__in=(Pedido.Estado.ENTREGADO, Pedido.Estado.CANCELADO))
        self.aviso = self.request.GET.get("aviso", "") == "1"
        if self.aviso:
            qs = self.esperan_base
        self.filtrados = qs
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Pedidos"
        ctx["q"] = self.q
        ctx["estado_sel"] = self.estado
        ctx["origen_sel"] = self.origen
        ctx["estados"] = Pedido.Estado.choices
        ctx["origenes"] = Pedido.Origen.choices
        ctx["sel"] = self.sel
        ctx["pago_sel"] = self.pago == "sin_pagar"
        ctx["aviso_sel"] = self.aviso
        ctx["esperan_aviso_n"] = self.esperan_base.count()
        if self.solo_gestion:
            por_cobrar = self.sin_pagar_base.aggregate(n=Count("pk"), suma=Sum("falta"))
            ctx["sin_pagar_n"] = por_cobrar["n"]
            ctx["sin_pagar_falta"] = por_cobrar["suma"]

        hoy = date.today()
        ctx["hoy"] = hoy
        ctx["fecha_sel"] = self.fecha
        if self.fecha is not None:
            ctx["fecha_anterior"] = self.fecha - timedelta(days=1)
            ctx["fecha_siguiente"] = self.fecha + timedelta(days=1) if self.fecha < hoy else None
        # Resumen de lo filtrado: cuántos pedidos y cuánto suman (sin cancelados).
        ctx["resumen"] = self.filtrados.aggregate(
            n=Count("pk"),
            total=Sum("total", filter=~Q(estado=Pedido.Estado.CANCELADO)),
        )
        # Lo que quedó sin entregar de días anteriores no debe perderse de vista.
        if self.fecha == hoy:
            ctx["pendientes_anteriores"] = Pedido.objects.filter(
                fecha__date__lt=hoy,
                estado__in=[Pedido.Estado.RECIBIDO, Pedido.Estado.EN_PREPARACION, Pedido.Estado.LISTO],
            ).count()
        en_cuenta, pasables = cuenta_de_pedidos(ctx["pedidos"])
        ctx["pedidos_en_cuenta"] = en_cuenta
        # El botón solo a quien puede usarlo (cocina recibiría un 403).
        ctx["pedidos_pasables"] = pasables if self.request.user.es_gestion else set()
        return ctx


class PedidoDetailView(RolRequeridoMixin, DetailView):
    roles_permitidos = COCINA
    model = Pedido
    template_name = "pedidos/pedido_detail.html"
    context_object_name = "pedido"
    queryset = Pedido.objects.select_related("cliente", "usuario", "metodo_pago")

    def render_to_response(self, context, **kwargs):
        # ?panel=1 → solo el panel lateral (para la lista maestro-detalle)
        if self.request.GET.get("panel"):
            self.template_name = "pedidos/_panel_pedido.html"
        return super().render_to_response(context, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        pedido = self.object
        pagado = monto_pagado_pedido(pedido)
        saldo = pedido.total - pagado
        convertido = tiene_conversion_a_cuenta(pedido)
        activo = pedido.estado != Pedido.Estado.CANCELADO

        ctx["titulo_seccion"] = f"Pedido #{pedido.id}"
        ctx["detalles"] = pedido.detalles.select_related("producto")
        ctx["pagos"] = pedido.pagos.select_related("metodo_pago").order_by("-fecha")
        ctx["pagado"] = pagado
        ctx["saldo"] = saldo
        ctx["convertido_a_cuenta"] = convertido
        siguiente = _siguiente_estado(pedido)
        ctx["siguiente_estado"] = siguiente
        ctx["siguiente_estado_label"] = (
            Pedido.Estado(siguiente).label if siguiente else ""
        )

        # Línea de estados para el panel "Cambiar estado"
        actual_idx = (
            ESTADOS_ORDEN.index(pedido.estado)
            if pedido.estado in ESTADOS_ORDEN
            else -1
        )
        ctx["linea_estados"] = [
            {
                "clave": e,
                "label": Pedido.Estado(e).label,
                "hecho": actual_idx >= 0 and i < actual_idx,
                "actual": e == pedido.estado,
                "es_siguiente": e == siguiente,
            }
            for i, e in enumerate(ESTADOS_ORDEN)
        ]
        # Cada botón se muestra solo si el estado lo permite Y el rol del
        # usuario pasa el mismo control que la acción POST (si no, daría 403).
        usuario = self.request.user
        ctx["cancelable"] = usuario.es_gestion and pedido.estado not in (
            Pedido.Estado.ENTREGADO,
            Pedido.Estado.CANCELADO,
        )
        ctx["puede_editar"] = usuario.es_gestion and es_editable(pedido)
        ctx["puede_pagar"] = usuario.es_gestion and activo and not convertido and saldo > 0
        ctx["puede_convertir"] = (
            ctx["puede_pagar"] and pedido.cliente.cuenta_acumulada_activa
        )
        ctx["pago_form"] = kwargs.get("pago_form") or PagoPedidoForm(
            initial={"recibido": billete_de_pedido(pedido)}
        )
        ctx["ids_efectivo"] = ids_metodos_efectivo()
        ctx["espera_aviso"] = espera_aviso(pedido.observaciones)
        ctx["puede_esperar_aviso"] = pedido.estado not in (
            Pedido.Estado.ENTREGADO,
            Pedido.Estado.CANCELADO,
        )
        if usuario.es_gestion:
            ctx["saldos_pedido"] = SaldoAFavor.objects.filter(pedido_id=pedido.pk)
            ctx["saldos_para_usar"] = (
                saldos_pendientes().filter(cliente_id=pedido.cliente_id).exclude(pedido_id=pedido.pk)
                if ctx["puede_pagar"] else []
            )
            ctx["saldo_form"] = SaldoAFavorForm(initial=sugerencia_para_pedido(pedido))
            ctx["le_debemos"] = pendientes_por_cliente([pedido.cliente_id]).get(pedido.cliente_id)
        return ctx


class PedidoCreateView(RolRequeridoMixin, TemplateView):
    roles_permitidos = GESTION
    template_name = "pedidos/pedido_form.html"

    def get_context_data(self, cabecera=None, formset=None, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Nuevo pedido"
        ctx["cabecera"] = cabecera if cabecera is not None else PedidoCabeceraForm()
        ctx["formset"] = formset if formset is not None else LineaPedidoFormSet()
        ctx["precios"] = {str(p.id): float(p.precio) for p in _productos_vendibles()}
        # Para que el total en pantalla use el descuento del cliente elegido.
        ctx["acuerdos"] = {
            "clientes": [
                str(pk) for pk in Cliente.objects.filter(tiene_acuerdo=True).values_list("pk", flat=True)
            ],
            "productos": [str(pk) for pk in productos_con_acuerdo()],
            "menus": [str(pk) for pk in productos_de_menu_numerado()],
            "especiales": {
                str(pk): float(precio)
                for pk, precio in Cliente.objects.filter(
                    tiene_acuerdo=True, precio_menu_acordado__isnull=False
                ).values_list("pk", "precio_menu_acordado")
            },
            "descuento": float(DESCUENTO_ACUERDO),
        }
        # Alta rápida de cliente en un diálogo (ids con prefijo «nc_» para no
        # chocar con los campos del pedido, p. ej. «observaciones»).
        ctx["cliente_form"] = ClienteCrearForm(auto_id="nc_%s")
        ctx["ids_efectivo"] = ids_metodos_efectivo()
        return ctx

    def post(self, request, *args, **kwargs):
        cabecera = PedidoCabeceraForm(request.POST)
        formset = LineaPedidoFormSet(request.POST)
        ok_cabecera = cabecera.is_valid()
        ok_formset = formset.is_valid()

        if ok_cabecera and ok_formset:
            items = [
                {
                    "producto_id": f.cleaned_data["producto"].id,
                    "cantidad": f.cleaned_data["cantidad"],
                    "observaciones": f.cleaned_data.get("observaciones") or "",
                }
                for f in formset
                if f.cleaned_data.get("producto") and f.cleaned_data.get("cantidad")
            ]
            if not items:
                cabecera.add_error(None, "Agrega al menos un producto al pedido.")
            else:
                try:
                    pedido = crear_pedido(
                        cliente=cabecera.cleaned_data["cliente"],
                        usuario=request.user,
                        items=items,
                        origen=cabecera.cleaned_data["origen"],
                        observaciones=cabecera.observaciones_con_entrega(),
                        metodo_pago=cabecera.cleaned_data["metodo_pago"],
                        billete=cabecera.cleaned_data.get("billete"),
                        pago_dividido=cabecera.pago_dividido(),
                    )
                except ValidationError as exc:
                    cabecera.add_error(None, exc)
                else:
                    messages.success(request, f"Pedido #{pedido.id} creado.")
                    if cerrar_borrador_por_pedido_manual(pedido=pedido):
                        messages.info(request, _("Este cliente tenía un pedido a medias por WhatsApp: el bot ya lo cerró."))
                    return redirect("pedidos:pedido_detail", pk=pedido.pk)

        return self.render_to_response(
            self.get_context_data(cabecera=cabecera, formset=formset)
        )


class PedidoEditarView(RolRequeridoMixin, TemplateView):
    """Cambiar lo que lleva un pedido que todavía no sale de cocina: agregar o
    quitar productos, cantidades, notas, medio de pago y entrega. Las reglas de
    dinero (pagos, cuenta del cliente) las aplica `editar_pedido`."""

    roles_permitidos = GESTION
    template_name = "pedidos/pedido_form.html"

    def dispatch(self, request, *args, **kwargs):
        self.pedido = get_object_or_404(
            Pedido.objects.select_related("cliente", "metodo_pago"), pk=kwargs["pk"]
        )
        return super().dispatch(request, *args, **kwargs)

    def _no_editable(self):
        messages.error(
            self.request,
            _("El pedido #%(n)s ya está «%(e)s»: ya no se puede editar.")
            % {"n": self.pedido.pk, "e": self.pedido.get_estado_display()},
        )
        return redirect("pedidos:pedido_detail", pk=self.pedido.pk)

    def _detalles(self):
        return list(self.pedido.detalles.select_related("producto").order_by("pk"))

    def _cabecera_inicial(self):
        pedido = self.pedido
        tipo, hora = leer_entrega(pedido.observaciones)
        _, nota = separar_entrega(pedido.observaciones)
        inicial = {
            "metodo_pago": pedido.metodo_pago,
            "billete": int(billete_de_pedido(pedido) or 0) or None,
            "observaciones": quitar_notas_de_pago(nota),
            "entrega_tipo": tipo,
            "entrega_hora": hora,
        }
        partes = leer_pago_dividido(pedido.observaciones)
        if partes:
            (nombre_a, valor_a), (nombre_b, _resto) = partes
            por_nombre = {m.nombre: m for m in MetodoPago.objects.filter(nombre__in=[nombre_a, nombre_b])}
            if nombre_a in por_nombre and nombre_b in por_nombre:
                inicial.update(
                    dividir_pago=True, metodo_pago=por_nombre[nombre_a],
                    otro_metodo_pago=por_nombre[nombre_b], valor_primer_medio=int(valor_a),
                )
        return inicial

    def _formset(self, data=None):
        detalles = self._detalles()
        kwargs = {"form_kwargs": {"productos_del_pedido": [d.producto_id for d in detalles]}}
        if data is not None:
            return LineaEdicionFormSet(data, **kwargs)
        return LineaEdicionFormSet(
            initial=[
                {"detalle": d.pk, "producto": d.producto_id, "cantidad": d.cantidad,
                 "observaciones": d.observaciones or ""}
                for d in detalles
            ],
            **kwargs,
        )

    def get(self, request, *args, **kwargs):
        if not es_editable(self.pedido):
            return self._no_editable()
        return super().get(request, *args, **kwargs)

    def get_context_data(self, cabecera=None, formset=None, **kwargs):
        ctx = super().get_context_data(**kwargs)
        pedido = self.pedido
        ctx["titulo_seccion"] = f"Editar pedido #{pedido.pk}"
        ctx["edicion"] = True
        ctx["pedido"] = pedido
        ctx["cabecera"] = cabecera if cabecera is not None else PedidoEdicionForm(initial=self._cabecera_inicial())
        ctx["formset"] = formset if formset is not None else self._formset()
        ctx["pagado"] = monto_pagado_pedido(pedido)
        ctx["convertido_a_cuenta"] = tiene_conversion_a_cuenta(pedido)
        # Precio de hoy para lo nuevo; las líneas que ya estaban guardan el suyo.
        ctx["precios"] = {str(p.id): float(p.precio) for p in _productos_vendibles()}
        ctx["precios_lineas"] = {
            str(d.pk): {"producto": str(d.producto_id), "precio": float(d.precio_unitario)}
            for d in self._detalles()
        }
        ctx["acuerdos"] = {
            "clientes": [str(pedido.cliente_id)] if pedido.cliente.tiene_acuerdo else [],
            "productos": [str(pk) for pk in productos_con_acuerdo()],
            "menus": [str(pk) for pk in productos_de_menu_numerado()],
            "especiales": (
                {str(pedido.cliente_id): float(pedido.cliente.precio_menu_acordado)}
                if pedido.cliente.tiene_acuerdo and pedido.cliente.precio_menu_acordado else {}
            ),
            "descuento": float(DESCUENTO_ACUERDO),
        }
        ctx["ids_efectivo"] = ids_metodos_efectivo()
        return ctx

    def post(self, request, *args, **kwargs):
        if not es_editable(self.pedido):
            return self._no_editable()
        cabecera = PedidoEdicionForm(request.POST)
        formset = self._formset(request.POST)
        if cabecera.is_valid() and formset.is_valid():
            items = [
                {
                    "detalle_id": f.cleaned_data.get("detalle"),
                    "producto_id": f.cleaned_data["producto"].id,
                    "cantidad": f.cleaned_data["cantidad"],
                    "observaciones": f.cleaned_data.get("observaciones") or "",
                }
                for f in formset
                if f.cleaned_data.get("producto") and f.cleaned_data.get("cantidad")
            ]
            if not items:
                cabecera.add_error(None, _("El pedido debe tener al menos un producto. Para anularlo, cancélalo."))
            else:
                try:
                    pedido = editar_pedido(
                        self.pedido,
                        items=items,
                        metodo_pago=cabecera.cleaned_data["metodo_pago"],
                        observaciones=cabecera.observaciones_con_entrega(),
                        billete=cabecera.cleaned_data.get("billete"),
                        pago_dividido=cabecera.pago_dividido(),
                    )
                except ValidationError as exc:
                    cabecera.add_error(None, exc)
                else:
                    if pedido.cambios:
                        messages.success(
                            request,
                            _("Pedido #%(n)s actualizado: %(c)s.") % {"n": pedido.pk, "c": " · ".join(pedido.cambios)},
                        )
                    else:
                        messages.success(request, _("Pedido #%(n)s actualizado.") % {"n": pedido.pk})
                    return redirect("pedidos:pedido_detail", pk=pedido.pk)
        return self.render_to_response(self.get_context_data(cabecera=cabecera, formset=formset))


# --------------------------------------------------------------------------- #
#  Acciones (POST)                                                             #
# --------------------------------------------------------------------------- #
@require_POST
@rol_requerido(*COCINA)
def pedido_avanzar(request, pk):
    pedido = get_object_or_404(Pedido, pk=pk)
    # «estado» = lo que la persona tenía en pantalla. Se avanza desde ese
    # estado, no desde el actual: si otra pantalla ya lo movió, no se toca.
    visto = request.POST.get("estado") or None
    if visto is not None and visto not in Pedido.Estado.values:
        visto = None
    base = SimpleNamespace(estado=visto) if visto else pedido
    siguiente = _siguiente_estado(base)
    if siguiente is None:
        messages.error(request, _("El pedido no admite avanzar de estado."))
        return _volver_a(request, pk)
    try:
        pedido = cambiar_estado(pedido, siguiente, desde=visto)
    except EstadoDesactualizado as exc:
        messages.warning(request, "; ".join(exc.messages))
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        # En la cocina el cambio ya se ve (la comanda cambia de columna): sin
        # aviso verde, que en hora pico taparía comandas.
        if request.POST.get("next") != reverse("pedidos:cocina"):
            messages.success(
                request, f"Pedido #{pedido.id}: ahora está «{pedido.get_estado_display()}»."
            )
    return _volver_a(request, pk)


@require_POST
@rol_requerido(*GESTION)
def pedido_cancelar(request, pk):
    pedido = get_object_or_404(Pedido, pk=pk)
    try:
        cancelar_pedido(pedido)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(request, f"Pedido #{pedido.id} cancelado.")
    return _volver_a(request, pk)


@require_POST
@rol_requerido(*COCINA)
def pedido_esperar_aviso(request, pk):
    pedido = get_object_or_404(Pedido, pk=pk)
    try:
        esperar_aviso_del_cliente(pedido)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return _volver_a(request, pk)


@require_POST
@rol_requerido(*COCINA)
def pedido_ya_aviso(request, pk):
    pedido = get_object_or_404(Pedido, pk=pk)
    try:
        cliente_ya_aviso(pedido)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    return _volver_a(request, pk)


@require_POST
@rol_requerido(*GESTION)
def pedido_pagar(request, pk):
    pedido = get_object_or_404(Pedido, pk=pk)
    form = PagoPedidoForm(request.POST)
    if not form.is_valid():
        errores = [e for lista in form.errors.values() for e in lista]
        messages.error(request, "; ".join(errores) or _("Revisa los datos del pago."))
        return redirect("pedidos:pedido_detail", pk=pk)
    try:
        registrar_pago_pedido(
            pedido=pedido,
            metodo_pago=form.cleaned_data["metodo_pago"],
            valor=form.cleaned_data["valor"],
            observaciones=form.cleaned_data["observaciones"] or "",
        )
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(request, _("Pago registrado."))
    return redirect("pedidos:pedido_detail", pk=pk)


@require_POST
@rol_requerido(*GESTION)
def pedido_convertir_cuenta(request, pk):
    pedido = get_object_or_404(Pedido, pk=pk)
    try:
        faltante = convertir_faltante_a_cuenta(
            pedido, observaciones=f"Faltante del pedido #{pedido.id}"
        )
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(
            request, f"Se trasladó el faltante (${faltante:.0f}) al saldo del cliente."
        )
    return _volver_a(request, pk)
