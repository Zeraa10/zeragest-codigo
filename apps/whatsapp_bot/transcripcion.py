"""Notas de voz: transcripción con Whisper local (faster-whisper).

Gratis y sin servicios externos: el modelo corre en el mismo servidor y el
audio nunca sale de él (ni se guarda; solo queda el texto en la bandeja).
El texto que sale de aquí entra al mismo flujo de un mensaje escrito.

El modelo se carga una sola vez por proceso (la primera nota de voz) y solo
en el worker: la web nunca importa `faster_whisper`.
"""
from __future__ import annotations

import io
import logging
import re
import threading
from dataclasses import dataclass

from django.conf import settings

logger = logging.getLogger("apps.whatsapp_bot")

# Whisper "alucina" frases de subtítulos de YouTube cuando el audio es ruido.
FRASES_FANTASMA = (
    "amara.org",
    "subtítulos",
    "subtitulos",
    "gracias por ver",
    "suscríbete",
    "suscribete",
)
# Por debajo de esto, Whisper no está seguro de lo que oyó (escala logarítmica).
CONFIANZA_MINIMA = -1.0
# Segmento que Whisper cree que es silencio/ruido, no voz.
PROBABILIDAD_SIN_VOZ = 0.6
MAX_CARACTERES_PISTA = 600


class TranscripcionError(Exception):
    """No se pudo transcribir (modelo no instalado, audio dañado, etc.)."""


@dataclass
class Transcripcion:
    texto: str
    duracion: float
    confiable: bool
    muy_largo: bool = False


def config_audio() -> dict:
    return getattr(settings, "WHATSAPP_AUDIO", {}) or {}


def audio_habilitado() -> bool:
    return bool(config_audio().get("ENABLED"))


_modelo = None
_candado = threading.Lock()


def _cargar_modelo():
    global _modelo
    with _candado:
        if _modelo is None:
            from faster_whisper import WhisperModel

            cfg = config_audio()
            _modelo = WhisperModel(
                cfg.get("MODELO", "base"),
                device="cpu",
                compute_type="int8",
                cpu_threads=cfg.get("HILOS", 2),
            )
    return _modelo


def transcribir(contenido: bytes, *, pista: str = "") -> Transcripcion:
    """Transcribe una nota de voz en español. `pista` son palabras que
    probablemente aparezcan (nombres del menú): ayudan a escribirlas bien."""
    max_segundos = config_audio().get("MAX_SEGUNDOS", 120)
    try:
        modelo = _cargar_modelo()
        # `segmentos` es perezoso: el trabajo pesado ocurre al recorrerlo, así
        # que un audio muy largo se descarta sin gastar CPU transcribiéndolo.
        segmentos, info = modelo.transcribe(
            io.BytesIO(contenido),
            language="es",
            vad_filter=True,
            initial_prompt=pista[:MAX_CARACTERES_PISTA] or None,
        )
        if info.duration > max_segundos:
            return Transcripcion(texto="", duracion=info.duration, confiable=False, muy_largo=True)
        segmentos = list(segmentos)
    except Exception as exc:  # noqa: BLE001 — cualquier falla cae al "escríbelo"
        raise TranscripcionError(str(exc)) from exc

    texto = sin_eco_de_pista(" ".join(s.text.strip() for s in segmentos).strip(), pista[:MAX_CARACTERES_PISTA])
    return Transcripcion(
        texto=texto, duracion=info.duration, confiable=es_confiable(texto, segmentos)
    )


# Lo que sí puede abrir una nota de voz aunque esté en la pista: saludos, respuestas
# a lo que preguntó el bot («Fruta, por favor») y el medio de pago.
_INICIOS_REALES = {
    "hola", "si", "sí", "no", "buenas", "buenos", "veci", "vecina", "listo", "ok", "gracias",
    "menú", "menu", "almuerzo", "desayuno", "domicilio", "pedido", "sopa", "fruta", "huevo",
    "nequi", "daviplata", "efectivo", "transferencia", "apartamento", "torre", "con", "sin",
}


def sin_eco_de_pista(texto: str, pista: str) -> str:
    """Whisper a veces arranca repitiendo una palabra de la pista: «arroz. Hola, para
    el conjunto los pinos…», «arroz, por favor, para la torre 4…» (4 notas de voz del
    28 nov; el bot le sumaba una porción de arroz al pedido). Si la nota empieza con
    UNA palabra de la pista seguida de punto o coma, y luego sigue, esa palabra se
    quita, salvo las que de verdad abren un mensaje («Nequi, ya te pagué»)."""
    m = re.match(r"\s*([^\W\d_]+)\s*[.,;:]+\s+(?=\S)", texto or "")
    if not m or not pista:
        return texto
    palabra = m.group(1).lower()
    de_la_pista = {p.lower() for p in re.findall(r"[^\W\d_]+", pista)}
    if palabra in _INICIOS_REALES or palabra not in de_la_pista:
        return texto
    resto = texto[m.end():]
    return resto[:1].upper() + resto[1:]


def es_confiable(texto: str, segmentos) -> bool:
    """¿Vale la pena tratar el texto como si el cliente lo hubiera escrito?"""
    if len(texto) < 2 or not segmentos:
        return False
    if any(frase in texto.lower() for frase in FRASES_FANTASMA):
        return False
    if all(s.no_speech_prob > PROBABILIDAD_SIN_VOZ for s in segmentos):
        return False
    promedio = sum(s.avg_logprob for s in segmentos) / len(segmentos)
    return promedio >= CONFIANZA_MINIMA
