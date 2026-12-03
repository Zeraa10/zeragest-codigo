from django.urls import path

from . import views

app_name = "clientes"

urlpatterns = [
    path("", views.ClienteListView.as_view(), name="cliente_list"),
    path("exportar/", views.ClienteExportarView.as_view(), name="cliente_exportar"),
    path("nuevo/", views.ClienteCreateView.as_view(), name="cliente_crear"),
    path("rapido/", views.cliente_rapido, name="cliente_rapido"),
    path("<int:pk>/", views.ClienteDetailView.as_view(), name="cliente_detail"),
    path("<int:pk>/editar/", views.ClienteUpdateView.as_view(), name="cliente_editar"),
    path("<int:pk>/cuenta/", views.cliente_cuenta, name="cliente_cuenta"),
    path("<int:pk>/desactivar/", views.cliente_desactivar, name="cliente_desactivar"),
    path("<int:pk>/reactivar/", views.cliente_reactivar, name="cliente_reactivar"),
]
