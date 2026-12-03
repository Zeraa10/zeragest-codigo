#!/bin/bash
# Reinicio diario de WAHA (motor WEBJS = un Chrome con WhatsApp Web adentro).
# Tras muchos días encendido, ese Chrome puede quedarse «colgado»: WAHA sigue
# respondiendo OK pero los mensajes no salen ni entran todos (pasó el 19 nov
# 2026). Reiniciarlo de madrugada lo deja limpio; la sesión se conserva en el
# volumen waha_sessions, así que NO hay que volver a escanear el QR.
#
# Si al volver la sesión no queda en WORKING, el webhook `session.status`
# avisa a los administradores en la campana / push.
#
# Cron (después del backup de las 3 am y antes de abrir):
#   30 4 * * * bash /opt/zeragest/deploy/reiniciar_waha.sh >> /opt/zeragest/backups/waha_reinicio.log 2>&1
set -euo pipefail

PROYECTO_DIR="/opt/zeragest"
cd "$PROYECTO_DIR"

echo "[$(date '+%Y-%m-%d %H:%M:%S')] Reiniciando WAHA..."
docker compose restart waha
echo "[$(date '+%Y-%m-%d %H:%M:%S')] Listo."
