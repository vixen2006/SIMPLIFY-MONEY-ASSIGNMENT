# ---- build stage ----
FROM python:3.11-slim AS builder

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
 && pip install --no-cache-dir -r requirements.txt

# ---- runtime stage ----
FROM python:3.11-slim

WORKDIR /app

# Copy installed packages from builder
COPY --from=builder /usr/local/lib/python3.11/site-packages /usr/local/lib/python3.11/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

# Copy application source
COPY app/        ./app/
COPY config.py   .
COPY show_journey.py .

# Data directory — mounted as a named volume at runtime so the DB and event
# log survive container restarts.  The app writes here via DB_PATH / LOG_PATH.
RUN mkdir -p /data

ENV DB_PATH=/data/gold.db
ENV LOG_PATH=/data/events.jsonl
ENV PYTHONUNBUFFERED=1

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
