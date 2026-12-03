from django.contrib import admin

from .models import DetallePedido, Pedido


class DetallePedidoInline(admin.TabularInline):
    model = DetallePedido
    extra = 1
    min_num = 1


@admin.register(Pedido)
class PedidoAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "cliente",
        "usuario",
        "fecha",
        "estado",
        "origen",
        "metodo_pago",
        "total",
    )

    list_filter = (
        "estado",
        "origen",
        "metodo_pago",
        "fecha",
    )

    search_fields = (
        "cliente__nombre_o_referencia",
        "usuario__username",
        "observaciones",
    )

    list_select_related = (
        "cliente",
        "usuario",
        "metodo_pago",
    )

    list_editable = (
        "estado",
    )

    readonly_fields = (
        "fecha",
        "total",
    )

    inlines = (
        DetallePedidoInline,
    )

    ordering = (
        "-fecha",
    )


@admin.register(DetallePedido)
class DetallePedidoAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "pedido",
        "producto",
        "cantidad",
        "precio_unitario",
        "subtotal",
    )

    list_filter = (
        "producto",
    )

    search_fields = (
        "pedido__id",
        "producto__nombre",
        "observaciones",
    )

    list_select_related = (
        "pedido",
        "producto",
    )