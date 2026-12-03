"""Formularios del módulo Usuarios. Solo validan entrada; los servicios aplican
las reglas y guardan (incluida la contraseña con `set_password`)."""
from django import forms
from django.contrib.auth.forms import AuthenticationForm, PasswordChangeForm, SetPasswordForm
from django.utils.translation import gettext_lazy as _

from .models import Usuario


class _SinAyudaEstaticaMixin:
    """Quita el listado fijo de reglas que Django agrega a `new_password1`
    (help_text): ZeraGest ya muestra esas reglas con el checklist en vivo de
    `partials/_password_checklist.html`, así que el texto estático sobra."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["new_password1"].help_text = ""


class CambiarPasswordForm(_SinAyudaEstaticaMixin, PasswordChangeForm):
    """`PasswordChangeForm` de Django sin el texto de ayuda estático."""


class RestablecerPasswordOlvidadaForm(_SinAyudaEstaticaMixin, SetPasswordForm):
    """`SetPasswordForm` de Django (recuperar contraseña) sin el texto estático."""


class LoginForm(AuthenticationForm):
    """Formulario de inicio de sesión con mensajes en español y mejor accesibilidad."""

    error_messages = {
        "invalid_login": _(
            "Usuario o contraseña incorrectos. Revisa los datos e intenta de nuevo."
        ),
        "inactive": _("Esta cuenta está inactiva. Contacta a un administrador."),
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["username"].widget.attrs.update(
            {"autofocus": True, "autocomplete": "username"}
        )
        self.fields["password"].widget.attrs.update(
            {"autocomplete": "current-password"}
        )


class _PerfilBaseForm(forms.Form):
    username = forms.CharField(max_length=150, label=_("Nombre de usuario"))
    first_name = forms.CharField(max_length=150, required=False, label=_("Nombres"))
    last_name = forms.CharField(max_length=150, required=False, label=_("Apellidos"))
    email = forms.EmailField(required=False, label=_("Correo electrónico"))
    telefono = forms.CharField(max_length=20, required=False, label=_("Teléfono"))
    rol = forms.ChoiceField(
        choices=Usuario.Rol.choices,
        label=_("Rol"),
        initial=Usuario.Rol.COCINERO,
        help_text=_("Define a qué secciones puede entrar. «Administrador» tiene acceso total."),
    )


class _ClaveMixin:
    def _validar_claves(self, datos):
        p1, p2 = datos.get("password1"), datos.get("password2")
        if p1 and p2 and p1 != p2:
            self.add_error("password2", _("Las contraseñas no coinciden."))
        return datos


class UsuarioCrearForm(_ClaveMixin, _PerfilBaseForm):
    password1 = forms.CharField(
        label=_("Contraseña"), widget=forms.PasswordInput, strip=False
    )
    password2 = forms.CharField(
        label=_("Repetir contraseña"), widget=forms.PasswordInput, strip=False
    )
    field_order = [
        "username", "first_name", "last_name", "email", "telefono", "rol",
        "password1", "password2",
    ]

    def clean(self):
        return self._validar_claves(super().clean())


class UsuarioEditarForm(_PerfilBaseForm):
    pass


class RestablecerPasswordForm(_ClaveMixin, forms.Form):
    password1 = forms.CharField(
        label=_("Nueva contraseña"), widget=forms.PasswordInput, strip=False
    )
    password2 = forms.CharField(
        label=_("Repetir contraseña"), widget=forms.PasswordInput, strip=False
    )

    def clean(self):
        return self._validar_claves(super().clean())
