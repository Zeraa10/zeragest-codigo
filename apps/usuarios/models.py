from django.contrib.auth.models import AbstractUser
from django.db import models


class Usuario(AbstractUser):
    class Rol(models.TextChoices):
        ADMINISTRADOR = "ADMIN", "Administrador"
        ENCARGADO_PEDIDOS = "ENCARGADO_PEDIDOS", "Encargado de pedidos"
        COCINERO = "COCINERO", "Cocinero"
        CLIENTE = "CLIENTE", "Cliente"

    rol = models.CharField(
        max_length=20,
        choices=Rol.choices,
        default=Rol.CLIENTE,
        verbose_name="rol",
    )

    telefono = models.CharField(
        max_length=20,
        blank=True,
        verbose_name="teléfono",
    )

    @property
    def es_gestion(self) -> bool:
        """Puede gestionar clientes, productos y pagos, y ver los gastos:
        administrador (o superusuario) y encargado de pedidos. Debe coincidir con los
        `roles_permitidos = GESTION` de las vistas; se usa en las plantillas
        para no mostrar enlaces que darían 403 (p. ej. al cocinero)."""
        return self.is_superuser or self.rol in (self.Rol.ADMINISTRADOR, self.Rol.ENCARGADO_PEDIDOS)

    @property
    def puede_registrar_gastos(self) -> bool:
        """Registrar o editar gastos es solo del administrador (o superusuario).
        Coincide con `roles_permitidos = ()` de esas vistas en apps/gastos/views.py."""
        return self.is_superuser or self.rol == self.Rol.ADMINISTRADOR

    @property
    def es_cocina(self) -> bool:
        """Puede ver pedidos y la pantalla de cocina: gestión + cocinero.
        Coincide con `COCINA` de apps/pedidos/views.py."""
        return self.es_gestion or self.rol == self.Rol.COCINERO

    def __str__(self):
        nombre = self.get_full_name() or self.username
        return f"{nombre} ({self.get_rol_display()})"