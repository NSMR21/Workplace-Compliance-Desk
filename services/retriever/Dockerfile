# Build context is the repository root (see docker-compose.yml).
FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/models TOKENIZERS_PARALLELISM=false ANONYMIZED_TELEMETRY=False
WORKDIR /app
# CPU-only torch keeps the image ~1 GB smaller than the default CUDA wheel.
RUN pip install torch==2.8.0 --index-url https://download.pytorch.org/whl/cpu
COPY constraints.txt /app/constraints.txt
COPY services/retriever/requirements.txt /app/requirements.txt
RUN pip install -c /app/constraints.txt -r /app/requirements.txt
COPY common /app/common
RUN pip install -c /app/constraints.txt /app/common
COPY services/retriever/retriever /app/retriever
COPY corpus /app/corpus
RUN useradd --uid 10001 --create-home app && mkdir -p /data /models && chown -R app /data /models
USER app
EXPOSE 8000
CMD ["uvicorn", "retriever.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
