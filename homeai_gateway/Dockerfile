FROM python:3.12-alpine

LABEL \
    io.hass.version="0.1.0" \
    io.hass.type="addon" \
    io.hass.arch="aarch64|amd64"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN pip install --no-cache-dir aiohttp==3.11.18

WORKDIR /app
COPY server.py /app/server.py

CMD ["python", "/app/server.py"]

