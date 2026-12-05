# Railway (and any Docker host) builds this automatically.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PORT=8080

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY . .

# Run as an unprivileged user.
RUN useradd --create-home --uid 10001 app && mkdir -p /app/data && chown -R app:app /app/data
USER app

EXPOSE 8080
# One worker on purpose: the login lockout lives in that process's memory. Threads handle
# concurrent requests; the slow AI report call gets a long timeout.
# When an OTLP endpoint is set (Railway sets OTEL_EXPORTER_OTLP_ENDPOINT once tracing is on),
# opentelemetry-instrument loads the OpenTelemetry SDK before the app is imported and exports
# traces using the OTEL_* variables. Without one, gunicorn starts plain.
CMD ["sh", "-c", "exec ${OTEL_EXPORTER_OTLP_ENDPOINT:+opentelemetry-instrument} gunicorn app:app --bind 0.0.0.0:${PORT} --workers 1 --threads 8 --timeout 180 --access-logfile -"]
