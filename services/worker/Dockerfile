# Build context is the repository root (see docker-compose.yml).
FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY constraints.txt /app/constraints.txt
COPY common /app/common
RUN pip install -c /app/constraints.txt /app/common
COPY services/worker/requirements.txt /app/requirements.txt
RUN pip install -c /app/constraints.txt -r /app/requirements.txt
COPY prompts /app/prompts
COPY services/worker/worker /app/worker
RUN useradd --uid 10001 --no-create-home app
USER app
EXPOSE 9100
CMD ["python", "-m", "worker.main"]
