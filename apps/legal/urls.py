from django.urls import path

from .views import PaginaLegalView

app_name = "legal"

urlpatterns = [
    path(
        "privacidad/",
        PaginaLegalView.as_view(template_name="legal/privacidad.html"),
        name="privacidad",
    ),
    path(
        "terminos/",
        PaginaLegalView.as_view(template_name="legal/terminos.html"),
        name="terminos",
    ),
    path(
        "cookies/",
        PaginaLegalView.as_view(template_name="legal/cookies.html"),
        name="cookies",
    ),
]
