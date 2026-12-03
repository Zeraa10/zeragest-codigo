from django.urls import path

from . import views

app_name = "pedidos"

urlpatterns = [
    path("", views.PedidoListView.as_view(), name="pedido_list"),
    path("nuevo/", views.PedidoCreateView.as_view(), name="pedido_crear"),
    path("cocina/", views.CocinaView.as_view(), name="cocina"),
    path("<int:pk>/", views.PedidoDetailView.as_view(), name="pedido_detail"),
    path("<int:pk>/editar/", views.PedidoEditarView.as_view(), name="pedido_editar"),
    path("<int:pk>/avanzar/", views.pedido_avanzar, name="pedido_avanzar"),
    path("<int:pk>/cancelar/", views.pedido_cancelar, name="pedido_cancelar"),
    path("<int:pk>/pagar/", views.pedido_pagar, name="pedido_pagar"),
    path("<int:pk>/esperar-aviso/", views.pedido_esperar_aviso, name="pedido_esperar_aviso"),
    path("<int:pk>/ya-aviso/", views.pedido_ya_aviso, name="pedido_ya_aviso"),
    path("<int:pk>/pasar-a-cuenta/", views.pedido_convertir_cuenta, name="pedido_convertir_cuenta"),
]
