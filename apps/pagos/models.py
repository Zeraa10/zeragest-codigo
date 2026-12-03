from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from apps.clientes.models import Cliente

from . import negocios


class MetodoPago(models.Model):
    class Estado(models.TextChoices):
        ACTIVO = "activo", _("Activo")
        INACTIVO = "inactivo", _("Inactivo")

    nombre = models.CharField(
        max_length=50,
        unique=True,
    )

    estado = models.CharField(
        max_length=20,
        choices=Estado.choices,
        default=Estado.ACTIVO,
    )

    class Meta:
        db_table = "metodo_pago"
        managed = False
        verbose_name = "método de pago"
        verbose_name_plural = "métodos de pago"
        ordering = ["nombre"]

    def __str__(self):
        return self.nombre


class Pago(models.Model):
    class Tipo(models.TextChoices):
        PAGO_PEDIDO = "pago_pedido", _("Pago de pedido")
        ABONO_CUENTA = "abono_cuenta", _("Abono a cuenta")

    pedido = models.ForeignKey(
        "pedidos.Pedido",
        db_column="pedido_id",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="pagos",
    )

    cliente = models.ForeignKey(
        Cliente,
        db_column="cliente_id",
        on_delete=models.PROTECT,
        related_name="pagos",
    )

    metodo_pago = models.ForeignKey(
        MetodoPago,
        db_column="metodo_pago_id",
        on_delete=models.PROTECT,
        related_name="pagos",
    )

    valor = models.DecimalField(
        max_digits=12,
        decimal_places=2,
    )

    fecha = models.DateTimeField(
        auto_now_add=True,
    )

    tipo = models.CharField(
        max_length=30,
        choices=Tipo.choices,
    )

    observaciones = models.TextField(
        blank=True,
        null=True,
    )

    class Meta:
        db_table = "pago"
        managed = False
        verbose_name = "pago"
        verbose_name_plural = "pagos"
        ordering = ["-fecha"]

    def __str__(self):
        return f"{self.get_tipo_display()} — ${self.valor}"


class MovimientoCuenta(models.Model):
    class TipoMovimiento(models.TextChoices):
        CARGO = "cargo", _("Cargo")
        ABONO = "abono", _("Abono")

    cliente = models.ForeignKey(
        Cliente,
        db_column="cliente_id",
        on_delete=models.PROTECT,
        related_name="movimientos_cuenta",
    )

    pedido = models.ForeignKey(
        "pedidos.Pedido",
        db_column="pedido_id",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="movimientos_cuenta",
    )

    pago = models.ForeignKey(
        Pago,
        db_column="pago_id",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="movimientos_cuenta",
    )

    tipo_movimiento = models.CharField(
        max_length=20,
        choices=TipoMovimiento.choices,
    )

    valor = models.DecimalField(
        max_digits=12,
        decimal_places=2,
    )

    fecha = models.DateTimeField(
        auto_now_add=True,
    )

    saldo_resultante = models.DecimalField(
        max_digits=12,
        decimal_places=2,
    )

    observaciones = models.TextField(
        blank=True,
        null=True,
    )

    class Meta:
        db_table = "movimiento_cuenta"
        managed = False
        verbose_name = "movimiento de cuenta"
        verbose_name_plural = "movimientos de cuenta"
        ordering = ["-fecha"]

    def __str__(self):
        return f"{self.get_tipo_movimiento_display()} — ${self.valor}"

class SaldoAFavor(models.Model):
    """Lo que le debemos a un cliente por un pedido: vueltas que no se llevaron
    o plata que pagó de más. La lógica está en `saldos_favor.py`.

    Tabla de **soporte** (managed=True). `pedido_id`, `cliente_id` y
    `metodo_pago_id` son referencias sin FK porque apuntan a tablas de negocio.
    """

    class Tipo(models.TextChoices):
        VUELTAS = "vueltas", _("Vueltas")
        A_FAVOR = "a_favor", _("Saldo a favor")

    class Estado(models.TextChoices):
        PENDIENTE = "pendiente", _("Pendiente")
        SALDADO = "saldado", _("Saldado")
        ANULADO = "anulado", _("Anulado")

    pedido_id = models.BigIntegerField(db_index=True)
    cliente_id = models.BigIntegerField(db_index=True)
    # Por dónde entró la plata: al descontarla de otro pedido, el pago va por ahí.
    metodo_pago_id = models.BigIntegerField()
    tipo = models.CharField(max_length=20, choices=Tipo.choices, default=Tipo.VUELTAS)
    valor = models.DecimalField(max_digits=12, decimal_places=2)
    usado = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # La parte de `usado` que se le entregó en la mano, y cuándo (para el cierre).
    entregado = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    entregado_en = models.DateTimeField(null=True, blank=True)
    estado = models.CharField(
        max_length=20, choices=Estado.choices, default=Estado.PENDIENTE, db_index=True
    )
    nota = models.CharField(max_length=200, blank=True)
    historial = models.TextField(blank=True)
    fecha = models.DateTimeField(auto_now_add=True)
    creado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )

    class Meta:
        db_table = "pagos_saldo_a_favor"
        verbose_name = "saldo a favor"
        verbose_name_plural = "saldos a favor"
        ordering = ["-fecha"]

    def __str__(self):
        return f"{self.get_tipo_display()} — pedido #{self.pedido_id}"

    @property
    def pendiente(self):
        return self.valor - self.usado


class CierreCaja(models.Model):
    """Cierre de caja de un día, guardado para llevar la contabilidad.

    Tabla de **soporte** (managed=True), no de negocio: no cambia pagos ni
    saldos, solo deja constancia del cuadre. Los valores del sistema
    (`efectivo`, `vueltas`, `total_ingresos`, `detalle`) se copian del día al
    guardar; así, si después entra otro pago, la pantalla avisa que el cierre
    quedó desactualizado.

    Desde `caja.INICIO_CIERRE_NUEVO` el cálculo cambió: los cierres de antes
    quedan con `metodo=anterior`. En ellos, `gastos_efectivo` tiene los gastos; en
    los nuevos, los que tocan la caja van en `gastos_base`.
    """

    class Metodo(models.TextChoices):
        ANTERIOR = "anterior", _("Anterior")
        NUEVO = "nuevo", _("Nuevo")

    fecha = models.DateField(_("fecha"))
    # Un cierre por día y por negocio: cada uno cuenta su propio efectivo.
    negocio = models.CharField(
        _("negocio"), max_length=20, choices=negocios.OPCIONES, default=negocios.RESTAURANTE
    )
    base = models.DecimalField(_("base inicial"), max_digits=12, decimal_places=2, default=0)
    efectivo = models.DecimalField(_("efectivo recibido"), max_digits=12, decimal_places=2, default=0)
    vueltas = models.DecimalField(_("vueltas entregadas"), max_digits=12, decimal_places=2, default=0)
    gastos_efectivo = models.DecimalField(
        _("gastos en efectivo"), max_digits=12, decimal_places=2, default=0
    )
    esperado = models.DecimalField(_("debe haber"), max_digits=12, decimal_places=2, default=0)
    contado = models.DecimalField(_("efectivo contado"), max_digits=12, decimal_places=2, default=0)
    diferencia = models.DecimalField(_("diferencia"), max_digits=12, decimal_places=2, default=0)
    deja_base = models.DecimalField(
        _("base para el día siguiente"), max_digits=12, decimal_places=2, default=0
    )
    total_ingresos = models.DecimalField(
        _("ingresos del día"), max_digits=12, decimal_places=2, default=0
    )
    metodo = models.CharField(
        _("método de cálculo"), max_length=20, choices=Metodo.choices, default=Metodo.ANTERIOR
    )
    vendido = models.DecimalField(_("vendido"), max_digits=12, decimal_places=2, default=0)
    a_cuenta = models.DecimalField(_("a cuenta acumulada"), max_digits=12, decimal_places=2, default=0)
    sin_pagar = models.DecimalField(_("sin pagar"), max_digits=12, decimal_places=2, default=0)
    otros_cobros = models.DecimalField(
        _("cobros que no son ventas del día"), max_digits=12, decimal_places=2, default=0
    )
    gastos_base = models.DecimalField(
        _("gastos sacados de la base"), max_digits=12, decimal_places=2, default=0
    )
    vueltas_pendientes = models.DecimalField(
        _("vueltas por devolver"), max_digits=12, decimal_places=2, default=0
    )
    # El cuadre del corte: la diferencia queda en cero y aquí se conserva la real.
    forzado = models.BooleanField(_("cuadre forzado"), default=False)
    diferencia_original = models.DecimalField(
        _("diferencia antes de forzar"), max_digits=12, decimal_places=2, null=True, blank=True
    )
    # [{"nombre": "Nequi", "debio": "45000.00", "entro": "40000.00",
    #   "sin_pagar": "5000.00", ...}, ...] — en los cierres de antes:
    # [{"nombre": "Nequi", "total": "45000.00"}, ...].
    detalle = models.JSONField(_("por medio de pago"), default=list, blank=True)
    observaciones = models.TextField(_("observaciones"), blank=True)
    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cierres_caja",
        verbose_name=_("cerrado por"),
    )
    creado_en = models.DateTimeField(_("creado en"), auto_now_add=True)
    actualizado_en = models.DateTimeField(_("actualizado en"), auto_now=True)

    class Meta:
        db_table = "pagos_cierre_caja"
        ordering = ["-fecha"]
        constraints = [
            models.UniqueConstraint(
                fields=("fecha", "negocio"), name="pagos_cierre_una_vez_por_dia_y_negocio"
            ),
        ]
        verbose_name = _("cierre de caja")
        verbose_name_plural = _("cierres de caja")

    def __str__(self):
        return f"Cierre {self.fecha:%Y-%m-%d}"

    @property
    def diferencia_abs(self):
        return abs(self.diferencia)

    @property
    def retirar(self):
        """Efectivo que se saca de la caja: lo contado menos la base que queda y
        las vueltas por devolver, que también se quedan en la caja."""
        return max(self.contado - self.deja_base - self.vueltas_pendientes, 0)
