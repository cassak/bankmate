# Многостадийная сборка:
#   runtime (по умолчанию) — для Kubernetes: только рабочие зависимости, без тестов, не root
#   dev                    — для docker compose: + pytest/ruff, тесты и evals
FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src PIP_NO_CACHE_DIR=1
# Исправления безопасности ОС (openssl и т.п.) — не ждём нового базового образа
RUN apt-get update && apt-get upgrade -y --no-install-recommends && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml ./
RUN python - <<'EOF_PY'
import tomllib
p = tomllib.load(open("pyproject.toml", "rb"))["project"]
open("/tmp/req.txt", "w").write("\n".join(p["dependencies"]))
open("/tmp/req-dev.txt", "w").write("\n".join(p["optional-dependencies"]["dev"]))
EOF_PY
RUN pip install -r /tmp/req.txt

# gRPC-код генерируется из proto при сборке (в git не хранится)
FROM base AS proto
RUN pip install "grpcio-tools>=1.70"
COPY proto ./proto
RUN mkdir -p src && python -m grpc_tools.protoc -I proto --python_out=src \
    --grpc_python_out=src --pyi_out=src proto/bankmate/rpc/agent.proto

FROM base AS dev
RUN pip install -r /tmp/req-dev.txt
COPY proto ./proto
COPY src ./src
COPY --from=proto /app/src/bankmate/rpc/ ./src/bankmate/rpc/
COPY web ./web
COPY tests ./tests
COPY evals ./evals
EXPOSE 8000
CMD ["uvicorn", "bankmate.api.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM base AS runtime
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin bankmate
COPY src ./src
COPY --from=proto /app/src/bankmate/rpc/ ./src/bankmate/rpc/
COPY web ./web
# Код принадлежит root и только читается: процесс не может изменить сам себя
USER 10001
EXPOSE 8000
CMD ["uvicorn", "bankmate.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
