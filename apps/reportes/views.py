"""Vista de la sección Reportes (solo ADMINISTRADOR).

Solo lectura: arma el rango de fechas y delega todas las consultas en
`apps.reportes.services`. La exportación a Excel vive en
`apps.reportes.exportar`.
"""
from datetime import date, timedelta
from urllib.parse import urlencode
from xml.etree import ElementTree

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import TemplateView

from apps.gastos.models import CategoriaGasto
from apps.pagos.models import MetodoPago
from apps.pagos.negocios import periodo_fin_de_semana
from apps.usuarios.permisos import RolRequeridoMixin

from . import exportar, historico, services
from .forms import HistoricoExcelForm
from .models import LoteHistorico


def _parse_fecha(texto, por_defecto):
    """Convierte 'AAAA-MM-DD' del formulario en `date`; si falla usa el defecto."""
    if not texto:
        return por_defecto
    try:
        return date.fromisoformat(texto)
    except ValueError:
        return por_defecto


def _fin_de_mes(anio, mes):
    if mes == 12:
        return date(anio, 12, 31)
    return date(anio, mes + 1, 1) - timedelta(days=1)


def _rango_get(get):
    """
    Devuelve (desde, hasta, modo) a partir de los parámetros GET.

    - `desde` y `hasta` presentes  → rango exacto por días (modo "rango").
    - `mes=AAAA-MM`                → ese mes completo, recortado a hoy si es el
                                     mes en curso (modo "mes").
    - sin parámetros               → el mes en curso (modo "mes").
    """
    hoy = date.today()

    desde_txt = (get.get("desde") or "").strip()
    hasta_txt = (get.get("hasta") or "").strip()
    if desde_txt and hasta_txt:
        desde = _parse_fecha(desde_txt, hoy.replace(day=1))
        hasta = _parse_fecha(hasta_txt, hoy)
        if hasta < desde:
            desde, hasta = hasta, desde
        return desde, hasta, "rango"

    mes_txt = (get.get("mes") or "").strip()
    if mes_txt:
        try:
            anio, mes = (int(x) for x in mes_txt.split("-"))
            desde = date(anio, mes, 1)
            fin = _fin_de_mes(anio, mes)
            hasta = min(fin, hoy) if desde <= hoy else fin
            return desde, hasta, "mes"
        except (ValueError, TypeError):
            pass

    primero = hoy.replace(day=1)
    return primero, hoy, "mes"


class ReporteGeneralView(RolRequeridoMixin, TemplateView):
    roles_permitidos = ()  # solo ADMINISTRADOR / superusuario
    template_name = "reportes/reporte_general.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        desde, hasta, modo = _rango_get(self.request.GET)
        hoy = date.today()

        # Filtro por franja (desayuno, almuerzo…) según la hora del pedido.
        franjas = services.franjas_reporte()
        opciones = services.opciones_franja(franjas)
        franja = (self.request.GET.get("franja") or "").strip()
        if franja not in {clave for clave, _n in opciones}:
            franja = ""
        filtro = services.filtro_franja(franja, franjas)

        resumen = services.reporte_financiero(desde=desde, hasta=hasta, filtro=filtro)

        ctx["titulo_seccion"] = _("Reportes")
        ctx["desde"] = desde
        ctx["hasta"] = hasta
        ctx["modo"] = modo
        ctx["mes_valor"] = desde.strftime("%Y-%m")
        ctx["mes_actual"] = hoy.strftime("%Y-%m")
        ctx["hoy_iso"] = hoy.isoformat()
        ctx["dias_periodo"] = (hasta - desde).days + 1
        ctx["qs_rango"] = urlencode({"desde": desde.isoformat(), "hasta": hasta.isoformat()})
        ctx["franja"] = franja
        ctx["franja_nombre"] = dict(opciones).get(franja, "")
        ctx["franjas_filtro"] = [
            {
                "etiqueta": nombre,
                "qs": urlencode({"desde": desde.isoformat(), "hasta": hasta.isoformat(), "franja": clave}),
                "activo": clave == franja,
            }
            for clave, nombre in [("", _("Todo el día"))] + opciones
        ]
        # Tocar una tarjeta filtra el reporte por esa franja; tocarla de nuevo, lo quita.
        rango = {"desde": desde.isoformat(), "hasta": hasta.isoformat()}
        ctx["vendidos"] = [
            {
                **v,
                "qs": urlencode(rango if v["clave"] == franja else {**rango, "franja": v["clave"]}),
                "activo": v["clave"] == franja,
            }
            for v in services.vendidos_por_franja(desde=desde, hasta=hasta, franjas=franjas)
        ]
        ctx["por_franja"] = services.ventas_por_franja(desde=desde, hasta=hasta, franjas=franjas)
        ctx["top_por_franja"] = services.top_por_franja(desde=desde, hasta=hasta, franjas=franjas)

        ctx["resumen"] = resumen
        ctx["resumen_barras"] = services.resumen_barras(resumen)
        ctx["grafico"] = services.serie_ventas_diarias(desde=desde, hasta=hasta)
        ctx["grafico_vg"] = services.serie_ventas_vs_gastos(desde=desde, hasta=hasta, filtro=filtro)
        ctx["detalle"] = services.detalle_diario(desde=desde, hasta=hasta, filtro=filtro)
        ctx["por_origen"] = services.ventas_por_origen(desde=desde, hasta=hasta, filtro=filtro)
        ctx["por_metodo"] = services.ingresos_por_metodo(desde=desde, hasta=hasta, filtro=filtro)
        ctx["por_categoria"] = services.gastos_por_categoria(desde=desde, hasta=hasta)
        ctx["top_productos"] = services.top_productos(desde=desde, hasta=hasta, filtro=filtro)
        ctx["clientes_saldo"] = services.clientes_con_saldo()

        # Accesos rápidos: pocos y directos (el resto se cubre con el mes o el
        # rango de fechas de la barra superior).
        mes_actual = hoy.strftime("%Y-%m")
        mes_pasado = (hoy.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
        d7 = (hoy - timedelta(days=6), hoy)
        extra = {"franja": franja} if franja else {}
        ctx["rangos_rapidos"] = [
            {
                "etiqueta": _("Hoy"),
                "qs": urlencode({"desde": hoy.isoformat(), "hasta": hoy.isoformat(), **extra}),
                "activo": modo == "rango" and desde == hoy and hasta == hoy,
            },
            {
                "etiqueta": _("Últimos 7 días"),
                "qs": urlencode({"desde": d7[0].isoformat(), "hasta": d7[1].isoformat(), **extra}),
                "activo": modo == "rango" and (desde, hasta) == d7,
            },
            {
                "etiqueta": _("Este mes"),
                "qs": urlencode({"mes": mes_actual, **extra}),
                "activo": modo == "mes" and ctx["mes_valor"] == mes_actual,
            },
            {
                "etiqueta": _("Mes pasado"),
                "qs": urlencode({"mes": mes_pasado, **extra}),
                "activo": modo == "mes" and ctx["mes_valor"] == mes_pasado,
            },
        ]
        return ctx


class ComidasRapidasView(RolRequeridoMixin, TemplateView):
    """Lo que dejaron las comidas rápidas: por defecto, el último fin de semana.
    `?desde=` y `?hasta=` para otras fechas."""

    roles_permitidos = ()  # solo ADMINISTRADOR / superusuario
    template_name = "reportes/comidas_rapidas.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        hoy = date.today()
        desde, hasta = periodo_fin_de_semana(hoy)
        if self.request.GET.get("desde") and self.request.GET.get("hasta"):
            desde = _parse_fecha(self.request.GET["desde"], desde)
            hasta = _parse_fecha(self.request.GET["hasta"], hasta)
            if hasta < desde:
                desde, hasta = hasta, desde
        anterior = periodo_fin_de_semana(desde - timedelta(days=1))
        siguiente = periodo_fin_de_semana(hasta + timedelta(days=5))
        ctx.update({
            "titulo_seccion": _("Comidas rápidas"),
            "desde": desde,
            "hasta": hasta,
            "hoy_iso": hoy.isoformat(),
            "reporte": services.reporte_comidas_rapidas(desde=desde, hasta=hasta),
            "qs_anterior": urlencode({"desde": anterior[0].isoformat(), "hasta": anterior[1].isoformat()}),
            "qs_siguiente": urlencode({"desde": siguiente[0].isoformat(), "hasta": siguiente[1].isoformat()})
            if siguiente[0] <= hoy else "",
        })
        return ctx


SESION_PREVIA = "historico_previa"


class HistoricoView(RolRequeridoMixin, TemplateView):
    """Carga del histórico de ventas y gastos desde Excel (solo ADMINISTRADOR).

    Paso 1: se sube el Excel y la previa queda en la sesión.
    Paso 2: el administrador revisa los totales por mes y confirma (o descarta).
    """

    roles_permitidos = ()
    template_name = "reportes/historico.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        previa = self.request.session.get(SESION_PREVIA)
        ctx["titulo_seccion"] = _("Histórico")
        ctx.setdefault("form", HistoricoExcelForm())
        ctx["previa"] = previa
        ctx["resumen"] = historico.resumen_previa(previa) if previa else None
        ctx["lotes"] = LoteHistorico.objects.select_related("usuario")[:50]
        ctx["acumulado"] = historico.acumulado_anio(date.today().year)
        return ctx

    def post(self, request, *args, **kwargs):
        accion = request.POST.get("accion")
        if accion == "descartar":
            request.session.pop(SESION_PREVIA, None)
            return redirect("reportes:historico")
        if accion == "confirmar":
            return self._confirmar(request)

        form = HistoricoExcelForm(request.POST, request.FILES)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))
        archivo = form.cleaned_data["archivo"]
        try:
            previa = historico.leer_libro(archivo.read(), nombre_archivo=archivo.name)
        except (ValidationError, ElementTree.ParseError, KeyError) as e:
            mensaje = e.messages[0] if isinstance(e, ValidationError) else _("No pude leer el Excel. Usa la plantilla.")
            form.add_error("archivo", mensaje)
            return self.render_to_response(self.get_context_data(form=form))
        request.session[SESION_PREVIA] = previa
        return redirect("reportes:historico")

    def _confirmar(self, request):
        previa = request.session.get(SESION_PREVIA)
        if not previa:
            messages.error(request, _("No hay un Excel pendiente por cargar."))
            return redirect("reportes:historico")
        try:
            lote = historico.cargar_lote(previa=previa, usuario=request.user)
        except ValidationError as e:
            for m in e.messages:
                messages.error(request, m)
            return redirect("reportes:historico")
        request.session.pop(SESION_PREVIA, None)
        messages.success(
            request,
            _("Histórico cargado: %(a)s, del %(d)s al %(h)s.")
            % {"a": lote.archivo, "d": lote.desde.strftime("%d/%m/%Y"), "h": lote.hasta.strftime("%d/%m/%Y")},
        )
        return redirect("reportes:historico")


class HistoricoAnularView(RolRequeridoMixin, View):
    roles_permitidos = ()

    def post(self, request, pk):
        try:
            lote = historico.anular_lote(lote_id=pk)
        except LoteHistorico.DoesNotExist:
            raise Http404
        except ValidationError as e:
            messages.error(request, e.messages[0])
        else:
            messages.success(request, _("Lote anulado: ya no cuenta en los reportes (%(a)s).") % {"a": lote.archivo})
        return redirect("reportes:historico")


class HistoricoPlantillaView(RolRequeridoMixin, View):
    """Plantilla .xlsx con una columna por cada medio de pago activo."""

    roles_permitidos = ()

    def get(self, request, *args, **kwargs):
        metodos = list(
            MetodoPago.objects.filter(estado=MetodoPago.Estado.ACTIVO).values_list("nombre", flat=True)
        )
        categorias = ", ".join(CategoriaGasto.objects.values_list("nombre", flat=True))
        instrucciones = [
            [str(_("Cómo llenar esta plantilla"))],
            [str(_("1. Hoja «Ventas»: una fila por día. Fecha (dd/mm/aaaa) y lo vendido ese día en cada medio de pago."))],
            [str(_("2. Hoja «Gastos»: una fila por gasto. Fecha, concepto, valor y, si quieres, la categoría."))],
            [str(_("3. Las filas de «Total» se ignoran; las celdas vacías cuentan como 0."))],
            [str(_("4. Puedes tener varias hojas («Ventas enero», «Ventas febrero»…): cuentan todas las que empiecen por Ventas o Gastos."))],
            [str(_("5. Solo días ANTES de empezar a usar ZeraGest. Lo de después ya lo registra la app."))],
            [str(_("Medios de pago:")) + " " + ", ".join(metodos)],
            [str(_("Categorías de gasto:")) + " " + categorias],
        ]
        return exportar.respuesta_xlsx(
            "plantilla-historico",
            [
                (str(_("Instrucciones")), instrucciones),
                ("Ventas", [["Fecha", *metodos]]),
                ("Gastos", [["Fecha", "Concepto", "Valor", "Categoría"]]),
            ],
        )


class ReporteExportarView(RolRequeridoMixin, View):
    """Descarga del reporte del período como archivo .xlsx (solo ADMINISTRADOR)."""

    roles_permitidos = ()

    def get(self, request, *args, **kwargs):
        from apps.preferencias.seleccion import moneda_actual

        desde, hasta, _modo = _rango_get(request.GET)
        contenido = exportar.reporte_xlsx(
            desde=desde, hasta=hasta, moneda=moneda_actual(request)
        )
        resp = HttpResponse(contenido, content_type=exportar.CONTENT_TYPE)
        nombre = f"reporte-zeragest-{desde:%Y%m%d}-{hasta:%Y%m%d}.xlsx"
        resp["Content-Disposition"] = f'attachment; filename="{nombre}"'
        return resp
