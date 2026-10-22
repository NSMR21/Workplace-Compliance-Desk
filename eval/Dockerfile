FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY common /app/common
RUN pip install /app/common
COPY prompts /app/prompts
COPY eval /app/eval
ENTRYPOINT ["python", "/app/eval/run_eval.py"]
