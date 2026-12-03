from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from apps.pedidos.models import Pedido


class Notificacion(models.Model):
    class Tipo(models.TextChoices):
        NUEVO_PEDIDO = "nuevo_pedido", _("Nuevo pedido")
        CAMBIO_ESTADO = "cambio_estado", _("Cambio de estado")
        SALDO_PENDIENTE = "saldo_pendiente", _("Saldo pendiente")
        OTRO = "otro", _("Otro")

    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        db_column="usuario_id",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="notificaciones",
    )

    pedido = models.ForeignKey(
        Pedido,
        db_column="pedido_id",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="notificaciones",
    )

    mensaje = models.CharField(
        max_length=255,
    )

    tipo = models.CharField(
        max_length=30,
        choices=Tipo.choices,
    )

    fecha = models.DateTimeField(
        auto_now_add=True,
    )

    leida = models.BooleanField(
        default=False,
    )

    class Meta:
        db_table = "notificacion"
        managed = False
        verbose_name = "notificación"
        verbose_name_plural = "notificaciones"
        ordering = ["-fecha"]

    def __str__(self):
        return f"{self.get_tipo_display()} — {self.mensaje[:45]}"

class PushSuscripcion(models.Model):
    """Un dispositivo (celular, tablet, PC) que aceptó recibir notificaciones
    push de un usuario. Tabla de **soporte** (managed=True): no es de negocio.
    La crea el navegador al tocar «Activar en este dispositivo»; si el
    servicio de push responde que ya no existe (404/410), se borra sola."""

    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="suscripciones_push",
    )
    endpoint = models.CharField(_("endpoint"), max_length=1000, unique=True)
    p256dh = models.CharField(max_length=200)
    auth = models.CharField(max_length=100)
    navegador = models.CharField(_("navegador"), max_length=200, blank=True)
    creada_en = models.DateTimeField(_("creada en"), auto_now_add=True)

    class Meta:
        db_table = "notificaciones_push_suscripcion"
        verbose_name = _("suscripción push")
        verbose_name_plural = _("suscripciones push")

    def __str__(self):
        return f"{self.usuario} — {self.navegador or 'dispositivo'}"
