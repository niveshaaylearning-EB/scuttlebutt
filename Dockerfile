# Scuttlebutt Portal: one container running the web app and its background jobs (prices, Vahan, news, WhatsApp).
# Every key and password comes from the environment (EasyPanel > Environment); see .env.example for the names.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Kolkata \
    SB_HOST=0.0.0.0 \
    SB_PORT=8000 \
    SB_DATA_DIR=/data

# India time: deadlines, the 6 am Vahan read and market hours all go by the local clock
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app.py ./
COPY sbportal ./sbportal
COPY tools ./tools

# runs as an ordinary user; /data keeps the session key, uploads and the outside-site counts (mount a volume there)
RUN useradd --create-home --uid 10001 portal \
    && mkdir -p /data \
    && chown portal:portal /data
USER portal
VOLUME ["/data"]

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/login', timeout=4)"

# behind EasyPanel's proxy: trust its X-Forwarded-* headers (set FORWARDED_ALLOW_IPS to the proxy's address to narrow it)
CMD ["sh", "-c", "exec uvicorn sbportal.main:app --host 0.0.0.0 --port ${SB_PORT} --proxy-headers --forwarded-allow-ips=\"${FORWARDED_ALLOW_IPS:-*}\""]
