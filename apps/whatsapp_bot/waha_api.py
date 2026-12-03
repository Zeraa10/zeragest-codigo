"""Cliente mínimo de la API HTTP de WAHA para ENVIAR mensajes.

Se usa desde el worker; la única excepción es `resolver_lid` (consulta corta
que el webhook hace solo para remitentes `@lid`). Sin dependencias nuevas:
`urllib` de la biblioteca estándar, igual que el cliente anterior de Graph API
que este módulo reemplaza.
"""
from __future__ import annotations

import json
import logging
import urllib.error
import urllib.parse
import urllib.request

from .services import config_waha

logger = logging.getLogger("apps.whatsapp_bot")

TIMEOUT_SEG = 15
TIMEOUT_LID_SEG = 5


class EnvioRechazado(Exception):
    """WAHA respondió con un error, o falta configuración para enviar."""


def _chat_id(numero: str) -> str:
    # Un `@lid` (ID interno de WhatsApp cuyo teléfono no se pudo resolver) ya
    # es un chatId válido: se usa tal cual.
    if numero.endswith("@lid"):
        return numero
    return f"{numero}@c.us"


def _cabeceras(conf: dict) -> dict:
    return {
        "X-Api-Key": conf.get("API_KEY") or "",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def _post(conf: dict, ruta: str, cuerpo: dict) -> dict:
    base = (conf.get("BASE_URL") or "").rstrip("/")
    peticion = urllib.request.Request(
        f"{base}{ruta}",
        data=json.dumps(cuerpo).encode("utf-8"),
        method="POST",
        headers=_cabeceras(conf),
    )
    try:
        with urllib.request.urlopen(peticion, timeout=TIMEOUT_SEG) as resp:
            crudo = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        raise EnvioRechazado(f"HTTP {exc.code} de WAHA: {_leer_error(exc)}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise EnvioRechazado(f"No se pudo contactar a WAHA: {exc}") from exc
    if not crudo:
        return {}
    try:
        return json.loads(crudo)
    except ValueError as exc:
        raise EnvioRechazado(f"Respuesta ilegible de WAHA: {exc}") from exc


def _id_mensaje(datos: dict) -> str:
    """Id del mensaje enviado. Según el motor, WAHA lo devuelve como texto o
    como objeto (`{"fromMe": ..., "id": ..., "_serialized": "true_..."}`)."""
    valor = datos.get("id") if isinstance(datos, dict) else None
    if isinstance(valor, dict):
        valor = valor.get("_serialized") or valor.get("id")
    return str(valor or "")[:200]


def _validar_config(conf: dict, *, numero: str) -> None:
    if not conf.get("ENABLED"):
        raise EnvioRechazado("El bot de WhatsApp está desactivado (WHATSAPP_WAHA_ENABLED=False).")
    if not conf.get("BASE_URL") or not conf.get("API_KEY"):
        raise EnvioRechazado("Falta WHATSAPP_WAHA_BASE_URL o WHATSAPP_WAHA_API_KEY.")
    if not numero:
        raise EnvioRechazado("Número de destino vacío.")


def enviar_texto(*, numero: str, texto: str) -> str:
    """Envía un mensaje de texto y devuelve el id de mensaje que asigna WAHA.

    Lanza `EnvioRechazado` si el bot está apagado, falta configuración, o la
    API responde con error. El llamador (la cola de envíos) captura la
    excepción y programa el reintento.
    """
    conf = config_waha()
    _validar_config(conf, numero=numero)
    if not (texto or "").strip():
        raise EnvioRechazado("Texto vacío.")

    datos = _post(
        conf,
        "/api/sendText",
        {"session": conf.get("SESSION") or "default", "chatId": _chat_id(numero), "text": texto},
    )
    return _id_mensaje(datos)


def enviar_imagen(*, numero: str, url: str, caption: str = "") -> str:
    """Envía una imagen por su URL pública (WAHA la descarga). Devuelve el id
    de mensaje.

    Lanza `EnvioRechazado` si falta configuración o la API responde con error.
    """
    conf = config_waha()
    _validar_config(conf, numero=numero)
    if not (url or "").strip():
        raise EnvioRechazado("Falta la URL pública de la imagen (WHATSAPP_WAHA_PUBLIC_BASE_URL).")

    cuerpo = {
        "session": conf.get("SESSION") or "default",
        "chatId": _chat_id(numero),
        "file": {"mimetype": "image/jpeg", "url": url, "filename": "imagen.jpg"},
    }
    if caption and caption.strip():
        cuerpo["caption"] = caption.strip()

    datos = _post(conf, "/api/sendImage", cuerpo)
    return _id_mensaje(datos)


def descargar_media(url: str) -> tuple[bytes, str]:
    """Descarga un archivo multimedia que mandó un cliente (imagen, etc.).

    `url` es la que trae `payload.media.url` en el evento del webhook de WAHA;
    requiere el mismo `X-Api-Key` que el resto de la API. Devuelve
    ``(contenido, mime_type)``. Lanza `EnvioRechazado` si falta configuración
    o la descarga falla.
    """
    conf = config_waha()
    if not conf.get("ENABLED"):
        raise EnvioRechazado("El bot de WhatsApp está desactivado.")
    if not conf.get("API_KEY"):
        raise EnvioRechazado("Falta WHATSAPP_WAHA_API_KEY.")
    if not url:
        raise EnvioRechazado("Falta la URL del archivo.")

    peticion = urllib.request.Request(_url_interna(conf, url), headers={"X-Api-Key": conf.get("API_KEY") or ""})
    try:
        with urllib.request.urlopen(peticion, timeout=TIMEOUT_SEG) as resp:
            contenido = resp.read()
            mime_type = resp.headers.get_content_type() or "application/octet-stream"
    except urllib.error.HTTPError as exc:
        raise EnvioRechazado(f"HTTP {exc.code} descargando el archivo: {_leer_error(exc)}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise EnvioRechazado(f"No se pudo descargar el archivo: {exc}") from exc

    return contenido, mime_type


def _url_interna(conf: dict, url: str) -> str:
    """WAHA arma la URL del archivo con su propia dirección pública
    (`http://localhost:3000/api/files/...`), que desde el contenedor del
    worker no existe. Se toma solo la ruta y se pide a `BASE_URL` (en Docker,
    `http://waha:3000`): así además el `X-Api-Key` nunca viaja a otro host."""
    base = (conf.get("BASE_URL") or "").rstrip("/")
    if not base:
        return url
    partes = urllib.parse.urlsplit(url)
    return f"{base}{partes.path}" + (f"?{partes.query}" if partes.query else "")


def resolver_lid(lid: str) -> str:
    """Devuelve el teléfono (solo dígitos) detrás de un ID `...@lid`, o ""
    si WAHA no lo conoce o no responde.

    WhatsApp ya no siempre entrega el número del remitente: a veces manda un
    ID interno (`@lid`) y WAHA guarda la equivalencia. Nunca lanza
    excepción: el webhook no debe romperse por esta consulta.
    """
    conf = config_waha()
    base = (conf.get("BASE_URL") or "").rstrip("/")
    if not (conf.get("ENABLED") and base and conf.get("API_KEY") and lid):
        return ""

    sesion = urllib.parse.quote(conf.get("SESSION") or "default", safe="")
    url = f"{base}/api/{sesion}/lids/{urllib.parse.quote(lid, safe='')}"
    peticion = urllib.request.Request(url, headers=_cabeceras(conf))
    try:
        with urllib.request.urlopen(peticion, timeout=TIMEOUT_LID_SEG) as resp:
            datos = json.loads(resp.read().decode("utf-8") or "{}")
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        logger.warning("No se pudo resolver el LID %s con WAHA: %s", lid, exc)
        return ""

    pn = (datos.get("pn") or "") if isinstance(datos, dict) else ""
    return "".join(c for c in pn.split("@")[0] if c.isdigit())


def estado_sesion() -> str:
    """Estado actual de la sesión en WAHA («WORKING», «FAILED»…), o "" si no se
    pudo saber (WAHA apagado en la config o sin respuesta). Nunca lanza excepción."""
    conf = config_waha()
    base = (conf.get("BASE_URL") or "").rstrip("/")
    if not (conf.get("ENABLED") and base):
        return ""
    sesion = urllib.parse.quote(conf.get("SESSION") or "default", safe="")
    peticion = urllib.request.Request(f"{base}/api/sessions/{sesion}", headers=_cabeceras(conf))
    try:
        with urllib.request.urlopen(peticion, timeout=TIMEOUT_LID_SEG) as resp:
            datos = json.loads(resp.read().decode("utf-8") or "{}")
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        logger.warning("No se pudo consultar el estado de la sesión de WAHA: %s", exc)
        return ""
    return str((datos or {}).get("status") or "").upper() if isinstance(datos, dict) else ""


def _leer_error(exc: urllib.error.HTTPError) -> str:
    try:
        payload = json.loads(exc.read().decode("utf-8"))
        return payload.get("message", "") or str(payload)
    except Exception:  # noqa: BLE001
        return exc.reason or "sin detalle"
