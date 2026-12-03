from django.contrib import admin

from .models import Cliente


@admin.register(Cliente)
class ClienteAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "nombre_o_referencia",
        "telefono",
        "cuenta_acumulada_activa",
        "saldo_pendiente",
        "estado",
        "fecha_registro",
    )

    list_filter = (
        "estado",
        "cuenta_acumulada_activa",
    )

    search_fields = (
        "nombre_o_referencia",
        "telefono",
    )

    list_editable = (
        "cuenta_acumulada_activa",
        "estado",
    )

    readonly_fields = (
        "fecha_registro",
    )

    ordering = (
        "nombre_o_referencia",
    )