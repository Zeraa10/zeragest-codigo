from django.urls import path

from . import views

app_name = "pagos"

urlpatterns = [
    path("", views.PagoListView.as_view(), name="pago_list"),
    path("exportar/", views.PagoExportarView.as_view(), name="pago_exportar"),
    path("registrar/", views.RegistrarPagoView.as_view(), name="pago_registrar"),
    path("cierre/", views.CierreCajaView.as_view(), name="cierre_caja"),
    path("saldo-inicial/", views.SaldoInicialView.as_view(), name="saldo_inicial"),
    path("saldo-inicial/excel/", views.SaldosExcelView.as_view(), name="saldos_excel"),
    path("le-debemos/", views.SaldoAFavorListView.as_view(), name="saldo_favor_list"),
    path("le-debemos/pedido/<int:pedido_pk>/anotar/", views.saldo_anotar, name="saldo_anotar"),
    path("le-debemos/<int:pk>/entregar/", views.saldo_entregar, name="saldo_entregar"),
    path("le-debemos/<int:pk>/usar/", views.saldo_usar, name="saldo_usar"),
    path("le-debemos/<int:pk>/anular/", views.saldo_anular, name="saldo_anular"),
    path("metodos/", views.MetodoPagoListView.as_view(), name="metodo_list"),
    path("metodos/crear/", views.metodo_crear, name="metodo_crear"),
    path("metodos/<int:pk>/alternar/", views.metodo_alternar, name="metodo_alternar"),
]
