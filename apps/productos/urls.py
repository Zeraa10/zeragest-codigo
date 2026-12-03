from django.urls import path

from . import views

app_name = "productos"

urlpatterns = [
    # Productos
    path("", views.ProductoListView.as_view(), name="producto_list"),
    path("nuevo/", views.ProductoCreateView.as_view(), name="producto_crear"),
    path("cargar/", views.ProductosCargarView.as_view(), name="producto_cargar"),
    path("cargar/plantilla/", views.ProductosPlantillaView.as_view(), name="producto_plantilla"),
    path("<int:pk>/", views.ProductoDetailView.as_view(), name="producto_detail"),
    path("<int:pk>/editar/", views.ProductoUpdateView.as_view(), name="producto_editar"),
    path(
        "<int:pk>/disponibilidad/",
        views.producto_alternar_disponibilidad,
        name="producto_disponibilidad",
    ),
    path("<int:pk>/desactivar/", views.producto_desactivar, name="producto_desactivar"),
    path("<int:pk>/reactivar/", views.producto_reactivar, name="producto_reactivar"),
    # Categorías
    path("categorias/", views.CategoriaListView.as_view(), name="categoria_list"),
    path("categorias/nueva/", views.CategoriaCreateView.as_view(), name="categoria_crear"),
    path(
        "categorias/<int:pk>/editar/",
        views.CategoriaUpdateView.as_view(),
        name="categoria_editar",
    ),
    path(
        "categorias/<int:pk>/desactivar/",
        views.categoria_desactivar,
        name="categoria_desactivar",
    ),
    path(
        "categorias/<int:pk>/reactivar/",
        views.categoria_reactivar,
        name="categoria_reactivar",
    ),
]
