from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from apps.clientes.models import Cliente
from apps.productos.models import Producto


class Pedido(models.Model):
    class Estado(models.TextChoices):
        RECIBIDO = "recibido", _("Recibido")
        EN_PREPARACION = "en_preparacion", _("En preparación")
        LISTO = "listo", _("Listo")
        ENTREGADO = "entregado", _("Entregado")
        CANCELADO = "cancelado", _("Cancelado")

    class Origen(models.TextChoices):
        WHATSAPP = "whatsapp", "WhatsApp"
        PRESENCIAL = "presencial", _("Presencial")
        LLAMADA = "llamada", _("Llamada")

    cliente = models.ForeignKey(
        Cliente,
        db_column="cliente_id",
        on_delete=models.PROTECT,
        related_name="pedidos",
    )

    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        db_column="usuario_id",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="pedidos_gestionados",
    )

    fecha = models.DateTimeField(
        auto_now_add=True,
    )

    estado = models.CharField(
        max_length=30,
        choices=Estado.choices,
        default=Estado.RECIBIDO,
    )

    total = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=0,
    )

    observaciones = models.TextField(
        blank=True,
        null=True,
    )

    origen = models.CharField(
        max_length=20,
        choices=Origen.choices,
        default=Origen.PRESENCIAL,
    )

    # Medio de pago ACORDADO (cómo dijo el cliente que va a pagar). El pago
    # real queda en `pago.metodo_pago_id`. Columna nullable: los pedidos
    # anteriores al 2026-10-01 no lo tienen.
    metodo_pago = models.ForeignKey(
        "pagos.MetodoPago",
        db_column="metodo_pago_id",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="pedidos",
        verbose_name=_("medio de pago"),
    )

    class Meta:
        db_table = "pedido"
        managed = False
        verbose_name = "pedido"
        verbose_name_plural = "pedidos"
        ordering = ["-fecha"]

    def __str__(self):
        return f"Pedido #{self.pk} — {self.cliente}"


class DetallePedido(models.Model):
    pedido = models.ForeignKey(
        Pedido,
        db_column="pedido_id",
        on_delete=models.CASCADE,
        related_name="detalles",
    )

    producto = models.ForeignKey(
        Producto,
        db_column="producto_id",
        on_delete=models.PROTECT,
        related_name="detalles_pedido",
    )

    cantidad = models.PositiveIntegerField()

    precio_unitario = models.DecimalField(
        max_digits=10,
        decimal_places=2,
    )

    subtotal = models.DecimalField(
        max_digits=12,
        decimal_places=2,
    )

    observaciones = models.TextField(
        blank=True,
        null=True,
    )

    class Meta:
        db_table = "detalle_pedido"
        managed = False
        verbose_name = "detalle de pedido"
        verbose_name_plural = "detalles de pedido"
        ordering = ["id"]

    def __str__(self):
        return f"{self.producto} × {self.cantidad}"