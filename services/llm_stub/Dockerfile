FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY constraints.txt /app/constraints.txt
COPY services/llm_stub/requirements.txt /app/requirements.txt
RUN pip install -c /app/constraints.txt -r /app/requirements.txt
COPY services/llm_stub/stub /app/stub
RUN useradd --uid 10001 --no-create-home app
USER app
EXPOSE 8000
CMD ["uvicorn", "stub.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
