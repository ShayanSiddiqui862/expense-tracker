FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

RUN useradd -m -u 1000 user

COPY --chown=user:user app ./app
RUN mkdir -p /app/data /app/exports \
    && chown -R user:user /app \
    && chmod -R 775 /app/data /app/exports

USER user

# Defaults to 8000 (matches docker-compose.yml).
# For Hugging Face Spaces: set `app_port: 8000` in Space README.md or set env `PORT=7860`.
ENV PORT=8000
EXPOSE 8000

CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"]
