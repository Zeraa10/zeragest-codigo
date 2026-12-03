"""Utilidades de vistas reutilizables por todas las apps."""


class FiltroEstadoMixin:
    """
    Listados que por defecto muestran solo registros activos.

    La subclase define `valor_activo` (el valor del campo estado para
    "activo"). Con `?mostrar=todos` se listan también los inactivos.
    """

    campo_estado = "estado"
    valor_activo = ""

    def get_queryset(self):
        qs = super().get_queryset()
        self.mostrar = self.request.GET.get("mostrar", "activos")
        if self.mostrar != "todos":
            qs = qs.filter(**{self.campo_estado: self.valor_activo})
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["mostrar"] = self.mostrar
        return ctx
