"""
Formularios del módulo Pedidos.

Solo declaran y validan entrada. La creación del pedido, el registro de pagos
y los cambios de estado los hace `apps.pedidos.services` / `apps.pagos.services`.
"""
from decimal import Decimal

from django import forms
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from django.forms import formset_factory

from apps.clientes.models import Cliente
from apps.pagos.forms import aplicar_recibido, campo_recibido
from apps.pagos.models import MetodoPago
from apps.productos.models import Producto

from . import entrega
from .models import Pedido


class ClienteChoiceField(forms.ModelChoiceField):
    """Muestra «Nombre · teléfono» para poder buscar al cliente por cualquiera
    de los dos en el buscador de «Nuevo pedido»."""

    def label_from_instance(self, obj):
        if obj.telefono:
            return f"{obj.nombre_o_referencia} · {obj.telefono}"
        return obj.nombre_o_referencia


class PedidoCabeceraForm(forms.Form):
    cliente = ClienteChoiceField(
        queryset=Cliente.objects.filter(estado=Cliente.Estado.ACTIVO),
        label=_("Cliente"),
        empty_label=_("Selecciona un cliente"),
    )
    origen = forms.ChoiceField(
        choices=Pedido.Origen.choices,
        initial=Pedido.Origen.PRESENCIAL,
        widget=forms.RadioSelect,
        label=_("Origen"),
    )
    metodo_pago = forms.ModelChoiceField(
        queryset=MetodoPago.objects.filter(estado=MetodoPago.Estado.ACTIVO),
        required=False,
        label=_("Medio de pago acordado"),
        empty_label=_("Sin definir"),
    )
    # Paga una parte por cada medio. Sin marcar la casilla, los otros dos no cuentan.
    dividir_pago = forms.BooleanField(required=False, label=_("Paga con dos medios"))
    otro_metodo_pago = forms.ModelChoiceField(
        queryset=MetodoPago.objects.filter(estado=MetodoPago.Estado.ACTIVO),
        required=False,
        label=_("Segundo medio de pago"),
        empty_label=_("Selecciona un medio"),
    )
    valor_primer_medio = forms.IntegerField(
        required=False,
        min_value=1,
        max_value=10_000_000,
        label=_("¿Cuánto paga por el primer medio?"),
        help_text=_("El resto del total queda para el segundo medio."),
        widget=forms.NumberInput(attrs={"inputmode": "numeric", "placeholder": "17000"}),
    )
    # Solo con efectivo: la plantilla lo oculta con otro medio y `crear_pedido` lo ignora.
    billete = forms.IntegerField(
        required=False,
        min_value=1,
        max_value=10_000_000,
        label=_("¿Con qué billete paga?"),
        help_text=_("Para llevarle las vueltas. Déjalo vacío si paga exacto."),
        widget=forms.NumberInput(attrs={"inputmode": "numeric", "placeholder": "50000"}),
    )
    observaciones = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 2, "placeholder": _("Opcional")}),
        label=_("Observaciones del pedido"),
    )
    # Cuándo lo quiere el cliente. Va como primera línea de las observaciones
    # (ver apps/pedidos/entrega.py): cocina la ve resaltada.
    entrega_tipo = forms.ChoiceField(
        required=False,
        label=_("Entrega"),
        choices=[
            ("", _("Sin hora acordada")),
            (entrega.PRONTO, _("Lo más pronto posible")),
            (entrega.ANTES, _("Antes de…")),
            (entrega.A_LAS, _("A las…")),
            (entrega.DESPUES, _("Después de…")),
            (entrega.AVISA, _("Cuando el cliente avise")),
        ],
    )
    entrega_hora = forms.TimeField(
        required=False,
        label=_("Hora"),
        widget=forms.TimeInput(attrs={"type": "time"}, format="%H:%M"),
    )

    def clean(self):
        cleaned = super().clean()
        tipo, hora = cleaned.get("entrega_tipo"), cleaned.get("entrega_hora")
        if tipo in (entrega.ANTES, entrega.A_LAS, entrega.DESPUES) and not hora:
            self.add_error("entrega_hora", _("Indica la hora de entrega."))
        if cleaned.get("dividir_pago"):
            metodo, otro = cleaned.get("metodo_pago"), cleaned.get("otro_metodo_pago")
            if not metodo:
                self.add_error("metodo_pago", _("Elige el primer medio de pago."))
            if not otro and "otro_metodo_pago" not in self.errors:
                self.add_error("otro_metodo_pago", _("Elige el segundo medio de pago."))
            elif otro and otro == metodo:
                self.add_error("otro_metodo_pago", _("Elige un medio distinto al primero."))
            if not cleaned.get("valor_primer_medio") and "valor_primer_medio" not in self.errors:
                self.add_error("valor_primer_medio", _("Indica cuánto paga por el primer medio."))
        return cleaned

    def pago_dividido(self):
        """`(segundo medio, valor por el primero)` o None si no marcaron la casilla."""
        if not self.cleaned_data.get("dividir_pago"):
            return None
        return self.cleaned_data["otro_metodo_pago"], self.cleaned_data["valor_primer_medio"]

    def observaciones_con_entrega(self) -> str:
        """Las observaciones con la línea de entrega al inicio (si la hay)."""
        hora = self.cleaned_data.get("entrega_hora")
        texto = entrega.texto_entrega(
            self.cleaned_data.get("entrega_tipo") or "", hora.strftime("%H:%M") if hora else ""
        )
        return entrega.con_entrega(self.cleaned_data.get("observaciones") or "", texto)


class PedidoEdicionForm(PedidoCabeceraForm):
    """Cabecera al editar: el cliente y el origen no cambian."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        del self.fields["cliente"]
        del self.fields["origen"]


class LineaPedidoForm(forms.Form):
    # Al editar: la línea del pedido que se está cambiando (vacío = línea nueva).
    detalle = forms.IntegerField(required=False, widget=forms.HiddenInput)
    producto = forms.ModelChoiceField(
        queryset=Producto.objects.filter(
            estado=Producto.Estado.ACTIVO, disponible=True
        ).select_related("categoria"),
        required=False,
        empty_label=_("— Elige un producto —"),
        label=_("Producto"),
    )
    cantidad = forms.IntegerField(min_value=1, required=False, label=_("Cantidad"))
    observaciones = forms.CharField(
        required=False,
        label=_("Nota"),
        widget=forms.TextInput(attrs={"placeholder": _("Sin cebolla, etc.")}),
    )

    def __init__(self, *args, productos_del_pedido=(), **kwargs):
        super().__init__(*args, **kwargs)
        if productos_del_pedido:
            # Al editar, lo que ya lleva el pedido sigue en la lista aunque hoy
            # esté agotado: esa línea ya se vendió y se puede dejar como está.
            vendibles = Q(estado=Producto.Estado.ACTIVO, disponible=True)
            self.fields["producto"].queryset = Producto.objects.filter(
                vendibles | Q(pk__in=productos_del_pedido)
            ).select_related("categoria")
        self.fields["producto"].label_from_instance = (
            lambda p: f"{p.nombre}  ·  ${p.precio:,.0f}".replace(",", ".")
        )

    def clean(self):
        cleaned = super().clean()
        producto = cleaned.get("producto")
        cantidad = cleaned.get("cantidad")
        if producto and not cantidad:
            self.add_error("cantidad", _("Indica la cantidad."))
        if cantidad and not producto:
            self.add_error("producto", _("Elige un producto."))
        return cleaned


LineaPedidoFormSet = formset_factory(LineaPedidoForm, extra=3, can_delete=False)
LineaEdicionFormSet = formset_factory(LineaPedidoForm, extra=1, can_delete=False)


class PagoPedidoForm(forms.Form):
    metodo_pago = forms.ModelChoiceField(
        queryset=MetodoPago.objects.filter(estado=MetodoPago.Estado.ACTIVO),
        label=_("Método de pago"),
        empty_label=_("Selecciona un método"),
    )
    valor = forms.DecimalField(
        min_value=Decimal("0.01"),
        max_digits=12,
        decimal_places=2,
        label=_("Valor"),
        # step="any": ver nota en apps/pagos/forms.py. step="50" + min="0.01"
        # hacía que el navegador rechazara cualquier monto redondo.
        widget=forms.NumberInput(attrs={"step": "any", "inputmode": "decimal", "placeholder": "0"}),
    )
    recibido = campo_recibido()
    observaciones = forms.CharField(required=False, label=_("Observaciones"))

    def clean(self):
        cleaned = super().clean()
        aplicar_recibido(self, cleaned)
        return cleaned
