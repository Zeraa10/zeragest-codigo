"""Vistas del módulo WhatsApp.

Panel estilo WhatsApp Web (dos columnas): a la izquierda las conversaciones,
a la derecha el hilo con el cliente + acciones (tomar / reactivar bot) + un
cuadro para escribir que **envía de verdad** (encola el mensaje; lo despacha
`wa_worker`).

La lógica de negocio del bot vive en `apps.whatsapp_bot.services`; aquí solo se
orquesta y se muestran mensajes.
"""
from datetime import date, datetime, timedelta

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.decorators.http import require_POST
from django.views.generic import FormView, ListView, TemplateView

from apps.clientes.models import Cliente
from apps.pagos.negocios import CLAVE_FRANJA_RAPIDAS
from apps.productos.models import Producto
from apps.usuarios.models import Usuario
from apps.usuarios.permisos import RolRequeridoMixin, rol_requerido
from apps.whatsapp_bot import respuestas as wa_respuestas
from apps.whatsapp_bot import services as wa_bot
from apps.whatsapp_bot import recordatorios as wa_recordatorios
from apps.whatsapp_bot.models import (
    AjusteBot,
    Conversacion,
    Envio,
    Franja,
    ItemMenu,
    MenuDia,
    PagoReportado,
    Sabor,
)

from .forms import (
    FranjaImagenForm,
    FranjaTextosForm,
    FranjaWebForm,
    MenuDiaMetaForm,
    VerificarPagoForm,
)
from .models import MensajeWhatsApp
from .services import marcar_atendidos

GESTION = (Usuario.Rol.ENCARGADO_PEDIDOS,)

ICONO_ESTADO = {
    Conversacion.Estado.BOT_ACTIVO: "🤖",
    Conversacion.Estado.PIDIENDO_APARTAMENTO: "🤖",
    Conversacion.Estado.PIDIENDO_SALSAS: "🤖",
    Conversacion.Estado.PIDIENDO_METODO_PAGO: "🤖",
    Conversacion.Estado.ESPERANDO_CONFIRMACION: "🤖",
    Conversacion.Estado.ESPERA_HUMANO: "🙋",
}


def _url_conversacion(numero):
    return f"{reverse('whatsapp:mensaje_list')}?n={numero}"


# --------------------------------------------------------------------------- #
#  Armado de datos del panel
# --------------------------------------------------------------------------- #
def elegir_cliente_ids(numeros, *, por_conversacion, por_mensaje, telefonos):
    """numero → id del cliente que se muestra en vez del número, en orden de
    confianza: 1) el enlazado a la conversación, 2) el último mensaje que
    tenga cliente, 3) el teléfono de su ficha (últimos 10 dígitos, solo si
    un único cliente lo tiene; si dos lo comparten no se adivina).

    Antes solo se miraba el ÚLTIMO mensaje: un recordatorio de saldo (que se
    guarda sin cliente) dejaba el chat mostrando el número.
    `telefonos` = [(cliente_id, telefono), ...]."""
    por_cola = {}
    for cliente_id, telefono in telefonos:
        cola = wa_bot.normalizar_numero(telefono)[-10:]
        if cola:
            por_cola.setdefault(cola, set()).add(cliente_id)
    elegidos = {}
    for num in numeros:
        cliente_id = por_conversacion.get(num) or por_mensaje.get(num)
        if not cliente_id and not num.endswith("@lid"):
            coinciden = por_cola.get(num[-10:], set())
            cliente_id = next(iter(coinciden)) if len(coinciden) == 1 else None
        if cliente_id:
            elegidos[num] = cliente_id
    return elegidos


def _clientes_por_numero(numeros, convs):
    """`elegir_cliente_ids` con sus datos de la base, en pocas consultas."""
    numeros = list(numeros)
    por_mensaje = dict(
        MensajeWhatsApp.objects.filter(numero_telefono__in=numeros, cliente__isnull=False)
        .order_by("numero_telefono", "-fecha")
        .distinct("numero_telefono")
        .values_list("numero_telefono", "cliente_id")
    )
    ids = elegir_cliente_ids(
        numeros,
        por_conversacion={n: c.cliente_id for n, c in convs.items() if c.cliente_id},
        por_mensaje=por_mensaje,
        telefonos=Cliente.objects.exclude(telefono__isnull=True).exclude(telefono="")
        .values_list("id", "telefono"),
    )
    clientes = Cliente.objects.in_bulk(set(ids.values()))
    return {num: clientes.get(cliente_id) for num, cliente_id in ids.items()}


def _cargar_conversaciones():
    """Una fila por número que haya escrito alguna vez, con su último mensaje,
    su estado en el bot y cuántos mensajes tiene pendientes de atención."""
    convs = {c.numero: c for c in Conversacion.objects.all()}

    # DISTINCT ON (PostgreSQL): el mensaje más reciente de cada número.
    ultimos = (
        MensajeWhatsApp.objects.order_by("numero_telefono", "-fecha")
        .distinct("numero_telefono")
        .select_related("cliente")
    )
    pendientes = dict(
        MensajeWhatsApp.objects.filter(
            estado_atencion=MensajeWhatsApp.EstadoAtencion.PENDIENTE
        )
        .values_list("numero_telefono")
        .annotate(n=Count("id"))
    )

    filas = []
    for m in ultimos:
        num = m.numero_telefono
        conv = convs.get(num)
        estado = conv.estado if conv else Conversacion.Estado.BOT_ACTIVO
        filas.append(
            {
                "numero": num,
                "cliente": None,
                "contacto": conv.nombre_quien_escribe if conv else "",
                "ultimo": m,
                "fecha": m.fecha,
                "pendientes": pendientes.get(num, 0),
                "estado": estado,
                "estado_label": (
                    conv.get_estado_display()
                    if conv
                    else Conversacion.Estado.BOT_ACTIVO.label
                ),
                "icono": ICONO_ESTADO.get(estado, "🤖"),
                "tomada_por": conv.tomada_por if conv and conv.tomada_por_id else None,
            }
        )
    # Conversaciones en espera sin ningún mensaje guardado (p. ej. un número
    # @lid de antes del arreglo): se muestran igual para poder reactivarlas;
    # si no, el contador del menú las cuenta y nadie las puede ver.
    con_mensajes = {f["numero"] for f in filas}
    for num, conv in convs.items():
        if num in con_mensajes or conv.estado != Conversacion.Estado.ESPERA_HUMANO:
            continue
        filas.append(
            {
                "numero": num,
                "cliente": None,
                "contacto": conv.nombre_quien_escribe,
                "ultimo": None,
                "fecha": conv.ultimo_mensaje_en or conv.actualizada_en,
                "pendientes": 0,
                "estado": conv.estado,
                "estado_label": conv.get_estado_display(),
                "icono": ICONO_ESTADO.get(conv.estado, "🤖"),
                "tomada_por": conv.tomada_por if conv.tomada_por_id else None,
            }
        )
    clientes = _clientes_por_numero((f["numero"] for f in filas), convs)
    for f in filas:
        f["cliente"] = clientes.get(f["numero"])
    filas.sort(key=lambda f: (f["fecha"] is not None, f["fecha"]), reverse=True)
    return filas


def _filtrar(filas, *, ver, q):
    out = filas
    if ver == "espera_humano":
        out = [f for f in out if f["estado"] == Conversacion.Estado.ESPERA_HUMANO]
    elif ver == "pendientes":
        out = [f for f in out if f["pendientes"]]
    if q:
        ql = q.lower()
        out = [
            f
            for f in out
            if ql in f["numero"].lower()
            or (f["cliente"] and ql in f["cliente"].nombre_o_referencia.lower())
        ]
    return out


def _contexto_conversacion(numero, request):
    """Datos del hilo de un número para el panel derecho. Abrir el chat lo deja
    «leído»: sus mensajes pendientes pasan a atendidos (como en WhatsApp Web)."""
    numero = wa_bot.normalizar_numero(numero)
    marcar_atendidos(numero_telefono=numero)
    mensajes = list(
        MensajeWhatsApp.objects.filter(numero_telefono=numero)
        .select_related("cliente")
        .order_by("fecha")
    )
    # Chulitos (✓/✓✓) de lo que se envió: la confirmación vive en el Envio.
    acks = dict(
        Envio.objects.filter(
            mensaje_id__in=[m.pk for m in mensajes if m.tipo != MensajeWhatsApp.Tipo.ENTRANTE]
        ).values_list("mensaje_id", "ack")
    )
    for m in mensajes:
        m.ack = acks.get(m.pk)
    conv = Conversacion.objects.filter(numero=numero).first()
    en_cola = list(
        Envio.objects.filter(
            numero=numero,
            estado__in=[Envio.Estado.PENDIENTE, Envio.Estado.ERROR],
        ).order_by("creado_en")
    )
    # Misma regla que la lista de chats, para que el encabezado coincida.
    cliente = _clientes_por_numero([numero], {numero: conv} if conv else {}).get(numero)
    estado = conv.estado if conv else Conversacion.Estado.BOT_ACTIVO

    return {
        "numero": numero,
        # Escribe con usuario (@): WhatsApp no deja ver su número.
        "sin_numero": numero.endswith("@lid"),
        "clientes_activos": Cliente.objects.filter(estado=Cliente.Estado.ACTIVO)
        .only("id", "nombre_o_referencia", "saldo_pendiente", "cuenta_acumulada_activa")
        .order_by("nombre_o_referencia"),
        "mensajes": mensajes,
        "en_cola": en_cola,
        "conversacion": conv,
        "cliente": cliente,
        "estado": estado,
        "estado_label": (
            conv.get_estado_display() if conv else Conversacion.Estado.BOT_ACTIVO.label
        ),
        "icono": ICONO_ESTADO.get(estado, "🤖"),
        "tomada_por": conv.tomada_por if conv and conv.tomada_por_id else None,
        "es_mia": bool(conv and conv.tomada_por_id == request.user.pk),
        "en_espera_humano": estado == Conversacion.Estado.ESPERA_HUMANO,
        "bot_apagado": not wa_bot.bot_encendido(),
    }


# --------------------------------------------------------------------------- #
#  Vistas
# --------------------------------------------------------------------------- #
class PanelView(RolRequeridoMixin, TemplateView):
    roles_permitidos = GESTION
    template_name = "whatsapp/panel.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ver = self.request.GET.get("ver", "")
        q = self.request.GET.get("q", "").strip()
        seleccion = wa_bot.normalizar_numero(self.request.GET.get("n", ""))

        if seleccion:
            marcar_atendidos(numero_telefono=seleccion)
        todas = _cargar_conversaciones()
        ctx.update(
            titulo_seccion="WhatsApp",
            conversaciones=_filtrar(todas, ver=ver, q=q),
            ver=ver,
            q=q,
            total=len(todas),
            total_espera=sum(
                1
                for f in todas
                if f["estado"] == Conversacion.Estado.ESPERA_HUMANO
            ),
            total_pendientes=sum(1 for f in todas if f["pendientes"]),
            total_pagos_pendientes=PagoReportado.objects.filter(
                estado=PagoReportado.Estado.PENDIENTE
            ).count(),
            bot_apagado=not wa_bot.bot_encendido(),
        )
        if seleccion:
            ctx["seleccion"] = seleccion
            ctx["hay_seleccion"] = True
            ctx.update(_contexto_conversacion(seleccion, self.request))
        return ctx


@rol_requerido(*GESTION)
def conversacion_panel(request, numero):
    """Hilo de una conversación. Con `?panel=1` (o cabecera fetch) devuelve solo
    el parcial, para cargarlo sin recargar la página. Si no, lleva al panel
    completo con esa conversación abierta (funciona sin JavaScript)."""
    es_parcial = (
        request.GET.get("panel") == "1"
        or request.headers.get("X-Requested-With") == "fetch"
    )
    if not es_parcial:
        return redirect(_url_conversacion(wa_bot.normalizar_numero(numero)))
    return render(
        request,
        "whatsapp/_panel_conversacion.html",
        _contexto_conversacion(numero, request),
    )


@require_POST
@rol_requerido(*GESTION)
def conversacion_enviar(request):
    numero = wa_bot.normalizar_numero(request.POST.get("numero", ""))
    texto = request.POST.get("texto", "").strip()
    if not numero:
        messages.error(request, _("Número de conversación no válido."))
        return redirect("whatsapp:mensaje_list")
    try:
        wa_bot.encolar_envio(
            numero=numero, texto=texto, tipo=MensajeWhatsApp.Tipo.SALIENTE
        )
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(
            request, _("Mensaje puesto en cola. El bot lo envía en unos segundos.")
        )
    return redirect(_url_conversacion(numero))


@require_POST
@rol_requerido(*GESTION)
def conversacion_tomar(request):
    numero = wa_bot.normalizar_numero(request.POST.get("numero", ""))
    if not numero:
        messages.error(request, _("Número de conversación no válido."))
        return redirect("whatsapp:mensaje_list")
    conv, _creada = Conversacion.objects.get_or_create(numero=numero)
    wa_bot.tomar_conversacion(conversacion=conv, usuario_id=request.user.pk)
    messages.success(
        request, _("Tomaste la conversación. El bot no responderá hasta que lo reactives.")
    )
    return redirect(_url_conversacion(numero))


@require_POST
@rol_requerido(*GESTION)
def conversacion_reactivar(request):
    numero = wa_bot.normalizar_numero(request.POST.get("numero", ""))
    if not numero:
        messages.error(request, _("Número de conversación no válido."))
        return redirect("whatsapp:mensaje_list")
    conv, _creada = Conversacion.objects.get_or_create(numero=numero)
    wa_bot.reactivar_bot(conversacion=conv)
    messages.success(request, _("Bot reactivado para esta conversación."))
    return redirect(_url_conversacion(numero))


@require_POST
@rol_requerido(*GESTION)
def conversacion_contacto(request):
    """Le pone nombre a quien escribe desde este número (un apartamento puede
    tener varios). No cambia el cliente ni su cuenta."""
    numero = wa_bot.normalizar_numero(request.POST.get("numero", ""))
    if not numero:
        messages.error(request, _("Número de conversación no válido."))
        return redirect("whatsapp:mensaje_list")
    wa_bot.nombrar_contacto(numero=numero, nombre=request.POST.get("nombre", ""))
    messages.success(request, _("Nombre del contacto guardado."))
    return redirect(_url_conversacion(numero))


@require_POST
@rol_requerido(*GESTION)
def bot_interruptor(request):
    """Enciende o apaga el bot para tomar los pedidos a mano."""
    activo = request.POST.get("activo") == "1"
    wa_bot.cambiar_estado_bot(activo=activo, usuario_id=request.user.pk)
    if activo:
        messages.success(request, _("Bot encendido: vuelve a responder los mensajes nuevos."))
    else:
        messages.warning(
            request, _("Bot apagado: los mensajes llegan al panel y se responden a mano.")
        )
    return redirect("whatsapp:metricas")


@require_POST
@rol_requerido(*GESTION)
def conversacion_cliente(request):
    """Enlaza el chat con un cliente existente (p. ej. uno que escribe con
    usuario @ y sin número visible), para que el bot no cree otro."""
    numero = wa_bot.normalizar_numero(request.POST.get("numero", ""))
    if not numero:
        messages.error(request, _("Número de conversación no válido."))
        return redirect("whatsapp:mensaje_list")
    cliente = Cliente.objects.filter(pk=request.POST.get("cliente") or None).first()
    if cliente is None:
        messages.error(request, _("Elige un cliente."))
        return redirect(_url_conversacion(numero))
    try:
        wa_bot.enlazar_cliente(numero=numero, cliente=cliente)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(
            request,
            _("Chat enlazado con %(cliente)s. Sus próximos pedidos se cargan a ese cliente.")
            % {"cliente": cliente.nombre_o_referencia},
        )
    return redirect(_url_conversacion(numero))


@require_POST
@rol_requerido(*GESTION)
def conversacion_marcar_atendidas(request):
    """Limpia de una vez «Por atender» (los mensajes que se acumularon)."""
    n = marcar_atendidos()
    messages.success(
        request,
        _("Listo, no quedan mensajes por atender.") if n else _("No había mensajes por atender."),
    )
    return redirect("whatsapp:mensaje_list")


# --------------------------------------------------------------------------- #
#  Menú de hoy
# --------------------------------------------------------------------------- #
def _parse_fecha(valor):
    try:
        return datetime.strptime(valor, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return date.today()


_ACCION_ESTADO = {
    "borrador": MenuDia.Estado.BORRADOR,
    "publicar": MenuDia.Estado.PUBLICADO,
    "agotado": MenuDia.Estado.AGOTADO,
}


_ESPECIAL_VACIO = {"nombre": "", "precio": "", "producto_id": ""}


class MenuDelDiaView(RolRequeridoMixin, View):
    """Carga el menú de una fecha para una franja de tipo «menú» y muestra/copia
    el mensaje que se envía al grupo. El bot responde ese mismo texto.

    Cada franja tiene sus renglones (`ItemMenu`: Menú 1, Menú 2, Sopa sola…),
    enlazados a un producto del catálogo. El precio se edita aquí y queda igual
    en Productos.
    """

    roles_permitidos = GESTION
    template_name = "whatsapp/menu_dia.html"

    # -- resolución de franja / fecha ------------------------------------- #
    def _franja_elegida(self, request):
        franjas = wa_bot.franjas_menu()
        if not franjas:
            return None, franjas
        clave = request.GET.get("franja") or request.POST.get("franja")
        elegida = next((f for f in franjas if f.clave == clave), franjas[0])
        return elegida, franjas

    def _url(self, *, fecha, franja):
        return f"{reverse('whatsapp:menu_dia')}?franja={franja.clave}&fecha={fecha.isoformat()}"

    def _otras_franjas(self, *, fecha, franja):
        return [
            {"franja": f, "modo": wa_bot.modo_franja_dia(fecha=fecha, franja=f)}
            for f in Franja.objects.filter(activa=True)
            .exclude(pk=franja.pk)
            .order_by("orden", "hora_inicio")
        ]

    # -- armado de filas de ítems --------------------------------------- #
    def _filas_items(self, *, franja, base, post=None):
        """`[{item, texto, incluir, precio, por_campos, campos}]` para pintar las tarjetas.
        Los menús numerados se llenan por campos (sopa, proteína, principio,
        acompañamientos); un menú viejo de texto libre se reparte en ellos."""
        filas = []
        for item in wa_bot.items_menu(franja=franja):
            por_campos = wa_bot.es_menu_numerado(item.nombre)
            if post is not None:
                texto = post.get(f"item_{item.pk}_texto", "")
                incluir = f"item_{item.pk}_incluir" in post
                precio = post.get(f"item_{item.pk}_precio", item.precio)
                campos = {c: post.get(f"item_{item.pk}_{c}", "") for c in wa_bot.CAMPOS_MENU}
            elif base is not None:
                hoy = base.contenido_item(item)
                texto, incluir, precio = hoy["texto"], hoy["incluir"], item.precio
                campos = wa_bot.campos_del_menu((base.contenido or {}).get(str(item.pk)))
            else:
                texto, incluir, precio = "", (not item.opcional), item.precio
                campos = dict.fromkeys(wa_bot.CAMPOS_MENU, "")
            filas.append({
                "item": item, "texto": texto, "incluir": incluir, "precio": precio,
                "por_campos": por_campos, "campos": campos,
            })
        return filas

    def _contexto(self, request, *, fecha, franja, franjas, filas_items, meta_form,
                  textos_form, especiales, menu_dia):
        preview = None
        if menu_dia is not None:
            preview = wa_bot.texto_menu_vigente(franja, menu_dia)
        return {
            "titulo_seccion": "Menú de hoy",
            "franja": franja,
            "franjas": franjas,
            "fecha": fecha,
            "fecha_iso": fecha.isoformat(),
            "hoy_iso": date.today().isoformat(),
            "filas_items": filas_items,
            "meta_form": meta_form,
            "textos_form": textos_form,
            "especiales": especiales,
            "menu_dia": menu_dia,
            "preview": preview,
            "hay_anterior": wa_bot.menu_dia_anterior(fecha=fecha, franja=franja) is not None,
            "otras_franjas": self._otras_franjas(fecha=fecha, franja=franja),
        }

    # -- GET ----------------------------------------------------------- #
    def get(self, request):
        franja, franjas = self._franja_elegida(request)
        if franja is None:
            messages.error(
                request,
                _("Aún no hay franjas de tipo «menú». Crea una en «Franjas y textos»."),
            )
            return redirect("whatsapp:franja_list")

        wa_bot.refrescar_precios_desde_catalogo(franja=franja)
        fecha = _parse_fecha(request.GET.get("fecha"))
        menu_dia = MenuDia.objects.filter(fecha=fecha, franja=franja).first()

        base = menu_dia
        if base is None and request.GET.get("copiar"):
            base = wa_bot.menu_dia_anterior(fecha=fecha, franja=franja)
            if base:
                messages.info(
                    request,
                    _("Cargado el menú del %(f)s. Ajústalo y guarda.") % {"f": base.fecha},
                )

        especiales = (base.especiales_limpios if base else []) or [dict(_ESPECIAL_VACIO)]
        ctx = self._contexto(
            request, fecha=fecha, franja=franja, franjas=franjas,
            filas_items=self._filas_items(franja=franja, base=base),
            meta_form=MenuDiaMetaForm(instance=base),
            textos_form=FranjaTextosForm(instance=franja),
            especiales=especiales, menu_dia=menu_dia,
        )
        return render(request, self.template_name, ctx)

    # -- POST ---------------------------------------------------------- #
    def post(self, request):
        franja, franjas = self._franja_elegida(request)
        if franja is None:
            return redirect("whatsapp:franja_list")

        fecha = _parse_fecha(request.POST.get("fecha"))

        # Añadir un renglón nuevo (Menú 3, Menú 4…): también crea el producto.
        if request.POST.get("accion") == "agregar_menu":
            try:
                item = wa_bot.crear_item_menu(
                    franja=franja, nombre=request.POST.get("nuevo_menu_nombre", ""),
                    precio=request.POST.get("nuevo_menu_precio") or 0,
                    opcional=bool(request.POST.get("nuevo_menu_opcional")),
                )
            except ValidationError as exc:
                messages.error(request, "; ".join(exc.messages))
            else:
                messages.success(
                    request,
                    _("«%(n)s» añadido. También quedó en Productos.") % {"n": item.nombre},
                )
            return redirect(self._url(fecha=fecha, franja=franja))

        estado = _ACCION_ESTADO.get(
            request.POST.get("accion", "borrador"), MenuDia.Estado.BORRADOR
        )

        # Ajustes de "servicio de hoy" para las otras franjas.
        for f in Franja.objects.filter(activa=True).exclude(pk=franja.pk):
            modo = request.POST.get(f"ajuste_{f.pk}")
            if modo in ("auto", "abrir", "cerrar"):
                wa_bot.ajustar_franja_dia(fecha=fecha, franja=f, modo=modo)

        # Textos fijos del mensaje (afectan a todos los días de la franja).
        textos_form = FranjaTextosForm(request.POST, instance=franja)
        if textos_form.is_valid():
            wa_bot.editar_franja(franja=franja, datos=textos_form.cleaned_data)

        menu_dia = MenuDia.objects.filter(fecha=fecha, franja=franja).first()
        meta_form = MenuDiaMetaForm(request.POST, instance=menu_dia)
        meta = meta_form.cleaned_data if meta_form.is_valid() else {}

        contenido, precios = {}, {}
        for item in wa_bot.items_menu(franja=franja):
            contenido[item.pk] = {
                "texto": request.POST.get(f"item_{item.pk}_texto", ""),
                "incluir": f"item_{item.pk}_incluir" in request.POST,
            }
            # Menú por campos: el texto del mensaje se arma con ellos al guardar.
            if f"item_{item.pk}_{wa_bot.PROTEINA}" in request.POST:
                contenido[item.pk].update({
                    c: request.POST.get(f"item_{item.pk}_{c}", "") for c in wa_bot.CAMPOS_MENU
                })
            precios[item.pk] = request.POST.get(f"item_{item.pk}_precio", "")

        especiales_filas = [
            {"nombre": n, "precio": p, "producto_id": pid or None}
            for n, p, pid in zip(
                request.POST.getlist("especial_nombre"),
                request.POST.getlist("especial_precio"),
                request.POST.getlist("especial_producto_id") or [""] * 99,
            )
            if (n or "").strip()
        ]

        try:
            menu_dia = wa_bot.guardar_menu_dia(
                fecha=fecha, franja=franja, contenido=contenido,
                especiales=especiales_filas, precios=precios, meta=meta, estado=estado,
            )
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
            especiales = (especiales_filas or [dict(_ESPECIAL_VACIO)])
            ctx = self._contexto(
                request, fecha=fecha, franja=franja, franjas=franjas,
                filas_items=self._filas_items(franja=franja, base=None, post=request.POST),
                meta_form=meta_form, textos_form=FranjaTextosForm(instance=franja),
                especiales=especiales, menu_dia=menu_dia,
            )
            return render(request, self.template_name, ctx)

        textos = {
            MenuDia.Estado.PUBLICADO: _("Menú publicado. Ya lo responde el bot."),
            MenuDia.Estado.AGOTADO: _("Menú marcado como agotado por hoy."),
            MenuDia.Estado.BORRADOR: _("Borrador guardado."),
        }
        messages.success(request, textos[estado])
        fuera = wa_bot.especiales_fuera_del_menu(menu_dia)
        if fuera:
            messages.warning(
                request,
                _("No salen en el menú porque están apagados en Productos o en «Se acabó hoy»: %(n)s.")
                % {"n": ", ".join(fuera)},
            )
        return redirect(self._url(fecha=fecha, franja=franja))


# --------------------------------------------------------------------------- #
#  Franjas y textos del mensaje
# --------------------------------------------------------------------------- #
class FranjaListView(RolRequeridoMixin, ListView):
    roles_permitidos = GESTION
    template_name = "whatsapp/franja_list.html"
    context_object_name = "franjas"
    queryset = Franja.objects.order_by("orden", "hora_inicio")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Franjas y textos"
        hoy = date.today()
        franjas = list(ctx["franjas"])
        servicio = wa_bot.servicio_dia(fecha=hoy, franjas=franjas)
        for franja in franjas:
            franja.hoy = servicio[franja.pk]
            franja.fin_hoy = franja.hora_fin_dia(hoy)
        ctx["franjas"] = franjas
        return ctx


class AgotadosView(RolRequeridoMixin, TemplateView):
    """«Se acabó hoy»: lo agotado de cada franja, sin tocar Productos. Cocina también
    entra, porque es quien sabe primero que se acabó la sopa."""

    roles_permitidos = (*GESTION, Usuario.Rol.COCINERO)
    template_name = "whatsapp/agotados.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = _("Se acabó hoy")
        ctx["grupos"] = wa_bot.grupos_agotados()
        ctx["grupo_activo"] = self._grupo_a_mostrar(ctx["grupos"])
        ctx["total_agotados"] = len({
            f["producto_id"] for g in ctx["grupos"] for f in g["filas"] if f["agotado"]
        })
        ctx["hoy"] = date.today()
        # Lo que se acabó en la franja elegida: carne y pollo en comidas rápidas, la
        # arepa o el pan en desayunos, un sabor en helados, la proteína o el principio
        # de un menú en almuerzos. Vuelve solo mañana.
        activa = ctx["grupo_activo"]["franja"] if ctx["grupo_activo"] else None
        ctx["con_ingredientes"] = activa is not None
        if activa is None:
            return ctx
        ctx["es_rapidas"] = activa.clave == CLAVE_FRANJA_RAPIDAS
        ctx["ingredientes"] = wa_bot.ingredientes_agotados().get(activa.pk, [])
        ya = {wa_bot._normalizar_texto(i) for i in ctx["ingredientes"]}
        ctx["ingredientes_rapidos"] = [
            i for i in wa_bot.sugerencias_se_acabo(activa) if wa_bot._normalizar_texto(i) not in ya
        ]
        ctx["es_almuerzo"] = wa_bot.es_franja_de_almuerzo(activa)
        if ctx["es_almuerzo"]:
            menu_dia = MenuDia.objects.filter(fecha=ctx["hoy"], franja=activa).first()
            reorganizado = wa_bot.menus_reorganizados(activa, menu_dia)
            ctx["menus_componentes"] = [
                {
                    **c,
                    "opciones": reorganizado["opciones"].get(c["item"].pk, {}),
                    "partes": self._partes_del_menu(c),
                }
                for c in reorganizado["componentes"]
            ]
        return ctx

    @staticmethod
    def _partes_del_menu(c):
        """Proteína y principio, cada uno con su botón «Se acabó». Un plato con
        varias proteínas (bandeja paisa) lleva un botón por cada una."""
        partes = []
        proteinas = c.get("proteinas") or ([c[wa_bot.PROTEINA]] if c[wa_bot.PROTEINA] else [])
        sin_proteina = wa_bot.PROTEINA in c["agotados"]
        for proteina in proteinas:
            partes.append({
                "tipo": wa_bot.PROTEINA, "etiqueta": _("Proteína"), "linea": proteina,
                "agotado": sin_proteina or proteina in c.get("va_sin", []),
            })
        if c[wa_bot.PRINCIPIO]:
            partes.append({
                "tipo": wa_bot.PRINCIPIO, "etiqueta": _("Principio"), "linea": c[wa_bot.PRINCIPIO],
                "agotado": wa_bot.PRINCIPIO in c["agotados"],
            })
        return partes

    def _grupo_a_mostrar(self, grupos):
        """La franja elegida en el filtro; si no eligieron, la que atiende ahora."""
        elegida = self.request.GET.get("franja", "")
        vigente, _menu = wa_bot.contenido_vigente()
        por_franja = {str(g["franja"].pk): g for g in grupos}
        return (
            por_franja.get(elegida)
            or (por_franja.get(str(vigente.pk)) if vigente else None)
            or (grupos[0] if grupos else None)
        )

    def post(self, request):
        if "ingrediente" in request.POST:
            return self._cambiar_ingrediente(request)
        producto = get_object_or_404(Producto, pk=request.POST.get("producto"))
        # Como en «Servicio de hoy», el valor lo trae la página: dos clics o dos
        # pestañas dejan lo que se vio, no lo contrario.
        agotado = "hay" not in request.POST
        wa_bot.cambiar_agotado(producto_id=producto.pk, agotado=agotado, usuario_id=request.user.pk)
        texto = (
            _("«%(n)s» quedó agotado por hoy. Mañana vuelve a venderse.") if agotado
            else _("«%(n)s» vuelve a estar disponible.")
        )
        messages.success(request, texto % {"n": producto.nombre})
        franja = request.POST.get("franja", "")
        # Vuelve a la misma franja y a la misma fila.
        destino = f"?franja={franja}#p-{franja}-{producto.pk}" if franja.isdigit() else ""
        return redirect(reverse("whatsapp:agotados") + destino)

    def _cambiar_ingrediente(self, request):
        """«Se acabó la carne»: el bot no vende lo que la lleva. Vuelve solo mañana."""
        agotado = request.POST.get("accion") != "hay"
        franja = get_object_or_404(Franja, pk=request.POST.get("franja") or 0, activa=True)
        try:
            nombre = wa_bot.cambiar_ingrediente_agotado(
                nombre=request.POST.get("ingrediente", ""), agotado=agotado, franja=franja,
                usuario_id=request.user.pk,
            )
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        else:
            texto = (
                _("%(f)s: se acabó «%(n)s» por hoy. El bot no vende lo que lo lleva.") if agotado
                else _("%(f)s: «%(n)s» vuelve a estar disponible.")
            )
            messages.success(request, texto % {"n": nombre, "f": franja.nombre})
        return redirect(reverse("whatsapp:agotados") + f"?franja={franja.pk}")


class FranjaServicioHoyView(RolRequeridoMixin, View):
    """Interruptor de la lista: vender o no esta franja solo por hoy."""

    roles_permitidos = GESTION
    http_method_names = ["post"]

    def post(self, request, pk):
        franja = get_object_or_404(Franja, pk=pk, activa=True)
        # El valor lo trae la página, no se invierte aquí: dos clics o dos
        # pestañas abiertas dejan lo que se vio, no lo contrario.
        abrir = request.POST.get("abrir") == "1"
        wa_bot.cambiar_servicio_dia(fecha=date.today(), franja=franja, abrir=abrir)
        texto = (
            _("%(n)s: hoy sí se vende.") if abrir
            else _("%(n)s: hoy no se vende. Mañana sigue con su horario normal.")
        )
        messages.success(request, texto % {"n": franja.nombre})
        return redirect("whatsapp:franja_list")


class _FranjaFormBase(RolRequeridoMixin, FormView):
    roles_permitidos = GESTION
    template_name = "whatsapp/franja_form.html"
    form_class = FranjaWebForm
    success_url = reverse_lazy("whatsapp:franja_list")
    franja = None

    def get_form_kwargs(self):
        kw = super().get_form_kwargs()
        if self.franja is not None:
            kw["instance"] = self.franja
        return kw


class FranjaCrearView(_FranjaFormBase):
    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Nueva franja"
        ctx["es_nueva"] = True
        return ctx

    def form_valid(self, form):
        try:
            franja = wa_bot.crear_franja(datos=form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, exc)
            return self.form_invalid(form)
        _guardar_imagen_franja(franja, form)
        messages.success(self.request, _("Franja creada."))
        return redirect(self.success_url)


class FranjaEditarView(_FranjaFormBase):
    def dispatch(self, request, *args, **kwargs):
        self.franja = get_object_or_404(Franja, pk=kwargs["pk"])
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = self.franja.nombre
        ctx["franja"] = self.franja
        return ctx

    def form_valid(self, form):
        try:
            wa_bot.editar_franja(franja=self.franja, datos=form.cleaned_data)
        except ValidationError as exc:
            form.add_error(None, exc)
            return self.form_invalid(form)
        _guardar_imagen_franja(self.franja, form)
        messages.success(self.request, _("Franja actualizada."))
        return redirect(self.success_url)


def _guardar_imagen_franja(franja, form):
    """La imagen es un archivo, no lógica de negocio: se guarda al margen del
    servicio de franjas (que solo toca campos de texto)."""
    if "imagen" not in form.changed_data:
        return
    franja.imagen = form.cleaned_data.get("imagen") or None
    franja.save(update_fields=["imagen"])


# --------------------------------------------------------------------------- #
#  Ítems del menú de una franja (Menú 1, Menú 2, Menú 3, Sopa sola…)
# --------------------------------------------------------------------------- #
def _clave(texto):
    """Nombre comparable: sin tildes, mayúsculas ni espacios de más."""
    import unicodedata

    t = unicodedata.normalize("NFKD", str(texto or ""))
    return " ".join("".join(c for c in t if not unicodedata.combining(c)).lower().split())


def _categoria_para_nuevos(franja):
    """Categoría donde se crea el producto de un ítem: la que se llama como la
    franja (ej. «Helados») o, si no hay, «Almuerzos»."""
    from apps.productos.models import Categoria

    cat = Categoria.objects.filter(nombre__iexact=franja.nombre.strip()).first()
    return cat.nombre if cat else wa_bot.CATEGORIA_CASEROS


def _cambios_item(item, post, *, es_menu):
    """Lo que cambió en la fila de un ítem de la tabla (solo eso se guarda, para
    no tocar precios ni productos de filas que nadie editó). Vacío = sin cambios."""
    from decimal import Decimal, InvalidOperation

    sufijo = f"_{item.pk}"
    cambios = {}
    nombre = post.get("nombre" + sufijo)
    if nombre is not None and nombre.strip() != item.nombre:
        cambios["nombre"] = nombre
    precio = (post.get("precio" + sufijo) or "").strip()
    if precio:
        try:
            distinto = Decimal(precio.replace(",", ".")) != item.precio
        except InvalidOperation:
            distinto = True  # el servicio devuelve el error con el nombre del ítem
        if distinto:
            cambios["precio"] = precio
    banderas = ["activo"] + (["opcional"] if es_menu else ["lleva_salsas", "lleva_sabores"])
    for campo in banderas:
        marcado = bool(post.get(campo + sufijo))
        if marcado != getattr(item, campo):
            cambios[campo] = marcado
    eleccion = post.get("producto" + sufijo, "")
    if eleccion == "nuevo" and not item.producto_id:
        cambios["crear_producto"] = True
    elif eleccion.isdigit() and int(eleccion) != item.producto_id:
        cambios["producto_id"] = int(eleccion)
    return cambios


class FranjaItemsView(RolRequeridoMixin, View):
    """Alta, edición y baja de los renglones del menú de una franja. Cada uno
    está enlazado a un producto del catálogo."""

    roles_permitidos = GESTION
    template_name = "whatsapp/franja_items.html"

    def _franja(self, pk):
        return get_object_or_404(Franja, pk=pk)

    def get(self, request, pk):
        franja = self._franja(pk)
        wa_bot.refrescar_precios_desde_catalogo(franja=franja)
        items = wa_bot.items_menu(franja=franja, solo_activos=False)
        ctx = {
            "titulo_seccion": f"{'Menús' if franja.es_menu else 'Productos'} · {franja.nombre}",
            "franja": franja,
            "items": items,
        }
        # Productos que ya existen para enlazar: en desayunos / comidas rápidas
        # es lo que se vende; en el almuerzo, los adicionales.
        if franja.es_menu:
            ctx["adicionales"] = wa_bot.items_menu(franja=franja, solo_activos=False, adicionales=True)
            enlazados = items + ctx["adicionales"]
        else:
            ctx["sabores"] = wa_bot.sabores_franja(franja=franja)
            # Solo si algún producto se pide por sabor: si cada sabor es su propio
            # producto (helados desde el 10 nov), el apartado sobra.
            ctx["usa_sabores"] = any(i.activo and i.lleva_sabores for i in items)
            enlazados = items
        ya = {i.producto_id for i in enlazados}
        activos = list(
            Producto.objects.filter(estado=Producto.Estado.ACTIVO)
            .select_related("categoria").order_by("categoria__nombre", "nombre")
        )
        ctx["productos_disponibles"] = [p for p in activos if p.pk not in ya]
        disponibles = {}
        for p in ctx["productos_disponibles"]:
            disponibles.setdefault(p.categoria.nombre, []).append(p)
        ctx["disponibles_por_categoria"] = sorted(disponibles.items())
        # Lista para enlazar cada ítem a mano, agrupada por categoría; si un ítem
        # no tiene producto, se sugiere el que se llama igual.
        grupos = {}
        for p in activos:
            grupos.setdefault(p.categoria.nombre, []).append(p)
        ctx["productos_por_categoria"] = sorted(grupos.items())
        por_nombre = {_clave(p.nombre): p.pk for p in activos}
        for item in enlazados:
            item.sugerido_id = item.producto_id or por_nombre.get(_clave(item.nombre))
        ctx["sin_enlazar"] = [i for i in enlazados if not i.producto_id]
        # Varios renglones con el mismo producto («oreo», «maracuyá» y «Queso con
        # bocadillo» → oreo): en pedidos, cocina y reportes salen con el nombre del
        # producto y se agotan juntos. Se avisa en la fila.
        nombres_producto = {p.pk: p.nombre for p in activos}
        por_producto = {}
        for item in enlazados:
            if item.producto_id:
                por_producto.setdefault(item.producto_id, []).append(item)
        for item in enlazados:
            otros = [o.nombre for o in por_producto.get(item.producto_id, []) if o.pk != item.pk]
            item.comparte_con = ", ".join(otros)
            item.nombre_producto = nombres_producto.get(item.producto_id, "")
        ctx["compartidos"] = any(len(grupo) > 1 for grupo in por_producto.values())
        ctx["categoria_nuevos"] = _categoria_para_nuevos(franja)
        return render(request, self.template_name, ctx)

    def post(self, request, pk):
        franja = self._franja(pk)
        accion = request.POST.get("accion", "")
        try:
            if accion == "crear":
                wa_bot.crear_item_menu(
                    franja=franja, nombre=request.POST.get("nombre", ""),
                    precio=request.POST.get("precio") or 0,
                    opcional=bool(request.POST.get("opcional")),
                )
                messages.success(request, _("Menú añadido (también quedó en Productos)."))
            elif accion == "agregar_productos":
                ids = [int(i) for i in request.POST.getlist("productos") if i.isdigit()]
                productos = Producto.objects.filter(pk__in=ids, estado=Producto.Estado.ACTIVO)
                if not productos:
                    raise ValidationError(_("Marca al menos un producto para añadir."))
                with transaction.atomic():
                    for producto in productos.order_by("categoria__nombre", "nombre"):
                        wa_bot.agregar_producto_franja(franja=franja, producto=producto)
                messages.success(request, _("Productos añadidos: %(n)s.") % {"n": len(productos)})
            elif accion == "guardar_todo":
                n = self._guardar_todo(request, franja)
                if n:
                    messages.success(request, _("Cambios guardados: %(n)s.") % {"n": n})
                else:
                    messages.info(request, _("No había cambios para guardar."))
            elif accion.startswith("quitar_"):
                item = get_object_or_404(ItemMenu, pk=accion.removeprefix("quitar_"), franja=franja)
                nombre = item.nombre
                with transaction.atomic():
                    wa_bot.quitar_item_menu(item=item)
                    self._guardar_todo(request, franja)  # lo demás que se haya editado
                messages.success(request, _("«%(n)s» se quitó de la franja (sigue en Productos).") % {"n": nombre})
            elif accion == "sabor_crear":
                wa_bot.crear_sabor(franja=franja, nombre=request.POST.get("nombre_sabor", ""))
                messages.success(request, _("Sabor añadido."))
            elif accion.startswith("sabor_editar_"):
                sabor = get_object_or_404(Sabor, pk=accion.removeprefix("sabor_editar_"), franja=franja)
                wa_bot.editar_sabor(
                    sabor=sabor,
                    nombre=request.POST.get(f"nombre_sabor_{sabor.pk}"),
                    disponible=bool(request.POST.get(f"disponible_{sabor.pk}")),
                )
                messages.success(request, _("Sabor actualizado."))
            elif accion.startswith("sabor_eliminar_"):
                sabor = get_object_or_404(Sabor, pk=accion.removeprefix("sabor_eliminar_"), franja=franja)
                wa_bot.eliminar_sabor(sabor=sabor)
                messages.success(request, _("Sabor quitado."))
                return redirect(reverse("whatsapp:franja_items", args=[franja.pk]) + "#sabores")
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        return redirect("whatsapp:franja_items", pk=franja.pk)

    @staticmethod
    @transaction.atomic
    def _guardar_todo(request, franja):
        """Guarda de una vez las filas de la tabla que cambiaron. Si una falla
        (ej. precio inválido), no se guarda ninguna."""
        ids = [int(i) for i in request.POST.getlist("item") if i.isdigit()]
        n = 0
        for item in franja.items_menu.filter(pk__in=ids):
            cambios = _cambios_item(item, request.POST, es_menu=franja.es_menu)
            if not cambios:
                continue
            producto = None
            if "producto_id" in cambios:
                producto = get_object_or_404(
                    Producto, pk=cambios.pop("producto_id"), estado=Producto.Estado.ACTIVO
                )
            crear = cambios.pop("crear_producto", False)
            wa_bot.editar_item_menu(
                item=item, producto=producto,
                crear_producto_en=_categoria_para_nuevos(franja) if crear else None,
                **cambios,
            )
            n += 1
        return n


# --------------------------------------------------------------------------- #
#  Imágenes de las franjas de tipo «imagen» (desayunos, comidas rápidas)
# --------------------------------------------------------------------------- #
class ImagenesView(RolRequeridoMixin, View):
    """Subir/cambiar desde la tablet o el celular las imágenes que envía el bot."""

    roles_permitidos = GESTION
    template_name = "whatsapp/imagenes.html"

    def _franjas(self):
        return list(
            Franja.objects.filter(tipo=Franja.Tipo.IMAGEN).order_by("orden", "hora_inicio")
        )

    def get(self, request):
        franjas = self._franjas()
        return render(request, self.template_name, {
            "titulo_seccion": "Imágenes del menú",
            "bloques": [{"franja": f, "form": FranjaImagenForm(instance=f)} for f in franjas],
        })

    def post(self, request):
        franja = get_object_or_404(
            Franja, pk=request.POST.get("franja"), tipo=Franja.Tipo.IMAGEN
        )
        form = FranjaImagenForm(request.POST, request.FILES, instance=franja)
        if form.is_valid():
            form.save()
            messages.success(request, _("Imagen actualizada para «%(n)s».") % {"n": franja.nombre})
        else:
            messages.error(request, _("Revisa el archivo: debe ser una imagen."))
        return redirect("whatsapp:imagenes")


# --------------------------------------------------------------------------- #
#  Pagos reportados por chat (Fase 4)
# --------------------------------------------------------------------------- #
class PagosReportadosView(RolRequeridoMixin, TemplateView):
    """El cliente avisó por WhatsApp que ya pagó; una persona lo verifica y lo
    registra con los servicios de siempre de `apps.pagos`."""

    roles_permitidos = GESTION
    template_name = "whatsapp/pagos_reportados.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ver = self.request.GET.get("ver", PagoReportado.Estado.PENDIENTE)
        filas = []
        if ver == "por_cobrar":
            ctx["por_cobrar"] = wa_bot.pedidos_bot_por_cobrar()
        else:
            qs = PagoReportado.objects.select_related("conversacion").order_by("-creado_en")
            if ver in PagoReportado.Estado.values:
                qs = qs.filter(estado=ver)
            for pago in qs[:200]:
                pedido = pago.pedido
                # El medio que dijo al reportar; si no dijo, el que eligió al pedir.
                metodo_inicial = pago.metodo_pago_id or (pedido.metodo_pago_id if pedido else None)
                filas.append({
                    "pago": pago,
                    "cliente": pago.cliente,
                    "pedido": pedido,
                    "form": (
                        VerificarPagoForm(
                            cliente=pago.cliente,
                            initial={"metodo_pago": metodo_inicial, "pedido": pago.pedido_id,
                                     "valor": pago.valor},
                        )
                        if pago.estado == PagoReportado.Estado.PENDIENTE
                        else None
                    ),
                })

        ctx.update(
            titulo_seccion="Pagos reportados",
            filas=filas,
            ver=ver,
            total_pendientes=PagoReportado.objects.filter(
                estado=PagoReportado.Estado.PENDIENTE
            ).count(),
        )
        return ctx


@require_POST
@rol_requerido(*GESTION)
def pago_reportado_verificar(request, pk):
    pago_reportado = get_object_or_404(PagoReportado, pk=pk)
    form = VerificarPagoForm(request.POST, cliente=pago_reportado.cliente)
    if not form.is_valid():
        messages.error(request, _("Revisa el método de pago y el valor."))
        return redirect("whatsapp:pagos_reportados")
    try:
        pago_reportado = wa_bot.verificar_pago_reportado(
            pago_reportado=pago_reportado,
            metodo_pago=form.cleaned_data["metodo_pago"],
            valor=form.cleaned_data["valor"],
            pedido=form.cleaned_data.get("pedido"),
            usuario=request.user,
            nota=form.cleaned_data.get("nota", ""),
        )
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(request, _("Pago verificado y registrado."))
        if pago_reportado.sobrante:
            messages.warning(
                request,
                _("Sobraron $%(valor)s que no se pudieron aplicar (el cliente no debe más). "
                  "Devuélvelos o resuélvelo a mano.") % {"valor": pago_reportado.sobrante},
            )
    return redirect("whatsapp:pagos_reportados")


@require_POST
@rol_requerido(*GESTION)
def pago_reportado_rechazar(request, pk):
    pago_reportado = get_object_or_404(PagoReportado, pk=pk)
    try:
        wa_bot.rechazar_pago_reportado(
            pago_reportado=pago_reportado, usuario=request.user,
            nota=request.POST.get("nota", ""),
        )
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(request, _("Pago rechazado."))
    return redirect("whatsapp:pagos_reportados")


# --------------------------------------------------------------------------- #
#  Recordatorio de saldos por WhatsApp (manual, por lotes)
# --------------------------------------------------------------------------- #
class RecordatoriosView(RolRequeridoMixin, TemplateView):
    """Elegir clientes con saldo, revisar el texto y ponerlo en la cola de
    envíos. Las reglas (número, días entre recordatorios, tope por lote)
    viven en `apps.whatsapp_bot.recordatorios`."""

    roles_permitidos = GESTION
    template_name = "whatsapp/recordatorios.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        clientes = wa_recordatorios.candidatos()
        ctx["titulo_seccion"] = _("Recordar saldos")
        ctx["clientes"] = clientes
        ctx["cuerpo"] = kwargs.get("cuerpo") or wa_recordatorios.CUERPO_POR_DEFECTO
        ctx["envio_activo"] = wa_bot.bot_habilitado()
        ctx["negocio"] = wa_bot.nombre_negocio()
        ctx["dias_entre"] = wa_recordatorios.DIAS_ENTRE_RECORDATORIOS
        ctx["max_lote"] = wa_recordatorios.MAX_POR_LOTE
        ctx["n_disponibles"] = sum(1 for c in clientes if c.puede_recordar)
        ajuste = wa_recordatorios.AjusteRecordatorio.actual()
        ctx["auto"] = ajuste
        ctx["auto_cuerpo"] = kwargs.get("auto_cuerpo") or wa_recordatorios.cuerpo_automatico(ajuste)
        ctx["auto_proxima"] = wa_recordatorios.proxima_tanda(datetime.now())
        ctx["auto_n_clientes"] = sum(1 for c in clientes if c.cuenta_acumulada_activa)
        ejemplo = next((c for c in clientes if c.puede_recordar), clientes[0] if clientes else None)
        if ejemplo:
            ctx["ejemplo"] = ejemplo
            ctx["vista_previa"] = wa_recordatorios.armar_texto(
                ctx["cuerpo"], nombre=ejemplo.nombre_o_referencia,
                saldo=ejemplo.saldo_pendiente, negocio=ctx["negocio"],
            )
        return ctx

    def post(self, request, *args, **kwargs):
        if request.POST.get("accion") == "automatico":
            return self._guardar_automatico(request)
        cuerpo = request.POST.get("cuerpo", "")
        try:
            encolados, omitidos = wa_recordatorios.enviar_recordatorios(
                cliente_ids=request.POST.getlist("cliente"), cuerpo=cuerpo,
            )
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            return self.render_to_response(self.get_context_data(cuerpo=cuerpo))
        if encolados:
            messages.success(request, _("%(n)s recordatorio(s) en la cola de envío. El bot los manda en unos segundos.") % {"n": encolados})
        if omitidos:
            messages.warning(request, _("%(n)s cliente(s) omitido(s): sin número de WhatsApp o con un recordatorio reciente.") % {"n": omitidos})
        return redirect("whatsapp:recordatorios")

    def _guardar_automatico(self, request):
        cuerpo = request.POST.get("auto_cuerpo", "")
        try:
            ajuste = wa_recordatorios.guardar_ajuste_automatico(
                activo="auto_activo" in request.POST, cuerpo=cuerpo,
            )
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
            return self.render_to_response(self.get_context_data(auto_cuerpo=cuerpo))
        if ajuste.activo:
            messages.success(request, _("Recordatorio automático encendido: días 1 y 15 de cada mes."))
        else:
            messages.success(request, _("Recordatorio automático apagado."))
        return redirect("whatsapp:recordatorios")


# --------------------------------------------------------------------------- #
#  Métricas del bot (Fase 5)
# --------------------------------------------------------------------------- #
class MetricasView(RolRequeridoMixin, TemplateView):
    roles_permitidos = GESTION
    template_name = "whatsapp/metricas.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        hoy = date.today()
        desde = _parse_fecha(self.request.GET.get("desde")) if self.request.GET.get("desde") \
            else hoy - timedelta(days=7)
        hasta = _parse_fecha(self.request.GET.get("hasta")) if self.request.GET.get("hasta") \
            else hoy
        if desde > hasta:
            desde, hasta = hasta, desde

        ctx.update(
            titulo_seccion="Métricas de WhatsApp",
            desde=desde, hasta=hasta, hoy_iso=hoy.isoformat(),
            bot=AjusteBot.actual(),
            **wa_bot.metricas_periodo(desde=desde, hasta=hasta),
            por_medio_pago=wa_bot.pedidos_bot_por_medio_pago(desde=desde, hasta=hasta),
        )
        return ctx


