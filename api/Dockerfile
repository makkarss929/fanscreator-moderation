FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# Self-hosted moderation models (about 90 MB), checked by SHA-256, baked into the image so
# docker compose up screens real files with no download at run time
COPY download_models.py .
RUN python download_models.py /models
ENV MODELS_DIR=/models
COPY app app
COPY tests tests
CMD ["uvicorn", "app.main:create_app_from_env", "--factory", "--host", "0.0.0.0", "--port", "8000"]
