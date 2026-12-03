# ZeraGest

**Sistema de gestión para un restaurante real, con bot de WhatsApp que toma pedidos con IA.**
Proyecto productivo SENA · Django 6 · PostgreSQL 18 · Docker · Oracle Cloud · **en producción desde noviembre de 2026**.

> Este repositorio tiene el **código completo** del sistema que corre en producción, publicado sin el historial de desarrollo y sin datos del negocio: los números de pago y las direcciones se reemplazaron por datos ficticios, y la guía del servidor real no se publica (Ley 1581 de protección de datos). Con gusto hago una demostración en vivo.

---

## El problema

Un restaurante de almuerzos y comidas rápidas recibía los pedidos por WhatsApp, los anotaba en papel y llevaba en cuadernos las cuentas de los clientes que pagan cada quincena. En hora pico se perdían pedidos, se cobraba de más o de menos y nadie sabía con certeza cuánto se había ganado en el día.

## La solución

| Módulo | Qué resuelve |
|---|---|
| **Bot de WhatsApp** | Toma pedidos por chat las 24 horas: muestra el menú del momento, entiende mensajes libres («2 menús del 1, uno sin sopa, pago con Nequi»), confirma con el cliente y envía el pedido a cocina. También entiende **notas de voz** y recibe **comprobantes de pago**. |
| **Pedidos y cocina** | Pantalla de cocina para tablet con los estados *recibido → en preparación → listo → entregado*, protegida contra toques dobles en hora pico. |
| **Pagos y cuentas** | Pagos por varios medios, pago dividido, vueltas, **cuentas acumuladas** con abonos y recordatorios automáticos de saldo los días 1 y 15. |
| **Cierre de caja** | Cierre diario en dos pasos: lo que debe haber en cada medio de pago y conteo del efectivo, con los gastos del día descontados automáticamente. |
| **Gastos** | Categorías fijas del negocio, gastos repartidos en varios días y gastos pagados desde la base o desde la utilidad. |
| **Reportes** | Ventas por franja horaria, productos más vendidos, medios de pago y utilidad, con exportación a Excel y carga del histórico del año desde Excel. |
| **Panel WhatsApp Web** | El personal puede leer y responder los chats y tomar una conversación del bot cuando hace falta. |
| **Notificaciones** | Campana en la app, notificaciones push al celular y monitoreo de errores que avisa a los administradores. |
| **Transversal** | Roles y permisos, bloqueo por fuerza bruta, recuperación de contraseña, español e inglés, 6 temas visuales, moneda configurable y páginas legales. |

## Capturas

> Datos de demostración inventados: ningún cliente real.

| Panel | Cocina (tablet) |
|---|---|
| ![Panel](docs/capturas/panel.png) | ![Cocina](docs/capturas/cocina.png) |
| **WhatsApp: el bot atiende el chat** | **Cierre de caja** |
| ![WhatsApp](docs/capturas/whatsapp.png) | ![Cierre de caja](docs/capturas/cierre-caja.png) |
| **Pedidos del día** | **Reportes por franja** |
| ![Pedidos](docs/capturas/pedidos.png) | ![Reportes](docs/capturas/reportes.png) |

<p align="center"><img src="docs/capturas/movil-panel.png" alt="Panel en celular" width="260"></p>

## Arquitectura

```mermaid
flowchart LR
    subgraph Cliente
        WA[WhatsApp del cliente]
    end
    subgraph VM["VM Oracle Cloud (Docker Compose)"]
        CADDY[Caddy<br/>HTTPS automático]
        WAHA[WAHA<br/>WhatsApp HTTP API]
        DJ[Django + Gunicorn<br/>web + webhook]
        WK[wa_worker<br/>proceso en bucle]
        DB[(PostgreSQL 18)]
    end
    subgraph Externos
        IA[Claude Haiku<br/>interpreta pedidos]
        WH[Whisper local<br/>notas de voz]
    end
    PERSONAL[Personal del restaurante<br/>navegador / tablet / celular] --> CADDY --> DJ
    WA <--> WAHA
    WAHA -- webhook --> DJ
    DJ -- guarda evento --> DB
    WK -- lee eventos / cola de envíos --> DB
    WK -- envía mensajes --> WAHA
    WK -.-> IA
    WK -.-> WH
```

### Bandeja + worker (sin Celery ni Redis)

El webhook **solo guarda** el mensaje entrante y responde enseguida. Un proceso aparte (`wa_worker`) recorre la bandeja cada 2 segundos y se encarga de:

1. **Agrupar** los mensajes que el cliente manda por partes («menú 1»… «y un jugo») y leerlos como uno solo.
2. **Orquestar** la conversación con una máquina de estados (eligiendo, confirmando, pidiendo apartamento, esperando comprobante…).
3. **Despachar** la cola de envíos con reintentos.
4. Correr un **watchdog** que libera pedidos abandonados, recuerda comprobantes pendientes, vigila la sesión de WhatsApp y envía los recordatorios de saldo.

Así el webhook nunca se cae por una respuesta lenta de la IA, y un error en un mensaje no detiene a los demás. → [`wa_worker`](apps/whatsapp_bot/management/commands/wa_worker.py)

### La IA interpreta, la base de datos decide

La IA (Claude Haiku) **solo traduce** el mensaje libre a una estructura: qué productos, cuántos, con qué observaciones y cómo paga. **Nunca pone precios.** Los precios, los descuentos y el total los calcula el servicio `crear_pedido` a partir de la base de datos. Además, el cliente siempre confirma antes de que el pedido llegue a cocina. → [`ia.py`](apps/whatsapp_bot/ia.py) y `_resolver_items` en [`services.py`](apps/whatsapp_bot/services.py)

El menú, los horarios y las respuestas frecuentes funcionan **sin IA**, con reglas, para mantener bajo el costo por pedido.

## Decisiones técnicas destacadas

- **Lógica de negocio en servicios**, no en vistas: `crear_pedido`, `cambiar_estado`, `registrar_pago_pedido`, `registrar_abono_cuenta`… Las vistas, el bot y los comandos usan el mismo servicio. → [`apps/pedidos/services.py`](apps/pedidos/services.py)
- **Transacciones y bloqueo de filas** (`select_for_update`) en todo lo que mueve dinero o estados. Dos tablets que tocan «Listo» al mismo tiempo no hacen avanzar el pedido dos pasos. → `cambiar_estado` en [`apps/pedidos/services.py`](apps/pedidos/services.py)
- **Notificaciones después del commit** (`transaction.on_commit`): si el pago se revierte, no sale el aviso, y si el aviso falla, no se revierte el pago.
- **Esquema de negocio en SQL versionado**: las 12 tablas de negocio se diseñaron primero en PostgreSQL (`managed = False` en Django), los cambios van en scripts fechados (`database/2026-11-05_*.sql`) y las vistas de PostgreSQL alimentan los reportes. Las tablas de soporte (bot, push, cierres) sí usan migraciones de Django.
- **No se borra nada con historial**: pedidos, clientes y productos cambian de `estado`. Un lote histórico mal cargado se anula, no se elimina.
- **Consistencia de saldos**: pagos, movimientos de cuenta y `cliente.saldo_pendiente` se actualizan juntos en la misma transacción.
- **Seguridad**: bloqueo por fuerza bruta (django-axes), ruta del admin configurable, secretos solo en variables de entorno, HTTPS con Caddy y permisos por rol (administrador, encargado de pedidos, cocinero).

## Calidad

| | |
|---|---|
| Pruebas automatizadas | **1.564** pruebas unitarias y de integración (`manage.py test`) |
| Prueba de sistema | Script de punta a punta contra la base de desarrollo que se limpia solo (~280 verificaciones) |
| Revisión responsive | 390, 820, 1180 y 1440 px de ancho |
| Tamaño | 12 apps Django · ~50.000 líneas de Python · 82 plantillas · 179 commits en el repositorio privado |
| Bitácora | Cada mejora queda registrada con su problema, causa y solución |

Buena parte de las pruebas del bot salen de **conversaciones reales**: cada malentendido detectado en producción se convierte primero en una prueba que falla y después se corrige.

## Despliegue

- VM ARM en **Oracle Cloud** con **Docker Compose**: `django`, `wa_worker`, `db`, `waha` y `caddy`, con una red interna para que la base de datos no quede expuesta.
- **HTTPS automático** con Caddy y dominio propio.
- **Backups diarios** de PostgreSQL con copia fuera de la VM.
- Reinicio programado de la sesión de WhatsApp y alertas si la sesión se cae.

Ver [`docker-compose.yml`](docker-compose.yml), [`Dockerfile`](Dockerfile) y [`deploy/`](deploy/).

## Stack

**Backend:** Python 3.12 · Django 6.1 · PostgreSQL 18 · Gunicorn
**Frontend:** plantillas Django · CSS por capas (tokens, componentes, temas) · JavaScript sin frameworks · Web Push
**Bot:** WAHA · Anthropic API (Claude Haiku) · Whisper local · máquina de estados propia
**Infraestructura:** Docker Compose · Caddy · Oracle Cloud · DuckDNS · cron para backups
**Herramientas:** Git/GitHub · VS Code · Playwright (capturas) · openpyxl (Excel) · polib (i18n)

## Mi rol

Diseño, desarrollo y despliegue de principio a fin: entrevistas con la dueña del restaurante, modelo de datos, backend, interfaz, bot, infraestructura, soporte en producción y mejora continua a partir de los chats reales.

---

## Ejecutar en local

### Arquitectura de datos

El esquema PostgreSQL **ya existe** y ZeraGest se conecta a él directamente:

- Los modelos de negocio usan `managed = False` y conservan su `db_table`.
- **Nunca** se ejecuta `makemigrations` / `migrate` sobre modelos de negocio.
- La autenticación usa la tabla `usuarios_usuario` (migraciones internas de Django sí aplican ahí).
- El script de referencia del esquema está en [`database/zeragest_schema.sql`](database/zeragest_schema.sql); los cambios posteriores a tablas de negocio van como scripts fechados en la misma carpeta.
- Las tablas de **soporte** (bot, suscripciones push, cierres de caja, histórico) sí se crean con migraciones de Django: `whatsapp_bot`, `notificaciones`, `pagos`, `reportes` y `usuarios`.

### Puesta en marcha

```powershell
# 1. Clonar
git clone <URL-del-repo> zeragest
cd zeragest

# 2. Entorno virtual
python -m venv venv
.\venv\Scripts\Activate

# 3. Dependencias
pip install -r requirements.txt

# 4. Variables de entorno
copy .env.example .env
#   edita .env con SECRET_KEY y los datos reales de PostgreSQL

# 5. Verificar y arrancar
python manage.py check
python manage.py runserver
```

- App: http://127.0.0.1:8000/
- Admin: http://127.0.0.1:8000/admin/

La base de datos PostgreSQL con el esquema ZeraGest debe estar creada y accesible antes de arrancar.
Para crear el primer usuario administrador: `python manage.py createsuperuser`.

### Internacionalización (ES/EN)

El español es el idioma fuente. El catálogo de inglés se gestiona con un script propio
(sin depender de `gettext`/`xgettext`, que no está en Windows):

```powershell
python scripts/traducciones.py extraer    # actualiza locale/en/LC_MESSAGES/django.po
python scripts/traducciones.py compilar    # genera django.mo
```

### Pruebas

```powershell
# Pruebas unitarias (hay que nombrar cada app)
python manage.py test apps.clientes.tests apps.gastos.tests apps.legal.tests apps.notificaciones.tests apps.pagos.tests apps.pedidos.tests apps.preferencias.tests apps.productos.tests apps.reportes.tests apps.usuarios.tests apps.whatsapp.tests apps.whatsapp_bot.tests

# Prueba de sistema de toda la app contra la BD de desarrollo (borra lo que crea)
python testeo/sistema.py
```

Detalles en [`testeo/README.md`](testeo/README.md).

### Estructura del proyecto

```
config/            Configuración Django (settings, urls, wsgi/asgi)
apps/              Apps del dominio (usuarios, clientes, productos, pedidos,
                   pagos, gastos, reportes, whatsapp, whatsapp_bot,
                   notificaciones, preferencias, legal)
templates/         Plantillas (base.html + carpeta por módulo)
static/            CSS, JS e imágenes (identidad visual del logo ZeraGest)
locale/            Catálogo de traducción en inglés
database/          Script SQL del esquema y cambios fechados
deploy/            Caddyfile, backup.sh y reinicio programado de WAHA
docs/capturas/     Capturas con datos de demostración
testeo/            Prueba de sistema e inventario de la BD
scripts/           Utilidades (gestor de traducciones)
```

---

📄 Proyecto productivo SENA, 2026. © Zeraa10. Todos los derechos reservados: el código se puede leer y estudiar, pero no reutilizar en otros proyectos sin permiso.
