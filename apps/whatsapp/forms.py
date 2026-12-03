"""
Formularios del módulo WhatsApp.

Solo validan entrada; el registro lo hacen los servicios de `apps.pagos` y
`apps.whatsapp_bot`.
"""
from django import forms
from django.utils.translation import gettext_lazy as _

from apps.pagos.models import MetodoPago
from apps.pedidos.models import Pedido
from apps.whatsapp_bot.models import Franja, MenuDia


class _DiasMixin(forms.ModelForm):
    """Renderiza `dias` (dígitos 0-6) como casillas y lo vuelve a guardar como texto."""

    dias = forms.MultipleChoiceField(
        choices=Franja.DIAS,
        widget=forms.CheckboxSelectMultiple,
        label=_("Días en que se trabaja"),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # `dias` se guarda como texto ("012345"); el ModelForm lo mete tal cual en
        # `self.initial` y las casillas no lo entienden. Lo convertimos a lista.
        inst = getattr(self, "instance", None)
        if inst is not None and inst.pk and inst.dias:
            self.initial["dias"] = [c for c in "0123456" if c in inst.dias]
        elif not self.is_bound:
            self.initial["dias"] = list("0123456")
        if "dias_hora_fin_alterna" in self.fields and inst is not None and inst.pk:
            self.initial["dias_hora_fin_alterna"] = [
                c for c in "0123456" if c in (inst.dias_hora_fin_alterna or "")
            ]

    def clean_dias(self):
        return "".join(sorted(self.cleaned_data["dias"]))

    def clean_dias_hora_fin_alterna(self):
        return "".join(sorted(self.cleaned_data.get("dias_hora_fin_alterna") or []))


class FranjaWebForm(_DiasMixin):
    """Crear o editar una franja completa desde la interfaz de ZeraGest."""

    dias_hora_fin_alterna = forms.MultipleChoiceField(
        choices=Franja.DIAS,
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label=_("Días que cierran a esa otra hora"),
    )

    class Meta:
        model = Franja
        fields = [
            "nombre", "tipo", "dias", "hora_inicio", "hora_fin", "hora_fin_alterna",
            "dias_hora_fin_alterna", "cierra_festivos", "hora_domicilios",
            "imagen", "imagen_ruta", "mensaje_imagen", "encabezado", "especiales_nota",
            "nota_pie", "salsas", "complementaria", "activa", "orden",
        ]
        widgets = {
            "hora_inicio": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
            "hora_fin": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
            "hora_fin_alterna": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
            "hora_domicilios": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
            "imagen": forms.ClearableFileInput(attrs={"accept": "image/*"}),
            "encabezado": forms.Textarea(attrs={"rows": 3}),
            "especiales_nota": forms.Textarea(attrs={"rows": 2}),
            "nota_pie": forms.Textarea(attrs={"rows": 4}),
            "mensaje_imagen": forms.TextInput(),
        }
        help_texts = {
            "imagen": _("Sube la foto del menú desde el computador, la tablet o el celular."),
            "imagen_ruta": _("Solo si soporte técnico te lo indica."),
            "complementaria": _("Para lo que se vende todo el día (ej. helados): el bot lo ofrece junto con el menú del momento."),
            "orden": _("Si dos horarios se cruzan, se usa el de número más bajo."),
        }


class FranjaImagenForm(forms.ModelForm):
    """Subir/cambiar la imagen de una franja de tipo «imagen» (desayunos,
    comidas rápidas) desde la tablet o el celular."""

    class Meta:
        model = Franja
        fields = ["imagen", "mensaje_imagen"]
        labels = {
            "imagen": _("Imagen"),
            "mensaje_imagen": _("Texto que acompaña la imagen"),
        }
        widgets = {
            "imagen": forms.ClearableFileInput(attrs={"accept": "image/*"}),
            "mensaje_imagen": forms.TextInput(),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["mensaje_imagen"].required = False


class FranjaTextosForm(forms.ModelForm):
    """Solo los textos fijos del mensaje — para editarlos desde «Menú de hoy»."""

    class Meta:
        model = Franja
        fields = ["encabezado", "especiales_nota", "nota_pie"]
        labels = {
            "encabezado": _("Saludo (arriba del mensaje)"),
            "especiales_nota": _("Nota de los especiales"),
            "nota_pie": _("Nota al pie (datos de pago, etc.)"),
        }
        widgets = {
            "encabezado": forms.Textarea(attrs={"rows": 3}),
            "especiales_nota": forms.Textarea(attrs={"rows": 2}),
            "nota_pie": forms.Textarea(attrs={"rows": 4}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for campo in self.fields.values():
            campo.required = False


class MenuDiaMetaForm(forms.ModelForm):
    """Los campos sueltos del menú del día (hora de domicilios y nota). El
    contenido de cada menú y los especiales se arman aparte (filas dinámicas)."""

    class Meta:
        model = MenuDia
        fields = ["hora_domicilios", "nota_dia"]
        labels = {
            "hora_domicilios": _("Domicilios desde (hoy)"),
            "nota_dia": _("Nota del día"),
        }
        widgets = {
            "nota_dia": forms.Textarea(
                attrs={"rows": 2, "placeholder": _("Opcional, ej: «Hoy sin plátano»")}
            ),
            "hora_domicilios": forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for campo in self.fields.values():
            campo.required = False
        self.fields["hora_domicilios"].help_text = ""
        self.fields["nota_dia"].help_text = ""


class VerificarPagoForm(forms.Form):
    """Con lo que el personal confirma un pago que un cliente reportó por chat."""

    metodo_pago = forms.ModelChoiceField(
        queryset=MetodoPago.objects.filter(estado=MetodoPago.Estado.ACTIVO),
        label=_("Método de pago"),
    )
    valor = forms.DecimalField(
        label=_("Valor"), max_digits=12, decimal_places=2, min_value=0.01,
        widget=forms.NumberInput(attrs={"step": "any", "inputmode": "decimal"}),
    )
    pedido = forms.ModelChoiceField(
        queryset=Pedido.objects.none(),
        required=False,
        label=_("Aplicar a pedido"),
        empty_label=_("Abono a cuenta (sin pedido)"),
    )
    nota = forms.CharField(label=_("Nota"), required=False, widget=forms.TextInput())

    def __init__(self, *args, cliente=None, **kwargs):
        super().__init__(*args, **kwargs)
        if cliente is not None:
            self.fields["pedido"].queryset = (
                Pedido.objects.filter(cliente=cliente)
                .exclude(estado=Pedido.Estado.CANCELADO)
                .order_by("-fecha")
            )
            self.fields["pedido"].label_from_instance = (
                lambda p: f"#{p.id} · {p.fecha:%d/%m/%Y} · ${p.total}"
            )


