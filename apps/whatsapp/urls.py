from django.urls import path

from . import views

app_name = "whatsapp"

urlpatterns = [
    path("", views.PanelView.as_view(), name="mensaje_list"),
    path("menu-de-hoy/", views.MenuDelDiaView.as_view(), name="menu_dia"),
    path("se-acabo-hoy/", views.AgotadosView.as_view(), name="agotados"),
    path("imagenes/", views.ImagenesView.as_view(), name="imagenes"),
    path("metricas/", views.MetricasView.as_view(), name="metricas"),
    path("bot/interruptor/", views.bot_interruptor, name="bot_interruptor"),
    path("recordatorios/", views.RecordatoriosView.as_view(), name="recordatorios"),
    path("pagos-reportados/", views.PagosReportadosView.as_view(), name="pagos_reportados"),
    path(
        "pagos-reportados/<int:pk>/verificar/",
        views.pago_reportado_verificar,
        name="pago_reportado_verificar",
    ),
    path(
        "pagos-reportados/<int:pk>/rechazar/",
        views.pago_reportado_rechazar,
        name="pago_reportado_rechazar",
    ),
    path("franjas/", views.FranjaListView.as_view(), name="franja_list"),
    path("franjas/nueva/", views.FranjaCrearView.as_view(), name="franja_crear"),
    path("franjas/<int:pk>/", views.FranjaEditarView.as_view(), name="franja_editar"),
    path("franjas/<int:pk>/servicio-hoy/", views.FranjaServicioHoyView.as_view(), name="franja_servicio_hoy"),
    path("franjas/<int:pk>/menus/", views.FranjaItemsView.as_view(), name="franja_items"),

    # Panel de conversaciones (estilo WhatsApp Web)
    path("enviar/", views.conversacion_enviar, name="conversacion_enviar"),
    path("tomar/", views.conversacion_tomar, name="conversacion_tomar"),
    path("reactivar/", views.conversacion_reactivar, name="conversacion_reactivar"),
    path("cliente/", views.conversacion_cliente, name="conversacion_cliente"),
    path("contacto/", views.conversacion_contacto, name="conversacion_contacto"),
    path("marcar-atendidas/", views.conversacion_marcar_atendidas, name="conversacion_marcar_atendidas"),
    path("c/<str:numero>/", views.conversacion_panel, name="conversacion_panel"),
]
