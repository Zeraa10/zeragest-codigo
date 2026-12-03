from django.contrib import admin

from .models import Notificacion, PushSuscripcion


@admin.register(Notificacion)
class NotificacionAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "usuario",
        "pedido",
        "tipo",
        "mensaje",
        "leida",
        "fecha",
    )

    list_filter = (
        "tipo",
        "leida",
        "fecha",
    )

    search_fields = (
        "mensaje",
        "usuario__username",
        "pedido__id",
    )

    list_select_related = (
        "usuario",
        "pedido",
    )

    list_editable = (
        "leida",
    )

    readonly_fields = (
        "fecha",
    )

    ordering = (
        "-fecha",
    )

@admin.register(PushSuscripcion)
class PushSuscripcionAdmin(admin.ModelAdmin):
    list_display = ("usuario", "navegador", "creada_en")
    list_select_related = ("usuario",)
    search_fields = ("usuario__username", "navegador")
    readonly_fields = ("endpoint", "p256dh", "auth", "navegador", "creada_en")
