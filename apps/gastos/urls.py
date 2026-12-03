from django.urls import path

from . import views

app_name = "gastos"

urlpatterns = [
    path("", views.GastoListView.as_view(), name="gasto_list"),
    path("exportar/", views.GastoExportarView.as_view(), name="gasto_exportar"),
    path("registrar/", views.RegistrarGastoView.as_view(), name="gasto_registrar"),
    path("<int:pk>/editar/", views.GastoUpdateView.as_view(), name="gasto_editar"),
    path("categorias/", views.CategoriaGastoListView.as_view(), name="categoria_list"),
    path("categorias/crear/", views.categoria_gasto_crear, name="categoria_crear"),
    path(
        "categorias/<int:pk>/editar/",
        views.CategoriaGastoUpdateView.as_view(),
        name="categoria_editar",
    ),
]
