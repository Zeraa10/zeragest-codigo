from django.db import models
from django.utils.translation import gettext_lazy as _


class Cliente(models.Model):
    class Estado(models.TextChoices):
        ACTIVO = "activo", _("Activo")
        INACTIVO = "inactivo", _("Inactivo")

    nombre_o_referencia = models.CharField(
        max_length=150,
        verbose_name="nombre o referencia",
    )

    telefono = models.CharField(
        max_length=30,
        blank=True,
        null=True,
    )

    cuenta_acumulada_activa = models.BooleanField(
        default=False,
        verbose_name="cuenta acumulada activa",
    )

    saldo_pendiente = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        default=0,
    )

    # Acuerdo con el cliente: paga menos en los menús numerados y las bandejas.
    # El descuento es uno solo. Ver `apps.pedidos.services.precio_de_venta`.
    tiene_acuerdo = models.BooleanField(
        default=False,
        verbose_name="cliente con acuerdo",
    )

    # Opcional, para quien paga menos que el descuento general: lo que paga por
    # cada menú numerado. Queda fijo aunque suba el menú.
    precio_menu_acordado = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        blank=True,
        null=True,
        verbose_name="precio acordado de menú",
    )

    fecha_registro = models.DateTimeField(
        auto_now_add=True,
    )

    estado = models.CharField(
        max_length=20,
        choices=Estado.choices,
        default=Estado.ACTIVO,
    )

    observaciones = models.TextField(
        blank=True,
        null=True,
    )

    class Meta:
        db_table = "cliente"
        managed = False
        verbose_name = "cliente"
        verbose_name_plural = "clientes"
        ordering = ["nombre_o_referencia"]

    def __str__(self):
        return self.nombre_o_referencia

    # --- Propiedades de presentación (no son columnas de la tabla) ---

    @property
    def codigo(self):
        """Código corto legible para la UI: 3 letras del nombre + id."""
        letras = "".join(c for c in self.nombre_o_referencia if c.isalpha())[:3].upper()
        return f"{letras or 'CLI'}-{self.pk:03d}"

    @property
    def iniciales(self):
        partes = self.nombre_o_referencia.split()
        if not partes:
            return "?"
        iniciales = partes[0][:1]
        if len(partes) > 1:
            iniciales += partes[1][:1]
        return iniciales.upper()