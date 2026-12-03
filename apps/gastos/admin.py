from django.contrib import admin

from .models import CategoriaGasto, Gasto


@admin.register(CategoriaGasto)
class CategoriaGastoAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "nombre",
        "descripcion",
    )

    search_fields = (
        "nombre",
        "descripcion",
    )

    ordering = (
        "nombre",
    )


@admin.register(Gasto)
class GastoAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "concepto",
        "categoria_gasto",
        "valor",
        "usuario",
        "fecha",
    )

    list_filter = (
        "categoria_gasto",
        "fecha",
    )

    search_fields = (
        "concepto",
        "observaciones",
        "usuario__username",
    )

    list_select_related = (
        "categoria_gasto",
        "usuario",
    )

    # El reparto se maneja desde la pantalla de Gastos, que regenera las porciones.
    readonly_fields = (
        "fecha",
        "origen",
        "cubre_desde",
        "cubre_hasta",
    )

    ordering = (
        "-fecha",
    )

    def get_readonly_fields(self, request, obj=None):
        campos = super().get_readonly_fields(request, obj)
        if obj is not None and obj.es_repartido:
            return (*campos, "valor")
        return campos