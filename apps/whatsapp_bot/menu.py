"""Motor de menú vigente — determinístico, sin IA.

Según la hora y el día resuelve la franja de servicio activa (respetando los
ajustes puntuales de «abrir/cerrar hoy»). Para las franjas de tipo «menu» (el
almuerzo) devuelve además el `MenuDia` de la fecha.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta

from django.conf import settings
from django.utils import timezone

from .models import AjusteFranjaDia, Franja, MenuDia


def franjas_activas() -> list[Franja]:
    return list(Franja.objects.filter(activa=True))


def _en_ventana(momento_hora: time, inicio: time, fin: time) -> bool:
    if inicio <= fin:
        return inicio <= momento_hora <= fin
    # La franja cruza la medianoche (ej. 21:00 → 01:00).
    return momento_hora >= inicio or momento_hora <= fin


def _abierta(franja: Franja, fecha, ajustes: dict) -> bool:
    """`ajustes` = {franja_id: bool}. Un ajuste manda sobre el horario normal
    (`Franja.dias` y «no atiende festivos»)."""
    if franja.pk in ajustes:
        return ajustes[franja.pk]
    return franja.aplica_fecha(fecha)


def franja_para(momento: datetime, franjas: list[Franja], ajustes: dict | None = None) -> Franja | None:
    """Función pura: primera franja principal (por `orden`) que cubre ese
    momento. Las complementarias (helados) nunca son «la» franja vigente: se
    suman aparte con `complementarias_para`."""
    for franja in _abiertas_en(momento, franjas, ajustes):
        if not getattr(franja, "complementaria", False):
            return franja
    return None


def complementarias_para(momento: datetime, franjas: list[Franja],
                         ajustes: dict | None = None) -> list[Franja]:
    """Función pura: las franjas complementarias abiertas en ese momento."""
    return [
        f for f in _abiertas_en(momento, franjas, ajustes)
        if getattr(f, "complementaria", False)
    ]


def _abiertas_en(momento: datetime, franjas: list[Franja], ajustes: dict | None) -> list[Franja]:
    ajustes = ajustes or {}
    fecha = momento.date()  # el festivo cierra como el domingo (`hora_fin_dia`)
    hora = momento.time()
    return [
        franja for franja in sorted(franjas, key=lambda f: (f.orden, f.hora_inicio))
        if _abierta(franja, fecha, ajustes)
        and _en_ventana(hora, franja.hora_inicio, franja.hora_fin_dia(fecha))
    ]


def proxima_apertura(franja: Franja, momento: datetime, ajustes: dict | None = None,
                     *, dias: int = 7) -> datetime | None:
    """Función pura: cuándo atiende la franja a partir de `momento`.

    - Devuelve `momento` si la franja está abierta ahora mismo.
    - Si no, el inicio de su próxima ventana dentro de `dias` días (o None).

    `ajustes` = {fecha: bool} con los «abrir/cerrar» puntuales de ESTA franja;
    mandan sobre `Franja.dias`, igual que en `franja_para`.
    """
    ajustes = ajustes or {}
    for desplazamiento in range(dias + 1):
        fecha = momento.date() + timedelta(days=desplazamiento)
        abierta = ajustes.get(fecha, franja.aplica_fecha(fecha))
        if not abierta:
            continue
        inicio = datetime.combine(fecha, franja.hora_inicio)
        if desplazamiento == 0:
            if _en_ventana(momento.time(), franja.hora_inicio, franja.hora_fin_dia(fecha)):
                return momento
            if momento.time() < franja.hora_inicio:
                return inicio
            continue
        return inicio
    return None


def ajustes_por_fecha(*, franjas, desde, dias: int = 7) -> dict:
    """{franja_id: {fecha: bool}} con los ajustes de los próximos `dias` días."""
    resultado: dict = {}
    filas = AjusteFranjaDia.objects.filter(
        franja__in=franjas, fecha__gte=desde, fecha__lte=desde + timedelta(days=dias)
    ).values_list("franja_id", "fecha", "abierta")
    for franja_id, fecha, abierta in filas:
        resultado.setdefault(franja_id, {})[fecha] = abierta
    return resultado


def _ajustes_de(fecha, franjas) -> dict:
    return dict(
        AjusteFranjaDia.objects.filter(fecha=fecha, franja__in=franjas).values_list(
            "franja_id", "abierta"
        )
    )


def franja_vigente(*, momento: datetime | None = None) -> Franja | None:
    momento = momento or timezone.now()
    franjas = franjas_activas()
    return franja_para(momento, franjas, _ajustes_de(momento.date(), franjas))


def complementarias_vigentes(*, momento: datetime | None = None) -> list[Franja]:
    """Franjas de todo el día (helados) abiertas ahora."""
    momento = momento or timezone.now()
    franjas = franjas_activas()
    return complementarias_para(momento, franjas, _ajustes_de(momento.date(), franjas))


def menu_dia_de(*, fecha, franja: Franja) -> MenuDia | None:
    return MenuDia.objects.filter(fecha=fecha, franja=franja).first()


def contenido_vigente(*, momento: datetime | None = None):
    """Devuelve `(franja, menu_dia)` para el momento dado.

    - `franja` es `None` si no hay servicio en este momento.
    - `menu_dia` es el `MenuDia` de la fecha (o `None`) para franjas de tipo
      «menu»; siempre `None` para franjas de tipo «imagen».
    """
    momento = momento or timezone.now()
    franjas = franjas_activas()
    franja = franja_para(momento, franjas, _ajustes_de(momento.date(), franjas))
    if franja is None:
        return None, None
    if franja.es_menu:
        return franja, menu_dia_de(fecha=momento.date(), franja=franja)
    return franja, None


def url_imagen_franja(franja: Franja) -> str:
    """URL pública de la imagen de una franja, para que WAHA la descargue.

    Necesita `WHATSAPP_WAHA["PUBLIC_BASE_URL"]` (dominio de ZeraGest).
    Prioridad: el archivo subido (`imagen`) y, si no hay, la ruta bajo `static/`
    (`imagen_ruta`). Devuelve "" si no se puede armar todavía.
    """
    base = (settings.WHATSAPP_WAHA or {}).get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    if not base:
        return ""

    subida = getattr(franja, "imagen", None)
    if subida:
        try:
            return f"{base}{subida.url}"
        except ValueError:
            pass

    if franja.imagen_ruta:
        static_url = (settings.STATIC_URL or "/static/").strip("/")
        ruta = franja.imagen_ruta.lstrip("/")
        return f"{base}/{static_url}/{ruta}"

    return ""
