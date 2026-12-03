"""
Utilidades de seguridad del inicio de sesión (usadas por django-axes).

¿Por qué hace falta? En producción Django corre detrás de Caddy, así que
`REMOTE_ADDR` siempre es la IP interna de Caddy (la misma para TODOS los
visitantes). Si axes usara esa IP, no podría distinguir a un atacante de un
usuario legítimo. Caddy reenvía la IP real del visitante en la cabecera
`X-Forwarded-For`; cuando el origen no es un proxy de confianza, Caddy
reemplaza esa cabecera por la IP real, así que un atacante no puede falsearla.
"""
from django.conf import settings


def ip_cliente(request) -> str | None:
    """IP real del visitante para contar los intentos fallidos de login.

    - Detrás de proxy (producción): el último valor de `X-Forwarded-For`, que
      es el que añadió Caddy (los anteriores los podría inventar el cliente).
    - Sin proxy (desarrollo con runserver): `REMOTE_ADDR`.
    """
    meta = getattr(request, "META", {}) or {}
    if getattr(settings, "SEGURIDAD_DETRAS_DE_PROXY", False):
        reenviada = meta.get("HTTP_X_FORWARDED_FOR", "")
        ips = [ip.strip() for ip in reenviada.split(",") if ip.strip()]
        if ips:
            return ips[-1]
    return meta.get("REMOTE_ADDR")
