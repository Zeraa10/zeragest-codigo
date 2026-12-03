"""Prueba de sistema de ZeraGest contra la base de datos de DESARROLLO.

Recorre la app completa como lo haría una persona (por HTTP con el Client de
Django) y comprueba las reglas de negocio con los servicios:

  auth y permisos por rol · usuarios · productos/categorías · clientes ·
  pedidos (formset, estados, cancelación) · pagos, cuenta acumulada y abonos ·
  métodos de pago · gastos · notificaciones · reportes + Excel · dashboard ·
  preferencias (idioma/tema/moneda) · WhatsApp: franjas, menú de hoy,
  webhook firmado, bot (saludo, menú, pedido con IA simulada, pago reportado,
  traspaso a humano), panel de conversaciones y cola de envíos.

Todo lo que crea lleva el prefijo ZZTEST y se BORRA al final (bloque
`finally`), en orden de claves foráneas. Antes y después compara:
  - el número de filas de cada tabla (debe quedar igual), y
  - una huella md5 de las filas que ya existían (no se debe modificar nada real).

Nada sale a internet: WAHA (envío de WhatsApp) y la IA se sustituyen por
funciones falsas.

Uso (con el venv activo):   python testeo/sistema.py
"""
import hashlib
import hmac
import io
import json
import re
import traceback
import zipfile
from datetime import date, timedelta
from decimal import Decimal
from unittest import mock

import _entorno  # noqa: F401  (configura Django)

from django.apps import apps
from django.contrib.sessions.models import Session
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.models import Sum
from django.test import Client, override_settings

from apps.clientes.models import Cliente
from apps.gastos.models import CategoriaGasto, Gasto
from apps.gastos.services import crear_categoria_gasto
from apps.notificaciones.models import Notificacion
from apps.pagos.models import MetodoPago, MovimientoCuenta, Pago
from apps.pagos.services import registrar_abono_cuenta, registrar_pago_pedido, registrar_saldo_inicial
from apps.pedidos.models import DetallePedido, Pedido
from apps.pedidos.services import cambiar_estado, crear_pedido, saldo_pedido
from apps.productos.models import Categoria, Producto
from apps.reportes import services as rep
from apps.usuarios.models import Usuario
from apps.usuarios import services as usr
from apps.whatsapp.models import MensajeWhatsApp
from apps.whatsapp_bot import ia as wa_ia
from apps.whatsapp_bot import services as bot
from apps.whatsapp_bot.models import (
    BorradorPedido,
    Conversacion,
    Envio,
    EventoWhatsApp,
    Franja,
    ItemMenu,
    LlamadaIA,
    MenuDia,
    PagoReportado,
)

P = "ZZTEST"
CLAVE = "Zz-Prueba-2026!x"
HOY = date.today()
NUM_WA = "573009990001"          # número ficticio del cliente de WhatsApp
NUM_WA_2 = "573009990002"        # segundo número (traspaso a humano)
HMAC_KEY = "clave-hmac-de-prueba"
WAHA_PRUEBA = {
    "ENABLED": True,
    "BASE_URL": "https://waha.invalido.test",
    "API_KEY": "x",
    "SESSION": "default",
    "WEBHOOK_HMAC_KEY": HMAC_KEY,
    "PUBLIC_BASE_URL": "",
    "MAX_INTENTOS_ENVIO": 5,
    "NOMBRE_NEGOCIO": "ZeraGest Test",
    "UMBRAL_BAJA_CONFIANZA": 2,
    "VERIFY_SIGNATURE": True,
}

# --------------------------------------------------------------------------- #
#  Resultados
# --------------------------------------------------------------------------- #
RESULTADOS = []      # (seccion, nombre, ok, detalle)
ADVERTENCIAS = []    # hallazgos que no son fallos de la prueba
SECCION = ["-"]


def seccion(nombre):
    SECCION[0] = nombre
    print(f"\n== {nombre}")


def chk(nombre, cond, detalle=""):
    ok = bool(cond)
    RESULTADOS.append((SECCION[0], nombre, ok, detalle))
    print(f"  {'✔' if ok else '✘'} {nombre}" + ("" if ok or not detalle else f"  → {detalle}"))
    return ok


def advertir(texto):
    ADVERTENCIAS.append(texto)
    print(f"  ⚠ {texto}")


def lanza(fn, *a, **kw):
    """True si la llamada lanza ValidationError (regla de negocio aplicada)."""
    try:
        fn(*a, **kw)
    except ValidationError:
        return True
    return False


def errores_form(resp):
    """Errores de los formularios/formsets del contexto (para diagnosticar)."""
    ctx = getattr(resp, "context", None)
    if not ctx:
        return f"HTTP {resp.status_code}"
    salida = []
    for clave in ("form", "cabecera", "formset"):
        obj = ctx.get(clave)
        if obj is None:
            continue
        errs = getattr(obj, "errors", None)
        if errs:
            salida.append(f"{clave}: {errs}")
        no_campo = getattr(obj, "non_form_errors", lambda: None)()
        if no_campo:
            salida.append(f"{clave} (formset): {no_campo}")
    return f"HTTP {resp.status_code} " + " | ".join(salida)


def mensajes(resp):
    """Textos de django.contrib.messages de la respuesta (si los hay)."""
    ctx = getattr(resp, "context", None)
    if not ctx:
        return []
    try:
        return [str(m) for m in ctx.get("messages", [])]
    except Exception:  # noqa: BLE001
        return []


# --------------------------------------------------------------------------- #
#  Huella de la BD (para demostrar que no se tocó nada real)
# --------------------------------------------------------------------------- #
ORDEN_BORRADO = [
    "pagos_saldo_a_favor",
    # registros de inicio de sesión de django-axes (logins de los usuarios ZZTEST)
    "axes_accesslog", "axes_accessfailurelog", "axes_accessattempt",
    # soporte del bot
    "whatsapp_bot_sabor", "whatsapp_bot_pago_reportado", "whatsapp_bot_llamada_ia", "whatsapp_bot_borrador",
    "whatsapp_bot_envio", "whatsapp_bot_evento", "whatsapp_bot_menu_dia",
    "whatsapp_bot_ajuste_franja_dia", "whatsapp_bot_item_menu", "whatsapp_bot_franja",
    "whatsapp_bot_conversacion",
    # negocio (hijos antes que padres)
    "notificacion", "mensaje_whatsapp", "movimiento_cuenta", "pago", "detalle_pedido",
    "pedido", "gasto_porcion", "gasto", "categoria_gasto", "producto", "categoria", "cliente", "metodo_pago",
    # auth
    "django_admin_log", "usuarios_usuario",
]


def _modelos_por_tabla():
    return {m._meta.db_table: m for m in apps.get_models()}


def _pk_col(modelo):
    return modelo._meta.pk.column


def foto_bd():
    """{tabla: (max_pk, md5 de las filas)} para las tablas con pk numérica."""
    foto = {}
    with connection.cursor() as cur:
        for tabla, modelo in _modelos_por_tabla().items():
            if not modelo._meta.pk.get_internal_type().endswith("AutoField"):
                continue
            pk = _pk_col(modelo)
            cur.execute(f'SELECT COALESCE(MAX("{pk}"), 0) FROM "{tabla}"')
            maximo = cur.fetchone()[0]
            foto[tabla] = (maximo, huella(tabla, pk, maximo))
    return foto


def huella(tabla, pk, maximo):
    with connection.cursor() as cur:
        cur.execute(
            f'SELECT md5(COALESCE(string_agg(t::text, \'|\' ORDER BY t."{pk}"), \'\')) '
            f'FROM "{tabla}" t WHERE t."{pk}" <= %s',
            [maximo],
        )
        return cur.fetchone()[0]


def limpiar(foto, sesiones_antes):
    """Borra TODO lo creado después de la foto (pk > máximo previo), en orden
    de FK, con el ORM. Devuelve {tabla: filas borradas}."""
    por_tabla = _modelos_por_tabla()
    borrado = {}
    # M2M de usuarios creados (grupos/permisos): normalmente vacío.
    tope_usr = foto["usuarios_usuario"][0]
    Usuario.groups.through.objects.filter(usuario_id__gt=tope_usr).delete()
    Usuario.user_permissions.through.objects.filter(usuario_id__gt=tope_usr).delete()
    for tabla in ORDEN_BORRADO:
        modelo = por_tabla.get(tabla)
        if modelo is None or tabla not in foto:
            continue
        maximo = foto[tabla][0]
        qs = modelo._base_manager.filter(pk__gt=maximo)
        n = qs.count()
        if n:
            qs.delete()
            borrado[tabla] = n
    nuevas = Session.objects.exclude(session_key__in=sesiones_antes)
    n = nuevas.count()
    if n:
        nuevas.delete()
        borrado["django_session"] = n
    return borrado


# --------------------------------------------------------------------------- #
#  Utilidades HTTP
# --------------------------------------------------------------------------- #
def cliente_http(usuario):
    c = Client()
    c.force_login(usuario)
    return c


def formset_pedido(lineas, extra_vacias=1):
    datos = {}
    total = len(lineas) + extra_vacias
    datos.update({
        "form-TOTAL_FORMS": str(total),
        "form-INITIAL_FORMS": "0",
        "form-MIN_NUM_FORMS": "0",
        "form-MAX_NUM_FORMS": "1000",
    })
    for i, (producto_id, cantidad, obs) in enumerate(lineas):
        datos[f"form-{i}-producto"] = str(producto_id)
        datos[f"form-{i}-cantidad"] = str(cantidad)
        datos[f"form-{i}-observaciones"] = obs
    for i in range(len(lineas), total):
        datos[f"form-{i}-producto"] = ""
        datos[f"form-{i}-cantidad"] = ""
        datos[f"form-{i}-observaciones"] = ""
    return datos


def invariante_cuenta(cliente):
    """saldo == Σcargos − Σabonos == último saldo_resultante, y la cadena de
    saldo_resultante es coherente movimiento a movimiento."""
    cliente.refresh_from_db()
    movs = list(MovimientoCuenta.objects.filter(cliente=cliente).order_by("id"))
    saldo = Decimal("0")
    cadena_ok = True
    for m in movs:
        saldo += m.valor if m.tipo_movimiento == "cargo" else -m.valor
        if m.saldo_resultante != saldo:
            cadena_ok = False
    ultimo = movs[-1].saldo_resultante if movs else Decimal("0")
    return cadena_ok and saldo == cliente.saldo_pendiente == ultimo, (
        f"saldo={cliente.saldo_pendiente} Σ={saldo} último={ultimo} cadena_ok={cadena_ok}"
    )


# --------------------------------------------------------------------------- #
#  Estado compartido entre secciones
# --------------------------------------------------------------------------- #
S = {}


# =========================================================================== #
#  1. Usuarios, autenticación y permisos
# =========================================================================== #
def prueba_usuarios_y_auth():
    seccion("1. Autenticación, usuarios y permisos por rol")
    admin = Usuario.objects.create_user(
        username=f"{P.lower()}_admin", password=CLAVE, rol=Usuario.Rol.ADMINISTRADOR,
        is_staff=True,
    )
    S["admin"] = admin

    anon = Client()
    r = anon.get("/ingresar/")
    chk("Página de login responde 200", r.status_code == 200, r.status_code)
    r = anon.get("/pedidos/")
    chk("Anónimo en /pedidos/ → redirige al login", r.status_code == 302 and "/ingresar/" in r["Location"])
    r = anon.post("/ingresar/", {"username": admin.username, "password": "incorrecta"})
    chk("Login con clave incorrecta NO inicia sesión", r.status_code == 200 and "_auth_user_id" not in anon.session)
    r = anon.post("/ingresar/", {"username": admin.username, "password": CLAVE})
    chk("Login correcto redirige al panel", r.status_code == 302 and r["Location"] in ("/", "/?"), r.get("Location"))
    r = anon.get("/")
    chk("Dashboard responde 200 con sesión", r.status_code == 200, r.status_code)
    r = anon.post("/salir/")
    chk("Logout (POST) cierra la sesión", r.status_code == 302 and anon.get("/").status_code == 302)
    for url in ("/cuenta/recuperar/", ):
        chk(f"Recuperar contraseña {url} → 200", Client().get(url).status_code == 200)

    ca = cliente_http(admin)
    S["ca"] = ca
    chk("Cambiar mi contraseña (GET) → 200", ca.get("/cuenta/clave/").status_code == 200)

    # Alta de usuarios por la interfaz (encargado) y por servicio (cocinero).
    r = ca.post("/usuarios/nuevo/", {
        "username": f"{P.lower()}_encargado", "first_name": "Enca", "last_name": "Test",
        "email": "", "telefono": "", "rol": Usuario.Rol.ENCARGADO_PEDIDOS,
        "password1": CLAVE, "password2": CLAVE,
    })
    enc = Usuario.objects.filter(username=f"{P.lower()}_encargado").first()
    chk("Crear usuario encargado por la interfaz", r.status_code == 302 and enc is not None, r.status_code)
    S["enc"] = enc
    r = ca.post("/usuarios/nuevo/", {
        "username": f"{P.lower()}_debil", "rol": Usuario.Rol.COCINERO,
        "password1": "123", "password2": "123",
    })
    chk("Contraseña débil rechazada (validadores)", not Usuario.objects.filter(username=f"{P.lower()}_debil").exists())
    chk("Usuario duplicado rechazado", lanza(usr.crear_usuario, username=enc.username.upper(), password=CLAVE, rol="COCINERO"))

    coc = usr.crear_usuario(username=f"{P.lower()}_cocinero", password=CLAVE, rol=Usuario.Rol.COCINERO)
    S["coc"] = coc
    r = ca.post(f"/usuarios/{coc.pk}/editar/", {
        "username": coc.username, "first_name": "Coci", "last_name": "Nero", "email": "c@x.test",
        "telefono": "3001234567", "rol": Usuario.Rol.COCINERO,
    })
    coc.refresh_from_db()
    chk("Editar usuario por la interfaz", coc.first_name == "Coci", r.status_code)
    r = ca.post(f"/usuarios/{coc.pk}/clave/", {"password1": CLAVE + "b", "password2": CLAVE + "b"})
    coc.refresh_from_db()
    chk("Restablecer contraseña de otro usuario", coc.check_password(CLAVE + "b"))
    ca.post(f"/usuarios/{coc.pk}/desactivar/")
    coc.refresh_from_db()
    chk("Desactivar usuario", coc.is_active is False)
    # Por el formulario real (no Client().login): django-axes necesita el
    # request para contar el intento. Luego se limpia ese intento fallido.
    c_inactivo = Client()
    c_inactivo.post("/ingresar/", {"username": coc.username, "password": CLAVE + "b"})
    chk("Usuario inactivo no puede iniciar sesión", "_auth_user_id" not in c_inactivo.session)
    from axes.utils import reset as axes_reset
    axes_reset(username=coc.username)
    ca.post(f"/usuarios/{coc.pk}/reactivar/")
    coc.refresh_from_db()
    chk("Reactivar usuario", coc.is_active is True)
    chk("No puedes desactivarte a ti mismo", lanza(usr.desactivar_usuario, usuario=admin, editor=admin))

    S["ce"] = cliente_http(enc)
    S["cc"] = cliente_http(coc)

    # Matriz de permisos: (url, admin, encargado, cocinero)
    matriz = [
        ("/", 200, 200, 200),
        ("/configuracion/", 200, 200, 200),
        ("/pedidos/", 200, 200, 200),
        ("/pedidos/nuevo/", 200, 200, 403),
        ("/clientes/", 200, 200, 403),
        ("/productos/", 200, 200, 403),
        ("/pagos/", 200, 200, 403),
        ("/pagos/registrar/", 200, 200, 403),
        ("/pagos/metodos/", 200, 403, 403),
        ("/gastos/", 200, 200, 403),
        ("/gastos/categorias/", 200, 403, 403),
        ("/reportes/", 200, 403, 403),
        ("/reportes/exportar/", 200, 403, 403),
        ("/usuarios/", 200, 403, 403),
        ("/whatsapp/", 200, 200, 403),
        ("/notificaciones/", 200, 200, 200),
        ("/preferencias/", 200, 200, 200),
    ]
    fallos = []
    for url, *esperado in matriz:
        for rol, c, esp in zip(("admin", "encargado", "cocinero"), (S["ca"], S["ce"], S["cc"]), esperado):
            got = c.get(url).status_code
            if got != esp:
                fallos.append(f"{rol} {url}: {got}≠{esp}")
    chk(f"Matriz de permisos ({len(matriz) * 3} combinaciones rol×ruta)", not fallos, "; ".join(fallos))


# =========================================================================== #
#  2. Productos y categorías
# =========================================================================== #
def prueba_productos():
    seccion("2. Productos y categorías")
    ca, ce = S["ca"], S["ce"]
    r = ce.post("/productos/categorias/nueva/", {"nombre": f"{P} Platos", "descripcion": "prueba"})
    cat = Categoria.objects.filter(nombre=f"{P} Platos").first()
    chk("Crear categoría (encargado)", cat is not None, r.status_code)
    ce.post("/productos/categorias/nueva/", {"nombre": f"{P} platos", "descripcion": ""})
    chk("Categoría duplicada (mayúsculas) rechazada",
        Categoria.objects.filter(nombre__iexact=f"{P} Platos").count() == 1)
    S["cat"] = cat

    datos = {"categoria": cat.pk, "nombre": f"{P} Bandeja", "precio": "15000", "disponible": "on", "descripcion": ""}
    ce.post("/productos/nuevo/", datos)
    p1 = Producto.objects.filter(nombre=f"{P} Bandeja").first()
    chk("Crear producto por la interfaz", p1 is not None and p1.precio == Decimal("15000"))
    ce.post("/productos/nuevo/", {**datos, "nombre": f"{P} Jugo", "precio": "4500"})
    p2 = Producto.objects.filter(nombre=f"{P} Jugo").first()
    ce.post("/productos/nuevo/", {**datos, "nombre": f"{P} Agotado", "precio": "1000"})
    p3 = Producto.objects.filter(nombre=f"{P} Agotado").first()
    chk("Crear 3 productos", all([p1, p2, p3]))
    r = ce.post("/productos/nuevo/", {**datos, "nombre": f"{P} Negativo", "precio": "-5"})
    chk("Precio negativo rechazado", not Producto.objects.filter(nombre=f"{P} Negativo").exists())

    ce.post(f"/productos/{p1.pk}/editar/", {**datos, "precio": "16000"})
    p1.refresh_from_db()
    chk("Editar precio del producto", p1.precio == Decimal("16000"))
    ce.post(f"/productos/{p3.pk}/disponibilidad/")
    p3.refresh_from_db()
    chk("Alternar disponibilidad (queda no disponible)", p3.disponible is False)
    r = ce.post(f"/productos/{p2.pk}/desactivar/")
    chk("Encargado NO puede desactivar producto (403)", r.status_code == 403)
    ca.post(f"/productos/{p2.pk}/desactivar/")
    p2.refresh_from_db()
    chk("Admin desactiva producto", p2.estado == Producto.Estado.INACTIVO)
    ce.post(f"/productos/{p2.pk}/reactivar/")
    p2.refresh_from_db()
    chk("Reactivar producto lo deja activo Y disponible para vender",
        p2.estado == Producto.Estado.ACTIVO and p2.disponible is True)
    for url in ("/productos/", f"/productos/{p1.pk}/", "/productos/categorias/",
                f"/productos/categorias/{cat.pk}/editar/", "/productos/?q=ZZTEST"):
        chk(f"GET {url} → 200", ce.get(url).status_code == 200)
    S.update(p1=p1, p2=p2, p3=p3)


# =========================================================================== #
#  3. Clientes
# =========================================================================== #
def prueba_clientes():
    seccion("3. Clientes")
    ca, ce = S["ca"], S["ce"]
    ce.post("/clientes/nuevo/", {"nombre_o_referencia": f"{P} Apto 101", "telefono": "3001112233",
                                  "cuenta_acumulada_activa": "on", "observaciones": ""})
    cli = Cliente.objects.filter(nombre_o_referencia=f"{P} Apto 101").first()
    chk("Crear cliente con cuenta acumulada", cli is not None and cli.cuenta_acumulada_activa)
    ce.post("/clientes/nuevo/", {"nombre_o_referencia": f"{P} Mostrador", "telefono": "", "observaciones": ""})
    cli2 = Cliente.objects.filter(nombre_o_referencia=f"{P} Mostrador").first()
    chk("Crear cliente sin cuenta", cli2 is not None and not cli2.cuenta_acumulada_activa)
    ce.post(f"/clientes/{cli2.pk}/editar/", {"nombre_o_referencia": f"{P} Mostrador", "telefono": "3015550000", "observaciones": "editado"})
    cli2.refresh_from_db()
    chk("Editar cliente", cli2.observaciones == "editado")
    chk("Código de cliente (propiedad)", bool(cli.codigo), cli.codigo)
    r = ce.post(f"/clientes/{cli2.pk}/desactivar/")
    chk("Encargado NO puede desactivar cliente (403)", r.status_code == 403)
    ca.post(f"/clientes/{cli2.pk}/desactivar/")
    cli2.refresh_from_db()
    chk("Admin desactiva cliente", cli2.estado == Cliente.Estado.INACTIVO)
    S.update(cli=cli, cli2=cli2)
    for url in ("/clientes/", "/clientes/?ver=saldo", "/clientes/?ver=todos", f"/clientes/{cli.pk}/",
                f"/clientes/{cli.pk}/editar/", "/clientes/?q=ZZTEST"):
        chk(f"GET {url} → 200", ce.get(url).status_code == 200)


# =========================================================================== #
#  4. Pedidos
# =========================================================================== #
def prueba_pedidos():
    seccion("4. Pedidos")
    ce, cc, ca = S["ce"], S["cc"], S["ca"]
    p1, p2, p3, cli, cli2 = S["p1"], S["p2"], S["p3"], S["cli"], S["cli2"]
    notif_antes = Notificacion.objects.filter(usuario=S["admin"]).count()

    datos = {"cliente": cli.pk, "origen": "presencial", "observaciones": f"{P} pedido 1"}
    datos.update(formset_pedido([(p1.pk, 2, ""), (p2.pk, 1, ""), (p1.pk, 1, "")]))
    r = ce.post("/pedidos/nuevo/", datos)
    ped = Pedido.objects.filter(observaciones=f"{P} pedido 1").first()
    chk("Crear pedido por formset (3 líneas)", r.status_code == 302 and ped is not None, errores_form(r))
    if not ped:
        return
    detalles = list(DetallePedido.objects.filter(pedido=ped))
    chk("Líneas del mismo producto se agrupan (2 líneas finales)", len(detalles) == 2, len(detalles))
    chk("subtotal = cantidad × precio_unitario en cada línea",
        all(d.subtotal == d.cantidad * d.precio_unitario for d in detalles))
    esperado = 3 * Decimal("16000") + Decimal("4500")
    chk(f"total = Σ subtotales = {esperado}", ped.total == sum(d.subtotal for d in detalles) == esperado, ped.total)
    chk("Pedido registra el usuario que lo tomó", ped.usuario_id == S["enc"].pk)
    notif_despues = Notificacion.objects.filter(usuario=S["admin"]).count()
    chk("Nuevo pedido notifica al administrador", notif_despues > notif_antes, f"{notif_antes}→{notif_despues}")
    chk("Quien toma el pedido no se notifica a sí mismo",
        not Notificacion.objects.filter(usuario=S["enc"], pedido=ped, tipo="nuevo_pedido").exists())
    chk("Nuevo pedido notifica al cocinero",
        Notificacion.objects.filter(usuario=S["coc"], pedido=ped, tipo="nuevo_pedido").exists())

    # Validaciones
    chk("Producto no disponible → rechazado",
        lanza(crear_pedido, cliente=cli, items=[{"producto_id": p3.pk, "cantidad": 1}]))
    chk("Cliente inactivo → rechazado",
        lanza(crear_pedido, cliente=cli2, items=[{"producto_id": p1.pk, "cantidad": 1}]))
    chk("Cantidad 0 → rechazada",
        lanza(crear_pedido, cliente=cli, items=[{"producto_id": p1.pk, "cantidad": 0}]))
    chk("Pedido sin productos → rechazado", lanza(crear_pedido, cliente=cli, items=[]))
    n = Pedido.objects.filter(cliente=cli).count()
    ce.post("/pedidos/nuevo/", {"cliente": cli.pk, "origen": "presencial", "observaciones": "", **formset_pedido([])})
    chk("Formulario sin líneas no crea pedido", Pedido.objects.filter(cliente=cli).count() == n)

    # Estados
    chk("Salto de estado recibido→listo rechazado", lanza(cambiar_estado, ped, Pedido.Estado.LISTO))
    cc.post(f"/pedidos/{ped.pk}/avanzar/")
    ped.refresh_from_db()
    chk("Cocinero avanza a «en preparación»", ped.estado == Pedido.Estado.EN_PREPARACION, ped.estado)
    r = cc.post(f"/pedidos/{ped.pk}/avanzar/", {"next": f"/pedidos/?sel={ped.pk}"})
    ped.refresh_from_db()
    chk("Avanzar con next seguro → vuelve a la lista", ped.estado == Pedido.Estado.LISTO and r["Location"].startswith("/pedidos/?sel="))
    r = cc.post(f"/pedidos/{ped.pk}/avanzar/", {"next": "https://malicioso.example/"})
    ped.refresh_from_db()
    chk("next externo ignorado (sin open redirect)", "malicioso" not in r["Location"])
    chk("Llega a «entregado»", ped.estado == Pedido.Estado.ENTREGADO, ped.estado)
    chk("Entregado no se puede cancelar", lanza(cambiar_estado, ped, Pedido.Estado.CANCELADO))
    for url in (f"/pedidos/{ped.pk}/", f"/pedidos/{ped.pk}/?panel=1", "/pedidos/?estado=entregado",
                "/pedidos/?origen=presencial", f"/pedidos/?q={cli.nombre_o_referencia}"):
        chk(f"GET {url} → 200", ce.get(url).status_code == 200)
    S["ped"] = ped

    # Pedido para cancelar: encargado no puede, admin sí.
    ped_c = crear_pedido(cliente=cli, usuario=S["enc"], items=[{"producto_id": p2.pk, "cantidad": 2}], observaciones=f"{P} cancelar")
    r = ce.post(f"/pedidos/{ped_c.pk}/cancelar/")
    chk("Encargado NO puede cancelar (403)", r.status_code == 403)
    ca.post(f"/pedidos/{ped_c.pk}/cancelar/")
    ped_c.refresh_from_db()
    chk("Admin cancela pedido", ped_c.estado == Pedido.Estado.CANCELADO)
    chk("Cancelado no admite más cambios", lanza(cambiar_estado, ped_c, Pedido.Estado.EN_PREPARACION))
    chk("Pago a pedido cancelado rechazado",
        lanza(registrar_pago_pedido, pedido=ped_c, metodo_pago=MetodoPago.objects.filter(estado="activo").first(), valor=Decimal("100")))
    chk("Pedido cancelado conserva total e historial", ped_c.total == Decimal("9000") and DetallePedido.objects.filter(pedido=ped_c).exists())


# =========================================================================== #
#  5. Pagos, cuenta acumulada y métodos
# =========================================================================== #
def prueba_pagos():
    seccion("5. Pagos, cuenta acumulada y métodos de pago")
    ca, ce = S["ca"], S["ce"]
    cli, ped = S["cli"], S["ped"]

    r = ce.post("/pagos/metodos/crear/", {"nombre": f"{P} Nequi"})
    chk("Encargado NO crea métodos de pago (403)", r.status_code == 403)
    ca.post("/pagos/metodos/crear/", {"nombre": f"{P} Nequi"})
    met = MetodoPago.objects.filter(nombre=f"{P} Nequi").first()
    chk("Admin crea método de pago", met is not None)
    ca.post("/pagos/metodos/crear/", {"nombre": f"{P} NEQUI"})
    chk("Método duplicado rechazado", MetodoPago.objects.filter(nombre__iexact=f"{P} Nequi").count() == 1)
    ca.post(f"/pagos/metodos/{met.pk}/alternar/")
    met.refresh_from_db()
    chk("Desactivar método", met.estado == MetodoPago.Estado.INACTIVO)
    ca.post(f"/pagos/metodos/{met.pk}/alternar/")
    met.refresh_from_db()
    chk("Reactivar método", met.estado == MetodoPago.Estado.ACTIVO)
    S["met"] = met

    total = ped.total  # 52500
    ce.post(f"/pedidos/{ped.pk}/pagar/", {"metodo_pago": met.pk, "valor": "12345", "observaciones": ""})
    chk("Pago parcial $12.345 desde el detalle del pedido", saldo_pedido(ped) == total - Decimal("12345"), saldo_pedido(ped))
    ce.post(f"/pedidos/{ped.pk}/pagar/", {"metodo_pago": met.pk, "valor": str(total), "observaciones": ""})
    chk("Sobrepago rechazado", saldo_pedido(ped) == total - Decimal("12345"))
    chk("Pago de valor 0 rechazado", lanza(registrar_pago_pedido, pedido=ped, metodo_pago=met, valor=Decimal("0")))

    faltante = saldo_pedido(ped)
    ce.post(f"/pedidos/{ped.pk}/pasar-a-cuenta/")
    cli.refresh_from_db()
    chk(f"Faltante (${faltante}) pasa a la cuenta del cliente", cli.saldo_pendiente == faltante, cli.saldo_pendiente)
    ce.post(f"/pedidos/{ped.pk}/pasar-a-cuenta/")
    cli.refresh_from_db()
    chk("No se puede pasar a cuenta dos veces", cli.saldo_pendiente == faltante)
    chk("Tras pasar a cuenta, pago_pedido rechazado (debe ser abono)",
        lanza(registrar_pago_pedido, pedido=ped, metodo_pago=met, valor=Decimal("100")))

    ce.post("/pagos/registrar/", {"tipo": "abono_cuenta", "cliente": cli.pk, "pedido": "",
                                  "metodo_pago": met.pk, "valor": "10000", "observaciones": f"{P} abono"})
    cli.refresh_from_db()
    chk("Abono a cuenta $10.000 por /pagos/registrar/", cli.saldo_pendiente == faltante - Decimal("10000"), cli.saldo_pendiente)
    abono = Pago.objects.filter(observaciones=f"{P} abono").first()
    chk("abono_cuenta queda SIN pedido", abono is not None and abono.pedido_id is None)
    chk("Abono mayor al saldo rechazado",
        lanza(registrar_abono_cuenta, cliente=cli, metodo_pago=met, valor=cli.saldo_pendiente + 1))
    chk("Abono a cliente sin cuenta acumulada rechazado",
        lanza(registrar_abono_cuenta, cliente=S["cli2"], metodo_pago=met, valor=Decimal("1")))
    ok, det = invariante_cuenta(cli)
    chk("Invariante: saldo = Σcargos − Σabonos = último saldo_resultante", ok, det)

    # Cancelar un pedido con cargo a cuenta → reverso (movimiento inverso).
    ped2 = crear_pedido(cliente=cli, items=[{"producto_id": S["p2"].pk, "cantidad": 1}], observaciones=f"{P} reverso")
    from apps.pedidos.services import convertir_faltante_a_cuenta, cancelar_pedido
    convertir_faltante_a_cuenta(ped2)
    cli.refresh_from_db()
    saldo_con_cargo = cli.saldo_pendiente
    cancelar_pedido(ped2)
    cli.refresh_from_db()
    chk("Cancelar pedido con cargo genera reverso (saldo baja 4.500)",
        cli.saldo_pendiente == saldo_con_cargo - Decimal("4500"), f"{saldo_con_cargo}→{cli.saldo_pendiente}")
    chk("El cargo original NO se borra", MovimientoCuenta.objects.filter(pedido=ped2, tipo_movimiento="cargo").exists())
    ok, det = invariante_cuenta(cli)
    chk("Invariante de cuenta tras el reverso", ok, det)

    # Saldo inicial (deuda que venía del Excel) → un cargo sin pedido, una sola vez.
    hoy = date.today()
    r = ce.post("/pagos/saldo-inicial/", {"cliente": cli.pk, "valor": "1000", "fecha_corte": hoy.isoformat()})
    chk("Encargado NO carga saldo inicial (403)", r.status_code == 403)
    cli.refresh_from_db()
    saldo_antes = cli.saldo_pendiente
    ca.post("/pagos/saldo-inicial/", {"cliente": cli.pk, "valor": "85000",
                                      "fecha_corte": hoy.isoformat(), "observaciones": f"{P} excel"})
    cli.refresh_from_db()
    chk("Saldo inicial $85.000 suma a la cuenta", cli.saldo_pendiente == saldo_antes + Decimal("85000"),
        f"{saldo_antes}→{cli.saldo_pendiente}")
    si = MovimientoCuenta.objects.filter(cliente=cli, observaciones__startswith="Saldo inicial").first()
    chk("Saldo inicial queda como cargo sin pedido ni pago",
        si is not None and si.tipo_movimiento == "cargo" and si.pedido_id is None and si.pago_id is None)
    ca.post("/pagos/saldo-inicial/", {"cliente": cli.pk, "valor": "500", "fecha_corte": hoy.isoformat()})
    cli.refresh_from_db()
    chk("Saldo inicial NO se carga dos veces", cli.saldo_pendiente == saldo_antes + Decimal("85000"))
    chk("Saldo inicial rechazado para cliente sin cuenta acumulada",
        lanza(registrar_saldo_inicial, cliente=S["cli2"], valor=Decimal("1"), fecha_corte=hoy))
    chk("Saldo inicial con fecha futura rechazado",
        lanza(registrar_saldo_inicial, cliente=cli, valor=Decimal("1"), fecha_corte=hoy + timedelta(days=1)))
    ok, det = invariante_cuenta(cli)
    chk("Invariante de cuenta tras el saldo inicial", ok, det)

    # Desactivar cuenta con saldo → no permitido.
    ce.post(f"/clientes/{cli.pk}/cuenta/")
    cli.refresh_from_db()
    chk("No se desactiva la cuenta de un cliente con saldo", cli.cuenta_acumulada_activa is True)

    for url in ("/pagos/", "/pagos/?tipo=abono_cuenta", "/pagos/registrar/", "/pagos/metodos/", "/pagos/saldo-inicial/",
                f"/clientes/{cli.pk}/", f"/pedidos/{ped.pk}/"):
        chk(f"GET {url} → 200", ca.get(url).status_code == 200)


# =========================================================================== #
#  6. Gastos
# =========================================================================== #
def prueba_gastos():
    seccion("6. Gastos")
    ca, ce = S["ca"], S["ce"]
    # Las categorías son fijas: no se crean libres (la de prueba va directo a la BD).
    try:
        crear_categoria_gasto(nombre=f"{P} Libre")
        libre_rechazada = False
    except ValidationError:
        libre_rechazada = True
    chk("Categoría de gasto libre rechazada (son fijas)", libre_rechazada)
    cg = CategoriaGasto.objects.create(nombre=f"{P} Insumos", descripcion="")
    r = ce.post("/gastos/categorias/crear/", {})
    chk("Encargado NO crea categorías de gasto (403)", r.status_code == 403)

    ce.post("/gastos/registrar/", {"categoria_gasto": cg.pk, "concepto": f"{P} Papa", "valor": "27350",
                                    "fecha": HOY.isoformat(), "metodo_pago": S["met"].pk, "negocio": "restaurante", "observaciones": ""})
    g = Gasto.objects.filter(concepto=f"{P} Papa").first()
    chk("Registrar gasto $27.350 hoy", g is not None and g.valor == Decimal("27350") and g.usuario_id == S["enc"].pk)
    ce.post("/gastos/registrar/", {"categoria_gasto": cg.pk, "concepto": f"{P} Futuro", "valor": "1000",
                                    "fecha": (HOY + timedelta(days=3)).isoformat(), "metodo_pago": S["met"].pk, "negocio": "restaurante", "observaciones": ""})
    chk("Gasto con fecha futura rechazado", not Gasto.objects.filter(concepto=f"{P} Futuro").exists())
    ce.post("/gastos/registrar/", {"categoria_gasto": cg.pk, "concepto": f"{P} Cero", "valor": "0",
                                    "fecha": HOY.isoformat(), "metodo_pago": S["met"].pk, "negocio": "restaurante", "observaciones": ""})
    chk("Gasto de valor 0 rechazado", not Gasto.objects.filter(concepto=f"{P} Cero").exists())
    ayer = HOY - timedelta(days=1)
    ce.post("/gastos/registrar/", {"categoria_gasto": cg.pk, "concepto": f"{P} Ayer", "valor": "5000",
                                    "fecha": ayer.isoformat(), "metodo_pago": S["met"].pk, "negocio": "restaurante", "observaciones": ""})
    g2 = Gasto.objects.filter(concepto=f"{P} Ayer").first()
    chk("Gasto con fecha pasada guarda esa fecha", g2 is not None and g2.fecha.date() == ayer)
    r = ce.get(f"/gastos/{g.pk}/editar/")
    chk("Encargado edita gastos", r.status_code == 200, r.status_code)
    r = S["cc"].get(f"/gastos/{g.pk}/editar/")
    chk("Cocinero NO edita gastos (403)", r.status_code == 403, r.status_code)
    ca.post(f"/gastos/{g.pk}/editar/", {"categoria_gasto": cg.pk, "concepto": f"{P} Papa criolla", "valor": "28000",
                                         "fecha": HOY.isoformat(), "metodo_pago": S["met"].pk, "negocio": "restaurante", "observaciones": ""})
    g.refresh_from_db()
    chk("Admin edita gasto", g.concepto == f"{P} Papa criolla" and g.valor == Decimal("28000"))
    S["gastos_hoy"] = Decimal("28000")
    # Comidas rápidas: cuentas aparte; este gasto no entra al reporte del restaurante.
    ce.post("/gastos/registrar/", {"categoria_gasto": cg.pk, "concepto": f"{P} Pan de hamburguesa", "valor": "9000",
                                    "fecha": HOY.isoformat(), "metodo_pago": S["met"].pk, "negocio": "rapidas", "observaciones": ""})
    g3 = Gasto.objects.filter(concepto=f"{P} Pan de hamburguesa").first()
    chk("Gasto marcado como comidas rápidas", g3 is not None and g3.negocio == "rapidas")
    chk("Cierre de comidas rápidas abre", ca.get(f"/pagos/cierre/?negocio=rapidas&fecha={HOY.isoformat()}").status_code == 200)
    chk("Reporte de comidas rápidas abre", ca.get("/reportes/comidas-rapidas/").status_code == 200)
    chk("Encargado NO ve el reporte de comidas rápidas (403)", ce.get("/reportes/comidas-rapidas/").status_code == 403)
    for url in ("/gastos/", f"/gastos/?mes={HOY:%Y-%m}", f"/gastos/?dia={HOY.isoformat()}", "/gastos/?mes=basura",
                "/gastos/registrar/", "/gastos/categorias/", f"/gastos/categorias/{cg.pk}/editar/"):
        chk(f"GET {url} → 200", ca.get(url).status_code == 200)
    r = ca.get(f"/gastos/?dia={HOY.isoformat()}")
    chk("La lista del día muestra el gasto", f"{P} Papa criolla" in r.content.decode())


# =========================================================================== #
#  7. Notificaciones
# =========================================================================== #
def prueba_notificaciones():
    seccion("7. Notificaciones")
    ce, cc = S["ce"], S["cc"]
    enc, coc = S["enc"], S["coc"]
    mias = Notificacion.objects.filter(usuario=coc)
    chk("El cocinero tiene notificaciones (pedido nuevo / en preparación / listo)", mias.exists(), mias.count())
    n = mias.filter(leida=False).first()
    if n is None:
        return
    r = cc.get("/")
    chk("Campana del topbar muestra el conteo (context processor)",
        r.context and r.context.get("notificaciones_no_leidas", 0) >= 1)
    chk("La campana conoce la última notificación (para la consulta en vivo)",
        r.context and r.context.get("notificaciones_ultimo_id", 0) >= n.pk)

    # Campana en vivo: JSON con las no leídas posteriores a `desde`.
    r = cc.get(f"/notificaciones/nuevas/?desde={n.pk - 1}")
    datos = r.json() if r.status_code == 200 else {}
    ids = [x["id"] for x in datos.get("nuevas", [])]
    chk("Consulta en vivo → JSON con las nuevas y el conteo",
        n.pk in ids and datos.get("no_leidas", 0) >= 1, f"{r.status_code} {ids[:5]}")
    chk("Consulta en vivo trae enlace para abrir la notificación",
        all(x["url"].startswith("/notificaciones/") for x in datos.get("nuevas", [])))
    tope = Notificacion.objects.filter(usuario=coc).order_by("-pk").values_list("pk", flat=True).first()
    r = cc.get(f"/notificaciones/nuevas/?desde={tope}")
    chk("Consulta en vivo sin novedades → lista vacía", r.status_code == 200 and r.json()["nuevas"] == [])
    r = cc.get("/notificaciones/nuevas/?desde=0")
    ajenas = set(Notificacion.objects.exclude(usuario=coc).values_list("pk", flat=True))
    chk("Consulta en vivo no muestra notificaciones de otros usuarios",
        not ajenas & {x["id"] for x in r.json()["nuevas"]})
    chk("Consulta en vivo con 'desde' inválido no falla",
        cc.get("/notificaciones/nuevas/?desde=abc").status_code == 200)
    from django.test import Client
    chk("Consulta en vivo exige sesión (redirige al login)",
        Client().get("/notificaciones/nuevas/").status_code == 302)

    cc.post(f"/notificaciones/{n.pk}/leida/")
    n.refresh_from_db()
    chk("Marcar una como leída", n.leida is True)
    ajena = Notificacion.objects.filter(usuario=enc).first()
    if ajena:
        r = cc.post(f"/notificaciones/{ajena.pk}/leida/")
        chk("No se puede marcar la notificación de otro usuario (404)", r.status_code == 404)
    otra = mias.filter(leida=False, pedido__isnull=False).first()
    if otra:
        r = cc.get(f"/notificaciones/{otra.pk}/abrir/")
        otra.refresh_from_db()
        chk("Abrir notificación → la marca leída y lleva al pedido",
            otra.leida and f"/pedidos/{otra.pedido_id}/" in r["Location"])
    cc.post("/notificaciones/marcar-todas/")
    chk("Marcar todas como leídas", not Notificacion.objects.filter(usuario=coc, leida=False).exists())
    for url in ("/notificaciones/", "/notificaciones/?ver=todas"):
        chk(f"GET {url} → 200", cc.get(url).status_code == 200)


# =========================================================================== #
#  8. Reportes, Excel y dashboard
# =========================================================================== #
def prueba_reportes(rep_antes):
    seccion("8. Reportes, Excel y dashboard")
    ca = S["ca"]
    despues = rep.reporte_financiero(desde=HOY, hasta=HOY)
    d_ventas = despues["ventas"] - rep_antes["ventas"]
    d_abonos = despues["abonos"] - rep_antes["abonos"]
    d_gastos = despues["gastos"] - rep_antes["gastos"]
    chk("Reporte: ventas de hoy suben exactamente $12.345", d_ventas == Decimal("12345"), d_ventas)
    chk("Reporte: abonos de hoy suben $10.000", d_abonos == Decimal("10000"), d_abonos)
    chk("Reporte: gastos de hoy suben $28.000 (el de ayer no cuenta)", d_gastos == S["gastos_hoy"], d_gastos)
    chk("Reporte: pedidos entregados +1",
        despues["num_entregados"] - rep_antes["num_entregados"] == 1)
    cartera = rep.clientes_con_saldo()
    chk("Cartera (vista PostgreSQL) incluye al cliente con saldo",
        any(P in (f.get("nombre_o_referencia") or "") for f in cartera["filas"]))
    top = rep.top_productos(desde=HOY, hasta=HOY)
    chk("Top productos incluye el producto vendido", any(P in str(t) for t in top))
    for url in ("/reportes/", f"/reportes/?mes={HOY:%Y-%m}", f"/reportes/?desde={HOY}&hasta={HOY}",
                "/reportes/?desde=basura&hasta=xx", f"/reportes/?desde={HOY}&hasta={HOY - timedelta(days=5)}"):
        chk(f"GET {url} → 200", ca.get(url).status_code == 200)
    r = ca.get(f"/reportes/exportar/?desde={HOY}&hasta={HOY}")
    ok_zip, hojas = False, 0
    try:
        z = zipfile.ZipFile(io.BytesIO(r.content))
        ok_zip = z.testzip() is None
        hojas = len([n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml", n)])
        contenido = "".join(z.read(n).decode("utf-8") for n in z.namelist() if n.endswith(".xml"))
    except zipfile.BadZipFile:
        contenido = ""
    chk("Excel: .xlsx válido", r.status_code == 200 and ok_zip)
    chk("Excel: 9 hojas", hojas == 9, hojas)
    chk("Excel: contiene datos de la prueba", P in contenido)
    r = ca.get("/")
    chk("Dashboard (panel) responde 200", r.status_code == 200)
    chk("Dashboard para cocinero responde 200", S["cc"].get("/").status_code == 200)


# =========================================================================== #
#  9. Preferencias (idioma / tema / moneda)
# =========================================================================== #
def prueba_preferencias():
    seccion("9. Preferencias: idioma, tema, moneda")
    c = cliente_http(S["enc"])
    r = c.get("/preferencias/")
    chk("GET /preferencias/ → 200", r.status_code == 200)
    from apps.preferencias.constantes import CLAVES_TEMA
    tema = sorted(CLAVES_TEMA)[-1]
    r = c.post("/preferencias/guardar/", {"idioma": "en", "tema": tema, "moneda": "USD"})
    chk("Guardar preferencias redirige", r.status_code == 302)
    r = c.get("/pedidos/")
    html = r.content.decode()
    chk("Interfaz en inglés tras elegir EN", 'lang="en"' in html or "Orders" in html)
    chk(f"Tema «{tema}» aplicado", f'data-tema="{tema}"' in html)
    c.post("/preferencias/guardar/", {"accion": "restablecer"})
    html = c.get("/pedidos/").content.decode()
    chk("Restablecer vuelve a español", 'lang="es"' in html or "Pedidos" in html)


# =========================================================================== #
#  10. WhatsApp: franjas, menú de hoy, webhook, bot, panel
# =========================================================================== #
def firmar(cuerpo: bytes) -> str:
    return hmac.new(HMAC_KEY.encode(), cuerpo, hashlib.sha512).hexdigest()


_contador_wamid = [0]


def evento(numero, texto):
    _contador_wamid[0] += 1
    wamid = f"true_{numero}@c.us_{P}{_contador_wamid[0]}"
    return {
        "id": f"evt_{P}_{_contador_wamid[0]}", "timestamp": 1757520000000, "event": "message",
        "session": "default",
        "payload": {"id": wamid, "timestamp": 1757520000, "from": f"{numero}@c.us", "fromMe": False,
                    "to": "573000000000@c.us", "body": texto, "hasMedia": False},
    }


def enviar_webhook(c, numero, texto, firma_ok=True, cuerpo=None):
    cuerpo = cuerpo or json.dumps(evento(numero, texto)).encode()
    cab = firmar(cuerpo) if firma_ok else "firma-falsa"
    S["ultimo_cuerpo"] = cuerpo
    return c.post("/integraciones/whatsapp/webhook/", data=cuerpo, content_type="application/json",
                  HTTP_X_WEBHOOK_HMAC=cab)


def ultimo_envio(numero):
    e = Envio.objects.filter(numero=numero).order_by("-id").first()
    return e.texto if e else ""


# Sin el prefijo de prueba: es lo que un cliente escribiría. El número evita
# coincidir con un apartamento real; la limpieza lo borra por estar fuera de la foto.
APTO_WA = "Torre 987 Apto 65432"


def prueba_whatsapp():
    seccion("10. WhatsApp: franjas, menú de hoy, webhook y bot")
    ce, cc = S["ce"], S["cc"]

    # --- Franja de prueba (tipo menú, todo el día, todos los días) ---
    r = ce.post("/whatsapp/franjas/nueva/", {
        "nombre": f"{P} Almuerzo", "tipo": "menu", "dias": list("0123456"),
        "hora_inicio": "00:00", "hora_fin": "23:59", "hora_domicilios": "",
        "imagen_ruta": "", "mensaje_imagen": "", "encabezado": f"{P} encabezado",
        "especiales_nota": "", "nota_pie": "", "activa": "on", "orden": "99",
    })
    fr = Franja.objects.filter(nombre=f"{P} Almuerzo").first()
    chk("Crear franja por la interfaz", fr is not None, r.status_code)
    if fr is None:
        return
    S["franja"] = fr
    for nombre, precio in ((f"{P} Corriente", "14000"), (f"{P} Ejecutivo", "18000")):
        ce.post(f"/whatsapp/franjas/{fr.pk}/menus/", {"accion": "crear", "nombre": nombre, "precio": precio})
    por_defecto = list(ItemMenu.objects.filter(franja=fr).exclude(nombre__startswith=P))
    if por_defecto:
        # La franja nueva trae sus renglones por defecto (Menú 1, Menú 2…):
        # se desactivan para que el menú de prueba tenga solo los nuestros.
        ItemMenu.objects.filter(pk__in=[i.pk for i in por_defecto]).update(activo=False)
    items = list(ItemMenu.objects.filter(franja=fr, nombre__startswith=P).order_by("orden"))
    chk(f"Crear 2 ítems de menú (la franja trae {len(por_defecto)} por defecto)", len(items) == 2)
    enlazados = all(i.producto_id and Producto.objects.filter(pk=i.producto_id).exists() for i in items)
    chk("Cada ítem crea/enlaza su producto en el catálogo", enlazados)
    i1, i2 = items
    ce.post(f"/whatsapp/franjas/{fr.pk}/menus/", {
        "accion": "guardar_todo", "item": [i1.pk], f"nombre_{i1.pk}": i1.nombre, f"precio_{i1.pk}": "14500",
        f"activo_{i1.pk}": "on",
    })
    i1.refresh_from_db()
    chk("Editar precio del ítem sincroniza el producto (una sola fuente)",
        i1.precio == Decimal("14500") and Producto.objects.get(pk=i1.producto_id).precio == Decimal("14500"))

    base = {"franja": fr.clave, "fecha": HOY.isoformat(), "encabezado": f"{P} encabezado",
            "especiales_nota": "", "nota_pie": "", "hora_domicilios": "", "nota_dia": "",
            f"item_{i1.pk}_texto": "Sopa de arroz, pollo, arroz, ensalada", f"item_{i1.pk}_incluir": "on",
            f"item_{i1.pk}_precio": "14500", f"item_{i2.pk}_texto": "", f"item_{i2.pk}_precio": "18000"}
    ce.post("/whatsapp/menu-de-hoy/", {**base, f"item_{i2.pk}_incluir": "on", "accion": "publicar"})
    md = MenuDia.objects.filter(franja=fr, fecha=HOY).first()
    chk("No se publica un menú con ítems incluidos sin contenido", md is None or md.estado != MenuDia.Estado.PUBLICADO)
    ce.post("/whatsapp/menu-de-hoy/", {**base, "especial_nombre": [f"{P} Mojarra"], "especial_precio": ["25000"],
                                        "especial_producto_id": [""], "accion": "publicar"})
    md = MenuDia.objects.filter(franja=fr, fecha=HOY).first()
    chk("Publicar menú de hoy (ítem 1 + especial)", md is not None and md.estado == MenuDia.Estado.PUBLICADO)
    especial_ok = md and md.especiales_limpios and md.especiales_limpios[0].get("producto_id")
    chk("El especial crea su producto en el catálogo", bool(especial_ok))
    for url in ("/whatsapp/franjas/", f"/whatsapp/franjas/{fr.pk}/", f"/whatsapp/franjas/{fr.pk}/menus/",
                f"/whatsapp/menu-de-hoy/?franja={fr.clave}&fecha={HOY}", "/whatsapp/imagenes/",
                "/whatsapp/metricas/", "/whatsapp/pagos-reportados/"):
        chk(f"GET {url} → 200", ce.get(url).status_code == 200)

    # --- Webhook y bot ---
    envios_enviados = []

    def falso_enviar_texto(*, numero, texto):
        envios_enviados.append((numero, texto))
        return f"wamid_{P}_{len(envios_enviados)}"

    def vigente(momento=None):
        return fr, MenuDia.objects.filter(franja=fr, fecha=HOY).first()

    def falsa_ia(*, texto, candidatos, contexto="", modelo=None, **_):
        meta = {"_meta": {"modelo": "falso", "tokens_entrada": 100, "tokens_salida": 20, "duracion_ms": 5}}
        base_ia = {"items": [], "apartamento": "", "pago_metodo": "", "pago_valor": 0, "pago_referencia": ""}
        t = texto.lower()
        if "pagu" in t:
            return {**base_ia, "intencion": "reporte_pago", "pago_metodo": f"{P} Nequi", "pago_valor": 29000, **meta}
        if "corriente" in t or "almuerzos" in t:
            return {**base_ia, "intencion": "pedido",
                    "items": [{"nombre_catalogo": f"{P} Corriente", "cantidad": 2, "observaciones": "sin cebolla"}],
                    **meta}
        return {**base_ia, "intencion": "otro", **meta}

    web = Client()
    with override_settings(WHATSAPP_WAHA=WAHA_PRUEBA), \
            mock.patch("apps.whatsapp_bot.services.contenido_vigente", side_effect=vigente), \
            mock.patch("apps.whatsapp_bot.waha_api.enviar_texto", side_effect=falso_enviar_texto), \
            mock.patch.object(wa_ia, "ia_habilitada", return_value=True), \
            mock.patch.object(wa_ia, "interpretar_mensaje", side_effect=falsa_ia):

        def turno(numero, texto):
            enviar_webhook(web, numero, texto)
            bot.procesar_eventos_pendientes()
            return ultimo_envio(numero)

        r = enviar_webhook(web, NUM_WA, "hola", firma_ok=False)
        chk("Webhook con firma inválida → 403", r.status_code == 403)
        r = enviar_webhook(web, NUM_WA, "hola")
        chk("Webhook firmado → 200 y evento guardado", r.status_code == 200 and json.loads(r.content).get("guardados") == 1)
        dup = enviar_webhook(web, NUM_WA, "", cuerpo=S["ultimo_cuerpo"])
        chk("Webhook repetido (mismo id) se deduplica",
            dup.status_code == 200 and json.loads(dup.content).get("duplicados") == 1, dup.content[:120])
        chk("Mensaje entrante aparece en la bandeja",
            MensajeWhatsApp.objects.filter(numero_telefono=NUM_WA, tipo="entrante").exists())
        bot.procesar_eventos_pendientes()
        chk("Bot responde el saludo", "ZeraGest Test" in ultimo_envio(NUM_WA) or bool(ultimo_envio(NUM_WA)), ultimo_envio(NUM_WA)[:80])

        txt = turno(NUM_WA, "qué hay hoy?")
        chk("Bot responde el menú publicado (con ítem, precio y especial)",
            "Sopa de arroz" in txt and f"{P} Mojarra" in txt, txt[:120])

        # Pedido completo con IA (simulada): pedido → apartamento → medio de
        # pago → confirmar. «quiero 2 almuerzos» usa palabras de menú, pero
        # trae cantidad → IA.
        txt = turno(NUM_WA, "quiero 2 almuerzos")
        conv = Conversacion.objects.get(numero=NUM_WA)
        conv.refresh_from_db()
        chk("IA: pedido sin cliente → pide el apartamento", conv.estado == Conversacion.Estado.PIDIENDO_APARTAMENTO, conv.estado)
        txt = turno(NUM_WA, APTO_WA)
        conv.refresh_from_db()
        chk("Apartamento → crea el cliente y pregunta el medio de pago",
            conv.estado == Conversacion.Estado.PIDIENDO_METODO_PAGO
            and Cliente.objects.filter(nombre_o_referencia=APTO_WA, telefono=NUM_WA).exists()
            and f"{P} Nequi" in txt, txt[:160])
        # Se responde con el número de la lista (sin IA).
        numero_metodo = [m for m, _ in bot.metodos_pago_bot()].index(S["met"].pk) + 1
        txt = turno(NUM_WA, str(numero_metodo))
        conv.refresh_from_db()
        chk("Medio de pago por número → muestra el resumen", conv.estado == Conversacion.Estado.ESPERANDO_CONFIRMACION
            and f"Pago: {P} Nequi" in txt, txt[:160])
        chk("El resumen muestra el total (2 × 14.500)", "29" in txt, txt[:160])
        txt = turno(NUM_WA, "si")
        conv.refresh_from_db()
        ped_wa = Pedido.objects.filter(cliente__telefono=NUM_WA, origen="whatsapp").first()
        chk("«si» confirma → Pedido real con origen WhatsApp", ped_wa is not None and conv.estado == Conversacion.Estado.BOT_ACTIVO)
        if ped_wa:
            chk("Pedido del bot: total $29.000 y observación de la línea",
                ped_wa.total == Decimal("29000") and DetallePedido.objects.filter(pedido=ped_wa, observaciones="sin cebolla").exists(),
                ped_wa.total)
            chk("Pedido del bot guarda el medio de pago elegido", ped_wa.metodo_pago_id == S["met"].pk,
                ped_wa.metodo_pago_id)
        chk("Se registró la llamada a la IA (bitácora)", LlamadaIA.objects.filter(numero=NUM_WA).exists())

        # Pago reportado por chat → verificarlo desde la pantalla.
        turno(NUM_WA, "ya pagué por nequi")
        pr = PagoReportado.objects.filter(conversacion=conv).first()
        chk("IA: «ya pagué» crea un Pago reportado pendiente", pr is not None and pr.estado == "pendiente")
        if pr and ped_wa:
            chk("El pago reportado queda ligado al pedido abierto", pr.pedido_id == ped_wa.pk)
            ce.post(f"/whatsapp/pagos-reportados/{pr.pk}/verificar/",
                    {"metodo_pago": S["met"].pk, "valor": "29000", "pedido": ped_wa.pk, "nota": P})
            pr.refresh_from_db()
            chk("Verificar pago reportado → registra el Pago real", pr.estado == "verificado" and pr.pago_id
                and saldo_pedido(ped_wa) == 0, pr.estado)
            r = ce.post(f"/whatsapp/pagos-reportados/{pr.pk}/rechazar/", {"nota": "x"})
            pr.refresh_from_db()
            chk("Un pago ya verificado no se puede rechazar", pr.estado == "verificado")

        # Cancelar por chat un pedido ya confirmado (con confirmación sí/no).
        if ped_wa:
            txt = turno(NUM_WA, "cancelen mi pedido porfa")
            conv.refresh_from_db()
            chk("«cancelen mi pedido» → pide confirmación",
                conv.estado == Conversacion.Estado.CONFIRMANDO_CANCELACION and "#" not in txt, txt[:120])
            txt = turno(NUM_WA, "no, mejor déjalo")
            ped_wa.refresh_from_db()
            chk("«no» → el pedido sigue igual", ped_wa.estado != "cancelado" and "sigue en curso" in txt, ped_wa.estado)
            turno(NUM_WA, "ya no lo quiero, cancélalo")
            txt = turno(NUM_WA, "sí")
            ped_wa.refresh_from_db()
            conv.refresh_from_db()
            chk("«sí» → el bot cancela el pedido y le avisa al cliente",
                ped_wa.estado == "cancelado" and "quedó cancelado" in txt
                and conv.estado == Conversacion.Estado.BOT_ACTIVO, (ped_wa.estado, txt[:80]))
            chk("Cancelación por chat notifica al personal (y avisa que tenía pagos)",
                Notificacion.objects.filter(pedido=ped_wa, mensaje__contains="canceló por WhatsApp")
                .filter(mensaje__contains="revisar devolución").exists())

        # Traspaso a humano.
        turno(NUM_WA_2, "quiero hablar con una persona")
        conv2 = Conversacion.objects.filter(numero=NUM_WA_2).first()
        chk("«hablar con una persona» → traspaso (espera humano)",
            conv2 is not None and conv2.estado == Conversacion.Estado.ESPERA_HUMANO)
        antes = Envio.objects.filter(numero=NUM_WA_2).count()
        turno(NUM_WA_2, "hola?")
        chk("En espera de humano el bot NO responde", Envio.objects.filter(numero=NUM_WA_2).count() == antes)

        # «Por atender»: lo que escribe sin respuesta queda pendiente…
        chk("En espera de humano, lo que escribe queda «por atender»", MensajeWhatsApp.objects.filter(numero_telefono=NUM_WA_2, tipo="entrante", estado_atencion="pendiente").exists())

        # Panel de conversaciones.
        chk("Panel: lista de conversaciones → 200", ce.get("/whatsapp/").status_code == 200)
        chk("Panel: filtro «en espera»", ce.get("/whatsapp/?ver=espera_humano").status_code == 200)
        r = ce.get(f"/whatsapp/?n={NUM_WA}")
        chk("Panel: abrir conversación muestra el hilo", r.status_code == 200 and "Sopa de arroz" in r.content.decode())
        chk("Panel: parcial ?panel=1 → 200", ce.get(f"/whatsapp/c/{NUM_WA}/?panel=1").status_code == 200)
        # …y abrir el chat lo deja leído (atendido).
        ce.get(f"/whatsapp/c/{NUM_WA_2}/?panel=1")
        chk("Abrir el chat marca sus mensajes como atendidos", not MensajeWhatsApp.objects.filter(numero_telefono=NUM_WA_2, tipo="entrante", estado_atencion="pendiente").exists())
        chk("Cocinero NO puede «marcar todo como atendido» (403)",
            cc.post("/whatsapp/marcar-atendidas/").status_code == 403)
        chk("Cocinero NO entra al panel de WhatsApp (403)", cc.get("/whatsapp/").status_code == 403)
        ce.post("/whatsapp/tomar/", {"numero": NUM_WA_2})
        conv2.refresh_from_db()
        chk("Tomar conversación", conv2.tomada_por_id == S["enc"].pk)
        ce.post("/whatsapp/enviar/", {"numero": NUM_WA_2, "texto": f"{P} hola, te atiende una persona"})
        chk("Enviar desde el panel encola el mensaje",
            Envio.objects.filter(numero=NUM_WA_2, texto__startswith=P, estado="pendiente").exists())
        ce.post("/whatsapp/reactivar/", {"numero": NUM_WA_2})
        conv2.refresh_from_db()
        chk("Reactivar bot", conv2.estado == Conversacion.Estado.BOT_ACTIVO)

        # Cola de envíos (WAHA simulado).
        pendientes = Envio.objects.filter(estado="pendiente").count()
        res = bot.procesar_envios_pendientes(limite=100)
        chk(f"Cola de envíos: {pendientes} pendientes se envían", res["enviados"] == pendientes and not
            Envio.objects.filter(estado="pendiente").exists(), res)
        chk("Los envíos quedan en la bandeja como salientes/automáticos",
            MensajeWhatsApp.objects.filter(numero_telefono=NUM_WA).exclude(tipo="entrante").exists())
        ultima_respuesta = (MensajeWhatsApp.objects.filter(numero_telefono=NUM_WA).exclude(tipo="entrante")
                            .order_by("-fecha").values_list("fecha", flat=True).first())
        chk("Al responderle, lo que había escrito antes queda atendido",
            not MensajeWhatsApp.objects.filter(numero_telefono=NUM_WA, tipo="entrante", estado_atencion="pendiente",
                                               fecha__lte=ultima_respuesta).exists())
        chk("Métricas de WhatsApp con datos → 200", ce.get("/whatsapp/metricas/").status_code == 200)

    # Webhook con el bot apagado no existe para el exterior.
    with override_settings(WHATSAPP_WAHA={**WAHA_PRUEBA, "ENABLED": False}):
        chk("Webhook con bot apagado → 404", enviar_webhook(web, NUM_WA, "hola").status_code == 404)


# =========================================================================== #
#  12. Interfaz: enlaces según el rol, páginas de error y formatos
# =========================================================================== #
def prueba_interfaz():
    seccion("12. Interfaz: enlaces según el rol, páginas de error y formatos")
    ca, ce, cc = S["ca"], S["ce"], S["cc"]
    html = cc.get("/pedidos/").content.decode()
    chk("Cocinero: el menú no muestra Clientes/Productos/Pagos/Gastos (le darían 403)",
        not any(f'href="/{u}/"' in html for u in ("clientes", "productos", "pagos", "gastos")))
    chk("Cocinero: no ve «+ Nuevo pedido»", 'href="/pedidos/nuevo/"' not in html)
    html = ce.get("/pedidos/").content.decode()
    chk("Encargado: sí ve Clientes y «+ Nuevo pedido»",
        'href="/clientes/"' in html and 'href="/pedidos/nuevo/"' in html)

    ped = crear_pedido(cliente=S["cli"], usuario=S["enc"], observaciones=f"{P} interfaz",
                       items=[{"producto_id": S["p1"].pk, "cantidad": 1}])
    cancelar, pagar = f"/pedidos/{ped.pk}/cancelar/", f"/pedidos/{ped.pk}/pagar/"
    det = {n: c.get(f"/pedidos/{ped.pk}/").content.decode() for n, c in (("a", ca), ("e", ce), ("c", cc))}
    chk("Detalle de pedido: «Cancelar» solo lo ve el admin", cancelar in det["a"] and cancelar not in det["e"])
    chk("Detalle de pedido: el cocinero no ve el formulario de pago", pagar in det["e"] and pagar not in det["c"])
    chk("Detalle de pedido: el cocinero ve el cliente sin enlace a su ficha",
        f'href="/clientes/{S["cli"].pk}/"' not in det["c"])

    with override_settings(DEBUG=False):
        r = ca.get("/pedidos/999999999/")
        chk("Página 404 propia (en español, con botón al panel)",
            r.status_code == 404 and "No encontramos esta página" in r.content.decode())
        r = cc.get("/productos/")
        chk("Página 403 propia para un rol sin permiso",
            r.status_code == 403 and "No tienes acceso a esta sección" in r.content.decode())

    msg = (Notificacion.objects.filter(usuario=S["admin"], mensaje__contains="ahora es")
           .order_by("-pk").values_list("mensaje", flat=True).first())
    chk("Notificación de saldo con dinero formateado ($115.155, sin .00)",
        bool(msg and re.search(r"ahora es \$\d{1,3}(\.\d{3})*\.$", msg)), msg)


# =========================================================================== #
#  13. Cocina, cierre de caja, cliente rápido, Excel y recordatorios
# =========================================================================== #
def prueba_gastos_repartidos_y_base():
    """Con el negocio de comidas rápidas, para no cambiar los totales del restaurante
    que revisan las otras secciones."""
    from apps.gastos.models import GastoPorDia, GastoPorcion
    from apps.pagos import caja as modulo_caja
    from apps.pagos.caja import resumen_caja

    modulo_caja.INICIO_CIERRE_NUEVO = min(modulo_caja.INICIO_CIERRE_NUEVO, HOY - timedelta(days=30))
    ce = S["ce"]
    cg = CategoriaGasto.objects.filter(nombre=f"{P} Insumos").first()
    efectivo = MetodoPago.objects.filter(nombre__iexact="efectivo", estado=MetodoPago.Estado.ACTIVO).first()
    if efectivo is None:  # se borra al final con el resto de lo creado
        efectivo = MetodoPago.objects.create(nombre="Efectivo")
    datos = {"categoria_gasto": cg.pk, "valor": "100000", "fecha": HOY.isoformat(), "metodo_pago": efectivo.pk,
             "negocio": "rapidas", "observaciones": ""}

    antes = resumen_caja(HOY, "rapidas")
    ce.post("/gastos/registrar/", {**datos, "concepto": f"{P} Carne repartida", "reparte": "on",
                                    "cubre_desde": HOY.isoformat(), "cubre_hasta": (HOY + timedelta(days=2)).isoformat()})
    compra = Gasto.objects.filter(concepto=f"{P} Carne repartida").first()
    chk("Repartido: es una sola compra por el valor total", compra is not None and compra.valor == Decimal("100000"))
    porciones = list(GastoPorcion.objects.filter(gasto=compra).order_by("fecha"))
    chk("Repartido: una porción por día que suma exacto",
        [p.valor for p in porciones] == [Decimal("33333"), Decimal("33333"), Decimal("33334")])
    despues = resumen_caja(HOY, "rapidas")
    chk("Repartido: hoy solo cuenta su porción", despues["gastos_total"] - antes["gastos_total"] == Decimal("33333"))
    chk("Repartido: la utilidad baja solo por la porción", antes["quedo_libre"] - despues["quedo_libre"] == Decimal("33333"))
    chk("Gasto de utilidad: no cambia lo que debe haber en la caja", despues["gastos_base"] == antes["gastos_base"])
    manana = GastoPorDia.objects.filter(gasto=compra, dia=HOY + timedelta(days=2)).first()
    chk("Vista por día: el último día lleva el resto", manana is not None and manana.valor == Decimal("33334"))

    ce.post("/gastos/registrar/", {**datos, "concepto": f"{P} Carne nueva", "valor": "50000", "reparte": "on",
                                    "cubre_desde": HOY.isoformat(), "cubre_hasta": HOY.isoformat()})
    cruzada = resumen_caja(HOY, "rapidas")
    chk("Compras que se cruzan: ese día suma las dos porciones",
        cruzada["gastos_total"] - antes["gastos_total"] == Decimal("83333"))

    ce.post("/gastos/registrar/", {**datos, "concepto": f"{P} Pan de la base", "valor": "5000", "de_la_base": "on"})
    con_base = resumen_caja(HOY, "rapidas")
    chk("De la base: reduce lo que debe haber en la caja", con_base["gastos_base"] - antes["gastos_base"] == Decimal("5000"))
    chk("De la base: también cuenta como gasto del día, una sola vez",
        con_base["gastos_total"] - cruzada["gastos_total"] == Decimal("5000"))
    ce.post("/gastos/registrar/", {**datos, "concepto": f"{P} Base por Nequi", "valor": "5000", "de_la_base": "on",
                                    "metodo_pago": S["met"].pk})
    if S["met"].nombre.lower() != "efectivo":
        chk("De la base: no se acepta por otro medio", not Gasto.objects.filter(concepto=f"{P} Base por Nequi").exists())

    ce.post(f"/gastos/{compra.pk}/editar/", {**datos, "concepto": f"{P} Carne repartida", "valor": "90000", "reparte": "on",
                                              "cubre_desde": HOY.isoformat(), "cubre_hasta": (HOY + timedelta(days=2)).isoformat()})
    chk("Editar la compra regenera las porciones",
        [p.valor for p in GastoPorcion.objects.filter(gasto=compra).order_by("fecha")] == [Decimal("30000")] * 3)
    html = ce.get(f"/gastos/?dia={(HOY + timedelta(days=1)).isoformat()}").content.decode()
    chk("Lista de gastos: muestra la compra el día que cubre", f"{P} Carne repartida" in html and "Repartido" in html)
    html = ce.get(f"/pagos/cierre/?fecha={HOY}&negocio=rapidas").content.decode()
    chk("Cierre: muestra lo que debió llegar y lo que quedó libre", "Lo que debió llegar" in html and "ventas menos gastos" in html)


def prueba_mejoras_operacion():
    from apps.pagos.caja import resumen_caja
    from apps.whatsapp_bot import recordatorios

    seccion("13. Cocina, cierre de caja, cliente rápido, Excel y recordatorios")
    prueba_gastos_repartidos_y_base()
    ca, ce, cc = S["ca"], S["ce"], S["cc"]

    # --- Pantalla de cocina ---
    ped = crear_pedido(cliente=S["cli"], usuario=S["enc"], observaciones=f"{P} cocina sin ají",
                       items=[{"producto_id": S["p1"].pk, "cantidad": 2, "observaciones": "bien cocido"}])
    r = cc.get("/pedidos/cocina/")
    html = r.content.decode()
    chk("Cocina: el cocinero entra (200) y ve el pedido con su nota",
        r.status_code == 200 and f'data-pedido-id="{ped.pk}"' in html and "bien cocido" in html)
    chk("Cocina: el menú del cocinero tiene el enlace a Cocina", 'href="/pedidos/cocina/"' in html)
    chk("Cocina: el encargado también entra", ce.get("/pedidos/cocina/").status_code == 200)
    r = cc.get("/pedidos/cocina/?parcial=1")
    chk("Cocina: el tablero parcial (auto-actualización) trae su firma",
        r.status_code == 200 and "data-firma=" in r.content.decode() and "<html" not in r.content.decode())
    r = cc.post(f"/pedidos/{ped.pk}/avanzar/", {"next": "/pedidos/cocina/"})
    ped.refresh_from_db()
    chk("Cocina: «Empezar a preparar» avanza y vuelve a la cocina",
        r.status_code == 302 and r["Location"] == "/pedidos/cocina/" and ped.estado == Pedido.Estado.EN_PREPARACION)

    # --- Hora pico: dos pantallas tocan el mismo pedido ---
    ped2 = crear_pedido(cliente=S["cli"], usuario=S["enc"], items=[{"producto_id": S["p1"].pk, "cantidad": 1}])
    datos_boton = {"next": "/pedidos/cocina/", "estado": Pedido.Estado.RECIBIDO}
    cc.post(f"/pedidos/{ped2.pk}/avanzar/", datos_boton)          # tablet 1
    r = ce.post(f"/pedidos/{ped2.pk}/avanzar/", datos_boton, follow=True)  # tablet 2 (pantalla vieja)
    ped2.refresh_from_db()
    chk("Hora pico: el segundo toque con pantalla vieja NO avanza otro paso",
        ped2.estado == Pedido.Estado.EN_PREPARACION, ped2.estado)
    chk("Hora pico: avisa que el pedido ya estaba en preparación",
        any("ya está" in m for m in mensajes(r)), mensajes(r))
    r = cc.post(f"/pedidos/{ped2.pk}/avanzar/", {"next": "/pedidos/cocina/", "estado": Pedido.Estado.EN_PREPARACION}, follow=True)
    ped2.refresh_from_db()
    chk("Hora pico: con el estado correcto sí avanza, y en la cocina sin aviso verde",
        ped2.estado == Pedido.Estado.LISTO and not any("ahora está" in m for m in mensajes(r)))
    html = cc.get("/pedidos/cocina/").content.decode()
    chk("Cocina: las comandas más antiguas llevan su turno (1º)", "comanda__turno" in html and ">1º<" in html)

    # --- Cierre de caja ---
    efectivo = MetodoPago.objects.filter(nombre__iexact="efectivo", estado=MetodoPago.Estado.ACTIVO).first()
    if efectivo is None:  # se borra al final con el resto de lo creado
        efectivo = MetodoPago.objects.create(nombre="Efectivo")
    antes = resumen_caja(HOY)
    registrar_pago_pedido(pedido=ped, metodo_pago=efectivo, valor=Decimal("7000"))
    despues = resumen_caja(HOY)
    chk("Cierre: el pago en efectivo sube «Efectivo recibido» e «Ingresos» exactamente",
        despues["efectivo"] - antes["efectivo"] == Decimal("7000")
        and despues["total_ingresos"] - antes["total_ingresos"] == Decimal("7000"))
    chk("Cierre: los ingresos cuadran con la suma de pagos del día",
        despues["total_ingresos"] == (Pago.objects.filter(fecha__date=HOY).aggregate(s=Sum("valor"))["s"] or 0))
    por_cobrar = {p.pk: p.saldo for p in despues["por_cobrar"]}
    chk("Cierre: el pedido con saldo aparece «por cobrar» con su saldo correcto",
        por_cobrar.get(ped.pk) == ped.total - Decimal("7000"), por_cobrar.get(ped.pk))
    chk("Cierre: pantalla 200 para gestión y 403 para el cocinero",
        ce.get("/pagos/cierre/").status_code == 200 and cc.get("/pagos/cierre/").status_code == 403)
    chk("Cierre: fecha futura o mal escrita vuelve a hoy",
        ce.get("/pagos/cierre/?fecha=2999-01-01").context["dia"] == HOY
        and ce.get("/pagos/cierre/?fecha=basura").context["dia"] == HOY)

    # --- Cliente rápido desde «Nuevo pedido» ---
    r = ce.post("/clientes/rapido/", {"nombre_o_referencia": f"{P} Rápido Apto 9", "telefono": "3005550009"})
    datos = r.json() if r.status_code == 201 else {}
    chk("Cliente rápido: crea y devuelve id + etiqueta con teléfono",
        bool(datos) and Cliente.objects.filter(pk=datos.get("id")).exists()
        and datos.get("texto") == f"{P} Rápido Apto 9 · 3005550009", r.status_code)
    r = ce.post("/clientes/rapido/", {"nombre_o_referencia": "  "})
    chk("Cliente rápido: sin nombre → 400 con el error", r.status_code == 400 and r.json().get("errores"))
    chk("Cliente rápido: el cocinero no puede (403)",
        cc.post("/clientes/rapido/", {"nombre_o_referencia": f"{P} X"}).status_code == 403)
    html = ce.get("/pedidos/nuevo/").content.decode()
    chk("Nuevo pedido: trae el buscador y el diálogo de cliente nuevo",
        "data-cliente-filtro" in html and "data-cliente-dialogo" in html)

    # --- Exportar a Excel ---
    for url, nombre in (("/clientes/exportar/?q=" + P, "Clientes"), ("/pagos/exportar/?q=" + P, "Pagos"),
                        ("/gastos/exportar/", "Gastos")):
        r = ce.get(url)
        try:
            with zipfile.ZipFile(io.BytesIO(r.content)) as z:
                hoja = z.read("xl/worksheets/sheet1.xml").decode()
            ok = r.status_code == 200 and "attachment" in r["Content-Disposition"]
            if nombre != "Gastos":
                ok = ok and P in hoja
        except Exception:  # noqa: BLE001
            ok = False
        chk(f"Excel de {nombre}: .xlsx válido y con los datos filtrados", ok, url)
    chk("Excel: el cocinero no puede exportar clientes (403)", cc.get("/clientes/exportar/").status_code == 403)

    # --- Recordatorio de saldos por WhatsApp ---
    cli = S["cli"]
    cli.refresh_from_db()
    chk("Recordatorios: el cliente de prueba tiene saldo", cli.saldo_pendiente > 0, cli.saldo_pendiente)
    envios_antes = Envio.objects.count()
    r = ce.post("/whatsapp/recordatorios/", {"cliente": [cli.pk], "cuerpo": recordatorios.CUERPO_POR_DEFECTO})
    chk("Recordatorios: con el WhatsApp apagado no se encola nada", Envio.objects.count() == envios_antes)
    with override_settings(WHATSAPP_WAHA=WAHA_PRUEBA):
        r = ce.get("/whatsapp/recordatorios/")
        chk("Recordatorios: la pantalla lista al cliente con saldo", r.status_code == 200
            and any(c.pk == cli.pk for c in r.context["clientes"]))
        ce.post("/whatsapp/recordatorios/", {"cliente": [cli.pk], "cuerpo": "Hola {nombre}, debes {saldo}."})
        env = Envio.objects.filter(texto__startswith=recordatorios.ENCABEZADO).order_by("-pk").first()
        esperado = f"Hola {cli.nombre_o_referencia}, debes $"
        chk("Recordatorios: encola el mensaje al número del cliente con nombre y saldo",
            env is not None and env.numero == "573001112233"
            and esperado in env.texto, env and env.texto)
        n = Envio.objects.count()
        ce.post("/whatsapp/recordatorios/", {"cliente": [cli.pk], "cuerpo": "otra vez"})
        chk("Recordatorios: no repite al mismo cliente antes de los días mínimos", Envio.objects.count() == n)
        chk("Recordatorios: el cocinero no entra (403)", cc.get("/whatsapp/recordatorios/").status_code == 403)


# =========================================================================== #
#  11. Auditoría de rutas (sin errores 500 en ninguna pantalla)
# =========================================================================== #
def prueba_rutas():
    seccion("11. Auditoría de rutas (admin): ninguna pantalla con error 500")
    ca = S["ca"]
    ids = {k: getattr(S.get(k), "pk", None) for k in ("cli", "p1", "ped", "cat", "admin")}
    urls = [
        "/", "/configuracion/", "/preferencias/", "/pedidos/", "/pedidos/nuevo/", "/clientes/",
        "/clientes/nuevo/", "/productos/", "/productos/nuevo/", "/productos/categorias/",
        "/productos/categorias/nueva/", "/pagos/", "/pagos/registrar/", "/pagos/metodos/", "/gastos/",
        "/gastos/registrar/", "/gastos/categorias/", "/reportes/", "/whatsapp/", "/whatsapp/menu-de-hoy/",
        "/whatsapp/imagenes/", "/whatsapp/metricas/", "/whatsapp/pagos-reportados/", "/whatsapp/franjas/",
        "/whatsapp/franjas/nueva/", "/notificaciones/", "/usuarios/", "/usuarios/nuevo/",
        f"/usuarios/{ids['admin']}/editar/", f"/usuarios/{ids['admin']}/clave/", "/admin/",
        "/cuenta/clave/", "/pedidos/cocina/", "/pedidos/cocina/?parcial=1", "/pagos/cierre/",
        "/whatsapp/recordatorios/", "/clientes/exportar/", "/pagos/exportar/", "/gastos/exportar/",
        "/pedidos/999999999/", "/clientes/999999999/",
    ]
    malas = []
    for u in urls:
        try:
            code = ca.get(u).status_code
        except Exception as exc:  # noqa: BLE001
            code = f"EXC {exc.__class__.__name__}"
        esperado = 404 if "999999999" in u else (200, 302)
        if (code != esperado) if isinstance(esperado, int) else code not in esperado:
            malas.append(f"{u}={code}")
    chk(f"{len(urls)} rutas responden bien (inexistentes → 404)", not malas, ", ".join(malas))


# =========================================================================== #
#  Ejecución
# =========================================================================== #
def es_de_rapidas(pedido):
    from apps.pagos.negocios import q_pedido_rapidas

    return Pedido.objects.filter(q_pedido_rapidas(), pk=pedido.pk).exists()


def prueba_precio_acordado_y_cuenta():
    seccion("Clientes con acuerdo y cargos a la cuenta")
    from datetime import time

    from apps.pedidos.services import cuenta_de_pedidos, productos_de_menu_numerado
    from apps.whatsapp_bot.models import Conversacion, Franja, ItemMenu
    from apps.whatsapp_bot.services import _aplicar_precio_acordado, confirmar_borrador

    ce, cc = S["ce"], S["cc"]
    categoria = S["p1"].categoria
    producto = lambda nombre, precio: Producto.objects.create(
        nombre=f"{P} {nombre}", categoria=categoria, precio=Decimal(precio),
    )
    menu, barato, sopa, especial = (
        producto("Menu A", "14000"), producto("Menu B", "10000"),
        producto("Sopa A", "4000"), producto("Especial A", "20000"),
    )
    franja = Franja.objects.create(
        nombre=f"{P} Almuerzo", clave=f"{P.lower()}-acuerdo", dias="0123456",
        hora_inicio=time(11), hora_fin=time(15), tipo=Franja.Tipo.MENU, activa=False,
    )
    for nombre, prod in (("Menú 91", menu), ("Menú 92", barato), ("Sopa sola", sopa)):
        ItemMenu.objects.create(franja=franja, nombre=nombre, producto_id=prod.pk)
    ids = productos_de_menu_numerado()
    chk("Menú numerado sí cuenta; «Sopa sola» y especiales no",
        menu.pk in ids and barato.pk in ids and sopa.pk not in ids and especial.pk not in ids)

    ce.post("/clientes/nuevo/", {
        "nombre_o_referencia": f"{P} Apto acuerdo", "telefono": "",
        "cuenta_acumulada_activa": "on", "tiene_acuerdo": "on", "observaciones": "",
    })
    con_acuerdo = Cliente.objects.filter(nombre_o_referencia=f"{P} Apto acuerdo").first()
    chk("El formulario guarda el acuerdo", con_acuerdo is not None and con_acuerdo.tiene_acuerdo)
    if con_acuerdo is None:
        return
    normal = Cliente.objects.create(nombre_o_referencia=f"{P} Apto normal", cuenta_acumulada_activa=True)

    items = [{"producto_id": p.pk, "cantidad": 2} for p in (menu, barato, sopa, especial)]
    pedido = crear_pedido(cliente=con_acuerdo, items=items)
    precios = {d.producto_id: d.precio_unitario for d in pedido.detalles.all()}
    chk("Con acuerdo: menú con el descuento", precios[menu.pk] == Decimal("12000"), str(precios[menu.pk]))
    chk("Con acuerdo: el descuento aplica a cada menú", precios[barato.pk] == Decimal("8000"))
    chk("Con acuerdo: sopa y especial a su precio",
        precios[sopa.pk] == Decimal("4000") and precios[especial.pk] == Decimal("20000"))
    chk("Total = suma de subtotales", pedido.total == Decimal("88000"), str(pedido.total))
    pedido_normal = crear_pedido(cliente=normal, items=[{"producto_id": menu.pk, "cantidad": 1}])
    chk("Sin acuerdo: precio normal", pedido_normal.total == Decimal("14000"))

    # Bandeja: mismo descuento. Al subir el precio, el acuerdo sube solo.
    bandeja = Producto.objects.create(nombre="Bandeja menu 91", categoria=categoria, precio=Decimal("12000"))
    pedido_bandeja = crear_pedido(cliente=con_acuerdo, items=[{"producto_id": bandeja.pk, "cantidad": 1}])
    chk("Con acuerdo: bandeja con el descuento", pedido_bandeja.total == Decimal("10000"), str(pedido_bandeja.total))
    chk("Sin acuerdo: bandeja a su precio",
        crear_pedido(cliente=normal, items=[{"producto_id": bandeja.pk, "cantidad": 1}]).total == Decimal("12000"))
    Producto.objects.filter(pk=menu.pk).update(precio=Decimal("15000"))
    chk("Si sube el menú, el precio con acuerdo sube solo",
        crear_pedido(cliente=con_acuerdo, items=[{"producto_id": menu.pk, "cantidad": 1}]).total == Decimal("13000"))

    # Precio especial: más barato que el descuento y fijo aunque suba el menú.
    ce.post("/clientes/nuevo/", {
        "nombre_o_referencia": f"{P} Apto especial", "telefono": "", "precio_menu_acordado": "11000", "observaciones": "",
    })
    especial_cli = Cliente.objects.filter(nombre_o_referencia=f"{P} Apto especial").first()
    chk("Con precio acordado queda como cliente con acuerdo",
        especial_cli is not None and especial_cli.tiene_acuerdo and especial_cli.precio_menu_acordado == Decimal("11000"))
    chk("El precio acordado se ve al editar",
        "precio_menu_acordado" in ce.get(f"/clientes/{especial_cli.pk}/editar/").content.decode())
    chk("Precio especial: el menú queda fijo aunque suba",
        crear_pedido(cliente=especial_cli, items=[{"producto_id": menu.pk, "cantidad": 1}]).total == Decimal("11000"))
    chk("Precio especial: la bandeja sigue con el descuento",
        crear_pedido(cliente=especial_cli, items=[{"producto_id": bandeja.pk, "cantidad": 1}]).total == Decimal("10000"))
    ce.post("/clientes/nuevo/", {
        "nombre_o_referencia": f"{P} Apto cero", "telefono": "", "precio_menu_acordado": "0", "observaciones": "",
    })
    chk("Precio acordado en cero → rechazado",
        not Cliente.objects.filter(nombre_o_referencia=f"{P} Apto cero").exists())
    Producto.objects.filter(pk=menu.pk).update(precio=Decimal("14000"))

    # Bot: el resumen muestra lo que luego se cobra.
    armado = BorradorPedido(items=[
        {"producto_id": menu.pk, "precio_unitario": "14000"},
        {"producto_id": especial.pk, "precio_unitario": "20000"},
    ])
    _aplicar_precio_acordado(armado, con_acuerdo.pk)
    _aplicar_precio_acordado(armado, con_acuerdo.pk)  # el bot lo recalcula en cada paso
    chk("Borrador del bot: un solo descuento y especial a su precio",
        Decimal(armado.items[0]["precio_unitario"]) == Decimal("12000")
        and Decimal(armado.items[1]["precio_unitario"]) == Decimal("20000"), armado.items)
    armado = BorradorPedido(items=[{"producto_id": menu.pk, "precio_unitario": "14000"}])
    _aplicar_precio_acordado(armado, normal.pk)
    chk("Borrador del bot sin acuerdo: precio normal", armado.items[0]["precio_unitario"] == "14000")

    # Bot: se carga al confirmar; con medio de pago, no.
    conv = Conversacion.objects.create(numero="573009990091", cliente_id=con_acuerdo.pk)
    linea = {"producto_id": menu.pk, "nombre": "Menú 91", "cantidad": 1,
             "precio_unitario": "12000", "observaciones": ""}
    saldo_antes = con_acuerdo.saldo_pendiente
    bot = confirmar_borrador(borrador=BorradorPedido.objects.create(
        conversacion=conv, cliente_id=con_acuerdo.pk, items=[linea]))
    con_acuerdo.refresh_from_db()
    chk("Bot con cuenta: se carga solo al confirmar",
        con_acuerdo.saldo_pendiente == saldo_antes + Decimal("12000"), str(con_acuerdo.saldo_pendiente))
    metodo = MetodoPago.objects.filter(estado="activo").first()
    confirmar_borrador(borrador=BorradorPedido.objects.create(
        conversacion=conv, cliente_id=con_acuerdo.pk, items=[linea], metodo_pago_id=metodo.pk))
    con_acuerdo.refresh_from_db()
    chk("Bot con medio de pago: no se carga", con_acuerdo.saldo_pendiente == saldo_antes + Decimal("12000"))

    # Lista: botón de un toque, sin doble cargo.
    en_cuenta, pasables = cuenta_de_pedidos(list(
        Pedido.objects.select_related("cliente").filter(pk__in=[pedido.pk, bot.pk])
    ))
    chk("Lista: distingue «En cuenta» de «A cuenta»", en_cuenta == {bot.pk} and pasables == {pedido.pk})
    accion = f"/pedidos/{pedido.pk}/pasar-a-cuenta/"
    chk("Encargado ve el botón «A cuenta»", accion in ce.get("/pedidos/").content.decode())
    chk("Cocinero no ve el botón «A cuenta»", accion not in cc.get("/pedidos/").content.decode())
    r = ce.post(accion, {"next": "/pedidos/"})
    chk("«A cuenta» vuelve a la lista", r.status_code == 302 and r.url == "/pedidos/", str(r.status_code))
    con_acuerdo.refresh_from_db()
    chk("«A cuenta» suma el pedido al saldo",
        con_acuerdo.saldo_pendiente == saldo_antes + Decimal("100000"), str(con_acuerdo.saldo_pendiente))
    ce.post(accion, {"next": "/pedidos/"})
    con_acuerdo.refresh_from_db()
    chk("Segundo toque no carga doble", con_acuerdo.saldo_pendiente == saldo_antes + Decimal("100000"))
    chk("Cuenta consistente tras los cargos", *invariante_cuenta(con_acuerdo))

    S["ca"].post(f"/pedidos/{bot.pk}/cancelar/")
    con_acuerdo.refresh_from_db()
    chk("Cancelar revierte el cargo del bot",
        con_acuerdo.saldo_pendiente == saldo_antes + Decimal("88000"), str(con_acuerdo.saldo_pendiente))
    chk("Cuenta consistente tras cancelar", *invariante_cuenta(con_acuerdo))

    # Filtro «Sin pagar» de la lista de pedidos.
    from apps.pedidos.services import pedidos_sin_pagar

    linea = [{"producto_id": sopa.pk, "cantidad": 1}]
    debe = crear_pedido(cliente=normal, items=linea)
    parcial = crear_pedido(cliente=normal, items=linea)
    pagado = crear_pedido(cliente=normal, items=linea)
    cancelado = crear_pedido(cliente=normal, items=linea)
    metodo = MetodoPago.objects.filter(estado=MetodoPago.Estado.ACTIVO).first()
    registrar_pago_pedido(pedido=parcial, metodo_pago=metodo, valor=Decimal("1000"))
    registrar_pago_pedido(pedido=pagado, metodo_pago=metodo, valor=Decimal("4000"))
    S["ca"].post(f"/pedidos/{cancelado.pk}/cancelar/")
    ids = {debe.pk, parcial.pk, pagado.pk, cancelado.pk, pedido.pk}
    faltan = dict(pedidos_sin_pagar(Pedido.objects.filter(pk__in=ids)).values_list("pk", "falta"))
    chk("Sin pagar: trae lo que debe y cuánto le falta",
        faltan == {debe.pk: Decimal("4000"), parcial.pk: Decimal("3000")}, str(faltan))
    r = ce.get(f"/pedidos/?pago=sin_pagar&fecha=todas&q={normal.nombre_o_referencia}")
    chk("Sin pagar: la lista muestra solo esos pedidos",
        r.status_code == 200 and {debe.pk, parcial.pk} <= {p.pk for p in r.context["pedidos"]}
        and not {pagado.pk, cancelado.pk} & {p.pk for p in r.context["pedidos"]})
    chk("Sin pagar: muestra lo que falta por cobrar", "Falta" in r.content.decode())
    chk("Sin pagar: el filtro se ve en gestión", "pago=sin_pagar" in ce.get("/pedidos/").content.decode())
    chk("Sin pagar: cocina no ve el botón", "pago=sin_pagar" not in cc.get("/pedidos/").content.decode())
    r = cc.get("/pedidos/?pago=sin_pagar&fecha=todas")
    chk("Sin pagar: a cocina no se le aplica ni le muestra lo que falta",
        r.status_code == 200 and not r.context["pago_sel"] and "ped-falta" not in r.content.decode())

    # Vueltas y saldo a favor: lo que le debemos al cliente, atado a su pedido.
    from apps.pagos.models import SaldoAFavor

    r = ce.post(f"/pagos/le-debemos/pedido/{pagado.pk}/anotar/", {
        "tipo": "vueltas", "valor": "3000", "metodo_pago": metodo.pk, "nota": "Se nos olvidó",
    })
    saldo = SaldoAFavor.objects.filter(pedido_id=pagado.pk).first()
    chk("Le debemos: queda anotado con su pedido y su cliente",
        r.status_code == 302 and saldo is not None and saldo.cliente_id == normal.pk and saldo.valor == 3000)
    r = ce.post(f"/pagos/le-debemos/pedido/{pagado.pk}/anotar/", {"tipo": "vueltas", "valor": "0", "metodo_pago": metodo.pk})
    chk("Le debemos: valor cero no se anota", SaldoAFavor.objects.filter(pedido_id=pagado.pk).count() == 1)
    r = ce.get("/pagos/le-debemos/")
    chk("Le debemos: sale en la lista con el total",
        r.status_code == 200 and saldo.pk in {s.pk for s in r.context["saldos"]} and r.context["total"] >= 3000)
    chk("Le debemos: se ve en la ficha del cliente", "Le debemos" in ce.get(f"/clientes/{normal.pk}/").content.decode())
    chk("Le debemos: el enlace está en Pagos", "/pagos/le-debemos/" in ce.get("/pagos/").content.decode())
    chk("Le debemos: cocina no entra a la lista", cc.get("/pagos/le-debemos/").status_code == 403)
    chk("Le debemos: cocina no puede anotar",
        cc.post(f"/pagos/le-debemos/pedido/{pagado.pk}/anotar/", {"tipo": "vueltas", "valor": "1000", "metodo_pago": metodo.pk}).status_code == 403)
    html = ce.get(f"/pedidos/{debe.pk}/").content.decode()
    chk("Le debemos: otro pedido del cliente ofrece descontarlo", f"/pagos/le-debemos/{saldo.pk}/usar/" in html)
    r = cc.get("/pedidos/cocina/")
    comanda = next(p for col in r.context["columnas"] for p in col["pedidos"] if p.pk == debe.pk)
    chk("Le debemos: cocina lo ve en el pedido siguiente del cliente", comanda.le_debemos == 3000)
    chk("Cocina ve el detalle del pedido sin los datos de saldo", "/pagos/le-debemos/" not in cc.get(f"/pedidos/{debe.pk}/").content.decode())
    ce.post(f"/pagos/le-debemos/{saldo.pk}/usar/", {"pedido": debe.pk})
    saldo.refresh_from_db()
    chk("Le debemos: descontar paga el otro pedido y salda el registro",
        saldo.estado == "saldado" and saldo_pedido(debe) == Decimal("1000")
        and Pago.objects.filter(pedido=debe, valor=3000, metodo_pago=metodo).exists())
    otro = SaldoAFavor.objects.create(pedido_id=pagado.pk, cliente_id=normal.pk, metodo_pago_id=metodo.pk, valor=Decimal("2000"))
    ce.post(f"/pagos/le-debemos/{otro.pk}/entregar/")
    otro.refresh_from_db()
    chk("Le debemos: guarda cuánto se entregó y cuándo", otro.entregado == 2000 and otro.entregado_en is not None)
    efectivo = MetodoPago.objects.filter(nombre__icontains="efectivo").first()
    if efectivo:
        from apps.pagos.caja import resumen_caja

        negocio = "rapidas" if es_de_rapidas(pagado) else "restaurante"
        antes = resumen_caja(HOY, negocio)
        hecho = SaldoAFavor.objects.create(pedido_id=pagado.pk, cliente_id=normal.pk, metodo_pago_id=efectivo.pk, valor=Decimal("1500"))
        despues = resumen_caja(HOY, negocio)
        chk("Cierre: muestra lo que quedamos debiendo en efectivo",
            despues["debidas_hoy"] - antes["debidas_hoy"] == Decimal("1500")
            and despues["efectivo"] == antes["efectivo"], f"{antes['debidas_hoy']} → {despues['debidas_hoy']}")
        ce.post(f"/pagos/le-debemos/{hecho.pk}/entregar/")
        final = resumen_caja(HOY, negocio)
        chk("Cierre: muestra lo entregado y no cambia las cuentas",
            final["pagadas_hoy"] - antes["pagadas_hoy"] == Decimal("1500")
            and final["efectivo"] == antes["efectivo"] and final["total_ingresos"] == antes["total_ingresos"])
        html = ce.get(f"/pagos/cierre/?fecha={HOY}&negocio={negocio}").content.decode()
        chk("Cierre: la pantalla lo explica", "Quedamos debiendo este día" in html and "caja-cuadre__explica" in html)
    chk("Le debemos: entregar lo cierra sin crear pagos", otro.estado == "saldado" and Pago.objects.filter(pedido=pagado).count() == 1)
    r = ce.get("/pagos/le-debemos/?ver=cerrados")
    chk("Le debemos: lo saldado queda en el historial", otro.pk in {s.pk for s in r.context["saldos"]})
    erro = SaldoAFavor.objects.create(pedido_id=pagado.pk, cliente_id=normal.pk, metodo_pago_id=metodo.pk, valor=Decimal("2000"))
    ce.post(f"/pagos/le-debemos/{erro.pk}/anular/")
    erro.refresh_from_db()
    chk("Le debemos: lo anotado por error se anula", erro.estado == "anulado")

    # «Yo aviso cuando lo manden»: al final de la fila, sin atrasarse.
    from apps.pedidos.entrega import espera_aviso

    r = cc.post(f"/pedidos/{parcial.pk}/esperar-aviso/")
    parcial.refresh_from_db()
    chk("Espera aviso: queda marcado desde el pedido", r.status_code == 302 and espera_aviso(parcial.observaciones))
    columna = next(c for c in cc.get("/pedidos/cocina/").context["columnas"] if c["estado"] == Pedido.Estado.RECIBIDO)
    comanda = next(p for p in columna["pedidos"] if p.pk == parcial.pk)
    chk("Espera aviso: va de último, sin turno y sin atraso",
        columna["pedidos"][-1].pk == parcial.pk and comanda.turno is None and comanda.nivel == "normal")
    chk("Espera aviso: cocina ve el botón", f"/pedidos/{parcial.pk}/ya-aviso/" in cc.get("/pedidos/cocina/").content.decode())
    r = cc.get("/pedidos/?aviso=1&fecha=todas")
    chk("Espera aviso: el filtro de la lista lo trae", parcial.pk in {p.pk for p in r.context["pedidos"]})
    cambiar_estado(parcial, Pedido.Estado.EN_PREPARACION)
    cambiar_estado(parcial, Pedido.Estado.LISTO)
    parcial.refresh_from_db()
    chk("Espera aviso: sigue marcado estando listo", espera_aviso(parcial.observaciones))
    cc.post(f"/pedidos/{parcial.pk}/ya-aviso/")
    parcial.refresh_from_db()
    chk("Espera aviso: al avisar pasa a lo más pronto posible",
        not espera_aviso(parcial.observaciones) and "Lo más pronto posible" in parcial.observaciones)


def main():
    print("ZeraGest · prueba de sistema contra la BD de desarrollo")
    inv_antes = _entorno.inventario()
    foto = foto_bd()
    sesiones_antes = set(Session.objects.values_list("session_key", flat=True))
    rep_antes = rep.reporte_financiero(desde=HOY, hasta=HOY)
    pendientes_reales = Envio.objects.filter(estado="pendiente").count() + \
        EventoWhatsApp.objects.filter(procesado=False).count()
    if pendientes_reales:
        print("✘ Hay eventos/envíos de WhatsApp reales pendientes; no se ejecuta la prueba para no procesarlos.")
        return 2

    secciones = [prueba_usuarios_y_auth, prueba_productos, prueba_clientes, prueba_pedidos,
                 prueba_pagos, prueba_gastos, prueba_notificaciones,
                 lambda: prueba_reportes(rep_antes), prueba_preferencias, prueba_whatsapp, prueba_interfaz,
                 prueba_mejoras_operacion,
                 prueba_precio_acordado_y_cuenta,
                 prueba_rutas]
    try:
        for fn in secciones:
            try:
                fn()
            except Exception:  # noqa: BLE001
                chk("La sección terminó sin excepción", False, traceback.format_exc(limit=4))
    finally:
        seccion("Limpieza de datos de prueba")
        try:
            borrado = limpiar(foto, sesiones_antes)
            print("  filas borradas:", ", ".join(f"{t}={n}" for t, n in borrado.items()))
        except Exception:  # noqa: BLE001
            chk("Limpieza sin errores", False, traceback.format_exc())
        inv_despues = _entorno.inventario()
        dif = {t: (inv_antes.get(t), inv_despues.get(t)) for t in inv_despues if inv_antes.get(t) != inv_despues.get(t)}
        chk("Conteo de filas de TODAS las tablas igual que antes", not dif, dif)
        cambiadas = [t for t, (mx, h) in foto.items() if t != "django_session" and huella(t, _modelos_por_tabla()[t]._meta.pk.column, mx) != h]
        chk("Ninguna fila preexistente fue modificada (huella md5)", not cambiadas, cambiadas)

    total = len(RESULTADOS)
    fallos = [r for r in RESULTADOS if not r[2]]
    print("\n" + "=" * 70)
    print(f"RESULTADO: {total - len(fallos)}/{total} verificaciones OK")
    if fallos:
        print("\nFALLOS:")
        for sec, nombre, _, det in fallos:
            print(f"  ✘ [{sec}] {nombre}\n      {str(det)[:600]}")
    if ADVERTENCIAS:
        print("\nHALLAZGOS (no rompen la prueba, pero conviene revisarlos):")
        for a in ADVERTENCIAS:
            print(f"  ⚠ {a}")
    return 1 if fallos else 0


if __name__ == "__main__":
    raise SystemExit(main())
