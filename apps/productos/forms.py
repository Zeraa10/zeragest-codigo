"""
Formularios del módulo Productos.

Son `ModelForm` **solo** para declarar campos, widgets y validación de entrada.
La lógica de negocio (unicidad, reglas de categoría, etc.) vive en
`apps.productos.services`; la vista llama al servicio en `form_valid`.
"""
from django import forms
from django.utils.translation import gettext_lazy as _

from apps.preferencias.widgets import DineroInput

from .models import Categoria, Producto


class CategoriaForm(forms.ModelForm):
    class Meta:
        model = Categoria
        fields = ["nombre", "descripcion"]
        labels = {"nombre": _("Nombre"), "descripcion": _("Descripción")}
        widgets = {
            "nombre": forms.TextInput(attrs={"placeholder": _("Ej. Bebidas frías")}),
            "descripcion": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["descripcion"].required = False


class ProductoForm(forms.ModelForm):
    class Meta:
        model = Producto
        fields = ["categoria", "nombre", "precio", "disponible", "descripcion"]
        labels = {
            "categoria": _("Categoría"),
            "nombre": _("Nombre"),
            "precio": _("Precio"),
            "disponible": _("Disponible para la venta"),
            "descripcion": _("Descripción"),
        }
        help_texts = {"precio": _("En pesos colombianos, sin puntos ni signos.")}
        widgets = {
            "nombre": forms.TextInput(attrs={"placeholder": _("Ej. Limonada de coco")}),
            "precio": DineroInput(attrs={"min": "0"}),
            "descripcion": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Al crear un producto solo se puede elegir una categoría activa.
        # Al editar, se conserva la categoría actual aunque esté inactiva.
        activas = Categoria.objects.filter(estado=Categoria.Estado.ACTIVA)
        if self.instance and self.instance.pk:
            activas = activas | Categoria.objects.filter(pk=self.instance.categoria_id)
        self.fields["categoria"].queryset = activas.distinct()
        self.fields["categoria"].empty_label = _("Selecciona una categoría")
        self.fields["descripcion"].required = False
