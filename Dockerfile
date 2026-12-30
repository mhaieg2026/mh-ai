# Repo-root Dockerfile so hosts that expect one at the root (Render, Fly) just work.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

# Node runs the WhatsApp bridge beside the API (bridge/index.js). It is a sidecar
# process, not a dependency of the app: if it cannot start, the API still serves.
RUN apt-get update \
    && apt-get install -y --no-install-recommends nodejs npm ca-certificates git \
    && rm -rf /var/lib/apt/lists/*

COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend/app ./app
COPY bridge ./bridge
RUN cd bridge && npm install --omit=dev --no-audit --no-fund

ENV PORT=8000
EXPOSE 8000
CMD ["sh", "-c", "node bridge/index.js & exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT}"]
