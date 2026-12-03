from django.urls import path

from . import views

app_name = "notificaciones"

urlpatterns = [
    path("", views.NotificacionListView.as_view(), name="lista"),
    path("<int:pk>/abrir/", views.notificacion_abrir, name="abrir"),
    path("<int:pk>/leida/", views.notificacion_marcar_leida, name="marcar_leida"),
    path("marcar-todas/", views.notificacion_marcar_todas, name="marcar_todas"),
    path("nuevas/", views.notificacion_nuevas, name="nuevas"),
    path("push/suscribir/", views.push_suscribir, name="push_suscribir"),
    path("push/desuscribir/", views.push_desuscribir, name="push_desuscribir"),
    path("push/probar/", views.push_probar, name="push_probar"),
    path("salud/", views.SaludView.as_view(), name="salud"),
    path("salud/alertas-revisadas/", views.alertas_revisadas, name="alertas_revisadas"),
]
