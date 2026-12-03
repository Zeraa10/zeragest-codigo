from django.urls import path

from . import views

app_name = "preferencias"

urlpatterns = [
    path("", views.PreferenciasView.as_view(), name="preferencias"),
    path("guardar/", views.guardar_preferencias, name="guardar"),
]
