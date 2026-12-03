from django.db import models
from django.utils.translation import gettext_lazy as _

from apps.clientes.models import Cliente
from apps.pedidos.models import Pedido


class MensajeWhatsApp(models.Model):
    class Tipo(models.TextChoices):
        ENTRANTE = "entrante", _("Entrante")
        SALIENTE = "saliente", _("Saliente")
        AUTOMATICO = "automatico", _("Automático")

    class EstadoAtencion(models.TextChoices):
        PENDIENTE = "pendiente", _("Pendiente")
        ATENDIDO = "atendido", _("Atendido")
        ERROR = "error", _("Error")

    cliente = models.ForeignKey(
        Cliente,
        db_column="cliente_id",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="mensajes_whatsapp",
    )

    numero_telefono = models.CharField(
        max_length=30,
    )

    mensaje = models.TextField()

    fecha = models.DateTimeField(
        auto_now_add=True,
    )

    tipo = models.CharField(
        max_length=20,
        choices=Tipo.choices,
    )

    estado_atencion = models.CharField(
        max_length=20,
        choices=EstadoAtencion.choices,
        default=EstadoAtencion.PENDIENTE,
    )

    pedido = models.ForeignKey(
        Pedido,
        db_column="pedido_id",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="mensajes_whatsapp",
    )

    class Meta:
        db_table = "mensaje_whatsapp"
        managed = False
        verbose_name = "mensaje de WhatsApp"
        verbose_name_plural = "mensajes de WhatsApp"
        ordering = ["-fecha"]

    def __str__(self):
        return f"{self.get_tipo_display()} — {self.numero_telefono}"

    @property
    def numero_wa(self):
        """Número solo con dígitos y en formato internacional, para enlaces wa.me.

        Un celular colombiano de 10 dígitos se antepone con el indicativo 57.
        No modifica la base: es solo para construir el enlace.
        """
        digitos = "".join(c for c in self.numero_telefono if c.isdigit())
        if len(digitos) == 10:
            return "57" + digitos
        return digitos

    @property
    def extracto(self):
        """Primera línea del mensaje, recortada, para mostrar en la bandeja."""
        texto = " ".join(self.mensaje.split())
        return texto if len(texto) <= 90 else texto[:89] + "…"