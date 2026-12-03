"""Objetos de transferencia (sin lógica de negocio).

Sirven para pasar datos ya parseados del payload de WAHA entre el servicio de
parseo y el de persistencia, sin arrastrar el diccionario crudo.
"""
from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class MensajeEntrante:
    """Un mensaje entrante ya extraído del payload del webhook."""

    id_mensaje: str
    numero: str
    tipo: str
    texto: str = ""
    timestamp_meta: datetime | None = None
    nombre_perfil: str = ""
    payload: dict = field(default_factory=dict)

    @property
    def es_texto(self) -> bool:
        return self.tipo == "text"
