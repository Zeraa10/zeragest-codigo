#!/bin/sh
set -e

# Solo junta los estáticos para que Caddy los sirva. Deliberadamente NO
# corre `migrate` aquí: las migraciones se ejecutan a mano, con autorización,
# nunca automático al levantar el contenedor.
python manage.py collectstatic --noinput

exec "$@"
