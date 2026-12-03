from django.urls import path

from .views import (
    ComidasRapidasView,
    HistoricoAnularView,
    HistoricoPlantillaView,
    HistoricoView,
    ReporteExportarView,
    ReporteGeneralView,
)

app_name = "reportes"

urlpatterns = [
    path("", ReporteGeneralView.as_view(), name="reporte_general"),
    path("exportar/", ReporteExportarView.as_view(), name="reporte_exportar"),
    path("comidas-rapidas/", ComidasRapidasView.as_view(), name="comidas_rapidas"),
    path("historico/", HistoricoView.as_view(), name="historico"),
    path("historico/plantilla/", HistoricoPlantillaView.as_view(), name="historico_plantilla"),
    path("historico/<int:pk>/anular/", HistoricoAnularView.as_view(), name="historico_anular"),
]
