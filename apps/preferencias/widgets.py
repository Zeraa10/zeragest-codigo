"""Widgets compartidos de formularios."""
from decimal import Decimal, InvalidOperation

from django import forms


class DineroInput(forms.NumberInput):
    """Campo numérico de dinero: muestra «16000» en vez de «16000.00».

    El navegador en español pinta el valor 16000.00 como «16000,00», que en
    pesos colombianos parece un error. Solo se quitan los decimales cuando son
    cero; un valor como 1500.50 se deja tal cual.
    """

    def __init__(self, attrs=None):
        base = {"step": "any", "inputmode": "decimal", "placeholder": "0"}
        super().__init__({**base, **(attrs or {})})

    def format_value(self, value):
        if value not in (None, ""):
            try:
                numero = Decimal(str(value))
            except (InvalidOperation, ValueError):
                return super().format_value(value)
            if numero == numero.to_integral_value():
                return str(int(numero))
        return super().format_value(value)
