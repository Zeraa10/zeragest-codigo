"""
Formularios del módulo Clientes.

ModelForm solo para declarar campos y widgets; la lógica vive en
`apps.clientes.services` y la vista la invoca en `form_valid`.
"""
from django import forms
from django.utils.translation import gettext_lazy as _

from .models import Cliente

AYUDA_ACUERDO = _("Paga $2.000 menos en Menú 1, Menú 2… y en las bandejas. Lo demás sigue a su precio.")
AYUDA_PRECIO_ACORDADO = _("Opcional, para dejarle los menús más baratos que con el descuento. Este valor queda fijo aunque suba el menú. Déjalo vacío para usar el descuento.")


class ClienteCrearForm(forms.ModelForm):
    class Meta:
        model = Cliente
        fields = ["nombre_o_referencia", "telefono", "cuenta_acumulada_activa", "tiene_acuerdo", "precio_menu_acordado", "observaciones"]
        labels = {
            "nombre_o_referencia": _("Nombre o referencia"),
            "telefono": _("Teléfono"),
            "cuenta_acumulada_activa": _("Habilitar cuenta acumulada"),
            "tiene_acuerdo": _("Cliente con acuerdo"),
            "precio_menu_acordado": _("Precio acordado de menú"),
            "observaciones": _("Observaciones"),
        }
        help_texts = {
            "cuenta_acumulada_activa": _("Permite dejar pedidos con saldo pendiente para pagar después."),
            "tiene_acuerdo": AYUDA_ACUERDO,
            "precio_menu_acordado": AYUDA_PRECIO_ACORDADO,
        }
        widgets = {
            "nombre_o_referencia": forms.TextInput(attrs={"placeholder": _("Ej. María Rodríguez / Mesa 4")}),
            "telefono": forms.TextInput(attrs={"placeholder": _("Ej. 3112345678")}),
            "precio_menu_acordado": forms.NumberInput(attrs={"placeholder": _("Ej. 11000"), "min": "1"}),
            "observaciones": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["telefono"].required = False
        self.fields["observaciones"].required = False


class ClienteEditarForm(forms.ModelForm):
    """Sin `cuenta_acumulada_activa`: se gestiona con su acción dedicada."""

    class Meta:
        model = Cliente
        fields = ["nombre_o_referencia", "telefono", "tiene_acuerdo", "precio_menu_acordado", "observaciones"]
        labels = {
            "nombre_o_referencia": _("Nombre o referencia"),
            "telefono": _("Teléfono"),
            "tiene_acuerdo": _("Cliente con acuerdo"),
            "precio_menu_acordado": _("Precio acordado de menú"),
            "observaciones": _("Observaciones"),
        }
        help_texts = {
            "tiene_acuerdo": AYUDA_ACUERDO,
            "precio_menu_acordado": AYUDA_PRECIO_ACORDADO,
        }
        widgets = {
            "nombre_o_referencia": forms.TextInput(attrs={"placeholder": _("Ej. María Rodríguez / Mesa 4")}),
            "telefono": forms.TextInput(attrs={"placeholder": _("Ej. 3112345678")}),
            "precio_menu_acordado": forms.NumberInput(attrs={"placeholder": _("Ej. 11000"), "min": "1"}),
            "observaciones": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["telefono"].required = False
        self.fields["observaciones"].required = False
