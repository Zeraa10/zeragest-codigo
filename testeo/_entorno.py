"""Arranque común de los scripts de testeo.

Configura Django, permite el Client de pruebas (`testserver`) y desactiva la
redirección a HTTPS (solo en este proceso; no toca settings.py ni .env).
Se importa antes que cualquier modelo.
"""
import os
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
if str(RAIZ) not in sys.path:
    sys.path.insert(0, str(RAIZ))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

# La consola de Windows no siempre es UTF-8 (tildes, ✔/✘).
for flujo in (sys.stdout, sys.stderr):
    try:
        flujo.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

import django  # noqa: E402

django.setup()

from django.conf import settings  # noqa: E402
from django.test.utils import setup_test_environment  # noqa: E402

# Guarda el contexto de las plantillas en las respuestas del Client y usa el
# backend de correo en memoria (la prueba nunca envía correos reales).
setup_test_environment()

for host in ("testserver", "127.0.0.1", "localhost"):
    if host not in settings.ALLOWED_HOSTS:
        settings.ALLOWED_HOSTS.append(host)
settings.SECURE_SSL_REDIRECT = False
settings.SESSION_COOKIE_SECURE = False
settings.CSRF_COOKIE_SECURE = False

# Los 403/404 que la prueba provoca a propósito no deben ensuciar la salida.
import logging  # noqa: E402

for nombre in ("django.request", "django.security", "apps.whatsapp_bot", "apps.whatsapp_bot.ia"):
    logging.getLogger(nombre).setLevel(logging.CRITICAL)


def inventario():
    """{tabla: nº de filas} de todas las tablas que conoce Django (negocio,
    soporte del bot, auth, sesiones). Solo lectura."""
    from django.apps import apps
    from django.db import connection

    tablas = sorted({m._meta.db_table for m in apps.get_models()})
    existentes = set(connection.introspection.table_names())
    conteo = {}
    with connection.cursor() as cur:
        for t in tablas:
            if t in existentes:
                cur.execute(f'SELECT COUNT(*) FROM "{t}"')
                conteo[t] = cur.fetchone()[0]
    return conteo
