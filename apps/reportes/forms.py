from django import forms
from django.utils.translation import gettext_lazy as _

MAX_MB = 5


class HistoricoExcelForm(forms.Form):
    archivo = forms.FileField(
        label=_("Excel del histórico (.xlsx)"),
        help_text=_("Usa la plantilla: hoja «Ventas» y hoja «Gastos». Máximo 5 MB."),
        widget=forms.ClearableFileInput(attrs={"accept": ".xlsx"}),
    )

    def clean_archivo(self):
        archivo = self.cleaned_data["archivo"]
        if not archivo.name.lower().endswith(".xlsx"):
            raise forms.ValidationError(_("Sube un archivo .xlsx (Excel). Si es .xls o .csv, ábrelo y guárdalo como .xlsx."))
        if archivo.size > MAX_MB * 1024 * 1024:
            raise forms.ValidationError(_("El archivo pesa más de 5 MB."))
        return archivo
