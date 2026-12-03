from django.db import models
from django.utils.translation import gettext_lazy as _


class Categoria(models.Model):
    class Estado(models.TextChoices):
        ACTIVA = "activa", _("Activa")
        INACTIVA = "inactiva", _("Inactiva")

    nombre = models.CharField(
        max_length=80,
        unique=True,
    )

    descripcion = models.TextField(
        blank=True,
        null=True,
    )

    estado = models.CharField(
        max_length=20,
        choices=Estado.choices,
        default=Estado.ACTIVA,
    )

    class Meta:
        db_table = "categoria"
        managed = False
        verbose_name = "categoría"
        verbose_name_plural = "categorías"
        ordering = ["nombre"]

    def __str__(self):
        return self.nombre


class Producto(models.Model):
    class Estado(models.TextChoices):
        ACTIVO = "activo", _("Activo")
        INACTIVO = "inactivo", _("Inactivo")

    categoria = models.ForeignKey(
        Categoria,
        db_column="categoria_id",
        on_delete=models.PROTECT,
        related_name="productos",
    )

    nombre = models.CharField(
        max_length=120,
    )

    precio = models.DecimalField(
        max_digits=10,
        decimal_places=2,
    )

    disponible = models.BooleanField(
        default=True,
    )

    estado = models.CharField(
        max_length=20,
        choices=Estado.choices,
        default=Estado.ACTIVO,
    )

    descripcion = models.TextField(
        blank=True,
        null=True,
    )

    fecha_creacion = models.DateTimeField(
        auto_now_add=True,
    )

    class Meta:
        db_table = "producto"
        managed = False
        verbose_name = "producto"
        verbose_name_plural = "productos"
        ordering = ["nombre"]

    def __str__(self):
        return f"{self.nombre} — ${self.precio}"