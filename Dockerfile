# Stateless, zero-dependency, non-root Google Cloud Run image for SpoolVane
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/server/src \
    PORT=8080

WORKDIR /app

# Copy only pure-stdlib Python modules needed by the stateless streaming relay
COPY server/src/spoolvane_mcp /app/server/src/spoolvane_mcp
COPY cloud_relay/app.py /app/cloud_relay/app.py

# Run as unprivileged non-root UID/GID (65532)
USER 65532:65532

EXPOSE 8080

CMD ["python3", "-B", "/app/cloud_relay/app.py"]
