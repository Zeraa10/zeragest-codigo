"""Festivos de Colombia, calculados (sin tablas ni paquetes que actualizar).

Reglas (Ley 51 de 1983, «Ley Emiliani»):
- Fijos, se celebran el día que caen: 1 ene, 1 may, 20 jul, 7 ago, 8 dic,
  25 dic, y el Jueves y Viernes Santo.
- Se pasan al lunes siguiente si no caen en lunes: 6 ene, 19 mar, 29 jun,
  15 ago, 12 oct, 1 nov, 11 nov, y los que dependen de la Pascua: Ascensión
  (+39 días), Corpus Christi (+60) y Sagrado Corazón (+68).

Se usa para las franjas marcadas «no atiende festivos» (ver `Franja`).
"""
from __future__ import annotations

from datetime import date, timedelta
from functools import lru_cache

_FIJOS = ((1, 1), (5, 1), (7, 20), (8, 7), (12, 8), (12, 25))
_AL_LUNES = ((1, 6), (3, 19), (6, 29), (8, 15), (10, 12), (11, 1), (11, 11))
_PASCUA_FIJOS = (-3, -2)          # Jueves y Viernes Santo
_PASCUA_AL_LUNES = (39, 60, 68)   # Ascensión, Corpus Christi, Sagrado Corazón


def domingo_de_pascua(anio: int) -> date:
    """Algoritmo de Meeus/Jones/Butcher (calendario gregoriano)."""
    a, b, c = anio % 19, anio // 100, anio % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7  # noqa: E741 — nombre del algoritmo
    m = (a + 11 * h + 22 * l) // 451
    mes = (h + l - 7 * m + 114) // 31
    dia = (h + l - 7 * m + 114) % 31 + 1
    return date(anio, mes, dia)


def _al_lunes(dia: date) -> date:
    return dia + timedelta(days=(7 - dia.weekday()) % 7)


@lru_cache(maxsize=16)
def festivos_de(anio: int) -> frozenset[date]:
    pascua = domingo_de_pascua(anio)
    dias = {date(anio, m, d) for m, d in _FIJOS}
    dias |= {_al_lunes(date(anio, m, d)) for m, d in _AL_LUNES}
    dias |= {pascua + timedelta(days=n) for n in _PASCUA_FIJOS}
    dias |= {_al_lunes(pascua + timedelta(days=n)) for n in _PASCUA_AL_LUNES}
    return frozenset(dias)


def es_festivo(dia: date) -> bool:
    return dia in festivos_de(dia.year)
