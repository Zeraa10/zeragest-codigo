"""
Lógica del módulo Usuarios.

`Usuario` es el modelo de autenticación (`managed=True`); estos servicios NO
modifican el esquema. Nunca se borra un usuario: se usa `is_active`.
"""
from axes.models import AccessAttempt
from axes.utils import reset as axes_reset
from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Usuario


def _admins_activos():
    """Usuarios que hoy pueden administrar la aplicación (rol ADMIN o superusuario)."""
    return Usuario.objects.filter(is_active=True).filter(
        Q(rol=Usuario.Rol.ADMINISTRADOR) | Q(is_superuser=True)
    )


def _es_admin(usuario):
    return usuario.is_superuser or usuario.rol == Usuario.Rol.ADMINISTRADOR


@transaction.atomic
def crear_usuario(
    *, username, password, rol, first_name="", last_name="", email="", telefono=""
):
    username = username.strip()
    if not username:
        raise ValidationError("El nombre de usuario es obligatorio.")
    if Usuario.objects.filter(username__iexact=username).exists():
        raise ValidationError(f"Ya existe un usuario «{username}».")
    if rol not in Usuario.Rol.values:
        raise ValidationError("El rol seleccionado no es válido.")

    usuario = Usuario(
        username=username,
        rol=rol,
        first_name=first_name.strip(),
        last_name=last_name.strip(),
        email=email.strip(),
        telefono=telefono.strip(),
        is_staff=False,
        is_superuser=False,
    )
    validate_password(password, usuario)
    usuario.set_password(password)
    usuario.save()
    return usuario


@transaction.atomic
def editar_usuario(
    *, usuario, username, rol, first_name="", last_name="", email="", telefono=""
):
    username = username.strip()
    if not username:
        raise ValidationError("El nombre de usuario es obligatorio.")
    if Usuario.objects.filter(username__iexact=username).exclude(pk=usuario.pk).exists():
        raise ValidationError(f"Ya existe un usuario «{username}».")
    if rol not in Usuario.Rol.values:
        raise ValidationError("El rol seleccionado no es válido.")

    quita_admin = _es_admin(usuario) and rol != Usuario.Rol.ADMINISTRADOR and not usuario.is_superuser
    if quita_admin and _admins_activos().exclude(pk=usuario.pk).count() == 0:
        raise ValidationError(
            "No puedes quitar el rol de administrador: es el único administrador activo."
        )

    usuario.username = username
    usuario.rol = rol
    usuario.first_name = first_name.strip()
    usuario.last_name = last_name.strip()
    usuario.email = email.strip()
    usuario.telefono = telefono.strip()
    usuario.save(
        update_fields=["username", "rol", "first_name", "last_name", "email", "telefono"]
    )
    return usuario


@transaction.atomic
def desactivar_usuario(*, usuario, editor=None):
    if editor is not None and usuario.pk == editor.pk:
        raise ValidationError("No puedes desactivar tu propio usuario.")
    if not usuario.is_active:
        return usuario
    if _es_admin(usuario) and _admins_activos().exclude(pk=usuario.pk).count() == 0:
        raise ValidationError(
            "No puedes desactivar al único administrador activo del sistema."
        )
    usuario.is_active = False
    usuario.save(update_fields=["is_active"])
    return usuario


def reactivar_usuario(*, usuario):
    if not usuario.is_active:
        usuario.is_active = True
        usuario.save(update_fields=["is_active"])
    return usuario


# --------------------------------------------------------------------------- #
#  Bloqueos por contraseñas erradas (django-axes)
# --------------------------------------------------------------------------- #
def usuarios_bloqueados(*, usernames):
    """De la lista `usernames`, devuelve el conjunto de los que hoy están
    bloqueados por django-axes (superaron el límite de contraseñas erradas y
    aún no pasa el tiempo de espera). Una sola consulta para toda la página."""
    usernames = [u for u in usernames if u]
    if not usernames:
        return set()
    filtros = {
        "username__in": usernames,
        "failures_since_start__gte": settings.AXES_FAILURE_LIMIT,
    }
    if settings.AXES_COOLOFF_TIME:
        filtros["attempt_time__gte"] = timezone.now() - settings.AXES_COOLOFF_TIME
    return set(
        AccessAttempt.objects.filter(**filtros).values_list("username", flat=True)
    )


def desbloquear_usuario(*, usuario):
    """Borra los intentos fallidos de `usuario` (desde cualquier IP) para que
    pueda volver a iniciar sesión de inmediato. El historial de accesos
    (AccessLog / AccessFailureLog) se conserva para auditoría.
    Devuelve cuántos registros de bloqueo se eliminaron."""
    return axes_reset(username=usuario.username)


@transaction.atomic
def restablecer_password(*, usuario, password):
    validate_password(password, usuario)
    usuario.set_password(password)
    usuario.save(update_fields=["password"])
    return usuario
