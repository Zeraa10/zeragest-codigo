from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse_lazy
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from django.views.generic import FormView, ListView, TemplateView

from apps.reportes.services import resumen_panel

from .forms import RestablecerPasswordForm, UsuarioCrearForm, UsuarioEditarForm
from .models import Usuario
from .permisos import RolRequeridoMixin, rol_requerido
from .services import (
    crear_usuario,
    desactivar_usuario,
    desbloquear_usuario,
    editar_usuario,
    reactivar_usuario,
    restablecer_password,
    usuarios_bloqueados,
)


class DashboardView(LoginRequiredMixin, TemplateView):
    """Pantalla de inicio tras iniciar sesión: resumen y accesos rápidos."""

    template_name = "dashboard.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Panel"
        ctx.update(resumen_panel())
        usuario = self.request.user
        if usuario.is_superuser or usuario.rol == Usuario.Rol.ADMINISTRADOR:
            from apps.notificaciones.monitoreo import chequeos_salud, hay_problemas

            ctx["salud_con_problemas"] = hay_problemas(chequeos_salud())
        return ctx


class ConfiguracionView(LoginRequiredMixin, TemplateView):
    """Centro de configuración: agrupa los apartados secundarios.

    No aplica permisos aquí; cada destino comprueba su propio rol y la
    plantilla solo muestra las tarjetas a las que el usuario puede entrar.
    """

    template_name = "configuracion.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Configuración"
        return ctx


# --------------------------------------------------------------------------- #
#  Módulo Usuarios (solo ADMINISTRADOR)                                        #
# --------------------------------------------------------------------------- #
def _redirigir_seguro(request, por_defecto):
    destino = request.POST.get("next")
    if destino and url_has_allowed_host_and_scheme(
        destino, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return redirect(destino)
    return redirect(por_defecto)


class UsuarioListView(RolRequeridoMixin, ListView):
    roles_permitidos = ()
    model = Usuario
    template_name = "usuarios/usuario_list.html"
    context_object_name = "usuarios"
    paginate_by = 20

    def get_queryset(self):
        qs = Usuario.objects.all().order_by("-is_active", "username")
        self.q = self.request.GET.get("q", "").strip()
        self.rol_sel = self.request.GET.get("rol", "")
        self.mostrar = self.request.GET.get("mostrar", "activos")
        if self.q:
            qs = qs.filter(
                Q(username__icontains=self.q)
                | Q(first_name__icontains=self.q)
                | Q(last_name__icontains=self.q)
                | Q(email__icontains=self.q)
            )
        if self.rol_sel in Usuario.Rol.values:
            qs = qs.filter(rol=self.rol_sel)
        if self.mostrar != "todos":
            qs = qs.filter(is_active=True)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Usuarios"
        ctx["q"] = self.q
        ctx["roles"] = Usuario.Rol.choices
        ctx["rol_sel"] = self.rol_sel
        ctx["mostrar"] = self.mostrar
        # Quiénes de esta página están bloqueados por contraseñas erradas.
        ctx["bloqueados"] = usuarios_bloqueados(
            usernames=[u.username for u in ctx["usuarios"]]
        )
        return ctx


class UsuarioCreateView(RolRequeridoMixin, FormView):
    roles_permitidos = ()
    template_name = "usuarios/usuario_form.html"
    form_class = UsuarioCrearForm
    success_url = reverse_lazy("usuarios:lista")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = "Nuevo usuario"
        ctx["modo"] = "crear"
        return ctx

    def form_valid(self, form):
        d = form.cleaned_data
        try:
            usuario = crear_usuario(
                username=d["username"],
                password=d["password1"],
                rol=d["rol"],
                first_name=d["first_name"],
                last_name=d["last_name"],
                email=d["email"],
                telefono=d["telefono"],
            )
        except ValidationError as exc:
            form.add_error(None, exc)
            return self.form_invalid(form)
        messages.success(self.request, f"Usuario «{usuario.username}» creado.")
        return redirect("usuarios:lista")


class _UsuarioObjMixin(RolRequeridoMixin):
    roles_permitidos = ()

    def dispatch(self, request, *args, **kwargs):
        self.usuario = get_object_or_404(Usuario, pk=kwargs["pk"])
        return super().dispatch(request, *args, **kwargs)


class UsuarioUpdateView(_UsuarioObjMixin, FormView):
    template_name = "usuarios/usuario_form.html"
    form_class = UsuarioEditarForm

    def get_initial(self):
        u = self.usuario
        return {
            "username": u.username,
            "first_name": u.first_name,
            "last_name": u.last_name,
            "email": u.email,
            "telefono": u.telefono,
            "rol": u.rol,
        }

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = f"Editar: {self.usuario.username}"
        ctx["modo"] = "editar"
        ctx["usuario_obj"] = self.usuario
        return ctx

    def form_valid(self, form):
        d = form.cleaned_data
        try:
            editar_usuario(
                usuario=self.usuario,
                username=d["username"],
                rol=d["rol"],
                first_name=d["first_name"],
                last_name=d["last_name"],
                email=d["email"],
                telefono=d["telefono"],
            )
        except ValidationError as exc:
            form.add_error(None, exc)
            return self.form_invalid(form)
        messages.success(self.request, f"Usuario «{self.usuario.username}» actualizado.")
        return redirect("usuarios:lista")


class UsuarioPasswordView(_UsuarioObjMixin, FormView):
    template_name = "usuarios/usuario_password.html"
    form_class = RestablecerPasswordForm

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["titulo_seccion"] = f"Contraseña: {self.usuario.username}"
        ctx["usuario_obj"] = self.usuario
        return ctx

    def form_valid(self, form):
        try:
            restablecer_password(
                usuario=self.usuario, password=form.cleaned_data["password1"]
            )
        except ValidationError as exc:
            form.add_error(None, exc)
            return self.form_invalid(form)
        messages.success(
            self.request, f"Contraseña de «{self.usuario.username}» actualizada."
        )
        return redirect("usuarios:lista")


@require_POST
@rol_requerido()
def usuario_desactivar(request, pk):
    usuario = get_object_or_404(Usuario, pk=pk)
    try:
        desactivar_usuario(usuario=usuario, editor=request.user)
    except ValidationError as exc:
        messages.error(request, "; ".join(exc.messages))
    else:
        messages.success(request, f"Usuario «{usuario.username}» desactivado.")
    return _redirigir_seguro(request, "usuarios:lista")


@require_POST
@rol_requerido()
def usuario_reactivar(request, pk):
    usuario = get_object_or_404(Usuario, pk=pk)
    reactivar_usuario(usuario=usuario)
    messages.success(request, f"Usuario «{usuario.username}» reactivado.")
    return _redirigir_seguro(request, "usuarios:lista")


@require_POST
@rol_requerido()
def usuario_desbloquear(request, pk):
    """Quita el bloqueo por contraseñas erradas (django-axes) sin esperar."""
    usuario = get_object_or_404(Usuario, pk=pk)
    desbloquear_usuario(usuario=usuario)
    messages.success(
        request, f"Usuario «{usuario.username}» desbloqueado. Ya puede iniciar sesión."
    )
    return _redirigir_seguro(request, "usuarios:lista")
