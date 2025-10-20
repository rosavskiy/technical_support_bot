# Python slim image
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# System deps (for aiohttp wheels usually not needed, but keep basics)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Create data dir
RUN mkdir -p /app/data

# Expose web port (for webhook)
EXPOSE 8080

# Default envs
ENV WEB_HOST=0.0.0.0 \
    WEB_PORT=8080 \
    USE_WEBHOOK=true

CMD ["python", "-m", "app.main"]
