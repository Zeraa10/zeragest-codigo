"""
Autorización por rol, reutilizable en toda la aplicación.

- `RolRequeridoMixin`  → para vistas basadas en clases.
- `rol_requerido(...)` → decorador para vistas de función (acciones POST).

Regla común: el rol ADMINISTRADOR (y cualquier superusuario) siempre pasa;
los demás roles deben estar en la lista de roles permitidos de la vista.
"""
from functools import wraps

from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.core.exceptions import PermissionDenied

from .models import Usuario


def _tiene_rol(usuario, roles) -> bool:
    if not usuario.is_authenticated:
        return False
    if usuario.is_superuser or usuario.rol == Usuario.Rol.ADMINISTRADOR:
        return True
    return usuario.rol in roles


class RolRequeridoMixin(LoginRequiredMixin, UserPassesTestMixin):
    """
    Exige sesión iniciada y uno de los roles de `roles_permitidos`.

    Si el usuario no ha iniciado sesión → redirige al login.
    Si inició sesión pero le falta el rol → 403 (PermissionDenied).
    """

    roles_permitidos: tuple = ()
    permission_denied_message = "No tienes permiso para acceder a esta sección."

    def test_func(self):
        return _tiene_rol(self.request.user, self.roles_permitidos)


def rol_requerido(*roles):
    """Decorador equivalente para vistas de función."""

    def decorador(vista):
        @wraps(vista)
        @login_required
        def _envuelta(request, *args, **kwargs):
            if not _tiene_rol(request.user, roles):
                raise PermissionDenied("No tienes permiso para esta acción.")
            return vista(request, *args, **kwargs)

        return _envuelta

    return decorador
