FROM python:3.12-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends chromium fonts-liberation fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY backend/app ./app
COPY scripts/competitor_status.py ./competitor_status.py
COPY frontend/catalog.json /app/catalog.json
ENV CATALOG_FILE=/app/catalog.json
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

