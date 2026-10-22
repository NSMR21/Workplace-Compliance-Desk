# Build context is the repository root (see docker-compose.yml).
FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY common /app/common
RUN pip install /app/common
COPY services/verifier/requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt
COPY prompts /app/prompts
COPY services/verifier/verifier /app/verifier
RUN useradd --uid 10001 --no-create-home app
USER app
EXPOSE 8000
CMD ["uvicorn", "verifier.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
