from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.pagos import negocios


class CategoriaGasto(models.Model):
    nombre = models.CharField(
        max_length=80,
        unique=True,
    )

    descripcion = models.TextField(
        blank=True,
        null=True,
    )

    class Meta:
        db_table = "categoria_gasto"
        managed = False
        verbose_name = "categoría de gasto"
        verbose_name_plural = "categorías de gasto"
        ordering = ["nombre"]

    def __str__(self):
        return self.nombre


class Gasto(models.Model):
    class Origen(models.TextChoices):
        UTILIDAD = "utilidad", _("Utilidad / libre")
        BASE = "base", _("Base")

    categoria_gasto = models.ForeignKey(
        CategoriaGasto,
        db_column="categoria_gasto_id",
        on_delete=models.PROTECT,
        related_name="gastos",
    )

    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        db_column="usuario_id",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="gastos_registrados",
    )

    concepto = models.CharField(
        max_length=150,
    )

    valor = models.DecimalField(
        max_digits=12,
        decimal_places=2,
    )

    # La columna acepta cualquier timestamp (DEFAULT CURRENT_TIMESTAMP en la BD);
    # se usa `default` en vez de `auto_now_add` para permitir registrar gastos
    # con fecha pasada. No cambia el esquema.
    fecha = models.DateTimeField(
        default=timezone.now,
    )

    observaciones = models.TextField(
        blank=True,
        null=True,
    )

    # Columna agregada con database/2026-11-03_gasto_metodo_pago.sql. NULL en
    # los gastos de antes; el formulario la exige en los nuevos.
    metodo_pago = models.ForeignKey(
        "pagos.MetodoPago",
        db_column="metodo_pago_id",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="gastos",
    )
    # Columna agregada con database/2026-11-04_gasto_negocio.sql.
    negocio = models.CharField(
        max_length=20, choices=negocios.OPCIONES, default=negocios.RESTAURANTE
    )
    # Columnas agregadas con database/2026-11-06_gastos_repartidos_y_origen.sql.
    # De dónde salió la plata: solo lo que sale de la base cambia el conteo de la caja.
    origen = models.CharField(
        max_length=20, choices=Origen.choices, default=Origen.UTILIDAD
    )
    # Con rango, la compra se reparte entre esos días (ver `GastoPorcion`).
    cubre_desde = models.DateField(null=True, blank=True)
    cubre_hasta = models.DateField(null=True, blank=True)

    class Meta:
        db_table = "gasto"
        managed = False
        verbose_name = "gasto"
        verbose_name_plural = "gastos"
        ordering = ["-fecha"]

    def __str__(self):
        return f"{self.concepto} — ${self.valor}"

    @property
    def es_repartido(self):
        return self.cubre_desde is not None

    @property
    def sale_de_la_base(self):
        return self.origen == self.Origen.BASE


class GastoPorcion(models.Model):
    """Lo que le toca a un día de una compra repartida. No es un gasto aparte:
    es una fracción de la compra, y se regenera si la compra se edita."""

    gasto = models.ForeignKey(
        Gasto,
        db_column="gasto_id",
        on_delete=models.CASCADE,
        related_name="porciones",
    )
    fecha = models.DateField()
    valor = models.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        db_table = "gasto_porcion"
        managed = False
        verbose_name = "porción de gasto"
        verbose_name_plural = "porciones de gasto"
        ordering = ["fecha"]

    def __str__(self):
        return f"{self.fecha:%d/%m/%Y} — ${self.valor}"


class GastoPorDia(models.Model):
    """El gasto de cada día: los diarios completos y las porciones de los
    repartidos. Es una vista de PostgreSQL y solo se lee. Cierres y reportes
    suman desde aquí; así una compra repartida no se cuenta dos veces."""

    id = models.CharField(primary_key=True, max_length=30)
    gasto = models.ForeignKey(
        Gasto, db_column="gasto_id", on_delete=models.DO_NOTHING, related_name="+"
    )
    dia = models.DateField()
    valor = models.DecimalField(max_digits=12, decimal_places=2)
    categoria_gasto = models.ForeignKey(
        CategoriaGasto, db_column="categoria_gasto_id", on_delete=models.DO_NOTHING, related_name="+"
    )
    negocio = models.CharField(max_length=20, choices=negocios.OPCIONES)
    metodo_pago = models.ForeignKey(
        "pagos.MetodoPago", db_column="metodo_pago_id", on_delete=models.DO_NOTHING,
        null=True, blank=True, related_name="+",
    )
    origen = models.CharField(max_length=20, choices=Gasto.Origen.choices)

    class Meta:
        db_table = "vista_gasto_por_dia"
        managed = False
        verbose_name = "gasto por día"
        verbose_name_plural = "gastos por día"