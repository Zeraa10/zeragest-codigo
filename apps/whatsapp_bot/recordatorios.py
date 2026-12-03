"""
Recordatorio de saldo pendiente por WhatsApp (manual, por lotes).

Una persona de gestión elige a qué clientes con saldo escribirles, revisa el
texto y los pone en la cola de envíos; el worker los manda como cualquier otro
mensaje. Es manual a propósito: escribirle a muchos clientes que no han
escrito primero aumenta el riesgo de que WhatsApp marque el número como spam.

Sin tablas nuevas: cada recordatorio empieza con el encabezado fijo
`ENCABEZADO` y así se sabe cuándo se le recordó por última vez a un número
(se busca en la cola de envíos). Las piezas puras (`armar_texto`,
`puede_recordar`, `tanda_vigente`) se prueban sin base de datos.

Además hay un recordatorio **automático** (apagado por defecto): los días 1 y
15 de cada mes, desde las 9:00, el worker se lo manda a los clientes con
cuenta acumulada y saldo, en lotes pequeños. Se enciende y se le cambia el
texto desde la misma pantalla («AjusteRecordatorio»).
"""
from __future__ import annotations

from datetime import datetime, time, timedelta

from django.core.exceptions import ValidationError
from django.db.models import Max

from apps.clientes.models import Cliente
from apps.whatsapp.models import MensajeWhatsApp

from . import services
from .models import AjusteRecordatorio, Conversacion, Envio
from .respuestas import NUMERO_PAGOS, _pesos, texto_datos_pago

ENCABEZADO = "🧾 *Recordatorio de saldo*"
DIAS_ENTRE_RECORDATORIOS = 3
MAX_POR_LOTE = 40
# Recordatorio automático: días del mes, hora de arranque y cuántos días
# después se pone al día si el worker estuvo apagado ese día.
DIAS_AUTOMATICOS = (1, 15)
HORA_AUTOMATICA = time(9, 0)
DIAS_DE_GRACIA = 2
# Por pasada del watchdog (~1 por minuto): pocos a la vez para no parecer spam.
LOTE_AUTOMATICO = 10
CUERPO_POR_DEFECTO = (
    "Hola {nombre} 👋, te saluda {negocio}.\n"
    "Te recordamos que tienes un saldo pendiente de *{saldo}*.\n"
    "Cuando puedas, nos cuentas por aquí cómo vas a pagar. ¡Gracias!"
)


def armar_texto(cuerpo: str, *, nombre: str, saldo, negocio: str) -> str:
    """Encabezado fijo + el cuerpo con {nombre}, {saldo} y {negocio}
    reemplazados + a dónde pagar (si el cuerpo no trae ya el número). Otras
    llaves se dejan tal cual (no rompe con un «{» suelto)."""
    texto = (cuerpo or "").strip()
    for llave, valor in (("{nombre}", nombre), ("{saldo}", _pesos(saldo)), ("{negocio}", negocio)):
        texto = texto.replace(llave, str(valor))
    if NUMERO_PAGOS not in texto.replace(" ", ""):
        texto += "\n\n" + texto_datos_pago()
    return f"{ENCABEZADO}\n\n{texto}"


def puede_recordar(ultimo: datetime | None, ahora: datetime | None = None) -> bool:
    """No se repite el recordatorio al mismo número antes de N días."""
    if ultimo is None:
        return True
    ahora = ahora or datetime.now()
    return ahora - ultimo >= timedelta(days=DIAS_ENTRE_RECORDATORIOS)


def _numero_de(cliente, conversaciones: dict) -> str:
    """El número con el que el cliente ya escribió por WhatsApp; si no hay,
    su teléfono registrado (solo si parece un celular completo)."""
    if cliente.pk in conversaciones:
        return conversaciones[cliente.pk]
    numero = services.normalizar_numero(cliente.telefono or "")
    return numero if len(numero) >= 12 else ""


def tanda_vigente(ahora: datetime) -> datetime | None:
    """Momento de arranque de la tanda automática que toca atender ahora
    (día 1 o 15 a las 9:00, con unos días de gracia), o None si no toca."""
    for atras in range(DIAS_DE_GRACIA + 1):
        dia = ahora.date() - timedelta(days=atras)
        if dia.day in DIAS_AUTOMATICOS:
            inicio = datetime.combine(dia, HORA_AUTOMATICA)
            return inicio if ahora >= inicio else None
    return None


def proxima_tanda(ahora: datetime) -> datetime:
    """La próxima fecha en que arranca el recordatorio automático."""
    dia = ahora.date()
    while True:
        if dia.day in DIAS_AUTOMATICOS and datetime.combine(dia, HORA_AUTOMATICA) > ahora:
            return datetime.combine(dia, HORA_AUTOMATICA)
        dia += timedelta(days=1)


def cuerpo_automatico(ajuste: AjusteRecordatorio) -> str:
    return (ajuste.cuerpo or "").strip() or CUERPO_POR_DEFECTO


def candidatos(ahora: datetime | None = None):
    """Clientes activos con saldo, del que más debe al que menos, con el
    número al que se les escribiría y la fecha del último recordatorio."""
    clientes = list(
        Cliente.objects.filter(estado=Cliente.Estado.ACTIVO, saldo_pendiente__gt=0)
        .order_by("-saldo_pendiente", "nombre_o_referencia")
    )
    conversaciones = {}
    for c in (
        Conversacion.objects.filter(cliente_id__in=[c.pk for c in clientes])
        .order_by("cliente_id", "-ultimo_mensaje_en")
        .values("cliente_id", "numero")
    ):
        conversaciones.setdefault(c["cliente_id"], c["numero"])
    for c in clientes:
        c.numero_wa_destino = _numero_de(c, conversaciones)
    numeros = {c.numero_wa_destino for c in clientes if c.numero_wa_destino}
    ultimos = dict(
        Envio.objects.filter(numero__in=numeros, texto__startswith=ENCABEZADO)
        .values("numero")
        .annotate(ultimo=Max("creado_en"))
        .values_list("numero", "ultimo")
    )
    for c in clientes:
        c.ultimo_recordatorio = ultimos.get(c.numero_wa_destino)
        c.puede_recordar = bool(c.numero_wa_destino) and puede_recordar(c.ultimo_recordatorio, ahora)
    return clientes


def enviar_recordatorios(*, cliente_ids, cuerpo: str) -> tuple[int, int]:
    """Pone en la cola un recordatorio para cada cliente elegido que cumpla
    las reglas (activo, con saldo, con número y sin recordatorio reciente).
    Devuelve (encolados, omitidos)."""
    if not services.bot_habilitado():
        raise ValidationError("El envío por WhatsApp está apagado; no se puede enviar el recordatorio.")
    cuerpo = (cuerpo or "").strip()
    if not cuerpo:
        raise ValidationError("Escribe el texto del recordatorio.")
    ids = {int(i) for i in cliente_ids if str(i).isdigit()}
    if not ids:
        raise ValidationError("Elige al menos un cliente.")
    if len(ids) > MAX_POR_LOTE:
        raise ValidationError(
            f"Máximo {MAX_POR_LOTE} clientes por envío, para no saturar el número de WhatsApp."
        )
    negocio = services.nombre_negocio()
    encolados = 0
    # Solo se toman de `candidatos()`: un id de un cliente sin saldo, inactivo
    # o inventado en el POST simplemente no está ahí y queda como omitido.
    for c in candidatos():
        if c.pk in ids and c.puede_recordar:
            services.encolar_envio(
                numero=c.numero_wa_destino,
                texto=armar_texto(cuerpo, nombre=c.nombre_o_referencia, saldo=c.saldo_pendiente, negocio=negocio),
                tipo=MensajeWhatsApp.Tipo.SALIENTE,
            )
            encolados += 1
    return encolados, len(ids) - encolados


def enviar_recordatorios_automaticos(ahora: datetime | None = None) -> int:
    """Lo llama el worker en cada pasada del watchdog. Si hoy toca tanda y el
    automático está encendido, encola un lote a los clientes con cuenta
    acumulada que aún no recibieron recordatorio en esta tanda (ni uno manual
    reciente). Devuelve cuántos encoló; las siguientes pasadas siguen con el
    resto hasta terminar."""
    ahora = ahora or datetime.now()
    inicio = tanda_vigente(ahora)
    if inicio is None or not services.bot_habilitado():
        return 0
    ajuste = AjusteRecordatorio.objects.filter(pk=1, activo=True).first()
    if ajuste is None:
        return 0
    pendientes = [
        c for c in candidatos(ahora)
        if c.cuenta_acumulada_activa and c.puede_recordar
        and (c.ultimo_recordatorio is None or c.ultimo_recordatorio < inicio)
    ]
    cuerpo, negocio = cuerpo_automatico(ajuste), services.nombre_negocio()
    for c in pendientes[:LOTE_AUTOMATICO]:
        services.encolar_envio(
            numero=c.numero_wa_destino,
            texto=armar_texto(cuerpo, nombre=c.nombre_o_referencia, saldo=c.saldo_pendiente, negocio=negocio),
            tipo=MensajeWhatsApp.Tipo.SALIENTE,
        )
    return min(len(pendientes), LOTE_AUTOMATICO)


def guardar_ajuste_automatico(*, activo: bool, cuerpo: str) -> AjusteRecordatorio:
    cuerpo = (cuerpo or "").strip()
    if activo and not cuerpo:
        raise ValidationError("Escribe el texto del recordatorio automático.")
    ajuste = AjusteRecordatorio.actual()
    ajuste.activo, ajuste.cuerpo = activo, cuerpo
    ajuste.save()
    return ajuste
