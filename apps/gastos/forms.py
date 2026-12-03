"""
Formularios del módulo Gastos.

Solo validan entrada; el registro y la edición los hacen los servicios
`registrar_gasto` / `editar_gasto`, que aplican las reglas de negocio.
"""
from datetime import date
from decimal import Decimal

from django import forms
from django.utils.translation import gettext_lazy as _

from apps.pagos.caja import es_metodo_efectivo
from apps.pagos.models import MetodoPago
from apps.pagos.negocios import OPCIONES as NEGOCIOS, RESTAURANTE
from apps.preferencias.widgets import DineroInput

from .models import CategoriaGasto, Gasto


class _GastoBaseForm(forms.Form):
    categoria_gasto = forms.ModelChoiceField(
        queryset=CategoriaGasto.objects.all(),
        label=_("Categoría"),
        empty_label=_("Selecciona una categoría"),
    )
    concepto = forms.CharField(
        max_length=150,
        label=_("Concepto"),
        help_text=_("En «Servicios» escribe si fue luz, agua o gas; en «Otros», qué fue."),
        widget=forms.TextInput(attrs={"placeholder": _("Descripción del gasto")}),
    )
    valor = forms.DecimalField(
        min_value=Decimal("0.01"),
        max_digits=12,
        decimal_places=2,
        label=_("Valor"),
        # step="any": step="50" + min="0.01" hacía que el navegador rechazara
        # cualquier valor redondo. La validación real va en el servicio.
        widget=DineroInput(),
    )
    fecha = forms.DateField(
        label=_("Fecha"),
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )
    metodo_pago = forms.ModelChoiceField(
        queryset=MetodoPago.objects.filter(estado=MetodoPago.Estado.ACTIVO),
        label=_("Pagado con"),
        empty_label=_("Selecciona el medio de pago"),
        help_text=_("Con qué se pagó. La caja solo cambia si marcas «Salió de la base de la caja»."),
    )
    negocio = forms.ChoiceField(
        choices=NEGOCIOS,
        initial=RESTAURANTE,
        label=_("¿De quién es el gasto?"),
        help_text=_("Los de comidas rápidas salen de ese cierre y de ese reporte, no de los del restaurante."),
    )
    observaciones = forms.CharField(
        required=False,
        label=_("Observaciones"),
        widget=forms.Textarea(attrs={"rows": 2}),
    )
    de_la_base = forms.BooleanField(
        required=False,
        label=_("Salió de la base de la caja"),
        help_text=_("Márcalo solo si sacaste esta plata de la base. Si no, se paga por fuera de la caja."),
    )
    reparte = forms.BooleanField(
        required=False,
        label=_("La compra cubre varios días"),
        help_text=_("Su valor se reparte entre esos días, en vez de contar completo el día de la compra."),
    )
    cubre_desde = forms.DateField(
        required=False,
        label=_("Cubre desde"),
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )
    cubre_hasta = forms.DateField(
        required=False,
        label=_("Cubre hasta"),
        help_text=_("Si otra compra se cruza con estos días, sus valores se suman."),
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )

    def clean_fecha(self):
        fecha = self.cleaned_data["fecha"]
        if fecha > date.today():
            raise forms.ValidationError(_("La fecha del gasto no puede ser futura."))
        return fecha

    def clean(self):
        datos = super().clean()
        metodo = datos.get("metodo_pago")
        if datos.get("de_la_base") and metodo and not es_metodo_efectivo(metodo.nombre):
            self.add_error("de_la_base", _("Lo que sale de la base tiene que estar pagado en efectivo."))
        datos["origen"] = Gasto.Origen.BASE if datos.get("de_la_base") else Gasto.Origen.UTILIDAD

        if not datos.get("reparte"):
            datos["cubre_desde"] = datos["cubre_hasta"] = None
            return datos
        # Puede cubrir días anteriores a la compra (se registra tarde o se pagó después).
        desde, hasta = datos.get("cubre_desde"), datos.get("cubre_hasta")
        if desde is None and "cubre_desde" not in self.errors:
            self.add_error("cubre_desde", _("Indica desde qué día cubre."))
        if hasta is None and "cubre_hasta" not in self.errors:
            self.add_error("cubre_hasta", _("Indica hasta qué día cubre."))
        if desde and hasta and hasta < desde:
            self.add_error("cubre_hasta", _("Tiene que ser igual o posterior al primer día."))
        return datos


class RegistrarGastoForm(_GastoBaseForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["fecha"].initial = date.today()
        # La mayoría de gastos sale de la caja: arranca en Efectivo.
        self.fields["metodo_pago"].initial = next(
            (m.pk for m in self.fields["metodo_pago"].queryset if es_metodo_efectivo(m.nombre)),
            None,
        )


class EditarGastoForm(_GastoBaseForm):
    pass


class CategoriaGastoForm(forms.ModelForm):
    class Meta:
        model = CategoriaGasto
        fields = ["nombre", "descripcion"]
        labels = {"nombre": _("Nombre"), "descripcion": _("Descripción")}
        widgets = {
            "nombre": forms.TextInput(attrs={"placeholder": _("Ej. Insumos")}),
            "descripcion": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["descripcion"].required = False
