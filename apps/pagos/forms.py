"""
Formularios del módulo Pagos.

Solo validan entrada; el registro lo hacen `registrar_pago_pedido` /
`registrar_abono_cuenta`, que mantienen la consistencia de saldos.
"""
from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError
from django.utils.translation import gettext_lazy as _

from apps.clientes.models import Cliente
from apps.pedidos.models import Pedido

from .caja import observaciones_con_recibido
from .models import MetodoPago, Pago, SaldoAFavor


def campo_recibido():
    """«Recibió (billete)»: opcional, solo para pagos en efectivo; con él se
    anotan las vueltas en las observaciones del pago."""
    return forms.DecimalField(
        required=False,
        min_value=Decimal("0"),
        max_digits=12,
        decimal_places=2,
        label=_("Recibió (billete)"),
        help_text=_("Solo en efectivo: con cuánto pagó el cliente, para calcular las vueltas."),
        widget=forms.NumberInput(attrs={"step": "any", "inputmode": "decimal", "placeholder": "0"}),
    )


def aplicar_recibido(form, cleaned):
    """Valida el billete y deja la nota de vueltas en `observaciones`."""
    valor = cleaned.get("valor")
    if valor is None:
        return
    try:
        cleaned["observaciones"] = observaciones_con_recibido(
            cleaned.get("observaciones"),
            metodo_pago=cleaned.get("metodo_pago"),
            recibido=cleaned.get("recibido"),
            valor=valor,
        )
    except ValidationError as exc:
        form.add_error("recibido", exc)


class SaldoAFavorForm(forms.Form):
    """Lo que le quedamos debiendo a un cliente por un pedido."""

    tipo = forms.ChoiceField(label=_("¿Qué le debemos?"), choices=SaldoAFavor.Tipo.choices)
    valor = forms.DecimalField(
        label=_("Valor"),
        min_value=Decimal("1"),
        max_digits=12,
        decimal_places=2,
        widget=forms.NumberInput(attrs={"step": "any", "inputmode": "decimal", "placeholder": "0"}),
    )
    metodo_pago = forms.ModelChoiceField(
        label=_("¿Por dónde entró la plata?"),
        queryset=MetodoPago.objects.filter(estado=MetodoPago.Estado.ACTIVO),
    )
    nota = forms.CharField(label=_("Nota"), required=False, max_length=200)


class RegistrarPagoForm(forms.Form):
    tipo = forms.ChoiceField(
        choices=Pago.Tipo.choices,
        initial=Pago.Tipo.PAGO_PEDIDO,
        widget=forms.RadioSelect,
        label=_("Tipo de pago"),
    )
    cliente = forms.ModelChoiceField(
        queryset=Cliente.objects.filter(estado=Cliente.Estado.ACTIVO),
        label=_("Cliente"),
        empty_label=_("Selecciona un cliente"),
    )
    pedido = forms.ModelChoiceField(
        queryset=Pedido.objects.exclude(estado=Pedido.Estado.CANCELADO)
        .select_related("cliente")
        .order_by("-fecha"),
        required=False,
        label=_("Pedido asociado"),
        empty_label=_("Sin pedido asociado"),
    )
    metodo_pago = forms.ModelChoiceField(
        queryset=MetodoPago.objects.filter(estado=MetodoPago.Estado.ACTIVO),
        label=_("Método de pago"),
        empty_label=None,
        widget=forms.RadioSelect,
    )
    valor = forms.DecimalField(
        min_value=Decimal("0.01"),
        max_digits=12,
        decimal_places=2,
        label=_("Valor"),
        # step="any": permite teclear cualquier monto. La validación real la
        # hacen min_value / decimal_places y el servicio. Con step="50" el
        # navegador rechazaba todo monto que no fuera 0.01 + 50·n.
        widget=forms.NumberInput(attrs={"step": "any", "inputmode": "decimal", "placeholder": "0"}),
    )
    recibido = campo_recibido()
    observaciones = forms.CharField(required=False, label=_("Observaciones"))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["pedido"].widget.attrs["class"] = "control"
        self.fields["pedido"].label_from_instance = (
            lambda p: f"#{p.id} · {p.cliente.nombre_o_referencia} · ${p.total:,.0f}".replace(",", ".")
        )

    def clean(self):
        cleaned = super().clean()
        tipo = cleaned.get("tipo")
        pedido = cleaned.get("pedido")
        cliente = cleaned.get("cliente")

        if tipo == Pago.Tipo.PAGO_PEDIDO:
            if not pedido:
                self.add_error("pedido", _("Un pago de pedido necesita un pedido asociado."))
            elif cliente and pedido.cliente_id != cliente.id:
                self.add_error("pedido", _("Ese pedido no pertenece al cliente seleccionado."))
        elif tipo == Pago.Tipo.ABONO_CUENTA:
            if pedido:
                self.add_error("pedido", _("Un abono a cuenta no lleva pedido asociado."))
            if cliente and not cliente.cuenta_acumulada_activa:
                self.add_error("cliente", _("Este cliente no tiene la cuenta acumulada activa."))
        aplicar_recibido(self, cleaned)
        return cleaned


class MetodoPagoForm(forms.ModelForm):
    class Meta:
        model = MetodoPago
        fields = ["nombre"]
        labels = {"nombre": _("Nombre del método")}
        widgets = {"nombre": forms.TextInput(attrs={"placeholder": _("Ej. Nequi")})}


class SaldoInicialForm(forms.Form):
    cliente = forms.ModelChoiceField(
        queryset=Cliente.objects.none(),
        label=_("Cliente"),
        empty_label=_("Selecciona un cliente"),
        help_text=_("Solo clientes con cuenta acumulada activa y sin saldo inicial cargado."),
    )
    valor = forms.DecimalField(
        min_value=Decimal("0.01"),
        max_digits=12,
        decimal_places=2,
        label=_("Lo que debe (último TOTAL del Excel)"),
        widget=forms.NumberInput(attrs={"step": "any", "inputmode": "decimal", "placeholder": "0"}),
    )
    fecha_corte = forms.DateField(
        label=_("Fecha de corte"),
        help_text=_("Día en que se tomó el saldo del Excel."),
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )
    observaciones = forms.CharField(required=False, label=_("Observaciones"))

    def __init__(self, *args, clientes=None, **kwargs):
        super().__init__(*args, **kwargs)
        if clientes is not None:
            self.fields["cliente"].queryset = clientes


def _monto(label, requerido=False):
    return forms.DecimalField(
        required=requerido,
        min_value=Decimal("0"),
        max_digits=12,
        decimal_places=2,
        label=label,
        widget=forms.NumberInput(attrs={
            "step": "any", "inputmode": "decimal", "placeholder": "0", "class": "control",
        }),
    )


class CierreCajaForm(forms.Form):
    """Cuadre del efectivo al cerrar el día. Solo valida la entrada; el
    cálculo y el guardado los hace `caja.guardar_cierre` (los gastos en
    efectivo salen de Gastos, no se escriben aquí)."""

    base = _monto(_("Base inicial"))
    contado = _monto(_("Efectivo contado"), requerido=True)
    deja_base = _monto(_("Base que queda para mañana"))
    observaciones = forms.CharField(
        required=False,
        label=_("Nota del cierre"),
        widget=forms.TextInput(attrs={"class": "control", "placeholder": _("Opcional")}),
    )

    def clean(self):
        cleaned = super().clean()
        for campo in ("base", "deja_base"):
            if cleaned.get(campo) is None and campo not in self.errors:
                cleaned[campo] = Decimal("0")
        return cleaned
