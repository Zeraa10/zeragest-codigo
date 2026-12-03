from django import forms
from django.contrib import admin

from .models import (
    AjusteFranjaDia,
    BorradorPedido,
    Conversacion,
    Envio,
    EventoWhatsApp,
    Franja,
    ItemMenu,
    LlamadaIA,
    MenuDia,
    PagoReportado,
)


@admin.register(EventoWhatsApp)
class EventoWhatsAppAdmin(admin.ModelAdmin):
    """Solo lectura: sirve para depurar qué llegó del webhook."""

    list_display = (
        "recibido_en",
        "numero",
        "tipo_mensaje",
        "procesado",
        "tiene_error",
        "wamid",
    )
    list_filter = ("tipo_mensaje", "procesado", "recibido_en")
    search_fields = ("numero", "wamid", "texto")
    date_hierarchy = "recibido_en"
    ordering = ("-recibido_en",)

    readonly_fields = (
        "wamid",
        "numero",
        "tipo_mensaje",
        "texto",
        "payload",
        "timestamp_meta",
        "procesado",
        "error",
        "mensaje_id",
        "recibido_en",
    )

    @admin.display(boolean=True, description="error")
    def tiene_error(self, obj):
        return bool(obj.error)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Conversacion)
class ConversacionAdmin(admin.ModelAdmin):
    """Estado del bot por número. Editable solo el `estado` (para desatascar)."""

    list_display = ("numero", "estado", "cliente_id", "tomada_por_id", "actualizada_en")
    list_filter = ("estado", "actualizada_en")
    search_fields = ("numero",)
    ordering = ("-actualizada_en",)
    readonly_fields = (
        "numero",
        "cliente_id",
        "tomada_por_id",
        "contador_baja_confianza",
        "ventana_iniciada_en",
        "mensajes_en_ventana",
        "aviso_limite_enviado",
        "ultimo_mensaje_en",
        "creada_en",
        "actualizada_en",
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Envio)
class EnvioAdmin(admin.ModelAdmin):
    """Cola de salientes. Solo lectura: el worker es quien la gestiona."""

    list_display = ("creado_en", "numero", "estado", "intentos", "enviado_en")
    list_filter = ("estado", "creado_en")
    search_fields = ("numero", "texto", "wamid")
    date_hierarchy = "creado_en"
    ordering = ("-creado_en",)
    readonly_fields = tuple(
        f.name for f in Envio._meta.fields if f.name != "id"
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class FranjaForm(forms.ModelForm):
    """Formulario del admin para las franjas: los días se eligen como checkboxes
    y se guardan como dígitos en `dias`."""

    dias = forms.MultipleChoiceField(
        choices=Franja.DIAS,
        widget=forms.CheckboxSelectMultiple,
        label="Días en que se trabaja",
    )

    class Meta:
        model = Franja
        exclude = ["dias"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        inst = self.instance
        if inst and inst.pk:
            self.fields["dias"].initial = [c for c in "0123456" if c in (inst.dias or "")]
        else:
            self.fields["dias"].initial = list("0123456")

    def clean_dias(self):
        return "".join(sorted(self.cleaned_data["dias"]))

    def save(self, commit=True):
        obj = super().save(commit=False)
        obj.dias = self.cleaned_data["dias"]
        if commit:
            obj.save()
        return obj


@admin.register(Franja)
class FranjaAdmin(admin.ModelAdmin):
    """Franjas de servicio del día (desayuno, almuerzo, comida rápida)."""

    form = FranjaForm
    list_display = ("nombre", "clave", "tipo", "dias_texto", "hora_inicio", "hora_fin", "activa")
    list_filter = ("activa", "tipo")
    ordering = ("orden", "hora_inicio")

    @admin.display(description="días")
    def dias_texto(self, obj):
        return obj.dias_texto


@admin.register(AjusteFranjaDia)
class AjusteFranjaDiaAdmin(admin.ModelAdmin):
    """Abrir/cerrar una franja un día concreto (fuera de su horario normal)."""

    list_display = ("fecha", "franja", "abierta", "nota")
    list_filter = ("abierta", "franja", "fecha")
    date_hierarchy = "fecha"
    ordering = ("-fecha",)


@admin.register(ItemMenu)
class ItemMenuAdmin(admin.ModelAdmin):
    """Renglones del menú de cada franja (Menú 1, Menú 2, Sopa sola…)."""

    list_display = ("franja", "nombre", "precio", "producto_id", "opcional", "activo", "orden")
    list_filter = ("franja", "activo", "opcional")
    ordering = ("franja", "orden", "id")


@admin.register(MenuDia)
class MenuDiaAdmin(admin.ModelAdmin):
    """Respaldo por si hay que corregir un menú fuera de la pantalla «Menú de hoy»."""

    list_display = ("fecha", "franja", "estado", "actualizado_en")
    list_filter = ("estado", "franja", "fecha")
    date_hierarchy = "fecha"
    ordering = ("-fecha",)
    readonly_fields = ("creado_en", "actualizado_en")


@admin.register(BorradorPedido)
class BorradorPedidoAdmin(admin.ModelAdmin):
    """Respaldo: los borradores se gestionan por chat, esto es solo para depurar."""

    list_display = ("conversacion", "cliente_id", "estado", "pedido_id", "actualizado_en")
    list_filter = ("estado", "creado_en")
    ordering = ("-creado_en",)
    readonly_fields = ("creado_en", "actualizado_en")

    def has_add_permission(self, request):
        return False


@admin.register(PagoReportado)
class PagoReportadoAdmin(admin.ModelAdmin):
    """Respaldo del panel «Pagos reportados» — la verificación real se hace ahí."""

    list_display = ("conversacion", "cliente_id", "valor", "estado", "creado_en")
    list_filter = ("estado", "creado_en")
    ordering = ("-creado_en",)
    readonly_fields = ("creado_en",)

    def has_add_permission(self, request):
        return False


@admin.register(LlamadaIA)
class LlamadaIAAdmin(admin.ModelAdmin):
    """Bitácora de costos/depuración del intérprete de IA. Solo lectura."""

    list_display = ("creado_en", "numero", "intencion", "modelo", "exito", "duracion_ms")
    list_filter = ("exito", "intencion", "modelo", "creado_en")
    search_fields = ("numero", "texto_entrada")
    ordering = ("-creado_en",)
    readonly_fields = tuple(f.name for f in LlamadaIA._meta.fields if f.name != "id")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
