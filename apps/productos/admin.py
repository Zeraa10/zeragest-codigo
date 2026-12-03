from django.contrib import admin

from .models import Categoria, Producto


@admin.register(Categoria)
class CategoriaAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "nombre",
        "estado",
    )

    list_filter = (
        "estado",
    )

    search_fields = (
        "nombre",
    )

    ordering = (
        "nombre",
    )


@admin.register(Producto)
class ProductoAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "nombre",
        "categoria",
        "precio",
        "disponible",
        "estado",
        "fecha_creacion",
    )

    list_filter = (
        "categoria",
        "disponible",
        "estado",
    )

    search_fields = (
        "nombre",
        "descripcion",
    )

    list_editable = (
        "precio",
        "disponible",
        "estado",
    )

    ordering = (
        "nombre",
    )