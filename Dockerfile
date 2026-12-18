FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    HOME=/home/app

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium \
    && useradd --create-home --uid 10001 --shell /usr/sbin/nologin app \
    && mkdir -p /home/app/.cache \
    && chown -R app:app /home/app /app \
    && chmod -R a+rX /ms-playwright

RUN mkdir -p /home/app/settings && chown app:app /home/app/settings && chmod 700 /home/app/settings
COPY --chown=app:app server.py providers.py admin.html ./
COPY --chown=app:app tests/test_general.py tests/test_providers.py ./tests/
COPY --chown=app:app tests/test_server.py ./tests/test_server.py

USER app

EXPOSE 8083

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8083/health', timeout=3).read()" || exit 1

CMD ["python", "server.py", "--http", "--host", "0.0.0.0", "--port", "8083", "--workers", "1"]
