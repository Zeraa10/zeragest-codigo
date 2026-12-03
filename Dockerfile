FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# libpq-dev + gcc: los necesita psycopg2-binary en Pillow/psycopg2 al
# compilar en arquitecturas donde no hay wheel binario (p. ej. ARM64 de
# Oracle Cloud Ampere A1, según la versión exacta de Python/Debian).
RUN apt-get update && apt-get install -y --no-install-recommends \
        libpq-dev gcc \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Modelo de Whisper para las notas de voz (small, ~480 MB; base entendía mal
# los pedidos en español): se descarga UNA vez al construir la imagen y queda
# dentro; en marcha nunca usa internet (OFFLINE). Debe coincidir con
# WHATSAPP_AUDIO_MODELO del .env.
ARG WHISPER_MODELO=small
ENV HF_HOME=/opt/huggingface
RUN python -c "from faster_whisper import download_model; download_model('${WHISPER_MODELO}')"
ENV HF_HUB_OFFLINE=1

COPY . .

RUN chmod +x entrypoint.sh

ENTRYPOINT ["./entrypoint.sh"]
CMD ["gunicorn", "config.wsgi:application", "--bind", "0.0.0.0:8000", "--workers", "3"]
