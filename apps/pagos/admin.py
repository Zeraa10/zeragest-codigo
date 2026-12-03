from django.contrib import admin

from .models import CierreCaja, MetodoPago, MovimientoCuenta, Pago


@admin.register(MetodoPago)
class MetodoPagoAdmin(admin.ModelAdmin):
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

    list_editable = (
        "estado",
    )

    ordering = (
        "nombre",
    )


@admin.register(Pago)
class PagoAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "cliente",
        "pedido",
        "metodo_pago",
        "valor",
        "tipo",
        "fecha",
    )

    list_filter = (
        "tipo",
        "metodo_pago",
        "fecha",
    )

    search_fields = (
        "cliente__nombre_o_referencia",
        "pedido__id",
        "observaciones",
    )

    list_select_related = (
        "cliente",
        "pedido",
        "metodo_pago",
    )

    readonly_fields = (
        "fecha",
    )

    ordering = (
        "-fecha",
    )


@admin.register(MovimientoCuenta)
class MovimientoCuentaAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "cliente",
        "tipo_movimiento",
        "valor",
        "saldo_resultante",
        "pedido",
        "pago",
        "fecha",
    )

    list_filter = (
        "tipo_movimiento",
        "fecha",
    )

    search_fields = (
        "cliente__nombre_o_referencia",
        "pedido__id",
        "observaciones",
    )

    list_select_related = (
        "cliente",
        "pedido",
        "pago",
    )

    readonly_fields = (
        "fecha",
        "saldo_resultante",
    )

    ordering = (
        "-fecha",
    )


@admin.register(CierreCaja)
class CierreCajaAdmin(admin.ModelAdmin):
    list_display = ("fecha", "negocio", "esperado", "contado", "diferencia", "deja_base", "usuario", "actualizado_en")
    date_hierarchy = "fecha"
    readonly_fields = (
        "efectivo", "vueltas", "esperado", "diferencia", "total_ingresos", "detalle",
        "metodo", "vendido", "a_cuenta", "sin_pagar", "otros_cobros", "gastos_base",
        "vueltas_pendientes", "forzado", "diferencia_original",
        "usuario", "creado_en", "actualizado_en",
    )
