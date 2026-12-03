from django.contrib import admin

from .models import MensajeWhatsApp


@admin.register(MensajeWhatsApp)
class MensajeWhatsAppAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "numero_telefono",
        "cliente",
        "pedido",
        "tipo",
        "estado_atencion",
        "fecha",
    )

    list_filter = (
        "tipo",
        "estado_atencion",
        "fecha",
    )

    search_fields = (
        "numero_telefono",
        "mensaje",
        "cliente__nombre_o_referencia",
    )

    list_select_related = (
        "cliente",
        "pedido",
    )

    list_editable = (
        "estado_atencion",
    )

    readonly_fields = (
        "fecha",
    )

    ordering = (
        "-fecha",
    )