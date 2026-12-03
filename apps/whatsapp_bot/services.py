"""Lógica del bot de WhatsApp (Fases 1-5).

Todo lo delicado vive aquí como funciones puras (keyword-only). Las vistas y el
worker solo orquestan.

- Fase 1: webhook → guardar el evento crudo + crear el mensaje en la bandeja.
- Fase 2: estado por conversación, cola de envíos con reintentos, traspaso a
  humano por palabra clave.
- Fase 3: motor de menú vigente + respuestas simples, sin IA.
- Fase 4: intérprete de IA (pedidos y pagos reportados), borrador de pedido,
  identificación/creación de cliente por apartamento, confirmación obligatoria.
- Fase 5: límite de mensajes, imagen del cliente (comprobantes), watchdog de
  pedidos abandonados, métricas.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from collections import Counter
from datetime import date, datetime, timedelta

from decimal import Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.urls import reverse
from django.utils import timezone

from apps.clientes.models import Cliente
from apps.notificaciones.services import (
    notificar_cliente_ya_aviso,
    notificar_correccion_pedido,
    notificar_imagen_whatsapp,
    notificar_mensaje_bot_apagado,
    notificar_pago_reportado,
    notificar_pedido_cancelado_por_cliente,
    notificar_traspaso_whatsapp,
)
from apps.pagos.caja import (
    billete_de_pedido,
    es_metodo_efectivo,
    leer_pago_dividido,
    nota_billete_pedido,
    nota_pago_dividido,
)
from apps.pagos.models import MetodoPago
from apps.pagos.services import registrar_abono_cuenta, registrar_pago_pedido
from apps.pedidos.entrega import (
    AVISA,
    con_destino,
    con_entrega,
    espera_aviso,
    separar_destino,
    separar_entrega,
    texto_entrega,
)
from apps.pedidos.models import Pedido
from apps.pedidos.services import (
    es_menu_numerado,
    cambiar_destino,
    ESTADOS_PARA_ANOTAR_BILLETE,
    anotar_billete_pedido,
    anotar_pago_dividido,
    anotar_correccion,
    asignar_metodo_pago,
    cambiar_entrega,
    cancelar_pedido,
    cliente_ya_aviso,
    SIN_CAMBIO,
    convertir_faltante_a_cuenta,
    crear_pedido,
    editar_pedido,
    es_editable,
    esperar_aviso_del_cliente,
    faltante_pedidos_anteriores,
    monto_pagado_pedido,
    precios_con_acuerdo,
    saldo_pedido,
    tiene_conversion_a_cuenta,
)
from apps.whatsapp.models import MensajeWhatsApp
from apps.whatsapp.services import registrar_mensaje

from . import ia, intenciones, respuestas, transcripcion
from .dtos import MensajeEntrante
from .menu import (
    ajustes_por_fecha,
    complementarias_vigentes,
    contenido_vigente,
    franjas_activas,
    proxima_apertura,
)
from .models import (
    id_producto,
    IngredienteAgotadoDia,
    ProductoAgotadoDia,
    AjusteBot,
    AjusteFranjaDia,
    BorradorPedido,
    Conversacion,
    Envio,
    EventoWhatsApp,
    Franja,
    ItemMenu,
    LlamadaIA,
    MenuDia,
    PagoReportado,
    Sabor,
    subtotal_item,
)
from .texto import normalizar as _normalizar_texto
from .texto import palabras as palabras_texto

logger = logging.getLogger("apps.whatsapp_bot")

# Máximo de intentos de envío antes de marcar el `Envio` como error.
MAX_INTENTOS_ENVIO_DEFECTO = 5

# Si el cliente escribe alguna de estas palabras, la conversación pasa a una
# persona. Se comparan sobre el texto normalizado (minúsculas, sin tildes).
PALABRAS_TRASPASO = {
    "asesor",
    "asesora",
    "persona",
    "humano",
    "humana",
    "agente",
    "operador",
    "operadora",
    "gerente",
    "encargado",
    "encargada",
    "reclamo",
    "queja",
    "hablar con alguien",
}

# Tipos de mensaje que traen texto aprovechable. El resto se guarda igual (para
# auditoría y para que el personal vea que el cliente escribió) con un texto
# de marcador de posición.
TIPOS_CON_TEXTO = {"text"}

# Estados de la conversación mientras se arma un pedido (el bot espera una
# respuesta concreta del cliente).
ESTADOS_ARMANDO_PEDIDO = (
    Conversacion.Estado.PIDIENDO_SALSAS,
    Conversacion.Estado.PIDIENDO_SABORES,
    Conversacion.Estado.PIDIENDO_APARTAMENTO,
    Conversacion.Estado.PIDIENDO_METODO_PAGO,
    Conversacion.Estado.ESPERANDO_CONFIRMACION,
)


class FirmaInvalida(Exception):
    """La cabecera X-Webhook-Hmac no coincide con el cuerpo recibido."""


# --------------------------------------------------------------------------- #
#  Configuración
# --------------------------------------------------------------------------- #
def config_waha() -> dict:
    """Devuelve el bloque WHATSAPP_WAHA de settings (siempre un dict)."""
    return getattr(settings, "WHATSAPP_WAHA", {}) or {}


def bot_habilitado() -> bool:
    return bool(config_waha().get("ENABLED"))


def bot_encendido() -> bool:
    """El interruptor de «Métricas». No es lo mismo que `bot_habilitado` (la
    conexión con WhatsApp): apagado, los mensajes siguen llegando al panel y las
    respuestas del personal siguen saliendo; solo que el bot no contesta solo."""
    return not AjusteBot.objects.filter(pk=1, activo=False).exists()


def cambiar_estado_bot(*, activo: bool, usuario_id: int | None = None) -> AjusteBot:
    return AjusteBot.objects.update_or_create(
        pk=1, defaults={"activo": activo, "cambiado_por_id": usuario_id}
    )[0]


# --------------------------------------------------------------------------- #
#  Verificación de firma (HMAC-SHA512 con la clave de webhook de WAHA)
# --------------------------------------------------------------------------- #
def firma_valida(*, cuerpo: bytes, cabecera_firma: str | None, clave_hmac: str) -> bool:
    """Recalcula la firma del cuerpo y la compara en tiempo constante.

    WAHA manda la cabecera `X-Webhook-Hmac` como el hexdigest crudo (sin
    prefijo de algoritmo), calculado con SHA-512 sobre el cuerpo tal cual.
    """
    if not clave_hmac or not cabecera_firma:
        return False
    esperada = hmac.new(
        clave_hmac.encode("utf-8"), cuerpo, hashlib.sha512
    ).hexdigest()
    return hmac.compare_digest(cabecera_firma.strip(), esperada)


# --------------------------------------------------------------------------- #
#  Normalización de número
# --------------------------------------------------------------------------- #
def normalizar_numero(numero: str | None) -> str:
    """Deja solo dígitos y antepone el indicativo 57 a los celulares
    colombianos de 10 dígitos. No valida que el número exista.

    Excepción: un ID interno de WhatsApp (`...@lid`) conserva su sufijo, porque
    no es un teléfono y solo sirve tal cual para responderle (ver
    `_numero_remitente`)."""
    if not numero:
        return ""
    digitos = "".join(c for c in str(numero) if c.isdigit())
    if str(numero).endswith("@lid"):
        return f"{digitos}@lid" if digitos else ""
    if len(digitos) == 10:
        return "57" + digitos
    return digitos


# --------------------------------------------------------------------------- #
#  Parseo del payload de WAHA
# --------------------------------------------------------------------------- #
def _numero_remitente(remitente: str) -> str:
    """Número del remitente a partir del `from` de WAHA.

    Normalmente llega como `57300...@c.us`. Cada vez más, WhatsApp manda en su
    lugar un ID interno (`123...@lid`) que NO es el teléfono: se le pregunta a
    WAHA el número real; si no lo sabe, se conserva el `@lid` para al menos
    poder responderle.
    """
    remitente = str(remitente or "")
    if remitente.endswith("@lid"):
        from . import waha_api

        telefono = waha_api.resolver_lid(remitente)
        return normalizar_numero(telefono or remitente)
    return normalizar_numero(remitente)


def _nombre_perfil(m: dict) -> str:
    """El nombre que el cliente puso en su WhatsApp. Cada motor de WAHA lo manda
    en un sitio distinto; si no viene, queda vacío y se usa el número."""
    datos = m.get("_data")
    if not isinstance(datos, dict):
        return ""
    info = datos.get("Info")
    nombre = (
        datos.get("notifyName") or datos.get("pushName")
        or (info.get("PushName") if isinstance(info, dict) else "") or ""
    )
    return " ".join(str(nombre).split())[:80]


def _tipo_desde_media(mime_type: str) -> str:
    if not mime_type:
        return "document"
    familia = mime_type.split("/", 1)[0]
    if familia in ("image", "audio", "video"):
        return familia
    if mime_type == "image/webp":
        return "sticker"
    return "document"


def _es_difusion(m: dict) -> bool:
    """¿Es un estado de WhatsApp (`status@broadcast`), una lista de difusión,
    un canal (`@newsletter`) o un grupo (`@g.us`)? No son conversaciones con
    un cliente: el bot no debe responderlos y procesarlos solo genera errores."""
    chats = (str(m.get("from") or ""), str(m.get("to") or ""), str(m.get("id") or ""))
    return any(
        "status@broadcast" in c
        or "@g.us" in c
        or c.endswith(("@broadcast", "@newsletter"))
        for c in chats
    )


def extraer_mensajes(evento: dict) -> list[MensajeEntrante]:
    """Extrae el mensaje entrante de un evento del webhook de WAHA.

    WAHA manda **un evento por POST** (no un lote como Meta); esta función
    sigue devolviendo una lista para no tocar el resto del pipeline
    (`procesar_webhook` ya sabe iterar y deduplicar por id). Ignora eventos
    que no son `message`, los que el propio número mandó (`fromMe`) y los que
    no traen un id (defensivo: cualquier campo que falte se trata como
    ausente).
    """
    mensajes: list[MensajeEntrante] = []
    if not isinstance(evento, dict):
        return mensajes
    if evento.get("event") != "message":
        return mensajes

    m = evento.get("payload") or {}
    if not isinstance(m, dict) or m.get("fromMe"):
        return mensajes

    id_mensaje = m.get("id")
    if not id_mensaje:
        return mensajes
    if _es_difusion(m):
        return mensajes

    media = m.get("media") or {}
    tipo = _tipo_desde_media(media.get("mimetype", "")) if m.get("hasMedia") else "text"
    texto = m.get("body") or ""

    mensajes.append(
        MensajeEntrante(
            id_mensaje=id_mensaje,
            numero=_numero_remitente(m.get("from", "")),
            tipo=tipo,
            texto=texto.strip(),
            timestamp_meta=_a_datetime(m.get("timestamp")),
            nombre_perfil=_nombre_perfil(m),
            payload=m,
        )
    )
    return mensajes


def _a_datetime(timestamp) -> datetime | None:
    """El timestamp de WAHA es epoch en segundos. USE_TZ=False → naive en hora
    local, coherente con el resto del esquema."""
    if not timestamp:
        return None
    try:
        return datetime.fromtimestamp(int(timestamp))
    except (ValueError, OverflowError, OSError):
        return None


# --------------------------------------------------------------------------- #
#  Emparejar número -> Cliente (heurístico, opcional)
# --------------------------------------------------------------------------- #
def emparejar_cliente(*, numero: str):
    """Busca un `Cliente` cuyo teléfono coincida con el número entrante.

    Heurístico y tolerante: compara solo dígitos y, si no hay match exacto,
    prueba por los últimos 10 dígitos. Si no encuentra, devuelve None (el
    mensaje se guarda igual, sin cliente). En esta fase no se crean clientes.
    """
    objetivo = normalizar_numero(numero)
    if not objetivo or objetivo.endswith("@lid"):
        return None

    candidatos = Cliente.objects.filter(telefono__isnull=False).exclude(telefono="")
    cola = objetivo[-10:]
    for cliente in candidatos.only("id", "telefono", "nombre_o_referencia"):
        tel = normalizar_numero(cliente.telefono)
        if tel and (tel == objetivo or tel[-10:] == cola):
            return cliente
    return None


# --------------------------------------------------------------------------- #
#  Punto de entrada: procesar un webhook completo
# --------------------------------------------------------------------------- #
def procesar_webhook(*, cuerpo: bytes, cabecera_firma: str | None) -> dict:
    """Valida la firma, parsea el payload y persiste cada mensaje entrante.

    - Verifica la firma si `VERIFY_SIGNATURE` está activo → `FirmaInvalida`.
    - Deduplica por id de mensaje (WAHA puede reintentar el webhook).
    - Guarda el evento crudo y crea el `MensajeWhatsApp` entrante en la bandeja.
    - Un fallo procesando un mensaje se registra en `evento.error` y no impide
      procesar los demás ni que el webhook responda 200.

    Devuelve un resumen para el log de la vista.
    """
    conf = config_waha()

    if conf.get("VERIFY_SIGNATURE", True):
        if not firma_valida(
            cuerpo=cuerpo,
            cabecera_firma=cabecera_firma,
            clave_hmac=conf.get("WEBHOOK_HMAC_KEY", ""),
        ):
            raise FirmaInvalida()

    try:
        payload = json.loads(cuerpo.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        logger.warning("Webhook de WhatsApp con cuerpo no-JSON; se ignora.")
        return {"recibidos": 0, "guardados": 0, "duplicados": 0, "errores": 0}

    evento = payload.get("event") if isinstance(payload, dict) else None
    if evento == "message.ack":
        return {"acks": registrar_ack(payload.get("payload") or {})}
    if evento == "session.status":
        return {"sesion": registrar_estado_sesion(payload.get("payload") or {})}

    entrantes = extraer_mensajes(payload)
    resumen = {
        "recibidos": len(entrantes),
        "guardados": 0,
        "duplicados": 0,
        "errores": 0,
    }

    for entrante in entrantes:
        if EventoWhatsApp.objects.filter(wamid=entrante.id_mensaje).exists():
            resumen["duplicados"] += 1
            continue
        try:
            _persistir_entrante(entrante)
            resumen["guardados"] += 1
        except IntegrityError:
            # Carrera: otro proceso guardó el mismo wamid entre el filter y aquí.
            resumen["duplicados"] += 1
        except Exception:  # noqa: BLE001  (defensivo: nunca romper el webhook)
            resumen["errores"] += 1
            logger.exception("Error procesando mensaje de WhatsApp %s", entrante.id_mensaje)
            _registrar_evento_fallido(entrante)

    return resumen


# --------------------------------------------------------------------------- #
#  Confirmaciones de entrega (message.ack) y estado de la sesión de WAHA
# --------------------------------------------------------------------------- #
def _id_ack(valor) -> str:
    """El id del mensaje en un `message.ack` viene como texto o como objeto,
    igual que en la respuesta de sendText."""
    if isinstance(valor, dict):
        valor = valor.get("_serialized") or valor.get("id")
    return str(valor or "")


def registrar_ack(payload: dict) -> int:
    """Guarda en el `Envio` la confirmación de entrega que reporta WhatsApp.

    Solo sube de nivel (las confirmaciones pueden llegar desordenadas: un
    «leído» no se pisa con un «entregado» tardío), salvo el error, que se
    guarda siempre. Busca el envío por el id completo y, si no lo encuentra,
    por la última parte del id (`true_<chat>_<clave>`): WhatsApp a veces
    reporta el chat como `@lid` aunque se haya enviado a `@c.us`.
    Devuelve cuántos envíos actualizó (0 o 1)."""
    if not isinstance(payload, dict) or not payload.get("fromMe", True):
        return 0
    id_mensaje = _id_ack(payload.get("id"))
    try:
        ack = int(payload.get("ack"))
    except (TypeError, ValueError):
        return 0
    if not id_mensaje or ack not in Envio.Ack.values:
        return 0

    envio = Envio.objects.filter(wamid=id_mensaje).first()
    if envio is None and "_" in id_mensaje:
        clave = id_mensaje.rsplit("_", 1)[-1]
        if len(clave) >= 8:
            envio = Envio.objects.filter(wamid__endswith=f"_{clave}").order_by("-pk").first()
    if envio is None:
        return 0
    if ack != Envio.Ack.ERROR and envio.ack is not None and envio.ack >= ack:
        return 0
    envio.ack = ack
    envio.ack_en = timezone.now()
    envio.save(update_fields=["ack", "ack_en"])
    return 1


# Estados de WAHA en los que la sesión funciona o está arrancando sola.
_SESION_SANA = {"WORKING", "STARTING"}


# Pide escanear el QR: se desvinculó de verdad, se avisa de una vez.
_SESION_DESVINCULADA = {"SCAN_QR_CODE"}
# Otros estados malos («FAILED», «STOPPED») salen solos unos segundos en el reinicio
# de las 4:30 am («auth timeout» y a los 10 s ya está WORKING; falsa alarma del 28 nov).
# El worker los confirma: avisa solo si siguen así este rato.
MINUTOS_SESION_CAIDA = 3


def _texto_sesion_caida(estado: str) -> str:
    return (
        f"WhatsApp se desconectó (WAHA: {estado}). El bot no recibe ni envía mensajes: "
        "abre el dashboard de WAHA y vuelve a escanear el QR si lo pide."
    )


def registrar_estado_sesion(payload: dict) -> str:
    """Si la sesión de WAHA pide QR, avisa a los administradores. Los demás estados
    malos los confirma el worker (`vigilar_sesion_waha`). Devuelve el estado."""
    from apps.notificaciones.monitoreo import alertar_admins

    estado = str((payload or {}).get("status") or "").upper() if isinstance(payload, dict) else ""
    if estado and estado not in _SESION_SANA:
        logger.warning("Sesión de WAHA en estado %s.", estado)
        if estado in _SESION_DESVINCULADA:
            alertar_admins(_texto_sesion_caida(estado))
    return estado


def vigilar_sesion_waha(memoria: dict, *, ahora=None) -> bool:
    """Lo llama el watchdog del worker. Si la sesión lleva `MINUTOS_SESION_CAIDA`
    sin estar sana, avisa una vez (hasta que vuelva a WORKING). `memoria` es un dict
    del worker que guarda desde cuándo está caída. True si avisó."""
    from apps.notificaciones.monitoreo import alertar_admins
    from . import waha_api

    estado = waha_api.estado_sesion()
    if not estado:  # no se sabe: no se cambia nada
        return False
    ahora = ahora or timezone.now()
    if estado in _SESION_SANA:
        memoria.clear()
        return False
    memoria.setdefault("desde", ahora)
    if memoria.get("avisado") or ahora - memoria["desde"] < timedelta(minutes=MINUTOS_SESION_CAIDA):
        return False
    alertar_admins(_texto_sesion_caida(estado))
    memoria["avisado"] = True
    return True


_ADJUNTO_EN_BANDEJA = {
    "image": "🖼️ Imagen recibida.",
    "document": "📎 Archivo recibido.",
    "audio": "🎤 Nota de voz recibida.",
    "video": "🎥 Video recibido.",
    "sticker": "🙂 Sticker recibido.",
}


@transaction.atomic
def _persistir_entrante(entrante: MensajeEntrante) -> EventoWhatsApp:
    """Crea el evento de auditoría y el mensaje de bandeja, enlazados."""
    cliente = emparejar_cliente(numero=entrante.numero)

    if entrante.nombre_perfil and entrante.numero:
        conversacion = obtener_conversacion(numero=entrante.numero)
        if conversacion.nombre_perfil != entrante.nombre_perfil:
            conversacion.nombre_perfil = entrante.nombre_perfil
            conversacion.save(update_fields=["nombre_perfil", "actualizada_en"])

    if entrante.es_texto and entrante.texto:
        texto_bandeja = entrante.texto
    else:
        texto_bandeja = _ADJUNTO_EN_BANDEJA.get(entrante.tipo, "📎 Adjunto recibido.") + " Míralo en el celular."

    mensaje = registrar_mensaje(
        numero_telefono=entrante.numero,
        mensaje=texto_bandeja,
        tipo=MensajeWhatsApp.Tipo.ENTRANTE,
        cliente=cliente,
    )

    return EventoWhatsApp.objects.create(
        wamid=entrante.id_mensaje,
        numero=entrante.numero,
        tipo_mensaje=_tipo_conocido(entrante.tipo),
        texto=entrante.texto,
        payload=entrante.payload,
        timestamp_meta=entrante.timestamp_meta,
        # El webhook NO procesa: solo guarda. El worker (`wa_worker`) toma los
        # eventos `procesado=False` y decide qué hacer con ellos.
        procesado=False,
        mensaje_id=mensaje.pk,
    )


def _registrar_evento_fallido(entrante: MensajeEntrante) -> None:
    """Deja rastro del mensaje que no se pudo procesar, sin volver a explotar."""
    try:
        EventoWhatsApp.objects.get_or_create(
            wamid=entrante.id_mensaje,
            defaults={
                "numero": entrante.numero,
                "tipo_mensaje": _tipo_conocido(entrante.tipo),
                "texto": entrante.texto,
                "payload": entrante.payload,
                "timestamp_meta": entrante.timestamp_meta,
                "procesado": False,
                "error": "No se pudo crear el mensaje en la bandeja.",
            },
        )
    except Exception:  # noqa: BLE001
        logger.exception("No se pudo registrar el evento fallido %s", entrante.id_mensaje)


def _tipo_conocido(tipo: str) -> str:
    validos = set(EventoWhatsApp.TipoMensaje.values)
    return tipo if tipo in validos else EventoWhatsApp.TipoMensaje.OTRO


# =========================================================================== #
#  FASE 2 — estado de conversación, cola de envíos, traspaso a humano
# =========================================================================== #

# Tipos de evento que traen texto útil del cliente.
TIPOS_TEXTO = {
    EventoWhatsApp.TipoMensaje.TEXT,
    EventoWhatsApp.TipoMensaje.BUTTON,
    EventoWhatsApp.TipoMensaje.INTERACTIVE,
}


def nombre_negocio() -> str:
    return config_waha().get("NOMBRE_NEGOCIO") or "el restaurante"


# Tras este rato sin escribir, los «no te entendí» anteriores ya no cuentan.
MINUTOS_PAUSA_CONFIANZA = 60


def umbral_baja_confianza() -> int:
    valor = config_waha().get("UMBRAL_BAJA_CONFIANZA")
    try:
        return max(int(valor), 1) if valor else 2
    except (TypeError, ValueError):
        return 2


def pide_humano(texto: str) -> bool:
    """True si el texto del cliente contiene una palabra que pide un humano."""
    limpio = _normalizar_texto(texto)
    if not limpio:
        return False
    palabras = set(limpio.replace(",", " ").replace(".", " ").split())
    for clave in PALABRAS_TRASPASO:
        if " " in clave:
            if clave in limpio:
                return True
        elif clave in palabras:
            return True
    return False


def max_intentos_envio() -> int:
    valor = config_waha().get("MAX_INTENTOS_ENVIO")
    try:
        return int(valor) if valor else MAX_INTENTOS_ENVIO_DEFECTO
    except (TypeError, ValueError):
        return MAX_INTENTOS_ENVIO_DEFECTO


def _backoff(intentos: int) -> datetime:
    """Espera exponencial: 2, 4, 8, 16, 32 min… con tope de 1 hora."""
    minutos = min(2 ** max(intentos, 1), 60)
    return timezone.now() + timedelta(minutes=minutos)


# --------------------------------------------------------------------------- #
#  Conversación
# --------------------------------------------------------------------------- #
def obtener_conversacion(*, numero: str, cliente_id: int | None = None) -> Conversacion:
    """Devuelve (creándola si hace falta) la conversación de ese número."""
    numero = normalizar_numero(numero)
    conversacion, creada = Conversacion.objects.get_or_create(numero=numero)
    if cliente_id and not conversacion.cliente_id:
        conversacion.cliente_id = cliente_id
        conversacion.save(update_fields=["cliente_id", "actualizada_en"])
    return conversacion


@transaction.atomic
def enlazar_cliente(*, numero: str, cliente: Cliente) -> Conversacion:
    """Una persona dice de quién es este chat. Sirve sobre todo para los que
    escriben con usuario (@) y sin número visible (`@lid`): el bot no puede
    emparejarlos por teléfono y, sin esto, crea un cliente nuevo si el
    apartamento no se escribe igual. Desde aquí sus pedidos van a ese cliente
    sin volver a preguntar el apartamento. Se puede cambiar cuando se quiera."""
    numero = normalizar_numero(numero)
    if not numero:
        raise ValidationError("Número de conversación no válido.")
    if cliente.estado != Cliente.Estado.ACTIVO:
        raise ValidationError("Ese cliente está inactivo.")
    conversacion, _creada = Conversacion.objects.select_for_update().get_or_create(numero=numero)
    conversacion.cliente_id = cliente.pk
    conversacion.cliente_confirmado = True
    conversacion.save(update_fields=["cliente_id", "cliente_confirmado", "actualizada_en"])
    # El panel muestra el cliente de los mensajes: que todo el hilo diga el mismo.
    MensajeWhatsApp.objects.filter(numero_telefono=numero).update(cliente_id=cliente.pk)
    # Un pedido a medio armar también pasa a ese cliente.
    BorradorPedido.objects.filter(conversacion=conversacion).exclude(
        estado__in=[BorradorPedido.Estado.CONFIRMADO, BorradorPedido.Estado.CANCELADO]
    ).update(cliente_id=cliente.pk)
    return conversacion


@transaction.atomic
def nombrar_contacto(*, numero: str, nombre: str) -> Conversacion:
    """El personal le pone nombre a quien escribe desde este número, para
    distinguir los varios números de un apartamento. Vacío: vuelve a usarse el
    nombre de perfil de WhatsApp. No toca al cliente ni su cuenta."""
    numero = normalizar_numero(numero)
    if not numero:
        raise ValidationError("Número de conversación no válido.")
    conversacion, _creada = Conversacion.objects.select_for_update().get_or_create(numero=numero)
    conversacion.nombre_contacto = " ".join((nombre or "").split())[:80]
    conversacion.save(update_fields=["nombre_contacto", "actualizada_en"])
    return conversacion


def _etiqueta_numero(numero: str) -> str:
    conversacion = Conversacion.objects.filter(numero=numero).first()
    return conversacion.etiqueta if conversacion else ""


@transaction.atomic
def traspasar_a_humano(*, conversacion: Conversacion, motivo: str,
                       avisar_cliente: bool = True) -> Conversacion:
    """Pone la conversación en `espera_humano`, notifica al personal y (opcional)
    encola un aviso para el cliente. El bot deja de responder hasta que alguien
    reactive el bot desde el panel."""
    conversacion = (
        Conversacion.objects.select_for_update().get(pk=conversacion.pk)
    )
    if conversacion.estado != Conversacion.Estado.ESPERA_HUMANO:
        conversacion.estado = Conversacion.Estado.ESPERA_HUMANO
        conversacion.save(update_fields=["estado", "actualizada_en"])
        transaction.on_commit(
            lambda: notificar_traspaso_whatsapp(
                numero=conversacion.numero, motivo=motivo, nombre=conversacion.etiqueta,
            )
        )
        if avisar_cliente:
            encolar_envio(
                numero=conversacion.numero,
                texto="Un momento, por favor 🙋 En seguida te atiende una persona.",
            )
    return conversacion


@transaction.atomic
def tomar_conversacion(*, conversacion: Conversacion, usuario_id: int) -> Conversacion:
    """Una persona toma la conversación desde el panel: el bot se calla."""
    conversacion = Conversacion.objects.select_for_update().get(pk=conversacion.pk)
    conversacion.estado = Conversacion.Estado.ESPERA_HUMANO
    conversacion.tomada_por_id = usuario_id
    conversacion.save(update_fields=["estado", "tomada_por_id", "actualizada_en"])
    return conversacion


@transaction.atomic
def reactivar_bot(*, conversacion: Conversacion) -> Conversacion:
    """Devuelve el control al bot (al terminar la atención humana)."""
    conversacion = Conversacion.objects.select_for_update().get(pk=conversacion.pk)
    conversacion.estado = Conversacion.Estado.BOT_ACTIVO
    conversacion.tomada_por_id = None
    conversacion.contador_baja_confianza = 0
    conversacion.save(
        update_fields=[
            "estado",
            "tomada_por_id",
            "contador_baja_confianza",
            "actualizada_en",
        ]
    )
    return conversacion


# --------------------------------------------------------------------------- #
#  Cola de envíos
# --------------------------------------------------------------------------- #
def encolar_envio(
    *, numero: str, texto: str, tipo: str = MensajeWhatsApp.Tipo.AUTOMATICO
) -> Envio:
    """Agrega un mensaje saliente a la cola. El worker lo enviará.

    `tipo` = `automatico` (respuesta del bot) o `saliente` (lo escribió una
    persona desde el panel). Determina cómo se registra en la bandeja al enviar.
    """
    return _crear_envio_texto(numero=numero, texto=texto, tipo=tipo)


def _crear_envio_texto(*, numero: str, texto: str, tipo: str) -> Envio:
    texto = (texto or "").strip()
    if not texto:
        raise ValidationError("El mensaje a enviar no puede estar vacío.")
    return Envio.objects.create(
        numero=normalizar_numero(numero),
        texto=texto,
        tipo_mensaje=tipo,
        formato=Envio.Formato.TEXTO,
    )


def encolar_envio_imagen(*, numero: str, url: str, caption: str = "") -> Envio:
    """Agrega una imagen (por URL pública) a la cola de salientes."""
    url = (url or "").strip()
    if not url:
        raise ValidationError("Falta la URL de la imagen.")
    return Envio.objects.create(
        numero=normalizar_numero(numero),
        texto=(caption or "").strip(),
        imagen_url=url,
        formato=Envio.Formato.IMAGEN,
        tipo_mensaje=MensajeWhatsApp.Tipo.AUTOMATICO,
    )


def _despachar_envio(envio: Envio):
    """Llama a la API de WAHA según el formato. Devuelve el id de mensaje."""
    from . import waha_api

    if envio.formato == Envio.Formato.IMAGEN:
        return waha_api.enviar_imagen(
            numero=envio.numero, url=envio.imagen_url, caption=envio.texto
        )
    return waha_api.enviar_texto(numero=envio.numero, texto=envio.texto)


def procesar_envios_pendientes(*, limite: int = 10) -> dict:
    """Intenta enviar la cola. Reintenta con backoff; tras el tope, marca error."""
    from django.db.models import Q

    from . import waha_api

    ahora = timezone.now()
    resumen = {"enviados": 0, "reintentos": 0, "fallidos": 0}

    pendientes = (
        Envio.objects.filter(estado=Envio.Estado.PENDIENTE)
        .filter(Q(proximo_intento_en__isnull=True) | Q(proximo_intento_en__lte=ahora))
        .order_by("creado_en")[:limite]
    )

    for envio in pendientes:
        try:
            wamid = _despachar_envio(envio)
        except waha_api.EnvioRechazado as exc:
            envio.intentos += 1
            envio.error = str(exc)[:1000]
            if envio.intentos >= max_intentos_envio():
                envio.estado = Envio.Estado.ERROR
                resumen["fallidos"] += 1
                logger.error("Envío de WhatsApp descartado tras %s intentos: %s",
                             envio.intentos, exc)
                transaction.on_commit(
                    lambda n=envio.numero: notificar_traspaso_whatsapp(
                        numero=n,
                        motivo="No se pudo enviar un mensaje automático (revisar).",
                        nombre=_etiqueta_numero(n),
                    )
                )
            else:
                envio.proximo_intento_en = _backoff(envio.intentos)
                resumen["reintentos"] += 1
            envio.save(update_fields=[
                "intentos", "error", "estado", "proximo_intento_en"
            ])
        else:
            texto_bandeja = envio.texto
            if not texto_bandeja and envio.formato == Envio.Formato.IMAGEN:
                texto_bandeja = "🖼️ [imagen enviada por el bot]"
            try:
                with transaction.atomic():
                    mensaje = registrar_mensaje(
                        numero_telefono=envio.numero,
                        mensaje=texto_bandeja,
                        tipo=envio.tipo_mensaje or MensajeWhatsApp.Tipo.AUTOMATICO,
                    )
                    envio.estado = Envio.Estado.ENVIADO
                    envio.wamid = (wamid or "")[:200]
                    envio.enviado_en = timezone.now()
                    envio.error = ""
                    envio.mensaje_id = mensaje.pk
                    envio.save(update_fields=[
                        "estado", "wamid", "enviado_en", "error", "mensaje_id"
                    ])
            except Exception:  # noqa: BLE001
                # El mensaje YA salió por WhatsApp: si falla registrarlo, se
                # marca enviado igual; reintentarlo se lo repetiría al cliente.
                logger.exception("Envío %s salió por WhatsApp pero no se pudo registrar.", envio.pk)
                Envio.objects.filter(pk=envio.pk).update(
                    estado=Envio.Estado.ENVIADO,
                    enviado_en=timezone.now(),
                    error="Enviado, pero falló el registro en la bandeja.",
                )
            resumen["enviados"] += 1

    return resumen


# --------------------------------------------------------------------------- #
#  Orquestador de eventos entrantes (Fase 2: enruta y notifica, no "piensa")
# --------------------------------------------------------------------------- #
def config_agrupar() -> dict:
    return getattr(settings, "WHATSAPP_AGRUPAR", {}) or {}


def procesar_eventos_pendientes(*, limite: int = 20, espera: int = 0,
                                espera_max: int | None = None, espera_paso: int = 0) -> dict:
    """Toma los eventos que el webhook dejó sin procesar y los orquesta.

    Con `espera` > 0 (lo pasa el worker), a quien está escribiendo un pedido
    se le dan esos segundos desde su ÚLTIMO mensaje antes de leerlo, y lo que
    mandó por partes («menú 1» … «y un menú 2») se lee como un solo mensaje.
    `espera_max`: si sigue escribiendo, desde su PRIMER mensaje no se espera
    más que esto. `espera_paso`: lo mismo, más corto, cuando el bot le hizo una
    pregunta del pedido. Sin `espera` (pruebas, prueba de sistema) es inmediato."""
    resumen = {"procesados": 0, "respuestas": 0, "traspasos": 0, "errores": 0}
    ahora = timezone.now()
    por_numero: dict[str, list[EventoWhatsApp]] = {}
    for evento in EventoWhatsApp.objects.filter(procesado=False).order_by("recibido_en")[:limite * 5]:
        # Uno que ya falló se reintenta solo: no se mezcla con lo nuevo.
        clave = f"{evento.numero}#error{evento.pk}" if evento.error else evento.numero
        por_numero.setdefault(clave, []).append(evento)

    grupos = 0
    for clave, eventos in por_numero.items():
        if grupos >= limite:
            break
        if espera and "#error" not in clave and _sigue_escribiendo(
            clave, eventos, ahora=ahora, espera=espera, espera_max=espera_max or espera * 4,
            espera_paso=espera_paso,
        ):
            continue
        grupos += 1
        for accion in _procesar_grupo(eventos):
            if accion is None:
                resumen["errores"] += 1
                continue
            resumen["procesados"] += 1
            if accion == "traspaso":
                resumen["traspasos"] += 1
            elif accion == "respuesta":
                resumen["respuestas"] += 1

    return resumen


# Pasos en los que el bot le hizo una pregunta del pedido: la respuesta es corta.
_ESTADOS_PASO_PEDIDO = {
    Conversacion.Estado.PIDIENDO_APARTAMENTO,
    Conversacion.Estado.PIDIENDO_SALSAS,
    Conversacion.Estado.PIDIENDO_SABORES,
    Conversacion.Estado.PIDIENDO_METODO_PAGO,
    Conversacion.Estado.ESPERANDO_CONFIRMACION,
}


def _sigue_escribiendo(numero: str, eventos: list, *, ahora, espera: int, espera_max: int,
                       espera_paso: int = 0) -> bool:
    """¿Todavía no se le responde? Con el bot libre (armando un pedido) se le da
    `espera`. En un paso del pedido («¿cómo pagas?», «¿confirmas?») la respuesta
    es corta: solo `espera_paso`, para juntar «nequi» y «ah, y una gaseosa» si
    llegan seguidos (antes se contestaba de una y el segundo quedaba suelto)."""
    conversacion = Conversacion.objects.filter(numero=numero).only("estado").first()
    if conversacion is not None and conversacion.estado != Conversacion.Estado.BOT_ACTIVO:
        if conversacion.estado not in _ESTADOS_PASO_PEDIDO or not espera_paso:
            return False
        espera = espera_paso
    primero = min(e.recibido_en for e in eventos)
    ultimo = max(e.recibido_en for e in eventos)
    if (ahora - primero).total_seconds() >= espera_max:
        return False
    return (ahora - ultimo).total_seconds() < espera


def _procesar_grupo(eventos: list) -> list:
    """Los mensajes pendientes de un número. Los de texto (y las notas de voz
    transcritas) se leen JUNTOS como un solo mensaje, en orden; lo demás
    (imágenes, audios que no se entendieron) uno por uno, como siempre.
    Devuelve la acción de cada procesamiento (None = error)."""
    textos, otros = [], []
    for evento in eventos:
        try:
            audio = _transcribir_si_es_audio(evento)
        except Exception:  # noqa: BLE001
            logger.exception("Error transcribiendo el evento %s", evento.wamid)
            audio = AUDIO_NO_ENTENDIDO
        es_audio = evento.tipo_mensaje == EventoWhatsApp.TipoMensaje.AUDIO
        if (evento.tipo_mensaje in TIPOS_TEXTO or es_audio) and (evento.texto or "").strip():
            textos.append(evento)
        else:
            otros.append((evento, audio))

    acciones = []
    if textos:
        # El último manda (hora del mensaje); los anteriores van en su texto.
        junto = "\n".join(e.texto.strip() for e in textos)
        acciones.append(_procesar_seguro(textos[-1], texto=junto))
        if acciones[-1] is not None:
            EventoWhatsApp.objects.filter(pk__in=[e.pk for e in textos[:-1]]).update(
                procesado=True, error=""
            )
    for evento, audio in otros:
        try:
            _leer_comprobante_si_es_adjunto(evento)
        except Exception:  # noqa: BLE001 — sin lectura, la persona lo revisa como siempre
            logger.exception("Error leyendo el comprobante del evento %s", evento.wamid)
        acciones.append(_procesar_seguro(evento, audio=audio))
    return acciones


# Un mensaje que hace fallar al worker se reintenta hasta este tope. Sin tope
# se reintentaba en cada vuelta para siempre: el error se registraba una y otra
# vez y la alerta «Error del servidor» volvía cada 30 min al Panel aunque se
# marcara como revisada.
MAX_INTENTOS_EVENTO = 3
_ERROR_EVENTO = "Error en el worker; ver logs."


def _intentos_fallidos(error: str) -> int:
    """Intentos ya fallidos, leídos del texto del error («… (intento 2)»).
    Un error sin número (de antes de este cambio) cuenta como uno."""
    if not error:
        return 0
    m = re.search(r"\(intento (\d+)\)", error)
    return int(m.group(1)) if m else 1


def _procesar_seguro(evento: EventoWhatsApp, *, audio: str = "", texto: str | None = None):
    try:
        return procesar_evento(evento=evento, audio=audio, texto=texto)
    except Exception:  # noqa: BLE001
        intento = _intentos_fallidos(evento.error) + 1
        logger.exception("Error orquestando el evento %s (intento %s)", evento.wamid, intento)
        if intento < MAX_INTENTOS_EVENTO:
            EventoWhatsApp.objects.filter(pk=evento.pk).update(
                error=f"{_ERROR_EVENTO} (intento {intento})"
            )
            return None
        # Tope: se deja de reintentar y una persona le responde al cliente.
        EventoWhatsApp.objects.filter(pk=evento.pk).update(
            procesado=True,
            error=f"{_ERROR_EVENTO} Se dejó de reintentar tras {intento} intentos.",
        )
        try:
            notificar_traspaso_whatsapp(
                numero=evento.numero,
                motivo="El bot no pudo procesar un mensaje (revisar y responder a mano).",
                nombre=_etiqueta_numero(evento.numero),
            )
        except Exception:  # noqa: BLE001
            logger.exception("No se pudo avisar del evento %s descartado.", evento.wamid)
        return None


@transaction.atomic
def procesar_evento(*, evento: EventoWhatsApp, audio: str = "", texto: str | None = None) -> str:
    """Orquesta un evento entrante.

    Devuelve la acción tomada: ``"traspaso"``, ``"respuesta"`` o ``"nada"``.

    Una nota de voz ya transcrita llega con `evento.texto` y sigue el mismo
    camino de un mensaje escrito; `audio` dice por qué no se transcribió
    (ver `_transcribir_si_es_audio`). `texto`: varios mensajes seguidos del
    cliente ya unidos (ver `_procesar_grupo`); si no, el del evento.

    Fase 3: si el bot está activo, además de detectar el pedido de un humano,
    responde lo repetitivo (saludo, menú vigente, horarios). Lo que no reconoce
    cuenta para el traspaso automático a las N veces seguidas.
    """
    conversacion = obtener_conversacion(numero=evento.numero)

    # Vincular el cliente si aún no está y lo podemos identificar.
    if not conversacion.cliente_id and evento.numero:
        cliente = emparejar_cliente(numero=evento.numero)
        if cliente:
            conversacion.cliente_id = cliente.pk

    ahora = evento.timestamp_meta or timezone.now()
    # Los «no te entendí» cuentan seguidos, en la misma charla: si el cliente
    # llevaba rato sin escribir, empieza de cero. Caso real (30 nov): dos «😔» del
    # domingo hicieron que «para un desayuno» del lunes fuera directo a una persona.
    anterior = conversacion.ultimo_mensaje_en
    if (conversacion.contador_baja_confianza and anterior
            and ahora - anterior >= timedelta(minutes=MINUTOS_PAUSA_CONFIANZA)):
        conversacion.contador_baja_confianza = 0
    conversacion.ultimo_mensaje_en = ahora
    conversacion.save(
        update_fields=["cliente_id", "ultimo_mensaje_en", "contador_baja_confianza", "actualizada_en"]
    )

    accion = "nada"
    if not bot_encendido():
        # Apagado desde «Métricas»: el mensaje ya está en el panel y no se le
        # responderá después (el evento queda procesado). Se avisa al personal,
        # salvo que una persona ya tenga esta conversación.
        if not conversacion.bot_calla:
            numero, nombre = conversacion.numero, conversacion.etiqueta
            transaction.on_commit(
                lambda: notificar_mensaje_bot_apagado(numero=numero, nombre=nombre)
            )
    elif not conversacion.bot_calla:
        _avisar_privacidad_si_falta(conversacion)
        es_audio = evento.tipo_mensaje == EventoWhatsApp.TipoMensaje.AUDIO
        if texto is None:
            texto = evento.texto if (evento.tipo_mensaje in TIPOS_TEXTO or es_audio) else ""
        limite_superado = _registrar_mensaje_para_limite(conversacion)
        # «¿De qué es la arepa?»: respuesta fija, en cualquier paso del pedido. Lo
        # demás que diga el mensaje sigue su camino; si solo preguntó eso, el
        # pedido se queda en el paso en que iba.
        arepa = bool(texto) and not limite_superado and intenciones.pregunta_de_que_es_la_arepa(texto)
        if arepa:
            encolar_envio(numero=conversacion.numero, texto=respuestas.texto_arepa_de_maiz())
            texto = intenciones.sin_pregunta_de_arepa(texto)
        if arepa and not texto:
            _resetear_confianza(conversacion)
            accion = "respuesta"
        elif texto and pide_humano(texto):
            traspasar_a_humano(
                conversacion=conversacion,
                motivo="El cliente pidió hablar con una persona.",
            )
            accion = "traspaso"
        elif limite_superado:
            accion = _avisar_limite(conversacion)
        elif texto and (retoma := _responder_si_retoma_pedido(conversacion=conversacion, texto=texto)):
            accion = retoma
        elif texto and conversacion.estado == Conversacion.Estado.PIDIENDO_APARTAMENTO:
            accion = _procesar_respuesta_apartamento(conversacion=conversacion, texto=texto)
        elif texto and conversacion.estado == Conversacion.Estado.PIDIENDO_SALSAS:
            accion = _procesar_respuesta_salsas(conversacion=conversacion, texto=texto)
        elif texto and conversacion.estado == Conversacion.Estado.PIDIENDO_SABORES:
            accion = _procesar_respuesta_sabores(conversacion=conversacion, texto=texto)
        elif texto and conversacion.estado == Conversacion.Estado.PIDIENDO_METODO_PAGO:
            accion = _procesar_respuesta_metodo_pago(conversacion=conversacion, texto=texto)
        elif texto and conversacion.estado == Conversacion.Estado.ESPERANDO_CONFIRMACION:
            accion = _procesar_confirmacion(conversacion=conversacion, texto=texto)
        elif texto and conversacion.estado == Conversacion.Estado.CONFIRMANDO_CANCELACION:
            accion = _procesar_confirmacion_cancelacion(conversacion=conversacion, texto=texto)
        elif texto:
            accion = _responder_automatico(conversacion=conversacion, texto=texto)
        elif evento.tipo_mensaje in (EventoWhatsApp.TipoMensaje.IMAGE, EventoWhatsApp.TipoMensaje.DOCUMENT):
            accion = (_pedido_con_comprobante(conversacion=conversacion, evento=evento)
                      or _procesar_imagen_entrante(conversacion=conversacion, evento=evento))
        elif es_audio and audio in (AUDIO_NO_ENTENDIDO, AUDIO_MUY_LARGO):
            accion = _confianza_baja(
                conversacion=conversacion,
                texto_reintento=(
                    respuestas.texto_audio_muy_largo()
                    if audio == AUDIO_MUY_LARGO
                    else respuestas.texto_audio_no_entendido()
                ),
            )
        else:
            accion = _confianza_baja(
                conversacion=conversacion,
                texto_reintento=respuestas.texto_no_texto(con_audio=transcripcion.audio_habilitado()),
            )

    EventoWhatsApp.objects.filter(pk=evento.pk).update(procesado=True, error="")
    return accion


def url_politica_privacidad() -> str:
    """URL pública de la política de datos (vacía si no hay dominio configurado)."""
    base = (settings.WHATSAPP_WAHA or {}).get("PUBLIC_BASE_URL", "").strip().rstrip("/")
    return f"{base}{reverse('legal:privacidad')}" if base else ""


def _avisar_privacidad_si_falta(conversacion: Conversacion) -> None:
    """Ley 1581 de 2012: la primera vez que un número escribe (y el bot le va a
    responder), se le envía el aviso de privacidad ANTES de cualquier otra
    respuesta, y se guarda la fecha como prueba. Solo una vez por número.

    Usa `_crear_envio_texto` (no `encolar_envio`) para que sea un envío propio,
    independiente de las respuestas del flujo conversacional."""
    if conversacion.aviso_privacidad_en:
        return
    _crear_envio_texto(
        numero=conversacion.numero,
        texto=respuestas.texto_aviso_privacidad(nombre_negocio(), url_politica_privacidad()),
        tipo=MensajeWhatsApp.Tipo.AUTOMATICO,
    )
    conversacion.aviso_privacidad_en = timezone.now()
    conversacion.save(update_fields=["aviso_privacidad_en"])


# --------------------------------------------------------------------------- #
#  Fase 5 — límite de mensajes por ventana (protege del abuso y del gasto de IA)
# --------------------------------------------------------------------------- #
def limites_config() -> dict:
    return getattr(settings, "WHATSAPP_LIMITES", {}) or {}


def _registrar_mensaje_para_limite(conversacion: Conversacion) -> bool:
    """Cuenta este mensaje en la ventana actual (se reinicia si ya pasó el
    tiempo configurado). Devuelve True si con este mensaje se superó el límite."""
    cfg = limites_config()
    ventana_minutos = cfg.get("VENTANA_MINUTOS", 10)
    limite = cfg.get("MENSAJES_POR_VENTANA", 20)
    ahora = timezone.now()

    ventana_vencida = (
        not conversacion.ventana_iniciada_en
        or (ahora - conversacion.ventana_iniciada_en) > timedelta(minutes=ventana_minutos)
    )
    if ventana_vencida:
        conversacion.ventana_iniciada_en = ahora
        conversacion.mensajes_en_ventana = 0
        conversacion.aviso_limite_enviado = False

    conversacion.mensajes_en_ventana += 1
    conversacion.save(
        update_fields=["ventana_iniciada_en", "mensajes_en_ventana", "aviso_limite_enviado"]
    )
    return conversacion.mensajes_en_ventana > limite


def _avisar_limite(conversacion: Conversacion) -> str:
    """Solo se avisa una vez por ventana; los mensajes de más se ignoran en
    silencio hasta que la ventana se reinicie."""
    if conversacion.aviso_limite_enviado:
        return "nada"
    encolar_envio(numero=conversacion.numero, texto=respuestas.texto_limite_mensajes())
    conversacion.aviso_limite_enviado = True
    conversacion.save(update_fields=["aviso_limite_enviado"])
    return "respuesta"


# --------------------------------------------------------------------------- #
#  Fase 5 — imagen del cliente (normalmente, un comprobante de pago)
# --------------------------------------------------------------------------- #
TEXTO_COMPROBANTE_IMAGEN = "[Comprobante enviado como imagen]"
TEXTO_COMPROBANTE_ARCHIVO = "[Comprobante enviado como archivo]"


def _procesar_imagen_entrante(*, conversacion: Conversacion, evento: EventoWhatsApp) -> str:
    """Con la IA encendida, el comprobante ya viene leído (ver
    `_leer_comprobante_si_es_adjunto`, 27 nov: con Haiku 5.5 cuesta ~$1 peso
    por imagen): el valor y el medio quedan prellenados. Una persona SIEMPRE lo
    revisa en el chat y lo verifica.

    Si el cliente tiene un pedido con saldo, la imagen casi siempre es el
    comprobante: queda además como pago reportado (con el valor leído, si se
    pudo; si no, lo escribe quien verifica) para que aparezca en «Pagos reportados». Si ya hay uno pendiente
    de imagen para ese pedido, no se repite: solo se avisa de la imagen nueva.

    Algunos clientes mandan el comprobante como archivo (PDF): se trata igual."""
    es_archivo = evento.tipo_mensaje == EventoWhatsApp.TipoMensaje.DOCUMENT
    adjunto = "archivo" if es_archivo else "imagen"
    lectura = _lectura_del_comprobante(conversacion, evento)
    leido = _datos_leidos_del_comprobante(lectura)
    # Pidió y pagó, pero el pedido sigue sin confirmar: lo que falta es su «sí».
    borrador = obtener_borrador_abierto(conversacion)
    if borrador is not None and borrador.items and _pago_sin_confirmar(borrador):
        numero, nombre = conversacion.numero, conversacion.etiqueta
        transaction.on_commit(
            lambda: notificar_imagen_whatsapp(numero=numero, nombre=nombre, adjunto=adjunto)
        )
        return _pedir_que_confirme(conversacion=conversacion, borrador=borrador)

    pedido = _pedido_con_saldo(conversacion)
    # La IA vio que no es un comprobante (foto de la comida, de otra cosa): no es
    # un pago. Una persona la revisa igual, como cualquier imagen.
    if lectura and lectura.get("intencion") == "otro":
        return _imagen_para_revisar(conversacion, adjunto=adjunto)
    if pedido is None or PagoReportado.objects.filter(
        pedido_id=pedido.pk,
        estado=PagoReportado.Estado.PENDIENTE,
        mensaje_cliente__in=[TEXTO_COMPROBANTE_IMAGEN, TEXTO_COMPROBANTE_ARCHIVO],
    ).exists():
        return _imagen_para_revisar(conversacion, adjunto=adjunto)

    pago_reportado = PagoReportado.objects.create(
        conversacion=conversacion,
        cliente_id=conversacion.cliente_id,
        pedido_id=pedido.pk,
        metodo_pago_id=pedido.metodo_pago_id,
        mensaje_cliente=TEXTO_COMPROBANTE_ARCHIVO if es_archivo else TEXTO_COMPROBANTE_IMAGEN,
        **leido,
    )
    transaction.on_commit(lambda: notificar_pago_reportado(pago_reportado))
    encolar_envio(
        numero=conversacion.numero,
        texto=respuestas.texto_comprobante_imagen_recibido(pedido, adjunto=adjunto),
    )
    _resetear_confianza(conversacion)
    return "respuesta"


CLAVE_COMPROBANTE_IA = "comprobante_ia"
TAMANO_MAX_COMPROBANTE_BYTES = 5 * 1024 * 1024  # límite de la API para una imagen
_MIMES_COMPROBANTE = {"image/jpeg", "image/png", "image/webp", "image/gif", "application/pdf"}


def lectura_comprobante_habilitada() -> bool:
    return ia.ia_habilitada() and bool(ia.config_ia().get("COMPROBANTES"))


def _leer_comprobante_si_es_adjunto(evento: EventoWhatsApp) -> None:
    """La IA lee el valor y el medio del comprobante (imagen o PDF) y lo deja en
    `evento.payload["comprobante_ia"]`; `_procesar_imagen_entrante` lo usa para
    prellenar «Pagos reportados». Nunca registra el pago: una persona verifica.

    Corre FUERA de la transacción de `procesar_evento` (como las notas de voz):
    la llamada tarda unos segundos. Si falla, se guarda el error y la imagen sigue
    el camino de siempre (una persona escribe el valor)."""
    from . import waha_api

    tipos = (EventoWhatsApp.TipoMensaje.IMAGE, EventoWhatsApp.TipoMensaje.DOCUMENT)
    payload = evento.payload or {}
    media = payload.get("media") or {}
    if (evento.tipo_mensaje not in tipos or CLAVE_COMPROBANTE_IA in payload
            or not media.get("url") or not lectura_comprobante_habilitada()):
        return
    try:
        contenido, mime = waha_api.descargar_media(media["url"])
        mime = (mime or media.get("mimetype") or "").split(";")[0].strip().lower()
        if mime == "image/jpg":
            mime = "image/jpeg"
        if mime not in _MIMES_COMPROBANTE:
            raise ia.IAError(f"Tipo de archivo que no se lee: {mime or 'desconocido'}")
        if len(contenido) > TAMANO_MAX_COMPROBANTE_BYTES:
            raise ia.IAError("Archivo demasiado grande para leerlo.")
        lectura = ia.interpretar_imagen(imagen_bytes=contenido, mime_type=mime)
    except (waha_api.EnvioRechazado, ia.IAError) as exc:
        logger.warning("No se pudo leer el comprobante de %s: %s", evento.numero, exc)
        lectura = {"error": str(exc)[:500]}
    evento.payload = {**payload, CLAVE_COMPROBANTE_IA: lectura}
    evento.save(update_fields=["payload"])


def _lectura_del_comprobante(conversacion: Conversacion, evento: EventoWhatsApp) -> dict | None:
    """Lo que la IA leyó del comprobante (ya guardado en el evento), registrado en
    la bitácora de llamadas para que cuente en Métricas. None si no se leyó."""
    lectura = (evento.payload or {}).get(CLAVE_COMPROBANTE_IA)
    if not lectura:
        return None
    if lectura.get("error"):
        _registrar_llamada_ia(conversacion=conversacion, texto="[comprobante]", exito=False,
                              error=lectura["error"])
        return None
    _registrar_llamada_ia(conversacion=conversacion, texto="[comprobante]", datos=lectura)
    return lectura


def _datos_leidos_del_comprobante(lectura: dict | None) -> dict:
    """Valor y medio que se ven en el comprobante, para el pago reportado."""
    if not lectura or lectura.get("intencion") != "reporte_pago":
        return {}
    datos = {}
    try:
        valor = Decimal(str(lectura.get("pago_valor")))
    except (ArithmeticError, ValueError, TypeError):
        valor = None
    if valor is not None and valor > 0:
        datos["valor"] = valor.quantize(Decimal("1"))
    partes = [(lectura.get("pago_metodo") or "").strip().capitalize(),
              f"ref. {lectura['pago_referencia'].strip()}" if (lectura.get("pago_referencia") or "").strip() else ""]
    texto = " · ".join(p for p in partes if p)
    if texto:
        datos["metodo_texto"] = f"{texto} (leído)"[:60]
    return datos


def _pedido_con_saldo(conversacion: Conversacion) -> Pedido | None:
    """El último pedido (no cancelado) del cliente, si todavía debe algo."""
    if not conversacion.cliente_id:
        return None
    pedido = (
        Pedido.objects.filter(cliente_id=conversacion.cliente_id)
        .exclude(estado=Pedido.Estado.CANCELADO)
        .order_by("-fecha")
        .first()
    )
    if pedido and saldo_pedido(pedido) > 0:
        return pedido
    return None


def _paga_antes_de_recibir(borrador: BorradorPedido) -> bool:
    """Todo menos efectivo. Si aún no eligió el medio, un comprobante también cuenta."""
    metodo = dict(metodos_pago_bot()).get(borrador.metodo_pago_id, "")
    return not respuestas.es_efectivo(metodo)


def _pago_sin_confirmar(borrador: BorradorPedido) -> bool:
    """¿Mandó comprobante o dijo que ya pagó desde que empezó este pedido?"""
    conversacion = borrador.conversacion
    desde = borrador.creado_en
    reporto = _envio_comprobante_desde(conversacion.numero, desde) or PagoReportado.objects.filter(
        conversacion=conversacion, pedido_id__isnull=True,
        estado=PagoReportado.Estado.PENDIENTE, creado_en__gte=desde,
    ).exists()
    return reporto and _paga_antes_de_recibir(borrador)


def _pedir_que_confirme(*, conversacion: Conversacion, borrador: BorradorPedido) -> str:
    """Con el resumen ya enviado basta pedirle el sí; si falta otro dato, se le pregunta."""
    if borrador.estado != BorradorPedido.Estado.ESPERANDO_CONFIRMACION:
        return _siguiente_paso_pedido(
            conversacion=conversacion, borrador=borrador,
            prefijo=respuestas.texto_pago_con_pedido_a_medias() + "\n\n",
        )
    borrador.save(update_fields=["actualizado_en"])  # el recordatorio cuenta desde aquí
    encolar_envio(numero=conversacion.numero, texto=respuestas.texto_pago_sin_confirmar())
    _resetear_confianza(conversacion)
    return "respuesta"


def _traer_pago_previo(borrador: BorradorPedido, pedido: Pedido) -> None:
    """Lo que pagó antes de confirmar queda en «Pagos reportados» con su pedido."""
    conversacion = borrador.conversacion
    desde = borrador.creado_en
    enlazados = PagoReportado.objects.filter(
        conversacion=conversacion, pedido_id__isnull=True,
        estado=PagoReportado.Estado.PENDIENTE, creado_en__gte=desde,
    ).update(pedido_id=pedido.pk, cliente_id=borrador.cliente_id)
    if enlazados or not _envio_comprobante_desde(conversacion.numero, desde):
        return
    if not _paga_antes_de_recibir(borrador):
        return
    pago_reportado = PagoReportado.objects.create(
        conversacion=conversacion,
        cliente_id=borrador.cliente_id,
        pedido_id=pedido.pk,
        metodo_pago_id=borrador.metodo_pago_id,
        mensaje_cliente=TEXTO_COMPROBANTE_IMAGEN,
    )
    transaction.on_commit(lambda: notificar_pago_reportado(pago_reportado))


def _pedido_con_comprobante(*, conversacion: Conversacion, evento: EventoWhatsApp) -> str:
    """Caso real (1 dic): el comprobante de Nequi con el pedido escrito debajo («Menú 1
    y 2 helados»). El texto de la imagen no se leía y el cliente tuvo que volver a
    pedir. Ahora el texto se lee como pedido, con el medio que se ve en el comprobante,
    y el pago queda reportado para ese pedido. Si el valor cubre el total, el pedido se
    confirma solo (ver `_pago_que_cubre`). Vacío si no aplica: sigue el camino de una
    imagen cualquiera."""
    leyenda = (evento.texto or "").strip()
    if (not leyenda or not ia.ia_habilitada() or obtener_borrador_abierto(conversacion) is not None
            or intenciones.describe_un_pago(leyenda)  # «Pago de 2 empanadas»: paga lo que ya pidió
            or not (intenciones.menciona_cantidad(leyenda) or _menciona_producto(leyenda))):
        return ""
    guardada = (evento.payload or {}).get(CLAVE_COMPROBANTE_IA) or {}
    if guardada.get("error") or not _datos_leidos_del_comprobante(guardada).get("valor"):
        return ""
    lectura = _lectura_del_comprobante(conversacion, evento)
    es_archivo = evento.tipo_mensaje == EventoWhatsApp.TipoMensaje.DOCUMENT
    pago_reportado = PagoReportado.objects.create(
        conversacion=conversacion,
        cliente_id=conversacion.cliente_id,
        mensaje_cliente=TEXTO_COMPROBANTE_ARCHIVO if es_archivo else TEXTO_COMPROBANTE_IMAGEN,
        **_datos_leidos_del_comprobante(lectura),
    )
    transaction.on_commit(lambda: notificar_pago_reportado(pago_reportado))
    metodo = (lectura.get("pago_metodo") or "").strip()
    texto = leyenda + (f"\nPago por {metodo}" if metodo else "")
    accion = _responder_automatico(conversacion=conversacion, texto=texto)
    # Si el pedido quedó esperando un dato, el pago cuenta desde ahora para ese pedido
    # (`_traer_pago_previo` y `_pago_sin_confirmar` miran desde que empezó el borrador).
    PagoReportado.objects.filter(pk=pago_reportado.pk, pedido_id__isnull=True).update(creado_en=timezone.now())
    return accion


# El comprobante pudo llegar un momento antes de que empezara el pedido (va en el mismo envío).
MINUTOS_COMPROBANTE_ANTES_DEL_PEDIDO = 2


def _pago_que_cubre(borrador: BorradorPedido) -> PagoReportado | None:
    """El comprobante (leído por la IA) que mandó para ESTE pedido antes de confirmarlo,
    si su valor es exactamente el total y no paga en efectivo. Con eso el pedido no
    necesita su «sí»: ya dijo qué quería y lo pagó."""
    if not _paga_antes_de_recibir(borrador) or not borrador.total:
        return None
    return (
        PagoReportado.objects.filter(
            conversacion=borrador.conversacion, pedido_id__isnull=True,
            estado=PagoReportado.Estado.PENDIENTE, valor=borrador.total,
            mensaje_cliente__in=[TEXTO_COMPROBANTE_IMAGEN, TEXTO_COMPROBANTE_ARCHIVO],
            creado_en__gte=borrador.creado_en - timedelta(minutes=MINUTOS_COMPROBANTE_ANTES_DEL_PEDIDO),
        ).order_by("-creado_en").first()
    )


def _confirmar_pedido_pagado(*, conversacion: Conversacion, borrador: BorradorPedido,
                             pago: PagoReportado, prefijo: str = "") -> str | None:
    """Crea el pedido sin pedir el «sí» y le manda el resumen con «ya quedó confirmado»,
    para que corrija si algo quedó mal. El pago lo sigue verificando una persona.
    None si no se pudo crear (sigue el resumen de siempre)."""
    try:
        pedido = confirmar_borrador(borrador=borrador)
    except ValidationError:
        return None
    PagoReportado.objects.filter(pk=pago.pk).update(
        pedido_id=pedido.pk, cliente_id=borrador.cliente_id,
        metodo_pago_id=pago.metodo_pago_id or borrador.metodo_pago_id,
    )
    _cambiar_estado_conversacion(conversacion, Conversacion.Estado.BOT_ACTIVO)
    metodos = metodos_pago_bot()
    resumen = respuestas.texto_resumen_pedido(
        borrador, metodo_pago=dict(metodos).get(borrador.metodo_pago_id, ""),
        entrega=entrega_del_borrador(borrador), destino=destino_del_borrador(borrador),
    )
    encolar_envio(
        numero=conversacion.numero,
        texto=prefijo + respuestas.texto_pedido_pagado_confirmado(resumen, pedido),
    )
    _resetear_confianza(conversacion)
    return "respuesta"


def _imagen_para_revisar(conversacion: Conversacion, *, adjunto: str = "imagen") -> str:
    """La imagen no quedó como pago reportado: una persona la revisa. No cuenta
    como mensaje no entendido (ya hay alguien avisado)."""
    numero, nombre = conversacion.numero, conversacion.etiqueta
    transaction.on_commit(
        lambda: notificar_imagen_whatsapp(numero=numero, nombre=nombre, adjunto=adjunto)
    )
    encolar_envio(numero=numero, texto=respuestas.texto_imagen_recibida(adjunto=adjunto))
    return "respuesta"


# --------------------------------------------------------------------------- #
#  Notas de voz — Whisper local (ver transcripcion.py)
# --------------------------------------------------------------------------- #
AUDIO_NO_ENTENDIDO = "no_entendido"
AUDIO_MUY_LARGO = "muy_largo"
TAMANO_MAX_AUDIO_BYTES = 5 * 1024 * 1024  # 2 min de nota de voz pesan ~0,5 MB


def _transcribir_si_es_audio(evento: EventoWhatsApp) -> str:
    """Si el evento es una nota de voz, la transcribe y deja el texto en
    `evento.texto` (y en la bandeja, para que quien atiende lo vea).

    Corre FUERA de la transacción de `procesar_evento`: transcribir toma unos
    segundos y no debe tener la base de datos esperando. Devuelve "" si no es
    audio, ya está transcrito o la función está apagada; si no se pudo,
    `AUDIO_NO_ENTENDIDO` o `AUDIO_MUY_LARGO`."""
    from . import waha_api

    if evento.tipo_mensaje != EventoWhatsApp.TipoMensaje.AUDIO or evento.texto:
        return ""
    media_url = ((evento.payload or {}).get("media") or {}).get("url")
    if not (transcripcion.audio_habilitado() and media_url):
        return ""

    try:
        contenido, _ = waha_api.descargar_media(media_url)
        if len(contenido) > TAMANO_MAX_AUDIO_BYTES:
            return AUDIO_MUY_LARGO
        resultado = transcripcion.transcribir(contenido, pista=_pista_transcripcion())
    except (waha_api.EnvioRechazado, transcripcion.TranscripcionError) as exc:
        logger.warning("No se pudo transcribir el audio de %s: %s", evento.numero, exc)
        return AUDIO_NO_ENTENDIDO

    if resultado.muy_largo:
        return AUDIO_MUY_LARGO
    if not resultado.confiable:
        logger.info("Audio de %s poco claro: %r", evento.numero, resultado.texto)
        return AUDIO_NO_ENTENDIDO

    evento.texto = resultado.texto
    evento.save(update_fields=["texto"])
    if evento.mensaje_id:
        MensajeWhatsApp.objects.filter(pk=evento.mensaje_id).update(
            mensaje=f"🎤 Nota de voz: «{resultado.texto}»"
        )
    return ""


# Palabras que casi siempre aparecen en un pedido por voz. Whisper escribe
# mejor lo que espera oír («arveja», no «arbeja»; «Daviplata», no «da vi plata»).
_VOCABULARIO_PEDIDOS = (
    "almuerzo, menú, sopa, fruta, bandeja, principio, arveja, frijol, ensalada, arroz, "
    "huevo, jugo, porción, apartamento, torre, domicilio, Nequi, Daviplata, efectivo, "
    "transferencia, sin, con, cambiar por"
)


def _pista_transcripcion() -> str:
    """Lo que se puede pedir AHORA (nombres del catálogo y lo que trae el
    menú de hoy) + el vocabulario de siempre. Antes eran 80 productos al
    azar, que ocupaban la pista sin ayudar con el menú del día."""
    try:
        nombres = [c["nombre"] for c in catalogo_vigente()]
        _, menu_dia = contenido_vigente()
        if menu_dia is not None:
            nombres += [b["texto"] for b in menu_dia.bloques() if b.get("texto")]
    except Exception:  # noqa: BLE001 — la pista ayuda, pero no es indispensable
        logger.exception("No se pudo armar la pista de transcripción")
        nombres = []
    menu = ", ".join(dict.fromkeys(n.strip() for n in nombres if n and n.strip()))
    # El vocabulario va primero: si la pista se recorta, no se pierde.
    return f"Pedido a domicilio: {_VOCABULARIO_PEDIDOS}. Hoy: {menu}."


# --------------------------------------------------------------------------- #
#  Fase 5 — watchdog: libera pedidos que el cliente dejó a medias
# --------------------------------------------------------------------------- #
ESTADOS_BORRADOR_ABIERTO = (
    BorradorPedido.Estado.ARMANDO,
    BorradorPedido.Estado.ESPERANDO_APARTAMENTO,
    BorradorPedido.Estado.ESPERANDO_SALSAS,
    BorradorPedido.Estado.ESPERANDO_SABORES,
    BorradorPedido.Estado.ESPERANDO_METODO_PAGO,
    BorradorPedido.Estado.ESPERANDO_CONFIRMACION,
)


def _ya_se_le_recordo(borrador: BorradorPedido) -> bool:
    """Un solo recordatorio por pedido: insistir arriesga el número oficial."""
    return Envio.objects.filter(
        numero=borrador.conversacion.numero,
        texto__startswith=respuestas.ENCABEZADO_SEGUIR_PEDIDO,
        creado_en__gte=borrador.creado_en,
    ).exists()


def _se_puede_recordar(borrador: BorradorPedido, *, vigentes: set, limite) -> bool:
    conversacion = borrador.conversacion
    if conversacion.estado not in (*ESTADOS_ARMANDO_PEDIDO, Conversacion.Estado.BOT_ACTIVO):
        return False  # lo atiende una persona o está en otra cosa
    # Lo que pidió ya no se vende a esta hora: no se le invita a seguir.
    if not borrador.items or any(it.get("producto_id") not in vigentes for it in borrador.items):
        return False
    # Escribió hace poco, o hay mensajes suyos en espera de procesar.
    if conversacion.ultimo_mensaje_en and conversacion.ultimo_mensaje_en >= limite:
        return False
    if EventoWhatsApp.objects.filter(numero=conversacion.numero, procesado=False).exists():
        return False
    return not _ya_se_le_recordo(borrador)


def recordar_borradores_estancados(*, minutos: int = 5) -> int:
    """A los `minutos` sin respuesta, le pregunta al cliente si sigue con el pedido
    que dejó a medias, junto con lo que le falta responder. Guardar el borrador le
    da otro plazo completo antes de `expirar_borradores_estancados`.

    Se llama desde el watchdog de `wa_worker`. Devuelve cuántos recordó."""
    ahora = timezone.now()
    if not _en_horario_de_recordar(ahora):
        return 0
    limite = ahora - timedelta(minutes=minutos)
    estancados = list(
        BorradorPedido.objects.filter(
            estado__in=ESTADOS_BORRADOR_ABIERTO, actualizado_en__lt=limite,
        ).select_related("conversacion")
    )
    if not estancados:
        return 0

    vigentes = {c["producto_id"] for c in catalogo_vigente(momento=ahora)}
    recordados = 0
    for borrador in estancados:
        if not _se_puede_recordar(borrador, vigentes=vigentes, limite=limite):
            continue
        con_detalle = borrador.estado != BorradorPedido.Estado.ESPERANDO_CONFIRMACION
        with transaction.atomic():
            _siguiente_paso_pedido(
                conversacion=borrador.conversacion, borrador=borrador,
                prefijo=respuestas.texto_seguir_pedido(
                    borrador.items, con_detalle=con_detalle,
                    pago_recibido=_pago_sin_confirmar(borrador),
                ),
            )
        recordados += 1
    return recordados


def _responder_si_retoma_pedido(*, conversacion: Conversacion, texto: str) -> str:
    """Responde «sí» o «no» a «¿seguimos con tu pedido?». «Sí» le repite lo que
    falta y «no» cancela. Vacío si no aplica y sigue el camino normal: un dato
    («Nequi») se lee en su paso, y al confirmar el «sí» ya es sobre el resumen."""
    if conversacion.estado == Conversacion.Estado.ESPERANDO_CONFIRMACION:
        return ""
    borrador = obtener_borrador_abierto(conversacion)
    if borrador is None or not _ya_se_le_recordo(borrador):
        return ""
    if intenciones.quiere_seguir(texto):
        return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador)
    # En las salsas, «no» significa «sin salsas».
    if (conversacion.estado != Conversacion.Estado.PIDIENDO_SALSAS
            and intenciones.detectar_confirmacion(texto) == "no"):
        cancelar_borrador(borrador=borrador)
        _cambiar_estado_conversacion(conversacion, Conversacion.Estado.BOT_ACTIVO)
        encolar_envio(numero=conversacion.numero, texto=_texto_borrador_descartado(borrador))
        _resetear_confianza(conversacion)
        return "respuesta"
    return ""


def expirar_borradores_estancados(*, minutos: int = 30) -> int:
    """Un borrador (pidiendo apartamento o esperando confirmación) sin
    actividad por `minutos` se cancela y la conversación vuelve a
    `bot_activo` — así el cliente puede empezar de cero cuando quiera, en vez
    de quedar la conversación esperando algo que quizás nunca llegue. Solo se
    le avisa si ya había elegido medio de pago.

    Se llama desde `wa_worker` cada cierto tiempo (no en cada pasada: no hace
    falta revisar esto cada 2 segundos). Devuelve cuántos se liberaron."""
    limite = timezone.now() - timedelta(minutes=minutos)
    estancados = list(
        BorradorPedido.objects.filter(
            estado__in=ESTADOS_BORRADOR_ABIERTO, actualizado_en__lt=limite,
        ).select_related("conversacion")
    )

    for borrador in estancados:
        modifica = pedido_que_modifica(borrador)
        pagado = not modifica and _pago_sin_confirmar(borrador)
        cancelar_borrador(borrador=borrador)
        conversacion = borrador.conversacion
        if conversacion.estado in ESTADOS_ARMANDO_PEDIDO and modifica:
            # Un cambio sin confirmar: el pedido que ya tenía sigue igual.
            _cambiar_estado_conversacion(conversacion, Conversacion.Estado.BOT_ACTIVO)
            encolar_envio(numero=conversacion.numero, texto=respuestas.texto_modificacion_expirada())
            continue
        if conversacion.estado in ESTADOS_ARMANDO_PEDIDO:
            # Ya pagó: su pedido no se puede perder en silencio.
            if pagado:
                lista = ", ".join(
                    f"{it.get('cantidad', 1)} × {it.get('nombre', '')}" for it in borrador.items
                )
                traspasar_a_humano(
                    conversacion=conversacion,
                    motivo=f"Pagó pero no confirmó el pedido: {lista}. Hay que revisar el pago y tomarlo a mano.",
                )
                continue
            _cambiar_estado_conversacion(conversacion, Conversacion.Estado.BOT_ACTIVO)
            # Si ni siquiera dijo cómo paga, se libera sin escribirle.
            if borrador.metodo_pago_id:
                encolar_envio(numero=conversacion.numero, texto=respuestas.texto_pedido_expirado())

    return len(estancados)


# Medios en los que el cliente paga antes y debe mandar foto del comprobante
# (se compara por nombre, sin tildes ni mayúsculas). Efectivo no cuenta.
METODOS_CON_COMPROBANTE = ("nequi", "daviplata", "transferencia")
HORAS_MAX_RECORDATORIO = 12  # no recordar pedidos viejos (p. ej. al desplegar)
# Se repite cada 15 min, con tope para no arriesgar el número oficial (WhatsApp
# bloquea por insistir) y nunca de noche.
MINUTOS_ENTRE_RECORDATORIOS = 15
MAX_RECORDATORIOS_COMPROBANTE = 8
HORA_INICIO_RECORDATORIOS = 7
HORA_FIN_RECORDATORIOS = 22
# El comprobante va hasta más tarde: si no, el último pedido de la noche (se recuerda
# a los 15 minutos) se quedaba sin recordatorio hasta el día siguiente.
HORA_FIN_RECORDATORIO_COMPROBANTE = 23


def _en_horario_de_recordar(ahora, *, hora_fin: int = HORA_FIN_RECORDATORIOS) -> bool:
    return HORA_INICIO_RECORDATORIOS <= ahora.hour < hora_fin


def recordar_comprobantes_pendientes(*, minutos: int = 15) -> int:
    """A los `minutos` de confirmar un pedido pagado por Nequi, Daviplata o
    transferencia, si el cliente no ha mandado ninguna imagen (ni documento)
    y el pedido aún tiene saldo, el bot le pide el comprobante. Lo repite cada
    `MINUTOS_ENTRE_RECORDATORIOS` hasta que llegue la imagen o se pague, con
    tope de `MAX_RECORDATORIOS_COMPROBANTE`; aunque haya escrito «ya pagué» (la
    dueña quiere la foto) y aunque una persona tenga la conversación tomada.
    También para los pedidos tomados a mano de clientes con número registrado
    (`_recordar_comprobantes_manuales`).

    Se llama desde el watchdog de `wa_worker`. Devuelve cuántos recordó."""
    ahora = timezone.now()
    if not _en_horario_de_recordar(ahora, hora_fin=HORA_FIN_RECORDATORIO_COMPROBANTE):
        return 0
    desde = ahora - timedelta(hours=HORAS_MAX_RECORDATORIO)
    hasta = ahora - timedelta(minutes=minutos)
    metodos = {
        pk: nombre
        for pk, nombre in MetodoPago.objects.values_list("id", "nombre")
        if any(m in _normalizar_texto(nombre) for m in METODOS_CON_COMPROBANTE)
    }
    if not metodos:
        return 0

    candidatos = BorradorPedido.objects.filter(
        estado=BorradorPedido.Estado.CONFIRMADO,
        pedido_id__isnull=False,
        metodo_pago_id__isnull=False,
        actualizado_en__lte=hasta,
        actualizado_en__gte=desde,
    ).filter(
        Q(recordatorio_comprobante_en__isnull=True)
        | Q(recordatorio_comprobante_en__lte=ahora - timedelta(minutes=MINUTOS_ENTRE_RECORDATORIOS))
    ).select_related("conversacion")
    enviados = 0
    for borrador in candidatos:
        if borrador.metodo_pago_id not in metodos:
            continue
        # Se marca aunque no se envíe: se vuelve a evaluar en el siguiente turno.
        BorradorPedido.objects.filter(pk=borrador.pk).update(recordatorio_comprobante_en=ahora)

        conversacion = borrador.conversacion
        pedido = Pedido.objects.filter(pk=borrador.pedido_id).first()
        if (
            pedido is None
            # Cambió el medio después («mejor en efectivo»): manda el del pedido.
            or getattr(pedido, "metodo_pago_id", borrador.metodo_pago_id) != borrador.metodo_pago_id
            or not _debe_pedir_comprobante(pedido)
            # Desde que empezó el pedido: pudo pagar antes de confirmar.
            or _envio_comprobante_desde(conversacion.numero, borrador.creado_en)
            or _dijo_que_pago_en_efectivo(pedido, desde=borrador.creado_en)
            or not _toca_recordar_comprobante(conversacion.numero, pedido.fecha, ahora)
        ):
            continue
        encolar_envio(
            numero=conversacion.numero,
            texto=respuestas.texto_recordatorio_comprobante(
                pedido, metodos[borrador.metodo_pago_id]
            ),
        )
        enviados += 1
    return enviados + _recordar_comprobantes_manuales(metodos, desde=desde, hasta=hasta)


def _dijo_que_pago_en_efectivo(pedido, *, desde) -> bool:
    """«Pagué en efectivo» (29 nov): no hay foto que mandar. Se le siguió pidiendo
    el comprobante de Nequi dos veces más. Una persona verifica ese pago."""
    filtro = Q(pedido_id=getattr(pedido, "pk", None))
    if getattr(pedido, "cliente_id", None):
        filtro |= Q(cliente_id=pedido.cliente_id, pedido_id__isnull=True)
    return PagoReportado.objects.filter(
        filtro, creado_en__gte=desde, metodo_texto__icontains="efectivo",
    ).exists()


def _toca_recordar_comprobante(numero: str, desde, ahora) -> bool:
    """Los recordatorios ya enviados están en la cola de salida: de ahí sale
    cuántos van y cuándo fue el último (sirve también sin borrador). Se cuentan
    los enviados a ese número desde `desde` (cuando se hizo el pedido): el texto
    ya no dice qué pedido es. Con dos pedidos el mismo día comparten el tope, así
    que el cliente recibe menos mensajes, nunca más."""
    ya_enviados = Envio.objects.filter(
        numero=numero, creado_en__gte=desde, texto__contains=respuestas.MARCA_RECORDATORIO_COMPROBANTE,
    )
    if ya_enviados.count() >= MAX_RECORDATORIOS_COMPROBANTE:
        return False
    ultimo = ya_enviados.order_by("-creado_en").values_list("creado_en", flat=True).first()
    return ultimo is None or ultimo <= ahora - timedelta(minutes=MINUTOS_ENTRE_RECORDATORIOS)


def _debe_pedir_comprobante(pedido) -> bool:
    """El pedido sigue vivo, le falta plata y no se pasó a la cuenta. En un pago
    dividido, lo que queda en efectivo no lleva comprobante."""
    en_efectivo = sum(
        valor for nombre, valor in leer_pago_dividido(getattr(pedido, "observaciones", "")) or []
        if es_metodo_efectivo(nombre)
    )
    return (
        pedido.estado != Pedido.Estado.CANCELADO
        and saldo_pedido(pedido) > en_efectivo
        and not tiene_conversion_a_cuenta(pedido)
    )


def _pedidos_manuales_por_recordar(ids_metodos, *, desde, hasta):
    """Pedidos tomados a mano (sin borrador del bot) entre `desde` y `hasta`,
    con cliente y acordados por un medio que deja comprobante."""
    del_bot = BorradorPedido.objects.filter(
        estado=BorradorPedido.Estado.CONFIRMADO, pedido_id__isnull=False
    ).values("pedido_id")
    return list(
        Pedido.objects.filter(
            fecha__gte=desde, fecha__lte=hasta,
            metodo_pago_id__in=list(ids_metodos), cliente_id__isnull=False,
        )
        .exclude(estado=Pedido.Estado.CANCELADO)
        .exclude(pk__in=del_bot)
        .select_related("cliente")
    )


def _recordar_comprobantes_manuales(metodos, *, desde, hasta) -> int:
    """Mismo recordatorio para los pedidos hechos en la app (presencial, por
    llamada…) si el cliente tiene número de WhatsApp. No hay borrador donde
    marcarlo: el propio mensaje en la cola dice cuándo se pidió la última vez."""
    ahora = timezone.now()
    enviados = 0
    for pedido in _pedidos_manuales_por_recordar(metodos, desde=desde, hasta=hasta):
        numero = numero_whatsapp_cliente(pedido.cliente)
        if (
            not numero
            or not _toca_recordar_comprobante(numero, pedido.fecha, ahora)
            or not _debe_pedir_comprobante(pedido)
            or _envio_comprobante_desde(numero, pedido.fecha)
        ):
            continue
        encolar_envio(
            numero=numero,
            texto=respuestas.texto_recordatorio_comprobante(pedido, metodos[pedido.metodo_pago_id]),
        )
        enviados += 1
    return enviados


def reactivar_conversaciones_olvidadas(*, horas: int = 2) -> int:
    """Una conversación en espera de una persona sin actividad (ni del cliente
    ni del personal) por `horas` vuelve al bot: así nadie queda sin respuesta
    porque se olvidó pulsar «Reactivar bot». No se le avisa al cliente.

    Se llama desde el watchdog de `wa_worker`. Devuelve cuántas reactivó."""
    limite = timezone.now() - timedelta(hours=horas)
    en_espera = Conversacion.objects.filter(
        estado=Conversacion.Estado.ESPERA_HUMANO, actualizada_en__lt=limite
    )
    reactivadas = 0
    for conversacion in en_espera:
        hubo_mensajes = MensajeWhatsApp.objects.filter(
            numero_telefono=conversacion.numero, fecha__gte=limite
        ).exists()
        if hubo_mensajes:
            continue
        reactivar_bot(conversacion=conversacion)
        reactivadas += 1
    return reactivadas


def _envio_comprobante_desde(numero: str, desde) -> bool:
    """¿El cliente mandó una imagen o documento después de `desde`?"""
    return EventoWhatsApp.objects.filter(
        numero=numero,
        tipo_mensaje__in=[EventoWhatsApp.TipoMensaje.IMAGE, EventoWhatsApp.TipoMensaje.DOCUMENT],
        recibido_en__gte=desde,
    ).exists()


def _cambiar_estado_conversacion(conversacion: Conversacion, estado: str) -> None:
    conversacion.estado = estado
    conversacion.save(update_fields=["estado", "actualizada_en"])


# --------------------------------------------------------------------------- #
#  Respuestas automáticas simples (Fase 3, sin IA) + intérprete de IA (Fase 4)
# --------------------------------------------------------------------------- #
def _responder_billete_tras_confirmar(*, conversacion: Conversacion, texto: str) -> bool:
    """«Pago con 20 mil» después de confirmar: va a la nota de su pedido de hoy
    si es en efectivo, aún no lo paga y no ha dicho el billete. Por eso un monto
    solo («20 mil») aquí no se confunde con otra cosa. True si respondió."""
    billete = intenciones.detectar_billete(texto) or intenciones.detectar_monto_suelto(texto)
    if (billete is None or not conversacion.cliente_id or not intenciones.solo_habla_del_billete(texto)
            or obtener_borrador_abierto(conversacion)):
        return False
    pedido = pedido_del_dia(cliente_id=conversacion.cliente_id)
    if (pedido is None or pedido.estado not in ESTADOS_PARA_ANOTAR_BILLETE
            or not pedido.metodo_pago or not respuestas.es_efectivo(pedido.metodo_pago.nombre)
            or saldo_pedido(pedido) <= 0):
        return False
    # «Mejor con 50» cambia el que ya dijo; un monto solo no, puede ser otra cosa.
    if billete_de_pedido(pedido) and intenciones.detectar_billete(texto) is None:
        return False
    if billete >= pedido.total:
        anotar_billete_pedido(pedido, billete)
    encolar_envio(numero=conversacion.numero, texto=respuestas.texto_billete_anotado(pedido, billete))
    _resetear_confianza(conversacion)
    return True


def _responder_pago_dividido(*, conversacion: Conversacion, texto: str) -> bool:
    """«Le puedo enviar 17 mil y aquí le doy los mil»: va a su pedido en curso o, si ya
    confirmó, al de hoy si aún no está pagado. True si respondió."""
    if not intenciones.podria_ser_pago_dividido(texto):
        return False
    metodos = metodos_pago_bot()
    partes = intenciones.detectar_pago_dividido(texto, metodos, solo_pago=True)
    if partes is None:
        return False
    borrador = obtener_borrador_abierto(conversacion)
    if borrador is not None and borrador.items:
        return _seguir_tras_pago_dividido(conversacion, borrador, _intentar_pago_dividido(borrador, texto)) is not None
    if not conversacion.cliente_id:
        return False
    pedido = pedido_del_dia(cliente_id=conversacion.cliente_id)
    if (pedido is None or pedido.estado not in ESTADOS_PARA_ANOTAR_BILLETE
            or saldo_pedido(pedido) <= 0 or tiene_conversion_a_cuenta(pedido)):
        return False
    if all(valor is None for _, valor in partes):
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_pedir_montos_pago())
        _resetear_confianza(conversacion)
        return True
    repartidas = intenciones.repartir_pago(partes, int(saldo_pedido(pedido)))
    if repartidas is None:
        return False
    nombres = dict(metodos)
    con_nombre = [(nombres[medio], valor) for medio, valor in repartidas]
    anotar_pago_dividido(pedido, partes=con_nombre, metodo_pago_id=_medio_principal(repartidas, nombres))
    encolar_envio(
        numero=conversacion.numero,
        texto=respuestas.texto_pago_dividido_anotado(
            con_nombre,
            datos_pago=any(m in _normalizar_texto(nombre) for nombre, _ in con_nombre for m in METODOS_CON_COMPROBANTE),
        ),
    )
    _resetear_confianza(conversacion)
    return True


def _responder_aviso_de_envio(*, conversacion: Conversacion, texto: str) -> bool:
    """«Yo aviso cuando lo manden» y luego «ya lo pueden mandar». True si respondió.
    Con cantidad puede traer un pedido en el mismo mensaje: lo interpreta la IA."""
    if intenciones.dice_que_avisa(texto) and not intenciones.menciona_cantidad(texto):
        borrador = obtener_borrador_abierto(conversacion)
        if borrador is not None:
            borrador.observaciones = con_entrega(borrador.observaciones, texto_entrega(AVISA))
            borrador.save(update_fields=["observaciones"])
            respuesta = respuestas.texto_espera_aviso()
        else:
            pedido = pedido_del_dia(cliente_id=conversacion.cliente_id)
            if pedido is None:
                return False
            try:
                esperar_aviso_del_cliente(pedido)
                respuesta = respuestas.texto_espera_aviso()
            except ValidationError:  # ya se entregó
                respuesta = respuestas.texto_estado_pedido(pedido, ahora=timezone.now())
    elif intenciones.ya_pueden_enviar(texto):
        pedido = pedido_del_dia(cliente_id=conversacion.cliente_id)
        if pedido is None or not espera_aviso(pedido.observaciones):
            return False
        pedido = cliente_ya_aviso(pedido)
        transaction.on_commit(lambda: notificar_cliente_ya_aviso(pedido))
        respuesta = respuestas.texto_ya_aviso()
    else:
        return False
    encolar_envio(numero=conversacion.numero, texto=respuesta)
    _resetear_confianza(conversacion)
    return True


# Lo que responda a la pregunta que quedó en el aire se lee así durante este tiempo.
MINUTOS_RESPUESTA_TRAS_PEDIDO_MANUAL = 60


def cerrar_borrador_por_pedido_manual(*, pedido) -> int:
    """El personal tomó a mano el pedido de un cliente que lo tenía a medias por
    chat: el borrador se cierra sin escribirle, enlazado al pedido (estado
    cancelado + `pedido_id`), para que no expire con un aviso ni termine en un
    pedido duplicado. Nunca lanza excepción: el pedido ya quedó guardado.
    Devuelve cuántos cerró."""
    try:
        cliente = pedido.cliente
        filtro = Q(cliente_id=cliente.pk) | Q(conversacion__cliente_id=cliente.pk)
        numero = normalizar_numero(cliente.telefono or "")
        if len(numero) >= 12:
            filtro |= Q(conversacion__numero=numero)
        abiertos = list(
            BorradorPedido.objects.filter(filtro)
            .exclude(estado__in=[BorradorPedido.Estado.CONFIRMADO, BorradorPedido.Estado.CANCELADO])
            .select_related("conversacion")
        )
        for borrador in abiertos:
            borrador.estado = BorradorPedido.Estado.CANCELADO
            borrador.pedido_id = pedido.pk
            borrador.save(update_fields=["estado", "pedido_id", "actualizado_en"])
            if borrador.conversacion.estado in ESTADOS_ARMANDO_PEDIDO:
                _cambiar_estado_conversacion(borrador.conversacion, Conversacion.Estado.BOT_ACTIVO)
        return len(abiertos)
    except Exception:  # noqa: BLE001
        logger.exception("No se pudo cerrar el borrador del pedido manual #%s", pedido.pk)
        return 0


def _responder_pedido_ya_tomado(*, conversacion: Conversacion, texto: str) -> bool:
    """«Nequi», «sí», «20 mil»: el cliente responde lo que el bot le preguntó,
    pero el personal ya le tomó el pedido a mano. Se le dice una sola vez que ya
    está registrado. Un pedido nuevo («2 almuerzos») sigue su camino. True si
    respondió."""
    borrador = (
        BorradorPedido.objects.filter(
            conversacion=conversacion,
            estado=BorradorPedido.Estado.CANCELADO,
            pedido_id__isnull=False,
            actualizado_en__gte=timezone.now() - timedelta(minutes=MINUTOS_RESPUESTA_TRAS_PEDIDO_MANUAL),
        )
        .order_by("-actualizado_en")
        .first()
    )
    if borrador is None or len(palabras_texto(texto)) > 5 or intenciones.pide_cancelar_pedido(texto):
        return False
    monto = intenciones.detectar_monto_suelto(texto)
    if monto is None and len(palabras_texto(texto)) > 1 and intenciones.menciona_cantidad(texto):
        return False
    metodos = metodos_pago_bot()
    metodo_id = intenciones.detectar_metodo_pago(texto, metodos)
    if not (metodo_id or monto or intenciones.detectar_confirmacion(texto)):
        return False

    pedido_id = borrador.pedido_id
    borrador.pedido_id = None  # una sola vez
    borrador.save(update_fields=["pedido_id", "actualizado_en"])
    pedido = (
        Pedido.objects.filter(pk=pedido_id)
        .exclude(estado=Pedido.Estado.CANCELADO)
        .select_related("metodo_pago")
        .first()
    )
    if pedido is None:
        return False
    if metodo_id and not pedido.metodo_pago_id:
        pedido = asignar_metodo_pago(pedido, metodo_id)
    metodo = pedido.metodo_pago.nombre if pedido.metodo_pago else ""
    encolar_envio(
        numero=conversacion.numero,
        texto=respuestas.texto_pedido_ya_registrado(
            pedido, metodo=metodo,
            datos_pago=any(m in _normalizar_texto(metodo) for m in METODOS_CON_COMPROBANTE),
        ),
    )
    _resetear_confianza(conversacion)
    return True


# Un «sí» al resumen se acepta aunque el pedido se haya vencido hace este rato.
HORAS_PARA_REVIVIR_BORRADOR = 3


def _revivir_borrador_vencido(*, conversacion: Conversacion, texto: str) -> str:
    """Caso real (30 nov): pidió para recoger «en 10 minutos», el resumen se venció
    a los 30 sin aviso (va a la cuenta, sin medio de pago) y su «Si» de 38 minutos
    después recibió «no te entendí». Si lo último que le mandó el bot fue ese resumen
    (o el aviso de que quedó pendiente) y hoy se sigue vendiendo todo, se retoma el
    pedido y se confirma. Vacío si no aplica."""
    if (intenciones.detectar_confirmacion(texto) != "si" or len(palabras_texto(texto)) > 4
            or obtener_borrador_abierto(conversacion) is not None):
        return ""
    ahora = timezone.now()
    borrador = (
        BorradorPedido.objects.filter(
            conversacion=conversacion, estado=BorradorPedido.Estado.CANCELADO, pedido_id__isnull=True,
            actualizado_en__gte=ahora - timedelta(hours=HORAS_PARA_REVIVIR_BORRADOR),
        ).order_by("-actualizado_en").first()
    )
    if (borrador is None or not borrador.items or borrador.actualizado_en.date() != ahora.date()
            or pedido_que_modifica(borrador)):
        return ""
    ultimo = Envio.objects.filter(numero=conversacion.numero).order_by("-creado_en", "-pk").first()
    if ultimo is None or not (
        ultimo.texto.rstrip().endswith("¿Confirmas? Responde *sí* o *no*.")
        or ultimo.texto == respuestas.texto_pedido_expirado()
    ):
        return ""
    vigentes = {c["producto_id"] for c in catalogo_vigente(momento=ahora)}
    if any(it.get("producto_id") not in vigentes for it in borrador.items):
        return ""
    borrador.estado = BorradorPedido.Estado.ESPERANDO_CONFIRMACION
    borrador.save(update_fields=["estado", "actualizado_en"])
    _cambiar_estado_conversacion(conversacion, Conversacion.Estado.ESPERANDO_CONFIRMACION)
    return _procesar_confirmacion(conversacion=conversacion, texto=texto)


def _responder_automatico(*, conversacion: Conversacion, texto: str) -> str:
    """Camino normal cuando el bot está `bot_activo`. Primero lo repetitivo
    (gratis, sin IA); lo que no reconoce pasa al intérprete de IA si está
    habilitado, o al contador de baja confianza si no."""
    # Se le preguntó qué opciones quiere (pan o arepa…): su respuesta va a la
    # IA con el pedido en contexto, aunque traiga palabras de menú («el desayuno
    # con arepa»). «cancelar» lo cancela como en los demás pasos.
    if ia.ia_habilitada():
        borrador = obtener_borrador_abierto(conversacion)
        # «Solo bandeja porfa» con menús en el pedido a medias: cada uno a su bandeja.
        if borrador is not None and (accion := _menus_a_bandeja(
                conversacion=conversacion, borrador=borrador, texto=texto)):
            return accion
        # «¿Dónde veo el menú?», «no sé cuál es el menú 1 ni el 2»: se le manda
        # el menú y se le repite la pregunta. Antes se leía como su respuesta y
        # recibía «No te entendí» una y otra vez, sin el menú (26 nov).
        if (borrador is not None and _pregunta_pendiente(borrador)
                and intenciones.pregunta_por_el_menu(texto)):
            _responder_menu(conversacion=conversacion)
            return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador, menu_enviado=True)
        if borrador is not None and _items_por_aclarar(borrador):
            return _procesar_respuesta_aclaracion(conversacion=conversacion, texto=texto)
        if borrador is not None and _items_en_duda(borrador):
            return _procesar_respuesta_duda(conversacion=conversacion, texto=texto)
        if borrador is not None and _menus_sin_cambio_de_sopa(borrador):
            return _procesar_respuesta_sopa(conversacion=conversacion, texto=texto)
        if borrador is not None and _items_sin_opciones(borrador):
            borrador = _borrador_para_respuesta(conversacion, texto)
            if isinstance(borrador, str):
                return borrador
            return _responder_con_ia(
                conversacion=conversacion, texto=texto,
                texto_reintento=respuestas.texto_pedir_opciones(
                    _items_sin_opciones(borrador), reintento=True
                ),
            )

    # «Cancelen mi pedido»: un pedido ya confirmado (si se está armando uno,
    # cada paso ya acepta «cancelar» para descartar el borrador).
    # Si hace poco se le recordó el saldo, lo que responda es sobre eso
    # («quiero pagar», «el viernes le pago»): nunca el menú ni «no te entendí».
    # Ahí «te cancelo el viernes» es PAGAR, no cancelar un pedido.
    recordatorio = respondio_recordatorio(conversacion)
    con_ia = ia.ia_habilitada()

    if not recordatorio and _responder_pago_dividido(conversacion=conversacion, texto=texto):
        return "respuesta"

    if not recordatorio and _responder_billete_tras_confirmar(conversacion=conversacion, texto=texto):
        return "respuesta"

    if not recordatorio and _responder_pedido_ya_tomado(conversacion=conversacion, texto=texto):
        return "respuesta"

    # «Sí» al resumen que se venció mientras no respondía: se retoma ese pedido.
    if not recordatorio and (accion := _revivir_borrador_vencido(conversacion=conversacion, texto=texto)):
        return accion

    if not recordatorio and _responder_aviso_de_envio(conversacion=conversacion, texto=texto):
        return "respuesta"

    if (not recordatorio and intenciones.pide_cancelar_pedido(texto)
            and obtener_borrador_abierto(conversacion) is None):
        return _iniciar_cancelacion_pedido(conversacion=conversacion)

    # «Lo mismo de siempre». Como los demás pedidos por chat, solo con la IA
    # encendida; apagarla sigue apagando los pedidos.
    if (con_ia and not recordatorio and intenciones.pide_lo_de_siempre(texto)
            and obtener_borrador_abierto(conversacion) is None):
        return _responder_lo_de_siempre(conversacion=conversacion, texto=texto)

    # «No le ha llegado el almuerzo a mi hijo», «será que ya le llevan el desayuno»:
    # antes que nada, porque traen palabras de menú y de franja. Con cantidad y sin
    # reclamo puede ser un pedido («ya me mandan 2 almuerzos») y sigue su camino.
    if not recordatorio and intenciones.consulta_por_entrega(texto) and (
        intenciones.reclama_no_llego(texto) or not intenciones.menciona_cantidad(texto)
    ):
        return _responder_estado_pedido(conversacion=conversacion, texto=texto)

    # «¿Aún tiene almuerzo?»: sí o no y, si hay, el menú. Antes la palabra «almuerzo»
    # la mandaba a la IA y terminaba en «no te entendí».
    if (not recordatorio and intenciones.franja_preguntada(texto)
            and obtener_borrador_abierto(conversacion) is None
            and (accion := _responder_si_hay_franja(conversacion=conversacion, texto=texto))):
        return accion

    # «Mejor pago en efectivo» con un pedido hoy que aún no sale: se le cambia el medio
    # (con su confirmación). Antes recibía los datos de Nequi y el pedido seguía igual.
    if not recordatorio and (accion := _responder_cambio_medio_pago(conversacion=conversacion, texto=texto)):
        return accion

    # «Dame el Nequi», «¿cómo pago?». Con cantidad es un pedido («2 almuerzos,
    # pago por nequi»), salvo que esté respondiendo un recordatorio.
    if intenciones.pide_datos_pago(texto) and (
        recordatorio or not (intenciones.menciona_cantidad(texto) and con_ia)
    ):
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_datos_pago())
        _resetear_confianza(conversacion)
        return "respuesta"

    # «¿qué helados tienes?», «menú de helados»: pregunta por una franja
    # complementaria por su nombre. Con cantidad («2 helados de fresa», o un
    # pedido de almuerzo y la pregunta en mensajes seguidos) lo lee la IA, que
    # recibe la franja para mandarla también (ver `_responder_con_ia`).
    franja_pedida = franja_complementaria_mencionada(texto)
    if franja_pedida is not None and not (
        intenciones.menciona_cantidad(texto) and ia.ia_habilitada()
    ):
        _responder_franja_complementaria(conversacion=conversacion, franja=franja_pedida)
        _resetear_confianza(conversacion)
        return "respuesta"

    # «Menú de comidas rápidas», «¿hay desayunos?»: responde por ESA franja, no
    # con el menú de la que esté abierta ahora.
    franja_imagen = None if recordatorio else franja_de_imagen_mencionada(texto)
    if franja_imagen is not None and obtener_borrador_abierto(conversacion) is None:
        _responder_franja_de_imagen(conversacion=conversacion, franja=franja_imagen)
        _resetear_confianza(conversacion)
        return "respuesta"

    # «Ya lo envío», «ya te lo había enviado»: habla del comprobante. Si la foto
    # llegó con el mensaje, la respuesta de la imagen basta.
    if not recordatorio and (aviso := intenciones.avisa_comprobante(texto)):
        if not _envio_comprobante_desde(conversacion.numero, timezone.now() - timedelta(minutes=2)):
            encolar_envio(
                numero=conversacion.numero,
                texto=respuestas.texto_comprobante_ya_enviado() if aviso == "ya_enviado"
                else respuestas.texto_comprobante_por_enviar(),
            )
        _resetear_confianza(conversacion)
        return "respuesta"

    # «😔» suelto: nada que responder, y no cuenta como «no te entendí».
    if intenciones.solo_emojis(texto) and not intenciones.detectar_intencion(texto):
        return "nada"

    # «¿Se podría cambiar el arroz por ensalada?»: sí, mismo precio. Con un pedido
    # en el mensaje, lo lee la IA y queda en la nota del plato.
    if (not recordatorio and intenciones.pide_arroz_por_ensalada(texto)
            and not intenciones.menciona_cantidad(texto) and obtener_borrador_abierto(conversacion) is None):
        # Con un pedido hoy, el cambio es para ese pedido: lo anota la IA.
        tiene_pedido = bool(conversacion.cliente_id) and pedido_del_dia(cliente_id=conversacion.cliente_id) is not None
        if not tiene_pedido and not (con_ia and intenciones.pregunta_que_trae(texto)):
            encolar_envio(numero=conversacion.numero, texto=respuestas.texto_arroz_por_ensalada()
                          + "\n\nCuéntame qué plato quieres y te lo anoto así. 🙂")
            _resetear_confianza(conversacion)
            return "respuesta"

    # «¿Tienes combos?»: la lista de combos con su precio.
    if (not recordatorio and intenciones.pregunta_por_combos(texto)
            and obtener_borrador_abierto(conversacion) is None):
        return _responder_combos(conversacion=conversacion)

    # «Para un desayuno por favor»: el menú, no «¿cuál?» ni una persona.
    if (not recordatorio and intenciones.pide_sin_decir_que(texto)
            and obtener_borrador_abierto(conversacion) is None
            and (accion := _responder_pide_sin_decir_que(conversacion=conversacion, texto=texto))):
        return accion

    if not recordatorio:
        # «Para un almuerzo» y luego «y otro»: son dos, sin decir cuáles. Se lee como
        # «dos almuerzos» y el bot pregunta cuáles, con lo que trae cada menú.
        if (intenciones.pide_otro_sin_decir_cual(texto)
                and obtener_borrador_abierto(conversacion) is None
                and (dicho := _apertura_reciente(conversacion, texto)) in ("almuerzo", "desayuno")):
            texto = f"dos {dicho}s"
        # «Para un almuerzo / Menú 2 con fruta»: la primera línea solo abre el chat; si
        # la IA la lee, puede sumar un almuerzo que el cliente no pidió (28 nov).
        texto = intenciones.sin_frase_de_apertura(texto)

    intencion = intenciones.detectar_intencion(texto)
    pedido_claro = intenciones.parece_pedido_claro(texto)

    # «Me regalas el menú 2 así: 1 almuerzo con sopa…», «hola, 2 bandejas,
    # gracias»: trae un pedido aunque use palabras de menú, saludo o gracias.
    # Con la IA encendida se interpreta primero; si no era pedido, se responde
    # lo de siempre (el menú, el saludo…). Antes ganaba la palabra suelta y el
    # cliente recibía el menú o una despedida en vez de su pedido. También sin
    # cantidades: «buenas veci, pechuga con lenteja, mil gracias» (ven el menú en
    # el grupo y piden de una vez).
    if con_ia and intencion in _INTENCIONES_FIJAS and (
        intenciones.menciona_cantidad(texto) or pedido_claro
        or _trae_algo_mas(intencion, texto)
    ):
        return _responder_con_ia(
            conversacion=conversacion, texto=texto, respaldo=intencion, pedido_claro=pedido_claro,
            franja_preguntada=franja_pedida,
        )

    if intencion == intenciones.SALDO:
        # «¿cuánto debo? mándame 2 almuerzos» trae un pedido y «ya pagué el
        # saldo» reporta un pago: eso lo interpreta la IA.
        if ia.ia_habilitada() and (
            intenciones.menciona_cantidad(texto) or intenciones.reporta_pago(texto)
        ):
            return _responder_con_ia(conversacion=conversacion, texto=texto)
        encolar_envio(
            numero=conversacion.numero,
            texto=texto_cuenta_por_chat(conversacion) + "\n\n" + respuestas.texto_datos_pago(),
        )
    elif intencion == intenciones.ESTADO_PEDIDO:
        return _responder_estado_pedido(conversacion=conversacion, texto=texto)
    elif intencion in _INTENCIONES_FIJAS:
        return _responder_intencion_fija(conversacion=conversacion, intencion=intencion)
    elif recordatorio and not (
        con_ia and (intenciones.menciona_cantidad(texto) or intenciones.reporta_pago(texto))
    ):
        # Respuesta al recordatorio que no es pedido ni pago reportado («el
        # viernes le pago», «¿por qué tanto?»): la atiende una persona.
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_respuesta_recordatorio())
        traspasar_a_humano(
            conversacion=conversacion,
            motivo=f"Respondió al recordatorio de saldo: «{texto.strip()[:120]}»",
            avisar_cliente=False,
        )
        return "traspaso"
    elif con_ia:
        return _responder_con_ia(
            conversacion=conversacion, texto=texto, pedido_claro=pedido_claro,
            franja_preguntada=franja_pedida,
        )
    else:
        return _confianza_baja(
            conversacion=conversacion,
            texto_reintento=respuestas.texto_no_entendido(),
        )

    _resetear_confianza(conversacion)
    return "respuesta"


def _texto_aclarar_producto(item: dict, *, reintento: bool = False, con_menu: bool = True) -> str:
    """«¿Cuál quieres?» con lo que trae hoy cada menú («Requiero dos almuerzos»
    → Menú 1 / Menú 2 con su contenido). `con_menu=False` cuando se le acaba de
    mandar el menú completo: no se le repite."""
    textos = textos_de_menus_de_hoy() if con_menu else {}
    if textos:
        item = {**item, "aclarar_opciones": [
            {**o, "detalle": textos.get(o.get("producto_id"), "")} for o in item["aclarar_opciones"]
        ]}
    return respuestas.texto_aclarar_producto(item, reintento=reintento)


def _pregunta_pendiente(borrador: BorradorPedido) -> bool:
    """¿El bot le preguntó al cliente cuál escoge (producto, menú o especial,
    sopa u opciones) y espera su respuesta?"""
    return bool(
        _items_por_aclarar(borrador) or _items_en_duda(borrador)
        or _menus_sin_cambio_de_sopa(borrador) or _items_sin_opciones(borrador)
    )


def _trae_algo_mas(intencion: str, texto: str) -> bool:
    """¿Además del saludo, las gracias o la palabra «menú» dice algo más? Entonces
    lo lee la IA: la palabra «almuerzo» sola no significa que quiera ver el menú."""
    if intencion in (intenciones.SALUDO, intenciones.AGRADECIMIENTO):
        return not intenciones.solo_cortesia(texto)
    if intencion == intenciones.SERVICIO:  # «¿aún hay sopa?»
        return intenciones.pregunta_por_producto(texto)
    return intencion == intenciones.MENU and not intenciones.solo_pide_menu(texto)


def _responder_estado_pedido(*, conversacion: Conversacion, texto: str, desde_ia: bool = False) -> str:
    """Pregunta o reclama por un pedido ya hecho. Si no se encuentra el pedido, o
    dice que no llegó y figura entregado, lo toma una persona: hay alguien
    esperando su comida. `desde_ia`: la IA ya dijo que es una consulta."""
    pedido = pedido_del_dia(cliente_id=conversacion.cliente_id)
    frase_clara = desde_ia or intenciones.consulta_por_entrega(texto)
    # «quiero 2 perros, ¿se demora?» sin pedido en curso es un pedido nuevo.
    if (pedido is None and not desde_ia and intenciones.menciona_cantidad(texto)
            and not intenciones.reclama_no_llego(texto) and ia.ia_habilitada()):
        return _responder_con_ia(conversacion=conversacion, texto=texto)
    if pedido is None and frase_clara:
        traspasar_a_humano(
            conversacion=conversacion,
            motivo=f"Pregunta por un pedido que el bot no encuentra: «{texto.strip()[:120]}»",
        )
        return "traspaso"
    if pedido is not None and pedido.estado == Pedido.Estado.ENTREGADO and intenciones.reclama_no_llego(texto):
        traspasar_a_humano(
            conversacion=conversacion,
            motivo=f"Dice que no llegó el pedido #{pedido.pk}, que figura entregado: «{texto.strip()[:120]}»",
        )
        return "traspaso"
    if pedido is not None:
        texto_respuesta = respuestas.texto_estado_pedido(pedido, ahora=timezone.now())
    elif intenciones.pregunta_tiempo(texto):
        texto_respuesta = respuestas.texto_tiempo_estimado()
    else:
        texto_respuesta = respuestas.texto_sin_pedido_activo()
    encolar_envio(numero=conversacion.numero, texto=texto_respuesta)
    _resetear_confianza(conversacion)
    return "respuesta"


# Lo que se responde con un texto fijo, sin IA.
_INTENCIONES_FIJAS = (
    intenciones.SALUDO, intenciones.MENU, intenciones.HORARIO, intenciones.AGRADECIMIENTO,
    intenciones.SERVICIO, intenciones.AVISO_SALIDA,
)


def _responder_intencion_fija(*, conversacion: Conversacion, intencion: str) -> str:
    """Saludo, menú, horarios, «¿hay servicio?» o gracias: la respuesta de siempre."""
    if intencion == intenciones.MENU:
        _responder_menu(conversacion=conversacion)
    elif intencion == intenciones.SERVICIO:
        franja, _ = contenido_vigente()
        encolar_envio(
            numero=conversacion.numero,
            texto=(
                respuestas.texto_hay_servicio(franja) if franja is not None
                else respuestas.texto_sin_servicio(franjas_activas())
            ),
        )
    elif intencion == intenciones.SALUDO:
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_saludo(nombre_negocio()))
    elif intencion == intenciones.HORARIO:
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_horarios(franjas_activas()))
    elif intencion == intenciones.AVISO_SALIDA:
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_con_gusto())
    else:
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_gracias())
    _resetear_confianza(conversacion)
    return "respuesta"


HORAS_CONTEXTO_RECORDATORIO = 48


def respondio_recordatorio(conversacion: Conversacion) -> bool:
    """¿Se le mandó un recordatorio de saldo a este número en las últimas
    `HORAS_CONTEXTO_RECORDATORIO` horas? Lo que escriba en ese lapso se lee
    como respuesta al recordatorio."""
    from .recordatorios import ENCABEZADO  # recordatorios importa este módulo

    return Envio.objects.filter(
        numero=conversacion.numero,
        texto__startswith=ENCABEZADO,
        estado=Envio.Estado.ENVIADO,
        enviado_en__gte=timezone.now() - timedelta(hours=HORAS_CONTEXTO_RECORDATORIO),
    ).exists()


def es_telefono_del_cliente(cliente, numero: str) -> bool:
    """¿`numero` es el teléfono registrado del cliente? Misma regla que
    `emparejar_cliente` (exacto o por los últimos 10 dígitos)."""
    tel, numero = normalizar_numero(cliente.telefono or ""), normalizar_numero(numero)
    if not tel or not numero or numero.endswith("@lid"):
        return False
    return tel == numero or tel[-10:] == numero[-10:]


def texto_cuenta_por_chat(conversacion: Conversacion) -> str:
    """Saldo y días que pidió, para «¿cuánto debo?». Solo si el número que
    escribe es el registrado del cliente o si una persona enlazó el chat con
    él (así funciona con quien escribe con usuario @ y sin número): una
    conversación puede quedar enlazada a un cliente con solo decir el
    apartamento, y la deuda de otro no se le muestra a cualquiera."""
    from apps.clientes.services import cuenta_por_dias, texto_cuenta

    cliente = (
        Cliente.objects.filter(pk=conversacion.cliente_id).first()
        if conversacion.cliente_id else None
    )
    if cliente is None or not (
        conversacion.cliente_confirmado
        or es_telefono_del_cliente(cliente, conversacion.numero)
    ):
        return respuestas.texto_cuenta_no_disponible()
    return texto_cuenta(
        cuenta_por_dias(cliente), nombre=cliente.nombre_o_referencia, negocio=nombre_negocio()
    )


def _responder_menu(*, conversacion: Conversacion) -> None:
    """Responde «¿qué hay hoy?» según la franja vigente: texto del menú del día,
    imagen (desayunos / comidas rápidas), o aviso de sin servicio. Si hay una
    franja complementaria abierta (helados), se menciona también."""
    franja, menu_dia = contenido_vigente()
    complementarias = complementarias_vigentes()

    if franja is None:
        if complementarias:  # ej. a media tarde solo hay helados
            for comp in complementarias:
                _enviar_contenido_complementaria(conversacion=conversacion, franja=comp)
            return
        encolar_envio(
            numero=conversacion.numero,
            texto=respuestas.texto_sin_servicio(franjas_activas()),
        )
        return

    _enviar_contenido_franja(conversacion=conversacion, franja=franja, menu_dia=menu_dia)
    for comp in complementarias:
        # Una vez al día por cliente: salía cada vez que pedía el menú (30 nov).
        if _ya_se_aviso_hoy(conversacion.numero, respuestas.inicio_tambien_tenemos(comp)):
            continue
        encolar_envio(
            numero=conversacion.numero,
            texto=respuestas.texto_tambien_tenemos(
                comp, sabores_disponibles(franja=comp), productos=_productos_con_precio_de(comp),
            ),
        )


def _ya_se_aviso_hoy(numero: str, inicio: str) -> bool:
    """¿Hoy ya se le mandó a ese número un mensaje que empieza así?"""
    return Envio.objects.filter(
        numero=numero, texto__startswith=inicio, creado_en__date=timezone.now().date(),
    ).exists()


def _productos_con_precio_de(franja: Franja) -> list[tuple[str, object]]:
    """(nombre, precio) de lo que se vende hoy en la franja, sin lo agotado."""
    agotados = productos_agotados()
    return [
        (c["nombre"], c.get("precio")) for c in _catalogo_franja_productos(franja)
        if c.get("producto_id") not in agotados
    ]


def franja_complementaria_mencionada(texto: str) -> Franja | None:
    """La franja complementaria (helados…) cuyo nombre nombra el cliente, sin
    importar singular/plural ni tildes («helado», «Helados»): se compara por
    raíz de 5 letras, como los especiales."""
    raices_texto = {p[:5] for p in palabras_texto(texto)}
    for franja in franjas_activas():
        if not franja.complementaria:
            continue
        raices = {p[:5] for p in palabras_texto(franja.nombre) if len(p) >= 4}
        if raices and raices <= raices_texto:
            return franja
    return None


def _responder_franja_complementaria(*, conversacion: Conversacion, franja: Franja) -> None:
    """Abierta ahora: sus productos y sabores de hoy. Cerrada: su horario y
    cuándo vuelve a haber."""
    momento = timezone.now()
    if any(f.pk == franja.pk for f in complementarias_vigentes(momento=momento)):
        _enviar_contenido_complementaria(conversacion=conversacion, franja=franja)
        return
    ajustes = ajustes_por_fecha(franjas=[franja], desde=momento.date())
    proxima = proxima_apertura(franja, momento, ajustes.get(franja.pk))
    encolar_envio(
        numero=conversacion.numero,
        texto=respuestas.texto_franja_cerrada(franja, momento=momento, proxima=proxima),
    )


def franja_de_imagen_mencionada(texto: str) -> Franja | None:
    """La franja de imagen (desayunos, comidas rápidas) que el cliente pide ver
    por su nombre, sin nada más que pueda ser un pedido."""
    raices_texto = {p[:5] for p in palabras_texto(texto)}
    for franja in franjas_activas():
        if franja.complementaria or franja.es_menu:
            continue
        raices = {p[:5] for p in palabras_texto(franja.nombre) if len(p) >= 4}
        if raices and raices <= raices_texto and intenciones.solo_nombra_franja(texto, raices):
            return franja
    return None


def franja_por_nombre(dicho: str) -> Franja | None:
    """La franja activa que se nombra («almuerzo» → Almuerzos), sin importar
    singular/plural ni tildes. «Comida» sola no es «Comidas rápidas»."""
    raices = {p[:5] for p in palabras_texto(dicho)}
    for franja in franjas_activas():
        propias = {p[:5] for p in palabras_texto(franja.nombre) if len(p) >= 4}
        if propias and propias <= raices:
            return franja
    return None


def _responder_si_hay_franja(*, conversacion: Conversacion, texto: str) -> str:
    """«¿Aún tiene almuerzo?», «¿hay desayunos?». Vacío si no es esa pregunta."""
    dicho = intenciones.franja_preguntada(texto)
    if not dicho:
        return ""
    # «¿Tienen servicio de comidas rápidas?»: la palabra es «servicio», pero nombra
    # la franja. Antes respondía por la que estuviera abierta (o «no hay servicio»).
    franja = franja_por_nombre(dicho) or franja_por_nombre(texto)
    if franja is None:  # «¿hay servicio?», «¿aún hay comida?»
        return _responder_intencion_fija(conversacion=conversacion, intencion=intenciones.SERVICIO)
    return _responder_por_franja(conversacion=conversacion, franja=franja)


def _es_combo(nombre: str) -> bool:
    return "combo" in _normalizar_texto(nombre)


def _responder_combos(*, conversacion: Conversacion) -> str:
    """Los combos que se venden ahora, con su precio. Si no hay ninguno abierto, a
    qué hora se venden; si no existen, que no los hay."""
    momento = timezone.now()
    candidatos = catalogo_vigente(momento=momento)
    combos = [c for c in candidatos if _es_combo(c["nombre"])]
    if combos:
        texto = respuestas.texto_combos([(c["nombre"], c.get("descripcion") or "", c.get("precio")) for c in combos])
    else:
        otros = [o for o in opciones_otro_horario(momento=momento, catalogo=candidatos) if _es_combo(o["nombre"])]
        texto = (
            aviso_fuera_de_horario(nombres=list(dict.fromkeys(o["nombre"] for o in otros)), opciones=otros,
                                   momento=momento)
            or respuestas.texto_sin_combos()
        )
    encolar_envio(numero=conversacion.numero, texto=texto)
    _resetear_confianza(conversacion)
    return "respuesta"


MINUTOS_APERTURA = 30


def _apertura_reciente(conversacion: Conversacion, texto: str) -> str:
    """«almuerzo», «desayuno» o «domicilio» si lo último que escribió el cliente antes
    de este mensaje (hace menos de `MINUTOS_APERTURA`) fue «para un almuerzo»; vacío
    si no. Los saludos de en medio no cuentan."""
    actuales = {l.strip() for l in (texto or "").splitlines() if l.strip()}
    anteriores = MensajeWhatsApp.objects.filter(
        numero_telefono=conversacion.numero, tipo=MensajeWhatsApp.Tipo.ENTRANTE,
        fecha__gte=timezone.now() - timedelta(minutes=MINUTOS_APERTURA),
    ).order_by("-fecha", "-pk").values_list("mensaje", flat=True)[:6]
    for mensaje in anteriores:
        if (mensaje or "").strip() in actuales:
            continue
        if dicho := intenciones.pide_sin_decir_que(mensaje):
            return dicho
        if not intenciones.solo_cortesia(mensaje):
            return ""
    return ""


def _responder_pide_sin_decir_que(*, conversacion: Conversacion, texto: str) -> str:
    """«Para un desayuno por favor», «para un domicilio»: el menú de esa franja (o el
    de ahora). Antes la IA no armaba nada y el cliente terminaba con una persona, o
    recibía un Menú 1 que no escogió. Vacío si no es eso."""
    dicho = intenciones.pide_sin_decir_que(texto)
    if not dicho:
        return ""
    franja = franja_por_nombre(dicho) if dicho != "domicilio" else None
    if franja is None:
        _responder_menu(conversacion=conversacion)
        _resetear_confianza(conversacion)
        return "respuesta"
    return _responder_por_franja(conversacion=conversacion, franja=franja)


def _responder_por_franja(*, conversacion: Conversacion, franja: Franja) -> str:
    """Abierta: su menú. Cerrada: cuándo vuelve."""
    if franja.complementaria:
        _responder_franja_complementaria(conversacion=conversacion, franja=franja)
    elif not franja.es_menu:
        _responder_franja_de_imagen(conversacion=conversacion, franja=franja)
    else:
        momento = timezone.now()
        ajustes = ajustes_por_fecha(franjas=[franja], desde=momento.date())
        proxima = proxima_apertura(franja, momento, ajustes.get(franja.pk))
        if proxima == momento:
            encolar_envio(numero=conversacion.numero, texto=respuestas.texto_si_hay_franja(franja))
            _responder_menu(conversacion=conversacion)
        else:
            encolar_envio(
                numero=conversacion.numero,
                texto=_texto_franja_cerrada(franja, momento=momento, proxima=proxima, ajustes=ajustes),
            )
    _resetear_confianza(conversacion)
    return "respuesta"


def _responder_franja_de_imagen(*, conversacion: Conversacion, franja: Franja) -> None:
    """Abierta: su contenido de siempre. Cerrada: solo cuándo vuelve; el menú
    invitaría a pedir lo que ahora no se puede atender."""
    momento = timezone.now()
    ajustes = ajustes_por_fecha(franjas=[franja], desde=momento.date())
    proxima = proxima_apertura(franja, momento, ajustes.get(franja.pk))
    if proxima == momento:
        _enviar_contenido_franja(conversacion=conversacion, franja=franja, menu_dia=None)
        return
    encolar_envio(
        numero=conversacion.numero,
        texto=_texto_franja_cerrada(franja, momento=momento, proxima=proxima, ajustes=ajustes),
    )


def _texto_franja_cerrada(franja: Franja, *, momento, proxima, ajustes: dict) -> str:
    """«Desayunos: hoy no hay servicio» a las 11:58 de un sábado sonaba a que hoy no
    abrió (28 nov). Si hoy sí atendió y ya pasó la hora de cierre, se dice así."""
    fecha = momento.date()
    fin = franja.hora_fin_dia(fecha)
    abrio_hoy = (ajustes.get(franja.pk) or {}).get(fecha, franja.aplica_fecha(fecha))
    ya_cerro = abrio_hoy and franja.hora_inicio < fin <= momento.time()
    return respuestas.texto_franja_imagen_cerrada(
        franja, momento=momento, proxima=proxima, cerro_a=fin if ya_cerro else None,
    )


def _enviar_contenido_complementaria(*, conversacion: Conversacion, franja: Franja) -> None:
    """Con imagen: la imagen, lo que se acabó y los sabores de hoy, que ella no muestra.
    Sin imagen: la lista de sus productos y sabores de hoy."""
    from .menu import url_imagen_franja

    url = url_imagen_franja(franja)
    if url:
        encolar_envio_imagen(numero=conversacion.numero, url=url, caption=franja.mensaje_imagen)
        _avisar_agotados_de_imagen(conversacion=conversacion, franja=franja)
        sabores = sabores_disponibles(franja=franja)
        if sabores:
            encolar_envio(numero=conversacion.numero, texto=respuestas.texto_sabores_de_hoy(sabores))
        return
    encolar_envio(
        numero=conversacion.numero,
        texto=respuestas.texto_complementaria(
            franja, productos=_productos_con_precio_de(franja), sabores=sabores_disponibles(franja=franja),
        ),
    )


def _avisar_agotados_de_imagen(*, conversacion: Conversacion, franja: Franja) -> None:
    """La imagen muestra todo lo de la carta: lo que se acabó hoy se dice aparte."""
    agotados = productos_agotados()
    nombres = list(
        franja.items_menu.filter(activo=True, producto_id__in=agotados)
        .order_by("orden", "id").values_list("nombre", flat=True)
    ) if agotados else []
    if nombres:
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_agotados_hoy(nombres))


def _enviar_contenido_franja(*, conversacion: Conversacion, franja: Franja, menu_dia) -> None:
    from .menu import url_imagen_franja

    if not franja.es_menu:  # franja de imagen
        url = url_imagen_franja(franja)
        if url:
            encolar_envio_imagen(
                numero=conversacion.numero, url=url, caption=franja.mensaje_imagen
            )
        else:
            encolar_envio(
                numero=conversacion.numero,
                texto=respuestas.texto_imagen_no_disponible(franja.nombre),
            )
        _avisar_agotados_de_imagen(conversacion=conversacion, franja=franja)
        return

    if menu_dia is None or menu_dia.estado == MenuDia.Estado.BORRADOR:
        cuerpo = respuestas.texto_menu_en_preparacion()
    elif menu_dia.estado == MenuDia.Estado.AGOTADO:
        cuerpo = respuestas.texto_menu_agotado(franja.nombre)
    else:
        cuerpo = texto_menu_vigente(franja, menu_dia)
    encolar_envio(numero=conversacion.numero, texto=cuerpo)


def _confianza_baja(*, conversacion: Conversacion, texto_reintento: str) -> str:
    """Sube el contador de mensajes no entendidos; al llegar al umbral, traspasa."""
    conversacion.contador_baja_confianza += 1
    conversacion.save(
        update_fields=["contador_baja_confianza", "actualizada_en"]
    )
    if conversacion.contador_baja_confianza >= umbral_baja_confianza():
        traspasar_a_humano(
            conversacion=conversacion,
            motivo="El bot no logró entender al cliente varias veces.",
        )
        return "traspaso"
    encolar_envio(numero=conversacion.numero, texto=texto_reintento)
    return "respuesta"


def _resetear_confianza(conversacion: Conversacion) -> None:
    if conversacion.contador_baja_confianza:
        conversacion.contador_baja_confianza = 0
        conversacion.save(
            update_fields=["contador_baja_confianza", "actualizada_en"]
        )


# --------------------------------------------------------------------------- #
#  «Se acabó hoy»: lo agotado de cada día
# --------------------------------------------------------------------------- #
def _productos_no_vendibles(fecha=None) -> set[int]:
    """Lo del menú del día apagado o desactivado en Productos: los menús numerados y
    los especiales no pasan por esa revisión al armar el catálogo. Las franjas de
    imagen ya venden solo lo disponible y no se avisa lo que falta hace tiempo."""
    from apps.productos.models import Producto

    ids = {
        i.producto_id
        for i in ItemMenu.objects.filter(activo=True).select_related("franja")
        if i.producto_id and i.franja.es_menu
    }
    for menu_dia in MenuDia.objects.filter(fecha=fecha or date.today()):
        ids |= {e["producto_id"] for e in menu_dia.especiales_limpios if e.get("producto_id")}
    if not ids:
        return set()
    return ids - {
        p.pk for p in Producto.objects.filter(pk__in=ids, estado=Producto.Estado.ACTIVO, disponible=True)
    }


def _productos_marcados(fecha=None) -> set[int]:
    """Lo apagado en «Se acabó hoy» y lo del menú del día apagado en Productos."""
    return _productos_no_vendibles(fecha) | set(
        ProductoAgotadoDia.objects.filter(fecha=fecha or date.today())
        .values_list("producto_id", flat=True)
    )


def _bandejas_de_menus_agotados(marcados: set[int]) -> dict[int, str]:
    """`{producto de la bandeja: nombre del menú}`. La bandeja es ese mismo plato sin
    sopa: si se acaba el «Menú 1», «Bandeja menu 1» también, y vuelve con él. Se
    emparejan por el número, dentro de la misma franja."""
    if not marcados:
        return {}
    items = [i for i in ItemMenu.objects.filter(activo=True) if i.producto_id]
    menus = {}
    for item in items:
        if item.producto_id in marcados and es_menu_numerado(item.nombre):
            for numero in re.findall(r"\d+", item.nombre):
                menus[(item.franja_id, numero)] = item.nombre
    bandejas = {}
    for item in items:
        numeros = re.findall(r"\d+", item.nombre)
        if "bandeja" in _normalizar_texto(item.nombre) and len(numeros) == 1:
            menu = menus.get((item.franja_id, numeros[0]))
            if menu:
                bandejas[item.producto_id] = menu
    return bandejas


def productos_agotados(*, fecha=None) -> set[int]:
    """Lo que no se puede vender hoy: lo marcado, los menús a los que se les acabó la
    proteína o el principio, y las bandejas de esos menús."""
    marcados = _productos_marcados(fecha) | set(_menus_sin_componente(fecha or date.today()))
    return marcados | set(_bandejas_de_menus_agotados(marcados))


def cambiar_agotado(*, producto_id: int, agotado: bool, usuario_id=None, fecha=None) -> None:
    """Marca o desmarca un producto como agotado. Va por fecha, así que al día
    siguiente vuelve a venderse. Lo pedido por el bot se revisa en cada paso
    (`_revisar_agotados`), porque el cliente pudo ver el menú hace un rato."""
    fecha = fecha or date.today()
    if agotado:
        ProductoAgotadoDia.objects.get_or_create(
            fecha=fecha, producto_id=producto_id, defaults={"marcado_por_id": usuario_id}
        )
    else:
        ProductoAgotadoDia.objects.filter(fecha=fecha, producto_id=producto_id).delete()


def ingredientes_agotados(*, fecha=None) -> dict:
    """«Carne», «pollo» que se acabaron hoy, por franja: `{franja_id: [nombres]}`. La
    carne desmechada de comidas rápidas no es la de los almuerzos."""
    agotados: dict = {}
    for franja_id, nombre in (
        IngredienteAgotadoDia.objects.filter(fecha=fecha or date.today())
        .order_by("nombre").values_list("franja_id", "nombre")
    ):
        agotados.setdefault(franja_id, []).append(nombre)
    return agotados


def cambiar_ingrediente_agotado(*, nombre: str, agotado: bool, franja, usuario_id=None, fecha=None) -> str:
    """Marca o desmarca un ingrediente en una franja. Se guarda con mayúscula inicial
    («Carne») y se compara sin tildes ni mayúsculas: «carne» y «Carne» son el mismo."""
    nombre = " ".join((nombre or "").split())[:40]
    if not nombre:
        raise ValidationError("Escribe el ingrediente que se acabó.")
    nombre = nombre[0].upper() + nombre[1:]
    fecha = fecha or date.today()
    iguales = [
        i for i in IngredienteAgotadoDia.objects.filter(fecha=fecha, franja=franja)
        if _normalizar_texto(i.nombre) == _normalizar_texto(nombre)
    ]
    if agotado and not iguales:
        IngredienteAgotadoDia.objects.create(
            fecha=fecha, franja=franja, nombre=nombre, marcado_por_id=usuario_id,
        )
    elif not agotado:
        IngredienteAgotadoDia.objects.filter(pk__in=[i.pk for i in iguales]).delete()
    return iguales[0].nombre if iguales else nombre


def _ingredientes_de_hoy() -> dict:
    """Los ingredientes agotados de hoy según dónde aplican: `{None: [...], franja_id: [...]}`.
    Los de comidas rápidas (clave None) aplican en todas las franjas: la carne
    desmechada es la misma de la arepa del desayuno. Los de otra franja (la proteína
    de un menú, la arepa del desayuno, un sabor de helado) solo en esa franja."""
    por_franja = ingredientes_agotados()
    if not por_franja:
        return {}
    from apps.pagos.negocios import CLAVE_FRANJA_RAPIDAS

    rapidas = set(Franja.objects.filter(clave=CLAVE_FRANJA_RAPIDAS).values_list("pk", flat=True))
    mapa: dict = {}
    for franja_id, nombres in por_franja.items():
        clave = None if franja_id in rapidas else franja_id
        vistos = {_normalizar_texto(n): n for n in mapa.get(clave, [])}
        for nombre in nombres:
            vistos.setdefault(_normalizar_texto(nombre), nombre)
        mapa[clave] = sorted(vistos.values())
    return mapa


def _ingredientes_para(mapa: dict, franja_id) -> list[str]:
    """Los ingredientes agotados que cuentan para un producto de esa franja."""
    if not mapa:
        return []
    vistos = {_normalizar_texto(n): n for n in mapa.get(None, [])}
    for nombre in mapa.get(franja_id, []) if franja_id is not None else []:
        vistos.setdefault(_normalizar_texto(nombre), nombre)
    return sorted(vistos.values())


# --------------------------------------------------------------------------- #
#  Almuerzos: se acabó la proteína o el principio de un menú
# --------------------------------------------------------------------------- #
# Los menús numerados se llenan por campos en «Menú de hoy»: sopa, proteína,
# principio y acompañamientos. Con ellos se arma el texto de siempre del mensaje.
# Un menú viejo de texto libre se lee por orden: la primera línea que no es la sopa
# es la proteína y la segunda, el principio.
SOPA, PROTEINA, PRINCIPIO, ACOMPANAMIENTOS = "sopa", "proteina", "principio", "acompanamientos"
# Nombre del plato, opcional («Bandeja paisa»): va de primero en el mensaje y con él
# el bot reconoce «una bandeja paisa». No es una proteína ni se agota aparte.
PLATO = "plato"
CAMPOS_MENU = (PLATO, SOPA, PROTEINA, PRINCIPIO, ACOMPANAMIENTOS)


def es_franja_de_almuerzo(franja) -> bool:
    """¿Sus menús tienen proteína y principio? Una franja de tipo «menú» que es
    complementaria (helados) no: allá lo que se acaba es un producto o un sabor."""
    return bool(getattr(franja, "es_menu", False)) and not getattr(franja, "complementaria", False)


def _limpiar_campo(valor) -> str:
    return "\n".join(l.strip() for l in str(valor or "").split("\n") if l.strip())


def proteinas_del_campo(valor) -> list[str]:
    """Las proteínas del campo, una por línea. La bandeja paisa trae varias y todas
    van en el plato: si se acaba una, el menú sigue y va sin ella."""
    return [l for l in _limpiar_campo(valor).split("\n") if l]


def unir_proteinas(proteinas: list[str]) -> str:
    """«Chicharrón, carne molida, chorizo y huevo»: la línea del mensaje. Desde la
    segunda van en minúscula."""
    if not proteinas:
        return ""
    partes = [proteinas[0]] + [p[:1].lower() + p[1:] for p in proteinas[1:]]
    return partes[0] if len(partes) == 1 else f"{', '.join(partes[:-1])} y {partes[-1]}"


def texto_desde_campos(campos: dict) -> str:
    """El texto del menú (el del mensaje de siempre) a partir de sus campos. Si la
    sopa no dice «sopa», se le antepone: así «se acabó la sopa» la sigue encontrando."""
    sopa = _limpiar_campo(campos.get(SOPA)).replace("\n", " ")
    if sopa and "sopa" not in palabras_texto(sopa):
        sopa = f"Sopa: {sopa}"
    lineas = [_limpiar_campo(campos.get(PLATO)).replace("\n", " "),
              sopa, unir_proteinas(proteinas_del_campo(campos.get(PROTEINA))),
              _limpiar_campo(campos.get(PRINCIPIO)).replace("\n", " ")]
    lineas += _limpiar_campo(campos.get(ACOMPANAMIENTOS)).split("\n")
    return "\n".join(l for l in lineas if l)


def campos_desde_texto(texto: str) -> dict:
    """Reparte un menú de texto libre en sus campos (menús guardados antes de los campos)."""
    lineas = [l.strip() for l in (texto or "").split("\n") if l.strip()]
    sopa = [l for l in lineas if "sopa" in palabras_texto(l)]
    platos = [l for l in lineas if l not in sopa]
    return {
        PLATO: "",
        SOPA: sopa[0] if sopa else "",
        PROTEINA: platos[0] if platos else "",
        PRINCIPIO: platos[1] if len(platos) > 1 else "",
        ACOMPANAMIENTOS: "\n".join(sopa[1:] + platos[2:]),
    }


def campos_del_menu(datos: dict) -> dict:
    """Los campos guardados de un menú; si se guardó como texto libre, repartido."""
    datos = datos or {}
    if any(c in datos for c in CAMPOS_MENU):
        return {c: _limpiar_campo(datos.get(c)) for c in CAMPOS_MENU}
    return campos_desde_texto(datos.get("texto") or "")


def componentes_de_menu(texto: str) -> dict:
    """`{"proteina": línea, "principio": línea}` del texto de un menú (las que haya)."""
    campos = campos_desde_texto(texto)
    return {t: campos[t] for t in (PROTEINA, PRINCIPIO) if campos[t]}


def _componente_agotado(linea: str, ingredientes: list[str]) -> bool:
    """«Pollo guisado con brócoli» se acabó si se marcó así o con una palabra que la
    nombra entera («pollo»). El nombre se guarda con 40 letras como máximo: un plato
    más largo, marcado con su botón, se reconoce por cómo empieza."""
    if not linea:
        return False
    corta = " ".join(_normalizar_texto(linea).split())[:40].strip()
    return (
        any(" ".join(_normalizar_texto(i).split()) == corta for i in ingredientes)
        or bool(_ingrediente_que_lleva(linea, ingredientes))
    )


def menus_reorganizados(franja, menu_dia, *, ingredientes=None) -> dict:
    """Cómo quedan los menús de hoy con lo que se acabó en esa franja.

    Si al Menú 2 se le acabó la proteína, el Menú 2 sale y el Menú 1 se ofrece con
    su principio o el del Menú 2 («Garbanzos o Plátano»). Si al Menú 1 se le acabó
    el principio, sale y el Menú 2 se ofrece con las dos proteínas. Devuelve:
    `{"agotados": {producto_id: lo que se acabó}, "opciones": {item_pk: {tipo: [alternativas]}},
      "componentes": [{item, nombre, proteina, principio, agotados: [tipos]}]}`."""
    vacio = {"agotados": {}, "opciones": {}, "componentes": []}
    if franja is None or menu_dia is None or not es_franja_de_almuerzo(franja):
        return vacio
    if ingredientes is None:
        ingredientes = ingredientes_agotados(fecha=menu_dia.fecha).get(franja.pk, [])
    componentes = []
    for item in franja.items_menu.filter(activo=True, adicional=False).order_by("orden", "id"):
        hoy = menu_dia.contenido_item(item)
        if not hoy["incluir"] or not es_menu_numerado(item.nombre):
            continue
        partes = campos_del_menu((menu_dia.contenido or {}).get(str(item.pk)))
        proteinas = proteinas_del_campo(partes.get(PROTEINA))
        if len(proteinas) > 1:
            # Varias proteínas en el mismo plato (bandeja paisa): el menú solo se
            # acaba si se acaban todas; si es una, va sin ella.
            sin = [p for p in proteinas if _componente_agotado(p, ingredientes)]
            sin_proteina = len(sin) == len(proteinas)
        else:
            sin = []
            sin_proteina = _componente_agotado(partes.get(PROTEINA, ""), ingredientes)
        componentes.append({
            "item": item, "nombre": item.nombre,
            PROTEINA: unir_proteinas(proteinas), PRINCIPIO: partes.get(PRINCIPIO, ""),
            "proteinas": proteinas,
            # Las que se acabaron de un plato con varias, mientras quede alguna.
            "va_sin": [] if sin_proteina else sin,
            "agotados": ([PROTEINA] if sin_proteina else []) + (
                [PRINCIPIO] if _componente_agotado(partes.get(PRINCIPIO, ""), ingredientes) else []
            ),
        })
    if not ingredientes:
        return {**vacio, "componentes": componentes}

    afectados = [c for c in componentes if c["agotados"]]
    quedan = [c for c in componentes if not c["agotados"]]
    opciones: dict = {}
    for menu in quedan:
        for tipo in (PROTEINA, PRINCIPIO):
            if not menu[tipo]:
                continue
            alternativas = [menu[tipo]]
            for afectado in afectados:
                # Lo que le quedó al menú afectado se ofrece en los que siguen.
                if tipo not in afectado["agotados"] and afectado[tipo]:
                    alternativas.append(afectado[tipo])
            alternativas = list(dict.fromkeys(alternativas))
            if len(alternativas) > 1:
                opciones.setdefault(menu["item"].pk, {})[tipo] = alternativas
    return {
        "agotados": {
            c["item"].producto_id: ", ".join(c[t] for t in c["agotados"])
            for c in afectados if c["item"].producto_id
        },
        "opciones": opciones,
        "componentes": componentes,
    }


def texto_menu_sin(texto: str, componente: dict) -> str:
    """El texto del menú sin las proteínas que se acabaron de un plato que trae
    varias: «Chicharrón, chorizo y huevo» → «Chicharrón y huevo»."""
    if not componente or not componente.get("va_sin"):
        return texto
    quedan = [p for p in componente["proteinas"] if p not in componente["va_sin"]]
    linea = componente[PROTEINA]
    return "\n".join(
        unir_proteinas(quedan) if l.strip() == linea else l for l in (texto or "").split("\n")
    )


def texto_menu_con_opciones(texto: str, opciones: dict) -> str:
    """El texto del menú con la proteína o el principio que ahora se escoge
    («Garbanzos» → «Garbanzos o Plátano»)."""
    if not opciones:
        return texto
    # La primera alternativa es la línea del propio menú: esa es la que se cambia.
    por_linea = {alternativas[0]: alternativas for alternativas in opciones.values()}
    return "\n".join(
        " o ".join(por_linea[linea.strip()]) if linea.strip() in por_linea else linea
        for linea in (texto or "").split("\n")
    )


INGREDIENTES_RAPIDOS = ("Carne", "Pollo")
MAX_SUGERENCIAS_SE_ACABO = 12


def sugerencias_se_acabo(franja) -> list[str]:
    """Botones «Se acabó: …» de «Se acabó hoy» para esa franja: en comidas rápidas
    la carne y el pollo; en helados, los sabores; en desayunos, las opciones que
    traen sus productos («pan o arepa»). En almuerzos van por menú (ver
    `menus_reorganizados`), así que aquí no hay."""
    from apps.pagos.negocios import CLAVE_FRANJA_RAPIDAS
    from apps.productos.models import Producto

    if franja.clave == CLAVE_FRANJA_RAPIDAS:
        return list(INGREDIENTES_RAPIDOS)
    if es_franja_de_almuerzo(franja):
        return []
    sabores = list(
        Sabor.objects.filter(franja=franja, disponible=True)
        .order_by("orden", "nombre").values_list("nombre", flat=True)
    ) if usa_sabores(franja) else []
    if sabores:
        return sabores
    ids = [i.producto_id for i in franja.items_menu.filter(activo=True) if i.producto_id]
    vistas = {}
    for producto in Producto.objects.filter(pk__in=ids, estado=Producto.Estado.ACTIVO, disponible=True):
        for grupo in intenciones.opciones_de_descripcion(getattr(producto, "descripcion", "") or ""):
            for alternativa in grupo:
                vistas.setdefault(alternativa, alternativa[:1].upper() + alternativa[1:])
    return list(vistas.values())[:MAX_SUGERENCIAS_SE_ACABO]


def _menus_sin_componente(fecha) -> dict[int, str]:
    """`{producto del menú: lo que se acabó}` de los menús de hoy que ya no salen
    porque se acabó su proteína o su principio."""
    ingredientes = ingredientes_agotados(fecha=fecha)
    if not ingredientes:
        return {}
    salida = {}
    for menu_dia in MenuDia.objects.filter(
        fecha=fecha, franja_id__in=list(ingredientes), estado=MenuDia.Estado.PUBLICADO,
    ).select_related("franja"):
        salida.update(menus_reorganizados(
            menu_dia.franja, menu_dia, ingredientes=ingredientes.get(menu_dia.franja_id, []),
        )["agotados"])
    return salida


def _franjas_de_menu() -> set:
    return set(Franja.objects.filter(tipo=Franja.Tipo.MENU).values_list("pk", flat=True))


def _ingrediente_del_item(item: dict, ingredientes: list[str], franjas_menu: set) -> str:
    """El ingrediente agotado que pide esta línea («de carne»), o "". No cuenta:
    - un producto que ES la carne o el pollo («Carne a la plancha»): tiene su propio
      interruptor en «Se acabó hoy»;
    - una nota en un menú de almuerzo («menú 1 con pollo»), salvo que el producto
      tenga esa opción en su descripción."""
    if not ingredientes or _ingrediente_que_lleva(item.get("nombre", ""), ingredientes):
        return ""
    ingrediente = _ingrediente_que_lleva(item.get("observaciones", ""), ingredientes)
    if not ingrediente:
        return ""
    en_sus_opciones = any(
        _ingrediente_que_lleva(alternativa, [ingrediente])
        for grupo in item.get("opciones") or [] for alternativa in grupo
    )
    return ingrediente if en_sus_opciones or item.get("franja_id") not in franjas_menu else ""


_SIN_ALGO = re.compile(r"\bsin\s+(?:la\s+|el\s+|los\s+|las\s+)?[a-zñ]+")


def _ingrediente_que_lleva(texto: str, ingredientes: list[str]) -> str:
    """El ingrediente agotado que nombra `texto` (nombre o nota de un producto), o "".
    Usa los sinónimos de siempre: churrasco y res son carne; pollo es pechuga.
    «Sin carne» no cuenta."""
    if not texto or not ingredientes:
        return ""
    dichas = _raices(_SIN_ALGO.sub(" ", _normalizar_texto(texto)))
    for ingrediente in ingredientes:
        raices = _raices(ingrediente)
        if raices and raices <= dichas:
            return ingrediente
    return ""


# Avisos de `_sin_opciones_agotadas`: lo que se le dice al cliente.
SOLO_QUEDA = "solo_queda"      # no dijo de qué: «solo me queda de pollo»
SE_CAMBIO = "se_cambio"        # pidió de carne: «aún me queda de pollo, te la dejé así»
ESCOGE_OTRA = "escoge_otra"    # pidió de carne y quedan varias: se le pregunta cuál


def _cambiar_lo_agotado(observaciones: str, agotada: str, ingrediente: str, queda: str) -> str:
    """«de carne» → «de pollo»: cambia en la nota la opción que se acabó por la que
    queda (y sus palabras: «carne desmechada»). Vacío en `queda`: solo la quita."""
    raices_ing = _raices(ingrediente)
    sobran = _raices(agotada) - _raices(queda)

    def _reemplazo(m):
        palabra = m.group(0)
        raices = _raices(palabra)
        if raices and raices <= raices_ing:
            return queda
        if raices and raices <= sobran:
            return ""
        return palabra

    nueva = re.sub(r"[^\W\d_]+", _reemplazo, observaciones)
    nueva = re.sub(r"\s{2,}", " ", nueva).strip(" ,;")
    return re.sub(r"\b(?:de|con)\s*$", "", nueva).strip(" ,;")


def _sin_opciones_agotadas(opciones: list[list[str]], observaciones: str,
                           ingredientes: list[str]) -> tuple[list[list[str]], str, list[tuple[str, str, str]]]:
    """«Pollo o carne desmechada» sin carne: no se ofrece. Devuelve (opciones que
    quedan, nota, avisos `(tipo, ingrediente, lo que queda)`):
    - no dijo de qué y queda una: va en la nota (SOLO_QUEDA, «solo me queda de pollo»).
    - pidió la que se acabó y queda una: se cambia en la nota (SE_CAMBIO).
    - pidió la que se acabó y quedan varias: se quita de la nota y se pregunta (ESCOGE_OTRA)."""
    if not ingredientes:
        return opciones, observaciones, []
    quedan, avisos = [], []
    for grupo in opciones:
        vivas = [a for a in grupo if not _ingrediente_que_lleva(a, ingredientes)]
        if len(vivas) == len(grupo) or not vivas:
            quedan.append(grupo)
            continue
        agotada = next(a for a in grupo if a not in vivas)
        ingrediente = _ingrediente_que_lleva(agotada, ingredientes)
        pidio_agotada = bool(_ingrediente_que_lleva(observaciones, [ingrediente]))
        if len(vivas) >= 2:
            quedan.append(vivas)
            if pidio_agotada:
                observaciones = _cambiar_lo_agotado(observaciones, agotada, ingrediente, "")
                avisos.append((ESCOGE_OTRA, ingrediente, ""))
        elif pidio_agotada:
            observaciones = _cambiar_lo_agotado(observaciones, agotada, ingrediente, vivas[0])
            avisos.append((SE_CAMBIO, ingrediente, vivas[0]))
        elif _normalizar_texto(vivas[0]) not in _normalizar_texto(observaciones):
            observaciones = ", ".join(x for x in (observaciones, vivas[0]) if x)
            avisos.append((SOLO_QUEDA, ingrediente, vivas[0]))
    return quedan, observaciones, avisos


def _menus_agotados_hoy() -> list[str]:
    """Los menús numerados de hoy que ya no se venden. Un menú que hoy no se ofrece
    (no marcado en «Menú de hoy») no cuenta como agotado."""
    franja, menu_dia = contenido_vigente()
    if franja is None or not franja.es_menu or menu_dia is None:
        return []
    agotados = productos_agotados(fecha=menu_dia.fecha)
    if not agotados:
        return []
    return [
        item.nombre
        for item in franja.items_menu.filter(activo=True, adicional=False).order_by("orden", "id")
        if item.producto_id in agotados and es_menu_numerado(item.nombre)
        and menu_dia.contenido_item(item)["incluir"]
    ]


def _aplicar_menus_agotados(datos: dict, candidatos: list[dict], texto: str) -> tuple[dict, str]:
    """«Un menú de cada uno» y el menú que se acabó los resuelve el código, no la IA:
    cuántos platos son y qué queda no se adivinan. Devuelve los datos ajustados y el
    aviso de lo agotado («solo queda el Menú 2»)."""
    quedan = [c["nombre"] for c in candidatos if es_menu_numerado(c["nombre"])]
    agotados = _menus_agotados_hoy()
    por_cada = intenciones.pide_de_cada_menu(texto)
    items = list(datos.get("items") or [])
    # «Uno de cada uno» sin decir «menú» solo cuenta si la IA también vio menús.
    habla_de_menus = any(p in palabras_texto(texto) for p in _PALABRAS_DE_MENU) or any(
        es_menu_numerado(it.get("nombre_catalogo") or "")
        or "bandeja" in _normalizar_texto(it.get("nombre_catalogo") or "")
        for it in items
    )
    if por_cada and habla_de_menus and "bandeja" not in palabras_texto(texto):
        notas = {
            it.get("nombre_catalogo"): it.get("observaciones") or ""
            for it in items if es_menu_numerado(it.get("nombre_catalogo") or "")
        }
        otros = [
            it for it in items
            if not es_menu_numerado(it.get("nombre_catalogo") or "")
            and "bandeja" not in _normalizar_texto(it.get("nombre_catalogo") or "")
        ]
        datos = {
            **datos, "intencion": "pedido", "dudas": [],
            "items": otros + [
                {"nombre_catalogo": nombre, "cantidad": por_cada, "observaciones": notas.get(nombre, "")}
                for nombre in quedan
            ],
        }
        pedidos = agotados
    else:
        numeros = intenciones.numeros_de_menu(texto)
        pedidos = [
            nombre for nombre in agotados
            if nombre in (datos.get("fuera_de_horario") or [])
            or set(re.findall(r"\d+", nombre)) & numeros
        ]
    if not pedidos:
        return datos, ""
    # Ya se le dice aquí: no se repite en el aviso de horario ni como «no lo hay».
    datos = {
        **datos,
        "fuera_de_horario": [n for n in datos.get("fuera_de_horario") or [] if n not in pedidos],
        "no_disponibles": [
            n for n in datos.get("no_disponibles") or []
            if not set(re.findall(r"\d+", n)) & {d for p in pedidos for d in re.findall(r"\d+", p)}
        ],
    }
    return datos, respuestas.texto_solo_quedan(pedidos, quedan)


def _es_sopa(nombre: str) -> bool:
    """«Sopa sola» sí; «Bandeja sin sopa» no."""
    tokens = palabras_texto(nombre)
    return "sopa" in tokens and "sin" not in tokens


def franjas_sin_sopa(*, agotados=None, fecha=None) -> set[int]:
    """Las franjas de menú cuyo producto de sopa se acabó: sus menús van sin sopa."""
    agotados = productos_agotados(fecha=fecha) if agotados is None else agotados
    if not agotados:
        return set()
    items = ItemMenu.objects.filter(activo=True, producto_id__in=agotados).select_related("franja")
    return {i.franja_id for i in items if _es_sopa(i.nombre) and i.franja.es_menu}


def especiales_fuera_del_menu(menu_dia) -> list[str]:
    """Especiales que no salen en el menú: apagados en Productos o en «Se acabó hoy»."""
    agotados = productos_agotados(fecha=menu_dia.fecha)
    return [
        e["nombre"] for e in menu_dia.especiales_limpios
        if e.get("producto_id") and e["producto_id"] in agotados
    ]


def texto_menu_vigente(franja, menu_dia) -> str:
    """El menú del día sin lo que se acabó y, si fue la sopa, con el aviso."""
    partes = _partes_menu_vigente(franja, menu_dia)
    if partes is None:
        return respuestas.texto_menu_del_dia(franja, menu_dia)
    bloques, especiales, avisos = partes
    if not bloques and not especiales:
        return respuestas.texto_menu_agotado(franja.nombre)
    return respuestas.texto_menu_del_dia(
        franja, menu_dia, bloques=bloques, especiales=especiales, aviso="\n\n".join(avisos)
    )


def textos_de_menus_de_hoy() -> dict:
    """`{producto_id: texto}` de lo que trae hoy cada ítem del menú de la franja
    abierta, ya sin lo que se acabó. Para «¿Cuál quieres? Menú 1 / Menú 2»: sin
    esto el cliente no sabía qué traía cada uno (26 nov)."""
    franja, menu_dia = contenido_vigente()
    if franja is None or menu_dia is None:
        return {}
    partes = _partes_menu_vigente(franja, menu_dia)
    bloques = menu_dia.bloques() if partes is None else partes[0]
    return {
        b["producto_id"]: (b.get("texto") or "").strip()
        for b in bloques if b.get("producto_id") and (b.get("texto") or "").strip()
    }


def _partes_menu_vigente(franja, menu_dia):
    """`(bloques, especiales, avisos)` del menú de hoy sin lo agotado, o None si
    no se acabó nada (va tal cual)."""
    agotados = productos_agotados(fecha=menu_dia.fecha)
    # Una proteína de la bandeja que se acabó no agota nada, pero el menú cambia.
    if not agotados and not ingredientes_agotados(fecha=menu_dia.fecha).get(getattr(franja, "pk", None)):
        return None
    sin_sopa = franja.pk in franjas_sin_sopa(agotados=agotados)
    reorganizado = menus_reorganizados(franja, menu_dia)
    opciones_por_producto = {
        c["item"].producto_id: reorganizado["opciones"].get(c["item"].pk, {})
        for c in reorganizado["componentes"]
    }
    componente_por_producto = {c["item"].producto_id: c for c in reorganizado["componentes"]}
    bloques, va_sin = [], []
    for bloque in menu_dia.bloques():
        if bloque.get("producto_id") in agotados:
            continue
        componente = componente_por_producto.get(bloque.get("producto_id"))
        if componente and componente["va_sin"]:
            bloque = {**bloque, "texto": texto_menu_sin(bloque.get("texto") or "", componente)}
            va_sin.append((bloque["titulo"], componente["va_sin"]))
        opciones = opciones_por_producto.get(bloque.get("producto_id"))
        if opciones:
            bloque = {**bloque, "texto": texto_menu_con_opciones(bloque.get("texto") or "", opciones)}
        if sin_sopa and es_menu_numerado(bloque["titulo"]):
            lineas = (bloque.get("texto") or "").split("\n")
            bloque = {**bloque, "texto": "\n".join(l for l in lineas if "sopa" not in palabras_texto(l))}
        bloques.append(bloque)
    especiales = [e for e in menu_dia.especiales_limpios if e.get("producto_id") not in agotados]
    avisos = []
    if reorganizado["agotados"]:
        avisos.append(respuestas.texto_se_acabo_del_menu(list(reorganizado["agotados"].values())))
    avisos += [respuestas.texto_menu_va_sin(titulo, sin) for titulo, sin in va_sin]
    if sin_sopa:
        avisos.append(respuestas.texto_no_hay_sopa(
            [b["titulo"] for b in bloques if es_menu_numerado(b["titulo"])]
        ))
    return bloques, especiales, avisos


def grupos_agotados(*, fecha=None) -> list[dict]:
    """Lo de la pantalla «Se acabó hoy», por franja. Solo lo que se vende hoy: lo
    desactivado o no disponible en Productos no aparece. La sopa va siempre y de
    primera, aunque la sopa sola no se ofrezca, porque de ella dependen los menús."""
    from apps.productos.models import Producto

    fecha = fecha or date.today()
    por_componente = _menus_sin_componente(fecha)
    marcados = _productos_marcados(fecha) | set(por_componente)
    atadas = _bandejas_de_menus_agotados(marcados)
    agotados = marcados | set(atadas)
    franjas = franjas_activas()
    items_por_franja = {
        franja.pk: [
            i for i in franja.items_menu.filter(activo=True).order_by("orden", "id") if i.producto_id
        ]
        for franja in franjas
    }
    menus = {
        m.franja_id: m for m in MenuDia.objects.filter(fecha=fecha, franja__in=[f.pk for f in franjas])
    }
    ids = {i.producto_id for items in items_por_franja.values() for i in items}
    for menu_dia in menus.values():
        ids |= {e["producto_id"] for e in menu_dia.especiales_limpios if e.get("producto_id")}
    vendibles = {
        p.pk: p for p in Producto.objects.filter(
            pk__in=ids, estado=Producto.Estado.ACTIVO, disponible=True
        )
    } if ids else {}

    grupos = []
    for franja in franjas:
        menu_dia = menus.get(franja.pk)
        filas, vistos = [], set()

        def _agregar(producto_id, nombre, etiqueta="", es_sopa=False):
            if producto_id in vendibles and producto_id in vistos:
                # Dos renglones enlazados al mismo producto («oreo» y «Queso con
                # bocadillo»): van juntos, porque se agotan juntos. Antes el segundo
                # no aparecía.
                fila = next(f for f in filas if f["producto_id"] == producto_id)
                if nombre not in fila["nombres"]:
                    fila["nombres"].append(nombre)
                    fila["nombre"] = " · ".join(fila["nombres"])
                    fila["compartido"] = True
                return
            if producto_id in vendibles:
                vistos.add(producto_id)
                filas.append({
                    "nombres": [nombre], "compartido": False,
                    "producto_id": producto_id, "nombre": nombre, "etiqueta": etiqueta,
                    "precio": vendibles[producto_id].precio, "agotado": producto_id in agotados,
                    "es_sopa": es_sopa, "se_acabo_con": atadas.get(producto_id, ""),
                    # Menú que sale porque se le acabó la proteína o el principio.
                    "se_acabo_por": por_componente.get(producto_id, ""),
                })

        for item in items_por_franja[franja.pk]:
            es_sopa = franja.es_menu and _es_sopa(item.nombre)
            if franja.es_menu and not (item.adicional or es_sopa):
                incluido = menu_dia.contenido_item(item)["incluir"] if menu_dia else not item.opcional
                if not incluido:
                    continue
            _agregar(item.producto_id, item.nombre, "adicional" if item.adicional else "", es_sopa)
        for especial in (menu_dia.especiales_limpios if menu_dia else []):
            _agregar(especial.get("producto_id"), especial["nombre"], "especial")
        if filas:
            # Primero la sopa; después los menús y lo demás, y al final los adicionales.
            filas.sort(key=lambda f: (not f["es_sopa"], f["etiqueta"] == "adicional"))
            grupos.append({
                "franja": franja, "filas": filas,
                "agotados": sum(1 for f in filas if f["agotado"]),
            })
    return grupos


# --------------------------------------------------------------------------- #
#  Fase 4 — catálogo vigente para la IA
# --------------------------------------------------------------------------- #
def catalogo_vigente(*, momento=None) -> list[dict]:
    """Lo que se puede pedir AHORA MISMO: los ítems de menú de hoy que están
    incluidos + los especiales de hoy, cada uno con su `producto_id` real.
    Vacío si no hay franja de menú vigente o el menú de hoy no está publicado
    (así la IA nunca ofrece algo que el bot no puede vender).

    En franjas de tipo «imagen» (comidas rápidas, desayunos) no hay menú del
    día: se venden sus productos asignados que estén activos y disponibles,
    con el precio de Productos. Cada ítem dice si `lleva_salsas` / `lleva_sabores`.

    A eso se suman los productos de las franjas complementarias abiertas
    (helados de todo el día), así un pedido puede mezclar ambos."""
    franja, menu_dia = contenido_vigente(momento=momento)
    catalogo = _catalogo_principal(franja, menu_dia)
    nombres = {c["nombre"] for c in catalogo}
    for comp in complementarias_vigentes(momento=momento):
        for item in _catalogo_franja_productos(comp):
            if item["nombre"] not in nombres:
                nombres.add(item["nombre"])
                catalogo.append(item)
    # Lo que se acabó hoy no se puede pedir, aunque el cliente lo haya visto en el
    # menú hace un rato. `opciones_otro_horario` lo marca como agotado.
    agotados = productos_agotados(fecha=(momento or timezone.now()).date())
    return [c for c in catalogo if c["producto_id"] not in agotados] if agotados else catalogo


def _catalogo_principal(franja: Franja | None, menu_dia) -> list[dict]:
    if franja is None:
        return []
    if not franja.es_menu:
        return _catalogo_franja_productos(franja)
    if menu_dia is None or menu_dia.estado != MenuDia.Estado.PUBLICADO:
        return []

    catalogo = []
    # Se acabó la proteína o el principio de un menú: el que queda se ofrece con las
    # dos opciones, y el bot le pregunta al cliente cuál quiere (como «pan o arepa»).
    menus_hoy = menus_reorganizados(franja, menu_dia)
    reorganizado = menus_hoy["opciones"]
    componentes = {c["item"].pk: c for c in menus_hoy["componentes"]}
    for item in franja.items_menu.filter(activo=True, adicional=False).order_by("orden", "id"):
        if not item.producto_id:
            continue
        hoy = menu_dia.contenido_item(item)
        if not hoy["incluir"]:
            continue
        opciones = reorganizado.get(item.pk, {})
        # La bandeja que va sin chorizo: la IA no debe prometer el chorizo.
        texto = texto_menu_con_opciones(texto_menu_sin(hoy["texto"], componentes.get(item.pk)), opciones)
        entrada = {
            "nombre": item.nombre, "precio": item.precio, "producto_id": item.producto_id,
            "lleva_salsas": item.lleva_salsas, "franja_id": franja.pk,
            # Lo que trae hoy: sin esto, «chuleta» solo coincidía con un especial.
            "contenido": ", ".join(texto.split("\n")),
        }
        if opciones:
            entrada["descripcion"] = ", ".join(" o ".join(alternativas) for alternativas in opciones.values())
        componente = componentes.get(item.pk)
        if componente:
            # Para decidir el menú por lo que nombra el cliente («carne asada, lenteja»).
            entrada[PROTEINA] = componente[PROTEINA]
            entrada[PRINCIPIO] = componente[PRINCIPIO]
        catalogo.append(entrada)

    for especial in menu_dia.especiales_limpios:
        if not especial.get("producto_id"):
            continue
        catalogo.append({
            "nombre": especial["nombre"],
            "precio": especial.get("precio") or 0,
            "producto_id": especial["producto_id"],
            "lleva_salsas": False,
            "franja_id": franja.pk,
            "especial": True,
        })

    # Adicionales (huevo, porción de arroz…): se venden aparte al precio de
    # Productos, solo si están activos y disponibles.
    nombres = {c["nombre"] for c in catalogo}
    for entrada in _catalogo_franja_productos(franja, solo_adicionales=True):
        if entrada["nombre"] not in nombres:
            catalogo.append({**entrada, "adicional": True})
    return catalogo


def _catalogo_franja_productos(franja: Franja, *, solo_adicionales: bool = False) -> list[dict]:
    """Productos enlazados a la franja que se pueden vender ya (activos y
    disponibles en Productos). En franjas de menú solo cuentan los adicionales."""
    from apps.productos.models import Producto

    items = franja.items_menu.filter(activo=True).order_by("orden", "id")
    if solo_adicionales:
        items = items.filter(adicional=True)
    items = [i for i in items if i.producto_id]
    vendibles = {
        p.pk: p
        for p in Producto.objects.filter(
            pk__in=[i.producto_id for i in items],
            estado=Producto.Estado.ACTIVO,
            disponible=True,
        )
    }
    sabores = sabores_disponibles(franja=franja) if any(i.lleva_sabores for i in items) else []
    catalogo = []
    for item in items:
        if item.producto_id not in vendibles:
            continue
        if item.lleva_sabores and not sabores:
            continue  # sin sabores disponibles hoy, no se puede vender
        entrada = {
            "nombre": item.nombre,
            "precio": vendibles[item.producto_id].precio,
            "producto_id": item.producto_id,
            "lleva_salsas": item.lleva_salsas,
            "franja_id": franja.pk,
        }
        # En el bot puede llamarse distinto («Arepa con huevo» es la «Arepa rellena de
        # desayuno»): el cliente puede pedirlo por cualquiera de los dos nombres.
        nombre_producto = getattr(vendibles[item.producto_id], "nombre", "") or ""
        if nombre_producto and _clave_nombre(nombre_producto) != _clave_nombre(item.nombre):
            entrada["nombre_producto"] = nombre_producto
        # «Incluye pan o arepa, chocolate o jugo»: así la IA sabe que «con
        # arepa» es una opción del producto y no otro producto aparte.
        descripcion = (vendibles[item.producto_id].descripcion or "").strip()
        if descripcion:
            entrada["descripcion"] = descripcion
        if item.lleva_sabores:
            entrada.update(lleva_sabores=True, sabores=sabores)
        catalogo.append(entrada)
    return catalogo


def _sabores_acabados_hoy(franja, nombres: list[str]) -> set[str]:
    """Los sabores que se marcaron en «Se acabó hoy» (vuelven solos mañana; el
    interruptor del sabor es para lo que no se vende hasta nuevo aviso)."""
    acabados = ingredientes_agotados().get(getattr(franja, "pk", franja), [])
    return {n for n in nombres if acabados and _ingrediente_que_lleva(n, acabados)}


def usa_sabores(franja) -> bool:
    """¿Algún producto activo de la franja se pide por sabor («Sabores» marcado)? Si
    cada sabor ya es su propio producto, los sabores guardados no cuentan: el bot no
    los nombra y la pantalla no los muestra."""
    return ItemMenu.objects.filter(
        franja_id=getattr(franja, "pk", franja), activo=True, lleva_sabores=True,
    ).exists()


def sabores_disponibles(*, franja) -> list[str]:
    if not usa_sabores(franja):
        return []
    nombres = list(
        Sabor.objects.filter(franja=franja, disponible=True)
        .order_by("orden", "nombre").values_list("nombre", flat=True)
    )
    acabados = _sabores_acabados_hoy(franja, nombres)
    return [n for n in nombres if n not in acabados]


def sabores_agotados(*, franja) -> list[str]:
    if not usa_sabores(franja):
        return []
    todos = list(Sabor.objects.filter(franja=franja).order_by("orden", "nombre").values_list("nombre", "disponible"))
    acabados = _sabores_acabados_hoy(franja, [n for n, _ in todos])
    return [n for n, disponible in todos if not disponible or n in acabados]


def opciones_otro_horario(*, momento=None, catalogo: list[dict] | None = None) -> list[dict]:
    """Lo que existe pero NO se puede pedir ahora: los productos de las otras
    franjas (y el nombre de cada franja, ej. «Almuerzo»), más lo agotado de la
    franja vigente. Así, si piden una hamburguesa al mediodía, el bot puede
    decir cuándo se vende en vez de «no hay servicio».

    Cada opción: ``{"nombre": str, "franja": Franja, "agotado": bool}``.
    """
    from apps.productos.models import Producto

    momento = momento or timezone.now()
    if catalogo is None:
        catalogo = catalogo_vigente(momento=momento)
    vigentes = {c["nombre"] for c in catalogo}
    franja_actual, menu_actual = contenido_vigente(momento=momento)
    agotados_hoy = productos_agotados(fecha=momento.date())
    abiertas = {f.pk for f in complementarias_vigentes(momento=momento)}
    if franja_actual is not None:
        abiertas.add(franja_actual.pk)
    con_catalogo = {c.get("franja_id") for c in catalogo}
    franjas = {f.pk: f for f in franjas_activas()}

    items = [
        i for i in ItemMenu.objects.filter(franja_id__in=franjas, activo=True)
        .order_by("orden", "id")
        if i.producto_id and i.nombre not in vigentes
    ]
    ids = [i.producto_id for i in items]
    vendibles = {
        p.pk: p for p in Producto.objects.filter(
            pk__in=ids, estado=Producto.Estado.ACTIVO, disponible=True
        )
    } if ids else {}

    opciones = [
        {"nombre": f.nombre, "franja": f, "agotado": False}
        for f in franjas.values() if f.pk not in abiertas
    ]
    for item in items:
        franja = franjas[item.franja_id]
        abierta = franja.pk in abiertas
        if abierta and franja.pk not in con_catalogo and item.producto_id not in agotados_hoy:
            continue  # menú de hoy sin publicar: no es «agotado», es «sin servicio»
        opciones.append({
            "nombre": item.nombre,
            "franja": franja,
            "agotado": abierta or item.producto_id not in vendibles or item.producto_id in agotados_hoy,
            "producto_id": item.producto_id,
            "descripcion": getattr(vendibles.get(item.producto_id), "descripcion", "") or "",
            "nombre_producto": getattr(vendibles.get(item.producto_id), "nombre", "") or "",
        })
    # Los especiales de hoy no son ítems de la franja: se agregan los que se acabaron.
    for especial in (menu_actual.especiales_limpios if menu_actual and agotados_hoy else []):
        if especial.get("producto_id") in agotados_hoy:
            opciones.append({
                "nombre": especial["nombre"], "franja": franja_actual, "agotado": True,
                "producto_id": especial["producto_id"], "descripcion": "",
            })
    return opciones


def _nombres_del_producto(candidato: dict) -> list[str]:
    """El nombre en el bot y, si es otro, el que tiene en Productos."""
    return [n for n in (candidato["nombre"], candidato.get("nombre_producto")) if n]


# Palabras del nombre de un producto que solo dicen en qué horario se vende.
_RAICES_DE_HORARIO = {"desay", "almue", "comid", "rapid", "noche", "tarde", "manan", "medio"}


def _misma_familia(dicho: str, pariente: dict, candidatos: list[dict]) -> list[dict]:
    """El único producto que trae todas las palabras que dijo el cliente más los
    otros que empiezan por la misma palabra («hamburguesa»), del más barato al más
    caro. Si el producto añade algo que el cliente no dijo («doble carne»), los otros
    también pueden ser lo que quiere. Lista de uno = no hay con qué confundirlo."""
    palabras = _clave_nombre(dicho).split()
    dichas = _raices(_clave_nombre(dicho))
    # «Arepa rellena de desayuno» solo agrega el horario: es la que pidió.
    agrega = min((_raices(_clave_nombre(n)) - dichas - _RAICES_DE_HORARIO
                  for n in _nombres_del_producto(pariente)), key=len)
    if not palabras or not agrega:
        return [pariente]
    cabeza = palabras[0][:5]
    familia = [
        c for c in candidatos
        if c is pariente or any(
            (_clave_nombre(n).split() or [""])[0][:5] == cabeza for n in _nombres_del_producto(c)
        )
    ]
    return sorted(familia, key=lambda c: (c.get("precio") or 0, c["nombre"]))


def _dice_un_nombre(raices: set[str]) -> bool:
    """Un número solo no nombra un producto: de «Menú 1» queda «1» (la palabra menú
    no cuenta), y eso no significa que sea «Bandeja menu 1»."""
    return any(not r.isdigit() for r in raices)


# Palabras que no dicen qué producto es («jugo adicional», «porción de arroz»).
_RAICES_GENERICAS = {"adici", "extra", "porci", "orden", "media", "grand", "peque"}


def _otro_horario_que_si_hay(datos: dict, candidatos: list[dict], texto: str) -> dict:
    """«Dos desayunos completos… y adicional dos jugos» (30 nov): la IA puso «jugo
    adicional» (el del almuerzo) en «fuera de horario» y el bot dijo que los jugos
    son de almuerzo, aunque el desayuno vende «Jugo de naranja». Si lo que nombró es
    un solo producto de la franja abierta (misma palabra principal), es ese."""
    fuera = datos.get("fuera_de_horario") or []
    if not fuera or datos.get("intencion") not in ("pedido", "corregir_pedido"):
        return datos
    dichas = _raices_plato(texto) | {p for p in palabras_texto(texto) if p.isdigit()}
    items, quedan = list(datos.get("items") or []), []
    for nombre in fuera:
        palabras_nombre = [
            p for p in re.findall(r"[^\W_]+", _normalizar_texto(nombre))
            if p.isdigit() or (len(p) >= 4 and p.isalpha())
        ]
        propias = [p if p.isdigit() else p[:5] for p in palabras_nombre if p[:5] not in _RAICES_GENERICAS]
        principal = propias[0] if propias and not propias[0].isdigit() else None
        # «Caldo de papa» (agotado o de otra hora) no es el «Caldo de costilla» de ahora,
        # ni el «Menú 1» agotado es el Menú 2: si el cliente dijo lo que distingue a ese
        # producto, se queda su aviso.
        dijo_la_variante = bool(set(propias[1:]) & dichas)
        parientes = [] if principal is None or principal not in dichas or dijo_la_variante else [
            c for c in candidatos
            if any((_normalizar_texto(n).split() or [""])[0][:5] == principal for n in _nombres_del_producto(c))
        ]
        if len(parientes) != 1:
            quedan.append(nombre)
            continue
        if not any(_clave_nombre(it.get("nombre_catalogo") or "") == _clave_nombre(parientes[0]["nombre"])
                   for it in items):
            items.append({
                "nombre_catalogo": parientes[0]["nombre"],
                "cantidad": _cantidad_dicha(texto, parientes[0]["nombre"]),
                "observaciones": "",
            })
    return {**datos, "items": items, "fuera_de_horario": quedan}


def _hora_pedida(datos: dict):
    """La hora que pidió («a las 9», «después de las 9») como `time`, o None."""
    if datos.get("entrega_tipo") not in ("a_las", "despues"):
        return None
    try:
        return datetime.strptime((datos.get("entrega_hora") or "").strip(), "%H:%M").time()
    except ValueError:
        return None


def _pedido_para_mas_tarde(datos: dict, otros: list[dict], momento, texto: str) -> tuple[dict, str, list[dict]]:
    """Pide algo de una franja que abre MÁS TARDE HOY («un caldo de costilla, a las 9
    lo espero» a las 8:15; 28 nov: el bot solo repetía el horario). Si lo quiere para
    la hora de apertura o después, se toma desde ya con esa hora de entrega; si no dice
    hora (o es antes), se le dice a qué hora empieza y que puede pedirlo para esa hora.
    Devuelve (datos, aviso, catálogo de esa franja para resolver los ítems)."""
    fuera = datos.get("fuera_de_horario") or []
    if not fuera or datos.get("intencion") not in ("pedido", "corregir_pedido"):
        return datos, "", []
    por_clave = {_clave_nombre(o["nombre"]): o for o in otros if not o.get("agotado") and o.get("producto_id")}
    hoy, aperturas, tarde = momento.date(), {}, []
    for nombre in fuera:
        opcion = por_clave.get(_clave_nombre(nombre))
        if opcion is None:
            continue
        franja = opcion["franja"]
        if franja.pk not in aperturas:
            ajustes = ajustes_por_fecha(franjas=[franja], desde=hoy)
            aperturas[franja.pk] = proxima_apertura(franja, momento, ajustes.get(franja.pk))
        apertura = aperturas[franja.pk]
        if apertura is not None and apertura.date() == hoy and apertura > momento:
            tarde.append((nombre, opcion, apertura))
    if not tarde:
        return datos, "", []
    apertura = max(a for _, _, a in tarde)
    hora = _hora_pedida(datos)
    nombres_tarde = [n for n, _, _ in tarde]
    quedan = [n for n in fuera if n not in nombres_tarde]
    if hora is None or hora < apertura.time():
        franja = tarde[0][1]["franja"]
        aviso = respuestas.texto_pedido_para_mas_tarde(
            nombres_tarde, franja.nombre, apertura.time(), hora_pedida=hora,
        )
        return {**datos, "fuera_de_horario": quedan}, aviso, []
    futuro = catalogo_vigente(momento=apertura)
    por_producto = {c["producto_id"]: c for c in futuro}
    items = list(datos.get("items") or [])
    for nombre, opcion, _ in tarde:
        candidato = por_producto.get(opcion["producto_id"])
        if candidato is None:
            quedan.append(nombre)
            continue
        items.append({"nombre_catalogo": candidato["nombre"],
                      "cantidad": _cantidad_dicha(texto, candidato["nombre"]), "observaciones": ""})
    return {**datos, "items": items, "fuera_de_horario": quedan}, "", futuro


def _sin_confundibles(otros: list[dict], candidatos: list[dict], texto: str) -> list[dict]:
    """Quita de lo que «no se puede pedir ahora» lo que se confunde con un producto
    de la franja abierta: a las 8 am «arepa rellena» es la «Arepa rellena de
    desayuno», no la «Arepa rellena» de la noche, aunque el nombre exacto sea el de
    la otra. Sigue en la lista si el cliente nombra algo que solo trae aquella
    («arepa rellena de pollo»). Lo decide el código: la franja abierta manda."""
    dichas = _raices_plato(texto)
    # Lo agotado de la franja abierta también cuenta: quien pide «arepa rellena» a
    # las 8 am debe saber que se acabó la de desayuno, no a qué hora abre la noche.
    franjas_abiertas = {c.get("franja_id") for c in candidatos}
    agotados_abiertos = [
        o for o in otros
        if o.get("agotado") and o.get("producto_id") and o["franja"].pk in franjas_abiertas
    ]

    def _se_confunde(opcion: dict) -> bool:
        # Lo agotado se le dice siempre: «Menú 1» no es «Bandeja menu 1».
        if opcion.get("agotado") or not opcion.get("producto_id"):
            return False
        raices = _raices(opcion["nombre"])
        parientes = [
            c for c in (*candidatos, *agotados_abiertos)
            if _dice_un_nombre(raices) and any(raices < _raices(n) for n in _nombres_del_producto(c))
        ]
        if not parientes:
            return False
        de_los_parientes = set().union(*(
            _raices_plato(f"{' '.join(_nombres_del_producto(c))} {c.get('descripcion') or ''}")
            for c in parientes
        ))
        de_la_opcion = _raices_plato(f"{opcion['nombre']} {opcion.get('descripcion') or ''}")
        propias = _raices_plato(opcion.get("descripcion") or "") - de_los_parientes - {"o"}
        # «Huevos rancheros» en la arepa que trae huevo: «rancheros» es cómo los quiere,
        # aunque la otra arepa lleve salchicha ranchera.
        preparacion = intenciones.raices_que_siguen(de_los_parientes - de_la_opcion, texto)
        return not propias & (dichas - preparacion)

    return [o for o in otros if not _se_confunde(o)]


def aviso_fuera_de_horario(*, nombres: list[str] | None, opciones: list[dict],
                           momento=None) -> str:
    """Texto con el horario (y si hay hoy) de lo que la IA marcó como
    «fuera_de_horario». Solo cuenta lo que coincide EXACTO con `opciones`.
    Vacío si no hay nada que avisar."""
    momento = momento or timezone.now()
    grupos: dict = {}  # (franja_id, agotado) -> aviso, en orden de aparición
    for nombre in nombres or []:
        for op in (o for o in opciones if o["nombre"] == (nombre or "").strip()):
            aviso = grupos.setdefault(
                (op["franja"].pk, op["agotado"]),
                {"nombres": [], "franja": op["franja"], "agotado": op["agotado"]},
            )
            if op["nombre"] not in aviso["nombres"]:
                aviso["nombres"].append(op["nombre"])
    if not grupos:
        return ""

    franjas = {a["franja"].pk: a["franja"] for a in grupos.values()}
    ajustes = ajustes_por_fecha(franjas=list(franjas.values()), desde=momento.date())
    for aviso in grupos.values():
        aviso["proxima"] = proxima_apertura(
            aviso["franja"], momento, ajustes.get(aviso["franja"].pk)
        )
    return respuestas.texto_fuera_de_horario(list(grupos.values()), momento)


def franja_abierta_sin_productos(*, momento=None) -> Franja | None:
    """La franja de tipo «imagen» (desayunos, comidas rápidas) abierta ahora
    que no tiene ningún producto vendible enlazado, o None. Es un error de
    configuración: está abierta pero el bot no tiene nada que vender, así que
    no debe responder «no hay servicio»."""
    franja, _ = contenido_vigente(momento=momento)
    if franja is None or franja.es_menu:
        return None
    return None if _catalogo_franja_productos(franja) else franja


def _traspasar_franja_sin_productos(*, conversacion: Conversacion, franja: Franja) -> str:
    """El cliente quiere pedir de una franja abierta sin productos enlazados:
    que lo atienda una persona (no se pierde el pedido) y avisarle al personal
    qué falta configurar."""
    logger.warning("Franja «%s» abierta sin productos enlazados; pedido de %s pasa a humano.",
                   franja.nombre, conversacion.numero)
    traspasar_a_humano(
        conversacion=conversacion,
        motivo=(f"Quiere pedir de «{franja.nombre}», pero la franja no tiene productos "
                "enlazados (WhatsApp → Franjas → Productos)."),
    )
    return "traspaso"


def salsas_vigentes(*, momento=None) -> list[str]:
    """Salsas que ofrece la franja vigente (o la lista por defecto)."""
    franja, _ = contenido_vigente(momento=momento)
    if franja is not None and franja.lista_salsas:
        return franja.lista_salsas
    return [s.strip() for s in Franja._meta.get_field("salsas").default.split(",")]


def metodos_pago_bot() -> list[tuple[int, str]]:
    """Medios de pago que el bot ofrece, en el orden en que se listan."""
    return list(
        MetodoPago.objects.filter(estado=MetodoPago.Estado.ACTIVO)
        .order_by("id")
        .values_list("id", "nombre")
    )


# --------------------------------------------------------------------------- #
#  Fase 4 — borrador de pedido
# --------------------------------------------------------------------------- #
def obtener_borrador_abierto(conversacion: Conversacion) -> BorradorPedido | None:
    return (
        BorradorPedido.objects.filter(conversacion=conversacion)
        .exclude(estado__in=[BorradorPedido.Estado.CONFIRMADO, BorradorPedido.Estado.CANCELADO])
        .order_by("-creado_en")
        .first()
    )


def _contexto_borrador(borrador: BorradorPedido | None) -> str:
    if not borrador or not borrador.items:
        return ""
    lineas = []
    for it in borrador.items:
        linea = f"{it.get('cantidad', 0)}x {it.get('nombre', '')}"
        if (it.get("observaciones") or "").strip():
            linea += f" ({it['observaciones']})"
        if not it.get("opciones_ok", True):
            linea += f" — falta elegir: {it.get('falta_elegir', '')}"
        if it.get("aclarar_menu"):
            linea += f" — falta aclarar si es especial o del {it['aclarar_menu']['nombre']}"
        if it.get("aclarar_opciones"):
            nombres = ", ".join(o["nombre"] for o in it["aclarar_opciones"])
            linea += f" — falta aclarar cuál de estos productos quiere: {nombres}"
        lineas.append(linea)
    return "El cliente ya tiene en su pedido: " + ", ".join(lineas) + "."


def _clave_nombre(nombre: str) -> str:
    """Nombre comparable: sin precio/notas pegados al final, comillas,
    mayúsculas, tildes ni espacios de sobra. «Menú 1 ($14000.00)» → «menu 1»."""
    limpio = re.split(r"\s+[—–-]\s+|\s*\(|\s*\$", nombre or "", maxsplit=1)[0]
    limpio = limpio.strip().strip("«»\"'“”*").strip()
    return " ".join(_normalizar_texto(limpio).split())


# Palabras que no ayudan a saber CUÁL especial pidió («un especial de carne»):
# genéricas y de preparación (asada, plancha…), que se repiten entre especiales.
_PALABRAS_GENERICAS_ESPECIAL = {
    "especial", "especiales", "del", "dia", "de", "la", "el", "los", "las", "un", "una",
    "uno", "con", "al", "a", "en", "y", "plato", "porcion", "menu", "me", "quiero",
    "asada", "asado", "asadas", "plancha", "frita", "frito", "apanada", "apanado",
    "sudada", "sudado", "guisada", "guisado", "bbq", "salsa",
}
# Se compara por raíz (5 letras: «costillas» ≈ «costillitas») y con sinónimos.
_SINONIMOS_ESPECIAL = {
    "pollo": "pechu", "res": "carne",
    "churrasco": "carne", "churrascos": "carne", "churasco": "carne", "churascos": "carne",
}


def _raices(texto: str) -> set[str]:
    raices = set()
    for palabra in _normalizar_texto(texto).replace("(", " ").split():
        # «¿tienes churrasco?»: el signo no es parte de la palabra.
        palabra = palabra.strip("¿?¡!.,;:")
        if not palabra or palabra in _PALABRAS_GENERICAS_ESPECIAL or palabra.startswith("$"):
            continue
        raices.add(_SINONIMOS_ESPECIAL.get(palabra, palabra[:5]))
    return raices


def _especial_por_palabras(nombre: str, candidatos: list[dict]) -> dict | None:
    """«especial de carne», «una carne especial», «carne asada» → el especial
    del día cuyo nombre lleva esa palabra («Carne a la plancha»); «especial de
    pollo» → «Pechuga asada». Solo si hay exactamente uno; si coinciden varios
    o ninguno, no adivina."""
    especiales = [c for c in candidatos if c.get("especial")]
    pedidas = _raices(nombre)
    if not especiales or not pedidas:
        return None
    coinciden = [c for c in especiales if pedidas & _raices(c["nombre"])]
    return coinciden[0] if len(coinciden) == 1 else None


_PALABRAS_VACIAS_PLATO = {"de", "del", "la", "el", "los", "las", "un", "una", "uno", "con", "al", "a", "en", "y"}
_PALABRAS_DE_MENU = {"menu", "menus", "almuerzo", "almuerzos", "corrientazo"}


def _raices_plato(texto: str) -> set[str]:
    return {p[:5] for p in palabras_texto(texto) if p not in _PALABRAS_VACIAS_PLATO}


def _menus_que_traen(especial: dict, texto: str, candidatos: list[dict]) -> list[dict]:
    """Menús que traen lo que el cliente nombró de este especial. «Carne a la
    plancha» no coincide con un menú de «carne molida»: nombró también «plancha»."""
    nombradas = _raices_plato(especial["nombre"]) & _raices_plato(texto)
    if not nombradas:
        return []
    return [c for c in candidatos if c.get("contenido") and nombradas <= _raices_plato(c["contenido"])]


def _unico_con_ese_nombre(nombre: str, candidatos: list[dict]) -> dict | None:
    """«Churrasco» cuando la carne no es especial hoy, sino un adicional: el único
    producto que se llama igual, contando los sinónimos. Con varios, no adivina."""
    dichas = _raices(_clave_nombre(nombre))
    iguales = [
        c for c in candidatos
        if dichas and any(_raices(_clave_nombre(n)) == dichas for n in _nombres_del_producto(c))
    ]
    return iguales[0] if len(iguales) == 1 else None


def _menu_con_ese_plato(nombre: str, candidatos: list[dict], texto: str) -> dict | None:
    """La IA dice «Bandeja paisa», que no es un producto, y hoy el Menú 1 trae
    «Bandeja paisa»: es ese menú, no «no lo tengo». Pide dos palabras o más, y que
    las haya dicho el cliente: «y un aguacate» no es un menú que traiga aguacate."""
    raices = _raices_plato(_clave_nombre(nombre))
    if len(raices) < 2 or not raices <= _raices_plato(texto):
        return None
    menus = [c for c in candidatos if c.get("contenido") and raices <= _raices_plato(c["contenido"])]
    return menus[0] if len(menus) == 1 else None


def _menu_o_especial(candidato: dict, texto: str, candidatos: list[dict]) -> tuple[dict, dict | None]:
    """El mismo plato puede estar hoy en un menú y de especial (pechuga asada).
    Devuelve `(candidato, menu_por_aclarar)`, sin depender de lo que eligió la IA:
    - dijo «especial»: lo que eligió la IA.
    - nombró un acompañamiento de ese menú («con lenteja»): el menú.
    - dijo «menú» y la IA eligió un menú: ese menú.
    - si no, no se adivina: queda el especial con `menu_por_aclarar` y se le pregunta."""
    if not texto or "especial" in _normalizar_texto(texto):
        return candidato, None
    if candidato.get("especial"):
        especial = candidato
        menus = _menus_que_traen(especial, texto, candidatos)
        if len(menus) != 1:
            return candidato, None
        menu = menus[0]
    elif candidato.get("contenido"):
        menu = candidato
        especiales = [
            c for c in candidatos
            if c.get("especial") and menu in _menus_que_traen(c, texto, candidatos)
        ]
        if len(especiales) != 1 or palabras_texto(texto) & _PALABRAS_DE_MENU:
            return candidato, None
        especial = especiales[0]
    else:
        return candidato, None
    acompanamientos = _raices_plato(menu["contenido"]) - _raices_plato(especial["nombre"])
    if acompanamientos & _raices_plato(texto):
        return menu, None
    return especial, menu


def _raiz_del_nombre(nombre: str) -> str:
    """La palabra que nombra al producto: «Caldo de costilla» → «caldo»."""
    utiles = [p for p in _clave_nombre(nombre).split() if p not in _PALABRAS_VACIAS_PLATO]
    return utiles[0][:5] if utiles else ""


def _anotar_lo_incluido(principal: dict, parte: dict) -> None:
    """La línea de más pasa a ser nota de cocina del plato que ya la incluye."""
    previa = principal.get("observaciones") or ""
    nota = parte["nombre"].lower()
    if parte.get("observaciones"):
        nota += f" ({parte['observaciones']})"
    if _raiz_del_nombre(parte["nombre"]) not in _raices_plato(previa):
        principal["observaciones"] = ", ".join(x for x in (previa, nota) if x)
    _marcar_opciones(principal)


def _plegar_lo_incluido(items: list[dict], candidatos: list[dict], texto: str) -> list[dict]:
    """«Desayuno completo caldo de costilla huevos pericos» es un solo plato,
    aunque la IA devuelva también «Caldo de costilla». Si la descripción del plato
    incluye ese producto y el cliente lo nombra después, sin cantidad propia ni
    «aparte», pasa a ser nota del plato y no se cobra de más. Lo decide el código
    porque la IA no siempre sigue esa regla. Un adicional nunca entra aquí."""
    if not texto or len(items) < 2:
        return items
    por_nombre = {c["nombre"]: c for c in candidatos}
    plegados = []
    for principal in items:
        descripcion = por_nombre.get(principal["nombre"], {}).get("descripcion") or ""
        if not descripcion or any(principal is p for p in plegados):
            continue
        incluye = _raices_plato(descripcion)
        donde_principal = intenciones.posicion_palabra(_raiz_del_nombre(principal["nombre"]), texto)
        for parte in items:
            raiz = _raiz_del_nombre(parte["nombre"])
            if (parte is principal or any(parte is p for p in plegados) or raiz not in incluye
                    or por_nombre.get(parte["nombre"], {}).get("adicional")
                    or intenciones.pedido_aparte(raiz, texto)
                    or intenciones.posicion_palabra(raiz, texto) <= donde_principal):
                continue
            _anotar_lo_incluido(principal, parte)
            plegados.append(parte)
    return [it for it in items if not any(it is p for p in plegados)]


def _plegar_opcion_escogida(actuales: dict[str, dict], nuevos: list[dict],
                            texto: str, candidatos: list[dict]) -> list[dict]:
    """«Para tu Carne en bistec escoge: chocolate o jugo» → «jugo de mora» es la
    bebida de ese plato, no un jugo aparte (caso real, 15 nov: la IA lo cobraba
    como otro producto). Si un plato del pedido espera esa opción y el cliente no
    dice «aparte», «otro» ni «también», lo que nombra pasa a su nota."""
    esperan = [it for it in list(actuales.values()) + nuevos if not it.get("opciones_ok", True)]
    if not esperan or not texto or intenciones.dice_aparte(texto):
        return nuevos
    adicionales = {c["nombre"] for c in candidatos if c.get("adicional")}
    salida = []
    for it in nuevos:
        raiz = _raiz_del_nombre(it["nombre"])
        destino = None
        if (raiz and not it.get("opciones") and it["nombre"] not in actuales
                and it["nombre"] not in adicionales):
            destino = next((
                p for p in esperan
                if p is not it and it["cantidad"] <= p.get("cantidad", 1) and any(
                    raiz in _raices_plato(alternativa)
                    for grupo in intenciones.opciones_pendientes(p.get("opciones") or [], p.get("observaciones", ""))
                    for alternativa in grupo
                )
            ), None)
        if destino is None:
            salida.append(it)
        else:
            _anotar_lo_incluido(destino, it)
    return salida


def _nombres_dichos(nombres, texto: str, *, pedidos=frozenset()) -> set[str]:
    """De las líneas del pedido, las que el mensaje nombra. Gana el nombre más
    completo: «solo el desayuno completo» no es también la «Arepa rellena de
    desayuno». Lo que la IA devolvió y se nombra en parte (`pedidos`) también vale."""
    frase = " ".join(_normalizar_texto(texto).split())
    dichas = _raices(texto)
    puntajes = {}
    for nombre in nombres:
        clave = _clave_nombre(nombre)
        # Un número solo no nombra: «solo 1 menú» no es «Menú 1»; «solo el menú 1», sí.
        raices = {r for r in _raices(clave) if r.isalpha()} & dichas
        completo = bool(clave) and clave in frase
        if completo or raices:
            puntajes[nombre] = 100 if completo else len(raices)
    if not puntajes:
        return set()
    mayor = max(puntajes.values())
    return {n for n, p in puntajes.items() if p == mayor or n in pedidos}


def _corrige_el_borrador(borrador: BorradorPedido | None, datos: dict, texto: str) -> bool:
    """¿El mensaje quita o une líneas del pedido que se está armando? Aunque la IA
    lo clasifique como «otro», hay que atenderlo como una corrección del pedido."""
    if borrador is None or not borrador.items:
        return False
    if datos.get("quitar_items"):
        return True
    return (intenciones.pide_solo_esto(texto) or intenciones.dice_que_viene_incluido(texto)) and bool(
        _nombres_dichos([it["nombre"] for it in borrador.items], texto)
    )


def _quitar_lo_que_sobra(actuales: dict[str, dict], *, datos: dict, texto: str,
                         candidatos: list[dict], pedidos: set[str]) -> None:
    """Quita del pedido lo que el cliente ya no quiere o lo que ya venía incluido.
    Sin esto, un mensaje nuevo solo podía agregar o actualizar líneas y el resumen
    repetía lo mismo. Se valida contra lo que hay: la IA no puede quitar otra cosa."""
    por_clave = {_clave_nombre(n): n for n in actuales}
    sobran = set()
    for nombre in datos.get("quitar_items") or []:
        real = nombre if nombre in actuales else por_clave.get(_clave_nombre(nombre))
        if real:
            sobran.add(real)
    # «3 arepas no, dos no más»: la IA lo puede dejar como «quitar», pero es la
    # cantidad nueva de ese producto. Solo con uno a quitar y si lo nombra.
    nueva = intenciones.cantidad_corregida(texto)
    if nueva and len(sobran) == 1:
        nombre = next(iter(sobran))
        if _raiz_del_nombre(nombre) in _raices_plato(texto):
            actuales[nombre]["cantidad"] = nueva
            sobran.clear()

    por_nombre = {c["nombre"]: c for c in candidatos}

    def descripcion(nombre: str) -> str:
        return por_nombre.get(nombre, {}).get("descripcion") or ""

    solo_esto = intenciones.pide_solo_esto(texto)
    incluido = intenciones.dice_que_viene_incluido(texto)
    if solo_esto and len(actuales) > 1:
        quedan = _nombres_dichos(actuales, texto, pedidos=pedidos)
        if quedan:
            sobran |= set(actuales) - quedan
    elif incluido and len(actuales) > 1:
        # El plato que se nombra y tiene descripción se queda; lo demás que se
        # nombra era parte de él.
        dichas = _raices(texto)
        nombrados = {n for n in actuales if _raiz_del_nombre(n) in dichas}
        platos = {n for n in nombrados if descripcion(n)}
        if platos:
            sobran |= nombrados - platos

    # «Solo el desayuno» sin más: el caldo de esa línea era su elección y cocina
    # debe saberlo. «Sin caldo» o «quítame el caldo» no lo anotan.
    anotar = (solo_esto or incluido) and "sin" not in palabras_texto(texto)
    quitados = [actuales.pop(nombre) for nombre in sobran]
    for quitado in quitados if anotar else []:
        raiz = _raiz_del_nombre(quitado["nombre"])
        principal = next((
            it for nombre, it in actuales.items()
            if descripcion(nombre) and (incluido or raiz in _raices_plato(descripcion(nombre)))
        ), None)
        if principal is not None:
            _anotar_lo_incluido(principal, quitado)


def _primer_menu(candidatos: list[dict]) -> dict | None:
    return next((c for c in candidatos if es_menu_numerado(c["nombre"])), None)


def _bandeja_para(menu: dict, candidatos: list[dict]) -> dict | None:
    """El producto bandeja de ese menú: «Bandeja 1» para el Menú 1 o, si no la
    hay por número, la única bandeja general. Nunca adivina entre varias."""
    bandejas = [c for c in candidatos if "bandeja" in _normalizar_texto(c["nombre"])]
    numero = re.findall(r"\d+", menu["nombre"])
    del_menu = [c for c in bandejas if re.findall(r"\d+", c["nombre"]) == numero]
    generales = [c for c in bandejas if not re.findall(r"\d+", c["nombre"])]
    if len(del_menu) == 1:
        return del_menu[0]
    return generales[0] if len(generales) == 1 else None


def _menu_de_bandeja(bandeja: dict, candidatos: list[dict]) -> str:
    """«Bandeja menu 1» → «Menú 1», si está en el catálogo."""
    numero = re.findall(r"\d+", bandeja["nombre"])
    if "bandeja" not in _normalizar_texto(bandeja["nombre"]) or not numero:
        return ""
    return next(
        (c["nombre"] for c in candidatos
         if es_menu_numerado(c["nombre"]) and re.findall(r"\d+", c["nombre"]) == numero),
        "",
    )


def _bandeja_sin_sopa(candidato: dict, observaciones: str, texto: str, cuantos_items: int,
                      candidatos: list[dict]) -> dict | None:
    """«Un menú 1 sin sopa» (sin fruta ni huevo a cambio) se cobra como bandeja.
    Lo decide el código y no la IA, porque cambia el precio. Se lee la nota del
    ítem; si la IA no la escribió y es el único ítem, el mensaje del cliente."""
    if not es_menu_numerado(candidato["nombre"]) or _trae_bandeja(candidato):
        return None
    habla_de_sopa = "sopa" in _normalizar_texto(observaciones)
    nota = texto if not habla_de_sopa and cuantos_items == 1 else observaciones
    if not intenciones.es_bandeja_sin_sopa(nota):
        return None
    bandeja = _bandeja_para(candidato, candidatos)
    if bandeja is None:
        logger.warning("Pidieron %s sin sopa y no hay un producto bandeja a la venta.", candidato["nombre"])
    return bandeja


def _quitar_lo_reemplazado(actuales: dict[str, dict], nuevos: list[dict]) -> None:
    """Ya tenía «Menú 1» y dice «mejor sin sopa» (o al revés): la línea anterior
    se reemplaza, para no cobrar los dos. Si el mismo mensaje trae las dos
    líneas, el cliente quiere las dos y no se toca nada."""

    def _descontar(nombre: str, cantidad: int) -> None:
        restante = actuales[nombre].get("cantidad", 0) - cantidad
        if restante > 0:
            actuales[nombre]["cantidad"] = restante
        else:
            del actuales[nombre]

    nombres_nuevos = {it["nombre"] for it in nuevos}
    for it in nuevos:
        # «Caldo de papa» y después «con huevo»: pasa a ser el caldo de huevo con papa.
        for antes in (it.get("bandeja_de"), it.get("caldo_de")):
            if antes and antes in actuales and antes not in nombres_nuevos:
                _descontar(antes, it["cantidad"])
        if not intenciones.vuelve_a_llevar_sopa(it.get("observaciones") or ""):
            continue
        for nombre, actual in list(actuales.items()):
            if actual.get("bandeja_de") == it["nombre"] and nombre not in nombres_nuevos:
                _descontar(nombre, it["cantidad"])


_BANDEJA_CON_NOMBRE = re.compile(r"\bbandejas?\b(?:\s+(?:del?\s+)?([a-z]+))?")


def _plato_llamado_bandeja(candidato: dict, texto: str, candidatos: list[dict]) -> dict | None:
    """«2 bandejas paisa» es el plato de hoy que se llama así, no «Bandeja menu 1»:
    cambia el precio, y por eso lo decide el código. El plato debe llevar las dos
    palabras, en su nombre o en lo que trae hoy: «bandeja de pechuga» no es el especial
    «Pechuga asada». Si el mensaje habla de otra bandeja («y una bandeja del menú 1»)
    o hay varios platos posibles, no se adivina."""
    if "bandeja" not in _normalizar_texto(candidato["nombre"]):
        return None
    destinos = []
    for apellido in _BANDEJA_CON_NOMBRE.findall(_normalizar_texto(texto)):
        if not apellido:
            return None
        raices = {"bande", apellido[:5]}
        platos = [
            c for c in candidatos
            if any(raices <= _raices_plato(n) for n in _nombres_del_producto(c))
        ] or [c for c in candidatos if raices <= _raices_plato(c.get("contenido") or "")]
        if len(platos) != 1:
            return None
        destinos.append(platos[0])
    if not destinos or any(d is not destinos[0] for d in destinos) or destinos[0] is candidato:
        return None
    return destinos[0]


def _trae_bandeja(menu: dict) -> bool:
    """¿El menú de hoy es una bandeja («Bandeja paisa…»)? Entonces no lleva sopa."""
    return "bande" in _raices_plato(menu.get("contenido") or "")


def _menu_que_es_bandeja(candidato: dict, texto: str, candidatos: list[dict]) -> dict | None:
    """Regla del negocio: si el Menú 1 de hoy es una bandeja, «2 bandejas» o «2 bandejas
    del menú 1» son ese menú, a su precio, y no «Bandeja menú 1». Si la IA eligió la
    bandeja de otro menú, solo se cambia cuando el cliente no dijo ningún número:
    «una bandeja del menú 2» sigue siendo esa."""
    if "bandeja" not in _normalizar_texto(candidato["nombre"]):
        return None
    menus = [c for c in candidatos if es_menu_numerado(c["nombre"]) and _trae_bandeja(c)]
    if len(menus) != 1:
        return None
    menu = menus[0]
    if re.findall(r"\d+", candidato["nombre"]) == re.findall(r"\d+", menu["nombre"]):
        return menu
    dijo_numero = intenciones.numeros_de_menu(texto) or re.search(
        r"\bbandejas?\s+\d", _normalizar_texto(texto)
    )
    return None if dijo_numero else menu


def _resolver_items(items_ia: list[dict] | None, candidatos: list[dict],
                    *, texto: str = "", lineas=()) -> tuple[list[dict], list[str]]:
    """Cruza lo que devolvió la IA contra el catálogo vigente. Solo pasan los
    ítems cuyo nombre coincide EXACTO con un candidato — así nunca se vende
    algo con un `producto_id` que no venga de nuestra propia base de datos.
    `texto`: el mensaje del cliente, para no confundir un menú con un especial.
    `lineas`: lo que ya lleva el pedido; un cambio de la bebida que ya está ahí se respeta."""
    por_nombre = {c["nombre"]: c for c in candidatos}
    ingredientes = _ingredientes_de_hoy()
    claves = [_clave_nombre(c["nombre"]) for c in candidatos]
    # Si dos productos dan la misma clave («Jugo (mora)», «Jugo (lulo)»), esa
    # clave no se usa: ahí solo vale el nombre exacto.
    por_clave = {k: c for k, c in zip(claves, candidatos) if k and claves.count(k) == 1}
    resueltos, no_reconocidos = [], []
    menus_en_pedido = sum(
        1 for it in items_ia or []
        if es_menu_numerado(it.get("nombre_catalogo") or "") or intenciones.pide_mixto(it.get("nombre_catalogo") or "")
    )
    for it in items_ia or []:
        nombre = (it.get("nombre_catalogo") or "").strip()
        # Exacto primero; si no, tolera lo que la IA a veces le pega al nombre
        # («Menú 1 ($14000.00)», «menu 1», comillas). Igual solo pasa lo que
        # está en el catálogo: nunca se inventa un producto.
        candidato = (
            por_nombre.get(nombre)
            or por_clave.get(_clave_nombre(nombre))
            or _especial_por_palabras(nombre, candidatos)
            or _unico_con_ese_nombre(nombre, candidatos)
            or _menu_con_ese_plato(nombre, candidatos, texto)
            or (_primer_menu(candidatos) if intenciones.pide_mixto(nombre) else None)
        )
        if candidato is None:
            if nombre:
                no_reconocidos.append(nombre)
            continue
        candidato = (
            _plato_llamado_bandeja(candidato, texto, candidatos)
            or _menu_que_es_bandeja(candidato, texto, candidatos)
            or candidato
        )
        candidato, menu_por_aclarar = _menu_o_especial(candidato, texto, candidatos)
        try:
            cantidad = int(it.get("cantidad") or 0)
        except (TypeError, ValueError):
            cantidad = 0
        if cantidad <= 0:
            # El nombre sí es del catálogo; una cantidad rara no es "no lo tengo".
            continue
        observaciones = (it.get("observaciones") or "").strip()
        if intenciones.parece_comentario_de_la_ia(observaciones):
            observaciones = ""
        # El huevo o la fruta de un almuerzo van por la sopa, salvo que el cliente haya
        # dicho en este mensaje, o antes en el pedido, que cambia la bebida.
        if texto and es_menu_numerado(candidato["nombre"]) and not any(
            l.get("nombre") == candidato["nombre"] and intenciones.cambia_por_bebida(l.get("observaciones") or "")
            for l in lineas
        ):
            observaciones = intenciones.huevo_o_fruta_por_la_sopa(observaciones, texto)
        # «Menú mixto» es una nota para cocina. Si la IA no la anotó y hay un solo
        # menú en el pedido, se lee del mensaje del cliente.
        if es_menu_numerado(candidato["nombre"]) and (
            intenciones.pide_mixto(observaciones) or intenciones.pide_mixto(nombre)
            or (intenciones.pide_mixto(texto) and menus_en_pedido == 1)
        ):
            observaciones = intenciones.nota_con_mixto(observaciones)
        # Cocina debe saber qué plato es: «Bandeja menu 1» ya lo dice; una bandeja
        # general lo lleva en la nota.
        bandeja = _bandeja_sin_sopa(candidato, observaciones, texto, len(items_ia), candidatos)
        if bandeja is not None:
            menu_original = candidato["nombre"]
            observaciones = observaciones or "sin sopa"
            if not re.findall(r"\d+", bandeja["nombre"]):
                observaciones = f"{menu_original}: {observaciones}"
            candidato = bandeja
        else:
            # La IA eligió la bandeja de una: igual reemplaza a ese menú si ya estaba.
            menu_original = _menu_de_bandeja(candidato, candidatos)
        bandeja_de = {"bandeja_de": menu_original} if menu_original else {}
        candidato = _caldo_sin_decir_cual(candidato, texto, candidatos, lineas) or candidato
        caldo = _caldo_por_lo_que_lleva(candidato, observaciones, candidatos)
        caldo_de = {}
        if caldo is not None:
            caldo_de = {"caldo_de": candidato["nombre"]}
            candidato, observaciones = caldo
        lleva_salsas = bool(candidato.get("lleva_salsas"))
        lleva_sabores = bool(candidato.get("lleva_sabores"))
        # «Desayuno completo» a secas: las opciones salen de la descripción
        # («chocolate o jugo, pan o arepa»; lo que va sin «o» ya viene
        # incluido) y el bot pregunta las que la nota del cliente no trae.
        opciones = intenciones.opciones_de_descripcion(candidato.get("descripcion") or "")
        opciones, observaciones, solo_quedan = _sin_opciones_agotadas(
            opciones, observaciones, _ingredientes_para(ingredientes, candidato.get("franja_id")),
        )
        por_aclarar = {"aclarar_menu": {
            "producto_id": menu_por_aclarar["producto_id"],
            "nombre": menu_por_aclarar["nombre"],
            "precio": str(menu_por_aclarar["precio"]),
            "lleva_salsas": bool(menu_por_aclarar.get("lleva_salsas")),
            "franja_id": menu_por_aclarar.get("franja_id"),
        }} if menu_por_aclarar else {}
        # Se usa una vez para avisarle al cliente y se quita antes de guardar.
        solo_queda = {"avisos_ingrediente": solo_quedan} if solo_quedan else {}
        resueltos.append(_marcar_opciones({
            **por_aclarar,
            **bandeja_de,
            **caldo_de,
            **solo_queda,
            "producto_id": candidato["producto_id"],
            "nombre": candidato["nombre"],
            "cantidad": cantidad,
            "precio_unitario": str(candidato["precio"]),
            "observaciones": observaciones,
            "opciones": opciones,
            "lleva_salsas": lleva_salsas,
            # Si ya dijo las salsas al pedir («hamburguesa con bbq»), no se le pregunta.
            "salsas_ok": not lleva_salsas or _menciona_salsas(observaciones),
            "lleva_sabores": lleva_sabores,
            "franja_id": candidato.get("franja_id"),
            # «2 helados de fresa»: si los sabores ya cuadran, no se pregunta.
            "sabores_ok": not lleva_sabores or intenciones.repartir_sabores(
                intenciones.detectar_sabores(observaciones, candidato.get("sabores") or []),
                cantidad,
            ) is not None,
        }))
    resueltos = _huevos_solos(resueltos, candidatos)
    resueltos = _sin_adicion_repetida(resueltos, candidatos, texto)
    juntos = _juntar_repetidos(_cantidad_repetida_es_correccion(resueltos, texto))
    juntos = _lineas_repetidas_suman(juntos, texto)
    return _plegar_lo_incluido(juntos, candidatos, texto), no_reconocidos


def _es_huevo_solo(item: dict, por_nombre: dict) -> bool:
    """«Huevo tibio», «Huevos pericos»: el huevo que se vende solo. Si su producto
    trae descripción (un desayuno con huevo), no es un huevo solo."""
    return (_raiz_del_nombre(item["nombre"]) == "huevo"
            and not por_nombre.get(item["nombre"], {}).get("descripcion"))


def _arroz_para_huevo(candidatos: list[dict]) -> dict | None:
    """El producto que cobra el arroz del huevo ($1.000, sea cual sea el huevo):
    «Porción de arroz desayuno» (categoría Porciones), enlazado en la franja de
    desayunos. Se reconoce por llevar «arroz» y «desayuno» (o «huevo») en el nombre."""
    return next((
        c for c in candidatos
        if "arroz" in _raices_plato(c["nombre"])
        and _raices_plato(c["nombre"]) & {"desay", "huevo"}
    ), None)


def _huevos_solos(items: list[dict], candidatos: list[dict]) -> list[dict]:
    """Regla del negocio (17 nov): los huevos solos no traen nada más. «Un huevo
    tibio blandito / Con chocolate» son un huevo y un chocolate; la IA lo dejaba
    como nota del huevo y no lo cobraba. Cada producto que nombra la nota del huevo
    pasa a ser su propia línea. Solo «con arroz» va con el huevo y suma el producto
    del arroz para huevo; si no está creado, queda en la nota para cocina."""
    por_nombre = {c["nombre"]: c for c in candidatos}
    if not any(_es_huevo_solo(it, por_nombre) for it in items):
        return items
    arroz = _arroz_para_huevo(candidatos)
    salida, extra = [], []
    for it in items:
        if not _es_huevo_solo(it, por_nombre) or not it.get("observaciones"):
            salida.append(it)
            continue
        quedan = []
        for pieza in re.split(r"\s*[,;/]\s*|\s+y\s+", it["observaciones"]):
            raices = _raices_plato(pieza)
            if not pieza.strip():
                continue
            if "arroz" in raices:
                quedan.append(pieza)
                if arroz is not None:
                    extra.append({"nombre_catalogo": arroz["nombre"], "cantidad": it["cantidad"], "observaciones": ""})
                continue
            # «Con chocolate en leche»: gana el producto que más coincide.
            posibles = [
                c for c in candidatos
                if _raiz_del_nombre(c["nombre"]) in raices
                and _raiz_del_nombre(c["nombre"]) not in ("huevo", "arroz")
            ]
            otro = max(posibles, key=lambda c: len(_raices_plato(c["nombre"]) & raices), default=None)
            if otro is None:
                quedan.append(pieza)
            else:
                extra.append({"nombre_catalogo": otro["nombre"], "cantidad": it["cantidad"], "observaciones": ""})
        salida.append(_marcar_opciones({**it, "observaciones": ", ".join(quedan)}))
    if extra:
        nuevos, _ = _resolver_items(extra, candidatos)
        salida.extend(nuevos)
    return salida


def _es_caldo(nombre: str) -> bool:
    return _raiz_del_nombre(nombre) == "caldo"


def _incluye_caldo(nombre: str, candidatos: list[dict]) -> bool:
    """El desayuno completo: un plato cuya descripción trae el caldo."""
    return not _es_caldo(nombre) and any(
        c["nombre"] == nombre and "caldo" in _raices_plato(c.get("descripcion") or "") for c in candidatos
    )


def _caldo_sin_decir_cual(candidato: dict, texto: str, candidatos: list[dict], lineas=()) -> dict | None:
    """«Me regalas 2 caldo»: si el cliente no dice de qué, es el de costilla (regla de
    la dueña). La IA a veces elige el de papa; si el mensaje no nombra la papa, el huevo
    ni la costilla, se cambia al «Caldo de costilla» de la misma franja. Un caldo de
    papa que ya estaba en el pedido se respeta."""
    raices = _raices_plato(candidato["nombre"])
    limpio = _normalizar_texto(texto)
    if (not texto or not _es_caldo(candidato["nombre"]) or raices & {"costi", "huevo"}
            or not re.search(r"\bcald(?:os?|itos?)\b", limpio) or re.search(r"\b(?:papas?|huevos?|costillas?)\b", limpio)
            or any(l.get("nombre") == candidato["nombre"] for l in lineas)):
        return None
    costilla = [
        c for c in candidatos
        if _es_caldo(c["nombre"]) and {"costi", "huevo"} & _raices_plato(c["nombre"]) == {"costi"}
        and c.get("franja_id") == candidato.get("franja_id")
    ]
    return costilla[0] if len(costilla) == 1 else None


def _caldo_por_lo_que_lleva(candidato: dict, nota: str, candidatos: list[dict]) -> tuple[dict, str] | None:
    """El precio del caldo depende de lo que lleva, y cada uno es un producto: papa,
    huevo con papa y costilla. «Caldo de papa» con la nota «con huevo» es el de huevo;
    con costilla es el de costilla, y si además lleva huevo queda de nota para sumarle
    la adición. Devuelve (producto, nota) o None si ya es el que es."""
    nombre = candidato["nombre"]
    raices = _raices_plato(nombre)
    if not _es_caldo(nombre) or "costi" in raices:
        return None
    costilla = intenciones.lleva_ingrediente(nombre, nota, "costilla")
    huevo = intenciones.lleva_ingrediente(nombre, nota, "huevo")
    if not costilla and (not huevo or "huevo" in raices):
        return None
    busca = "costi" if costilla else "huevo"
    posibles = [
        c for c in candidatos
        if _es_caldo(c["nombre"]) and {"costi", "huevo"} & _raices_plato(c["nombre"]) == {busca}
        and c.get("franja_id") == candidato.get("franja_id")
    ]
    if len(posibles) != 1:
        return None
    limpia = intenciones.sin_costilla_ni_huevo(nota)
    return posibles[0], _sumar_nota(limpia, "con huevo") if costilla and huevo else limpia


def _adicion_de_huevo(candidatos: list[dict], franja_id) -> dict | None:
    """La adición que cobra el huevo del caldo, al precio de Productos: «Adición huevo
    caldo» en la franja de desayunos. Solo un nombre que no diga nada más: «Arepa con
    huevo» o «Caldo de papa con huevos» no son."""
    def raices(c: dict) -> set[str]:
        grupos = [_raices_plato(n) for n in (c["nombre"], c.get("nombre_producto") or "")]
        return next((g for g in grupos if "huevo" in g and g & {"adici", "desay"}
                     and g <= {"adici", "porci", "extra", "huevo", "desay", "caldo"}), set())

    posibles = [c for c in candidatos if c.get("franja_id") == franja_id and raices(c)]
    return max(posibles, key=lambda c: len(raices(c) & {"adici", "desay", "caldo"}), default=None)


def _sin_adicion_repetida(items: list[dict], candidatos: list[dict], texto: str) -> list[dict]:
    """«Caldo de papa con huevo» pasa a ser el de papa con huevo, que ya cobra el huevo.
    Si la IA además puso la adición por ese mismo huevo, sobra."""
    ya_cobran = sum(it["cantidad"] for it in items if it.get("caldo_de") and "huevo" in _raices_plato(it["nombre"]))
    if not ya_cobran or len(re.findall(r"\bhuevos?\b", _normalizar_texto(texto))) > 1:
        return items
    salida = []
    for it in items:
        adicion = _adicion_de_huevo(candidatos, it.get("franja_id"))
        if adicion is not None and it["producto_id"] == adicion["producto_id"]:
            quita = min(ya_cobran, it["cantidad"])
            ya_cobran -= quita
            it = {**it, "cantidad": it["cantidad"] - quita}
        if it["cantidad"] > 0:
            salida.append(it)
    return salida


def _reparto_del_huevo(linea: dict, candidatos: list[dict]) -> list[list]:
    """[[cantidad, nota, ¿lleva la adición de huevo?], …] de un caldo de costilla con
    huevo, suelto o dentro del desayuno completo. Vacío si no es de esos. Si el
    producto ya se llama así («Caldo de costilla con huevo»), su precio ya lo cobra."""
    nombre, nota = linea.get("nombre") or "", linea.get("observaciones") or ""
    cantidad = linea.get("cantidad") or 0
    de_desayuno = _incluye_caldo(nombre, candidatos)

    def lleva(texto: str) -> bool:
        if de_desayuno:
            return intenciones.caldo_del_desayuno_con_huevo(texto)
        return all(intenciones.lleva_ingrediente(nombre, texto, x) for x in ("costilla", "huevo"))

    if linea.get("aclarar_opciones") or lleva("") or not (
        de_desayuno or (_es_caldo(nombre) and "costi" in _raices_plato(nombre))
    ):
        return []
    # «1 con huevo / 1 sin nota»: dos caldos juntos en una línea, cada uno con su nota.
    partes = [re.match(r"(\d+) (.+)$", p.strip()) for p in nota.split(" / ")]
    if len(partes) > 1 and all(partes) and sum(int(p[1]) for p in partes) == cantidad:
        return [[int(p[1]), "" if p[2] == "sin nota" else p[2], lleva(p[2])] for p in partes]
    return [[cantidad, nota, lleva(nota)]]


def _caldos_con_huevo(linea: dict, candidatos: list[dict]) -> int:
    return sum(n for n, _nota, lleva in _reparto_del_huevo(linea, candidatos) if lleva)


def _con_adicion(linea: dict, adicion: dict, candidatos: list[dict]) -> dict:
    """La línea con el precio del huevo sumado (o sin él, si ya no lo lleva). Una línea
    de un pedido confirmado cambia de precio solo si el cliente la volvió a pedir."""
    if linea.get("ya_vendido"):
        return linea
    reparto = _reparto_del_huevo(linea, candidatos)
    if not reparto and not linea.get("adicion_id"):
        return linea
    linea = {k: v for k, v in linea.items() if k not in ("adicion_id", "adicion_precio", "reparto")}
    lleva = any(con_huevo for _n, _nota, con_huevo in reparto)
    if lleva:
        linea.update(adicion_id=adicion["producto_id"], adicion_precio=str(adicion["precio"]))
        if len(reparto) > 1:
            linea["reparto"] = reparto
    vendida = linea.get("precio_vendido")
    if linea.get("detalle_id") and (lleva or (vendida and Decimal(vendida) != Decimal(linea["precio_unitario"]))):
        linea.pop("detalle_id")  # se cobra al precio de hoy, con o sin el huevo
    return linea


def _cuadrar_huevo_del_caldo(lineas: list[dict], candidatos: list[dict], quitar=()) -> list[dict]:
    """Regla del negocio (25 nov): el caldo de costilla con huevo vale el caldo más la
    adición ($7.000 + $1.000), TODO EN UNA LÍNEA: con la adición aparte, cocina veía
    «con huevo» y además una adición, y podía echar dos huevos. Las adiciones que la IA
    puso por ese huevo se funden en el caldo; las que el cliente pidió de más, no."""
    def lleva_caldo(linea: dict) -> bool:
        nombre = linea.get("nombre") or ""
        return not linea.get("ya_vendido") and (_es_caldo(nombre) or _incluye_caldo(nombre, candidatos))

    caldo = next((l for l in lineas if lleva_caldo(l)), None)
    marcada = next((l for l in lineas if l.get("por_caldo")), None)
    if caldo is None and marcada is None:
        return lineas
    adicion = _adicion_de_huevo(candidatos, (caldo or marcada).get("franja_id"))
    if adicion is None:
        return lineas  # sin el producto, el huevo queda en la nota para cocina
    if _clave_nombre(adicion["nombre"]) in {_clave_nombre(n) for n in quitar}:
        # «Quítame la adición de huevo»: el caldo tampoco lo lleva.
        lineas = [
            {**l, "observaciones": intenciones.sin_huevo_del_caldo(l.get("observaciones") or "")}
            if lleva_caldo(l) else l
            for l in lineas
        ]
    suyas = [l for l in lineas if l.get("producto_id") == adicion["producto_id"]]
    hay = sum(l["cantidad"] for l in suyas)
    # `por_caldo`: borradores de antes, con la adición en su propia línea.
    del_caldo = sum(l.get("por_caldo") or 0 for l in suyas)
    necesita = sum(_caldos_con_huevo(l, candidatos) for l in lineas if lleva_caldo(l))
    if hay and not necesita and not del_caldo and not any(l.get("ya_vendido") for l in suyas):
        # «Caldo de costilla con adición de huevo» y la IA la dejó solo como producto.
        candidatas = [l for l in lineas if lleva_caldo(l) and "costi" in _raices_plato(l["nombre"])]
        candidatas = candidatas or [l for l in lineas if lleva_caldo(l) and not _es_caldo(l["nombre"])]
        if (len(candidatas) == 1 and candidatas[0]["cantidad"] == hay
                and not re.search(r"\bsin\s+huevo", _normalizar_texto(candidatas[0].get("observaciones") or ""))):
            destino = candidatas[0]
            nota = "con huevo" if _es_caldo(destino["nombre"]) else "adición de huevo"
            con_nota = {**destino, "observaciones": ", ".join(
                x for x in (destino.get("observaciones") or "", nota) if x)}
            lineas = [con_nota if l is destino else l for l in lineas]
            necesita = _caldos_con_huevo(con_nota, candidatos)
    lineas = [_con_adicion(l, adicion, candidatos) if lleva_caldo(l) else l for l in lineas]
    aparte = hay - del_caldo if del_caldo else max(0, hay - necesita)
    if aparte == hay:
        return lineas
    listas = []
    for l in lineas:
        if l.get("producto_id") == adicion["producto_id"]:
            if not aparte:
                continue
            l = {**{k: v for k, v in l.items() if k != "por_caldo"}, "cantidad": aparte}
            aparte = 0
        listas.append(l)
    return listas


def _items_de_pedido(lineas: list[dict], *, con_detalle: bool = False) -> list[dict]:
    """Las líneas del borrador como las piden `crear_pedido` y `editar_pedido`. «2
    caldos, 1 con huevo» sale en dos líneas, cada una con su nota y su precio."""
    items = []
    for it in lineas:
        base = {"producto_id": it["producto_id"]}
        if con_detalle:
            base["detalle_id"] = it.get("detalle_id")
        partes = it.get("reparto") or []
        if not it.get("adicion_id") or sum(n for n, _nota, _lleva in partes) != it["cantidad"]:
            partes = [[it["cantidad"], it.get("observaciones", ""), bool(it.get("adicion_id"))]]
        for cantidad, nota, lleva in partes:
            item = {**base, "cantidad": cantidad, "observaciones": nota}
            if lleva:
                item["adicion_id"] = it["adicion_id"]
            items.append(item)
    return items


def _anotar_caldo_del_desayuno(lineas: list[dict], candidatos: list[dict], texto: str) -> None:
    """«Desayuno completo, caldo de costilla con huevo»: si la IA no lo dejó en la nota
    del desayuno (o lo partió), el código la completa. Con un caldo aparte en el pedido,
    o con varios desayunos, no se adivina."""
    if ("?" in texto or not intenciones.caldo_con_costilla_y_huevo(texto)
            or not intenciones.caldo_del_desayuno_con_huevo(texto) or intenciones.pedido_aparte("caldo", texto)):
        return
    desayunos = [l for l in lineas if _incluye_caldo(l.get("nombre") or "", candidatos)]
    if len(desayunos) != 1 or desayunos[0].get("cantidad") != 1 or any(_es_caldo(l.get("nombre") or "") for l in lineas):
        return
    nota = desayunos[0].get("observaciones") or ""
    if intenciones.caldo_del_desayuno_con_huevo(nota):
        return
    quedan = [p.strip() for p in nota.split(",") if p.strip() and not _raices_plato(p) <= {"caldo", "costi"}]
    desayunos[0]["observaciones"] = ", ".join(quedan + ["caldo de costilla con huevo"])
    _marcar_opciones(desayunos[0])


def _caldo_con_huevo(datos: dict, candidatos: list[dict], texto: str) -> dict:
    """«Caldo de costilla con huevo» es UN caldo con esa nota. La IA puede dejar el
    huevo como «Huevo tibio», como duda o como «no lo hay»; aquí vuelve al caldo, y
    `_cuadrar_huevo_del_caldo` lo cobra. El caldo de un desayuno completo no cambia."""
    if (datos.get("intencion") not in ("pedido", "corregir_pedido")
            or not intenciones.caldo_con_costilla_y_huevo(texto)):
        return datos
    caldos = [c["nombre"] for c in candidatos if _es_caldo(c["nombre"])]
    items = [dict(it) for it in datos.get("items") or []]
    if not caldos or any(_incluye_caldo(it.get("nombre_catalogo") or "", candidatos) for it in items):
        return datos

    def habla_de(nombre: str, raiz: str) -> bool:
        return raiz in _raices_plato(nombre)

    dudas, faltan = list(datos.get("dudas") or []), list(datos.get("no_disponibles") or [])
    del_pedido = [it for it in items if it.get("nombre_catalogo") in caldos]
    if not del_pedido:
        de_costilla = [n for n in caldos if habla_de(n, "costi")] or caldos
        duda = next((d for d in dudas if habla_de(d.get("dijo") or "", "caldo")), None)
        falta = next((n for n in faltan if habla_de(n, "caldo")), None)
        if len(de_costilla) != 1 or (duda is None and falta is None):
            return datos
        cantidad = max(int((duda or {}).get("cantidad") or _cantidad_dicha(texto, "caldo")), 1)
        del_pedido = [{"nombre_catalogo": de_costilla[0], "cantidad": cantidad, "observaciones": ""}]
        items += del_pedido
        dudas = [d for d in dudas if d is not duda]
        faltan = [n for n in faltan if n is not falta]
    # Nombró un solo caldo y la IA devolvió el de costilla y el de huevo: es el de
    # costilla, con el huevo de nota.
    de_costilla = [it for it in del_pedido if habla_de(it["nombre_catalogo"], "costi")]
    if (len(del_pedido) == 2 and len(de_costilla) == 1 and all(it.get("cantidad") == 1 for it in del_pedido)
            and len(re.findall(r"\bcaldos?\b", _normalizar_texto(texto))) == 1):
        items = [it for it in items if it not in del_pedido or it is de_costilla[0]]
        del_pedido = de_costilla
    if len(del_pedido) == 1:
        caldo = del_pedido[0]
        for ingrediente in ("costilla", "huevo"):
            if not intenciones.lleva_ingrediente(caldo["nombre_catalogo"], caldo.get("observaciones") or "", ingrediente):
                caldo["observaciones"] = _sumar_nota(caldo.get("observaciones", ""), f"con {ingrediente}")
    if len(re.findall(r"\bhuevos?\b", _normalizar_texto(texto))) == 1:
        # Nombró el huevo una sola vez: es el del caldo, no otro producto.
        dichas = _raices_plato(texto)
        items = [
            it for it in items
            if _raiz_del_nombre(it.get("nombre_catalogo") or "") != "huevo"
            or (_raices_plato(it["nombre_catalogo"]) - {"huevo"}) & (dichas | {"adici", "desay"})
        ]
        dudas = [d for d in dudas if _raices_plato(d.get("dijo") or "") != {"huevo"}]
        faltan = [n for n in faltan if _raices_plato(n) != {"huevo"}]
    return {
        **datos, "items": items, "dudas": dudas, "no_disponibles": faltan,
        "fuera_de_horario": [n for n in datos.get("fuera_de_horario") or [] if _raices_plato(n) != {"huevo"}],
    }


def _lineas_repetidas_suman(items: list[dict], texto: str) -> list[dict]:
    """«Caldo de costilla 1 / Caldo de costilla 1 / Carne en bistec 1»: en lista, una
    línea por plato. Dos líneas iguales son dos caldos, no uno repetido (caso real,
    15 nov: la IA devolvía un solo caldo). Solo sube la cantidad, nunca la baja."""
    por_nombre: dict[str, list[int]] = {}
    for nombre, cantidad in intenciones.lineas_nombre_cantidad(texto):
        por_nombre.setdefault(nombre, []).append(cantidad)
    repetidas = {nombre: sum(ns) for nombre, ns in por_nombre.items() if len(ns) > 1}
    if not repetidas:
        return items
    salida = []
    for it in items:
        total = repetidas.get(" ".join(_normalizar_texto(it["nombre"]).split()))
        if total and it["cantidad"] < total:
            it = _marcar_opciones({**it, "cantidad": total})
        salida.append(it)
    return salida


def _cantidad_repetida_es_correccion(items: list[dict], texto: str) -> list[dict]:
    """«Y una arepa rellena de carne … Dos arepas» en el mismo mensaje: la línea suelta
    «Dos arepas» corrige la cantidad, no pide dos más. La IA devuelve dos líneas y al
    juntarlas salían 3. Queda una línea con la última cantidad y la nota que había.
    Una línea con «y» o «más» adelante («y dos arepas») sí es un producto más."""
    lineas = intenciones.lineas_de_cantidad(texto)
    if not lineas:
        return items
    grupos: dict[str, list[dict]] = {}
    for it in items:
        grupos.setdefault(it["nombre"], []).append(it)
    salida, hechos = [], set()
    for it in items:
        partes = grupos[it["nombre"]]
        if len(partes) < 2:
            salida.append(it)
            continue
        if it["nombre"] in hechos:
            continue
        raiz = _raiz_del_nombre(it["nombre"])
        dichas = [n for n, palabra in lineas if palabra[:5] == raiz]
        if not dichas:
            salida.extend(partes)
        else:
            nota = next((p["observaciones"] for p in partes if p.get("observaciones")), "")
            salida.append(_marcar_opciones({
                **partes[0],
                "cantidad": dichas[-1],
                "observaciones": nota,
                "salsas_ok": all(p["salsas_ok"] for p in partes),
                "sabores_ok": all(p["sabores_ok"] for p in partes),
            }))
        hechos.add(it["nombre"])
    return salida


def _adicion_de_las_partes(partes: list[dict]) -> dict:
    """Al juntar líneas del mismo caldo, cuáles siguen llevando la adición de huevo."""
    con = next((p for p in partes if p.get("adicion_id")), None)
    if con is None:
        return {}
    reparto = [r for p in partes
               for r in (p.get("reparto") or [[p["cantidad"], p.get("observaciones", ""), bool(p.get("adicion_id"))]])]
    return {"adicion_id": con["adicion_id"], "adicion_precio": con["adicion_precio"], "reparto": reparto}


def _juntar_repetidos(items: list[dict]) -> list[dict]:
    """El mismo producto varias veces en un mensaje («un desayuno con
    chocolate y otro con jugo») queda en UNA línea: suma las cantidades y
    conserva la nota de cada uno («1 con chocolate / 1 con jugo»). Antes la
    segunda línea reemplazaba a la primera y se perdía una unidad.

    Entre mensajes sigue igual: el borrador junta por nombre para que el
    cliente pueda corregir la cantidad sin duplicar líneas."""
    grupos: dict[str, list[dict]] = {}
    for it in items:
        grupos.setdefault(it["nombre"], []).append(it)
    juntos = []
    for partes in grupos.values():
        if len(partes) == 1:
            juntos.append(partes[0])
            continue
        notas = [p["observaciones"] for p in partes]
        juntos.append(_marcar_opciones({
            **partes[0],
            "cantidad": sum(p["cantidad"] for p in partes),
            "observaciones": " / ".join(
                f"{p['cantidad']} {p['observaciones'] or 'sin nota'}" for p in partes
            ) if any(notas) else "",
            "salsas_ok": all(p["salsas_ok"] for p in partes),
            "sabores_ok": all(p["sabores_ok"] for p in partes),
            **_adicion_de_las_partes(partes),
        }))
    return juntos


def _menciona_salsas(observaciones: str) -> bool:
    """True si una observación ya trae salsas o un «sin salsas» explícito.
    (Más estricto que `detectar_salsas`: un «no» suelto en «no cebolla» no
    cuenta como «sin salsas».)"""
    if not observaciones:
        return False
    if "sin salsa" in _normalizar_texto(observaciones):
        return True
    return bool(intenciones.detectar_salsas(observaciones, salsas_vigentes()))


def _items_sin_sabores(borrador: BorradorPedido) -> list[dict]:
    return [
        it for it in (borrador.items or [])
        if it.get("lleva_sabores") and not it.get("sabores_ok")
    ]


def _marcar_opciones(item: dict) -> dict:
    """Calcula en el ítem qué opciones le faltan por escoger (`falta_elegir`,
    `opciones_ok`) según lo que dice su nota."""
    pendientes = intenciones.opciones_pendientes(item.get("opciones") or [], item.get("observaciones", ""))
    item["falta_elegir"] = "; ".join(" o ".join(g) for g in pendientes)
    item["opciones_ok"] = not pendientes
    return item


def _items_por_aclarar(borrador: BorradorPedido) -> list[dict]:
    """Ítems que están hoy en un menú y de especial, sin saber cuál quiere."""
    return [it for it in (borrador.items or []) if it.get("aclarar_menu")]


def _aplicar_aclaracion(borrador: BorradorPedido, eleccion: str) -> None:
    """Deja el primer ítem por aclarar como especial o como su menú (sin `save`).
    Si ya pidió ese menú, queda en una sola línea."""
    item = _items_por_aclarar(borrador)[0]
    menu = item.pop("aclarar_menu")
    if eleccion == intenciones.ELIGE_MENU:
        item.update(
            producto_id=menu["producto_id"], nombre=menu["nombre"], precio_unitario=menu["precio"],
            franja_id=menu["franja_id"], lleva_salsas=menu["lleva_salsas"],
            salsas_ok=not menu["lleva_salsas"] or _menciona_salsas(item.get("observaciones", "")),
        )
    borrador.items = _juntar_repetidos(borrador.items)


def _items_en_duda(borrador: BorradorPedido) -> list[dict]:
    """Lo que pidió coincide con varios productos y falta saber cuál. Es una línea
    de espera: `_siguiente_paso_pedido` no pasa de aquí, así que nunca llega al
    resumen ni al pedido."""
    return [it for it in (borrador.items or []) if it.get("aclarar_opciones")]


def _menus_sin_cambio_de_sopa(borrador: BorradorPedido) -> list[dict]:
    """Menús del pedido que iban con sopa y hoy ya no hay: falta saber si la cambia
    por fruta o huevo, o si queda como bandeja."""
    sin_sopa = franjas_sin_sopa()
    if not sin_sopa:
        return []
    return [
        it for it in (borrador.items or [])
        if it.get("franja_id") in sin_sopa
        and not it.get("detalle_id")
        and es_menu_numerado(it.get("nombre") or "")
        and not intenciones.sopa_resuelta(it.get("observaciones") or "")
    ]


def _revisar_agotados(borrador: BorradorPedido, avisos: list | None = None) -> list[str]:
    """Saca del borrador lo que se acabó mientras lo armaba (sin `save`). Devuelve
    los nombres que quitó, para decírselos al cliente. Si lo que se acabó es una de
    sus opciones («de carne») y queda otra, no se quita: se cambia o se pregunta, y
    el texto para el cliente va en `avisos`."""
    agotados = productos_agotados()
    por_franja = _ingredientes_de_hoy()
    if not agotados and not por_franja:
        return []
    franjas_menu = _franjas_de_menu() if por_franja else set()
    quitados, items = [], []
    for item in borrador.items or []:
        if item.get("detalle_id"):  # ya está en el pedido (un cambio): no se toca
            items.append(item)
            continue
        ingredientes = _ingredientes_para(por_franja, item.get("franja_id"))
        if ingredientes and item.get("opciones"):
            opciones, nota, cambios = _sin_opciones_agotadas(item["opciones"], item.get("observaciones", ""), ingredientes)
            if cambios:
                item = _marcar_opciones({**item, "opciones": opciones, "observaciones": nota})
                if avisos is not None:
                    avisos.extend(respuestas.texto_ingrediente_agotado(item.get("nombre", ""), *c) for c in cambios)
        ingrediente = _ingrediente_del_item(item, ingredientes, franjas_menu)
        if ingrediente:
            # «Arepa rellena de carne» sin carne y sin otra opción que ofrecer.
            quitados.append(f"{item.get('nombre', '')} de {ingrediente.lower()}")
            continue
        opciones = item.get("aclarar_opciones")
        if opciones:
            quedan = [o for o in opciones if o.get("producto_id") not in agotados]
            if len(quedan) == 1:  # ya no hay duda: es esa
                resueltos, _faltan = _resolver_items(
                    [{"nombre_catalogo": quedan[0]["nombre"], "cantidad": item["cantidad"],
                      "observaciones": item.get("observaciones", "")}],
                    catalogo_vigente(),
                )
                items.extend(resueltos)
            elif quedan:
                items.append({**item, "aclarar_opciones": quedan})
            else:
                quitados.append(item["nombre"])
            continue
        if item.get("producto_id") in agotados:
            quitados.append(item["nombre"])
            continue
        por_aclarar = item.get("aclarar_menu")
        if por_aclarar and por_aclarar["producto_id"] in agotados:
            item = {k: v for k, v in item.items() if k != "aclarar_menu"}
        items.append(item)
    borrador.items = items
    return quitados


def _se_acabo_algo_del_pedido(borrador: BorradorPedido) -> bool:
    agotados = productos_agotados()
    por_franja = _ingredientes_de_hoy()
    franjas_menu = _franjas_de_menu() if por_franja else set()
    nuevos = [it for it in borrador.items or [] if not it.get("detalle_id")]
    return (
        any(it.get("producto_id") in agotados for it in nuevos)
        or any(
            _ingrediente_del_item(it, _ingredientes_para(por_franja, it.get("franja_id")), franjas_menu)
            for it in nuevos
        )
        or bool(_menus_sin_cambio_de_sopa(borrador))
    )


def _item_en_duda(*, dijo: str, cantidad: int, observaciones: str, opciones: list[dict]) -> dict:
    return {
        "aclarar_opciones": [
            {"nombre": o["nombre"], "precio": str(o["precio"]), "descripcion": o.get("descripcion") or "",
             "producto_id": o["producto_id"]}
            for o in opciones
        ],
        "producto_id": opciones[0]["producto_id"],
        "nombre": dijo.strip().capitalize(),
        "cantidad": cantidad,
        "precio_unitario": str(opciones[0]["precio"]),
        "observaciones": observaciones,
        "opciones": [], "opciones_ok": True, "falta_elegir": "",
        "lleva_salsas": False, "salsas_ok": True,
        "lleva_sabores": False, "sabores_ok": True,
        "franja_id": opciones[0].get("franja_id"),
    }


def _ya_en_el_pedido(dijo: str, en_pedido, por_nombre: dict) -> dict | None:
    """«Dos arepas» cuando el pedido ya trae «Arepa rellena»: habla de esa, no de
    otra arepa. Solo si hay una sola del pedido que encaje y se vende ahora."""
    dichas = _raices(_clave_nombre(dijo))
    if not _dice_un_nombre(dichas):
        return None
    encajan = [
        por_nombre[n] for n in dict.fromkeys(en_pedido or [])
        if n in por_nombre and dichas <= _raices(_clave_nombre(n))
    ]
    return encajan[0] if len(encajan) == 1 else None


def _menu_por_contenido(dicho: str, opciones: list[dict]) -> tuple[dict, str] | None:
    """«Carne asada, lenteja» sin decir el número (regla del negocio, 18 nov): el
    bot no pregunta «¿Menú 1 o Menú 2?», lee lo que trae cada menú. Decide la
    PROTEÍNA que nombró; si no nombró ninguna, el principio. Si pidió el principio de
    otro menú, va de nota para cocina («Lenteja en vez de fríjol»). Devuelve
    (menú, nota) o None si el contenido no alcanza para decidir."""
    menus = [o for o in opciones if es_menu_numerado(o["nombre"]) and (o.get(PROTEINA) or o.get(PRINCIPIO))]
    if len(menus) < 2 or len(menus) != len(opciones):
        return None
    dichas = _raices_plato(dicho)

    def coincide(menu: dict, campo: str) -> int:
        return len(_raices_plato(menu.get(campo) or "") & dichas)

    elegido = None
    for campo in (PROTEINA, PRINCIPIO):
        puntos = [coincide(m, campo) for m in menus]
        mejor = max(puntos)
        if mejor and puntos.count(mejor) == 1:
            elegido = menus[puntos.index(mejor)]
            break
    if elegido is None:
        return None
    nota = ""
    otros = [m[PRINCIPIO] for m in menus if m is not elegido and coincide(m, PRINCIPIO)]
    if elegido.get(PRINCIPIO) and not coincide(elegido, PRINCIPIO) and len(otros) == 1:
        propio = elegido[PRINCIPIO]
        nota = f"{otros[0]} en vez de {propio[:1].lower()}{propio[1:]}"
    return elegido, nota


def _almuerzo_por_partes(datos: dict, candidatos: list[dict], texto: str, lineas=()) -> dict:
    """«pollo / frijol / Huevo / jugo» (caso real, 23 nov): el cliente escribe las
    partes de UN almuerzo. La IA las tomó como cuatro cosas: preguntaba por el pollo,
    sumaba otro menú por el fríjol y decía que no había huevo. Aquí la proteína elige el
    menú, el principio de otro menú va de nota, el huevo o la fruta van por la sopa y
    el jugo ya viene. Solo si el mensaje no dice nada más y no hay otro menú posible;
    si no, sigue el camino de siempre. `lineas`: lo que ya lleva el pedido."""
    if datos.get("intencion") != "pedido" or "?" in texto or intenciones.cliente_cambia_bebida(texto):
        return datos
    menus = [c for c in candidatos if es_menu_numerado(c["nombre"]) and c.get(PROTEINA)]
    raices = {m["nombre"]: {c: _raices_plato(m.get(c) or "") for c in (PROTEINA, PRINCIPIO)} for m in menus}
    de_menus = {raiz for partes in raices.values() for grupo in partes.values() for raiz in grupo}
    # «frutas» y «huevos» son lo mismo que «fruta» y «huevo».
    dichas = {{"frutas": "fruta", "huevos": "huevo"}.get(p, p)[:5] for p in intenciones.palabras_del_almuerzo(texto)}
    cambio = {"huevo", "fruta"} & dichas
    con_sopa = "sopa" in dichas
    bebida = {p[:5] for p in _PALABRAS_BEBIDA} & dichas
    if (dichas - de_menus - bebida - {"huevo", "fruta", "sopa"} or len(cambio) > 1
            or (cambio and con_sopa) or de_menus & {"huevo", "fruta"}):
        return datos
    elegidos = [m for m in menus if raices[m["nombre"]][PROTEINA] & dichas]
    principios = [m for m in menus if raices[m["nombre"]][PRINCIPIO] & dichas]
    if len(elegidos) != 1 or len({_normalizar_texto(m[PRINCIPIO]) for m in principios}) > 1:
        return datos
    if not (principios or cambio or con_sopa or bebida):
        return datos  # «pollo» a secas: lo resuelven las reglas de siempre
    menu = elegidos[0]
    almuerzos = [l for l in lineas if es_menu_numerado(l.get("nombre") or "") and not l.get("aclarar_opciones")]
    if len(almuerzos) > 1 or any(l["nombre"] != menu["nombre"] or l.get("cantidad") != 1 for l in almuerzos):
        return datos
    proteina = raices[menu["nombre"]][PROTEINA] & dichas
    if not almuerzos and any(c.get("especial") and proteina & _raices_plato(c["nombre"]) for c in candidatos):
        return datos  # también es un especial: se le pregunta cuál quiere

    # De lo que ya había dicho se conserva lo que esta lista no vuelve a decir.
    nota = ""
    for parte in ((almuerzos[0].get("observaciones") or "") if almuerzos else "").split(","):
        de = _raices_plato(parte)
        if (cambio or con_sopa) and de & {"huevo", "fruta", "sopa"}:
            continue
        if bebida and intenciones.cambia_por_bebida(parte):
            continue
        if principios and any(de & r[PRINCIPIO] for r in raices.values()):
            continue
        nota = _sumar_nota(nota, parte.strip())
    if principios and menu not in principios:
        otro, propio = principios[0][PRINCIPIO], menu.get(PRINCIPIO) or ""
        nota = _sumar_nota(nota, f"{otro} en vez de {propio[:1].lower()}{propio[1:]}" if propio else otro)
    if cambio:
        nota = _sumar_nota(nota, f"{cambio.pop()} en vez de sopa")
    elif con_sopa:
        nota = _sumar_nota(nota, "con sopa")
    item = {"nombre_catalogo": menu["nombre"], "cantidad": 1, "observaciones": nota}
    return {**datos, "items": [item], "dudas": [], "no_disponibles": [], "fuera_de_horario": [],
            "cambios_no_permitidos": []}


def _almuerzos_sin_escoger(datos: dict, candidatos: list[dict], texto: str) -> dict:
    """«Me ayudas con dos almuerzos» (1 dic) con dos menús hoy: la IA escogió el Menú 1
    sola y, cuando la clienta detalló uno, el pedido quedó en uno. Si pidió N
    almuerzos sin número ni nada de lo que trae un menú, y la IA solo devolvió menús
    numerados, se le pregunta cuál (con lo que trae cada uno)."""
    if datos.get("intencion") != "pedido" or datos.get("dudas"):
        return datos
    cuantos = intenciones.almuerzos_sin_decir_cual(texto)
    items = datos.get("items") or []
    menus = [c for c in candidatos if es_menu_numerado(c["nombre"])]
    if (not cuantos or len(menus) < 2 or not items
            or not all(es_menu_numerado(it.get("nombre_catalogo") or "") for it in items)
            or any((it.get("observaciones") or "").strip() for it in items)
            or _menu_por_contenido(texto, menus) is not None):
        return datos
    duda = {"dijo": "almuerzo", "cantidad": cuantos, "observaciones": "",
            "opciones": [m["nombre"] for m in menus]}
    return {**datos, "items": [], "dudas": [duda]}


# El jugo y la ensalada del almuerzo son acompañantes: no tienen cambio (regla de la
# dueña, nota del menú). «Coca-Cola en vez de jugo» (1 dic) quedó como nota y no se
# cobró: la bebida va aparte, una por almuerzo.
_BEBIDA_PEDIDA = r"(?P<bebida>coca[\s-]?colas?|cocacolas?|cocas?|gaseosas?|colombianas?|pony|sprite|postobon|quatro|manzana)"
_BEBIDA_POR_JUGO = re.compile(
    rf"(?:\b(?:con\s+)?(?:una\s+)?{_BEBIDA_PEDIDA}\s+(?:en\s+vez|en\s+lugar|a\s+cambio)\s+del?\s+jugo\b"
    rf"|\b(?:cambiar\s+|cambio\s+)?(?:el\s+)?jugo\s+por\s+(?:una\s+)?{_BEBIDA_PEDIDA.replace('bebida', 'bebida2')})"
)
_ENSALADA_POR_OTRA = re.compile(
    r"\b(?:con\s+)?[a-z]+(?:\s+[a-z]+)?\s+(?:en\s+vez|en\s+lugar|a\s+cambio)\s+de\s+(?:la\s+)?ensalada\b"
    r"|\b(?:cambiar\s+|cambio\s+)?(?:la\s+)?ensalada\s+por\s+[a-z]+(?:\s+[a-z]+)?"
)


_TILDES = str.maketrans("áéíóúüàèìòùâêîôûäëïöñÁÉÍÓÚÜÑ", "aeiouuaeiouaeiouaeionAEIOUUN")


def _sin_tildes(texto: str) -> str:
    """Minúsculas y sin tildes, con el mismo largo que el original."""
    return (texto or "").translate(_TILDES).lower()


def _limpiar_nota(nota: str) -> str:
    partes = [p.strip(" .;") for p in re.split(r"[,;]", nota) if p.strip(" .;")]
    return ", ".join(partes)


def _bebida_del_catalogo(dicha: str, candidatos: list[dict]) -> dict | None:
    """«coca cola» → la Coca-Cola personal; «gaseosa» → la personal si la hay."""
    def junto(nombre: str) -> str:
        return re.sub(r"[\s-]+", "", _normalizar_texto(nombre))

    dicha = junto(dicha)
    bebidas = [c for c in candidatos if _es_bebida(c)]
    if dicha.startswith(("coca", "gaseosa")):
        parecidas = [c for c in bebidas if "coca" in junto(c["nombre"]) or "gaseosa" in junto(c["nombre"])]
    else:
        parecidas = [c for c in bebidas if dicha[:5] in junto(c["nombre"])]
    elegidas = [c for c in parecidas if "personal" in junto(c["nombre"])] or parecidas
    return min(elegidas, key=lambda c: c.get("precio") or 0) if elegidas else None


# «Gaseosa» a secas (1 dic): hay Coca-Cola personal y Gaseosa 1.5 L; se pregunta cuál.
# Con estas palabras ya dijo cuál.
_DICE_CUAL_GASEOSA = re.compile(r"\b(?:coca|cocacola|cola|personal|litro|litros|grande|pequena|mini|400|1[.,]5)\b")


def _gaseosas(candidatos: list[dict]) -> list[dict]:
    return [c for c in candidatos if _es_bebida(c) and re.search(r"gaseosa|coca", _normalizar_texto(c["nombre"]))]


def _gaseosa_sin_decir_cual(datos: dict, candidatos: list[dict], texto: str) -> dict:
    """Si el cliente dijo solo «gaseosa» y la IA escogió una, se le pregunta cuál."""
    limpio = _sin_tildes(texto)
    opciones = _gaseosas(candidatos)
    if (len(opciones) < 2 or not re.search(r"\bgaseosas?\b", limpio) or _DICE_CUAL_GASEOSA.search(limpio)
            or datos.get("intencion") not in ("pedido", "corregir_pedido")):
        return datos
    nombres = {c["nombre"] for c in opciones}
    items, dudas = [], list(datos.get("dudas") or [])
    for it in datos.get("items") or []:
        if it.get("nombre_catalogo") in nombres:
            dudas.append({"dijo": "gaseosa", "cantidad": int(it.get("cantidad") or 1),
                          "observaciones": it.get("observaciones") or "", "opciones": sorted(nombres)})
        else:
            items.append(it)
    return {**datos, "items": items, "dudas": dudas}


def _acompanantes_sin_cambio(datos: dict, candidatos: list[dict]) -> tuple[dict, str]:
    """Quita de las notas de los almuerzos el cambio del jugo o de la ensalada y avisa
    la regla. La bebida que pidió por el jugo se agrega aparte, una por almuerzo.
    «Sin ensalada» y «arroz por ensalada» sí se pueden. Devuelve (datos, aviso)."""
    if datos.get("intencion") not in ("pedido", "corregir_pedido"):
        return datos, ""
    por_nombre = {c["nombre"]: c for c in candidatos}
    items, bebidas, avisar, gaseosas_sin_cual = [], {}, False, 0
    for it in datos.get("items") or []:
        nota = it.get("observaciones") or ""
        candidato = por_nombre.get(it.get("nombre_catalogo")) or {}
        if not nota or not (es_menu_numerado(it.get("nombre_catalogo") or "") or candidato.get("especial")):
            items.append(it)
            continue
        # Se busca sin tildes, pero se recorta la nota original: cocina la lee como la
        # escribió el cliente (mismas posiciones: el cambio de tildes es letra por letra).
        original = nota
        m = _BEBIDA_POR_JUGO.search(_sin_tildes(nota))
        if m:
            avisar = True
            dicha = m.group("bebida") or m.group("bebida2")
            bebida = _bebida_del_catalogo(dicha, candidatos)
            if dicha.startswith("gaseosa") and len(_gaseosas(candidatos)) >= 2:
                gaseosas_sin_cual += int(it.get("cantidad") or 1)  # «gaseosa» a secas: se pregunta cuál
            elif bebida is not None:
                bebidas[bebida["nombre"]] = bebidas.get(bebida["nombre"], 0) + int(it.get("cantidad") or 1)
            nota = nota[:m.start()] + nota[m.end():]
        e = _ENSALADA_POR_OTRA.search(_sin_tildes(nota))
        if e and not re.search(r"\barroz\b", e.group(0)):
            avisar = True
            nota = nota[:e.start()] + nota[e.end():]
        if nota != original:
            it = {**it, "observaciones": _limpiar_nota(nota)}
        items.append(it)
    if not avisar:
        return datos, ""
    ya = {it.get("nombre_catalogo") for it in items}
    for nombre, cantidad in bebidas.items():
        if nombre not in ya:
            items.append({"nombre_catalogo": nombre, "cantidad": cantidad, "observaciones": ""})
    dudas = list(datos.get("dudas") or [])
    if gaseosas_sin_cual:
        dudas.append({"dijo": "gaseosa", "cantidad": gaseosas_sin_cual, "observaciones": "",
                      "opciones": sorted(c["nombre"] for c in _gaseosas(candidatos))})
    return ({**datos, "items": items, "dudas": dudas},
            respuestas.texto_acompanantes_sin_cambio(list(bebidas), gaseosa_aparte=bool(gaseosas_sin_cual)))


def _almuerzo_que_es_especial(datos: dict, candidatos: list[dict], texto: str) -> dict:
    """«Por favor 1 almuerzo / 1 especial carne a la plancha» (caso real, 27 nov): es UN
    almuerzo y la línea de abajo dice cuál. La IA devolvió Menú 1 + el especial y cobró
    los dos. Si pidió N almuerzos sin decir cuál y la IA trae N del especial más N de
    menús que el cliente no nombró (ni por número ni por su proteína), se quitan los
    menús; sus notas pasan al especial si es uno solo."""
    if datos.get("intencion") != "pedido":
        return datos
    pedidos = intenciones.almuerzos_sin_decir_cual(texto)
    if not pedidos:
        return datos
    por_nombre = {c["nombre"]: c for c in candidatos}
    items = datos.get("items") or []
    menus = [it for it in items if es_menu_numerado(it.get("nombre_catalogo") or "")]
    especiales = [it for it in items if (por_nombre.get(it.get("nombre_catalogo")) or {}).get("especial")]
    if (not menus or not especiales
            or sum(it.get("cantidad") or 0 for it in menus) != pedidos
            or sum(it.get("cantidad") or 0 for it in especiales) != pedidos):
        return datos
    # «1 almuerzo de pollo, 1 especial de carne»: nombró lo que trae el menú, son dos.
    del_especial = set().union(*(_raices_plato(it["nombre_catalogo"]) for it in especiales))
    dichas = _raices_plato(texto) - del_especial
    for it in menus:
        menu = por_nombre.get(it["nombre_catalogo"]) or {}
        if _raices_plato(menu.get(PROTEINA) or "") & dichas:
            return datos
    notas = [it["observaciones"] for it in menus if it.get("observaciones")]
    if notas and len(especiales) == 1:
        nota = especiales[0].get("observaciones") or ""
        for n in notas:
            nota = _sumar_nota(nota, n)
        con_nota = {**especiales[0], "observaciones": nota}
        quedan = [con_nota if it is especiales[0] else it for it in items if it not in menus]
    else:
        quedan = [it for it in items if it not in menus]
    return {**datos, "items": quedan}


def _sumar_nota(observaciones: str, nota: str) -> str:
    """Agrega la nota si las observaciones no la dicen ya."""
    observaciones = (observaciones or "").strip()
    if not nota or _raices_plato(nota) <= _raices_plato(observaciones):
        return observaciones
    return f"{observaciones}, {nota}" if observaciones else nota


_PALABRAS_BEBIDA = {"bebida", "bebidas", "jugo", "jugos", "limonada", "limonadas", "fresco", "refresco"}


def _es_nota_de_bebida(nombre: str) -> bool:
    """«Bebida sin azúcar», «el jugo sin hielo»: habla del jugo del almuerzo."""
    return bool(_PALABRAS_BEBIDA & set(palabras_texto(nombre)))


# Palabras que acompañan al componente sin nombrarlo: «porción de lenteja aparte».
_RELLENO_COMPONENTE = {"porci", "apart", "adici", "extra", "solo", "sola", "solit", "mas", "otra", "otro"}


def _componente_del_menu(nombre: str, menus: list[dict]) -> tuple[str, list[dict]] | None:
    """«Porción de lenteja», «la carne aparte»: nombra la proteína o el principio de
    un menú de hoy. Devuelve (ese componente, menús que lo traen) o None."""
    dichas = _raices_plato(nombre) - _RELLENO_COMPONENTE
    if not dichas:
        return None
    for campo in (PRINCIPIO, PROTEINA):
        traen = [m for m in menus if m.get(campo) and dichas <= _raices_plato(m[campo])]
        if traen:
            return traen[0][campo], traen
    return None


def _componentes_como_nota(datos: dict, candidatos: list[dict], texto: str,
                           lineas_pedido=()) -> dict:
    """Regla del negocio (18 nov): «porción de lenteja» es el principio y «porción de
    carne» la proteína de un menú, no un producto que falte. Con un almuerzo en el
    pedido (el de este mensaje o, si no trae, el que ya se está armando), va de nota
    en ese almuerzo: «lenteja aparte» si lo pide aparte, con sus palabras si no; si
    habla de alergia, la nota lo dice. Sin almuerzo, sigue siendo «no lo hay».
    `lineas_pedido`: las líneas del borrador ({nombre, cantidad, observaciones})."""
    faltantes = list(datos.get("no_disponibles") or [])
    menus = [c for c in candidatos if es_menu_numerado(c["nombre"]) and (c.get(PROTEINA) or c.get(PRINCIPIO))]
    if not faltantes or not menus:
        return datos
    items = [dict(it) for it in datos.get("items") or []]
    del_mensaje = [it for it in items if es_menu_numerado(it.get("nombre_catalogo") or "")]
    del_borrador = [] if del_mensaje else [
        {"nombre_catalogo": l["nombre"], "cantidad": l.get("cantidad") or 1,
         "observaciones": l.get("observaciones") or ""}
        for l in lineas_pedido if es_menu_numerado(l.get("nombre") or "") and not l.get("aclarar_opciones")
    ]
    almuerzos = del_mensaje or del_borrador
    if not almuerzos:
        return datos
    dicho = _normalizar_texto(texto)
    alergia = "alergi" in dicho
    quedan, tocados = [], []
    for nombre in faltantes:
        encontrado = _componente_del_menu(nombre, menus)
        if encontrado is None:
            quedan.append(nombre)
            continue
        componente, traen = encontrado
        componente = componente[:1].lower() + componente[1:]
        nota = f"{componente} aparte" if "aparte" in dicho or "aparte" in _normalizar_texto(nombre) else nombre.strip()
        if alergia:
            nota += " (alergia)"
        nombres_traen = {m["nombre"] for m in traen}
        destino = [it for it in almuerzos if it["nombre_catalogo"] in nombres_traen] or almuerzos
        for it in destino:
            it["observaciones"] = _sumar_nota(it.get("observaciones", ""), nota)
            if it not in tocados:
                tocados.append(it)
    if len(quedan) == len(faltantes):
        return datos
    if del_borrador:
        items += tocados  # misma línea y misma cantidad: solo cambia la nota
    return {**datos, "items": items, "no_disponibles": quedan}


# «Agrégale otro menú con la lenteja aparte» sí pide algo más: no es solo una nota.
_PIDE_AGREGAR = {
    "agrega", "agregale", "agregue", "agreguele", "agregar", "otro", "otra", "otros", "otras", "mas",
    "tambien", "adicional", "suma", "sumale", "aumenta", "aumentale",
}


def _es_nota_de_almuerzo_confirmado(conversacion: Conversacion, datos: dict,
                                    candidatos: list[dict], texto: str) -> bool:
    """«La lenteja aparte» con el almuerzo ya confirmado hoy (sin pedido armándose):
    es una indicación para cocina sobre ese almuerzo, no un pedido nuevo ni otro
    almuerzo. Así no sale «No tengo «Porción de lenteja»» si la IA lo tomó como
    pedido, ni se suma un almuerzo si devolvió el mismo menú. Regla del negocio, 18 nov.

    Cuenta si el mensaje nombra la proteína o el principio de un menú de hoy, el
    pedido del día trae un almuerzo y la IA no pidió nada más: lo que dejó como «no
    disponible» es solo ese componente (o la bebida) y, si devolvió productos, son los
    mismos almuerzos del pedido, sin palabras de agregar y marcado como corrección."""
    if datos.get("dudas") or datos.get("quitar_items") or datos.get("entrega_tipo"):
        return False
    menus = [c for c in candidatos if es_menu_numerado(c["nombre"]) and (c.get(PROTEINA) or c.get(PRINCIPIO))]
    dichas = _raices_plato(texto)
    if not any(m.get(c) and _raices_plato(m[c]) <= dichas for m in menus for c in (PROTEINA, PRINCIPIO)):
        return False
    pedido = pedido_del_dia(cliente_id=conversacion.cliente_id)
    if pedido is None:
        return False
    almuerzos = {_clave_nombre(l["nombre"]) for l in _lineas_del_pedido(pedido) if es_menu_numerado(l["nombre"])}
    if not almuerzos:
        return False
    if any(_componente_del_menu(n, menus) is None and not _es_nota_de_bebida(n)
           for n in datos.get("no_disponibles") or []):
        return False
    items = datos.get("items") or []
    if items and (
        datos.get("intencion") != "corregir_pedido"
        or not es_editable(pedido)
        or palabras_texto(texto) & _PIDE_AGREGAR
        or any(_clave_nombre(it.get("nombre_catalogo") or "") not in almuerzos for it in items)
    ):
        return False
    return bool(items or datos.get("no_disponibles") or datos.get("intencion") == "corregir_pedido")


def _separar_dudas(datos: dict, candidatos: list[dict], texto: str,
                   en_pedido=()) -> tuple[dict, list[dict]]:
    """Las dudas de la IA, validadas contra el catálogo, más lo que dejó en
    «no_disponibles» y coincide con varios productos («arepa»): antes de decirle
    «no lo hay», se le pregunta. Si el pedido ya trae uno que encaja, es ese y no se
    pregunta. `en_pedido`: nombres de lo que ya lleva. Devuelve (datos sin eso,
    líneas en duda)."""
    por_nombre = {c["nombre"]: c for c in candidatos}
    # La IA a veces escribe las opciones entre comillas («Desayuno completo») o con
    # otras mayúsculas: se descartaban todas y el cliente que dijo «para un
    # desayuno» terminó con una persona (caso real, 30 nov).
    por_clave = {_clave_nombre(c["nombre"]): c for c in candidatos}

    def _opcion(nombre: str) -> dict | None:
        limpio = (nombre or "").strip().strip("«»\"'“”*").strip()
        return por_nombre.get(limpio) or por_clave.get(_clave_nombre(limpio))

    items = list(datos.get("items") or [])
    en_duda, faltantes = [], []

    for duda in datos.get("dudas") or []:
        opciones = list({
            o["nombre"]: o for o in (_opcion(n) for n in duda.get("opciones") or []) if o is not None
        }.values())
        dijo = (duda.get("dijo") or "").strip()
        cantidad = max(int(duda.get("cantidad") or 1), 1)
        observaciones = (duda.get("observaciones") or "").strip()
        del_pedido = _ya_en_el_pedido(dijo, en_pedido, por_nombre)
        por_contenido = _menu_por_contenido(f"{dijo} {observaciones}", opciones) if dijo else None
        if del_pedido is not None:
            items.append({"nombre_catalogo": del_pedido["nombre"], "cantidad": cantidad,
                          "observaciones": observaciones})
        elif por_contenido is not None:
            menu, nota = por_contenido
            items.append({"nombre_catalogo": menu["nombre"], "cantidad": cantidad,
                          "observaciones": _sumar_nota(observaciones, nota)})
        elif len(opciones) >= 2 and dijo:
            en_duda.append(_item_en_duda(dijo=dijo, cantidad=cantidad, observaciones=observaciones,
                                         opciones=opciones))
        elif opciones:
            items.append({"nombre_catalogo": opciones[0]["nombre"], "cantidad": cantidad,
                          "observaciones": observaciones})
        elif dijo:
            faltantes.append(dijo)

    for nombre in datos.get("no_disponibles") or []:
        dichas = _raices(_clave_nombre(nombre))
        exacto = any(
            dichas and _raices(_clave_nombre(n)) == dichas
            for c in candidatos for n in _nombres_del_producto(c)
        )
        parientes = [
            c for c in candidatos
            if _dice_un_nombre(dichas)
            and any(dichas < _raices(_clave_nombre(n)) for n in _nombres_del_producto(c))
        ]
        del_pedido = None if exacto else _ya_en_el_pedido(nombre, en_pedido, por_nombre)
        if del_pedido is not None:
            items.append({"nombre_catalogo": del_pedido["nombre"],
                          "cantidad": _cantidad_dicha(texto, nombre), "observaciones": ""})
        elif exacto or intenciones.pide_mixto(nombre) or not parientes:
            faltantes.append(nombre)
        elif len(parientes) == 1 and len(familia := _misma_familia(nombre, parientes[0], candidatos)) > 1:
            # «Hamburguesa sencilla» (27 nov) solo cabe en «hamburguesa doble carne
            # sencilla», pero el cliente no dijo «doble carne» y hay otras
            # hamburguesas: se le pregunta cuál, no se adivina.
            en_duda.append(_item_en_duda(dijo=nombre, cantidad=_cantidad_dicha(texto, nombre),
                                         observaciones="", opciones=familia))
        elif len(parientes) == 1:
            items.append({"nombre_catalogo": parientes[0]["nombre"],
                          "cantidad": _cantidad_dicha(texto, nombre), "observaciones": ""})
        elif (por_contenido := _menu_por_contenido(nombre, parientes)) is not None:
            menu, nota = por_contenido
            items.append({"nombre_catalogo": menu["nombre"],
                          "cantidad": _cantidad_dicha(texto, nombre), "observaciones": nota})
        else:
            en_duda.append(_item_en_duda(dijo=nombre, cantidad=_cantidad_dicha(texto, nombre),
                                         observaciones="", opciones=parientes))

    # «Bebida sin azúcar» no es un producto: es cómo quiere el jugo del almuerzo
    # (regla del negocio, 18 nov). Va de nota en los almuerzos del pedido.
    de_bebida = [n for n in faltantes if _es_nota_de_bebida(n)]
    if de_bebida and any(es_menu_numerado(it.get("nombre_catalogo") or "") for it in items):
        con_nota = []
        for it in items:
            if es_menu_numerado(it.get("nombre_catalogo") or ""):
                observaciones = it.get("observaciones", "")
                for nota in de_bebida:
                    observaciones = _sumar_nota(observaciones, nota)
                it = {**it, "observaciones": observaciones}
            con_nota.append(it)
        items = con_nota
        faltantes = [n for n in faltantes if n not in de_bebida]
    return {**datos, "items": items, "no_disponibles": faltantes}, en_duda


def _quitar_dudas_resueltas(actuales: dict[str, dict], nuevos: list[dict]) -> None:
    """La IA ya dijo cuál de las opciones quiere: la línea de espera sobra."""
    for nombre, actual in list(actuales.items()):
        opciones = {o["nombre"] for o in actual.get("aclarar_opciones") or []}
        for it in nuevos:
            if it["nombre"] in opciones:
                it["observaciones"] = it["observaciones"] or actual.get("observaciones", "")
                del actuales[nombre]
                break


def _anotar_opciones_dichas(actuales: dict[str, dict], nuevos: list[dict], texto: str,
                            datos: dict) -> None:
    """El bot preguntó «Para tu Desayuno completo escoge…» y el cliente respondió
    «Rancheros / Caldo de papa con huevo / Pan», pero la IA devolvió el pedido sin
    ítems (caso real, 18 nov: tres veces seguidas, y el bot repetía la pregunta).
    Si un solo plato espera opciones y la IA no lo devolvió, lo que el mensaje
    escoge de sus grupos pendientes pasa a su nota. Lo decide el código porque la
    IA no siempre sigue esa regla.

    No aplica si quita algo, dice «solo…» o «viene incluido» (corrige el pedido, no
    escoge), ni con una opción que nombra otra línea del pedido: con «Caldo de
    costilla» aparte, «quítame el caldo» habla de esa línea."""
    if (datos.get("quitar_items") or intenciones.pide_solo_esto(texto or "")
            or intenciones.dice_que_viene_incluido(texto or "")):
        return
    devueltos = {it["nombre"] for it in nuevos}
    esperan = [
        it for nombre, it in actuales.items()
        if not it.get("opciones_ok", True) and nombre not in devueltos
    ]
    if len(esperan) != 1 or not texto:
        return
    item = esperan[0]
    pendientes = intenciones.opciones_pendientes(item.get("opciones") or [], item.get("observaciones", ""))
    otras_lineas = {_raiz_del_nombre(n) for n, it in actuales.items() if it is not item}
    elegidas = [
        e for e in intenciones.opciones_elegidas(pendientes, texto)
        if not _raices_plato(e) & otras_lineas
    ]
    if not elegidas:
        return
    previa = item.get("observaciones") or ""
    item["observaciones"] = ", ".join(x for x in (previa, *elegidas) if x)
    _marcar_opciones(item)


def _items_sin_opciones(borrador: BorradorPedido) -> list[dict]:
    """Ítems a los que les falta escoger opciones de su descripción (pan o
    arepa…). Los borradores viejos, sin la clave, cuentan como completos."""
    return [it for it in (borrador.items or []) if not it.get("opciones_ok", True)]


def _items_sin_salsas(borrador: BorradorPedido) -> list[dict]:
    return [
        it for it in (borrador.items or [])
        if it.get("lleva_salsas") and not it.get("salsas_ok")
    ]


# Regla de comidas rápidas: las empanadas solas se venden desde 4. Con otro
# producto de comidas rápidas (perro, hamburguesa…), cualquier cantidad. Una
# bebida, un adicional o un helado no cuentan (29 nov: «dos empanadas y una coca
# cola personal» pasó sin el mínimo).
MINIMO_EMPANADAS_SOLAS = 4
_RAICES_BEBIDA = ("gaseo", "coca", "cola", "jugo", "agua", "limon", "pony", "sprit", "postob", "bebid")


def _es_empanada(item: dict) -> bool:
    return "empanada" in _normalizar_texto(item.get("nombre") or "")


def _es_bebida(item: dict) -> bool:
    palabras_nombre = _normalizar_texto(item.get("nombre") or "").split()
    return any(p.startswith(_RAICES_BEBIDA) or p == "te" for p in palabras_nombre)


def _empanadas_solas_sin_minimo(borrador: BorradorPedido) -> int:
    """Cuántas empanadas lleva, si el pedido de comidas rápidas no trae otro plato
    de comidas rápidas y no llega al mínimo; 0 si no aplica."""
    from apps.pagos.negocios import CLAVE_FRANJA_RAPIDAS

    items = borrador.items or []
    empanadas = [it for it in items if _es_empanada(it)]
    if not empanadas:
        return 0
    rapidas = set(
        Franja.objects.filter(clave=CLAVE_FRANJA_RAPIDAS).values_list("pk", flat=True)
    )
    if not any(it.get("franja_id") in rapidas for it in empanadas):
        return 0
    platos = [
        it for it in items
        if not _es_empanada(it) and not _es_bebida(it) and not it.get("adicional")
        and it.get("franja_id") in rapidas
    ]
    if platos:
        return 0
    cuantas = sum(int(it.get("cantidad") or 0) for it in empanadas)
    return cuantas if cuantas < MINIMO_EMPANADAS_SOLAS else 0


_ES_AJI = re.compile(r"^(?:(?:con|sin|y|de|un|una|poquito|poco|harto|mucho)\s+)*aji(?:es)?$")


def _aji_es_nota(datos: dict) -> dict:
    """«Con ají», «sin ají»: las empanadas lo pueden llevar. No es un producto y no
    se le dice «no lo tengo»: pasa a la nota de las empanadas del mensaje."""
    sueltos = [n for n in datos.get("no_disponibles") or [] if _ES_AJI.match(_normalizar_texto(n).strip())]
    empanadas = [it for it in datos.get("items") or [] if "empanada" in _normalizar_texto(it.get("nombre_catalogo") or "")]
    if not sueltos or not empanadas:
        return datos
    nota = "sin ají" if any(_normalizar_texto(n).startswith("sin") for n in sueltos) else "con ají"
    items = []
    for it in datos["items"]:
        previa = it.get("observaciones") or ""
        if it in empanadas and "aji" not in _normalizar_texto(previa):
            it = {**it, "observaciones": ", ".join(x for x in (previa, nota) if x)}
        items.append(it)
    return {**datos, "items": items, "no_disponibles": [n for n in datos["no_disponibles"] if n not in sueltos]}


@transaction.atomic
def confirmar_borrador(*, borrador: BorradorPedido) -> Pedido:
    """Crea el pedido real. Nunca se salta `crear_pedido`: mismos chequeos
    (cliente activo, productos vendibles, etc.) que un pedido tomado a mano."""
    if not borrador.items:
        raise ValidationError("El borrador no tiene ítems.")
    if not borrador.cliente_id:
        raise ValidationError("Falta el cliente (apartamento) del borrador.")

    cliente = Cliente.objects.get(pk=borrador.cliente_id)
    items = _items_de_pedido(borrador.items)
    # Si el medio elegido se desactivó mientras tanto, el pedido sale sin él
    # (no se pierde el pedido por eso).
    metodo_pago = (
        MetodoPago.objects.filter(pk=borrador.metodo_pago_id, estado=MetodoPago.Estado.ACTIVO).first()
        if borrador.metodo_pago_id else None
    )
    observaciones = "Pedido tomado por el bot de WhatsApp."
    # Un apartamento puede tener varios números: cocina y caja ven quién pidió.
    quien = borrador.conversacion.nombre_quien_escribe
    if quien:
        observaciones += f" Pidió: {quien}."
    billete = billete_del_borrador(borrador)
    if billete and metodo_pago and respuestas.es_efectivo(metodo_pago.nombre):
        observaciones += " " + nota_billete_pedido(billete, borrador.total)
    pago_dividido = partes_del_borrador(borrador)
    if pago_dividido:
        observaciones += " " + nota_pago_dividido(pago_dividido)
    observaciones = con_destino(observaciones, destino_del_borrador(borrador))
    # La hora que pidió va de primera en la nota: cocina la ve resaltada.
    observaciones = con_entrega(observaciones, entrega_del_borrador(borrador))
    pedido = crear_pedido(
        cliente=cliente,
        items=items,
        origen=Pedido.Origen.WHATSAPP,
        observaciones=observaciones,
        metodo_pago=metodo_pago,
    )
    # Cliente con cuenta que no eligió medio de pago: el resumen le dijo «se
    # carga a tu cuenta». Si luego quiere pagarlo, entra como abono.
    if not borrador.metodo_pago_id and pedido.total > 0 and carga_a_cuenta(cliente.pk):
        convertir_faltante_a_cuenta(pedido, observaciones=f"Pedido #{pedido.pk} por WhatsApp")
    borrador.estado = BorradorPedido.Estado.CONFIRMADO
    borrador.pedido_id = pedido.pk
    borrador.save(update_fields=["estado", "pedido_id", "actualizado_en"])
    _traer_pago_previo(borrador, pedido)
    return pedido


# Con qué billete paga en efectivo. Va en `borrador.observaciones` (el bot no
# la usa para nada más) como «Paga con: 50000»; al confirmar se convierte en
# la nota de vueltas del pedido.
PREFIJO_BILLETE = "Paga con: "


def billete_del_borrador(borrador: BorradorPedido) -> int | None:
    m = re.search(rf"{PREFIJO_BILLETE}(\d+)", borrador.observaciones or "")
    return int(m.group(1)) if m else None


def carga_a_cuenta(cliente_id) -> bool:
    """¿El cliente tiene cuenta acumulada activa? Entonces su pedido se carga
    a la cuenta y no se le pregunta el medio de pago."""
    if not cliente_id:
        return False
    return Cliente.objects.filter(
        pk=cliente_id, estado=Cliente.Estado.ACTIVO, cuenta_acumulada_activa=True
    ).exists()


def saldo_por_recordar(cliente_id) -> Decimal:
    """Lo que debe un cliente SIN cuenta acumulada, para recordárselo al pedir
    otra vez: su saldo más lo que falta de pedidos de días anteriores. Los de
    cuenta acumulada ya reciben sus recordatorios y su pedido se carga allá."""
    cliente = Cliente.objects.filter(pk=cliente_id, estado=Cliente.Estado.ACTIVO).first() if cliente_id else None
    if cliente is None or cliente.cuenta_acumulada_activa:
        return Decimal("0")
    return max(cliente.saldo_pendiente, Decimal("0")) + faltante_pedidos_anteriores(cliente.pk)


def entrega_del_borrador(borrador: BorradorPedido) -> str:
    """«Antes de las 12:00 p. m.» si el cliente dijo cuándo lo quiere."""
    return separar_entrega(borrador.observaciones)[0]


def destino_del_borrador(borrador: BorradorPedido) -> str:
    """«1502» si este pedido va a otro apartamento distinto al del cliente."""
    return separar_destino(borrador.observaciones)[0]


def _destino_para(cliente_id, apartamento: str) -> str | None:
    """A dónde va el pedido de este cliente según lo que escribió: "" si es su
    propio apartamento, el destino si es otro y None si no trae ningún número.
    Nunca toca al cliente: su apartamento sigue siendo el mismo."""
    apartamento = " ".join((apartamento or "").split())[:60]
    dichos = re.findall(r"\d+", apartamento)
    if not dichos:
        return None
    cliente = Cliente.objects.filter(pk=cliente_id).first() if cliente_id else None
    suyos = re.findall(r"\d+", cliente.nombre_o_referencia) if cliente else []
    # «304» es de «Torre 2 apto 304», y «2304» también; «Torre 3 apto 304» no.
    mismo_numero = suyos and (set(dichos) <= set(suyos) or "".join(dichos) == "".join(suyos))
    # Hay números iguales en distintos conjuntos: para el cliente «818», «Roble
    # 818» es otro lugar. Sin conjunto, el número solo se refiere al suyo.
    if mismo_numero and (
        intenciones.palabras_de_lugar(apartamento)
        <= intenciones.palabras_de_lugar(cliente.nombre_o_referencia)
    ):
        return ""
    return apartamento


def anotar_billete(borrador: BorradorPedido, texto: str, metodos=None, *, suelto: bool = False) -> bool:
    """Si `texto` dice con qué billete paga («pago con 50 mil»), lo guarda en
    el borrador (sin `save`). Pagar con billete es efectivo: si aún no eligió
    medio de pago, queda en efectivo. True si encontró un billete.
    `suelto`: también vale un monto solo («20 mil»), porque se le acaba de
    preguntar cómo paga."""
    billete = intenciones.detectar_billete(texto)
    if billete is None and suelto:
        billete = intenciones.detectar_monto_suelto(texto)
    if billete is None:
        return False
    # Una línea por dato: no se borra la hora de entrega que ya hubiera.
    otras = [
        linea for linea in (borrador.observaciones or "").splitlines()
        if linea.strip() and not linea.startswith(PREFIJO_BILLETE)
    ]
    borrador.observaciones = "\n".join(otras + [f"{PREFIJO_BILLETE}{billete}"])
    if not borrador.metodo_pago_id:
        borrador.metodo_pago_id = next(
            (i for i, nombre in (metodos or metodos_pago_bot()) if respuestas.es_efectivo(nombre)),
            None,
        )
    return True


# Pago dividido, en `borrador.observaciones` como el billete: «Pago dividido: 2:17000|1»
# es $17.000 por el medio 2 y lo que falte por el 1. Al confirmar pasa a la nota del pedido.
PREFIJO_PAGO_DIVIDIDO = "Pago dividido: "
_PAGO_ANOTADO = "anotado"
_PAGO_SIN_MONTOS = "sin_montos"


def _medio_principal(partes, nombres: dict) -> int:
    """El medio del pedido es el primero que no sea efectivo: a ese se le pide comprobante."""
    return next((m for m, _ in partes if not respuestas.es_efectivo(nombres.get(m, ""))), partes[0][0])


def _intentar_pago_dividido(borrador: BorradorPedido, texto: str) -> str:
    """Lo guarda en el borrador (sin `save`) si `texto` dice un pago dividido. Devuelve
    `_PAGO_ANOTADO`, `_PAGO_SIN_MONTOS` si falta saber cuánto, o "" si no era eso."""
    if not intenciones.podria_ser_pago_dividido(texto):
        return ""
    metodos = metodos_pago_bot()
    partes = intenciones.detectar_pago_dividido(texto, metodos)
    if partes is None:
        return ""
    if all(valor is None for _, valor in partes):
        return _PAGO_SIN_MONTOS
    repartidas = intenciones.repartir_pago(partes, int(borrador.total))
    if repartidas is None:
        return ""
    (medio_fijo, valor), (medio_resto, _) = repartidas
    otras = [
        linea for linea in (borrador.observaciones or "").splitlines()
        if linea.strip() and not linea.startswith((PREFIJO_BILLETE, PREFIJO_PAGO_DIVIDIDO))
    ]
    borrador.observaciones = "\n".join(otras + [f"{PREFIJO_PAGO_DIVIDIDO}{medio_fijo}:{valor}|{medio_resto}"])
    borrador.metodo_pago_id = _medio_principal(repartidas, dict(metodos))
    return _PAGO_ANOTADO


def _seguir_tras_pago_dividido(conversacion: Conversacion, borrador: BorradorPedido, resultado: str) -> str | None:
    """La respuesta al cliente según `_intentar_pago_dividido`; None si no era un pago dividido."""
    if resultado == _PAGO_ANOTADO:
        return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador)
    if resultado == _PAGO_SIN_MONTOS:
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_pedir_montos_pago())
        _resetear_confianza(conversacion)
        return "respuesta"
    return None


def partes_del_borrador(borrador: BorradorPedido, metodos=None) -> list[tuple[str, int]] | None:
    """`[(nombre del medio, valor), ...]`. Se calcula con el total de ahora, porque el
    cliente pudo cambiar el pedido. None si no hay, o si lo fijo ya no deja nada al otro."""
    m = re.search(rf"{PREFIJO_PAGO_DIVIDIDO}(\d+):(\d+)\|(\d+)", borrador.observaciones or "")
    if not m:
        return None
    nombres = dict(metodos if metodos is not None else metodos_pago_bot())
    medio_fijo, valor, medio_resto = int(m[1]), int(m[2]), int(m[3])
    resto = int(borrador.total) - valor
    if resto <= 0 or medio_fijo not in nombres or medio_resto not in nombres:
        return None
    return [(nombres[medio_fijo], valor), (nombres[medio_resto], resto)]


def _vueltas(borrador: BorradorPedido, total) -> int | None:
    """Vueltas que hay que llevarle (para el mensaje de confirmado)."""
    billete = billete_del_borrador(borrador)
    metodo = dict(metodos_pago_bot()).get(borrador.metodo_pago_id, "")
    if billete and respuestas.es_efectivo(metodo) and billete > total:
        return billete - total
    return None


def cancelar_borrador(*, borrador: BorradorPedido) -> BorradorPedido:
    borrador.estado = BorradorPedido.Estado.CANCELADO
    borrador.save(update_fields=["estado", "actualizado_en"])
    return borrador


@transaction.atomic
def identificar_o_crear_cliente(*, numero: str, referencia: str) -> Cliente:
    """Busca un cliente por teléfono; si no existe, por el apartamento tal
    cual ya está registrado; si tampoco, lo crea (decisión bloqueada: "el bot
    crea el Cliente si no existe, preguntando el apartamento")."""
    referencia = (referencia or "").strip()[:150]
    numero_norm = normalizar_numero(numero)
    # Un `@lid` no es un teléfono: no se guarda como tal en el cliente.
    telefono = "" if numero_norm.endswith("@lid") else numero_norm

    cliente = emparejar_cliente(numero=numero_norm)
    if cliente:
        return cliente

    existente = (
        Cliente.objects.filter(estado=Cliente.Estado.ACTIVO)
        .filter(nombre_o_referencia__iexact=referencia)
        .first()
    )
    if existente:
        if telefono and not existente.telefono:
            existente.telefono = telefono
            existente.save(update_fields=["telefono"])
        return existente

    return Cliente.objects.create(
        nombre_o_referencia=referencia or f"WhatsApp {telefono or 'sin número'}",
        telefono=telefono or None,
    )


# --------------------------------------------------------------------------- #
#  Fase 4 — intérprete de IA: orquestación
# --------------------------------------------------------------------------- #
def _registrar_llamada_ia(*, conversacion: Conversacion, texto: str, datos: dict | None = None,
                          exito: bool = True, error: str = "") -> None:
    meta = (datos or {}).get("_meta", {})
    respuesta_cruda = {k: v for k, v in (datos or {}).items() if k != "_meta"}
    LlamadaIA.objects.create(
        conversacion=conversacion,
        numero=conversacion.numero,
        texto_entrada=(texto or "")[:2000],
        modelo=meta.get("modelo", ""),
        intencion=respuesta_cruda.get("intencion", ""),
        respuesta_cruda=respuesta_cruda,
        tokens_entrada=meta.get("tokens_entrada"),
        tokens_salida=meta.get("tokens_salida"),
        duracion_ms=meta.get("duracion_ms"),
        exito=exito,
        error=(error or "")[:2000],
    )


def _responder_con_ia(*, conversacion: Conversacion, texto: str, respaldo: str = "",
                      pedido_claro: bool = False, texto_reintento: str = "",
                      franja_preguntada: Franja | None = None) -> str:
    """Lo que Fase 3 no reconoció, se lo pasamos a la IA: ¿es un pedido, un
    aviso de pago, u otra cosa? Cualquier fallo cae al camino de siempre
    (reintento / traspaso), el bot nunca se cae por esto.

    `respaldo`: intención fija del mensaje (menú, saludo…) que se responde si
    la IA no encontró pedido ni pago. `pedido_claro`: el mensaje tiene toda la
    pinta de un pedido; si la IA no lo logra armar, lo toma una persona (nunca
    se le responde el menú o «gracias» a alguien que acaba de pedir).
    `franja_preguntada`: el mensaje nombra una franja complementaria («¿qué
    helados tienes?»). Se le manda junto con su pedido; si no había pedido, eso es
    lo que se le responde (antes terminaba en «Un momento, por favor»)."""

    def _sin_resultado() -> str:
        if franja_preguntada is not None:
            _responder_franja_complementaria(conversacion=conversacion, franja=franja_preguntada)
            if not pedido_claro:
                _resetear_confianza(conversacion)
                return "respuesta"
        if pedido_claro:
            return _traspasar_pedido_no_entendido(conversacion=conversacion, texto=texto)
        if respaldo == intenciones.MENU and sin_productos is not None:
            return _traspasar_franja_sin_productos(conversacion=conversacion, franja=sin_productos)
        # «¿La bandeja paisa trae sopa?», «¿el menú 1 trae sopa?»: lo que trae ese plato.
        if (borrador is None and intenciones.pregunta_que_trae(texto)
                and (accion := _responder_que_trae(conversacion=conversacion, texto=texto,
                                                   traspasar=not respaldo))):
            return accion
        if respaldo:
            return _responder_intencion_fija(conversacion=conversacion, intencion=respaldo)
        return _confianza_baja(
            conversacion=conversacion,
            texto_reintento=texto_reintento or respuestas.texto_no_entendido(),
        )

    momento = timezone.now()
    candidatos = catalogo_vigente(momento=momento)
    otros = _sin_confundibles(
        opciones_otro_horario(momento=momento, catalogo=candidatos), candidatos, texto
    )
    sin_productos = None if candidatos else franja_abierta_sin_productos(momento=momento)
    borrador = obtener_borrador_abierto(conversacion)

    contexto = _contexto_borrador(borrador) or _contexto_pedido_del_dia(conversacion)
    if franjas_sin_sopa():
        contexto = " ".join(c for c in (
            contexto,
            "Hoy se acabó la sopa: si pide un menú, devuelve el ítem igual; el bot le pregunta "
            "si la cambia por fruta o huevo, o si queda sin sopa.",
        ) if c)
    if intenciones.pide_lo_de_siempre(texto):
        contexto = " ".join(
            c for c in (contexto, _contexto_lo_de_siempre(conversacion, candidatos, otros)) if c
        )

    try:
        datos = ia.interpretar_mensaje(
            texto=texto, candidatos=candidatos,
            contexto=contexto,
            otros_horarios=list(dict.fromkeys(o["nombre"] for o in otros)),
            hora_actual=momento.strftime("%H:%M"),
        )
    except ia.IAError as exc:
        logger.warning("Intérprete de IA falló para %s: %s", conversacion.numero, exc)
        _registrar_llamada_ia(conversacion=conversacion, texto=texto, exito=False, error=str(exc))
        return _sin_resultado()

    _registrar_llamada_ia(conversacion=conversacion, texto=texto, datos=datos)

    # Caso real (19 nov): con «ya te confirmo para llevarlo» la IA devolvió
    # «otro» sin ítems. Se le pregunta otra vez solo por el pedido.
    if (datos.get("intencion") == "otro" and not datos.get("items")
            and intenciones.dice_que_avisa(texto) and intenciones.menciona_cantidad(texto)):
        solo_pedido = intenciones.sin_frase_de_aviso(texto)
        if solo_pedido and intenciones.menciona_cantidad(solo_pedido):
            try:
                segundo = ia.interpretar_mensaje(
                    texto=solo_pedido, candidatos=candidatos, contexto=contexto,
                    otros_horarios=list(dict.fromkeys(o["nombre"] for o in otros)),
                    hora_actual=momento.strftime("%H:%M"),
                )
            except ia.IAError as exc:
                logger.warning("Segundo intento de IA falló para %s: %s", conversacion.numero, exc)
            else:
                _registrar_llamada_ia(conversacion=conversacion, texto=solo_pedido, datos=segundo)
                if segundo.get("items") or segundo.get("dudas"):
                    datos = segundo

    datos = _pregunta_como_pedido(datos, candidatos, texto)
    datos = _entrega_cuando_avise(datos, texto)
    datos = _almuerzo_por_partes(datos, candidatos, texto, (borrador.items if borrador else None) or [])
    datos = _almuerzo_que_es_especial(datos, candidatos, texto)
    datos = _almuerzos_sin_escoger(datos, candidatos, texto)
    datos, aviso_acompanantes = _acompanantes_sin_cambio(datos, candidatos)
    datos = _gaseosa_sin_decir_cual(datos, candidatos, texto)
    datos = _caldo_con_huevo(datos, candidatos, texto)
    datos = _otro_horario_que_si_hay(datos, candidatos, texto)
    datos, aviso_mas_tarde, catalogo_mas_tarde = _pedido_para_mas_tarde(datos, otros, momento, texto)
    datos, aviso_menus = _aplicar_menus_agotados(datos, candidatos, texto)
    aviso_horario = aviso_fuera_de_horario(
        nombres=datos.get("fuera_de_horario"), opciones=otros, momento=momento
    )
    aviso_horario = "\n\n".join(a for a in (aviso_acompanantes, aviso_menus, aviso_mas_tarde, aviso_horario) if a)
    # «¿Me cambia la sopa por papa a la francesa?»: solo fruta o huevo. Se le
    # dice la regla (antes del resto si además pidió) y el cambio no se anota.
    if datos.get("cambios_no_permitidos"):
        aviso_horario = "\n\n".join(
            a for a in (respuestas.texto_cambio_no_permitido(), aviso_horario) if a
        )
    intencion = datos.get("intencion")
    if intencion == "otro" and _corrige_el_borrador(borrador, datos, texto):
        intencion = "pedido"
    if intencion == "pedido" and borrador is None and intenciones.describe_un_pago(texto):
        # Con la foto en el mismo envío, la respuesta va con la imagen (que crea el
        # pago reportado); sin foto, es un pago reportado por texto.
        if _envio_comprobante_desde(conversacion.numero, momento - timedelta(minutes=5)):
            _resetear_confianza(conversacion)
            return "respuesta"
        intencion = "reporte_pago"
    # «Torre 3 apart 1301 / Cuanto es» (30 nov) con el pedido a medias: la IA lo dejó
    # en «otro» y el bot le volvió a pedir el apartamento que ya había dado.
    if intencion == "otro" and borrador is not None and (datos.get("apartamento") or "").strip():
        intencion = "pedido"
    if intencion == "pedido" and _pregunta_para_el_pedido_del_dia(conversacion, borrador, datos, texto):
        intencion = "corregir_pedido"
    # «La lenteja aparte» con el almuerzo ya confirmado: nota para cocina, aunque
    # la IA lo haya tomado como pedido o haya devuelto el mismo menú.
    if (borrador is None and intencion in ("pedido", "corregir_pedido")
            and _es_nota_de_almuerzo_confirmado(conversacion, {**datos, "intencion": intencion}, candidatos, texto)):
        accion = _corregir_pedido_del_dia(conversacion=conversacion, texto=texto)
        if accion:
            return accion
    # Preguntó por los helados en el mismo mensaje del pedido: van primero, y el
    # resumen del pedido (que termina en una pregunta) queda de último.
    if (franja_preguntada is not None and intencion in ("pedido", "corregir_pedido")
            and not _pide_de_la_franja(datos, candidatos, franja_preguntada)):
        _responder_franja_complementaria(conversacion=conversacion, franja=franja_preguntada)
    # Cambia el pedido que ya confirmó hoy. Si agrega, quita o cambia cómo paga y
    # el pedido no ha salido, se le muestra cómo quedaría y se cambia con su «sí».
    # Si solo cambia cómo lo quiere («los menús con huevo ambos»), se anota para
    # cocina. Si no tiene pedido hoy, se trata como pedido normal.
    # (Si solo cambia la hora, eso lo resuelve el camino del pedido.)
    if intencion == "corregir_pedido" and borrador is None and not datos.get("entrega_tipo"):
        accion = _modificar_pedido_del_dia(conversacion=conversacion, datos=datos, texto=texto)
        if accion:
            return accion
        accion = _corregir_pedido_del_dia(conversacion=conversacion, texto=texto)
        if accion:
            # «Con fruta y mándalo al 1502»: se anotan las dos cosas.
            _fijar_destino_pedido_del_dia(conversacion, datos.get("apartamento"))
            return accion
        intencion = "pedido"
    if intencion in ("pedido", "corregir_pedido"):
        return _procesar_intencion_pedido(
            conversacion=conversacion, datos=datos, borrador=borrador,
            aviso_horario=aviso_horario, texto=texto, catalogo_extra=catalogo_mas_tarde,
        )
    if intencion == "consultar_pedido":
        return _responder_estado_pedido(conversacion=conversacion, texto=texto, desde_ia=True)
    if intencion == "reporte_pago":
        return _procesar_intencion_pago(conversacion=conversacion, texto=texto, datos=datos)
    if intencion == "cancelar_pedido" and borrador is None:
        return _iniciar_cancelacion_pedido(conversacion=conversacion)
    if aviso_horario:  # «¿a qué hora venden hamburguesas?»
        encolar_envio(numero=conversacion.numero, texto=aviso_horario)
        _resetear_confianza(conversacion)
        return "respuesta"

    return _sin_resultado()


def _plato_preguntado(texto: str, candidatos: list[dict], textos: dict) -> dict | None:
    """El plato de hoy por el que pregunta: por su nombre («menú 1», «carne a la
    plancha»), por la primera línea de lo que trae («bandeja paisa») o por su
    proteína. None si no se sabe cuál."""
    elegido = _producto_preguntado(texto, candidatos)
    if elegido is not None:
        return elegido
    numeros = intenciones.numeros_de_menu(texto)
    if len(numeros) == 1:
        numero = next(iter(numeros))
        con_numero = [c for c in candidatos if es_menu_numerado(c["nombre"])
                      and re.findall(r"\d+", c["nombre"]) == [numero]]
        if len(con_numero) == 1:
            return con_numero[0]
    dichas = _raices_plato(texto)
    por_id = {c["producto_id"]: c for c in candidatos}
    por_titulo = [
        por_id[pid] for pid, detalle in textos.items()
        if pid in por_id and (titulo := _raices_plato(detalle.splitlines()[0] if detalle else ""))
        and titulo <= dichas
    ]
    if len(por_titulo) == 1:
        return por_titulo[0]
    menus = [c for c in candidatos if es_menu_numerado(c["nombre"])]
    por_contenido = _menu_por_contenido(texto, menus)
    return por_contenido[0] if por_contenido else None


def _responder_que_trae(*, conversacion: Conversacion, texto: str, traspasar: bool = True) -> str:
    """«¿La bandeja paisa trae sopa?»: lo que trae hoy ese plato. Si no se sabe
    cuál es o no hay con qué responder («¿la sopa es con criolla?»), lo responde
    una persona de una vez, sin pasar antes por «no te entendí» (con `traspasar`;
    si no, vacío y sigue el camino de siempre, p. ej. mandar el menú)."""
    candidatos = catalogo_vigente()
    textos = textos_de_menus_de_hoy()
    plato = _plato_preguntado(texto, candidatos, textos)
    detalle = ((textos.get(plato["producto_id"]) or plato.get("descripcion") or "") if plato else "").strip()
    if plato is not None and not detalle and plato.get("especial"):
        # «¿Con qué viene la carne a la plancha?» (30 nov): los especiales no tienen
        # descripción propia; la franja dice con qué vienen todos.
        franja = Franja.objects.filter(pk=plato.get("franja_id")).first()
        detalle = (getattr(franja, "especiales_nota", "") or "").strip()
    if plato is not None and detalle:
        texto_respuesta = respuestas.texto_que_trae(plato["nombre"], detalle)
        if intenciones.pide_arroz_por_ensalada(texto):
            texto_respuesta = respuestas.texto_arroz_por_ensalada() + "\n\n" + texto_respuesta
        encolar_envio(numero=conversacion.numero, texto=texto_respuesta)
        _resetear_confianza(conversacion)
        return "respuesta"
    if not traspasar:
        return ""
    traspasar_a_humano(
        conversacion=conversacion,
        motivo=f"Pregunta por un plato y el bot no tiene la respuesta: «{texto.strip()[:120]}»",
    )
    return "traspaso"


def _productos_con_precio(items: list[dict], preguntados: list[dict]) -> list[tuple]:
    """(nombre, precio unitario) de lo que preguntó, con el precio de su línea."""
    precios = {
        it.get("nombre"): subtotal_item({**it, "cantidad": 1}) if it.get("adicion_id") and not it.get("reparto")
        else it.get("precio_unitario")
        for it in items or []
    }
    return [(it["nombre"], precios.get(it["nombre"]) or it.get("precio_unitario")) for it in preguntados]


def _menciona_producto(texto: str, candidatos: list[dict] | None = None) -> bool:
    """¿El mensaje nombra algo de lo que se vende ahora («y una gaseosa»)? Basta la
    palabra que nombra al producto; un número solo («menú 1» → «1») no cuenta."""
    dichas = _raices_plato(texto)
    if not dichas:
        return False
    for candidato in catalogo_vigente() if candidatos is None else candidatos:
        raiz = _raiz_del_nombre(candidato["nombre"])
        if len(raiz) >= 4 and raiz.isalpha() and raiz in dichas:
            return True
    return False


def _producto_preguntado(texto: str, candidatos: list[dict]) -> dict | None:
    """El producto del catálogo que el mensaje nombra completo, sin depender de la IA.
    Si varios coinciden gana el nombre más largo; si empatan, no se adivina. Un nombre
    sin letras propias («Menú 1» → «1») no cuenta: «tienes 1 mazorcada» no es ese menú."""
    dichas = _raices(texto)
    coinciden = []
    for candidato in candidatos:
        raices = _raices(_clave_nombre(candidato["nombre"]))
        if raices and raices <= dichas and any(r.isalpha() for r in raices):
            coinciden.append((len(raices), candidato))
    if not coinciden:
        return None
    mayor = max(n for n, _ in coinciden)
    mejores = [c for n, c in coinciden if n == mayor]
    return mejores[0] if len(mejores) == 1 else None


def _pregunta_para_el_pedido_del_dia(conversacion: Conversacion, borrador: BorradorPedido | None,
                                     datos: dict, texto: str) -> bool:
    """«¿Tienes gaseosa?» con un pedido confirmado que aún no sale de cocina: es
    para ese pedido (se le muestra cómo quedaría y se cambia con su «sí»). Antes
    abría un pedido nuevo y le volvía a preguntar el apartamento y el pago. Si el
    pedido ya salió, sí es un pedido nuevo."""
    if borrador is not None or datos.get("entrega_tipo") or not intenciones.pregunta_si_hay(texto):
        return False
    if not (datos.get("items") or datos.get("dudas") or datos.get("no_disponibles")):
        return False
    pedido = pedido_del_dia(cliente_id=conversacion.cliente_id)
    return pedido is not None and es_editable(pedido)


def _pregunta_como_pedido(datos: dict, candidatos: list[dict], texto: str) -> dict:
    """«¿Tienes mazorcada?» sigue el camino de un pedido: el cliente recibe el «sí» y
    el siguiente paso, y el resumen le deja decir que no. La IA puede dejarlo como
    «otro», que terminaba en el saludo. Lo que está fuera de horario o agotado sigue
    con su aviso."""
    if not intenciones.pregunta_si_hay(texto) or datos.get("intencion") != "otro":
        return datos
    if datos.get("fuera_de_horario"):
        return datos
    if datos.get("items") or datos.get("dudas") or datos.get("no_disponibles"):
        return {**datos, "intencion": "pedido"}
    candidato = _producto_preguntado(texto, candidatos)
    if candidato is None:
        return datos
    item = {
        "nombre_catalogo": candidato["nombre"],
        "cantidad": _cantidad_dicha(texto, candidato["nombre"]),
        "observaciones": "",
    }
    return {**datos, "intencion": "pedido", "items": [item]}


_CANTIDADES_EN_LETRAS = {"un": 1, "una": 1, "uno": 1, "dos": 2, "tres": 3, "cuatro": 4, "cinco": 5, "seis": 6}


def _cantidad_dicha(texto: str, nombre: str) -> int:
    """«2 huevos tibios» → 2. Sin cantidad cerca del producto, 1."""
    palabras = _normalizar_texto(nombre).split()
    if not palabras:
        return 1
    letras = "|".join(_CANTIDADES_EN_LETRAS)
    m = re.search(rf"\b(\d{{1,2}}|{letras})\s+{re.escape(palabras[0][:5])}", _normalizar_texto(texto))
    if not m:
        return 1
    return _CANTIDADES_EN_LETRAS.get(m[1]) or max(int(m[1]), 1)


def _rescatar_del_catalogo(datos: dict, candidatos: list[dict], texto: str) -> tuple[list[dict], list[str]]:
    """La IA a veces deja en «no_disponibles» algo que SÍ está en el catálogo
    («huevos tibios» frente a «Huevo tibio») y el cliente recibía «no lo hay».
    Pasa a ser un ítem solo si coinciden todas sus palabras. Devuelve (ítems,
    lo que de verdad no está)."""
    items = list(datos.get("items") or [])
    faltantes = []
    for nombre in datos.get("no_disponibles") or []:
        # «Menú mixto» no es un producto que falte: es un menú con esa nota.
        primer_menu = _primer_menu(candidatos) if intenciones.pide_mixto(nombre) else None
        if primer_menu is not None:
            items.append({
                "nombre_catalogo": primer_menu["nombre"],
                "cantidad": _cantidad_dicha(texto, nombre),
                "observaciones": "mixto",
            })
            continue
        dichas = _raices(_clave_nombre(nombre))
        candidato = next(
            (c for c in candidatos if dichas and any(
                _raices(_clave_nombre(n)) == dichas for n in _nombres_del_producto(c)
            )),
            None,
        ) or _menu_con_ese_plato(nombre, candidatos, texto)
        if candidato is None:
            faltantes.append(nombre)
        elif not any(it.get("nombre_catalogo") == candidato["nombre"] for it in items):
            items.append({
                "nombre_catalogo": candidato["nombre"],
                "cantidad": _cantidad_dicha(texto, nombre),
                "observaciones": "",
            })
    return items, faltantes


@transaction.atomic
def _procesar_intencion_pedido(*, conversacion: Conversacion, datos: dict,
                               borrador: BorradorPedido | None, aviso_horario: str = "",
                               texto: str = "", catalogo_extra: list[dict] | None = None) -> str:
    """`aviso_horario`: texto con el horario de lo que pidió y no se vende ahora
    (ver `aviso_fuera_de_horario`); se antepone al siguiente paso del pedido.
    `texto`: el mensaje del cliente, por si trae con qué billete paga.
    `catalogo_extra`: lo de una franja que abre más tarde hoy y pidió para esa hora."""
    candidatos = catalogo_vigente()
    if catalogo_extra:
        ya = {c["producto_id"] for c in candidatos}
        candidatos = candidatos + [c for c in catalogo_extra if c["producto_id"] not in ya]
    if not candidatos:
        sin_productos = franja_abierta_sin_productos()
        if sin_productos is not None and not aviso_horario:
            return _traspasar_franja_sin_productos(conversacion=conversacion, franja=sin_productos)
        encolar_envio(
            numero=conversacion.numero,
            texto=aviso_horario or respuestas.texto_sin_servicio(franjas_activas()),
        )
        _resetear_confianza(conversacion)
        return "respuesta"

    datos, en_duda = _separar_dudas(
        datos, candidatos, texto, en_pedido=[it.get("nombre") for it in (borrador.items if borrador else None) or []],
    )
    datos = _componentes_como_nota(datos, candidatos, texto, lineas_pedido=(borrador.items if borrador else None) or [])
    datos = _aji_es_nota(datos)
    items_ia, no_disponibles = _rescatar_del_catalogo(datos, candidatos, texto)
    items_nuevos, no_reconocidos = _resolver_items(
        items_ia, candidatos, texto=texto, lineas=(borrador.items if borrador else None) or [],
    )
    # Lo que la IA no encontró en el catálogo también se le dice al cliente:
    # antes se omitía en silencio y el pedido llegaba incompleto (caso 1424).
    ya_dichos = {_clave_nombre(n) for n in no_reconocidos} | {
        _clave_nombre(it["nombre"]) for it in items_nuevos
    }
    for nombre in no_disponibles:
        clave = _clave_nombre(nombre)
        if clave and clave not in ya_dichos:
            ya_dichos.add(clave)
            no_reconocidos.append(nombre.strip())

    # «…que llegue antes de las 12», «lo más rápido posible».
    entrega = texto_entrega(datos.get("entrega_tipo") or "", datos.get("entrega_hora") or "")

    # Solo dice la hora y ya tiene un pedido confirmado hoy: se le cambia a
    # ese pedido (antes se quedaba en «no te entendí»).
    if borrador is None and not items_nuevos and not en_duda and entrega:
        accion = _cambiar_entrega_pedido_del_dia(conversacion=conversacion, entrega=entrega)
        if accion:
            return accion

    apartamento = (datos.get("apartamento") or "").strip()

    # Solo dice a dónde llevarlo y ya tiene un pedido hoy: se le cambia a ese.
    if borrador is None and not items_nuevos and not en_duda and apartamento:
        accion = _cambiar_destino_pedido_del_dia(conversacion=conversacion, apartamento=apartamento)
        if accion:
            return accion

    if borrador is None:
        borrador = BorradorPedido.objects.create(
            conversacion=conversacion, cliente_id=conversacion.cliente_id
        )
    elif (not items_nuevos and not en_duda and len(borrador.items or []) == 1
          and not pedido_que_modifica(borrador)):
        # «¿Tienen arepitas con queso?» → «Me regalas 3» (30 nov): la cantidad es
        # de lo único que lleva. Antes el resumen salía con 1.
        cantidad = intenciones.cantidad_sin_producto(texto)
        if cantidad:
            borrador.items = [{**borrador.items[0], "cantidad": cantidad}]

    # El mensaje nuevo actualiza/agrega ítems por nombre (permite corregir
    # cantidades sin duplicar líneas si el cliente escribe en varios mensajes).
    items_actuales = {it["nombre"]: it for it in (borrador.items or [])}
    items_nuevos = _plegar_opcion_escogida(items_actuales, items_nuevos, texto, candidatos)
    _quitar_lo_reemplazado(items_actuales, items_nuevos)
    _quitar_dudas_resueltas(items_actuales, items_nuevos)
    for it in en_duda:
        items_actuales[it["nombre"]] = it
    for it in items_nuevos:
        anterior = items_actuales.get(it["nombre"])
        # Cambio a un pedido ya hecho: la línea que ya estaba sigue siendo esa.
        if anterior and anterior.get("detalle_id") and anterior.get("producto_id") == it.get("producto_id"):
            it["detalle_id"] = anterior["detalle_id"]
            it["precio_vendido"] = anterior.get("precio_vendido") or anterior.get("precio_unitario")
        # Corregir la cantidad no debe volver a preguntar las salsas ya dichas.
        if anterior and anterior.get("salsas_ok") and not it["salsas_ok"]:
            it["salsas_ok"] = True
            it["observaciones"] = it["observaciones"] or anterior.get("observaciones", "")
        # Lo mismo con los sabores, salvo que cambie la cantidad (uno por unidad).
        if (anterior and anterior.get("sabores_ok") and not it.get("sabores_ok")
                and anterior.get("cantidad") == it["cantidad"]):
            it["sabores_ok"] = True
            it["observaciones"] = it["observaciones"] or anterior.get("observaciones", "")
        # Respondió las opciones («con arepa»): se suma a lo que ya había dicho
        # («chocolate»), por si la IA no repitió la nota completa.
        if anterior and anterior.get("observaciones") and not anterior.get("opciones_ok", True):
            previa, nueva = anterior["observaciones"], it["observaciones"]
            if _normalizar_texto(previa) not in _normalizar_texto(nueva):
                it["observaciones"] = f"{previa}, {nueva}" if nueva else previa
        # «Solo el desayuno completo» nombra el plato sin repetir con qué lo quería.
        if anterior and not it["observaciones"] and not it.get("lleva_sabores"):
            it["observaciones"] = anterior.get("observaciones", "")
        items_actuales[it["nombre"]] = _marcar_opciones(it)
    _anotar_opciones_dichas(items_actuales, items_nuevos, texto, datos)
    _quitar_lo_que_sobra(
        items_actuales, datos=datos, texto=texto, candidatos=candidatos,
        pedidos={it["nombre"] for it in items_nuevos},
    )
    if not datos.get("quitar_items"):
        _anotar_caldo_del_desayuno(list(items_actuales.values()), candidatos, texto)
    borrador.items = _cuadrar_huevo_del_caldo(
        list(items_actuales.values()), candidatos, quitar=datos.get("quitar_items") or (),
    )

    if not borrador.items:
        modifica = pedido_que_modifica(borrador)
        borrador.delete()
        if modifica and datos.get("quitar_items"):  # le quitó todo al pedido: es cancelarlo
            _cambiar_estado_conversacion(conversacion, Conversacion.Estado.BOT_ACTIVO)
            return _iniciar_cancelacion_pedido(conversacion=conversacion)
        if datos.get("quitar_items"):  # quitó lo único que tenía
            _cambiar_estado_conversacion(conversacion, Conversacion.Estado.BOT_ACTIVO)
            encolar_envio(numero=conversacion.numero, texto=respuestas.texto_pedido_cancelado())
            _resetear_confianza(conversacion)
            return "respuesta"
        if aviso_horario:  # solo pidió cosas de otro horario
            encolar_envio(numero=conversacion.numero, texto=aviso_horario)
            _resetear_confianza(conversacion)
            return "respuesta"
        texto_no = (
            respuestas.texto_items_no_encontrados(no_reconocidos)
            if no_reconocidos
            else respuestas.texto_no_entendido()
        )
        return _confianza_baja(conversacion=conversacion, texto_reintento=texto_no)

    if apartamento and not (conversacion.cliente_id or borrador.cliente_id):
        # Si hay que aclarar el conjunto, `_siguiente_paso_pedido` lo pregunta.
        if not _debe_aclarar_conjunto(conversacion, borrador, apartamento):
            _anotar_apto_por_aclarar(borrador, "")
            cliente = identificar_o_crear_cliente(numero=conversacion.numero, referencia=apartamento)
            borrador.cliente_id = cliente.pk
            conversacion.cliente_id = cliente.pk
            conversacion.save(update_fields=["cliente_id", "actualizada_en"])
    elif apartamento:
        # Ya se sabe quién es: otro apartamento es el destino de ESTE pedido.
        destino = _destino_para(borrador.cliente_id or conversacion.cliente_id, apartamento)
        if destino is not None:
            borrador.observaciones = con_destino(borrador.observaciones, destino)

    # «Te pido 2 perros, pago por nequi»: si ya dijo el medio de pago, no se pregunta.
    if not borrador.metodo_pago_id and datos.get("pago_metodo"):
        borrador.metodo_pago_id = intenciones.detectar_metodo_pago(
            datos["pago_metodo"], metodos_pago_bot()
        )
    # «…pago en efectivo con 50 mil»: se le llevan las vueltas.
    if texto and not _intentar_pago_dividido(borrador, texto):
        anotar_billete(borrador, texto)
    if entrega:
        borrador.observaciones = con_entrega(borrador.observaciones, entrega)

    si_hay = ""
    if intenciones.pregunta_si_hay(texto) and (items_nuevos or en_duda):
        # Con el precio que de verdad se le cobra (acuerdo del cliente incluido).
        _aplicar_precio_acordado(borrador, borrador.cliente_id or conversacion.cliente_id)
        si_hay = respuestas.texto_si_hay(_productos_con_precio(borrador.items, items_nuevos))

    # Se acabó la carne: «solo me queda de pollo» o «te la dejé de pollo».
    solo_queda = "\n".join(
        respuestas.texto_ingrediente_agotado(it["nombre"], *aviso)
        for it in items_nuevos for aviso in it.pop("avisos_ingrediente", None) or []
    )

    # «El menú 1 por favor / Te cancelo de una vez?» (30 nov): quiere pagar ya.
    datos_pago = respuestas.texto_datos_pago() if texto and intenciones.quiere_pagar_ya(texto) else ""

    prefijo = "".join(
        texto + "\n\n"
        for texto in (
            solo_queda,
            si_hay,
            datos_pago,
            respuestas.texto_items_no_encontrados(no_reconocidos) if no_reconocidos else "",
            aviso_horario,
        )
        if texto
    )
    return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador, prefijo=prefijo)


# --------------------------------------------------------------------------- #
#  «Lo de siempre»
# --------------------------------------------------------------------------- #
PEDIDOS_PARA_LO_DE_SIEMPRE = 10


def _ultimos_pedidos_cliente(cliente_id: int) -> list[Pedido]:
    """Del más nuevo al más viejo."""
    return list(
        Pedido.objects.filter(cliente_id=cliente_id)
        .exclude(estado=Pedido.Estado.CANCELADO)
        .prefetch_related("detalles__producto")
        .order_by("-fecha", "-pk")[:PEDIDOS_PARA_LO_DE_SIEMPRE]
    )


def pedido_de_siempre(*, cliente_id: int | None, vendibles=frozenset()) -> Pedido | None:
    """El pedido con la combinación de productos más repetida de sus últimos
    pedidos (sin contar cantidades ni notas); si ninguna se repite, el último.

    `vendibles`: ids que se venden ahora. Gana lo que tenga algo de eso: quien
    desayuna y almuerza quiere su almuerzo si escribe al mediodía."""
    if not cliente_id:
        return None
    pedidos = [
        (pedido, frozenset(d.producto_id for d in pedido.detalles.all()))
        for pedido in _ultimos_pedidos_cliente(cliente_id)
    ]
    pedidos = [par for par in pedidos if par[1]]
    if not pedidos:
        return None
    veces = Counter(productos for _, productos in pedidos)
    # En un empate `max` se queda con el primero, que es el más reciente.
    return max(pedidos, key=lambda par: (bool(par[1] & set(vendibles)), veces[par[1]]))[0]


def _repartir_lo_de_siempre(pedido: Pedido, candidatos: list[dict], otros: list[dict]):
    """Separa las líneas del pedido en lo que se vende ahora (con el nombre del
    catálogo de hoy), lo de otro horario y lo que ya no hay."""
    por_producto = {}
    for candidato in candidatos:
        por_producto.setdefault(candidato["producto_id"], candidato)
    otro_horario = {o["producto_id"]: o["nombre"] for o in otros if o.get("producto_id")}
    items, fuera_de_horario, no_disponibles = [], [], []
    for detalle in pedido.detalles.all():
        candidato = por_producto.get(detalle.producto_id)
        if candidato is not None:
            items.append({
                "nombre_catalogo": candidato["nombre"],
                "cantidad": detalle.cantidad,
                "observaciones": detalle.observaciones or "",
            })
        elif detalle.producto_id in otro_horario:
            fuera_de_horario.append(otro_horario[detalle.producto_id])
        else:
            no_disponibles.append(detalle.producto.nombre)
    return items, fuera_de_horario, no_disponibles


def _contexto_lo_de_siempre(conversacion: Conversacion, candidatos: list[dict],
                            otros: list[dict]) -> str:
    """Para la IA: qué es «lo de siempre» en un mensaje que además pide cambios."""
    pedido = pedido_de_siempre(
        cliente_id=conversacion.cliente_id, vendibles={c["producto_id"] for c in candidatos}
    )
    if pedido is None:
        return ""
    items, fuera_de_horario, no_disponibles = _repartir_lo_de_siempre(pedido, candidatos, otros)
    lineas = ", ".join(
        f"{it['cantidad']}x {it['nombre_catalogo']}"
        + (f" ({it['observaciones']})" if it["observaciones"] else "")
        for it in items
    )
    faltan = ", ".join(fuera_de_horario + no_disponibles)
    return (
        f"Cuando el cliente dice «lo de siempre» se refiere a: {lineas or 'nada disponible ahora'}. "
        "Si es un pedido, devuelve esos ítems en «items» con los cambios que pida."
        + (f" Hoy no se pueden pedir: {faltan}." if faltan else "")
    )


def _responder_lo_de_siempre(*, conversacion: Conversacion, texto: str) -> str:
    """Solo «lo de siempre» se arma sin IA, por el mismo camino de cualquier
    pedido: precios de hoy, preguntas pendientes y confirmación del cliente."""
    momento = timezone.now()
    candidatos = catalogo_vigente(momento=momento)
    pedido = pedido_de_siempre(
        cliente_id=conversacion.cliente_id, vendibles={c["producto_id"] for c in candidatos}
    )
    if pedido is None:
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_sin_pedido_de_siempre())
        _responder_menu(conversacion=conversacion)
        _resetear_confianza(conversacion)
        return "respuesta"
    if not intenciones.es_solo_lo_de_siempre(texto):
        return _responder_con_ia(conversacion=conversacion, texto=texto)

    otros = opciones_otro_horario(momento=momento, catalogo=candidatos)
    items, fuera_de_horario, no_disponibles = _repartir_lo_de_siempre(pedido, candidatos, otros)
    aviso = "\n\n".join(a for a in (
        respuestas.texto_intro_lo_de_siempre() if items else "",
        aviso_fuera_de_horario(nombres=fuera_de_horario, opciones=otros, momento=momento),
    ) if a)
    return _procesar_intencion_pedido(
        conversacion=conversacion,
        datos={"items": items, "no_disponibles": no_disponibles},
        borrador=None, aviso_horario=aviso,
    )


def _entrega_cuando_avise(datos: dict, texto: str) -> dict:
    """«Me guardas un menú 1 / Ya te confirmo para llevarlo» (caso real, 19 nov):
    pide y avisa después cuándo mandarlo. Si la IA no marcó la entrega, la marca
    el código; y si lo tomó como «otro» aunque trae ítems, es un pedido (antes
    terminaba en «En seguida te atiende una persona»)."""
    # «Me avisas cuando salga» (caso real, 23 nov): avisa el restaurante, no el
    # cliente. La IA lo marcó como «yo aviso» y el pedido quedaba esperando.
    if (datos.get("entrega_tipo") == AVISA and intenciones.menciona_aviso_de_salida(texto)
            and not intenciones.dice_que_avisa(texto)):
        datos = {**datos, "entrega_tipo": "", "entrega_hora": ""}
    if datos.get("entrega_tipo") or not intenciones.dice_que_avisa(texto):
        return datos
    datos = {**datos, "entrega_tipo": AVISA, "entrega_hora": ""}
    if datos.get("intencion") == "otro" and datos.get("items"):
        datos["intencion"] = "pedido"
    return datos


def _traspasar_pedido_no_entendido(*, conversacion: Conversacion, texto: str) -> str:
    """El cliente pidió (mensaje largo, con cantidades) y la IA no lo armó:
    una persona lo toma, con el texto en el aviso para no tener que buscarlo."""
    traspasar_a_humano(
        conversacion=conversacion,
        motivo=f"El bot no pudo armar este pedido: «{texto.strip()[:200]}»",
    )
    return "traspaso"


def _cambiar_entrega_pedido_del_dia(*, conversacion: Conversacion, entrega: str) -> str | None:
    """Le cambia la hora de entrega al pedido de hoy. None si no tiene pedido
    hoy (sigue el camino normal); si ya salió de cocina, le dice cómo va."""
    pedido = pedido_del_dia(cliente_id=conversacion.cliente_id)
    if pedido is None:
        return None
    try:
        cambiar_entrega(pedido, entrega)
        texto = respuestas.texto_entrega_actualizada(pedido, entrega)
    except ValidationError:
        texto = respuestas.texto_estado_pedido(pedido, ahora=timezone.now())
    encolar_envio(numero=conversacion.numero, texto=texto)
    _resetear_confianza(conversacion)
    return "respuesta"


def _cambiar_destino_pedido_del_dia(*, conversacion: Conversacion, apartamento: str) -> str | None:
    """Le cambia el destino al pedido de hoy y avisa a cocina. None si no tiene
    pedido hoy. Si ya salió, le dice cómo va y lo toma una persona: alguien
    debe alcanzar a avisarle a quien lo lleva."""
    pedido = pedido_del_dia(cliente_id=conversacion.cliente_id)
    destino = _destino_para(conversacion.cliente_id, apartamento)
    if pedido is None or destino is None:
        return None
    try:
        cambiar_destino(pedido, destino)
    except ValidationError:
        encolar_envio(
            numero=conversacion.numero,
            texto=respuestas.texto_estado_pedido(pedido, ahora=timezone.now()),
        )
        traspasar_a_humano(
            conversacion=conversacion,
            motivo=f"Pidió llevar el pedido #{pedido.pk}, que ya salió, a: {destino or 'su apartamento'}",
            avisar_cliente=False,
        )
        return "traspaso"
    transaction.on_commit(
        lambda: notificar_correccion_pedido(pedido, f"Entregar en: {destino or 'su apartamento'}")
    )
    encolar_envio(numero=conversacion.numero, texto=respuestas.texto_destino_actualizado(pedido, destino))
    _resetear_confianza(conversacion)
    return "respuesta"


def _fijar_destino_pedido_del_dia(conversacion: Conversacion, apartamento: str | None) -> None:
    """Como `_cambiar_destino_pedido_del_dia`, sin escribirle: ya se le respondió
    por lo demás que pidió. El texto completo quedó en la nota para cocina."""
    destino = _destino_para(conversacion.cliente_id, apartamento)
    pedido = pedido_del_dia(cliente_id=conversacion.cliente_id)
    if destino is None or pedido is None:
        return
    try:
        cambiar_destino(pedido, destino)
    except ValidationError:
        pass  # ya salió: `_corregir_pedido_del_dia` se lo pasó a una persona.


def _corregir_pedido_del_dia(*, conversacion: Conversacion, texto: str) -> str | None:
    """Anota la corrección en el pedido de hoy y avisa a cocina. None si no
    tiene pedido hoy. Si ya salió de cocina, le dice cómo va y lo toma una
    persona (el cambio puede necesitar una llamada o un ajuste de cobro)."""
    pedido = pedido_del_dia(cliente_id=conversacion.cliente_id)
    if pedido is None:
        return None
    try:
        anotar_correccion(pedido, texto)
    except ValidationError:
        encolar_envio(
            numero=conversacion.numero,
            texto=respuestas.texto_estado_pedido(pedido, ahora=timezone.now()),
        )
        traspasar_a_humano(
            conversacion=conversacion,
            motivo=f"Pidió un cambio al pedido #{pedido.pk}, que ya salió: «{texto.strip()[:150]}»",
            avisar_cliente=False,
        )
        return "traspaso"
    transaction.on_commit(lambda: notificar_correccion_pedido(pedido, texto))
    encolar_envio(numero=conversacion.numero, texto=respuestas.texto_correccion_anotada(pedido))
    _resetear_confianza(conversacion)
    return "respuesta"


# --------------------------------------------------------------------------- #
#  Modificar el pedido ya confirmado («agrégale un jugo», «mejor en efectivo»)
# --------------------------------------------------------------------------- #
# El borrador de un cambio lleva en su nota a qué pedido va (como el billete):
# no hace falta otra columna. Sus líneas que ya estaban llevan `detalle_id`.
PREFIJO_MODIFICA = "Modifica pedido: "


def pedido_que_modifica(borrador: BorradorPedido | None) -> int | None:
    """Id del pedido que este borrador cambia; None si es un pedido nuevo."""
    m = re.search(rf"{PREFIJO_MODIFICA}(\d+)", (borrador.observaciones if borrador else "") or "")
    return int(m.group(1)) if m else None


def _pide_de_la_franja(datos: dict, candidatos: list[dict], franja: Franja) -> bool:
    """¿El pedido ya trae algo de esa franja («y 2 helados de fresa»)? Entonces no
    se le manda el menú de la franja: ya sabe qué quiere."""
    nombres = {_clave_nombre(c["nombre"]) for c in candidatos if c.get("franja_id") == franja.pk}
    # «Una bandeja paisa y un helado» (28 nov): el helado vino del almuerzo («Helado de
    # coco»), no de la franja de helados, y se le mandó la lista igual. Cuenta también
    # lo que lleva el nombre de la franja.
    raices = {p[:5] for p in palabras_texto(franja.nombre) if len(p) >= 4}
    return any(
        _clave_nombre(it.get("nombre_catalogo") or "") in nombres
        or (raices and raices <= {p[:5] for p in palabras_texto(it.get("nombre_catalogo") or "")})
        for it in datos.get("items") or []
    )


def _lineas_del_pedido(pedido: Pedido) -> list[dict]:
    """Las líneas del pedido como ítems de borrador. Ya se vendieron: no se vuelven a
    preguntar salsas, sabores ni opciones, y conservan su precio."""
    return [
        {
            "detalle_id": d.pk,
            "producto_id": d.producto_id,
            "nombre": d.producto.nombre,
            "cantidad": d.cantidad,
            "precio_unitario": str(d.precio_unitario),
            "observaciones": d.observaciones or "",
            "opciones": [], "opciones_ok": True, "falta_elegir": "",
            "lleva_salsas": False, "salsas_ok": True,
            "lleva_sabores": False, "sabores_ok": True,
            "ya_vendido": True,
        }
        for d in pedido.detalles.select_related("producto").order_by("pk")
    ]


def _texto_borrador_descartado(borrador: BorradorPedido) -> str:
    """Al cancelar un cambio, el pedido que ya tenía sigue en pie: no se le dice
    «pedido cancelado»."""
    if pedido_que_modifica(borrador):
        return respuestas.texto_modificacion_descartada()
    return respuestas.texto_pedido_cancelado()


def _pedido_ya_salio(*, conversacion: Conversacion, pedido: Pedido, texto: str) -> str:
    """Pidió un cambio a un pedido que ya salió de cocina: se le dice cómo va y lo
    toma una persona (puede necesitar una llamada o un ajuste de cobro)."""
    encolar_envio(numero=conversacion.numero, texto=respuestas.texto_estado_pedido(pedido, ahora=timezone.now()))
    traspasar_a_humano(
        conversacion=conversacion,
        motivo=f"Pidió un cambio al pedido #{pedido.pk}, que ya salió: «{texto.strip()[:150]}»",
        avisar_cliente=False,
    )
    return "traspaso"


def _iniciar_modificacion(*, conversacion: Conversacion, pedido: Pedido, items: list[dict],
                          metodo_pago_id: int | None, texto: str, prefijo: str = "") -> str:
    """Abre el borrador del cambio y le muestra al cliente cómo quedaría su pedido.
    Con su «sí» se aplica (`_aplicar_modificacion`)."""
    borrador = BorradorPedido.objects.create(
        conversacion=conversacion,
        cliente_id=pedido.cliente_id,
        items=items,
        metodo_pago_id=metodo_pago_id,
        observaciones=f"{PREFIJO_MODIFICA}{pedido.pk}",
    )
    anotar_billete(borrador, texto)
    return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador, prefijo=prefijo)


def _modificar_pedido_del_dia(*, conversacion: Conversacion, datos: dict, texto: str) -> str | None:
    """«Agrégale un jugo», «quítale la gaseosa», «mejor pago en efectivo» sobre el
    pedido de hoy. None si no tiene pedido hoy o si el mensaje no agrega, quita ni
    cambia el medio (entonces es una nota para cocina, ver `_corregir_pedido_del_dia`)."""
    pedido = pedido_del_dia(cliente_id=conversacion.cliente_id)
    if pedido is None:
        return None
    metodo_id = (
        intenciones.detectar_metodo_pago(datos["pago_metodo"], metodos_pago_bot())
        if datos.get("pago_metodo") else None
    )
    cambia_metodo = bool(metodo_id) and metodo_id != pedido.metodo_pago_id
    pide_algo = datos.get("items") or datos.get("dudas") or (
        # «¿Tienes gaseosa?» con varias gaseosas: la IA la deja como «no disponible».
        datos.get("no_disponibles") and intenciones.pregunta_si_hay(texto)
    )
    if not (pide_algo or datos.get("quitar_items") or cambia_metodo):
        return None
    if not es_editable(pedido):
        return _pedido_ya_salio(conversacion=conversacion, pedido=pedido, texto=texto)
    if cambia_metodo and not (pide_algo or datos.get("quitar_items")):
        accion = _cambiar_medio_pago_directo(
            conversacion=conversacion, pedido=pedido, metodo_id=metodo_id, texto=texto,
        )
        if accion:
            return accion

    candidatos = catalogo_vigente()
    lineas = _lineas_del_pedido(pedido)
    # «Agrégale una gaseosa» habiendo varias: se le pregunta cuál, como en un pedido.
    datos, en_duda = _separar_dudas(datos, candidatos, texto, en_pedido=[l["nombre"] for l in lineas])
    datos = _componentes_como_nota(datos, candidatos, texto)
    datos = _aji_es_nota(datos)
    items_ia, no_disponibles = _rescatar_del_catalogo(datos, candidatos, texto)
    nuevos, no_reconocidos = _resolver_items(items_ia, candidatos, texto=texto, lineas=lineas)
    ya_dichos = {_clave_nombre(n) for n in no_reconocidos}
    no_reconocidos += [n.strip() for n in no_disponibles if _clave_nombre(n) not in ya_dichos]

    quitar = {_clave_nombre(n) for n in datos.get("quitar_items") or []}
    quedan = [it for it in lineas if _clave_nombre(it["nombre"]) not in quitar]
    quito = len(quedan) < len(lineas)
    for it in nuevos:
        igual = next(
            (l for l in quedan
             if l["producto_id"] == it["producto_id"] and not it.get("aclarar_menu")
             and not it.get("aclarar_opciones")
             and _normalizar_texto(l["observaciones"]) == _normalizar_texto(it.get("observaciones", ""))),
            None,
        )
        if igual is not None:
            igual["cantidad"] += it["cantidad"]
        else:
            quedan.append(_marcar_opciones(it))
    # Solo si el cambio toca el caldo o su huevo: agregar una gaseosa no le sube el
    # precio a un caldo que ya estaba confirmado.
    tocados = [it["nombre"] for it in nuevos] + list(datos.get("quitar_items") or [])
    if any(_es_caldo(n) or _incluye_caldo(n, candidatos) or {"adici", "huevo"} <= _raices_plato(n) for n in tocados):
        quedan = _cuadrar_huevo_del_caldo(quedan, candidatos, quitar=datos.get("quitar_items") or ())
    quedan += en_duda

    no_hay = respuestas.texto_items_no_encontrados(no_reconocidos) if no_reconocidos else ""
    if intenciones.pregunta_si_hay(texto) and (nuevos or en_duda):
        si_hay = respuestas.texto_si_hay(_productos_con_precio(quedan, nuevos))
        no_hay = "\n\n".join(x for x in (si_hay, no_hay) if x)
    if not (nuevos or en_duda or quito or cambia_metodo):
        if not no_hay:
            return None
        encolar_envio(numero=conversacion.numero, texto=no_hay)
        _resetear_confianza(conversacion)
        return "respuesta"
    if not quedan:  # quitó todo: eso es cancelar, con su propia confirmación
        return _iniciar_cancelacion_pedido(conversacion=conversacion)
    return _iniciar_modificacion(
        conversacion=conversacion, pedido=pedido, items=quedan,
        metodo_pago_id=metodo_id if cambia_metodo else pedido.metodo_pago_id,
        texto=texto, prefijo=no_hay + "\n\n" if no_hay else "",
    )


def _cambiar_medio_pago_directo(*, conversacion: Conversacion, pedido: Pedido, metodo_id: int,
                                texto: str) -> str | None:
    """«Pago en efectivo sencillo» con el pedido ya confirmado (caso real, 27 nov):
    antes se armaba un cambio y se esperaba su «sí»; el cliente contestó «Sencillo»,
    el bot lo tomó como un producto y el pedido siguió en Transferencia. Si SOLO
    cambia cómo paga, se cambia de una vez con `editar_pedido` (mismas reglas que la
    pantalla; las líneas conservan su precio). None si ya hay pagos registrados o el
    medio no está activo: entonces sigue el cambio con confirmación."""
    metodo = MetodoPago.objects.filter(pk=metodo_id, estado=MetodoPago.Estado.ACTIVO).first()
    if metodo is None or saldo_pedido(pedido) < pedido.total:
        return None
    billete = intenciones.detectar_billete(texto) if respuestas.es_efectivo(metodo.nombre) else None
    sin_vueltas = respuestas.es_efectivo(metodo.nombre) and intenciones.no_necesita_vueltas(texto)
    if billete is None and sin_vueltas:
        billete = int(pedido.total)  # paga justo: así lo ve el repartidor, como al pedir
    try:
        pedido = editar_pedido(
            pedido, items=_items_de_pedido(_lineas_del_pedido(pedido), con_detalle=True),
            metodo_pago=metodo, billete=billete,
        )
    except ValidationError as exc:
        motivo = "; ".join(exc.messages)
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_modificacion_no_posible(motivo))
        traspasar_a_humano(
            conversacion=conversacion, avisar_cliente=False,
            motivo=f"Quiso pagar el pedido #{pedido.pk} con {metodo.nombre} y no se pudo: {motivo}",
        )
        return "traspaso"
    encolar_envio(
        numero=conversacion.numero,
        texto=respuestas.texto_medio_pago_cambiado(
            pedido, metodo.nombre, billete=billete, sin_vueltas=sin_vueltas,
            datos_pago=any(m in _normalizar_texto(metodo.nombre) for m in METODOS_CON_COMPROBANTE),
        ),
    )
    _resetear_confianza(conversacion)
    return "respuesta"


def _responder_cambio_medio_pago(*, conversacion: Conversacion, texto: str) -> str:
    """«Mejor pago en efectivo» sin pedido a medias y con un pedido hoy: se arma el
    cambio sin IA. Vacío si no aplica (sigue el camino normal)."""
    if not intenciones.cambia_medio_pago(texto) or intenciones.menciona_cantidad(texto):
        return ""
    if obtener_borrador_abierto(conversacion) is not None:
        return ""
    metodo_id = intenciones.detectar_metodo_pago(texto, metodos_pago_bot())
    pedido = pedido_del_dia(cliente_id=conversacion.cliente_id) if metodo_id else None
    if pedido is None or metodo_id == pedido.metodo_pago_id:
        return ""
    if not es_editable(pedido):
        return _pedido_ya_salio(conversacion=conversacion, pedido=pedido, texto=texto)
    return _cambiar_medio_pago_directo(
        conversacion=conversacion, pedido=pedido, metodo_id=metodo_id, texto=texto,
    ) or _iniciar_modificacion(
        conversacion=conversacion, pedido=pedido, items=_lineas_del_pedido(pedido),
        metodo_pago_id=metodo_id, texto=texto,
    )


def _aplicar_modificacion(*, conversacion: Conversacion, borrador: BorradorPedido) -> str:
    """El cliente dijo «sí» al cambio: se aplica con `editar_pedido` (mismas reglas
    de la pantalla: estado, pagos y cuenta del cliente)."""
    pedido = Pedido.objects.filter(pk=pedido_que_modifica(borrador)).first()
    _cambiar_estado_conversacion(conversacion, Conversacion.Estado.BOT_ACTIVO)
    if pedido is None or pedido.estado == Pedido.Estado.CANCELADO:
        cancelar_borrador(borrador=borrador)
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_sin_pedido_activo())
        _resetear_confianza(conversacion)
        return "respuesta"
    if not es_editable(pedido):
        cancelar_borrador(borrador=borrador)
        return _pedido_ya_salio(conversacion=conversacion, pedido=pedido, texto="(cambio confirmado por chat)")

    metodo = SIN_CAMBIO
    if borrador.metodo_pago_id != pedido.metodo_pago_id:
        metodo = (
            MetodoPago.objects.filter(pk=borrador.metodo_pago_id, estado=MetodoPago.Estado.ACTIVO).first()
            if borrador.metodo_pago_id else None
        )
    total_antes = pedido.total
    items = _items_de_pedido(borrador.items, con_detalle=True)
    try:
        pedido = editar_pedido(
            pedido, items=items,
            metodo_pago=metodo,
            billete=billete_del_borrador(borrador),
            partes_pago=partes_del_borrador(borrador),
        )
    except ValidationError as exc:
        cancelar_borrador(borrador=borrador)
        motivo = "; ".join(exc.messages)
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_modificacion_no_posible(motivo))
        traspasar_a_humano(
            conversacion=conversacion, avisar_cliente=False,
            motivo=f"Quiso cambiar el pedido #{pedido.pk} y no se pudo: {motivo}",
        )
        return "traspaso"

    borrador.estado = BorradorPedido.Estado.CONFIRMADO
    borrador.pedido_id = pedido.pk
    borrador.save(update_fields=["estado", "pedido_id", "actualizado_en"])
    nombre_metodo = pedido.metodo_pago.nombre if pedido.metodo_pago else ""
    encolar_envio(
        numero=conversacion.numero,
        texto=respuestas.texto_pedido_modificado(
            pedido, diferencia=pedido.total - total_antes,
            datos_pago=any(m in _normalizar_texto(nombre_metodo) for m in METODOS_CON_COMPROBANTE),
        ),
    )
    _resetear_confianza(conversacion)
    return "respuesta"


def _contexto_pedido_del_dia(conversacion: Conversacion) -> str:
    """Para la IA: si ya pidió hoy, qué trae ese pedido. Así una hora suelta
    es para ese pedido, y «los menús con huevo ambos» es una corrección y no
    un pedido nuevo (caso real: se iba a duplicar el pedido #24)."""
    pedido = pedido_del_dia(cliente_id=conversacion.cliente_id) if conversacion.cliente_id else None
    if pedido is None:
        return ""
    items = ", ".join(
        f"{d.cantidad}x {d.producto.nombre}"
        + (f" ({d.observaciones})" if getattr(d, "observaciones", "") else "")
        for d in pedido.detalles.select_related("producto")
    )
    pago = f"; paga con: {pedido.metodo_pago.nombre}" if getattr(pedido, "metodo_pago_id", None) else ""
    return (
        f"El cliente ya tiene el pedido #{pedido.pk} confirmado hoy ({items}; estado: "
        f"{pedido.get_estado_display()}{pago})."
    )


def _aplicar_precio_acordado(borrador: BorradorPedido, cliente_id: int | None) -> None:
    """Deja en el borrador el precio que `crear_pedido` le va a cobrar a este
    cliente, para que el resumen coincida. Se aplica aquí porque el cliente puede
    conocerse después de armar los ítems (cuando dice su apartamento). Se llama
    varias veces por pedido: por eso sale del precio de Productos y no del que ya
    tiene el ítem, que restaría el descuento otra vez."""
    cliente = Cliente.objects.filter(pk=cliente_id).first() if cliente_id else None
    if cliente is None or not cliente.tiene_acuerdo:
        return
    precios = precios_con_acuerdo(cliente.precio_menu_acordado)
    for item in borrador.items or []:
        if item["producto_id"] in precios:
            item["precio_unitario"] = str(precios[item["producto_id"]])
        por_aclarar = item.get("aclarar_menu")
        if por_aclarar and por_aclarar["producto_id"] in precios:
            por_aclarar["precio"] = str(precios[por_aclarar["producto_id"]])


def _siguiente_paso_pedido(*, conversacion: Conversacion, borrador: BorradorPedido,
                           prefijo: str = "", menu_enviado: bool = False) -> str:
    """Pide lo que le falte al borrador, en orden: menú o especial → opciones → salsas → sabores → apartamento →
    medio de pago → resumen para confirmar. Cada paso se salta si ya se tiene
    el dato, y sus respuestas se leen sin IA (`_procesar_respuesta_*`). Lo primero
    es revisar lo que se acabó: el cliente pudo tardarse o ver el menú hace un rato."""
    avisos = []
    quitados = _revisar_agotados(borrador, avisos)
    if avisos:
        prefijo = "\n".join(avisos) + "\n\n" + prefijo
    if quitados:
        aviso = respuestas.texto_agotados_del_pedido(quitados)
        if not borrador.items:
            cancelar_borrador(borrador=borrador)
            _cambiar_estado_conversacion(conversacion, Conversacion.Estado.BOT_ACTIVO)
            encolar_envio(
                numero=conversacion.numero,
                texto=aviso.replace(" Ya lo quité de tu pedido.", " Escríbeme *menú* para ver lo que hay."),
            )
            _resetear_confianza(conversacion)
            return "respuesta"
        prefijo = aviso + "\n\n" + prefijo
    metodos = metodos_pago_bot()
    _aplicar_precio_acordado(borrador, borrador.cliente_id or conversacion.cliente_id)
    # Cliente con cuenta acumulada: no se le pregunta cómo paga; el pedido se
    # carga a su cuenta y el personal registra después el pago o el abono.
    a_cuenta = not borrador.metodo_pago_id and carga_a_cuenta(borrador.cliente_id or conversacion.cliente_id)
    if _items_por_aclarar(borrador):
        # Como las opciones: la respuesta la lee `_responder_automatico`.
        estado_borrador = BorradorPedido.Estado.ARMANDO
        estado_conversacion = Conversacion.Estado.BOT_ACTIVO
        texto = respuestas.texto_aclarar_menu_o_especial(_items_por_aclarar(borrador)[0])
    elif _items_en_duda(borrador):
        estado_borrador = BorradorPedido.Estado.ARMANDO
        estado_conversacion = Conversacion.Estado.BOT_ACTIVO
        texto = _texto_aclarar_producto(_items_en_duda(borrador)[0], con_menu=not menu_enviado)
    elif _menus_sin_cambio_de_sopa(borrador):
        estado_borrador = BorradorPedido.Estado.ARMANDO
        estado_conversacion = Conversacion.Estado.BOT_ACTIVO
        texto = _texto_cambiar_sopa(_menus_sin_cambio_de_sopa(borrador))
    elif _items_sin_opciones(borrador):
        # La respuesta («con arepa y chocolate») la lee la IA con el pedido en
        # contexto: la conversación sigue en `bot_activo` (ver `_responder_automatico`).
        estado_borrador = BorradorPedido.Estado.ARMANDO
        estado_conversacion = Conversacion.Estado.BOT_ACTIVO
        texto = respuestas.texto_pedir_opciones(_items_sin_opciones(borrador))
    elif _empanadas_solas_sin_minimo(borrador):
        # La respuesta («entonces 4», «y una gaseosa») la lee la IA con el pedido en contexto.
        estado_borrador = BorradorPedido.Estado.ARMANDO
        estado_conversacion = Conversacion.Estado.BOT_ACTIVO
        texto = respuestas.texto_minimo_empanadas(
            _empanadas_solas_sin_minimo(borrador), MINIMO_EMPANADAS_SOLAS,
        )
    elif _items_sin_salsas(borrador):
        estado_borrador = BorradorPedido.Estado.ESPERANDO_SALSAS
        estado_conversacion = Conversacion.Estado.PIDIENDO_SALSAS
        pendientes = _items_sin_salsas(borrador)
        ya_dichas = len(pendientes) < len([it for it in borrador.items if it.get("lleva_salsas")])
        texto = respuestas.texto_pedir_salsas(
            salsas_vigentes(), nombres=[it.get("nombre", "") for it in pendientes], faltan=ya_dichas,
        )
    elif _items_sin_sabores(borrador):
        estado_borrador = BorradorPedido.Estado.ESPERANDO_SABORES
        estado_conversacion = Conversacion.Estado.PIDIENDO_SABORES
        texto = _texto_pedir_sabores(_items_sin_sabores(borrador)[0])
    elif not (conversacion.cliente_id or borrador.cliente_id):
        estado_borrador = BorradorPedido.Estado.ESPERANDO_APARTAMENTO
        estado_conversacion = Conversacion.Estado.PIDIENDO_APARTAMENTO
        por_aclarar = _apto_por_aclarar(borrador)
        texto = (
            respuestas.texto_preguntar_conjunto(por_aclarar)
            if por_aclarar else respuestas.texto_pedir_apartamento()
        )
    elif not borrador.metodo_pago_id and metodos and not a_cuenta:
        estado_borrador = BorradorPedido.Estado.ESPERANDO_METODO_PAGO
        estado_conversacion = Conversacion.Estado.PIDIENDO_METODO_PAGO
        texto = respuestas.texto_pedir_metodo_pago([nombre for _, nombre in metodos])
    else:
        estado_borrador = BorradorPedido.Estado.ESPERANDO_CONFIRMACION
        estado_conversacion = Conversacion.Estado.ESPERANDO_CONFIRMACION
        nombre_metodo = dict(metodos).get(borrador.metodo_pago_id, "")
        modifica = bool(pedido_que_modifica(borrador))
        # Pidió y pagó el total de una vez (comprobante con el pedido, 1 dic): queda
        # confirmado sin pedirle el «sí»; se le manda el resumen para que corrija.
        pago = None if modifica else _pago_que_cubre(borrador)
        if pago is not None and (accion := _confirmar_pedido_pagado(
                conversacion=conversacion, borrador=borrador, pago=pago, prefijo=prefijo)):
            return accion
        texto = respuestas.texto_resumen_pedido(
            borrador, metodo_pago=nombre_metodo, billete=billete_del_borrador(borrador),
            entrega=entrega_del_borrador(borrador), a_cuenta=a_cuenta,
            saldo_pendiente=0 if modifica else saldo_por_recordar(borrador.cliente_id or conversacion.cliente_id),
            destino=destino_del_borrador(borrador),
            pago_dividido=partes_del_borrador(borrador, metodos),
            modifica=modifica,
        )

    borrador.estado = estado_borrador
    borrador.save()
    _cambiar_estado_conversacion(conversacion, estado_conversacion)
    encolar_envio(numero=conversacion.numero, texto=prefijo + texto)
    _resetear_confianza(conversacion)
    return "respuesta"


def _anotar_efectivo_tras_confirmar(*, conversacion: Conversacion, texto: str) -> bool:
    """«Pago con uno de 50» o «pago en efectivo» después de confirmar: no es un
    comprobante (la IA a veces lo toma como pago reportado). Va a su pedido de hoy
    si es en efectivo o «Sin definir» y aún no lo paga. True si respondió."""
    if not conversacion.cliente_id:
        return False
    borrador = obtener_borrador_abierto(conversacion)
    if borrador is not None and borrador.items:
        return False
    metodos = metodos_pago_bot()
    efectivo_id = next((pk for pk, nombre in metodos if respuestas.es_efectivo(nombre)), None)
    metodo_id = intenciones.detectar_metodo_pago(texto, metodos)
    billete = intenciones.detectar_billete(texto)
    if efectivo_id is None or (metodo_id and metodo_id != efectivo_id) or not (billete or metodo_id):
        return False
    pedido = pedido_del_dia(cliente_id=conversacion.cliente_id)
    if (pedido is None or pedido.estado not in ESTADOS_PARA_ANOTAR_BILLETE
            or saldo_pedido(pedido) <= 0 or pedido.metodo_pago_id not in (None, efectivo_id)):
        return False
    if pedido.metodo_pago_id is None:
        pedido = asignar_metodo_pago(pedido, efectivo_id)
    if billete and billete >= pedido.total:
        anotar_billete_pedido(pedido, billete)
        respuesta = respuestas.texto_billete_anotado(pedido, billete)
    else:
        respuesta = respuestas.texto_efectivo_anotado()
    encolar_envio(numero=conversacion.numero, texto=respuesta)
    _resetear_confianza(conversacion)
    return True


def _procesar_intencion_pago(*, conversacion: Conversacion, texto: str, datos: dict) -> str:
    if _anotar_efectivo_tras_confirmar(conversacion=conversacion, texto=texto):
        return "respuesta"
    valor = datos.get("pago_valor")
    valor = None if valor is None or valor < 0 else valor
    metodo_texto = (datos.get("pago_metodo") or "").strip()
    metodo = None
    if metodo_texto:
        metodo = MetodoPago.objects.filter(
            nombre__iexact=metodo_texto, estado=MetodoPago.Estado.ACTIVO
        ).first()

    # Con un pedido a medias, el pago es de ese pedido: se enlaza al confirmarlo.
    borrador = obtener_borrador_abierto(conversacion)
    paga_borrador = bool(borrador and borrador.items and _paga_antes_de_recibir(borrador))
    pedido_abierto = None if paga_borrador else _pedido_con_saldo(conversacion)
    pedido_id = pedido_abierto.pk if pedido_abierto else None

    pago_reportado = PagoReportado.objects.create(
        conversacion=conversacion,
        cliente_id=conversacion.cliente_id,
        pedido_id=pedido_id,
        metodo_pago_id=metodo.pk if metodo else None,
        metodo_texto=metodo_texto[:60],
        valor=valor,
        mensaje_cliente=(texto or "")[:2000],
    )
    transaction.on_commit(lambda: notificar_pago_reportado(pago_reportado))

    if paga_borrador:
        return _pedir_que_confirme(conversacion=conversacion, borrador=borrador)
    encolar_envio(numero=conversacion.numero, texto=respuestas.texto_pago_reportado_recibido())
    _resetear_confianza(conversacion)
    return "respuesta"


# «818» puede ser de varios conjuntos. Mientras se aclara, el número va en
# `borrador.observaciones`, como el billete y la hora de entrega.
PREFIJO_APTO_POR_ACLARAR = "Apto por aclarar: "


def _apto_por_aclarar(borrador: BorradorPedido) -> str:
    for linea in (borrador.observaciones or "").splitlines():
        if linea.startswith(PREFIJO_APTO_POR_ACLARAR):
            return linea[len(PREFIJO_APTO_POR_ACLARAR):].strip()
    return ""


def _anotar_apto_por_aclarar(borrador: BorradorPedido, apartamento: str) -> None:
    lineas = [
        linea for linea in (borrador.observaciones or "").splitlines()
        if linea.strip() and not linea.startswith(PREFIJO_APTO_POR_ACLARAR)
    ]
    if apartamento:
        lineas.append(f"{PREFIJO_APTO_POR_ACLARAR}{apartamento}")
    borrador.observaciones = "\n".join(lineas)


def _clientes_mismo_numero(referencia: str) -> list[Cliente]:
    """Clientes activos cuyo nombre trae exactamente los mismos números."""
    dichos = re.findall(r"\d+", referencia or "")
    if not dichos:
        return []
    candidatos = Cliente.objects.filter(
        estado=Cliente.Estado.ACTIVO, nombre_o_referencia__contains=dichos[-1]
    ).only("id", "nombre_o_referencia")
    return [c for c in candidatos if re.findall(r"\d+", c.nombre_o_referencia) == dichos]


def _debe_aclarar_conjunto(conversacion: Conversacion, borrador: BorradorPedido, referencia: str) -> bool:
    """Escribió solo «818» y existe «Roble 818»: podría cargarse a la cuenta de
    otro, así que se le pregunta una vez. Si responde otra vez lo mismo, se le
    cree. Quien escribe el conjunto, o tiene su teléfono registrado, no lo necesita."""
    referencia = " ".join((referencia or "").split())
    if intenciones.palabras_de_lugar(referencia):
        return False
    ya_preguntado = re.findall(r"\d+", _apto_por_aclarar(borrador))
    if ya_preguntado and ya_preguntado == re.findall(r"\d+", referencia):
        return False
    if not any(
        intenciones.palabras_de_lugar(c.nombre_o_referencia)
        for c in _clientes_mismo_numero(referencia)
    ) or emparejar_cliente(numero=conversacion.numero):
        return False
    _anotar_apto_por_aclarar(borrador, referencia)
    return True


def _cliente_del_conjunto(numero_apto: str, respuesta: str) -> Cliente | None:
    """Respondió «roble» o «Roble 818» a la pregunta del conjunto: ese cliente,
    si hay exactamente uno. Si no, sigue el camino normal."""
    dichas = intenciones.palabras_de_lugar(respuesta)
    if not dichas:
        return None
    coinciden = [
        c for c in _clientes_mismo_numero(numero_apto)
        if dichas <= intenciones.palabras_de_lugar(c.nombre_o_referencia)
    ]
    return coinciden[0] if len(coinciden) == 1 else None


def _procesar_respuesta_apartamento(*, conversacion: Conversacion, texto: str) -> str:
    """Estado `pidiendo_apartamento`: el siguiente mensaje del cliente se toma
    directo como su referencia de apartamento (no hace falta gastar en IA para
    una respuesta a una pregunta directa)."""
    borrador = obtener_borrador_abierto(conversacion)
    if borrador is None:
        # Estado inconsistente (p.ej. se perdió el borrador): vuelve al bot normal.
        _cambiar_estado_conversacion(conversacion, Conversacion.Estado.BOT_ACTIVO)
        return _responder_automatico(conversacion=conversacion, texto=texto)

    referencia = (texto or "").strip()
    if not referencia:
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_pedir_apartamento())
        return "respuesta"

    # Se le preguntó de qué conjunto y dijo cuál: es ese cliente.
    por_aclarar = _apto_por_aclarar(borrador)
    elegido = _cliente_del_conjunto(por_aclarar, referencia) if por_aclarar else None
    if elegido is not None:
        referencia = elegido.nombre_o_referencia

    # «Con fruta», «y una gaseosa», «1424, con fruta»: no es (solo) el
    # apartamento. La IA lo lee con el pedido en contexto (agrega el detalle
    # y saca el apartamento si viene); si falta, se vuelve a preguntar.
    if elegido is None and not intenciones.parece_apartamento(referencia):
        reintento = respuestas.texto_pedir_apartamento(reintento=True)
        if ia.ia_habilitada():
            return _responder_con_ia(conversacion=conversacion, texto=texto, texto_reintento=reintento)
        return _confianza_baja(conversacion=conversacion, texto_reintento=reintento)

    if elegido is None and _debe_aclarar_conjunto(conversacion, borrador, referencia):
        return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador)

    _anotar_apto_por_aclarar(borrador, "")
    cliente = identificar_o_crear_cliente(numero=conversacion.numero, referencia=referencia)
    borrador.cliente_id = cliente.pk
    if conversacion.cliente_id != cliente.pk:
        # Lo que escribió el cliente no es el enlace que hizo el personal.
        conversacion.cliente_confirmado = False
    conversacion.cliente_id = cliente.pk
    conversacion.save(update_fields=["cliente_id", "cliente_confirmado", "actualizada_en"])
    return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador)


def _borrador_para_respuesta(conversacion: Conversacion, texto: str):
    """Borrador abierto para un paso del pedido, o la acción ya tomada (str)
    si no hay borrador o el cliente pidió cancelar."""
    borrador = obtener_borrador_abierto(conversacion)
    if borrador is None:
        _cambiar_estado_conversacion(conversacion, Conversacion.Estado.BOT_ACTIVO)
        return _responder_automatico(conversacion=conversacion, texto=texto)
    if intenciones.detectar_cancelacion(texto):
        cancelar_borrador(borrador=borrador)
        _cambiar_estado_conversacion(conversacion, Conversacion.Estado.BOT_ACTIVO)
        encolar_envio(numero=conversacion.numero, texto=_texto_borrador_descartado(borrador))
        _resetear_confianza(conversacion)
        return "respuesta"
    return borrador


def _procesar_respuesta_aclaracion(*, conversacion: Conversacion, texto: str) -> str:
    """Se le preguntó si la pechuga asada es del menú o el especial. Se lee sin
    IA; si trae algo más («el especial y un jugo») o no se entiende, va a la IA
    con el pedido en contexto y, si sigue sin aclarar, se le pregunta de nuevo."""
    borrador = _borrador_para_respuesta(conversacion, texto)
    if isinstance(borrador, str):
        return borrador
    item = _items_por_aclarar(borrador)[0]
    eleccion = intenciones.detectar_menu_o_especial(
        texto, precio_menu=item["aclarar_menu"]["precio"], precio_especial=item["precio_unitario"],
    )
    if eleccion:
        _aplicar_aclaracion(borrador, eleccion)
        if "y" not in palabras_texto(texto):
            return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador)
        borrador.save()
        return _responder_con_ia(conversacion=conversacion, texto=texto)
    return _responder_con_ia(
        conversacion=conversacion, texto=texto,
        texto_reintento=respuestas.texto_aclarar_menu_o_especial(item, reintento=True),
    )


def _procesar_respuesta_duda(*, conversacion: Conversacion, texto: str) -> str:
    """Se le preguntó cuál de varios productos quiere. Se lee sin IA; si no queda
    claro o trae algo más («la rellena con huevos pericos»), va a la IA con el pedido
    en contexto. El producto y su precio salen del catálogo de este momento."""
    borrador = _borrador_para_respuesta(conversacion, texto)
    if isinstance(borrador, str):
        return borrador
    item = _items_en_duda(borrador)[0]
    opciones = item["aclarar_opciones"]
    eleccion = intenciones.elegir_opcion(texto, opciones)
    # «Una bandeja 1 u una bandeja 2» (30 nov): una de cada una.
    varias = [] if eleccion else intenciones.opciones_por_numero(texto, opciones)
    if varias:
        nuevos, _faltan = _resolver_items(
            [{"nombre_catalogo": nombre, "cantidad": 1, "observaciones": item.get("observaciones", "")}
             for nombre in varias],
            catalogo_vigente(),
        )
        if nuevos:
            # Las otras líneas en duda que preguntaban lo mismo (quedó «bandeja» dos
            # veces) también quedan resueltas.
            iguales = {it["nombre"] for it in _items_en_duda(borrador)
                       if {o["nombre"] for o in it["aclarar_opciones"]} == {o["nombre"] for o in opciones}}
            borrador.items = _juntar_repetidos([it for it in borrador.items if it.get("nombre") not in iguales] + nuevos)
            return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador)
    if not eleccion:
        return _responder_con_ia(
            conversacion=conversacion, texto=texto,
            texto_reintento=_texto_aclarar_producto(item, reintento=True),
        )

    nuevos, no_reconocidos = _resolver_items(
        [{"nombre_catalogo": eleccion, "cantidad": item["cantidad"],
          "observaciones": item.get("observaciones", "")}],
        catalogo_vigente(),
    )
    borrador.items = _juntar_repetidos(
        [it for it in borrador.items if it.get("nombre") != item["nombre"]] + nuevos
    )
    if not borrador.items:  # se acabó mientras respondía
        cancelar_borrador(borrador=borrador)
        return _confianza_baja(
            conversacion=conversacion,
            texto_reintento=respuestas.texto_items_no_encontrados(no_reconocidos),
        )
    if nuevos and intenciones.trae_mas_que_la_opcion(texto, opciones):
        borrador.save()
        return _responder_con_ia(conversacion=conversacion, texto=texto)
    prefijo = respuestas.texto_items_no_encontrados(no_reconocidos) + "\n\n" if no_reconocidos else ""
    return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador, prefijo=prefijo)


def _menus_a_bandeja(*, conversacion: Conversacion, borrador: BorradorPedido, texto: str) -> str:
    """«Solo bandeja porfa» (30 nov) con Menú 1 y Menú 2 en el pedido: los dos en
    bandeja (sin sopa), con la misma cantidad. Antes quedaba UNA bandeja sin saber
    cuál y el bot preguntaba «¿Cuál quieres?» una y otra vez. Vacío si no aplica."""
    if not intenciones.pide_en_bandeja(texto):
        return ""
    menus = [it for it in borrador.items or [] if es_menu_numerado(it.get("nombre") or "")]
    if not menus:
        return ""
    catalogo = catalogo_vigente()
    if any(_bandeja_para(it, catalogo) is None for it in menus):
        return ""
    items = []
    for it in borrador.items:
        if it in menus:
            resueltos, _faltan = _resolver_items(
                [{"nombre_catalogo": it["nombre"], "cantidad": it.get("cantidad", 1),
                  "observaciones": _sumar_nota(it.get("observaciones") or "", "sin sopa")}],
                catalogo,
            )
            if not resueltos:
                return ""
            items.extend(resueltos)
        else:
            items.append(it)
    borrador.items = _juntar_repetidos(items)
    return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador)


def _bandeja_disponible(items: list[dict]) -> bool:
    """¿Se puede ofrecer la bandeja? Solo si todos esos menús tienen una a la venta."""
    catalogo = catalogo_vigente()
    return all(_bandeja_para(it, catalogo) is not None for it in items)


def _texto_cambiar_sopa(items: list[dict], *, reintento: bool = False) -> str:
    return respuestas.texto_cambiar_sopa(
        list(dict.fromkeys(it["nombre"] for it in items)),
        con_bandeja=_bandeja_disponible(items),
        reintento=reintento,
    )


def _procesar_respuesta_sopa(*, conversacion: Conversacion, texto: str) -> str:
    """Se le dijo que no hay sopa: fruta o huevo al mismo precio, o bandeja. Se lee
    sin IA. Si no queda claro o trae algo más, va a la IA con el pedido en contexto."""
    borrador = _borrador_para_respuesta(conversacion, texto)
    if isinstance(borrador, str):
        return borrador
    pendientes = _menus_sin_cambio_de_sopa(borrador)
    if not pendientes:
        return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador)

    eleccion = intenciones.detectar_cambio_de_sopa(texto)
    if eleccion == intenciones.BANDEJA and not _bandeja_disponible(pendientes):
        eleccion = ""
    # «1 fruta y 1 huevo» con dos menús distintos: hay que repartirlo, lo lee la IA.
    if eleccion == intenciones.CAMBIA_SOPA and len(pendientes) > 1 and intenciones.pide_fruta_y_huevo(texto):
        eleccion = ""
    if not eleccion:
        return _responder_con_ia(
            conversacion=conversacion, texto=texto,
            texto_reintento=_texto_cambiar_sopa(pendientes, reintento=True),
        )

    def _nota(item, agregado):
        previa = re.sub(r"\bcon\s+sopa\b,?\s*", "", item.get("observaciones") or "", flags=re.I).strip(" ,;")
        return "; ".join(n for n in (previa, agregado) if n)

    if eleccion == intenciones.CAMBIA_SOPA:
        for item in pendientes:
            item["observaciones"] = _nota(item, intenciones.nota_cambio_de_sopa(texto))
    else:
        # `_resolver_items` aplica la regla de siempre: sin sopa = su bandeja.
        catalogo = catalogo_vigente()
        nuevos = []
        for item in pendientes:
            resueltos, _faltan = _resolver_items(
                [{"nombre_catalogo": item["nombre"], "cantidad": item["cantidad"],
                  "observaciones": _nota(item, "sin sopa")}],
                catalogo,
            )
            nuevos.extend(resueltos)
        ids = {id(it) for it in pendientes}
        borrador.items = _juntar_repetidos([it for it in borrador.items if id(it) not in ids] + nuevos)

    if intenciones.trae_mas_que_cambio_de_sopa(texto):
        borrador.save()
        return _responder_con_ia(conversacion=conversacion, texto=texto)
    return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador)


def _procesar_respuesta_salsas(*, conversacion: Conversacion, texto: str) -> str:
    """Estado `pidiendo_salsas`: se buscan los nombres de las salsas en la
    respuesta (sin IA). Lo que escribió el cliente queda tal cual como nota de
    los productos que llevan salsas, para que la cocina lo lea."""
    borrador = _borrador_para_respuesta(conversacion, texto)
    if isinstance(borrador, str):
        return borrador

    salsas = salsas_vigentes()
    pendientes = _items_sin_salsas(borrador)
    notas = _salsas_por_producto(texto, pendientes, salsas)
    if notas is None:
        elegidas = intenciones.detectar_salsas(texto, salsas)
        if elegidas is None:
            reintento = respuestas.texto_pedir_salsas(
                salsas, reintento=True, nombres=[it.get("nombre", "") for it in pendientes],
            )
            # «Son 4 empanadas de carne» (28 nov): corrige el pedido en vez de
            # responder las salsas. Antes: «No te entendí las salsas».
            if (ia.ia_habilitada() and intenciones.menciona_cantidad(texto)
                    and _menciona_producto(texto)):
                return _responder_con_ia(conversacion=conversacion, texto=texto, texto_reintento=reintento)
            return _confianza_baja(conversacion=conversacion, texto_reintento=reintento)
        nota = f"Salsas: {texto.strip()[:150]}" if elegidas else "Sin salsas"
        notas = {it.get("nombre"): nota for it in pendientes}

    items = []
    for it in borrador.items or []:
        nota = notas.get(it.get("nombre"))
        if it.get("lleva_salsas") and not it.get("salsas_ok") and nota:
            it = {
                **it,
                "observaciones": "; ".join(x for x in (it.get("observaciones", ""), nota) if x),
                "salsas_ok": True,
            }
        items.append(it)
    borrador.items = items
    return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador)


_CONECTORES_AL_INICIO = re.compile(r"^(?:[\s,;:.\-]+|(?:con|la|las|el|los|para|de|y|a|e)\b)+", re.IGNORECASE)
_CONECTORES_AL_FINAL = re.compile(r"(?:[\s,;:.\-]+|\b(?:y|e|para|la|las|el|los|a|con))+$", re.IGNORECASE)


def _salsas_por_producto(texto: str, pendientes: list[dict], salsas: list[str]) -> dict | None:
    """«Salchipapa rosada, arepas tomate»: cada producto con sus salsas. Devuelve
    `{nombre: nota}` de los productos que nombró con salsas (los demás se vuelven a
    preguntar), o None si no nombra ninguno: entonces las salsas son para todos.
    Solo con dos productos o más que se distingan por su primera palabra."""
    raices = {it.get("nombre"): _raiz_del_nombre(it.get("nombre") or "") for it in pendientes}
    if len(raices) < 2 or not all(raices.values()) or len(set(raices.values())) != len(raices):
        return None
    original = (texto or "").strip()
    limpio = _normalizar_texto(original)
    if len(limpio) != len(original):
        return None
    marcas = [
        (m.start(), m.end(), nombre)
        for m in re.finditer(r"[a-zñ]+", limpio)
        for nombre, raiz in raices.items() if m.group()[:5] == raiz
    ]
    notas = {}
    for i, (_inicio, fin, nombre) in enumerate(marcas):
        hasta = marcas[i + 1][0] if i + 1 < len(marcas) else len(original)
        trozo = _CONECTORES_AL_FINAL.sub("", _CONECTORES_AL_INICIO.sub("", original[fin:hasta]))
        elegidas = intenciones.detectar_salsas(trozo, salsas)
        if elegidas is not None and nombre not in notas:
            notas[nombre] = f"Salsas: {trozo[:150]}" if elegidas else "Sin salsas"
    return notas or None


def _texto_pedir_sabores(item: dict, *, texto_cliente: str = "", reintento: bool = False) -> str:
    """Pregunta los sabores del ítem; si el cliente (en el pedido o en su
    respuesta) nombró sabores agotados, se lo dice primero."""
    franja_id = item.get("franja_id")
    texto_cliente = texto_cliente or item.get("observaciones", "")
    agotados = [s for s, _ in intenciones.detectar_sabores(
        texto_cliente, sabores_agotados(franja=franja_id)
    )]
    return respuestas.texto_pedir_sabores(
        nombre=item.get("nombre", ""), cantidad=int(item.get("cantidad") or 1),
        sabores=sabores_disponibles(franja=franja_id), agotados=agotados, reintento=reintento,
    )


def _procesar_respuesta_sabores(*, conversacion: Conversacion, texto: str) -> str:
    """Estado `pidiendo_sabores`: un sabor por unidad del primer ítem que aún
    no los tiene. Se leen sin IA; el reparto queda como nota para la cocina."""
    borrador = _borrador_para_respuesta(conversacion, texto)
    if isinstance(borrador, str):
        return borrador
    pendientes = _items_sin_sabores(borrador)
    if not pendientes:
        return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador)

    item = pendientes[0]
    cantidad = int(item.get("cantidad") or 1)
    disponibles = sabores_disponibles(franja=item.get("franja_id"))
    if not disponibles:  # se agotaron todos mientras pedía
        borrador.items = [it for it in borrador.items if it is not item]
        aviso = respuestas.texto_sin_sabores(item.get("nombre", ""))
        if not borrador.items:
            cancelar_borrador(borrador=borrador)
            _cambiar_estado_conversacion(conversacion, Conversacion.Estado.BOT_ACTIVO)
            encolar_envio(numero=conversacion.numero, texto=aviso)
            _resetear_confianza(conversacion)
            return "respuesta"
        return _siguiente_paso_pedido(
            conversacion=conversacion, borrador=borrador, prefijo=aviso + "\n\n"
        )

    reparto = intenciones.repartir_sabores(
        intenciones.detectar_sabores(texto, disponibles), cantidad
    )
    if reparto is None:
        return _confianza_baja(
            conversacion=conversacion,
            texto_reintento=_texto_pedir_sabores(item, texto_cliente=texto, reintento=True),
        )

    nota = "Sabores: " + ", ".join(f"{n} {sabor}" for sabor, n in reparto)
    items = []
    for it in borrador.items:
        if it is item:
            it = {
                **it,
                "observaciones": "; ".join(x for x in (it.get("observaciones", ""), nota) if x),
                "sabores_ok": True,
            }
        items.append(it)
    borrador.items = items
    return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador)


def _procesar_respuesta_metodo_pago(*, conversacion: Conversacion, texto: str) -> str:
    """Estado `pidiendo_metodo_pago`: número de la lista o nombre del medio (sin IA)."""
    borrador = _borrador_para_respuesta(conversacion, texto)
    if isinstance(borrador, str):
        return borrador

    accion = _seguir_tras_pago_dividido(conversacion, borrador, _intentar_pago_dividido(borrador, texto))
    if accion is not None:
        return accion

    metodos = metodos_pago_bot()
    # «¿Cuál es la llave?», «¿a qué número?»: se le da el número (la llave Bre-B es
    # el de Nequi). Si así dijo el medio, sigue el pedido; si no, se le vuelve a preguntar.
    if intenciones.pregunta_datos_pago(texto) and not _menciona_producto(texto):
        metodo_id = intenciones.detectar_metodo_pago(texto, metodos)
        datos = respuestas.texto_datos_pago()
        if metodo_id is None:
            encolar_envio(
                numero=conversacion.numero,
                texto=datos + "\n\n" + respuestas.texto_pedir_metodo_pago([nombre for _, nombre in metodos]),
            )
            _resetear_confianza(conversacion)
            return "respuesta"
        borrador.metodo_pago_id = metodo_id
        return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador, prefijo=datos + "\n\n")

    # «Nequi, y una gaseosa» o «¿tienes gaseosa?» cuando se le preguntó cómo paga:
    # lo que pide se agrega (antes se le repetía la pregunta y se perdía) y, si
    # también dijo el medio, queda anotado. Sigue con el resumen actualizado.
    # «¿Tienes Nequi?» o «¿tienes cambio de 50?» son del pago, no un producto.
    metodo_id = intenciones.detectar_metodo_pago(texto, metodos)
    pregunta_producto = intenciones.pregunta_si_hay(texto) and not (
        metodo_id or intenciones.detectar_billete(texto) or intenciones.detectar_monto_suelto(texto)
    )
    if ia.ia_habilitada() and (pregunta_producto or _menciona_producto(texto)):
        if metodo_id:
            borrador.metodo_pago_id = metodo_id
            anotar_billete(borrador, texto, metodos)
            borrador.save()
        return _responder_con_ia(
            conversacion=conversacion, texto=texto,
            texto_reintento=respuestas.texto_pedir_metodo_pago(
                [nombre for _, nombre in metodos], reintento=True
            ),
        )

    # «efectivo, con un billete de 50»: medio y billete en la misma respuesta.
    # Si solo dice el billete, `anotar_billete` ya lo dejó en efectivo.
    anotar_billete(borrador, texto, metodos, suelto=True)
    metodo_id = intenciones.detectar_metodo_pago(texto, metodos) or borrador.metodo_pago_id
    if metodo_id is None:
        return _confianza_baja(
            conversacion=conversacion,
            texto_reintento=respuestas.texto_pedir_metodo_pago(
                [nombre for _, nombre in metodos], reintento=True
            ),
        )
    borrador.metodo_pago_id = metodo_id
    return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador)


def _procesar_confirmacion(*, conversacion: Conversacion, texto: str) -> str:
    """Estado `esperando_confirmacion`: primero se busca un sí/no directo (sin
    IA); si el mensaje no es ni una cosa ni otra, puede ser que el cliente
    quiera agregar o cambiar algo — ahí sí se reinterpreta con IA."""
    borrador = obtener_borrador_abierto(conversacion)
    if borrador is None:
        _cambiar_estado_conversacion(conversacion, Conversacion.Estado.BOT_ACTIVO)
        return _responder_automatico(conversacion=conversacion, texto=texto)

    accion = _seguir_tras_pago_dividido(conversacion, borrador, _intentar_pago_dividido(borrador, texto))
    if accion is not None:
        return accion

    respuesta = intenciones.detectar_confirmacion(texto)

    # «Solo bandeja porfa» con los menús en el resumen: cada menú pasa a su bandeja.
    if respuesta != "si" and (accion := _menus_a_bandeja(conversacion=conversacion, borrador=borrador, texto=texto)):
        return accion

    # «sí, pago con 50 mil» confirma y anota el billete. «No tengo sencillo,
    # pago con 50» NO es cancelar: se anota y se repite el resumen con las vueltas.
    # Si paga en efectivo, el resumen le preguntó el billete: basta con «20 mil».
    en_efectivo = respuestas.es_efectivo(dict(metodos_pago_bot()).get(borrador.metodo_pago_id, ""))
    if anotar_billete(borrador, texto, suelto=en_efectivo) and respuesta != "si":
        return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador)

    # El resumen en efectivo pregunta «¿Necesitas vueltas?» y «¿Confirmas?». Un «no»
    # responde a lo primero (caso real: se cancelaba el pedido). «No necesito vueltas»
    # ya dice que sigue con el pedido: se confirma de una (la toma de pedidos debe ser
    # corta). Un «no» a secas es ambiguo: se anota que paga justo y se vuelve a pedir
    # la confirmación; si dice «no» otra vez, ahí sí cancela.
    if en_efectivo and billete_del_borrador(borrador) is None and respuesta != "si":
        sin_vueltas = intenciones.no_necesita_vueltas(texto) and not intenciones.pide_cancelar_pedido(texto)
        if sin_vueltas or intenciones.es_no_sin_cancelar(texto):
            otras = [l for l in (borrador.observaciones or "").splitlines()
                     if l.strip() and not l.startswith(PREFIJO_BILLETE)]
            borrador.observaciones = "\n".join(otras + [f"{PREFIJO_BILLETE}{int(borrador.total)}"])
            if not sin_vueltas:
                return _siguiente_paso_pedido(
                    conversacion=conversacion, borrador=borrador,
                    prefijo=respuestas.texto_sin_vueltas() + "\n\n",
                )
            borrador.save(update_fields=["observaciones", "actualizado_en"])
            respuesta = "si"

    if respuesta == "si":
        # Se acabó algo desde que vio el resumen: se le dice antes de crear el pedido.
        if _se_acabo_algo_del_pedido(borrador):
            return _siguiente_paso_pedido(conversacion=conversacion, borrador=borrador)
        if pedido_que_modifica(borrador):
            return _aplicar_modificacion(conversacion=conversacion, borrador=borrador)
        pago_recibido = _pago_sin_confirmar(borrador)
        try:
            pedido = confirmar_borrador(borrador=borrador)
        except ValidationError as exc:
            encolar_envio(numero=conversacion.numero, texto="; ".join(exc.messages))
            return "respuesta"
        _cambiar_estado_conversacion(conversacion, Conversacion.Estado.BOT_ACTIVO)
        metodo = dict(metodos_pago_bot()).get(borrador.metodo_pago_id, "")
        encolar_envio(
            numero=conversacion.numero,
            texto=respuestas.texto_pedido_confirmado(
                pedido, vueltas=_vueltas(borrador, pedido.total),
                datos_pago=any(m in _normalizar_texto(metodo) for m in METODOS_CON_COMPROBANTE),
                destino=destino_del_borrador(borrador),
                pago_dividido=partes_del_borrador(borrador),
                pago_recibido=pago_recibido,
            ),
        )
        _resetear_confianza(conversacion)
        return "respuesta"

    if respuesta == "no":
        cancelar_borrador(borrador=borrador)
        _cambiar_estado_conversacion(conversacion, Conversacion.Estado.BOT_ACTIVO)
        encolar_envio(numero=conversacion.numero, texto=_texto_borrador_descartado(borrador))
        _resetear_confianza(conversacion)
        return "respuesta"

    # «¿Qué helados tienes?» mientras confirma: se le responde y se le vuelve a
    # pedir el sí (el pedido sigue en pie).
    franja = franja_complementaria_mencionada(texto)
    if franja is not None and not intenciones.menciona_cantidad(texto):
        _responder_franja_complementaria(conversacion=conversacion, franja=franja)
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_confirmar_o_cancelar())
        return "respuesta"

    # «¿A qué Nequi le pago?» antes de confirmar: se le dan los datos y se
    # le vuelve a pedir la confirmación (el pedido sigue en pie).
    if intenciones.pide_datos_pago(texto):
        encolar_envio(
            numero=conversacion.numero,
            texto=respuestas.texto_datos_pago() + "\n\n" + respuestas.texto_confirmar_o_cancelar(),
        )
        return "respuesta"

    if ia.ia_habilitada():
        return _responder_con_ia(
            conversacion=conversacion, texto=texto,
            texto_reintento=respuestas.texto_confirmar_o_corregir(),
        )

    encolar_envio(numero=conversacion.numero, texto=respuestas.texto_confirmar_o_corregir())
    return "respuesta"


# --------------------------------------------------------------------------- #
#  Cancelar un pedido ya confirmado (el cliente lo pide por chat)
# --------------------------------------------------------------------------- #
def _iniciar_cancelacion_pedido(*, conversacion: Conversacion) -> str:
    """El cliente pide cancelar: se busca su pedido de hoy y se le pide
    confirmación. Un pedido entregado no se cancela (regla de `cambiar_estado`):
    pasa a una persona."""
    pedido = pedido_del_dia(cliente_id=conversacion.cliente_id)
    if pedido is None:
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_sin_pedido_para_cancelar())
        _resetear_confianza(conversacion)
        return "respuesta"
    if pedido.estado == Pedido.Estado.ENTREGADO:
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_pedido_ya_entregado(pedido))
        traspasar_a_humano(
            conversacion=conversacion, avisar_cliente=False,
            motivo=f"Quiere cancelar el pedido #{pedido.pk}, pero ya fue entregado.",
        )
        return "traspaso"
    _cambiar_estado_conversacion(conversacion, Conversacion.Estado.CONFIRMANDO_CANCELACION)
    encolar_envio(numero=conversacion.numero, texto=respuestas.texto_confirmar_cancelacion(pedido))
    _resetear_confianza(conversacion)
    return "respuesta"


def _procesar_confirmacion_cancelacion(*, conversacion: Conversacion, texto: str) -> str:
    """Estado `confirmando_cancelacion`: «sí» cancela el pedido de hoy y avisa
    al personal; «no» lo deja igual. Cualquier otra cosa se atiende normal (no
    se queda atascado preguntando)."""
    respuesta = intenciones.respuesta_cancelacion(texto)
    pedido = pedido_del_dia(cliente_id=conversacion.cliente_id)
    _cambiar_estado_conversacion(conversacion, Conversacion.Estado.BOT_ACTIVO)

    if respuesta == "" or pedido is None:
        return _responder_automatico(conversacion=conversacion, texto=texto)

    if respuesta == "no":
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_cancelacion_desistida(pedido))
        _resetear_confianza(conversacion)
        return "respuesta"

    tenia_pagos = monto_pagado_pedido(pedido) > 0
    try:
        pedido = cancelar_pedido(pedido)
    except ValidationError as exc:  # p. ej. lo entregaron mientras confirmaba
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_pedido_ya_entregado(pedido))
        traspasar_a_humano(
            conversacion=conversacion, avisar_cliente=False,
            motivo=f"Quiere cancelar el pedido #{pedido.pk}: {'; '.join(exc.messages)}",
        )
        return "traspaso"

    transaction.on_commit(
        lambda: notificar_pedido_cancelado_por_cliente(pedido, tenia_pagos=tenia_pagos)
    )
    encolar_envio(numero=conversacion.numero, texto=respuestas.texto_pedido_confirmado_cancelado(pedido))
    _resetear_confianza(conversacion)
    return "respuesta"


# --------------------------------------------------------------------------- #
#  Fase 4 — verificación de pagos reportados por chat (pantalla "Pagos reportados")
# --------------------------------------------------------------------------- #
@transaction.atomic
def verificar_pago_reportado(*, pago_reportado: PagoReportado, metodo_pago: MetodoPago, valor,
                             usuario, pedido: Pedido | None = None, nota: str = "") -> PagoReportado:
    """Registra el pago con los servicios de siempre (`registrar_pago_pedido` /
    `registrar_abono_cuenta`) — cero lógica de dinero duplicada.

    Si el cliente pagó de más, el valor se reparte en este orden:
      1. el pedido elegido, hasta su saldo;
      2. el resto, a su cuenta acumulada, hasta lo que deba;
      3. lo que aún sobre queda en `sobrante` para que el personal lo devuelva
         o lo resuelva a mano. La base no admite saldo a favor
         (`saldo_pendiente >= 0`), así que no se inventa uno.
    Todo en una transacción: o se registra el reparto completo o nada."""
    pago_reportado = PagoReportado.objects.select_for_update().get(pk=pago_reportado.pk)
    if pago_reportado.estado != PagoReportado.Estado.PENDIENTE:
        raise ValidationError("Este pago ya fue procesado.")
    if not pago_reportado.cliente_id:
        raise ValidationError(
            "Este reporte no tiene un cliente identificado; regístralo manualmente desde Pagos."
        )
    valor = Decimal(valor)
    if valor <= 0:
        raise ValidationError("El valor del pago debe ser mayor a cero.")

    observaciones = f"Reportado por WhatsApp ({pago_reportado.conversacion.numero})."
    if nota:
        observaciones += f" {nota}"

    restante = valor
    pagos = []
    pedido_pagado_id = None

    if pedido is not None:
        pedido = Pedido.objects.select_for_update().get(pk=pedido.pk)
        if pedido.cliente_id != pago_reportado.cliente_id:
            raise ValidationError("Ese pedido no es de este cliente.")
        # Si el faltante ya pasó a la cuenta, el pago entra como abono (paso 2).
        if not tiene_conversion_a_cuenta(pedido):
            al_pedido = min(restante, saldo_pedido(pedido))
            if al_pedido > 0:
                pagos.append(registrar_pago_pedido(
                    pedido=pedido, metodo_pago=metodo_pago, valor=al_pedido,
                    observaciones=observaciones,
                ))
                restante -= al_pedido
                pedido_pagado_id = pedido.pk

    saldo_restante = None
    if restante > 0:
        cliente = Cliente.objects.select_for_update().get(pk=pago_reportado.cliente_id)
        if cliente.cuenta_acumulada_activa and cliente.saldo_pendiente > 0:
            a_cuenta = min(restante, cliente.saldo_pendiente)
            pagos.append(registrar_abono_cuenta(
                cliente=cliente, metodo_pago=metodo_pago, valor=a_cuenta,
                observaciones=observaciones,
                avisar_cliente=False,  # el «Pago confirmado» de abajo ya trae el saldo
            ))
            restante -= a_cuenta
            saldo_restante = cliente.saldo_pendiente - a_cuenta

    if not pagos:
        raise ValidationError(
            "No hay saldo pendiente donde aplicar este pago (ni en el pedido ni en la "
            "cuenta del cliente). Revísalo: recházalo o resuélvelo a mano."
        )

    pago_reportado.estado = PagoReportado.Estado.VERIFICADO
    pago_reportado.pago_id = pagos[0].pk
    pago_reportado.sobrante = restante if restante > 0 else None
    pago_reportado.verificado_por_id = usuario.pk if usuario else None
    pago_reportado.verificado_en = timezone.now()
    pago_reportado.nota_verificacion = (nota or "")[:200]
    pago_reportado.save(update_fields=[
        "estado", "pago_id", "sobrante", "verificado_por_id", "verificado_en", "nota_verificacion"
    ])
    # Al cliente se le dijo «una persona lo va a confirmar»: se le avisa solo
    # si el pago quedó guardado (on_commit), y un fallo del aviso no lo deshace.
    numero = pago_reportado.conversacion.numero
    texto = respuestas.texto_pago_confirmado(
        valor=valor - restante, pedido_id=pedido_pagado_id, sobrante=pago_reportado.sobrante,
        saldo=saldo_restante,
    )
    transaction.on_commit(lambda: _avisar_pago_confirmado(numero=numero, texto=texto))
    return pago_reportado


def _avisar_pago_confirmado(*, numero: str, texto: str) -> None:
    if not bot_habilitado():
        return
    try:
        encolar_envio(numero=numero, texto=texto)
    except Exception:  # noqa: BLE001
        logger.exception("No se pudo encolar el aviso de pago confirmado a %s", numero)


def rechazar_pago_reportado(*, pago_reportado: PagoReportado, usuario, nota: str = "") -> PagoReportado:
    if pago_reportado.estado != PagoReportado.Estado.PENDIENTE:
        raise ValidationError("Este pago ya fue procesado.")
    pago_reportado.estado = PagoReportado.Estado.RECHAZADO
    pago_reportado.verificado_por_id = usuario.pk if usuario else None
    pago_reportado.verificado_en = timezone.now()
    pago_reportado.nota_verificacion = (nota or "")[:200]
    pago_reportado.save(update_fields=[
        "estado", "verificado_por_id", "verificado_en", "nota_verificacion"
    ])
    return pago_reportado


# --------------------------------------------------------------------------- #
#  Menú del día — usado por la pantalla "Menú de hoy"
# --------------------------------------------------------------------------- #
def franjas_menu(*, solo_activas: bool = True):
    """Franjas de tipo «menu» (cada una tiene su `MenuDia` por fecha)."""
    qs = Franja.objects.filter(tipo=Franja.Tipo.MENU)
    if solo_activas:
        qs = qs.filter(activa=True)
    return list(qs.order_by("orden", "hora_inicio"))


def franja_menu_principal() -> Franja | None:
    """La primera franja de tipo «menu» activa (normalmente, el almuerzo)."""
    franjas = franjas_menu()
    return franjas[0] if franjas else None


def _slug_unico(nombre: str, *, excluir_pk=None) -> str:
    from django.utils.text import slugify

    base = slugify(nombre)[:30] or "franja"
    clave = base
    n = 2
    qs = Franja.objects.all()
    if excluir_pk:
        qs = qs.exclude(pk=excluir_pk)
    while qs.filter(clave=clave).exists():
        sufijo = f"-{n}"
        clave = base[: 30 - len(sufijo)] + sufijo
        n += 1
    return clave


CAMPOS_FRANJA = (
    "nombre", "tipo", "dias", "hora_inicio", "hora_fin", "hora_fin_alterna",
    "dias_hora_fin_alterna", "cierra_festivos", "hora_domicilios",
    "imagen_ruta", "mensaje_imagen", "encabezado", "especiales_nota", "nota_pie",
    "salsas", "complementaria", "activa", "orden",
)


def _validar_franja(datos: dict) -> None:
    nombre = (datos.get("nombre") or "").strip()
    if not nombre:
        raise ValidationError("El nombre de la franja es obligatorio.")
    ini, fin = datos.get("hora_inicio"), datos.get("hora_fin")
    if ini is None or fin is None:
        raise ValidationError("Indica la hora de inicio y la de fin.")
    if ini == fin:
        raise ValidationError("La hora de inicio y la de fin no pueden ser iguales.")
    if not (datos.get("dias") or "").strip():
        raise ValidationError("Elige al menos un día.")
    alterna, dias_alterna = datos.get("hora_fin_alterna"), (datos.get("dias_hora_fin_alterna") or "").strip()
    if alterna and not dias_alterna:
        raise ValidationError("Marca qué días cierran a la otra hora de fin.")
    if dias_alterna and not alterna:
        raise ValidationError(
            "Indica la otra hora de fin o desmarca los días que cierran a esa hora."
        )
    if alterna and alterna == ini:
        raise ValidationError("La otra hora de fin no puede ser igual a la de inicio.")
    # Basta con una de las dos fuentes: el archivo subido (`imagen`) o la ruta
    # bajo static/. Antes solo se miraba la ruta y una franja con imagen subida
    # (el desayuno) no dejaba guardar ningún cambio.
    if (datos.get("tipo") == Franja.Tipo.IMAGEN and not datos.get("complementaria")
            and not datos.get("imagen")
            and not (datos.get("imagen_ruta") or "").strip()):
        raise ValidationError("Una franja de tipo «imagen» necesita una imagen: súbela o indica su ruta.")


def _validar_dias_otra_hora(dias, dias_alterna) -> None:
    """La otra hora solo cambia el cierre: no abre la franja en un día sin
    servicio. Sin esta regla parece que atiende y el bot responde que no."""
    nombres = {c: str(n) for c, n in Franja.DIAS}
    sobran = [nombres[c] for c in "0123456" if c in (dias_alterna or "") and c not in (dias or "")]
    if sobran:
        raise ValidationError(
            f"Estos días tienen otra hora de fin, pero no están entre los días en que se "
            f"trabaja: {', '.join(sobran)}. Márcalos también arriba o desmárcalos de la otra hora."
        )


@transaction.atomic
def crear_franja(*, datos: dict) -> Franja:
    _validar_franja(datos)
    _validar_dias_otra_hora(datos.get("dias"), datos.get("dias_hora_fin_alterna"))
    franja = Franja(clave=_slug_unico(datos["nombre"]))
    for campo in CAMPOS_FRANJA:
        if campo in datos:
            setattr(franja, campo, datos[campo])
    franja.save()
    # Una franja de menú arranca con dos renglones típicos; el restaurante
    # los renombra, cambia el precio o agrega más desde «Menús de la franja».
    if franja.tipo == Franja.Tipo.MENU:
        for nombre in ("Menú 1", "Menú 2"):
            crear_item_menu(
                franja=franja, nombre=nombre, precio=0,
                producto_nombre=f"{franja.nombre} · {nombre}",
            )
    return franja


@transaction.atomic
def editar_franja(*, franja: Franja, datos: dict) -> Franja:
    """Actualiza solo los campos presentes en `datos`. La `clave` no cambia."""
    combinados = {c: getattr(franja, c) for c in CAMPOS_FRANJA}
    combinados.update({c: v for c, v in datos.items() if c in CAMPOS_FRANJA})
    # La imagen no se guarda aquí (la guarda la vista), pero cuenta para validar:
    # la nueva si viene en `datos` (False = la quitaron), si no la que ya tiene.
    combinados["imagen"] = datos.get("imagen", franja.imagen)
    _validar_franja(combinados)
    # Solo al cambiar los días: guardar los textos del menú no debe trabarse por
    # una configuración vieja.
    if "dias" in datos or "dias_hora_fin_alterna" in datos:
        _validar_dias_otra_hora(combinados["dias"], combinados["dias_hora_fin_alterna"])
    for campo, valor in datos.items():
        if campo in CAMPOS_FRANJA:
            setattr(franja, campo, valor)
    franja.save()
    return franja


def _decimal(valor, *, campo: str):
    from decimal import Decimal, InvalidOperation

    if valor in (None, ""):
        return None
    try:
        d = Decimal(str(valor).replace(",", "."))
    except InvalidOperation:
        raise ValidationError(f"El precio de «{campo}» no es válido.")
    if d < 0:
        raise ValidationError(f"El precio de «{campo}» no puede ser negativo.")
    return d


def limpiar_especiales(filas) -> list[dict]:
    """`filas` = lista de (nombre, precio). Devuelve `[{"nombre","precio"}]`."""
    especiales = []
    for nombre, precio in filas:
        nombre = (nombre or "").strip()
        if not nombre:
            continue
        d = _decimal(precio, campo=f"especial «{nombre}»")
        especiales.append({"nombre": nombre, "precio": float(d) if d is not None else 0})
    return especiales


# --------------------------------------------------------------------------- #
#  Catálogo de negocio (tabla `producto`) — el precio del menú vive ahí
# --------------------------------------------------------------------------- #
# Los menús "caseros" (Menú 1, 2, 3…) y la sopa van en esta categoría; los
# especiales, en la suya. El precio es una sola fuente de verdad: se guarda a la
# vez en el `ItemMenu`/`MenuDia` y en el `producto`.
CATEGORIA_CASEROS = "Almuerzos"
CATEGORIA_ESPECIALES = "Especiales"


def _categoria_id(nombre: str):
    from apps.productos.models import Categoria

    cat, _ = Categoria.objects.get_or_create(
        nombre=nombre, defaults={"estado": Categoria.Estado.ACTIVA}
    )
    return cat.pk


def crear_producto_catalogo(*, nombre: str, precio, categoria: str = CATEGORIA_CASEROS):
    """Crea (o reutiliza) el producto del catálogo y devuelve su id.

    Devuelve ``None`` si el catálogo no está disponible (p. ej. en las pruebas,
    donde las tablas de negocio no existen): el menú sigue funcionando con el
    precio local del `ItemMenu`.
    """
    from decimal import Decimal

    from django.db import Error as ErrorBD

    from apps.productos.models import Producto

    nombre = (nombre or "").strip()
    precio = Decimal(str(precio or 0))
    try:
        # Savepoint: si el catálogo no está (p. ej. en pruebas) el error no
        # aborta la transacción que envuelve a `guardar_menu_dia`.
        with transaction.atomic():
            prod, creado = Producto.objects.get_or_create(
                nombre=nombre,
                categoria_id=_categoria_id(categoria),
                defaults={"precio": precio, "estado": Producto.Estado.ACTIVO},
            )
            if not creado and precio and prod.precio != precio:
                Producto.objects.filter(pk=prod.pk).update(precio=precio)
        return prod.pk
    except ErrorBD:
        logger.warning("Catálogo no disponible al enlazar el producto «%s»", nombre)
        return None


def sincronizar_precio_catalogo(*, producto_id, precio) -> None:
    """Deja el precio del producto igual que el del menú."""
    if not producto_id:
        return
    from decimal import Decimal

    from django.db import Error as ErrorBD

    from apps.productos.models import Producto

    try:
        with transaction.atomic():
            Producto.objects.filter(pk=producto_id).update(
                precio=Decimal(str(precio or 0))
            )
    except ErrorBD:
        logger.warning("Catálogo no disponible al sincronizar el producto %s", producto_id)


def precio_catalogo(*, producto_id):
    """Precio que tiene hoy el producto (para reflejar cambios hechos en Productos)."""
    if not producto_id:
        return None
    from django.db import Error as ErrorBD

    from apps.productos.models import Producto

    try:
        with transaction.atomic():
            return (
                Producto.objects.filter(pk=producto_id)
                .values_list("precio", flat=True)
                .first()
            )
    except ErrorBD:
        return None


# --------------------------------------------------------------------------- #
#  Ítems del menú de una franja (Menú 1, Menú 2, Sopa sola, Menú 3…)
# --------------------------------------------------------------------------- #
def items_menu(*, franja: Franja, solo_activos: bool = True,
               adicionales: bool | None = False) -> list[ItemMenu]:
    """Ítems de la franja. Por defecto sin los adicionales (no van en «Menú de
    hoy»); `adicionales=True` solo ellos, `None` todos."""
    qs = franja.items_menu.all()
    if solo_activos:
        qs = qs.filter(activo=True)
    if adicionales is not None:
        qs = qs.filter(adicional=adicionales)
    return list(qs.order_by("orden", "id"))


def refrescar_precios_desde_catalogo(*, franja: Franja) -> None:
    """Trae a los ítems el precio actual del producto del catálogo (por si lo
    cambiaron desde la pantalla de Productos)."""
    for item in franja.items_menu.all():
        p = precio_catalogo(producto_id=item.producto_id)
        if p is not None and p != item.precio:
            ItemMenu.objects.filter(pk=item.pk).update(precio=p)
            item.precio = p


@transaction.atomic
def crear_item_menu(*, franja: Franja, nombre: str, precio=0, opcional: bool = False,
                    categoria: str = CATEGORIA_CASEROS, producto_nombre: str | None = None) -> ItemMenu:
    from django.db.models import Max

    nombre = (nombre or "").strip()
    if not nombre:
        raise ValidationError("El ítem del menú necesita un nombre.")
    if franja.items_menu.filter(nombre__iexact=nombre).exists():
        raise ValidationError(f"Ya existe un ítem «{nombre}» en esta franja.")
    d = _decimal(precio, campo=nombre) or _decimal(0, campo=nombre) or 0
    orden = (franja.items_menu.aggregate(m=Max("orden"))["m"] or 0) + 1
    producto_id = crear_producto_catalogo(
        nombre=producto_nombre or nombre, precio=d, categoria=categoria
    )
    return ItemMenu.objects.create(
        franja=franja, nombre=nombre, precio=d or 0, opcional=opcional,
        orden=orden, producto_id=producto_id,
    )


@transaction.atomic
def agregar_producto_franja(*, franja: Franja, producto, lleva_salsas: bool = False,
                            lleva_sabores: bool = False, adicional: bool = False) -> ItemMenu:
    """Enlaza a una franja un producto que YA existe en Productos — no crea
    otro. Nombre y precio salen del producto. En franjas de tipo «imagen»
    (desayunos, comidas rápidas) es lo que se vende; en las de menú (almuerzo)
    entra como adicional («huevo», «porción de arroz»)."""
    from django.db.models import Max

    if franja.items_menu.filter(producto_id=producto.pk).exists():
        raise ValidationError(f"«{producto.nombre}» ya está en esta franja.")
    nombre = producto.nombre[:40]
    if franja.items_menu.filter(nombre__iexact=nombre).exists():
        raise ValidationError(f"Ya existe un ítem «{nombre}» en esta franja.")
    orden = (franja.items_menu.aggregate(m=Max("orden"))["m"] or 0) + 1
    return ItemMenu.objects.create(
        franja=franja, nombre=nombre, precio=producto.precio, producto_id=producto.pk,
        lleva_salsas=bool(lleva_salsas), lleva_sabores=bool(lleva_sabores), orden=orden,
        adicional=bool(adicional) or franja.es_menu,
    )


@transaction.atomic
def editar_item_menu(*, item: ItemMenu, nombre=None, precio=None, opcional=None,
                     activo=None, lleva_salsas=None, lleva_sabores=None,
                     producto=None, crear_producto_en=None) -> ItemMenu:
    """`producto`: enlaza el ítem a ese producto del catálogo y toma su precio
    (salvo que en el mismo guardado se haya escrito otro precio).
    `crear_producto_en`: nombre de categoría → crea un producto nuevo con el
    nombre y precio del ítem y lo enlaza."""
    precio_antes = item.precio
    if producto is not None and producto.pk != item.producto_id:
        item.producto_id = producto.pk
        if precio is None or _decimal(precio, campo=item.nombre) == precio_antes:
            precio = producto.precio
    if nombre is not None:
        nombre = nombre.strip()
        if not nombre:
            raise ValidationError("El ítem del menú necesita un nombre.")
        item.nombre = nombre
    if opcional is not None:
        item.opcional = bool(opcional)
    if activo is not None:
        item.activo = bool(activo)
    if lleva_salsas is not None:
        item.lleva_salsas = bool(lleva_salsas)
    if lleva_sabores is not None:
        item.lleva_sabores = bool(lleva_sabores)
    if precio is not None:
        d = _decimal(precio, campo=item.nombre) or 0
        item.precio = d
        sincronizar_precio_catalogo(producto_id=item.producto_id, precio=d)
    if crear_producto_en and not item.producto_id:
        item.producto_id = crear_producto_catalogo(
            nombre=item.nombre, precio=item.precio, categoria=crear_producto_en
        )
    item.save()
    return item


def quitar_item_menu(*, item: ItemMenu) -> None:
    """Quita el ítem de la franja. El producto sigue en Productos y los pedidos
    no cambian: guardan el producto, no el ítem."""
    item.delete()


# --------------------------------------------------------------------------- #
#  Sabores de una franja (helados): alta, disponible/agotado y baja
# --------------------------------------------------------------------------- #
def sabores_franja(*, franja: Franja) -> list[Sabor]:
    return list(franja.sabores.order_by("orden", "nombre"))


@transaction.atomic
def crear_sabor(*, franja: Franja, nombre: str) -> Sabor:
    from django.db.models import Max

    nombre = (nombre or "").strip()[:40]
    if not nombre:
        raise ValidationError("Escribe el nombre del sabor.")
    if franja.sabores.filter(nombre__iexact=nombre).exists():
        raise ValidationError(f"Ya existe el sabor «{nombre}» en esta franja.")
    orden = (franja.sabores.aggregate(m=Max("orden"))["m"] or 0) + 1
    return Sabor.objects.create(franja=franja, nombre=nombre, orden=orden)


@transaction.atomic
def editar_sabor(*, sabor: Sabor, nombre=None, disponible=None) -> Sabor:
    if nombre is not None:
        nombre = nombre.strip()[:40]
        if not nombre:
            raise ValidationError("El sabor necesita un nombre.")
        if sabor.franja.sabores.filter(nombre__iexact=nombre).exclude(pk=sabor.pk).exists():
            raise ValidationError(f"Ya existe el sabor «{nombre}» en esta franja.")
        sabor.nombre = nombre
    if disponible is not None:
        sabor.disponible = bool(disponible)
    sabor.save()
    return sabor


def eliminar_sabor(*, sabor: Sabor) -> None:
    """Los pedidos guardan el sabor como texto: borrarlo no toca el historial."""
    sabor.delete()


def _activar_producto_catalogo(producto_id) -> None:
    """Deja el producto activo y disponible (savepoint: en pruebas no hay catálogo)."""
    from django.db import Error as ErrorBD

    from apps.productos.models import Producto

    try:
        with transaction.atomic():
            Producto.objects.filter(pk=producto_id).exclude(
                estado=Producto.Estado.ACTIVO, disponible=True
            ).update(estado=Producto.Estado.ACTIVO, disponible=True)
    except ErrorBD:
        logger.warning("Catálogo no disponible al activar el producto %s", producto_id)


def _guardar_especiales(filas, previos=frozenset()) -> list[dict]:
    """`filas` = `[{"nombre","precio"[,"producto_id"]}]`. Crea/enlaza el producto
    en la categoría «Especiales» y devuelve la lista para el `MenuDia`.

    Un especial que no estaba (`previos`) se agregó hoy para venderlo: su producto
    queda activo y disponible aunque estuviera apagado en Productos (si no, no
    salía en el menú). Los que ya estaban conservan lo que se les haya puesto."""
    salida = []
    for fila in filas or []:
        nombre = (fila.get("nombre") or "").strip()
        if not nombre:
            continue
        d = _decimal(fila.get("precio"), campo=f"especial «{nombre}»") or 0
        pid = id_producto(fila.get("producto_id")) or crear_producto_catalogo(
            nombre=nombre, precio=d, categoria=CATEGORIA_ESPECIALES
        )
        if pid and pid not in previos:
            _activar_producto_catalogo(pid)
        if pid and d:
            sincronizar_precio_catalogo(producto_id=pid, precio=d)
        salida.append(
            {"nombre": nombre, "precio": float(d) if d else 0, "producto_id": pid}
        )
    return salida


@transaction.atomic
def guardar_menu_dia(*, fecha, franja: Franja, contenido: dict, especiales: list[dict],
                     precios: dict | None = None, meta: dict | None = None,
                     estado: str | None = None) -> MenuDia:
    """Crea o actualiza el `MenuDia` de esa fecha.

    - ``contenido``: ``{item_id: {"texto": str, "incluir": bool}}``. Un menú por campos
      trae además ``sopa``, ``proteina``, ``principio`` y ``acompanamientos``; su
      ``texto`` se arma con ellos (`texto_desde_campos`).
    - ``precios``:   ``{item_id: valor}`` → actualiza el `ItemMenu` **y** el producto.
    - ``especiales``: ``[{"nombre","precio"}]`` → crea/enlaza productos «Especiales».
    - ``meta``: ``{"hora_domicilios": time|None, "nota_dia": str}``.
    - ``estado``: opcional, fuerza publicar / agotado / borrador.
    """
    menu_dia, _ = MenuDia.objects.select_for_update().get_or_create(
        fecha=fecha, franja=franja
    )
    precios = precios or {}
    meta = meta or {}

    activos = list(franja.items_menu.filter(activo=True, adicional=False))

    # 1) Precios de los ítems: fuente de verdad = producto del catálogo.
    for item in activos:
        crudo = precios.get(item.pk, precios.get(str(item.pk)))
        if crudo in (None, ""):
            continue
        d = _decimal(crudo, campo=item.nombre) or 0
        if d != item.precio:
            item.precio = d
            item.save(update_fields=["precio"])
            sincronizar_precio_catalogo(producto_id=item.producto_id, precio=d)

    # 2) Contenido de cada ítem para hoy.
    limpio = {}
    for item in activos:
        datos = (contenido or {}).get(item.pk) or (contenido or {}).get(str(item.pk)) or {}
        if any(c in datos for c in CAMPOS_MENU):
            campos = {c: _limpiar_campo(datos.get(c)) for c in CAMPOS_MENU}
            limpio[str(item.pk)] = {
                "texto": texto_desde_campos(campos), "incluir": bool(datos.get("incluir")), **campos,
            }
            continue
        limpio[str(item.pk)] = {
            "texto": (datos.get("texto") or "").strip(),
            "incluir": bool(datos.get("incluir")),
        }
    menu_dia.contenido = limpio

    # 3) Especiales.
    previos = {e["producto_id"] for e in menu_dia.especiales_limpios if e.get("producto_id")}
    menu_dia.especiales = _guardar_especiales(especiales, previos)

    menu_dia.hora_domicilios = meta.get("hora_domicilios") or None
    menu_dia.nota_dia = (meta.get("nota_dia") or "").strip()

    if estado in MenuDia.Estado.values:
        if estado == MenuDia.Estado.PUBLICADO:
            _validar_publicable(menu_dia)
        menu_dia.estado = estado

    menu_dia.save()
    return menu_dia


def _validar_publicable(menu_dia: MenuDia) -> None:
    faltan = []
    incluidos = 0
    for item in menu_dia.franja.items_menu.filter(activo=True, adicional=False):
        hoy = menu_dia.contenido_item(item)
        if not hoy["incluir"]:
            continue
        incluidos += 1
        if not item.opcional and not hoy["texto"]:
            faltan.append(f"{item.nombre} (contenido de hoy)")
        if not item.precio or item.precio <= 0:
            faltan.append(f"{item.nombre} (precio)")
    # Hay días con solo especiales: basta con eso.
    if not incluidos and not menu_dia.especiales_limpios:
        faltan.append("marcar al menos un menú o agregar un especial")
    if menu_dia.especiales_limpios and any(
        not e.get("precio") for e in menu_dia.especiales_limpios
    ):
        faltan.append("el precio de los especiales")
    if faltan:
        raise ValidationError(
            "Para publicar falta completar: " + ", ".join(faltan) + "."
        )


def menu_dia_anterior(*, fecha, franja: Franja) -> MenuDia | None:
    """El último `MenuDia` de esa franja anterior a `fecha` (para «traer el de ayer»)."""
    return (
        MenuDia.objects.filter(franja=franja, fecha__lt=fecha)
        .order_by("-fecha")
        .first()
    )


def ajustar_franja_dia(*, fecha, franja: Franja, modo: str) -> None:
    """`modo`:
    - "auto"   → rige el horario normal de la franja (se borra el ajuste).
    - "abrir"  → la franja atiende ese día aunque no le toque.
    - "cerrar" → la franja NO atiende ese día aunque le toque.
    """
    if modo == "auto":
        AjusteFranjaDia.objects.filter(fecha=fecha, franja=franja).delete()
        return
    if modo not in ("abrir", "cerrar"):
        raise ValidationError(f"Modo de ajuste no válido: {modo!r}.")
    AjusteFranjaDia.objects.update_or_create(
        fecha=fecha, franja=franja, defaults={"abierta": modo == "abrir"},
    )


def cambiar_servicio_dia(*, fecha, franja: Franja, abrir: bool) -> None:
    """El interruptor de «hoy»: si lo pedido ya es lo normal de ese día se borra
    el ajuste, así mañana y los demás días siguen su horario sin dejar rastro."""
    if abrir == franja.aplica_fecha(fecha):
        ajustar_franja_dia(fecha=fecha, franja=franja, modo="auto")
    else:
        ajustar_franja_dia(fecha=fecha, franja=franja, modo="abrir" if abrir else "cerrar")


def servicio_dia(*, fecha, franjas) -> dict:
    """{franja_id: {"abierta", "a_mano"}}: si atiende ese día y si es por un
    ajuste de ese día en vez de por su horario normal."""
    ajustes = dict(
        AjusteFranjaDia.objects.filter(fecha=fecha, franja__in=franjas)
        .values_list("franja_id", "abierta")
    )
    return {
        f.pk: {
            "abierta": ajustes.get(f.pk, f.aplica_fecha(fecha)),
            "a_mano": f.pk in ajustes,
        }
        for f in franjas
    }


def modo_franja_dia(*, fecha, franja: Franja) -> str:
    ajuste = AjusteFranjaDia.objects.filter(fecha=fecha, franja=franja).first()
    if ajuste is None:
        return "auto"
    return "abrir" if ajuste.abierta else "cerrar"


# --------------------------------------------------------------------------- #
#  Fase 5 — métricas del bot (pantalla "Métricas de WhatsApp")
# --------------------------------------------------------------------------- #
def pedido_del_dia(*, cliente_id: int | None) -> Pedido | None:
    """Último pedido de hoy del cliente que no esté cancelado (o None)."""
    if not cliente_id:
        return None
    return (
        # USE_TZ=False: las fechas son hora local de Bogotá → date.today().
        Pedido.objects.filter(cliente_id=cliente_id, fecha__date=date.today())
        .exclude(estado=Pedido.Estado.CANCELADO)
        .order_by("-fecha")
        .first()
    )


def avisar_pedido_en_camino(*, pedido: Pedido) -> bool:
    """Le escribe al cliente que su pedido va en camino (al pasar a «Listo»).

    Solo para pedidos que llegaron por WhatsApp y si el bot está encendido; el
    número es el de la conversación de ese cliente. Nunca lanza excepción: un
    fallo aquí no debe afectar el cambio de estado del pedido. Devuelve True
    si encoló el mensaje."""
    if pedido.origen != Pedido.Origen.WHATSAPP or not bot_habilitado():
        return False
    try:
        # Quedó listo esperando el aviso del cliente: todavía no va en camino.
        if espera_aviso(pedido.observaciones):
            return False
        conversacion = (
            Conversacion.objects.filter(cliente_id=pedido.cliente_id)
            .order_by("-ultimo_mensaje_en")
            .first()
        )
        if conversacion is None:
            return False
        encolar_envio(numero=conversacion.numero, texto=respuestas.texto_pedido_en_camino(pedido))
        return True
    except Exception:  # noqa: BLE001
        logger.exception("No se pudo encolar el aviso «en camino» del pedido %s", pedido.pk)
        return False


def numero_whatsapp_cliente(cliente) -> str:
    """El número con el que el cliente ya escribió por WhatsApp; si no hay,
    su teléfono registrado (si parece un celular completo). Misma regla que
    los recordatorios de saldo."""
    conversacion = (
        Conversacion.objects.filter(cliente_id=cliente.pk)
        .order_by("-ultimo_mensaje_en").values_list("numero", flat=True).first()
    )
    if conversacion:
        return conversacion
    numero = normalizar_numero(cliente.telefono or "")
    return numero if len(numero) >= 12 else ""


def avisar_abono_registrado(*, cliente_id, valor) -> bool:
    """Se registró un abono a la cuenta del cliente: el bot le dice cuánto
    abonó y cuánto le queda. Nunca lanza excepción (el abono ya quedó
    guardado). True si encoló el mensaje."""
    if not bot_habilitado():
        return False
    try:
        cliente = Cliente.objects.filter(pk=cliente_id).first()
        numero = numero_whatsapp_cliente(cliente) if cliente else ""
        if not numero:
            return False
        encolar_envio(
            numero=numero,
            texto=respuestas.texto_abono_registrado(valor=valor, saldo=cliente.saldo_pendiente),
        )
        return True
    except Exception:  # noqa: BLE001
        logger.exception("No se pudo avisar el abono al cliente %s", cliente_id)
        return False


def pedidos_bot_por_cobrar(*, limite: int = 100) -> list[Pedido]:
    """Pedidos del bot con saldo pendiente (y cuyo faltante no se pasó a la
    cuenta del cliente), con su medio de pago acordado. Cada pedido trae
    anotados `pagado` y `saldo`, calculados en la base (sin N+1)."""
    from django.db.models import DecimalField, F, Value
    from django.db.models.functions import Coalesce

    from apps.pagos.models import MovimientoCuenta, Pago

    pasados_a_cuenta = MovimientoCuenta.objects.filter(
        tipo_movimiento=MovimientoCuenta.TipoMovimiento.CARGO, pedido__isnull=False
    ).values("pedido_id")
    dinero = DecimalField(max_digits=12, decimal_places=2)
    return list(
        Pedido.objects.filter(origen=Pedido.Origen.WHATSAPP)
        .exclude(estado=Pedido.Estado.CANCELADO)
        .exclude(pk__in=pasados_a_cuenta)
        .select_related("cliente", "metodo_pago")
        .annotate(pagado=Coalesce(
            Sum("pagos__valor", filter=Q(pagos__tipo=Pago.Tipo.PAGO_PEDIDO)),
            Value(Decimal("0")), output_field=dinero,
        ))
        .annotate(saldo=F("total") - F("pagado"))
        .filter(saldo__gt=0)
        .order_by("-fecha")[:limite]
    )


def pedidos_bot_por_medio_pago(*, desde, hasta) -> list[dict]:
    """Pedidos del bot entre `desde` y `hasta` agrupados por medio de pago
    acordado: `[{"metodo": "Nequi", "cantidad": 3, "valor": Decimal}, ...]`."""
    filas = (
        Pedido.objects.filter(
            origen=Pedido.Origen.WHATSAPP, fecha__date__gte=desde, fecha__date__lte=hasta,
        )
        .exclude(estado=Pedido.Estado.CANCELADO)
        .values("metodo_pago__nombre")
        .annotate(cantidad=Count("id"), valor=Sum("total"))
        .order_by("-valor")
    )
    return [
        {
            "metodo": f["metodo_pago__nombre"] or "Sin definir",
            "cantidad": f["cantidad"],
            "valor": f["valor"] or Decimal("0"),
        }
        for f in filas
    ]


def metricas_periodo(*, desde, hasta) -> dict:
    """Números del bot entre `desde` y `hasta` (fechas, ambos extremos incluidos)."""
    pedidos = Pedido.objects.filter(
        origen=Pedido.Origen.WHATSAPP, fecha__date__gte=desde, fecha__date__lte=hasta,
    ).exclude(estado=Pedido.Estado.CANCELADO)
    valor_pedidos = pedidos.aggregate(s=Sum("total"))["s"] or Decimal("0")

    llamadas = LlamadaIA.objects.filter(creado_en__date__gte=desde, creado_en__date__lte=hasta)
    resumen_ia = llamadas.aggregate(
        total=Count("id"),
        fallidas=Count("id", filter=Q(exito=False)),
        tokens_entrada=Sum("tokens_entrada"),
        tokens_salida=Sum("tokens_salida"),
    )
    tokens_entrada = resumen_ia["tokens_entrada"] or 0
    tokens_salida = resumen_ia["tokens_salida"] or 0
    # Cada llamada con el precio de su modelo: en un mes puede haber dos.
    costo_estimado = sum(
        (
            ia.costo_estimado(modelo=f["modelo"], entrada=f["entrada"] or 0, salida=f["salida"] or 0)
            for f in llamadas.order_by().values("modelo").annotate(
                entrada=Sum("tokens_entrada"), salida=Sum("tokens_salida"),
            )
        ),
        Decimal("0"),
    )

    pagos = PagoReportado.objects.filter(creado_en__date__gte=desde, creado_en__date__lte=hasta)
    resumen_pagos = pagos.aggregate(
        total=Count("id"),
        pendientes=Count("id", filter=Q(estado=PagoReportado.Estado.PENDIENTE)),
        verificados=Count("id", filter=Q(estado=PagoReportado.Estado.VERIFICADO)),
        rechazados=Count("id", filter=Q(estado=PagoReportado.Estado.RECHAZADO)),
    )

    return {
        "pedidos_total": pedidos.count(),
        "pedidos_valor": valor_pedidos,
        "conversaciones_espera_humano": Conversacion.objects.filter(
            estado=Conversacion.Estado.ESPERA_HUMANO
        ).count(),
        "ia_llamadas": resumen_ia["total"] or 0,
        "ia_fallidas": resumen_ia["fallidas"] or 0,
        "ia_tokens_entrada": tokens_entrada,
        "ia_tokens_salida": tokens_salida,
        "ia_costo_estimado_usd": costo_estimado,
        "pagos_reportados_total": resumen_pagos["total"] or 0,
        "pagos_reportados_pendientes": resumen_pagos["pendientes"] or 0,
        "pagos_reportados_verificados": resumen_pagos["verificados"] or 0,
        "pagos_reportados_rechazados": resumen_pagos["rechazados"] or 0,
    }
