"""
Hora de entrega que pide el cliente («antes de las 12», «a las 12:30», «lo
más rápido posible», «después de la 1»).

No tiene columna propia: va como PRIMERA línea de `pedido.observaciones`
(«⏰ Entrega: Antes de las 12:00 p. m.»), así no se toca la tabla de negocio.
Cocina y el detalle la separan con `separar_entrega` y la muestran resaltada.
Funciones puras: se prueban sin base de datos.
"""
import re
from datetime import datetime, time, timedelta

PREFIJO = "⏰ Entrega: "
# Hora objetivo de cocina cuando el cliente no dijo una hora exacta.
MINUTOS_NORMAL = 25   # tiempo habitual de preparación + envío
MINUTOS_PRONTO = 15   # «lo más rápido posible»: un poco antes que el resto

PRONTO = "pronto"
ANTES = "antes"
A_LAS = "a_las"
DESPUES = "despues"
AVISA = "avisa"  # «yo aviso cuando lo manden»: no sale hasta que el cliente diga
TIPOS = (PRONTO, ANTES, A_LAS, DESPUES, AVISA)
TEXTO_AVISA = "Cuando el cliente avise"

_RE_HORA = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _hora_legible(hhmm: str):
    """«13:05» → («la», «1:05 p. m.»); None si no es una hora válida."""
    m = _RE_HORA.match((hhmm or "").strip())
    if not m:
        return None
    h, minutos = int(m[1]), int(m[2])
    h12 = h % 12 or 12
    articulo = "la" if h12 == 1 else "las"
    return articulo, f"{h12}:{minutos:02d} {'a. m.' if h < 12 else 'p. m.'}"


def texto_entrega(tipo: str, hora: str = "") -> str:
    """Texto para cocina y para el cliente; "" si falta la hora o no es válida."""
    if tipo == PRONTO:
        return "Lo más pronto posible"
    if tipo == AVISA:
        return TEXTO_AVISA
    legible = _hora_legible(hora)
    if tipo not in TIPOS or legible is None:
        return ""
    articulo, h = legible
    if tipo == ANTES:
        return f"Antes de {articulo} {h}"
    if tipo == A_LAS:
        return f"A {articulo} {h}"
    return f"Después de {articulo} {h}"


def separar_entrega(observaciones: str):
    """(entrega, resto de la nota). Sin línea de entrega: ("", nota)."""
    lineas = (observaciones or "").splitlines()
    for i, linea in enumerate(lineas):
        if linea.startswith(PREFIJO):
            resto = lineas[:i] + lineas[i + 1:]
            return linea[len(PREFIJO):].strip(), "\n".join(resto).strip()
    return "", (observaciones or "").strip()


_RE_LEGIBLE = re.compile(r"(\d{1,2}):(\d{2}) ([ap])\. m\.")
_INICIOS = ((ANTES, "Antes de "), (A_LAS, "A la"), (DESPUES, "Después de "))


def leer_entrega(observaciones: str):
    """(tipo, hora) a partir de la línea de entrega; ("", None) si no hay.
    Lee el texto que arma `texto_entrega` (así no hace falta otra columna)."""
    texto, _ = separar_entrega(observaciones)
    if not texto:
        return "", None
    if texto == texto_entrega(PRONTO):
        return PRONTO, None
    if texto == TEXTO_AVISA:
        return AVISA, None
    m = _RE_LEGIBLE.search(texto)
    tipo = next((t for t, inicio in _INICIOS if texto.startswith(inicio)), "")
    if not m or not tipo:
        return "", None
    h = int(m[1]) % 12 + (12 if m[3] == "p" else 0)
    return tipo, time(h, int(m[2]))


def espera_aviso(observaciones: str) -> bool:
    """¿El pedido no sale hasta que el cliente avise?"""
    return leer_entrega(observaciones)[0] == AVISA


def hora_objetivo(fecha: datetime, observaciones: str) -> datetime:
    """Para cuándo debe estar listo el pedido: con eso cocina ordena la fila.
    Hora pedida (antes/a las/después) → esa hora del día del pedido; «lo más
    pronto» → llegada + 15 min; sin hora → llegada + 25 min; si espera el aviso
    del cliente → al final de la fila."""
    tipo, hora = leer_entrega(observaciones)
    if tipo == AVISA:
        return datetime.max
    if hora is not None:
        return datetime.combine(fecha.date(), hora)
    return fecha + timedelta(minutes=MINUTOS_PRONTO if tipo == PRONTO else MINUTOS_NORMAL)


def con_entrega(observaciones: str, entrega: str) -> str:
    """La nota con la línea de entrega al inicio (reemplaza la anterior).
    Con `entrega` vacía, la nota queda sin línea de entrega."""
    _, resto = separar_entrega(observaciones)
    if not entrega:
        return resto
    return f"{PREFIJO}{entrega}" + (f"\n{resto}" if resto else "")


# Destino de UN pedido («mándalo al 1502»): otro apartamento distinto al del
# cliente. Tampoco tiene columna: es una línea de la nota. El cliente no cambia
# y el pedido siguiente vuelve a su apartamento.
PREFIJO_DESTINO = "🏠 Entregar en: "


def separar_destino(observaciones: str):
    """(destino, resto de la nota). Sin línea de destino: ("", nota)."""
    lineas = (observaciones or "").splitlines()
    for i, linea in enumerate(lineas):
        if linea.startswith(PREFIJO_DESTINO):
            resto = lineas[:i] + lineas[i + 1:]
            return linea[len(PREFIJO_DESTINO):].strip(), "\n".join(resto).strip()
    return "", (observaciones or "").strip()


def con_destino(observaciones: str, destino: str) -> str:
    """La nota con la línea de destino al inicio (reemplaza la anterior). Con
    `destino` vacío, la nota queda sin esa línea: va a su propio apartamento."""
    _, resto = separar_destino(observaciones)
    if not destino:
        return resto
    return f"{PREFIJO_DESTINO}{destino}" + (f"\n{resto}" if resto else "")
