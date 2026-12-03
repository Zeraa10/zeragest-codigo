#!/bin/bash
# Backup diario de ZeraGest: base de datos + media; sesión de WAHA, semanal.
# La copia fuera de la VM se descarga aparte (script privado, no publicado).
#
# Uso: se corre desde la VM de Oracle Cloud, en el directorio donde está
# docker-compose.yml (ajusta PROYECTO_DIR si lo pones en otro lado).
# Prográmalo con cron, por ejemplo a las 3 am (hora de baja actividad):
#   0 3 * * * bash /opt/zeragest/deploy/backup.sh >>/opt/zeragest/backups/backup.log 2>&1
set -euo pipefail

PROYECTO_DIR="/opt/zeragest"
BACKUP_DIR="$PROYECTO_DIR/backups"
DIAS_A_CONSERVAR=14
FECHA=$(date +%Y%m%d_%H%M%S)

cd "$PROYECTO_DIR"
mkdir -p "$BACKUP_DIR"

# Usuario/base se leen DENTRO del contenedor (POSTGRES_USER/POSTGRES_DB), no
# con `source .env`: el .env tiene valores con espacios que bash no puede
# cargar como script.
echo "[$FECHA] Respaldando base de datos..."
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' | gzip > "$BACKUP_DIR/db_$FECHA.sql.gz"

# La sesión de WAHA pesa varios GB (casi todo es caché de fotos y archivos de
# los chats) y cambia poco: se respalda una vez por semana. Se hace cuando no
# hay una copia de los últimos 7 días, así que si un día falla, el siguiente
# lo vuelve a intentar. Con 14 días conservados quedan dos copias.
if find "$BACKUP_DIR" -maxdepth 1 -name 'waha_sessions_*.tar.gz' -mtime -7 | grep -q .; then
    echo "[$FECHA] Sesión de WAHA: ya hay copia de esta semana, se omite."
else
    echo "[$FECHA] Respaldando sesión de WAHA (semanal)..."
    docker run --rm \
        -v zeragest_waha_sessions:/data:ro \
        -v "$BACKUP_DIR":/backup \
        alpine tar czf "/backup/waha_sessions_$FECHA.tar.gz" -C /data .
fi

echo "[$FECHA] Respaldando media (imágenes de menús, franjas y productos)..."
docker run --rm \
    -v zeragest_media_volume:/data:ro \
    -v "$BACKUP_DIR":/backup \
    alpine tar czf "/backup/media_$FECHA.tar.gz" -C /data .

echo "[$FECHA] Borrando backups de más de $DIAS_A_CONSERVAR días..."
find "$BACKUP_DIR" -type f -mtime "+$DIAS_A_CONSERVAR" -delete

echo "[$FECHA] Listo."
