"""
Histórico de ventas y gastos cargado desde Excel (antes de usar ZeraGest).

Tablas de **soporte** (managed=True), no de negocio: no crean pedidos, pagos
ni gastos, así que no tocan saldos, cierres de caja, conteo de pedidos ni
productos más vendidos. Reportes las suma a ventas, gastos y utilidad.

Cada archivo subido es un `LoteHistorico`. Un lote mal cargado no se borra:
se **anula** (estado) y deja de contar en los reportes.
"""
from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _


class LoteHistorico(models.Model):
    class Estado(models.TextChoices):
        ACTIVO = "activo", _("Activo")
        ANULADO = "anulado", _("Anulado")

    archivo = models.CharField(_("archivo"), max_length=255)
    desde = models.DateField(_("desde"))
    hasta = models.DateField(_("hasta"))
    total_ventas = models.DecimalField(_("total ventas"), max_digits=14, decimal_places=2, default=0)
    total_gastos = models.DecimalField(_("total gastos"), max_digits=14, decimal_places=2, default=0)
    estado = models.CharField(
        _("estado"), max_length=10, choices=Estado.choices, default=Estado.ACTIVO
    )
    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="lotes_historicos",
        verbose_name=_("cargado por"),
    )
    creado_en = models.DateTimeField(_("cargado en"), auto_now_add=True)
    anulado_en = models.DateTimeField(_("anulado en"), null=True, blank=True)

    class Meta:
        db_table = "reportes_lote_historico"
        ordering = ["-creado_en"]
        verbose_name = _("lote histórico")
        verbose_name_plural = _("lotes históricos")

    def __str__(self):
        return f"{self.archivo} ({self.desde:%d/%m/%Y} – {self.hasta:%d/%m/%Y})"


class VentaHistorica(models.Model):
    """Total vendido un día por un medio de pago (una celda de la hoja Ventas)."""

    lote = models.ForeignKey(
        LoteHistorico, on_delete=models.CASCADE, related_name="ventas", verbose_name=_("lote")
    )
    fecha = models.DateField(_("fecha"))
    # Referencia blanda a `metodo_pago` (tabla de negocio, managed=False) +
    # copia del nombre, por si el método se renombra o desactiva después.
    metodo_pago_id = models.BigIntegerField(_("id del método de pago"))
    metodo_nombre = models.CharField(_("medio de pago"), max_length=60)
    valor = models.DecimalField(_("valor"), max_digits=12, decimal_places=2)

    class Meta:
        db_table = "reportes_venta_historica"
        ordering = ["fecha", "metodo_nombre"]
        verbose_name = _("venta histórica")
        verbose_name_plural = _("ventas históricas")
        indexes = [models.Index(fields=["fecha"], name="reportes_vh_fecha_idx")]


class GastoHistorico(models.Model):
    """Un gasto de un día (una fila de la hoja Gastos)."""

    lote = models.ForeignKey(
        LoteHistorico, on_delete=models.CASCADE, related_name="gastos", verbose_name=_("lote")
    )
    fecha = models.DateField(_("fecha"))
    concepto = models.CharField(_("concepto"), max_length=150)
    # Referencia blanda a `categoria_gasto` (puede quedar vacía) + copia del nombre.
    categoria_gasto_id = models.BigIntegerField(_("id de la categoría"), null=True, blank=True)
    categoria_nombre = models.CharField(_("categoría"), max_length=60, blank=True)
    valor = models.DecimalField(_("valor"), max_digits=12, decimal_places=2)

    class Meta:
        db_table = "reportes_gasto_historico"
        ordering = ["fecha", "id"]
        verbose_name = _("gasto histórico")
        verbose_name_plural = _("gastos históricos")
        indexes = [models.Index(fields=["fecha"], name="reportes_gh_fecha_idx")]
