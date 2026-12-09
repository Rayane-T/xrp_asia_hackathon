FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY scripts ./scripts
COPY rules.yaml .
# Never run as root. The keystore volume is the only writable path.
RUN useradd --system --uid 10001 relief && mkdir -p /srv/.secrets && chown relief /srv/.secrets
USER relief
EXPOSE 8000
CMD ["sh", "-c", "python scripts/bootstrap.py && exec uvicorn app.api.main:app --host 0.0.0.0 --port 8000"]
