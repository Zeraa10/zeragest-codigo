"""Genera el par de claves VAPID para las notificaciones push.

    python manage.py generar_claves_push

Imprime las tres líneas para pegar en el .env (una sola vez: si se cambian,
cada dispositivo tiene que volver a activar las notificaciones). La clave
privada es un secreto: no se sube a Git ni se comparte.
"""
from django.core.management.base import BaseCommand

from apps.notificaciones.push import generar_claves_vapid


class Command(BaseCommand):
    help = "Genera las claves VAPID de las notificaciones push (para el .env)."

    def handle(self, *args, **opciones):
        publica, privada = generar_claves_vapid()
        self.stdout.write("Pega estas líneas en tu .env y reinicia el servidor:\n")
        self.stdout.write(f"VAPID_PUBLIC_KEY={publica}")
        self.stdout.write(f"VAPID_PRIVATE_KEY={privada}")
        self.stdout.write("VAPID_EMAIL=tu-correo@ejemplo.com")
